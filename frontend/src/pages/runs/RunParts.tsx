// The parts of Run details.

import { useMemo, useRef } from "react";
import { ActionButton, useFocusAfterRemoval } from "../../components/ActionButton";
import { ActionError } from "../../components/ActionError";
import { TableBox } from "../TableBox";
import { useAuthState } from "../../lib/auth";
import { AppLink } from "../../lib/links";
import { plainLines, plainOutput, stepKey, type StepKey, type StepLog } from "../../lib/logMerge";
import { useGo } from "../../lib/nav";
import {
  formatBytes,
  formatCount,
  formatCpus,
  formatPercent,
  formatSeconds,
  formatStepDuration,
  isActive,
  plural,
  ratioWidths,
  statusGlyph,
  statusLabel,
  triggeredBy,
} from "../../lib/runFormat";
import type { LogsSnapshot } from "../../lib/runLogs";
import { formatUsdMicros, OVERFLOW_BUDGETS_HREF } from "../overflowFormat";
import {
  runHref,
  runLogTextHref,
  useCancelRun,
  useRunAgain,
  type Run,
  type RunDetails,
  type RunJob,
  type RunOverflow,
  type RunOverflowBlockReason,
  type RunReport,
} from "../../lib/runs";
import { toast } from "../../lib/toasts";
import { UtcTime } from "../../components/UtcTime";
import { StatusGlyph } from "../../omakase";
import { LogView } from "./LogView";
import { RunDuration } from "./RunDuration";
import { toastHandlers } from "./actionMessage";

function Glyph({ status, label = true }: { status: string; label?: boolean }) {
  return label ? <StatusGlyph status={statusGlyph(status)}>{statusLabel(status)}</StatusGlyph> : <StatusGlyph status={statusGlyph(status)} />;
}

function RunLink({ id }: { id: string }) {
  return (
    <AppLink href={runHref(id)} className="om-link om-mono">
      {id}
    </AppLink>
  );
}

export function stepCounts(details: RunDetails): { passed: number; failed: number; total: number } {
  let passed = 0;
  let failed = 0;
  let total = 0;
  for (const job of details.jobs) {
    for (const step of job.steps) {
      total += 1;
      if (step.status === "passed") passed += 1;
      if (step.status === "failed") failed += 1;
    }
  }
  return { passed, failed, total };
}

export function RunMarks({ details }: { details: RunDetails }) {
  const run = details.run;
  const { passed, failed, total } = stepCounts(details);
  const w = ratioWidths(passed, failed, total);
  return (
    <div className="act-run-marks">
      <Glyph status={run.status} />
      {run.group ? (
        <span className="om-mark om-m-all om-mono act-mark-clip">
          <span className="act-clip" title={run.group}>
            {run.group}
          </span>
        </span>
      ) : null}
      {run.private ? <span className="om-mark om-m-sealed">Private</span> : null}
      {run.has_overlay ? <span className="om-mark om-l-feat">overlay</span> : null}
      {run.has_replacement_workflow ? <span className="om-mark om-m-adv om-mk-hollow">Replacement workflow</span> : null}
      {run.partial ? (
        <span className="om-mark om-m-adv om-mk-hollow">{run.rerun_of_run_id ? "Partial: reruns failed jobs" : "Partial run"}</span>
      ) : null}
      {run.reused ? <span className="om-mark om-l-feat">Reused result</span> : null}
      <span className="om-tline">
        <span className="om-ratio act-ratio-90" aria-hidden="true">
          {total > 0 && w.pass > 0 ? <span className="om-r-pass" style={{ width: `${w.pass}%` }} /> : null}
          {total > 0 && w.fail > 0 ? <span className="om-r-fail" style={{ width: `${w.fail}%` }} /> : null}
        </span>
        <span>{total > 0 ? `${passed} of ${total} steps passed` : "Waiting for steps"}</span>
      </span>
    </div>
  );
}

/** Run details' heading: where the focus goes when the button that had it goes. */
export const RUN_TITLE = "run-title";

function rentedSlot(run: Run): boolean {
  return run.resources?.slot_id?.startsWith("overflow-") ?? false;
}

function activeRunText(run: Run, overflow?: RunOverflow | null): string {
  if (run.status === "queued") {
    return run.wait_reason && run.wait_reason !== "Ready to start"
      ? `Queued: ${run.wait_reason}.`
      : "This run is queued and starts automatically as soon as capacity is available.";
  }
  if (!rentedSlot(run)) return "This run uses a local slot. Logs refresh every 1.5 seconds.";
  const provider = overflow?.profile_id ? ` on ${overflow.profile_id}` : "";
  return overflow?.machine || run.resources?.overflow_machine
    ? `This run uses a rented machine${provider}. Logs refresh every 1.5 seconds.`
    : `Konro is preparing this run for a rented machine${provider}. Logs refresh every 1.5 seconds.`;
}

