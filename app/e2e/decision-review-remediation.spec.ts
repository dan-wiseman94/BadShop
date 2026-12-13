import { createHash } from "node:crypto";
import { mkdtemp, readFile, readdir, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { test, expect, expectImageBytes, root, startCore } from "./fixtures";
import type { Session } from "../src/types";

test("stage visibility across short split/compact viewports, dirty-draft Share guard, search Enter safety, and browser archive round-trip", async ({ page, emptyCore }, info) => {
  await page.setViewportSize({ width: 1366, height: 768 });
  await emptyCore.call("artifacts.import", {
    path: path.join(root, "core/tests/fixtures/lincoln.png"),
  });

  await page.goto(`/?core_port=${emptyCore.port}&core_token=${emptyCore.token}`);
  await page.getByRole("button", { name: "Start with a quick idea" }).click();

  // Multi-slot starter lets user pick a distinct second picture upfront.
  await page.getByRole("button", { name: /Two panels, one bad decision/ }).click();
  const secondPic = page.getByLabel("Second picture");
  await expect(secondPic).toBeVisible();
  await secondPic.selectOption({ index: 1 });
  await page.getByRole("button", { name: "Make this shitpost" }).click();

  await expect.poll(async () => (await emptyCore.call("session.get") as Session).steps[0]?.status).toBe("done");
  const initialSession = await emptyCore.call("session.get") as Session;
  expect(new Set(initialSession.steps[0].params.images as string[]).size).toBe(2);
  const firstOutId = initialSession.steps[0].outputs[0];
  const firstArtifact = await emptyCore.call("artifacts.get", { id: firstOutId }) as { data: string };

  // 1366x768 (wide, short height): verify settled canvas bounds + exact SHA-256 bytes.
  const canvasImage = page.locator(".canvas-image");
  await expect(canvasImage).toBeVisible();
  await expectImageBytes(canvasImage, firstArtifact.data);
  const bounds1366 = await canvasImage.boundingBox();
  expect(bounds1366!.width).toBeGreaterThanOrEqual(300);
  expect(bounds1366!.height).toBeGreaterThanOrEqual(220);
  await page.getByRole("button", { name: "Dismiss notification" }).click();
  const actions = page.getByRole("group", { name: "Selected material actions" });
  await expect.poll(() => actions.evaluate(group => group.clientHeight >= group.querySelector("button")!.offsetHeight)).toBe(true);
  await expect(canvasImage).toBeInViewport({ ratio: 0.99 });
  await page.screenshot({ path: info.outputPath("stage-1366x768.png") });

  // Pressing Enter in Find material must NOT open the Share dialog.
  const findMaterial = page.getByLabel("Find material", { exact: true });
  await findMaterial.fill("lincoln");
  await findMaterial.press("Enter");
  await expect(page.getByRole("dialog", { name: "Export image", exact: true })).toBeHidden();
  await findMaterial.fill("");

  // 900x600 (split breakpoint at short height): canvas must stay readable (never 1x1).
  await page.setViewportSize({ width: 900, height: 600 });
  await page.getByRole("navigation", { name: "Workspace panels" }).getByRole("button", { name: "Canvas" }).click();
  await expect(canvasImage).toBeVisible();
  await expectImageBytes(canvasImage, firstArtifact.data);
  const bounds900 = await canvasImage.boundingBox();
  expect(bounds900!.width).toBeGreaterThanOrEqual(320);
  expect(bounds900!.height).toBeGreaterThanOrEqual(200);
  await page.screenshot({ path: info.outputPath("stage-900x600-split.png") });

  // 840x600 (compact breakpoint below 900px at short height): canvas stays readable.
  await page.setViewportSize({ width: 840, height: 600 });
  await expect(canvasImage).toBeVisible();
  await expectImageBytes(canvasImage, firstArtifact.data);
  const bounds840 = await canvasImage.boundingBox();
  expect(bounds840!.width).toBeGreaterThanOrEqual(280);
  expect(bounds840!.height).toBeGreaterThanOrEqual(160);
  await page.screenshot({ path: info.outputPath("stage-840x600-compact.png") });

  // Dirty-draft Share disambiguation: edit caption without clicking Apply, then click Share.
  await page.setViewportSize({ width: 1366, height: 768 });
  const editor = page.getByRole("form", { name: "Edit this joke" });
  await editor.getByLabel(/^Caption/).first().fill("Applied right from Share guard");
  await page.getByRole("button", { name: "Share", exact: true }).click();

  // Share must NOT export the stale pre-edit image; it prompts to apply or discard first.
  const exportDialog = page.getByRole("dialog", { name: "Export image", exact: true });
  await expect(exportDialog).toBeHidden();
  const decision = editor.locator(".quick-draft-decision");
  await decision.getByRole("button", { name: "Share saved version" }).click();
  await expect(exportDialog).toBeVisible();
  await expect(exportDialog).toContainText(`Revision ${initialSession.document_revision}`);
  await page.keyboard.press("Escape");
  await expect(editor.getByLabel(/^Caption/).first()).toHaveValue("Applied right from Share guard");
  await page.keyboard.press("Control+s");
  await decision.getByRole("button", { name: "Keep editing" }).click();
  await page.getByRole("button", { name: "Copy image", exact: true }).click();
  await decision.getByRole("button", { name: "Keep editing" }).click();
  await page.getByRole("button", { name: "Share", exact: true }).click();
  await decision.getByRole("button", { name: "Apply and share" }).click();

  // Once applied, Share opens automatically on the new revision with full-resolution preview.
  await expect(exportDialog).toBeVisible();
  const updatedSession = await emptyCore.call("session.get") as Session;
  const updatedOutId = updatedSession.steps[0].outputs[0];
  expect(updatedOutId).not.toBe(firstOutId);
  await expect(exportDialog).toContainText(`Revision ${updatedSession.document_revision}`);
  const previewNaturalWidth = await exportDialog.locator(".share-preview").evaluate(
    node => (node as HTMLImageElement).naturalWidth,
  );
  expect(previewNaturalWidth).toBeGreaterThan(320);

  // Browser-direct image download delivers exact SHA-256 bytes.
  await exportDialog.getByLabel("Save source credits alongside the image").uncheck();
  const [imageDownload] = await Promise.all([
    page.waitForEvent("download"),
    exportDialog.getByRole("button", { name: "Download to browser" }).click(),
  ]);
  const downloadedPng = await readFile((await imageDownload.path())!);
  expect(createHash("sha256").update(downloadedPng).digest("hex")).toBe(
    updatedSession.artifacts[updatedOutId].blob_id,
  );
  await page.keyboard.press("Escape");
  await expect(exportDialog).toBeHidden();

  // Browser .badshop project download -> New session -> Upload .badshop file round-trip.
  await page.locator(".session-name").click();
  const [projectDownload] = await Promise.all([
    page.waitForEvent("download"),
    page.getByRole("button", { name: "Download .badshop" }).click(),
  ]);
  const downloadedProjectPath = info.outputPath("roundtrip.badshop");
  await projectDownload.saveAs(downloadedProjectPath);

  await page.locator(".session-name").click();
  await page.getByRole("button", { name: "New session" }).click();
  await page.getByRole("dialog", { name: "New session" }).getByRole("button", { name: "Create session" }).click();
  await page.getByRole("button", { name: "Discard changes" }).click();
  await expect.poll(async () => (await emptyCore.call("session.get") as Session).steps.length).toBe(0);

  await page.locator('input[aria-label="Upload project file"]').setInputFiles(downloadedProjectPath);
  await expect.poll(async () => (await emptyCore.call("session.get") as Session).steps.length).toBe(1);
  const updatedArtifact = await emptyCore.call("artifacts.get", { id: updatedOutId }) as { data: string };
  await expectImageBytes(canvasImage, updatedArtifact.data);
  await expect(page.getByRole("button", { name: "Before", exact: true })).toBeEnabled();
});

test("split Inspector shares the revised caption without losing the draft dialog", async ({ page, emptyCore }) => {
  await page.setViewportSize({ width: 1000, height: 700 });
  await page.goto(`/?core_port=${emptyCore.port}&core_token=${emptyCore.token}`);
  await page.getByRole("button", { name: "Start with a quick idea" }).click();
  await page.getByRole("button", { name: /An error with no solution/ }).click();
  await page.getByRole("button", { name: "Make this shitpost" }).click();
  await expect.poll(async () => (await emptyCore.call("session.get") as Session).steps[0]?.status).toBe("done");
  await page.getByRole("button", { name: "Ideas", exact: true }).click();
  await expect(page.getByRole("form", { name: "Edit this joke" })).toBeVisible();
  await page.getByRole("button", { name: "Edit", exact: true }).click();
  const inspector = page.getByRole("region", { name: "Inspector", exact: true });
  await inspector.getByLabel(/^Caption/).first().fill("Revised in Inspector");
  await page.getByRole("button", { name: "Share", exact: true }).click();
  await expect(inspector).toBeVisible();
  await inspector.getByRole("button", { name: "Apply and share" }).click();
  await expect(page.getByRole("dialog", { name: "Export image" })).toBeVisible();
  const session = await emptyCore.call("session.get") as Session;
  expect(session.steps[0].params.captions).toContain("Revised in Inspector");
});

test("hosted picture-first creation downloads image, credits and remix; switching waits for a verified copy", async ({ page }, info) => {
  const folder = await mkdtemp(path.join(tmpdir(), "badshop-hosted-"));
  const server = await startCore(folder, "", true);
  try {
    await page.goto(`/?core_port=${server.port}&core_token=${server.token}`);
    const picker = page.waitForEvent("filechooser");
    await page.getByRole("button", { name: "Start with my picture" }).click();
    await (await picker).setFiles(path.join(root, "core/tests/fixtures/lincoln.png"));
    await expect(page.getByLabel("Picture for previews")).not.toHaveValue("");
    await page.getByRole("button", { name: /An error with no solution/ }).click();
    await expect(page.getByRole("textbox", { name: "Punchline", exact: true })).not.toHaveValue(/pigeon/i);
    await page.getByRole("textbox", { name: "Punchline", exact: true }).fill("Meeting cancelled.");
    await page.getByRole("button", { name: "Make this shitpost" }).click();
    const share = page.getByRole("button", { name: "Share", exact: true });
    await expect(page.getByRole("form", { name: "Edit this joke" })).toBeVisible();
    const made = await server.call("session.get") as Session;
    const output = made.steps[0].outputs[0];
    await share.click();
    const dialog = page.getByRole("dialog", { name: "Export image" });
    const download = async (name: string) => {
      const pending = page.waitForEvent("download");
      await page.getByRole("button", { name, exact: true }).click();
      const file = await pending;
      return readFile((await file.path())!);
    };
    await dialog.getByLabel("Save source credits alongside the image").uncheck();
    const png = await download("Download image");
    expect(createHash("sha256").update(png).digest("hex")).toBe(made.artifacts[output].blob_id);
    const credits = JSON.parse((await download("Download credits")).toString());
    expect(credits.artifact_id).toBe(output);
    await dialog.getByText("Editable remix", { exact: true }).click();
    const remix = await download("Download editable remix");
    expect(remix.subarray(0, 2).toString()).toBe("PK");
    await page.keyboard.press("Escape");
    await page.locator(".session-name").click();
    await page.getByRole("button", { name: "New session" }).click();
    await page.getByRole("button", { name: "Create session" }).click();
    const project = await download("Download project first");
    const confirm = page.getByRole("button", { name: "I saved the download — continue" });
    await expect(confirm).toBeVisible();
    expect((await server.call("session.get") as Session).unsaved_changes).toBe(true);
    await confirm.click();
    await expect.poll(async () => (await server.call("session.get") as Session).steps.length).toBe(0);
    await page.getByLabel("Upload project file").setInputFiles({ name: "saved.badshop", mimeType: "application/zip", buffer: project });
    await expect.poll(async () => (await server.call("session.get") as Session).artifacts[output]?.blob_id).toBe(made.artifacts[output].blob_id);
    await page.screenshot({ path: info.outputPath("hosted-reopened.png") });
    // Server writes are opt-in, distinct from a browser download. Verify the real files.
    await share.click();
    await dialog.getByLabel("Save source credits alongside the image").uncheck();
    await dialog.getByRole("button", { name: "Save image on server" }).click();
    const exports = path.join(folder, "exports");
    const savedImages = async () => (await readdir(exports).catch(() => [] as string[])).filter(name => name.endsWith(".png"));
    await expect.poll(async () => (await savedImages()).length).toBe(1);
    expect(await readFile(path.join(exports, (await savedImages())[0]))).toEqual(png);
    await page.keyboard.press("Escape");
    await page.locator(".session-name").click();
    await page.getByRole("button", { name: "Save project on server", exact: true }).click();
    const recent = async () => (await server.call("projects.recent") as { path: string; available: boolean }[])[0];
    await expect.poll(async () => (await recent())?.available).toBe(true);
    const saved = (await recent()).path;
    expect(path.dirname(saved)).toBe(exports);
    expect((await readFile(saved)).subarray(0, 2).toString()).toBe("PK");
    await page.getByRole("button", { name: "Projects", exact: true }).click();
    await page.locator(".project-home-open").first().click();
    await expect.poll(async () => (await server.call("session.get") as Session).path).toBe(saved);
    expect((await server.call("session.get") as Session).artifacts[output].blob_id).toBe(made.artifacts[output].blob_id);
  } finally {
    await server.close();
    await rm(folder, { recursive: true, force: true });
  }
});

test("global pending-approval bar surfaces hidden AI proposals when viewing Quick ideas", async ({ page, emptyCore }) => {
  const scriptPath = path.join(emptyCore.folder, "approval-script.json");
  await writeFile(scriptPath, JSON.stringify([
    { text: "Proposing a red canvas.", tool_calls: [{ name: "canvas", arguments: { width: 64, height: 64, background: "red" } }] },
    { text: "Canvas created." },
  ]));
  await emptyCore.call("settings.set", { values: { fake_provider_script: scriptPath } });
  await emptyCore.call("session.set_approval_mode", { mode: "ask_all" });

  await page.goto(`/?core_port=${emptyCore.port}&core_token=${emptyCore.token}`);
  await page.getByRole("button", { name: "Edit a photo without AI" }).click();
  await expect(page.getByLabel("Message your agent")).toBeVisible();
  await page.getByLabel("Message your agent").fill("Make a red canvas");
  await page.getByRole("button", { name: "Send message" }).click();
  await expect.poll(async () => (await emptyCore.call("session.get") as Session).pending_approvals.length).toBe(1);

  // Switch to Quick ideas where Chat is hidden; global approval banner must appear and jump back.
  await page.getByRole("button", { name: "Quick ideas", exact: true }).click();
  const banner = page.locator(".pending-approval-banner");
  await expect(banner).toBeVisible();
  await banner.getByRole("button", { name: "Review approval" }).click();
  await expect(page.getByRole("region", { name: "Chat", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Approve", exact: true }).click();
  await expect.poll(async () => (await emptyCore.call("session.get") as Session).steps[0]?.status).toBe("done");
});
