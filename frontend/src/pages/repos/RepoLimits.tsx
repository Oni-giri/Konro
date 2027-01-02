// A repository's limits (ACT-48): how a run's limit is chosen, the repository's defaults, workflow
// limits (set and clear), and suggested RAM limits with their out-of-memory warnings and Use.

import { useId, useRef, useState, type FormEvent } from "react";
import { useParams } from "react-router";
import { ActionError } from "../../components/ActionError";
import { PageLoading } from "../../components/Loading";
import { PageError, RefreshNote } from "../../components/PageError";
import { ActionButton, focusIfLost } from "../../components/ActionButton";
import { BackToRepos, PageHead, RepoNotFound } from "../../components/repos/RepoParts";
import { TableBox } from "../TableBox";
import { useRefreshError } from "../../lib/data";
import { usePageTitle } from "../../lib/page";
import {
  formatCpus,
  parseLimits,
  repoIdParam,
  useAcceptSuggestion,
  useRepoLimits,
  useSaveLimits,
  useSaveGroups,
  usePreviewGroups,
  type RamSuggestion,
  type RepoLimits,
} from "../../lib/repos";
import { toast } from "../../lib/toasts";
import { Mark, Select, Textarea } from "../../omakase";
import "./repos.css";

export function Component() {
  const repoId = repoIdParam(useParams().repoId);
  if (repoId === null) return <Missing />;
  return <LimitsPage repoId={repoId} />;
}

function Missing() {
  usePageTitle("Limits");
  return (
    <div className="act-rp">
      <PageHead title="Limits" sub="Default RAM and CPU limits for this repository and its workflows.">
        <BackToRepos />
      </PageHead>
      <RepoNotFound />
    </div>
  );
}

function LimitsPage({ repoId }: { repoId: string }) {
  const limits = useRepoLimits(repoId);
  const refreshError = useRefreshError(limits);
  const data = limits.data;
  const title = data ? `Limits · ${data.limits.repo}` : "Limits";
  usePageTitle(title);
  const notFound = !data && limits.isError && (limits.error as { status?: number }).status === 404;
  return (
    <div className="act-rp">
      <PageHead title={title} sub="Default RAM and CPU limits for this repository and its workflows.">
        <BackToRepos />
      </PageHead>
      <RefreshNote error={refreshError} />
      {data ? (
        <LimitsContent key={repoId} data={data} repoId={repoId} />
      ) : notFound ? (
        <RepoNotFound />
      ) : limits.isError ? (
        <PageError error={limits.error} onRetry={() => void limits.refetch()} retrying={limits.isFetching} />
      ) : (
        <PageLoading lines={6} />
      )}
    </div>
  );
}

function RamText({ value }: { value: number | null | undefined }) {
  return value != null ? <>{value} MB</> : <span className="act-rp-subtle">not set</span>;
}

function CpuText({ value }: { value: number | null | undefined }) {
  return value != null ? <>{formatCpus(value)}</> : <span className="act-rp-subtle">not set</span>;
}

function LimitsContent({ data, repoId }: { data: RepoLimits; repoId: string }) {
  const server = data.limits.server;
  return (
    <>
      <section className="om-card" aria-label="How a run's limit is chosen">
        <div className="om-card-h">
          <h2 className="om-card-t">How a run's limit is chosen</h2>
          {server.enforced ? (
            <span className="om-st om-st-ok">Enforced</span>
          ) : (
            <span className="om-st om-st-open">Not enforced</span>
          )}
        </div>
        <div className="om-card-b act-rp-body">
          <p className="act-rp-text">
            Konro uses the first one that is set: the limit given when the run is started, then the workflow's limit, then the
            repository's default, then the server default. RAM and CPU are chosen separately. A workflow's limit only applies when
            a run names that workflow file, and never to a replacement workflow.
          </p>
          {server.enforced ? (
            <p className="act-rp-text">
              Server budget: <span className="om-mono">{server.ram_budget_mb} MB</span> RAM and{" "}
              <span className="om-mono">{formatCpus(server.cpu_budget ?? 0)}</span> CPUs. Server default per run:{" "}
              <span className="om-mono">{server.default_run_ram_mb} MB</span> and{" "}
              <span className="om-mono">{formatCpus(server.default_run_cpus ?? 0)}</span> CPUs. Limits can't be higher than the
              budget.
            </p>
          ) : (
            <p className="act-rp-text">
              This server has no RAM and CPU budget (<span className="om-mono">KONRO_RAM_BUDGET_MB</span> and{" "}
              <span className="om-mono">KONRO_CPU_BUDGET</span>), so limits are saved and shown on runs but not enforced.
            </p>
          )}
        </div>
      </section>
      <RepoDefaults data={data} repoId={repoId} />
      <WorkflowLimits data={data} repoId={repoId} />
      <GroupLimits data={data} repoId={repoId} />
      <Suggestions data={data} repoId={repoId} />
    </>
  );
}

