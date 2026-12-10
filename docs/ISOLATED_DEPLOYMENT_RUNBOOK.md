# Isolated Deployment Runbook — M2, M3.1, M3.4, M3.6

**Status:** PREPARED, NOT EXECUTED. No cluster was created, no command in this
document has been run against a cluster. Every step below is written to be
executed by a human, in an authorized disposable environment.

**Do not run any of this against the protected `kind-aiops` cluster.** Every
command uses a dedicated kubeconfig and a named disposable cluster; the
repository's guards (`cluster/bootstrap.sh`, `Makefile`) refuse any other
target, and the runbook adds its own context check.

---

## 0. Preconditions and the authorization gate

### 0.1 What the target environment must provide

| Requirement | Minimum | Why |
|---|---|---|
| RAM | **16 GiB** | measured requirement ≈ 12–13.5 GiB (see `M3_ACCEPTANCE_MATRIX.md` → Deployment Environment Feasibility) |
| vCPU | 4 (8 recommended) | 3.4 cores of measured requests; the E2E load generator and the ML cronjobs compete for the rest |
| Disk | 50 GB free | Docker images 20.6 GB + volumes 55.1 GB + build cache 10.7 GB on the reference machine |
| Tools | `docker`, `kind`, `kubectl` (≥1.29, with built-in kustomize), `helm` ≥3.12, `python3` ≥3.11 | `cluster/preflight.sh` checks each one |
| Network | egress to `raw.githubusercontent.com`, `registry-1.docker.io`, `quay.io`, `ghcr.io`, `charts.prometheus-community.github.io`, `charts.chaos-mesh.org` | pinned manifests, images and Helm charts |
| Kernel | ≥5.x for the pinned `mongo:4.4` | the bootstrap pins mongo 4.4 for exactly this reason |

### 0.2 Authorization gate

Proceed only after the owner has named the environment. Record it here:

```
TARGET_ENVIRONMENT: <name>            # e.g. "vm-16g-eu-west" or "kind-local-2"
TARGET_CLUSTER_NAME: aiops-m2-verify  # the name cluster/bootstrap.sh will use
TARGET_KUBECONFIG: <path>             # a DEDICATED file, never ~/.kube/config
AUTHORIZED_BY: <name>
AUTHORIZED_AT: <timestamp>
```

The repository's own guards already enforce the important parts:

* `cluster/bootstrap.sh` refuses any cluster name other than `aiops-m2-verify`
* `cluster/bootstrap.sh` and `cluster/platform-image.sh` refuse a shared
  `~/.kube/config`
* `make deploy` refuses a kube context other than `kind-aiops-m2-verify`

### 0.3 Preflight (run this first, on the target)

```bash
cd /path/to/aiops-platform
bash cluster/preflight.sh --network
```

Expected: every line `PASS`, ending with `PREFLIGHT OK`. The preflight creates
nothing, mutates nothing and contacts no cluster; it only reads the
repository, renders the manifests, pulls the pinned Helm chart into a temp
directory and resolves the pinned image digests.

---

## 1. M2 — create the isolated environment and deploy the pinned stack

### 1.1 Create the cluster and install everything

```bash
export KUBECONFIG="$HOME/.kube/aiops-m2-verify.kubeconfig"   # dedicated file
unset KUBECONFIG 2>/dev/null || true
export KUBECONFIG="$HOME/.kube/aiops-m2-verify.kubeconfig"

# The TimescaleDB credentials are NOT in git. Create them on the target:
cat > deploy/timescaledb/local-secrets.env <<'EOF'
POSTGRES_USER=aiops
POSTGRES_PASSWORD=<choose-a-password>
POSTGRES_DB=aiops
EOF
chmod 600 deploy/timescaledb/local-secrets.env

# One command builds the cluster, the images, Sock Shop, monitoring,
# Chaos Mesh, TimescaleDB, the schemas and the platform manifests:
bash cluster/bootstrap.sh
```

`cluster/bootstrap.sh` is the canonical path and it is idempotent: it reuses an
existing cluster, an existing Secret and an existing schema.

### 1.2 Verify the pinned Sock Shop is the pinned revision

```bash
kubectl -n sock-shop get deploy -o custom-columns=\
NAME:.metadata.name,IMAGE:.spec.template.spec.containers[0].image
```

Every image must show `@sha256:` — no floating tag is permitted (the
preflight enforces this for the script too).

