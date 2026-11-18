import { expect, test } from "@playwright/test";

test("admins can verify, publish, revise and revoke a general experience", async ({
  page,
}) => {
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
    .fill("Keep retry usage tied to the original attempt.");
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
    .fill("Preserve original retry usage when reconnecting.");
  await page.getByRole("button", { name: "Save candidate" }).click();
  await expect(
    page.getByText("Preserve original retry usage when reconnecting.").last(),
  ).toBeVisible();
  await expect(
    page
      .getByRole("navigation", { name: "Global experience entries" })
      .getByText("Needs verification", { exact: true }),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "Revoke experience", exact: true })
    .click();
  await page
    .getByRole("textbox", { name: "Audit reason" })
    .fill("Retired this practice.");
  await page
    .getByRole("button", { name: "Revoke experience", exact: true })
    .click();
  await expect(
    page
      .getByRole("navigation", { name: "Global experience entries" })
      .getByText("Revoked", { exact: true }),
  ).toBeVisible();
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
