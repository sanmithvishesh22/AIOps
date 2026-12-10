#!/usr/bin/env bash
# M3.1 — instrument the running Sock Shop for tracing (OPT-IN, dry-run default).
#
# What it does, and why each step exists:
#
#   1. deploy the Jaeger all-in-one backend (deploy/observability/jaeger.yaml)
#      -> the trace backend the pinned Sock Shop revision expects
#   2. point the three services the upstream revision instruments at it
#      (catalogue, payment, user) by setting the same env var upstream uses
#      ->   ZIPKIN=http://zipkin.jaeger.svc.cluster.local:9411/api/v1/spans
#      The env var is set with `kubectl set env`, so the image pins made by
#      cluster/bootstrap.sh are untouched (upstream's manifests-jaeger carry
#      unpinned images and would REPLACE them).
#
# What it deliberately does NOT do:
#   * touch `shipping`: the base manifest ships it with
#     -Dspring.zipkin.enabled=false, so it exports nothing. Enabling it needs
#     a JAVA_OPTS change that the upstream revision does not ship and that
#     has not been verified here. Recorded as a known gap, not guessed at.
#   * install an OpenTelemetry Collector: the pinned Sock Shop images are the
#     classic weaveworksdemos builds, which speak Zipkin, not OTLP. An OTLP
#     path would mean replacing the workload images.
#
# Usage:
#   bash deploy/observability/instrument-sockshop.sh          # dry run (prints)
#   bash deploy/observability/instrument-sockshop.sh --apply  # mutates a cluster
#
# The operator must point KUBECONFIG at the intended cluster and confirm the
# context; the script refuses to act on the protected `kind-aiops` cluster.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$HERE/../.." && pwd)"
SOCK_NS="${SOCK_NS:-sock-shop}"
JAEGER_NS="${JAEGER_NS:-jaeger}"
ZIPKIN_URL="${ZIPKIN_URL:-http://zipkin.jaeger.svc.cluster.local:9411/api/v1/spans}"
# The services the upstream revision instruments for Jaeger tracing.
INSTRUMENTED_SERVICES="${INSTRUMENTED_SERVICES:-catalogue payment user}"

APPLY=0
for arg in "$@"; do
  case "$arg" in
    --apply) APPLY=1 ;;
    --dry-run) APPLY=0 ;;
    *) echo "unknown argument: $arg" >&2; exit 2 ;;
  esac
done

if [[ "${KUBECONFIG:-}" == *:* ]]; then
  echo "Refusing merged KUBECONFIG paths; use one dedicated file" >&2; exit 1
fi
if [[ "${KUBECONFIG:-}" == "${HOME}/.kube/config" ]]; then
  echo "Refusing shared default kubeconfig; use a dedicated kubeconfig" >&2; exit 1
fi

CONTEXT="$(kubectl config current-context 2>/dev/null || true)"
if [[ -z "$CONTEXT" ]]; then
  echo "No kubectl context available; nothing to do." >&2; exit 1
fi
if [[ "$CONTEXT" == "kind-aiops" ]]; then
  echo "Refusing to instrument the protected cluster '$CONTEXT'." >&2; exit 1
fi

echo "context:   $CONTEXT"
echo "namespace: $SOCK_NS"
echo "mode:      $([[ $APPLY -eq 1 ]] && echo APPLY || echo DRY-RUN)"

if [[ $APPLY -eq 1 ]]; then
  echo "==> deploying the Jaeger backend"
  kubectl apply -f "$HERE/jaeger.yaml"
  kubectl -n "$JAEGER_NS" rollout status deploy/jaeger-deployment --timeout=3m

  for service in $INSTRUMENTED_SERVICES; do
    echo "==> instrumenting $service"
    kubectl -n "$SOCK_NS" set env "deploy/$service" "ZIPKIN=$ZIPKIN_URL"
    kubectl -n "$SOCK_NS" rollout status "deploy/$service" --timeout=3m
  done
  echo "==> done; verify with:"
  echo "    kubectl -n $JAEGER_NS port-forward svc/jaeger-query 16686:16686"
  echo "    curl 'http://127.0.0.1:16686/api/traces?service=front-end&lookback=1h&limit=5'"
else
  echo "==> would apply $HERE/jaeger.yaml"
  for service in $INSTRUMENTED_SERVICES; do
    echo "==> would run: kubectl -n $SOCK_NS set env deploy/$service ZIPKIN=$ZIPKIN_URL"
  done
  echo "==> (dry run: nothing was changed. Re-run with --apply to act.)"
fi
