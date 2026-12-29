// The session's bearer token lives in sessionStorage, not localStorage or a cookie (ADR-039):
// no CSRF surface and it dies with the tab, at the known price that an XSS could read it.
const STORAGE_KEY = "warden.token";

export function getToken(): string | null {
  return sessionStorage.getItem(STORAGE_KEY);
}

export function setToken(token: string): void {
  sessionStorage.setItem(STORAGE_KEY, token);
}

export function clearToken(): void {
  sessionStorage.removeItem(STORAGE_KEY);
}
