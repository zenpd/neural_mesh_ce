"""Courses through the import tool: a course is loaded, changed or left as it is, an order takes one out, and a list of
all published courses is only compared.

Every course stands for itself. One that is refused, or whose load fails, changes nothing for the others, and its own
state of before stays. E-mail addresses and phone numbers are taken out of the text before it is kept. A course leaves
by an order and never because it was not sent: an empty list from a test database would else delete every course.
"""
from __future__ import annotations

import asyncio
import copy
from datetime import datetime, timezone
from typing import Any

from knowledge import course_items, courses
from knowledge.validator import PackCheckFailed
from services.context.pii import strip_from_document
from shared.logger import get_logger
from shared.registry import node_ids

log = get_logger("services.course_import")
KIND = "course"  # the kind of an import rule whose packs come here (config/applications)


def refusal(pack_id: str, code: str, reason: str) -> dict[str, Any]:
    return {"pack_id": pack_id, "kept_as": None, "result": "refused", "code": code, "reason": reason}


def clean(pack: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """The pack without the e-mail addresses and phone numbers in its texts, and how many were taken out."""
    pack, taken = copy.deepcopy(pack), 0

    def text(value: Any) -> Any:
        nonlocal taken
        if isinstance(value, str):
            value, count = strip_from_document(value)
            taken += count
        elif isinstance(value, list):
            value = [text(v) for v in value]
        return value

    def fields(item: Any, *names: str) -> None:
        if isinstance(item, dict):
            item.update({name: text(item[name]) for name in names if name in item})

    fields(pack.get("pack"), "title")
    for entity in pack["entities"] if isinstance(pack.get("entities"), list) else []:
        fields(entity, "label")
        fields(entity.get("properties") if isinstance(entity, dict) else None, "goals", "teaches")
    for document in pack["documents"] if isinstance(pack.get("documents"), list) else []:
        fields(document, "title", "summary", "body")
    return pack, taken


async def apply(ctx: Any, sent: list[tuple[dict[str, Any], str, str, str]], withdraw: list[str]) -> tuple[list[dict[str, Any]], list[str]]:
    """Load the courses in ``sent``, each as (pack, sent id, kept id, company), and take out the ones in ``withdraw``.
    Returns one result for each pack, a refusal for each order that could not be carried out, and the ids that are out.
    The caller holds the locks of the import."""
    results: list[dict[str, Any]] = []
    changed: dict[str, list[tuple[str, int, dict[str, Any]]]] = {}  # company -> what waits for the graph
    seen: set[str] = set()
    for pack, pid, kept_as, company in sent:
        if kept_as in seen:
            results.append(refusal(pid, "pack_refused", f"{kept_as} was sent twice in one call."))
            continue
        seen.add(kept_as)
        number = _number(kept_as)
        result = await asyncio.to_thread(_load, ctx.app.id, pack, pid, kept_as, company, number)
        if result["result"] == "loaded":
            changed.setdefault(company, []).append((pid, number, result))
        results.append(result)

    out: list[str] = []
    orders: list[tuple[str, str, int]] = []
    for pid in dict.fromkeys(withdraw):
        found = ctx.app.import_rule(pid)
        if found is None or found[0].kind != KIND:
            results.append(refusal(pid, "pack_refused", f"{ctx.app.name} may withdraw courses only, for example zensar.course-208."))
        elif found[1][1] not in node_ids():
            out.append(pid)  # a company without a Mesh Node holds no course
        else:
            orders.append((pid, found[1][1], _number(found[1][0])))
    graph = ctx.rt.mesh.graph
    for pid, company, number in orders:
        try:
            held = await asyncio.to_thread(courses.drop, company, number)
        except Exception as exc:  # noqa: BLE001 - the course is in place as before
            log.warning("course_import.withdraw_failed", pack=pid, error=f"{type(exc).__name__}: {str(exc)[:300]}")
            results.append(refusal(pid, "service_unavailable", "NeuralMesh could not take the course out, so it is still there. Send the order again."))
            continue
        entry = graph.nodes.get(course_items.course_id(company, number))
        if held or (entry and not entry.get("retired")):  # also when only the graph still shows it
            changed.setdefault(company, []).append((pid, number, {}))
        out.append(pid)

    if changed:
        answered = await ctx.rt.refresh_from_nodes(set(changed)) or {}
        for company, waiting in changed.items():
            if str(answered.get(company, "")).startswith("loaded"):
                continue
            for pid, number, result in waiting:
                reason = f"{company} did not answer, so the graph shows the state of before. Send it again."
                if result:
                    await asyncio.to_thread(courses.forget_loaded, company, number)  # else the next send would say unchanged
                    result.clear()
                    result.update(refusal(pid, "node_unavailable", reason))
                else:
                    out.remove(pid)
                    results.append(refusal(pid, "node_unavailable", reason))
    return results, out


def _number(kept_as: str) -> int:
    return int(kept_as.rsplit("-", 1)[1])


def _load(app_id: str, pack: dict[str, Any], pid: str, kept_as: str, company: str, number: int) -> dict[str, Any]:
    large = courses.too_large(pack)
    pack, taken = (pack, 0) if large else clean(pack)
    wrong = [large] if large else courses.problems(pack, company, number)
    if wrong:
        return refusal(pid, "pack_refused", f"{'. '.join(w[0].upper() + w[1:] for w in wrong[:5])}. Nothing was changed.")
    said = {"pack_id": pid, "kept_as": kept_as, "documents": len(pack["documents"]), "contact_details_removed": taken}
    unknown = courses.unknown_skills(pack, courses.vocabulary())
    if unknown:
        said["skills_not_linked"] = unknown
    if courses.loaded(company).get(number) == courses.content_hash(pack):
        return {**said, "result": "unchanged"}
    record = {"synthetic": pack["pack"].get("synthetic") is True, "sent_by": app_id, "sent_as": pid,
              "received_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "pack": pack}
    try:
        counts = courses.put(company, number, record)
    except PackCheckFailed as exc:
        return refusal(pid, "pack_refused", f"{str(exc).removeprefix('Pack validation failed: ').removeprefix('ERROR   ')} Nothing was changed.")
    except Exception as exc:  # noqa: BLE001 - the state of before is back
        log.warning("course_import.load_failed", pack=pid, error=f"{type(exc).__name__}: {str(exc)[:300]}")
        return refusal(pid, "service_unavailable", "NeuralMesh could not finish the load, so nothing was changed. Send it again later.")
    return {**said, "result": "loaded", "passages": counts}


def compare(app: Any, published: list[str]) -> dict[str, list[str]]:
    """The published courses that are not here, and the courses here that are not in the list. Nothing is changed."""
    held = {f"{node}.course-{number}" for node in node_ids() if node in app.companies for number in courses.loaded(node)}
    return {"missing": sorted(set(published) - held), "extra": sorted(held - set(published))}
