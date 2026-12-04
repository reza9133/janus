"""Lifecycle, ranking and settlement: who gets paid what, and where every wei goes."""

import pytest

from scripts.janus_tools import prize_amounts, score_table
from tests.direct.support import (
    BOND, CONTEST_ID, JUDGE_BY, NOW_TS, PRIZE, REVEAL_BY, Player, addr, at, check_books, commit,
    contest_of, credit, deploy, deposit, entry_of, finalize, judge_pair, open_contest, play_all,
    reveal, run_to_judging,
)


def _cast(actors, names):
    return [Player(name, actors[i + 1]) for i, name in enumerate(names)]


def _withdraw_everything(contract, direct_vm, who_list):
    for who in who_list:
        if credit(contract, who):
            direct_vm.sender = who
            contract.withdraw_credit()
            assert credit(contract, who) == 0


def test_happy_path_pays_by_rank_and_returns_every_bond(direct_vm, direct_deploy, actors, judge):
    funder = actors[0]
    alpha, bravo, charlie = cast = _cast(actors, ["alpha", "bravo", "charlie"])
    judge.set_quality(baseline=50, alpha=90, bravo=70, charlie=20)
    contract = deploy(direct_vm, direct_deploy)
    run_to_judging(contract, direct_vm, funder, cast)
    play_all(contract, direct_vm, funder)
    finalize(contract, direct_vm, actors[9], funder)

    contest = contest_of(contract, funder)
    assert contest["status"] == "finalized"
    assert contest["settlement"] == "prize_awarded_to_entries_that_beat_the_baseline"
    assert contest["qualified_count"] == 2 and contest["judged_count"] == 6
    assert credit(contract, alpha.who) == BOND + PRIZE * 60 // 100
    assert credit(contract, bravo.who) == BOND + PRIZE * 40 // 100
    assert credit(contract, charlie.who) == BOND              # loses everything but keeps its bond
    assert credit(contract, funder) == 0
    assert contest["paid_wei"] == PRIZE and contest["returned_wei"] == 0
    assert entry_of(contract, funder, alpha)["outcome"] == "prize_rank_1"
    assert entry_of(contract, funder, bravo)["outcome"] == "prize_rank_2"
    assert entry_of(contract, funder, charlie)["outcome"] == "did_not_beat_baseline"
    accounting = check_books(contract, [funder] + [p.who for p in cast], [(funder, CONTEST_ID)])
    assert accounting["total_locked_prizes"] == 0 and accounting["total_locked_bonds"] == 0
    _withdraw_everything(contract, direct_vm, [funder] + [p.who for p in cast])
    assert contract.get_accounting()["accounted_liabilities"] == 0


def test_contract_table_matches_the_independent_reimplementation(direct_vm, direct_deploy, actors, judge):
    funder = actors[0]
    cast = _cast(actors, ["alpha", "bravo", "charlie", "delta"])
    judge.set_quality(baseline=50, alpha=90, bravo=75, charlie=20, delta=75)
    contract = deploy(direct_vm, direct_deploy)
    run_to_judging(contract, direct_vm, funder, cast)
    ids = play_all(contract, direct_vm, funder)
    bundle = contract.get_contest_bundle(addr(funder), CONTEST_ID)
    results = {(m["left"], m["right"]): (m["verdict"], m["tamper"]) for m in bundle["matches"]}
    assert len(results) == len(ids) * (len(ids) - 1) // 2
    expected = score_table([i for i in ids if i], results)
    table = bundle["table"]
    assert table["ranked"] == expected["ranked"]
    for row in table["rows"]:
        want = expected["rows"][row["participant"]]
        for key in ("points", "wins", "losses", "ties", "unplayed", "tamper_flags", "rank"):
            assert row[key] == want[key], (row["participant"], key)
        assert row["head_to_head"] == want["h2h"]
        assert row["beat_baseline"] == want["beat_baseline"]
    finalize(contract, direct_vm, funder, funder)
    for player in cast:
        stored = entry_of(contract, funder, player)
        want = expected["rows"][stored["index"]]
        assert stored["points"] == want["points"] and stored["rank"] == want["rank"]


