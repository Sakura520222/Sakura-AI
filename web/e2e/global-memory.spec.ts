import { randomUUID } from "node:crypto";
import { expect, test } from "@playwright/test";

test("admins can verify, publish, revise and revoke a general experience", async ({
  page,
}) => {
  const run = randomUUID().slice(0, 8);
  const source = `Keep retry usage tied to the original attempt. ${run}`;
  const revised = `Preserve original retry usage when reconnecting. ${run}`;
  await page.addInitScript(() => localStorage.setItem("sakura.language", "en"));
  await page.goto("/app/memory");
  await page
    .getByRole("link", { name: "Global experience", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: "Global experience", exact: true }),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "Add experience", exact: true })
    .click();
  await page
    .getByRole("textbox", { name: "General experience text" })
    .fill(source);
  await page
    .getByRole("textbox", { name: "Retrieval keywords (comma separated)" })
    .fill("retry, usage");
  await page
    .getByRole("checkbox", {
      name: "I confirm this source is general text authorized for sharing across projects.",
    })
    .check();
  await page.getByRole("button", { name: "Save candidate" }).click();
  await expect(
    page.getByRole("heading", { name: "Attested source" }),
  ).toBeVisible();
  await page.getByRole("button", { name: "Verify and publish" }).click();
  await page
    .getByRole("textbox", { name: "Audit reason" })
    .fill("Reviewed for general use.");
  await page
    .getByRole("combobox", { name: "Evidence confidence" })
    .selectOption("high");
  await page
    .getByRole("checkbox", {
      name: "I reviewed the evidence and confirm that this version can be shared across projects.",
    })
    .check();
  await page.getByRole("button", { name: "Verify and publish" }).click();
  await expect(
    page.getByText("Confidence: Well supported", { exact: false }),
  ).toBeVisible();
  await page.getByRole("button", { name: "Edit note", exact: true }).click();
  await page
    .getByRole("textbox", { name: "General experience text" })
    .fill(revised);
  await page.getByRole("button", { name: "Save candidate" }).click();
  await expect(page.locator(".memory-editor > .memory-evidence")).toHaveText(revised);
  const entry = page
    .getByRole("navigation", { name: "Global experience entries" })
    .getByRole("button")
    .filter({ hasText: revised });
  await expect(entry).toContainText("Needs verification");
  await page
    .getByRole("button", { name: "Revoke experience", exact: true })
    .click();
  await page
    .getByRole("textbox", { name: "Audit reason" })
    .fill("Retired this practice.");
  await page
    .getByRole("button", { name: "Revoke experience", exact: true })
    .click();
  await expect(entry).toContainText("Revoked");
  await page.getByText("Revision history", { exact: true }).click();
  await expect(
    page.getByText("Retired this practice.", { exact: true }),
  ).toBeVisible();
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(
    page.getByRole("button", { name: "Open navigation", exact: true }),
  ).toBeVisible();
  await expect
    .poll(async () => {
      const box = await page
        .getByRole("complementary", { name: "Main navigation" })
        .boundingBox();
      return box ? box.x + box.width : 0;
    })
    .toBeLessThanOrEqual(1);
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(390);
});

test("merge two global practices while retaining the existing publication and both histories", async ({
  page,
}) => {
  await page.addInitScript(() => localStorage.setItem("sakura.language", "en"));
  await page.goto("/app/memory?scope=global");
  const run = randomUUID().slice(0, 8);
  const kept = `Expire stale cache entries before reuse. ${run}`;
  const retired = `Use stale cache entries until the next release. ${run}`;
  const entries = page.getByRole("navigation", {
    name: "Global experience entries",
  });

  async function publish(content: string) {
    await page
      .getByRole("button", { name: "Add experience", exact: true })
      .click();
    await page
      .getByRole("textbox", { name: "General experience text" })
      .fill(content);
    await page
      .getByRole("textbox", { name: "Retrieval keywords (comma separated)" })
      .fill("cache");
    await page
      .getByRole("checkbox", {
        name: "I confirm this source is general text authorized for sharing across projects.",
      })
      .check();
    await page
      .getByRole("button", { name: "Save candidate", exact: true })
      .click();
    await page
      .getByRole("button", { name: "Verify and publish", exact: true })
      .click();
    await page
      .getByRole("textbox", { name: "Audit reason" })
      .fill("Reviewed the default cache practice.");
    await page
      .getByRole("combobox", { name: "Evidence confidence" })
      .selectOption("high");
    await page
      .getByRole("checkbox", {
        name: "I reviewed the evidence and confirm that this version can be shared across projects.",
      })
      .check();
    await page
      .getByRole("button", { name: "Verify and publish", exact: true })
      .click();
    await expect(
      entries.getByRole("button").filter({ hasText: content }),
    ).toContainText("Published");
  }

  await publish(kept);
  await publish(retired);
  await entries.getByRole("button").filter({ hasText: kept }).click();
  await page
    .getByRole("button", { name: "Merge conflicting experience", exact: true })
    .click();
  const panel = page.getByRole("region", {
    name: "Merge conflicting experience",
  });
  await panel
    .getByRole("searchbox", { name: "Find the experience to revoke" })
    .fill("until the next release");
  await panel
    .getByRole("navigation", { name: "Merge candidates" })
    .getByRole("button")
    .filter({ hasText: retired })
    .click();
  await expect(
    panel.getByRole("heading", { name: "Retained entry" }),
  ).toBeVisible();
  await expect(
    panel.getByRole("heading", { name: "Experience to revoke" }),
  ).toBeVisible();
  await page.setViewportSize({ width: 390, height: 844 });
  await expect
    .poll(() => page.evaluate(() => document.documentElement.scrollWidth))
    .toBeLessThanOrEqual(390);
  await panel
    .getByRole("textbox", { name: "Merge reason" })
    .fill("The current practice requires expiring stale entries.");
  await panel
    .getByRole("button", { name: "Merge entries", exact: true })
    .click();
  await expect(
    page
      .getByRole("dialog")
      .getByText("Keep this experience and revoke the other?", { exact: true }),
  ).toBeVisible();
  await page.getByRole("button", { name: "Confirm", exact: true }).click();
  await expect(
    entries.getByRole("button").filter({ hasText: retired }),
  ).toContainText("Revoked");
  await expect(
    entries.getByRole("button").filter({ hasText: kept }),
  ).toContainText("Published");
  await page.getByText("Revision history", { exact: true }).click();
  await expect(
    page.getByText("The current practice requires expiring stale entries.", {
      exact: true,
    }),
  ).toBeVisible();
  await page.getByRole("link", { name: /Experience #\d+, version 3/ }).click();
  await expect(
    page.locator(".memory-editor > .memory-evidence"),
  ).toHaveText(retired);
  await page.getByText("Revision history", { exact: true }).click();
  await expect(
    page.getByRole("link", { name: /Experience #\d+, version 3/ }),
  ).toBeVisible();
});
