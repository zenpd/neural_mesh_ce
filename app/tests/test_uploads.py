"""Uploaded inputs: a mesh admin's file becomes a document of a catalogue item in a named context graph, reaches the
node's pack, its keyword rows and the central graph, and the graph part around it can be searched and downloaded. An
input that belongs to no one company goes to the shared node, read by every company."""
from __future__ import annotations

import json
import os
import sqlite3
from io import BytesIO
from zipfile import ZipFile, ZIP_DEFLATED
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from api.auth import issue_poc_token
from api.main import app
from api.routers import mesh as mesh_router
from mcp_nodes.auth import CallerContext
from mcp_nodes.search import search_node
from mcp_nodes.server import export_graph_node, load_node_config
from tests.mesh_harness import build_mesh

DATA = Path(os.environ["NEURALMESH_DATA_PACK"])


@pytest.fixture
def mesh(monkeypatch):
    orchestrator, transport, graph = build_mesh()
    service = CallerContext("svc:mesh-registry", "group", frozenset({"mesh_service"}), "problem_solving")

    async def refresh():  # the real refresh asks the node processes: here the node config is read again from the files
        out = {}
        for node in ("ceat", "kec", "others"):
            counts = graph.load_node_export(export_graph_node(load_node_config(node, DATA), service))
            out[node] = f"loaded {counts['entities']} entities, {counts['relationships']} relationships"
        graph.rebuild()
        return out

    rt = SimpleNamespace(mesh=graph, store=graph.store, orchestrator=orchestrator, export_status={}, group_packs=[], refresh_from_nodes=refresh)
    monkeypatch.setattr(mesh_router, "runtime", lambda: rt)
    mesh_router._graph.cache_clear()
    for node in ("ceat", "kec", "others"):
        for folder in ("contributions", "added_items"):
            for path in (DATA / node / folder).glob("*.json"):
                path.unlink()
    return rt


def _headers(company="zensar", roles=("group_user",)):
    token = issue_poc_token({"sub": f"u-{company}", "email": f"{company}@example.com", "company": company, "roles": list(roles)})
    return {"Authorization": f"Bearer {token}"}


ADMIN = _headers("zensar", ("group_user", "mesh_admin"))


def _upload(client, text: str, **fields):
    data = {"node_id": "ceat", "datapoint": "E-03", "kind": "note", "title": "Storage note from the plant", "tags": "storage, rubber", **fields}
    return client.post("/api/v1/mesh/uploads", data=data, files={"file": ("plant_note.txt", text.encode(), "text/plain")}, headers=ADMIN)


def test_upload_auto_matches_ceat_storage_topic_and_preview_returns_topics(mesh):
    client = TestClient(app)
    response = _upload(client, "Natural-rubber storage is off the floor in the covered warehouse.")
    assert response.status_code == 201, response.text
    assert response.json()["document"]["topics"] == ["ceat:topic/raw-material-storage"]

    preview = client.get(
        "/api/v1/mesh/routing",
        params={"q": "What are natural-rubber storage practices?"},
        headers=ADMIN,
    )
    assert preview.status_code == 200
    assert any(
        topic["id"] == "ceat:topic/raw-material-storage"
        for topic in preview.json()["topics"]
    )


def test_an_uploaded_text_becomes_a_document_of_the_item_in_the_pack_the_index_and_the_graph(mesh):
    client = TestClient(app)
    concept = next(d["label"] for n, d in mesh.mesh.graph.nodes(data=True) if d.get("type") == "Concept" and d.get("label"))
    text = (f"Natural rubber lots are kept off the floor and used first in, first out. {concept} is checked at receipt. "
            "A lot stored for more than ninety days gets an ageing check before mixing. " * 3)
    response = _upload(client, text)
    assert response.status_code == 201, response.text
    body = response.json()
    doc_id = body["document"]["id"]
    assert doc_id == "ceat:E-03-U001" and body["status"] == "accepted" and "body" not in body["document"]
    assert body["document"]["summary"].startswith("Natural rubber lots") and body["document"]["tags"] == ["storage", "rubber"]
    assert body["upload"]["format"] == "text" and body["upload"]["by_role"] == "Mesh admin"
    assert body["rebuild"]["pack_id"] == "ceat.engineering" and body["rebuild"]["index_rows"] == 1  # E-03 is summary-only: one row
    # the pack on disk carries the document, and index.db carries its summary row under the item's mode
    pack = json.loads((DATA / "ceat" / "packs" / "engineering" / "pack.json").read_text())
    assert any(d["id"] == doc_id and d["kind"] == "note" for d in pack["documents"])
    rows = sqlite3.connect(DATA / "ceat" / "index.db").execute("SELECT mode, dp FROM idx WHERE doc_id = ?", (doc_id,)).fetchall()
    assert rows == [("SUM", "E-03")]
    # the graph has the document, its item and the concept it mentions
    g = mesh.mesh.graph
    assert g.nodes[doc_id]["type"] == "Document" and g.nodes[doc_id]["datapoint"] == "ceat:E-03"
    mentioned = {b for a, b, d in g.out_edges(doc_id, data=True) if d["type"] == "MENTIONS"}
    assert mentioned and all(g.nodes[c]["label"] for c in mentioned)
    assert set(body["concept_matches"]) == mentioned and set(body["concept_matches"].values()) <= {"phrase", "words", "tag"}
    assert any(g.nodes[c]["label"] == concept and body["concept_matches"][c] == "phrase" for c in mentioned)
    graph = body["graph"]
    types = {n["type"] for n in graph["nodes"]}
    assert graph["centre"] == doc_id and {"Document", "Datapoint", "Concept", "Subsidiary"} <= types
    # the list shows it with its sharing rule, in the graph
    listed = client.get("/api/v1/mesh/uploads", headers=ADMIN).json()
    item = next(u for u in listed["uploads"] if u["document"]["id"] == doc_id)
    assert item["in_graph"] is True and item["sharing"]["ceiling"] == "SUM" and item["sharing"]["never_leave"] is False
    assert "note" in listed["kinds"] and listed["export_formats"][:6] == ["json", "graphml", "csv", "pack", "cypher", "mermaid"]
    # a second upload under the same item gets the next number
    second = client.post(
        "/api/v1/mesh/uploads",
        data={"node_id": "ceat", "datapoint": "E-03", "kind": "note", "title": "Second note", "tags": "storage, rubber"},
        files={"file": ("plant_note_copy.txt", (text + " A separate note with distinct content.").encode(), "text/plain")},
        headers=ADMIN,
    )
    assert second.json()["document"]["id"] == "ceat:E-03-U002"


def test_upload_dates_are_full_by_default_and_unchanged_retries_keep_the_original_date(mesh, monkeypatch):
    from services import uploads

    class FrozenDateTime(datetime):
        current = datetime(2026, 1, 2, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz=None):
            return cls.current

    monkeypatch.setattr(uploads, "datetime", FrozenDateTime)
    client = TestClient(app)
    text = "Natural rubber storage guidance remains unchanged between upload attempts. " * 2
    first = _upload(client, text).json()
    assert first["document"]["version"] == "2026-01-02"
    FrozenDateTime.current = datetime(2027, 5, 6, tzinfo=timezone.utc)
    retry = _upload(client, text).json()
    assert retry["ingestion"]["outcome"] == "UNCHANGED"
    assert retry["document"]["version"] == "2026-01-02"
    revised = _upload(client, text + " A newly added inspection step applies. ", version="2026-03").json()
    assert revised["document"]["version"] == "2026-03"


def test_automatic_upload_deduplication_metadata_updates_revisions_and_graph_scoping(mesh):
    client = TestClient(app)
    original = "Rubber lots are stored in the covered bay and checked before mixing. " * 2
    first = _upload(client, original, title="Automatic storage note", graph_name="Automatic graph").json()
    assert first["ingestion"] == {
        "outcome": "INDEXED",
        "source_id": f"auto:{first['document']['id']}",
        "revision_number": 1,
    }
    graph_id = first["context_graph"]["id"]
    retry = _upload(client, original, title="Automatic storage note", graph_id=graph_id).json()
    assert retry["ingestion"]["outcome"] == "UNCHANGED"
    assert retry["document"]["id"] == first["document"]["id"]

    same_text = original.replace("  ", " ").replace("bay and", "bay  and")
    updated = _upload(client, same_text, title="Renamed storage note", graph_id=graph_id).json()
    assert updated["ingestion"]["outcome"] == "METADATA_UPDATED"
    assert updated["document"]["id"] == first["document"]["id"]
    assert updated["document"]["title"] == "Renamed storage note"

    revised = _upload(
        client,
        "Updated rubber storage guidance now requires a climate-controlled bay. " * 2,
        title="Renamed storage note",
        graph_id=graph_id,
    ).json()
    assert revised["ingestion"]["outcome"] == "NEW_REVISION"
    assert revised["ingestion"]["revision_number"] == 2
    assert revised["document"]["supersedes"] == first["document"]["id"]

    removed = client.delete(f"/api/v1/mesh/uploads/{first['document']['id']}", headers=ADMIN)
    assert removed.status_code == 200, removed.text
    next_revision = _upload(
        client,
        "Updated again: rubber storage guidance now requires a daily bay temperature check. " * 2,
        title="Renamed storage note",
        graph_id=graph_id,
    ).json()
    assert next_revision["ingestion"]["revision_number"] == 3
    assert next_revision["document"]["supersedes"] == revised["document"]["id"]

    other_graph = _upload(
        client,
        "A distinct file body about rubber lots and the covered bay inspection process. " * 2,
        title="Renamed storage note",
        graph_name="Separate graph",
    ).json()
    assert other_graph["context_graph"]["id"] != graph_id
    assert other_graph["document"]["id"] not in {first["document"]["id"], revised["document"]["id"], next_revision["document"]["id"]}
    assert other_graph["ingestion"]["revision_number"] == 1


def test_the_same_file_for_a_second_graph_is_a_document_of_that_graph(mesh):
    client = TestClient(app)
    text = "Natural rubber lots are kept off the floor and used first in, first out. " * 2
    first = _upload(client, text, graph_name="Graph one").json()
    second = _upload(client, text, graph_name="Graph two").json()
    assert second["ingestion"]["outcome"] == "INDEXED" and second["context_graph"]["name"] == "Graph two"
    assert second["document"]["id"] != first["document"]["id"]
    names = {g["name"] for g in client.get("/api/v1/mesh/uploads", headers=ADMIN).json()["graphs"]}
    assert {"Graph one", "Graph two"} <= names


def test_source_id_retries_are_idempotent_and_changed_content_becomes_a_revision(mesh):
    client = TestClient(app)
    source_id = "ceat:plant:E-03:rubber-storage"
    original = ("Natural rubber lots are stored off the floor and issued first in, first out. "
                "The receiving team checks each lot before mixing. " * 3)

    first = _upload(client, original, source_id=source_id, version="2026-03").json()
    retry = _upload(client, original, source_id=source_id, version="2026-03").json()
    assert first["ingestion"] == {"outcome": "INDEXED", "source_id": source_id, "revision_number": 1}
    assert retry["document"]["id"] == first["document"]["id"]
    assert retry["ingestion"]["outcome"] == "UNCHANGED" and "rebuild" not in retry

    revised_text = ("Updated guidance: natural rubber lots are now stored in a temperature-controlled area. "
                    "The receiving team checks each lot before mixing. " * 3)
    revised = _upload(client, revised_text, source_id=source_id, version="2026-04").json()
    assert revised["document"]["id"] != first["document"]["id"]
    assert revised["document"]["supersedes"] == first["document"]["id"]
    assert revised["ingestion"] == {"outcome": "NEW_REVISION", "source_id": source_id, "revision_number": 2}

    pack = json.loads((DATA / "ceat" / "packs" / "engineering" / "pack.json").read_text())
    docs = {doc["id"]: doc for doc in pack["documents"]}
    assert first["document"]["id"] in docs
    assert docs[revised["document"]["id"]]["supersedes"] == first["document"]["id"]

    from mcp_nodes.search import search_node

    config = load_node_config("ceat", DATA)
    caller = CallerContext("user-1", "CEAT", frozenset({"group_user"}), "problem_solving")
    current = search_node(config, caller, "off the floor rubber lots", "problem_solving")
    historical = search_node(config, caller, "show the old version off the floor rubber lots", "problem_solving")
    current_docs = {result["doc_id"].split("#", 1)[0] for result in current["results"]}
    historical_docs = {result["doc_id"].split("#", 1)[0] for result in historical["results"]}
    assert first["document"]["id"] not in current_docs
    assert first["document"]["id"] in historical_docs


