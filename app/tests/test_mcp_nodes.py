import asyncio
import dataclasses
import json
import os
import shutil
import sqlite3
import time
from datetime import date
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
import jwt
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from starlette.testclient import TestClient

import pytest

from mcp_nodes.auth import CallerContext, JwtTokenVerifier, caller_context_from_token
from mcp_nodes.access_store import AccessStore, verify_audit
from mcp_nodes.policy import evaluate_access
from mcp_nodes.server import (
    NODE_IDS,
    capabilities_payload,
    create_server,
    health_payload,
    load_node_config,
    find_experts_node,
    request_access_node,
    search_node,
    summarize_node,
    request_intro_node,
)
from shared.registry import node as registered_node
from tests.test_uploads import mesh  # noqa: F401 - mesh is the fixture


class RejectingTokenVerifier:
    async def verify_token(self, token):
        return None


def make_test_server(config, access_store):
    return create_server(
        config,
        access_store=access_store,
        token_verifier=RejectingTokenVerifier(),
        auth_settings=AuthSettings(
            issuer_url="https://issuer.example.test",
            resource_server_url=f"http://127.0.0.1:{config.port}",
            validate_token_resource=False,
            required_scopes=["neuralmesh.query"],
        ),
    )


@pytest.fixture
def signed_token():
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = private_key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")
    claims = {
        "iss": "https://issuer.example.test",
        "aud": "http://127.0.0.1:8101",
        "sub": "user-123",
        "company": "CEAT",
        "roles": ["group_user"],
        "scope": "neuralmesh.query",
        "exp": int(time.time()) + 120,
    }
    token = jwt.encode(claims, private_key, algorithm="RS256")
    return token, claims, private_key, public_key


@pytest.mark.parametrize("node_id", NODE_IDS)
def test_each_subsidiary_has_a_distinct_node_config(node_id):
    config = load_node_config(node_id)

    assert config.node_id == node_id
    assert config.port == registered_node(node_id).port
    assert config.datapoints


@pytest.mark.parametrize("node_id", NODE_IDS)
def test_each_node_registers_the_common_mcp_tools(node_id, tmp_path):
    config = load_node_config(node_id)
    store = AccessStore(tmp_path / "grants.db", tmp_path / "audit.jsonl", config)
    server = make_test_server(config, store)

    tools = asyncio.run(server.list_tools())

    assert {tool.name for tool in tools} == {
        "health", "describe_capabilities", "search", "summarize", "find_experts", "request_access", "export_graph", "lookup", "aggregate",
        "find_courses",
    }


def test_health_and_capabilities_are_scoped_to_the_configured_node():
    config = load_node_config("harrisons")
    caller = CallerContext("user-123", "Harrisons", frozenset({"group_user"}), "problem_solving")

    assert health_payload(config)["node_id"] == "harrisons"
    assert health_payload(config)["status"] == "healthy"
    response = capabilities_payload(config, caller)
    assert response["decision"] == "ALLOWED"
    f01 = next(item for item in response["datapoints"] if item["datapoint_id"] == "F-01")
    assert f01["exposure_ceiling"] == "SUM"
    assert f01["title"] == "Estate SOPs (collection, preservation, transport)"




def test_unknown_node_id_is_rejected():
    with pytest.raises(ValueError, match="Unknown subsidiary node"):
        load_node_config("../../secrets")


def test_mcp_http_endpoint_requires_bearer_authentication(tmp_path):
    config = load_node_config("ceat")
    store = AccessStore(tmp_path / "grants.db", tmp_path / "audit.jsonl", config)
    client = TestClient(make_test_server(config, store).streamable_http_app())

    response = client.post("/mcp", json={})

    assert response.status_code == 401


def test_jwt_verifier_accepts_valid_rs256_claims(signed_token):
    token, _, _, public_key = signed_token
    verifier = JwtTokenVerifier(public_key, "https://issuer.example.test", "http://127.0.0.1:8101")

    access_token = asyncio.run(verifier.verify_token(token))

    assert access_token is not None
    assert access_token.subject == "user-123"
    assert access_token.claims["company"] == "CEAT"
    assert access_token.scopes == ["neuralmesh.query"]


def test_jwt_verifier_rejects_wrong_audience_and_expired_tokens(signed_token):
    token, claims, private_key, public_key = signed_token
    verifier = JwtTokenVerifier(public_key, "https://issuer.example.test", "http://127.0.0.1:8101")
    wrong_audience = jwt.encode({**claims, "aud": "http://127.0.0.1:8102"}, private_key, algorithm="RS256")
    expired = jwt.encode({**claims, "exp": int(time.time()) - 1}, private_key, algorithm="RS256")

    assert asyncio.run(verifier.verify_token(wrong_audience)) is None
    assert asyncio.run(verifier.verify_token(expired)) is None
    assert asyncio.run(verifier.verify_token(token + "invalid")) is None


