import { expect, test } from "@playwright/test";

test("chat memory can be captured, verified, corrected and removed", async ({
  page,
}) => {
  await page.addInitScript(() => localStorage.setItem("sakura.language", "en"));
  await page.goto("/app/chat");
  const source = "For YAML examples use two spaces.";
  await page
    .getByRole("textbox", { name: "Message", exact: true })
    .fill(source);
  await page.getByRole("button", { name: "Send", exact: true }).click();
  await expect(
    page.getByText("The browser fixture received your message."),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "Remember message", exact: true })
    .click();
  const quote = page.getByRole("textbox", { name: "Message excerpt" });
  await expect(quote).toHaveValue(source);
  await quote.fill("YAML examples use two spaces");
  await page
    .getByRole("button", { name: "Save candidate", exact: true })
    .click();

  const memories = page.getByRole("region", { name: "My memories" });
  await expect(memories.getByText("Candidate", { exact: true })).toBeVisible();
  await memories.getByRole("button", { name: "Review candidate" }).click();
  await memories
    .getByRole("textbox", { name: "Memory content" })
    .fill("Indent YAML examples with two spaces.");
  await memories.getByRole("button", { name: "Verify and use" }).click();
  await expect(memories.getByText("Verified", { exact: true })).toBeVisible();
  const suggestions = memories.getByRole("checkbox", {
    name: "Suggest memories automatically for this conversation",
  });
  await expect(suggestions).not.toBeChecked();
  await suggestions.check();
  await expect(
    memories.getByRole("button", { name: "Refresh suggestions" }),
  ).toBeVisible();
  await page.reload();
  await page.getByRole("button", { name: "Memories", exact: true }).click();
  await expect(suggestions).toBeChecked();
  await suggestions.uncheck();
  await expect(
    memories.getByRole("button", { name: "Refresh suggestions" }),
  ).toHaveCount(0);
  await memories
    .getByRole("searchbox", { name: "Search memories" })
    .fill("Indent YAML");
  await expect(
    memories.getByText("Indent YAML examples with two spaces."),
  ).toBeVisible();

  await page.setViewportSize({ width: 390, height: 844 });
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(390);
  await memories.getByRole("button", { name: "Edit memory" }).click();
  await memories.getByText("Revision history", { exact: true }).click();
  await expect(memories.getByText(/#1 · Candidate/)).toBeVisible();
  await memories
    .getByRole("textbox", { name: "Memory content" })
    .fill("Indent YAML examples with four spaces.");
  await memories.getByRole("button", { name: "Verify and use" }).click();
  await expect(
    memories.getByText("Indent YAML examples with four spaces."),
  ).toBeVisible();
  await memories.getByRole("button", { name: "Delete memory" }).click();
  await page.getByRole("button", { name: "Confirm", exact: true }).click();
  await expect(memories.getByText("No matching memories.")).toBeVisible();
  await expect(
    page.getByRole("article").getByText(source, { exact: true }),
  ).toBeVisible();
});

test("replace a conflicting private memory and retain its revision history", async ({
  page,
}) => {
  await page.addInitScript(() => localStorage.setItem("sakura.language", "en"));
  await page.goto("/app/chat");
  const keep = "Use four spaces for the sample.";
  const remove = "Use two spaces for the sample.";
  const memories = page.getByRole("region", { name: "My memories" });

  async function remember(text: string) {
    await page
      .getByRole("textbox", { name: "Message", exact: true })
      .fill(text);
    await page.getByRole("button", { name: "Send", exact: true }).click();
    const turn = page.getByRole("article").filter({ hasText: text });
    await turn
      .getByRole("button", { name: "Remember message", exact: true })
      .click();
    await page
      .getByRole("button", { name: "Save candidate", exact: true })
      .click();
    await expect(
      memories.getByRole("paragraph").filter({ hasText: text }),
    ).toBeVisible();
  }

  await remember(keep);
  await remember(remove);
  const keepItem = memories.getByRole("listitem").filter({
    has: page.getByRole("paragraph").filter({ hasText: keep }),
  });
  await keepItem
    .getByRole("button", { name: "Merge conflicting memories", exact: true })
    .click();
  const merge = page.getByRole("region", {
    name: "Merge conflicting memories",
  });
  await merge
    .getByRole("searchbox", { name: "Find the memory to replace" })
    .fill("two spaces");
  await merge
    .getByRole("button", { name: "Compare this memory", exact: true })
    .click();
  await expect(
    merge.getByRole("heading", { name: "Memory to keep" }),
  ).toBeVisible();
  await expect(
    merge.getByRole("heading", { name: "Memory to remove" }),
  ).toBeVisible();
  await merge
    .getByRole("button", { name: "Merge memories", exact: true })
    .click();
  await expect(
    page
      .getByRole("dialog")
      .getByRole("heading", { name: "Keep this memory and remove the other?" }),
  ).toBeVisible();
  await page.getByRole("button", { name: "Confirm", exact: true }).click();
  await expect(memories.getByText(remove, { exact: true })).toHaveCount(0);
  await expect(keepItem.getByText("Candidate", { exact: true })).toBeVisible();
  await keepItem
    .getByRole("button", { name: "Review candidate", exact: true })
    .click();
  await memories.getByText("Revision history", { exact: true }).click();
  await expect(
    memories.getByText(/Replaced memory #\d+, version 2/),
  ).toBeVisible();
});
