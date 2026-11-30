#!/usr/bin/env python3
"""Regression gate: "When a friendly unit moves from my location, I may be moved with it." (package 25: Stealthy Pursuer).

A triggered ability over another friendly unit's Move (Core 383.1, 383.2.c, 448.1); performing it is its controller's
choice as it is finalized (383.3.a); where it goes is where the watched Move took that unit, noted as the condition was
met (359.3.f.3), and as the Move executes that unit, the same object (124), must still be there. Run through game_loop
on a catalogue: the Standard Move, its Cleanups, the choice, the resolution.

  M1 with it      the Pursuer and a friendly unit at bf1; that unit moves to bf2: one trigger; performed, the Pursuer is
                  at bf2 - before the Showdown it belongs to ends
  M2 to the Base  the unit moves from bf1 to the Base: the Pursuer goes to the Base; from the Base to bf1: to bf1
  M3 declined     not performed: it stays, and no second trigger comes of it
  M4 only there   a destination other than where the unit went is refused; the decision space offers exactly that one
  M5 not its      a friendly unit moving from elsewhere, an enemy unit moving from its location, the Pursuer itself moving
                  (alone, or in one Standard Move with the unit - it is not where that unit came from), a Recall: no
                  trigger (383.2.c, 448.1)
  M6 followed     the unit has gone on, has left the board, or is another object of the same card, as the Move executes:
                  nothing moves and nothing is refused
  M7 several      two friendly units moved from its location by one Standard Move: two triggers, ordered by the
                  controller (383.3.d); both performed, the first moves it and the second finds it there already
  M8 the form     the printed clause lowers to the watch; near misses do not; a bad filter value is refused
"""
from __future__ import annotations

import copy
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import clause_grammar as CG  # noqa: E402
import closed_environment as CE  # noqa: E402
import decision_space as DS  # noqa: E402
import effect_ir as IR  # noqa: E402
import game_loop as GL  # noqa: E402
import legal_action as LA  # noqa: E402
import resolution_bridge as RB  # noqa: E402
import rules_core as RC  # noqa: E402
from check_game_loop import catalogue as base_catalogue  # noqa: E402
from check_rules_core import fixture  # noqa: E402
from effect_ir import CORE_RULESET, FAQ_AS_OF  # noqa: E402

TEXT = "When a friendly unit moves from my location, draw 1."
PRODUCTION = "when_a_friendly_unit_moves_from_my_location"
MOVE = {"op": "move_board_object", "effect_id": "mv", "object_id": {"object_ref": "program_source"},
        "destination": {"decision_ref": "dest", "restriction": "with_trigger_event_object"}}
WATCH = {"kinds": ["moved"], "scope": "controller",
         "filter": {"object_kind": "unit", "exclude_source": True, "from_source_location": True}}
BF1, BF2 = {"kind": "battlefield", "battlefield": "bf1"}, {"kind": "battlefield", "battlefield": "bf2"}
BASE = {"kind": "base"}
errors: list[str] = []


def lowered() -> dict:
    got = CG.compile_clause(TEXT, CG.load_grammar())
    rows = ((got.get("passive") or {}).get("object_fields") or {}).get("event_triggers") or []
    if got.get("production_id") != PRODUCTION or len(rows) != 1:
        raise SystemExit(f"FAILED: {TEXT!r} lowered to {got.get('production_id')} {got.get('passive')}")
    return rows[0]


ROW = lowered()


def catalogue() -> dict:
    cat = base_catalogue()
    cat["cards"]["Pursuer"] = {
        "object": {"kind": "unit", "printed_cost": {"energy": 1, "power": {}}, "base_might": 3, "domains": ["chaos"],
                   "keywords": ["ganking"],
                   "event_triggers": [{"trigger_id": "pursue", "controller": "$controller", "source_object": "$source_object",
                                       "controller_order": 0, "optional_at_finalize": True, "effect_program_id": "pursue",
                                       "watch": copy.deepcopy(ROW["watch"])}]},
        "programs": {"pursue": {"effects": [MOVE]}}}
    cat["cards"]["Runner"] = {"object": {"kind": "unit", "printed_cost": {"energy": 1, "power": {}}, "base_might": 2,
                                         "domains": ["chaos"], "keywords": ["ganking"]}}
    cat["catalogue_hash"] = CE.catalogue_hash(cat)
    problems = CE.validate_catalogue(cat)
    if problems:
        # a trigger's symbolic fields are the environment's, not the record's
        row = cat["cards"]["Pursuer"]["object"]["event_triggers"][0]
        for k in ("controller", "source_object", "controller_order"):
            row.pop(k, None)
        cat["catalogue_hash"] = CE.catalogue_hash(cat)
        problems = CE.validate_catalogue(cat)
    if problems:
        raise SystemExit(f"FAILED: the catalogue is invalid: {problems}")
    return cat


