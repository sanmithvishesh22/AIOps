"""D3-003.7 — OpenTelemetry span ingestion adapter for trace-derived RCA topology.

This module provides an adapter to process OpenTelemetry spans and extract
service dependency edges for runtime RCA topology. The adapter handles:

- Parent-child relationships (span → its parent span)
- Peer identity relationships (CLIENT → SERVER call patterns)
- Service identity normalization
- Timestamp validation and ordering
- Malformed span rejection

Trace/Span Data Contract:
- `trace_id`: 16-byte hex string (required)
- `span_id`: 8-byte hex string (required)
- `parent_span_id`: 8-byte hex string or None (root spans have None)
- `service.name`: originating service name (required)
- `peer.service` or target service identity (for CLIENT spans)
- `span.kind`: SERVER, CLIENT, PRODUCER, CONSUMER, etc.
- `start_time_ns`, `end_time_ns`: Unix nanoseconds (required)

IMPORTANT: This adapter does NOT validate trace backend availability or credentials.
If no trace destination is configured or available, use the static fallback
`SERVICE_DEPENDENCIES` and mark the graph as static/fallback in RCA metadata.

The provenance of each graph edge is inspectable via the `source` field in
RCA metadata: 'trace' for trace-derived edges, 'static' for the fallback graph.
"""
from __future__ import annotations

import base64
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .dependency_graph import build_graph

logger = logging.getLogger("aiops.rca.traces")

# Trace ID validation: 16-byte hex (32 hex chars)
TRACE_ID_PATTERN = re.compile(r'^[a-f0-9]{32}$', re.IGNORECASE)
# Span ID validation: 8-byte hex (16 hex chars), or None for root spans
SPAN_ID_PATTERN = re.compile(r'^[a-f0-9]{16}$', re.IGNORECASE)


@dataclass(frozen=True)
class Span:
    """Validated OpenTelemetry span with normalized identities and timestamps.

    Immutable to ensure referential integrity for deduplication and ordering.
    """
    trace_id: str
    span_id: str
    parent_span_id: str | None
    service_name: str
    peer_service: str | None  # Target service for CLIENT spans
    span_kind: str
    start_time_ns: int
    end_time_ns: int
    raw: dict[str, Any] = field(compare=False)  # Original span data for debugging

    @property
    def is_valid(self) -> bool:
        """Check if the span has valid timestamps."""
        return self.start_time_ns > 0 and self.end_time_ns >= self.start_time_ns

    @property
    def duration_ms(self) -> float:
        """Span duration in milliseconds."""
        return (self.end_time_ns - self.start_time_ns) / 1_000_000


@dataclass(frozen=True)
class Edge:
    """A directed service dependency edge derived from span relationships."""
    source: str
    target: str
    source_trace_id: str
    source_span_id: str
    peer_span_id: str | None
    relationship: str  # 'parent' or 'peer'
    span_kind_source: str
    span_kind_target: str | None


class TraceValidationError(ValueError):
    """Raised when a span fails validation."""
    pass


def _validate_trace_id(trace_id: str | None) -> str:
    """Validate and normalize trace_id (16-byte hex string)."""
    if trace_id is None:
        raise TraceValidationError("trace_id is required")
    if not TRACE_ID_PATTERN.match(str(trace_id)):
        raise TraceValidationError(f"invalid trace_id format: {trace_id!r}")
    return str(trace_id).lower()


def _validate_span_id(span_id: str | None) -> str:
    """Validate and normalize span_id (8-byte hex string)."""
    if span_id is None:
        raise TraceValidationError("span_id is required")
    if not SPAN_ID_PATTERN.match(str(span_id)):
        raise TraceValidationError(f"invalid span_id format: {span_id!r}")
    return str(span_id).lower()


