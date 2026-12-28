"""The search over the courses of this node: which session teaches what a person asks for.

The full text of decks and labs is searched, by words and by meaning, and the local reranker puts what was found in order.
What a function here returns are names: the course, the session and its place, its search names and the names of its
slides. No passage leaves this file. A course that is not shared does not exist for a person of another company.
"""
from __future__ import annotations

import re
import sqlite3
import uuid
from dataclasses import dataclass, field
from typing import Any

from knowledge import course_items, embedder, reranker
from knowledge.courses import KIND_WORDS, PASSAGES
from knowledge.names import norm_tokens, phrase_in
from knowledge.vector_index import VectorIndex
from mcp_nodes.access_store import AccessStore
from mcp_nodes.knowledge_view import CANDIDATES_PER_LIST, RRF_K, STOPWORDS, NodeKnowledge
from mcp_nodes.policy import PolicyDecision, authorize_caller, evaluate_access
from mcp_nodes.server_config import NodeConfig

# Words of a question that ask for a course and say nothing about its subject.
_ASKING = frozenset("course courses session sessions lesson lessons teach teaches taught learn cover covers about".split())
_FILLING = frozenset("which where do does i is there any".split())
RERANKED = 20       # passages the reranker reads
# Points from which a session teaches what was asked. Measured on 34 questions with a course and 12 without one, with two
# forms of the slide text: the best wrong session got -5.2, and a right one below the limit is still found, as "close".
SURE_FROM = -4.5
# Points a session needs when one of its search names stands in the question. A general name such as "LLM" also stands in
# a question about something else, for example "LLM as a judge", and the reranker then gives the session about -10.
NAMED_FROM = -8.0
MIN_NAME = 3        # letters of a search name that count as found in a question: "C" stands in too many of them
MAX_HITS = 30
CLOSE_HITS = 3      # sessions that only come close, after the sure ones
MAX_TOLD = 2_000    # characters that are told about one session, with all its decks and labs


@dataclass
class Outline:
    """The courses of the node as they are read: each course with its sessions in order and the material of each."""
    courses: dict[str, dict] = field(default_factory=dict)
    sessions: dict[str, dict] = field(default_factory=dict)
    order: dict[str, list[str]] = field(default_factory=dict)        # course -> its sessions
    material: dict[str, list[dict]] = field(default_factory=dict)    # session or course -> its decks and labs
    names: list[tuple[list[str], str, str]] = field(default_factory=list)  # words of a search name, the name, its session


def outline(knowledge: NodeKnowledge) -> Outline:
    """Read once for each state of the packs: a node reads its packs again when they change."""
    if knowledge.outline is None:
        out = Outline()
        for pack in knowledge.packs:
            if pack["pack"]["domain"] != course_items.DOMAIN:
                continue
            for e in pack.get("entities", []):
                if e["type"] == "Course":
                    out.courses[e["id"]] = e
                elif e["type"] == "Session":
                    out.sessions[e["id"]] = e
            for d in pack.get("documents", []):
                out.material.setdefault(d["part_of"], []).append(d)
        for sid, s in sorted(out.sessions.items(), key=lambda x: x[1]["properties"]["position"]):
            out.order.setdefault(s["properties"]["course"], []).append(sid)
            for name in s["properties"].get("teaches") or []:
                words = norm_tokens(name)
                if len("".join(words)) >= MIN_NAME:
                    out.names.append((words, name, sid))
        knowledge.outline = out
    return knowledge.outline


def _open_items(config: NodeConfig, caller: Any) -> dict[str, PolicyDecision]:
    """The course items of this node that the caller may ask, each with the decision of the policy."""
    found = {code: evaluate_access(config, caller, code, "SUM") for code in config.datapoints if course_items.is_course_item(code)}
    return {code: decision for code, decision in found.items() if decision.code == "ALLOWED_SUMMARY_ONLY"}


@dataclass(frozen=True)
class Hit:
    entry: str                   # the session, or the course for material beside its sessions
    item: str                    # the catalogue item of the course
    score: float | None          # the points of the reranker, None without it
    sure: bool                   # the session teaches what was asked. Otherwise it is the closest one
    name: str | None = None      # the search name that stands in the question
    documents: tuple[str, ...] = ()  # the decks and labs whose text fits


def subject_of(question: str) -> str:
    """The question without the words that only ask for a course: "Which courses teach chunking?" is about chunking."""
    words = [w for w in question.replace("?", " ").split() if re.sub(r"\W", "", w).lower() not in _ASKING | _FILLING]
    return " ".join(words) or question


def _by_words(config: NodeConfig, items: list[str], question: str, courses: list[str] | None) -> list[str]:
    words = [w for w in re.findall(r"[\w-]+", question)[:40] if w.lower() not in STOPWORDS | _ASKING]
    if not words:
        return []
    query = " OR ".join('"' + w.replace('"', "") + '"' for w in words)
    sql = f"SELECT key FROM passages WHERE passages MATCH ? AND item IN ({','.join('?' * len(items))})"
    values: list[Any] = [query, *items]
    if courses is not None:
        sql += f" AND course IN ({','.join('?' * len(courses))})"
        values += courses
    return [r[0] for r in _read(config, sql + " ORDER BY bm25(passages) LIMIT ?", [*values, CANDIDATES_PER_LIST])]


