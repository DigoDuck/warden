import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { apiFetch, notifyUnauthorized } from "../api/client";
import { useSession } from "../api/session";
import { clearToken, getToken, setToken } from "../api/token";
import { ADMIN, json, USER } from "../test/session";
import { RequireSession, UnauthorizedRedirect } from "./SessionGuard";

function Where() {
  const { pathname, search } = useLocation();
  return <p data-testid="where">{pathname + search}</p>;
}

function Page() {
  const { user, can } = useSession();
  return (
    <>
      <h1>Secret page</h1>
      <p>{user?.email}</p>
      <p>{user?.role}</p>
      <p>{can("users:manage") ? "manages users" : "cannot manage users"}</p>
      <button type="button" onClick={() => apiFetch("/tasks").catch(() => {})}>
        Fetch
      </button>
    </>
  );
}

let client: QueryClient;

function renderAt(path: string) {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <UnauthorizedRedirect />
        <Routes>
          <Route path="/login" element={<h1>Login screen</h1>} />
          <Route element={<RequireSession />}>
            <Route path="/audit" element={<Page />} />
          </Route>
        </Routes>
        <Where />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const where = () => screen.getByTestId("where").textContent;

describe("session", () => {
  beforeEach(() => {
    clearToken();
    vi.stubGlobal("fetch", vi.fn());
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("sends a visitor without a token to login, remembering path and query", () => {
    renderAt("/audit?action=x");
    expect(where()).toBe(`/login?next=${encodeURIComponent("/audit?action=x")}`);
    expect(screen.queryByRole("heading", { name: "Secret page" })).not.toBeInTheDocument();
    expect(fetch).not.toHaveBeenCalled();
  });

  it("shows a skeleton, not the page, while GET /me is in flight", () => {
    setToken("t");
    vi.mocked(fetch).mockReturnValue(new Promise(() => {}));
    renderAt("/audit");
    expect(screen.getByText("Loading…")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Secret page" })).not.toBeInTheDocument();
  });

  it("exposes the user and what they can do", async () => {
    setToken("t");
    vi.mocked(fetch).mockResolvedValue(json(ADMIN));
    renderAt("/audit");
    expect(await screen.findByText("ada@example.com")).toBeInTheDocument();
    expect(screen.getByText("admin")).toBeInTheDocument();
    expect(screen.getByText("manages users")).toBeInTheDocument();
    expect(vi.mocked(fetch).mock.calls[0][0]).toBe("/api/me");
  });

  it("answers no to a scope the user does not hold", async () => {
    setToken("t");
    vi.mocked(fetch).mockResolvedValue(json(USER));
    renderAt("/audit");
    expect(await screen.findByText("cannot manage users")).toBeInTheDocument();
  });

  it("offers a retry when GET /me fails for a reason other than 401", async () => {
    setToken("t");
    vi.mocked(fetch).mockResolvedValueOnce(json({}, 500)).mockResolvedValue(json(ADMIN));
    renderAt("/audit");
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load your session. (HTTP 500)");
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("heading", { name: "Secret page" })).toBeInTheDocument();
  });

  it("on a 401, drops the token and the cache and goes to login saying the session ended", async () => {
    setToken("t");
    vi.mocked(fetch).mockImplementation(async (url) =>
      String(url).endsWith("/me") ? json(ADMIN) : json({}, 401),
    );
    renderAt("/audit?action=x");
    await userEvent.click(await screen.findByRole("button", { name: "Fetch" }));

    await waitFor(() => expect(where()).toBe(`/login?next=${encodeURIComponent("/audit?action=x")}&reason=expired`));
    expect(getToken()).toBeNull();
    expect(client.getQueryCache().getAll()).toHaveLength(0);
  });

  it("does not move anyone who is already on /login", async () => {
    renderAt("/login?next=%2Fmetrics");
    setToken("stale");
    notifyUnauthorized();
    expect(where()).toBe("/login?next=%2Fmetrics");
    expect(getToken()).toBeNull();
  });
});
