import { expect, test } from '@playwright/test';
import { preview } from 'vite';
import { readFile } from 'node:fs/promises';
import path from 'node:path';
import { root } from '../e2e/core';

// Opt in after preparing the APK assets. No provider, model or CDN at runtime.
test.use({ viewport: { width: 360, height: 740 }, hasTouch: true, isMobile: true });

test('a local photo survives editing, relaunch and failed replacement without network access', async ({ page }, info) => {
  const server = await preview({ root: path.join(root, 'app'), build: { outDir: '../android/build/site' }, preview: { port: 0 } });
  try {
    const origin = server.resolvedUrls!.local[0];
    const external: string[] = [];
    await page.context().route('**/*', route => {
      const url = route.request().url();
      if (url.startsWith(origin)) return route.continue();
      external.push(url);
      return route.abort();
    });
    await page.goto(origin + 'offline/phone.html');
    const pick = page.locator('input[type=file]');
    await expect(pick).toBeAttached({ timeout: 3000 });
    await pick.setInputFiles(path.join(root, 'app/public/samples/pigeon.png'));
    const image = page.getByRole('img', { name: 'Preview' });
    const pixels = () => image.evaluate(async (img: HTMLImageElement) => {
      await img.decode();
      const canvas = document.createElement('canvas');
      canvas.width = img.naturalWidth;
      canvas.height = img.naturalHeight;
      const ctx = canvas.getContext('2d')!;
      ctx.drawImage(img, 0, 0);
      return [...ctx.getImageData(0, 0, 1, 1).data];
    });
    await expect(image).toBeVisible({ timeout: 30000 });
    const original = await pixels();
    await page.getByLabel('Filter').selectOption('invert');
    await page.getByLabel('Headline').fill('WHAT A DAY');
    await page.getByRole('button', { name: 'Apply edits' }).tap();
    await expect.poll(pixels).toEqual(original.map((v, i) => i === 3 ? v : 255 - v));
    const save = async () => {
      const download = page.waitForEvent('download');
      await page.getByRole('button', { name: 'Save PNG' }).tap();
      return readFile(await (await download).path());
    };
    const result = await save();
    expect(result.subarray(1, 4).toString()).toBe('PNG');
    await page.reload();
    await expect(page.getByLabel('Headline')).toHaveValue('WHAT A DAY');
    await pick.setInputFiles({ name: 'bad.png', mimeType: 'image/png', buffer: Buffer.from('bad') });
    await expect(page.getByRole('alert')).toContainText('Choose a valid JPEG, PNG or WebP image', { timeout: 30000 });
    await expect.poll(pixels).toEqual(original.map((v, i) => i === 3 ? v : 255 - v));
    await page.screenshot({ path: info.outputPath('offline.png'), fullPage: true });
    expect((await save()).equals(result)).toBe(true);
    await page.getByRole('button', { name: 'Reset edits' }).tap();
    await expect.poll(pixels).toEqual(original);
    expect(external).toEqual([]);
  } finally { await server.close(); }
});
