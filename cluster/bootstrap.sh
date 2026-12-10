#!/usr/bin/env bash
# Bring up the whole local testbed on kind. Does not delete or reset resources.
# Requires: docker, kind, kubectl, helm. Runs on your Mac (not in the assistant).
set -euo pipefail
cd "$(dirname "$0")/.."
CLUSTER="${CLUSTER:-aiops-m2-verify}"
# DISPOSABLE cluster allowlist. These are throwaway environments that may be
# created and deleted; every other name is refused, so the protected
# `kind-aiops` cluster can never be targeted by accident.
DISPOSABLE_CLUSTERS="${DISPOSABLE_CLUSTERS:-aiops-m2-verify aiops-validation-m1}"
if [[ " $DISPOSABLE_CLUSTERS " != *" $CLUSTER "* ]]; then
  echo "Refusing to bootstrap protected or non-verification cluster '$CLUSTER'" >&2
  echo "  disposable clusters are: $DISPOSABLE_CLUSTERS" >&2
  exit 1
fi
KUBE_CONTEXT="kind-${CLUSTER}"
SOCK_SHOP_REVISION=9dff06fae4981921caec6a62393a6ebfce4b3e3f
TIMESCALE_SECRET_FILE="${TIMESCALE_SECRET_FILE:-deploy/timescaledb/local-secrets.env}"
# Every disposable cluster needs its OWN kubeconfig file. The default path
# belongs to the m2-verify profile; any other cluster must have one exported
# explicitly, so two disposable clusters can never share a kubeconfig.
if [[ -z "${KUBECONFIG:-}" && "$CLUSTER" != "aiops-m2-verify" ]]; then
  echo "Refusing to bootstrap '$CLUSTER' without a dedicated kubeconfig." >&2
  echo "  export KUBECONFIG=\$HOME/.kube/${CLUSTER}.kubeconfig" >&2
  exit 1
