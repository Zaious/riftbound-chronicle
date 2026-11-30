#!/usr/bin/env python3
"""C-55 (ADR-0014 §2): watchers, delayed triggers, per-turn counters and
trigger multipliers.

The typed trigger lists an object carries answer "what happens to *me*".
A watcher answers "what happens to anything I am told to watch": it names the
event kinds it reacts to, a scope, and an optional `condition.v1`, and it is
matched against the semantic events of C-54 rather than against a fixed
moment in the turn.

Four rules of the trigger chapter live here, each as behaviour rather than
prose:

  * 383.3.e — a trigger limited to once (or N times) a turn stops triggering
    for the rest of the turn once it has been performed that often.
  * 383.3.e.2.b — declining a "you may" at finalization means the ability was
    *not* performed, so it has not spent its use and can trigger again.
  * 124 — a delayed trigger is bound to the identities it was created with; a
    target that became a new object no longer matches, and the delayed trigger
    is dropped with its reason.
  * The visibility boundary of ADR-0013 §3 — a watcher may react to a public
    fact, but a watcher whose condition reads a card its controller may not
    see is refused rather than answered.

A multiplier ("this ability triggers an additional time") is not a
characteristic, so it is not a Core 478–482 layer: it lives in its own state
list and multiplies scheduling. It never applies to the copies it produced,
and a request beyond the declared depth is refused by name.
"""

from __future__ import annotations

from typing import Any

# "actor": the player who performed the event - "When YOU stun ..." is about who stunned,
# not whose unit was stunned (2026-09-24; "controller" compares the affected object's side).
# "player": the player the event happened to - "When YOU discard" is about whose hand the card
# left (the event's `player`), not whose effect it was nor the card's controller field
# (2026-09-26; Core 423.1: a player's hand into their trash)
# "responsible" (2026-09-27): the player responsible for the event's game action - "When YOU kill ..." is
# a kill you are responsible for (Core 412.4): a Kill instruction's controller (429.5.b), the player whose
# damage a Cleanup kill is attributed to (429.5.c.1, 429.5.c.2); a kill nobody is responsible for (412.2)
# matches no one. Only a `died` event carries it (game_events: responsible_player)
# "opponent_actor" (2026-10-06, package 9, Volibear - Imposing): "When an OPPONENT moves ..." - the event's actor is a
# player other than the watcher's controller (Core 412.1, 412.4: the player who performs the Move is responsible for it)
WATCH_SCOPES = {"self", "controller", "location", "any", "actor", "player", "responsible", "opponent_actor"}
# 2026-09-24: typed facts of the EVENT a watch may require, each named, none guessed.
#   object_kind              the object the event is about is a spell / unit / gear
#   object_controller_relation   that object is the watcher controller's (friendly) or not (enemy)
#   exclude_source           the object is not the watcher's own source ("another unit")
#   on_opponents_turn        the event happened on a turn that is not the controller's
#   from_hidden              a card played from a facedown zone (Core 811)
#   object_was_buffed        the object had a buff when the event happened (a death reads the
#                            object as it was, Core 418 - not the card in the trash)
#   destination_zone         the zone it went to (a recycle to the Main Deck)
#   destination_kind         the kind of Location it went to (a move to a Battlefield)
#   printed_energy_at_least  the object's PRINTED Energy cost is at least N - "a spell that costs
#                            [5] or more"; Core 206: an effect that needs a card's cost for any
#                            purpose uses its printed (or copied) cost, never what was paid
#   card_played_ordinal      (2026-09-27, package 6) the card played is the Nth card its player has
#                            played this turn - "When you play your second card in a turn"; counted
#                            when each play completes as the card resolves (Core 420.4.a; a countered
#                            card was not played, 420.4.a.1 - GPT 2026-09-27), every play of the turn,
#                            the ones before the watching card was on the board included
#   killed_by_your_spell     (2026-09-27, package 6) a death the watcher's controller is responsible for,
#                            attributed to a spell (Core 429.5: a spell's own Kill instruction, a
#                            Cleanup death of a unit it dealt damage to, or an ability originating from
#                            a spell - resolution_bridge.kill_attributed stamps it) - "When you kill a
#                            unit with a spell"
#   object_not_tagged        (2026-09-27, package 6) the object did not have this tag when the event
#                            happened - "another non-Recruit unit"; tags are categories (Core 133.8)
#                            read off the object as it was (a death, Core 429.1), a token's by the rule
#                            that makes it (Core 187.1); an object whose tags were never observed is
#                            refused by name, never guessed
#   at_battlefield_you_control  (2026-09-28) a designation event at a Battlefield the watcher's
#                            controller controlled when the designation was gained - "attacks a
#                            battlefield you control" (Core 383.4.e.2.b; control does not change
#                            while the combat lasts, 190.4.b)
#   alone                    (2026-09-28) the Unit was alone when the event happened - no other
#                            friendly Unit at the same location (Core 740.2.a) - "attacks or
#                            defends alone" (383.4.e.2.b, 383.4.f.2.b: checked as the designation
#                            is gained)
#   object_might_at_least    (2026-09-27) the Unit's CURRENT Might is at least N - "a [Mighty] unit"
#                            is N = 5 (Core 708: Mighty while its Might is 5 or greater; 710: read
#                            as it is now, every modifier included). Read off the object where it
#                            is when the event is matched - for "played", the moment the play
#                            Finalized (game_events.played_event); an object that is no Unit is not
#                            Mighty; one no zone holds is refused by name, never guessed
#   object_was_stunned       (2026-09-27) the object was stunned when the event happened (a death reads
#                            the object as it was, as object_was_buffed does; Core 424)
WATCH_FILTERS = {
    # set 2 package A2 (Sivir - Battle Mistress: "When you recycle a rune"): a rune too
    "object_kind": {"spell", "unit", "gear", "rune"},
    "object_controller_relation": {"friendly", "enemy"},
    "exclude_source": {True},
    "on_opponents_turn": {True},
    "from_hidden": {True},
    "object_was_buffed": {True},
    "destination_zone": {"main_deck"},
    "destination_kind": {"battlefield"},
    "printed_energy_at_least": set(range(1, 21)),
    "card_played_ordinal": set(range(1, 21)),
    "object_not_tagged": {"Recruit"},
    "killed_by_your_spell": {True},
    "at_battlefield_you_control": {True},
    "alone": {True},
    "object_might_at_least": set(range(1, 21)),
    "object_was_stunned": {True},
    # 2026-10-06 (package 9, Volibear - Imposing): "to a battlefield other than mine" - the Battlefield the event's object
    # went to is not the one the watcher's source is at now; a source at no Battlefield has no "mine" (refused by name)
    "destination_not_source_battlefield": {True},
    # set 2 (2026-10-29, Simian Ancestor: "When you buff me"): the event's actor is the watcher's controller
    "actor_is_controller": {True},
    # set 2 package A2 (Yordle Explorer: "a card with Power cost [A][A] or more"): the object's PRINTED Power cost, every
    # Domain's together, is at least N (Core 206: a card's cost for any purpose is its printed one)
    "printed_power_at_least": set(range(1, 21)),
    # set 2 package A2 (Aphelios - Exalted, Jax - Unrelenting: "When you attach an Equipment to me"): the attach's host
    # is the watcher's own source (game_events attached: `to`), and the object attached carries the tag
    "attached_to_source": {True},
    "object_tagged": {"Equipment"},
    # set 2 package A2 (Jae Medarda: "When you choose me with a spell"): the object is the watcher's own source, and what
    # chose it was a spell (game_events targeted: `chosen_by`)
    "is_source": {True},
    "chosen_by_spell": {True},
    # set 2 package A2 (Spirit Wheel, Irelia - Blade Dancer: "a friendly unit"): the object is on the board now - a unit
    # card in a trash is not a unit (Core 355.10.a makes it a target; the watch is about units)
    "object_on_board": {True},
    # set 2 package A2 (Fiora - Peerless: "When I attack or defend one on one"): the designated Unit was one on one as
    # the designation was gained (game_events designation: `one_on_one`, Core 740.2.b)
    "one_on_one": {True},
    # package 25 (Stealthy Pursuer: "moves from my location"): the event's object was, before it, where the watcher's source
    # is now - a Battlefield or a Base (Core 383.2.c: read once the Move has been processed, so a source that moved with it
    # is not there any more)
    "from_source_location": {True},
}
# 2026-09-27 (package 6): where a triggered ability works when that is not the board. Core 385.1-385.2:
# an ability of a card outside the board says where it works, and works there and nowhere else - a
# descriptor naming `functions_from` listens only while its source is in that zone of its OWNER (a
# trash is its owner's, Core 108.2.a, 429.2, and so is the ability, 191.5.a.1). It is read on the state after the event, so a card that
# enters that zone as the condition is met triggers (Core 383.2.c.1: Immortal Phoenix killed by the very
# spell whose kill it watches) and one that leaves it at the same time does not (383.2.c.2). A
# descriptor without it works where every other ability works: the board, or a Legend's Legend Zone.
FUNCTIONS_FROM_ZONES = {"trash"}
# 2026-09-28: a Battlefield's own watch whose meaning is fixed by the field it lives in, the way
# hold_triggers / conquer_triggers / defend_triggers are - "When a unit moves from here": a `moved`
# event of a Unit whose location before was this Battlefield. The descriptor names no controller:
# the Battlefield's controller controls it when it triggers (Core 190.6.a), or, uncontrolled, the
# Turn Player (190.6.b).
# Package 25 (The Dreaming Tree): "When a player chooses a friendly unit here with a spell for the first time each turn" -
# a `targeted` event a spell made, of a Unit at this Battlefield its chooser controls (Core 383.4.b, 355.10), the first that
# player's spell makes of it this turn, counted per Battlefield identity and player; the chooser is the trigger's "they"
# (noted_player)
BATTLEFIELD_WATCH_FIELDS = {"move_from_triggers": {"kinds": ["moved"], "object_kind": "unit"},
                            "chosen_here_triggers": {"kinds": ["targeted"], "object_kind": "unit"}}