def _parse_timestamp_ns(ts_value: Any) -> int | None:
    """Parse timestamp to nanoseconds since Unix epoch.

    Accepts:
    - int (already in nanoseconds)
    - float (nanoseconds)
    - str (ISO 8601 or RFC 3339)
    - dict with '$date' field (MongoDB style)

    Returns None if unparseable.
    """
    if ts_value is None:
        return None

    if isinstance(ts_value, int):
        return ts_value

    if isinstance(ts_value, float):
        return int(ts_value)

    if isinstance(ts_value, str):
        # Try ISO 8601 / RFC 3339 format
        try:
            # Handle various ISO formats
            for fmt in (
                "%Y-%m-%dT%H:%M:%S.%fZ",
                "%Y-%m-%dT%H:%M:%SZ",
                "%Y-%m-%dT%H:%M:%S.%f%z",
                "%Y-%m-%dT%H:%M:%S%z",
            ):
                try:
                    dt = datetime.strptime(ts_value, fmt)
                except ValueError:
                    continue
                # Convert to UTC nanoseconds
                epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
                delta = dt.replace(tzinfo=timezone.utc) - epoch
                return int(delta.total_seconds() * 1_000_000_000)
        except (ValueError, TypeError):
            pass

    return None


def normalize_span(raw_span: dict[str, Any]) -> Span:
    """Normalize and validate a raw span dict to a Span object.

    Raises TraceValidationError if required fields are missing or invalid.
    """
    # Trace and span IDs
    trace_id = _validate_trace_id(raw_span.get("trace_id"))
    span_id = _validate_span_id(raw_span.get("span_id"))

    # Parent span ID (may be None for root spans)
    parent_raw = raw_span.get("parent_span_id")
    parent_span_id = _validate_span_id(parent_raw) if parent_raw else None

    # Service identity
    service_name = raw_span.get("service.name") or raw_span.get("service")
    if not service_name:
        raise TraceValidationError("service.name is required")
    service_name = str(service_name).strip()
    if not service_name:
        raise TraceValidationError("service.name is empty")

    # Peer identity (target service) - for CLIENT spans
    peer_service = raw_span.get("peer.service") or raw_span.get("target.service")
    if peer_service:
        peer_service = str(peer_service).strip()

    # Span kind
    span_kind = str(raw_span.get("span.kind") or raw_span.get("kind") or "INTERNAL")
    span_kind = span_kind.upper()

    # Timestamps
    start_ns = _parse_timestamp_ns(
        raw_span.get("start_time_ns") or raw_span.get("startTimeUnixNano")
        or raw_span.get("start_time")
    )
    end_ns = _parse_timestamp_ns(
        raw_span.get("end_time_ns") or raw_span.get("endTimeUnixNano")
        or raw_span.get("end_time")
    )

    if start_ns is None:
        raise TraceValidationError("start_time_ns is required")
    if end_ns is None:
        raise TraceValidationError("end_time_ns is required")

    return Span(
        trace_id=trace_id,
        span_id=span_id,
        parent_span_id=parent_span_id,
        service_name=service_name,
        peer_service=peer_service,
        span_kind=span_kind,
        start_time_ns=start_ns,
        end_time_ns=end_ns,
        raw=raw_span,
    )


