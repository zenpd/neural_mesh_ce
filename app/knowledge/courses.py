"""The courses an application sends (Test Maker): one file for each course at the node of its company, and what is made
from these files.

``data_pack/<node>/courses/<number>.json`` is the only source. Everything else is made from it, now or again at any time:

- the pack ``<node>.courses``: the courses, their sessions and documents with their connections. Names only.
- the passages of the full text of decks and labs, in ``packs/courses/build``: a keyword index (passages.db) and a vector
  store. They are searched and never handed out. They stand apart from the index of the node, so no other search of the
  node can meet them.
- ``packs/courses/build/loaded.json``: the fingerprint of each course that is completely in place. It is written last,
  so a load that broke off is never taken for a finished one.

The central graph gets a course as it gets a document, through the export of the node. A course is compared by its
content, a document by its passages, and only a passage with a new text gets a new vector.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, ValidationError

from knowledge import course_items, embedder, packgen
from knowledge.names import norm_tokens
from knowledge.validator import SCHEMA_PATH, PackCheckFailed, validate_packs
from knowledge.vector_index import ChunkRow, VectorIndex
from shared import registry

FOLDER = "courses"
LOADED = "loaded.json"
PASSAGES = "passages.db"
OWNER = "Course instructor"
PASSAGE_CHARS = 600
MIN_SUMMARY = 20  # characters the summary of a document has at least in a pack
# The limits of one course. A larger one is refused with the number.
MAX_PACK_BYTES = 2_000_000
MAX_SESSIONS = 60
MAX_DOCUMENTS = 300
MAX_BODY_CHARS = 200_000
MAX_SUMMARY_CHARS = 4_000
MAX_NAME_CHARS = 80  # a longer first line of a slide is not taken for its name
# What a course pack may say. A field outside these lists is refused, so nothing about a person gets in by accident.
HEADER_FIELDS = ("pack_id", "scope", "subsidiary", "domain", "title", "maturity_level", "language", "published_at", "synthetic")
DOCUMENT_FIELDS = ("id", "datapoint", "part_of", "title", "kind", "version", "language", "summary", "skills", "body")
KIND_WORDS = {"study_material": "deck", "lab": "lab"}
_SLIDE = re.compile(r"Slide[ \t]+\d+[ \t]*(?::[ \t]*(?P<title>[^\n]*))?(?:\n(?P<lines>.*))?\Z", re.DOTALL)


# ── the course files ────────────────────────────────────────────────────────
def file_of(node: str, number: int) -> Path:
    return packgen.DATA / node / FOLDER / f"{number}.json"


def records(node: str) -> dict[int, dict[str, Any]]:
    """The course files of a node by the number of the course. Each holds the pack as it was sent, with who sent it."""
    folder = packgen.DATA / node / FOLDER
    out: dict[int, dict[str, Any]] = {}
    for path in folder.glob("*.json") if folder.is_dir() else []:
        if path.stem.isdigit():
            out[int(path.stem)] = json.loads(path.read_text(encoding="utf-8"))
    return dict(sorted(out.items()))


def is_synthetic(node: str, number: int) -> bool:
    """Whether the course was sent as invented. One without the mark, or that cannot be read, counts as real."""
    try:
        return json.loads(file_of(node, number).read_text(encoding="utf-8")).get("synthetic") is True
    except (OSError, ValueError, AttributeError):
        return False


def _pack_dir(node: str) -> Path:
    return packgen.DATA / node / "packs" / course_items.DOMAIN


def loaded(node: str) -> dict[int, str]:
    """The fingerprint of each course that is completely in place, by its number."""
    try:
        found = json.loads((_pack_dir(node) / "build" / LOADED).read_text(encoding="utf-8"))
        return {int(k): str(v) for k, v in found.items()}
    except (OSError, ValueError, AttributeError):
        return {}


def _write(path: Path, value: Any) -> None:
    """Written beside the file and renamed, so a reader sees the old content or the new one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def content_hash(pack: dict[str, Any]) -> str:
    """The fingerprint of what a course says. The dates of the pack and of its documents do not count, nor does the
    order in which the entries are listed."""
    def plain(items: list[dict], *without: str) -> list[dict]:
        return sorted(({k: v for k, v in item.items() if k not in without} for item in items), key=lambda x: str(x.get("id")))
    body = {"pack": {k: v for k, v in pack["pack"].items() if k != "published_at"},
            "entities": plain(pack.get("entities") or []), "documents": plain(pack.get("documents") or [], "version")}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()