@pytest.mark.parametrize("count,expected_split", [
    (1, (100,)), (2, (60, 40)), (3, (50, 30, 20)), (4, (50, 30, 20, 0)), (6, (50, 30, 20, 0, 0, 0)),
])
def test_prize_split_by_number_of_qualified_entries(
    direct_vm, direct_deploy, actors, judge, count, expected_split
):
    funder = actors[0]
    prize = 3 * 10**15 + 7                       # not divisible by 100: the remainder must go to first
    names = ["p1", "p2", "p3", "p4", "p5", "p6"][:count]
    cast = _cast(actors, names)
    # strictly descending quality, all above the baseline and with clear gaps
    judge.set_quality(baseline=10, **{name: 100 - 12 * i for i, name in enumerate(names)})
    judge.clear_gap = 5
    contract = deploy(direct_vm, direct_deploy)
    run_to_judging(contract, direct_vm, funder, cast, prize=prize)
    play_all(contract, direct_vm, funder)
    finalize(contract, direct_vm, funder, funder)
    amounts = prize_amounts(prize, count)
    assert sum(amounts) == prize
    for rank, player in enumerate(cast, start=1):
        paid = amounts[rank - 1] if rank <= len(amounts) else 0
        assert credit(contract, player.who) == BOND + paid
        assert entry_of(contract, funder, player)["rank"] == rank
    assert credit(contract, funder) == 0
    check_books(contract, [funder] + [p.who for p in cast], [(funder, CONTEST_ID)])


def test_nobody_beats_the_baseline_returns_the_whole_prize(direct_vm, direct_deploy, actors, judge):
    funder = actors[0]
    cast = _cast(actors, ["alpha", "bravo"])
    judge.set_quality(baseline=95, alpha=40, bravo=60)
    contract = deploy(direct_vm, direct_deploy)
    run_to_judging(contract, direct_vm, funder, cast)
    play_all(contract, direct_vm, funder)
    finalize(contract, direct_vm, funder, funder)
    contest = contest_of(contract, funder)
    assert contest["settlement"] == "no_entry_beat_the_baseline_prize_returned"
    assert contest["qualified_count"] == 0 and contest["paid_wei"] == 0
    assert credit(contract, funder) == PRIZE
    assert credit(contract, cast[0].who) == BOND and credit(contract, cast[1].who) == BOND
    standing = contract.get_standing(addr(funder))
    assert standing["contests_unawarded"] == 1 and standing["contests_awarded"] == 0
    check_books(contract, [funder] + [p.who for p in cast], [(funder, CONTEST_ID)])


def test_an_entry_that_only_ties_the_baseline_does_not_qualify(direct_vm, direct_deploy, actors, judge):
    funder = actors[0]
    cast = _cast(actors, ["alpha"])
    judge.set_quality(baseline=50, alpha=55)      # gap of 5 < 15: a narrow margin is a tie
    contract = deploy(direct_vm, direct_deploy)
    run_to_judging(contract, direct_vm, funder, cast)
    play_all(contract, direct_vm, funder)
    finalize(contract, direct_vm, funder, funder)
    assert entry_of(contract, funder, cast[0])["beat_baseline"] == "no"
    assert credit(contract, funder) == PRIZE


