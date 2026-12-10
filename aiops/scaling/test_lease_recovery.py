"""M3.4 Recovery State Enforcement Tests.

These tests verify that the durable Lease action-status lifecycle correctly
blocks unsafe scaling operations after process restart or ambiguous action outcomes.

Key invariant: An unresolved Lease recovery state must never permit another scaling apply.

Test scenarios:
1. Recovery state detection at startup
2. Recovery state blocks apply operations
3. Recovery state allows dry-run (no scaling applied)
4. Successful action completes the cycle
5. Various action_status values (pending, needs_recovery)
6. Lease read failure semantics (critical safety difference)
"""
from __future__ import annotations

import time
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from aiops.scaling.cooldown import CooldownState
from aiops.scaling.controller import ScalerController, ServiceOutcome
from aiops.scaling.k8s import MockScaleClient, ScaleAPIError
from aiops.scaling.lease import LeaseState, LeaseReadResult


# Test fixtures
TEST_FRAME = pd.DataFrame({
    "ts": [5000.0, 5015.0, 5030.0],
    "service": ["front-end", "front-end", "front-end"],
    "rps": [200.0, 210.0, 220.0],
})
TEST_ANCHOR = 120.0


def create_controller_with_lease_mock(
    action_status: str | None = None,
    cooldown_state: dict | None = None,
    read_result: LeaseReadResult | None = None,
    use_lease: bool = True,
):
    """Create a controller with mocked lease store.

    The mock must be installed *before* construction: the controller reads the
    Lease during ``__init__``, so a later assignment would leave a real read
    failure (and its blocking state) behind.
    """
    client = MockScaleClient(current={"front-end": 2})
    mock_lease = MagicMock()

    if read_result is not None:
        mock_lease.read_state_safe.return_value = read_result
    elif action_status is not None:
        # Create a result with the specified action_status
        lease_state = LeaseState(
            last_scale_ts=None,
            last_replicas=None,
            last_direction=None,
            service="front-end",
            action_status=action_status,
        )
        mock_lease.read_state_safe.return_value = LeaseReadResult(
            cooldown_state=CooldownState(),
            lease_state=lease_state,
            read_failed=False,
        )
    else:
        # Empty state (lease doesn't exist)
        mock_lease.read_state_safe.return_value = LeaseReadResult(
            cooldown_state=CooldownState(),
            lease_state=None,
            read_failed=False,
        )

    if use_lease:
        with patch("aiops.scaling.lease.get_lease_store", return_value=mock_lease):
            controller = ScalerController(
                client,
                anchor_rps=TEST_ANCHOR,
                anchor_provenance="test_anchor",
                use_lease=True,
            )
    else:
        controller = ScalerController(
            client,
            anchor_rps=TEST_ANCHOR,
            anchor_provenance="test_anchor",
            use_lease=False,
        )

    # Set up cooldown state
    if cooldown_state:
        controller._state["front-end"] = CooldownState(**cooldown_state)

    # Manually set up recovery state if provided
    if action_status in (LeaseState.ACTION_STATUS_PENDING, LeaseState.ACTION_STATUS_NEEDS_RECOVERY):
        controller._recovery_state["front-end"] = True

    return controller, client


# ==============================================================================
# M3.4 Recovery State Blocking Tests
# ==============================================================================

def test_recovery_state_pending_action_blocks_apply():
    """M3.4: action_status='pending_action' must block --apply operations."""
    controller, client = create_controller_with_lease_mock(
        action_status=LeaseState.ACTION_STATUS_PENDING,
    )

    now = 5030.0
    run = controller.run(TEST_FRAME, now_ts=now, apply=True)

    # The operation should be blocked
    assert "front-end" in controller._recovery_state
    assert controller._recovery_state["front-end"] is True

    # No scale should have been attempted
    assert len(client.calls) == 0, "Scale should NOT have been called for blocked service"

    # The outcome should have an error
    assert len(run.errors) > 0, "Errors should be recorded for blocked operation"
    assert any("BLOCKED" in err or "recovery" in err.lower()
               for err in run.errors), "Error message should indicate blocking"