export function StopBar({
  run,
  overflow,
  overflowBlockReason,
}: {
  run: Run;
  overflow?: RunOverflow | null;
  overflowBlockReason?: RunOverflowBlockReason | null;
}) {
  const cancel = useCancelRun();
  const button = useRef<HTMLButtonElement>(null);
  // The run ended, so this bar goes: the page's heading takes the focus.
  useFocusAfterRemoval(button, RUN_TITLE);
  const showBudgetLink = run.status === "queued" && overflowBlockReason != null;
  return (
    <div className="om-card act-bar">
      <span className="om-spin" aria-hidden="true" />
      <span className="act-bar-text">
        {activeRunText(run, overflow)}
        {showBudgetLink ? (
          <>
            {" "}
            <AppLink href={OVERFLOW_BUDGETS_HREF} className="om-link">
              Review overflow budgets
            </AppLink>
          </>
        ) : null}
      </span>
      <ActionButton
        ref={button}
        variant="danger"
        size="sm"
        off={cancel.pending}
        onClick={() =>
          void cancel.run(
            run.id,
            toastHandlers(
              "Stopping the run…",
              (r) => (r.status === "cancelled" ? "Run stopped" : "Stop requested: the run stops in a moment"),
              "Couldn't stop the run.",
            ),
          )
        }
      >
        {cancel.pending ? "Stopping…" : "Stop run"}
      </ActionButton>
    </div>
  );
}

export function RunError({ run }: { run: Run }) {
  if (!run.error_message) return null;
  return (
    <div className="om-alert" role="alert">
      <svg width="18" height="18" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.6" aria-hidden="true" className="act-alert-ic">
        <circle cx="8" cy="8" r="6" />
        <path d="M8 4.5v4M8 10.8v.4" />
      </svg>
      <div className="act-alert-body">
        <strong className="act-strong">{run.error_message}</strong>
        <span className="act-ink2">
          {run.replaced_by_run_id ? (
            <>
              Superseded by newer run <RunLink id={run.replaced_by_run_id} /> in the same group.
            </>
          ) : (
            "Inspect the failed step output below, then fix the workflow or re-run the commit."
          )}
        </span>
      </div>
    </div>
  );
}

export function ReusedCard({ run }: { run: Run }) {
  const again = useRunAgain();
  const go = useGo();
  return (
    <div className="om-card act-bar">
      <div className="act-bar-col">
        <strong className="act-strong">Reused result: nothing ran</strong>
        <span className="act-ink2">
          {run.reused_from_run_id ? (
            <>
              Run <RunLink id={run.reused_from_run_id} />
            </>
          ) : (
            "An earlier run"
          )}{" "}
          passed recently with the same commit, workflow, settings, secrets, runner image and act version. Actions such as{" "}
          <span className="om-mono">@v4</span> and outside services can change even when the commit doesn't.
        </span>
        <ActionError error={again.error} />
      </div>
      <ActionButton
        variant="primary"
        size="sm"
        off={again.pending}
        onClick={() =>
          void again.run(run.id, {
            onSuccess: (next) => {
              toast.success(`Run ${next.id} queued`);
              go(runHref(next.id));
            },
          })
        }
      >
        {again.pending ? "Queueing…" : "Run again"}
      </ActionButton>
    </div>
  );
}

export function PartialCard({ run }: { run: Run }) {
  return (
    <div className="om-card act-note-card">
      {run.rerun_of_run_id ? (
        <strong className="act-strong">
          Partial — reruns failed jobs of run <RunLink id={run.rerun_of_run_id} />
        </strong>
      ) : (
        <strong className="act-strong">Partial run: only some jobs ran</strong>
      )}
      <span className="act-ink2">
        {run.job ? (
          <>
            Only job <span className="om-mono">{run.job}</span> and the jobs it needs ran.
          </>
        ) : (
          "A job was chosen for this run."
        )}{" "}
        {run.rerun_of_run_id ? "Same commit, workflow, event and settings as that run. " : ""}A pass here doesn't mean the whole workflow
        passed.
      </span>
    </div>
  );
}

export function RerunsCard({ run, rerunJobs }: { run: Run; rerunJobs: readonly string[] }) {
  if (run.reruns && run.reruns.length > 0) {
    return (
      <div className="om-card act-note-card">
        <strong className="act-strong">Failed jobs rerun</strong>
        <span className="act-ink2">
          Each failed job was rerun in its own partial run, at the same commit. Jobs skipped because a job they need failed weren't rerun.
        </span>
        <ul className="act-reruns">
          {run.reruns.map((r) => (
            <li key={r.run_id}>
              <RunLink id={r.run_id} />
              {r.job ? (
                <>
                  {" "}
                  · job <span className="om-mono">{r.job}</span>
                </>
              ) : null}{" "}
              · {r.status}
            </li>
          ))}
        </ul>
      </div>
    );
  }
  if (rerunJobs.length === 0) return null;
  return (
    <div className="om-card act-note-card">
      <strong className="act-strong">Rerun failed jobs</strong>
      <span className="act-ink2">
        <strong>Rerun failed jobs</strong> starts one partial run per failed job (
        {rerunJobs.map((j, i) => (
          <span key={j}>
            <span className="om-mono">{j}</span>
            {i < rerunJobs.length - 1 ? ", " : ""}
          </span>
        ))}
        ) at commit <span className="om-mono">{run.commit_sha}</span>, with this run's workflow, event and settings. Jobs a failed job needs run
        again too. Jobs skipped because a job they need failed aren't rerun: use <strong>Re-run commit</strong> for a full result.
      </span>
    </div>
  );
}

