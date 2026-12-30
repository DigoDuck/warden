import AxeBuilder from "@axe-core/playwright";
import { expect, type Page, test } from "@playwright/test";

// Created by e2e/stack.py in a database it drops and recreates on every run.
const OPERATOR = { email: "operator@warden.test", password: "e2e operator password" };
const ADMIN = { email: "admin@warden.test", password: "e2e admin password" };

// The tests build on each other on purpose (the second audits the screens the first one
// filled with a real task), so a failure stops the file instead of reporting noise.
test.describe.configure({ mode: "serial" });

async function signIn(page: Page, who: { email: string; password: string }) {
  await page.goto("/");
  await expect(page).toHaveURL(/\/login/);
  await page.getByLabel("Email").fill(who.email);
  await page.getByLabel("Password").fill(who.password);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("heading", { level: 1, name: "Tasks" })).toBeVisible();
}

let taskUrl = "";

test("a wrong password is refused without saying why", async ({ page }) => {
  await page.goto("/login");
  await page.getByLabel("Email").fill(OPERATOR.email);
  await page.getByLabel("Password").fill("not the password");
  await page.getByRole("button", { name: "Sign in" }).click();

  await expect(page.getByRole("alert")).toContainText("Email or password is incorrect");
  await expect(page).toHaveURL(/\/login/);
});

test("an operator submits a task, sees the denial, approves the pull request and the task succeeds", async ({
  page,
}) => {
  await signIn(page, OPERATOR);

  await page.getByRole("link", { name: "New task" }).first().click();
  await page.getByLabel("Task description").fill("Add a notes module to the widget service");
  await page.getByRole("button", { name: "Submit task" }).click();
  await expect(page).toHaveURL(/\/tasks\/[0-9a-f-]{36}/);
  taskUrl = page.url();

  // The model asked for .env; the control plane said no, and the run carried on. The status
  // only reaches "Waiting for approval" after the sandbox ran lint, types and tests and the
  // reviewer's verdict passed: nothing before that proposes a pull request.
  const header = page.getByRole("banner").or(page.locator("header")).first();
  await expect(header.getByText("Waiting for approval")).toBeVisible({ timeout: 240_000 });

  await page.getByRole("button", { name: /Iteration 1/ }).click();
  const timeline = page.getByRole("tabpanel");
  await expect(timeline.getByText("Denied").first()).toBeVisible();
  await expect(timeline.getByText("never-read-secrets").first()).toBeVisible();

  // The evidence is the control plane's own measurement, labelled as such.
  await page.getByRole("tab", { name: "Diff" }).click();
  await expect(page.getByRole("tabpanel").getByText("src/notes.py").first()).toBeVisible();
  await expect(page.getByRole("tabpanel").getByText("Verified").first()).toBeVisible();

  await page.getByRole("link", { name: /Approvals/ }).click();
  await expect(page.getByRole("heading", { level: 1, name: "Approvals" })).toBeVisible();
  await expect(page.getByText("open-pr-needs-human")).toBeVisible();
  await page.getByRole("button", { name: "Approve", exact: true }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("github:pr:open");
  await dialog.getByRole("button", { name: "Approve pull request" }).click();
  await expect(page.getByRole("status").filter({ hasText: "Approved." })).toBeVisible();

  // The worker resumes the same task and opens the pull request against the stand-in GitHub.
  await page.goto(taskUrl);
  await expect(page.locator("header").first().getByText("Succeeded")).toBeVisible({
    timeout: 120_000,
  });
});

test("the screens an operator uses have no detectable WCAG A/AA violation", async ({ page }) => {
  test.skip(taskUrl === "", "needs the task the previous test created");
  await signIn(page, ADMIN);

  const screens = ["/", "/tasks/new", new URL(taskUrl).pathname, "/approvals?view=history", "/policies", "/audit", "/metrics", "/evals", "/users"];
  const problems: string[] = [];
  for (const path of screens) {
    await page.goto(path);
    await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
    // Let the first data load replace the skeletons: a page audited while loading says
    // nothing about the page a person reads.
    await page.waitForLoadState("networkidle").catch(() => {});
    const { violations } = await new AxeBuilder({ page })
      .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"])
      .analyze();
    for (const v of violations) {
      problems.push(`${path}: ${v.id} (${v.impact}) x${v.nodes.length}: ${v.nodes[0]?.target.join(" ")}`);
    }
  }
  expect(problems).toEqual([]);
});

test("the sign-in screen has no detectable WCAG A/AA violation", async ({ page }) => {
  await page.goto("/login");
  await expect(page.getByRole("heading", { level: 1, name: "Sign in" })).toBeVisible();
  const { violations } = await new AxeBuilder({ page })
    .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"])
    .analyze();
  expect(violations.map((v) => `${v.id}: ${v.nodes[0]?.target.join(" ")}`)).toEqual([]);
});
