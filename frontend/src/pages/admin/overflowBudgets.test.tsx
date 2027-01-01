// @vitest-environment jsdom
// Tests for the Impact page's UTC monthly overflow budgets section and exact numeric formatting.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { createMemoryRouter, Outlet, RouterProvider, type RouteObject } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AppShell } from "../../components/AppShell";
import { type OverflowBudgets } from "../../lib/admin";
import { overflowQuery } from "../../lib/adminQueries";
import { resetCsrfState } from "../../lib/api";
import { resetAppBlock } from "../../lib/auth";
import { LinkProvider } from "../../lib/links";
import { AppRoutesProvider } from "../../lib/nav";
import {
  blockReasonShort,
  blockReasonText,
  formatHours,
  formatPercentUsed,
  formatProviderRate,
  formatRemainingHours,
  formatUsdMicros,
  formatUsdProjection,
  thresholdLabel,
  type OverflowBlockReason,
} from "../overflowFormat";
import { createRouterLink } from "../../lib/routerLink";
import { resetToasts } from "../../lib/toasts";
import { Component as ImpactPage } from "./Impact";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

const IMPACT_DATA = {
  days: 30,
  since: "2026-11-10T00:00:00Z",
  slot_count: 2,
  waits: { runs: 4, average_seconds: 12, median_seconds: 10, p95_seconds: 25, max_seconds: 30, waited_over_minute: 0 },
  full_capacity_seconds: 60,
  full_capacity_share: 0.1,
  waiting_seconds: 15,
  replaced_runs: 0,
  reused_runs: 1,
  cost: { configured: false, rate_per_minute: null, repo_ids: [], runs: 0, jobs: 0, minutes: 0, cost: null, repos: [] },
  window_choices: [7, 30, 90, 365],
  repos: [{ id: 1, name: "api" }],
};

function budgets(overrides: Partial<OverflowBudgets> = {}): OverflowBudgets {
  return {
    enabled: true,
    period_start: "2026-12-01T00:00:00Z",
    next_reset: "2027-01-01T00:00:00Z",
    as_of: "2026-12-15T12:00:00Z",
    server: {
      after_seconds: 120,
      has_quote: true,
      paused: false,
      max_machines: 4,
      active_machines: 1,
      available_machines: 3,
      has_active_hold: true,
      pending_requested_leases: 1,
      unknown_cost_leases: 0,
      unknown_cost_hours: 0,
      hours: {
        limit_hours: 100,
        settled_hours: 50,
        held_hours: 0.25,
        total_hours: 50.25,
        remaining_hours: 49.75,
        projected_month_end_hours: 106.5,
        percent_used: 50.25,
        threshold_state: "warning_50",
      },
      usd: {
        limit_usd_micros: 60_000_000,
        settled_usd_micros: 48_000_000,
        held_usd_micros: 120_000,
        total_usd_micros: 48_120_000,
        remaining_usd_micros: 11_880_000,
        projected_month_end_usd_micros: 99_500_000,
        percent_used: 80.2,
        threshold_state: "warning_80",
        has_unknown_cost: false,
      },
      can_accept_new: true,
      block_reason: null,
    },
    profiles: [
      {
        id: "primary-daytona",
        adapter: "daytona",
        priority: 1,
        has_quote: true,
        usd_per_hour_micros: 400_000,
        usd_per_start_micros: 20_000,
        paused: false,
        effectively_paused: false,
        max_machines: 2,
        active_machines: 1,
        available_machines: 1,
        has_active_hold: true,
        pending_requested_leases: 1,
        unknown_cost_leases: 0,
        unknown_cost_hours: 0,
        hours: {
          limit_hours: 50,
          settled_hours: 10,
          held_hours: 0.25,
          total_hours: 10.25,
          remaining_hours: 39.75,
          projected_month_end_hours: 21.5,
          percent_used: 20.5,
          threshold_state: "ok",
        },
        usd: {
          limit_usd_micros: 20_000_000,
          settled_usd_micros: 19_760_001,
          held_usd_micros: 120_000,
          total_usd_micros: 19_880_001,
          remaining_usd_micros: 119_999,
          projected_month_end_usd_micros: 50_336_422,
          percent_used: 99.4,
          threshold_state: "warning_80",
          has_unknown_cost: false,
        },
        can_accept_new: true,
        block_reason: null,
      },
      {
        id: "backup-daytona",
        adapter: "daytona",
        priority: 2,
        has_quote: false,
        usd_per_hour_micros: null,
        usd_per_start_micros: null,
        paused: false,
        effectively_paused: false,
        max_machines: 2,
        active_machines: 0,
        available_machines: 2,
        has_active_hold: false,
        pending_requested_leases: 0,
        unknown_cost_leases: 0,
        unknown_cost_hours: 0,
        hours: {
          limit_hours: null,
          settled_hours: 2,
          held_hours: 0,
          total_hours: 2,
          remaining_hours: null,
          projected_month_end_hours: 4,
          percent_used: null,
          threshold_state: "unlimited",
        },
        usd: {
          limit_usd_micros: null,
          settled_usd_micros: 0,
          held_usd_micros: 0,
          total_usd_micros: 0,
          remaining_usd_micros: null,
          projected_month_end_usd_micros: null,
          percent_used: null,
          threshold_state: "no_quote",
          has_unknown_cost: false,
        },
        can_accept_new: true,
        block_reason: null,
      },
    ],
    removed_profiles: [],
    ...overrides,
  };
}

