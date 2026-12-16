import { createHash } from 'node:crypto';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { expect, test } from '@playwright/test';
import { createServer } from 'vite';
import { root, startCore } from '../e2e/core';
import type { Session } from '../src/types';

test.use({ viewport: { width: 360, height: 740 }, hasTouch: true, isMobile: true });

test('installed web launch accepts a tab token, makes a Quick idea and downloads its exact pixels', async ({ page }, info) => {
  const folder = await mkdtemp(path.join(tmpdir(), 'badshop-phone-'));
  const core = await startCore(folder, '', true);
  const frontend = await createServer({
    root: path.join(root, 'app'),
    define: { 'import.meta.env.VITE_BADSHOP_CORE_URL': JSON.stringify(`ws://127.0.0.1:${core.port}`) },
    server: { port: 0 },
  });
  try {
    const outputDir = path.join(folder, 'private-workspace-' + 'x'.repeat(64));
    await core.call('settings.set', { values: { output_dir: outputDir } });
    await frontend.listen();
    const origin = frontend.resolvedUrls!.local[0];
    await page.goto(origin);
    const token = page.getByLabel('Server token');
    await expect(token).toBeVisible();
    const manifest = await page.locator('link[rel=manifest]').evaluate(async (link: HTMLLinkElement) =>
      (await fetch(link.href)).json());
    expect(manifest).toMatchObject({ display: 'standalone', start_url: '/' });
    for (const icon of manifest.icons) {
      const response = await page.request.get(new URL(icon.src, origin).href);
      expect(response.headers()['content-type']).toContain('image/png');
    }
    await token.fill(core.token);
    await page.getByRole('button', { name: 'Connect', exact: true }).tap();
    await page.getByRole('button', { name: 'Start with a quick idea' }).tap({ timeout: 20000 });
    expect(page.url()).toBe(origin);
    expect(await page.evaluate(() => JSON.stringify(localStorage))).not.toContain(core.token);
    await page.getByRole('button', { name: /An error with no solution/ }).tap();
    await page.getByLabel('Punchline', { exact: true }).fill('Out of memory.');
    await page.getByRole('button', { name: 'Settings', exact: true }).tap();
    await page.getByRole('dialog', { name: 'Settings' }).getByRole('button', { name: 'Storage', exact: true }).tap();
    await page.getByRole('button', { name: 'Disconnect & forget server token' }).tap();
    await page.getByRole('button', { name: 'Reconnect', exact: true }).tap();
    await expect(token).toBeVisible();
    await expect(token).toBeEmpty();
    await token.fill(core.token);
    await page.getByRole('button', { name: 'Connect', exact: true }).tap();
    await expect(page.getByLabel('Punchline', { exact: true })).toHaveValue('Out of memory.');
    await page.getByRole('button', { name: 'Make this shitpost' }).tap();
    const image = page.locator('.canvas-image');
    await expect(image).toBeVisible();
    const bounds = await image.boundingBox();
    expect(bounds!.width).toBeGreaterThan(120);
    expect(bounds!.x + bounds!.width).toBeLessThanOrEqual(360);
    await page.screenshot({ path: info.outputPath('connected.png') });
    const share = page.getByRole('button', { name: 'Share', exact: true });
    await expect(share).toBeInViewport({ ratio: 1 });
    await share.tap();
    const destination = page.getByText(/^Server copies go to/);
    await expect(destination).toContainText(outputDir);
    expect(await destination.evaluate(el => el.scrollWidth <= el.clientWidth &&
      el.getBoundingClientRect().right <= window.innerWidth)).toBe(true);
    await page.getByLabel('Save source credits alongside the image').uncheck();
    const pending = page.waitForEvent('download');
    await page.getByRole('button', { name: 'Download image', exact: true }).tap();
    const png = await readFile(await (await pending).path());
    const session = await core.call('session.get') as Session;
    const output = session.steps[0].outputs[0];
    expect(createHash('sha256').update(png).digest('hex')).toBe(session.artifacts[output].blob_id);
  } finally {
    await page.close();
    await frontend.close();
    await core.close();
    await rm(folder, { recursive: true, force: true });
  }
});