### 1.3 Verify service health

```bash
kubectl -n sock-shop get pods -o wide
kubectl -n sock-shop rollout status deploy/front-end --timeout=5m
kubectl -n sock-shop get endpoints front-end orders catalogue user payment shipping
```

Then, from inside the cluster (the Sock Shop has no external ingress in this
profile). The check reuses the already-loaded platform image, so it pulls
nothing extra:

```bash
for svc in front-end orders catalogue user payment shipping; do
  kubectl -n sock-shop run "health-$svc" --rm -i --restart=Never --image=aiops:dev -- \
    python -c "import urllib.request,sys; r=urllib.request.urlopen('http://$svc/health', timeout=5); print('$svc health=', r.status)"
done
```

Expected: `health= 200` for every service.

### 1.4 Verify metrics ingestion

```bash
# Prometheus must be scraping the Sock Shop (the ServiceMonitor patch in
# bootstrap.sh names the app ports):
kubectl -n monitoring get servicemonitor
kubectl -n monitoring port-forward svc/monitoring-kube-prometheus-prometheus 9090:9090 &
curl -s "http://127.0.0.1:9090/api/v1/query?query=up" | python3 -m json.tool | head -30

# The platform's own ingestion must write rows into TimescaleDB:
kubectl -n aiops create job ingest-verify-$(date +%s) --from=cronjob/ingest
kubectl -n aiops wait --for=condition=complete job/ingest-verify-$(date +%s) --timeout=5m
kubectl -n aiops logs job/ingest-verify-$(date +%s)
```

Evidence to record: the Prometheus `up` vector for the Sock Shop services and
the row count written by the ingest Job.

---

## 2. M3.1 — real traces into RCA

### 2.1 Deploy the trace backend

```bash
kubectl apply -k deploy/observability
kubectl -n jaeger rollout status deploy/jaeger-deployment --timeout=3m
kubectl -n jaeger get svc
```

The backend is Jaeger all-in-one: Zipkin receiver on 9411 (the pinned Sock
Shop images export Zipkin, not OTLP) and the query API on 16686.

### 2.2 Instrument the workloads that support it

```bash
bash deploy/observability/instrument-sockshop.sh          # dry run: prints only
bash deploy/observability/instrument-sockshop.sh --apply  # sets the ZIPKIN env
kubectl -n sock-shop get deploy catalogue payment user \
  -o custom-columns=NAME:.metadata.name,ZIPKIN:.spec.template.spec.containers[0].env[?(@.name=="ZIPKIN")].value
```

The script sets exactly the env var the pinned upstream revision uses
(`ZIPKIN=http://zipkin.jaeger.svc.cluster.local:9411/api/v1/spans`) with
`kubectl set env`, so the digest-pinned images are untouched.

`shipping` is deliberately NOT instrumented: the base manifest ships it with
`-Dspring.zipkin.enabled=false`, and enabling it needs a JAVA_OPTS change that
the upstream revision does not make and that has not been verified here.

### 2.3 Point the RCA lane at the backend

```bash
kubectl -n aiops patch configmap aiops-config --type merge -p \
  '{"data":{"RCA_TRACE_ENDPOINT":"http://jaeger-query.jaeger.svc.cluster.local","RCA_TRACE_SERVICES":"front-end"}}'
kubectl -n aiops get configmap aiops-config -o jsonpath='{.data.RCA_TRACE_ENDPOINT}'; echo
```

### 2.4 Generate real workload

```bash
# The load harness (k6) is rendered by the repository and pinned by digest:
python3 -m experiment.load --manifests stationary | kubectl apply -f -
kubectl -n aiops get job,pods -l app=load 2>/dev/null || kubectl -n aiops get job
kubectl -n aiops logs job/load-stationary --tail=20
```

### 2.5 Verify real spans exist in Jaeger

```bash
kubectl -n jaeger port-forward svc/jaeger-query 16686:16686 &
curl -s "http://127.0.0.1:16686/api/traces?service=front-end&lookback=1h&limit=5" \
  | python3 -c "import json,sys; d=json.load(sys.stdin); print('traces:', len(d.get('data') or [])); [print(' ', t['traceID'], len(t['spans']), 'spans') for t in (d.get('data') or [])]"
```

**Acceptance:** at least one trace with at least two spans, from the
instrumented services.

### 2.6 Run RCA and verify the graph is trace-derived

