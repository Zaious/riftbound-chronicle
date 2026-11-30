#!/usr/bin/env python3
"""Normalize Chronicle engine results into the shared engine-check.v1 envelope."""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

from effect_ir import (
    CORE_RULESET,
    FAQ_AS_OF,
    RULE_NUMBERING,
    PROGRAM_VERSION,
    STATE_VERSION as EFFECT_STATE_VERSION,
    apply_program,
    hash_value,
    perform_lethal_cleanup,
)
from engine_decisions import DECISIONS_VERSION as ENGINE_DECISIONS_VERSION, validate_engine_decisions
from play_transaction import RESULT_VERSION as PLAY_RESULT_VERSION, play_card, validate_play_result
from resolution_bridge import CLEANUP_DECISION_VERSION, TURN_STEP_VERSION, begin_ending_step, resolve_with_program, run_expiration_step, validate_cleanup_decisions
from combat import COMBAT_STEP_VERSION, STANDARD_MOVE_VERSION, STEPS as COMBAT_STEPS, standard_move  # noqa: E402
from hidden import HIDE_VERSION  # noqa: E402
from battlefield_control import CONTROL_STEP_VERSION, STEPS as CONTROL_STEPS  # noqa: E402
from terminal import STEPS as TERMINAL_STEPS, check_terminal, declare_terminal  # noqa: E402
from turn_cycle import STEPS as TURN_CYCLE_STEPS  # noqa: E402
from rules_core import (
    SCHEMA_VERSION as RULES_CORE_VERSION,
    derive_permissions,
    next_procedure,
    state_hash,
    validate_timing,
)


