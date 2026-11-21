import { expect, test } from "@playwright/test";

test("Agent details show current, historical, and legacy runtime evidence only to task readers", async ({
  page,
  baseURL,
}, testInfo) => {
  await page.addInitScript(() => {
    if (!localStorage.getItem("sakura.language"))
      localStorage.setItem("sakura.language", "en");
  });
  await page.context().addCookies([
    { name: "test-role", value: "user", url: baseURL! },
  ]);

  const detail = await page.request.get("/api/v1/agent/tasks/74511");
  await expect(detail).toBeOK();
  expect((await detail.json()).data.runtime_binding).toEqual({
    backend: "pi",
    version: "1.5.2",
    protocol: 1,
    execution_round: 2,
    state: "current",
  });
  expect(await detail.text()).not.toMatch(/browser-private-|native_session_id/);
  const forbidden = await page.request.get("/api/v1/agent/tasks/74512");
  expect(forbidden.status()).toBe(404);

  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/app/agent/74511");
  await expect(page.getByRole("heading", { name: "Verified cloud task" })).toBeVisible();
  await expect(page.getByText("Verified runtime Pi 1.5.2 · protocol 1 · current round 2")).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  await page.screenshot({ path: testInfo.outputPath("agent-runtime-mobile.png") });

  await page.route("**/api/v1/agent/tasks/74511", async (route) => {
    const response = await route.fetch();
    const payload = await response.json();
    await route.fulfill({
      response,
      json: {
        ...payload,
        data: {
          ...payload.data,
          runtime_binding: {
            backend: "codex_app_server",
            version: "0.170.0",
            protocol: "jsonl",
            execution_round: 2,
            state: "current",
          },
        },
      },
    });
  });
  await page.reload();
  await expect(page.getByText("Verified runtime Codex 0.170.0 · protocol jsonl · current round 2")).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  await page.screenshot({ path: testInfo.outputPath("agent-codex-runtime-mobile.png") });

  await page.goto("/app/agent/74513");
  await expect(page.getByRole("heading", { name: "Legacy agent task" })).toBeVisible();
  await expect(page.getByText("No verified runtime recorded")).toBeVisible();

  await page.context().clearCookies({ name: "test-role" });
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.evaluate(() => localStorage.setItem("sakura.language", "zh-CN"));
  await page.goto("/app/agent/74512");
  await expect(page.getByRole("heading", { name: "Cloud task awaiting verification" })).toBeVisible();
  await expect(page.getByText("已验证运行时 Pi 1.5.2 · 协议 1 · 第 2 轮（历史记录）")).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("agent-runtime-desktop.png") });
});

test("a Codex task shows the native patch and submits its decision", async ({ page }, testInfo) => {
  await page.addInitScript(() => localStorage.setItem("sakura.language", "en"));
  await page.route("**/api/v1/agent/tasks/74511", async (route) => {
    const response = await route.fetch();
    const { data } = await response.json();
    await route.fulfill({
      response,
      json: { data: {
        ...data,
        status: "editing",
        runtime_binding: {
          backend: "codex_app_server", version: "0.170.0", protocol: "jsonl",
          execution_round: 2, state: "current",
        },
      } },
    });
  });
  let waiting = true;
  await page.route("**/api/v1/agent/tasks/74511/codex-approval", (route) =>
    route.fulfill({
      json: {
        pending: waiting ? {
          id: 49,
          files: [{ path: "docs/change.md", kind: "add", diff: "+Verified patch\n" }],
          decisions: ["accept", "decline", "cancel"],
          limited_preview: false,
        } : null,
      },
    }),
  );
  await page.route("**/api/v1/agent/tasks/74511/codex-approval/49", async (route) => {
    expect(waiting).toBe(true);
    expect(route.request().method()).toBe("POST");
    expect(route.request().headers()["x-csrf-token"]).toBeTruthy();
    expect(route.request().postDataJSON()).toEqual({ decision: "accept" });
    waiting = false;
    await route.fulfill({ status: 204 });
  });
  await page.route(
    (url) => url.pathname === "/api/v1/agent/tasks/74511/stream-data",
    (route) => route.fulfill({
      json: {
        messages: [], tool_calls: [], has_more: false,
        task_status: "editing", can_send_prompt: true,
        prompts: [{
          id: 8, status: "unconfirmed", submitted_by: "maintainer",
          content: "Keep the original documentation heading.",
        }],
      },
    }),
  );
  await page.setViewportSize({ width: 390, height: 900 });
  await page.goto("/app/agent/74511");
  const heading = page.getByRole("heading", { name: "Codex requests approval" });
  await expect(heading).toBeVisible();
  await expect(page.getByText("docs/change.md", { exact: true })).toBeVisible();
  await expect(page.getByText("+Verified patch", { exact: false })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  await page.screenshot({ path: testInfo.outputPath("codex-approval-mobile.png") });
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.screenshot({ path: testInfo.outputPath("codex-approval-desktop.png") });
  await page.getByRole("button", { name: "Approve once" }).click();
  await expect(heading).toHaveCount(0);
  expect(waiting).toBe(false);
  await page.getByText("Your feedback", { exact: true }).click();
  await expect(page.getByText("Delivery unconfirmed", { exact: true })).toBeVisible();
});
