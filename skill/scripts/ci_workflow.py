"""The CI workflow, read as the YAML it is - never line by line.

From a0a4402 (2026-10-09, pushed 10-12) to 226c79b the workflow was not YAML - one step name with an unquoted ": ", seven such
names in the end - so GitHub ran none of it, while every local runner read its lines with a pattern and said the CI passed.
Whatever runs or counts the steps reads them here: check_ci_workflow, check_ci_lists_every_check, run_ci, and the private
overlay's run_gates.

PyYAML is needed (it is not in the standard library; the workflow installs it). Without it every reader fails by name -
none of them skips.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
JOB = "checks"
SINGLE = re.compile(r"python3 (skill/scripts/[\w./]+\.py)((?: \S+)*)")
OFF_CWD_HEAD = ('REPO="$GITHUB_WORKSPACE"', 'cd "$(mktemp -d)"')
OFF_CWD_LINE = re.compile(r'python3 "\$REPO/(skill/scripts/[\w./]+\.py)"((?: \S+)*)')
INSTALL = re.compile(r"python3 -m pip install pyyaml==\d+\.\d+\.\d+")


class WorkflowError(RuntimeError):
    """The workflow cannot be read, or holds what no reader here knows how to run. The message says what."""


def _yaml():
    try:
        import yaml
    except ImportError:
        raise WorkflowError("PyYAML is not installed, so the CI workflow cannot be read as YAML "
                            "(python3 -m pip install pyyaml); it is not read any other way") from None
    return yaml


def load(text: str | None = None) -> dict:
    """The workflow as YAML; a key written twice in one mapping is refused (PyYAML keeps the last and says nothing)."""
    yaml = _yaml()

    class Loader(yaml.SafeLoader):
        pass

    def mapping(loader, node, deep=False):
        keys = [loader.construct_object(k, deep=deep) for k, _ in node.value]
        twice = sorted({str(k) for k in keys if keys.count(k) > 1})
        if twice:
            raise WorkflowError(f"the workflow writes {twice} twice in one mapping (line {node.start_mark.line + 1})")
        return yaml.SafeLoader.construct_mapping(loader, node, deep=deep)

    Loader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, lambda l, n: mapping(l, n, deep=True))
    try:
        doc = yaml.load(WORKFLOW.read_text(encoding="utf-8") if text is None else text, Loader=Loader)
    except yaml.YAMLError as why:
        mark = getattr(why, "problem_mark", None)
        raise WorkflowError(f"the workflow is not YAML: {getattr(why, 'problem', why)}"
                            + (f" (line {mark.line + 1})" if mark else "")) from None
    if not isinstance(doc, dict) or set(doc.get("jobs") or {}) != {JOB} or not isinstance(doc["jobs"][JOB].get("steps"), list):
        raise WorkflowError(f"the workflow is not one job {JOB!r} with its steps")
    # YAML 1.1 reads the key `on` as true
    if set(doc) != {"name", True, "jobs"} or not isinstance(doc[True], dict) or set(doc[True]) != {"push", "pull_request"}:
        raise WorkflowError(f"the workflow's own keys are {sorted(map(str, doc))}")
    return doc


def plan(text: str | None = None) -> dict:
    """Every step of the job, as what runs it: {"steps": how many, "uses": [...], "install": [...], "single": [(name, script,
    args)], "off_cwd": [(script, args)]}. A step that is none of these is refused - none is left out of the plan."""
    out: dict = {"uses": [], "install": [], "single": [], "off_cwd": []}
    steps = load(text)["jobs"][JOB]["steps"]
    blocks = 0
    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            raise WorkflowError(f"step {index} is not a mapping")
        if set(step) <= {"uses", "with"} and isinstance(step.get("uses"), str):
            out["uses"].append(step["uses"])
            continue
        if set(step) != {"name", "run"} or not isinstance(step["name"], str) or not isinstance(step["run"], str):
            raise WorkflowError(f"step {index} has {sorted(step)}, not a name and what it runs")
        run = step["run"].strip()
        if INSTALL.fullmatch(run):
            out["install"].append(run)
        elif SINGLE.fullmatch(run):
            found = SINGLE.fullmatch(run)
            out["single"].append((step["name"], found.group(1), found.group(2).split()))
        else:
            lines = run.split("\n")
            if tuple(lines[:2]) != OFF_CWD_HEAD:
                raise WorkflowError(f"step {index} ({step['name']!r}) runs what no runner here knows: {lines[0][:80]!r}")
            blocks += 1
            for line in lines[2:]:
                found = OFF_CWD_LINE.fullmatch(line)
                if found is None:
                    raise WorkflowError(f"the off-cwd step holds a line no runner here knows: {line[:80]!r}")
                out["off_cwd"].append((found.group(1), found.group(2).split()))
    if blocks != 1:
        raise WorkflowError(f"the workflow has {blocks} off-cwd steps, not one")
    out["steps"] = len(steps)
    return out


def checks(text: str | None = None) -> list[str]:
    """The checks the workflow runs, each once, in its order ("skill/scripts/check_x.py") - what the overlay's gates run."""
    return list(dict.fromkeys(script for _, script, _ in plan(text)["single"]
                              if re.fullmatch(r"skill/scripts/check_\w+\.py", script)))
