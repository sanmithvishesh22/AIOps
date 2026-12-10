"""M3.4 — Lease persistence correctness: untrusted state must block --apply.

These tests drive the REAL :class:`aiops.scaling.lease.LeaseStore` and the
REAL :class:`aiops.scaling.controller.ScalerController` against a fake
coordination API that behaves like Kubernetes:

* reading a missing Lease raises a 404 ApiException
* patching with a stale ``resourceVersion`` raises a 409 Conflict
* the annotation carries the persisted state

What is asserted here is the FAIL-CLOSED contract:

* a Lease that cannot be read (API error, auth, timeout) blocks apply
* a Lease whose persisted state is malformed or untrusted blocks apply
* a Lease that does not exist (confirmed absence) does NOT block apply
* a blocked service makes NO scaling API call at all
* the action lifecycle is persisted: pending_action -> completed_action
* a second controller sees the in-flight marker and refuses to scale

No cluster, no network: the fake API is a local object.
"""
from __future__ import annotations

import json
from unittest.mock import patch

import pandas as pd
import pytest

from aiops.scaling.cooldown import CooldownState
from aiops.scaling.controller import ScalerController
from aiops.scaling.k8s import MockScaleClient
from aiops.scaling.lease import (
    LeaseReadResult,
    LeaseState,
    LeaseStateError,
    LeaseStore,
)

ANCHOR_RPS = 120.0
SERVICE = "front-end"
NOW = 5030.0

FRAME = pd.DataFrame({
    "ts": [5000.0, 5015.0, 5030.0],
    "service": [SERVICE, SERVICE, SERVICE],
    "rps": [200.0, 210.0, 220.0],
})


class FakeApiError(Exception):
    """Stands in for kubernetes.client.exceptions.ApiException."""

    def __init__(self, status: int, message: str = ""):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.code = status


class FakeMeta:
    def __init__(self, resource_version: str, annotations: dict | None):
        self.resource_version = resource_version
        self.annotations = annotations


class FakeSpec:
    def __init__(self, holder_identity: str | None):
        self.holder_identity = holder_identity


class FakeLease:
    def __init__(self, resource_version: str, annotations: dict | None, holder: str | None):
        self.metadata = FakeMeta(resource_version, annotations)
        self.spec = FakeSpec(holder)


class FakeCoordinationApi:
    """In-memory coordination.k8s.io/v1 Leases with optimistic concurrency."""

    def __init__(self):
        self.leases: dict[str, FakeLease] = {}
        self._version = 0
        self.patch_calls: list[dict] = []
        self.fail_patch_with: int | None = None
        self.fail_read_with: int | None = None

    # -- helpers ---------------------------------------------------------
    def _next_version(self) -> str:
        self._version += 1
        return str(self._version)

    def seed(self, name: str, state_json: str | None, holder: str | None = "holder"):
        """Create a Lease with a raw annotation value (may be malformed)."""
        annotations = {"aiops.cooldown.state": state_json} if state_json is not None else {}
        self.leases[name] = FakeLease(self._next_version(), annotations, holder)

    def seed_object(self, name: str, obj) -> None:
        self.leases[name] = obj

    # -- API surface -----------------------------------------------------
    def read_namespaced_lease(self, name, namespace):
        if self.fail_read_with is not None:
            raise FakeApiError(self.fail_read_with, "read failed")
        if name not in self.leases:
            raise FakeApiError(404, f"leases.coordination.k8s.io {name} not found")
        return self.leases[name]

    def patch_namespaced_lease(self, name, namespace, body):
        if self.fail_patch_with is not None:
            raise FakeApiError(self.fail_patch_with, "patch failed")
        meta = body.get("metadata", {})
        expected = meta.get("resourceVersion")
        existing = self.leases.get(name)
        if existing is not None and expected is not None:
            if expected != existing.metadata.resource_version:
                raise FakeApiError(
                    409,
                    "the object has been modified; please apply your changes "
                    "to the latest version and try again",
                )
        annotations = dict(meta.get("annotations") or {})
        if existing is not None:
            annotations = {**(existing.metadata.annotations or {}), **annotations}
        holder = (body.get("spec") or {}).get("holderIdentity")
        self.leases[name] = FakeLease(self._next_version(), annotations, holder)
        self.patch_calls.append(dict(body))
        return self.leases[name]


def make_store(api: FakeCoordinationApi, namespace: str = "sock-shop") -> LeaseStore:
    store = LeaseStore(namespace=namespace)
    store._api = api
    store.retry_count = 3
    store.backoff_base_s = 0.0
    return store


