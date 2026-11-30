#!/usr/bin/env python3
"""Regression gate: "At the start of each player's first Beginning Phase, that player gains 1 point." (package 25: The
Arena's Greatest; Obelisk of Power's "channels 1 rune" is the same trigger.)

A Battlefield's own trigger (Core 315.2.a, 383.1), run through game_loop on a catalogue: begin the turn, Awaken, the
Beginning Phase, the trigger finalized and resolved with the card's program, "that player" bound from the chain item.

  F1 first turn   p1's first Beginning Phase, the Battlefield uncontrolled: one trigger, p1's (190.6.b's own example: the
                  Turn Player), noted_player p1; resolved, p1 gains 1 point and p2 none
  F2 second       p2's first Beginning Phase with p1 controlling the Battlefield: the trigger is p1's (190.6.a) and it is
                  p2 - whose Beginning Phase it is - who gains the point
  F3 later        a player's second turn: no trigger
  F4 unknown      the turns not recorded: refused by name (first_beginning_phase_unknown), nothing guessed; with no such
                  Battlefield the same state goes on
  F5 order        the trigger resolves before the Scoring Step (315.2.b): the Scoring task waits for it
  F6 two copies   two such Battlefields: two triggers, their controller orders them (383.3.d)
  F7 forged       a chain item's noted_player that is no player, and a descriptor's, are refused; a program read by an
                  item that notes no player has no "that player" (refused, never a default)
  F8 the form     the printed clause lowers to the Battlefield field with the scope; near misses do not; a Battlefield
                  trigger without the scope, with another, or optional is refused by the validator
"""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import clause_grammar as CG  # noqa: E402
import closed_environment as CE  # noqa: E402
import effect_ir as IR  # noqa: E402
import game_loop as GL  # noqa: E402
import rules_core as RC  # noqa: E402
import turn_cycle as TC  # noqa: E402
from check_game_loop import catalogue as base_catalogue  # noqa: E402
from check_rules_core import fixture  # noqa: E402
from effect_ir import CORE_RULESET, FAQ_AS_OF  # noqa: E402

TEXT = "At the start of each player's first Beginning Phase, draw 1."
PRODUCTION = "at_the_start_of_each_players_first_beginning_phase"
DESCRIPTOR_FIELDS = ("trigger_id", "controller_order", "optional_at_finalize", "scope", "effect_program_id")
errors: list[str] = []


def lowered() -> dict:
    got = CG.compile_clause(TEXT, CG.load_grammar())
    rows = ((got.get("passive") or {}).get("battlefield_fields") or {}).get("beginning_phase_triggers") or []
    if got.get("production_id") != PRODUCTION or len(rows) != 1:
        raise SystemExit(f"FAILED: {TEXT!r} lowered to {got.get('production_id')} {got.get('passive')}")
    return rows[0]


ROW = lowered()


def catalogue() -> dict:
    cat = base_catalogue()
    row = {**{k: ROW[k] for k in DESCRIPTOR_FIELDS if k in ROW}, "trigger_id": "on-first-beginning", "effect_program_id": "first"}
    cat["cards"]["Arena"] = {"object": {"kind": "battlefield", "beginning_phase_triggers": [row]},
                             "programs": {"first": {"effects": [{"op": "gain_point", "effect_id": "gp",
                                                                 "player": "$noted_player", "amount": 1}]}}}
    cat["catalogue_hash"] = CE.catalogue_hash(cat)
    problems = CE.validate_catalogue(cat)
    if problems:
        raise SystemExit(f"FAILED: the catalogue is invalid: {problems}")
    return cat


