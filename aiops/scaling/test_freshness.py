"""M3.3 — forecast freshness guard for the scaler decision boundary.

The invariant under test: stale input data MUST NOT drive a scaling
decision. The reference clock is the wall clock (or an explicitly injected
``now_ts``) -- never the frame's own timestamps. A frame-relative clock is the
bug M3.3 exists to prevent: it makes every frame look fresh by construction.
"""
from __future__ import annotations

import time

import pandas as pd

from aiops.forecasting.from_db import validate_frame_freshness
from aiops.scaling.controller import ScalerController
from aiops.scaling.k8s import MockScaleClient

HORIZON_S = 120  # aiops.forecasting.config.HORIZON_S


def _frame(latest_ts: float, n: int = 3) -> pd.DataFrame:
    """A front-end frame whose newest observation is ``latest_ts``."""
    return pd.DataFrame({
        "ts": [latest_ts - 15.0 * (n - 1 - i) for i in range(n)],
        "service": ["front-end"] * n,
        "rps": [200.0, 210.0, 220.0],
    })


def _controller(client: MockScaleClient) -> ScalerController:
    return ScalerController(
        client, anchor_rps=42.0, services=("front-end",),
    )


def test_default_clock_rejects_a_stale_frame():
    """A frame older than the input-age threshold must not reach the policy."""
    client = MockScaleClient(current={"front-end": 2})
    run = _controller(client).run(_frame(time.time() - 3600.0), apply=True)

    assert run.outcomes[0].target is None
    assert "freshness_rejected" in run.outcomes[0].reason
    assert run.outcomes[0].error
    assert run.rows == []
    assert not client.calls, "stale data must never trigger a scale"


def test_default_clock_accepts_a_fresh_frame():
    """Data inside the input-age threshold still scales."""
    client = MockScaleClient(current={"front-end": 2})
    frame = _frame(time.time() - 10.0)
    run = _controller(client).run(frame, apply=True)

    assert run.outcomes[0].target == 8
    assert run.applied == ["front-end"]
    assert len(client.calls) == 1


def test_injected_clock_decides_freshness():
    """``now_ts`` is the injected clock: an old frame is fresh when the caller
    says it was produced just now, and stale when the caller says otherwise."""
    frame = _frame(5030.0)
    client = MockScaleClient(current={"front-end": 2})
    run = _controller(client).run(frame, now_ts=5030.0)
    assert run.outcomes[0].target == 8, "fresh data must reach the policy"

    client2 = MockScaleClient(current={"front-end": 2})
    stale = _controller(client2).run(frame, now_ts=5030.0 + 10 * HORIZON_S)
    assert stale.outcomes[0].target is None
    assert "freshness_rejected" in stale.outcomes[0].reason
    assert not client2.calls


def test_frame_relative_clock_is_not_used_for_freshness():
    """Regression: the reference clock must not be the frame's own max ts.

    Judging freshness against ``frame["ts"].max()`` makes every frame fresh
    by construction, which is how stale data used to reach the scaler.
    """
    now = time.time()
    frame = _frame(now - 3600.0)

    # Frame-relative reference (the old bug): looks perfectly fresh.
    relative = validate_frame_freshness(
        frame, execution_ts=float(frame["ts"].max()) * 1_000_000_000
    )
    assert relative.all_fresh is True

    # Wall-clock reference: the same frame is an hour old.
    absolute = validate_frame_freshness(frame, execution_ts=now * 1_000_000_000)
    assert absolute.all_fresh is False
    assert absolute.services["front-end"].valid is False
    assert "input age" in (absolute.services["front-end"].reason or "")


def test_input_age_boundary_is_horizon_seconds():
    """The input-age threshold is exactly HORIZON_S (1x horizon)."""
    now = time.time()
    at_limit = validate_frame_freshness(
        _frame(now - HORIZON_S + 1.0), execution_ts=now * 1_000_000_000
    )
    assert at_limit.all_fresh is True

    over_limit = validate_frame_freshness(
        _frame(now - HORIZON_S - 1.0), execution_ts=now * 1_000_000_000
    )
    assert over_limit.all_fresh is False
