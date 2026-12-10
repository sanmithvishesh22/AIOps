from __future__ import annotations

import sys
import argparse
import math
import time
from datetime import datetime, timezone

from ..core import store
from .dependency_graph import SERVICE_DEPENDENCIES, build_graph


def rank_culprits(anomaly_scores, graph_edges, incident_id="inc-1", ts=1000.0,
                  graph_source="static"):
    """
    Rank likely culprits using anomaly scores and graph propagation.

    This is a ranking, not causal proof.

    ``graph_source`` records where the graph came from ("trace" for a
    runtime-derived graph, "static" for the fallback list) so every row
    carries its own provenance.
    """
    graph = build_graph(graph_edges)

    scores = {
        str(service): float(score)
        for service, score in anomaly_scores.items()
    }

    propagated = dict(scores)

    for source, target in graph:
        target_score = scores.get(target, 0.0)
        propagated[source] = (
            propagated.get(source, 0.0) + 0.5 * target_score
        )

    ranked = sorted(
        propagated.items(),
        key=lambda item: (-item[1], item[0]),
    )

    rows = []

    for rank, (service, score) in enumerate(ranked, start=1):
        rows.append(
            {
                "ts": float(ts),
                "module": "rca",
                "service": service,
                "kind": "culprit_rank",
                "value": rank,
                "meta": {
                    "score": float(score),
                    "incident_id": incident_id,
                    "graph_edges": [list(edge) for edge in graph],
                    "graph_source": graph_source,
                },
            }
        )

    return rows


def load_detection_window(window_min=15, now=None):
    """Load and validate paired detection scores and flags from a bounded window."""
    if not isinstance(window_min, int) or not 1 <= window_min <= 60:
        raise ValueError("window_min must be an integer from 1 to 60")

    end = time.time() if now is None else float(now)
    since = end - window_min * 60
    records = {}
    counts = {"anomaly_score": 0, "anomaly_flag": 0}

    for kind in counts:
        rows = store.recent("detect", kind, since=since)
        for row in rows:
            if row.get("module") != "detect" or row.get("kind") != kind:
                raise ValueError(f"unexpected detection module/kind in {kind} result")
            service = row.get("service")
            try:
                ts = float(row["ts"])
                value = float(row["value"])
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(f"incomplete {kind} detection record") from exc
            if not service or not math.isfinite(ts) or not math.isfinite(value):
                raise ValueError(f"invalid {kind} detection record")
            if kind == "anomaly_score" and not 0.0 <= value <= 1.0:
                raise ValueError("anomaly_score must be within [0, 1]")
            if kind == "anomaly_flag" and value not in (0.0, 1.0):
                raise ValueError("anomaly_flag must be 0 or 1")

            key = (ts, str(service))
            if key in records and kind in records[key]:
                raise ValueError(f"duplicate {kind} record for {key}")
            records.setdefault(key, {})[kind] = value
            counts[kind] += 1

    if not records:
        raise RuntimeError(f"no detection records in the last {window_min} minutes")
    incomplete = [key for key, values in records.items() if len(values) != 2]
    if incomplete:
        raise RuntimeError(f"incomplete detection score/flag pairs: {len(incomplete)}")

    by_timestamp = {}
    for (ts, service), values in records.items():
        group = by_timestamp.setdefault(ts, {"scores": {}, "flagged": False})
        group["scores"][service] = values["anomaly_score"]
        group["flagged"] |= values["anomaly_flag"] == 1.0

    active = {ts: group["scores"] for ts, group in by_timestamp.items() if group["flagged"]}
    if not active:
        raise RuntimeError("detection window contains no flagged timestamps")
    return active, counts, since, end


def build_rca_rows(detection_groups, graph_edges=SERVICE_DEPENDENCIES,
                   graph_source="static"):
    """Rank each flagged timestamp using the existing deterministic ranker."""
    rows = []
    graph = build_graph(graph_edges)
    for ts in sorted(detection_groups):
        incident_id = f"detect-{int(round(ts * 1000))}"
        rows.extend(rank_culprits(
            detection_groups[ts], graph, incident_id=incident_id, ts=ts,
            graph_source=graph_source,
        ))
    return rows


