import { test, expect } from "./fixtures";
import type { Session, Step } from "../src/types";
import path from "node:path";

test("retro catalog, persisted defaults, recipes and credited export use real core pixels", async ({
  page,
  core,
}) => {
  await page.addInitScript(() => localStorage.setItem("badshop.welcome", "1"));
  await page.goto(`/?core_port=${core.port}&core_token=${core.token}`);
  await expect(page.getByText("Connected", { exact: true })).toBeVisible();
  await page
    .getByRole("button", { name: "Materials", exact: true })
    .click();
  await page
    .getByRole("button", { name: "Retro workbench", exact: true })
    .click();
  await expect(page.locator(".retro-pick")).toHaveCount(28);
  await page
    .getByRole("button", { name: "88 x 31 web button 1990s", exact: false })
    .click();
  // The selected tile is optimistic. Wait for each committed preference to reach
  // the renderer before sending the next revision-guarded action.
  await expect(page.getByTitle("Undo creative settings", { exact: true })).toBeAttached();
  const favorite = page.getByRole("button", { name: "Favorite 88 x 31 web button", exact: true });
  await favorite.click();
  await expect(favorite).toHaveAttribute("aria-pressed", "true");
  await page.getByLabel("Title", { exact: true }).fill("HELLO");
  await page
    .getByRole("button", { name: "Build retro layout", exact: true })
    .click();
  await expect
    .poll(
      async () =>
        ((await core.call("session.get")) as Session).steps.at(-1)?.status,
    )
    .toBe("done");
  const session = (await core.call("session.get")) as Session;
  const output = session.artifacts[session.steps.at(-1)!.outputs[0]];
  expect([output.width, output.height]).toEqual([88, 31]);
  expect(session.creative?.favorite_styles).toContain("badge");
  const recipe = await core.call("recipes.capture", {
    step_id: session.steps.at(-1)!.id,
  });
  await core.call("recipes.save", { recipe });
  const saved = path.join(core.folder, "retro.badshop");
  await core.call("session.save_as", { path: saved });
  await core.call("session.open", { path: saved });
  const reopened = (await core.call("session.get")) as Session;
  expect(reopened.creative?.style).toBe("badge");
  expect(reopened.creative?.favorite_styles).toContain("badge");
  expect(reopened.recipes).toHaveLength(1);
  await page.screenshot({ path: test.info().outputPath("retro-catalog.png") });
  const credits = (await core.call("credits.export", {
    artifact_id: output.id,
  })) as { path: string; credits: string };
  expect(credits.credits).toContain(".credits.json");
  await core.call("settings.set", { values: { no_remote: true } });
  const offline = (await core.call("tools.run", {
    tool: "collection_items",
    params: { kind: "lospec", identifier: "pico-8" },
  })) as Step;
  expect(offline.status).toBe("error");
  expect(offline.error?.message).toContain("disabled");
});

test("default workbench follows the desktop until an explicit skin is saved", async ({ page, emptyCore }) => {
  await page.addInitScript(() => localStorage.setItem("badshop.welcome", "1"));
  await page.emulateMedia({ colorScheme: "dark" });
  await page.goto(`/?core_port=${emptyCore.port}&core_token=${emptyCore.token}`);
  await expect(page.getByText("Connected", { exact: true })).toBeVisible();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
  await page.screenshot({ path: test.info().outputPath("default-dark-empty.png") });
  await page.emulateMedia({ colorScheme: "light" });
  await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
  await page.screenshot({ path: test.info().outputPath("default-light-empty.png") });
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  await page.getByRole("button", { name: "Preferences", exact: true }).click();
  await page.locator(".theme-card").filter({ has: page.getByText("Modern-ish Dark", { exact: true }) }).click();
  await page.reload();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
  // Returning to Follow system uses the current desktop, not the previous skin.
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  await page.getByRole("button", { name: "Preferences", exact: true }).click();
  await page.getByRole("combobox", { name: "Theme", exact: true }).selectOption("system");
  await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
  await page.reload();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
});

