import { expect, test } from '@playwright/test';

test('public sign-in keeps the original brand and reports a rejected MFA code', async ({ page }) => {
  await page.route('**/api/v1/webui/auth/state', route => route.fulfill({ json: { csrf: 'fixture-csrf', timezone: 'Asia/Shanghai', github_available: true, passkeys_available: true, authenticated: false, enrollment_required: false, mfa_pending: true, totp_enabled: true, username: 'alice' } }));
  await page.route('**/api/v1/webui/auth/mfa/totp', async route => {
    expect(route.request().postDataJSON()).toEqual({ code: '123456' });
    expect(route.request().headers()['x-csrf-token']).toBe('fixture-csrf');
    await route.fulfill({ status: 400, json: { success: false, data: null } });
  });
  await page.goto('/app/login');
  await expect(page.locator('.login-brand .sakura-brand-mark')).toHaveText('🌸');
  await expect(page.locator('link[rel="icon"]')).toHaveAttribute('href', /\/app\/assets\/favicon-[\w-]+\.svg$/);
  await page.getByLabel('验证码或恢复码').fill('123456');
  await page.getByRole('button', { name: '验证并登录' }).click();
  await expect(page.getByRole('alert')).toHaveText(/登录验证失败/);
  await expect(page.getByLabel('验证码或恢复码')).toHaveValue('');
  await expect(page.locator('.app-shell')).toHaveCount(0);
});

test('skills upload, disable and delete persist through the real local service', async ({ page }) => {
  await page.goto('/app/agent/skills');
  await page.getByRole('button', { name: '安装技能', exact: true }).click();
  const dialog = page.getByRole('dialog');
  await dialog.getByLabel('安装方式').selectOption('upload');
  await dialog.getByLabel('SKILL.md 或 ZIP 文件').setInputFiles({ name: 'SKILL.md', mimeType: 'text/markdown', buffer: Buffer.from('---\nname: Browser fixture\ndescription: For isolated browser testing\n---\n# Browser fixture\nCheck fixture data.\n') });
  await dialog.getByRole('button', { name: '安装', exact: true }).click();
  const row = page.locator('article').filter({ has: page.getByRole('heading', { name: 'Browser fixture', exact: true }) });
  await expect(row).toBeVisible();
  await row.getByText('审查授权', { exact: true }).click();
  await expect(row.getByText('只有已安装的单文件只读技能可以获得审查授权。')).toBeVisible();
  await expect(row.getByLabel('GitHub 仓库 ID')).toHaveCount(0);
  await row.getByRole('button', { name: '停用 Browser fixture', exact: true }).click();
  await expect(row.getByText('已停用', { exact: true })).toBeVisible();
  await page.reload();
  await expect(row.getByText('已停用', { exact: true })).toBeVisible();
  await row.getByRole('button', { name: '删除 Browser fixture', exact: true }).click();
  await page.getByRole('dialog').getByRole('button', { name: '确认', exact: true }).click();
  await expect(row).toHaveCount(0);
});

