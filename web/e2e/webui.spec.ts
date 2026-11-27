import { expect, test } from '@playwright/test';

const communityStyles = /\/app\/assets\/CommunityPage-[^/]+\.css$/;
const communityApi = /\/api\/v1\/community(?:\?.*)?$/;
const emptyCommunity = {
  feature_enabled: true, auto_star_enabled: false, is_admin: false, is_super_admin: false,
  member: null, credential_status: 'unauthorized', daily_star_used: 0, daily_star_limit: 0,
  available_repos: [], displayed_repos: [], public_repos: [], admin_members: null,
  admin_member_page: null, admin_repository_page: null,
};

test('a failed page asset keeps navigation and allows retry', async ({ page }) => {
  await page.route(communityStyles, route => route.abort());
  await page.route(communityApi, route => route.fulfill({ json: emptyCommunity }));
  await page.goto('/app/');

  const navigation = page.locator('.primary-nav');
  const community = navigation.getByRole('link', { name: 'Star 互助' });
  const revisionCheck = page.waitForResponse(response => response.url().endsWith('/app/login'));
  await community.click();
  expect((await revisionCheck).ok()).toBeTruthy();
  const error = page.getByRole('alert').filter({ hasText: '暂时无法加载' });
  await expect(error).toBeVisible();
  await expect(navigation).toBeVisible();

  await navigation.getByRole('link', { name: '代码审查' }).click();
  await expect(page.getByRole('heading', { name: 'Pull Request 审查' })).toBeVisible();
  await community.click();
  await page.unroute(communityStyles);
  await error.getByRole('button', { name: '重试' }).click();
  await expect(page.getByRole('heading', { name: '仓库互助', exact: true })).toBeVisible();
});

test('an outdated tab reloads the selected route with the new entry', async ({ page }) => {
  const shell = await (await page.request.get('/app/login')).text();
  const entry = shell.match(/\/app\/assets\/index-[\w-]+\.js/)?.[0];
  if (!entry) throw new Error('The current WebUI entry is missing');
  const nextEntry = '/app/assets/index-next-deployment.js';
  const nextShell = shell.replace(entry, nextEntry);
  await page.route(communityApi, route => route.fulfill({ json: emptyCommunity }));
  await page.route(communityStyles, route => route.fulfill({ status: 404 }), { times: 1 });
  await page.route('**/app/login', route => route.fulfill({ contentType: 'text/html', body: nextShell }));
  await page.route('**/app/community', route => route.fulfill({ contentType: 'text/html', body: nextShell }));
  await page.route('**' + nextEntry, async route => route.fulfill({ response: await page.request.get(entry) }));
  await page.goto('/app/');

  const documentReload = page.waitForRequest(request => request.isNavigationRequest() && request.url().endsWith('/app/community'));
  await page.locator('.primary-nav').getByRole('link', { name: 'Star 互助' }).click();
  await documentReload;
  await expect(page.locator('script[type="module"][src="' + nextEntry + '"]')).toHaveCount(1);
  await expect(page.getByRole('heading', { name: '仓库互助', exact: true })).toBeVisible();
  await page.locator('.primary-nav').getByRole('link', { name: '代码审查' }).click();
  await expect(page.getByRole('heading', { name: 'Pull Request 审查' })).toBeVisible();
});

test('settings persist through the real API, guard dirty navigation, and reset', async ({ page }) => {
  await page.goto('/app/settings/review');
  const row = page.locator('[id="setting-global/service_execution_lease_seconds"]');
  const input = row.getByRole('spinbutton');
  await expect(input).toBeVisible();
  await input.fill('70');
  await page.getByRole('link', { name: '概览', exact: true }).click();
  await expect(page.getByRole('dialog')).toBeVisible();
  await page.getByRole('dialog').getByRole('button', { name: '取消', exact: true }).click();
  await expect(input).toHaveValue('70');
  const saved = page.waitForResponse(response => response.url().endsWith('/api/v1/config-center') && response.request().method() === 'PATCH');
  await row.getByRole('button', { name: '保存', exact: true }).click();
  expect((await saved).ok()).toBeTruthy();
  await page.reload();
  await expect(input).toHaveValue('70');
  await row.getByText('详情', { exact: true }).click();
  await row.getByRole('button', { name: /恢复默认|重置/ }).click();
  const dialog = page.getByRole('dialog');
  await expect(dialog).toBeVisible();
  await dialog.getByRole('button').last().click();
  await expect(input).toHaveValue('300');
});

