"""Multi-day through the real extraction model, replayed from the committed LLM cache.

tests/test_multiday.py proves the solver side offline; nothing there calls a model, so until this file the
`days` and per-place `day` fields had never been through an LLM. Responses were recorded live against
gemini-3.5-flash-lite and committed under data/cache/llm, so this runs offline like the rest of the suite.

Expected status comes from the z3 oracle on the hand-written gold IR, never from a guess about feasibility.

Re-record after changing the extraction prompt or the IR schema (both are part of the cache key):
    python -m nstrip.bench.run --method pipeline --set generated   # and re-run this file's cases live
"""

import pytest

from nstrip.checker.checker import check_plan
from nstrip.extract.extractor import extract
from nstrip.extract.llm_client import CacheMiss, OpenAICompatClient
from nstrip.ground import ground
from nstrip.kb.loader import load_kb
from nstrip.models.ir import TripRequestIR
from nstrip.models.plan import Status
from nstrip.pipeline import run_pipeline
from nstrip.solve import solve

# The run these responses were recorded from. Pinned, not read from .env, so the replay is identical anywhere.
MODEL = "gemini-3.5-flash-lite"
BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
STALE = ("no cached response for this request: the extraction prompt or the IR schema changed, so these "
         "recordings are stale. Re-record them live (see this file's docstring).")


@pytest.fixture(scope="module")
def kb():
    return load_kb()


@pytest.fixture(scope="module")
def client():
    """Cache replay only: never touches the network, in the suite or in CI."""
    return OpenAICompatClient(model=MODEL, base_url=BASE_URL, live=False)


CASES = [
 ("md01", "We're in Singapore for 3 days, 10:00 to 18:00 each day, with S$300 total. We must do the Singapore "
          "Zoo, the Flower Dome and Cloud Forest, the National Gallery and Universal Studios.",
  3, {}, ["singapore_zoo","gardens_domes","national_gallery","universal_studios"], [], "10:00", "18:00", 300),
 ("md02", "A weekend in Singapore, 09:00 to 20:00 each day, S$250. Must-dos: the Night Safari, the Singapore Zoo "
          "and River Wonders.",
  2, {}, ["night_safari","singapore_zoo","river_wonders"], [], "09:00", "20:00", 250),
 ("md03", "Four days, 09:00 to 17:00 daily, budget S$400. Universal Studios on day 2 and the Singapore Zoo on "
          "day 4. I also want Merlion Park and Maxwell Food Centre at some point.",
  4, {"universal_studios":2,"singapore_zoo":4}, ["universal_studios","singapore_zoo","merlion_park","maxwell"], [], "09:00", "17:00", 400),
 ("md04", "Two days in Singapore, 11:00 until 23:00 each day. I want Garden Rhapsody and Spectra, and Clarke Quay "
          "on the last day.",
  2, {"clarke_quay":2}, ["garden_rhapsody","spectra","clarke_quay"], [], "11:00", "23:00", None),
 ("md05", "One day only, 09:00 to 18:00, S$120. The National Museum, the Asian Civilisations Museum and lunch at "
          "Maxwell Food Centre.",
  1, {}, ["national_museum","acm","maxwell"], [], "09:00", "18:00", 120),
 ("md06", "Three days but only 10:00 to 13:00 free each day. Must do Universal Studios, the Singapore Zoo and the "
          "Night Safari.",
  3, {}, ["universal_studios","singapore_zoo","night_safari"], [], "10:00", "13:00", None),
 ("md07", "Five days in Singapore, 09:00 to 21:00 every day, S$600. Must: Universal Studios, Adventure Cove, the "
          "Singapore Oceanarium, the Singapore Zoo, River Wonders, Bird Paradise and the Night Safari.",
  5, {}, ["universal_studios","adventure_cove","oceanarium","singapore_zoo","river_wonders","bird_paradise",
          "night_safari"], [], "09:00", "21:00", 600),
 ("md08", "Three days, 10:00 to 19:00 each day, S$200. The Botanic Gardens and the National Orchid Garden on day 1, "
          "the Peranakan Museum on day 3. Haw Par Villa too if it fits.",
  3, {"botanic_gardens":1,"orchid_garden":1,"peranakan_museum":3},
  ["botanic_gardens","orchid_garden","peranakan_museum"], ["haw_par_villa"], "10:00", "19:00", 200),
 ("md09", "We have two days, 12:00 to 22:30 each day, S$180. Must do the Singapore Flyer, the SkyPark deck and the "
          "ArtScience Museum. The river cruise would be nice.",
  2, {}, ["singapore_flyer","skypark","artscience"], ["river_cruise"], "12:00", "22:30", 180),
 ("md10", "A four-day trip, 09:30 to 18:30 daily, S$350. Wings of Time on day 3. Also the cable car, Skyline Luge "
          "and Siloso Beach whenever you like.",
  4, {"wings_of_time":3}, ["wings_of_time","cable_car","skyline_luge","siloso_beach"], [], "09:30", "18:30", 350),
 ("md11", "Six days in Singapore, 08:00 to 20:00 each day, S$500. Must see the Buddha Tooth Relic Temple, the "
          "Chinatown Complex food centre, Tekka Centre, Fort Canning Park, Orchard Road and Jewel Changi.",
  6, {}, ["buddha_tooth","chinatown_complex","tekka_centre","fort_canning","orchard_road","jewel_changi"], [], "08:00", "20:00", 500),
 ("md12", "Two days, 09:00 to 18:00 each day, S$150. The Singapore Zoo on the first day and the National Museum on "
          "the second.",
  2, {"singapore_zoo":1,"national_museum":2}, ["singapore_zoo","national_museum"], [], "09:00", "18:00", 150),
]
GUARDS = [
 ("g01", "We'll be in Singapore for 10 days, 09:00 to 18:00 each day. Must do the Singapore Zoo and the Night "
         "Safari.", "days 10 > MAX_DAYS 7"),
 ("g02", "Two days, 09:00 to 18:00 each day. I want Universal Studios on day 5.", "pin beyond the trip length"),
]

