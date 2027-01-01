// Current UTC month overflow rental budgets for the Impact page.
// Shown only when overflow is configured on the server; keeps dollars and machine hours separate.

import { useEffect, useRef, type RefObject } from "react";
import { useLocation } from "react-router";
import { ActionButton } from "../../components/ActionButton";
import { ActionError } from "../../components/ActionError";
import { PageError, RefreshNote } from "../../components/PageError";
import { UtcTime } from "../../components/UtcTime";
import {
  plural,
  formatWait,
  useSetOverflowPause,
  useSetOverflowProfilePause,
  type OverflowBudgets as OverflowBudgetsData,
  type OverflowHistoricalProfile,
  type OverflowHoursMeter,
  type OverflowProfile,
  type OverflowServer,
  type OverflowUsdMeter,
} from "../../lib/admin";
import { isAppBlocking, isFinalAnswer, isLoginRedirect, useRefreshError } from "../../lib/data";
import {
  blockReasonShort,
  blockReasonText,
  formatHours,
  formatPercentUsed,
  formatProviderRate,
  formatRemainingHours,
  formatUsdMicros,
  formatUsdProjection,
  formatUtcMonth,
  OVERFLOW_BUDGETS_SECTION_ID,
  thresholdLabel,
  thresholdMarkClass,
  type OverflowThresholdState,
} from "../overflowFormat";
import { useToast } from "../../lib/toasts";
import { cx, Panel } from "../../omakase";
import { TableBox } from "../TableBox";
import type { UseQueryResult } from "@tanstack/react-query";
import "./overflow.css";

function canFocusOverflowHeading(heading: HTMLElement): boolean {
  const active = document.activeElement;
  if (!active || active === document.body || active === document.documentElement || active === heading) {
    return true;
  }
  const main = heading.closest("main");
  if (!main) return false;
  return active === main || active === main.querySelector("h1");
}

export function OverflowSection({ overflow }: { overflow: UseQueryResult<OverflowBudgetsData, Error> }) {
  const refreshError = useRefreshError(overflow);
  const location = useLocation();
  const sectionRef = useRef<HTMLElement>(null);
  const headingRef = useRef<HTMLHeadingElement>(null);
  const handledKey = useRef<string | null>(null);
  const data = overflow.data;
  const showCard = Boolean(data && data.enabled && data.server);
  const showError = Boolean(
    !data &&
      overflow.isError &&
      !isFinalAnswer(overflow.error) &&
      !isAppBlocking(overflow.error) &&
      !isLoginRedirect(overflow.error),
  );
  const rendered = showCard || showError;
  const targetsOverflow =
    location.hash === `#${OVERFLOW_BUDGETS_SECTION_ID}` || location.hash === "#impact-overflow-title";

  useEffect(() => {
    if (!targetsOverflow || !rendered || handledKey.current === location.key) return;
    let cancelled = false;
    // Schedule after AppShell.Main's route-change effect (parent effects flush after child effects)
    // so cached /impact#overflow-budgets navigations move focus from <h1> to this heading.
    queueMicrotask(() => {
      if (cancelled || handledKey.current === location.key) return;
      const el = sectionRef.current;
      const heading = headingRef.current;
      if (!el || !heading || !heading.isConnected) return;
      handledKey.current = location.key;
      if (!canFocusOverflowHeading(heading)) return;
      el.scrollIntoView?.({ block: "start", behavior: "auto" });
      heading.focus({ preventScroll: true });
    });
    return () => {
      cancelled = true;
    };
  }, [targetsOverflow, rendered, location.key]);

  if (data) {
    if (!data.enabled || !data.server) return null;
    return (
      <OverflowCard
        data={data}
        server={data.server}
        refreshError={refreshError}
        sectionRef={sectionRef}
        headingRef={headingRef}
      />
    );
  }
  if (showError) {
    return (
      <section
        ref={sectionRef}
        id={OVERFLOW_BUDGETS_SECTION_ID}
        className="om-card act-ov-section"
        aria-labelledby="impact-overflow-title"
      >
        <div className="om-card-h">
          <h2 ref={headingRef} tabIndex={-1} className="om-card-t" id="impact-overflow-title">
            Overflow rental budgets
          </h2>
        </div>
        <div className="om-card-b act-adm-body">
          <PageError error={overflow.error} onRetry={() => void overflow.refetch()} retrying={overflow.isFetching} />
        </div>
      </section>
    );
  }
  return null;
}

