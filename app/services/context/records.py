"""Turn what the nodes return into evidence records of contracts/evidence.py."""
from __future__ import annotations

from typing import Any

from contracts.evidence import EvidenceRecord, RelationshipRef, validate_record
from shared.hidden_orders import sentences_with_orders


def from_node_results(node_results: list[dict[str, Any]]) -> tuple[list[EvidenceRecord], list[EvidenceRecord]]:
    """Released records and withheld records, in node rank order."""
    released, withheld = [], []
    for node in node_results:
        for item in node.get("results", []):
            if "evidence_id" in item:
                released.append(validate_record(item))
        for item in node.get("withheld", []):
            if "evidence_id" in item:
                record = validate_record({**item, "kind": "metadata", "text": None})
                withheld.append(record)
    return released, withheld


def from_summary(response: dict[str, Any]) -> EvidenceRecord | None:
    """A summarize response becomes a summary record (its text lives in the summary field)."""
    if response.get("decision") not in ("ALLOWED", "ALLOWED_SUMMARY_ONLY") or "evidence_id" not in response:
        return None
    return validate_record({**response, "kind": "summary", "text": response.get("summary")})


def from_relationship(rel: dict[str, Any]) -> EvidenceRecord:
    return EvidenceRecord(
        evidence_id=rel["id"], kind="relationship", node=rel["source"].split(":", 1)[0],
        title=f"{rel['source']} {rel['type']} {rel['target']}", citation=rel["id"],
        relationship=RelationshipRef(id=rel["id"], type=rel["type"], source=rel["source"], target=rel["target"],
                                     note=rel.get("note"), approvals=rel.get("approvals", [])),
    )


def strip_injection(record: EvidenceRecord) -> EvidenceRecord:
    """Remove the sentence that matched the injection pattern from a suspicious record."""
    spans = sentences_with_orders(record.text) if record.suspicious and record.text else []
    if not spans:
        return record
    ends = [0, *(end for _, end in spans)]
    starts = [*(start for start, _ in spans), len(record.text)]
    kept = " ".join(record.text[a:b] for a, b in zip(ends, starts))
    return record.model_copy(update={"text": " ".join(kept.split()) + " [instruction-like text removed]"})


def removed_instructions(record: EvidenceRecord) -> list[str]:
    if not record.text:
        return []
    return [record.text[start:end].strip() for start, end in sentences_with_orders(record.text)]
