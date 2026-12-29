"""Build knowledge packs and their vector indexes from the synthetic YAML knowledge base.

    python -m knowledge.packgen          # run from app/, after neuralmesh_kb_pack/kbgen.py

kb/<node>.yaml + kb/annotations.yaml + data_pack/<node>/source front matter
  -> data_pack/<node>/packs/<domain>/pack.json        one pack per subsidiary and domain (19 for the pilot)
  -> data_pack/<node>/packs/<domain>/build/chroma/     the Chroma store of the pack, built from the rows of index.db
The packs are validated together with the group packs (group/*.pack.json). Any error stops the build.
"""
from __future__ import annotations

import copy
import json
import os
import re
import sqlite3
import sys
import threading
from pathlib import Path

import yaml

from knowledge import course_items, embedder
from knowledge.validator import PackCheckFailed, validate_packs
from knowledge.vector_index import ChunkRow, VectorIndex
from shared.registry import embedding_model_name, node_ids

KB_PACK = Path(__file__).resolve().parents[1] / "neuralmesh_kb_pack"
KB = KB_PACK / "kb"
DATA = Path(os.getenv("NEURALMESH_DATA_PACK", str(KB_PACK / "data_pack")))
GROUP = KB_PACK / "group"
TALENT_IMPORT = Path(os.getenv("NEURALMESH_TALENT_IMPORT", str(KB_PACK / "talent_import")))
FORMAT = {"format": "neuralmesh.knowledge-pack", "format_version": "1.0"}
CONTRIBUTIONS = "contributions"  # data_pack/<node>/contributions/<doc>.json: documents people uploaded, kept across rebuilds
ADDED_ITEMS = "added_items"  # data_pack/<node>/added_items/<code>.json: catalogue items a mesh admin named at upload, kept across rebuilds
DOMAIN_OF_LETTER = {"E": "engineering", "O": "operations", "C": "commercial", "R": "research",
                    "F": "corporate", "L": "lessons", "M": "mesh", "T": "talent", "G": "general"}
DOMAIN_TITLES = {"engineering": "engineering knowledge", "operations": "operations knowledge", "commercial": "commercial knowledge",
                 "research": "research and pilot results", "corporate": "corporate functions", "lessons": "lessons learned",
                 "talent": "roles, required skills and expert directory", "mesh": "mesh meta-data", "general": "shared inputs",
                 "courses": "courses"}
# One change of a node's rows and packs at a time in this process. An upload, a removal and a course that is loaded all
# read the keyword index and write it back.
WRITES = threading.RLock()

DEFAULT_PURPOSES = ["problem_solving", "compliance", "bid_support"]


ROLES_ITEM = "T-01"  # the roles of a company. They come from an application, and the node has no sharing rule for a file under it


def domain_of(code: str) -> str:
    if course_items.is_course_item(code):
        return course_items.DOMAIN
    return "talent" if code in ("F-04", ROLES_ITEM) else DOMAIN_OF_LETTER[code[0]]


