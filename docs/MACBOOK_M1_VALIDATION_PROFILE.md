# MacBook Pro M1 Pro — Isolated Validation Profile

**Status:** PREPARED. No cluster has been created. Every command below is
written to be run by a human AFTER explicit authorization.

Target host: Apple M1 Pro (arm64), 16.00 GiB physical RAM, 311 GiB free disk,
Docker Desktop VM capped at **11.67 GiB** (aarch64).

---

## 1. The memory problem, stated plainly

Measured on this host (read-only, `crictl stats` inside the protected nodes):

| Consumer | Measured |
|---|---|
| Docker Desktop VM total | **11.67 GiB** |
| protected `kind-aiops` — control-plane | 1.63 GiB |
| protected `kind-aiops` — worker | 2.41 GiB |
| protected `kind-aiops` — worker2 | 3.24 GiB |
| **protected cluster total** | **7.28 GiB** |
| **free in the VM** | **4.39 GiB** |

Host swap: **6.00 GiB total, 5.24 GiB already in use**, ~64 MB of free pages.
The host is already memory-starved; adding a second cluster inside the same
11.67 GiB VM is not possible without freeing the protected cluster's share.

Required for the validation profile (measured, not estimated):

| Component | Memory | Mandatory? |
|---|---|---|
| kind control-plane baseline (apiserver, etcd, scheduler, CM, proxy, CNI, coredns, provisioner) | 1.42 GiB | yes |
| Sock Shop, 13 pinned workloads (amd64 under emulation) | 3.08 GiB | **yes — M2 + M3.1** |
| Prometheus + operator + exporters (no Grafana) | 0.90 GiB | **yes — M2** |
| TimescaleDB | 0.49 GiB | **yes — every module** |
| platform CronJob pod (one at a time, torch ML stack) | 0.3–1.0 GiB | yes, sequential |
| Jaeger all-in-one | 0.15 GiB | yes — M3.1 |
| k6 load Job | 0.10 GiB | yes — M3.1/M3.6 |
| **steady state** | **≈ 6.2 GiB** | |
| **peak (one ML job)** | **≈ 7.2 GiB** | |

**6.2 GiB steady does not fit in the 4.39 GiB that is free inside the VM while
the protected cluster runs.** One of the following must be authorized:

| Option | Effect | Requires |
|---|---|---|
| **A (recommended)** — park the protected cluster's node containers for the validation window (`docker stop aiops-control-plane aiops-worker aiops-worker2`), run the validation, then `docker start` them | frees 7.28 GiB → the profile fits with ~4.4 GiB of headroom; no object, no etcd, no manifest of the protected cluster is touched | **explicit authorization**: it is a stop/restart of the protected cluster's runtime, which rule 1 currently forbids |
| **B** — raise Docker Desktop's memory to 14 GiB and keep the protected cluster running | 14 − 7.28 = 6.7 GiB for the validation cluster: steady 6.2 GiB fits, the 7.2 GiB ML peak does not | the user changes Docker Desktop's resource setting (Stage 1 forbids *me* changing it) |
| **C** — reduce the profile further (drop part of Sock Shop) | would fit, but **weakens M2** ("deploy the pinned Sock Shop") | **rejected — acceptance criteria must not be weakened** |

The plan below assumes **Option A** and states the parking steps explicitly so
they are never done by accident.

---

## 2. Isolation design

| Property | Value | Enforced by |
|---|---|---|
| Cluster name | `aiops-validation-m1` | disposable allowlist in `bootstrap.sh`, `platform-image.sh`, `Makefile` |
| Kind config | `cluster/kind-validation-m1-config.yaml` (1 control-plane + 1 worker) | new file |
| Kubeconfig | `$HOME/.kube/aiops-validation-m1.kubeconfig` (dedicated; `~/.kube/config` never written) | bootstrap refuses a shared kubeconfig; a disposable cluster without its own kubeconfig is refused |
| Context | `kind-aiops-validation-m1` | every command pins `--kubeconfig` AND `--context` |
| Host ports | dashboard 18081, Prometheus 19091 | deliberately different from the protected cluster (8080/3300/9090) and from the m2-verify profile (18080/13300/19090) |
| Protected cluster | `kind-aiops` | never named in the allowlist; `aiops` and `kind-aiops` are refused by every guard |

