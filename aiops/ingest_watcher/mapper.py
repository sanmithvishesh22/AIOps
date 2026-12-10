"""Row mapping logic: ingestion JSON → inference table rows.

Each ingestion record produces up to 6 rows (one per metric), skipping NaN/inf values.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any

# Metric field names from Contract-C
METRICS = ["p95_ms", "error_rate", "cpu", "mem", "replicas", "rps"]
MODULE = "ingest"


@dataclass
class IngestionRecord:
    """Validated ingestion record with Contract-C fields."""
    ts: float  # Unix timestamp seconds
    service: str
    p95_ms: float | None
    error_rate: float | None
    cpu: float | None
    mem: float | None
    replicas: float | None
    rps: float | None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "IngestionRecord":
        """Create validated record. Raises KeyError/TypeError on missing/invalid fields."""
        if "ts" not in data:
            raise KeyError("ts")
        if "service" not in data:
            raise KeyError("service")

        raw_ts = data["ts"]
        if isinstance(raw_ts, bool) or not isinstance(raw_ts, (int, float)):
            raise ValueError("ts must be a finite Unix timestamp in seconds")
        ts = float(raw_ts)
        if not math.isfinite(ts):
            raise ValueError("ts must be a finite Unix timestamp in seconds")
        service = data["service"]
        if not isinstance(service, str) or not service.strip():
            raise ValueError("service must be a non-empty string")

        # JSON metric fields are numbers or null; invalid types are gaps, not values.
        def parse_metric(name: str) -> float | None:
            val = data.get(name)
            if val is None or isinstance(val, bool) or not isinstance(val, (int, float)):
                return None
            fval = float(val)
            if not math.isfinite(fval):
                return None
            return fval

        return cls(
            ts=ts,
            service=service,
            p95_ms=parse_metric("p95_ms"),
            error_rate=parse_metric("error_rate"),
            cpu=parse_metric("cpu"),
            mem=parse_metric("mem"),
            replicas=parse_metric("replicas"),
            rps=parse_metric("rps"),
        )


def map_record(record: IngestionRecord) -> list[dict]:
    """Map one validated ingestion record to up to 6 inference rows.

    Skips metrics with None values (NaN, inf, or missing per ingestion contract).
    Returns dicts compatible with store.normalize() and store.write().
    """
    rows = []

    metric_map = [
        ("p95_ms", record.p95_ms),
        ("error_rate", record.error_rate),
        ("cpu", record.cpu),
        ("mem", record.mem),
        ("replicas", record.replicas),
        ("rps", record.rps),
    ]

    for kind, value in metric_map:
        if value is None or (isinstance(value, float) and (math.isnan(value) or math.isinf(value))):
            continue  # Skip NaN/inf/null per documented gap policy
        rows.append({
            "ts": record.ts,
            "module": MODULE,
            "service": record.service,
            "kind": kind,
            "value": value,
            "meta": None,
        })

    return rows


def map_json_records(json_array: list[dict]) -> tuple[list[dict], int, int, int]:
    """Map a JSON array of ingestion records to inference rows.

    Returns:
        (rows, total_input_records, skipped_metrics, produced_rows)
        - rows: list of dicts for store.write()
        - total_input_records: number of input JSON records
        - skipped_metrics: number of NaN/inf/null metric values skipped
        - produced_rows: number of rows successfully mapped for insertion
    """
    all_rows = []
    total_metrics = 0
    skipped_metrics = 0

    for record_dict in json_array:
        record = IngestionRecord.from_dict(record_dict)
        rows = map_record(record)

        # Count skipped metrics
        for metric in METRICS:
            total_metrics += 1
            if getattr(record, metric) is None:
                skipped_metrics += 1

        all_rows.extend(rows)

    return all_rows, total_metrics, skipped_metrics, len(all_rows)