def gold_ir(days, pins, musts, opts, ds, de, budget) -> TripRequestIR:
    acts = [{"location_id": i, "must_visit": True, **({"day": pins[i]} if i in pins else {})} for i in musts]
    acts += [{"location_id": i, "must_visit": False, **({"day": pins[i]} if i in pins else {})} for i in opts]
    return TripRequestIR.model_validate({"days": days, "activities": acts, "day_start": ds, "day_end": de,
                                         "budget": budget})


@pytest.mark.parametrize("case", CASES, ids=[c[0] for c in CASES])
def test_multiday_extraction_and_plan(case, kb, client):
    cid, text, days, pins, musts, opts, ds, de, budget = case
    gold = gold_ir(days, pins, musts, opts, ds, de, budget)
    gp = ground(gold, kb, "gold")
    oracle_status, _, _ = solve(gp)

    try:
        ir, attempts, err = extract(text, kb, client)
    except CacheMiss:
        pytest.skip(STALE)
    assert ir is not None, f"extraction failed: {err}"

    assert ir.days == days, "the number of days the user asked for"
    assert {a.location_id: a.day for a in ir.activities if a.day is not None} == pins, "per-place day pins"
    assert {a.location_id for a in ir.activities} == set(musts) | set(opts), "the places the user named"
    assert ir.requested_days is None  # every case here fits inside MAX_DAYS

    r = run_pipeline(text, kb, client)
    assert r.status == oracle_status, f"differs from the oracle on the gold IR ({oracle_status})"
    if r.status is Status.SAT:
        assert check_plan(gp, r.plan).ok, "the plan must satisfy the gold problem too"
        assert max(v.day for v in r.plan.visits) <= ir.days, "no visit past the end of the trip"
        assert all(v.day == pins[v.location_id] for v in r.plan.visits if v.location_id in pins), "pins kept"


def test_a_trip_longer_than_the_planner_handles_is_reported(kb, client):
    """"10 days" used to come back as a silent 7-day plan."""
    text = GUARDS[0][1]
    try:
        ir, _, _ = extract(text, kb, client)
    except CacheMiss:
        pytest.skip(STALE)
    assert ir is not None and (ir.days, ir.requested_days) == (7, 10)
    assert "you asked for 10 days" in ground(ir, kb).clamped[0]


def test_a_place_after_the_end_of_the_trip_is_reported_on_the_first_attempt(kb, client):
    """The retry loop used to hide this, first by moving the place, then by stretching the trip."""
    text = GUARDS[1][1]
    try:
        ir, attempts, err = extract(text, kb, client)
    except CacheMiss:
        pytest.skip(STALE)
    assert ir is None and attempts == 1
    assert "universal_studios is on day 5" in err and "only 2 day(s)" in err
