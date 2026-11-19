import { expect, test } from "@playwright/test";
import type { components } from "../src/api/generated";

const catalog = "/api/v1/agent/runtime/catalog/codex_app_server";

test("runtime version controls require a trusted host factory and administrator", async ({
  page,
  context,
  baseURL,
}) => {
  await page.goto("/app/settings/agent#section-runtime");
  const section = page.getByRole("region", { name: "Agent 运行时" });
  await expect(section.getByText("此部署未提供可用的运行时制品。")).toHaveCount(
    3,
  );
  await expect(
    section.getByRole("button", { name: /登记|激活|停用|回滚/ }),
  ).toHaveCount(0);
  await context.addCookies([
    { name: "test-role", value: "user", url: baseURL! },
    { name: "test-runtime-host", value: "fixture", url: baseURL! },
  ]);
  await page.reload();
  await expect(section).toHaveCount(0);
  expect((await page.request.get(catalog)).status()).toBe(403);
});

test("manage verified runtime versions and refresh conflicts", async ({
  page,
  context,
  baseURL,
}, testInfo) => {
  await context.addCookies([
    { name: "test-runtime-host", value: "fixture", url: baseURL! },
  ]);
  await page.addInitScript(() => localStorage.setItem("sakura.language", "en"));
  await page.goto("/app/settings/agent#section-runtime");
  const section = page.getByRole("region", { name: "Codex App Server" });
  await expect(
    section.getByRole("button", { name: "Register 0.124.0" }),
  ).toBeVisible();
  await expect(section.getByText("0.126.0", { exact: true })).toHaveCount(0);
  const inventory = section.getByRole("list", { name: "Host-verified images" });
  await expect(inventory.getByText("0.170.0", { exact: true })).toBeVisible();
  await expect(inventory.getByText("Protocol handshake pending")).toBeVisible();
  await inventory.getByText("Image identity", { exact: true }).click();
  const opencode = page.getByRole("region", { name: "OpenCode" });
  const probe = opencode.getByRole("button", {
    name: "Check protocol handshake",
  });
  await probe.click();
  await expect(opencode.getByRole("status")).toHaveText(
    "Protocol handshake passed",
  );
  await expect(
    opencode.getByRole("button", { name: /Activate|Register/ }),
  ).toHaveCount(0);
  await expect(inventory.getByText("Local image ID")).toBeVisible();
  await expect(inventory.getByText("Manifest digest")).toHaveCount(0);
  await expect(section.getByRole("button", { name: /0\.170\.0/ })).toHaveCount(
    0,
  );
  await inventory.getByText("Image identity", { exact: true }).click();

  for (const version of ["0.124.0", "0.125.0"]) {
    await section.getByRole("button", { name: `Register ${version}` }).click();
    await expect(
      section.getByRole("button", { name: `Activate ${version}` }),
    ).toBeEnabled();
  }
  await section.getByRole("button", { name: "Activate 0.124.0" }).click();
  await expect(
    section.getByText("Selected version 0.124.0", { exact: true }),
  ).toBeVisible();

  const config = await (
    await page.request.get("/api/v1/config-center?category=agent")
  ).json();
  const before = (await (
    await page.request.get(catalog)
  ).json()) as components["schemas"]["CatalogView"];
  const second = before.items.find((item) => item.version === "0.125.0")!;
  const competing = await page.request.post(`${catalog}/selection`, {
    headers: { "X-CSRF-Token": config.csrf },
    data: {
      action: "activate",
      expected_revision: before.revision,
      artifact_id: second.id,
    },
  });
  expect(competing.ok()).toBeTruthy();
  await section.getByRole("button", { name: "Disable 0.125.0" }).click();
  await page
    .getByRole("dialog")
    .getByRole("button", { name: "Disable", exact: true })
    .click();
  await expect(section.getByRole("alert")).toHaveText(
    "The version state changed. Review the current catalog and try again.",
  );
  await expect(
    section.getByText("Selected version 0.125.0", { exact: true }),
  ).toBeVisible();

  await section.getByRole("button", { name: "Roll back to 0.124.0" }).click();
  await expect(
    section.getByText("Selected version 0.124.0", { exact: true }),
  ).toBeVisible();
  await section.getByRole("button", { name: "Disable 0.125.0" }).click();
  await page
    .getByRole("dialog")
    .getByRole("button", { name: "Disable", exact: true })
    .click();
  await expect(
    section.getByText("0.125.0 · jsonl · Disabled", { exact: true }),
  ).toBeVisible();
  await expect(
    section.getByRole("button", { name: "Roll back to 0.125.0" }),
  ).toHaveCount(0);

  await section.screenshot({
    path: testInfo.outputPath("catalog-desktop.png"),
  });
  await page.setViewportSize({ width: 390, height: 844 });
  await section.getByText("Artifact details", { exact: true }).first().click();
  await expect(section.locator("code:visible").first()).toBeVisible();
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBeTruthy();
  await section.screenshot({ path: testInfo.outputPath("catalog-mobile.png") });
});