def test_remove_old_revision_relinks_child_and_keeps_child_searchable(mesh, monkeypatch):
    from mcp_nodes.search import search_node
    from services import uploads

    real_rebuild = uploads.packgen.rebuild_domain_pack

    def rebuild_without_vectors(node, domain, build_vectors=True):
        return real_rebuild(node, domain, build_vectors=False)

    monkeypatch.setattr(uploads.packgen, "rebuild_domain_pack", rebuild_without_vectors)
    client = TestClient(app)
    source_id = "ceat:plant:E-03:remove-old-revision"
    first = _upload(
        client,
        "Natural rubber lots are stored off the floor and issued first in, first out. " * 2,
        source_id=source_id,
        version="2026-03",
    ).json()
    second = _upload(
        client,
        "Updated rubber storage guidance: lots use a climate-controlled bay before mixing. " * 2,
        source_id=source_id,
        version="2026-04",
    ).json()
    first_id, second_id = first["document"]["id"], second["document"]["id"]
    assert second["document"]["supersedes"] == first_id

    response = client.delete(f"/api/v1/mesh/uploads/{first_id}", headers=ADMIN)

    assert response.status_code == 200, response.text
    assert json.loads((DATA / "ceat" / "contributions" / f"{first_id.split(':', 1)[1]}.json").read_text())["status"] == "removed"
    child_path = DATA / "ceat" / "contributions" / f"{second_id.split(':', 1)[1]}.json"
    assert "supersedes" not in json.loads(child_path.read_text())["document"]

    pack = json.loads((DATA / "ceat" / "packs" / "engineering" / "pack.json").read_text())
    assert second_id in {doc["id"] for doc in pack["documents"]}
    assert first_id not in {doc["id"] for doc in pack["documents"]}
    config = load_node_config("ceat", DATA)
    caller = CallerContext("user-1", "CEAT", frozenset({"group_user"}), "problem_solving")
    result = search_node(config, caller, "climate-controlled bay before mixing", "problem_solving")
    assert any(item["doc_id"].split("#", 1)[0] == second_id for item in result["results"])


def test_failed_old_revision_removal_restores_all_contribution_json(mesh, monkeypatch):
    from knowledge.validator import PackCheckFailed
    from services import uploads

    real_rebuild = uploads.packgen.rebuild_domain_pack

    def rebuild_without_vectors(node, domain, build_vectors=True):
        return real_rebuild(node, domain, build_vectors=False)

    monkeypatch.setattr(uploads.packgen, "rebuild_domain_pack", rebuild_without_vectors)
    client = TestClient(app)
    source_id = "ceat:plant:E-03:remove-rollback"
    first = _upload(
        client,
        "Natural rubber lots are stored off the floor and issued first in, first out. " * 2,
        source_id=source_id,
        version="2026-03",
    ).json()
    second = _upload(
        client,
        "Updated rubber storage guidance: lots use a climate-controlled bay before mixing. " * 2,
        source_id=source_id,
        version="2026-04",
    ).json()
    records = sorted((DATA / "ceat" / "contributions").glob("*.json"))
    before_records = {path: path.read_bytes() for path in records}
    pack_path = DATA / "ceat" / "packs" / "engineering" / "pack.json"
    index_path = DATA / "ceat" / "index.db"
    before_pack, before_index = pack_path.read_bytes(), index_path.read_bytes()

    def fail_validation(*args, **kwargs):
        raise PackCheckFailed("Pack validation failed: simulated removal validation failure")

    monkeypatch.setattr(uploads.packgen, "validate_packs", fail_validation)
    response = client.delete(f"/api/v1/mesh/uploads/{first['document']['id']}", headers=ADMIN)

    assert response.status_code == 409
    assert "simulated removal validation failure" in response.json()["detail"]
    assert {path: path.read_bytes() for path in records} == before_records
    assert pack_path.read_bytes() == before_pack
    assert index_path.read_bytes() == before_index
    assert json.loads((DATA / "ceat" / "contributions" / f"{second['document']['id'].split(':', 1)[1]}.json").read_text())[
        "document"]["supersedes"] == first["document"]["id"]


def test_rebuild_updates_index_scope_and_vectors_before_publishing_pack(mesh, monkeypatch):
    from knowledge import packgen

    contribution_dir = DATA / "ceat" / "contributions"
    doc_id = "ceat:E-03-PHASE2-ORDER"
    (contribution_dir / "E-03-PHASE2-ORDER.json").write_text(json.dumps({
        "status": "accepted",
        "synthetic": True,
        "document": {
            "id": doc_id,
            "datapoint": "ceat:E-03",
            "title": "Phase two ordering check",
            "kind": "note",
            "version": "2026-12",
            "tags": ["storage"],
            "topics": ["ceat:topic/raw-material-storage"],
            "summary": "A pack build indexes this storage ordering check.",
            "body": "A pack build indexes this storage ordering check.",
        },
    }), encoding="utf-8")

    pack_path = DATA / "ceat" / "packs" / "engineering" / "pack.json"
    original_pack = pack_path.read_bytes()
    index_path = DATA / "ceat" / "index.db"
    events = []
    real_write_rows = packgen.write_index_rows
    real_sync = packgen.sync_index_scope
    real_replace = packgen.os.replace

    def write_rows(node, pack):
        result = real_write_rows(node, pack)
        events.append("index")
        return result

    def sync_scope(path, documents, datapoint_domain, superseded_by):
        result = real_sync(path, documents, datapoint_domain, superseded_by)
        events.append("scope")
        return result

    def build_vectors(self, rows, pack_embedding_model=None):
        events.append("vectors")
        return len(rows)

    def replace(src, dst):
        if Path(dst) == pack_path:
            connection = sqlite3.connect(index_path)
            try:
                assert connection.execute("SELECT 1 FROM idx WHERE doc_id = ?", (doc_id,)).fetchone()
                assert connection.execute(
                    "SELECT domain, is_current FROM idx_scope WHERE doc_id = ?", (doc_id,)
                ).fetchone() == ("engineering", 1)
                assert connection.execute(
                    "SELECT topic_id FROM idx_scope_topics WHERE doc_id = ?", (doc_id,)
                ).fetchone() == ("ceat:topic/raw-material-storage",)
            finally:
                connection.close()
            assert events == ["index", "scope", "vectors"]
            assert pack_path.read_bytes() == original_pack
            events.append("pack")
        return real_replace(src, dst)

    monkeypatch.setattr(packgen, "write_index_rows", write_rows)
    monkeypatch.setattr(packgen, "sync_index_scope", sync_scope)
    monkeypatch.setattr(packgen.embedder, "available", lambda: True)
    monkeypatch.setattr(packgen.VectorIndex, "build", build_vectors)
    monkeypatch.setattr(packgen.os, "replace", replace)

    packgen.rebuild_domain_pack("ceat", "engineering", build_vectors=True)

    assert events == ["index", "scope", "vectors", "pack"]
    assert not (pack_path.parent / ".pack.json.tmp").exists()
    assert any(doc["id"] == doc_id for doc in json.loads(pack_path.read_text())["documents"])


def test_downloads_in_each_format_carry_the_graph_part(mesh):
    client = TestClient(app)
    doc_id = _upload(client, "Rubber storage is covered and ventilated, and lots are issued first in, first out, every day.").json()["document"]["id"]
    base = f"/api/v1/mesh/uploads/{doc_id}/graph"
    assert client.get(base, headers=ADMIN).json()["centre"] == doc_id
    as_json = client.get(base, params={"format": "json"}, headers=ADMIN)
    assert as_json.headers["content-disposition"].endswith('.json"') and any(n["id"] == doc_id for n in as_json.json()["nodes"])
    graphml = client.get(base, params={"format": "graphml"}, headers=ADMIN)
    assert graphml.headers["content-type"].startswith("application/xml") and f'<node id="{doc_id}">' in graphml.text and "IN_DATAPOINT" in graphml.text
    csv = client.get(base, params={"format": "csv"}, headers=ADMIN).text.splitlines()
    assert csv[0] == "kind,id,type,label,subsidiary,source,target,status" and any(line.startswith(f"node,{doc_id},Document") for line in csv)
    pack = client.get(base, params={"format": "pack"}, headers=ADMIN).json()
    assert pack["format"] == "neuralmesh.knowledge-pack" and pack["documents"][0]["id"] == doc_id and pack["documents"][0]["body"]
    assert client.get(base, params={"format": "xlsx"}, headers=ADMIN).status_code == 400


def test_only_a_mesh_admin_uploads_and_a_bad_upload_is_refused_with_its_reason(mesh):
    client = TestClient(app)
    text = "Rubber storage is covered and ventilated, and lots are issued first in, first out, every day."
    refused = client.post("/api/v1/mesh/uploads", data={"node_id": "ceat", "datapoint": "E-03"},
                          files={"file": ("n.txt", text.encode(), "text/plain")}, headers=_headers("ceat"))
    assert refused.status_code == 403
    assert _upload(client, text, datapoint="Z-99").status_code == 422
    assert "catalogue item" in _upload(client, text, datapoint="Z-99").json()["detail"]
    assert "live item" in _upload(client, text, datapoint="F-04").json()["detail"]
    assert "At least 40" in _upload(client, "short").json()["detail"]
    assert "not a document kind" in _upload(client, text, kind="memo").json()["detail"]
    assert "source ID" in _upload(client, text, source_id="x" * 201).json()["detail"]
    pack = json.dumps({"format": "neuralmesh.knowledge-pack", "pack": {}})
    sent = client.post("/api/v1/mesh/uploads", data={"node_id": "ceat", "datapoint": "E-03"},
                       files={"file": ("p.json", pack.encode(), "application/json")}, headers=ADMIN)
    assert sent.status_code == 422 and "import tool" in sent.json()["detail"]
    malformed = client.post("/api/v1/mesh/uploads", data={"node_id": "ceat", "datapoint": "E-03"},
                            files={"file": ("x.xlsx", b"1234" * 20, "application/octet-stream")}, headers=ADMIN)
    assert malformed.status_code == 422 and "Excel workbook could not be read" in malformed.json()["detail"]
    unsupported = client.post("/api/v1/mesh/uploads", data={"node_id": "ceat", "datapoint": "E-03"},
                              files={"file": ("x.xls", b"1234" * 20, "application/octet-stream")}, headers=ADMIN)
    assert unsupported.status_code == 422 and ".xls is not read" in unsupported.json()["detail"]
    assert not list((DATA / "ceat" / "contributions").glob("*.json"))  # nothing kept
    items = client.get("/api/v1/mesh/uploads/items/ceat", headers=ADMIN).json()["items"]
    assert any(i["code"] == "E-01" and i["never_leave"] for i in items) and any(i["code"] == "E-03" and i["ceiling"] == "SUM" for i in items)


@pytest.mark.parametrize(
    ("filename", "content", "expected_format"),
    [
        ("maintenance.pptx", "powerpoint", "powerpoint"),
        ("maintenance.xlsx", "excel", "excel"),
    ],
)
def test_single_upload_accepts_powerpoint_and_excel(mesh, monkeypatch, filename, content, expected_format):
    from services import uploads
    from tests.test_rag_chunking import excel_bytes, powerpoint_bytes

    monkeypatch.setattr(uploads, "extract_record", lambda *args: None)
    data = powerpoint_bytes(body=f"Single upload marker for {content} content.") if content == "powerpoint" else excel_bytes([
        ("Maintenance", [["Asset", "Status"], ["PUMP-SINGLE", f"Single upload marker for {content} content."]])
    ])
    response = TestClient(app).post(
        "/api/v1/mesh/uploads",
        data={"node_id": "others", "datapoint": "G-01", "kind": "note", "title": f"Invented {content} upload",
              "synthetic": "true"},
        files={"file": (filename, data, "application/octet-stream")},
        headers=ADMIN,
    )

    assert response.status_code == 201, response.text
    assert response.json()["upload"]["format"] == expected_format
    assert response.json()["synthetic"] is True


def test_office_upload_text_uses_the_existing_rag_index_search_and_citation(mesh, monkeypatch):
    from mcp_nodes import knowledge_view
    from mcp_nodes.auth import CallerContext
    from mcp_nodes.server import load_node_config
    from mcp_nodes.search import search_node
    from services import uploads
    from tests.test_rag_chunking import excel_bytes, powerpoint_bytes

    monkeypatch.setattr(uploads, "extract_record", lambda *args: None)
    monkeypatch.setattr(knowledge_view.embedder, "available", lambda: False)
    files = [
        ("slide_deck.pptx", powerpoint_bytes(
            title="Invented slide search example",
            body="The cyan pump valve must be inspected before restart. SLIDE-SEARCH-771.",
        )),
        ("worksheet.xlsx", excel_bytes([
            ("Invented pump worksheet", [
                ["Asset", "Procedure", "Marker"],
                ["Pump 9", "Inspect the return valve before restart", "SHEET-SEARCH-882"],
            ]),
        ])),
    ]
    saved_ids = []
    try:
        for filename, data in files:
            saved = uploads.add_upload(
                mesh,
                {"company": "Zensar"},
                "others",
                "G-01",
                "note",
                f"Invented {filename} search test",
                filename,
                data,
                build_vectors=False,
                synthetic=True,
            )
            saved_ids.append(saved["document"]["id"])

        config = load_node_config("others", DATA)
        caller = CallerContext("office-format-rag-test", "KEC", frozenset({"group_user"}), "problem_solving")
        expected = (
            ("SLIDE-SEARCH-771", "Slide 1: Invented slide search example", saved_ids[0]),
            ("SHEET-SEARCH-882", "Sheet: Invented pump worksheet | Row: 2", saved_ids[1]),
        )
        for marker, context, doc_id in expected:
            result = search_node(config, caller, marker, "problem_solving", mode="RAG")["results"]
            hit = next(item for item in result if item["doc_id"].startswith(doc_id + "#"))
            assert marker in hit["text"] and context in hit["text"]
            assert hit["citation"] == f"Others · G-01 · {doc_id.split(':', 1)[1]}"
    finally:
        for doc_id in saved_ids:
            uploads.remove_upload("others", doc_id, {"company": "Zensar", "roles": ["mesh_admin"]}, build_vectors=False)


