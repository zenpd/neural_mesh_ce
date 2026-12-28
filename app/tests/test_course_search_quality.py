"""How often the right session is found, on 34 questions with a course and 12 without one (tests/fixtures/courses). A
change of the search, of the passages or of a model that lowers the quality fails here. Both local models are needed."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from knowledge import courses, embedder, reranker
from mcp_nodes.auth import CallerContext
from mcp_nodes.server import find_courses_node, load_node_config

DATA = json.loads((Path(__file__).parent / "fixtures" / "courses" / "sample_courses.json").read_text(encoding="utf-8"))
PERSON = CallerContext("q", "zensar", frozenset({"group_user"}), "learning")
pytestmark = pytest.mark.skipif(not (embedder.available() and reranker.available()), reason="a local model is missing (python -m scripts.get_reranker)")


@pytest.fixture(scope="module")
def node():
    numbers = []
    for pack in DATA["courses"]:
        number = int(pack["pack"]["pack_id"].rsplit("-", 1)[1])
        assert courses.problems(pack, "zensar", number) == []
        courses.put("zensar", number, {"synthetic": True, "pack": pack})
        numbers.append(number)
    yield load_node_config("zensar")
    for number in numbers:
        courses.drop("zensar", number)


def _hits(node, question: str) -> list[dict]:
    return find_courses_node(node, PERSON, question, None, limit=10)["hits"]


def test_the_right_session_comes_first_and_is_sure(node):
    first = three = sure = 0
    for q in DATA["questions"]:
        hits = _hits(node, q["question"])
        at = next((i for i, h in enumerate(hits) if int(h["id"].rsplit("-", 1)[1]) in q["sessions"]), None)
        first += at == 0
        three += at is not None and at < 3
        sure += at is not None and hits[at]["match"] == "sure"
    assert (first >= 31, three == 34, sure >= 28) == (True, True, True), f"first {first}, in the first three {three}, sure {sure} of 34"


def test_a_question_without_a_course_never_gets_a_sure_one(node):
    wrong = [(q, h["id"], h["score"]) for q in DATA["questions_without_a_course"] for h in _hits(node, q) if h["match"] == "sure"]
    assert wrong == []
