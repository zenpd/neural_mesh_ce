"""Entities and links taken from the text of an upload: code links known concepts named in one sentence, the model adds
entities only where the text holds them, every link starts proposed and keeps its decision, the view shows them by the
rule for the text, and the quality notes of a context graph name what to look at."""
from __future__ import annotations

import json

from fastapi.testclient import TestClient

from api.main import app
from services import context_graph_ingest as ingested
from services import graph_extract
from tests.test_uploads import ADMIN, DATA, _headers, _upload, mesh  # noqa: F401 - mesh is the fixture


def _concepts(rt, n=2):
    return [d["label"] for _, d in rt.mesh.graph.nodes(data=True) if d.get("type") == "Concept" and d.get("label") and len(d["label"]) > 4][:n]


def _clean():
    for node in ("ceat", "others"):
        for path in (DATA / node / graph_extract.FOLDER).glob("*.json"):
            path.unlink()


def test_two_known_concepts_in_one_sentence_become_a_proposed_link_shown_and_decided(mesh):
    _clean()
    client = TestClient(app)
    a, b = _concepts(mesh)
    text = f"Our plant checks {a} together with {b} at every receipt. The rest of this note is about storage and first in, first out issue."
    up = _upload(client, text, graph_name="Extraction check", datapoint="E-02")
    assert up.status_code == 201, up.text
    body = up.json()
    assert body["extraction"]["links"] == 1 and body["extraction"]["proposed"] == 1 and body["extraction"]["model"] == "no model"
    doc_id, graph_id = body["document"]["id"], body["context_graph"]["id"]
    kept = graph_extract.read(doc_id)
    link = kept["links"][0]
    assert link["type"] == "RELATED_TO" and link["by"] == "code" and link["status"] == "proposed" and a in link["evidence"]
    # the view shows the link, proposed, with its evidence, and the quality notes say it waits for review
    view = client.get(f"/api/v1/mesh/uploads/graphs/{graph_id}", headers=ADMIN).json()
    edge = next(e for e in view["edges"] if e["id"] == link["id"])
    assert edge["status"] == "proposed" and edge["document"] == doc_id and edge["evidence"] == link["evidence"]
    assert edge["priority"] == "low"  # a link between two topics: no person is asked, it stays proposed
    assert any("1 link of low priority is kept as proposed without asking anyone" in q["text"] for q in view["quality"])
    # another company may not decide, the owning company and a mesh admin may
    url = f"/api/v1/mesh/uploads/{doc_id}/links/{link['id']}"
    assert client.post(url, json={"status": "approved"}, headers=_headers("kec")).status_code == 403
    assert client.post(url, json={"status": "maybe"}, headers=ADMIN).status_code == 422
    decided = client.post(url, json={"status": "approved"}, headers=_headers("ceat"))
    assert decided.status_code == 200 and decided.json()["status"] == "approved" and decided.json()["decided"]["by_company"] == "ceat"
    # a second extraction keeps the decision
    from services import uploads
    graph_extract.extract(mesh, "ceat", uploads.record_of("ceat", doc_id))
    assert graph_extract.read(doc_id)["links"][0]["status"] == "approved"
    # a rejected link leaves the view
    client.post(url, json={"status": "rejected"}, headers=ADMIN)
    view = client.get(f"/api/v1/mesh/uploads/graphs/{graph_id}", headers=ADMIN).json()
    assert all(e["id"] != link["id"] for e in view["edges"])
    # the JSON download carries the approved link as an edge
    client.post(url, json={"status": "approved"}, headers=ADMIN)
    made = client.post("/api/v1/mesh/uploads/json-templates/render", json={"graph_id": graph_id}, headers=ADMIN).json()["output"]
    assert any(e["id"] == link["id"] and e["status"] == "approved" for e in made["edges"])


def test_the_text_of_a_summary_item_gives_its_links_to_its_own_company_only(mesh):
    _clean()
    client = TestClient(app)
    a, b = _concepts(mesh)
    up = _upload(client, f"The team reviews {a} and {b} in one meeting each month, and records the outcome.", graph_name="Summary item links", datapoint="E-02").json()
    graph_id = up["context_graph"]["id"]  # E-02 of CEAT gives its summary only to the other companies
    own = client.get(f"/api/v1/mesh/uploads/graphs/{graph_id}", headers=_headers("ceat")).json()
    other = client.get(f"/api/v1/mesh/uploads/graphs/{graph_id}", headers=_headers("kec"))
    assert any(e.get("by") for e in own["edges"])
    assert other.status_code == 404 or not any(e.get("by") for e in other.json()["edges"])


