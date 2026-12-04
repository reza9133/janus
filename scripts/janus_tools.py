"""Client-side helpers for Janus entrants and operators.

Computing a commitment locally is the only safe way to do it: sending the text and
salt to any remote service (including an RPC node) before the reveal window would
leak the sealed entry.

This module also holds an *independent* re-implementation of the scoring rules. The live
runner and the test suite recompute the round-robin table from raw match verdicts with it
and compare the result with what the contract stored, so a bug in either copy shows up.
"""

from __future__ import annotations

import hashlib
import re
import secrets

COMMITMENT_DOMAIN = "janus-entry-v1"
FENCE_DOMAIN = "janus-fence-v1"
SALT_PATTERN = re.compile(r"[A-Za-z0-9_.~-]{16,64}")
POINTS_WIN, POINTS_TIE, POINTS_LOSS = 2, 1, 0
BASELINE_ID = 0
PRIZE_SPLITS = {1: (100,), 2: (60, 40), 3: (50, 30, 20)}


def sha256_hex(raw: bytes) -> str:
    """0x-prefixed lowercase SHA-256."""
    return "0x" + hashlib.sha256(raw).hexdigest()


def new_salt() -> str:
    """A fresh 43-character URL-safe salt with 256 bits of entropy."""
    return secrets.token_urlsafe(32)


def contest_key(funder_address: str, contest_id: str) -> str:
    return funder_address.lower() + ":" + contest_id


def commitment(funder_address: str, contest_id: str, entrant_address: str, text: str,
               salt: str) -> str:
    """Return the sealed-entry commitment exactly as the contract recomputes it."""
    if not SALT_PATTERN.fullmatch(salt):
        raise ValueError("salt must be 16-64 characters from [A-Za-z0-9_.~-]")
    fields = [
        COMMITMENT_DOMAIN,
        contest_key(funder_address, contest_id),
        entrant_address.lower(),
        text,
        salt,
    ]
    data = b""
    for field in fields:
        encoded = field.encode("utf-8")
        data += len(encoded).to_bytes(4, "big") + encoded
    return "0x" + hashlib.sha256(data).hexdigest()


def fence_tag(key: str, first_text: str, second_text: str) -> str:
    """The per-judgement tag that fences quoted texts inside the validator prompt.

    Mirrors ``_fence_tag`` in contracts/janus.py. A text cannot contain its own SHA-256, so
    no candidate can print a delimiter that carries the real tag.
    """
    parts = [FENCE_DOMAIN, key,
             hashlib.sha256(first_text.encode("utf-8")).hexdigest(),
             hashlib.sha256(second_text.encode("utf-8")).hexdigest()]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]


# ------------------------------------------------------------------ judging rule


def _effective(result: dict, first_is_left: bool) -> str:
    if result["winner"] == "tie" or result["margin"] != "clear":
        return "tie"
    return "left" if (result["winner"] == "1") == first_is_left else "right"


def _flagged(result: dict, first_is_left: bool) -> set:
    mark = result["tamper"]
    if mark == "none":
        return set()
    labels = {"1", "2"} if mark == "both" else {mark}
    return {"left" if (label == "1") == first_is_left else "right" for label in labels}


def combine_passes(first_pass: dict, second_pass: dict) -> tuple[str, str]:
    """(verdict, tamper) from the two judged orders. Nothing counts unless both agree."""
    one, two = _effective(first_pass, True), _effective(second_pass, False)
    content = one if one == two else "tie"
    flagged = _flagged(first_pass, True) & _flagged(second_pass, False)
    if flagged == {"left", "right"}:
        return "tie", "both"
    if flagged == {"left"}:
        return "right", "left"
    if flagged == {"right"}:
        return "left", "right"
    return content, "none"


# ----------------------------------------------------------------------- scoring


def prize_amounts(prize: int, qualified: int) -> list[int]:
    """Prize per rank; the integer-division remainder goes to first place."""
    if qualified <= 0:
        return []
    amounts = [prize * share // 100 for share in PRIZE_SPLITS[min(qualified, 3)]]
    amounts[0] += prize - sum(amounts)
    return amounts


def score_table(entrant_ids: list[int], results: dict) -> dict:
    """Recompute the round-robin table.

    entrant_ids: slot numbers (1..n) of every revealed entry; the baseline is 0.
    results: {(low, high): (verdict, tamper)} for every judged match, verdict in
        left / right / tie and tamper in none / left / right / both. A missing pair is
        unplayed and scores as a tie that never qualifies.
    Returns {"rows": {id: {...}}, "ranked": [ids best first]}.
    """
    ids = [BASELINE_ID] + sorted(entrant_ids)
    rows = {i: {"points": 0, "wins": 0, "losses": 0, "ties": 0, "unplayed": 0,
                "tamper_flags": 0, "beat_baseline": "", "h2h": 0, "rank": 0} for i in ids}
    outcome = {}
    for a, low in enumerate(ids):
        for high in ids[a + 1:]:
            if (low, high) in results:
                verdict, tamper = results[(low, high)]
                played = True
            else:
                verdict, tamper, played = "tie", "none", False
            outcome[(low, high)] = (verdict, played)
            for pid, side in ((low, "left"), (high, "right")):
                row = rows[pid]
                if not played:
                    row["unplayed"] += 1
                    row["points"] += POINTS_TIE
                elif verdict == side:
                    row["wins"] += 1
                    row["points"] += POINTS_WIN
                elif verdict == "tie":
                    row["ties"] += 1
                    row["points"] += POINTS_TIE
                else:
                    row["losses"] += 1
                    row["points"] += POINTS_LOSS
                if tamper in (side, "both"):
                    row["tamper_flags"] += 1
    qualified = []
    for pid in ids[1:]:
        verdict, played = outcome[(BASELINE_ID, pid)]
        if not played:
            rows[pid]["beat_baseline"] = "unplayed"
        elif verdict == "right":
            rows[pid]["beat_baseline"] = "yes"
            qualified.append(pid)
        else:
            rows[pid]["beat_baseline"] = "no"
    for pid in ids[1:]:
        for other in ids[1:]:
            if other == pid or rows[other]["points"] != rows[pid]["points"]:
                continue
            low, high = sorted((pid, other))
            verdict, played = outcome[(low, high)]
            side = "left" if pid == low else "right"
            if not played or verdict == "tie":
                rows[pid]["h2h"] += POINTS_TIE
            elif verdict == side:
                rows[pid]["h2h"] += POINTS_WIN
    ranked = sorted(qualified, key=lambda p: (-rows[p]["points"], -rows[p]["h2h"],
                                              rows[p]["tamper_flags"], p))
    for position, pid in enumerate(ranked, start=1):
        rows[pid]["rank"] = position
    return {"rows": rows, "ranked": ranked}
