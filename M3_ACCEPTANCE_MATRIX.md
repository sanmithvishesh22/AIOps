# M3 AIOps Implementation Gaps — Acceptance Matrix

- **Date:** 2026-11-16
- **Working directory:** `/Users/sanmithvishesh/Documents/Capstone/code/aiops-platform` (main branch, HEAD: c200901e0c7df6177734f21f4cb526663da51086)
- **Git status:** all pre-existing modified and untracked files preserved (no commit, no history rewrite)

---

## M3.1 — RCA Topology (Runtime Service Graph)

**Status:** SOURCE-LEVEL INTEGRATION COMPLETE ✓ — LIVE SPANS STILL BLOCKED ✗
(the backend is not deployed and the workloads export nothing)

### What the inspection found (read-only, live cluster)

| Question | Answer |
|---|---|
| 1. Is an OTLP collector already available? | **No.** `deploy/monitoring/` installs only kube-prometheus-stack 92.21.2. No collector, Jaeger, Tempo or Zipkin service/pod exists in the cluster. |
| 2. Is there a trace exporter in the application workload? | **No.** The Sock Shop workloads are the classic `weaveworksdemos/*` images (`carts:0.4.8`, `catalogue:0.3.5`, `front-end:0.3.12`, `orders:0.4.7`, `payment:0.4.3`, `shipping:0.4.8`, `user:0.4.7`, …). None carries an OTLP exporter; the only tracing-shaped env var is `shipping`'s `ZIPKIN=zipkin.jaeger.svc.cluster.local`, which points at a service that does not exist and is disabled by `-Dspring.zipkin.enabled=false`. |
| 3. Where are spans exported? | **Nowhere.** The pinned revision's `deploy/kubernetes/manifests-jaeger/` (Jaeger all-in-one + `catalogue`/`payment`/`user` deployments with `ZIPKIN=…`) is NOT part of `complete-demo.yaml`, which is what `cluster/bootstrap.sh` applies. |
| 4. Where are spans stored? | **Nowhere.** No trace backend is deployed. |
| 5. How does the RCA pipeline retrieve them? | **It did not.** `culprit_rank.run_from_db()` called `build_rca_rows()` with the static `SERVICE_DEPENDENCIES`; `aiops/rca/traces.py::collect_spans()` raised `NotImplementedError`; `init_otel_receiver()` needed `opentelemetry-sdk`, which is not in `requirements.txt`. |
| 6. Are real span-derived edges used in culprit ranking? | **No — now yes, once a backend exists.** The reader and the wiring are implemented (below); they are exercised by fixture tests only. |
| 7. What exact configuration is missing? | (a) a trace backend, (b) instrumented workloads, (c) `RCA_TRACE_ENDPOINT` for the RCA lane, (d) for the *pinned* images: the workloads speak **Zipkin**, not OTLP — an OTLP path needs different images. |

### Implementation (source level)

`aiops/rca/trace_source.py` (new) — the span SOURCE that was missing:
- `TraceSource`: reads spans over HTTP, never raises, returns `TraceFetchResult(ok, spans, reason, traces, spans_seen, spans_rejected)`
- `jaeger_spans_to_contract()`: Jaeger query-API payload → the span contract (ids, `CHILD_OF` parent links, `service.name` from `processes`, `span.kind`, µs → ns)
- `otlp_spans_to_contract()`: OTLP/JSON `resourceSpans` → the same contract (base64 ids → hex)
- `source_from_env()`: `RCA_TRACE_ENDPOINT` / `RCA_TRACE_SERVICES` / `RCA_TRACE_LOOKBACK` / `RCA_TRACE_LIMIT` / `RCA_TRACE_TIMEOUT_S` / `RCA_TRACE_BACKEND`

`aiops/rca/culprit_rank.py` — the wiring:
- `resolve_graph_edges()` returns `(edges, provenance)`; a trace-derived graph is preferred, the static graph is the documented fallback, and the reason for a fallback is recorded
- `build_rca_rows(..., graph_source=…)` stamps `meta["graph_source"]` on every row (`trace` | `static`)
- `run_from_db()` returns `graph_source` + `graph_provenance`; the CLI prints them

`deploy/observability/` (new, OPT-IN — not applied by `make up`):
- `jaeger.yaml`: Jaeger all-in-one (Zipkin receiver :9411, query :16686), image pinned by digest `jaegertracing/all-in-one@sha256:12fa17a2…` (multi-arch amd64+arm64) — the upstream manifest floats `latest`
- `instrument-sockshop.sh`: dry-run by default; `--apply` required; refuses the protected `kind-aiops` context; sets the same `ZIPKIN` env upstream uses, without replacing the digest-pinned images

### Edge-direction defect found and fixed

The parent-child edge was `(child.service → parent.service)`, i.e. the **inverse**
of `SERVICE_DEPENDENCIES` (`front-end → orders` = "front-end calls orders").
With Zipkin/Brave spans — where the caller's CLIENT span is the parent of the
callee's SERVER span — that produced inverted edges plus self-edges
(`front-end → front-end`), so a trace graph would have propagated anomaly
scores in the opposite direction from the static graph it replaces.

Fixed: an edge `(A, B)` now always means **"A calls B"** (parent side is the
caller), and intra-service hops are skipped. `traces.py` selftest,
`dependency_graph` selftest and `test_traces.py` were updated to the corrected
convention.

### Findings
- ✅ Trace-derived edges reach culprit ranking and change the ranking (`test_trace_derived_edges_change_the_culprit_ranking`)
- ✅ Edge direction matches the static graph: `(source, target)` = "source calls target"
- ✅ Provenance on every row: `meta["graph_source"]` ∈ {`trace`, `static`}
- ✅ A failed fetch never fabricates edges and never claims the static graph is live
- ✅ An empty backend is reported as "no usable spans", not as a trace graph
- ✅ Malformed payloads are skipped and counted, never guessed
- ✅ No synthetic relationships: edges only from real span relationships
- ✅ RCA consumers remain compatible (only an additive meta key)
- ❌ **No live span has reached RCA** — the backend is not deployed and the workloads export nothing