---

## 3. Stage A — prepare (safe, no cluster)

```bash
cd /path/to/aiops-platform

# The dedicated kubeconfig path. Exported for every later command.
export KUBECONFIG="$HOME/.kube/aiops-validation-m1.kubeconfig"

# Offline preflight — creates nothing.
bash cluster/preflight.sh --network
```

## 4. Stage B — park the protected cluster (NEEDS AUTHORIZATION, Option A)

```bash
# STOP only. No delete, no manifest change, no etcd change.
docker stop aiops-control-plane aiops-worker aiops-worker2
docker ps --format '{{.Names}}\t{{.Status}}' | grep '^aiops-'
# expect: aiops-control-plane / aiops-worker / aiops-worker2  -> Exited

# Free memory check
docker stats --no-stream --format '{{.Name}}\t{{.MemUsage}}' | grep -E 'aiops|kind'
```

Restart it afterwards (also needs authorization):

```bash
docker start aiops-control-plane aiops-worker aiops-worker2
kubectl --context kind-aiops get nodes     # the protected cluster is back
```

## 5. Stage C — create the isolated cluster (NEEDS AUTHORIZATION)

```bash
export KUBECONFIG="$HOME/.kube/aiops-validation-m1.kubeconfig"

kind create cluster \
  --name aiops-validation-m1 \
  --config cluster/kind-validation-m1-config.yaml \
  --kubeconfig "$KUBECONFIG"
```

Verify — every command pins the kubeconfig AND the context:

```bash
kubectl --kubeconfig "$KUBECONFIG" config get-contexts
kubectl --kubeconfig "$KUBECONFIG" --context kind-aiops-validation-m1 get nodes -o wide
kubectl --kubeconfig "$KUBECONFIG" --context kind-aiops-validation-m1 \
  get nodes -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{.status.nodeInfo.architecture}{"\t"}{.status.nodeInfo.kubeletVersion}{"\n"}{end}'
```

Confirm the isolation invariants:

```bash
# (a) the protected cluster is NOT reachable from the dedicated kubeconfig
kubectl --kubeconfig "$KUBECONFIG" config get-contexts        # only kind-aiops-validation-m1
# (b) the shared kubeconfig still points at the protected cluster, untouched
kubectl config get-contexts                                    # CURRENT = kind-aiops
# (c) both clusters' containers are distinct
docker ps --format '{{.Names}}\t{{.Image}}' | grep kindest/node
# (d) the shared kubeconfig file was not modified
ls -l ~/.kube/config
```

## 6. Stage D — install the resource-safe stack (NEEDS AUTHORIZATION)

```bash
export KUBECONFIG="$HOME/.kube/aiops-validation-m1.kubeconfig"

# Resource-safe profile: no Chaos Mesh, no Grafana. Prometheus stays.
SKIP_CHAOS_MESH=1 SKIP_GRAFANA=1 CLUSTER=aiops-validation-m1 \
  bash cluster/bootstrap.sh
```

The script installs, in order: the cluster (already created → reused), the
namespace + Secret + ConfigMap, the platform images, kube-prometheus-stack
(Prometheus only), the pinned Sock Shop, TimescaleDB, the schema bootstrap
Job, the ServiceMonitors, the platform manifests and the read-only scaler
RBAC.

## 7. Stage E — memory-safe acceptance sequence

**One thing at a time.** Never run the k6 load and an ML CronJob together, and
never run two ML CronJobs together.

