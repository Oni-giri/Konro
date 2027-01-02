// @vitest-environment jsdom
// Run details (ACT-50): what the removed Jinja run page's tests checked, now on the React page.
// Hostile text from a run shows as text, never HTML, and the resources card shows the run's slot,
// wait, limits, peaks and how they were measured. Against a fake admin API.
import { QueryClientProvider } from "@tanstack/react-query";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { createMemoryRouter, Outlet, RouterProvider, type RouteObject } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { resetCsrfState } from "../../lib/api";
import { resetAppBlock } from "../../lib/auth";
import { LinkProvider } from "../../lib/links";
import { AppRoutesProvider } from "../../lib/nav";
import { createQueryClient } from "../../lib/queryClient";
import { createRouterLink } from "../../lib/routerLink";
import { resetRunLogStores, type Run, type RunDetails, type RunReport } from "../../lib/runs";
import { resetToasts } from "../../lib/toasts";
import { Component as RunPage } from "./RunPage";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const HOSTILE = `<img src=x onerror="alert(1)"> <b>x</b> &amp; </pre>`;
const MB = 1024 * 1024;

function run(overrides: Partial<Run> = {}): Run {
  return {
    id: "run_a",
    repo: "api",
    ref: "main",
    commit_sha: "0123456789abcdef",
    workflow: null,
    event: "push",
    private: false,
    status: "passed",
    exit_code: 0,
    created_at: "2026-12-10T11:59:00Z",
    started_at: "2026-12-10T11:59:01Z",
    finished_at: "2026-12-10T11:59:31Z",
    duration_seconds: 30,
    partial: false,
    reused: false,
    ...overrides,
  };
}

const emptyReport = (): RunReport => ({
  failures: null,
  failures_text: "",
  artifacts: { run_id: "run_a", keeping_enabled: false, files: [], total_bytes: 0, truncated: false, note: "", download_allowed: true },
});

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

let root: Root | null = null;
let container: HTMLElement | null = null;

/** The fake API: the run's details, report and step logs (`logs`: text per step id). */
function server(data: { details: RunDetails; report?: RunReport; logs?: Record<string, string> }) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init: RequestInit = {}) => {
      const method = init.method ?? "GET";
      const u = new URL(url, "http://x");
      const path = u.pathname;
      if (path.endsWith("/session")) return json({ csrf_token: "t", password_login: false, version: "1", build_id: null });
      if (path.endsWith("/shell")) return json({ repos: [], counts: { runs: 0, needs_you: 0, needs_you_failed: false, repos: 0, active_tokens: 0, blocked_requests: 0 } });
      if (method !== "GET") return json({ detail: "Not Found", code: "not_found" }, 404);
      if (path.endsWith("/actions")) return json({ can_rerun_commit: false, rerun_jobs: [] });
      if (path.endsWith("/report")) return json(data.report ?? emptyReport());
      if (path.endsWith("/logs")) {
        const asked = JSON.parse(u.searchParams.get("steps") ?? "[]") as { job_id: string; step_id: string }[];
        return json({
          run_id: data.details.run.id,
          status: data.details.run.status,
          steps: asked.map((s) => {
            const text = data.logs?.[s.step_id] ?? "";
            return { ...s, found: true, deferred: false, text, reset: true, cursor: "c1", complete: true, log_chars: text.length };
          }),
        });
      }
      if (path.startsWith("/admin/api/runs/")) return json(data.details);
      return json({ detail: "Not Found", code: "not_found" }, 404);
    }),
  );
}

const routes: RouteObject[] = [{ path: "/", Component: Outlet, children: [{ path: "runs/:runId", Component: RunPage }] }];

async function render(initial: string) {
  const client = createQueryClient();
  const router = createMemoryRouter(routes, { initialEntries: [initial] });
  const Link = createRouterLink(routes, async () => {});
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
  await act(async () =>
    root!.render(
      <QueryClientProvider client={client}>
        <LinkProvider component={Link}>
          <AppRoutesProvider routes={routes}>
            <RouterProvider router={router} />
          </AppRoutesProvider>
        </LinkProvider>
      </QueryClientProvider>,
    ),
  );
  await settle(100);
  return container;
}

async function unmount() {
  const activeRoot = root;
  const activeContainer = container;
  root = null;
  container = null;
  try {
    if (activeRoot) await act(async () => activeRoot.unmount());
  } finally {
    activeContainer?.remove();
  }
}

const settle = async (ms = 0) => {
  for (let i = 0; i < 5; i++) await act(async () => vi.advanceTimersByTimeAsync(ms / 5));
};

function button(text: string): HTMLButtonElement {
  const found = [...document.querySelectorAll("button")].find((b) => b.textContent?.trim() === text);
  if (!found) throw new Error(`no button ${text}`);
  return found;
}

