"""Chroma vector store per knowledge pack, embedded in the node process (no server).

One Chroma store lives in each pack's build folder (`build/chroma`), so vectors of one company never sit in a
store of another. Each chunk is stored with its ID (<node>:<document> or <node>:<document>#<n>), its text and
its fields (datapoint, mode, sensitivity, version, stale, title, current-revision state, and topic filters).
A rebuild embeds only chunks that are new or changed and deletes chunks the pack no longer has.

Only text that the node's FTS5 index already holds is embedded: the text allowed to leave the node
in the document's exposure mode. Gated bodies and restricted bodies are never read here. The one exception is a
course (``update``): its decks and labs are searched in full and never handed out, so their passages are kept here as
vectors and fields, without the text.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np

from knowledge import embedder
from shared.registry import embedding_model_name

STORE_DIR = "chroma"
COLLECTION = "chunks"
OLD_FILES = ("vectors.faiss", "chunks.db")  # the earlier FAISS files, removed on the first Chroma build
_FIELDS = ("datapoint", "mode", "sensitivity", "version", "stale", "title", "is_current")
WRITE_ROWS = 4000  # rows in one write. Chroma refuses more than 5,461
_lock = threading.Lock()
_open: dict[str, tuple[float, Any]] = {}  # store path -> (newest file time, collection)


@dataclass(frozen=True)
class ChunkRow:
    row_key: str        # the doc_id of the FTS row: <node>:<document> or <node>:<document>#<n>
    datapoint: str      # catalogue code, for example E-03
    mode: str
    sensitivity: str
    version: str
    stale: int
    text: str
    title: str
    topic_ids: tuple[str, ...] = ()
    is_current: bool = True
    course: str = ""    # the course the passage belongs to, for example zensar:course-208


def _parts(count: int) -> list[slice]:
    return [slice(i, i + WRITE_ROWS) for i in range(0, count, WRITE_ROWS)]


def _newest(path: Path) -> float:
    """The change stamp of a store: its sqlite file and write-ahead log (a build writes through them), not a walk of the whole folder."""
    stamps = []
    for name in ("chroma.sqlite3", "chroma.sqlite3-wal"):
        try:
            stamps.append((path / name).stat().st_mtime_ns)
        except OSError:
            pass
    return float(max(stamps, default=0))


def _evict_system(key: str) -> None:
    """Chroma keeps one in-memory system for each store path, so a new client would get the old data back. Stop and drop
    the system of this store only."""
    from chromadb.api.shared_system_client import SharedSystemClient
    for identifier in [i for i in list(SharedSystemClient._identifier_to_system) if str(i) == key]:
        system = SharedSystemClient._identifier_to_system.pop(identifier, None)
        SharedSystemClient._identifier_to_refcount.pop(identifier, None)
        try:
            if system is not None:
                system.stop()
        except Exception:  # noqa: BLE001 - a system that cannot stop is dropped all the same
            pass


def _collection(path: Path, create: bool) -> Any:
    """One open collection per store, opened again when another process (the pack build) changed the files."""
    import chromadb
    from chromadb.config import Settings

    key = str(path)
    with _lock:
        stamp = _newest(path)
        cached = _open.get(key)
        if cached and cached[0] == stamp:
            return cached[1]
        if cached:
            _open.pop(key, None)  # only this store is opened again: the handles of other packs stay in use
            _evict_system(key)
        client = chromadb.PersistentClient(path=key, settings=Settings(anonymized_telemetry=False))
        if create:
            col = client.get_or_create_collection(COLLECTION, embedding_function=None, metadata={"hnsw:space": "cosine"})
        else:
            col = client.get_collection(COLLECTION, embedding_function=None)
        _open[key] = (_newest(path), col)
        return col


class VectorIndex:
    """Cosine search over one pack's chunks in an embedded Chroma store."""

    def __init__(self, build_dir: Path) -> None:
        self.build_dir = build_dir
        self.path = build_dir / STORE_DIR

    def exists(self) -> bool:
        return (self.path / "chroma.sqlite3").is_file()

    def build(self, rows: list[ChunkRow], pack_embedding_model: str | None = None) -> int:
        """Add new and changed chunks, delete removed ones. Returns the number of chunks in the store."""
        self.build_dir.mkdir(parents=True, exist_ok=True)
        marker = self.build_dir / ".scope-version"
        marker.unlink(missing_ok=True)
        for name in OLD_FILES:
            (self.build_dir / name).unlink(missing_ok=True)
        col = _collection(self.path, create=True)
        current_model = embedding_model_name()
        pack_embedding_model = pack_embedding_model or current_model
        stored = col.get(include=["documents", "metadatas", "embeddings"])
        before = {
            i: (d, m or {}, e)
            for i, d, m, e in zip(stored["ids"], stored["documents"], stored["metadatas"], stored["embeddings"])
        }
        existing_vectors: dict[str, list[float]] = {}
        same_row_vectors: dict[str, list[float]] = {}
        for row_key, (_, metadata, embedding) in before.items():
            if embedding is None or len(embedding) != embedder.DIMENSIONS:
                continue
            stored_model = metadata.get("embedding_model")
            compatible = stored_model == current_model or (stored_model is None and pack_embedding_model == current_model)
            if not compatible:
                continue
            vector = embedding.tolist() if hasattr(embedding, "tolist") else list(embedding)
            chunk_hash = metadata.get("chunk_hash")
            if chunk_hash:
                existing_vectors.setdefault(chunk_hash, vector)
            same_row_vectors[row_key] = vector
        wanted = {r.row_key: r for r in rows}
        changed: list[ChunkRow] = []
        reusable: dict[str, list[float]] = {}
        for row in sorted(rows, key=lambda r: r.row_key):
            previous = before.get(row.row_key)
            if previous is None:
                changed.append(row)
            elif row.row_key in same_row_vectors and " ".join((previous[0] or "").split()) == " ".join(row.text.split()):
                if previous[0] != row.text or previous[1].get("title") != row.title:
                    changed.append(row)
                    reusable[row.row_key] = same_row_vectors[row.row_key]
            elif (
                previous[0] != row.text
                or previous[1].get("title") != row.title
                or row.row_key not in same_row_vectors
            ):
                changed.append(row)
            else:
                row_hash = self._meta(row)["chunk_hash"]
                reusable[row.row_key] = existing_vectors.get(row_hash, same_row_vectors[row.row_key])
        if changed:
            to_embed = [r for r in changed if r.row_key not in reusable and self._meta(r)["chunk_hash"] not in existing_vectors]
            embedded = embedder.embed_many([f"{r.title}. {r.text}" for r in to_embed]) if to_embed else []
            new_vectors = {r.row_key: v.tolist() for r, v in zip(to_embed, embedded)}
            vectors = [reusable.get(r.row_key) or existing_vectors.get(self._meta(r)["chunk_hash"]) or new_vectors[r.row_key]
                       for r in changed]
            for part in _parts(len(changed)):
                col.upsert(ids=[r.row_key for r in changed[part]], embeddings=vectors[part],
                           documents=[r.text for r in changed[part]], metadatas=[self._meta(r) for r in changed[part]])
        metadata_changed = [
            r for r in sorted(rows, key=lambda r: r.row_key)
            if r.row_key in before and r not in changed and before[r.row_key][1] != self._meta(r)
        ]
        if metadata_changed:
            metadata_updates = []
            for row in metadata_changed:
                metadata = self._meta(row)
                previous = before[row.row_key][1] or {}
                # Chroma merges metadata updates, so explicitly clear topics no longer assigned.
                for key in previous:
                    if key.startswith("topic_") and key not in metadata:
                        metadata[key] = False
                metadata_updates.append(metadata)
            for part in _parts(len(metadata_changed)):
                col.update(ids=[r.row_key for r in metadata_changed[part]], metadatas=metadata_updates[part])
        removed = sorted(set(before) - set(wanted))
        for part in _parts(len(removed)):
            col.delete(ids=removed[part])
        marker_tmp = self.build_dir / ".scope-version.tmp"
        marker_tmp.write_text("1\n", encoding="ascii")
        os.replace(marker_tmp, marker)
        with _lock:
            _open.pop(str(self.path), None)
        return len(wanted)

    def update(self, rows: list[ChunkRow], course: str) -> dict[str, int]:
        """Bring the passages of one course in line with ``rows`` and touch no other passage of the store. The key of a
        passage carries the fingerprint of the text that was embedded (knowledge/courses.py), so a key that is there
        already has the right vector, wherever the passage stands now. Returns how many passages are new, kept and
        removed."""
        self.build_dir.mkdir(parents=True, exist_ok=True)
        col = _collection(self.path, create=True)
        stored = col.get(where={"course": course}, include=["metadatas"])
        before = {key: metadata or {} for key, metadata in zip(stored["ids"], stored["metadatas"])}
        wanted = {r.row_key: r for r in rows}
        model = embedding_model_name()
        fresh = [r for key, r in wanted.items() if before.get(key, {}).get("embedding_model") != model]
        fresh.sort(key=lambda r: len(r.text))  # passages of a like length in one batch are padded less
        for part in _parts(len(fresh)):
            vectors = embedder.embed_many([f"{r.title}. {r.text}" for r in fresh[part]])
            col.upsert(ids=[r.row_key for r in fresh[part]], embeddings=vectors.tolist(), metadatas=[self._meta(r) for r in fresh[part]])
        made = {r.row_key for r in fresh}
        changed = [r for key, r in wanted.items() if key not in made and before[key] != self._meta(r)]  # the same text under another rule
        for part in _parts(len(changed)):
            col.update(ids=[r.row_key for r in changed[part]], metadatas=[self._meta(r) for r in changed[part]])
        gone = sorted(set(before) - set(wanted))
        for part in _parts(len(gone)):
            col.delete(ids=gone[part])
        with _lock:
            _open.pop(str(self.path), None)
        return {"new": len(fresh), "kept": len(wanted) - len(fresh), "removed": len(gone)}

    def remove(self) -> None:
        """Delete the store and everything beside it in the build folder. The store is closed first: Chroma would else
        go on with the deleted files when a store is made at the same place again."""
        with _lock:
            _open.pop(str(self.path), None)
            _evict_system(str(self.path))
        shutil.rmtree(self.build_dir, ignore_errors=True)

    def courses(self) -> set[str]:
        """The courses that have passages in the store."""
        if not self.exists():
            return set()
        stored = _collection(self.path, create=True).get(include=["metadatas"])
        return {str(m["course"]) for m in stored["metadatas"] if m and m.get("course")}

    @staticmethod
    def _meta(r: ChunkRow) -> dict[str, Any]:
        row = asdict(r)
        metadata = {k: row[k] for k in _FIELDS}
        metadata["chunk_hash"] = hashlib.sha256(f"{r.title}\n{r.text}".encode("utf-8")).hexdigest()
        metadata["embedding_model"] = embedding_model_name()
        if r.course:
            metadata["course"] = r.course
        for topic_id in r.topic_ids:
            key = "topic_" + hashlib.sha256(topic_id.encode("utf-8")).hexdigest()[:16]
            metadata[key] = True
        return metadata

    def search(self, query_vector: np.ndarray, top_k: int = 30, min_score: float = 0.25,
               *, topic_ids: set[str] | None = None, current_only: bool = True,
               superseded_only: bool = False, version: str | None = None,
               also: list[dict[str, Any]] | None = None) -> list[tuple[str, float]]:
        """The closest passages. ``also`` are further conditions on the fields of a passage."""
        if not self.exists():
            return []
        try:
            col = _collection(self.path, create=False)
        except Exception:  # noqa: BLE001 - a build that stopped midway leaves no collection: no hits, not an error
            return []
        count = col.count()
        if count == 0:
            return []
        filters: list[dict[str, Any]] = list(also or [])
        if superseded_only:
            filters.append({"is_current": False})
        elif current_only:
            filters.append({"is_current": True})
        if version is not None:
            filters.append({"version": version})
        if topic_ids:
            topic_filters = [
                {"topic_" + hashlib.sha256(topic_id.encode("utf-8")).hexdigest()[:16]: True}
                for topic_id in sorted(topic_ids)
            ]
            filters.append(topic_filters[0] if len(topic_filters) == 1 else {"$or": topic_filters})
        where = filters[0] if len(filters) == 1 else {"$and": filters} if filters else None
        result = col.query(query_embeddings=[query_vector.astype("float32").tolist()], n_results=min(top_k, count),
                           include=["distances"], where=where)
        out = [(i, 1.0 - float(d)) for i, d in zip(result["ids"][0], result["distances"][0])]
        return [(i, s) for i, s in out if s >= min_score]

    def supports_scoped_filters(self) -> bool:
        marker = self.build_dir / ".scope-version"
        return self.exists() and marker.is_file() and marker.read_text(encoding="ascii").strip() == "1"

    def all_text(self) -> str:
        """Every stored title and text, in ID order, for the canary check."""
        if not self.exists():
            return ""
        stored = _collection(self.path, create=False).get(include=["documents", "metadatas"])
        rows = sorted(zip(stored["ids"], stored["documents"], stored["metadatas"]))
        return " ".join(f"{m.get('title', '')} {d or ''}" for _, d, m in rows)

