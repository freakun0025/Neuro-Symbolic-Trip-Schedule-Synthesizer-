"""Multi-day trips: one day variable per place, the same hours every day, one budget, one base."""

import random

import pytest
from conftest import random_problem, zero_transit
from pydantic import ValidationError

from nstrip.bench.bruteforce import best_plan
from nstrip.checker.checker import check_plan
from nstrip.encode.compiler import compile_problem
from nstrip.explain.templates import render_diagnosis, render_plan
from nstrip.ground import ground
from nstrip.models.constraints import canonical_tuples
from nstrip.models.ir import ActivitySpec, TripRequestIR
from nstrip.models.plan import Plan, Relaxation, Status, Visit
from nstrip.models.problem import Activity, ProblemInstance
from nstrip.solve import solve
from nstrip.solve.solver import make_solver


def trip(days: int = 2, pins: dict[str, int] | None = None, **kw) -> ProblemInstance:
    """The proposal's three places (Museum 120 min, Park 60, Café 60), 09:00-12:00 each day: 4 hours of visits
    in 3-hour days."""
    pins = pins or {}
    acts = [Activity(id="museum", name="Museum", must_visit=True, duration=120, cost=20, open=0, close=1440,
                     day=pins.get("museum")),
            Activity(id="park", name="Park", must_visit=True, duration=60, cost=0, open=0, close=1440,
                     day=pins.get("park")),
            Activity(id="cafe", name="Café", must_visit=True, duration=60, cost=15, open=0, close=1440,
                     day=pins.get("cafe"))]
    return ProblemInstance(horizon_start=540, horizon_end=720, days=days, activities=acts,
                           transit=zero_transit([a.id for a in acts]), source="gold", **kw)


def days_of(plan: Plan) -> dict[str, int]:
    return {v.location_id: v.day for v in plan.visits}


def test_one_day_trip_compiles_without_day_variables():
    p = trip(days=1)
    enc = compile_problem(p)
    assert enc.D == {} and "Day_" not in make_solver(enc).sexpr()
    status, _, diag = solve(p)
    assert status == Status.UNSAT and "horizon" in diag.core  # 4 hours do not fit in 3


def test_two_days_fit_what_one_cannot():
    p = trip()
    status, plan, _ = solve(p)
    assert status == Status.SAT and check_plan(p, plan).ok
    assert set(days_of(plan).values()) == {1, 2}
    assert all(540 <= v.start and v.end <= 720 for v in plan.visits)  # the same hours on every day


def test_plan_fills_the_first_days_first():
    p = trip(days=3)
    status, plan, _ = solve(p)
    assert status == Status.SAT and check_plan(p, plan).ok
    assert days_of(plan)["museum"] == 1 and max(days_of(plan).values()) == 2  # day 3 stays free
    text = render_plan(p, plan, "USD")
    assert "over 3 days" in text and "Day 1:" in text and "Day 2:" in text and "Day 3: free" in text


def test_pinned_day_is_kept():
    p = trip(pins={"cafe": 2})
    status, plan, _ = solve(p)
    assert status == Status.SAT and check_plan(p, plan).ok and days_of(plan)["cafe"] == 2


def test_precedence_can_be_met_across_days():
    p = trip(precedences=[("cafe", "museum")])
    status, plan, _ = solve(p)
    assert status == Status.SAT and check_plan(p, plan).ok
    v = {x.location_id: x for x in plan.visits}
    assert (v["cafe"].day, v["cafe"].end) <= (v["museum"].day, v["museum"].start)


def test_precedence_against_pinned_days_is_explained_and_fixed():
    p = trip(pins={"cafe": 2, "museum": 1}, precedences=[("cafe", "museum")])
    status, _, diag = solve(p)
    assert status == Status.UNSAT
    assert set(diag.core) == {"precedence:cafe:museum", "day:cafe", "day:museum",
                              "must_visit:cafe", "must_visit:museum"}
    fixes = {r.cid: r for r in diag.relaxations}
    assert fixes["day:cafe"].action == "drop_day" and fixes["day:cafe"].restores_feasibility
    text = render_diagnosis(p, diag, "USD")
    assert "you want Café on day 2" in text and "let Café be on any day, not only day 2" in text


def test_more_days_is_offered_with_the_exact_number_needed():
    """Five 120-min visits, 09:00-12:00 a day: one visit per day, so five days."""
    acts = [Activity(id=f"m{i}", name=f"Museum {i}", must_visit=True, duration=120, cost=0, open=0, close=1440)
            for i in range(5)]
    p = ProblemInstance(horizon_start=540, horizon_end=720, days=2, activities=acts,
                        transit=zero_transit([a.id for a in acts]), source="gold")
    status, _, diag = solve(p)
    assert status == Status.UNSAT and "days" in diag.core
    more = next(r for r in diag.relaxations if r.cid == "days")
    assert (more.action, more.old_value, more.new_value, more.restores_feasibility) == ("add_days", 2, 5, True)
    assert solve(p.model_copy(update={"days": 5}))[0] == Status.SAT
    assert "make it a 5-day trip instead of 2 days" in render_diagnosis(p, diag)


