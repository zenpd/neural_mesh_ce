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
                                                  "nodes": ["ceat"]}, headers=who).text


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
    ledger = client.get("/api/v1/mesh/governance", headers=ADMIN).json()["audit"]
    assert any(e["action"] == "topic_sharing_changed" and e["decision"] == "SHARED_WITH_GROUP" and e["datapoint_id"] in record["document"]["datapoint"] for e in ledger)
    assert client.get("/api/v1/mesh/governance/audit/verify", headers=ADMIN).json()["valid"]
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


def test_another_title_leaves_the_tags_and_a_broken_file_is_refused_in_plain_words(mesh):  # noqa: F811
    client = TestClient(app)

    def check(edits="{}"):
        files = [("files", ("tower.txt", TOWER.encode(), "text/plain")), ("files", ("notes.docx", b"no Word file", "application/octet-stream"))]
        return {e["path"]: e for e in client.post("/api/v1/mesh/uploads/batch", data={"check": "true", "edits": edits}, files=files, headers=ADMIN).json()["entries"]}
    before, after = check(), check('{"tower.txt": {"title": "Zebra crossing plan"}}')
    assert after["tower.txt"]["title"] == "Zebra crossing plan" and after["tower.txt"]["tags"] == before["tower.txt"]["tags"] != []
    assert before["notes.docx"]["reason"].startswith("The Word file could not be read. It may be damaged") and "Error" not in before["notes.docx"]["reason"]


def test_a_topic_holds_files_of_two_companies_with_their_own_sharing(mesh):  # noqa: F811
    client = TestClient(app)
    ceat = _send(client, graph_name="Tower restart").json()
    kec = _send(client, LEAVE, "leave.txt", graph_name="tower restart", node_id="kec").json()
    topic = ceat["context_graph"]["id"]
    assert kec["context_graph"]["id"] == topic and kec["document"]["id"].startswith("kec:")
    assert client.put(f"/api/v1/mesh/uploads/graphs/{topic}/sharing", json={"audience": "group"}, headers=ADMIN).status_code == 200
    rules = {u["node_id"]: u["sharing"].get("audience") for u in client.get("/api/v1/mesh/uploads", headers=ADMIN).json()["uploads"] if u["context_graph"]["id"] == topic}
    assert rules == {"ceat": "group", "kec": "company"}


def _items(node):
    return sorted(p.stem for p in (DATA / node / "added_items").glob("*.json"))


def test_a_login_of_no_company_is_refused_in_plain_words(mesh):  # noqa: F811
    client, group = TestClient(app), _headers("group", ("group_user", "mesh_admin"))
    one = client.post("/api/v1/mesh/uploads", data={"synthetic": "true"}, files={"file": ("a.txt", TOWER.encode(), "text/plain")}, headers=group)
    many = client.post("/api/v1/mesh/uploads/batch", files=[("files", ("a.txt", TOWER.encode(), "text/plain"))], headers=group)
    assert one.status_code == many.status_code == 422
    assert all("Choose the company" in r.json()["detail"] for r in (one, many))


def test_a_first_file_that_is_refused_leaves_no_item_and_no_topic(mesh, monkeypatch):  # noqa: F811
    from services import upload_kind
    client, before = TestClient(app, raise_server_exceptions=False), _items("ceat")
    assert _send(client, "short", graph_name="Broken").status_code == 422
    with monkeypatch.context() as m:
        m.setattr(upload_kind, "detect", lambda *a, **k: 1 / 0)  # fails after the topic's item was chosen
        assert _send(client, graph_name="Broken").status_code == 500
    assert _items("ceat") == before
    assert "Broken" not in client.get("/api/v1/mesh/uploads", headers=ADMIN).text


