"""Regression tests for the end-to-end gap analysis of 2026-11-26: gaps 7, 11 to 16 and 73 to 76.

7   the help chat never indexes or sends a password
11  outside development the key of the repository is refused, and in development it signs nothing
12  the mesh_admin role is granted explicitly, never by the address someone signs up with
13  Governance shows a person the requests and entries their company is part of
14  Admin is for mesh admins only
15  an application's token reaches the contract routes and the read routes of the context graphs only
16  routing leaves out the never-leave datapoints and documents of other companies
73  every package the code imports is pinned in requirements.lock
74  values in app/.env reach the code that reads the environment
76  the image takes no secrets or local state, and docker-compose runs every registered node
"""
from __future__ import annotations

import ast
import asyncio
import json
import os
import re
import sqlite3
import stat
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import jwt
import pytest
import yaml
from fastapi.testclient import TestClient

from api.account_store import AccountStore
from api.auth import API_AUDIENCE, POC_ISSUER, issue_poc_token
from api.main import app
from api.routers import mesh as mesh_router
from services import help_chat
from services.mesh_runtime import load_application_files
from shared import config
from shared.registry import node, node_ids
from tests.mesh_harness import build_mesh

APP = Path(__file__).resolve().parents[1]
PERSON_ROUTES = ["/api/v1/auth/me", "/api/v1/mesh/uploads", "/api/v1/mesh/governance", "/api/v1/mesh/admin",
                 "/api/v1/mesh/dashboard", "/api/v1/mesh/nodes", "/api/v1/mesh/graph"]


def _bearer(claims: dict) -> dict:
    return {"Authorization": f"Bearer {issue_poc_token(claims)}"}


def _person(company: str = "zensar", *roles: str) -> dict:
    return _bearer({"sub": f"{company}-person", "email": f"{company}@example.com", "company": company,
                    "roles": list(roles or ("group_user",))})


def _skillforge() -> dict:
    return _bearer({"sub": "svc:skillforge", "company": "group", "roles": ["context_client", "talent_exporter"],
                    "scope": "neuralmesh.context"})


# ── 7: the help chat ─────────────────────────────────────────────────────────
def test_the_help_index_holds_no_demo_password_and_keeps_the_guides(tmp_path, monkeypatch):
    from scripts.seed_demo_accounts import DEMO_PASSWORD
    (tmp_path / "Check_Guide.html").write_text(f"<h1>Check guide</h1><h2>Sign in</h2><p>Sign in with the account presenter@neuralmesh.local, "
                                               f"password {DEMO_PASSWORD}, then open the page Mesh Nodes.</p>", encoding="utf-8")
    monkeypatch.setattr(help_chat, "PLANNING", tmp_path)
    help_chat.help_index.cache_clear()
    try:
        sections = help_chat.help_index().sections
    finally:
        help_chat.help_index.cache_clear()
    assert not [s.source for s in sections if DEMO_PASSWORD in s.text]
    guides = [s for s in sections if s.source == "Check_Guide.html" and help_chat.REMOVED in s.text]
    assert guides, "the guide is indexed, with the sign-in value removed"
    assert any(s.source.startswith("help_kb/") for s in sections)


def test_redaction_removes_password_like_values_and_keeps_plain_words():
    cases = {
        "( presenter@neuralmesh.local , password Abcdef!2026 ).": "( presenter@neuralmesh.local , password [removed] ).",
        "secret: 3f9a8b7c6d5e": "secret: [removed]",
        "API key `sk-ant-api03-abcdEFGH1234`": "API key [removed]",
        "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyLTEifQ.abcdefghijklmnop": "Bearer [removed]",
        "Password reset is not built.": "Password reset is not built.",
        "Wrong password Sign out, type any other password One error line": "Wrong password Sign out, type any other password One error line",
        "put the secret in `NEURALMESH_CLIENT_SECRET_<ID>`": "put the secret in `NEURALMESH_CLIENT_SECRET_<ID>`",
        "a password of 24 characters": "a password of 24 characters",
    }
    for text, expected in cases.items():
        assert help_chat.redact(text) == expected
    assert help_chat.redact("the value Hunter2-xyz is here", {"Hunter2-xyz"}) == "the value [removed] is here"


def test_a_question_for_the_presenter_password_sends_no_password_to_the_model():
    from scripts.seed_demo_accounts import DEMO_PASSWORD
    calls = []

    class Backend:
        def complete(self, choice, system, user):
            calls.append(system + user)
            return "Ask a mesh admin.", 1, 1

    help_chat.answer("What is the password of the presenter account on the sign-in page?", [], "/auth", backend=Backend())
    assert calls and DEMO_PASSWORD not in calls[0]
    fallback = help_chat.passages_answer(help_chat.help_index().search("presenter password sign-in page"), "test")
    assert DEMO_PASSWORD not in fallback


