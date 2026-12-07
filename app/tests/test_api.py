import pytest

from app import create_app

TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "incidents.db")


@pytest.fixture
def client(db_path):
    return create_app(database_path=db_path, api_token="").test_client()


@pytest.fixture
def secured(db_path):
    return create_app(database_path=db_path, api_token=TOKEN).test_client()


def test_health_ok(client):
    res = client.get("/health")
    assert res.status_code == 200
    assert res.get_json() == {"status": "ok"}


def test_create_and_list_incident(client):
    res = client.post("/incidents", json={"title": "DB slow", "description": "p95 up"})
    assert res.status_code == 201
    body = res.get_json()
    assert body["id"] == 1
    assert body["title"] == "DB slow"
    assert body["source"] == "manual"
    assert body["resolved_at"] is None
    assert body["recovery_seconds"] is None
    assert body["timestamp"].endswith("+00:00")

    listed = client.get("/incidents").get_json()
    assert [i["id"] for i in listed] == [1]


def test_incidents_survive_restart(db_path):
    first = create_app(database_path=db_path, api_token="").test_client()
    first.post("/incidents", json={"title": "persist me"})

    second = create_app(database_path=db_path, api_token="").test_client()
    titles = [i["title"] for i in second.get("/incidents").get_json()]
    assert titles == ["persist me"]


def test_automation_incident_resolve_computes_recovery(client):
    created = client.post(
        "/incidents",
        json={
            "title": "Pod crash-looping",
            "source": "automation",
            "timestamp": "2026-01-01T10:00:00Z",
        },
    ).get_json()
    res = client.patch(
        f"/incidents/{created['id']}", json={"resolved_at": "2026-01-01T10:00:42Z"}
    )
    assert res.status_code == 200
    body = res.get_json()
    assert body["source"] == "automation"
    assert body["resolved_at"] == "2026-01-01T10:00:42+00:00"
    assert body["recovery_seconds"] == 42.0


def test_resolve_defaults_to_now_and_rejects_twice(client):
    created = client.post("/incidents", json={"title": "x"}).get_json()
    first = client.patch(f"/incidents/{created['id']}")
    assert first.status_code == 200
    assert first.get_json()["recovery_seconds"] >= 0
    assert client.patch(f"/incidents/{created['id']}").status_code == 409


def test_create_already_resolved(client):
    res = client.post(
        "/incidents",
        json={
            "title": "logged after the fact",
            "source": "automation",
            "timestamp": "2026-01-01T10:00:00+00:00",
            "resolved_at": "2026-01-01T10:01:30+00:00",
        },
    )
    assert res.status_code == 201
    assert res.get_json()["recovery_seconds"] == 90.0


@pytest.mark.parametrize(
    "payload",
    [
        {"title": ""},
        {"title": 5},
        {"title": "x", "source": "robot"},
        {"title": "x", "timestamp": "not-a-date"},
        {"title": "x" * 201},
        {
            "title": "x",
            "timestamp": "2026-01-01T10:00:00Z",
            "resolved_at": "2026-01-01T09:00:00Z",
        },
    ],
)
def test_create_validation(client, payload):
    assert client.post("/incidents", json=payload).status_code == 400


def test_create_requires_json_object(client):
    assert client.post("/incidents", data="nope").status_code == 400
    assert client.post("/incidents", json=[1, 2]).status_code == 400


def test_filters_and_order(client):
    client.post("/incidents", json={"title": "a", "timestamp": "2026-01-01T00:00:00Z"})
    auto = client.post(
        "/incidents",
        json={"title": "b", "source": "automation", "timestamp": "2026-01-02T00:00:00Z"},
    ).get_json()
    client.patch(f"/incidents/{auto['id']}")

    newest_first = [i["title"] for i in client.get("/incidents").get_json()]
    assert newest_first == ["b", "a"]
    assert [i["title"] for i in client.get("/incidents?source=automation").get_json()] == ["b"]
    assert [i["title"] for i in client.get("/incidents?status=open").get_json()] == ["a"]
    assert [i["title"] for i in client.get("/incidents?status=resolved").get_json()] == ["b"]
    assert len(client.get("/incidents?limit=1").get_json()) == 1
    assert client.get("/incidents?status=bogus").status_code == 400
    assert client.get("/incidents?limit=abc").status_code == 400


def test_get_and_patch_missing(client):
    assert client.get("/incidents/99").status_code == 404
    assert client.patch("/incidents/99").status_code == 404


def test_writes_need_token_when_configured(secured):
    assert secured.post("/incidents", json={"title": "x"}).status_code == 401
    bad = {"Authorization": "Bearer wrong"}
    assert secured.post("/incidents", json={"title": "x"}, headers=bad).status_code == 401
    created = secured.post("/incidents", json={"title": "x"}, headers=AUTH)
    assert created.status_code == 201
    incident_id = created.get_json()["id"]
    assert secured.patch(f"/incidents/{incident_id}").status_code == 401
    assert secured.patch(f"/incidents/{incident_id}", headers=AUTH).status_code == 200
    # reads stay public
    assert secured.get("/incidents").status_code == 200


def test_metrics_exposed(client):
    client.post("/incidents", json={"title": "x", "source": "automation"})
    res = client.get("/metrics")
    assert res.status_code == 200
    text = res.get_data(as_text=True)
    assert "verdant_health_ok 1.0" in text
    assert 'verdant_incidents_created_total{source="automation"}' in text
