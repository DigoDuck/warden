import { defineConfig } from "@playwright/test";

// Ports of their own, so a run never collides with `make api` (8000), Compose (8010) or a
// dev server (5173) that happens to be up on the same machine.
const API_PORT = "8020";
const WEB_PORT = "5190";

export default defineConfig({
  testDir: "e2e",
  // Not *.spec.ts / *.test.ts: Vitest picks those up and would try to run a browser test.
  testMatch: "*.e2e.ts",
  // The worker really runs lint, types and tests in a sandbox before the pull request is
  // proposed: about a minute, more on a cold CI runner.
  timeout: 300_000,
  expect: { timeout: 15_000 },
  // One worker and no retries: the flow shares one database and one agent worker, and a
  // retry that passes would hide exactly the kind of timing bug this suite exists to find.
  workers: 1,
  retries: 0,
  reporter: "list",
  use: { baseURL: `http://localhost:${WEB_PORT}`, trace: "off" },
  webServer: [
    {
      // e2e/stack.py: fresh database, API, a real worker and a stand-in for GitHub.
      command: "uv run --directory ../backend python ../frontend/e2e/stack.py",
      url: `http://127.0.0.1:${API_PORT}/healthz`,
      env: { WARDEN_E2E_API_PORT: API_PORT },
      timeout: 180_000,
      reuseExistingServer: false,
      gracefulShutdown: { signal: "SIGTERM", timeout: 15_000 },
      stdout: "pipe",
    },
    {
      command: `npm run dev -- --port ${WEB_PORT} --strictPort`,
      url: `http://localhost:${WEB_PORT}/login`,
      env: { WARDEN_API_PORT: API_PORT },
      reuseExistingServer: false,
    },
  ],
});
