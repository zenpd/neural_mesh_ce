"""What a node knows about its own packs: documents, concepts, versions, and the hybrid search over them.

Search runs FTS5 keyword search over the node's index.db and vector search over the Chroma store in each pack's
build folder, then merges the two ranked lists (and a list of documents that mention the routed concepts)
by reciprocal rank fusion: each row scores 1 / (60 + rank) in each list and the scores are added.
"""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from knowledge import embedder
from knowledge.vector_index import VectorIndex

RRF_K = 60
CANDIDATES_PER_LIST = 30


@dataclass
class NodeKnowledge:
    packs: list[dict] = field(default_factory=list)
    documents: dict[str, dict] = field(default_factory=dict)        # <node>:<doc> -> document entry + pack fields
    datapoint_domain: dict[str, str] = field(default_factory=dict)  # catalogue code -> domain
    datapoint_purposes: dict[str, list[str]] = field(default_factory=dict)
    superseded_by: dict[str, str] = field(default_factory=dict)
    pack_dirs: dict[str, Path] = field(default_factory=dict)        # domain -> pack folder
    relationships: list[dict] = field(default_factory=list)
    index_path: Path | None = None


def load_node_knowledge(node_dir: Path) -> NodeKnowledge:
    knowledge = NodeKnowledge()
    knowledge.index_path = node_dir / "index.db"
    for pack_path in sorted((node_dir / "packs").glob("*/pack.json")):
        pack = json.loads(pack_path.read_text(encoding="utf-8"))
        domain = pack["pack"]["domain"]
        knowledge.packs.append(pack)
        knowledge.pack_dirs[domain] = pack_path.parent
        for dp in pack.get("datapoints", []):
            knowledge.datapoint_domain[dp["catalogue_id"]] = domain
            knowledge.datapoint_purposes[dp["catalogue_id"]] = list(dp.get("purposes_allowed", []))
        for doc in pack.get("documents", []):
            knowledge.documents[doc["id"]] = {**doc, "pack_version": pack["pack"]["published_at"], "domain": domain}
            if doc.get("supersedes"):
                knowledge.superseded_by[doc["supersedes"]] = doc["id"]
        knowledge.relationships.extend(pack.get("relationships", []))
    _sync_index_scope(knowledge)
    return knowledge


def _sync_index_scope(knowledge: NodeKnowledge) -> None:
    """Keep searchable row scope aligned with the node's published pack metadata."""
    if knowledge.index_path is None or not knowledge.index_path.is_file():
        return
    connection = sqlite3.connect(knowledge.index_path)
    try:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS idx_scope (doc_id TEXT PRIMARY KEY, domain TEXT, is_current INTEGER NOT NULL)"
        )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS idx_scope_topics (doc_id TEXT NOT NULL, topic_id TEXT NOT NULL, "
            "PRIMARY KEY (doc_id, topic_id))"
        )
        connection.execute("CREATE INDEX IF NOT EXISTS idx_scope_topics_topic ON idx_scope_topics(topic_id, doc_id)")
        rows = connection.execute("SELECT doc_id, dp FROM idx").fetchall()
        connection.execute("DELETE FROM idx_scope")
        connection.execute("DELETE FROM idx_scope_topics")
        topic_rows = []
        scope_rows = []
        for row_key, datapoint in rows:
            document_id = str(row_key).split("#", 1)[0]
            document = knowledge.documents.get(document_id, {})
            scope_rows.append((
                row_key,
                knowledge.datapoint_domain.get(datapoint),
                int(document_id not in knowledge.superseded_by),
            ))
            topic_rows.extend((row_key, topic_id) for topic_id in document.get("topics", []))
        connection.executemany("INSERT OR REPLACE INTO idx_scope VALUES (?,?,?)", scope_rows)
        connection.executemany("INSERT OR IGNORE INTO idx_scope_topics VALUES (?,?)", topic_rows)
        connection.commit()
    finally:
        connection.close()