# ── checks of one course ────────────────────────────────────────────────────
@lru_cache(maxsize=1)
def sent_schema() -> dict[str, Any]:
    """The JSON schema of one course pack as an application sends it: every field that may be there, with its type and
    its limit. Made from the schema of the knowledge pack, so both say the same about a field they share."""
    defs = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))["$defs"]
    header, document = defs["pack"]["properties"], defs["document"]["properties"]
    entity = defs["entity"]
    closed = lambda required, fields: {"type": "object", "additionalProperties": False, "required": required, "properties": fields}  # noqa: E731
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema", "title": "RPG NeuralMesh course pack",
        "description": "One published course of one company: the course, its sessions and its decks and labs. Order, membership and "
                       "subjects are fields. NeuralMesh makes the connections from them.",
        **closed(["format", "format_version", "pack", "entities", "documents"], {
            "format": {"const": "neuralmesh.knowledge-pack"}, "format_version": {"type": "string", "pattern": "^1\\.[0-9]+$"},
            "pack": closed(["pack_id", "title", "published_at"], {k: header[k] for k in HEADER_FIELDS}),
            "entities": {"type": "array", "minItems": 2, "maxItems": MAX_SESSIONS + 1, "items": {
                **closed(["id", "type", "label", "properties"], {
                    "id": entity["properties"]["id"], "type": {"enum": ["Course", "Session"]}, "label": entity["properties"]["label"],
                    "properties": {"type": "object"}}), "allOf": entity["allOf"]}},
            "documents": {"type": "array", "maxItems": MAX_DOCUMENTS, "items": closed(
                ["id", "datapoint", "part_of", "title", "kind"], {
                    **{k: document[k] for k in DOCUMENT_FIELDS}, "kind": {"enum": list(KIND_WORDS)},
                    "summary": {"type": "string", "maxLength": MAX_SUMMARY_CHARS, "description": "The only text that may leave the node. "
                                "Without it NeuralMesh takes the names of the slides, and the title of a lab."},
                    "body": {"type": "string", "maxLength": MAX_BODY_CHARS, "description": "A deck: one block for each slide, \"Slide 3: Size\" "
                             "and its lines, with an empty line between slides. A lab: the task and the steps. Searched at the node, never "
                             "handed out."}})}}),
        "$defs": {k: defs[k] for k in ("id", "date", "level", "domain_id", "subsidiary_id", "course_properties", "session_properties")}}


def _in_words(pack: dict[str, Any], error: ValidationError) -> str:
    """One broken rule of the schema with the entry it is about, without repeating a long text."""
    path = list(error.absolute_path)
    entry = pack[path[0]][path[1]] if len(path) > 1 and path[0] in ("entities", "documents") else None
    name = str(entry.get("id") or f"{path[0]} {path[1] + 1}") if isinstance(entry, dict) else path[0] if path else "the pack"
    where = ".".join(str(p) for p in (path[2:] if entry is not None else path[1:]))
    if error.validator in ("maxLength", "maxItems"):
        what = "characters" if error.validator == "maxLength" else "entries"
        said = f"has {len(error.instance):,} {what}, and at most {error.validator_value:,} are taken"
    elif error.validator == "minItems" and path == ["entities"]:
        said = "a course needs an entry for itself and at least one session"
    else:
        said = error.message if len(error.message) <= 240 else f"breaks the rule {error.validator}"
    return f"{name}: {f'{where} ' if where else ''}{said}"


def too_large(pack: dict[str, Any]) -> str | None:
    """Said before anything else reads the texts of a pack."""
    size = len(json.dumps(pack, ensure_ascii=False).encode("utf-8"))
    return f"the pack has {size:,} bytes, and a course has at most {MAX_PACK_BYTES:,}" if size > MAX_PACK_BYTES else None