function progressClass(state: OverflowThresholdState): string {
  switch (state) {
    case "warning_50":
      return "act-ov-bar act-ov-bar-warn50";
    case "warning_80":
      return "act-ov-bar act-ov-bar-warn80";
    case "exhausted":
    case "unknown_blocked":
      return "act-ov-bar act-ov-bar-exhausted";
    default:
      return "act-ov-bar";
  }
}

function MeterProgress({
  percent,
  capText,
  state,
  label,
}: {
  percent: number | null;
  capText: string;
  state: OverflowThresholdState;
  label: string;
}) {
  if (percent === null) return null;
  const clamped = Math.min(100, Math.max(0, percent));
  return (
    <div className="act-ov-progress">
      <progress className={progressClass(state)} max={100} value={clamped} aria-label={label} />
      <span className="om-hint act-ov-pct">
        {formatPercentUsed(percent)} of {capText} cap
      </span>
    </div>
  );
}

function UsdMeterBlock({
  scopeLabel,
  meter,
  settledHours,
  heldHours,
  pendingRequests,
  unknownLeases,
  unknownHours,
  tile,
}: {
  scopeLabel: string;
  meter: OverflowUsdMeter;
  settledHours: number;
  heldHours: number;
  pendingRequests: number;
  unknownLeases: number;
  unknownHours: number;
  tile?: boolean;
}) {
  const zeroCap = meter.limit_usd_micros === 0;
  const hasUnknown = meter.has_unknown_cost || unknownLeases > 0;
  const noQuote = meter.threshold_state === "no_quote";
  const noPriceOnly = noQuote && meter.total_usd_micros === 0 && !hasUnknown;
  const settledMayBeUnpriced = hasUnknown && (settledHours > 0 || (heldHours <= 0 && pendingRequests === 0));
  const heldMayBeUnpriced = hasUnknown && (heldHours > 0 || pendingRequests > 0);
  const capText =
    meter.limit_usd_micros === null
      ? "No cap"
      : zeroCap
        ? "$0.00 (blocks new)"
        : formatUsdMicros(meter.limit_usd_micros);

  const settledText =
    meter.settled_usd_micros > 0
      ? settledMayBeUnpriced
        ? `${formatUsdMicros(meter.settled_usd_micros)} priced`
        : formatUsdMicros(meter.settled_usd_micros)
      : settledMayBeUnpriced
        ? "Unknown"
        : noQuote
          ? "No price"
          : formatUsdMicros(0);

  const heldBase =
    meter.held_usd_micros > 0
      ? heldMayBeUnpriced
        ? `${formatUsdMicros(meter.held_usd_micros)} priced`
        : formatUsdMicros(meter.held_usd_micros)
      : heldMayBeUnpriced
        ? "Unknown"
        : noQuote
          ? "No price"
          : formatUsdMicros(0);

  const heldText =
    pendingRequests > 0 && heldBase !== "No price"
      ? `${heldBase} (${plural(pendingRequests, "open request")})`
      : heldBase;

  const projectionText = hasUnknown
    ? "Unavailable (unpriced usage)"
    : meter.projected_month_end_usd_micros !== null
      ? formatUsdProjection(meter.projected_month_end_usd_micros)
      : noQuote
        ? "No price"
        : "Unavailable";

  return (
    <div className={tile ? "om-stat act-ov-tile" : "act-ov-meter"} aria-label={`${scopeLabel} estimated USD budget`}>
      <div className="act-ov-meter-h">
        <span className="om-stat-k">Estimated USD</span>
        <span className={thresholdMarkClass(meter.threshold_state)}>{thresholdLabel(meter.threshold_state, zeroCap)}</span>
      </div>
      <div className="act-ov-val">
        {noPriceOnly ? (
          "No price configured"
        ) : meter.threshold_state === "unknown_blocked" ? (
          "Blocked"
        ) : meter.limit_usd_micros !== null ? (
          <>
            {formatUsdMicros(meter.remaining_usd_micros ?? 0)}{" "}
            <span className="act-adm-stat-unit">remaining</span>
          </>
        ) : hasUnknown ? (
          meter.total_usd_micros > 0 ? (
            <>
              At least {formatUsdMicros(meter.total_usd_micros)}{" "}
              <span className="act-adm-stat-unit">priced</span>
            </>
          ) : (
            "Unknown"
          )
        ) : (
          <>
            {formatUsdMicros(meter.total_usd_micros)} <span className="act-adm-stat-unit">used</span>
          </>
        )}
      </div>
      {meter.limit_usd_micros !== null && !zeroCap ? (
        <MeterProgress
          percent={meter.percent_used}
          capText={formatUsdMicros(meter.limit_usd_micros)}
          state={meter.threshold_state}
          label={`${scopeLabel} estimated USD usage`}
        />
      ) : null}
      <dl className="act-ov-dl">
        <dt>Cap</dt>
        <dd className="om-mono">{capText}</dd>
        <dt>Settled</dt>
        <dd className="om-mono">{settledText}</dd>
        <dt>Held</dt>
        <dd className="om-mono">{heldText}</dd>
        <dt>Month-end estimate</dt>
        <dd className="om-mono">{projectionText}</dd>
      </dl>
      {hasUnknown ? (
        <p className="om-hint act-ov-note">
          {unknownLeases > 0
            ? `Dollar totals exclude ${plural(unknownLeases, "unpriced lease")} (${formatHours(unknownHours)}) with unknown cost.`
            : "Dollar totals exclude unpriced usage with unknown cost."}
        </p>
      ) : null}
      {noQuote && meter.total_usd_micros > 0 ? (
        <p className="om-hint act-ov-note">Some configured providers have no hourly price.</p>
      ) : null}
    </div>
  );
}

