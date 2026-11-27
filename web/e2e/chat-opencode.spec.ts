import { expect, test } from "@playwright/test";

const model = "e".repeat(64);
const task = "Explain the previous answer";
for (const profile of [
  { runtime: "opencode", route: "opencode", name: "OpenCode", version: "1.19.6", versionName: "OpenCode" },
  { runtime: "claude_code", route: "claude", name: "Claude Code", version: "0.2.185", versionName: "Claude Agent SDK" },
]) {
  test(profile.name + " sends text through the normal Chat entry", async ({ page }, testInfo) => {
    const answer = "A reply from " + profile.name + ".";
    await page.addInitScript(() => localStorage.setItem("sakura.language", "en"));
    await page.route("**/api/v1/chat/" + profile.route, (route) =>
      route.fulfill({
        json: {
          available: true,
          version: profile.version,
          models: [{ id: model, label: "Main text model", provider: "Fixture" }],
        },
      }),
    );

    let saved = false;
    const turnId = "ab49ab44-4f3b-4db0-b20e-72a752e253cf";
    await page.route("**/api/v1/chat/conversations/*/turns", async (route) => {
      const payload = route.request().postDataJSON();
      expect(payload).toMatchObject({
        message: task,
        model_option_id: model,
        runtime_backend: profile.runtime,
      });
      expect(payload).not.toHaveProperty("approval_mode");
      expect(payload).not.toHaveProperty("reasoning_effort");
      saved = true;
      const frames = [
        {
          type: "admitted",
          turn_id: turnId,
          replayed: false,
          runtime: profile.runtime,
          model_option_id: model,
        },
        { type: "text", text: answer },
        { type: "done", turn_id: turnId, status: "completed", error: null },
      ];
      await route.fulfill({
        contentType: "text/event-stream",
        body: frames.map((frame) => `data: ${JSON.stringify(frame)}\n\n`).join(""),
      });
    });
    await page.route(/\/api\/v1\/chat\/conversations\/[^/?]+\?/, async (route) => {
      if (!saved) return route.continue();
      const response = await route.fetch();
      const detail = await response.json();
      await route.fulfill({
        response,
        json: {
          ...detail,
          turns: [
            {
              id: turnId,
              runtime: profile.runtime,
              runtime_version: profile.version,
              message: task,
              answer,
              status: "completed",
              error: null,
              has_image: false,
              tool_events: [],
              created_at: "2026-11-19T09:00:00Z",
            },
          ],
        },
      });
    });

    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/app/chat");
    const runtime = page.getByRole("combobox", { name: "Runtime", exact: true });
    await expect(runtime).toHaveValue("pi");
    await runtime.selectOption(profile.runtime);
    await expect(page.getByRole("combobox", { name: "Approval" })).toHaveCount(0);
    await expect(page.getByLabel("Attach image")).toHaveCount(0);
    await expect(page.getByText(profile.name + " handles text chat.", { exact: false })).toBeVisible();
    await page.getByRole("combobox", { name: "Model", exact: true }).selectOption(model);
    await page.getByRole("textbox", { name: "Message", exact: true }).fill(task);
    await page.getByRole("button", { name: "Send", exact: true }).click();
    await expect(page.getByText(profile.versionName + " " + profile.version, { exact: true })).toBeVisible();
    await expect(page.getByText(answer, { exact: true })).toBeVisible();
    await expect(runtime).toHaveValue(profile.runtime);
    await page.screenshot({ path: testInfo.outputPath(profile.route + "-chat-mobile.png") });
    await page.reload();
    await expect(page.getByText(profile.versionName + " " + profile.version, { exact: true })).toBeVisible();
  });
}
