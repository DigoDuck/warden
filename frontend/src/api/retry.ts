import { ApiError } from "./client";

/** A 4xx will answer the same way again; only network errors and 5xx are worth two retries. */
export function shouldRetry(failureCount: number, error: unknown): boolean {
  if (error instanceof ApiError && error.status < 500) return false;
  return failureCount < 2;
}