for (const [theme, name] of [
  ["dark", "Modern-ish Dark"],
  ["light", "Modern-ish Light"],
  ["classic", "Classic Desktop"],
  ["xp", "XP"],
  ["terminal", "Terminal"],
  ["geocities", "GeoCities"],
  ["y2k", "Y2K"],
  ["paper", "Paper"],
  ["arcade", "Arcade"],
]) test(`${theme} interface skin persists and keeps artwork pixels unchanged`, async ({
  page,
  core,
}) => {
  await page.addInitScript(() => {
    localStorage.setItem("badshop.welcome", "1");
    // Do not set the theme here: reload must use the preference saved by the UI.
  });
  await page.goto(`/?core_port=${core.port}&core_token=${core.token}`);
  await expect(page.getByText("Connected", { exact: true })).toBeVisible();
  const before = (await core.call("session.get")) as Session;
  const artwork = page.locator(".canvas-image");
  await expect(artwork).toBeVisible();
  const source = await artwork.getAttribute("src");
  const artifactId = Object.keys(before.artifacts)[0];
  const bytes = await core.call("artifacts.get", { id: artifactId });
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  await page.getByRole("button", { name: "Preferences", exact: true }).click();
  await page.locator(".theme-card").filter({ has: page.getByText(name, { exact: true }) }).click();
  await expect(page.getByRole("combobox", { name: "Theme", exact: true })).toHaveValue(theme);
  await expect(page.locator("html")).toHaveAttribute("data-theme", theme);
  if (["classic", "xp", "geocities"].includes(theme)) {
    const themeField = page.getByRole("combobox", { name: "Theme", exact: true });
    await expect(themeField.locator("..")).toHaveCSS("display", "flex");
    await expect(themeField.locator("..")).toHaveCSS("align-items", "stretch");
  }
  await page.evaluate(() => document.fonts.ready);
  await page.locator(".theme-grid").screenshot({ path: test.info().outputPath(`theme-${theme}-picker.png`) });
  if (theme === "terminal") {
    const budget = page.getByRole("spinbutton", { name: "Maximum steps per turn" });
    await budget.focus();
    await page.keyboard.press("Tab");
    await page.keyboard.press("Shift+Tab");
    await expect(budget).toBeFocused();
    await expect(budget).not.toHaveCSS("outline-style", "none");
  }
  await page.getByRole("button", { name: "Close settings", exact: true }).click();
  await expect(page.getByRole("button", { name: "Settings", exact: true }).locator("svg")).toHaveAttribute("data-icon-skin", theme);
  await expect(page.getByRole("button", { name: "Replay all steps", exact: true })).toBeDisabled();
  await page.getByRole("button", { name: "Run tool", exact: true }).click();
  await expect(page.getByRole("dialog", { name: "Run a tool", exact: true })).toBeVisible();
  await page.screenshot({ path: test.info().outputPath(`theme-${theme}-tools.png`) });
  // Exercise real form controls and keyboard focus, then cancel without making a step.
  if (theme === "terminal") {
    for (const control of [page.getByRole("button", { name: "Close tools", exact: true }), page.getByLabel("Search tools")]) {
      await control.focus();
      await page.keyboard.press("Tab");
      await page.keyboard.press("Shift+Tab");
      await expect(control).toBeFocused();
      await expect(control).not.toHaveCSS("outline-style", "none");
    }
  }
  await page.getByLabel("Search tools").fill("cutout");
  await page.getByRole("button", { name: /^cutout crop/ }).click();
  const noAI = page.getByRole("dialog", { name: "Run a tool" }).getByLabel("No Ai", { exact: false });
  await noAI.check();
  await noAI.press("Space");
  await expect(noAI).not.toBeChecked();
  await expect(noAI).toBeFocused();
  await expect(noAI).not.toHaveCSS("outline-style", "none");
  await page.screenshot({ path: test.info().outputPath(`theme-${theme}-form.png`) });
  await page.getByRole("button", { name: "Close tools", exact: true }).click();
  expect(((await core.call("session.get")) as Session).steps).toEqual(before.steps);
  await page.getByRole("button", { name: "Materials", exact: true }).click();
  await expect(page.getByRole("dialog", { name: "Materials", exact: true })).toBeVisible();
  await page.screenshot({ path: test.info().outputPath(`theme-${theme}-studio.png`) });
  await page.getByRole("button", { name: "Close materials", exact: true }).click();
  await expect(artwork).toHaveAttribute("src", source!);
  // A theme must not tint, blur or fade the image through any ancestor.
  const effects = await artwork.evaluate(image => {
    const result = [];
    for (let node: Element | null = image; node; node = node.parentElement) {
      const style = getComputedStyle(node);
      if (style.filter !== "none" || style.opacity !== "1" || style.mixBlendMode !== "normal")
        result.push({ node: node.className, filter: style.filter, opacity: style.opacity, blend: style.mixBlendMode });
    }
    return result;
  });
  expect(effects).toEqual([]);
  await expect(artwork).toHaveCSS("image-rendering", "pixelated");
  await page.screenshot({ path: test.info().outputPath(`theme-${theme}-workbench.png`) });
  await page.getByRole("button", { name: "Quick ideas", exact: true }).click();
  await page.screenshot({ path: test.info().outputPath(`theme-${theme}-quick.png`) });
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  await page.getByRole("button", { name: "Preferences", exact: true }).click();
  // Both selectors use the same saved preference.
  await page.getByRole("combobox", { name: "Theme", exact: true }).selectOption("dark");
  await expect(page.getByRole("button", { name: "Close settings", exact: true }).locator("svg")).toHaveAttribute("data-icon-skin", "dark");
  await page.getByRole("combobox", { name: "Theme", exact: true }).selectOption(theme);
  await page.getByRole("combobox", { name: "Motion", exact: true }).selectOption("reduced");
  await page.getByRole("combobox", { name: "Text size", exact: true }).selectOption("130");
  await page.getByRole("combobox", { name: "Interface density", exact: true }).selectOption("compact");
  await page.setViewportSize({ width: 1100, height: 820 });
  await page.reload();
  await expect(page.locator("html")).toHaveAttribute("data-theme", theme);
  await expect(page.locator("html")).toHaveAttribute("data-motion", "reduced");
  await expect(page.locator("html")).toHaveAttribute("data-density", "compact");
  await expect(page.locator("html")).toHaveCSS("font-size", "16.9px");
  await expect(page.getByRole("button", { name: "Settings", exact: true }).locator("svg")).toHaveAttribute("data-icon-skin", theme);
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  await page.getByRole("button", { name: "Preferences", exact: true }).click();
  await expect(page.getByRole("combobox", { name: "Theme", exact: true })).toHaveValue(theme);
  await page.screenshot({ path: test.info().outputPath(`theme-${theme}-scaled-settings.png`) });
  await page.getByRole("button", { name: "Close settings", exact: true }).click();
  expect(await core.call("artifacts.get", { id: artifactId })).toEqual(bytes);
  expect(((await core.call("session.get")) as Session).artifacts).toEqual(
    before.artifacts,
  );
  // Selected rows and their tool results must stay legible in every skin.
  await page.getByRole("button", { name: "History", exact: true }).click();
  await core.call("tools.run", { tool: "info", params: { image: artifactId } });
  const step = page.locator(".step").last();
  await step.click();
  await step.hover();
  await expect(page.locator(".result[open] pre")).toContainText(
    `${before.artifacts[artifactId].width}x${before.artifacts[artifactId].height}`,
  );
  const contrasts = await page.locator(".step.selected, .result[open] pre").evaluateAll(elements => {
    const luminance = (color: string) => {
      const rgb = color.match(/[\d.]+/g)!.slice(0, 3).map(Number).map(value => {
        const channel = value / 255;
        return channel <= 0.04045 ? channel / 12.92 : ((channel + 0.055) / 1.055) ** 2.4;
      });
      return rgb[0] * 0.2126 + rgb[1] * 0.7152 + rgb[2] * 0.0722;
    };
    // Canvas normalizes CSS color-mix()/color(srgb ...) to RGB for the calculation.
    const canvas = document.createElement("canvas");
    canvas.width = canvas.height = 1;
    const ctx = canvas.getContext("2d")!;
    const normalize = (color: string) => {
      ctx.fillStyle = color;
      ctx.fillRect(0, 0, 1, 1);
      return `rgb(${Array.from(ctx.getImageData(0, 0, 1, 1).data).slice(0, 3).join(",")})`;
    };
    return elements.map(element => {
      const style = getComputedStyle(element);
      const foreground = luminance(normalize(style.color));
      const background = luminance(normalize(style.backgroundColor));
      return (Math.max(foreground, background) + 0.05) / (Math.min(foreground, background) + 0.05);
    });
  });
  expect(contrasts).toHaveLength(2);
  expect(Math.min(...contrasts), "Selected step and tool result text contrast").toBeGreaterThanOrEqual(4.5);
  await page.screenshot({ path: test.info().outputPath(`theme-${theme}-selected-step.png`) });
});

