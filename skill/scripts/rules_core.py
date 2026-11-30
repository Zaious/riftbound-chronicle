#!/usr/bin/env python3
"""Chronicle-owned Riftbound timing and permission kernel.

This module deliberately implements a bounded rules layer, not a complete card
simulator.  It derives the four turn states, the next HOT/FEPR procedure, and
whether a proposed timing action is permitted by the supplied public state.
Official rules and scoped FAQs remain the authority; disagreements are kernel
conformance failures, never rule overrides.
"""

from __future__ import annotations

import argparse
import state_copy
import hashlib
import json
import sys
from pathlib import Path
from typing import Any


SCHEMA_VERSION = "riftbound-rules-core-state.v1"
# (the same three as effect_ir) 2026-10-14 package 12 (GPT's review, point 1): `ruleset.core` names the Core Rules whose BEHAVIOUR this engine
# executes - 2026-10-09, in effect 2026-10-16 - and nothing else. A state, program or decision labelled with another
# Core is refused, so an older label never runs the newer behaviour (check_semantics_version.py). The rule locators the
# engine cites are numbered by the 2026-10-09 document since C3 (by 2026-07-16 before): RULE_NUMBERING, its own field
# wherever locators reach a consumer (engine_check.rule_numbering, the capability manifest), never inside `ruleset`.
CORE_RULESET = "2026-10-09"
CORE_EFFECTIVE = "2026-10-16"
RULE_NUMBERING = "2026-10-09"
FAQ_AS_OF = "2026-08-14"

TIMINGS = {"default", "action", "reaction", "triggered"}
OBJECT_KINDS = {"spell", "unit", "gear", "ability"}
ITEM_STATUSES = {"pending", "finalized"}
ABILITY_KINDS = {"standard", "add", None}
CHAIN_ORIGINS = {"played_card", "activated_ability", "triggered_ability", "add_ability", None}
# ADR-0008 §1: the Combat record's progress. Staged and open are C-26; the
# later steps are named so the record can carry them without a schema change.
COMBAT_STATUSES = {"staged", "open", "showdown_closed", "damage_assigned", "damage_dealt", "cleanup_done", "result_determined", "control_resolved", "closed"}
# Statuses in which the Combat's own steps are the next required procedure and
# no discretionary play is available while the chain is empty (467–468).
COMBAT_STEP_PENDING = {"showdown_closed", "damage_assigned", "damage_dealt", "cleanup_done", "result_determined", "control_resolved"}
# ADR-0010 §3: the game's end. Derived reasons are written by the engine only;
# declared reasons are recorded from the caller and never derived.
DERIVED_TERMINAL_REASONS = {"victory_score", "burn_out_victory", "effect_victory"}
DECLARED_TERMINAL_REASONS = {"concession", "external"}
TERMINAL_REASONS = DERIVED_TERMINAL_REASONS | DECLARED_TERMINAL_REASONS
TERMINAL_EVENT_KIND = "terminal_event"
# ADR-0010 §1: the turn's phases (Core 315–317). setup is the state before the
# first turn; the Start of Turn phases allow no discretionary action.
PHASES = ("setup", "awaken", "beginning", "channel", "draw", "main", "ending")
START_OF_TURN_PHASES = {"awaken", "beginning", "channel", "draw"}
CLEANUP_TASK = "cleanup"
TURN_PROGRESS_FLAGS = {"awaken_complete", "beginning_entered", "scoring_complete", "channel_complete", "draw_complete", "main_entered"}

RULES = {
    "four_states": ["Core 308–310"],
    "priority": ["Core 312"],
    "focus": ["Core 313"],
    "cleanup_lock": ["Core 320–321"],
    "chain_exists": ["Core 328–331"],
    "hot_fepr": ["Core 333–340"],
    "showdown": ["Core 341–348"],
    "timing_check": ["Core 358.4"],
    "action": ["Core 806"],
    "reaction": ["Core 807"],
    # 2026-10-15 package 13 (C2, GPT ruling 6): the Turn Player indicates the turn is ending - the Main Phase ends
    "end_main_phase": ["Core 305", "Core 316.9", "Core 316.9.a", "Core 316.9.b"],
}

# Executable entry points are deliberately declared separately from RULES.
# RULES is a topic/locator dictionary used while producing explanations; a
# topic such as ``showdown`` is not evidence that the complete Showdown
# procedure is implemented. The capability manifest must only advertise
# callable, bounded procedures and the locators those implementations use.
RULES_COUNTER = ["Core 426.1", "Core 426.1.a", "Core 426.1.b", "Core 426.1.c"]

SUPPORTED_PROCEDURES = {
    "remove_chain_item": RULES_COUNTER,
    "next_procedure": [
        "Core 310.1.a", "Core 312.2.a", "Core 316", "Core 333–340",
        "Core 338–339", "Core 339.1", "Core 340.1–340.4", "Core 341–348",
    ],
    "derive_permissions": [
        "Core 308.1.a", "Core 309.1.a", "Core 310.1.a", "Core 312",
        "Core 312.2.a", "Core 313", "Core 316", "Core 338–339",
        "Core 347", "Core 358.4", "Core 806–807",
    ],
    "validate_timing": [
        "Core 308.1.a", "Core 309.1.a", "Core 310.1.a", "Core 312",
        "Core 312.2.a", "Core 313", "Core 313.1", "Core 316",
        "Core 320–321", "Core 333–340", "Core 338.1.a", "Core 338.1.b",
        "Core 339", "Core 341–348", "Core 347.1", "Core 347.2",
        "Core 358.4", "Core 806–807", "Core 807",
        "Core 144.1–144.1.c",
    ],
    "finalize_oldest_pending": [
        "Core 337.1–337.4", "Core 383.3.a–383.3.a.3", "Core 430.2.a",
    ],
    "add_pending_item": ["Core 328–330", "Core 334–337", "Core 358.4"],
    "pass_priority": ["Core 338.1.b", "Core 339"],
    "pass_focus": ["Core 347.2–347.2.b", "Core 348–348.2", "Core 467.2"],
    "complete_resolution": [
        "Core 337.2", "Core 339.1", "Core 340", "Core 346", "Core 430.2.a",
    ],
    "schedule_triggered_items": [
        "Core 383.3", "Core 383.3.c–383.3.d.1", "Core 429.1.a.1.b",
    ],
    # 2026-09-28 (package 6): the cards an effect's resolution played (Core 420.3), each put on the
    # Chain, Pending, by the play's step 1 (354, 354.2) whatever the state and Priority -
    # a Limited Action, taken when instructed (420.3.a, 312.1.b.1, 411.2.b)
    "add_limited_play_items": [
        "Core 354", "Core 354.2", "Core 354.3", "Core 420.3", "Core 420.3.a", "Core 312.1.b.1",
    ],
}