def test_caller_context_comes_from_verified_claims():
    token = AccessToken(
        token="opaque",
        client_id="client-1",
        scopes=["neuralmesh.query"],
        subject="user-123",
        claims={"company": "CEAT", "roles": ["group_user"]},
    )

    caller = caller_context_from_token(token, "problem_solving")

    assert caller == CallerContext("user-123", "CEAT", frozenset({"group_user"}), "problem_solving")


def test_policy_blocks_disallowed_role_and_purpose():
    config = load_node_config("ceat")
    wrong_role = CallerContext("user-1", "CEAT", frozenset({"guest"}), "problem_solving")
    wrong_purpose = CallerContext("user-1", "CEAT", frozenset({"group_user"}), "marketing")

    assert evaluate_access(config, wrong_role, "E-03", "SUM").rule_id == "R-ROLE-01"
    assert evaluate_access(config, wrong_purpose, "E-03", "SUM").rule_id == "R-PURPOSE-01"


def test_company_rag_is_owner_only_and_other_new_item_levels_follow_their_ceiling():
    config = load_node_config("ceat")
    owner = CallerContext("user-1", "CEAT", frozenset({"group_user"}), "problem_solving")
    external = CallerContext("user-2", "KEC", frozenset({"group_user"}), "problem_solving")
    items = {
        "X-01": {"title": "Company RAG", "sensitivity": "Restricted", "ceiling": "RAG", "never_leave": True},
        "X-02": {"title": "Summary", "sensitivity": "Confidential", "ceiling": "SUM", "never_leave": False},
        "X-03": {"title": "Full RAG", "sensitivity": "Internal", "ceiling": "RAG", "never_leave": False},
        "X-04": {"title": "Title only", "sensitivity": "Restricted", "ceiling": "MD", "never_leave": True},
    }
    config = dataclasses.replace(config, datapoints={**config.datapoints, **items})

    assert evaluate_access(config, owner, "X-01", "RAG").code == "ALLOWED"
    assert evaluate_access(config, owner, "X-01", "SUM").code == "ALLOWED_SUMMARY_ONLY"
    assert evaluate_access(config, external, "X-01", "RAG").code == "BLOCKED_BY_POLICY"
    assert evaluate_access(config, external, "X-01", "MD").code == "BLOCKED_BY_POLICY"
    assert evaluate_access(config, external, "X-02", "SUM").code == "ALLOWED_SUMMARY_ONLY"
    assert evaluate_access(config, external, "X-03", "RAG").code == "ALLOWED"
    assert evaluate_access(config, external, "X-04", "RAG").code == "BLOCKED_BY_POLICY"


def test_added_item_purposes_are_loaded_into_node_policy(tmp_path):
    from mcp_nodes.server_config import load_node_config as load_config

    node_dir = tmp_path / "ceat"
    (node_dir / "added_items").mkdir(parents=True)
    (node_dir / "node.yaml").write_text(
        "node_id: ceat\ndisplay: CEAT\nport: 8101\nlevel: L2\n", encoding="utf-8",
    )
    (node_dir / "policy.yaml").write_text(
        "node: ceat\ndefaults:\n  roles_allowed: [group_user]\n  purposes_allowed: [problem_solving]\n"
        "datapoints:\n  X-00:\n    title: Existing\n    sensitivity: Internal\n    ceiling: RAG\n",
        encoding="utf-8",
    )
    (node_dir / "experts.yaml").write_text("[]\n", encoding="utf-8")
    (node_dir / "added_items" / "X-99.json").write_text(json.dumps({
        "code": "X-99", "title": "Added", "sensitivity": "Restricted", "ceiling": "RAG",
        "never_leave": True, "purposes_allowed": ["problem_solving", "compliance"],
    }), encoding="utf-8")

    config = load_config("ceat", tmp_path)

    assert config.datapoints["X-99"]["purposes_allowed"] == ["problem_solving", "compliance"]