def test_the_model_part_keeps_only_what_the_text_holds(mesh):
    _clean()
    a = _concepts(mesh, 1)[0]
    text = f"Mixer M-01 uses the rotor seal RS-200. The seal RS-200 wears near {a} after six months."
    reply = {"entities": [{"name": "RS-200", "type": "part"}, {"name": "Mixer M-01", "type": "Machine"}, {"name": "Turbine T-9", "type": "Machine"},
                          {"name": a, "type": "Concept"}],
             "links": [{"source": "Mixer M-01", "relation": "uses part", "target": "RS-200", "evidence": "Mixer M-01 uses the rotor seal RS-200."},
                       {"source": "RS-200", "relation": "WEARS_NEAR", "target": a, "evidence": f"The seal RS-200 wears near {a} after six months."},
                       {"source": "Turbine T-9", "relation": "DRIVES", "target": "RS-200", "evidence": "Turbine T-9 drives RS-200."},
                       {"source": "Mixer M-01", "relation": "FEEDS", "target": "RS-200", "evidence": "Mixer M-01 feeds RS-200 every day."}]}
    calls = []
    record = {"document": {"id": "ceat:E-03-U900", "body": text, "concepts": [next(n for n, d in mesh.mesh.graph.nodes(data=True) if d.get("label") == a)]}}
    out = graph_extract.extract(mesh, "ceat", record, lambda *args: calls.append(args) or json.dumps(reply))
    from services.context import prompts
    assert calls and calls[0][0] == "extract" and calls[0][3] == prompts.load("extract").version
    names = {e["name"]: e for e in out["entities"]}
    assert set(names) == {"RS-200", "Mixer M-01"} and names["RS-200"]["type"] == "Part" and names["Mixer M-01"]["type"] == "Asset" and names["RS-200"]["id"] == "entity:ceat:rs-200"
    kinds = {(link["type"], link["by"]) for link in out["links"]}
    assert ("USES", "model") in kinds  # "uses part" is read as the listed relation USES
    assert not any(link["type"] == "WEARS_NEAR" for link in out["links"])  # a relation outside the list is left out
    assert not any(link["type"] in ("DRIVES", "FEEDS") for link in out["links"])  # not in the text, or evidence not in the text
    assert all(link["status"] == "proposed" for link in out["links"]) and out["model"] == "made"
    # a reply that is not JSON leaves the code part only
    bad = graph_extract.extract(mesh, "ceat", record, lambda *args: "no idea")
    assert bad["entities"] == [] and all(link["by"] == "code" for link in bad["links"])


def test_quality_notes_name_an_input_with_no_concept_and_a_repeated_file(mesh):
    _clean()
    client = TestClient(app)
    first = _upload(client, "Zorbly quint flaxen tessellate wobbling yurt, and more zorbly quint words that name nothing known.",
                    graph_name="Quality check", tags="", datapoint="E-02", source_id="quality-input-one").json()
    graph_id = first["context_graph"]["id"]
    _upload(client, "Zorbly quint flaxen tessellate wobbling yurt, and more zorbly quint words that name nothing known.",
            title="Copy", graph_id=graph_id, tags="", datapoint="E-02", source_id="quality-input-two")
    texts = [q["text"] for q in client.get(f"/api/v1/mesh/uploads/graphs/{graph_id}", headers=ADMIN).json()["quality"]]
    assert any(t.startswith("2 inputs link to no known concept") for t in texts), texts
    assert any("are the same file" in t for t in texts), texts


def test_quality_of_an_ingested_graph():
    record = {"nodes": [{"id": "a", "type": "Part", "name": "Seal"}, {"id": "b", "type": "Part", "name": "seal"}, {"id": "c", "type": "Machine", "name": "Mixer"},
                        {"id": "d", "type": "Unknown", "name": "d"}, {"id": "e", "type": "Site", "name": "Plant"}, {"id": "f", "type": "Site", "name": "Store"}],
              "edges": [{"source": "a", "target": "c"}, {"source": "d", "target": "c"}, {"source": "e", "target": "f"}]}
    texts = [q["text"] for q in ingested.quality(record)]
    assert texts[0] == '1 node has no edge: "seal"' and 'Part "seal"' in texts[1] and "1 node is of type Unknown" in texts[2] and "2 separate parts" in texts[3]
    whole = {"nodes": record["nodes"][:3], "edges": [{"source": "a", "target": "c"}, {"source": "b", "target": "c"}]}
    whole["nodes"][1] = {"id": "b", "type": "Part", "name": "Gasket"}
    assert ingested.quality(whole)[0]["level"] == "ok"