SCHEMA_VERSION = "engine-check.v1"
# 2026-10-14 package 12 (GPT's review, point 1): the document whose numbering `rule_locators` use - not the Core the
# result was executed under (`ruleset.core`)
RULE_NUMBERING_FIELD = {"core": RULE_NUMBERING, "applies_to": "rule_locators"}
OUTCOMES = {"supported", "illegal", "unsupported", "decision_required", "invalid_input"}
FEATURE_RULES = {
    "typed_selectors": ["Core 108.6.e", "Core 355.7–355.10.d.2", "Core 359.3.e.1–359.3.e.10"],
    "object_identity": ["Core 124–124.1", "Core 359.3.e.4"],
    "engine_decisions": ["Core 355.1–355.18", "Core 370–373", "Core 403–403.1"],
    # C-15 (ADR-0005 §4–5): the play transaction and its receipt.
    "atomic_play_transaction": ["Core 354–358", "Core 358.5"],
    "typed_cost_payment": ["Core 356.1–356.7", "Core 357.1–357.2.a"],
    "optional_cost_receipt": ["Core 355.1.a", "Core 356.2.b.1", "Core 356.4.f.1"],
    "cost_predicates": ["Core 356.4.f.1", "Core 359.3.e.14"],
    # C-19 (ADR-0007 §1–3).
    "permanent_entry": ["Core 359.2–359.2.d", "Core 143.4", "Core 124", "Core 190.3.a.1"],
    "play_triggers": ["Core 420.4.a", "Core 355.5.b", "Core 383.2.c"],
    # 2026-09-24: triggers woken by what happened to anything - a play, a stun, a death
    "watched_triggers": ["Core 383.1", "Core 383.3.a", "Core 383.3.e", "Core 420.4.a"],
    # 2026-09-28: a watched trigger's "it" - the object its event was about, as it was then
    "trigger_referent": ["Core 359.3.f.3", "Core 383.2.c", "Core 124", "Core 359.3.e.6"],
    # 2026-09-28: a Unit gaining a combat designation wakes watchers, its other requirements read then
    "designation_watchers": ["Core 466.2.c.3", "Core 383.4.e.2.b", "Core 383.4.f.2.b", "Core 740.2.a"],
    # 2026-09-28: a Battlefield's "When a unit moves from here", controlled per 190.6.a / 190.6.b
    "battlefield_move_from_triggers": ["Core 190.6.a", "Core 190.6.b", "Core 448.1"],
    # package 25: a Battlefield's "At the start of each player's first Beginning Phase", and its increase of the Victory Score
    "battlefield_beginning_phase_triggers": ["Core 315.2.a", "Core 190.6.a", "Core 190.6.b"],
    "battlefield_chosen_here_triggers": ["Core 383.4.b", "Core 355.10", "Core 190.6.a", "Core 190.6.b"],
    "victory_score_increase": ["Core 194.3.a", "Core 194.2", "Core 473.1.b", "Core 432.3.c"],
    "open_battlefield_permission": ["Core 355.2.a–355.2.b", "Core 170.11.c"],
    # DP-95: one more place a card may enter. "occupied" is 170.11.a - a Unit
    # is there - and "enemy" is the controller relation; 323.5 is why a
    # Battlefield whose controller has nothing left is no longer theirs.
    "occupied_enemy_battlefield_permission": ["Core 355.2.a–355.2.b", "Core 170.11.a", "Core 323.5"],
    # C-20 (ADR-0007 §4–5).
    "battlefield_targets": ["Core 355.10.b", "Core 359.3.e.2", "Core 359.3.e.5"],
    "criteria_expansion": ["Core 355.5.a", "Core 355.10.d"],
    "bonus_damage": ["Core 713–715.4", "Core 438.1.a.1"],
    # C-21 (ADR-0007 §6–8).
    "entry_replacements": ["Core 369.3", "Core 143.4", "Core 359.2.c–359.2.d"],
    "conditional_passives": ["Core 364.3", "Core 365.1"],
    "ending_step": ["Core 316.9.b", "Core 317.1", "Core 383.1", "Core 383.2.a.1"],
    "expiration_step": ["Core 317.2–317.2.d", "Core 324.2"],
    # C-22 (ADR-0007 §9–10).
    "instruction_conditions": ["Core 135.2.b.5.a", "Core 359.3.e.14.a"],
    "move_triggers": ["Core 383.1", "Core 319.8", "Core 448.2", "Core 458.1"],
    # 2026-10-12 package 11 (Treasure Trove): "When this leaves the board" - noted before it moves, however it leaves
    "leave_board_triggers": ["Core 383.1", "Core 319.6", "Core 359.3.e.13", "Core 124"],
    "private_discard": ["Core 423.1–423.4", "Core 355.10.a", "Core 124"],
    # C-23 (ADR-0007 §11).
    "deflect": ["Core 809.1.c–809.1.d", "Core 809.2", "Core 356.2.a.2"],
    "any_domain_power_allocation": ["Core 809.1.c.1", "Core 357.1"],
    # C-24 (ADR-0007 §12).
    "granted_replacements": ["Core 370–373", "Core 355.10.c", "Core 124", "Core 317.2.c"],
    # C-26 (ADR-0008 §1–3).
    "combat_staging": ["Core 323.8", "Core 323.12", "Core 323.13", "Core 462–464"],
    "combat_opening": ["Core 466.2.b–466.2.f", "Core 345", "Core 466.2.c.1.a–466.2.c.1.b"],
    "combat_designations": ["Core 323.2–323.2.c", "Core 466.2.c.3–466.2.c.3.a"],
    "attack_defend_triggers": ["Core 383.4.e–383.4.f.3", "Core 466.2.d.1"],
    # C-27 (ADR-0008 §4–5).
    "battlefield_defend_triggers": ["Core 190.6.a", "Core 190.6.d", "Core 383.4.f"],
    "combat_relative_might": ["Core 814.1.c–814.2", "Core 740.2.a", "Core 143.2.c", "Core 364.3"],
    "keyword_modifiers": ["Core 814.2", "Core 468.7.c", "Core 317.2.c"],
    # C-28 (ADR-0008 §6).
    "standard_move": ["Core 144.1–144.4.b", "Core 448"],
    "ganking": ["Core 144.4.c–144.4.c.1", "Core 810.1–810.3"],
    # C-29 (ADR-0008 §7).
    "active_combat_criteria": ["Core 740.2.c", "Core 355.10.d", "Core 355.5.a"],
    "mutual_current_might_damage": ["Core 418.1.d", "Core 418.6.b.3–418.6.b.4", "Core 143.2.c"],
    # C-30 (ADR-0008 §8–9).
    "combat_showdown_close": ["Core 347.2–347.2.b", "Core 348–348.1"],
    "combat_damage_assignment": ["Core 467.1–467.2.c.4.a", "Core 424.1.b", "Core 143.2.c"],
    "tank_backline_priority": ["Core 467.2.c.6–467.2.c.9", "Core 815.1.b–815.1.c.2"],
    "assignment_replacement_preview": ["Core 467.2.c.5", "Core 418.1.a", "Core 467.2.c.10"],
    # C-31 (ADR-0008 §10).
    "combat_damage_deal": ["Core 467.2.c.1.a", "Core 467.2.d", "Core 418.6.c–418.6.c.1", "Core 467.3"],
    "combat_cleanup": ["Core 468.1–468.1.a.2", "Core 323.2–323.4", "Core 429.5.c.2", "Core 143.3.b.2"],
    "combat_result": ["Core 468.2–468.3.d.1"],
    "combat_close": ["Core 468.5.a", "Core 468.7–468.7.c"],
    "combat_restage": ["Core 468.3.d.1", "Core 323.12"],
    # C-33 (ADR-0009 §1–2, §5–7).
    "battlefield_control_resolution": ["Core 190.4", "Core 468.5–468.5.e", "Core 348.2.a–348.2.a.1"],
    "conquer_scoring": ["Core 471.1", "Core 472", "Core 473.1–473.1.b.1"],
    "score_triggers": ["Core 473.2–473.2.c", "Core 383.4.c–383.4.d"],
    "victory_facts": ["Core 474", "Core 323.1"],
    # C-34 (ADR-0009 §3, §4, §9).
    "non_combat_showdown": ["Core 316.8.b–316.8.b.1.a", "Core 323.7–323.7.a", "Core 323.11", "Core 344.2", "Core 345", "Core 348.2–348.2.a.1"],
    "board_cleanup": ["Core 190.4.a", "Core 190.4.c", "Core 323.5", "Core 323.10–323.10.a"],
    # C-35 (ADR-0009 §8, §10).
    "hold_scoring": ["Core 315.2.b–315.2.b.2", "Core 471.2", "Core 473.1.a.1", "Core 473.2.b"],
    # C-36 (ADR-0010 §3–4, §10).
    "terminal_state": ["Core 194.2–194.2.b", "Core 196", "Core 323.1", "Core 474"],
    "game_over_guard": ["Core 196"],
    "declared_terminal": ["Core 196"],
    # C-37 (ADR-0010 §2).
    "burn_out_draw": ["Core 414.4", "Core 432.1.a", "Core 432.2–432.2.d", "Core 432.3–432.3.c.1", "Core 194.1.d"],
    "randomization_receipt": ["Core 432.2.b"],
    "terminal_event_bridge": ["Core 432.3.c.1", "Core 196"],
    "burn_out_draw_instead": ["Core 473.1.b.1", "Core 432"],
    # C-38 (ADR-0010 §1, §6–9).
    "turn_start_state_machine": ["Core 315", "Core 316.1", "Core 319.2"],
    "turn_transition": ["Core 115", "Core 317.3"],
    "first_turn_process": ["Core 485.7", "Core 487.7", "Core 489.7"],
    "awaken_step": ["Core 315.1", "Core 416.1.b–416.1.c", "Core 416.3.a"],
    "beginning_phase_triggers": ["Core 315.2.a–315.2.a.1", "Core 383.1"],
    "channel_step": ["Core 315.3–315.3.b.1", "Core 431.2.a", "Core 431.3", "Core 431.4.a"],
    "draw_step": ["Core 315.4–315.4.b.2", "Core 414.2.a"],
    "main_phase_entry": ["Core 316.1–316.4"],
    # C-39 (ADR-0010 §5).
    "cleanup_orchestration": ["Core 318–320", "Core 323–323.13"],
    "cleanup_iterations": ["Core 322–322.1"],
}
KIND_CONFIG = {
    "timing": {
        "component": ("rules_core", RULES_CORE_VERSION),
        "coverage": "timing_permission_v1",
        "supported": ["four_state_timing", "priority_focus", "hot_fepr", "combat_showdown_close"],
        "unsupported": ["arbitrary_card_effects", "complete_game", "complete_legality"],
    },
    "effect": {
        "component": ("effect_ir", PROGRAM_VERSION),
        "coverage": "effect_program_v1",
        "supported": ["typed_atomic_effects", "bounded_replacement", "bounded_cleanup", "typed_selectors", "object_identity", "engine_decisions", "battlefield_targets", "criteria_expansion", "bonus_damage", "instruction_conditions", "move_triggers", "leave_board_triggers", "battlefield_restrictions", "copied_abilities", "private_discard", "granted_replacements", "combat_relative_might", "keyword_modifiers", "active_combat_criteria", "mutual_current_might_damage", "burn_out_draw", "randomization_receipt", "choice_grammar", "modal_abilities", "card_ordering", "look_reveal_put_back", "predict", "multi_recycle", "restricted_resource_grant", "repeat_execution", "banish", "counter", "burn", "attachments", "top_most_might_bonus", "derived_detach_destination", "legend_objects", "legend_zone_passives", "continuous_effects", "layer_engine", "canonical_migration", "typed_conditions", "keyword_catalog", "empower_state", "buff_counters", "xp", "effect_text_append", "copy_modelled_traits"],
        "unsupported": ["arbitrary_card_text", "combat", "scoring", "burn_out_non_draw", "burn_out_in_replacement", "distinct_per_turn_choice", "each_player_choice", "multi_opponent_choice", "revealed_knowledge_persistence", "cannot_be_countered", "burn_triggers", "nested_attachments", "gear_recall_cleanup", "copy_unmodelled_traits", "champion_legend_movement", "token_not_in_catalogue", "layer_dependency_unresolved", "condition_needs_hidden_information", "keyword_not_implemented", "complete_game", "complete_legality"],
    },
    "resolution": {
        "component": ("resolution_bridge", "riftbound-resolution-bridge-result.v1"),
        "coverage": "combined_resolution_v1",
        "supported": ["eligible_chain_item", "typed_effect_program", "bounded_cleanup", "trigger_schedule", "engine_decisions", "permanent_entry", "play_triggers", "watched_triggers", "trigger_referent", "battlefield_move_from_triggers", "burn_out_draw", "terminal_event_bridge", "counter_chain_removal"],
        "unsupported": ["arbitrary_card_text", "burn_out_non_draw", "complete_game", "complete_legality"],
    },
    "cleanup": {
        "component": ("lethal_cleanup", "riftbound-lethal-cleanup-result.v1"),
        "coverage": "lethal_cleanup_v1",
        "supported": ["lethal_damage", "self_death_triggers", "bounded_simultaneous_prevention"],
        "unsupported": ["full_cleanup", "multi_descriptor_replacement", "complete_game", "complete_legality"],
    },
    # ADR-0003 Phase A. The service classifies caller-supplied candidates
    # against the timing kernel; it generates nothing, so enumeration and a
    # complete action set are declared unsupported here and pinned false in
    # legal-action-result.v1 itself.
    # ADR-0005 §4. One transaction across choices, cost, payment, legality and
    # chain insertion; rollback on any failure. Resource-adding reactions
    # during payment (357.1.a) and the sources of cost modifications are not
    # modelled — the declaration states them, the engine applies them.
    "play": {
        "component": ("play_transaction", PLAY_RESULT_VERSION),
        "coverage": "play_transaction_v1",
        "supported": ["atomic_play_transaction", "typed_cost_payment", "optional_cost_receipt", "cost_predicates", "engine_decisions", "open_battlefield_permission", "occupied_enemy_battlefield_permission", "deflect", "any_domain_power_allocation", "modal_play_choice", "activated_abilities", "add_abilities", "repeat_costs", "discard_recycle_costs", "self_costs", "restricted_resources", "typed_cost_modification_input", "play_sources", "cost_override", "ambush", "play_from_hidden", "evaluated_cost_modifications", "activation_conditions", "spend_costs", "play_and_cost_watchers", "cost_death_triggers", "trigger_order_decisions"],
        "unsupported": ["add_reaction_resolution_during_payment", "payment_stage_replacement_decisions", "legend_activation", "battlefield_control_transfer", "deck_construction", "hidden_legality_enumeration", "complete_game", "complete_legality"],
    },
    # ADR-0007 §8: two turn-boundary procedures, not a turn transition.
    "turn_step": {
        "component": ("turn_steps", TURN_STEP_VERSION),
        "coverage": "turn_step_v1",
        "supported": ["ending_step", "expiration_step", "entry_replacements", "conditional_passives", "terminal_state", "game_over_guard", "declared_terminal",
                      "turn_start_state_machine", "turn_transition", "first_turn_process", "awaken_step", "beginning_phase_triggers", "battlefield_beginning_phase_triggers", "channel_step", "draw_step", "main_phase_entry", "burn_out_draw", "terminal_event_bridge", "cleanup_orchestration", "cleanup_iterations"],
        "unsupported": ["setup_procedure", "match_mode", "team_scoring", "ready_blockers", "opponent_phase_watchers", "continuous_dependency", "facedown_reveal_at_game_end", "complete_game", "complete_legality"],
    },
    # ADR-0008: Combat procedures over the timing/effect pair.
    "combat_step": {
        "component": ("combat", COMBAT_STEP_VERSION),
        "coverage": "combat_step_v1",
        "supported": ["combat_staging", "combat_opening", "combat_designations", "attack_defend_triggers", "battlefield_defend_triggers", "designation_watchers", "combat_showdown_close", "combat_damage_assignment", "tank_backline_priority", "assignment_replacement_preview", "combat_damage_deal", "combat_cleanup", "combat_result", "combat_close", "combat_restage"],
        "unsupported": ["start_of_combat_effects", "end_of_combat_effects", "take_damage_triggers", "player_level_attack_defend_triggers", "multi_player_combat", "damage_exemption_sources", "non_prevent_assignment_replacements", "complete_game", "complete_legality"],
    },
    # ADR-0008 §6: the Standard Move as a player action outside Combat.
    "standard_move": {
        "component": ("standard_move", STANDARD_MOVE_VERSION),
        "coverage": "standard_move_v1",
        "supported": ["standard_move", "ganking", "move_triggers", "bounded_cleanup", "watched_triggers", "battlefield_move_from_triggers", "battlefield_chosen_here_triggers"],
        "unsupported": ["non_standard_moves", "invalid_destination_catalog", "combat_moves", "complete_game", "complete_legality"],
    },
    # ADR-0009: control, Conquer, Hold and scoring over the timing/effect pair.
    "control_step": {
        "component": ("battlefield_control", CONTROL_STEP_VERSION),
        "coverage": "control_step_v1",
        "supported": ["battlefield_control_resolution", "conquer_scoring", "score_triggers", "victory_facts", "victory_score_increase", "non_combat_showdown", "board_cleanup", "hold_scoring", "burn_out_draw_instead", "terminal_event_bridge"],
        "unsupported": ["team_scoring", "hidden_cards", "gear_rune_recall_cleanup", "non_conquer_point_sources", "activate_named_triggers", "beginning_phase", "complete_game", "complete_legality"],
    },
    # ADR-0012 §3: Hide is a Discretionary Action, not a play (811.2).
    "hide_step": {
        "component": ("hidden", HIDE_VERSION),
        "coverage": "hide_step_v1",
        "supported": ["facedown_zone", "hide_action", "hide_cost_receipt", "facedown_privacy"],
        "unsupported": ["hidden_removal_on_control_change", "facedown_reveal_at_game_end", "facedown_capacity_effects", "complete_game", "complete_legality"],
    },
    "legal_action": {
        "component": ("legal_action_service", "legal-action-result.v1"),
        "coverage": "legal_action_v1",
        "supported": ["user_supplied_candidates", "timing_permission_classification", "perspective_boundary", "hindsight_isolation"],
        "unsupported": ["engine_enumeration", "complete_action_set", "cost_checks", "target_checks", "effect_prerequisites", "complete_game", "complete_legality"],
    },
}

