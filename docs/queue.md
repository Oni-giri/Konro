[Konro](../README.md) / [Documentation](README.md)

# Queue and resources

- [Sharing the queue fairly](#sharing-the-queue-fairly)
- [Rented machines](#rented-machines)
- [Scheduled runs](#scheduled-runs)
- [RAM and CPU limits](#ram-and-cpu-limits)
- [Parallel jobs](#parallel-jobs)
- [Impact page](#impact-page)
- [Drain before a restart](#drain-before-a-restart)

## Sharing the queue fairly

By default, queued runs start oldest first. Two optional settings share the queue between agents and repositories. Without them, the queue works as before.

| Setting | Where | Default | Effect |
| --- | --- | --- | --- |
| **Max active runs** | Each repository (**Repositories** page) and each operator token (**API tokens** page) | blank (no limit) | Most runs of that repository, or started with that token, that run at the same time. Other runs wait and runs from others go first. |
| **Queue priority** | Each repository and each operator token | `0` | A whole number from -10 to 10. A run's priority is its repository's plus its token's. Each point lets a run go ahead of runs queued up to 10 minutes earlier. |

- Priority is a head start, not a strict order, so low priority runs still reach the front. A large run that has waited `KONRO_MAX_SKIP_WAIT_SECONDS` still gets space saved for it, as before.
- Only runs that are running count toward a limit, so cancelled runs, slots waiting for a failed cleanup, and runs failed by a restart never use it up. Runs started from the admin UI have no token, so only their repository's limit applies.
- Queued runs show why they wait in `wait_reason`, for example "Waiting for this repository's limit of 2 active runs". Reasons never name other runs that a viewer may not see.
- `GET /api/v1/repos` and the MCP `list_repos` tool show each repository's `max_active_runs` and `queue_priority`. Change them on the **Repositories** page.

## Rented machines

When local slots are busy or the local resource budget or Docker lock blocks a run, a run that has waited two minutes can use a disposable Daytona sandbox. This helps several pull requests run at once. The jobs of a single run stay together.

1. Give the server a Daytona project key with sandbox read, write and delete permissions. For automatic image pulls it also needs image read and write permissions. Supply it as `KONRO_OVERFLOW_API_KEY`, set `KONRO_OVERFLOW_PROVIDER=daytona` and restart Konro. Review the [machine size, wait and spending limits](configuration.md#environment-variables) first.
2. On **Repositories**, edit a trusted repository and enable **Allow runs on rented machines**. The provider receives its checkout, including Git history fetched for the run, workflow inputs and regular workflow secrets. The clone credential and provider key stay on Konro.
3. Check the slot, machine ID and elapsed machine minutes on the run page. For a test, start two runs with one local slot. The second can use a rented machine once it has waited long enough.

To use a sandbox-only key, register a trusted `docker:27-dind` image in your Daytona project and set `KONRO_OVERFLOW_IMAGE` to its Daytona ID or name. Use the same architecture as the Konro server. The image must support Docker and root access, and will receive the checkout and selected workflow secrets. Konro leaves registered images in place.

Konro checks out the commit locally and checks which secrets it can receive. Fork pull requests, runs that get default-branch-only secrets, repositories with private network exceptions or custom runner builds, and runs too large for the machine stay local. Server-wide private network exceptions keep all runs local. Repository and token concurrency limits apply across machines.

Choose a workflow runner image the rented machine can pull. Images loaded by hand into a local slot are unavailable on a fresh machine.

Use a static Linux `act` binary for the server’s architecture, as in the Konro image. Each machine runs the server's copy of `act` with its own Docker daemon. Remote jobs do not use the server's firewall, cache or previous results. When the artifact server is enabled, jobs can exchange artifacts on the rented machine during a run. Konro discards the files with the machine. Leave overflow disabled for repositories that need retained artifacts such as test traces.

Konro reserves the run timeout plus three minutes for setup and cleanup before claiming a run. It releases unused time after deletion. Machine minutes are measured from the sandbox request to confirmed deletion, including startup and cleanup. An unsuccessful setup can also use machine minutes. If there is too little time left, runs wait for a local slot. The limit covers machine time, and provider storage and other charges may still apply. Use a provider budget for a currency limit.

The run page shows pending cleanup even after a local retry. If the provider never returned a machine ID, the page shows an unconfirmed request while Konro checks for a machine. After the run ends, the open page checks for updates every 15 seconds until Konro resolves the request or confirms cleanup.

If setup fails, the run returns to the local queue. Konro normally keeps the checked-out commit even if the branch moves. When a branch run needs protected secrets or its commit came from a fork and was fast-forwarded onto the branch, Konro checks the current branch head again on the local slot. Signed push events and reruns of failed jobs still require the exact commit.

A lost connection after execution starts fails the run so it cannot silently repeat side effects. Konro asks Daytona to delete the machine after each run and sets an automatic lifetime when creating it. At startup and every ten minutes it looks for orphaned machines with this installation's label. Anonymous Docker images expire after ten idle minutes.

Konro keeps the machine ownership label in `overflow.id` in its data directory.
Database backups omit this file so a restore on another server cannot delete the
original server's machines. If you copy the entire data directory to a second
installation, omit `overflow.id` from the copy.

## Scheduled runs

Admins can start runs at set times, for example a nightly run of `main`. Click **Schedules** next to a repository on the **Repositories** page, then enter:

- **Cron (UTC):** a standard 5-field cron expression, always in **UTC**: minute, hour, day of month, month, day of week. For example `0 3 * * *` is 03:00 UTC every day, `30 1 * * 1-5` is 01:30 UTC Monday to Friday and `0 */6 * * *` is every 6 hours. Lists (`1,15`), ranges (`1-5`), steps (`*/20`), names (`MON`, `JAN`) and `@hourly`, `@daily`, `@weekly`, `@monthly` and `@yearly` work. When both day fields are set, a day matches if either one does, as in classic cron.
- **Ref** (branch, tag or commit), and optionally a **Workflow file** and **Event** (blank uses the same event as a run from the **Runs** page).

Then click **Add schedule**.

Runs must be at least 10 minutes apart, and a repository can have up to 20 schedules. Invalid expressions are refused with the reason. You can change a schedule, turn it off (**Start runs on this schedule**) or remove it on the same page, and removing a repository removes its schedules.

- A scheduled run starts like a run from the Runs page: the fair queue, limits, default branch only secrets, outdated-run rules and the Docker-in-jobs setting all apply. It shows `schedule #N` as who triggered it, and its `schedule_id` in the API. It never [reuses an earlier result](api.md#reuse-a-recent-passing-result-opt-in). If an identical run is already queued, the schedule joins it instead of queuing another.
- If the schedule's previous run is still queued or running, that time is skipped, so runs never pile up. The page shows why.
- Next and last run times are saved in the database, so schedules survive restarts. If Konro was off when a schedule was due, it starts **one** run when it's back, however many times were missed.
- [Drain mode](#drain-before-a-restart) holds schedules: no runs are queued while draining. A schedule that came due starts one run when draining ends or after the restart.
- Konro checks schedules every 30 seconds, so a run can start up to 30 seconds after its time. Schedules only run when the worker is on (`KONRO_ENABLE_WORKER`, on by default).

Changing schedules is admin only, on the web UI: API tokens can't do admin actions. Operator tokens can list them with `GET /api/v1/schedules` (optional `?repo=name`) or the MCP `list_schedules` tool.

## RAM and CPU limits

Each run gets a RAM limit and a CPU limit. Konro uses the first one that is set, in this order:

1. **Request:** `ram_mb` and `cpus` given when the run is started with the API or MCP. The **Run workflow** form on the Runs page doesn't set them.
2. **Workflow:** the limit saved for the workflow file the run names, such as `.github/workflows/ci.yml`. It doesn't apply to runs that name no workflow or use a replacement workflow.
3. **Repository:** the repository's default limit.
4. **Server default:** `KONRO_DEFAULT_RUN_RAM_MB` and `KONRO_DEFAULT_RUN_CPUS`.

RAM and CPU are chosen separately, so a workflow can set only RAM and still use the repository's CPU limit. The run page shows where each limit came from.

Limits are only enforced when the server has a budget (`KONRO_RAM_BUDGET_MB` and `KONRO_CPU_BUDGET`). No limit can be higher than the budget, and Konro says so when you try to save one that is. Without a budget, limits are saved and shown but not enforced.

To set them, open **Repositories** and click **Limits** next to a repository. Blank values clear a limit. Saving other repository settings never changes its limits.

[Set your server URL and token](api.md) before trying the API examples. Over the API, `operator` tokens can set limits and `viewer` tokens can read them. Each call replaces both values; a missing or `null` value clears it. Clearing both values of a workflow makes it use the repository's defaults again:

```bash
# Read a repository's limits, its workflow limits and the server budget
curl -sS -H "Authorization: Bearer $KONRO_TOKEN" "$KONRO_URL/api/v1/repos/my-service/limits"

# Repository default: 4 GB RAM, 2 CPUs
curl -sS -X PUT "$KONRO_URL/api/v1/repos/my-service/limits" \
  -H "Authorization: Bearer $KONRO_TOKEN" -H "Content-Type: application/json" \
  -d '{"ram_mb": 4096, "cpus": 2}'

# One workflow: 6 GB RAM, CPU from the repository default
curl -sS -X PUT "$KONRO_URL/api/v1/repos/my-service/limits" \
  -H "Authorization: Bearer $KONRO_TOKEN" -H "Content-Type: application/json" \
  -d '{"workflow": ".github/workflows/e2e.yml", "ram_mb": 6144}'
```

The MCP tools `get_resource_limits` and `set_resource_limits` do the same.

### Suggested RAM limits

The **Limits** page also suggests a RAM limit once a workflow has at least 10 comparable runs: the highest whole-run RAM peak plus 30%. Comparable runs have the same repository, workflow and event, passed or failed, had no overlay or replacement workflow, and ran every job (runs of only one job don't count). Only peaks measured by cgroup v2 count, never sampled ones, so suggestions need a RAM and CPU budget. A run that ran out of memory isn't used: it only shows that its limit was too low, and the page warns when that limit was as high as the suggestion.

Nothing is applied automatically. Click **Use** to save a suggestion as the workflow's RAM limit (or as the repository default for runs that named no workflow). The CPU limit stays as it is.

## Parallel jobs

`KONRO_CONCURRENT_JOBS` sets how many jobs of one run `act` starts at the same time (its `--concurrent-jobs` option). It applies to every run on the server. The default, `1`, runs a run's jobs one after another. Jobs that wait for others with `needs` still wait, and each matrix entry is a separate job.

**RAM cost:** every job that runs at the same time has its own job container, plus any service containers and anything it starts, such as browsers or test workers. Peak RAM grows roughly with the number of jobs that overlap: with `2`, plan for about the sum of the two heaviest jobs that can run together. CPU is shared too. All of this stays inside the run's RAM and CPU limit when the server has a budget, so a run that fitted before can run out of memory. Without a budget, it uses the server's RAM directly.

**Measure before raising it:**

1. Run the workflow a few times with the current value. On each run page, note the duration and the **peak RAM**. Peaks are only exact (cgroup v2) when the server has a RAM and CPU budget; without one, they are sampled and can miss short spikes.
2. Compare the peak with the run's RAM limit (shown on the run page) and, without a budget, with the server's free RAM (for example `free -m` on the server).
3. Raise the value by one only if about twice the heaviest job still fits with some room to spare. If not, raise the run's RAM limit first (see [RAM and CPU limits](#ram-and-cpu-limits)), or leave it.
4. Set the new value and restart Konro (on a server, see [Change a setting](vps.md#change-a-setting)), run the same workflow again, and compare the duration and peak RAM. Keep the new value only if runs are faster and no run ran out of memory. Otherwise go back.

## Impact page

**Impact** shows, for the last 7, 30, 90 or 365 days:

- how long runs waited before starting (average, median, 95th percentile and longest),
- time at full capacity (every slot busy) and time with runs waiting in the queue,
- how many runs were replaced by a newer run (`cancel_outdated`),
- how many runs [reused a recent passing result](api.md#reuse-a-recent-passing-result-opt-in) instead of running,
- an **estimated GitHub cost avoided**.

The estimate is off until you set **GitHub rate (US dollars per minute)**, such as the price of the GitHub-hosted runner you would otherwise use, tick the **Repositories to count** and click **Save settings**. Konro can't tell which repositories are private, and GitHub doesn't charge for public ones. Only completed work counts: jobs of runs that passed or failed, where every step finished, each rounded up to a full minute. Konro's own clone and cleanup steps, and cancelled, timed-out and replaced runs, don't count. GitHub's included minutes and your server's costs aren't subtracted, and jobs may take a different time on GitHub. The page lists these assumptions.

## Drain before a restart

Restarting Konro fails every active run. To update without failing any, turn on **drain mode** first: no new runs start, active runs finish, and queued runs stay queued.

- **UI:** click **Drain** on the **Runs** page. The **Draining** card shows how many runs are still active, then **Safe to restart**. **Stop draining** turns it off.
- **API:** `POST /api/v1/queue/drain` with `{"draining": true}` (operator tokens), and `GET /api/v1/queue` to see `active_runs`, `queued_runs` and `safe_to_restart` (any token).
- **MCP:** `set_drain_mode` and `get_queue_status`.
- **Signal:** `SIGUSR1` turns drain mode on and `SIGUSR2` turns it off, for example `docker compose kill -s SIGUSR1 web`, with the `-p` and `-f` options you start Konro with.

```bash
curl -sS -X POST "$KONRO_URL/api/v1/queue/drain" \
  -H "Authorization: Bearer $KONRO_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"draining": true}'

# Wait until "safe_to_restart" is true, then restart or update Konro
curl -sS -H "Authorization: Bearer $KONRO_TOKEN" "$KONRO_URL/api/v1/queue"
```

While draining, queued runs show the `wait_reason` "Konro is draining". New runs can still be queued, including [GitHub pull request runs](github.md) found by checks or webhooks; they start once draining ends. Drain mode is **not kept across a restart**: after the restart, queued runs start as normal, so a forgotten drain can't leave the queue stopped. Turning drain mode off also lets the queue continue.
