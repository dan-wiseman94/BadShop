interface Window {
  BadShopSave?: { postMessage(message: ArrayBuffer | string): void };
}
interface ImportMetaEnv {
  readonly VITE_BADSHOP_CORE_URL?: string;
}