def environment(cat, placed, *, bf1="p1", bf2="p1"):
    state = {"schema_version": "riftbound-effect-state.v1", "ruleset": {"core": CORE_RULESET, "faq_as_of": FAQ_AS_OF},
             "players": {p: {"zones": {"main_deck": [], "hand": [], "trash": [], "banishment": [], "base": [],
                                       "rune_deck": [], "champion_zone": []},
                             "resources": {"energy": 0, "power": {}}, "points": 0} for p in ("p1", "p2")},
             "objects": {}, "replacement_effects": [], "mode": {"victory_score": 8}, "turn_id": "turn-3",
             "battlefields": {b: {**CE.place_battlefield(cat, "Field", b), "controller": c, "facedown": {"capacity": 1, "cards": []}}
                              for b, c in (("bf1", bf1), ("bf2", bf2))}}
    for object_id, ref, owner, where in placed:
        state["objects"][object_id] = CE.place(cat, ref, owner=owner, object_id=object_id)
        state["objects"][object_id].update(exhausted=False)
        (state["battlefields"][where]["objects"] if where in state["battlefields"]
         else state["players"][owner]["zones"][where]).append(object_id)
    return state


def move(cat, state, units, destination, *, actor="p1", decisions=()):
    timing = fixture(priority=actor)
    if actor != "p1":
        timing.update({"turn_player": actor, "turn_order": [actor, "p1"], "players": [actor, "p1"]})
    declaration = LA.standard_move_declaration(state, actor, units, destination)
    return GL.run_action(timing, state, cat, {"kind": "standard_move", "declaration": declaration, "actor": actor,
                                              "decisions": list(decisions)})


def mine(timing):
    return [i for i in timing["chain"]["items"] if "pursue" in str(i["id"])]


def settle(cat, timing, state, label, stop):
    for _ in range(20):
        if stop(timing):
            return timing, state
        if RC.next_procedure(timing).get("discretionary_actions_allowed"):
            step = GL.run_action(timing, state, cat, {"kind": "pass_priority", "actor": timing.get("priority")})
        else:
            step = GL.run_procedure(timing, state, cat)
        if not step["committed"]:
            errors.append(f"{label}: {step['label']} refused: {(step['result'] or {}).get('reason_code')} "
                          f"{(step['result'] or {}).get('reason')}")
            return timing, state
        timing, state = step["next_timing_state"], step["next_effect_state"]
    errors.append(f"{label}: not reached")
    return timing, state


def due(timing):
    """The trigger is the next thing to finalize."""
    return RC.next_procedure(timing).get("procedure") == "finalize_oldest_pending"


def destination(place, controller="p1"):
    return {"decision_id": "dest", "kind": "location_selection", "stage": "trigger_finalization", "controller": controller,
            "value": place}


def finalize(cat, timing, state, *, perform=True, place=None):
    return GL.run_procedure(timing, state, cat, [destination(place)] if place and perform else [],
                            {"perform_optional_trigger": perform})


def pursued(cat, state, units, to, label, place, *, between=None, perform=True):
    """The Standard Move and its Cleanups, the one trigger finalized toward `place`, `between` applied, resolved."""
    step = move(cat, state, units, to)
    if not step["committed"]:
        errors.append(f"{label}: the Move was refused: {step['result'].get('reason_code')} {step['result'].get('reason')}")
        return None, None
    t, e = settle(cat, step["next_timing_state"], step["next_effect_state"], label, due)
    if len(mine(t)) != 1:
        errors.append(f"{label}: scheduled {[i['id'] for i in t['chain']['items']]}")
        return None, None
    done = finalize(cat, t, e, perform=perform, place=place)
    if not done["committed"]:
        errors.append(f"{label}: finalizing was refused: {(done['result'] or {}).get('reason')} {done['request']}")
        return None, None
    t, e = done["next_timing_state"], done["next_effect_state"]
    if between is not None:
        e = between(copy.deepcopy(e))
    return settle(cat, t, e, label, lambda x: not mine(x))