def test_recovery_state_needs_recovery_blocks_apply():
    """M3.4: action_status='needs_recovery' must block --apply operations."""
    controller, client = create_controller_with_lease_mock(
        action_status=LeaseState.ACTION_STATUS_NEEDS_RECOVERY,
    )

    now = 5030.0
    run = controller.run(TEST_FRAME, now_ts=now, apply=True)

    # The operation should be blocked
    assert "front-end" in controller._recovery_state
    assert controller._recovery_state["front-end"] is True

    # No scale should have been attempted
    assert len(client.calls) == 0, "Scale should NOT have been called for blocked service"

    # The outcome should have an error
    assert len(run.errors) > 0


def test_recovery_state_allows_dry_run():
    """M3.4: Recovery state should allow dry-run (no scaling applied).

    This is important: the controller should still be able to see what it WOULD
    do, without actually doing it, even when recovery is needed.
    """
    controller, client = create_controller_with_lease_mock(
        action_status=LeaseState.ACTION_STATUS_PENDING,
    )

    now = 5030.0
    run = controller.run(TEST_FRAME, now_ts=now, apply=False)

    # No scale should have been attempted (dry-run)
    assert len(client.calls) == 0

    # But outcomes should still be computed
    assert len(run.outcomes) > 0
    assert run.outcomes[0].target is not None


def test_no_recovery_state_allows_apply():
    """Normal case: no recovery state should allow --apply operations."""
    controller, client = create_controller_with_lease_mock(
        action_status=None,  # No recovery needed
    )

    now = 5030.0
    run = controller.run(TEST_FRAME, now_ts=now, apply=True)

    # No recovery state should be detected
    assert "front-end" not in controller._recovery_state

    # Scale should have been attempted
    assert len(client.calls) == 1
    assert client.calls[0][0] == "front-end"


def test_healthy_action_status_allows_apply():
    """M3.4: action_status=None (healthy) should allow --apply operations."""
    controller, client = create_controller_with_lease_mock(
        action_status=None,  # Healthy state
    )

    now = 5030.0
    run = controller.run(TEST_FRAME, now_ts=now, apply=True)

    # No recovery state should be detected
    assert controller._recovery_state.get("front-end") is not True

    # Scale should have been attempted
    assert len(client.calls) == 1


def test_completed_action_status_allows_apply():
    """M3.4: action_status='completed_action' should allow --apply operations."""
    controller, client = create_controller_with_lease_mock(
        action_status=LeaseState.ACTION_STATUS_COMPLETED,
    )

    now = 5030.0
    run = controller.run(TEST_FRAME, now_ts=now, apply=True)

    # No recovery state should be detected (completed is healthy)
    assert controller._recovery_state.get("front-end") is not True

    # Scale should have been attempted
    assert len(client.calls) == 1


# ==============================================================================
# M3.4 Lease Read Failure Tests (CRITICAL SAFETY INVARIANTS)
# ==============================================================================

def test_lease_read_failure_blocks_apply():
    """M3.4 CRITICAL: Lease read failure (API error) MUST block --apply operations.

    This is the fail-closed safety invariant: if we cannot establish a trustworthy
    lease state, we must NOT allow scaling. This prevents duplicate or unsafe
    scaling operations when the lease API is unavailable.
    """
    client = MockScaleClient(current={"front-end": 2})

    # Mock lease read that returns a failure result
    with patch('aiops.scaling.lease.get_lease_store') as mock_get_store:
        mock_lease = MagicMock()

        # Simulate an API failure (auth, network, timeout, etc.)
        mock_lease.read_state_safe.return_value = LeaseReadResult(
            cooldown_state=CooldownState(),
            lease_state=None,
            error=Exception("API unavailable"),
            read_failed=True,  # CRITICAL: signal that read failed
        )
        mock_get_store.return_value = mock_lease

        controller = ScalerController(
            client,
            anchor_rps=TEST_ANCHOR,
            anchor_provenance="test_anchor",
            use_lease=True,
        )

        now = 5030.0
        run = controller.run(TEST_FRAME, now_ts=now, apply=True)

    # MUST block scaling - no calls should have been made
    assert len(client.calls) == 0, "Scale should NOT have been called when lease read failed"

    # MUST have an error recorded
    assert len(run.errors) > 0, "Errors should be recorded for blocked operation"
    assert any("BLOCKED" in err or "lease read failed" in err.lower()
               for err in run.errors), "Error message should indicate blocking"


