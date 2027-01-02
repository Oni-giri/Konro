[Konro](../README.md) / [Development and tests](development.md)

# Running Konro's tests on Konro

**This is an informational pilot.** GitHub Actions still runs Tests on pull requests and
pushes to `main`. Keep it running throughout the comparison. A previously reviewed
deployment tests each candidate. Never install a PR on the service evaluating that PR.

## Test coverage

| Job in `.github/workflows/tests.yml` | Evidence |
| --- | --- |
| `level1-tests` | Python Level 1, including both `sh` and BusyBox `sh` firewall tests. Browser tests are skipped here. |
| `frontend` | TypeScript, generated API types, Vitest, production build, size and naming checks. One `frontend-dist` archive. |
| `browser` × Chromium, Firefox, WebKit | Three fresh checkouts. Each needs the same build, checks it against the server and runs its entire Playwright suite including accessibility checks. |

Every job checks the expected Git SHA and clean tree before installing dependencies.
The build and its three consumers print the SHA-256 of `dist/index.html`. This checks
the entry point across jobs. Konro also checks the retained archive during transfer.
Each pytest invocation reports totals from JUnit. A skipped browser test, missing
artifact or failing sibling prevents a pass.

Each job also prints one SHA-256 digest of its test identities and outcomes
before the CI systems mask their logs. Pytest uses JUnit class, parameterized
name and skip state. Vitest uses the relative file path, full name and status.
Sorting these lists preserves duplicate cases while allowing different worker
orders. Absolute paths, timings and test output are excluded. Compare the same
job across systems. A missing digest, including in an older report, or a
different set of cases with the same totals requires manual review.

Each Python and browser job in Tests and Recovery tests uses two pytest
workers in the same job.
`--dist loadfile` keeps tests from one file together. Automatic restarts are disabled,
so a worker crash fails the job. The worker count stays fixed even on
large hosts. This uses more memory than serial execution. The number of
Konro slots, browser jobs and release checks stays the same. The reusable
release workflow continues to run each browser suite serially.

Tests and Recovery tests allow 20 minutes for Python, 15 for the frontend build
and 25 for each browser, including setup. The original serial run took over
23 minutes for Python and nearly 26 for WebKit on the pilot host. The viewport
sweep alone resizes each page over 100 times. Keep all widths in that check.
The reusable release workflow retains its 15-minute browser limit.
Check the separate Konro whole-run timeout as well. On one slot the five
jobs can take up to 110 minutes in total, plus planning and cleanup.

To reproduce locally with the development dependencies installed, run
`python -m pip install pytest-xdist==3.9.0` and
`pytest -m "not docker" -v -n 2 --dist loadfile --max-worker-restart 0`.
For an elapsed time comparison, run the same suite serially and save separate
JUnit reports with `--junitxml=FILE`. Compare names, outcomes and counts,
including both shell variants. To compare a browser, follow the
[browser setup](development.md), then run `pytest -m browser -v --browser-name firefox`
with and without the same worker flags. Keep reports outside the checkout.

