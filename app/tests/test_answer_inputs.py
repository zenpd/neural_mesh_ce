"""What a question sends to a model, when it is not sent at all, and what the person and the logs learn about it."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from services import mesh_query
from services.context import policy as model_policy
from services.context.answer import why_no_answer
from services.context.cache import ANSWER_CACHE, RERANK_CACHE
from services.context.check import plain_reason
from tests.mesh_harness import FakeBackend, build_mesh
from tests.test_mesh_v2 import APP, local_policy, user_token  # noqa: F401 - local_policy is a fixture

TITLE = "Latex spoilage settlement with a supplier"
QUESTION = "How is latex spoilage in storage prevented?"


def ask(orchestrator, question=QUESTION, company="ceat"):
    import asyncio
    graph = mesh_query.graph_for(orchestrator)
    return asyncio.run(mesh_query.run_query(graph, question=question, purpose="problem_solving", nodes=None, mode=None, as_of=None,
                                            user_assertion=user_token(company), company=company, roles=["group_user"]))


def with_a_document_held_back(transport, monkeypatch, real: bool):
    """Every node also reports one document whose title alone may be shown."""
    from services import uploads
    monkeypatch.setattr(uploads, "is_real", lambda doc: real and doc == "ceat:E-01-U901")
    search = transport.search

    async def more(url, token, **kwargs):
        answer = await search(url, token, **kwargs)
        if answer["node_id"] == "ceat":
            answer["withheld"].append({"evidence_id": "ceat:E-01-U901", "document": "ceat:E-01-U901", "doc_id": "ceat:E-01-U901", "node": "ceat", "title": TITLE,
                                       "datapoint": "ceat:E-01", "citation": "CEAT", "version": "2026-12", "mode": "MD", "sensitivity": "Restricted",
                                       "decision": "BLOCKED_BY_POLICY", "rule_id": "R-NL-01", "reason": "Datapoint is metadata-only", "rank": 99})
        return answer
    transport.search = more


@pytest.mark.parametrize("real, told", [(True, False), (False, True)])
def test_the_title_of_a_real_document_that_is_held_back_goes_to_no_model(local_policy, monkeypatch, real, told):  # noqa: F811
    backend = FakeBackend()
    orchestrator, transport, _ = build_mesh(backend=backend)
    with_a_document_held_back(transport, monkeypatch, real)
    answer = ask(orchestrator)
    assert answer["answer_status"] == "answered"
    assert any(w["title"] == TITLE for w in answer["withheld"])  # the page lists it either way
    assert any(TITLE in user for _, user in backend.calls) is told


def test_a_conflict_with_a_document_that_is_not_there_does_not_cost_the_answer(local_policy):  # noqa: F811
    """CEAT and Zensar disagree about cutting over systems. With CEAT away, nobody can show both sides: the answer is
    written from what is there, with one call and no second try."""
    backend = FakeBackend()
    orchestrator, _, _ = build_mesh(down={"ceat"}, backend=backend)
    answer = ask(orchestrator, "What did we learn about cutting over systems in the first 100 days after an overseas acquisition?", "zensar")
    assert any(link["type"] == "CONFLICTS_WITH" for link in answer["relationships"])  # still shown on the page
    prompts = [user for step, user in backend.calls if step.startswith("answer")]
    assert answer["answer_status"] == "answered" and len(prompts) == 1 and "CONFLICTS_WITH ceat:" not in prompts[0].replace("zensar:C-05-01 ", "")


def test_a_question_has_one_number_in_the_answer_in_the_central_log_and_at_every_node(local_policy, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("NEURALMESH_CENTRAL_AUDIT", str(tmp_path / "central.jsonl"))
    orchestrator, transport, _ = build_mesh(backend=FakeBackend())
    number = ask(orchestrator)["trace_id"]
    central = [json.loads(line) for line in (tmp_path / "central.jsonl").read_text().splitlines()]
    assert {e["trace_id"] for e in central if e.get("step") in ("rerank", "answer")} == {number}
    asked = {node for node, tool, _ in transport.calls if tool == "search"}
    for node in asked:
        entries = [json.loads(line) for line in transport.stores[node].audit_path.read_text().splitlines()]
        assert entries and {e["trace_id"] for e in entries} == {number}


def test_a_question_that_no_topic_matches_is_routed_by_the_model_once(local_policy):  # noqa: F811
    """The step was silent for weeks: the text about the companies had grown over its limit, and it was skipped each time."""
    backend = FakeBackend()  # it answers "zensar"
    orchestrator, _, _ = build_mesh(backend=backend)
    for _ in range(2):
        ANSWER_CACHE.clear()
        RERANK_CACHE.clear()
        routing = ask(orchestrator, "Where can I park my bicycle?")["routing"]
        assert routing["method"] == "classifier" and routing["subsidiaries"] == ["ceat", "zensar"]  # the asker's own company is always asked
    assert [step for step, _ in backend.calls].count("classify") == 1


@pytest.mark.parametrize("policy_file", sorted(p.name for p in (APP / "config").glob("model_policy*.json")))
def test_the_text_about_the_companies_fits_the_limit_of_the_routing_step(policy_file):
    from services.context import prompts
    orchestrator, _, _ = build_mesh()
    limit = json.loads((APP / "config" / policy_file).read_text())["steps"]["classify"]["max_input_tokens"]
    fixed = prompts.load("classify").text + "\n".join(f"- {n}: {p}" for n, p in orchestrator.mesh_profiles().items())
    assert model_policy.estimate_tokens(fixed) + 500 < limit  # 500: the longest question


def test_a_real_document_is_answered_in_words_a_person_understands(monkeypatch):
    monkeypatch.setenv("NEURALMESH_MODEL_POLICY", str(APP / "config" / "model_policy.json"))
    model_policy._load.cache_clear()
    from services import uploads
    monkeypatch.setattr(uploads, "is_real", lambda doc: bool(doc))
    ANSWER_CACHE.clear()
    backend = FakeBackend()
    orchestrator, _, _ = build_mesh(backend=backend)
    answer = ask(orchestrator)
    model_policy._load.cache_clear()
    assert answer["answer"] is None and not backend.calls
    assert answer["answer_reason"] == ("No answer was written, because some of these documents are real company data, and the AI model in use may not "
                                       "read real data. The documents are listed below.")


@pytest.mark.parametrize("call, word", [({"decision": "blocked_by_policy", "reason": model_policy.CONFIDENTIAL}, "confidential"), ({"decision": "skipped_by_budget"}, "too long"),
                                        ({"decision": "failed", "reason": "ConnectError: [Errno 61]"}, "did not answer"), ({}, "did not answer")])
def test_a_technical_reason_never_reaches_the_person(call, word):
    said = why_no_answer(call)
    assert word in said and not any(x in said for x in ("_", "Error", "tier", "bundle", "synthetic", ":"))


def test_a_rejected_answer_names_documents_by_their_titles():
    failure = [{"rule": 4, "detail": "conflict between ceat:L-01-01 and zensar:C-05-01 not shown on both sides"}]
    said = plain_reason(failure, {"ceat:L-01-01": "Camso integration playbook", "zensar:C-05-01": "100-day integration checklist"})
    assert 'between "Camso integration playbook" and "100-day integration checklist"' in said and "ceat:" not in said


def test_the_rules_file_of_the_models_uses_the_small_model_and_the_large_one_for_a_second_try_only():
    policy = json.loads(Path(os.environ.get("NEURALMESH_TEST_POLICY", APP / "config" / "model_policy.json")).read_text())
    assert {step for step, conf in policy["steps"].items() if conf["model"] != "azure-small"} == {"answer_again"}


def test_the_choice_of_a_graph_and_its_answer_carry_the_number_of_the_question(monkeypatch):
    from observability import tracing
    from services import context_graph_ingest, graph_describe
    from services.context import llm
    seen = []
    monkeypatch.setattr(llm, "make_caller", lambda *a, trace_id, **k: seen.append(trace_id) or (lambda *b, **c: None))
    record = {"sensitivity": "Internal", "synthetic": True}
    monkeypatch.setattr(context_graph_ingest, "retrieve", lambda r, q: {"nodes": [{"ref": "N1"}], "edges": [], "matched": []})
    monkeypatch.setattr(context_graph_ingest, "passages", lambda r, q: [])
    monkeypatch.setattr(context_graph_ingest, "prompt", lambda *a: ("s", "u"))
    with tracing.numbered("q-77"):
        graph_describe.model_caller(object(), "development")
        context_graph_ingest.ask(record, "Who owns it?", app_env="development", backend=object())
    assert seen == ["q-77", "q-77"]
