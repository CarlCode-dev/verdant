import time
from datetime import datetime, timedelta, timezone

import pytest
import requests

import k8s as kube
from remediator import IncidentLog, Remediator, create_app, parse_ts

NOW = time.time()


def ts(seconds_ago):
    return (
        datetime.fromtimestamp(NOW - seconds_ago, timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def template(image, hash_):
    return {
        "metadata": {"labels": {"app": "verdant", "pod-template-hash": hash_}},
        "spec": {"containers": [{"name": "verdant", "image": image}]},
    }


class FakeK8s:
    """In-memory stand-in for K8sClient with a deployment at revision 2."""

    def __init__(self, current_age=60, revisions=2, replicas=1):
        self.calls = []
        self.replicas = replicas
        self.dep = {
            "metadata": {"name": "verdant", "uid": "dep-uid", "annotations": {kube.REVISION: str(revisions)}},
            "spec": {
                "selector": {"matchLabels": {"app": "verdant"}},
                "template": template(f"dignoscarlito/verdant:v{revisions}", f"h{revisions}"),
            },
        }
        self.sets = [
            {
                "metadata": {
                    "name": f"verdant-h{r}",
                    "annotations": {kube.REVISION: str(r)},
                    "labels": {"app": "verdant", "pod-template-hash": f"h{r}"},
                    "ownerReferences": [{"uid": "dep-uid"}],
                    "creationTimestamp": ts(current_age if r == revisions else 86400),
                },
                "spec": {"template": template(f"dignoscarlito/verdant:v{r}", f"h{r}")},
            }
            for r in range(1, revisions + 1)
        ]
        self.pods = {"verdant-h2-abc": {"metadata": {"labels": {"pod-template-hash": "h2"}}}}

    def get_deployment(self, name):
        return self.dep

    def list_replicasets(self, match_labels):
        return self.sets

    def get_pod(self, name):
        if name not in self.pods:
            raise kube.NotFound(name)
        return self.pods[name]

    def get_replicas(self, name):
        return self.replicas

    def restart_deployment(self, name):
        self.calls.append(("restart", name))

    def set_pod_template(self, name, tpl):
        self.calls.append(("set_template", name, tpl))

    def scale_deployment(self, name, replicas):
        self.calls.append(("scale", name, replicas))


class FakeResponse:
    def __init__(self, status, body=None):
        self.status_code = status
        self._body = body or {}

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))


class FakeSession:
    def __init__(self):
        self.headers = {}
        self.down = False
        self.created = []
        self.patched = []

    def post(self, url, json, timeout):
        if self.down:
            raise requests.ConnectionError("api down")
        self.created.append(json)
        return FakeResponse(201, {"id": len(self.created)})

    def patch(self, url, json, timeout):
        if self.down:
            raise requests.ConnectionError("api down")
        self.patched.append((url, json))
        return FakeResponse(200, {})


@pytest.fixture
def session():
    return FakeSession()


def make(tmp_path, session, **kw):
    k8s = kw.pop("k8s", FakeK8s())
    notes = []
    incidents = IncidentLog("http://api", "tok", session=session)
    rem = Remediator(k8s, incidents, janitor_dir=str(tmp_path), notify=notes.append, clock=lambda: NOW, **kw)
    return rem, k8s, notes


def alert(name, status="firing", fp="fp1", starts=ts(120), ends=None, **labels):
    a = {
        "status": status,
        "fingerprint": fp,
        "labels": {"alertname": name, **labels},
        "annotations": {"summary": f"{name} summary"},
        "startsAt": starts,
        "endsAt": ends or "0001-01-01T00:00:00Z",
    }
    return {"alerts": [a]}


def test_bad_image_rolls_back_and_logs_resolved_incident(tmp_path, session):
    rem, k8s, notes = make(tmp_path, session)
    [res] = rem.handle(alert("VerdantBadImage", pod="verdant-h2-abc", container="verdant"))
    assert res["action"] == "rollback"
    kind, name, tpl = k8s.calls[0]
    assert (kind, name) == ("set_template", "verdant")
    assert tpl["spec"]["containers"][0]["image"] == "dignoscarlito/verdant:v1"
    assert "pod-template-hash" not in tpl["metadata"]["labels"]

    rem.handle(alert("VerdantBadImage", status="resolved", ends=ts(30)))
    assert rem.incidents.drain()
    created = session.created[0]
    assert created["source"] == "automation"
    assert created["title"] == "VerdantBadImage: auto rollback"
    assert created["timestamp"] == ts(120).replace("Z", "+00:00")
    assert session.patched == [("http://api/incidents/1", {"resolved_at": ts(30).replace("Z", "+00:00")})]
    assert session.headers["Authorization"] == "Bearer tok"
    assert notes == []


