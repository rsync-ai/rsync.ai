#!/usr/bin/env python3
"""A Kafka Connect refusal reaches the user with Kafka Connect's reason.

v0.3.0 release test (MySQL CDC): Start failed with "debezium start failed: create
failed: HTTP 400" and nothing else. The reason Kafka Connect gave ("Connector
configuration is invalid and contains the following 1 error(s): ...") went into a
`body` field no caller reads; the pipeline page, the run error and the
orchestrator log all showed the bare status code.

The class: an upstream refusal reported by its status code alone. Every Kafka
Connect write that can be refused (create, config update, delete, resume) now
puts the reason into `error`, scrubbed of the secrets the request carried (the
literal values, even when the config sent holds ${file:...} references) and cut
to a bounded length. The read-only GETs send nothing to refuse and are unchanged.

Run: python3 -m pytest test_kafka_connect_refusal_reason.py -q
"""
import json

import connector

_REASON = (
    "Connector configuration is invalid and contains the following 1 error(s):\n"
    "Unable to connect: Access denied for user 'svc'@'10.0.0.5' (using password: YES)\n"
    "You can also find the above list of errors at the endpoint "
    "`/connector-plugins/{connectorType}/config/validate`"
)


class _Resp:
    def __init__(self, status_code, text=""):
        self.status_code = status_code
        self.text = text

    def json(self):
        return json.loads(self.text)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _Connect:
    def __init__(self, post=None, delete=None, state="RUNNING", resume=None, config_put=None):
        self._post, self._delete, self._state, self._resume = post, delete, state, resume
        self._config_put = config_put

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, json=None, **k):
        return self._post

    def delete(self, url, **k):
        return self._delete

    def get(self, url, **k):
        if url.endswith("/config"):
            return _Resp(200, "{}")
        return _Resp(200, '{"connector": {"state": "%s"}, "tasks": []}' % self._state)

    def put(self, url, json=None, **k):
        if url.endswith("/resume"):
            return self._resume
        if url.endswith("/config") and self._config_put is not None:
            return self._config_put
        return _Resp(200)


def _srv(fake):
    srv = connector.DebeziumConnector()
    srv._client = lambda: fake
    return srv


def _start(fake, password="s3cret-pw"):
    return _srv(fake).debezium_start_sync({
        "database_type": "mysql",
        "connector_name": "cdc-abc12345",
        "db_host": "db.example.com",
        "db_user": "svc",
        "db_password": password,
        "db_name": "app",
        "tables": ["app.users"],
        "cdc_mode": "initial",
        "snapshot_mode": "initial",
    })


def test_a_refused_create_names_kafka_connects_reason():
    out = _start(_Connect(post=_Resp(400, json.dumps({"error_code": 400, "message": _REASON}))))
    assert out["success"] is False, out
    assert out["error"].startswith("create failed: HTTP 400"), out["error"]
    assert "Access denied for user" in out["error"], (
        "the run error says only the status code; Kafka Connect's reason is lost: " + out["error"])


def test_a_non_json_refusal_body_is_named_too():
    out = _start(_Connect(post=_Resp(500, "Request timed out waiting for the herder")))
    assert out["success"] is False
    assert "herder" in out["error"], out["error"]


def test_the_reason_never_carries_a_secret_the_request_did():
    body = json.dumps({"error_code": 400, "message": "Invalid value s3cret-pw for configuration database.password"})
    out = _start(_Connect(post=_Resp(400, body)))
    assert "s3cret-pw" not in out["error"], out["error"]
    assert "s3cret-pw" not in json.dumps(out), out


def test_the_reason_is_bounded():
    out = _start(_Connect(post=_Resp(400, json.dumps({"error_code": 400, "message": "x" * 10000}))))
    assert len(out["error"]) < 700, len(out["error"])


def test_a_refused_delete_names_the_reason():
    out = _srv(_Connect(delete=_Resp(409, json.dumps({"error_code": 409, "message": "Cannot complete request because of a conflicting operation (e.g. worker rebalance)"})))).debezium_stop_sync({"connector_name": "cdc-abc12345"})
    assert out["success"] is False
    assert "worker rebalance" in out["error"], out["error"]


def test_a_refused_config_update_is_a_classifiable_error_with_the_reason():
    # Start of an existing connector (409) whose config changed PUTs the new config.
    # A refused PUT used to raise, which /mcp turned into an HTTP 500 carrying only
    # httpx's status line.
    fake = _Connect(post=_Resp(409), config_put=_Resp(400, json.dumps({"error_code": 400, "message": _REASON})))
    out = _start(fake)
    assert out["success"] is False, out
    assert out["error"].startswith("config update failed: HTTP 400"), out["error"]
    assert "Access denied for user" in out["error"], out["error"]


def test_with_secrets_externalized_the_reason_still_masks_the_password(tmp_path, monkeypatch):
    # With DEBEZIUM_SECRETS_DIR set the config sent to Kafka Connect carries a
    # ${file:...} reference, not the password. Kafka Connect resolves it, so its
    # reason can still quote the literal: the scrub must use the literal.
    monkeypatch.setenv("DEBEZIUM_SECRETS_DIR", str(tmp_path))
    body = json.dumps({"error_code": 400, "message": "Invalid value s3cret-pw for configuration database.password"})
    out = _start(_Connect(post=_Resp(400, body)))
    assert out["success"] is False, out
    assert "Invalid value" in out["error"], out["error"]
    assert "s3cret-pw" not in json.dumps(out), out


def test_a_refused_resume_names_the_reason():
    fake = _Connect(post=_Resp(409), state="STOPPED",
                    resume=_Resp(500, json.dumps({"error_code": 500, "message": "Request cannot be completed because a rebalance is expected"})))
    out = _start(fake)
    assert out["success"] is False
    assert "refused to resume" in out["error"] and "rebalance is expected" in out["error"], out["error"]
