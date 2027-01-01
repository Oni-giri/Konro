import { describe, expect, it } from "vitest";
import {
  isRunsQuery,
  reportPhase,
  rerunCommitBody,
  RUN_INFERRED_OVERFLOW_POLL_MS,
  RUN_INFERRED_RECONCILE_WINDOW_MS,
  RUN_PENDING_OVERFLOW_POLL_MS,
  RUN_POLL_MS,
  runPollMs,
  runsCursor,
  runsHref,
  runsPollMs,
  type Run,
  type RunDetails,
  type RunOverflow,
  type RunsList,
} from "./runs";

const run = (over: Partial<Run> = {}): Run => ({
  id: "run_1", repo: "app", ref: "main", commit_sha: "abc123", workflow: null, event: null, private: false,
  status: "passed", exit_code: 0, created_at: "2026-01-01T00:00:00Z", started_at: null, finished_at: null,
  duration_seconds: null, partial: false, reused: false, ...over,
} as Run);

describe("runs list", () => {
  it("puts filters in the URL, leaving blanks out", () => {
    expect(runsHref("", "")).toBe("/runs");
    expect(runsHref("my repo", "attention")).toBe("/runs?repo=my+repo&status=attention");
    expect(runsHref("", "failed", { before: "run_1" })).toBe("/runs?status=failed&before=run_1");
    expect(runsHref("api", "", { after: "run_2" })).toBe("/runs?repo=api&after=run_2");
    expect(runsHref("", "", null)).toBe("/runs");
  });
  it("reads the page's run from the URL, else the first page", () => {
    const at = (query: string) => runsCursor(new URLSearchParams(query));
    expect(at("before=run_1")).toEqual({ before: "run_1" });
    expect(at("after=run_2")).toEqual({ after: "run_2" });
    expect(at("before=run_1&after=run_2")).toEqual({ before: "run_1" });
    expect(at("")).toBe(null);
    expect(at("before=")).toBe(null);
    expect(at(`before=${"r".repeat(65)}`)).toBe(null);
  });
  it("polls every 5 s while a run is active, else every 30 s", () => {
    const list = (active: number, queued: number, runs: Run[] = []) =>
      ({ runs, queue: { draining: false, active_runs: active, queued_runs: queued, safe_to_restart: false } }) as unknown as RunsList;
    expect(runsPollMs(undefined)).toBe(30_000);
    expect(runsPollMs(list(0, 0))).toBe(30_000);
    expect(runsPollMs(list(1, 0))).toBe(5_000);
    expect(runsPollMs(list(0, 2))).toBe(5_000);
    expect(runsPollMs(list(0, 0, [run({ status: "running" })]))).toBe(5_000);
  });
});

describe("Re-run commit", () => {
  it("keeps the commit, workflow, event, private setting, group and job; no overlay", () => {
    expect(rerunCommitBody(run({ workflow: ".github/workflows/ci.yml", event: "push", private: true, group: "pr-1", job: "test" }))).toEqual({
      repo: "app", ref: "abc123", workflow: ".github/workflows/ci.yml", event: "push", private: true, group: "pr-1", job: "test",
    });
    expect(rerunCommitBody(run({ commit_sha: null, ref: "feature" })).ref).toBe("feature");
  });
  it("sends RAM or CPU only when that limit came from the request", () => {
    const resources = (ram: string, cpu: string) => ({
      sample_count: 0, measurement_source: "x", sampled: true, oom_killed: false, overflow_usage_pending: false,
      requested_ram_mb: 512, requested_cpus: 1.5, ram_limit_source: ram, cpu_limit_source: cpu,
    });
    expect(rerunCommitBody(run({ resources: resources("request", "repo") } as Partial<Run>))).toMatchObject({ ram_mb: 512 });
    expect(rerunCommitBody(run({ resources: resources("request", "repo") } as Partial<Run>))).not.toHaveProperty("cpus");
    expect(rerunCommitBody(run({ resources: resources("workflow", "request") } as Partial<Run>))).toEqual(
      expect.objectContaining({ cpus: 1.5 }),
    );
    expect(rerunCommitBody(run({ resources: resources("workflow", "request") } as Partial<Run>))).not.toHaveProperty("ram_mb");
  });
});

describe("report", () => {
  const details = (status: string, stepStatus: string) =>
    ({ run: run({ status: status as Run["status"] }), jobs: [{ job_id: "b", job_name: "B", status: stepStatus, steps: [{ status: stepStatus }] }], replacement_workflow: null, masker_tag: "m" }) as unknown as RunDetails;
  it("is fetched once a step fails, and once more when the run ends; never while all is well", () => {
    expect(reportPhase(undefined)).toBe(null);
    expect(reportPhase(details("running", "running"))).toBe(null);
    expect(reportPhase(details("running", "failed"))).toBe("failed");
    expect(reportPhase(details("failed", "failed"))).toBe("final");
    expect(reportPhase(details("passed", "passed"))).toBe("final");
  });
});

