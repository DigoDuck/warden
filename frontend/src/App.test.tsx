import { render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "./App";
import { clearToken, setToken } from "./api/token";
import { ADMIN, json } from "./test/session";

function renderAt(path: string) {
  window.history.pushState({}, "", path);
  return render(<App />);
}

describe("App routes", () => {
  beforeEach(() => {
    setToken("t");
    // Only the session answers; every page stays in its first render.
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) => (url.endsWith("/me") ? Promise.resolve(json(ADMIN)) : new Promise(() => {}))),
    );
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    window.history.pushState({}, "", "/");
  });

  it("requires a session for the shell's routes", () => {
    clearToken();
    renderAt("/metrics");
    expect(window.location.pathname + window.location.search).toBe("/login?next=%2Fmetrics");
    expect(screen.queryByRole("navigation", { name: "Main" })).not.toBeInTheDocument();
  });

  it("shows a 404 inside the shell for an unknown route, with a way back", async () => {
    renderAt("/nope");
    expect(await screen.findByRole("heading", { level: 1, name: "Page not found" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Back to Tasks" })).toHaveAttribute("href", "/");
    expect(screen.getAllByRole("navigation", { name: "Main" }).length).toBeGreaterThan(0);
    expect(document.title).toBe("Page not found · Warden");
  });

  it.each(["/", "/tasks/new", "/tasks/abc", "/approvals", "/policies", "/audit", "/metrics", "/settings"])("serves %s", async (path) => {
    renderAt(path);
    await screen.findAllByRole("navigation", { name: "Main" });
    expect(screen.queryByRole("heading", { name: "Page not found" })).not.toBeInTheDocument();
  });
});