@pytest.fixture
def lease_factory():
    """Build controllers wired to a real LeaseStore over the fake API.

    The store factory is patched for the whole test because the controller
    reads the Lease during __init__ -- that read is exactly what is under
    test, so it must not reach a real cluster.
    """
    with patch("aiops.scaling.lease.get_lease_store") as factory:
        def make(api: FakeCoordinationApi, client: MockScaleClient):
            store = make_store(api)
            factory.return_value = store
            controller = ScalerController(
                client,
                anchor_rps=ANCHOR_RPS,
                anchor_provenance="test_anchor",
                services=(SERVICE,),
                use_lease=True,
            )
            return controller, store
        yield make


def state_json(**overrides) -> str:
    payload = {
        "last_scale_ts": 4000.0,
        "last_replicas": 3,
        "last_direction": "up",
        "service": SERVICE,
        "version": "1.0",
        "action_status": None,
    }
    payload.update(overrides)
    return json.dumps(payload)


def lease_name(service: str = SERVICE) -> str:
    return f"scaler-cooldown-{service}"


# ==============================================================================
# 1. Persisted state is untrusted input: strict parsing
# ==============================================================================

@pytest.mark.parametrize("payload", [
    "not json at all",
    "",
    "[1, 2, 3]",
    '"a string"',
    "null",
    "123",
])
def test_non_object_or_invalid_json_is_rejected(payload):
    with pytest.raises(LeaseStateError):
        LeaseState.from_json(payload)


def test_missing_required_field_is_rejected():
    payload = json.dumps({
        "last_scale_ts": 4000.0,
        "last_replicas": 3,
        "last_direction": "up",
        "version": "1.0",
        "action_status": None,
    })
    with pytest.raises(LeaseStateError) as exc:
        LeaseState.from_json(payload)
    assert "service" in str(exc.value)


def test_unknown_field_is_rejected():
    payload = json.dumps({
        "last_scale_ts": 4000.0,
        "last_replicas": 3,
        "last_direction": "up",
        "service": SERVICE,
        "version": "1.0",
        "action_status": None,
        "sneaky": "value",
    })
    with pytest.raises(LeaseStateError) as exc:
        LeaseState.from_json(payload)
    assert "sneaky" in str(exc.value)


def test_unsupported_version_is_rejected():
    payload = json.dumps({
        "last_scale_ts": 4000.0, "last_replicas": 3, "last_direction": "up",
        "service": SERVICE, "version": "2.0", "action_status": None,
    })
    with pytest.raises(LeaseStateError) as exc:
        LeaseState.from_json(payload)
    assert "version" in str(exc.value)


@pytest.mark.parametrize("bad_ts", [
    "not-a-number",
    True,
    {"ts": 1},
    float("nan"),
    float("inf"),
    -5.0,
])
def test_invalid_timestamp_is_rejected(bad_ts):
    payload = json.dumps({
        "last_scale_ts": bad_ts, "last_replicas": 3, "last_direction": "up",
        "service": SERVICE, "version": "1.0", "action_status": None,
    })
    with pytest.raises(LeaseStateError):
        LeaseState.from_json(payload)


@pytest.mark.parametrize("bad_replicas", ["three", 2.5, True, -1])
def test_invalid_replica_count_is_rejected(bad_replicas):
    payload = json.dumps({
        "last_scale_ts": 4000.0, "last_replicas": bad_replicas,
        "last_direction": "up", "service": SERVICE, "version": "1.0",
        "action_status": None,
    })
    with pytest.raises(LeaseStateError):
        LeaseState.from_json(payload)


def test_unknown_direction_is_rejected():
    payload = json.dumps({
        "last_scale_ts": 4000.0, "last_replicas": 3, "last_direction": "sideways",
        "service": SERVICE, "version": "1.0", "action_status": None,
    })
    with pytest.raises(LeaseStateError):
        LeaseState.from_json(payload)


@pytest.mark.parametrize("status", [
    "in_progress", "PENDING_ACTION", "pending", "done", "unknown",
])
def test_unknown_action_status_is_rejected(status):
    payload = json.dumps({
        "last_scale_ts": 4000.0, "last_replicas": 3, "last_direction": "up",
        "service": SERVICE, "version": "1.0", "action_status": status,
    })
    with pytest.raises(LeaseStateError) as exc:
        LeaseState.from_json(payload)
    assert "action_status" in str(exc.value)


