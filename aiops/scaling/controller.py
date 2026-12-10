"""D3-003.5 — the scaler controller: decide, wait, clamp, apply, write.

Per managed service (SCALER_SERVICES, default scope front-end per Decision 1):

  1. read current replicas from the scale client
  2. forecast load: per-service RPS at horizon H (reuses the forecast module's
     deterministic forecaster on the ``rps`` column; the safe scalar is the
     MAX over the horizon path, chosen predeclared below)
  3. policy: ``desired_replicas`` — pure map, fail-closed on missing anchor
  4. cooldown gate (up 30 s / down 300 s)
  5. bounds clamp (PS-3) — and the apply boundary re-clamps (D3-003.4)
  6. apply via the mockable scale client, retry-with-backoff; a service that
     keeps failing ABORTS the whole apply batch (never a half-applied set —
     k8s is not transactional, so the guarantee is: stop, log exact state,
     leave the remaining services untouched, recover on replay)
  7. write one ``scaler/replicas_target`` Contract-A row with
     meta={current, reason, cooldown_s, bounds, seed} (spec'd by D3-003.5)

Writes are deterministic per decision so a replay reproduces rows byte-for-byte
(PS-2/PS-4); cross-run de-duplication needs the store-side unique key already
requested by predict (Contract-A change, recorded not implemented here).

M3.4 — Lease Persistence Integration:
The controller supports optional Kubernetes Lease-backed cooldown persistence.
When ``use_lease`` is True, cooldown state is read from/written to Lease objects
in the cluster. Fail-closed semantics: a lease READ FAILURE (API error, auth,
timeout, or MALFORMED persisted state) blocks ``--apply``; only a confirmed
absence (404) is treated as "no cooldown".

The Lease records the action lifecycle, so a crash is visible to the next
process: ``pending_action`` is written BEFORE the scale and cleared to
``completed_action`` AFTER it. A lease that still says ``pending_action``
(or ``needs_recovery``) blocks the next apply until an operator reconciles.
The write is resource-version guarded, so two controllers cannot silently
overwrite each other's state.

Run scalable rows are **instrument-quality mechanics** until D3-000.7 freezes
the ⚙️ capacity anchor: without one the controller refuses scored mode and
writes nothing.
"""
from __future__ import annotations

import logging
import os
import socket
import time
from dataclasses import dataclass, field
from typing import Callable

import numpy as np
import pandas as pd

from ..core import store
from ..forecasting.model import ForecastResult, SeasonalForecaster
from ..forecasting.pipeline import service_series
from . import config
from .cooldown import CooldownState, clamp_bounds, gate_scale, resolve_direction
from .k8s import ScaleAPIError, ScaleClient
from .lease import LeaseState
from .policy import ScaleDecision, desired_replicas

logger = logging.getLogger("aiops.scaler")

MODULE = "scaler"
KIND = "replicas_target"


def _store_write(rows: list[dict]) -> int:
    store.normalize(rows)
    return store.write_idempotent(rows)


@dataclass
class ServiceOutcome:
    """What the controller did (or refused) for one service."""
    service: str
    current: int
    forecast_rps: float | None
    target: int | None
    reason: str
    scaled: bool
    error: str | None = None


@dataclass
class ScaleRun:
    """One controller pass: decidable + auditable."""
    outcomes: list[ServiceOutcome] = field(default_factory=list)
    rows: list[dict] = field(default_factory=list)
    applied: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def refused(self) -> int:
        return sum(1 for o in self.outcomes if o.target is None and o.error)


class ScalerControllerError(Exception):
    """Apply batch aborted (fail-stop, exactly-once log: PS-3/PS-4)."""