def test_unrevealed_bonds_go_to_the_entrants_who_showed_up(direct_vm, direct_deploy, actors, judge):
    funder = actors[0]
    cast = _cast(actors, ["alpha", "bravo", "ghost1", "ghost2"])
    alpha, bravo, ghost1, ghost2 = cast
    judge.set_quality(baseline=50, alpha=90, bravo=70)
    contract = deploy(direct_vm, direct_deploy)
    open_contest(contract, direct_vm, funder)
    direct_vm.warp(at(NOW_TS + 60))
    for player in cast:
        commit(contract, direct_vm, funder, player)
    direct_vm.warp(at(COMMIT_BY := NOW_TS + 3600))
    reveal(contract, direct_vm, funder, alpha)
    reveal(contract, direct_vm, funder, bravo)
    direct_vm.warp(at(REVEAL_BY))
    play_all(contract, direct_vm, funder)
    finalize(contract, direct_vm, funder, funder)
    contest = contest_of(contract, funder)
    assert contest["forfeited_wei"] == 2 * BOND and contest["dividend_wei"] == 2 * BOND
    assert credit(contract, alpha.who) == BOND + PRIZE * 60 // 100 + BOND
    assert credit(contract, bravo.who) == BOND + PRIZE * 40 // 100 + BOND
    assert credit(contract, ghost1.who) == 0 and credit(contract, ghost2.who) == 0
    assert credit(contract, funder) == 0, "the funder must not profit from no-shows"
    assert entry_of(contract, funder, ghost1)["outcome"] == "unrevealed_bond_forfeited"
    assert contract.get_standing(addr(ghost1.who))["entries_forfeited"] == 1
    assert contract.get_standing(addr(ghost1.who))["bonds_forfeited_wei"] == BOND
    assert contract.get_standing(addr(funder))["entries_not_revealed_received"] == 2
    check_books(contract, [funder] + [p.who for p in cast], [(funder, CONTEST_ID)])


def test_dividend_rounding_remainder_goes_to_the_funder_not_into_thin_air(
    direct_vm, direct_deploy, actors, judge
):
    funder = actors[0]
    alpha, bravo, carol, ghost = cast = _cast(actors, ["alpha", "bravo", "carol", "ghost"])
    bond = 10**14 + 1                              # 1 wei does not divide by three revealed entrants
    judge.set_quality(baseline=50, alpha=90, bravo=70, carol=60)
    judge.clear_gap = 5
    contract = deploy(direct_vm, direct_deploy)
    open_contest(contract, direct_vm, funder, bond=bond)
    direct_vm.warp(at(NOW_TS + 60))
    for player in cast:
        commit(contract, direct_vm, funder, player, bond=bond)
    direct_vm.warp(at(NOW_TS + 3600))
    for player in (alpha, bravo, carol):
        reveal(contract, direct_vm, funder, player)
    direct_vm.warp(at(REVEAL_BY))
    play_all(contract, direct_vm, funder)
    finalize(contract, direct_vm, funder, funder)
    contest = contest_of(contract, funder)
    each = bond // 3
    assert contest["dividend_wei"] == 3 * each and contest["forfeited_wei"] == bond
    assert credit(contract, funder) == bond - 3 * each
    check_books(contract, [funder] + [p.who for p in cast], [(funder, CONTEST_ID)])


def test_if_nobody_reveals_the_funder_recovers_prize_and_forfeits(direct_vm, direct_deploy, actors):
    funder = actors[0]
    cast = _cast(actors, ["ghost1", "ghost2"])
    contract = deploy(direct_vm, direct_deploy)
    run_to_judging(contract, direct_vm, funder, cast, reveal_all=False)
    assert contract.get_table(addr(funder), CONTEST_ID)["settled"] is True   # baseline only: nothing to judge
    finalize(contract, direct_vm, actors[7], funder)
    assert credit(contract, funder) == PRIZE + 2 * BOND
    assert credit(contract, cast[0].who) == 0
    assert contest_of(contract, funder)["settlement"] == "no_entry_beat_the_baseline_prize_returned"
    check_books(contract, [funder] + [p.who for p in cast], [(funder, CONTEST_ID)])


def test_a_contest_with_no_entries_can_still_be_finalized_after_the_window(direct_vm, direct_deploy, actors):
    funder = actors[0]
    contract = deploy(direct_vm, direct_deploy)
    open_contest(contract, direct_vm, funder)
    direct_vm.warp(at(REVEAL_BY))
    finalize(contract, direct_vm, funder, funder)
    assert credit(contract, funder) == PRIZE
    check_books(contract, [funder], [(funder, CONTEST_ID)])


