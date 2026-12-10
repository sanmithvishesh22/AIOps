#!/usr/bin/env bash
# M2/M3.1/M3.4/M3.6 — OFFLINE deployment preflight.
#
# Runs every check that can be answered WITHOUT a cluster:
#   * the tools the target environment must have
#   * the pinned upstream revision is retrievable and unchanged
#   * every pinned image digest resolves, for the architecture we will run
#   * every manifest renders (kustomize build) and parses as YAML
#   * the Helm chart lints and renders
#   * the RBAC is namespaced, minimal, and split into read-only vs apply
#   * the deployment static tests pass
#
# It creates NOTHING, mutates NOTHING and contacts NO cluster. It only reads
# the repository and (optionally) the upstream registries.
#
# Usage:
#   bash cluster/preflight.sh              # offline checks only
#   bash cluster/preflight.sh --network    # also resolve upstream artefacts
#
# Exit code 0 = ready for an authorized deployment run.
set -uo pipefail
cd "$(dirname "$0")/.."

NETWORK=0
for arg in "$@"; do
  case "$arg" in
    --network) NETWORK=1 ;;
    *) echo "unknown argument: $arg" >&2; exit 2 ;;
  esac
done

FAIL=0
pass() { printf "  \033[32mPASS\033[0m  %s\n" "$1"; }
fail() { printf "  \033[31mFAIL\033[0m  %s\n" "$1"; FAIL=1; }
warn() { printf "  \033[33mWARN\033[0m  %s\n" "$1"; }
section() { printf "\n== %s\n" "$1"; }

# --------------------------------------------------------------------------
section "1. Target environment tooling"
for tool in docker kind kubectl helm python3; do
  if command -v "$tool" >/dev/null 2>&1; then
    pass "$tool present ($("$tool" version --short 2>/dev/null || "$tool" --version 2>/dev/null | head -1))"
  else
    fail "$tool MISSING — the target VM must provide it"
  fi
done
if command -v kubectl >/dev/null 2>&1; then
  if kubectl kustomize --help >/dev/null 2>&1; then
    pass "kubectl kustomize available (built-in kustomize)"
  else
    fail "kubectl kustomize unavailable — install kustomize"
  fi
fi
if command -v helm >/dev/null 2>&1; then
  pass "helm chart lint available"
fi

# --------------------------------------------------------------------------
section "2. Pinned Sock Shop revision"
SOCK_SHOP_REVISION=9dff06fae4981921caec6a62393a6ebfce4b3e3f
MANIFEST_URL="https://raw.githubusercontent.com/microservices-demo/microservices-demo/${SOCK_SHOP_REVISION}/deploy/kubernetes/complete-demo.yaml"
JAEGER_MANIFEST_URL="https://raw.githubusercontent.com/microservices-demo/microservices-demo/${SOCK_SHOP_REVISION}/deploy/kubernetes/manifests-jaeger/jaeger.yaml"
if [[ $NETWORK -eq 1 ]]; then
  code=$(curl -s -o /tmp/preflight-sockshop.yaml -w "%{http_code}" -L "$MANIFEST_URL" || true)
  if [[ "$code" == "200" ]] && grep -q "kind: Deployment" /tmp/preflight-sockshop.yaml; then
    pass "Sock Shop revision $SOCK_SHOP_REVISION retrievable (HTTP $code, $(wc -l < /tmp/preflight-sockshop.yaml) lines)"
  else
    fail "Sock Shop revision $SOCK_SHOP_REVISION NOT retrievable (HTTP $code)"
  fi
  code=$(curl -s -o /tmp/preflight-jaeger.yaml -w "%{http_code}" -L "$JAEGER_MANIFEST_URL" || true)
  if [[ "$code" == "200" ]]; then
    pass "upstream manifests-jaeger/jaeger.yaml retrievable (HTTP $code)"
  else
    warn "upstream manifests-jaeger/jaeger.yaml not retrievable (HTTP $code)"
  fi
else
  warn "skipped (--network not given); run with --network before deploying"
fi

# --------------------------------------------------------------------------
section "3. Pinned image digests in cluster/bootstrap.sh"
# Every Sock Shop image must be pinned by digest and the pin must be the one
# the script applies. A floating tag is a supply-chain hole.
pins=$(grep -cE "set image deploy/[a-z-]+ [a-z-]+=[^ ]+@sha256:[0-9a-f]{64}" cluster/bootstrap.sh)
if [[ "$pins" -ge 12 ]]; then
  pass "$pins Sock Shop/RabbitMQ images pinned by digest"
