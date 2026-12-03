import { expect, test, type Page } from '@playwright/test';

const now = '2028-02-28T12:00:00+03:00';
async function syntheticCalendar(page: Page, instant = now) {
  await page.clock.setFixedTime(new Date(instant));
  await page.route('**/schedule/api/public/calendar', route => route.fulfill({ json: {
    timezone: 'Europe/Moscow', server_now: instant, range_start: instant, range_end: '2028-05-01T00:00:00+03:00',
    busy: [
      { start: '2028-02-29T23:30:00+03:00', end: '2028-03-01T00:30:00+03:00', label: 'Busy', color: '#ceddeb', private_title: 'SYNTHETIC-NOT-PUBLIC' },
      { start: '2028-02-29T10:15:00+03:00', end: '2028-02-29T11:00:00+03:00', label: 'Busy', color: '#e5d9ce' },
      { start: '2028-02-29T10:30:00+03:00', end: '2028-02-29T11:15:00+03:00', label: 'Busy', color: '#ded8e8' },
    ],
  } }));
  await page.goto('/schedule/');
  await expect(page.getByRole('button', { name: 'Month', exact: true })).toBeVisible();
}

test('selects and remembers modes, respects horizon and splits midnight by calendar date', async ({ page }) => {
  await syntheticCalendar(page);
  await expect(page.getByRole('button', { name: 'Previous', exact: true })).toBeDisabled();
  await expect(page.getByRole('button', { name: 'Select Sunday, 27 February 2028' })).toHaveCount(0);
  await page.getByRole('button', { name: 'Select Tuesday, 29 February 2028' }).click();
  await expect(page.getByText('23:30–24:00', { exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Week', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Select Tuesday, 29 February 2028' })).toHaveAttribute('aria-pressed', 'true');
  await page.reload();
  await expect(page.getByRole('button', { name: 'Week', exact: true })).toHaveAttribute('aria-pressed', 'true');
  await page.getByRole('button', { name: 'Month', exact: true }).click();
  await page.getByRole('button', { name: 'Next', exact: true }).click();
  await expect(page.getByText('00:00–00:30', { exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Next', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Next', exact: true })).toBeDisabled();
  await page.getByRole('button', { name: 'Today', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'February 2028' })).toBeVisible();
  await expect(page.locator('body')).not.toContainText('SYNTHETIC-NOT-PUBLIC');
});