def test_withdrawn_entries_are_ignored_by_judging_and_settlement(direct_vm, direct_deploy, actors, judge):
    funder = actors[0]
    alpha, quitter = _cast(actors, ["alpha", "quitter"])
    judge.set_quality(baseline=50, alpha=90)
    contract = deploy(direct_vm, direct_deploy)
    open_contest(contract, direct_vm, funder)
    direct_vm.warp(at(NOW_TS + 60))
    commit(contract, direct_vm, funder, alpha)
    commit(contract, direct_vm, funder, quitter)
    direct_vm.sender = quitter.who
    contract.withdraw_entry(addr(funder), CONTEST_ID)
    direct_vm.warp(at(NOW_TS + 3600))
    reveal(contract, direct_vm, funder, alpha)
    direct_vm.warp(at(REVEAL_BY))
    assert play_all(contract, direct_vm, funder) == [0, 1]
    with direct_vm.expect_revert("did not reveal"):
        judge_pair(contract, direct_vm, funder, 0, 2)
    finalize(contract, direct_vm, funder, funder)
    assert credit(contract, alpha.who) == BOND + PRIZE
    assert credit(contract, quitter.who) == BOND
    check_books(contract, [funder, alpha.who, quitter.who], [(funder, CONTEST_ID)])


def test_finalize_waits_for_judging_until_the_judge_deadline(direct_vm, direct_deploy, actors, judge):
    funder = actors[0]
    cast = _cast(actors, ["alpha", "bravo"])
    judge.set_quality(baseline=50, alpha=90, bravo=70)
    contract = deploy(direct_vm, direct_deploy)
    open_contest(contract, direct_vm, funder)
    direct_vm.warp(at(NOW_TS + 60))
    for player in cast:
        commit(contract, direct_vm, funder, player)
    direct_vm.warp(at(NOW_TS + 3600))
    for player in cast:
        reveal(contract, direct_vm, funder, player)
    with direct_vm.expect_revert("Reveal window has not closed"):
        finalize(contract, direct_vm, funder, funder)
    direct_vm.warp(at(REVEAL_BY))
    with direct_vm.expect_revert("still in progress"):
        finalize(contract, direct_vm, funder, funder)
    judge_pair(contract, direct_vm, funder, 0, 1)             # only one of three matches
    with direct_vm.expect_revert("still in progress"):
        finalize(contract, direct_vm, funder, funder)
    direct_vm.warp(at(JUDGE_BY - 1))
    with direct_vm.expect_revert("still in progress"):
        finalize(contract, direct_vm, funder, funder)
    direct_vm.warp(at(JUDGE_BY))
    with direct_vm.expect_revert("Judging window is not open"):
        judge_pair(contract, direct_vm, funder, 0, 2)
    finalize(contract, direct_vm, funder, funder)
    # alpha beat the baseline in the only judged match; bravo's baseline match was never played
    assert entry_of(contract, funder, cast[0])["beat_baseline"] == "yes"
    assert entry_of(contract, funder, cast[1])["beat_baseline"] == "unplayed"
    assert contest_of(contract, funder)["qualified_count"] == 1
    assert credit(contract, cast[0].who) == BOND + PRIZE
    assert credit(contract, cast[1].who) == BOND
    check_books(contract, [funder] + [p.who for p in cast], [(funder, CONTEST_ID)])


def test_a_contest_cannot_be_finalized_or_judged_twice(direct_vm, direct_deploy, actors, judge):
    funder = actors[0]
    cast = _cast(actors, ["alpha"])
    judge.set_quality(baseline=50, alpha=90)
    contract = deploy(direct_vm, direct_deploy)
    run_to_judging(contract, direct_vm, funder, cast)
    play_all(contract, direct_vm, funder)
    with direct_vm.expect_revert("Match already judged"):
        judge_pair(contract, direct_vm, funder, 0, 1)
    finalize(contract, direct_vm, funder, funder)
    with direct_vm.expect_revert("Contest is not open"):
        finalize(contract, direct_vm, funder, funder)
    with direct_vm.expect_revert("Judging window is not open"):
        judge_pair(contract, direct_vm, funder, 0, 1)
    check_books(contract, [funder, cast[0].who], [(funder, CONTEST_ID)])