def _by_meaning(config: NodeConfig, items: list[str], subject: str, courses: list[str] | None) -> list[str]:
    if not embedder.available():
        return []
    only: list[dict[str, Any]] = [{"datapoint": {"$in": items}}]
    if courses is not None:
        only.append({"course": {"$in": courses}})
    index = VectorIndex(config.knowledge.pack_dirs[course_items.DOMAIN] / "build")
    return [key for key, _ in index.search(embedder.embed([subject])[0], CANDIDATES_PER_LIST, also=only)]


def _read(config: NodeConfig, sql: str, values: list[Any]) -> list[tuple]:
    path = config.knowledge.pack_dirs[course_items.DOMAIN] / "build" / PASSAGES
    if not path.is_file():
        return []
    con = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
    try:
        return con.execute(sql, values).fetchall()
    except sqlite3.OperationalError:  # no passages yet
        return []
    finally:
        con.close()


def _fused(*lists: list[str]) -> list[str]:
    points: dict[str, float] = {}
    for ranked in lists:
        for rank, key in enumerate(ranked, 1):
            points[key] = points.get(key, 0.0) + 1.0 / (RRF_K + rank)
    return sorted(points, key=lambda k: (-points[k], k))


def rank(config: NodeConfig, items: list[str], question: str, limit: int, numbers: list[int] | None = None) -> list[Hit]:
    """The sessions that fit the question, the best first. ``items`` are the catalogue items the caller may ask, and
    ``numbers`` keeps the search to these courses, before anything is ranked."""
    if not items or course_items.DOMAIN not in config.knowledge.pack_dirs:
        return []
    out = outline(config.knowledge)
    courses = None if numbers is None else [c for c in (course_items.course_id(config.node_id, n) for n in numbers) if c in out.courses]
    if courses == []:
        return []
    subject, asked = subject_of(question), norm_tokens(question)
    named: dict[str, str] = {}
    first = set(asked)
    for words, name, sid in out.names:
        if words[0] in first and sid not in named and phrase_in(words, asked) and _in_scope(out, sid, items, courses):
            named[sid] = name
    keys = _fused(_by_words(config, items, question, courses), _by_meaning(config, items, subject, courses))[:RERANKED]
    # a session whose search name stands in the question is read by the reranker in any case
    for sid in [s for s in named if not any(k.startswith(f"{s}#") for k in keys)][:RERANKED]:
        keys += [r[0] for r in _read(config, "SELECT key FROM passages WHERE course = ? AND substr(key, 1, ?) = ?",
                                     [course_items.course_of(sid), len(sid) + 1, f"{sid}#"])]
    if not keys:
        return []
    texts = {key: f"{place}. {text}" for key, place, text in _read(
        config, f"SELECT key, place, text FROM passages WHERE key IN ({','.join('?' * len(keys))})", list(keys))}
    keys = [k for k in keys if k in texts]
    points = reranker.scores(subject, [texts[k] for k in keys])
    ranked = sorted(zip(keys, points), key=lambda x: -x[1]) if points is not None else [(k, None) for k in keys]

    homes = {d["id"]: d["part_of"] for parts in out.material.values() for d in parts}
    best: dict[str, float | None] = {}
    fitting: dict[str, list[str]] = {}
    for key, value in ranked:
        entry = key.split("#", 1)[0]
        home = homes.get(entry, entry)
        if home not in out.sessions and home not in out.courses:
            continue
        best.setdefault(home, value)
        if entry in homes and entry not in fitting.setdefault(home, []):
            fitting[home].append(entry)
    def sure(home: str, value: float | None) -> bool:
        if value is None:
            return home in named
        return value >= (NAMED_FROM if home in named else SURE_FROM)

    hits = [Hit(home, _item_of(out, home), value, sure(home, value), named.get(home) if sure(home, value) else None,
                tuple(fitting.get(home, ()))) for home, value in best.items()]
    return [*(h for h in hits if h.sure), *[h for h in hits if not h.sure][:CLOSE_HITS]][:max(1, min(limit, MAX_HITS))]


def _item_of(out: Outline, entry: str) -> str:
    return (out.sessions.get(entry) or out.courses[entry])["properties"]["datapoint"].split(":", 1)[1]


def _in_scope(out: Outline, entry: str, items: list[str], courses: list[str] | None) -> bool:
    return _item_of(out, entry) in items and (courses is None or course_items.course_of(entry) in courses)


def place_of(knowledge: NodeKnowledge, entry: str) -> dict[str, Any] | None:
    """Where an entry stands: the course, and for a session its position and the sessions before it."""
    out = outline(knowledge)
    course = out.courses.get(course_items.course_of(entry) or "")
    if course is None:
        return None
    if entry not in out.sessions:
        home = next((h for h, parts in out.material.items() if any(d["id"] == entry for d in parts)), entry)
        entry = home
    where: dict[str, Any] = {"course": _named(course)}
    if entry in out.sessions:
        order = out.order[course["id"]]
        at = order.index(entry)
        where.update(session=_named(out.sessions[entry]), position=at + 1, of=len(order), comes_after=[_named(out.sessions[s]) for s in order[:at]])
    return where