def test_a_document_under_a_never_leave_item_is_shown_to_its_company_and_admins_only(mesh):
    client = TestClient(app)
    text = "The compound recipe trial of March changed the carbon black grade and the cure time, and the result is recorded here."
    body = _upload(client, text, datapoint="E-01", title="Compound trial of March").json()
    doc_id = body["document"]["id"]
    assert body["rebuild"]["index_rows"] == 1  # a never-leave item keeps the title only in the index
    assert client.get(f"/api/v1/mesh/uploads/{doc_id}/graph", headers=_headers("ceat")).status_code == 200
    assert client.get(f"/api/v1/mesh/uploads/{doc_id}/graph", headers=_headers("kec")).status_code == 404
    assert client.get(f"/api/v1/mesh/graph/entity/{doc_id}", headers=_headers("kec")).status_code == 404
    found_by = lambda company: [r["id"] for r in client.get("/api/v1/mesh/graph/search", params={"q": "compound trial"}, headers=_headers(company)).json()["results"]]  # noqa: E731
    assert doc_id in found_by("ceat") and doc_id not in found_by("kec")
    own = client.get("/api/v1/mesh/uploads", headers=_headers("ceat")).json()["uploads"]
    assert any(u["document"]["id"] == doc_id and u["sharing"]["never_leave"] for u in own)
    assert client.get("/api/v1/mesh/uploads", headers=_headers("kec")).json()["uploads"] == []


def test_graph_search_finds_entities_by_label_alias_and_tag_with_their_sharing_rule(mesh):
    client = TestClient(app)
    results = client.get("/api/v1/mesh/graph/search", params={"q": "natural rubber"}, headers=_headers("kec")).json()
    assert results["results"] and results["by_vector"] is False
    first = results["results"][0]
    assert first["type"] in ("Concept", "Document") and first["matched"] in ("label", "alias or tag")
    doc = next(r for r in results["results"] if r["type"] == "Document")
    assert doc["sharing"]["ceiling"] in ("SUM", "RAG", "MD") and doc["sharing"]["company"] == doc["subsidiary"]
    assert isinstance(doc["connections"], dict)
    by_code = client.get("/api/v1/mesh/graph/search", params={"q": "E-03"}, headers=_headers("kec")).json()["results"]
    assert any(r["type"] == "Datapoint" and r["sharing"]["code"] == "E-03" for r in by_code)
    assert client.get("/api/v1/mesh/graph/search", params={"q": "   "}, headers=_headers("kec")).json()["results"] == []
    entity = client.get(f"/api/v1/mesh/graph/entity/{first['id']}", headers=_headers("kec")).json()
    assert entity["id"] == first["id"] and isinstance(entity["related"], dict) and entity["related"]


def test_a_removed_upload_leaves_the_pack_the_index_and_the_graph_and_its_record_stays(mesh):
    client = TestClient(app)
    doc_id = _upload(client, "Rubber storage is covered and ventilated, and lots are issued first in, first out, every day.").json()["document"]["id"]
    assert client.delete(f"/api/v1/mesh/uploads/{doc_id}", headers=_headers("ceat")).status_code == 403
    gone = client.delete(f"/api/v1/mesh/uploads/{doc_id}", headers=ADMIN)
    assert gone.status_code == 200 and gone.json()["status"] == "removed"
    pack = json.loads((DATA / "ceat" / "packs" / "engineering" / "pack.json").read_text())
    assert not any(d["id"] == doc_id for d in pack["documents"])
    assert sqlite3.connect(DATA / "ceat" / "index.db").execute("SELECT count(*) FROM idx WHERE doc_id = ?", (doc_id,)).fetchone()[0] == 0
    assert doc_id not in mesh.mesh.graph or mesh.mesh.graph.nodes[doc_id].get("retired")
    listed = client.get("/api/v1/mesh/uploads", headers=ADMIN).json()["uploads"]
    assert any(u["document"]["id"] == doc_id and u["status"] == "removed" and u["removed"]["by_role"] == "Mesh admin" for u in listed)
    assert client.delete(f"/api/v1/mesh/uploads/ceat:E-03-U999", headers=ADMIN).status_code == 404


def test_markdown_layout_marks_are_not_words():
    from services.uploads import extract_text, summary_of
    text, fmt = extract_text("note.md", b"# Bale storage check\n\nThe store team checked **every** lot.\n\n## Found\n\n- Three lots were old.\n- Two bales were torn.\n")
    assert fmt == "markdown"
    assert text.startswith("Bale storage check\n\nThe store team checked every lot.")
    assert "#" not in text and "**" not in text and "\n- " not in text
    assert summary_of(text).startswith("Bale storage check The store team checked every lot.")


def test_joined_letters_of_a_pdf_or_word_file_are_read_as_their_letters():
    """A PDF or Word file often stores "fi", "fl" and "ff" as one joined letter. Kept as it is, "first" would be read
    as "rst", so the search would miss the word and the phrase "first 100 days" would link no concept."""
    import networkx as nx

    from services.uploads import concepts_in, extract_text
    text, _ = extract_text("review.txt", "The \ufb01rst 100 days: the \ufb01eld of\ufb01ce is on the \ufb02oor, with sta\ufb00 and wa\ufb04es.".encode())
    assert text == "The first 100 days: the field office is on the floor, with staff and waffles."
    graph = nx.DiGraph()
    graph.add_node("concept:acquisition-integration", type="Concept", label="Acquisition integration", aliases=["first 100 days"])
    rt = SimpleNamespace(mesh=SimpleNamespace(graph=graph))
    assert concepts_in(rt, text) == {"concept:acquisition-integration": "phrase"}


def test_an_upload_opens_a_named_context_graph_and_a_second_upload_adds_to_it(mesh):
    client = TestClient(app)
    concept = next(d["label"] for n, d in mesh.mesh.graph.nodes(data=True) if d.get("type") == "Concept" and d.get("label"))
    text = (f"Natural rubber lots are kept off the floor and used first in, first out. {concept} is checked at receipt. "
            "A lot stored for more than ninety days gets an ageing check before mixing.")
    first = _upload(client, text, graph_name="Plant 2 storage review").json()
    ref = first["context_graph"]
    assert ref["id"].startswith("g-") and ref["name"] == "Plant 2 storage review" and first["company"] == "CEAT"
    second = _upload(client, text + " The bales of the second store are checked the same way.", title="Second store", graph_id=ref["id"]).json()
    assert second["context_graph"] == ref
    listed = client.get("/api/v1/mesh/uploads", headers=ADMIN).json()
    graph = next(g for g in listed["graphs"] if g["id"] == ref["id"])
    assert graph == {"id": ref["id"], "name": "Plant 2 storage review", "inputs": 2, "removed": 0, "nodes": ["ceat"], "companies": ["CEAT"],
                     "latest": max(first["upload"]["at"], second["upload"]["at"])}
    assert listed["graphs"][0]["id"] == ref["id"]  # newest first
    # the context graph is the union of the two parts: one company, one item, two documents, each shared concept once
    view = client.get(f"/api/v1/mesh/uploads/graphs/{ref['id']}", headers=ADMIN).json()
    assert view["name"] == ref["name"] and set(view["documents"]) == {first["document"]["id"], second["document"]["id"]}
    assert view["counts"]["Document"] == 2 and view["counts"]["Datapoint"] == 1 and view["counts"]["Subsidiary"] == 1
    shared_concept = next(n for n in view["nodes"] if n["type"] == "Concept" and n["label"] == concept)
    assert sum(1 for e in view["edges"] if e["target"] == shared_concept["id"] and e["type"] == "MENTIONS") == 2
    pack = client.get(f"/api/v1/mesh/uploads/graphs/{ref['id']}", params={"format": "pack"}, headers=ADMIN).json()
    assert {d["id"] for d in pack["documents"]} == set(view["documents"]) and all(d["body"] for d in pack["documents"])
    csv = client.get(f"/api/v1/mesh/uploads/graphs/{ref['id']}", params={"format": "csv"}, headers=ADMIN)
    assert csv.headers["content-disposition"] == 'attachment; filename="context_graph_Plant_2_storage_review.csv"'
    assert sum(1 for line in csv.text.splitlines() if ",Document," in line) == 2
    # a taken name is refused whatever its case, an unknown id cannot be added to, and a graph without inputs is not found
    taken = _upload(client, text, title="Third", graph_name="plant 2 STORAGE review")
    assert taken.status_code == 422 and "exists" in taken.json()["detail"]
    missing = _upload(client, text, title="Third", graph_id="g-00000000")
    assert missing.status_code == 422 and "no context graph" in missing.json()["detail"]
    assert client.get("/api/v1/mesh/uploads/graphs/g-00000000", headers=ADMIN).status_code == 404
    assert "at most 80" in _upload(client, text, title="Third", graph_name="x" * 81).json()["detail"]
    # without a graph, an upload is its own graph, named after its title
    alone = _upload(client, text + " This separate note uses a different inspection sequence.", title="A note on its own").json()
    assert alone["context_graph"]["name"] == "A note on its own" and alone["context_graph"]["id"] != ref["id"]


def test_dropping_a_context_graph_removes_every_input_and_keeps_the_records(mesh):
    client = TestClient(app)
    first = _upload(client, "Rubber storage is covered and ventilated, and lots are issued first in, first out, every day.", graph_name="Storage across the group").json()
    ref = first["context_graph"]
    second = _upload(client, "Every store keeps the oldest bale in front and the newest at the back, so the issue is first in, first out.",
                     node_id="others", datapoint="G-01", title="Shared storage note", graph_id=ref["id"]).json()
    assert second["node_id"] == "others" and second["company"] == "Others" and second["sharing"]["shared"] is True
    assert second["rebuild"]["pack_id"] == "others.general" and second["rebuild"]["index_rows"] == 1  # G-01 shares the full text: one chunk
    assert client.delete(f"/api/v1/mesh/uploads/graphs/{ref['id']}", headers=_headers("ceat")).status_code == 403
    dropped = client.delete(f"/api/v1/mesh/uploads/graphs/{ref['id']}", headers=ADMIN)
    assert dropped.status_code == 200, dropped.text
    body = dropped.json()
    assert body["graph"] == ref and {r["document"]["id"] for r in body["removed"]} == {first["document"]["id"], second["document"]["id"]}
    assert body["rebuilt"] == ["ceat.engineering", "others.general"] and set(body["refresh"]) == {"ceat", "others"}
    for node, domain, doc_id in (("ceat", "engineering", first["document"]["id"]), ("others", "general", second["document"]["id"])):
        pack = json.loads((DATA / node / "packs" / domain / "pack.json").read_text())
        assert not any(d["id"] == doc_id for d in pack["documents"])
        rows = sqlite3.connect(DATA / node / "index.db").execute("SELECT count(*) FROM idx WHERE doc_id = ? OR doc_id LIKE ?", (doc_id, doc_id + "#%")).fetchone()[0]
        assert rows == 0
        assert doc_id not in mesh.mesh.graph or mesh.mesh.graph.nodes[doc_id].get("retired")
    listed = client.get("/api/v1/mesh/uploads", headers=ADMIN).json()
    graph = next(g for g in listed["graphs"] if g["id"] == ref["id"])
    assert graph["inputs"] == 0 and graph["removed"] == 2 and graph["nodes"] == [] and graph["companies"] == []
    assert all(u["status"] == "removed" and u["removed"]["by_role"] == "Mesh admin" for u in listed["uploads"] if u["context_graph"]["id"] == ref["id"])
    assert client.get(f"/api/v1/mesh/uploads/graphs/{ref['id']}", headers=ADMIN).status_code == 404
    # a second drop removes nothing more and rebuilds the packs again, an unknown id is not found
    again = client.delete(f"/api/v1/mesh/uploads/graphs/{ref['id']}", headers=ADMIN).json()
    assert again["removed"] == [] and again["rebuilt"] == ["ceat.engineering", "others.general"] and again["failed"] == {}
    assert client.delete("/api/v1/mesh/uploads/graphs/g-00000000", headers=ADMIN).status_code == 404
    # the name of a dropped graph is free again, and its id can still be added to
    again = _upload(client, "A new note on covered storage, ventilation and first in, first out issue of the lots.", title="Again", graph_name="Storage across the group").json()
    assert again["context_graph"]["id"] != ref["id"]
    revived = _upload(client, "A later note added to the dropped graph, on the same covered storage rule.", title="Later", graph_id=ref["id"]).json()
    assert revived["context_graph"] == ref


def test_a_shared_input_is_listed_to_every_company_and_found_in_the_search_with_its_rule(mesh):
    from shared.registry import node as registered_node

    client = TestClient(app)
    text = "Group travel policy, shared: every trip over two nights is booked through the group desk, and the itinerary is attached to the expense claim."
    body = _upload(client, text, node_id="others", datapoint="G-01", title="Group travel policy", kind="policy", tags="travel", graph_name="Group policies").json()
    doc_id = body["document"]["id"]
    assert doc_id == "others:G-01-U001" and body["sharing"]["shared"] is True
    for company in ("kec", "ceat"):
        own = client.get("/api/v1/mesh/uploads", headers=_headers(company)).json()
        assert any(u["document"]["id"] == doc_id and u["sharing"]["shared"] and u["sharing"]["ceiling"] == "RAG" and u["company"] == "Others" for u in own["uploads"])
        assert any(g["name"] == "Group policies" and g["companies"] == ["Others"] for g in own["graphs"])
        assert client.get(f"/api/v1/mesh/uploads/{doc_id}/graph", headers=_headers(company)).status_code == 200
    found = client.get("/api/v1/mesh/graph/search", params={"q": "travel policy"}, headers=_headers("kec")).json()["results"]
    hit = next(r for r in found if r["id"] == doc_id)
    assert hit["company"] == "Others" and hit["sharing"]["shared"] is True and hit["sharing"]["ceiling"] == "RAG"
    entity = client.get(f"/api/v1/mesh/graph/entity/{doc_id}", headers=_headers("kec")).json()
    assert entity["company"] == "Others" and entity["sharing"]["shared"] is True
    items = client.get("/api/v1/mesh/uploads/items/others", headers=ADMIN).json()["items"]
    assert items == [{"code": "G-01", "title": "Shared inputs of the group", "ceiling": "RAG", "never_leave": False, "owner_role": "Mesh admin", "domain": "general"}]
    # the shared node is registered as shared, a question never names it, and nobody signs up for it
    assert registered_node("others").shared is True and registered_node("ceat").shared is False
    assert mesh.mesh.graph.nodes["org:others"]["shared"] is True and mesh.mesh.graph.nodes["org:others"]["label"] == "Others"
    assert mesh.mesh.resolve("What do the others do about travel claims?")["named_subsidiaries"] == []
    assert mesh.mesh.resolve("What does CEAT do about travel claims?")["named_subsidiaries"] == ["ceat"]
    assert "others" not in {c["id"] for c in client.get("/api/v1/auth/companies").json()["companies"]}


