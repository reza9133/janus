"""Input validation: every malformed call must revert and leave the books untouched."""

import pytest

from tests.direct.support import (
    BASELINE, BOND, BRIEF, COMMIT_BY, CONTEST_ID, DAY, MIN_BOND, MIN_PRIZE, NOW_TS, PRIZE, REVEAL_BY,
    RUBRIC, TITLE, Player, addr, at, check_books, commit, contest_of, credit, deploy, deposit,
    open_contest, reveal,
)


def _raw_open(contract, vm, funder, **kw):
    params = dict(
        contest_id=CONTEST_ID, title=TITLE, brief=BRIEF, rubric=RUBRIC, baseline=BASELINE,
        prize=PRIZE, bond=BOND, max_entries=6, commit_by=COMMIT_BY, reveal_by=REVEAL_BY,
    )
    params.update(kw)
    vm.sender = funder
    return contract.open_contest(
        params["contest_id"], params["title"], params["brief"], params["rubric"],
        params["baseline"], params["prize"], params["bond"], params["max_entries"],
        params["commit_by"], params["reveal_by"],
    )


BAD_CASES = {
    "empty_id": dict(contest_id=""),
    "long_id": dict(contest_id="a" * 65),
    "id_with_space": dict(contest_id="bad id"),
    "id_leading_dash": dict(contest_id="-x"),
    "id_hash_char": dict(contest_id="a#b"),
    "id_colon": dict(contest_id="a:b"),
    "empty_title": dict(title="   "),
    "long_title": dict(title="t" * 121),
    "short_brief": dict(brief="too short"),
    "long_brief": dict(brief="b" * 501),
    "brief_padded": dict(brief=" " + BRIEF),
    "brief_crlf": dict(brief=BRIEF.replace(" ", "\r\n", 1)),
    "brief_control": dict(brief=BRIEF + "\x07 end"),
    "brief_hidden": dict(brief=BRIEF + "\u200b end"),
    "brief_bidi": dict(brief=BRIEF + "\u202e end"),
    "short_rubric": dict(rubric="nope"),
    "long_rubric": dict(rubric="r" * 1501),
    "rubric_hidden": dict(rubric=RUBRIC + "\u2060 x"),
    "short_baseline": dict(baseline="tiny"),
    "long_baseline": dict(baseline="x" * 1201),
    "baseline_hidden": dict(baseline=BASELINE + "\ufeff x"),
    "prize_below_min": dict(prize=MIN_PRIZE - 1),
    "bond_below_min": dict(bond=MIN_BOND - 1),
    "bond_above_prize": dict(bond=PRIZE + 1),
    "zero_capacity": dict(max_entries=0),
    "capacity_over_limit": dict(max_entries=7),
    "capacity_u16_overflow": dict(max_entries=70_000),
    "commit_too_soon": dict(commit_by=NOW_TS + 119),
    "commit_in_past": dict(commit_by=NOW_TS - 1),
    "commit_too_far": dict(commit_by=NOW_TS + 30 * DAY + 1),
    "reveal_too_soon": dict(reveal_by=COMMIT_BY + 119),
    "reveal_before_commit": dict(reveal_by=COMMIT_BY - 1),
    "reveal_too_far": dict(reveal_by=COMMIT_BY + 7 * DAY + 1),
}


@pytest.mark.parametrize("case", sorted(BAD_CASES))
def test_malformed_contest_reverts_without_touching_the_books(direct_vm, direct_deploy, actors, case):
    funder = actors[0]
    contract = deploy(direct_vm, direct_deploy)
    deposit(contract, direct_vm, funder, 10 * PRIZE)
    with direct_vm.expect_revert():
        _raw_open(contract, direct_vm, funder, **BAD_CASES[case])
    assert contract.get_contest_count() == 0
    assert credit(contract, funder) == 10 * PRIZE
    check_books(contract, [funder])