```bash
kubectl -n aiops create job rca-m31-$(date +%s) --from=cronjob/aiops-rca
kubectl -n aiops logs job/rca-m31-$(date +%s)
```

**Acceptance — the log must contain:**

```
RCA graph source: trace (trace_derived:jaeger, edges=<n>, spans=<n>, traces=<n>)
```

A `static` result here means the trace path is not working: check the env var,
the instrumentation and the Jaeger query.

### 2.7 Verify the provenance in the persisted rows

```bash
kubectl -n aiops exec deploy/timescaledb-0 -- \
  psql -U aiops -d aiops -c \
  "SELECT ts, service, value, meta->>'graph_source' AS graph_source, meta->'graph_edges' AS edges
   FROM inference WHERE module='rca' ORDER BY ts DESC LIMIT 5;"
```

**Acceptance:** `graph_source = trace` and the edges are the trace-derived
pairs (e.g. `front-end -> orders`), not the static Sock Shop list.

### 2.8 Verify the ranking actually used the trace graph

```bash
kubectl -n aiops exec deploy/timescaledb-0 -- \
  psql -U aiops -d aiops -c \
  "SELECT ts, service, value, meta->>'score' AS score, meta->>'incident_id' AS incident
   FROM inference WHERE module='rca' AND kind='culprit_rank'
     AND ts > now() - interval '15 minutes' ORDER BY ts DESC, value LIMIT 20;"
```

**Acceptance:** ranks are present for the flagged timestamps and the score
propagation follows the trace edges.

---

## 3. M3.4 — Lease persistence and recovery

### 3.1 Grant the opt-in RBAC

```bash
kubectl apply -f deploy/platform/scaler-apply-rbac.yaml
kubectl auth can-i --as=system:serviceaccount:aiops:aiops-scaler \
  get deployments -n sock-shop
kubectl auth can-i --as=system:serviceaccount:aiops:aiops-scaler \
  patch deployments/scale -n sock-shop
kubectl auth can-i --as=system:serviceaccount:aiops:aiops-scaler \
  get leases -n sock-shop
kubectl auth can-i --as=system:serviceaccount:aiops:aiops-scaler \
  patch leases -n sock-shop
```

**Acceptance:** `get deployments` = yes, `patch deployments/scale` = yes,
`get/patch leases` = yes, and `delete leases` = **no** (the Role grants no
delete verb).

### 3.2 Execute ONE authorized scaling cycle

The scaler CronJob is suspended and its command has no `--apply`. Create a
one-off Job from it with the apply flags added — the dry-run default is
preserved everywhere else:

```bash
STAMP=$(date +%s)
kubectl -n aiops create job "scaler-accept-$STAMP" --from=cronjob/aiops-scaler \
  --dry-run=client -o yaml > /tmp/scaler-apply-job.yaml
python3 - <<'PY'
import yaml
doc = yaml.safe_load(open('/tmp/scaler-apply-job.yaml'))
container = doc['spec']['template']['spec']['containers'][0]
container['command'] = ["python", "-m", "aiops.scaling", "--from-db", "--apply", "--use-lease"]
container['args'] = []
with open('/tmp/scaler-apply-job.yaml', 'w') as fh:
    yaml.safe_dump(doc, fh, sort_keys=False)
PY
kubectl apply -f /tmp/scaler-apply-job.yaml
kubectl -n aiops wait --for=condition=complete "job/scaler-accept-$STAMP" --timeout=10m
kubectl -n aiops logs "job/scaler-accept-$STAMP"
```

**Acceptance:** the log shows a proposed target and, if the cluster was scaled,
`applied`. If the freshness gate rejects the window (the M3.3 policy), the log
shows `freshness_rejected: …` and NO scale happened — that is a correct
outcome, not a failure; rerun after the ingest Job has written fresh rows.

### 3.3 Verify the persisted `pending_action` marker

The marker is written BEFORE the scale and cleared to `completed_action` AFTER
it, so a successful cycle ends with `completed_action`:

```bash
kubectl -n sock-shop get lease scaler-cooldown-front-end \
  -o jsonpath='{.metadata.annotations.aiops\.cooldown\.state}' | python3 -m json.tool
```

**Acceptance:** the JSON contains `"action_status": "completed_action"` (or
`"pending_action"` if the process died mid-cycle — which is the recovery case
below).

### 3.4 Verify a restart blocks the next apply

