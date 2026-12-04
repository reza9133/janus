# Janus

**A sealed-entry prize contest where GenLayer validators are the judges, and every match is judged
twice - once in each order - so neither position bias nor prompt injection can decide who gets paid.**

Janus is an Intelligent Contract for GenLayer Studionet (Studio v0.123, Consensus v0.6, GenVM v0.4).
A funder escrows a prize, commits a judging rubric and publishes a public *baseline* answer to beat.
Entrants seal their entries, then reveal them. Validators then compare every pair of participants
head to head with an LLM; deterministic code turns those verdicts into points, ranks, and payouts.

> Named after the two-faced god: each comparison looks at the same two texts from both directions,
> and nothing counts unless both faces agree.

## Why GenLayer's AI is the heart of this contract, not a plug-in

A normal contract cannot read two answers and say which is better. Janus makes that comparison the
on-chain primitive, and builds the rest of the contract around what makes LLM judgments risky:

| Risk with LLM judges | What Janus does about it |
| --- | --- |
| **Position bias** (the first or last candidate wins more often) | Every match is judged twice with the order swapped. A win needs a *clear* margin for the same side in both orders; otherwise the match is a tie. A judge that always picks "candidate 1" produces only ties. |
| **Prompt injection** (an entry that instructs the judge) | Texts are fenced as untrusted data with a tag derived from their own SHA-256 (a text cannot contain its own hash). Delimiter look-alikes and hidden/bidi characters are neutralised or rejected. A text that addresses the judge is flagged by the model - and the penalty applies only if it is flagged in **both** orders. |
| **Noisy, free-form output** | The model must return a four-field JSON object. Validators compare only `verdict` and `tamper`, **exactly**; prose is never compared and never authorises anything. |
| **Unreliable scores** | No numeric scores at all. Pairwise preference only, aggregated by plain arithmetic. |
| **Self-flattering baselines** | The funder's baseline plays in the same round-robin, blind (the judge never learns which text is the incumbent). Only entries that **beat it head to head** can be paid. |
| **A model that breaks on a crafted text** | A failed judgement is never final; it costs one of 6 attempts with a doubling cooldown. A void match counts as a tie and **can never qualify** anyone. |

Validators in GenLayer each run the same prompts independently, so Janus is really a *consensus
over comparisons*: the contract trusts neither a single model nor a single judge.

## How a contest works

```
funder:   deposit_credit -> open_contest(rubric, baseline, prize, bond, deadlines)
entrants: deposit_credit -> commit_entry(sealed hash)          [entry window]
entrants: reveal_entry(text, salt)                              [reveal window]
anyone:   judge_match(i, j) for every pair, baseline = 0        [judging window, 3 days]
anyone:   finalize_contest                                      [credits only, no transfers]
everyone: withdraw_credit                                       [one native transfer each]
```

