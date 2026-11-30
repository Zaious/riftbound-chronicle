#!/usr/bin/env python3
"""
Battlefield control, Conquer, Hold and scoring — ADR-0009 (G2).

Procedures over the timing/effect pair, in the style of combat.py:
`resolve_battlefield_control` (468.5 after a Combat, 348.2 after a Non-Combat
Showdown), `stage_showdown` / `open_showdown` (316.8.b, 323.7, 323.11, 345),
`run_board_cleanup` (323.5, 323.10, 323.10.a), `run_scoring_step` (315.2.b
Hold). Scoring (471–473) is one atomic transaction: control change, ledger,
point or draw-instead, and Score triggers commit together or not at all. The
victory condition (474) is reported as facts and never enacted (G3).
"""

from __future__ import annotations

import argparse
import state_copy
import json
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import engine_decisions as _ed  # noqa: E402
from combat import IN_PROGRESS as COMBAT_IN_PROGRESS, _base as _combat_base, _commit, _invalid, _refuse, _unsupported, _validate_both, combined_input_hash, units_at  # noqa: E402
from effect_ir import DEFAULT_TURN_ID, ExternalInputRequired, IllegalDecision, PlayerSelectionRequired, _bump_identity, battlefield_identity, find_location, hash_value, object_identity, perform_draw, same_side, team_state, zone_class, effects_for, object_triggers, point_gain_prohibited_by  # noqa: E402
from rules_core import apply_terminal_event, schedule_triggered_items, state_hash  # noqa: E402

CONTROL_STEP_VERSION = "riftbound-control-step-result.v1"
SCORE_TRIGGER_FIELDS = {"conquer": "conquer_triggers", "hold": "hold_triggers"}
SHOWDOWN_LOCATION_DECISION_ID = "showdown_location"


class ScoringUnsupported(Exception):
    def __init__(self, code: str, reason: str, locators: list[str]):
        super().__init__(reason)
        self.code, self.reason, self.locators = code, reason, locators


class ScoringDecisionRequired(Exception):
    """ADR-0010 §2: the draw-instead Burns Out and needs an external receipt or a beneficiary choice; nothing commits."""

    def __init__(self, code: str, reason: str, decision_ids: list[str], controller: str | None, chance: dict[str, Any] | None = None):
        super().__init__(reason)
        self.code, self.reason, self.decision_ids, self.controller = code, reason, decision_ids, controller
        self.chance = chance


def _base(step: str, timing_state: dict[str, Any], effect_state: dict[str, Any]) -> dict[str, Any]:
    return {**_combat_base(step, timing_state, effect_state), "schema_version": CONTROL_STEP_VERSION}


# ------------------------------------------------------------------ facts --

def mode_of_play(effect_state: dict[str, Any]) -> tuple[int | None, ScoringUnsupported | None]:
    """The Victory Score comes from the Mode of Play (458.3); it is never guessed."""
    mode = effect_state.get("mode")
    if not isinstance(mode, dict) or not isinstance(mode.get("victory_score"), int):
        return None, ScoringUnsupported("mode_unknown", "the Mode of Play (Victory Score) is not in the state; scoring needs it (458.3, 473.1)", ["Core 458.3", "Core 473.1"])
    if mode.get("teams") or any(isinstance(p, dict) and p.get("team_id") for p in effect_state["players"].values()):
        return None, ScoringUnsupported("team_scoring", "scoring with teammates (471.1.a, 315.2.b.3) is not modelled", ["Core 471.1.a", "Core 315.2.b.3"])
    # package 25: what card effects add to it (Core 194.3.a, effect_ir.victory_score)
    from effect_ir import victory_score
    return victory_score(effect_state), None


def points_of(effect_state: dict[str, Any], player: str) -> int:
    return int(effect_state["players"][player].get("points", 0))


def victory_check(effect_state: dict[str, Any]) -> dict[str, Any]:
    """Core 474 as facts: who is at or above the Victory Score, whether one of
    them alone leads, or whether the threshold is reached in a tie. No winner
    is declared and nothing ends — the terminal state is G3."""
    victory_score, problem = mode_of_play(effect_state)
    if problem is not None:
        return {"available": False, "reason": problem.code}
    scores = {player: points_of(effect_state, player) for player in effect_state["players"]}
    threshold_met = sorted(p for p, s in scores.items() if s >= victory_score)
    top = max(scores.values()) if scores else 0
    leaders = [p for p, s in scores.items() if s == top]
    strict_leader = leaders[0] if len(leaders) == 1 and top >= victory_score else None
    return {"available": True, "victory_score": victory_score, "points": scores, "threshold_met": threshold_met,
            "strict_leader": strict_leader, "tied_at_threshold": bool(threshold_met) and strict_leader is None, "terminal_state": "not_modelled (G3)"}


def scored_this_turn(effect_state: dict[str, Any], player: str, turn_id: str) -> list[str]:
    ledger = effect_state["players"][player].get("scored_this_turn") or {}
    return list(ledger.get(turn_id, []))


# ------------------------------------------------------------------ scoring --

def assigned_excess(combat: dict[str, Any] | None, player: str, battlefield_id: str) -> int | None:
    """Package 12 (Tryndamere - Barbarian; the site owner's ruling 2026-10-14, the community reading, noted as such): the
    excess Combat Damage `player` assigned to enemy units in the Combat at `battlefield_id` that `player` attacked in -
    over every unit, what was assigned beyond the lethal amount for it (its marked damage and the replacements previewed
    on the assignment counted, Core 2026-10-09 467.2.c.4, 467.2.c.5); spell damage is no part of it. None when the
    conquer did not come after an attack by `player` there."""
    if not combat or combat.get("battlefield") != battlefield_id or combat.get("attacker") != player:
        return None
    receipt = (combat.get("assignments") or {}).get("attacker") or {}
    if receipt.get("assigning_player") != player:
        return None
    return sum(max(0, int(e.get("raw_assigned", 0)) - int(e.get("min_lethal_raw", 0))) for e in receipt.get("entries") or [])


