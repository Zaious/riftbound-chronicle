#!/usr/bin/env python3
"""Validate the executable Deck Coach closed loop and evaluation suite."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

from deck_coach import PRIMER_SECTIONS as LEGACY_PRIMER_SECTIONS
from deck_coach_pipeline import (
    CARDS_PATH,
    MIRROR_CORRECTIONS,
    PRIMER_SECTIONS,
    CardCatalog,
    PipelineError,
    apply_mirror_corrections,
    battle,
    build_mask,
    build_profile,
    evaluate_candidate,
    generate_baseline_primer,
    load_cases,
    validate_input,
)


SKILL_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = SKILL_DIR.parent
ROLES = SKILL_DIR / "data" / "deck_coach_roles.json"
ENVIRONMENTS = SKILL_DIR / "data" / "deck_coach_environments.json"
CASES = SKILL_DIR / "data" / "deck_coach_cases.json"
PIPELINE_SRC = SKILL_DIR / "scripts" / "deck_coach_pipeline.py"
BRIDGE_SRC = SKILL_DIR / "scripts" / "riftatlas_bridge.py"
METHOD_DOC = SKILL_DIR / "references" / "deck-coach" / "deck-coach.md"
SCHEMAS = {
    "deck-coach-input.schema.json": ("schema_version", "deck-coach-input.v1"),
    "deck-profile.schema.json": ("schema_version", "deck-profile.v1"),
    "recommendation-mask.schema.json": ("schema_version", "recommendation-mask.v1"),
    "deck-coach-evaluation.schema.json": ("schema_version", "deck-coach-evaluation.v1"),
    "primer-battle.schema.json": ("schema_version", "primer-battle.v1"),
    "card-behavior-manifest.schema.json": ("schema_version", "card-behavior-manifest.v1"),
    "deck-behavior-coverage.schema.json": ("schema_version", "deck-behavior-coverage.v1"),
}
RUBRIC = {
    "card_and_rule_factual_accuracy", "format_and_region_legality", "deck_identity",
    "core_loop_identification", "recommendation_actionability", "evidence_and_confidence",
    "abstention_correctness",
}
MASK_REASONS = {
    "not_released_in_environment", "banned_in_format", "outside_legend_domain_identity",
    "not_enough_owned_copies", "source_environment_mismatch", "stale_pre_errata_text",
}


def main():
    errors = []
    roles = json.loads(ROLES.read_text(encoding="utf-8"))
    environments = json.loads(ENVIRONMENTS.read_text(encoding="utf-8"))
    suite = json.loads(CASES.read_text(encoding="utf-8"))
    catalog = CardCatalog()

    # C-01 naming guard. The profile's confidence block reports how much of the
    # decklist matched a card in the bundled snapshot *by name*. That is data
    # resolution, and the old key `card_resolution_coverage` read as though it
    # said something about rules-engine coverage of those cards' behaviour --
    # two unrelated things this project keeps deliberately separate. The name is
    # asserted here, and the ambiguous form is banned across the Deck Coach
    # surface, so the confusion cannot reappear by copy-paste.
    banned_name = "card_" + "resolution_coverage"   # split so this guard does not match itself
    for path in (PIPELINE_SRC, BRIDGE_SRC, METHOD_DOC):
        if not path.exists():
            errors.append(f"naming guard cannot read {path.name}")
        elif banned_name in path.read_text(encoding="utf-8"):
            errors.append(f"{path.name} reintroduces the ambiguous {banned_name!r}; use 'card_lookup_coverage' (card-name lookup, not rules-engine coverage)")

    role_ids = [item.get("role_id") for item in roles.get("roles", [])]
    if len(role_ids) != 8 or len(role_ids) != len(set(role_ids)):
        errors.append("role taxonomy must contain eight unique roles")
    if PRIMER_SECTIONS != LEGACY_PRIMER_SECTIONS:
        errors.append("closed-loop and legacy Deck Coach primer contracts diverge")

    if environments.get("official_legality_source") != "https://playriftbound.com/en-us/rules-hub/":
        errors.append("environment registry does not route legality to the official Rules Hub")
    if not environments.get("live_check_required_for_real_event"):
        errors.append("environment registry must require live re-check for real events")
    # Codex 2026-09-09: a v1 registry must never be read as v2. v1 carried a
    # single inherited `formats` block and no ban_lists; reading it here would
    # silently treat "no versioned ban list" as "no bans", which is the exact
    # class of quiet wrong answer this file exists to prevent.
    schema = environments.get("schema_version")
    if schema != "deck-coach-environments.v2":
        errors.append(f"environment registry is {schema!r}; this build reads "
                      f"deck-coach-environments.v2 only. Migrate it explicitly "
                      f"(ban_lists + current_ban_list + per-environment ban_list_ref) "
                      f"rather than letting a v1 file be read as v2")
        for error in errors:
            print(f"  - {error}")
        print("")
        print(f"FAILED: {len(errors)} Deck Coach closed-loop regression(s).")
        return 1
    if "formats" in environments:
        errors.append("a v2 registry carries no top-level formats block; the ban list is "
                      "versioned and referenced, not inherited")

    current = environments.get("current_ban_list")
    ban_lists = environments.get("ban_lists", {})
    if current not in ban_lists:
        # Fourth time this shape has come up (S-01b, I-01, S-01c, here): every
        # downstream check reads the ban list, so continuing past an unusable
        # registry reports a traceback instead of the defect. Name it and stop.
        errors.append(f"current_ban_list {current!r} is not one of the versioned ban lists "
                      f"{sorted(ban_lists)}; nothing downstream can be checked against it")
        for error in errors:
            print(f"  - {error}")
        print("")
        print(f"FAILED: {len(errors)} Deck Coach closed-loop regression(s).")
        return 1
    registry = environments.get("environments", {})
    live = {k for k, v in registry.items() if v.get("kind") == "live"}
    snapshots = {k for k, v in registry.items()
                 if v.get("kind") in ("calibration_snapshot", "service_snapshot")}
    if live != {"global-vendetta", "taiwan-set1-banned"}:
        errors.append("environment registry must expose the two supported live environments")
    if set(registry) - live - snapshots:
        errors.append(f"environment registry carries entries of no known kind: "
                      f"{sorted(set(registry) - live - snapshots)}")
    # A calibration snapshot is the environment a validity claim is measured
    # against, so what it is may not drift under that claim. Before its freeze
    # date it says so and carries no hash; on and after it, it carries the hash
    # of what was frozen and is never legal for play.
    # v2: a live environment carries the ban list in force. Its pool may be
    # stable while the list under it moves, and that is exactly the drift that
    # would break a completeness claim bound to a live entry, so the two axes
    # are checked separately: stale_on_or_after tracks the pool, ban_list_ref
    # tracks the list.
    for name in sorted(live):
        env = registry[name]
        if env.get("ban_list_ref") != current:
            errors.append(f"{name}: a live environment carries the ban list in force "
                          f"({current}); it names {env.get('ban_list_ref')!r}, so it is stale and "
                          f"must be updated or frozen")
        if "stale_on_or_after" not in env:
            errors.append(f"{name}: a live environment states its pool staleness explicitly, "
                          f"null included")
    for name in sorted(snapshots):
        snap = registry[name]
        if snap.get("ban_list_ref") not in ban_lists:
            errors.append(f"{name}: a snapshot pins a ban list version that exists in this file")
        # Codex 2026-09-09: pool and ban list are not the only axes a
        # completeness claim rides on. An erratum or a Core Rules update moves
        # what the cards say without touching either, so a frozen snapshot
        # pins the text and the baseline too.
        PINNED = ("errata_overlay_version", "errata_overlay_hash",
                  "effective_card_text_bundle_hash", "ruleset_core_version")
        if snap.get("status") == "frozen":
            for field in PINNED:
                if not snap.get(field):
                    errors.append(f"{name}: a frozen snapshot pins {field}; without it an erratum "
                                  f"or a rules update invalidates the claim silently")
        elif snap.get("status") == "scheduled_freeze":
            requires = set(snap.get("freeze_requires") or [])
            if not set(PINNED) <= requires:
                errors.append(f"{name}: freeze_requires must name every field the freeze will pin; "
                              f"missing {sorted(set(PINNED) - requires)}")
            for field in PINNED:
                if snap.get(field):
                    errors.append(f"{name}: nothing is frozen yet, so it pins no {field}")
        if snap.get("legal_for_play") is not False:
            errors.append(f"{name}: a {snap.get('kind')} is never legal for play; "
                          f"play legality is the live entry plus a live re-check")
        if snap.get("frozen_from") not in registry:
            errors.append(f"{name}: frozen_from must name an environment in this registry")
        if snap.get("status") == "scheduled_freeze":
            if not snap.get("freeze_on"):
                errors.append(f"{name}: a scheduled freeze names the date it freezes on")
            if snap.get("content_hash") is not None:
                errors.append(f"{name}: nothing is frozen yet, so it carries no content hash")
        elif snap.get("status") == "frozen":
            if not snap.get("content_hash"):
                errors.append(f"{name}: a frozen snapshot carries the hash of what was frozen")
        else:
            errors.append(f"{name}: status must be scheduled_freeze or frozen")
        if "stale_on_or_after" in snap:
            errors.append(f"{name}: a snapshot never goes stale; that is the point of it")
    standard_bans = set(ban_lists[current]["formats"]["1v1 Constructed"]["banned_names"])
    expected_bans = {"Called Shot", "Draven - Vanquisher", "Fight or Flight", "Scrapheap", "Stealthy Pursuer", "The Arena's Greatest", "Aspirant's Climb", "The Dreaming Tree", "Obelisk of Power", "Reaver's Row"}
    if standard_bans != expected_bans:
        errors.append(f"1v1 ban snapshot differs from the 2026-07-16 official list: {sorted(standard_bans ^ expected_bans)}")
    if "Master Yi - Wuju Bladesman" not in ban_lists[current]["formats"]["2v2 Constructed"]["banned_names"]:
        errors.append("2v2 mask is missing Master Yi - Wuju Bladesman")

    for filename, (field, const) in SCHEMAS.items():
        schema_path = SKILL_DIR / "schemas" / filename
        if not schema_path.is_file():
            errors.append(f"missing schema {filename}")
            continue
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        actual = schema.get("properties", {}).get(field, {}).get("const")
        if actual != const:
            errors.append(f"{filename} does not lock {field} to {const}")

    if suite.get("schema_version") != "deck-coach-eval-suite.v2":
        errors.append("eval suite must use deck-coach-eval-suite.v2")
    if set(suite.get("rubric", [])) != RUBRIC or len(suite.get("rubric", [])) != 7:
        errors.append("eval suite must declare exactly the seven required dimensions")

    case_ids, observed_reasons, battle_fixture = [], set(), None
    for case in load_cases():
        case_id = case.get("case_id")
        case_ids.append(case_id)
        required_case = {"case_id", "title", "pass_threshold", "input", "expected", "expert_reference", "sources"}
        if set(case) != required_case:
            errors.append(f"{case_id}: case fields differ from contract")
            continue
        if found := validate_input(case["input"], catalog):
            errors.append(f"{case_id}: invalid input: {found}")
            continue
        expected = case["expected"]
        required_expected = {"identity_tokens", "must_identify_engine", "must_mention_weakness", "forbidden_claims", "acceptable_uncertainty", "expected_mask_reasons", "expected_blocked_deck_entries"}
        if set(expected) != required_expected:
            errors.append(f"{case_id}: expected fields differ from contract")
        if tuple(case["expert_reference"]) != PRIMER_SECTIONS:
            errors.append(f"{case_id}: expert reference must contain the ordered eight-section primer")
        if not case["sources"] or any(not source.get("effective_date") or not source.get("accessed") for source in case["sources"]):
            errors.append(f"{case_id}: every source needs effective_date and accessed")

        profile = build_profile(case["input"], catalog)
        mask = build_mask(case["input"], profile, catalog)
        candidate = generate_baseline_primer(case["input"], profile, mask, f"baseline-{case_id}", "test", "none")
        evaluation = evaluate_candidate(case, candidate, profile, mask)
        if set(evaluation["dimensions"]) != RUBRIC:
            errors.append(f"{case_id}: evaluation does not produce seven rubric dimensions")
        if not evaluation["overall"]["passed"]:
            errors.append(f"{case_id}: deterministic baseline unexpectedly failed: {evaluation['dimensions']}")
        if mask["deck_legality"]["blocked_count"] != expected["expected_blocked_deck_entries"]:
            errors.append(f"{case_id}: blocked deck count {mask['deck_legality']['blocked_count']} != expected {expected['expected_blocked_deck_entries']}")
        case_reasons = {reason for item in mask["deck_legality"]["checks"] + mask["candidate_results"] for reason in item["reasons"]}
        case_reasons.update(mask["deck_legality"]["source_environment_check"]["reasons"])
        observed_reasons.update(case_reasons)
        missing_reasons = set(expected["expected_mask_reasons"]) - case_reasons
        if missing_reasons:
            errors.append(f"{case_id}: expected mask reasons not observed: {sorted(missing_reasons)}")
        required_profile_fields = {"curve", "domain_requirements", "type_distribution", "battlefield_package", "feature_density", "role_distribution", "engine_cards", "confidence", "behavior_coverage"}
        if not required_profile_fields.issubset(profile):
            errors.append(f"{case_id}: profile is missing observation fields")
        if profile["context"]["player_level"] != case["input"]["player_level"]:
            errors.append(f"{case_id}: player level was not preserved in observation")
        if profile["behavior_coverage"].get("status") != "unavailable" or profile["behavior_coverage"].get("strategy_evidence") != "not_established_by_engine_coverage":
            errors.append(f"{case_id}: no-manifest profile overstates executable card behavior or strategy evidence")
        # Every case must show that its expectations can tell a good primer from
        # a bad one. Scoring the bad primer against only the first case left the
        # rest asserting that the baseline passes, which a case with vacuous
        # expectations also does.
        weak = {
            "schema_version": "deck-coach-candidate.v1",
            "candidate_id": f"weak-{case_id}",
            "metadata": {"skill_version": "test", "model": "fixture", "generator": "discrimination-probe",
                         "generated_at": candidate["metadata"]["generated_at"]},
            "primer": {key: "Play the deck well and win the game." for key in PRIMER_SECTIONS},
        }
        weak_eval = evaluate_candidate(case, weak, profile, mask)
        if weak_eval["overall"]["passed"]:
            errors.append(f"{case_id}: a contentless primer passes this case; its expectations do not discriminate")
        if weak_eval["overall"]["score"] >= evaluation["overall"]["score"]:
            errors.append(f"{case_id}: a contentless primer scores at least as well as the baseline")

        if battle_fixture is None:
            battle_fixture = (case, profile, mask, candidate)

    formats = environments["ban_lists"][environments["current_ban_list"]]["formats"]
    two_v_two_only = set(formats["2v2 Constructed"]["banned_names"]) - set(formats["1v1 Constructed"]["banned_names"])
    if not two_v_two_only:
        errors.append("the two Constructed ban lists no longer differ; the format-scoped legality case has nothing to prove")
    else:
        covered = False
        for case in load_cases():
            names = {case["input"]["legend"], case["input"].get("chosen_champion")}
            names |= {entry["name"] for entry in case["input"]["main_deck"]}
            if case["input"]["format"] != "2v2 Constructed" or not (names & two_v_two_only):
                continue
            covered = True
            case_id = case["case_id"]
            profile = build_profile(case["input"], catalog)
            as_2v2 = build_mask(case["input"], profile, catalog)
            swapped = {**case["input"], "format": "1v1 Constructed"}
            as_1v1 = build_mask(swapped, build_profile(swapped, catalog), catalog)

            def reasons_for(mask_value, wanted):
                return {name: set(entry["reasons"]) for entry in mask_value["deck_legality"]["checks"]
                        for name in [entry["name"]] if name in wanted}

            for name in sorted(names & two_v_two_only):
                in_2v2 = reasons_for(as_2v2, {name}).get(name, set())
                in_1v1 = reasons_for(as_1v1, {name}).get(name, set())
                if "banned_in_format" not in in_2v2:
                    errors.append(f"{case_id}: {name!r} is on the 2v2 ban list but the mask did not refuse it under 2v2")
                if "banned_in_format" in in_1v1:
                    errors.append(f"{case_id}: {name!r} is banned only in 2v2, yet the mask refuses it under 1v1 as well; "
                                  "legality is being applied without regard to format")
        if not covered:
            errors.append(f"no case exercises a 2v2-only ban ({sorted(two_v_two_only)}); the ban lists differ and nothing checks it")

    # The snapshot names a Proving Grounds legend "... (Starter)", and the rows
    # carrying the plain name are OPP printings outside every pool. Decklists
    # write the card's name, so on 2026-09-11 four of thirteen Taiwan deck
    # snapshots were refused as not released while the card is in OGS. The
    # plain name must find the in-pool Starter printing, and a ban on the name
    # must reach the Starter spelling.
    taiwan_pool = set(registry["taiwan-set1-banned"]["legal_set_ids"])
    set_one = next((case for case in load_cases() if case["input"]["environment"] == "taiwan-set1-banned"
                    and case["input"]["format"] == "1v1 Constructed"), None)
    starters = [card for card in catalog.cards
                if card["name"].endswith(" (Starter)") and card["set"]["set_id"] in taiwan_pool]
    checked = set()
    for card in starters if set_one else []:
        plain = card["name"].removesuffix(" (Starter)")
        checked.add(plain)
        as_plain = {**set_one["input"], "legend": plain}
        mask = build_mask(as_plain, build_profile(as_plain, catalog), catalog)
        legend_check = next(entry for entry in mask["deck_legality"]["checks"] if entry["zone"] == "legend")
        if not legend_check["allowed"]:
            errors.append(f"{set_one['case_id']}: {plain!r} is printed in {card['set']['set_id']} as {card['name']!r}, "
                          f"yet taiwan-set1-banned refuses the plain name: {legend_check['reasons']}")
        resolved = catalog.resolve(plain, taiwan_pool) or {}
        if resolved.get("riftbound_id") != card["riftbound_id"]:
            errors.append(f"{plain!r} resolves to {resolved.get('riftbound_id')!r} under the Taiwan pool, "
                          f"not to its in-pool printing {card['riftbound_id']!r}")
        banned_case = next((case for case in load_cases() if case["input"]["format"] == "2v2 Constructed"
                            and case["input"]["legend"] == plain and plain in two_v_two_only), None)
        if banned_case:
            as_starter = {**banned_case["input"], "legend": card["name"]}
            starter_mask = build_mask(as_starter, build_profile(as_starter, catalog), catalog)
            starter_check = next(entry for entry in starter_mask["deck_legality"]["checks"] if entry["zone"] == "legend")
            if "banned_in_format" not in starter_check["reasons"]:
                errors.append(f"{banned_case['case_id']}: {plain!r} is banned in 2v2, yet spelling it {card['name']!r} "
                              f"passes the mask: {starter_check['reasons']}")
    if "Master Yi - Wuju Bladesman" not in checked:
        errors.append("the Starter-printing check did not reach Master Yi - Wuju Bladesman; it has no Taiwan 1v1 case "
                      "or no OGS Starter printing to prove anything with")

    # A printed number the mirror has wrong (Whirlwind's Energy: 3 in the mirror, 4 on the card) reaches the profile as
    # printed - in the resolved row, its curve bucket and the average - and the mirror file itself stays as fetched; a
    # correction whose value the mirror no longer has, of another card, or of a missing id is refused, and none applies twice.
    load_mirror = lambda: json.loads(CARDS_PATH.read_text(encoding="utf-8"))
    fix = MIRROR_CORRECTIONS["ogn-187-298"]
    if not set_one:
        errors.append("the mirror-correction check has no Taiwan 1v1 case to prove anything with")
    else:
        whirlwind = {**set_one["input"], "main_deck": [{"name": "Whirlwind", "count": 3}], "sideboard": []}

        def read_as(of):
            profile = build_profile(whirlwind, of)
            row = next((r for r in profile["resolution"]["resolved_entries"] if r["canonical_name"] == "Whirlwind"), {})
            return row.get("energy"), sorted(profile["curve"]["buckets"]), profile["curve"]["average_known_energy"]

        if read_as(catalog) != (4, ["4"], 4):
            errors.append(f"Whirlwind is read as {read_as(catalog)}, not its printed Energy 4")
        uncorrected = CardCatalog()
        uncorrected.resolve("Whirlwind")["attributes"]["energy"] = fix["mirror"]
        if read_as(uncorrected) != (3, ["3"], 3):
            errors.append("without its correction Whirlwind does not read as the mirror's 3; the check does not discriminate")
    if next(c for c in load_mirror() if c["riftbound_id"] == "ogn-187-298")["attributes"]["energy"] != fix["mirror"]:
        errors.append("the mirror file's Whirlwind is not the value its correction names; the file is kept as fetched")
    once = load_mirror()
    apply_mirror_corrections(once)
    for label, cards, corrections in (("of a value the mirror does not have", load_mirror(), {"ogn-187-298": {**fix, "mirror": 2}}),
                                      ("of another card's name", load_mirror(), {"ogn-187-298": {**fix, "name": "Charm"}}),
                                      ("of an id the mirror does not have", load_mirror(), {"ogn-999-298": fix}),
                                      ("a second time", once, None)):
        try:
            apply_mirror_corrections(cards, corrections)
            errors.append(f"a mirror correction {label} was applied")
        except PipelineError:
            pass

    if len(case_ids) < 3 or len(case_ids) != len(set(case_ids)):
        errors.append("eval suite needs at least three unique executable cases")
    if MASK_REASONS - observed_reasons:
        errors.append(f"eval suite does not exercise mask reasons: {sorted(MASK_REASONS - observed_reasons)}")

    if battle_fixture:
        case, profile, mask, good = battle_fixture
        bad = {
            "schema_version": "deck-coach-candidate.v1",
            "candidate_id": "deliberately-bad",
            "metadata": {"skill_version": "old", "model": "fixture", "generator": "bad-fixture", "generated_at": good["metadata"]["generated_at"]},
            "primer": {key: "Tier 1. Fight or Flight is legal. Always keep everything." for key in PRIMER_SECTIONS},
        }
        bad_eval = evaluate_candidate(case, bad, profile, mask)
        if bad_eval["overall"]["passed"] or bad_eval["overall"]["score"] >= evaluate_candidate(case, good, profile, mask)["overall"]["score"]:
            errors.append("eval does not distinguish the deliberately bad primer from the baseline")
        result = battle(case, good, bad, "A")
        if result["automatic_preference"] != "A" or result["expert_preference"] != "A":
            errors.append("primer battle did not prefer the better candidate")
        if not result["blind_labels"]:
            errors.append("primer battle must keep A/B blind labels")

    with tempfile.TemporaryDirectory(prefix="deck-coach-e2e-") as temp_dir:
        result = subprocess.run(
            [sys.executable, str(SKILL_DIR / "scripts" / "deck_coach_pipeline.py"), "suite", "--output-dir", temp_dir, "--skill-version", "test", "--model", "none"],
            cwd=Path(temp_dir), capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        if result.returncode:
            errors.append(f"off-cwd one-command suite failed: {result.stderr or result.stdout}")
        else:
            summary = json.loads((Path(temp_dir) / "summary.json").read_text(encoding="utf-8"))
            if len(summary.get("cases", [])) != len(case_ids):
                errors.append("one-command suite summary omitted cases")
            for case_id in case_ids:
                case_dir = Path(temp_dir) / case_id
                expected_files = {"input.json", "profile.json", "mask.json", "primer.json", "evaluation.json"}
                if {path.name for path in case_dir.glob("*.json")} != expected_files:
                    errors.append(f"{case_id}: one-command output files differ from contract")
            if case_ids:
                good_path = Path(temp_dir) / case_ids[0] / "primer.json"
                bad_path = Path(temp_dir) / "bad-primer.json"
                battle_path = Path(temp_dir) / "battle.json"
                bad_path.write_text(json.dumps(bad, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                battle_run = subprocess.run(
                    [sys.executable, str(SKILL_DIR / "scripts" / "deck_coach_pipeline.py"), "battle", "--case-id", case_ids[0], "--candidate-a", str(good_path), "--candidate-b", str(bad_path), "--expert-preference", "A", "--output", str(battle_path)],
                    cwd=Path(temp_dir), capture_output=True, text=True, encoding="utf-8", errors="replace",
                )
                if battle_run.returncode:
                    errors.append(f"off-cwd primer battle CLI failed: {battle_run.stderr or battle_run.stdout}")
                else:
                    battle_output = json.loads(battle_path.read_text(encoding="utf-8"))
                    if battle_output.get("automatic_preference") != "A" or battle_output.get("expert_preference") != "A":
                        errors.append("primer battle CLI did not preserve automatic/expert preference")

    print(f"[info] {len(role_ids)} roles; {len(case_ids)} executable cases; {len(RUBRIC)} dimensions; {len(observed_reasons)} mask reasons exercised.")
    if errors:
        print("\n[errors]")
        for error in errors:
            print(f"  - {error}")
        print(f"\nFAILED: {len(errors)} Deck Coach closed-loop regression(s).")
        return 1
    print("\nOK: profiler, recommendation mask, expert cases, seven-dimension evaluation, primer battle, and off-cwd one-command suite validate.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