function HoursMeterBlock({
  scopeLabel,
  meter,
  pendingRequests,
  tile,
}: {
  scopeLabel: string;
  meter: OverflowHoursMeter;
  pendingRequests: number;
  tile?: boolean;
}) {
  const zeroCap = meter.limit_hours === 0;
  const capText =
    meter.limit_hours === null
      ? "No cap"
      : zeroCap
        ? "0 h (blocks new)"
        : formatHours(meter.limit_hours);

  const heldText =
    pendingRequests > 0
      ? `${formatHours(meter.held_hours)} (${plural(pendingRequests, "open request")})`
      : formatHours(meter.held_hours);

  return (
    <div className={tile ? "om-stat act-ov-tile" : "act-ov-meter"} aria-label={`${scopeLabel} machine-hour budget`}>
      <div className="act-ov-meter-h">
        <span className="om-stat-k">Machine hours</span>
        <span className={thresholdMarkClass(meter.threshold_state)}>{thresholdLabel(meter.threshold_state, zeroCap)}</span>
      </div>
      <div className="act-ov-val">
        {meter.limit_hours !== null ? (
          <>
            {formatRemainingHours(meter.remaining_hours ?? 0)}{" "}
            <span className="act-adm-stat-unit">remaining</span>
          </>
        ) : (
          <>
            {formatHours(meter.total_hours)} <span className="act-adm-stat-unit">used</span>
          </>
        )}
      </div>
      {meter.limit_hours !== null && !zeroCap ? (
        <MeterProgress
          percent={meter.percent_used}
          capText={formatHours(meter.limit_hours)}
          state={meter.threshold_state}
          label={`${scopeLabel} machine-hour usage`}
        />
      ) : null}
      <dl className="act-ov-dl">
        <dt>Cap</dt>
        <dd className="om-mono">{capText}</dd>
        <dt>Settled</dt>
        <dd className="om-mono">{formatHours(meter.settled_hours)}</dd>
        <dt>Held</dt>
        <dd className="om-mono">{heldText}</dd>
        <dt>Month-end estimate</dt>
        <dd className="om-mono">
          {meter.projected_month_end_hours === null ? "Unavailable" : formatHours(meter.projected_month_end_hours)}
        </dd>
      </dl>
    </div>
  );
}

