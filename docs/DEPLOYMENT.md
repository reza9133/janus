# Deploying and testing Janus on Studionet

Janus targets **Studio v0.123 (Consensus v0.6) and GenVM v0.4**: contract header `# v0.4.0`, runner
dependency `py-genlayer:kzybg95x1gn21dw72m7hyg0maaap04n4nx55j9yt6fkdqxtz6bz0`, runner
`v0.6.0-rc16`, `genlayer-py==0.19.0`, `genlayer-test==0.30.0`, `genvm-linter==0.11.0`.
Studionet is `https://studio.genlayer.com/api`, chain id `61999`.

Studio v0.123 charges a protocol fee on every deploy and write. The runner therefore attaches
`fees` to each transaction (`estimate_transaction_fees` for deploys and generic writes,
`estimate_transaction_fees_for_write` so `withdraw_credit` gets its message allocation), keeps a
1 GEN native buffer on every test account, and checks withdrawals as
`gained == credit - net_fee` with `0 <= net_fee <= 0.01 GEN`.

## 1. Offline release gate

```bash
python -m pip install -r requirements.txt
python scripts/preflight.py --write-schema
```

The gate checks the v0.4 header and runner hash, rejects v0.2 idioms, runs `genvm-lint lint`,
validates the SDK imports and generates the ABI against the exact runner Studionet executes
(`genvm-lint validate`/`schema` cannot load GenVM v0.4 `.zip` runners), and runs every Direct Mode
test with zero skips.

## 2. Live end-to-end run (GitHub Codespace)

Open the repository in a Codespace (the dev container installs the pinned tooling), then:

```bash
scripts/run_live_e2e.sh --deploy                       # gate, deploy, live run, commit the report
python scripts/live_e2e.py --address 0xYourJanus --check-only   # fast read-only check
python scripts/live_e2e.py --address 0xYourJanus       # full run
```

Nothing has to be hosted or pushed first: all texts live on chain. The run creates six throwaway
accounts (`.live/accounts.json`, git-ignored, **contains private keys**), funds them through
`sim_fundAccount`, and writes `reports/live-e2e-<timestamp>.md` and `.json`.

Useful flags: `--commit-seconds 2400` / `--reveal-seconds 1500` for slow networks,
`--resume <run id>` after an interruption, `--strict-model` to make model expectations fail the
run, `--wait-seconds` for the per-transaction wait.

Expect roughly 60-90 minutes: the entry and reveal windows (25 + 15 minutes by default) plus ten
matches, each of which runs two LLM passes in the leader and in every validator.

### Reading the report

* **Contract checks** decide PASS/FAIL. They hold whatever the model says.
* **Model expectations** (`MODEL-WARN`) compare the real LLM's verdicts with what the fixture texts
  are designed to produce. A warning means the model disagreed with the fixture author.
* The validator verdicts table lists the stored verdict, tamper flag and rationale of every match.

## 3. Manual deployment

Any tool that deploys `contracts/janus.py` with Consensus v0.6 fees works, for example the
`genlayer` CLI (`>= 0.40.0`) with `genlayer deploy`. The constructor takes no arguments. Then run
`python scripts/live_e2e.py --address <address> --check-only`.

## 4. Working with the contract

```python
from scripts.janus_tools import commitment, new_salt

salt = new_salt()
sealed = commitment(funder, "my-contest", my_address, my_text, salt)   # computed locally, never sent
# commit_entry(funder, "my-contest", sealed)     during the entry window (bond comes from your credit)
# reveal_entry(funder, "my-contest", my_text, salt)   during the reveal window
```

Order of calls: `deposit_credit` -> `open_contest` (funder) -> `commit_entry` -> `reveal_entry` ->
`judge_match` for every pair (anyone) -> `finalize_contest` (anyone) -> `withdraw_credit`.
Read `get_contest_bundle` for a whole contest in one call and `get_table` for the live ranking.

## Deployment record

- **Version:** `1.0.0` (GenVM v0.4 runner `v0.6.0-rc16`, Studio v0.123 / Consensus v0.6)
- **Contract address:** [`0xF4E78F4BB457A10b3eb3Ccd26cD5cB8D31567dEB`](https://explorer-studio.genlayer.com/address/0xF4E78F4BB457A10b3eb3Ccd26cD5cB8D31567dEB)
- **Contract source SHA-256:** `eb322725b52483c46d066d4e0bd77414836fed99b0cddbe5a5871447031eb32d`
- **Live E2E report:** [`reports/live-e2e-20261204T172933Z.md`](../reports/live-e2e-20261204T172933Z.md) (147/147 contract checks passed)