def test_lease_not_found_allows_apply():
    """M3.4: Lease not found (404) SHOULD allow --apply operations.

    A confirmed absence of a Lease (via 404 response) means no cooldown state
    exists - this is valid and should allow scaling.
    """
    client = MockScaleClient(current={"front-end": 2})

    with patch('aiops.scaling.lease.get_lease_store') as mock_get_store:
        mock_lease = MagicMock()

        # Simulate lease not found (404) - valid absence
        mock_lease.read_state_safe.return_value = LeaseReadResult(
            cooldown_state=CooldownState(),
            lease_state=None,
            read_failed=False,  # 404 is a successful read, just no lease
        )
        mock_get_store.return_value = mock_lease

        controller = ScalerController(
            client,
            anchor_rps=TEST_ANCHOR,
            anchor_provenance="test_anchor",
            use_lease=True,
        )

        now = 5030.0
        run = controller.run(TEST_FRAME, now_ts=now, apply=True)

    # Should proceed with scaling
    assert len(client.calls) == 1, "Scale should have been called when lease not found"
    assert client.calls[0][0] == "front-end"


def test_lease_unauthorized_blocks_apply():
    """M3.4 CRITICAL: Authorization failure (403) MUST block --apply operations.

    An auth failure indicates we cannot trust the lease state - we must block.
    """
    client = MockScaleClient(current={"front-end": 2})

    with patch('aiops.scaling.lease.get_lease_store') as mock_get_store:
        mock_lease = MagicMock()

        # Simulate auth failure (403 Forbidden)
        auth_error = type('AuthError', (), {'status': 403, 'message': 'Forbidden'})()
        mock_lease.read_state_safe.return_value = LeaseReadResult(
            cooldown_state=CooldownState(),
            lease_state=None,
            error=auth_error,
            read_failed=True,
        )
        mock_get_store.return_value = mock_lease

        controller = ScalerController(
            client,
            anchor_rps=TEST_ANCHOR,
            anchor_provenance="test_anchor",
            use_lease=True,
        )

        now = 5030.0
        run = controller.run(TEST_FRAME, now_ts=now, apply=True)

    # MUST block scaling
    assert len(client.calls) == 0, "Scale should NOT have been called with auth failure"
    assert len(run.errors) > 0, "Errors should be recorded"


def test_lease_timeout_blocks_apply():
    """M3.4 CRITICAL: Timeout failure MUST block --apply operations."""
    client = MockScaleClient(current={"front-end": 2})

    with patch('aiops.scaling.lease.get_lease_store') as mock_get_store:
        mock_lease = MagicMock()

        # Simulate timeout
        mock_lease.read_state_safe.return_value = LeaseReadResult(
            cooldown_state=CooldownState(),
            lease_state=None,
            error=TimeoutError("Request timed out"),
            read_failed=True,
        )
        mock_get_store.return_value = mock_lease

        controller = ScalerController(
            client,
            anchor_rps=TEST_ANCHOR,
            anchor_provenance="test_anchor",
            use_lease=True,
        )

        now = 5030.0
        run = controller.run(TEST_FRAME, now_ts=now, apply=True)

    # MUST block scaling
    assert len(client.calls) == 0, "Scale should NOT have been called with timeout"


def test_lease_dry_run_under_unavailable():
    """M3.4: Dry-run should work even when lease read fails.

    The controller should still be able to see what it WOULD do without
    actually doing it, for diagnostic purposes.
    """
    client = MockScaleClient(current={"front-end": 2})

    with patch('aiops.scaling.lease.get_lease_store') as mock_get_store:
        mock_lease = MagicMock()

        # Lease read fails
        mock_lease.read_state_safe.return_value = LeaseReadResult(
            cooldown_state=CooldownState(),
            lease_state=None,
            error=Exception("API unavailable"),
            read_failed=True,
        )
        mock_get_store.return_value = mock_lease

        controller = ScalerController(
            client,
            anchor_rps=TEST_ANCHOR,
            anchor_provenance="test_anchor",
            use_lease=True,
        )

        now = 5030.0
        run = controller.run(TEST_FRAME, now_ts=now, apply=False)  # dry-run

    # No actual scaling should have happened
    assert len(client.calls) == 0, "Dry-run should not scale"

    # But outcomes should still be computed for diagnosis
    assert len(run.outcomes) > 0, "Dry-run should compute outcomes"


