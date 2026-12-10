"""M3.1 — the trace SOURCE: read spans from a real trace backend.

``aiops.rca.traces`` knows how to turn spans into service dependency edges.
This module is the missing half: it FETCHES spans from a trace backend so
the RCA graph can be derived from real traffic instead of the static
Sock Shop list.

Two backends are supported, both speaking JSON over HTTP:

``jaeger``
    The Jaeger query API (``GET /api/traces?service=...``). This is the
    backend the pinned Sock Shop revision ships with
    (``deploy/kubernetes/manifests-jaeger/jaeger.yaml`` at revision
    ``9dff06fae4981921caec6a62393a6ebfce4b3e3f``): Sock Shop services export
    Zipkin-format spans to Jaeger's Zipkin receiver (:9411) and the query
    API serves them back as JSON.

``otlp``
    The OTLP/JSON trace export format (``resourceSpans``), as written by an
    OpenTelemetry Collector's file exporter or any OTLP JSON producer.

Both are converted into the span contract that
:func:`aiops.rca.traces.normalize_span` consumes, so the edge derivation
logic is shared and identical.

Fail-closed, and never fabricating:
    * a fetch error yields ZERO spans and an explicit reason
    * a malformed payload yields the spans that could be parsed and counts
      the rejects — it never invents a relationship
    * an empty result is an empty result, not a fallback to something else
      the caller must decide on
"""
from __future__ import annotations

import base64
import binascii
import logging
import os
from dataclasses import dataclass, field
from typing import Any, Callable

logger = logging.getLogger("aiops.rca.trace_source")

# Environment knobs (all optional; unset means "no trace backend configured").
ENV_ENDPOINT = "RCA_TRACE_ENDPOINT"
ENV_SERVICES = "RCA_TRACE_SERVICES"
ENV_LOOKBACK = "RCA_TRACE_LOOKBACK"
ENV_LIMIT = "RCA_TRACE_LIMIT"
ENV_TIMEOUT = "RCA_TRACE_TIMEOUT_S"

DEFAULT_LOOKBACK = "1h"
DEFAULT_LIMIT = 100
DEFAULT_TIMEOUT_S = 5.0

# Jaeger span kinds (the query API reports them lower-case in a tag).
_KIND_BY_NAME = {
    "client": "CLIENT",
    "server": "SERVER",
    "producer": "PRODUCER",
    "consumer": "CONSUMER",
    "internal": "INTERNAL",
}


@dataclass(frozen=True)
class TraceFetchResult:
    """Outcome of a span fetch.

    ``spans`` is the list of span dicts in the contract consumed by
    :func:`aiops.rca.traces.normalize_span`. It is empty when ``ok`` is
    False; the reason says why.
    """
    spans: list[dict[str, Any]] = field(default_factory=list)
    backend: str = ""
    ok: bool = False
    reason: str | None = None
    traces: int = 0
    spans_seen: int = 0
    spans_rejected: int = 0

    def __bool__(self) -> bool:
        return self.ok


# ---------------------------------------------------------------------------
# ID helpers
# ---------------------------------------------------------------------------

def _hex_id(value: Any, width: int) -> str | None:
    """Normalize a trace/span id to lowercase hex of the expected width.

    Accepts hex (already the right width or shorter) and base64 (the OTLP
    JSON encoding of raw bytes). Returns None when the value is unusable.
    """
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray)):
        try:
            return bytes(value).hex()
        except Exception:                      # pragma: no cover - defensive
            return None
    text = str(value).strip()
    if not text:
        return None
    # base64 (OTLP/JSON) — decoded to the exact byte width, then hex.
    if len(text) != width and not all(c in "0123456789abcdefABCDEF" for c in text):
        try:
            raw = base64.b64decode(text + "=" * (-len(text) % 4), validate=True)
        except (binascii.Error, ValueError):
            return None
        if len(raw) * 2 != width:
            return None
        return raw.hex()
    if len(text) > width:
        return None
    # Pad the short (64-bit) form on the left, as Jaeger does for 64-bit ids.
    return text.rjust(width, "0").lower()


def _parent_span_id(references: Any) -> str | None:
    """Pick the CHILD_OF (or FOLLOWS_FROM) parent span id from references."""
    if not isinstance(references, list):
        return None
    for ref in references:
        if not isinstance(ref, dict):
            continue
        ref_type = str(ref.get("refType") or "").upper()
        if ref_type not in ("CHILD_OF", "FOLLOWS_FROM"):
            continue
        parent = _hex_id(ref.get("spanID"), 16)
        if parent:
            return parent
    return None