def test_a_pack_download_carries_only_what_the_person_may_read(mesh):
    client = TestClient(app)
    text = "Natural rubber lots are kept off the floor and used first in, first out, and a lot older than ninety days gets an ageing check."
    own = _upload(client, text, graph_name="Pack download check").json()
    shared = _upload(client, "A shared storage note with the same first in, first out rule, read by every company.", node_id="others", datapoint="G-01",
                     title="Shared rule", graph_id=own["context_graph"]["id"]).json()
    doc_id, shared_id, gid = own["document"]["id"], shared["document"]["id"], own["context_graph"]["id"]
    # the mesh admin and the own company get the text, another company gets the summary of a summary item and the text of a shared input
    for headers in (ADMIN, _headers("ceat")):
        docs = client.get(f"/api/v1/mesh/uploads/{doc_id}/graph", params={"format": "pack"}, headers=headers).json()["documents"]
        assert docs[0]["id"] == doc_id and docs[0]["body"].startswith("Natural rubber lots")
    docs = client.get(f"/api/v1/mesh/uploads/{doc_id}/graph", params={"format": "pack"}, headers=_headers("kec")).json()["documents"]
    assert docs[0]["id"] == doc_id and "body" not in docs[0] and docs[0]["summary"].startswith("Natural rubber lots")
    pack = {d["id"]: d for d in client.get(f"/api/v1/mesh/uploads/graphs/{gid}", params={"format": "pack"}, headers=_headers("kec")).json()["documents"]}
    assert set(pack) == {doc_id, shared_id} and "body" not in pack[doc_id] and pack[shared_id]["body"].startswith("A shared storage note")
    pack = {d["id"]: d for d in client.get(f"/api/v1/mesh/uploads/graphs/{gid}", params={"format": "pack"}, headers=ADMIN).json()["documents"]}
    assert pack[doc_id]["body"] and pack[shared_id]["body"]


def test_a_drop_whose_rebuild_fails_names_the_pack_and_a_second_drop_repairs_it(mesh, monkeypatch):
    from services import uploads

    client = TestClient(app)
    first = _upload(client, "Rubber storage is covered and ventilated, and lots are issued first in, first out, every day.", graph_name="Repair check").json()
    gid = first["context_graph"]["id"]
    second = _upload(client, "A shared note on covered storage and first in, first out issue, kept for every company.", node_id="others", datapoint="G-01",
                     title="Shared note", graph_id=gid).json()
    real = uploads.packgen.rebuild_domain_pack

    def failing(node, domain, build_vectors=True):
        if node == "others":
            raise uploads.PackCheckFailed("Pack validation failed: the embedding model is missing")
        return real(node, domain, build_vectors=build_vectors)

    monkeypatch.setattr(uploads.packgen, "rebuild_domain_pack", failing)
    body = client.delete(f"/api/v1/mesh/uploads/graphs/{gid}", headers=ADMIN).json()
    assert {r["document"]["id"] for r in body["removed"]} == {first["document"]["id"], second["document"]["id"]}
    assert body["rebuilt"] == ["ceat.engineering"] and body["failed"] == {"others.general": "the embedding model is missing"}
    pack = json.loads((DATA / "others" / "packs" / "general" / "pack.json").read_text())
    assert any(d["id"] == second["document"]["id"] for d in pack["documents"])  # the stale pack still holds the document
    monkeypatch.setattr(uploads.packgen, "rebuild_domain_pack", real)
    repaired = client.delete(f"/api/v1/mesh/uploads/graphs/{gid}", headers=ADMIN).json()
    assert repaired["removed"] == [] and repaired["rebuilt"] == ["ceat.engineering", "others.general"] and repaired["failed"] == {}
    pack = json.loads((DATA / "others" / "packs" / "general" / "pack.json").read_text())
    assert not any(d["id"] == second["document"]["id"] for d in pack["documents"])


def test_a_failed_upload_leaves_no_document_in_the_pack(mesh, monkeypatch):
    from services import uploads

    client = TestClient(app)
    real = uploads.packgen.rebuild_domain_pack

    def failing_after_write(node, domain, build_vectors=True):
        real(node, domain, build_vectors=False)  # the pack and the index are written, as before the vectors are built
        raise uploads.PackCheckFailed("Pack validation failed: the embedding model is missing")

    monkeypatch.setattr(uploads.packgen, "rebuild_domain_pack", failing_after_write)
    refused = _upload(client, "Rubber storage is covered and ventilated, and lots are issued first in, first out, every day.", title="Lost note")
    assert refused.status_code == 422 and "embedding model" in refused.json()["detail"]
    pack = json.loads((DATA / "ceat" / "packs" / "engineering" / "pack.json").read_text())
    assert not any(d["title"] == "Lost note" for d in pack["documents"])
    assert sqlite3.connect(DATA / "ceat" / "index.db").execute("SELECT count(*) FROM idx WHERE title = 'Lost note'").fetchone()[0] == 0
    assert not list((DATA / "ceat" / "contributions").glob("*.json"))


def test_the_kind_other_keeps_the_typed_name_and_is_refused_without_one(mesh):
    client = TestClient(app)
    text = "Bales are turned every two weeks in the monsoon months and the floor is checked for damp before stacking. " * 3
    refused = _upload(client, text, kind="other")
    assert refused.status_code == 422 and "Name the kind" in refused.json()["detail"]
    response = _upload(client, text, kind="other", kind_label="  Site  visit   log ")
    assert response.status_code == 201, response.text
    assert response.json()["document"]["kind"] == "other" and response.json()["document"]["kind_label"] == "Site visit log"
    pack = json.loads((DATA / "ceat" / "packs" / "engineering" / "pack.json").read_text())
    assert any(d["kind"] == "other" and d.get("kind_label") == "Site visit log" for d in pack["documents"])


def test_a_new_catalogue_item_named_at_upload_never_leaves_the_company(mesh):
    from knowledge import packgen
    client = TestClient(app)
    text = "The fire drill of the bale store found two blocked exits and a hose reel without pressure, both fixed the same day. " * 3
    try:
        areas = client.get("/api/v1/mesh/uploads/items/ceat", headers=ADMIN).json()["new_item_areas"]
        assert "lessons" in [a["domain"] for a in areas]
        assert client.get("/api/v1/mesh/uploads/items/others", headers=ADMIN).json()["new_item_areas"] == []
        # refusals leave no item behind
        for fields, words in [({"new_item_area": "talent"}, "no talent area"), ({"new_item_title": "Camso integration playbook and post-mortems"}, "Choose it from the list"),
                              ({"node_id": "others", "datapoint": "G-01"}, "shared node")]:
            r = _upload(client, text, **{"datapoint": "new", "new_item_title": "Bale store fire drills", "new_item_area": "lessons", **fields})
            assert r.status_code == 422 and words in r.json()["detail"], r.text
        r = client.post("/api/v1/mesh/uploads", data={"node_id": "ceat", "datapoint": "new", "kind": "note", "new_item_title": "Bale store fire drills", "new_item_area": "lessons"},
                        files={"file": ("short.txt", b"too short", "text/plain")}, headers=ADMIN)
        assert r.status_code == 422
        assert not list((DATA / "ceat" / "added_items").glob("*.json"))
        # the upload names the item, which takes the next free code of the area and the strictest rule
        response = _upload(client, text, datapoint="new", new_item_title="Bale store fire drills", new_item_area="lessons")
        assert response.status_code == 201, response.text
        body = response.json()
        assert body["new_item"] == {"code": "L-02", "title": "Bale store fire drills", "domain": "lessons"}
        assert body["document"]["datapoint"] == "ceat:L-02" and body["rebuild"]["pack_id"] == "ceat.lessons"
        pack = json.loads((DATA / "ceat" / "packs" / "lessons" / "pack.json").read_text())
        dp = next(d for d in pack["datapoints"] if d["id"] == "ceat:L-02")
        assert dp["never_leave"] is True and dp["ceiling"] == "MD" and dp["sensitivity"] == "Restricted"
        rows = sqlite3.connect(DATA / "ceat" / "index.db").execute("SELECT mode FROM idx WHERE doc_id = ?", (body["document"]["id"],)).fetchall()
        assert rows == [("MD",)]
        items = client.get("/api/v1/mesh/uploads/items/ceat", headers=ADMIN).json()["items"]
        assert {"code": "L-02", "never_leave": True}.items() <= next(i for i in items if i["code"] == "L-02").items()
        # the item stays across a rebuild of its pack, and another company does not see the document in its list
        packgen.rebuild_domain_pack("ceat", "lessons", build_vectors=False)
        assert any(d["id"] == "ceat:L-02" for d in json.loads((DATA / "ceat" / "packs" / "lessons" / "pack.json").read_text())["datapoints"])
        listed = client.get("/api/v1/mesh/uploads", headers=_headers("kec")).json()["uploads"]
        assert body["document"]["id"] not in [u["document"]["id"] for u in listed]
    finally:
        for folder in ("contributions", "added_items"):
            for path in (DATA / "ceat" / folder).glob("*.json"):
                path.unlink()
        packgen.rebuild_domain_pack("ceat", "lessons", build_vectors=False)


def test_the_kind_is_detected_when_it_is_left_to_the_mesh(mesh):
    client = TestClient(app)
    text = "Teardown of the six failed joints found water entry as the cause in three, a preparation error in two and a connector defect in one. " * 3
    response = _upload(client, text, kind="auto", title="Teardown findings, failed joints")
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["document"]["kind"] == "rca"
    assert body["kind_detected"]["by"] in ("model", "rules") and body["kind_detected"]["reason"]
    record = json.loads((DATA / "ceat" / "contributions" / f"{body['document']['id'].split(':', 1)[1]}.json").read_text())
    assert record["kind_detected"] == body["kind_detected"]


def test_the_kind_falls_back_to_the_rules_when_the_model_reply_is_unusable():
    from services import upload_kind
    kinds = ["report", "rca", "note", "other"]
    assert upload_kind.detect("Group forum, minutes of September", "m.txt", "", kinds, call_model=lambda *a: "not json")["by"] == "rules"
    assert upload_kind.detect("x", "x.txt", "", kinds, call_model=lambda *a: '{"kind": "made_up"}')["kind"] == "report"
    by_model = upload_kind.detect("x", "x.txt", "", kinds, call_model=lambda *a: '{"kind": "other", "label": "Site visit log", "reason": "a visit"}')
    assert by_model == {"kind": "other", "label": "Site visit log", "by": "model", "reason": "a visit"}
    assert upload_kind.detect("x", "x.txt", "", kinds, call_model=lambda *a: '{"kind": "other", "label": ""}')["by"] == "rules"


def test_a_mesh_admin_adds_and_removes_a_download_format(mesh, monkeypatch, tmp_path):
    monkeypatch.setenv("NEURALMESH_EXPORT_FORMATS", str(tmp_path / "formats"))
    client = TestClient(app)
    text = "Natural rubber lots are kept off the floor and used first in, first out. A lot stored for more than ninety days is checked. " * 3
    graph_id = _upload(client, text).json()["context_graph"]["id"]
    listed = client.get("/api/v1/mesh/uploads", headers=ADMIN).json()
    assert {"cypher", "mermaid"} <= set(listed["export_formats"]) and {f["id"] for f in listed["export_format_list"]} >= {"json", "cypher"}
    cypher = client.get(f"/api/v1/mesh/uploads/graphs/{graph_id}?format=cypher", headers=ADMIN)
    assert cypher.status_code == 200 and "MERGE (n:Entity" in cypher.text
    fields = {"name": "Tab separated", "extension": "tsv", "escape": "none", "header": "id\ttype\tlabel",
              "node_line": "{id}\t{type}\t{label}", "edge_line": "{source}\t{type}\t{target}"}
    assert client.post("/api/v1/mesh/uploads/formats", json=fields, headers=_headers("ceat")).status_code == 403
    bad = client.post("/api/v1/mesh/uploads/formats", json={**fields, "node_line": "{id} {secret}"}, headers=ADMIN)
    assert bad.status_code == 422 and "{secret} is not a placeholder" in bad.json()["detail"]
    assert client.post("/api/v1/mesh/uploads/formats", json={**fields, "name": "Cypher (for Neo4j)"}, headers=ADMIN).status_code == 422
    added = client.post("/api/v1/mesh/uploads/formats", json=fields, headers=ADMIN)
    assert added.status_code == 201, added.text
    assert added.json()["format"]["id"] == "tab-separated"
    out = client.get(f"/api/v1/mesh/uploads/graphs/{graph_id}?format=tab-separated", headers=ADMIN)
    assert out.status_code == 200 and out.text.startswith("id\ttype\tlabel\n") and 'filename="context_graph_' in out.headers["content-disposition"] and out.headers["content-disposition"].endswith('.tsv"')
    assert client.delete("/api/v1/mesh/uploads/formats/cypher", headers=ADMIN).status_code == 404
    assert client.delete("/api/v1/mesh/uploads/formats/tab-separated", headers=ADMIN).status_code == 200
    assert client.get(f"/api/v1/mesh/uploads/graphs/{graph_id}?format=tab-separated", headers=ADMIN).status_code == 400