def test_base_is_left_and_reached_again_every_day():
    """15 min each way from the hotel, 09:00-10:30 a day: one 60-min visit per day."""
    acts = [Activity(id=i, name=i.title(), must_visit=True, duration=60, cost=0, open=0, close=1440)
            for i in ("museum", "park")]
    transit = {"hotel": {"museum": 15, "park": 15}, "museum": {"hotel": 15, "park": 20},
               "park": {"hotel": 15, "museum": 20}}
    p = ProblemInstance(horizon_start=540, horizon_end=630, days=2, start_location="hotel", return_to_start=True,
                        activities=acts, transit=transit, source="gold")
    status, plan, _ = solve(p)
    assert status == Status.SAT and check_plan(p, plan).ok
    assert sorted(days_of(plan).values()) == [1, 2] and all(v.start == 555 for v in plan.visits)
    assert solve(p.model_copy(update={"days": 1}))[0] == Status.UNSAT


def test_checker_catches_day_mistakes():
    p = trip(pins={"cafe": 2}, precedences=[("park", "museum")])
    plan = Plan(visits=[Visit(location_id="museum", start=540, end=660, day=1),
                        Visit(location_id="cafe", start=540, end=600, day=1),  # pinned to day 2
                        Visit(location_id="park", start=540, end=600, day=3)],  # no day 3; after museum
                total_cost=35)
    kinds = [v.kind for v in check_plan(p, plan).violations]
    assert kinds.count("day") == 2 and "precedence" in kinds
    assert "overlap_or_transit" in kinds  # museum and café on day 1 at the same time
    ok = Plan(visits=[Visit(location_id="museum", start=540, end=660, day=1),
                      Visit(location_id="park", start=660, end=720, day=1),
                      Visit(location_id="cafe", start=540, end=600, day=2)], total_cost=35)
    assert not check_plan(p.model_copy(update={"precedences": []}), ok).violations  # same clock, other day


@pytest.mark.parametrize("seed", range(80))
def test_z3_agrees_with_brute_force(seed):
    """Status and optimum (most optional places, then lowest cost) agree with an exhaustive solver that shares
    no code with the encoder; every Z3 plan passes the independent checker."""
    rng = random.Random(5000 + seed)
    p = random_problem(rng, rng.randint(2, 5))
    days = rng.choice([2, 3])
    pins = {a.id: rng.randint(1, days) for a in p.activities if rng.random() < 0.3}
    p = ProblemInstance.model_validate(p.model_dump() | {
        "days": days, "activities": [a.model_dump() | {"day": pins.get(a.id)} for a in p.activities]})
    status, plan, _ = solve(p)
    ref = best_plan(p)
    assert (status == Status.SAT) == (ref is not None)
    if ref is not None:
        assert check_plan(p, ref).ok and check_plan(p, plan).ok
        optional = {a.id for a in p.activities if not a.must_visit}
        score = lambda pl: (sum(v.location_id in optional for v in pl.visits), pl.total_cost)
        assert score(plan) == score(ref)


def test_ir_days_and_pins():
    assert TripRequestIR(activities=[]).days == 1
    with pytest.raises(ValidationError, match="only 2 day"):
        TripRequestIR(days=2, activities=[ActivitySpec(location_id="museum", must_visit=True, day=3)])


def test_grounding_and_scoring_carry_days(tiny_kb):
    ir = TripRequestIR(days=2, activities=[ActivitySpec(location_id="museum", must_visit=True, day=2)])
    p = ground(ir, tiny_kb, "gold")
    assert p.days == 2 and p.activities[0].day == 2
    assert {("days", 2), ("day", "museum", 2)} <= canonical_tuples(p)
    one = ground(TripRequestIR(activities=[ActivitySpec(location_id="museum", must_visit=True)]), tiny_kb, "gold")
    assert not any(t[0] in ("days", "day") for t in canonical_tuples(one))  # single-day scoring unchanged
    # A model that spells out "day 1" of a one-day trip is right, not wrong: scoring must not count the pin,
    # or being explicit costs precision. Two benchmark instances did exactly this.
    spelt_out = ground(TripRequestIR(days=1, activities=[ActivitySpec(location_id="museum", must_visit=True,
                                                                      day=1)]), tiny_kb, "gold")
    assert canonical_tuples(spelt_out) == canonical_tuples(one)


def test_app_applies_the_multiday_fixes(tiny_kb):
    from nstrip.app.gradio_app import apply_relaxation
    ir = TripRequestIR(days=2, activities=[ActivitySpec(location_id="museum", must_visit=True, day=2)])
    more = Relaxation(cid="days", action="add_days", old_value=2, new_value=4, restores_feasibility=True)
    anyday = Relaxation(cid="day:museum", action="drop_day", restores_feasibility=True)
    assert apply_relaxation(ir, more, 540, tiny_kb).days == 4
    assert apply_relaxation(ir, anyday, 540, tiny_kb).activities[0].day is None