DECISION_REASON_CODES = {
    "trigger_finalize_choice_required": "trigger_choice",
    "trigger_order_required": "trigger_order",
    "effect_execution_confirmation_required": "effect_confirmation",
    "target_selection_required": "target_choice",
    "optional_cost_intent_required": "cost_choice",
    "add_window_confirmation_required": "cost_choice",
    "card_selection_required": "card_choice",
    "resource_allocation_required": "cost_choice",
    "location_selection_required": "location_choice",
    "cost_confirmation_required": "cost_choice",
    "damage_assignment_required": "damage_assignment",
    # ADR-0010 §2: an external randomization the transition waits for, and the Burn Out beneficiary.
    "randomization_receipt_required": "external_input",
    "player_selection_required": "player_choice",
    # ADR-0011 §2–3: a modal option by stable id; the player's put-back order.
    "mode_selection_required": "mode_choice",
    "card_ordering_required": "card_ordering",
}


class EngineCheckError(ValueError):
    pass


def canonical_hash(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def load_object(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise EngineCheckError(f"cannot load JSON object {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise EngineCheckError(f"{path} must contain a JSON object")
    return value


def _walk(value: Any):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk(child)


def _first_mapping(value: Any, predicate) -> dict[str, Any] | None:
    return next((item for item in _walk(value) if predicate(item)), None)


def _collect_strings(value: Any, key: str) -> list[str]:
    found = []
    for item in _walk(value):
        candidate = item.get(key)
        if isinstance(candidate, list):
            found.extend(entry for entry in candidate if isinstance(entry, str) and entry)
    return list(dict.fromkeys(found))


def _result_message(result: dict[str, Any]) -> str:
    for key in ("explanation", "reason", "message"):
        if isinstance(result.get(key), str):
            return result[key]
    errors = result.get("errors")
    if isinstance(errors, list):
        return "; ".join(str(error) for error in errors)
    nested = _first_mapping(result, lambda item: isinstance(item.get("reason"), str))
    return nested["reason"] if nested else ""


def _reason_code(result: dict[str, Any]) -> str:
    for key in ("reason_code", "reason", "procedure", "stage"):
        if isinstance(result.get(key), str) and result[key]:
            return result[key]
    nested = _first_mapping(result, lambda item: isinstance(item.get("reason_code"), str) or isinstance(item.get("reason"), str))
    if nested:
        return nested.get("reason_code", nested.get("reason", "unknown"))
    return "ok"


def _decision(result: dict[str, Any]) -> dict[str, Any] | None:
    decision_nodes = [item for item in _walk(result) if item.get("replacement_decision_required") is True]
    if decision_nodes:
        decision_node = max(decision_nodes, key=lambda item: len(item.get("replacement_ids", [])) + len(item.get("event_ids", [])))
        reason = str(decision_node.get("reason", ""))
        kind = "replacement_order" if "order" in reason else "replacement_choice"
        return {
            "kind": kind,
            "controller": decision_node.get("decision_controller"),
            "replacement_ids": [item for item in decision_node.get("replacement_ids", []) if isinstance(item, str)],
            "event_ids": [item for item in decision_node.get("event_ids", []) if isinstance(item, str)],
            "decision_ids": [],
            "decision_schema": CLEANUP_DECISION_VERSION if decision_node.get("event_ids") else None,
        }
    reason_node = _first_mapping(result, lambda item: item.get("reason_code") in DECISION_REASON_CODES)
    if reason_node is not None:
        code = reason_node["reason_code"]
        decision_ids = [item for item in reason_node.get("decision_ids", []) if isinstance(item, str)]
        return {
            "kind": DECISION_REASON_CODES[code],
            "controller": reason_node.get("decision_controller") or reason_node.get("controller"),
            "replacement_ids": [],
            "event_ids": [],
            "decision_ids": decision_ids,
            "decision_schema": ENGINE_DECISIONS_VERSION if decision_ids else None,
        }
    return None


def classify_outcome(kind: str, result: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
    if kind == "legal_action":
        # The result already carries one verdict per candidate; the envelope
        # summarises and must not invent an outcome the result did not reach.
        if result.get("valid") is False:
            return "invalid_input", None
        if result.get("reason_code") == "legal_action_decision_required":
            pending = [c for c in result.get("candidates", []) if c.get("verdict") == "decision_required"]
            return "decision_required", {
                "kind": "other",
                "controller": None,
                "replacement_ids": [],
                "event_ids": [],
                "decision_ids": [str(c.get("decision_id")) for c in pending if c.get("decision_id")],
                "decision_schema": None,
            }
        if result.get("reason_code") == "unsupported_all_candidates":
            return "unsupported", None
        return "supported", None
    decision = _decision(result)
    if decision is not None:
        return "decision_required", decision
    if result.get("valid") is False:
        return "invalid_input", None
    if _first_mapping(result, lambda item: item.get("unsupported") is True) is not None:
        return "unsupported", None
    reason = _reason_code(result)
    if reason.startswith("unsupported"):
        return "unsupported", None
    if kind == "timing" and result.get("legal") is False:
        return "illegal", None
    if kind == "resolution" and result.get("committed") is not True:
        return ("invalid_input" if result.get("stage") in {"program_binding", "cleanup_decision"} else "illegal"), None
    if kind in {"turn_step", "combat_step", "standard_move", "control_step", "hide_step"} and result.get("committed") is not True:
        return "illegal", None
    if kind == "play" and result.get("committed") is not True:
        # A well-formed play the rules refuse: unpayable cost, card not in
        # hand, illegal target at play, or the timing kernel's verdict.
        return "illegal", None
    if result.get("applied") is False:
        return "illegal", None
    if kind in {"effect", "cleanup"} and result.get("committed") is not True:
        return "unsupported", None
    return "supported", None


def _trace_summary(result: dict[str, Any], *, include_raw: bool) -> dict[str, Any]:
    trace = result.get("trace")
    event_count = 0
    if isinstance(trace, list):
        event_count = len(trace)
    elif isinstance(trace, dict):
        event_count = sum(len(value) for value in trace.values() if isinstance(value, list))
    outcomes = []
    for item in _walk(trace):
        if isinstance(item.get("outcome"), str):
            outcomes.append(item["outcome"])
    summary: dict[str, Any] = {
        "event_count": event_count,
        "outcomes": list(dict.fromkeys(outcomes)),
        "raw_result_included": include_raw,
    }
    if isinstance(result.get("stage"), str):
        summary["stage"] = result["stage"]
    if isinstance(result.get("procedure"), str):
        summary["procedure"] = result["procedure"]
    return summary


def build_engine_check(
    kind: str,
    result: dict[str, Any],
    *,
    input_hashes: dict[str, str],
    assumptions: list[str] | None = None,
    missing_information: list[str] | None = None,
    include_raw: bool = False,
    capability: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if kind not in KIND_CONFIG:
        raise EngineCheckError(f"unsupported check kind {kind!r}")
    if not isinstance(result, dict):
        raise EngineCheckError("engine result must be an object")
    outcome, decision = classify_outcome(kind, result)
    config = KIND_CONFIG[kind]
    result_hash = canonical_hash(result)
    identity = canonical_hash({"kind": kind, "result_hash": result_hash, "input_hashes": input_hashes})
    check: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "check_id": f"engine-check:{identity.split(':', 1)[1][:24]}",
        "check_kind": kind,
        "outcome": outcome,
        "authority": {"official_status": "unofficial", "role": "consistency_check", "state_effect": "none"},
        "ruleset": copy.deepcopy(result.get("ruleset", {"core": CORE_RULESET, "faq_as_of": FAQ_AS_OF})),
        # 2026-10-14 package 12: the numbering of `rule_locators`, apart from the Core the result was executed under
        "rule_numbering": dict(RULE_NUMBERING_FIELD),
        "component": {"name": config["component"][0], "version": config["component"][1]},
        "coverage": {
            "id": config["coverage"], "complete_game": False, "complete_legality": False,
            "supported_scope": copy.deepcopy(config["supported"]),
            "unsupported_scope": copy.deepcopy(config["unsupported"]),
        },
        "input_hashes": copy.deepcopy(input_hashes),
        "result_hash": result_hash,
        "reason": {"code": _reason_code(result), "message": _result_message(result)},
        "rule_locators": _collect_strings(result, "rule_locators"),
        "trace_summary": _trace_summary(result, include_raw=include_raw),
        "assumptions": list(dict.fromkeys(assumptions or [])),
        "missing_information": list(dict.fromkeys(missing_information or [])),
    }
    state_node = _first_mapping(result, lambda item: isinstance(item.get("state_label"), str))
    if state_node is not None:
        check["state_label"] = state_node["state_label"]
    if decision is not None:
        check["decision_required"] = decision
    if capability is not None:
        # ADR-0002: which capability set and which build produced this check.
        # Optional on purpose -- checks emitted before the manifest existed
        # stay valid, and binding must never change outcome or result_hash.
        problems = _capability_errors(capability)
        if problems:
            raise EngineCheckError("invalid capability binding: " + "; ".join(problems))
        check["capability"] = copy.deepcopy(capability)
    if include_raw:
        check["raw_result"] = copy.deepcopy(result)
    errors = validate_engine_check(check)
    if errors:
        raise EngineCheckError("generated invalid engine check: " + "; ".join(errors))
    return check


def validate_engine_check(value: Any) -> list[str]:
    if not isinstance(value, dict):
        return ["engine check must be an object"]
    required = {
        "schema_version", "check_id", "check_kind", "outcome", "authority", "ruleset", "rule_numbering", "component",
        "coverage", "input_hashes", "result_hash", "reason", "rule_locators", "trace_summary",
        "assumptions", "missing_information",
    }
    optional = {"state_label", "decision_required", "raw_result", "capability"}
    errors = []
    if set(value) - required - optional or not required.issubset(value):
        errors.append("engine check top-level fields are invalid")
    if value.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version must be {SCHEMA_VERSION}")
    if value.get("outcome") not in OUTCOMES:
        errors.append("outcome is invalid")
    # 2026-10-14 package 12: the Core the result was executed under, and the numbering of its locators - two fields
    if value.get("ruleset") != {"core": CORE_RULESET, "faq_as_of": FAQ_AS_OF}:
        errors.append(f"ruleset must be the Core this engine executes ({CORE_RULESET}); a check from another Core is "
                      f"not this engine's evidence")
    if value.get("rule_numbering") != RULE_NUMBERING_FIELD:
        errors.append(f"rule_numbering must be {RULE_NUMBERING_FIELD}")
    authority = value.get("authority")
    if authority != {"official_status": "unofficial", "role": "consistency_check", "state_effect": "none"}:
        errors.append("authority boundary is invalid")
    coverage = value.get("coverage")
    if not isinstance(coverage, dict) or coverage.get("complete_game") is not False or coverage.get("complete_legality") is not False:
        errors.append("coverage must reject complete-game and complete-legality claims")
    hashes = value.get("input_hashes")
    if not isinstance(hashes, dict) or not hashes or any(not isinstance(item, str) or not item.startswith("sha256:") for item in hashes.values()):
        errors.append("input_hashes is invalid")
    decision = value.get("decision_required")
    if (value.get("outcome") == "decision_required") != isinstance(decision, dict):
        errors.append("decision_required must exist only for that outcome")
    elif isinstance(decision, dict):
        required_decision = {"kind", "controller", "replacement_ids", "event_ids", "decision_ids"}
        if not required_decision.issubset(decision):
            errors.append("decision_required is missing actionable id arrays")
        for key in ("replacement_ids", "event_ids", "decision_ids"):
            if not isinstance(decision.get(key), list) or any(not isinstance(item, str) or not item for item in decision.get(key, [])):
                errors.append(f"decision_required.{key} must be a string array")
    for key in ("rule_locators", "assumptions", "missing_information"):
        if not isinstance(value.get(key), list) or any(not isinstance(item, str) or not item for item in value.get(key, [])):
            errors.append(f"{key} must be a string array")
    if "capability" in value:
        errors.extend(_capability_errors(value["capability"]))
    return errors


CAPABILITY_FIELDS = {"manifest_id", "capability_set_id", "implementation_identity"}


def _capability_errors(value: Any) -> list[str]:
    """Shape of the optional ADR-0002 binding; whether it names a real manifest is capability_manifest.verify."""
    if not isinstance(value, dict) or set(value) != CAPABILITY_FIELDS:
        return ["capability must contain exactly manifest_id, capability_set_id, implementation_identity"]
    errors = []
    if not isinstance(value["manifest_id"], str) or not value["manifest_id"].startswith("capability-manifest:"):
        errors.append("capability.manifest_id is invalid")
    for key in ("capability_set_id", "implementation_identity"):
        item = value[key]
        if not isinstance(item, str) or not item.startswith("sha256:") or len(item) != len("sha256:") + 64:
            errors.append(f"capability.{key} must be a sha256 hash")
    return errors


def run_timing(args: argparse.Namespace) -> tuple[dict[str, Any], dict[str, str]]:
    state = load_object(args.state)
    if args.operation == "validate-timing":
        if args.payload is None:
            raise EngineCheckError("validate-timing requires --payload")
        result = validate_timing(state, load_object(args.payload))
    elif args.operation == "next":
        result = next_procedure(state)
    else:
        result = derive_permissions(state)
    return result, {"timing_state": state_hash(state)}


def _engine_decisions(path: Path | None) -> dict[str, Any] | None:
    if path is None:
        return None
    value = load_object(path)
    errors = validate_engine_decisions(value)
    if errors:
        raise EngineCheckError("invalid engine-decisions.v1: " + "; ".join(errors))
    return value


def run_effect(args: argparse.Namespace) -> tuple[dict[str, Any], dict[str, str]]:
    state, program = load_object(args.state), load_object(args.program)
    decisions = _engine_decisions(getattr(args, "decisions", None))
    hashes = {"effect_state": hash_value(state), "effect_program": canonical_hash(program)}
    if decisions is not None:
        hashes["engine_decisions"] = canonical_hash(decisions)
    return apply_program(state, program, decisions=decisions), hashes


def _cleanup_decisions(path: Path | None) -> dict[str, Any] | None:
    if path is None:
        return None
    value = load_object(path)
    if errors := validate_cleanup_decisions(value):
        raise EngineCheckError("invalid cleanup decisions: " + "; ".join(errors))
    return value


def run_resolution(args: argparse.Namespace) -> tuple[dict[str, Any], dict[str, str]]:
    timing_state = load_object(args.timing_state)
    effect_state = load_object(args.effect_state)
    program = load_object(args.program) if args.program else None
    decisions = _cleanup_decisions(args.cleanup_decisions)
    result = resolve_with_program(timing_state, args.item_id, effect_state, program, decisions, engine_decisions=_engine_decisions(getattr(args, "decisions", None)))
    hashes = {
        "timing_state": state_hash(timing_state), "effect_state": hash_value(effect_state),
        "effect_program": canonical_hash(program) if program is not None else canonical_hash(None),
    }
    if decisions is not None:
        hashes["cleanup_decisions"] = canonical_hash(decisions)
    if getattr(args, "decisions", None) is not None:
        hashes["engine_decisions"] = canonical_hash(load_object(args.decisions))
    return result, hashes


def run_cleanup(args: argparse.Namespace) -> tuple[dict[str, Any], dict[str, str]]:
    state = load_object(args.state)
    decisions = _cleanup_decisions(args.cleanup_decisions)
    result = perform_lethal_cleanup(
        state,
        replacement_event_order=(decisions or {}).get("replacement_event_order"),
        replacement_choices=(decisions or {}).get("replacement_choices"),
    )
    hashes = {"effect_state": hash_value(state)}
    if decisions is not None:
        hashes["cleanup_decisions"] = canonical_hash(decisions)
    return result, hashes


def run_play(args: argparse.Namespace) -> tuple[dict[str, Any], dict[str, str]]:
    timing_state, effect_state, declaration = load_object(args.timing_state), load_object(args.effect_state), load_object(args.declaration)
    decisions = _engine_decisions(getattr(args, "decisions", None))
    program = load_object(args.program) if args.program else None
    result = play_card(timing_state, effect_state, declaration, engine_decisions=decisions, effect_program=program)
    problems = validate_play_result(result)
    if problems:
        raise EngineCheckError("inconsistent play result: " + "; ".join(problems))
    hashes = {"timing_state": state_hash(timing_state), "effect_state": hash_value(effect_state), "play_declaration": canonical_hash(declaration)}
    if decisions is not None:
        hashes["engine_decisions"] = canonical_hash(decisions)
    if program is not None:
        hashes["effect_program"] = canonical_hash(program)
    return result, hashes


def run_turn_step(args: argparse.Namespace) -> tuple[dict[str, Any], dict[str, str]]:
    timing_state, effect_state = load_object(args.timing_state), load_object(args.effect_state)
    decisions = _engine_decisions(getattr(args, "decisions", None))
    if args.step == "begin_ending":
        result = begin_ending_step(timing_state, effect_state, decisions)
    elif args.step == "run_expiration":
        result = run_expiration_step(timing_state, effect_state)
    elif args.step == "declare_terminal":
        declaration = load_object(args.declaration) if getattr(args, "declaration", None) else None
        result = declare_terminal(timing_state, effect_state, decisions, declaration=declaration)
    elif args.step in TURN_CYCLE_STEPS:
        result = TURN_CYCLE_STEPS[args.step](timing_state, effect_state, decisions)
    else:
        result = TERMINAL_STEPS[args.step](timing_state, effect_state, decisions)
    hashes = {"timing_state": state_hash(timing_state), "effect_state": hash_value(effect_state)}
    if decisions is not None:
        hashes["engine_decisions"] = canonical_hash(decisions)
    return result, hashes


def run_combat_step(args: argparse.Namespace) -> tuple[dict[str, Any], dict[str, str]]:
    timing_state, effect_state = load_object(args.timing_state), load_object(args.effect_state)
    decisions = _engine_decisions(getattr(args, "decisions", None))
    result = COMBAT_STEPS[args.step](timing_state, effect_state, decisions)
    hashes = {"timing_state": state_hash(timing_state), "effect_state": hash_value(effect_state)}
    if decisions is not None:
        hashes["engine_decisions"] = canonical_hash(decisions)
    return result, hashes


def run_control_step(args: argparse.Namespace) -> tuple[dict[str, Any], dict[str, str]]:
    timing_state, effect_state = load_object(args.timing_state), load_object(args.effect_state)
    decisions = _engine_decisions(getattr(args, "decisions", None))
    result = CONTROL_STEPS[args.step](timing_state, effect_state, decisions)
    hashes = {"timing_state": state_hash(timing_state), "effect_state": hash_value(effect_state)}
    if decisions is not None:
        hashes["engine_decisions"] = canonical_hash(decisions)
    return result, hashes


def run_standard_move(args: argparse.Namespace) -> tuple[dict[str, Any], dict[str, str]]:
    timing_state, effect_state, declaration = load_object(args.timing_state), load_object(args.effect_state), load_object(args.declaration)
    decisions = _engine_decisions(getattr(args, "decisions", None))
    result = standard_move(timing_state, effect_state, declaration, decisions)
    hashes = {"timing_state": state_hash(timing_state), "effect_state": hash_value(effect_state), "move_declaration": canonical_hash(declaration)}
    if decisions is not None:
        hashes["engine_decisions"] = canonical_hash(decisions)
    return result, hashes


def add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--decisions", type=Path, help="engine-decisions.v1 envelope (ADR-0005)")
    parser.add_argument("--include-raw", action="store_true")
    parser.add_argument("--assumption", action="append", default=[])
    parser.add_argument("--missing-information", action="append", default=[])
    parser.add_argument("--output", type=Path)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run Chronicle engines and emit engine-check.v1")
    sub = parser.add_subparsers(dest="command", required=True)
    timing = sub.add_parser("timing")
    timing.add_argument("state", type=Path)
    timing.add_argument("--operation", choices=["validate-timing", "next", "permissions"], default="validate-timing")
    timing.add_argument("--payload", type=Path)
    add_common(timing)
    effect = sub.add_parser("effect")
    effect.add_argument("state", type=Path)
    effect.add_argument("program", type=Path)
    add_common(effect)
    resolution = sub.add_parser("resolution")
    resolution.add_argument("timing_state", type=Path)
    resolution.add_argument("item_id")
    resolution.add_argument("effect_state", type=Path)
    resolution.add_argument("program", type=Path, nargs="?", default=None, help="omit for a permanent with no rules text to execute")
    resolution.add_argument("--cleanup-decisions", type=Path)
    add_common(resolution)
    cleanup = sub.add_parser("cleanup")
    cleanup.add_argument("state", type=Path)
    cleanup.add_argument("--cleanup-decisions", type=Path)

    turn = sub.add_parser("turn-step")
    turn.add_argument("timing_state", type=Path)
    turn.add_argument("effect_state", type=Path)
    turn.add_argument("--step", choices=["begin_ending", "run_expiration"] + sorted(TERMINAL_STEPS) + sorted(TURN_CYCLE_STEPS), required=True)
    turn.add_argument("--declaration", type=Path, help="declared terminal (reason concession|external) for --step declare_terminal")
    add_common(turn)

    combat_step = sub.add_parser("combat-step")
    combat_step.add_argument("timing_state", type=Path)
    combat_step.add_argument("effect_state", type=Path)
    combat_step.add_argument("--step", choices=sorted(COMBAT_STEPS), required=True)
    add_common(combat_step)

    control = sub.add_parser("control-step")
    control.add_argument("timing_state", type=Path)
    control.add_argument("effect_state", type=Path)
    control.add_argument("--step", choices=sorted(CONTROL_STEPS), required=True)
    add_common(control)

    move = sub.add_parser("standard-move")
    move.add_argument("timing_state", type=Path)
    move.add_argument("effect_state", type=Path)
    move.add_argument("declaration", type=Path)
    add_common(move)

    play = sub.add_parser("play")
    play.add_argument("timing_state", type=Path)
    play.add_argument("effect_state", type=Path)
    play.add_argument("declaration", type=Path)
    play.add_argument("--program", type=Path)
    add_common(cleanup)
    add_common(play)
    validate = sub.add_parser("validate")
    validate.add_argument("artifact", type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "validate":
            errors = validate_engine_check(load_object(args.artifact))
            if errors:
                raise EngineCheckError("; ".join(errors))
            print("OK: valid engine-check.v1")
            return 0
        runner = {"timing": run_timing, "effect": run_effect, "resolution": run_resolution, "cleanup": run_cleanup, "play": run_play, "turn-step": run_turn_step, "combat-step": run_combat_step, "standard-move": run_standard_move, "control-step": run_control_step}[args.command]
        kind = {"turn-step": "turn_step", "combat-step": "combat_step", "standard-move": "standard_move", "control-step": "control_step"}.get(args.command, args.command)
        result, input_hashes = runner(args)
        check = build_engine_check(
            kind,
            result,
            input_hashes=input_hashes,
            assumptions=args.assumption,
            missing_information=args.missing_information,
            include_raw=args.include_raw,
        )
        payload = json.dumps(check, ensure_ascii=False, indent=2) + "\n"
        if args.output:
            args.output.write_text(payload, encoding="utf-8")
        else:
            print(payload, end="")
        return 0
    except (EngineCheckError, OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
