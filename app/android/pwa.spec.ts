import { test, expect } from '@playwright/test';
import { preview } from 'vite';
import path from 'node:path';
import { root } from '../e2e/core';

test('the portable PWA is installable, refuses unsafe endpoints and has a network-loss page', async ({ page, context }) => {
  const server = await preview({ root: path.join(root, 'app'), build: { outDir: 'dist' }, preview: { port: 0 } });
  try {
    const origin = server.resolvedUrls!.local[0];
    await page.goto(origin);
    await expect(page.getByLabel('Server address')).toBeVisible();
    await page.getByLabel('Server address').fill('http://example.org');
    await page.getByLabel('Server token').fill('invalid-test-input');
    await page.getByRole('button', { name: 'Connect', exact: true }).click();
    await expect(page.getByRole('alert')).toContainText(/https/i);
    expect(await page.evaluate(() => sessionStorage.length)).toEqual(0);
    await page.evaluate(async () => { await navigator.serviceWorker.ready; });
    await page.reload();
    const cdp = await context.newCDPSession(page);
    await expect.poll(async () => (await cdp.send('Page.getInstallabilityErrors')).installabilityErrors).toEqual([]);
    await context.setOffline(true);
    await page.reload();
    await expect(page.getByRole('heading')).toHaveText('BadShop needs a connection');
    await context.setOffline(false);
    await page.getByRole('link', { name: 'Try again' }).click();
    await expect(page.getByLabel('Server token')).toBeEmpty();
  } finally { await server.close(); }
});