def test_extraction_of_existing_inputs_writes_nothing_without_write(mesh):
    _clean()
    client = TestClient(app)
    a, b = _concepts(mesh)
    doc_id = _upload(client, f"{a} and {b} are checked in the same sentence here, for the dry run.", graph_name="Dry run", datapoint="E-02").json()["document"]["id"]
    (DATA / "ceat" / graph_extract.FOLDER / f"{doc_id.split(':')[1]}.json").unlink()  # as if it was uploaded before the step existed
    assert client.post("/api/v1/mesh/uploads/extractions", headers=_headers("ceat")).status_code == 403
    dry = client.post("/api/v1/mesh/uploads/extractions", headers=ADMIN).json()
    row = next(d for d in dry["documents"] if d["document"] == doc_id)
    assert dry["written"] is False and row["links"] == 1 and graph_extract.read(doc_id) is None
    wet = client.post("/api/v1/mesh/uploads/extractions?write=true", headers=ADMIN).json()
    assert any(d["document"] == doc_id for d in wet["documents"]) and graph_extract.read(doc_id)["links"][0]["status"] == "proposed"


def test_the_model_reads_the_whole_of_a_long_text_in_parts_that_cut_no_sentence(mesh):
    line = "The mixer M-07 uses the rotor seal RS-200 on the second shift of every week. "
    text = (line * 30 + "\n") * 9  # about 21,000 characters
    parts = graph_extract._parts(text)
    assert len(parts) == 4 and "".join(parts) == text and all(len(p) <= graph_extract.MODEL_TEXT_CHARS for p in parts)
    assert all(p.endswith(("\n", ". ")) for p in parts[:-1])
    seen = []
    reply = json.dumps({"entities": [{"name": "mixer M-07", "type": "Machine"}, {"name": "rotor seal RS-200", "type": "Part"}],
                        "links": [{"source": "mixer M-07", "relation": "USES_PART", "target": "rotor seal RS-200", "evidence": line.strip()}]})
    record = {"document": {"id": "ceat:E-03-U901", "body": text, "concepts": []}}
    out = graph_extract.extract(mesh, "ceat", record, lambda step, system, user, version: seen.append(user) or reply)
    assert len(seen) == 4 and out["model"] == "made, 4 of 4 parts read"
    assert [(link["type"], link["by"]) for link in out["links"] if link["by"] == "model"] == [("USES", "model")]  # the same link from four parts is kept once
    assert len(graph_extract._parts("x" * (graph_extract.MODEL_PARTS * graph_extract.MODEL_TEXT_CHARS + 5))) == graph_extract.MODEL_PARTS


