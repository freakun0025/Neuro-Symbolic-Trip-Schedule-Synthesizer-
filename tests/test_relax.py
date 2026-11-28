import pytest
import z3
from test_checker import edit

from nstrip.bench.generate import load_instances
from nstrip.encode.compiler import compile_problem, day_end_phi, day_start_phi, horizon_phi
from nstrip.explain.templates import render_diagnosis
from nstrip.ground import ground
from nstrip.kb.loader import load_kb
from nstrip.models.plan import Status
from nstrip.models.problem import Activity, ProblemInstance
from nstrip.solve import solve

KB = load_kb()
ALL = load_instances()
TWO = [i for i in ALL if i.conflict_type == "two_conflicts"]


def fixes(p):
    status, _, diag = solve(p)
    assert status == Status.UNSAT
    return diag, {r.cid: r for r in diag.relaxations}


def test_horizon_extended_by_exactly_the_missing_time(proposal_problem):
    p = edit(proposal_problem, budget=100, horizon_end=720)  # 3 h, but the three visits need 4 h
    diag, r = fixes(p)
    assert set(diag.core) == {"horizon", "must_visit:museum", "must_visit:park", "must_visit:cafe"}
    assert (r["horizon"].old_value, r["horizon"].new_value) == (720, 780)
    assert r["horizon"].restores_feasibility


def test_window_widened_to_the_smallest_fit(proposal_problem):
    p = edit(edit(proposal_problem, budget=100), "park", user_latest=560)  # park must end by 09:20
    diag, r = fixes(p)
    assert "window:park" in diag.core
    assert (r["window:park"].old_value, r["window:park"].new_value) == (560, 600)  # 09:00 + 60 min


def test_precedence_cycle(proposal_problem):
    p = edit(proposal_problem, budget=100, precedences=[("museum", "cafe"), ("cafe", "museum")])
    diag, r = fixes(p)
    assert {"precedence:museum:cafe", "precedence:cafe:museum"} <= set(diag.core)
    assert r["precedence:cafe:museum"].action == "drop_precedence"
    assert r["precedence:cafe:museum"].restores_feasibility


def test_two_independent_conflicts_no_single_fix_restores(proposal_problem):
    # conflict 1: budget (35 > 30). conflict 2: the Park only opens after the trip ends.
    p = edit(proposal_problem, "park", open=800, close=900)
    diag, r = fixes(p)
    assert diag.relaxations and not any(x.restores_feasibility for x in diag.relaxations)
    if "opening:park" in diag.core:
        assert diag.world_facts == ["opening:park"] and "opening:park" not in r  # world facts never relaxed
    for x in diag.relaxations:  # each failing fix says which other conflict blocks it
        assert x.blocked_by and x.cid not in x.blocked_by and set(x.blocked_by) != set(diag.core)


def test_restoring_fixes_name_no_blocker(proposal_problem):
    diag, _ = fixes(proposal_problem)
    assert all(x.restores_feasibility and x.blocked_by == [] for x in diag.relaxations)


@pytest.mark.parametrize("inst", TWO, ids=lambda i: i.id)
def test_blocker_is_the_other_seeded_conflict(inst):
    """Each two-conflict instance has exactly two minimal conflicts (checked when it was generated), so a fix
    that breaks only the reported one must be blocked by exactly the other one."""
    diag, _ = fixes(ground(inst.gold_ir, KB, "gold"))
    seeded = [set(c) for c in inst.seeded_conflicts]
    failing = [x for x in diag.relaxations if not x.restores_feasibility]
    assert failing  # every two-conflict instance offers at least one fix that is not enough alone
    for x in failing:
        assert set(x.blocked_by) in seeded and set(x.blocked_by) != set(diag.core)


def test_later_end_blocked_by_the_start_time_names_the_start():
    """Day 14:00-16:00, a 90-min visit to a museum that closes at 15:00. Ending later cannot help: the reason
    must include the 14:00 start, or "open 09:00-15:00, 90 min" alone reads as no conflict at all."""
    p = ProblemInstance(horizon_start=840, horizon_end=960, source="gold", transit={"museum": {}},
                        activities=[Activity(id="museum", name="Museum", must_visit=True, duration=90, cost=10,
                                             open=540, close=900)])
    diag, r = fixes(p)
    assert r["horizon"].action == "extend_horizon_end" and r["horizon"].restores_feasibility is False
    assert r["horizon"].blocked_by == ["day_start", "opening:museum", "must_visit:museum"]
    assert "your day starts at 14:00" in render_diagnosis(p, diag, KB.currency)


@pytest.mark.parametrize("inst", ALL, ids=lambda i: i.id)
def test_day_halves_equal_the_day(inst):
    """day_start_phi and day_end_phi, which relax.py uses, are together exactly horizon_phi, which the solver
    uses (start locations and return trips included)."""
    p = ground(inst.gold_ir, KB, "gold")
    enc = compile_problem(p)
    s = z3.Solver()
    s.add(z3.Not(horizon_phi(enc, p.horizon_end)
                 == z3.And(day_start_phi(enc, p.horizon_start), day_end_phi(enc, p.horizon_end))))
    assert s.check() == z3.unsat


def test_blocker_is_shown_once_then_referred_to():
    inst = next(i for i in TWO if i.id == "inst_053")  # three fixes, all blocked by the same budget conflict
    p = ground(inst.gold_ir, KB, "gold")
    text = render_diagnosis(p, fixes(p)[0], KB.currency)
    assert text.count("because this other conflict would still remain:") == 1
    assert text.count("because of the same other conflict as above") == 2
    assert "your budget is" in text
