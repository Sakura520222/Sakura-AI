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
    true,
  );
  await expect(approval.locator("option[value='bypass']")).toHaveJSProperty(
    "disabled",
    true,
  );
  await expect(
    page.getByText("Some approval modes require runtime support."),
  ).toBeVisible();
  await expect(effort).toBeDisabled();
  await expect(page.getByLabel("Attach image")).toBeEnabled();

  await model.selectOption({ label: "Fixture Reasoner · Fixture provider" });
  const firstModel = await model.inputValue();
  expect(firstModel).toMatch(/^[0-9a-f]{64}$/);
  await effort.selectOption("high");
  await message.fill("Hold this reply while I revoke MCP access");
  const firstRequest = page.waitForRequest(isTurnRequest);
  await send.click();
  expect((await firstRequest).postDataJSON()).toMatchObject({
    model_option_id: firstModel,
    reasoning_effort: "high",
    approval_mode: "ask",
  });
  await expect(
    page.getByRole("button", { name: "Stop", exact: true }),
  ).toBeVisible();

  await model.selectOption({ label: "Fixture Assistant · Fixture provider" });
  const secondModel = await model.inputValue();
  expect(secondModel).not.toBe(firstModel);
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
    approval_mode: "ask",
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
