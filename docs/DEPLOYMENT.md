# Local Kind Deployment

This is the reproducible source path for an isolated `aiops-m2-verify` Kind
testbed. The existing `aiops` cluster and its database are protected and must
not be selected by deployment commands. This is a deployment recipe, not
evidence that a fresh cluster has been deployed here. `make up` targets only the
isolated cluster; `make deploy` requires its dedicated kubeconfig and context.

## Prerequisites

- Docker, Kind, kubectl and Helm installed and available on `PATH`.
- Python 3.11 and Node/npm 22.22.2 for local checks.
- Enough local disk/memory for Sock Shop, Prometheus, Chaos Mesh, TimescaleDB,
  the AIOps jobs and dashboard.
- The verification Kind context is `kind-aiops-m2-verify`; the cluster name is
  `aiops-m2-verify` and its kubeconfig is `$HOME/.kube/aiops-m2-verify.kubeconfig`.
- A TimescaleDB credential file provisioned outside Git before first bootstrap.

Create `deploy/timescaledb/local-secrets.env` with a secret manager or a local
editor, containing non-empty `POSTGRES_USER`, `POSTGRES_PASSWORD`, and
`POSTGRES_DB` entries. Restrict it to the owner (`chmod 600`). This path is
gitignored. Do not put credentials or a DSN in the ConfigMap, source, shell
history, or a checked-in file. `cluster/bootstrap.sh` creates the Kubernetes
Secret from this file only when `aiops/timescaledb` does not already exist. An
existing Secret is reused after checking its key names; its values are never
printed or overwritten. To use another file path, set `TIMESCALE_SECRET_FILE`
for `make up`. For an existing PVC, the Secret must continue to match the
credentials with which that database was initialized.

The checked-in `aiops-config` ConfigMap contains only non-secret settings.
Database clients prefer an explicit process `TIMESCALE_DSN`; in-cluster they
otherwise construct it from the three Secret-backed `POSTGRES_*` environment
variables. The legacy in-cluster default remains for local/offline compatibility.

## Fresh-environment sequence

Run from the repository root:

```bash
make up
```

The script performs these steps without deleting existing resources:

1. Create the `aiops-m2-verify` Kind cluster if absent and verify
   `kind-aiops-m2-verify` access using its dedicated kubeconfig.
2. Create the `aiops` namespace, create or validate the TimescaleDB Secret, and
   apply the non-secret ConfigMap.
3. Build/load the three local images: `aiops:dev`,
   `aiops-dashboard-api:dev`, and `aiops-dashboard-ui:dev`.
4. Install kube-prometheus-stack chart `92.21.2`, Sock Shop and Chaos Mesh chart
   `2.8.7`; apply the existing local tuning and monitoring resources.
5. Apply TimescaleDB and wait for its StatefulSet to become ready.
6. Apply the suspended database-bootstrap CronJob template, create one uniquely
   named Job from it, and wait for completion. `python -m aiops.db_bootstrap`
   invokes the canonical `aiops.core.store.init()`, then executes the unchanged
   `experiment/schema.sql`, then applies
   `migrations/001_inference_unique_constraint.sql`.
7. Apply the platform Kustomize overlay and scaler's namespace-scoped read-only
   RBAC, then wait for the dashboard Deployment and print platform resources.

All workflow CronJobs are suspended templates. They do not run on a schedule by
default. Start only an explicitly intended manual Job after its upstream data is
ready. Examples:

```bash
kubectl --kubeconfig "$KUBECONFIG" --context kind-aiops-m2-verify -n aiops create job detect-$(date +%s) --from=cronjob/aiops-detect
kubectl --kubeconfig "$KUBECONFIG" --context kind-aiops-m2-verify -n aiops create job rca-$(date +%s) --from=cronjob/aiops-rca
kubectl --kubeconfig "$KUBECONFIG" --context kind-aiops-m2-verify -n aiops create job explain-$(date +%s) --from=cronjob/aiops-explainability
kubectl --kubeconfig "$KUBECONFIG" --context kind-aiops-m2-verify -n aiops create job forecast-$(date +%s) --from=cronjob/aiops-forecast
kubectl --kubeconfig "$KUBECONFIG" --context kind-aiops-m2-verify -n aiops create job predict-$(date +%s) --from=cronjob/aiops-predict
kubectl --kubeconfig "$KUBECONFIG" --context kind-aiops-m2-verify -n aiops create job scaler-$(date +%s) --from=cronjob/aiops-scaler
```