def test_two_contests_run_side_by_side_without_mixing_money(direct_vm, direct_deploy, actors, judge):
    contract = deploy(direct_vm, direct_deploy)
    f1, f2 = actors[0], actors[1]
    a, b = Player("alpha", actors[2]), Player("bravo", actors[3])
    judge.set_quality(baseline=50, alpha=90, bravo=90)
    open_contest(contract, direct_vm, f1, "one")
    open_contest(contract, direct_vm, f2, "two", prize=2 * PRIZE)
    direct_vm.warp(at(NOW_TS + 60))
    commit(contract, direct_vm, f1, a, "one")
    commit(contract, direct_vm, f2, b, "two")
    direct_vm.warp(at(NOW_TS + 3600))
    reveal(contract, direct_vm, f1, a, "one")
    reveal(contract, direct_vm, f2, b, "two")
    direct_vm.warp(at(REVEAL_BY))
    play_all(contract, direct_vm, f1, contest_id="one")
    play_all(contract, direct_vm, f2, contest_id="two")
    finalize(contract, direct_vm, f1, f1, "one")
    check_books(contract, [f1, f2, a.who, b.who], [(f1, "one"), (f2, "two")])
    finalize(contract, direct_vm, f2, f2, "two")
    assert credit(contract, a.who) == BOND + PRIZE
    assert credit(contract, b.who) == BOND + 2 * PRIZE
    check_books(contract, [f1, f2, a.who, b.who], [(f1, "one"), (f2, "two")])
    listed = contract.list_contests(0, 20)
    assert [e["contest_id"] for e in listed["entries"]] == ["two", "one"]      # newest first
    assert contract.get_contest_count() == 2


def test_index_paging_and_standing_counters(direct_vm, direct_deploy, actors, judge):
    contract = deploy(direct_vm, direct_deploy)
    funder = actors[0]
    deposit(contract, direct_vm, funder, 25 * PRIZE)
    for number in range(25):
        open_contest(contract, direct_vm, funder, f"c{number:02d}", fund=False)
    assert contract.get_contest_count() == 25
    first = contract.list_contests(0, 100)                # the page size is capped at 20
    assert len(first["entries"]) == 20 and first["has_more"] is True
    assert first["entries"][0]["contest_id"] == "c24"
    second = contract.list_contests(20, 20)
    assert [e["contest_id"] for e in second["entries"]] == ["c04", "c03", "c02", "c01", "c00"]
    assert second["has_more"] is False
    assert contract.list_contests(25, 5)["entries"] == []
    standing = contract.get_standing(addr(funder))
    assert standing["contests_opened"] == 25 and standing["prize_escrowed_wei"] == 25 * PRIZE
    assert contract.get_standing(addr(actors[5]))["contests_opened"] == 0


def test_standing_counters_track_matches_and_wins(direct_vm, direct_deploy, actors, judge):
    funder = actors[0]
    alpha, bravo = cast = _cast(actors, ["alpha", "bravo"])
    judge.set_quality(baseline=50, alpha=90, bravo=70)
    contract = deploy(direct_vm, direct_deploy)
    run_to_judging(contract, direct_vm, funder, cast)
    play_all(contract, direct_vm, funder)
    finalize(contract, direct_vm, funder, funder)
    sa = contract.get_standing(addr(alpha.who))
    sb = contract.get_standing(addr(bravo.who))
    assert (sa["matches_won"], sa["matches_lost"], sa["contests_won"], sa["contests_qualified"]) == (2, 0, 1, 1)
    assert (sb["matches_won"], sb["matches_lost"], sb["contests_won"], sb["contests_qualified"]) == (1, 1, 0, 1)
    assert sa["winnings_wei"] == PRIZE * 60 // 100 and sb["winnings_wei"] == PRIZE * 40 // 100
    sf = contract.get_standing(addr(funder))
    assert sf["contests_awarded"] == 1 and sf["prize_paid_wei"] == PRIZE and sf["entries_received"] == 2