def test_crashloop_after_recent_deploy_rolls_back(tmp_path, session):
    rem, k8s, _ = make(tmp_path, session, k8s=FakeK8s(current_age=60))
    [res] = rem.handle(alert("VerdantPodCrashLooping", pod="verdant-h2-abc", container="verdant"))
    assert res["action"] == "rollback"


def test_crashloop_on_old_version_restarts(tmp_path, session):
    rem, k8s, _ = make(tmp_path, session, k8s=FakeK8s(current_age=7200))
    [res] = rem.handle(alert("VerdantPodCrashLooping", pod="verdant-h2-abc", container="verdant"))
    assert res["action"] == "restart"
    assert k8s.calls == [("restart", "verdant")]


def test_rollback_without_history_escalates_to_notify(tmp_path, session):
    rem, k8s, notes = make(tmp_path, session, k8s=FakeK8s(revisions=1))
    k8s.pods = {"verdant-h1-abc": {"metadata": {"labels": {"pod-template-hash": "h1"}}}}
    [res] = rem.handle(alert("VerdantBadImage", pod="verdant-h1-abc", container="verdant"))
    assert res["action"] == "notify"
    assert k8s.calls == []
    assert len(notes) == 1
    rem.incidents.drain()
    assert session.created[0]["title"] == "VerdantBadImage: notify only"


def test_stale_pod_alert_is_skipped(tmp_path, session):
    """A pod from a rollout that was already undone (e.g. by CI) must not
    trigger a second undo, which would flip back to the bad version."""
    rem, k8s, _ = make(tmp_path, session)
    k8s.pods["verdant-h1-old"] = {"metadata": {"labels": {"pod-template-hash": "h1"}}}
    for pod in ("verdant-h1-old", "verdant-gone"):
        [res] = rem.handle(alert("VerdantBadImage", fp=pod, pod=pod, container="verdant"))
        assert res["action"] == "skipped"
    assert k8s.calls == []
    assert session.created == []


def test_health_failing_restarts(tmp_path, session):
    rem, k8s, _ = make(tmp_path, session)
    [res] = rem.handle(alert("VerdantHealthFailing"))
    assert res["action"] == "restart"
    assert k8s.calls == [("restart", "verdant")]


def test_scale_up_is_capped(tmp_path, session):
    rem, k8s, notes = make(tmp_path, session, k8s=FakeK8s(replicas=1), max_replicas=2)
    [res] = rem.handle(alert("VerdantHighMemory", pod="verdant-h2-abc", container="verdant"))
    assert res["action"] == "scale-up"
    assert k8s.calls == [("scale", "verdant", 2)]

    k8s.replicas = 2
    [res] = rem.handle(alert("VerdantHighMemory", fp="fp2", pod="verdant-h2-abc", container="verdant"))
    assert res["action"] == "notify"  # cooldown or cap: never above the cap
    assert len(k8s.calls) == 1
    assert len(notes) == 1


def test_disk_cleanup_writes_janitor_request(tmp_path, session):
    rem, _, _ = make(tmp_path, session)
    [res] = rem.handle(alert("NodeDiskAlmostFull", instance="node1", mountpoint="/"))
    assert res["action"] == "clean-disk"
    assert (tmp_path / "request").exists()
    [res] = rem.handle(alert("NodeDiskAlmostFull", fp="fp2", instance="node1"))
    assert res["action"] == "notify"


def test_risky_and_unknown_alerts_only_notify(tmp_path, session):
    rem, k8s, notes = make(tmp_path, session)
    for i, name in enumerate(["NodeMemoryHigh", "SomethingNew"]):
        [res] = rem.handle(alert(name, fp=f"fp{i}"))
        assert res["action"] == "notify"
    assert k8s.calls == []
    assert len(notes) == 2


