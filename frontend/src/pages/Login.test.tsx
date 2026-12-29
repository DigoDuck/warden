import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { UnauthorizedRedirect } from "../components/SessionGuard";
import { clearToken, getToken, setToken } from "../api/token";
import { ADMIN, json } from "../test/session";
import { Login } from "./Login";

function Where() {
  const { pathname, search } = useLocation();
  return <p data-testid="where">{pathname + search}</p>;
}

let client: QueryClient;

function renderLogin(entry = "/login") {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[entry]}>
        <UnauthorizedRedirect />
        <Routes>
          <Route path="/login" element={<Login />} />
          <Route path="*" element={<p>Somewhere else</p>} />
        </Routes>
        <Where />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const where = () => screen.getByTestId("where").textContent;
const email = () => screen.getByLabelText("Email");
const password = () => screen.getByLabelText("Password");

const SESSION = { token: "tok-1", expires_at: "2026-12-30T00:00:00Z", user: ADMIN };

async function signIn(secret = "correct horse battery") {
  await userEvent.type(email(), "ada@example.com");
  await userEvent.type(password(), secret);
  await userEvent.click(screen.getByRole("button", { name: "Sign in" }));
}

/** POST /auth/login answers with `response`; GET /me with the user. */
function loginAnswers(response: () => Response) {
  vi.mocked(fetch).mockImplementation(async (url) => (String(url).endsWith("/me") ? json(ADMIN) : response()));
}

describe("Login", () => {
  beforeEach(() => {
    clearToken();
    vi.stubGlobal("fetch", vi.fn());
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("asks for email and password, outside the shell", () => {
    renderLogin();
    expect(screen.getByRole("heading", { level: 1, name: "Sign in" })).toBeInTheDocument();
    expect(screen.getByText("Warden")).toBeInTheDocument();
    expect(document.title).toBe("Sign in · Warden");
    expect(email()).toHaveAttribute("type", "email");
    expect(email()).toHaveAttribute("autocomplete", "username");
    expect(password()).toHaveAttribute("type", "password");
    expect(password()).toHaveAttribute("autocomplete", "current-password");
    expect(screen.queryByRole("navigation")).not.toBeInTheDocument();
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    expect(fetch).not.toHaveBeenCalled();
  });

  it("says the session ended when it was sent here for that", () => {
    renderLogin("/login?reason=expired");
    expect(screen.getByRole("status")).toHaveTextContent("Your session ended. Sign in again.");
  });

  it("stores the token, seeds the session and goes where the user was", async () => {
    loginAnswers(() => json(SESSION));
    renderLogin(`/login?next=${encodeURIComponent("/audit?action=x")}`);
    await signIn();

    await waitFor(() => expect(where()).toBe("/audit?action=x"));
    expect(getToken()).toBe("tok-1");
    expect(client.getQueryData(["session"])).toEqual(ADMIN);
    const [url, init] = vi.mocked(fetch).mock.calls[0];
    expect(url).toBe("/api/auth/login");
    expect(JSON.parse(String(init?.body))).toEqual({ email: "ada@example.com", password: "correct horse battery" });
  });

  it.each([
    "//evil.example",
    "https://evil.example",
    "/\\evil.example",
    "/\t/evil.example",
    "javascript:alert(1)",
    "audit",
  ])("goes home instead of following next=%j", async (next) => {
    loginAnswers(() => json(SESSION));
    renderLogin(`/login?next=${encodeURIComponent(next)}`);
    await signIn();
    await waitFor(() => expect(where()).toBe("/"));
  });

  it("disables the button while signing in", async () => {
    vi.mocked(fetch).mockReturnValue(new Promise(() => {}));
    renderLogin();
    await signIn();
    expect(screen.getByRole("button", { name: "Signing in…" })).toBeDisabled();
  });

  it("answers a 401 with one vague message, keeps the email and returns to the password", async () => {
    loginAnswers(() => json({ detail: "invalid credentials, or too many attempts: wait and try again" }, 401));
    renderLogin("/login?next=%2Fmetrics");
    await signIn("wrong password");

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Email or password is incorrect, or there were too many attempts. Wait a minute and try again.",
    );
    expect(email()).toHaveValue("ada@example.com");
    expect(password()).toHaveValue("");
    expect(password()).toHaveFocus();
    expect(where()).toBe("/login?next=%2Fmetrics");
    expect(getToken()).toBeNull();
  });

  it("puts each 422 message next to its field", async () => {
    loginAnswers(() => json({ detail: [{ loc: ["body", "email"], msg: "not an email address", type: "x" }] }, 422));
    renderLogin();
    await signIn();

    await waitFor(() => expect(email()).toHaveAttribute("aria-invalid", "true"));
    expect(email()).toHaveAccessibleDescription("not an email address");
    expect(password()).not.toHaveAttribute("aria-invalid");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it.each([
    ["a network error", () => Promise.reject(new TypeError("offline"))],
    ["a 502", () => Promise.resolve(new Response("bad gateway", { status: 502 }))],
  ])("says the server could not be reached on %s", async (_name, answer) => {
    vi.mocked(fetch).mockImplementation(answer);
    renderLogin();
    await signIn();
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not reach the server. Try again.");
  });

  it("sends someone already signed in to next", async () => {
    setToken("t");
    vi.mocked(fetch).mockResolvedValue(json(ADMIN));
    renderLogin("/login?next=%2Fmetrics");
    await waitFor(() => expect(where()).toBe("/metrics"));
  });

  it("shows the form when the stored token is dead", async () => {
    setToken("stale");
    vi.mocked(fetch).mockResolvedValue(json({}, 401));
    renderLogin();
    expect(await screen.findByLabelText("Email")).toBeInTheDocument();
    expect(getToken()).toBeNull();
    expect(where()).toBe("/login");
  });
});