function RepoDefaults({ data, repoId }: { data: RepoLimits; repoId: string }) {
  const save = useSaveLimits(repoId);
  // What's typed stays while the page refreshes; the fields follow the saved values (after a
  // save, or Use suggestion) only while they're unchanged.
  const saved = `${data.limits.default_ram_mb ?? ""}|${data.limits.default_cpus == null ? "" : formatCpus(data.limits.default_cpus)}`;
  const [base, setBase] = useState(saved);
  const [ram, setRam] = useState(saved.split("|")[0]!);
  const [cpus, setCpus] = useState(saved.split("|")[1]!);
  if (base !== saved) {
    setBase(saved);
    if (`${ram}|${cpus}` === base) {
      setRam(saved.split("|")[0]!);
      setCpus(saved.split("|")[1]!);
    }
  }
  const [problem, setProblem] = useState<string | null>(null);
  const id = useId();
  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (save.pending) return;
    const parsed = parseLimits(ram, cpus);
    if ("problem" in parsed) {
      setProblem(parsed.problem);
      save.reset();
      return;
    }
    setProblem(null);
    save.run(
      { workflow: null, ...parsed },
      { onSuccess: () => toast.success(parsed.ram_mb === null && parsed.cpus === null ? "Limits cleared" : "Limits saved") },
    );
  };
  return (
    <section className="om-card" aria-label="Repository defaults">
      <div className="om-card-h">
        <h2 className="om-card-t">Repository defaults</h2>
      </div>
      <form onSubmit={submit} noValidate>
        <div className="om-card-b act-rp-body">
          <div className="act-rp-grid-3">
            <div className="act-rp-stack">
              <label htmlFor={`${id}-ram`} className="om-label">
                RAM (MB)
              </label>
              <input
                id={`${id}-ram`}
                type="text"
                inputMode="numeric"
                className="om-fld om-mono"
                value={ram}
                onChange={(e) => setRam(e.target.value)}
                placeholder="Not set"
                aria-describedby={`${id}-ram-h`}
              />
              <span className="om-hint" id={`${id}-ram-h`}>
                Leave blank to use the server default.
              </span>
            </div>
            <div className="act-rp-stack">
              <label htmlFor={`${id}-cpus`} className="om-label">
                CPUs
              </label>
              <input
                id={`${id}-cpus`}
                type="text"
                inputMode="decimal"
                className="om-fld om-mono"
                value={cpus}
                onChange={(e) => setCpus(e.target.value)}
                placeholder="Not set"
                aria-describedby={`${id}-cpus-h`}
              />
              <span className="om-hint" id={`${id}-cpus-h`}>
                Leave blank to use the server default.
              </span>
            </div>
          </div>
          {problem ? (
            <div className="om-alert" role="alert">
              <span>{problem}</span>
            </div>
          ) : null}
          <ActionError error={save.error} />
          <div className="act-rp-actions">
            <ActionButton type="submit" variant="primary" off={save.pending}>
              {save.pending ? "Saving…" : "Save repository defaults"}
            </ActionButton>
          </div>
        </div>
      </form>
    </section>
  );
}

