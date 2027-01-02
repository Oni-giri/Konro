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

The first version accepts up to 64 unconditional independent jobs or matrix entries per plan, one literal axis per job, explicit `fail-fast: false` and an optional positive `max-parallel`. Use simple names, numbers or identifiers for values. Pass matrix values as environment data. Index and total are supported as whole environment values at job or step level. Unsupported strategy expressions, ambiguous selectors, incompatible events, unsafe files and conflicting runner options stop before execution.

Workflows with dependencies, deployment environments, reusable workflows, job conditions or more complex matrices stay together. The same applies to fork approvals, ordinary single-job requests, overlays and replacement workflows. The original isolation restrictions continue to apply. An explicit retry of failed grouped jobs preserves the failed rows. Repeating that partial retry preserves its full selected set.
