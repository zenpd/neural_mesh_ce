"""Answer step: the model writes from the evidence records only, citing evidence IDs."""
from __future__ import annotations

import re

from services.context import policy, prompts

PROMPT_VERSION = prompts.load("answer").version
NO_EVIDENCE = "[NOT IN EVIDENCE]"


# "It comes first. [ceat:E-03-01]": some models write the source after the full stop
_SOURCE_AFTER_STOP = re.compile(r"([.!?])([\"\u201d\u2019]?)[ \t]+((?:\[[a-z]+:[^\]\s]+\][ \t]*)+)(?=[\n\"\u201cA-Z]|$)")
_A_SOURCE = re.compile(r"\[[a-z]+:[^\]\s]+\]")


def sources_inside(text: str) -> str:
    """A source that stands right after the full stop is moved into the sentence before it, when that sentence has none:
    "It comes first [ceat:E-03-01]." The check and the page then read it as the source of the sentence it belongs to,
    and a correct answer is not refused, which would call the stronger model for nothing."""
    def move(m: re.Match) -> str:
        sentence = re.split(r"(?<=[.!?\]])\s+", text[: m.start()])[-1]
        if _A_SOURCE.search(sentence):
            return m.group(0)
        after = "" if m.end() >= len(text) or text[m.end()] == "\n" else " "
        return f"{m.group(2)} {m.group(3).strip()}{m.group(1)}{after}"
    return _SOURCE_AFTER_STOP.sub(move, text)


# "The cost of the pilot is not given in the evidence." The part before "is" names one thing. With a verb, a comma or an
# "and" it says something else too, and a statement needs a source: "The guard was removed, but the reason is not given in
# the records." So does what happened: "The contractor was not named in the records."
_SAYS_MISSING = re.compile(
    r"^(?P<what>(?!.*[,;:].*)(?!.*\b(?:and|but|or|when|while|if|because|although|which|that|who|was|were|has|have|had|(?:is|are)\b.*\b(?:is|are))\b)"
    r"[^.\[\]]{3,160}?)\s(?:is|are)\s(?:not|nowhere)\s"
    r"(?:(?:given|stated|mentioned|provided|included|specified|described|covered|found)\s)?"
    r"(?:in|by)\s(?:any\sof\s)?(?:the\s|these\s|this\s)?(?:given\s|provided\s|available\s)?(?:evidence|records|documents)[.\s]*$", re.IGNORECASE)


def missing_said_once(text: str) -> str:
    """A sentence without a source that only says what the evidence does not hold gets the one form there is for it, and
    goes when the answer names the same thing in that form already. As with sources_inside, a correct answer is not
    refused."""
    from services.context.check import sentences
    names = lambda what: set(re.findall(r"\w+", what.lower())) - {"the", "a", "an", "of", "for", "in", "on", "and"}  # noqa: E731
    given, out = sentences(text), []
    named = [names(s.removeprefix(NO_EVIDENCE)) for s in given if s.startswith(NO_EVIDENCE)]
    for sentence in given:
        found = None if _A_SOURCE.search(sentence) or sentence.startswith(NO_EVIDENCE) else _SAYS_MISSING.match(sentence)
        if found is None:
            out.append(sentence)
        elif not any(names(found["what"]) <= other or other <= names(found["what"]) for other in named):
            out.append(f"{NO_EVIDENCE} {found['what'][0].upper()}{found['what'][1:]}.")
            named.append(names(found["what"]))
    return text if out == given else " ".join(out)


def second_try(context_prompt: str, broken: list[str]) -> str:
    """What the model gets when its first answer broke rules of the check, each said in ``broken``."""
    return (f"{context_prompt}\n\nYour first answer broke these rules. Write the whole answer again and keep every rule:\n"
            + "\n".join(f"- {line}" for line in broken))


def why_no_answer(call: dict) -> str:
    """Why no answer was written, for the person who asked. ``call`` is the event of the model call that did not give
    one. Its technical reason stands in the central log."""
    decision, reason = call.get("decision"), call.get("reason")
    if decision == "blocked_by_policy":
        why = {policy.REAL_DATA: "some of these documents are real company data, and the AI model in use may not read real data",
               policy.CONFIDENTIAL: "some of these documents are confidential, and the AI model in use may not read them",
               }.get(str(reason), "the AI model in use may not read these documents")
    elif decision == "skipped_by_budget":
        why = "the documents found are too long to be read at once"
    else:
        why = "the AI model did not answer"
    return f"No answer was written, because {why}. The documents are listed below."


def system_prompt() -> str:
    return prompts.load("answer").text


def answer(call_model, context_prompt: str, again: bool = False) -> str | None:
    """again: the second try, after the first answer broke a rule of the check. The policy file may name a stronger model
    for it (step "answer_again"), so the low-cost model writes and the stronger one is called only when it is needed."""
    step = "answer_again" if again and "answer_again" in policy.policy()["steps"] else "answer"
    text = call_model(step, system_prompt(), context_prompt, prompt_version=PROMPT_VERSION)
    return None if text is None else missing_said_once(sources_inside(text))
