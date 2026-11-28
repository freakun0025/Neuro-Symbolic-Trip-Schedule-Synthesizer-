"""Combined repairs for requests with more than one conflict (Pareto-optimal, computed by Z3).

relax.py changes one requirement at a time. With two independent conflicts, every such change that keeps all
places is "not enough on its own". Here every relaxable requirement gets a lever at once, using the same moves
as relax.py (raise the budget, end the day later, widen a window, add days, drop a must-visit, drop an ordering
or a pinned day); opening hours and showtimes stay hard. A repair costs five things that cannot be traded
against each other without an arbitrary exchange rate: money, minutes, days, places dropped, rules dropped. So
instead of a weighted sum we list the Pareto front: every repair that no other repair beats on all five.

Method: Z3's built-in Pareto mode (opt.priority=pareto, the guided improvement algorithm). It is exact and
complete: each point it returns is Pareto-optimal, and it stops only when no other point exists. During
development it gave the same fronts as an independent method (lexicographic optimum + dominance cuts) on 125
infeasible problems.

Two details matter for correctness:
- The costs of a point are read from Z3's objective values, not by evaluating the model. A model may leave out a
  "keep" switch that Z3 simplified away, and model completion then fills it in as "dropped"; this happened in
  the comparison method during development (never in this Pareto loop), so the safe reading is used here too.
- Each point's concrete changes are then fixed one by one (keep earlier requirements first, then the smallest
  slack in requirement order) and checked with a fresh solver, so a repair is deterministic and is guaranteed
  to make the request feasible as reported.
"""

from dataclasses import dataclass

import z3

from nstrip.config import SOLVER_TIMEOUT_MS
from nstrip.encode.compiler import Encoding, budget_phi, days_phi, horizon_phi, window_phi
from nstrip.models.constraints import ConstraintKind as K
from nstrip.models.constraints import parse_cid
from nstrip.models.plan import Change, Repair

AXES = ("added_money", "added_minutes", "added_days", "places_dropped", "rules_dropped")
MAX_REPAIRS = 5


@dataclass
class _Lever:
    cid: str
    action: str
    axis: str
    var: z3.ExprRef  # Int slack >= 0, or Bool "keep this requirement"
    old: int | None = None
    sign: int = 1  # new value = old + sign * slack

    @property
    def cost(self) -> z3.ArithRef:
        return z3.If(self.var, 0, 1) if z3.is_bool(self.var) else self.var


def _levers(enc: Encoding) -> tuple[list[z3.BoolRef], list[_Lever]]:
    p, cons, levers = enc.problem, list(enc.hard), []

    def slack(name: str, c: str, action: str, axis: str, old: int, sign: int = 1) -> z3.ArithRef:
        d = z3.Int(f"repair_{name}")
        cons.append(d >= 0)
        levers.append(_Lever(c, action, axis, d, old, sign))
        return d

    for c, t in enc.tracked.items():
        kind, ids = parse_cid(c)
        if kind in (K.OPENING, K.SHOWTIME):  # facts about the places
            cons.append(t.phi)
        elif kind == K.BUDGET:
            cons.append(budget_phi(enc, p.budget + slack("budget", c, "raise_budget", "added_money", p.budget)))
        elif kind == K.HORIZON:
            d = slack("end", c, "extend_horizon_end", "added_minutes", p.horizon_end)
            cons.append(horizon_phi(enc, p.horizon_end + d))
        elif kind == K.DAYS:
            cons.append(days_phi(enc, p.days + slack("days", c, "add_days", "added_days", p.days)))
        elif kind == K.WINDOW:
            a = next(a for a in p.activities if a.id == ids[0])
            lo = hi = None
            if a.user_latest is not None:
                hi = a.user_latest + slack(f"hi_{a.id}", c, "widen_window", "added_minutes", a.user_latest)
            if a.user_earliest is not None:
                lo = a.user_earliest - slack(f"lo_{a.id}", c, "widen_window", "added_minutes", a.user_earliest, -1)
            cons.append(window_phi(enc, a.id, lo, hi))
        else:  # MUST_VISIT, PRECEDENCE, DAY: kept or dropped
            keep = z3.Bool(f"repair_keep_{c}")
            cons.append(z3.Implies(keep, t.phi))
            action = {K.MUST_VISIT: "drop_must_visit", K.PRECEDENCE: "drop_precedence", K.DAY: "drop_day"}[kind]
            levers.append(_Lever(c, action, "places_dropped" if kind == K.MUST_VISIT else "rules_dropped", keep))
    return cons, levers


def pareto_repairs(enc: Encoding, timeout_ms: int = SOLVER_TIMEOUT_MS) -> tuple[list[Repair], bool]:
    """-> (up to MAX_REPAIRS repairs, cheapest money first; complete?). complete is False if the front had more
    points than the cap or the search timed out."""
    cons, levers = _levers(enc)
    totals = {ax: z3.Sum([lv.cost for lv in levers if lv.axis == ax] or [z3.IntVal(0)]) for ax in AXES}
    o = z3.Optimize()
    o.set("timeout", timeout_ms)
    o.set("opt.priority", "pareto")
    o.add(cons)
    handles = [o.minimize(totals[ax]) for ax in AXES]
    points, result = [], o.check()
    while result == z3.sat and len(points) <= MAX_REPAIRS:
        points.append(tuple(h.value().as_long() for h in handles))
        result = o.check()
    complete = result == z3.unsat and len(points) <= MAX_REPAIRS
    repairs = [r for v in sorted(points)[:MAX_REPAIRS]
               if (r := _concrete(cons, levers, totals, v, timeout_ms)) is not None]
    return repairs, complete and len(repairs) == min(len(points), MAX_REPAIRS)


def _concrete(cons: list[z3.BoolRef], levers: list[_Lever], totals: dict[str, z3.ArithRef], point: tuple[int, ...],
              timeout_ms: int) -> Repair | None:
    """The changes behind one Pareto point, chosen deterministically and verified."""
    o = z3.Optimize()
    o.set("timeout", timeout_ms)
    o.add(cons)
    o.add([totals[ax] == v for ax, v in zip(AXES, point, strict=True)])
    handles = [o.maximize(z3.If(lv.var, 1, 0)) if z3.is_bool(lv.var) else o.minimize(lv.var) for lv in levers]
    if o.check() != z3.sat:  # lexicographic, in requirement order
        return None
    values = [h.value().as_long() for h in handles]
    fixed = [lv.var == (v == 1) if z3.is_bool(lv.var) else lv.var == v for lv, v in zip(levers, values, strict=True)]
    s = z3.Solver()
    s.set("timeout", timeout_ms)
    s.add(cons + fixed)
    if s.check() != z3.sat:
        return None
    changes = []
    for lv, v in zip(levers, values, strict=True):
        if z3.is_bool(lv.var) and v == 0:
            changes.append(Change(cid=lv.cid, action=lv.action))
        elif not z3.is_bool(lv.var) and v > 0:
            changes.append(Change(cid=lv.cid, action=lv.action, old_value=lv.old, new_value=lv.old + lv.sign * v))
    return Repair(changes=changes, **dict(zip(AXES, point, strict=True)))