def test_names_of_people_are_replaced_by_roles_before_anything_is_kept(mesh):
    _clean()
    a = _concepts(mesh, 1)[0]
    cid = next(n for n, d in mesh.mesh.graph.nodes(data=True) if d.get("label") == a)
    text = (f"Asha Rao: Asha Rao, the Practice Head, approves the access to {a} for every new joiner.\n"
            f"Vikram Iyer: The next step is that Vikram prepares the rollout readiness checklist for {a} by Friday.\n"
            "Asha Rao: Thanks, that works.\nVikram Iyer: I will share it.\n"
            "Note: the next call is on Monday.\nNote: the minutes go to the team.\n"
            "Access to ZenFusion is approved by the Practice Head.")
    reply = {"entities": [{"name": "ZenFusion", "type": "System"}, {"name": "Practice Head", "type": "Role"}, {"name": "Asha Rao", "type": "Role"}],
             "links": [{"source": "ZenFusion", "relation": "APPROVED_BY", "target": "Practice Head", "evidence": "Access to ZenFusion is approved by the Practice Head."},
                       {"source": a, "relation": "APPROVED_BY", "target": "Asha Rao", "evidence": f"Asha Rao, the Practice Head, approves the access to {a} for every new joiner."}],
             "people": [{"name": "Asha Rao", "role": "Practice Head"}, {"name": "Vikram Iyer", "role": "CTO of Mars"}]}
    record = {"document": {"id": "ceat:E-03-U901", "body": text, "concepts": [cid]}}
    out = graph_extract.extract(mesh, "ceat", record, lambda *args: json.dumps(reply))
    kept = graph_extract.read("ceat:E-03-U901")
    written = json.dumps(kept)
    for name in ("Asha", "Rao", "Vikram", "Iyer"):
        assert name not in written  # not in evidence, statement names, statement sentences or entities
    assert "Asha Rao" in out["_people"] and "_people" not in kept and kept["names_replaced"] >= 2
    assert out["_people"]["Asha Rao"] == "the Practice Head"  # the role the text states
    assert out["_people"]["Vikram Iyer"] == graph_extract.PARTICIPANT  # a role the text does not state is not taken
    assert "Note" not in out["_people"]  # a label in front of a line is not a speaker
    assert not any(e["name"] == "Asha Rao" for e in kept["entities"])  # a thing named after a person is left out, with its links
    action = next(e for e in kept["entities"] if e.get("type") == "Action")
    assert not any(link["evidence"].startswith(("A participant:", "The Practice Head:")) for link in kept["links"])  # the speaker is dropped, not named by role
    assert "that a participant prepares the rollout readiness checklist" in action["sentence"] and "participant" in action["name"].lower()


def test_a_name_that_is_also_an_ordinary_word_stays_as_the_word():
    people = graph_extract.people_map("Will Smith: we will start.\nWill Smith: the plan holds.", [])
    assert people["Will Smith"] == graph_extract.PARTICIPANT and "Smith" in people and "Will" not in people
    assert graph_extract.hide_people("Smith said we will start.", people) == "A participant said we will start."


def test_the_numbered_questions_and_headings_of_a_manual_are_not_speakers():
    manual = "\n".join(["Operational Guidance: read this first.", "Q1: How is leave applied?", "Ans: Through the portal.",
                         *[f"Line {i} of the manual says what a joiner does on day {i}." for i in range(40)],
                         "Operational Guidance: ask the manager.", "Q1: again", "Ans: again"])
    assert graph_extract.speakers(manual) == set()


def test_the_extraction_file_says_which_model_and_prompt_made_it(mesh):
    _clean()
    text = "Mixer M-01 uses the rotor seal RS-200. Nothing else is stated here about the plant."
    reply = {"entities": [{"name": "RS-200", "type": "Part"}, {"name": "Mixer M-01", "type": "Asset"}, {"name": "Turbine T-9", "type": "Asset"}],
             "links": [{"source": "Mixer M-01", "relation": "USES", "target": "RS-200", "evidence": "Mixer M-01 uses the rotor seal RS-200."},
                       {"source": "Turbine T-9", "relation": "USES", "target": "RS-200", "evidence": "Turbine T-9 uses RS-200."}]}
    record = {"document": {"id": "ceat:E-03-U902", "body": text, "concepts": []}}
    out = graph_extract.extract(mesh, "ceat", record, lambda *args: json.dumps(reply))
    assert out["model_counts"] == {"parts": 1, "parts_read": 1, "entities_proposed": 3, "entities_kept": 2, "links_proposed": 2, "links_kept": 1, "statements_proposed": 0, "statements_kept": 0}
    events = [{"step": "extract", "model": "m-1", "tier": "cloud", "prompt_version": "mesh_extract_v5", "decision": "made", "tokens_in": 100, "tokens_out": 40},
              {"step": "extract", "model": "m-1", "tier": "cloud", "prompt_version": "mesh_extract_v5", "decision": "failed"},
              {"step": "verify", "model": "m-1", "tier": "cloud", "prompt_version": "mesh_verify_v2", "decision": "blocked_by_policy"}]
    made_by = graph_extract.stamp("ceat:E-03-U902", events)
    kept = graph_extract.read("ceat:E-03-U902")
    assert kept["made_by"] == made_by and made_by["policy"].endswith(".json")
    assert made_by["steps"]["extract"] == {"model": "m-1", "tier": "cloud", "prompt": "mesh_extract_v5", "made": 1, "blocked": 0, "skipped": 0, "failed": 1, "tokens_in": 100, "tokens_out": 40}
    assert made_by["steps"]["verify"]["blocked"] == 1
    assert graph_extract.stamp("ceat:E-03-U902", []) is None  # no model call: nothing is written


