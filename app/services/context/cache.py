"""Answer cache keyed by the evidence bundle. Partial results, failed checks and model errors are never stored."""
from __future__ import annotations

import hashlib
import json
import threading
from collections import OrderedDict

from contracts.evidence import EvidenceRecord

_MAX = 500


def bundle_key(question: str, purpose: str, company: str, roles: list[str], as_of: str | None,
               records: list[EvidenceRecord], relationship_ids: list[str], model: str, prompt_version: str,
               withheld: list[EvidenceRecord] | None = None) -> str:
    """``withheld``: the items an answer may name as held back. An answer that names one that is gone is not reused."""
    parts = {
        "q": " ".join(question.lower().split()), "purpose": purpose, "company": company, "roles": sorted(roles),
        "as_of": as_of, "evidence": sorted(f"{r.evidence_id}|{r.version}|{r.mode}|{_text(r)}" for r in records),
        "rels": sorted(relationship_ids), "model": model, "prompt": prompt_version,
        "withheld": sorted(f"{w.evidence_id}|{w.title}|{w.reason}" for w in withheld or []),
    }
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def _text(*records: EvidenceRecord) -> str:
    """The fingerprint of what the records say, with their citation, which holds the place of a session in its course. A
    document that is replaced on the same day keeps its id and its date."""
    return hashlib.sha256("\n".join(f"{r.citation or ''}\n{r.text or ''}" for r in records).encode("utf-8")).hexdigest()[:16]


class AnswerCache:
    def __init__(self) -> None:
        self._data: OrderedDict[str, dict] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str) -> dict | None:
        with self._lock:
            value = self._data.get(key)
            if value is not None:
                self._data.move_to_end(key)
            return value

    def put(self, key: str, value: dict) -> None:
        with self._lock:
            self._data[key] = value
            self._data.move_to_end(key)
            while len(self._data) > _MAX:
                self._data.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


def rerank_key(question: str, selected: dict[str, list[EvidenceRecord]], model: str, prompt_version: str = "") -> str:
    parts = {"q": " ".join(question.lower().split()), "model": model, "prompt": prompt_version,
             "docs": sorted(f"{doc}|{recs[0].version}|{recs[0].mode}|{_text(*recs)}" for doc, recs in selected.items())}
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def request_key(step: str, model: str, prompt_version: str, text: str) -> str:
    """The same request to the same model under the same instruction."""
    return hashlib.sha256(json.dumps([step, model, prompt_version, text]).encode()).hexdigest()


ANSWER_CACHE = AnswerCache()
RERANK_CACHE = AnswerCache()
