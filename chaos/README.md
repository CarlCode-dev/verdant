# Verdant chaos tests (Robot Framework)

Each scenario breaks something on purpose, waits for the system to fix itself
with no human help, and records the time to recover.

| Scenario | Fault injected | Who fixes it | Pass condition |
|---|---|---|---|
| Kubernetes Replaces A Killed Pod | `kubectl delete pod --force` | Kubernetes (ReplicaSet) | new pod Ready and `/health` 200 |
| Remediator Rolls Back A Bad Image | deploy `verdant:chaos-does-not-exist` | `VerdantBadImage` alert → remediator rollback | Deployment back on the previous image, fully rolled out, incident resolved |
| Remediator Cleans A Full Disk | fill root disk to 92% via a file in `/var/log/verdant` | `NodeDiskAlmostFull` alert → janitor cleanup | disk below 85%, incident resolved |

Results go to `chaos/output/`: `report.html`, `log.html`, and
`recovery-times.csv` with two numbers per scenario:

- `fault_to_recovered_s`: measured by the suite, from fault injection to healthy
- `alert_to_resolved_s`: from the remediator's incident record (alert firing → alert resolved)

## Run it

Needs Python 3.11+, `kubectl`, and the cluster up (`terraform apply`).

```bash
pip install -r chaos/requirements.txt

# kubeconfig from the node (port 6443 is only open to admin_cidr)
IP=$(terraform output -raw public_ip)
ssh -i verdant-key.pem ubuntu@$IP sudo cat /etc/rancher/k3s/k3s.yaml \
  | sed "s/127.0.0.1/$IP/" > ~/.kube/verdant.yaml
export KUBECONFIG=~/.kube/verdant.yaml
export API_URL=http://$IP:30080

chaos/run.sh                       # all three
chaos/run.sh --include rollback    # just one, by tag
```

The remediator will not repeat the same action within 10 minutes (it
escalates to notify-only instead), so leave 10 minutes between full runs.
If a test fails, its teardown removes the fill file and restores the
original image so the cluster is not left broken.

## Checks that run without a cluster

```bash
cd chaos && pytest -q                       # helper unit tests
python -m robot --dryrun verdant_chaos.robot  # syntax + keyword wiring
```
