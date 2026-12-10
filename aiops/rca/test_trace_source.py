"""M3.1 — trace SOURCE integration tests.

These are FIXTURE tests: the payloads below are shaped exactly like the
responses the real backends return, but no backend is contacted. A test that
proves a LIVE span reaches RCA requires a running collector and is marked
as such (see ``test_live_*`` markers and the module docstring in
``aiops/rca/trace_source.py``).

What is proven here:

* the Jaeger query-API payload is converted into the span contract
  (ids, parent links, service identity, span kind, nanosecond timestamps)
* the OTLP/JSON payload is converted into the same contract
* trace-derived edges reach culprit ranking and change the ranking
* provenance distinguishes a trace graph from the static fallback
* a fetch failure never fabricates edges and never silently claims the
  static graph is live
"""
from __future__ import annotations

import base64
import json

import pytest

from aiops.rca import culprit_rank, traces
from aiops.rca.trace_source import (
    TraceFetchResult,
    TraceSource,
    jaeger_fetch_urls,
    jaeger_spans_to_contract,
    otlp_spans_to_contract,
    source_from_env,
)

# ---------------------------------------------------------------------------
# A realistic Jaeger query-API response.
#
# Shape: GET /api/traces?service=front-end&lookback=1h&limit=100
#   {"data": [{"traceID": ..., "spans": [...], "processes": {...}}], ...}
#
# The trace below has the Zipkin/Brave shape Sock Shop produces: the caller's
# CLIENT span is the parent of the callee's SERVER span, and the CLIENT span
# carries a peer.service tag naming the callee. So:
#
#   front-end SERVER  (root)
#     └─ front-end CLIENT  peer.service=orders   (front-end calls orders)
#          └─ orders SERVER                      (the callee side)
#               └─ orders CLIENT peer.service=payment
#                    └─ payment SERVER
#
# Both relations agree on the direction: the caller calls the callee.
# ---------------------------------------------------------------------------
JAEGER_RESPONSE = {
    "data": [
        {
            "traceID": "6f1e2b3c4d5e6f708192a3b4c5d6e7f8",
            "spans": [
                {
                    "traceID": "6f1e2b3c4d5e6f708192a3b4c5d6e7f8",
                    "spanID": "a1b2c3d4e5f60718",
                    "operationName": "GET /cart",
                    "references": [],
                    "startTime": 1731230400000000,
                    "duration": 120000,
                    "tags": [{"key": "span.kind", "value": "server"},
                             {"key": "http.method", "value": "GET"}],
                    "logs": [],
                    "processID": "p1",
                },
                {
                    "traceID": "6f1e2b3c4d5e6f708192a3b4c5d6e7f8",
                    "spanID": "b2c3d4e5f6071829",
                    "operationName": "GET /orders",
                    "references": [
                        {
                            "refType": "CHILD_OF",
                            "traceID": "6f1e2b3c4d5e6f708192a3b4c5d6e7f8",
                            "spanID": "a1b2c3d4e5f60718",
                        }
                    ],
                    "startTime": 1731230400100000,
                    "duration": 90000,
                    "tags": [{"key": "span.kind", "value": "client"},
                             {"key": "peer.service", "value": "orders"}],
                    "logs": [],
                    "processID": "p1",
                },
                {
                    "traceID": "6f1e2b3c4d5e6f708192a3b4c5d6e7f8",
                    "spanID": "c3d4e5f60718293a",
                    "operationName": "GET /orders",
                    "references": [
                        {
                            "refType": "CHILD_OF",
                            "traceID": "6f1e2b3c4d5e6f708192a3b4c5d6e7f8",
                            "spanID": "b2c3d4e5f6071829",
                        }
                    ],
                    "startTime": 1731230400150000,
                    "duration": 80000,
                    "tags": [{"key": "span.kind", "value": "server"}],
                    "logs": [],
                    "processID": "p2",
                },
                {
                    "traceID": "6f1e2b3c4d5e6f708192a3b4c5d6e7f8",
                    "spanID": "d4e5f60718293a4b",
                    "operationName": "POST /payment",
                    "references": [
                        {
                            "refType": "CHILD_OF",
                            "traceID": "6f1e2b3c4d5e6f708192a3b4c5d6e7f8",
                            "spanID": "c3d4e5f60718293a",
                        }
                    ],
                    "startTime": 1731230400200000,
                    "duration": 40000,
                    "tags": [{"key": "span.kind", "value": "client"},
                             {"key": "peer.service", "value": "payment"}],
                    "logs": [],
                    "processID": "p2",
                },
                {
                    "traceID": "6f1e2b3c4d5e6f708192a3b4c5d6e7f8",
                    "spanID": "e5f60718293a4b5c",
                    "operationName": "POST /payment",
                    "references": [
                        {
                            "refType": "CHILD_OF",
                            "traceID": "6f1e2b3c4d5e6f708192a3b4c5d6e7f8",
                            "spanID": "d4e5f60718293a4b5c",
                        }
                    ],
                    "startTime": 1731230400250000,
                    "duration": 35000,
                    "tags": [{"key": "span.kind", "value": "server"}],
                    "logs": [],
                    "processID": "p3",
                },
            ],
            "processes": {
                "p1": {"serviceName": "front-end", "tags": []},
                "p2": {"serviceName": "orders", "tags": []},
                "p3": {"serviceName": "payment", "tags": []},
            },
        }
    ],
    "total": 0,
    "limit": 0,
    "offset": 0,
    "errors": None,
}

