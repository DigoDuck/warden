import { describe, expect, it } from "vitest";
import { ApiError } from "./client";
import { shouldRetry } from "./retry";

describe("shouldRetry", () => {
  it.each([400, 401, 403, 404, 422])("never retries a %i", (status) => {
    expect(shouldRetry(0, new ApiError(status, null))).toBe(false);
  });

  it.each([new ApiError(500, null), new ApiError(503, null), new TypeError("Failed to fetch")])(
    "retries %s at most twice",
    (error) => {
      expect(shouldRetry(0, error)).toBe(true);
      expect(shouldRetry(1, error)).toBe(true);
      expect(shouldRetry(2, error)).toBe(false);
    },
  );
});
