"""Repeat a cold group-planning trial using real SQLite, Git and synthetic local steps.

Run from a development checkout with `PYTHONPATH=src:. python scripts/benchmark_groups.py`.
No daemon, network, package install, external repository or provider is needed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import sys
import tempfile
from pathlib import Path
from statistics import median

import pytest

from act_ci import group_store
from act_ci.ui_routes import ADMIN_PRINCIPAL as ADMIN
from tests.test_group_dispatch import claim, setup
from tests.test_group_timings import BASE, INVENTORY, PATH, WORKFLOW

# A tiny local stand-in for act. The real scheduler still checks evidence and
# exact test coverage, normalizes ZIPs and writes every result to SQLite.
STEPS = r"""
import json, pathlib, sys, time, yaml, zipfile
args = sys.argv[1:]
def flag(name):
    return args[args.index(name) + 1]
root = pathlib.Path(flag("-C"))
job = yaml.safe_load((root / flag("-W")).read_text())["jobs"]["tests"]
inventory = json.loads((root / ".github/konro/tests.yml.json").read_text())
group = job["strategy"]["matrix"]["group"][0]
times = {case["id"]: case["estimate_ms"] for case in inventory["tests"]}
if "KONRO_TEST_IDS" in job.get("env", {}):
    ids = json.loads(job["env"]["KONRO_TEST_IDS"])
else:
    ids = list(times)[int(group)::4]
assert ids
time.sleep(inventory["setup_ms"] / 1000)
for name in ids:
    time.sleep(times[name] / 1000)
report = {"version": 1, "tests": [{"id": name, "ms": times[name]} for name in ids]}
name = "timings-" + group
path = pathlib.Path(flag("--artifact-server-path")) / "1" / name / (name + ".zip")
path.parent.mkdir(parents=True)
with zipfile.ZipFile(path, "w") as archive:
    archive.writestr("konro-timings.json", json.dumps(report))
marker = pathlib.Path(__file__).parent / (group + ".ids")
marker.write_text(json.dumps(ids))
event = dict(jobID="tests", job="tests", matrix={"group": group})
print(json.dumps(dict(event, stepID=["1"], stage="Main", msg="test", stepResult="success")))
print(json.dumps(dict(event, jobResult="success")))
"""


async def trial(root: Path, slots: int, suite: str, mode: str) -> tuple[int, int, int]:
    times = (600, 400, 600, 400, 200, 200) if suite == "long" else (5,) * 6
    cases = [{"id": f"case{i}", "estimate_ms": ms} for i, ms in enumerate(times)]
    inventory = {**BASE, "tests": cases, "setup_ms": 120}
    with pytest.MonkeyPatch.context() as patch:
        state, parent, _ = setup(root, patch, slots=slots, workflow=WORKFLOW, files={INVENTORY: json.dumps(inventory)})
        (root / "act").write_text(f"#!{sys.executable}\n" + STEPS)
        repo = state.db.get_run(parent)["repo_id"]
        group_store.set_policy(state.db, repo, PATH, 4, 0, True, mode)
        active = set()
        async with asyncio.timeout(30):
            while True:
                while row := claim(state, slots):
                    active.add(asyncio.create_task(state.worker.execute_claimed_run(row)))
                if not active:
                    break
                done, active = await asyncio.wait(active, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
        run = state.service.get_run_status(ADMIN, parent)
        assert run.status == "passed", run.error_message
        ids = [name for marker in root.glob("*.ids") for name in json.loads(marker.read_text())]
        assert sorted(ids) == [c["id"] for c in cases]
        assert run.timing.estimated_usd_micros == 0 and not run.timing.cost_pending
        return run.timing.actual_ms, run.timing.worker_ms, len(run.groups)


async def main(repetitions: int) -> None:
    print("suite,mode,slots,groups,trials,median_ms,p95_ms,median_worker_ms,rental_usd")
    for suite in ("long", "short"):
        for mode in ("balance", "order"):
            for slots in (1, 2, 4):
                results = []
                for _ in range(repetitions):
                    with tempfile.TemporaryDirectory() as directory:
                        results.append(await trial(Path(directory), slots, suite, mode))
                wall, worker, groups = zip(*results, strict=True)
                assert len(set(groups)) == 1
                p95 = sorted(wall)[math.ceil(.95 * repetitions) - 1]
                print(suite, mode, slots, groups[0], repetitions, median(wall), p95, median(worker), 0,
                      sep=",", flush=True)


if __name__ == "__main__":
    logging.basicConfig(level=logging.ERROR)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trials", type=int, default=10)
    args = parser.parse_args()
    if args.trials < 1:
        parser.error("--trials must be positive")
    asyncio.run(main(args.trials))
