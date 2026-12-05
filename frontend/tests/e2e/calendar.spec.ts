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
  await expect(page.getByLabel('Month calendar')).toBeVisible();
}

test('ignores old week preference, navigates months and splits midnight by calendar date', async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('schedule-view', 'week'));
  await syntheticCalendar(page);
  await expect(page.getByRole('button', { name: 'Previous', exact: true })).toBeDisabled();
  await expect(page.getByRole('button', { name: 'Select Sunday, 27 February 2028' })).toHaveCount(0);
  await page.getByRole('button', { name: 'Select Tuesday, 29 February 2028' }).click();
  await expect(page.getByText('23:30–24:00', { exact: true })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Select Tuesday, 29 February 2028' })).toHaveAttribute('aria-pressed', 'true');
  const meeting = page.getByRole('region', { name: 'Meeting requests' });
  await expect(meeting.getByText('Monday, 28 February 2028', { exact: true })).toBeVisible();
  await expect(meeting.getByText('12:00:00', { exact: true })).toBeVisible();
  await expect(meeting).not.toContainText('Selected:');
  await expect(page.getByText('Choose free time in the form — no dragging required.')).toHaveCount(0);
  await expect(page.locator('header').getByText('Moscow · UTC+3')).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Week', exact: true })).toHaveCount(0);
  await expect(page.getByRole('region', { name: /Week calendar/ })).toHaveCount(0);
  await page.getByRole('button', { name: 'Next', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'March 2028' })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Select Wednesday, 29 March 2028' })).toHaveAttribute('aria-pressed', 'true');
  await expect(page.getByText('00:00–00:30', { exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Next', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Next', exact: true })).toBeDisabled();
  await page.getByRole('button', { name: 'Today', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'February 2028' })).toBeVisible();
  await expect(page.locator('body')).not.toContainText('SYNTHETIC-NOT-PUBLIC');
});

test('keeps early Monday busy time on its actual month date', async ({ page }) => {
  const instant = '2028-01-03T00:15:00+03:00';
  await page.clock.setFixedTime(new Date(instant));
  await page.route('**/schedule/api/public/calendar', route => route.fulfill({ json: {
    timezone: 'Europe/Moscow', server_now: instant, range_start: instant, range_end: '2028-04-01T00:00:00+03:00',
    busy: [{ start: instant, end: '2028-01-03T00:45:00+03:00', label: 'Busy', color: '#ceddeb' }],
  } }));
  await page.goto('/schedule/');
  await expect(page.getByRole('button', { name: 'Select Monday, 3 January 2028' })).toHaveAttribute('aria-pressed', 'true');
  const day = page.getByRole('button', { name: 'Select Monday, 3 January 2028' }).locator('..');
  await expect(day.getByText('00:15–00:45', { exact: true })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Previous', exact: true })).toBeDisabled();
});

test.describe('touch calendar', () => {
  test.use({ hasTouch: true });
  test('mobile month supports touch selection, meeting requests and navigation without horizontal overflow', async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await syntheticCalendar(page);
    const selected = page.getByRole('button', { name: 'Select Tuesday, 29 February 2028' });
    await selected.tap();
    await expect(selected).toHaveAttribute('aria-pressed', 'true');
    await page.getByRole('button', { name: 'Propose a meeting' }).tap();
    await expect(page.getByRole('dialog', { name: 'Propose a meeting' })).toBeVisible();
    await expect(page.getByLabel('Date', { exact: true })).toHaveValue('2028-02-29');
    await page.getByRole('button', { name: 'Close meeting form' }).tap();
    await page.getByRole('button', { name: 'Next', exact: true }).tap();
    await expect(page.getByRole('heading', { name: 'March 2028' })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Select Wednesday, 29 March 2028' })).toHaveAttribute('aria-pressed', 'true');
    await page.getByRole('button', { name: 'Today', exact: true }).tap();
    await expect(page.getByRole('button', { name: 'Select Monday, 28 February 2028' })).toHaveAttribute('aria-pressed', 'true');
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  });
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