Simulate the crash: write the in-flight marker by hand, then start a NEW
controller instance (a new Job = a new process) against the same Lease:

```bash
kubectl -n sock-shop patch lease scaler-cooldown-front-end --type=json -p \
  '[{"op":"replace","path":"/metadata/annotations/aiops.cooldown.state",
     "value":"{\"last_scale_ts\": null, \"last_replicas\": 2, \"last_direction\": null, \"service\": \"front-end\", \"version\": \"1.0\", \"action_status\": \"pending_action\"}"}]'

# A new controller process must now REFUSE to scale:
STAMP=$(date +%s)
kubectl -n aiops create job "scaler-recovery-$STAMP" --from=cronjob/aiops-scaler \
  --dry-run=client -o yaml > /tmp/scaler-recovery-job.yaml
python3 - <<'PY'
import yaml
doc = yaml.safe_load(open('/tmp/scaler-recovery-job.yaml'))
container = doc['spec']['template']['spec']['containers'][0]
container['command'] = ["python", "-m", "aiops.scaling", "--from-db", "--apply", "--use-lease"]
container['args'] = []
with open('/tmp/scaler-recovery-job.yaml', 'w') as fh:
    yaml.safe_dump(doc, fh, sort_keys=False)
PY
kubectl apply -f /tmp/scaler-recovery-job.yaml
kubectl -n aiops logs "job/scaler-recovery-$STAMP"
kubectl -n sock-shop get deploy front-end -o jsonpath='{.spec.replicas}'; echo
```

**Acceptance:** the log contains an error mentioning `recovery` /
`BLOCKED`, and the replica count is UNCHANGED. A blocked apply must make no
scaling API call at all.

### 3.5 Verify the same for a malformed Lease

```bash
kubectl -n sock-shop patch lease scaler-cooldown-front-end --type=json -p \
  '[{"op":"replace","path":"/metadata/annotations/aiops.cooldown.state","value":"{ this is not json"}]'
# start the same one-off Job again -> it must refuse to scale
```

**Acceptance:** the run is blocked and the replica count is unchanged. A
corrupt annotation is a read FAILURE, never "no cooldown".

### 3.6 Verify a successful recovery

```bash
# The operator reconciles the ambiguity: the action is known-good, so the
# marker is cleared and the state is rewritten as completed.
kubectl -n sock-shop patch lease scaler-cooldown-front-end --type=json -p \
  '[{"op":"replace","path":"/metadata/annotations/aiops.cooldown.state",
     "value":"{\"last_scale_ts\": null, \"last_replicas\": 2, \"last_direction\": null, \"service\": \"front-end\", \"version\": \"1.0\", \"action_status\": \"completed_action\"}"}]'

# Now a new controller may scale again:
# (same Job template as 3.4)
```

**Acceptance:** the run proceeds, and the Lease ends with
`"action_status": "completed_action"`.

### 3.7 Remove the opt-in RBAC afterwards

```bash
kubectl delete -f deploy/platform/scaler-apply-rbac.yaml
kubectl auth can-i --as=system:serviceaccount:aiops:aiops-scaler \
  patch deployments/scale -n sock-shop   # must now be "no"
```

---

## 4. M3.6 — the connected end-to-end workflow

### 4.1 Drive the pipeline in order

Every workflow CronJob is suspended by design; create a Job from each one, in
dependency order, and wait for each to complete before starting the next.

```bash
run_job() {  # $1 = cronjob name, $2 = label
  local stamp; stamp=$(date +%s)
  kubectl -n aiops create job "$1-$2-$stamp" --from="cronjob/$1"
  kubectl -n aiops wait --for=condition=complete "job/$1-$2-$stamp" --timeout=15m
  kubectl -n aiops logs "job/$1-$2-$stamp"
}

run_job ingest            ingest        # already scheduled every 5 minutes
run_job aiops-detect      detect
run_job aiops-rca         rca
run_job aiops-forecast    forecast
run_job aiops-predict     predict
run_job aiops-scaler      scaler-dryrun # dry run: no --apply, no scale
```

### 4.2 Verify each stage

```bash
kubectl -n aiops exec deploy/timescaledb-0 -- psql -U aiops -d aiops -c "
SELECT module, kind, count(*) AS rows, max(ts) AS newest
FROM inference
WHERE ts > now() - interval '30 minutes'
GROUP BY module, kind ORDER BY module, kind;"
```