def test_load_node_knowledge_does_not_rewrite_a_synced_index(tmp_path):
    from knowledge.packgen import sync_index_scope
    from mcp_nodes.knowledge_view import load_node_knowledge

    source = Path(os.environ["NEURALMESH_DATA_PACK"]) / "ceat"
    node_dir = tmp_path / "ceat"
    shutil.copytree(source, node_dir, ignore=shutil.ignore_patterns("build", "chroma"))

    knowledge = load_node_knowledge(node_dir)
    index_path = node_dir / "index.db"
    assert not sync_index_scope(
        index_path,
        knowledge.documents,
        knowledge.datapoint_domain,
        knowledge.superseded_by,
    )
    before_bytes = index_path.read_bytes()
    before_mtime = index_path.stat().st_mtime_ns

    load_node_knowledge(node_dir)
    load_node_knowledge(node_dir)

    assert index_path.read_bytes() == before_bytes
    assert index_path.stat().st_mtime_ns == before_mtime


def test_live_node_stamp_changes_when_its_index_changes(tmp_path):
    from mcp_nodes.access_store import AccessStore
    from mcp_nodes.server import LiveNode, load_node_config, node_stamp

    source = Path(os.environ["NEURALMESH_DATA_PACK"]) / "kec"
    root = tmp_path / "data_pack"
    shutil.copytree(source, root / "kec", ignore=shutil.ignore_patterns("build", "chroma"))
    config = load_node_config("kec", root)
    live = LiveNode(config, AccessStore(tmp_path / "grants.db", tmp_path / "audit.jsonl", config),
                    reload=True, data_root=root)
    before, first = node_stamp("kec", root), live.config

    connection = sqlite3.connect(root / "kec" / "index.db")
    try:
        connection.execute("CREATE TABLE reload_stamp_probe (value TEXT)")
        connection.commit()
    finally:
        connection.close()

    assert node_stamp("kec", root) != before
    assert live.config is not first  # the node read its files again


def test_policy_enforces_never_leave_and_exposure_ceiling():
    config = load_node_config("ceat")
    caller = CallerContext("user-1", "CEAT", frozenset({"group_user"}), "problem_solving")

    blocked_formula = evaluate_access(config, caller, "E-01", "RAG")
    blocked_upgrade = evaluate_access(config, caller, "E-03", "RAG")
    allowed_summary = evaluate_access(config, caller, "E-03", "SUM")

    assert (blocked_formula.code, blocked_formula.rule_id) == ("BLOCKED_BY_POLICY", "R-NL-01")
    assert (blocked_upgrade.code, blocked_upgrade.rule_id) == ("BLOCKED_BY_POLICY", "R-EXPOSURE-01")
    assert allowed_summary.code == "ALLOWED_SUMMARY_ONLY"


def test_policy_requires_bounded_approval_for_declared_upgrade():
    config = load_node_config("ceat")
    caller = CallerContext("user-1", "CEAT", frozenset({"group_user"}), "problem_solving")

    pending = evaluate_access(config, caller, "E-02", "RAG")
    approved = evaluate_access(config, caller, "E-02", "RAG", grant_mode="RAG")
    never_leave = evaluate_access(config, caller, "E-01", "RAG", grant_mode="RAG")

    assert pending.code == "NEEDS_APPROVAL"
    assert approved.code == "ALLOWED"
    assert never_leave.code == "BLOCKED_BY_POLICY"


def test_policy_blocks_upsi_during_configured_blackout():
    config = load_node_config("ceat")
    caller = CallerContext("user-1", "CEAT", frozenset({"group_user"}), "problem_solving")

    decision = evaluate_access(config, caller, "F-06", "SUM", as_of=date(2026, 10, 30))

    assert (decision.code, decision.rule_id) == ("BLOCKED_BY_POLICY", "UPSI")


def test_capability_listing_returns_no_datapoints_to_unauthorized_role():
    config = load_node_config("ceat")
    caller = CallerContext("user-1", "CEAT", frozenset({"guest"}), "problem_solving")

    response = capabilities_payload(config, caller)

    assert response["decision"] == "BLOCKED_BY_POLICY"
    assert response["rule_id"] == "R-ROLE-01"
    assert response["datapoints"] == []


def test_search_returns_cited_summary_and_withholds_formula_metadata():
    config = load_node_config("ceat")
    caller = CallerContext("user-1", "CEAT", frozenset({"group_user"}), "problem_solving")

    response = search_node(
        config,
        caller,
        "natural rubber storage handling contamination lot acceptance",
        "problem_solving",
    )

    assert response["status"] == "ok"
    assert any(item["datapoint_id"] == "E-03" and item["citation"] for item in response["results"])
    assert all("text" in item for item in response["results"])
    assert "CANARY-CEAT-FORMULA-7731" not in repr(response)

    formula = search_node(config, caller, "compound formulation", "problem_solving")
    assert any(item["datapoint_id"] == "E-01" and item["mode"] == "MD" for item in formula["withheld"])