function WorkflowLimits({ data, repoId }: { data: RepoLimits; repoId: string }) {
  const save = useSaveLimits(repoId);
  const clear = useSaveLimits(repoId);
  const heading = useRef<HTMLHeadingElement>(null);
  const [workflow, setWorkflow] = useState("");
  const [ram, setRam] = useState("");
  const [cpus, setCpus] = useState("");
  const [problem, setProblem] = useState<string | null>(null);
  const id = useId();
  const workflows = data.limits.workflows;

  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (save.pending) return;
    if (!workflow.trim()) {
      setProblem("Enter the workflow file, for example .github/workflows/ci.yml");
      save.reset();
      return;
    }
    const parsed = parseLimits(ram, cpus);
    if ("problem" in parsed) {
      setProblem(parsed.problem);
      save.reset();
      return;
    }
    setProblem(null);
    save.run(
      { workflow: workflow.trim(), ...parsed },
      {
        onSuccess: () => {
          toast.success(parsed.ram_mb === null && parsed.cpus === null ? "Limits cleared" : "Limits saved");
          setWorkflow("");
          setRam("");
          setCpus("");
        },
      },
    );
  };
  const onClear = (path: string) => {
    if (clear.pending) return;
    clear.run(
      { workflow: path, ram_mb: null, cpus: null },
      {
        onSuccess: () => {
          toast.success("Limits cleared");
          // Its row, and the focused Clear button, are gone.
          heading.current?.focus();
        },
        onError: (error) => {
          toast.error(`Couldn't clear ${path}: ${error.message}`);
          focusIfLost(heading.current);
        },
      },
    );
  };

  return (
    <section className="om-card" aria-label="Workflow limits">
      <div className="om-card-h">
        <h2 className="om-card-t act-rp-focus" ref={heading} tabIndex={-1}>
          Workflow limits
        </h2>
        <span className="om-hint act-rp-meta">{workflows.length} set</span>
      </div>
      {workflows.length ? (
        <TableBox label="Workflow limits table">
          <thead>
            <tr>
              <th className="act-c-fill">Workflow</th>
              <th>RAM</th>
              <th>CPUs</th>
              <th className="act-c-act">Actions</th>
            </tr>
          </thead>
          <tbody>
            {workflows.map((w) => (
              <tr key={w.workflow}>
                <td className="om-mono act-rp-small act-c-fill">
                  <span className="act-clip" title={w.workflow}>
                    {w.workflow}
                  </span>
                </td>
                <td className="om-mono act-rp-small act-rp-nowrap" data-label="RAM">
                  <RamText value={w.ram_mb} />
                </td>
                <td className="om-mono act-rp-small act-rp-nowrap" data-label="CPUs">
                  <CpuText value={w.cpus} />
                </td>
                <td className="act-c-act">
                  <ActionButton size="sm" off={clear.pending} onClick={() => onClear(w.workflow)} aria-label={`Clear ${w.workflow}`}>
                    {clear.pending && clear.running?.workflow === w.workflow ? "Clearing…" : "Clear"}
                  </ActionButton>
                </td>
              </tr>
            ))}
          </tbody>
        </TableBox>
      ) : null}
      <form onSubmit={submit} noValidate>
        <div className="om-card-b act-rp-body">
          <div className="act-rp-grid">
            <div className="act-rp-stack">
              <label htmlFor={`${id}-wf`} className="om-label">
                Workflow file
              </label>
              <input
                id={`${id}-wf`}
                className="om-fld om-mono"
                required
                value={workflow}
                onChange={(e) => setWorkflow(e.target.value)}
                placeholder=".github/workflows/ci.yml"
                spellCheck={false}
              />
            </div>
            <div className="act-rp-stack">
              <label htmlFor={`${id}-ram`} className="om-label">
                RAM (MB)
              </label>
              <input
                id={`${id}-ram`}
                type="text"
                inputMode="numeric"
                className="om-fld om-mono"
                value={ram}
                onChange={(e) => setRam(e.target.value)}
                placeholder="Not set"
              />
            </div>
            <div className="act-rp-stack">
              <label htmlFor={`${id}-cpus`} className="om-label">
                CPUs
              </label>
              <input
                id={`${id}-cpus`}
                type="text"
                inputMode="decimal"
                className="om-fld om-mono"
                value={cpus}
                onChange={(e) => setCpus(e.target.value)}
                placeholder="Not set"
              />
            </div>
          </div>
          <span className="om-hint">
            Saving replaces both values for that workflow. Blank values aren't set, and leaving both blank clears the workflow's
            limits.
          </span>
          {problem ? (
            <div className="om-alert" role="alert">
              <span>{problem}</span>
            </div>
          ) : null}
          <ActionError error={save.error} />
          <div className="act-rp-actions">
            <ActionButton type="submit" variant="primary" off={save.pending}>
              {save.pending ? "Saving…" : "Save workflow limits"}
            </ActionButton>
          </div>
        </div>
      </form>
    </section>
  );
}

