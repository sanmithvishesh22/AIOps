# Contracts (Phase-0 freeze)

**What this file is:** the seven shared contracts (A–G) that let four developers build
in parallel against mocks instead of waiting on each other. Dev 1 authors and owns
them; Dev 2/3/4 review and sign off at the ~1-hour kickoff. **Once frozen, they change
only by explicit team agreement.** Authoritative sources: `PARALLEL_DEV_PLAN.md` §4 and
`TECHNICAL_ARCHITECTURE.md` §4; this file is the single-page freeze.

The Python package is `aiops` (never `platform` — a top-level `platform` package
shadows the stdlib module and breaks pandas). Modules run as `python -m aiops.<module>`.

**Freeze status — signed off 2026-09-27 (owner, sanmithvishesh; all lanes).** Contracts
A–G (shapes, signatures, `kind` vocabularies, env-var set) are frozen and change only by
explicit owner agreement. This freezes the *interfaces*, not the two known post-freeze
calibration items: the Contract-B live-label verification (ticket A1, see §B) and the
provisional ⚙️ §9 *values* in Contract G (tracked in `experiment/DECISIONS.md`, still
pending the characterization run). Fixtures verified against the frozen shapes on the
same date — `sample_frame()`, `sample_inference_rows()`, `--selftest` green.

---

## A — `inference` write/read contract (the linchpin)

One row per derived signal, in the single hypertable defined in `aiops/core/store.py`:

```
inference(ts, module, service, kind, value, meta JSONB)
```

`store.normalize()` fails loudly on missing fields, so a malformed writer breaks at
write time, not silently. `store.recent(module, kind, service=None, since=0.0)` reads
them back (newest first; `service=None` = all services). The `kind` vocabulary is fixed
so modules and the dashboard agree without coupling:

| Writer | `module` | `kind` values | `value` | key `meta` |
|---|---|---|---|---|
| Detect (Dev 2) | `detect` | `anomaly_score`, `anomaly_score_seq`, `anomaly_flag` | score ∈ [0,1] / flag | `detector`, `threshold`, `features` |
| RCA (Dev 2) | `rca` | `culprit_rank` | rank (1 = top) | `score`, `incident_id`, `graph_edges` |
| Explain (Dev 2) | `explain` | `attribution` | largest normalized feature-deviation weight | `target_module`, `incident_id`, `method`, `attributions` |
| Predict (Sanmith) | `predict` | `breach_prob`, `breach_duration_est` | prob / seconds | `horizon_s`, `threshold` |
| Forecast (Sanmith) | `forecast` | `forecast_p95`, `forecast_p95_snaive`, `forecast_p95_tree` | predicted p95 ms | `horizon_s`, `model` |
| Scaler (Sanmith) | `scaler` | `replicas_target` | desired replicas | `current`, `reason`, `cooldown_s`, `bounds` |

Remediation and experiment records do **not** go in `inference` — they use the
relational tables (Contract D). `RCA is a ranking, not causal proof` — the vocabulary
says `culprit_rank`, never "root cause".

Explainability uses the `feature_deviation` method: each feature's absolute deviation
from its per-service baseline is normalized by the sum of six deviations. These are
heuristic weights, not SHAP values, causal effects, or model-derived feature
importance. The raw deviations have mixed units, so a numerically large feature can
dominate the weights.

## B — Prometheus read helpers (`aiops/core/prom.py`)

Prometheus is the raw-metrics source of truth. Fixed signatures — consumers call these
and **never hand-roll PromQL**:

- `q_latency_p95(window)`, `q_error_rate(window)`, `q_replicas(window)`, `q_cpu(window)`,
  `q_mem(window)`, `q_rps(window)` — each **executes** the query for the last `window`
  minutes (default `WINDOW_MIN`) and returns **all** Sock Shop services in one call:
  a list of `(labels, ts, vals)`, one entry per service, keyed by the `name` label.
  Filter that list by `name` for a single service.
- `range_query(promql, start, end, step)` — the escape hatch; returns the same
  `(labels, ts, vals)` shape.

