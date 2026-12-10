"""RCA module — trace-derived graph construction and culprit ranking.

Public surface:
    Trace integration (M3.1):
        graph_from_spans, extract_edges_from_spans, normalize_span, Span, Edge
        TraceSource, TraceFetchResult, source_from_env
    Static graph (fallback):
        SERVICE_DEPENDENCIES, STATIC_GRAPH_SOURCE, build_graph
    RCA ranking:
        rank_culprits, build_rca_rows, resolve_graph_edges
"""
from __future__ import annotations

from .dependency_graph import SERVICE_DEPENDENCIES, STATIC_GRAPH_SOURCE, build_graph
from .trace_source import (
    TraceFetchResult,
    TraceSource,
    jaeger_spans_to_contract,
    otlp_spans_to_contract,
    source_from_env,
)
from .traces import (
    Edge,
    Span,
    extract_edges_from_spans,
    graph_from_spans,
    normalize_span,
)

__all__ = [
    # M3.1 - Trace-derived graph
    "graph_from_spans",
    "extract_edges_from_spans",
    "normalize_span",
    "Span",
    "Edge",
    # M3.1 - Trace source (span retrieval)
    "TraceSource",
    "TraceFetchResult",
    "source_from_env",
    "jaeger_spans_to_contract",
    "otlp_spans_to_contract",
    # Static fallback
    "SERVICE_DEPENDENCIES",
    "STATIC_GRAPH_SOURCE",
    "build_graph",
    # RCA ranking
    "rank_culprits",
    "build_rca_rows",
]