# ── 11: the signing key ──────────────────────────────────────────────────────
@pytest.mark.parametrize("env", ["staging", "production", "test"])
def test_outside_development_the_repository_key_or_a_short_key_is_refused(env):
    placeholder = config.Settings.model_fields["app_secret_key"].default
    with pytest.raises(ValueError, match="app_secret_key"):
        config.Settings(app_env=env, app_secret_key=placeholder, neuralmesh_admin_emails="ops@example.com")
    with pytest.raises(ValueError, match="app_secret_key"):
        config.Settings(app_env=env, app_secret_key="short-but-not-the-placeholder", neuralmesh_admin_emails="ops@example.com")
    config.Settings(app_env=env, app_secret_key="r" * 40, neuralmesh_admin_emails="ops@example.com")


def test_in_development_the_repository_key_signs_nothing(monkeypatch, tmp_path):
    placeholder = config.Settings.model_fields["app_secret_key"].default
    settings = config.Settings(app_env="development", app_secret_key=placeholder,
                               neuralmesh_database_path=str(tmp_path / "state" / "accounts.db"))
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    config._local_key.cache_clear()
    key = config.signing_key()
    assert key != placeholder and len(key) >= config.KEY_MIN_CHARS
    made = tmp_path / "state" / "signing_key"
    assert made.read_text().strip() == key and stat.S_IMODE(made.stat().st_mode) == 0o600
    config._local_key.cache_clear()
    assert config.signing_key() == key  # every process on the machine reads the same key
    config._local_key.cache_clear()


@pytest.mark.parametrize("given", ["", "short-dev-key"])
def test_in_development_an_empty_or_short_key_falls_back_to_the_machine_key(monkeypatch, tmp_path, given):
    settings = config.Settings(app_env="development", app_secret_key=given, neuralmesh_database_path=str(tmp_path / "accounts.db"))
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    config._local_key.cache_clear()
    try:
        key = config.signing_key()
        assert key != given and len(key) >= config.KEY_MIN_CHARS
        assert (tmp_path / "signing_key").read_text().strip() == key
    finally:
        config._local_key.cache_clear()


def test_a_token_signed_with_the_repository_key_is_refused():
    placeholder = config.Settings.model_fields["app_secret_key"].default
    now = datetime.now(timezone.utc)
    forged = jwt.encode({"sub": "attacker", "company": "zensar", "roles": ["group_user", "mesh_admin"], "iss": POC_ISSUER,
                         "aud": API_AUDIENCE, "iat": now, "exp": now + timedelta(hours=1)}, placeholder, algorithm="HS256")
    client = TestClient(app)
    assert client.get("/api/v1/mesh/admin", headers={"Authorization": f"Bearer {forged}"}).status_code == 401
    assert client.get("/api/v1/context/contract", headers={"Authorization": f"Bearer {forged}"}).status_code == 401


# ── 12: the mesh_admin role ──────────────────────────────────────────────────
@pytest.mark.parametrize("email", ["presenter@neuralmesh.local", "Someone@NeuralMesh.local", "x@demo.neuralmesh.local"])
def test_sign_up_refuses_the_demo_domain(client, email):
    response = client.post("/api/v1/auth/signup", json={"email": email, "password": "long enough password",
                                                        "display_name": "Someone", "company": "zensar"})
    assert response.status_code == 422 and "kept for the local demo accounts" in response.text


@pytest.mark.parametrize("email", ["a@neuralmesh.local.", "a@neuralmesh.local\u200b", "a@neuralmesh.local:25"])
def test_a_closing_dot_or_an_invisible_character_does_not_open_the_demo_domain(client, tmp_path, email):
    response = client.post("/api/v1/auth/signup", json={"email": email, "password": "long enough password",
                                                        "display_name": "Someone", "company": "zensar"})
    assert response.status_code == 422  # not an address the schema takes
    store = AccountStore(tmp_path / "accounts.db")
    with pytest.raises(ValueError, match="kept for the local demo accounts"):
        store.create_user(email=email.split(":")[0], password="long enough password", display_name="S", company="kec")


def test_a_sign_up_with_a_listed_admin_address_gets_no_role(monkeypatch, tmp_path):
    settings = config.Settings(neuralmesh_admin_emails="boss@example.com")
    monkeypatch.setattr("api.account_store.get_settings", lambda: settings)
    store = AccountStore(tmp_path / "accounts.db")  # a new database: nothing to carry over
    user = store.create_user(email="Boss@Example.com", password="long enough password", display_name="Boss", company="kec")
    assert user["roles"] == ["group_user"]
    assert store.authenticate("boss@example.com", "long enough password")["roles"] == ["group_user"]


