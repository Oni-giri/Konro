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

Enable [artifact retention](storage.md#run-artifacts) on the server. Have the producer use `actions/upload-artifact@v4` or later with a unique, simple name, and a directly dependent job use `actions/download-artifact@v4` or later with that same name. For example, upload `frontend/dist` once as `frontend-dist` and let every browser download it into its own workspace. Include a matrix value such as `trace-${{ matrix.browser }}` when multiple groups upload files. Use unconditional actions with named ZIP artifacts. Use the same major versions your runner supports.

Each consumer receives only its declared downloads. The provider connection carries files to or from a temporary machine before deletion. Konro verifies transfer digests and repacks regular files into a fresh ZIP without extracting paths on the server. Transfers are limited to 16 declarations per job, 32 MiB of ZIP data, 64 MiB uncompressed and 4,096 entries per archive. Lower configured limits still apply. Keep enough total retention space for the whole run. A missing, expired, evicted or altered file fails the consumer before its steps run. A graph with default-branch-only secrets stays local.

A partial retry repeats only the selected rows locally with their recorded direct inputs and indices. It fails if the repository authorization, revision or required files have changed. A complete repeat runs prerequisites again and checks the splitter against the frozen rows. Start a new run to accept new membership.