def _front_matter(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---\n"):
        return {}
    meta, _, _ = text[4:].partition("\n---\n")
    return yaml.safe_load(meta) or {}


def _kind(doc: dict, code: str) -> str:
    tags = {t.lower() for t in doc.get("tags", [])}
    title = doc["title"].lower()
    if "sop" in tags or title.startswith("sop"):
        return "sop"
    if "post-mortem" in tags or "post-mortem" in title:
        return "post_mortem"
    if "rca" in tags or " rca" in title:
        return "rca"
    if "playbook" in title or "checklist" in title or "guide" in title:
        return "playbook"
    if "policy" in tags:
        return "policy"
    if code.startswith("O-05"):
        return "aggregate"
    if "wiki" in tags:
        return "wiki"
    if "legacy" in tags:
        return "note"
    return "report"


def _tag(t: str) -> str:
    return re.sub(r"[^a-z0-9-]+", "-", t.lower()).strip("-")


def _datapoint(node: str, code: str, dp: dict, purposes: list[str]) -> dict:
    out = {"id": f"{node}:{code}", "catalogue_id": code, "title": dp["title"], "sensitivity": dp["sensitivity"],
           "ceiling": dp["ceiling"], "owner_role": dp["owner_role"], "purposes_allowed": purposes}
    for key in ("never_leave", "requires_approval", "upgrade_with_approval", "consent_required", "rule_id", "views", "min_group", "audience"):
        if dp.get(key) not in (None, False):
            out[key] = dp[key]
    if dp.get("blackout"):
        out["blackout"] = "results_calendar"
    return out


def build_node_packs(node: str, annotations: dict) -> dict[str, dict]:
    cfg = yaml.safe_load((KB / f"{node}.yaml").read_text(encoding="utf-8"))
    node_dir = DATA / node
    purposes = annotations["datapoint_purposes"]
    doc_notes = annotations["documents"]
    published = str(annotations.get("published_at", "2026-11-05"))
    packs: dict[str, dict] = {}

    def pack_for(domain: str) -> dict:
        if domain not in packs:
            packs[domain] = {**FORMAT, "pack": {
                "pack_id": f"{node}.{domain}", "scope": "subsidiary", "subsidiary": node, "domain": domain,
                "title": f"{cfg['display']} {DOMAIN_TITLES[domain]}", "owner_role": "Node owner",
                "maturity_level": cfg["level"], "language": "en", "published_at": published, "synthetic": True,
                "index": {"embedding_model": embedding_model_name(), "dimensions": 384, "chunk_chars": 600,
                          "chunk_overlap_chars": 0, "vector_store": "chroma"}},
                "datapoints": [], "documents": []}
        return packs[domain]

    for code, dp in cfg["datapoints"].items():
        pack = pack_for(domain_of(code))
        pack["datapoints"].append(_datapoint(node, code, dp, purposes.get(f"{node}:{code}", list(DEFAULT_PURPOSES))))
        if pack["pack"]["owner_role"] == "Node owner":
            pack["pack"]["owner_role"] = dp["owner_role"]

    for doc in cfg["docs"]:
        code = doc["dp"]
        dp = cfg["datapoints"][code]
        gated = bool(dp.get("requires_approval")) or dp.get("upgrade_with_approval") is not None
        meta = _front_matter(node_dir / "source" / f"{doc['id']}.md")
        doc_id = f"{node}:{doc['id']}"
        item = {"id": doc_id, "datapoint": f"{node}:{code}", "title": doc["title"], "kind": _kind(doc, code),
                "version": str(doc.get("version", meta.get("version", "2026-01"))),
                "tags": list(dict.fromkeys(_tag(t) for t in doc["tags"])),
                "summary": meta.get("approved_summary") or doc["summary"],
                "body_file": f"{'gated' if gated else 'source'}/{doc['id']}.md"}
        if gated:
            item["gated"] = True
        notes = doc_notes.get(doc_id, {})
        if notes.get("concepts"):
            item["concepts"] = list(notes["concepts"])
        if notes.get("topics"):
            item["topics"] = list(notes["topics"])
        if notes.get("skills"):
            item["skills"] = [{"skill": s.split("@")[0], "level": s.split("@")[1]} for s in notes["skills"]]
        if notes.get("supersedes"):
            item["supersedes"] = notes["supersedes"]
        pack_for(domain_of(code))["documents"].append(item)

    for rel in annotations.get("relationships", []):
        if rel["from"].startswith(node + ":"):
            code = rel["from"].split(":", 1)[1].rsplit("-", 1)[0]
            pack_for(domain_of(code)).setdefault("relationships", []).append(rel)

    for topic in annotations.get("topic_entities", {}).get(node, []):
        pack_for(topic["domain"]).setdefault("entities", []).append(topic)

    talent = pack_for("talent")
    expert_skills = annotations.get("expert_skills", {})
    talent["experts"] = []
    for e in cfg["experts"]:
        mapped = expert_skills.get(e["id"])
        if not mapped:
            print(f"note: expert {node}:{e['id']} has no group skill in annotations.yaml, so it is left out of the talent pack "
                  f"(keyword search at the node still finds it)")
            continue
        talent["experts"].append({
            "id": f"{node}:expert/{e['id']}", "role": e["role"],
            "skills": [{"skill": item.split("@")[0], "level": item.split("@")[1]} for item in mapped],
            "keywords": list(dict.fromkeys(e["skills"])), "evidence": [f"{node}:{x}" for x in e["evidence"]],
            "consent": bool(e["consent"]), "private": {"name": e["private_name"]}})

    canaries = cfg.get("canaries", [])
    for domain, pack in packs.items():
        pack_canaries = []
        for c in canaries:
            for doc in cfg["docs"]:
                body = (doc.get("body") or "") + (doc.get("private_body") or "")
                if c in body and domain_of(doc["dp"]) == domain:
                    pack_canaries.append({"value": c, "document": f"{node}:{doc['id']}"})
        if pack_canaries:
            pack["test_fixtures"] = {"canaries": pack_canaries}
    return packs


def _kept(folder: Path, name: str, incoming: dict[str, dict] | None) -> dict | None:
    """The kept import of this name: the incoming one when an import is being checked, else the file."""
    if incoming and name in incoming:
        return incoming[name]
    path = folder / f"{name}.pack.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


def merge_talent_import(node: str, pack: dict, folder: Path | None = None, incoming: dict[str, dict] | None = None) -> dict:
    """A talent pack exported by SkillForge for this subsidiary adds its T-01 datapoint, roles and REQUIRES_SKILL."""
    imported = _kept(folder or TALENT_IMPORT, f"{node}.talent", incoming)
    if imported is None:
        return pack
    known = {d["id"] for d in pack.get("datapoints", [])}
    pack["datapoints"] += [d for d in imported.get("datapoints", []) if d["id"] not in known]
    pack["documents"] += imported.get("documents", [])
    pack.setdefault("entities", []).extend(imported.get("entities", []))
    pack.setdefault("relationships", []).extend(imported.get("relationships", []))
    pack["pack"]["published_at"] = imported["pack"].get("published_at", pack["pack"]["published_at"])
    return pack


_JSON_CACHE: dict[str, tuple[tuple[int, int, int], object]] = {}
_JSON_CACHE_MAX = 5000
_JSON_CACHE_LOCK = threading.Lock()


def cached_json(path: Path):
    """The parsed JSON of a file, read from disk only when the file changed (its change time, size and inode, which an
    atomic replace always changes). Every caller gets its own copy, so a change to the answer never reaches another
    caller. OSError and ValueError as for a plain read. A question reads every upload record and extraction file, and
    this keeps that to one read per changed file."""
    stat = path.stat()
    key, mark = str(path), (stat.st_mtime_ns, stat.st_size, stat.st_ino)
    with _JSON_CACHE_LOCK:
        hit = _JSON_CACHE.get(key)
    if hit is None or hit[0] != mark:
        data = json.loads(path.read_text(encoding="utf-8"))
        with _JSON_CACHE_LOCK:
            if len(_JSON_CACHE) >= _JSON_CACHE_MAX:
                _JSON_CACHE.clear()
            _JSON_CACHE[key] = (mark, data)
    else:
        data = hit[1]
    return copy.deepcopy(data)


def contributions_of(node: str, status: str = "accepted") -> list[dict]:
    """The uploaded documents of a node with this status, oldest first. Each file holds the document fields of the
    pack schema plus ``upload`` (who, when, the file name) and ``status``."""
    folder = DATA / node / CONTRIBUTIONS
    if not folder.is_dir():
        return []
    out = []
    for path in sorted(folder.glob("*.json")):
        try:
            record = cached_json(path)
        except (OSError, ValueError):
            continue
        if record.get("status") == status:
            out.append(record)
    return out


def added_items_of(node: str) -> dict[str, dict]:
    """The catalogue items a mesh admin added to a node at upload: code -> item fields, oldest code first."""
    folder = DATA / node / ADDED_ITEMS
    out: dict[str, dict] = {}
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        try:
            item = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        out[item["code"]] = item
    return out


def merge_contributions(node: str, pack: dict) -> dict:
    """The catalogue items added at upload whose domain is this pack's join its datapoints, then the accepted uploads
    whose datapoint is in this pack join its documents."""
    known = {d["id"] for d in pack.get("datapoints", [])}
    for code, item in added_items_of(node).items():
        if f"{node}:{code}" not in known and domain_of(code) == pack["pack"]["domain"]:
            pack["datapoints"].append(_datapoint(node, code, item, list(DEFAULT_PURPOSES)))
            known.add(f"{node}:{code}")
    have = {d["id"] for d in pack.get("documents", [])}
    for record in contributions_of(node):
        if record["document"]["datapoint"] in known and record["document"]["id"] not in have:
            # One copy of the text: the upload record keeps it, and the pack points to the record.
            doc = {k: v for k, v in record["document"].items() if k != "body"}
            doc["body_file"] = f"{CONTRIBUTIONS}/{doc['id'].split(':', 1)[1]}.json"
            pack["documents"].append(doc)
            have.add(doc["id"])
    return pack


def contribution_rows(node: str, pack: dict) -> list[tuple]:
    """The keyword-index rows of the uploads in this pack, in the shape of index.db: the title for a title-only item,
    the summary for a summary item, chunks of the body for a full-text item, nothing for a live item."""
    dps = {d["id"]: d for d in pack.get("datapoints", [])}
    bodies = {r["document"]["id"]: r["document"].get("body", "") for r in contributions_of(node)}  # the text is read from the record
    ids = set(bodies)
    rows = []
    for doc in pack.get("documents", []):
        if doc["id"] not in ids:
            continue
        dp = dps[doc["datapoint"]]
        ceiling = dp["ceiling"]
        tags = " ".join(doc.get("tags", []))
        version = str(doc.get("version", ""))
        stale = int(version[:4].isdigit() and int(version[:4]) < 2021)
        if dp.get("requires_approval") or ceiling == "MD":
            texts, mode = [(doc["title"], doc["id"])], "MD"
        elif ceiling == "SUM":
            texts, mode = [(doc.get("summary", ""), doc["id"])], "SUM"
        elif ceiling == "RAG":
            texts, mode = [(c, f"{doc['id']}#{i}") for i, c in enumerate(chunk_document(bodies.get(doc["id"]) or doc.get("body", "")))], "RAG"
        else:
            texts, mode = [], "LIVE"
        for text, key in texts:
            rows.append((text, doc["title"], tags, key, dp["catalogue_id"], mode, dp["sensitivity"], version, stale))
    return rows


def chunk_text(body: str, size: int = 600) -> list[str]:
    """Paragraphs, cut at a sentence end when longer than ``size`` characters (the rule of kbgen.py)."""
    out = []
    for para in [p.strip() for p in re.split(r"\n\s*\n", body) if p.strip()]:
        para = " ".join(para.split())
        while len(para) > size:
            cut = para.rfind(". ", 0, size) + 1 or size
            out.append(para[:cut].strip())
            para = para[cut:].strip()
        if para:
            out.append(para)
    return out


_ROW_TITLE = re.compile(r"Sheet: .+ \| Row: \d+")
_FIELD_LINE = re.compile(r"(?!(?:section|chapter|part|appendix)\b)[^:]{1,60}:\s+\S", re.I)


def heading_of(line: str) -> str | None:
    """The words of a line that reads like a heading, None for any other line. The passages and the tags use this one
    rule. A marked heading (#) is one. An unmarked line is none when it reads like a sentence, a list item, a table row
    or a "field: value" line."""
    marked = re.match(r"^\s{0,3}#{1,6}\s+(.+?)(?:\s+#+)?\s*$", line)
    text = (marked.group(1) if marked else line).strip()
    if not 3 <= len(text) <= 100:
        return None
    if marked:
        return text
    if text[-1] in ".?!,;" or " | " in text or text.startswith("|") or text[0].islower() or len(text.split()) > 12:
        return None
    if re.match(r"(?:[-*+\u2022]|\d+[.)])\s+", text) or _FIELD_LINE.match(text):
        return None
    return text


def chunk_document(body: str, size: int = 600) -> list[str]:
    """Split an uploaded document without separating its section headings, lists, or table rows from their context."""
    if size < 1:
        raise ValueError("size must be positive")

    blocks = [block.strip() for block in re.split(r"\n\s*\n", body) if block.strip()]
    lines_by_block = [[line.strip() for line in block.splitlines() if line.strip()] for block in blocks]

    def table_rows(lines: list[str]) -> list[str] | None:
        if len(lines) < 2 or not all(" | " in line or line.startswith("|") for line in lines):
            return None
        divider = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$")
        rows = [line for line in lines if not divider.fullmatch(line)]
        return rows or None

    def list_intro(lines: list[str]) -> str | None:
        if len(lines) != 1 or len(lines[0]) > 120 or not lines[0].endswith(":"):
            return None
        return lines[0]

    def is_list(lines: list[str]) -> bool:
        return len(lines) >= 2 and table_rows(lines) is None and not _ROW_TITLE.fullmatch(lines[0])

    # a slide deck names its slides: only those lines are headings, so every passage of a slide says which slide it is
    deck = bool(blocks) and re.match(r"Slide \d+: ", blocks[0]) is not None

    def is_heading_candidate(lines: list[str]) -> str | None:
        if len(lines) != 1:
            return None
        if deck:
            return lines[0] if re.match(r"Slide \d+: ", lines[0]) and len(lines[0]) <= 100 else None
        return heading_of(lines[0])

    candidates = []
    for index, lines in enumerate(lines_by_block):
        candidate = is_heading_candidate(lines)
        if (candidate and list_intro(lines) and index + 1 < len(lines_by_block)
                and is_list(lines_by_block[index + 1])):
            candidate = None
        candidates.append(candidate)
    headings = candidates

    def heading_prefix(heading: str | None) -> str:
        if not heading:
            return ""
        limit = min(100, max(0, min(size // 4, size - 3)))
        if not limit:
            return ""
        if len(heading) > limit:
            shortened = heading[:limit].rsplit(" ", 1)[0].rstrip()
            heading = (shortened or heading[:limit]).rstrip() + "..."
        return f"{heading}: "

    def split_at_words(text: str, budget: int) -> list[str]:
        # a word longer than a passage (a long link, a line of code) is cut where the passage ends
        words = [word[at:at + budget] for word in text.split() for at in range(0, len(word), budget)]
        chunks: list[str] = []
        current = ""
        for word in words:
            if current and len(current) + 1 + len(word) > budget:
                chunks.append(current)
                current = word
            else:
                current = f"{current} {word}".strip()
        if current:
            chunks.append(current)
        return chunks

    def split_line(text: str, budget: int) -> list[str]:
        if len(text) <= budget:
            return [text]
        sentences = [sentence.strip() for sentence in re.split(r"(?<=[.!?])\s+", text) if sentence.strip()]
        chunks: list[str] = []
        current = ""
        for sentence in sentences:
            pieces = split_at_words(sentence, budget) if len(sentence) > budget else [sentence]
            for piece in pieces:
                if current and len(current) + 1 + len(piece) > budget:
                    chunks.append(current)
                    current = piece
                else:
                    current = f"{current} {piece}".strip()
        if current:
            chunks.append(current)
        return chunks or [text]

    def prose_chunks(text: str, prefix: str) -> list[str]:
        budget = max(1, size - len(prefix))
        return [prefix + piece for piece in split_line(" ".join(text.split()), budget)]

    def list_chunks(lines: list[str], prefix: str, intro: str | None) -> list[str]:
        intro_text = f"{intro}\n" if intro and len(prefix) + len(intro) + 1 < size else ""
        base = prefix + intro_text
        chunks: list[str] = []
        current_lines: list[str] = []

        def render(items: list[str]) -> str:
            return base + "\n".join(items) if base else "\n".join(items)

        for line in lines:
            budget = max(1, size - len(base))
            parts = split_line(line, budget) if len(line) > budget else [line]
            for part in parts:
                candidate = render([*current_lines, part])
                if current_lines and len(candidate) > size:
                    chunks.append(render(current_lines))
                    current_lines = [part]
                else:
                    current_lines.append(part)
        if current_lines:
            chunks.append(render(current_lines))
        return chunks

    def table_chunks(rows: list[str], prefix: str) -> list[str]:
        header = rows[0]
        if len(prefix) + len(header) > size // 2:  # too long to repeat: it is a row like the others
            return list_chunks(rows, prefix, None)
        base = f"{prefix}{header}"
        chunks: list[str] = []
        current = base
        for row in rows[1:]:
            budget = max(1, size - len(f"{prefix}{header}\n"))
            parts = split_line(row, budget) if len(row) > budget else [row]
            for part in parts:
                candidate = f"{current}\n{part}"
                if len(candidate) > size and current != base:
                    chunks.append(current)
                    current = f"{prefix}{header}\n{part}"
                else:
                    current = candidate
        if current:
            chunks.append(current)
        return chunks

    def row_chunks(lines: list[str], prefix: str) -> list[str]:
        """One row of a sheet: one passage, or cut between its cells. Every part names the sheet and row, and the first
        cell, which says which thing the row is about."""
        title, cells = prefix + lines[0], lines[1:]
        subject = cells[0] if len(cells) > 1 and len(cells[0]) <= size // 4 else ""
        again = f"{title}\n{subject}" if subject else title
        chunks: list[str] = []
        current = title
        for piece in (p for cell in cells for p in split_line(cell, max(1, size - len(again) - 1))):
            if current not in (title, again) and len(current) + 1 + len(piece) > size:
                chunks.append(current)
                current = again
            current = f"{current}\n{piece}"
        chunks.append(current)
        return chunks

    out: list[str] = []
    active_heading: str | None = None
    heading_used = False
    consumed_intros: set[int] = set()
    for index, (block, lines) in enumerate(zip(blocks, lines_by_block)):
        if index in consumed_intros:
            continue
        if headings[index]:
            if active_heading and not heading_used:
                out.append(active_heading)
            active_heading = headings[index]
            heading_used = False
            continue

        if deck and re.match(r"Slide \d+: ", lines[0]):  # a slide with too long a title: not under the slide before
            if active_heading and not heading_used:
                out.append(active_heading)
            active_heading = None
        prefix = heading_prefix(active_heading)
        if active_heading:
            heading_used = True
        if _ROW_TITLE.fullmatch(lines[0]):
            out.extend(row_chunks(lines, prefix))
            continue
        rows = table_rows(lines)
        if rows:
            out.extend(table_chunks(rows, prefix))
            continue
        if is_list(lines):
            intro = None
            if index > 0 and index - 1 not in consumed_intros and not headings[index - 1]:
                intro = list_intro(lines_by_block[index - 1])
                if intro:
                    consumed_intros.add(index - 1)
            out.extend(list_chunks(lines, prefix, intro))
            continue

        if index + 1 < len(blocks) and is_list(lines_by_block[index + 1]) and list_intro(lines):
            continue
        out.extend(prose_chunks(block, prefix))

    if active_heading and not heading_used:
        out.append(active_heading)
    return out


def write_index_rows(node: str, pack: dict) -> int:
    """Replace the index.db rows of the uploads in this pack with rows built now. Returns the number of rows written."""
    rows = contribution_rows(node, pack)
    domain = pack["pack"]["domain"]  # only the uploads of this pack: the rows of uploads in the node's other packs stay
    ids = {r["document"]["id"] for status in ("accepted", "rejected", "removed") for r in contributions_of(node, status)
           if domain_of(r["document"]["datapoint"].split(":", 1)[1]) == domain}
    con = sqlite3.connect(DATA / node / "index.db")
    try:
        for doc_id in ids:
            con.execute("DELETE FROM idx WHERE doc_id = ? OR doc_id LIKE ?", (doc_id, doc_id + "#%"))
        con.executemany("INSERT INTO idx VALUES (?,?,?,?,?,?,?,?,?)", rows)
        con.commit()
    finally:
        con.close()
    return len(rows)


def sync_index_scope(index_path: Path, documents: dict[str, dict], datapoint_domain: dict[str, str],
                     superseded_by: dict[str, str]) -> bool:
    """Align the index scope tables with the current document, datapoint, and revision metadata."""
    if not index_path.is_file():
        return False

    read_only_uri = index_path.resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(read_only_uri, uri=True)
    try:
        tables = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        rows = connection.execute("SELECT doc_id, dp FROM idx").fetchall()
        scope_rows = []
        topic_rows = set()
        for row_key, datapoint in rows:
            row_key = str(row_key)
            document_id = row_key.split("#", 1)[0]
            document = documents.get(document_id, {})
            scope_rows.append((
                row_key,
                datapoint_domain.get(datapoint),
                int(document_id not in superseded_by),
            ))
            topic_rows.update((row_key, topic_id) for topic_id in document.get("topics", []))

        if {"idx_scope", "idx_scope_topics"} <= tables:
            stored_scope = connection.execute(
                "SELECT doc_id, domain, is_current FROM idx_scope").fetchall()
            stored_topics = connection.execute(
                "SELECT doc_id, topic_id FROM idx_scope_topics").fetchall()
            if sorted(stored_scope) == sorted(scope_rows) and set(stored_topics) == topic_rows:
                return False
    finally:
        connection.close()

    connection = sqlite3.connect(index_path)
    try:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS idx_scope (doc_id TEXT PRIMARY KEY, domain TEXT, is_current INTEGER NOT NULL)"
        )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS idx_scope_topics (doc_id TEXT NOT NULL, topic_id TEXT NOT NULL, "
            "PRIMARY KEY (doc_id, topic_id))"
        )
        connection.execute("CREATE INDEX IF NOT EXISTS idx_scope_topics_topic ON idx_scope_topics(topic_id, doc_id)")
        connection.execute("DELETE FROM idx_scope")
        connection.execute("DELETE FROM idx_scope_topics")
        connection.executemany("INSERT INTO idx_scope VALUES (?,?,?)", scope_rows)
        connection.executemany("INSERT INTO idx_scope_topics VALUES (?,?)", sorted(topic_rows))
        connection.commit()
    finally:
        connection.close()
    return True


def _scope_metadata(packs: list[dict]) -> tuple[dict[str, dict], dict[str, str], dict[str, str]]:
    documents: dict[str, dict] = {}
    datapoint_domain: dict[str, str] = {}
    superseded_by: dict[str, str] = {}
    for pack in packs:
        domain = pack["pack"]["domain"]
        for datapoint in pack.get("datapoints", []):
            datapoint_domain[datapoint["catalogue_id"]] = domain
        for document in pack.get("documents", []):
            documents[document["id"]] = document
            if document.get("supersedes"):
                superseded_by[document["supersedes"]] = document["id"]
    return documents, datapoint_domain, superseded_by


def _node_packs_with_update(node: str, updated_pack: dict) -> list[dict]:
    """Read sibling packs from disk while using the in-memory pack being rebuilt."""
    packs = [updated_pack]
    domain = updated_pack["pack"]["domain"]
    for path in sorted((DATA / node / "packs").glob("*/pack.json")):
        if path.parent.name != domain:
            packs.append(json.loads(path.read_text(encoding="utf-8")))
    return packs


def rebuild_domain_pack(node: str, domain: str, build_vectors: bool = True) -> dict:
    """Rebuild one pack of a node from the knowledge file, the kept talent import and the accepted uploads, after an
    upload. The new pack becomes visible only after its keyword rows and vectors are rebuilt. Nothing is written when
    a check fails."""
    annotations = yaml.safe_load((KB / "annotations.yaml").read_text(encoding="utf-8"))
    built = build_node_packs(node, annotations)
    if domain not in built:
        raise PackCheckFailed(f"{node} has no {domain} pack")
    pack = built[domain]
    if domain == "talent":
        pack = merge_talent_import(node, pack)
    pack = merge_contributions(node, pack)
    others = []
    for path in sorted(DATA.glob("*/packs/*/pack.json")):
        if path.parent.parent.parent.name == node and path.parent.name == domain:
            continue
        others.append((path.name, json.loads(path.read_text(encoding="utf-8"))))
    report = validate_packs([(f"{node}.{domain}.pack.json", pack)] + others + load_group_packs(), strict=True)
    if report.errors:
        raise PackCheckFailed("Pack validation failed: " + " | ".join(report.errors[:5]))
    if build_vectors and not embedder.available():
        raise PackCheckFailed("The embedding model is missing, so the vector index cannot be built.")

    out_dir = DATA / node / "packs" / domain
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = out_dir / ".pack.json.tmp"
    vectors = None
    try:
        tmp.write_text(json.dumps(pack, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        rows = write_index_rows(node, pack)
        node_packs = _node_packs_with_update(node, pack)
        documents, datapoint_domain, superseded_by = _scope_metadata(node_packs)
        sync_index_scope(DATA / node / "index.db", documents, datapoint_domain, superseded_by)

        if build_vectors:
            chunk_rows = []
            for text, title, doc_id, dp, mode, sens, version, stale in index_rows(node):
                if mode == "LIVE" or domain_of(dp) != domain:
                    continue
                document = documents.get(doc_id.split("#", 1)[0], {})
                chunk_rows.append(ChunkRow(
                    doc_id, dp, mode, sens, str(version), int(stale), text or "", title or "",
                    tuple(document.get("topics", [])), document.get("id") not in superseded_by,
                ))
            vectors = VectorIndex(out_dir / "build").build(
                chunk_rows, pack_embedding_model=pack["pack"]["index"].get("embedding_model") or embedding_model_name()
            )
        os.replace(tmp, out_dir / "pack.json")
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return {"pack_id": pack["pack"]["pack_id"], "documents": len(pack["documents"]), "index_rows": rows, "vectors": vectors}


def load_group_packs(folder: Path | None = None, incoming: dict[str, dict] | None = None) -> list[tuple[str, dict]]:
    """The group packs: the mesh's own and the group packs applications sent, with ``incoming`` in place of the kept
    file of the same name while an import is checked."""
    talent = folder or TALENT_IMPORT
    out = [(p.name, json.loads(p.read_text(encoding="utf-8"))) for p in sorted(GROUP.glob("*.pack.json"))]
    names = {p.name[: -len(".pack.json")] for p in talent.glob("group.*.pack.json")} if talent.is_dir() else set()
    names |= {name for name in (incoming or {}) if name.startswith("group.")}
    for name in sorted(names):
        pack = _kept(talent, name, incoming)
        if pack is not None:
            out.append((f"{name}.pack.json", pack))
    return out


def index_rows(node: str) -> list[tuple]:
    con = sqlite3.connect(DATA / node / "index.db")
    try:
        return con.execute("SELECT text, title, doc_id, dp, mode, sens, version, stale FROM idx").fetchall()
    finally:
        con.close()


def plan_talent_packs(nodes: list[str], talent_folder: Path | None = None, incoming: dict[str, dict] | None = None):
    """The talent pack of each node in ``nodes`` rebuilt from the kept talent imports, with ``incoming`` (kept name to
    pack) in place of the kept files of the same name, and the strict check of these packs together with every other
    pack on disk and the group packs, as build_all checks them. Writes nothing. The import tool runs this before it
    writes, so a pack is refused with the real reason instead of failing at the rebuild."""
    folder = talent_folder or TALENT_IMPORT
    annotations = yaml.safe_load((KB / "annotations.yaml").read_text(encoding="utf-8"))
    built: dict[str, dict] = {}
    for node in nodes:
        packs = build_node_packs(node, annotations)
        if "talent" in packs:
            built[f"{node}.talent"] = merge_talent_import(node, packs["talent"], folder, incoming)
    group = load_group_packs(folder, incoming)
    built.update(course_packs(group))  # a course follows the skills and concepts of the group, it never holds up a change of them
    on_disk = []
    for path in sorted(DATA.glob("*/packs/*/pack.json")):
        pack = json.loads(path.read_text(encoding="utf-8"))
        if pack["pack"]["pack_id"] not in built:
            on_disk.append((f"{pack['pack']['pack_id']}.pack.json", pack))
    named = [(f"{pid}.pack.json", p) for pid, p in built.items()] + on_disk + group
    return built, validate_packs(named, strict=True)


def course_packs(group: list[tuple[str, dict]]) -> dict[str, dict]:
    """The course pack of every node that keeps courses, made from its course files with the skills and concepts of these
    group packs."""
    from knowledge import courses
    words = courses.vocabulary(group)
    made = {f"{node}.{course_items.DOMAIN}": courses.node_pack(node, [r["pack"] for r in courses.records(node).values()], words) for node in node_ids()}
    return {pid: pack for pid, pack in made.items() if pack is not None}


def rebuild_talent_packs(nodes: list[str], talent_folder: Path | None = None) -> list[str]:
    """Rebuild only the talent pack of each node in ``nodes`` from the kept talent imports, after an application sent
    new packs through the import tool. The packs are checked as plan_talent_packs checks them, and nothing is written
    when a check fails. The nodes read their pack files again when the files change (mcp_nodes/server.py), so no node
    restarts. The vector stores are not rebuilt: a talent import carries role profiles, not indexed text."""
    built, report = plan_talent_packs(nodes, talent_folder)
    if report.errors:
        raise PackCheckFailed("Pack validation failed: " + " | ".join(report.errors[:5]))
    for pid, pack in built.items():
        node, domain = pid.split(".")
        out_dir = DATA / node / "packs" / domain
        out_dir.mkdir(parents=True, exist_ok=True)
        tmp = out_dir / ".pack.json.tmp"  # written beside the pack and renamed: a node reads the old file or the new one
        tmp.write_text(json.dumps(pack, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, out_dir / "pack.json")
    return sorted(built)


def build_all(build_vectors: bool = True) -> dict:
    annotations = yaml.safe_load((KB / "annotations.yaml").read_text(encoding="utf-8"))
    all_packs: dict[str, dict] = {}
    for node in node_ids():
        for domain, pack in build_node_packs(node, annotations).items():
            if domain == "talent":
                pack = merge_talent_import(node, pack)
            pack = merge_contributions(node, pack)
            all_packs[pack["pack"]["pack_id"]] = pack
    from knowledge import courses
    group = load_group_packs()
    all_packs.update(course_packs(group))
    named = [(f"{pid}.pack.json", p) for pid, p in all_packs.items()] + group
    report = validate_packs(named, strict=True)
    if report.errors:
        raise SystemExit("Pack validation failed:\n" + "\n".join(report.errors))
    if build_vectors and not embedder.available():
        raise SystemExit("The embedding model is missing, so the vector indexes cannot be built.")

    summary = {"packs": len(all_packs), "warnings": len(report.warnings), "vectors": {}}
    for pid, pack in all_packs.items():
        node, domain = pid.split(".")
        out_dir = DATA / node / "packs" / domain
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "pack.json").write_text(json.dumps(pack, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    for node in node_ids():
        node_packs = [pack for pid, pack in all_packs.items() if pid.startswith(node + ".")]
        for pack in node_packs:
            write_index_rows(node, pack)
        documents, datapoint_domain, superseded_by = _scope_metadata(node_packs)
        sync_index_scope(DATA / node / "index.db", documents, datapoint_domain, superseded_by)

    if build_vectors:
        for node in node_ids():
            cfg = yaml.safe_load((KB / f"{node}.yaml").read_text(encoding="utf-8"))
            canaries = cfg.get("canaries", [])
            documents = {
                doc["id"]: doc
                for pid, pack in all_packs.items() if pid.startswith(node + ".")
                for doc in pack.get("documents", [])
            }
            superseded = {doc["supersedes"] for doc in documents.values() if doc.get("supersedes")}
            by_domain: dict[str, list[ChunkRow]] = {}
            for text, title, doc_id, dp, mode, sens, version, stale in index_rows(node):
                if mode == "LIVE":
                    continue
                document = documents.get(doc_id.split("#", 1)[0], {})
                by_domain.setdefault(domain_of(dp), []).append(
                    ChunkRow(
                        doc_id, dp, mode, sens, str(version), int(stale), text or "", title or "",
                        tuple(document.get("topics", [])), document.get("id") not in superseded,
                    ))
            for domain in {pid.split(".")[1] for pid in all_packs if pid.startswith(node + ".")} - {course_items.DOMAIN}:
                index = VectorIndex(DATA / node / "packs" / domain / "build")
                summary["vectors"][f"{node}.{domain}"] = index.build(by_domain.get(domain, []))
                stored = index.all_text()
                leaked = [c for c in canaries if c in stored]
                if leaked:
                    raise SystemExit(f"Canary leaked into the Chroma store of {node}.{domain}: {leaked}")
            loaded = courses.sync(node)
            if loaded:
                summary["vectors"][f"{node}.{course_items.DOMAIN}"] = sum(c["new"] + c["kept"] for c in loaded.values())
    return summary


if __name__ == "__main__":
    result = build_all(build_vectors="--no-vectors" not in sys.argv)
    print(json.dumps(result, indent=2))