| Step | Command | Concurrent load | Peak added |
|---|---|---|---|
| E0 baseline | `docker stats --no-stream` | — | — |
| E1 M2 health | the §1.3 checks of the runbook | none | ~0 |
| E2 M2 metrics | one ingest Job, then a Prometheus query | none | +0.3 GiB |
| E3 M3.1 backend | `kubectl apply -k deploy/observability` + instrument | none | +0.15 GiB |
| E4 M3.1 spans | k6 load Job **alone** (wait for it to finish) | k6 only | +0.1 GiB |
| E5 M3.1 RCA | the RCA Job **after** the load Job completed | none | +0.3 GiB |
| E6 M3.4 lease | RBAC + one `--apply --use-lease` Job | none | +0.3 GiB |
| E7 M3.6 pipeline | detect → rca → forecast → predict → scaler(dry-run), **one Job at a time** | none | +0.3–1.0 GiB |
| E8 M3.6 dashboard | the six Contract-E resources | none | ~0 |

Between steps, watch the headroom:

```bash
docker stats --no-stream --format '{{.Name}}\t{{.MemUsage}}' | grep aiops-validation
```

If the VM approaches its limit, stop the load Job first
(`kubectl --kubeconfig "$KUBECONFIG" delete job <load-job>`), then the ML Job.

## 8. What is optional and what is not

**Optional in this profile (each is justified, none weakens acceptance):**

| Component | Saving | Why it is optional |
|---|---|---|
| Chaos Mesh 2.8.7 | 0.17 GiB | it exists only to inject faults; the M2/M3.1/M3.4 acceptance criteria do not use it, and live chaos runs are excluded by the safety rules |
| Grafana | 0.57 GiB | a UI over the same Prometheus data; the platform reads Prometheus's API (`PROM_URL`), and M2 acceptance verifies scraping, not the dashboard |
| the second worker node | ≈ 1.3 GiB | the profile is single-worker by design; nothing in the acceptance criteria needs a second node |

**Mandatory (removing any of these would weaken acceptance):**

| Component | Needed for |
|---|---|
| the full pinned Sock Shop (13 workloads, digest-pinned) | M2 deployment + health; M3.1 spans come from these workloads |
| Prometheus (kube-prometheus-stack 92.21.2) | M2 metrics ingestion; every module's feature set |
| TimescaleDB + the schema bootstrap Job | the platform's data store for every module |
| the platform images (`aiops:dev`, dashboard api/ui) | every workflow CronJob, the dashboard |
| Jaeger | M3.1 — the trace backend the pinned workloads export to |
| the k6 load Job | real traffic: M3.1 spans and M3.6 workload |
| the opt-in scaler RBAC | M3.4 (applied only during that stage) |

## 9. Teardown

```bash
export KUBECONFIG="$HOME/.kube/aiops-validation-m1.kubeconfig"
kubectl delete -f deploy/platform/scaler-apply-rbac.yaml     # if applied
make down CLUSTER=aiops-validation-m1                          # guard allows it
rm -f "$KUBECONFIG"
# then, if Option A was used:
docker start aiops-control-plane aiops-worker aiops-worker2
```

---

## 10. Evidence table

Fill in during the run; every row needs a UTC timestamp and the command used.

| Check | Expected | Observed | UTC |
|---|---|---|---|
| cluster name / context | `aiops-validation-m1` / `kind-aiops-validation-m1` | | |
| node count / architecture | 2 nodes, `arm64` | | |
| protected cluster untouched | `kind-aiops` still in `~/.kube/config`, still Ready | | |
| M2 Sock Shop images pinned | all `@sha256:` | | |
| M2 health | 200 for all services | | |
| M2 metrics | Prometheus `up` + ingest rows | | |
| M3.1 spans | ≥1 trace, ≥2 spans | | |
| M3.1 RCA | `RCA graph source: trace` | | |
| M3.1 provenance | `meta->>'graph_source' = trace` | | |
| M3.4 RBAC | get/patch yes, delete no | | |
| M3.4 marker | `pending_action` then `completed_action` | | |
| M3.4 restart blocks | blocked, replicas unchanged | | |
| M3.6 stages | one row per module | | |
| M3.6 dashboard | 6 × http 200 | | |
| peak VM memory | < 11.67 GiB | | |
