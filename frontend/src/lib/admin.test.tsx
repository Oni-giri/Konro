// @vitest-environment jsdom
import { defaultScheduler, notifyManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { createMemoryRouter, RouterProvider } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Component as BackupPage } from "../pages/admin/Backup";
import { Component as GitHubPage } from "../pages/admin/GitHub";
import { Component as ImpactPage } from "../pages/admin/Impact";
import { Component as TokensPage } from "../pages/admin/Tokens";
import {
  activityHref,
  activityParams,
  backupInProgress,
  formatBytes,
  formatRate,
  formatWait,
  githubQuery,
  impactDays,
  impactQuery,
  lastActivityOffset,
  tokensQuery,
  wholeOrBlank,
} from "./admin";
import { resetCsrfState } from "./api";
import { resetAppBlock } from "./auth";
import { resetToasts, toastItems } from "./toasts";
import { NewTokenElsewhere } from "../components/NewToken";
import { LiveRouter } from "./nav";
import { doneWithNewToken, forgetNewTokens } from "./newToken";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

describe("formatting", () => {
  it("waits", () => {
    expect(formatWait(0)).toBe("0 s");
    expect(formatWait(42.4)).toBe("42 s");
    expect(formatWait(59.5)).toBe("1 min 0 s");
    expect(formatWait(185)).toBe("3 min 5 s");
    expect(formatWait(3725)).toBe("1 h 2 min");
    expect(formatWait(90061)).toBe("25 h 1 min");
  });

  it("sizes", () => {
    expect(formatBytes(0)).toBe("0 B");
    expect(formatBytes(512)).toBe("512 B");
    expect(formatBytes(1536)).toBe("1.5 KB");
    expect(formatBytes(3.25 * 1024 * 1024)).toBe("3.2 MB");
    expect(formatBytes(5 * 1024 ** 4)).toBe("5120.0 GB");
  });

  it("rates like Python's %g", () => {
    expect(formatRate(0.008)).toBe("0.008");
    expect(formatRate(0.0125)).toBe("0.0125");
    expect(formatRate(1)).toBe("1");
    expect(formatRate(0)).toBe("0");
    expect(formatRate(0.00001)).toBe("1e-05");
    expect(formatRate(1234567)).toBe("1.23457e+06");
    expect(formatRate(0.1 + 0.2)).toBe("0.3");
  });
});

describe("address parameters", () => {
  it("activity limit, offset and view are clamped to what the server takes", () => {
    const p = (q: string) => activityParams(new URLSearchParams(q));
    expect(p("")).toEqual({ limit: 200, offset: 0, view: "table" });
    expect(p("limit=50&offset=100&view=feed")).toEqual({ limit: 50, offset: 100, view: "feed" });
    expect(p("limit=0&offset=-5")).toEqual({ limit: 1, offset: 0, view: "table" });
    expect(p("limit=99999&offset=abc&view=x")).toEqual({ limit: 1000, offset: 0, view: "table" });
    expect(p("limit=1e3&offset=2.5")).toEqual({ limit: 200, offset: 0, view: "table" });
  });

  it("activity links leave defaults out", () => {
    expect(activityHref({ limit: 200, offset: 0, view: "table" })).toBe("/activity");
    expect(activityHref({ limit: 50, offset: 100, view: "feed" })).toBe("/activity?limit=50&offset=100&view=feed");
    expect(activityHref({ limit: 200, offset: 200, view: "table" })).toBe("/activity?offset=200");
  });

  it("the last page of the log", () => {
    expect(lastActivityOffset(0, 200)).toBe(0);
    expect(lastActivityOffset(200, 200)).toBe(0);
    expect(lastActivityOffset(201, 200)).toBe(200);
    expect(lastActivityOffset(450, 100)).toBe(400);
  });

  it("impact days", () => {
    expect(impactDays(new URLSearchParams(""))).toBe(30);
    expect(impactDays(new URLSearchParams("days=7"))).toBe(7);
    expect(impactDays(new URLSearchParams("days=x"))).toBe(30);
  });

  it("whole numbers or blank", () => {
    expect(wholeOrBlank("")).toBeNull();
    expect(wholeOrBlank("  ")).toBeNull();
    expect(wholeOrBlank("12")).toBe(12);
    expect(wholeOrBlank("-3")).toBe(-3);
    expect(wholeOrBlank("1.5")).toBe("1.5");
    expect(wholeOrBlank("1e3")).toBe(1000); // a browser's number field accepts it
    expect(wholeOrBlank("abc")).toBe("abc");
    expect(wholeOrBlank("99999999999999999999")).toBe("99999999999999999999");
  });
});

describe("the backup's busy state", () => {
  it("shows busy until the server says it's done, or briefly for a quick backup", () => {
    expect(backupInProgress(false, null, false, 0)).toBe(false);
    expect(backupInProgress(true, null, false, 0)).toBe(true);
    expect(backupInProgress(false, 1000, false, 1500)).toBe(true); // just sent
    expect(backupInProgress(false, 1000, false, 3500)).toBe(false); // quick backup, done
    expect(backupInProgress(false, 1000, true, 1500)).toBe(false); // was busy, now done
    expect(backupInProgress(true, 1000, true, 9000)).toBe(true);
  });
});

// ---- Secrets stay in the page ----

const NEW_TOKEN = "actci_SECRETVALUEdoNotKeep0123456789abcdef";
const READ_TOKEN = "github_pat_READsecret_0123456789";
const STATUS_TOKEN = "github_pat_STATUSsecret_0123456789";
const WEBHOOK_SECRET = "webhook-SECRET-0123456789";

const TOKEN_ROW = {
  id: 7,
  name: "ci-bot",
  role: "operator",
  token_prefix: "actci_SECR",
  created_at: "2026-12-10T00:00:00Z",
  last_used_at: null,
  revoked_at: null,
  max_active_runs: 2,
  queue_priority: 1,
};
const LIMITS = { max_active_runs_max: 1000, priority_min: -10, priority_max: 10 };
const SETTINGS = {
  has_read_token: false,
  has_status_token: false,
  webhook_enabled: false,
  has_webhook_secret: false,
  public_base_url: "",
  webhook_path: "/github/webhook",
  poll_seconds: 60,
};

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

let root: Root | null = null;
let container: HTMLElement | null = null;
let sent: Array<{ method: string; url: string; body: string }> = [];

beforeEach(() => {
  sent = [];
  localStorage.clear();
  sessionStorage.clear();
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  forgetNewTokens();
  root = null;
  container?.remove();
  container = null;
  resetCsrfState();
  resetAppBlock();
  resetToasts();
  vi.unstubAllGlobals();
});