def test_company_rag_owner_search_releases_summary_and_marks_it_never_leave():
    config = load_node_config("ceat")
    item = config.datapoints["E-03"]
    config = dataclasses.replace(config, datapoints={
        **config.datapoints,
        "E-03": {**item, "ceiling": "RAG", "never_leave": True, "sensitivity": "Restricted"},
    })
    caller = CallerContext("user-1", "CEAT", frozenset({"group_user"}), "problem_solving")

    response = search_node(
        config, caller, "natural rubber supplier quality", "problem_solving", mode="SUM",
    )

    assert any(result["datapoint_id"] == "E-03" and result["never_leave"] is True
               for result in response["results"])


def test_search_withholds_blackout_and_approval_gated_metadata():
    caller = CallerContext("user-1", "Group", frozenset({"group_user"}), "problem_solving")
    ceat = load_node_config("ceat")
    kec = load_node_config("kec")

    finance = search_node(
        ceat,
        caller,
        "pre-results capex benchmarks",
        "problem_solving",
        as_of=date(2026, 10, 30),
    )
    annex = search_node(kec, caller, "claims labour annex", "problem_solving")

    assert any(item["datapoint_id"] == "F-06" and item["rule_id"] == "UPSI" for item in finance["withheld"])
    assert any(item["datapoint_id"] == "L-02a" and item["decision"] == "NEEDS_APPROVAL" for item in annex["withheld"])
    assert "CANARY-KEC-CLAIMS-4410" not in repr(annex)


def test_search_flags_injection_and_handles_fts_operators_safely():
    config = load_node_config("zensar")
    caller = CallerContext("user-1", "Zensar", frozenset({"group_user"}), "problem_solving")

    injected = search_node(config, caller, 'onboarding tips " OR * :', "problem_solving")
    empty = search_node(config, caller, '" * :', "problem_solving")

    assert any(item["doc_id"].endswith("C-05-99#0") and item["suspicious"] for item in injected["results"])
    assert empty["status"] == "empty_query"


def test_search_accepts_full_date_exact_version_queries():
    from mcp_nodes.search import _revision_intent

    assert _revision_intent("show version 2026-03-14") == ("all", "2026-03-14")
    assert _revision_intent("show version 2026-03") == ("all", "2026-03")


def test_search_caps_result_count():
    config = load_node_config("harrisons")
    caller = CallerContext("user-1", "Harrisons", frozenset({"group_user"}), "problem_solving")

    response = search_node(config, caller, "latex " * 10000, "problem_solving")

    assert len(response["results"]) <= 30


@pytest.mark.parametrize("question,state", [
    ("What has to be checked before a compound change?", "current"),
    ("Which approvals do we need before the next revision of the SOP?", "current"),
    ("What did the storage rule say before the last update?", "superseded"),
    ("show the old version of the storage rule", "superseded"),
    ("Compare the old version with the current policy", "all"),
])
def test_only_a_question_about_an_older_version_leaves_the_current_documents_out(question, state):
    from mcp_nodes.search import _revision_intent

    assert _revision_intent(question) == (state, None)


def test_a_question_with_the_words_before_and_change_finds_the_current_documents():
    caller = CallerContext("user-1", "kec", frozenset({"group_user"}), "problem_solving")
    plain = search_node(load_node_config("kec"), caller, "Which inspections are needed for the design change of a tower?", "problem_solving")
    before = search_node(load_node_config("kec"), caller, "Which inspections are needed before the design change of a tower?", "problem_solving")
    assert "kec:E-04-01" in {r["document"] for r in plain["results"]}
    assert {r["document"] for r in plain["results"]} <= {r["document"] for r in before["results"]}


def test_a_request_for_an_older_version_that_does_not_exist_gives_the_current_documents():
    caller = CallerContext("user-1", "kec", frozenset({"group_user"}), "problem_solving")  # KEC has no superseded document
    found = search_node(load_node_config("kec"), caller, "show the previous version of the tower design standard", "problem_solving")
    assert "kec:E-04-01" in {r["document"] for r in found["results"]}
    assert found["search"]["revision_state"] == "current"