function MachinesTile({ server }: { server: OverflowServer }) {
  const zeroCap = server.max_machines === 0;
  const full = server.max_machines !== null && server.active_machines >= server.max_machines;
  const markClass = zeroCap || full ? "om-mark om-m-block" : server.has_active_hold ? "om-mark om-l-feat" : "om-mark om-m-all";
  const markText = zeroCap
    ? "Zero cap"
    : full
      ? "Full"
      : server.has_active_hold
        ? "Active hold"
        : server.max_machines === null
          ? "No cap"
          : "Idle";
  const holdsText = !server.has_active_hold
    ? "None"
    : server.pending_requested_leases > 0
      ? plural(server.pending_requested_leases, "open request")
      : "Active reservation";
  return (
    <div className="om-stat act-ov-tile" aria-label="Server overflow machines">
      <div className="act-ov-meter-h">
        <span className="om-stat-k">Machines</span>
        <span className={markClass}>{markText}</span>
      </div>
      <div className="act-ov-val">
        {server.max_machines !== null ? (
          <>
            {server.active_machines} / {server.max_machines} <span className="act-adm-stat-unit">active</span>
          </>
        ) : (
          <>
            {server.active_machines} <span className="act-adm-stat-unit">active</span>
          </>
        )}
      </div>
      <dl className="act-ov-dl">
        <dt>Unused machine slots</dt>
        <dd className="om-mono">{server.available_machines === null ? "No cap" : String(server.available_machines)}</dd>
        <dt>Open holds</dt>
        <dd className="om-mono">{holdsText}</dd>
        <dt>Local queue delay</dt>
        <dd className="om-mono">{formatWait(server.after_seconds)}</dd>
      </dl>
    </div>
  );
}

function OverflowCard({
  data,
  server,
  refreshError,
  sectionRef,
  headingRef,
}: {
  data: OverflowBudgetsData;
  server: OverflowServer;
  refreshError: Error | null;
  sectionRef: RefObject<HTMLElement | null>;
  headingRef: RefObject<HTMLHeadingElement | null>;
}) {
  const globalPause = useSetOverflowPause();
  const profilePause = useSetOverflowProfilePause();
  const toast = useToast();
  const busy = globalPause.pending || profilePause.pending;
  const actionError = globalPause.error ?? profilePause.error;

  const toggleGlobal = () => {
    const nextPaused = !server.paused;
    void globalPause.run(nextPaused, {
      onStart: profilePause.reset,
      onSuccess: () => toast.success(nextPaused ? "All overflow rentals paused" : "All overflow rentals resumed"),
    });
  };

  const toggleProfile = (profile: OverflowProfile) => {
    const nextPaused = !profile.paused;
    void profilePause.run(
      { profileId: profile.id, paused: nextPaused },
      {
        onStart: globalPause.reset,
        onSuccess: () => toast.success(nextPaused ? `Paused ${profile.id}` : `Resumed ${profile.id}`),
      },
    );
  };

  const serverNote = blockReasonText(server.block_reason);

  return (
    <section
      ref={sectionRef}
      id={OVERFLOW_BUDGETS_SECTION_ID}
      className="om-card act-ov-section"
      aria-labelledby="impact-overflow-title"
    >
      <div className="om-card-h act-ov-head">
        <div className="act-ov-head-left">
          <h2 ref={headingRef} tabIndex={-1} className="om-card-t" id="impact-overflow-title">
            Overflow rental budgets
          </h2>
          <div className="act-ov-marks">
            {server.paused ? (
              <span className="om-mark om-m-adv om-mk-hollow">Paused</span>
            ) : !server.can_accept_new ? (
              <span className="om-mark om-m-block">{blockReasonShort(server.block_reason)}</span>
            ) : (
              <span className="om-mark om-m-all">Within limits</span>
            )}
            {server.has_active_hold ? <span className="om-mark om-l-feat">Active hold</span> : null}
          </div>
        </div>
        <div className="act-adm-header-end">
          <ActionButton size="sm" variant={server.paused ? "primary" : "secondary"} off={busy} onClick={toggleGlobal}>
            {globalPause.pending
              ? server.paused
                ? "Resuming…"
                : "Pausing…"
              : server.paused
                ? "Resume all overflow"
                : "Pause all overflow"}
          </ActionButton>
        </div>
      </div>

      <div className="om-card-b act-adm-body">
        <RefreshNote error={refreshError} />

        <div className="act-ov-period">
          <span>
            Period <strong className="act-adm-strong">{formatUtcMonth(data.period_start)}</strong>
          </span>
          <span>
            Next reset <span className="om-mono act-ov-inline-mono"><UtcTime iso={data.next_reset} /></span>
          </span>
          <span className="om-hint">
            Tracked by UTC calendar month independently of the historical period above.
          </span>
        </div>

        {serverNote ? <p className="act-ov-status-note">{serverNote}</p> : null}

        <ActionError error={actionError} />

        <div className="act-adm-stats">
          <UsdMeterBlock
            scopeLabel="Server"
            meter={server.usd}
            settledHours={server.hours.settled_hours}
            heldHours={server.hours.held_hours}
            pendingRequests={server.pending_requested_leases}
            unknownLeases={server.unknown_cost_leases}
            unknownHours={server.unknown_cost_hours}
            tile
          />
          <HoursMeterBlock
            scopeLabel="Server"
            meter={server.hours}
            pendingRequests={server.pending_requested_leases}
            tile
          />
          <MachinesTile server={server} />
        </div>

        {data.profiles.length > 0 ? (
          <div className="act-adm-stack">
            <h3 className="om-section-t act-ov-subhead">Configured providers (priority order)</h3>
            <ol className="act-ov-profiles" aria-label="Configured overflow providers">
              {data.profiles.map((profile) => {
                const isRunningThis = profilePause.pending && profilePause.running?.profileId === profile.id;
                const buttonLabel = isRunningThis
                  ? profile.paused
                    ? "Resuming…"
                    : "Pausing…"
                  : profile.paused
                    ? "Resume"
                    : "Pause";
                return (
                  <ProviderRow
                    key={profile.id}
                    profile={profile}
                    globalPaused={server.paused}
                    busy={busy}
                    buttonLabel={buttonLabel}
                    onToggle={() => toggleProfile(profile)}
                  />
                );
              })}
            </ol>
          </div>
        ) : null}

        {data.removed_profiles.length > 0 ? <RemovedProfiles profiles={data.removed_profiles} /> : null}

        <Panel>
          <div className="act-adm-stack">
            <span className="om-label">Notes on estimates and limits</span>
            <ul className="act-adm-assumptions">
              <li>
                Dollar figures are local estimates based on reservations and confirmed deletions made on this server.
                Provider invoices can also include minimum charges, plan fees, storage, network traffic, credits, or
                other clients.
              </li>
              <li>
                Change provider profiles, rates, and monthly caps in the server environment
                (<span className="om-mono">KONRO_OVERFLOW_PROVIDERS</span>,{" "}
                <span className="om-mono">KONRO_OVERFLOW_MAX_USD</span>, and{" "}
                <span className="om-mono">KONRO_OVERFLOW_MAX_HOURS</span>) and restart Konro.
              </li>
              <li>
                Pausing stops new reservations while running jobs and cleanup continue. Resuming never bypasses
                configured machine, hour, or USD limits.
              </li>
              <li>
                Within limits reflects machine, hour, USD, and pause checks only. Repository opt-in, fork rules,
                protected secrets, private network rules, and run size can still keep a run local.
              </li>
            </ul>
          </div>
        </Panel>
      </div>
    </section>
  );
}