def test_an_output_template_file_is_kept_and_gives_the_graph_in_its_lines(mesh, monkeypatch, tmp_path):
    monkeypatch.setenv("NEURALMESH_EXPORT_FORMATS", str(tmp_path / "formats"))
    client = TestClient(app)
    text = "Natural rubber lots are kept off the floor and used first in, first out. A lot stored for more than ninety days is checked. " * 3
    graph_id = _upload(client, text).json()["context_graph"]["id"]
    template = b"[extension] txt\n[header]\nEntities and links\n[entity]\n- {label} ({type})\n[link]\n- {source} {type} {target}\n"
    kept = client.post("/api/v1/mesh/uploads/formats/file", files={"file": ("plain_list.txt", template, "text/plain")}, headers=ADMIN)
    assert kept.status_code == 201, kept.text
    fid = kept.json()["format"]["id"]
    again = client.post("/api/v1/mesh/uploads/formats/file", files={"file": ("plain_list.txt", template, "text/plain")}, headers=ADMIN)
    assert again.status_code == 201 and again.json()["format"]["id"] == fid  # the same template file is chosen again, not refused
    out = client.get(f"/api/v1/mesh/uploads/graphs/{graph_id}?format={fid}", headers=ADMIN)
    assert out.status_code == 200 and out.text.startswith("Entities and links\n- ") and "(Document)" in out.text
    assert client.post("/api/v1/mesh/uploads/formats/file", files={"file": ("x.txt", b"no sections", "text/plain")}, headers=ADMIN).status_code == 422
    assert client.post("/api/v1/mesh/uploads/formats/file", files={"file": ("x.txt", template, "text/plain")}, headers=_headers("ceat")).status_code == 403


def test_the_text_of_an_upload_is_kept_once_in_its_record_and_the_pack_points_to_it(mesh):
    client = TestClient(app)
    text = "A shared storage note for every company. Bales are kept on pallets in a covered bay and issued first in, first out. " * 4
    body = _upload(client, text, node_id="others", datapoint="G-01").json()
    doc_id = body["document"]["id"]
    local = doc_id.split(":", 1)[1]
    record = json.loads((DATA / "others" / "contributions" / f"{local}.json").read_text())
    assert record["document"]["body"].startswith("A shared storage note")  # the one copy of the text
    pack = json.loads((DATA / "others" / "packs" / "general" / "pack.json").read_text())
    doc = next(d for d in pack["documents"] if d["id"] == doc_id)
    assert "body" not in doc and doc["body_file"] == f"contributions/{local}.json"
    rows = sqlite3.connect(DATA / "others" / "index.db").execute("SELECT mode, text FROM idx WHERE doc_id LIKE ?", (doc_id + "#%",)).fetchall()
    assert rows and all(mode == "RAG" for mode, _ in rows) and rows[0][1].startswith("A shared storage note")  # passages read from the record


def test_rebuilding_one_pack_keeps_the_index_rows_of_uploads_in_the_other_packs(mesh):
    from knowledge import packgen
    client = TestClient(app)
    text = "Bales are kept on pallets in a covered bay and issued first in, first out, and every lot is checked at receipt. " * 3
    first = _upload(client, text, datapoint="O-01").json()["document"]["id"]  # operations, passages
    _upload(client, text, datapoint="E-03")  # engineering: its rebuild must not touch the operations rows
    con = sqlite3.connect(DATA / "ceat" / "index.db")
    assert con.execute("SELECT count(*) FROM idx WHERE doc_id LIKE ?", (first + "#%",)).fetchone()[0] > 0
    for folder in ("contributions",):
        for path in (DATA / "ceat" / folder).glob("*.json"):
            path.unlink()
    packgen.rebuild_domain_pack("ceat", "operations", build_vectors=False)


def test_uploaded_markdown_rag_search_returns_deep_list_and_table_passages(mesh, monkeypatch):
    from knowledge import packgen
    from mcp_nodes import knowledge_view
    from mcp_nodes.search import search_node
    from services import uploads

    assert mesh.orchestrator.backend is None
    monkeypatch.setattr(uploads, "extract_record", lambda *args: None)
    monkeypatch.setattr(knowledge_view.embedder, "available", lambda: False)
    filler = "Routine inspection keeps equipment records current and prevents avoidable line delays. " * 10
    list_items = [
        f"- ITEM-{index:02d} inspect the cyan bypass pressure gauge before restarting the pump."
        for index in range(10)
    ]
    table_rows = [
        f"| SENSOR-{index:02d} | vibration limit is {index + 10} units during cold startup and inspection |"
        for index in range(10)
    ]
    text = (
        "## Bearing inspection\n\n"
        f"Paragraph one describes receiving checks. {filler}\n\n"
        f"Paragraph two records ORBIT-AXLE calibration limits. {filler}\n\n"
        f"Paragraph three records NIGHT-SHIFT vibration checks. {filler}\n\n"
        "## Pump restart\n\nRequired checks:\n\n"
        + "\n".join(list_items)
        + "\n\n## Vibration limits\n\n| Component | Limit |\n|---|---|\n"
        + "\n".join(table_rows)
    )
    saved_doc_id = None
    try:
        saved = uploads.add_upload(
            mesh,
            {"company": "CEAT"},
            "ceat",
            "O-01",
            "note",
            "Invented maintenance notes",
            "invented_maintenance.md",
            text.encode("utf-8"),
            tags=["invented", "maintenance"],
            build_vectors=False,
            synthetic=True,
        )
        saved_doc_id = saved["document"]["id"]
        config = load_node_config("ceat", DATA)
        caller = CallerContext("rag-test-user", "CEAT", frozenset({"group_user"}), "problem_solving")
        questions = [
            ("Bearing inspection ORBIT-AXLE calibration limits", "ORBIT-AXLE", "Bearing inspection: "),
            ("Bearing inspection NIGHT-SHIFT vibration checks", "NIGHT-SHIFT", "Bearing inspection: "),
        ]
        questions.extend(
            (f"Pump restart ITEM-{index:02d} cyan bypass pressure gauge", f"ITEM-{index:02d}",
             "Pump restart: Required checks:\n")
            for index in range(10)
        )
        questions.extend(
            (f"Vibration limits SENSOR-{index:02d} cold startup vibration", f"SENSOR-{index:02d}",
             "Vibration limits: | Component | Limit |")
            for index in range(10)
        )

        def top_results():
            return [
                search_node(config, caller, question, "problem_solving")["results"]
                for question, _, _ in questions
            ]

        after = top_results()
        pack = json.loads((DATA / "ceat" / "packs" / "operations" / "pack.json").read_text())
        with monkeypatch.context() as baseline:
            baseline.setattr(packgen, "chunk_document", packgen.chunk_text)
            packgen.write_index_rows("ceat", pack)
            before = top_results()
        packgen.write_index_rows("ceat", pack)

        def expected_top_hits(results):
            return sum(
                bool(found)
                and found[0]["doc_id"].startswith(saved_doc_id + "#")
                and marker in found[0]["text"]
                and found[0]["text"].startswith(context)
                for found, (_, marker, context) in zip(results, questions)
            )

        assert expected_top_hits(before) == 0
        assert expected_top_hits(after) == len(questions)
    finally:
        if saved_doc_id:
            local_id = saved_doc_id.split(":", 1)[1]
            (DATA / "ceat" / "contributions" / f"{local_id}.json").unlink(missing_ok=True)
            packgen.rebuild_domain_pack("ceat", "operations", build_vectors=False)


def test_the_form_is_filled_from_the_file_and_nothing_is_kept(mesh):
    client = TestClient(app)
    labels = [d["label"] for n, d in mesh.mesh.graph.nodes(data=True) if d.get("type") == "Concept" and d.get("label")][:3]
    body = "# Bale storage humidity check, Plant 3\n\n" + " ".join(f"The check covered {label.lower()} in the bay." for label in labels) * 2
    first = _upload(client, body, title="", tags="")  # empty title and tags: read from the file
    assert first.status_code == 201, first.text
    doc = first.json()["document"]
    assert doc["title"] == "Bale storage humidity check, Plant 3" and doc["tags"]  # the heading, and the concepts it names
    graph = first.json()["context_graph"]
    before = sorted(p.name for p in (DATA / "ceat" / "contributions").glob("*.json"))
    files = {"file": ("second_check.md", ("# Second humidity check\n\n" + body.split("\n\n", 1)[1]).encode(), "text/markdown")}
    suggested = client.post("/api/v1/mesh/uploads/suggest", data={"node_id": "ceat", "datapoint": "E-03"}, files=files, headers=ADMIN)
    assert suggested.status_code == 200, suggested.text
    s = suggested.json()
    assert s["title"] == "Second humidity check" and s["kind"]["kind"] in ("report", "note") and len(s["concepts"]) >= 2
    assert s["graph"]["mode"] == "append" and s["graph"]["id"] == graph["id"] and len(s["graph"]["shared"]) >= 2
    assert sorted(p.name for p in (DATA / "ceat" / "contributions").glob("*.json")) == before  # nothing kept
    other = client.post("/api/v1/mesh/uploads/suggest", files={"file": ("solar_plan.md", b"# Solar inverter plan\n\nEach rooftop inverter is cleaned every quarter and its fan checked every month.", "text/markdown")}, headers=ADMIN)
    assert other.json()["graph"] == {"mode": "new", "id": None, "name": "Solar inverter plan", "shared": [], "reason": other.json()["graph"]["reason"]}
    assert client.post("/api/v1/mesh/uploads/suggest", files=files, headers=_headers("ceat")).status_code == 403


def test_a_question_about_one_cell_finds_the_row_of_that_thing(mesh):
    """A register of 40 rows. A passage is a whole row, so the passage with the value also says which pump it is."""
    from openpyxl import Workbook
    from services import uploads

    liquids = ["Coolant", "Latex", "Boiler", "Solvent", "Vacuum", "Hydraulic", "Slurry", "Condensate"]
    duties = ["feed", "return", "transfer", "dosing", "booster"]
    names = [f"{liquid} {duty} pump" for duty in duties for liquid in liquids]
    sites = ["Nashik", "Halol", "Nagpur", "Ambernath", "Chennai"]
    book = Workbook()
    book.active.title = "Pumps"
    book.active.append(["Name", "Site", "Pressure limit", "Seal type", "Service interval", "Owner"])
    for i, name in enumerate(names):
        book.active.append([name, sites[i % 5], f"{i + 4} bar", f"K{i}-seal", f"{10 * i + 100} hours", f"Fitter team {i}"])
    stream = BytesIO()
    book.save(stream)
    saved = uploads.add_upload(mesh, {"company": "CEAT"}, "ceat", "O-01", "note", "", "pump_register.xlsx", stream.getvalue(), synthetic=True)
    config = load_node_config("ceat", DATA)
    caller = CallerContext("row-test", "CEAT", frozenset({"group_user"}), "problem_solving")
    for question, name, cell in [
        ("What is the pressure limit of Coolant feed pump?", "Coolant feed pump", "Pressure limit: 4 bar"),
        ("Which seal type does Slurry return pump use?", "Slurry return pump", "Seal type: K14-seal"),
        ("What is the service interval of Vacuum transfer pump?", "Vacuum transfer pump", "Service interval: 300 hours"),
        ("Who owns the Latex dosing pump?", "Latex dosing pump", "Owner: Fitter team 25"),
        ("At which site is the Condensate booster pump?", "Condensate booster pump", "Site: Chennai"),
    ]:
        first = search_node(config, caller, question, "problem_solving")["results"][0]
        assert first["doc_id"].startswith(saved["document"]["id"] + "#"), question
        assert f"Name: {name}\n" in first["text"] and cell in first["text"], question


def test_a_coded_name_finds_its_own_row_among_rows_that_look_alike(mesh):
    """Forty rows that differ in a code only. The meaning of the rows is the same, so the exact name has to count."""
    from openpyxl import Workbook
    from services import uploads

    book = Workbook()
    book.active.title = "Pumps"
    book.active.append(["Name", "Site", "Pressure limit", "Seal type", "Service interval", "Owner"])
    for i in range(1, 41):
        book.active.append([f"Pump P-{100 + i}", ["Nashik", "Halol", "Nagpur"][i % 3], f"{i + 4} bar", f"K{i}-seal", f"{10 * i + 100} hours", f"Fitter team {i}"])
    stream = BytesIO()
    book.save(stream)
    uploads.add_upload(mesh, {"company": "CEAT"}, "ceat", "O-01", "note", "", "pump_register.xlsx", stream.getvalue(), synthetic=True)
    config = load_node_config("ceat", DATA)
    caller = CallerContext("row-test", "CEAT", frozenset({"group_user"}), "problem_solving")
    places = []
    for i in range(1, 41):
        found = search_node(config, caller, f"What is the pressure limit of Pump P-{100 + i}?", "problem_solving")["results"]
        places.append(next((n for n, r in enumerate(found, 1) if f"Name: Pump P-{100 + i}\n" in r["text"]), 99))
    assert max(places) <= 3 and places.count(1) >= 36, places