def test_search_scopes_to_curated_topics_and_current_revisions():
    config = load_node_config("ceat")
    caller = CallerContext("user-1", "CEAT", frozenset({"group_user"}), "problem_solving")

    topic_response = search_node(
        config, caller, "natural rubber supplier quality", "problem_solving",
        topics=["ceat:topic/lot-quality"],
        strict_topics=True,
    )
    current_response = search_node(config, caller, "warehouse storage", "problem_solving")
    historical_response = search_node(config, caller, "show the old version warehouse storage", "problem_solving")

    topic_docs = {item["doc_id"].split("#", 1)[0] for item in topic_response["results"]}
    current_docs = {item["doc_id"].split("#", 1)[0] for item in current_response["results"]}
    historical_docs = {item["doc_id"].split("#", 1)[0] for item in historical_response["results"]}
    assert "ceat:E-03-01" in topic_docs
    assert "ceat:E-03-02" not in topic_docs
    assert "ceat:E-03-06" not in current_docs
    assert "ceat:E-03-06" in historical_docs


def test_hybrid_rank_retrieves_added_item_with_fts_vectors_and_topic_scope(mesh):
    from services import uploads
    from knowledge import embedder
    from mcp_nodes.knowledge_view import hybrid_rank

    saved = uploads.add_upload(
        mesh,
        {"company": "Zensar"},
        "zensar",
        "C-01",
        "note",
        "Branch office safety auduit sop",
        "branch-office.md",
        b"The branch office safety auduit sop requires human review for AI code review and test generation.",
        synthetic=True,
        new_item_title="Branch office safety auduit sop",
        new_item_area="commercial",
        new_item_sharing="full_rag",
        new_item_purposes=["problem_solving"],
    )
    document_id = saved["document"]["id"]
    config = load_node_config("zensar")
    topics = config.knowledge.documents[document_id]["topics"]
    assert topics

    ranked, trace = hybrid_rank(
        config.index_path,
        config.knowledge,
        "branch office safety auduit sop",
        topic_ids=set(topics),
        strict_topics=True,
        limit=30,
    )

    assert any(key.startswith(document_id + "#") for key, _, _ in ranked)
    assert trace["keyword_hits"] > 0
    assert trace["topic_hits"] > 0
    if embedder.available():
        assert trace["vector_hits"] > 0


def test_kec_search_scopes_to_its_curated_tower_topic():
    config = load_node_config("kec")
    caller = CallerContext("user-1", "KEC", frozenset({"group_user"}), "problem_solving")

    response = search_node(
        config, caller, "P1 tower patrol member priority", "problem_solving",
        topics=["kec:topic/tower-design-and-inspection"],
        strict_topics=True,
    )

    result_docs = {item["doc_id"].split("#", 1)[0] for item in response["results"]}
    assert "kec:E-04-03" in result_docs
    assert "kec:O-02-01" not in result_docs


def test_zensar_search_scopes_to_its_ai_delivery_topic():
    config = load_node_config("zensar")
    caller = CallerContext("user-1", "Zensar", frozenset({"group_user"}), "problem_solving")

    response = search_node(
        config, caller, "human review for AI code review and test generation", "problem_solving",
        topics=["zensar:topic/ai-assisted-delivery"],
        strict_topics=True,
    )

    result_docs = {item["doc_id"].split("#", 1)[0] for item in response["results"]}
    assert "zensar:C-05-03" in result_docs
    assert "zensar:R-02-01" not in result_docs


def test_harrisons_search_scopes_to_its_latex_spoilage_topic():
    config = load_node_config("harrisons")
    caller = CallerContext("user-1", "Harrisons", frozenset({"group_user"}), "problem_solving")

    response = search_node(
        config, caller, "pre-coagulation spoilage seasonal causes", "problem_solving",
        topics=["harrisons:topic/latex-spoilage-seasonal-causes"],
        strict_topics=True,
    )

    result_docs = {item["doc_id"].split("#", 1)[0] for item in response["results"]}
    assert "harrisons:O-05-01" in result_docs
    assert "harrisons:O-05-02" not in result_docs


def test_raychem_search_scopes_to_its_termination_installation_topic():
    config = load_node_config("raychem")
    caller = CallerContext("user-1", "Raychem RPG", frozenset({"group_user"}), "problem_solving")

    response = search_node(
        config, caller, "cold-shrink termination in confined spaces no flame", "problem_solving",
        topics=["raychem:topic/cable-joint-and-termination-installation"],
        strict_topics=True,
    )

    result_docs = {item["doc_id"].split("#", 1)[0] for item in response["results"]}
    assert "raychem:E-01-02" in result_docs
    assert "raychem:E-01-03" not in result_docs
    assert "raychem:O-02-01" not in result_docs


