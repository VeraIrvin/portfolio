import { expect, test } from '@playwright/test';

test('renders the built schedule under its canonical subpath', async ({ page, request }) => {
  const canonical = await request.get('/schedule', { maxRedirects: 0 });
  expect(canonical.status()).toBe(308);
  expect(canonical.headers().location).toBe('/schedule/');

  const pageResponse = await page.goto('/schedule/');
  expect(pageResponse?.status()).toBe(200);
  expect(pageResponse?.headers()['x-robots-tag']).toBe('noindex, nofollow');
  expect(pageResponse?.headers()['cache-control']).toBe('no-store');
  await expect(page.getByRole('heading', { name: 'Schedule', exact: true })).toBeVisible();
  await expect(page.getByRole('status')).toHaveText('Schedule unavailable');
  await expect(page.locator('meta[name=robots]')).toHaveAttribute('content', 'noindex, nofollow');
  await expect(page.locator('link[rel=icon]')).toHaveAttribute('href', '/assets/images/favicon.png');
  await expect(page.locator('body')).toHaveCSS('background-color', 'rgb(255, 255, 255)');
});

test('does not expose private paths, API docs, or a catch-all SPA', async ({ request }) => {
  for (const path of [
    '/schedulefoo', '/', '/openapi.json', '/docs',
    '/schedule/data/schedule.sqlite3', '/schedule/private-input/synthetic.pdf',
    '/schedule/assets/missing.js',
  ]) {
    const response = await request.get(path);
    expect(response.status(), path).toBe(404);
    expect(await response.json()).toEqual({ detail: 'Not Found' });
  }
  const ownerApi = await request.get('/schedule/api/owner/calendar');
  expect(ownerApi.status()).toBe(401);
  expect(ownerApi.headers()['cache-control']).toBe('no-store');
  expect(await ownerApi.json()).toEqual({ detail: 'Authentication required' });
});