def test_empty_action_status_means_unset():
    payload = json.dumps({
        "last_scale_ts": 4000.0, "last_replicas": 3, "last_direction": "up",
        "service": SERVICE, "version": "1.0", "action_status": "",
    })
    state = LeaseState.from_json(payload)
    assert state.action_status is None
    assert state.needs_recovery() is False


def test_valid_state_round_trips():
    state = LeaseState.from_json(state_json())
    assert state.service == SERVICE
    assert state.last_scale_ts == 4000.0
    assert state.last_replicas == 3
    assert state.last_direction == "up"
    assert state.version == "1.0"
    assert state.action_status is None
    assert LeaseState.from_json(state.to_json()) == state


# ==============================================================================
# 2. Read semantics: absence is allowed, failure is not
# ==============================================================================

def test_missing_lease_is_a_confirmed_absence():
    api = FakeCoordinationApi()
    result = make_store(api).read_state_safe(SERVICE)
    assert result.read_failed is False
    assert result.success is True
    assert result.lease_state is None
    assert result.cooldown_state == CooldownState()


def test_lease_without_state_annotation_is_a_confirmed_absence():
    api = FakeCoordinationApi()
    api.seed(lease_name(), None)
    result = make_store(api).read_state_safe(SERVICE)
    assert result.read_failed is False
    assert result.lease_state is None


@pytest.mark.parametrize("status", [403, 500, 503, 401])
def test_api_failures_are_read_failures(status):
    api = FakeCoordinationApi()
    api.fail_read_with = status
    result = make_store(api).read_state_safe(SERVICE)
    assert result.read_failed is True
    assert result.success is False
    assert result.error is not None


def test_timeout_is_a_read_failure():
    api = FakeCoordinationApi()
    api.fail_read_with = 504
    result = make_store(api).read_state_safe(SERVICE)
    assert result.read_failed is True


def test_malformed_state_is_a_read_failure_not_an_absence():
    api = FakeCoordinationApi()
    api.seed(lease_name(), "{ this is not json")
    result = make_store(api).read_state_safe(SERVICE)
    assert result.read_failed is True
    assert result.malformed is True
    assert result.lease_state is None


def test_valid_state_is_read_back():
    api = FakeCoordinationApi()
    api.seed(lease_name(), state_json(last_scale_ts=1234.0, last_replicas=5))
    result = make_store(api).read_state_safe(SERVICE)
    assert result.read_failed is False
    assert result.lease_state is not None
    assert result.cooldown_state.last_scale_ts == 1234.0
    assert result.cooldown_state.last_replicas == 5


# ==============================================================================
# 3. Write path: action lifecycle + resourceVersion guard
# ==============================================================================

def test_write_persists_action_status():
    api = FakeCoordinationApi()
    store = make_store(api)
    assert store.set(
        SERVICE, CooldownState(last_scale_ts=NOW, last_replicas=4),
        action_status=LeaseState.ACTION_STATUS_PENDING,
    ) is True
    stored = json.loads(api.leases[lease_name()].metadata.annotations["aiops.cooldown.state"])
    assert stored["action_status"] == "pending_action"
    assert stored["last_replicas"] == 4
    assert stored["service"] == SERVICE


def test_stale_resource_version_is_a_conflict_and_is_retried():
    api = FakeCoordinationApi()
    store = make_store(api)
    api.seed(lease_name(), state_json())

    # Simulate a concurrent writer bumping the Lease between our read and
    # our patch: the fake rejects a patch carrying a stale resourceVersion.
    original_patch = api.patch_namespaced_lease
    state = {"calls": 0}

    def racing_patch(name, namespace, body):
        state["calls"] += 1
        if state["calls"] == 1:
            # A concurrent writer lands first.
            api.leases[name] = FakeLease(
                api._next_version(),
                dict(api.leases[name].metadata.annotations or {}),
                "other-controller",
            )
        return original_patch(name, namespace, body)

    api.patch_namespaced_lease = racing_patch
    assert store.set(
        SERVICE, CooldownState(last_scale_ts=NOW, last_replicas=6),
        action_status=LeaseState.ACTION_STATUS_COMPLETED,
    ) is True
    assert state["calls"] >= 2, "the conflict must be retried, not swallowed"
    stored = json.loads(api.leases[lease_name()].metadata.annotations["aiops.cooldown.state"])
    assert stored["last_replicas"] == 6
    assert stored["action_status"] == "completed_action"


def test_write_failure_is_reported_as_false():
    api = FakeCoordinationApi()
    api.fail_patch_with = 500
    store = make_store(api)
    assert store.set(
        SERVICE, CooldownState(last_scale_ts=NOW, last_replicas=4),
        action_status=LeaseState.ACTION_STATUS_PENDING,
    ) is False