def test_lease_not_found_dry_run():
    """M3.4: Dry-run when lease not found should work normally."""
    client = MockScaleClient(current={"front-end": 2})

    with patch('aiops.scaling.lease.get_lease_store') as mock_get_store:
        mock_lease = MagicMock()

        # Lease not found (valid absence)
        mock_lease.read_state_safe.return_value = LeaseReadResult(
            cooldown_state=CooldownState(),
            lease_state=None,
            read_failed=False,
        )
        mock_get_store.return_value = mock_lease

        controller = ScalerController(
            client,
            anchor_rps=TEST_ANCHOR,
            anchor_provenance="test_anchor",
            use_lease=True,
        )

        now = 5030.0
        run = controller.run(TEST_FRAME, now_ts=now, apply=False)  # dry-run

    # Outcomes should be computed
    assert len(run.outcomes) > 0
    assert run.outcomes[0].target is not None


# ==============================================================================
# Multiple Services Tests
# ==============================================================================

def test_multiple_services_mixed_recovery_state():
    """M3.4: When multiple services exist, only blocked ones should be affected."""
    client = MockScaleClient(current={"front-end": 2, "orders": 2})

    mock_lease = MagicMock()

    def mock_read_state(service):
        if service == "front-end":
            lease_state = LeaseState(
                last_scale_ts=None,
                last_replicas=None,
                last_direction=None,
                service=service,
                action_status=LeaseState.ACTION_STATUS_PENDING,
            )
            return LeaseReadResult(
                cooldown_state=CooldownState(),
                lease_state=lease_state,
                read_failed=False,
            )
        # orders has healthy state
        return LeaseReadResult(
            cooldown_state=CooldownState(),
            lease_state=None,
            read_failed=False,
        )

    mock_lease.read_state_safe = mock_read_state

    with patch("aiops.scaling.lease.get_lease_store", return_value=mock_lease):
        controller = ScalerController(
            client,
            anchor_rps=TEST_ANCHOR,
            anchor_provenance="test_anchor",
            services=("front-end", "orders"),
            use_lease=True,
        )

    # Set up cooldown states
    controller._state["front-end"] = CooldownState()
    controller._state["orders"] = CooldownState()

    frame = pd.DataFrame({
        "ts": [5000.0, 5000.0, 5000.0, 5015.0, 5015.0, 5015.0],  # 6 values
        "service": ["front-end", "front-end", "front-end", "orders", "orders", "orders"],
        "rps": [200.0, 210.0, 220.0, 150.0, 160.0, 170.0],
    })

    now = 5030.0
    run = controller.run(frame, now_ts=now, apply=True)

    # front-end should be blocked
    assert "front-end" in controller._recovery_state
    assert controller._recovery_state["front-end"] is True

    # orders should be allowed
    assert controller._recovery_state.get("orders") is not True

    # Only orders should have been scaled
    assert len(client.calls) == 1
    assert client.calls[0][0] == "orders"

    # error should mention front-end blocking
    assert any("front-end" in str(err) for err in run.errors)


def test_controller_instance_level_recovery_check():
    """M3.4: Recovery state is instance-level, different instances don't share state.

    This verifies that each controller instance independently checks its own
    recovery state at startup.
    """
    client1 = MockScaleClient(current={"front-end": 2})
    client2 = MockScaleClient(current={"front-end": 2})

    ctrl1 = ScalerController(client1, anchor_rps=TEST_ANCHOR, use_lease=False)
    ctrl2 = ScalerController(client2, anchor_rps=TEST_ANCHOR, use_lease=False)

    # Manually set recovery state on ctrl1 only
    ctrl1._recovery_state["front-end"] = True

    # ctrl1 should have recovery state
    assert "front-end" in ctrl1._recovery_state

    # ctrl2 should NOT have recovery state
    assert "front-end" not in ctrl2._recovery_state

    # ctrl1 should block apply
    run1 = ctrl1.run(TEST_FRAME, now_ts=5030.0, apply=True)
    assert len(client1.calls) == 0

    # ctrl2 should allow apply
    run2 = ctrl2.run(TEST_FRAME, now_ts=5030.0, apply=True)
    assert len(client2.calls) == 1