The scaler template omits `--apply` and `--write`; its service account can only
`get` Deployments in `sock-shop`. It computes and displays recommendations but
cannot scale workloads. Dashboard API and UI run as sidecars in one Pod so the
API's required loopback-only listener remains reachable by the UI's `/api` proxy.
The UI image is built with `VITE_API_MODE=live`.

Sock Shop is acquired from the upstream archived
[`microservices-demo/microservices-demo`](https://github.com/microservices-demo/microservices-demo)
repository at commit `9dff06fae4981921caec6a62393a6ebfce4b3e3f`. The bootstrap
downloads `deploy/kubernetes/complete-demo.yaml` by that immutable commit URL;
the pinned file contains the same Sock Shop services and image versions the
current local tuning expects. The repository is archived, so this pin is stable
but will not receive upstream fixes.

## Images and reapplication

`make platform-image` builds and Kind-loads all three images via
`cluster/platform-image.sh`. The Python and Dashboard API build contexts are the
repository root; their Dockerfiles are `Dockerfile` and
`aiops/dashboard/Dockerfile`. The UI context is `aiops/dashboard/ui` with its own
lockfile and `.dockerignore`. The root image explicitly copies all `aiops/`
modules (including the watcher), `migrations/`, and `experiment/schema.sql`.
The Dashboard API copies `aiops/` and the root Python requirements; the UI image
builds from its own locked npm context with `VITE_API_MODE=live`.

Python dependencies and their transitive runtime dependencies are exact-pinned
in `requirements.txt` for Python 3.11. Linux uses the upstream PyTorch CPU wheel;
macOS uses the matching PyPI release. The UI uses `npm ci` and its checked-in
`package-lock.json`. Root Python uses `python:3.11.18-slim-bookworm`; the API
uses Node `22.22.2-bookworm-slim` and the same Python base; the UI uses Node
`22.22.2-bookworm-slim` and Nginx `1.31.8-alpine3.24`.

The forecasting code has an optional Prophet backend, but it is not part of the
runtime dependency set: the default harmonic backend does not import Prophet.
Enable that path only after choosing and pinning a separately validated Prophet
version. FastAPI and Uvicorn were removed from the runtime requirements because
the dashboard API is Express and the Python bridge does not import either.

After each image build, `cluster/platform-image.sh` prints the local Docker image
ID before loading it into Kind. These IDs are the immutable identities for that
build and should be retained with the deployment record. The local tags are
`aiops:dev`, `aiops-dashboard-api:dev`, and `aiops-dashboard-ui:dev`; they are
not pushed. Python, Node and Nginx base references include the registry-verified
multi-platform index digests for their existing version tags. The indices list
both linux/arm64 and linux/amd64 manifests. This fixes the selected base image
content while retaining architecture selection.

`make deploy` renders/applies `deploy/platform/overlays/local` and applies
`deploy/platform/scaler-rbac.yaml`. It does not build images, bootstrap the
database, or install monitoring/Sock Shop. After Python/UI code changes, run
`make platform-image` before `make deploy`.

## Verification and recovery

```bash
kubectl --kubeconfig "$HOME/.kube/aiops-m2-verify.kubeconfig" --context kind-aiops-m2-verify config current-context
kubectl --kubeconfig "$HOME/.kube/aiops-m2-verify.kubeconfig" --context kind-aiops-m2-verify get nodes
kubectl --kubeconfig "$HOME/.kube/aiops-m2-verify.kubeconfig" --context kind-aiops-m2-verify -n aiops get statefulset,pods,service,deployment,cronjob
kubectl --kubeconfig "$HOME/.kube/aiops-m2-verify.kubeconfig" --context kind-aiops-m2-verify -n aiops get jobs
kubectl --kubeconfig "$HOME/.kube/aiops-m2-verify.kubeconfig" --context kind-aiops-m2-verify -n monitoring get pods,servicemonitors
```

Dashboard: `http://localhost:18080`; Grafana: `http://localhost:13300`;
Prometheus: `http://localhost:19090`.

If the database bootstrap Job fails, inspect that Job and its Pod logs before
retrying. The migration intentionally stops if duplicate inference keys already
exist or if a same-named constraint has an incompatible definition; inspect the
database and resolve the data condition deliberately rather than deleting rows.
If a PVC already exists, keep its database credentials aligned with the existing
Secret. After a failed image rollout, inspect Pod events and logs, rebuild/load
only the failing image, then reapply platform resources. Do not reset the Kind
cluster or remove PVCs as a routine recovery step.

## Reproducibility limits

This source recipe pins the kube-prometheus-stack and Chaos Mesh chart versions,
Sock Shop source commit `9dff06fae4981921caec6a62393a6ebfce4b3e3f`, Python
package versions, and Python/Node/Nginx base image index digests. Registry
manifests were inspected on 2026-11-16 with `docker buildx imagetools inspect`
and `docker manifest inspect --verbose`. Bootstrap converts every Sock Shop
image reference to the digest for the exact image in that pinned upstream
manifest. It also retains the existing arm64-compatible Redis, MongoDB and
RabbitMQ exporter overrides.

| Component reference | Registry digest | Published platforms |
|---|---|---|
| `weaveworksdemos/carts:0.4.8` | `sha256:434d2f5a6e0e8beef1f253fe96f45b8437a703125fc003434c5282ecf8969a4f` | linux/amd64 |
| `weaveworksdemos/catalogue:0.3.5` | `sha256:0147a65b7116569439eefb1a6dbed455fe022464ef70e0c3cab75bc4a226b39b` | linux/amd64 |
| `weaveworksdemos/catalogue-db:0.3.0` | `sha256:7ba74ec9adf88f6625b8d85d3323d1ee5232b39877e1590021ea485cf9457251` | linux/amd64 |
| `weaveworksdemos/front-end:0.3.12` | `sha256:26a2d9b6b291dee2dca32fca3f5bff6c2fa07bb5954359afcbc8001cc70eac71` | linux/amd64 |
| `weaveworksdemos/orders:0.4.7` | `sha256:b622e40e83433baf6374f15e076b53893f79958640fc6667dff597622eff03b9` | linux/amd64 |
| `weaveworksdemos/payment:0.4.3` | `sha256:5ab1c9877480a018d4dda10d6dfa382776e6bca9fc1c60bacbb80903fde8cfe0` | linux/amd64 |
| `weaveworksdemos/queue-master:0.3.1` | `sha256:6292d3095f4c7aeed8d863527f8ef6d7a75d3128f20fc61e57f398c100142712` | linux/amd64 |
| `rabbitmq:3.6.8-management` | `sha256:0297618bd60270f03665448b02b3b1110dfc51fae60a3c6804005169f0904dad` | linux/amd64 |
| `weaveworksdemos/shipping:0.4.8` | `sha256:983305c948fded487f4a4acdeab5f898e89d577b4bc1ca3de7750076469ccad4` | linux/amd64 |
| `weaveworksdemos/user:0.4.7` | `sha256:2ffccc332963c89e035fea52201012208bf62df43a55fe461ad6598a5c757ab7` | linux/amd64 |
| `weaveworksdemos/user-db:0.3.0` | `sha256:695bc22c11396c7ae747118c56e619f3b3295d9d4cbec999d30230b3f399a389` | linux/amd64 |
| `redis:alpine` override | `sha256:3811787313eba226a2ef38658c6ccb91cd5e110edc89c37767de373120a0e5a0` | linux/amd64, linux/arm/v6, linux/arm/v7, linux/arm64/v8, linux/386, linux/ppc64le, linux/riscv64, linux/s390x |
| `mongo:4.4` override | `sha256:4be76f674fc4b27859816811b8baa3c51830eb1dbf4ca81a51e26b79edd662ef` | linux/amd64, arm64/v8, windows/amd64 |
| `kbudde/rabbitmq-exporter` override | `sha256:12f27d6d84e6dbdd72c6bc2605e48af9910517394483c1dfa3230e49d3e32107` | linux/amd64, arm/v6, arm64, arm/v7 |
| `timescale/timescaledb:2.17.2-pg16` | `sha256:4e459e217f00cbb09920c34d245501e63427e6767a495de57ce76823ff280f12` | linux/386, linux/amd64, linux/arm/v6, linux/arm/v7, linux/arm64 |

The pinned Helm charts were rendered locally and their active images were
rechecked against registry manifests. `deploy/monitoring/kps-values.yaml` uses
the chart-supported `sha`/`digest` fields; `cluster/bootstrap.sh` uses the
Chaos Mesh chart's supported component-tag fields with OCI tag-and-digest
references. The Grafana Helm test hook is disabled because its chart version
does not expose a digest field and the hook is not part of the deployment.

| Rendered chart image | Registry digest | Published platforms |
|---|---|---|
| `grafana/grafana:13.3.0-distroless` | `sha256:540b8afb775bf34aefce417e4329039daa5d44b6f2fbda6881397b1b247ca7df` | linux/amd64, linux/arm64, linux/arm/v7 |
| `quay.io/kiwigrid/k8s-sidecar:2.14.3` | `sha256:52d311dcedd587421a236c4d6c621f05614c40a51386e955e0699dca97ec0880` | amd64, arm64, arm/v7, ppc64le, riscv64, s390x |
| `quay.io/prometheus-operator/prometheus-operator:v0.94.2` | `sha256:c7edf0379b7271ef1705dce258d2bb73820e299cc95559369e9f6fc3321639ec` | amd64, arm/v7, arm64, ppc64le, s390x |
| `ghcr.io/jkroepke/kube-webhook-certgen:1.11.1` | `sha256:8009b04f9873f7279b5adee37fdd03b6a9aa7b6751d4f69fde2683010e41cd1f` | amd64, arm64, ppc64le, riscv64, s390x |
| `quay.io/prometheus/node-exporter:v1.12.1-distroless` | `sha256:8c9bac11973b94b59be88d6e11fee4429aa743c8846cdc75d65b18db33f6a106` | amd64, arm64, arm/v7, ppc64le, riscv64, s390x |
| `registry.k8s.io/kube-state-metrics/kube-state-metrics:v2.20.0` | `sha256:42cfe3723a5f058171c627537fb57a3ea0f26e4380fa18555a95cb1a1b4cfc5b` | amd64, arm/v7, arm64/v8, ppc64le, s390x |
| `quay.io/prometheus/prometheus:v3.16.0-distroless` | `sha256:9764044e09eb2c9e1abdb12d0f0188d4efb7384b0262d3c080f0fc59045c89ba` | amd64, arm64, arm/v7, ppc64le, riscv64, s390x |
| `quay.io/prometheus-operator/prometheus-config-reloader:v0.94.2` | `sha256:a1897c67478bc23434534e91ad3855280771196b1daf17144db9dbcb655bef71` | verified registry manifest |
| `ghcr.io/chaos-mesh/chaos-daemon:v2.8.7` | `sha256:87d5d2091bc134b857dba1e391b4bd3148a670e05243fe75b2e944cda166a92e` | amd64, arm64 |
| `ghcr.io/chaos-mesh/chaos-dashboard:v2.8.7` | `sha256:7dfce19003e4f72e9cd48b453312c515b17262f18c08cdf0f67cfcaa1e2ac2fa` | amd64, arm64 |
| `ghcr.io/chaos-mesh/chaos-mesh:v2.8.7` | `sha256:b617afa786a654eb6ba3a947a40d9e20db2bae8f17ded71947d5744dceea2ae4` | amd64, arm64 |

The rendered monitoring and Chaos Mesh manifests now use `@sha256:` references
for every active chart image. The operator's generated Prometheus workload also
receives the pinned config-reloader image through its rendered argument. Thanos,
Alertmanager, CRD-upgrade and Grafana test images are disabled in this local
configuration and are not runtime dependencies.

The pinned Sock Shop application images publish only linux/amd64 manifests;
the existing Kind nodes report arm64. Current Sock Shop Pod image IDs match
the listed digests, confirming that the existing arm64 Kind runtime starts
these images; `catalogue-db` and RabbitMQ still have separate OOM failures.
A clean isolated deployment must verify that same runtime compatibility. No
image version was substituted. Local platform tags remain `aiops:dev`,
`aiops-dashboard-api:dev`, and `aiops-dashboard-ui:dev`; the build script
records each image ID. Dependency versions are pinned in `requirements.txt`,
`aiops/dashboard/package-lock.json`, and `aiops/dashboard/ui/package-lock.json`.

These source pins do not update the existing cluster. No clean-cluster image
build or deployment has been performed, so this is static reproducibility
preparation rather than proof of a fresh deployment.

## Isolated fresh deployment runbook

Do not run this procedure until Docker has enough memory for both the protected
`aiops` cluster and a second three-node Kind cluster, plus image build peak and
safety margin. At the Prompt 7 read-only measurement, Docker provided 11.67 GiB.
The protected cluster's three nodes used 6.869 GiB, leaving 4.801 GiB. A second
comparable cluster baseline would bring the total to 13.738 GiB, a 2.068 GiB
shortfall before build peak or safety margin. Build peak has not been measured,
so cluster creation and image builds remain blocked. Docker inventory showed
20.56 GB of images, 54.71 GB of volumes and 10.7 GB of build cache; none were
removed. The host had 16 GiB RAM and 308 GiB disk free.

The bootstrap accepts a cluster name and validates the active context before
every `kubectl` or deploying Helm operation. Use a separate kubeconfig file so
the existing `kind-aiops` context is not selected or overwritten:

```bash
cd /Users/sanmithvishesh/Documents/Capstone/code/aiops-platform
export CLUSTER=aiops-m2-verify
export KUBECONFIG="$HOME/.kube/aiops-m2-verify.kubeconfig"
mkdir -p "$(dirname "$KUBECONFIG")"
test ! -e "$KUBECONFIG" || { echo 'Refusing to overwrite the isolated kubeconfig'; exit 1; }
if kind get clusters | grep -qx "$CLUSTER"; then
  echo 'Refusing to reuse an existing cluster with this name'; exit 1
fi

# Create owner-only test credentials outside Git; use distinct, non-production values.
export TIMESCALE_SECRET_FILE="$HOME/.config/aiops-m2-verify/timescaledb.env"
mkdir -p "$(dirname "$TIMESCALE_SECRET_FILE")"
test ! -e "$TIMESCALE_SECRET_FILE" || { echo 'Refusing to overwrite the isolated Secret file'; exit 1; }
(umask 077; set -o noclobber; : > "$TIMESCALE_SECRET_FILE")
# Edit TIMESCALE_SECRET_FILE with POSTGRES_USER, POSTGRES_PASSWORD, and POSTGRES_DB.

# Builds and loads the three local images into aiops-m2-verify during bootstrap.
bash cluster/bootstrap.sh
```

The bootstrap sequence is: create the named cluster from the checked-in
three-node configuration; create the namespace and isolated Secret; build and
load `aiops:dev`, `aiops-dashboard-api:dev`, and `aiops-dashboard-ui:dev`; install
the version-pinned Prometheus and Chaos Mesh charts; apply the pinned Sock Shop
manifest and existing local tuning; deploy TimescaleDB and wait for readiness;
run the one-time schema/bootstrap Job; apply ServiceMonitors and platform
resources; then check dashboard readiness. Its `kube()` and `helm_checked()`
wrappers compare the current context with `kind-aiops-m2-verify` before every
deployment call and pass that context explicitly. If the check fails, stop; do
not switch to or target `kind-aiops`. The bootstrap invokes
`CLUSTER=aiops-m2-verify bash cluster/platform-image.sh`; that script builds the
three tags with the checked-in root/API/UI Dockerfiles, prints each image ID,
and loads each tag only into the named Kind cluster.

For recovery, keep the isolated kubeconfig selected and inspect only the
isolated context before taking action:

```bash
test "$(kubectl --kubeconfig "$KUBECONFIG" config current-context)" = kind-aiops-m2-verify
kubectl --kubeconfig "$KUBECONFIG" --context kind-aiops-m2-verify get nodes
kubectl --kubeconfig "$KUBECONFIG" --context kind-aiops-m2-verify -n aiops get pods,jobs,cronjobs
kubectl --kubeconfig "$KUBECONFIG" --context kind-aiops-m2-verify -n aiops describe pod POD_NAME
kubectl --kubeconfig "$KUBECONFIG" --context kind-aiops-m2-verify -n aiops logs job/JOB_NAME
```

Inspect failed Pod events/logs and retry only the failed step after identifying
its cause. Do not delete PVCs, inference rows or the cluster as routine recovery.
No cluster creation or deployment was performed while preparing this runbook.

## M3 ingestion observation (2026-11-16)

The following is a read-only observation of the existing `kind-aiops` environment
at 2026-11-16 04:45 UTC. The `aiops/ingest` CronJob was enabled with schedule
`*/5 * * * *` and `Forbid` concurrency. Its command was
`python -m aiops.ingestion.pipeline`, using `aiops:dev`. The latest scheduled Job,
`ingest-29913405`, completed in 5 seconds and logged 880 persisted rows, 1,804
duplicate keys skipped, and 636 missing/invalid/non-finite metrics skipped. Its
Pod used image ID
`docker.io/library/import-2026-11-15@sha256:613ef6c10bb24852c1c0bab4b0230c4f2f5357a92b3f4ceb43eadb1653a71c90`.

Prometheus showed all seven HTTP targets (`carts`, `catalogue`, `front-end`,
`orders`, `payment`, `shipping`, `user`) healthy. A read-only TimescaleDB query in
an explicit `READ ONLY` transaction found 124,302 ingestion rows, latest timestamp
2026-11-16 04:45 UTC, and zero duplicate groups under the inference key. Per-kind
row counts were CPU 24,407 (9 services), memory 25,641 (9), replicas 42,028 (14),
and p95/error-rate/RPS 10,742 each (4 services). The four request-metric services
were catalogue, front-end, payment and user. The remaining HTTP targets had CPU,
memory and replicas only.

The Prometheus request series had `job`, `route` and `status_code` labels. Observed
routes included `health` and `metrics`; no route filters were applied. Direct
loopback-only GETs to the existing `/metrics` endpoints for carts, orders and
shipping returned the `request_duration_seconds` HELP/TYPE declaration but no
`_bucket`, `_count` or `_sum` samples. Their `counter_status_200_metrics` and
`gauge_response_metrics` were scalar gauges without route/status labels, so they
cannot support the contracted p95/error-rate/RPS calculations. The target and
service scrape paths were healthy; label mismatch is not the cause. Whether the
histograms remain unobserved because of missing handler instrumentation or a lack
of recent application requests could not be distinguished without generating
traffic or inspecting the non-vendored service source. The pinned Sock Shop
manifest selects carts 0.4.8, orders 0.4.7 and shipping 0.4.8; their service
source is not present in this worktree. The minimum corrective change is in each
service's HTTP handler instrumentation: observe each request in a histogram with
route and status labels and expose its `_bucket`, `_count` and `_sum` series; keep
health and metrics routes included.

Read-only Prometheus range queries reproduced recent HTTP 422 failures in the
CPU query: duplicate `kube_pod_owner` series for the same `(namespace,pod)` had
different scrape `instance` labels, so the vector join was not one-to-one. The
failed scheduled Jobs were `ingest-29913370`, `ingest-29913375` and
`ingest-29913380`; the next three scheduled Jobs completed successfully. The
source now aggregates duplicate owner scrapes by `(namespace,pod,owner_name)` before
joining. The revised CPU and memory queries both passed against the exact failed
window and the current 15-minute window, each returning the same nine workloads.
No ingestion Job was manually run. The existing image has not been rebuilt with
this source correction, so later scheduled failures remain possible until a safe
image rebuild and deployment.

At a 2026-11-16 04:44 UTC follow-up, `catalogue-db` was still in
`CrashLoopBackOff` with 464 restarts; its last termination was `OOMKilled` / exit
137, request 512 MiB, limit 1 GiB. RabbitMQ's main container was in
`CrashLoopBackOff` with 463 restarts and the same termination reason and memory
request/limit; its exporter sidecar was Ready. Previous-container logs were
unavailable from containerd. OOM termination is confirmed; why each process
exceeded its limit is unresolved. These failures can degrade Sock Shop behavior,
but the exact impact on service-level traffic was not established. This snapshot
supersedes the historical 50,387-row / 2026-11-15 observation; historical results
should not be presented as current measurements.

## Final closure audit (2026-11-16)

Read-only checks against `kind-aiops` at 05:38 UTC reconfirmed three Ready
`arm64` nodes. The current `catalogue-db` and RabbitMQ Pods were still in
`CrashLoopBackOff`: 475 and 473 main-container restarts, respectively, with
last termination `OOMKilled` / exit 137. Both request 512 MiB and have a 1 GiB
limit. RabbitMQ's exporter sidecar was Ready and has no explicit resource limit;
it is not the container whose termination state is OOMKilled. The latest
container starts lasted about one to two seconds before OOM termination. The
Metrics API is unavailable, and filtered previous-container logs yielded no
diagnostic lines. OOM and startup-time failure are confirmed; the allocation
path that crosses the limit remains unresolved. Do not raise limits from this
evidence alone. Isolated diagnosis needs startup logs, per-container memory
series around startup, and effective database/broker memory configuration.
At the observation time, Kubernetes reported `MemoryPressure=False` on all three
nodes; the Metrics API was unavailable, so that current node condition cannot
exclude short historical pressure during the failed starts.

The `arm64` Kind nodes have enabled `qemu-x86_64` binfmt handlers. The current
`catalogue-db` image is `linux/amd64` and its Pod image ID matches the pinned
registry digest; RabbitMQ's current Pod image ID is also the pinned digest.
Both containers have started on these nodes, then failed with OOMKilled. This
confirms the emulation path executes their amd64 binaries, while not establishing
that every Sock Shop application image is healthy under emulation. The local
`aiops:dev` image is `linux/arm64`. An isolated retry may use the same arm64
Kind architecture with working QEMU x86-64 emulation, but must verify each
application Pod in that environment before claiming compatibility.

At this check, Docker had 11.67 GiB memory capacity. Kind node working sets were
1.424, 2.217, and 2.864 GiB (6.505 GiB total), leaving 5.165 GiB. A second
three-node cluster at the measured baseline would bring the minimum combined
working set to about 13.01 GiB, already 1.34 GiB above capacity before image
build peak, workloads, and safety margin. The minimum Docker capacity is
`13.01 GiB + measured sequential build peak + chosen safety margin`. Measuring
build peak on this host risks starving the protected cluster, so Prompt 5 must
remain blocked until a larger independent host or Docker allocation is
available. Host disk has 308 GiB free; Docker reports 20.56 GB of images,
54.7 GB of volumes, and 10.7 GB of build cache. Nothing was pruned.

The pinned upstream source could not be retrieved in this execution: DNS
resolution for `github.com` failed. No upstream service source, patch, or image
was changed. The previous live evidence still shows carts, orders, and shipping
without usable request histograms; adding instrumentation requires fetching and
testing those exact service sources at pinned commit
`9dff06fae4981921caec6a62393a6ebfce4b3e3f` in a network-enabled scratch
environment. Preserve that commit and apply a reviewed patch for bounded route
and status labels, including health and metrics handlers, before rebuilding the
Sock Shop images.

Source-level corrections from this audit are local only. Prediction label
windows now require every 15-second expected sample and finite, in-range p95 and
error-rate outcomes across the full horizon; missing metrics or cadence gaps no
longer become negative training examples. The dashboard re-reads its mounted
resource every 15 seconds without overlapping requests. Rebuild the platform
image after the Python prediction change and the dashboard UI image after the
UI polling change. Neither change has been deployed or validated at runtime.

The RCA runtime-topology requirement in `TECHNICAL_ARCHITECTURE.md` calls for
trace-derived edges, while current RCA uses a static Sock Shop graph and the
available Prometheus aggregates contain no caller/callee identity. There is no
trace ingestion source in the current pipeline from which to derive edges;
using the static graph must remain labeled as static until trace evidence is
connected. The dashboard's frozen Contract-E API also has no explainability or
scaler resource, so those outputs are not currently available as dedicated live
views. Adding them requires a Contract-E decision and corresponding API/UI
tests. The PRD calls the dashboard real-time but sets no refresh interval; the
UI currently uses the ingestion cadence (15 seconds) for mounted-resource
refreshes.

### M3 downstream contract decisions still required

These are implementation proposals, not changes to the frozen Contracts A--G.
They keep the existing modules honest about what static source validation can
and cannot establish.

**RCA runtime topology — BLOCKED on a trace source.** The repository has no
collector, exporter, trace store, or trace reader. A future approved trace path
must provide completed spans with at least `trace_id`, `span_id`,
`parent_span_id`, `service.name`, peer/target service identity (or an approved
equivalent), span kind, start/end timestamps, and status. The topology adapter
must reject malformed or incomplete spans, derive only observed caller-to-callee
edges, deduplicate and sort edges deterministically per bounded RCA window, and
pass that in-memory graph to the existing ranker. It must not persist a new
topology table: `TECHNICAL_ARCHITECTURE.md` deliberately excludes one. The
architecture owner must approve the collector/export destination, service-identity
mapping, trace retention sufficient for the RCA window, and the exact handoff
before implementation. Until then, `SERVICE_DEPENDENCIES` is a static fallback,
not runtime evidence.

**Forecast freshness — decision required.** The frozen forecast contract defines
15-second cadence and contiguous-history selection but no maximum observation
age. The current source therefore reports gaps and insufficient history but does
not label a contiguous yet old series as stale. An owner must define the maximum
age relative to run time and whether stale input is a refusal or a warning before
code may enforce one; no threshold is inferred here.

**Scaler cooldown across CLI processes — decision required.** The frozen decision
sets 30-second scale-up and 300-second scale-down durations but does not state
whether cooldown survives a new batch process. Current source deliberately labels
the state process-local and never implies cross-process protection. If durability
is required, the smallest compatible design is a per-service, namespace-scoped
Kubernetes Lease (or another explicitly approved existing control-plane store),
using resource-version guarded updates around an apply. That requires an owner
decision on the store, access scope, retention, and concurrent-writer semantics;
no database schema or new storage is introduced without it.

**Dashboard explainability and scaling resources — Contract-E decision required.**
Contract E freezes exactly six routes, so no endpoint is added here. If approved,
the backward-compatible proposal is `GET /api/explanations` for
`inference(module='explain', kind='attribution')` and `GET /api/scaling` for
`inference(module='scaler', kind='replicas_target')`. Both would use the existing
inclusive `?since=` semantics and return the unchanged Contract-A inference-row
shape, preserving attribution metadata (`target_module`, `incident_id`, `method`,
`attributions`) and scaling metadata (`current`, `reason`, `cooldown_s`,
`bounds`). API and UI views must be approved and tested together; mock fixtures
must remain isolated from live mode.

No image build, isolated cluster creation, database write, deployment, ingestion
Job, scaling action, or experiment was performed. Current live readiness,
instrumented request metrics, updated image behavior, downstream database
outputs, and dashboard-to-database consistency remain unverified.