test('keeps Monday selected but exposes the previous column for its real 00:00–01:00 interval', async ({ page }) => {
  const instant = '2028-01-03T00:15:00+03:00';
  await page.clock.setFixedTime(new Date(instant));
  await page.route('**/schedule/api/public/calendar', route => route.fulfill({ json: {
    timezone: 'Europe/Moscow', server_now: instant, range_start: instant, range_end: '2028-04-01T00:00:00+03:00',
    busy: [{ start: instant, end: '2028-01-03T00:45:00+03:00', label: 'Busy', color: '#ceddeb' }],
  } }));
  await page.goto('/schedule/');
  await page.getByRole('button', { name: 'Week', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Select Monday, 3 January 2028' })).toHaveAttribute('aria-pressed', 'true');
  await page.getByRole('button', { name: 'Previous', exact: true }).click();
  await expect(page.getByRole('group', { name: 'Busy Monday, 3 January 2028 00:15–00:45' })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Previous', exact: true })).toBeDisabled();
});

test('opening a mobile week starts at the selected day, not the empty past columns', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await syntheticCalendar(page, '2028-03-02T09:00:00+03:00');
  await page.getByRole('button', { name: 'Week', exact: true }).click();
  const selected = page.getByRole('button', { name: 'Select Thursday, 2 March 2028' });
  await expect(selected).toBeInViewport();
  const region = page.getByRole('region', { name: /Week calendar/ });
  expect(await region.evaluate(element => element.scrollLeft)).toBeGreaterThan(300);
});

test('mobile week scrolls horizontally with sticky axis and separate quarter-hour overlaps', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await syntheticCalendar(page);
  await page.getByRole('button', { name: 'Week', exact: true }).click();
  const first = page.getByLabel('Busy Tuesday, 29 February 2028 10:15–11:00', { exact: true });
  const second = page.getByLabel('Busy Tuesday, 29 February 2028 10:30–11:15', { exact: true });
  const a = (await first.boundingBox())!;
  const b = (await second.boundingBox())!;
  expect(b.y - a.y).toBeCloseTo(15, 0);
  expect(a.x + a.width).toBeLessThanOrEqual(b.x + 1);
  expect(a.height).toBeCloseTo(45, 0);
  const region = page.getByRole('region', { name: 'Week calendar, scroll horizontally for more days' });
  await region.focus();
  await region.press('End');
  await region.evaluate(element => { element.scrollLeft = element.scrollWidth; });
  await expect.poll(() => region.evaluate(element => element.scrollLeft)).toBeGreaterThan(300);
  const axis = page.locator('.time-axis');
  const axisBox = (await axis.boundingBox())!;
  const regionBox = (await region.boundingBox())!;
  expect(axisBox.x).toBeCloseTo(regionBox.x, 0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await expect(axis).toContainText('00:00 +1 day');
  await expect(axis).toContainText('01:00 +1 day');
});

for (const timezoneId of ['Europe/Amsterdam', 'America/New_York', 'Asia/Tokyo']) {
  test.describe(`Moscow clock in ${timezoneId}`, () => {
    test.use({ timezoneId });
    test('uses server time instead of browser date', async ({ page }) => {
      await syntheticCalendar(page, '2028-03-01T00:00:01+03:00');
      await expect(page.getByText('00:00:01', { exact: true })).toBeVisible();
      await expect(page.getByRole('heading', { name: 'March 2028' })).toBeVisible();
      await expect(page.getByText('Wednesday, 1 March 2028', { exact: true })).toBeVisible();
    });
  });
}

test('refresh failure removes calendar instead of implying free time', async ({ page }) => {
  await syntheticCalendar(page);
  await page.route('**/schedule/api/public/calendar', route => route.fulfill({ status: 503, json: { detail: 'Schedule unavailable' } }));
  await page.evaluate(() => window.dispatchEvent(new Event('focus')));
  await expect(page.getByRole('status')).toHaveText('Schedule unavailable');
  await expect(page.getByLabel('Month calendar')).toHaveCount(0);
});

test('Moscow month midnight refreshes the horizon once, not every second', async ({ page }) => {
  const before = new Date('2028-02-29T23:59:58+03:00');
  await page.clock.install({ time: before });
  await page.clock.pauseAt(before);
  let requests = 0;
  await page.route('**/schedule/api/public/calendar', async route => {
    requests++;
    const instant = requests === 1 ? '2028-02-29T23:59:58+03:00' : '2028-03-01T00:00:00+03:00';
    await route.fulfill({ json: {
      timezone: 'Europe/Moscow', server_now: instant, range_start: instant,
      range_end: requests === 1 ? '2028-05-01T00:00:00+03:00' : '2028-06-01T00:00:00+03:00', busy: [],
    } });
  });
  await page.goto('/schedule/');
  await expect(page.getByRole('heading', { name: 'February 2028' })).toBeVisible();
  await page.clock.runFor(1000);
  await expect(page.getByText('23:59:59', { exact: true })).toBeVisible();
  expect(requests).toBe(1);
  await page.clock.runFor(1000);
  await expect(page.getByRole('heading', { name: 'March 2028' })).toBeVisible();
  expect(requests).toBe(2);
  await page.getByRole('button', { name: 'Next', exact: true }).click();
  await page.getByRole('button', { name: 'Next', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'May 2028' })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Next', exact: true })).toBeDisabled();
});