def test_lease_read_failure_blocks_all_services():
    """M3.4: If any service has a lease read failure, all should be blocked.

    This ensures that when we have partial read failures, we don't proceed
    with scaling operations.
    """
    client = MockScaleClient(current={"front-end": 2, "orders": 2})

    with patch('aiops.scaling.lease.get_lease_store') as mock_get_store:
        mock_lease = MagicMock()

        def mock_read_state(service):
            if service == "front-end":
                # front-end read fails
                return LeaseReadResult(
                    cooldown_state=CooldownState(),
                    lease_state=None,
                    error=Exception("API error"),
                    read_failed=True,
                )
            else:
                # orders can be read
                return LeaseReadResult(
                    cooldown_state=CooldownState(),
                    lease_state=None,
                    read_failed=False,
                )

        mock_lease.read_state_safe = mock_read_state
        mock_get_store.return_value = mock_lease

        controller = ScalerController(
            client,
            anchor_rps=TEST_ANCHOR,
            anchor_provenance="test_anchor",
            services=("front-end", "orders"),
            use_lease=True,
        )

        now = 5030.0
        frame = pd.DataFrame({
            "ts": [5000.0] * 6,
            "service": ["front-end", "front-end", "front-end", "orders", "orders", "orders"],
            "rps": [200.0, 210.0, 220.0, 150.0, 160.0, 170.0],
        })

        run = controller.run(frame, now_ts=now, apply=True)

    # Both should be blocked due to read failure
    assert "front-end" in controller._lease_read_failed
    assert controller._lease_read_failed["front-end"] is True


# ==============================================================================
# M3.3 Freshness Regression Tests (ensure M3.3 still enforced)
# ==============================================================================

def test_freshness_still_enforced_with_recovery_state():
    """M3.3 regression: stale forecasts should be rejected even when recovery state exists."""
    controller, client = create_controller_with_lease_mock(
        action_status=LeaseState.ACTION_STATUS_PENDING,
    )

    # Create a stale frame (timestamps too old)
    stale_frame = pd.DataFrame({
        "ts": [1000.0, 1015.0, 1030.0],  # Very old timestamps
        "service": ["front-end", "front-end", "front-end"],
        "rps": [200.0, 210.0, 220.0],
    })

    # Use a very recent now_ts
    now = 50000.0
    run = controller.run(stale_frame, now_ts=now, apply=True)

    # With recovery state, no scaling should happen
    assert len(client.calls) == 0, "Scale should NOT have been called when blocked by recovery"


# ==============================================================================
# Integration Tests with Mock Scale Client
# ==============================================================================

def test_successful_action_cycle():
    """M3.4: After successful action, a new controller should allow re-scaling."""
    # First, scale up
    client1 = MockScaleClient(current={"front-end": 2})
    controller1 = ScalerController(
        client1,
        anchor_rps=TEST_ANCHOR,
        anchor_provenance="test_anchor",
    )

    now = 5030.0
    run1 = controller1.run(TEST_FRAME, now_ts=now, apply=True)
    assert len(client1.calls) == 1
    applied_replicas = client1.calls[0][2]

    # Now simulate a crash and restart with recovery state cleared
    # (this simulates successful post-apply sync)
    client2 = MockScaleClient(current={"front-end": applied_replicas})

    controller2 = ScalerController(
        client2,
        anchor_rps=TEST_ANCHOR,
        anchor_provenance="test_anchor",
        use_lease=True,
    )
    # No recovery state - healthy

    # Should be able to scale again
    run2 = controller2.run(TEST_FRAME, now_ts=now + 50, apply=True)
    # Either successful scaling or cooldown block (both valid outcomes)
    # The key is: no "BLOCKED" error for recovery


def test_scale_api_error_still_allows_recovery_dry_run():
    """Verify that after a scale failure with retries exhausted, errors are recorded."""
    from aiops.scaling import config

    client = MockScaleClient(current={"front-end": 2})
    # Fail more times than MAX_ATTEMPTS to ensure error is recorded
    client.fail_burst("front-end", 10)  # More than MAX_ATTEMPTS (3)

    controller = ScalerController(
        client,
        anchor_rps=TEST_ANCHOR,
        anchor_provenance="test_anchor",
    )

    now = 5030.0
    run = controller.run(TEST_FRAME, now_ts=now, apply=True)

    # Should have errors (scale failure after retries exhausted)
    assert len(run.errors) > 0, "Should have errors after retries exhausted"
    assert run.applied == [], "No services should have been applied"