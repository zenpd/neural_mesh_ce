"""What the pages and the downloads give of a document is what a search gives (services/sharing.py asks the rule of the node)."""
from __future__ import annotations

import dataclasses
from datetime import date

import pytest
from fastapi.testclient import TestClient

from api.main import app
from mcp_nodes.server import load_node_config
from services import sharing
from tests.test_uploads import ADMIN, DATA, _headers, mesh  # noqa: F401 - mesh is the fixture

SECRET = "The labour claim of the Ravenna tower job was settled at 41 lakh rupees after the dispute, and the site paid it in March."


@pytest.fixture
def rules(monkeypatch):
    """The rules of KEC with one item set as a test needs it."""
    def set_item(**fields):
        config = load_node_config("kec")
        item = {"title": "An item", "sensitivity": "Internal", "ceiling": "RAG", **fields}
        today = date.today().isoformat()
        changed = dataclasses.replace(config, datapoints={**config.datapoints, "L-02": item}, calendar_windows=({"start": today, "end": today},))
        monkeypatch.setattr(sharing, "_config", lambda node: changed)
    return set_item


@pytest.mark.parametrize("fields, level", [
    ({}, "RAG"), ({"ceiling": "SUM"}, "SUM"), ({"ceiling": "MD"}, "MD"), ({"ceiling": "LIVE"}, "MD"), ({"never_leave": True}, "MD"),
    ({"requires_approval": True}, "MD"), ({"blackout": "results_calendar"}, "MD"), ({"ceiling": "SUM", "upgrade_with_approval": "RAG"}, "SUM"),
    ({"purposes_allowed": ["compliance"]}, "MD"), ({"audience": "company"}, "MD")])
def test_an_item_gives_no_more_than_its_owner_allows_without_being_asked(rules, fields, level):
    rules(**fields)
    assert sharing.open_level("kec", "L-02", "ceat") == level


def test_an_unknown_item_and_rules_that_cannot_be_read_give_the_title_alone(monkeypatch):
    assert sharing.open_level("kec", "X-99", "ceat") == "MD"
    monkeypatch.setattr(sharing, "_config", lambda node: (_ for _ in ()).throw(ValueError("broken")))
    assert sharing.open_level("kec", "L-02", "ceat") == "MD"


def test_company_rag_is_open_to_the_owner_company_and_metadata_only_to_external(rules):
    rules(ceiling="RAG", never_leave=True)

    assert sharing.open_level("kec", "L-02", "kec") == "RAG"
    assert sharing.open_level("kec", "L-02", "ceat") == "MD"


def test_a_document_that_needs_an_approval_is_not_handed_out_by_a_download_or_a_graph_question(mesh):  # noqa: F811
    client = TestClient(app)
    up = client.post("/api/v1/mesh/uploads", data={"node_id": "kec", "datapoint": "L-02a", "synthetic": "true", "graph_name": "Ravenna annex", "title": "Ravenna annex"},
                     files={"file": ("annex.txt", SECRET.encode(), "text/plain")}, headers=ADMIN)
    assert up.status_code == 201, up.text
    doc, graph = up.json()["document"]["id"], up.json()["context_graph"]["id"]
    try:
        def download(who):
            return client.get(f"/api/v1/mesh/uploads/{doc}/graph", params={"format": "pack"}, headers=who)

        def ask(who):
            return client.post(f"/api/v1/context-graphs/{graph}/query", json={"question": "What was the Ravenna labour claim settled at?"}, headers=who)
        stranger = _headers("ceat")
        assert download(stranger).status_code == 200 and "41 lakh" not in download(stranger).text and "Ravenna annex" in download(stranger).text
        assert "41 lakh" not in client.get(f"/api/v1/mesh/uploads/graphs/{graph}", params={"format": "pack"}, headers=stranger).text
        assert ask(stranger).json().get("passages", []) == [] and "41 lakh" not in ask(stranger).text
        for reader in (_headers("kec"), ADMIN):
            assert "41 lakh" in download(reader).text and ask(reader).json()["passages"]
    finally:
        assert client.delete(f"/api/v1/mesh/uploads/{doc}", headers=ADMIN).status_code == 200
        (DATA / "kec" / "contributions" / f"{doc.split(':', 1)[1]}.json").unlink()  # the record of a removed input would stay for the other tests
