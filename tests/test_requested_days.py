"""A trip longer than MAX_DAYS is reported, never silently shortened.

The model is told to set `days` to MAX_DAYS and `requested_days` to what the user asked for; grounding turns
that into a sentence the user sees on both a plan and a diagnosis. The old behaviour — a 10-day request coming
back as a 7-day plan with nothing said — is what these tests exist to prevent.
"""

import json

import pytest
from pydantic import ValidationError

from nstrip.config import MAX_DAYS
from nstrip.explain.templates import render_diagnosis, render_plan
from nstrip.extract.llm_client import FakeClient
from nstrip.ground import ground
from nstrip.models.ir import ActivitySpec, TripRequestIR
from nstrip.models.plan import Status
from nstrip.pipeline import run_pipeline
from nstrip.solve import solve


def ir_json(**kw) -> str:
    return json.dumps({"days": MAX_DAYS, "requested_days": 10,
                       "activities": [{"location_id": "museum", "must_visit": True}]} | kw)


def test_requested_days_only_describes_a_trip_that_did_not_fit():
    ok = TripRequestIR(days=MAX_DAYS, requested_days=10, activities=[])
    assert (ok.days, ok.requested_days) == (MAX_DAYS, 10)
    assert TripRequestIR(days=2, activities=[]).requested_days is None
    with pytest.raises(ValidationError):  # not for a trip that fits
        TripRequestIR(days=MAX_DAYS, requested_days=MAX_DAYS, activities=[])
    with pytest.raises(ValidationError, match=f"days must then be {MAX_DAYS}"):
        TripRequestIR(days=3, requested_days=10, activities=[])


def test_grounding_records_the_clamp_and_leaves_defaults_alone(tiny_kb):
    ir = TripRequestIR(days=MAX_DAYS, requested_days=10, day_start="09:00", day_end="18:00",
                       activities=[ActivitySpec(location_id="museum", must_visit=True)])
    p = ground(ir, tiny_kb, "gold")
    assert p.days == MAX_DAYS
    assert p.clamped == [f"you asked for 10 days; the planner handles at most {MAX_DAYS}, "
                         f"so this is a {MAX_DAYS}-day trip"]
    assert p.assumed_defaults == []  # a clamp is not an assumed default


def test_a_trip_that_fits_says_nothing(tiny_kb):
    ir = TripRequestIR(days=2, activities=[ActivitySpec(location_id="museum", must_visit=True)])
    assert ground(ir, tiny_kb, "gold").clamped == []


def test_the_user_is_told_on_a_plan_and_on_a_diagnosis(tiny_kb):
    acts = [ActivitySpec(location_id=i, must_visit=True) for i in ("museum", "park", "cafe")]
    ir = TripRequestIR(days=MAX_DAYS, requested_days=10, day_start="09:00", day_end="18:00", activities=acts)
    p = ground(ir, tiny_kb, "gold")
    status, plan, _ = solve(p)
    assert status == Status.SAT
    assert "Note: you asked for 10 days" in render_plan(p, plan, "USD")

    tight = ground(ir.model_copy(update={"budget": 5}), tiny_kb, "gold")  # museum + café cost 35
    status, _, diag = solve(tight)
    assert status == Status.UNSAT
    assert "Note: you asked for 10 days" in render_diagnosis(tight, diag, "USD")


def test_pipeline_carries_the_clamp_through_to_the_explanation(tiny_kb):
    r = run_pipeline("Ten days in Testville, the museum.", tiny_kb,
                     FakeClient([ir_json(day_start="09:00", day_end="18:00")]))
    assert r.status == Status.SAT and r.ir.requested_days == 10
    assert "Note: you asked for 10 days" in r.explanation


def test_a_day_past_the_end_of_the_trip_is_reported_not_retried(tiny_kb):
    """A request that contradicts itself is reported on the first attempt. Retrying it is what let the live
    model quietly relocate the place, and then quietly stretch the trip to fit it."""
    bad = json.dumps({"days": 2, "activities": [{"location_id": "museum", "must_visit": True, "day": 5}]})
    moved = json.dumps({"days": 5, "activities": [{"location_id": "museum", "must_visit": True, "day": 5}]})
    client = FakeClient([bad, moved])
    r = run_pipeline("Two days, the museum on day 5.", tiny_kb, client)
    assert r.status == Status.EXTRACTION_FAILED
    assert r.llm_attempts == 1  # no retry: the second, altered answer is never asked for
    assert "museum is on day 5" in r.explanation and "only 2 day" in r.explanation


def test_an_invalid_answer_is_still_retried(tiny_kb):
    """Only self-contradiction is terminal; a malformed answer keeps its retries."""
    good = json.dumps({"days": 2, "activities": [{"location_id": "museum", "must_visit": True}]})
    r = run_pipeline("Two days, the museum.", tiny_kb, FakeClient(["not json", good]))
    assert r.status == Status.SAT and r.llm_attempts == 2