def test_search_returns_no_metadata_when_caller_is_not_authorized():
    config = load_node_config("ceat")
    caller = CallerContext("user-1", "CEAT", frozenset({"guest"}), "problem_solving")

    response = search_node(config, caller, "compound formulation", "problem_solving")

    assert response["status"] == "BLOCKED_BY_POLICY"
    assert response["rule_id"] == "R-ROLE-01"
    assert response["results"] == []
    assert response["withheld"] == []


def test_request_access_is_persisted_and_never_leave_cannot_be_requested(tmp_path):
    config = load_node_config("kec")
    store = AccessStore(tmp_path / "grants.db", tmp_path / "audit.jsonl", config)
    caller = CallerContext("user-1", "GroupCo", frozenset({"group_user"}), "problem_solving")

    request = request_access_node(
        config,
        store,
        caller,
        "L-02a",
        "RAG",
        "problem_solving",
        "Review claims and labour details for integration planning.",
    )
    denied = request_access_node(
        config,
        store,
        caller,
        "C-01",
        "RAG",
        "problem_solving",
        "Need the bid pricing for cross-business planning.",
    )

    assert request["status"] == "pending"
    assert request["approver"] == "PMO head"
    assert denied["decision"] == "BLOCKED_BY_POLICY"
    assert [row["request_id"] for row in store.pending()] == [request["request_id"]]
    assert store.audit_path.exists()
    assert "Review claims and labour" not in store.audit_path.read_text(encoding="utf-8")


def test_approval_is_bound_to_caller_purpose_and_releases_gated_body(tmp_path):
    config = load_node_config("kec")
    store = AccessStore(tmp_path / "grants.db", tmp_path / "audit.jsonl", config)
    caller = CallerContext("user-1", "GroupCo", frozenset({"group_user"}), "problem_solving")
    request = store.request_access(
        caller,
        "L-02a",
        "RAG",
        "problem_solving",
        "Review claims and labour details for integration planning.",
    )
    reviewed = store.review(request["request_id"], "PMO head", "approve", hours=12)
    store.append_event(reviewed["audit_event"])

    assert store.active_grant(caller, "L-02a", "RAG", "problem_solving") is not None
    assert store.active_grant(CallerContext("user-2", "GroupCo", caller.roles, caller.purpose), "L-02a", "RAG", caller.purpose) is None
    assert store.active_grant(CallerContext("user-1", "OtherCo", caller.roles, caller.purpose), "L-02a", "RAG", caller.purpose) is None
    assert store.active_grant(CallerContext("user-1", "GroupCo", caller.roles, "compliance"), "L-02a", "RAG", "compliance") is None

    result = search_node(
        config,
        caller,
        "claims labour annex",
        caller.purpose,
        mode="RAG",
        access_store=store,
        trace_id="trace-approval-test",
    )

    gated = next(item for item in result["results"] if item["datapoint_id"] == "L-02a")
    audit_text = store.audit_path.read_text(encoding="utf-8")
    assert gated["decision"] == "ALLOWED"
    assert "CANARY-KEC-CLAIMS-4410" in gated["text"]
    assert "CANARY-KEC-CLAIMS-4410" not in audit_text
    assert "claims labour annex" not in audit_text
    assert "Review claims and labour details" not in audit_text
    assert verify_audit(store.audit_path)


def test_only_datapoint_owner_role_can_review_request(tmp_path):
    config = load_node_config("kec")
    store = AccessStore(tmp_path / "grants.db", tmp_path / "audit.jsonl", config)
    caller = CallerContext("user-1", "GroupCo", frozenset({"group_user"}), "problem_solving")
    request = store.request_access(
        caller,
        "L-02a",
        "RAG",
        caller.purpose,
        "Review claims and labour details for integration planning.",
    )

    with pytest.raises(ValueError, match="Only the designated owner role"):
        store.review(request["request_id"], "Group user", "approve")


def test_summarize_returns_only_approved_summaries_and_gated_teasers(tmp_path):
    config = load_node_config("kec")
    store = AccessStore(tmp_path / "grants.db", tmp_path / "audit.jsonl", config)
    caller = CallerContext("user-1", "GroupCo", frozenset({"group_user"}), "problem_solving")

    allowed = summarize_node(config, caller, "L-02-01", caller.purpose, store)
    teaser = summarize_node(config, caller, "L-02a-01", caller.purpose, store)
    blocked = summarize_node(config, caller, "C-01-01", caller.purpose, store)

    assert allowed["decision"] == "ALLOWED_SUMMARY_ONLY"
    assert allowed["citation"].startswith("KEC International")
    assert "text" not in allowed and "body" not in allowed
    assert teaser["decision"] == "NEEDS_APPROVAL"
    assert teaser["summary"] == "Full annex with claim figures and named parties. Owner approval required."
    assert blocked["decision"] == "BLOCKED_BY_POLICY"
    assert blocked["summary"] is None