def test_files_kept_under_a_catalogue_item_keep_their_item_and_sharing_in_a_topic(mesh):  # noqa: F811
    client = TestClient(app)

    def folder(text, **fields):
        return client.post("/api/v1/mesh/uploads/batch", data={"update_existing": "true", **fields},
                           files=[("files", ("Tower restart/tower.txt", text.encode(), "text/plain"))], headers=ADMIN).json()
    old = folder(TOWER, datapoint="E-03")["saved"][0]
    topic = old["context_graph"]["id"]
    again = folder(TOWER.replace("seven", "nine"))["saved"][0]  # the page sends no item any more
    assert again["document"]["datapoint"] == "ceat:E-03" and again["revision_number"] == 2
    new = _send(client, LEAVE, "leave.txt", graph_id=topic).json()
    assert new["document"]["datapoint"] != "ceat:E-03"
    assert client.put(f"/api/v1/mesh/uploads/graphs/{topic}/sharing", json={"audience": "group"}, headers=ADMIN).status_code == 200
    shown = {u["document"]["id"]: u["sharing"].get("audience") for u in client.get("/api/v1/mesh/uploads", headers=ADMIN).json()["uploads"]}
    assert shown[new["document"]["id"]] == "group" and shown[again["document"]["id"]] is None
    newer = _send(client, LEAVE + " Updated in March.", "leave.txt", replaces=new["document"]["id"]).json()
    assert newer["document"]["datapoint"] == new["document"]["datapoint"] and newer["context_graph"]["id"] == topic


def test_the_item_of_a_topic_takes_no_file_of_another_topic(mesh):  # noqa: F811
    client = TestClient(app)
    code = _send(client, graph_name="Tower restart").json()["document"]["datapoint"].split(":")[1]
    assert code not in [i["code"] for i in client.get("/api/v1/mesh/uploads/items/ceat", headers=ADMIN).json()["items"]]
    refused = _send(client, LEAVE, "leave.txt", graph_name="Leave", datapoint=code)
    assert refused.status_code == 422 and "one topic" in refused.json()["detail"]


def test_what_a_company_shared_does_not_open_files_added_after_it_took_all_out(mesh):  # noqa: F811
    client = TestClient(app)
    first = _send(client, graph_name="Tower restart").json()
    topic = first["context_graph"]["id"]
    client.put(f"/api/v1/mesh/uploads/graphs/{topic}/sharing", json={"audience": "group"}, headers=ADMIN)
    assert client.delete(f"/api/v1/mesh/uploads/{first['document']['id']}", headers=ADMIN).status_code == 200
    assert _send(client, LEAVE, "leave.txt", graph_id=topic).status_code == 201
    listed = [u for u in client.get("/api/v1/mesh/uploads", headers=ADMIN).json()["uploads"] if u["context_graph"]["id"] == topic]
    assert [u["sharing"].get("audience") for u in listed if u["status"] == "accepted"] == ["company"]


def test_a_removed_topic_leaves_the_search_index_although_git_set_the_pack_file_back(mesh):  # noqa: F811
    import sqlite3

    from knowledge import packgen
    client = TestClient(app)
    pack = packgen.DATA / "ceat" / "packs" / packgen.domain_of("F-01") / "pack.json"
    before = pack.read_bytes()
    sent = _send(client, graph_name="Tower restart").json()

    def rows():
        with sqlite3.connect(packgen.DATA / "ceat" / "index.db") as index:
            return index.execute("SELECT count(*) FROM idx WHERE doc_id LIKE ?", (sent["document"]["id"] + "%",)).fetchone()[0]
    assert rows() > 0
    pack.write_bytes(before)
    assert client.delete(f"/api/v1/mesh/uploads/graphs/{sent['context_graph']['id']}", headers=ADMIN).status_code == 200
    assert rows() == 0