test('conflict keeps the local draft and offers an explicit reload', async ({ page }) => {
  await page.goto('/app/settings/review');
  const row = page.locator('[id="setting-global/service_execution_lease_seconds"]');
  await row.getByRole('spinbutton').fill('80');
  await page.route('**/api/v1/config-center', async route => {
    if (route.request().method() === 'PATCH') await route.fulfill({ status: 409, json: { error: { code: 'conflict', field: 'global/service_execution_lease_seconds', detail: null } } });
    else await route.continue();
  });
  await row.getByRole('button', { name: '保存', exact: true }).click();
  await expect(row.getByRole('alert')).toBeVisible();
  await expect(row.getByRole('spinbutton')).toHaveValue('80');
  await expect(row.getByRole('button', { name: '采用服务端值' })).toBeVisible();
});

test('cross-category search and deep links locate a setting', async ({ page }) => {
  await page.goto('/app/settings/personal');
  await page.getByRole('textbox', { name: '搜索所有设置' }).fill('service_execution_lease_seconds');
  await page.locator('.settings-search-result').first().click();
  await expect(page).toHaveURL(/settings\/review#global%2Fservice_execution_lease_seconds/);
  await expect(page.locator('[id="setting-global/service_execution_lease_seconds"]')).toBeVisible();
});

test('Agent runtime diagnostics show the installed runtime and can recheck it', async ({ page }) => {
  await page.goto('/app/settings/agent#section-runtime');
  const section = page.getByRole('region', { name: 'Agent 运行时' });
  const button = section.getByRole('button', { name: '重新检查' });
  await expect(button).toBeEnabled();
  const check = page.waitForResponse(response => response.url().endsWith('/api/v1/agent/runtime'));
  await button.click();
  const result = await check;
  expect(result.ok()).toBeTruthy();
  const runtime = await result.json();
  if (runtime.state === 'ready') {
    await expect(section.locator('header').getByRole('status')).toHaveText('Pi（默认） · 已就绪');
    await expect(section.getByText(`版本 ${runtime.version} · 协议 ${runtime.protocol}`)).toBeVisible();
  } else {
    await expect(section.getByText(`需要版本 ${runtime.expected_version}`)).toBeVisible();
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(button).toBeVisible();
});

test('ordinary users cannot see administrator navigation or settings', async ({ context, page, baseURL }) => {
  await context.addCookies([{ name: 'test-role', value: 'user', url: baseURL! }]);
  await page.goto('/app/settings/personal');
  await expect(page.getByRole('heading', { name: '设置', exact: true })).toBeVisible();
  await expect(page.locator('.primary-nav').getByRole('link', { name: '仓库', exact: true })).toHaveCount(0);
  await expect(page.locator('.settings-sidebar').getByText('AI 与模型', { exact: true })).toHaveCount(0);
  await page.goto('/app/settings/ai');
  await expect(page.getByRole('heading', { name: '此设置不可用', exact: true })).toBeVisible();
});

test('dark mode, command search, and narrow navigation remain usable', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.goto('/app/settings/review');
  await expect(page.getByRole('heading', { name: '设置', exact: true })).toBeVisible();
  await expect(page.locator('[id="setting-global/service_execution_lease_seconds"]').getByRole('spinbutton')).toBeVisible();
  await page.screenshot({ path: 'artifacts/settings-desktop.png' });
  await page.locator('.user-trigger').click();
  await page.getByRole('menuitem', { name: '深色', exact: true }).click();
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark');
  await page.screenshot({ path: 'artifacts/settings-dark.png' });
  await page.keyboard.press('Control+k');
  await expect(page.getByRole('dialog', { name: '快速查找' })).toBeVisible();
  await page.keyboard.press('Escape');
  await page.setViewportSize({ width: 390, height: 844 });
  await page.getByRole('button', { name: '打开导航' }).click();
  await expect(page.locator('.sidebar')).toHaveClass(/open/);
  // Click the visible part of the backdrop, outside the open navigation drawer.
  await page.getByRole('button', { name: '关闭导航', exact: true }).click({ position: { x: 380, y: 20 } });
  await expect.poll(async () => page.locator('.sidebar').evaluate(element => element.getBoundingClientRect().right)).toBeLessThanOrEqual(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBeTruthy();
  await page.screenshot({ path: 'artifacts/settings-mobile.png' });
});

test('expired session exposes login without retaining private workspace data', async ({ page }) => {
  await page.route('**/api/v1/webui/bootstrap', route => route.fulfill({ status: 401, json: { detail: 'Not authenticated' } }));
  await page.goto('/app/settings/review');
  await expect(page.getByRole('link', { name: '登录 / Sign in' })).toBeVisible();
  await expect(page.locator('.app-shell')).toHaveCount(0);
});