def _score_triggers(effect_state: dict[str, Any], player: str, battlefield_id: str, how: str, turn_id: str,
                    combat: dict[str, Any] | None = None, previous_controller: Any = "unknown") -> list[dict[str, Any]]:
    """Core 473.2 / 383.4.c–d: a Unit's own trigger fires when that Unit, the
    scoring player's, is at the Battlefield scored (scope unit_here); a
    player-referencing trigger fires from any board object the scoring player
    controls (scope controller); the Battlefield's own trigger belongs to its
    controller (190.6). Only modelled board objects can be sources - and, since
    2026-09-27, a Legend in its controller's Legend Zone, where a Legend's
    abilities work (Core 107.4, 174.7; the same test turn_cycle._phase_triggers
    and watchers.source_active make): its "When you conquer" references the
    player Conquering (383.4.c.2.b). A Legend is never a Unit at the Battlefield,
    so a unit_here descriptor on it never fires."""
    field = SCORE_TRIGGER_FIELDS[how]
    batch_id = f"score:{battlefield_id}:{turn_id}:{how}"
    descriptors: list[dict[str, Any]] = []
    for object_id in sorted(effect_state["objects"]):
        obj = effect_state["objects"][object_id]
        location = find_location(effect_state, object_id)
        in_legend_zone = (location is not None and location[0] == "player" and location[2] == "legend_zone"
                          and obj.get("kind") == "legend")
        # 2026-09-27 (package 6, Core 385.2): a card outside the board whose Conquer Effect says where
        # it works ("When you conquer, ... this from your trash ...") - read from that zone of its
        # owner, only there, and only for its owner's Conquer; its other descriptors are not
        from_zone = [d for d in obj.get(field, []) or [] if d.get("functions_from")]
        if from_zone and location is not None and location[0] == "player" and location[1] == obj.get("owner") \
                and obj.get("owner") == player:
            for descriptor in from_zone:
                if location[2] not in descriptor["functions_from"] or descriptor.get("scope") != "controller":
                    continue
                copied = {k: v for k, v in descriptor.items() if k not in ("scope", "functions_from")}
                copied.update({"trigger_kind": "triggered", "batch_id": batch_id, "batch_sequence": 0,
                               "scored_battlefield": battlefield_id, "how": how, "scope": "controller",
                               "functions_from": list(descriptor["functions_from"]),
                               "source_identity": object_identity(effect_state, object_id) or f"{object_id}@0"})
                descriptors.append(copied)
        if obj.get("controller") != player or not (zone_class(location) == "board" or in_legend_zone):
            continue
        # set 2 package A2 (Last Rites [Effect Text]): its printed abilities and those its attached cards' Effect Text gave
        # it (effect_ir.object_triggers: an attached card's own printed text is inactive, Core 435.1.c, 721.2)
        own = object_triggers(effect_state, object_id, field)
        crossing = obj.get("kind") == "unit" and bool(
            effects_for(effect_state, object_id, "score_effects_interchangeable", active_only=True))
        if crossing:
            # set 2 package A2 (Skyfall of Areion [Effect Text]): its abilities for the other kind of scoring work too -
            # every one of them, a "first time ... each turn" one with its limit kept (GPT A2 ruling 10)
            other = SCORE_TRIGGER_FIELDS["hold" if how == "conquer" else "conquer"]
            own += [{**d, "_crossed": True} for d in object_triggers(effect_state, object_id, other)]
        for descriptor in own:
            if descriptor.get("functions_from"):
                continue   # it works only from the zone it names, never from the board (Core 385.2)
            scope = descriptor.get("scope", "unit_here")
            if scope == "controller_or_ally":
                # set 2 package A2 (Renata Glasc - Chem-Baroness, "When you or an ally hold"): an ally's hold triggers it
                # too. With no teams there is no ally, and it is the controller's hold; teams are not modelled, so a state
                # with teams is refused by name rather than read as the controller's alone (GPT's A2 review, reading 6)
                if team_state(effect_state):
                    raise ScoringUnsupported("ally_scope_unsupported",
                                             f"{object_id}'s hold trigger also reads an ally's hold; teams are not modelled",
                                             ["Core 383.4.d.2.b"])
                scope = "controller"
            if scope == "unit_here" and (obj.get("kind") != "unit" or find_location(effect_state, object_id) != ("battlefield", battlefield_id, None)):
                continue
            if (descriptor.get("condition") or {}).get("kind") == "battlefield_was_uncontrolled":
                # set 2 package A2 (Yone - Blademaster): part of the Trigger Condition (Core 383.2.a.1) - the Battlefield
                # had no controller before this conquer (190.2.b); a conquer from an opponent does not meet it
                if how != "conquer" or previous_controller is not None:
                    continue
                descriptor = {k: v for k, v in descriptor.items() if k != "condition"}
            elif (descriptor.get("condition") or {}).get("kind") == "assigned_excess_after_attack":
                # package 12 (Tryndamere - Barbarian): part of the Trigger Condition (Core 383.2.a.1), read as the
                # conquer is processed - from the Combat that ended in it
                excess = assigned_excess(combat, player, battlefield_id)
                if excess is None or excess < descriptor["condition"]["at_least"]:
                    continue
                # set 2 (2026-10-29, Sivir - Ambitious: "... you may deal that much to an enemy unit."): the excess the
                # condition read rides with the trigger - what "that much" names (effect_ir amount_ref noted_excess)
                descriptor = {**{k: v for k, v in descriptor.items() if k != "condition"}, "noted_excess": excess}
            elif descriptor.get("condition") is not None:
                # 2026-10-08 package 10 (Core 383.2.a.1, Garen - Might of Demacia (Starter)): a player-level score
                # trigger's conditional statement is part of its Trigger Condition, read now - the score just processed -
                # with THAT battlefield (the one scored) as its "here"; not met, it does not trigger
                from effect_ir import evaluate_condition
                if not evaluate_condition(effect_state, descriptor["condition"], controller=player, object_id=battlefield_id):
                    continue
                descriptor = {k: v for k, v in descriptor.items() if k != "condition"}
            if descriptor.get("occurrence") == "first_each_turn":
                # set 2 package A2 (Lucian - Merciless): only on this Unit's first conquer this turn (Core 383.1)
                identity = object_identity(effect_state, object_id) or f"{object_id}@0"
                done = ((effect_state["players"][player].get("unit_conquests_this_turn") or {}).get(turn_id) or {}).get(
                    identity, 0)
                # GPT A2 ruling 10: one usage record whichever kind of scoring met it - crossed to a hold by Skyfall of
                # Areion it is the first time of either; a use recorded this turn ends it for both (383.3.e)
                key = f"{identity}:{descriptor['trigger_id']}"
                uses = (effect_state["players"][player].get("score_trigger_uses_this_turn") or {}).get(turn_id) or []
                if key in uses or (how == "conquer" and done != 1) or (how != "conquer" and not crossing):
                    continue
                if crossing:
                    effect_state["players"][player]["score_trigger_uses_this_turn"] = {turn_id: sorted(uses + [key])}
            copied = {k: v for k, v in descriptor.items() if k not in ("scope", "occurrence", "_crossed")}
            copied.update({"trigger_kind": "triggered", "batch_id": batch_id, "batch_sequence": 0, "scored_battlefield": battlefield_id, "how": how, "scope": scope,
                           "source_identity": object_identity(effect_state, object_id) or f"{object_id}@0"})
            descriptors.append(copied)
    battlefield = effect_state["battlefields"][battlefield_id]
    controller = battlefield.get("controller")
    if controller == player:
        for descriptor in battlefield.get(field, []) or []:
            condition = descriptor.get("condition")
            if condition is not None:
                # package 9 (Core 383.2.a.1, The Grand Plaza): the conditional statement right after "When you hold
                # here" is part of the Trigger Condition, read now - the Hold just processed; not met, it does not
                # trigger. Once on the Chain it resolves whatever happens to the count.
                from effect_ir import evaluate_condition
                if not evaluate_condition(effect_state, condition, controller=controller, object_id=battlefield_id):
                    continue
                descriptor = {k: v for k, v in descriptor.items() if k != "condition"}
            descriptors.append({**descriptor, "controller": controller, "source_object": battlefield_id, "trigger_kind": "triggered", "batch_id": batch_id, "batch_sequence": 0,
                                "scored_battlefield": battlefield_id, "how": how, "scope": "battlefield", "source_identity": battlefield_identity(effect_state, battlefield_id) or f"{battlefield_id}@0"})
    return descriptors


