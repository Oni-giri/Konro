// Exact formatting and accessible labels for UTC monthly overflow budgets and run rentals.
// Lives in src/pages/ so it loads lazily with Impact and Run details, never in the first load.
// Uses integer arithmetic for microdollars (1 USD = 1,000,000) so a remainder never rounds up into
// misleading available cents.

import type { ApiSchema } from "../lib/data";

export type OverflowThresholdState = ApiSchema<"AdminOverflowUsdMeter">["threshold_state"];
export type OverflowBlockReason = NonNullable<ApiSchema<"AdminOverflowServer">["block_reason"]>;

export const OVERFLOW_BUDGETS_SECTION_ID = "overflow-budgets";
export const OVERFLOW_BUDGETS_HREF = `/impact#${OVERFLOW_BUDGETS_SECTION_ID}`;

const MICRODOLLARS_PER_USD = 1_000_000;

function withCommas(digits: string): string {
  return digits.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
}

/**
 * Exact integer microdollar formatting with at least 2 decimal places and up to 6 when non-zero.
 * Examples: 120_000 -> "$0.12", 119_999 -> "$0.119999", 5_000 -> "$0.005", 1 -> "$0.000001".
 */
export function formatUsdMicros(micros: number): string {
  if (!Number.isFinite(micros)) return "—";
  const rounded = Math.trunc(micros);
  const sign = rounded < 0 ? "-" : "";
  const abs = Math.abs(rounded);
  const whole = Math.floor(abs / MICRODOLLARS_PER_USD);
  const frac = abs % MICRODOLLARS_PER_USD;
  const padded = String(frac).padStart(6, "0");
  const trimmed = padded.replace(/0+$/, "");
  const decimals = trimmed.length >= 2 ? trimmed : padded.slice(0, 2);
  return `${sign}$${withCommas(String(whole))}.${decimals}`;
}

/**
 * Rounded month-end USD projection for legibility without altering underlying accounting.
 * Zero renders as "$0.00", positive amounts under one cent render as "<$0.01", and larger amounts
 * round half-up to the nearest cent with a "~" prefix.
 */
export function formatUsdProjection(micros: number): string {
  if (!Number.isFinite(micros)) return "—";
  const truncated = Math.trunc(micros);
  if (truncated <= 0) return "$0.00";
  if (truncated < 10_000) return "<$0.01";
  const cents = Math.floor((truncated + 5_000) / 10_000);
  const whole = Math.floor(cents / 100);
  const remCents = String(cents % 100).padStart(2, "0");
  return `~$${withCommas(String(whole))}.${remCents}`;
}

/** Formats a configured provider rate, or a clear label when no hourly price is configured. */
export function formatProviderRate(
  usdPerHourMicros: number | null,
  usdPerStartMicros: number | null,
): string {
  if (usdPerHourMicros === null) return "No price configured";
  const hourly = `${formatUsdMicros(usdPerHourMicros)}/h`;
  if (usdPerStartMicros !== null && usdPerStartMicros > 0) {
    return `${hourly} + ${formatUsdMicros(usdPerStartMicros)}/start`;
  }
  return hourly;
}

function formatHourNumber(value: number): string {
  const fixed = value.toFixed(2).replace(/\.?0+$/, "");
  const [whole = "0", frac] = fixed.split(".");
  return frac ? `${withCommas(whole)}.${frac}` : withCommas(whole);
}

/**
 * Machine hours with unambiguous "h" unit. Tiny positive amounts stay visible as "< 0.01 h"
 * instead of rounding down to "0 h".
 */
export function formatHours(hours: number): string {
  if (!Number.isFinite(hours) || hours <= 0) return "0 h";
  if (hours < 0.01) return "< 0.01 h";
  return `${formatHourNumber(hours)} h`;
}

/**
 * Remaining machine hours, floored to 2 decimal places so a small remainder never rounds up into
 * time that is not actually available.
 */
export function formatRemainingHours(hours: number): string {
  if (!Number.isFinite(hours) || hours <= 0) return "0 h";
  if (hours < 0.01) return "< 0.01 h";
  const floored = Math.floor(hours * 100 + 1e-9) / 100;
  return `${formatHourNumber(floored)} h`;
}

/**
 * Percentage of a cap used, floored below 100% so 99.99% never reads as 100% before exhaustion.
 */
export function formatPercentUsed(percent: number | null): string {
  if (percent === null || !Number.isFinite(percent)) return "—";
  if (percent <= 0) return "0%";
  if (percent < 1) return "< 1%";
  return `${Math.floor(percent)}%`;
}

/** Plain-text label for a meter's threshold state, understandable without colour. */
export function thresholdLabel(state: OverflowThresholdState, isZeroCap = false): string {
  if (isZeroCap && state === "exhausted") return "Zero cap";
  switch (state) {
    case "unlimited":
      return "No cap";
    case "no_quote":
      return "No price";
    case "ok":
      return "Under 50%";
    case "warning_50":
      return "50% warning";
    case "warning_80":
      return "80% warning";
    case "exhausted":
      return "100% cap reached";
    case "unknown_blocked":
      return "Blocked (unpriced usage)";
  }
}

