# AIOps Platform

AI-driven anomaly detection and predictive maintenance for microservices, built
as the **instrument** for one controlled experiment: *does forecast-assisted
hybrid Kubernetes scaling reduce SLO-breach duration versus a tuned reactive
HPA, and where does it fail?*

Read [ARCHITECTURE.md](ARCHITECTURE.md) first — it explains the seven modules,
the stack choices, and the positioning guardrails.

## Flows (parallel development)

Work runs on four parallel lanes, one Git branch each. Every lane builds on the
same frozen foundation (`aiops/core/*` + the Contracts) and integrates via PRs
into `main`, gated by `make selftest` (QA-001). Pick your lane, check out its
branch, and follow its onboarding doc — each lists only the docs that lane needs:

| Branch | Lane | Start here |
|--------|------|------------|
| `dev1-foundation` | contracts · testbed · ingestion | [flows/dev1-foundation.md](flows/dev1-foundation.md) |
| `dev2-diagnosis` | detect · rca · explain | [flows/dev2-diagnosis.md](flows/dev2-diagnosis.md) |
| `dev3-experiment` | predict · forecast · scaler + experiment (Sanmith) | [flows/dev3-experiment.md](flows/dev3-experiment.md) |
| `dev4-surface` | remediation · dashboard · evaluation | [flows/dev4-surface.md](flows/dev4-surface.md) |

```bash
git clone https://github.com/sanmithvishesh22/AIOps.git
cd AIOps
git checkout dev2-diagnosis        # your lane's branch, then open its flows/ doc
```

## Prerequisites (on your machine)

- Docker, [kind](https://kind.sigs.k8s.io/), `kubectl`, `helm`
- Python 3.11+ (`pip install -r requirements.txt`)
- Node.js ≥22.22.2 (for the dashboard frontend and tests)

## Quickstart

Before first bootstrap, provision the ignored `deploy/timescaledb/local-secrets.env`
file as described in [the deployment guide](docs/DEPLOYMENT.md). `make up` builds
and Kind-loads the Python and dashboard images, bootstraps TimescaleDB schemas, and
applies the platform manifests. Workflow CronJobs are suspended templates; create
manual Jobs only when their upstream data is ready. This is the repository's
deployment procedure, not a claim that a fresh cluster was validated here.

```bash
make up        # create the kind cluster + install Sock Shop, Prometheus, Chaos Mesh, TimescaleDB
make ps        # see what's running
make load      # generate traffic (REGIME=stationary|diurnal|spike|bursty)
make selftest  # run every module's offline logic check (no cluster needed)
make down      # tear the cluster down
```

Endpoints once `make up` finishes:

| Service | URL | Login |
|---------|-----|-------|
| Dashboard | http://localhost:8080 | — |
| Grafana | http://localhost:3300 | admin / prom-operator |
| Prometheus | http://localhost:9090 | — |

## Layout

See ARCHITECTURE.md → "Repo layout". In short: `cluster/` brings up the
testbed, `deploy/` holds the manifests, `aiops/` holds our module code
(`core/` is the shared Prometheus-read / TimescaleDB-write base), and
`experiment/` holds the load regimes, fault schedules, and analysis.

## Frontend development (dashboard)

The dashboard has two packages: a Node.js/Express read-API (`aiops/dashboard/`)
and a React/Vite UI (`aiops/dashboard/ui/`). Both use `npm` with lockfiles —
`npm ci` installs exactly what's in `package-lock.json`.

```bash
# Dashboard API (Express)
cd aiops/dashboard
npm ci            # install dependencies
npm test          # run Node.js test suite (28 tests)

# React UI (Vite + Vitest)
cd aiops/dashboard/ui
npm ci            # install dependencies
npm test          # run Vitest test suite (74 tests)
```

The UI runs in **mock mode** by default — no live backend required. Switch to
live mode by setting `VITE_LIVE=true` (needs a running dashboard API on
`localhost:8080`). See `flows/dev4-surface.md` for mode boundaries.

## Status

All seven modules, the forecast-assisted scaler, the dashboard and the
experiment harness are implemented. Validation in this repository is offline:
`make selftest`, pytest, the dashboard API/UI suites, kustomize rendering and
`cluster/preflight.sh`. A live end-to-end run needs an isolated, sufficiently
sized Kind cluster; see [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

> Every module carries an offline `--selftest`, and static checks verify the
> manifests. The protected `kind-aiops` cluster is never a deployment target for
> these checks; live cluster wiring is verified in an authorized disposable
> environment.
