"""Every instruction to the AI model against its test cases, with the recorded answers of the model. Nothing is called.

A case that fails with "the recorded answer does not fit" says that somebody changed an instruction or what goes with it.
Then only this one is asked again: python -m evaluations.instructions <step> --live
"""
from __future__ import annotations

import json
import re

import pytest

from evaluations import instructions
from services.context import prompts
from services.context.answer import missing_said_once
from services.context.policy import policy

CASES = [(step, case) for step in instructions.STEPS for case in instructions.load(step)["cases"]]


@pytest.mark.parametrize("step, case", CASES, ids=[f"{step}: {case['name']}" for step, case in CASES])
def test_the_step_does_what_its_case_expects(step, case):
    found, said = instructions.run(step, case, instructions.recorded(step))
    assert not found, "\n".join(found)
    assert said.calls == 0


def test_every_instruction_has_cases_and_says_what_it_takes_and_gives():
    assert set(prompts.FILES) | {"answer_again"} == set(instructions.STEPS)
    for step in instructions.STEPS:
        sheet = instructions.load(step)
        assert all(len(sheet[k]) > 20 for k in ("does", "takes", "gives", "never")) and sheet["cases"], step


def test_every_step_uses_the_newest_version_of_its_instruction():
    for step, name in prompts.FILES.items():
        stem, version = re.fullmatch(r"(.+)_v(\d+)\.txt", name).groups()
        newest = max(int(re.search(r"_v(\d+)$", p.stem)[1]) for p in prompts.PROMPTS_DIR.glob(f"{stem}_v*.txt"))
        assert int(version) == newest, step


def test_the_recordings_hold_nothing_that_no_case_uses():
    for step in instructions.STEPS:
        kept, used = instructions.recorded(step), set()
        for case in instructions.load(step)["cases"]:
            used |= set(instructions.run(step, case, kept)[1].used)
        assert used == set(kept), step


def test_the_answers_come_from_the_models_of_the_policy_file():
    """The small model for every step, and the large one for the second try of an answer only."""
    steps = policy()["steps"]
    for step in instructions.STEPS:
        model = steps.get(step, steps["answer"])["model"]
        assert {"azure-small": "gpt-5.4-mini", "azure-dev": "gpt-6.1-sol"}[model] in {e["model"] for e in instructions.recorded(step).values()}, step


def test_a_case_without_a_fitting_recording_says_what_to_do_and_calls_nobody():
    step, case = CASES[0]
    found, said = instructions.run(step, case, {})
    assert said.calls == 0 and f"evaluations.instructions {step} --live" in found[0]


def test_a_live_run_stops_at_its_limit():
    class Model:
        asked = 0

        def complete(self, choice, system, user):
            self.asked += 1
            return "[]", 1, 1
    model = Model()
    step, case = next((s, c) for s, c in CASES if s == "rerank")
    assert instructions.run(step, case, {}, model, most=1)[1].calls == 1
    assert instructions.run(step, case, {}, model, most=0)[1].calls == 0 and model.asked == 1


@pytest.mark.parametrize("text, wanted", [
    ("The cost of the pilot is not given in the evidence. It ran ten weeks [zensar:C-05-02].", "[NOT IN EVIDENCE] The cost of the pilot. It ran ten weeks [zensar:C-05-02]."),
    ("The cost is not given in the evidence. [NOT IN EVIDENCE] The cost. It ran ten weeks [zensar:C-05-02].", "[NOT IN EVIDENCE] The cost. It ran ten weeks [zensar:C-05-02]."),
    ("The start date is not in the evidence. [NOT IN EVIDENCE] The cost.", "[NOT IN EVIDENCE] The start date. [NOT IN EVIDENCE] The cost."),  # two things are missing
    ("The valve is not closed at night.", "The valve is not closed at night."),  # a claim without a source stays one, and the check refuses it
    ("[NOT IN EVIDENCE] The cost. The operator was not shown the lockout records.", "[NOT IN EVIDENCE] The cost. The operator was not shown the lockout records."),
    ("The contractor has not submitted the required documents.", "The contractor has not submitted the required documents."),
    ("The guard was removed, but the reason is not stated in the records.", "The guard was removed, but the reason is not stated in the records."),
    ("Ramesh bypassed the interlock and the bypass is not described in the records.", "Ramesh bypassed the interlock and the bypass is not described in the records."),
    ("The contractor was not named in the records.", "The contractor was not named in the records."),
    ("The training was not recorded in the shift records.", "The training was not recorded in the shift records."),
    ("The lot is not released before the laboratory has the documents.", "The lot is not released before the laboratory has the documents."),
    ("The form is not kept in the records [ceat:E-03-01].", "The form is not kept in the records [ceat:E-03-01].")])
def test_a_sentence_about_what_is_missing_gets_its_one_form(text, wanted):
    assert missing_said_once(text) == wanted


def test_what_is_recorded_holds_no_secret_and_no_address():
    for step in instructions.STEPS:
        text = json.dumps(instructions.recorded(step))
        assert "@" not in text and "eyJ" not in text and "azure.com" not in text