test("recorded canvas elements stay transparent and positioned across all nine themes, and arcade primary actions meet contrast", async ({
  page,
  core,
}) => {
  await page.addInitScript(() => {
    localStorage.setItem("badshop.welcome", "1");
    localStorage.setItem("badshop.workspace", "advanced");
  });
  await page.goto(`/?core_port=${core.port}&core_token=${core.token}`);
  await expect(page.getByText("Connected", { exact: true })).toBeVisible();
  const initial = (await core.call("session.get")) as Session;
  const artifactId = Object.keys(initial.artifacts)[0];
  await core.call("tools.run", {
    tool: "text",
    params: { image: artifactId, text: "CAPTION", font: "bundled" },
  });
  const hitArea = page.locator("button.recorded-element").first();
  await expect(hitArea).toBeVisible();

  for (const theme of ["dark", "light", "classic", "xp", "terminal", "geocities", "y2k", "paper", "arcade"]) {
    await page.evaluate((next) => {
      document.documentElement.dataset.theme = next;
    }, theme);
    const computed = await hitArea.evaluate((node) => {
      const style = getComputedStyle(node);
      const before = getComputedStyle(node, "::before");
      const after = getComputedStyle(node, "::after");
      return {
        position: style.position,
        backgroundColor: style.backgroundColor,
        backgroundImage: style.backgroundImage,
        padding: style.padding,
        margin: style.margin,
        beforeContent: before.content,
        afterContent: after.content,
      };
    });
    expect(computed, `recorded-element style in ${theme}`).toEqual({
      position: "absolute",
      backgroundColor: "rgba(0, 0, 0, 0)",
      backgroundImage: "none",
      padding: "0px",
      margin: "0px",
      beforeContent: "none",
      afterContent: "none",
    });
  }

  // Verify arcade primary Share button meets >= 4.5:1 text contrast.
  const arcadeContrast = await page.locator("button.export").evaluate((element) => {
    const luminance = (color: string) => {
      const rgb = color.match(/[\d.]+/g)!.slice(0, 3).map(Number).map((v) => {
        const c = v / 255;
        return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
      });
      return rgb[0] * 0.2126 + rgb[1] * 0.7152 + rgb[2] * 0.0722;
    };
    const style = getComputedStyle(element);
    const fg = luminance(style.color);
    const bg = luminance(style.backgroundColor);
    return (Math.max(fg, bg) + 0.05) / (Math.min(fg, bg) + 0.05);
  });
  expect(arcadeContrast).toBeGreaterThanOrEqual(4.5);
});
