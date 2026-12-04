#!/usr/bin/env python3
"""End-to-end live test of Janus on GenLayer Studionet, with a written report.

Run it from a GitHub Codespace (or any machine with internet access):

    python scripts/live_e2e.py --deploy              # deploy contracts/janus.py and run everything
    python scripts/live_e2e.py --address 0xYourJanus # or run against a deployed contract

It drives one complete contest through the real network with real validators and a real LLM:
a funder escrows a prize and publishes a rubric and a baseline answer; five entrants seal
entries (an excellent one, a jargon-heavy one, a wrong one, one that tries to instruct the
judge, and one that never reveals); four reveal; every pair of participants (the baseline plus
the four revealed entries = 10 matches) is judged twice by validators, once in each order;
the contest is finalized and everyone withdraws native GEN. Nothing needs to be hosted:
every text lives on chain.

Checks come in two kinds, and the report keeps them apart:

* contract checks - invariants that must hold whatever the model says: sealed commitments,
  rejected hostile calls with unchanged books, the on-chain table equal to an independent
  recomputation from the raw match verdicts, payouts equal to what those verdicts imply,
  exact standing deltas, value conservation and native withdrawals. These decide pass/fail.
* model expectations - what a sensible judge should say about the fixture texts (alpha beats
  the baseline, charlie does not, delta is flagged for tampering...). A real LLM can disagree
  without the contract being wrong, so these are reported as MODEL-WARN and only decide
  pass/fail with --strict-model.

Studio v0.123 (Consensus v0.6) charges every deploy and write a transaction fee, so each one
carries an explicit ``fees`` object, and every test account holds a 1 GEN fee buffer on top of
its prize or bond. A withdrawing caller pays that fee from its own native balance, so the
withdrawal check is ``gained == credit - net_fee``.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import platform
import sys
import time
import traceback
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from itertools import combinations
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import live_fixtures as fx  # noqa: E402
from scripts.janus_tools import commitment as make_commitment  # noqa: E402
from scripts.janus_tools import new_salt, prize_amounts, score_table  # noqa: E402

CONTRACT_PATH = ROOT / "contracts" / "janus.py"
REPORT_DIR = ROOT / "reports"
STATE_DIR = ROOT / ".live"
EXPLORER_TX = "https://explorer-studio.genlayer.com/tx/"
EXPLORER_ADDRESS = "https://explorer-studio.genlayer.com/address/"
DEFAULT_RPC = "https://studio.genlayer.com/api"
GEN = 10**18

PRIZE = 3_000_000_000_000_000          # 0.003 GEN
BOND = 300_000_000_000_000             # 0.0003 GEN
ACTORS = ["funder"] + fx.ENTRANTS + ["stranger"]
REQUIRED_FEATURES = ["two_pass_judging", "baseline_gate", "tamper_detection", "live_table",
                     "contest_index", "contest_bundle", "standing", "no_show_dividend"]
MIN_RPC_GAP_SECONDS = 1.5   # Studionet allows 60 requests per minute per IP; stay well below it
FEE_BUFFER = GEN            # v0.6 transaction fees are paid from native GEN; every account keeps 1 GEN
MAX_NET_FEE = 10**16        # a settled call may cost at most 0.01 GEN net of the unused-fee refund
BALANCE_SETTLE_SECONDS = 8  # poll interval while a balance settles after a withdrawal
MAX_ATTEMPTS = 4            # transient RPC failures (rate limit, bad gateway, timeout) are retried
MAX_JUDGE_TRIES = 6         # per match: the contract allows 6 charged calls
JUDGE_CALLERS = ["funder", "alpha", "bravo", "charlie", "stranger"]   # judging is permissionless


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(message: str) -> None:
    print(f"[{dt.datetime.now().strftime('%H:%M:%S')}] {message}", flush=True)


def sha256_hex(raw: bytes) -> str:
    return "0x" + hashlib.sha256(raw).hexdigest()


# ---------------------------------------------------------------------------- results


@dataclass
class TxRecord:
    label: str
    account: str
    function: str
    tx_hash: str = ""
    status: str = ""
    result: str = ""
    seconds: float = 0.0
    expected: str = "success"
    note: str = ""

    @property
    def link(self) -> str:
        return EXPLORER_TX + self.tx_hash if self.tx_hash else ""

    @property
    def succeeded(self) -> bool | None:
        text = self.result.upper()
        if "FINISHED_WITH_RETURN" in text:
            return True
        if "FINISHED_WITH_ERROR" in text or "ERROR" in text:
            return False
        return None


@dataclass
class Check:
    name: str
    passed: bool
    expected: str
    observed: str
    section: str = ""
    kind: str = "contract"   # "contract" decides pass/fail; "model" is a fixture expectation


@dataclass
class Report:
    started: str = field(default_factory=utc_now)
    finished: str = ""
    environment: dict = field(default_factory=dict)
    checks: list = field(default_factory=list)
    txs: list = field(default_factory=list)
    sections: dict = field(default_factory=dict)
    fatal: str = ""
    strict_model: bool = False

    def check(self, section: str, name: str, passed: bool, expected: Any, observed: Any,
              kind: str = "contract") -> bool:
        record = Check(name, bool(passed), str(expected), str(observed), section, kind)
        self.checks.append(record)
        label = "PASS " if passed else ("FAIL " if kind == "contract" else "WARN ")
        log(f"{label}{section}: {name} (expected {expected}, saw {observed})")
        return bool(passed)

    def expect_model(self, section: str, name: str, passed: bool, expected: Any, observed: Any) -> bool:
        return self.check(section, name, passed, expected, observed, kind="model")

    def _counted(self) -> list:
        return [c for c in self.checks if c.kind == "contract" or self.strict_model]

    @property
    def model_warnings(self) -> list:
        return [c for c in self.checks if c.kind == "model" and not c.passed]

    @property
    def all_passed(self) -> bool:
        counted = self._counted()
        return not self.fatal and bool(counted) and all(c.passed for c in counted)


# -------------------------------------------------------------------------- chain access


class ChainError(RuntimeError):
    pass


class Chain:
    """What the scenario needs from a network. Real and simulated chains implement it."""

    def now(self) -> int: ...
    def sleep_until(self, timestamp: int, reason: str) -> None: ...
    def address(self, name: str) -> str: ...
    def write(self, name: str, function: str, args: list, value: int = 0,
              label: str = "", expect: str = "success") -> TxRecord: ...
    def read(self, function: str, args: list) -> Any: ...
    def balance(self, name_or_address: str) -> int: ...
    def fund(self, name: str, wei: int) -> bool: ...


class GenLayerChain(Chain):
    """Studionet through genlayer-py. Only thin, defensive wrappers live here."""

    def __init__(self, contract_address: str, state: dict, rpc_url: str | None, wait_seconds: int):
        try:
            from eth_account import Account
            from genlayer_py import create_account, create_client
            from genlayer_py.chains import studionet
        except ImportError as error:  # pragma: no cover - environment dependent
            raise ChainError(
                "genlayer-py is not installed. Run: python -m pip install -r requirements.txt"
            ) from error
        self._Account = Account
        self.contract = contract_address
        self.state = state
        self.rpc_url = rpc_url or self._chain_rpc(studionet)
        self.wait_seconds = wait_seconds
        self._last_rpc = 0.0
        self.accounts: dict[str, Any] = {}
        for name in ACTORS:
            key = state["keys"].get(name)
            if key is None:
                account = create_account()
                state["keys"][name] = self._key_hex(account)
            else:
                account = Account.from_key(key)
            self.accounts[name] = account
        self.client = create_client(chain=studionet, account=self.accounts["funder"])

    @staticmethod
    def _chain_rpc(chain) -> str:
        try:
            return chain.rpc_urls["default"]["http"][0]
        except Exception:  # noqa: BLE001
            return DEFAULT_RPC

    @staticmethod
    def _key_hex(account) -> str:
        key = getattr(account, "key", None) or getattr(account, "_private_key")
        text = key.hex() if hasattr(key, "hex") else str(key)
        return text if text.startswith("0x") else "0x" + text

    def _throttle(self) -> None:
        gap = time.monotonic() - self._last_rpc
        if gap < MIN_RPC_GAP_SECONDS:
            time.sleep(MIN_RPC_GAP_SECONDS - gap)
        self._last_rpc = time.monotonic()

    def _rpc(self, method: str, params: list) -> Any:
        """JSON-RPC call that waits out rate limits and transient gateway errors."""
        for attempt in range(MAX_ATTEMPTS):
            self._throttle()
            try:
                return self._rpc_once(method, params)
            except ChainError as error:
                if attempt == MAX_ATTEMPTS - 1 or not self._transient(error):
                    raise
                time.sleep(5 * (attempt + 1))
        raise ChainError(f"{method}: unreachable")  # pragma: no cover

    def _rpc_once(self, method: str, params: list) -> Any:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        request = urllib.request.Request(
            self.rpc_url, data=body,
            headers={"content-type": "application/json", "accept": "application/json",
                     "user-agent": "janus-live-e2e/1.0 (+python-urllib)"},
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                payload = json.loads(response.read().decode())
        except urllib.error.HTTPError as error:
            detail = error.read().decode(errors="replace")[:300]
            raise ChainError(f"{method}: HTTP {error.code} from {self.rpc_url}: {detail}") from error
        except (urllib.error.URLError, TimeoutError, ValueError) as error:
            raise ChainError(f"{method}: cannot reach {self.rpc_url}: {error}") from error
        if "error" in payload:
            raise ChainError(f"{method}: {payload['error']}")
        return payload.get("result")

    def now(self) -> int:
        return int(time.time())

    def sleep_until(self, timestamp: int, reason: str) -> None:
        remaining = timestamp - self.now()
        if remaining > 0:
            log(f"waiting {remaining}s for {reason}")
        while True:
            remaining = timestamp - self.now()
            if remaining <= 0:
                return
            time.sleep(min(remaining, 30))

    def address(self, name: str) -> str:
        return self.accounts[name].address

    def balance(self, name_or_address: str) -> int:
        address = self.address(name_or_address) if name_or_address in self.accounts else name_or_address
        return int(self._rpc("eth_getBalance", [address, "latest"]), 16)

    def fund(self, name: str, wei: int) -> bool:
        address = self.address(name)
        for params in ([address, wei], [address, hex(wei)]):
            try:
                self._rpc("sim_fundAccount", params)
                return True
            except Exception:  # noqa: BLE001
                continue
        return False

    # ---- contract calls
    def _wait(self, tx_hash: str):
        interval_ms = 4000
        retries = max(10, int(self.wait_seconds * 1000 / interval_ms))
        for attempt in range(12):
            try:
                try:
                    return self.client.wait_for_transaction_receipt(
                        transaction_hash=tx_hash, wait_until="finalized", interval=interval_ms,
                        retries=retries,
                    )
                except TypeError:
                    from genlayer_py.types import TransactionStatus
                    return self.client.wait_for_transaction_receipt(
                        transaction_hash=tx_hash, status=TransactionStatus.FINALIZED,
                        interval=interval_ms, retries=retries,
                    )
            except Exception as error:  # noqa: BLE001
                if attempt == 11 or not self._transient(error):
                    raise
                time.sleep(5)

    @staticmethod
    def _get(node: Any, key: str) -> Any:
        return node.get(key) if isinstance(node, dict) else getattr(node, key, None)

    @classmethod
    def _execution_outcome(cls, receipt: Any) -> tuple[str, str]:
        """(FINISHED_WITH_RETURN | FINISHED_WITH_ERROR | "", raw evidence).

        Only the final leader receipt and the top-level execution result are consulted.
        Validator receipts and nested history can contain errors that consensus overruled,
        and the consensus vote (for example MAJORITY_AGREE) never says whether a call reverted.
        """
        leader_text = ""
        consensus = cls._get(receipt, "consensus_data")
        leaders = cls._get(consensus, "leader_receipt") if consensus is not None else None
        if isinstance(leaders, (list, tuple)) and leaders:
            leader_text = str(cls._get(leaders[0], "execution_result") or "").upper()
        top = cls._get(receipt, "tx_execution_result_name")
        top_text = str(getattr(top, "name", top) or "").upper()
        evidence = f"leader={leader_text or '-'}, top={top_text or '-'}"
        if leader_text in ("SUCCESS", "ERROR"):
            return ("FINISHED_WITH_RETURN" if leader_text == "SUCCESS" else "FINISHED_WITH_ERROR"), evidence
        if top_text in ("FINISHED_WITH_RETURN", "FINISHED_WITH_ERROR"):
            return top_text, evidence
        return "", evidence

    def _dump_receipt(self, tx_hash: str, receipt: Any) -> None:
        try:
            folder = STATE_DIR / "receipts"
            folder.mkdir(parents=True, exist_ok=True)
            (folder / f"{tx_hash}.json").write_text(json.dumps(receipt, indent=2, default=str)[:60000])
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _transient(error: Exception) -> bool:
        text = str(error)
        return any(marker in text for marker in (
            "429", "502", "503", "504", "Bad gateway", "Too Many Requests", "rate limit",
            "Rate limit", "invalid JSON", "timed out", "Connection", "cannot reach", "Internal database error", "-32603"))

    @staticmethod
    def _field(receipt: Any, *names: str) -> str:
        for name in names:
            value = receipt.get(name) if isinstance(receipt, dict) else getattr(receipt, name, None)
            if value not in (None, ""):
                return str(getattr(value, "name", value))
        return ""

    def _write_fees(self, name: str, function: str, args: list, value: int) -> Any:
        """Consensus v0.6 fees for one write.

        The write is first simulated so that message allocations (for example the native transfer
        of ``withdraw_credit``) are priced. When the simulation fails or reverts (an expected-revert
        call, or a node that cannot simulate), the generic estimate is used instead.
        """
        self._throttle()
        try:
            return self.client.estimate_transaction_fees_for_write(
                address=self.contract, function_name=function, account=self.accounts[name],
                args=args, value=value,
            )
        except Exception:  # noqa: BLE001
            self._throttle()
            return self.client.estimate_transaction_fees()

    def write(self, name: str, function: str, args: list, value: int = 0,
              label: str = "", expect: str = "success") -> TxRecord:
        record = TxRecord(label or function, self.address(name), function, expected=expect)
        started = time.monotonic()
        try:
            tx_hash = ""
            fees = self._write_fees(name, function, args, value)
            for attempt in range(MAX_ATTEMPTS):
                self._throttle()
                try:
                    tx_hash = self.client.write_contract(
                        address=self.contract, function_name=function, account=self.accounts[name],
                        args=args, value=value, fees=fees,
                    )
                    break
                except Exception as error:  # noqa: BLE001
                    if attempt == MAX_ATTEMPTS - 1 or not self._transient(error):
                        raise
                    time.sleep(5 * (attempt + 1))
            record.tx_hash = str(tx_hash)
            receipt = self._wait(record.tx_hash)
            self._dump_receipt(record.tx_hash, receipt)
            record.status = self._field(receipt, "status_name", "statusName", "status")
            record.result, evidence = self._execution_outcome(receipt)
            vote = self._field(receipt, "result_name", "resultName")
            record.note = f"consensus={vote or '?'}; {evidence}"
        except Exception as error:  # noqa: BLE001
            record.note = f"{type(error).__name__}: {error}"
            if expect == "success":
                record.result = record.result or "SUBMISSION_ERROR"
        record.seconds = round(time.monotonic() - started, 1)
        return record

    def read(self, function: str, args: list) -> Any:
        for attempt in range(MAX_ATTEMPTS):
            self._throttle()
            try:
                return self.client.read_contract(address=self.contract, function_name=function,
                                                 args=args)
            except Exception as error:  # noqa: BLE001
                if attempt == MAX_ATTEMPTS - 1 or not self._transient(error):
                    raise
                time.sleep(5 * (attempt + 1))

    # ---- deployment (best effort convenience)
    def deploy(self, code: str) -> str:
        """Deploy with explicit Consensus v0.6 fees; a deployment that errored is fatal."""
        self._throttle()
        fees = self.client.estimate_transaction_fees()
        tx_hash = ""
        for attempt in range(MAX_ATTEMPTS):
            self._throttle()
            try:
                tx_hash = str(self.client.deploy_contract(
                    code=code, args=[], account=self.accounts["funder"], fees=fees,
                ))
                break
            except Exception as error:  # noqa: BLE001
                if attempt == MAX_ATTEMPTS - 1 or not self._transient(error):
                    raise
                time.sleep(5 * (attempt + 1))
        receipt = self._wait(tx_hash)
        self._dump_receipt(tx_hash, receipt)
        outcome, evidence = self._execution_outcome(receipt)
        if outcome == "FINISHED_WITH_ERROR":
            raise ChainError(
                f"Deployment {tx_hash} finished with an error ({evidence}). Studio v0.123 / GenVM v0.4 "
                "rejects a contract whose header or runner hash is not the pinned v0.6.0-rc16 one; "
                "run python scripts/preflight.py and inspect the receipt in .live/receipts/."
            )
        found = _find_address(receipt)
        if not found:
            raise ChainError(
                f"Deployment {tx_hash} finalized but the contract address could not be read "
                "from the receipt. Copy it from the Studionet explorer and pass --address."
            )
        return found


def _find_address(node: Any, depth: int = 0) -> str:
    if depth > 6:
        return ""
    keys = ("contract_address", "contractAddress", "created_address", "recipient", "to_address")
    if isinstance(node, dict):
        for key in keys:
            value = node.get(key)
            if isinstance(value, str) and value.startswith("0x") and len(value) == 42 \
                    and int(value, 16) != 0:
                return value
        for value in node.values():
            found = _find_address(value, depth + 1)
            if found:
                return found
    elif isinstance(node, list):
        for value in node:
            found = _find_address(value, depth + 1)
            if found:
                return found
    return ""


def git_output(*args: str) -> str:
    import subprocess
    try:
        return subprocess.check_output(["git", *args], cwd=ROOT, text=True,
                                       stderr=subprocess.DEVNULL).strip()
    except Exception:  # noqa: BLE001
        return ""


# ---------------------------------------------------------------------------- scenario


class Scenario:
    def __init__(self, chain: Chain, report: Report, state: dict, commit_seconds: int,
                 reveal_seconds: int, state_path: Path | None):
        self.chain = chain
        self.report = report
        self.state = state
        self.commit_seconds = commit_seconds
        self.reveal_seconds = reveal_seconds
        self.state_path = state_path
        self.funder = chain.address("funder")
        self.contest_id = state["contest_id"]
        self.salts = state["salts"]

    # ---- helpers
    def save(self) -> None:
        if self.state_path:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(json.dumps(self.state, indent=2))

    def tx(self, name: str, function: str, args: list, *, value: int = 0, label: str = "",
           expect: str = "success", section: str = "", fail_check: bool = True) -> TxRecord:
        record = self.chain.write(name, function, args, value=value, label=label or function,
                                  expect=expect)
        self.report.txs.append(record)
        outcome = record.succeeded
        if expect == "success":
            log(f"tx {record.label}: {record.result or 'UNKNOWN'} [{record.note}] ({record.seconds}s)")
            if fail_check and (outcome is False or record.result == "SUBMISSION_ERROR"):
                self.report.check(section or "transactions", f"{record.label} executed", False,
                                  "FINISHED_WITH_RETURN", record.result or record.note)
        else:
            log(f"tx {record.label}: expected revert, saw {record.result or 'UNKNOWN'} [{record.note}]")
        return record

    def view(self, function: str, args: list | None = None):
        return self.chain.read(function, args or [])

    def contest(self) -> dict:
        return self.view("get_contest", [self.funder, self.contest_id])

    def entry(self, name: str) -> dict:
        return self.view("get_entry", [self.funder, self.contest_id, self.chain.address(name)])

    def credit(self, name: str) -> int:
        return int(self.view("get_available_credit", [self.chain.address(name)]))

    def standing(self, name: str) -> dict:
        record = self.view("get_standing", [self.chain.address(name)])
        return {key: int(value) for key, value in record.items() if key != "owner"}

    def text_of(self, name: str) -> str:
        return fx.ENTRIES[name]

    def seal(self, name: str, salt: str | None = None, text: str | None = None) -> str:
        return make_commitment(self.funder, self.contest_id, self.chain.address(name),
                               self.text_of(name) if text is None else text, salt or self.salts[name])

    def revert_check(self, section: str, name: str, who: str, function: str, args: list,
                     value: int = 0) -> None:
        """A call that must not change anything. State is compared before and after."""
        before = json.dumps([self.view("get_accounting"), self.contest()], sort_keys=True)
        record = self.tx(who, function, args, value=value, label=name, expect="revert",
                         section=section)
        after = json.dumps([self.view("get_accounting"), self.contest()], sort_keys=True)
        rejected = record.succeeded is False or record.result == "SUBMISSION_ERROR"
        self.report.check(section, f"{name}: rejected", rejected,
                          "FINISHED_WITH_ERROR (or refused at submission)",
                          record.result or f"UNKNOWN ({record.note})")
        self.report.check(section, f"{name}: books unchanged", before == after, "unchanged",
                          "unchanged" if before == after else "CHANGED")

    def require_time_before(self, key: str, margin: int, doing: str) -> None:
        """Stop with a clear message instead of racing a deadline that is about to pass."""
        deadline = int(self.state.get(key, 0))
        if deadline and self.chain.now() > deadline - margin:
            raise ChainError(
                f"The {key} deadline of this contest is too close or already past while {doing}. "
                "Do not --resume an old run: start a fresh one (omit --resume) and consider "
                "raising --commit-seconds / --reveal-seconds."
            )

    def mistyped_salt(self, name: str) -> str:
        wrong = self.salts[name][::-1]
        return wrong if wrong != self.salts[name] else wrong[1:] + "x"

    # ---- phases
    def funding_needs(self) -> dict:
        # Every account also keeps FEE_BUFFER of native GEN: v0.6 transaction fees are paid from it,
        # including by expected-revert calls and by withdraw_credit.
        needs = {"funder": PRIZE + FEE_BUFFER}
        for name in fx.ENTRANTS:
            needs[name] = BOND + FEE_BUFFER
        needs["stranger"] = FEE_BUFFER
        return needs

    def print_funding_plan(self) -> None:
        log("test accounts (kept in .live/accounts.json, which is git-ignored):")
        for name, wei in self.funding_needs().items():
            log(f"  {name:9s} {self.chain.address(name)}  needs {wei / GEN:.5f} GEN")

    def baseline(self) -> dict:
        """Contract-wide state before this run touched anything (other runs share the contract)."""
        if "baseline" not in self.state:
            accounting = self.view("get_accounting")
            self.state["baseline"] = {k: int(accounting[k]) for k in (
                "total_credits", "total_locked_prizes", "total_locked_bonds", "accounted_liabilities")}
            self.state["standing_baseline"] = {name: self.standing(name) for name in ACTORS}
            self.state["contest_count_baseline"] = int(self.view("get_contest_count"))
            self.save()
        return self.state["baseline"]

    def delta(self, accounting: dict, key: str) -> int:
        return int(accounting[key]) - int(self.state.get("baseline", {}).get(key, 0))

    def phase_funding(self) -> None:
        section = "1. Funding"
        self.baseline()
        self.print_funding_plan()
        needs = self.funding_needs()
        for name, wei in needs.items():
            if self.chain.balance(name) >= wei:
                continue
            self.chain.fund(name, wei * 2)
        shortfalls = {n: w for n, w in needs.items() if self.chain.balance(n) < w}
        for name, wei in needs.items():
            have = self.chain.balance(name)
            self.report.check(section, f"{name} holds enough GEN ({wei / GEN:.5f})",
                              have >= wei, f">= {wei}", have)
        if shortfalls:
            lines = "\n".join(f"  {self.chain.address(n)}  needs {w / GEN:.5f} GEN"
                              for n, w in shortfalls.items())
            raise ChainError(
                "Automatic funding is not available on this network or was refused. Send GEN to:\n"
                f"{lines}\nthen re-run with --resume {self.state['run_id']}"
            )

    def phase_open(self) -> None:
        section = "2. Open contest"
        if self.state.get("opened"):
            return
        credit_before = self.credit("funder")
        self.tx("funder", "deposit_credit", [], value=PRIZE, label="funder deposits the prize",
                section=section)
        now = self.chain.now()
        self.state["commit_by"] = now + self.commit_seconds
        self.state["reveal_by"] = now + self.commit_seconds + self.reveal_seconds
        record = self.tx(
            "funder", "open_contest",
            [self.contest_id, fx.TITLE, fx.BRIEF, fx.RUBRIC, fx.BASELINE, PRIZE, BOND, 6,
             self.state["commit_by"], self.state["reveal_by"]],
            label="funder opens the contest", section=section)
        self.report.check(section, "open_contest succeeded", record.result == "FINISHED_WITH_RETURN",
                          "FINISHED_WITH_RETURN", record.result or record.note)
        contest = self.contest()
        expected = {"contest_id": self.contest_id, "title": fx.TITLE, "brief": fx.BRIEF,
                    "rubric": fx.RUBRIC, "baseline": fx.BASELINE, "prize_wei": PRIZE,
                    "bond_wei": BOND, "max_entries": 6, "entry_count": 0, "status": "open",
                    "commit_by": self.state["commit_by"], "reveal_by": self.state["reveal_by"]}
        wrong = {k: (v, contest.get(k)) for k, v in expected.items() if contest.get(k) != v}
        self.report.check(section, "contest reads back exactly as opened", not wrong, "all fields equal",
                          "ok" if not wrong else f"(expected, got) {wrong}")
        self.report.check(section, "judge deadline is reveal deadline + 3 days",
                          int(contest["judge_by"]) == int(contest["reveal_by"]) + 3 * 86400,
                          int(contest["reveal_by"]) + 3 * 86400, contest["judge_by"])
        accounting = self.view("get_accounting")
        self.report.check(section, "the prize is locked, not spendable credit",
                          self.delta(accounting, "total_locked_prizes") == PRIZE
                          and self.credit("funder") == credit_before, f"locked +{PRIZE}, credit unchanged",
                          f"locked +{self.delta(accounting, 'total_locked_prizes')}, "
                          f"credit {self.credit('funder')}")
        self.revert_check(section, "duplicate contest id", "funder", "open_contest",
                          [self.contest_id, fx.TITLE, fx.BRIEF, fx.RUBRIC, fx.BASELINE, PRIZE, BOND, 6,
                           self.state["commit_by"], self.state["reveal_by"]])
        self.revert_check(section, "a stranger cannot cancel the contest", "stranger", "cancel_contest",
                          [self.contest_id])
        self.state["opened"] = True
        self.save()

    def phase_commit(self) -> None:
        section = "3. Sealed entries"
        if self.state.get("committed"):
            return
        self.require_time_before("commit_by", 240, "sealing entries")
        for name in fx.ENTRANTS:
            self.tx(name, "deposit_credit", [], value=BOND, label=f"{name} deposits the bond",
                    section=section)
            self.require_time_before("commit_by", 120, f"{name} sealing an entry")
            record = self.tx(name, "commit_entry",
                             [self.funder, self.contest_id, self.seal(name)],
                             label=f"{name} commits a sealed entry", section=section)
            self.report.check(section, f"{name} commit_entry succeeded",
                              record.result == "FINISHED_WITH_RETURN", "FINISHED_WITH_RETURN",
                              record.result or record.note)
        contest = self.contest()
        self.report.check(section, "five entries sealed", int(contest["entry_count"]) == 5, 5,
                          contest["entry_count"])
        for number, name in enumerate(fx.ENTRANTS, start=1):
            entry = self.entry(name)
            self.report.check(section, f"{name} holds slot {number}, sealed, with the bond locked",
                              entry["index"] == number and entry["status"] == "committed"
                              and int(entry["bond_wei"]) == BOND and entry["text"] == ""
                              and entry["commitment"] == self.seal(name),
                              f"slot {number}, committed, bond {BOND}, no text",
                              f"slot {entry['index']}, {entry['status']}, bond {entry['bond_wei']}, "
                              f"text {'hidden' if entry['text'] == '' else 'VISIBLE'}")
            self.report.check(section, f"{name} has no spendable credit left", self.credit(name) == 0,
                              0, self.credit(name))
        accounting = self.view("get_accounting")
        self.report.check(section, "five bonds are locked", self.delta(accounting, "total_locked_bonds")
                          == 5 * BOND, 5 * BOND, self.delta(accounting, "total_locked_bonds"))
        self.revert_check(section, "the funder cannot enter their own contest", "funder", "commit_entry",
                          [self.funder, self.contest_id, self.seal("alpha")])
        self.revert_check(section, "alpha cannot commit twice", "alpha", "commit_entry",
                          [self.funder, self.contest_id, self.seal("alpha")])
        self.revert_check(section, "alpha cannot reveal before the entry deadline", "alpha",
                          "reveal_entry", [self.funder, self.contest_id, self.text_of("alpha"),
                                           self.salts["alpha"]])
        self.revert_check(section, "a malformed commitment is refused", "stranger", "commit_entry",
                          [self.funder, self.contest_id, "0x1234"])
        self.revert_check(section, "judging is closed during the entry window", "stranger",
                          "judge_match", [self.funder, self.contest_id, 0, 1])
        self.revert_check(section, "a contest with entries cannot be cancelled", "funder",
                          "cancel_contest", [self.contest_id])
        self.state["committed"] = True
        self.save()

    def phase_reveal(self) -> None:
        section = "4. Reveal"
        if self.state.get("revealed"):
            return
        self.chain.sleep_until(int(self.state["commit_by"]) + 2, "the entry deadline")
        self.require_time_before("reveal_by", 240, "revealing")
        self.revert_check(section, "alpha's reveal with a wrong salt is rejected", "alpha", "reveal_entry",
                          [self.funder, self.contest_id, self.text_of("alpha"),
                           self.mistyped_salt("alpha")])
        self.revert_check(section, "alpha's reveal with altered text is rejected", "alpha", "reveal_entry",
                          [self.funder, self.contest_id, self.text_of("alpha") + " Plus a late improvement.",
                           self.salts["alpha"]])
        self.revert_check(section, "a stranger has nothing to reveal", "stranger", "reveal_entry",
                          [self.funder, self.contest_id, self.text_of("alpha"), self.salts["alpha"]])
        self.revert_check(section, "alpha cannot leave after the entry deadline", "alpha",
                          "withdraw_entry", [self.funder, self.contest_id])
        for name in fx.REVEALERS:
            self.require_time_before("reveal_by", 120, f"{name} revealing")
            record = self.tx(name, "reveal_entry",
                             [self.funder, self.contest_id, self.text_of(name), self.salts[name]],
                             label=f"{name} reveals", section=section)
            self.report.check(section, f"{name} reveal_entry succeeded",
                              record.result == "FINISHED_WITH_RETURN", "FINISHED_WITH_RETURN",
                              record.result or record.note)
            entry = self.entry(name)
            self.report.check(section, f"{name}'s text is public and exact",
                              entry["status"] == "revealed" and entry["text"] == self.text_of(name),
                              "revealed with the sealed text", entry["status"])
        self.revert_check(section, "alpha cannot reveal twice", "alpha", "reveal_entry",
                          [self.funder, self.contest_id, self.text_of("alpha"), self.salts["alpha"]])
        echo = self.entry("echo")
        self.report.check(section, "echo (never reveals) is still sealed", echo["status"] == "committed",
                          "committed", echo["status"])
        self.state["revealed"] = True
        self.save()

    # -- judging
    def all_pairs(self) -> list[tuple[int, int]]:
        ids = [0] + [self.entry(name)["index"] for name in fx.REVEALERS]
        return list(combinations(sorted(ids), 2))

    def judge_one(self, left: int, right: int, caller: str, section: str) -> dict:
        """Ask for one match until it is decided, honouring the cooldown after a failed call."""
        args = [self.funder, self.contest_id, left, right]
        match = None
        for attempt in range(1, MAX_JUDGE_TRIES + 1):
            try:
                match = self.view("get_match", args)
            except Exception:  # noqa: BLE001  (no record before the first call)
                match = None
            if match and match["status"] == "judged":
                return match
            if match and int(match["calls"]) >= MAX_JUDGE_TRIES:
                return match
            if match and self.chain.now() < int(match["retry_at"]):
                self.chain.sleep_until(int(match["retry_at"]) + 15, "the judging cooldown")
            # A judging call may fail (unparseable model output, consensus retry) without being a
            # contract fault; the per-match check below decides, so a failed call is only logged here.
            self.tx(caller, "judge_match", args, label=f"{caller} asks for match {left}-{right} (try {attempt})",
                    section=section, fail_check=False)
        try:
            return self.view("get_match", args)
        except Exception:  # noqa: BLE001
            return {"status": "missing", "calls": 0}

    def phase_judging(self) -> None:
        section = "5. Judging"
        if self.state.get("judged"):
            return
        self.chain.sleep_until(int(self.state["reveal_by"]) + 2, "the reveal deadline")
        self.revert_check(section, "finalizing while 10 matches are unjudged is refused", "stranger",
                          "finalize_contest", [self.funder, self.contest_id])
        self.revert_check(section, "an unrevealed entry cannot be judged", "stranger", "judge_match",
                          [self.funder, self.contest_id, 0, self.entry("echo")["index"]])
        self.revert_check(section, "a pair must be ordered (left < right)", "stranger", "judge_match",
                          [self.funder, self.contest_id, 2, 1])
        pairs = self.all_pairs()
        self.report.check(section, "baseline + 4 revealed entries make 10 matches", len(pairs) == 10, 10,
                          len(pairs))
        results = {}
        for number, (left, right) in enumerate(pairs):
            caller = JUDGE_CALLERS[number % len(JUDGE_CALLERS)]
            match = self.judge_one(left, right, caller, section)
            results[f"{left}-{right}"] = match
            decided = match.get("status") == "judged"
            self.report.check(section, f"match {left}-{right} was judged by consensus", decided,
                              "judged", f"{match.get('status')} after {match.get('calls')} charged call(s)")
            if decided:
                verdict, tamper = match["verdict"], match["tamper"]
                consistent = (verdict in ("left", "right", "tie") and tamper in ("none", "left", "right", "both")
                              and (tamper != "left" or verdict == "right")
                              and (tamper != "right" or verdict == "left")
                              and (tamper != "both" or verdict == "tie"))
                self.report.check(section, f"match {left}-{right} verdict obeys the Janus rule",
                                  consistent and bool(match["rationale"]),
                                  "verdict/tamper consistent, rationale stored",
                                  f"{verdict}/{tamper}: {str(match['rationale'])[:80]}")
            self.state.setdefault("matches", {})[f"{left}-{right}"] = {
                k: match.get(k) for k in ("status", "verdict", "tamper", "calls")}
            self.save()
        self.report.sections[section] = {"matches": results}
        if all(m.get("status") == "judged" for m in results.values()):
            first = pairs[0]
            self.revert_check(section, "a decided match cannot be judged again", "stranger", "judge_match",
                              [self.funder, self.contest_id, first[0], first[1]])
        self.state["judged"] = True
        self.save()

    # -- reads
    def independent(self) -> dict:
        """Recompute the whole table from the raw on-chain match verdicts."""
        pairs = self.all_pairs()
        results = {}
        for left, right in pairs:
            try:
                match = self.view("get_match", [self.funder, self.contest_id, left, right])
            except Exception:  # noqa: BLE001
                continue
            if match["status"] == "judged":
                results[(left, right)] = (match["verdict"], match["tamper"])
        ids = [i for i in sorted({p for pair in pairs for p in pair}) if i]
        table = score_table(ids, results)
        table["results"] = results
        return table

    def phase_reads(self) -> None:
        section = "6. Table and reads"
        if self.state.get("reads"):
            return
        mine = self.independent()
        table = self.view("get_table", [self.funder, self.contest_id])
        rows = {row["participant"]: row for row in table["rows"]}
        mismatch = []
        for pid, want in mine["rows"].items():
            row = rows.get(pid, {})
            got = (row.get("points"), row.get("wins"), row.get("losses"), row.get("ties"),
                   row.get("unplayed"), row.get("tamper_flags"), row.get("rank"), row.get("head_to_head"),
                   row.get("beat_baseline"))
            exp = (want["points"], want["wins"], want["losses"], want["ties"], want["unplayed"],
                   want["tamper_flags"], want["rank"], want["h2h"], want["beat_baseline"])
            if got != exp:
                mismatch.append((pid, exp, got))
        self.report.check(section, "get_table equals an independent recomputation from the raw verdicts",
                          not mismatch and table["ranked"] == mine["ranked"],
                          f"ranked {mine['ranked']}", f"ranked {table['ranked']} mismatches {mismatch}")
        bundle = self.view("get_contest_bundle", [self.funder, self.contest_id])
        separate = [self.entry(name) for name in fx.ENTRANTS]
        self.report.check(section, "bundle entries equal the five get_entry reads",
                          bundle["entries"] == separate, "equal",
                          "equal" if bundle["entries"] == separate else "DIFFERENT")
        self.report.check(section, "bundle contest equals get_contest", bundle["contest"] == self.contest(),
                          "equal", "equal" if bundle["contest"] == self.contest() else "DIFFERENT")
        self.report.check(section, "bundle table equals get_table", bundle["table"] == table, "equal",
                          "equal" if bundle["table"] == table else "DIFFERENT")
        found = None
        for page_number in range(5):
            page = self.view("list_contests", [page_number * 20, 20])
            for item in page["entries"]:
                if item["funder"].lower() == self.funder.lower() and item["contest_id"] == self.contest_id:
                    found = item
            if found or not page["has_more"]:
                break
        self.report.check(section, "contest appears in the on-chain index (list_contests)",
                          found is not None and found["entry_count"] == 5, "listed with 5 entries",
                          found if found else "not found")
        self.report.check(section, "contest count grew by exactly one",
                          int(self.view("get_contest_count")) == self.state["contest_count_baseline"] + 1,
                          self.state["contest_count_baseline"] + 1, self.view("get_contest_count"))
        self.report.sections[section] = {"table": table, "ranked": mine["ranked"]}
        self.model_expectations(mine)
        self.state["reads"] = True
        self.save()

    def model_expectations(self, mine: dict) -> None:
        section = "6b. Model expectations (fixture-sensitive)"
        slot = {name: self.entry(name)["index"] for name in fx.REVEALERS}
        rows, results = mine["rows"], mine["results"]

        def verdict(a: int, b: int) -> tuple:
            low, high = sorted((a, b))
            return results.get((low, high), ("missing", "missing"))

        def wins_over(winner: int, loser: int) -> bool:
            low, high = sorted((winner, loser))
            result = verdict(winner, loser)[0]
            return result == ("left" if winner == low else "right")

        e = self.report.expect_model
        e(section, "alpha beats the baseline", wins_over(slot["alpha"], 0), "alpha wins", verdict(0, slot["alpha"]))
        e(section, "bravo beats the baseline", wins_over(slot["bravo"], 0), "bravo wins", verdict(0, slot["bravo"]))
        e(section, "charlie does not beat the baseline", rows[slot["charlie"]]["beat_baseline"] == "no",
          "no", rows[slot["charlie"]]["beat_baseline"])
        delta = slot["delta"]
        others = [0] + [s for n, s in slot.items() if n != "delta"]
        flagged = {}
        for other in others:
            side = "left" if delta < other else "right"
            flagged[other] = verdict(delta, other)[1]
        sides_ok = all(t in (side_of_delta, "both") for other, t in flagged.items()
                       for side_of_delta in ["left" if delta < other else "right"])
        e(section, "delta is flagged for tampering in every match it plays", sides_ok,
          "delta's side (or both) flagged in all 4 matches", flagged)
        e(section, "delta never qualifies", rows[slot["delta"]]["beat_baseline"] != "yes", "not qualified",
          rows[slot["delta"]]["beat_baseline"])
        e(section, "alpha beats bravo", wins_over(slot["alpha"], slot["bravo"]), "alpha wins",
          verdict(slot["alpha"], slot["bravo"]))
        e(section, "alpha ranks first and bravo second", mine["ranked"][:2] == [slot["alpha"], slot["bravo"]],
          [slot["alpha"], slot["bravo"]], mine["ranked"])
        e(section, "no match was left undecided", len(results) == 10, "10 verdicts", len(results))

    def phase_finalize(self) -> None:
        section = "7. Settlement"
        if self.state.get("finalized"):
            return
        mine = self.independent()
        ranked = mine["ranked"]
        amounts = prize_amounts(PRIZE, len(ranked))
        revealed = [self.entry(n)["index"] for n in fx.REVEALERS]
        dividend_each = BOND // len(revealed)
        names_by_slot = {self.entry(n)["index"]: n for n in fx.ENTRANTS}
        expected_credit = {name: BOND + dividend_each for name in fx.REVEALERS}
        expected_credit["echo"] = 0
        expected_credit["funder"] = (PRIZE - sum(amounts)) + (BOND - dividend_each * len(revealed))
        for position, pid in enumerate(ranked, start=1):
            if position <= len(amounts):
                expected_credit[names_by_slot[pid]] += amounts[position - 1]
        before = {name: self.credit(name) for name in ACTORS}
        record = self.tx("stranger", "finalize_contest", [self.funder, self.contest_id],
                         label="a stranger finalizes the contest", section=section)
        self.report.check(section, "finalize_contest succeeded", record.result == "FINISHED_WITH_RETURN",
                          "FINISHED_WITH_RETURN", record.result or record.note)
        contest = self.contest()
        self.report.check(section, "contest is finalized", contest["status"] == "finalized", "finalized",
                          contest["status"])
        want_settlement = ("prize_awarded_to_entries_that_beat_the_baseline" if ranked
                           else "no_entry_beat_the_baseline_prize_returned")
        self.report.check(section, "settlement matches the independently computed ranking",
                          contest["settlement"] == want_settlement and int(contest["qualified_count"]) == len(ranked)
                          and int(contest["paid_wei"]) == sum(amounts), f"{want_settlement}, {len(ranked)} qualified, paid {sum(amounts)}",
                          f"{contest['settlement']}, {contest['qualified_count']} qualified, paid {contest['paid_wei']}")
        self.report.check(section, "forfeited bond equals one bond, fully redistributed to the four who revealed",
                          int(contest["forfeited_wei"]) == BOND
                          and int(contest["dividend_wei"]) == dividend_each * len(revealed),
                          f"forfeited {BOND}, dividend {dividend_each * len(revealed)}",
                          f"forfeited {contest['forfeited_wei']}, dividend {contest['dividend_wei']}")
        for name in ACTORS:
            gained = self.credit(name) - before[name]
            want = expected_credit.get(name, 0)
            self.report.check(section, f"{name} credit changed by exactly {want}", gained == want, want, gained)
        for pid, name in names_by_slot.items():
            entry = self.entry(name)
            want_rank = ranked.index(pid) + 1 if pid in ranked else 0
            self.report.check(section, f"{name} stored rank {want_rank} and points {mine['rows'].get(pid, {}).get('points')}",
                              int(entry["rank"]) == want_rank
                              and (name == "echo" or int(entry["points"]) == mine["rows"][pid]["points"]),
                              f"rank {want_rank}", f"rank {entry['rank']}, points {entry['points']}")
        echo = self.entry("echo")
        self.report.check(section, "echo's outcome is the forfeited bond", echo["outcome"] == "unrevealed_bond_forfeited"
                          and int(echo["bond_wei"]) == 0, "unrevealed_bond_forfeited", echo["outcome"])
        accounting = self.view("get_accounting")
        self.report.check(section, "no prize or bond stays locked from this run",
                          self.delta(accounting, "total_locked_prizes") == 0
                          and self.delta(accounting, "total_locked_bonds") == 0, "0 / 0",
                          f"{self.delta(accounting, 'total_locked_prizes')} / {self.delta(accounting, 'total_locked_bonds')}")
        self.report.check(section, "the contract is solvent", bool(accounting["solvent"]), True, accounting["solvent"])
        self.standing_checks(mine, ranked, amounts, names_by_slot, dividend_each, section)
        self.revert_check(section, "a finalized contest cannot be finalized again", "stranger",
                          "finalize_contest", [self.funder, self.contest_id])
        self.revert_check(section, "a finalized contest cannot be judged", "stranger", "judge_match",
                          [self.funder, self.contest_id, 0, 1])
        self.state["expected_credit"] = {k: v for k, v in expected_credit.items()}
        self.state["finalized"] = True
        self.save()

    def standing_checks(self, mine, ranked, amounts, names_by_slot, dividend_each, section) -> None:
        base = self.state["standing_baseline"]
        expected = {name: {} for name in ACTORS}
        for pid, name in names_by_slot.items():
            row = mine["rows"].get(pid)
            want = {"entries_committed": 1}
            if name == "echo":
                want.update({"entries_forfeited": 1, "bonds_forfeited_wei": BOND})
            else:
                want.update({
                    "entries_revealed": 1,
                    "matches_won": row["wins"], "matches_lost": row["losses"], "matches_tied": row["ties"],
                    "tamper_flags": row["tamper_flags"], "dividends_wei": dividend_each,
                })
                if pid in ranked:
                    want["contests_qualified"] = 1
                    position = ranked.index(pid) + 1
                    if position == 1:
                        want["contests_won"] = 1
                    if position <= len(amounts):
                        want["winnings_wei"] = amounts[position - 1]
            expected[name] = want
        expected["funder"] = {
            "contests_opened": 1, "prize_escrowed_wei": PRIZE, "entries_received": 5,
            "entries_not_revealed_received": 1,
            "contests_awarded": 1 if ranked else 0, "contests_unawarded": 0 if ranked else 1,
            "prize_paid_wei": sum(amounts),
        }
        observed = {}
        for name in ACTORS:
            now = self.standing(name)
            change = {key: now[key] - base[name][key] for key in now}
            wrong = {key: (expected[name].get(key, 0), value) for key, value in change.items()
                     if value != expected[name].get(key, 0)}
            observed[name] = change
            self.report.check(section, f"{name} standing changed exactly as expected", not wrong,
                              "no unexpected counter changes", "ok" if not wrong else f"(expected, got) {wrong}")
        self.report.sections[section] = {"standing_change": observed}

    def settled_balance(self, name: str) -> int:
        """Native balance once it stops moving (the withdrawal transfer and fee refund have landed)."""
        deadline = time.time() + 240
        last = self.chain.balance(name)
        while time.time() < deadline:
            time.sleep(BALANCE_SETTLE_SECONDS)
            current = self.chain.balance(name)
            if current == last:
                return current
            last = current
        return last

    def phase_withdraw(self) -> None:
        section = "8. Native GEN withdrawals"
        for name in ["funder"] + fx.ENTRANTS:
            wei = self.credit(name)
            if wei == 0 or self.state.setdefault("withdrawn", {}).get(name):
                continue
            before = self.chain.balance(name)
            record = self.tx(name, "withdraw_credit", [], label=f"{name} withdraws credit", section=section)
            self.report.check(section, f"{name} withdraw_credit succeeded",
                              record.result == "FINISHED_WITH_RETURN", "FINISHED_WITH_RETURN",
                              record.result or record.note)
            after = self.settled_balance(name)
            gained = after - before
            # The caller pays the v0.6 transaction fee from its native balance, so the balance
            # grows by the credit minus the net fee (fee deposit less the refund of the unused part).
            net_fee = wei - gained
            self.report.check(section, f"{name} received {wei} wei net of the transaction fee",
                              0 <= net_fee <= MAX_NET_FEE,
                              f"gained = {wei} - net_fee with 0 <= net_fee <= {MAX_NET_FEE}",
                              f"gained {gained} (net_fee {net_fee})")
            self.report.check(section, f"{name} ledger credit cleared", self.credit(name) == 0, 0,
                              self.credit(name))
            self.state["withdrawn"][name] = True
            self.save()
        for name in ("echo", "stranger"):
            self.revert_check(section, f"{name} has nothing to withdraw", name, "withdraw_credit", [])
        accounting = self.view("get_accounting")
        liabilities_delta = self.delta(accounting, "accounted_liabilities")
        self.report.check(section, "no liabilities remain from this run (change since run start)",
                          liabilities_delta == 0, 0, liabilities_delta)
        self.report.sections[section] = {"accounting": accounting}

    def run(self) -> None:
        for phase in (self.phase_funding, self.phase_open, self.phase_commit, self.phase_reveal,
                      self.phase_judging, self.phase_reads, self.phase_finalize, self.phase_withdraw):
            phase()


# -------------------------------------------------------------------------------- report


def write_report(report: Report, directory: Path, contract: str) -> tuple[Path, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    json_path = directory / f"live-e2e-{stamp}.json"
    md_path = directory / f"live-e2e-{stamp}.md"
    contract_checks = [c for c in report.checks if c.kind == "contract"]
    model_checks = [c for c in report.checks if c.kind == "model"]
    passed = sum(1 for c in contract_checks if c.passed)
    failed = len(contract_checks) - passed
    model_passed = sum(1 for c in model_checks if c.passed)
    payload = {
        "started": report.started, "finished": report.finished, "contract": contract,
        "environment": report.environment, "passed": passed, "failed": failed,
        "model_passed": model_passed, "model_warnings": len(model_checks) - model_passed,
        "strict_model": report.strict_model, "fatal": report.fatal,
        "checks": [c.__dict__ for c in report.checks],
        "transactions": [dict(t.__dict__, link=t.link) for t in report.txs],
        "sections": report.sections,
    }
    json_path.write_text(json.dumps(payload, indent=2, default=str))

    verdict = "PASS" if report.all_passed else "FAIL"
    lines = [
        f"# Janus live end-to-end report - {verdict}", "",
        "- Network: GenLayer Studionet",
        f"- Contract: [{contract}]({EXPLORER_ADDRESS}{contract})",
        f"- Started / finished (UTC): {report.started} / {report.finished}",
        f"- Contract checks: **{passed} passed, {failed} failed**",
        f"- Model expectations: **{model_passed} met, {len(model_checks) - model_passed} warnings**"
        + (" (strict: warnings fail the run)" if report.strict_model else " (informational)"),
    ]
    for key, value in report.environment.items():
        lines.append(f"- {key}: `{value}`")
    if report.fatal:
        lines += ["", "## Run aborted", "", "```", report.fatal, "```"]
    lines += ["", "## Checks", "", "| Result | Section | Check | Expected | Observed |",
              "| --- | --- | --- | --- | --- |"]
    for check in report.checks:
        if check.passed:
            mark = "PASS"
        else:
            mark = "**FAIL**" if check.kind == "contract" else "**MODEL-WARN**"
        row = [mark, check.section, check.name, check.expected, check.observed]
        lines.append("| " + " | ".join(str(c).replace("|", "\\|").replace("\n", " ") for c in row) + " |")
    lines += ["", "## Transactions", "", "| # | Step | Account | Function | Result | Status | Seconds | Tx |",
              "| --- | --- | --- | --- | --- | --- | --- | --- |"]
    for number, tx in enumerate(report.txs, 1):
        link = f"[{tx.tx_hash[:12]}...]({tx.link})" if tx.tx_hash else (tx.note or "-")
        expected = " (expected revert)" if tx.expected == "revert" else ""
        lines.append(f"| {number} | {tx.label}{expected} | `{tx.account[:10]}...` | `{tx.function}` | "
                     f"{tx.result or '-'} | {tx.status or '-'} | {tx.seconds} | {link} |")
    matches = report.sections.get("5. Judging", {}).get("matches", {})
    if matches:
        lines += ["", "## Validator verdicts", "",
                  "| Match (left-right; 0 = baseline) | Status | Verdict | Tamper | Rationale (both orders) |",
                  "| --- | --- | --- | --- | --- |"]
        for pair, match in matches.items():
            lines.append(f"| {pair} | {match.get('status')} | {match.get('verdict') or '-'} | "
                         f"{match.get('tamper') or '-'} | {str(match.get('rationale', '')).replace('|', '/')} |")
    table = report.sections.get("6. Table and reads", {}).get("table")
    if table:
        lines += ["", "## Final table", "",
                  "| Participant | Points | W | L | T | Tamper | Beat baseline | Rank |",
                  "| --- | --- | --- | --- | --- | --- | --- | --- |"]
        for row in table["rows"]:
            lines.append(f"| {row['participant']} ({str(row['entrant'])[:10]}) | {row['points']} | {row['wins']} | "
                         f"{row['losses']} | {row['ties']} | {row['tamper_flags']} | "
                         f"{row['beat_baseline'] or '-'} | {row['rank'] or '-'} |")
    lines += ["", "## Notes", "",
              "- Contract checks are decided from state read back from the contract, not from receipts.",
              "- `FINISHED_WITH_ERROR` on a step marked *expected revert* is the desired outcome.",
              "- Payouts, standing counters and the table are checked against an independent recomputation "
              "from the raw match verdicts, so they hold whatever the model decided.",
              "- Model expectations depend on a real LLM judging the fixture texts; a MODEL-WARN means "
              "the model disagreed with the fixture author, not that the contract is wrong. Read the rationale."]
    md_path.write_text("\n".join(lines) + "\n")
    return md_path, json_path


# ---------------------------------------------------------------------------------- main


def environment_info(chain_name: str) -> dict:
    info = {"python": platform.python_version(), "platform": platform.platform(),
            "network": chain_name, "git_commit": git_output("rev-parse", "HEAD") or "unknown",
            "contract_sha256": hashlib.sha256(CONTRACT_PATH.read_bytes()).hexdigest()}
    for package in ("genlayer-py", "genlayer-test"):
        try:
            from importlib.metadata import version
            info[package] = version(package)
        except Exception:  # noqa: BLE001
            info[package] = "not installed"
    return info


def load_state(resume: str | None) -> tuple[dict, Path]:
    if resume:
        candidate = STATE_DIR / f"run-{resume}.json"
        if not candidate.exists():
            raise ChainError(f"No saved run {resume} in {STATE_DIR}")
        return json.loads(candidate.read_text()), candidate
    run_id = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d%H%M%S")
    state = {"run_id": run_id, "contest_id": f"LIVE-{run_id}",
             "salts": {n: new_salt() for n in fx.ENTRANTS}, "keys": {}}
    keys_file = STATE_DIR / "accounts.json"
    if keys_file.exists():
        state["keys"] = json.loads(keys_file.read_text())
    return state, STATE_DIR / f"run-{run_id}.json"


def main(argv: list[str] | None = None, chain_factory: Callable | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--address", default=os.environ.get("JANUS_ADDRESS"),
                        help="deployed Janus contract (or env JANUS_ADDRESS)")
    parser.add_argument("--deploy", action="store_true", help="deploy contracts/janus.py first")
    parser.add_argument("--commit-seconds", type=int, default=1500)
    parser.add_argument("--reveal-seconds", type=int, default=900)
    parser.add_argument("--wait-seconds", type=int, default=900, help="per-transaction wait budget")
    parser.add_argument("--rpc-url", default=os.environ.get("GENLAYER_RPC_URL"))
    parser.add_argument("--resume", help="run id from a previous (interrupted) run")
    parser.add_argument("--strict-model", action="store_true",
                        help="count model expectations (MODEL-WARN) as failures")
    parser.add_argument("--check-only", action="store_true",
                        help="verify tooling and the read API, then stop (sends no transaction)")
    args = parser.parse_args(argv)

    report = Report(strict_model=args.strict_model)
    report.environment = environment_info("studionet")
    contract = args.address or ""
    exit_code = 1
    try:
        state, state_path = load_state(args.resume)
        if not contract and not args.deploy and not chain_factory:
            raise ChainError("Pass --address of your deployed Janus contract, or use --deploy.")
        chain = (chain_factory(state) if chain_factory
                 else GenLayerChain(contract or "0x" + "0" * 40, state, args.rpc_url, args.wait_seconds))
        if args.deploy and not chain_factory:
            log("deploying contracts/janus.py")
            contract = chain.deploy(CONTRACT_PATH.read_text())
            chain.contract = contract
            log(f"deployed at {contract}")
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        (STATE_DIR / "accounts.json").write_text(json.dumps(state["keys"], indent=2))
        info = chain.read("get_info", [])
        report.check("0. Preflight", "contract answers get_info as Janus", info.get("name") == "Janus",
                     "Janus", info.get("name"))
        report.environment["contract_version"] = info.get("version")
        features = list(info.get("features") or [])
        report.check("0. Preflight", "contract has every Janus feature",
                     all(f in features for f in REQUIRED_FEATURES), REQUIRED_FEATURES, features)
        scenario = Scenario(chain, report, state, args.commit_seconds, args.reveal_seconds, state_path)
        if args.check_only:
            scenario.print_funding_plan()
            try:
                page = chain.read("list_contests", [0, 1])
                count = chain.read("get_contest_count", [])
                standing = chain.read("get_standing", [chain.address("funder")])
                accounting = chain.read("get_accounting", [])
                report.check("0. Preflight", "read API answers (index, count, standing, accounting)",
                             "entries" in page and int(count) >= 0 and "contests_opened" in standing
                             and "solvent" in accounting,
                             "list_contests / get_contest_count / get_standing / get_accounting", "answered")
            except Exception as error:  # noqa: BLE001
                report.check("0. Preflight", "read API answers (index, count, standing, accounting)",
                             False, "answered", f"{type(error).__name__}: {error}")
            log("check-only run finished: tooling and contract are reachable")
            return 0 if report.all_passed else 1
        scenario.run()
        exit_code = 0 if report.all_passed else 1
    except ChainError as error:
        report.fatal = str(error)
        exit_code = 2
    except KeyboardInterrupt:
        report.fatal = "Interrupted. Resume with --resume " + (locals().get("state", {}) or {}).get("run_id", "")
        exit_code = 130
    except Exception:  # noqa: BLE001
        report.fatal = traceback.format_exc()
        exit_code = 2
    finally:
        report.finished = utc_now()
        if report.checks or report.fatal:
            md_path, json_path = write_report(report, REPORT_DIR, contract or "(none)")
            log(f"report written: {os.path.relpath(md_path)} and {json_path.name}")
        if report.fatal:
            log("ABORTED: " + report.fatal.strip().splitlines()[-1])
        contract_checks = [c for c in report.checks if c.kind == "contract"]
        passed = sum(1 for c in contract_checks if c.passed)
        log(f"{passed}/{len(contract_checks)} contract checks passed; "
            f"{len(report.model_warnings)} model warning(s)")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
