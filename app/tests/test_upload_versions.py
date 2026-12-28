"""A changed file takes the place of its earlier version when the person says so, also when its name was changed, and
never the place of a document of another company or of another file of the same folder."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from api.main import app
from mcp_nodes.auth import CallerContext
from mcp_nodes.server import load_node_config, search_node
from services.upload_versions import stem_of
from tests.test_uploads import ADMIN, DATA, mesh  # noqa: F401 - mesh is the fixture

BASE = "/api/v1/mesh/uploads"
TEXT = "Forklift battery changeover. A spare battery is swapped only when it reads {} percent or more. The charger log is filled at every swap."


@pytest.mark.parametrize("name, stem", [
    ("note.md", "note"), ("note-v2.md", "note"), ("Note_final (1).md", "note"), ("note v1.2.docx", "note"), ("note_rev 3.pdf", "note"), ("Store note NEW.txt", "store note"),
    ("srv2.txt", "srv2"), ("news.txt", "news"), ("v2.txt", "v2"), ("minutes-2026-12-01.md", "minutes 2026 12 01"), ("renewal.md", "renewal"), ("Budget (2025).md", "budget (2025)")])
def test_the_name_of_a_file_without_what_marks_a_new_version(name, stem):
    assert stem_of(name) == stem


def suggest(client, name, text, company="ceat"):
    answer = client.post(f"{BASE}/suggest", data={"node_id": "ceat"}, files={"file": (name, text.encode(), "text/plain")}, headers=ADMIN)
    assert answer.status_code == 200, answer.text
    return answer.json()["earlier"].get(company)


def add(client, name, text, status=201, **fields):
    data = {"node_id": "ceat", "datapoint": "E-03", "kind": "note", "synthetic": "true", **fields}
    answer = client.post(BASE, data=data, files={"file": (name, text.encode(), "text/plain")}, headers=ADMIN)
    assert answer.status_code == status, answer.text
    return answer.json()


def found(question):
    config = load_node_config("ceat", DATA)
    hits = search_node(config, CallerContext("u", "ceat", frozenset({"group_user"}), "problem_solving"), question, "problem_solving")["results"]
    return [h["text"] for h in hits if "Forklift" in h["text"]]


def test_a_renamed_new_version_is_recognised_and_replaces_the_old_one_when_the_person_says_so(mesh):  # noqa: F811
    client = TestClient(app)
    first = add(client, "battery-note.md", TEXT.format(80), graph_name="Forklift batteries")
    earlier = suggest(client, "battery-note-v2.md", TEXT.format(90))
    assert earlier["id"] == first["document"]["id"] and earlier["match"] == "sure" and earlier["graph"]["name"] == "Forklift batteries" and earlier["item"] == "E-03"
    second = add(client, "battery-note-v2.md", TEXT.format(90), datapoint="E-01", replaces=earlier["id"])  # its place comes from the earlier version
    assert second["ingestion"]["outcome"] == "NEW_REVISION" and second["document"]["supersedes"] == first["document"]["id"]
    assert second["node_id"] == "ceat" and second["document"]["datapoint"] == "ceat:E-03" and second["context_graph"] == first["context_graph"]
    assert [("80 percent" in t, "90 percent" in t) for t in found("At what charge level is a forklift battery swapped?")] == [(False, True)]
    assert any("80 percent" in t for t in found("What did the old version say about the forklift battery charge level?"))
    third = suggest(client, "battery-note-v3.md", TEXT.format(95))
    assert third["id"] == second["document"]["id"]  # the current one, not the one that was replaced


def test_a_document_of_another_company_is_no_earlier_version(mesh):  # noqa: F811
    client = TestClient(app)
    first = add(client, "leave-policy.md", "Leave policy\n\nCEAT staff plan their annual leave with the shift lead in January.")
    text = "Leave policy\n\nZensar staff plan their annual leave with the project lead in March."
    assert suggest(client, "leave-policy.md", text)["id"] == first["document"]["id"]  # shown while CEAT is the company of the form
    assert suggest(client, "leave-policy.md", text, "zensar") is None
    refused = add(client, "leave-policy.md", text, 422, node_id="zensar", datapoint="C-05", replaces=first["document"]["id"])
    assert refused["detail"] == "The earlier version belongs to CEAT. A file of Zensar does not take its place."


def test_a_file_of_the_same_name_replaces_the_old_one_unless_both_are_kept(mesh):  # noqa: F811
    client = TestClient(app)
    first = add(client, "battery-note.md", TEXT.format(80), graph_name="Forklift batteries")
    same = {"graph_id": first["context_graph"]["id"], "title": first["document"]["title"]}
    both = add(client, "battery-note.md", TEXT.format(85), keep_both="true", **same)
    assert "supersedes" not in both["document"] and both["ingestion"]["outcome"] == "INDEXED"
    assert add(client, "battery-note.md", TEXT.format(85), keep_both="true", **same)["ingestion"]["outcome"] == "UNCHANGED"  # the file itself is not added twice
    second = add(client, "battery-note.md", TEXT.format(90), **same)  # an application that says nothing: as before
    assert second["document"]["supersedes"] == first["document"]["id"]


def test_a_version_that_was_replaced_in_the_meantime_is_not_replaced_unseen(mesh):  # noqa: F811
    client = TestClient(app)
    first = add(client, "battery-note.md", TEXT.format(80), graph_name="Forklift batteries")["document"]["id"]
    second = add(client, "battery-note-v2.md", TEXT.format(90), replaces=first)
    refused = add(client, "battery-note-v3.md", TEXT.format(95), 422, replaces=first)  # a form that was open since before the second
    assert "in the meantime" in refused["detail"]
    again = add(client, "battery-note-v2.md", TEXT.format(90), replaces=first, title=second["document"]["title"])  # the same form sent twice
    assert again["ingestion"]["outcome"] == "UNCHANGED" and again["document"]["id"] == second["document"]["id"]


def test_the_same_file_again_is_said_to_be_there_and_nothing_is_added(mesh):  # noqa: F811
    client = TestClient(app)
    first = add(client, "battery-note.md", TEXT.format(80), graph_name="Forklift batteries")
    assert suggest(client, "copy of it.md", TEXT.format(80))["match"] == "same"
    again = add(client, "battery-note.md", TEXT.format(80), graph_id=first["context_graph"]["id"])
    assert again["ingestion"]["outcome"] == "UNCHANGED" and again["document"]["id"] == first["document"]["id"]


def test_a_note_of_another_week_with_the_same_title_stays_a_document_of_its_own(mesh):  # noqa: F811
    client = TestClient(app)
    weekly = "Shift handover note\n\nWeek {}. Two forklifts stood still and the charger log was not filled. The shift lead will check it."
    first = add(client, "handover-week-49.md", weekly.format(49), graph_name="Handover notes")
    assert suggest(client, "handover-week-50.md", weekly.format(50))["match"] == "maybe"  # shown, and not chosen for the person
    second = add(client, "handover-week-50.md", weekly.format(50), graph_id=first["context_graph"]["id"])
    assert "supersedes" not in second["document"]


def test_an_earlier_version_that_is_gone_is_said_so(mesh):  # noqa: F811
    client = TestClient(app)
    answer = client.post(BASE, data={"node_id": "ceat", "datapoint": "E-03", "replaces": "ceat:E-03-U777"},
                         files={"file": ("a.md", TEXT.format(80).encode(), "text/plain")}, headers=ADMIN)
    assert answer.status_code == 422 and "not there any more" in answer.json()["detail"]


def test_the_form_asks_about_the_document_of_the_graph_the_file_fits(mesh):  # noqa: F811
    client = TestClient(app)
    here = add(client, "overview.md", TEXT.format(80), graph_name="Forklift batteries")
    add(client, "overview.md", "Travel desk. A trip request is approved by the manager before any ticket is booked.", graph_name="Travel desk")
    from services.upload_versions import earlier_versions
    found = earlier_versions("overview.md", "Another title", "0", "0", here["context_graph"]["id"])
    assert [v["graph"]["name"] for v in found[:2]] == ["Forklift batteries", "Travel desk"]


def batch(client, *files, **fields):
    answer = client.post(f"{BASE}/batch", data={"node_id": "ceat", "datapoint": "E-03", "paths": [p for p, _ in files], **fields},
                         files=[("files", (p.rsplit("/", 1)[-1], t.encode(), "text/plain")) for p, t in files], headers=ADMIN)
    assert answer.status_code == 200, answer.text
    return answer.json()


def test_two_folders_with_a_file_of_the_same_name_stay_two_documents(mesh):  # noqa: F811
    client = TestClient(app)
    pay = "Payroll application overview. Salaries are calculated on the 25th of each month by the payroll team for every plant."
    trip = "Travel application overview. A trip request is approved by the manager before any ticket is booked by the travel desk."
    one = batch(client, ("payroll_app/overview.txt", pay), update_existing="true")["saved"][0]
    two = batch(client, ("travel_app/overview.txt", trip), update_existing="true")["saved"][0]
    assert "supersedes" not in two["document"] and one["document"]["id"] != two["document"]["id"]
    assert batch(client, ("travel_app/overview.txt", trip), update_existing="true")["skipped"]  # the folder sent again is still recognised
    newer = batch(client, ("travel_app/overview.txt", trip + " The desk answers within one day."), update_existing="true")["saved"][0]
    assert newer["document"]["supersedes"] == two["document"]["id"]


def test_a_folder_upload_says_which_file_takes_the_place_of_an_earlier_version(mesh):  # noqa: F811
    client = TestClient(app)
    first = batch(client, ("forklifts/battery-note.md", TEXT.format(80)))["saved"][0]
    files = ("forklifts/battery-note-v2.md", TEXT.format(90)), ("forklifts/chargers.md", "Chargers stand in the covered bay. Each one is tested every quarter by the plant electrician.")
    planned = {e["path"]: e.get("replaces") for e in batch(client, *files, check="true")["entries"]}
    assert planned["battery-note-v2.md"]["id"] == first["document"]["id"] and planned["chargers.md"] is None
    saved = {r["path"]: r["document"].get("supersedes") for r in batch(client, *files)["saved"]}
    assert saved == {"battery-note-v2.md": first["document"]["id"], "chargers.md": None}


def test_a_folder_that_holds_the_old_and_the_new_file_keeps_both(mesh):  # noqa: F811
    client = TestClient(app)
    first = batch(client, ("forklifts/battery.md", TEXT.format(80)))["saved"][0]["document"]["id"]
    files = ("forklifts/battery.md", TEXT.format(80) + " Checked in December."), ("forklifts/battery-v2.md", TEXT.format(95))
    saved = {r["path"]: r["document"].get("supersedes") for r in batch(client, *files)["saved"]}
    assert saved == {"battery.md": first, "battery-v2.md": None}  # the file of that name is its new version, and the text of 95 percent stays current
    assert any("95 percent" in t for t in found("At what charge level is a forklift battery swapped?"))


def test_of_two_new_versions_in_a_folder_none_is_chosen_for_the_person(mesh):  # noqa: F811
    client = TestClient(app)
    batch(client, ("forklifts/battery.md", TEXT.format(80)))
    files = ("forklifts/battery-v2.md", TEXT.format(90)), ("forklifts/battery-v3.md", TEXT.format(95))
    planned = batch(client, *files, check="true")
    assert not any(e.get("replaces") for e in planned["entries"])
    assert planned["notes"] == ["2 files look like a new version of battery.md, so none of them replaces it: battery-v2.md, battery-v3.md."]
    assert not any(r["document"].get("supersedes") for r in batch(client, *files)["saved"])


def test_a_folder_upload_keeps_both_when_the_person_says_so(mesh):  # noqa: F811
    client = TestClient(app)
    batch(client, ("forklifts/battery.md", TEXT.format(80)))
    kept = batch(client, ("forklifts/battery.md", TEXT.format(90)), keep_both="true")["saved"][0]
    assert "supersedes" not in kept["document"] and kept["context_graph"]["name"] == "Forklifts"


def test_a_folder_sent_again_is_recognised_under_a_new_version_of_its_name_and_from_before(mesh):  # noqa: F811
    client = TestClient(app)
    text = "Travel desk. Book ten days ahead of the trip at the travel desk of your own plant."
    first = batch(client, ("travel_v1/overview.txt", text), update_existing="true")["saved"][0]["document"]["id"]
    newer = batch(client, ("travel_v2/overview.txt", text + " Use the form."), update_existing="true")["saved"][0]
    assert newer["document"]["supersedes"] == first
    record = DATA / "ceat" / "contributions" / f"{newer['document']['id'].split(':')[1]}.json"  # as it was written before the name of the folder belonged to the id
    kept = json.loads(record.read_text())
    kept["source_id"] = kept["ingestion"]["source_id"] = "batch:ceat:E-03:overview.txt"
    record.write_text(json.dumps(kept))
    assert batch(client, ("travel_v2/overview.txt", text + " Use the form."), update_existing="true")["skipped"]
    other = batch(client, ("payroll/overview.txt", "Payroll desk. Salaries are calculated on the 25th of each month for every plant."), update_existing="true")["saved"][0]
    assert "supersedes" not in other["document"]  # another folder is another document


@pytest.mark.parametrize("changed", [("charging", "loading"), ("charging",)])
def test_files_of_one_heading_replace_their_old_versions_when_the_folder_comes_again(mesh, changed):  # noqa: F811
    client = TestClient(app)
    text = {"charging": "Plant safety standard\n\nForklift batteries are charged to {} percent before use in the charging bay.",
            "loading": "Plant safety standard\n\nTrucks are chocked before a forklift drives onto the dock, and {} cones are set."}
    old = {r["path"]: r["document"] for r in batch(client, *((f"rules/{n}.md", t.format(80)) for n, t in text.items()))["saved"]}
    again = batch(client, *((f"rules/{n}.md", t.format(90 if n in changed else 80)) for n, t in text.items()))["saved"]
    assert {r["path"]: (r["document"]["supersedes"], r["document"]["title"]) for r in again} == {
        f"{n}.md": (old[f"{n}.md"]["id"], old[f"{n}.md"]["title"]) for n in changed}


def test_of_two_documents_with_one_file_name_none_is_replaced_unseen(mesh):  # noqa: F811
    client = TestClient(app)
    files = ("sites/plants/pune/overview.md", "Site overview\n\nPune plant. Forklift batteries are swapped twice."), ("sites/plants/nagpur/overview.md", "Site overview\n\nNagpur plant. Forklift batteries are swapped once.")
    assert len(batch(client, *files)["saved"]) == 2
    planned = batch(client, ("sites/plants/pune/overview.md", "Site overview\n\nPune plant. Forklift batteries are swapped three times."), check="true")
    assert not planned["entries"][0].get("replaces") and "replaces none of them" in planned["notes"][0]


def test_a_year_in_the_name_makes_another_document(mesh):  # noqa: F811
    client = TestClient(app)
    batch(client, ("money/Budget (2024).md", "Plant budget\n\nThe plant spends 40 lakh on forklifts in this year."))
    assert "supersedes" not in batch(client, ("money/Budget (2025).md", "Plant budget\n\nThe plant spends 50 lakh on forklifts in this year."))["saved"][0]["document"]
