"""Rebuild Contract-C histories from persisted ingestion inference rows.

M3.3 — Forecast Freshness Integration:
Functions in this module validate forecast freshness before use in production
scaling decisions. The freshness policy uses:
- Execution age threshold: 2 × HORIZON_S (forecast must be recent)
- Input age threshold: 1 × HORIZON_S (source data must be recent)
"""
from __future__ import annotations

import math
import time

import numpy as np
import pandas as pd

from ..core import store
from ..ingestion import COLUMNS
from . import config
from .pipeline import FreshnessResult, validate_forecast_freshness

KINDS = ("p95_ms", "error_rate", "cpu", "mem", "replicas", "rps")


def build_frame(rows_by_kind: dict[str, list[dict]]) -> pd.DataFrame:
    """Pivot exact (timestamp, service) observations; absent cells stay NaN."""
    values: dict[tuple[float, str], dict[str, float]] = {}
    seen: set[tuple[float, str, str]] = set()
    for kind in KINDS:
        for row in rows_by_kind.get(kind, []):
            if row.get("module") != "ingest" or row.get("kind") != kind:
                raise ValueError(f"unexpected database row for ingestion kind {kind!r}")
            try:
                ts = float(row["ts"])
                service = row["service"]
                value = row.get("value")
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(f"invalid ingestion row for kind {kind!r}") from exc
            if not math.isfinite(ts) or not isinstance(service, str) or not service:
                raise ValueError(f"invalid timestamp or service for kind {kind!r}")
            key = (ts, service, kind)
            if key in seen:
                raise ValueError(
                    f"duplicate ingestion observation: ts={ts}, service={service!r}, kind={kind!r}"
                )
            seen.add(key)
            try:
                numeric = np.nan if value is None else float(value)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"invalid value for kind {kind!r}") from exc
            if not math.isfinite(numeric):
                numeric = np.nan
            values.setdefault((ts, service), {})[kind] = numeric

    if not values:
        return pd.DataFrame(columns=COLUMNS)
    records = [
        {"ts": ts, "service": service, **metrics}
        for (ts, service), metrics in values.items()
    ]
    return (pd.DataFrame(records).reindex(columns=COLUMNS)
            .sort_values(["ts", "service"], kind="mergesort")
            .reset_index(drop=True))


def fetch_frame(window_min: int, now: float | None = None) -> pd.DataFrame:
    """Read all six ingestion kinds over one fixed Unix-time lookback boundary."""
    if window_min <= 0:
        raise ValueError("window_min must be positive")
    since = (time.time() if now is None else float(now)) - int(window_min) * 60
    return build_frame({
        kind: store.recent("ingest", kind, since=since) for kind in KINDS
    })


def latest_contiguous_frame(
    frame: pd.DataFrame,
    column: str,
    cadence_s: int = config.STEP_S,
) -> tuple[pd.DataFrame, dict[str, dict]]:
    """Keep each service's latest finite, cadence-contiguous target segment."""
    if column not in frame.columns:
        raise ValueError(f"frame lacks forecast column {column!r}")
    if cadence_s <= 0:
        raise ValueError("cadence_s must be positive")

    selected, diagnostics = [], {}
    required = config.SEASON_M + config.MIN_TAIL_STEPS
    for service, group in frame.groupby("service", sort=True):
        group = group.sort_values("ts", kind="mergesort")
        target = pd.to_numeric(group[column], errors="coerce").to_numpy(dtype=float)
        valid = np.flatnonzero(np.isfinite(target))
        intervals = np.diff(group.loc[np.isfinite(target), "ts"].to_numpy(dtype=float))
        irregular = int(sum(
            not math.isclose(float(delta), float(cadence_s), rel_tol=0.0, abs_tol=1e-5)
            for delta in intervals
        ))
        segments: list[list[int]] = []
        for idx in valid:
            if (not segments or not math.isclose(
                float(group.iloc[idx]["ts"] - group.iloc[segments[-1][-1]]["ts"]),
                float(cadence_s), rel_tol=0.0, abs_tol=1e-5,
            )):
                segments.append([int(idx)])
            else:
                segments[-1].append(int(idx))

        segment = segments[-1] if segments else []
        diagnostics[str(service)] = {
            "observed_rows": int(len(group)),
            "finite_target_rows": int(len(valid)),
            "selected_rows": int(len(segment)),
            "discarded_finite_rows": int(len(valid) - len(segment)),
            "irregular_intervals": irregular,
            "missing_target_rows": int(len(group) - len(valid)),
            "status": (
                "no_finite_target" if not segment else
                "short_history" if len(segment) < required else "ready"
            ),
        }
        if segment:
            selected.append(group.iloc[segment])

    if not selected:
        return pd.DataFrame(columns=COLUMNS), diagnostics
    result = pd.concat(selected, ignore_index=True)
    return result.reindex(columns=COLUMNS).sort_values(
        ["ts", "service"], kind="mergesort"
    ).reset_index(drop=True), diagnostics


