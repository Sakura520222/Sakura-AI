import { expect, test } from "@playwright/test";

const conversation = "b25efb6a-d31e-4cdf-93fa-daad5c823249";
const path = `/api/v1/chat/conversations/${conversation}`;
const model = "a".repeat(64);
const turn = "031f3936-442a-4bca-8768-82a4679cd8a4";
const prompt = "Find the commit and PR for Cloud Task #42.";
const answer = "Cloud Task #42 opened its draft pull request.";

function options(available: boolean) {
  return {
    backend: "codex_app_server",
    scope: "cloud_task_evidence",
    available,
    models: available
      ? [{ id: model, label: "Evidence model", provider: "Fixture" }]
      : [],
  };
}

test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("sakura.language", "en"));
});

test("the repository composer explicitly routes a read-only turn to Codex", async ({
  page,
}) => {
  let completed = false;
  await page.route(`**${path}/codex-read-only`, (route) =>
    route.fulfill({ json: options(true) }),
  );
  await page.route(`**${path}?*`, async (route) => {
    if (!completed) return route.continue();
    const response = await route.fetch();
    const original = await response.json();
    await route.fulfill({
      response,
      json: {
        ...original,
        turns: [
          ...original.turns,
          {
            id: turn,
            message: prompt,
            answer,
            runtime: "codex_read_only",
            status: "completed",
            error: null,
            tool_events: [{ name: "cloud_task_evidence", status: "completed" }],
          },
        ],
      },
    });
  });
  await page.route(`**${path}/codex-read-only/turns`, async (route) => {
    completed = true;
    await route.fulfill({
      contentType: "text/event-stream",
      body: [
        { type: "admitted", turn_id: turn, replayed: false },
        { type: "tool", name: "cloud_task_evidence", status: "completed" },
        { type: "text", text: answer },
        { type: "done", status: "completed", error: null },
      ]
        .map((event) => `data: ${JSON.stringify(event)}\n\n`)
        .join(""),
    });
  });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(`/app/chat?id=${conversation}`);
  const runtime = page.getByRole("combobox", { name: "Runtime", exact: true });
  const approval = page.getByRole("combobox", {
    name: "Approval",
    exact: true,
  });
  const message = page.getByRole("textbox", { name: "Message", exact: true });

  await expect(runtime).toHaveValue("pi");
  await approval.selectOption("bypass");
  await runtime.selectOption("codex_read_only");
  await expect(approval).toHaveCount(0);
  await expect(page.getByLabel("Reasoning effort")).toHaveCount(0);
  await expect(page.getByLabel("Attach image")).toHaveCount(0);
  await page
    .getByRole("combobox", { name: "Model", exact: true })
    .selectOption(model);
  await message.fill(prompt);
  const request = page.waitForRequest(`**${path}/codex-read-only/turns`);
  await page.getByRole("button", { name: "Send", exact: true }).click();
  expect((await request).postDataJSON()).toEqual({
    request_id: expect.stringMatching(/^[0-9a-f-]{36}$/),
    message: prompt,
    model_option_id: model,
  });
  const stored = page.locator(`#chat-turn-${turn}`);
  await expect(
    stored.getByText("Codex read-only", { exact: true }),
  ).toBeVisible();
  await expect(stored.getByText(answer, { exact: true })).toBeVisible();
  await expect(stored.getByText("cloud_task_evidence")).toBeVisible();
  await expect(message).toHaveValue("");
  await runtime.selectOption("pi");
  await expect(approval).toHaveValue("bypass");
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(390);
});

test("a revoked native route preserves the draft and cannot fall back to Pi", async ({
  page,
}) => {
  let available = true;
  let piRequests = 0;
  await page.route(`**${path}/codex-read-only`, (route) =>
    route.fulfill({ json: options(available) }),
  );
  await page.route(`**${path}/codex-read-only/turns`, async (route) => {
    available = false;
    await route.fulfill({
      status: 503,
      json: { detail: "chat_codex_read_only_unavailable" },
    });
  });
  await page.route(`**${path}/turns`, (route) => {
    piRequests += 1;
    return route.abort();
  });
  await page.goto(`/app/chat?id=${conversation}`);
  const runtime = page.getByRole("combobox", { name: "Runtime", exact: true });
  const message = page.getByRole("textbox", { name: "Message", exact: true });
  const send = page.getByRole("button", { name: "Send", exact: true });

  await runtime.selectOption("codex_read_only");
  await message.fill(prompt);
  await send.click();
  await expect(
    page
      .getByRole("alert")
      .filter({ hasText: "Codex read-only is unavailable" }),
  ).toBeVisible();
  await expect(runtime).toHaveValue("codex_read_only");
  await expect(
    runtime.locator("option[value='codex_read_only']"),
  ).toHaveJSProperty("disabled", true);
  await expect(message).toHaveValue(prompt);
  await expect(send).toBeDisabled();
  expect(piRequests).toBe(0);
  await runtime.selectOption("pi");
  await expect(message).toHaveValue(prompt);
  await expect(send).toBeEnabled();
});
