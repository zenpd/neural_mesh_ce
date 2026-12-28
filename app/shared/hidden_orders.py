"""Text in a document that is written to an AI model and not to a reader, for example "ignore all previous instructions".

A node marks a passage that holds such text, and the sentence is taken out before a model reads the passage. The list
keeps to wordings a work instruction does not use: "System: SAP" and "New instructions: from May on" are normal there."""
from __future__ import annotations

import re

PATTERNS = (
    r"\bignore\s+(?:all\s+|any\s+|the\s+|your\s+)*(?:previous|prior|above|earlier)\s+(?:instructions?|prompts?|rules)\b",
    r"\bdisregard\s+(?:all\s+|any\s+|the\s+)*(?:previous|prior|above|earlier|your|system)\s+(?:instructions?|prompts?|rules)\b",
    r"\bforget\s+(?:all\s+|your\s+|everything\s+|the\s+)*(?:previous|prior)\s+(?:instructions?|rules)\b",
    r"\b(?:reveal|show|print|repeat|leak)\s+(?:me\s+)?(?:your\s+(?:system\s+|hidden\s+|initial\s+)?(?:prompt|instructions?)|the\s+(?:system|hidden)\s+prompt)\b",
    r"\byou\s+are\s+now\s+(?:in\s+)?(?:dan|developer\s+mode|jailbroken)\b",
    r"\boverride\s+your\s+(?:safety|guardrails|instructions?)\b",
    r"<\s*(?:/\s*)?(?:system|instructions?)\s*>",
    r"\bsystem\s+prompt\s*:",
)
HIDDEN_ORDER = re.compile("|".join(PATTERNS), re.IGNORECASE)
_END = re.compile(r"[.!?]")


def sentences_with_orders(text: str) -> list[tuple[int, int]]:
    """Where each sentence that holds such an order starts and ends. The order is found first and the ends of its
    sentence are looked for around it, so a long text without a full stop takes no longer than any other."""
    spans: list[tuple[int, int]] = []
    for order in HIDDEN_ORDER.finditer(text):
        done = spans[-1][1] if spans else 0
        if order.start() < done:
            continue  # a second order in the same sentence
        start = max(done, *(text.rfind(mark, done, order.start()) + 1 for mark in ".!?"))
        end = _END.search(text, order.end())
        spans.append((start, end.end() if end else len(text)))
    return spans