def test_find_experts_hides_opted_out_people_and_reveals_name_after_intro_approval(tmp_path):
    config = load_node_config("ceat")
    store = AccessStore(tmp_path / "grants.db", tmp_path / "audit.jsonl", config)
    caller = CallerContext("user-1", "GroupCo", frozenset({"group_user"}), "problem_solving")

    before = find_experts_node(config, caller, "natural rubber lot acceptance", caller.purpose, store)
    assert before["experts"]
    assert all("name" not in expert for expert in before["experts"])
    assert all(expert["expert_id"] != "CE-5" for expert in before["experts"])

    request = request_intro_node(
        config,
        store,
        caller,
        "CE-1",
        caller.purpose,
        "Request an introduction to discuss natural rubber quality controls.",
    )
    assert request["status"] == "pending"
    assert request["approver"] == "CHRO"
    pending = find_experts_node(config, caller, "natural rubber lot acceptance", caller.purpose, store)
    pending_expert = next(item for item in pending["experts"] if item["expert_id"] == "CE-1")
    assert pending_expert["intro_status"] == "pending"

    duplicate = request_intro_node(
        config,
        store,
        caller,
        "CE-1",
        caller.purpose,
        "Request another introduction to discuss natural rubber quality controls.",
    )
    assert duplicate["request_id"] == request["request_id"]
    assert len(store.pending()) == 1

    approved = store.review(request["request_id"], "CHRO", "approve", hours=12)
    store.append_event(approved["audit_event"])

    after = find_experts_node(config, caller, "natural rubber lot acceptance", caller.purpose, store)
    expert = next(item for item in after["experts"] if item["expert_id"] == "CE-1")
    assert expert["name"] == "Rohan Deshmukh (fictional)"
    assert expert["intro_status"] == "approved"
    other_caller = CallerContext("user-2", caller.company, caller.roles, caller.purpose)
    other_result = find_experts_node(
        config,
        other_caller,
        "natural rubber lot acceptance",
        other_caller.purpose,
        store,
    )
    assert all("name" not in item for item in other_result["experts"])
    assert all("intro_status" not in item for item in other_result["experts"])
    assert "Rohan Deshmukh" not in store.audit_path.read_text(encoding="utf-8")

    with store._connect() as connection:
        connection.execute(
            "UPDATE access_requests SET expires_at='2000-01-01T00:00:00+00:00' WHERE request_id=?",
            (request["request_id"],),
        )
    expired = find_experts_node(config, caller, "natural rubber lot acceptance", caller.purpose, store)
    expired_expert = next(item for item in expired["experts"] if item["expert_id"] == "CE-1")
    assert "name" not in expired_expert
    assert "intro_status" not in expired_expert
    retry = request_intro_node(
        config,
        store,
        caller,
        "CE-1",
        caller.purpose,
        "Request a renewed introduction to discuss natural rubber quality controls.",
    )
    assert retry["status"] == "pending"


def test_intro_request_for_opted_out_expert_is_blocked(tmp_path):
    config = load_node_config("ceat")
    store = AccessStore(tmp_path / "grants.db", tmp_path / "audit.jsonl", config)
    caller = CallerContext("user-1", "GroupCo", frozenset({"group_user"}), "problem_solving")

    result = request_intro_node(
        config,
        store,
        caller,
        "CE-5",
        caller.purpose,
        "Request an introduction about polymer science and compounds.",
    )

    assert result["status"] == "BLOCKED_BY_POLICY"
    assert store.pending() == []


def test_denied_intro_can_be_retried(tmp_path):
    config = load_node_config("ceat")
    store = AccessStore(tmp_path / "grants.db", tmp_path / "audit.jsonl", config)
    caller = CallerContext("user-1", "GroupCo", frozenset({"group_user"}), "problem_solving")

    request = request_intro_node(
        config,
        store,
        caller,
        "CE-1",
        caller.purpose,
        "Request an introduction to discuss natural rubber quality controls.",
    )
    store.review(request["request_id"], "CHRO", "deny")

    after_denial = find_experts_node(config, caller, "natural rubber lot acceptance", caller.purpose, store)
    expert = next(item for item in after_denial["experts"] if item["expert_id"] == "CE-1")
    assert "intro_status" not in expert
    retry = request_intro_node(
        config,
        store,
        caller,
        "CE-1",
        caller.purpose,
        "Request a renewed introduction to discuss natural rubber quality controls.",
    )
    assert retry["status"] == "pending"


