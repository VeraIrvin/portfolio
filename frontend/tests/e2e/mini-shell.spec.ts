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