def score_battlefield(effect_state: dict[str, Any], player: str, battlefield_id: str, how: str, turn_id: str, decisions: dict[str, Any] | None = None,
                      combat: dict[str, Any] | None = None,
                      turns_taken: dict[str, int] | None = None,
                      previous_controller: Any = "unknown") -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    """Core 471–473 on a copy of the effect state: once per Battlefield per
    turn (472); up to one point (473.1); a Conquer that would reach the
    Victory Score gains the Final Point only if every Battlefield was scored
    this turn, otherwise the player draws instead (473.1.b.1) — a draw that
    would Burn Out raises ScoringUnsupported so the caller commits nothing.
    Returns (next effect, record, Score trigger descriptors)."""
    victory_score, problem = mode_of_play(effect_state)
    if problem is not None:
        raise problem
    working = state_copy.deepcopy(effect_state)
    ledger_before = scored_this_turn(working, player, turn_id)
    record: dict[str, Any] = {"player": player, "battlefield": battlefield_id, "how": how, "turn_id": turn_id, "points_before": points_of(working, player)}
    if battlefield_id in ledger_before:
        record.update({"scored": False, "reason": "already_scored_this_turn", "points_after": record["points_before"], "rule_locators": ["Core 472", "Core 473.2.c"]})
        return working, record, []
    # set 2 package A2 (Forgotten Monument: "Players can't score here until their third turn."): a player who has not
    # yet begun their Nth turn does not score here - no point, no Score trigger; control is established all the same
    until = (working["battlefields"].get(battlefield_id) or {}).get("no_score_before_own_turn")
    if until is not None:
        taken = (turns_taken or {}).get(player)
        if not isinstance(taken, int):
            raise ScoringUnsupported("turns_taken_not_observed",
                                     f"{battlefield_id!r} says a player can't score there until their turn {until}; "
                                     f"{player}'s turns are not recorded", ["Core 471", "Core 472"])
        if taken < until:
            record.update({"scored": False, "reason": "cannot_score_here_yet", "points_after": record["points_before"],
                           "turns_taken": taken, "rule_locators": ["Core 471", "Core 472", "Core 190.6"]})
            return working, record, []
    ledger = ledger_before + [battlefield_id]
    working["players"][player]["scored_this_turn"] = {turn_id: ledger}
    stopped = point_gain_prohibited_by(working, player)
    if stopped is not None:
        # set 2 package A2 (Tianna Crownguard): the Score happens - the battlefield is scored this turn and its Score
        # abilities trigger - but its player can't gain the point (Core 054.1, 473.1)
        record.update({"scored": True, "gain": "prohibited", "prohibited_by": stopped,
                       "rule_locators": ["Core 471.1" if how == "conquer" else "Core 471.2", "Core 473.1", "Core 054.1"]})
    elif how == "conquer" and record["points_before"] + 1 >= victory_score:
        if set(ledger) == set(working["battlefields"]):
            working["players"][player]["points"] = record["points_before"] + 1
            record.update({"scored": True, "gain": "final_point", "rule_locators": ["Core 471.1", "Core 473.1.b", "Core 473.1.b.1"]})
        else:
            # ADR-0010 §2: the draw-instead is a real Draw — it can Burn Out
            # (432), which needs the receipt and beneficiary inputs before
            # anything commits, and can end the game (432.3.c).
            try:
                working, draw_event = perform_draw(working, player, 1, decisions=decisions, operation_prefix=f"burn_out:{player}:{turn_id}:score:{battlefield_id}")
            except (ExternalInputRequired, PlayerSelectionRequired) as exc:
                raise ScoringDecisionRequired(exc.reason_code, str(exc), exc.decision_ids, exc.controller, getattr(exc, "chance", None))
            except IllegalDecision as exc:
                raise ScoringDecisionRequired("decision_controller_mismatch", str(exc), [], None)
            except NotImplementedError as exc:
                raise ScoringUnsupported("burn_out_unsupported", str(exc), ["Core 432"])
            record.update({"scored": True, "gain": "draw_instead", "drew": draw_event["objects"], "identities_after": draw_event["identities_after"],
                           "burn_outs": draw_event["burn_outs"], "terminal_event": draw_event.get("terminal_event"),
                           "rule_locators": ["Core 471.1", "Core 473.1.b", "Core 473.1.b.1", "Core 124"] + (["Core 432"] if draw_event["burn_outs"] else [])})
    else:
        working["players"][player]["points"] = record["points_before"] + 1
        record.update({"scored": True, "gain": "point", "rule_locators": ["Core 471.1" if how == "conquer" else "Core 471.2", "Core 473.1"] + (["Core 473.1.a.1"] if how == "hold" else [])})
        if how == "hold":
            # set 2 package A2 (Needlessly Large Yordle): a point gained by Holding, counted for this turn - only in a game
            # where some card reads the count, so every other game keeps the state it had
            from effect_ir import reads_hold_points
            if reads_hold_points(working):
                held = int((working["players"][player].get("hold_points_this_turn") or {}).get(turn_id, 0))
                working["players"][player]["hold_points_this_turn"] = {turn_id: held + 1}
    record["points_after"] = points_of(working, player)
    triggers = _score_triggers(working, player, battlefield_id, how, turn_id, combat,
                               previous_controller=previous_controller)  # 383.4.c.2.c: a replaced point still triggers
    record["triggers"] = [t["trigger_id"] for t in triggers]
    return working, record, triggers


