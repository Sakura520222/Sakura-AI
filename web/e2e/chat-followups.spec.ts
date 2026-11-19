import { expect, test, type Request } from "@playwright/test";

test.use({ hasTouch: true });

const hold = "Hold this reply while I revoke MCP access";
const followupPath = /^\/api\/v1\/chat\/conversations\/[^/]+\/followups$/;
const isFollowup = (request: Request) =>
  request.method() === "POST" &&
  followupPath.test(new URL(request.url()).pathname);
const isApproval = (request: Request) =>
  request.method() === "PATCH" &&
  /^\/api\/v1\/chat\/conversations\/[^/]+\/turns\/[^/]+\/approval$/.test(
    new URL(request.url()).pathname,
  );
const isStart = (request: Request) =>
  request.method() === "POST" &&
  /^\/api\/v1\/chat\/conversations\/[^/]+\/followups\/[^/]+\/start$/.test(
    new URL(request.url()).pathname,
  );

test("steer and queue with IME, keyboard and touch while preserving a rejected draft", async ({
  page,
}) => {
  await page.addInitScript(() => localStorage.setItem("sakura.language", "en"));
  await page.goto("/app/chat");
  const message = page.getByRole("textbox", { name: "Message", exact: true });
  const approval = page.getByRole("combobox", {
    name: "Approval",
    exact: true,
  });
  await expect(approval).toHaveValue("ask");
  await expect(approval.locator("option[value='ask']")).toHaveText(
    "Ask for approval",
  );
  await expect(approval.locator("option[value='auto']")).toHaveText(
    "Approve for me",
  );
  await expect(approval.locator("option[value='bypass']")).toHaveText(
    "Full access",
  );
  await page.getByLabel("Attach image").setInputFiles({
    name: "fixture.png",
    mimeType: "image/png",
    buffer: Buffer.from(
      "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4//8/AAX+Av4N70a4AAAAAElFTkSuQmCC",
      "base64",
    ),
  });
  await message.fill(hold);
  await page.getByRole("button", { name: "Send", exact: true }).click();
  const delivery = page.getByRole("combobox", { name: "Follow-up delivery" });
  const pending = page.getByRole("list", { name: "Pending follow-ups" });
  const model = page.getByRole("combobox", { name: "Model", exact: true });
  await expect(delivery).toHaveValue("steer");
  await expect(message).toHaveValue("");
  await expect
    .poll(async () => (await model.boundingBox())?.width ?? 0)
    .toBeGreaterThan(100);
  const approvalResponse = page.waitForResponse((response) =>
    isApproval(response.request()),
  );
  await approval.selectOption("bypass");
  const switched = await approvalResponse;
  expect(switched.ok()).toBe(true);
  const active = await switched.json();
  expect(active).toMatchObject({ approval_mode: "bypass" });
  expect(switched.url()).toContain(`/turns/${active.turn_id}/approval`);
  await expect(approval).toHaveValue("bypass");
  await expect(
    page.getByText("Takes effect on the next tool call.", { exact: false }),
  ).toBeVisible();

  const guide = "Check the GitHub evidence again";
  await message.fill(guide);
  await message.dispatchEvent("compositionstart", { data: "检查" });
  const unexpected = page
    .waitForRequest(isFollowup, { timeout: 300 })
    .catch(() => null);
  await message.dispatchEvent("keydown", {
    key: "Enter",
    isComposing: true,
  });
  await message.dispatchEvent("keydown", {
    key: "Enter",
    ctrlKey: true,
    isComposing: true,
  });
  expect(await unexpected).toBeNull();
  await message.dispatchEvent("compositionend", { data: "检查" });

  let failedRequest: Request | undefined;
  await page.route(
    "**/api/v1/chat/conversations/*/followups",
    async (route) => {
      if (isFollowup(route.request()) && failedRequest === undefined) {
        failedRequest = route.request();
        await route.fulfill({
          status: 503,
          json: { detail: "chat_runtime_unavailable" },
        });
      } else {
        await route.continue();
      }
    },
  );
  await message.press("Enter");
  await expect(
    page
      .getByRole("alert")
      .getByText("The chat runtime is currently unavailable."),
  ).toBeVisible();
  await expect(message).toHaveValue(guide);
  await expect(
    page.getByRole("button", { name: "Stop", exact: true }),
  ).toBeVisible();

  const guideRetry = page.waitForRequest(isFollowup);
  await message.press("Enter");
  const sentGuide = (await guideRetry).postDataJSON();
  expect(sentGuide).toMatchObject({
    message: guide,
    delivery: "steer",
    request_id: failedRequest?.postDataJSON().request_id,
  });
  expect(sentGuide).not.toHaveProperty("approval_mode");
  await expect(pending.getByText(guide)).toBeVisible();
  await expect(pending.getByText("Steering pending")).toBeVisible();

  await model.selectOption({ label: "Fixture Reasoner · Fixture provider" });
  await page
    .getByRole("combobox", { name: "Reasoning effort" })
    .selectOption("high");
  const keyboardMessage = "Queue a keyboard follow-up";
  await message.fill(keyboardMessage);
  const keyboardResponse = page.waitForResponse((response) =>
    isFollowup(response.request()),
  );
  await message.press("Control+Enter");
  const keyboard = await keyboardResponse;
  expect(keyboard.request().postDataJSON()).toMatchObject({
    message: keyboardMessage,
    delivery: "queue",
    model_option_id: await model.inputValue(),
    reasoning_effort: "high",
    approval_mode: "bypass",
  });
  const keyboardId = (await keyboard.json()).id;
  await expect(pending.getByText(keyboardMessage)).toBeVisible();

  await page.setViewportSize({ width: 390, height: 844 });
  const touchMessage = "Queue a touch follow-up";
  await approval.selectOption("auto");
  await delivery.selectOption("queue");
  await message.fill(touchMessage);
  const touchResponse = page.waitForResponse((response) =>
    isFollowup(response.request()),
  );
  await page.getByRole("button", { name: "Queue", exact: true }).tap();
  const touch = await touchResponse;
  expect(touch.request().postDataJSON()).toMatchObject({
    message: touchMessage,
    delivery: "queue",
    approval_mode: "auto",
  });
  const touchId = (await touch.json()).id;
  await expect(pending.getByText(touchMessage)).toBeVisible();
  const removedMessage = "Remove this queued follow-up";
  await delivery.selectOption("queue");
  await message.fill(removedMessage);
  await page.getByRole("button", { name: "Queue", exact: true }).tap();
  const removable = pending
    .getByRole("listitem")
    .filter({ hasText: removedMessage });
  await expect(removable).toBeVisible();
  await removable.getByRole("button", { name: "Remove", exact: true }).tap();
  await expect(removable).toHaveCount(0);
  const starts: string[] = [];
  page.on("request", (request) => {
    if (isStart(request)) {
      expect(request.postData()).toBeNull();
      starts.push(new URL(request.url()).pathname.split("/").at(-2)!);
    }
  });

  await expect(
    await page.request.post("/__browser_fixture/release-chat-reply"),
  ).toBeOK();
  const transcript = page.locator(".chat-transcript");
  await expect(
    transcript
      .getByRole("list", { name: "Steering messages" })
      .getByText(guide),
  ).toBeVisible();
  await expect(
    transcript.getByRole("img", { name: "Message attachment" }),
  ).toBeVisible();
  await expect(transcript.getByText(touchMessage)).toBeVisible();
  await expect(pending).toHaveCount(0);
  expect(starts).toEqual([keyboardId, touchId]);
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(390);
});

test("reattaching starts the next persisted queue item", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("sakura.language", "en"));
  await page.goto("/app/chat");
  const message = page.getByRole("textbox", { name: "Message", exact: true });
  await message.fill(hold);
  await page.getByRole("button", { name: "Send", exact: true }).click();
  await expect(
    page.getByRole("combobox", { name: "Follow-up delivery" }),
  ).toHaveValue("steer");
  await message.fill("Resume queued message on reattach");
  await message.press("Control+Enter");
  const pending = page.getByRole("list", { name: "Pending follow-ups" });
  await expect(
    pending.getByText("Resume queued message on reattach"),
  ).toBeVisible();
  const resumed = page.waitForRequest(isStart);
  await page.reload();
  await expect(
    await page.request.post("/__browser_fixture/release-chat-reply"),
  ).toBeOK();
  await resumed;
  await expect(
    page
      .locator(".chat-transcript")
      .getByText("Resume queued message on reattach"),
  ).toBeVisible();
  await expect(pending).toHaveCount(0);
});