def problems(pack: dict[str, Any], node: str, number: int) -> list[str]:
    """Why this pack is not the pack of course ``number`` of ``node``, in words for the sender. Empty when it is fine."""
    large = too_large(pack)
    if large:
        return [large]
    broken = sorted(Draft202012Validator(sent_schema()).iter_errors(pack), key=lambda e: [str(p) for p in e.absolute_path])
    if broken:
        return [_in_words(pack, e) for e in broken[:10]]
    entities, documents = pack["entities"], pack["documents"]
    course = course_items.course_id(node, number)
    found = [e for e in entities if e["type"] == "Course"]
    sessions = [e for e in entities if e["type"] == "Session"]
    if [e["id"] for e in found] != [course]:
        return [f"a course pack holds one course with the id {course}, and this one holds {', '.join(e['id'] for e in found) or 'none'}"]
    out: list[str] = []
    seen: set[str] = set()
    for entry in [*sessions, *documents]:
        eid = entry["id"]
        if course_items.course_of(eid) != course or eid == course:
            out.append(f"{eid} is not an entry of {course}. Its id is {course}-item-<number of the entry in the course plan>")
        if eid in seen:
            out.append(f"{eid} is given twice")
        seen.add(eid)
    out += [f"{s['id']} names the course {s['properties']['course']}, not {course}" for s in sessions if s["properties"]["course"] != course]
    places = sorted(s["properties"]["position"] for s in sessions)
    if places != list(range(1, len(sessions) + 1)):
        out.append(f"the positions of the sessions run from 1 to {len(sessions)} without a gap, and these are {', '.join(map(str, places))}")
    homes = {course, *(s["id"] for s in sessions)}
    out += [f"{d['id']} belongs to {d['part_of']}, which is not a session of this course and not the course itself"
            for d in documents if d["part_of"] not in homes]
    out += [f"{d['id']} names {s['skill']}, which is not the id of a skill" for d in documents for s in d.get("skills") or [] if not s["skill"].startswith("skill:")]
    items = {e["properties"]["datapoint"] for e in entities} | {d["datapoint"] for d in documents}
    allowed = {f"{node}:{code}" for code in course_items.items()}
    if len(items) != 1 or not items <= allowed:
        out.append(f"every entry of a course names the same catalogue item, {' or '.join(sorted(allowed))}, "
                   f"and this pack names {', '.join(sorted(items))}")
    return out[:10]


# ── the pack of the node ────────────────────────────────────────────────────
@dataclass(frozen=True)
class Vocabulary:
    """What the group packs define: the skills a document may explain, and the concepts by their names."""
    skills: frozenset[str]
    concepts: dict[tuple[str, ...], str]

    def concept(self, name: str) -> str | None:
        return self.concepts.get(tuple(norm_tokens(name)))


def vocabulary(group_packs: list[tuple[str, dict]] | None = None) -> Vocabulary:
    skills: set[str] = set()
    concepts: dict[tuple[str, ...], str] = {}
    for _, pack in packgen.load_group_packs() if group_packs is None else group_packs:
        for e in pack.get("entities", []):
            if e["type"] == "Skill":
                skills.update([e["id"], *(e.get("replaces") or [])])
            elif e["type"] == "Concept":
                for name in [e["label"], *(e.get("aliases") or [])]:
                    if norm_tokens(name):
                        concepts.setdefault(tuple(norm_tokens(name)), e["id"])
    return Vocabulary(frozenset(skills), concepts)


def unknown_skills(pack: dict[str, Any], words: Vocabulary) -> list[str]:
    """The skills a course names that no group pack defines. The course is taken without these links, and gets them as
    soon as the skill is there."""
    return sorted({s["skill"] for d in pack.get("documents") or [] for s in d.get("skills") or []} - words.skills)


def topic_id(node: str, name: str) -> str:
    """The id of a subject that courses of this company teach. It stands apart from the topics people wrote for the search."""
    spelled = name.lower().replace("+", " plus ").replace("#", " sharp ").replace("&", " and ")
    slug = "-".join(re.findall(r"[a-z0-9]+", spelled)) or f"name-{hashlib.sha256(name.encode('utf-8')).hexdigest()[:8]}"
    return f"{node}:topic/{FOLDER}/{slug}"