**Acceptance — one row per stage, all within the last 30 minutes:**

| Stage | module | kind | Evidence |
|---|---|---|---|
| Ingestion | `ingest` | `rps` (and the other KINDS) | rows exist |
| Detection | `detect` | `anomaly_score`, `anomaly_flag` | rows exist |
| RCA | `rca` | `culprit_rank` | rows exist AND `meta->>'graph_source'` = `trace` (M3.1) |
| Forecast | `forecast` | `forecast_p95` (+ `_snaive`, `_tree`) | rows exist |
| Prediction | `predict` | `breach_prob` | rows exist |
| Scaling (dry run) | `scaler` | `replicas_target` | rows exist only with `--write` |

### 4.3 Verify the dashboard

```bash
kubectl -n aiops get pods -l app.kubernetes.io/name=dashboard
kubectl -n aiops port-forward svc/dashboard 8080:80 &
for r in anomalies rca forecasts predictions remediations experiments; do
  printf '%-13s ' "$r"
  curl -s -o /tmp/d.json -w 'http=%{http_code} ' "http://127.0.0.1:8080/api/$r"
  python3 -c "import json;d=json.load(open('/tmp/d.json'));i=d if isinstance(d,list) else d.get('items',[]);print('items=',len(i))"
done
```

**Acceptance:** all six Contract-E resources answer `http=200` with a
non-zero item count for anomalies, rca, forecasts and experiments.

### 4.4 Capture the evidence bundle

```bash
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
mkdir -p "evidence/$STAMP"
kubectl get pods -A -o wide                     > "evidence/$STAMP/pods.txt"
kubectl get deploy -n sock-shop -o yaml         > "evidence/$STAMP/sockshop-deployments.yaml"
kubectl -n sock-shop get lease scaler-cooldown-front-end -o yaml \
                                               > "evidence/$STAMP/lease.yaml"
kubectl -n aiops exec deploy/timescaledb-0 -- psql -U aiops -d aiops -c "
SELECT module, kind, service, ts, value, meta FROM inference
WHERE ts > now() - interval '30 minutes' ORDER BY ts;" \
                                               > "evidence/$STAMP/inference.csv"
kubectl -n aiops logs -l app=detect --tail=200 > "evidence/$STAMP/detect.log" 2>/dev/null || true
kubectl -n jaeger port-forward svc/jaeger-query 16686:16686 &
sleep 2
curl -s "http://127.0.0.1:16686/api/traces?service=front-end&lookback=1h&limit=20" \
                                               > "evidence/$STAMP/jaeger-traces.json"
date -u                                            > "evidence/$STAMP/captured-at.txt"
```

Record, next to the bundle: the cluster name, the kubeconfig path, the
`kind get clusters` output and the git HEAD of the deployed tree.

---

## 5. Teardown

```bash
kubectl delete -f deploy/platform/scaler-apply-rbac.yaml
kind delete cluster --name aiops-m2-verify       # `make down` does the same
rm -f "$HOME/.kube/aiops-m2-verify.kubeconfig"
```

The protected `kind-aiops` cluster is never touched by any of the above.

---

## 6. Evidence table (fill in during the run)

| Check | Command | Expected | Observed | UTC timestamp |
|---|---|---|---|---|
| M2 Sock Shop images pinned | §1.2 | all `@sha256:` | | |
| M2 services healthy | §1.3 | all `/health` 200 | | |
| M2 metrics ingested | §1.4 | Prometheus `up` + ingest rows | | |
| M3.1 spans in Jaeger | §2.5 | ≥1 trace, ≥2 spans | | |
| M3.1 RCA graph source | §2.6 | `RCA graph source: trace` | | |
| M3.1 row provenance | §2.7 | `graph_source = trace` | | |
| M3.4 RBAC granted | §3.1 | yes/yes/yes, delete = no | | |
| M3.4 apply cycle | §3.2 | target computed, marker persisted | | |
| M3.4 marker state | §3.3 | `completed_action` | | |
| M3.4 restart blocks | §3.4 | blocked, replicas unchanged | | |
| M3.4 malformed blocks | §3.5 | blocked, replicas unchanged | | |
| M3.4 recovery succeeds | §3.6 | `completed_action` | | |
| M3.6 stage rows | §4.2 | one row per stage | | |
| M3.6 dashboard | §4.3 | 6 × http 200 | | |
