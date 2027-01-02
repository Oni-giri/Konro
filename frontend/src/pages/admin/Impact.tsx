// Impact: the period (in the address as ?days=), queue and capacity, the estimated GitHub cost
// avoided, and the estimate's settings (rate and repositories).

import { type FormEvent, type ReactNode, useEffect, useState } from "react";
import { useNavigate, useSearchParams } from "react-router";
import { ActionButton } from "../../components/ActionButton";
import { ActionError } from "../../components/ActionError";
import { AdminCard, AdminHeader, AdminPage } from "../../components/AdminParts";
import { TableBox } from "../TableBox";
import { PageLoading } from "../../components/Loading";
import { PageError, RefreshNote } from "../../components/PageError";
import {
  formatDollars,
  formatRate,
  formatWait,
  impactDays,
  IMPACT_DEFAULT_DAYS,
  plural,
  useImpact,
  useAdoptDefaults,
  useDefaults,
  useOverflow,
  useSaveImpactSettings,
  type ImpactPage,
  useDraft,
  useDraftSet,
} from "../../lib/admin";
import { useRefreshError } from "../../lib/data";
import { usePageTitle } from "../../lib/page";
import { useToast } from "../../lib/toasts";
import { Panel, Select } from "../../omakase";
import { OverflowSection } from "./OverflowBudgets";

const PERIODS = [7, 30, 90, 365];

export function Component() {
  usePageTitle("Impact");
  const [search] = useSearchParams();
  const days = impactDays(search);
  const navigate = useNavigate();
  const impact = useImpact(days);
  const overflow = useOverflow();
  const refreshError = useRefreshError(impact);
  const toast = useToast();
  const [saved, setSaved] = useState<ImpactPage>();
  // A save can finish during a period change. Use its confirmed summary
  // as the placeholder until we have the selected period's new totals.
  const loadingPeriod = impact.isPlaceholderData || !impact.data;
  const data = loadingPeriod ? saved ?? impact.data : impact.data;
  // Render the updated query and settled form together before announcing
  // success. Query observer notifications can arrive after the save returns.
  useEffect(() => {
    if (!saved) return;
    toast.success("Settings saved");
  }, [saved, toast]);
  useEffect(() => {
    if (saved && !loadingPeriod) setSaved(undefined);
  }, [saved, loadingPeriod]);
  // While another period loads, the last one stays on screen; the choice shows the new one.
  const shownDays = data && !loadingPeriod ? data.days : days;
  const choices = data?.window_choices ?? PERIODS;
  return (
    <AdminPage>
      <AdminHeader title="Impact" lede="Wait times, how busy the server was, and an estimate of the GitHub cost avoided.">
        <span className="act-adm-period">
          <label htmlFor="impact-days" className="om-label">
            Last
          </label>
          <Select
            id="impact-days"
            value={String(choices.includes(shownDays) ? shownDays : IMPACT_DEFAULT_DAYS)}
            onChange={(e) =>
              void navigate(e.target.value === String(IMPACT_DEFAULT_DAYS) ? "/impact" : `/impact?days=${e.target.value}`, {
                preventScrollReset: true,
              })
            }
          >
            {choices.map((d) => (
              <option key={d} value={d}>
                {d} days
              </option>
            ))}
          </Select>
        </span>
      </AdminHeader>
      {impact.isLoadingError && (
        <PageError error={impact.error} onRetry={() => void impact.refetch()} retrying={impact.isFetching} />
      )}
      {data ? (
        <>
          <RefreshNote error={refreshError} />
          <span className={loadingPeriod ? "om-hint" : "om-sr"} role="status">
            {loadingPeriod && !impact.isLoadingError
              ? `Loading the last ${days} days. Still showing the last ${data.days} days.`
              : `Showing the last ${data.days} days.`}
          </span>
          <div className="act-adm-loadable" aria-busy={loadingPeriod && !impact.isLoadingError}>
            <Capacity data={data} />
            <Cost data={data} />
          </div>
          <OverflowSection overflow={overflow} />
          <Settings data={data} onSaved={setSaved} />
          <Defaults />
        </>
      ) : !impact.isError && <PageLoading />}
    </AdminPage>
  );
}

