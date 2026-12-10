"""D3-003.6 — Kubernetes Lease-backed cooldown persistence store.

This module provides a Kubernetes Lease-based persistence mechanism for
cooldown state, enabling cross-process persistence of scaling decisions.

IMPORTANT: This module requires explicit owner approval for:
- The namespace where Leases will be created (defaults to the Sock Shop
  namespace, ``SOCK_NS`` — override with ``SCALER_LEASE_NAMESPACE``)
- RBAC permissions to create/get/update Leases
- Concurrent-writer semantics and retry policy

If lease persistence is not approved, the existing process-local CooldownState
remains the default behavior.

The design is intentionally minimal:
- One Lease object per service (shard by service name)
- State stored in the Lease's ``aiops.cooldown.state`` annotation as JSON
- Update via resource-version guarded PATCH (optimistic concurrency: a
  concurrent writer's update causes a 409 conflict, which is retried)
- Max 5 retries with exponential backoff

M3.4 — fail-closed parsing of persisted state:
Persisted state is UNTRUSTED input. A Lease annotation that is not valid JSON,
is missing required fields, carries unknown fields, holds a non-finite or
non-numeric timestamp, or names an unknown ``action_status`` is treated as a
READ FAILURE (not as "no cooldown"): the controller then refuses to scale.
Only a confirmed absence (HTTP 404, or a Lease with no state annotation) is
allowed to proceed.
"""
from __future__ import annotations

import json
import logging
import math
import os
import time
from dataclasses import asdict, dataclass, fields
from typing import Any

from ..core import config as common
from . import config
from .cooldown import CooldownState

logger = logging.getLogger("aiops.scaler.lease")

LEASE_RETRY_COUNT = 5
LEASE_BACKOFF_BASE_S = 0.1
# The only state schema this build understands. A Lease written by a newer or
# different build is untrusted here and blocks scaling (fail-closed).
LEASE_STATE_VERSION = "1.0"


@dataclass(frozen=True)
class LeaseReadResult:
    """Result of a Lease read operation with explicit error tracking.

    This distinguishes between:
    - A successfully read Lease with valid data
    - A successfully read Lease that doesn't exist (empty state, valid)
    - A Lease that carries no state annotation (empty state, valid)
    - A read failure due to API unavailability, auth, timeout, etc.
    - A read failure due to MALFORMED or untrusted persisted state

    M3.4 Safety Invariant: apply() is blocked if any read failed,
    but allowed if Lease doesn't exist (confirmed absence).
    """
    cooldown_state: CooldownState
    lease_state: LeaseState | None
    error: Exception | None = None
    read_failed: bool = False  # True if API call failed (should block apply)

    @property
    def success(self) -> bool:
        """True if the read succeeded (whether lease existed or not)."""
        return not self.read_failed and self.error is None

    @property
    def needs_recovery(self) -> bool:
        """True if the lease state indicates pending action or recovery needed."""
        return self.lease_state is not None and self.lease_state.needs_recovery()

    @property
    def malformed(self) -> bool:
        """True if the failure was caused by untrusted persisted state."""
        return self.read_failed and isinstance(self.error, LeaseStateError)


