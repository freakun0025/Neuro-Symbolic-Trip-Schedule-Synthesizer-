"""Per-member relaxations with Z3 Optimize (ARCHITECTURE §4.7).

Each relaxation is solved on the FULL problem with only that member relaxed, so `restores_feasibility` is
False when another, independent conflict remains. That other conflict is then computed and minimised too
(`blocked_by`), so the user is told why the change is not enough instead of only that it is not.
Opening hours and showtimes are world facts: never relaxed.
Relaxations are not ranked against each other (dollars vs. minutes); they are listed in core order.
"""

import z3

from nstrip.config import SOLVER_TIMEOUT_MS
from nstrip.encode.compiler import Encoding, budget_phi, day_end_phi, day_start_phi, days_phi, window_phi
from nstrip.models.constraints import RELAXABLE, cid, parse_cid
from nstrip.models.constraints import ConstraintKind as K
from nstrip.models.plan import Relaxation
from nstrip.solve.core import shrink


def relax_member(enc: Encoding, c: str, timeout_ms: int = SOLVER_TIMEOUT_MS) -> Relaxation | None:
    kind, ids = parse_cid(c)
    if kind not in RELAXABLE:
        return None
    p = enc.problem
    o = z3.Optimize()
    o.set("timeout", timeout_ms)
    o.add(enc.hard)
    o.add([t.phi for t in enc.tracked.values() if t.cid != c])
    d, d2 = z3.Int("relax_delta"), z3.Int("relax_delta_2")
    old = new = None
    relaxed: list[z3.BoolRef] = []  # c in its relaxed form; empty when c is simply dropped
    kept: dict[str, z3.BoolRef] = {}  # the part of c that is NOT relaxed, named so a reason can cite it

    if kind == K.BUDGET:
        action, old, new = "raise_budget", p.budget, p.budget + d
        relaxed = [d >= 0, budget_phi(enc, new)]
        o.minimize(d)
    elif kind == K.HORIZON:
        action, old, new = "extend_horizon_end", p.horizon_end, p.horizon_end + d
        relaxed = [d >= 0, day_end_phi(enc, new)]  # only the end moves; the start still holds
        kept[cid(K.DAY_START)] = day_start_phi(enc, p.horizon_start)
        o.minimize(d)
    elif kind == K.WINDOW:
        a = next(a for a in p.activities if a.id == ids[0])
        lo = a.user_earliest - d2 if a.user_earliest is not None else None
        hi = a.user_latest + d if a.user_latest is not None else None
        relaxed = [d >= 0, d2 >= 0, window_phi(enc, a.id, lo, hi)]
        o.minimize(d + d2)
        action = "widen_window"
    elif kind == K.DAYS:
        action, old, new = "add_days", p.days, p.days + d
        relaxed = [d >= 0, days_phi(enc, new)]
        o.minimize(d)
    elif kind == K.DAY:
        action = "drop_day"  # the place may be on any day
    elif kind == K.MUST_VISIT:
        action = "drop_must_visit"  # the activity simply becomes optional
    else:
        action = "drop_precedence"

    o.add(relaxed + list(kept.values()))
    result = o.check()
    restores = result == z3.sat
    if restores and kind == K.WINDOW:
        # report the side that moved: the latest end, unless only the earliest start had to move
        val = {v: o.model().eval(v, model_completion=True).as_long() for v in (d, d2)}
        if hi is not None and (val[d] > 0 or lo is None or val[d2] == 0):
            old, new = a.user_latest, a.user_latest + val[d]
        else:
            old, new = a.user_earliest, a.user_earliest - val[d2]
    elif restores and new is not None:
        new = o.model().eval(new, model_completion=True).as_long()
    else:
        new = None
    blocked = remaining_conflict(enc, c, relaxed, kept, timeout_ms) if result == z3.unsat else []
    return Relaxation(cid=c, action=action, old_value=old, new_value=new, restores_feasibility=restores,
                      blocked_by=blocked)


def remaining_conflict(enc: Encoding, c: str, relaxed: list[z3.BoolRef], kept: dict[str, z3.BoolRef],
                       timeout_ms: int = SOLVER_TIMEOUT_MS) -> list[str]:
    """Why relaxing c is not enough: a minimal conflict among the OTHER tracked constraints plus `kept` (the
    unrelaxed part of c, e.g. the day's start when only its end moved), with the relaxed part of c as a hard
    fact. Budget and windows relax without limit, so they drop out entirely. Never contains c. [] if the check
    times out."""
    others = {t.cid: t.phi for t in enc.tracked.values() if t.cid != c}
    named = kept | others  # kept first: "your day starts at 14:00" reads best before the place facts
    lit = {name: z3.Bool(name) for name in named}
    s = z3.Solver()
    s.set("timeout", timeout_ms)
    s.add(enc.hard)
    s.add(relaxed)
    s.add([z3.Implies(lit[name], phi) for name, phi in named.items()])
    if s.check(*lit.values()) != z3.unsat:
        return []
    core, _, _ = shrink(s, lit, [x.decl().name() for x in s.unsat_core()])
    order = list(lit)
    return sorted(core, key=order.index)  # stable, readable order: as the requirements were encoded


def relax_all(enc: Encoding, core: list[str], timeout_ms: int = SOLVER_TIMEOUT_MS) -> list[Relaxation]:
    return [r for c in core if (r := relax_member(enc, c, timeout_ms)) is not None]