def _tags_to_dict(tags: Any) -> dict[str, Any]:
    """Jaeger tags: ``[{"key": k, "value": v}]`` -> ``{k: v}``."""
    out: dict[str, Any] = {}
    if not isinstance(tags, list):
        return out
    for tag in tags:
        if not isinstance(tag, dict):
            continue
        key = tag.get("key")
        if key is None:
            continue
        out[str(key)] = tag.get("value")
    return out


# ---------------------------------------------------------------------------
# Jaeger query API
# ---------------------------------------------------------------------------

def jaeger_spans_to_contract(payload: Any) -> tuple[list[dict[str, Any]], int, int]:
    """Convert a Jaeger query-API response into the span contract.

    Returns ``(spans, traces_seen, spans_rejected)``. A span that cannot be
    represented in the contract (missing id, missing service, missing
    timestamps) is skipped and counted — never guessed.
    """
    spans: list[dict[str, Any]] = []
    rejected = 0
    traces_seen = 0

    if not isinstance(payload, dict):
        return spans, traces_seen, rejected + 1

    for trace in payload.get("data") or []:
        if not isinstance(trace, dict):
            rejected += 1
            continue
        traces_seen += 1
        processes = trace.get("processes") or {}
        if not isinstance(processes, dict):
            processes = {}

        for span in trace.get("spans") or []:
            if not isinstance(span, dict):
                rejected += 1
                continue
            trace_id = _hex_id(span.get("traceID") or trace.get("traceID"), 32)
            span_id = _hex_id(span.get("spanID"), 16)
            if not trace_id or not span_id:
                rejected += 1
                continue

            tags = _tags_to_dict(span.get("tags"))
            process = processes.get(span.get("processID")) if span.get("processID") else None
            service_name = tags.get("service.name")
            if not service_name and isinstance(process, dict):
                service_name = process.get("serviceName")
            if not service_name:
                rejected += 1
                continue

            start_us = span.get("startTime")
            duration_us = span.get("duration")
            if not isinstance(start_us, (int, float)) or not isinstance(duration_us, (int, float)):
                rejected += 1
                continue
            start_ns = int(start_us) * 1000
            end_ns = int(start_us + duration_us) * 1000

            kind_raw = str(tags.get("span.kind") or "INTERNAL").upper()
            span_kind = _KIND_BY_NAME.get(kind_raw.lower(), kind_raw)

            contract: dict[str, Any] = {
                "trace_id": trace_id,
                "span_id": span_id,
                "parent_span_id": _parent_span_id(span.get("references")),
                "service.name": str(service_name),
                "span.kind": span_kind,
                "start_time_ns": start_ns,
                "end_time_ns": end_ns,
            }
            peer = tags.get("peer.service")
            if peer:
                contract["peer.service"] = str(peer)
            spans.append(contract)

    return spans, traces_seen, rejected


def jaeger_fetch_urls(endpoint: str, services: list[str], lookback: str, limit: int) -> list[str]:
    """Build the Jaeger query-API URLs for the given services."""
    from urllib.parse import quote, urlencode

    urls = []
    for service in services:
        query = urlencode({
            "service": service,
            "lookback": lookback,
            "limit": int(limit),
        })
        urls.append(f"{endpoint.rstrip('/')}/api/traces?{query}")
    return urls


# ---------------------------------------------------------------------------
# OTLP/JSON
# ---------------------------------------------------------------------------

def _otlp_attributes(attrs: Any) -> dict[str, Any]:
    """OTLP attributes: ``[{"key": k, "value": {...}}]`` -> ``{k: scalar}``."""
    out: dict[str, Any] = {}
    if not isinstance(attrs, list):
        return out
    for attr in attrs:
        if not isinstance(attr, dict):
            continue
        key = attr.get("key")
        if key is None:
            continue
        value = attr.get("value")
        if isinstance(value, dict):
            for scalar_key, scalar in value.items():
                if scalar_key.endswith("Value"):
                    out[str(key)] = scalar
                    break
        else:
            out[str(key)] = value
    return out


_OTLP_KINDS = {
    0: "UNSPECIFIED",
    1: "INTERNAL",
    2: "SERVER",
    3: "CLIENT",
    4: "PRODUCER",
    5: "CONSUMER",
}


