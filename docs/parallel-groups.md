[Konro](../README.md) / [Queue](queue.md)

# Parallel test groups

A project can define the contents of each group in its normal workflow. An administrator decides how many groups may overlap and whether the run may rent any machines. The workflow below keeps four groups on a one-slot server, two slots or four. At most two overlap.

```yaml
name: Test groups
on: [push, pull_request]
jobs:
  tests:
    runs-on: ubuntu-latest
    strategy:
      fail-fast: false
      max-parallel: 2
      matrix:
        group: [api, storage, browser, cli]
    steps:
      - uses: actions/checkout@v7
      - run: ./ci/test-group "$TEST_GROUP"
        env:
          TEST_GROUP: ${{ matrix.group }}
          INDEX: ${{ strategy.job-index }}
          TOTAL: ${{ strategy.job-total }}
```

Have `ci/test-group` reject unknown names. Numbered groups such as `[0, 1, 2, 3]` also work. The original index starts at zero and the total stays four on a retry. Playwright uses one-based shards, so a group can run `npx playwright test --shard="$((INDEX + 1))/$TOTAL"`. Keep tests that must share a process, workspace or database in the same group.

## Enable one workflow

1. Under **Repositories → Limits → Parallel test groups**, open **Preview a workflow** and paste the YAML. Select the event and target branch. Preview reads the text without running it. The actual checkout and its runner configuration are checked again at execution time.
2. Enter the exact file, such as `.github/workflows/tests.yml`. Set a maximum of 1–16 active groups. Set rental starts to **0** for local slots only. Save group limits.
3. Select that same file when running the workflow. For automatic PRs and pushes, set the corresponding [GitHub entry workflow](github.md). Running all discovered files uses the ordinary runner.
4. Open **Run details** to inspect states, original groups, slots, queue and setup times, execution and outputs. A run, its REST and MCP status and its wait result refer to the same parent. The group number and attempt identify each separate log stream. Kept files from local groups appear under their group and attempt.

Setting the maximum active groups to zero removes this workflow's opt-in and stops unfinished groups. New runs then use the ordinary path. Disabling splitting does not disable ordinary overflow for that repository.

## Limits and failure handling

Each attempt reserves the normal workflow RAM and CPU limits. Two groups asking for 1 GiB and one CPU each can reserve 2 GiB and two CPUs in total. Budget for service containers and nested test workers. A Docker-enabled job keeps the exclusive local lock. The number running together is bounded by the workflow setting, matrix limit, available slots, host budget and live headroom. Repository and token limits count the parent once. A large plan yields to other queued runs between claims according to priority and age.

