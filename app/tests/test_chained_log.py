"""The two logs whose entries are tied together: how a write goes on after a stop, after another writer and after a change."""
from __future__ import annotations

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from mcp_nodes import access_store
from mcp_nodes.access_store import AccessStore, verify_audit
from mcp_nodes.auth import CallerContext
from mcp_nodes.policy import PolicyDecision
from mcp_nodes.server import load_node_config
from services.context.llm import audit
from shared import chained_log

CALLER = CallerContext("u-1", "ceat", frozenset({"group_user"}), "problem_solving")
ALLOWED = PolicyDecision("ALLOWED", "R-EXPOSURE-01", "", "RAG")


@pytest.fixture
def store(tmp_path):
    return AccessStore(tmp_path / "grants.db", tmp_path / "audit.jsonl", load_node_config("ceat"))


def write(store, number="q-1"):
    return store.log_decision(caller=CALLER, action="search", datapoint_id="E-03", decision=ALLOWED, trace_id=number)


def lines(path):
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]


def test_a_write_reads_the_end_of_the_log_and_not_all_of_it(store, monkeypatch):
    whole = []
    monkeypatch.setattr(access_store, "verify_audit", lambda path: whole.append(path) or verify_audit(path))
    for n in range(5):
        write(store, f"q-{n}")
    assert len(whole) <= 1  # at the first write of a process at most
    assert verify_audit(store.audit_path) and len(lines(store.audit_path)) == 5


def test_the_whole_log_is_checked_again_after_somebody_else_wrote_to_it(store, monkeypatch):
    write(store)
    whole = []
    monkeypatch.setattr(access_store, "verify_audit", lambda path: whole.append(path) or verify_audit(path))
    monkeypatch.setitem(chained_log._left, store.audit_path.absolute(), (0, 0))  # as another process leaves it
    write(store)
    write(store)
    assert len(whole) == 1


@pytest.mark.parametrize("old, new", [('"q-1"', '"q-9"'), ('"q-2"', '"q-9"'), ('"q-2"', '"q-2'), ('"trace_id":"q-2"', "\\xff\\xfe")])
def test_a_log_that_was_changed_is_not_continued(store, old, new):
    """Also when the change is in the last entry and leaves a line that nobody can read: it ends as a whole line does, so
    it is no write that broke off, and it is not set aside."""
    write(store, "q-1")
    write(store, "q-2")
    changed = store.audit_path.read_text(encoding="utf-8")
    assert old in changed
    store.audit_path.write_text(changed.replace(old, new), encoding="utf-8")
    with pytest.raises(ValueError, match="invalid audit chain"):
        write(store)
    assert not store.audit_path.with_name("audit.jsonl.unfinished").exists()


@pytest.mark.parametrize("rest", [b'{"action":"search","caller_company":"ceat","dat', b'{"half": 1}{', b"\x00\x00\x00\x00", b"\xff\xfe broken"])
def test_a_write_that_broke_off_stops_nobody(store, rest):
    write(store, "q-1")
    with store.audit_path.open("ab") as stream:
        stream.write(rest)
    write(store, "q-2")
    entries = lines(store.audit_path)
    assert [e["trace_id"] for e in entries] == ["q-1", "q-2", "q-2"]
    assert entries[1]["action"] == "unfinished_entry_set_aside" and entries[1]["characters"] == len(rest)
    assert verify_audit(store.audit_path)
    aside = store.audit_path.with_name("audit.jsonl.unfinished").read_text(encoding="utf-8")
    assert json.loads(aside)["text"] == rest.decode("utf-8", errors="replace")


def test_a_log_that_begins_with_a_broken_line_starts_new(store):
    store.audit_path.write_bytes(b'{"action":"sea')
    write(store)
    assert verify_audit(store.audit_path) and len(lines(store.audit_path)) == 2


def test_the_central_log_goes_on_after_a_broken_line_and_stays_a_chain(tmp_path, monkeypatch):
    path = tmp_path / "central.jsonl"
    monkeypatch.setenv("NEURALMESH_CENTRAL_AUDIT", str(path))
    audit({"event": "one"})
    with path.open("a") as stream:
        stream.write('{"event": "tw')
    audit({"event": "three"})
    entries = lines(path)
    assert [e["event"] for e in entries] == ["one", "unfinished_entry_set_aside", "three"]
    before = ""
    for entry in entries:
        body = {k: v for k, v in entry.items() if k != "hash"}
        assert entry["previous_hash"] == before
        before = entry["hash"]
        assert before == hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def test_many_writers_at_once_make_one_chain(store):
    others = [AccessStore(store.database_path, store.audit_path, store.config) for _ in range(4)]
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda n: write(others[n % 4], f"q-{n}"), range(60)))
    assert verify_audit(store.audit_path)
    assert sorted(e["trace_id"] for e in lines(store.audit_path)) == sorted(f"q-{n}" for n in range(60))


def test_the_latest_entries_are_read_first_whatever_their_length(tmp_path):
    path = tmp_path / "log.jsonl"
    kept = [{"n": n, "text": "x" * (n * 977 % 90_000)} for n in range(40)]
    path.write_text("\n".join(json.dumps(e) for e in kept) + '\n{"n": 40, "te', encoding="utf-8")  # the last one is being written
    assert [e["n"] for e in chained_log.entries_from_the_end(path)] == list(range(39, -1, -1))
    assert list(chained_log.entries_from_the_end(tmp_path / "none.jsonl")) == []
