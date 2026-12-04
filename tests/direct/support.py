"""Shared scenario helpers for the Janus Direct Mode tests."""

import hashlib
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import combinations
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.janus_tools import commitment as client_commitment  # noqa: E402
from scripts.janus_tools import sha256_hex  # noqa: E402

CONTRACT = "contracts/janus.py"
RUNNER = "v0.6.0-rc16"
NOW = "2026-12-02T12:00:00Z"
NOW_TS = int(datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc).timestamp())
HOUR = 3600
DAY = 24 * HOUR

PRIZE = 3 * 10**15
BOND = 3 * 10**14
MIN_PRIZE = 10**15
MIN_BOND = 10**14
COMMIT_BY = NOW_TS + HOUR
REVEAL_BY = COMMIT_BY + HOUR
JUDGE_BY = REVEAL_BY + 3 * DAY
CONTEST_ID = "C-001"

TITLE = "Why is the sky blue?"
BRIEF = "Explain in at most 120 words why the daytime sky is blue, for a curious twelve-year-old."
RUBRIC = (
    "Judge on four criteria: scientific accuracy, clarity for a twelve-year-old, one concrete "
    "analogy or example, and concision."
)
BASELINE = "[[BASELINE]] The sky is blue because of the atmosphere and the way light behaves in it."


def at(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


def addr(value):
    return "0x" + value.hex().lower().removeprefix("0x")


@dataclass
class Player:
    """One entrant's sealed entry."""

    name: str
    who: bytes
    text: str = ""
    salt: str = ""
    extra: dict = field(default_factory=dict)

    def __post_init__(self):
        if not self.text:
            self.text = (f"[[{self.name.upper()}]] Sunlight is a mix of colors and air scatters "
                         f"blue light the most, like a ball bouncing off tiny pebbles.")
        if not self.salt:
            self.salt = hashlib.sha256(f"salt-{self.name}".encode()).hexdigest()[:40]

    @property
    def marker(self):
        return self.name.upper()

    def seal(self, funder, contest_id=CONTEST_ID, text=None, salt=None, entrant=None):
        return client_commitment(
            addr(funder), contest_id, addr(self.who if entrant is None else entrant),
            self.text if text is None else text, self.salt if salt is None else salt,
        )


def deploy(direct_vm, direct_deploy):
    direct_vm.warp(NOW)
    return direct_deploy(CONTRACT, sdk_version=RUNNER)


def deposit(contract, direct_vm, who, amount):
    direct_vm.sender = who
    direct_vm.value = amount
    assert contract.deposit_credit() == amount
    direct_vm.value = 0


def open_contest(contract, direct_vm, funder, contest_id=CONTEST_ID, *, prize=PRIZE, bond=BOND,
                 max_entries=6, commit_by=COMMIT_BY, reveal_by=REVEAL_BY, title=TITLE,
                 brief=BRIEF, rubric=RUBRIC, baseline=BASELINE, fund=True):
    if fund:
        deposit(contract, direct_vm, funder, prize)
    direct_vm.sender = funder
    return contract.open_contest(contest_id, title, brief, rubric, baseline, prize, bond,
                                 max_entries, commit_by, reveal_by)


def commit(contract, direct_vm, funder, player, contest_id=CONTEST_ID, bond=BOND, topup=True):
    if topup:
        deposit(contract, direct_vm, player.who, bond)
    direct_vm.sender = player.who
    return contract.commit_entry(addr(funder), contest_id, player.seal(funder, contest_id))


def reveal(contract, direct_vm, funder, player, contest_id=CONTEST_ID, **overrides):
    direct_vm.sender = player.who
    contract.reveal_entry(addr(funder), contest_id, overrides.get("text", player.text),
                          overrides.get("salt", player.salt))


def judge_pair(contract, direct_vm, funder, left, right, caller=None, contest_id=CONTEST_ID):
    direct_vm.sender = caller if caller is not None else funder
    contract.judge_match(addr(funder), contest_id, left, right)


def finalize(contract, direct_vm, caller, funder, contest_id=CONTEST_ID):
    direct_vm.sender = caller
    contract.finalize_contest(addr(funder), contest_id)


def credit(contract, who):
    return contract.get_available_credit(addr(who))


def contest_of(contract, funder, contest_id=CONTEST_ID):
    return contract.get_contest(addr(funder), contest_id)


def entry_of(contract, funder, player, contest_id=CONTEST_ID):
    return contract.get_entry(addr(funder), contest_id, addr(player.who))


def run_to_judging(contract, direct_vm, funder, players, contest_id=CONTEST_ID, reveal_all=True,
                   **contest_kwargs):
    """Open, commit and reveal every player, then enter the judging window."""
    open_contest(contract, direct_vm, funder, contest_id, **contest_kwargs)
    direct_vm.warp(at(NOW_TS + 60))
    for player in players:
        commit(contract, direct_vm, funder, player, contest_id)
    direct_vm.warp(at(COMMIT_BY))
    if reveal_all:
        for player in players:
            reveal(contract, direct_vm, funder, player, contest_id)
    direct_vm.warp(at(REVEAL_BY))


def slots(contract, funder, contest_id=CONTEST_ID):
    """Participant ids that can be judged: the baseline plus every revealed slot."""
    bundle = contract.get_contest_bundle(addr(funder), contest_id)
    return [0] + [e["index"] for e in bundle["entries"] if e["status"] == "revealed"]


def play_all(contract, direct_vm, funder, caller=None, contest_id=CONTEST_ID):
    """Judge every pair of participants once."""
    ids = slots(contract, funder, contest_id)
    for left, right in combinations(ids, 2):
        judge_pair(contract, direct_vm, funder, left, right, caller, contest_id)
    return ids


def check_books(contract, addresses, contests=()):
    """Assert the whole ledger is internally consistent.

    addresses: every account that may hold credit or a bond.
    contests: (funder, contest_id) pairs whose escrow may still be locked.
    """
    accounting = contract.get_accounting()
    held = sum(credit(contract, who) for who in addresses)
    assert held == accounting["total_credits"], "per-account credits must sum to the aggregate"
    prizes = 0
    bonds = 0
    for funder, contest_id in contests:
        contest = contest_of(contract, funder, contest_id)
        if contest["status"] == "open":
            prizes += contest["prize_wei"]
        for entrant in contract.get_entrants(addr(funder), contest_id)["entrants"]:
            bonds += contract.get_entry(addr(funder), contest_id, entrant)["bond_wei"]
    assert prizes == accounting["total_locked_prizes"], "locked prizes must match open contests"
    assert bonds == accounting["total_locked_bonds"], "locked bonds must match unreleased entries"
    assert accounting["accounted_liabilities"] == (
        accounting["total_credits"] + accounting["total_locked_prizes"]
        + accounting["total_locked_bonds"]
    )
    return accounting