fi
KUBECONFIG="${KUBECONFIG:-$HOME/.kube/aiops-m2-verify.kubeconfig}"
DEFAULT_KUBECONFIG="$HOME/.kube/config"
case "$KUBECONFIG" in
  *:*) echo "Refusing merged KUBECONFIG paths; use one dedicated file" >&2; exit 1 ;;
  /*) ;;
  *) KUBECONFIG="$PWD/$KUBECONFIG" ;;
esac
if [[ "$KUBECONFIG" == "$DEFAULT_KUBECONFIG" || \
      ( -e "$KUBECONFIG" && -e "$DEFAULT_KUBECONFIG" && "$KUBECONFIG" -ef "$DEFAULT_KUBECONFIG" ) ]]; then
  echo "Refusing shared default kubeconfig; use a dedicated kubeconfig for '$CLUSTER'" >&2
  exit 1
fi
export KUBECONFIG

# Resource-safe profile switches. Both default to OFF, so a plain
# `bash cluster/bootstrap.sh` still installs the full stack.
#   SKIP_CHAOS_MESH=1  omit Chaos Mesh (fault injection only; ~0.2 GiB)
#   SKIP_GRAFANA=1     omit Grafana from the monitoring chart (~0.6 GiB).
#                      Prometheus stays: it is the platform's metrics source
#                      of truth and is mandatory for acceptance.
SKIP_CHAOS_MESH="${SKIP_CHAOS_MESH:-0}"
SKIP_GRAFANA="${SKIP_GRAFANA:-0}"

kube() {
  local current_context
  current_context="$(kubectl config current-context 2>/dev/null || true)"
  if [[ "$current_context" != "$KUBE_CONTEXT" ]]; then
    echo "Refusing Kubernetes command: current context is '$current_context', expected '$KUBE_CONTEXT'" >&2
    return 1
  fi
  kubectl --context "$KUBE_CONTEXT" "$@"
}

helm_checked() {
  local current_context
  current_context="$(kubectl config current-context 2>/dev/null || true)"
  if [[ "$current_context" != "$KUBE_CONTEXT" ]]; then
    echo "Refusing Helm command: current context is '$current_context', expected '$KUBE_CONTEXT'" >&2
    return 1
  fi
  helm --kube-context "$KUBE_CONTEXT" "$@"
}

ensure_timescale_secret() {
  local keys
  if kube -n aiops get secret timescaledb >/dev/null 2>&1; then
    keys="$(kube -n aiops get secret timescaledb \
      -o go-template='{{range $key, $value := .data}}{{printf "%s\n" $key}}{{end}}')"
    for key in POSTGRES_USER POSTGRES_PASSWORD POSTGRES_DB; do
      if ! grep -Fxq "$key" <<<"$keys"; then
        echo "timescaledb Secret is missing required key: $key" >&2
        return 1
      fi
    done
    echo "   reusing existing aiops/timescaledb Secret (values not displayed)"
    return
  fi

  if [[ ! -f "$TIMESCALE_SECRET_FILE" ]]; then
    echo "Missing $TIMESCALE_SECRET_FILE. Create it with POSTGRES_USER, POSTGRES_PASSWORD, and POSTGRES_DB; values are not stored in Git." >&2
    return 1
  fi
  for key in POSTGRES_USER POSTGRES_PASSWORD POSTGRES_DB; do
    if ! grep -Eq "^${key}=.+$" "$TIMESCALE_SECRET_FILE"; then
      echo "$TIMESCALE_SECRET_FILE must define non-empty $key" >&2
      return 1
    fi
  done
  kube create secret generic timescaledb -n aiops \
    --from-env-file="$TIMESCALE_SECRET_FILE" --dry-run=client -o yaml \
    | kube apply -f -
}

echo "==> [1/8] kind cluster"
# Each disposable cluster has its own kind config, and the config's `name`
# must match the cluster name — kind refuses a mismatch, and a mismatch here
# would create the WRONG cluster.
case "$CLUSTER" in
  aiops-m2-verify)     KIND_CONFIG="cluster/kind-m2-verify-config.yaml" ;;
  aiops-validation-m1) KIND_CONFIG="cluster/kind-validation-m1-config.yaml" ;;
  *)                   KIND_CONFIG="${KIND_CONFIG:-}" ;;
esac
if [[ -z "$KIND_CONFIG" || ! -f "$KIND_CONFIG" ]]; then
  echo "Refusing: no kind config for cluster '$CLUSTER' (set KIND_CONFIG)" >&2
  exit 1
fi
if kind get clusters | grep -qx "$CLUSTER"; then
  if [[ ! -e "$KUBECONFIG" ]]; then
    mkdir -p "$(dirname "$KUBECONFIG")"
    kind export kubeconfig --name "$CLUSTER" --kubeconfig "$KUBECONFIG"
  fi
else
  if [[ -e "$KUBECONFIG" ]]; then
    echo "Refusing to overwrite existing kubeconfig: $KUBECONFIG" >&2
    exit 1
  fi
  mkdir -p "$(dirname "$KUBECONFIG")"
  kind create cluster --name "$CLUSTER" --config "$KIND_CONFIG" \
    --kubeconfig "$KUBECONFIG"
fi
current_context="$(kubectl --kubeconfig "$KUBECONFIG" config current-context 2>/dev/null || true)"
if [[ "$current_context" != "$KUBE_CONTEXT" ]]; then
  echo "Refusing Kubernetes context '$current_context'; expected '$KUBE_CONTEXT' from $KUBECONFIG" >&2
  exit 1
fi
kube cluster-info >/dev/null

echo "==> [2/8] namespace, external secret and non-secret configuration"
kube apply -f deploy/timescaledb/namespace.yaml
ensure_timescale_secret
kube -n aiops apply -f deploy/platform/base/aiops-config.yaml

echo "==> [3/8] build and load platform images"
CLUSTER="$CLUSTER" bash cluster/platform-image.sh

echo "==> [4/8] helm repositories and testbed dependencies"
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts >/dev/null 2>&1 || true
helm repo add chaos-mesh https://charts.chaos-mesh.org >/dev/null 2>&1 || true
helm repo update >/dev/null

echo "   kube-prometheus-stack (Prometheus + Grafana), pinned chart version 92.21.2"
MONITORING_VALUES=(--values deploy/monitoring/kps-values.yaml)
if [[ "$SKIP_GRAFANA" == "1" ]]; then
  echo "   (resource-safe profile: Grafana disabled, Prometheus only)"
  MONITORING_VALUES+=(--values deploy/monitoring/kps-values-nografana.yaml)
fi
helm_checked upgrade --install monitoring prometheus-community/kube-prometheus-stack \
  --version 92.21.2 \
  --namespace monitoring --create-namespace \
  "${MONITORING_VALUES[@]}" --wait --timeout 10m

echo "   Sock Shop"
kube apply -f "https://raw.githubusercontent.com/microservices-demo/microservices-demo/${SOCK_SHOP_REVISION}/deploy/kubernetes/complete-demo.yaml"
# The Sock Shop ServiceMonitor selects the named `http` service port. The upstream
# Services leave their application port unnamed, so name only the scrapeable app
# ports. The guard keeps a re-run idempotent: adding an existing JSON-patch path
# would fail and abort the whole bootstrap.
for service in carts catalogue front-end orders payment shipping user; do
  port_name="$(kube -n sock-shop get service "$service" -o jsonpath='{.spec.ports[0].name}')"
  if [[ -z "$port_name" ]]; then
    kube -n sock-shop patch service "$service" --type=json \
      -p='[{"op":"add","path":"/spec/ports/0/name","value":"http"}]'
  fi
done
# carts-db/orders-db ship as unpinned `mongo`; modern mongo refuses to start on the
# Docker-Desktop VM kernel (>=6.19, MongoDB SERVER-121912). Pin to 4.4 — pre-guard,
# arm64-native, and this test data is ephemeral so mongo durability is irrelevant.
kube -n sock-shop set image deploy/session-db session-db=redis@sha256:3811787313eba226a2ef38658c6ccb91cd5e110edc89c37767de373120a0e5a0
kube -n sock-shop set image deploy/carts-db carts-db=mongo:4.4@sha256:4be76f674fc4b27859816811b8baa3c51830eb1dbf4ca81a51e26b79edd662ef
kube -n sock-shop set image deploy/orders-db orders-db=mongo:4.4@sha256:4be76f674fc4b27859816811b8baa3c51830eb1dbf4ca81a51e26b79edd662ef
kube -n sock-shop set image deploy/rabbitmq rabbitmq-exporter=kbudde/rabbitmq-exporter@sha256:12f27d6d84e6dbdd72c6bc2605e48af9910517394483c1dfa3230e49d3e32107
# Pin the remaining immutable release tags to their verified registry manifests.
# These archived Sock Shop and RabbitMQ images are linux/amd64 only; the
# current arm64 Kind runtime runs these exact images, and a clean deployment
# must verify that same compatibility path.
kube -n sock-shop set image deploy/carts carts=weaveworksdemos/carts@sha256:434d2f5a6e0e8beef1f253fe96f45b8437a703125fc003434c5282ecf8969a4f
kube -n sock-shop set image deploy/catalogue catalogue=weaveworksdemos/catalogue@sha256:0147a65b7116569439eefb1a6dbed455fe022464ef70e0c3cab75bc4a226b39b
kube -n sock-shop set image deploy/catalogue-db catalogue-db=weaveworksdemos/catalogue-db@sha256:7ba74ec9adf88f6625b8d85d3323d1ee5232b39877e1590021ea485cf9457251
kube -n sock-shop set image deploy/front-end front-end=weaveworksdemos/front-end@sha256:26a2d9b6b291dee2dca32fca3f5bff6c2fa07bb5954359afcbc8001cc70eac71
kube -n sock-shop set image deploy/orders orders=weaveworksdemos/orders@sha256:b622e40e83433baf6374f15e076b53893f79958640fc6667dff597622eff03b9
kube -n sock-shop set image deploy/payment payment=weaveworksdemos/payment@sha256:5ab1c9877480a018d4dda10d6dfa382776e6bca9fc1c60bacbb80903fde8cfe0
kube -n sock-shop set image deploy/queue-master queue-master=weaveworksdemos/queue-master@sha256:6292d3095f4c7aeed8d863527f8ef6d7a75d3128f20fc61e57f398c100142712
kube -n sock-shop set image deploy/rabbitmq rabbitmq=rabbitmq@sha256:0297618bd60270f03665448b02b3b1110dfc51fae60a3c6804005169f0904dad
kube -n sock-shop set image deploy/shipping shipping=weaveworksdemos/shipping@sha256:983305c948fded487f4a4acdeab5f898e89d577b4bc1ca3de7750076469ccad4
kube -n sock-shop set image deploy/user user=weaveworksdemos/user@sha256:2ffccc332963c89e035fea52201012208bf62df43a55fe461ad6598a5c757ab7
kube -n sock-shop set image deploy/user-db user-db=weaveworksdemos/user-db@sha256:695bc22c11396c7ae747118c56e619f3b3295d9d4cbec999d30230b3f399a389
# The 1Gi limits below replaced earlier 512Mi limits after OOMKills. Current
# read-only checks still observe OOMKilled at 1Gi; this is not a verified fix.
kube -n sock-shop set resources deploy/catalogue-db --limits=memory=1Gi --requests=memory=512Mi
kube -n sock-shop set resources deploy/rabbitmq -c rabbitmq --limits=memory=1Gi --requests=memory=512Mi
# Scheduler capping to two was applied as a startup-memory mitigation hypothesis.
# RabbitMQ still OOMKills in the live cluster; the cause and efficacy remain unproven.
kube -n sock-shop set env deploy/rabbitmq -c rabbitmq RABBITMQ_SERVER_ADDITIONAL_ERL_ARGS="+S 2:2"
kube -n sock-shop rollout status deploy/front-end --timeout=5m || true

if [[ "$SKIP_CHAOS_MESH" == "1" ]]; then
  echo "   Chaos Mesh SKIPPED (resource-safe profile: fault injection is not used for M2/M3.1/M3.4 acceptance)"
else
  echo "   Chaos Mesh"
  # SEC-001: pin the verified release and apply the namespace-scope values in
  # cluster/chaos-mesh-values.yaml (clusterScoped=false, targetNamespace=sock-shop;
  # the unused DNSChaos DNS server is disabled).
  helm_checked upgrade --install chaos-mesh chaos-mesh/chaos-mesh \
    --version 2.8.7 \
    --namespace chaos-mesh --create-namespace \
    --values cluster/chaos-mesh-values.yaml \
    --set chaosDaemon.runtime=containerd \
    --set chaosDaemon.socketPath=/run/containerd/containerd.sock \
    --set controllerManager.image.tag=v2.8.7@sha256:b617afa786a654eb6ba3a947a40d9e20db2bae8f17ded71947d5744dceea2ae4 \
    --set chaosDaemon.image.tag=v2.8.7@sha256:87d5d2091bc134b857dba1e391b4bd3148a670e05243fe75b2e944cda166a92e \
    --set dashboard.image.tag=v2.8.7@sha256:7dfce19003e4f72e9cd48b453312c515b17262f18c08cdf0f67cfcaa1e2ac2fa \
    --wait --timeout 10m
fi

echo "==> [5/8] TimescaleDB and readiness"
kube apply -k deploy/timescaledb
kube -n aiops rollout status statefulset/timescaledb --timeout=5m

echo "==> [6/8] initialize schemas and apply inference migration"
kube -n aiops apply -f deploy/platform/base/database-bootstrap-cronjob.yaml
bootstrap_job="database-bootstrap-$(date +%s)"
kube -n aiops create job "$bootstrap_job" --from=cronjob/database-bootstrap
kube -n aiops wait --for=condition=complete "job/$bootstrap_job" --timeout=5m
kube -n aiops logs "job/$bootstrap_job"

echo "==> [7/8] apply monitoring discovery and platform templates"
kube apply -k deploy/monitoring        # ServiceMonitors for Sock Shop
kube apply -k deploy/platform/overlays/local
kube apply -f deploy/platform/scaler-rbac.yaml

echo "==> [8/8] readiness checks"
kube -n aiops rollout status deployment/dashboard --timeout=5m
kube -n aiops get deployment,service,cronjob

cat <<'EOF'

Testbed up. Reach it at:
  Dashboard   http://localhost:8080
  Grafana     http://localhost:3300   (admin / prom-operator)
  Prometheus  http://localhost:9090

Next:  make load      # generate traffic
       make chaos     # list/apply chaos experiments
       # create only the suspended CLI Jobs you intend to run; see deploy/platform/README.md
EOF