Rental starts count **across the whole run**. Each attempt still has to pass the [overflow checks](queue.md#trust-checks-and-scheduling-order), including repository opt-in, provider eligibility, delays, budgets and available capacity. A failed or uncertain provider request can consume a start. A preflight refusal with no request refunds it. Remote execution may transfer the pinned checkout and ordinary workflow secrets. A zero rental limit for split groups leaves ordinary unsplit runs subject to their existing policy.

Konro pins the checkout, checks event eligibility, validates the selected row before starting and requires evidence that the runner completed that group. A zero exit code alone is insufficient. A setup failure before execution can fall back locally. Once work starts, Konro never retries the entire workflow automatically. Partial retries have separate status contexts. A failing matrix entry cannot be hidden by a later passing entry. Result reuse is disabled for distributed work.

All groups share one deadline from the initial local planning checkout. Cancellation or replacement stops pending work and signals running groups. Drain mode stops new claims. Let the run finish before draining if you need every group to finish. A restart fails interrupted runs and cancels pending groups. Uncertain rental charges remain reserved until reconciled.

For workflows that split into groups, Konro also enforces a literal positive
integer `jobs.<job_id>.timeout-minutes`. Each matrix row gets its own limit,
including dynamically selected rows. The clock starts when a worker claims an
attempt and includes checkout, setup, execution and report validation. The
final database commit is outside this check. Time in the queue consumes
only the shared deadline. The earlier deadline always wins. A pre-execution
fallback to a local slot starts a fresh attempt within the same parent deadline.
A timeout blocks a passing result, even if a later sibling succeeds.

Keep the repository timeout in place. Unsplit workflows still rely on that
limit because [act ignores the job-level timeout](https://nektosact.com/not_supported.html).
A split job with an expression or an invalid timeout stops during planning.
When retrying a group saved before job limits were supported, Konro reads
the limit from the original workflow after verifying its digest. It refuses
an inconsistent saved selection.

## Supported workflow shapes

With dependency scheduling off, Konro accepts up to 64 unconditional independent jobs or matrix entries per plan, one literal axis per job, explicit `fail-fast: false` and an optional positive `max-parallel`. Use simple names, numbers or identifiers for values. Pass matrix values as environment data. Index and total are supported as whole environment values at job or step level. Unsupported strategy expressions, ambiguous selectors, incompatible events, unsafe files and conflicting runner options stop before execution.

By default, workflows with dependencies, deployment environments, reusable workflows, job conditions or more complex matrices stay together. The same applies to fork approvals, ordinary single-job requests, overlays and replacement workflows. The original isolation restrictions continue to apply. An explicit retry of failed grouped jobs preserves the failed rows. Repeating that partial retry preserves its full selected set.


## Run connected jobs on separate slots

Select **Schedule dependent jobs and share declared artifacts** for that workflow. Leave rental starts at zero to use local slots only. Check the preview and save the limits. A server with a single slot can exercise the same dependencies sequentially. The run page and `dependency_jobs` in run details show waiting, active, skipped and finished jobs alongside individual attempts.

Konro validates the graph before the first job. A job waits only for its own prerequisites, including all entries of a matrix. Each producer runs once. A blocked job starts its rental delay when it becomes ready. A failed prerequisite blocks the normal chain, including after a successful cleanup. An explicit `always()` job can inspect failure or skip results. A conditionally skipped job reports success on GitHub unless an upstream failure blocked it. Use the whole workflow result for branch protection.

### Let the project generate the groups

```yaml
on: push
jobs:
  split:
    runs-on: ubuntu-latest
    outputs:
      rows: ${{ steps.list.outputs.rows }}
    steps:
      - id: list
        run: |
          echo 'rows={"group":["api","cli"]}' >> "$GITHUB_OUTPUT"
  tests:
    needs: split
    runs-on: ubuntu-latest
    strategy:
      fail-fast: false
      matrix: ${{ fromJSON(needs.split.outputs.rows) }}
    steps:
      - uses: actions/checkout@v7
      - run: ./ci/test-group "$GROUP"
        env:
          GROUP: ${{ matrix.group }}
  summary:
    needs: tests
    if: always()
    runs-on: ubuntu-latest
    steps:
      - run: echo "Test result is $RESULT"
        env:
          RESULT: ${{ needs.tests.result }}
```

Have the producer check out the project and run its splitter in place of the literal example. Map outputs directly from named steps. An alternative is `group: ${{ fromJSON(needs.split.outputs.rows) }}` inside `matrix` with a JSON array as the output. The collector reads the runner's file-command events. Printed text alone cannot declare an output.

Output values must be nonsecret simple identifiers or numbers, or one group list as shown above. The limit is 16 outputs per producer, 8 KiB per output, one dynamic axis and 64 groups across the workflow. A malformed, missing, masked or ambiguous selection fails before that matrix starts. Pass `needs.<job>.result`, `needs.<job>.outputs.<name>` and dynamic matrix values directly to job or step environment entries. Never put secrets in group names, artifacts or outputs. Use a fixed runner label.

Static matrices can use multiple axes, `include`, `exclude` and `max-parallel`. Literal `fail-fast` defaults to true. A failing member then cancels its pending and running siblings. A job can set literal `continue-on-error: true` for ordinary test failures, except when it publishes required outputs or files. Infrastructure failures still fail the run. Supported job conditions are `success()`, `failure()`, `always()`, `true` and `false`. Workflows using more complex conditions or reusable jobs stay together. The preview explains when such a workflow needs the ordinary runner.

### Transfer a build

Enable [artifact retention](storage.md#run-artifacts) on the server. Have the producer use `actions/upload-artifact@v4` or later with a unique, simple name, and a directly dependent job use `actions/download-artifact@v4` or later with that same name. For example, upload `frontend/dist` once as `frontend-dist` and let every browser download it into its own workspace. Include a matrix value such as `trace-${{ matrix.browser }}` when multiple groups upload files. Use unconditional actions with named ZIP artifacts. Check the versions your runner supports. For the pinned act v0.2.98, use the tested upload v4.6.2 and download v4.3.0 pair. Newer clients can have [known compatibility issues](https://github.com/nektos/act/issues/6114) with act’s artifact API. The workflow planner validates syntax. It never substitutes different action versions.

Each consumer receives only its declared downloads. The provider connection carries files to or from a temporary machine before deletion. Konro verifies transfer digests and repacks regular files into a fresh ZIP without extracting paths on the server. Transfers are limited to 16 declarations per job, 32 MiB of ZIP data, 64 MiB uncompressed and 4,096 entries per archive. Lower configured limits still apply. Keep enough total retention space for the whole run. A missing, expired, evicted or altered file fails the consumer before its steps run. A graph with default-branch-only secrets stays local.

When scheduling dependencies, Konro accepts GitHub’s per-ref replacement option such as `concurrency: {group: 'tests-${{ github.ref }}', cancel-in-progress: true}`. Use a simple prefix and a literal `true`. GitHub manages that queue. Konro applies its own [PR replacement rules](github.md), and manual runs and main pushes remain independent. Other workflow concurrency settings keep the ordinary runner. Job-level deployment and concurrency controls remain unsupported for splitting.

Konro writes each isolated job to a temporary file in the clone’s Git metadata. The checked-in workflow, index and source tree stay intact for tests that inspect them.

A partial retry repeats only the selected rows locally with their recorded direct inputs and indices. It fails if the repository authorization, revision or required files have changed. A complete repeat runs prerequisites again and checks the splitter against the frozen rows. Start a new run to accept new membership.

## Use past timings

The **Use past timings** setting defaults to **Off**. Choose **Start the longest project groups first** to keep every group intact and use recent local durations to order ready siblings. The scheduler only rearranges turns that belong to the same parent. A large suite cannot take a turn away from another repository this way.

### Delegate one job to Konro

Choose **Schedule dependent jobs and share declared artifacts** and **Balance a project test inventory**. Enable artifact retention. Keep the numbered matrix in `.github/workflows/tests.yml` as an upper bound. Use a single static `group` axis starting at zero. The job must be required and unconditional apart from the normal success condition.

```yaml
on: [push, pull_request]
jobs:
  tests:
    runs-on: ubuntu-latest
    strategy:
      fail-fast: false
      matrix:
        group: [0, 1]
    steps:
      - uses: actions/checkout@v7
      - run: python -m pip install pytest
      - run: python ci/run-group.py
        env:
          GROUP: ${{ matrix.group }}
      - uses: actions/upload-artifact@v4
        with:
          name: timings-${{ matrix.group }}
          path: konro-timings.json
          if-no-files-found: error
```

Commit the inventory as `.github/konro/tests.yml.json`. Its name is the workflow filename plus `.json`. Omitting the inventory keeps the project's original groups. Invalid inventory data stops the run before dispatch.

```json
{
  "version": 1,
  "job": "tests",
  "runtime": "py312",
  "setup_ms": 3000,
  "tests": [
    {"id": "tests/test_store.py", "together": "db", "exclusive": ["shared-db"], "estimate_ms": 18000},
    {"id": "tests/test_index.py", "together": "db", "estimate_ms": 12000},
    {"id": "tests/test_api.py", "memory_mb": 768, "estimate_ms": 30000}
  ]
}
```

Each ID represents one runnable unit, such as a file or an individual test. Use 1–512 unique IDs, each at most 192 characters. Begin IDs with a letter, digit or underscore. The remaining characters can also include `_.:/@+,[]=-`. Avoid `..`. Runtime, optional `browser`, set and resource names use simple alphanumeric labels with optional dots, dashes and underscores after the first character. Change the labels when the environment changes.

Konro keeps linked `together` sets and shared `exclusive` resources in the same group, including transitive links. Each group runs its units serially. Up to eight named resources per ID are allowed. An exclusive resource is also locked against other delegated groups in the repository while the group is running. A memory request must fit the workflow's per-worker allocation. It cannot raise the allocation.

Konro supplies a JSON array in `KONRO_TEST_IDS` and the number of selected groups in `KONRO_GROUP_COUNT`. Leave both names free. The matrix index and `strategy.job-total` still refer to the declared matrix. Keep an explicit fallback for other runners. For this three-file example, `ci/run-group.py` could contain the following.

```python
import json
import os
import subprocess
import sys
import time
from pathlib import Path

fallback = [
    ["tests/test_store.py", "tests/test_index.py"],
    ["tests/test_api.py"],
]
if "KONRO_TEST_IDS" in os.environ:
    ids = json.loads(os.environ["KONRO_TEST_IDS"])
else:
    ids = fallback[int(os.environ["GROUP"])]

results = []
for test_id in ids:
    start = time.monotonic_ns()
    subprocess.run([sys.executable, "-m", "pytest", "-q", "--", test_id], check=True)
    elapsed = max(1, (time.monotonic_ns() - start) // 1_000_000)
    results.append({"id": test_id, "ms": elapsed})
Path("konro-timings.json").write_text(json.dumps({"version": 1, "tests": results}))
```

Pass IDs as data. Avoid shell evaluation. For suites sharing a process or expensive fixtures, use one ID per indivisible unit and have your own test runner write the report. Keep the fallback and inventory in sync. Ensure your runner returns a failure if tests fail or the intended tests never run.

The declared artifact must contain only `konro-timings.json` at its root. Both the inventory and the individual report are bounded at 128 KiB. Report one positive integer duration in milliseconds per assigned ID, at most 24 hours. Missing, duplicate or extra IDs fail the group even if its script exits successfully. A retry uses its original assignments. Durations that cannot fit the observed execution time are excluded from learning. A project controls both the tests and the report, so these checks cannot prove a dishonest script ran its tests. Keep private information out of file names, test IDs, reports and workflow output. The timing summary and public status omit individual IDs. Authorized artifact readers can see the reports.

### Interpret the estimates

Only successful full runs from signed default-branch GitHub push deliveries train the schedule. Both the parent and child must pass. PRs, retries, arbitrary refs and in-repository runner image builds cannot train it. Each estimate uses the median of up to nine successful measurements from the last 30 days. History is scoped by repository, workflow path and content, job or group, test, runner image and resources, machine class, runtime and browser where applicable. Changing inventory membership alone preserves usable measurements.

Konro starts with the longest indivisible sets, choosing the eligible slot with the earliest estimated finish. A new unit uses its estimate when present, otherwise the available median with a one-second floor, or one second with no history. The initial setup estimate defaults to three seconds. Compare a single group with wider plans, charging additional setup for every extra worker in the decision. A short suite can stay together. The planner considers CPU, RAM, slot limits, Docker locks, eligible provider profiles and rental delay. Actual admission still checks the live queue, hardware, budgets and privileges. Other work can delay a group or change where it runs.

**Run details → Test groups** and the `timing` object in the run API separate waiting time from resource usage.

- **Forecast** assumes a quiet server and includes queue and planning time so far. It is absent for partial runs, retries, dynamic or conditional graphs and unknown durations. **Actual** spans enqueue to the terminal result.
- **Together**, **Planned** and the job's **Actual** compare the delegated job alone. The actual interval starts when that job becomes eligible.
- **Finished worker time** sums finished attempts, including overlapping ones. Setup measures time before the runner starts. Provisioning and transfers are separate diagnostics that can overlap other intervals. Peak RAM is the highest sampled value for one worker. Rental estimates can remain pending or unknown.

### Reproduce a local comparison

From a development checkout with the test dependencies installed, run `PYTHONPATH=src:. python scripts/benchmark_groups.py --trials 20`. It uses Git, SQLite and the scheduler, with a synthetic local runner and no paid machines. Each trial starts cold. Six units take 600, 400, 600, 400, 200 and 200 ms in the long suite or 5 ms each in the short suite. Each group adds 120 ms of simulated setup plus process and file overhead. The fixed plan stripes those units across four groups. The delegated plan can choose fewer. These measurements describe this fixture only.

| Suite | Plan | Slots | Groups | Median elapsed (ms) | p95 elapsed (ms) | Median worker time (ms) |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Long | Fixed | 1 | 4 | 3506.5 | 3562 | 3429 |
| Long | Delegated | 1 | 1 | 2743 | 2763 | 2655 |
| Long | Fixed | 2 | 4 | 1762 | 1802 | 3375 |
| Long | Delegated | 2 | 2 | 1568 | 1602 | 2946 |
| Long | Fixed | 4 | 4 | 1182.5 | 1204 | 3743.5 |
| Long | Delegated | 4 | 4 | 1026.5 | 1035 | 3765 |
| Short | Fixed | 1 | 4 | 1011 | 1029 | 936.5 |
| Short | Delegated | 1 | 1 | 332.5 | 362 | 265 |
| Short | Fixed | 2 | 4 | 617 | 644 | 1068 |
| Short | Delegated | 2 | 1 | 320 | 327 | 257 |
| Short | Fixed | 4 | 4 | 437 | 449 | 1413 |
| Short | Delegated | 4 | 1 | 323.5 | 331 | 260 |

All 240 trials cost $0 in rentals. Four slots shortened elapsed time on the long suite while increasing total worker time relative to one slot. The short suite finished sooner in a single group even with four slots available.
