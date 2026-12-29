"""A topic that is not shared shows nowhere to another company: every GET route of the application, the questions, the
searches, the downloads and the tools of the applications are asked before the upload, after it, after sharing and after
closing it again."""
from __future__ import annotations

import json
import re
import sqlite3

from fastapi.testclient import TestClient

from api.auth import issue_poc_token
from api.main import app
from api.routers import context as context_router
from api.routers import mesh as mesh_router
from knowledge import packgen
from mcp_nodes.access_store import AccessStore
from mcp_nodes.server_config import capabilities_payload, load_node_config
from services.context.cache import ANSWER_CACHE, RERANK_CACHE
from services.context_catalogue import CATALOGUE
from tests.mesh_harness import FakeBackend
from tests.test_uploads import DATA, _headers, mesh  # noqa: F401 - mesh is the fixture

MARKS = ("quorvex", "blimsel", "frangit", "plonder", "zibrant", "vexilor")
TOPIC, TITLE, TAG = "Quorvex drill", "Blimsel handover note", "frangit"
TEXT = ("The plonder valve of the Zibrant kiln is closed with a vexilor before restart. Natural rubber storage is checked "
        "against the incoming quality control and supplier quality records, and the shift lead signs.")
QUESTIONS = ("Who closes the plonder valve of the Zibrant kiln before the Quorvex drill?",
             "How is natural rubber storage checked against incoming quality control?")
ADMIN = _headers("ceat", ("group_user", "mesh_admin"))
KEC = _headers("kec")
CLIENT = {"Authorization": "Bearer " + issue_poc_token({"sub": "svc:skillforge", "company": "group", "roles": ["context_client", "talent_exporter"]})}
# what the person's own questions add to the ledgers, and what differs from one call to the next
VOLATILE = {"trace_id", "timestamp", "looked_up_at", "computed_at", "revision", "exports", "audit", "recent_activity", "search_decisions",
            "allowed_decisions", "blocked_decisions", "activity_by_node", "entries", "ms", "latency_ms", "timings", "model_calls", "cached",
            "score"}  # the word statistics of an index count every row, so a score moves by thousandths. The documents and their order do not
# the keys of an answer that repeat what was asked
ECHO = {"question", "query", "q", "understood_as", "input"}


def _clean(value, drop=VOLATILE):
    if isinstance(value, dict):
        return {k: _clean(v, drop) for k, v in value.items() if k not in drop}
    return [_clean(v, drop) for v in value] if isinstance(value, list) else value


def _read(response):
    try:
        return response.status_code, _clean(response.json())
    except ValueError:
        return response.status_code, response.text


def _sweep(client, ids) -> dict:
    """Every way a person of KEC and an application can ask, by name: (status, answer). ``ids`` are those of the topic."""
    mesh_router._DOMAINS_CACHE.clear()
    out = {}
    values = {"node_id": ["ceat"], "graph_id": [ids["topic"]], "doc_id": [ids["doc"]], "entity_id": [ids["doc"], ids["item"], "org:ceat", ids["concept"]]}
    params = {"/api/v1/mesh/routing": [{"q": q} for q in QUESTIONS], "/api/v1/mesh/graph/search": [{"q": q} for q in ("quorvex", "blimsel", "frangit", "natural rubber", "ceat", "topic")],
              "/api/v1/mesh/uploads/json-templates": [{}, {"graph_id": ids["topic"]}]}
    formats = [{}, *({"format": f} for f in ("json", "graphml", "csv", "pack", "cypher", "mermaid"))]
    routes = [p for p, ways in app.openapi()["paths"].items() if "get" in ways]  # so a route added later is asked as well
    assert len(routes) > 25
    for route in routes:
        names = re.findall(r"{(\w+)}", route)
        assert not names or names[0] in values, f"{route}: say here which id of the topic to ask it with"
        for value in values[names[0]] if names else [""]:
            path = route.replace("{%s}" % names[0], value) if names else route
            asked = params.get(route, formats if names and names[0] in ("graph_id", "doc_id") else [{}])
            for query in asked:
                for who, headers in (("kec", KEC), ("application", CLIENT)):
                    out[f"GET {path} {query} {who}"] = _read(client.get(path, params=query, headers=headers))
    posts = [("/api/v1/mesh/query", {"question": q, "purpose": "problem_solving", **({"nodes": nodes} if nodes else {})})
             for q in QUESTIONS for nodes in (None, ["ceat"])]
    posts += [("/api/v1/mesh/experts/search", {"query": q}) for q in (*QUESTIONS, "natural rubber quality")]
    posts += [("/api/v1/context-graphs/query", {"question": q}) for q in QUESTIONS]
    posts += [("/api/v1/mesh/uploads/json-templates/render", {"graph_id": ids["topic"]}),
              (f"/api/v1/mesh/uploads/graphs/{ids['topic']}/description/generate", {}), (f"/api/v1/mesh/uploads/{ids['doc']}/keep", {}),
              (f"/api/v1/mesh/uploads/{ids['doc']}/links/x", {"status": "approved"})]
    for path, body in posts:
        out[f"POST {path} {body}"] = _read(client.post(path, json=body, headers=KEC))
    tools = {"ask": [{"question": q} for q in QUESTIONS], "entity": [{"id": i} for i in values["entity_id"]],
             "related": [{"id": i, "depth": 2} for i in values["entity_id"]], "similar": [{"id": i} for i in values["entity_id"]],
             "role_context": [{"role": "ceat:role/quality-engineer"}], "skill_context": [{"skill": "skill:quality-management"}],
             "learning_sources": [{"skill": "skill:quality-management", "level": "L", "courses": True}],
             "find_mentors": [{"skill": "skill:quality-management"}], "vocabulary_export": [{}], "find_courses": [{"question": q} for q in QUESTIONS],
             "live": [{"id": ids["doc"]}], "inspection_profile": [{"asset": "ceat.finished_tyre"}], "inspection_history": [{"asset": "ceat.finished_tyre"}]}
    writes = {"import", "record_inspection"}
    assert set(CATALOGUE) <= set(tools) | writes, set(CATALOGUE) - set(tools) - writes
    for tool, inputs in tools.items():
        if tool not in CATALOGUE:
            continue
        for inp in inputs:
            for who in ({"subsidiary": "kec", "roles": ["user"], "user_ref": "app:1"}, {"subsidiary": "group", "roles": ["service"]}):
                for purpose in ("learning", "problem_solving", "inspection"):
                    body = {"schema_version": "1.0", "tool": tool, "purpose": purpose, "caller": who, "input": inp}
                    out[f"TOOL {tool} {inp} {who['subsidiary']} {purpose}"] = _read(client.post(f"/api/v1/context/{tool}", json=body, headers=CLIENT))
    return out