test('review skill access grants and revokes specific workflows through the real API', async ({ page }) => {
  await page.goto('/app/agent/skills');
  await page.getByRole('button', { name: '安装技能', exact: true }).click();
  const install = page.getByRole('dialog');
  await install.getByLabel('安装方式').selectOption('upload');
  await install.getByLabel('SKILL.md 或 ZIP 文件').setInputFiles({
    name: 'SKILL.md',
    mimeType: 'text/markdown',
    buffer: Buffer.from('---\nname: Browser review guidance\nallowed_tools: []\n---\nInspect the fixture.'),
  });
  await install.getByRole('button', { name: '安装', exact: true }).click();
  const row = page.locator('article').filter({ has: page.getByRole('heading', { name: 'Browser review guidance', exact: true }) });
  await row.getByText('审查授权', { exact: true }).click();
  await expect(row.getByText('还没有审查授权。')).toBeVisible();
  await row.getByLabel('GitHub 仓库 ID').fill('42');
  await row.getByLabel('PR 审查', { exact: true }).check();
  await row.getByLabel('Issue 分析', { exact: true }).check();
  const write = page.waitForResponse((response) => response.url().endsWith('/review-access') && response.request().method() === 'PUT');
  await row.getByRole('button', { name: '添加授权', exact: true }).click();
  const response = await write;
  expect(response.status()).toBe(200);
  expect(response.request().headers()['x-csrf-token']).toBeTruthy();
  await expect(row.getByRole('status')).toHaveText('授权已添加。');
  await page.reload();
  await row.getByText('审查授权', { exact: true }).click();
  const grants = row.getByRole('list', { name: '已保存的审查授权' });
  await expect(grants.getByRole('listitem')).toHaveCount(2);
  await grants.getByRole('button', { name: '撤销仓库 42 的 PR 审查 授权' }).click();
  await expect(row.getByRole('status')).toHaveText('授权已撤销。');
  await expect(grants.getByRole('listitem')).toHaveCount(1);
  await expect(grants).toContainText('仓库 42 · Issue 分析');
  await page.evaluate(() => localStorage.setItem('sakura.language', 'en'));
  await page.reload();
  await row.getByText('Review access', { exact: true }).click();
  const englishGrants = row.getByRole('list', { name: 'Saved review grants' });
  await expect(englishGrants.getByRole('listitem')).toHaveCount(1);
  await expect(englishGrants).toContainText('Repository 42 · Issue analysis');
});

test('scan reports preserve a zero score and queue retry changes the real record', async ({ page }) => {
  await page.goto('/app/scans');
  await expect(page.locator('.scan-stats')).toContainText('平均健康评分 0');
  await page.getByRole('link', { name: 'owner/browser-fixture', exact: true }).click();
  await expect(page.getByText('Fixture finding', { exact: true })).toBeVisible();
  await page.getByRole('combobox', { name: '严重程度' }).selectOption('critical');
  await expect(page.getByRole('heading', { name: '暂无符合筛选条件的发现' })).toBeVisible();
  await page.goto('/app/queue');
  const row = page.getByRole('row').filter({ hasText: 'owner/browser-fixture #42' });
  await row.getByRole('button', { name: '重试', exact: true }).click();
  await page.getByRole('dialog').getByRole('button', { name: '确认', exact: true }).click();
  await expect(row.getByText('等待中', { exact: true })).toBeVisible();
  await page.reload();
  await expect(row.getByText('等待中', { exact: true })).toBeVisible();
});

test('virtual passkey registration and sign-in use real browser assertions', async ({ page, context, baseURL }) => {
  const origin = new URL(baseURL!);
  origin.hostname = 'localhost';
  const cdp = await context.newCDPSession(page);
  await cdp.send('WebAuthn.enable');
  const { authenticatorId } = await cdp.send('WebAuthn.addVirtualAuthenticator', { options: { protocol: 'ctap2', transport: 'internal', hasResidentKey: true, hasUserVerification: true, isUserVerified: true, automaticPresenceSimulation: true } });
  try {
    await page.goto(new URL('/app/settings/personal?tab=security', origin).href);
    await page.getByLabel('设备名称', { exact: true }).fill('Browser test passkey');
    await page.getByRole('button', { name: '添加通行密钥', exact: true }).click();
    await expect(page.getByRole('heading', { name: 'Browser test passkey', exact: true })).toBeVisible();
    await context.clearCookies();
    await page.goto(new URL('/app/login', origin).href);
    await expect(page.getByRole('heading', { name: /登录你的.*工作空间/ })).toBeVisible();
    const response = page.waitForResponse(value => value.url().endsWith('/api/v1/webui/auth/passkeys/verify'));
    await page.getByRole('button', { name: '使用通行密钥', exact: true }).click();
    expect((await response).ok()).toBeTruthy();
    await expect(page).toHaveURL(new URL('/app/', origin).href);
    const state = await page.evaluate(async () => (await fetch('/api/v1/webui/auth/state')).json());
    expect(state.authenticated).toBe(true);
  } finally {
    await cdp.send('WebAuthn.removeVirtualAuthenticator', { authenticatorId });
    await cdp.detach();
  }
});