### Test Coverage (fixture, not live)
`aiops/rca/test_trace_source.py` (23 tests) uses payloads shaped exactly like
the real backends' responses — a Jaeger query-API document with the
Zipkin/Brave span layout Sock Shop produces, and an OTLP/JSON export with
base64 ids. **These are fixtures: no collector is contacted.** A live
verification needs the backend deployed and instrumented workloads, then
`RCA_TRACE_ENDPOINT` set and `python -m aiops.rca --from-db` reporting
`RCA graph source: trace`.

---

## M3.2 — Explainability (Feature Attribution)

**Status:** COMPLETE (implementation verified)

### Implementation
`aiops/explainability/attribution.py` defines 6 features per Contract-H:
- `p95_ms`, `error_rate`, `cpu`, `mem`, `replicas`, `rps`

The `explain_score()` function computes absolute deviations; `build_attribution()` normalizes to sum=1.

### Edge Cases Handled
| Edge Case | Location | Observation |
|-----------|----------|-------------|
| Insufficient baseline history | `from_db.py:160-161` | `MIN_BASELINE_SAMPLES=20` → `insufficient_baseline_history` omission |
| NaN/Infinity values | `from_db.py:121-124` | `math.isfinite()` check → `invalid_feature_value` omission |
| Null/None values | `from_db.py:121-124` | `math.isfinite()` check |
| Missing feature in vector | `from_db.py:133-136` | Returns `missing_feature_{name}` omission |
| Zero deviation (all features equal) | `attribution.py:51-57` | Returns normalized dict with all 0.0 values |
| Empty attributions | `summary.py:7-8` | Returns "{service}: anomaly detected." |

### Test Coverage
- `aiops/explainability/test_from_db.py` provides comprehensive tests for:
  - Missing features (line 92-99)
  - Null/non-finite features (line 102-110)
  - Duplicate records (line 113-120)
  - Missing detection pairs (line 123-136)
  - Invalid detection values (line 139-151)
  - Missing/mismatched RCA records (line 154-167)
  - Feature value boundary matching (line 170-178)
  - Baseline computation with median and half-open interval (line 181-239)
  - Zero baseline + zero deviation valid case (line 242-253)
  - Idempotency/replay (line 256-299)
  - CLI selftest and error reporting (line 302-336)

---

## M3.3 — Forecast QA Gate & Freshness Validation

**Status:** IMPLEMENTED ✓ (freshness validation ENFORCED in production path)

### Implementation

#### Model-Quality Gate (existing)
`aiops/forecasting/pipeline.py:135-166` contains `assert_main_beats_baselines()`:

```python
def assert_main_beats_baselines(comparisons: dict[str, dict | None]) -> None:
    """QA gate (D3-002.5 / QA-004.2): main must beat BOTH baselines.

    Fails loud: a missing baseline metric → ValueError; main not strictly
    better → AssertionError naming the services that failed.
    """
```

#### Freshness Policy (M3.3) - VALIDATION IMPLEMENTED
Added to `aiops/forecasting/pipeline.py:243-482`:
- **Execution age threshold**: `current_ts - forecast_ts ≤ 2 × HORIZON_S`
- **Input age threshold**: `forecast_ts - latest_input_ts ≤ 1 × HORIZON_S`

Classes:
- `FreshnessResult`: immutable result with `valid`, `forecast_age_s`, `input_age_s`
- `ForecastWithQuality`: combines freshness + quality validation

Functions:
- `validate_forecast_freshness()`: validates single forecast freshness
- `validate_forecast_freshness_for_run()`: validates all services in a run

Uses frozen constant `HORIZON_S` from `aiops/core/config.py:40`.

#### Production Integration (from_db.py)
Added to `aiops/forecasting/from_db.py`:
- `FrameFreshnessResult` class: validates freshness per service in DataFrame
- `validate_frame_freshness()`: validates forecast freshness for production use
- Exported via `aiops.forecasting.from_db.__all__`

### Verification
- QA-004.2 test in `aiops/forecasting/selftest.py:208` verifies the gate passes on fixture
- Main forecast error < BOTH `snaive` AND `tree` baselines
- Selftest passes: `forecast selftest OK — kinds=('forecast_p95', 'forecast_p95_snaive', 'forecast_p95_tree') horizon=120s cadence=15s steps=8`
- Freshness selftest passes: `forecast freshness selftest OK`
- Production integration tested with DataFrame validation

### M3.3 Freshness Enforcement (PRODUCTION BOUNDARY)
Added to `aiops/scaling/controller.py:233-236`:

```python
# ---- M3.3: Pre-validate frame freshness to check for missing services
frame_freshness = self._validate_frame_freshness(frame, execution_ts=ts)
```

Per-service freshness check added at line 259-281:

```python
# ---- M3.3: Check freshness for this service ----
svc_freshness = frame_freshness.services.get(service)
if svc_freshness is not None and not svc_freshness.valid:
    run.outcomes.append(ServiceOutcome(
        service, current, forecast_rps, None,
        f"freshness_rejected:{svc_freshness.reason or 'invalid'}",
        False, error=svc_freshness.reason or "invalid freshness",
    ))
    continue
```

**Freshness is NOW ENFORCED:** Stale forecasts are rejected at the decision boundary, preventing any scaling operation from stale data.

### M3.3 Reference-Clock Fix (frame-relative clock removed)
The first enforcement pass judged freshness against the frame's own newest
timestamp, which makes every frame fresh **by construction** — the exact
failure mode M3.3 exists to prevent. Two clocks are now separate:

| Clock | Source | Used for |
|---|---|---|
| `ts` | `now_ts` if injected, else `frame["ts"].max()` | row stamp + cooldown (deterministic per decision, PS-2/PS-4) |
| `freshness_ts` | `now_ts` if injected, else **wall clock** | M3.3 freshness validation |

`aiops/forecasting/from_db.py::validate_frame_freshness()` now treats the
frame as the *input* data and the forecast as produced at the reference time,
so the measured age is the **input age** (`reference − newest observation`),
which is what decides staleness in the runtime path.