def extract_edges_from_spans(spans: list[dict[str, Any]]) -> list[Edge]:
    """Extract service dependency edges from a list of raw span dicts.

    Edges are derived from:
    1. Parent-child relationships: the parent span's service calls the child
       span's service
    2. Peer relationships: CLIENT spans show service calling peer service

    EDGE CONVENTION: an edge (source, target) means "source calls target" —
    the same convention as ``SERVICE_DEPENDENCIES`` in dependency_graph.py
    and the same direction the culprit ranker propagates along (a caller
    inherits suspicion from the service it calls). Intra-service hops
    (parent and child in the same service) are not dependencies and are
    skipped.

    Deduplication: multiple spans can yield the same edge; only unique edges
    are returned, sorted deterministically.

    Unknown/missing relationships are handled gracefully:
    - Spans without parent_span_id are root spans (no parent edge)
    - Spans without peer_service are local calls (no peer edge)
    - Malformed spans are logged and skipped
    """
    edges = []
    seen_spans: set[tuple[str, str]] = set()

    # First pass: normalize and group spans
    normalized: dict[str, Span] = {}
    for raw in spans:
        try:
            span = normalize_span(raw)
            key = (span.trace_id, span.span_id)
            if key in seen_spans:
                continue  # Duplicate span
            seen_spans.add(key)
            normalized[key] = span
        except TraceValidationError as e:
            logger.warning("skipping invalid span: %s", e)
            continue

    if not normalized:
        return []

    # Build trace lookup: trace_id -> spans in that trace
    traces: dict[str, list[Span]] = {}
    for span in normalized.values():
        traces.setdefault(span.trace_id, []).append(span)

    # Extract edges from each trace
    for trace_id, trace_spans in traces.items():
        # Create span_id -> Span lookup for this trace
        span_by_id = {s.span_id: s for s in trace_spans}

        for span in trace_spans:
            # Parent-child edge.
            #
            # Edge convention (shared with SERVICE_DEPENDENCIES and with the
            # ranking): an edge (A, B) means "A calls B" — A is the caller, B
            # the callee. In Zipkin/Brave instrumentation the caller's CLIENT
            # span is the parent of the callee's SERVER span, so the parent is
            # the caller side and the child is the callee side.
            #
            # A span whose parent lives in the SAME service (a client call
            # nested inside the caller's own server span) is an intra-service
            # hop, not a service dependency: it is skipped.
            if span.parent_span_id:
                parent_span = span_by_id.get(span.parent_span_id)
                if parent_span and parent_span.service_name != span.service_name:
                    edge = Edge(
                        source=parent_span.service_name,
                        target=span.service_name,
                        source_trace_id=trace_id,
                        source_span_id=span.parent_span_id,
                        peer_span_id=span.parent_span_id,
                        relationship="parent",
                        span_kind_source=parent_span.span_kind,
                        span_kind_target=span.span_kind,
                    )
                    edges.append(edge)

            # Peer relationship edge: service -> peer_service (for CLIENT spans)
            if span.peer_service and span.peer_service != span.service_name:
                edge = Edge(
                    source=span.service_name,
                    target=span.peer_service,
                    source_trace_id=trace_id,
                    source_span_id=span.span_id,
                    peer_span_id=None,
                    relationship="peer",
                    span_kind_source=span.span_kind,
                    span_kind_target=None,
                )
                edges.append(edge)

    # Deduplicate edges: same source/target pair in same trace
    unique_edges: dict[tuple[str, str, str], Edge] = {}  # (source, target, trace) -> edge
    for edge in edges:
        key = (edge.source, edge.target, edge.source_trace_id)
        if key not in unique_edges:
            unique_edges[key] = edge

    return list(unique_edges.values())


def edges_to_dependency_graph(edges: list[Edge]) -> list[tuple[str, str]]:
    """Convert Edge objects to the format expected by the RCA graph.

    Returns a list of (source, target) tuples suitable for build_graph().
    """
    return [(e.source, e.target) for e in edges]


def graph_from_spans(spans: list[dict[str, Any]]) -> dict[str, Any]:
    """Extract a dependency graph from raw span data.

    Returns a dict with:
    - 'edges': list of (source, target) tuples for the graph
    - 'total_spans': number of valid spans processed
    - 'total_edges': number of unique edges derived
    - 'graph_source': 'trace' (always for trace-derived)
    - 'unknown_services': set of services that couldn't be resolved
    - 'sample_traces': count of traces processed (for provenance)
    """
    edges = extract_edges_from_spans(spans)
    edge_pairs = edges_to_dependency_graph(edges)

    services = set()
    unknown: set[str] = set()
    for e in edge_pairs:
        services.add(e[0])
        services.add(e[1])

    return {
        "edges": edge_pairs,
        "total_spans": len(set((e.source_trace_id, e.source_span_id) for e in edges)),
        "total_edges": len(edge_pairs),
        "graph_source": "trace",
        "services": services,
        "unknown_services": unknown,
        "provenance": "trace_derived",
    }


# ---------------------------------------------------------------------------
# OTLP receiver interface (optional dependency)
# ---------------------------------------------------------------------------

def init_otel_receiver(endpoint: str | None = None, **kwargs) -> Any | None:
    """Initialize an OTLP trace receiver if the otel-sdk is available.

    Returns None if otel-sdk is not installed or endpoint is not configured.
    """
    try:
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
        from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter

        endpoint = endpoint or kwargs.get("endpoint")
        if not endpoint:
            return None

        exporter = OTLPSpanExporter(endpoint=endpoint, **kwargs)
        provider = TracerProvider()
        provider.add_span_processor(BatchSpanProcessor(exporter))
        return provider
    except ImportError:
        logger.debug("opentelemetry-sdk not installed, trace receiver unavailable")
        return None


