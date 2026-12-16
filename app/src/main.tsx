import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { QueryClientProvider } from "@tanstack/react-query";
import { queries } from "./data";
import App from "./App";
import { FeatureBoundary } from "./components/FeatureBoundary";
import { installFallbackCloseGuard } from "./sessionActions";
import "./style.css";
import { android, chooseServer, hostedUrl, native } from "./native";
import "./phone.css";

if (!android && !native && (chooseServer || hostedUrl)) {
  const manifest = document.createElement("link");
  manifest.rel = "manifest";
  manifest.href = "/manifest.webmanifest";
  document.head.append(manifest);
  if (import.meta.env.PROD && "serviceWorker" in navigator)
    void navigator.serviceWorker.register("/hosted-worker.js").catch(() => {
      console.warn("BadShop offline connection help is unavailable.");
    });
}
installFallbackCloseGuard();
createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <QueryClientProvider client={queries}>
      <FeatureBoundary name="Workspace"><App /></FeatureBoundary>
    </QueryClientProvider>
  </StrictMode>,
);