def _named(entity: dict) -> dict[str, Any]:
    course, item = course_items.numbers(entity["id"])
    return {"id": entity["id"], "number": item or course, "title": entity["label"]}


def words_of(where: dict[str, Any]) -> str:
    """The place in words, for a citation."""
    text = f"course \"{where['course']['title']}\""
    if where.get("session"):
        text += f", session {where['position']} of {where['of']}, \"{where['session']['title']}\""
        before = where["comes_after"]
        text += f", comes after \"{before[-1]['title']}\"" if before else ", comes first"
    return text


def names_of(knowledge: NodeKnowledge, entry: str) -> str:
    """What may be told about a session or about the material beside the sessions: its search names, and the summary of
    each deck and lab."""
    out = outline(knowledge)
    said = []
    teaches = (out.sessions.get(entry) or {}).get("properties", {}).get("teaches") or []
    if teaches:
        said.append(f"Teaches: {', '.join(teaches)}.")
    for d in out.material.get(entry, []):
        told = d["summary"]
        joined = " with the slides " if told.startswith("Slides: ") else ": "
        said.append(f"{KIND_WORDS[d['kind']].capitalize()} \"{d['title']}\"{joined}{told.removeprefix('Slides: ').removeprefix('Lab: ')}")
    text = " ".join(said) or f"{out.sessions[entry]['label'] if entry in out.sessions else out.courses[entry]['label']}."
    return text if len(text) <= MAX_TOLD else text[:MAX_TOLD].rsplit(" ", 1)[0].rstrip(",.") + " …"


# ── the tool and the evidence ───────────────────────────────────────────────
def find_courses_node(config: NodeConfig, caller: Any, question: str, store: AccessStore | None, *, limit: int = 5,
                      courses: list[int] | None = None, trace_id: str | None = None) -> dict[str, Any]:
    """The sessions of this node's courses that fit the question, as ids with points. The caller of this tool, the
    central service, adds titles and order from the graph."""
    access = authorize_caller(config, caller)
    if access.code == "BLOCKED_BY_POLICY":
        return {"node_id": config.node_id, "status": access.code, "rule_id": access.rule_id, "hits": []}
    items = _open_items(config, caller)
    hits = rank(config, sorted(items), question[:1000], limit, courses)
    _log(store, caller, "find_courses", items, hits, trace_id)
    return {"node_id": config.node_id, "status": "ok", "hits": [
        {"id": h.entry, "course": course_items.course_of(h.entry), "score": None if h.score is None else round(h.score, 2),
         "match": "sure" if h.sure else "close", "matched": h.name, "documents": list(h.documents)} for h in hits]}


def course_records(config: NodeConfig, caller: Any, question: str, store: AccessStore | None, *, limit: int = 5,
                   trace_id: str | None = None) -> list[dict[str, Any]]:
    """The sessions that teach what is asked, as evidence for a written answer. The text of a record is made of names. A
    session that only comes close is left out: a writer would take it for an answer."""
    items = _open_items(config, caller)
    hits = [h for h in rank(config, sorted(items), question[:1000], limit) if h.sure]
    _log(store, caller, "search", items, hits, trace_id)
    return [record_of(config, h.entry, h.item, items[h.item], position, h.score) for position, h in enumerate(hits, 1)]


def record_of(config: NodeConfig, entry: str, item: str, decision: PolicyDecision, position: int | None, score: float | None) -> dict[str, Any]:
    where = place_of(config.knowledge, entry)
    title = (where.get("session") or where["course"])["title"]
    pack = next(p for p in config.knowledge.packs if p["pack"]["domain"] == course_items.DOMAIN)
    parts = outline(config.knowledge).material.get(entry, [])
    return {
        "schema_version": "1.0", "evidence_id": entry, "kind": "summary", "node": config.node_id, "datapoint": f"{config.node_id}:{item}",
        "document": entry, "title": title, "version": max((d["version"] for d in parts), default=pack["pack"]["published_at"]),
        "pack_version": pack["pack"]["published_at"], "stale": False, "superseded_by": None, "is_current": True, "mode": "SUM",
        "sensitivity": config.datapoints[item]["sensitivity"], "decision": decision.code, "rule_id": decision.rule_id, "reason": None,
        "text": names_of(config.knowledge, entry), "citation": f"{config.display} · {words_of(where)}", "concepts": [], "topics": [],
        "score": score, "rank": position, "place": where, "views": [], "datapoint_id": item, "doc_id": entry}


def _log(store: AccessStore | None, caller: Any, action: str, items: dict[str, PolicyDecision], hits: list[Hit], trace_id: str | None) -> None:
    """One line in the ledger of the node for each catalogue item that gave a hit."""
    if store is None:
        return
    trace = trace_id or str(uuid.uuid4())
    for item in sorted({h.item for h in hits}):
        store.log_decision(caller=caller, action=action, datapoint_id=item, decision=items[item], trace_id=trace, request_id=None, grant_id=None)