def _told(sweep) -> list[str]:
    """The calls whose answer holds a marker word that the call did not send."""
    found = []
    for name, (_, answer) in sweep.items():
        text = json.dumps(_clean(answer, ECHO), ensure_ascii=False).lower()
        found += [f"{name}: {m}" for m in MARKS if m in text and m not in name.lower()]
    return found


def _differs(before, after, ids) -> list[str]:
    """The calls without an id of the topic whose answer is not the one of before the upload."""
    mine = (ids["topic"], ids["doc"], ids["item"])
    return [name for name, answer in after.items() if not any(i in name for i in mine) and answer != before.get(name)]


def test_a_topic_that_is_not_shared_shows_nowhere_to_another_company(mesh, monkeypatch):  # noqa: F811
    monkeypatch.setattr(context_router, "runtime", lambda: mesh)
    mesh.orchestrator.backend = FakeBackend()
    transport = mesh.orchestrator.transport
    node_tool, refresh = transport.call_tool, mesh.refresh_from_nodes

    async def call_tool(url, token, tool, arguments):  # the two tools of the Nodes page, which the test mesh does not have
        config = transport.configs[transport._node(url)]
        if tool == "health":
            return {"status": "healthy"}
        if tool == "describe_capabilities":
            return capabilities_payload(config, transport._caller(token, arguments["purpose"]))
        return await node_tool(url, token, tool, arguments)

    async def read_again():  # a running node reads its changed files by itself
        for node in ("ceat", "kec"):
            transport.configs[node] = config = load_node_config(node, DATA)
            transport.stores[node] = AccessStore(transport.state / node / "grants.db", transport.state / node / "audit.jsonl", config)
        return await refresh()
    monkeypatch.setattr(transport, "call_tool", call_tool)
    monkeypatch.setattr(mesh, "refresh_from_nodes", read_again)
    client = TestClient(app)

    # the start: the packs built as an upload builds them, without any upload, also none left by an earlier test
    for node, domain in (("ceat", "engineering"), ("ceat", "corporate"), ("kec", "corporate")):
        with sqlite3.connect(DATA / node / "index.db") as rows:  # an earlier test's records are deleted, its rows are not
            rows.execute("DELETE FROM idx WHERE doc_id LIKE ?", (f"{node}:%-U%",))
        packgen.rebuild_domain_pack(node, domain)
    import asyncio
    asyncio.run(read_again())
    concept = "concept:incoming-quality-control"
    assert concept in mesh.mesh.graph
    ids = {"topic": "g-00000000", "doc": "ceat:F-00-U001", "item": "ceat:F-00", "concept": concept}
    before = _sweep(client, ids)

    added = client.post("/api/v1/mesh/uploads", data={"graph_name": TOPIC, "title": TITLE, "tags": TAG, "synthetic": "true"},
                        files={"file": ("zibrant_note.txt", TEXT.encode(), "text/plain")}, headers=ADMIN)
    assert added.status_code == 201, added.text
    record = added.json()
    assert record["document"]["concepts"], "the file names known concepts, so routing and counts would take it up"
    ids = {"topic": record["context_graph"]["id"], "doc": record["document"]["id"], "item": record["document"]["datapoint"], "concept": concept}
    mine = client.get(f"/api/v1/mesh/uploads/graphs/{ids['topic']}", headers=_headers("ceat"))
    assert mine.status_code == 200 and "Blimsel" in mine.text

    ANSWER_CACHE.clear()  # so the model is asked again, and what it is given can be read
    RERANK_CACHE.clear()
    asked = len(mesh.orchestrator.backend.calls)
    closed = _sweep(client, ids)
    assert _told(closed) == []
    prompts = " ".join(prompt for _, prompt in mesh.orchestrator.backend.calls[asked:]).lower()
    for question in QUESTIONS:
        prompts = prompts.replace(question.lower(), "")
    assert prompts and not [m for m in MARKS if m in prompts]  # nor does a model read it for another company
    assert _differs(before, closed, ids) == []

    route = f"/api/v1/mesh/uploads/graphs/{ids['topic']}/sharing"
    assert client.put(route, json={"audience": "group"}, headers=ADMIN).status_code == 200
    ask = {"question": QUESTIONS[0], "purpose": "problem_solving", "nodes": ["ceat"]}
    assert "vexilor" in client.post("/api/v1/mesh/query", json=ask, headers=KEC).text
    shared = _sweep(client, ids)
    assert "Blimsel" in json.dumps(shared[f"GET /api/v1/mesh/uploads/graphs/{ids['topic']} {{}} kec"])

    assert client.put(route, json={"audience": "company"}, headers=ADMIN).status_code == 200
    again = _sweep(client, ids)
    assert _told(again) == []
    assert _differs(before, again, ids) == []