/** Omakase mark class for a threshold state, pairing colour with distinct shapes. */
export function thresholdMarkClass(state: OverflowThresholdState): string {
  switch (state) {
    case "unlimited":
      return "om-mark om-m-all om-mk-hollow";
    case "no_quote":
      return "om-mark om-m-adv om-mk-hollow";
    case "ok":
      return "om-mark om-m-all";
    case "warning_50":
      return "om-mark om-l-perf om-mk-dots";
    case "warning_80":
      return "om-mark om-l-perf om-mk-short";
    case "exhausted":
    case "unknown_blocked":
      return "om-mark om-m-block";
  }
}

/** Short status mark text for a server or profile block reason. */
export function blockReasonShort(reason: OverflowBlockReason | null): string {
  switch (reason) {
    case "global_paused":
    case "profile_paused":
      return "Paused";
    case "profile_no_repos":
      return "No allowed repos";
    case "global_machines_full":
    case "profile_machines_full":
      return "Machines full";
    case "global_hours_exhausted":
    case "profile_hours_exhausted":
      return "Hour cap reached";
    case "global_hours_insufficient":
    case "profile_hours_insufficient":
      return "Hours too low";
    case "global_usd_unknown":
    case "profile_usd_unknown":
      return "Blocked (unpriced usage)";
    case "global_usd_exhausted":
    case "profile_usd_exhausted":
      return "USD cap reached";
    case "global_usd_insufficient":
    case "profile_usd_insufficient":
      return "USD too low";
    case "all_profiles_blocked":
      return "All providers blocked";
    case null:
      return "Within limits";
  }
}

const TOUCHED_MONTH_NOTE = "Reservations must fit every UTC month they touch.";

/** Concise explanation for why new reservations are blocked in this scope. */
export function blockReasonText(reason: OverflowBlockReason | null): string | null {
  switch (reason) {
    case "global_paused":
      return "All overflow rentals are paused. Running jobs and cleanup continue normally.";
    case "profile_paused":
      return "This provider is paused. Running jobs and cleanup continue normally.";
    case "profile_no_repos":
      return "No repositories are allowed on this provider. Running jobs and cleanup continue normally.";
    case "global_machines_full":
      return "All server-wide overflow machine slots are currently reserved.";
    case "profile_machines_full":
      return "All machine slots for this provider are currently reserved.";
    case "global_hours_exhausted":
      return `The server monthly machine-hour cap has been reached in this UTC month or next month. ${TOUCHED_MONTH_NOTE}`;
    case "profile_hours_exhausted":
      return `This provider's monthly machine-hour cap has been reached in this UTC month or next month. ${TOUCHED_MONTH_NOTE}`;
    case "global_hours_insufficient":
      return `Remaining server monthly machine hours are below the minimum reservation in this UTC month or next month. ${TOUCHED_MONTH_NOTE}`;
    case "profile_hours_insufficient":
      return `Remaining provider monthly machine hours are below the minimum reservation in this UTC month or next month. ${TOUCHED_MONTH_NOTE}`;
    case "global_usd_unknown":
      return `The server monthly USD cap is blocked because unpriced usage exists in this UTC month or next month. ${TOUCHED_MONTH_NOTE}`;
    case "profile_usd_unknown":
      return `This provider's monthly USD cap is blocked because unpriced usage exists in this UTC month or next month. ${TOUCHED_MONTH_NOTE}`;
    case "global_usd_exhausted":
      return `The server monthly USD cap has been reached in this UTC month or next month. ${TOUCHED_MONTH_NOTE}`;
    case "profile_usd_exhausted":
      return `This provider's monthly USD cap has been reached in this UTC month or next month. ${TOUCHED_MONTH_NOTE}`;
    case "global_usd_insufficient":
      return `Remaining server monthly USD allowance is below the minimum reservation in this UTC month or next month. ${TOUCHED_MONTH_NOTE}`;
    case "profile_usd_insufficient":
      return `Remaining provider monthly USD allowance is below the minimum reservation in this UTC month or next month. ${TOUCHED_MONTH_NOTE}`;
    case "all_profiles_blocked":
      return "Every configured provider is currently paused, drained, full, or unable to fit a minimum reservation.";
    case null:
      return null;
  }
}

/** Formats the UTC calendar month label (for example "December 2026 UTC") from period_start ISO. */
export function formatUtcMonth(periodStartIso: string): string {
  const date = new Date(periodStartIso);
  if (Number.isNaN(date.getTime())) return periodStartIso;
  const months = [
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
  ];
  return `${months[date.getUTCMonth()]} ${date.getUTCFullYear()} UTC`;
}
