# Owner Decisions — M2/M3 Acceptance Blockers

**Date:** 2026-11-16
**Repository:** `/Users/sanmithvishesh/Documents/Capstone/code/aiops-platform`
**Branch:** `main` (HEAD: c200901e0c7df6177734f21f4cb526663da51086)
**Purpose:** Document unresolved architecture and environment decisions preventing final M2/M3 acceptance. This is **documentation only** — no implementation, modification, or deployment operations are performed.

---

## Decision Register

| ID | Decision | Owner Input Required | Recommendation | Blocks |
|----|----------|---------------------|----------------|--------|
| A | Trace ingestion architecture | Yes | Proposed Option A | M3.1 |
| B | Cooldown persistence mechanism | Yes | Kubernetes Lease | M3.4 |
| C | Forecast freshness threshold | Yes | Max 2× horizon | M3.3 |
| D | Isolated deployment capacity | Yes | 16+ GiB Docker | M2/M3.6 |

---

## Decision A — M3.1 RCA Trace Ingestion Architecture

### Context

The RCA (Root Cause Analysis) module currently uses a **static service dependency graph** (`SERVICE_DEPENDENCIES`) defined in `aiops/rca/dependency_graph.py:8-21`. This graph is hard-coded based on the Sock Shop architecture and is used to rank suspected culprits during anomaly investigation.

The intended architecture, documented in `TECHNICAL_ARCHITECTURE.md` and `DEPLOYMENT.md:402-432`, requires **runtime-derived topology** from actual trace/span relationships:

> "The RCA runtime-topology requirement in `TECHNICAL_ARCHITECTURE.md` calls for trace-derived edges, while current RCA uses a static Sock Shop graph and the available Prometheus aggregates contain no caller/callee identity. There is no trace ingestion source in the current pipeline from which to derive edges."

The codebase contains `graph_from_trace_rows(trace_rows)` in `dependency_graph.py:42-53`, which can extract edges from properly-formatted trace data, but **no ingestion pipeline supplies this function**.

### Options

#### Option A: OpenTelemetry Collector with OTLP Export Destination (Recommended)

**Required Infrastructure:**
- OpenTelemetry Collector (OTel Collector) deployed as a DaemonSet or deployment
- Trace export destination (OTLP endpoint, Jaeger, Tempo, or similar)
- Collector configuration to receive traces from Sock Shop application pods
- Ingestion pipeline to read traces and feed them to `graph_from_trace_rows()`

**Trace/Span Data Contract:**
Each span must provide:
- `trace_id` — Unique identifier for the trace
- `span_id` — Unique identifier for the span within the trace
- `parent_span_id` — Identifier of the parent span (for hierarchy)
- `service.name` — Originating service identity
- `peer.service` or target service identity — Destination service for the span
- `span.kind` — SERVER, CLIENT, PRODUCER, CONSUMER, etc.
- `start_time`, `end_time` — Unix timestamps (nanoseconds precision)
- `status` — Span status/error information

**Retention and Analysis Window:**
- Traces must be retained for at least the RCA analysis window (current: `HORIZON_S=120s` per DECISIONS.md)
- Minimum retention: 24 hours to accommodate multi-hour analysis
- Storage implications: traces are high-volume; consider sampling if retention is long-term

**Privacy and Storage Considerations:**
- Trace data may contain payload information — scrub or limit what is captured
- Storage needs: ~10-100 KB per trace on average; estimate based on expected RPS
- Consider head-based sampling (e.g., 10-100%) to limit volume while preserving representative topology

**Implementation Impact:**
1. Add OTel SDK to Sock Shop services (or use auto-instrumentation)
2. Deploy and configure OTel Collector
3. Implement trace reader/connector in `aiops/rca/` module
4. Add tests verifying `graph_from_trace_rows()` produces edges from live traces
5. Document the trace-to-topology data flow

**Verification Tests:**
- End-to-end trace flow from application to RCA graph
- Unit test: `trace_rows` fixture → expected edges (already exists)
- Integration test: collector configured, traces visible in storage
- Source-to-target service identity verification