function Capacity({ data }: { data: ImpactPage }) {
  const { waits } = data;
  const rows: Array<[ReactNode, string]> = [
    ["Runs started", String(waits.runs)],
    ["Average wait before starting", formatWait(waits.average_seconds)],
    ["Median wait", formatWait(waits.median_seconds)],
    ["95th percentile wait", formatWait(waits.p95_seconds)],
    ["Longest wait", formatWait(waits.max_seconds)],
    ["Runs that waited more than a minute", String(waits.waited_over_minute)],
    [
      `Time at full capacity (all ${plural(data.slot_count, "slot")} busy)`,
      `${formatWait(data.full_capacity_seconds)} (${(data.full_capacity_share * 100).toFixed(1)}%)`,
    ],
    ["Time with runs waiting in the queue", formatWait(data.waiting_seconds)],
    [
      <>
        Runs replaced by a newer run (<span className="om-mono">cancel_outdated</span>)
      </>,
      String(data.replaced_runs),
    ],
    ["Runs that reused a recent passing result instead of running", String(data.reused_runs)],
  ];
  return (
    <section className="om-card" aria-labelledby="impact-capacity-title">
      <div className="om-card-h">
        <h2 className="om-card-t" id="impact-capacity-title">
          Queue and capacity
        </h2>
      </div>
      <TableBox label="Queue and capacity table">
        <tbody>
            {rows.map(([label, value], i) => (
              <tr key={i}>
                <th scope="row" className="act-adm-row-head">
                  {label}
                </th>
                <td className="om-mono">{value}</td>
              </tr>
            ))}
        </tbody>
      </TableBox>
    </section>
  );
}