`aiops/scaling/test_freshness.py` (5 tests) locks the behaviour in:
- default (wall) clock rejects a 1-hour-old frame — no target, no scale call
- default (wall) clock accepts a frame inside the input-age threshold
- an injected `now_ts` decides freshness in both directions
- regression guard: the frame-relative reference is *not* used
- the input-age threshold is exactly `HORIZON_S`

### Test Coverage (Freshness)
- Forecast exactly at 2× horizon boundary (valid)
- Forecast just beyond 2× horizon (stale execution)
- Input beyond 1× horizon from forecast timestamp (stale input)
- Valid forecast with fresh input
- Missing forecast and missing input
- Invalid timestamp (non-finite, future)
- Stale input with recent forecast
- Strict mode raises `FreshnessError`
- Clock boundary behavior
- Production: `validate_frame_freshness()` validates entire DataFrame
- Scaler boundary: `aiops/scaling/test_freshness.py` (wall clock vs injected clock)

---

## M3.4 — Cooldown State Persistence

**Status:** IMPLEMENTED ✓ WITH FAIL-CLOSED SEMANTICS AND RECOVERY ENFORCEMENT ✓**

### Action-Status Lifecycle and Recovery Blocking

The `LeaseState.action_status` field enables durable multi-process coordination with recovery semantics:

| State | Meaning | Recovery Needed? | Apply Allowed? |
|-------|---------|------------------|----------------|
| `None` | Healthy - state consistent | No | Yes (if cooldown) |
| `"pending_action"` | Coordination established, scale not applied | **Yes** | **No (BLOCKED)** |
| `"completed_action"` | Scale applied, coordination complete | No | Yes |
| `"needs_recovery"` | Scale may have succeeded, persistence failed | **Yes** | **No (BLOCKED)** |

**Recovery Flow:**
1. Controller starts with `use_lease=True` → reads `LeaseState.action_status`
2. If `needs_recovery()` returns True → records `_recovery_state[service] = True`
3. **Recovery blocks apply**: `services_blocked_by_recovery` check before scale loop
4. Dry-run (apply=False) allows diagnosis without blocking
5. Operator must manually reconcile before `apply=True`

### Implementation
`aiops/scaling/lease.py` provides Kubernetes Lease-backed persistence:

**LeaseState dataclass**:
- `last_scale_ts`, `last_replicas`, `last_direction`: cooldown state
- `service`: service name for identification
- `version`: state schema version (`"1.0"`); anything else is untrusted
- `action_status`: M3.4 recovery tracking field (None|"pending_action"|"completed_action"|"needs_recovery")
- `to_json()` / `from_json()`: JSON serialization for Lease storage; `from_json()` is STRICT (raises `LeaseStateError`)
- `needs_recovery()`: returns True if action_status indicates pending or needs recovery
- `is_healthy()`: returns True if no recovery needed

**LeaseReadResult**: the read outcome — `cooldown_state`, `lease_state`,
`error`, `read_failed`, plus `success` / `needs_recovery` / `malformed`.

**LeaseStore class**:
- Singleton pattern via `get_lease_store()`
- `_lease_name(service)`: generates `scaler-cooldown-{service}` name
- `_read_raw(service)`: distinguishes confirmed absence (404) from any other failure
- `read_state_safe(service)`: the controller-facing read (absence / state / failure)
- `get_state(service)`: same result type as `read_state_safe` (kept as the explicit entry point)
- `get(service)`: returns the `CooldownState`; RAISES on failure instead of failing open
- `set(service, CooldownState, action_status=..., owner=...)`: persists with a resource-version guarded PATCH
- `delete(service)`: cleanup operation
- Retry logic: 5 attempts with exponential backoff (base 0.1s); 409 conflicts are retried
- Namespace: `SCALER_LEASE_NAMESPACE` → `SOCK_NS` → "sock-shop"

**Atomic Updates**:
- The PATCH carries `metadata.resourceVersion` read a moment earlier:
  the API server rejects it with 409 if the Lease changed in between
- The state JSON lives in the `aiops.cooldown.state` annotation

### Production Integration (controller.py)
`aiops/scaling/controller.py` now includes:
- `use_lease` parameter in `ScalerController.__init__`
- Reads initial cooldown state from Lease at startup
- **M3.4 Recovery Check**: uses `read_state_safe()` to see `action_status`
- **FAIL-CLOSED**: a lease WRITE failure (return value `False`) BLOCKS the scale
- **FAIL-CLOSED**: a lease READ failure — including malformed state — BLOCKS the scale
- **Action lifecycle**: `pending_action` written before the scale, `completed_action`
  after it, `needs_recovery` when the post-apply sync fails, cleared when a
  scale provably did not happen
- Every controller records its identity (`host:pid`) in the Lease holder

**M3.4 Recovery State Integration**:
At controller initialization with `use_lease=True`:
- `read_state_safe()` is called per service
- If the read failed → the service is added to `_lease_read_failed` → apply BLOCKED
- If `needs_recovery()` is True → the service is added to `_recovery_state` → apply BLOCKED
- Dry-run (apply=False) still reports the blocked state without mutating anything

### Fail-Closed Safety Invariant VERIFIED
> **If cooldown state cannot be established or safely coordinated, an apply operation must not proceed.**

✅ **VERIFIED** - Lease write failure during coordination blocks the apply operation.

### Defects found in this pass (and fixed)

The first M3.4 pass had the *shape* of fail-closed semantics but not the
behaviour. Five real defects, all now fixed and covered by tests:

| # | Defect | Consequence | Fix |
|---|---|---|---|
| 1 | **Malformed persisted state was downgraded to "no cooldown"** — `read_state_safe()` caught the parse error and returned an empty state with `read_failed=False` | a corrupt annotation silently cleared the cooldown → a duplicate scale | `LeaseState.from_json()` is strict and raises `LeaseStateError`; the read maps it to `read_failed=True` → **apply blocked** |
| 2 | **`action_status` was never persisted** — `set()` built the state with `LeaseState.from_cooldown_state()`, which left `action_status=None` | the whole recovery lifecycle was a no-op: a crash between "coordination written" and "scale applied" left nothing to detect | the write path takes `action_status`; the controller writes `pending_action` before the scale, `completed_action` after, `needs_recovery` when the post-apply sync fails |
| 3 | **The "fail-closed" write check was dead code** — `LeaseStore.set()` reports failure by *returning* `False`, but the controller only caught exceptions | a failed coordination write was ignored and the scale proceeded anyway | the controller checks the return value and blocks the scale |
| 4 | **No resource-version guard** — `set()` read `resource_version` and then never used it; the PATCH had no precondition | two controllers could overwrite each other's cooldown state (lost update) and both scale | the PATCH carries `metadata.resourceVersion`; a 409 conflict is retried (re-read, re-patch) up to `retry_count` times |
| 5 | **The Lease namespace defaulted to a SERVICE name** — `namespace or config.SERVICES[0]` → "front-end" | Leases would be created in a namespace named after a service | default is `SOCK_NS` (override: `SCALER_LEASE_NAMESPACE`) |

Also hardened: `get_state()` no longer returns a `(None, None)` sentinel
(it returns the same `LeaseReadResult` as `read_state_safe()`), and `get()`
raises `LeaseStateError`/`LeaseStoreError` instead of failing open.

### Untrusted persisted state — what is now refused

`LeaseState.from_json()` raises `LeaseStateError` (→ apply blocked) for:
non-JSON payloads, JSON that is not an object, missing `service`/`version`,
unknown fields, an unsupported `version`, a non-numeric / non-finite /
negative `last_scale_ts`, a non-integer / negative `last_replicas`, an
unknown `last_direction`, and an unknown `action_status`. An empty
`action_status` means "unset" and is accepted.

### Safety Verification
- ✅ Read failure at startup: **BLOCKS apply** (fail-closed with explicit error)
- ✅ Lease not found (404): allowed to proceed with empty state (confirmed absence)
- ✅ Unauthorized response (403): **BLOCKS apply** (fail-closed)
- ✅ Timeout: **BLOCKS apply** (fail-closed)
- ✅ **Malformed persisted state: BLOCKS apply** (was: silently allowed)
- ✅ **Unknown `action_status`: BLOCKS apply** (was: silently allowed)
- ✅ Write failure during coordination: scale BLOCKED with explicit error
- ✅ Conflict exhaustion: retry logic → eventual failure → block scale
- ✅ Active cooldown: `gate_scale()` blocks apply
- ✅ Dry-run: `apply=False` → no mutations, even when lease unavailable
- ✅ `--apply`: remains explicitly required
- ✅ Failed scale: the in-flight marker is cleared (the scale provably did not happen)
- ✅ Post-apply sync failure: the lease keeps an in-flight marker → the next apply blocks
- ✅ Concurrency: resource-version guarded PATCH, conflict retried, no lost update
- ✅ Two controllers: the second one sees the marker and does not scale

**M3.4 Recovery State Enforcement (CRITICAL FIX):**
- ✅ `action_status="pending_action"` → `needs_recovery()` returns True → **apply BLOCKED**
- ✅ `action_status="needs_recovery"` → `needs_recovery()` returns True → **apply BLOCKED**
- ✅ `action_status=None` → `needs_recovery()` returns False → apply proceeds (if cooldown clear)
- ✅ `action_status="completed_action"` → `needs_recovery()` returns False → apply proceeds
- ✅ Recovery blocking verified in `test_lease_recovery.py` (18 tests) and `test_lease_state.py` (58 tests)

**Lease Read Semantics (DISTINCTION CRITICAL):**
The code now distinguishes between:
- **Success, Lease exists**: returns valid `CooldownState` and `LeaseState`
- **Success, Lease not found (404)**: returns empty `CooldownState`, `LeaseState=None`, `read_failed=False`
- **Success, Lease without a state annotation**: empty state, `read_failed=False`
- **API read failure**: returns `CooldownState()`, `LeaseState=None`, `read_failed=True` → **BLOCKS apply**
- **Malformed/untrusted persisted state**: `read_failed=True`, `malformed=True` → **BLOCKS apply**

This ensures fail-closed semantics: API failures AND corrupt state block
scaling; only a confirmed absence (404) allows it.

### Failure Window Analysis
1. Lease coordination write succeeds ✅ (`pending_action` persisted)
2. Scaling action succeeds ✅
3. Post-apply lease sync fails ⚠️

**Recovery Behavior:**
- The in-memory state IS correct (updated at step 2)
- The lease still says `pending_action` (or `needs_recovery`) → the next
  controller **blocks** until an operator reconciles. This is the intended
  fail-safe: an unpersisted action outcome is treated as an unknown outcome.
- The failure is reported in `run.errors`, not only logged.

### Test Coverage
`aiops/scaling/test_lease_state.py` (58 tests) drives the REAL `LeaseStore`
and the REAL controller against a fake coordination API that behaves like
Kubernetes (404 on a missing Lease, 409 on a stale `resourceVersion`):
- strict parsing of every untrusted-payload class listed above
- read semantics: absence / no annotation / 403 / 500 / 503 / 401 / timeout
- **every blocked case asserts `client.calls == []`** — a blocked operation
  makes no scaling API call at all
- the action lifecycle: `pending_action` → `completed_action`; a failed
  scale clears the marker; a failed post-apply sync leaves a blocking marker
- restart: a new controller reads the persisted state and may scale again
- two-controller coordination: the second controller does not scale
- the 409 conflict is retried rather than swallowed

`aiops/scaling/test_lease_recovery.py` (18 tests) covers the recovery block
itself: `pending_action` and `needs_recovery` refuse `--apply`, a healthy or
completed action allows it, and a mixed multi-service run scales only the
unblocked service. Its mock Lease store is installed before controller
construction, because the controller reads the Lease during `__init__`; a
post-construction mock would leave a real read failure behind and block every
case.

