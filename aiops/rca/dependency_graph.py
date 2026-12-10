from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class GraphSource:
    """Provenance information for a dependency graph."""
    type: str  # 'trace' or 'static'
    label: str  # Human-readable source description
    edge_count: int = 0
    span_count: int = 0  # For trace-derived graphs
    total_traces: int = 0  # Number of traces analyzed
    unknown_services: set[str] = None
    metadata: dict[str, Any] = None

    def __post_init__(self):
        # Convert frozenset for hashability, or use None
        if self.unknown_services is not None and not isinstance(self.unknown_services, frozenset):
            object.__setattr__(self, 'unknown_services', frozenset(self.unknown_services))


# Sock Shop static service dependencies used as a fallback when trace ingestion
# is unavailable. These edges are also present in the previously persisted RCA graph metadata.
SERVICE_DEPENDENCIES = [
    ("carts", "carts-db"),
    ("catalogue", "catalogue-db"),
    ("front-end", "carts"),
    ("front-end", "catalogue"),
    ("front-end", "orders"),
    ("front-end", "user"),
    ("orders", "orders-db"),
    ("orders", "payment"),
    ("orders", "shipping"),
    ("queue-master", "rabbitmq"),
    ("shipping", "rabbitmq"),
    ("user", "user-db"),
]

# Static graph source identifier
STATIC_GRAPH_SOURCE = GraphSource(
    type="static",
    label="fallback_static_sockshop",
    edge_count=len(SERVICE_DEPENDENCIES),
    metadata={
        "note": "Static Sock Shop graph - trace ingestion unavailable",
        "provenance": "SERVICE_DEPENDENCIES constant",
    }
)


def build_graph(edges):
    """Build a deterministic directed service dependency graph."""
    normalized = set()

    for edge in edges:
        if len(edge) != 2:
            raise ValueError("each dependency edge must contain two services")

        source, target = edge

        if not source or not target:
            raise ValueError("service names must be non-empty")

        normalized.add((str(source), str(target)))

    return sorted(normalized)


def graph_from_trace_rows(trace_rows):
    """Extract directed service edges from trace-shaped fixture rows."""
    edges = []

    for row in trace_rows:
        source = row.get("source")
        target = row.get("target")

        if source is not None and target is not None:
            edges.append((source, target))

    return build_graph(edges)


def _selftest():
    trace_fixture = [
        {"source": "front-end", "target": "orders"},
        {"source": "front-end", "target": "orders"},
    ]

    graph = graph_from_trace_rows(trace_fixture)

    assert graph == [
        ("front-end", "orders"),
    ]

    # Test provenance tracking for static vs trace graphs
    from .traces import graph_from_spans, extract_edges_from_spans

    # Static graph source provenance
    assert STATIC_GRAPH_SOURCE.type == "static"
    assert STATIC_GRAPH_SOURCE.label == "fallback_static_sockshop"

    # Test that we can build a trace-derived graph
    test_spans = [
        {
            "trace_id": "0123456789abcdef0123456789abcdef",
            "span_id": "0123456789abcdef",
            "parent_span_id": None,
            "service.name": "front-end",
            "span.kind": "SERVER",
            "start_time_ns": 1000000000,
            "end_time_ns": 1050000000,
        },
        {
            "trace_id": "0123456789abcdef0123456789abcdef",
            "span_id": "fedcba9876543210",
            "parent_span_id": "0123456789abcdef",
            "service.name": "orders",
            "span.kind": "CLIENT",
            "start_time_ns": 1010000000,
            "end_time_ns": 1040000000,
        },
    ]

    trace_result = graph_from_spans(test_spans)
    assert trace_result["graph_source"] == "trace"
    assert trace_result["edges"] == [("front-end", "orders")]

    # Verify trace edges can be built into a proper graph
    trace_edges = extract_edges_from_spans(test_spans)
    trace_graph = build_graph([
        (e.source, e.target) for e in trace_edges
    ])
    assert trace_graph == [("front-end", "orders")]

    # Verify static graph provenance is clearly marked
    assert STATIC_GRAPH_SOURCE.type == "static"
    assert "fallback" in STATIC_GRAPH_SOURCE.label

    print("dependency_graph selftest OK")


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in argv:
        _selftest()
        return 0

    print("RCA dependency-graph example (no database write):")
    print(build_graph([
        ("front-end", "orders"),
    ]))
    return 0


if __name__ == "__main__":
    main()