def test_a_row_deep_in_a_csv_file_still_says_what_its_values_are(mesh):
    from services import uploads

    rows = "".join(f"Mixer M-{i};Halol;{i} bar;2026-{i % 12 + 1:02d}-04\n" for i in range(100, 220))
    saved = uploads.add_upload(mesh, {"company": "CEAT"}, "ceat", "O-01", "note", "", "mixer_limits.csv",
                               ("\ufeffMachine;Site;Pressure limit;Last service\n" + rows).encode("utf-8"), synthetic=True)
    config = load_node_config("ceat", DATA)
    caller = CallerContext("csv-test", "CEAT", frozenset({"group_user"}), "problem_solving")
    first = search_node(config, caller, "What is the pressure limit of Mixer M-190?", "problem_solving")["results"][0]
    assert first["doc_id"].startswith(saved["document"]["id"] + "#")
    assert "Machine: Mixer M-190\n" in first["text"] and "Pressure limit: 190 bar" in first["text"]
    quoted, _ = uploads.extract_text("notes.csv", b'who,what\nMeera,"orders the seals,\nand the grease"\nArun,checks the gate every evening\n')
    assert "what: orders the seals, and the grease" in quoted
    plain = "One entry on each line and no second column\nThe gate is closed at ten in the evening\n"
    assert uploads.extract_text("list.csv", plain.encode())[0] == plain.strip()  # no table: as it is written


def test_tags_come_from_the_title_and_real_headings_and_are_the_same_on_every_path(mesh):
    from openpyxl import Workbook
    from services import upload_suggest, uploads

    book = Workbook()
    book.active.title = "Gaskets"
    book.active.append(["Name", "Site"])
    book.active.append(["Gasket 1", "Nashik"])
    stream = BytesIO()
    book.save(stream)
    drill = pdf_bytes("Ladder inspection round", "Every workshop checks its ladders twice a year and the storekeeper",
                      "writes down which ones carry a red tag and are kept apart from", "the others until they are repaired or thrown away",
                      "Damaged rungs", "A ladder with a bent or loose rung is taken out of use on the same", "day and tagged")
    cases = {
        "gasket_register_2026.xlsx": (stream.getvalue(), ["gasket-register-2026", "gaskets"]),
        "ladders.pdf": (drill, ["ladder-inspection-round", "damaged-rungs"]),
        "kiln_list.csv": (b"kiln,site,checked on\nKiln 4,Nashik,2026-10-02\nKiln 5,Halol,2026-11-12\n", ["kiln-list"]),
        "kiln_five.json": (b'{"site": "Halol", "kiln": "Kiln 5", "heat": "80 degrees", "gas": "12 bar"}', ["kiln-five"]),
    }
    for name, (data, expected) in cases.items():
        text, fmt = uploads.extract_text(name, data)
        title = upload_suggest.title_of(name, text, fmt)
        shown = uploads.suggest(mesh, name, data, "ceat", None)["tags"]
        assert shown == expected == upload_suggest.tags_for(mesh, title, data, text, fmt), name
        kept = TestClient(app).post("/api/v1/mesh/uploads", data={"node_id": "ceat", "datapoint": "E-03", "tags": "", "graph_name": name},
                                    files={"file": (name, data, "application/octet-stream")}, headers=ADMIN)
        assert kept.status_code == 201, kept.text
        assert kept.json()["document"]["tags"] == expected, name


def test_a_title_comes_from_the_heading_a_json_title_or_the_file_name():
    from services.upload_suggest import title_of
    assert title_of("x.md", "Plant 3 audit\n\nText.", "markdown") == "Plant 3 audit"
    assert title_of("05_supplier_lot_rejections_q3_2026.csv", "supplier,lots", "csv") == "Supplier lot rejections Q3 2026"
    assert title_of("02_kec_site_delay_log_jul_sep_2026.csv", "a,b", "csv") == "KEC International site delay log Jul Sep 2026"
    assert title_of("s.json", '{"title": "Month 4 status", "a": 1}', "json") == "Month 4 status"
    assert title_of("s.json", "title: Month 4 status\n\nnote: x", "json") == "Month 4 status"
    long = "This first line is a full sentence with far more than fifteen words in it, so it is not a heading at all."
    assert title_of("field_notes.txt", long + "\nmore", "text") == "Field notes"


def test_excel_formula_cached_values_and_uncached_formula_fallback():
    from openpyxl import Workbook
    from openpyxl.worksheet.formula import ArrayFormula
    from services.uploads import extract_text

    def workbook_bytes(cached: bool) -> bytes:
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Calculations"
        sheet.append(["Name", "Result"])
        sheet.append(["Pump", "=1+1"])
        sheet["C1"] = "Array"
        sheet["C2"] = ArrayFormula(ref="C2", text="=SUM(A2:A2)")
        stream = BytesIO()
        workbook.save(stream)
        source = stream.getvalue()
        if not cached:
            return source

        rewritten = BytesIO()
        with ZipFile(BytesIO(source), "r") as original, ZipFile(rewritten, "w", ZIP_DEFLATED) as output:
            for item in original.infolist():
                content = original.read(item.filename)
                if item.filename == "xl/worksheets/sheet1.xml":
                    xml = content.decode("utf-8")
                    xml = xml.replace("<f>1+1</f><v></v>", "<f>1+1</f><v>42</v>")
                    content = xml.encode("utf-8")
                output.writestr(item, content)
        return rewritten.getvalue()

    cached_text, _ = extract_text("formula.xlsx", workbook_bytes(cached=True))
    uncached_text, _ = extract_text("formula.xlsx", workbook_bytes(cached=False))
    assert "Result: 42" in cached_text
    assert "Result: =1+1" in uncached_text
    assert "Array: =SUM(A2:A2)" in uncached_text


def test_excel_skips_hidden_sheets_and_distant_formatting_empty_cells(monkeypatch):
    from openpyxl import Workbook, load_workbook
    from openpyxl.styles import Font
    from services import uploads
    from services.uploads import extract_text

    workbook = Workbook()
    visible = workbook.active
    visible.title = "Visible"
    visible.append(["Asset", "Status"])
    visible.append(["Pump 1", "Running"])
    visible["Z100000"].font = Font(bold=True)

    hidden = workbook.create_sheet("Hidden")
    hidden.sheet_state = "hidden"
    hidden.append(["Secret", "Hidden"])
    hidden.append(["H-1", "HIDDEN-SHEET-DATA"])

    very_hidden = workbook.create_sheet("Very hidden")
    very_hidden.sheet_state = "veryHidden"
    very_hidden.append(["Secret", "Very hidden"])
    very_hidden.append(["VH-1", "VERY-HIDDEN-SHEET-DATA"])

    stream = BytesIO()
    workbook.save(stream)
    text, _ = extract_text("maintenance.xlsx", stream.getvalue())
    assert "Pump 1" in text
    assert "Running" in text
    assert "HIDDEN-SHEET-DATA" not in text
    assert "VERY-HIDDEN-SHEET-DATA" not in text
    assert len(text) < 1000

    read_only = load_workbook(BytesIO(stream.getvalue()), read_only=True)
    read_only.close()


def test_excel_row_and_character_limits_are_clear(monkeypatch):
    from openpyxl import Workbook
    from services import uploads
    from services.uploads import extract_text

    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["Name", "Description"])
    for index in range(11):
        sheet.append([f"Pump {index}", "value"])
    stream = BytesIO()
    workbook.save(stream)

    monkeypatch.setattr(uploads, "EXCEL_MAX_ROWS", 10)
    with __import__("pytest").raises(uploads.UploadRefused, match="10-row processing limit"):
        extract_text("too-many.xlsx", stream.getvalue())

    monkeypatch.setattr(uploads, "EXCEL_MAX_ROWS", 100)
    monkeypatch.setattr(uploads, "EXCEL_MAX_CHARS", 20)
    with __import__("pytest").raises(uploads.UploadRefused, match="character extraction limit"):
        extract_text("too-long.xlsx", stream.getvalue())


def test_excel_heading_and_header_only_rows_are_preserved():
    from openpyxl import Workbook
    from services.uploads import extract_text

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Heading"
    sheet.append(["Pump register"])
    sheet.append(["Asset", "Status"])
    sheet.append(["Pump 1", "Running"])

    header_only = workbook.create_sheet("Header only")
    header_only.append(["Asset", "Status"])

    stream = BytesIO()
    workbook.save(stream)
    text, _ = extract_text("heading.xlsx", stream.getvalue())
    assert "Sheet: Heading | Row: 1\nPump register" in text
    assert "Sheet: Heading | Row: 3\nAsset: Pump 1\nStatus: Running" in text
    assert "Sheet: Header only | Row: 1\nAsset\nStatus" in text


def test_excel_vertically_merged_cells_are_carried_only_within_the_range():
    from openpyxl import Workbook
    from services.uploads import extract_text

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Merged"
    sheet.append(["Region", "Pump"])
    sheet.merge_cells("A2:A4")
    sheet["A2"] = "North"
    sheet["B2"] = "Pump 1"
    sheet["B3"] = "Pump 2"
    sheet["B4"] = "Pump 3"
    sheet["A5"] = "South"
    sheet["B5"] = "Pump 4"

    stream = BytesIO()
    workbook.save(stream)
    text, _ = extract_text("merged.xlsx", stream.getvalue())
    assert "Region: North\nPump: Pump 1" in text
    assert "Region: North\nPump: Pump 2" in text
    assert "Region: North\nPump: Pump 3" in text
    assert "Region: South\nPump: Pump 4" in text


def test_excel_and_powerpoint_title_suggestions_use_filenames_when_needed():
    from services.upload_suggest import title_of

    assert title_of("pump_register.xlsx", "", "excel") == "Pump register"
    assert title_of("quarterly_review.pptx", "Slide 1: Pump review\nDetails", "powerpoint") == "Pump review"
    assert title_of("quarterly_review.pptx", "Slide 2: (untitled)", "powerpoint") == "Quarterly review"


def test_picture_only_powerpoint_is_rejected_but_text_powerpoint_is_preserved():
    from PIL import Image
    from pptx import Presentation
    from pptx.util import Inches
    from services.uploads import UploadRefused, extract_text

    image_stream = BytesIO()
    Image.new("RGB", (2, 2), color="white").save(image_stream, format="PNG")

    picture_deck = Presentation()
    for _ in range(3):
        slide = picture_deck.slides.add_slide(picture_deck.slide_layouts[6])
        slide.shapes.add_picture(BytesIO(image_stream.getvalue()), Inches(1), Inches(1), width=Inches(1))
    picture_bytes = BytesIO()
    picture_deck.save(picture_bytes)

    with pytest.raises(UploadRefused, match="^No text was found\\. The slides may hold pictures only\\.$"):
        extract_text("pictures.pptx", picture_bytes.getvalue())

    text_deck = Presentation()
    slide = text_deck.slides.add_slide(text_deck.slide_layouts[6])
    text_shape = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(6), Inches(1))
    text_shape.text_frame.text = "This slide contains enough real text to pass the extraction check."
    text_bytes = BytesIO()
    text_deck.save(text_bytes)

    extracted, fmt = extract_text("text.pptx", text_bytes.getvalue())
    assert fmt == "powerpoint"
    assert "Slide 1: (untitled)" in extracted
    assert "This slide contains enough real text" in extracted


def pdf_bytes(*lines: str) -> bytes:
    """A one-page PDF written by hand: the lines as text, or without any line one small picture, as a scan has."""
    if lines:
        drawn = "BT /F1 12 Tf 60 780 Td " + " 0 -22 Td ".join(f"({line}) Tj" for line in lines) + " ET"
        extra = "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
        resources = "<< /Font << /F1 5 0 R >> >>"
    else:
        drawn = "q 80 0 0 80 100 600 cm /Im1 Do Q"
        extra = "<< /Type /XObject /Subtype /Image /Width 1 /Height 1 /ColorSpace /DeviceGray /BitsPerComponent 8 /Length 1 >>\nstream\n0\nendstream"
        resources = "<< /XObject << /Im1 5 0 R >> >>"
    objects = ["<< /Type /Catalog /Pages 2 0 R >>", "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
               f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 842] /Contents 4 0 R /Resources {resources} >>",
               f"<< /Length {len(drawn)} >>\nstream\n{drawn}\nendstream", extra]
    out, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n{body}\nendobj\n".encode("latin-1")
    table = "".join(f"{offset:010d} 00000 n \n" for offset in offsets)
    return out + f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n{table}trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{len(out)}\n%%EOF\n".encode()


def test_scanned_pdf_is_rejected_and_text_pdf_is_preserved():
    from services.uploads import UploadRefused, extract_text

    with pytest.raises(UploadRefused, match="^This PDF holds only images, so no text could be read\\.$"):
        extract_text("scanned.pdf", pdf_bytes())

    extracted, fmt = extract_text("text.pdf", pdf_bytes("This normal PDF contains enough extractable text to remain supported."))
    assert fmt == "pdf"
    assert "normal PDF contains enough extractable text" in extracted