# A realistic OTLP/JSON trace export (resourceSpans). Ids are base64 in the
# OTLP JSON encoding; the reader converts them to hex.
OTLP_RESPONSE = {
    "resourceSpans": [
        {
            "resource": {
                "attributes": [
                    {"key": "service.name", "value": {"stringValue": "front-end"}},
                    {"key": "deployment.environment", "value": {"stringValue": "kind"}},
                ]
            },
            "scopeSpans": [
                {
                    "scope": {"name": "io.opentelemetry.http", "version": "1.32.0"},
                    "spans": [
                        {
                            "traceId": base64.b64encode(
                                bytes.fromhex("6f1e2b3c4d5e6f708192a3b4c5d6e7f8")
                            ).decode(),
                            "spanId": base64.b64encode(
                                bytes.fromhex("a1b2c3d4e5f60718")
                            ).decode(),
                            "name": "GET /cart",
                            "kind": 2,
                            "startTimeUnixNano": "1731230400000000000",
                            "endTimeUnixNano": "1731230400120000000",
                            "attributes": [
                                {"key": "http.request.method", "value": {"stringValue": "GET"}},
                            ],
                        },
                        {
                            "traceId": base64.b64encode(
                                bytes.fromhex("6f1e2b3c4d5e6f708192a3b4c5d6e7f8")
                            ).decode(),
                            "spanId": base64.b64encode(
                                bytes.fromhex("b2c3d4e5f6071829")
                            ).decode(),
                            "parentSpanId": base64.b64encode(
                                bytes.fromhex("a1b2c3d4e5f60718")
                            ).decode(),
                            "name": "GET /orders",
                            "kind": 3,
                            "startTimeUnixNano": "1731230400100000000",
                            "endTimeUnixNano": "1731230400190000000",
                            "attributes": [
                                {"key": "peer.service", "value": {"stringValue": "orders"}},
                            ],
                        },
                    ],
                }
            ],
        }
    ]
}


# ==============================================================================
# 1. Jaeger payload -> span contract
# ==============================================================================

