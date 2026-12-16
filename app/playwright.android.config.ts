import { defineConfig } from '@playwright/test';

export default defineConfig({
  testDir: './android',
  workers: 1,
  outputDir: '../artifacts/verification/android-browser',
  timeout: 90000,
  expect: { timeout: 10000 },
  use: { screenshot: 'only-on-failure', trace: 'retain-on-failure' },
  reporter: 'list',
});
