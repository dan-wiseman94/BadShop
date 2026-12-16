import { invoke, isTauri } from "@tauri-apps/api/core";
import { listen } from "@tauri-apps/api/event";
import { open, save } from "@tauri-apps/plugin-dialog";
import { readImage, readText, writeImage, writeText } from "@tauri-apps/plugin-clipboard-manager";
import { Image } from "@tauri-apps/api/image";
import { openUrl, revealItemInDir } from "@tauri-apps/plugin-opener";
import { getCurrentWebview } from "@tauri-apps/api/webview";
import { getCurrentWindow } from "@tauri-apps/api/window";
import type { Connection } from "./types";
import { resolveCoreWsUrl, rpc } from "./rpc";
export const native = isTauri();
async function setCaptureWindowHidden(hidden: boolean) {
  if (!native) return;
  const window = getCurrentWindow();
  if (hidden) await window.hide();
  else { await window.show(); await window.setFocus(); }
}
export async function captureScreen() {
  await setCaptureWindowHidden(true);
  try {
    await new Promise(resolve => setTimeout(resolve, 400));
    return await rpc.request("media.capture");
  } finally { await setCaptureWindowHidden(false); }
}
const closeConfirmers = new Set<() => Promise<boolean>>();
let nativeCloseListener: Promise<() => void> | null = null;
export const onCloseRequested = (confirm: () => Promise<boolean>) => {
  if (!native) return Promise.resolve(() => {});
  closeConfirmers.add(confirm);
  if (!nativeCloseListener) {
    nativeCloseListener = getCurrentWindow()
      .onCloseRequested(async (event) => {
        try {
          for (const check of [...closeConfirmers]) {
            if (!(await check())) {
              event.preventDefault();
              return;
            }
          }
        } catch {
          event.preventDefault();
        }
      })
      .catch((error) => {
        nativeCloseListener = null;
        throw error;
      });
  }
  return nativeCloseListener.then(() => () => {
    closeConfirmers.delete(confirm);
  });
};
export const android = import.meta.env.MODE === "android";
export const hostedUrl = android ? undefined : import.meta.env.VITE_BADSHOP_CORE_URL?.trim();
export const chooseServer = android || (import.meta.env.MODE === "pwa" && !hostedUrl);
export class SignInRequired extends Error {}
let manualConnection: Connection | undefined;

export function signIn(endpoint: string, token: string) {
  const url = resolveCoreWsUrl({ url: hostedUrl || endpoint, token: "" });
  if (!token.trim()) throw new Error("Enter your server token.");
  if (chooseServer) {
    if (!url.startsWith("wss://") || url.includes("?"))
      throw new Error("Use the HTTPS or WSS server address without a query string.");
    // Never take an operator-selected server or its token from an incoming link.
    manualConnection = { url, token: token.trim(), hosted: true };
  } else {
    sessionStorage.setItem(`badshop.hosted.core_token:${url}`, token.trim());
  }
}

export async function getConnection(): Promise<Connection> {
  if (native) return invoke<Connection>("core_connection");
  if (
    import.meta.env.DEV &&
    ["127.0.0.1", "localhost"].includes(location.hostname)
  ) {
    const query = new URLSearchParams(location.search);
    const port = Number(query.get("core_port"));
    const token = query.get("core_token");
    if (port > 0 && port < 65536 && token) return { port, token };
  }
  if (chooseServer) {
    if (!manualConnection) throw new SignInRequired();
    return manualConnection;
  }
  return resolveHostedConnection({ VITE_BADSHOP_CORE_URL: hostedUrl });
}