def environment(cat, *, arenas=1, controller=None, turn_player="p1"):
    state = {"schema_version": "riftbound-effect-state.v1", "ruleset": {"core": CORE_RULESET, "faq_as_of": FAQ_AS_OF},
             "players": {p: {"zones": {"main_deck": [], "hand": [], "trash": [], "banishment": [], "base": [],
                                       "rune_deck": [], "champion_zone": []},
                             "resources": {"energy": 0, "power": {}}, "points": 0} for p in ("p1", "p2")},
             "objects": {}, "battlefields": {}, "replacement_effects": [],
             "mode": {"id": "duel", "victory_score": 8}, "turn_id": "turn-0"}
    for p in ("p1", "p2"):
        for n in range(4):
            for prefix, ref, zone in (("r", "Fury Rune", "rune_deck"), ("c", "Grunt", "main_deck")):
                state["objects"][f"{p}{prefix}{n}"] = CE.place(cat, ref, owner=p, object_id=f"{p}{prefix}{n}")
                state["players"][p]["zones"][zone].append(f"{p}{prefix}{n}")
    for n in range(arenas):
        state["battlefields"][f"bf{n + 1}"] = {**CE.place_battlefield(cat, "Arena", f"bf{n + 1}"), "controller": controller,
                                               "facedown": {"capacity": 1, "cards": []}}
        if controller:  # a Battlefield is held by a unit there
            state["objects"][f"held{n}"] = CE.place(cat, "Grunt", owner=controller, object_id=f"held{n}")
            state["battlefields"][f"bf{n + 1}"]["objects"].append(f"held{n}")
    state["battlefields"]["bf9"] = {**CE.place_battlefield(cat, "Field", "bf9"), "facedown": {"capacity": 1, "cards": []}}
    order = [turn_player, "p2" if turn_player == "p1" else "p1"]
    timing = fixture(priority=None)
    timing.update({"players": order, "turn_order": order, "phase": "setup", "turns_taken": {"p1": 0, "p2": 0},
                   "turn_player": turn_player})
    return timing, state


def run(cat, timing, state, label, stop, *, until_refused=False):
    """game_loop's procedures - and each player's pass at a point that is a player's - until `stop`."""
    for _ in range(25):
        if stop(timing):
            return timing, state, None
        if RC.next_procedure(timing).get("discretionary_actions_allowed"):
            step = GL.run_action(timing, state, cat, {"kind": "pass_priority", "actor": timing.get("priority")})
        else:
            step = GL.run_procedure(timing, state, cat)
        if not step["committed"]:
            if not until_refused:
                errors.append(f"{label}: {step['label']} refused: {(step['result'] or {}).get('reason_code')} "
                              f"{(step['result'] or {}).get('reason')} {(step['result'] or {}).get('errors')}")
            return timing, state, step
        timing, state = step["next_timing_state"], step["next_effect_state"]
    errors.append(f"{label}: not reached")
    return timing, state, None


def quiet(timing):
    return RC.CLEANUP_TASK not in timing["outstanding_tasks"]


def in_beginning(timing):
    return timing["phase"] == "beginning" and quiet(timing)


def awakened(timing):
    return timing["phase"] == "awaken" and (timing.get("turn_progress") or {}).get("awaken_complete") and quiet(timing)


def begun(cat, taken, label, **how):
    """The turn player's turn begun and Awakened by the engine's own steps, with `taken` turns then recorded."""
    timing, state = environment(cat, **how)
    timing, state, _ = run(cat, timing, state, label, awakened)
    return {**timing, "turns_taken": {**timing["turns_taken"], timing["turn_player"]: taken}}, state


def mine(timing):
    return [i for i in timing["chain"]["items"] if "on-first-beginning" in str(i["id"])]


def points(state):
    return {p: state["players"][p].get("points", 0) for p in ("p1", "p2")}


def noted(timing):
    return [(i["controller"], i.get("noted_player")) for i in mine(timing)]