__all__ = ["KINDS", "build_frame", "fetch_frame", "latest_contiguous_frame",
           "validate_frame_freshness", "FrameFreshnessResult"]


class FrameFreshnessResult:
    """Result of frame freshness validation for all services.

    Attributes:
        all_fresh: True if all services have fresh forecasts
        services: Dict mapping service names to FreshnessResult
        stale_services: List of services with stale forecasts
        missing_services: List of services with missing data
    """

    def __init__(
        self,
        all_fresh: bool,
        services: dict[str, FreshnessResult],
        execution_ts: float,
        horizon_s: int,
    ):
        self.all_fresh = all_fresh
        self.services = services
        self.execution_ts = execution_ts
        self.horizon_s = horizon_s
        self.stale_services = [
            s for s, r in services.items()
            if r.valid and (r.is_stale_execution or r.is_stale_input)
        ]
        self.missing_services = [
            s for s, r in services.items()
            if not r.valid or r.is_missing
        ]

    def __repr__(self) -> str:
        return (
            f"FrameFreshnessResult(all_fresh={self.all_fresh}, "
            f"stale={self.stale_services}, missing={self.missing_services})"
        )

    def fresh(self) -> tuple[bool, str | None]:
        """Check if all forecasts in the frame are fresh.

        Returns:
            Tuple of (is_fresh, reason) where reason is None if fresh,
            or a descriptive message if stale/missing/invalid.
        """
        if self.all_fresh:
            return True, None

        # Provide specific reason for rejection
        if self.missing_services:
            return False, f"missing forecasts for: {', '.join(sorted(self.missing_services))}"
        if self.stale_services:
            return False, f"stale forecasts for: {', '.join(sorted(self.stale_services))}"

        # Fallback for any other validation failures
        invalid = [s for s, r in self.services.items() if not r.valid]
        if invalid:
            reasons = []
            for svc in invalid:
                r = self.services[svc]
                if not r.valid:
                    reasons.append(f"{svc}: {r.reason}")
            return False, "; ".join(reasons)

        return False, "unknown validation failure"


def validate_frame_freshness(
    frame: pd.DataFrame,
    execution_ts: float | None = None,
    horizon_s: int | None = None,
    column: str = "ts",
) -> FrameFreshnessResult:
    """Validate freshness of the input data in a forecast frame.

    M3.3 — Forecast Freshness Validation:
    The frame holds the INPUT observations a forecast is built from. The
    forecast itself is assumed to be produced at ``execution_ts``, so:

    - Execution age: the forecast was produced at the reference time (0 s old)
    - Input age: the newest observation in the frame is no older than
      HORIZON_S (1 × HORIZON_S) at the reference time

    The reference time is the wall clock (or an explicitly injected
    ``execution_ts``). It is NEVER derived from the frame: a frame-relative
    reference makes every frame look fresh by construction, which would let
    stale data drive a scaling decision.

    Args:
        frame: DataFrame with service and timestamp columns
        execution_ts: Reference time (nanoseconds). If None, uses the wall clock.
        horizon_s: Forecast horizon in seconds. If None, uses config.HORIZON_S.
        column: Column name for timestamps (default: "ts")

    Returns:
        FrameFreshnessResult with validation status per service
    """
    if execution_ts is None:
        execution_ts = time.time() * 1_000_000_000  # Convert to nanoseconds
    if horizon_s is None:
        horizon_s = int(config.HORIZON_S)

    services_result: dict[str, FreshnessResult] = {}

    if frame.empty or column not in frame.columns:
        # Empty frame - all services miss data
        return FrameFreshnessResult(
            all_fresh=False,
            services={},
            execution_ts=execution_ts,
            horizon_s=horizon_s,
        )

    for service in frame["service"].unique():
        svc_frame = frame[frame["service"] == service]
        if svc_frame.empty:
            continue

        latest_ts = float(svc_frame[column].max())
        latest_ts_ns = latest_ts * 1_000_000_000  # Convert to nanoseconds

        # The forecast is generated at the reference time, so the meaningful
        # age is the input age: how old the newest observation is when the
        # forecast is produced.
        result = validate_forecast_freshness(
            forecast_ts=execution_ts,
            latest_input_ts=latest_ts_ns,
            execution_ts=execution_ts,
            horizon_s=horizon_s,
        )
        services_result[str(service)] = result

    all_fresh = all(r.valid for r in services_result.values())

    return FrameFreshnessResult(
        all_fresh=all_fresh,
        services=services_result,
        execution_ts=execution_ts,
        horizon_s=horizon_s,
    )
