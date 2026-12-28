"""Strip email addresses and phone numbers from a typed question before it is sent or logged, and from the text of a
course before it is kept."""
from __future__ import annotations

import re

# Each part has a limit, so a long text without an @ costs little. The one pattern for an e-mail address in this application.
EMAIL = re.compile(r"[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){1,8}")
PHONE = re.compile(r"(?<![\w-])\+?\d[\d ()-]{7,}\d(?![\w-])")


PHONE_DIGITS = range(10, 16)  # a phone number with its area code has 10 to 15 digits. "2024-2025" and "8000-9000" have 8


def _is_phone(found: re.Match) -> bool:
    return sum(c.isdigit() for c in found.group(0)) in PHONE_DIGITS


def strip_contact_details(text: str) -> tuple[str, int]:
    count = len(EMAIL.findall(text)) + sum(map(_is_phone, PHONE.finditer(text)))
    text = EMAIL.sub("[email removed]", text)
    text = PHONE.sub(lambda found: "[number removed]" if _is_phone(found) else found.group(0), text)
    return text, count


# In a document only what is written as a phone number: with a country code, ten digits with at most one break, or an Indian
# number with its leading 0 (eleven digits: the area code of 2 to 4 digits and the rest, or a mobile number). A slide holds
# dates, versions and rows of numbers, and the wider pattern of a question would take those for phone numbers.
_GAP = r"(?: - |[ -])?"
_WITH_ZERO = (rf"(?:\(0[1-9]\d\)|0[1-9]\d){_GAP}\d{{4}}{_GAP}\d{{4}}|(?:\(0[1-9]\d\d\)|0[1-9]\d\d){_GAP}\d{{3}}{_GAP}\d{{4}}"
              rf"|(?:\(0[1-9]\d{{3}}\)|0[1-9]\d{{3}}){_GAP}\d{{3}}{_GAP}\d{{3}}|0[6-9]\d{{4}}{_GAP}\d{{5}}")
PHONE_IN_TEXT = re.compile(rf"(?<![\w.+-])(?:\+\d[\d ().-]{{7,}}\d|\d{{5}}[ -]?\d{{5}}|{_WITH_ZERO})(?![\w-]|\.\d)")


def strip_from_document(text: str) -> tuple[str, int]:
    text, mails = EMAIL.subn("[email removed]", text)
    text, phones = PHONE_IN_TEXT.subn("[number removed]", text)
    return text, mails + phones


def has_contact_details(text: str) -> bool:
    return bool(EMAIL.search(text)) or any(map(_is_phone, PHONE.finditer(text)))