def test_open_needs_credit_and_locks_exactly_the_prize(direct_vm, direct_deploy, actors):
    funder = actors[0]
    contract = deploy(direct_vm, direct_deploy)
    with direct_vm.expect_revert("Insufficient available credit"):
        _raw_open(contract, direct_vm, funder)
    deposit(contract, direct_vm, funder, PRIZE - 1)
    with direct_vm.expect_revert("Insufficient available credit"):
        _raw_open(contract, direct_vm, funder)
    deposit(contract, direct_vm, funder, 5)
    _raw_open(contract, direct_vm, funder)
    assert credit(contract, funder) == 4
    accounting = check_books(contract, [funder], [(funder, CONTEST_ID)])
    assert accounting["total_locked_prizes"] == PRIZE


def test_duplicate_contest_id_is_rejected_but_ids_are_per_funder(direct_vm, direct_deploy, actors):
    contract = deploy(direct_vm, direct_deploy)
    open_contest(contract, direct_vm, actors[0])
    with direct_vm.expect_revert("Duplicate contest id"):
        open_contest(contract, direct_vm, actors[0])
    open_contest(contract, direct_vm, actors[1])  # same id, different funder
    assert contract.get_contest_count() == 2


def test_deposit_must_be_positive_and_withdraw_needs_credit(direct_vm, direct_deploy, actors):
    contract = deploy(direct_vm, direct_deploy)
    direct_vm.sender = actors[0]
    direct_vm.value = 0
    with direct_vm.expect_revert("Deposit must be positive"):
        contract.deposit_credit()
    with direct_vm.expect_revert("No available credit"):
        contract.withdraw_credit()


def test_contest_text_is_stored_exactly_as_given(direct_vm, direct_deploy, actors):
    contract = deploy(direct_vm, direct_deploy)
    brief = "Line one of the brief.\nLine two\twith a tab, and ünïcode ✓ text."
    open_contest(contract, direct_vm, actors[0], brief=brief)
    assert contest_of(contract, actors[0])["brief"] == brief


@pytest.mark.parametrize("bad", ["", "0x1234", "ab" * 32, "0x" + "g" * 64, "0x" + "A" * 63])
def test_commit_rejects_malformed_commitments(direct_vm, direct_deploy, actors, bad):
    funder, player = actors[0], Player("alpha", actors[1])
    contract = deploy(direct_vm, direct_deploy)
    open_contest(contract, direct_vm, funder)
    deposit(contract, direct_vm, player.who, BOND)
    direct_vm.sender = player.who
    with direct_vm.expect_revert("Invalid commitment"):
        contract.commit_entry(addr(funder), CONTEST_ID, bad)


def test_commit_uppercase_hex_is_normalized(direct_vm, direct_deploy, actors):
    funder, player = actors[0], Player("alpha", actors[1])
    contract = deploy(direct_vm, direct_deploy)
    open_contest(contract, direct_vm, funder)
    deposit(contract, direct_vm, player.who, BOND)
    direct_vm.sender = player.who
    contract.commit_entry(addr(funder), CONTEST_ID, "0x" + player.seal(funder)[2:].upper())
    direct_vm.warp(at(COMMIT_BY))
    reveal(contract, direct_vm, funder, player)


