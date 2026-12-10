# AIOps Platform — Architecture

Fresh build. Local Kubernetes (kind), full seven-module platform, with the
platform treated as the **instrument** for one controlled experiment:

> When does forecast-assisted hybrid Kubernetes scaling beat a *tuned* reactive
> HPA on SLO-breach duration, and under which fault classes does it fail?

Everything below exists to make that experiment runnable and its result
credible. The platform is engineering; the experiment is the contribution.

## Positioning guardrails (do not violate)

These claims were refuted by our own literature survey and must never reappear
in code comments, dashboards, or docs:

- "first integrated AIOps platform" / "7-module integration is novel"
- "forecast accuracy proves reliability improvement"
- "root-cause ranking proves causality"
- "Sock Shop generalizes to production"

Negative-control faults (network, code, dependency, memory-leak — where scaling
*cannot* help) are mandatory and reported, never buried.

## Laziness principle (how we keep this small)

Reuse the platform and off-the-shelf charts; write custom code only for the ML
inference and the scaling controller.

| Need | Use (not build) |
|------|-----------------|
| App under test | Sock Shop upstream manifests |
| Metrics + TSDB | kube-prometheus-stack (Prometheus, Grafana, node/kube metrics) |
| Fault injection | Chaos Mesh |
| Reactive scaling baseline | Kubernetes **native HPA** (v2, tuned) |
| Load generation | k6 (or Locust) as a Job |
| Container-to-replica control | Kubernetes API (`apps/v1` Deployment scale) |

Custom code is only: the ingest bridge, the five ML modules, the
forecast-assisted scaler, the remediation approver, explainability, and the
dashboard.

## Stack decisions (defaults — say if you want them changed)

- **ML / services:** Python 3.11. Batch inference runs as CronJobs; the
  dashboard read-API is Express. scikit-learn (Isolation Forest) and PyTorch
  (LSTM autoencoder) are runtime dependencies. Prophet is an optional backend
  and is not installed by default. Explainability is the documented
  feature-deviation attribution, not SHAP or causal inference.
- **Analytics store:** Prometheus is the *live* metrics source of truth
  (k8s-native, already scraping Sock Shop). ML modules read recent windows from
  Prometheus via its HTTP API and write their **inference results**
  (anomaly flags, RCA ranks, forecasts, predictions) to **TimescaleDB** — one
  Postgres/Timescale StatefulSet — so results are queryable and joinable for the
  dashboard and the experiment analysis. Raw metrics stay in Prometheus; only
  derived signals land in Timescale. This keeps ingestion thin.
- **Dashboard:** React (Vite) UI + a small Express read-API over TimescaleDB.
- **Packaging:** each module ships in shared images with a kustomize base;
  overlays for `local` (kind) now, room for others later.
- **Repo:** monorepo, one directory per concern.

## Data flow

```
Sock Shop pods ──(Prometheus scrape)──► Prometheus (raw metrics, TSDB)
                                                  │
                    ┌─────────────────────────────┤ read recent windows (HTTP API)
                    ▼                             ▼
              ingestion bridge              ML modules (batch CronJobs)
              (feature windows)      detect · rca · predict · forecast
                    │                             │
                    └──────────► TimescaleDB ◄─────┘  (inference results)
                                     │
                    ┌────────────────┼───────────────────┐
                    ▼                ▼                    ▼
              scaler controller   dashboard (React)   remediation approver
              forecast → replicas  + explainability    human-in-the-loop
                    │                                     │
                    └──────────► Kubernetes API (scale Deployments) ◄┘

Chaos Mesh ──(inject faults on a schedule)──► Sock Shop   [experiment harness drives this]
k6 load Job ──(traffic regimes)────────────► Sock Shop

Optional trace path (opt-in): Sock Shop ──Zipkin──► Jaeger ──Jaeger query API──► RCA
edges. With no trace backend the RCA graph is the labelled static fallback.
```

## Modules

1. **Ingestion / observability** (`aiops/ingestion`) — pulls per-service windows
   (p95 latency, error rate, CPU, mem, replica count, RPS) from Prometheus,
   shapes Contract-C features, and persists them through
   `aiops/ingest_watcher`.