function stubServer(answer: (method: string, url: string, body: string) => Response) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: string, init: RequestInit = {}) => {
      const method = init.method ?? "GET";
      const body = typeof init.body === "string" ? init.body : "";
      sent.push({ method, url: input, body });
      if (input === "/admin/api/session") {
        return json({ csrf_token: "csrf-1", password_login: false, version: "0", build_id: null });
      }
      if (input === "/admin/api/shell") {
        return json({ repos: [], counts: { runs: 0, needs_you: 0, needs_you_failed: false, repos: 0, active_tokens: 1, blocked_requests: 0 } });
      }
      return answer(method, input, body);
    }),
  );
}

async function flush(times = 6) {
  for (let i = 0; i < times; i++) {
    await act(async () => {
      await new Promise((r) => setTimeout(r, 0));
    });
  }
}

/** A server answer that waits until `open` is called. */
const gate = () => {
  let open!: (r: Response) => void;
  const promise = new Promise<Response>((resolve) => (open = resolve));
  return { promise, open };
};

async function mount(path: string, Page: () => React.ReactNode, awayLoader?: () => Promise<Response>) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const router = createMemoryRouter(
    [
      { path: path.split("?")[0], Component: Page },
      { path: "/away", element: <p>Somewhere else</p>, ...(awayLoader && { loader: awayLoader }) },
    ],
    { initialEntries: [path] },
  );
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
  await act(async () =>
    root!.render(
      <QueryClientProvider client={client}>
        <LiveRouter value={router}>
          <RouterProvider router={router} />
        </LiveRouter>
        <NewTokenElsewhere />
      </QueryClientProvider>,
    ),
  );
  await flush();
  return { client, router, el: container };
}