@dataclass(frozen=True)
class LeaseState:
    """Serialized cooldown state for Lease storage.

    M3.4 — Durable Recovery State:
    action_status tracks the lifecycle of scaling actions across process restarts:
    - None/empty (default): No action in progress, cooldown state is valid
    - "pending_action": Coordination established, about to scale (pre-apply write)
    - "completed_action": Scale succeeded, cooldown persisted
    - "needs_recovery": Scale succeeded but post-apply persistence failed
    """
    last_scale_ts: float | None = None
    last_replicas: int | None = None
    last_direction: str | None = None
    service: str = ""  # Service name for identification
    version: str = LEASE_STATE_VERSION
    action_status: str | None = None  # M3.4 recovery tracking field

    # Valid action_status values for recovery
    ACTION_STATUS_PENDING = "pending_action"
    ACTION_STATUS_COMPLETED = "completed_action"
    ACTION_STATUS_NEEDS_RECOVERY = "needs_recovery"

    # Every action_status this build accepts. "" is treated as "unset" by
    # writers; anything else is untrusted persisted state.
    KNOWN_ACTION_STATUS = (
        ACTION_STATUS_PENDING,
        ACTION_STATUS_COMPLETED,
        ACTION_STATUS_NEEDS_RECOVERY,
    )
    # Directions the cooldown gate understands.
    KNOWN_DIRECTIONS = ("up", "down", "none")
    # Fields a persisted state MUST carry.
    REQUIRED_FIELDS = ("service", "version")

    @classmethod
    def from_cooldown_state(
        cls,
        state: CooldownState,
        service: str,
        action_status: str | None = None,
    ) -> "LeaseState":
        """Create LeaseState from CooldownState."""
        if action_status not in (None, "") and action_status not in cls.KNOWN_ACTION_STATUS:
            raise LeaseStateError(
                f"unknown action_status {action_status!r}; "
                f"expected one of {cls.KNOWN_ACTION_STATUS}"
            )
        return cls(
            last_scale_ts=state.last_scale_ts,
            last_replicas=state.last_replicas,
            last_direction=state.last_direction,
            service=service,
            action_status=action_status or None,
        )

    @classmethod
    def with_action_status(
        cls, state: CooldownState, service: str, action_status: str
    ) -> "LeaseState":
        """Create LeaseState with action_status for recovery tracking."""
        if action_status not in cls.KNOWN_ACTION_STATUS:
            raise LeaseStateError(
                f"unknown action_status {action_status!r}; "
                f"expected one of {cls.KNOWN_ACTION_STATUS}"
            )
        return cls(
            last_scale_ts=state.last_scale_ts,
            last_replicas=state.last_replicas,
            last_direction=state.last_direction,
            service=service,
            action_status=action_status,
        )

    def to_cooldown_state(self) -> CooldownState:
        """Convert to CooldownState."""
        return CooldownState(
            last_scale_ts=self.last_scale_ts,
            last_replicas=self.last_replicas,
            last_direction=self.last_direction,
        )

    def needs_recovery(self) -> bool:
        """Check if this lease state requires recovery after a crash.

        Returns True if:
        - action_status is 'needs_recovery' (scale succeeded but persistence failed), OR
        - action_status is 'pending_action' (coordinate succeeded but scale didn't happen)
        """
        return self.action_status in (
            self.ACTION_STATUS_NEEDS_RECOVERY,
            self.ACTION_STATUS_PENDING,
        )

    def is_healthy(self) -> bool:
        """Check if this lease state is healthy (no recovery needed)."""
        return not self.needs_recovery()

    def to_json(self) -> str:
        """Serialize to JSON for Lease storage."""
        return json.dumps(asdict(self), sort_keys=True)

    @classmethod
    def from_json(cls, data: str) -> "LeaseState":
        """Deserialize from JSON — STRICTLY.

        Persisted state is untrusted input. Anything that is not exactly the
        schema this build understands raises :class:`LeaseStateError`; the
        caller must treat that as a read failure (block scaling), never as
        "no cooldown state".

        Raises:
            LeaseStateError: the payload is malformed, incomplete, carries
                unknown fields, or holds an untrusted value.
        """
        try:
            raw = json.loads(data)
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            raise LeaseStateError(f"lease state is not valid JSON: {exc}") from exc

        if not isinstance(raw, dict):
            raise LeaseStateError(
                f"lease state must be a JSON object, got {type(raw).__name__}"
            )

        known = {f.name for f in fields(cls)}
        unknown = sorted(set(raw) - known)
        if unknown:
            raise LeaseStateError(
                f"lease state has unknown fields {unknown}; "
                f"this build understands {sorted(known)}"
            )

        missing = [f for f in cls.REQUIRED_FIELDS if f not in raw]
        if missing:
            raise LeaseStateError(f"lease state is missing required fields {missing}")

        version = raw["version"]
        if version != LEASE_STATE_VERSION:
            raise LeaseStateError(
                f"unsupported lease state version {version!r}; "
                f"this build understands {LEASE_STATE_VERSION!r}"
            )

        service = raw["service"]
        if not isinstance(service, str) or not service.strip():
            raise LeaseStateError("lease state service must be a non-empty string")

        last_scale_ts = raw.get("last_scale_ts")
        if last_scale_ts is not None:
            if isinstance(last_scale_ts, bool) or not isinstance(
                last_scale_ts, (int, float)
            ):
                raise LeaseStateError(
                    f"last_scale_ts must be a number or null, got {last_scale_ts!r}"
                )
            if not math.isfinite(float(last_scale_ts)):
                raise LeaseStateError(
                    f"last_scale_ts must be finite, got {last_scale_ts!r}"
                )
            if float(last_scale_ts) < 0:
                raise LeaseStateError(
                    f"last_scale_ts must not be negative, got {last_scale_ts!r}"
                )

        last_replicas = raw.get("last_replicas")
        if last_replicas is not None:
            if isinstance(last_replicas, bool) or not isinstance(last_replicas, int):
                raise LeaseStateError(
                    f"last_replicas must be an integer or null, got {last_replicas!r}"
                )
            if last_replicas < 0:
                raise LeaseStateError(
                    f"last_replicas must not be negative, got {last_replicas!r}"
                )

        last_direction = raw.get("last_direction")
        if last_direction is not None and last_direction not in cls.KNOWN_DIRECTIONS:
            raise LeaseStateError(
                f"unknown last_direction {last_direction!r}; "
                f"expected one of {cls.KNOWN_DIRECTIONS}"
            )

        action_status = raw.get("action_status")
        if action_status in (None, ""):
            action_status = None
        elif action_status not in cls.KNOWN_ACTION_STATUS:
            raise LeaseStateError(
                f"unknown action_status {action_status!r}; "
                f"expected one of {cls.KNOWN_ACTION_STATUS}"
            )

        return cls(
            last_scale_ts=None if last_scale_ts is None else float(last_scale_ts),
            last_replicas=last_replicas,
            last_direction=last_direction,
            service=service,
            version=version,
            action_status=action_status,
        )