def test_folders_sent_twice_capitals_and_the_shared_company(mesh):  # noqa: F811
    client = TestClient(app)

    def post(*files, **fields):
        return client.post("/api/v1/mesh/uploads/batch", data=fields, files=[("files", (n, t.encode(), "text/plain")) for n, t in files], headers=ADMIN).json()
    pair = (("hr/a.txt", TOWER), ("hr/b.txt", LEAVE))
    first = post(*pair, edits='{"a.txt": {"topic": "IT"}, "b.txt": {"topic": "it"}}')["saved"]  # a short name a person typed stays
    assert {r["context_graph"]["name"] for r in first} == {"IT"} and len({r["document"]["datapoint"] for r in first}) == 1
    again = post(*pair)
    assert not again["saved"] and all("already an input" in r["reason"] for r in again["refused"])
    assert len(post(*pair, node_id="kec", edits='{"a.txt": {"topic": "IT"}, "b.txt": {"topic": "IT"}}')["saved"]) == 2  # its own files to another company
    listed = "file,topic,company\nx.txt,It,CEAT\ny.txt,It,Others\n"
    both = post(("inputs.csv", listed), ("x.txt", TOWER + " Third note."), ("y.txt", LEAVE + " Fourth note."))["saved"]
    assert {r["node_id"] for r in both} == {"ceat", "others"} and len({r["context_graph"]["id"] for r in both}) == 1


def test_two_at_the_same_moment_make_one_item(mesh):  # noqa: F811
    from concurrent.futures import ThreadPoolExecutor

    from services import uploads
    admin = {"company": "ceat", "roles": ["mesh_admin"]}

    def add(i):
        return uploads.add_upload(mesh, admin, "ceat", "", "note", "", f"n{i}.txt", f"{TOWER} Note {i}.".encode(), graph_name="Tower restart", synthetic=True)
    with ThreadPoolExecutor(4) as pool:
        made = list(pool.map(add, range(4)))
    assert len({r["document"]["datapoint"] for r in made}) == 1 and len({r["context_graph"]["id"] for r in made}) == 1
    assert len({r["document"]["id"] for r in made}) == 4


def test_a_file_by_topic_is_found_when_the_question_names_a_concept_of_another_area(mesh):  # noqa: F811
    client = TestClient(app)
    doc = _send(client, "Bales stand on pallets and never on the floor, at most four layers high. The oldest bale leaves first.", "bales.txt",
                graph_name="Warehouse").json()["document"]["id"]  # it lies in the area "corporate"
    mesh.orchestrator.transport.configs["ceat"] = load_node_config("ceat", DATA)
    for nodes in (None, ["ceat"]):
        answer = client.post("/api/v1/mesh/query", json={"question": "Natural rubber storage: how many layers high do the bales stand on pallets?",
                                                        "purpose": "problem_solving", **({"nodes": nodes} if nodes else {})}, headers=OWN).json()
        assert doc in [r["document"] for r in answer["sources"]], answer["routing"]
        assert not answer["routing"]["domains"]


def test_a_file_of_the_own_company_answers_although_a_concept_leads_to_other_companies(mesh):  # noqa: F811
    """"Natural rubber storage" is known from CEAT. A Zensar person asks about the note of Zensar that uses the same words."""
    client = TestClient(app)
    admin = _headers("zensar", ("group_user", "mesh_admin"))
    note = "Audit of the client Meridian. The checklist for natural rubber storage is sent to Meridian within 17 days after the visit."
    sent = client.post("/api/v1/mesh/uploads", data={"synthetic": "true", "graph_name": "Meridian audit"}, files={"file": ("meridian.txt", note.encode(), "text/plain")}, headers=admin)
    assert sent.status_code == 201, sent.text
    mesh.orchestrator.transport.configs["zensar"] = load_node_config("zensar", DATA)

    def ask(question, who="zensar"):
        body = client.post("/api/v1/mesh/query", json={"question": question, "purpose": "problem_solving"}, headers=_headers(who)).json()
        return body["routing"]["subsidiaries"], [e["document"] for e in body["evidence"]]
    doc = sent.json()["document"]["id"]
    asked, found = ask("When is the natural rubber storage checklist sent to Meridian?")
    assert "ceat" in asked and "zensar" in asked and doc in found
    asked, found = ask("How is the incoming quality control of natural rubber lots done?")  # no file of Zensar holds these words
    assert "ceat" in asked and "zensar" not in asked and doc not in found
    asked, found = ask("What is the natural rubber storage practice in the covered warehouse?")  # the file mentions the concept and says nothing on this
    assert "ceat" in asked and "zensar" not in asked and doc not in found
    assert "zensar" not in ask("What are the natural rubber storage practices of CEAT?")[0]  # a named company is asked alone