def main() -> int:
    cat = catalogue()
    # F1, F5
    t, e, _ = run(cat, *environment(cat), "F1", in_beginning)
    if noted(t) != [("p1", "p1")]:
        errors.append(f"F1: the first Beginning Phase scheduled {noted(t)}")
    if "scoring_step" not in t["outstanding_tasks"] or (t.get("turn_progress") or {}).get("scoring_complete"):
        errors.append(f"F5: the Scoring Step is not waiting for the trigger: {t['outstanding_tasks']}")
    waiting = (t, e)
    t, e, _ = run(cat, t, e, "F1", lambda x: not mine(x))
    if points(e) != {"p1": 1, "p2": 0}:
        errors.append(f"F1: resolved, the points are {points(e)}")
    if "scoring_step" not in t["outstanding_tasks"] or (t.get("turn_progress") or {}).get("scoring_complete"):
        errors.append(f"F5: the Scoring Step ran before the trigger resolved: {t['outstanding_tasks']}")
    t, e, _ = run(cat, t, e, "F1", lambda x: x["phase"] == "main" and quiet(x))
    if points(e) != {"p1": 1, "p2": 0} or t["phase"] != "main":
        errors.append(f"F1: at the Main Phase {t['phase']} the points are {points(e)}")
    # F2: p2's first turn, p1 controlling the Battlefield
    t, e = begun(cat, 1, "F2", controller="p1", turn_player="p2")
    t, e, _ = run(cat, t, e, "F2", in_beginning)
    if noted(t) != [("p1", "p2")]:
        errors.append(f"F2: scheduled {noted(t)}")
    t, e, _ = run(cat, t, e, "F2", lambda x: not mine(x))
    if points(e) != {"p1": 0, "p2": 1}:
        errors.append(f"F2: resolved, the points are {points(e)}")
    # F3
    t, e = begun(cat, 2, "F3")
    entered = TC.enter_beginning_phase(t, e)
    if not entered.get("committed") or mine(entered["next_timing_state"]):
        errors.append(f"F3: the second Beginning Phase: {entered.get('reason_code')} {noted(entered.get('next_timing_state') or t)}")
    # F4
    for arenas, refused in ((1, True), (0, False)):
        t, e = begun(cat, 1, "F4", arenas=arenas)
        t.pop("turns_taken")
        entered = TC.enter_beginning_phase(t, e)
        if (entered.get("reason_code") == "first_beginning_phase_unknown") is not refused or bool(entered.get("committed")) is refused:
            errors.append(f"F4: with {arenas} such Battlefields and no turns recorded: {entered.get('reason_code')} "
                          f"{entered.get('reason')}")
    # F6
    t, e, step = run(cat, *environment(cat, arenas=2), "F6", in_beginning, until_refused=True)
    if ((step or {}).get("request") or {}).get("code") != "trigger_order_required":
        errors.append(f"F6: two triggers of one player did not ask their order: {step and step['label']} "
                      f"{step and step.get('request')} {noted(t)}")
    # F7
    t, e = waiting
    forged = copy.deepcopy(t)
    for i in forged["chain"]["items"]:
        i["noted_player"] = "p3"
    if not any("noted_player" in x for x in RC.validate_state(forged)):
        errors.append("F7: a chain item noting a player who is not in the game was accepted")
    bad = RC.schedule_triggered_items(fixture(priority=None), [
        {"trigger_id": "x", "controller": "p1", "source_object": "bf1", "controller_order": 0, "optional_at_finalize": False,
         "effect_program_id": "Arena#first", "noted_player": "p3"}])
    if bad.get("applied") or not any("noted_player" in x for x in bad.get("errors") or []):
        errors.append(f"F7: a descriptor noting no player was not refused by name: {bad.get('reason_code')} {bad.get('errors')}")
    try:
        program = GL.item_program(cat, e, {k: v for k, v in mine(t)[0].items() if k != "noted_player"})
        who = [x.get("player") for x in program["effects"]]
        if set(who) & {"p1", "p2"} or IR.apply_program({k: v for k, v in e.items() if k != "chain_items"}, program).get("committed"):
            errors.append(f"F7: an item noting no player still had a 'that player': {who}")
    except (KeyError, ValueError):
        pass
    # F8
    if ROW.get("scope") != IR.FIRST_BEGINNING_PHASE or ROW.get("optional_at_finalize") is not False:
        errors.append(f"F8: lowered to {json.dumps(ROW, sort_keys=True)}")
    for near in ("At the start of each player's Beginning Phase, draw 1.", "At the start of your first Beginning Phase, draw 1."):
        if CG.compile_clause(near, CG.load_grammar()).get("production_id") == PRODUCTION:
            errors.append(f"F8: {near!r} lowered to it")
    _, sound = environment(cat)
    if IR.validate_state(sound):
        errors.append(f"F8: the state is invalid: {IR.validate_state(sound)}")
    for label, change in (("no scope", lambda r: r.pop("scope")), ("another scope", lambda r: r.update(scope="controller")),
                          ("optional", lambda r: r.update(optional_at_finalize=True))):
        s = copy.deepcopy(sound)
        change(s["battlefields"]["bf1"]["beginning_phase_triggers"][0])
        if not any("beginning_phase_triggers" in x for x in IR.validate_state(s)):
            errors.append(f"F8: a Battlefield trigger with {label} was accepted")
    if errors:
        print("first-beginning-phase checks FAILED:")
        for x in errors:
            print(f"  - {x}")
        return 1
    print("first-beginning-phase checks passed: each player's first Beginning Phase triggers the Battlefield once - its "
          "controller's, or the Turn Player's while uncontrolled - 'that player' is whose Beginning Phase it is, resolved "
          "before the Scoring Step; a later turn triggers nothing; turns not recorded, forged players and a missing 'that "
          "player' refused; lowered (F1-F8)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
