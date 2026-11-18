import { expect, test } from "@playwright/test";

test("an administrator verifies a sourced memory and can audit its removal", async ({
  page,
}) => {
  await page.addInitScript(() =>
    window.localStorage.setItem("sakura.language", "en"),
  );
  await page.goto("/app/memory");
  await page.getByRole("combobox", { name: "Repository", exact: true }).selectOption("745");
  await page.getByLabel("Search contents").fill("archive");
  await page.getByRole("button", { name: /The test archive requires/ }).click();
  await expect(
    page.getByText(
      "The build failed because the package manifest was missing.",
    ),
  ).toBeVisible();
  const source = page.getByRole("link", { name: "owner/browser-fixture #42" });
  await expect(source).toHaveAttribute(
    "href",
    "https://github.com/owner/browser-fixture/pull/42",
  );
  await page
    .getByLabel("Memory content")
    .fill("Bundle the package manifest in the test archive.");
  await page.getByRole("button", { name: "Verify and use" }).click();
  await expect(page.getByRole("heading", { name: "Verified" })).toBeVisible();
  await page.reload();
  await expect(page.getByLabel("Memory content")).toHaveValue(
    "Bundle the package manifest in the test archive.",
  );
  await page.getByRole("button", { name: "Delete", exact: true }).click();
  await page.getByRole("button", { name: "Confirm", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Deleted" })).toBeVisible();
  await page.getByText("Revision history", { exact: true }).click();
  await expect(
    page.getByText("Bundle the package manifest in the test archive.", {
      exact: true,
    }),
  ).toBeVisible();
});