let root: Root | null = null;
let container: HTMLElement | null = null;
let activeClient: QueryClient | null = null;

async function unmountImpact() {
  const currentRoot = root;
  const currentContainer = container;
  const currentClient = activeClient;
  root = null;
  container = null;
  activeClient = null;
  if (currentRoot) await act(async () => currentRoot.unmount());
  currentClient?.clear();
  currentContainer?.remove();
}

async function flush(times = 6) {
  for (let i = 0; i < times; i++) {
    await act(async () => {
      await new Promise((r) => setTimeout(r, 0));
    });
  }
}

async function mountImpact(initialEntry = "/impact") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const routes = [{ path: "/impact", Component: ImpactPage }];
  const router = createMemoryRouter(routes, { initialEntries: [initialEntry] });
  const Link = createRouterLink(routes, async () => {});
  const el = document.createElement("div");
  container = el;
  activeClient = client;
  document.body.append(el);
  root = createRoot(el);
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
  await flush();
  return { client, el };
}

async function mountInShell(initialEntry = "/runs/1") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const routes: RouteObject[] = [
    {
      path: "/",
      Component: AppShell,
      children: [
        {
          Component: Outlet,
          children: [
            { path: "runs/1", Component: () => <h1>Run 1</h1> },
            { path: "impact", Component: ImpactPage },
          ],
        },
      ],
    },
  ];
  const router = createMemoryRouter(routes, { initialEntries: [initialEntry] });
  const Link = createRouterLink(routes, async () => {});
  const el = document.createElement("div");
  container = el;
  activeClient = client;
  document.body.append(el);
  root = createRoot(el);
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
  await flush();
  return { client, router, el };
}

function stubApi(
  handler: (method: string, url: string, body: string) => Response | Promise<Response>,
) {
  const requests: Array<{ method: string; url: string; body: string }> = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: string, init: RequestInit = {}) => {
      const method = (init.method ?? "GET").toUpperCase();
      const body = typeof init.body === "string" ? init.body : "";
      requests.push({ method, url: input, body });
      if (input === "/admin/api/session") {
        return json({ csrf_token: "csrf-1", password_login: false, version: "1", build_id: null });
      }
      if (input === "/admin/api/shell") {
        return json({ repos: [], counts: { runs: 0, needs_you: 0, needs_you_failed: false, repos: 0, active_tokens: 0, blocked_requests: 0 } });
      }
      if (input === "/admin/api/impact?days=30") return json(IMPACT_DATA);
      return handler(method, input, body);
    }),
  );
  return requests;
}

beforeEach(() => {
  resetCsrfState();
  resetAppBlock();
  resetToasts();
});

afterEach(async () => {
  await unmountImpact();
  vi.unstubAllGlobals();
});

