"""D3-002.5 — per-service forecast pipeline, baseline comparison, rows.

``run_forecast`` walks a Contract-C frame, forecasts the p95 (or load) column
per service with the main model plus both baselines, backtests all three on
the identical anchor × step grid (no lookahead: each anchor's model is fit on
``series[:t+1]`` only), and exposes the comparison + Contract-A-ready state.

``assert_main_beats_baselines`` is the loud QA-004-style gate: every compared
service must beat BOTH baselines with a baseline missing → ValueError, worse
than a baseline → AssertionError. Comparison output is instrument-quality —
it characterizes the instrument on a fixture; it is never a §9 measurement
and never a reliability proof.

M3.3 — Forecast Freshness Validation:
Maximum forecast age: 2 × HORIZON_S (execution-time age threshold)
Maximum input age: 1 × HORIZON_S (source-input age threshold)
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import numpy as np
import pandas as pd

from ..core import config as core_config
from . import config
from .baselines import SeasonalNaive, TreeBaseline
from .model import ForecastResult, SeasonalForecaster

N_BACKTEST_ANCHORS = 8  # lane mechanic: most recent valid anchors in the comparison


def service_series(frame: pd.DataFrame, service: str, column: str = "p95_ms") -> np.ndarray:
    """The per-service sample series in ts order (NaN gaps stay NaN, PS-6)."""
    if frame is None or frame.empty:
        raise ValueError("forecast frame is empty")
    if column not in frame.columns:
        raise ValueError(f"frame lacks forecast column {column!r}")
    sub = frame[frame["service"] == service]
    if sub.empty:
        raise ValueError(f"missing service {service!r} in forecast frame")
    sub = sub.sort_values(["ts"], kind="mergesort")
    return sub[column].to_numpy(dtype=float)


# ---------------------------------------------------------------------------
# apples-to-apples backtest grid
# ---------------------------------------------------------------------------
def backtest_anchors(n: int, steps: int, n_anchors: int = N_BACKTEST_ANCHORS) -> list[int]:
    """Most recent ``n_anchors`` anchor positions where the full ``steps``-step
    path has observable ground truth (anchor t predicts y[t+1..t+steps]).
    Spaced one step apart; deterministic; identical for every model."""
    last = n - steps - 1
    first = last - n_anchors + 1
    if first < 0:
        raise ValueError(
            f"insufficient history for backtest: need >= {steps + n_anchors} "
            f"samples + season margin, got {n}"
        )
    return list(range(first, last + 1))


def _error(kind: str, true: np.ndarray, pred: np.ndarray) -> float:
    true = np.asarray(true, dtype=float)
    pred = np.asarray(pred, dtype=float)
    if true.shape != pred.shape:
        raise ValueError(f"alignment mismatch: {true.shape} vs {pred.shape}")
    d = true - pred
    if kind == "mae":
        return float(np.mean(np.abs(d)))
    if kind == "rmse":
        return float(np.sqrt(np.mean(d ** 2)))
    if kind == "smape":
        denom = np.abs(true) + np.abs(pred)
        terms = np.where(denom == 0.0, 0.0, 2.0 * np.abs(d) / denom)
        return float(np.mean(terms))
    raise ValueError(f"unknown error metric {kind!r}")


def compare_models(
    series: np.ndarray,
    forecaster: SeasonalForecaster,
    seed: int | None = None,
    metric: str | None = None,
    n_anchors: int = N_BACKTEST_ANCHORS,
) -> dict:
    """Backtest main + both baselines over the SAME anchors × steps grid.

    Every model is re-fit per anchor on a truncated series (no lookahead).
    Returns per-model error, the model labels actually used, and the grid.
    """
    metric = str(config.ERROR_METRIC if metric is None else metric).lower()
    if metric not in {"mae", "rmse", "smape"}:
        raise ValueError(f"unknown error metric {metric!r}")
    steps = forecaster.horizon_s // forecaster.cadence_s
    if forecaster.horizon_s % forecaster.cadence_s:
        steps += 1
    n = int(np.asarray(series).size)
    anchors = backtest_anchors(n, steps, n_anchors)

    season_m = forecaster.season_m
    tree_seed = int(config.SEED if seed is None else seed)

    paths = {"main": [], "snaive": [], "tree": []}
    for anchor in anchors:
        hist = np.asarray(series[: anchor + 1], dtype=float)
        paths["main"].append(forecaster.forecast(hist))
        snv = SeasonalNaive(season_m).fit(hist)
        paths["snaive"].append(
            ForecastResult(snv.forecast_path(steps), snv.model, snv.fallback, 0, False, None, steps)
        )
        tr = TreeBaseline(season_m, steps, tree_seed).fit(hist)
        paths["tree"].append(
            ForecastResult(tr.forecast_path(steps), tr.model, tr.fallback, 0, False, None, steps)
        )

    truth = {
        (a, k): np.asarray(series[a + k], dtype=float)
        for a in anchors
        for k in range(steps)
    }
    out: dict = {"metric": metric, "anchors": anchors, "steps": steps, "errors": {}}
    for name, results in paths.items():
        pairs_t, pairs_p = [], []
        models, fallbacks = set(), set()
        for res, a in zip(results, anchors):
            models.add(res.model)
            fallbacks.add(res.fallback)
            for k in range(steps):
                pairs_t.append(truth[(a, k)])
                pairs_p.append(float(res.values[k]))
        out["errors"][name] = _error(
            metric, np.asarray(pairs_t), np.asarray(pairs_p)
        )
        out.setdefault("models", {})[name] = sorted(models)
        out.setdefault("fallbacks", {})[name] = sorted(fallbacks)
    return out


def assert_main_beats_baselines(comparisons: dict[str, dict | None]) -> None:
    """QA gate (D3-002.5 / QA-004.2): main must beat BOTH baselines.

    Fails loud: a missing baseline metric → ValueError; main not strictly
    better → AssertionError naming the services that failed.
    """
    failed, compared = [], 0
    for service, cmpn in comparisons.items():
        if cmpn is None:
            continue  # skipped backtest (too little history) is reported, not asserted
        compared += 1
        errs = cmpn["errors"]
        for baseline in ("snaive", "tree"):
            if baseline not in errs:
                raise ValueError(
                    f"{service}: missing baseline {baseline!r} -- comparison is "
                    "not apples-to-apples; refusing to certify"
                )
        metric = cmpn["metric"]
        e_main = errs["main"]
        if not (e_main < errs["snaive"] and e_main < errs["tree"]):
            failed.append(
                f"{service}: main {metric}={e_main:.4f} vs snaive="
                f"{errs['snaive']:.4f} tree={errs['tree']:.4f}"
            )
    if compared == 0:
        raise ValueError("no service had enough history for the baseline comparison")
    if failed:
        raise AssertionError(
            "main forecast must beat BOTH baselines on the fixture; failed: "
            + "; ".join(failed)
        )


# ---------------------------------------------------------------------------
# pipeline over a frame
# ---------------------------------------------------------------------------
@dataclass
class ServiceForecast:
    """Everything forecast-knowable for one service at its newest timestamp."""

    service: str
    anchor_ts: float
    n_history: int
    main: ForecastResult
    snaive: ForecastResult
    tree: ForecastResult
    comparison: dict | None = field(default=None)


@dataclass(frozen=True)
class ForecastRun:
    """One D3-002 run over a Contract-C frame (instrument-quality output)."""

    per_service: dict[str, ServiceForecast]
    horizon_s: int
    cadence_s: int
    season_s: int
    metric: str
    provisional: bool = True
    instrument_quality: bool = True
    forecast_column: str = "p95_ms"

    @property
    def comparisons(self) -> dict[str, dict | None]:
        return {s: sf.comparison for s, sf in self.per_service.items()}

    def metrics(self) -> dict:
        """Aggregate view for the CLI/selftest/QA-004 (kept deterministic)."""
        services = {}
        for name, sf in self.per_service.items():
            services[name] = {
                "model_main": sf.main.model,
                "main_fallback": sf.main.fallback,
                "snaive_fallback": sf.snaive.fallback,
                "tree_fallback": sf.tree.fallback,
                "history_samples": sf.n_history,
                "comparison": (
                    None if sf.comparison is None else dict(sf.comparison["errors"])
                ),
            }
        vals = [sf.comparison["errors"] for sf in self.per_service.values()
                if sf.comparison is not None]
        mean = {
            f"mean_err_{k}": float(np.mean([v[k] for v in vals]))
            for k in ("main", "snaive", "tree")
        } if vals else {}
        return {
            "horizon_s": self.horizon_s,
            "cadence_s": self.cadence_s,
            "season_s": self.season_s,
            "metric": self.metric,
            "services": services,
            "n_compared": len(vals),
            **mean,
            "provisional": self.provisional,
            "instrument_quality": self.instrument_quality,
        }


# ---------------------------------------------------------------------------
# M3.3 — Forecast Freshness Validation
# ---------------------------------------------------------------------------

class FreshnessError(Exception):
    """Raised when a forecast fails freshness validation."""
    pass


@dataclass(frozen=True)
class FreshnessResult:
    """Result of forecast freshness validation."""

    valid: bool
    forecast_age_s: float | None  # Age of forecast timestamp from execution time
    input_age_s: float | None  # Age of source input from latest input
    forecast_ts: float | None  # Forecast timestamp
    latest_input_ts: float | None  # Latest input timestamp
    reason: str | None = None  # Failure reason if not valid

    @property
    def is_missing(self) -> bool:
        """True if forecast is missing (not available)."""
        return self.forecast_ts is None

    @property
    def is_stale_execution(self) -> bool:
        """True if forecast is stale relative to current execution time."""
        if not self.valid or self.forecast_age_s is None:
            return False
        max_age = self._get_horizon() * 2  # 2 × HORIZON_S
        return self.forecast_age_s > max_age

    @property
    def is_stale_input(self) -> bool:
        """True if source input is stale relative to latest input."""
        if not self.valid or self.input_age_s is None:
            return False
        max_age = self._get_horizon()  # 1 × HORIZON_S
        return self.input_age_s > max_age

    def _get_horizon(self) -> float:
        """Get the horizon threshold from config."""
        return float(config.HORIZON_S)


def validate_forecast_freshness(
    forecast_ts: float | None,
    latest_input_ts: float | None,
    execution_ts: float | None = None,
    horizon_s: int | None = None,
    *,
    strict: bool = False,
) -> FreshnessResult:
    """Validate the freshness of a forecast against execution time and input age.

    Freshness Policy (M3.3):
    1. Execution age: forecast_ts must be >= now - (2 × HORIZON_S)
    2. Input age: latest_input must be >= forecast_ts - HORIZON_S

    Args:
        forecast_ts: Timestamp of when the forecast was generated (UTC nanoseconds)
        latest_input_ts: Timestamp of the latest input data used (UTC nanoseconds)
        execution_ts: Current execution/reference time (UTC nanoseconds). If None, uses current time.
        horizon_s: Forecast horizon in seconds. If None, uses config.HORIZON_S.
        strict: If True, raises FreshnessError on failure. If False, returns FreshnessResult.

    Returns:
        FreshnessResult with validation outcome and timing information.

    Raises:
        FreshnessError: if strict=True and forecast is not fresh.
    """
    if horizon_s is None:
        horizon_s = int(config.HORIZON_S)
    horizon_ns = float(horizon_s) * 1_000_000_000  # Convert to nanoseconds

    if execution_ts is None:
        execution_ts = datetime.now(timezone.utc).timestamp() * 1_000_000_000

    # Validate timestamps are finite
    if forecast_ts is not None and not math.isfinite(forecast_ts):
        if strict:
            raise FreshnessError("forecast_ts is not finite")
        return FreshnessResult(
            valid=False,
            forecast_age_s=None,
            input_age_s=None,
            forecast_ts=None,
            latest_input_ts=latest_input_ts,
            reason="forecast_ts not finite",
        )

    if latest_input_ts is not None and not math.isfinite(latest_input_ts):
        if strict:
            raise FreshnessError("latest_input_ts is not finite")
        return FreshnessResult(
            valid=False,
            forecast_age_s=None,
            input_age_s=None,
            forecast_ts=forecast_ts,
            latest_input_ts=None,
            reason="latest_input_ts not finite",
        )

    # Missing forecast
    if forecast_ts is None:
        if strict:
            raise FreshnessError("forecast is missing")
        return FreshnessResult(
            valid=False,
            forecast_age_s=None,
            input_age_s=None,
            forecast_ts=None,
            latest_input_ts=latest_input_ts,
            reason="forecast missing",
        )

    # Missing input
    if latest_input_ts is None:
        if strict:
            raise FreshnessError("latest input is missing")
        return FreshnessResult(
            valid=False,
            forecast_age_s=None,
            input_age_s=None,
            forecast_ts=forecast_ts,
            latest_input_ts=None,
            reason="latest input missing",
        )

    # Calculate ages (convert nanoseconds to seconds)
    # forecast_age_s: how old is the forecast from execution perspective
    forecast_age_s = (execution_ts - forecast_ts) / 1_000_000_000
    # input_age_s: how old was the input when the forecast was made
    # This measures the staleness of the source data
    input_age_s = (forecast_ts - latest_input_ts) / 1_000_000_000

    # Check freshness policies
    max_execution_age_s = horizon_s * 2  # 2 × HORIZON_S
    max_input_age_s = horizon_s  # 1 × HORIZON_S

    # Validation logic
    is_valid = True
    reason = None

    if forecast_age_s < 0:
        # Future timestamp
        is_valid = False
        reason = f"forecast_ts is in the future: {forecast_age_s:.3f}s ahead"
    elif forecast_age_s > max_execution_age_s:
        is_valid = False
        reason = (
            f"forecast age {forecast_age_s:.1f}s exceeds execution threshold "
            f"{max_execution_age_s:.0f}s (2×HORIZON_S)"
        )
    elif input_age_s < 0:
        # Input is from the future (invalid)
        is_valid = False
        reason = f"input is from the future: {input_age_s:.3f}s ahead"
    elif input_age_s > max_input_age_s:
        is_valid = False
        reason = (
            f"input age {input_age_s:.1f}s exceeds threshold "
            f"{max_input_age_s:.0f}s (1×HORIZON_S)"
        )

    result = FreshnessResult(
        valid=is_valid,
        forecast_age_s=forecast_age_s,
        input_age_s=input_age_s,
        forecast_ts=forecast_ts,
        latest_input_ts=latest_input_ts,
        reason=reason,
    )

    if strict and not is_valid:
        raise FreshnessError(reason or "forecast not fresh")

    return result


def validate_forecast_freshness_for_run(
    run: ForecastRun,
    execution_ts: float | None = None,
) -> dict[str, FreshnessResult]:
    """Validate freshness for all services in a forecast run.

    Args:
        run: The ForecastRun object to validate.
        execution_ts: Current execution/reference time (nanoseconds). If None, uses now.

    Returns:
        Dict mapping service names to FreshnessResult.
    """
    results = {}

    for service, sf in run.per_service.items():
        # Forecast timestamp is the anchor_ts for the service
        # The latest input is the max ts in the service's history
        forecast_ts = sf.anchor_ts

        # For each service, calculate the latest input time
        # This would come from the original frame - for now we use anchor_ts
        # In production, this would compare against the actual data source timestamps
        latest_input_ts = sf.anchor_ts  # Simplified: use anchor as latest input

        results[service] = validate_forecast_freshness(
            forecast_ts=forecast_ts,
            latest_input_ts=latest_input_ts,
            execution_ts=execution_ts,
            horizon_s=run.horizon_s,
        )

    return results


@dataclass
class ForecastWithQuality:
    """A forecast result with freshness and quality validation status."""

    run: ForecastRun
    freshness_results: dict[str, FreshnessResult]
    quality_results: dict[str, bool | str]  # True = pass, error message = fail

    @property
    def all_fresh(self) -> bool:
        """True if all forecasts pass freshness validation."""
        return all(r.valid for r in self.freshness_results.values())

    @property
    def all_quality_pass(self) -> bool:
        """True if all forecasts pass quality gate."""
        return all(
            v is True for v in self.quality_results.values()
        ) and len(self.quality_results) > 0

    def get_stale_services(self) -> list[str]:
        """Get list of services with stale forecasts."""
        return [
            s for s, r in self.freshness_results.items()
            if not r.valid or r.is_stale_execution or r.is_stale_input
        ]


def _as_result(model_label: str, fallback: str, values, steps: int) -> ForecastResult:
    return ForecastResult(values, model_label, fallback, 0, False, None, steps)


def run_forecast(
    frame: pd.DataFrame,
    column: str = "p95_ms",
    forecaster: SeasonalForecaster | None = None,
    seed: int | None = None,
) -> ForecastRun:
    """Forecast every service in ``frame`` on ``column`` with main + baselines."""
    if frame is None or frame.empty:
        raise ValueError("forecast frame is empty")
    if column not in frame.columns:
        raise ValueError(f"frame lacks forecast column {column!r}")
    fc = forecaster or SeasonalForecaster()
    tree_seed = int(config.SEED if seed is None else seed)
    steps = fc.horizon_s // fc.cadence_s + (1 if fc.horizon_s % fc.cadence_s else 0)

    per_service: dict[str, ServiceForecast] = {}
    for service in sorted(frame["service"].astype(str).unique()):
        series = service_series(frame, service, column)
        n = int(series.size)

        main = fc.forecast(series)
        snv = SeasonalNaive(fc.season_m).fit(series)
        snaive_path = snv.forecast_path(steps)              # evaluate BEFORE reading state
        snaive = _as_result(snv.model, snv.fallback, snaive_path, steps)
        tr = TreeBaseline(fc.season_m, steps, tree_seed).fit(series)
        tree_path = tr.forecast_path(steps)                 # degrades iff fallback is set
        tree = _as_result(tr.model, tr.fallback, tree_path, steps)

        comparison: dict | None = None
        try:
            comparison = compare_models(series, fc, seed=tree_seed)
        except ValueError:   # documented skip: too little history to compare
            comparison = None

        anchor_ts = float(
            frame.loc[frame["service"] == service, "ts"].max()
        )
        per_service[service] = ServiceForecast(
            service=str(service),
            anchor_ts=anchor_ts,
            n_history=n,
            main=main,
            snaive=snaive,
            tree=tree,
            comparison=comparison,
        )

    return ForecastRun(
        per_service=per_service,
        horizon_s=fc.horizon_s,
        cadence_s=fc.cadence_s,
        season_s=fc.season_s,
        metric=str(config.ERROR_METRIC),
        forecast_column=column,
    )


__all__ = [
    "ServiceForecast",
    "ForecastRun",
    "ForecastWithQuality",
    "FreshnessResult",
    "FreshnessError",
    "N_BACKTEST_ANCHORS",
    "assert_main_beats_baselines",
    "backtest_anchors",
    "compare_models",
    "run_forecast",
    "service_series",
    "validate_forecast_freshness",
    "validate_forecast_freshness_for_run",
]