def otlp_spans_to_contract(payload: Any) -> tuple[list[dict[str, Any]], int, int]:
    """Convert an OTLP/JSON trace export into the span contract.

    Accepts the standard ``resourceSpans`` shape. Returns
    ``(spans, traces_seen, spans_rejected)``.
    """
    spans: list[dict[str, Any]] = []
    rejected = 0
    traces_seen = 0

    if not isinstance(payload, dict):
        return spans, traces_seen, rejected + 1

    for resource_span in payload.get("resourceSpans") or []:
        if not isinstance(resource_span, dict):
            rejected += 1
            continue
        resource_attrs = _otlp_attributes(
            (resource_span.get("resource") or {}).get("attributes")
        )
        service_name = resource_attrs.get("service.name")

        for scope_span in resource_span.get("scopeSpans") or []:
            if not isinstance(scope_span, dict):
                rejected += 1
                continue
            scope_attrs = _otlp_attributes(scope_span.get("scope", {}).get("attributes")
                                           if isinstance(scope_span.get("scope"), dict) else None)
            span_service = service_name or scope_attrs.get("service.name")

            for span in scope_span.get("spans") or []:
                if not isinstance(span, dict):
                    rejected += 1
                    continue
                trace_id = _hex_id(span.get("traceId"), 32)
                span_id = _hex_id(span.get("spanId"), 16)
                if not trace_id or not span_id:
                    rejected += 1
                    continue
                attrs = _otlp_attributes(span.get("attributes"))
                span_service = span_service or attrs.get("service.name")
                if not span_service:
                    rejected += 1
                    continue
                start_ns = span.get("startTimeUnixNano")
                end_ns = span.get("endTimeUnixNano")
                try:
                    start_ns = int(start_ns)
                    end_ns = int(end_ns)
                except (TypeError, ValueError):
                    rejected += 1
                    continue
                kind = span.get("kind")
                span_kind = _OTLP_KINDS.get(kind, "INTERNAL") if isinstance(kind, int) else "INTERNAL"

                contract: dict[str, Any] = {
                    "trace_id": trace_id,
                    "span_id": span_id,
                    "parent_span_id": _hex_id(span.get("parentSpanId"), 16),
                    "service.name": str(span_service),
                    "span.kind": span_kind,
                    "start_time_ns": start_ns,
                    "end_time_ns": end_ns,
                }
                peer = attrs.get("peer.service")
                if peer:
                    contract["peer.service"] = str(peer)
                spans.append(contract)
                traces_seen = traces_seen or 1

    return spans, traces_seen, rejected


# ---------------------------------------------------------------------------
# The source
# ---------------------------------------------------------------------------

class TraceSource:
    """Reads spans from a trace backend.

    Usage::

        source = TraceSource(endpoint="http://jaeger-query.jaeger.svc.cluster.local")
        result = source.fetch()
        if result.ok:
            edges = traces.graph_from_spans(result.spans)["edges"]

    The HTTP call is injectable (``http_get``) so the source can be tested
    without a backend — and so a live backend can be used unchanged.
    """

    def __init__(
        self,
        endpoint: str | None = None,
        services: list[str] | tuple[str, ...] | None = None,
        *,
        backend: str = "jaeger",
        lookback: str = DEFAULT_LOOKBACK,
        limit: int = DEFAULT_LIMIT,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        http_get: Callable[[str, float], Any] | None = None,
    ) -> None:
        self.endpoint = (endpoint or "").rstrip("/")
        self.services = [s for s in (services or ()) if s]
        self.backend = backend
        self.lookback = lookback
        self.limit = int(limit)
        self.timeout_s = float(timeout_s)
        self._http_get = http_get or _http_get_json

    @property
    def configured(self) -> bool:
        """True when this source has somewhere to read from."""
        return bool(self.endpoint)

    def fetch(self) -> TraceFetchResult:
        """Fetch spans. Never raises; failures come back as a result."""
        if not self.configured:
            return TraceFetchResult(
                backend=self.backend,
                ok=False,
                reason="no trace endpoint configured",
            )
        if not self.services:
            return TraceFetchResult(
                backend=self.backend,
                ok=False,
                reason="no trace services configured",
            )

        converter = (
            otlp_spans_to_contract if self.backend == "otlp"
            else jaeger_spans_to_contract
        )

        if self.backend == "otlp":
            urls = [self.endpoint]
        else:
            urls = jaeger_fetch_urls(
                self.endpoint, self.services, self.lookback, self.limit
            )

        spans: list[dict[str, Any]] = []
        traces_seen = 0
        rejected = 0
        errors: list[str] = []

        for url in urls:
            try:
                payload = self._http_get(url, self.timeout_s)
            except Exception as exc:
                errors.append(f"{url}: {exc}")
                logger.warning("trace fetch failed for %s: %s", url, exc)
                continue
            got, seen, bad = converter(payload)
            spans.extend(got)
            traces_seen += seen
            rejected += bad

        if errors and not spans:
            return TraceFetchResult(
                backend=self.backend,
                ok=False,
                reason="; ".join(errors),
            )
        if errors:
            logger.warning("trace fetch partially failed: %s", "; ".join(errors))

        return TraceFetchResult(
            spans=spans,
            backend=self.backend,
            ok=True,
            reason="; ".join(errors) if errors else None,
            traces=traces_seen,
            spans_seen=len(spans),
            spans_rejected=rejected,
        )