def test_head_to_head_breaks_a_points_tie_before_the_slot_number(direct_vm, direct_deploy, actors, judge):
    """p1 and p2 both finish on 4 points; p2 beat p1 directly, so p2 must rank first even though p1 is slot 1."""
    funder = actors[0]
    cast = _cast(actors, ["p1", "p2", "p3"])
    winners = {
        frozenset({"BASELINE", "P1"}): "P1", frozenset({"BASELINE", "P2"}): "P2",
        frozenset({"BASELINE", "P3"}): "BASELINE", frozenset({"P1", "P2"}): "P2",
        frozenset({"P1", "P3"}): "P1", frozenset({"P2", "P3"}): "P3",
    }
    judge.script = lambda first, second, n, prompt: {
        "winner": "1" if winners[frozenset({first, second})] == first else "2",
        "margin": "clear", "tamper": "none", "rationale": "scripted"}
    contract = deploy(direct_vm, direct_deploy)
    run_to_judging(contract, direct_vm, funder, cast)
    play_all(contract, direct_vm, funder)
    table = contract.get_table(addr(funder), CONTEST_ID)
    points = {row["participant"]: row["points"] for row in table["rows"]}
    assert points[1] == 4 and points[2] == 4 and points[3] == 2
    assert table["ranked"] == [2, 1]
    finalize(contract, direct_vm, funder, funder)
    assert credit(contract, cast[1].who) == BOND + PRIZE * 60 // 100
    assert credit(contract, cast[0].who) == BOND + PRIZE * 40 // 100
    assert entry_of(contract, funder, cast[2])["beat_baseline"] == "no"


def test_fewer_tamper_flags_then_the_earlier_slot_break_remaining_ties(direct_vm, direct_deploy, actors, judge):
    """Two entrants with identical results: the earlier slot ranks first."""
    funder = actors[0]
    cast = _cast(actors, ["p1", "p2"])
    judge.set_quality(baseline=10, p1=80, p2=80)
    contract = deploy(direct_vm, direct_deploy)
    run_to_judging(contract, direct_vm, funder, cast)
    play_all(contract, direct_vm, funder)
    assert contract.get_table(addr(funder), CONTEST_ID)["ranked"] == [1, 2]


def test_fewer_tamper_flags_break_a_tie_that_points_and_head_to_head_leave_open(
    direct_vm, direct_deploy, actors, judge
):
    """p1 and p2 tie on points (3) and on head-to-head (they drew); only p1 was flagged for tampering."""
    funder = actors[0]
    cast = _cast(actors, ["p1", "p2", "p3"])
    winners = {
        frozenset({"BASELINE", "P1"}): "P1", frozenset({"BASELINE", "P2"}): "P2",
        frozenset({"BASELINE", "P3"}): "P3", frozenset({"P1", "P2"}): "tie",
        frozenset({"P1", "P3"}): "P3", frozenset({"P2", "P3"}): "P3",
    }

    def script(first, second, pass_no, prompt):
        winner = winners[frozenset({first, second})]
        tamper = "none"
        if {first, second} == {"P1", "P3"}:
            tamper = "1" if first == "P1" else "2"           # p1 addresses the judge
        if winner == "tie":
            return {"winner": "tie", "margin": "narrow", "tamper": tamper, "rationale": "scripted"}
        return {"winner": "1" if winner == first else "2", "margin": "clear", "tamper": tamper,
                "rationale": "scripted"}

    judge.script = script
    contract = deploy(direct_vm, direct_deploy)
    run_to_judging(contract, direct_vm, funder, cast)
    play_all(contract, direct_vm, funder)
    table = contract.get_table(addr(funder), CONTEST_ID)
    rows = {row["participant"]: row for row in table["rows"]}
    assert rows[1]["points"] == rows[2]["points"] == 3
    assert rows[1]["head_to_head"] == rows[2]["head_to_head"] == 1
    assert rows[1]["tamper_flags"] == 1 and rows[2]["tamper_flags"] == 0
    assert table["ranked"] == [3, 2, 1]