function ProviderRow({
  profile,
  globalPaused,
  busy,
  buttonLabel,
  onToggle,
}: {
  profile: OverflowProfile;
  globalPaused: boolean;
  busy: boolean;
  buttonLabel: string;
  onToggle: () => void;
}) {
  const statusMark = profile.paused ? (
    <span className="om-mark om-m-adv om-mk-hollow">Paused</span>
  ) : globalPaused ? (
    <span className="om-mark om-m-adv om-mk-hollow">Paused (all overflow)</span>
  ) : !profile.can_accept_new ? (
    <span className="om-mark om-m-block">{blockReasonShort(profile.block_reason)}</span>
  ) : (
    <span className="om-mark om-m-all">Within limits</span>
  );

  const machinesSummary =
    profile.max_machines === null
      ? `${profile.active_machines} active (no provider machine cap)`
      : `${profile.active_machines} / ${profile.max_machines} active (${profile.available_machines ?? 0} unused in provider cap)`;

  const reason = blockReasonText(profile.block_reason);

  return (
    <li className="act-ov-profile" data-profile-id={profile.id}>
      <div className="act-ov-profile-h">
        <div className="act-ov-profile-title">
          <span className="om-mono act-ov-pri" aria-label={`Priority ${profile.priority}`}>
            #{profile.priority}
          </span>
          <span className="om-mono act-ov-id" title={profile.id}>
            {profile.id}
          </span>
          <span className="om-hint">{profile.adapter === "instabox" ? "InstaBox Free" : profile.adapter}</span>
          <span className={cx("om-mono act-ov-rate", !profile.has_quote && "act-adm-muted")}>
            {formatProviderRate(profile.usd_per_hour_micros, profile.usd_per_start_micros)}
          </span>
        </div>
        <div className="act-ov-profile-end">
          <div className="act-ov-marks">
            {statusMark}
            {profile.has_active_hold ? <span className="om-mark om-l-feat">Active hold</span> : null}
          </div>
          <ActionButton
            size="sm"
            variant={profile.paused ? "primary" : "secondary"}
            off={busy}
            aria-label={`${profile.paused ? "Resume" : "Pause"} provider ${profile.id}`}
            onClick={onToggle}
          >
            {buttonLabel}
          </ActionButton>
        </div>
      </div>

      <div className="act-ov-profile-meta">
        <span>
          Machines <span className="om-mono">{machinesSummary}</span>
        </span>
        {profile.pending_requested_leases > 0 ? (
          <span>{plural(profile.pending_requested_leases, "open provider request")}</span>
        ) : null}
        {reason ? <span className="om-hint">{reason}</span> : null}
      </div>

      <div className="act-adm-grid-2">
        <UsdMeterBlock
          scopeLabel={profile.id}
          meter={profile.usd}
          settledHours={profile.hours.settled_hours}
          heldHours={profile.hours.held_hours}
          pendingRequests={profile.pending_requested_leases}
          unknownLeases={profile.unknown_cost_leases}
          unknownHours={profile.unknown_cost_hours}
        />
        <HoursMeterBlock
          scopeLabel={profile.id}
          meter={profile.hours}
          pendingRequests={profile.pending_requested_leases}
        />
      </div>
    </li>
  );
}

