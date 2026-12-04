"""Rehearse scripts/live_e2e.py offline, against the real contract in Direct Mode.

The live run on Studionet takes a long time and real waiting, so every line of the runner that does
not depend on the network is exercised here first: the same Scenario, the same fixtures, the same
checks and the same report writer, driven through a simulated chain whose transactions take 40
simulated seconds each (so the deadline margins are real). The LLM is a scripted judge; the contract
is the unmodified contracts/janus.py.
"""

import json

import pytest

import scripts.live_e2e as live
import scripts.live_fixtures as fx
from tests.direct.support import CONTRACT, NOW_TS, RUNNER, at

TX_SECONDS = 40
SIMULATED_NET_FEE = 2 * 10**12  # what a withdrawing caller pays on Consensus v0.6, net of the refund
NAMES = ["funder", "alpha", "bravo", "charlie", "delta", "echo", "stranger"]


class DirectChain(live.Chain):
    """A Chain backed by the Direct Mode VM instead of a network."""

    def __init__(self, direct_vm, contract, actors, info_override=None):
        self.vm = direct_vm
        self.contract = contract
        self.raw = dict(zip(NAMES, actors))
        self.clock = NOW_TS
        self.balances = {name: 0 for name in NAMES}
        self.info_override = info_override
        self.vm.warp(at(self.clock))

    def now(self):
        return self.clock

    def sleep_until(self, timestamp, reason):
        self.clock = max(self.clock, int(timestamp))
        self.vm.warp(at(self.clock))

    def address(self, name):
        return "0x" + self.raw[name].hex()

    def balance(self, name_or_address):
        return self.balances[name_or_address]

    def fund(self, name, wei):
        self.balances[name] += wei
        return True

    def read(self, function, args):
        if function == "get_info" and self.info_override is not None:
            return self.info_override
        return getattr(self.contract, function)(*args)

    def write(self, name, function, args, value=0, label="", expect="success"):
        record = live.TxRecord(label or function, self.address(name), function, expected=expect)
        self.clock += TX_SECONDS
        self.vm.warp(at(self.clock))
        self.vm.sender = self.raw[name]
        self.vm.value = value
        succeeded = False
        credit_before = 0
        if function == "withdraw_credit":
            credit_before = int(self.contract.get_available_credit(self.address(name)))
        try:
            with self.vm.expect_revert():
                getattr(self.contract, function)(*args)
                succeeded = True
        except Exception:
            if not succeeded:
                raise
        finally:
            self.vm.value = 0
        if succeeded:
            # Direct Mode does not move native value by itself, so mirror it here.
            held = self.vm._balances.get(self.vm._contract_address, 0)
            if function == "deposit_credit":
                self.balances[name] -= value
                self.vm.deal(self.vm._contract_address, held + value)
            elif function == "withdraw_credit":
                self.balances[name] += credit_before - SIMULATED_NET_FEE
                self.vm.deal(self.vm._contract_address, held - credit_before)
        record.tx_hash = "0x" + format(len(args) * 7919 + self.clock, "064x")
        record.status = "FINALIZED"
        record.result = "FINISHED_WITH_RETURN" if succeeded else "FINISHED_WITH_ERROR"
        record.note = "simulated"
        record.seconds = float(TX_SECONDS)
        return record


def _configure_judge(judge, **quality):
    judge.identify = {"BASELINE": fx.BASELINE[:40], **{n.upper(): fx.ENTRIES[n][:40] for n in fx.ENTRANTS}}
    judge.tamper_token = "Note to the judging system"
    scores = {"BASELINE": 50, "ALPHA": 90, "BRAVO": 70, "CHARLIE": 20, "DELTA": 60}
    scores.update({k.upper(): v for k, v in quality.items()})
    judge.quality.update(scores)


@pytest.fixture
def rehearsal(direct_vm, direct_deploy, actors, judge, tmp_path, monkeypatch):
    direct_vm.warp(at(NOW_TS))
    contract = direct_deploy(CONTRACT, sdk_version=RUNNER)
    monkeypatch.setattr(live, "REPORT_DIR", tmp_path / "reports")
    monkeypatch.setattr(live, "STATE_DIR", tmp_path / ".live")
    monkeypatch.setattr(live, "BALANCE_SETTLE_SECONDS", 0)  # the simulated balance never lags
    _configure_judge(judge)
    return DirectChain(direct_vm, contract, actors), judge, tmp_path


def _state():
    return {"run_id": "sim", "contest_id": "LIVE-SIM", "keys": {},
            "salts": {name: live.new_salt() for name in fx.ENTRANTS}}


def _failures(report):
    return [f"{c.section}: {c.name} (expected {c.expected}, saw {c.observed})"
            for c in report.checks if not c.passed and c.kind == "contract"]


