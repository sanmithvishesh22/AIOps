#!/usr/bin/env bash
# Build and load every locally built platform image into the isolated verification cluster.
# Single source of truth for both `make platform-image` and bootstrap.sh.
set -euo pipefail
cd "$(dirname "$0")/.."
CLUSTER="${CLUSTER:-aiops-m2-verify}"
# DISPOSABLE cluster allowlist — see cluster/bootstrap.sh. Every other name
# is refused so the protected `kind-aiops` cluster can never be targeted.
DISPOSABLE_CLUSTERS="${DISPOSABLE_CLUSTERS:-aiops-m2-verify aiops-validation-m1}"
if [[ " $DISPOSABLE_CLUSTERS " != *" $CLUSTER "* ]]; then
  echo "Refusing to load platform images into protected or non-verification cluster '$CLUSTER'" >&2
  echo "  disposable clusters are: $DISPOSABLE_CLUSTERS" >&2
  exit 1
fi

record_image_id() {
  printf '%s image ID: ' "$1"
  docker image inspect --format '{{.Id}}' "$1"
}

docker build -t aiops:dev .
record_image_id aiops:dev
kind load docker-image aiops:dev --name "$CLUSTER"

docker build -f aiops/dashboard/Dockerfile -t aiops-dashboard-api:dev .
record_image_id aiops-dashboard-api:dev
kind load docker-image aiops-dashboard-api:dev --name "$CLUSTER"

docker build -f aiops/dashboard/ui/Dockerfile \
  -t aiops-dashboard-ui:dev aiops/dashboard/ui
record_image_id aiops-dashboard-ui:dev
kind load docker-image aiops-dashboard-ui:dev --name "$CLUSTER"
