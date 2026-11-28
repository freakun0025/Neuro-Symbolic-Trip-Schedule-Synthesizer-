"""Combined (Pareto-optimal) repairs. Checked from their definition with plain solve() calls, not through Z3's
Pareto machinery: a repair must make the request feasible, and making it cheaper on any one axis (undo a drop,
or one S$/minute/day less) must not."""

import random

import pytest
from conftest import random_problem

from nstrip.bench.generate import load_instances
from nstrip.checker.checker import check_plan
from nstrip.encode.compiler import compile_problem
from nstrip.explain.templates import render_diagnosis
from nstrip.extract.extractor import ir_model
from nstrip.ground import ground
from nstrip.kb.loader import load_kb
from nstrip.models.plan import Change, Repair, Status
from nstrip.models.problem import ProblemInstance
from nstrip.pipeline import run_pipeline
from nstrip.solve import solve
from nstrip.solve.repair import pareto_repairs

KB = load_kb()
UNSAT = [i for i in load_instances() if i.expected_status == "UNSAT"]
TWO = [i for i in UNSAT if i.conflict_type == "two_conflicts"]
AXES = ("added_money", "added_minutes", "added_days", "places_dropped", "rules_dropped")


def apply(p: ProblemInstance, changes: list[Change]) -> ProblemInstance:
    """A repair applied to the grounded problem, written independently of solve/repair.py."""
    d = p.model_dump()
    acts = {a["id"]: a for a in d["activities"]}
    for c in changes:
        ids = c.cid.split(":")[1:]
        if c.action == "raise_budget":
            d["budget"] = c.new_value
        elif c.action == "extend_horizon_end":
            d["horizon_end"] = c.new_value
        elif c.action == "add_days":
            d["days"] = c.new_value
        elif c.action == "widen_window":
            a = acts[ids[0]]
            a["user_latest" if a["user_latest"] == c.old_value else "user_earliest"] = c.new_value
        elif c.action == "drop_must_visit":
            acts[ids[0]]["must_visit"] = False
        elif c.action == "drop_day":
            acts[ids[0]]["day"] = None
        else:
            d["precedences"] = [x for x in d["precedences"] if list(x) != ids]
    return ProblemInstance.model_validate(d)


def cheaper_by_one_step(r: Repair) -> list[list[Change]]:
    """Every repair that differs from r by one unit on one axis: a drop undone, or 1 less S$/minute/day."""
    out = []
    for n, c in enumerate(r.changes):
        rest = r.changes[:n] + r.changes[n + 1:]
        if c.new_value is None:
            out.append(rest)
        else:
            step = 1 if c.new_value > c.old_value else -1
            smaller = c.new_value - step
            out.append(rest + ([c.model_copy(update={"new_value": smaller})] if smaller != c.old_value else []))
    return out


def vector(r: Repair) -> tuple[int, ...]:
    return tuple(getattr(r, ax) for ax in AXES)


def diagnosis(p: ProblemInstance):
    status, _, d = solve(p)
    assert status == Status.UNSAT
    return d


@pytest.mark.parametrize("inst", TWO, ids=lambda i: i.id)
def test_two_conflicts_get_a_repair_that_keeps_every_place(inst):
    p = ground(inst.gold_ir, KB, "gold")
    d = diagnosis(p)
    assert d.repairs and d.repairs_complete
    assert any(r.places_dropped == 0 for r in d.repairs)
    assert "Combined changes that fix every conflict at once" in render_diagnosis(p, d, KB.currency)


@pytest.mark.parametrize("inst", TWO, ids=lambda i: i.id)
def test_every_repair_works_and_is_pareto_optimal(inst):
    p = ground(inst.gold_ir, KB, "gold")
    d = diagnosis(p)
    for r in d.repairs:
        fixed = apply(p, r.changes)
        status, plan, _ = solve(fixed)
        assert status == Status.SAT and check_plan(fixed, plan).ok, describe(r)
        for cheaper in cheaper_by_one_step(r):
            assert solve(apply(p, cheaper))[0] == Status.UNSAT, describe(r)
    vs = [vector(r) for r in d.repairs]
    assert not any(a != b and all(x <= y for x, y in zip(a, b, strict=True)) for a in vs for b in vs)


