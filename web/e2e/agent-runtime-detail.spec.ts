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
