// Fixed locale: the UI is English and the output must not depend on the machine. Times are
// still shown in the operator's own time zone.
const NO_DATA = "—";

const DATE_TIME = new Intl.DateTimeFormat("en-US", {
  month: "short",
  day: "numeric",
  year: "numeric",
  hour: "2-digit",
  minute: "2-digit",
  hourCycle: "h23",
});

const TIME = new Intl.DateTimeFormat("en-US", {
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hourCycle: "h23",
});

function formatWith(format: Intl.DateTimeFormat, iso: string | null | undefined): string {
  const date = new Date(iso ?? NaN);
  return Number.isNaN(date.getTime()) ? NO_DATA : format.format(date);
}

export function formatDateTime(iso: string | null | undefined): string {
  return formatWith(DATE_TIME, iso);
}

export function formatTime(iso: string | null | undefined): string {
  return formatWith(TIME, iso);
}

export function formatNumber(value: number | null | undefined, maximumFractionDigits = 2): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return NO_DATA;
  return value.toLocaleString("en-US", { maximumFractionDigits });
}

/** A fraction, as the API sends every rate. */
export function formatPercent(value: number | null | undefined): string {
  return value === null || value === undefined ? NO_DATA : `${formatNumber(value * 100, 1)}%`;
}

export function formatSeconds(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds) || seconds < 0) return NO_DATA;
  if (seconds < 1) return `${Math.round(seconds * 1000)}ms`;
  const tenths = Math.round(seconds * 10) / 10;
  if (tenths < 60) return `${tenths}s`;
  const total = Math.round(seconds);
  if (total < 3600) return `${Math.floor(total / 60)}m ${total % 60}s`;
  return `${Math.floor(total / 3600)}h ${Math.floor((total % 3600) / 60)}m`;
}

/** A null end (still running) is a dash, not a number that would be stale on screen. */
export function formatDuration(startIso: string | null | undefined, endIso: string | null | undefined): string {
  return formatSeconds((Date.parse(endIso ?? "") - Date.parse(startIso ?? "")) / 1000);
}

/** The API sends money as a Decimal string; it is parsed only to be shown, never summed. */
export function formatUsd(value: number | string | null | undefined): string {
  const amount = typeof value === "string" && value.trim() !== "" ? Number(value) : value;
  if (typeof amount !== "number" || !Number.isFinite(amount)) return NO_DATA;
  return amount.toLocaleString("en-US", {
    style: "currency",
    currency: "USD",
    minimumFractionDigits: 2,
    // Sub-dollar model costs would round to $0.00 with two decimals.
    maximumFractionDigits: Math.abs(amount) < 1 ? 4 : 2,
  });
}