# "each": one trigger per matching event (Core 383.3.a); "one_or_more": one per batch of
# simultaneous events however many match ("When you stun one or more enemy units").
# "one_per_action" (2026-10-06, package 9, GPT 2026-10-07 on Volibear - Imposing): one per game ACTION among the
# matching events (a Standard Move's move_action, else their action_id) - one Standard Move of several units is one;
# two Move instructions resolved in one batch are two (Core 144.3, 412.4)
WATCH_GROUPINGS = {"each", "one_or_more", "one_per_action"}
# the combat designation event kinds (game_events.DESIGNATION_EVENT_KINDS' values): a player's Attack / Defend trigger
# reading them triggers once per combat (schedule_live)
DESIGNATION_KINDS = {"attacked", "defended"}
# "first_each_turn": only the first matching event of the turn triggers it ("The first time a
# friendly unit dies each turn") - counted whether or not the trigger was performed, unlike
# per_turn_limit (383.3.e), which counts performances.
# "nth_each_turn" (2026-09-27): only the watch's `nth` matching event of the turn triggers it
# ("The third time I move in a turn", Core 383.1) - counted the same way; first_each_turn is
# its nth = 1. Events met together that cross the count trigger it once (383.1.b).
WATCH_OCCURRENCES = {"first_each_turn", "nth_each_turn"}
MAX_NTH = 20
WAIT_KINDS = {"event", "turn"}
TURN_MOMENTS = {"end_of_turn", "beginning_of_turn"}
# A multiplier applies to the trigger the game generated, never to a copy it
# made: one level, by construction (ADR-0014 §2).
MAX_CAUSAL_DEPTH = 1

DESCRIPTOR_FIELDS = {"trigger_id", "controller", "source_object", "controller_order", "effect_program_id",
                     "optional_at_finalize", "watch", "per_turn_limit", "ability_id", "effect_program_hash",
                     "active_zone", "functions_from"}
# GPT 2026-09-27 (group 乙): the zones a card's text can make a triggered ability work from, besides
# the board and the Legend Zone ("... play me from your trash", Core 383.2.c.1). Package 6 (Core 385.2)
# writes the same thing as `functions_from`, a list; a descriptor carries one or the other (active_zones)
ACTIVE_ZONES = {"trash"}
DELAYED_FIELDS = {"delayed_id", "controller", "source_object", "source_identity", "target_object", "target_identity",
                  "waits_for", "effect_program_id", "optional_at_finalize", "controller_order", "snapshot",
                  "created_turn",
                  # 2026-09-27 package 6: the content hash of the program the creating instruction
                  # carried, bound by the engine and carried to the Chain
                  "effect_program_hash",
                  # 2026-10-08 package 10 (Noxian Guillotine, Imperial Decree): an event-waiting delayed trigger that
                  # lasts only this turn (until end_of_turn: it no longer waits once the turn it was made in is over),
                  # fires on EVERY matching event rather than once (repeats), or waits only for an event about the
                  # object it is bound to (about_target)
                  "until", "repeats", "about_target"}
MULTIPLIER_FIELDS = {"multiplier_id", "controller", "source_object", "applies_to", "extra_times"}


class WatchUnsupported(NotImplementedError):
    """A watch the engine will not answer, named rather than guessed."""

    def __init__(self, message: str, reason_code: str) -> None:
        super().__init__(message)
        self.reason_code = reason_code


# --------------------------------------------------------------------------
# validation
# --------------------------------------------------------------------------


def _watch_errors(watch: Any, path: str) -> list[str]:
    from effect_ir import validate_condition
    from game_events import EVENT_KINDS

    if not isinstance(watch, dict) or set(watch) - {"kinds", "scope", "condition", "filter", "grouping", "occurrence", "nth"}:
        return [f"{path} must be {{kinds, scope, condition?, filter?, grouping?, occurrence?, nth?}}"]
    problems: list[str] = []
    event_filter = watch.get("filter")
    if event_filter is not None:
        if not isinstance(event_filter, dict) or not event_filter:
            problems.append(f"{path}.filter must be a non-empty object")
        else:
            for key, value in event_filter.items():
                # a count is an integer, never a boolean that happens to equal 1; a flag is `true`, never 1
                # (2026-09-27)
                counted = key in ("printed_energy_at_least", "object_might_at_least", "printed_power_at_least")
                flag = WATCH_FILTERS.get(key) == {True}
                if key not in WATCH_FILTERS or value not in WATCH_FILTERS[key] or (counted and isinstance(value, bool)) \
                        or (flag and value is not True):
                    problems.append(f"{path}.filter.{key} = {value!r} is not a named event fact")
    if watch.get("grouping", "each") not in WATCH_GROUPINGS:
        problems.append(f"{path}.grouping must be one of {sorted(WATCH_GROUPINGS)}")
    if "occurrence" in watch and watch["occurrence"] not in WATCH_OCCURRENCES:
        problems.append(f"{path}.occurrence must be one of {sorted(WATCH_OCCURRENCES)}")
    # "the Nth time": the count is part of the watch, and only there (Core 383.1)
    nth = watch.get("nth")
    if watch.get("occurrence") == "nth_each_turn":
        if not isinstance(nth, int) or isinstance(nth, bool) or not 1 <= nth <= MAX_NTH:
            problems.append(f"{path}.nth must be an integer from 1 to {MAX_NTH} for occurrence nth_each_turn")
    elif "nth" in watch:
        problems.append(f"{path}.nth belongs only to occurrence nth_each_turn")
    if problems:
        return problems
    errors: list[str] = []
    kinds = watch.get("kinds")
    if not isinstance(kinds, list) or not kinds:
        errors.append(f"{path}.kinds must be a non-empty array")
    else:
        unknown = [kind for kind in kinds if kind not in EVENT_KINDS]
        if unknown:
            errors.append(f"{path}.kinds names events outside the catalogue: {sorted(unknown)}")
    if watch.get("scope") not in WATCH_SCOPES:
        errors.append(f"{path}.scope must be one of {sorted(WATCH_SCOPES)}")
    if "condition" in watch:
        errors.extend(validate_condition(watch["condition"], f"{path}.condition"))
    return errors