const rail = () => document.querySelector<HTMLElement>('aside[aria-label="Run properties"]')!;
const lifecycle = () => document.querySelector<HTMLElement>('ol[aria-label="Slot lifecycle"]')!;
const usage = () => rail().querySelector<HTMLElement>('[aria-label="Resource usage"]');
/** A property row's value, by its label. */
function prop(scope: HTMLElement, key: string): string | undefined {
  const row = [...scope.querySelectorAll(".om-prop")].find((p) => p.querySelector(".om-prop-k")?.textContent === key);
  return row?.lastElementChild?.textContent ?? undefined;
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "requestAnimationFrame", "cancelAnimationFrame", "Date"] });
  vi.setSystemTime(new Date("2026-12-10T12:00:00Z"));
});

afterEach(async () => {
  await unmount();
  resetRunLogStores();
  resetToasts();
  resetCsrfState();
  resetAppBlock();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("Run details: hostile text", () => {
  const hostileRun = (): RunDetails => ({
    run: run({
      status: "failed",
      exit_code: 1,
      ref: `feature/${HOSTILE}`,
      workflow: `.github/workflows/${HOSTILE}.yml`,
      error_message: `Run failed: ${HOSTILE}`,
    }),
    jobs: [
      {
        job_id: "build",
        job_name: `Build ${HOSTILE}`,
        status: "failed",
        steps: [
          {
            job_id: "build",
            job_name: `Build ${HOSTILE}`,
            step_id: "1",
            seq: 1,
            step_name: `Test ${HOSTILE}`,
            stage: "Main",
            status: "failed",
            exit_code: 1,
            started_at: "2026-12-10T11:59:02Z",
            finished_at: "2026-12-10T11:59:30Z",
            duration_seconds: 28,
            log_chars: 100,
          },
        ],
      },
    ],
    replacement_workflow: null,
    masker_tag: "m",
  });
  const hostileReport = (): RunReport => ({
    failures: {
      run_id: "run_a",
      repo: "api",
      status: "failed",
      private: false,
      failed_tests: [
        { job_id: "build", job: "Build", step: "Test", name: `test_${HOSTILE}`, error: `AssertionError: ${HOSTILE}`, source: "junit" },
      ],
      failed_tests_total: 1,
      truncated: false,
      formats: ["junit"],
      failed_steps: [],
      incomplete: false,
    },
    failures_text: `FAILED test_${HOSTILE}\n  AssertionError: ${HOSTILE}`,
    artifacts: {
      run_id: "run_a",
      keeping_enabled: true,
      files: [{ id: 1, artifact: `report ${HOSTILE}`, path: `out/${HOSTILE}.xml`, size_bytes: 2048, download_url: "/runs/run_a/artifacts/1" }],
      total_bytes: 2048,
      truncated: false,
      note: "",
      download_allowed: true,
      kept_at: "2026-12-10T11:59:31Z",
    },
  });
  const LOG = `line one\nlog ${HOSTILE}\n`;

  const noMarkup = (view: HTMLElement) => {
    expect(view.querySelectorAll("img")).toHaveLength(0);
    expect(view.querySelectorAll("b")).toHaveLength(0);
    expect(document.querySelectorAll("img, b")).toHaveLength(0);
  };

  it("shows job, step, workflow, branch, failures, artifacts and log text literally, never as HTML", async () => {
    server({ details: hostileRun(), report: hostileReport(), logs: { "1": LOG } });
    const view = await render("/runs/run_a");
    const text = view.textContent ?? "";
    expect(text).toContain(`Build ${HOSTILE}`); // job name
    expect(text).toContain(`Test ${HOSTILE}`); // step name
    expect(text).toContain(`.github/workflows/${HOSTILE}.yml`); // workflow
    expect(text).toContain(`feature/${HOSTILE}`); // branch
    expect(text).toContain(`Run failed: ${HOSTILE}`); // the run's error
    expect(text).toContain(`FAILED test_${HOSTILE}`); // failed test name
    expect(text).toContain(`AssertionError: ${HOSTILE}`); // failure message
    expect(text).toContain(`report ${HOSTILE}`); // artifact name
    expect(text).toContain(`out/${HOSTILE}.xml`); // artifact file
    expect(text).toContain(`log ${HOSTILE}`); // the open failed step's log
    expect(rail().textContent).toContain(`.github/workflows/${HOSTILE}.yml`);
    expect(document.querySelector("h1")!.textContent).toContain(`@ feature/${HOSTILE}`);
    // The download link's name is text too.
    expect(view.querySelector('a[download]')!.getAttribute("aria-label")).toBe(`Download out/${HOSTILE}.xml`);
    noMarkup(view);
  });

  it("Plain output shows the log text literally too", async () => {
    server({ details: hostileRun(), report: hostileReport(), logs: { "1": LOG } });
    const view = await render("/runs/run_a");
    await act(async () => button("Plain output").click());
    await settle(100);
    const log = document.querySelector('[aria-labelledby="run-raw-t"]') as HTMLElement;
    expect(log.textContent).toContain(`log ${HOSTILE}`);
    noMarkup(view);
  });
});

describe("Run details: resources", () => {
  it.each([false, true])("shows the group forecast, elapsed time, cost and coverage (pending %s)", async (pending) => {
    server({
      details: {
        run: run({
          groups: [{
            position: 1, attempt: 1, job: "tests", index: 0, total: 4, axis: "group", value: "0",
            matrix: { group: "0" }, status: "passed", slot: "local", artifacts: 1, error_message: null,
            queued_at: "2026-12-10T11:59:50Z", started_at: "2026-12-10T11:59:51Z",
            finished_at: "2026-12-10T11:59:59Z", queue_seconds: 1, setup_seconds: 2,
            execution_seconds: 6, peak_ram_bytes: 128 * MB,
          }],
          dependency_jobs: [{ job: "tests", needs: ["build"], state: "passed", reason: null }],
          timing: {
            mode: "balance", delegated_job: "tests", workers: 4, forecast_ms: pending ? null : 8500,
            actual_ms: 9000, together_ms: 10500, predicted_job_ms: 7000, actual_job_ms: 8000, worker_ms: 8000,
            reported_test_ms: 5100, reported_tests: 3, setup_ms: 2000, provisioning_ms: 0, transfer_ms: 0,
            peak_worker_ram_bytes: 128 * MB, estimated_usd_micros: pending ? null : 0, cost_pending: pending,
          },
        }),
        jobs: [], replacement_workflow: null, masker_tag: "m",
      },
    });
    await render("/runs/run_a");
    const content = document.querySelector('[aria-labelledby="test-groups-title"]')?.textContent;
    expect(content).toContain(pending ? "Forecast — · Actual 9.0 s" : "Forecast 8.5 s · Actual 9.0 s");
    expect(content).toContain("Together estimate 10.5 s · Planned 7.0 s · Actual 8.0 s");
    expect(content).toContain("3 reported tests · Summed test time 5.1 s");
    expect(content).toContain("4 potential slots · Finished worker time 8.0 s");
    expect(content).toContain("Peak per worker 128.0 MB");
    expect(content).toContain(pending ? "Estimated rentals unknown (pending)" : "Estimated rentals $0.000000");
    expect(content).toContain("Group 1 · tests · group = 0");
    expect(content).toContain("Needs build");
  });

  it("a sampled run: pending slot, queue wait, limits and their sources, sampled peak, OOM note and per-container peaks", async () => {
    server({
      details: {
        run: run({
          queue_seconds: 4.5,
          duration_seconds: 30,
          resources: {
            slot_id: null,
            overflow_usage_pending: false,
            sample_count: 12,
            measurement_source: "docker_stats",
            sampled: true,
            oom_killed: true,
            peak_ram_bytes: 300 * MB,
            sampled_peak_ram_bytes: 300 * MB,
            peak_cpu_percent: 87.25,
            cpu_seconds: 12,
            requested_ram_mb: 512,
            requested_cpus: 1.5,
            ram_limit_source: "request",
            cpu_limit_source: "repo default",
            containers: [
              { name: "act-build-job", image: "catthehacker/ubuntu:act-22.04", peak_ram_bytes: 64 * MB, peak_cpu_percent: 12.34 },
              { name: "postgres-svc", image: "postgres:16", peak_ram_bytes: 2 * 1024 * MB, peak_cpu_percent: 3 },
            ],
          },
        }),
        jobs: [],
        replacement_workflow: null,
        masker_tag: "m",
      },
    });
    await render("/runs/run_a");
    const timing = rail().querySelector(".om-stat")!;
    expect(timing.textContent).toContain("30.0 s");
    expect(timing.textContent).toContain("Run time on pending slot. Queue wait: 4.5 s.");

    const res = usage()!;
    expect(res.querySelector(".om-mark")!.textContent).toBe("Sampled");
    expect(prop(res, "Limits")).toBe("512 MB / 1.5 CPU (RAM: request, CPU: repo default)");
    expect(prop(res, "Peak RAM (sampled)")).toBe("300.0 MB");
    expect(prop(res, "Peak RAM incl. cache")).toBeUndefined();
    expect(prop(res, "Peak CPU (sampled)")).toBe("87.3%");
    expect(prop(res, "CPU time (sampled)")).toBe("12.0 s");
    expect(res.textContent).toContain("Sampled via sidecar Docker API (12 samples) · OOM killed");

    const table = document.querySelector<HTMLElement>('section[aria-label="Peak RAM per container"]')!;
    expect(table.querySelector("h2")!.textContent).toBe("Peak RAM per container");
    expect(table.querySelector(".om-mark")!.textContent).toBe("Sampled");
    const rows = [...table.querySelectorAll("tbody tr")].map((tr) => [...tr.querySelectorAll("td")].map((td) => td.textContent));
    expect(rows).toEqual([
      ["act-build-job", "catthehacker/ubuntu:act-22.04", "64.0 MB", "12.3%"],
      ["postgres-svc", "postgres:16", "2.0 GB", "3.0%"],
    ]);
  });

  function rental(slot: string, machine: string | null, running = false): RunDetails {
    return {
      run: run({
        ...(running ? { status: "running", finished_at: null, exit_code: null, duration_seconds: null } : {}),
        resources: {
          slot_id: slot, overflow_machine: machine, overflow_minutes: null, overflow_usage_pending: true,
          sample_count: 0, measurement_source: "sampled_docker_stats", sampled: true, oom_killed: false,
        },
      }),
      jobs: [],
      replacement_workflow: null,
      masker_tag: "m",
    };
  }

  it("identifies the rented slot while running and keeps cleanup open", async () => {
    server({ details: rental("overflow-0", "sandbox-123", true) });
    const view = await render("/runs/run_a");
    expect(view.querySelector(".act-bar-text")!.textContent).toContain("rented machine");
    expect(view.textContent).not.toContain("sidecar daemon");
    expect(lifecycle().textContent).toContain("Release the rented machine");
    expect(lifecycle().textContent).not.toContain("Rented machine released");
  });

  it("distinguishes preparation from a local run after fallback", async () => {
    const details = rental("overflow-0", null, true);
    server({ details });
    const view = await render("/runs/run_a");
    const bar = () => view.querySelector(".act-bar-text")!.textContent;
    expect(bar()).toContain("preparing this run for a rented machine");
    details.run.resources!.slot_id = "slot-0";
    await settle(2_000);
    expect(bar()).toContain("local slot");
    expect(lifecycle().textContent).toContain("Machine request unconfirmed");
  });

  it.each(["overflow-0", "slot-0"])("waits for cleanup of a rental on %s and stops polling after release", async (slot) => {
    const details = rental(slot, "sandbox-123");
    server({ details });
    await render("/runs/run_a");
    const pending = lifecycle().querySelector(".om-step-todo");
    expect(pending?.textContent).toContain("Rented machine cleanup pending");
    expect(lifecycle().textContent).not.toContain("destroyed all job containers");
    expect(rail().textContent).not.toContain("machine minutes");
    if (slot === "slot-0") expect(rail().textContent).toContain("Remote setup attempt");
    details.run.resources!.overflow_usage_pending = false;
    details.run.resources!.overflow_minutes = 2.5;
    await settle(10_000);
    expect(lifecycle().textContent).toContain("Rented machine cleanup pending");
    await settle(6_000);
    expect(lifecycle().textContent).toContain("Rented machine released");
    expect(lifecycle().querySelector(".om-step-todo")).toBeNull();
    expect(rail().textContent).toContain("2.50 machine minutes");
    const calls = vi.mocked(fetch).mock.calls.length;
    await settle(32_000);
    expect(vi.mocked(fetch).mock.calls.length).toBe(calls);
  });

  it("keeps an unresolved machine request visible after a local retry", async () => {
    server({ details: rental("slot-0", null) });
    await render("/runs/run_a");
    expect(lifecycle().textContent).toContain("Machine request unconfirmed");
    expect(lifecycle().textContent).not.toContain("Rented machine released");
    expect(rail().textContent).not.toContain("machine minutes");
  });

  it("shows elapsed machine minutes for a remote run", async () => {
    server({
      details: {
        run: run({
          resources: {
            slot_id: "overflow-0",
            overflow_machine: "sandbox-123",
            overflow_minutes: 1.235,
            overflow_usage_pending: false,
            requested_ram_mb: 1024,
            requested_cpus: 1,
            sample_count: 0,
            measurement_source: "sampled_docker_stats",
            sampled: true,
            oom_killed: false,
          },
        }),
        jobs: [],
        replacement_workflow: null,
        masker_tag: "m",
      },
    });
    await render("/runs/run_a");
    expect(rail().textContent).toContain("sandbox-123");
    expect(rail().textContent).toContain("1.24 machine minutes");
    expect(lifecycle().textContent).toContain("Rented machine released");
    expect(rail().textContent).toContain("Requested resources");
    expect(rail().textContent).toContain("1024 MB / 1 CPU");
    expect(usage()).toBeNull();
  });

  it("distinguishes a setup attempt from a run that fell back to a local slot", async () => {
    server({
      details: {
        run: run({
          resources: {
            slot_id: "slot-0",
            overflow_machine: "sandbox-123",
            overflow_minutes: 0.15,
            overflow_usage_pending: false,
            sample_count: 3,
            measurement_source: "sampled_docker_stats",
            sampled: true,
            oom_killed: false,
          },
        }),
        jobs: [],
        replacement_workflow: null,
        masker_tag: "m",
      },
    });
    await render("/runs/run_a");
    expect(rail().textContent).toContain("Run time on slot-0");
    expect(rail().textContent).toContain("Remote setup attempt sandbox-123");
    expect(usage()).not.toBeNull();
  });

  it("a cgroup v2 run: its slot, one limit source, the sampled peak and the peak incl. cache, no OOM note", async () => {
    server({
      details: {
        run: run({
          queue_seconds: 0.4,
          resources: {
            slot_id: "slot-2",
            overflow_usage_pending: false,
            sample_count: 5,
            measurement_source: "cgroup_v2",
            sampled: false,
            oom_killed: false,
            peak_ram_bytes: 1536 * MB,
            sampled_peak_ram_bytes: 700 * MB,
            peak_cpu_percent: 50,
            cpu_seconds: 40.5,
            requested_ram_mb: 2048,
            requested_cpus: 2,
            ram_limit_source: "repo default",
            cpu_limit_source: "repo default",
            containers: [],
          },
        }),
        jobs: [],
        replacement_workflow: null,
        masker_tag: "m",
      },
    });
    await render("/runs/run_a");
    expect(rail().querySelector(".om-stat")!.textContent).toContain("Run time on slot-2. Queue wait: 0.4 s.");
    const res = usage()!;
    expect(res.querySelector(".om-mark")!.textContent).toBe("Measured (cgroup v2)");
    expect(prop(res, "Limits")).toBe("2048 MB / 2 CPU (repo default)");
    expect(prop(res, "Peak RAM (sampled)")).toBe("700.0 MB");
    expect(prop(res, "Peak RAM incl. cache")).toBe("1.5 GB");
    expect(prop(res, "CPU time")).toBe("40.5 s");
    expect(res.textContent).toContain("Whole-run cgroup v2 total across jobs, services, and builds.");
    expect(res.textContent).not.toContain("OOM killed");
    // No containers: no per-container table.
    expect(document.querySelector('section[aria-label="Peak RAM per container"]')).toBeNull();
  });

  it("a cgroup v2 run killed for memory says so", async () => {
    server({
      details: {
        run: run({
          status: "failed",
          exit_code: 137,
          resources: { slot_id: "slot-1", overflow_usage_pending: false, sample_count: 0, measurement_source: "cgroup_v2", sampled: false, oom_killed: true, peak_ram_bytes: 512 * MB },
        }),
        jobs: [],
        replacement_workflow: null,
        masker_tag: "m",
      },
    });
    await render("/runs/run_a");
    const res = usage()!;
    expect(res.textContent).toContain("Whole-run cgroup v2 total across jobs, services, and builds · OOM killed.");
    expect(prop(res, "Limits")).toBeUndefined();
    expect(prop(res, "Peak RAM (sampled)")).toBe("—");
    expect(prop(res, "Peak RAM incl. cache")).toBe("512.0 MB");
  });
});

describe("Run details: times and counts", () => {
  const base = { jobs: [], replacement_workflow: null, masker_tag: "m" };

  it("shows Slot lifecycle and artifact expiry times like the rest of the app, with the exact time in <time>", async () => {
    server({
      details: { ...base, run: run({ created_at: "2026-12-11T10:54:03.211525Z", started_at: "2026-12-11T10:54:04.5Z", finished_at: "2026-12-11T10:55:00.000001Z" }) },
      report: {
        ...emptyReport(),
        artifacts: {
          ...emptyReport().artifacts,
          keeping_enabled: true,
          kept_at: "2026-12-11T10:55:00Z",
          expires_at: "2026-12-18T11:44:06.696839Z",
          total_bytes: 2048,
          files: [{ id: 1, artifact: "dist", path: "a.txt", size_bytes: 2048, download_url: "/x" }],
        },
      } as RunReport,
    });
    await render("/runs/run_a");
    const slot = document.querySelector<HTMLElement>('ol[aria-label="Slot lifecycle"]')!;
    const times = [...slot.querySelectorAll("time")];
    expect(times.map((t) => t.textContent)).toEqual(["2026-12-11 10:54 UTC", "2026-12-11 10:54 UTC", "2026-12-11 10:55 UTC"]);
    expect(times[0]!.getAttribute("datetime")).toBe("2026-12-11T10:54:03.211525Z");
    expect(slot.textContent).not.toContain(".211525");
    const artifacts = document.querySelector<HTMLElement>('section[aria-label="Artifacts"]')!;
    const expiry = artifacts.querySelector(".om-card-h time")!;
    expect(expiry.textContent).toBe("2026-12-18 11:44 UTC");
    expect(expiry.getAttribute("datetime")).toBe("2026-12-18T11:44:06.696839Z");
    expect(artifacts.querySelector(".om-card-h")!.textContent).toContain("2.0 KB · deleted after 2026-12-18 11:44 UTC");
  });

  it("a running run's Timing counts up each second", async () => {
    server({ details: { ...base, run: run({ status: "running", started_at: "2026-12-10T11:59:50Z", finished_at: null, duration_seconds: null }) } });
    await render("/runs/run_a");
    const value = () => rail().querySelector(".om-stat .om-stat-v")!.textContent;
    const first = value();
    expect(first).toMatch(/^1\d s$/);
    await settle(2_000);
    expect(Number(value()!.split(" ")[0])).toBe(Number(first!.split(" ")[0]) + 2);
  });

  it("says 1 sample, not 1 samples", async () => {
    server({
      details: {
        ...base,
        run: run({
          resources: { slot_id: "slot-0", overflow_usage_pending: false, sample_count: 1, measurement_source: "docker_stats", sampled: true, oom_killed: false, peak_ram_bytes: MB },
        } as Partial<Run>),
      },
    });
    await render("/runs/run_a");
    expect(usage()!.textContent).toContain("Sampled via sidecar Docker API (1 sample);");
  });
});

describe("Run details: overflow budget accounting and queue reasons", () => {
  const base = { jobs: [], replacement_workflow: null, masker_tag: "m" };
  const overflowCard = () => rail().querySelector<HTMLElement>('[aria-label="Overflow rental"]');

  it("keeps local-only runs uncluttered without an overflow rental card", async () => {
    server({
      details: {
        ...base,
        run: run({
          resources: {
            slot_id: "slot-0",
            overflow_usage_pending: false,
            sample_count: 2,
            measurement_source: "sampled_docker_stats",
            sampled: true,
            oom_killed: false,
          },
        }),
        overflow: null,
      },
    });
    await render("/runs/run_a");
    expect(overflowCard()).toBeNull();
  });

  it("shows both budget section links from overflow_block_reason even when wait_reason omits the word overflow", async () => {
    const cases: Array<{ code: RunDetails["overflow_block_reason"]; waitReason: string }> = [
      {
        code: "global_usd_exhausted",
        waitReason: "No free slot. Monthly server overflow USD budget reached",
      },
      {
        code: "profile_usd_unknown",
        waitReason: "No free slot. Provider monthly USD budget blocked by unpriced usage in this month",
      },
      {
        code: "profile_hours_exhausted",
        waitReason: "No free slot. Monthly provider machine-hour limit reached",
      },
      {
        code: "profile_usd_insufficient",
        waitReason: "No free slot. Run would exceed remaining provider monthly overflow USD budget",
      },
    ];

    for (const item of cases) {
      server({
        details: {
          ...base,
          run: run({
            status: "queued",
            started_at: null,
            finished_at: null,
            duration_seconds: null,
            wait_reason: item.waitReason,
          }),
          overflow: null,
          overflow_block_reason: item.code,
        },
      });
      await render("/runs/run_a");
      expect(document.body.textContent).toContain(`Queued: ${item.waitReason}.`);
      expect(prop(rail(), "Queue reason")).toContain(item.waitReason);
      const links = [...document.querySelectorAll<HTMLAnchorElement>('a[href="/impact#overflow-budgets"]')];
      expect(links.map((a) => a.textContent)).toEqual(["Review overflow budgets", "Budgets"]);
      await unmount();
    }
  });

  it("never shows overflow budget links for ready-on-overflow, local-only, or non-queued runs", async () => {
    const cases: Array<{ status: Run["status"]; waitReason: string | null; code: RunDetails["overflow_block_reason"] }> = [
      { status: "queued", waitReason: "Ready to start on overflow", code: null },
      { status: "queued", waitReason: "No free slot", code: null },
      { status: "queued", waitReason: "Waiting 60s before trying overflow providers", code: null },
      { status: "running", waitReason: null, code: "global_paused" },
    ];

    for (const item of cases) {
      server({
        details: {
          ...base,
          run: run({
            status: item.status,
            started_at: item.status === "running" ? "2026-12-10T11:59:50Z" : null,
            finished_at: null,
            duration_seconds: null,
            wait_reason: item.waitReason,
          }),
          overflow: null,
          overflow_block_reason: item.code,
        },
      });
      await render("/runs/run_a");
      expect(document.querySelectorAll('a[href^="/impact"]')).toHaveLength(0);
      await unmount();
    }
  });

  it("shows provider, held time, and held charge on a running rented job and updates unconfirmed/pending to final after local fallback", async () => {
    const details: RunDetails = {
      ...base,
      run: run({
        status: "passed",
        resources: {
          slot_id: "slot-0",
          overflow_machine: null,
          overflow_minutes: null,
          overflow_usage_pending: true,
          sample_count: 2,
          measurement_source: "sampled_docker_stats",
          sampled: true,
          oom_killed: false,
        },
      }),
      overflow: {
        profile_id: "primary-daytona",
        machine: null,
        state: "pending",
        usage_pending: true,
        finished_inferred: false,
        minutes: null,
        held_minutes: 15,
        estimated_usd_micros: null,
        held_usd_micros: 120_000,
        cost_unknown: false,
        overrun: false,
      },
    };
    server({ details });
    await render("/runs/run_a");

    const card = overflowCard()!;
    expect(card).not.toBeNull();
    expect(card.textContent).toContain("Overflow rental (local fallback)");
    expect(card.textContent).toContain("Request unconfirmed");
    expect(prop(card, "Provider")).toBe("primary-daytona");
    expect(prop(card, "Held time")).toBe("15.00 machine minutes");
    expect(prop(card, "Held amount")).toBe("$0.12");

    // Transition to settled final with confirmed deletion and overrun.
    details.run.resources!.overflow_machine = "sbx-42";
    details.run.resources!.overflow_minutes = 3;
    details.run.resources!.overflow_usage_pending = false;
    details.overflow = {
      profile_id: "primary-daytona",
      machine: "sbx-42",
      state: "settled",
      usage_pending: false,
      finished_inferred: false,
      minutes: 3,
      held_minutes: null,
      estimated_usd_micros: 40_000,
      held_usd_micros: null,
      cost_unknown: false,
      overrun: true,
    };

    await settle(16_000);
    const finalCard = overflowCard()!;
    expect(finalCard.textContent).toContain("Final");
    expect(prop(finalCard, "Machine")).toBe("sbx-42");
    expect(prop(finalCard, "Machine time")).toBe("3.00 machine minutes");
    expect(prop(finalCard, "Estimated charge")).toBe("$0.04");
    expect(finalCard.textContent).toContain("Runtime exceeded the initial reservation.");
    expect(lifecycle().textContent).toContain("Rented machine released");

    // Polling stops once settled.
    const calls = vi.mocked(fetch).mock.calls.length;
    await settle(32_000);
    expect(vi.mocked(fetch).mock.calls.length).toBe(calls);
  });

  it("never displays an unpriced overflow lease as $0.00", async () => {
    server({
      details: {
        ...base,
        run: run({
          resources: {
            slot_id: "overflow-0",
            overflow_machine: "sbx-unpriced",
            overflow_minutes: 4.5,
            overflow_usage_pending: false,
            sample_count: 0,
            measurement_source: "sampled_docker_stats",
            sampled: true,
            oom_killed: false,
          },
        }),
        overflow: {
          profile_id: "legacy-daytona",
          machine: "sbx-unpriced",
          state: "settled",
          usage_pending: false,
          finished_inferred: false,
          minutes: 4.5,
          held_minutes: null,
          estimated_usd_micros: null,
          held_usd_micros: null,
          cost_unknown: true,
          overrun: false,
        },
      },
    });
    await render("/runs/run_a");
    const card = overflowCard()!;
    expect(prop(card, "Provider")).toBe("legacy-daytona");
    expect(prop(card, "Estimated charge")).toBe("Not priced");
    expect(card.textContent).not.toContain("$0.00");
  });

  it("labels an inferred absence estimate without Final or released wording and updates on a slow poll to confirmed deletion", async () => {
    const details: RunDetails = {
      ...base,
      run: run({
        status: "passed",
        finished_at: "2026-12-10T11:59:31Z",
        resources: {
          slot_id: "slot-0",
          overflow_machine: null,
          overflow_minutes: 125 / 60,
          overflow_usage_pending: false,
          sample_count: 1,
          measurement_source: "sampled_docker_stats",
          sampled: true,
          oom_killed: false,
        },
      }),
      overflow: {
        profile_id: "backup-daytona",
        machine: null,
        state: "settled",
        usage_pending: false,
        finished_inferred: true,
        minutes: 125 / 60,
        held_minutes: null,
        estimated_usd_micros: 77_778,
        held_usd_micros: null,
        cost_unknown: false,
        overrun: false,
      },
    };
    server({ details });
    await render("/runs/run_a");

    const card = overflowCard()!;
    expect(card.textContent).toContain("Overflow rental (local fallback)");
    expect(card.textContent).toContain("Estimated, machine not found");
    expect(card.textContent).toContain("missing from a complete provider listing");
    expect(card.textContent).toContain("may be corrected");
    expect(card.textContent).not.toContain("Final");
    expect(card.textContent).not.toContain("confirmed deletion");
    expect(prop(card, "Provider")).toBe("backup-daytona");
    expect(prop(card, "Machine time")).toBe("2.08 machine minutes");
    expect(prop(card, "Estimated charge")).toBe("$0.077778");

    const steps = lifecycle();
    expect(steps.textContent).toContain("Rented machine not found in listing (estimated, may update later)");
    expect(steps.textContent).not.toContain("Rented machine released");
    expect(steps.querySelectorAll(".om-step-todo")).toHaveLength(1);

    // Slow polling does not fire at 15 s like pending cleanup.
    const afterInitial = vi.mocked(fetch).mock.calls.length;
    await settle(20_000);
    expect(vi.mocked(fetch).mock.calls.length).toBe(afterInitial);

    // Later listing observes and confirms deletion at T+725 ($0.211112).
    details.run.resources!.overflow_machine = "box-late-1";
    details.run.resources!.overflow_minutes = 725 / 60;
    details.overflow = {
      profile_id: "backup-daytona",
      machine: "box-late-1",
      state: "settled",
      usage_pending: false,
      finished_inferred: false,
      minutes: 725 / 60,
      held_minutes: null,
      estimated_usd_micros: 211_112,
      held_usd_micros: null,
      cost_unknown: false,
      overrun: false,
    };

    // The 30 s poll fires and updates the card once deletion is confirmed.
    await settle(15_000);
    const confirmedCard = overflowCard()!;
    expect(confirmedCard.textContent).toContain("Final");
    expect(confirmedCard.textContent).toContain("confirmed deletion");
    expect(confirmedCard.textContent).not.toContain("Estimated, machine not found");
    expect(prop(confirmedCard, "Machine")).toBe("box-late-1");
    expect(prop(confirmedCard, "Machine time")).toBe("12.08 machine minutes");
    expect(prop(confirmedCard, "Estimated charge")).toBe("$0.211112");
    expect(lifecycle().textContent).toContain("Rented machine released");
    expect(lifecycle().querySelectorAll(".om-step-todo")).toHaveLength(0);

    // Polling stops once confirmed.
    const afterConfirmed = vi.mocked(fetch).mock.calls.length;
    await settle(130_000);
    expect(vi.mocked(fetch).mock.calls.length).toBe(afterConfirmed);
  });

  it("avoids confirmed wording for known-ID unpriced inferred leases and handles legacy omitted finished_inferred", async () => {
    server({
      details: {
        ...base,
        run: run({
          status: "passed",
          resources: {
            slot_id: "slot-0",
            overflow_machine: "box-known-9",
            overflow_minutes: 125 / 60,
            overflow_usage_pending: false,
            sample_count: 1,
            measurement_source: "sampled_docker_stats",
            sampled: true,
            oom_killed: false,
          },
        }),
        overflow: {
          profile_id: "legacy-daytona",
          machine: "box-known-9",
          state: "settled",
          usage_pending: false,
          finished_inferred: true,
          minutes: 125 / 60,
          held_minutes: null,
          estimated_usd_micros: null,
          held_usd_micros: null,
          cost_unknown: true,
          overrun: false,
        },
      },
    });
    await render("/runs/run_a");

    const card = overflowCard()!;
    expect(card.textContent).toContain("Estimated, machine not found");
    expect(card.textContent).not.toContain("Final");
    expect(card.textContent).not.toContain("confirmed deletion");
    expect(prop(card, "Machine")).toBe("box-known-9");
    expect(prop(card, "Estimated charge")).toBe("Not priced");
    expect(card.textContent).not.toContain("$0.00");
    expect(rail().textContent).toContain("2.08 machine minutes (estimated)");
    expect(lifecycle().textContent).not.toContain("Rented machine released");

    await unmount();

    // Legacy payload without finished_inferred stays treated as ordinary confirmed settled.
    server({
      details: {
        ...base,
        run: run({
          resources: {
            slot_id: "overflow-0",
            overflow_machine: "sbx-legacy",
            overflow_minutes: 3,
            overflow_usage_pending: false,
            sample_count: 0,
            measurement_source: "sampled_docker_stats",
            sampled: true,
            oom_killed: false,
          },
        }),
        overflow: {
          profile_id: "daytona",
          machine: "sbx-legacy",
          state: "settled",
          usage_pending: false,
          minutes: 3,
          held_minutes: null,
          estimated_usd_micros: 40_000,
          held_usd_micros: null,
          cost_unknown: false,
          overrun: false,
        } as unknown as RunDetails["overflow"],
      },
    });
    await render("/runs/run_a");
    expect(overflowCard()!.textContent).toContain("Final");
    expect(overflowCard()!.textContent).toContain("confirmed deletion");
    expect(lifecycle().textContent).toContain("Rented machine released");
    const legacyCalls = vi.mocked(fetch).mock.calls.length;
    await settle(130_000);
    expect(vi.mocked(fetch).mock.calls.length).toBe(legacyCalls);
  });

  it("bounds slow polling for inferred runs and skips timers on old inferred history while loading fresh on revisit", async () => {
    const details: RunDetails = {
      ...base,
      run: run({
        status: "passed",
        finished_at: "2026-12-10T11:31:00Z", // 29 minutes before mocked system time (12:00:00Z)
        resources: {
          slot_id: "slot-0",
          overflow_machine: null,
          overflow_minutes: 125 / 60,
          overflow_usage_pending: false,
          sample_count: 1,
          measurement_source: "sampled_docker_stats",
          sampled: true,
          oom_killed: false,
        },
      }),
      overflow: {
        profile_id: "backup-daytona",
        machine: null,
        state: "settled",
        usage_pending: false,
        finished_inferred: true,
        minutes: 125 / 60,
        held_minutes: null,
        estimated_usd_micros: 77_778,
        held_usd_micros: null,
        cost_unknown: false,
        overrun: false,
      },
    };
    server({ details });
    await render("/runs/run_a");

    // Two 30 s polls fire at 12:00:30Z and 12:01:00Z (30 min after finished_at), after which polling stops.
    const initialCalls = vi.mocked(fetch).mock.calls.length;
    await settle(65_000);
    expect(vi.mocked(fetch).mock.calls.length).toBe(initialCalls + 2);

    const afterBound = vi.mocked(fetch).mock.calls.length;
    await settle(180_000);
    expect(vi.mocked(fetch).mock.calls.length).toBe(afterBound);

    // Unmount and load an old inferred run (finished 2 hours earlier) with zero background polling.
    await unmount();

    details.run.finished_at = "2026-12-10T09:00:00Z";
    await render("/runs/run_a");
    const oldCalls = vi.mocked(fetch).mock.calls.length;
    await settle(180_000);
    expect(vi.mocked(fetch).mock.calls.length).toBe(oldCalls);

    // A later correction is loaded when the operator revisits the run page.
    await unmount();

    details.overflow = {
      ...details.overflow!,
      machine: "box-revisit",
      finished_inferred: false,
      minutes: 725 / 60,
      estimated_usd_micros: 211_112,
    };
    await render("/runs/run_a");
    expect(overflowCard()!.textContent).toContain("Final");
    expect(prop(overflowCard()!, "Estimated charge")).toBe("$0.211112");
    expect(lifecycle().textContent).toContain("Rented machine released");
  });
});
