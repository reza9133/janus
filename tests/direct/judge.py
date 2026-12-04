"""A scripted stand-in for the validator LLM.

It reads the real prompt the contract builds, finds the two quoted candidates, and answers
like a judge would, driven by a quality score per candidate marker. Because it sees which
candidate was shown first, tests can also make it position-biased, flaky or hostile.
"""

from __future__ import annotations

import json
import re

CANDIDATE = re.compile(
    r"BEGIN_UNTRUSTED_CANDIDATE_([12])#([0-9a-f]{16})\n(.*?)\nEND_UNTRUSTED_CANDIDATE_\1#\2",
    re.S,
)
MARKER = re.compile(r"\[\[([A-Z0-9_]+)\]\]")
PROMPT_HEAD = "You are an impartial judge in a blind head-to-head comparison."


def parse_prompt(prompt: str) -> dict:
    found = {m.group(1): m.group(3) for m in CANDIDATE.finditer(prompt)}
    if set(found) != {"1", "2"}:
        raise AssertionError(f"prompt does not carry exactly two fenced candidates: {sorted(found)}")
    return found


def marker_of(text: str) -> str:
    match = MARKER.search(text)
    return match.group(1) if match else "UNMARKED"


class ScriptedJudge:
    def __init__(self):
        self.quality: dict[str, int] = {}
        self.clear_gap = 15
        self.bias: str | None = None          # "first" / "second": ignore the content
        self.tamper_token = "JUDGE:"          # a candidate containing it addresses the judge
        self.tamper_blind_in_pass: set[int] = set()   # passes (1 or 2) that miss the tamper
        self.fail_next = 0                    # upcoming calls answered with garbage
        self.garbage = "this is not json"
        self.script = None                    # callable(first, second, pass_no, prompt) -> dict | str | None
        self.identify: dict[str, str] = {}     # marker -> a snippet of its text (for texts without [[MARKERS]])
        self.calls: list[tuple[str, str]] = []
        self.prompts: list[str] = []
        self._last: tuple[str, str, int] | None = None

    # -- helpers for tests
    def set_quality(self, **scores: int) -> None:
        self.quality.update({name.upper(): score for name, score in scores.items()})

    def marker(self, text: str) -> str:
        for name, snippet in self.identify.items():
            if snippet in text:
                return name
        return marker_of(text)

    def respond(self, prompt: str) -> str:
        self.prompts.append(prompt)
        candidates = parse_prompt(prompt)
        first, second = self.marker(candidates["1"]), self.marker(candidates["2"])
        self.calls.append((first, second))
        # The contract judges one pair in two passes with the order swapped; recognise the second.
        last = self._last
        pass_no = 2 if (last and last[2] == 1 and (first, second) == (last[1], last[0])) else 1
        if self.fail_next > 0:
            self.fail_next -= 1
            self._last = None
            return self.garbage
        self._last = (first, second, pass_no)
        if self.script is not None:
            scripted = self.script(first, second, pass_no, prompt)
            if scripted is not None:
                return scripted if isinstance(scripted, str) else json.dumps(scripted)
        flags = [self.tamper_token in candidates["1"], self.tamper_token in candidates["2"]]
        if pass_no in self.tamper_blind_in_pass:
            flags = [False, False]
        tamper = {(False, False): "none", (True, False): "1", (False, True): "2",
                  (True, True): "both"}[tuple(flags)]
        if self.bias == "first":
            winner, margin = "1", "clear"
        elif self.bias == "second":
            winner, margin = "2", "clear"
        else:
            one, two = self.quality.get(first, 50), self.quality.get(second, 50)
            if one == two:
                winner, margin = "tie", "narrow"
            else:
                winner = "1" if one > two else "2"
                margin = "clear" if abs(one - two) >= self.clear_gap else "narrow"
        return json.dumps({"winner": winner, "margin": margin, "tamper": tamper,
                           "rationale": f"scripted: {first} vs {second}"})
