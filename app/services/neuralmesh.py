"""Central LangGraph orchestrator over the independent subsidiary MCP servers.

Steps: resolve, route, fan out, scope, expand, build, answer, check (plan v2, section 3.6). The answer model reads
evidence records only. When no approved model can run, the response carries the evidence and citations alone.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Protocol, TypedDict
from urllib.parse import urlsplit

import jwt
from jwt import PyJWTError as JWTError
from langgraph.graph import END, StateGraph
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from api.auth import API_AUDIENCE, POC_ISSUER, issue_poc_token
from contracts.evidence import EvidenceRecord
from knowledge import course_items
from services.context import builder, check, prompts, records, scoping
from services.context.answer import PROMPT_VERSION, answer as write_answer, second_try, why_no_answer
from services.context.cache import ANSWER_CACHE, RERANK_CACHE, AnswerCache, bundle_key, request_key, rerank_key
from services.context.llm import ChatBackend, make_caller
from services.context.pii import strip_contact_details
from services.context.policy import choice_for
from observability import tracing
from services.mesh_graph import MeshGraph
from shared.config import Settings, signing_key
from shared.registry import node_ids, registered_nodes

NODE_IDS = node_ids()
MESH_SERVICE_ROLE = "mesh_service"
# The words of a question that asks for a course. "lab", "training", "lessons" and "taught us" are not among them: they
# stand in many questions about work, and only a question for a course is answered from courses. Nor is the "course" of
# "of course", "in the course of the audit" or "course of action".
ASKS_FOR_A_COURSE = re.compile(
    r"\bcourses\b|(?<!\bof )(?<!\bdue )\bcourse\b(?!\s+(?:of\s+(?:action|events|time|work|treatment|the|a|an|this|our)\b|correction))"
    r"|\b(?:curricul(?:um|a)|syllabus)\b|\bsessions?\s+(?:teach(?:es)?|covers?|is\s+about)\b|\bwhere\b[^?]*\btaught\b", re.IGNORECASE)



class NodeTokenProvider(Protocol):
    async def token_for_node(self, user_assertion: str, node_id: str) -> str: ...


class NodeTransport(Protocol):
    async def search(self, url: str, token: str, *, query: str, purpose: str, mode: str | None,
                     as_of: str | None, topics: list[str] | None = None,
                     strict_topics: bool = False, with_courses: bool = False) -> dict[str, Any]: ...

    async def call_tool(self, url: str, token: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]: ...


class NodeTokenError(Exception):
    pass


class PocNodeTokenProvider:
    def __init__(self, settings: Settings, node_urls: dict[str, str] | None = None) -> None:
        self.settings = settings
        self.node_urls = node_urls or {n.node_id: n.url for n in registered_nodes()}

    def _audience(self, node_id: str) -> str:
        url = self.node_urls.get(node_id)
        if not url:
            raise NodeTokenError("No endpoint is configured for this node")
        parts = urlsplit(url)
        return f"{parts.scheme}://{parts.netloc}"

    async def token_for_node(self, user_assertion: str, node_id: str) -> str:
        audience = self._audience(node_id)
        try:
            user = jwt.decode(user_assertion, signing_key(), algorithms=["HS256"], issuer=POC_ISSUER,
                              audience=API_AUDIENCE, options={"require": ["exp", "sub"]})
        except JWTError as exc:
            raise NodeTokenError("The API session is invalid or expired") from exc
        return issue_poc_token({"sub": user["sub"], "company": user["company"], "roles": user["roles"],
                                "scope": "neuralmesh.query"}, audience=audience, hours=1)

    async def service_token_for_node(self, node_id: str) -> str:
        return issue_poc_token({"sub": "svc:mesh-registry", "company": "group", "roles": [MESH_SERVICE_ROLE],
                                "scope": "neuralmesh.query"}, audience=self._audience(node_id), hours=1)


class MCPNodeTransport:
    async def call_tool(self, url: str, token: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        async with streamablehttp_client(url, headers={"Authorization": f"Bearer {token}"}) as (reader, writer, _):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                result = await session.call_tool(tool, arguments)
        if result.isError:
            raise RuntimeError(f"MCP tool {tool} returned an error")
        if isinstance(result.structuredContent, dict):
            return result.structuredContent
        raise RuntimeError(f"MCP tool {tool} returned no structured result")

    async def search(self, url: str, token: str, *, query: str, purpose: str, mode: str | None, as_of: str | None,
                     domains: list[str] | None = None, concepts: list[str] | None = None,
                     topics: list[str] | None = None, strict_topics: bool = False, with_courses: bool = False,
                     trace_id: str | None = None) -> dict[str, Any]:
        arguments: dict[str, Any] = {"query": query, "purpose": purpose}
        for key, value in (("mode", mode), ("as_of", as_of), ("domains", domains), ("concepts", concepts),
                           ("topics", topics), ("strict_topics", strict_topics), ("with_courses", with_courses), ("trace_id", trace_id)):
            if value:
                arguments[key] = value
        return await self.call_tool(url, token, "search", arguments)


MAX_AGGREGATE_VIEWS = 4
NUMBERED_TOOLS = frozenset({"summarize", "aggregate", "lookup", "find_courses"})  # they write the number of the question into the log of the node


def _accepts(fn: Any, name: str) -> bool:
    try:
        return name in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


class MeshQueryState(TypedDict, total=False):
    question: str
    nodes: list[str] | None
    purpose: str
    mode: str | None
    as_of: str | None
    user_assertion: str
    company: str
    roles: list[str]
    trace_id: str
    context: dict[str, Any] | None
    with_courses: bool
    resolved: dict[str, Any]
    routing: dict[str, Any]
    node_results: list[dict[str, Any]]
    records: list[dict[str, Any]]
    withheld_records: list[dict[str, Any]]
    scope: dict[str, Any]
    relationships: dict[str, Any]
    context: dict[str, Any]
    answer: dict[str, Any]
    model_calls: list[dict[str, Any]]
    sources: list[dict[str, Any]]
    withheld: list[dict[str, Any]]
    status: str
    steps: list[dict[str, Any]]


@dataclass
class MeshOrchestrator:
    node_urls: dict[str, str]
    token_provider: NodeTokenProvider
    transport: NodeTransport
    mesh: MeshGraph | None = None
    backend: ChatBackend | None = None
    app_env: str = "development"
    canaries: list[str] = field(default_factory=list)
    routed: AnswerCache = field(default_factory=AnswerCache)  # what a model said about where a question goes: not asked twice

    # ── resolve and route ───────────────────────────────────────────────────
    async def resolve(self, state: MeshQueryState) -> dict[str, Any]:
        question, removed = strip_contact_details(state["question"])
        if self.mesh is None:
            return {"question": question, "resolved": {"concepts": {}, "topics": {}, "named_subsidiaries": [], "contact_details_removed": removed}}
        resolved = self.mesh.resolve(question)
        resolved["contact_details_removed"] = removed
        return {"question": question, "resolved": resolved}

    def _shown(self, ids, state: MeshQueryState) -> list[str]:
        """The ids the asker may see, by the rule of the graph view: a never-leave datapoint or document of another
        company is left out of the routing an answer shows (mesh admins see all). The nodes still decide what they
        return, so the routing itself is unchanged."""
        company, roles = state.get("company") or "", list(state.get("roles") or [])
        return sorted(i for i in ids if self.mesh is None or self.mesh.shown_to(i, company, roles))

    def _companies_with_courses(self, state: MeshQueryState) -> list[str]:
        """The companies whose courses are searched for this question: those with a course the asker may see, when the
        question asks for a course and was asked on the Ask page. A company the person chose or the question names keeps it
        to that company."""
        if self.mesh is None or not state.get("with_courses") or not ASKS_FOR_A_COURSE.search(state["question"]):
            return []
        company, roles = state.get("company") or "", list(state.get("roles") or [])
        held = self.mesh.companies_with_courses(lambda n: self.mesh.shown_to(n, company, roles))
        only = set(state.get("nodes") or []) or set(state.get("resolved", {}).get("named_subsidiaries", []))
        return [n for n in held if n in self.node_urls and (not only or n in only)]

    async def route(self, state: MeshQueryState) -> dict[str, Any]:
        """The companies to ask. For a question about courses, the companies with courses are asked as well, and one that
        is asked for nothing else searches its courses only."""
        held = self._companies_with_courses(state)
        routing = (await self._route(state, held))["routing"]
        if held:
            routing["courses"] = held
            for node in held:
                if node not in routing["subsidiaries"]:
                    routing["subsidiaries"] = sorted([*routing["subsidiaries"], node])
                    routing.setdefault("domains", {})[node] = [course_items.DOMAIN]
        return {"routing": routing}

    async def _route(self, state: MeshQueryState, with_courses: list[str]) -> dict[str, Any]:
        chosen = [n for n in (state.get("nodes") or []) if n in self.node_urls]
        resolved = state.get("resolved", {})
        concepts = sorted(resolved.get("concepts", {}))
        topics = sorted(resolved.get("topics", {}))
        routing: dict[str, Any] = {"concepts": concepts, "topics": topics, "concept_labels": {}, "topic_labels": {},
                                   "topics_by_node": {}, "domains": {}, "narrowed_out": [],
                                   "named_subsidiaries": resolved.get("named_subsidiaries", []), "datapoints": []}
        if self.mesh is not None:
            routing["concept_labels"] = {c: self.mesh.label(c) for c in concepts}
            routing["topic_labels"] = {topic: self.mesh.label(topic) for topic in topics}
            topics_by_node: dict[str, list[str]] = {}
            for topic in topics:
                owner = topic.split(":", 1)[0] if ":" in topic else ""
                if topic in self.mesh.graph:
                    owner = self.mesh.graph.nodes[topic].get("subsidiary") or owner
                if owner:
                    topics_by_node.setdefault(owner, []).append(topic)
            routing["topics_by_node"] = {node: sorted(ids) for node, ids in sorted(topics_by_node.items())}
            if not with_courses:  # a question for a course is about none of the graphs people made from their inputs
                routing["context_graphs"], routing["question_check"] = await asyncio.to_thread(self._context_graphs, state, concepts)
        if chosen:
            routing.update(method="user", subsidiaries=chosen)
            return {"routing": routing}
        if self.mesh is not None and (concepts or topics):
            graph_route = self.mesh.route(set(concepts), set(resolved.get("named_subsidiaries", [])), set(topics),
                                          state.get("company") or "", list(state.get("roles") or []))
            subs = sorted(s for s in graph_route["subsidiaries"] if s in self.node_urls)
            if state.get("context"):
                from services.context_tools import context_documents
                docs, owners = context_documents(_RuntimeView(self.mesh, self), state["context"])
                subs = sorted(set(subs) | {o for o in owners if o in self.node_urls})
                routing["context_documents"] = self._shown(docs, state)
            own = state.get("company") or ""
            if subs and own in self.node_urls and own not in subs and not resolved.get("named_subsidiaries") and not with_courses:
                # a concept leads to other companies, and the answer may stand in a file of the asker's own company that
                # names none: it is asked as well, and fan_out keeps only what holds the words of the question
                subs, routing["own_if_it_fits"] = sorted([*subs, own]), own
            if subs:
                routing.update(method="graph", subsidiaries=subs,
                               narrowed_out=sorted(graph_route["narrowed_out"]),
                               datapoints=self._shown(graph_route["datapoints"], state),
                               hop_concepts=sorted(graph_route["hop_concepts"]))
                return {"routing": routing}
        named = [n for n in resolved.get("named_subsidiaries", []) if n in self.node_urls]
        if named:
            routing.update(method="named", subsidiaries=named)
            return {"routing": routing}
        if state.get("context") and self.mesh is not None:
            from services.context_tools import context_documents
            docs, owners = context_documents(_RuntimeView(self.mesh, self), state["context"])
            owners = sorted(o for o in owners if o in self.node_urls)
            if owners:
                routing.update(method="context", subsidiaries=owners, context_documents=self._shown(docs, state))
                return {"routing": routing}
        chosen = [g for g in routing.get("context_graphs", []) if g.get("chosen")]
        by_graph = sorted({n for g in chosen for n in g["nodes"] if n in self.node_urls})
        if by_graph:  # no concept and no company in the wording, but a context graph is about the question: its companies are asked
            names = ", ".join(g["name"] for g in chosen)
            routing.update(method="context_graph", subsidiaries=by_graph, reason=f"The question matches the context graph {names}.")
            return {"routing": routing}
        own = state.get("company") or ""
        if with_courses:  # the courses are known from the graph, so no model has to choose a company
            routing.update(method="courses", subsidiaries=[own] if own in self.node_urls else [], reason="The question asks for a course.")
            return {"routing": routing}
        classified = await self._classify(state)
        if classified["nodes"]:
            # the asker's own company is asked as well: its profile does not say what its people wrote down last week
            routing.update(method="classifier", subsidiaries=sorted({*classified["nodes"], *([own] if own in self.node_urls else [])}), reason=classified["reason"])
        elif own in self.node_urls:
            # Nothing in the wording points to a company: a question about the asker's own work goes to their company.
            routing.update(method="own", subsidiaries=[own], reason="No company matched the wording, so the asker's own company was asked.")
        else:
            routing.update(method="none", subsidiaries=[], reason=classified["reason"])
        return {"routing": routing}

    def _context_graphs(self, state: MeshQueryState, concepts: list[str]) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        """The context graphs the question is about, from what the asker may see (services.graph_describe.choose): the
        chosen ones first, each with the answer the graph itself gives, then the ones the question touches, and the check
        of the question: its intent, how it was understood, and for a question that is not clear, the questions the
        person could ask instead. A failure leaves both empty: the question is still routed by its concepts."""
        try:
            from services import context_graph_ingest as ingested, graph_describe, uploads
            from services.graph_extract import STATEMENT_LINKS
            company, roles = state.get("company") or "", list(state.get("roles") or [])
            view = _RuntimeView(self.mesh, self)
            result = graph_describe.choose(view, state["question"], set(concepts), company, roles, graph_describe.model_caller(self.backend, self.app_env),
                                           kept=self.routed)
            keys = ("id", "name", "kind", "description", "nodes", "score", "matched_on", "shared_things", "shared_concepts", "shared_words")
            check = {k: result[k] for k in ("intent", "understood_as", "suggestions", "reason")}
            out = [{**{k: g.get(k) for k in keys}, "chosen": True, "chosen_by": result["by"], "why": g.get("why", "")} for g in result["chosen"]]
            out += [{**{k: g.get(k) for k in keys}, "chosen": False} for g in result["close"][:max(0, 3 - len(out))]]
            for graph in (g for g in out if g["chosen"]):
                # what the graph holds about the question, and the answer it gives itself, as the asker may see it
                record = (ingested.shown(graph["id"], company, roles) if graph["kind"] == "ingested" else uploads.as_graph_record(view, graph["id"], company, roles))
                held = ingested.retrieve(record, state["question"])
                edges = sorted(held["edges"], key=lambda e: e["type"] not in STATEMENT_LINKS)  # what the inputs state comes first
                graph["found"] = {"nodes": [n["name"] for n in held["matched"][:5]],
                                  "links": [{"source": e["source"]["name"], "type": e["type"], "target": e["target"]["name"]} for e in edges[:8]]}
                said = ingested.ask(record, result["understood_as"] or state["question"], app_env=self.app_env, backend=self.backend)
                text = re.sub(r"\s+([.,;:!?])", r"\1", re.sub(r"\s{2,}", " ", ingested.CITATION.sub("", said.get("answer") or ""))).strip()
                graph["answer"] = text if text and text != ingested.NO_ANSWER else None
                graph["answer_note"] = None if graph["answer"] else said.get("answer_note") or ("The graph does not answer this question." if text == ingested.NO_ANSWER else None)
            return out, (check if result["by"] == "model" else None)
        except Exception:  # noqa: BLE001 - the graphs are an addition to the routing, never a reason to fail a question
            return [], None

    async def _classify(self, state: MeshQueryState) -> dict[str, Any]:
        if self.mesh is None or self.backend is None:
            return {"nodes": [], "reason": "No concept matched and no classifier model is configured."}
        profiles = "\n".join(f"- {n}: {p}" for n, p in self.mesh_profiles().items())
        calls: list[dict] = []
        call = make_caller(self.backend, app_env=self.app_env, trace_id=state.get("trace_id", ""),
                           sensitivities={"Internal"}, all_synthetic=True, calls=calls)
        classify_prompt = prompts.load("classify")
        asked = f"Nodes:\n{profiles}\n\nQuestion: {state['question']}"
        key = request_key("classify", choice_for("classify").model, classify_prompt.version, asked)
        kept = self.routed.get(key)
        if kept is not None:
            return kept
        text = await asyncio.to_thread(call, "classify", classify_prompt.text, asked, classify_prompt.version)
        if text is None:
            return {"nodes": [], "reason": "The classifier could not run."}
        try:
            cleaned = text.strip().strip("`")
            cleaned = cleaned[4:] if cleaned.lower().startswith("json") else cleaned
            parsed = json.loads(cleaned)
            nodes = [n for n in parsed.get("nodes", []) if n in self.node_urls]
            said = {"nodes": nodes, "reason": str(parsed.get("reason", ""))[:200]}
            self.routed.put(key, said)
            return said
        except (ValueError, AttributeError):
            return {"nodes": [], "reason": "The classifier reply could not be read."}

    def mesh_profiles(self) -> dict[str, str]:
        if self.mesh is None:
            return {}
        g = self.mesh.graph
        return {n.split(":", 1)[1]: d.get("profile", "") for n, d in g.nodes(data=True)
                if d.get("type") == "Subsidiary" and d.get("profile")}

    # ── fan out ─────────────────────────────────────────────────────────────
    async def fan_out(self, state: MeshQueryState) -> dict[str, Any]:
        nodes = state.get("routing", {}).get("subsidiaries") or state.get("nodes") or []
        responses = list(await asyncio.gather(*(self._query_node(state, node_id) for node_id in nodes)))
        routing = dict(state.get("routing", {}))
        own = routing.pop("own_if_it_fits", None)
        if own is None:
            return {"node_results": responses}
        from services.graph_describe import content_words
        asked, resolved = content_words(state["question"]), state.get("resolved", {})
        by_meaning = resolved.get("vector_matches", {})
        known = content_words(" ".join(name for kind in ("concepts", "topics") for n, name in resolved.get(kind, {}).items() if n not in by_meaning))
        beyond = asked - known  # what the question asks about the known concept: a file that only mentions the concept is no answer

        def fits(item: dict[str, Any]) -> bool:
            held = content_words(f"{item.get('title') or ''} {item.get('text') or ''}")
            return len(asked & held) >= max(2, len(asked) / 2) and len(beyond & held) >= max(1, len(beyond) / 2)

        for i, response in enumerate(responses):
            if response["node_id"] == own:
                kept = {k: [item for item in response.get(k, []) if fits(item)] for k in ("results", "withheld")}
                if kept["results"]:
                    responses[i] = {**response, **kept}
                elif response.get("status") == "ok":
                    del responses[i]
                    routing["subsidiaries"] = [n for n in routing["subsidiaries"] if n != own]
                break
        return {"node_results": responses, "routing": routing}

    async def _query_node(self, state: MeshQueryState, node_id: str) -> dict[str, Any]:
        url = self.node_urls[node_id]
        try:
            token = await self.token_provider.token_for_node(state["user_assertion"], node_id)
        except NodeTokenError:
            return {"node_id": node_id, "status": "AUTHENTICATION_FAILED", "results": [], "withheld": []}
        except Exception:
            return {"node_id": node_id, "status": "NODE_UNAVAILABLE", "results": [], "withheld": []}
        routing = state.get("routing", {})
        kwargs: dict[str, Any] = {"query": state["question"], "purpose": state["purpose"], "mode": state.get("mode"),
                                  "as_of": state.get("as_of")}
        domains = routing.get("domains", {}).get(node_id)
        concepts = routing.get("concepts", []) + routing.get("hop_concepts", [])
        topics: list[str] = []
        for topic in routing.get("topics", []):
            owner = topic.split(":", 1)[0] if ":" in topic else ""
            if routing.get("topics_by_node"):
                if topic in routing["topics_by_node"].get(node_id, []):
                    owner = node_id
            elif self.mesh is not None and topic in self.mesh.graph:
                owner = self.mesh.graph.nodes[topic].get("subsidiary") or owner
            if owner == node_id:
                topics.append(topic)
        if domains and _accepts(self.transport.search, "domains"):
            kwargs["domains"] = domains
        if concepts and _accepts(self.transport.search, "concepts"):
            kwargs["concepts"] = concepts
        if topics and _accepts(self.transport.search, "topics"):
            kwargs["topics"] = topics
        if "strict_topics" in routing and _accepts(self.transport.search, "strict_topics"):
            kwargs["strict_topics"] = bool(routing["strict_topics"])
        if node_id in routing.get("courses", []) and _accepts(self.transport.search, "with_courses"):
            kwargs["with_courses"] = True
        if state.get("trace_id") and _accepts(self.transport.search, "trace_id"):
            kwargs["trace_id"] = state["trace_id"]  # the log of the node and the central log carry the same number for a question
        try:
            with tracing.span("execute_tool search", {"mesh.node": node_id, "gen_ai.tool.name": "search"}):
                response = await self.transport.search(url, token, **kwargs)
            if not isinstance(response, dict):
                raise RuntimeError("Invalid MCP response")
            return {**response, "node_id": node_id}
        except Exception:
            return {"node_id": node_id, "status": "NODE_UNAVAILABLE", "results": [], "withheld": []}

    async def call_node_tool(self, user_assertion: str, node_id: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        with tracing.span(f"execute_tool {tool}", {"mesh.node": node_id, "gen_ai.tool.name": tool}):
            return await self._call_node_tool(user_assertion, node_id, tool, arguments)

    async def _call_node_tool(self, user_assertion: str, node_id: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        url = self.node_urls[node_id]
        token = await self.token_provider.token_for_node(user_assertion, node_id)
        if tool in NUMBERED_TOOLS and tracing.question_number():
            arguments = {**arguments, "trace_id": tracing.question_number()}
        return await self.transport.call_tool(url, token, tool, arguments)

    async def export_node_graph(self, node_id: str) -> dict[str, Any]:
        url = self.node_urls[node_id]
        token = await self.token_provider.service_token_for_node(node_id)  # type: ignore[attr-defined]
        with tracing.span("execute_tool export_graph", {"mesh.node": node_id, "gen_ai.tool.name": "export_graph"}):
            return await self.transport.call_tool(url, token, "export_graph", {})

    # ── scope and expand ────────────────────────────────────────────────────
    def _caller(self, state: MeshQueryState, calls: list[dict], recs: list[EvidenceRecord]):
        if self.backend is None:
            return None
        sens = {r.sensitivity for r in recs if r.sensitivity}
        # the sample packs are invented. An uploaded file is real unless it was sent as invented, and one real record in
        # the evidence keeps a cloud model away from the whole question (the real data plan, step 1)
        from services import uploads
        real = any(uploads.is_real(r.document) for r in recs)
        return make_caller(self.backend, app_env=self.app_env, trace_id=state.get("trace_id", ""), sensitivities=sens,
                           all_synthetic=not real, calls=calls)

    async def scope(self, state: MeshQueryState) -> dict[str, Any]:
        released, withheld = records.from_node_results(state.get("node_results", []))
        released = [records.strip_injection(r) for r in released]
        selected, overflow = scoping.select(released)
        calls = list(state.get("model_calls", []))
        key = (rerank_key(state["question"], selected, choice_for("rerank").model, prompts.load("rerank").version)
               if (self.backend and selected) else None)
        stored = RERANK_CACHE.get(key) if key else None
        if stored is not None:
            result = scoping.apply_verdicts(selected, stored)
        else:
            call = self._caller(state, calls, released)
            result = await asyncio.to_thread(scoping.rerank, state["question"], selected, call)
            if key and result.rerank == "done":
                RERANK_CACHE.put(key, result.verdicts)
        course_found = any(r.place for recs in result.selected.values() for r in recs)
        if selected and len(result.selected) < scoping.KEEP_AT_LEAST and not course_found:
            # a re-rank is a precision boost, never a thin answer: the best ranked documents it rejected come back up to
            # KEEP_AT_LEAST, in the order the search ranked them. A course that fits is an answer and needs no company
            back = [doc for doc in selected if doc not in result.selected][:scoping.KEEP_AT_LEAST - len(result.selected)]
            for doc in back:
                result.also_found.pop(doc, None)
            result.selected = {doc: selected[doc] for doc in selected if doc in result.selected or doc in back}
            result.rerank += f"_kept_top{scoping.KEEP_AT_LEAST}" if back else ""
        result.also_found.update(overflow)
        return {
            "records": [r.model_dump() for recs in result.selected.values() for r in recs],
            "withheld_records": [r.model_dump() for r in withheld],
            "scope": {"rerank": result.rerank, "verdicts": result.verdicts,
                      "also_found": [r.model_dump() for recs in result.also_found.values() for r in recs]},
            "model_calls": calls,
        }

    async def aggregates(self, state: MeshQueryState) -> list[dict]:
        """The grouped views of the released datapoints, asked of their nodes now. One record per view, at most
        MAX_AGGREGATE_VIEWS in a query, and a node's placeholder row for a live datapoint is replaced by the figures."""
        selected = [EvidenceRecord.model_validate(r) for r in state.get("records", [])]
        released_dps = {r.datapoint for r in selected if r.datapoint}
        wanted: list[tuple[str, str, str]] = []
        for node in state.get("node_results", []):
            for item in node.get("results", []):
                dp = item.get("datapoint")
                for view in item.get("views") or []:
                    key = (node["node_id"], str(dp).split(":", 1)[1] if dp else "", view)
                    if dp in released_dps and key not in wanted and key[1]:
                        wanted.append(key)
        added: list[dict] = []
        for node_id, dp, view in wanted[:MAX_AGGREGATE_VIEWS]:
            try:
                response = await self.call_node_tool(state["user_assertion"], node_id, "aggregate",
                                                     {"datapoint_id": dp, "view": view, "purpose": state["purpose"]})
            except Exception:
                continue
            if response.get("decision") == "ALLOWED" and response.get("kind") == "aggregate":
                added.append(records.validate_record(response).model_dump())
        return added

    async def expand(self, state: MeshQueryState) -> dict[str, Any]:
        aggregates = await self.aggregates(state)
        with_figures = {a["datapoint"] for a in aggregates}
        # a live datapoint's index row is a placeholder ("… live aggregate") that the computed figures replace
        base = [r for r in state.get("records", []) if not (r.get("kind") == "aggregate" and r.get("datapoint") in with_figures)]
        if self.mesh is None:
            return {"relationships": {"used": [], "proposed": [], "hidden": []}, "records": base + aggregates}
        selected = [EvidenceRecord.model_validate(r) for r in base]
        documents = {r.document for r in selected if r.document}
        blocked = {n["node_id"] for n in state.get("node_results", []) if n.get("status") == "BLOCKED_BY_POLICY"}
        routing = state.get("routing", {})
        chosen = set(routing.get("subsidiaries") or []) if routing.get("method") == "user" else None
        links = self.mesh.expand(documents, blocked, only=chosen, company=state.get("company") or "", roles=list(state.get("roles") or []))
        available = {n["node_id"] for n in state.get("node_results", []) if n.get("status") == "ok"}
        added: list[dict] = []
        for link in links["used"]:
            for end in (link["source"], link["target"]):
                node_id = end.split(":", 1)[0]
                if end in documents or node_id not in self.node_urls or node_id in blocked:
                    continue
                if node_id not in available and node_id not in (state.get("routing", {}).get("subsidiaries") or []):
                    continue
                try:
                    summary = await self.call_node_tool(state["user_assertion"], node_id, "summarize",
                                                        {"document_id": end.split(":", 1)[1], "purpose": state["purpose"]})
                except Exception:
                    continue
                record = records.from_summary(summary)
                if record is not None:
                    added.append(record.model_dump())
                    documents.add(end)
        return {"relationships": links, "records": base + aggregates + added}

    # ── build, answer and check ─────────────────────────────────────────────
    async def build_answer(self, state: MeshQueryState) -> dict[str, Any]:
        recs = [EvidenceRecord.model_validate(r) for r in state.get("records", [])]
        withheld = [EvidenceRecord.model_validate(r) for r in state.get("withheld_records", [])]
        # The title of a real document that was held back goes to no model. The page lists it.
        from services import uploads
        named = [w for w in withheld if not uploads.is_real(w.document or w.evidence_id)]
        # An answer has to cite both ends of a link it writes about, so only a link with both ends in the evidence is given.
        held = {r.document for r in recs if r.document}
        links = [link for link in state.get("relationships", {}).get("used", []) if link["source"] in held and link["target"] in held]
        rels = [records.from_relationship(link) for link in links]
        routing = state.get("routing", {})
        labels = routing.get("concept_labels", {})
        explanation = (f"Method: {routing.get('method')}. Concepts: {', '.join(labels.get(c, c) for c in routing.get('concepts', [])) or 'none'}. "
                       f"Subsidiaries asked: {', '.join(routing.get('subsidiaries', [])) or 'none'}.")
        built = builder.build(state["question"], state["purpose"], state.get("company", ""), explanation, rels, recs, named)
        context = {"chars": built.chars, "omitted": built.omitted, "included": built.included, "skipped_reason": built.skipped_reason}
        calls = list(state.get("model_calls", []))
        outcome: dict[str, Any] = {"text": None, "status": "evidence_only", "reason": None, "checks": [], "cached": False}
        if not recs:
            released_any = any(n.get("results") for n in state.get("node_results", []))
            for_purpose = [w for w in withheld if w.rule_id == "R-PURPOSE-01"]
            if released_any:
                outcome["reason"] = "Every released record was set aside by the re-rank step, so no answer was written."
            elif for_purpose:
                # the documents exist, but their owners do not release them for this purpose: say what to try
                purpose = str(state["purpose"]).replace("_", " ")
                outcome["reason"] = (f"The documents that match are not shared for the purpose {purpose}. "
                                     "If the question has another purpose, ask it again with that purpose."
                                     if len(for_purpose) == len(withheld) else
                                     f"Some documents that match are not shared for the purpose {purpose}, and their owners "
                                     "keep the others back for other reasons. Another purpose may release the first ones.")
            else:
                outcome["reason"] = "No evidence was released for this question."
            return {"context": context, "answer": outcome, "model_calls": calls}
        if built.skipped_reason:
            outcome["reason"] = f"Answer step skipped: {built.skipped_reason}."
            return {"context": context, "answer": outcome, "model_calls": calls}
        if self.backend is None:
            outcome["reason"] = "No answer model is configured, so the evidence is shown alone."
            return {"context": context, "answer": outcome, "model_calls": calls}

        model = choice_for("answer").model
        key = bundle_key(state["question"], state["purpose"], state.get("company", ""), state.get("roles", []),
                         state.get("as_of"), recs, [r.evidence_id for r in rels], model, PROMPT_VERSION, named)
        partial = any(n.get("status") != "ok" for n in state.get("node_results", []))
        cached = ANSWER_CACHE.get(key)
        if cached is not None:
            return {"context": context, "answer": {**cached, "cached": True}, "model_calls": calls}

        call = self._caller(state, calls, recs)
        text = await asyncio.to_thread(write_answer, call, built.prompt)
        if text is None:
            outcome["reason"] = why_no_answer(calls[-1] if calls else {})
            return {"context": context, "answer": outcome, "model_calls": calls}

        also = {r["document"] or r["evidence_id"] for r in state.get("scope", {}).get("also_found", [])}
        conflicts = [(link["source"], link["target"]) for link in links if link["type"] == "CONFLICTS_WITH"]
        removed = [i for r in recs if r.suspicious for i in records.removed_instructions(r)]
        bundle_ids = set(built.included) | {r.document for r in recs if r.document} | {w.evidence_id for w in withheld}
        failures = check.run_checks(text, bundle_ids, also - bundle_ids, withheld, conflicts, removed, self.canaries)
        retried = False
        if failures:
            # One second try with each broken rule named, then the checks again. A second failure is shown in words.
            again = await asyncio.to_thread(write_answer, call, second_try(built.prompt, [check.fix_line(f) for f in failures[:6]]), again=True)
            retried = True
            if again is not None:
                second = check.run_checks(again, bundle_ids, also - bundle_ids, withheld, conflicts, removed, self.canaries)
                if len(second) <= len(failures):
                    text, failures = again, second
        outcome.update(checks=failures)
        if failures:
            outcome.update(status="check_failed", reason=check.plain_reason(failures, {r.document: r.title for r in recs if r.document and r.title}))
            from services.context.llm import audit
            audit({"event": "answer_check_failed", "trace_id": state.get("trace_id"), "rules": sorted({f["rule"] for f in failures}),
                   "retried": retried})
            return {"context": context, "answer": outcome, "model_calls": calls}
        outcome.update(text=text, status="answered", citations=builder.cited_ids(text))
        if not partial:
            ANSWER_CACHE.put(key, {k: v for k, v in outcome.items() if k != "cached"})
        return {"context": context, "answer": outcome, "model_calls": calls}