export function FailuresCard({ report }: { report: RunReport | undefined }) {
  if (!report || !report.failures_text || !report.failures) return null;
  const f = report.failures;
  return (
    <section className="om-card" aria-labelledby="run-failures-t">
      <div className="om-card-h">
        <h2 className="om-card-t" id="run-failures-t">
          {f.failed_tests.length > 0 ? "Failed tests" : "Failure summary"}
        </h2>
        {f.formats.length > 0 ? <span className="om-mono act-meta">{f.formats.join(", ")}</span> : null}
      </div>
      <div className="om-card-b">
        <pre className="om-log-pre act-log-pre">{report.failures_text}</pre>
        <p className="om-hint act-hint-top">
          Read from the step logs and kept test report artifacts. Agents get the same summary with the MCP tool{" "}
          <span className="om-mono">get_run_failures</span>.
        </p>
      </div>
    </section>
  );
}

export function OverlayCard({ details }: { details: RunDetails }) {
  const files = details.run.overlay_files ?? [];
  if (files.length === 0 && !details.replacement_workflow) return null;
  return (
    <section className="om-card" aria-labelledby="run-overlay-t">
      <div className="om-card-h">
        <h2 className="om-card-t" id="run-overlay-t">
          Overlay and workflow override
        </h2>
        {details.run.private ? <span className="om-mark om-m-sealed">Hidden from viewers</span> : null}
      </div>
      <div className="om-card-b act-col-12">
        {files.length > 0 ? (
          <div>
            <div className="om-hint act-hint-bottom">Files overlaid onto checkout before running act:</div>
            <div className="act-files">
              {files.map((path) => (
                <span key={path} className="om-mono act-file">
                  {path}
                </span>
              ))}
            </div>
          </div>
        ) : null}
        {details.replacement_workflow ? (
          <details className="om-step-detail act-details">
            <summary className="om-step-summary act-summary">
              <span className="om-mark om-m-adv om-mk-hollow">Workflow YAML</span>
              <span className="act-step-name">Inspect replacement workflow</span>
            </summary>
            <pre className="om-log-pre act-log-pre">{details.replacement_workflow}</pre>
          </details>
        ) : null}
      </div>
    </section>
  );
}

export function ArtifactsCard({ report, isPrivate }: { report: RunReport | undefined; isPrivate: boolean }) {
  const a = report?.artifacts;
  if (!a || (a.files.length === 0 && !a.kept_at)) return null;
  return (
    <section className="om-card act-flush" aria-label="Artifacts">
      <div className="om-card-h">
        <h2 className="om-card-t">Artifacts</h2>
        {isPrivate ? <span className="om-mark om-m-sealed">Hidden from viewers</span> : null}
        <span className="om-hint act-push">
          {formatBytes(a.total_bytes)}
          {a.expires_at ? (
            <>
              {" "}
              · deleted after <UtcTime iso={a.expires_at} />
            </>
          ) : null}
        </span>
      </div>
      {a.truncated || a.note ? (
        <div className="om-card-b">
          <p className="om-hint act-m0">
            {a.truncated ? "Some artifacts weren't kept. " : ""}
            {a.note}
          </p>
        </div>
      ) : null}
      {a.files.length > 0 ? (
        <TableBox label="Kept artifacts table">
          <thead>
            <tr>
              <th scope="col">Artifact</th>
              <th scope="col" className="act-c-fill">
                File
              </th>
              <th scope="col" className="act-right">
                Size
              </th>
              <th scope="col" className="act-c-act">
                <span className="om-sr">Download</span>
              </th>
            </tr>
          </thead>
          <tbody>
            {a.files.map((f) => (
              <tr key={f.id}>
                <td className="om-mono act-cell-mono" data-label="Artifact">
                  <span className="act-clip act-name-clip" title={f.artifact}>
                    {f.artifact}
                  </span>
                </td>
                <td className="om-mono act-cell-mono act-c-fill" data-label="File">
                  <span className="act-clip" title={f.path}>
                    {f.path}
                  </span>
                </td>
                <td className="om-mono act-cell-mono act-right" data-label="Size">
                  {formatBytes(f.size_bytes)}
                </td>
                <td className="act-c-act">
                  {/* A real link: the download is a cookie-authenticated GET, never fetch. */}
                  <a className="om-link" href={f.download_url} download aria-label={`Download ${f.path}`}>
                    Download
                  </a>
                </td>
              </tr>
            ))}
          </tbody>
        </TableBox>
      ) : null}
    </section>
  );
}

// ---- Steps ----