def test_jaeger_payload_converts_to_the_span_contract():
    spans, traces_seen, rejected = jaeger_spans_to_contract(JAEGER_RESPONSE)

    assert traces_seen == 1
    assert rejected == 0
    assert len(spans) == 5

    by_id = {s["span_id"]: s for s in spans}
    server = by_id["a1b2c3d4e5f60718"]
    assert server["trace_id"] == "6f1e2b3c4d5e6f708192a3b4c5d6e7f8"
    assert server["service.name"] == "front-end"
    assert server["span.kind"] == "SERVER"
    assert server["parent_span_id"] is None
    # Jaeger reports microseconds; the contract is nanoseconds.
    assert server["start_time_ns"] == 1731230400000000 * 1000
    assert server["end_time_ns"] == (1731230400000000 + 120000) * 1000

    client = by_id["b2c3d4e5f6071829"]
    assert client["parent_span_id"] == "a1b2c3d4e5f60718"
    assert client["service.name"] == "front-end"
    assert client["span.kind"] == "CLIENT"
    assert client["peer.service"] == "orders"

    orders_server = by_id["c3d4e5f60718293a"]
    assert orders_server["parent_span_id"] == "b2c3d4e5f6071829"
    assert orders_server["service.name"] == "orders"

    payment_client = by_id["d4e5f60718293a4b"]
    assert payment_client["parent_span_id"] == "c3d4e5f60718293a"
    assert payment_client["service.name"] == "orders"
    assert payment_client["peer.service"] == "payment"


def test_jaeger_payload_produces_the_expected_edges():
    spans, _seen, _rejected = jaeger_spans_to_contract(JAEGER_RESPONSE)
    result = traces.graph_from_spans(spans)

    assert result["graph_source"] == "trace"
    # Edge convention: (source, target) means "source calls target" — the
    # same direction as SERVICE_DEPENDENCIES and as the ranking.
    assert ("front-end", "orders") in result["edges"]
    assert ("orders", "payment") in result["edges"]
    assert ("payment", "orders") not in result["edges"], \
        "the edge direction must not be inverted"
    assert result["total_edges"] == 2


def test_malformed_jaeger_spans_are_skipped_not_invented():
    payload = {
        "data": [
            {
                "traceID": "6f1e2b3c4d5e6f708192a3b4c5d6e7f8",
                "spans": [
                    {"traceID": "not-hex", "spanID": "a1b2c3d4e5f60718",
                     "startTime": 1, "duration": 1, "processID": "p1"},
                    {"traceID": "6f1e2b3c4d5e6f708192a3b4c5d6e7f8",
                     "spanID": "b2c3d4e5f6071829", "startTime": 1, "duration": 1,
                     "processID": "p-unknown"},               # no service name
                ],
                "processes": {"p1": {"serviceName": "front-end"}},
            }
        ]
    }
    spans, _seen, rejected = jaeger_spans_to_contract(payload)
    assert spans == []
    assert rejected == 2, "unusable spans are counted, never guessed"


def test_jaeger_payload_with_no_data_is_empty_not_an_error():
    spans, seen, rejected = jaeger_spans_to_contract({"data": []})
    assert spans == []
    assert seen == 0
    assert rejected == 0


# ==============================================================================
# 2. OTLP/JSON payload -> span contract
# ==============================================================================

def test_otlp_payload_converts_to_the_span_contract():
    spans, _seen, rejected = otlp_spans_to_contract(OTLP_RESPONSE)

    assert rejected == 0
    assert len(spans) == 2
    root = spans[0]
    assert root["trace_id"] == "6f1e2b3c4d5e6f708192a3b4c5d6e7f8"
    assert root["span_id"] == "a1b2c3d4e5f60718"
    assert root["service.name"] == "front-end"
    assert root["span.kind"] == "SERVER"
    assert root["start_time_ns"] == 1731230400000000000

    child = spans[1]
    assert child["parent_span_id"] == "a1b2c3d4e5f60718"
    assert child["span.kind"] == "CLIENT"
    assert child["peer.service"] == "orders"


def test_otlp_payload_produces_the_expected_edges():
    spans, _seen, _rejected = otlp_spans_to_contract(OTLP_RESPONSE)
    result = traces.graph_from_spans(spans)
    assert ("front-end", "orders") in result["edges"]