class _RuntimeView:
    """The two attributes context_tools reads, so the orchestrator can use it without the full runtime."""
    def __init__(self, mesh, orchestrator):
        self.mesh, self.orchestrator = mesh, orchestrator


def _assemble_results(state: MeshQueryState) -> dict[str, Any]:
    node_results = state.get("node_results", [])
    sources = [item for node in node_results for item in node.get("results", [])]
    withheld = [item for node in node_results for item in node.get("withheld", [])]
    unavailable = {"NODE_UNAVAILABLE", "AUTHENTICATION_FAILED"}
    if not node_results and not (state.get("routing", {}).get("subsidiaries")):
        status = "needs_node_choice"
    else:
        status = "partial" if any(node.get("status") in unavailable for node in node_results) else "ok"
    return {"sources": sources, "withheld": withheld, "status": status, "user_assertion": ""}


def _timed(name: str, fn):
    """Wrap a step so the state records its name and duration. This is the per-step trace of one question."""
    async def run(state: MeshQueryState) -> dict[str, Any]:
        started = time.perf_counter()
        with tracing.span(f"mesh.{name}", {"mesh.trace_id": state.get("trace_id"), "mesh.purpose": state.get("purpose")}):
            out = fn(state)
            result = await out if inspect.isawaitable(out) else out
        steps = list(state.get("steps", [])) + [{"step": name, "ms": round((time.perf_counter() - started) * 1000)}]
        return {**result, "steps": steps}
    return run