Env: `PROM_URL`. Live verification on 2026-11-16 confirmed request target `job` labels,
the `name` labels produced by the request queries, deployment names for replicas, and
the `kube_pod_owner` join for CPU/memory. The owner side is reduced by
`(namespace,pod,owner_name)` because duplicate scrape series otherwise make the join
fail for some range windows. The join excludes database ReplicaSets. Request query
coverage still depends on the application actually exporting histogram observations.

## C — feature-window frame (`aiops.ingest` output)

The `(ts, service)` grid the ML modules consume. Columns, in order:

```
[ts, service, p95_ms, error_rate, cpu, mem, replicas, rps]
```

Window `WINDOW_MIN`, step `STEP_S`, sorted by `(ts, service)`. **NaN policy: gaps are
never filled.** A metric missing for a `(ts, service)` cell, or a gap inside a series,
stays `NaN` — never zero-filled — so a downstream model can tell "no data" from "zero
load". Dev 1 ships `sample_frame()` (`aiops/core/fixtures.py`, re-exported from
`aiops.ingestion`) so Dev 2/3 build against a real-shaped frame — including a dropped cell
and a NaN gap — on day one, with no cluster.

## D — experiment relational schema (`experiment/schema.sql`)

The low-volume relational counterpart to `inference` (kept out of `store.py`'s hot
path). Idempotent DDL; authoritative shape in `TECHNICAL_ARCHITECTURE.md` §4.2–4.4:

- **`experiment_run`** — trial ledger: `pair_id`, `policy` ∈ {`hpa_tuned`,
  `forecast_hybrid`}, `workload_regime`, `fault_class`, `is_negative_control`, `seed`,
  and the predeclared SLO/`horizon_s` stamps. The two runs sharing a `pair_id` (same
  regime + fault + seed, opposite policy) are the matched pair the analysis compares.
- **`experiment_result`** — 1:1 to a run: `slo_breach_duration_s` + `breaching_requests`
  are the **primary** outcomes; `pod_minutes`/`scaling_actions`/`oscillations` are the
  cost-and-churn guard; `mttd_s`/`rca_top1_correct`/`remediation_success` are secondary.
- **`remediation_action`** — append-only human-in-the-loop audit log
  (`proposed → approved/rejected → applied/failed`), nullable `run_id` FK. The log
  records that *a human approved* — accountability, **not** proof remediation is "safe".

`is_negative_control` marks the fault classes where scaling cannot help; those runs are
queried out and **reported separately** (a null result there is the correct result).

## E — dashboard read-API shapes (`aiops/dashboard`, Express)

Dev 4 owns; pinned in Phase 0:
`GET /api/{anomalies,rca,predictions,forecasts,remediations,experiments}`, each a
documented JSON array over `inference` / experiment rows (backed by `store.recent()`
and the relational tables). **Read-only, localhost-only via NodePort, no auth** — a
deliberate v1 constraint, not an oversight. No secrets in responses or logs.

## F — remediation evidence bundle

The JSON a proposed action carries into `remediation_action.evidence`: the specific
`inference` rows that justify it — the anomaly (`detect`), the ranked culprit (`rca`),
and the prediction/forecast (`predict`/`forecast`) — read via the Contract-A
vocabulary. Dev 4 owns. This bundle is what the operator sees before approving; it
documents the reasoning, it does not make the action autonomous or "proven safe".

## G — config / env vars (`aiops/core/config.py`)

Single source; every module reads config from here — never re-reads env directly.

| Var | Default | Meaning |
|---|---|---|
| `PROM_URL` | in-cluster Prometheus DNS | raw-metrics source of truth |
| `TIMESCALE_DSN` | `postgresql://aiops:aiops@…/aiops` | inference-results store (local-testbed creds only) |
| `SOCK_NS` | `sock-shop` | namespace under test; the **only** namespace faults may target |
| `WINDOW_MIN` | `15` | ingest lookback per pull (minutes) |
| `STEP_S` | `15` | sample step (seconds) |
| `SLO_P95_MS` | `300` | ⚙️ §9-ratified (owner+advisor) provisional — front-end p95 SLO (recalibrate from char run) |
| `SLO_ERROR_RATE` | `0.01` | §9-ratified (owner+advisor) — 5xx SLO |
| `SLO_WINDOW_S` | `60` | §9-ratified (owner+advisor) — SLO evaluation window (**not** `WINDOW_MIN`) |
| `HORIZON_S` | `120` | ⚙️ §9-ratified (owner+advisor) provisional — prediction/forecast horizon *H* |

