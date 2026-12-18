"""Robot Framework keywords that break Verdant on purpose and measure recovery.

Talks to the cluster with kubectl (your KUBECONFIG, see chaos/README.md) and to
the public Incident API over HTTP. Every scenario records its time to recover
in chaos/output/recovery-times.csv.
"""

import csv
import json
import os
import subprocess
import time
from datetime import datetime, timezone

import requests
from robot.api import logger
from robot.api.deco import keyword, library

NS = "verdant"
APP = "verdant"
FILL_FILE = "/var/log/verdant/chaos-fill.log"  # inside the janitor-cleaned spool


def utcnow():
    return datetime.now(timezone.utc)


def parse_df(output):
    """Parse `df -Pk` output -> (size_kb, used_kb, avail_kb) of the last line."""
    fields = output.strip().splitlines()[-1].split()
    return int(fields[1]), int(fields[2]), int(fields[3])


def bytes_to_fill(size_kb, used_kb, target_pct):
    """Bytes to write so that used/size reaches target_pct (0 if already there)."""
    want_kb = size_kb * target_pct / 100.0
    return max(0, int((want_kb - used_kb) * 1024))


@library(scope="SUITE", auto_keywords=False)
class ChaosLibrary:
    def __init__(self, api_url="http://localhost:30080", output_dir="output", kubeconfig=""):
        self.api = api_url.rstrip("/")
        self.output_dir = output_dir
        self.kubeconfig = kubeconfig or os.environ.get("KUBECONFIG", "")
        self.original_image = None

    # --- plumbing ---
    def _kubectl(self, *args, input_text=None, check=True):
        cmd = ["kubectl"]
        if self.kubeconfig:
            cmd += ["--kubeconfig", self.kubeconfig]
        cmd += list(args)
        res = subprocess.run(cmd, capture_output=True, text=True, input=input_text, timeout=120)
        if check and res.returncode != 0:
            raise AssertionError(f"{' '.join(cmd)} failed: {res.stderr.strip()}")
        return res.stdout

    def _json(self, *args):
        return json.loads(self._kubectl(*args, "-o", "json"))

    def _deployment(self):
        return self._json("-n", NS, "get", "deployment", APP)

    def _health_ok(self):
        try:
            return requests.get(f"{self.api}/health", timeout=3).status_code == 200
        except requests.RequestException:
            return False

    def _janitor_exec(self, *cmd):
        return self._kubectl("-n", NS, "exec", "ds/verdant-janitor", "--", *cmd)

    @staticmethod
    def _wait(condition, timeout, what, interval=2):
        deadline = time.monotonic() + float(timeout)
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(interval)
        raise AssertionError(f"timed out after {timeout}s waiting for {what}")

    # --- checks ---
    @keyword
    def verdant_should_be_healthy(self):
        """The app deployment is fully rolled out and /health answers 200."""
        dep = self._deployment()
        st = dep.get("status", {})
        want = dep["spec"].get("replicas", 1)
        if st.get("availableReplicas", 0) < want or st.get("updatedReplicas", 0) < want:
            raise AssertionError(f"deployment not fully available: {st}")
        if not self._health_ok():
            raise AssertionError(f"{self.api}/health is not answering 200")

    @keyword
    def current_app_image(self):
        image = self._deployment()["spec"]["template"]["spec"]["containers"][0]["image"]
        self.original_image = self.original_image or image
        return image

    # --- faults ---
    @keyword
    def kill_app_pod(self):
        """Delete the running app pod (no grace period). Returns its name."""
        pods = self._json("-n", NS, "get", "pods", "-l", f"app={APP}")["items"]
        if not pods:
            raise AssertionError("no app pod to kill")
        name = pods[0]["metadata"]["name"]
        self._kubectl("-n", NS, "delete", "pod", name, "--grace-period=0", "--force", "--wait=false")
        logger.info(f"killed {name}")
        return name

    @keyword
    def deploy_image(self, image):
        """Roll the app to an image (e.g. a tag that does not exist)."""
        self.current_app_image()
        self._kubectl("-n", NS, "set", "image", f"deployment/{APP}", f"verdant={image}")
        logger.info(f"deployment/{APP} set to {image}")

    @keyword
    def node_disk_usage_percent(self):
        size, used, _ = parse_df(self._janitor_exec("df", "-Pk", "/host"))
        return round(used * 100.0 / size, 1)

    @keyword
    def fill_node_disk_to(self, target_pct):
        """Write one big file into the /var/log/verdant spool until the root
        disk is target_pct full (a runaway-log simulation)."""
        size, used, _ = parse_df(self._janitor_exec("df", "-Pk", "/host"))
        need = bytes_to_fill(size, used, float(target_pct))
        logger.info(f"disk at {used * 100.0 / size:.1f}%, writing {need // 1048576} MiB")
        if need:
            self._janitor_exec("chroot", "/host", "fallocate", "-l", str(need), FILL_FILE)
        return self.node_disk_usage_percent()

    # --- recovery ---
    @keyword
    def wait_until_new_pod_ready(self, old_pod, timeout=120):
        """Wait for a Ready replacement pod and a 200 from /health."""
        def ready():
            for pod in self._json("-n", NS, "get", "pods", "-l", f"app={APP}")["items"]:
                if pod["metadata"]["name"] == old_pod or pod["metadata"].get("deletionTimestamp"):
                    continue
                conds = pod.get("status", {}).get("conditions", [])
                if any(c["type"] == "Ready" and c["status"] == "True" for c in conds):
                    return self._health_ok()
            return False

        self._wait(ready, timeout, "a replacement pod")

    @keyword
    def wait_until_app_image_is(self, image, timeout=600):
        """Wait until the deployment is back on `image` and fully rolled out."""
        def back():
            dep = self._deployment()
            st = dep.get("status", {})
            want = dep["spec"].get("replicas", 1)
            return (
                dep["spec"]["template"]["spec"]["containers"][0]["image"] == image
                and st.get("observedGeneration", 0) >= dep["metadata"]["generation"]
                and st.get("updatedReplicas", 0) == want
                and st.get("availableReplicas", 0) >= want
                and st.get("replicas", 0) == want
            )

        self._wait(back, timeout, f"deployment/{APP} to return to {image}", interval=5)

    @keyword
    def wait_until_disk_usage_below(self, pct, timeout=600):
        self._wait(
            lambda: self.node_disk_usage_percent() < float(pct),
            timeout, f"disk usage below {pct}%", interval=5,
        )

    @keyword
    def start_timer(self):
        return time.monotonic()

    @keyword
    def seconds_since(self, start):
        return round(time.monotonic() - float(start), 1)

    @keyword
    def automation_incident_should_be_resolved(self, title, since, timeout=300):
        """Wait for an automation incident with this title, opened after `since`
        (ISO time), to be resolved. Returns its recovery_seconds."""
        since_dt = datetime.fromisoformat(since)
        found = {}

        def resolved():
            try:
                items = requests.get(
                    f"{self.api}/incidents", params={"source": "automation"}, timeout=5
                ).json()
            except (requests.RequestException, ValueError):
                return False
            for inc in items:
                # the incident's timestamp is the alert's start, a little after the fault
                if inc["title"] == title and datetime.fromisoformat(inc["timestamp"]) >= since_dt:
                    found.update(inc)
                    return inc["resolved_at"] is not None
            return False

        self._wait(resolved, timeout, f"a resolved '{title}' incident", interval=10)
        logger.info(f"incident #{found['id']}: {found['description']}")
        return found["recovery_seconds"]

    @keyword
    def now_iso(self):
        return utcnow().isoformat(timespec="seconds")

    @keyword
    def record_recovery_time(self, scenario, seconds, alert_to_resolved="", notes=""):
        os.makedirs(self.output_dir, exist_ok=True)
        path = os.path.join(self.output_dir, "recovery-times.csv")
        new = not os.path.exists(path)
        with open(path, "a", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            if new:
                writer.writerow(
                    ["run_at_utc", "scenario", "fault_to_recovered_s", "alert_to_resolved_s", "notes"]
                )
            writer.writerow([self.now_iso(), scenario, seconds, alert_to_resolved, notes])
        logger.info(f"{scenario}: recovered in {seconds}s (incident: {alert_to_resolved or 'n/a'}s)")

    # --- safety net ---
    @keyword
    def restore_cluster(self):
        """Teardown: undo any fault a failed test left behind."""
        try:
            self._janitor_exec("chroot", "/host", "rm", "-f", FILL_FILE)
        except AssertionError as exc:
            logger.warn(f"could not remove {FILL_FILE}: {exc}")
        if self.original_image:
            image = self._deployment()["spec"]["template"]["spec"]["containers"][0]["image"]
            if image != self.original_image:
                logger.warn(f"restoring {self.original_image} (was {image})")
                self._kubectl(
                    "-n", NS, "set", "image", f"deployment/{APP}", f"verdant={self.original_image}"
                )
                self._kubectl("-n", NS, "rollout", "status", f"deployment/{APP}", "--timeout=180s")
