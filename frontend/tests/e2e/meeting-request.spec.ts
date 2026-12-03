import { expect, test } from '@playwright/test';

test('mobile Week form is keyboard accessible and retries safely without storing guest data', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const now = '2028-02-28T12:00:00+03:00';
  await page.clock.setFixedTime(new Date(now));
  await page.route('**/schedule/api/public/calendar', route => route.fulfill({ json: {
    timezone: 'Europe/Moscow', server_now: now, range_start: now, range_end: '2028-05-01T00:00:00+03:00',
    busy: [{ start: '2028-02-29T10:15:00+03:00', end: '2028-02-29T11:00:00+03:00', label: 'Busy', color: '#dddddd' }],
  } }));
  const attempts: { key: string; body: Record<string, unknown> }[] = [];
  await page.route('**/schedule/api/public/meeting-requests', async route => {
    attempts.push({ key: route.request().headers()['idempotency-key'], body: route.request().postDataJSON() });
    await route.fulfill({ status: attempts.length < 3 ? 503 : 201, json: attempts.length < 3 ? { detail: 'SYNTHETIC-INTERNAL-DETAIL' } : { message: 'Request sent. This is not a confirmed meeting.' } });
  });
  await page.goto('/schedule/');
  await page.getByRole('button', { name: 'Select Tuesday, 29 February 2028' }).click();
  await page.getByRole('button', { name: 'Week', exact: true }).click();
  const opener = page.getByRole('button', { name: 'Propose a meeting' });
  await opener.focus(); await page.keyboard.press('Enter');
  const dialog = page.getByRole('dialog', { name: 'Propose a meeting' });
  await expect(dialog).toBeVisible();
  await expect(page.getByRole('textbox', { name: 'Name', exact: true })).toBeFocused();
  await page.keyboard.press('Shift+Tab');
  await expect(page.getByRole('button', { name: 'Close meeting form' })).toBeFocused();
  await page.keyboard.press('Shift+Tab');
  await expect(page.getByRole('button', { name: 'Send request' })).toBeFocused();
  await page.keyboard.press('Escape');
  await expect(dialog).not.toBeVisible(); await expect(opener).toBeFocused();
  await page.keyboard.press('Enter');
  await page.getByLabel('Name', { exact: true }).fill('Synthetic Guest');
  await page.getByLabel('Telegram username').fill('@Synthetic_Guest');
  await expect(page.getByLabel('Date', { exact: true })).toHaveValue('2028-02-29');
  await page.getByLabel('Available intervals').selectOption({ label: '09:00–10:15' });
  await expect(page.getByLabel('Start time', { exact: true })).toHaveValue('09:00');
  await expect(page.getByLabel('End time', { exact: true })).toHaveValue('10:15');
  await page.getByLabel('Start time', { exact: true }).fill('10:14');
  await page.getByLabel('End time', { exact: true }).fill('10:16');
  await page.getByRole('button', { name: 'Send request' }).click();
  await expect(page.getByRole('alert')).toContainText('overlaps Busy'); expect(attempts).toHaveLength(0);
  await page.getByLabel('Start time', { exact: true }).fill('23:17');
  await page.getByRole('button', { name: '90 min', exact: true }).click();
  await expect(page.getByLabel('End time', { exact: true })).toHaveValue('00:47');
  await expect(page.getByLabel('End on the next day')).toBeChecked();
  await page.getByRole('button', { name: 'Send request' }).click();
  await expect(page.getByRole('alert')).toContainText('temporarily unavailable');
  await page.getByRole('button', { name: 'Send request' }).click();
  await expect.poll(() => attempts.length).toBe(2);
  expect(attempts[1].key).toBe(attempts[0].key);
  await page.getByLabel('Comment / meeting purpose (optional)').fill('Synthetic purpose');
  await page.getByRole('button', { name: 'Send request' }).click();
  await expect(page.getByRole('status')).toHaveText('Request sent. This is not a confirmed meeting.');
  expect(attempts[2].key).not.toBe(attempts[0].key);
  expect(attempts[2].body).toMatchObject({ telegram_username: 'synthetic_guest', date: '2028-02-29', start_time: '23:17', end_time: '00:47', next_day: true });
  await expect(page.locator('body')).not.toContainText('SYNTHETIC-INTERNAL-DETAIL');
  expect(await page.evaluate(() => JSON.stringify(localStorage))).not.toContain('Synthetic');
  expect(await dialog.evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true);
  await page.getByRole('button', { name: 'Close meeting form' }).click();
  await expect(opener).toBeFocused();
});
