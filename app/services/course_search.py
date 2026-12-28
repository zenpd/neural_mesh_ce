"""The tool find_courses: which sessions teach what a person asks for, and what comes before them in the course.

The nodes find, the graph explains. A node searches the full text of its decks and labs and answers with the ids of the
sessions that fit. The central graph gives each of them its title, its course, its place in the order and its material.
Both sides ask the same rule: a course that is not shared is found by people of its own company only. No AI model is
called, and no text of a deck or a lab is part of the answer.
"""
from __future__ import annotations

import asyncio
from typing import Any

from knowledge import course_items
from knowledge.courses import KIND_WORDS
from services.context.pii import strip_contact_details
from services.context_catalogue import CallContext, ToolResult, released_status


async def find(ctx: CallContext, question: str, limit: int, numbers: list[int] | None) -> ToolResult:
    question, removed = strip_contact_details(question)
    nodes = ctx.rt.orchestrator.node_urls
    asked = [n for n in ctx.rt.mesh.companies_with_courses(ctx.visible) if n in nodes]

    async def ask(node: str) -> dict[str, Any]:
        arguments: dict[str, Any] = {"question": question, "purpose": ctx.purpose, "limit": limit}
        if numbers is not None:
            arguments["courses"] = numbers
        try:
            return await ctx.rt.orchestrator.call_node_tool(ctx.user.assertion(), node, "find_courses", arguments)
        except Exception:  # noqa: BLE001 - the courses of the other companies are still an answer
            return {"node_id": node, "status": "NODE_UNAVAILABLE", "hits": []}

    answers = await asyncio.gather(*(ask(n) for n in asked))
    hits = [(position, hit) for answer in answers for position, hit in enumerate(answer.get("hits") or [])]
    # sure hits first. The points of two nodes come from the same reranker. Without it each node only has an order
    hits.sort(key=lambda x: (x[1]["match"] != "sure", -x[1]["score"] if x[1].get("score") is not None else 0.0, x[0], x[1]["id"]))
    found: dict[str, dict[str, Any]] = {}
    left = limit
    for _, hit in hits:
        if left and _add(ctx, found, hit):
            left -= 1
    status, problem = released_status(list(found.values()), [{"node": a.get("node_id"), "decision": "NODE_UNAVAILABLE"}
                                                             for a in answers if a.get("status") == "NODE_UNAVAILABLE"])
    return ToolResult(status=status, problem=problem, data={"courses": list(found.values()), "contact_details_removed": removed})


def _add(ctx: CallContext, found: dict[str, dict[str, Any]], hit: dict[str, Any]) -> bool:
    """Put one hit under its course. False when the graph does not hold it for this person, for example because the
    course is being taken out."""
    g = ctx.rt.mesh.graph
    entry, course = hit["id"], course_items.course_of(hit["id"])
    if course is None or not ctx.visible(course) or not ctx.visible(entry):
        return False
    order = sessions_of(ctx, course)
    if entry != course and entry not in order:
        return False
    item = found.setdefault(course, {"course": {**_named(g, course), "company": g.nodes[course].get("subsidiary")}, "sessions": [], "documents": []})
    if entry == course:  # material that stands beside the sessions
        item["documents"] = [{**d, "match": hit["match"]} for d in _material(ctx, course, set(hit.get("documents") or []))]
        return True
    at = order.index(entry)
    item["sessions"].append({**_named(g, entry), "position": at + 1, "of": len(order), "comes_after": [_named(g, s) for s in order[:at]],
                             "match": hit["match"], "matched": hit.get("matched"), "documents": _material(ctx, entry)})
    return True


def sessions_of(ctx: CallContext, course: str) -> list[str]:
    """The sessions of a course in their order."""
    g = ctx.rt.mesh.graph
    return sorted((s for s, _ in ctx.rt.mesh.neighbours(course, "PART_OF_COURSE", "in") if ctx.visible(s)), key=lambda s: (g.nodes[s].get("position") or 0, s))


def _material(ctx: CallContext, entry: str, only: set[str] | None = None) -> list[dict[str, Any]]:
    """The decks and labs of a session, decks first, each with its number in the course plan."""
    g = ctx.rt.mesh.graph
    out = [{"number": course_items.numbers(d)[1], "kind": KIND_WORDS.get(g.nodes[d].get("kind"), "deck"), "title": g.nodes[d].get("label")}
           for d, _ in ctx.rt.mesh.neighbours(entry, "USED_IN", "in") if ctx.visible(d) and (only is None or d in only)]
    return sorted(out, key=lambda d: (d["kind"], d["number"]))


def _named(g: Any, entry: str) -> dict[str, Any]:
    course, item = course_items.numbers(entry)
    return {"id": entry, "number": item or course, "title": g.nodes[entry].get("label")}