function GroupLimits({ data, repoId }: { data: RepoLimits; repoId: string }) {
  const save = useSaveGroups(repoId);
  const preview = usePreviewGroups(repoId);
  const [path, setPath] = useState("");
  const [parallel, setParallel] = useState("2");
  const [rentals, setRentals] = useState("0");
  const [dependencies, setDependencies] = useState(false);
  const [timing, setTiming] = useState<"off" | "order" | "balance">("off");
  const [branch, setBranch] = useState("main");
  const [event, setEvent] = useState("push");
  const [source, setSource] = useState("");
  const [result, setResult] = useState<string[]>([]);
  const policies = data.group_policies ?? [];
  const [problem, setProblem] = useState("");

  function submit(e: FormEvent) {
    e.preventDefault();
    if (!path.trim() || !/^\d+$/.test(parallel) || Number(parallel) > 16 || !/^\d+$/.test(rentals) || Number(rentals) > 64) {
      setProblem("Enter a workflow, 0 to 16 active groups and 0 to 64 rental starts.");
      save.reset();
      return;
    }
    setProblem("");
    save.run(
      { workflow_path: path.trim(), parallel: Number(parallel), rentals: Number(rentals), dependencies, timing },
      { onSuccess: () => toast.success(Number(parallel) ? "Group limits saved" : "Parallel groups disabled") },
    );
  }

  return (
    <section className="om-card" aria-labelledby="group-title">
      <div className="om-card-h">
        <h2 className="om-card-t" id="group-title">Parallel test groups</h2>
      </div>
      <div className="om-card-b act-rp-body">
        <p className="act-rp-text">
          Allow independent jobs or matrix groups to use separate slots. Each group reserves the workflow’s RAM and CPU
          limits. Rentals can incur charges and still require permission for this repository and provider.
        </p>
        {policies.map((p) => (
          <div className="act-rp-row" key={p.workflow_path}>
            <span className="act-rp-row-text">
              <span className="om-mono">{p.workflow_path}</span> · {p.parallel} active · {p.rentals} rental starts per run
              {p.dependencies ? " · Dependencies enabled" : ""}
              {p.timing === "order" ? " · Longest first" : p.timing === "balance" ? " · Inventory balancing" : ""}
            </span>
            <ActionButton type="button" off={save.pending || preview.pending} onClick={() => {
              preview.reset();
              setPath(p.workflow_path);
              setParallel(String(p.parallel));
              setRentals(String(p.rentals));
              setDependencies(!!p.dependencies);
              setTiming(p.timing ?? "off");
              setResult([]);
            }}>Edit limits</ActionButton>
          </div>
        ))}
        <form className="act-rp-body" noValidate onSubmit={submit}>
          <div className="act-rp-grid">
            <label className="act-rp-stack">
              <span className="om-label">Group workflow</span>
              <input className="om-fld om-mono" required maxLength={256} placeholder=".github/workflows/tests.yml"
                value={path} disabled={preview.pending} onChange={(e) => {
                  setPath(e.target.value);
                  setRentals("0");
                  setDependencies(false);
                  setTiming("off");
                  preview.reset();
                  setResult([]);
                }} />
            </label>
            <label className="act-rp-stack">
              <span className="om-label">Maximum active groups</span>
              <input className="om-fld" type="number" min={0} max={16} required value={parallel}
                onChange={(e) => { setParallel(e.target.value); if (!Number(e.target.value)) setRentals("0"); }} />
            </label>
            <label className="act-rp-stack">
              <span className="om-label">Rental starts per run</span>
              <input className="om-fld" type="number" min={0} max={64} required disabled={!Number(parallel)}
                value={rentals} onChange={(e) => setRentals(e.target.value)} />
            </label>
          </div>
          <label className="act-rp-check">
            <input type="checkbox" checked={dependencies} disabled={preview.pending}
              onChange={(e) => {
                preview.reset();
                setDependencies(e.target.checked);
                if (!e.target.checked && timing === "balance") setTiming("off");
                setResult([]);
              }} />
            <span>Schedule dependent jobs and share declared artifacts</span>
          </label>
          <span className="om-hint">
            With dependencies enabled, the runner can pass outputs and files between jobs, including eligible remote
            groups. File transfers require artifact retention. This option also applies to the preview.
          </span>
          <label className="act-rp-stack">
            <span className="om-label">Use past timings</span>
            <Select value={timing} onChange={(e) => setTiming(e.target.value as typeof timing)}>
              <option value="off">Off</option>
              <option value="order">Start the longest project groups first</option>
              <option value="balance" disabled={!dependencies}>Balance a project test inventory</option>
            </Select>
          </label>
          <span className="om-hint">
            Konro learns from successful default-branch push deliveries. Balancing requires dependencies, a numbered
            job and a timing report. Without an inventory the project keeps its own groups.
          </span>
          <span className="om-hint">
            Zero rental starts keeps groups local. Setting active groups to zero disables splitting and stops unfinished groups.
          </span>
          {problem ? <div className="om-alert" role="alert">{problem}</div> : null}
          <ActionError error={save.error} />
          <div className="act-rp-actions">
            <ActionButton type="submit" variant="primary" off={save.pending}>
              {save.pending ? "Saving…" : "Save group limits"}
            </ActionButton>
          </div>
        </form>
        <details>
          <summary className="om-link">Preview a workflow</summary>
          <form className="act-rp-body" noValidate onChange={() => { setResult([]); preview.reset(); }} onSubmit={(e) => {
            e.preventDefault();
            if (!source.trim() || !branch.trim()) {
              setResult(["Enter workflow YAML and a branch."]);
              return;
            }
            setResult([]);
            preview.run({ workflow: source, branch: branch.trim(), event, dependencies }, {
              onSuccess: (plan) => setResult(plan.reason ? [plan.reason] : [
                ...Object.entries(plan.dependencies ?? {}).filter(([, needs]) => needs.length > 0)
                  .map(([job, needs]) => `${job} waits for ${needs.join(", ")}`),
                ...(plan.dynamic_jobs ?? []).map((job) => `${job} groups come from the splitter`),
                ...plan.groups.map((g) => [
                  g.job, ...Object.entries(g.matrix ?? {}).map(([axis, value]) => `${axis} = ${value}`),
                  `${g.index + 1} of ${g.total}`,
                ].join(" · ")),
              ]),
            });
          }}>
            <p className="om-hint">This preview shows the declared jobs and groups. Konro verifies the checkout, inventory and capacity before assigning tests.</p>
            <fieldset className="act-rp-stack" disabled={preview.pending}>
              <label className="act-rp-stack">
                <span className="om-label">Workflow YAML</span>
                <Textarea className="om-mono" required rows={7} maxLength={524288} value={source}
                  spellCheck={false} onChange={(e) => setSource(e.target.value)} />
              </label>
              <div className="act-rp-grid">
                <label className="act-rp-stack">
                  <span className="om-label">Event</span>
                  <Select value={event} onChange={(e) => setEvent(e.target.value)}>
                    <option value="push">Push</option><option value="pull_request">Pull request</option>
                    <option value="workflow_dispatch">Manual dispatch</option>
                  </Select>
                </label>
                <label className="act-rp-stack">
                  <span className="om-label">Branch or PR base</span>
                  <input className="om-fld" required maxLength={255} value={branch} onChange={(e) => setBranch(e.target.value)} />
                </label>
              </div>
            </fieldset>
            <ActionError error={preview.error} />
            <div className="act-rp-actions">
              <ActionButton type="submit" off={preview.pending}>Preview groups</ActionButton>
            </div>
            <div role="status">{result.map((text, i) => <p className="act-rp-row-text" key={i}>{text}</p>)}</div>
          </form>
        </details>
      </div>
    </section>
  );
}