function GroupTimings({ timing: t }: { timing: NonNullable<Run["timing"]> }) {
  const ms = (value: number | null) => value === null ? "—" : formatSeconds(value / 1000);
  const cost = t.estimated_usd_micros;
  return (
    <div className="om-card-b act-stack">
      <strong>Elapsed from enqueue · Forecast {ms(t.forecast_ms)} · Actual {ms(t.actual_ms)}</strong>
      {t.delegated_job && t.predicted_job_ms !== null ? (
        <span>
          {t.delegated_job} · Together estimate {ms(t.together_ms)} · Planned {ms(t.predicted_job_ms)}
          {" · "}Actual {ms(t.actual_job_ms)}
        </span>
      ) : null}
      {t.reported_tests ? (
        <span>{t.reported_tests} reported tests · Summed test time {ms(t.reported_test_ms)}</span>
      ) : null}
      <span className="om-hint">
        {t.workers} potential slots · Finished worker time {ms(t.worker_ms)} · Setup {ms(t.setup_ms)}
        {" · "}Provisioning {ms(t.provisioning_ms)} · Transfer {ms(t.transfer_ms)}
        {" · "}Peak per worker {t.peak_worker_ram_bytes === null ? "—" : formatBytes(t.peak_worker_ram_bytes)}
        {" · "}Estimated rentals {cost === null ? "unknown" : `$${(cost / 1e6).toFixed(6)}`}
        {t.cost_pending ? " (pending)" : ""}
      </span>
    </div>
  );
}

export function GroupsCard({ run }: { run: Run }) {
  if (!run.groups?.length) return null;
  const completed = run.groups.filter((g) => !isActive(g.status)).length;
  return (
    <section className="om-card" aria-labelledby="test-groups-title">
      <div className="om-card-h">
        <h2 className="om-card-t" id="test-groups-title">Test groups</h2>
        <span className="om-hint">{completed} of {run.groups.length} finished</span>
      </div>
      {run.timing ? <GroupTimings timing={run.timing} /> : null}
      {run.dependency_jobs?.length ? (
        <ul className="om-card-b act-group-list" aria-label="Job dependencies">
          {run.dependency_jobs.map((job, i) => (
            <li className="act-stack" key={i}>
              <strong>{job.job} · {job.state}</strong>
              {job.needs.length ? <span className="om-hint">Needs {job.needs.join(", ")}</span> : null}
              {job.reason ? <span>{job.reason}</span> : null}
            </li>
          ))}
        </ul>
      ) : null}
      <ol className="om-card-b act-group-list">
        {run.groups.map((g) => (
          <li key={`${g.position}-${g.attempt}`} className="act-stack">
            <div className="act-group-row">
              <strong>Group {g.position} · {g.job}{Object.entries(g.matrix ?? {}).map(
                ([axis, value]) => ` · ${axis} = ${value}`,
              )}</strong>
              <Glyph status={g.status} />
            </div>
            <span className="om-hint">
              Attempt {g.attempt} · {g.slot ?? "Waiting for a slot"} · Queue {formatSeconds(g.queue_seconds)}
              {" · "}Setup {formatSeconds(g.setup_seconds)} · Execution {formatSeconds(g.execution_seconds)}
              {g.artifacts ? ` · ${g.artifacts} artifact files` : ""}
            </span>
            {g.error_message ? <span className="act-cell-sm">{g.error_message}</span> : null}
          </li>
        ))}
      </ol>
    </section>
  );
}

export function StepsView({
  details,
  open,
  onToggle,
  logs,
}: {
  details: RunDetails;
  open: ReadonlySet<StepKey>;
  onToggle: (key: StepKey) => void;
  logs: LogsSnapshot;
}) {
  const failed = useLogsFailed(logs);
  if (details.jobs.length === 0) {
    return (
      <div className="om-empty">
        {isActive(details.run.status) ? "Preparing fresh workspace and waiting for runner output…" : "No step output was recorded for this run."}
      </div>
    );
  }
  return (
    <>
      {failed ? (
        <p className="act-refresh-note" role="status">
          Couldn't load some logs. It'll try again.
        </p>
      ) : null}
      {details.jobs.map((job) => (
        <JobCard key={job.job_id} runId={details.run.id} job={job} open={open} onToggle={onToggle} logs={logs} />
      ))}
    </>
  );
}