def test_non_allowlisted_deployment_only_notifies(tmp_path, session):
    rem, k8s, _ = make(tmp_path, session)
    [res] = rem.handle(alert("VerdantPodCrashLooping", pod="remediator-x", container="remediator"))
    assert res["action"] == "notify"
    assert k8s.calls == []


def test_cooldown_stops_repeat_actions(tmp_path, session):
    rem, k8s, notes = make(tmp_path, session)
    rem.handle(alert("VerdantHealthFailing", fp="a"))
    rem.handle(alert("VerdantHealthFailing", status="resolved", fp="a", ends=ts(10)))
    [res] = rem.handle(alert("VerdantHealthFailing", fp="b"))
    assert res["action"] == "notify"
    assert k8s.calls == [("restart", "verdant")]
    assert "already ran" in res["detail"]


def test_repeated_firing_notification_is_ignored(tmp_path, session):
    rem, k8s, _ = make(tmp_path, session)
    rem.handle(alert("VerdantHealthFailing"))
    [res] = rem.handle(alert("VerdantHealthFailing"))
    assert res["action"] == "duplicate"
    assert len(k8s.calls) == 1


def test_incident_calls_wait_for_api_to_come_back(tmp_path, session):
    rem, _, _ = make(tmp_path, session)
    session.down = True
    rem.handle(alert("VerdantHealthFailing"))
    rem.handle(alert("VerdantHealthFailing", status="resolved", ends=ts(5)))
    assert rem.incidents.drain() is False
    assert len(rem.incidents.pending) == 2

    session.down = False
    assert rem.incidents.drain() is True
    assert len(session.created) == 1
    assert session.patched[0][0] == "http://api/incidents/1"


def test_resolved_for_unknown_alert_is_ignored(tmp_path, session):
    rem, _, _ = make(tmp_path, session)
    [res] = rem.handle(alert("VerdantHealthFailing", status="resolved", ends=ts(1)))
    assert res["action"] == "resolved-unknown"
    assert not rem.incidents.pending


def test_parse_ts_handles_nanoseconds_and_zero_time():
    assert parse_ts("2026-01-01T10:00:00.123456789Z") == datetime(
        2026, 1, 1, 10, 0, 0, 123456, tzinfo=timezone.utc
    )
    assert parse_ts("0001-01-01T00:00:00Z") is None
    assert parse_ts("2026-01-01T10:00:00Z") + timedelta(0) == datetime(2026, 1, 1, 10, tzinfo=timezone.utc)


def test_webhook_endpoint(tmp_path, session):
    rem, _, _ = make(tmp_path, session)
    client = create_app(rem, start_worker=False).test_client()
    assert client.get("/healthz").status_code == 200
    assert client.post("/alerts", data="x").status_code == 400
    res = client.post("/alerts", json=alert("VerdantHealthFailing"))
    assert res.status_code == 200
    assert res.get_json()["results"][0]["action"] == "restart"


def test_k8s_client_builds_requests():
    sent = []

    class Session:
        headers = {}
        verify = None

        def request(self, method, url, timeout, **kw):
            sent.append((method, url, kw))
            return FakeResponse(200, {"spec": {"replicas": 1}, "items": []})

    c = kube.K8sClient("verdant", base_url="https://k8s", token="t", ca_path="/ca", session=Session())
    c.restart_deployment("verdant")
    c.scale_deployment("verdant", 2)
    c.list_replicasets({"app": "verdant"})
    assert sent[0][0] == "PATCH"
    assert sent[0][1] == "https://k8s/apis/apps/v1/namespaces/verdant/deployments/verdant"
    assert sent[0][2]["headers"]["Content-Type"] == "application/strategic-merge-patch+json"
    assert sent[1][1].endswith("/deployments/verdant/scale")
    assert sent[1][2]["json"] == {"spec": {"replicas": 2}}
    assert sent[2][2]["params"] == {"labelSelector": "app=verdant"}
    assert Session.headers["Authorization"] == "Bearer t"


def test_scale_up_at_cap_notifies_instead(tmp_path, session):
    rem, k8s, notes = make(tmp_path, session, k8s=FakeK8s(replicas=3), max_replicas=3)
    [res] = rem.handle(alert("VerdantHighMemory", pod="verdant-h2-abc", container="verdant"))
    assert res["action"] == "notify"
    assert "cap" in res["detail"]
    assert k8s.calls == []