describe("refreshing after an action", () => {
  const q = (path: string) => ({ queryKey: ["admin-api", path] as const });
  it("refetches lists and run details, never the report or actions that read every log", () => {
    expect(isRunsQuery(q("/runs"))).toBe(true);
    expect(isRunsQuery(q("/runs?repo=a&status=failed"))).toBe(true);
    expect(isRunsQuery(q("/runs/run_1"))).toBe(true);
    expect(isRunsQuery(q("/runs/run_1/report"))).toBe(false);
    expect(isRunsQuery(q("/runs/run_1/actions"))).toBe(false);
    expect(isRunsQuery(q("/runsx"))).toBe(false);
    expect(isRunsQuery(q("/repos"))).toBe(false);
  });
  it("refetches reports too after clearing logs", () => {
    expect(isRunsQuery(q("/runs/run_1/report"), true)).toBe(true);
    expect(isRunsQuery(q("/runs/run_1/actions"), true)).toBe(true);
  });
});

describe("run details polling", () => {
  const nowMs = Date.parse("2026-12-10T12:05:00Z");
  const detailsWith = (runOver: Partial<Run>, overflow: RunOverflow | null): RunDetails =>
    ({
      run: run({ finished_at: "2026-12-10T12:00:00Z", ...runOver }),
      jobs: [],
      replacement_workflow: null,
      masker_tag: "m",
      overflow,
      overflow_block_reason: null,
    }) as unknown as RunDetails;
  const settledOverflow = (over: Partial<RunOverflow> = {}): RunOverflow => ({
    profile_id: "backup",
    machine: null,
    state: "settled",
    usage_pending: false,
    finished_inferred: false,
    minutes: 2.0833,
    held_minutes: null,
    estimated_usd_micros: 77_778,
    held_usd_micros: null,
    cost_unknown: false,
    overrun: false,
    ...over,
  });

  it("polls active runs fast, pending rentals every 15 s, and stops for local or confirmed settled runs", () => {
    expect(runPollMs(undefined, nowMs)).toBe(RUN_POLL_MS);
    expect(runPollMs(detailsWith({ status: "running", finished_at: null }, null), nowMs)).toBe(RUN_POLL_MS);
    expect(runPollMs(detailsWith({ status: "passed" }, null), nowMs)).toBe(false);
    expect(runPollMs(detailsWith({ status: "passed" }, settledOverflow({ finished_inferred: false })), nowMs)).toBe(false);
    expect(
      runPollMs(
        detailsWith({ status: "passed" }, { ...settledOverflow(), finished_inferred: undefined } as unknown as RunOverflow),
        nowMs,
      ),
    ).toBe(false);
    expect(
      runPollMs(
        detailsWith({ status: "passed" }, settledOverflow({ state: "pending", usage_pending: true })),
        nowMs,
      ),
    ).toBe(RUN_PENDING_OVERFLOW_POLL_MS);
  });

  it("polls recent inferred settlements every 30 s within the bounded window and stops for old history", () => {
    expect(RUN_INFERRED_OVERFLOW_POLL_MS).toBe(30_000);
    const inferred = settledOverflow({ finished_inferred: true });
    expect(runPollMs(detailsWith({ finished_at: "2026-12-10T12:00:00Z" }, inferred), nowMs)).toBe(
      RUN_INFERRED_OVERFLOW_POLL_MS,
    );
    const finishedMs = Date.parse("2026-12-10T12:00:00Z");
    expect(
      runPollMs(
        detailsWith({ finished_at: "2026-12-10T12:00:00Z" }, inferred),
        finishedMs + RUN_INFERRED_RECONCILE_WINDOW_MS - 1_000,
      ),
    ).toBe(RUN_INFERRED_OVERFLOW_POLL_MS);
    expect(
      runPollMs(
        detailsWith({ finished_at: "2026-12-10T12:00:00Z" }, inferred),
        finishedMs + RUN_INFERRED_RECONCILE_WINDOW_MS,
      ),
    ).toBe(false);
    // Old inferred run (2 hours ago) never starts a polling timer.
    expect(runPollMs(detailsWith({ finished_at: "2026-12-10T10:00:00Z" }, inferred), nowMs)).toBe(false);
    // Wildly skewed future timestamp or unparseable anchor stops safely.
    expect(runPollMs(detailsWith({ finished_at: "2026-12-10T13:00:00Z" }, inferred), nowMs)).toBe(false);
    expect(
      runPollMs(detailsWith({ finished_at: null, started_at: null, created_at: "not-a-date" }, inferred), nowMs),
    ).toBe(false);
  });
});
