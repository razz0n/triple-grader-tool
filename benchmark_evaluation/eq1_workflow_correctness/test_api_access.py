"""
test_api_access.py: checks on what a direct API caller can reach.

Each test pins one rule:
- registration needs the invite code, and with no code configured nobody can register;
- repeated failed sign-ins for one account are refused for 15 minutes;
- the interactive API docs and the OpenAPI schema are not served;
- session IDs outside letters, digits, '_' and '-' are rejected, and the preview page embeds the ID as a JSON string;
- the storage info route needs a token;
- only the owner can download the stored evaluation;
- a non-owner does not receive the owner's email address;
- a session created through the API downloads in every export format;
- tokens are stored only as SHA-256 hashes;
- request bodies over 10 MB are refused;
- refused requests are logged by method and path, never with the query string;
- server log lines mask token values in URLs.
"""

import json
import uuid

# Importing the matrix module first forces isolated local storage before any backend import.
from benchmark_evaluation.eq1_workflow_correctness.test_workflow_matrix import (  # noqa: F401
    auth_context,
    client,
    load_fixture,
)

ANON = {"Authorization": ""}
INVITE = "eval-invite-code"


def _register_body(invite_code=None):
    username = f"inv{uuid.uuid4().hex[:8]}"
    body = {
        "username": username, "name": username, "email": f"{username}@example.com",
        "password": "fixture-password-1", "security_question": "Favourite fixture colour?", "security_answer": "blue",
    }
    if invite_code is not None:
        body["invite_code"] = invite_code
    return body


def _new_session(client) -> str:
    fixture = load_fixture()
    session_id = f"acc_{uuid.uuid4().hex[:8]}"
    fixture["id"] = session_id
    fixture["session_id"] = session_id
    assert client.post("/api/sessions", json=fixture).status_code == 200
    return session_id


def test_registration_requires_the_invite_code(client):
    assert client.post("/api/auth/register", headers=ANON, json=_register_body()).status_code == 403
    assert client.post("/api/auth/register", headers=ANON, json=_register_body("wrong-code")).status_code == 403
    assert client.post("/api/auth/register", headers=ANON, json=_register_body(INVITE)).status_code == 200


def test_registration_is_closed_when_no_invite_code_is_configured(client, monkeypatch):
    monkeypatch.delenv("REGISTRATION_INVITE_CODE", raising=False)
    assert client.post("/api/auth/register", headers=ANON, json=_register_body("")).status_code == 403
    assert client.post("/api/auth/register", headers=ANON, json=_register_body(INVITE)).status_code == 403


def test_failed_logins_are_rate_limited(client):
    body = _register_body(INVITE)
    assert client.post("/api/auth/register", headers=ANON, json=body).status_code == 200
    wrong = {"login": body["username"], "password": "not-the-password"}
    codes = [client.post("/api/auth/login", headers=ANON, json=wrong).status_code for _ in range(11)]
    assert codes[:10] == [401] * 10 and codes[10] == 429
    right = {"login": body["username"], "password": body["password"]}
    assert client.post("/api/auth/login", headers=ANON, json=right).status_code == 429


def test_api_docs_and_schema_are_not_served(client):
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path, headers=ANON).status_code == 404, path


def test_invalid_session_ids_are_rejected(client):
    bad_id = 'X");alert(1);//'
    fixture = load_fixture()
    fixture["id"] = bad_id
    fixture["session_id"] = bad_id
    assert client.post("/api/sessions", json=fixture).status_code == 400
    assert client.get("/api/session/bad%22id").status_code == 400


def test_invalid_session_ids_are_rejected_in_database_mode(client, monkeypatch):
    # Production stores sessions in the database, where the IDs used to reach storage unchecked.
    import backend.main as main_module
    monkeypatch.setattr(main_module, "use_database_storage", lambda: True)
    monkeypatch.setattr(main_module, "load_session_db", lambda _sid: None)
    bad_id = 'X");alert(1);//'
    fixture = load_fixture()
    fixture["id"] = bad_id
    fixture["session_id"] = bad_id
    assert client.post("/api/sessions", json=fixture).status_code == 400
    assert client.get("/api/session/bad%22id").status_code == 400


def test_preview_embeds_the_session_id_as_json(client, auth_context):
    session_id = _new_session(client)
    token = auth_context["owner"]["header"]["Authorization"].split(" ", 1)[1]
    page = client.get(f"/api/preview/{session_id}", params={"token": token}, headers=ANON)
    assert page.status_code == 200
    assert f"encodeURIComponent({json.dumps(session_id)})" in page.text


def test_storage_info_needs_a_token(client):
    assert client.get("/api/storage/info", headers=ANON).status_code == 401
    assert client.get("/api/storage/info").status_code == 200


def test_only_the_owner_downloads_the_stored_evaluation(client, auth_context):
    session_id = _new_session(client)
    rev1 = auth_context["reviewer1"]
    assert client.get(f"/api/evaluate/{session_id}/download/json", headers=rev1["header"]).status_code == 403
    # The owner passes the check; this session has no stored evaluation yet.
    assert client.get(f"/api/evaluate/{session_id}/download/json").status_code == 404


def test_non_owner_does_not_see_the_owner_email(client, auth_context):
    session_id = _new_session(client)
    rev1 = auth_context["reviewer1"]
    view = client.get(f"/api/session/{session_id}", headers=rev1["header"])
    assert view.status_code == 200
    assert "owner_email" not in view.json()


def test_session_created_through_the_api_downloads_in_every_format(client):
    # The fixture stores sentence text under "sentence", not "text".
    session_id = _new_session(client)
    for fmt in ("csv", "json", "xlsx", "docx", "pdf"):
        response = client.get(f"/api/download/{session_id}/{fmt}")
        assert response.status_code == 200, fmt
        assert len(response.content) > 100, fmt


def test_tokens_are_stored_only_as_hashes(client):
    import hashlib
    from backend.auth import load_tokens
    body = _register_body(INVITE)
    assert client.post("/api/auth/register", headers=ANON, json=body).status_code == 200
    login = client.post("/api/auth/login", headers=ANON, json={"login": body["username"], "password": body["password"]})
    token = login.json()["access_token"]
    stored = load_tokens()["tokens"]
    assert token not in stored
    assert hashlib.sha256(token.encode()).hexdigest() in stored
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 200
    client.post("/api/auth/logout", headers={"Authorization": f"Bearer {token}"})
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_oversized_upload_is_refused(client):
    big = b"a,b,c\n" * (2 * 1024 * 1024)  # 12 MB
    response = client.post("/api/upload", files={"file": ("big.csv", big, "text/csv")})
    assert response.status_code == 413


def test_refused_requests_are_logged_without_the_query_string(client, caplog):
    import logging
    with caplog.at_level(logging.WARNING, logger="triplegrader.security"):
        client.get("/api/preview/some_id", params={"token": "secret-token-value"}, headers=ANON)
    assert any("401 GET /api/preview/some_id" in r.getMessage() for r in caplog.records)
    assert "secret-token-value" not in caplog.text


def test_server_logs_mask_tokens_in_urls():
    import logging
    import backend.main  # noqa: F401  (installs the filter on the uvicorn loggers)
    record = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                               ("127.0.0.1:1", "GET", "/api/preview/s1?token=abc123SECRET&x=1", "1.1", 200), None)
    for f in logging.getLogger("uvicorn.access").filters:
        f.filter(record)
    assert "abc123SECRET" not in record.getMessage()
    assert "token=<redacted>&x=1" in record.getMessage()