This ensures that `ACTION_STATUS_PENDING` or `ACTION_STATUS_NEEDS_RECOVERY` at startup prevents any `--apply` operation until the operator resolves the ambiguity.

**Live Integration BLOCKED** pending owner approval for:
- Namespace for Lease objects (`sock-shop`)
- RBAC updates for `update` on Leases

See `OWNER_DECISIONS.md:111-235` for detailed analysis.

---

## M3.5 — Dashboard API Resources

**Status:** FROZEN (Contract-E specifies exactly 6 resources)

### Contract-E Definition
`docs/CONTRACTS.md:108-115`:

```markdown
## E — dashboard read-API shapes (`aiops/dashboard`, Express)

Dev 4 owns; pinned in Phase 0:
`GET /api/{anomalies,rca,predictions,forecasts,remediations,experiments}`, each a
documented JSON array over `inference` / experiment rows (backed by `store.recent()`
and the relational tables). **Read-only, localhost-only via NodePort, no auth** — a
deliberate v1 constraint, not an oversight. No secrets in responses or logs.
```

### Implemented Resources
`aiops/dashboard/bridge.py:70-77`:

```python
INFERENCE_RESOURCES = {
    "anomalies": ("detect", ("anomaly_score", "anomaly_score_seq", "anomaly_flag")),
    "rca": ("rca", ("culprit_rank",)),
    "predictions": ("predict", ("breach_prob", "breach_duration_est")),
    "forecasts": ("forecast", ("forecast_p95", "forecast_p95_snaive", "forecast_p95_tree")),
}
RELATIONAL_RESOURCES = ("remediations", "experiments")
RESOURCES = tuple(INFERENCE_RESOURCES) + RELATIONAL_RESOURCES
```

### Missing Endpoints (Not a Bug)
Per `DEPLOYMENT.md:451-460`:

> "Dashboard explainability and scaling resources — Contract-E decision required.
> Contract E freezes exactly six routes, so no endpoint is added here. If approved,
> the backward-compatible proposal is `GET /api/explanations` for
> `inference(module='explain', kind='attribution')` and `GET /api/scaling` for
> `inference(module='scaler', kind='replicas_target')`."

**These endpoints do not exist because Contract-E explicitly enumerates only 6 routes. Adding them requires a Contract-E decision and corresponding API/UI tests.**

---

## Summary Table

| Requirement | Source Implementation | Production Call-Path | Safety Behavior | Offline Coverage | Mock Integration | Live External | Live Deployment |
|-------------|----------------------|----------------------|-----------------|------------------|------------------|---------------|-----------------|
| M3.1 RCA topology | ✅ `traces.py` + `trace_source.py` | ✅ Reader wired into `run_from_db()` | ✅ Provenance on every row; no fabricated edges | ✅ 48 RCA tests + selftests | ⚪ Fixture payloads | ⛔ No backend deployed | ⛔ BLOCKED |
| M3.2 Explainability | ✅ `attribution.py` | ✅ Integrated in detect/explain | ✅ Fail-loud on quality | ✅ Selftest verifies | ⚪ Mock only | ⛪ Not applicable | ⛪ Not applicable |
| M3.3 Forecast QA gate | ✅ `pipeline.py` | ✅ Gate in `assert_main_beats_baselines()` | ✅ Fail-loud on quality | ✅ Selftest verifies | ⚪ Mock only | ⛪ NOT VERIFIED | ⛪ NOT VERIFIED |
| M3.3 Forecast Freshness | ✅ `pipeline.py`, `from_db.py`, `controller.py` | ✅ ENFORCED at decision boundary | ✅ Wall-clock reference; blocks stale forecasts | ✅ 5 freshness regression tests | ⚪ Mock only | ✅ Verified live (stale frame rejected) | ⛪ NOT VERIFIED |
| M3.4 Cooldown persistence | ✅ `lease.py`, `controller.py` | ✅ Integrated with fail-closed | ✅ FIXED - blocks on read failure, malformed state, unknown status, write failure, recovery marker | ✅ 76 lease tests | ⚪ Fake k8s API | ⛔ Not attempted (no Lease mutation) | ⛔ BLOCKED |
| M3.5 Dashboard API | ✅ `bridge.py` | N/A (read-only) | ✅ No mutation risk | ✅ 6 resources mapped | ⚪ Mock only | ⛪ Not applicable | ⛪ Not applicable |

---

## Deployment Environment Feasibility

**Measured on this machine (2026-11-16, read-only inspection of the live
`kind-aiops` cluster and the Docker VM):**

| Item | Measured |
|---|---|
| Host RAM / CPUs | 16.00 GiB / 10 vCPU |
| Docker VM RAM (the limit kind actually lives under) | **11.67 GiB** |
| kind node containers in use | control-plane 1.37 GiB, worker 2.79 GiB, worker2 3.05 GiB → **7.21 GiB (62 % of the VM)** |
| Running pods (63) — summed requests | 3.4 cores / **7.54 GiB** |
| Per-namespace requests | aiops 2.75 GiB, sock-shop 2.66 GiB, chaos-mesh 1.00 GiB, monitoring 0.50 GiB, kube-system 0.38 GiB |
| Free host disk | 310 GiB (Docker: 20.6 GB images, 55.1 GB volumes, 10.7 GB build cache) |

**Requirement calculation:**

| Component | Memory |
|---|---|
| kind control plane + 2 workers (measured) | 7.21 GiB |
| E2E additions not in the steady state: k6 load Job, Chaos Mesh fault pods, the ML cronjob fleet (ingest runs every 5 min, 256 Mi request each, PyTorch/pandas/pandas frames), the TimescaleDB write path under load, a trace backend if M3.1 is enabled (+0.5 GiB for Jaeger) | +2.5 … 4.0 GiB |
| Container-runtime and Docker-VM headroom (page cache, kubelet, logs) | +2.0 GiB |
| **Total** | **≈ 12 – 13.5 GiB** |