# ---------------------------------------------------- control resolution --

def resolve_battlefield_control(timing_state: dict[str, Any], effect_state: dict[str, Any], engine_decisions: dict[str, Any] | None = None) -> dict[str, Any]:
    """ADR-0009 §2, §4: after a decided Combat (468.5) or a closing Non-Combat
    Showdown (348.2.a), the one player whose Units remain establishes control
    if they did not hold it, Conquers unless already scored this turn, and
    their Score triggers form the chain; Contested is cleared (468.5.a). After
    a Combat with no Units left the Battlefield becomes Uncontrolled
    (468.5.b); after a Showdown with no Units left nothing changes here and
    the next board Cleanup decides (323.5). One transaction: all or nothing."""
    base = _base("resolve_battlefield_control", timing_state, effect_state)
    if problem := _validate_both(base, timing_state, effect_state, engine_decisions):
        return problem
    record = timing_state.get("combat")
    showdown = timing_state["showdown"]
    if record is not None and record.get("status") == "result_determined" and not record.get("result", {}).get("restage_required"):
        source, battlefield_id = "combat", record["battlefield"]
    elif record is not None and record.get("status") == "result_determined":
        return _refuse(base, "control_resolution_not_pending", "a both-remain No Result stages the Combat again (468.3.d.1); no control is established", ["Core 468.3.d.1"])
    elif showdown.get("active") and showdown.get("closing") and showdown.get("kind") == "non_combat":
        source, battlefield_id = "non_combat_showdown", showdown["battlefield"]
    else:
        return _refuse(base, "control_resolution_not_pending", "control is resolved after a decided Combat (468.5) or a closed Non-Combat Showdown (348.2); neither is pending", ["Core 468.5", "Core 348.2"])
    if timing_state["chain"]["items"] or timing_state["outstanding_tasks"]:
        return _refuse(base, "combat_chain_unfinished", "the chain and outstanding tasks must be finished first (468.4, 468.6)", ["Core 468.4", "Core 468.6"])
    if battlefield_id not in effect_state["battlefields"]:
        return _invalid(base, [f"battlefield {battlefield_id!r} is not in the state"])
    if team_state(effect_state):
        return _unsupported(base, "team_contest_unsupported",
                            f"control of {battlefield_id} would be resolved and Contested removed in a state with teams; "
                            "team contest and scoring are not modelled", ["Core 190.3.b", "Core 348.2", "Core 468.5"])
    present = units_at(effect_state, battlefield_id)
    remaining = sorted(present)
    battlefield = effect_state["battlefields"][battlefield_id]
    turn_id = effect_state.get("turn_id", DEFAULT_TURN_ID)
    next_effect = state_copy.deepcopy(effect_state)
    scoring = None
    triggers: list[dict[str, Any]] = []
    if len(remaining) == 1:
        player = remaining[0]
        if battlefield.get("controller") == player:
            control_step = "controller_unchanged"
        else:
            next_effect["battlefields"][battlefield_id]["controller"] = player
            # set 2 package A2 (Perched Grimwyrm): the Battlefields this player conquered this turn (Core 471.1) - read by
            # "play me only to a battlefield you conquered this turn", whether or not the conquer also scored
            conquered = (next_effect["players"][player].get("conquered_this_turn") or {}).get(turn_id) or []
            if battlefield_id not in conquered:
                next_effect["players"][player]["conquered_this_turn"] = {turn_id: conquered + [battlefield_id]}
            # set 2 package A2 (Lucian - Merciless): each of the player's Units there has conquered once more this turn,
            # counted per identity (Core 124) - what "the first time I conquer each turn" reads
            counts = dict((next_effect["players"][player].get("unit_conquests_this_turn") or {}).get(turn_id) or {})
            for unit_id in sorted(next_effect["battlefields"][battlefield_id].get("objects") or []):
                unit_obj = next_effect["objects"].get(unit_id) or {}
                if unit_obj.get("kind") == "unit" and unit_obj.get("controller") == player:
                    identity = object_identity(next_effect, unit_id) or f"{unit_id}@0"
                    counts[identity] = int(counts.get(identity, 0)) + 1
            next_effect["players"][player]["unit_conquests_this_turn"] = {turn_id: counts}
            try:
                next_effect, scoring, triggers = score_battlefield(next_effect, player, battlefield_id, "conquer", turn_id, engine_decisions,
                                                                   combat=record if source == "combat" else None,
                                                                   turns_taken=timing_state.get("turns_taken"),
                                                                   # set 2 package A2 (Yone - Blademaster): who it replaced
                                                                   previous_controller=battlefield.get("controller"))
            except ScoringUnsupported as exc:
                return _unsupported(base, exc.code, exc.reason, exc.locators, source=source, would_establish_control=player)
            except ScoringDecisionRequired as exc:
                return {**base, "valid": True, "committed": False, "reason_code": exc.code, "reason": exc.reason, "decision_ids": exc.decision_ids, "decision_controller": exc.controller,
                        **({"chance": exc.chance} if exc.chance else {}),
                        "rule_locators": ["Core 473.1.b.1", "Core 432.2"], "source": source, "would_establish_control": player}
            control_step = "control_established"
        next_effect["battlefields"][battlefield_id]["contested"] = False
        next_effect["battlefields"][battlefield_id]["contested_by"] = None
    elif not remaining:
        if source == "combat":
            next_effect["battlefields"][battlefield_id]["controller"] = None
            next_effect["battlefields"][battlefield_id]["contested"] = False
            next_effect["battlefields"][battlefield_id]["contested_by"] = None
            control_step = "uncontrolled"
        else:
            control_step = "deferred_to_board_cleanup"  # ADR-0009 §4: 468.5.b belongs to Combat; 323.5 decides later
    else:
        return _unsupported(base, "showdown_participants_inconsistent" if source != "combat" else "combat_participants_inconsistent",
                            f"Units of {remaining} are at {battlefield_id}; a decided Combat or a Non-Combat Showdown cannot end with both present (348.2, 468.3)", ["Core 348.2", "Core 468.3"])
    terminal = (scoring or {}).get("terminal_event")
    from resolution_bridge import _settle_trigger_orders
    failure = _settle_trigger_orders(triggers, engine_decisions, base) if terminal is None else None
    if failure is not None:
        return failure
    next_timing = state_copy.deepcopy(timing_state)
    if source == "combat":
        next_timing["combat"]["status"] = "control_resolved"
        next_timing["combat"]["control"] = {"step": control_step, "controller_after": next_effect["battlefields"][battlefield_id].get("controller"), "scoring": scoring}
    else:
        next_timing["showdown"] = {"active": False, "kind": None, "focus": None}
        next_timing["priority"] = next_timing["turn_player"] if next_timing.get("phase") == "main" else None
        next_timing["staged_showdowns"] = [s for s in next_timing.get("staged_showdowns", []) if s["battlefield"] != battlefield_id]
    if terminal is not None:
        # ADR-0010 §2, §4: the draw-instead ended the game inside this
        # transaction; the terminal is written here and nothing else runs.
        final_timing = apply_terminal_event(next_timing, next_effect, terminal)
        trace = {"source": source, "battlefield": battlefield_id, "remaining": remaining, "control_step": control_step, "controller_before": battlefield.get("controller"),
                 "controller_after": next_effect["battlefields"][battlefield_id].get("controller"), "scoring": scoring, "terminal": terminal,
                 "skipped_after_terminal": {"score_triggers": [t["trigger_id"] for t in triggers]}, "victory_check": victory_check(next_effect), "atomic": True}
        return _commit(base, final_timing, next_effect, trace=trace, locators=["Core 468.5", "Core 348.2.a", "Core 473.1.b.1", "Core 432.3.c", "Core 432.3.c.1", "Core 196"])
    scheduled = schedule_triggered_items(next_timing, triggers)
    if scheduled.get("applied") is not True:
        return _refuse(base, scheduled.get("reason_code", "trigger_schedule_failed"), "; ".join(scheduled.get("errors", [])) or "Score triggers could not be scheduled", ["Core 473.2"], trigger_result=scheduled)
    trace = {"source": source, "battlefield": battlefield_id, "remaining": remaining, "control_step": control_step, "controller_before": battlefield.get("controller"),
             "controller_after": next_effect["battlefields"][battlefield_id].get("controller"), "scoring": scoring, "scheduled_triggers": [t["trigger_id"] for t in triggers],
             "trigger_schedule": scheduled.get("transition"), "victory_check": victory_check(next_effect), "atomic": True}
    return _commit(base, scheduled["next_state"], next_effect, trace=trace,
                   locators=["Core 190.4", "Core 468.5", "Core 468.5.a", "Core 468.5.b", "Core 468.5.d", "Core 468.5.e", "Core 348.2.a", "Core 348.2.a.1", "Core 471.1", "Core 472", "Core 473", "Core 473.2"])