def test_tags_and_the_graph_follow_strong_matches_only(mesh):
    """A one-word other name of a concept links the document, but does not make a tag or decide the graph."""
    from services import upload_suggest
    g = mesh.mesh.graph
    cid, data = next((n, d) for n, d in g.nodes(data=True) if d.get("type") == "Concept" and any(len(a.split()) == 1 for a in d.get("aliases") or []))
    one_word = next(a for a in data["aliases"] if len(a.split()) == 1)
    weak = upload_suggest.ordered_concepts(mesh, f"The team kept a {one_word} for the work.", {cid: "phrase"})
    strong = upload_suggest.ordered_concepts(mesh, f"The team wrote about {data['label']} for the work.", {cid: "phrase"})
    assert weak[0]["strong"] is False and upload_suggest.tags_of(weak) == []
    assert strong[0]["strong"] is True and upload_suggest.tags_of(strong)
    records = [("ceat", {"context_graph": {"id": "g-1", "name": "One"}, "document": {"id": "ceat:E-03-U001", "title": "x"},
                         "concept_matches": {cid: "phrase", "concept:other": "phrase"}, "upload": {"at": "2026-11-10"}})]
    assert upload_suggest.graph_for({cid}, "A new topic", records, lambda r: r["context_graph"])["mode"] == "new"  # 1 shared strong concept
    assert upload_suggest.graph_for({cid, "concept:other"}, "A new topic", records, lambda r: r["context_graph"])["id"] == "g-1"


def test_code_accepts_only_listed_concepts_and_graphs_from_the_model():
    from services import upload_suggest as us
    cands = [{"id": "concept:a", "label": "A", "found_by": "full name"}, {"id": "concept:b", "label": "B", "found_by": "a one-word name only"}]
    graphs = [{"id": "g-1", "name": "One", "concepts": {"concept:a"}, "inputs": ["x"]}]
    kinds = ["report", "rca", "other"]
    ask = lambda reply: us.confirm(lambda *a: reply, "f.md", "T", "text", cands, graphs, kinds, lambda c: c, reply)  # noqa: E731
    good = ask('{"kind": "rca", "concepts": ["concept:a", "concept:zzz"], "graph": "g-1", "reason": "same subject"}')
    assert good["concepts"] == ["concept:a"] and good["graph"] == "g-1" and good["kind"] == "rca"  # an unlisted concept is dropped
    assert ask('{"kind": "rca", "concepts": [], "graph": "g-999"}') is None  # a graph not in the list: the code result stands
    assert ask('{"kind": "made_up", "concepts": [], "graph": "new"}') is None
    assert ask('{"kind": "other", "label": "", "concepts": [], "graph": "new"}') is None
    assert ask("not json") is None
    assert us.confirm(None, "f.md", "T", "text", cands, graphs, kinds, lambda c: c, "k") is None  # no model: the code result stands


def test_the_form_suggestion_says_whether_the_model_or_code_decided(mesh):
    client = TestClient(app)
    files = {"file": ("plan.md", b"# Solar inverter plan\n\nEach rooftop inverter is cleaned every quarter and its fan checked every month.", "text/markdown")}
    s = client.post("/api/v1/mesh/uploads/suggest", files=files, headers=ADMIN).json()
    assert s["decided_by"] in ("model", "code") and isinstance(s["candidates"], list) and s["graph"]["mode"] == "new"


def test_the_form_reads_a_file_under_the_rule_of_its_item_and_as_restricted_without_one(mesh, monkeypatch):
    from services import uploads
    bound = []
    monkeypatch.setattr(uploads, "_kind_caller", lambda rt, sensitivity: bound.append(sensitivity))  # gives None: no model call
    data = b"# Solar inverter plan\n\nEach rooftop inverter is cleaned every quarter and its fan checked every month."
    for node, code in (("ceat", "E-03"), ("ceat", "new"), (None, None)):
        assert uploads.suggest(mesh, "plan.md", data, node, code)["decided_by"] == "code"
    assert bound == [uploads.datapoints_of("ceat")["E-03"]["sensitivity"], "Restricted", "Restricted"]  # a new item, and none chosen


def test_the_last_complete_answer_of_the_model_counts():
    from services.upload_suggest import last_json_object
    corrected = '{"kind": "other", "concepts": ["a", "b"]}\n\nWait, b is wrong.\n\n{"kind": "other", "concepts": ["a"]}'
    assert last_json_object(corrected) == {"kind": "other", "concepts": ["a"]}
    assert last_json_object('Here it is: {"kind": "rca", "graph": "new"} as asked.') == {"kind": "rca", "graph": "new"}
    assert last_json_object('{"kind": "rca", "label": "') is None


def first_std(client, graph_id):
    got = client.get(f"/api/v1/mesh/uploads/json-templates?graph_id={graph_id}", headers=ADMIN).json()
    return {"own": got["own"], "can_change": got["can_change"]}


def test_the_standard_output_keeps_every_key_and_is_a_whole_graph(mesh, monkeypatch):
    """One structure for every graph: a value the graph does not have is null, an empty list is [], and an edge whose end
    is not among the nodes brings that end in as a node of type Unknown."""
    from services import json_templates as jt, uploads
    view = {"id": "g-x", "name": "Thin graph", "documents": [],
            "nodes": [{"id": "c:1", "type": "Concept", "label": "Raw material storage"}, {"id": "c:2", "type": "Concept", "label": "", "subsidiary": "ceat"}],
            "edges": [{"id": "e1", "type": "RELATED_TO", "source": "c:1", "target": "c:gone", "status": "approved"},
                      {"id": "e2", "type": "RELATED_TO", "source": "c:gone", "target": "c:2"}]}
    monkeypatch.setattr(uploads, "context_graph_view", lambda *a, **k: view)
    out = jt.render(jt.DEFAULT, jt.data_of(None, "g-x", "ceat", []))
    assert list(out) == ["graph_id", "graph", "companies", "documents", "nodes", "edges"] and out["graph_id"] == "g-x" and out["documents"] == [] and out["companies"] == []
    keys = set(jt.DEFAULT["nodes"][0]) - {"$each"}
    assert all(set(n) == keys for n in out["nodes"])
    assert out["nodes"] == [{"id": "c:1", "type": "Concept", "name": "Raw material storage", "company": None},
                            {"id": "c:2", "type": "Concept", "name": None, "company": "CEAT"},
                            {"id": "c:gone", "type": "Unknown", "name": None, "company": None}]
    ids = {n["id"] for n in out["nodes"]}
    assert all(e["source"] in ids and e["target"] in ids for e in out["edges"])
    assert out["edges"][0]["to"] is None and out["edges"][1]["from"] is None and out["edges"][1]["status"] is None and out["edges"][1]["to"] is None
    view["edges"] = []
    assert jt.render(jt.DEFAULT, jt.data_of(None, "g-x", "ceat", []))["edges"] == []


def test_a_json_template_is_checked_and_filled_from_the_graph(mesh, monkeypatch, tmp_path):
    from services import json_templates as jt
    monkeypatch.setenv("NEURALMESH_JSON_TEMPLATES", str(tmp_path / "templates"))
    assert jt.check(jt.DEFAULT) == []
    bad = {"graph": "{graph.nam}", "docs": {"$each": "documents", "t": "{title}"}, "items": {"$each": "document", "x": "{titel}", "inner": {"$each": "concept"}}}
    problems = jt.check(bad)
    assert any("{graph.nam} is not a field" in p for p in problems) and any('"documents" is not a list' in p for p in problems)
    assert any("items.x: {titel} is not a field of a document" in p for p in problems) and any('inside another "$each"' in p for p in problems)
    client = TestClient(app)
    text = "Natural rubber lots are kept off the floor and used first in, first out. A lot stored for more than ninety days is checked. " * 3
    graph_id = _upload(client, text).json()["context_graph"]["id"]
    out = client.post("/api/v1/mesh/uploads/json-templates/render", json={"graph_id": graph_id, "template": jt.DEFAULT}, headers=ADMIN)
    assert out.status_code == 200, out.text
    o = out.json()["output"]
    assert o["graph"] == "Storage note from the plant" and o["companies"] == ["CEAT"] and isinstance(o["documents"], list)
    doc = o["documents"][0]
    assert doc["title"] == "Storage note from the plant" and doc["company"] == "CEAT" and doc["sharing"] == "Summary leaves CEAT" and doc["kind"] == "Note"
    # the suggested template carries the graph itself: every node with its id and type, every edge between two of those ids
    ids = {n["id"] for n in o["nodes"]}
    assert {"Document", "Concept"} <= {n["type"] for n in o["nodes"]} and all(n["name"] for n in o["nodes"])
    assert o["edges"] and all(e["source"] in ids and e["target"] in ids and e["from"] and e["to"] for e in o["edges"])
    old = {"concepts": {"$each": "concept", "name": "{label}"}, "links": {"$each": "link", "to": "{target_label}"}}  # earlier templates still work
    was = client.post("/api/v1/mesh/uploads/json-templates/render", json={"graph_id": graph_id, "template": old}, headers=ADMIN).json()["output"]
    assert was["concepts"] and len(was["links"]) == len(o["edges"])
    small = {"name": "{graph.name}", "rows": {"$each": "document", "line": "{title} by {company}"}}
    assert client.post("/api/v1/mesh/uploads/json-templates/render", json={"graph_id": graph_id, "template": small}, headers=ADMIN).json()["output"] == \
        {"name": "Storage note from the plant", "rows": [{"line": "Storage note from the plant by CEAT"}]}
    refused = client.post("/api/v1/mesh/uploads/json-templates/render", json={"graph_id": graph_id, "template": bad}, headers=ADMIN)
    assert refused.status_code == 422
    # another company gets a summary item's document with its summary, as on the page
    as_kec = client.post("/api/v1/mesh/uploads/json-templates/render", json={"graph_id": graph_id, "template": jt.DEFAULT}, headers=_headers("kec"))
    assert as_kec.status_code == 200 and as_kec.json()["output"]["documents"][0]["sharing"] == "Summary leaves CEAT"
    # a never-leave document of another company is not in the output: its graph is not shown at all
    secret = _upload(client, text.replace("Natural rubber", "Tread compound"), datapoint="E-01", title="Compound note", graph_name="Compound graph").json()["context_graph"]["id"]
    assert client.post("/api/v1/mesh/uploads/json-templates/render", json={"graph_id": secret, "template": jt.DEFAULT}, headers=_headers("kec")).status_code == 404
    assert client.post("/api/v1/mesh/uploads/json-templates/render", json={"graph_id": secret, "template": jt.DEFAULT}, headers=ADMIN).status_code == 200
    # the standard structure for every graph: a template of its own is refused, with the upload and by itself, and nothing is kept
    import json as _json
    assert first_std(client, graph_id) == {"own": False, "can_change": False}
    assert client.put(f"/api/v1/mesh/uploads/graphs/{graph_id}/template", json={"template": small}, headers=ADMIN).status_code == 422
    held = len(client.get("/api/v1/mesh/uploads", headers=ADMIN).json()["uploads"])
    no = _upload(client, text, title="Second note", graph_id=graph_id, output_template=_json.dumps(small))
    assert no.status_code == 422 and "standard structure" in no.json()["detail"]
    assert len(client.get("/api/v1/mesh/uploads", headers=ADMIN).json()["uploads"]) == held
    assert "nodes" in client.post("/api/v1/mesh/uploads/json-templates/render", json={"graph_id": graph_id}, headers=ADMIN).json()["output"]
    # kept and switched off: a template of its own for each context graph. With the switch on, every later output of
    # that graph follows it, for everyone who may see the graph
    monkeypatch.setenv("NEURALMESH_TEMPLATE_PER_GRAPH", "1")
    first = client.get(f"/api/v1/mesh/uploads/json-templates?graph_id={graph_id}", headers=_headers("kec")).json()
    assert first["own"] is False and first["template"] == jt.DEFAULT and "node" in first["fields"]
    put = f"/api/v1/mesh/uploads/graphs/{graph_id}/template"
    assert client.put(put, json={"template": bad}, headers=ADMIN).status_code == 422
    assert client.put(put, json={"template": small}, headers=_headers("ceat")).status_code == 403
    assert client.put(f"/api/v1/mesh/uploads/graphs/{secret}/template", json={"template": small}, headers=_headers("kec")).status_code in (403, 404)
    assert client.put(put, json={"template": small}, headers=ADMIN).json() == {"template": small, "own": True}
    kept = client.get(f"/api/v1/mesh/uploads/json-templates?graph_id={graph_id}", headers=_headers("kec")).json()
    assert kept["own"] is True and kept["template"] == small and kept["suggested"] == jt.DEFAULT
    assert client.post("/api/v1/mesh/uploads/json-templates/render", json={"graph_id": graph_id}, headers=_headers("kec")).json()["output"] == \
        {"name": "Storage note from the plant", "rows": [{"line": "Storage note from the plant by CEAT"}]}
    # another graph is not touched, and a graph not shown gives nothing
    assert "nodes" in client.post("/api/v1/mesh/uploads/json-templates/render", json={"graph_id": secret}, headers=ADMIN).json()["output"]
    assert client.get(f"/api/v1/mesh/uploads/json-templates?graph_id={secret}", headers=_headers("kec")).status_code == 404
    # the suggested template put back: the graph has none of its own again
    assert client.put(put, json={"template": jt.DEFAULT}, headers=ADMIN).json()["own"] is False
    assert "nodes" in client.post("/api/v1/mesh/uploads/json-templates/render", json={"graph_id": graph_id}, headers=ADMIN).json()["output"]
    assert not list((tmp_path / "templates").glob("*.json"))
    # the template can come with the upload: checked before anything is kept, then kept with the graph of that upload
    before = len(client.get("/api/v1/mesh/uploads", headers=ADMIN).json()["uploads"])
    refused = _upload(client, text, title="Second note", graph_id=graph_id, output_template=_json.dumps(bad))
    assert refused.status_code == 422 and "nothing was kept" in refused.json()["detail"]
    assert _upload(client, text, title="Second note", graph_id=graph_id, output_template="{not json").status_code == 422
    assert len(client.get("/api/v1/mesh/uploads", headers=ADMIN).json()["uploads"]) == before
    assert _upload(client, text.replace("ninety", "sixty"), title="Second note", graph_id=graph_id, output_template=_json.dumps(small)).status_code == 201
    again = client.post("/api/v1/mesh/uploads/json-templates/render", json={"graph_id": graph_id}, headers=ADMIN).json()["output"]
    assert again["name"] == "Storage note from the plant" and len(again["rows"]) == 2
    # a later upload without a template leaves the template of the graph as it is
    assert _upload(client, text.replace("ninety", "thirty"), title="Third note", graph_id=graph_id).status_code == 201
    assert client.get(f"/api/v1/mesh/uploads/json-templates?graph_id={graph_id}", headers=ADMIN).json()["own"] is True


