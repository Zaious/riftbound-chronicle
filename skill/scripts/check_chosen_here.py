#!/usr/bin/env python3
"""Regression gate: "When a player chooses a friendly unit here with a spell for the first time each turn, they draw 1."
(package 25: The Dreaming Tree) - a Battlefield's own watch, chosen_here_triggers.

  C1 first     a spell of p1's chooses p1's unit at the Battlefield: one trigger, p1's who controls it (190.6.a), its
               "they" p1 (noted_player); a spell choosing two units there is one; the turn's second choosing is none; each
               player's first is its own, and a new turn counts anew
  C2 they      p2's spell chooses p2's unit there: the trigger is p1's, who controls the Battlefield, and "they" is p2;
               uncontrolled, the Turn Player's (190.6.b), and with no Turn Player known it is refused by name
  C3 not it    an enemy unit there, a unit elsewhere, a unit chosen by an ability, a gear there: no trigger, and none of them
               is the turn's first
  C4 the game  played through play_transaction.play_card: the trigger is on the Chain above the spell, and it carries "they"
  C5 the form  a descriptor with a controller, or with a watch of its own, is refused by the validator
"""
from __future__ import annotations

import copy
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import game_events  # noqa: E402
import watchers as W  # noqa: E402
from check_effect_ir import base_state, program  # noqa: E402
from check_rules_core import fixture  # noqa: E402
from effect_ir import hash_value, object_identity, validate_state  # noqa: E402
from play_transaction import DECLARATION_VERSION, play_card  # noqa: E402
from rules_core import CORE_RULESET, FAQ_AS_OF  # noqa: E402

ROW = {"trigger_id": "tree", "controller_order": 0, "effect_program_id": "tree-draw", "optional_at_finalize": False}
errors: list[str] = []


def fail(label: str, why) -> None:
    errors.append(f"{label}: {why}")


def thing(owner, kind="unit", **extra):
    return {"owner": owner, "controller": owner, "kind": kind, "base_might": 2 if kind == "unit" else 0, "might_modifiers": [],
            "damage": 0, "exhausted": False, **extra}


def board(*, controller="p1"):
    state = base_state()
    state["turn_id"] = "turn-4"
    state["battlefields"]["bf1"] = {"controller": controller, "objects": ["a1", "a2", "e1", "g1"], "contested": True,
                                    "contested_by": "p2" if controller != "p2" else "p1",
                                    "chosen_here_triggers": [copy.deepcopy(ROW)]}
    state["battlefields"]["bf2"] = {"controller": None, "objects": []}
    for oid, owner, kind in (("a1", "p1", "unit"), ("a2", "p1", "unit"), ("e1", "p2", "unit"), ("g1", "p1", "gear"), ("away", "p1", "unit")):
        state["objects"][oid] = thing(owner, kind)
    state["players"]["p1"]["zones"]["base"].append("away")
    return state


def choose(state, objects, *, actor="p1", by="spell", turn=None, turn_player="p1", label="x"):
    """(what the choosing of `objects` schedules, the state after it)."""
    turn = turn or state["turn_id"]
    events = game_events.targeted_events(state, objects, actor=actor, chooser_kind=by, source=None, action_id=f"play:{label}:targets")
    return W.schedule_live(state, events, turn_id=turn, batch_label=f"play:{label}", turn_player=turn_player)


def told(scheduled):
    return [(t["controller"], t.get("noted_player"), t["source_object"]) for t in scheduled]