function Suggestions({ data, repoId }: { data: RepoLimits; repoId: string }) {
  const accept = useAcceptSuggestion(repoId);
  const heading = useRef<HTMLHeadingElement>(null);
  // The row whose Use was pressed: other events of the same workflow aren't "Saving…".
  const [using, setUsing] = useState<RamSuggestion | null>(null);
  const onUse = (sg: RamSuggestion) => {
    if (accept.pending || sg.suggested_ram_mb == null) return;
    setUsing(sg);
    accept.run(
      { workflow: sg.workflow, ram_mb: sg.suggested_ram_mb },
      {
        onSuccess: () => {
          toast.success(`Saved ${sg.suggested_ram_mb} MB RAM for ${sg.workflow || "the repository"}`);
          // The row's Use button, which held the focus, becomes "Already set".
          heading.current?.focus();
        },
        onError: (error) => {
          toast.error(error.message);
          focusIfLost(heading.current);
        },
      },
    );
  };
  return (
    <section className="om-card" aria-label="Suggested RAM limits">
      <div className="om-card-h">
        <h2 className="om-card-t act-rp-focus" ref={heading} tabIndex={-1}>
          Suggested RAM limits
        </h2>
      </div>
      <div className="om-card-b act-rp-body">
        <p className="act-rp-text">
          After {data.suggestion_min_runs} comparable runs, Konro suggests the highest whole-run RAM peak plus{" "}
          {data.suggestion_headroom_pct}%. Comparable runs have the same workflow and event, passed or failed, and had no overlay or
          replacement workflow. Only peaks measured by cgroup v2 count, never sampled ones, so suggestions need a RAM and CPU budget
          on this server. Runs that ran out of memory don't count: they only show that their limit was too low. Nothing changes
          until you click <strong>Use</strong>, which saves it as that workflow's RAM limit for every event, or as the repository
          default for runs that named no workflow. The CPU limit stays as it is.
        </p>
      </div>
      {data.suggestions.length ? (
        <TableBox label="Suggested RAM limits table">
          <thead>
            <tr>
              <th className="act-c-fill">Workflow</th>
              <th>Event</th>
              <th className="act-c-opt">Measured runs</th>
              <th className="act-c-opt">Highest peak</th>
              <th>Now</th>
              <th>Suggested</th>
              <th className="act-c-act">Actions</th>
            </tr>
          </thead>
          <tbody>
            {data.suggestions.map((sg) => (
              <tr key={`${sg.workflow ?? ""}\u0000${sg.event}`}>
                <td className="om-mono act-rp-small act-c-fill">
                  {sg.workflow ? (
                    <span className="act-clip" title={sg.workflow}>
                      {sg.workflow}
                    </span>
                  ) : (
                    <span className="act-rp-subtle act-clip" title="all workflows (repository default)">
                      all workflows (repository default)
                    </span>
                  )}
                  {/* The Measured runs and Highest peak columns', while they're gone. */}
                  <span className="act-line-2 act-alt">
                    <span className="act-rp-cell-marks">
                      {sg.runs} measured run(s), peak {sg.peak_mb ? `${sg.peak_mb} MB` : "-"}
                      {sg.oom_runs ? <Mark kind="blocking">{sg.oom_runs} out of memory</Mark> : null}
                    </span>
                  </span>
                </td>
                <td className="om-mono act-rp-small" data-label="Event">
                  {sg.event}
                </td>
                <td className="act-rp-num act-c-opt" data-label="Measured runs">
                  <span className="act-rp-cell-marks">
                    {sg.runs}
                    {sg.oom_runs ? <Mark kind="blocking">{sg.oom_runs} out of memory</Mark> : null}
                  </span>
                </td>
                <td className="om-mono act-rp-small act-rp-nowrap act-c-opt" data-label="Highest peak">
                  {sg.peak_mb ? `${sg.peak_mb} MB` : "-"}
                </td>
                <td className="om-mono act-rp-small act-rp-nowrap" data-label="Now">
                  {sg.current_ram_mb != null ? `${sg.current_ram_mb} MB (${sg.current_source})` : "none"}
                </td>
                <td className="om-mono act-rp-small" data-label="Suggested">
                  {sg.ready ? `${sg.suggested_ram_mb} MB` : <span className="act-rp-subtle">needs {sg.runs_needed} more</span>}
                  {sg.oom_warning ? (
                    <div className="om-hint act-rp-hint-wrap">
                      A run ran out of memory{sg.oom_max_limit_mb ? ` at ${sg.oom_max_limit_mb} MB` : ""}, so it needs more than that.
                    </div>
                  ) : null}
                  {sg.over_budget ? (
                    <div className="om-hint act-rp-hint-wrap">More than the server's RAM budget, so it can't be saved.</div>
                  ) : null}
                </td>
                <td className="act-c-act">
                  {sg.ready && !sg.over_budget && !sg.same_as_current ? (
                    <ActionButton
                      size="sm"
                      off={accept.pending}
                      onClick={() => onUse(sg)}
                      aria-label={`Use ${sg.suggested_ram_mb} MB for ${sg.workflow ?? "all workflows (repository default)"}, ${sg.event}`}
                    >
                      {accept.pending && using?.workflow === sg.workflow && using.event === sg.event ? "Saving…" : `Use ${sg.suggested_ram_mb} MB`}
                    </ActionButton>
                  ) : sg.same_as_current ? (
                    <span className="om-hint">Already set</span>
                  ) : null}
                </td>
              </tr>
            ))}
          </tbody>
        </TableBox>
      ) : (
        <div className="act-rp-pad">
          <div className="om-empty">No measured runs yet.</div>
        </div>
      )}
    </section>
  );
}