def test_an_upload_is_real_unless_it_is_sent_as_invented(mesh):
    """The real data plan, step 1: the record keeps whether the file is invented, and a file sent without the mark is real."""
    client = TestClient(app)
    real = _upload(client, "Natural rubber lots are kept off the floor and used first in, first out. " * 3)
    assert real.status_code == 201, real.text
    assert real.json()["synthetic"] is False
    stored = json.loads((DATA / "ceat" / "contributions" / "E-03-U001.json").read_text())
    assert stored["synthetic"] is False
    invented = _upload(client, "An invented storage note for a demonstration of the upload. " * 3, title="Invented note", synthetic="true")
    assert invented.status_code == 201, invented.text
    assert invented.json()["synthetic"] is True
    assert json.loads((DATA / "ceat" / "contributions" / "E-03-U002.json").read_text())["synthetic"] is True
    listed = {u["document"]["id"]: u["synthetic"] for u in client.get("/api/v1/mesh/uploads", headers=ADMIN).json()["uploads"] if u["node_id"] == "ceat"}
    assert listed == {"ceat:E-03-U001": False, "ceat:E-03-U002": True}


@pytest.mark.parametrize("value, stored", [("true", True), ("yes", True), ("1", True), ("on", True), ("false", False), ("no", False), ("0", False), ("", False)])
def test_the_invented_mark_is_read_from_the_usual_form_values(mesh, value, stored):
    response = _upload(TestClient(app), "Natural rubber lots are kept off the floor and used first in, first out. " * 3, synthetic=value)
    assert response.status_code == 201, response.text
    assert response.json()["synthetic"] is stored


def test_a_malformed_invented_mark_is_refused_and_nothing_is_kept(mesh):
    response = _upload(TestClient(app), "Natural rubber lots are kept off the floor and used first in, first out. " * 3, synthetic="tru")
    assert response.status_code == 422
    assert not list((DATA / "ceat" / "contributions").glob("*.json"))


def test_the_mark_stays_when_an_input_is_removed_and_a_record_without_it_is_real(mesh):
    client = TestClient(app)
    doc_id = _upload(client, "An invented storage note for a demonstration of the upload. " * 3, synthetic="true").json()["document"]["id"]
    assert client.delete(f"/api/v1/mesh/uploads/{doc_id}", headers=ADMIN).status_code == 200
    path = DATA / "ceat" / "contributions" / "E-03-U001.json"
    removed = json.loads(path.read_text())
    assert removed["status"] == "removed" and removed["synthetic"] is True
    removed.pop("synthetic")  # a record written before the mark existed
    path.write_text(json.dumps(removed))
    listed = {u["document"]["id"]: u["synthetic"] for u in client.get("/api/v1/mesh/uploads", headers=ADMIN).json()["uploads"]}
    assert listed[doc_id] is False


def test_a_new_catalogue_item_takes_the_mark_of_the_upload_that_named_it(mesh):
    response = _upload(TestClient(app), "Fire drills in the bale store are held every month and logged by the shift lead. " * 3,
                       datapoint="new", new_item_title="Bale store fire drills", new_item_area="lessons", synthetic="true")
    assert response.status_code == 201, response.text
    item = json.loads((DATA / "ceat" / "added_items" / f"{response.json()['new_item']['code']}.json").read_text())
    assert item["synthetic"] is True


def test_the_json_of_an_uploaded_graph_loaded_back_corrects_that_graph_and_goes_with_it(mesh):
    from services import context_graph_ingest as ingested
    client = TestClient(app)
    made_up = _upload(client, "Rubber bales are stored covered and ventilated, and lots are issued first in, first out, every day.",
                      graph_name="Bale storage corrections", synthetic="true").json()
    ref = made_up["context_graph"]
    made = client.post("/api/v1/mesh/uploads/json-templates/render", json={"graph_id": ref["id"]}, headers=ADMIN).json()["output"]
    assert made["graph_id"] == ref["id"] and made["companies"] == ["CEAT"]
    # a company user may not correct a graph made by Upload input
    refused = client.post("/api/v1/context-graphs", json=made, headers=_headers("ceat"))
    assert refused.status_code == 422 and "only a mesh admin corrects it" in refused.json()["problems"][0]
    other = client.post("/api/v1/context-graphs", json={**made, "companies": ["KEC International"]}, headers=_headers("kec"))
    assert other.status_code == 422 and other.json()["problems"][0].startswith("graph_id: there is no context graph")  # as an id that does not exist
    first = client.post("/api/v1/context-graphs", json=made, headers=ADMIN)
    assert first.status_code == 201, first.text
    graph = first.json()["graph"]
    assert graph["corrects"] == ref["id"] and graph["name"] == "Bale storage corrections" and graph["synthetic"] is True
    # the changed file replaces the correction: the same graph, never a second one
    made["nodes"].append({"id": "extra", "type": "Concept", "name": "Ageing check", "company": None})
    second = client.post("/api/v1/context-graphs", json=made, headers=ADMIN).json()
    assert second["replaced"] and second["graph"]["id"] == graph["id"] and second["graph"]["nodes"] == graph["nodes"] + 1
    listed = client.get("/api/v1/context-graphs", headers=ADMIN).json()["graphs"]
    assert [g["corrects"] for g in listed if g["id"] == graph["id"]] == [ref["id"]]
    # dropping the uploaded graph drops its correction too
    dropped = client.delete(f"/api/v1/mesh/uploads/graphs/{ref['id']}", headers=ADMIN).json()
    assert dropped["corrections_dropped"] == [graph["id"]] and ingested.get(graph["id"]) is None


def test_a_dropped_graph_is_taken_off_the_list_and_its_records_stay_on_disk(mesh):
    client = TestClient(app)
    up = _upload(client, "A short note on covered storage, ventilation and first in, first out issue of the rubber lots.", graph_name="Graph to clear").json()
    gid, doc = up["context_graph"]["id"], up["document"]["id"]
    assert client.post(f"/api/v1/mesh/uploads/graphs/{gid}/clear", headers=ADMIN).status_code == 409  # it still has an input
    client.delete(f"/api/v1/mesh/uploads/graphs/{gid}", headers=ADMIN)
    assert any(g["id"] == gid and g["inputs"] == 0 for g in client.get("/api/v1/mesh/uploads", headers=ADMIN).json()["graphs"])
    assert client.post(f"/api/v1/mesh/uploads/graphs/{gid}/clear", headers=_headers("ceat")).status_code == 403
    cleared = client.post(f"/api/v1/mesh/uploads/graphs/{gid}/clear", headers=ADMIN)
    assert cleared.status_code == 200 and cleared.json()["cleared"] == 1
    listed = client.get("/api/v1/mesh/uploads", headers=ADMIN).json()
    assert all(g["id"] != gid for g in listed["graphs"]) and all(u["document"]["id"] != doc for u in listed["uploads"])
    kept = json.loads((DATA / "ceat" / "contributions" / f"{doc.split(':')[1]}.json").read_text())
    assert kept["status"] == "removed" and kept["cleared"]["by_role"] == "Mesh admin"  # the record is still on disk
    assert client.post(f"/api/v1/mesh/uploads/graphs/{gid}/clear", headers=ADMIN).status_code == 404


def test_the_model_reads_an_upload_after_the_write_lock_is_released(mesh, monkeypatch):
    """A long file read by the model must not hold up another upload, a removal or a drop."""
    import threading
    from services import uploads
    free = []

    def extraction(rt, node, record):
        got = []
        t = threading.Thread(target=lambda: got.append(uploads._WRITES.acquire(timeout=2) and (uploads._WRITES.release() or True)))
        t.start()
        t.join()
        free.append(got == [True])
        return {"links": 0}

    monkeypatch.setattr(uploads, "extract_record", extraction)
    up = _upload(TestClient(app), "The receipt check of every batch is written in the store log and signed each shift by the store lead.",
                 graph_name="Lock check", datapoint="E-02")
    assert up.status_code == 201, up.text
    assert free == [True] and up.json()["extraction"] == {"links": 0}


def test_a_record_file_is_parsed_once_until_it_changes_and_each_caller_gets_its_own_copy(tmp_path, monkeypatch):
    from knowledge import packgen
    path = tmp_path / "r.json"
    path.write_text(json.dumps({"status": "accepted", "document": {"tags": ["a"]}}), encoding="utf-8")
    reads = []
    real = json.loads
    monkeypatch.setattr(packgen.json, "loads", lambda text, *a, **k: reads.append(1) or real(text, *a, **k))
    first = packgen.cached_json(path)
    first["document"]["tags"].append("changed by the caller")
    assert packgen.cached_json(path)["document"]["tags"] == ["a"] and len(reads) == 1  # a copy each time, one read
    tmp = tmp_path / ".r.tmp"
    tmp.write_text(json.dumps({"status": "removed", "document": {"tags": ["a"]}}), encoding="utf-8")
    os.replace(tmp, path)  # the way every record is written
    assert packgen.cached_json(path)["status"] == "removed" and len(reads) == 2


def test_no_file_is_kept_under_the_roles_an_application_sends(mesh):
    """The node has no sharing rule for it, so nobody could read the file, not even its own company."""
    client = TestClient(app)
    from services import uploads
    assert "T-01" in uploads.datapoints_of("ceat")
    offered = client.get("/api/v1/mesh/uploads/items/ceat", headers=ADMIN).json()["items"]
    assert offered and "T-01" not in {i["code"] for i in offered}
    refused = client.post("/api/v1/mesh/uploads", data={"node_id": "ceat", "datapoint": "T-01"}, headers=ADMIN,
                          files={"file": ("a.md", b"Payroll note. The payroll run starts on the 25th of each month.", "text/plain")})
    assert refused.status_code == 422 and "no catalogue item T-01" in refused.json()["detail"]


def test_new_concepts_get_specific_fallback_tags_from_topics_titles_and_headings(mesh, monkeypatch):
    from services import upload_suggest, uploads
    from knowledge import packgen

    topic_id, topic = next(
        (node, data) for node, data in mesh.mesh.graph.nodes(data=True)
        if data.get("type") == "Topic" and data.get("subsidiary") == "ceat" and data.get("domain") == "engineering"
    )
    topic_label = topic["label"]
    text = (
        f"# {topic_label}\n\n"
        "## Infrared sensor calibration procedure\n\n"
        "The optical pyrometer uses a blackbody reference during quarterly calibration and verification."
    )
    monkeypatch.setattr(uploads, "concepts_in", lambda *args, **kwargs: {})
    monkeypatch.setattr(upload_suggest, "meaning_candidates", lambda *args, **kwargs: {})
    monkeypatch.setattr(upload_suggest, "confirm", lambda *args, **kwargs: None)

    suggestion = uploads.suggest(mesh, "calibration.md", text.encode(), "ceat", "E-03")
    response = _upload(
        TestClient(app),
        text,
        node_id="ceat",
        datapoint="E-03",
        title=topic_label,
        tags="",
        graph_name="Calibration fallback tags",
    )
    assert response.status_code == 201, response.text
    kept_tags = response.json()["document"]["tags"]

    for tags in (suggestion["tags"], kept_tags):
        topic_words = [word for word in packgen._tag(topic_label).split("-") if word not in {"and", "of", "the"}]
        assert "-".join(topic_words) in tags
        assert "infrared-sensor-calibration" in tags
        assert len(tags) <= 6
        assert all(len(tag.split("-")) >= 2 for tag in tags)
        assert not any(tag in {"report", "policy", "process", "data", "note", "document", "file", "guide", "manual"} for tag in tags)
    assert topic_id in response.json()["document"]["topics"]


def test_excel_cells_read_as_the_sheet_shows_them_and_title_rows_name_no_column():
    from openpyxl import Workbook
    from services.uploads import extract_text

    book = Workbook()
    sheet = book.active
    sheet.title = "Plan"
    sheet.append(["Maintenance schedule"])
    sheet.append(["Plant 2, Nashik"])
    sheet.append(["Machine", "Due on", "Load", "Cost", "Stroke"])
    sheet.append(["Mixer 4", date(2026, 10, 2), 0.25, 1234.5, 0.1 + 0.2])
    sheet["C4"].number_format = "0%"
    sheet["D4"].number_format = '"Rs" #,##0.00'
    tools = book.create_sheet("Tools")
    for value in ("Tool", "Torque wrench", "Feeler gauge"):
        tools.append([value])
    stream = BytesIO()
    book.save(stream)

    text, _ = extract_text("plan.xlsx", stream.getvalue())
    assert "Machine: Mixer 4\nDue on: 2026-10-02\nLoad: 25%\nCost: Rs 1234.5\nStroke: 0.3" in text
    assert "Maintenance schedule:" not in text and "Plant 2, Nashik" in text
    assert "Tool: Torque wrench" in text and "Tool: Feeler gauge" in text
