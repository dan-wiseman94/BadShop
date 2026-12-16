import { CanvasPlacementContext, type CanvasPlacement } from "./canvasPlacement";
import { Button } from "./components/Button";
import { ThemeIcon } from "./components/ThemeIcon";
import { useCallback, useEffect, useRef, useState } from "react";
import { useShallow } from "zustand/react/shallow";
import {
  ChevronDown,
  Plus,
  AlertTriangle,
  X,
  Copy,
  RefreshCw,
  FileJson,
  ClipboardPaste,
} from "lucide-react";
import { Chat } from "./components/Chat";
import { HostedLogin } from "./components/HostedLogin";
import { ON_DEVICE } from "./constants";
import { Viewer } from "./components/Viewer";
import { Timeline, ToolPalette } from "./components/Timeline";
import { Settings, Welcome } from "./components/Settings";
import { ErrorNotice } from "./components/ErrorNotice";
import { FeatureBoundary } from "./components/FeatureBoundary";
import { ManualTools, manualChoices } from "./components/ManualTools";
import { Versions } from "./components/Versions";
import { Studio, type MaterialDestination, type MaterialTarget } from "./components/Studio";
import { QuickStart, type QuickDraftHandle } from "./components/QuickStart";
import { ProjectHome } from "./components/ProjectHome";
import { LocalMedia, type MediaInput } from "./components/LocalMedia";
import { ImportSources } from "./components/ImportSources";
import { sourceCard } from "./sourceCard";
import { SaveChangesDialog, useSessionActions } from "./sessionActions";
import { usePaneLayout } from "./layout";
import { action, importBlob, queries, readImportData, reconnectCore, run, startCore, useCoreQuery, useSession } from "./data";
import { rpc } from "./rpc";
import { outputSelection, useCanvasArtifact, useUI } from "./store";
import {
  android,
  chooseServer,
  hostedUrl,
  clipboardImage,
  clipboardText,
  copyText,
  diagnostics,
  downloadBlob,
  forgetHostedTokens,
  native,
  onFileDrop,
  pickImages,
  projectPath,
  restart,
} from "./native";
import { reportNativeReadiness } from "./nativeReadiness";
import type { ApprovalMode, Session } from "./types";
import { readPreference, savePreference, useReducedMotion } from "./appearance";
import { useUpdates, UpdateProgress } from "./updates";
import "./themes.css";
import "98.css";
import "xp.css/dist/XP.css";
import "./vendor/nes-buttons.css";
import "terminal.css/dist/terminal.css";
import "./classic.css";
import "./vendor/aqua-button.css";
import "./era-controls.css";
function mediaKind(name: string): MediaInput["kind"] | null {
  if (/\.(pdf|tiff?)$/i.test(name)) return "document";
  return /\.(mp4|mov|mkv|webm|avi|m4v|mpeg|mpg|ts|ogv|wmv|flv)$/i.test(name) ? "video" : null;
}
function Resizer({
  side,
  onResize,
  value,
  maximum,
  onReset,
}: {
  side: "left" | "right";
  onResize: (delta: number) => void;
  value: number;
  maximum: number;
  onReset: () => void;
}) {
  const start = useRef(0);
  return (
    <div
      className="resizer"
      role="separator"
      aria-label={`Resize ${side === "left" ? "chat" : "steps"} pane`}
      aria-orientation="vertical"
      aria-valuenow={Math.round(value)}
      aria-valuemin={side === "left" ? 260 : 270}
      aria-valuemax={Math.round(maximum)}
      tabIndex={0}
      onDoubleClick={onReset}
      onKeyDown={(event) => {
        if (["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) event.preventDefault();
        if (event.key === "ArrowLeft") onResize(side === "left" ? -16 : 16);
        if (event.key === "ArrowRight") onResize(side === "left" ? 16 : -16);
        if (event.key === "Home") onResize((side === "left" ? 260 : 270) - value);
        if (event.key === "End") onResize(maximum - value);
      }}
      onPointerDown={(event) => {
        start.current = event.clientX;
        event.currentTarget.setPointerCapture(event.pointerId);
      }}
      onPointerMove={(event) => {
        if (!event.currentTarget.hasPointerCapture(event.pointerId)) return;
        const delta = event.clientX - start.current;
        start.current = event.clientX;
        onResize(side === "left" ? delta : -delta);
      }}
    >
      <span />
    </div>
  );
}
export default function App() {
  const { data: session, error: sessionError } = useSession();
  const canvas = useCanvasArtifact(session);
  const canvasMeta = canvas.id ? session?.artifacts[canvas.id] : undefined;
  const canvasOriginal = canvasMeta?.original_id ? session?.artifacts[canvasMeta.original_id] : undefined;
  const animatedCanvas = (canvasMeta?.frames ?? 1) > 1 || (canvasOriginal?.frames ?? 1) > 1;
  const { data: profiles } = useCoreQuery("providers.list");
  const ui = useUI(useShallow(({ chatDraft: _draft, setChatDraft: _setDraft, ...state }) => state));
  const chatDraft = useUI((state) => state.chatDraft);
  const reducedMotion = useReducedMotion(ui.motion);
  useEffect(() => {
    document.documentElement.dataset.density = ui.density;
    document.documentElement.dataset.motion = reducedMotion ? "reduced" : "full";
    document.documentElement.style.fontSize = `${(13 * ui.textScale) / 100}px`;
  }, [ui.density, ui.textScale, reducedMotion]);
  const [attachments, setAttachments] = useState<string[]>([]);
  const { workbench, widths, resize, reset, contentWidth } = usePaneLayout();
  const quickDraft = useRef<QuickDraftHandle>(null);
  const [shareRequest, setShareRequest] = useState(0);
  const projectUploadInput = useRef<HTMLInputElement>(null);
  const canvasPlacement = useRef<CanvasPlacement | null>(null);
  const inspectorDraft = useRef<() => Promise<boolean>>(null);
  const manualDraft = useRef<() => Promise<boolean>>(null);
  const beforeChangingProject = useCallback(async (intent?: "share" | "save" | "copy") => {
    if (intent && quickDraft.current?.dirty) {
      setCompactPane(quickDraft.current.inspector ? "steps" : "left");
    }
    return (await quickDraft.current?.leave(intent) ?? true) &&
      (await inspectorDraft.current?.() ?? true) && (await manualDraft.current?.() ?? true);
  }, []);
  const { data: settings } = useCoreQuery("settings.get");
  const hostedMode = Boolean(settings?.hosted_mode);
  const downloadProject = useCallback(async (cleanCopy = false, expectedRevision?: number) => {
    const archive = await rpc.archive("session.download", {
      clean_copy: cleanCopy,
      ...(expectedRevision !== undefined ? { expected_revision: expectedRevision } : {}),
    });
    downloadBlob(archive.blob, archive.filename);
    if (!android) useUI.getState().set({ notice: `Download requested: ${archive.filename}. Check your browser downloads.` });
    return true;
  }, []);
  const hostedSave = useCallback(
    (_as: boolean, expected?: Session, cleanCopy = false) =>
      downloadProject(cleanCopy, expected?.document_revision),
    [downloadProject],
  );
  const documents = useSessionActions(beforeChangingProject, hostedMode ? hostedSave : undefined);
  const updates = useUpdates(() => documents.request({ kind: "close" }), settings?.no_remote ?? true);
  const updateModalOpen = updates.phase === "downloading" || updates.phase === "confirming" || updates.phase === "installing";
  const [welcome, setWelcome] = useState(() => !readPreference("welcome", ""));
  // Existing users keep their workbench; first-time users begin with quick ideas.
  const [workspace, setWorkspace] = useState(() => readPreference("workspace", readPreference("welcome", "") ? "advanced" : "quick"));
  const [history, setHistory] = useState(false);
  const [aiOpen, setAiOpen] = useState<boolean | null>(null);
  const [taskVisible, setTaskVisible] = useState(true);
  const [toolChoice, setToolChoice] = useState<(typeof manualChoices)[number] | null>(null);
  const [paletteSearch, setPaletteSearch] = useState("");
  const showAI = (aiOpen ?? !!(session?.provider_profile_id || session?.scripted_provider)) || !!session?.turn_running || !!session?.pending_approvals.length;
  const showTask = !!toolChoice && taskVisible;
  const [historyView, setHistoryView] = useState(false);
  const selectedLayout = session?.steps.find(step => step.id === ui.selectedStep && step.tool === "layout" &&
    (step.outputs.length || step.previous_outputs?.length));
  const layoutInspector = workspace === "advanced" && !historyView ? selectedLayout : undefined;
  const [{ width: viewportWidth, height: viewportHeight }, setViewport] = useState(() => ({
    width: window.innerWidth, height: window.innerHeight,
  }));
  useEffect(() => {
    const update = () => setViewport({ width: window.innerWidth, height: window.innerHeight });
    window.addEventListener("resize", update);
    return () => window.removeEventListener("resize", update);
  }, []);
  const compact = viewportWidth < 900 || (ui.textScale >= 150 && viewportHeight < 700);
  const materialsCompact = compact || viewportHeight < 660;
  const split = !compact && viewportWidth < 1200;
  const [compactPane, setCompactPane] = useState<"canvas" | "left" | "steps">(() => workspace === "quick" ? "left" : "canvas");
  const [settingsSection, setSettingsSection] = useState<"providers" | "updates">();
  const openProviders = () => {
    setSettingsSection("providers");
    ui.set({ settingsOpen: true });
  };
  const chooseWorkspace = (value: string) => { setWorkspace(value); savePreference("workspace", value); };
  const switchWorkspace = async (next: "quick" | "advanced") => {
    if (next === workspace) {
      if (next === "quick") setCompactPane("left");
      return;
    }
    const recorded = quickDraft.current?.recordedStepId;
    if ((!recorded || quickDraft.current?.creating) && !(await beforeChangingProject())) return;
    if (recorded && !(await inspectorDraft.current?.() ?? true)) return;
    if (recorded && !(await manualDraft.current?.() ?? true)) return;
    if (next === "advanced" && recorded) {
      const producer = session?.steps.find(step => !!canvas.id && step.outputs.includes(canvas.id));
      ui.set({ selectedStep: recorded, selectedArtifact: ui.selectedArtifact ??
        (producer ? outputSelection(producer, canvas.id!) : canvas.id) });
    }
    setHistoryView(false);
    chooseWorkspace(next);
    setCompactPane(next === "quick" ? "left" : recorded ? "steps" : "canvas");
  };
  const openPalette = (search = "") => {
    setPaletteSearch(search);
    ui.set({ paletteOpen: true });
  };
  const [menu, setMenu] = useState(false);
  const [homeOpen, setHomeOpen] = useState(false);
  const [studioOpen, setStudioOpen] = useState(false);
  const [studioMounted, setStudioMounted] = useState(false);
  const [materialDestination, setMaterialDestination] = useState<MaterialDestination>();
  function openMaterials(target: MaterialTarget | null = null, destination?: MaterialDestination) {
    setMaterialTarget(target);
    setMaterialDestination(destination);
    setStudioMounted(true);
    setStudioOpen(true);
    if (!materialsCompact) setCompactPane("left");
  }
  const dockMaterials = studioOpen && !materialsCompact && !documents.pending;
  const hasLeftPane = workspace === "quick" || showAI || showTask || dockMaterials;
  const currentPane = ui.pick || ui.canvasDraft || (compactPane === "left" && !hasLeftPane) ||
    (compactPane === "steps" && workspace === "quick" && !history) ? "canvas" : compactPane;
  const [materialTarget, setMaterialTarget] = useState<MaterialTarget | null>(null);
  const [versionsOpen, setVersionsOpen] = useState(false);
  const [importedImage, setImportedImage] = useState<{ id: string; generation: number } | null>(null);
  const [pendingImports, setPendingImports] = useState(0);
  const [importOpen, setImportOpen] = useState(false);
  const [mediaInputs, setMediaInputs] = useState<(MediaInput & { id: string })[]>([]);
  const [mediaBusy, setMediaBusy] = useState(false);
  const [importProgress, setImportProgress] = useState<{ completed: number; total: number } | null>(null);
  const cancelImports = useRef(false);
  const importingBatch = useRef(false);
  const [ideaDrafts, setIdeaDrafts] = useState<{ id: string; text: string; generation: number }[]>([]);
  const consumeIdeaDraft = useCallback((id: string) => {
    setIdeaDrafts((previous) => previous.filter((draft) => draft.id !== id));
  }, []);
  const [newSessionOpen, setNewSessionOpen] = useState(false);
  const [restoredDismissed, setRestoreDismissed] = useState(false);
  const [dragging, setDragging] = useState(false);
  const fileInput = useRef<HTMLInputElement>(null);
  const previousSession = useRef<string | undefined>(undefined);
  const sessionMenu = useRef<HTMLDivElement>(null);
  useEffect(() => startCore(), []);
  useEffect(() => {
    if (!native) return;
    let current = true;
    void reportNativeReadiness(
      {
        ready: ui.status === "ready" && Boolean(session?.id) && Boolean(profiles) && !sessionError,
        sessionId: session?.id ?? "",
        revision: session?.document_revision ?? 0,
        unsaved: session?.unsaved_changes ?? false,
        welcome,
        closePending: Boolean(documents.pending),
      },
      () => current,
    ).catch((error) => console.error("Native readiness probe failed", error));
    return () => {
      current = false;
    };
  }, [
    ui.status,
    session?.id,
    session?.document_revision,
    session?.unsaved_changes,
    sessionError,
    !!profiles,
    welcome,
    documents.pending,
  ]);
  useEffect(() => {
    if (previousSession.current && previousSession.current !== session?.id) {
      setAttachments([]);
      const state = useUI.getState();
      const sel = state.selectedArtifact;
      const valid = typeof sel === "string"
        ? !!session?.artifacts[sel]
        : !!sel && !!session?.steps.some((step) => step.invocation_id === sel.invocationId);
      if (!valid) {
        const finalStep = session?.steps.slice().reverse().find((step) => step.status === "done" && step.outputs.length);
        state.set({ selectedStep: finalStep?.id ?? null, selectedArtifact: finalStep ? outputSelection(finalStep) : null });
      }
    }
    previousSession.current = session?.id;
  }, [session?.id]);
  useEffect(() => {
    setAttachments([]);
    setIdeaDrafts([]);
    setMediaInputs([]);
    setImportOpen(false);
    cancelImports.current = true;
  }, [ui.documentGeneration]);
  useEffect(() => {
    if (!session) return;
    setAttachments((previous) => {
      const valid = previous.filter((id) => session.artifacts[id]);
      return valid.length === previous.length ? previous : valid;
    });
  }, [session?.artifacts]);
  useEffect(() => {
    const media = matchMedia("(prefers-color-scheme: dark)");
    const apply = () =>
      (document.documentElement.dataset.theme =
        ui.theme === "system" ? (media.matches ? "dark" : "light") : ui.theme);
    apply();
    media.addEventListener("change", apply);
    return () => media.removeEventListener("change", apply);
  }, [ui.theme]);
  const addPath = useCallback(
    async (path: string) => {
      if (path.toLowerCase().endsWith(".badshop")) {
        return documents.request({ kind: "open", path });
      }
      const kind = mediaKind(path);
      if (kind) {
        setMediaInputs(previous => [...previous, { id: crypto.randomUUID(), kind, path }]);
        return true;
      }
      setPendingImports(count => count + 1);
      try {
        const result = await action("artifacts.import", { path });
        setAttachments((previous) => [...previous, result.working.id]);
        useUI.getState().set({ selectedArtifact: result.working.id });
        setImportedImage({ id: result.working.id, generation: useUI.getState().documentGeneration });
        return true;
      } finally { setPendingImports(count => count - 1); }
    },
    [documents.request],
  );
  const addBlob = useCallback(async (blob: Blob, name?: string) => {
    const kind = mediaKind(name ?? "");
    if (kind && blob instanceof File) {
      setMediaInputs(previous => [...previous, { id: crypto.randomUUID(), kind, file: blob }]);
      return;
    }
    setPendingImports(count => count + 1);
    try {
      const result = await importBlob(blob, name);
      setAttachments((previous) => [...previous, result.working.id]);
      useUI.getState().set({ selectedArtifact: result.working.id });
      setImportedImage({ id: result.working.id, generation: useUI.getState().documentGeneration });
    } finally { setPendingImports(count => count - 1); }
  }, []);
  const importBatch = useCallback(async (files: (string | File)[]) => {
    if (importingBatch.current) throw new Error("Wait for the current import or cancel it first.");
    importingBatch.current = true;
    cancelImports.current = false;
    setImportProgress({ completed: 0, total: files.length });
    try {
      for (let i = 0; i < files.length && !cancelImports.current; i++) {
        const file = files[i];
        if (typeof file === "string") {
          if (!(await addPath(file))) break;
        } else await addBlob(file, file.name);
        setImportProgress({ completed: i + 1, total: files.length });
      }
    } finally { importingBatch.current = false; setImportProgress(null); }
  }, [addPath, addBlob]);
  const importImages = useCallback(() => {
    if (native)
      run(async () => {
        const paths = await pickImages();
        await importBatch(paths ?? []);
      });
    else fileInput.current?.click();
  }, [importBatch]);
  useEffect(() => {
    let disposed = false;
    const unlisten = onFileDrop((paths) =>
      run(async () => {
        await importBatch(paths);
      }),
    );
    void unlisten.then((fn) => {
      if (disposed) fn();
    });
    return () => {
      disposed = true;
      void unlisten.then((fn) => fn());
    };
  }, [importBatch]);
  const save = useCallback((as = false, cleanCopy = false, browserCopy = false) => run(async () => {
    if (useUI.getState().status !== "ready")
      throw new Error("Wait for the core to reconnect before changing or saving the session.");
    if (!(await beforeChangingProject("save"))) return false;
    return browserCopy ? downloadProject(cleanCopy) : documents.save(as, undefined, cleanCopy);
  }), [beforeChangingProject, documents.save, downloadProject]);
  const openProjectAction = useCallback(() => {
    if (hostedMode) {
      projectUploadInput.current?.click();
      return;
    }
    run(documents.open);
  }, [documents.open, hostedMode]);
  const requestShare = useCallback(() => {
    run(async () => {
      if (!(await beforeChangingProject("share"))) return;
      setCompactPane("canvas");
      setShareRequest(value => value + 1);
    });
  }, [beforeChangingProject]);
  useEffect(() => {
    if (!menu) return;
    const closeOutside = (event: PointerEvent) => {
      if (!sessionMenu.current?.contains(event.target as Node)) setMenu(false);
    };
    document.addEventListener("pointerdown", closeOutside);
    return () => document.removeEventListener("pointerdown", closeOutside);
  }, [menu]);
  const importSourceCard = useCallback(async (text: string) => {
    const params = sourceCard(text);
    if (!params) throw new Error("Invalid browser source card.");
    const current = queries.getQueryData<Session>(["session.get"]);
    if (!current) throw new Error("Open a project before adding a picture.");
    const generation = useUI.getState().documentGeneration;
    const result = await action("materials.acquire", { params, expected_revision: current.document_revision });
    if (useUI.getState().documentGeneration === generation) {
      setAttachments((previous) => [...new Set([...previous, result.working.id])]);
      useUI.getState().set({ selectedArtifact: result.working.id, notice: "Picture added to Materials." });
    }
  }, []);
  useEffect(() => {
    const handler = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        if (event.defaultPrevented) return;
        if (documents.pending) {
          documents.cancel();
          return;
        }
        setNewSessionOpen(false);
        setStudioOpen(false);
        setHomeOpen(false);
        if (useUI.getState().pick) {
          useUI.getState().set({ pick: null });
          return;
        }
        useUI.getState().set({ settingsOpen: false, paletteOpen: false, pick: null });
        setMenu(false);
      }
      if (document.querySelector('[aria-modal="true"], dialog:modal')) return;
      const target = event.target instanceof HTMLElement ? event.target : null;
      if (native && (event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "v"
        && !target?.closest("input, textarea, select") && !target?.isContentEditable) {
        // WebKit does not dispatch an image paste event from a focused button/canvas.
        // Use the native clipboard there; editable controls keep their normal paste.
        event.preventDefault();
        run(async () => {
          const text = await clipboardText();
          if (text.includes('"badshop_source"')) {
            await importSourceCard(text);
            return;
          }
          await addBlob(await clipboardImage());
        });
      }
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "s") {
        event.preventDefault();
        save(event.shiftKey);
      }
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "o") {
        event.preventDefault();
        openProjectAction();
      }
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [save, openProjectAction, documents.pending, documents.cancel, addBlob, importSourceCard]);
  useEffect(() => {
    if (!ui.notice) return;
    const timer = setTimeout(() => useUI.getState().set({ notice: null }), 6000);
    return () => clearTimeout(timer);
  }, [ui.notice]);
  const paste = (event: React.ClipboardEvent) => {
    const text = event.clipboardData.getData("text/plain");
    if (text.includes('"badshop_source"')) {
      const target = event.target;
      const inComposer = target instanceof HTMLElement && !!target.closest(".composer");
      if (!inComposer && target instanceof HTMLElement && (target.closest("input, textarea, select") || target.isContentEditable)) return;
      event.preventDefault();
      event.stopPropagation();
      run(() => importSourceCard(text));
      return;
    }
    const images = Array.from(event.clipboardData.files).filter((file) => file.type.startsWith("image/"));
    if (images.length) {
      event.preventDefault();
      event.stopPropagation();
      run(async () => {
        for (const image of images) await addBlob(image, image.name);
      });
    }
  };
  useEffect(() => {
    if (ui.pick) return;
    const dialog = document.querySelector<HTMLElement>('[role="dialog"]');
    if (!dialog) return;
    const previous = document.activeElement as HTMLElement | null;
    const focusable = () =>
      Array.from(
        dialog.querySelectorAll<HTMLElement>(
          'button:not(:disabled),summary,input:not(:disabled),textarea:not(:disabled),select:not(:disabled),a[href],[tabindex="0"]',
        ),
      ).filter((node) => {
        if (!node.getClientRects().length) return false;
        for (let details = node.closest("details:not([open])"); details; details = details.parentElement?.closest("details:not([open])") ?? null) {
          if (!Array.from(details.children).find(child => child.tagName === "SUMMARY")?.contains(node)) return false;
        }
        return true;
      });
    focusable()[0]?.focus();
    const trap = (event: KeyboardEvent) => {
      if (event.key !== "Tab" || document.querySelector("dialog:modal")) return;
      const nodes = focusable();
      const first = nodes[0];
      const last = nodes.at(-1);
      if (event.shiftKey && (document.activeElement === first || !dialog.contains(document.activeElement))) {
        event.preventDefault();
        last?.focus();
      } else if (
        !event.shiftKey &&
        (document.activeElement === last || !dialog.contains(document.activeElement))
      ) {
        event.preventDefault();
        first?.focus();
      }
    };
    document.addEventListener("keydown", trap);
    return () => {
      document.removeEventListener("keydown", trap);
      previous?.focus();
    };
  }, [
    ui.settingsOpen,
    ui.paletteOpen,
    welcome,
    ui.status,
    ui.pick,
    newSessionOpen,
    documents.pending,
    studioOpen,
    updateModalOpen,
    homeOpen,
    mediaInputs[0]?.id,
    importOpen,
  ]);
  const closeWelcome = (workspace: "quick" | "advanced") => {
    chooseWorkspace(workspace);
    savePreference("welcome", "1");
    setWelcome(false);
  };
  const disconnected = ui.status === "failed" || ui.status === "disconnected" || ui.status === "signin";
  if (!native && (chooseServer || hostedUrl) && disconnected && !session)
    return <HostedLogin error={ui.error} />;
  const wakeupMessage = ui.waking && ui.status !== "ready" && ui.status !== "failed"
    ? "Waking up processing server…" : null;
  return (
    <div
      className="app"
      onPaste={paste}
      onDragOver={(event) => {
        event.preventDefault();
        setDragging(true);
      }}
      onDragLeave={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget as Node)) setDragging(false);
      }}
      onDrop={(event) => {
        event.preventDefault();
        setDragging(false);
        if (native) return;
        const files = Array.from(event.dataTransfer.files);
        run(async () => {
          await importBatch(files);
        });
      }}
    >
      <header className="app-header">
        <div className="brand">
          badshop<span>✱</span>
        </div>
        <button disabled={ui.status !== "ready"} onClick={() => setHomeOpen(true)}>Projects</button>
        <div className="session-menu" ref={sessionMenu}>
          <button
            className="session-name"
            aria-expanded={menu}
            aria-controls="session-actions"
            onClick={() => setMenu(!menu)}
          >
            <span className="session-label">{session?.name ?? "Untitled"}</span>
            {session?.unsaved_changes && (
              <span className="unsaved-dot" aria-hidden="true" title="Unsaved changes">
                ●
              </span>
            )}
            <ChevronDown size={14} />
          </button>
          {menu && (
            <div className="dropdown" id="session-actions">
              <Button
                disabled={ui.status !== "ready" || session?.turn_running}
                onClick={() => {
                  setMenu(false);
                  setNewSessionOpen(true);
                }}
                label="New session"
                icon={Plus}
                iconSize={15}
              />
              <button
                disabled={ui.status !== "ready" || session?.turn_running}
                onClick={() => {
                  setMenu(false);
                  openProjectAction();
                }}
              >
                <ThemeIcon name="open" size={16} />
                {hostedMode ? "Upload project…" : "Open session"}<kbd>Ctrl O</kbd>
              </button>
              {!hostedMode && !native && (
                <button
                  disabled={ui.status !== "ready" || session?.turn_running}
                  onClick={() => {
                    setMenu(false);
                    projectUploadInput.current?.click();
                  }}
                >
                  <ThemeIcon name="open" size={16} />
                  Upload .badshop file…
                </button>
              )}
              <button
                disabled={ui.status !== "ready"}
                onClick={() => {
                  setMenu(false);
                  save();
                }}
              >
                <ThemeIcon name="save" size={16} />
                {hostedMode ? "Download project" : "Save project"}<kbd>Ctrl S</kbd>
              </button>
              {!hostedMode && (
                <Button
                  disabled={ui.status !== "ready"}
                  onClick={() => {
                    setMenu(false);
                    save(true);
                  }}
                  label="Save as…"
                  icon="save"
                  iconSize={15}
                />
              )}
              {!hostedMode && !native && (
                <Button
                  disabled={ui.status !== "ready"}
                  onClick={() => {
                    setMenu(false);
                    save(false, false, true);
                  }}
                  label="Download .badshop"
                  icon="save"
                  iconSize={15}
                />
              )}
              {(session?.retained_hidden_artifacts ?? 0) > 0 && (
                <Button
                  disabled={ui.status !== "ready"}
                  onClick={() => {
                    setMenu(false);
                    save(true, true);
                  }}
                  label={hostedMode ? "Download clean copy" : "Save clean copy…"}
                  icon="save"
                  iconSize={15}
                />
              )}
              {hostedMode ? <Button
                disabled={ui.status !== "ready" || !!session?.turn_running || !!session?.batch_running}
                onClick={() => {
                  setMenu(false);
                  run(async () => {
                    if (!(await beforeChangingProject("save"))) return;
                    const current = queries.getQueryData<Session>(["session.get"]);
                    if (!current || current.context?.document_incarnation !== session?.context?.document_incarnation)
                      throw new Error("The active project changed. Review it before saving.");
                    const saved = await action("session.save_as", { expected_revision: current.document_revision });
                    ui.set({ notice: `Saved on the server: ${saved.path}. Download a backup if storage is temporary.` });
                  });
                }}
                label="Save project on server"
                icon="save"
                iconSize={15}
              /> : <Button
                onClick={() => {
                  setMenu(false);
                  run(async () => {
                    const path = await projectPath(true, true);
                    if (path) await action("session.export_recipe", { path });
                  });
                }}
                label="Export recipe"
                icon={FileJson}
                iconSize={15}
              />}
              <hr />
              <Button
                onClick={() => {
                  setMenu(false);
                  setImportOpen(true);
                }}
                label="Import images"
                icon={Plus}
                iconSize={15}
              />
              {native && (
                <Button
                  onClick={() =>
                    run(async () => {
                      await addBlob(await clipboardImage());
                    })
                  }
                  label="Paste clipboard image"
                  icon={ClipboardPaste}
                  iconSize={15}
                />
              )}
            </div>
          )}
        </div>
        <div className="header-center">
          <div className="segmented workspace-switch" aria-label="Workspace">
            <button aria-pressed={workspace === "quick"} onClick={() => void switchWorkspace("quick")}>Quick ideas</button>
            <button aria-pressed={workspace === "advanced"} onClick={() => void switchWorkspace("advanced")}>Edit</button>
          </div>
          {workspace === "advanced" && showAI && <>
          <label className="provider-select">
            <span className="provider-symbol">✱</span>
            <select
              aria-label="Active provider"
              value={session?.provider_profile_id ?? ""}
              disabled={ui.status !== "ready" || session?.turn_running}
              onChange={(event) =>
                event.target.value === "add"
                  ? openProviders()
                  : run(() =>
                      action("providers.select", {
                        profile_id: event.target.value,
                      }),
                    )
              }
            >
              <option value="" disabled>
                {profiles?.length ? "Select provider" : "Choose your art director"}
              </option>
              {profiles?.map((profile) => (
                <option key={profile.id} value={profile.id}>
                  {profile.id === ON_DEVICE ? profile.label : `${profile.label} / ${profile.model || profile.cli}`}
                </option>
              ))}
              <option value="add">+ Add provider…</option>
            </select>
          </label>
          <span className="header-divider" />
          <label className="approval-select">
            <span className="approval-dot" />
            <select
              aria-label="Approval mode"
              disabled={ui.status !== "ready"}
              value={session?.approval_mode ?? "ask_changes"}
              onChange={(event) =>
                run(() =>
                  action("session.set_approval_mode", {
                    mode: event.target.value as ApprovalMode,
                  }),
                )
              }
            >
              <option value="auto">Auto</option>
              <option value="ask_changes">Ask for changes</option>
              <option value="ask_all">Ask for everything</option>
            </select>
          </label>
          </>}
        </div>
        <div className="header-actions">
          <button onClick={() => setVersionsOpen(true)} disabled={ui.status !== "ready"}>Versions</button>
          <button aria-pressed={workspace === "quick" ? history : historyView} onClick={() => {
            const showing = workspace === "quick" ? history : historyView;
            const toggle = () => {
              if (workspace === "quick") setHistory(!showing);
              setHistoryView(!showing);
              setCompactPane(showing ? "canvas" : "steps");
            };
            if (!showing && layoutInspector) {
              void (inspectorDraft.current?.() ?? Promise.resolve(true)).then((proceed) => {
                if (proceed) toggle();
              });
            } else toggle();
          }}>History</button>
          <button
            className="studio-launch"
            aria-label="Materials"
            disabled={ui.status !== "ready"}
            onClick={() => openMaterials()}
          >
            <ThemeIcon name="images" size={18} />
            <span>Materials</span>
          </button>
          <button
            className="quiet"
            title={hostedMode ? "Download project" : "Save project"}
            aria-label={hostedMode ? "Download project" : "Save project"}
            disabled={ui.status !== "ready"}
            onClick={() => save()}
          >
            <ThemeIcon name="save" size={18} />
            <span>{hostedMode ? "Download project" : "Save project"}</span>
          </button>
          <button
            className="quiet"
            title="Settings"
            aria-label="Settings"
            onClick={() => { setSettingsSection(undefined); ui.set({ settingsOpen: true }); }}
          >
            <ThemeIcon name="settings" size={18} />
          </button>
          <Button
            className="export"
            type="button"
            onClick={requestShare}
            title="Share the image shown on the canvas"
            disabled={ui.status !== "ready" || !canvas.id || !!ui.pick || !!ui.canvasDraft}
            label="Share"
            icon="export"
            iconSize={15}
          />
        </div>
      </header>
      {importOpen && <ImportSources onClose={() => setImportOpen(false)}
        onFiles={() => { setImportOpen(false); importImages(); }}
        onClipboard={() => { setImportOpen(false); run(async () => { await addBlob(await clipboardImage()); }); }}
        onCapture={preview => {
          setImportOpen(false);
          setMediaInputs(previous => [...previous, { id: crypto.randomUUID(), kind: "document", preview }]);
        }}
        onAttach={id => {
          setAttachments(previous => [...new Set([...previous, id])]);
          useUI.getState().set({ selectedArtifact: id });
          setImportedImage({ id, generation: useUI.getState().documentGeneration });
          setImportOpen(false);
        }} />}
      {wakeupMessage && <div className="wakeup-notice" role="status" aria-live="polite">{wakeupMessage}</div>}
      {importProgress && <div className="restore-banner" role="status">
        <span>Imported or queued {importProgress.completed} of {importProgress.total} files.</span>
        <button onClick={() => { cancelImports.current = true; }}>Stop after current file</button>
      </div>}
      {mediaInputs[0] && <div className="modal-backdrop">
        <section className="modal studio" role="dialog" aria-modal="true" aria-label="Import media">
          <h2>Choose frames or a page</h2>
          <p>{mediaInputs.length} file(s) waiting. Imported pictures stay in the project.</p>
          <LocalMedia key={mediaInputs[0].id} source={mediaInputs[0]} onBusyChange={setMediaBusy} onAttach={id => {
            setAttachments(previous => [...new Set([...previous, id])]);
            useUI.getState().set({ selectedArtifact: id });
            setImportedImage({ id, generation: useUI.getState().documentGeneration });
          }} />
          <button disabled={mediaBusy || !!importProgress} onClick={() => run(async () => {
            if (mediaInputs[0]?.preview) await action("media.discard", { preview_id: mediaInputs[0].preview.id });
            setMediaInputs(previous => previous.slice(1));
          })}>Done / next file</button>
          <button onClick={() => {
            cancelImports.current = true;
            run(async () => {
              await action("media.cancel");
              for (const input of mediaInputs) if (input.preview) await action("media.discard", { preview_id: input.preview.id });
              setMediaInputs([]);
            });
          }}>Cancel remaining imports</button>
        </section>
      </div>}
      {!ui.settingsOpen &&
        !studioOpen &&
        !ui.paletteOpen &&
        !welcome &&
        !newSessionOpen &&
        !documents.pending && <ErrorNotice />}
      {session?.read_only_reason && <div className="restore-banner" role="status">{session.read_only_reason}</div>}
      {sessionError && !ui.error && (
        <div className="error-banner" role="alert">
          {sessionError.message}
        </div>
      )}
      {session?.restorable && !restoredDismissed && (
        <div className="restore-banner">
          <span>An autosaved session is available from your last run.</span>
          <Button
            disabled={ui.status !== "ready" || session?.turn_running}
            onClick={() => run(() => documents.request({ kind: "restore" }))}
            label="Restore session"
          />
          <Button onClick={() => setRestoreDismissed(true)} label="Dismiss" />
        </div>
      )}
      {(session?.pending_approvals.length ?? 0) > 0 &&
        (workspace !== "advanced" || showTask || dockMaterials || ((compact || split) && currentPane !== "left")) && (
        <div className="restore-banner pending-approval-banner" role="status">
          <span>
            AI art director is waiting for your approval ({session!.pending_approvals.length} step{session!.pending_approvals.length === 1 ? "" : "s"}).
          </span>
          <Button
            className="primary"
            onClick={() => {
              chooseWorkspace("advanced");
              setStudioOpen(false);
              setTaskVisible(false);
              setAiOpen(true);
              setCompactPane("left");
            }}
            label="Review approval"
          />
        </div>
      )}
      {/* Keep the workbench mounted during reauthentication so unsent edits survive. */}
      {ui.status === "signin" ? <HostedLogin error={ui.error} /> : disconnected && (
        <main className="core-error">
          <AlertTriangle size={40} />
          <h1>{ui.status === "failed" ? "The core could not start." : "The core connection was lost."}</h1>
          <p>
            {native
              ? "Your session is autosaved after every step. Reconnect or restart the core to continue."
              : "Your session is autosaved on the connected core after every step. Reconnect in place to keep your unsent drafts."}
          </p>
          {ui.logPath && <code>{ui.logPath}</code>}
          {chatDraft.trim() && (
            <div className="unsent-draft-salvage" role="region" aria-label="Preserved chat draft">
              <p><strong>Unsent chat draft preserved in this window:</strong></p>
              <pre>{chatDraft}</pre>
              <Button
                onClick={() =>
                  run(async () => {
                    await copyText(chatDraft);
                    ui.set({ notice: "Chat draft copied" });
                  })
                }
                label="Copy chat draft"
                icon={Copy}
                iconSize={15}
              />
            </div>
          )}
          <div>
            {native ? (
              <>
                <Button
                  className="primary"
                  onClick={() => run(restart)}
                  label="Restart core"
                  icon={RefreshCw}
                  iconSize={16}
                />
                <Button
                  onClick={() => run(reconnectCore)}
                  label="Reconnect"
                  icon={RefreshCw}
                  iconSize={16}
                />
              </>
            ) : (
              <Button
                className="primary"
                onClick={() => run(reconnectCore)}
                label="Reconnect"
                icon={RefreshCw}
                iconSize={16}
              />
            )}
            <Button
              onClick={() =>
                run(async () => {
                  await copyText(await diagnostics());
                  ui.set({ notice: "Diagnostics copied" });
                })
              }
              label="Copy diagnostics"
              icon={Copy}
              iconSize={16}
            />
            {hostedMode && (
              <Button
                onClick={() => {
                  forgetHostedTokens();
                  ui.set({ notice: "Cleared saved hosted token" });
                }}
                label="Forget hosted token"
              />
            )}
          </div>
        </main>
      )}
      <CanvasPlacementContext.Provider value={canvasPlacement}>
      <main
        className={`workbench ${workspace === "quick" ? "quick-workbench" : "advanced-workbench"} ${history ? "show-history" : ""}`}
        data-pane={currentPane}
        data-compact={compact}
        data-split={split}
        data-layout-inspector={!!layoutInspector}
        data-materials={dockMaterials}
        data-left={hasLeftPane}
        data-task={showTask}
        data-ai={showAI}
        hidden={disconnected}
        inert={ui.status !== "ready"}
        ref={workbench}
        style={{
          display: disconnected ? "none" : undefined,
          gridTemplateColumns: `${hasLeftPane ? `${widths.left}px 6px ` : ""}minmax(250px,1fr)${workspace === "advanced" || history ? ` 6px ${widths.right}px` : ""}`,
        }}
      >
        <nav className="compact-panes" aria-label="Workspace panels">
          <button aria-pressed={currentPane === "canvas"} onClick={() => setCompactPane("canvas")}>Canvas</button>
          {(workspace === "quick" || showTask) && <button aria-pressed={currentPane === "left" && !dockMaterials}
            disabled={!!ui.pick} onClick={() => { setStudioOpen(false); setCompactPane("left"); }}>
            {workspace === "quick" ? "Ideas" : "Controls"}
          </button>}
          {(workspace === "advanced" || history) && <button
            aria-pressed={currentPane === "steps" && !historyView} disabled={!!ui.pick}
            onClick={() => { setHistoryView(false); setCompactPane("steps"); }}>Inspector</button>}
          <button aria-label="Browse materials" aria-pressed={studioOpen} disabled={!!ui.pick}
            onClick={() => openMaterials()}>Materials</button>
          {workspace === "advanced" && <button aria-pressed={currentPane === "left" && showAI && !showTask && !dockMaterials}
            disabled={!!ui.pick} onClick={() => {
              setStudioOpen(false); setTaskVisible(false); setAiOpen(true); setCompactPane("left");
            }}>AI</button>}
        </nav>
        <FeatureBoundary key={`quick-${ui.documentGeneration}`} name="Quick ideas" className="quick-start pane">
        <QuickStart inspectorStepId={layoutInspector?.id} draftGuard={quickDraft} onBrowse={target => openMaterials(target, "project")} importing={pendingImports > 0} importedImage={importedImage?.generation === ui.documentGeneration ? importedImage : null} onImport={() => setImportOpen(true)} onAdvanced={() => void switchWorkspace("advanced")} onAllTools={() => openPalette()}
          onHistory={stepId => {
            if (stepId) ui.set({ selectedStep: stepId });
            setHistoryView(true);
            setHistory(true);
            setCompactPane("steps");
          }} onResult={() => setCompactPane("canvas")} />
        </FeatureBoundary>
        <FeatureBoundary key={`chat-${ui.documentGeneration}`} name="Chat" className="chat pane">
        <Chat
          attachments={attachments}
          onAttachments={setAttachments}
          onImport={() => setImportOpen(true)}
          onBrowseMaterials={() => {
            if (!session) return;
            const revision = session.document_revision;
            const generation = ui.documentGeneration;
            const isCurrent = (expected: number) => useUI.getState().documentGeneration === generation &&
              queries.getQueryData<Session>(["session.get"])?.document_revision === expected;
            openMaterials({
              label: "Attach to AI", actionLabel: "Attach to AI", revision,
              isCurrent,
              assign: (id, receipt) => {
                const expected = receipt?.result_revision ?? revision;
                if (!isCurrent(expected)) throw new Error("The project changed before the picture could be attached.");
                setAttachments(previous => [...new Set([...previous, id])]);
              },
            }, "project");
          }}
          onPaste={paste}
          onConnect={openProviders}
          onViewImage={() => setCompactPane("canvas")}
          onViewStep={() => { setHistoryView(false); setCompactPane("steps"); }}
          onBeforeSend={beforeChangingProject}
          onDuplicateTake={() => setVersionsOpen(true)}
          draft={ideaDrafts.find((draft) => draft.generation === ui.documentGeneration)}
          onDraftConsumed={consumeIdeaDraft}
        />
        </FeatureBoundary>
        {workspace === "advanced" && toolChoice && <ManualTools key={ui.documentGeneration}
          image={canvas.id} choice={toolChoice}
          beforeRun={async () => (await quickDraft.current?.leave() ?? true) && (await inspectorDraft.current?.() ?? true)}
          onBrowse={target => openMaterials(target, "project")} draftGuard={manualDraft} onClose={applied => {
            const close = () => { setToolChoice(null); setCompactPane("canvas"); };
            if (applied) close();
            else void manualDraft.current?.().then(proceed => { if (proceed) close(); });
          }} />}
      {studioMounted && (
        <Studio open={studioOpen && !documents.pending} compact={materialsCompact}
          destination={materialDestination}
          onClose={() => { setMaterialTarget(null); setStudioOpen(false); }}
          target={materialTarget}
          onAttach={id => ui.set({ selectedArtifact: id })}
          onDraft={(text) => {
            chooseWorkspace("advanced");
            setTaskVisible(false);
            setAiOpen(true);
            setCompactPane("left");
            setIdeaDrafts((previous) => [
              ...previous,
              { id: crypto.randomUUID(), text, generation: ui.documentGeneration },
            ]);
            setStudioOpen(false);
            useUI.getState().set({ notice: "Brief added to chat. Review it before sending." });
          }}
        />
      )}
        {hasLeftPane && <Resizer
          side="left"
          value={widths.left}
          maximum={contentWidth - widths.right - 262}
          onResize={(delta) => resize("left", delta)}
          onReset={reset}
        />}
        <FeatureBoundary key={`viewer-${ui.documentGeneration}`} name="Image viewer" className="viewer pane">
        <Viewer shareRequest={shareRequest} onRequestShare={requestShare} beforeCopy={() => beforeChangingProject("copy")} onImport={() => setImportOpen(true)} onOpenHistory={() => {
          setHistoryView(true);
          setHistory(true);
          setCompactPane("steps");
        }} onSelectElement={(select, element) => {
          const enter = () => {
            select();
            if (!element) return;
            setHistoryView(false);
            const isQuickLayout = workspace === "quick" && session?.steps.some(step =>
              step.id === element.stepId && step.tool === "layout");
            if (!isQuickLayout) setHistory(true);
            setCompactPane(isQuickLayout ? "left" : "steps");
          };
          if (element?.stepId === ui.selectedStep || (!element && !ui.selectedStep)) enter();
          else void beforeChangingProject().then(proceed => { if (proceed) enter(); });
        }} />
        </FeatureBoundary>
        <Resizer
          side="right"
          value={widths.right}
          maximum={contentWidth - widths.left - 262}
          onResize={(delta) => resize("right", delta)}
          onReset={reset}
        />
        <FeatureBoundary key={`timeline-${ui.documentGeneration}`} name="Timeline" className="timeline pane">
        <Timeline draftGuard={inspectorDraft} beforeSelect={beforeChangingProject}
          onViewImage={() => setCompactPane("canvas")} onEditQuickIdea={step => {
          void beforeChangingProject().then(proceed => {
            if (!proceed) return;
            const current = queries.getQueryData<Session>(["session.get"])?.steps.find(item => item.invocation_id === step.invocation_id);
            if (!current) return;
            ui.set({ selectedArtifact: ui.selectedArtifact ?? canvas.id, selectedStep: current.id });
            setHistoryView(false);
            setCompactPane(workspace === "quick" ? "left" : "steps");
          });
        }} />
        </FeatureBoundary>
      </main>
      </CanvasPlacementContext.Provider>
      {workspace === "advanced" && !disconnected && <nav className="workbench-toolbar" aria-label="Edit tools">
        {manualChoices.filter(choice => choice.name !== "animation_edit" || animatedCanvas).map(choice => <button key={choice.name} disabled={ui.status !== "ready" || session?.turn_running || pendingImports > 0}
          aria-pressed={showTask && toolChoice?.name === choice.name} onClick={async () => {
            if (toolChoice?.name !== choice.name && !(await manualDraft.current?.() ?? true)) return;
            setToolChoice(choice);
            setTaskVisible(true);
            setCompactPane("left");
          }}>
          {choice.label}
        </button>)}
        <button onClick={() => openPalette("effects")}>Effects</button>
        <button onClick={() => openPalette()}>More tools</button>
        <button aria-pressed={showAI && !showTask} onClick={() => {
          setTaskVisible(!showTask && !!toolChoice);
          setAiOpen(showTask || !showAI);
          setCompactPane(showTask || !showAI || toolChoice ? "left" : "canvas");
        }}>AI assistant</button>
      </nav>}
      <footer className="app-footer status-bar">
        <span className="footer-brand">Bad is the deliverable.</span>
        <span>
          {session?.steps.length ?? 0} steps / {Object.keys(session?.artifacts ?? {}).length ?? 0} images
        </span>
        <span>
          {wakeupMessage ?? (session?.turn_running
            ? "Agent working"
            : ui.status === "ready"
              ? (hostedMode ? "Connected · Hosted server" : "Connected")
              : "Starting core…")}
        </span>
      </footer>
      {newSessionOpen && !documents.pending && (
        <NewSession
          onClose={() => setNewSessionOpen(false)}
          onCreate={async (name) => {
            setNewSessionOpen(false);
            await documents.request({ kind: "new", name });
          }}
        />
      )}
      {homeOpen && !documents.pending && <ProjectHome onClose={() => setHomeOpen(false)}
        onNew={() => { setHomeOpen(false); setNewSessionOpen(true); }}
        onBrowse={async () => {
          if (hostedMode) {
            setHomeOpen(false);
            projectUploadInput.current?.click();
            return;
          }
          if (await documents.open()) setHomeOpen(false);
        }}
        onOpen={async path => { if (await documents.request({ kind: "open", path })) setHomeOpen(false); }}
        onRestore={async () => { if (await documents.request({ kind: "restore" })) setHomeOpen(false); }} />}
      {ui.settingsOpen && !documents.pending && !updateModalOpen && <Settings updates={updates} initialTab={ui.settingsAssets ? "assets" : settingsSection} onRestore={() => {
        ui.set({ settingsOpen: false });
        run(() => documents.request({ kind: 'restore' }));
      }} />}
      {updates.info?.version && !ui.settingsOpen && !documents.pending && updates.phase === "idle" && (
        <div className="update-notice" role="status">
          badshop {updates.info.version} is available.
          <button onClick={() => { setSettingsSection("updates"); ui.set({ settingsOpen: true }); }}>Review update in Settings → Updates</button>
        </div>
      )}
      <UpdateProgress updates={updates} />
      {ui.paletteOpen && !documents.pending && <ToolPalette initialSearch={paletteSearch} beforeRun={beforeChangingProject} />}
      {versionsOpen && !documents.pending && <Versions onClose={() => setVersionsOpen(false)}
        onBeforeChange={beforeChangingProject} onViewImage={() => setCompactPane("canvas")} />}
      <SaveChangesDialog actions={documents} />
      {welcome && ui.status === "ready" && !ui.settingsOpen && !documents.pending && (
        <Welcome
          onQuick={() => { setCompactPane("left"); closeWelcome("quick"); }}
          onAdvanced={() => closeWelcome("advanced")}
          onImportPicture={() => { setCompactPane("left"); closeWelcome("quick"); importImages(); }}
        />
      )}
      {dragging && (
        <div className="drop-overlay">
          <Plus size={40} />
          <h2>Drop it like it’s 2005.</h2>
          <p>Add images to this session</p>
        </div>
      )}
      {ui.notice && (
        <div className="toast" role="status">
          {ui.notice}
          <button aria-label="Dismiss notification" onClick={() => ui.set({ notice: null })}>
            <X size={14} />
          </button>
        </div>
      )}
      <input
        className="sr-only"
        ref={projectUploadInput}
        aria-label="Upload project file"
        type="file"
        accept=".badshop,application/x-badshop,application/zip"
        onChange={(event) => {
          const file = event.target.files?.[0];
          if (file) {
            run(async () => {
              const data = await readImportData(file);
              await documents.request({ kind: "upload", data, name: file.name });
            });
          }
          event.target.value = "";
        }}
      />
      <input
        className="sr-only"
        ref={fileInput}
        aria-label="Import image files"
        type="file"
        accept="image/*,video/*,.heic,.heif,.pdf"
        multiple
        onChange={(event) => {
          const files = Array.from(event.target.files ?? []);
          run(async () => {
            await importBatch(files);
          });
          event.target.value = "";
        }}
      />
    </div>
  );
}

