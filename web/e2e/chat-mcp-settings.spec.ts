import { expect, test } from "@playwright/test";

test("the owner can consent to scoped MCP reads, revoke during streaming, and retry a failed save", async ({
  page,
  request,
  baseURL,
}) => {
  const plugins = "/api/v1/webui/plugins";
  const conversations = "/api/v1/chat/conversations";
  const bootstrap = await request.get("/api/v1/webui/bootstrap");
  expect(bootstrap.ok()).toBeTruthy();
  const headers = { "X-CSRF-Token": (await bootstrap.json()).csrf };
  const current = await request.get(plugins);
  await expect(current).toBeOK();
  const original = await current.json();
  const save = await request.put(plugins, {
    headers,
    data: {
      profile: original.profile,
      plugins: {
        version: 1,
        mcp: {
          servers: [
            {
              id: "fixture",
              url: "https://example.test/mcp",
              tools: { read_summary: { read_only: true } },
            },
          ],
        },
        mcp_chat_grants: [
          {
            server_id: "fixture",
            user_id: 2,
            repository_id: "745",
            tool_names: ["read_summary"],
          },
        ],
      },
    },
  });
  await expect(save).toBeOK();

  try {
    await page.context().addCookies([
      { name: "test-role", value: "user", url: baseURL! },
    ]);
    await page.addInitScript(() => localStorage.setItem("sakura.language", "en"));
    const scoped = await page.request.post(conversations, {
      headers,
      data: { title: "Scoped MCP fixture", repository: "owner/browser-fixture" },
    });
    expect(scoped.ok()).toBeTruthy();
    const { id } = await scoped.json();
    const conversationPath = `${conversations}/${id}`;
    const responseForConsent = (enabled: boolean) =>
      page.waitForResponse(
        (response) =>
          new URL(response.url()).pathname === conversationPath &&
          response.request().method() === "PATCH" &&
          response.request().postDataJSON()?.mcp_reads_enabled === enabled,
      );

    await page.goto(`/app/chat?id=${id}`);
    const settings = page.getByRole("button", { name: "MCP access", exact: true });
    await settings.click();
    const panel = page.getByRole("region", { name: "MCP access" });
    const consent = panel.getByRole("checkbox", { name: "Allow read-only MCP tools" });
    await expect(consent).not.toBeChecked();
    const enabled = responseForConsent(true);
    await consent.click();
    expect((await enabled).ok()).toBeTruthy();
    await expect(consent).toBeChecked();
    await page.reload();
    await settings.click();
    await expect(consent).toBeChecked();

    await page.setViewportSize({ width: 390, height: 844 });
    await expect(consent).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
    await test.info().attach("MCP consent on mobile", {
      body: await panel.screenshot(),
      contentType: "image/png",
    });

    await page.getByRole("textbox", { name: "Message", exact: true })
      .fill("Hold this reply while I revoke MCP access");
    await page.getByRole("button", { name: "Send", exact: true }).click();
    await expect(page.getByText("The browser fixture", { exact: true })).toBeVisible();
    const stop = page.getByRole("button", { name: "Stop", exact: true });
    await expect(stop).toBeVisible();
    const revoked = responseForConsent(false);
    await consent.click();
    expect((await revoked).ok()).toBeTruthy();
    await expect(consent).not.toBeChecked();
    await expect(consent).toBeDisabled();
    await expect(stop).toBeVisible();
    await expect(await page.request.post("/__browser_fixture/release-chat-reply")).toBeOK();
    await expect(page.getByText("The browser fixture received your message.")).toBeVisible();
    await expect(consent).toBeEnabled();

    await page.route(`**${conversationPath}`, async (route) => {
      if (route.request().method() === "PATCH")
        await route.fulfill({ status: 503, json: { detail: "unavailable" } });
      else await route.continue();
    }, { times: 1 });
    await consent.click();
    await expect(panel.getByRole("alert")).toHaveText(
      "Could not update read-only MCP access. Try again.",
    );
    await expect(consent).not.toBeChecked();
    const retried = responseForConsent(true);
    await consent.click();
    expect((await retried).ok()).toBeTruthy();
    await expect(panel.getByRole("alert")).toHaveCount(0);
    await expect(consent).toBeChecked();

    await page.getByRole("textbox", { name: "Message", exact: true })
      .fill("Hold this reply while I revoke MCP access");
    await page.getByRole("button", { name: "Send", exact: true }).click();
    await expect(page.getByText("The browser fixture", { exact: true })).toBeVisible();
    await stop.click();
    await expect.poll(async () => {
      const response = await page.request.get(conversationPath);
      expect(response.ok()).toBeTruthy();
      const detail = await response.json();
      return { running: detail.running, status: detail.turns.at(-1).status };
    }).toEqual({ running: false, status: "cancelled" });

    await page.getByRole("button", { name: "Archive", exact: true }).click();
    await expect(page.getByRole("button", { name: "Unarchive", exact: true })).toBeVisible();
    await expect(settings).toHaveCount(0);
    await expect(panel).toHaveCount(0);

    const unbound = await page.request.post(conversations, {
      headers,
      data: { title: "Unbound MCP fixture" },
    });
    expect(unbound.ok()).toBeTruthy();
    await page.goto(`/app/chat?id=${(await unbound.json()).id}`);
    await expect(page.getByRole("heading", { name: "Unbound MCP fixture" })).toBeVisible();
    await expect(settings).toHaveCount(0);
  } finally {
    const restored = await request.put(plugins, {
      headers,
      data: { profile: original.profile, plugins: original.plugins },
    });
    expect(restored.ok()).toBeTruthy();
  }
});