def node_pack(node: str, sent: list[dict[str, Any]], words: Vocabulary) -> dict[str, Any] | None:
    """The pack ``<node>.courses`` from the packs of the courses, None without a course. The connections are made here
    from the fields of the entries, so they cannot say something else than the course does."""
    if not sent:
        return None
    entities: list[dict] = []
    documents: list[dict] = []
    links: list[dict] = []
    topics: dict[str, dict] = {}
    used: set[str] = set()
    for pack in sent:
        made = {"method": "imported", "by_role": OWNER, "created_at": pack["pack"]["published_at"]}

        def link(kind: str, a: str, b: str) -> None:
            links.append({"id": f"rel:{node}.{course_items.DOMAIN}/{kind}/{a.split(':', 1)[1]}", "type": kind, "from": a, "to": b,
                          "status": "approved", "provenance": made})

        course, sessions = _parts_of(pack)
        item = course["properties"]["datapoint"]
        used.add(item.split(":", 1)[1])
        for before, entry in zip([None, course, *sessions], [course, *sessions]):
            entities.append({**entry, "domain": course_items.DOMAIN, "subsidiary": node})
            if entry is course:
                continue
            link("PART_OF_COURSE", entry["id"], course["id"])
            if before is not course:
                link("COMES_AFTER", entry["id"], before["id"])
            names = entry["properties"].get("teaches") or []
            if names:
                subject = words.concept(names[0])
                if subject is None:
                    subject = topic_id(node, names[0])
                    topic = topics.setdefault(subject, {"id": subject, "type": "Topic", "label": names[0], "domain": course_items.DOMAIN,
                                                        "subsidiary": node, "properties": {"datapoint": item}})
                    if course_items.items()[item.split(":", 1)[1]]["audience"] == "group":  # one shared course opens its subject
                        topic["properties"]["datapoint"] = item
                link("TEACHES", entry["id"], subject)
        for d in pack.get("documents") or []:
            documents.append(_document(pack, course, d, words))
            link("USED_IN", d["id"], d["part_of"])
    rules = course_items.items()
    here = registry.node(node)
    return {
        "format": "neuralmesh.knowledge-pack", "format_version": "1.1",
        "pack": {"pack_id": f"{node}.{course_items.DOMAIN}", "scope": "subsidiary", "subsidiary": node, "domain": course_items.DOMAIN,
                 "title": f"{here.display} {packgen.DOMAIN_TITLES[course_items.DOMAIN]}", "owner_role": OWNER, "maturity_level": here.level,
                 "language": "en", "published_at": max(p["pack"]["published_at"] for p in sent),
                 "synthetic": all(p["pack"].get("synthetic") is True for p in sent),
                 "index": {"embedding_model": registry.embedding_model_name(), "dimensions": embedder.DIMENSIONS,
                           "chunk_chars": PASSAGE_CHARS, "chunk_overlap_chars": 0, "vector_store": "chroma"}},
        "datapoints": [{"id": f"{node}:{code}", "catalogue_id": code, **rules[code]} for code in sorted(used)],
        "documents": documents, "entities": [*entities, *(topics[t] for t in sorted(topics))], "relationships": links}


def _parts_of(pack: dict[str, Any]) -> tuple[dict, list[dict]]:
    """The course and its sessions in their order."""
    course = next(e for e in pack["entities"] if e["type"] == "Course")
    return course, sorted((e for e in pack["entities"] if e["type"] == "Session"), key=lambda s: s["properties"]["position"])


def _document(pack: dict[str, Any], course: dict, d: dict, words: Vocabulary) -> dict[str, Any]:
    out = {"id": d["id"], "datapoint": d["datapoint"], "part_of": d["part_of"], "title": d["title"], "kind": d["kind"],
           "version": d.get("version") or pack["pack"]["published_at"], "tags": [KIND_WORDS[d["kind"]]],
           "summary": summary_of(d, course["label"])}
    skills = [s for s in d.get("skills") or [] if s["skill"] in words.skills]
    if skills:
        out["skills"] = skills
    if d.get("body"):
        out["body_file"] = f"{FOLDER}/{course_items.numbers(course['id'])[0]}.json"  # one copy of the text: the course file keeps it
    return out