describe("overflow numeric formatting", () => {
  it("formats microdollars exactly without rounding remainders up to misleading cents", () => {
    expect(formatUsdMicros(0)).toBe("$0.00");
    expect(formatUsdMicros(120_000)).toBe("$0.12");
    expect(formatUsdMicros(119_999)).toBe("$0.119999");
    expect(formatUsdMicros(53_334)).toBe("$0.053334");
    expect(formatUsdMicros(5_000)).toBe("$0.005");
    expect(formatUsdMicros(1)).toBe("$0.000001");
    expect(formatUsdMicros(50_336_422)).toBe("$50.336422");
    expect(formatUsdMicros(1_000_000_000_000)).toBe("$1,000,000.00");
  });

  it("rounds month-end USD projections to cents without rounding exact accounting helpers", () => {
    expect(formatUsdProjection(0)).toBe("$0.00");
    expect(formatUsdProjection(1)).toBe("<$0.01");
    expect(formatUsdProjection(9_999)).toBe("<$0.01");
    expect(formatUsdProjection(10_000)).toBe("~$0.01");
    expect(formatUsdProjection(50_334_999)).toBe("~$50.33");
    expect(formatUsdProjection(50_335_000)).toBe("~$50.34");
    expect(formatUsdProjection(50_336_422)).toBe("~$50.34");
    expect(formatUsdProjection(99_500_000)).toBe("~$99.50");
    expect(formatUsdProjection(1_000_000_000_000)).toBe("~$1,000,000.00");
    expect(blockReasonShort(null)).toBe("Within limits");
  });

  it("never displays a missing price as $0", () => {
    expect(formatProviderRate(null, null)).toBe("No price configured");
    expect(formatProviderRate(0, 0)).toBe("$0.00/h");
    expect(formatProviderRate(400_000, null)).toBe("$0.40/h");
    expect(formatProviderRate(400_000, 0)).toBe("$0.40/h");
    expect(formatProviderRate(400_000, 20_000)).toBe("$0.40/h + $0.02/start");
  });

  it("formats machine hours and percentages without overstating remaining room", () => {
    expect(formatHours(0)).toBe("0 h");
    expect(formatHours(0.004)).toBe("< 0.01 h");
    expect(formatHours(100)).toBe("100 h");
    expect(formatRemainingHours(0.1999)).toBe("0.19 h");
    expect(formatRemainingHours(0.004)).toBe("< 0.01 h");
    expect(formatPercentUsed(0)).toBe("0%");
    expect(formatPercentUsed(0.4)).toBe("< 1%");
    expect(formatPercentUsed(99.99)).toBe("99%");
    expect(formatPercentUsed(100)).toBe("100%");
    expect(thresholdLabel("exhausted", true)).toBe("Zero cap");
    expect(thresholdLabel("exhausted", false)).toBe("100% cap reached");
  });

  it("explains monthly budget blocks across any UTC month a reservation touches", () => {
    const monthlyReasons: readonly OverflowBlockReason[] = [
      "global_hours_exhausted",
      "profile_hours_exhausted",
      "global_hours_insufficient",
      "profile_hours_insufficient",
      "global_usd_unknown",
      "profile_usd_unknown",
      "global_usd_exhausted",
      "profile_usd_exhausted",
      "global_usd_insufficient",
      "profile_usd_insufficient",
    ];
    for (const reason of monthlyReasons) {
      const text = blockReasonText(reason);
      expect(text, reason).not.toBeNull();
      expect(text, reason).toContain("this UTC month or next month");
      expect(text, reason).toContain("Reservations must fit every UTC month they touch.");
      expect(text, reason).not.toMatch(/\b(?:for|in) this UTC month\./);
    }
  });
});