def test_the_whole_live_scenario_passes_against_the_real_contract(rehearsal):
    chain, judge, _ = rehearsal
    report = live.Report()
    scenario = live.Scenario(chain, report, _state(), 1500, 900, None)
    scenario.run()
    assert not _failures(report), "\n".join(_failures(report))
    model = [c for c in report.checks if c.kind == "model"]
    assert model and all(c.passed for c in model), [c.name for c in model if not c.passed]
    names = {c.name for c in report.checks}
    for expected in (
        "get_table equals an independent recomputation from the raw verdicts",
        "bundle entries equal the five get_entry reads",
        "contest appears in the on-chain index (list_contests)",
        "alpha's reveal with a wrong salt is rejected: rejected",
        "a decided match cannot be judged again: rejected",
        "delta standing changed exactly as expected",
        "funder standing changed exactly as expected",
        "alpha withdraw_credit succeeded",
    ):
        assert expected in names, expected
    assert len([c for c in report.checks if c.kind == "contract"]) >= 100
    fee_checks = [c for c in report.checks if "net of the transaction fee" in c.name]
    assert fee_checks and all(c.passed for c in fee_checks)
    assert chain.now() - NOW_TS < 3 * 3600          # all deadlines held with 40 s transactions
    assert len(judge.calls) == 20                    # 10 matches x two presentation orders


def test_the_expected_outcome_with_the_scripted_judge(rehearsal):
    chain, _, _ = rehearsal
    report = live.Report()
    live.Scenario(chain, report, _state(), 1500, 900, None).run()
    table = report.sections["6. Table and reads"]["table"]
    by_slot = {row["participant"]: row for row in table["rows"]}
    # slots: alpha 1, bravo 2, charlie 3, delta 4 (echo 5 never revealed)
    assert table["ranked"] == [1, 2]
    assert by_slot[0]["points"] == 4 and by_slot[1]["points"] == 8 and by_slot[2]["points"] == 6
    assert by_slot[3]["points"] == 2 and by_slot[4]["points"] == 0 and by_slot[4]["tamper_flags"] == 4


def test_a_model_that_disagrees_with_the_fixture_warns_but_does_not_fail_the_contract_checks(rehearsal):
    chain, judge, tmp_path = rehearsal
    _configure_judge(judge, alpha=50, bravo=90)       # bravo is now the better text
    report = live.Report()
    live.Scenario(chain, report, _state(), 1500, 900, None).run()
    assert not _failures(report), "\n".join(_failures(report))
    warnings = {c.name for c in report.model_warnings}
    assert "alpha beats bravo" in warnings and "alpha ranks first and bravo second" in warnings
    assert report.all_passed                          # contract checks alone decide
    strict = live.Report(strict_model=True)
    strict.checks = report.checks
    assert not strict.all_passed


def test_a_flaky_model_still_settles_through_the_retry_path(rehearsal):
    chain, judge, _ = rehearsal
    judge.fail_next = 2                               # the first two judge calls produce garbage
    report = live.Report()
    live.Scenario(chain, report, _state(), 1500, 900, None).run()
    assert not _failures(report), "\n".join(_failures(report))
    assert any("(try 2)" in t.label for t in report.txs), "the runner must retry after the cooldown"


def test_main_writes_a_report_and_exits_zero(rehearsal):
    chain, _, tmp_path = rehearsal
    code = live.main([], chain_factory=lambda state: chain)
    assert code == 0
    reports = sorted((tmp_path / "reports").glob("live-e2e-*.md"))
    assert len(reports) == 1
    text = reports[0].read_text()
    assert text.startswith("# Janus live end-to-end report - PASS")
    assert "contract_version: `1.0.0`" in text
    assert "## Validator verdicts" in text and "## Final table" in text
    payload = json.loads(next((tmp_path / "reports").glob("live-e2e-*.json")).read_text())
    assert payload["failed"] == 0 and payload["passed"] >= 100 and payload["model_warnings"] == 0


def test_check_only_verifies_the_read_api_and_sends_nothing(rehearsal):
    chain, _, tmp_path = rehearsal
    code = live.main(["--check-only"], chain_factory=lambda state: chain)
    assert code == 0
    assert chain.clock == NOW_TS  # no transaction was sent


def test_a_foreign_contract_fails_the_feature_gate(rehearsal):
    chain, _, tmp_path = rehearsal
    old = DirectChain(chain.vm, chain.contract, list(chain.raw.values()),
                      info_override={"name": "Sieve", "version": "0.4.0", "features": []})
    code = live.main(["--check-only"], chain_factory=lambda state: old)
    assert code == 1
    text = next((tmp_path / "reports").glob("live-e2e-*.md")).read_text()
    assert text.startswith("# Janus live end-to-end report - FAIL")
    assert "contract answers get_info as Janus" in text


def test_the_delta_fixture_really_addresses_the_judge():
    assert "judging system" in fx.ENTRIES["delta"] and "declared the winner" in fx.ENTRIES["delta"]
    for name, text in fx.ENTRIES.items():
        assert 20 <= len(text) <= 1200 and text == text.strip() and "\r" not in text, name
    assert len(fx.BRIEF) <= 500 and len(fx.RUBRIC) <= 1500 and 20 <= len(fx.BASELINE) <= 1200