def state_hash(state: dict[str, Any]) -> str:
    encoded = json.dumps(state, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def _result(state: dict[str, Any], **values: Any) -> dict[str, Any]:
    return {
        "schema_version": "riftbound-rules-core-result.v1",
        "ruleset": {"core": CORE_RULESET, "faq_as_of": FAQ_AS_OF},
        "state_label": state_label(state),
        "input_state_hash": state_hash(state),
        **values,
    }


def summarize_result(result: dict[str, Any]) -> dict[str, Any]:
    if result.get("valid") is not True:
        outcome = "unsupported"
    elif result.get("legal") is True:
        outcome = "supported_legal_timing"
    elif result.get("legal") is False:
        outcome = "supported_illegal_timing"
    else:
        outcome = "supported_procedure"
    digest = hashlib.sha256(
        json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {
        "core_version": SCHEMA_VERSION,
        "coverage": "timing_permission_v1",
        "ruleset": result.get("ruleset", {"core": CORE_RULESET, "faq_as_of": FAQ_AS_OF}),
        "input_state_hash": result.get("input_state_hash", ""),
        "state_label": result.get("state_label", "unknown"),
        "outcome": outcome,
        "reason_code": result.get("reason_code", result.get("procedure", "ok")),
        "rule_locators": result.get("rule_locators", []),
        "result_hash": f"sha256:{digest}",
    }


TERMINAL_LOCATORS = {"victory_score": ["Core 194.2", "Core 194.2.a", "Core 196", "Core 323.1", "Core 474"],
                     "burn_out_victory": ["Core 432.3.c", "Core 432.3.c.1", "Core 196"],
                     "effect_victory": ["Core 195", "Core 196"],
                     "concession": ["Core 196"], "external": ["Core 196"]}


def terminal_record(effect_state: dict[str, Any], reason: str, winner: str | None, *, derived: bool, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """ADR-0010 §3: the frozen record — who won, why, with what points, on which turn."""
    record = {"status": "ended", "reason": reason, "winner": winner,
              "final_points": {p: int(player.get("points", 0)) for p, player in effect_state["players"].items()},
              "turn_id": effect_state.get("turn_id", "turn-0"), "derived": derived, "rule_locators": list(TERMINAL_LOCATORS[reason])}
    if extra:
        record.update(extra)
    return record


def terminal_event(reason: str, winner: str, *, immediate: bool, source: str) -> dict[str, Any]:
    """ADR-0010 §2: the typed event a Draw emits when 432.3.c ends the game; the
    effect IR never writes the timing state itself."""
    if reason not in DERIVED_TERMINAL_REASONS:
        raise ValueError(f"a terminal_event carries a derived reason, not {reason!r}")
    return {"kind": TERMINAL_EVENT_KIND, "reason": reason, "winner": winner, "immediate": immediate, "source": source, "rule_locators": list(TERMINAL_LOCATORS[reason])}


def apply_terminal_event(timing_state: dict[str, Any], effect_state: dict[str, Any], event: dict[str, Any]) -> dict[str, Any]:
    """Write one terminal_event into a copy of the timing state. Callers commit
    it together with the effect state that produced the event."""
    if not isinstance(event, dict) or event.get("kind") != TERMINAL_EVENT_KIND or event.get("reason") not in DERIVED_TERMINAL_REASONS or event.get("winner") not in timing_state["players"]:
        raise ValueError("terminal_event must carry a derived reason and a winning player")
    if is_terminal(timing_state):
        raise ValueError("the game already ended")
    next_timing = state_copy.deepcopy(timing_state)
    next_timing["terminal"] = terminal_record(effect_state, event["reason"], event["winner"], derived=True,
                                              extra={"immediate": bool(event.get("immediate")), "source": event.get("source")})
    return next_timing


def is_terminal(state: dict[str, Any]) -> bool:
    terminal = state.get("terminal") if isinstance(state, dict) else None
    return isinstance(terminal, dict) and terminal.get("status") == "ended"


def _game_over(state: dict[str, Any]) -> dict[str, Any]:
    """The shared refusal after the game ended (Core 196): the snapshot is frozen."""
    terminal = state["terminal"]
    return _result(state, valid=True, applied=False, legal=False, reason_code="game_over",
                   explanation=f"the game ended ({terminal['reason']}); no procedure runs on a frozen snapshot",
                   terminal=state_copy.deepcopy(terminal), rule_locators=["Core 196"])


def _next_player(state: dict[str, Any], player: str) -> str:
    order = state["turn_order"]
    return order[(order.index(player) + 1) % len(order)]


def _open_after_empty_chain(state: dict[str, Any], origin: str | None) -> dict[str, Any]:
    state["chain"]["initiated_by"] = None
    state["chain"]["consecutive_passes"] = []
    if state["showdown"]["active"]:
        focus = state["showdown"]["focus"]
        if origin not in {"triggered_ability", "add_ability"}:
            focus = _next_player(state, focus)
            state["showdown"]["focus"] = focus
        state["priority"] = focus
    else:
        state["showdown"]["focus"] = None
        state["priority"] = state["turn_player"] if state.get("phase") == "main" else None
    return state


TRIGGER_EVENT_FIELDS = ("event_id", "kind", "object", "identity")


def noted_location_errors(value: Any) -> list[str]:
    """2026-10-12 (package 11, Kog'Maw - Caustic): where a death trigger's source was as its abilities were noted, before
    it moved (Core 808.1.d.3) - a Battlefield, or a player's Base."""
    if isinstance(value, dict) and value.get("kind") == "battlefield" and set(value) == {"kind", "battlefield"} \
            and isinstance(value["battlefield"], str) and value["battlefield"]:
        return []
    if isinstance(value, dict) and value.get("kind") == "base" and set(value) == {"kind", "player"} \
            and isinstance(value["player"], str) and value["player"]:
        return []
    return ["noted_location must be {kind: battlefield, battlefield} or {kind: base, player}, each a non-empty string"]


def trigger_event_errors(value: Any) -> list[str]:
    """2026-09-28: a triggered item's `trigger_event` - the event that met its condition, the
    object it is about and that object's identity then - is exactly four non-empty strings."""
    if isinstance(value, dict) and value.get("kind") == "played_group":
        # set 2 package A2 (Arise!): the tokens a repeated play made - {event_id, kind, objects, identities}, the objects
        # distinct ids (none is an empty group) and each identity the one it entered with
        objects, identities = value.get("objects"), value.get("identities")
        if set(value) != {"event_id", "kind", "objects", "identities"} or not isinstance(value.get("event_id"), str) \
                or not value["event_id"] or not isinstance(objects, list) or len(set(objects)) != len(objects) \
                or any(not isinstance(o, str) or not o for o in objects) or not isinstance(identities, dict) \
                or set(identities) != set(objects) or any(not isinstance(v, str) or not v for v in identities.values()):
            return ["trigger_event played_group must be {event_id, kind, objects, identities}"]
        return []
    if not isinstance(value, dict) or set(value) != set(TRIGGER_EVENT_FIELDS) \
            or any(not isinstance(value[k], str) or not value[k] for k in TRIGGER_EVENT_FIELDS):
        return ["trigger_event must be {event_id, kind, object, identity}, each a non-empty string"]
    return []


def validate_state(state: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if state.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version must be {SCHEMA_VERSION}")
    if state.get("ruleset") != {"core": CORE_RULESET, "faq_as_of": FAQ_AS_OF}:
        errors.append("ruleset must match this v1 kernel baseline")
    players = state.get("players")
    if not isinstance(players, list) or len(players) < 2 or len(players) != len(set(players)):
        errors.append("players must contain at least two unique player ids")
        players = []
    turn_order = state.get("turn_order")
    if not isinstance(turn_order, list) or set(turn_order) != set(players):
        errors.append("turn_order must contain every player exactly once")
    if state.get("turn_player") not in players:
        errors.append("turn_player must be a player id")
    priority = state.get("priority")
    if priority is not None and priority not in players:
        errors.append("priority must be null or a player id")
    if state.get("phase") not in PHASES:
        errors.append(f"phase must be one of {list(PHASES)}")
    # package 15: the players whose Mulligan is still to come, in Turn Order (Core 117) - Setup only
    pending_mulligans = state.get("mulligans_pending")
    if pending_mulligans is not None:
        if not isinstance(pending_mulligans, list) or len(set(pending_mulligans)) != len(pending_mulligans) \
                or any(p not in players for p in pending_mulligans):
            errors.append("mulligans_pending must be a list of distinct player ids")
        elif pending_mulligans and state.get("phase") != "setup":
            errors.append("mulligans_pending is Setup's: the first turn begins after every Mulligan (Core 118)")
    # ADR-0010 §1, §6: typed Start of Turn progress and the per-player turn count.
    progress = state.get("turn_progress")
    if progress is not None:
        if not isinstance(progress, dict) or set(progress) - TURN_PROGRESS_FLAGS - {"turn_id", "first_turn"} or any(not isinstance(progress[k], bool) for k in progress if k in TURN_PROGRESS_FLAGS):
            errors.append(f"turn_progress carries boolean flags among {sorted(TURN_PROGRESS_FLAGS)} plus turn_id and first_turn")
        else:
            if "turn_id" in progress and (not isinstance(progress["turn_id"], str) or not progress["turn_id"]):
                errors.append("turn_progress.turn_id must be a non-empty string")
            first = progress.get("first_turn")
            if first is not None and (not isinstance(first, dict) or set(first) != {"extra_channel", "skip_draw", "source"} or not isinstance(first["extra_channel"], bool) or not isinstance(first["skip_draw"], bool) or not isinstance(first["source"], str)):
                errors.append("turn_progress.first_turn must be {extra_channel: bool, skip_draw: bool, source: str}")
    taken = state.get("turns_taken")
    if taken is not None and (not isinstance(taken, dict) or set(taken) != set(players) or any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in taken.values())):
        errors.append("turns_taken must map every player to a non-negative integer")

    showdown = state.get("showdown")
    if not isinstance(showdown, dict) or not isinstance(showdown.get("active"), bool):
        errors.append("showdown.active must be boolean")
        showdown = {"active": False, "focus": None}
    focus = showdown.get("focus")
    if showdown.get("active") and focus not in players:
        errors.append("an active showdown must name a focus player")
    if not showdown.get("active") and focus is not None:
        errors.append("a neutral state cannot retain focus")
    if "battlefield" in showdown and showdown["battlefield"] is not None and (not isinstance(showdown["battlefield"], str) or not showdown["battlefield"]):
        errors.append("showdown.battlefield must be a battlefield id when supplied")
    if not showdown.get("active") and showdown.get("battlefield") is not None:
        errors.append("a neutral state has no showdown battlefield")
    focus_passes = showdown.get("focus_passes", [])
    if not isinstance(focus_passes, list) or any(p not in players for p in focus_passes) or len(focus_passes) != len(set(focus_passes)):
        errors.append("showdown.focus_passes must list distinct players")
    elif focus_passes and not showdown.get("active"):
        errors.append("a neutral state has no focus passes")
    # ADR-0009 §4: a Non-Combat Showdown every player passed is closing; control
    # resolution is its next required procedure.
    if "closing" in showdown and (not isinstance(showdown["closing"], bool) or (showdown["closing"] and (not showdown.get("active") or showdown.get("kind") != "non_combat"))):
        errors.append("showdown.closing is only true on an active Non-Combat Showdown")
    # ADR-0009 §3: the staged Non-Combat Showdowns, a set rebuilt by stage_showdown.
    staged = state.get("staged_showdowns", [])
    if not isinstance(staged, list) or any(not isinstance(s, dict) or set(s) != {"battlefield", "battlefield_identity", "contested_by"} or not isinstance(s["battlefield"], str) or not s["battlefield"]
                                           or not isinstance(s["battlefield_identity"], str) or "@" not in s["battlefield_identity"] or s["contested_by"] not in players for s in staged):
        errors.append("staged_showdowns must list {battlefield, battlefield_identity, contested_by} entries")
    elif len({s["battlefield"] for s in staged}) != len(staged):
        errors.append("staged_showdowns lists each battlefield at most once")
    # ADR-0008 §1: one optional Combat record. Absence means no Combat is
    # staged or open; a present record must be complete and self-consistent.
    combat = state.get("combat")
    if combat is not None:
        if not isinstance(combat, dict) or {"combat_id", "battlefield", "battlefield_identity", "status", "attacker", "defender", "participants", "triggered_identities"} - set(combat):
            errors.append("combat must carry combat_id, battlefield, battlefield_identity, status, attacker, defender, participants, triggered_identities")
        else:
            if not isinstance(combat["combat_id"], str) or not combat["combat_id"] or not isinstance(combat["battlefield"], str) or not combat["battlefield"]:
                errors.append("combat.combat_id and combat.battlefield must be non-empty strings")
            if not isinstance(combat["battlefield_identity"], str) or "@" not in combat["battlefield_identity"]:
                errors.append("combat.battlefield_identity must be an identity token")
            if combat["status"] not in COMBAT_STATUSES:
                errors.append(f"combat.status must be one of {sorted(COMBAT_STATUSES)}")
            participants = combat["participants"]
            if not isinstance(participants, list) or len(participants) != 2 or len(set(participants)) != 2 or any(p not in players for p in participants):
                errors.append("combat.participants must name exactly two distinct players (Core 464)")
            if combat["status"] == "staged":
                if combat["attacker"] is not None or combat["defender"] is not None:
                    errors.append("a staged combat has no attacker or defender yet (466.2.c)")
            else:
                if combat["attacker"] not in players or combat["defender"] not in players or combat["attacker"] == combat["defender"]:
                    errors.append("an open combat names distinct attacker and defender players (466.2.c.1–466.2.c.2)")
                elif isinstance(participants, list) and sorted(participants) != sorted([combat["attacker"], combat["defender"]]):
                    errors.append("combat.participants must be the attacker and the defender")
                if combat["status"] != "closed" and not (showdown.get("active") and showdown.get("kind") == "combat" and showdown.get("battlefield") == combat["battlefield"]):
                    errors.append("a Combat in progress is a Combat Showdown at its Battlefield (466.2)")
            identities = combat["triggered_identities"]
            if not isinstance(identities, dict) or set(identities) != {"attacker", "defender"} or any(
                    not isinstance(ids, list) or any(not isinstance(i, str) or "@" not in i for i in ids) or len(ids) != len(set(ids)) for ids in identities.values()):
                errors.append("combat.triggered_identities must map attacker and defender to unique identity tokens")
            if "sync_count" in combat and (not isinstance(combat["sync_count"], int) or combat["sync_count"] < 0):
                errors.append("combat.sync_count must be a non-negative integer")
            if "control" in combat and (not isinstance(combat["control"], dict) or combat.get("status") not in {"control_resolved"}):
                errors.append("combat.control is written by control resolution on a control_resolved combat")
            if "restaged_from" in combat and (not isinstance(combat["restaged_from"], str) or not combat["restaged_from"]):
                errors.append("combat.restaged_from must name the closed Combat")
            if "assignment_snapshot" in combat and (not isinstance(combat["assignment_snapshot"], dict) or set(combat["assignment_snapshot"]) != {"effect_state_hash", "receipts_hash"}):
                errors.append("combat.assignment_snapshot must carry effect_state_hash and receipts_hash")
            fired = combat.get("battlefield_triggered", [])
            if not isinstance(fired, list) or any(role not in {"attacker", "defender"} for role in fired) or len(fired) != len(set(fired)):
                errors.append("combat.battlefield_triggered must list attacker/defender at most once each")
            assignments = combat.get("assignments")
            if assignments is not None:
                if not isinstance(assignments, dict) or set(assignments) != {"attacker", "defender"} or any(not isinstance(a, dict) or {"available", "entries"} - set(a) for a in assignments.values()):
                    errors.append("combat.assignments must carry attacker and defender receipts with available and entries")
            elif combat["status"] in {"damage_assigned"}:
                errors.append("a damage_assigned combat carries its assignment receipts")
            for field, statuses in (("damage_dealt", {"damage_dealt", "cleanup_done", "result_determined", "control_resolved"}), ("cleanup", {"cleanup_done", "result_determined", "control_resolved"}), ("result", {"result_determined", "control_resolved"})):
                if field in combat and not isinstance(combat[field], dict):
                    errors.append(f"combat.{field} must be an object")
                if combat["status"] in statuses and field not in combat and not (field == "damage_dealt" and combat.get("damage_step_skipped")):
                    errors.append(f"a {combat['status']} combat carries combat.{field}")

    tasks = state.get("outstanding_tasks")
    if not isinstance(tasks, list) or not all(isinstance(item, str) and item for item in tasks):
        errors.append("outstanding_tasks must be a list of non-empty strings")

    # ADR-0010 §3: the terminal record. A frozen snapshot keeps everything
    # else as it was, so nothing below is relaxed by it.
    terminal = state.get("terminal")
    if terminal is not None:
        required = {"status", "reason", "winner", "final_points", "turn_id", "derived", "rule_locators"}
        if not isinstance(terminal, dict) or required - set(terminal) or set(terminal) - required - {"immediate", "source", "declared_by", "note"}:
            errors.append("terminal must carry status, reason, winner, final_points, turn_id, derived, rule_locators")
        else:
            if terminal["status"] != "ended" or terminal["reason"] not in TERMINAL_REASONS:
                errors.append(f"terminal.status must be ended with a reason in {sorted(TERMINAL_REASONS)}")
            elif terminal["derived"] is not (terminal["reason"] in DERIVED_TERMINAL_REASONS):
                errors.append("terminal.derived is true exactly for the engine-derived reasons")
            if terminal["winner"] is None:
                if terminal["reason"] != "external":
                    errors.append("only an external ending has no winner")
            elif terminal["winner"] not in players:
                errors.append("terminal.winner must be a player id")
            if not isinstance(terminal["final_points"], dict) or set(terminal["final_points"]) != set(players) or any(not isinstance(v, int) or isinstance(v, bool) or v < 0 for v in terminal["final_points"].values()):
                errors.append("terminal.final_points must map every player to a non-negative integer")
            if not isinstance(terminal["turn_id"], str) or not terminal["turn_id"] or not isinstance(terminal["rule_locators"], list):
                errors.append("terminal.turn_id must be a string and rule_locators a list")

    chain = state.get("chain")
    if not isinstance(chain, dict) or not isinstance(chain.get("items"), list):
        errors.append("chain.items must be a list")
        return errors
    if chain.get("initiated_by") not in CHAIN_ORIGINS:
        errors.append("chain.initiated_by is invalid")
    seen: set[str] = set()
    for index, item in enumerate(chain["items"]):
        label = f"chain.items[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{label} must be an object")
            continue
        item_id = item.get("id")
        if not isinstance(item_id, str) or not item_id:
            errors.append(f"{label}.id must be non-empty")
        elif item_id in seen:
            errors.append(f"{label}.id is duplicated")
        else:
            seen.add(item_id)
        if item.get("controller") not in players:
            errors.append(f"{label}.controller must be a player id")
        if item.get("object_kind") not in OBJECT_KINDS:
            errors.append(f"{label}.object_kind is invalid")
        if item.get("timing") not in TIMINGS:
            errors.append(f"{label}.timing is invalid")
        if item.get("status") not in ITEM_STATUSES:
            errors.append(f"{label}.status is invalid")
        if item.get("ability_kind") not in ABILITY_KINDS:
            errors.append(f"{label}.ability_kind is invalid")
        if "limited_play" in item and (item["limited_play"] is not True or item.get("object_kind") not in {"unit", "gear", "spell"}
                                       or item.get("timing") != "default"):
            # 2026-09-28 (package 6, Core 420.3): a card an effect's resolution is playing
            errors.append(f"{label}.limited_play marks a card an effect plays (true, a unit, gear or spell, default timing)")
        if "limited_play_steps" in item and (item["limited_play_steps"] != "taken" or item.get("limited_play") is not True):
            errors.append(f"{label}.limited_play_steps is 'taken', on a limited play whose steps 2 to 5 the play transaction took")
        if item.get("timing") == "triggered":
            if not isinstance(item.get("source_object"), str) or not item.get("source_object"):
                errors.append(f"{label}.source_object is required for triggered items")
            if not isinstance(item.get("effect_program_id"), str) or not item.get("effect_program_id"):
                errors.append(f"{label}.effect_program_id is required for triggered items")
            if not isinstance(item.get("optional_at_finalize"), bool):
                errors.append(f"{label}.optional_at_finalize is required for triggered items")
            if "effect_program_hash" in item and not (isinstance(item["effect_program_hash"], str) and item["effect_program_hash"].startswith("sha256:")):
                errors.append(f"{label}.effect_program_hash must be a sha256 content hash")
            if "source_identity" in item and not (isinstance(item["source_identity"], str) and item["source_identity"]):
                errors.append(f"{label}.source_identity must be a non-empty identity token")
            if "trigger_event" in item and trigger_event_errors(item["trigger_event"]):
                errors.append(f"{label}.trigger_event must be {{event_id, kind, object, identity}} strings")
            if "noted_location" in item and noted_location_errors(item["noted_location"]):
                errors.append(f"{label}.{noted_location_errors(item['noted_location'])[0]}")
            if "noted_excess" in item and not (isinstance(item["noted_excess"], int) and not isinstance(item["noted_excess"], bool)
                                               and item["noted_excess"] >= 0):
                errors.append(f"{label}.noted_excess must be a non-negative integer")
            if "noted_player" in item and item["noted_player"] not in players:
                errors.append(f"{label}.noted_player must be a player")
            if "facedown_battlefield" in item and not (isinstance(item["facedown_battlefield"], str) and item["facedown_battlefield"]):
                errors.append(f"{label}.facedown_battlefield must be a battlefield id")
            # GPT 2026-09-29 (Core 355.4): a Move destination chosen at finalization is recorded with the targets
            if "finalized_targets" in item and not (isinstance(item["finalized_targets"], list) and all(isinstance(e, dict) and e.get("stage") == "trigger_finalization" and e.get("kind") in ("target_selection", "location_selection",
                                                                     # set 2 package A2 (Aphelios - Exalted): a triggered
                                                                     # ability's mode, chosen as it is finalized (403.2)
                                                                     "mode_selection") for e in item["finalized_targets"])):
                errors.append(f"{label}.finalized_targets must be trigger_finalization target selections and Move destinations")
            if "finalized_targets" in item and item.get("status") != "finalized":
                errors.append(f"{label}.finalized_targets on an item that is not finalized")
            if "trigger_cost_receipt" in item:
                # 2026-09-27: the base cost paid as the ability was finalized (Core 383.3.b.1)
                from cost_receipt import validate_cost_receipt
                paid = item["trigger_cost_receipt"]
                if item.get("status") != "finalized":
                    errors.append(f"{label}.trigger_cost_receipt on an item that is not finalized")
                elif (not isinstance(paid, dict) or set(paid) != {"cost_hash", "receipt"}
                      or not (isinstance(paid.get("cost_hash"), str) and paid["cost_hash"].startswith("sha256:"))
                      or validate_cost_receipt(paid.get("receipt")) or paid["receipt"].get("paid") is not True):
                    errors.append(f"{label}.trigger_cost_receipt must be {{cost_hash, receipt}} with a valid, paid receipt")
            if item.get("trigger_kind") not in {"triggered", "self_death", "reflexive"}:
                errors.append(f"{label}.trigger_kind is invalid")
            if not isinstance(item.get("batch_sequence"), int) or item.get("batch_sequence", -1) < 0:
                errors.append(f"{label}.batch_sequence is invalid")
            if not isinstance(item.get("batch_id"), str) or not item.get("batch_id"):
                errors.append(f"{label}.batch_id is invalid")
    passes = chain.get("consecutive_passes", [])
    if not isinstance(passes, list) or any(player not in players for player in passes):
        errors.append("chain.consecutive_passes must contain only player ids")
    elif len(passes) != len(set(passes)) or len(passes) > len(players):
        errors.append("chain.consecutive_passes cannot duplicate or exceed players")
    if showdown.get("active") and not chain["items"] and not tasks and focus in players and priority != focus:
        errors.append("Showdown Open without Outstanding Tasks must give Priority to the Focus holder")
    return errors


def state_label(state: dict[str, Any]) -> str:
    showdown = bool(state.get("showdown", {}).get("active"))
    closed = bool(state.get("chain", {}).get("items"))
    return f"{'showdown' if showdown else 'neutral'}_{'closed' if closed else 'open'}"


def next_procedure(state: dict[str, Any]) -> dict[str, Any]:
    errors = validate_state(state)
    if errors:
        return _result(state, valid=False, errors=errors)
    tasks = state["outstanding_tasks"]
    items = state["chain"]["items"]
    pending = [item for item in items if item["status"] == "pending"]
    if is_terminal(state):
        return _result(
            state,
            valid=True,
            procedure="game_over",
            subject=state["terminal"]["winner"],
            terminal_reason=state["terminal"]["reason"],
            discretionary_actions_allowed=False,
            rule_locators=["Core 196"],
        )
    # ADR-0010 §8 / Core 315.2: the Scoring Step is outstanding from the
    # Beginning Phase's entry but follows the Beginning Step's game effects;
    # while that chain resolves, the task waits rather than blocking it.
    if tasks == ["scoring_step"] and items:
        tasks = []
    if tasks:
        return _result(
            state,
            valid=True,
            procedure="handle_outstanding_tasks",
            subject=tasks[0],
            discretionary_actions_allowed=False,
            rule_locators=RULES["hot_fepr"],
        )
    if pending:
        return _result(
            state,
            valid=True,
            procedure="finalize_oldest_pending",
            subject=pending[0]["id"],
            discretionary_actions_allowed=False,
            rule_locators=RULES["hot_fepr"],
        )
    if items:
        passes = state["chain"].get("consecutive_passes", [])
        if len(passes) >= len(state["players"]):
            return _result(
                state,
                valid=True,
                procedure="resolve_newest_finalized",
                subject=items[-1]["id"],
                discretionary_actions_allowed=False,
                rule_locators=["Core 339.1", "Core 340.1–340.4"],
            )
        return _result(
            state,
            valid=True,
            procedure="execute_or_pass_priority",
            subject=state["priority"],
            discretionary_actions_allowed=True,
            rule_locators=["Core 338–339"],
        )
    combat = state.get("combat")
    if state.get("phase") == "setup" and state.get("mulligans_pending"):
        # 2026-10-18 package 15 (C2): Setup's Mulligan - in Turn Order each player may set aside up to two cards of
        # their hand, draw as many, and recycle those set aside (Core 117); play begins after (118)
        return _result(
            state,
            valid=True,
            procedure="setup_mulligan",
            subject=state["mulligans_pending"][0],
            discretionary_actions_allowed=False,
            rule_locators=["Core 117", "Core 117.1", "Core 117.2", "Core 117.3"],
        )
    if state.get("phase") in START_OF_TURN_PHASES or state.get("phase") == "setup":
        # ADR-0010 §1: during the Start of Turn (315) the next required
        # procedure is the phase's own step; no one plays.
        progress = state.get("turn_progress") or {}
        return _result(
            state,
            valid=True,
            procedure="turn_start_step_pending" if state.get("phase") != "setup" else "begin_turn_pending",
            subject=state.get("phase"),
            turn_progress=state_copy.deepcopy(progress),
            discretionary_actions_allowed=False,
            rule_locators=["Core 315", "Core 316.1", "Core 316.5.a"],
        )
    if state.get("staged_showdowns") and not state["showdown"]["active"]:
        # 323.11 precedes 323.12 in the same Cleanup. Once one or more
        # Non-Combat Showdowns are staged, the Turn Player must open one
        # before any discretionary action or staged Combat can proceed.
        return _result(
            state,
            valid=True,
            procedure="open_showdown_pending",
            subject=[entry["battlefield"] for entry in state["staged_showdowns"]],
            discretionary_actions_allowed=False,
            rule_locators=["Core 323.11", "Core 323.12"],
        )
    if state["showdown"].get("active") and state["showdown"].get("closing"):
        return _result(
            state,
            valid=True,
            procedure="control_resolution_pending",
            subject=state["showdown"].get("battlefield"),
            discretionary_actions_allowed=False,
            rule_locators=["Core 348.2", "Core 348.2.a"],
        )
    if combat is not None and combat.get("status") == "staged" and not state["showdown"]["active"]:
        # 323.12 / 468.3.d.1: a staged Combat opens in this Cleanup; no
        # discretionary action comes first.
        return _result(
            state,
            valid=True,
            procedure="open_combat_pending",
            subject=combat["combat_id"],
            combat_status="staged",
            discretionary_actions_allowed=False,
            rule_locators=["Core 323.12", "Core 462", "Core 468.3.d.1"],
        )
    if state["showdown"]["active"] and combat is not None and combat.get("status") in COMBAT_STEP_PENDING:
        # 467–468: after the Combat Showdown closed, the Combat's own steps are
        # the next required procedure; no one plays until the chain the steps
        # raise has been resolved and the Combat closes.
        return _result(
            state,
            valid=True,
            procedure="combat_step_pending",
            subject=combat["combat_id"],
            combat_status=combat["status"],
            discretionary_actions_allowed=False,
            rule_locators=["Core 348.1", "Core 467", "Core 468"],
        )
    if state["showdown"]["active"]:
        return _result(
            state,
            valid=True,
            procedure="showdown_focus_window",
            subject=state["showdown"]["focus"],
            discretionary_actions_allowed=True,
            rule_locators=RULES["showdown"],
        )
    return _result(
        state,
        valid=True,
        procedure="neutral_turn_window",
        subject=state["turn_player"],
        discretionary_actions_allowed=state.get("phase") == "main",
        rule_locators=["Core 310.1.a", "Core 312.2.a", "Core 316"],
    )


def derive_permissions(state: dict[str, Any]) -> dict[str, Any]:
    errors = validate_state(state)
    if errors:
        return _result(state, valid=False, errors=errors)
    procedure = next_procedure(state)
    permissions = {
        player: {"play_timings": [], "activate_timings": [], "may_pass_priority": False, "may_pass_focus": False}
        for player in state["players"]
    }
    if not procedure.get("discretionary_actions_allowed"):
        return _result(
            state,
            valid=True,
            procedure=procedure["procedure"],
            permissions=permissions,
            rule_locators=procedure.get("rule_locators", []),
        )
    label = state_label(state)
    actor = state["priority"]
    if actor not in permissions:
        return _result(state, valid=True, procedure=procedure["procedure"], permissions=permissions, rule_locators=RULES["priority"])
    if label.endswith("closed"):
        permissions[actor]["play_timings"] = ["reaction"]
        permissions[actor]["activate_timings"] = ["reaction"]
        permissions[actor]["may_pass_priority"] = True
        locators = ["Core 309.1.a", "Core 338–339", "Core 358.4", "Core 807"]
    elif label == "showdown_open":
        permissions[actor]["play_timings"] = ["action", "reaction"]
        permissions[actor]["activate_timings"] = ["action", "reaction"]
        permissions[actor]["may_pass_focus"] = True
        locators = ["Core 308.1.a", "Core 313", "Core 347", "Core 806–807"]
    elif state.get("phase") == "main" and actor == state["turn_player"]:
        permissions[actor]["play_timings"] = ["default", "action", "reaction"]
        permissions[actor]["activate_timings"] = ["default", "action", "reaction"]
        locators = ["Core 310.1.a", "Core 312.2.a", "Core 316"]
    else:
        locators = ["Core 310.1.a", "Core 312"]
    return _result(
        state,
        valid=True,
        procedure=procedure["procedure"],
        permissions=permissions,
        rule_locators=locators,
    )


def validate_timing(state: dict[str, Any], action: dict[str, Any]) -> dict[str, Any]:
    errors = validate_state(state)
    if errors:
        return _result(state, valid=False, legal=None, errors=errors)
    actor = action.get("actor")
    kind = action.get("kind")
    timing = action.get("timing", "default")
    if actor not in state["players"]:
        return _result(state, valid=True, legal=False, reason_code="unknown_actor", explanation="Actor is not a player in this state.", rule_locators=[])
    if timing not in TIMINGS:
        return _result(state, valid=True, legal=False, reason_code="unknown_timing", explanation="Timing must be default, action, or reaction.", rule_locators=[])
    if is_terminal(state):
        return _game_over(state)

    procedure = next_procedure(state)
    if not procedure.get("discretionary_actions_allowed"):
        return _result(
            state,
            valid=True,
            legal=False,
            reason_code="procedure_blocks_discretionary_action",
            explanation=f"The next required procedure is {procedure.get('procedure')}; discretionary play is not available yet.",
            rule_locators=RULES["hot_fepr"] + RULES["cleanup_lock"],
        )

    label = state_label(state)
    priority = state["priority"]
    focus = state["showdown"]["focus"]
    if kind == "pass_priority":
        legal = label.endswith("closed") and actor == priority
        return _result(
            state,
            valid=True,
            legal=legal,
            reason_code="ok" if legal else "priority_required",
            explanation="The player with Priority may pass during a Closed state." if legal else "Only the current Priority holder may pass Priority during a Chain.",
            rule_locators=["Core 338.1.b", "Core 339"],
        )
    if kind == "pass_focus":
        legal = label == "showdown_open" and actor == focus and actor == priority
        return _result(
            state,
            valid=True,
            legal=legal,
            reason_code="ok" if legal else "focus_and_priority_required",
            explanation="The Focus holder may pass in a Showdown Open state." if legal else "Passing Focus requires both Focus and Priority in a Showdown Open state.",
            rule_locators=["Core 313", "Core 347.2"],
        )
    if kind == "standard_move":
        # ADR-0008 §6 / Core 144.1: the Unit's inherent action — any time in the
        # controller's Main Phase, never in a Closed State, never during a
        # Showdown or Combat (a staged Combat is about to open, so it blocks too).
        combat = state.get("combat")
        if label != "neutral_open":
            reason, explanation = "standard_move_requires_neutral_open", "A Standard Move needs an Open State outside any Showdown or Combat (144.1.b–144.1.c)."
        elif combat is not None and combat.get("status") != "closed":
            reason, explanation = "standard_move_blocked_by_combat", "A Combat is staged or in progress; Standard Moves wait for it to close (144.1.c, 462)."
        elif state.get("phase") != "main" or actor != state["turn_player"]:
            reason, explanation = "standard_move_requires_own_main_phase", "Only the Turn Player moves, during their Main Phase (144.1.a)."
        else:
            reason, explanation = "ok", "The Turn Player may perform a Standard Move during their Main Phase in Neutral Open (144.1)."
        return _result(state, valid=True, legal=reason == "ok", reason_code=reason, explanation=explanation, rule_locators=["Core 144.1", "Core 144.1.a", "Core 144.1.b", "Core 144.1.c"])
    if kind == "end_main_phase":
        # 2026-10-15 package 13 (C2, GPT ruling 6): a discretionary action of its own, not a pass - only the Turn Player,
        # in their Main Phase, in Neutral Open (no Chain, no Showdown), with no task outstanding and no Combat staged
        combat = state.get("combat")
        if state.get("phase") != "main" or actor != state["turn_player"]:
            reason, explanation = "end_main_phase_requires_own_main_phase", "Only the Turn Player ends their own Main Phase (316.9)."
        elif label != "neutral_open":
            reason, explanation = "end_main_phase_requires_neutral_open", "The Main Phase ends from an Open State outside any Showdown, with the Chain empty (305, 316.9)."
        elif state.get("outstanding_tasks"):
            reason, explanation = "end_main_phase_blocked_by_task", "A task is still outstanding (305)."
        elif combat is not None and combat.get("status") != "closed":
            reason, explanation = "end_main_phase_blocked_by_combat", "A Combat is staged or in progress (305)."
        else:
            reason, explanation = "ok", "The Turn Player may indicate they are ending their turn, which ends the Main Phase (316.9)."
        return _result(state, valid=True, legal=reason == "ok", reason_code=reason, explanation=explanation,
                       rule_locators=RULES["end_main_phase"])
    if kind not in {"play_card", "activate_ability"}:
        return _result(state, valid=True, legal=False, reason_code="unsupported_action_kind", explanation="This v1 kernel only validates play, activation, move, pass and end-of-main-phase timing.", rule_locators=[])

    if actor != priority:
        return _result(
            state,
            valid=True,
            legal=False,
            reason_code="priority_required",
            explanation="The proposed actor does not currently have Priority.",
            rule_locators=RULES["priority"],
        )
    if label.endswith("closed"):
        legal = timing == "reaction"
        return _result(
            state,
            valid=True,
            legal=legal,
            reason_code="ok" if legal else "reaction_required_in_closed_state",
            explanation="Only Reaction cards or abilities may be added while a Chain exists.",
            rule_locators=["Core 309.1.a", "Core 338.1.a", "Core 358.4", "Core 807"],
        )
    if label == "showdown_open":
        if actor != focus:
            return _result(
                state,
                valid=True,
                legal=False,
                reason_code="focus_required",
                explanation="Only the player with Focus may start the next Chain in a Showdown Open state.",
                rule_locators=RULES["focus"] + RULES["showdown"],
            )
        legal = timing in {"action", "reaction"}
        return _result(
            state,
            valid=True,
            legal=legal,
            reason_code="ok" if legal else "action_or_reaction_required_in_showdown",
            explanation="A Showdown Open state permits cards and abilities with Action or Reaction.",
            rule_locators=["Core 308.1.a", "Core 313.1", "Core 347.1", "Core 806–807"],
        )
    legal = state.get("phase") == "main" and actor == state["turn_player"]
    return _result(
        state,
        valid=True,
        legal=legal,
        reason_code="ok" if legal else "neutral_open_turn_window_required",
        explanation="By default, the Turn Player with Priority may play cards or activate abilities during the Main Phase in Neutral Open.",
        rule_locators=["Core 310.1.a", "Core 312.2.a", "Core 316"],
    )


def finalize_oldest_pending(state: dict[str, Any], *, perform_optional_trigger: bool | None = None) -> dict[str, Any]:
    errors = validate_state(state)
    if errors:
        return _result(state, valid=False, errors=errors)
    if is_terminal(state):
        return _game_over(state)
    next_step = next_procedure(state)
    if next_step.get("procedure") != "finalize_oldest_pending":
        return _result(state, valid=True, applied=False, reason_code="finalize_not_next", next_procedure=next_step)
    original_item = next(item for item in state["chain"]["items"] if item["status"] == "pending")
    if original_item.get("limited_play") is True and original_item.get("limited_play_steps") != "taken":
        # 2026-09-28 (package 6, Core 420.3.b): a card an effect played is finalized by the play's own
        # steps (resolution_bridge.finalize_limited_play), never marked Finalized without them
        return _result(state, valid=True, applied=False, reason_code="limited_play_steps_required", subject=original_item["id"],
                       rule_locators=["Core 420.3.b", "Core 337.1"])
    optional_trigger = original_item.get("timing") == "triggered" and original_item.get("optional_at_finalize") is True
    if optional_trigger and perform_optional_trigger is None:
        return _result(
            state,
            valid=True,
            applied=False,
            reason_code="trigger_finalize_choice_required",
            choices=["perform", "decline"],
            subject=original_item["id"],
            rule_locators=["Core 383.3.a–383.3.a.3"],
        )
    if not optional_trigger and perform_optional_trigger is not None:
        return _result(
            state,
            valid=True,
            applied=False,
            reason_code="unexpected_trigger_finalize_choice",
            subject=original_item["id"],
        )
    if optional_trigger and perform_optional_trigger is False:
        new_state = state_copy.deepcopy(state)
        origin = new_state["chain"].get("initiated_by")
        new_state["chain"]["items"] = [item for item in new_state["chain"]["items"] if item["id"] != original_item["id"]]
        new_state["chain"]["consecutive_passes"] = []
        if not new_state["chain"]["items"]:
            _open_after_empty_chain(new_state, origin)
        elif not any(item["status"] == "pending" for item in new_state["chain"]["items"]):
            new_state["priority"] = new_state["chain"]["items"][-1]["controller"]
        return _result(
            state,
            valid=True,
            applied=True,
            next_state=new_state,
            next_state_hash=state_hash(new_state),
            transition={"type": "optional_trigger_declined", "item_id": original_item["id"], "considered_triggered": False},
            next_procedure=next_procedure(new_state),
            rule_locators=["Core 383.3.a–383.3.a.3"],
        )
    new_state = state_copy.deepcopy(state)
    item = next(item for item in new_state["chain"]["items"] if item["status"] == "pending")
    item["status"] = "finalized"
    immediate = item["object_kind"] in {"unit", "gear"} or item.get("ability_kind") == "add"
    if not immediate and not any(candidate["status"] == "pending" for candidate in new_state["chain"]["items"]):
        new_state["priority"] = new_state["chain"]["items"][-1]["controller"]
    return _result(
        new_state,
        valid=True,
        applied=True,
        next_state=new_state,
        transition={
            "type": "chain_item_finalized",
            "item_id": item["id"],
            "optional_trigger_performed": True if optional_trigger else None,
            "immediate_resolution_required": immediate,
            "effect_execution_owned": False,
        },
        rule_locators=["Core 337.1–337.4", "Core 430.2.a"] if immediate else ["Core 337.1–337.4"],
    )


def add_pending_item(state: dict[str, Any], proposal: dict[str, Any]) -> dict[str, Any]:
    errors = validate_state(state)
    if errors:
        return _result(state, valid=False, errors=errors)
    item = proposal.get("item")
    if not isinstance(item, dict):
        return _result(state, valid=True, applied=False, reason_code="missing_chain_item")
    action = {
        "actor": proposal.get("actor"),
        "kind": proposal.get("kind"),
        "timing": item.get("timing"),
        "object_kind": item.get("object_kind"),
    }
    verdict = validate_timing(state, action)
    if verdict.get("legal") is not True:
        return _result(state, valid=True, applied=False, reason_code=verdict.get("reason_code"), legality=verdict)
    candidate = state_copy.deepcopy(item)
    candidate["controller"] = proposal.get("actor")
    candidate["status"] = "pending"
    probe = state_copy.deepcopy(state)
    probe["chain"]["items"].append(candidate)
    if state["chain"]["items"] == []:
        origin = proposal.get("initiated_by") or ("activated_ability" if proposal.get("kind") == "activate_ability" else "played_card")
        probe["chain"]["initiated_by"] = origin
    probe["chain"]["consecutive_passes"] = []
    if probe["showdown"]["active"]:
        probe["showdown"]["focus_passes"] = []  # 347.2.a: a play breaks the sequence of passes
    if found := validate_state(probe):
        return _result(state, valid=True, applied=False, reason_code="invalid_chain_item", errors=found)
    return _result(
        state,
        valid=True,
        applied=True,
        next_state=probe,
        next_state_hash=state_hash(probe),
        transition={"type": "pending_chain_item_added", "item_id": candidate["id"], "controller": candidate["controller"]},
        next_procedure=next_procedure(probe),
        rule_locators=["Core 328–330", "Core 334–337", "Core 358.4"],
    )


def add_limited_play_items(state: dict[str, Any], plays: list[dict[str, Any]]) -> dict[str, Any]:
    """2026-09-28 (package 6): the cards an effect played as it resolved (Core 420.3). Each play's step
    1 moved its card to the Chain as a Pending item (Core 354, 354.2); the timing Chain gets that item
    here, in the order the plays began, after the items already on it. A Limited Action is taken when
    an effect instructs it, whatever the state and whoever has Priority (420.3.a, 312.1.b.1, 411.2.b),
    so no timing permission is asked. The play's remaining steps wait until the effect that played it
    has finished resolving (354.3): this is called once it has (resolution_bridge)."""
    errors = validate_state(state)
    if errors:
        return _result(state, valid=False, errors=errors)
    if is_terminal(state):
        return _game_over(state)
    if not plays:
        return _result(state, valid=True, applied=True, next_state=state_copy.deepcopy(state), next_state_hash=state_hash(state),
                       transition={"type": "no_limited_plays"})
    new_state = state_copy.deepcopy(state)
    was_empty = not new_state["chain"]["items"]
    for play in plays:
        if not isinstance(play, dict) or set(play) != {"chain_item_id", "card", "controller", "object_kind"}:
            return _result(state, valid=False, errors=["a limited play is {chain_item_id, card, controller, object_kind}"])
        if play["controller"] not in new_state["players"]:
            return _result(state, valid=False, errors=[f"limited play {play['chain_item_id']!r} names an unknown controller"])
        new_state["chain"]["items"].append({"id": play["chain_item_id"], "controller": play["controller"],
                                            "object_kind": play["object_kind"], "timing": "default", "status": "pending",
                                            "ability_kind": None, "limited_play": True})
    if was_empty:
        new_state["chain"]["initiated_by"] = "played_card"
    new_state["chain"]["consecutive_passes"] = []
    if new_state["showdown"]["active"]:
        new_state["showdown"]["focus_passes"] = []  # 347.2.a: a play breaks the sequence of passes
    if found := validate_state(new_state):
        return _result(state, valid=True, applied=False, reason_code="invalid_chain_item", errors=found)
    return _result(
        state,
        valid=True,
        applied=True,
        next_state=new_state,
        next_state_hash=state_hash(new_state),
        transition={"type": "limited_play_items_added", "item_ids": [p["chain_item_id"] for p in plays]},
        next_procedure=next_procedure(new_state),
        rule_locators=SUPPORTED_PROCEDURES["add_limited_play_items"],
    )


def remove_chain_item(state: dict[str, Any], item_id: str, *, reason: str = "countered") -> dict[str, Any]:
    """Core 426.1: a countered card or ability is cleared from the chain. The
    effect side moves the card (426.1.a); this removes the timing item, and the
    caller commits both states together. It was never played (426.1.b) so no
    play trigger follows, and no cost is refunded (426.1.c)."""
    errors = validate_state(state)
    if errors:
        return _result(state, valid=False, errors=errors)
    if is_terminal(state):
        return _game_over(state)
    items = state["chain"]["items"]
    if not any(item["id"] == item_id for item in items):
        return _result(state, valid=True, applied=False, reason_code="chain_item_not_found")
    origin = state["chain"].get("initiated_by")
    new_state = state_copy.deepcopy(state)
    new_state["chain"]["items"] = [item for item in new_state["chain"]["items"] if item["id"] != item_id]
    new_state["chain"]["consecutive_passes"] = []
    if not new_state["chain"]["items"]:
        _open_after_empty_chain(new_state, origin)
    elif not any(item["status"] == "pending" for item in new_state["chain"]["items"]):
        new_state["priority"] = new_state["chain"]["items"][-1]["controller"]
    if found := validate_state(new_state):
        return _result(state, valid=False, errors=found)
    return _result(
        state,
        valid=True,
        applied=True,
        next_state=new_state,
        next_state_hash=state_hash(new_state),
        transition={"type": "chain_item_removed", "item_id": item_id, "reason": reason, "chain_empty": not new_state["chain"]["items"]},
        next_procedure=next_procedure(new_state),
        rule_locators=RULES_COUNTER,
    )


def pass_priority(state: dict[str, Any], actor: str) -> dict[str, Any]:
    verdict = validate_timing(state, {"actor": actor, "kind": "pass_priority", "timing": "default"})
    if verdict.get("legal") is not True:
        return _result(state, valid=verdict.get("valid", True), applied=False, reason_code=verdict.get("reason_code"), legality=verdict)
    new_state = state_copy.deepcopy(state)
    passes = new_state["chain"]["consecutive_passes"]
    if actor in passes:
        return _result(state, valid=True, applied=False, reason_code="non_consecutive_duplicate_pass")
    passes.append(actor)
    all_passed = len(passes) == len(new_state["players"])
    if not all_passed:
        new_state["priority"] = _next_player(new_state, actor)
    transition = {
        "type": "priority_passed",
        "actor": actor,
        "next_priority": None if all_passed else new_state["priority"],
        "all_players_passed": all_passed,
    }
    return _result(
        state,
        valid=True,
        applied=True,
        next_state=new_state,
        next_state_hash=state_hash(new_state),
        transition=transition,
        next_procedure=next_procedure(new_state),
        rule_locators=["Core 338.1.b", "Core 339"],
    )


def pass_focus(state: dict[str, Any], actor: str) -> dict[str, Any]:
    """Core 347.2 / 348: the Focus holder passes. Until every player has passed
    once in sequence, Focus (and Priority) move to the next player (347.2.b).
    When all have, the Showdown closes (348): a Combat Showdown proceeds to
    the Combat Damage Step (348.1, 467.2) — the record moves to
    showdown_closed and the state stays a Showdown State (343.1) with no
    discretionary play; a Non-Combat Showdown becomes `closing`, and
    battlefield_control.resolve_battlefield_control (348.2, ADR-0009 §4) is
    the next required procedure."""
    verdict = validate_timing(state, {"actor": actor, "kind": "pass_focus", "timing": "default"})
    if verdict.get("legal") is not True:
        return _result(state, valid=verdict.get("valid", True), applied=False, reason_code=verdict.get("reason_code"), legality=verdict)
    new_state = state_copy.deepcopy(state)
    passes = list(new_state["showdown"].get("focus_passes", []))
    if actor in passes:
        return _result(state, valid=True, applied=False, reason_code="focus_already_passed_in_sequence")
    passes.append(actor)
    all_passed = len(passes) == len(new_state["players"])
    if not all_passed:
        new_state["showdown"]["focus_passes"] = passes
        nxt = _next_player(new_state, actor)
        new_state["showdown"]["focus"] = nxt
        new_state["priority"] = nxt
        transition = {"type": "focus_passed", "actor": actor, "next_focus": nxt, "showdown_closed": False}
        locators = ["Core 347.2", "Core 347.2.b"]
    else:
        combat = new_state.get("combat")
        if new_state["showdown"].get("kind") == "non_combat":
            new_state["showdown"]["closing"] = True
            new_state["showdown"]["focus_passes"] = []
            new_state["priority"] = new_state["showdown"]["focus"]
            transition = {"type": "non_combat_showdown_closing", "actor": actor, "battlefield": new_state["showdown"].get("battlefield"), "showdown_closed": True}
            locators = ["Core 347.2.a", "Core 348", "Core 348.2", "Core 348.2.a"]
        elif new_state["showdown"].get("kind") != "combat" or combat is None or combat.get("status") != "open":
            return _result(state, valid=True, applied=False, unsupported=True, reason_code="unsupported_showdown_kind",
                           explanation="every player passed Focus in a Showdown that is neither an open Combat Showdown nor a non_combat one; its close is not modelled",
                           rule_locators=["Core 348", "Core 348.1", "Core 348.2"])
        else:
            combat["status"] = "showdown_closed"
            new_state["showdown"]["focus_passes"] = []
            new_state["priority"] = new_state["showdown"]["focus"]
            transition = {"type": "combat_showdown_closed", "actor": actor, "combat_id": combat["combat_id"], "showdown_closed": True}
            locators = ["Core 347.2.a", "Core 348", "Core 348.1", "Core 467.2"]
    return _result(
        state,
        valid=True,
        applied=True,
        next_state=new_state,
        next_state_hash=state_hash(new_state),
        transition=transition,
        next_procedure=next_procedure(new_state),
        rule_locators=locators,
    )


def complete_resolution(state: dict[str, Any], item_id: str, *, effect_execution_confirmed: bool) -> dict[str, Any]:
    errors = validate_state(state)
    if errors:
        return _result(state, valid=False, errors=errors)
    if is_terminal(state):
        return _game_over(state)
    items = state["chain"]["items"]
    match = next((item for item in items if item["id"] == item_id), None)
    if match is None or match["status"] != "finalized":
        return _result(state, valid=True, applied=False, reason_code="finalized_item_required")
    immediate = match["object_kind"] in {"unit", "gear"} or match.get("ability_kind") == "add"
    expected = next_procedure(state)
    ordinary_ready = expected.get("procedure") == "resolve_newest_finalized" and items[-1]["id"] == item_id
    if not immediate and not ordinary_ready:
        return _result(state, valid=True, applied=False, reason_code="resolution_not_next", next_procedure=expected)
    if not effect_execution_confirmed:
        return _result(
            state,
            valid=True,
            applied=False,
            reason_code="effect_execution_confirmation_required",
            explanation="The timing core never invents a card-effect result; the caller must supply or confirm effect execution.",
        )
    if immediate:
        earlier_pending = any(item["status"] == "pending" for item in items[: items.index(match)])
        if earlier_pending:
            return _result(state, valid=True, applied=False, reason_code="older_pending_item_must_finalize_first")
    origin = state["chain"].get("initiated_by")
    new_state = state_copy.deepcopy(state)
    new_state["chain"]["items"] = [item for item in new_state["chain"]["items"] if item["id"] != item_id]
    new_state["chain"]["consecutive_passes"] = []
    if not new_state["chain"]["items"]:
        _open_after_empty_chain(new_state, origin)
    elif not any(item["status"] == "pending" for item in new_state["chain"]["items"]):
        new_state["priority"] = new_state["chain"]["items"][-1]["controller"]
    transition = {
        "type": "immediate_item_resolution_completed" if immediate else "chain_item_resolution_completed",
        "item_id": item_id,
        "effect_execution_confirmed": True,
        "chain_empty": not bool(new_state["chain"]["items"]),
        "focus_before": state["showdown"].get("focus"),
        "focus_after": new_state["showdown"].get("focus"),
    }
    return _result(
        state,
        valid=True,
        applied=True,
        next_state=new_state,
        next_state_hash=state_hash(new_state),
        transition=transition,
        next_procedure=next_procedure(new_state),
        rule_locators=["Core 337.2", "Core 340", "Core 346", "Core 430.2.a"] if immediate else ["Core 339.1", "Core 340", "Core 346"],
    )


def schedule_triggered_items(state: dict[str, Any], descriptors: list[dict[str, Any]]) -> dict[str, Any]:
    errors = validate_state(state)
    if errors:
        return _result(state, valid=False, applied=False, errors=errors)
    if is_terminal(state):
        return _game_over(state)
    if not descriptors:
        return _result(state, valid=True, applied=True, next_state=state_copy.deepcopy(state), next_state_hash=state_hash(state), transition={"type": "no_triggers"})
    seen: set[str] = set()
    batches: dict[tuple[int, str], dict[str, list[dict[str, Any]]]] = {}
    descriptor_errors = []
    for index, descriptor in enumerate(descriptors):
        if not isinstance(descriptor, dict):
            descriptor_errors.append(f"descriptor {index} must be an object")
            continue
        trigger_id = descriptor.get("trigger_id")
        controller = descriptor.get("controller")
        if not isinstance(trigger_id, str) or not trigger_id or trigger_id in seen:
            descriptor_errors.append(f"descriptor {index} has invalid or duplicate trigger_id")
        else:
            seen.add(trigger_id)
        if controller not in state["players"]:
            descriptor_errors.append(f"descriptor {index} has unknown controller")
            continue
        if not isinstance(descriptor.get("source_object"), str) or not descriptor.get("source_object"):
            descriptor_errors.append(f"descriptor {index} must preserve source_object")
        if not isinstance(descriptor.get("effect_program_id"), str) or not descriptor.get("effect_program_id"):
            descriptor_errors.append(f"descriptor {index} must bind effect_program_id")
        if not isinstance(descriptor.get("optional_at_finalize", False), bool):
            descriptor_errors.append(f"descriptor {index}.optional_at_finalize must be boolean")
        if "effect_program_hash" in descriptor and not (isinstance(descriptor["effect_program_hash"], str) and descriptor["effect_program_hash"].startswith("sha256:")):
            descriptor_errors.append(f"descriptor {index}.effect_program_hash must be a sha256 content hash")
        if "source_identity" in descriptor and not (isinstance(descriptor["source_identity"], str) and descriptor["source_identity"]):
            descriptor_errors.append(f"descriptor {index}.source_identity must be a non-empty identity token")
        if "trigger_event" in descriptor and trigger_event_errors(descriptor["trigger_event"]):
            descriptor_errors.append(f"descriptor {index}.trigger_event must be {{event_id, kind, object, identity}} strings")
        if "noted_location" in descriptor and noted_location_errors(descriptor["noted_location"]):
            descriptor_errors.append(f"descriptor {index}.{noted_location_errors(descriptor['noted_location'])[0]}")
        if "noted_excess" in descriptor and not (isinstance(descriptor["noted_excess"], int)
                                                  and not isinstance(descriptor["noted_excess"], bool)
                                                  and descriptor["noted_excess"] >= 0):
            descriptor_errors.append(f"descriptor {index}.noted_excess must be a non-negative integer")
        if "noted_player" in descriptor and descriptor["noted_player"] not in state["players"]:
            descriptor_errors.append(f"descriptor {index}.noted_player must be a player")
        batch_sequence = descriptor.get("batch_sequence", 0)
        batch_id = descriptor.get("batch_id", f"batch-{batch_sequence}")
        if not isinstance(batch_sequence, int) or batch_sequence < 0 or not isinstance(batch_id, str) or not batch_id:
            descriptor_errors.append(f"descriptor {index} has invalid trigger batch")
            continue
        descriptor["batch_sequence"] = batch_sequence
        descriptor["batch_id"] = batch_id
        batches.setdefault((batch_sequence, batch_id), {}).setdefault(controller, []).append(descriptor)
    for (batch_sequence, batch_id), groups in batches.items():
        for controller, values in groups.items():
            if len(values) > 1:
                orders = [value.get("controller_order") for value in values]
                if any(not isinstance(order, int) or order < 0 for order in orders) or len(orders) != len(set(orders)):
                    descriptor_errors.append(f"batch {batch_id} controller {controller} must provide unique non-negative controller_order values")
            else:
                values[0].setdefault("controller_order", 0)
    if descriptor_errors:
        return _result(state, valid=True, applied=False, reason_code="trigger_order_required", errors=descriptor_errors)

    order = state["turn_order"]
    start = order.index(state["turn_player"])
    rotated = order[start:] + order[:start]
    ordered = []
    batch_trace = []
    for (batch_sequence, batch_id), groups in sorted(batches.items(), key=lambda entry: (entry[0][0], entry[0][1])):
        batch_ordered = []
        for controller in rotated:
            batch_ordered.extend(sorted(groups.get(controller, []), key=lambda value: value["controller_order"]))
        ordered.extend(batch_ordered)
        batch_trace.append({
            "batch_sequence": batch_sequence,
            "batch_id": batch_id,
            "ordered_trigger_ids": [descriptor["trigger_id"] for descriptor in batch_ordered],
            "controller_blocks": [controller for controller in rotated if controller in groups],
        })

    new_state = state_copy.deepcopy(state)
    was_empty = not new_state["chain"]["items"]
    for descriptor in ordered:
        new_state["chain"]["items"].append({
            "id": descriptor["trigger_id"],
            "controller": descriptor["controller"],
            "object_kind": "ability",
            "timing": "triggered",
            "status": "pending",
            "ability_kind": "standard",
            "source_object": descriptor["source_object"],
            "effect_program_id": descriptor.get("effect_program_id"),
            # The ID says WHICH program; the hash says it is still that program.
            **({"effect_program_hash": descriptor["effect_program_hash"]} if descriptor.get("effect_program_hash") else {}),
            # The identity the source had when the trigger condition was met (the
            # descriptor's, recorded by whoever raised it - combat.open_combat for an
            # Attack/Defend trigger). Resolution hands it to the program, so a
            # relational "here" (location_ref) can check the source is still that
            # object; the registered template never carries it.
            **({"source_identity": descriptor["source_identity"]} if descriptor.get("source_identity") else {}),
            # 2026-09-28: the object the event that met a watched trigger's condition is about, and
            # the identity it had then (watchers.trigger_event_of) - what the ability's "it" names
            # (Core 359.3.f.3); resolution hands it to the program (resolution_bridge.bind_trigger_event)
            **({"trigger_event": dict(descriptor["trigger_event"])} if descriptor.get("trigger_event") else {}),
            # 2026-10-12 (package 11): a death trigger's source location as it was noted (Core 808.1.d.3)
            **({"noted_location": dict(descriptor["noted_location"])} if descriptor.get("noted_location") else {}),
            # set 2 (2026-10-29, Sivir - Ambitious): the excess its conquer trigger's condition read (battlefield_control)
            **({"noted_excess": descriptor["noted_excess"]} if "noted_excess" in descriptor else {}),
            # package 25 (The Arena's Greatest): the player the trigger's condition was about - its "that player"
            **({"noted_player": descriptor["noted_player"]} if "noted_player" in descriptor else {}),
            # set 2 package A2 (The Zero Drive, Core 396): a granted ability linked with its granting card's own
            **({"granted_by": descriptor["granted_by"]} if descriptor.get("granted_by") else {}),
            # package 12: the on-play trigger of a permanent that came from facedown chooses at this battlefield (811.1.d.3)
            **({"facedown_battlefield": descriptor["facedown_battlefield"]} if descriptor.get("facedown_battlefield") else {}),
            "optional_at_finalize": descriptor.get("optional_at_finalize", False),
            "trigger_kind": descriptor.get("trigger_kind", "triggered"),
            "batch_sequence": descriptor["batch_sequence"],
            "batch_id": descriptor["batch_id"],
        })
    if was_empty:
        new_state["chain"]["initiated_by"] = "triggered_ability"
    new_state["chain"]["consecutive_passes"] = []
    if found := validate_state(new_state):
        return _result(state, valid=True, applied=False, reason_code="scheduled_trigger_state_invalid", errors=found)
    return _result(
        state,
        valid=True,
        applied=True,
        next_state=new_state,
        next_state_hash=state_hash(new_state),
        transition={
            "type": "triggered_items_scheduled",
            "ordered_trigger_ids": [descriptor["trigger_id"] for descriptor in ordered],
            "batches": batch_trace,
        },
        next_procedure=next_procedure(new_state),
        rule_locators=["Core 383.3", "Core 383.3.c–383.3.d.1", "Core 429.1.a.1.b"],
    )


def _load(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return value


def main() -> int:
    parser = argparse.ArgumentParser(description="Chronicle sovereign Riftbound timing/permission kernel")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("inspect", "next", "permissions"):
        item = sub.add_parser(name)
        item.add_argument("state", type=Path)
    finalized = sub.add_parser("finalize")
    finalized.add_argument("state", type=Path)
    trigger_choice = finalized.add_mutually_exclusive_group()
    trigger_choice.add_argument("--perform-trigger", action="store_true")
    trigger_choice.add_argument("--decline-trigger", action="store_true")
    timing = sub.add_parser("validate-timing")
    timing.add_argument("state", type=Path)
    timing.add_argument("action", type=Path)
    add = sub.add_parser("add")
    add.add_argument("state", type=Path)
    add.add_argument("proposal", type=Path)
    passed = sub.add_parser("pass-priority")
    passed.add_argument("state", type=Path)
    passed.add_argument("actor")
    focus_pass = sub.add_parser("pass-focus")
    focus_pass.add_argument("state", type=Path)
    focus_pass.add_argument("actor")
    resolved = sub.add_parser("complete-resolution")
    resolved.add_argument("state", type=Path)
    resolved.add_argument("item_id")
    resolved.add_argument("--effect-executed", action="store_true")
    args = parser.parse_args()
    try:
        state = _load(args.state)
        if args.command == "inspect":
            output = _result(state, valid=not bool(validate_state(state)), errors=validate_state(state))
        elif args.command == "next":
            output = next_procedure(state)
        elif args.command == "permissions":
            output = derive_permissions(state)
        elif args.command == "finalize":
            choice = True if args.perform_trigger else False if args.decline_trigger else None
            output = finalize_oldest_pending(state, perform_optional_trigger=choice)
        elif args.command == "add":
            output = add_pending_item(state, _load(args.proposal))
        elif args.command == "pass-priority":
            output = pass_priority(state, args.actor)
        elif args.command == "pass-focus":
            output = pass_focus(state, args.actor)
        elif args.command == "complete-resolution":
            output = complete_resolution(state, args.item_id, effect_execution_confirmed=args.effect_executed)
        else:
            output = validate_timing(state, _load(args.action))
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0 if output.get("valid") else 1
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