* **Sealed entries.** An entry is committed as `sha256(len-prefixed domain | contest | entrant |
  text | salt)`. Nobody can read a competitor's text before the entry deadline, copy a commitment
  (it is bound to the entrant's address), or change their text after seeing others.
* **Round-robin.** With the baseline, `r` revealed entries make `r(r+1)/2` matches (capacity is
  capped at 6 entries, so at most 21). Anyone may request any match; the first consensus verdict is final.
* **Scoring.** Win 2, tie 1, loss 0. Only entries that beat the baseline are ranked: points, then
  head-to-head among entrants level on points, then fewer tamper flags, then earlier slot.
* **Prizes.** 1 qualified entry takes 100%, two take 60/40, three or more 50/30/20 (remainder to
  first place; nothing is ever stranded). If nobody beats the baseline the prize returns to the funder.
* **No-shows pay the shows.** The bond of an entry that never reveals is split among the entrants
  who did - the funder never profits from forfeitures.

The full rationale is in [docs/DESIGN.md](docs/DESIGN.md).

## The judging rule in one table

Every match is judged with the left participant first, then second. Per pass the model returns
`winner` (1, 2, tie), `margin` (clear, narrow), `tamper` (none, 1, 2, both) and a short `rationale`.

| Both orders say | Recorded |
| --- | --- |
| same participant wins, margin `clear` in both | that participant wins |
| anything else (split, narrow, tie, contradiction) | tie |
| same participant flagged in both | that participant **forfeits** the match |
| a participant flagged in one order only | nothing (no flag, no penalty) |
| both participants flagged in both | tie, both flagged |

## Contract API

Writes: `deposit_credit` (payable), `withdraw_credit`, `open_contest`, `cancel_contest` (before any
entry), `commit_entry`, `withdraw_entry` (before the entry deadline), `reveal_entry`, `judge_match`,
`finalize_contest`.

Reads: `get_contest`, `get_entry`, `get_entrants`, `get_match`, `get_table` (live round-robin
table), `get_contest_bundle` (a whole contest page in one call), `list_contests` (paged, newest
first), `get_contest_count`, `get_standing` (per-address behaviour counters as funder and entrant),
`get_available_credit`, `get_accounting` (solvency), `get_info` (parameters, rules, feature list).

Bounds: prize >= 0.001 GEN; bond between 0.0001 GEN and the prize; 1-6 entries; entry text 20-1200
characters; brief 500, rubric 1500, baseline 1200; windows of at least 2 minutes.

## Build, test and verify

```bash
python -m pip install -r requirements.txt           # genlayer-py 0.19.0, genlayer-test 0.30.0, genvm-linter 0.11.0
python scripts/preflight.py --write-schema          # the whole offline gate
```

The gate checks the v0.4 header and runner hash, rejects v0.2 idioms, lints, validates the SDK
imports and regenerates the ABI against runner `v0.6.0-rc16`, then runs every Direct Mode test with
zero skips (177 at the time of writing).

What the suite covers:

* **Validation** - dozens of malformed-input cases that must revert without touching the books.
* **Lifecycle and payouts** - ranking, every prize split, tie-breaks, no-show dividends, rounding,
  cancellation, deadlines, two contests side by side.
* **The two-faced judge** - position-biased, narrow, contradictory, tampering and flaky models;
  cooldowns; budget exhaustion; the exact prompt (blind, fenced, swapped).
* **Validator equivalence** - decisions must match exactly; prose and margins never matter; forged
  and inconsistent leader results are rejected.
* **Adversarial cases** - forged fences, replayed and copied commitments, poison-pill texts,
  slot-filling funders, hidden Unicode.
* **Stateful fuzzer** - seeded random hostile sequences (16 seeds in the gate; about 190 more were
  run during development; use `JANUS_FUZZ_SEEDS=100 JANUS_FUZZ_OFFSET=500` for more); after every call, per-account credits must equal the aggregate, locked
  prizes and bonds must match open contests, and the contract's table must equal an independent
  re-implementation (`scripts/janus_tools.py`).
* **Offline rehearsal of the live runner** - the exact live scenario, report writer and checks,
  run against the real contract with a simulated chain.

The tests themselves were mutation-checked: 28 deliberate breakages of the contract's most
important rules (the both-orders rule, tamper symmetry, qualification, tie-breaks, payout
remainder, forfeiture routing, reveal checks, windows, ledger updates...) are each caught by the suite.

## Live end-to-end test on Studionet

```bash
scripts/run_live_e2e.sh --deploy                       # gate, deploy, live run, commit the report
python scripts/live_e2e.py --address 0xYourJanus       # against a contract you already deployed
python scripts/live_e2e.py --address 0xYourJanus --check-only   # read-only smoke check first
```

It drives one complete contest with real validators: five entrants (an excellent answer, a
jargon-heavy one, a wrong one, one that tries to instruct the judge, and one that never reveals),
negative tests for every hostile call, all ten matches, settlement, and native withdrawals, then
writes `reports/live-e2e-<timestamp>.md`. Nothing needs to be hosted: every text is on chain.

Contract checks (sealing, rejected calls with unchanged books, table equal to an independent
recomputation from the raw verdicts, exact payouts and standing deltas, conservation, withdrawals
as `gained == credit - net_fee`) decide pass/fail. **Model expectations** (does the LLM prefer the
excellent answer, flag the injection...) are reported separately as `MODEL-WARN` because a real
model may legitimately disagree; `--strict-model` makes them fail the run. See
[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

## Studio v0.123 / GenVM v0.4 notes

* Header `# v0.4.0` and runner `py-genlayer:kzybg95x1gn21dw72m7hyg0maaap04n4nx55j9yt6fkdqxtz6bz0`.
* `gl.vm.run_nondet(leader_fn, validator_fn)`; no `__receive__`, no `salt_nonce`, no `@gl.public` on
  dunder methods.
* Every deploy and write carries Consensus v0.6 `fees`; `withdraw_credit` is priced with
  `estimate_transaction_fees_for_write` so its message allocation is included; test accounts keep a
  1 GEN fee buffer.
* `genvm-lint validate/schema` cannot load v0.4 `.zip` runners, so the gate uses `genvm-lint lint`
  plus `genlayer._internal.get_schema` against the exact runner for the ABI (`artifacts/janus.abi.json`).

## Repository layout

```
contracts/janus.py            the Intelligent Contract
artifacts/janus.abi.json      ABI generated against runner v0.6.0-rc16
scripts/preflight.py          offline release gate
scripts/live_e2e.py           live Studionet runner and report writer
scripts/run_live_e2e.sh       one-command Codespace wrapper
scripts/janus_tools.py        commitment helper + independent scoring implementation
scripts/live_fixtures.py      the contest used by the live run
tests/direct/                 Direct Mode suite, scripted judge, fuzzer, live-runner rehearsal
docs/DESIGN.md                design rationale and known limits
docs/DEPLOYMENT.md            deployment and live-run guide
```

## Honest limits

* A semantic verdict is probabilistic; a wrong *consensus* verdict is final for that match.
* Capacity is 6 entries, so a determined party can crowd honest entrants out of one contest.
* Janus certifies nothing about truth, originality or identity - only which entry a bounded,
  order-debiased validator comparison preferred under a committed rubric.
* This repository has been verified offline (Direct Mode, fuzzing, mutation checks and a rehearsal
  of the live runner against the real contract). It has **not** yet been deployed or run on
  Studionet: the first live report will be the first evidence of how the real validators' LLMs judge
  the fixture texts.