def _http_get_json(url: str, timeout_s: float) -> Any:
    """GET a JSON document. Raises on transport or status failure."""
    import requests

    response = requests.get(url, timeout=timeout_s)
    response.raise_for_status()
    return response.json()


def source_from_env() -> TraceSource | None:
    """Build a TraceSource from the environment, or None when unconfigured.

    Environment:
      RCA_TRACE_ENDPOINT   base URL of the trace backend (required to enable)
      RCA_TRACE_SERVICES   comma-separated services to query
      RCA_TRACE_LOOKBACK   Jaeger lookback window (default 1h)
      RCA_TRACE_LIMIT      max traces per service (default 100)
      RCA_TRACE_TIMEOUT_S  HTTP timeout in seconds (default 5)
      RCA_TRACE_BACKEND    "jaeger" (default) or "otlp"
    """
    endpoint = os.environ.get(ENV_ENDPOINT, "").strip()
    if not endpoint:
        return None
    services = [
        s.strip()
        for s in os.environ.get(ENV_SERVICES, "").split(",")
        if s.strip()
    ]
    if not services:
        services = ["front-end"]
    return TraceSource(
        endpoint=endpoint,
        services=services,
        backend=os.environ.get("RCA_TRACE_BACKEND", "jaeger").strip().lower(),
        lookback=os.environ.get(ENV_LOOKBACK, DEFAULT_LOOKBACK),
        limit=int(os.environ.get(ENV_LIMIT, DEFAULT_LIMIT)),
        timeout_s=float(os.environ.get(ENV_TIMEOUT, DEFAULT_TIMEOUT_S)),
    )


def _selftest():
    """Offline selftest: payload conversion and fetch semantics.

    No backend is contacted — the payloads are shaped like the real ones.
    """
    jaeger_payload = {
        "data": [{
            "traceID": "6f1e2b3c4d5e6f708192a3b4c5d6e7f8",
            "spans": [
                {
                    "traceID": "6f1e2b3c4d5e6f708192a3b4c5d6e7f8",
                    "spanID": "a1b2c3d4e5f60718",
                    "references": [],
                    "startTime": 1731230400000000,
                    "duration": 120000,
                    "tags": [{"key": "span.kind", "value": "server"}],
                    "processID": "p1",
                },
                {
                    "traceID": "6f1e2b3c4d5e6f708192a3b4c5d6e7f8",
                    "spanID": "b2c3d4e5f6071829",
                    "references": [{
                        "refType": "CHILD_OF",
                        "traceID": "6f1e2b3c4d5e6f708192a3b4c5d6e7f8",
                        "spanID": "a1b2c3d4e5f60718",
                    }],
                    "startTime": 1731230400100000,
                    "duration": 90000,
                    "tags": [{"key": "span.kind", "value": "client"},
                             {"key": "peer.service", "value": "orders"}],
                    "processID": "p2",
                },
            ],
            "processes": {
                "p1": {"serviceName": "front-end", "tags": []},
                "p2": {"serviceName": "orders", "tags": []},
            },
        }],
        "errors": None,
    }

    spans, seen, rejected = jaeger_spans_to_contract(jaeger_payload)
    assert seen == 1 and rejected == 0, (seen, rejected)
    assert len(spans) == 2, spans
    assert spans[0]["service.name"] == "front-end"
    assert spans[1]["parent_span_id"] == "a1b2c3d4e5f60718"

    # The converted spans must be usable by the edge derivation.
    from .traces import graph_from_spans

    graph = graph_from_spans(spans)
    assert graph["edges"] == [("front-end", "orders")], graph["edges"]

    # A fetch failure yields no spans and a reason — never invented edges.
    def boom(url, timeout):
        raise RuntimeError("connection refused")

    failed = TraceSource(
        endpoint="http://jaeger-query.jaeger.svc.cluster.local",
        services=["front-end"],
        http_get=boom,
    ).fetch()
    assert failed.ok is False and failed.spans == []
    assert "connection refused" in failed.reason

    ok = TraceSource(
        endpoint="http://jaeger-query.jaeger.svc.cluster.local",
        services=["front-end"],
        http_get=lambda url, timeout: jaeger_payload,
    ).fetch()
    assert ok.ok is True and ok.spans_seen == 2

    print("trace_source selftest OK")


__all__ = [
    "TraceFetchResult",
    "TraceSource",
    "jaeger_spans_to_contract",
    "jaeger_fetch_urls",
    "otlp_spans_to_contract",
    "source_from_env",
]


if __name__ == "__main__":
    _selftest()
