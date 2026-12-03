import { defineConfig, devices } from '@playwright/test';

const database = process.env.SCHEDULE_DB_PATH;
if (!database) throw new Error('Use make smoke to launch with an isolated test database');
const port = process.env.SCHEDULE_TEST_PORT ?? '18765';
const baseURL = `http://127.0.0.1:${port}`;

export default defineConfig({
  testDir: './tests/e2e',
  use: { ...devices['Desktop Chrome'], baseURL },
  webServer: {
    command: 'make -C .. serve',
    url: `${baseURL}/readyz`,
    env: { SCHEDULE_PORT: port },
    reuseExistingServer: false,
  },
});