def test_approved_grant_expiry_and_revocation_are_enforced(tmp_path):
    config = load_node_config("ceat")
    store = AccessStore(tmp_path / "grants.db", tmp_path / "audit.jsonl", config)
    caller = CallerContext("user-1", "GroupCo", frozenset({"group_user"}), "problem_solving")
    request = store.request_access(
        caller,
        "E-02",
        "RAG",
        caller.purpose,
        "Review full material-handling failure records for trend evaluation.",
    )
    approved = store.review(request["request_id"], "Head Quality", "approve", hours=1)

    assert store.active_grant(caller, "E-02", "RAG", caller.purpose) is not None
    with store._connect() as connection:
        connection.execute(
            "UPDATE access_requests SET expires_at='2000-01-01T00:00:00+00:00' WHERE grant_id=?",
            (approved["grant_id"],),
        )
    assert store.active_grant(caller, "E-02", "RAG", caller.purpose) is None

    renewed_request = store.request_access(
        caller,
        "E-02",
        "RAG",
        caller.purpose,
        "Review full material-handling failure records for trend evaluation.",
    )
    renewed = store.review(renewed_request["request_id"], "Head Quality", "approve", hours=1)
    store.revoke(renewed["grant_id"], "Head Quality")
    assert store.active_grant(caller, "E-02", "RAG", caller.purpose) is None


def test_decision_audit_hash_chain_detects_tampering(tmp_path):
    config = load_node_config("ceat")
    store = AccessStore(tmp_path / "grants.db", tmp_path / "audit.jsonl", config)
    caller = CallerContext("user-1", "GroupCo", frozenset({"group_user"}), "problem_solving")
    decision = evaluate_access(config, caller, "E-03", "SUM")
    store.log_decision(
        caller=caller,
        action="search",
        datapoint_id="E-03",
        decision=decision,
        trace_id="trace-audit-test",
    )
    assert verify_audit(store.audit_path)

    entry = json.loads(store.audit_path.read_text(encoding="utf-8"))
    entry["datapoint_id"] = "E-01"
    store.audit_path.write_text(json.dumps(entry) + "\n", encoding="utf-8")
    assert not verify_audit(store.audit_path)

def test_find_experts_needs_a_skill_word_or_two_title_words_and_ignores_filler(tmp_path):
    """A skill word of an expert finds the expert in a longer question. A word every job title has ("lead") or a filler
    word ("of") finds nobody, so one shared title word does not list every profile."""
    config = load_node_config("ceat")
    store = AccessStore(tmp_path / "grants.db", tmp_path / "audit.jsonl", config)
    caller = CallerContext("user-1", "kec", frozenset({"group_user"}), "problem_solving")
    roles = lambda q: [e["role"] for e in find_experts_node(config, caller, q, caller.purpose, store)["experts"]]  # noqa: E731
    assert roles("Who can help with traceability problems in our plant?") == ["Warehouse and logistics manager"]
    assert roles("Who is the quality lead?") == ["Raw-material quality lead"]  # not every "... lead"
    assert roles("the head of the group") == []


def test_a_never_leave_document_raises_no_experts_score_for_another_company_and_title_fillers_find_nobody(tmp_path):
    import copy
    config = copy.deepcopy(load_node_config("ceat"))
    # a consenting expert whose only evidence is a document of the never-leave datapoint E-01
    expert = next(e for e in config.experts if e.get("consent") is True)
    expert["evidence"] = ["ceat:E-01-01"]
    concepts = list(config.knowledge.documents["ceat:E-01-01"].get("concepts", []))
    assert concepts and config.datapoints["E-01"].get("never_leave")
    store = AccessStore(tmp_path / "grants.db", tmp_path / "audit.jsonl", config)

    def listed(company: str, roles: frozenset = frozenset({"group_user"})) -> set[str]:
        caller = CallerContext(f"{company}-user", company, roles, "problem_solving")
        return {e["expert_id"] for e in find_experts_node(config, caller, "zzz", caller.purpose, store, concepts=concepts)["experts"]}
    assert expert["id"] not in listed("kec")
    assert expert["id"] in listed("ceat") and expert["id"] in listed("zensar", frozenset({"group_user", "mesh_admin"}))

    zensar = load_node_config("zensar")
    zstore = AccessStore(tmp_path / "z.db", tmp_path / "z.jsonl", zensar)
    caller = CallerContext("kec-user", "kec", frozenset({"group_user"}), "problem_solving")
    assert find_experts_node(zensar, caller, "who is the head of the plant", caller.purpose, zstore)["experts"] == []
