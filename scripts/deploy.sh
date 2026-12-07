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
    --from-literal=token="$(head -c 48 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | cut -c1-40)"
fi

# --- monitoring: kube-prometheus-stack through the k3s Helm controller ---
# Applied first but not waited on: the app rollout does not depend on it.
kubectl create namespace monitoring --dry-run=client -o yaml | kubectl apply -f -
if ! kubectl -n monitoring get secret grafana-admin >/dev/null 2>&1; then
  log "creating Grafana admin secret"
  kubectl -n monitoring create secret generic grafana-admin \
    --from-literal=admin-user=admin \
    --from-literal=admin-password="$(head -c 48 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | cut -c1-24)"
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

DEPLOYMENTS=(verdant verdant-remediator)
image_of() {
  kubectl -n "$NS" get deploy "$1" -o jsonpath='{.spec.template.spec.containers[0].image}' 2>/dev/null || true
}
declare -A PREV
for d in "${DEPLOYMENTS[@]}"; do PREV[$d]="$(image_of "$d")"; done

log "deploying tag $TAG (verdant was: ${PREV[verdant]:-none})"
STARTED="$(date -u +%FT%TZ)"
kubectl apply -k "$WORK"

rollouts_ok() {
  local d
  for d in "${DEPLOYMENTS[@]}"; do
    kubectl -n "$NS" rollout status "deploy/$d" --timeout="$ROLLOUT_TIMEOUT" || return 1
  done
}
api_ok() {
  for _ in $(seq 1 12); do
    if curl -fsS --max-time 3 "$API_URL/health" >/dev/null; then
      return 0
    fi
    sleep 5
  done
  return 1
}

if rollouts_ok && api_ok; then
  # The remediator may have rolled a bad image back while we waited; a
  # "healthy" app on the old version is still a failed deploy.
  if [[ "$(image_of verdant)" == "$IMAGE_REPO:$TAG" ]]; then
    log "$IMAGE_REPO:$TAG is healthy"
    exit 0
  fi
  log "verdant is no longer on $TAG: the remediator rolled it back"
  exit 1
fi

log "tag $TAG failed its rollout or health check"
ROLLED_BACK=()
for d in "${DEPLOYMENTS[@]}"; do
  current="$(image_of "$d")"
  # Undo only what is still on the new tag: if the remediator already rolled
  # it back, a second undo would flip it forward to the bad version again.
  if [[ -n "${PREV[$d]}" && "${PREV[$d]}" != "$current" && "$current" == *":$TAG" ]]; then
    log "rolling back deploy/$d to ${PREV[$d]}"
    kubectl -n "$NS" rollout undo "deploy/$d"
    ROLLED_BACK+=("$d")
  fi
done

if [[ ${#ROLLED_BACK[@]} -eq 0 ]]; then
  log "nothing to roll back (first deploy, or already rolled back by the remediator)"
  exit 1
fi

if rollouts_ok && api_ok; then
  RESOLVED="$(date -u +%FT%TZ)"
  log "rollback healthy, logging incident"
  TOKEN="$(kubectl -n "$NS" get secret verdant-api-token -o jsonpath='{.data.token}' | base64 -d)"
  BODY="$(printf '{"title":"Deploy rolled back: %s","description":"Deploy of tag %s failed its rollout/health check; scripts/deploy.sh ran kubectl rollout undo on: %s (verdant back to %s).","source":"automation","timestamp":"%s","resolved_at":"%s"}' \
    "$TAG" "$TAG" "${ROLLED_BACK[*]}" "${PREV[verdant]}" "$STARTED" "$RESOLVED")"
  curl -fsS --max-time 5 -X POST "$API_URL/incidents" \
    -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
    -d "$BODY" >/dev/null || log "could not log the incident (API unreachable)"
else
  log "rollback did not become healthy either, manual attention needed"
fi
# The deploy itself failed even if the rollback worked: fail the pipeline.
exit 1