def test_namespace_defaults_to_the_workload_namespace_not_a_service_name():
    store = LeaseStore()
    assert store.namespace == "sock-shop"
    assert store.namespace != "front-end"


# ==============================================================================
# 4. Controller: blocked operations make NO scaling API call
# ==============================================================================

@pytest.mark.parametrize("malformed", [
    "{ not json",
    json.dumps({"service": SERVICE}),                      # missing version
    json.dumps({"service": SERVICE, "version": "1.0", "surprise": 1}),
    json.dumps({"service": SERVICE, "version": "1.0",
                "last_scale_ts": "soon", "action_status": None}),
    json.dumps({"service": SERVICE, "version": "1.0",
                "last_scale_ts": 1.0, "action_status": "totally_unknown"}),
])
def test_malformed_persisted_state_blocks_apply_without_scaling(lease_factory, malformed):
    api = FakeCoordinationApi()
    api.seed(lease_name(), malformed)
    client = MockScaleClient(current={SERVICE: 2})
    controller, _store = lease_factory(api, client)

    run = controller.run(FRAME, now_ts=NOW, apply=True)

    assert client.calls == [], "a malformed lease must produce NO scale call"
    assert run.applied == []
    assert run.errors, "the block must be reported"
    assert any("front-end" in err for err in run.errors)


def test_unknown_action_status_blocks_apply_without_scaling(lease_factory):
    api = FakeCoordinationApi()
    api.seed(lease_name(), state_json(action_status="in_progress"))
    client = MockScaleClient(current={SERVICE: 2})
    controller, _store = lease_factory(api, client)

    run = controller.run(FRAME, now_ts=NOW, apply=True)

    assert client.calls == []
    assert run.applied == []
    assert run.errors


def test_lease_api_failure_blocks_apply_without_scaling(lease_factory):
    api = FakeCoordinationApi()
    api.fail_read_with = 500
    client = MockScaleClient(current={SERVICE: 2})
    controller, _store = lease_factory(api, client)

    run = controller.run(FRAME, now_ts=NOW, apply=True)

    assert client.calls == []
    assert run.applied == []
    assert run.errors


def test_absent_lease_allows_apply(lease_factory):
    api = FakeCoordinationApi()
    client = MockScaleClient(current={SERVICE: 2})
    controller, _store = lease_factory(api, client)

    run = controller.run(FRAME, now_ts=NOW, apply=True)

    assert run.applied == [SERVICE]
    assert len(client.calls) == 1


def test_completed_action_status_allows_apply(lease_factory):
    api = FakeCoordinationApi()
    api.seed(lease_name(), state_json(action_status="completed_action"))
    client = MockScaleClient(current={SERVICE: 2})
    controller, _store = lease_factory(api, client)

    run = controller.run(FRAME, now_ts=NOW, apply=True)

    assert run.applied == [SERVICE]
    assert len(client.calls) == 1


def test_pending_action_blocks_apply_without_scaling(lease_factory):
    api = FakeCoordinationApi()
    api.seed(lease_name(), state_json(action_status="pending_action"))
    client = MockScaleClient(current={SERVICE: 2})
    controller, _store = lease_factory(api, client)

    run = controller.run(FRAME, now_ts=NOW, apply=True)

    assert client.calls == []
    assert run.applied == []
    assert run.errors


def test_lease_write_failure_blocks_the_scale(lease_factory):
    """A failed coordination write must stop the scale (fail-closed)."""
    api = FakeCoordinationApi()
    client = MockScaleClient(current={SERVICE: 2})
    controller, _store = lease_factory(api, client)
    api.fail_patch_with = 500

    run = controller.run(FRAME, now_ts=NOW, apply=True)

    assert client.calls == [], "no scale without a persisted coordination marker"
    assert run.applied == []
    assert run.errors
    assert any("coordination" in err for err in run.errors)


# ==============================================================================
# 5. Lifecycle across a restart
# ==============================================================================

def test_pending_marker_is_written_before_the_scale_and_cleared_after(lease_factory):
    api = FakeCoordinationApi()
    client = MockScaleClient(current={SERVICE: 2})
    controller, _store = lease_factory(api, client)

    run = controller.run(FRAME, now_ts=NOW, apply=True)
    assert run.applied == [SERVICE]

    stored = json.loads(api.leases[lease_name()].metadata.annotations["aiops.cooldown.state"])
    assert stored["action_status"] == "completed_action"
    assert stored["last_replicas"] == client.calls[0][2]