2. **Anomaly detection** (`aiops/detection`) — Isolation Forest (fast,
   per-service baseline) plus an LSTM autoencoder (temporal). Writes flags and
   scores.
3. **Root-cause localization** (`aiops/rca`) — ranks services by severity and a
   service-graph propagation. Names the likely culprit. (Ranking, not causal
   proof — see guardrails.) Trace-derived edges are preferred when an approved
   Jaeger/OTLP source is configured; the static graph is the labelled fallback.
4. **Failure prediction** (`aiops/prediction`) — predicts near-term SLO breach
   (occurrence + a severity proxy) at horizon *H* from the feature windows.
5. **Capacity forecasting** (`aiops/forecasting`) — seasonal/harmonic forecast
   of per-service load/latency (Prophet is an optional backend); feeds the
   scaler. Freshness is enforced at the scaling decision boundary.
6. **Human-approved remediation** (`aiops/remediation`) — proposes an action
   (scale, restart, rollout), waits for explicit approval, applies via the k8s
   API, and logs the decision.
7. **Explainability** (`aiops/explainability`) — normalizes per-feature
   deviations from a service baseline so a flag comes with documented
   attribution weights. These are heuristics, not SHAP or causal proof.

Plus the **scaler** (`aiops/scaling`, the contribution) and the **experiment
harness** (`experiment/`). Thin compatibility packages (`aiops/forecast`,
`aiops/predict`, `aiops/scaler`, `aiops/remediate`, `aiops/explain`) keep the
older documented command names working.

## How the experiment uses the platform

- The **forecast** (module 5) drives the **scaler**: forecast → desired
  replicas, with a predeclared cooldown and replica bounds.
- The **tuned HPA** is the baseline, configured by a predeclared procedure.
- The **experiment harness** runs matched trials: for each traffic regime ×
  fault class, run once under HPA and once under the forecast-assisted scaler,
  inject the same fault via Chaos Mesh, and log **SLO-breach duration** and
  affected-request count from Prometheus.
- **Six decisions still owed** before the scaler/harness are real (tracked as a
  blocker on that task): predeclared SLO, horizon *H*, workload generator + four
  traffic regimes, scaling-policy params (forecast→replica map, cooldown,
  bounds, HPA tuning procedure), fault taxonomy (capacity-responsive vs
  negative-control), and severity definition. Modules 1–7 do not need these and
  can be built first.

## Repo layout

```
aiops-platform/
  ARCHITECTURE.md          this file
  README.md                quickstart
  Makefile                 one-liners: up / down / deploy / load / chaos
  cluster/
    kind-*.yaml            disposable cluster profiles (ports do not collide)
    bootstrap.sh           create a disposable cluster + install charts
    preflight.sh           offline deployment preflight (no cluster mutation)
  deploy/                  kustomize bases + local overlay for our components
    timescaledb/
    monitoring/            kube-prometheus-stack values + Sock Shop ServiceMonitor
    platform/              our module CronJobs, dashboard, ConfigMap, RBAC
    observability/         opt-in Jaeger overlay (not applied by default)
  aiops/                   our code (one package per module)
    core/                  shared: prom client, Timescale client, config, fixtures
    ingestion/ ingest_watcher/ detection/ rca/ prediction/ forecasting/
    explainability/ remediation/ scaling/ dashboard/
  experiment/              harness: load regimes, fault schedules, analysis
  migrations/              versioned TimescaleDB migrations
  docs/                    contracts, deployment, runbooks
```

## Build status

The seven modules, the forecast-assisted scaler, the dashboard and the
experiment harness are implemented. Offline checks (`make selftest`, pytest,
the dashboard API/UI suites, kustomize rendering, `cluster/preflight.sh`) are
the validation boundary in this repository. A live end-to-end run still requires
an isolated, sufficiently sized Kind cluster; see `docs/DEPLOYMENT.md`.

## Validation boundary

This worktree has shell access, but the existing `kind-aiops` cluster is
protected and is not a deployment target for these checks. Live cluster steps
are intentionally left to an authorized disposable environment. Every module
ships an offline self-check (`python -m aiops.<module> --selftest` or pytest),
so logic is verifiable without a cluster; static deployment checks verify the
manifests, not a running testbed.