function JobCard({
  runId,
  job,
  open,
  onToggle,
  logs,
}: {
  runId: string;
  job: RunJob;
  open: ReadonlySet<StepKey>;
  onToggle: (key: StepKey) => void;
  logs: LogsSnapshot;
}) {
  return (
    <section className="om-card" aria-label={`Job ${job.job_name}`}>
      <div className="om-card-h">
        <h2 className="om-card-t">{job.job_name}</h2>
        <span className="om-mono act-meta">{job.job_id}</span>
        <div className="act-push">
          <Glyph status={job.status} />
        </div>
      </div>
      <div className="om-card-b act-steps">
        {job.steps.map((step) => {
          const key = stepKey(step.job_id, step.step_id);
          const isOpen = open.has(key);
          const bodyId = `step-${encodeURIComponent(key).replace(/[^A-Za-z0-9_-]/g, "_")}`;
          return (
            <div key={key} className="om-step-detail act-step" data-step-id={step.step_id} data-job-id={step.job_id}>
              <button
                type="button"
                className="om-step-summary act-step-btn"
                aria-expanded={isOpen}
                aria-controls={isOpen ? bodyId : undefined}
                onClick={() => onToggle(key)}
              >
                <span className={isOpen ? "act-caret act-caret-open" : "act-caret"} aria-hidden="true" />
                <span className="act-step-icon">
                  {step.status === "running" ? <span className="om-spin-d" aria-hidden="true" /> : <Glyph status={step.status} label={false} />}
                </span>
                <span className="act-step-name">{step.step_name}</span>
                <span className="om-mark om-m-all">{(step.stage || "main").toLowerCase()}</span>
                <span className="om-step-t">{statusLabel(step.status)}</span>
                <span className="om-step-t act-step-dur" title="Step duration">
                  {formatStepDuration(step.duration_seconds)}
                </span>
              </button>
              {isOpen ? (
                <div className="act-step-body" id={bodyId}>
                  <StepLogBody
                    log={logs.logs.get(key)}
                    label={`Log of ${job.job_name} / ${step.step_name}`}
                    running={step.status === "running"}
                    textHref={runLogTextHref(runId, { jobId: step.job_id, stepId: step.step_id })}
                  />
                </div>
              ) : null}
            </div>
          );
        })}
      </div>
    </section>
  );
}

function StepLogBody({ log, label, running, textHref }: { log: StepLog | undefined; label: string; running: boolean; textHref: string }) {
  if (!log || !log.loaded) {
    return (
      <pre className="om-log-pre act-log-pre act-log-loading" aria-busy="true">
        Loading output…
      </pre>
    );
  }
  return <LogView lines={log.lines} text={() => log.text} chars={log.text.length} label={label} follow={running} textHref={textHref} />;
}

/** The last log request failed. Not while signed out: the banner says so, and logs wait for sign-in. */
function useLogsFailed(logs: LogsSnapshot): boolean {
  const auth = useAuthState();
  return logs.error != null && !auth.signedOut && auth.block === null;
}

export function PlainOutput({ details, logs }: { details: RunDetails; logs: LogsSnapshot }) {
  const failed = useLogsFailed(logs);
  const map = logs.logs;
  const lines = useMemo(() => plainLines(details.jobs, map), [details.jobs, map]);
  const chars = useMemo(() => {
    let n = 0;
    for (const log of map.values()) n += log.text.length;
    return n;
  }, [map]);
  const loading = details.jobs.some((j) => j.steps.some((s) => !map.get(stepKey(s.job_id, s.step_id))?.loaded));
  return (
    <section className="om-card" aria-labelledby="run-raw-t">
      <div className="om-card-h">
        <h2 className="om-card-t" id="run-raw-t">
          Combined plain-text log
        </h2>
        {loading && !failed ? <span className="om-hint act-push">Loading…</span> : null}
      </div>
      <div className="om-card-b">
        {failed ? (
          <p className="act-refresh-note" role="status">
            Couldn't load some logs. It'll try again.
          </p>
        ) : null}
        <LogView
          lines={lines}
          text={() => plainOutput(details.jobs, map)}
          chars={chars}
          label="Combined plain-text log"
          follow={isActive(details.run.status)}
          textHref={runLogTextHref(details.run.id)}
        />
      </div>
    </section>
  );
}

export function SlotLifecycle({ run, overflow }: { run: Run; overflow?: RunOverflow | null }) {
  const active = isActive(run.status);
  const remote = rentedSlot(run);
  const rental = Boolean(overflow || run.resources?.overflow_machine || run.resources?.overflow_usage_pending);
  return (
    <section className="om-card" aria-labelledby="run-slot-t">
      <div className="om-card-h">
        <h2 className="om-card-t" id="run-slot-t">
          Slot lifecycle
        </h2>
      </div>
      <div className="om-card-b act-slot">
        {/* Omakase's RunSteps markup, with times as <time> elements (its `time` takes text only). */}
        <ol aria-label="Slot lifecycle" className="act-slot-steps">
          <SlotStep done time={run.created_at}>
            Queued run <span className="om-mono">{run.id}</span>
          </SlotStep>
          <SlotStep done={!!run.started_at} time={run.started_at}>
            {remote ? "Started setup for a rented machine" : "Cloned repository into isolated slot workspace"}
          </SlotStep>
          {remote ? (
            !active && <SlotStep done time={run.finished_at}>Run ended</SlotStep>
          ) : active ? (
            <SlotStep done={false}>Delete workspace and destroy job containers</SlotStep>
          ) : (
            <SlotStep done time={run.finished_at}>
              {rental ? "Cleaned up the local workspace and containers" : "Deleted workspace and destroyed all job containers"}
            </SlotStep>
          )}
          {rental && <RentalCleanup run={run} overflow={overflow} />}
        </ol>
      </div>
    </section>
  );
}

