"""Ingestion → TimescaleDB persistence writer.

Input: JSON array on stdin (from aiops.ingest --stdout-json)
Output: Summary on stdout, errors on stderr

Usage:
    echo '[{"ts": 123, "service": "orders", ...}]' | python -m aiops.ingest_watcher

Contract-C mapping:
    ts, service, p95_ms, error_rate, cpu, mem, replicas, rps
    → six rows per record, each metric becomes one row with kind=value

Missing-value policy: NaN, inf, and null metric values are skipped (not stored).
"""
from __future__ import annotations