describe("Impact page overflow budgets section", () => {
  it("stays hidden when overflow is disabled", async () => {
    stubApi((_method, url) => {
      if (url === "/admin/api/overflow") {
        return json({
          enabled: false,
          period_start: "2026-12-01T00:00:00Z",
          next_reset: "2027-01-01T00:00:00Z",
          as_of: "2026-12-15T12:00:00Z",
          server: null,
          profiles: [],
          removed_profiles: [],
        });
      }
      return json({ detail: "Not found", code: "not_found" }, 404);
    });
    const { el } = await mountImpact();
    expect(el.textContent).toContain("Queue and capacity");
    expect(el.textContent).not.toContain("Overflow rental budgets");
  });

  it("shows UTC period, separate USD and hour meters, exact remainders, missing prices, unknown cost, and removed profiles", async () => {
    const data = budgets({
      removed_profiles: [
        {
          profile_id: "retired-daytona",
          active_machines: 0,
          settled_hours: 1.5,
          held_hours: 0,
          total_hours: 1.5,
          settled_usd_micros: 0,
          held_usd_micros: 0,
          total_usd_micros: 0,
          pending_requested_leases: 0,
          unknown_cost_leases: 2,
          unknown_cost_hours: 1.5,
        },
        {
          profile_id: "retired-mixed",
          active_machines: 0,
          settled_hours: 1.05,
          held_hours: 0,
          total_hours: 1.05,
          settled_usd_micros: 40_000,
          held_usd_micros: 0,
          total_usd_micros: 40_000,
          pending_requested_leases: 0,
          unknown_cost_leases: 1,
          unknown_cost_hours: 1,
        },
      ],
    });
    data.server!.unknown_cost_leases = 2;
    data.server!.unknown_cost_hours = 1.5;
    data.server!.usd.has_unknown_cost = true;
    data.server!.usd.threshold_state = "unknown_blocked";
    data.server!.usd.remaining_usd_micros = null;
    data.server!.usd.projected_month_end_usd_micros = null;
    data.server!.usd.percent_used = null;
    data.server!.can_accept_new = false;
    data.server!.block_reason = "global_usd_unknown";

    stubApi((_method, url) => {
      if (url === "/admin/api/overflow") return json(data);
      return json({ detail: "Not found", code: "not_found" }, 404);
    });

    const { el } = await mountImpact();
    const section = el.querySelector<HTMLElement>('section#overflow-budgets[aria-labelledby="impact-overflow-title"]')!;
    expect(section).not.toBeNull();
    expect(section.textContent).toContain("December 2026 UTC");
    expect(section.textContent).toContain("2027-01-01 00:00 UTC");
    expect(section.textContent).toContain("independently of the historical period above");

    // Server USD blocked by unknown cost shows priced subtotals honestly, server hours at 50% warning.
    const serverUsd = section.querySelector<HTMLElement>('[aria-label="Server estimated USD budget"]')!;
    expect(serverUsd.textContent).toContain("Blocked (unpriced usage)");
    expect(serverUsd.textContent).toContain("$48.00 priced");
    expect(serverUsd.textContent).toContain("$0.12 priced (1 open request)");
    expect(serverUsd.textContent).toContain("Dollar totals exclude 2 unpriced leases (1.5 h) with unknown cost.");
    const serverHours = section.querySelector<HTMLElement>('[aria-label="Server machine-hour budget"]')!;
    expect(serverHours.textContent).toContain("50% warning");
    expect(serverHours.textContent).toContain("49.75 h remaining");
    expect(serverHours.textContent).toContain("106.5 h");
    const serverMachines = section.querySelector<HTMLElement>('[aria-label="Server overflow machines"]')!;
    expect(serverMachines.textContent).toContain("Unused machine slots");
    expect(serverMachines.textContent).not.toContain("Available slots");

    // Primary profile shows exact $0.119999 remainder, rounded projection ~$50.34, and 80% warning.
    const primary = section.querySelector<HTMLElement>('[data-profile-id="primary-daytona"]')!;
    expect(primary.textContent).toContain("#1");
    expect(primary.textContent).toContain("Within limits");
    expect(primary.textContent).not.toContain("Accepting");
    expect(primary.textContent).toContain("1 unused in provider cap");
    expect(primary.textContent).not.toContain("1 available");
    expect(primary.textContent).toContain("$0.40/h + $0.02/start");
    expect(primary.textContent).toContain("$0.119999 remaining");
    expect(primary.textContent).toContain("~$50.34");
    expect(primary.textContent).not.toContain("$50.336422");
    expect(primary.textContent).toContain("80% warning");
    expect(primary.textContent).toContain("99% of $20.00 cap");
    expect(primary.textContent).toContain("Active hold");

    // Backup profile has no price and no hour cap: never shows $0.00.
    const backup = section.querySelector<HTMLElement>('[data-profile-id="backup-daytona"]')!;
    expect(backup.textContent).toContain("#2");
    expect(backup.textContent).toContain("Within limits");
    expect(backup.textContent).toContain("2 unused in provider cap");
    expect(backup.textContent).not.toContain("2 available");
    expect(backup.textContent).toContain("No price configured");
    expect(backup.textContent).toContain("No cap");
    expect(backup.textContent).not.toContain("$0.00");

    // Removed profile usage stays visible and distinguishes unknown vs priced subtotals.
    expect(section.textContent).toContain("Removed profiles in this UTC month");
    expect(section.textContent).toContain("retired-daytona");
    expect(section.textContent).toContain("Unknown (2 unpriced leases, 1.5 h)");
    expect(section.textContent).toContain("retired-mixed");
    expect(section.textContent).toContain("At least $0.04 priced (+ 1 unpriced lease, 1 h)");
  });

  it("distinguishes unknown cost and priced subtotals when USD cap is absent after migration", async () => {
    const base = budgets();
    const unpricedOnly: OverflowBudgets = {
      ...base,
      server: {
        ...base.server!,
        active_machines: 0,
        available_machines: 4,
        has_active_hold: false,
        pending_requested_leases: 0,
        unknown_cost_leases: 1,
        unknown_cost_hours: 1,
        hours: {
          limit_hours: 100,
          settled_hours: 1,
          held_hours: 0,
          total_hours: 1,
          remaining_hours: 99,
          projected_month_end_hours: 2,
          percent_used: 1,
          threshold_state: "ok",
        },
        usd: {
          limit_usd_micros: null,
          settled_usd_micros: 0,
          held_usd_micros: 0,
          total_usd_micros: 0,
          remaining_usd_micros: null,
          projected_month_end_usd_micros: null,
          percent_used: null,
          threshold_state: "unlimited",
          has_unknown_cost: true,
        },
        can_accept_new: true,
        block_reason: null,
      },
      profiles: [
        {
          ...base.profiles[0]!,
          id: "daytona",
          active_machines: 0,
          available_machines: 2,
          has_active_hold: false,
          pending_requested_leases: 0,
          unknown_cost_leases: 1,
          unknown_cost_hours: 1,
          hours: {
            limit_hours: 100,
            settled_hours: 1,
            held_hours: 0,
            total_hours: 1,
            remaining_hours: 99,
            projected_month_end_hours: 2,
            percent_used: 1,
            threshold_state: "ok",
          },
          usd: {
            limit_usd_micros: null,
            settled_usd_micros: 0,
            held_usd_micros: 0,
            total_usd_micros: 0,
            remaining_usd_micros: null,
            projected_month_end_usd_micros: null,
            percent_used: null,
            threshold_state: "unlimited",
            has_unknown_cost: true,
          },
        },
      ],
    };

    stubApi((_method, url) => {
      if (url === "/admin/api/overflow") return json(unpricedOnly);
      return json({ detail: "Not found", code: "not_found" }, 404);
    });

    const first = await mountImpact();
    for (const label of ["Server estimated USD budget", "daytona estimated USD budget"]) {
      const meter = first.el.querySelector<HTMLElement>(`[aria-label="${label}"]`)!;
      expect(meter.querySelector(".act-ov-val")!.textContent).toBe("Unknown");
      expect(meter.textContent).not.toContain("$0.00 used");
      const values = [...meter.querySelectorAll("dd")].map((d) => d.textContent);
      expect(values).toEqual(["No cap", "Unknown", "$0.00", "Unavailable (unpriced usage)"]);
      expect(meter.textContent).toContain("Dollar totals exclude 1 unpriced lease (1 h) with unknown cost.");
    }
    await unmountImpact();

    // After adding one known $0.04 settled lease, headline and settled state the priced subtotal.
    const mixed: OverflowBudgets = {
      ...unpricedOnly,
      server: {
        ...unpricedOnly.server!,
        hours: { ...unpricedOnly.server!.hours, settled_hours: 1.05, total_hours: 1.05 },
        usd: { ...unpricedOnly.server!.usd, settled_usd_micros: 40_000, total_usd_micros: 40_000 },
      },
      profiles: [
        {
          ...unpricedOnly.profiles[0]!,
          hours: { ...unpricedOnly.profiles[0]!.hours, settled_hours: 1.05, total_hours: 1.05 },
          usd: { ...unpricedOnly.profiles[0]!.usd, settled_usd_micros: 40_000, total_usd_micros: 40_000 },
        },
      ],
    };

    stubApi((_method, url) => {
      if (url === "/admin/api/overflow") return json(mixed);
      return json({ detail: "Not found", code: "not_found" }, 404);
    });

    const second = await mountImpact();
    for (const label of ["Server estimated USD budget", "daytona estimated USD budget"]) {
      const meter = second.el.querySelector<HTMLElement>(`[aria-label="${label}"]`)!;
      expect(meter.querySelector(".act-ov-val")!.textContent).toBe("At least $0.04 priced");
      expect(meter.textContent).not.toContain("$0.04 used");
      const values = [...meter.querySelectorAll("dd")].map((d) => d.textContent);
      expect(values).toEqual(["No cap", "$0.04 priced", "$0.00", "Unavailable (unpriced usage)"]);
      expect(meter.textContent).toContain("Dollar totals exclude 1 unpriced lease (1 h) with unknown cost.");
    }
    await unmountImpact();

    // An unpriced open hold marks Held as Unknown without claiming $0.00, and no-price never prints $0.00.
    const unpricedHeld: OverflowBudgets = {
      ...unpricedOnly,
      server: {
        ...unpricedOnly.server!,
        has_active_hold: true,
        pending_requested_leases: 1,
        hours: { ...unpricedOnly.server!.hours, settled_hours: 0, held_hours: 0.25, total_hours: 0.25 },
        unknown_cost_hours: 0.25,
      },
      profiles: [
        {
          ...unpricedOnly.profiles[0]!,
          has_quote: false,
          usd_per_hour_micros: null,
          usd_per_start_micros: null,
          has_active_hold: true,
          pending_requested_leases: 1,
          hours: { ...unpricedOnly.profiles[0]!.hours, settled_hours: 0, held_hours: 0.25, total_hours: 0.25 },
          unknown_cost_hours: 0.25,
          usd: { ...unpricedOnly.profiles[0]!.usd, threshold_state: "no_quote" },
        },
      ],
    };
    stubApi((_method, url) => {
      if (url === "/admin/api/overflow") return json(unpricedHeld);
      return json({ detail: "Not found", code: "not_found" }, 404);
    });
    const third = await mountImpact();
    const serverHeld = third.el.querySelector<HTMLElement>('[aria-label="Server estimated USD budget"]')!;
    expect([...serverHeld.querySelectorAll("dd")].map((d) => d.textContent)).toEqual([
      "No cap",
      "$0.00",
      "Unknown (1 open request)",
      "Unavailable (unpriced usage)",
    ]);
    const noQuoteHeld = third.el.querySelector<HTMLElement>('[aria-label="daytona estimated USD budget"]')!;
    expect(noQuoteHeld.querySelector(".act-ov-val")!.textContent).toBe("Unknown");
    expect([...noQuoteHeld.querySelectorAll("dd")].map((d) => d.textContent)).toEqual([
      "No cap",
      "No price",
      "Unknown (1 open request)",
      "Unavailable (unpriced usage)",
    ]);
    expect(noQuoteHeld.textContent).not.toContain("$0.00");
  });

  it("scrolls and focuses the overflow budgets heading when opened with #overflow-budgets", async () => {
    const scrollSpy = vi.fn();
    HTMLElement.prototype.scrollIntoView = scrollSpy;
    stubApi((_method, url) => {
      if (url === "/admin/api/overflow") return json(budgets());
      return json({ detail: "Not found", code: "not_found" }, 404);
    });
    try {
      const { el } = await mountImpact("/impact#overflow-budgets");
      expect(scrollSpy).toHaveBeenCalledTimes(1);
      expect(scrollSpy).toHaveBeenCalledWith({ block: "start", behavior: "auto" });
      const heading = el.querySelector<HTMLElement>("#impact-overflow-title");
      expect(heading).not.toBeNull();
      expect(heading?.getAttribute("tabindex")).toBe("-1");
      expect(document.activeElement).toBe(heading);
    } finally {
      Reflect.deleteProperty(HTMLElement.prototype, "scrollIntoView");
    }
  });

  it("focuses the overflow heading after AppShell route focus on cached visits without breaking ordinary routes or polling", async () => {
    const scrollSpy = vi.fn();
    HTMLElement.prototype.scrollIntoView = scrollSpy;
    let overflowFetches = 0;
    stubApi((_method, url) => {
      if (url === "/admin/api/overflow") {
        overflowFetches += 1;
        return json(budgets());
      }
      return json({ detail: "Not found", code: "not_found" }, 404);
    });
    try {
      const { client, router, el } = await mountInShell("/runs/1");

      // First visit from a run page to /impact#overflow-budgets lands focus on the section heading.
      await act(async () => {
        await router.navigate("/impact#overflow-budgets");
      });
      await flush();
      expect(document.activeElement?.id).toBe("impact-overflow-title");
      expect(scrollSpy).toHaveBeenCalledTimes(1);
      expect(overflowFetches).toBe(1);

      // Polling updates must not steal focus from a control inside the section.
      const globalBtn = [...el.querySelectorAll("button")].find((b) => /all overflow/i.test(b.textContent ?? ""))!;
      globalBtn.focus();
      await act(async () => {
        await client.refetchQueries({ queryKey: overflowQuery.queryKey });
      });
      await flush();
      expect(overflowFetches).toBe(2);
      expect(document.activeElement).toBe(globalBtn);

      // Going back and opening again with cached Impact and overflow data still lands on #impact-overflow-title.
      await act(async () => {
        await router.navigate("/runs/1");
      });
      await flush();
      expect(document.activeElement?.tagName).toBe("H1");

      await act(async () => {
        await router.navigate("/impact#overflow-budgets");
      });
      await flush();
      expect(document.activeElement?.id).toBe("impact-overflow-title");
      expect(scrollSpy).toHaveBeenCalledTimes(2);

      // Ordinary navigation to /impact without an overflow hash preserves h1 focus.
      await act(async () => {
        await router.navigate("/runs/1");
      });
      await flush();
      await act(async () => {
        await router.navigate("/impact");
      });
      await flush();
      expect(document.activeElement?.tagName).toBe("H1");
      expect(document.activeElement?.textContent).toBe("Impact");
      expect(scrollSpy).toHaveBeenCalledTimes(2);
    } finally {
      Reflect.deleteProperty(HTMLElement.prototype, "scrollIntoView");
    }
  });

  it("does not steal focus if the user moves on while a slow overflow request is loading", async () => {
    const scrollSpy = vi.fn();
    HTMLElement.prototype.scrollIntoView = scrollSpy;
    let resolveOverflow!: (response: Response) => void;
    const overflowPromise = new Promise<Response>((resolve) => {
      resolveOverflow = resolve;
    });
    stubApi((_method, url) => {
      if (url === "/admin/api/overflow") return overflowPromise;
      return json({ detail: "Not found", code: "not_found" }, 404);
    });
    try {
      const { el } = await mountImpact("/impact#overflow-budgets");
      const daysSelect = el.querySelector<HTMLSelectElement>("#impact-days")!;
      daysSelect.focus();
      expect(document.activeElement).toBe(daysSelect);

      resolveOverflow(json(budgets()));
      await flush();
      expect(el.querySelector("#impact-overflow-title")).not.toBeNull();
      expect(document.activeElement).toBe(daysSelect);
      expect(scrollSpy).not.toHaveBeenCalled();
    } finally {
      resolveOverflow(json(budgets()));
      Reflect.deleteProperty(HTMLElement.prototype, "scrollIntoView");
    }
  });

  it("keeps current-month remainders clear when a UTC month-boundary hold exhausts next month", async () => {
    const boundary = budgets({
      period_start: "2026-12-01T00:00:00Z",
      next_reset: "2027-01-01T00:00:00Z",
      as_of: "2026-12-31T23:59:15Z",
    });
    boundary.server!.usd = {
      ...boundary.server!.usd,
      limit_usd_micros: 93_334,
      settled_usd_micros: 0,
      held_usd_micros: 26_667,
      total_usd_micros: 26_667,
      remaining_usd_micros: 66_667,
      percent_used: 28.57,
      threshold_state: "ok",
    };
    boundary.server!.can_accept_new = false;
    boundary.server!.block_reason = "global_usd_exhausted";
    boundary.profiles[0]!.usd = {
      ...boundary.profiles[0]!.usd,
      limit_usd_micros: 93_334,
      settled_usd_micros: 0,
      held_usd_micros: 26_667,
      total_usd_micros: 26_667,
      remaining_usd_micros: 66_667,
      percent_used: 28.57,
      threshold_state: "ok",
    };
    boundary.profiles[0]!.can_accept_new = false;
    boundary.profiles[0]!.block_reason = "profile_usd_exhausted";

    stubApi((_method, url) => {
      if (url === "/admin/api/overflow") return json(boundary);
      return json({ detail: "Not found", code: "not_found" }, 404);
    });

    const { el } = await mountImpact();
    const section = el.querySelector<HTMLElement>("#overflow-budgets")!;
    expect(section.textContent).toContain("December 2026 UTC");
    expect(section.textContent).toContain("$0.066667 remaining");
    expect(section.textContent).toContain(
      "The server monthly USD cap has been reached in this UTC month or next month. Reservations must fit every UTC month they touch.",
    );
    expect(section.textContent).toContain(
      "This provider's monthly USD cap has been reached in this UTC month or next month. Reservations must fit every UTC month they touch.",
    );
    expect(section.textContent).not.toContain("for this UTC month.");
  });

  it("pauses and resumes global overflow and individual profiles while preserving focus and showing errors", async () => {
    let current = budgets();
    let failNext = false;
    const requests = stubApi((method, url, body) => {
      if (method === "GET" && url === "/admin/api/overflow") return json(current);
      if (method === "PUT" && url === "/admin/api/overflow/pause") {
        if (failNext) {
          failNext = false;
          return json({ detail: "Server temporarily unavailable", code: "server_error" }, 500);
        }
        const { paused } = JSON.parse(body) as { paused: boolean };
        current = {
          ...current,
          server: { ...current.server!, paused, can_accept_new: !paused, block_reason: paused ? "global_paused" : null },
          profiles: current.profiles.map((p) => ({
            ...p,
            effectively_paused: paused || p.paused,
            can_accept_new: !(paused || p.paused),
            block_reason: paused ? "global_paused" : p.paused ? "profile_paused" : null,
          })),
        };
        return json(current);
      }
      if (method === "PUT" && url === "/admin/api/overflow/profiles/primary-daytona/pause") {
        const { paused } = JSON.parse(body) as { paused: boolean };
        current = {
          ...current,
          profiles: current.profiles.map((p) =>
            p.id === "primary-daytona"
              ? {
                  ...p,
                  paused,
                  effectively_paused: current.server!.paused || paused,
                  // Even when resumed, keep exhausted cap blocking if cap is reached.
                  can_accept_new: false,
                  block_reason: paused ? "profile_paused" : "profile_usd_exhausted",
                  usd: { ...p.usd, threshold_state: "exhausted", remaining_usd_micros: 0, percent_used: 100 },
                }
              : p,
          ),
        };
        return json(current);
      }
      return json({ detail: "Not found", code: "not_found" }, 404);
    });

    const { el } = await mountImpact();
    const globalBtn = () =>
      [...el.querySelectorAll("button")].find((b) => /all overflow/i.test(b.textContent ?? ""))!;
    const primaryBtn = () =>
      el.querySelector<HTMLButtonElement>('button[aria-label*="primary-daytona"]')!;

    // Pause all overflow.
    globalBtn().focus();
    await act(async () => globalBtn().click());
    await flush();
    expect(requests.some((r) => r.method === "PUT" && r.url === "/admin/api/overflow/pause" && r.body === '{"paused":true}')).toBe(true);
    expect(globalBtn().textContent).toBe("Resume all overflow");
    expect(document.activeElement).toBe(globalBtn());
    expect(el.textContent).toContain("Paused (all overflow)");

    // Failed resume shows ActionError without losing button focus or faking resumed state.
    failNext = true;
    await act(async () => globalBtn().click());
    await flush();
    expect(el.querySelector('[role="alert"]')?.textContent).toContain("Server temporarily unavailable");
    expect(globalBtn().textContent).toBe("Resume all overflow");
    expect(document.activeElement).toBe(globalBtn());

    // Succeed resuming global overflow, then pause & resume primary profile (remains cap-blocked).
    await act(async () => globalBtn().click());
    await flush();
    expect(globalBtn().textContent).toBe("Pause all overflow");

    primaryBtn().focus();
    await act(async () => primaryBtn().click());
    await flush();
    expect(primaryBtn().textContent).toBe("Resume");
    expect(document.activeElement).toBe(primaryBtn());

    await act(async () => primaryBtn().click());
    await flush();
    expect(primaryBtn().textContent).toBe("Pause");
    const primaryRow = el.querySelector<HTMLElement>('[data-profile-id="primary-daytona"]')!;
    expect(primaryRow.textContent).toContain("USD cap reached");
    expect(primaryRow.textContent).toContain("100% cap reached");
  });

  it("renders a retryable error state when the overflow endpoint fails", async () => {
    let calls = 0;
    stubApi((_method, url) => {
      if (url === "/admin/api/overflow") {
        calls += 1;
        if (calls === 1) return json({ detail: "Database busy", code: "server_error" }, 500);
        return json(budgets());
      }
      return json({ detail: "Not found", code: "not_found" }, 404);
    });
    const { el } = await mountImpact();
    expect(el.textContent).toContain("Queue and capacity");
    expect(el.textContent).toContain("Konro had a problem");
    expect(el.textContent).toContain("The server couldn't answer");
    const retry = [...el.querySelectorAll("button")].find((b) => b.textContent?.trim() === "Try again")!;
    expect(retry).toBeDefined();
    await act(async () => retry.click());
    await flush();
    expect(el.textContent).toContain("December 2026 UTC");
  });
});