class LeaseStoreError(Exception):
    """Failed to read/write Lease state."""
    pass


class LeaseStateError(LeaseStoreError):
    """Persisted Lease state is malformed or untrusted.

    Raised by :meth:`LeaseState.from_json`. A caller MUST treat this as a
    read FAILURE (block scaling), never as "there is no cooldown state":
    a corrupt annotation is not evidence of an absent action.
    """
    pass


class LeaseStore:
    """Kubernetes Lease-backed cooldown state persistence.

    Usage:
        store = LeaseStore(namespace="sock-shop")
        result = store.read_state_safe("front-end")  # LeaseReadResult
        store.set("front-end", state, action_status="pending_action")

    The controller-facing read API is :meth:`read_state_safe`; it is the only
    one that distinguishes "confirmed absence" from "read failure".
    """

    def __init__(
        self,
        namespace: str | None = None,
        lease_name_prefix: str = "scaler-cooldown",
        retry_count: int = LEASE_RETRY_COUNT,
        backoff_base_s: float = LEASE_BACKOFF_BASE_S,
    ):
        # The Lease lives in the namespace of the workloads being scaled —
        # NOT in a namespace named after a service.
        self.namespace = (
            namespace
            or os.environ.get("SCALER_LEASE_NAMESPACE")
            or common.SOCK_NS
            or "sock-shop"
        )
        self.lease_name_prefix = lease_name_prefix
        self.retry_count = retry_count
        self.backoff_base_s = backoff_base_s
        self._api = None

    def _lease_name(self, service: str) -> str:
        """Generate Lease name for a service."""
        return f"{self.lease_name_prefix}-{service}"

    def _get_api(self):
        """Lazily initialize Kubernetes API client."""
        if self._api is not None:
            return self._api
        try:
            from kubernetes import client, config as kube_config
            kube_config.load_incluster_config()
        except Exception:
            # Fall back to local kubeconfig for development
            kube_config.load_kube_config()
        self._api = client.CoordinationV1Api()
        return self._api

    def _read_raw(self, service: str) -> tuple[Any | None, Exception | None]:
        """Read the Lease object for a service.

        Returns ``(lease, None)`` on success, ``(None, None)`` for a
        CONFIRMED absence (HTTP 404 — the Lease does not exist), and
        ``(None, error)`` for any other failure (auth, timeout, network,
        server error). The caller decides what to do with a failure; the
        controller blocks apply on one.
        """
        try:
            api = self._get_api()
            lease = api.read_namespaced_lease(self._lease_name(service), self.namespace)
            return lease, None
        except Exception as e:
            status = getattr(e, 'status', None) or getattr(e, 'code', None)
            if status == 404:
                return None, None
            return None, e

    @staticmethod
    def _state_annotation(lease: Any) -> str | None:
        """Return the persisted state annotation, if the Lease carries one."""
        metadata = getattr(lease, "metadata", None)
        annotations = getattr(metadata, "annotations", None) or {}
        try:
            return annotations.get("aiops.cooldown.state")
        except AttributeError:
            return None

    def get(self, service: str) -> CooldownState:
        """Read cooldown state from the Lease for a service.

        Returns an empty CooldownState when the Lease does not exist
        (confirmed absence) or carries no state annotation.

        Raises:
            LeaseStateError: the persisted state is malformed or untrusted.
            LeaseStoreError: the Lease could not be read.
        """
        result = self.read_state_safe(service)
        if result.read_failed:
            if isinstance(result.error, LeaseStateError):
                raise result.error
            raise LeaseStoreError(
                f"lease read failed for {service}: {result.error}"
            ) from result.error
        return result.cooldown_state

    def get_state(self, service: str) -> "LeaseReadResult":
        """Read the full Lease state for a service.

        Same semantics as :meth:`read_state_safe` (kept as the explicit
        "give me the whole state" entry point). The controller uses
        ``read_state_safe``; both return the same result type so a failure
        can never be mistaken for "no state".
        """
        return self.read_state_safe(service)

    def read_state_safe(self, service: str) -> "LeaseReadResult":
        """Read lease state with explicit success/failure tracking.

        Returns a LeaseReadResult that distinguishes:
        - success with existing lease (has state)
        - success with no lease (404 - confirmed absence, empty state, valid)
        - success with a lease that carries no state annotation (empty, valid)
        - FAILURE (API error, auth failure, timeout, network) -> read_failed
        - FAILURE (malformed / untrusted persisted state) -> read_failed

        M3.4 Safety Invariant: apply() is blocked if any read failed, but
        allowed if the lease doesn't exist (confirmed absence). Malformed
        persisted state is a FAILURE, not an absence: a corrupt annotation is
        not evidence that no action is in flight.
        """
        lease, error = self._read_raw(service)
        if error is not None:
            logger.error("lease read failed for %s: %s", service, error)
            return LeaseReadResult(
                cooldown_state=CooldownState(),
                lease_state=None,
                error=error,
                read_failed=True,
            )

        if lease is None:
            logger.debug("lease not found for %s (valid absence)", service)
            return LeaseReadResult(
                cooldown_state=CooldownState(),
                lease_state=None,
                read_failed=False,
            )

        data = self._state_annotation(lease)
        if not data:
            # The Lease exists but carries no state of ours: confirmed absence.
            return LeaseReadResult(
                cooldown_state=CooldownState(),
                lease_state=None,
                read_failed=False,
            )

        try:
            lease_state = LeaseState.from_json(data)
        except LeaseStateError as e:
            # Untrusted persisted state -> BLOCK. Never silently downgrade a
            # corrupt cooldown record to "no cooldown".
            logger.error(
                "M3.4: malformed lease state for %s - blocking apply: %s",
                service, e,
            )
            return LeaseReadResult(
                cooldown_state=CooldownState(),
                lease_state=None,
                error=e,
                read_failed=True,
            )

        return LeaseReadResult(
            cooldown_state=lease_state.to_cooldown_state(),
            lease_state=lease_state,
            read_failed=False,
        )

    def set(
        self,
        service: str,
        state: CooldownState,
        *,
        action_status: str | None = None,
        owner: str | None = None,
    ) -> bool:
        """Persist cooldown state to the Lease for a service.

        M3.4 — the persisted record carries the recovery marker:
        ``action_status`` is written as part of the same patch, so a crash
        between "coordination written" and "scale applied" leaves a
        ``pending_action`` record that a restarted controller can see.

        The write is resource-version guarded: the patch carries the
        ``resourceVersion`` read a moment earlier, so a concurrent writer's
        update makes the API server reject ours with 409 Conflict. The
        conflict is retried (re-read, re-patch) up to ``retry_count`` times.
        A blind (unguarded) write would let two controllers overwrite each
        other's cooldown state and both scale.

        Returns True if the state was persisted, False otherwise. A False
        return MUST be treated by the caller as "coordination lost" and
        block the scale.
        """
        try:
            api = self._get_api()
            lease_name = self._lease_name(service)

            lease_state = LeaseState.from_cooldown_state(
                state, service, action_status=action_status
            )
            encoded_state = lease_state.to_json()
            holder = f"aiops-{service}-{owner or 'controller'}-{int(time.time())}"

            for attempt in range(1, self.retry_count + 1):
                try:
                    # Read the current resourceVersion: it is the optimistic
                    # concurrency token for the patch below.
                    try:
                        lease = api.read_namespaced_lease(lease_name, self.namespace)
                        resource_version = lease.metadata.resource_version
                    except Exception as read_error:
                        status = getattr(read_error, 'status', None) or getattr(
                            read_error, 'code', None
                        )
                        if status != 404:
                            raise
                        # No Lease yet: create it without a precondition.
                        resource_version = None

                    body = {
                        "metadata": {
                            "name": lease_name,
                            "namespace": self.namespace,
                            "annotations": {
                                "aiops.cooldown.state": encoded_state,
                                "aiops.cooldown.timestamp": str(int(time.time())),
                            },
                        },
                        "spec": {
                            "holderIdentity": holder,
                        },
                    }
                    if resource_version is not None:
                        # Guarded patch: the server rejects this with 409 if
                        # the Lease changed since we read it.
                        body["metadata"]["resourceVersion"] = resource_version

                    api.patch_namespaced_lease(
                        name=lease_name,
                        namespace=self.namespace,
                        body=body,
                    )

                    logger.debug(
                        "persisted cooldown state for %s (action_status=%s)",
                        service, action_status,
                    )
                    return True

                except Exception as e:
                    status = getattr(e, 'status', None) or getattr(e, 'code', None)
                    if status == 409:
                        # Someone else wrote the Lease first: re-read and retry.
                        logger.warning(
                            "lease write conflict for %s (attempt %d/%d): %s",
                            service, attempt, self.retry_count, e,
                        )
                    elif attempt >= self.retry_count:
                        logger.warning(
                            "failed to persist lease state for %s after %d attempts: %s",
                            service, attempt, e
                        )
                        return False
                    else:
                        logger.debug(
                            "lease write attempt %d/%d failed for %s: %s",
                            attempt, self.retry_count, service, e,
                        )

                    # Exponential backoff (also paces the conflict retry).
                    backoff = self.backoff_base_s * (2 ** (attempt - 1))
                    time.sleep(backoff)

            return False

        except Exception as e:
            logger.error("unexpected error persisting lease state: %s", e)
            return False

    def delete(self, service: str) -> bool:
        """Delete the Lease for a service (cleanup)."""
        try:
            api = self._get_api()
            lease_name = self._lease_name(service)
            api.delete_namespaced_lease(lease_name, self.namespace)
            return True
        except Exception as e:
            logger.debug("lease delete failed for %s: %s", service, e)
            return False