function Cost({ data }: { data: ImpactPage }) {
  const { cost } = data;
  return (
    <AdminCard title="Estimated GitHub cost avoided">
      {cost.configured && cost.cost !== null && cost.rate_per_minute !== null ? (
        <>
          <p className="act-adm-cost">{formatDollars(cost.cost)}</p>
          <p>
            {plural(cost.minutes, "billable minute")} from {plural(cost.jobs, "job")} in {plural(cost.runs, "run")}, at $
            {formatRate(cost.rate_per_minute)} per minute.
          </p>
          {cost.repos.length ? (
            <TableBox label="Estimate by repository table">
              <thead>
                <tr>
                  <th scope="col" className="act-c-fill">
                    Repository
                  </th>
                  <th scope="col">Runs</th>
                  <th scope="col">Jobs</th>
                  <th scope="col">Minutes</th>
                  <th scope="col">Estimate</th>
                </tr>
              </thead>
              <tbody>
                {cost.repos.map((r) => (
                  <tr key={r.repo}>
                    <td className="act-c-fill">
                      <span className="act-clip" title={r.repo}>
                        {r.repo}
                      </span>
                    </td>
                    <td className="om-mono" data-label="Runs">
                      {r.runs}
                    </td>
                    <td className="om-mono" data-label="Jobs">
                      {r.jobs}
                    </td>
                    <td className="om-mono" data-label="Minutes">
                      {r.minutes}
                    </td>
                    <td className="om-mono" data-label="Estimate">
                      {r.cost === null ? "" : formatDollars(r.cost)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </TableBox>
          ) : null}
        </>
      ) : (
        <p>Set a rate and choose the repositories to count below to see an estimate.</p>
      )}
      <Panel>
        <div className="act-adm-stack">
          <span className="om-label">Assumptions</span>
          <ul className="act-adm-assumptions">
            <li>
              Only repositories you choose count. Konro can't tell which repositories are private, and GitHub doesn't
              charge for public ones.
            </li>
            <li>
              Only completed work counts: jobs of runs that passed or failed, where every step finished. Cancelled,
              timed-out and replaced runs don't count.
            </li>
            <li>
              Each job is rounded up to a full minute, as GitHub bills it. Konro's own clone and cleanup steps don't
              count.
            </li>
            <li>A run that reused a recent passing result ran no jobs, so it adds nothing. Its original run counts once.</li>
            <li>One rate is used for every job. GitHub charges more for larger runners and for Windows and macOS.</li>
            <li>Jobs may take a different time on GitHub's runners than on this server.</li>
            <li>GitHub's included minutes and your server's costs (hardware, power, upkeep) aren't subtracted.</li>
          </ul>
        </div>
      </Panel>
    </AdminCard>
  );
}

function Settings({ data, onSaved }: { data: ImpactPage; onSaved: (summary: ImpactPage) => void }) {
  const save = useSaveImpactSettings(data.days);
  // Each field shows the server's value until edited, and a save sends only what was edited, so
  // it never undoes a change made elsewhere. What's typed stays if saving fails.
  const rate = useDraft(data.cost.rate_per_minute === null ? "" : formatRate(data.cost.rate_per_minute));
  const chosen = useDraftSet(data.cost.repo_ids);
  const submit = (event: FormEvent) => {
    event.preventDefault();
    const sent = [rate.edit, chosen.edit] as const;
    const ids = new Set([...data.repos.map((r) => r.id), ...data.cost.repo_ids]);
    void save.run(
      {
        ...(rate.dirty ? { rate_per_minute: rate.value } : {}),
        ...(chosen.dirty ? { repo_ids: chosen.chosen([...ids].sort((a, b) => a - b)) } : {}),
      },
      {
        onSuccess: (summary) => {
          rate.settle(sent[0]);
          chosen.settle(sent[1]);
          onSaved(summary);
        },
      },
    );
  };
  return (
    <section className="om-card" aria-labelledby="impact-settings-title">
      <div className="om-card-h">
        <h2 className="om-card-t" id="impact-settings-title">
          Estimate settings
        </h2>
      </div>
      <form onSubmit={submit} noValidate>
        <div className="om-card-b act-adm-body">
          <div className="act-adm-stack act-adm-narrow">
            <label htmlFor="impact-rate" className="om-label">
              GitHub rate (US dollars per minute)
            </label>
            <input
              id="impact-rate"
              type="text"
              inputMode="decimal"
              name="rate_per_minute"
              className="om-fld om-mono"
              placeholder="0.008"
              autoComplete="off"
              aria-describedby="impact-rate-hint"
              value={rate.value}
              onChange={(e) => rate.set(e.target.value)}
            />
            <span className="om-hint" id="impact-rate-hint">
              Use the per-minute price of the GitHub-hosted runner you would otherwise use. Blank turns the estimate off.
            </span>
          </div>
          <fieldset className="act-adm-stack act-adm-fieldset" aria-describedby="impact-repos-hint">
            <legend className="om-label">Repositories to count</legend>
            {data.repos.length ? (
              <div className="act-adm-checks">
                {data.repos.map((r) => (
                  <label key={r.id} className="act-adm-check">
                    <input
                      type="checkbox"
                      name="repo_ids"
                      value={r.id}
                      checked={chosen.has(r.id)}
                      onChange={(e) => chosen.set(r.id, e.target.checked)}
                    />
                    <span>{r.name}</span>
                  </label>
                ))}
              </div>
            ) : (
              <span className="om-hint">No repositories configured yet.</span>
            )}
            <span className="om-hint" id="impact-repos-hint">
              Choose the private repositories that would otherwise run on GitHub-hosted runners.
            </span>
          </fieldset>
          <ActionError error={save.error} />
          {save.error ? <p className="om-hint">Nothing was changed.</p> : null}
          <div className="act-adm-actions">
            <ActionButton type="submit" variant="primary" off={save.pending}>
              {save.pending ? "Saving…" : "Save settings"}
            </ActionButton>
          </div>
        </div>
      </form>
    </section>
  );
}

function Defaults() {
  const [open, setOpen] = useState(false);
  return (
    <AdminCard title="Installation defaults">
      <details onToggle={(e) => setOpen(e.currentTarget.open)}>
        <summary>Review changes before adopting new defaults</summary>
        {open && <DefaultsPreview />}
      </details>
    </AdminCard>
  );
}

function DefaultsPreview() {
  const query = useDefaults();
  const save = useAdoptDefaults();
  const toast = useToast();
  const [selected, setSelected] = useState<string[]>([]);
  if (query.isError) return <PageError error={query.error} onRetry={() => void query.refetch()} retrying={query.isFetching} />;
  if (!query.data) return <PageLoading />;
  const names = query.data.rows.filter((row) => row.saved !== row.proposed && selected.includes(row.name)).map((row) => row.name);
  return (
    <>
      <p>Changes take effect on restart. Environment overrides stay in effect until removed.</p>
      {query.data.overflow_pending && (
        <p role="status">{query.data.rows.some((row) => row.saved === null)
          ? <>Rentals are paused. Choose the new delay below or stop Konro and run <code>konro defaults set-delay 120</code> to keep the two-minute wait.</>
          : "The delay is saved. Restart Konro to resume rentals."}</p>
      )}
      <TableBox label="Installation defaults table">
        <thead>
          <tr><th>Setting</th><th>Running</th><th>Saved</th><th>New default</th><th>Effect</th></tr>
        </thead>
        <tbody>
          {query.data.rows.map((row) => (
            <tr key={row.name}>
              <th scope="row"><code>{row.name}</code></th>
              <td>{String(row.effective ?? "Inactive")}{row.overridden && " (override)"}</td>
              <td>{row.saved ?? "Unknown"} ({row.origin})</td>
              <td>{row.saved !== row.proposed ? (
                <label>
                  <input type="checkbox" checked={selected.includes(row.name)} disabled={save.pending}
                    aria-label={`Adopt ${row.proposed} for ${row.name}`}
                    onChange={(e) => setSelected(e.target.checked ? [...selected, row.name] : selected.filter((n) => n !== row.name))} />
                  {" "}{row.proposed}
                </label>
              ) : row.proposed}</td>
              <td>{row.impact}</td>
            </tr>
          ))}
        </tbody>
      </TableBox>
      <ActionError error={save.error} />
      <ActionButton type="button" off={!names.length || save.pending} onClick={() => void save.run(names, {
        onSuccess: () => {
          setSelected([]);
          toast.success("Defaults saved. Restart Konro to apply them.");
        },
      })}>Adopt selected defaults</ActionButton>
    </>
  );
}