def random_unsat(seed: int) -> ProblemInstance | None:
    rng = random.Random(9000 + seed)
    p = random_problem(rng, rng.randint(2, 6))
    if rng.random() < 0.5:
        days = rng.choice([2, 3])
        pins = {a.id: rng.randint(1, days) for a in p.activities if rng.random() < 0.3}
        p = ProblemInstance.model_validate(p.model_dump() | {
            "days": days, "activities": [a.model_dump() | {"day": pins.get(a.id)} for a in p.activities]})
    return p if solve(p)[0] == Status.UNSAT else None


@pytest.mark.parametrize("seed", range(30))
def test_pareto_front_properties_on_random_problems(seed):
    """The whole front, not only what solve() shows: each repair works, cannot be made cheaper on any axis,
    and none dominates another (single- and multi-day, with pinned days)."""
    p = random_unsat(seed)
    if p is None:
        pytest.skip("feasible")
    repairs, _ = pareto_repairs(compile_problem(p))
    assert repairs
    for r in repairs:
        assert solve(apply(p, r.changes))[0] == Status.SAT, describe(r)
        for cheaper in cheaper_by_one_step(r):
            assert solve(apply(p, cheaper))[0] == Status.UNSAT, describe(r)
    vs = [vector(r) for r in repairs]
    assert not any(a != b and all(x <= y for x, y in zip(a, b, strict=True)) for a in vs for b in vs)


def describe(r: Repair) -> str:
    return "; ".join(f"{c.action} {c.cid} {c.old_value}->{c.new_value}" for c in r.changes)


@pytest.mark.parametrize("inst", [i for i in UNSAT if i not in TWO], ids=lambda i: i.id)
def test_no_combined_repairs_when_a_single_change_keeps_every_place(inst):
    d = diagnosis(ground(inst.gold_ir, KB, "gold"))
    assert any(r.restores_feasibility and r.action != "drop_must_visit" for r in d.relaxations)
    assert d.repairs == []


def multiday() -> ProblemInstance:
    """2 days of 10:00-18:00 and S$220 for Universal Studios, the Zoo, Bird Paradise and the Domes: S$7 short,
    and too long for two such days."""
    ir = ir_model(tuple(KB.ids)).model_validate({
        "days": 2, "day_start": "10:00", "day_end": "18:00", "budget": 220,
        "activities": [{"location_id": x, "must_visit": True}
                       for x in ("universal_studios", "singapore_zoo", "bird_paradise", "gardens_domes")]})
    return ground(ir, KB, "gold")


def test_multiday_trade_off_between_a_day_and_longer_days():
    p = multiday()
    d = diagnosis(p)
    assert {vector(r) for r in d.repairs} == {(7, 0, 1, 0, 0), (7, 120, 0, 0, 0)}
    text = render_diagnosis(p, d, KB.currency)
    assert "raise the budget from S$220 to S$227, and make it a 3-day trip instead of 2 days" in text
    assert "raise the budget from S$220 to S$227, and end each day at 20:00 instead of 18:00" in text


def test_repairs_are_deterministic():
    p = ground(next(i for i in TWO if i.id == "inst_053").gold_ir, KB, "gold")
    assert diagnosis(p).repairs == diagnosis(p).repairs == diagnosis(p).repairs


def test_app_applies_a_combined_repair():
    from nstrip.app.gradio_app import apply_choice, fix_choices
    inst = next(i for i in TWO if i.id == "inst_051")
    r = run_pipeline(None, KB, ir=ir_model(tuple(KB.ids)).model_validate(inst.gold_ir.model_dump()))
    assert r.status == Status.UNSAT and r.diagnosis.repairs
    label, choice = fix_choices(r, KB)[-1]  # the combined repair comes after the single fixes
    assert label.startswith("raise the budget from S$22 to S$27, and ")
    assert run_pipeline(None, KB, ir=apply_choice(r, choice, KB)).status == Status.SAT