So the ≥16 GiB Docker allocation is the right call: 11.67 GiB is below the
measured requirement, and the shortfall shows up as OOMKills — the cluster
already records `catalogue-db` and `rabbitmq` OOMKilled at their 1 GiB
limits (see `cluster/bootstrap.sh`).

**A cheaper, still-honest profile (if a 16 GiB host is unavailable):**
drop to 1 control plane + 1 worker (−2.8 GiB), disable Chaos Mesh until the
experiment phase (−1.0 GiB), and add `ttlSecondsAfterFinished` to the
CronJobs — the `aiops` namespace currently keeps **20 finished/failed pods**
(5 Succeeded, 15 Failed) that hold no memory but keep 256 Mi of *requests*
each, so they inflate the scheduling footprint permanently. That gets the
steady state to ≈ 6.5 GiB and the E2E peak to ≈ 9.5 GiB, which fits in the
current 11.67 GiB VM — but it is a reduced testbed, not the pinned profile.

**Can the pinned artefacts be retrieved? YES.**

| Artefact | Result |
|---|---|
| `microservices-demo/microservices-demo@9dff06fa…` `deploy/kubernetes/complete-demo.yaml` | retrievable (HTTP 200, 890 lines, 13 workloads) |
| The same revision's `deploy/kubernetes/manifests-jaeger/` (jaeger.yaml + 3 instrumented deployments) | retrievable — the trace path the platform never deployed |
| Sock Shop images (by digest, as `cluster/bootstrap.sh` pins them) | `weaveworksdemos/*@sha256:…` — all present in the local Docker cache, already pulled |
| `jaegertracing/all-in-one` | available for linux/amd64 **and** linux/arm64; pinned here as `@sha256:12fa17a231abded2c3b5b715bd252a043678495c588cbe772173991fbdcdf7c8` (1.65.0) |
| OTel Collector image | not pinned anywhere in the repo; would need a new digest pin |

**Options for an authorized environment (none exercised in this task):**
1. **A separate ≥16 GiB development machine** — the smallest change: same
   kind config, same digests, no code edits. 8 vCPU / 16 GiB RAM / 100 GiB
   free disk is comfortable; 6 vCPU / 24 GiB is comfortable for the E2E peak.
2. **An authorized remote VM** — the same shape over SSH; the repo's
   `KUBECONFIG` guards (`verify-isolated-kubeconfig`) already refuse to act
   on a shared kubeconfig, so a dedicated kubeconfig file is required.
3. **CI / cloud Kubernetes** — the only option that gives a disposable,
   reproducible environment per run; needs the Sock Shop images to be
   pullable from the registry (they are public, `weaveworksdemos/*`), plus
   the pinned Jaeger digest. Note the pinned Sock Shop images are
   **linux/amd64 only**, so a CI runner must be amd64 (or use qemu).
   Cost/latency of pulling ~2 GB of images per run is the main drawback.

**Nothing was created, deployed or mutated to produce this section** — the
numbers come from `docker stats`, `docker system df`, `kubectl get pods -o json`
and `sysctl`, all read-only.

---

## Verification Commands

```bash
cd /Users/sanmithvishesh/Documents/Capstone/code/aiops-platform

# Git safety
git status --porcelain | wc -l  # 102 lines (all pre-existing changes preserved)
git diff --check                # passes (no trailing whitespace)
git log --oneline -1            # c200901 SEC: Resolve body-parser high severity advisory

# Focused: RCA (M3.1)
python3 -m pytest aiops/rca/ -q                       # 48 passed
python3 -m aiops.rca --selftest                      # dependency_graph + traces + trace_source + culprit_rank OK

# Focused: Lease (M3.4)
python3 -m pytest aiops/scaling/test_lease_recovery.py aiops/scaling/test_lease_state.py -q   # 76 passed
python3 -m aiops.scaling --selftest                  # OK

# Focused: M3.3 freshness (regression)
python3 -m pytest aiops/scaling/test_freshness.py -q # 5 passed

# Full Python suite
python3 -m pytest aiops/ -q                          # 272 passed

# Every module selftest
make selftest                                         # all OK

# Deployment tests
python3 -m pytest aiops/core/test_deployment_config.py aiops/test_deployment_static.py -q   # 15 passed
```


---

## M2 Acceptance — Deployment Static Verification

**Status:** PASS (source-level verification complete)

| Check | Status | Evidence |
|-------|--------|----------|
| Dedicated kubeconfig | PASS | `aiops-m2-verify.kubeconfig` exists; guarded by `test_make_deploy_refuses_*` tests |
| Protected cluster guards | PASS | `Makefile` checks prevent `kind-aiops` mutation; 8 guards in `test_deployment_static.py` |
| Image digest pins | PASS | All rendered charts use `@sha256:` references; verified in `DEPLOYMENT.md:160-203` |
| Schema unmodified | PASS | `test_migration_is_included_and_experiment_schema_is_not_modified_by_task` passes |
| Workflow jobs suspended | PASS | CronJobs configured with `forbid` concurrency and no schedule |
| Idempotency | PASS | Bootstrap checks for existing resources before reapply |
| ConfigMap/Secret references | PASS | `test_configmap_and_secret_references_have_bootstrap_sources` passes |

**Note:** Full E2E deployment blocked by resource constraints (DEPLOYMENT.md:220-230). M2 verification is source-level only.

---

## New Files Added

1. `aiops/rca/traces.py` — OTLP span adapter for M3.1
2. `aiops/rca/test_traces.py` — integration tests for M3.1
3. `aiops/rca/trace_source.py` — **M3.1**: the span SOURCE (Jaeger query API + OTLP/JSON reader, `TraceSource`, `TraceFetchResult`)
4. `aiops/rca/test_trace_source.py` — **M3.1**: 23 tests over realistic Jaeger/OTLP payloads
5. `aiops/scaling/lease.py` — **M3.4**: Lease-backed cooldown persistence (strict state parsing, action lifecycle, resource-version guard)
6. `aiops/scaling/test_lease_recovery.py` — 18 tests for M3.4 read failure safety and recovery enforcement
7. `aiops/scaling/test_lease_state.py` — **M3.4**: 58 tests: untrusted state, action lifecycle, conflict retry, two-controller coordination
8. `aiops/scaling/test_freshness.py` — **M3.3**: 5 regression tests for the wall-clock freshness reference
9. `deploy/observability/jaeger.yaml` — **M3.1** (opt-in): Jaeger all-in-one, image pinned by digest
10. `deploy/observability/instrument-sockshop.sh` — **M3.1** (opt-in): dry-run-by-default instrumentation