// Cleanup can outlive the run or a failed setup that sent it back to a local slot.
function RentalCleanup({ run, overflow }: { run: Run; overflow?: RunOverflow | null }) {
  const settled = overflow ? overflow.state === "settled" : run.resources?.overflow_minutes != null;
  const inferred = Boolean(overflow && settled && overflow.finished_inferred);
  if (inferred) {
    return <SlotStep done={false}>Rented machine not found in listing (estimated, may update later)</SlotStep>;
  }
  if (settled) return <SlotStep done>Rented machine released</SlotStep>;
  if (rentedSlot(run) && isActive(run.status)) {
    return <SlotStep done={false}>Release the rented machine after this run</SlotStep>;
  }
  const hasMachine = Boolean(overflow?.machine || run.resources?.overflow_machine);
  return (
    <SlotStep done={false}>
      {hasMachine ? "Rented machine cleanup pending" : "Machine request unconfirmed"}
    </SlotStep>
  );
}

function SlotStep({ done, time, children }: { done: boolean; time?: string | null; children: React.ReactNode }) {
  return (
    <li className={done ? "om-step" : "om-step om-step-todo"}>
      <StatusGlyph status={done ? "done" : "open"} />
      <span className="act-slot-label">{children}</span>
      {time ? (
        <span className="om-step-t">
          <UtcTime iso={time} />
        </span>
      ) : null}
    </li>
  );
}

export function ContainersCard({ run }: { run: Run }) {
  const containers = run.resources?.containers ?? [];
  if (containers.length === 0) return null;
  return (
    <section className="om-card act-flush" aria-label="Peak RAM per container">
      <div className="om-card-h">
        <h2 className="om-card-t">Peak RAM per container</h2>
        <span className="om-mark om-m-all">Sampled</span>
      </div>
      <TableBox label="Peak RAM per container table">
        <thead>
          <tr>
            <th scope="col">Container</th>
            <th scope="col" className="act-c-fill">
              Image
            </th>
            <th scope="col" className="act-right">
              Peak RAM
            </th>
            <th scope="col" className="act-right">
              Peak CPU
            </th>
          </tr>
        </thead>
        <tbody>
          {containers.map((c) => (
            <tr key={c.name}>
              <td className="om-mono act-cell-sm" data-label="Container">
                <span className="act-clip act-name-clip" title={c.name}>
                  {c.name}
                </span>
              </td>
              <td className="om-mono act-cell-sm act-subtle act-c-fill" data-label="Image">
                <span className="act-clip" title={c.image}>
                  {c.image}
                </span>
              </td>
              <td className="om-mono act-cell-mono act-right" data-label="Peak RAM">
                {formatBytes(c.peak_ram_bytes)}
              </td>
              <td className="om-mono act-cell-mono act-right" data-label="Peak CPU">
                {formatPercent(c.peak_cpu_percent)}
              </td>
            </tr>
          ))}
        </tbody>
      </TableBox>
      <p className="om-hint act-containers-note">
        RAM in use as Docker reports it, without page cache the kernel can free. Sampled every few seconds, so short spikes can be missed.
      </p>
    </section>
  );
}

// ---- Properties ----

function Prop({ k, children }: { k: string; children: React.ReactNode }) {
  return (
    <div className="om-prop">
      <span className="om-prop-k">{k}</span>
      <span>{children}</span>
    </div>
  );
}

/** The limits line: "512 MB / 2 CPU (request)", or each source when they differ. */
export function limitsText(res: NonNullable<Run["resources"]>): string {
  const ram = res.requested_ram_mb != null ? `${res.requested_ram_mb} MB` : "unlimited RAM";
  const cpu = res.requested_cpus != null ? `${formatCpus(res.requested_cpus)} CPU` : "unlimited CPU";
  let source = "";
  if (res.ram_limit_source && res.cpu_limit_source && res.ram_limit_source !== res.cpu_limit_source) {
    source = ` (RAM: ${res.ram_limit_source}, CPU: ${res.cpu_limit_source})`;
  } else if (res.ram_limit_source || res.cpu_limit_source) {
    source = ` (${res.ram_limit_source || res.cpu_limit_source})`;
  }
  return `${ram} / ${cpu}${source}`;
}

