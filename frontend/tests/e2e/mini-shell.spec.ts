import { expect, test } from '@playwright/test';

test('retired Mini App serves only an inert notice', async ({ page }) => {
  const activeRequests: string[] = [];
  page.on('request', request => {
    if (['script', 'stylesheet', 'fetch', 'xhr'].includes(request.resourceType())
      || new URL(request.url()).pathname.startsWith('/schedule/api/owner')) {
      activeRequests.push(request.url());
    }
  });

  const response = await page.goto('/schedule/mini/');
  expect(response?.status()).toBe(200);
  expect(response?.headers()['content-type']).toMatch(/^text\/plain(?:;|$)/);
  expect(await response!.text()).toBe('Telegram Mini App is no longer available.');
  await expect(page.locator('body')).toHaveText('Telegram Mini App is no longer available.');
  await expect(page.locator('script, link[rel="stylesheet"], form, button, input, #root')).toHaveCount(0);
  expect(await page.evaluate(() => Reflect.has(window, 'Telegram'))).toBe(false);
  expect(activeRequests).toEqual([]);
});