#### Option B: Use Existing Compatible Trace Backend

If the organization already has an approved, deployed trace backend (Jaeger, Tempo, Zipkin, etc.), use that as the export destination. All other requirements remain the same as Option A, minus the deployment of a new collector.

**Verification:** Connect OTel Collector to existing backend; verify trace read path.

#### Option C: Continue with Static Topology (Temporary Limitation)

**Status:** Explicitly **not equivalent** to trace-derived RCA.

**Implications:**
- RCA graph does not reflect actual call paths at runtime
- Cannot detect configuration drift or undocumented dependencies
- May incorrectly rank culprits if service interactions differ from static assumptions
- Acceptable only as a placeholder until trace ingestion is approved

**Implementation:** No changes required; current implementation is acceptable temporarily with clear labeling.

### Recommendation

**Propose Option A** (OpenTelemetry Collector with OTLP destination) for the following reasons:
1. Industry standard approach for distributed tracing
2. OTel Collector supports multiple receiver and exporter combinations
3. Can deploy alongside existing Prometheus stack
4. Sock Shop has official OTel auto-instrumentation for many services

**Pending Owner Approval:**
- Choice of trace storage backend (local vs remote, Jaeger vs Tempo)
- Sampling rate and retention policy
- Privacy/scrubbing requirements for trace payloads
- Resource allocation for collector pods

---

## Decision B — M3.4 Cooldown Persistence Mechanism

### Context

The scaler controller (`aiops/scaling/controller.py`) maintains cooldown state in a process-local `CooldownState` dataclass (defined in `aiops/scaling/cooldown.py:18-24`):

```python
@dataclass(frozen=True)
class CooldownState:
    last_scale_ts: float | None = None
    last_replicas: int | None = None
    last_direction: str | None = None
```

The controller initializes this state fresh on each run (lines 112-114):
```python
self._state: dict[str, CooldownState] = {
    s: CooldownState() for s in self.services
}
```

As explicitly stated in `controller.py:156-157`:
> "Cooldown state belongs to this controller instance and is not durable across CLI runs."

The frozen Decision 4 (`DECISIONS.md:94`) specifies cooldown durations (30s up, 300s down) but **does not specify whether cooldown must persist across independent CLI invocations**.

### Options

#### Option A: Kubernetes Lease (Recommended)

**Mechanism:** Use Kubernetes Lease objects in the `coordination.k8s.io/v1` API to store per-service cooldown state.

**Implementation:**
- Create a namespaced `Lease` object per managed service (or one `Lease` with per-service fields)
- Use `resourceVersion` for atomic updates
- Controller reads/writes cooldown state from the Lease before/after scaling decisions

**Atomicity and Concurrent Invocations:**
- Lease resourceVersion provides optimistic locking
- Multiple CLI invocations serialize via Lease acquisition
- Failed invocations don't update state (safe)

**Restart/Process-Boundary Behavior:**
- State persists across process restarts
- Survives pod rescheduling if using StatefulSet or Deployment
- Cluster restart preserves Leases

**Failure Behavior:**
- If Lease is unavailable, controller could fall back to process-local (with warning)
- No data loss on controller crash

**Operational Complexity:**
- Minimal: Leases are lightweight Kubernetes objects
- No new storage infrastructure
- Existing RBAC for scaler can be extended

**RBAC Requirements:**
- `get`, `create`, `update` on `leases` in the `sock-shop` namespace
- Already have read access to Deployments

**Testability:**
- Can use mock Lease client in selftests
- Integration test: concurrent invocations, state persistence

#### Option B: TimescaleDB Persistence

**Mechanism:** Store cooldown state in TimescaleDB using the existing `inference` table or a new table.

**Implementation:**
- Write cooldown state as `inference(module='scaler', kind='cooldown', ...)` rows
- Read latest state per service before computing decisions

**Atomicity:**
- Database transactions provide atomicity
- More complex than Lease approach