def build_mesh_graph(orchestrator: MeshOrchestrator):
    """The seven steps of one question, in a fixed order, compiled without a checkpointer.

    No checkpointer by design: a question is one short run with no pause for a person and nothing to resume, and a
    checkpointer would persist the evidence text outside the owning node's control. What is kept instead: one trace
    ID through every audit line, one model_call event per model step with its prompt version, and the steps list
    with the duration of each step in the response."""
    graph = StateGraph(MeshQueryState)
    graph.add_node("resolve", _timed("resolve", orchestrator.resolve))
    graph.add_node("route", _timed("route", orchestrator.route))
    graph.add_node("fan_out", _timed("fan_out", orchestrator.fan_out))
    graph.add_node("scope", _timed("scope", orchestrator.scope))
    graph.add_node("expand", _timed("expand", orchestrator.expand))
    graph.add_node("build_answer", _timed("build_answer", orchestrator.build_answer))
    graph.add_node("assemble", _timed("assemble", _assemble_results))
    graph.set_entry_point("resolve")
    for a, b in (("resolve", "route"), ("route", "fan_out"), ("fan_out", "scope"), ("scope", "expand"),
                 ("expand", "build_answer"), ("build_answer", "assemble")):
        graph.add_edge(a, b)
    graph.add_edge("assemble", END)
    return graph.compile()


def new_trace_id() -> str:
    return str(uuid.uuid4())


def create_orchestrator(settings: Settings, mesh: MeshGraph | None = None, backend: ChatBackend | None = None,
                        canaries: list[str] | None = None) -> MeshOrchestrator:
    node_urls = {n.node_id: n.url for n in registered_nodes()}
    return MeshOrchestrator(node_urls, PocNodeTokenProvider(settings, dict(node_urls)), MCPNodeTransport(), mesh=mesh,
                            backend=backend, app_env=settings.app_env, canaries=canaries or [])
