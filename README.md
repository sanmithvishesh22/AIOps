# AIOps Platform

[![CI](https://github.com/sanmithvishesh22/AIOps/actions/workflows/selftest.yml/badge.svg)](https://github.com/sanmithvishesh22/AIOps/actions/workflows/selftest.yml)
[![Python](https://img.shields.io/badge/Python-3.11%20(canonical)%20%7C%203.12-supported-blue)](requirements.txt)
[![Kubernetes](https://img.shields.io/badge/Kubernetes-kind%20(local%20testbed)-326CE5)](cluster/bootstrap.sh)

An AIOps platform for microservice observability — anomaly detection, root-cause
ranking, failure prediction, capacity forecasting and forecast-assisted
Kubernetes scaling — built as the instrument for one controlled experiment:

> *Does forecast-assisted hybrid Kubernetes scaling reduce SLO-breach duration
> compared with a tuned reactive HPA, and where does it fail?*

This repository is the final-project form of the platform: application code,
deployment manifests, the experiment harness, and this single README. The two
kept reference documents are `experiment/DECISIONS.md` (the frozen experiment
constants) and `deploy/platform/HPA_TUNING.md` (the predeclared tuned-HPA
procedure); `experiment/schema.sql` is the frozen experiment schema.

- **Status:** research prototype on a local kind testbed — not a production
  system, and not claimed as one anywhere below.
- **Stack:** Python 3.11 · Prometheus + TimescaleDB · Kubernetes (kind),
  Chaos Mesh 2.8.7, k6 · React/Vite + Express dashboard.
- **Validation:** offline selftests, pytest, dashboard suites and manifest
  rendering in CI; a historical live paired run found **no statistically
  significant** primary-outcome benefit over the tuned HPA (see
  “Verified results”) — reported as-is.

## Problem statement

Reactive autoscaling (HPA) only reacts after CPU/latency thresholds are already
breached. This project asks whether a forecast of upcoming load, converted to a
replica target ahead of time, measurably shortens SLO-breach duration — and it
treats the negative cases (faults scaling cannot fix) as first-class results,
not failures to hide.

## Key capabilities

- **Seven-module pipeline** over Prometheus telemetry, persisted to TimescaleDB:
  ingestion → detection → RCA → explainability → prediction → forecasting →
  human-approved remediation, plus the forecast-driven scaler.
- **Forecast-assisted scaling** with server-side replica caps (2–10), asymmetric
  cooldowns and opt-in Kubernetes-Lease persistence; a tuned HPA is the explicit
  baseline with identical bounds.
- **Controlled experiment harness**: paired trials (same regime × fault × seed,
  both policies), Chaos Mesh fault injection scoped-hard to the workload
  namespace, k6 load regimes, and paired-bootstrap statistical analysis with
  separate negative-control reporting.
- **Honest offline validation**: every module ships a `--selftest`; the pytest
  suite, dashboard suites, manifest rendering and deployment preflight run
  without a cluster.

## System architecture

```mermaid
flowchart LR
    subgraph Testbed["Local testbed (kind)"]
        Sock["Sock Shop<br/>microservices"]
        Chaos["Chaos Mesh<br/>fault injection"]
        K6["k6 load<br/>regimes"]
    end
    Prom["Prometheus<br/>(raw metrics)"]
    Ingest["Ingestion<br/>aiops.ingestion + ingest_watcher"]
    TSDB[("TimescaleDB<br/>inference results")]
    Detect["Anomaly detection<br/>Isolation Forest + LSTM AE"]
    RCA["Root-cause ranking<br/>static graph · opt-in traces"]
    Explain["Explainability<br/>feature-deviation attribution"]
    Predict["Failure prediction<br/>SLO-breach probability @ H"]
    Forecast["Capacity forecasting<br/>harmonic model"]
    Scaler["Forecast-assisted scaler<br/>caps · cooldowns · lease"]
    Remed["Remediation<br/>human-approved"]
    K8s["Kubernetes API<br/>scale Deployments"]
    HPA["Tuned HPA<br/>(baseline)"]
    API["Dashboard API<br/>Express + Python bridge"]
    UI["React dashboard"]

    Sock --> Prom
    Chaos -. injects faults .-> Sock
    K6 -. load .-> Sock
    Prom --> Ingest --> TSDB
    Prom --> Detect & RCA & Predict & Forecast
    Detect --> TSDB
    RCA --> TSDB
    Predict --> TSDB
    Forecast --> TSDB
    TSDB --> Explain
    Forecast --> Scaler --> K8s
    HPA --> K8s
    TSDB --> Remed --> K8s
    TSDB --> API --> UI
    K8s -. scales .-> Sock
```

Reuse is deliberate: Sock Shop, kube-prometheus-stack, Chaos Mesh, native HPA
and k6 are off-the-shelf; custom code is the ingest bridge, the ML modules, the
forecast-assisted scaler, the remediation approver, explainability and the
dashboard.

### Guardrails

The platform must not make claims the literature review refuted:

- **Not** “first integrated AIOps platform” or “7-module integration is novel”
- **Not** “forecast accuracy proves reliability improvement”
- **Not** “root-cause ranking proves causality”
- **Not** “Sock Shop generalizes to production”

Negative-control faults (network, code, dependency, memory-leak — where scaling
*cannot* help) are mandatory and reported separately, never buried.

## Data flow

```mermaid
flowchart LR
    T["Telemetry<br/>Prometheus scrapes"] --> I["Ingestion<br/>feature windows"]
    I --> P[("Persistence<br/>TimescaleDB")]
    P --> A["Analysis<br/>detect · RCA · predict · forecast · explain"]
    A --> D["Decision<br/>scaler policy / remediation proposal"]
    D --> S["Scaling<br/>Kubernetes scale API"]
    S --> E["Evaluation<br/>SLO scorecard · paired analysis"]
    E -. results .-> P
```

Prometheus is the live metrics source of truth. ML modules read recent windows
from Prometheus over its HTTP API and write only their inference results back
to TimescaleDB, so results are queryable and joinable for the dashboard and the
experiment analysis. Raw metrics stay in Prometheus.

## Modules

| Module | Package | What it does |
|---|---|---|
| 1. Ingestion | `aiops/ingestion`, `aiops/ingest_watcher` | Pulls per-service windows (p95 latency, error rate, CPU, memory, replicas, RPS) from Prometheus, shapes feature frames and persists them. |
| 2. Anomaly detection | `aiops/detection` | Isolation Forest (per-service baseline) plus an LSTM autoencoder (temporal); writes flags and scores. |
| 3. Root-cause ranking | `aiops/rca` | Ranks services by severity and service-graph propagation. A ranking, not causal proof. Trace-derived edges are preferred when an approved Jaeger/OTLP source is configured; the static graph is the labelled fallback. |
| 4. Explainability | `aiops/explainability` | Normalizes per-feature deviations from a service baseline so a flag carries documented attribution weights. Heuristics, not SHAP or causal inference. |
| 5. Failure prediction | `aiops/prediction` | Predicts a near-term SLO breach (probability plus a severity proxy) at horizon *H* from the feature windows. |
| 6. Capacity forecasting | `aiops/forecasting` | Seasonal/harmonic forecast of per-service load/latency, backtested against seasonal-naive and tree baselines; an optional Prophet backend exists but is not in the default runtime set. Feeds the scaler. |
| 7. Remediation | `aiops/remediation` | Proposes an action with an evidence bundle, waits for an explicit human decision, applies via the Kubernetes API only after approval, verifies, and records the decision. See “Remediation workflow”. |
| — Scaler (the contribution) | `aiops/scaling` | Maps a forecast to a replica target with a pure policy function, cooldowns, server-side caps and opt-in Lease persistence. This is the component the experiment judges. |

Thin compatibility packages (`aiops/forecast`, `aiops/predict`, `aiops/scaler`,
`aiops/remediate`, `aiops/explain`) keep older documented command names working.

## Experiment design

The experiment is a matched-pair comparison. For each traffic regime × fault
class × seed, the same trial runs once under the tuned HPA (`hpa_tuned`) and
once under the forecast-assisted scaler (`forecast_hybrid`), with randomized
policy order per pair. Primary outcomes are SLO-breach duration and breaching
requests; pod-minutes, scaling actions and oscillations guard cost and churn;
detection time, RCA top-1 and remediation success are secondary.

- **Regimes** (k6 Jobs, 20 min, seeded): stationary, diurnal, spike, bursty.
  Diurnal is where a forecaster should earn its keep; bursty is deliberately
  low-predictability, where hybrid scaling may not beat the HPA — reported
  honestly if so.
- **Faults** (Chaos Mesh, hard-scoped to `SOCK_NS`): two capacity-responsive
  (CPU stress, pod-kill under load) and four negative controls (network
  latency/loss, code/error, dependency failure, memory leak) where a null
  result is the *correct* result. Every run is tagged `is_negative_control`
  and analysed separately; negative-control pairs are never mixed into the
  confirmatory comparison.
- **Baseline fairness**: the HPA is genuinely tuned by a predeclared procedure
  (see `deploy/platform/HPA_TUNING.md`), with min/max bounds identical to the
  scaler, so the only intended difference is proactive versus reactive.
- **Analysis**: seeded percentile-bootstrap confidence intervals on paired
  differences, effect sizes, chronological holdout (no shuffling),
  infected-period exclusion, and validity/metric gates that fail loudly. One
  historical pair was flagged after a host-suspend gap and kept in an
  append-only database; a sensitivity analysis excluding it did not change the
  conclusions (see “Verified results”).

## Frozen experiment constants

The authoritative record is `experiment/DECISIONS.md` (owner-ratified
2026-09-25, advisor-signed 2026-09-26, calibration anchors measured on the kind
testbed 2026-10-26). Summary of the frozen values:

| Symbol | Frozen value | Binds to |
|---|---|---|
| SLO latency | p95 ≤ 300 ms over a 60 s rolling window (nominal p95 measured 6.38 ms median) | `SLO_P95_MS`, `SLO_WINDOW_S` |
| SLO error | ≤ 1% over the same window | `SLO_ERROR_RATE` |
| SLO scope | `front-end` primary; `catalogue`/`carts`/`orders` secondary | — |
| Horizon *H* | 120 s, shared by prediction and forecast (pod-ready median measured 31.0 s) | `HORIZON_S`, `horizon_s` |
| Regimes | stationary / diurnal / spike / bursty, 20 min, seeded | `workload_regime`, `seed` |
| Per-replica capacity | 42.0 RPS/replica (measured) | `SCALER_CAPACITY_RPS` |
| Scaler | target_util 0.70; cooldown up 30 s / down 300 s; bounds 2–10 | `aiops/scaling/config.py` |
| Faults | 2 capacity-responsive + 4 negative controls | `fault_class`, `is_negative_control` |
| Severity | none / minor (p95 ≤ 450 ms) / major (> 450 ms or error breach); prediction target is a major breach within *H* | analysis |

Changing any of these invalidates affected runs; they are not tuning knobs to
adjust after seeing results.

## Contracts A–G

Seven shared interfaces let the modules be built and tested independently.
They were frozen 2026-09-27 (owner-signed); a shape, signature or vocabulary
below changes only by explicit owner agreement. The §9 values in Contract G
were calibration-locked and frozen on the kind testbed 2026-10-26 (see
`experiment/DECISIONS.md`, the authoritative record). Each module's
`--selftest` and the pytest suite validate these shapes offline.

| Contract | Shape / signature / vocabulary | Status |
|---|---|---|
| **A — `inference` rows** | `inference(ts, module, service, kind, value, meta)`; `store.normalize(rows)` fails loudly on a missing `ts/module/service/kind`; `store.recent(module, kind, service=None, since=0.0)` returns newest first. Kinds: `detect` → `anomaly_score`, `anomaly_score_seq`, `anomaly_flag`; `rca` → `culprit_rank` (1 = top; a ranking, not causal proof); `explain` → `attribution` (meta: `target_module`, `incident_id`, `method=feature_deviation`, `attributions` — heuristic weights, not SHAP); `predict` → `breach_prob`, `breach_duration_est`; `forecast` → `forecast_p95`, `forecast_p95_snaive`, `forecast_p95_tree`; `scaler` → `replicas_target`. Remediation/experiment records live in Contract D, not here. | Frozen |
| **B — Prometheus helpers** | `aiops/core/prom.py`: `q_latency_p95`, `q_error_rate`, `q_replicas`, `q_cpu`, `q_mem`, `q_rps` (each `window=None` → last `WINDOW_MIN`), plus `range_query(promql, start, end, step)`. Each returns `[(labels, ts, vals)]` keyed by the `name` label; consumers never hand-roll PromQL. Env: `PROM_URL`. | Frozen interface. Live labels verified 2026-11-16 (`job` request labels, deployment-based replicas, CPU/memory via a deduplicated `kube_pod_owner` join excluding database ReplicaSets); request coverage still depends on the app exporting histogram observations. |
| **C — feature frame** | Columns in order: `[ts, service, p95_ms, error_rate, cpu, mem, replicas, rps]`, sorted by `(ts, service)`, window `WINDOW_MIN`, step `STEP_S`. **NaN policy: gaps are never filled** — missing stays `NaN`, never zero. Fixture: `sample_frame()`. | Frozen |
| **D — experiment schema** | `experiment/schema.sql` (frozen, do not modify): `experiment_run` (`pair_id`, `policy ∈ {hpa_tuned, forecast_hybrid}`, `workload_regime`, `fault_class`, `is_negative_control`, `seed`, stamped SLO/`horizon_s`); `experiment_result` 1:1 (primary: `slo_breach_duration_s`, `breaching_requests`; cost/churn: `pod_minutes`, `scaling_actions`, `oscillations`; secondary: `mttd_s`, `rca_top1_correct`, `remediation_success`); `remediation_action` append-only audit log (`proposed → approved/rejected → applied/failed`, forward-only DB trigger). Negative controls are queried out and reported separately. | Frozen |
| **E — dashboard read-API** | `GET /api/{anomalies,rca,predictions,forecasts,remediations,experiments}`, each a JSON array; the only query parameter is inclusive `?since=<unix seconds>`. Read-only, localhost-only, no auth (deliberate v1 constraint); errors are constant sanitized bodies. | Frozen |
| **F — remediation evidence bundle** | `{service, as_of, anomaly, rca, prediction[, forecast]}` — raw Contract-A rows justifying an action. `anomaly`, `rca` and `prediction` are required; `forecast` only when present. Validated loudly at `propose()` time. v1 executes `scale` and `restart` only. The bundle documents reasoning; approval is accountability, not proof of safety. See “Remediation workflow”. | Frozen |
| **G — configuration** | Single source `aiops/core/config.py`. `PROM_URL` (in-cluster DNS default), `TIMESCALE_DSN` (**fail-closed**: set it explicitly, or set all of `POSTGRES_USER`/`POSTGRES_PASSWORD`/`POSTGRES_DB` — no built-in credential fallback), `SOCK_NS=sock-shop`, `WINDOW_MIN=15`, `STEP_S=15`, `SLO_P95_MS=300`, `SLO_ERROR_RATE=0.01`, `SLO_WINDOW_S=60`, `HORIZON_S=120`. **`WINDOW_MIN` (ingest lookback) is not `SLO_WINDOW_S` (SLO window).** | Frozen interface; §9 values frozen per the table above |

Ingestion semantics (former Contract H): `ts` is Unix seconds; each metric is
an optional finite JSON number or `null`, and missing/invalid/non-finite
values stay missing — never zero. Request metrics include health/`/metrics`
routes whenever the app exports observations for them. The watcher persists
idempotently under the unique key `(ts, module, service, kind)`.

## Stack decisions

| Layer | Choice |
|---|---|
| ML / services | Python 3.11 (canonical; 3.12 verified compatible), scikit-learn, PyTorch LSTM autoencoder, pandas/numpy; batch inference as CronJobs |
| Analytics store | Prometheus (live source of truth), TimescaleDB (inference results and the experiment ledger only) |
| Orchestration | Kubernetes on kind, Chaos Mesh 2.8.7 (namespace-scoped), k6, Helm / Kustomize; kube-prometheus-stack chart 92.21.2 |
| Dashboard | React + Vite UI, Express read-API, Python bridge (parameterized read-only SQL, no DSN in Node) |
| Testbed | Sock Shop from the pinned upstream revision, digest-pinned images (see “Installation and setup”) |
| Dependencies | Exact pins in `requirements.txt` (Python 3.11) and checked-in npm lockfiles; base images pinned by registry digest |

## Key configuration

| Setting | Value | Purpose |
|---|---|---|
| `SOCK_NS` | `sock-shop` | Kubernetes namespace under test; the only namespace faults may target |
| `SLO_P95_MS` | `300` | SLO target for p95 latency (ms) |
| `SLO_ERROR_RATE` | `0.01` | SLO target for error rate |
| `SLO_WINDOW_S` | `60` | SLO evaluation window (s); distinct from `WINDOW_MIN` |
| `HORIZON_S` | `120` | Prediction/forecast horizon *H* (s) |
| `WINDOW_MIN` | `15` | Ingestion lookback per pull (minutes) |
| `STEP_S` | `15` | Sample step (s) |
| `PROM_URL` | service DNS default | Prometheus base URL |
| `TIMESCALE_DSN` | — (fail-closed) | Explicit database DSN; if unset, all of `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` must be set — there is no built-in credential fallback |
| `SCALER_CAPACITY_RPS` | `42.0` | Measured per-replica capacity anchor (RPS/replica) |
| `VITE_API_MODE` | unset = mock | Dashboard UI mode: unset/`mock` = in-browser fixtures, `live` = read-API via the dev proxy; any other value is a loud configuration error |
| `DASHBOARD_PORT` | `8081` | Local read-API port (validated; loopback only) |

Scaler bounds and cooldowns are code constants in `aiops/scaling/config.py`
(target_util 0.70, up 30 s / down 300 s, min 2 / max 10, server-side max 10),
mirroring the frozen constants above. The `aiops-config` ConfigMap contains
only non-secret settings; database-using Pods receive `POSTGRES_*` from the
external `timescaledb` Secret.

## Installation and setup

### Prerequisites

- Docker, Kind, kubectl and Helm installed and available on `PATH`
- Python 3.11+ (`pip install -r requirements.txt`)
- Node.js 22.22.2+ (`npm ci` for the dashboard API and UI)
- Enough local disk/memory for Sock Shop, Prometheus, Chaos Mesh and
  TimescaleDB. Do not start a second three-node Kind cluster unless the host
  can carry both clusters plus image-build peak memory.

Sock Shop is installed from the upstream `microservices-demo/microservices-demo`
repository at revision `9dff06fae4981921caec6a62393a6ebfce4b3e3f`: the bootstrap
downloads `deploy/kubernetes/complete-demo.yaml` by that immutable commit URL
and then pins every Sock Shop image to its verified registry digest. The
upstream repository is archived, so the pin is stable but will not receive
upstream fixes.

### Local (offline) setup

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt   # add requirements-dev.txt for pytest
```

## Secret provisioning

Create `deploy/timescaledb/local-secrets.env` (gitignored, never commit it)
with non-empty values, using a secret manager or local editor:

```
POSTGRES_USER=aiops
POSTGRES_PASSWORD=<your-secure-password>
POSTGRES_DB=aiops
```

Restrict it to the owner: `chmod 600 deploy/timescaledb/local-secrets.env`.
`cluster/bootstrap.sh` creates the Kubernetes Secret (`aiops/timescaledb`) from
this file only when it does not already exist; an existing Secret is reused
after checking its key names, and its values are never printed or overwritten.
Set `TIMESCALE_SECRET_FILE` to use a different path. For an existing PVC, the
Secret must keep matching the credentials the database was initialized with.
Never put credentials or a DSN in the ConfigMap, source, shell history or a
checked-in file.

## Bootstrap and deployment

Run from the repository root:

```bash
make up        # disposable kind cluster + Sock Shop, Prometheus, Chaos Mesh, TimescaleDB
make ps        # what's running
make load      # k6 traffic (REGIME=stationary|diurnal|spike|bursty)
make selftest  # offline logic checks (no cluster needed)
make down      # tear the disposable cluster down
```

`make up` performs, without deleting existing resources: (1) create the
disposable Kind cluster if absent and verify its dedicated kubeconfig/context;
(2) create the `aiops` namespace, create or validate the TimescaleDB Secret,
and apply the non-secret ConfigMap; (3) build and load the three local images
(`aiops:dev`, `aiops-dashboard-api:dev`, `aiops-dashboard-ui:dev`) via
`cluster/platform-image.sh`; (4) install kube-prometheus-stack 92.21.2 and
Chaos Mesh 2.8.7, apply the pinned Sock Shop manifest and local tuning;
(5) apply TimescaleDB and wait for readiness; (6) run the database-bootstrap
Job once (see “TimescaleDB and schema lifecycle”); (7) apply ServiceMonitors,
the platform overlay and scaler RBAC; (8) check dashboard readiness.

Default-profile (`aiops-m2-verify`) endpoints after `make up`:

- Dashboard: `http://localhost:18080`
- Grafana: `http://localhost:13300` (admin / prom-operator — local testbed only)
- Prometheus: `http://localhost:19090`

**Never** run deployment commands against a shared or production cluster. The
Makefile and bootstrap target only disposable clusters (`aiops-m2-verify`,
`aiops-validation-m1`), refuse the protected `kind-aiops` cluster, require a
dedicated kubeconfig per cluster, and pin the Kubernetes context before every
`kubectl`/Helm operation. `make deploy` re-applies just the platform overlay
and `scaler-rbac.yaml` to an already bootstrapped cluster; rebuild images with
`make platform-image` first after code changes. Resource-safe switches
`SKIP_CHAOS_MESH=1` / `SKIP_GRAFANA=1` omit those components (Prometheus stays).

All workflow CronJobs are suspended templates. Ingestion runs on its
five-minute schedule; detection, RCA, explainability, forecasting, prediction
and scaling start only when an operator explicitly creates a Job from the
template. The default scaler template does not pass `--apply`/`--write` and
its ServiceAccount can only `get` Deployments in `sock-shop`.

Recovery: inspect the failing Job/Pod logs and events, fix the cause, retry
only that step. Do not reset the Kind cluster or delete PVCs/rows as routine
recovery.

## Running the application

Each module is runnable offline via Python, and ships a `--selftest`:

```bash
python -m aiops.ingestion --help      # feature window extraction
python -m aiops.detection --help      # anomaly detection
python -m aiops.rca --help            # root-cause ranking
python -m aiops.explainability --help # feature attribution
python -m aiops.prediction --help     # SLO-breach prediction
python -m aiops.forecasting --help    # capacity forecasting
python -m aiops.scaling --help        # forecast-assisted scaling
python -m aiops.remediation --help    # human-approved remediation
```

Experiment entry points:

```bash
make load        # k6 traffic regimes
make chaos       # list Chaos Mesh experiments (rendered manifests via experiment.faults)
python3 -m experiment.runner --selftest   # paired-trial runner checks
```

## Dashboard

One Pod in-cluster carries both processes: the Express API binds
`127.0.0.1:8081` and the Nginx UI (built with `VITE_API_MODE=live`) proxies
`/api/` to that loopback endpoint; the Service exposes only the UI.

### Read-API

```bash
cd aiops/dashboard && npm ci && npm start    # http://127.0.0.1:8081/api/<resource>
cd aiops/dashboard/ui && npm ci && npm run dev
```

Getting a live local read needs the Python interpreter on `PATH` to have
`requirements.txt` installed (the bridge runs `python -m aiops.dashboard.bridge`)
and a reachable database (`TIMESCALE_DSN`, or a port-forward of
`svc/timescaledb`). If neither resolves, routes answer a sanitized `503` —
expected “no database reachable” behaviour, not a bug.

Six GET routes, always a JSON array (`[]` when empty), read-only and
unauthenticated by deliberate v1 design:

| Route | Source |
|---|---|
| `GET /api/anomalies` | `inference` (`detect`) |
| `GET /api/rca` | `inference` (`rca` / `culprit_rank`; rank 1 = top) |
| `GET /api/predictions` | `inference` (`predict`) |
| `GET /api/forecasts` | `inference` (`forecast`, plus its two baselines) |
| `GET /api/remediations` | `remediation_action` audit log |
| `GET /api/experiments` | `experiment_run` joined 1:1 to `experiment_result` (`result: null` until scored) |

The only query parameter is inclusive `?since=<unix seconds>` (validated,
bound as a query parameter — never interpolated). Errors are constant,
sanitized bodies: `400 invalid_request`, `404 not_found` (including any write
method — there are no write routes), `503 read_failed`, `500 internal_error`.
No SQL, DSN, stack trace or record content ever leaves the process. Negative
controls are returned with their flag; the analysis layer separates them.
Troubleshooting by server-log class: `read_failed` = database read failed;
`bad_response` = wrong `python` on `PATH`; `timeout` = bridge exceeded 15 s;
`spawn_failed` = `python` could not start.

### UI

The React/Vite UI is mock-first: with `VITE_API_MODE` unset it renders synthetic
fixtures in-browser with no backend. `VITE_API_MODE=live` talks to the local
read-API through the Vite `/api` proxy to `127.0.0.1:8081`; any other value
stops the UI with a configuration error instead of silently falling back to
mock. Six views (anomaly feed, RCA ranking, prediction alerts, forecast,
remediation queue, evaluation & reporting) each render loading, empty, ready
and error states; an empty `200 []` is a valid empty state, never sample data.
In live mode the remediation queue is read-only: approve/reject/execute are
disabled because live control is deferred to a future loopback-only control
adapter (design only, not implemented). Mock-mode decisions are simulated in
browser memory only; the typed operator name is self-reported, not
authentication.

## Remediation workflow

Remediation is human-approved, never autonomous. Approval is accountability,
not safety: it does not make an action correct or harmless.

```
propose() ──► proposed ──approve()──► approved ──execute()──► applied
                 │                      │
                 └──reject()──► rejected └──failure/timeout──► failed
```

- `execute()` runs only from `approved`; anything else raises without touching
  the cluster. `applied` is written only after the change is confirmed through
  the same Kubernetes interface; a timeout is `failed`, never success.
- Exactly-once: the store holds a row lock across execution and the decision
  update is race-gated, so duplicate/concurrent approvals execute once. The
  append-only audit trigger in `experiment/schema.sql` enforces the same
  forward-only rules in the database (no `DELETE`, no history rewrite).
- Evidence bundle: every proposal carries the raw inference rows that justify
  it — `anomaly` (required), `rca` (required), `prediction` (required) and
  `forecast` (when present) — validated loudly at propose time. A missing
  required slot raises; an action is never proposed on half an argument.
- v1 executes `scale` (`{"replicas": int}` within the server-side cap of 10)
  and `restart`. The wider schema vocabulary (`rollout`, `traffic_shift`)
  fails loudly until implemented.

Offline check: `python -m aiops.remediation --selftest`.

## Security model

v1 is a single-user, localhost-only research instrument by design. There is no
login, no user accounts and no multi-tenancy; do not expose it beyond a
disposable local cluster. A future hosted, multi-user version (SSO/OIDC,
per-tenant row-level security, roles) is **not built** and must not be claimed
as present. The controls that do exist:

- **Fail-closed database access**: no built-in credential fallback. Clients use
  an explicit `TIMESCALE_DSN` or construct one from the three Secret-backed
  `POSTGRES_*` variables; credentials live only in the external Secret.
- **Disposable-cluster enforcement**: allowlisted cluster names only, a
  dedicated kubeconfig per cluster (merged/default/shared kubeconfigs are
  refused), and context pinning before every cluster operation.
- **Namespace-confined fault injection**: see the next section.
- **Least-privilege scaling**: the default scaler RBAC is a namespaced `Role`
  granting only `get deployments` in `sock-shop`; the apply-capable RBAC is a
  separate opt-in namespaced Role (scale + Leases, no wildcard/delete) that is
  not in the default kustomization.
- **Server-side caps**: replica bounds and cooldowns are enforced at the apply
  boundary, never trusted from client input (denial-of-wallet guard).
- **Suspended automation**: workflow CronJobs are templates; nothing runs on a
  schedule except ingestion until an operator creates a Job.
- **Append-only accountability**: remediation decisions are recorded in an
  audit log the database itself refuses to delete or rewrite.

Error behaviour follows one rule: fail closed on anything that changes
infrastructure or grants access; degrade gracefully (clearly-marked stale
data) on anything that only displays information.

## Chaos Mesh namespace guard (SEC-001)

Chaos Mesh is pinned to chart `chaos-mesh/chaos-mesh` `2.8.7` (tarball SHA-256
`c963e0f4ed2e30c1c7e236477f1c31fcf988b171991801bbe392546948436d38`) and run
namespace-scoped via `cluster/chaos-mesh-values.yaml`:

- `clusterScoped: false` and `controllerManager.targetNamespace: sock-shop`
  (`SOCK_NS`) — target permissions are `RoleBinding`s in `sock-shop`, never
  `ClusterRoleBinding`s.
- `dnsServer.create: false` — DNSChaos is not in the experiment taxonomy, so
  the DNS server and its cluster-level reads are not rendered.
- `controllerManager.serviceAccountCreate: true`, `rbac.create: true`.

`make security-test` (`cluster/chaos_scope_offline_test.py`) is a strict
offline regression guard: it accepts only the approved bootstrap invocation
and values structure, and checks that `SOCK_NS` agrees across the config, the
Makefile, the values file and the “Key configuration” table in this README. It
is not a Helm renderer and not a live security proof.

Honest gaps: namespace scoping stops the controller from acting outside
`sock-shop`, but creator-side admission (least-privilege creator RBAC plus an
admission policy tied to the harness identity) is not yet enforced — a
cluster-admin can still create a Chaos resource elsewhere that simply will not
be reconciled. The upstream chart also retains cluster-level reads, webhooks
and a privileged node daemon by design. Do not treat this configuration as
complete isolation, and re-verify values, RBAC templates and image digests on
every chart upgrade.

## TimescaleDB and schema lifecycle

- `aiops.core.store.init()` is the canonical, idempotent initializer for the
  `inference` hypertable (one row per module result: `ts, module, service,
  kind, value, meta`).
- The `database-bootstrap` CronJob template runs once via `cluster/bootstrap.sh`
  as `python -m aiops.db_bootstrap`: it calls that initializer, executes the
  unchanged `experiment/schema.sql`, then applies
  `migrations/001_inference_unique_constraint.sql`. The migration preserves the
  unique key `(ts, module, service, kind)`, refuses incompatible duplicate
  data instead of deleting rows, and is safe to re-run.
- `experiment/schema.sql` (frozen — do not modify) defines the relational
  ledger: `experiment_run` (one row per matched trial), `experiment_result`
  (1:1 scorecard per run, SLO/horizon stamped on every run), and
  `remediation_action` (append-only human-approval audit log with a
  forward-only trigger guard).

## Project structure

```
.github/workflows/               CI merge gate (selftest, pytest, renders, preflight)
aiops/
  core/                          shared Prometheus/Timescale clients, config, fixtures
  ingestion/ ingest_watcher/     Module 1: feature pull + persistence
  detection/                     Module 2: anomaly detection
  rca/                           Module 3: root-cause ranking (+ trace source)
  explainability/                Module 4: feature-deviation attribution
  prediction/                    Module 5: SLO-breach prediction
  forecasting/                   Module 6: capacity forecasting + QA gate
  scaling/                       forecast-assisted scaler (the contribution)
  remediation/                   Module 7: human-approved remediation
  dashboard/                     Python bridge + Express API + React/Vite UI
cluster/                         kind profiles, bootstrap, image loader, offline preflight, SEC-001 guard
deploy/
  platform/base/                 ConfigMap, CronJobs, dashboard, scaler, HPA, RBAC
  platform/overlays/local/       Kind overlay
  platform/HPA_TUNING.md         predeclared tuned-HPA procedure (kept reference)
  timescaledb/                   StatefulSet, namespace, external Secret contract
  monitoring/                    kube-prometheus-stack values
  observability/                 opt-in Jaeger overlay
experiment/
  DECISIONS.md  schema.sql       frozen ratification + experiment schema (kept, unmodified)
  load/ faults/ runner/ analysis/   experiment harness (load regimes, faults, paired runner, analysis)
migrations/                      versioned TimescaleDB migrations
Makefile  Dockerfile             platform image
requirements.txt  requirements-dev.txt
```

## Testing

```bash
python -m pytest -q          # full Python suite (312 tests)
make selftest                # every module --selftest + harness checks
make security-test           # SEC-001 Chaos Mesh namespace-scope guard

cd aiops/dashboard && npm ci && npm audit && npm test        # Express API (28 tests)
cd aiops/dashboard/ui && npm ci && npm audit && npm test     # React UI (74 tests)
cd aiops/dashboard/ui && npm run build                       # production build

bash cluster/preflight.sh    # offline deployment preflight
kubectl kustomize deploy/platform/overlays/local > /dev/null
kubectl kustomize deploy/timescaledb > /dev/null
kubectl kustomize deploy/monitoring > /dev/null
kubectl kustomize deploy/observability > /dev/null
git diff --check
```

CI (`.github/workflows/selftest.yml`) runs the same gate on Python 3.11
(canonical) and 3.12: selftests, pytest, kustomize rendering of every overlay,
preflight, then the dashboard API/UI suites and the UI production build.
Dashboard tests use fake stores, so no cluster or database is required.

## Verified results

**Offline validation on `main`** (the gate this repository claims):

- `pytest` full suite — 312 tests passing (module contracts, DB-backed paths
  with fake stores, lease/cooldown state machines, trace parsing,
  deployment-static guards, artifact reproducibility).
- `make selftest` — every module `--selftest`, experiment harness selftests,
  SEC-001 guard.
- Dashboard API tests (28), UI tests (74), UI production build, and
  `npm audit` with 0 vulnerabilities — passing.
- `kubectl kustomize` renders all overlays; `cluster/preflight.sh` passes
  offline checks (pinned digests, RBAC posture, frozen contracts).

**Historical live run** (kind testbed, 2026-10-26; anchors in
`experiment/DECISIONS.md`): 32 matched pairs were executed on a live cluster.
Across the capacity-responsive pairs, the primary outcomes showed no
statistically significant difference between hybrid scaling and the tuned HPA
(bootstrap intervals crossed zero for both SLO-breach duration and breaching
requests), while the hybrid policy used significantly more pod-minutes and
scaling actions. The single negative-control pair confirmed an exact null.
One pair affected by a host-suspend gap was flagged, preserved unmodified in
the append-only ledger, and excluded in a sensitivity analysis that left the
conclusions unchanged. Most stationary-regime trials recorded zero breaches:
nominal p95 (6.38 ms) sits far below the ratified 300 ms SLO at the tested
loads, so breaches require spike/bursty overload or a peak-plus-fault
combination. These are instrument measurements from one testbed run, not
reliability proof.

**Live end-to-end validation** is not claimed by the offline gate.
Live-cluster validation requires an isolated, adequately sized Kind cluster,
the full bootstrap sequence (`make up`), a real TimescaleDB with data, and a
Jaeger/OTLP trace backend for runtime-derived RCA.

## Limitations

- **No authentication** — the dashboard is localhost-only by design; a shared
  or hosted deployment needs real auth first (not built in v1).
- **Sock Shop is not production** — results do not generalize to production
  workloads, and several Sock Shop services expose no usable request histograms.
- **Trace-derived RCA is opt-in** — without a trace backend, RCA uses the
  labelled static service graph; there is currently no collector/exporter in
  the pipeline.
- **Creator-side Chaos admission gap** — namespace scoping confines the
  controller, but does not refuse unauthorized Chaos resources at admission.
- **Forecast baselines only** — the harmonic model is a baseline; whether it
  improves autoscaling over a tuned HPA is exactly what the experiment tests,
  and the historical live run found no significant primary-outcome benefit at
  higher resource cost.
- **Local testbed only** — sized for a developer machine; a second cluster
  needs enough host memory for both clusters plus build peak.

## Future improvements

- Execute the full paired experiment matrix on an isolated cluster and publish
  the analysis output (intervals and effect sizes) through the dashboard API.
- Wire the opt-in Jaeger trace path end-to-end with live span-derived RCA,
  and add creator-side admission enforcement for Chaos Mesh (SEC-001 gap).
- Add cross-stack dashboard integration tests against a live database.
- Instrument the Sock Shop services that lack request histograms, and harden
  deployment beyond the testbed (NetworkPolicies, authenticated dashboard).

## License

This project is provided as-is for research and educational purposes. No license
is currently defined.

## Authors

Built by Sanmith Vishesh as the instrument for an AIOps scaling experiment.
Frozen experiment constants and calibration anchors are documented in
`experiment/DECISIONS.md` (owner + advisor signed, anchors measured October 2026).
