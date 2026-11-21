import { expect, test } from "@playwright/test";

const fixtureConversation = "b25efb6a-d31e-4cdf-93fa-daad5c823249";

test("review the exact branch and files before approving a commit", async ({
  page,
}) => {
  await page.addInitScript(() => localStorage.setItem("sakura.language", "en"));
  await page.goto(`/app/chat?id=${fixtureConversation}`);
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

test("AI-reviewed actions offer manual approval only for a flagged action", async ({
  page,
}) => {
  await page.addInitScript(() => localStorage.setItem("sakura.language", "en"));
  const repository = "owner/browser-fixture";
  const branchUrl = `https://github.com/${repository}/tree/feature/direct-result`;
  const receipts = [
    {
      name: "propose_create_branch",
      heading: "Create branch",
      status: "completed",
      label: "Completed",
      arguments: { branch: "feature/direct-result" },
      result: { url: branchUrl },
    },
    {
      name: "propose_create_pull_request",
      heading: "Create pull request",
      status: "executing",
      label: "Submitted, awaiting result",
      arguments: { head: "feature/direct-result", base: "main", draft: true },
      result: null,
    },
    {
      name: "propose_update_issue",
      heading: "Update issue",
      status: "unknown",
      label: "Outcome requires verification",
      arguments: { number: 3, title: "Fixture update" },
      result: { error: "chat_action_outcome_unknown" },
    },
    {
      name: "propose_create_issue",
      heading: "Create issue",
      status: "failed",
      label: "Failed",
      arguments: { title: "Fixture issue" },
      result: { error: "chat_action_review_unavailable" },
    },
    {
      name: "propose_cloud_task",
      heading: "Submit cloud task",
      status: "pending",
      label: "Awaiting approval",
      arguments: { goal: "Run the release workflow" },
      result: { approval_reason: "shared_impact" },
    },
  ];
  await page.route(
    (url) =>
      url.pathname === `/api/v1/chat/conversations/${fixtureConversation}`,
    async (route) => {
      const response = await route.fetch();
      const history = await response.json();
      const turn = history.turns[0];
      await route.fulfill({
        response,
        json: {
          ...history,
          turns: [
            {
              ...turn,
              message: "Run the authorized repository actions.",
              answer: "The action receipts are available.",
              tool_events: receipts.map(({ name, status }) => ({
                name,
                status: status === "pending" ? "approval_required" : status,
              })),
            },
          ],
          actions: receipts.map(
            ({ name, status, arguments: args, result }, index) => ({
              id: `receipt-${index}`,
              turn_id: turn.id,
              name,
              repository,
              arguments: args,
              status,
              result,
            }),
          ),
        },
      });
    },
  );
  await page.goto(`/app/chat?id=${fixtureConversation}`);
  const approval = page.getByRole("combobox", {
    name: "Approval",
    exact: true,
  });
  await approval.selectOption("auto");

  const tools = page.getByRole("list", { name: "Tool calls" });
  for (const receipt of receipts) {
    const action = page.locator("section.chat-approval").filter({
      has: page.getByRole("heading", { name: receipt.heading, exact: true }),
    });
    await expect(
      action.getByText(receipt.label, { exact: false }),
    ).toBeVisible();
    const pending = receipt.status === "pending";
    await expect(
      action.getByText(pending ? "View proposed changes" : "View action details"),
    ).toBeVisible();
    await expect(
      action.getByRole("button", { name: "Approve action" }),
    ).toHaveCount(pending ? 1 : 0);
    await expect(
      action.getByRole("button", { name: "Decline", exact: true }),
    ).toHaveCount(pending ? 1 : 0);
    await expect(
      tools
        .getByRole("listitem")
        .filter({ hasText: receipt.name })
        .getByText(receipt.label, { exact: true }),
    ).toBeVisible();
  }
  await expect(page.getByText("View proposed changes")).toHaveCount(1);
  await expect(
    page.getByText("AI flagged a possible impact on other people or consequential automation."),
  ).toBeVisible();
  await expect(
    page.getByText("AI review could not be completed. Submit the action again to retry."),
  ).toBeVisible();
  await expect(
    page.getByRole("link", { name: "View result on GitHub" }),
  ).toHaveAttribute("href", branchUrl);
});