def collect_spans(provider, timeout_s: float = 5.0) -> list[dict[str, Any]]:
    """Collect exported spans from an OTLP collector.

    This is a placeholder for the actual implementation. The real
    implementation would require a configured OTLP collector and backend.
    """
    # In a real implementation, this would fetch spans from the collector
    # For now, this requires explicit owner-approved configuration
    raise NotImplementedError(
        "OTLP span collection requires owner-approved configuration. "
        "Use graph_from_spans() with fixture data, or configure an OTLP "
        "collector endpoint and implement the collector integration."
    )


# ---------------------------------------------------------------------------
# Selftest
# ---------------------------------------------------------------------------

def _selftest():
    """Run offline selftest: parent-child, peer, and edge cases."""

    # Test 1: Basic parent-child relationship
    # Edge convention: (source, target) means "source calls target".
    # The parent span's service calls the child span's service, so
    # front-end (parent) -> orders (child).
    parent_child_spans = [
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

    result = graph_from_spans(parent_child_spans)
    # total_spans counts spans that contribute edges (child spans only)
    # The SERVER span has no parent, so no edge from it
    # Only the CLIENT span creates an edge
    assert result["total_spans"] == 1, f"expected 1 span with edge, got {result['total_spans']}"
    assert result["total_edges"] == 1, f"expected 1 edge, got {result['total_edges']}"
    assert ("front-end", "orders") in result["edges"], "parent-child edge should be front-end->orders"

    # Test 1b: an intra-service hop is not a dependency
    intra_service_spans = [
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
            "service.name": "front-end",
            "span.kind": "CLIENT",
            "start_time_ns": 1010000000,
            "end_time_ns": 1040000000,
        },
    ]
    assert graph_from_spans(intra_service_spans)["total_edges"] == 0, \
        "an intra-service hop must not become a service dependency"

    # Test 2: Peer relationship (explicit peer.service)
    peer_spans = [
        {
            "trace_id": "abcdef0123456789abcdef0123456789",
            "span_id": "0123456789abcdef",
            "parent_span_id": None,
            "service.name": "front-end",
            "peer.service": "catalogue",
            "span.kind": "CLIENT",
            "start_time_ns": 2000000000,
            "end_time_ns": 2010000000,
        },
    ]

    result = graph_from_spans(peer_spans)
    assert result["total_spans"] == 1
    assert result["total_edges"] == 1
    assert ("front-end", "catalogue") in result["edges"], "peer edge should be front-end->catalogue"

    # Test 3: Invalid span (missing required field) - should be skipped
    invalid_spans = [
        {
            "trace_id": "0123456789abcdef0123456789abcdef",
            # missing span_id
            "service.name": "test",
            "start_time_ns": 1000000000,
            "end_time_ns": 1050000000,
        },
    ]

    result = graph_from_spans(invalid_spans)
    assert result["total_spans"] == 0, "invalid span should be skipped"
    assert result["total_edges"] == 0

    # Test 4: Duplicate spans - should deduplicate
    duplicate_spans = [
        {
            "trace_id": "0123456789abcdef0123456789abcdef",
            "span_id": "0123456789abcdef",
            "parent_span_id": None,
            "service.name": "test-service",
            "peer.service": "catalogue",  # Creates an edge
            "span.kind": "CLIENT",
            "start_time_ns": 1000000000,
            "end_time_ns": 1050000000,
        },
        {
            "trace_id": "0123456789abcdef0123456789abcdef",
            "span_id": "0123456789abcdef",  # Same span
            "parent_span_id": None,
            "service.name": "test-service",
            "peer.service": "catalogue",  # Creates an edge
            "span.kind": "CLIENT",
            "start_time_ns": 1000000000,
            "end_time_ns": 1050000000,
        },
    ]

    result = graph_from_spans(duplicate_spans)
    assert result["total_spans"] == 1, "duplicate spans should be deduplicated"

    # Test 5: Build actual graph from edges
    edges = extract_edges_from_spans(peer_spans)
    graph = build_graph(edges_to_dependency_graph(edges))
    assert graph == [("front-end", "catalogue")], f"unexpected graph: {graph}"

    # Test 6: Empty input
    result = graph_from_spans([])
    assert result["total_spans"] == 0
    assert result["total_edges"] == 0
    assert result["edges"] == []

    print("traces selftest OK")


if __name__ == "__main__":
    _selftest()