"""The central graph in a Neo4j, to look at it and to ask it freely.

A view and nothing more. The application writes it and never reads from it, so Neo4j may be off at any time and nothing
else changes. It holds what the central graph holds: the ids, names, fields and links of every company. The central graph
keeps no text of a document, so none gets here. The free edition of Neo4j has one database and no roles: a person who can
open it sees the names of every company, also of never-leave items and of courses that are not shared. It is for the
people who run the mesh, on their own machine.

It is on when NEURALMESH_NEO4J_URL is set, for example bolt://127.0.0.1:7688 for scripts/neo4j_local.sh. After every
change of the graph the two are compared and the difference is written in one transaction. While Neo4j does not answer,
one line stands in the log, and the change is written as soon as it answers again. Only entries with the label MeshEntity
are read, written or deleted, so other data in the same Neo4j stays as it is.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from collections import defaultdict
from typing import Any

from shared.logger import get_logger

log = get_logger("services.neo4j_view")
LABEL = "MeshEntity"
RETRY_SECONDS = 30.0
_TYPE = re.compile(r"[A-Za-z][A-Za-z0-9_]*")


def _plain(fields: dict[str, Any]) -> dict[str, Any]:
    """The fields Neo4j can keep: words, numbers, yes or no, and lists of words."""
    return {k: v for k, v in fields.items() if isinstance(v, (str, int, float, bool)) or (isinstance(v, list) and v and all(isinstance(x, str) for x in v))}


def _marked(kind: str, fields: dict[str, Any]) -> dict[str, Any]:
    text = json.dumps([kind, fields], sort_keys=True, ensure_ascii=False)
    return {**fields, "fingerprint": hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]}


def entries(graph: Any) -> tuple[dict[str, tuple[str, dict]], dict[str, tuple[str, str, str, dict]]]:
    """What stands in the view: every live entity as id -> (type, fields), and every live link between two of them as
    id -> (type, from, to, fields)."""
    nodes: dict[str, tuple[str, dict]] = {}
    for n, d in graph.nodes(data=True):
        kind = str(d.get("type") or "")
        if d.get("retired") or kind == "Unknown" or not _TYPE.fullmatch(kind):
            continue
        fields = _plain({k: v for k, v in d.items() if k not in ("type", "label", "retired")})
        nodes[n] = (kind, _marked(kind, {**fields, "id": n, "name": d.get("label") or n}))
    links: dict[str, tuple[str, str, str, dict]] = {}
    for a, b, d in graph.edges(data=True):
        if d["status"] in ("retired", "rejected") or a not in nodes or b not in nodes or not _TYPE.fullmatch(d["type"]):
            continue
        fields = _marked(f"{d['type']} {a} {b}", {**_plain(d.get("properties") or {}), "id": d["id"], "status": d["status"]})
        links[d["id"]] = (d["type"], a, b, fields)
    return nodes, links


def _write(tx: Any, nodes: dict[str, tuple[str, dict]], links: dict[str, tuple[str, str, str, dict]]) -> dict[str, int]:
    """Bring Neo4j in line with the graph and return how much was written and deleted."""
    there = {r["id"]: (r["kind"], r["fingerprint"]) for r in tx.run(
        f"MATCH (n:{LABEL}) RETURN n.id AS id, n.fingerprint AS fingerprint, [l IN labels(n) WHERE l <> '{LABEL}'][0] AS kind")}
    gone = [i for i, (kind, _) in there.items() if i not in nodes or nodes[i][0] != kind]
    if gone:
        tx.run(f"MATCH (n:{LABEL}) WHERE n.id IN $ids DETACH DELETE n", ids=gone).consume()
    changed: dict[str, list[dict]] = defaultdict(list)
    for i, (kind, fields) in nodes.items():
        if there.get(i) != (kind, fields["fingerprint"]):
            changed[kind].append(fields)
    for kind, rows in changed.items():
        tx.run(f"UNWIND $rows AS row MERGE (n:{LABEL} {{id: row.id}}) SET n = row SET n:`{kind}`", rows=rows).consume()
    joined = {r["id"]: r["fingerprint"] for r in tx.run(f"MATCH (:{LABEL})-[r]->(:{LABEL}) RETURN r.id AS id, r.fingerprint AS fingerprint")}
    old = [i for i, mark in joined.items() if i not in links or links[i][3]["fingerprint"] != mark]
    if old:
        tx.run(f"MATCH (:{LABEL})-[r]->(:{LABEL}) WHERE r.id IN $ids DELETE r", ids=old).consume()
    new: dict[str, list[dict]] = defaultdict(list)
    for i, (kind, a, b, fields) in links.items():
        if joined.get(i) != fields["fingerprint"]:
            new[kind].append({"a": a, "b": b, "fields": fields})
    for kind, rows in new.items():
        tx.run(f"UNWIND $rows AS row MATCH (a:{LABEL} {{id: row.a}}), (b:{LABEL} {{id: row.b}}) CREATE (a)-[r:`{kind}`]->(b) SET r = row.fields",
               rows=rows).consume()
    return {"entities": len(nodes), "links": len(links), "written": sum(map(len, changed.values())) + sum(map(len, new.values())),
            "deleted": len(gone) + len(old)}


class Neo4jView:
    """Writes the graph of ``mesh`` to Neo4j in a thread of its own, so no call ever waits for it."""

    def __init__(self, mesh: Any, url: str, user: str = "", password: str = "") -> None:
        from neo4j import GraphDatabase
        self.mesh = mesh
        self._driver = GraphDatabase.driver(url, auth=(user, password) if user else None, connection_timeout=5, max_transaction_retry_time=10)
        self._wake, self._stopped, self._down, self._ready = threading.Event(), False, False, False
        self._thread = threading.Thread(target=self._run, name="neo4j-view", daemon=True)

    def start(self) -> "Neo4jView":
        self.mesh.after_rebuild = self._wake.set
        self._wake.set()
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stopped = True
        self.mesh.after_rebuild = None
        self._wake.set()
        self._thread.join(timeout=15)
        self._driver.close()

    def sync(self) -> dict[str, int]:
        nodes, links = entries(self.mesh.graph)
        with self._driver.session() as session:
            if not self._ready:
                session.run(f"CREATE CONSTRAINT mesh_entity_id IF NOT EXISTS FOR (n:{LABEL}) REQUIRE n.id IS UNIQUE").consume()
                self._ready = True
            return session.execute_write(_write, nodes, links)

    def _run(self) -> None:
        while True:
            self._wake.wait(RETRY_SECONDS if self._down else None)
            self._wake.clear()
            if self._stopped:
                return
            try:
                done = self.sync()
            except Exception as exc:  # noqa: BLE001 - the mesh goes on without its view
                if not self._down:
                    log.warning("neo4j_view.not_written", reason=type(exc).__name__, retry_seconds=RETRY_SECONDS)
                self._down, self._ready = True, False
                continue
            self._down = False
            if done["written"] or done["deleted"]:
                log.info("neo4j_view.written", **done)


def start(mesh: Any) -> Neo4jView | None:
    """The view of this process, or None when no address is set."""
    url = os.getenv("NEURALMESH_NEO4J_URL", "").strip()
    if not url:
        return None
    try:
        return Neo4jView(mesh, url, os.getenv("NEURALMESH_NEO4J_USER", "").strip(), os.getenv("NEURALMESH_NEO4J_PASSWORD", "")).start()
    except Exception as exc:  # noqa: BLE001 - a wrong address or a missing driver never stops the application
        log.warning("neo4j_view.not_started", reason=f"{type(exc).__name__}: {str(exc)[:200]}")
        return None
