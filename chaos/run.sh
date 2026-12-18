#!/usr/bin/env bash
# Run the Verdant chaos suite against a live cluster.
#
#   export KUBECONFIG=~/.kube/verdant.yaml          # see chaos/README.md
#   export API_URL=http://<public-ip>:30080
#   chaos/run.sh                     # all scenarios
#   chaos/run.sh --include rollback  # one scenario by tag
#
# Results: chaos/output/report.html and chaos/output/recovery-times.csv
set -euo pipefail
cd "$(dirname "$0")"
: "${API_URL:?set API_URL=http://<public-ip>:30080}"
kubectl version --request-timeout=10s >/dev/null || {
  echo "kubectl cannot reach the cluster; check KUBECONFIG and that your IP is admin_cidr" >&2
  exit 1
}
python -m robot --outputdir output --variable "API_URL:$API_URL" "$@" verdant_chaos.robot