def functions_from_errors(descriptor: dict[str, Any], obj: Any, path: str) -> list[str]:
    """`functions_from` (Core 385.2): a non-empty list of the owner's zones the ability works from, and
    nothing else; the ability of a source outside the board is controlled by the source's owner (Core
    191.5.a.1), so the descriptor's controller must be the card's owner."""
    if "functions_from" not in descriptor:
        return []
    zones = descriptor["functions_from"]
    if not isinstance(zones, list) or not zones or len(zones) != len(set(zones)) \
            or any(zone not in FUNCTIONS_FROM_ZONES for zone in zones):
        return [f"{path}.functions_from must be a non-empty list of {sorted(FUNCTIONS_FROM_ZONES)} (Core 385.2)"]
    if not isinstance(obj, dict) or descriptor.get("controller") != obj.get("owner"):
        return [f"{path}.controller must be the card's owner: an ability of a card outside the board is its "
                f"owner's (Core 191.5.a.1)"]
    return []


def _limit_errors(value: Any, path: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        return [f"{path} must be a positive integer (Core 383.3.e)"]
    return []


def validate_watch_state(state: dict[str, Any]) -> list[str]:
    """The C-55 additions to the effect state; every one of them is optional,
    so a state written before they existed stays valid."""
    errors: list[str] = []
    players = state.get("players") if isinstance(state.get("players"), dict) else {}
    objects = state.get("objects") if isinstance(state.get("objects"), dict) else {}

    seen_triggers: set[str] = set()
    for object_id, obj in objects.items():
        descriptors = obj.get("event_triggers", []) if isinstance(obj, dict) else []
        if not isinstance(descriptors, list):
            errors.append(f"objects.{object_id}.event_triggers must be an array")
            continue
        for index, descriptor in enumerate(descriptors):
            path = f"objects.{object_id}.event_triggers[{index}]"
            if not isinstance(descriptor, dict) or set(descriptor) - DESCRIPTOR_FIELDS or \
                    not {"trigger_id", "controller", "source_object", "controller_order", "effect_program_id",
                         "optional_at_finalize", "watch"} <= set(descriptor):
                errors.append(f"{path} must carry a trigger descriptor and a watch, and only {sorted(DESCRIPTOR_FIELDS)}")
                continue
            if descriptor["source_object"] != object_id or descriptor["controller"] not in players:
                errors.append(f"{path} has an invalid source or controller")
            if descriptor["trigger_id"] in seen_triggers:
                errors.append(f"{path}.trigger_id {descriptor['trigger_id']!r} is duplicated")
            seen_triggers.add(descriptor["trigger_id"])
            errors.extend(_watch_errors(descriptor["watch"], f"{path}.watch"))
            errors.extend(_limit_errors(descriptor.get("per_turn_limit"), f"{path}.per_turn_limit"))
            if "active_zone" in descriptor and descriptor["active_zone"] not in ACTIVE_ZONES:
                errors.append(f"{path}.active_zone must be one of {sorted(ACTIVE_ZONES)}")
            if "active_zone" in descriptor and "functions_from" in descriptor:
                errors.append(f"{path}: active_zone and functions_from say the same thing (Core 385.2); give one")
            errors.extend(functions_from_errors(descriptor, obj, path))

    delayed = state.get("delayed_triggers", [])
    if not isinstance(delayed, list):
        errors.append("delayed_triggers must be an array")
        delayed = []
    seen_delayed: set[str] = set()
    for index, entry in enumerate(delayed):
        path = f"delayed_triggers[{index}]"
        required = {"delayed_id", "controller", "source_object", "source_identity", "waits_for",
                    "effect_program_id", "optional_at_finalize", "controller_order", "created_turn"}
        if not isinstance(entry, dict) or set(entry) - DELAYED_FIELDS or not required <= set(entry):
            errors.append(f"{path} must carry {sorted(required)} and only {sorted(DELAYED_FIELDS)}")
            continue
        if entry["delayed_id"] in seen_delayed:
            errors.append(f"{path}.delayed_id is duplicated")
        seen_delayed.add(entry["delayed_id"])
        if entry["controller"] not in players:
            errors.append(f"{path}.controller is not a player")
        waits = entry["waits_for"]
        if not isinstance(waits, dict) or waits.get("kind") not in WAIT_KINDS:
            errors.append(f"{path}.waits_for.kind must be one of {sorted(WAIT_KINDS)}")
        elif waits["kind"] == "event":
            errors.extend(_watch_errors({k: v for k, v in waits.items() if k != "kind"}, f"{path}.waits_for"))
        elif waits.get("moment") not in TURN_MOMENTS or set(waits) - {"kind", "moment", "turn_id"}:
            errors.append(f"{path}.waits_for must be {{kind: turn, moment, turn_id}} with moment in {sorted(TURN_MOMENTS)}")
        if ("target_object" in entry) != ("target_identity" in entry):
            errors.append(f"{path} must bind a target identity with its target object (Core 124)")
        if entry.get("until", "end_of_turn") != "end_of_turn" or entry.get("repeats", False) not in (True, False) \
                or entry.get("about_target", False) not in (True, False) \
                or (({"until", "repeats", "about_target"} & set(entry)) and waits.get("kind") != "event") \
                or (entry.get("about_target") and "target_object" not in entry):
            errors.append(f"{path}: until (end_of_turn), repeats and about_target belong to an event-waiting delayed "
                          f"trigger; about_target needs its bound target")
        if "effect_program_hash" in entry and not (isinstance(entry["effect_program_hash"], str)
                                                   and entry["effect_program_hash"].startswith("sha256:")):
            errors.append(f"{path}.effect_program_hash must be a sha256 content hash")

    uses = state.get("trigger_uses", {})
    if not isinstance(uses, dict) or any(not isinstance(v, int) or isinstance(v, bool) or v < 0 for v in uses.values()):
        errors.append("trigger_uses must map a use key to a non-negative count")
    seen_events = state.get("watch_occurrences", {})
    if not isinstance(seen_events, dict) or any(not isinstance(v, int) or isinstance(v, bool) or v < 0
                                                for v in seen_events.values()):
        errors.append("watch_occurrences must map a use key to a non-negative count")
    # package 9: the per-turn Move ledger, {turn_id: {identity: count}}
    moves = state.get("moves_this_turn", {})
    if not isinstance(moves, dict) or any(
            not isinstance(per, dict) or any(not isinstance(k, str) or "@" not in k or not isinstance(v, int)
                                             or isinstance(v, bool) or v < 1 for k, v in per.items())
            for per in moves.values()):
        errors.append("moves_this_turn must map a turn id to {identity: a positive count}")

    multipliers = state.get("trigger_multipliers", [])
    if not isinstance(multipliers, list):
        errors.append("trigger_multipliers must be an array")
        multipliers = []
    seen_multipliers: set[str] = set()
    for index, entry in enumerate(multipliers):
        path = f"trigger_multipliers[{index}]"
        if not isinstance(entry, dict) or set(entry) != MULTIPLIER_FIELDS:
            errors.append(f"{path} must carry exactly {sorted(MULTIPLIER_FIELDS)}")
            continue
        if entry["multiplier_id"] in seen_multipliers:
            errors.append(f"{path}.multiplier_id is duplicated")
        seen_multipliers.add(entry["multiplier_id"])
        if entry["controller"] not in players:
            errors.append(f"{path}.controller is not a player")
        if not isinstance(entry["extra_times"], int) or isinstance(entry["extra_times"], bool) or entry["extra_times"] < 1:
            errors.append(f"{path}.extra_times must be a positive integer")
        errors.extend(_watch_errors(entry["applies_to"], f"{path}.applies_to"))
    return errors


# --------------------------------------------------------------------------
# matching
# --------------------------------------------------------------------------


def _may_see(event: dict[str, Any], player: str | None) -> bool:
    identity = (event.get("visibility") or {}).get("identity")
    return identity == "public" or (player is not None and player in (identity or []))


def _same_location(state: dict[str, Any], left: str | None, right: str | None) -> bool:
    from effect_ir import find_location

    if not left or not right:
        return False
    return find_location(state, left) == find_location(state, right)


def watch_matches(state: dict[str, Any], watch: dict[str, Any], event: dict[str, Any], *,
                  source_object: str | None, controller: str | None) -> bool:
    """Does this event fall inside the watch? Raises rather than guessing when
    the answer would need a card the watcher's controller may not see."""
    from effect_ir import evaluate_condition

    if event.get("kind") not in watch["kinds"]:
        return False
    scope = watch["scope"]
    subject = event.get("object")
    if scope == "self":
        if subject != source_object:
            return False
    elif scope == "controller":
        if (event.get("controller") or event.get("player")) != controller:
            return False
    elif scope == "actor":
        if event.get("actor") != controller:
            return False
    elif scope == "opponent_actor":
        if event.get("actor") in (None, controller) or event.get("actor") not in (state.get("players") or {}):
            return False
    elif scope == "player":
        if event.get("player") != controller:
            return False
    elif scope == "responsible":
        if "responsible_player" not in event:
            raise WatchUnsupported(f"event {event.get('event_id')!r} ({event.get('kind')}) records no responsible player; "
                                   f"'you' is not guessed (Core 412.4)", "responsibility_not_recorded")
        if event["responsible_player"] is None or event["responsible_player"] != controller:
            return False
    elif scope == "location":
        # The event's Location, before or after: a Unit that died at my
        # Battlefield died there even though it now sits in the Trash.
        if not (_same_location(state, subject, source_object)
                or (event.get("location_before") is not None
                    and event["location_before"] == _location_of(state, source_object))):
            return False
    if not _filter_holds(state, watch.get("filter") or {}, event, source_object=source_object, controller=controller):
        return False
    condition = watch.get("condition")
    if condition is None:
        return True
    if subject is not None and not _may_see(event, controller):
        raise WatchUnsupported(
            f"a watcher controlled by {controller!r} cannot test a condition on a card it may not see "
            f"(event {event.get('event_id')!r}, ADR-0013 §3)", "watch_beyond_visibility")
    return evaluate_condition(state, condition, controller=controller, object_id=subject, perspective=controller)


def _filter_holds(state: dict[str, Any], event_filter: dict[str, Any], event: dict[str, Any], *,
                  source_object: str | None, controller: str | None) -> bool:
    """Every named fact the watch requires holds for this event (WATCH_FILTERS)."""
    subject = event.get("object")
    obj = (state.get("objects") or {}).get(subject) or {}
    for key, wanted in event_filter.items():
        if key == "object_kind":
            if (event.get("object_kind") or obj.get("kind")) != wanted:
                return False
        elif key == "object_controller_relation":
            side = event.get("controller") or obj.get("controller")
            if (side == controller) != (wanted == "friendly"):
                return False
        elif key == "exclude_source":
            if subject == source_object:
                return False
        elif key == "on_opponents_turn":
            if event.get("turn_player") in (None, controller):
                return False
        elif key == "from_hidden":
            if event.get("from_hidden") is not True:
                return False
        elif key == "object_was_buffed":
            if event.get("was_buffed") is not True:
                return False
        elif key == "object_was_stunned":
            # 2026-09-27: read off the object as it was when the event happened, like the buff (Core 424)
            if "was_stunned" not in event:
                raise WatchUnsupported(f"event {event.get('event_id')!r} ({event.get('kind')}) records no stun; "
                                       f"it is not guessed (Core 424)", "stun_not_recorded")
            if event["was_stunned"] is not True:
                return False
        elif key == "destination_zone":
            after = event.get("location_after") or {}
            if after.get("kind") != "player_zone" or after.get("zone") != wanted:
                return False
        elif key == "destination_kind":
            if (event.get("location_after") or {}).get("kind") != wanted:
                return False
        elif key == "actor_is_controller":
            if event.get("actor") is None or event.get("actor") != controller:
                return False
        elif key == "destination_not_source_battlefield":
            mine = _location_of(state, source_object) or {}
            if mine.get("kind") != "battlefield":
                raise WatchUnsupported(f"{source_object!r} is at no Battlefield, so 'a battlefield other than mine' names "
                                       f"none of them; it is not guessed (GPT 2026-10-06 ruling 14)",
                                       "source_not_at_battlefield")
            after = event.get("location_after") or {}
            if after.get("kind") != "battlefield" or after.get("battlefield") == mine.get("battlefield"):
                return False
        elif key == "from_source_location":
            mine, was = _location_of(state, source_object), event.get("location_before")
            if event.get("kind") != "moved" or mine is None or was is None or mine != was:
                return False
        elif key == "printed_energy_at_least":
            printed = (obj.get("printed_cost") or {}).get("energy")
            if not isinstance(printed, int):
                raise WatchUnsupported(f"{subject!r} carries no printed Energy cost to compare (Core 206)",
                                       "printed_cost_unknown")
            if printed < wanted:
                return False
        elif key == "is_source":
            if subject != source_object:
                return False
        elif key == "chosen_by_spell":
            if event.get("kind") != "targeted" or event.get("chosen_by") != "spell":
                return False
        elif key == "object_on_board":
            from effect_ir import find_location, zone_class
            if subject not in (state.get("objects") or {}) or zone_class(find_location(state, subject)) != "board":
                return False
        elif key == "attached_to_source":
            if event.get("kind") != "attached" or event.get("to") != source_object:
                return False
        elif key == "object_tagged":
            tags = event_object_tags(state, event)
            if tags is None:
                raise WatchUnsupported(f"{subject!r} carries no observed tags, so whether it is a {wanted} is "
                                       f"not known (Core 133.8); refused rather than guessed", "object_tags_unknown")
            if wanted not in tags:
                return False
        elif key == "printed_power_at_least":
            power = (obj.get("printed_cost") or {}).get("power")
            if not isinstance(power, dict) or any(not isinstance(v, int) or isinstance(v, bool) for v in power.values()):
                raise WatchUnsupported(f"{subject!r} carries no printed Power cost to compare (Core 206)",
                                       "printed_cost_unknown")
            # set 2 package A2 (Core 135.2.e.6.c): a dual-Domain card's Power counts whichever Domain pays it
            own = ((obj.get("printed_cost") or {}).get("power_of_domains") or {}).get("amount") or 0
            if sum(power.values()) + own < wanted:
                return False
        elif key == "card_played_ordinal":
            # the ordinal the play transaction stamped on its own `played` event (Core 420.4.b)
            if event.get("kind") != "played" or event.get("play_ordinal") != wanted:
                return False
        elif key == "killed_by_your_spell":
            killed = event.get("killed_by") or {}
            if event.get("kind") != "died" or killed.get("responsible_player") != controller or not any(
                    ((state.get("objects") or {}).get(o) or {}).get("kind") == "spell" for o in killed.get("objects") or []):
                return False
        elif key == "object_not_tagged":
            tags = event_object_tags(state, event)
            if tags is None:
                raise WatchUnsupported(f"{subject!r} carries no observed tags, so whether it is a {wanted} is "
                                       f"not known (Core 133.8); refused rather than guessed", "object_tags_unknown")
            if wanted in tags:
                return False
        elif key == "at_battlefield_you_control":
            # read off the event, as it was when the designation was gained - never off the board now
            if "battlefield_controller" not in event or event.get("battlefield_controller") != controller \
                    or controller is None:
                return False
        elif key == "alone":
            if event.get("alone") is not True:
                return False
        elif key == "one_on_one":
            if event.get("one_on_one") is not True:
                return False
        elif key == "object_might_at_least":
            # Core 708, 710: the Unit's current Might, every modifier included (effect_ir's own reader).
            # Only a Unit has Might to be Mighty (708); an object no zone holds cannot be read
            from effect_ir import effective_might, find_location
            if (event.get("object_kind") or obj.get("kind")) != "unit":
                return False
            if subject not in (state.get("objects") or {}) or find_location(state, subject) is None:
                raise WatchUnsupported(f"{subject!r} is in no zone of the game; its Might cannot be read "
                                       f"(Core 708, 710)", "might_not_readable")
            if effective_might(state, subject) < wanted:
                return False
        else:
            return False
    return True


def event_object_tags(state: dict[str, Any], event: dict[str, Any]) -> list[str] | None:
    """The tags of the object the event is about, as it was when the event happened: a death carries
    them (game_events: read off the object before it left the board, Core 429.1 - a token has ceased
    to exist by now, Core 186.1); any other event reads the object now. None when never observed."""
    if "object_tags" in event:
        return event["object_tags"]
    from effect_ir import object_tags

    subject = event.get("object")
    return object_tags(state, subject) if subject in (state.get("objects") or {}) else None


def active_zones(descriptor: dict[str, Any]) -> list[str] | None:
    """Where a descriptor's ability works outside the board (Core 385.2): its `functions_from`, or the one
    zone of the signed `active_zone` form (GPT 2026-09-27, group 乙) - None when it works on the board."""
    if descriptor.get("functions_from"):
        return list(descriptor["functions_from"])
    return [descriptor["active_zone"]] if descriptor.get("active_zone") else None


def source_active(state: dict[str, Any], source_object: str | None, functions_from: list[str] | None = None) -> bool:
    """A watcher listens only while its source is where its abilities work: on the board
    (a Base or a Battlefield) or in its controller's Legend Zone. A card in a hand, a deck
    or a trash has no triggered abilities working (2026-09-24) - unless the ability says where
    it works (2026-09-27, Core 385.2: `functions_from`), and then only there: in that zone of the
    card's owner, and not on the board or anywhere else."""
    from effect_ir import find_location, zone_class

    if source_object not in (state.get("objects") or {}):
        return False
    location = find_location(state, source_object)
    if functions_from:
        owner = state["objects"][source_object].get("owner")
        return location is not None and location[0] == "player" and location[1] == owner \
            and location[2] in functions_from
    return zone_class(location) == "board" or (location is not None and location[0] == "player"
                                               and location[2] == "legend_zone")


def _location_of(state: dict[str, Any], object_id: str | None) -> dict[str, Any] | None:
    from game_events import snapshot

    if object_id is None:
        return None
    return snapshot(state).get(object_id, {}).get("location")


# --------------------------------------------------------------------------
# per-turn counters (Core 383.3.e)
# --------------------------------------------------------------------------


def use_key(state: dict[str, Any], descriptor: dict[str, Any], turn_id: str) -> str:
    """Keyed by the source's *identity*, so a Unit that left and came back is a
    new object with a fresh count (Core 124)."""
    from effect_ir import object_identity

    source = descriptor.get("source_object")
    identity = object_identity(state, source) if source in (state.get("objects") or {}) else source
    ability = descriptor.get("ability_id") or descriptor.get("effect_program_id") or descriptor.get("trigger_id")
    return f"{identity}|{ability}|{turn_id}"


def uses_spent(state: dict[str, Any], descriptor: dict[str, Any], turn_id: str) -> int:
    return int((state.get("trigger_uses") or {}).get(use_key(state, descriptor, turn_id), 0))


def at_limit(state: dict[str, Any], descriptor: dict[str, Any], turn_id: str) -> bool:
    limit = descriptor.get("per_turn_limit")
    return limit is not None and uses_spent(state, descriptor, turn_id) >= limit


def record_performed(state: dict[str, Any], descriptor: dict[str, Any], turn_id: str, *,
                     performed: bool = True) -> dict[str, Any]:
    """Core 383.3.e.2.b: the use is spent when the ability was performed. A
    "you may" the controller declined at finalization was not performed, so it
    keeps its use."""
    import state_copy

    if not performed or descriptor.get("per_turn_limit") is None:
        return state
    new_state = state_copy.deepcopy(state)
    uses = new_state.setdefault("trigger_uses", {})
    key = use_key(new_state, descriptor, turn_id)
    uses[key] = int(uses.get(key, 0)) + 1
    return new_state


def reset_turn_uses(state: dict[str, Any], turn_id: str) -> dict[str, Any]:
    """The counters are per turn, so the ledger keeps only this turn's rows."""
    import state_copy

    uses = state.get("trigger_uses")
    if not uses:
        return state
    kept = {key: count for key, count in uses.items() if key.rsplit("|", 1)[-1] == turn_id}
    if kept == uses:
        return state
    new_state = state_copy.deepcopy(state)
    if kept:
        new_state["trigger_uses"] = kept
    else:
        new_state.pop("trigger_uses", None)
    return new_state


# --------------------------------------------------------------------------
# scheduling
# --------------------------------------------------------------------------


def _scheduled(descriptor: dict[str, Any], event: dict[str, Any], *, trigger_kind: str, depth: int = 0,
               extra: dict[str, Any] | None = None) -> dict[str, Any]:
    entry = {
        "trigger_id": descriptor["trigger_id"],
        "controller": descriptor["controller"],
        "source_object": descriptor["source_object"],
        "controller_order": descriptor["controller_order"],
        "effect_program_id": descriptor["effect_program_id"],
        "optional_at_finalize": descriptor["optional_at_finalize"],
        # To the timing kernel a watcher is an ordinary Triggered Ability
        # (Core 383); how it woke is the engine's own bookkeeping.
        "trigger_kind": "triggered",
        "watch_kind": trigger_kind,
        "watched_event": event.get("event_id"),
        "watched_kind": event.get("kind"),
        "watched_object": event.get("object"),
        "causal_depth": depth,
    }
    if descriptor.get("per_turn_limit") is not None:
        entry["per_turn_limit"] = descriptor["per_turn_limit"]
    if descriptor.get("ability_id") is not None:
        entry["ability_id"] = descriptor["ability_id"]
    referent = trigger_event_of(event)
    if referent is not None:
        entry["trigger_event"] = referent
    if ((descriptor.get("watch") or {}).get("filter") or {}).get("from_source_location"):
        # package 25 (Stealthy Pursuer): where the Move took it, noted as the condition is met (Core 359.3.f.3)
        after = event.get("location_after") or {}
        entry["noted_location"] = ({"kind": "battlefield", "battlefield": after["battlefield"]} if after.get("kind") == "battlefield"
                                   else {"kind": "base", "player": after.get("player")})
    if extra:
        entry.update(extra)
    return entry


def trigger_event_of(event: dict[str, Any]) -> dict[str, Any] | None:
    """2026-09-28: what the trigger's own "it" names - the object the event that met its condition
    is about, bound to the identity it had once that event was processed (Core 383.2.c, 359.3.f.3:
    information from the trigger condition is taken when the condition is met; 124: a zone change
    to or from a non-board zone makes a new object). The chain item carries it; resolution hands it
    to the program (resolution_bridge.bind_trigger_event), and effect_ir resolves
    {object_ref: trigger_event_object} against it. None for an event about no object."""
    subject = event.get("object")
    identity = event.get("identity_after") if event.get("identity_after") is not None else event.get("identity_before")
    if not isinstance(subject, str) or not subject or not isinstance(identity, str) or not identity:
        return None
    return {"event_id": str(event.get("event_id")), "kind": str(event.get("kind")), "object": subject,
            "identity": identity}


def schedule_watchers(state: dict[str, Any], events: list[dict[str, Any]], *, turn_id: str) -> list[dict[str, Any]]:
    """Every watcher this batch of events woke, in a deterministic order:
    by the object that carries it, then by the event that woke it."""
    from effect_ir import object_triggers
    scheduled: list[dict[str, Any]] = []
    for object_id in sorted(state.get("objects") or {}):
        # ADR-0017: printed watchers of an attached card are Inactive, and the Effect Text its Top-Most card got
        # appended watches too - object_triggers gives exactly the ones that work
        for descriptor in object_triggers(state, object_id, "event_triggers"):
            for event in events:
                if not watch_matches(state, descriptor["watch"], event,
                                     source_object=descriptor["source_object"], controller=descriptor["controller"]):
                    continue
                if descriptor.get("copied_by") and event.get("kind") == "attached" \
                        and event.get("object") == descriptor["copied_by"]:
                    continue  # set 2 package A3 (Svellsongur): not on the attach that made the copy (schedule_live)
                if at_limit(state, descriptor, turn_id):
                    # 383.3.e: performed its allowance already, so it does not
                    # trigger at all — not "triggers and does nothing".
                    continue
                scheduled.append(_scheduled(descriptor, event, trigger_kind="watched"))
    return scheduled


def occurrence_nth(watch: dict[str, Any]) -> int | None:
    """Which matching event of the turn the watch waits for: 1 for "the first time", the
    watch's `nth` for "the Nth time", None for a watch that triggers on every match."""
    occurrence = watch.get("occurrence")
    if occurrence == "first_each_turn":
        return 1
    if occurrence == "nth_each_turn":
        return int(watch["nth"])
    return None


MIGHTY_LEDGER = "mighty_observed"


def mighty_transitions(state: dict[str, Any], *, batch_label: str) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """set 2 package A2 (Fiora - Worthy, Fiora - Grand Duelist): Core 709 - the event is a crossing: a Unit below 5
    Might that reaches 5 or more; Core 710 - a Unit on the board is read at its current Might.

    Returns (the became_mighty events of this batch, the ledger to keep), or ([], None) when no watcher of the event
    listens - the ledger is then dropped, so one that starts listening later starts from what it sees then. The ledger
    is each board Unit's identity (Core 124) and whether it was Mighty when last observed. A Unit not in it - one that
    has just entered the board, or every Unit when the ledger is new - is recorded and wakes nothing: its Might did not
    change from less than 5 on the board, it arrived at what it is (GPT A2 ruling 2: approved for a Unit printed at 5 or
    more). A Unit printed below 5 that has just entered at 5 or more - a continuous effect lifting it as it arrives - is
    NOT answered either way (GPT A2 ruling 2: no rule says only a Unit already on the board can become Mighty; the
    actual Might change and its timing decide, and are not yet read): WatchUnsupported became_mighty_on_entry_boundary."""
    from effect_ir import effective_might, find_location, object_identity, object_triggers, zone_class
    from game_events import EVENT_VERSION, EVENT_KINDS

    listening = any(descriptor["watch"].get("kinds") and "became_mighty" in descriptor["watch"]["kinds"]
                    and source_active(state, descriptor["source_object"], active_zones(descriptor))
                    for object_id in sorted(state.get("objects") or {})
                    for descriptor in object_triggers(state, object_id, "event_triggers"))
    if not listening:
        return [], None
    kept = MIGHTY_LEDGER in state
    before = state.get(MIGHTY_LEDGER) or {}
    now: dict[str, bool] = {}
    events: list[dict[str, Any]] = []
    for object_id in sorted(state.get("objects") or {}):
        obj = state["objects"][object_id]
        location = find_location(state, object_id)
        if obj.get("kind") != "unit" or zone_class(location) != "board":
            continue
        identity = object_identity(state, object_id) or f"{object_id}@0"
        now[identity] = effective_might(state, object_id) >= 5
        if kept and identity not in before and now[identity] and int(obj.get("base_might") or 0) < 5:
            raise WatchUnsupported(
                f"{object_id!r} (printed {obj.get('base_might')}) entered the board at {effective_might(state, object_id)} "
                f"Might while a 'becomes [Mighty]' watcher listens - whether it became Mighty as it arrived is a boundary "
                f"not yet read (GPT A2 ruling 2)", "became_mighty_on_entry_boundary")
        if now[identity] and before.get(identity) is False:
            place = ({"kind": "battlefield", "battlefield": location[1]} if location[0] == "battlefield"
                     else {"kind": "player_zone", "player": location[1], "zone": location[2]})
            events.append({"schema_version": EVENT_VERSION, "event_id": f"{batch_label}:mighty#{len(events) + 1}",
                           "action_id": f"{batch_label}:mighty", "kind": "became_mighty",
                           "source": {"object": None, "kind": "rule"}, "actor": None,
                           "controller": obj.get("controller"), "object": object_id, "player": obj.get("owner"),
                           "identity_before": identity, "identity_after": identity,
                           "location_before": place, "location_after": place, "causal_parent": None,
                           "visibility": {"fact": "public", "identity": "public"},
                           "rule_locators": list(EVENT_KINDS["became_mighty"]["rules"])})
    return events, now


def schedule_live(state: dict[str, Any], events: list[dict[str, Any]], *, turn_id: str,
                  batch_label: str, turn_player: str | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """The watchers one batch of events wakes in real play (2026-09-24). Returns (the
    trigger descriptors to schedule, the state with this batch's occurrences counted).

    Unlike schedule_watchers (the scheduling rule on its own), this is what the resolution
    bridge, the play transaction and the Standard Move call: a watcher listens only while its
    source is on the board or in its Legend Zone; "one_or_more" wakes once per batch;
    "first_each_turn" wakes only on the turn's first matching event and "nth_each_turn" only on
    its nth, counted whether or not it was performed; each
    scheduled trigger gets its own id, carries the program hash its descriptor names, and is
    bound to its source's identity now (Core 124)."""
    import state_copy
    from effect_ir import object_identity

    scheduled: list[dict[str, Any]] = []
    counted = state_copy.deepcopy(state)
    # set 2 package A2 (Fiora): the Units that became Mighty since the last batch (Core 709), while a watcher listens
    mighty, ledger = mighty_transitions(state, batch_label=batch_label)
    if ledger is None:
        counted.pop(MIGHTY_LEDGER, None)
    else:
        counted[MIGHTY_LEDGER] = ledger
        events = list(events) + mighty
    # package 9 (Kayn - Unleashed): every real Move of the batch, counted per object identity for the turn (Core 124:
    # a new object starts at zero); a Recall is its own event kind, not a moved one, and does not count
    moves = [e for e in events if e.get("kind") == "moved" and (e.get("identity_after") or e.get("identity_before"))]
    if moves:
        ledger = counted.setdefault("moves_this_turn", {}).setdefault(turn_id, {})
        for event in moves:
            identity = event.get("identity_after") or event.get("identity_before")
            ledger[identity] = int(ledger.get(identity, 0)) + 1
    occurrences = counted.setdefault("watch_occurrences", {})
    from effect_ir import object_triggers
    for object_id in sorted(state.get("objects") or {}):
        for descriptor in object_triggers(state, object_id, "event_triggers"):  # ADR-0017, as in schedule_watchers
            if not source_active(state, descriptor["source_object"], active_zones(descriptor)):
                continue
            watch = descriptor["watch"]
            matched = [event for event in events
                       if watch_matches(state, watch, event, source_object=descriptor["source_object"],
                                        controller=descriptor["controller"])]
            if descriptor.get("copied_by"):
                # set 2 package A3 (Svellsongur): a copied ability is not there when the attach that made the copy
                # executes (Vendetta FAQ, 2026-08-14), so it never triggers on that attach - the only attach of its
                # copying card while the copy exists
                matched = [event for event in matched
                           if not (event.get("kind") == "attached" and event.get("object") == descriptor["copied_by"])]
            if watch.get("scope") == "controller" and set(watch.get("kinds") or []) <= DESIGNATION_KINDS:
                # set 2 package A2 (Loyal Pup, "When you defend at a battlefield"): a player's Attack / Defend trigger
                # triggers when that player gains the designation for the first time in a combat, its condition checked
                # once per combat (Core 383.4.e, 383.4.e.2.a, 383.4.f, 383.4.f.2.a) - a Unit of theirs designated later in
                # the same combat (one that moved in) does not trigger it again, whether or not the first time matched
                firsts = {event.get("action_id") for event in events
                          if event.get("kind") in watch["kinds"] and event.get("controller") == descriptor["controller"]}
                once = {combat: f"{use_key(state, descriptor, turn_id)}|first_designation|{combat}" for combat in firsts}
                matched = [event for event in matched if not occurrences.get(once.get(event.get("action_id"), ""))]
                for mark in once.values():
                    occurrences[mark] = 1
            if not matched:
                continue
            key = use_key(state, descriptor, turn_id)
            nth = occurrence_nth(watch)
            if nth is not None:
                # the turn's count of matching events, per source identity (Core 124): the
                # ability triggers once, on the event that makes the count reach nth - several
                # met together that cross it are one trigger (Core 383.1.b); later ones, none
                earlier = occurrences.get(key, 0)
                occurrences[key] = earlier + len(matched)
                matched = [matched[nth - earlier - 1]] if earlier < nth <= earlier + len(matched) else []
            if watch.get("grouping") == "one_or_more":
                matched = matched[:1]
            elif watch.get("grouping") == "one_per_action":
                first_of_action: dict[Any, dict[str, Any]] = {}
                for event in matched:
                    # a Standard Move's events carry its one action's identity (combat.standard_move: move_action)
                    first_of_action.setdefault(event.get("move_action") or event.get("action_id") or event.get("event_id"), event)
                matched = list(first_of_action.values())
            if at_limit(state, descriptor, turn_id):
                continue
            for index, event in enumerate(matched):
                entry = _scheduled(descriptor, event, trigger_kind="watched")
                entry["trigger_id"] = f"{descriptor['trigger_id']}@{batch_label}" + (f"#{index}" if index else "")
                entry["source_identity"] = object_identity(state, descriptor["source_object"])
                if descriptor.get("effect_program_hash"):
                    entry["effect_program_hash"] = descriptor["effect_program_hash"]
                scheduled.append(entry)
    scheduled += _battlefield_watches(state, events, batch_label=batch_label, turn_player=turn_player, turn_id=turn_id,
                                      occurrences=occurrences)
    # 2026-10-08 package 10 (Noxian Guillotine, Imperial Decree): delayed triggers waiting for an EVENT are matched in
    # real play, batch by batch, as watchers are; one that fires once is spent, one that expired or lost its bound object
    # is dropped (Core 124, 317.2); a delayed trigger waiting for a moment of the turn is not touched here
    if any((entry.get("waits_for") or {}).get("kind") == "event" for entry in state.get("delayed_triggers") or []):
        delayed, dropped = delayed_matches(counted, events, turn_id=turn_id, only_watch=True)
        for index, entry in enumerate(delayed):
            entry["trigger_id"] = f"{entry['trigger_id']}@{batch_label}" + (f"#{index}" if index else "")
        scheduled += delayed
        counted = settle_delayed(counted, delayed, dropped)
    if not occurrences:
        counted.pop("watch_occurrences", None)
    return scheduled, counted


def batch_with_same_action(watch_triggers: list[dict[str, Any]], events: list[dict[str, Any]],
                           others: list[dict[str, Any]], *, own_sequence: int, own_id: str) -> None:
    """Core 383.3.d (GPT 2026-09-27, group 乙): abilities that trigger on the same action trigger at
    the same time, and their controller orders them together. A watcher woken by an event of an
    action (its action_id) whose own triggers are among `others` (their batch_id is that action)
    joins that batch; any other watcher gets (own_sequence, own_id) - the batch after them, as
    events at a different time. In place."""
    # an event raised inside a Cleanup names the batch its own death triggers took (trigger_batch_id)
    action_of = {event.get("event_id"): event.get("trigger_batch_id") or event.get("action_id") for event in events}
    batch_of = {}
    for trigger in others:
        if trigger.get("batch_id") is not None and isinstance(trigger.get("batch_sequence"), int):
            batch_of.setdefault(trigger["batch_id"], trigger["batch_sequence"])
    for trigger in watch_triggers:
        action = action_of.get(trigger.get("watched_event"))
        if action is not None and action in batch_of:
            trigger["batch_sequence"], trigger["batch_id"] = batch_of[action], action
            trigger["same_action_as"] = action
        else:
            trigger["batch_sequence"], trigger["batch_id"] = own_sequence, own_id


def _battlefield_watches(state: dict[str, Any], events: list[dict[str, Any]], *, batch_label: str,
                         turn_player: str | None, turn_id: str, occurrences: dict[str, Any]) -> list[dict[str, Any]]:
    """2026-09-28: a Battlefield's own watches (BATTLEFIELD_WATCH_FIELDS) - "When a unit moves from
    here": one trigger per Unit whose Move left this Battlefield (Core 383.3.a), its source the
    Battlefield, its controller the Battlefield's controller as the trigger is scheduled (Core
    190.6.a; a Battlefield's control changes only in a later Cleanup, 190.4.c) or, uncontrolled,
    the Turn Player (190.6.b) - and none is guessed when neither is known. A Battlefield is always
    on the board, so it always listens."""
    from effect_ir import battlefield_identity

    scheduled: list[dict[str, Any]] = []
    for battlefield_id in sorted(state.get("battlefields") or {}):
        battlefield = state["battlefields"][battlefield_id]
        for field, fixed in BATTLEFIELD_WATCH_FIELDS.items():
            descriptors = battlefield.get(field) or []
            if not descriptors:
                continue
            here = {"kind": "battlefield", "battlefield": battlefield_id}
            obj_kind = lambda e: e.get("object_kind") or ((state.get("objects") or {}).get(e.get("object")) or {}).get("kind")
            matched = [event for event in events if event.get("kind") in fixed["kinds"]
                       and event.get("location_before") == here and obj_kind(event) == fixed["object_kind"]]
            if field == "chosen_here_triggers":
                matched = [event for event in matched if event.get("chosen_by") == "spell" and event.get("actor")
                           and event.get("controller") == event.get("actor")]
            if not matched:
                continue
            if field == "chosen_here_triggers":
                # one per player whose first choosing here this turn this is, however many Units that one choosing names
                first: list[dict[str, Any]] = []
                for event in matched:
                    key = (f"{battlefield_identity(state, battlefield_id) or battlefield_id + '@0'}|{field}|{event['actor']}|"
                           f"{turn_id}")
                    if not occurrences.get(key):
                        first.append(event)
                    occurrences[key] = int(occurrences.get(key, 0)) + 1
                matched = first
                if not matched:
                    continue
            controller = battlefield.get("controller") or turn_player
            if controller is None:
                raise WatchUnsupported(
                    f"{battlefield_id}'s {field} triggered while it has no controller and no Turn Player was supplied "
                    f"(Core 190.6.b); its controller is not guessed", "battlefield_trigger_controller_unknown")
            identity = battlefield_identity(state, battlefield_id) or f"{battlefield_id}@0"
            for descriptor in descriptors:
                for index, event in enumerate(matched):
                    entry = _scheduled({**descriptor, "controller": controller, "source_object": battlefield_id},
                                       event, trigger_kind="watched")
                    entry["trigger_id"] = f"{descriptor['trigger_id']}@{batch_label}" + (f"#{index}" if index else "")
                    entry["source_identity"] = identity
                    if descriptor.get("effect_program_hash"):
                        entry["effect_program_hash"] = descriptor["effect_program_hash"]
                    if field == "chosen_here_triggers":
                        entry["noted_player"] = event["actor"]
                    scheduled.append(entry)
    return scheduled


def delayed_matches(state: dict[str, Any], events: list[dict[str, Any]] | None = None, *, turn_id: str,
                    moment: str | None = None, only_watch: bool = False) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Returns (scheduled, dropped). A delayed trigger fires once, and one
    whose bound identity is gone is dropped with its reason (Core 124)."""
    from effect_ir import object_identity

    def bound_identity(entry: dict[str, Any], event: dict[str, Any] | None) -> str | None:
        """The identity the binding is tested against. An event *about* the
        target is what changed its identity — dying moves the card to the Trash
        and makes a new object (Core 124) — so the binding is tested against
        the identity the event saw, not the one it left behind."""
        target = entry["target_object"]
        if event is not None and event.get("object") == target:
            return event.get("identity_before")
        return object_identity(state, target) if target in (state.get("objects") or {}) else None

    scheduled: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    for entry in state.get("delayed_triggers") or []:
        source_now = object_identity(state, entry["source_object"]) if entry["source_object"] in (state.get("objects") or {}) else None
        waits = entry["waits_for"]
        if only_watch and waits["kind"] == "turn":
            continue
        # package 10: "this turn" - once the turn it was made in is over it no longer waits (Core 317.2)
        if entry.get("until") == "end_of_turn" and entry.get("created_turn") != turn_id:
            dropped.append({"delayed_id": entry["delayed_id"], "reason": "expired_end_of_turn",
                            "created_turn": entry.get("created_turn"), "rule_locators": ["Core 317.2"]})
            continue
        if entry.get("target_object") is not None and waits["kind"] == "turn":
            found = bound_identity(entry, None)
            if found != entry["target_identity"]:
                dropped.append({"delayed_id": entry["delayed_id"], "reason": "target_identity_changed",
                                "bound_to": entry["target_identity"], "found": found,
                                "rule_locators": ["Core 124"]})
                continue
        if waits["kind"] == "turn":
            if moment == waits["moment"] and waits.get("turn_id", turn_id) == turn_id:
                scheduled.append(_scheduled(entry | {"trigger_id": entry["delayed_id"]}, {},
                                            trigger_kind="delayed",
                                            extra={"delayed_id": entry["delayed_id"], "moment": waits["moment"],
                                                   "snapshot": entry.get("snapshot"),
                                                   "source_identity_at_creation": entry["source_identity"],
                                                   "source_identity_now": source_now,
                                                   **({"effect_program_hash": entry["effect_program_hash"]}
                                                      if entry.get("effect_program_hash") else {})}))
                if entry.get("target_object") is not None:
                    # set 2 package A3 (Hostile Takeover: "Lose control of that unit and recall it at end of turn"):
                    # the unit it was bound to as it was created is its "it" (Core 359.3.f.3.a) - checked above to be
                    # that same object still (124)
                    scheduled[-1]["trigger_event"] = {"event_id": f"delayed:{entry['delayed_id']}", "kind": "delayed_bound",
                                                      "object": entry["target_object"],
                                                      "identity": entry["target_identity"]}
            continue
        matched_but_unbound: dict[str, Any] | None = None
        fired = 0
        for event in events or []:
            watch = {k: v for k, v in waits.items() if k != "kind"}
            if not watch_matches(state, watch, event, source_object=entry["source_object"], controller=entry["controller"]):
                continue
            # package 10 (Noxian Guillotine): "the next time IT takes damage" - only an event about the bound object
            if entry.get("about_target") and event.get("object") != entry.get("target_object"):
                continue
            if entry.get("target_object") is not None:
                found = bound_identity(entry, event)
                if found != entry["target_identity"]:
                    matched_but_unbound = {"delayed_id": entry["delayed_id"], "reason": "target_identity_changed",
                                           "bound_to": entry["target_identity"], "found": found,
                                           "rule_locators": ["Core 124"]}
                    continue
            if True:
                # package 10 (Imperial Decree): a repeating one fires once per matching event, each its own trigger
                trigger_id = entry["delayed_id"] + (f"#{event.get('event_id')}" if entry.get("repeats") else "")
                fired += 1
                scheduled.append(_scheduled(entry | {"trigger_id": trigger_id}, event,
                                            trigger_kind="delayed",
                                            extra={"delayed_id": entry["delayed_id"], "snapshot": entry.get("snapshot"),
                                                   "source_identity_at_creation": entry["source_identity"],
                                                   "source_identity_now": source_now,
                                                   **({"effect_program_hash": entry["effect_program_hash"]}
                                                      if entry.get("effect_program_hash") else {})}))
                matched_but_unbound = None
                if entry.get("repeats"):
                    continue
                break  # it fires once
        if matched_but_unbound is not None:
            dropped.append(matched_but_unbound)
    return scheduled, dropped


def settle_delayed(state: dict[str, Any], fired: list[dict[str, Any]], dropped: list[dict[str, Any]]) -> dict[str, Any]:
    """Remove the delayed triggers that fired and the ones that lost their
    binding. Everything else waits."""
    import state_copy

    repeating = {entry["delayed_id"] for entry in state.get("delayed_triggers") or [] if entry.get("repeats")}
    spent = {entry.get("delayed_id") for entry in fired if entry.get("delayed_id") not in repeating} \
        | {entry["delayed_id"] for entry in dropped}
    if not spent or not state.get("delayed_triggers"):
        return state
    new_state = state_copy.deepcopy(state)
    remaining = [entry for entry in new_state["delayed_triggers"] if entry["delayed_id"] not in spent]
    if remaining:
        new_state["delayed_triggers"] = remaining
    else:
        new_state.pop("delayed_triggers", None)
    return new_state


def apply_multipliers(state: dict[str, Any], scheduled: list[dict[str, Any]],
                      events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """"Triggers an additional time": every multiplier that applies adds its
    copies of the trigger the game generated. A multiplier never applies to a
    copy — that is what `causal_depth` guards — and a depth beyond the declared
    bound is refused by name rather than bounded by a recursion limit."""
    by_id = {event.get("event_id"): event for event in events}
    expanded: list[dict[str, Any]] = []
    for entry in scheduled:
        depth = entry.get("causal_depth", 0)
        if depth > MAX_CAUSAL_DEPTH:
            raise WatchUnsupported(
                f"trigger {entry.get('trigger_id')!r} arrived at causal depth {depth}, beyond the declared bound "
                f"{MAX_CAUSAL_DEPTH} (ADR-0014 §2)", "trigger_multiplier_depth")
        expanded.append(entry)
        if depth == MAX_CAUSAL_DEPTH:
            continue  # a copy is never itself multiplied
        event = by_id.get(entry.get("watched_event")) or {}
        for multiplier in state.get("trigger_multipliers") or []:
            if not watch_matches(state, multiplier["applies_to"], event,
                                 source_object=entry.get("source_object"), controller=multiplier["controller"]):
                continue
            for copy_index in range(multiplier["extra_times"]):
                expanded.append({**entry, "causal_depth": depth + 1,
                                 "multiplied_by": multiplier["multiplier_id"],
                                 "copy_index": copy_index,
                                 "rule_locators": ["Core 383.3"]})
    return expanded