# ------------------------------------------------ Non-Combat Showdowns --

def _ongoing_at(timing_state: dict[str, Any], battlefield_id: str) -> str | None:
    """What is ongoing at the Battlefield (ADR-0009 §9: a merely staged
    Showdown or Combat is not ongoing and exempts nothing)."""
    showdown = timing_state["showdown"]
    if showdown.get("active") and showdown.get("battlefield") == battlefield_id:
        return "showdown"
    combat = timing_state.get("combat")
    if combat is not None and combat["battlefield"] == battlefield_id and combat["status"] in COMBAT_IN_PROGRESS:
        return "combat"
    return None


def showdown_candidates(timing_state: dict[str, Any], effect_state: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Battlefields where a Non-Combat Showdown is Staged (316.8.b, 323.7,
    323.7.a, 344.2): Contested was applied, the applier's Units are present,
    no other player's Units are (that is a Combat, 463), and nothing is
    ongoing there."""
    candidates: list[dict[str, Any]] = []
    considered: list[dict[str, Any]] = []
    for battlefield_id in sorted(effect_state["battlefields"]):
        battlefield = effect_state["battlefields"][battlefield_id]
        applier = battlefield.get("contested_by")
        controllers = sorted(units_at(effect_state, battlefield_id))
        record = {"battlefield": battlefield_id, "contested": bool(battlefield.get("contested")), "contested_by": applier, "controllers": controllers}
        if not battlefield.get("contested") or applier is None:
            record["verdict"] = "not_contested"
        elif applier not in controllers:
            record["verdict"] = "applier_absent"
        elif len(controllers) > 1:
            record["verdict"] = "opposing_units_present"
        elif (ongoing := _ongoing_at(timing_state, battlefield_id)) is not None:
            record["verdict"] = f"{ongoing}_ongoing"
        else:
            record["verdict"] = "staged"
            candidates.append({"battlefield": battlefield_id, "battlefield_identity": battlefield_identity(effect_state, battlefield_id) or f"{battlefield_id}@0", "contested_by": applier})
        considered.append(record)
    return candidates, considered


def _cleanup_boundary(timing_state: dict[str, Any], within_cleanup: bool = False) -> str | None:
    # ADR-0010 §5 / Core 320: inside run_cleanup Pending chain items stay and
    # the Cleanup task itself is being handled.
    if not within_cleanup and (timing_state["chain"]["items"] or timing_state["outstanding_tasks"]):
        return "requires_quiet_cleanup_boundary"
    return None


def stage_showdown(timing_state: dict[str, Any], effect_state: dict[str, Any], engine_decisions: dict[str, Any] | None = None, *, within_cleanup: bool = False) -> dict[str, Any]:
    """Core 323.7: at a quiet Cleanup boundary, rebuild the set of staged
    Non-Combat Showdowns from the board. Zero candidates is a supported no-op
    that also drops stale entries (323.7.a)."""
    base = _base("stage_showdown", timing_state, effect_state)
    if problem := _validate_both(base, timing_state, effect_state, engine_decisions):
        return problem
    if code := _cleanup_boundary(timing_state, within_cleanup):
        return _refuse(base, code, "Showdowns are staged during a Cleanup with nothing on the chain and no outstanding task (323.7)", ["Core 318", "Core 323.7"])
    candidates, considered = showdown_candidates(timing_state, effect_state)
    next_timing = state_copy.deepcopy(timing_state)
    next_timing["staged_showdowns"] = candidates
    trace = {"considered": considered, "staged": [c["battlefield"] for c in candidates], "dropped": sorted({s["battlefield"] for s in timing_state.get("staged_showdowns", [])} - {c["battlefield"] for c in candidates}),
             "outcome": "staged" if candidates else "no_staged_showdown"}
    return _commit(base, next_timing, state_copy.deepcopy(effect_state), trace=trace, locators=["Core 316.8.b", "Core 323.7", "Core 323.7.a", "Core 344.2"])


def open_showdown(timing_state: dict[str, Any], effect_state: dict[str, Any], engine_decisions: dict[str, Any] | None = None, *, within_cleanup: bool = False) -> dict[str, Any]:
    """Core 323.11, 345: in a Neutral Open State with staged Non-Combat
    Showdowns and no Combat staged, the Turn Player chooses one (several need
    a location_selection `showdown_location`); it opens as a non_combat
    Showdown whose Focus goes to the player who applied Contested."""
    base = _base("open_showdown", timing_state, effect_state)
    if problem := _validate_both(base, timing_state, effect_state, engine_decisions):
        return problem
    if code := _cleanup_boundary(timing_state, within_cleanup):
        return _refuse(base, code, "a Showdown opens during a Cleanup with nothing on the chain and no outstanding task (323.11)", ["Core 318", "Core 323.11"])
    if timing_state["showdown"]["active"]:
        return _refuse(base, "not_neutral_open_state", "323.11 opens a Showdown only from a Neutral Open State; one is already ongoing", ["Core 323.11", "Core 344"])
    combat = timing_state.get("combat")
    if combat is not None and combat["status"] not in {"staged", "closed"}:
        return _refuse(base, "combat_in_progress", f"a Combat ({combat['combat_id']}) is already in progress; another Showdown cannot open", ["Core 323.11", "Core 462"])
    staged = timing_state.get("staged_showdowns", [])
    if not staged:
        return _refuse(base, "no_staged_showdown", "no Non-Combat Showdown is staged; run stage_showdown at the Cleanup boundary first (323.7)", ["Core 323.7", "Core 323.11"])
    current, _ = showdown_candidates(timing_state, effect_state)
    still = {c["battlefield"]: c for c in current}
    live = [s for s in staged if s["battlefield"] in still and still[s["battlefield"]] == s]
    if not live:
        return _refuse(base, "showdown_no_longer_staged", f"none of the staged Showdowns {[s['battlefield'] for s in staged]} is still staged (323.7.a); re-run stage_showdown", ["Core 323.7.a"], staged_now=sorted(still))
    turn_player = timing_state["turn_player"]
    options = [s["battlefield"] for s in live]
    if len(live) == 1:
        chosen, selection = live[0], "sole_candidate"
    else:
        from effect_ir import ledger_note
        ledger_note("location", SHOWDOWN_LOCATION_DECISION_ID)   # package 15: the Turn Player picks where (323.11)
        entry = next((e for e in _ed.entries(engine_decisions, kind="location_selection") if e["decision_id"] == SHOWDOWN_LOCATION_DECISION_ID), None)
        if entry is None:
            return {**base, "valid": True, "committed": False, "reason_code": "location_selection_required",
                    "reason": f"Showdowns are staged at {options}; the Turn Player {turn_player} chooses where one begins (323.11)",
                    "decision_ids": [SHOWDOWN_LOCATION_DECISION_ID], "decision_controller": turn_player, "options": options, "rule_locators": ["Core 323.11"]}
        if entry["controller"] != turn_player:
            return _refuse(base, "decision_controller_mismatch", f"the Showdown location was chosen by {entry['controller']!r}; it is the Turn Player's choice (323.11)", ["Core 323.11"])
        if entry["value"] not in options:
            return _invalid(base, [f"location_selection {SHOWDOWN_LOCATION_DECISION_ID} names {entry['value']!r}; the staged Showdowns are {options}"])
        chosen, selection = next(s for s in live if s["battlefield"] == entry["value"]), "turn_player_decision"
    next_timing = state_copy.deepcopy(timing_state)
    next_timing["showdown"] = {"active": True, "kind": "non_combat", "focus": chosen["contested_by"], "battlefield": chosen["battlefield"], "focus_passes": []}
    next_timing["priority"] = chosen["contested_by"]
    next_timing["staged_showdowns"] = [s for s in live if s["battlefield"] != chosen["battlefield"]]
    trace = {"options": options, "chosen": chosen["battlefield"], "selection": selection, "focus": chosen["contested_by"], "still_staged": [s["battlefield"] for s in next_timing["staged_showdowns"]]}
    return _commit(base, next_timing, state_copy.deepcopy(effect_state), trace=trace, locators=["Core 323.11", "Core 344.2", "Core 345", "Core 316.8.b.1.a"])


# ----------------------------------------------------------- board Cleanup --

def _step_five(effect_state: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Core 323 step 5, read off the P3 topology rather than guessed.

    Returns (recalls, removals, still_hidden): what step 5 Recalls (loose
    non-Unit Gear and Runes at Battlefields, and anything in a Base that is
    not its controller's), then the Hidden cards whose
    Battlefield their controller does not control — and a count of the Hidden
    cards that stay facedown, which the public trace may know the size of but
    never the identity of.
    """
    from effect_ir import attachments, find_location

    recalls: list[dict[str, Any]] = []
    removals: list[dict[str, Any]] = []
    still_hidden = 0
    for object_id in sorted(effect_state["objects"]):
        obj = effect_state["objects"][object_id]
        location = find_location(effect_state, object_id)
        if location is None:
            continue
        if location[0] == "battlefield" and obj.get("kind") in {"gear", "rune"}:
            # 435.4: an attached card's location is its Top-Most card's, so it
            # is not "at" the Battlefield unattached and step 5 passes it by.
            if obj.get("attached_to") is None and not attachments(effect_state, object_id):
                recalls.append({"object_id": object_id, "from": f"battlefield:{location[1]}", "kind": obj.get("kind"),
                                "reason": "unattached_non_unit_at_battlefield"})
            continue
        if location[0] == "player" and location[2] == "base" and location[1] != obj.get("controller"):
            recalls.append({"object_id": object_id, "from": f"{location[1]}.base", "kind": obj.get("kind"),
                            "reason": "in_a_base_other_than_its_controllers"})
    for battlefield_id in sorted(effect_state["battlefields"]):
        battlefield = effect_state["battlefields"][battlefield_id]
        for entry in (battlefield.get("facedown") or {}).get("cards", []) or []:
            if entry.get("controller") != battlefield.get("controller"):
                removals.append({"object_id": entry["object_id"], "battlefield": battlefield_id,
                                 "hidden_controller": entry.get("controller"),
                                 "battlefield_controller": battlefield.get("controller")})
            else:
                still_hidden += 1
    return recalls, removals, still_hidden


def run_board_cleanup(timing_state: dict[str, Any], effect_state: dict[str, Any], engine_decisions: dict[str, Any] | None = None, *, steps: tuple[str, ...] = ("control_loss", "contested"), within_cleanup: bool = False) -> dict[str, Any]:
    """Core 323.5, 323.10, 323.10.a in an Open State: per Battlefield with no
    ongoing Showdown or Combat, a controller with no Units there loses control
    (step 4), Contested goes where its applier has no Units (step 8), and a
    removal that leaves Units of one non-controller re-applies Contested by
    that player (323.10.a); two different non-controllers is unsupported. The
    victory facts are reported. Step 5 (`recall_remove`, C-58) Recalls the
    unattached non-Unit Gear and Runes at Battlefields and everything sitting
    in someone else's Base, and sends a Hidden card whose Battlefield its
    controller does not control to its owner's Trash — all on this same
    working state."""
    base = _base("run_board_cleanup", timing_state, effect_state)
    if problem := _validate_both(base, timing_state, effect_state, engine_decisions):
        return problem
    if code := _cleanup_boundary(timing_state, within_cleanup):
        return _refuse(base, code, "the board Cleanup runs in an Open State with no outstanding task (323.5, 323.10)", ["Core 318", "Core 323.5", "Core 323.10"])
    if set(steps) - {"control_loss", "contested", "recall_remove"} or not steps:
        return _invalid(base, ["steps must be a non-empty subset of control_loss, recall_remove, contested"])
    next_effect = state_copy.deepcopy(effect_state)
    done_steps: list[dict[str, Any]] = []
    exempt: list[dict[str, Any]] = []
    removed: list[str] = []
    for battlefield_id in sorted(next_effect["battlefields"]):
        if (ongoing := _ongoing_at(timing_state, battlefield_id)) is not None:
            exempt.append({"battlefield": battlefield_id, "ongoing": ongoing})
            continue
        if "control_loss" not in steps:
            continue
        battlefield = next_effect["battlefields"][battlefield_id]
        present = units_at(next_effect, battlefield_id)
        controller = battlefield.get("controller")
        if controller is not None and controller not in present:
            battlefield["controller"] = None
            done_steps.append({"step": "control_lost", "battlefield": battlefield_id, "player": controller, "rule_locators": ["Core 323.5", "Core 190.4.c"]})
    step_five: dict[str, Any] | None = None
    if "recall_remove" in steps:
        # ADR-0015 §2: one program on this working state, so the Recalls and
        # the Hidden removals commit with the rest of the Cleanup or not at all.
        recalls, removals, still_hidden = _step_five(next_effect)
        step_five = {"recalled": recalls, "removed_hidden": removals, "still_hidden": still_hidden, "transitions": []}
        if recalls or removals:
            from effect_ir import CORE_RULESET as _CORE, FAQ_AS_OF as _FAQ, apply_program
            program = {
                "schema_version": "riftbound-effect-program.v1",
                "ruleset": {"core": _CORE, "faq_as_of": _FAQ},
                "program_id": "cleanup-step-5",
                "controller": timing_state.get("turn_player"),
                "effects": [{"op": "recall", "effect_id": f"recall:{item['object_id']}", "object_id": item["object_id"]}
                            for item in recalls]
                           + [{"op": "remove_hidden", "effect_id": f"hidden:{item['object_id']}", "object_id": item["object_id"]}
                              for item in removals],
            }
            result = apply_program(next_effect, program)
            if result.get("committed") is not True:
                return _unsupported(base, result.get("reason_code", "cleanup_step_five_failed"),
                                    result.get("reason", "; ".join(result.get("errors", [])) or "Cleanup step 5 failed"),
                                    ["Core 323.6", "Core 430", "Core 811"], step_five=step_five)
            next_effect = result["next_state"]
            step_five["transitions"] = [
                {"object_id": entry.get("object_id"), "op": entry.get("op"), "outcome": entry.get("outcome"),
                 "from": entry.get("from"), "to": entry.get("to") or entry.get("destination"),
                 "identity_after": entry.get("identity_after"),
                 "rule_locators": entry.get("rule_locators", [])}
                for entry in result["trace"]
            ]
            done_steps.extend({"step": "recalled" if entry["op"] == "recall" else "hidden_removed",
                               "object_id": entry["object_id"], "to": entry["to"],
                               "rule_locators": ["Core 323.6"]} for entry in step_five["transitions"])
    for battlefield_id in sorted(next_effect["battlefields"]):
        if _ongoing_at(timing_state, battlefield_id) is not None or "contested" not in steps:
            continue
        battlefield = next_effect["battlefields"][battlefield_id]
        present = units_at(next_effect, battlefield_id)
        applier = battlefield.get("contested_by")
        if battlefield.get("contested") and applier not in present and team_state(next_effect):
            return _unsupported(base, "team_contest_unsupported",
                                f"Contested at {battlefield_id} would change in a state with teams; team contest is not modelled",
                                ["Core 323.10", "Core 323.10.a"], battlefield=battlefield_id)
        if battlefield.get("contested") and applier not in present:
            battlefield["contested"] = False
            battlefield["contested_by"] = None
            removed.append(battlefield_id)
            done_steps.append({"step": "contested_removed", "battlefield": battlefield_id, "applier": applier, "rule_locators": ["Core 323.10"]})
            others = sorted(p for p in present if p != battlefield.get("controller"))
            if len(others) > 1:
                return _unsupported(base, "contested_reapplication_ambiguous", f"Units of {others}, none of whom controls {battlefield_id}, are there after Contested was removed; 323.10.a names one applier and the engine does not choose", ["Core 323.10.a"], battlefield=battlefield_id)
            if others:
                battlefield["contested"] = True
                battlefield["contested_by"] = others[0]
                done_steps.append({"step": "contested_reapplied", "battlefield": battlefield_id, "applier": others[0], "rule_locators": ["Core 323.10.a"]})
    trace = {"steps": done_steps, "requested_steps": list(steps), "exempt": exempt, "contested_removed": removed,
             "victory_check": victory_check(next_effect),
             **({"step_five": step_five} if step_five is not None else {})}
    return _commit(base, state_copy.deepcopy(timing_state), next_effect, trace=trace,
                   locators=["Core 190.4.a", "Core 190.4.c", "Core 323.5", "Core 323.6", "Core 323.10", "Core 323.10.a"])


# ------------------------------------------------------------ Scoring Step --

SCORING_TASK = "scoring_step"


def run_scoring_step(timing_state: dict[str, Any], effect_state: dict[str, Any], engine_decisions: dict[str, Any] | None = None) -> dict[str, Any]:
    """Core 315.2.b, 471.2: in the Beginning Phase (the phase fact is
    caller-supplied until G3) with an empty chain and no Showdown or Combat,
    the Turn Player Holds every Battlefield they control that they have not
    scored this turn, in Battlefield-id order, gaining a point each (Hold is
    never subject to the Final Point rule, 473.1.a.1); the Hold triggers of
    all held Battlefields are one batch. Control and Contested do not change.
    One transaction: all or nothing."""
    base = _base("run_scoring_step", timing_state, effect_state)
    if problem := _validate_both(base, timing_state, effect_state, engine_decisions):
        return problem
    if timing_state.get("phase") != "beginning":
        return _refuse(base, "scoring_step_requires_beginning_phase", "the Scoring Step is a step of the Beginning Phase (315.2.b); the phase fact must say beginning", ["Core 315.2.b", "Core 471.2"])
    if timing_state["chain"]["items"] or [t for t in timing_state["outstanding_tasks"] if t != SCORING_TASK]:
        return _refuse(base, "requires_quiet_cleanup_boundary", "the Scoring Step runs with nothing on the chain and no other outstanding task (315.2.b.1)", ["Core 315.2.b.1"])
    if timing_state["showdown"]["active"] or (timing_state.get("combat") is not None and timing_state["combat"]["status"] != "closed"):
        return _refuse(base, "showdown_or_combat_ongoing", "no Showdown or Combat is ongoing in the Beginning Phase", ["Core 315.2", "Core 344"])
    if timing_state.get("staged_showdowns"):
        return _refuse(base, "showdown_open_pending", "a staged Showdown must open before the Beginning Scoring Step can run", ["Core 323.11", "Core 315.2.b"])
    player = timing_state["turn_player"]
    turn_id = effect_state.get("turn_id", DEFAULT_TURN_ID)
    controlled = sorted(b for b, bf in effect_state["battlefields"].items() if bf.get("controller") == player)
    already = scored_this_turn(effect_state, player, turn_id)
    to_hold = [b for b in controlled if b not in already]
    next_effect = state_copy.deepcopy(effect_state)
    records: list[dict[str, Any]] = []
    triggers: list[dict[str, Any]] = []
    try:
        for battlefield_id in to_hold:
            next_effect, record, found = score_battlefield(next_effect, player, battlefield_id, "hold", turn_id, engine_decisions,
                                                           turns_taken=timing_state.get("turns_taken"))
            records.append(record)
            triggers += found
    except ScoringUnsupported as exc:
        return _unsupported(base, exc.code, exc.reason, exc.locators, would_hold=to_hold)
    except ScoringDecisionRequired as exc:
        return {**base, "valid": True, "committed": False, "reason_code": exc.code, "reason": exc.reason, "decision_ids": exc.decision_ids, "decision_controller": exc.controller,
                **({"chance": exc.chance} if exc.chance else {}), "rule_locators": ["Core 432.2"]}
    if not to_hold:
        _, problem = mode_of_play(effect_state)
        if problem is not None:
            return _unsupported(base, problem.code, problem.reason, problem.locators, would_hold=[])
    # One controller-scoped "When you hold" ability can trigger once for each
    # Battlefield successfully Held. Those are distinct trigger instances in
    # the same 315.2.b.2 batch, so duplicate ability ids are qualified by the
    # Score event's Battlefield before the controller orders the batch.
    trigger_counts: dict[str, int] = {}
    for descriptor in triggers:
        trigger_counts[descriptor["trigger_id"]] = trigger_counts.get(descriptor["trigger_id"], 0) + 1
    for descriptor in triggers:
        if trigger_counts[descriptor["trigger_id"]] > 1:
            ability_id = descriptor["trigger_id"]
            descriptor["trigger_id"] = f"{ability_id}@{descriptor['scored_battlefield']}"
            descriptor["source_trigger_id"] = ability_id
    batch_id = f"score:hold:{turn_id}:{player}"
    for descriptor in triggers:  # 315.2.b.2: one Task holds all Battlefields at once, so their triggers are one batch
        descriptor["batch_id"] = batch_id
        descriptor["batch_sequence"] = 0
    from resolution_bridge import _settle_trigger_orders
    failure = _settle_trigger_orders(triggers, engine_decisions, base)
    if failure is not None:
        return failure
    next_timing = state_copy.deepcopy(timing_state)
    next_timing["outstanding_tasks"] = [t for t in next_timing["outstanding_tasks"] if t != SCORING_TASK]
    if "turn_progress" in next_timing:  # ADR-0010 §1: the Channel step reads this flag
        next_timing["turn_progress"] = {**next_timing["turn_progress"], "scoring_complete": True}
    scheduled = schedule_triggered_items(next_timing, triggers)
    if scheduled.get("applied") is not True:
        return _refuse(base, scheduled.get("reason_code", "trigger_schedule_failed"), "; ".join(scheduled.get("errors", [])) or "Hold triggers could not be scheduled", ["Core 473.2.b"], trigger_result=scheduled)
    trace = {"player": player, "controlled": controlled, "held": to_hold, "skipped_already_scored": [b for b in controlled if b in already], "scoring": records,
             "scheduled_triggers": [t["trigger_id"] for t in triggers], "trigger_schedule": scheduled.get("transition"), "victory_check": victory_check(next_effect), "atomic": True}
    return _commit(base, scheduled["next_state"], next_effect, trace=trace, locators=["Core 315.2.b", "Core 315.2.b.2", "Core 471.2", "Core 472", "Core 473.1", "Core 473.1.a.1", "Core 473.2.b"])


def report_victory_facts(timing_state: dict[str, Any], effect_state: dict[str, Any], engine_decisions: dict[str, Any] | None = None) -> dict[str, Any]:
    """Core 474 as facts only (ADR-0009 §10): who is at or above the Victory
    Score, whether one of them alone leads, whether it is a tie. Nothing
    changes and no winner is declared; the terminal state is G3."""
    base = _base("victory_facts", timing_state, effect_state)
    if problem := _validate_both(base, timing_state, effect_state, engine_decisions):
        return problem
    facts = victory_check(effect_state)
    if not facts.get("available"):
        return _unsupported(base, facts["reason"], "the victory facts need the Mode of Play and no teams", ["Core 458.3", "Core 474"])
    return _commit(base, state_copy.deepcopy(timing_state), state_copy.deepcopy(effect_state), trace={"victory_check": facts, "winner_declared": False, "terminal_state": "not_modelled (G3)"}, locators=["Core 474"])


# ------------------------------------------------------------------------ CLI --

def _load(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return value


STEPS = {"resolve": resolve_battlefield_control, "stage_showdown": stage_showdown, "open_showdown": open_showdown, "board_cleanup": run_board_cleanup,
         "scoring_step": run_scoring_step, "victory_facts": report_victory_facts}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Chronicle Battlefield control and scoring procedures (ADR-0009)")
    parser.add_argument("step", choices=sorted(STEPS))
    parser.add_argument("timing_state", type=Path)
    parser.add_argument("effect_state", type=Path)
    parser.add_argument("--decisions", type=Path)
    args = parser.parse_args(argv)
    try:
        decisions = _load(args.decisions) if args.decisions else None
        output = STEPS[args.step](_load(args.timing_state), _load(args.effect_state), decisions)
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0 if output.get("valid") else 1
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
