"""Verdant Incident Logger API.

Incidents are stored in SQLite (on a PersistentVolume in Kubernetes) so they
survive pod restarts. Automation (the remediator, the deploy script, chaos
tests) logs incidents with ``source: automation`` and closes them by setting
``resolved_at``; the API derives ``recovery_seconds`` from the two timestamps.
"""

import hmac
import os
import sqlite3
from datetime import datetime, timezone

from flask import Flask, g, jsonify, request
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, generate_latest

SOURCES = ("manual", "automation")
MAX_TITLE = 200
MAX_DESCRIPTION = 2000
DEFAULT_LIMIT = 100
MAX_LIMIT = 500

SCHEMA = """
CREATE TABLE IF NOT EXISTS incidents (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    title       TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    source      TEXT NOT NULL DEFAULT 'manual'
                CHECK (source IN ('manual', 'automation')),
    timestamp   TEXT NOT NULL,
    resolved_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_incidents_timestamp ON incidents (timestamp);
"""

INCIDENTS_CREATED = Counter(
    "verdant_incidents_created_total", "Incidents logged", ["source"]
)
INCIDENTS_RESOLVED = Counter(
    "verdant_incidents_resolved_total", "Incidents marked resolved", ["source"]
)
HEALTH_OK = Gauge(
    "verdant_health_ok", "1 if the last health check could reach the database"
)


class BadRequest(Exception):
    pass


def utcnow():
    return datetime.now(timezone.utc)