class ScalerController:
    """Wires forecast → policy → cooldown → (clamped) apply → inference rows.

    M3.4 Integration: Optional Lease-backed cooldown persistence.
    When use_lease=True, reads initial state from Lease and persists updated
    state. Fail-closed semantics: a read failure (or malformed state) blocks
    apply; only a confirmed 404 absence starts from an empty cooldown state.
    """

    def __init__(
        self,
        client: ScaleClient,
        anchor_rps: float | None = None,
        anchor_provenance: str | None = None,
        services: tuple[str, ...] | None = None,
        forecaster: SeasonalForecaster | None = None,
        sink: Callable[[list[dict]], int] | None = None,
        sleep: Callable[[float], None] | None = None,
        use_lease: bool = False,
    ) -> None:
        self.client = client
        # A capacity anchor passed here is DEFAULTED from env; the selftest
        # injects an explicitly-provenanced TEST anchor. No env => fail-closed.
        if anchor_rps is None:
            self.anchor = None
            self.anchor_provenance = "missing:SCALER_CAPACITY_RPS_unset"
        else:
            self.anchor = float(anchor_rps)
            self.anchor_provenance = anchor_provenance or "env:SCALER_CAPACITY_RPS"
        self.services = tuple(
            s.strip() for s in (services or config.SERVICES) if s.strip()
        )
        self.forecaster = forecaster or SeasonalForecaster()
        self.sink = sink or _store_write
        self.sleep = sleep or time.sleep
        self.use_lease = use_lease
        # M3.4: identity of this controller, recorded in the Lease holder so
        # two concurrent controllers can be told apart in the audit trail.
        self._owner = f"{socket.gethostname()}:{os.getpid()}"

        # M3.4: Initialize cooldown state, optionally from Lease store
        # Track recovery state separately for startup checks
        # Track read failures (should block apply) vs absence (allowed)
        self._recovery_state: dict[str, bool] = {}  # service -> needs_recovery
        self._lease_read_failed: dict[str, bool] = {}  # service -> read_failed
        lease_state: CooldownState | None = None
        if use_lease:
            # Attempt to read from Lease store with explicit error tracking
            try:
                from .lease import get_lease_store
                lease = get_lease_store()
                # Initialize cooldown state from Lease for each service
                lease_state = {}
                for service in self.services:
                    result = lease.read_state_safe(service)

                    # Track read failures - these must block apply
                    if result.read_failed:
                        self._lease_read_failed[service] = True
                        logger.error(
                            "M3.4: Lease read FAILED for %s - blocking apply: %s",
                            service, result.error
                        )

                    # Check for recovery state (action_status field)
                    if result.lease_state is not None and result.lease_state.needs_recovery():
                        self._recovery_state[service] = True
                        logger.error(
                            "M3.4 RECOVERY: %s has action_status=%s - "
                            "stale cooldown state detected",
                            service, result.lease_state.action_status
                        )

                    lease_state[service] = result.cooldown_state
                    logger.debug(
                        "loaded cooldown state from lease for %s: %s",
                        service, lease_state[service]
                    )
            except Exception as e:
                # Fail-closed: lease read failure means start fresh
                # NOT interpreted as "no cooldown" - start with empty state
                logger.warning(
                    "lease read failed for cooldown state, using empty state: %s", e
                )
                # All services have read failures - must block
                for service in self.services:
                    self._lease_read_failed[service] = True
                lease_state = None

        # Initialize state: from Lease (if available) or empty CooldownState
        if lease_state is not None:
            self._state: dict[str, CooldownState] = lease_state
        else:
            self._state = {
                s: CooldownState() for s in self.services
            }

        if not self.services:
            raise ValueError("scaler needs at least one managed service")

        # Lease store reference for persisting state after changes
        self._lease_store = None
        if use_lease:
            try:
                from .lease import get_lease_store
                self._lease_store = get_lease_store()
            except Exception:
                self._lease_store = None  # Will not persist, but won't fail

    # ------------------------------------------------------------------
    def _forecast_rps(self, frame: pd.DataFrame, service: str) -> ForecastResult:
        series = service_series(frame, service, column="rps")
        return self.forecaster.forecast(series)

    def _validate_frame_freshness(
        self, frame: pd.DataFrame, execution_ts: float | None = None
    ) -> "FrameFreshnessResult":
        """Validate forecast freshness before use in production scaling decisions.

        M3.3 — Forecast Freshness Enforcement:
        Stale forecasts MUST NOT trigger scaling operations.
        This method is called before forecast consumption to ensure validity.

        Args:
            frame: DataFrame with service and timestamp columns
            execution_ts: Reference time in seconds (the "now" the data is
                judged against). If None, the wall clock is used.
        """
        from ..forecasting.from_db import validate_frame_freshness as _validate_frame
        # Convert seconds to nanoseconds for the validation function
        if execution_ts is not None:
            execution_ts_ns = float(execution_ts) * 1_000_000_000
        else:
            execution_ts_ns = None
        return _validate_frame(frame, execution_ts=execution_ts_ns)

    def _apply(self, service: str, target: int, current: int) -> tuple[int, bool, int]:
        """Clamp→apply with retry/backoff; returns (applied_target, attempted, attempts)."""
        bounded, _ = clamp_bounds(target)
        if bounded == current:
            return bounded, False, 0        # no API call unless the count changes
        attempts = 0
        err: Exception | None = None
        for attempt in range(1, config.MAX_ATTEMPTS + 1):
            attempts = attempt
            try:
                return self.client.scale(service, bounded), True, attempts
            except ScaleAPIError as exc:
                err = exc
                logger.warning(
                    "scaler apply attempt %d/%d failed for %s: %s",
                    attempt, config.MAX_ATTEMPTS, service, exc,
                )
                if attempt < config.MAX_ATTEMPTS:
                    self.sleep(config.BACKOFF_S * attempt)
        raise ScaleAPIError(
            f"aborted after {attempts} attempts for {service}: {err}"
        ) from err

    # ------------------------------------------------------------------
    def run(
        self,
        frame: pd.DataFrame,
        now_ts: float | None = None,
        *,
        apply: bool = False,
    ) -> ScaleRun:
        """Calculate targets; call the mutating client only when ``apply`` is true.

        Unless ``use_lease`` is true, cooldown state belongs to this controller
        instance and is not durable across CLI runs.

        M3.3 — Forecast Freshness Enforcement:
        Forecasts must be fresh before influencing any scaling decision.
        """
        if frame is None or frame.empty:
            raise ValueError("scaler frame is empty")
        # Row stamp / cooldown clock: deterministic per decision (PS-2/PS-4) so a
        # replay of the same frame reproduces the same rows byte-for-byte.
        ts = float(now_ts) if now_ts is not None else float(frame["ts"].max())
        # M3.3 freshness clock: wall clock unless the caller injects one. It is
        # NEVER derived from the frame -- a frame-relative clock makes stale
        # data look fresh, which is exactly the bug M3.3 has to prevent.
        freshness_ts = float(now_ts) if now_ts is not None else time.time()

        run = ScaleRun()
        targets: list[tuple[str, int, int]] = []

        # ---- M3.3: Pre-validate frame freshness to check for missing services
        frame_freshness = self._validate_frame_freshness(frame, execution_ts=freshness_ts)

        # ---- decisions (pure; nothing applied yet) -----------------------
        for service in sorted(self.services):
            # ---- M3.3: Check freshness BEFORE forecast ---
            # First, check if service has data in frame for freshness validation
            if service not in frame_freshness.services:
                # Service not in frame -> missing forecast
                try:
                    current = int(self.client.current_replicas(service))
                except Exception as exc:
                    current = -1
                run.outcomes.append(ServiceOutcome(
                    service, current, None, None,
                    f"freshness_rejected:missing_forecast",
                    False, error="forecast missing: service not in frame",
                ))
                continue

            # Service is in frame - proceed with normal flow
            try:
                current = int(self.client.current_replicas(service))
            except Exception as exc:
                run.outcomes.append(ServiceOutcome(
                    service, -1, None, None, f"read_current_failed:{exc}", False,
                    error=str(exc),
                ))
                continue
            try:
                fc = self._forecast_rps(frame, service)
            except (ValueError, KeyError) as exc:
                run.outcomes.append(ServiceOutcome(
                    service, current, None, None, f"forecast_unavailable:{exc}",
                    False, error=str(exc),
                ))
                continue
            forecast_rps = float(np.max(fc.values)) if fc.values.size else float("nan")

            # ---- M3.3: Check freshness for this service ----
            svc_freshness = frame_freshness.services.get(service)
            if svc_freshness is not None and not svc_freshness.valid:
                run.outcomes.append(ServiceOutcome(
                    service, current, forecast_rps, None,
                    f"freshness_rejected:{svc_freshness.reason or 'invalid'}",
                    False, error=svc_freshness.reason or "invalid freshness",
                ))
                continue

            anchor = (
                None if self.anchor is None else
                _anchor(self.anchor, self.anchor_provenance)
            )
            try:
                decision: ScaleDecision = desired_replicas(
                    forecast_rps,
                    anchor,
                    service=service,
                    last_known_good=current,
                )
            except Exception as exc:               # PolicyRefusal + any guard
                run.outcomes.append(ServiceOutcome(
                    service, current, forecast_rps, None, f"refused:{exc}",
                    False, error=str(exc),
                ))
                continue

            bounded, clamped = clamp_bounds(decision.replicas)
            allowed, gate_reason = gate_scale(bounded, self._state[service], ts)
            if not allowed:
                run.outcomes.append(ServiceOutcome(
                    service, current, forecast_rps, bounded,
                    f"{decision.reason}|{gate_reason}|clamp={clamped}", False,
                ))
                continue
            run.outcomes.append(ServiceOutcome(
                service, current, forecast_rps, bounded,
                f"{decision.reason}|{gate_reason}|clamp={clamped}", False,
            ))
            targets.append((service, bounded, current))

        # ---- apply batch (stop-and-log on first failure, PS-3/PS-4) -------
        # M3.4: Check for unresolved recovery state BEFORE any scale operations
        # An unresolved recovery state MUST block apply operations to prevent
        # duplicate scaling after process restart or ambiguous action outcomes.
        services_blocked_by_recovery: set[str] = set()
        services_blocked_by_read_failure: set[str] = set()

        if apply:
            # Services with recovery state (pending_action or needs_recovery)
            services_blocked_by_recovery = {
                svc for svc, needs_rec in self._recovery_state.items()
                if needs_rec
            }
            # Services where lease read failed (auth, timeout, network, etc.)
            services_blocked_by_read_failure = {
                svc for svc, read_failed in self._lease_read_failed.items()
                if read_failed
            }

            # Log errors for all blocked services
            for service in services_blocked_by_recovery:
                run.errors.append(
                    f"{service}: BLOCKED - unresolved action_status requires "
                    "manual reconciliation before further scaling"
                )
            for service in services_blocked_by_read_failure:
                run.errors.append(
                    f"{service}: BLOCKED - lease read failure (API unavailable, "
                    "auth error, or timeout) - must reconcile before scaling"
                )

        # Apply targets that are not blocked by recovery state or read failure
        services_blocked = services_blocked_by_recovery | services_blocked_by_read_failure
        apply_targets = [
            (i, t) for i, t in enumerate(targets)
            if apply and not (t[0] in services_blocked)
        ]

        for idx, (service, target, current) in apply_targets:
            try:
                # M3.4: FAIL-CLOSED COORDINATION - lease state must be established BEFORE scale
                # The cooldown gate uses lease state, so we must persist coordination state
                # before the actual scale operation.
                #
                # The pre-apply write carries action_status=pending_action: if this
                # process dies between here and the scale, a restarted controller
                # reads that marker and refuses to scale again.
                if self.use_lease and self._lease_store is not None:
                    # Prepare the coordination state for THIS scale operation
                    direction = resolve_direction(target, self._state[service])
                    coordination_state = CooldownState(
                        last_scale_ts=ts,
                        last_replicas=target,
                        last_direction=direction if direction != "none" else None,
                    )
                    # M3.4: set() reports failure by RETURN VALUE (False), not by
                    # raising - an unchecked False here would scale without
                    # coordination, which is exactly what must never happen.
                    written = self._lease_store.set(
                        service,
                        coordination_state,
                        action_status=LeaseState.ACTION_STATUS_PENDING,
                        owner=self._owner,
                    )
                    if not written:
                        logger.error(
                            "FAIL-CLOSED: lease coordination write failed for %s, "
                            "blocking scale", service,
                        )
                        run.errors.append(
                            f"{service}: FAILED - cooldown coordination lost "
                            f"(lease write of pending_action failed)"
                        )
                        run.outcomes.append(ServiceOutcome(
                            service, current, None, target,
                            "lease_coordination_failed", False,
                            error="lease coordination write failed; scale blocked",
                        ))
                        continue  # Block this service's scale
                    logger.debug("coordinated cooldown state for %s", service)
                    self._state[service] = coordination_state
                # M3.4: Lease coordination succeeded (or not needed) - proceed with apply

                applied, attempted, _attempts = self._apply(service, target, current)
            except ScaleAPIError as exc:
                remaining = [s for s, _t, _c in targets[idx + 1:]]
                run.errors.append(
                    f"{service}: {exc} — batch aborted; services {remaining} "
                    "left untouched (recoverable on replay)"
                )
                # M3.4: the scale did NOT happen, so clear the in-flight marker
                # (best effort). If this write fails, the pending_action marker
                # stays and the next run blocks until an operator reconciles -
                # the fail-safe direction.
                self._clear_pending_marker(service, ts, current)
                break
            if attempted:
                direction = resolve_direction(applied, self._state[service])
                new_state = CooldownState(
                    last_scale_ts=ts,
                    last_replicas=applied,
                    last_direction=direction if direction != "none" else None,
                )
                self._state[service] = new_state

                # M3.4: Update lease with actual applied value (post-apply sync)
                if self.use_lease and self._lease_store is not None:
                    written = self._lease_store.set(
                        service,
                        new_state,
                        action_status=LeaseState.ACTION_STATUS_COMPLETED,
                        owner=self._owner,
                    )
                    if not written:
                        # POST-APPLY SYNC FAILURE: the scale DID happen, so the
                        # in-memory state is consistent but the Lease still says
                        # pending_action. Record needs_recovery (best effort) and
                        # surface the error: the next run must reconcile.
                        logger.warning(
                            "post-apply lease update failed for %s: state not "
                            "persisted, recovery required", service,
                        )
                        run.errors.append(
                            f"{service}: lease post-apply sync failed - applied "
                            f"replicas={applied} are not persisted; the lease still "
                            f"shows an in-flight action and will block further "
                            f"scaling until reconciled"
                        )
                        self._mark_needs_recovery(service, new_state)
                    else:
                        logger.debug("updated cooldown state to lease for %s", service)

                run.applied.append(service)
            run.outcomes = [
                ServiceOutcome(
                    o.service, o.current, o.forecast_rps,
                    applied, f"{o.reason}|scaled",
                    True, o.error,
                ) if o.service == service else o
                for o in run.outcomes
            ]

        # ---- M3.4: Mark services blocked by recovery state or read failure in outcomes ----
        for service in services_blocked_by_recovery | services_blocked_by_read_failure:
            for outcome in run.outcomes:
                if outcome.service == service:
                    if outcome.target is not None:
                        if service in services_blocked_by_read_failure:
                            outcome.reason = f"{outcome.reason}|api_blocked"
                            outcome.error = (
                                f"lease read failed for {service} - API unavailable, "
                                "auth error, or timeout; must reconcile before scaling"
                            )
                        else:
                            outcome.reason = f"{outcome.reason}|recovery_blocked"
                            outcome.error = (
                                f"service has action_status=pending/needs_recovery, "
                                "must reconcile before further apply"
                            )
                    break

        # ---- Contract-A rows (deterministic per decision) -----------------
        for outcome in run.outcomes:
            if outcome.target is None or outcome.error:
                continue                       # never write rows for refusals
            reason = outcome.reason
            cooldown_s = config.COOLDOWN_UP_S if outcome.target >= outcome.current \
                else config.COOLDOWN_DOWN_S
            run.rows.append({
                "ts": ts,
                "module": MODULE,
                "service": outcome.service,
                "kind": KIND,
                "value": int(outcome.target),
                "meta": {
                    "current": int(outcome.current),
                    "reason": reason,
                    "cooldown_s": int(cooldown_s),
                    "bounds": [int(config.MIN_REPLICAS), int(config.MAX_REPLICAS)],
                    "seed": int(config.SEED),
                    "anchor_provenance": self.anchor_provenance,
                    "provisional": True,       # ⚙️ until D3-000.7 freezes anchors
                    "instrument_quality": True,
                },
            })
        return run

    # ------------------------------------------------------------------
    def _clear_pending_marker(self, service: str, ts: float, current: int) -> None:
        """Clear the in-flight marker after a scale that did NOT happen.

        Best effort: if the write fails, the ``pending_action`` marker stays
        and the next run blocks until an operator reconciles — the fail-safe
        direction (never scale again on an unknown state).
        """
        if not (self.use_lease and self._lease_store is not None):
            return
        try:
            cleared = CooldownState(
                last_scale_ts=None,
                last_replicas=current,
                last_direction=None,
            )
            self._lease_store.set(
                service,
                cleared,
                action_status=None,
                owner=self._owner,
            )
        except Exception as exc:                    # pragma: no cover - defensive
            logger.warning(
                "could not clear pending marker for %s: %s", service, exc
            )

    def _mark_needs_recovery(self, service: str, state: CooldownState) -> None:
        """Record ``needs_recovery`` after a scale whose result was not persisted.

        Best effort: if this write fails, the ``pending_action`` marker is
        still in place and still blocks the next apply.
        """
        if not (self.use_lease and self._lease_store is not None):
            return
        try:
            self._lease_store.set(
                service,
                state,
                action_status=LeaseState.ACTION_STATUS_NEEDS_RECOVERY,
                owner=self._owner,
            )
        except Exception as exc:                    # pragma: no cover - defensive
            logger.warning(
                "could not mark needs_recovery for %s: %s", service, exc
            )

    def write_rows(self, run: ScaleRun) -> int:
        """Write ``run.rows`` via the configured sink (mock in selftest)."""
        if not run.rows:
            return 0
        return int(self.sink(run.rows))


def _anchor(rps: float, provenance: str):
    from .policy import CapacityAnchor

    return CapacityAnchor(float(rps), str(provenance))


__all__ = [
    "MODULE",
    "KIND",
    "ScaleRun",
    "ServiceOutcome",
    "ScalerController",
    "ScalerControllerError",
]
