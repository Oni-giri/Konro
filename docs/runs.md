[Konro](../README.md) / [Documentation](README.md)

# Follow and investigate runs

- [Follow a run live](#follow-a-run-live)
- [Read long logs](#read-long-logs)
- [Find what failed](#find-what-failed)
- [Run it again](#run-it-again)

## Follow a run live

**Runs** lists every run, newest first, with filters by repository and status. **Needs you** lists failed and timed-out runs nobody has dealt with yet: a failure leaves the list once a newer run of the same repository passes, or a newer run of the same ref starts. A pass of a [partial run](api.md#run-only-one-job) doesn't count, because only some jobs ran.

While a run is active, its page updates every 1.5 seconds and receives only new log output, not the whole log again. Each update still masks secrets across the step's whole log, and a secret added during the run is hidden in steps already shown too. The **Runs** list updates every 5 seconds while a run is active, otherwise every 30 seconds. Both pause while the browser tab is hidden.

If the run is deleted or access is refused, the page stops updating and says why. If you're signed out, it says so, keeps what it showed and carries on once you sign in again.

Each step's row shows its status and how long it took. **Properties** and **Timing** show what ran, on which slot, and how long it waited in the queue. When Konro measured them, the page also shows the run's peak RAM, each container's peak RAM and CPU, and the run's [RAM and CPU limits](queue.md#ram-and-cpu-limits) with where each came from. The API has the same figures: see [where time and RAM go](api.md#where-time-and-ram-go).

For runs that use or attempt a [rented machine](queue.md#rented-machines), the page adds an **Overflow rental** card showing the provider profile ID, machine ID when assigned, machine minutes or held time, and estimated charge or held amount (or **Not priced** when no hourly rate was recorded). Pending cleanup (**Cleanup pending**) or an unconfirmed provider request (**Request unconfirmed**) stays visible even after a local fallback, and the open page refreshes every 15 seconds after the run ends until reconciliation completes and the badge updates to **Final**. When an overflow budget, pause, capacity limit, or allowlist blocks a queued run, signed-in admins see the queue reason in the status bar and **Properties** with section links straight to **Overflow rental budgets** on **Impact** (`/impact#overflow-budgets`). Ready-to-start and local-only queued runs omit those links, and local-only runs without an overflow attempt omit the overflow card.

## Read long logs

A step log over 2,000 lines (or 100,000 characters) shows only the lines in view, so the browser's own find can't see the rest. Use **Find in log** above it instead: it searches every line, shows how many lines match, and Enter or Shift+Enter jumps to the next or previous one.

**Open as text** opens the whole log, masked, as plain text in a new tab, where the browser's find and save work. **Copy log** copies it. **Grouped steps** shows the log step by step; **Plain output** shows the whole run's log in the order the steps ran, and there **Open as text** opens all of it.

## Find what failed

A failed run's page starts with the error and a **Failed tests** card: each failing test with its job, step, file and line when known, and a short error. See the [failed tests summary](api.md#failed-tests-summary) for which test tools Konro reads. Agents get the same summary from `GET /api/v1/runs/{run_id}/failures` or the MCP tool `get_run_failures`.

Files the workflow uploaded are listed under **Artifacts** when Konro [keeps them](storage.md#run-artifacts).

## Run it again

- **Re-run commit** queues a new run of the same commit, even if the branch has moved.
- **Rerun failed jobs** queues one partial run per failed job at the same commit. See [Rerun only the failed jobs](api.md#rerun-only-the-failed-jobs).
- **Run again** appears on a run that [reused a recent passing result](api.md#reuse-a-recent-passing-result-opt-in). It always runs.
- **Stop run** cancels a queued or running run.