def main() -> int:
    one = [("p1", "p1", "bf1")]
    # C1
    got, after = choose(board(), ["a1"])
    if told(got) != one:
        fail("C1 first", told(got))
    if told(choose(board(), ["a1", "a2"])[0]) != one:
        fail("C1 two units", told(choose(board(), ["a1", "a2"])[0]))
    again, _ = choose(after, ["a2"], label="y")
    if again:
        fail("C1 second", told(again))
    theirs, _ = choose(after, ["e1"], actor="p2", label="z")
    if told(theirs) != [("p1", "p2", "bf1")]:
        fail("C1 each player's", told(theirs))
    new, _ = choose(after, ["a1"], turn="turn-5", label="w")
    if told(new) != one:
        fail("C1 new turn", told(new))
    if validate_state(after):
        fail("C1", f"the state after is invalid: {validate_state(after)}")
    # C2
    got, _ = choose(board(controller=None), ["e1"], actor="p2", turn_player="p2")
    if told(got) != [("p2", "p2", "bf1")]:
        fail("C2 uncontrolled", told(got))
    got, _ = choose(board(controller=None), ["e1"], actor="p2", turn_player="p1")
    if told(got) != [("p1", "p2", "bf1")]:
        fail("C2 the Turn Player's", told(got))
    try:
        fail("C2 unknown", told(choose(board(controller=None), ["a1"], turn_player=None)[0]))
    except W.WatchUnsupported as why:
        if why.reason_code != "battlefield_trigger_controller_unknown":
            fail("C2 unknown", why.reason_code)
    # C3
    for label, objects, how in (("an enemy unit", ["e1"], {}), ("a unit elsewhere", ["away"], {}), ("an ability", ["a1"], {"by": "ability"}),
                                ("a gear", ["g1"], {}), ("p2 choosing p1's", ["a1"], {"actor": "p2"})):
        got, after = choose(board(), objects, **how)
        if got:
            fail(f"C3 {label}", told(got))
        first, _ = choose(after, ["a1"], label="after")
        if told(first) != one:
            fail(f"C3 {label} then the first", told(first))
    # C4
    state = board()
    state["objects"]["sp"] = thing("p1", "spell")
    state["players"]["p1"]["zones"]["hand"].append("sp")
    body = program("play-sp", {"op": "modify_might", "effect_id": "mm", "amount": 1, "duration": "this_turn", "source": "item-sp",
                               "target": {"decision_ref": "t", "chosen_zone_class": "board", "kind": "unit"}})
    declaration = {"schema_version": DECLARATION_VERSION, "ruleset": {"core": CORE_RULESET, "faq_as_of": FAQ_AS_OF},
                   "play_id": "play-sp", "actor": "p1", "card": "sp", "cost": {"base": {"energy": 0, "power": {}}},
                   "payment_context": {"add_window_closed": True, "confirmed_by": "fixture"}, "effect_program_id": "play-sp",
                   "chain_item": {"id": "item-sp", "object_kind": "spell", "timing": "default"}}
    decisions = {"schema_version": "engine-decisions.v1", "input_hash": hash_value(state), "decisions": [
        {"decision_id": "t", "kind": "target_selection", "stage": "play_declaration", "controller": "p1", "value": ["a1"],
         "selection_identities": {"a1": object_identity(state, "a1") or "a1@0"}}]}
    played = play_card(fixture(), state, declaration, engine_decisions=decisions, effect_program=body)
    items = ((played.get("next_timing_state") or {}).get("chain") or {}).get("items") or []
    if not played.get("committed") or [(i["id"].split("@")[0], i["controller"], i.get("noted_player")) for i in items][-1:] \
            != [("tree", "p1", "p1")] or items[0]["id"] != "item-sp":
        fail("C4 the game", f"{played.get('reason_code')} {played.get('reason')} {[(i['id'], i.get('noted_player')) for i in items]}")
    # C5
    for label, change in (("a controller", {"controller": "p1"}), ("a watch", {"watch": {"kinds": ["targeted"], "scope": "any"}}),
                          ("no program", {"effect_program_id": ""})):
        bad = board()
        bad["battlefields"]["bf1"]["chosen_here_triggers"][0].update(change)
        if not any("chosen_here_triggers" in e for e in validate_state(bad)):
            fail("C5 the form", f"a descriptor with {label} was accepted")
    if errors:
        print("chosen-here checks FAILED:")
        for e in errors:
            print(f"  - {e}")
        return 1
    print("chosen-here checks passed: a player's first choosing of its own unit there by a spell each turn, one trigger, the "
          "Battlefield's controller's or the Turn Player's, its 'they' the chooser; a second, an enemy unit, elsewhere, an "
          "ability, a gear trigger nothing; on the Chain above the spell; a bad descriptor refused (C1-C5)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