function OverflowRentalCard({ overflow, remote }: { overflow: RunOverflow; remote: boolean }) {
  const settled = overflow.state === "settled";
  const inferred = settled && Boolean(overflow.finished_inferred);
  const stateMark = inferred ? (
    <span className="om-mark om-m-adv om-mk-hollow">Estimated, machine not found</span>
  ) : settled ? (
    <span className="om-mark om-m-all">Final</span>
  ) : overflow.state === "pending" ? (
    <span className="om-mark om-m-adv om-mk-dots">{overflow.machine ? "Cleanup pending" : "Request unconfirmed"}</span>
  ) : (
    <span className="om-mark om-l-feat">Held</span>
  );

  const noteParts: string[] = [];
  if (inferred) {
    noteParts.push(
      "Estimated end time because the machine was missing from a complete provider listing. Deletion was not verified and this figure may be corrected if the machine appears later.",
    );
    if (overflow.overrun) noteParts.push("Runtime exceeded the initial reservation.");
  } else if (settled) {
    noteParts.push("Final local estimate from provider request through confirmed deletion.");
    if (overflow.overrun) noteParts.push("Runtime exceeded the initial reservation.");
  } else if (overflow.state === "pending") {
    noteParts.push(
      overflow.machine
        ? "Cleanup is still pending and the hold stays active until deletion is confirmed."
        : "Provider request was not confirmed and the hold stays active until reconciliation completes.",
    );
  } else {
    noteParts.push("Reservation held until the rented machine is confirmed deleted.");
  }
  if (!remote) noteParts.push("This run fell back to a local slot after an overflow attempt.");
  if (overflow.cost_unknown) noteParts.push("No hourly price was recorded for this lease.");

  return (
    <div className="om-stat" aria-label="Overflow rental">
      <div className="act-stat-h">
        <span className="om-stat-k">{remote ? "Overflow rental" : "Overflow rental (local fallback)"}</span>
        {stateMark}
      </div>
      <Prop k="Provider">
        <span className="om-mono act-cell-sm">{overflow.profile_id}</span>
      </Prop>
      {overflow.machine ? (
        <Prop k="Machine">
          <span className="om-mono act-cell-sm">{overflow.machine}</span>
        </Prop>
      ) : null}
      {settled && overflow.minutes != null ? (
        <Prop k="Machine time">
          <span className="om-mono act-cell-mono">{overflow.minutes.toFixed(2)} machine minutes</span>
        </Prop>
      ) : overflow.held_minutes != null ? (
        <Prop k="Held time">
          <span className="om-mono act-cell-mono">{overflow.held_minutes.toFixed(2)} machine minutes</span>
        </Prop>
      ) : null}
      {overflow.cost_unknown ? (
        <Prop k={settled ? "Estimated charge" : "Held amount"}>
          <span className="act-cell-sm">Not priced</span>
        </Prop>
      ) : settled && overflow.estimated_usd_micros != null ? (
        <Prop k="Estimated charge">
          <span className="om-mono act-cell-mono">{formatUsdMicros(overflow.estimated_usd_micros)}</span>
        </Prop>
      ) : overflow.held_usd_micros != null ? (
        <Prop k="Held amount">
          <span className="om-mono act-cell-mono">{formatUsdMicros(overflow.held_usd_micros)}</span>
        </Prop>
      ) : null}
      <span className="om-stat-d">{noteParts.join(" ")}</span>
    </div>
  );
}

