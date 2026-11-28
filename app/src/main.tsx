import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { QueryClientProvider } from "@tanstack/react-query";
import { queries } from "./data";
import App from "./App";
import { FeatureBoundary } from "./components/FeatureBoundary";
import { installFallbackCloseGuard } from "./sessionActions";
import "./style.css";
installFallbackCloseGuard();
createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <QueryClientProvider client={queries}>
      <FeatureBoundary name="Workspace"><App /></FeatureBoundary>
    </QueryClientProvider>
  </StrictMode>,
);