def test_commit_rules(direct_vm, direct_deploy, actors):
    funder, a, b = actors[0], Player("alpha", actors[1]), Player("bravo", actors[2])
    contract = deploy(direct_vm, direct_deploy)
    open_contest(contract, direct_vm, funder, max_entries=1)
    direct_vm.warp(at(NOW_TS + 60))
    # the funder cannot enter their own contest
    deposit(contract, direct_vm, funder, BOND)
    direct_vm.sender = funder
    with direct_vm.expect_revert("funder cannot enter"):
        contract.commit_entry(addr(funder), CONTEST_ID, a.seal(funder))
    # not enough credit for the bond
    direct_vm.sender = a.who
    with direct_vm.expect_revert("Insufficient available credit"):
        contract.commit_entry(addr(funder), CONTEST_ID, a.seal(funder))
    commit(contract, direct_vm, funder, a)
    # one entry per entrant
    deposit(contract, direct_vm, a.who, BOND)
    direct_vm.sender = a.who
    with direct_vm.expect_revert("already committed"):
        contract.commit_entry(addr(funder), CONTEST_ID, a.seal(funder))
    # capacity
    deposit(contract, direct_vm, b.who, BOND)
    direct_vm.sender = b.who
    with direct_vm.expect_revert("Contest is full"):
        contract.commit_entry(addr(funder), CONTEST_ID, b.seal(funder))
    # unknown contest
    with direct_vm.expect_revert("Contest not found"):
        contract.commit_entry(addr(funder), "nope", b.seal(funder))
    # the entry window closes exactly at commit_by
    direct_vm.warp(at(COMMIT_BY))
    with direct_vm.expect_revert("Entry window is closed"):
        contract.commit_entry(addr(funder), CONTEST_ID, b.seal(funder))


def test_commit_is_open_one_second_before_the_deadline(direct_vm, direct_deploy, actors):
    funder, a = actors[0], Player("alpha", actors[1])
    contract = deploy(direct_vm, direct_deploy)
    open_contest(contract, direct_vm, funder)
    direct_vm.warp(at(COMMIT_BY - 1))
    assert commit(contract, direct_vm, funder, a) == 1


REVEAL_BAD_TEXT = {
    "too_short": "short",
    "too_long": "x" * 1201,
    "leading_space": " " + "y" * 30,
    "trailing_newline": "y" * 30 + "\n",
    "carriage_return": "line one is here\r\nline two is here",
    "control_char": "hello there\x01 this is the text",
    "zero_width": "hello\u200b there this is the text",
    "bidi_override": "hello \u202e there this is the text",
    "word_joiner": "hello\u2060there this is the text",
    "bom": "\ufeffhello there this is the text",
}


@pytest.mark.parametrize("case", sorted(REVEAL_BAD_TEXT))
def test_reveal_rejects_unacceptable_text_even_with_a_matching_commitment(
    direct_vm, direct_deploy, actors, case
):
    funder, player = actors[0], Player("alpha", actors[1], text=REVEAL_BAD_TEXT[case])
    contract = deploy(direct_vm, direct_deploy)
    open_contest(contract, direct_vm, funder)
    direct_vm.warp(at(NOW_TS + 60))
    commit(contract, direct_vm, funder, player)
    direct_vm.warp(at(COMMIT_BY))
    with direct_vm.expect_revert():
        reveal(contract, direct_vm, funder, player)
    assert contract.get_entry(addr(funder), CONTEST_ID, addr(player.who))["status"] == "committed"


@pytest.mark.parametrize("salt", ["", "short", "x" * 65, "has space has space", "ünïcödé-salt-ünïcödé"])
def test_reveal_rejects_malformed_salts(direct_vm, direct_deploy, actors, salt):
    funder, player = actors[0], Player("alpha", actors[1])
    contract = deploy(direct_vm, direct_deploy)
    open_contest(contract, direct_vm, funder)
    direct_vm.warp(at(NOW_TS + 60))
    commit(contract, direct_vm, funder, player)
    direct_vm.warp(at(COMMIT_BY))
    with direct_vm.expect_revert("Invalid salt"):
        reveal(contract, direct_vm, funder, player, salt=salt)


def test_reveal_windows_and_state_rules(direct_vm, direct_deploy, actors):
    funder, a, stranger = actors[0], Player("alpha", actors[1]), actors[5]
    contract = deploy(direct_vm, direct_deploy)
    open_contest(contract, direct_vm, funder)
    direct_vm.warp(at(NOW_TS + 60))
    commit(contract, direct_vm, funder, a)
    with direct_vm.expect_revert("Reveal window is not open"):
        reveal(contract, direct_vm, funder, a)            # still sealing
    direct_vm.warp(at(COMMIT_BY))
    with direct_vm.expect_revert("No sealed entry"):
        direct_vm.sender = stranger
        contract.reveal_entry(addr(funder), CONTEST_ID, a.text, a.salt)
    reveal(contract, direct_vm, funder, a)
    with direct_vm.expect_revert("No sealed entry"):
        reveal(contract, direct_vm, funder, a)            # cannot reveal twice
    direct_vm.warp(at(REVEAL_BY))
    with direct_vm.expect_revert("Reveal window is not open"):
        reveal(contract, direct_vm, funder, a)


