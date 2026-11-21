import { expect, test, type Request } from "@playwright/test";

function isTurnRequest(request: Request) {
  return (
    request.method() === "POST" &&
    /^\/api\/v1\/chat\/conversations\/[^/]+\/turns$/.test(
      new URL(request.url()).pathname,
    )
  );
}

test("composer choices apply to the next turn and fit the mobile layout", async ({
  page,
}) => {
  await page.addInitScript(() => localStorage.setItem("sakura.language", "en"));
  await page.goto("/app/chat");
  await expect(
    page.getByRole("heading", { name: "Start a conversation" }),
  ).toBeVisible();
  const approval = page.getByRole("combobox", {
    name: "Approval",
    exact: true,
  });
  const model = page.getByRole("combobox", { name: "Model", exact: true });
  const effort = page.getByRole("combobox", { name: "Reasoning effort" });
  const message = page.getByRole("textbox", { name: "Message", exact: true });
  const send = page.getByRole("button", { name: "Send", exact: true });

  await expect(approval).toHaveValue("ask");
  await expect(approval.locator("option[value='auto']")).toHaveJSProperty(
    "disabled",
    false,
  );
  await expect(approval.locator("option[value='bypass']")).toHaveJSProperty(
    "disabled",
    false,
  );
  await expect(
    page.getByText("You approve GitHub changes and Cloud Task launches."),
  ).toBeVisible();
  await expect(effort).toBeEnabled();
  await expect(page.getByLabel("Attach image")).toBeEnabled();

  await expect(model).toHaveValue("");
  await approval.selectOption("auto");
  await expect(
    page.getByText(
      "AI reviews write actions and asks for your approval only when it detects high risk or needs explicit authorization.",
    ),
  ).toBeVisible();
  await effort.selectOption("high");
  await message.fill("Hold this reply while I revoke MCP access");
  const firstRequest = page.waitForRequest(isTurnRequest);
  await send.click();
  expect((await firstRequest).postDataJSON()).toMatchObject({
    reasoning_effort: "high",
    approval_mode: "auto",
  });
  expect((await firstRequest).postDataJSON()).not.toHaveProperty(
    "model_option_id",
  );
  await expect(
    page.getByRole("button", { name: "Stop", exact: true }),
  ).toBeVisible();
  await expect(
    page.getByText("The browser fixture", { exact: true }),
  ).toBeVisible();

  await approval.selectOption("bypass");
  await expect(approval).toHaveValue("bypass");
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(
    page.getByText(
      "Runs permitted GitHub actions and launches Cloud Tasks without manual approval or automatic review.",
    ),
  ).toBeVisible();
  await expect(
    page.getByText(
      "Takes effect on the next tool call. Existing requests still need a decision.",
    ),
  ).toBeVisible();

  await model.selectOption({ label: "Fixture Assistant · Fixture provider" });
  const secondModel = await model.inputValue();
  expect(secondModel).toMatch(/^[0-9a-f]{64}$/);
  await expect(effort).toHaveValue("");
  await effort.selectOption("medium");
  await expect(
    await page.request.post("/__browser_fixture/release-chat-reply"),
  ).toBeOK();
  await expect(message).toHaveValue("");
  await message.fill("Apply the next conversation options");
  const secondRequest = page.waitForRequest(isTurnRequest);
  await send.click();
  expect((await secondRequest).postDataJSON()).toMatchObject({
    model_option_id: secondModel,
    reasoning_effort: "medium",
    approval_mode: "bypass",
  });
  await expect(send).toBeVisible();

  await page.setViewportSize({ width: 390, height: 844 });
  const history = page.getByRole("button", { name: "Conversation history" });
  const search = page.getByRole("searchbox");
  await expect(search).not.toBeVisible();
  await history.focus();
  await page.keyboard.press("Enter");
  await expect(search).toBeVisible();
  await page.keyboard.press("Enter");
  await expect(search).not.toBeVisible();
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(390);
});

test("unavailable approval modes remain disabled", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("sakura.language", "en"));
  await page.route("**/api/v1/chat/options", async (route) => {
    await route.fulfill({
      json: {
        models: [],
        default_approval_mode: "ask",
        approval_modes: [
          { id: "ask", available: true },
          { id: "auto", available: false },
          { id: "bypass", available: false },
        ],
      },
    });
  });
  await page.goto("/app/chat");
  const approval = page.getByRole("combobox", {
    name: "Approval",
    exact: true,
  });
  await expect(approval).toHaveValue("ask");
  await expect(approval.locator("option[value='auto']")).toHaveJSProperty(
    "disabled",
    true,
  );
  await expect(approval.locator("option[value='bypass']")).toHaveJSProperty(
    "disabled",
    true,
  );
  await expect(
    page.getByText("Some approval modes require runtime support."),
  ).toBeVisible();
});