function type(el: Element | null, value: string) {
  const input = el as HTMLInputElement;
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
  setter.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

async function submit(form: Element | null) {
  await act(async () => {
    (form as HTMLFormElement).requestSubmit();
  });
  await flush();
}

/** Everything the app keeps outside the page: both caches and browser storage. */
function kept(client: QueryClient): string {
  return JSON.stringify([
    client.getQueryCache().getAll().map((q) => [q.queryKey, q.state]),
    client.getMutationCache().getAll().map((m) => m.state),
    { ...localStorage },
    { ...sessionStorage },
  ]);
}

describe("a new API token", () => {
  it("is shown once, kept only in the page, and gone after leaving it", async () => {
    let created = false;
    stubServer((method, url) => {
      if (method === "GET" && url === "/admin/api/tokens") {
        return json({ tokens: created ? [TOKEN_ROW] : [], limits: LIMITS });
      }
      if (method === "POST" && url === "/admin/api/tokens") {
        created = true;
        return json({ token: TOKEN_ROW, value: NEW_TOKEN }, 201);
      }
      return json({ detail: "nope", code: "not_found" }, 404);
    });
    const { client, router, el } = await mount("/tokens", TokensPage);
    type(el.querySelector("#tok-name"), "ci-bot");
    type(el.querySelector("#tok-max-active"), "2");
    type(el.querySelector("#tok-priority"), "1");
    await submit(el.querySelector("form"));

    const post = sent.find((r) => r.method === "POST")!;
    expect(JSON.parse(post.body)).toEqual({ name: "ci-bot", role: "operator", max_active_runs: 2, queue_priority: 1 });
    expect(el.querySelector("#new-token-value")?.textContent).toBe(NEW_TOKEN);
    expect(el.textContent).toContain("cannot show the value again");
    expect(document.activeElement?.id).toBe("new-token-title");
    // The form is ready for another one.
    expect((el.querySelector("#tok-name") as HTMLInputElement).value).toBe("");
    // The list shows it (refreshed from the server), without its value.
    expect(el.querySelector("table")?.textContent).toContain("ci-bot");
    expect(kept(client)).not.toContain(NEW_TOKEN);
    expect(kept(client)).toContain("ci-bot");

    await act(async () => void router.navigate("/away"));
    await flush();
    await act(async () => void router.navigate("/tokens"));
    await flush();
    expect(el.textContent).not.toContain(NEW_TOKEN);
    expect(el.querySelector("#new-token-value")).toBeNull();
    expect(kept(client)).not.toContain(NEW_TOKEN);
  });

  it.each(["loading", "committed"])("hands the reply to the dialog before a %s navigation renders", async (phase) => {
    const post = gate();
    const away = gate();
    stubServer((method, url) => {
      if (method === "GET" && url === "/admin/api/tokens") return json({ tokens: [], limits: LIMITS });
      if (method === "POST" && url === "/admin/api/tokens") return post.promise as unknown as Response;
      return json({}, 404);
    });
    const { client, el, router } = await mount("/tokens", TokensPage, () => away.promise);
    act(() => type(el.querySelector("#tok-name"), "ci-bot"));
    await submit(el.querySelector("form"));
    expect(sent.filter((r) => r.method === "POST")).toHaveLength(1);
    let leaving!: Promise<void>;
    // Keep React's view on the old form until after the server replies.
    await act(async () => {
      leaving = router.navigate("/away");
      if (phase === "committed") {
        away.open(json({}));
        await leaving;
        expect(router.state.location.pathname).toBe("/away");
      } else {
        expect(router.state.navigation.state).toBe("loading");
      }
      post.open(json({ token: TOKEN_ROW, value: NEW_TOKEN }, 201));
      await new Promise((resolve) => setTimeout(resolve, 0));
      expect(el.querySelector("#tok-name")).not.toBeNull();
    });
    await flush();
    const dialog = () => document.querySelector(".act-token-dialog #new-token-value");
    expect(dialog()?.textContent === NEW_TOKEN).toBe(true);
    expect(el.querySelector("#new-token-title")).toBeNull();
    expect(toastItems().some((t) => t.message.includes("created"))).toBe(false);
    if (phase === "loading") {
      await act(async () => {
        away.open(json({}));
        await leaving;
      });
    }
    await flush();
    expect(el.textContent).toContain("Somewhere else");
    expect(dialog()?.textContent === NEW_TOKEN).toBe(true);
    expect(kept(client)).not.toContain(NEW_TOKEN);
    await act(async () => doneWithNewToken());
    expect(dialog()).toBeNull();
  });

  it("keeps what was typed when creating fails, and shows why", async () => {
    stubServer((method, url) => {
      if (method === "GET" && url === "/admin/api/tokens") return json({ tokens: [], limits: LIMITS });
      return json({ detail: "Token name must be 1–128 characters", code: "invalid_request" }, 422);
    });
    const { el } = await mount("/tokens", TokensPage);
    type(el.querySelector("#tok-name"), "x");
    await submit(el.querySelector("form"));
    expect(el.querySelector('[role="alert"]')?.textContent).toContain("Token name must be 1–128 characters");
    expect((el.querySelector("#tok-name") as HTMLInputElement).value).toBe("x");
    expect(el.querySelector("#new-token-value")).toBeNull();
  });
});

describe("GitHub tokens and the webhook secret", () => {
  const page = (settings = SETTINGS) => ({ settings, repos: [], waiting: [], recent: [] });

  it("are sent once, cleared from the form and never kept", async () => {
    let settings = SETTINGS;
    stubServer((method, url) => {
      if (method === "GET" && url === "/admin/api/github") return json(page(settings));
      if (method === "PUT" && url === "/admin/api/github/settings") {
        settings = { ...settings, has_read_token: true, has_status_token: true };
        return json(settings);
      }
      if (method === "PUT" && url === "/admin/api/github/webhook-settings") {
        settings = { ...settings, has_webhook_secret: true, webhook_enabled: true };
        return json(settings);
      }
      return json({ detail: "nope", code: "not_found" }, 404);
    });
    const { client, router, el } = await mount("/github", GitHubPage);
    type(el.querySelector("#gh-read-token"), READ_TOKEN);
    type(el.querySelector("#gh-status-token"), STATUS_TOKEN);
    await submit(el.querySelector("#gh-read-token")!.closest("form"));
    const put = sent.find((r) => r.url === "/admin/api/github/settings")!;
    expect(JSON.parse(put.body)).toMatchObject({ read_token: READ_TOKEN, status_token: STATUS_TOKEN });
    expect((el.querySelector("#gh-read-token") as HTMLInputElement).value).toBe("");
    expect((el.querySelector("#gh-status-token") as HTMLInputElement).value).toBe("");
    expect(el.querySelectorAll(".om-mark.om-l-sec")).toHaveLength(2);
    expect((el.querySelector("#gh-read-token") as HTMLInputElement).placeholder).toBe("Leave blank to keep");

    const webhookForm = el.querySelector("#gh-webhook-secret")!.closest("form")!;
    type(el.querySelector("#gh-webhook-secret"), WEBHOOK_SECRET);
    await act(async () => (webhookForm.querySelector('input[type="checkbox"]') as HTMLInputElement).click());
    await submit(webhookForm);
    expect(JSON.parse(sent.find((r) => r.url === "/admin/api/github/webhook-settings")!.body)).toEqual({
      enabled: true,
      secret: WEBHOOK_SECRET,
    });
    expect((el.querySelector("#gh-webhook-secret") as HTMLInputElement).value).toBe("");
    for (const secret of [READ_TOKEN, STATUS_TOKEN, WEBHOOK_SECRET]) {
      expect(kept(client)).not.toContain(secret);
      expect(el.innerHTML).not.toContain(secret);
    }
    await act(async () => void router.navigate("/away"));
    await flush();
    for (const secret of [READ_TOKEN, STATUS_TOKEN, WEBHOOK_SECRET]) expect(kept(client)).not.toContain(secret);
  });

  it("stay in the form when saving fails", async () => {
    stubServer((method, url) => {
      if (method === "GET" && url === "/admin/api/github") return json(page());
      return json({ detail: "The pull request token must be a single token without spaces", code: "invalid_request" }, 422);
    });
    const { client, el } = await mount("/github", GitHubPage);
    type(el.querySelector("#gh-read-token"), "bad token");
    await submit(el.querySelector("#gh-read-token")!.closest("form"));
    expect(el.querySelector('[role="alert"]')?.textContent).toContain("single token without spaces");
    expect((el.querySelector("#gh-read-token") as HTMLInputElement).value).toBe("bad token");
    expect(kept(client)).not.toContain("bad token");
  });
});

describe("fork-commit approval", () => {
  it("refreshes the list when approving fails, as the commit may be gone", async () => {
    const commit = {
      id: 3, repo_name: "app", pr_number: 9, head_sha: "a".repeat(40), head_ref: "evil", head_repo: "stranger/app",
      is_fork: true, state: "awaiting_approval", approved_by: null, approved_at: null, run_id: null,
      created_at: "2026-12-10T00:00:00Z",
    };
    let gets = 0;
    stubServer((method, url) => {
      if (method === "GET" && url === "/admin/api/github") {
        gets += 1;
        return json({ settings: SETTINGS, repos: [], waiting: gets === 1 ? [commit] : [], recent: [] });
      }
      return json({ detail: "That commit was already approved or replaced", code: "invalid_request" }, 422);
    });
    const { el } = await mount("/github", GitHubPage);
    type(el.querySelector('input[name="approved_by"]'), "Carol");
    await submit(el.querySelector('input[name="approved_by"]')!.closest("form"));
    expect(JSON.parse(sent.find((r) => r.method === "POST")!.body)).toEqual({ approved_by: "Carol" });
    expect(gets).toBe(2);
    expect(el.textContent).toContain("Nothing waiting.");
  });
});


// ---- Forms follow the server until edited ----

const field = (el: HTMLElement, selector: string) => el.querySelector(selector) as HTMLInputElement;
/** The server's data changed (a refresh): put it in the cache, and let the page render it. */
async function serverSays(client: QueryClient, key: readonly unknown[], data: unknown) {
  await act(async () => void client.setQueryData(key, data));
  await flush(2);
}
const bodyOf = (url: string) => JSON.parse(sent.filter((r) => r.url === url && r.method === "PUT").at(-1)!.body);

describe("forms show the server's current values", () => {
  const REPO = { id: 4, name: "app", github_repo: "example/app", pr_auto_run: false, post_statuses: false,
    push_auto_run: false, push_branches: "", pr_workflow: "", push_workflow: "", test_merge: false, post_job_statuses: false };
  const gh = (settings: Partial<typeof SETTINGS>, repo: Partial<typeof REPO> = {}) => ({
    settings: { ...SETTINGS, has_webhook_secret: true, ...settings },
    repos: [{ ...REPO, ...repo }],
    waiting: [],
    recent: [],
  });

  it("GitHub: a refresh updates every untouched field, keeps an edited one, and saves send only edits", async () => {
    stubServer((method, url, body) => {
      if (method === "GET" && url === "/admin/api/github") return json(gh({}));
      if (method === "PUT" && url === "/admin/api/github/settings") {
        return json({ ...SETTINGS, has_webhook_secret: true, has_status_token: true, webhook_enabled: true,
          public_base_url: JSON.parse(body).public_base_url ?? "https://ci.example.com" });
      }
      if (method === "PUT" && url === "/admin/api/github/webhook-settings") {
        return json({ ...SETTINGS, has_webhook_secret: true, webhook_enabled: true, public_base_url: "https://ci.example.com" });
      }
      if (method === "PUT" && url === "/admin/api/github/repos/4") return json({ ...REPO, pr_auto_run: true, post_statuses: true });
      return json({ detail: "nope", code: "not_found" }, 404);
    });
    const { client, el } = await mount("/github", GitHubPage);
    const webhookBox = () => field(el, "#gh-webhook-secret").closest("form")!.querySelector('input[type="checkbox"]') as HTMLInputElement;
    expect(field(el, "#gh-base-url").value).toBe("");
    expect(webhookBox().checked).toBe(false);

    // Changed elsewhere: every field follows.
    await serverSays(client, githubQuery.queryKey, gh({ public_base_url: "https://ci.example.com", webhook_enabled: true }, { pr_auto_run: true, post_statuses: true }));
    expect(field(el, "#gh-base-url").value).toBe("https://ci.example.com");
    expect(webhookBox().checked).toBe(true);
    expect(field(el, 'input[aria-label="Run new PR commits for app"]').checked).toBe(true);
    expect(field(el, 'input[aria-label="Post results for app"]').checked).toBe(true);

    // Saving a token, or the webhook secret, leaves the link and the webhook's state alone.
    type(field(el, "#gh-status-token"), STATUS_TOKEN);
    await submit(field(el, "#gh-status-token").closest("form"));
    expect(bodyOf("/admin/api/github/settings")).toEqual({
      read_token: "", clear_read_token: false, status_token: STATUS_TOKEN, clear_status_token: false,
    });
    type(field(el, "#gh-webhook-secret"), WEBHOOK_SECRET);
    await submit(field(el, "#gh-webhook-secret").closest("form"));
    expect(bodyOf("/admin/api/github/webhook-settings")).toEqual({ secret: WEBHOOK_SECRET });
    expect(webhookBox().checked).toBe(true);

    // An edited field is kept through a refresh; the others still follow; a save sends the edit.
    type(field(el, "#gh-base-url"), "https://mine.example");
    type(field(el, 'input[aria-label="PR workflow for app"]'), ".github/workflows/tests.yml");
    await act(async () => (field(el, 'input[aria-label="Post results for app"]')).click());
    await serverSays(client, githubQuery.queryKey, gh({ public_base_url: "https://other.example", webhook_enabled: false }, { pr_auto_run: false, post_statuses: true }));
    expect(field(el, "#gh-base-url").value).toBe("https://mine.example");
    expect(webhookBox().checked).toBe(false);
    expect(field(el, 'input[aria-label="Run new PR commits for app"]').checked).toBe(false);
    expect(field(el, 'input[aria-label="Post results for app"]').checked).toBe(false);
    await submit(field(el, "#gh-base-url").closest("form"));
    expect(bodyOf("/admin/api/github/settings")).toMatchObject({ public_base_url: "https://mine.example" });
    await act(async () => (el.querySelector('button[aria-label="Save GitHub options for app"]') as HTMLButtonElement).click());
    await flush();
    expect(bodyOf("/admin/api/github/repos/4")).toEqual({
      post_statuses: false,
      pr_workflow: ".github/workflows/tests.yml",
    });
    // Once saved, they follow the server again.
    await serverSays(client, githubQuery.queryKey, gh({ public_base_url: "https://later.example" }));
    expect(field(el, "#gh-base-url").value).toBe("https://later.example");
    expect(field(el, 'input[aria-label="Post results for app"]').checked).toBe(false);
  });

  const impact = (rate: number | null, repoIds: number[]) => ({
    days: 30, since: "2026-11-10T00:00:00Z", slot_count: 1,
    waits: { runs: 0, average_seconds: 0, median_seconds: 0, p95_seconds: 0, max_seconds: 0, waited_over_minute: 0 },
    full_capacity_seconds: 0, full_capacity_share: 0, waiting_seconds: 0, replaced_runs: 0, reused_runs: 0,
    cost: { configured: rate !== null && repoIds.length > 0, rate_per_minute: rate, repo_ids: repoIds, runs: 0, jobs: 0,
      minutes: 0, cost: rate === null ? null : 0, repos: [] },
    window_choices: [7, 30, 90, 365],
    repos: [{ id: 1, name: "one" }, { id: 2, name: "two" }],
  });

  it("shows confirmed Impact settings and the estimate while query callbacks are delayed", async () => {
    const save = gate();
    stubServer((method, url) => {
      if (method === "GET" && url === "/admin/api/impact?days=30") return json(impact(null, []));
      if (method === "PUT" && url === "/admin/api/impact/settings?days=30") return save.promise as unknown as Response;
      return json({}, 404);
    });
    const { el } = await mount("/impact", ImpactPage);
    const rate = field(el, "#impact-rate");
    const box = field(el, 'input[name="repo_ids"][value="1"]');
    act(() => {
      type(rate, "$0.008");
      box.click();
    });
    await submit(rate.closest("form"));
    const callbacks: (() => void)[] = [];
    notifyManager.setScheduler((fn) => callbacks.push(fn));
    try {
      await act(async () => save.open(json(impact(0.008, [1]))));
      await flush();
      expect(callbacks.length).toBeGreaterThan(0);
      expect(toastItems().some((t) => t.message === "Settings saved")).toBe(true);
      expect([rate.value, box.checked]).toEqual(["0.008", true]);
      expect(el.querySelector(".act-adm-cost")?.textContent).toBe("$0.00");
    } finally {
      notifyManager.setScheduler(defaultScheduler);
      await act(async () => callbacks.forEach((fn) => fn()));
    }
  });

  it("ignores an older Impact read that finishes after saving and preserves later typing", async () => {
    const save = gate();
    const stale = gate();
    let reads = 0;
    stubServer((method, url) => {
      if (method === "GET" && url === "/admin/api/impact?days=30") {
        if (++reads === 2) return stale.promise as unknown as Response;
        return json(impact(null, []));
      }
      if (method === "PUT" && url === "/admin/api/impact/settings?days=30") return save.promise as unknown as Response;
      return json({}, 404);
    });
    const { client, el } = await mount("/impact", ImpactPage);
    const pending = client.refetchQueries({ queryKey: impactQuery(30).queryKey });
    await flush();
    expect(reads).toBe(2);
    const rate = field(el, "#impact-rate");
    const box = field(el, 'input[name="repo_ids"][value="1"]');
    act(() => {
      type(rate, "0.008");
      box.click();
    });
    await submit(rate.closest("form"));
    act(() => type(rate, "0.12"));
    await act(async () => save.open(json(impact(0.008, [1]))));
    await flush();
    await act(async () => {
      stale.open(json(impact(null, [])));
      await pending;
    });
    await flush();
    expect([rate.value, box.checked]).toEqual(["0.12", true]);
    expect(client.getQueryData(impactQuery(30).queryKey)?.cost.rate_per_minute).toBe(0.008);
  });

  it("uses the saved Impact summary at a URL that falls back to the default period", async () => {
    const reload = gate();
    let reads = 0;
    stubServer((method, url) => {
      if (method === "GET" && url === "/admin/api/impact?days=15")
        return ++reads === 1 ? json(impact(null, [])) : reload.promise as unknown as Response;
      if (method === "PUT" && url === "/admin/api/impact/settings?days=30") return json(impact(0.008, [1]));
      return json({}, 404);
    });
    const { client, el } = await mount("/impact?days=15", ImpactPage);
    const rate = field(el, "#impact-rate");
    const box = field(el, 'input[name="repo_ids"][value="1"]');
    act(() => {
      type(rate, "$0.008");
      box.click();
    });
    await submit(rate.closest("form"));
    expect(toastItems().some((t) => t.message === "Settings saved")).toBe(true);
    expect([rate.value, box.checked]).toEqual(["0.008", true]);
    expect(el.querySelector(".act-adm-cost")?.textContent).toBe("$0.00");
    expect(client.getQueryData(impactQuery(15).queryKey)).toEqual(impact(0.008, [1]));
    expect(client.getQueryData(impactQuery(30).queryKey)).toEqual(impact(0.008, [1]));
    expect(reads).toBe(1);
  });

  it.each(["ready", "pending", "retry"])("keeps Impact periods separate during a save (new period %s)", async (week) => {
    const save = gate();
    const first = gate();
    const refresh = gate();
    let weeks = 0;
    stubServer((method, url) => {
      if (method === "GET" && url === "/admin/api/impact?days=30") return json(impact(null, []));
      if (method === "GET" && url === "/admin/api/impact?days=7") {
        if (++weeks === 1)
          return week === "pending" ? first.promise as unknown as Response : json({ ...impact(null, []), days: 7 });
        if (weeks === 2) return refresh.promise as unknown as Response;
        return json({ ...impact(0.008, [1]), days: 7 });
      }
      if (method === "PUT" && url === "/admin/api/impact/settings?days=30") return save.promise as unknown as Response;
      return json({}, 404);
    });
    const { client, router, el } = await mount("/impact", ImpactPage);
    const rate = field(el, "#impact-rate");
    const box = field(el, 'input[name="repo_ids"][value="1"]');
    act(() => {
      type(rate, "$0.008");
      box.click();
    });
    await submit(rate.closest("form"));
    await act(async () => { await router.navigate("/impact?days=7"); });
    await flush();
    expect(weeks).toBe(1);
    expect(field(el, "#impact-days").value).toBe("7");
    await act(async () => save.open(json(impact(0.008, [1]))));
    await flush();
    expect(toastItems().some((t) => t.message === "Settings saved")).toBe(true);
    expect([rate.value, box.checked]).toEqual(["0.008", true]);
    expect(field(el, "#impact-days").value).toBe("7");
    expect(client.getQueryData(impactQuery(30).queryKey)?.cost.rate_per_minute).toBe(0.008);
    expect(weeks).toBe(2);
    expect(el.textContent).toContain("Loading the last 7 days. Still showing the last 30 days.");
    expect(client.getQueryData(impactQuery(7).queryKey)).toBeUndefined();
    await act(async () => first.open(json({ ...impact(null, []), days: 7 })));
    await flush();
    expect([rate.value, box.checked]).toEqual(["0.008", true]);
    if (week === "retry") {
      act(() => type(rate, "0.017"));
      await act(async () => refresh.open(json({}, 503)));
      await flush();
      expect(el.textContent).toContain("Showing the last 30 days.");
      expect([field(el, "#impact-rate").value, box.checked]).toEqual(["0.017", true]);
      const retry = [...el.querySelectorAll("button")].find((b) => b.textContent === "Try again");
      await act(async () => retry!.click());
    } else {
      await act(async () => refresh.open(json({ ...impact(0.008, [1]), days: 7 })));
    }
    await flush();
    expect(el.textContent).toContain("Showing the last 7 days.");
    expect(client.getQueryData(impactQuery(7).queryKey)?.days).toBe(7);
    expect([rate.value, box.checked]).toEqual([week === "retry" ? "0.017" : "0.008", true]);
    expect(toastItems().filter((t) => t.message === "Settings saved")).toHaveLength(1);
  });

  it("does not restore old Impact settings on Back while that period reloads", async () => {
    const back = gate();
    let months = 0;
    stubServer((method, url) => {
      if (method === "GET" && url === "/admin/api/impact?days=30")
        return ++months === 1 ? json(impact(null, [])) : back.promise as unknown as Response;
      if (method === "GET" && url === "/admin/api/impact?days=7")
        return json({ ...impact(null, []), days: 7 });
      if (method === "PUT" && url === "/admin/api/impact/settings?days=7")
        return json({ ...impact(0.008, [1]), days: 7 });
      return json({}, 404);
    });
    const { router, el } = await mount("/impact", ImpactPage);
    await act(async () => { await router.navigate("/impact?days=7"); });
    await flush();
    const rate = field(el, "#impact-rate");
    const box = field(el, 'input[name="repo_ids"][value="1"]');
    act(() => {
      type(rate, "0.008");
      box.click();
    });
    await submit(rate.closest("form"));
    await act(async () => { await router.navigate(-1); });
    await flush();
    expect(months).toBe(2);
    expect([rate.value, box.checked]).toEqual(["0.008", true]);
    await act(async () => back.open(json(impact(0.008, [1]))));
    await flush();
    expect(field(el, "#impact-days").value).toBe("30");
    expect([rate.value, box.checked]).toEqual(["0.008", true]);
  });

  it("Impact: the rate and the repositories follow the server until edited", async () => {
    stubServer((method, url, body) => {
      if (method === "GET" && url === "/admin/api/impact?days=30") return json(impact(null, []));
      if (method === "PUT" && url === "/admin/api/impact/settings?days=30") return json(impact(0.01, JSON.parse(body).repo_ids));
      return json({ detail: "nope", code: "not_found" }, 404);
    });
    const { client, el } = await mount("/impact", ImpactPage);
    const box = (id: number) => field(el, `input[name="repo_ids"][value="${id}"]`);
    expect(field(el, "#impact-rate").value).toBe("");
    await serverSays(client, impactQuery(30).queryKey, impact(0.008, [1]));
    expect(field(el, "#impact-rate").value).toBe("0.008");
    expect([box(1).checked, box(2).checked]).toEqual([true, false]);

    // Ticking a repository keeps it ticked through a refresh, which still updates the rate and the other box.
    await act(async () => box(2).click());
    await serverSays(client, impactQuery(30).queryKey, impact(0.01, []));
    expect(field(el, "#impact-rate").value).toBe("0.01");
    expect([box(1).checked, box(2).checked]).toEqual([false, true]);
    await submit(field(el, "#impact-rate").closest("form"));
    expect(bodyOf("/admin/api/impact/settings?days=30")).toEqual({ repo_ids: [2] });

    // An edited rate is kept; the repositories follow again after the save.
    type(field(el, "#impact-rate"), "0.5");
    await serverSays(client, impactQuery(30).queryKey, impact(0.02, [1, 2]));
    expect(field(el, "#impact-rate").value).toBe("0.5");
    expect([box(1).checked, box(2).checked]).toEqual([true, true]);
    await submit(field(el, "#impact-rate").closest("form"));
    expect(bodyOf("/admin/api/impact/settings?days=30")).toEqual({ rate_per_minute: "0.5" });
  });

  it("API tokens: queue limits follow the server until edited, and a save sends only the edit", async () => {
    stubServer((method, url, body) => {
      if (method === "GET" && url === "/admin/api/tokens") return json({ tokens: [TOKEN_ROW], limits: LIMITS });
      if (method === "PUT" && url === "/admin/api/tokens/7/queue") return json({ ...TOKEN_ROW, max_active_runs: 5, ...JSON.parse(body) });
      return json({ detail: "nope", code: "not_found" }, 404);
    });
    const { client, el } = await mount("/tokens", TokensPage);
    const max = () => field(el, 'table input[name="max_active_runs"]');
    const pri = () => field(el, 'table input[name="queue_priority"]');
    expect([max().value, pri().value]).toEqual(["2", "1"]);
    const tokens = (row: { max_active_runs: number | null; queue_priority: number }) => ({ tokens: [{ ...TOKEN_ROW, ...row }], limits: LIMITS });
    await serverSays(client, tokensQuery.queryKey, tokens({ max_active_runs: 5, queue_priority: 3 }));
    expect([max().value, pri().value]).toEqual(["5", "3"]);
    type(pri(), "-4");
    await serverSays(client, tokensQuery.queryKey, tokens({ max_active_runs: null, queue_priority: 9 }));
    expect([max().value, pri().value]).toEqual(["", "-4"]);
    await submit(pri().closest("form"));
    expect(bodyOf("/admin/api/tokens/7/queue")).toEqual({ queue_priority: -4 });
  });
});

describe("copying a new token", () => {
  it("is announced in the status region", async () => {
    stubServer((method, url) => {
      if (method === "GET" && url === "/admin/api/tokens") return json({ tokens: [TOKEN_ROW], limits: LIMITS });
      if (method === "POST" && url === "/admin/api/tokens") return json({ token: TOKEN_ROW, value: NEW_TOKEN }, 201);
      return json({ detail: "nope", code: "not_found" }, 404);
    });
    const writeText = vi.fn(async () => undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    const { el } = await mount("/tokens", TokensPage);
    type(field(el, "#tok-name"), "ci-bot");
    await submit(el.querySelector("form"));
    const status = el.querySelector('.act-token [role="status"]')!;
    expect(status.textContent).toBe("");
    await act(async () => (el.querySelector(".om-code-b") as HTMLButtonElement).click());
    await flush();
    expect(writeText).toHaveBeenCalledWith(NEW_TOKEN);
    expect(status.textContent).toBe("Token copied.");
    expect(el.querySelector(".om-code-b")?.textContent).toBe("Copied");
  });
});

// ---- Focus through an action (rule 5) ----
//
// A button pressed for an action is never `disabled` while it runs (Chromium would send the focus
// to the page itself): it's `aria-disabled`, ignores presses, and keeps the focus.

describe("focus after an action", () => {
  const active = () => document.activeElement as HTMLElement | null;
  const isOff = (b: HTMLElement) => b.getAttribute("aria-disabled") === "true" && !(b as HTMLButtonElement).disabled;
  const byText = (el: HTMLElement, text: string | RegExp) =>
    [...el.querySelectorAll<HTMLButtonElement>("button")].find((b) =>
      typeof text === "string"
        ? b.textContent?.trim() === text || b.getAttribute("aria-label") === text
        : text.test(b.getAttribute("aria-label") ?? b.textContent ?? ""),
    )!;
  const press = async (b: HTMLButtonElement) => {
    b.focus();
    await act(async () => b.click());
    await flush(2);
  };
  const frame = () => act(async () => void (await new Promise((r) => setTimeout(r, 40))));

  it("Create token keeps the focus while creating and after a failure, and ignores presses meanwhile", async () => {
    const g = gate();
    stubServer((method, url) => {
      if (method === "GET" && url === "/admin/api/tokens") return json({ tokens: [], limits: LIMITS });
      return g.promise as unknown as Response;
    });
    const { el } = await mount("/tokens", TokensPage);
    type(field(el, "#tok-name"), "ci-bot");
    const btn = byText(el, "Create token");
    await press(btn);
    expect(btn.textContent).toBe("Creating…");
    expect(isOff(btn)).toBe(true);
    expect(active()).toBe(btn);
    await press(btn);
    expect(sent.filter((r) => r.method === "POST")).toHaveLength(1);
    await act(async () => g.open(json({ detail: "Token name taken", code: "invalid_request" }, 422)));
    await flush();
    expect(active()).toBe(btn);
    expect(isOff(btn)).toBe(false);
    expect(el.querySelector('[role="alert"]')?.textContent).toContain("Token name taken");
  });

  it("shows confirmed queue limits before the list refreshes and preserves newer typing", async () => {
    const save = gate();
    stubServer((method, url) => {
      if (method === "GET" && url === "/admin/api/tokens") return json({ tokens: [TOKEN_ROW], limits: LIMITS });
      if (method === "PUT" && url === "/admin/api/tokens/7/queue") return save.promise as unknown as Response;
      return json({}, 404);
    });
    const { client, el } = await mount("/tokens", TokensPage);
    const priority = field(el, 'table input[name="queue_priority"]');
    const max = field(el, 'table input[name="max_active_runs"]');
    act(() => {
      type(priority, "5");
      type(max, "3");
    });
    const button = byText(el, "Save queue limits for ci-bot");
    await press(button);
    expect(isOff(button)).toBe(true);
    act(() => type(max, "4"));
    const callbacks: (() => void)[] = [];
    notifyManager.setScheduler((fn) => callbacks.push(fn));
    try {
      await act(async () => save.open(json({ ...TOKEN_ROW, queue_priority: 5, max_active_runs: 3 })));
      await flush();
      expect(callbacks.length).toBeGreaterThan(0);
      expect(isOff(button)).toBe(false);
      expect([priority.value, max.value]).toEqual(["5", "4"]);
    } finally {
      notifyManager.setScheduler(defaultScheduler);
      await act(async () => callbacks.forEach((fn) => fn()));
    }
    await serverSays(client, tokensQuery.queryKey, {
      tokens: [{ ...TOKEN_ROW, queue_priority: 7, max_active_runs: null }],
      limits: LIMITS,
    });
    expect([priority.value, max.value]).toEqual(["7", "4"]);
  });

  it("ignores an older list response that returns after a queue save", async () => {
    const stale = gate();
    let reads = 0;
    const list = (priority: number) => json({ tokens: [{ ...TOKEN_ROW, queue_priority: priority }], limits: LIMITS });
    stubServer((method, url) => {
      if (method === "GET" && url === "/admin/api/tokens") {
        reads += 1;
        if (reads === 2) return stale.promise as unknown as Response;
        return list(reads === 1 ? 1 : 5);
      }
      if (method === "PUT" && url === "/admin/api/tokens/7/queue") return json({ ...TOKEN_ROW, queue_priority: 5 });
      return json({}, 404);
    });
    const { client, el } = await mount("/tokens", TokensPage);
    const priority = field(el, 'table input[name="queue_priority"]');
    const pending = client.refetchQueries({ queryKey: tokensQuery.queryKey });
    await flush();
    expect(reads).toBe(2);
    act(() => type(priority, "5"));
    await submit(priority.closest("form"));
    expect(priority.value).toBe("5");
    await act(async () => {
      stale.open(list(1));
      await pending;
    });
    await flush();
    expect(priority.value).toBe("5");
    expect(reads).toBe(3);
  });

  it("Save queue limits keeps the focus while saving and after", async () => {
    const g = gate();
    stubServer((method, url) => {
      if (method === "GET" && url === "/admin/api/tokens") return json({ tokens: [TOKEN_ROW], limits: LIMITS });
      return g.promise as unknown as Response;
    });
    const { el } = await mount("/tokens", TokensPage);
    type(field(el, 'table input[name="queue_priority"]'), "4");
    const btn = byText(el, "Save queue limits for ci-bot");
    await press(btn);
    expect(isOff(btn)).toBe(true);
    expect(active()).toBe(btn);
    await act(async () => g.open(json({ ...TOKEN_ROW, queue_priority: 4 })));
    await flush();
    expect(active()).toBe(btn);
    expect(isOff(btn)).toBe(false);
  });

  it("shows a confirmed revocation before the token list delivers its update", async () => {
    const post = gate();
    const revoked = { ...TOKEN_ROW, revoked_at: "2026-12-10T01:00:00Z" };
    let done = false;
    stubServer((method, url) => {
      if (method === "GET" && url === "/admin/api/tokens") return json({ tokens: [done ? revoked : TOKEN_ROW], limits: LIMITS });
      if (method === "POST" && url === "/admin/api/tokens/7/revoke") return post.promise as unknown as Response;
      return json({}, 404);
    });
    const { el, client } = await mount("/tokens", TokensPage);
    await press(byText(el, "ci-bot: Hold to revoke"));
    await press(byText(document.body, "Revoke"));
    const status = () => el.querySelector('td[data-label="Status"]')?.textContent;
    expect(status()).toBe("Active");
    const callbacks: (() => void)[] = [];
    notifyManager.setScheduler((fn) => callbacks.push(fn));
    try {
      done = true;
      await act(async () => post.open(json(revoked)));
      await flush();
      expect(callbacks.length).toBeGreaterThan(0);
      expect(toastItems().some((t) => t.message === "Token ci-bot revoked")).toBe(true);
      expect(status()).toBe("Revoked");
      expect(el.querySelector("tbody form, tbody button.om-hold")).toBeNull();
      await frame();
      expect(active()?.textContent).toBe("Revoked");
    } finally {
      notifyManager.setScheduler(defaultScheduler);
      await act(async () => callbacks.forEach((fn) => fn()));
    }
    expect(status()).toBe("Revoked");
    await serverSays(client, tokensQuery.queryKey, {
      tokens: [{ ...TOKEN_ROW, token_prefix: "other", created_at: "2026-12-20T01:00:00Z" }], limits: LIMITS,
    });
    expect(status()).toBe("Active");
  });

  it("a late queue save cannot make a revoked token active again", async () => {
    const save = gate();
    const revoked = { ...TOKEN_ROW, revoked_at: "2026-12-10T01:00:00Z", queue_priority: 4 };
    let done = false;
    stubServer((method, url) => {
      if (method === "GET" && url === "/admin/api/tokens") return json({ tokens: [done ? revoked : TOKEN_ROW], limits: LIMITS });
      if (method === "PUT" && url === "/admin/api/tokens/7/queue") return save.promise as unknown as Response;
      if (method === "POST" && url === "/admin/api/tokens/7/revoke") {
        done = true;
        return json(revoked);
      }
      return json({}, 404);
    });
    const { el, client } = await mount("/tokens", TokensPage);
    act(() => type(field(el, 'table input[name="queue_priority"]'), "4"));
    await press(byText(el, "Save queue limits for ci-bot"));
    await press(byText(el, "ci-bot: Hold to revoke"));
    await press(byText(document.body, "Revoke"));
    await flush();
    expect(el.querySelector('td[data-label="Status"]')?.textContent).toBe("Revoked");
    await act(async () => save.open(json({ ...TOKEN_ROW, queue_priority: 4 })));
    await flush();
    expect(client.getQueryData(tokensQuery.queryKey)?.tokens[0]?.revoked_at).toBe(revoked.revoked_at);
    expect(el.querySelector('td[data-label="Status"]')?.textContent).toBe("Revoked");
    expect(el.querySelector("tbody form, tbody button.om-hold")).toBeNull();
  });

  it("Hold to revoke names its token, keeps the focus while revoking, then hands it to the row's new status", async () => {
    const g = gate();
    let revoked = false;
    stubServer((method, url) => {
      if (method === "GET" && url === "/admin/api/tokens") {
        return json({ tokens: [revoked ? { ...TOKEN_ROW, revoked_at: "2026-12-10T01:00:00Z" } : TOKEN_ROW], limits: LIMITS });
      }
      if (method === "POST" && url === "/admin/api/tokens/7/revoke") return g.promise as unknown as Response;
      return json({ detail: "nope", code: "not_found" }, 404);
    });
    const { el } = await mount("/tokens", TokensPage);
    const btn = byText(el, "ci-bot: Hold to revoke");
    expect(document.getElementById(btn.getAttribute("aria-describedby")!)?.textContent).toBe("Press and hold Space or Enter");
    btn.focus();
    await act(async () => btn.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true })));
    await act(async () => void (await new Promise((r) => setTimeout(r, 1300))));
    expect(sent.filter((r) => r.url === "/admin/api/tokens/7/revoke")).toHaveLength(1);
    expect(btn.textContent).toBe("Revoking…");
    expect(isOff(btn)).toBe(true);
    expect(active()).toBe(btn);
    revoked = true;
    await act(async () => g.open(json({ ...TOKEN_ROW, revoked_at: "2026-12-10T01:00:00Z" })));
    await flush();
    await frame();
    expect(btn.isConnected).toBe(false);
    expect(active()?.textContent).toBe("Revoked");
    expect(active()?.closest("tr")?.textContent).toContain("ci-bot");
  }, 10_000);

  it("Approve and run keeps the focus while approving; a row that goes hands it to the section heading", async () => {
    const commit = {
      id: 3, repo_name: "app", pr_number: 9, head_sha: "b".repeat(40), head_ref: "fix", head_repo: "friend/app",
      is_fork: true, state: "awaiting_approval", approved_by: null, approved_at: null, run_id: null,
      created_at: "2026-12-10T00:00:00Z",
    };
    const g = gate();
    let gone = false;
    stubServer((method, url) => {
      if (method === "GET" && url === "/admin/api/github") {
        return json({ settings: SETTINGS, repos: [], waiting: gone ? [] : [commit], recent: [] });
      }
      return g.promise as unknown as Response;
    });
    const { el } = await mount("/github", GitHubPage);
    type(el.querySelector('input[name="approved_by"]'), "Carol");
    const btn = byText(el, "Approve and run");
    await press(btn);
    expect(btn.textContent).toBe("Approving…");
    expect(isOff(btn)).toBe(true);
    expect(active()).toBe(btn);
    await press(btn);
    expect(sent.filter((r) => r.method === "POST")).toHaveLength(1);
    // Another tab approved it first: refused, and the refreshed list no longer has it.
    gone = true;
    await act(async () => g.open(json({ detail: "That commit was already approved or replaced", code: "invalid_request" }, 422)));
    await flush();
    await frame();
    expect(btn.isConnected).toBe(false);
    expect(active()?.id).toBe("waiting-title");
    expect(active()?.textContent).toBe("Fork commits waiting for approval");
  });

  it("a waiting commit that goes while the focus is elsewhere leaves the focus alone", async () => {
    const commit = {
      id: 3, repo_name: "app", pr_number: 9, head_sha: "c".repeat(40), head_ref: "fix", head_repo: "friend/app",
      is_fork: true, state: "awaiting_approval", approved_by: null, approved_at: null, run_id: null,
      created_at: "2026-12-10T00:00:00Z",
    };
    stubServer((method, url) => {
      if (method === "GET" && url === "/admin/api/github") return json({ settings: SETTINGS, repos: [], waiting: [commit], recent: [] });
      return json({ detail: "nope", code: "not_found" }, 404);
    });
    const { client, el } = await mount("/github", GitHubPage);
    const other = field(el, "#gh-read-token");
    other.focus();
    await serverSays(client, githubQuery.queryKey, { settings: SETTINGS, repos: [], waiting: [], recent: [] });
    await frame();
    expect(active()).toBe(other);
  });

  it("GitHub's Save buttons keep the focus while saving", async () => {
    const REPO = { id: 4, name: "app", github_repo: "example/app", pr_auto_run: false, post_statuses: false,
      push_auto_run: false, push_branches: "", pr_workflow: "", push_workflow: "", test_merge: false, post_job_statuses: false };
    const gates: Array<ReturnType<typeof gate>> = [];
    stubServer((method, url) => {
      if (method === "GET" && url === "/admin/api/github") return json({ settings: SETTINGS, repos: [REPO], waiting: [], recent: [] });
      const g = gate();
      gates.push(g);
      return g.promise as unknown as Response;
    });
    const { el } = await mount("/github", GitHubPage);
    await act(async () => field(el, 'input[aria-label="Post results for app"]').click());
    type(field(el, "#gh-read-token"), READ_TOKEN);
    type(field(el, "#gh-webhook-secret"), WEBHOOK_SECRET);
    const answers = [json({ ...REPO, post_statuses: true }), json({ ...SETTINGS, has_read_token: true }), json({ ...SETTINGS, has_webhook_secret: true })];
    for (const [i, name] of ["Save GitHub options for app", "Save GitHub tokens", "Save webhook"].entries()) {
      const btn = byText(el, name);
      await press(btn);
      expect(isOff(btn)).toBe(true);
      expect(active()).toBe(btn);
      await act(async () => gates[i]!.open(answers[i]!));
      await flush();
      expect(active()).toBe(btn);
      expect(isOff(btn)).toBe(false);
    }
  });

  it("Impact's Save settings keeps the focus while saving", async () => {
    const impact = {
      days: 30, since: "2026-11-10T00:00:00Z", slot_count: 1,
      waits: { runs: 0, average_seconds: 0, median_seconds: 0, p95_seconds: 0, max_seconds: 0, waited_over_minute: 0 },
      full_capacity_seconds: 0, full_capacity_share: 0, waiting_seconds: 0, replaced_runs: 0, reused_runs: 0,
      cost: { configured: false, rate_per_minute: null, repo_ids: [], runs: 0, jobs: 0, minutes: 0, cost: null, repos: [] },
      window_choices: [7, 30, 90, 365],
      repos: [{ id: 1, name: "one" }],
    };
    const g = gate();
    stubServer((method, url) => {
      if (method === "GET" && url === "/admin/api/impact?days=30") return json(impact);
      return g.promise as unknown as Response;
    });
    const { el } = await mount("/impact", ImpactPage);
    type(field(el, "#impact-rate"), "0.01");
    const btn = byText(el, "Save settings");
    await press(btn);
    expect(isOff(btn)).toBe(true);
    expect(active()).toBe(btn);
    await act(async () => g.open(json({ ...impact, cost: { ...impact.cost, rate_per_minute: 0.01 } })));
    await flush();
    expect(active()).toBe(btn);
    expect(isOff(btn)).toBe(false);
  });

  it("Download backup stays a form POST, and keeps the focus while it gets a fresh token", async () => {
    const backup = {
      key_location: "/data/master.key", key_from_env: false, key_id: "k1", data_dir: "/data", db_bytes: 2048,
      busy: false, not_included: ["artifacts"],
    };
    const posted = vi.spyOn(HTMLFormElement.prototype, "submit").mockImplementation(function (this: HTMLFormElement) {
      sent.push({ method: this.method.toUpperCase(), url: this.getAttribute("action")!, body: new URLSearchParams(new FormData(this) as never).toString() });
    });
    const g = gate();
    let sessions = 0;
    let pressed = false;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        if (input === "/admin/api/session") {
          sessions += 1;
          const answer = json({ csrf_token: `csrf-${sessions}`, password_login: false, version: "0", build_id: null });
          return pressed ? g.promise.then(() => answer) : answer;
        }
        if (input === "/admin/api/backup") return json(backup);
        return json({ repos: [], counts: { runs: 0, needs_you: 0, needs_you_failed: false, repos: 0, active_tokens: 0, blocked_requests: 0 } });
      }),
    );
    try {
      const { el } = await mount("/backup", BackupPage);
      const btn = byText(el, "Download backup");
      const before = sessions;
      pressed = true;
      await press(btn);
      expect(isOff(btn)).toBe(true);
      expect(active()).toBe(btn);
      await press(btn);
      expect(sessions).toBe(before + 1);
      await act(async () => g.open(new Response()));
      await flush();
      expect(posted).toHaveBeenCalledTimes(1);
      expect(sent.at(-1)).toEqual({ method: "POST", url: "/backup/download", body: `csrf_token=csrf-${sessions}` });
      expect(active()).toBe(btn);
    } finally {
      posted.mockRestore();
    }
  });
});
