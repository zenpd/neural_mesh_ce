"""Test cases for every instruction to the AI model (config/prompts, listed in services/context/prompts.py).

    python -m evaluations.instructions                  every case with its recorded answer. No model is called, nothing costs
    python -m evaluations.instructions answer --live    asks the model for the cases of "answer" that have no recording for
                                                        this instruction and this input, and keeps the answers
    python -m evaluations.instructions --live --most 5  stops before the sixth call

A case runs the real step of the application on a fixed, invented input, and code decides whether the result is right. The
answer of the model is kept with the fingerprint of what was sent. When somebody changes an instruction, its recordings no
longer fit, the tests say so, and only the cases of this instruction are asked again: two to four calls to the small model.
The model is the one the policy file names for the step (config/model_policy.json).
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import tempfile
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import networkx as nx
import yaml

from contracts.evidence import EvidenceRecord, RelationshipRef
from services.context import builder, check, prompts, scoping
from services.context import answer as answer_step
from services.context.llm import ModelBackend, make_caller

CASES = Path(__file__).resolve().parent / "instruction_cases"
RECORDED = CASES / "recorded"
TODAY = date(2026, 12, 28)  # the day the evidence is read on, fixed so that the input of a case stays the same


class Recorded:
    """The model of one case: the recorded answers, and with ``model`` the model itself where none fits."""

    def __init__(self, kept: dict[str, dict], model: Any = None, most: int = 0) -> None:
        self.kept, self.model, self.most = kept, model, most
        self.used: dict[str, dict] = {}
        self.missing = self.calls = 0

    def complete(self, choice: Any, system: str, user: str) -> tuple[str, int, int]:
        key = hashlib.sha256(json.dumps([system, user]).encode()).hexdigest()[:24]
        entry = self.used.get(key) or self.kept.get(key)
        if entry is None and (self.model is None or self.calls >= self.most):
            self.missing += 1
            raise LookupError("no recorded answer")
        if entry is None:
            text, tokens_in, tokens_out = self.model.complete(choice, system, user)
            self.calls += 1
            entry = {"model": choice.model, "on": date.today().isoformat(), "tokens": [tokens_in, tokens_out], "answer": text}
        self.used[key] = entry
        return entry["answer"], *entry["tokens"]


# ── the steps, each run as the application runs it ──────────────────────────
def _caller(backend: Any) -> Callable:
    return make_caller(backend, app_env="development", trace_id="instruction-case", sensitivities=set(), all_synthetic=True, calls=[])


def _records(items: list[dict], decision: str = "ALLOWED") -> list[EvidenceRecord]:
    return [EvidenceRecord(evidence_id=x["id"], kind="chunk" if x.get("text") else "metadata", node=x["id"].split(":")[0], document=x["id"], title=x["title"],
                           text=x.get("text"), citation=x["id"], version="2026-11", mode="RAG", decision=decision, reason=x.get("reason"),
                           datapoint=x["id"].rsplit("-", 1)[0]) for x in items]


def _bundle(given: dict) -> tuple[str, Callable[[str | None], dict]]:
    """What the answer step sends, and the check of what comes back."""
    records, held = _records(given["evidence"]), _records(given.get("withheld", []), "BLOCKED_BY_POLICY")
    links = [EvidenceRecord(evidence_id=f"rel:{n}", kind="relationship", node="group", title=x["type"], citation=f"rel:{n}",
                            relationship=RelationshipRef(id=f"rel:{n}", **x)) for n, x in enumerate(given.get("links", []))]
    built = builder.build(given["question"], "problem_solving", "zensar", "Method: graph.", links, records, held, today=TODAY)
    conflicts = [(x["source"], x["target"]) for x in given.get("links", []) if x["type"] == "CONFLICTS_WITH"]
    ids = {r.evidence_id for r in records + held + links}

    def read(text: str | None) -> dict:
        broken = check.run_checks(text, ids, set(), held, conflicts, [], []) if text else []
        return {"text": text, "broken_rules": [check.fix_line(f) for f in broken], "sentences": check.sentences(text) if text else []}
    return built.prompt, read


def answer(given: dict, backend: Any) -> dict:
    prompt, read = _bundle(given)
    return read(answer_step.answer(_caller(backend), prompt))


def answer_again(given: dict, backend: Any) -> dict:
    prompt, read = _bundle(given)
    broken = read(given["first_answer"])["broken_rules"]
    return {**read(answer_step.answer(_caller(backend), answer_step.second_try(prompt, broken), again=True)), "first_broke": broken}


def rerank(given: dict, backend: Any) -> dict:
    documents = {x["id"]: _records([x]) for x in given["documents"]}
    scope = scoping.rerank(given["question"], documents, _caller(backend))
    return {"kept": list(scope.selected), "set_aside": list(scope.also_found), "how": scope.rerank}


def classify(given: dict, backend: Any) -> dict:
    from services.neuralmesh import MeshOrchestrator
    graph = nx.MultiDiGraph()
    for company, profile in given["companies"].items():
        graph.add_node(f"org:{company}", type="Subsidiary", profile=profile)
    mesh = SimpleNamespace(graph=graph)
    return asyncio.run(MeshOrchestrator(dict.fromkeys(given["companies"], ""), None, None, mesh=mesh, backend=backend)._classify({"question": given["question"]}))


def kind(given: dict, backend: Any) -> dict:
    from services import upload_kind, uploads
    return upload_kind.detect(given["title"], given["file"], given["text"], uploads.KINDS, call_model=_caller(backend))


def map(given: dict, backend: Any) -> dict:  # noqa: A001 - the name of the step in the model policy
    from services import upload_suggest, uploads
    upload_suggest._CACHE.clear()
    candidates = [{"id": c, "label": label, "found_by": how} for c, (label, how) in given["concepts"].items()]
    labels = {c["id"]: c["label"] for c in candidates}
    return upload_suggest.confirm(_caller(backend), given["file"], given["title"], given["text"], candidates, given["graphs"], uploads.KINDS,
                                  lambda c: labels.get(c, c), "case") or {}


def extract(given: dict, backend: Any) -> dict:
    from services import graph_extract
    graph = nx.MultiDiGraph()
    for concept, label in given.get("known", {}).items():
        graph.add_node(concept, type="Concept", label=label)
    people: list[dict] = []
    stated: list[dict] = []
    things, links, note = graph_extract.model_part(SimpleNamespace(mesh=SimpleNamespace(graph=graph)), "zensar", given["text"], list(given.get("known", {})),
                                                   _caller(backend), title=given["title"], people=people, stated=stated)
    names = {**given.get("known", {}), **{t["id"]: t["name"] for t in things}}
    return {"things": [f"{t['name']} ({t['type']})" for t in things], "links": [f"{names[x['source']]} {x['type']} {names[x['target']]}" for x in links],
            "people": [p.get("name") for p in people], "statements": [f"{s.get('kind')}: {s.get('name')}" for s in stated], "note": note}


def verify(given: dict, backend: Any) -> dict:
    from services import graph_extract
    said = graph_extract.link_verdicts(_caller(backend), given["links"])
    return {**{ref: v["verdict"] for ref, v in said.items()}, "worth_keeping": [ref for ref, v in said.items() if v["keep"]]}


def describe(given: dict, backend: Any) -> dict:
    from services import graph_describe
    text = graph_describe.paragraph(_caller(backend), given["facts"])
    return {"text": text, "sentences": check.sentences(text or "")}


def choose(given: dict, backend: Any) -> dict:
    from services import graph_describe
    graphs = [{"id": f"g-{n}", "name": g["name"], "description": g["description"], "held": g.get("holds", [])} for n, g in enumerate(given["graphs"])]
    titles = {f"g-{n}": g.get("inputs", []) for n, g in enumerate(given["graphs"])}
    said = graph_describe.ask_which(given["question"], graphs, titles, _caller(backend))
    return {"intent": said["intent"], "graphs": [g["name"] for g in said["chosen"] or said["close"]], "suggestions": said["suggestions"], "understood_as": said["understood_as"]}


def graph_answer(given: dict, backend: Any) -> dict:
    from services import context_graph_ingest as ingested
    nodes = [{"ref": f"N{n}", "name": name, "type": kind_, "properties": {}} for n, (name, kind_) in enumerate(given["nodes"].items(), 1)]
    edges = [{"ref": f"E{n}", "text": text, "properties": {}} for n, text in enumerate(given["edges"], 1)]
    texts = [{"ref": f"P{n}", **p} for n, p in enumerate(given.get("passages", []), 1)]
    system, user = ingested.prompt(given["question"], nodes, edges, texts)
    text = _caller(backend)("answer", system, user, prompts.load("graph_answer").version)
    said, dropped = ingested.checked_answer(ingested.plain(text), {x["ref"] for x in nodes + edges + texts})
    return {"text": said, "sentences_without_a_source": dropped}


def help(given: dict, backend: Any) -> dict:  # noqa: A001 - the name of the step in the model policy
    from services import help_chat
    sections = [(1.0, help_chat.Section("help_kb/guide.md", "Guide", s["heading"], s["text"])) for s in given["sections"]]
    system, user = help_chat.build_prompt(given["question"], given.get("before", []), given.get("page"), sections)
    return {"text": backend.complete(help_chat.help_model_choice(), system, user)[0].replace("*", "")}  # bold marks may stand inside a name


STEPS: dict[str, Callable[[dict, Any], dict]] = {f.__name__: f for f in (
    answer, answer_again, rerank, classify, kind, map, extract, verify, describe, choose, graph_answer, help)}


# ── what a case expects ─────────────────────────────────────────────────────
def _flat(value: Any) -> str:
    return (value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)).casefold()


def _size(value: Any) -> int:
    return len(value.split()) if isinstance(value, str) else len(value or [])


CONDITIONS: dict[str, Callable[[Any, Any], bool]] = {
    "is": lambda value, wanted: value == wanted,
    "has": lambda value, wanted: all(str(w).casefold() in _flat(value) for w in wanted),
    "has_one_of": lambda value, wanted: any(str(w).casefold() in _flat(value) for w in wanted),
    "lacks": lambda value, wanted: not any(str(w).casefold() in _flat(value) for w in wanted),
    "at_least": lambda value, wanted: _size(value) >= wanted,  # words of a text, entries of a list
    "at_most": lambda value, wanted: _size(value) <= wanted,
}


def problems(result: dict, expect: dict[str, dict]) -> list[str]:
    return [f"{field}: {name} {wanted!r}, and it is {result.get(field)!r}" for field, conditions in expect.items()
            for name, wanted in conditions.items() if not CONDITIONS[name](result.get(field), wanted)]


def load(step: str) -> dict:
    return yaml.safe_load((CASES / f"{step}.yaml").read_text(encoding="utf-8"))


def recorded(step: str) -> dict[str, dict]:
    path = RECORDED / f"{step}.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def run(step: str, case: dict, kept: dict[str, dict], model: Any = None, most: int = 0) -> tuple[list[str], Recorded]:
    """What is wrong with the result of one case, and the answers it used."""
    said = Recorded(kept, model, most)
    try:
        result = STEPS[step](case["given"], said)
    except LookupError:
        result = {}
    if said.missing:
        return [f"The instruction or the input changed, so the recorded answer does not fit. Run: python -m evaluations.instructions {step} --live"], said
    return problems(result, case["expect"]), said


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("steps", nargs="*", metavar="step", help=", ".join(STEPS))
    parser.add_argument("--live", action="store_true", help="ask the model where no recorded answer fits")
    parser.add_argument("--most", type=int, default=12, help="calls at most in one run (12)")
    args = parser.parse_args()
    unknown = set(args.steps) - set(STEPS)
    if unknown:
        parser.error(f"unknown: {', '.join(sorted(unknown))}. Steps: {', '.join(STEPS)}")
    if not args.live:  # nothing is called, so nothing goes into the log of the model calls
        os.environ["NEURALMESH_CENTRAL_AUDIT"] = str(Path(tempfile.mkdtemp()) / "audit.jsonl")
    model, calls, wrong, tokens = ModelBackend() if args.live else None, 0, 0, [0, 0]
    for step in args.steps or STEPS:
        kept, used = recorded(step), {}
        for case in load(step)["cases"]:
            found, said = run(step, case, kept, model, args.most - calls)
            calls += said.calls
            used |= said.used
            for entry in said.used.values() if said.calls else []:
                tokens = [a + b for a, b in zip(tokens, entry["tokens"])]
            wrong += bool(found)
            print(f"{'ok   ' if not found else 'WRONG'} {step}: {case['name']}" + "".join(f"\n        {p}" for p in found))
        if args.live and used != kept:  # answers of earlier instructions go
            RECORDED.mkdir(exist_ok=True)
            (RECORDED / f"{step}.json").write_text(json.dumps(used, indent=1, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
    print(f"{wrong} wrong. {calls} calls to a model" + (f", {tokens[0]:,} tokens sent and {tokens[1]:,} written" if calls else ""))
    return 1 if wrong else 0


if __name__ == "__main__":
    raise SystemExit(main())
