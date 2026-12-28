"""The catalogue items of courses (config/course_items.yaml) and the ids of courses.

``zensar:course-208`` is a course, ``zensar:course-208-item-1869`` one entry of its plan: a session, a deck or a lab. The
numbers are those of the application that sent the course, so it finds its own entry again."""
from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

DOMAIN = "courses"
FIND = "FIND"  # the mode of a passage that is searched and never handed out. No sharing rule allows it
ITEMS_PATH = Path(__file__).resolve().parents[1] / "config" / "course_items.yaml"
_ID = re.compile(r"^(?P<node>[a-z][a-z0-9]*):course-(?P<course>[1-9][0-9]*)(?:-item-(?P<item>[1-9][0-9]*))?$")


@lru_cache(maxsize=1)
def items() -> dict[str, dict[str, Any]]:
    """The items by code, each with its full rule."""
    raw = yaml.safe_load(ITEMS_PATH.read_text(encoding="utf-8"))
    return {code: {**raw["common"], **item} for code, item in raw["items"].items()}


def is_course_item(datapoint: str | None) -> bool:
    """Whether a code (T-02) or a datapoint id (zensar:T-02) is one of the course items."""
    return (datapoint or "").rsplit(":", 1)[-1] in items()


def named_in(text: str) -> bool:
    """Whether a text names a course, an entry of one, a subject of one, a link of one or an item of courses by its id."""
    return bool(re.search(rf"[:/]course-[0-9]|:topic/{DOMAIN}/|\.{DOMAIN}/|:(?:{'|'.join(map(re.escape, items()))})(?![A-Za-z0-9])", text))


def numbers(entity_id: str | None) -> tuple[int, int | None] | None:
    """(number of the course, number of the entry of its plan or None) of a course id, None for any other id."""
    found = _ID.fullmatch(entity_id or "")
    if not found:
        return None
    return int(found["course"]), int(found["item"]) if found["item"] else None


def course_id(node: str, number: int) -> str:
    return f"{node}:course-{number}"


def course_of(entity_id: str | None) -> str | None:
    """The id of the course an entry belongs to, None for an id that is not of a course."""
    found = _ID.fullmatch(entity_id or "")
    return course_id(found["node"], int(found["course"])) if found else None