STOPWORDS = frozenset(
    "a an and are as at be been but by can could do does for from had has have how i in into is it its me my of on or "
    "our should so than that the their them then there these they this to us was we were what when where which who why "
    "will with would you your".split()
)


def fts_query(query: str) -> str:
    """OR of the query words. Common words are left out, since OR over "the" matches every row."""
    tokens = re.findall(r"[\w-]+", query, flags=re.UNICODE)[:24]
    content = [t for t in tokens if t.lower() not in STOPWORDS]
    return " OR ".join(f'"{token.replace(chr(34), "")}"' for token in content)


def _fts_keys(index_path: Path, query: str, *, domains: set[str] | None = None,
              topic_ids: set[str] | None = None, revision_state: str = "current",
              version: str | None = None) -> list[str]:
    normalized = fts_query(query[:1000])
    if not normalized:
        return []
    connection = sqlite3.connect(f"file:{index_path.as_posix()}?mode=ro", uri=True)
    try:
        clauses = ["idx MATCH ?"]
        params: list[Any] = [normalized]
        scope = ["scope.doc_id = idx.doc_id"]
        if domains:
            scope.append("scope.domain IN (" + ",".join("?" for _ in domains) + ")")
            params.extend(sorted(domains))
        if revision_state == "current":
            scope.append("scope.is_current = 1")
        elif revision_state == "superseded":
            scope.append("scope.is_current = 0")
        if topic_ids:
            scope.append(
                "EXISTS (SELECT 1 FROM idx_scope_topics topic WHERE topic.doc_id = idx.doc_id "
                "AND topic.topic_id IN (" + ",".join("?" for _ in topic_ids) + "))"
            )
            params.extend(sorted(topic_ids))
        if version:
            scope.append("idx.version = ?")
            params.append(version)
        clauses.append("EXISTS (SELECT 1 FROM idx_scope scope WHERE " + " AND ".join(scope) + ")")
        params.append(CANDIDATES_PER_LIST)
        rows = connection.execute(
            "SELECT idx.doc_id FROM idx WHERE " + " AND ".join(clauses) +
            " ORDER BY bm25(idx) LIMIT ?",
            params,
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []
    finally:
        connection.close()
    return [r[0] for r in rows]


def _vector_keys(knowledge: NodeKnowledge, query: str, domains: set[str] | None, *,
                 topic_ids: set[str] | None = None, revision_state: str = "current",
                 version: str | None = None) -> list[tuple[str, float]]:
    if not embedder.available() or not knowledge.pack_dirs:
        return []
    vector = embedder.embed([query[:1000]])[0]
    hits: list[tuple[str, float]] = []
    for domain, pack_dir in knowledge.pack_dirs.items():
        if domains and domain not in domains:
            continue
        index = VectorIndex(pack_dir / "build")
        current_only = revision_state == "current"
        superseded_only = revision_state == "superseded"
        if (topic_ids or current_only or superseded_only or version) and not index.supports_scoped_filters():
            # Existing stores are still searchable until the next build writes scoped metadata.
            legacy_hits = index.search(vector, CANDIDATES_PER_LIST * 4, current_only=False)
            for key, score in legacy_hits:
                document_id = key.split("#", 1)[0]
                document = knowledge.documents.get(document_id, {})
                is_current = document_id not in knowledge.superseded_by
                if current_only and not is_current or superseded_only and is_current:
                    continue
                if topic_ids and not topic_ids.intersection(document.get("topics", [])):
                    continue
                if version and str(document.get("version", "")) != version:
                    continue
                hits.append((key, score))
        else:
            hits.extend(index.search(vector, CANDIDATES_PER_LIST, topic_ids=topic_ids,
                                     current_only=current_only, superseded_only=superseded_only, version=version))
    hits.sort(key=lambda h: -h[1])
    return hits[:CANDIDATES_PER_LIST]


def _concept_keys(knowledge: NodeKnowledge, all_keys: list[str], concepts: set[str]) -> list[str]:
    if not concepts:
        return []
    scored = []
    for key in all_keys:
        doc = knowledge.documents.get(key.split("#", 1)[0], {})
        overlap = len(concepts.intersection(doc.get("concepts", [])))
        if overlap:
            scored.append((overlap, key))
    scored.sort(key=lambda s: (-s[0], s[1]))
    return [k for _, k in scored]


def _topic_keys(knowledge: NodeKnowledge, all_keys: list[str], topic_ids: set[str]) -> list[str]:
    if not topic_ids:
        return []
    scored = []
    for key in all_keys:
        doc = knowledge.documents.get(key.split("#", 1)[0], {})
        overlap = len(topic_ids.intersection(doc.get("topics", [])))
        if overlap:
            scored.append((overlap, key))
    scored.sort(key=lambda s: (-s[0], s[1]))
    return [k for _, k in scored]


def hybrid_rank(index_path: Path, knowledge: NodeKnowledge, query: str, *, domains: set[str] | None = None,
                concepts: set[str] | None = None, topic_ids: set[str] | None = None,
                revision_state: str = "current", version: str | None = None,
                strict_topics: bool = False, limit: int = 10) -> tuple[list[tuple[str, float, int]], dict[str, Any]]:
    """Return [(row_key, rrf_score, rank)] and a small trace of what each list contributed."""
    active_topic_ids = set(topic_ids or ()) if strict_topics else None
    keyword = _fts_keys(index_path, query, domains=domains, topic_ids=active_topic_ids,
                        revision_state=revision_state, version=version)
    vector_hits = _vector_keys(knowledge, query, domains, topic_ids=active_topic_ids,
                               revision_state=revision_state, version=version)
    vector = [k for k, _ in vector_hits]
    connection = sqlite3.connect(f"file:{index_path.as_posix()}?mode=ro", uri=True)
    try:
        scope_clauses = ["scope.doc_id = idx.doc_id"]
        scope_params: list[Any] = []
        if domains:
            scope_clauses.append("scope.domain IN (" + ",".join("?" for _ in domains) + ")")
            scope_params.extend(sorted(domains))
        if revision_state == "current":
            scope_clauses.append("scope.is_current = 1")
        elif revision_state == "superseded":
            scope_clauses.append("scope.is_current = 0")
        if strict_topics and topic_ids:
            scope_clauses.append(
                "EXISTS (SELECT 1 FROM idx_scope_topics topic WHERE topic.doc_id = idx.doc_id "
                "AND topic.topic_id IN (" + ",".join("?" for _ in topic_ids) + "))"
            )
            scope_params.extend(sorted(topic_ids))
        if version:
            scope_clauses.append("idx.version = ?")
            scope_params.append(version)
        every_key = [
            r[0] for r in connection.execute(
                "SELECT idx.doc_id FROM idx JOIN idx_scope scope ON " + " AND ".join(scope_clauses),
                scope_params,
            )
        ]
    finally:
        connection.close()
    concept = _concept_keys(knowledge, every_key, set(concepts or ())) if (keyword or vector) else []
    topic = _topic_keys(knowledge, every_key, set(topic_ids or ()) )
    scores: dict[str, float] = {}
    for ranked in (keyword, vector, concept, topic):
        for rank, key in enumerate(ranked, start=1):
            scores[key] = scores.get(key, 0.0) + 1.0 / (RRF_K + rank)
    ordered = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
    trace = {"keyword_hits": len(keyword), "vector_hits": len(vector), "concept_hits": len(concept),
             "topic_hits": len(topic), "strict_topics": strict_topics,
             "topics": sorted(topic_ids or ()), "revision_state": revision_state}
    return [(key, score, i + 1) for i, (key, score) in enumerate(ordered)], trace


def _domain_of_key(knowledge: NodeKnowledge, key: str) -> str | None:
    doc = knowledge.documents.get(key.split("#", 1)[0])
    if doc:
        return doc["domain"]
    parts = key.split(":")
    return knowledge.datapoint_domain.get(parts[1]) if len(parts) > 1 else None
