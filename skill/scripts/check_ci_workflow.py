#!/usr/bin/env python3
"""The CI workflow is YAML, and what runs its steps runs all of them.

GitHub ran none of the workflow from a0a4402 (2026-10-09, pushed 10-12: a step name with an unquoted ": ") on, and the local
runners, which read it line by line, kept saying it passed. The file kept at skill/data/ci_fixtures is the workflow as it stood on
2026-11-20 (226c79b), byte for byte but for its line ends: seven of its names are not YAML.

  W1 YAML     a YAML parser (PyYAML) reads the workflow; no mapping writes a key twice; one job; every step is one a runner
              knows; every step has a name of its own
  W2 all      the steps the local runner would run (run_ci, the overlay's run_gates) are the workflow's, none left out:
              counted here off the parsed document apart from ci_workflow's own plan
  W3 bites    the file of 2026-11-20 does not parse; nor does this workflow with any one of those seven names unquoted again;
              a duplicated key, a second job, a step no runner knows, and an unknown off-cwd line are each refused
  W4 no YAML  without PyYAML this check, check_ci_lists_every_check and run_ci fail, and say so; none skips

    python skill/scripts/check_ci_workflow.py
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import ci_workflow as W  # noqa: E402

BROKEN = SCRIPT_DIR.parent / "data" / "ci_fixtures" / "ci_2026-11-20_not_yaml.yml.txt"
WAS_NOT_YAML = 7
errors: list[str] = []


def fail(label: str, why: str) -> None:
    errors.append(f"{label}: {why}")


def refused(text: str) -> str | None:
    try:
        W.plan(text)
    except W.WorkflowError as why:
        return str(why)
    return None


def names_not_yaml(text: str) -> list[str]:
    """The step-name lines of a workflow's text that are not YAML by themselves."""
    yaml = W._yaml()
    out = []
    for line in text.split("\n"):
        if re.match(r"^ {6}- name: ", line):
            try:
                yaml.safe_load(line)
            except yaml.YAMLError:
                out.append(line)
    return out


def main() -> int:
    text = W.WORKFLOW.read_text(encoding="utf-8").replace("\r\n", "\n")
    try:
        doc, plan = W.load(text), W.plan(text)
    except W.WorkflowError as why:
        print(f"FAILED: the CI workflow\n  - W1 YAML: {why}")
        return 1
    steps = doc["jobs"][W.JOB]["steps"]
    named = [s["name"] for s in steps if "name" in s]
    if len(set(named)) != len(named):
        fail("W1 YAML", "two steps have one name")
    # W2: counted off the document itself
    runs = [s["run"].strip() for s in steps if "run" in s]
    singles = [r for r in runs if "\n" not in r and r.startswith("python3 skill/")]
    block = [r for r in runs if "\n" in r]
    lines = [x for r in block for x in r.split("\n") if x.startswith("python3 ")]
    counts = (len(steps), sum(1 for s in steps if "uses" in s), sum(1 for r in runs if "pip install" in r), len(singles), len(block), len(lines))
    mine = (plan["steps"], len(plan["uses"]), len(plan["install"]), len(plan["single"]), 1, len(plan["off_cwd"]))
    if counts != mine or counts[0] != counts[1] + counts[2] + counts[3] + counts[4]:
        fail("W2 all", f"the document has (steps, uses, install, single, off-cwd, its lines) {counts}, the runner's plan {mine}")
    if [f"python3 {s}" + "".join(f" {a}" for a in args) for _, s, args in plan["single"]] != singles:
        fail("W2 all", "the runner's single steps are not the document's, in its order")
    if [f'python3 "$REPO/{s}"' + "".join(f" {a}" for a in args) for s, args in plan["off_cwd"]] != lines:
        fail("W2 all", "the runner's off-cwd lines are not the document's, in its order")
    said = subprocess.run([sys.executable, str(SCRIPT_DIR / "run_ci.py"), "--plan"], capture_output=True, text=True, encoding="utf-8")
    if said.returncode or not said.stdout.startswith(f"{counts[0]} steps of the workflow: {counts[1]} uses, {counts[2]} install, "
                                                     f"{counts[3]} run in the checkout, 1 off cwd of {counts[5]}"):
        fail("W2 all", f"run_ci plans {said.stdout.strip()!r}")
    # W3
    old = BROKEN.read_text(encoding="utf-8").replace("\r\n", "\n")
    bad = names_not_yaml(old)
    if len(bad) != WAS_NOT_YAML or "is not YAML" not in (refused(old) or ""):
        fail("W3 bites", f"the workflow of 2026-11-20 was read ({len(bad)} names not YAML): {refused(old)}")
    if names_not_yaml(text):
        fail("W1 YAML", "a step name is not YAML by itself")
    for line in bad:
        name = line.split("- name: ", 1)[1]
        mended = [x for x in text.split("\n") if x.startswith("      - name: ") and W._yaml().safe_load(x)[0]["name"] == name]
        if len(mended) != 1:
            fail("W3 bites", "a name of the workflow of 2026-11-20 is not in this one, word for word")
        elif refused(text.replace(mended[0], line)) is None:
            fail("W3 bites", "the workflow with one of those names unquoted again was read")
    step = f"      - name: {named[0]}\n"
    for label, changed in (
            ("a key twice", text.replace(step, step + step.replace("- name", "  name"), 1)),
            ("a second job", text + "  other:\n    runs-on: ubuntu-latest\n    steps: []\n"),
            ("a step no runner knows", text.replace("        run: python3 skill/", "        run: bash skill/", 1)),
            ("a step with another key", text.replace(step, step + "        if: false\n", 1)),
            ("an unknown off-cwd line", text.replace('          python3 "$REPO/', '          true "$REPO/', 1)),
            ("no steps", text.split("    steps:")[0] + "    steps: {}\n")):
        if changed == text or refused(changed) is None:
            fail("W3 bites", f"a workflow with {label} was read")
    # W4
    blocker = "import sys; sys.modules['yaml'] = None; import runpy; sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0], run_name='__main__')"
    for script in ("check_ci_lists_every_check.py", "run_ci.py"):
        done = subprocess.run([sys.executable, "-c", blocker, str(SCRIPT_DIR / script)], capture_output=True, text=True,
                              encoding="utf-8", env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        if done.returncode == 0 or "PyYAML is not installed" not in done.stdout:
            fail("W4 no YAML", f"{script} without PyYAML ended {done.returncode}: {(done.stdout + done.stderr).strip()[-120:]!r}")
    kept, sys.modules["yaml"] = sys.modules.get("yaml"), None
    try:
        if "PyYAML is not installed" not in (refused(text) or ""):
            fail("W4 no YAML", "without PyYAML the workflow was read")
    finally:
        sys.modules["yaml"] = kept
    if errors:
        print("FAILED: the CI workflow")
        for e in errors:
            print(f"  - {e}")
        return 1
    print(f"OK: the CI workflow is YAML: {counts[0]} steps ({counts[1]} uses, {counts[2]} install, {counts[3]} in the checkout, one off cwd "
          f"of {counts[5]} lines), all of them the local runner's; the workflow of 2026-11-20 and each of its {len(bad)} names again "
          f"are refused; without PyYAML every reader fails by name (W1-W4)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
