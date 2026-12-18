"""Verdant auto-remediator.

Alertmanager POSTs alerts here. For the alerts that are safe to fix
automatically, the remediator applies a bounded fix; for everything else it only
notifies. Every alert it acts on (or declines to act on) becomes an incident in
the Incident Logger API with ``source: automation``; when Alertmanager reports
the alert resolved, the incident is closed with ``resolved_at``, which gives the
time to recover.

The policy is decided here, in code, from the alert name. Alert labels cannot
make the remediator do anything this table does not already allow.
"""

import copy
import collections
import json
import logging
import os
import threading
import time
from datetime import datetime, timezone

import requests
from flask import Flask, jsonify, request

import k8s as kube

log = logging.getLogger("remediator")

# alert name -> planned action. Anything not listed is notify-only.
POLICY = {
    "VerdantPodCrashLooping": "rollback-or-restart",
    "VerdantBadImage": "rollback",
    "VerdantHealthFailing": "restart",
    "VerdantHighMemory": "scale-up",
    "NodeDiskAlmostFull": "clean-disk",
}
# Deployments the remediator may touch. The remediator never acts on itself.
ALLOWED_DEPLOYMENTS = {"verdant"}
POD_ACTIONS = {"rollback-or-restart", "rollback", "restart", "scale-up"}

TITLES = {
    "rollback": "auto rollback",
    "restart": "auto restart",
    "scale-up": "auto scale-up",
    "clean-disk": "auto disk cleanup",
    "notify": "notify only",
}


class Escalate(Exception):
    """The safe action does not apply; hand over to a human (notify only)."""


def utcnow():
    return datetime.now(timezone.utc)