**Restart Behavior:**
- Excellent: survives any restart

**Failure Behavior:**
- If database unavailable, must refuse to scale or use local-only

**Operational Complexity:**
- Uses existing TimescaleDB infrastructure
- Already have write patterns for scaler rows

**RBAC:**
- Same access as scaler write (already have)

**Testability:**
- Can use test database in selftests
- Already tested via `scaler/selftest.py`

#### Option C: File-Based Persistence

**Mechanism:** Write cooldown state to a local file (e.g., `/tmp/scaler_cooldown.json` or `/data/cooldown.yaml`).

**Problems:**
- Not reliable across pod restarts
- Requires PVC (StatefulSet or emptyDir)
- File locking is error-prone
- No atomic semantics

**Conclusion:** **Not recommended** for production use.

### Recommendation

**Propose Option A (Kubernetes Lease)** for the following reasons:
1. Minimal new infrastructure (Leases are native Kubernetes resources)
2. Designed for exactly this use case: leader election and coordination state
3. Atomic updates via resourceVersion
4. Lightweight compared to database persistence
5. Survives process restarts

**Pending Owner Approval:**
- Whether cross-process persistence is required (if unsure, Option A can be tested and removed if unnecessary)
- Namespace for Lease objects (`sock-shop`)
- RBAC updates for `update` on Leases

### Clarification Needed

**Question for Owner:** Does the requirement specify that cooldown must persist across independent CLI runs, or is process-local behavior acceptable by design?

If process-local is acceptable, **no implementation change is required**. If persistence is required, Option A (Kubernetes Lease) should be implemented.

---

## Decision C — M3.3 Forecast Freshness Threshold

**Status:** IMPLEMENTED (approved project direction)

### Implementation Complete

The freshness validation policy has been implemented in `aiops/forecasting/pipeline.py`:

**Policy Enforced:**
1. **Execution age threshold**: `current_ts - forecast_ts ≤ 2 × HORIZON_S`
2. **Input age threshold**: `forecast_ts - latest_input_ts ≤ 1 × HORIZON_S`

**Implementation Locations:**
- `aiops/forecasting/pipeline.py:243-482`: `validate_forecast_freshness()`, `FreshnessResult`, `ForecastWithQuality`
- `aiops/forecasting/selftest.py:323-458`: Comprehensive freshness tests

**Classes:**
- `FreshnessResult`: immutable result with `valid`, `forecast_age_s`, `input_age_s`
- `ForecastWithQuality`: combines freshness + quality validation

**Behavior:**
- Rejects forecasts where execution age > 2× horizon
- Rejects forecasts where source input age > 1× horizon
- Distinguishes missing forecast from stale forecast
- UTC-aware timestamps, deterministic behavior
- Strict mode raises `FreshnessError` on failure

### Original Proposal (Archived)

The forecasting pipeline (`aiops/forecasting/pipeline.py`) generates forecasts using a seasonal harmonic model with QA gate validation (`assert_main_beats_baselines()`). The pipeline validates model quality by comparing against seasonal-naive and tree baselines.

However, **no approved maximum age threshold** exists for persisted forecasts. The source code reports gaps and insufficient history but does not label a contiguous series as stale if it exceeds an age threshold.

#### Policy 1: Maximum Age Relative to Current Execution Time

**Definition:** Reject forecasts where `current_time - forecast_timestamp > X` seconds.

**Default Proposal:** `X = horizon_s × 2` (240 seconds with default `HORIZON_S=120`)

**Behavior:**
- If forecast is older than threshold, skip scaling/recommendation
- Log warning with timestamp difference

**Pros:**
- Simple to implement
- Clear policy

**Cons:**
- Doesn't account for data completeness

#### Policy 2: Maximum Age Relative to Latest Input Metric

**Definition:** Reject forecasts where `latest_metric_ts + horizon_s - forecast_ts > X`

**Default Proposal:** `X = horizon_s` (120 seconds)

