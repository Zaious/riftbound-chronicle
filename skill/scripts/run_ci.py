#!/usr/bin/env python3
"""Run the CI workflow's steps here: what GitHub would run, read off the parsed workflow (ci_workflow.plan).

Each single step in the checkout, and each line of the off-cwd step from an empty directory by absolute path, at most
--jobs at a time. `uses` and the PyYAML install are GitHub's own and are only counted. What this shows is the steps'
result on this machine - its system is printed - and never that GitHub ran them.

    python skill/scripts/run_ci.py [--jobs 3] [--plan]
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import os
import platform
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ci_workflow as W  # noqa: E402

for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--jobs", type=int, default=3)
    parser.add_argument("--plan", action="store_true", help="count the steps and run none")
    args = parser.parse_args()
    try:
        plan = W.plan()
    except W.WorkflowError as why:
        print(f"FAILED: {why}")
        return 1
    ran = [("repo", s, a) for _, s, a in plan["single"]] + [("off-cwd", s, a) for s, a in plan["off_cwd"]]
    said = (f"{plan['steps']} steps of the workflow: {len(plan['uses'])} uses, {len(plan['install'])} install, "
            f"{len(plan['single'])} run in the checkout, 1 off cwd of {len(plan['off_cwd'])}")
    if args.plan:
        print(said)
        return 0
    away = tempfile.mkdtemp(prefix="engine-ci-")
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}

    def run(step):
        where, script, extra = step
        began = time.time()
        done = subprocess.run([sys.executable, str(ROOT / script), *extra], cwd=str(ROOT if where == "repo" else away),
                              capture_output=True, text=True, encoding="utf-8", errors="replace", env=env)
        return where, script, done.returncode, time.time() - began, (done.stdout + done.stderr)[-1500:]

    failed, began = [], time.time()
    with cf.ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        for where, script, code, seconds, tail in pool.map(run, ran):
            print(f"{'ok' if code == 0 else 'FAIL':4s} {where} {script} ({seconds:.1f}s)", flush=True)
            if code:
                failed.append(f"{where} {script}")
                print(tail, flush=True)
    print(f"{said}; {len(ran)} run, {len(failed)} failed; {time.time() - began:.0f} s; {platform.system()} "
          f"{platform.release()}, Python {platform.python_version()}")
    for f in failed:
        print("  FAILED " + f)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
