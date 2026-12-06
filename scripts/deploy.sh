#!/usr/bin/env bash
# Deploy one version of Verdant onto the local k3s node, health-check it, and
# roll back automatically if it is not healthy.
#
# Runs ON the EC2 node. Two callers use the same code path:
#   - first boot: scripts/bootstrap.sh.tftpl (Terraform user_data)
#   - every push to main: the GitHub Actions "deploy" job, through AWS SSM
#
# Usage: deploy.sh <image-tag>        (the tag is the git commit SHA)
set -euo pipefail

TAG="${1:?usage: deploy.sh <image-tag>}"
SRC="$(cd "$(dirname "$0")/.." && pwd)"
NS=verdant
IMAGE_REPO="dignoscarlito/verdant"
export KUBECONFIG="${KUBECONFIG:-/etc/rancher/k3s/k3s.yaml}"
API_URL="${API_URL:-http://127.0.0.1:30080}"
ROLLOUT_TIMEOUT="${ROLLOUT_TIMEOUT:-180s}"

log() { echo "[deploy $(date -u +%FT%TZ)] $*"; }

if [[ ! "$TAG" =~ ^[A-Za-z0-9._-]{1,128}$ ]]; then
  log "invalid image tag: $TAG"
  exit 2
fi

# --- namespace + API token (generated on the node, never stored in git or CI) ---
kubectl apply -f "$SRC/k8s/namespace.yaml"
if ! kubectl -n "$NS" get secret verdant-api-token >/dev/null 2>&1; then
  log "creating API token secret"
  kubectl -n "$NS" create secret generic verdant-api-token \
    --from-literal=token="$(head -c 48 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 40)"
fi

# --- monitoring: kube-prometheus-stack through the k3s Helm controller ---
# Applied first but not waited on: the app rollout does not depend on it.
kubectl create namespace monitoring --dry-run=client -o yaml | kubectl apply -f -
if ! kubectl -n monitoring get secret grafana-admin >/dev/null 2>&1; then
  log "creating Grafana admin secret"
  kubectl -n monitoring create secret generic grafana-admin \
    --from-literal=admin-user=admin \
    --from-literal=admin-password="$(head -c 48 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 24)"
fi
render_helmchart() {
  cat "$SRC/monitoring/helmchart.yaml"
  echo "  valuesContent: |-"
  sed 's/^/    /' "$SRC/monitoring/values.yaml"
}
render_helmchart | kubectl apply -f -
kubectl apply -f "$SRC/monitoring/grafana-dashboard.yaml"

# --- render manifests with this version's image tag ---
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
cp -r "$SRC/k8s/." "$WORK/"
sed -i "s/newTag: .*/newTag: $TAG/" "$WORK/kustomization.yaml"

PREV_IMAGE="$(kubectl -n "$NS" get deploy verdant \
  -o jsonpath='{.spec.template.spec.containers[?(@.name=="verdant")].image}' 2>/dev/null || true)"

log "deploying $IMAGE_REPO:$TAG (previous: ${PREV_IMAGE:-none})"
STARTED="$(date -u +%FT%TZ)"
kubectl apply -k "$WORK"

healthy() {
  kubectl -n "$NS" rollout status deploy/verdant --timeout="$ROLLOUT_TIMEOUT" || return 1
  for _ in $(seq 1 12); do
    if curl -fsS --max-time 3 "$API_URL/health" >/dev/null; then
      return 0
    fi
    sleep 5
  done
  return 1
}

if healthy; then
  log "$IMAGE_REPO:$TAG is healthy"
  exit 0
fi

log "$IMAGE_REPO:$TAG failed its rollout or health check"
if [[ -z "$PREV_IMAGE" || "$PREV_IMAGE" == "$IMAGE_REPO:$TAG" ]]; then
  log "no previous version to roll back to"
  exit 1
fi

log "rolling back to $PREV_IMAGE"
kubectl -n "$NS" rollout undo deploy/verdant
if healthy; then
  RESOLVED="$(date -u +%FT%TZ)"
  log "rollback healthy, logging incident"
  TOKEN="$(kubectl -n "$NS" get secret verdant-api-token -o jsonpath='{.data.token}' | base64 -d)"
  BODY="$(printf '{"title":"Deploy rolled back: %s","description":"Deploy of %s:%s failed its rollout/health check; scripts/deploy.sh ran kubectl rollout undo back to %s.","source":"automation","timestamp":"%s","resolved_at":"%s"}' \
    "$TAG" "$IMAGE_REPO" "$TAG" "$PREV_IMAGE" "$STARTED" "$RESOLVED")"
  curl -fsS --max-time 5 -X POST "$API_URL/incidents" \
    -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
    -d "$BODY" >/dev/null || log "could not log the incident (API unreachable)"
else
  log "rollback did not become healthy either, manual attention needed"
fi
# The deploy itself failed even if the rollback worked: fail the pipeline.
exit 1
