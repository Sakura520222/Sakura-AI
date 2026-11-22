import { expect, test } from "@playwright/test";

test("cloud tasks retain the same GitHub intent across a submission retry", async ({
  page,
}, testInfo) => {
  await page.addInitScript(() => localStorage.setItem("sakura.language", "en"));
  await page.route("**/api/v1/agent/cloud-tasks/runtime-options", (route) =>
    route.fulfill({
      json: { codex: null, pi_approval_modes: ["ask", "auto", "bypass"] },
    }),
  );
  await page.route(
    (url) => url.pathname === "/api/v1/agent/tasks",
    (route) =>
      route.fulfill({
        json: {
          success: true,
          data: { items: [], total: 0, page: 1, total_pages: 1, per_page: 20 },
        },
      }),
  );
  const bodies: object[] = [];
  await page.route("**/api/v1/agent/cloud-tasks", async (route) => {
    bodies.push(route.request().postDataJSON());
    expect(route.request().headers()["x-csrf-token"]).toBeTruthy();
    await route.fulfill(
      bodies.length === 1
        ? { status: 503, json: { detail: "cloud_task_github_unavailable" } }
        : { status: 202, json: { success: true, task_id: 745 } },
    );
  });
  await page.setViewportSize({ width: 390, height: 880 });
  await page.goto("/app/cloud-tasks");
  await expect(
    page.getByRole("heading", { name: "Cloud tasks" }),
  ).toBeVisible();
  await expect(page.getByText("No tasks yet", { exact: true })).toBeVisible();
  await expect(page.getByLabel("Approval mode")).toHaveValue("auto");
  await expect(page.getByText(/AI reviews workspace operations/)).toBeVisible();
  await page.getByLabel("GitHub repository").fill("owner/repository");
  await page.getByLabel("Base branch").fill("main");
  await page.getByLabel("Related issue (optional)").fill("42");
  await page
    .getByLabel("Task goal")
    .fill("Fix empty input in the example parser.");
  await expect(page.locator("html")).toHaveJSProperty("lang", "en");
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(390);
  await page.screenshot({
    path: testInfo.outputPath("cloud-tasks-mobile.png"),
  });
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.screenshot({
    path: testInfo.outputPath("cloud-tasks-desktop.png"),
  });
  await page.getByRole("button", { name: "Start cloud task" }).click();
  await expect(page.getByRole("alert")).toContainText("Submission failed");
  await expect(page.getByLabel("Task goal")).toHaveValue(
    "Fix empty input in the example parser.",
  );
  await page.getByRole("button", { name: "Start cloud task" }).click();
  await expect(page).toHaveURL(/\/app\/agent\/745$/);
  expect(bodies).toHaveLength(2);
  expect(bodies[0]).toEqual(bodies[1]);
  expect(bodies[1]).toEqual({
    request_id: expect.any(String),
    repo_full_name: "owner/repository",
    base_branch: "main",
    issue_number: 42,
    goal: "Fix empty input in the example parser.",
    runtime: { backend: "pi", approval_mode: "auto" },
  });
});

test("the cloud task submits the selected Codex mode", async ({
  page,
}, testInfo) => {
  await page.addInitScript(() => localStorage.setItem("sakura.language", "en"));
  await page.route("**/api/v1/agent/cloud-tasks/runtime-options", (route) =>
    route.fulfill({
      json: {
        codex: {
          version: "0.170.0",
          approval_modes: ["ask", "auto", "bypass"],
        },
        pi_approval_modes: ["ask", "auto", "bypass"],
      },
    }),
  );
  const bodies: { request_id: string; runtime: object }[] = [];
  await page.route("**/api/v1/agent/cloud-tasks", async (route) => {
    bodies.push(route.request().postDataJSON());
    await route.fulfill(
      bodies.length === 1
        ? { status: 409, json: { detail: "cloud_task_codex_unavailable" } }
        : { status: 202, json: { success: true, task_id: 745 } },
    );
  });
  await page.setViewportSize({ width: 390, height: 880 });
  await page.goto("/app/cloud-tasks");
  const runtime = page.getByRole("combobox", { name: "Runtime", exact: true });
  const approval = page.getByRole("combobox", {
    name: "Approval mode",
    exact: true,
  });
  await expect(runtime).toHaveValue("pi");
  await runtime.selectOption("codex_app_server");
  await expect(approval).toHaveValue("ask");
  await approval.selectOption("bypass");
  await page.getByLabel("GitHub repository").fill("owner/repository");
  await page.getByLabel("Task goal").fill("Update README.md.");
  await expect(
    page.getByText(
      "Codex edits files in the task workspace without manual approval or automatic review.",
    ),
  ).toBeVisible();
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(390);
  await page.screenshot({
    path: testInfo.outputPath("cloud-codex-mobile.png"),
  });
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.screenshot({
    path: testInfo.outputPath("cloud-codex-desktop.png"),
  });
  const start = page.getByRole("button", { name: "Start cloud task" });
  await start.click();
  await expect(page.getByRole("alert")).toContainText(
    "The Codex workspace configuration changed",
  );
  await expect(approval).toHaveValue("bypass");
  await approval.selectOption("auto");
  await start.click();
  await expect(page).toHaveURL(/\/app\/agent\/745$/);
  expect(bodies.map((body) => body.runtime)).toEqual([
    { backend: "codex_app_server", approval_mode: "bypass" },
    { backend: "codex_app_server", approval_mode: "auto" },
  ]);
  expect(bodies[0].request_id).not.toEqual(bodies[1].request_id);
});
