#!/usr/bin/env bash
# Runs in GitHub Actions. Deploys commit $SHA to the Verdant node through AWS
# SSM (no SSH key, no public k3s API), then health-checks the public endpoint
# and rolls back if it fails.
#
# Needs: AWS credentials in the environment (OIDC role), AWS_REGION, SHA, REPO.
# Writes skipped=true to $GITHUB_OUTPUT when no instance is running (the VM is
# usually destroyed between demos to save cost; that is not a failure).
set -euo pipefail

: "${SHA:?}" "${REPO:?}" "${AWS_REGION:?}"
OUT="${GITHUB_OUTPUT:-/dev/null}"

read -r INSTANCE_ID PUBLIC_IP < <(aws ec2 describe-instances \
  --filters "Name=tag:Name,Values=verdant-k3s" "Name=instance-state-name,Values=running" \
  --query 'Reservations[0].Instances[0].[InstanceId,PublicIpAddress]' --output text)

if [[ -z "${INSTANCE_ID:-}" || "$INSTANCE_ID" == "None" ]]; then
  echo "::notice::No running verdant-k3s instance; image pushed, deploy skipped."
  echo "skipped=true" >> "$OUT"
  exit 0
fi
echo "skipped=false" >> "$OUT"
echo "Deploying $SHA to $INSTANCE_ID ($PUBLIC_IP)"

run_on_node() { # $1 = comment, rest = shell lines
  local comment="$1"; shift
  local params
  params="$(jq -n --args '{commands: $ARGS.positional, executionTimeout: ["900"]}' "$@")"
  local cmd_id
  cmd_id="$(aws ssm send-command --instance-ids "$INSTANCE_ID" \
    --document-name AWS-RunShellScript --comment "$comment" \
    --parameters "$params" --query Command.CommandId --output text)"

  local status="Pending"
  for _ in $(seq 1 120); do # up to 10 minutes
    sleep 5
    status="$(aws ssm get-command-invocation --command-id "$cmd_id" \
      --instance-id "$INSTANCE_ID" --query Status --output text 2>/dev/null || echo Pending)"
    case "$status" in Pending|InProgress|Delayed) continue ;; *) break ;; esac
  done
  aws ssm get-command-invocation --command-id "$cmd_id" --instance-id "$INSTANCE_ID" \
    --query '[StandardOutputContent,StandardErrorContent]' --output text || true
  echo "SSM command status: $status"
  [[ "$status" == "Success" ]]
}

SRC="/opt/verdant/src-$SHA"
DEPLOY_OK=true
run_on_node "verdant deploy $SHA" \
  "set -eu" \
  "rm -rf $SRC && mkdir -p $SRC" \
  "curl -fsSL https://codeload.github.com/$REPO/tar.gz/$SHA | tar -xz --strip-components=1 -C $SRC" \
  "ln -sfn $SRC /opt/verdant/current" \
  "ls -dt /opt/verdant/src-* | tail -n +4 | xargs -r rm -rf" \
  "bash $SRC/scripts/deploy.sh $SHA" || DEPLOY_OK=false

if [[ "$DEPLOY_OK" != true ]]; then
  echo "::error::Deploy failed on the node; deploy.sh rolled back to the previous version."
  exit 1
fi

# The node checked itself; now check what users see, from outside.
for _ in $(seq 1 12); do
  if curl -fsS --max-time 5 "http://$PUBLIC_IP:30080/health"; then
    echo
    echo "Public health check passed."
    exit 0
  fi
  sleep 5
done

echo "::error::Public health check failed; rolling back."
run_on_node "verdant rollback after $SHA" \
  "export KUBECONFIG=/etc/rancher/k3s/k3s.yaml" \
  "kubectl -n verdant rollout undo deploy/verdant" \
  "kubectl -n verdant rollout status deploy/verdant --timeout=180s" || true
exit 1
