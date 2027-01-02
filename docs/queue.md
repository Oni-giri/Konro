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

Konro tries local slots first. If they are busy or the local resource budget or Docker lock blocks an eligible run, Konro can request a rented machine immediately. All jobs of one run stay together on the same machine.

`KONRO_OVERFLOW_AFTER_SECONDS` sets the minimum time a run must spend in the queue before Konro considers any configured provider. The default for new installations is `0`, including for paid providers. Upgrades use the [saved installation default](installation-defaults.md). Set it to `120` to give local slots two minutes to free up. Machine provisioning and checkout transfer still take time.

### Single provider and ordered profiles

1. **Single provider.** Set `KONRO_OVERFLOW_PROVIDER` to `instabox` or `daytona` and inject its key as `KONRO_OVERFLOW_API_KEY`. The provider name becomes the stable profile ID. See [Configuration](configuration.md#overflow-provider-profiles) for machine sizes and pricing.
2. **Multiple ordered profiles.** Set `KONRO_OVERFLOW_PROVIDERS` to an ordered JSON array of named profiles and supply their keys separately in `KONRO_OVERFLOW_API_KEYS`, plus optional server-wide `KONRO_OVERFLOW_MAX_MACHINES`, `KONRO_OVERFLOW_MAX_HOURS`, `KONRO_OVERFLOW_MAX_USD`, and `KONRO_OVERFLOW_AFTER_SECONDS`. For example, you can cap a preferred profile at `$20.00` (`$0.40/h` and `$0.02/start`), a backup profile at `$50.00` (`$0.80/h`), and the server combined at `$60.00`. See [Overflow provider profiles](configuration.md#overflow-provider-profiles) for the full JSON schema and non-secret example.
3. **Repository opt-in and profile allowlists.** On **Repositories**, edit each trusted repository and enable **Allow runs on rented machines**. In multi-profile mode, each profile's `repos` list must also allow that repository (by exact repository name or `["*"]` for all opted-in repositories). Adding a backup profile never expands an existing repository opt-in silently. Use `[]` to stop new assignments to a profile while keeping cleanup active.

For Daytona, give the server a project key with sandbox read, write, and delete permissions. Automatic pulls of `docker:27-dind` also require image read and write permissions. To use a sandbox-only key, register a trusted `docker:27-dind` image in your Daytona project matching the Konro server's CPU architecture and set `KONRO_OVERFLOW_IMAGE` (or the profile's `image` field) to its ID or name. Konro never requests Daytona billing or spending API permissions and leaves registered images in place.

The provider receives the run's checkout (including fetched Git history), workflow inputs, and regular workflow secrets. Clone credentials and provider keys stay on Konro.

### InstaBox limits and cleanup

[InstaBox Free](configuration.md#instabox-free) allows one machine across all states, including paused and stopped machines. Konro skips a workspace that already has a machine, uses a paid plan or still requires a card. It never resumes or replaces a user's machine. Use one profile per workspace. Konro serializes the availability check and create request across InstaBox profiles so two keys for the same workspace cannot race for the slot.

**Paid fallback is optional.** A busy slot, a rejected key, a failed availability check (including a timeout or malformed response), or a definite refusal to start can all send the job to a later allowed profile. To avoid charges, configure only InstaBox or leave the repository out of every paid profile's `repos` list. The run then waits for a local slot. An uncertain create response keeps its reservation for reconciliation and prevents a second remote start.

Each run gets a fresh Linux x86-64 machine. Konro requests a deletion deadline at creation, checks Docker and the machine's identity, disables the Vault and requests no workspace Secrets. It transfers the checkout and selected job inputs, runs `act`, streams logs and deletes the machine. Cleanup checks the installation and run labels, the generated name and the exact machine ID. The [Free plan's quotas](https://instabox.sh/docs/account/limits) still apply. New starts may be refused, idle machines can pause, and the initial two-hour runtime can extend to eight hours with use. Choose short jobs and runner images that support Linux amd64.

For repositories with **Allow Docker inside workflow jobs** enabled, Konro adds the guest Docker socket's group to the configured runner when needed. This lets a non-root runner use Docker. If a job defines its own `container:`, `act` uses that container's options and the extra group does not apply.

The Konro server image includes the matching `act` binary for InstaBox. For a manual ARM64 installation, also install the pinned `act_Linux_x86_64.tar.gz` release at `/usr/local/share/konro/act-linux-amd64.tar.gz` after verifying its checksum against the Dockerfile. Konro skips InstaBox if that archive is missing.

### Trust checks and scheduling order

Konro always tries local slots first. Once a queued run has waited long enough, Konro inspects allowed profiles in configured priority order and skips profiles that are paused, full, undersized for the run's resolved CPU or RAM limits, or unable to fit the run's time or USD reservation. Repository and token concurrency limits, queue priority, and cancellation apply across local and rented machines.

If no profile fits, the run stays queued for a local slot and is never failed for lack of budget. A smaller or cheaper eligible run can still start on a provider when a larger run cannot fit. Signed-in admins see the overflow queue reason on the run page with a section link to **Overflow rental budgets** on **Impact** (`/impact#overflow-budgets`) whenever an overflow block applies, while bearer-token API clients do not receive internal overflow budget details.

Fork pull requests, runs that receive default-branch-only secrets, repositories with private network exceptions or custom runner builds, server-wide private network exceptions, runs whose resolved limits exceed a profile's size, and revoked opt-ins stay local. Konro rechecks repository opt-in, profile allowlist, and resource fit before transferring the checkout.

Choose a workflow runner image the rented machine can pull. Images loaded manually into a local slot are unavailable on a fresh machine. Use a static Linux `act` binary for the server's architecture, as in the Konro image. Remote jobs run with their own Docker daemon and do not use the server's firewall, dependency cache, or previous results. When the artifact server is enabled, jobs can exchange artifacts on the rented machine during a run. Only declared uploads from successful jobs with [dependency scheduling enabled](parallel-groups.md#transfer-a-build) return to Konro. All other remote artifacts disappear with the machine. Leave overflow off for repositories that require retained files from failed jobs such as test traces.

### Reservations, pricing examples, and settlement

In the same SQLite write transaction that claims the run and its slot, Konro checks active machines and both monthly budgets (machine hours and estimated USD) for the selected profile and the server. Each lease reserves the run timeout plus three minutes (`120` s setup allowance and `60` s cleanup grace) and freezes the profile ID, hourly rate, and start charge at admission.

All monetary calculations use exact decimals and integer microdollars (`1 USD = 1,000,000` microdollars). Each lease's estimated time charge rounds up to the next microdollar per UTC calendar month, and the optional fixed start charge counts once in the UTC month the provider request began. Reservations span every affected UTC calendar month, including the portion of a job that extends into the next month.

- **Single-month example.** A `720` s run timeout plus `180` s setup and cleanup allowance reserves `900` s (15 minutes). At a fictional rate of `$0.40/h` plus `$0.02/start`, the reservation is `$0.10` time plus `$0.02` start for `$0.12` total. It fits a `$0.12` cap exactly and is blocked at `$0.119999`. If deletion is confirmed after `180` s (3 minutes), settlement retains `$0.02` time plus `$0.02` start (`$0.04` and `180` s) and releases the unused `$0.08` and `720` s once.
- **UTC month boundary example.** The same `900` s quote starting at `23:55 UTC` on December 31 reserves `300` s plus the `$0.02` start charge in December (`$0.033334 + $0.02 = $0.053334`) and `600` s in January (`$0.066667`). Konro blocks admission if either month cannot fit. Crossing midnight UTC keeps the live hold intact in both months without resetting or double-counting it.

Immediately before the billable create call, Konro acquires the SQLite write lock, samples the current UTC wall clock and remaining deadline, and revalidates policy, frozen rates, and capacity in one transaction. If the provider definitely refuses creation without creating a machine, or pre-request revalidation fails because the profile is paused or full, Konro releases the hold to zero, skips any number of ineligible, paused, full, undersized, or unaffordable later profiles locally, and can atomically reassign the lease to at most one backup profile per run (the initially claimed profile plus at most one backup attempt). After a second definitive refusal or any uncertain request, Konro stops trying overflow providers for that run, releases any definitively refused hold to zero, retains any uncertain hold until reconciled, and returns the run to the local queue.

An uncertain allocation (such as a timed-out or lost create response) or a boot failure keeps its hold active and never triggers a second rental or replays a possibly started workflow. Confirmed deletion settles usage once from the actual provider request time through confirmed deletion, including boot failures and cleanup. Unrequested leases release to zero. Whenever a complete cleanup listing observes a matching machine alive, Konro records its machine ID and latest observation time durably so active capacity stays held and a later disappearance after a failed deletion never settles earlier than the last confirmed observation. If an unconfirmed provider request is absent from a complete cleanup listing after the setup grace period, Konro marks and settles it by absence as an estimate, whether or not its machine ID was already known. If a later complete listing for the same profile and run observes a matching machine (either attaching a previously unidentified machine or matching the recorded machine ID), Konro reopens that inferred settlement, restores its active capacity and pending hold while live, and replaces the estimate once through confirmed deletion at the lease's frozen rates. Confirmed deletions, refused leases, and unmarked historical settlements stay closed even if a stale listing appears later. If a machine runs past its initial reservation, the live hold and final settled totals reflect the overrun and block further reservations once a cap is reached.

Dollar figures are local estimates of reservations and confirmed deletions made by this Konro server at operator-supplied whole-machine rates and remain subject to the provider's listing lag. Actual provider bills can include minimum charges, plan fees, storage, network egress, credits, other clients, or time after a failed deletion. Keep native provider spending limits enabled as a second safeguard.

If setup fails before execution starts, the run returns to the local queue. Konro normally keeps the checked-out commit even if the branch moves, except when a branch run needs protected secrets or its commit came from a fork and was fast-forwarded onto the branch, in which case Konro checks the current branch head again on the local slot. Signed push events and reruns of failed jobs still require the exact commit. A lost connection after execution starts fails the run so it cannot silently repeat side effects.

### Budgets, pauses, and run visibility

When overflow is configured, the **Impact** page adds an **Overflow rental budgets** card tracked by UTC calendar month (independent of the historical Impact window) with the next UTC reset timestamp. Machine hours and estimated USD are shown separately for the server and for each profile in priority order, including configured caps, settled usage, held amounts (with open provider request counts), remaining allowance, and a rounded month-end USD estimate (`~$...` or `<$0.01`, while rates, caps, charges, holds, and remainders keep exact microdollar precision). When unpriced leases exist in the current UTC month, dollar headlines and settled or held subtotals distinguish `Unknown` and priced-only amounts (`At least $... priced`) and state the excluded unpriced hours.

Status badges combine text labels and distinct shapes (`Within limits`, `Under 50%`, `50% warning`, `80% warning`, `100% cap reached`, `Zero cap`, `No cap`, `No price`, `Blocked (unpriced usage)`, `Hours too low`, `USD too low`, `No allowed repos`, `Paused`, and `Active hold`) so states do not rely on colour. `Within limits` checks machine, hour, USD, and pause limits only, while repository opt-in, fork rules, protected secrets, private network rules, and run size can still keep a run local. Machine slot readouts show unused capacity under each configured machine cap rather than affordable slots. Availability on **Impact** and slot status checks whether a minimum reservation fits across all affected UTC months, excluding paused or drained (`repos` set to `[]`) providers and allocating shared limits in priority order while leaving running jobs and cleanup active.

Signed-in admins can persistently pause or resume all overflow (**Pause all overflow** / **Resume all overflow**) or any single profile (**Pause** / **Resume**) on **Impact** with normal admin authentication and CSRF protection. Pause state survives restarts and database backup or restore, stops new reservations in that scope while leaving running jobs and orphan cleanup active, and never bypasses configured machine, hour, or USD caps when resumed. To change profiles, rates, or caps, update the server environment and restart Konro.

On the run page, runs with an overflow lease show the chosen provider ID, machine ID, machine time or held time, and estimated charge or held amount. Pending cleanup or an unconfirmed provider request stays visible even after a local fallback, and the open page refreshes every 15 seconds after the run ends until Konro resolves the request or confirms deletion. When Konro settles a lease because the machine was missing from a complete provider listing rather than confirmed deleted, the run page labels the charge as an estimate that may change if the machine appears later, avoids confirmed-release wording, and checks again every 30 seconds for up to 30 minutes after the run ends while the tab is open (revisiting the page always loads the latest state).

### Upgrades, stable IDs, cleanup, and profile lifecycle

Upgrading an existing database preserves open and finished leases and attributes legacy single-provider usage to profile ID `daytona`. Historical leases never reprice when configured rates change, and their time and cost remain in global totals even after a run or repository is deleted or a profile is removed from configuration. Usage from profiles removed during the current UTC month remains visible on **Impact** under **Removed profiles in this UTC month**.

Leases recorded without an hourly rate stay visible as unpriced (unknown cost). Turning on a monthly USD cap (`KONRO_OVERFLOW_MAX_USD` or a profile's `max_usd`) fails closed for any UTC month that already contains unpriced billable usage in that scope until the next UTC month starts.

Konro stores this installation's random ownership ID in `overflow.id` inside the data directory (omitted from database backups so a restore elsewhere cannot reap the original server's machines, and you should also omit `overflow.id` when copying a data directory). Machine labels scope ownership to both the installation and the profile (`daytona` keeps the legacy installation label while every other profile ID derives a distinct per-profile hash), so two keys pointing at the same provider project never reap each other's machines. At startup and every ten minutes, Konro sweeps orphaned machines for every configured profile, including paused profiles. If a cleanup database write fails repeatedly, retries back off exponentially up to the ten-minute interval while new urgent cleanup requests still wake cleanup promptly. Anonymous Docker images on Daytona expire after ten idle minutes.

- **Keep profile IDs stable.** Keep the original provider name (`daytona` or `instabox`) as the ID if you move a single-provider setup into `KONRO_OVERFLOW_PROVIDERS` and want continuity with existing leases and cleanup labels. Never reuse an old profile ID for a different provider account or project.
- **Drain a profile safely.** Pause the profile on **Impact** (or set its `repos` to `[]` or a cap to `0` and restart) so it takes no new runs while active machines finish and cleanup sweeps keep running. Wait until **Active machines** and open holds reach `0`.
- **Rotate a key in the same project.** Update the profile's key in `KONRO_OVERFLOW_API_KEY` or `KONRO_OVERFLOW_API_KEYS` and restart Konro (drain first to avoid interrupting running jobs). Because the profile ID and project stay the same, orphan cleanup continues seamlessly.
- **Retire a profile or change projects.** Keep the old profile entry (paused or with `repos` set to `[]`) and the original project's key configured until all active machines and pending cleanups for that profile are confirmed deleted. Only then remove the old profile and key, or add a new profile ID for the new account or project. If Konro starts with an unresolved open billable lease for an unconfigured profile, it logs a startup warning naming that profile ID and keeps the hold active without reassigning it or interrupting cleanup on configured profiles. To recover safely, restore the original profile ID with a matching API key for the same provider project and `repos` set to `[]`, let cleanup confirm deletion, and then remove the profile once active machines and open holds reach `0`.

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

For an ordinary run, `KONRO_CONCURRENT_JOBS` controls concurrent job pipelines **inside one slot** through `act --concurrent-jobs`. Its default is `1`. A matrix has its own concurrency control. Multiple entries may overlap even at `1`. Use `strategy.max-parallel: 1` to serialize them. Jobs with `needs` still wait for their prerequisites.

To distribute independent jobs or explicitly chosen test groups across slots, see [Parallel test groups](parallel-groups.md). This requires an administrator to enable a specific workflow. Each group gets its own reservation. A workflow cannot turn on rentals or raise its administrator's limit.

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

When overflow providers are configured, **Impact** also shows the **Overflow rental budgets** card for the current UTC calendar month, with separate machine-hour and estimated USD meters and pause or resume controls for the server and each provider. See [Rented machines](#rented-machines).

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