## Modified Files (Production Path Integrations)

1. `aiops/rca/__init__.py` — trace + trace-source exports
2. `aiops/rca/__main__.py` — the selftest now runs the traces, trace_source and culprit_rank checks too
3. `aiops/rca/traces.py` — **M3.1**: edge-direction fix (an edge now always means "source calls target", matching `SERVICE_DEPENDENCIES`); intra-service hops are skipped
4. `aiops/rca/dependency_graph.py` — selftest updated to the corrected edge convention
5. `aiops/rca/culprit_rank.py` — **M3.1**: `resolve_graph_edges()`, `graph_source` in every row's meta, provenance in the run result and CLI output
6. `aiops/rca/test_traces.py` — expectations updated to the corrected edge convention; intra-service hop test added
7. `aiops/rca/test_from_db.py` — the row-meta contract now includes `graph_source`
8. `aiops/scaling/__init__.py` — exports `LeaseReadResult`, `LeaseStateError`
9. `aiops/scaling/controller.py` — **M3.3**: wall-clock freshness reference (unchanged contract); **M3.4**: action lifecycle (`pending_action`/`completed_action`/`needs_recovery`), write-failure blocking, controller identity
10. `aiops/scaling/lease.py` — **M3.4**: strict `from_json()`, `LeaseStateError`, `read_state_safe()` fail-closed on malformed state, `set(action_status=…, owner=…)`, resource-version guarded PATCH with 409 retry, namespace default fixed
11. `aiops/forecasting/from_db.py` — **M3.3**: `validate_frame_freshness()` measures the input age against the reference clock
12. `aiops/forecasting/pipeline.py` — **M3.3**: freshness validation primitives
13. `aiops/scaling/selftest.py` — updated transient-failure test to use valid timestamps

---

## Remaining Blockers

1. **M3.1 Live Trace Ingestion** — the reader and the wiring are DONE; what is
   missing is infrastructure: a deployed trace backend and instrumented
   workloads. The pinned Sock Shop images speak **Zipkin**, not OTLP, and the
   `shipping` service ships with `spring.zipkin.enabled=false`.
   Concretely still to do, in an authorized environment:
   - `kubectl apply -k deploy/observability` (Jaeger, digest-pinned)
   - `bash deploy/observability/instrument-sockshop.sh --apply` (sets the
     `ZIPKIN` env upstream uses on catalogue/payment/user)
   - `RCA_TRACE_ENDPOINT=http://jaeger-query.jaeger.svc.cluster.local` for
     the RCA lane
   - verify: `python -m aiops.rca --from-db` must print
     `RCA graph source: trace`
2. **M3.4 Live Cooldown Persistence** — the code is fail-closed and tested;
   a live run needs Lease RBAC (`get`/`patch` on `coordination.k8s.io/leases`)
   in the `sock-shop` namespace. No Lease was created, read or mutated in
   the protected cluster.
3. **M3.6 E2E Deployment** — blocked by resources: the Docker VM has
   11.67 GiB and the measured requirement is ≈12–13.5 GiB. See
   "Deployment Environment Feasibility" above for the arithmetic, the cheaper
   profile, and the three environment options.
4. **No isolated environment exists yet** — the inspection found no remote
   access of any kind: `~/.ssh` is empty, there is no `known_hosts`, no ssh
   config, no cloud CLI (aws/gcloud/az/doctl/terraform/vagrant/multipass), no
   VPN client, and the only Kubernetes context is the protected
   `kind-aiops`. **A disposable target must be provisioned and named by the
   owner before any of the runbook can run.** Everything up to that point is
   prepared and validated offline.

---

## Isolated Deployment Preparation (M2 / M3.1 / M3.4 / M3.6)

**Status:** PREPARED AND VALIDATED OFFLINE — NOT EXECUTED (no cluster created)

### What was added
| Artefact | Purpose |
|---|---|
| `cluster/preflight.sh` | offline preflight: tooling, pinned revision, image digests + architectures, kustomize build, YAML validity, helm lint/render, RBAC posture, static tests, frozen contracts. Creates and mutates nothing. |
| `docs/ISOLATED_DEPLOYMENT_RUNBOOK.md` | the exact commands for M2, M3.1, M3.4 and M3.6, plus an evidence table to fill in during the run |
| `deploy/observability/kustomization.yaml` | makes `kubectl apply -k deploy/observability` work (the overlay was manifest-only) |
| `deploy/platform/scaler-apply-rbac.yaml` | opt-in Role + RoleBinding: `apps/deployments/scale` (get/patch/update) and `coordination.k8s.io/leases` (get/list/watch/create/patch/update) in `sock-shop`. NOT in any kustomization; `bootstrap.sh` never applies it. |
| `aiops/scaling/__main__.py --use-lease` | the CLI could not switch on Lease persistence at all, so M3.4 was unreachable from a Job. Off by default; `--apply` still required for a scale. |
| `deploy/platform/base/aiops-config.yaml` | `RCA_TRACE_ENDPOINT` (empty by default), `RCA_TRACE_SERVICES`, `RCA_TRACE_LOOKBACK/LIMIT/TIMEOUT_S/BACKEND`, `SCALER_LEASE_NAMESPACE` |
| `experiment/load/config.py` | the k6 load image is now digest-pinned (it was the only floating image in the repo): `grafana/k6@sha256:8cd78f9d…` = k6 0.49.0, amd64+arm64 |
| `aiops/test_isolated_deployment.py` | 11 static tests over all of the above |

