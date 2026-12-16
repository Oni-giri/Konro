[Konro](../README.md) / [Documentation](README.md)

# REST API

- [List configured repositories](#list-configured-repositories)
- [Register repositories](#register-repositories)
- [Trigger a standard run](#trigger-a-standard-run)
- [One-off tests](#one-off-tests)
- [Cancel outdated runs in the same group (opt-in)](#cancel-outdated-runs-in-the-same-group-opt-in)
- [Run only one job](#run-only-one-job)
- [Rerun only the failed jobs](#rerun-only-the-failed-jobs)
- [Reuse a recent passing result (opt-in)](#reuse-a-recent-passing-result-opt-in)
- [Cancel outdated branch runs by default](#cancel-outdated-branch-runs-by-default)
- [Poll status, fetch logs, or cancel](#poll-status-fetch-logs-or-cancel)
- [Where time and RAM go](#where-time-and-ram-go)
- [Wait for a run to finish](#wait-for-a-run-to-finish)
- [Failed tests summary](#failed-tests-summary)

[Create a bearer token](repositories.md#api-tokens) before making requests. Use an operator token for the examples that start or change runs.

Set your base URL and bearer token. The example uses the default address on the Docker host.

```bash
export KONRO_URL="http://127.0.0.1:8755"
export KONRO_TOKEN="actci_..."
```

## List configured repositories

```bash
curl -sS -H "Authorization: Bearer $KONRO_TOKEN" \
  "$KONRO_URL/api/v1/repos"
```

## Register repositories

On the **Repositories** page, save a single **Git account connection** (a fine-grained GitHub token
with read-only *Contents*, or an SSH deploy key). It is encrypted at rest and used by every
repository whose credential is `global` (the default) — so you never paste a token per repo,
and agents never need to see it.

An `operator` token can then register a repository over the API or MCP with no secret at all:

```bash
curl -sS -X POST "$KONRO_URL/api/v1/repos" \
  -H "Authorization: Bearer $KONRO_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"name": "my-service", "git_url": "https://github.com/me/my-service.git"}'
```

Registration is idempotent (same name + URL returns the existing repo) and is audited as
`repos.register`. It is limited to known forges (`github.com`, `gitlab.com`, `bitbucket.org`,
`codeberg.org`, `gitea.com`); anything else must be added in the UI. `viewer` tokens are
rejected. Workflow secrets and API keys are intentionally **not** accepted here — add those on
the **Repositories** page yourself.

## Trigger a standard run

To repeat the [first workflow](../README.md#run-your-first-workflow) through the API, use the same repository name and workflow path.

```bash
curl -sS -X POST "$KONRO_URL/api/v1/runs" \
  -H "Authorization: Bearer $KONRO_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "repo": "my-service",
    "ref": "HEAD",
    "event": "push",
    "workflow": ".github/workflows/ci.yml"
  }'
```

## One-off tests

Use `overlay` to add or replace files in a single checkout. If your existing workflow already discovers the new test, the overlay is enough. Otherwise, supply a `replacement_workflow` for that run.

This example assumes the runner has pytest installed. Replace the ref and callback URL with your own, or omit `callback_url` to poll for results. Setting `"private": true` hides logs and overlay contents from viewer tokens.

```bash
curl -sS -X POST "$KONRO_URL/api/v1/runs" \
  -H "Authorization: Bearer $KONRO_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "repo": "my-service",
    "ref": "HEAD",
    "private": true,
    "overlay": {
      "tests/test_agent_holdout.py": "def test_edge_case():\n    assert 2 + 2 == 4\n"
    },
    "replacement_workflow": "name: Holdout\non: [push]\njobs:\n  verify:\n    runs-on: ubuntu-latest\n    steps:\n      - uses: actions/checkout@v4\n      - run: pytest tests/test_agent_holdout.py\n",
    "callback_url": "http://agent-box.tailnet.ts.net:9000/ci-done"
  }'
```

When the run finishes, Konro `POST`s `{"run_id": "run_...", "status": "passed"}` to `callback_url`.

## Cancel outdated runs in the same group (opt-in)

When agents or developers push follow-up commits to the same pull request, pass an optional per-repository `group` (such as `"pr-42"`) together with `"cancel_outdated": true` to replace older queued or running runs in that group atomically:

```bash
curl -sS -X POST "$KONRO_URL/api/v1/runs" \
  -H "Authorization: Bearer $KONRO_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "repo": "my-service",
    "ref": "a1b2c3d4",
    "group": "pr-42",
    "cancel_outdated": true
  }'
```

Replaced runs end with status `cancelled`, record `replaced_by_run_id` and `error_message: "Replaced by run_..."`, and still deliver their `callback_url` notification. Both `group` and `cancel_outdated` are also supported by the MCP `trigger_run` tool.

> **Do not use `cancel_outdated` for deployments or release workflows.** Cancelling a running job stops its containers immediately and does **not** roll back side effects it already performed.

## Run only one job

Pass `"job"` with a job ID from the workflow to run just that job (Konro passes it to `act -j`). Jobs it `needs` run too. The MCP `trigger_run` tool and the **Run workflow** form in the UI have the same option.

```bash
curl -sS -X POST "$KONRO_URL/api/v1/runs" \
  -H "Authorization: Bearer $KONRO_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"repo": "my-service", "ref": "a1b2c3d4", "job": "unit-tests"}'
```

A job ID starts with a letter or `_` and uses only letters, digits, `-` and `_` (up to 100 characters); anything else is refused. `act` 0.2.98 runs one job at a time, so only one job can be chosen.

These runs are **partial**: the API, MCP, callback and UI show `"partial": true` and the job, so a pass only means that job passed. A partial pass doesn't clear **Needs you**.

## Rerun only the failed jobs

When a run finished and some of its jobs failed, rerun just those jobs: the **Rerun failed jobs** button on the run page, `POST /api/v1/runs/<run_id>/rerun-failed`, or the MCP `rerun_failed_jobs` tool. Operators and admins can do this, like **Re-run commit**.

```bash
curl -sS -X POST -H "Authorization: Bearer $KONRO_TOKEN" \
  "$KONRO_URL/api/v1/runs/run_0123456789abcdef/rerun-failed"
```

- **One partial run per failed job.** `act` runs one job per `-j`, so each failed job gets its own [run of one job](#run-only-one-job), queued like any other run. The response lists the failed `jobs` and the new `runs`.
- **Jobs it `needs` run again too,** even ones that passed, so their outputs exist. Jobs that were skipped because a job they need failed aren't rerun: use **Re-run commit** for a full result.
- **Same commit and inputs.** Each new run uses the original's exact commit SHA (never the branch's newer commits), workflow, event, private flag, overlay files, replacement workflow and group. A rerun of a pull request run gets the same pull request event, and the same trust: Konro treats it like the run it reruns.
- **Same checks as a new run.** Secrets marked default branch only, Docker inside jobs, RAM and CPU limits, drain mode and the fair queue all apply as they do now, not as they did for the original run. A recent passing result is never reused.
- **Fork pull request runs can't be rerun**: each run needs an admin to approve its commit on the GitHub page. A branch run whose commit is also a fork pull request's (for example after a fast-forward merge) can be: like **Re-run commit**, the rerun fails before its jobs start unless that commit is still the head of one of the repository's branches.
- **Commit statuses:** with [commit statuses](github.md) on, a rerun posts `pending` while it waits and reports under the same pull request context (`act-ci/pr/...`) as the run it reruns, with its job added.
- **All or nothing:** the new runs are queued together, so two clicks at once can't both start reruns.
- **Timed-out runs:** the jobs that were still running when the run timed out count as failed, so they're rerun too.
- **Only workflow jobs are rerun.** When a run failed outside its jobs (act or Konro itself reported an error), there's nothing to rerun: use **Re-run commit**.
- **Links both ways.** Each new run is partial, with `"rerun_of_run_id"` and `"partial_reason": "partial — reruns failed jobs of run run_…"`. Reading the original run (`GET /api/v1/runs/<id>`, MCP `get_run_status`, [`wait_for_run`](#wait-for-a-run-to-finish), the run page) lists its `reruns`.
- **With other features:** a rerun of a scheduled run isn't counted as the schedule's run (it has no `schedule_id`), it builds the [runner image](runners.md#build-the-runner-image-from-the-repository) like the original would, and it keeps its own [artifacts](storage.md#run-artifacts).
- **Errors:** a run that is still queued or running, a run where no job failed (for example it failed before `act` started), more than 20 failed jobs, or failed jobs of this run that are still being rerun are refused with a message saying why.

## Reuse a recent passing result (opt-in)

This is **off by default**. To turn it on for a repository, edit it on the **Repositories** page and set **Reuse a recent passing result (hours, 0 = off)** to a number of hours from 1 to 168.

When it's on, Konro checks each run **after checkout and before `act` starts**, because a branch or tag only becomes a commit then. If an identical run passed within that many hours, the new run doesn't run anything. It ends as `passed` with `"reused": true` and `"reused_from_run_id"` pointing to the original (the callback also includes `reused_from_run_id`). The run page links to the original and has a **Run again** button that always runs.

Everything below must match. It's kept as one keyed hash (HMAC-SHA256 with a key derived from the master key), so secrets, overlays and workflow text are never stored in clear:

- repository and clone URL, commit, workflow path, event and chosen job
- overlay files and the replacement workflow
- the secrets the run really gets, so a run that doesn't get [default branch only secrets](repositories.md#secrets-only-for-the-default-branch) never reuses one that did
- the runner image name and its image ID on the slot's Docker, and the `act` and Konro versions
- RAM and CPU limits, Docker-in-jobs, concurrent jobs, the artifact server setting and the timeout
- the privacy setting: private runs only reuse private runs, and standard runs only standard ones
- the [job firewall](security.md#what-jobs-can-reach-on-the-network) and the private networks the run may reach
- what the run may do with the [dependency cache](storage.md#dependency-cache): off, read only, or which entries it saves to
- for GitHub pull request runs, the pull request's number, branches and head repository

**Never for fork pull requests.** Approved fork runs always run, and their results are never reused by other runs.

Only runs that really ran and passed are reused, never a reused result. If the runner image isn't on the slot yet, or `act --version` can't be read, the run just runs.

**Never for deployments.** A run always runs if its event is `deployment`, `deployment_status` or `release`, if a workflow it uses has an `environment:` key, or if a workflow's file name or `name:` mentions deploy, release or publish. Konro can't spot every deployment, so pass `"reuse": false` (API and MCP) for anything else that changes the outside world, or leave reuse off for that repository.

> **The same commit doesn't always give the same result.** Actions referenced by tag, such as `actions/checkout@v4`, can change without your commit changing, and so can other container images a workflow uses (`container:`, `services:`, `docker://` steps), downloaded packages and any outside service a workflow calls. Reuse assumes none of this changed. Pin actions to a commit SHA, or leave reuse off when that matters.

## Cancel outdated branch runs by default

Turn on **Cancel outdated branch runs** for a repository on the **Repositories** page (off by default). Then, without the request asking:

- A run on a branch gets the branch name as its `group` (a branch name that isn't a valid group name, such as `feat+x` or one over 128 characters, gets a cleaned-up name plus a short hash), and replaces older queued or running runs of the **same branch, workflow and event**. Runs of other workflows, branches and repositories are left alone.
- Runs with overlay files or a replacement workflow never replace other runs and are never replaced, and a private run and a public run never replace each other (this also applies to a request with its own `group`).
- An identical request (same repository, ref, workflow, event, group, `private`, `callback_url` and limits, with no overlay or replacement workflow) **merges** into the run already waiting in the queue: the response is that run, with `"merged_into_existing": true`. Queued runs fetch the branch when they start, so they test the newest commit either way.
- Runs on `HEAD`, `main`, `master`, the repository's **Default branch** setting, tags and commit SHAs are **never cancelled**, because they may deploy. Konro can't tell a tag from a branch by its name alone, so it treats `refs/tags/...`, `refs/pull/...`, names that look like versions (`v1.2`, `2.0.1`) and hex commit SHAs as "not a branch". Write a branch as `refs/heads/NAME` to make it clear.
- A request with its own `group` cancels older runs in that group, except runs on the refs above.
- [GitHub pull request runs](github.md) use the group `pr-<number>`. Only a newer commit of the same pull request replaces them: a branch called `pr-7`, or a request that uses that group, never cancels a pull request run or merges into one, and a pull request run never cancels them.

A request can still choose: send `"cancel_outdated": false` or `"group": ""` to turn all of this off for one run, its own `group`, or `"cancel_outdated": true` to cancel as before. `GET /api/v1/repos` and the MCP `list_repos` tool show `cancel_outdated_branches` and `default_branch` for each repository.

## Poll status, fetch logs, or cancel

```bash
# Run status
curl -sS -H "Authorization: Bearer $KONRO_TOKEN" \
  "$KONRO_URL/api/v1/runs/run_0123456789abcdef"

# Structured job/step logs
curl -sS -H "Authorization: Bearer $KONRO_TOKEN" \
  "$KONRO_URL/api/v1/runs/run_0123456789abcdef/logs"

# Failed tests only: a small summary instead of the full logs
curl -sS -H "Authorization: Bearer $KONRO_TOKEN" \
  "$KONRO_URL/api/v1/runs/run_0123456789abcdef/failures"

# Cancel a queued or running job
curl -sS -X POST -H "Authorization: Bearer $KONRO_TOKEN" \
  "$KONRO_URL/api/v1/runs/run_0123456789abcdef/cancel"

# Kept artifacts (see "Run artifacts"), then download one file by its id
curl -sS -H "Authorization: Bearer $KONRO_TOKEN" \
  "$KONRO_URL/api/v1/runs/run_0123456789abcdef/artifacts"
curl -sS -OJ -H "Authorization: Bearer $KONRO_TOKEN" \
  "$KONRO_URL/api/v1/runs/run_0123456789abcdef/artifacts/12"
```

Each step keeps up to 2 MiB of log text. Konro stores it in small pieces, so saving new output takes the same time however long the log is. Upgrading from 0.2.1 or older moves existing logs into this format once: see [the upgrade notes](vps.md#before-you-update).

## Where time and RAM go

Each step in the logs has `duration_seconds` (empty while it runs; `act` reports whole seconds). In a run's `resources`, `sampled_peak_ram_bytes` is the most RAM the run's containers used at once, as `docker stats` shows it (without page cache the kernel can free). It's sampled every `KONRO_METRICS_SAMPLE_INTERVAL_SECONDS` (default 2), so very short spikes can be missed. When `measurement_source` is `cgroup_v2`, `peak_ram_bytes` is the cgroup's peak, which also counts page cache, so it's usually higher than the RAM the run needs. Single-run details also list `containers`, each with its sampled peak RAM and CPU. The [run page](runs.md#follow-a-run-live) shows the same figures.

## Wait for a run to finish

Instead of asking for a run's status again and again, wait for it in one call. It returns when the run finishes or after `timeout_seconds` (default 45, at most `KONRO_RUN_WAIT_MAX_SECONDS`, 300 unless changed; larger values are lowered). Any token that can read the run can wait for it. Over MCP, use the `wait_for_run` tool with `run_id` and `timeout_seconds`.

```bash
curl -sS -H "Authorization: Bearer $KONRO_TOKEN" \
  "$KONRO_URL/api/v1/runs/run_0123456789abcdef/wait?timeout_seconds=45"
```

The answer is short: `status`, `finished`, `conclusion` (the final status, once finished), `exit_code`, `error_message`, `duration_seconds`, `failed_jobs` (each with its first failed steps, up to 20 steps; hidden from viewer tokens on private runs, like the logs), and how the wait ended:

- `timed_out: true`: the time limit passed first. Call again to keep waiting.
- `wait_ended`: `finished`, `timeout`, or one of these, which return the current status without waiting: `too_many_waiters` (more than `KONRO_RUN_WAIT_MAX_WAITERS` calls, or 10 for one token, are waiting), `draining` (the run is queued and [drain mode](queue.md#drain-before-a-restart) is on, so it won't start yet), or `shutting_down`.

For a [partial run](#run-only-one-job), such as a [rerun of failed jobs](#rerun-only-the-failed-jobs), the answer also has `partial: true`, the `job`, and `rerun_of_run_id`, and its `hint` says a pass covers only that job. For a run whose failed jobs were rerun, `reruns` lists the new runs to wait for. A run that is replaced or cancelled, also by a newer pull request commit, ends the wait at once.

A JSON-RPC batch to `/mcp` can hold at most one `wait_for_run` call (and at most 100 calls), so one request never waits longer than the maximum; a `wait_for_run` sent as a notification (without an `id`) doesn't wait.

Many MCP clients and HTTP proxies stop a request after 60 to 120 seconds, so keep `timeout_seconds` below your client's limit and call again if needed. Waiting callers use no thread and don't load the database; Konro wakes them when a run ends, and checks each run again every 5 seconds in case it ended some other way. Turning on drain mode releases callers waiting for queued runs, and stopping Konro releases all of them, at once.

## Failed tests summary

`GET /api/v1/runs/{run_id}/failures`, the MCP tool `get_run_failures` and the run page list a failed run's failing tests: job, step, test name, file and line when known, and a short error. Konro reads them from the step logs, so the test output has to be in the log:

- `go test -json` lines (for example `go test -json ./...`), and plain `go test` output.
- JUnit XML printed to the log (for example `cat junit.xml` in a step with `if: always()`).
- Playwright's JSON report printed to the log (`npx playwright test --reporter=json`), and the failures Playwright's `list` and `line` reporters print.
- pytest's short summary (`FAILED tests/test_a.py::test_x - ...`), Jest, Vitest and `cargo test` failure output.

When the run's [artifacts are kept](storage.md#run-artifacts), JUnit XML, Playwright JSON and `go test -json` report files it uploaded are read too, also inside upload-artifact v4 zips (at most 20 reports of 16 MB each per run; a file that can't be read is skipped). A failed step with no recognised tests gets the last 30 lines of its log instead. The summary lists at most 50 tests, with errors cut to 600 characters, and is worked out when you ask for it, so it doesn't slow runs down. Once a run has finished, its summary is kept in memory and reused until its logs, kept artifacts or secrets change. Working one out takes at most about 3 seconds: if the logs and reports need longer, the summary has what was found so far, with `"incomplete": true` and `"truncated": true`. Zips whose list of files is longer than 1 MB aren't opened, and only stored or deflated files in a zip are read (upload-artifact's default), at most 64 MB in all per run. It follows the same rules as the logs: viewers can't read it for private runs, and secrets are masked. XML with a DTD is ignored.

For server operations, see [resource limits](queue.md#ram-and-cpu-limits), [schedules](queue.md#scheduled-runs), and [drain mode](queue.md#drain-before-a-restart).