def to_iso(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_time(value, field):
    """Parse an ISO-8601 timestamp; naive values are treated as UTC."""
    if not isinstance(value, str):
        raise BadRequest(f"'{field}' must be an ISO-8601 string")
    try:
        dt = datetime.fromisoformat(value)
    except ValueError as exc:
        raise BadRequest(f"'{field}' is not a valid ISO-8601 timestamp") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def row_to_dict(row):
    incident = dict(row)
    incident["recovery_seconds"] = None
    if incident["resolved_at"]:
        started = datetime.fromisoformat(incident["timestamp"])
        resolved = datetime.fromisoformat(incident["resolved_at"])
        incident["recovery_seconds"] = round((resolved - started).total_seconds(), 1)
    return incident


def create_app(database_path=None, api_token=None):
    app = Flask(__name__)
    app.config["DATABASE_PATH"] = database_path or os.environ.get(
        "DATABASE_PATH", "incidents.db"
    )
    app.config["API_TOKEN"] = (
        api_token if api_token is not None else os.environ.get("API_TOKEN", "")
    )

    def connect():
        conn = sqlite3.connect(app.config["DATABASE_PATH"], timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    with connect() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
    conn.close()

    def db():
        if "db" not in g:
            g.db = connect()
        return g.db

    @app.teardown_appcontext
    def close_db(_exc):
        conn = g.pop("db", None)
        if conn is not None:
            conn.close()

    @app.errorhandler(BadRequest)
    def bad_request(exc):
        return jsonify({"error": str(exc)}), 400

    def require_token():
        """Writes need a bearer token when API_TOKEN is configured."""
        token = app.config["API_TOKEN"]
        if not token:
            return None
        header = request.headers.get("Authorization", "")
        supplied = header[7:] if header.startswith("Bearer ") else ""
        if not hmac.compare_digest(supplied.encode(), token.encode()):
            return jsonify({"error": "unauthorized"}), 401
        return None

    def json_body():
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise BadRequest("request body must be a JSON object")
        return data

    def fetch(incident_id):
        return db().execute(
            "SELECT * FROM incidents WHERE id = ?", (incident_id,)
        ).fetchone()

    @app.get("/health")
    def health():
        try:
            db().execute("SELECT 1").fetchone()
        except sqlite3.Error:
            HEALTH_OK.set(0)
            return jsonify({"status": "error", "database": "unreachable"}), 503
        HEALTH_OK.set(1)
        return jsonify({"status": "ok"}), 200

    @app.get("/metrics")
    def metrics():
        try:
            db().execute("SELECT 1").fetchone()
            HEALTH_OK.set(1)
        except sqlite3.Error:
            HEALTH_OK.set(0)
        return generate_latest(), 200, {"Content-Type": CONTENT_TYPE_LATEST}

    @app.post("/incidents")
    def create_incident():
        denied = require_token()
        if denied:
            return denied
        data = json_body()

        title = data.get("title", "Untitled")
        description = data.get("description", "")
        source = data.get("source", "manual")
        if not isinstance(title, str) or not title.strip():
            raise BadRequest("'title' must be a non-empty string")
        if not isinstance(description, str):
            raise BadRequest("'description' must be a string")
        if len(title) > MAX_TITLE or len(description) > MAX_DESCRIPTION:
            raise BadRequest(
                f"'title' max {MAX_TITLE} chars, 'description' max {MAX_DESCRIPTION}"
            )
        if source not in SOURCES:
            raise BadRequest(f"'source' must be one of {', '.join(SOURCES)}")

        started = (
            parse_time(data["timestamp"], "timestamp")
            if data.get("timestamp")
            else utcnow()
        )
        resolved = None
        if data.get("resolved_at"):
            resolved = parse_time(data["resolved_at"], "resolved_at")
            if resolved < started:
                raise BadRequest("'resolved_at' cannot be before 'timestamp'")

        conn = db()
        cur = conn.execute(
            "INSERT INTO incidents (title, description, source, timestamp, resolved_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (
                title.strip(),
                description,
                source,
                to_iso(started),
                to_iso(resolved) if resolved else None,
            ),
        )
        conn.commit()
        INCIDENTS_CREATED.labels(source).inc()
        if resolved:
            INCIDENTS_RESOLVED.labels(source).inc()
        return jsonify(row_to_dict(fetch(cur.lastrowid))), 201

    @app.get("/incidents")
    def list_incidents():
        clauses, params = [], []
        source = request.args.get("source")
        if source:
            if source not in SOURCES:
                raise BadRequest(f"'source' must be one of {', '.join(SOURCES)}")
            clauses.append("source = ?")
            params.append(source)
        status = request.args.get("status")
        if status == "open":
            clauses.append("resolved_at IS NULL")
        elif status == "resolved":
            clauses.append("resolved_at IS NOT NULL")
        elif status:
            raise BadRequest("'status' must be 'open' or 'resolved'")
        try:
            limit = int(request.args.get("limit", DEFAULT_LIMIT))
        except ValueError as exc:
            raise BadRequest("'limit' must be an integer") from exc
        limit = max(1, min(limit, MAX_LIMIT))

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = db().execute(
            f"SELECT * FROM incidents {where} ORDER BY timestamp DESC, id DESC LIMIT ?",
            (*params, limit),
        ).fetchall()
        return jsonify([row_to_dict(r) for r in rows]), 200

    @app.get("/incidents/<int:incident_id>")
    def get_incident(incident_id):
        row = fetch(incident_id)
        if row is None:
            return jsonify({"error": "not found"}), 404
        return jsonify(row_to_dict(row)), 200

    @app.patch("/incidents/<int:incident_id>")
    def resolve_incident(incident_id):
        denied = require_token()
        if denied:
            return denied
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            raise BadRequest("request body must be a JSON object")
        row = fetch(incident_id)
        if row is None:
            return jsonify({"error": "not found"}), 404
        if row["resolved_at"]:
            return jsonify({"error": "incident already resolved"}), 409

        resolved = (
            parse_time(data["resolved_at"], "resolved_at")
            if data.get("resolved_at")
            else utcnow()
        )
        if resolved < datetime.fromisoformat(row["timestamp"]):
            raise BadRequest("'resolved_at' cannot be before 'timestamp'")
        conn = db()
        conn.execute(
            "UPDATE incidents SET resolved_at = ? WHERE id = ?",
            (to_iso(resolved), incident_id),
        )
        conn.commit()
        INCIDENTS_RESOLVED.labels(row["source"]).inc()
        return jsonify(row_to_dict(fetch(incident_id))), 200

    return app


if __name__ == "__main__":
    create_app().run(host="0.0.0.0", port=5000)
