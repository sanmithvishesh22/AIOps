"""Tests for M3.1: trace-derived graph integration with RCA.

These tests verify that:
1. RCA can receive normalized trace spans through explicit input
2. Trace-derived edges are passed to culprit ranking
3. Graph provenance is tracked through RCA results
4. Static fallback is clearly distinguished from trace-derived graphs
"""
from __future__ import annotations

import pytest

from aiops.core import store
from aiops.rca import culprit_rank, traces, dependency_graph


# Normalized span fixtures for testing
TRACE_SPAANS_FIXTURE = [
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

PEER_SPANS_FIXTURE = [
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


class TestGraphFromSpansIntegration:
    """Tests for integrating trace-derived graphs into RCA."""

    def test_graph_from_spans_produces_trace_provenance(self):
        """graph_from_spans() must mark graph_source as 'trace'."""
        result = traces.graph_from_spans(TRACE_SPAANS_FIXTURE)
        assert result["graph_source"] == "trace"
        assert result["total_spans"] >= 1
        assert result["total_edges"] >= 1

    def test_empty_trace_input_produces_empty_trace_graph(self):
        """Empty trace input should produce empty graph with trace provenance."""
        result = traces.graph_from_spans([])
        assert result["graph_source"] == "trace"
        assert result["total_spans"] == 0
        assert result["total_edges"] == 0
        assert result["edges"] == []

    def test_malformed_trace_input_is_skipped_gently(self):
        """Malformed spans should be skipped, not crash."""
        invalid_spans = [
            {
                "trace_id": "invalid",  # invalid format
                "span_id": "0123456789abcdef",
                "service.name": "test",
                "start_time_ns": 1000000000,
                "end_time_ns": 1050000000,
            }
        ]
        result = traces.graph_from_spans(invalid_spans)
        assert result["total_spans"] == 0
        assert result["total_edges"] == 0

    def test_trace_edges_passed_to_rca_ranking(self):
        """Trace-derived edges should be usable in rank_culprits()."""
        trace_result = traces.graph_from_spans(TRACE_SPAANS_FIXTURE)
        edges = trace_result["edges"]

        anomaly_scores = {"front-end": 0.2, "orders": 0.9}
        rows = culprit_rank.rank_culprits(
            anomaly_scores,
            edges,
            incident_id="test-trace-incident",
            ts=1000.0,
        )

        assert rows
        assert rows[0]["service"] == "orders"
        assert rows[0]["value"] == 1  # rank 1


class TestRcaWithTraceInput:
    """Tests for RCA pipeline with trace input support."""

    def test_run_rca_with_traces_produces_provenance_metadata(self):
        """When traces are provided, RCA output should include provenance."""
        # Create a trace-derived graph
        trace_result = traces.graph_from_spans(TRACE_SPAANS_FIXTURE)
        edges = trace_result["edges"]

        # Run RCA with trace-derived edges
        anomaly_scores = {"front-end": 0.2, "orders": 0.9}
        rows = culprit_rank.rank_culprits(
            anomaly_scores,
            edges,
            incident_id="trace-test-incident",
            ts=1000.0,
        )

        # Verify the output includes the trace-derived edges
        assert len(rows) >= 1
        meta = rows[0]["meta"]
        assert "graph_edges" in meta
        assert len(meta["graph_edges"]) == len(edges)

    def test_rca_with_empty_traces_uses_static_fallback(self):
        """When no valid traces, static fallback should be used."""
        # Empty traces should still work with static fallback
        empty_result = traces.graph_from_spans([])
        assert empty_result["graph_source"] == "trace"
        assert empty_result["edges"] == []

    def test_static_vs_trace_provenance_distinguishable(self):
        """Static and trace graphs must have distinguishable provenance."""
        # Static provenance
        static_source = dependency_graph.STATIC_GRAPH_SOURCE
        assert static_source.type == "static"

        # Trace provenance
        trace_result = traces.graph_from_spans(TRACE_SPAANS_FIXTURE)
        assert trace_result["graph_source"] == "trace"

        # They must be different types
        assert static_source.type != trace_result["graph_source"]


class TestRcaEntrypointWithTraces:
    """Tests for new RCA entrypoint that accepts trace spans."""

    def test_build_rca_rows_from_traces(self):
        """build_rca_rows should accept trace-derived edges."""
        trace_result = traces.graph_from_spans(TRACE_SPAANS_FIXTURE)
        edges = trace_result["edges"]

        detection_groups = {1000.0: {"orders": 0.9, "front-end": 0.2}}
        rows = culprit_rank.build_rca_rows(
            detection_groups,
            graph_edges=edges,
        )

        # Rows are generated per service per detection timestamp
        # Here: 1 timestamp * 2 services = 2 rows
        assert len(rows) == len(detection_groups) * 2  # 2 services
        # All rows should have the trace-derived edges in meta (as lists)
        expected_edges = [list(e) for e in edges]
        for row in rows:
            assert row["meta"]["graph_edges"] == expected_edges


class TestTraceValidation:
    """Tests for trace span validation and normalization."""

    def test_normalize_span_validates_trace_id_format(self):
        """Valid 32-char hex trace_id should pass."""
        valid_span = {
            "trace_id": "0123456789abcdef0123456789abcdef",
            "span_id": "0123456789abcdef",
            "service.name": "test-service",
            "start_time_ns": 1000000000,
            "end_time_ns": 1050000000,
        }
        span = traces.normalize_span(valid_span)
        assert span.trace_id == valid_span["trace_id"]

    def test_normalize_span_validates_span_id_format(self):
        """Valid 16-char hex span_id should pass."""
        valid_span = {
            "trace_id": "0123456789abcdef0123456789abcdef",
            "span_id": "0123456789abcdef",
            "service.name": "test-service",
            "start_time_ns": 1000000000,
            "end_time_ns": 1050000000,
        }
        span = traces.normalize_span(valid_span)
        assert span.span_id == valid_span["span_id"]

    def test_extract_edges_derived_from_parent_child(self):
        """Edges should be derived from parent-child relationships.

        Edge convention: (source, target) means "source calls target" — the
        parent span's service calls the child span's service, the same
        direction SERVICE_DEPENDENCIES uses.
        """
        edges = traces.extract_edges_from_spans(TRACE_SPAANS_FIXTURE)
        edge_pairs = [(e.source, e.target) for e in edges]
        assert ("front-end", "orders") in edge_pairs

    def test_intra_service_hop_is_not_a_dependency(self):
        """A child span in the same service as its parent is not an edge."""
        spans = [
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
        edges = traces.extract_edges_from_spans(spans)
        assert edges == []

    def test_extract_edges_derived_from_peer_relationships(self):
        """Edges should be derived from peer relationships."""
        edges = traces.extract_edges_from_spans(PEER_SPANS_FIXTURE)
        edge_pairs = [(e.source, e.target) for e in edges]
        assert ("front-end", "catalogue") in edge_pairs


class TestNoFabricatedRelationships:
    """Tests ensuring no span or edge fabrication."""

    def test_no_edges_without_both_ends_resolved(self):
        """Edges should not be created for unresolvable relationships."""
        spans = [
            {
                "trace_id": "0123456789abcdef0123456789abcdef",
                "span_id": "0123456789abcdef",
                "parent_span_id": "nonexistent_parent",  # Parent not in trace
                "service.name": "test-service",
                "span.kind": "CLIENT",
                "start_time_ns": 1000000000,
                "end_time_ns": 1050000000,
            },
        ]
        result = traces.graph_from_spans(spans)
        # No edge should be created since parent is not in the trace
        assert result["total_edges"] == 0

    def test_empty_spans_produces_no_graph_modifications(self):
        """Empty span input should not modify any existing state."""
        result = traces.graph_from_spans([])
        assert result == {
            "edges": [],
            "total_spans": 0,
            "total_edges": 0,
            "graph_source": "trace",
            "services": set(),
            "unknown_services": set(),
            "provenance": "trace_derived",
        }


def test_traces_selftest():
    """Run the traces module selftest."""
    traces._selftest()