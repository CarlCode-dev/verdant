"""Just enough of the Kubernetes API for the remediator, over plain HTTPS with
the pod's service-account token. RBAC limits it to deployments, their scale,
replicasets and pods in the verdant namespace (see k8s/remediator.yaml)."""

import os
from datetime import datetime, timezone

import requests

SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"
REVISION = "deployment.kubernetes.io/revision"


class NotFound(Exception):
    pass


class K8sClient:
    def __init__(self, namespace, base_url=None, token=None, ca_path=None, session=None):
        self.ns = namespace
        if base_url is None:
            host = os.environ["KUBERNETES_SERVICE_HOST"]
            port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
            base_url = f"https://{host}:{port}"
        if token is None:
            with open(f"{SA_DIR}/token", encoding="utf-8") as fh:
                token = fh.read().strip()
        self.base = base_url
        self.http = session or requests.Session()
        self.http.headers["Authorization"] = f"Bearer {token}"
        self.http.verify = ca_path if ca_path is not None else f"{SA_DIR}/ca.crt"

    def _req(self, method, path, **kwargs):
        res = self.http.request(method, f"{self.base}{path}", timeout=10, **kwargs)
        if res.status_code == 404:
            raise NotFound(path)
        res.raise_for_status()
        return res.json()

    def _apps(self, suffix):
        return f"/apis/apps/v1/namespaces/{self.ns}/{suffix}"

    # --- reads ---
    def get_deployment(self, name):
        return self._req("GET", self._apps(f"deployments/{name}"))

    def list_replicasets(self, match_labels):
        selector = ",".join(f"{k}={v}" for k, v in sorted(match_labels.items()))
        return self._req(
            "GET", self._apps("replicasets"), params={"labelSelector": selector}
        )["items"]

    def get_pod(self, name):
        return self._req("GET", f"/api/v1/namespaces/{self.ns}/pods/{name}")

    def get_replicas(self, name):
        return self._req("GET", self._apps(f"deployments/{name}/scale"))["spec"].get(
            "replicas", 0
        )

    # --- writes ---
    def restart_deployment(self, name):
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        body = {
            "spec": {
                "template": {
                    "metadata": {"annotations": {"kubectl.kubernetes.io/restartedAt": stamp}}
                }
            }
        }
        self._req(
            "PATCH",
            self._apps(f"deployments/{name}"),
            json=body,
            headers={"Content-Type": "application/strategic-merge-patch+json"},
        )

    def set_pod_template(self, name, template):
        self._req(
            "PATCH",
            self._apps(f"deployments/{name}"),
            json=[{"op": "replace", "path": "/spec/template", "value": template}],
            headers={"Content-Type": "application/json-patch+json"},
        )

    def scale_deployment(self, name, replicas):
        self._req(
            "PATCH",
            self._apps(f"deployments/{name}/scale"),
            json={"spec": {"replicas": replicas}},
            headers={"Content-Type": "application/merge-patch+json"},
        )


def revision_of(obj):
    return int(obj["metadata"].get("annotations", {}).get(REVISION, "0"))


def owned_replicasets(client, deployment):
    uid = deployment["metadata"]["uid"]
    sets = client.list_replicasets(deployment["spec"]["selector"]["matchLabels"])
    return [
        rs
        for rs in sets
        if any(ref.get("uid") == uid for ref in rs["metadata"].get("ownerReferences", []))
    ]


def current_replicaset(client, deployment):
    rev = revision_of(deployment)
    for rs in owned_replicasets(client, deployment):
        if revision_of(rs) == rev:
            return rs
    return None


def previous_replicaset(client, deployment):
    rev = revision_of(deployment)
    older = [rs for rs in owned_replicasets(client, deployment) if revision_of(rs) < rev]
    return max(older, key=revision_of) if older else None