def resolve_graph_edges(trace_source=None):
    """Choose the graph the ranking uses, and record its provenance.

    M3.1 — a trace-derived graph is preferred: it is what the runtime
    topology requirement asks for. The static Sock Shop graph is the
    documented fallback and is labelled as such in the output.

    Returns ``(edges, provenance)`` where provenance is a dict with:
      ``type``       "trace" | "static"
      ``label``      human-readable description
      ``spans``      number of real spans the graph was derived from
      ``traces``     number of traces the spans came from
      ``reason``     why the fallback was used (None for a trace graph)
      ``edge_count`` number of edges in the returned graph
    """
    from .trace_source import source_from_env

    source = trace_source if trace_source is not None else source_from_env()

    if source is None:
        return list(SERVICE_DEPENDENCIES), {
            "type": "static",
            "label": "fallback_static_sockshop",
            "spans": 0,
            "traces": 0,
            "reason": "no trace source configured",
            "edge_count": len(SERVICE_DEPENDENCIES),
        }

    result = source.fetch()
    if not result.ok:
        return list(SERVICE_DEPENDENCIES), {
            "type": "static",
            "label": "fallback_static_sockshop",
            "spans": 0,
            "traces": 0,
            "reason": f"trace fetch failed: {result.reason}",
            "edge_count": len(SERVICE_DEPENDENCIES),
        }

    from .traces import graph_from_spans

    graph = graph_from_spans(result.spans)
    edges = graph["edges"]
    if not edges:
        # A reachable backend that has no spans yet is not a trace-derived
        # graph; say so instead of pretending the static list is live.
        return list(SERVICE_DEPENDENCIES), {
            "type": "static",
            "label": "fallback_static_sockshop",
            "spans": 0,
            "traces": result.traces,
            "reason": "trace backend returned no usable spans",
            "edge_count": len(SERVICE_DEPENDENCIES),
        }

    return edges, {
        "type": "trace",
        "label": f"trace_derived:{result.backend}",
        "spans": result.spans_seen,
        "traces": result.traces,
        "reason": result.reason,
        "edge_count": len(edges),
    }


def run_from_db(window_min=15, now=None, trace_source=None):
    detection_groups, counts, since, end = load_detection_window(window_min, now)
    edges, provenance = resolve_graph_edges(trace_source)
    rows = build_rca_rows(
        detection_groups, graph_edges=edges, graph_source=provenance["type"]
    )
    inserted = store.write_idempotent(rows)
    return {
        "score_records": counts["anomaly_score"],
        "flag_records": counts["anomaly_flag"],
        "active_timestamps": len(detection_groups),
        "output_rows": len(rows),
        "inserted_rows": inserted,
        "since": since,
        "until": end,
        "graph_source": provenance["type"],
        "graph_provenance": provenance,
    }


def _db_main(argv=None):
    parser = argparse.ArgumentParser(description="Rank culprits from persisted detection records")
    parser.add_argument("--from-db", action="store_true", required=True)
    parser.add_argument("--window-min", type=int, default=15)
    args = parser.parse_args(argv)
    result = run_from_db(args.window_min)
    start = datetime.fromtimestamp(result["since"], timezone.utc).isoformat()
    end = datetime.fromtimestamp(result["until"], timezone.utc).isoformat()
    print(
        f"RCA detection input: scores={result['score_records']} "
        f"flags={result['flag_records']} active_timestamps={result['active_timestamps']} "
        f"window={start}..{end}"
    )
    provenance = result.get("graph_provenance", {})
    print(
        f"RCA graph source: {result.get('graph_source')} "
        f"({provenance.get('label')}, edges={provenance.get('edge_count')}, "
        f"spans={provenance.get('spans')}, traces={provenance.get('traces')})"
        + (f" - fallback reason: {provenance.get('reason')}"
           if provenance.get("reason") else "")
    )
    print(
        f"RCA output: rows={result['output_rows']} "
        f"inserted={result['inserted_rows']} (culprit_rank; ranking, not causal proof)"
    )
    return 0


def _selftest():
    graph_edges = [
        ("front-end", "orders"),
    ]

    # Inject an anomaly into orders.
    # The injected culprit should rank first.
    anomaly_scores = {
        "front-end": 0.20,
        "orders": 0.90,
    }

    rows = rank_culprits(
        anomaly_scores,
        graph_edges,
        incident_id="inc-selftest",
    )

    assert rows
    assert rows[0]["service"] == "orders"
    assert rows[0]["value"] == 1
    assert rows[0]["kind"] == "culprit_rank"
    assert rows[0]["meta"]["incident_id"] == "inc-selftest"
    assert rows[0]["meta"]["graph_edges"] == [
        ["front-end", "orders"],
    ]

    store.normalize(rows)

    print("culprit_rank selftest OK")


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in argv:
        _selftest()
        return 0

    if "--from-db" in argv:
        return _db_main(argv)

    rows = rank_culprits(
        {"front-end": 0.20, "orders": 0.90},
        [("front-end", "orders")],
    )

    if "--write-example" in argv:
        store.write(rows)
        print(f"RCA example: wrote {len(rows)} culprit ranking rows by explicit request")
    else:
        print(f"RCA example (no database write): {rows}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