export function resolveHostedConnection(env: Pick<ImportMetaEnv, "VITE_BADSHOP_CORE_URL">): Connection {
  const configured = env.VITE_BADSHOP_CORE_URL?.trim();
  if (!configured) throw new Error(
    "Open badshop in the desktop app. Browser development requires a local core connection.",
  );
  const url = resolveCoreWsUrl({ url: configured, token: "" });
  const key = `badshop.hosted.core_token:${url}`;
  const page = new URL(location.href);
  const hash = new URLSearchParams(page.hash.slice(1));
  const supplied = hash.get("core_token");
  if (supplied !== null) {
    hash.delete("core_token");
    page.hash = hash.toString();
    history.replaceState(history.state, "", page);
    if (supplied) sessionStorage.setItem(key, supplied);
  }
  const token = supplied || sessionStorage.getItem(key);
  if (!token) throw new SignInRequired("Provide a hosted core token in the page URL fragment (#core_token=…).");
  return { url, token, hosted: true };
}

export function forgetHostedTokens() {
  manualConnection = undefined;
  for (const key of Object.keys(sessionStorage)) {
    if (key.startsWith("badshop.hosted.core_token:")) sessionStorage.removeItem(key);
  }
}

export function downloadBlob(blob: Blob, filename: string) {
  if (android) {
    if (!window.BadShopSave) throw new Error("Update Android System WebView to save files.");
    return blob.arrayBuffer().then(bytes => {
      window.BadShopSave!.postMessage(filename);
      window.BadShopSave!.postMessage(bytes);
    }).catch(() => window.alert("Could not prepare this download. Try a smaller file."));
    return;
  }
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.style.display = "none";
  document.body.appendChild(link);
  try {
    link.click();
  } finally {
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
}
export const onCoreStatus = (
  handler: (data: Connection & { state: string; attempt?: number }) => void,
) =>
  native
    ? listen<Connection & { state: string; attempt?: number }>(
        "core-status",
        (event) => handler(event.payload),
      )
    : Promise.resolve(() => {});
export const onFileDrop = (handler: (paths: string[]) => void) =>
  native
    ? getCurrentWebview().onDragDropEvent((event) => {
        if (event.payload.type === "drop") handler(event.payload.paths);
      })
    : Promise.resolve(() => {});
export async function pickImages() {
  if (!native) return null;
  return open({
    multiple: true,
    filters: [
      {
        name: "Images, clips and pages",
        extensions: ["png", "jpg", "jpeg", "gif", "webp", "bmp", "tif", "tiff", "avif", "heic", "heif", "pdf", "mp4", "mov", "mkv", "webm", "avi", "m4v", "mpeg", "mpg", "ts", "ogv", "wmv", "flv"],
      },
    ],
  });
}
export async function projectPath(
  saving: boolean,
  recipe = false,
): Promise<string | null> {
  if (!native)
    return window.prompt(
      saving ? "Save to an absolute file path" : "Open an absolute file path",
    );
  const filters = [
    {
      name: recipe ? "Recipe" : "badshop session",
      extensions: [recipe ? "json" : "badshop"],
    },
  ];
  return saving
    ? save({
        filters,
        defaultPath: recipe ? "recipe.json" : "Untitled.badshop",
      })
    : (open({ filters, multiple: false }) as Promise<string | null>);
}
export async function pickFolder() {
  return native
    ? open({ directory: true, multiple: false })
    : window.prompt("Absolute output folder");
}
export async function chooseMediaFile(kind: "video" | "document"): Promise<string | null> {
  if (!native) return window.prompt(`Absolute ${kind === "video" ? "video or GIF" : "PDF or scanned image"} path`);
  return open({ multiple: false, title: kind === "video" ? "Choose a clip" : "Choose a document or scan", filters: [{
    name: kind === "video" ? "Video / GIF" : "Document / scan",
    extensions: kind === "video" ? ["mp4", "mov", "mkv", "webm", "avi", "gif"] : ["pdf", "png", "jpg", "jpeg", "tiff", "webp"],
  }] });
}
export async function chooseCollectionFolder(): Promise<string | null> {
  return native ? open({ directory: true, multiple: false, title: "Choose an image collection to index" })
    : window.prompt("Absolute folder to index for images");
}
export async function packPath(saving: boolean): Promise<string | null> {
  if (!native) return window.prompt(saving ? "Absolute path to save asset pack" : "Absolute asset pack path");
  const filters = [{ name: "badshop asset pack", extensions: ["badpack", "zip"] }];
  return saving ? save({ filters, defaultPath: "My assets.badpack" }) : open({ filters, multiple: false });
}
export async function copyText(text: string) {
  if (native) await writeText(text);
  else await navigator.clipboard.writeText(text);
}
/** Start browser clipboard.write during the click gesture; image data may arrive later. */
export async function copyImage(png: Promise<string>) {
  const bytes = png.then(data => Uint8Array.from(atob(data), c => c.charCodeAt(0)));
  if (native) {
    const image = await Image.fromBytes(await bytes);
    try { await writeImage(image); }
    finally { await image.close(); }
  } else {
    await navigator.clipboard.write([new ClipboardItem({ "image/png": bytes.then(data => new Blob([data], { type: "image/png" })) })]);
  }
}

/** Used only after the isolated native harness has explicitly enabled its probe. */
export async function verifyImageClipboard(): Promise<boolean> {
  const pixels = new Uint8ClampedArray([255, 0, 0, 255, 0, 255, 0, 255, 0, 0, 255, 255, 0, 0, 0, 0]);
  const canvas = document.createElement("canvas"); canvas.width = 2; canvas.height = 2;
  canvas.getContext("2d")!.putImageData(new ImageData(pixels, 2, 2), 0, 0);
  try {
    await copyImage(Promise.resolve(canvas.toDataURL("image/png").split(",")[1]));
    const actual = await readImage();
    try {
      const size = await actual.size();
      const rgba = await actual.rgba();
      if (size.width !== 2 || size.height !== 2 || rgba.length !== pixels.length || rgba.some((v, i) => v !== pixels[i]))
        throw new Error("Native clipboard did not preserve image pixels");
      return true;
    } finally { await actual.close(); }
  } finally { await writeText(""); }
}
export async function reveal(path: string) {
  if (native) await revealItemInDir(path);
}
export async function openLink(url: string) {
  if (/^https?:\/\//i.test(url)) {
    if (native) await openUrl(url);
    else window.open(url, "_blank", "noopener,noreferrer");
  }
}
export async function restart() {
  if (native) await invoke("core_restart");
  else location.reload();
}
export async function diagnostics() {
  return native
    ? invoke<string>("diagnostics")
    : "Browser development mode. Native core diagnostics are available in the desktop app.";
}
export async function clipboardText(): Promise<string> {
  if (!native) return "";
  try {
    return (await readText()) ?? "";
  } catch {
    return "";
  }
}
const MAX_CLIPBOARD_SIDE = 16384;
const MAX_CLIPBOARD_PIXELS = 64_000_000;
export async function clipboardImage(): Promise<Blob> {
  const image = await readImage();
  try {
    const { width, height } = await image.size();
    if (
      width <= 0 ||
      height <= 0 ||
      width > MAX_CLIPBOARD_SIDE ||
      height > MAX_CLIPBOARD_SIDE ||
      width * height > MAX_CLIPBOARD_PIXELS
    ) {
      throw new Error("Clipboard image exceeds the 64 MP desktop paste limit. Save it to a file and import instead.");
    }
    const rgba = await image.rgba();
    const canvas = document.createElement("canvas");
    canvas.width = width;
    canvas.height = height;
    canvas
      .getContext("2d")!
      .putImageData(
        new ImageData(new Uint8ClampedArray(rgba), width, height),
        0,
        0,
      );
    return await new Promise((resolve, reject) =>
      canvas.toBlob(
        (blob) =>
          blob
            ? resolve(blob)
            : reject(new Error("Could not read clipboard image.")),
        "image/png",
      ),
    );
  } finally {
    await image.close();
  }
}
