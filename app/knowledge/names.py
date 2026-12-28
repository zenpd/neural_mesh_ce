"""One way to compare names: small letters, letters and digits only, a plural counts as its singular.

The mesh resolves the names of concepts with it, a node finds the search names of a course session in a question with it,
and the pack builder finds the group concept with the name of a session's subject."""
from __future__ import annotations

import re


def norm_tokens(text: str) -> list[str]:
    text = text.lower().replace("/", " ").replace("-", " ")
    out = []
    for t in re.findall(r"[a-z0-9]+", text):
        if len(t) > 3 and t.endswith("s") and not t.endswith("ss"):
            t = t[:-1]
        out.append(t)
    return out


def phrase_in(phrase: list[str], tokens: list[str]) -> bool:
    n = len(phrase)
    return n > 0 and any(tokens[i:i + n] == phrase for i in range(len(tokens) - n + 1))