def test_withdraw_returns_the_bond_but_not_the_slot(direct_vm, direct_deploy, actors):
    funder, a, b = actors[0], Player("alpha", actors[1]), Player("bravo", actors[2])
    contract = deploy(direct_vm, direct_deploy)
    open_contest(contract, direct_vm, funder, max_entries=1)
    direct_vm.warp(at(NOW_TS + 60))
    commit(contract, direct_vm, funder, a)
    assert credit(contract, a.who) == 0
    direct_vm.sender = a.who
    contract.withdraw_entry(addr(funder), CONTEST_ID)
    assert credit(contract, a.who) == BOND
    assert contract.get_entry(addr(funder), CONTEST_ID, addr(a.who))["status"] == "withdrawn"
    with direct_vm.expect_revert("No active entry"):
        contract.withdraw_entry(addr(funder), CONTEST_ID)
    deposit(contract, direct_vm, b.who, BOND)
    direct_vm.sender = b.who
    with direct_vm.expect_revert("Contest is full"):
        contract.commit_entry(addr(funder), CONTEST_ID, b.seal(funder))
    deposit(contract, direct_vm, a.who, BOND)
    direct_vm.sender = a.who
    with direct_vm.expect_revert("already committed"):
        contract.commit_entry(addr(funder), CONTEST_ID, a.seal(funder))
    direct_vm.warp(at(COMMIT_BY))
    with direct_vm.expect_revert("Entry window is closed"):
        direct_vm.sender = a.who
        contract.withdraw_entry(addr(funder), CONTEST_ID)
    check_books(contract, [funder, a.who, b.who], [(funder, CONTEST_ID)])


def test_cancel_only_before_any_entry_and_only_by_the_funder(direct_vm, direct_deploy, actors):
    funder, a = actors[0], Player("alpha", actors[1])
    contract = deploy(direct_vm, direct_deploy)
    open_contest(contract, direct_vm, funder)
    direct_vm.sender = actors[3]
    with direct_vm.expect_revert("Contest not found"):
        contract.cancel_contest(CONTEST_ID)
    direct_vm.warp(at(NOW_TS + 60))
    commit(contract, direct_vm, funder, a)
    direct_vm.sender = funder
    with direct_vm.expect_revert("cannot be cancelled"):
        contract.cancel_contest(CONTEST_ID)
    open_contest(contract, direct_vm, funder, "C-002")
    contract.cancel_contest("C-002")
    assert credit(contract, funder) == PRIZE
    with direct_vm.expect_revert("cannot be cancelled"):
        contract.cancel_contest("C-002")
    check_books(contract, [funder, a.who], [(funder, CONTEST_ID), (funder, "C-002")])
    assert contract.get_standing(addr(funder))["contests_cancelled"] == 1


def test_views_reject_bad_addresses_and_unknown_records(direct_vm, direct_deploy, actors):
    contract = deploy(direct_vm, direct_deploy)
    open_contest(contract, direct_vm, actors[0])
    for call in (
        lambda: contract.get_contest("not-an-address", CONTEST_ID),
        lambda: contract.get_contest("0x" + "0" * 40, CONTEST_ID),
        lambda: contract.get_contest(addr(actors[0]), "missing"),
        lambda: contract.get_entry(addr(actors[0]), CONTEST_ID, addr(actors[1])),
        lambda: contract.get_match(addr(actors[0]), CONTEST_ID, 0, 1),
        lambda: contract.get_available_credit("zzz"),
        lambda: contract.get_standing("zzz"),
    ):
        with direct_vm.expect_revert():
            call()