function RemovedProfiles({ profiles }: { profiles: readonly OverflowHistoricalProfile[] }) {
  return (
    <div className="act-adm-stack">
      <h3 className="om-section-t act-ov-subhead">Removed profiles in this UTC month</h3>
      <p className="om-hint">Usage from removed profiles remains counted in the server totals above.</p>
      <TableBox label="Removed overflow profiles table">
        <thead>
          <tr>
            <th scope="col" className="act-c-fill">
              Profile
            </th>
            <th scope="col">Machine hours</th>
            <th scope="col">Estimated USD</th>
            <th scope="col">Active machines</th>
          </tr>
        </thead>
        <tbody>
          {profiles.map((item) => {
            const hoursCell =
              item.held_hours > 0
                ? `${formatHours(item.settled_hours)} settled, ${formatHours(item.held_hours)} held`
                : formatHours(item.total_hours);
            const unpricedSummary = `${plural(item.unknown_cost_leases, "unpriced lease")}, ${formatHours(item.unknown_cost_hours)}`;
            const pricedSummary =
              item.held_usd_micros > 0
                ? `${formatUsdMicros(item.settled_usd_micros)} settled, ${formatUsdMicros(item.held_usd_micros)} held priced`
                : `${formatUsdMicros(item.total_usd_micros)} priced`;
            const usdCell =
              item.unknown_cost_leases > 0 && item.total_usd_micros === 0
                ? `Unknown (${unpricedSummary})`
                : item.unknown_cost_leases > 0
                  ? `At least ${pricedSummary} (+ ${unpricedSummary})`
                  : item.held_usd_micros > 0
                    ? `${formatUsdMicros(item.settled_usd_micros)} settled, ${formatUsdMicros(item.held_usd_micros)} held`
                    : formatUsdMicros(item.total_usd_micros);
            return (
              <tr key={item.profile_id}>
                <td className="act-c-fill">
                  <span className="om-mono act-clip" title={item.profile_id}>
                    {item.profile_id}
                  </span>
                </td>
                <td className="om-mono act-adm-cell-wrap" data-label="Machine hours">
                  {hoursCell}
                </td>
                <td className="om-mono act-adm-cell-wrap" data-label="Estimated USD">
                  {usdCell}
                </td>
                <td className="om-mono" data-label="Active machines">
                  {item.active_machines}
                </td>
              </tr>
            );
          })}
        </tbody>
      </TableBox>
    </div>
  );
}
