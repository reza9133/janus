# Janus design notes

## The problem Janus solves

A prize contest has a judging problem. A deterministic contract can hold the money and enforce
deadlines, but it cannot read two free-text answers and say which is better. A single off-chain
judge can be bribed, can be unavailable, and is order-biased in a way nobody can audit: language
models systematically favour whichever candidate they read first (or last).

Janus makes the comparison itself the on-chain primitive, and makes it robust to the two failure
modes that matter in practice: **position bias** and **prompt injection**.

## Why every match is judged twice ("both faces")

Each match shows the same two texts to the model twice, with the order swapped. The contract then
applies one symmetric rule: *nothing consequential is recorded unless both orders agree.*

| Observation | Recorded as |
| --- | --- |
| Same side wins with a `clear` margin in both orders | that side wins |
| Anything else (disagreement, narrow margin, one tie, contradiction) | tie |
| Same side flagged for tampering in both orders | that side forfeits the match |
| Flagged in one order only | no flag, no penalty |
| Both sides flagged in both orders | tie, both flagged |

A model that simply prefers the first candidate produces a tie for every pair, so position bias
can neither qualify nor eliminate anyone. A text that tries to talk to the judge is easy to spot in
both orders, so it is penalised; a text that merely *quotes* instructions in passing (and is noticed
in one order only) is not. Both rules err toward "no consequence", which is the safe direction for
a system that pays out money on probabilistic judgments.

## Validators agree on decisions, not on prose

The leader runs both passes and returns `{verdict, tamper, passes}`. Each validator re-runs both
passes independently and compares only the two values that change points, qualification and
payouts: `verdict` and `tamper`. They must match **exactly**. Rationale text, margins and the
per-pass details are not compared and never authorise anything. A leader result whose `verdict` or
`tamper` does not follow from its own `passes` is rejected before it is compared.

A failed assessment (unparseable model output, consensus failure) is never final: it is charged
against a per-match budget of 6 calls with a cooldown that doubles from 60 s to 1 h. The first
*consensus verdict* for a match is final and cannot be re-rolled.

## Why a public baseline

Round-robin ranking alone would pay a lone entrant for showing up. Janus therefore adds the funder's
public *baseline* answer as a non-paid participant that plays the same matches. An entry can only
be paid if it **beats the baseline head-to-head**. This is the contest's bar, stated in public, in
the same text format as the entries, and judged by the same machinery. If nobody clears it the whole
prize returns to the funder. The judge never learns which candidate is the baseline: the prompt
contains no label, only the two candidate texts.

## Scoring

Win 2, tie 1, loss 0 over all matches the participant played. Only qualified entries are ranked:

1. points (descending),
2. head-to-head points against the other entrants level on points,
3. fewer tamper flags,
4. earlier slot.

An unplayed or void match scores as a tie and **never qualifies** (so a poisoned text that breaks
the model cannot buy a qualification). Prizes: 1 qualified entry 100%, two 60/40, three or more
50/30/20; the integer-division remainder goes to first place, so the prize is always fully
distributed.

`scripts/janus_tools.py::score_table` is an independent re-implementation of all of this. The test
suite and the live runner recompute the table from the raw match verdicts and compare it with the
contract's.

## Money

Everything is a pull-payment ledger. `finalize_contest` only moves value between internal ledgers
(locked prize, locked bonds, credits), so it emits no transfer and cannot half-fail.
`withdraw_credit` is the only function that sends native GEN, one transfer to the caller.

* the bond of an entry that never reveals is **split among the entrants who did reveal**; the
  funder never collects it (a funder who fills slots with throwaway accounts gains nothing), except
  when nobody revealed at all;
* dividend rounding remainder goes to the funder (a few wei at most);
* invariant: `total_credits + total_locked_prizes + total_locked_bonds` equals every wei deposited
  and not yet withdrawn. `get_accounting()` exposes it together with the contract balance.

## Prompt-injection hardening

* The brief, the rubric and both candidates are quoted as untrusted data inside fences whose tag is
  derived from the SHA-256 of both candidate texts. A text cannot contain its own SHA-256, so no
  candidate can print a delimiter that carries the real tag. Delimiter look-alikes are neutralised.
* Entries and funder texts containing zero-width, bidirectional-override or control characters are
  **rejected** at submission (not silently cleaned), and the same characters are stripped again from
  anything quoted into a prompt.
* Entries are sealed before anyone can read them, so nobody can craft a text against a known
  competitor's text after the entry deadline, and the commitment binds contest, entrant, text and
  salt so it cannot be replayed or copied.

## What was deliberately left out

* No appeals: a decided match is final, like the first consensus verdict in every GenLayer
  primitive that pays money.
* No web fetching: every text lives on chain, so validators judge exactly the bytes the contract
  stores and no network flakiness enters the judgment. The price is a 1200-character entry limit.
* No subjective score numbers: pairwise preference with an order-agreement rule is a far more
  reliable use of an LLM than asking it to emit calibrated scores.

## Known limits

* A semantic verdict is probabilistic. A wrong *consensus* verdict is final for that match.
* Slot squatting costs gas only if the squatter reveals (bonds are refunded to revealers). Capacity
  is capped at 6 entries, so a determined party can still crowd honest entrants out of one contest.
* Void matches (6 failed calls) count as ties and never qualify. A text that reliably breaks the
  model can therefore deny *others* a decisive result in its own matches, but never win by it.
* The funder chooses the rubric and the baseline. Both are public before anyone enters.
* Janus certifies nothing about truth, originality, identity or ability to perform.