# Singleton instance (created lazily)
_lease_store: LeaseStore | None = None


def get_lease_store(namespace: str | None = None) -> LeaseStore:
    """Get or create the global lease store instance."""
    global _lease_store
    if _lease_store is None:
        _lease_store = LeaseStore(namespace=namespace)
    return _lease_store


def reset_lease_store() -> None:
    """Reset the global singleton (for testing)."""
    global _lease_store
    _lease_store = None


# ---------------------------------------------------------------------------
# Selftest
# ---------------------------------------------------------------------------

def _selftest():
    """Run offline selftest: basic functionality without cluster."""
    import types

    # Test LeaseState serialization
    state = CooldownState(
        last_scale_ts=12345.0,
        last_replicas=5,
        last_direction="up",
    )

    lease_state = LeaseState.from_cooldown_state(state, "front-end")
    assert lease_state.service == "front-end"
    assert lease_state.last_scale_ts == 12345.0
    assert lease_state.last_replicas == 5
    assert lease_state.last_direction == "up"

    # Test JSON serialization roundtrip
    json_data = lease_state.to_json()
    restored = LeaseState.from_json(json_data)
    assert restored.last_scale_ts == lease_state.last_scale_ts
    assert restored.last_replicas == lease_state.last_replicas

    # Test conversion back to CooldownState
    restored_cd = restored.to_cooldown_state()
    assert restored_cd.last_scale_ts == state.last_scale_ts
    assert restored_cd.last_replicas == state.last_replicas
    assert restored_cd.last_direction == state.last_direction

    # Test empty state
    empty = CooldownState()
    empty_lease = LeaseState.from_cooldown_state(empty, "test")
    assert empty_lease.last_scale_ts is None
    assert empty_lease.last_replicas is None

    # Test LeaseStore naming
    store = LeaseStore(namespace="sock-shop")
    assert store._lease_name("front-end") == "scaler-cooldown-front-end"
    assert store._lease_name("orders") == "scaler-cooldown-orders"

    # The Lease lives in the workload namespace, never in a namespace named
    # after a service.
    assert LeaseStore().namespace == common.SOCK_NS

    # M3.4: persisted state is untrusted — malformed input must be refused,
    # never silently downgraded to "no cooldown".
    for bad in ("not json", "[1,2]", '{"service": "x"}', '{"unexpected": 1}'):
        try:
            LeaseState.from_json(bad)
        except LeaseStateError:
            pass
        else:
            raise AssertionError(f"malformed lease state must be refused: {bad!r}")

    # A valid record round-trips, and an unknown action_status is refused.
    good = LeaseState.with_action_status(
        CooldownState(last_scale_ts=1.0, last_replicas=2, last_direction="up"),
        "front-end",
        LeaseState.ACTION_STATUS_PENDING,
    )
    assert LeaseState.from_json(good.to_json()) == good
    assert good.needs_recovery() is True
    try:
        LeaseState.with_action_status(
            CooldownState(), "front-end", "in_progress"
        )
    except LeaseStateError:
        pass
    else:
        raise AssertionError("unknown action_status must be refused")

    # Test that live cluster calls fail without proper environment
    # (this is expected behavior - no mock K8s available in selftest)

    print("lease selftest OK")


if __name__ == "__main__":
    _selftest()