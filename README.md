# Verdant

[![App CI/CD](https://github.com/CarlCode-dev/verdant/actions/workflows/app-ci-cd.yml/badge.svg?branch=main)](https://github.com/CarlCode-dev/verdant/actions/workflows/app-ci-cd.yml)
[![Dashboard CI](https://github.com/CarlCode-dev/verdant/actions/workflows/dashboard-ci.yml/badge.svg?branch=main)](https://github.com/CarlCode-dev/verdant/actions/workflows/dashboard-ci.yml)

A self-hosted Kubernetes platform that does more than restart crashed pods: it ships every commit with automatic rollback, watches itself, fixes the problems that are safe to fix, writes down every fix in its own incident log, and proves all of that with chaos tests.

Terraform provisions one AWS EC2 instance, cloud-init installs k3s and deploys a containerized Flask **Incident Logger API**, and everything after that is automated.

- **v1** showed that Kubernetes heals itself: I deleted a pod by hand and watched it come back.
- **v2** automates what Kubernetes can't do on its own: rolling back a bad release, cleaning a full disk, scaling under memory pressure, and knowing when *not* to act.

---

## Architecture

```mermaid
flowchart TD
    dev[git push to main] --> gha

    subgraph gha[GitHub Actions]
        t[pytest · terraform validate · kubeconform<br/>promtool rule tests · Robot dry run] --> b[build + push images<br/>tagged with git SHA]
        b --> d[deploy over AWS SSM<br/>OIDC role, no stored AWS keys]
    end

    b --> hub[(Docker Hub<br/>verdant:SHA<br/>verdant-remediator:SHA)]
    tf[Terraform] -->|EC2 t3.small · SG · IAM · user_data| ec2

    subgraph ec2[EC2 t3.small · k3s]
        app[Incident Logger API<br/>Flask + SQLite on a PVC<br/>NodePort 30080]
        prom[Prometheus] -->|scrapes /metrics,<br/>kube-state-metrics, node-exporter| app
        prom -->|alert rules| am[Alertmanager]
        am -->|webhook: firing + resolved| rem[Remediator]
        rem -->|rollback · restart · scale up| app
        rem -->|cleanup request| jan[Disk janitor<br/>DaemonSet]
        rem -->|POST/PATCH incidents<br/>source: automation| app
        graf[Grafana] --> prom
    end

    d -->|scripts/deploy.sh: apply, health check,<br/>rollout undo on failure| app
    hub -->|image pull| app
    chaos[Robot Framework chaos suite] -->|kill pod · bad image · fill disk| ec2
    dash[Next.js dashboard] -->|/health + /incidents| app

    classDef dark fill:#023337,stroke:#023337,color:#e9f8e7;
    classDef mid fill:#4ea674,stroke:#4ea674,color:#023337;
    classDef light fill:#c0e6b9,stroke:#c0e6b9,color:#023337;
    class tf dark
    class app,rem,prom,am mid
    class hub,chaos,dash,graf,jan light
```

**A deploy:** push to `main` → tests and linters → both images built and tagged with the commit SHA → GitHub assumes a narrowly scoped AWS role through OIDC → SSM runs `scripts/deploy.sh` on the node → manifests applied with the new tag → rollout and `/health` checked → on failure, `kubectl rollout undo` and an incident is logged → CI then checks the public endpoint from outside.

**An incident:** Prometheus alert fires → Alertmanager calls the remediator → the remediator applies the fix its policy table allows (or only notifies) → it POSTs an incident with `source: automation` → when the alert resolves, it PATCHes `resolved_at`, and the API computes `recovery_seconds`.

---

## v1 → v2: what changed and why

| Area | v1 | v2 | Why |
|---|---|---|---|
| Network exposure | SSH (22) and k3s API (6443) open to `0.0.0.0/0` | Both limited to `var.admin_cidr`; only the NodePort range is public. CI deploys through SSM, so it needs no open port | An internet-facing Kubernetes API and SSH port are the first things scanners find |
| Instance hardening | Defaults | IMDSv2 required, hop limit 1 (pods can't read instance credentials), encrypted gp3 root volume | Blocks the usual metadata credential-theft path |
| Cluster setup | SSH in, `curl get.k3s.io \| sh`, `kubectl apply` by hand | `user_data` installs a pinned k3s and runs the same deploy script CI uses | Rebuildable from `terraform apply` alone |
| Image tags | `:latest` | Immutable git-SHA tags set through kustomize | `rollout undo` needs a real previous image to go back to |
| Pod spec | Liveness probe only | Readiness probe, requests/limits, non-root, read-only root filesystem, no capabilities, `maxUnavailable: 0` | A bad release never takes the only healthy pod down |
| Data | In-memory list, lost on restart | SQLite on a PersistentVolume | Incidents survive restarts and redeploys |
| Incident model | `title`, `description`, `timestamp` | Adds `source` (`manual`/`automation`), `resolved_at`, derived `recovery_seconds`, PATCH to resolve, filters, bearer token for writes | Automation can open and close incidents, and time to recover is measurable |
| Time handling | Deprecated `datetime.utcnow()` | Timezone-aware `datetime.now(timezone.utc)` | Correct, non-deprecated timestamps |
| Delivery | Manual `docker push` + `kubectl apply` | GitHub Actions: test → build → push → deploy → health check → automatic rollback | Every change is tested and reversible |
| Monitoring | None | kube-prometheus-stack trimmed for 2 GB, 6 alert rules, promtool unit tests, Grafana dashboard | You can't fix what you can't see |
| Remediation | Kubernetes restarts crashed containers | Remediator: rollback, restart, capped scale-up, disk cleanup; notify-only for risky cases | Covers the failures a restart doesn't fix |
| Proof | One manual pod delete | Robot Framework chaos suite that records time to recover | Repeatable evidence instead of a one-off screenshot |

---

## Auto-remediation policy

The policy lives in code (`remediation/remediator.py`), keyed by alert name; alert labels can't widen it.

| Alert | Condition | Automatic action |
|---|---|---|
| `VerdantBadImage` | app pod in `ImagePullBackOff`/`ErrImagePull` for 1m | Roll back to the previous ReplicaSet revision |
| `VerdantPodCrashLooping` | `CrashLoopBackOff`, or ≥3 restarts in 10m | Roll back if the current revision is under 30 min old, otherwise rolling restart |
| `VerdantHealthFailing` | no healthy scrape target, or `/health` reports the database down, for 1m | Rolling restart |
| `VerdantHighMemory` | app container above 80% of its memory limit for 2m | Scale up by one replica, capped at 3 |
| `NodeDiskAlmostFull` | root filesystem above 85% for 1m | Janitor truncates the `/var/log/verdant` spool, deletes rotated logs, vacuums the journal, prunes unused images |
| `NodeMemoryHigh` | node memory above 92% for 5m | **Notify only.** Evicting things automatically could remove the wrong workload |
| anything else | | **Notify only** |

Guard rails:
- **Allowlist:** only `deploy/verdant` is ever changed, and RBAC enforces the same limit.
- **Cooldown:** an action already taken in the last 10 minutes isn't repeated. The second alert becomes a notification for a human.
- **Stale-alert check:** if the alerting pod is no longer part of the current rollout (for example, CI already rolled back), the alert is skipped. A second undo would flip back to the bad version.
- **Escalation:** if there's no previous revision, the scale cap is reached, or the action errors, the alert becomes notify-only.
- **Least privilege:** the remediator can't create pods. Disk cleanup is a fixed script in a small privileged DaemonSet that the remediator triggers by writing one request file.
- **Outbox:** incident API calls are queued and retried, because the API being down is often the incident itself.

Notifications go to an optional Slack/Discord-compatible webhook (Secret `verdant-notify`, key `url`) and always appear in the incident log.

---

## Measured results

Only numbers measured on real runs go here.

**v1 (manual, September 2026)**

| Test | Result |
|---|---|
| `kubectl delete pod`: replacement pod `Running` | ~1 s |
| `kubectl scale --replicas=3`: all pods `Running` | within 7 s |

**v2 chaos suite:** *not run against a live cluster yet.* After `chaos/run.sh`, copy the numbers from `chaos/output/recovery-times.csv`:

| Scenario | Fault → healthy (suite) | Alert fired → resolved (incident log) |
|---|---|---|
| Kill pod (Kubernetes self-heal) | not yet measured | n/a |
| Bad image → remediator rollback | not yet measured | not yet measured |
| Disk 92% full → janitor cleanup | not yet measured | not yet measured |

Alerts wait 1–2 minutes (`for:`) before firing, on purpose, so remediation times will be dominated by that detection window, not by the fix itself.

**Verified without AWS** (run locally and in CI on every push):

| Check | Result |
|---|---|
| API tests (`app/`) | 17 passing |
| Remediator tests (`remediation/`) | 18 passing |
| Alert rule unit tests (`promtool test rules`) | 9 cases passing |
| Chaos suite: helper tests + Robot dry run | 3 + 3 passing |
| `terraform validate`, `kubeconform`, `shellcheck`, `amtool`, `helm template`, `actionlint` | clean |

---

## Repository layout

```
main.tf, variables.tf, iam.tf,      Terraform: EC2, security group, node SSM role,
iam_github.tf, outputs.tf           GitHub OIDC deploy role
scripts/bootstrap.sh.tftpl          cloud-init: install k3s, fetch repo, deploy
scripts/deploy.sh                   deploy + health check + rollback (boot and CI)
scripts/ci-deploy.sh                CI side: SSM command, public health check
app/                                Incident Logger API + tests + Dockerfile
k8s/                                namespace, PVC, app, remediator, janitor (kustomize)
monitoring/                         kube-prometheus-stack values, alert rules, tests, dashboard
remediation/                        remediator service + tests + Dockerfile
chaos/                              Robot Framework chaos suite
dashboard/                          Next.js status page with live incident timeline
.github/workflows/                  app-ci-cd.yml, dashboard-ci.yml
```

---

## Running it yourself

### 1. One-time setup

```bash
cp terraform.tfvars.example terraform.tfvars   # set admin_cidr to your IP/32
terraform init
terraform plan
```

In GitHub → *Settings → Secrets and variables → Actions*:

| Secret | Value |
|---|---|
| `DOCKERHUB_USERNAME` | Docker Hub user |
| `DOCKERHUB_TOKEN` | Docker Hub access token (Read & Write) |
| `AWS_DEPLOY_ROLE_ARN` | `terraform output github_deploy_role_arn` (after apply) |

Optional repository variable: `AWS_REGION` (default `us-east-1`).

All of these are optional for CI itself: without them every test, lint and image build still runs, and the publish and deploy steps are skipped with a notice instead of failing.

Push to `main` once so CI publishes images for that commit. On first boot, the node deploys the images tagged with the commit SHA that `git_ref` points to.

### 2. Bring it up

```bash
terraform apply
terraform output app_url              # http://<ip>:30080/health
```

Bootstrap takes a few minutes. To follow it without SSH, use the `bootstrap_log_command` output (SSM Session Manager).

Grafana isn't exposed publicly:

```bash
kubectl -n monitoring get secret grafana-admin -o jsonpath='{.data.admin-password}' | base64 -d
kubectl -n monitoring port-forward svc/kube-prometheus-stack-grafana 3000:80
```

### 3. Break it on purpose

See [chaos/README.md](chaos/README.md): `chaos/run.sh` runs the three scenarios and writes `chaos/output/recovery-times.csv`.

### 4. Tear it down

```bash
terraform destroy
```

---

## Cost

| Item | Rate (us-east-1 on-demand list price) | Note |
|---|---|---|
| EC2 t3.small | ~$0.021/hour | only while running |
| Public IPv4 address | ~$0.005/hour | only while running |
| EBS gp3, 20 GiB | ~$0.08/GiB-month (~$1.60/month) | deleted on destroy |
| SSM Run Command, IAM, OIDC | free | |
| Docker Hub public repos | free | |

No load balancer, NAT gateway, managed Kubernetes, or Elastic IP. The VM is meant to be destroyed between demos. When it's down, CI still tests and pushes images and skips the deploy step instead of failing.

---

## Known limits

- Single node: the PVC (local-path), the janitor trigger file and the remediator's in-memory state all assume one node. A remediator restart forgets open alerts, so their incidents stay open.
- Restarting the remediator also resets its cooldowns.
- SQLite is fine for one writer pod. Scale-up runs extra pods against the same file on the same node, which works for this load but isn't a pattern for real traffic.
- The node downloads this repo at boot and deploy time, so the repository must stay public.

---

## What I learned

- Diagnosing real infrastructure failures (SSH hangs, memory exhaustion) instead of following a script that always works
- The difference between "running" and "healthy", and why readiness probes, `maxUnavailable: 0` and immutable tags are what make rollback safe
- Fitting a full monitoring stack into 2 GB by knowing which parts k3s makes redundant
- Automation needs brakes: cooldowns, allowlists and "notify, don't act" matter as much as the fixes themselves
- Cost-safety practices: budget alerts, ephemeral IPs, and teardown as a first-class step