def test_otlp_payload_with_missing_ids_is_skipped():
    payload = {
        "resourceSpans": [
            {
                "resource": {"attributes": [
                    {"key": "service.name", "value": {"stringValue": "front-end"}},
                ]},
                "scopeSpans": [{"spans": [
                    {"traceId": "not-base64-or-hex!!", "spanId": "zzzz",
                     "startTimeUnixNano": "1", "endTimeUnixNano": "2"},
                ]}],
            }
        ]
    }
    spans, _seen, rejected = otlp_spans_to_contract(payload)
    assert spans == []
    assert rejected == 1


# ==============================================================================
# 3. The source: fetch semantics
# ==============================================================================

def test_jaeger_fetch_urls_are_built_from_the_service_list():
    urls = jaeger_fetch_urls(
        "http://jaeger-query.jaeger.svc.cluster.local",
        ["front-end", "orders"],
        "1h",
        100,
    )
    assert len(urls) == 2
    assert urls[0].startswith(
        "http://jaeger-query.jaeger.svc.cluster.local/api/traces?service=front-end"
    )
    assert "lookback=1h" in urls[0]
    assert "limit=100" in urls[0]


def test_source_fetches_and_converts_spans():
    calls = []

    def fake_get(url, timeout):
        calls.append((url, timeout))
        return JAEGER_RESPONSE

    source = TraceSource(
        endpoint="http://jaeger-query.jaeger.svc.cluster.local",
        services=["front-end"],
        http_get=fake_get,
    )
    result = source.fetch()

    assert result.ok is True
    assert result.spans_seen == 5
    assert result.traces == 1
    assert len(calls) == 1
    assert "service=front-end" in calls[0][0]


def test_source_fetches_the_otlp_backend():
    source = TraceSource(
        endpoint="http://collector:4318/v1/traces",
        services=["front-end"],
        backend="otlp",
        http_get=lambda url, timeout: OTLP_RESPONSE,
    )
    result = source.fetch()
    assert result.ok is True
    assert result.spans_seen == 2


def test_source_without_endpoint_is_not_configured():
    source = TraceSource(services=["front-end"])
    assert source.configured is False
    result = source.fetch()
    assert result.ok is False
    assert result.spans == []
    assert "no trace endpoint" in result.reason


def test_source_fetch_failure_returns_no_spans_and_a_reason():
    def boom(url, timeout):
        raise RuntimeError("connection refused")

    source = TraceSource(
        endpoint="http://jaeger-query.jaeger.svc.cluster.local",
        services=["front-end"],
        http_get=boom,
    )
    result = source.fetch()
    assert result.ok is False
    assert result.spans == []
    assert "connection refused" in result.reason


def test_source_partial_failure_keeps_the_spans_it_got():
    def flaky(url, timeout):
        if "front-end" in url:
            return JAEGER_RESPONSE
        raise RuntimeError("503 Service Unavailable")

    source = TraceSource(
        endpoint="http://jaeger-query.jaeger.svc.cluster.local",
        services=["front-end", "orders"],
        http_get=flaky,
    )
    result = source.fetch()
    assert result.ok is True
    assert result.spans_seen == 5
    assert "503" in result.reason


# ==============================================================================
# 4. The graph the ranking actually uses
# ==============================================================================

def test_trace_source_produces_a_trace_derived_graph():
    source = TraceSource(
        endpoint="http://jaeger-query.jaeger.svc.cluster.local",
        services=["front-end"],
        http_get=lambda url, timeout: JAEGER_RESPONSE,
    )
    edges, provenance = culprit_rank.resolve_graph_edges(source)

    assert provenance["type"] == "trace"
    assert provenance["spans"] == 5
    assert provenance["traces"] == 1
    assert ("front-end", "orders") in edges
    assert ("orders", "payment") in edges


