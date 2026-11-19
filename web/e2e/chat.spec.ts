import { expect, test } from "@playwright/test";

test("chat streams into durable history and supports conversation management", async ({
  page,
}) => {
  await page.addInitScript(() => localStorage.setItem("sakura.language", "en"));
  await page.goto("/app/chat");
  await expect(
    page.getByRole("heading", { name: "Chat", exact: true }),
  ).toBeVisible();
  await page
    .getByRole("textbox", { name: "Message", exact: true })
    .fill("Check my smoke message");
  await page.getByRole("button", { name: "Send", exact: true }).click();
  await expect(
    page.getByText("The browser fixture received your message."),
  ).toBeVisible();
  await expect(page).toHaveURL(/\?id=/);
  await page.reload();
  await expect(
    page.getByText("The browser fixture received your message."),
  ).toBeVisible();

  await page.getByRole("button", { name: "Rename", exact: true }).click();
  await page
    .getByRole("textbox", { name: "Conversation title" })
    .fill("Chat deployment smoke");
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "Chat deployment smoke" }),
  ).toBeVisible();
  await page
    .getByRole("searchbox", {
      name: "Search conversations, messages and tool calls",
    })
    .fill("browser fixture");
  await expect(
    page.getByRole("button", { name: "Chat deployment smoke" }),
  ).toBeVisible();

  await page.getByRole("button", { name: "Archive", exact: true }).click();
  await expect(
    page.getByRole("button", { name: "Unarchive", exact: true }),
  ).toBeVisible();
  await page.getByRole("checkbox", { name: "Archived" }).check();
  await expect(
    page.getByRole("button", { name: "Chat deployment smoke" }),
  ).toBeVisible();
  await page.setViewportSize({ width: 390, height: 844 });
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(390);
  await page.getByRole("button", { name: "Delete", exact: true }).click();
  await page.getByRole("button", { name: "Confirm", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "Start a conversation" }),
  ).toBeVisible();
  await page.getByRole("button", { name: "Conversation history" }).click();
  await expect(page.getByText("No matching conversations.")).toBeVisible();
});

test("history search opens a turn matched by its saved tool call", async ({
  page,
}) => {
  await page.addInitScript(() => localStorage.setItem("sakura.language", "en"));
  await page.goto("/app/chat");
  await page
    .getByRole("searchbox", {
      name: "Search conversations, messages and tool calls",
    })
    .fill("propose commit");
  const results = page.getByRole("navigation", { name: "Conversations" });
  await expect(results.getByRole("button")).toHaveCount(1);
  await results
    .getByRole("button", {
      name: "Commit review fixture owner/browser-fixture",
    })
    .click();
  const tools = page.getByRole("list", { name: "Tool calls" });
  await expect(
    tools.getByText("propose_commit", { exact: true }),
  ).toBeVisible();
  await expect(
    tools.getByText("Awaiting approval", { exact: true }),
  ).toBeVisible();
});