def summary_of(d: dict[str, Any], course: str) -> str:
    """The only text of a deck or a lab that may leave the node: the summary the sender released, or else what is a name
    without doubt, the names of the slides or the title. A line longer than a name is text and is left out."""
    text = " ".join((d.get("summary") or "").split())
    if not text and d["kind"] != "lab":
        slides = [m["title"].strip() for m in map(_SLIDE.match, _blocks(d.get("body") or "")) if m and 0 < len((m["title"] or "").strip()) <= MAX_NAME_CHARS]
        text = f"Slides: {', '.join(slides)}."[:MAX_SUMMARY_CHARS] if slides else ""
    if len(text) < MIN_SUMMARY:
        text = f"{text} {KIND_WORDS[d['kind']].capitalize()} \"{d['title']}\" of the course \"{course}\".".strip()
    return text


# ── the passages that are searched ──────────────────────────────────────────
def _blocks(body: str) -> list[str]:
    return [b.strip() for b in re.split(r"\n[ \t]*\n", body) if b.strip()]


def passages(body: str) -> list[str]:
    """The text in passages of at most 600 characters. A block that starts with "Slide 3: Size" is one passage, and a
    longer one is cut at sentence ends with the name of the slide in front of every piece. Text without such blocks is
    joined, because a deck read line by line would else give scraps of a few words."""
    out: list[str] = []
    loose = ""
    for block in _blocks(body):
        slide = _SLIDE.match(block)
        if slide is None:
            for piece in packgen.chunk_text(block, PASSAGE_CHARS):
                if loose and len(loose) + 1 + len(piece) > PASSAGE_CHARS:
                    out.append(loose)
                    loose = ""
                loose = f"{loose} {piece}".strip()
            continue
        if loose:
            out.append(loose)
            loose = ""
        title, lines = " ".join((slide["title"] or "").split())[:200], " ".join((slide["lines"] or "").split())
        head = f"{title}. " if title else ""
        out += [f"{head}{piece}" for piece in packgen.chunk_text(lines, PASSAGE_CHARS - len(head))] or ([title] if title else [])
    return out + ([loose] if loose else [])


def rows_of(pack: dict[str, Any]) -> list[ChunkRow]:
    """What the search of the node reads of a course: every passage of its decks and labs with its place in front, and
    one entry for each session with its search names. The key of a passage carries the fingerprint of its text, so a slide
    that moves within its deck keeps its vector."""
    course, sessions = _parts_of(pack)
    item = course["properties"]["datapoint"].split(":", 1)[1]
    sensitivity = course_items.items()[item]["sensitivity"]
    names = {course["id"]: "", **{s["id"]: s["label"] for s in sessions}}
    rows: dict[str, ChunkRow] = {}

    def add(entry: str, place: str, text: str) -> None:
        key = f"{entry}#{hashlib.sha256(f'{place}{chr(10)}{text}'.encode('utf-8')).hexdigest()[:12]}"
        rows[key] = ChunkRow(key, item, course_items.FIND, sensitivity, "", 0, text, place, course=course["id"])

    for s in sessions:
        teaches = ", ".join(s["properties"].get("teaches") or [])
        add(s["id"], f"{course['label']} > {s['label']}", f"{s['label']}." + (f" Teaches: {teaches}." if teaches else ""))
    for d in pack.get("documents") or []:
        session = names[d["part_of"]]
        place = " > ".join(dict.fromkeys(x for x in (course["label"], session, d["title"]) if x))
        for text in passages(d.get("body") or "") or [d["title"]]:
            add(d["id"], place, text)
    return list(rows.values())


# ── putting it in place ─────────────────────────────────────────────────────
def put(node: str, number: int, record: dict[str, Any]) -> dict[str, int]:
    """Keep the course file and bring pack, keyword rows and vectors in line with it. Returns how many passages are new,
    kept and removed. When anything fails, the file of before is back and the rest is made from it again."""
    return _change(node, number, record)


def drop(node: str, number: int) -> bool:
    """Take a course out: its file, its rows, its vectors and its place in the pack. False when it was not here."""
    here = file_of(node, number).is_file() or number in loaded(node)
    if here:
        _change(node, number, None)
    return here