def test_an_existing_database_keeps_its_admins_once(monkeypatch, tmp_path):
    path = tmp_path / "accounts.db"
    with sqlite3.connect(path) as connection:  # the layout before the role table: users only
        connection.execute("""CREATE TABLE users (user_id TEXT PRIMARY KEY, email TEXT NOT NULL UNIQUE, display_name TEXT NOT NULL,
                              company TEXT NOT NULL, password_salt TEXT NOT NULL, password_hash TEXT NOT NULL,
                              created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        for uid, email in (("u1", "ops@example.com"), ("u2", "member@example.com")):
            connection.execute("INSERT INTO users(user_id,email,display_name,company,password_salt,password_hash) VALUES(?,?,?,?,?,?)",
                               (uid, email, "Person", "ceat", "00", "00"))
    settings = config.Settings(neuralmesh_admin_emails="OPS@example.com, later@example.com")
    monkeypatch.setattr("api.account_store.get_settings", lambda: settings)
    store = AccountStore(path)
    assert store.get_user("u1")["roles"] == ["group_user", "mesh_admin"]
    assert store.get_user("u2")["roles"] == ["group_user"]
    later = store.create_user(email="later@example.com", password="long enough password", display_name="Later", company="kec")
    assert later["roles"] == ["group_user"]  # listed, but signed up after the carry-over
    assert AccountStore(path).get_user(later["user_id"])["roles"] == ["group_user"]


@pytest.mark.parametrize("env", ["staging", "production"])
def test_outside_development_nothing_is_carried_over(monkeypatch, tmp_path, env):
    """An account at a listed address may have been made by anyone through the old sign-up, the demo address too, so
    outside development an operator grants the role by hand after checking whose account it is."""
    path = tmp_path / "accounts.db"
    with sqlite3.connect(path) as connection:
        connection.execute("""CREATE TABLE users (user_id TEXT PRIMARY KEY, email TEXT NOT NULL UNIQUE, display_name TEXT NOT NULL,
                              company TEXT NOT NULL, password_salt TEXT NOT NULL, password_hash TEXT NOT NULL,
                              created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        for uid, email in (("intruder", "presenter@neuralmesh.local"), ("ops", "ops@example.com")):
            connection.execute("INSERT INTO users(user_id,email,display_name,company,password_salt,password_hash) VALUES(?,?,?,?,?,?)",
                               (uid, email, "Person", "ceat", "00", "00"))
    listed = "ops@example.com" if env == "production" else "presenter@neuralmesh.local, ops@example.com"  # production refuses the demo address
    settings = config.Settings(app_env=env, app_secret_key="r" * 40, neuralmesh_admin_emails=listed)
    monkeypatch.setattr("api.account_store.get_settings", lambda: settings)
    store = AccountStore(path)
    assert store.get_user("intruder")["roles"] == ["group_user"] and store.get_user("ops")["roles"] == ["group_user"]
    assert store.grant_role("ops@example.com", "mesh_admin")["roles"] == ["group_user", "mesh_admin"]


def test_an_operator_grants_and_takes_back_the_role(tmp_path):
    store = AccountStore(tmp_path / "accounts.db")
    store.create_user(email="lead@example.com", password="long enough password", display_name="Lead", company="ceat")
    assert store.grant_role("LEAD@example.com", "mesh_admin")["roles"] == ["group_user", "mesh_admin"]
    assert store.revoke_role("lead@example.com", "mesh_admin")["roles"] == ["group_user"]
    with pytest.raises(ValueError, match="No account"):
        store.grant_role("nobody@example.com", "mesh_admin")
    with pytest.raises(ValueError, match="Unknown role"):
        store.grant_role("lead@example.com", "context_client")


def test_the_demo_seed_grants_the_roles_it_names_and_keeps_a_grant_made_by_hand(tmp_path):
    store = AccountStore(tmp_path / "accounts.db")
    admin = store.seed_demo_user(email="presenter@neuralmesh.local", password="p" * 12, display_name="Presenter",
                                 company="zensar", roles=("mesh_admin",))
    assert admin["roles"] == ["group_user", "mesh_admin"]
    expert = store.seed_demo_user(email="kec.expert@neuralmesh.local", password="p" * 12, display_name="Expert", company="kec")
    assert expert["roles"] == ["group_user"]
    store.grant_role("kec.expert@neuralmesh.local", "mesh_admin")
    again = store.seed_demo_user(email="kec.expert@neuralmesh.local", password="p" * 12, display_name="Expert", company="kec")
    assert again["roles"] == ["group_user", "mesh_admin"]  # running the seed again resets the password, not the grant
    with pytest.raises(ValueError, match="reserved"):
        store.seed_demo_user(email="presenter@example.com", password="p" * 12, display_name="P", company="zensar")


def test_the_seed_script_names_the_presenter_as_the_one_admin():
    from scripts.seed_demo_accounts import DEMO_USERS
    assert [u["email"] for u in DEMO_USERS if "mesh_admin" in u.get("roles", ())] == ["presenter@neuralmesh.local"]


# ── 13: governance ───────────────────────────────────────────────────────────
@pytest.fixture
def ledgers(monkeypatch, tmp_path):
    """Two node stores: CEAT holds a request from Zensar and one from KEC, KEC holds one from CEAT."""
    def store(node_id, pending, callers):
        audit = tmp_path / f"{node_id}.jsonl"
        audit.write_text("\n".join(json.dumps({"timestamp": f"2026-11-2{i}T10:00:00Z", "trace_id": f"{node_id}-{i}",
                                               "caller_company": c, "action": "search", "datapoint_id": "E-03",
                                               "decision": "ALLOWED"}) for i, c in enumerate(callers)) + "\n")
        return node_id, SimpleNamespace(pending=lambda: pending, audit_path=audit)

    def request(rid, requester):
        return {"request_id": rid, "requester_sub": f"{requester}-person", "requester_company": requester, "datapoint_id": "E-03",
                "kind": "content", "purpose": "problem_solving", "justification": "x", "requested_at": f"2026-11-26T0{len(rid)}:00:00Z"}

    stores = [store("ceat", [request("c-from-zensar", "zensar"), request("c-from-kec", "kec")], ["zensar", "kec"]),
              store("kec", [request("k-from-ceat", "ceat")], ["ceat"])]
    monkeypatch.setattr(mesh_router, "_node_stores", lambda: stores)


def _governance(headers):
    body = TestClient(app).get("/api/v1/mesh/governance", headers=headers)
    assert body.status_code == 200, body.text
    body = body.json()
    return {p["request_id"] for p in body["pending"]}, {(e["node_id"], e["caller_company"]) for e in body["audit"]}


def test_governance_shows_a_person_only_what_their_company_is_part_of(ledgers):
    assert _governance(_person("kec")) == ({"c-from-kec", "k-from-ceat"}, {("ceat", "kec"), ("kec", "ceat")})
    assert _governance(_person("zensar")) == ({"c-from-zensar"}, {("ceat", "zensar")})
    assert _governance(_person("harrisons")) == (set(), set())
    everything = _governance(_person("zensar", "group_user", "mesh_admin"))
    assert everything == ({"c-from-zensar", "c-from-kec", "k-from-ceat"}, {("ceat", "zensar"), ("ceat", "kec"), ("kec", "ceat")})


def test_the_dashboard_counts_follow_the_same_scope(ledgers, monkeypatch):
    async def no_nodes(user, credentials):
        return {"nodes": []}
    monkeypatch.setattr(mesh_router, "list_mesh_nodes", no_nodes)
    monkeypatch.setattr(mesh_router, "_ingested_records", lambda: [])
    body = TestClient(app).get("/api/v1/mesh/dashboard", headers=_person("zensar")).json()
    assert body["pending_approvals"] == 1


def test_a_busy_ledger_still_shows_a_company_its_own_older_entries(monkeypatch, tmp_path):
    """The latest 40 entries the reader may see, not the latest 40 lines: 59 later calls by Zensar hide nothing of KEC's."""
    audit = tmp_path / "ceat.jsonl"
    callers = ["kec"] + ["zensar"] * 59
    audit.write_text("\n".join(json.dumps({"timestamp": f"2026-11-26T10:{i:02d}:00Z", "trace_id": f"t{i}", "caller_company": c,
                                           "action": "search", "datapoint_id": "E-03", "decision": "ALLOWED"})
                               for i, c in enumerate(callers)) + "\n")
    monkeypatch.setattr(mesh_router, "_node_stores", lambda: [("ceat", SimpleNamespace(pending=lambda: [], audit_path=audit))])
    _, kec = _governance(_person("kec"))
    assert kec == {("ceat", "kec")}
    admin = TestClient(app).get("/api/v1/mesh/governance", headers=_person("zensar", "group_user", "mesh_admin")).json()["audit"]
    assert len(admin) == 40 and {e["caller_company"] for e in admin} == {"zensar"}  # the latest 40 for a mesh admin


def test_a_half_written_or_odd_ledger_line_hides_nothing_else(monkeypatch, tmp_path):
    """A node may be writing its newest line while the page reads: that line, a blank one or a JSON value that is not
    an entry is skipped, and the entries around it still show."""
    audit = tmp_path / "ceat.jsonl"
    entry = lambda i: json.dumps({"timestamp": f"2026-11-26T10:0{i}:00Z", "trace_id": f"t{i}", "caller_company": "kec",  # noqa: E731
                                  "action": "search", "datapoint_id": "E-03", "decision": "ALLOWED"})
    audit.write_text("\n".join([entry(1), "null", "[1]", "", entry(2), '{"timestamp": "2026-11-26T10:5']) + "\n")
    monkeypatch.setattr(mesh_router, "_node_stores", lambda: [("ceat", SimpleNamespace(pending=lambda: [], audit_path=audit))])
    response = TestClient(app).get("/api/v1/mesh/governance", headers=_person("kec"))
    assert response.status_code == 200
    assert [e["trace_id"] for e in response.json()["audit"]] == ["t2", "t1"]


def test_a_ledger_object_with_odd_field_types_does_not_break_the_page(monkeypatch, tmp_path):
    audit = tmp_path / "ceat.jsonl"
    good = json.dumps({"timestamp": "2026-11-26T10:01:00Z", "trace_id": "t1", "caller_company": "kec", "action": "search",
                       "datapoint_id": "E-03", "decision": "ALLOWED"})
    odd = [json.dumps({"caller_company": "kec", "datapoint_id": ["a"], "trace_id": "list-id"}),
           json.dumps({"caller_company": "kec", "timestamp": 5, "trace_id": "number-time"}), "[" * 100000]
    audit.write_text("\n".join([good, *odd]) + "\n")
    monkeypatch.setattr(mesh_router, "_node_stores", lambda: [("ceat", SimpleNamespace(pending=lambda: [], audit_path=audit))])
    client = TestClient(app)
    response = client.get("/api/v1/mesh/governance", headers=_person("kec"))
    assert response.status_code == 200 and "t1" in [e["trace_id"] for e in response.json()["audit"]]
    monkeypatch.setattr(mesh_router, "list_mesh_nodes", _no_nodes)
    monkeypatch.setattr(mesh_router, "_ingested_records", lambda: [])
    assert client.get("/api/v1/mesh/dashboard", headers=_person("kec")).status_code == 200


async def _no_nodes(user, credentials):
    return {"nodes": []}


# ── 14 and 15: Admin, and what an application's token opens ─────────────────
def test_admin_is_for_mesh_admins_only():
    client = TestClient(app)
    assert client.get("/api/v1/mesh/admin", headers=_person("kec")).status_code == 403


class _Nodes:
    """Every node answers, except KEC, whose failure text names an internal address."""
    async def call_node_tool(self, token, node_id, tool, arguments):
        if node_id == "kec":
            raise RuntimeError("connect to http://10.1.2.3:8102 failed")
        return {"status": "healthy"} if tool == "health" else {"schema_version": "1.0.0", "datapoints": []}


def test_node_addresses_and_failure_texts_are_for_mesh_admins_only(monkeypatch):
    monkeypatch.setattr(mesh_router, "_orchestrator", lambda: _Nodes())
    client = TestClient(app)
    person = client.get("/api/v1/mesh/nodes", headers=_person("ceat")).json()["nodes"]
    assert all("port" not in n for n in person) and "10.1.2.3" not in json.dumps(person)
    assert next(n for n in person if n["node_id"] == "kec")["error"] == "The node did not answer."
    admin = client.get("/api/v1/mesh/nodes", headers=_person("ceat", "group_user", "mesh_admin")).json()["nodes"]
    assert all(isinstance(n["port"], int) for n in admin) and "10.1.2.3" in next(n for n in admin if n["node_id"] == "kec")["error"]
    assert not re.search(r"\bport\b", help_chat._registry_section()[0].text)  # the help chat names no node address


def _routes(routes, prefix=""):
    """(method, path, route) of every API route, through the wrappers of included routers."""
    from fastapi.routing import APIRoute
    for route in routes:
        if isinstance(route, APIRoute):
            for method in sorted(route.methods - {"HEAD"}):
                yield method, prefix + route.path, route
        elif hasattr(route, "original_router"):
            yield from _routes(route.original_router.routes, prefix + (getattr(route.include_context, "prefix", "") or ""))
        elif hasattr(route, "routes") and getattr(route, "path", None) is not None and hasattr(route, "app"):
            yield from _routes(route.routes, prefix + route.path)


def _guards(dependant) -> set:
    found = set()
    for sub in dependant.dependencies:
        found.add(sub.call)
        found |= _guards(sub)
    return found


def test_every_route_is_for_a_signed_in_person_unless_it_is_listed_here():
    """A route added later is closed to application tokens by default: only these take one, or no token."""
    from api.auth import require_reader, require_user
    from api.routers.context import require_context_client
    open_routes = {("GET", "/health"), ("POST", "/api/v1/auth/signup"), ("POST", "/api/v1/auth/signin"),
                   ("GET", "/api/v1/auth/companies"), ("POST", "/api/v1/context/token")}
    application = {("GET", "/api/v1/context/contract"), ("POST", "/api/v1/context/{tool}")}
    readers = {("GET", "/api/v1/context-graphs"), ("GET", "/api/v1/context-graphs/sample"), ("POST", "/api/v1/context-graphs/query"),
               ("GET", "/api/v1/context-graphs/{graph_id}"), ("GET", "/api/v1/context-graphs/{graph_id}/view"),
               ("POST", "/api/v1/context-graphs/{graph_id}/query")}
    seen, wrong = set(), []
    for method, path, route in _routes(app.routes):
        key, guards = (method, path), _guards(route.dependant)
        seen.add(key)
        expected = (set() if key in open_routes else {require_context_client} if key in application
                    else {require_reader} if key in readers else {require_user})
        if guards & {require_user, require_reader, require_context_client} != expected:
            wrong.append((method, path))
    assert not wrong, f"routes whose guard is not the expected one: {wrong}"
    assert open_routes | application | readers <= seen and len(seen) > 40


@pytest.mark.parametrize("route", PERSON_ROUTES)
def test_an_application_token_is_refused_on_every_route_a_person_uses(route):
    response = TestClient(app).get(route, headers=_skillforge())
    assert response.status_code == 403 and "signed-in person" in response.json()["detail"]


def test_an_application_token_still_reaches_the_contract_and_reads_context_graphs():
    client = TestClient(app)
    assert client.get("/api/v1/context/contract", headers=_skillforge()).status_code == 200
    assert client.get("/api/v1/context-graphs", headers=_skillforge()).status_code == 200
    assert client.post("/api/v1/context-graphs?check=true", headers=_skillforge(), json={"name": "x"}).status_code == 403
    assert client.delete("/api/v1/context-graphs/cg-00000000", headers=_skillforge()).status_code == 403
    assert client.post("/api/v1/help/chat", headers=_skillforge(), json={"question": "What is a datapoint?"}).status_code == 403


def test_the_pages_get_the_roles_of_the_session_the_routes_check(client):
    """A role granted after the sign-in counts from the next sign-in, so the pages never offer what the routes refuse."""
    from api.routers import auth as auth_router
    email = "lead.person@example.com"
    made = client.post("/api/v1/auth/signup", json={"email": email, "password": "long enough password",
                                                    "display_name": "Lead", "company": "ceat"}).json()
    session = {"Authorization": f"Bearer {made['access_token']}"}
    auth_router._store.grant_role(email, "mesh_admin")
    me = client.get("/api/v1/auth/me", headers=session).json()
    assert me["roles"] == ["group_user"] and me["roles_changed"] is True
    assert client.get("/api/v1/mesh/admin", headers=session).status_code == 403
    fresh = client.post("/api/v1/auth/signin", json={"email": email, "password": "long enough password"}).json()
    renewed = {"Authorization": f"Bearer {fresh['access_token']}"}
    assert client.get("/api/v1/auth/me", headers=renewed).json()["roles"] == ["group_user", "mesh_admin"]
    assert client.get("/api/v1/auth/me", headers=renewed).json()["roles_changed"] is False


def test_a_session_token_without_roles_shows_no_role_on_the_pages(tmp_path):
    from api.routers import auth as auth_router
    user = auth_router._store.create_user(email="no.roles@example.com", password="long enough password", display_name="N", company="kec")
    auth_router._store.grant_role("no.roles@example.com", "mesh_admin")
    me = TestClient(app).get("/api/v1/auth/me", headers=_bearer({"sub": user["user_id"], "company": "kec"})).json()
    assert me["roles"] == [] and me["roles_changed"] is True


# ── 16: routing ──────────────────────────────────────────────────────────────
SECRET = {"ceat:E-01", "ceat:E-01-01", "ceat:E-01-02"}


@pytest.fixture
def mesh_rt(monkeypatch):
    orchestrator, _, mesh = build_mesh()
    load_application_files(mesh)
    mesh.rebuild()
    rt = SimpleNamespace(mesh=mesh, store=mesh.store, orchestrator=orchestrator, export_status={}, group_packs=[])
    monkeypatch.setattr(mesh_router, "runtime", lambda: rt)
    return rt


def _routed(headers) -> set[str]:
    body = TestClient(app).get("/api/v1/mesh/routing", params={"q": "tread compound formulation"}, headers=headers).json()
    return set(body["datapoints"]) | set(body["documents"])


def test_the_routing_route_leaves_out_another_companys_never_leave_ids(mesh_rt):
    assert not _routed(_person("zensar")) & SECRET
    assert SECRET <= _routed(_person("ceat"))
    assert SECRET <= _routed(_person("zensar", "group_user", "mesh_admin"))


def test_an_ask_answer_shows_no_never_leave_id_of_another_company(mesh_rt):
    from services.neuralmesh import build_mesh_graph

    def ask(company, roles=("group_user",)):
        token = issue_poc_token({"sub": f"{company}-person", "company": company, "roles": list(roles)})
        return asyncio.run(build_mesh_graph(mesh_rt.orchestrator).ainvoke({
            "question": "tread compound formulation", "nodes": None, "purpose": "problem_solving", "user_assertion": token,
            "company": company, "roles": list(roles), "trace_id": "gap-16"}))["routing"]

    zensar, ceat = ask("zensar"), ask("ceat")
    assert zensar["method"] == "graph" and "ceat" in zensar["subsidiaries"]  # the node is still asked, and decides
    assert "ceat:E-01" not in zensar["datapoints"] and "ceat:E-01" in ceat["datapoints"]


# ── 73: the lock file ────────────────────────────────────────────────────────
UNUSED = {"shared/llm.py", "api/dependencies.py"}  # template code of the accelerator that no module imports


def _imports() -> dict[str, set[str]]:
    local = {p.name for p in APP.iterdir() if p.is_dir()} | {p.stem for p in APP.glob("*.py")}
    found: dict[str, set[str]] = {}
    for path in APP.rglob("*.py"):
        rel = path.relative_to(APP).as_posix()
        if rel in UNUSED or any(part in {".venv", "node_modules", "__pycache__", "neuralmesh_kb_pack"} for part in path.parts):
            continue
        for item in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = [a.name for a in item.names] if isinstance(item, ast.Import) else \
                [item.module] if isinstance(item, ast.ImportFrom) and item.level == 0 and item.module else []
            for name in names:
                top = name.split(".")[0]
                if top not in sys.stdlib_module_names and top not in local and top not in {"__future__", "tests"}:
                    found.setdefault(top, set()).add(rel)
    return found


def test_every_package_the_code_imports_is_pinned_in_the_lock():
    from importlib.metadata import packages_distributions
    pinned = {re.split(r"[=<>\[ ;]", line.strip())[0].lower().replace("_", "-")
              for line in (APP / "requirements.lock").read_text().splitlines() if line.strip() and not line.startswith("#")}
    dists = packages_distributions()
    missing = {top: sorted(files)[:2] for top, files in _imports().items()
               if not any(d.lower().replace("_", "-") in pinned for d in dists.get(top, []))}
    assert not missing, f"imported but not pinned in requirements.lock: {missing}"
    assert {"pypdf", "python-docx", "lxml"} <= pinned  # the readers of .pdf and .docx uploads


def test_the_unused_template_modules_stay_unused():
    for path in APP.rglob("*.py"):
        if ".venv" in path.parts or "node_modules" in path.parts or path == Path(__file__).resolve():
            continue
        text = path.read_text(encoding="utf-8")
        assert "shared.llm" not in text and "api.dependencies" not in text, path


# ── 74: app/.env reaches the code that reads the environment ─────────────────
def test_a_client_secret_in_the_settings_file_gives_a_token(monkeypatch, tmp_path):
    from api.routers import context as context_router
    secret = "s" * 30
    env = tmp_path / "settings.env"
    env.write_text(f"NEURALMESH_CLIENT_SECRET_SKILLFORGE={secret}\nNEURALMESH_MODEL_POLICY=config/model_policy.dev-standin.json\n")
    for name in ("NEURALMESH_CLIENT_SECRET_SKILLFORGE", "NEURALMESH_MODEL_POLICY"):
        monkeypatch.setenv(name, "x")  # records the value before the test, so teardown restores it
        monkeypatch.delenv(name)
    monkeypatch.setenv("NEURALMESH_ENV_FILE", str(env))
    config.load_env_file()
    assert context_router.client_secret_of("skillforge") == secret
    made = TestClient(app).post("/api/v1/context/token", json={"client_id": "skillforge", "client_secret": secret})
    assert made.status_code == 200 and made.json()["token_type"] == "bearer"
    from services.context import policy
    assert policy.policy_path() == APP / "config" / "model_policy.dev-standin.json"


def test_the_settings_file_never_replaces_a_value_of_the_environment(monkeypatch, tmp_path):
    env = tmp_path / "settings.env"
    env.write_text("NEURALMESH_MODEL_POLICY=config/model_policy.dev-llm.json\n")
    monkeypatch.setenv("NEURALMESH_MODEL_POLICY", "config/model_policy.group-gateway.json")
    monkeypatch.setenv("NEURALMESH_ENV_FILE", str(env))
    config.load_env_file()
    assert os.environ["NEURALMESH_MODEL_POLICY"] == "config/model_policy.group-gateway.json"


def test_the_settings_file_is_app_env_whatever_the_working_folder(monkeypatch, tmp_path):
    monkeypatch.delenv("NEURALMESH_ENV_FILE")
    monkeypatch.chdir(tmp_path)
    assert config.env_file() == APP / ".env"
    monkeypatch.setenv("NEURALMESH_ENV_FILE", "")
    assert config.env_file() is None


def test_a_relative_policy_path_does_not_depend_on_the_working_folder(monkeypatch, tmp_path):
    from services.context import policy
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("NEURALMESH_MODEL_POLICY", "config/model_policy.dev-standin.json")
    assert policy.choice_for("answer").model == "standin-evidence-v1"


def _fresh_process(env_file: Path, code: str, cwd: Path) -> str:
    """Run code in a new Python process started from another folder, with only the given settings file."""
    import subprocess
    env = {k: v for k, v in os.environ.items() if not k.startswith(("NEURALMESH_", "APP_"))}
    env.update({"NEURALMESH_ENV_FILE": str(env_file), "PYTHONPATH": str(APP)})
    done = subprocess.run([sys.executable, "-c", code], cwd=cwd, env=env, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]
    return done.stdout.strip()


def test_the_pack_build_and_the_node_registry_see_the_settings_file(tmp_path):
    """packgen and the registry read the environment without importing shared.config first: shared/__init__.py loads
    the file for them, and a relative path in it is read from the app folder, not from the folder of the process."""
    env = tmp_path / "settings.env"
    env.write_text("NEURALMESH_DATA_PACK=neuralmesh_kb_pack/data_pack\nNEURALMESH_CEAT_PORT=9911\n"
                   "NEURALMESH_GRAPH_DB=state/mesh_graph.db\nNEURALMESH_EMBEDDING_MODEL_DIR=\n")
    out = _fresh_process(env, "import os, knowledge.packgen as p; from shared.registry import node; "
                              "print(p.DATA, node('ceat').url, os.environ['NEURALMESH_GRAPH_DB'], "
                              "'NEURALMESH_EMBEDDING_MODEL_DIR' in os.environ, sep='|')", cwd=tmp_path)
    data, url, graph_db, empty_set = out.splitlines()[-1].split("|")
    assert data == str(APP / "neuralmesh_kb_pack" / "data_pack")
    assert url == "http://127.0.0.1:9911/mcp"
    assert graph_db == str(APP / "state" / "mesh_graph.db")  # anchored to app, not to the folder the process started in
    assert empty_set == "False"  # an empty value counts as not set and never replaces a default


# ── 76: the Docker files ─────────────────────────────────────────────────────
def test_the_image_takes_no_secrets_or_local_state():
    rules = [line.strip() for line in (APP / ".dockerignore").read_text().splitlines() if line.strip() and not line.startswith("#")]
    assert {".env", ".env.*", ".neuralmesh/"} <= set(rules)
    assert rules.index("!.env.example") > rules.index("**/.env.*")  # the exception comes after the rule it undoes


def test_docker_compose_runs_every_registered_node_with_its_own_audience():
    services = yaml.safe_load((APP / "docker-compose.yml").read_text())["services"]
    assert set(node_ids()) | {"api", "gateway", "standin", "ui"} == set(services)
    for node_id in node_ids():
        port = node(node_id).port
        env = services[node_id]["environment"]
        assert services[node_id]["command"] == f"python -m mcp_nodes {node_id}"
        assert env[f"NEURALMESH_{node_id.upper()}_AUDIENCE"] == f"http://{node_id}:{port}"
        for central in ("api", "gateway"):
            assert services[central]["environment"][f"NEURALMESH_{node_id.upper()}_URL"] == f"http://{node_id}:{port}/mcp"
    assert services["api"]["environment"]["NEURALMESH_STANDIN_BASE_URL"] == "http://standin:11435/v1"
    published = [port for service in services.values() for port in service.get("ports", [])]
    assert published and all(port.startswith("127.0.0.1:") for port in published)  # this machine only
    standin = json.loads((APP / "config" / "model_policy.dev-standin.json").read_text())["models"]["standin-local"]
    assert standin["base_url_env"] == "NEURALMESH_STANDIN_BASE_URL"