### Gaps this preparation closed
1. **The scaler CLI could not use a Lease** — `use_lease` existed in the
   controller but no CLI flag reached it, so the M3.4 lifecycle was
   unreachable in-cluster.
2. **The RBAC could not support a live apply** — the scaler Role granted only
   `apps/deployments get`, but the live client PATCHes the **scale
   subresource**, which the parent resource does not grant, and there was no
   Lease permission at all.
3. **The observability overlay was not kustomizable** — the runbook command
   `kubectl apply -k deploy/observability` could not run.
4. **The RCA lane had no way to learn the trace endpoint** — the ConfigMap
   carried no `RCA_TRACE_ENDPOINT`, so the CronJob always fell back to the
   static graph.
5. **The load harness image floated** — `grafana/k6:0.49.0` was the only
   unpinned image in the deployment path.

### Offline validation result
`bash cluster/preflight.sh --network` → **PREFLIGHT OK** (tooling, pinned
revision retrievable HTTP 200/890 lines, upstream `manifests-jaeger/jaeger.yaml`
retrievable, 15 digest-pinned Sock Shop images and no floating tags, Jaeger
digest resolving for amd64/arm64/ppc64le/s390x, 4 kustomize overlays building
12/3/1/5 resources, every `deploy/*.yaml` parsing, helm lint + 104-resource
render of kube-prometheus-stack 92.21.2 with every image digest-pinned, RBAC
posture read-only-by-default + namespaced apply Role, 15 static tests in the
preflight and 35 deployment-static tests overall).

---

## Protected-Cluster and Schema Safety Confirmation

✅ `experiment/schema.sql` — NOT MODIFIED (verified by test and by `git status`)
✅ Protected `kind-aiops` cluster — READ-ONLY inspection only (`kubectl get`,
`kubectl port-forward` for the TimescaleDB read path). No apply, no patch, no
delete, no Lease created or mutated, no scale, no remediation, no Chaos Mesh
experiment, no write to its TimescaleDB.
✅ No `git reset`, `rebase`, `history rewriting`, commit or push — NOT PERFORMED
✅ No Docker container stopped, no image/volume pruned
✅ All pre-existing modified and untracked files preserved

---

## Overall Release Verdict

**OFFLINE ACCEPTABLE — LIVE INTEGRATION STILL BLOCKED**

### What is proven
- ✅ M3.3 freshness: enforced against the wall clock at the decision
  boundary; verified live (a stale frame is rejected with
  `freshness_rejected: input age … exceeds threshold 120s`), and 5
  regression tests lock the contract
- ✅ M3.4: malformed, untrusted, unknown-status, unreadable or unwritable
  Lease state all block `--apply` **with no scaling API call**; the action
  lifecycle is persisted and a second controller refuses to scale
- ✅ M3.1: the span source and the ranking wiring are implemented and
  tested against realistic backend payloads; the edge direction now matches
  the static fallback graph

### What is NOT proven
- ❌ No live span has reached RCA (no backend, no instrumented workloads)
- ❌ No live Lease was written (RBAC + an authorized cluster are missing)
- ❌ No E2E deployment (memory)

### Required Actions Before Production Release
1. **BLOCKING (environment)**: provision and NAME a disposable ≥16 GiB target
   (a remote VM or a separate authorized Kind environment). No remote access
   of any kind exists today: `~/.ssh` is empty, there is no `known_hosts`, no
   ssh config, no cloud CLI, no VPN client, and the only Kubernetes context
   is the protected `kind-aiops`.
2. **BLOCKING (M3.1)**: run `docs/ISOLATED_DEPLOYMENT_RUNBOOK.md` §2 in that
   environment; capture `RCA graph source: trace` and
   `meta->>'graph_source' = trace` as evidence.
3. **BLOCKING (M3.4)**: run §3 with the opt-in RBAC applied; capture the
   `pending_action` marker, the restart that refuses to scale, the malformed
   Lease that refuses to scale, and the successful `completed_action`
   recovery.
4. **BLOCKING (M3.6)**: run §4 and capture the per-stage rows, the six
   dashboard resources and the timestamped evidence bundle.
5. **LOW**: add `ttlSecondsAfterFinished` to the CronJobs — 20 finished and
   failed pods currently linger in the `aiops` namespace, inflating the
   scheduling footprint for no benefit.

### Acceptance Conditions Met
- ✅ 295 pytest tests pass (including 76 lease-state/recovery, 48 RCA, 25
  ingestion-watcher, 29 explainability and 35 deployment-static checks)
- ✅ Every module selftest passes (`make selftest`)
- ✅ `git diff --check` passes (no trailing whitespace)
- ✅ No protected artefacts modified
- ✅ Fail-closed semantics implemented for lease coordination AND lease reads
- ✅ Lease read failure, malformed state and unknown status all block apply
- ✅ Dry-run remains the default, `--apply` explicitly required
- ✅ M3.3 freshness validation enforced at the decision boundary
- ✅ M3.4 recovery state enforcement: apply blocked for pending_action,
  needs_recovery, and any untrusted state
- ✅ Isolated deployment preparation: `cluster/preflight.sh` passes end to
  end, every kustomize overlay builds, the Helm chart lints and renders
  fully digest-pinned, and the apply/lease RBAC is opt-in and namespaced

---

## References

- `docs/CONTRACTS.md` — Contracts A-G (frozen)
- `docs/DEPLOYMENT.md:414-465` — M3 downstream contract decisions
- `experiment/DECISIONS.md` — Ratified §9 decisions (SLO_P95_MS=300, HORIZON_S=120)
- `aiops/core/store.py` — TimescaleDB client
- `aiops/rca/dependency_graph.py` — Static service graph with provenance
- `aiops/rca/traces.py` — OTLP span adapter (M3.1)
- `aiops/scaling/lease.py` — Lease persistence module (M3.4)
- `aiops/forecasting/pipeline.py` — Forecast QA gate and freshness validation (M3.3)
- `aiops/forecasting/from_db.py` — Frame freshness validation
- `aiops/scaling/controller.py` — Scaler controller (process-local cooldown)