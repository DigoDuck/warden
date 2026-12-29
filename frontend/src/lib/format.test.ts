import { describe, expect, it } from "vitest";
import { formatDateTime, formatDuration, formatNumber, formatSeconds, formatTime, formatUsd } from "./format";

// Built from local parts, so the expectations hold in any time zone.
const ISO = new Date(2026, 11, 27, 14, 5, 9).toISOString();

describe("format", () => {
  it("formats dates and times in en-US", () => {
    expect(formatDateTime(ISO)).toBe("Dec 27, 2026, 14:05");
    expect(formatTime(ISO)).toBe("14:05:09");
  });

  it.each([
    [850, "850ms"],
    [5_000, "5s"],
    [12_400, "12.4s"],
    [59_960, "1m 0s"],
    [92_000, "1m 32s"],
    [3_720_000, "1h 2m"],
  ])("formats a %ims duration as %s", (ms, expected) => {
    expect(formatDuration(ISO, new Date(Date.parse(ISO) + ms).toISOString())).toBe(expected);
  });

  it("formats money with 2 decimals, and up to 4 for small values", () => {
    expect(formatUsd("0.300000")).toBe("$0.30");
    expect(formatUsd("0.012345")).toBe("$0.0123");
    expect(formatUsd(1234.5678)).toBe("$1,234.57");
    expect(formatUsd(0)).toBe("$0.00");
  });

  it("formats numbers with grouping", () => {
    expect(formatNumber(1500)).toBe("1,500");
    expect(formatNumber(2.4567, 1)).toBe("2.5");
  });

  it("returns a dash for missing or invalid input", () => {
    expect(formatDateTime(null)).toBe("—");
    expect(formatDateTime("nonsense")).toBe("—");
    expect(formatTime(undefined)).toBe("—");
    expect(formatDuration(ISO, null)).toBe("—");
    expect(formatDuration("nonsense", ISO)).toBe("—");
    expect(formatSeconds(-1)).toBe("—");
    expect(formatSeconds(null)).toBe("—");
    expect(formatUsd(null)).toBe("—");
    expect(formatUsd("")).toBe("—");
    expect(formatUsd("abc")).toBe("—");
    expect(formatNumber(null)).toBe("—");
    expect(formatNumber(NaN)).toBe("—");
  });
});