export function RunRail({
  run,
  overflow,
  overflowBlockReason,
}: {
  run: Run;
  overflow?: RunOverflow | null;
  overflowBlockReason?: RunOverflowBlockReason | null;
}) {
  const res = run.resources ?? null;
  const hasLimits = !!res && (res.requested_ram_mb != null || res.requested_cpus != null);
  const remote = rentedSlot(run);
  const hasRes = !!res && !remote && (res.sample_count > 0 || res.peak_ram_bytes != null || hasLimits || res.oom_killed);
  const sampled = !res || res.sampled;
  const sampledRam = res ? (res.sampled_peak_ram_bytes ?? (res.sampled ? res.peak_ram_bytes : null)) : null;
  return (
    <aside className="act-run-rail" aria-label="Run properties">
      <div>
        <h2 className="om-section-t act-rail-t">Properties</h2>
        <Prop k="Status">
          <Glyph status={run.status} />
        </Prop>
        {run.status === "queued" && run.wait_reason && run.wait_reason !== "Ready to start" ? (
          <Prop k="Queue reason">
            <span className="act-cell-sm">
              {run.wait_reason}
              {overflowBlockReason != null ? (
                <>
                  {" "}
                  <AppLink href={OVERFLOW_BUDGETS_HREF} className="om-link">
                    Budgets
                  </AppLink>
                </>
              ) : null}
            </span>
          </Prop>
        ) : null}
        <Prop k="Repository">
          <span className="act-strong5">{run.repo}</span>
        </Prop>
        <Prop k="Ref">
          <span className="om-mono act-cell-mono">{run.ref}</span>
        </Prop>
        <Prop k="Commit">
          <span className="om-mono act-cell-mono">{run.commit_sha ? run.commit_sha.slice(0, 12) : "—"}</span>
        </Prop>
        {run.pull_request ? (
          <Prop k={`PR #${run.pull_request.number}`}>
            <span className="act-stack">
              {run.pull_request.mode === "merge" ? "Proposed merge" : "PR head"}
              {run.pull_request.mode === "merge" ? (
                <>
                  <span className="om-mono act-cell-sm" title={run.pull_request.head_sha}>
                    Head {run.pull_request.head_sha.slice(0, 12)}
                  </span>
                  <span className="om-mono act-cell-sm" title={run.pull_request.base_sha ?? ""}>
                    Base {run.pull_request.base_sha?.slice(0, 12)}
                  </span>
                </>
              ) : null}
              <span className="om-mono act-cell-sm" title={run.pull_request.tested_sha}>
                Revision {run.pull_request.tested_sha.slice(0, 12)}
              </span>
            </span>
          </Prop>
        ) : null}
        <Prop k="Workflow">
          <span className="om-mono act-cell-sm">{run.workflow || ".github/workflows"}</span>
        </Prop>
        {run.reused ? (
          <Prop k="Reused from">
            <span className="om-mono act-cell-sm">{run.reused_from_run_id ? <RunLink id={run.reused_from_run_id} /> : "—"}</span>
          </Prop>
        ) : null}
        {run.partial ? (
          <Prop k="Jobs">
            <span className="om-mark om-m-adv om-mk-hollow">Partial</span>
            {run.job ? <span className="om-mono act-cell-sm"> {run.job}</span> : null}
          </Prop>
        ) : null}
        <Prop k="Event">
          <span className="om-mono act-cell-sm">{run.event || "push"}</span>
        </Prop>
        {run.group ? (
          <Prop k="Group">
            <span className="om-mono act-cell-sm">{run.group}</span>
          </Prop>
        ) : null}
        {run.replaced_by_run_id ? (
          <Prop k="Replaced by">
            <span className="act-cell-sm">
              <RunLink id={run.replaced_by_run_id} />
            </span>
          </Prop>
        ) : null}
        <Prop k="Triggered by">
          <span className="om-mono act-cell-sm">{triggeredBy(run.triggered_by)}</span>
        </Prop>
        <Prop k="Visibility">
          {run.private ? <span className="om-mark om-m-sealed">Private</span> : <span className="om-mark om-m-all">Standard</span>}
        </Prop>
      </div>

      <div className="om-stat">
        <span className="om-stat-k">Timing</span>
        <span className="om-stat-v">
          <RunDuration run={run} empty="—" />
        </span>
        <span className="om-stat-d">
          Run time on <span className="om-mono">{res?.slot_id || "pending slot"}</span>. Queue wait:{" "}
          <span className="om-mono">{formatSeconds(run.queue_seconds)}</span>.
          {res?.overflow_machine && (
            <>
              {" "}{remote ? "Machine" : "Remote setup attempt"}{" "}
              <span className="om-mono">{res.overflow_machine}</span>
              {res.overflow_minutes != null && (
                <>
                  {" "}· {res.overflow_minutes.toFixed(2)} machine minutes
                  {overflow?.state === "settled" && overflow.finished_inferred ? " (estimated)" : ""}
                </>
              )}
            </>
          )}
        </span>
      </div>

      {overflow ? <OverflowRentalCard overflow={overflow} remote={remote} /> : null}

      {remote && res && hasLimits && (
        <div className="om-stat" aria-label="Requested resources">
          <span className="om-stat-k">Requested resources</span>
          <span className="om-mono act-cell-sm">{limitsText(res)}</span>
          <span className="om-stat-d">Konro does not sample resource usage on rented machines.</span>
        </div>
      )}
      {hasRes && res ? (
        <div className="om-stat" aria-label="Resource usage">
          <div className="act-stat-h">
            <span className="om-stat-k">Resource usage</span>
            <span className="om-mark om-m-all">{sampled ? "Sampled" : "Measured (cgroup v2)"}</span>
          </div>
          {hasLimits ? (
            <Prop k="Limits">
              <span className="om-mono act-cell-sm">{limitsText(res)}</span>
            </Prop>
          ) : null}
          <div className="om-prop">
            <span className="om-prop-k" title="RAM in use, without page cache the kernel can free">
              Peak RAM (sampled)
            </span>
            <span className="om-mono act-cell-mono">{sampledRam != null ? formatBytes(sampledRam) : "—"}</span>
          </div>
          {!sampled ? (
            <div className="om-prop">
              <span className="om-prop-k" title="cgroup v2 memory.peak, which also counts page cache">
                Peak RAM incl. cache
              </span>
              <span className="om-mono act-cell-mono">{res.peak_ram_bytes != null ? formatBytes(res.peak_ram_bytes) : "—"}</span>
            </div>
          ) : null}
          <Prop k="Peak CPU (sampled)">
            <span className="om-mono act-cell-mono">{formatPercent(res.peak_cpu_percent)}</span>
          </Prop>
          <Prop k={sampled ? "CPU time (sampled)" : "CPU time"}>
            <span className="om-mono act-cell-mono">{formatSeconds(res.cpu_seconds)}</span>
          </Prop>
          <span className="om-stat-d">
            {sampled
              ? `Sampled via sidecar Docker API (${formatCount(res.sample_count)} ${plural(res.sample_count, "sample", "samples")})${res.oom_killed ? " · OOM killed" : ""}; may miss short peaks and Docker builds. RAM leaves out page cache.`
              : `Whole-run cgroup v2 total across jobs, services, and builds${res.oom_killed ? " · OOM killed" : ""}. Its RAM peak also counts page cache, so it is usually higher than the RAM the run needs; the sampled peak shows real use.`}
          </span>
        </div>
      ) : null}
    </aside>
  );
}