Edit Level 1 in `tests.yml`, and shared web jobs in `frontend.yml`. Then run
`python scripts/sync_test_workflows.py` and commit both generated files. The check
`python scripts/sync_test_workflows.py --check` detects drift. GitHub's release
workflow still calls `frontend.yml` directly. The pilot inlines those jobs for the
[dependency planner](parallel-groups.md). It uses pinned ZIP upload and download
actions compatible with the bundled act runner. Recheck both the real GitHub runner
and act before changing pins. See [the upstream upload report](https://github.com/nektos/act/issues/6114).

Keep Docker integration, Compose, Umbrel, release guards, publishing and multi-platform
builds on GitHub Actions. Never use `ci-publish.yml` to recover ordinary PR checks.

## Set up the shadow run

1. Save the current deployed commit, act version, workflow files, [rulesets](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets-for-a-repository/managing-rulesets-for-a-repository),
   branch protection and required check names with their sources in the maintainer's
   recovery records. Check inherited rules and merge queues too. Ensure a second
   authorized maintainer can recover the repository independently of Konro.
2. On the last known-good server, register `konro` with
   `https://github.com/Oni-giri/Konro.git`, default branch `main`, no clone key,
   workflow secrets, privileged Docker access, extra networks, reuse or overflow.
   Start at low priority with one run per repository. Set the whole-run timeout to
   cover setup and all five jobs on the actual worker. Watch queue age, disk, peak
   memory and other repositories before adding capacity.
3. Start with a pinned, trusted commit and only `level1-tests`. Label the result
   partial. Then in **Repositories → Limits**, select `.github/workflows/tests.yml`,
   enable **Schedule dependent jobs and share declared artifacts**, choose one active
   group and zero rental starts. Confirm artifact retention is enabled. Leave test membership
   to the project. Verify one build and all three browser entries in a full run.
4. Under **GitHub**, set the exact PR workflow to `.github/workflows/tests.yml`,
   enable proposed merges and PR polling. Existing PRs may need another commit before
   a poll starts a run. Scope separate read and status credentials to this repository
   alone, with **Pull requests** read and **Commit statuses** read/write respectively.
   No publishing access is needed. Post the whole-workflow status
   `konro/merge/tests.yml` without a private URL. Confirm the tested merge SHA and
   source in GitHub's merge box. Leave all required checks unchanged.
5. For main pushes, configure the [signed webhook](github.md#webhooks-optional)
   separately. Expose only that route. Select `tests.yml` by its full path and
   restrict pushes to `main`. Check signature rejection, delivery deduplication
   and tag and branch filtering before relying on this path. PR polling also
   checks for changes to the base branch.

Forks stay on the existing GitHub-hosted path. Follow GitHub's
[runner safety guidance](https://docs.github.com/en/actions/reference/security/secure-use#hardening-for-self-hosted-runners).
Never auto-approve a fork on this server. If a future gate covers forks, a maintainer
can review the complete change and open a trusted same-repository PR for the vetted
commits, preserving authorship and linking the contribution. Require fresh checks on
that PR. Keep GitHub protection available for direct fork merges until an equally
safe path is demonstrated. A manual run or status on another SHA cannot substitute.

## Compare the runs

Use the collector from a **reviewed** checkout. Use a private, access-controlled
directory for evidence. Export after both systems finish and delivery settles,
while logs and the merge commit are still available. Keep every attempt including
failures. Never run a candidate's scripts against a production database.

```bash
umask 077
python3 -I scripts/ci_compare.py github "$ACTIONS_RUN_ID" >> actions.jsonl
# On the deployment host, from the reviewed checkout. Use the actual deployed
# server SHA and act version. Adjust the database mount for your installation.
docker compose exec -T web python3 -I - konro "$KONRO_RUN_ID" \
  --server "$DEPLOYED_SHA" --act "$ACT_VERSION" \
  < scripts/ci_compare.py >> konro.jsonl
# On the maintainer machine after bringing the sanitized records together.
python3 -I scripts/ci_compare.py compare actions.jsonl konro.jsonl
```

The GitHub export uses the authenticated `gh` CLI. The Konro export uses read-only
SQLite. Both extract measurements without printing raw logs. Preserve a manual
ledger of PRs, head and base changes, run IDs and outages so a failed export or
missing run stays visible. Record failed test names and reasons separately after
reviewing them for sensitive data. If a PR is closed or updated before export, the
GitHub association may be unavailable. Reconcile unmatched rows with that ledger.

Compare the same PR, parents, proposed merge, checkout tree and workflow digest.
Review every job, its passed, skipped and failed tests, build identity and final
outcome. Partial, reused, repeated, incomplete and mismatched records need review.
A successful partial retry cannot repair the original evidence. Check status
identity and delivery independently. Text markers come from the tested code and
cannot authenticate a result.

The table reports elapsed time and summed child worker time separately. The former
includes queuing. Worker time can exceed elapsed time during parallel runs.
Konro records the job limit from the frozen selection. A missing limit or
a worker time above that limit requires review even when the job passed.
Worker time includes cleanup, so a late finish can also mean the command
finished on time and teardown took longer. Check both timestamps. Earlier
deployments that relied on act alone have no evidence of job enforcement.

The JSON also records queue time and per-job setup. GitHub setup runs through
checkout verification, Konro setup ends when act starts. Compare them within each
system. Check sampled peak RAM, CPU, rentals, cost, retries and cleanup on Konro.
Mark unavailable metrics as unknown. Report median and range, investigate outliers,
and explain coverage or performance differences before proposing a change.

### Initial measurements

These are partial probes of the runner, excluded from the PR comparison.

| Probe | GitHub Actions | Konro | Outcome |
| --- | --- | --- | --- |
| Python on `ae3e546` | 2,856 passed, 236 skipped, 22 deselected in 380 s | 2,851 passed, 236 skipped, 22 deselected in 1,058 s | Five missing BusyBox cases. The workflow now installs BusyBox and checks both shells. |
| Frontend on `cec54ee` | Unpaired | 510 passed, build and ZIP upload succeeded in about 119 s | The earlier upload clients failed on act. Confirm all three downloads too. |

## Recover during an outage

The tests-only [manual workflow](../.github/workflows/recovery.yml) must be on the
default branch for [manual dispatch](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/manually-run-a-workflow).
Use trusted workflow code from `main` and a reviewed, accessible 40-character commit.
For a PR, record the proposed merge and verify its parents first.

```bash
gh api "repos/Oni-giri/Konro/pulls/$PR" --jq '[.base.sha,.head.sha,.merge_commit_sha]'
gh api "repos/Oni-giri/Konro/commits/$REVISION" --jq '[.sha,.parents[].sha]'
gh workflow run recovery.yml --ref main -f revision="$REVISION"
gh run list --workflow recovery.yml --limit 5
gh run watch "$RECOVERY_RUN_ID" --exit-status
```

Check the revision and tree printed by all five jobs. The workflow uses read-only
permissions and no Konro connection, release credentials or deployment steps.
The dispatch runs from `main`. Its result [might not satisfy a required PR check](https://docs.github.com/en/pull-requests/collaborating-with-pull-requests/collaborating-on-repositories-with-code-quality-features/troubleshooting-required-status-checks).

For a local regression check, run the following command with the development
dependencies installed.

```bash
python -m pytest tests/test_ci_pilot.py tests/test_ci_compare.py tests/test_group_deadlines.py tests/test_github_push.py
```

The tests use disposable Git repositories and SQLite databases, simulated GitHub
responses and a test double for act. Check that a timeout fails the whole run even
when all browsers pass, and that only the new merge can receive a success after
either parent changes. A rejected status update must remain unconfirmed until
delivery succeeds.

Rehearse these steps in a disposable GitHub repository with synthetic code before cutover.

1. Save the working automatic Tests workflow and protection settings. Add the
   candidate Konro check as required and withhold that status. Prove a PR with
   passing Actions tests is blocked. Run manual recovery while Konro is down.
2. An authorized repository administrator restores the saved automatic PR workflow
   and its enabled state independently of Konro. If needed, use the repository's
   documented emergency change process. Restore the earlier required Actions names
   and sources and remove only the unavailable Konro requirement. Preserve unrelated
   review, branch, signature and source rules. Verify the resulting settings.
3. Push a repair commit to the blocked PR. A failing test must block it. Verify all
   automatic PR checks on a fixed revision before merging. Check `main` after merge.
   Record the outage, who changed the rules, the revisions and the observed results.
4. Repair the service from a known-good deployment. Repeat the overlap and recovery
   checks before considering the Konro requirement again.

## Decision before switching

Review **10–20 consecutive comparable PRs**. Require at least ten, zero unexplained
differences or false passes, complete coverage, and a successful recovery drill.
Exercise a new head, base-only change, duplicate delivery, cancellation, fork,
unavailable worker, bad status credential and restart. Deliberately fail Python
and a browser independently on both systems. A late success must leave a failed
aggregate failed. If discrepancies remain after twenty PRs, continue both systems.

Submit the evidence and rule change for separate review. Verify the expected status
source, stale or absent results and contributor path while Actions still runs. If a
merge queue is enabled, test `merge_group` separately first. Only after a successful
overlap may an authorized maintainer retire duplicate required checks and automatic
jobs. Retain the manual workflow and shared release checks. Verify the next PR and
main push end to end. Restore the saved settings and automatic tests on any regression.
