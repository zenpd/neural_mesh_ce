"""Upload by topic: a file and a topic are enough. The company comes from the login and the sharing starts closed."""
import io
import zipfile

from fastapi.testclient import TestClient

from api.main import app
from mcp_nodes.server_config import load_node_config
from tests.test_uploads import DATA, _headers, mesh  # noqa: F401 - mesh is the fixture

TOWER = "The Ravenna cooling tower is restarted only after valve seven is locked. The shift lead signs the restart sheet before the pump runs again."
LEAVE = "Leave requests are entered by Friday noon. The manager answers within two working days and the leave calendar shows the result."
ADMIN = _headers("ceat", ("group_user", "mesh_admin"))
OWN, OTHER = _headers("ceat"), _headers("kec")


def _send(client, text=TOWER, name="tower.txt", **fields):
    return client.post("/api/v1/mesh/uploads", data={"synthetic": "true", **fields}, files={"file": (name, text.encode(), "text/plain")}, headers=ADMIN)


def _ask(client, mesh, who):  # noqa: F811
    mesh.orchestrator.transport.configs["ceat"] = load_node_config("ceat", DATA)  # the running node reads its rules again by itself
    return client.post("/api/v1/mesh/query", json={"question": "CEAT: Who signs the restart sheet of the Ravenna cooling tower?", "purpose": "problem_solving",
                                                  "node_ids": ["ceat"]}, headers=who).text


def test_a_topic_is_read_by_its_own_company_until_it_is_shared(mesh):  # noqa: F811
    client = TestClient(app)
    first = _send(client, graph_name="Tower restart")
    assert first.status_code == 201, first.text
    record, topic = first.json(), first.json()["context_graph"]["id"]
    doc = record["document"]["id"]
    assert doc.startswith("ceat:")  # from the login
    second = _send(client, TOWER.replace("seven", "nine") + " A second note.", "second.txt", graph_id=topic).json()
    assert second["document"]["datapoint"] == record["document"]["datapoint"]  # one item for each company and topic
    assert "shift lead" in _ask(client, mesh, OWN)
    assert "shift lead" not in _ask(client, mesh, OTHER) and doc not in _ask(client, mesh, OTHER)  # not named as withheld either
    assert topic not in client.get("/api/v1/mesh/uploads", headers=OTHER).text
    route = f"/api/v1/mesh/uploads/graphs/{topic}/sharing"
    assert client.put(route, json={"audience": "group"}, headers=OWN).status_code == 403
    assert client.put(route, json={"audience": "group"}, headers=ADMIN).status_code == 200
    assert "shift lead" in _ask(client, mesh, OTHER)
    client.put(route, json={"audience": "company"}, headers=ADMIN)
    assert "shift lead" not in _ask(client, mesh, OTHER)


def test_each_subfolder_of_a_zip_is_a_topic(mesh):  # noqa: F811
    client, packed = TestClient(app), io.BytesIO()
    with zipfile.ZipFile(packed, "w") as z:
        z.writestr("set/tower/a.txt", TOWER)
        z.writestr("set/leave/b.txt", LEAVE)

    def post(check):
        return client.post("/api/v1/mesh/uploads/batch", data={"check": check}, files=[("files", ("set.zip", packed.getvalue(), "application/zip"))], headers=ADMIN).json()
    plan = post("true")
    assert plan["ok"] == 2 and all(e["title"] and "tags" in e for e in plan["entries"])
    saved = post("false")["saved"]
    assert len(saved) == 2 and len({r["document"]["datapoint"] for r in saved}) == 2


def test_the_item_numbers_skip_the_talent_item(mesh):  # noqa: F811
    client = TestClient(app)
    items = [_send(client, f"{TOWER} Note number {i} of the set.", f"n{i}.txt", graph_name=f"Subject {i}").json()["document"]["datapoint"] for i in range(6)]
    assert "ceat:F-04" not in items and len(set(items)) == 6


def test_what_is_typed_in_the_table_is_kept(mesh):  # noqa: F811
    client = TestClient(app)
    edits = '{"a.txt": {"topic": "Cooling tower", "title": "Restart rules", "tags": "tower, restart"}}'
    answer = client.post("/api/v1/mesh/uploads/batch", data={"edits": edits}, files=[("files", ("a.txt", TOWER.encode(), "text/plain")), ("files", ("b.txt", LEAVE.encode(), "text/plain"))], headers=ADMIN).json()
    saved = {r["path"]: r for r in answer["saved"]}
    assert saved["a.txt"]["context_graph"]["name"] == "Cooling tower" and saved["a.txt"]["document"]["title"] == "Restart rules"
    assert saved["a.txt"]["document"]["tags"] == ["tower", "restart"]


def test_a_topic_holds_files_of_two_companies_with_their_own_sharing(mesh):  # noqa: F811
    client = TestClient(app)
    ceat = _send(client, graph_name="Tower restart").json()
    kec = _send(client, LEAVE, "leave.txt", graph_name="tower restart", node_id="kec").json()
    topic = ceat["context_graph"]["id"]
    assert kec["context_graph"]["id"] == topic and kec["document"]["id"].startswith("kec:")
    assert client.put(f"/api/v1/mesh/uploads/graphs/{topic}/sharing", json={"audience": "group"}, headers=ADMIN).status_code == 200
    rules = {u["node_id"]: u["sharing"].get("audience") for u in client.get("/api/v1/mesh/uploads", headers=ADMIN).json()["uploads"] if u["context_graph"]["id"] == topic}
    assert rules == {"ceat": "group", "kec": "company"}