function NewSession({
  onClose,
  onCreate,
}: {
  onClose: () => void;
  onCreate: (name: string) => Promise<void>;
}) {
  const [name, setName] = useState("Untitled");
  const [busy, setBusy] = useState(false);
  return (
    <div className="modal-backdrop">
      <section className="modal new-session-modal" role="dialog" aria-modal="true" aria-label="New session">
        <div className="modal-heading">
          <div>
            <h2>New session</h2>
            <p>A fresh start for a terrible idea.</p>
          </div>
          <button aria-label="Close new session" onClick={onClose}>
            <X size={18} />
          </button>
        </div>
        <ErrorNotice />
        <form
          onSubmit={(event) => {
            event.preventDefault();
            run(async () => {
              setBusy(true);
              try {
                await onCreate(name.trim() || "Untitled");
                onClose();
              } finally {
                setBusy(false);
              }
            });
          }}
        >
          <label>
            Session name
            <input autoFocus value={name} maxLength={200} onChange={(event) => setName(event.target.value)} />
          </label>
          <div>
            <Button type="button" onClick={onClose} label="Cancel" />
            <Button
              type="submit"
              className="primary"
              disabled={busy}
              label={busy ? "Creating…" : "Create session"}
            />
          </div>
        </form>
      </section>
    </div>
  );
}