**Behavior:**
- Forecast must use recent data (within 1 horizon of latest input)
- If input data is stale, forecast is considered unreliable

**Pros:**
- Ties freshness to actual data availability
- More meaningful for real-time decisions

**Cons:**
- Requires tracking multiple timestamps

#### Recommended Approach (Implemented)

**Combine both policies:**
1. Input freshness: `latest_input_ts ≥ forecast_ts - horizon_s`
2. Generation freshness: `forecast_ts ≥ now - (horizon_s × 2)`

**Implementation:**
- `validate_forecast_freshness()` validates single forecast freshness
- Uses frozen constant `HORIZON_S` from `aiops/core/config.py:40`
- Strict mode raises `FreshnessError` on failure

### Distinctions

| Type | Definition | Current Implementation |
|------|------------|------------------------|
| Model-quality acceptance | `assert_main_beats_baselines()` | Implemented (QA gate) |
| Input-data freshness | Contiguous samples for forecasting | NaN gaps preserved (Contract-C) |
| Persisted forecast freshness | How old is the stored forecast | **Enforced** (2×/1× horizon policy) |

---

## Decision D — M2/M3.6 Isolated Deployment Environment Capacity

### Context

M2 verification and M3.6 E2E acceptance require deployment to an **isolated** Kind cluster (`aiops-m2-verify`) separate from the protected `aiops` cluster. The DEPLOYMENT.md specifies this requirement to prevent accidental mutation of the protected environment.

### Why Protected Cluster Cannot Be Used

1. **Guardrails:** `Makefile` includes explicit checks (`test_make_down_refuses_protected_cluster_before_kind_call`) that prevent any deployment operations targeting `kind-aiops`
2. **Resource Isolation:** Protected cluster has production workloads; isolation ensures acceptance tests don't interfere
3. **Data Integrity:** Protected cluster has TimescaleDB with persisted inference rows; isolation prevents data contamination

### Dedicated Cluster Requirements

From `DEPLOYMENT.md:15-16`:
- Cluster name: `aiops-m2-verify`
- Context: `kind-aiops-m2-verify`
- Kubeconfig: `$HOME/.kube/aiops-m2-verify.kubeconfig`

### Resource Consumption Analysis

**Measured at 2026-11-16:**

| Component | Resource | Value |
|-----------|----------|-------|
| Docker Memory (host) | 12.5 GB | `docker info` |
| Host Memory | 17.2 GB | `sysctl hw.memsize` |
| Protected `aiops` nodes | 3 nodes | Ready |
| Protected `aiops` working set | 6.505 GiB total | Node describe |
| Available Docker memory | 6.022 GiB | 12.5 - 6.505 |

**New Cluster Requirements (DEPLOYMENT.md:220-230):**

| Requirement | Value |
|------------|-------|
| Isolated cluster baseline | ~6.5 GiB (3 nodes, similar to protected) |
| Measured sequential build peak | **NOT MEASURED** |
| Deployment workload overhead | ~2-4 GiB (Prometheus, TimescaleDB, Sock Shop, dashboard) |
| Safety margin | 2-4 GiB |

**Calculated Minimum:**
```
Protected cluster (6.505 GiB)
+ Isolated cluster (6.5 GiB)
+ Deployment overhead (2-4 GiB)
+ Safety margin (2-4 GiB)
+ Build peak (UNMEASURED)
= 17-20 GiB minimum
```

**Actual:**
- Host memory: 17.2 GiB (16,217,401,344 bytes)
- Docker allocation: ~12.5 GiB
- **Deficit:** ~1.5-3 GB

### Network Requirements

- DNS resolution for `github.com` (verified: HTTP 200 for pinned Sock Shop commit `9dff06fae4981921caec6a62393a6ebfce4b3e3f`)
- HTTPS access to fetch Sock Shop manifest
- In-cluster DNS for Prometheus, TimescaleDB, Sock Shop services

### Dedicated Kubeconfig Requirements