def test_a_crashed_controller_leaves_a_marker_that_blocks_the_next_one(lease_factory):
    """Controller A coordinates but dies; controller B must refuse to scale."""
    api = FakeCoordinationApi()
    store = make_store(api)
    # Controller A writes the pre-apply marker, then "dies" (no scale).
    assert store.set(
        SERVICE, CooldownState(last_scale_ts=NOW, last_replicas=5),
        action_status=LeaseState.ACTION_STATUS_PENDING,
        owner="controller-a",
    ) is True

    client = MockScaleClient(current={SERVICE: 2})
    controller, _store = lease_factory(api, client)
    run = controller.run(FRAME, now_ts=NOW, apply=True)

    assert client.calls == [], "the in-flight marker must stop the second controller"
    assert run.applied == []
    assert run.errors


def test_failed_scale_clears_the_in_flight_marker(lease_factory):
    """A scale that provably did NOT happen must not leave a stale marker."""
    api = FakeCoordinationApi()
    client = MockScaleClient(current={SERVICE: 2}).fail_burst(SERVICE, 99)
    controller, _store = lease_factory(api, client)

    run = controller.run(FRAME, now_ts=NOW, apply=True)

    assert run.applied == []
    assert run.errors
    stored = json.loads(api.leases[lease_name()].metadata.annotations["aiops.cooldown.state"])
    assert stored["action_status"] is None, (
        "a scale that never happened must not leave an in-flight marker"
    )


def test_post_apply_sync_failure_leaves_a_blocking_marker(lease_factory):
    """The scale happened but was not persisted: the next run must block."""
    api = FakeCoordinationApi()
    client = MockScaleClient(current={SERVICE: 2})
    controller, _store = lease_factory(api, client)

    original_set = controller._lease_store.set
    calls = {"n": 0}

    def failing_second_write(service, state, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:            # the post-apply sync
            return False
        return original_set(service, state, **kwargs)

    controller._lease_store.set = failing_second_write
    run = controller.run(FRAME, now_ts=NOW, apply=True)

    assert run.applied == [SERVICE], "the scale itself did happen"
    assert run.errors, "the failed persistence must be reported"
    stored = json.loads(api.leases[lease_name()].metadata.annotations["aiops.cooldown.state"])
    assert stored["action_status"] in (
        "pending_action", "needs_recovery",
    ), "the lease must still block the next apply"


def test_restart_after_completed_action_allows_the_next_scale(lease_factory):
    api = FakeCoordinationApi()
    client = MockScaleClient(current={SERVICE: 2})
    first, _store = lease_factory(api, client)
    first.run(FRAME, now_ts=NOW, apply=True)

    # A new process reads the persisted state and may scale again. The frame
    # is fresh with respect to the later reference time (M3.3).
    later = NOW + 10_000
    fresh_frame = pd.DataFrame({
        "ts": [later - 30.0, later - 15.0, later],
        "service": [SERVICE, SERVICE, SERVICE],
        "rps": [200.0, 210.0, 220.0],
    })
    client2 = MockScaleClient(current={SERVICE: 2})
    second, _store2 = lease_factory(api, client2)
    run = second.run(fresh_frame, now_ts=later, apply=True)

    assert run.applied == [SERVICE]
    assert len(client2.calls) == 1


# ==============================================================================
# 6. Two-controller coordination
# ==============================================================================

def test_two_controllers_do_not_both_scale(lease_factory):
    """Two controllers sharing one Lease: the second must see the marker."""
    api = FakeCoordinationApi()
    store = make_store(api)

    controller_a, _store_a = lease_factory(api, MockScaleClient(current={SERVICE: 2}))
    controller_a._lease_store = store
    # Controller A coordinates the action but is interrupted before scaling.
    store.set(
        SERVICE, CooldownState(last_scale_ts=NOW, last_replicas=5),
        action_status=LeaseState.ACTION_STATUS_PENDING,
        owner="controller-a",
    )

    client_b = MockScaleClient(current={SERVICE: 2})
    controller_b, _store_b = lease_factory(api, client_b)
    controller_b._lease_store = store
    run_b = controller_b.run(FRAME, now_ts=NOW, apply=True)

    assert client_b.calls == [], "the second controller must not scale"
    assert run_b.applied == []
    assert run_b.errors


def test_lease_read_result_flags_malformed_state():
    api = FakeCoordinationApi()
    api.seed(lease_name(), "{oops")
    result = make_store(api).read_state_safe(SERVICE)
    assert isinstance(result, LeaseReadResult)
    assert result.malformed is True
    assert result.needs_recovery is False
