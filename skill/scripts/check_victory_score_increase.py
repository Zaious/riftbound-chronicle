#!/usr/bin/env python3
"""Regression gate: "Increase the points needed to win the game by 1." (package 25: Aspirant's Climb, Core 194.3.a).

  V1 the score   the Mode of Play's 8 with one such Battlefield is 9, with two 10, whoever controls them or nobody
                 (190.6.b: in the game, not controlled); without one it is 8; with no Mode of Play it is not known
  V2 the Cleanup a strict leader at 8 does not win (323.1, 194.2) and at 9 does - and the same state without the
                 Battlefield is won at 8 (the counterexample)
  V3 conquer     the Final Point (473.1.b) is the ninth: at 7 a conquer with another Battlefield unscored gains its
                 point, at 8 it draws instead; without the Battlefield 7 is where it draws
  V4 Burn Out    a repeated Burn Out's immediate win (432.3.c) is reached at the increased score, not at 8
  V5 printed     "if an opponent's score is within 3 points of the Victory Score" reads the increased score
  V6 the form    the printed sentence lowers to the Battlefield field; near misses do not; a non-positive, boolean or
                 non-integer increase is refused by the validator
"""
from __future__ import annotations

import copy
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import battlefield_control as BC  # noqa: E402
import clause_grammar as CG  # noqa: E402
import effect_ir as IR  # noqa: E402
from check_control_resolution import decided_combat  # noqa: E402
from check_effect_ir import base_state  # noqa: E402
from check_rules_core import fixture  # noqa: E402
from terminal import check_terminal  # noqa: E402


def board(p1=0, p2=0, *, climbs=1, controller=None, mode=True):
    state = base_state()
    if mode:
        state["mode"] = {"victory_score": 8}
    state["players"]["p1"]["points"], state["players"]["p2"]["points"] = p1, p2
    for n in range(climbs):
        state["battlefields"][f"climb{n}"] = {"controller": controller, "objects": [], "victory_score_increase": 1}
    return state


def main() -> int:
    errors: list[str] = []
    # V1
    for climbs, want in ((0, 8), (1, 9), (2, 10)):
        for controller in (None, "p1", "p2"):
            s = board(climbs=climbs, controller=controller)
            got, problem = BC.mode_of_play(s)
            if IR.validate_state(s) or (got, problem, IR.victory_score(s)) != (want, None, want):
                errors.append(f"V1: {climbs} such Battlefields, controlled by {controller}: {got} {problem}, not {want}")
    if IR.victory_score(board(mode=False)) is not None or BC.mode_of_play(board(mode=False))[0] is not None:
        errors.append("V1: a Victory Score was read with no Mode of Play")
    # V2
    for p1, climbs, wins in ((8, 1, False), (9, 1, True), (8, 0, True), (9, 2, False)):
        ended = check_terminal(fixture(), board(p1, 3, climbs=climbs))
        if not ended.get("committed") or ("terminal" in ended["next_timing_state"]) is not wins:
            errors.append(f"V2: p1 at {p1} with {climbs} such Battlefields: {ended.get('trace', {}).get('outcome')}")
    # V3: u1 conquers bf1, bf2 unscored
    def field(climb):
        def extra(e):
            e["battlefields"]["bf2"] = {"controller": None, "objects": [], **({"victory_score_increase": 1} if climb else {})}
            e["players"]["p1"]["zones"]["main_deck"] = e["players"]["p1"]["zones"]["main_deck"] or ["c1"]
        return extra
    for climb, points, gain, after in ((True, 7, "point", 8), (True, 8, "draw", 8), (False, 7, "draw", 7)):
        t, e = decided_combat(points=points, extra=field(climb))
        done = BC.resolve_battlefield_control(t, e)
        scoring = (done.get("trace") or {}).get("scoring") or {}
        got = (done.get("next_effect_state") or e)["players"]["p1"].get("points")
        if not done.get("committed") or got != after or (gain == "point") != (scoring.get("gain") == "point"):
            errors.append(f"V3: at {points} {'with' if climb else 'without'} it: {scoring.get('gain')} -> {got} "
                          f"({done.get('reason_code')})")
    # V4: p1 with an empty deck and an empty trash draws: each Burn Out gives p2 a point (432.3)
    def burned(climbs, p2):
        s = board(0, p2, climbs=climbs)
        s["players"]["p1"]["zones"]["main_deck"], s["players"]["p1"]["zones"]["trash"] = [], []
        return IR.perform_draw(s, "p1", 1)
    for climbs, want in ((0, 8), (1, 9)):
        after, event = burned(climbs, 6)
        won = [b["points_after"] for b in event["burn_outs"] if b["immediate_victory"]]
        if won != [want]:
            errors.append(f"V4: with {climbs} such Battlefields the repeated Burn Out won at {won}, not [{want}]")
    # V5
    for climbs, p2, want in ((0, 5, True), (1, 5, False), (1, 6, True)):
        got = IR.evaluate_condition(board(0, p2, climbs=climbs), {"kind": "score_within_of_victory", "count": 3},
                                    controller="p1")
        if got is not want:
            errors.append(f"V5: with {climbs} such Battlefields, the opponent at {p2}: within 3 is {got}, not {want}")
    # V6
    grammar = CG.load_grammar()
    got = CG.compile_clause("Increase the points needed to win the game by 1.", grammar)
    if ((got.get("passive") or {}).get("battlefield_fields") or {}) != {"victory_score_increase": 1}:
        errors.append(f"V6: lowered to {got.get('production_id')} {got.get('passive')}")
    for near in ("Increase the points needed to win the game.", "Decrease the points needed to win the game by 1.",
                 "Increase the points an opponent needs to win the game by 1."):
        if CG.compile_clause(near, grammar).get("production_id") == "increase_the_points_needed_to_win_by_n":
            errors.append(f"V6: {near!r} lowered to it")
    for bad in (0, -1, True, "1", 1.0):
        s = board()
        s["battlefields"]["climb0"]["victory_score_increase"] = copy.deepcopy(bad)
        if not any("victory_score_increase" in e for e in IR.validate_state(s)):
            errors.append(f"V6: an increase of {bad!r} was accepted")
    if errors:
        print("victory-score-increase checks FAILED:")
        for e in errors:
            print(f"  - {e}")
        return 1
    print("victory-score-increase checks passed: the Mode of Play's Victory Score with each such Battlefield's increase, "
          "controlled by anyone or no one, where the Cleanup, the Final Point, a repeated Burn Out and a printed condition "
          "read it; unknown without a Mode of Play; lowered; a bad increase refused (V1-V6)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