**`WINDOW_MIN` (ingest lookback, 15 min) is NOT the SLO evaluation window** — that is
`SLO_WINDOW_S` (60 s). Two different knobs; do not conflate them.

## §9 research constants are a contract too — but not a developer's to set

SLO, horizon *H*, workload regimes, scaling params, fault taxonomy, and severity are a
contract (`experiment/DECISIONS.md`, ticket D3-000), **decided by the team + advisor**,
not by code or an AI agent. As of 2026-09-26 both sign-off gates are closed — the owner
ratified the desk-decidable values (2026-09-25) and the advisor signed off (Guide
Dhirbitri Bora, 2026-09-26); see the `experiment/DECISIONS.md` ratification log. **The
baseline characterization run is still pending**, so the `⚙️` values remain provisional.
**No experiment result is valid until they are predeclared, signed off, and frozen** —
choosing them after seeing results is p-hacking and invalidates the contribution.

## H — ingestion metrics and persistence semantics

The ingestion frame is sampled on the `STEP_S` grid (15 seconds by default) over
`WINDOW_MIN` (15 minutes by default). `ts` is a numeric Unix timestamp in seconds;
it represents an absolute UTC instant and is converted to database time with
`to_timestamp(ts)`. It is not milliseconds or a local-time string. `service` is a
required, non-empty service identity. Each of the six metric fields is an optional
JSON number or `null`; booleans and strings are invalid metrics and are omitted.
Finite numeric zero is retained. Missing, invalid and non-finite values remain
missing; they are never converted to zero.

| Kind | Source and definition | Unit | Missing versus zero |
|---|---|---|---|
| `p95_ms` | `histogram_quantile(0.95, sum by (le, job) (rate(request_duration_seconds_bucket[1m])))`, scoped to `sock-shop` | milliseconds (Prometheus seconds multiplied by 1,000) | No bucket observations means no value; do not derive from gauges. |
| `error_rate` | 5xx `request_duration_seconds_count` rate divided by total count rate, grouped by `job` | ratio from 0 to 1 | Zero when a total request series exists and no 5xx series exists; missing denominator stays missing. |
| `rps` | `rate(request_duration_seconds_count[1m])`, grouped by `job` | requests/second | No count series means missing; a measured zero is retained. |
| `cpu` | cAdvisor CPU usage rate joined to non-database ReplicaSet owners | CPU cores | No joined sample means missing; a measured zero is retained. |
| `mem` | cAdvisor working-set memory joined to non-database ReplicaSet owners | bytes | No joined sample means missing; a measured zero is retained. |
| `replicas` | `kube_deployment_status_replicas` relabeled from deployment identity | observed replicas | Missing series is omitted; a reported zero remains zero. |

The existing request queries have no route filter. Health routes and `/metrics`
routes are **included** in p95, error-rate and RPS whenever the application exports
observations for them. The values therefore include internal probe/scrape traffic;
this is the frozen contract and must not be silently changed.

`python -m aiops.ingestion --json` emits one JSON array on stdout and diagnostics on
stderr. The pipeline runs it as a producer and sends stdout to
`python -m aiops.ingest_watcher`. A failed producer or watcher makes the pipeline
exit nonzero. The watcher stores one inference row per present metric with
`module='ingest'`, `kind` equal to the metric name, and the same timestamp and service.
It uses the unique key `(ts,module,service,kind)` and `ON CONFLICT DO NOTHING`; replayed
keys are counted as skipped, while persistence failures fail the Job. Empty input and
input with no finite metrics also fail nonzero. No database schema changes are needed.