def _change(node: str, number: int, record: dict[str, Any] | None) -> dict[str, int]:
    with packgen.WRITES:
        path = file_of(node, number)
        before = path.read_bytes() if path.is_file() else None
        try:
            if record is None:
                path.unlink(missing_ok=True)
            else:
                _write(path, record)
            return sync(node, {number})[number]
        except BaseException:
            if before is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(before)
            sync(node, {number})
            raise


def sync(node: str, changed: set[int] | None = None) -> dict[int, dict[str, int]]:
    """Make the pack, the rows and the vectors of the courses in ``changed`` from their files, or of all courses. What is
    in place already stays, so running it again changes nothing. The pack and the list of loaded courses come last."""
    with packgen.WRITES:
        kept = {number: record["pack"] for number, record in records(node).items()}
        index = VectorIndex(_pack_dir(node) / "build")
        if changed is None:
            changed = set(kept) | set(loaded(node)) | {n[0] for n in map(course_items.numbers, index.courses()) if n}
        pack = node_pack(node, list(kept.values()), vocabulary())
        if pack is None and not changed:  # a company without a course, now and before
            (_pack_dir(node) / "pack.json").unlink(missing_ok=True)
            return {}
        if pack is not None:
            _check(node, pack)
            if not embedder.available():
                raise PackCheckFailed("The embedding model is missing, so the vector index cannot be built.")
        done = {n: h for n, h in loaded(node).items() if n not in changed}
        if set(done) != set(loaded(node)):
            _write(index.build_dir / LOADED, {str(n): h for n, h in done.items()})  # not finished until the end of this function
        rows = {number: rows_of(kept[number]) if number in kept else [] for number in sorted(changed)}
        counts = {number: index.update(rows[number], course_items.course_id(node, number)) for number in rows}
        _write_rows(index.build_dir / PASSAGES, node, rows)
        if pack is None:  # the last course left: the node has no course pack any more
            (_pack_dir(node) / "pack.json").unlink(missing_ok=True)
            index.remove()
            if not any(_pack_dir(node).iterdir()):
                _pack_dir(node).rmdir()
            return counts
        _write(_pack_dir(node) / "pack.json", pack)
        _write(index.build_dir / LOADED, {str(n): h for n, h in sorted((done | {n: content_hash(kept[n]) for n in rows if n in kept}).items())})
        return counts


def _check(node: str, pack: dict[str, Any]) -> None:
    """The strict check of the pack together with every other pack, as for an upload."""
    others = [(p.name, json.loads(p.read_text(encoding="utf-8"))) for p in sorted(packgen.DATA.glob("*/packs/*/pack.json"))
              if p.parent != _pack_dir(node)]
    report = validate_packs([(f"{pack['pack']['pack_id']}.pack.json", pack), *others, *packgen.load_group_packs()], strict=True)
    if report.errors:
        raise PackCheckFailed("Pack validation failed: " + " | ".join(report.errors[:5]))


def _write_rows(path: Path, node: str, rows: dict[int, list[ChunkRow]]) -> None:
    """Replace the keyword rows of these courses in one transaction."""
    con = sqlite3.connect(path, timeout=30, isolation_level=None)
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute("CREATE VIRTUAL TABLE IF NOT EXISTS passages USING fts5(text, place, key UNINDEXED, item UNINDEXED, "
                    "course UNINDEXED, tokenize='porter unicode61')")
        for number, wanted in rows.items():
            con.execute("DELETE FROM passages WHERE course = ?", (course_items.course_id(node, number),))
            con.executemany("INSERT INTO passages(text, place, key, item, course) VALUES (?,?,?,?,?)",
                            [(r.text, r.title, r.row_key, r.datapoint, r.course) for r in wanted])
        con.execute("COMMIT")
    except BaseException:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()


def forget_loaded(node: str, number: int) -> None:
    """The course is at the node and not in the central graph yet, so the next send loads it again."""
    with packgen.WRITES:
        _write(_pack_dir(node) / "build" / LOADED, {str(n): h for n, h in loaded(node).items() if n != number})