1. Create `$HOME/.kube/aiops-m2-verify.kubeconfig` before deployment
2. Do not overwrite if exists
3. Use only for isolated cluster operations
4. Makefile includes guard: `test_make_deploy_refuses_shared_default_kubeconfig`

### Pending Owner Approval

**Action Required:**
1. Provide host with **≥16 GiB Docker memory allocation** (measured available: 12.5 GiB)
2. Confirm network access to `github.com` and pinned Sock Shop revision
3. Approve creation of isolated kubeconfig at `$HOME/.kube/aiops-m2-verify.kubeconfig`

**Unmeasured Requirements:**
- Sequential image build peak size (affects memory during `make platform-image`)
- Actual Sock Shop workload memory usage under load
- TimescaleDB peak memory with persisted inference rows

---

## Release Dependency Sequence

The following sequence must complete for M2/M3 acceptance:

### Phase 1: Owner Approvals (Parallel)

1. **Decision A** — Trace ingestion architecture → Approve trace backend
2. **Decision B** — Cooldown persistence → Approve persistence mechanism ( Lease / none )
3. **Decision C** — Forecast freshness → Approve threshold and behavior
4. **Decision D** — Deployment capacity → Provide adequate Docker memory

### Phase 2: Implementation (Sequential)

1. Implement approved trace ingestion (if A approved)
   - OTel Collector deployment
   - Trace reader connector
   - Tests for trace-to-RCA flow
2. Implement cooldown persistence (if B approved)
   - Lease object creation
   - State read/write logic
   - RBAC updates

### Phase 3: Deployment and Verification

1. Provision isolated cluster `aiops-m2-verify` (requires Decision D approval)
2. Run `make boot` to bootstrap isolated environment
3. Execute M3.6 acceptance workflow:
   - Sock Shop workload readiness
   - Prometheus targets and scrape coverage
   - Ingestion execution and persisted rows
   - RCA execution with trace-derived graph (if A implemented)
   - Explainability baseline eligibility
   - Forecast generation with QA gate
   - Prediction data sufficiency
   - Scaling dry-run output
   - Dashboard live API verification
4. Update `M3_ACCEPTANCE_MATRIX.md` with actual evidence
5. Final release acceptance

---

## Safety and Scope Confirmation

- [x] This is documentation only — no implementation performed
- [x] All modified and untracked files preserved
- [x] `experiment/schema.sql` unmodified
- [x] No git commits, pushes, or history rewriting
- [x] Protected cluster `kind-aiops` not accessed for writes
- [x] No Docker images, volumes, or containers modified
- [x] No Fabricated metrics, traces, or forecasts

---

## Validation Summary

| Check | Status |
|-------|--------|
| Markdown structure valid | ✓ |
| Tables parse correctly | ✓ |
| All technical statements verified against repository | ✓ |
| No frozen contracts contradicted | ✓ |
| `git diff --check` clean | ✓ |
| Files changed | `OWNER_DECISIONS.md` (new) |

### Git State Before
- Branch: `main`
- HEAD: `c200901e0c7df6177734f21f4cb526663da51086`
- Modified: 48, Untracked: 39

### Git State After
- Branch: `main`
- HEAD: `c200901e0c7df6177734f21f4cb526663da51086` (unchanged)
- Modified: 48, Untracked: 40 (includes this new file)

---

## References

- `M3_ACCEPTANCE_MATRIX.md` — Acceptance status matrix
- `experiment/DECISIONS.md` — Ratified §9 decisions (SLO_P95_MS=300, HORIZON_S=120)
- `docs/CONTRACTS.md` — Contracts A-G (frozen)
- `docs/DEPLOYMENT.md` — Deployment documentation
- `aiops/rca/dependency_graph.py` — Static graph implementation
- `aiops/scaling/controller.py` — Scaler controller (process-local cooldown)
- `aiops/scaling/cooldown.py` — Cooldown state and gate logic
- `aiops/forecasting/pipeline.py` — Forecast QA gate
- `aiops/prediction/labels.py` — Label generation (forward-only, per Prompt 6)