def at(state, object_id):
    return IR.location_token(IR.find_location(state, object_id))


def refresh(state):
    """A new object of the same card where the runner was (Core 124): the identity the event recorded is not this one."""
    state["objects"]["r1"]["identity"] = {**(state["objects"]["r1"].get("identity") or {}), "version": 99} \
        if isinstance(state["objects"]["r1"].get("identity"), dict) else "r1@99"
    return state


def relocated(place):
    def change(state):
        state["battlefields"]["bf2"]["objects"].remove("r1")
        if place == "trash":
            state["players"]["p1"]["zones"]["trash"].append("r1")
        else:
            state["players"]["p1"]["zones"]["base"].append("r1")
        return state
    return change


def main() -> int:
    cat = catalogue()
    pair = [("s1", "Pursuer", "p1", "bf1"), ("r1", "Runner", "p1", "bf1")]
    # M1, M2
    for label, placed, to, place in (("M1", pair, BF2, "battlefield:bf2"), ("M2 home", pair, BASE, "base:p1"),
                                     ("M2 out", [(i, c, o, "base") for i, c, o, _ in pair], BF1, "battlefield:bf1")):
        t, e = pursued(cat, environment(cat, placed), ["r1"], to, label, place)
        if t is not None and (at(e, "s1"), at(e, "r1")) != (place, place):
            errors.append(f"{label}: the Pursuer is at {at(e, 's1')} and the unit at {at(e, 'r1')}, not {place}")
    # M1 again, onto a Battlefield nobody controls: the Pursuer is there for the Showdown the Move opened
    t, e = pursued(cat, environment(cat, pair, bf2=None), ["r1"], BF2, "M1 showdown", "battlefield:bf2")
    if t is not None:
        t, e = settle(cat, t, e, "M1 showdown", lambda x: bool((x.get("showdown") or {}).get("active")) or x["phase"] != "main")
        if (t.get("showdown") or {}).get("battlefield") != "bf2" or at(e, "s1") != "battlefield:bf2":
            errors.append(f"M1 showdown: {t.get('showdown')} with the Pursuer at {at(e, 's1')}")
    # M3
    t, e = pursued(cat, environment(cat, pair), ["r1"], BF2, "M3", None, perform=False)
    if t is not None and (at(e, "s1") != "battlefield:bf1" or mine(t)):
        errors.append(f"M3: declined, the Pursuer is at {at(e, 's1')}")
    # M4
    step = move(cat, environment(cat, pair), ["r1"], BF2)
    t, e = settle(cat, step["next_timing_state"], step["next_effect_state"], "M4", due)
    for place in ("base:p1", "battlefield:bf1", "base:p2"):
        if finalize(cat, t, e, place=place)["committed"]:
            errors.append(f"M4: a destination of {place} was accepted")
    if finalize(cat, t, e)["committed"]:
        errors.append("M4: performed with no destination chosen")
    point = DS.decision_point(t, e, cat)
    offered = [(o["answer"]["settings"].get("perform_optional_trigger"), [d["value"] for d in o["answer"]["decisions"]])
               for o in point["options"]]
    if point["status"] != "enumerated" or point["decider"] != "p1" or {p for p, _ in offered} != {True, False}:
        errors.append(f"M4: the decision space offers {point['status']} {point['decider']} {offered} {point.get('reason')}")
    if finalize(cat, t, e, place="battlefield:bf2")["committed"] is not True:
        errors.append("M4: the one destination was refused")
    # M5
    elsewhere = [("s1", "Pursuer", "p1", "bf1"), ("r1", "Runner", "p1", "base"), ("e1", "Runner", "p2", "bf1")]
    for label, placed, units, to, actor in (
            ("M5 from elsewhere", elsewhere[:2], ["r1"], BF2, "p1"), ("M5 to its location", elsewhere[:2], ["r1"], BF1, "p1"),
            ("M5 itself", pair, ["s1"], BF2, "p1"), ("M5 together", pair, ["s1", "r1"], BF2, "p1"),
            ("M5 enemy", [("s1", "Pursuer", "p1", "base"), ("e1", "Runner", "p2", "bf2")], ["e1"], BASE, "p2")):
        step = move(cat, environment(cat, placed, bf2="p2" if actor == "p2" else "p1"), units, to, actor=actor)
        if not step["committed"] or mine(step["next_timing_state"]):
            errors.append(f"{label}: {step['committed']} {step['committed'] and [i['id'] for i in mine(step['next_timing_state'])]} "
                          f"{(step['result'] or {}).get('reason')}")
    s = environment(cat, pair)
    timing = fixture(priority="p2", items=[{"id": "spell-1", "controller": "p1", "object_kind": "spell", "timing": "default",
                                            "status": "finalized"}], passes=["p1", "p2"])
    back = RB.resolve_with_program(timing, "spell-1", s, {
        "schema_version": IR.PROGRAM_VERSION, "ruleset": {"core": CORE_RULESET, "faq_as_of": FAQ_AS_OF}, "program_id": "rc",
        "controller": "p1", "effects": [{"op": "recall", "effect_id": "rc", "object_id": "r1"}]})
    if not back.get("committed") or at(back["next_effect_state"], "r1") != "base:p1" or mine(back["next_timing_state"]):
        errors.append(f"M5 recall: {back.get('reason')} {back.get('committed') and [i['id'] for i in mine(back['next_timing_state'])]}")
    # M6
    for label, between in (("M6 gone on", relocated("base")), ("M6 left", relocated("trash")), ("M6 another object", refresh)):
        t, e = pursued(cat, environment(cat, pair), ["r1"], BF2, label, "battlefield:bf2", between=between)
        if t is not None and at(e, "s1") != "battlefield:bf1":
            errors.append(f"{label}: the Pursuer moved to {at(e, 's1')} with nothing to be moved with")
    # M7
    two = pair + [("r2", "Runner", "p1", "bf1")]
    step = move(cat, environment(cat, two), ["r1", "r2"], BF2)
    request = step.get("request") or {}
    ids = request.get("payload", {}).get("trigger_ids") or []
    if step["committed"] or request.get("code") != "trigger_order_required" or len([i for i in ids if "pursue" in i]) != 2:
        errors.append(f"M7: two units moved together asked {request.get('code')} {ids} {step['committed']}")
    else:
        step = move(cat, environment(cat, two), ["r1", "r2"], BF2, decisions=[
            {"decision_id": request["decision_ids"][0], "kind": "trigger_order", "stage": "resolution", "controller": "p1",
             "value": list(ids)}])
        if not step["committed"]:
            point = [(step.get("request") or {}).get("code"), (step["result"] or {}).get("reason"), (step["result"] or {}).get("errors")]
            errors.append(f"M7: ordered, the Move was refused: {point}")
        else:
            t, e = step["next_timing_state"], step["next_effect_state"]
            for _ in range(2):
                t, e = settle(cat, t, e, "M7", due)
                done = finalize(cat, t, e, place="battlefield:bf2")
                if not done["committed"]:
                    errors.append(f"M7: finalizing was refused: {(done['result'] or {}).get('reason')}")
                    break
                t, e = done["next_timing_state"], done["next_effect_state"]
            else:
                t, e = settle(cat, t, e, "M7", lambda x: not mine(x))
                if at(e, "s1") != "battlefield:bf2":
                    errors.append(f"M7: both performed, the Pursuer is at {at(e, 's1')}")
    # M8
    if ROW.get("watch") != WATCH:
        errors.append(f"M8: lowered to {ROW}")
    for near in ("When a unit moves from my location, draw 1.", "When a friendly unit moves to my location, draw 1.",
                 "When an enemy unit moves from my location, draw 1."):
        if CG.compile_clause(near, CG.load_grammar()).get("production_id") == PRODUCTION:
            errors.append(f"M8: {near!r} lowered to it")
    sound = environment(cat, pair)
    if IR.validate_state(sound):
        errors.append(f"M8: the state is invalid: {IR.validate_state(sound)}")
    for bad in (False, "bf1", 1):
        s = copy.deepcopy(sound)
        s["objects"]["s1"]["event_triggers"][0]["watch"]["filter"]["from_source_location"] = bad
        if not IR.validate_state(s):
            errors.append(f"M8: the filter value {bad!r} was accepted")
    if errors:
        print("move-with-it checks FAILED:")
        for x in errors:
            print(f"  - {x}")
        return 1
    print("move-with-it checks passed: another friendly unit's Move from where it is triggers it, its controller chooses, and "
          "it goes where that unit went - a Battlefield or the Base - and nowhere else; declined it stays; moving from "
          "elsewhere, with it, by the enemy, by a Recall triggers nothing; that unit gone on, gone or another object, nothing "
          "moves; two units, two ordered triggers; lowered (M1-M8)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