def test_unreachable_trace_source_falls_back_to_the_static_graph():
    def boom(url, timeout):
        raise RuntimeError("connection refused")

    source = TraceSource(
        endpoint="http://jaeger-query.jaeger.svc.cluster.local",
        services=["front-end"],
        http_get=boom,
    )
    edges, provenance = culprit_rank.resolve_graph_edges(source)

    assert provenance["type"] == "static"
    assert "trace fetch failed" in provenance["reason"]
    assert edges == list(culprit_rank.SERVICE_DEPENDENCIES)


def test_empty_trace_backend_falls_back_and_says_why():
    source = TraceSource(
        endpoint="http://jaeger-query.jaeger.svc.cluster.local",
        services=["front-end"],
        http_get=lambda url, timeout: {"data": []},
    )
    edges, provenance = culprit_rank.resolve_graph_edges(source)

    assert provenance["type"] == "static"
    assert "no usable spans" in provenance["reason"]


def test_no_trace_source_configured_uses_the_static_graph():
    edges, provenance = culprit_rank.resolve_graph_edges(None)
    assert provenance["type"] == "static"
    assert edges == list(culprit_rank.SERVICE_DEPENDENCIES)


def test_trace_derived_edges_change_the_culprit_ranking():
    """The trace graph must reach the ranker, not just the graph builder."""
    source = TraceSource(
        endpoint="http://jaeger-query.jaeger.svc.cluster.local",
        services=["front-end"],
        http_get=lambda url, timeout: JAEGER_RESPONSE,
    )
    edges, provenance = culprit_rank.resolve_graph_edges(source)

    # payment is anomalous; the trace graph says payment is called by orders,
    # so the anomaly propagates to orders.
    detection_groups = {1000.0: {"payment": 0.9, "orders": 0.1, "front-end": 0.1}}
    rows = culprit_rank.build_rca_rows(
        detection_groups, graph_edges=edges, graph_source=provenance["type"]
    )

    by_service = {r["service"]: r for r in rows}
    assert by_service["payment"]["value"] == 1
    assert by_service["orders"]["value"] == 2, (
        "the trace edge payment->orders must propagate the anomaly"
    )
    assert all(r["meta"]["graph_source"] == "trace" for r in rows)


def test_run_from_db_records_the_graph_provenance(monkeypatch):
    """The pipeline result must say whether the graph was live or static."""
    source = TraceSource(
        endpoint="http://jaeger-query.jaeger.svc.cluster.local",
        services=["front-end"],
        http_get=lambda url, timeout: JAEGER_RESPONSE,
    )
    detection = {
        1000.0: {"front-end": 0.5},
    }

    monkeypatch.setattr(
        culprit_rank, "load_detection_window",
        lambda window_min=15, now=None: (detection, {"anomaly_score": 1, "anomaly_flag": 1}, 0.0, 1000.0),
    )
    monkeypatch.setattr(culprit_rank.store, "write_idempotent", lambda rows: len(rows))

    result = culprit_rank.run_from_db(15, now=1000.0, trace_source=source)
    assert result["graph_source"] == "trace"
    assert result["graph_provenance"]["spans"] == 5


# ==============================================================================
# 5. Environment wiring
# ==============================================================================

def test_source_from_env_is_none_without_an_endpoint(monkeypatch):
    monkeypatch.delenv("RCA_TRACE_ENDPOINT", raising=False)
    assert source_from_env() is None


def test_source_from_env_reads_the_endpoint(monkeypatch):
    monkeypatch.setenv("RCA_TRACE_ENDPOINT", "http://jaeger-query:80")
    monkeypatch.setenv("RCA_TRACE_SERVICES", "front-end, orders")
    source = source_from_env()
    assert source is not None
    assert source.endpoint == "http://jaeger-query:80"
    assert source.services == ["front-end", "orders"]


def test_fetch_result_is_falsy_on_failure():
    assert bool(TraceFetchResult(ok=False)) is False
    assert bool(TraceFetchResult(ok=True, spans=[{}])) is True