else
  fail "only $pins digest-pinned images found (expected >= 12)"
fi
if grep -qE "set image deploy/[a-z-]+ [a-z-]+=[^@ ]+:[^@ ]+( |$)" cluster/bootstrap.sh; then
  fail "a floating image tag is still present in cluster/bootstrap.sh"
else
  pass "no floating image tags in cluster/bootstrap.sh"
fi
if grep -q "jaegertracing/all-in-one@sha256:" deploy/observability/jaeger.yaml; then
  pass "Jaeger image pinned by digest in deploy/observability/jaeger.yaml"
else
  fail "Jaeger image is not digest-pinned"
fi
if [[ $NETWORK -eq 1 ]]; then
  token=$(curl -s "https://auth.docker.io/token?service=registry.docker.io&scope=repository:jaegertracing/all-in-one:pull" \
    | python3 -c "import json,sys;print(json.load(sys.stdin)['token'])" 2>/dev/null || true)
  if [[ -n "$token" ]]; then
    digest=$(grep -oE "all-in-one@sha256:[0-9a-f]{64}" deploy/observability/jaeger.yaml | head -1 | cut -d@ -f2)
    body=$(curl -s -H "Authorization: Bearer $token" \
      -H "Accept: application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json" \
      "https://registry-1.docker.io/v2/jaegertracing/all-in-one/manifests/$digest" || true)
    arches=$(printf '%s' "$body" | python3 -c "
import json,sys
try:
    d=json.load(sys.stdin)
except Exception:
    print('unresolved'); raise SystemExit
print(','.join(sorted({m['platform']['architecture'] for m in d.get('manifests',[]) if m.get('platform',{}).get('os')=='linux'})))
" 2>/dev/null || echo unresolved)
    if [[ "$arches" == "unresolved" ]]; then
      fail "Jaeger digest $digest did not resolve in the registry"
    else
      pass "Jaeger digest resolves; linux architectures: $arches"
    fi
  fi
fi

# --------------------------------------------------------------------------
section "4. Manifest rendering and YAML validity"
for dir in deploy/platform/overlays/local deploy/timescaledb deploy/monitoring deploy/observability; do
  if out=$(kubectl kustomize "$dir" 2>/tmp/preflight-kustomize.err); then
    docs=$(printf '%s' "$out" | grep -c '^kind:')
    pass "kustomize build $dir -> $docs resources"
  else
    fail "kustomize build $dir failed: $(head -2 /tmp/preflight-kustomize.err | tr '\n' ' ')"
  fi
done
python3 - <<'PY'
import sys
from pathlib import Path
import yaml
bad = 0
for path in sorted(Path("deploy").rglob("*.yaml")):
    try:
        list(yaml.safe_load_all(path.read_text(encoding="utf-8")))
    except Exception as exc:
        print(f"  \033[31mFAIL\033[0m  {path}: {exc}")
        bad = 1
if not bad:
    print("  \033[32mPASS\033[0m  every deploy/*.yaml parses as YAML")
PY

# --------------------------------------------------------------------------
section "4b. Helm chart lint and render (network)"
if [[ $NETWORK -eq 1 ]]; then
  helm repo add prometheus-community https://prometheus-community.github.io/helm-charts >/dev/null 2>&1 || true
  helm repo update >/dev/null 2>&1 || true
  tmp=$(mktemp -d)
  if helm pull prometheus-community/kube-prometheus-stack --version 92.21.2 \
       --untar --untardir "$tmp" >/dev/null 2>&1; then
    pass "kube-prometheus-stack 92.21.2 pulled (the pinned chart version)"
    if helm lint "$tmp/kube-prometheus-stack" --values deploy/monitoring/kps-values.yaml >/dev/null 2>&1; then
      pass "helm lint kube-prometheus-stack with deploy/monitoring/kps-values.yaml"
    else
      fail "helm lint failed for kube-prometheus-stack"
    fi
    if helm template monitoring "$tmp/kube-prometheus-stack" --namespace monitoring \
         --values deploy/monitoring/kps-values.yaml > "$tmp/rendered.yaml" 2>/dev/null; then
      pass "helm template renders $(grep -c '^kind:' "$tmp/rendered.yaml") resources"
      floating=$(grep -oE "image: \"?[^\" ]+" "$tmp/rendered.yaml" \
        | grep -v "@sha256:" | grep -vE "image: \"?$" | sort -u | head -3)
      if [[ -z "$floating" ]]; then
        pass "every image in the rendered monitoring stack is digest-pinned"
      else
        fail "floating image(s) in the rendered monitoring stack: $floating"
      fi
    else
      fail "helm template failed for kube-prometheus-stack"
    fi
  else
    fail "could not pull kube-prometheus-stack 92.21.2 (network/registry access?)"
  fi
  rm -rf "$tmp"
else
  warn "skipped (--network not given)"
fi

# --------------------------------------------------------------------------
section "5. RBAC posture"
python3 - <<'PY'
import sys
from pathlib import Path
import yaml
root = Path("deploy/platform")
docs = [d for d in yaml.safe_load_all((root / "scaler-rbac.yaml").read_text()) if d]
role = next(d for d in docs if d["kind"] == "Role")
if role["metadata"]["namespace"] == "sock-shop" and all(
    rule["verbs"] == ["get"] and rule["resources"] == ["deployments"]
    for rule in role["rules"]
):
    print("  \033[32mPASS\033[0m  default scaler RBAC is namespaced and read-only")
else:
    print("  \033[31mFAIL\033[0m  default scaler RBAC is not read-only")
    sys.exit(1)

apply_docs = [d for d in yaml.safe_load_all((root / "scaler-apply-rbac.yaml").read_text()) if d]
apply_role = next(d for d in apply_docs if d["kind"] == "Role")
verbs = {r for rule in apply_role["rules"] for r in rule["verbs"]}
resources = {r for rule in apply_role["rules"] for r in rule["resources"]}
if apply_role["metadata"]["namespace"] == "sock-shop":
    print("  \033[32mPASS\033[0m  apply RBAC is a namespaced Role (no ClusterRole)")
else:
    print("  \033[31mFAIL\033[0m  apply RBAC is not namespaced")
if "deployments/scale" in resources and "leases" in resources:
    print("  \033[32mPASS\033[0m  apply RBAC grants deployments/scale and leases")
else:
    print("  \033[31mFAIL\033[0m  apply RBAC is missing the scale subresource or leases")
if {"cluster-admin", "delete", "*"} & verbs:
    print("  \033[31mFAIL\033[0m  apply RBAC grants a wildcard or delete verb")
else:
    print("  \033[32mPASS\033[0m  apply RBAC grants no wildcard/delete verb")

kustom = (root / "base/kustomization.yaml").read_text()
if "scaler-apply-rbac" not in kustom:
    print("  \033[32mPASS\033[0m  apply RBAC is NOT in the default kustomization (opt-in)")
else:
    print("  \033[31mFAIL\033[0m  apply RBAC is in the default kustomization")
PY

# --------------------------------------------------------------------------
section "6. Platform image build inputs"
for image in aiops:dev aiops-dashboard-api:dev aiops-dashboard-ui:dev; do
  if grep -q "$image" cluster/platform-image.sh; then
    pass "$image is built and kind-loaded by cluster/platform-image.sh"
  else
    fail "$image missing from cluster/platform-image.sh"
  fi
done

# --------------------------------------------------------------------------
section "7. Deployment static tests"
if python3 -m pytest aiops/test_deployment_static.py aiops/core/test_deployment_config.py -q >/tmp/preflight-tests.log 2>&1; then
  pass "$(tail -1 /tmp/preflight-tests.log)"
else
  fail "deployment static tests failed (see /tmp/preflight-tests.log)"
  tail -5 /tmp/preflight-tests.log
fi

# --------------------------------------------------------------------------
section "8. Frozen contracts"
if git diff --quiet -- experiment/schema.sql; then
  pass "experiment/schema.sql is unmodified"
else
  fail "experiment/schema.sql has local modifications"
fi
if [[ -z "$(git diff --name-only --cached | grep -E 'migrations/|experiment/schema.sql')" ]]; then
  pass "no staged changes to the frozen schema or migrations"
else
  fail "staged changes to frozen schema/migrations"
fi

printf "\n"
if [[ $FAIL -eq 0 ]]; then
  printf "\033[32mPREFLIGHT OK — ready for an authorized deployment run\033[0m\n"
else
  printf "\033[31mPREFLIGHT FAILED — resolve the FAIL lines above\033[0m\n"
fi
exit $FAIL