def parse_ts(value):
    """Parse Alertmanager's RFC 3339 timestamps (which may carry nanoseconds)."""
    if not value or value.startswith("0001-"):
        return None
    value = value.replace("Z", "+00:00")
    if "." in value:
        head, rest = value.split(".", 1)
        digits = len(rest) - len(rest.lstrip("0123456789"))
        frac, tz = rest[:digits][:6], rest[digits:]
        value = f"{head}.{frac}{tz}" if frac else f"{head}{tz}"
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def iso(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


class IncidentLog:
    """An outbox for Incident API calls.

    The API being down is often the very incident being remediated, so calls are
    queued in order and retried until they succeed instead of being dropped.
    """

    def __init__(self, base_url, token="", session=None, retry_seconds=10):
        self.base = base_url.rstrip("/")
        self.http = session or requests.Session()
        if token:
            self.http.headers["Authorization"] = f"Bearer {token}"
        self.retry_seconds = retry_seconds
        self.pending = collections.deque()
        self.ids = {}
        self.cond = threading.Condition()

    def opened(self, key, title, description, started_at):
        payload = {
            "title": title,
            "description": description,
            "source": "automation",
            "timestamp": iso(started_at),
        }
        self._push(("open", key, payload))

    def resolved(self, key, resolved_at):
        self._push(("resolve", key, {"resolved_at": iso(resolved_at)}))

    def _push(self, op):
        with self.cond:
            self.pending.append(op)
            self.cond.notify()

    def process_one(self):
        """Send the oldest queued call. Returns False if it failed (kept queued)."""
        with self.cond:
            if not self.pending:
                return True
            kind, key, body = self.pending[0]
        try:
            if kind == "open":
                res = self.http.post(f"{self.base}/incidents", json=body, timeout=5)
                res.raise_for_status()
                self.ids[key] = res.json()["id"]
            else:
                res = self.http.patch(
                    f"{self.base}/incidents/{self.ids[key]}", json=body, timeout=5
                )
                if res.status_code != 409:  # 409 = already resolved, nothing to do
                    res.raise_for_status()
                self.ids.pop(key, None)
        except (requests.RequestException, KeyError, ValueError) as exc:
            log.warning("incident API call %s failed, will retry: %s", kind, exc)
            return False
        with self.cond:
            self.pending.popleft()
        return True

    def drain(self):
        """Process everything queued; stop at the first failure. For tests."""
        while self.pending:
            if not self.process_one():
                return False
        return True

    def run_forever(self):
        while True:
            with self.cond:
                while not self.pending:
                    self.cond.wait()
            if not self.process_one():
                time.sleep(self.retry_seconds)


class Remediator:
    def __init__(
        self,
        client,
        incidents,
        janitor_dir="/janitor",
        notify=None,
        cooldown_seconds=600,
        max_replicas=3,
        rollback_window_seconds=1800,
        clock=time.time,
    ):
        self.k8s = client
        self.incidents = incidents
        self.janitor_dir = janitor_dir
        self.notify = notify or (lambda message: None)
        self.cooldown = cooldown_seconds
        self.max_replicas = max_replicas
        self.rollback_window = rollback_window_seconds
        self.clock = clock
        self.active = {}  # alert fingerprint -> incident key
        self.last_run = {}  # (action, target) -> time it last ran
        self.lock = threading.Lock()

    # --- webhook entry point ---
    def handle(self, payload):
        results = []
        for alert in payload.get("alerts", []):
            if alert.get("status") == "resolved":
                results.append(self.on_resolved(alert))
            else:
                results.append(self.on_firing(alert))
        return results

    def on_firing(self, alert):
        labels = alert.get("labels", {})
        name = labels.get("alertname", "unknown")
        fp = alert.get("fingerprint") or json.dumps(labels, sort_keys=True)
        with self.lock:
            if fp in self.active:
                return {"alert": name, "action": "duplicate"}
            action, detail = self.decide_and_act(name, labels)
            if action == "skipped":
                log.info("%s: %s", name, detail)
                return {"alert": name, "action": action, "detail": detail}
            self.active[fp] = fp

        summary = alert.get("annotations", {}).get("summary", name)
        description = f"{summary}. {detail} (action at {iso(utcnow())})"
        started = parse_ts(alert.get("startsAt")) or utcnow()
        self.incidents.opened(fp, f"{name}: {TITLES[action]}", description, started)
        if action == "notify":
            self.notify(f"[Verdant] {name}: needs a human. {description}")
        log.info("%s -> %s: %s", name, action, detail)
        return {"alert": name, "action": action, "detail": detail}

    def on_resolved(self, alert):
        name = alert.get("labels", {}).get("alertname", "unknown")
        fp = alert.get("fingerprint") or json.dumps(alert.get("labels", {}), sort_keys=True)
        with self.lock:
            key = self.active.pop(fp, None)
        if key is None:
            return {"alert": name, "action": "resolved-unknown"}
        self.incidents.resolved(key, parse_ts(alert.get("endsAt")) or utcnow())
        return {"alert": name, "action": "resolved"}

    # --- policy ---
    def decide_and_act(self, name, labels):
        planned = POLICY.get(name, "notify")
        if planned == "notify":
            return "notify", "No automatic action for this alert: not safe to automate."

        if planned == "clean-disk":
            target = "node"
        else:
            target = labels.get("container") or "verdant"
            if target not in ALLOWED_DEPLOYMENTS:
                return "notify", f"'{target}' is not in the remediation allowlist."
            pod = labels.get("pod")
            if pod and planned in POD_ACTIONS and not self.pod_is_current(target, pod):
                return "skipped", f"{pod} is no longer in the current rollout; already recovered."

        ran_at = self.last_run.get((planned, target))
        if ran_at is not None and self.clock() - ran_at < self.cooldown:
            return "notify", (
                f"{planned} already ran on {target} {int(self.clock() - ran_at)}s ago and the "
                "problem is back; not repeating it automatically."
            )

        try:
            action, detail = self.run(planned, target)
        except Escalate as exc:
            return "notify", f"{planned} not applicable: {exc}"
        except Exception as exc:  # noqa: BLE001 - any failure becomes a notification
            log.exception("%s on %s failed", planned, target)
            return "notify", f"{planned} on {target} failed: {exc}"
        self.last_run[(planned, target)] = self.clock()
        return action, detail

    def run(self, planned, target):
        if planned == "rollback":
            return "rollback", self.rollback(target)
        if planned == "restart":
            return "restart", self.restart(target)
        if planned == "rollback-or-restart":
            dep = self.k8s.get_deployment(target)
            current = kube.current_replicaset(self.k8s, dep)
            previous = kube.previous_replicaset(self.k8s, dep)
            if current and previous and self.age_seconds(current) < self.rollback_window:
                return "rollback", self.rollback(target)
            return "restart", self.restart(target)
        if planned == "scale-up":
            return "scale-up", self.scale_up(target)
        if planned == "clean-disk":
            return "clean-disk", self.clean_disk()
        raise Escalate(f"unknown action {planned}")

    # --- actions ---
    def restart(self, target):
        self.k8s.restart_deployment(target)
        return f"Restarted deployment/{target} (rolling, no downtime)."

    def rollback(self, target):
        dep = self.k8s.get_deployment(target)
        previous = kube.previous_replicaset(self.k8s, dep)
        if previous is None:
            raise Escalate("no previous revision to roll back to")
        template = copy.deepcopy(previous["spec"]["template"])
        template.get("metadata", {}).get("labels", {}).pop("pod-template-hash", None)
        self.k8s.set_pod_template(target, template)
        return (
            f"Rolled deployment/{target} back from revision {kube.revision_of(dep)} "
            f"({image_of(dep['spec']['template'])}) to revision {kube.revision_of(previous)} "
            f"({image_of(template)})."
        )

    def scale_up(self, target):
        replicas = self.k8s.get_replicas(target)
        if replicas >= self.max_replicas:
            raise Escalate(f"deployment/{target} is already at the {self.max_replicas}-replica cap")
        self.k8s.scale_deployment(target, replicas + 1)
        return f"Scaled deployment/{target} from {replicas} to {replicas + 1} replicas."

    def clean_disk(self):
        request_file = os.path.join(self.janitor_dir, "request")
        if os.path.exists(request_file):
            raise Escalate("a disk cleanup is already pending")
        with open(request_file, "w", encoding="utf-8") as fh:
            fh.write(iso(utcnow()))
        return (
            "Asked the node janitor to clean the disk: truncate the /var/log/verdant spool, "
            "delete rotated logs, vacuum the journal to 100 MB, prune unused images."
        )

    # --- helpers ---
    def pod_is_current(self, target, pod_name):
        try:
            pod = self.k8s.get_pod(pod_name)
        except kube.NotFound:
            return False
        dep = self.k8s.get_deployment(target)
        current = kube.current_replicaset(self.k8s, dep)
        if current is None:
            return True
        pod_hash = pod["metadata"].get("labels", {}).get("pod-template-hash")
        rs_hash = current["metadata"].get("labels", {}).get("pod-template-hash")
        return pod_hash == rs_hash

    def age_seconds(self, obj):
        created = parse_ts(obj["metadata"]["creationTimestamp"])
        return self.clock() - created.timestamp()


def image_of(template):
    containers = template.get("spec", {}).get("containers", [])
    return containers[0].get("image", "?") if containers else "?"


def webhook_notifier(url):
    """Best-effort chat notification (Slack- and Discord-compatible body)."""
    if not url:
        return None

    def send(message):
        try:
            requests.post(url, json={"text": message, "content": message}, timeout=5)
        except requests.RequestException as exc:
            log.warning("notify webhook failed: %s", exc)

    return send


def create_app(remediator=None, start_worker=True):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if remediator is None:
        incidents = IncidentLog(
            os.environ.get("INCIDENT_API_URL", "http://verdant.verdant.svc:5000"),
            os.environ.get("API_TOKEN", ""),
        )
        remediator = Remediator(
            kube.K8sClient(os.environ.get("NAMESPACE", "verdant")),
            incidents,
            janitor_dir=os.environ.get("JANITOR_DIR", "/janitor"),
            notify=webhook_notifier(os.environ.get("NOTIFY_WEBHOOK_URL", "")),
            cooldown_seconds=int(os.environ.get("COOLDOWN_SECONDS", "600")),
            max_replicas=int(os.environ.get("MAX_REPLICAS", "3")),
        )
    if start_worker:
        threading.Thread(target=remediator.incidents.run_forever, daemon=True).start()

    app = Flask(__name__)

    @app.get("/healthz")
    def healthz():
        return jsonify({"status": "ok", "queued_incident_calls": len(remediator.incidents.pending)})

    @app.post("/alerts")
    def alerts():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "expected an Alertmanager webhook JSON body"}), 400
        return jsonify({"results": remediator.handle(payload)}), 200

    return app