def test_the_model_lists_decisions_actions_and_risks_however_they_are_worded(mesh):
    _clean()
    a = _concepts(mesh, 1)[0]
    cid = next(n for n, d in mesh.mesh.graph.nodes(data=True) if d.get("label") == a)
    text = (f"# Release review\n\nThe team will not ship the {a} change before the rollback rehearsal has passed twice.\n"
            "Finance owes the revised estimate to the steering group on 14 March.\n"
            "Nobody has rehearsed the address mapping, which could delay the cutover by a week.\n"
            "We agreed to move the review to Monday so that the plant lead can join it.\n"
            "Is the test tenant stable enough for this?\n")
    reply = {"entities": [], "links": [], "people": [], "statements": [
        {"kind": "decision", "name": "No release before two passed rollback rehearsals", "sentence": f"The team will not ship the {a} change before the rollback rehearsal has passed twice."},
        {"kind": "action", "name": "Finance sends the revised estimate by 14 March", "sentence": "Finance owes the revised estimate to the steering group on 14 March."},
        {"kind": "risk", "name": "Address mapping is not yet rehearsed", "sentence": "Nobody has rehearsed the address mapping, which could delay the cutover by a week."},
        {"kind": "risk", "name": "Invented", "sentence": "The vendor may withdraw support for the old tenant next year."},
        {"kind": "question", "name": "Tenant", "sentence": "Is the test tenant stable enough for this?"},
        {"kind": "decision", "name": "Move the review to Monday", "sentence": "We agreed to move the review to Monday so that the plant lead can join it."}]}
    seen = []
    record = {"document": {"id": "ceat:E-03-U903", "title": "Release review notes", "body": text, "concepts": [cid]}}
    out = graph_extract.extract(mesh, "ceat", record, lambda step, system, user, version: seen.append(user) or json.dumps(reply))
    assert "Document: Release review notes. Part 1 of 1." in seen[0]  # the part is told the document it belongs to
    stated = {e["name"]: e for e in out["entities"] if e["type"] in ("Decision", "Action", "Risk")}
    assert set(stated) == {"No release before two passed rollback rehearsals", "Finance sends the revised estimate by 14 March",
                           "Address mapping is not yet rehearsed", "Move the review to Monday"}  # not in the text, or a question: left out
    assert all(e["by"] == "model" for e in stated.values())  # the sentence in a set wording is the same statement, kept once
    assert out["model_counts"]["statements_proposed"] == 6 and out["model_counts"]["statements_kept"] == 4
    first = stated["No release before two passed rollback rehearsals"]
    kinds = {(link["type"], link["by"]) for link in out["links"] if first["id"] in (link["source"], link["target"])}
    assert kinds == {("HAS_DECISION", "model"), ("ABOUT", "code")}
    # with no model the set wordings still give the one they know
    plain = graph_extract.extract(mesh, "ceat", record, None)
    assert [e["name"] for e in plain["entities"] if e["type"] == "Decision"] == ["Move the review to Monday so that the plant lead ..."]


def test_a_part_is_told_the_heading_it_stands_under():
    text = "# Handbook\n\nIntro line.\n\n4.2 Leave policy\n\nLeave is applied for on the portal.\n\nMore text here."
    assert graph_extract.heading_before(text, text.index("More text")) == "4.2 Leave policy"
    assert graph_extract.heading_before(text, text.index("Intro")) == "Handbook"
    assert graph_extract.heading_before(text, 0) is None


def test_a_thing_the_model_also_lists_as_a_person_is_not_replaced():
    text = "Finance approves the estimate. Maya Chen, the Delivery Lead, signs it. May is the month of the review and it may slip."
    listed = [{"name": "Finance", "role": ""}, {"name": "Maya Chen", "role": "Delivery Lead"}, {"name": "May", "role": ""}]
    people = graph_extract.people_map(text, listed, {"finance"})
    assert "Finance" not in people and "May" not in people and people["Maya Chen"] == "the Delivery Lead"
    assert graph_extract.hide_people("Finance approves what Maya Chen signs.", people) == "Finance approves what the Delivery Lead signs."
