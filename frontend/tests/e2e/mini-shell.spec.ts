import { expect, test } from '@playwright/test';

test('direct Mini App navigation cannot use unsigned Telegram data', async ({ page }) => {
  await page.route('https://telegram.org/js/telegram-web-app.js', route => route.fulfill({
    contentType: 'application/javascript',
    body: `window.Telegram = { WebApp: { initData: '', initDataUnsafe: { user: { id: 700001, first_name: 'Synthetic unsigned' } }, ready() {} } };`,
  }));
  const ownerRequests: string[] = [];
  page.on('request', request => {
    if (new URL(request.url()).pathname.startsWith('/schedule/api/owner/')) ownerRequests.push(request.url());
  });
  const response = await page.goto('/schedule/mini/');
  expect(response?.headers()['cache-control']).toBe('no-store');
  expect(response?.headers()['content-security-policy']).toContain('frame-ancestors https://web.telegram.org');
  await expect(page.getByRole('status')).toContainText('Open this Mini App from the owner Telegram chat.');
  expect(ownerRequests).toEqual([]);
  await expect(page.locator('body')).not.toContainText('Synthetic unsigned');
  const direct = await page.request.get('/schedule/api/owner/calendar');
  expect(direct.status()).toBe(401);
  expect(direct.headers()['cache-control']).toBe('no-store');
});

test('owner connects one Dropbox PDF without putting authorization code in a URL', async ({ page }) => {
  const authURL = 'https://www.dropbox.com/oauth2/authorize?client_id=syntheticclient';
  let link: Record<string, string> = { status: 'disconnected' };
  await page.route('https://telegram.org/js/telegram-web-app.js', route => route.fulfill({
    contentType: 'application/javascript',
    body: `window.Telegram = { WebApp: { initData: 'synthetic-signed-data', ready() {}, openLink(url) { window.openedDropbox = url; } } };`,
  }));
  await page.route('**/schedule/api/**', async route => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.pathname.endsWith('/auth/telegram')) {
      return route.fulfill({ json: { token: 'synthetic-owner-session', expires_in: 60 } });
    }
    if (url.pathname.endsWith('/calendar')) {
      return route.fulfill({ json: { entries: [], categories: [], routines: [] } });
    }
    if (url.pathname.endsWith('/sync-status')) return route.fulfill({ json: { status: 'Synthetic idle' } });
    if (url.pathname.endsWith('/dropbox-link/start')) {
      expect(request.postDataJSON()).toEqual({ app_key: 'syntheticclient', path: '/test/one.pdf' });
      link = { status: 'awaiting_code', id: 'testing', authorization_url: authURL };
    } else if (url.pathname.endsWith('/dropbox-link/code')) {
      expect(request.method()).toBe('POST');
      expect(request.headers().authorization).toBe('Bearer synthetic-owner-session');
      expect(url.search).toBe('');
      expect(request.postDataJSON()).toEqual({ id: 'testing', code: 'synthetic-one-time-code' });
      link = { status: 'connected' };
    }
    return route.fulfill({ json: url.pathname.includes('/dropbox-link') ? link : { items: [] } });
  });
  await page.goto('/schedule/mini/');
  await page.getByLabel('App key').fill('syntheticclient');
  await page.getByLabel('Exact Dropbox path').fill('/test/one.pdf');
  await page.getByRole('button', { name: 'Connect Dropbox' }).click();
  await page.getByRole('link', { name: 'Authorize with Dropbox' }).click();
  expect(await page.evaluate(() => (window as Window & { openedDropbox?: string }).openedDropbox)).toBe(authURL);
  await page.getByLabel('One-time authorization code').fill('synthetic-one-time-code');
  await page.getByRole('button', { name: 'Submit code privately' }).click();
  await expect(page.getByRole('status')).toContainText('Connected.');
  await expect(page.getByLabel('One-time authorization code')).toHaveCount(0);
  expect(await page.evaluate(() => JSON.stringify([localStorage, sessionStorage]))).not.toContain('synthetic-one-time-code');
});
