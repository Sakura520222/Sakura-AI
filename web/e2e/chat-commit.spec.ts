import { expect, test } from "@playwright/test";

test("review the exact branch and files before approving a commit", async ({
  page,
}) => {
  await page.addInitScript(() => localStorage.setItem("sakura.language", "en"));
  await page.goto("/app/chat?id=b25efb6a-d31e-4cdf-93fa-daad5c823249");
  const proposal = page
    .locator("section.chat-approval")
    .filter({ hasText: "Commit file changes" });
  await expect(
    proposal.getByText("Awaiting approval", { exact: false }),
  ).toBeVisible();
  await expect(
    proposal.getByText("Update documentation", { exact: true }),
  ).toBeVisible();
  await expect(
    proposal.getByText("feature/docs", { exact: true }),
  ).toBeVisible();
  await expect(
    proposal.getByText("a".repeat(40), { exact: true }),
  ).toBeVisible();
  await expect(
    proposal.getByText("docs/obsolete.txt", { exact: true }),
  ).toBeVisible();
  await proposal.getByText("Write file", { exact: false }).click();
  await expect(
    proposal.getByText("Review the generated manifest.", { exact: false }),
  ).toBeVisible();
  await proposal
    .getByRole("button", { name: "Approve action", exact: true })
    .click();
  await expect(
    page
      .getByRole("dialog")
      .getByText(
        "Commit the listed changes to feature/docs in owner/browser-fixture.",
      ),
  ).toBeVisible();
  await expect(
    proposal.getByRole("link", { name: "View result on GitHub" }),
  ).toHaveCount(0);
  await page.getByRole("button", { name: "Confirm", exact: true }).click();
  await expect(
    proposal.getByRole("link", { name: "View result on GitHub" }),
  ).toHaveAttribute(
    "href",
    `https://github.com/owner/browser-fixture/commit/${"b".repeat(40)}`,
  );
  await page.reload();
  await expect(
    proposal.getByRole("button", { name: "Approve action", exact: true }),
  ).toHaveCount(0);
  await expect(
    proposal.getByRole("link", { name: "View result on GitHub" }),
  ).toBeVisible();
});
