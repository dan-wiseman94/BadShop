import { useCallback, useEffect, useRef, useState } from "react";
import { action, queries, reconcileSessionSnapshot } from "./data";
import { onCloseRequested, projectPath } from "./native";
import { rpc } from "./rpc";
import { showError, useUI } from "./store";
import { ErrorNotice } from "./components/ErrorNotice";
import type { Session } from "./types";

type Destination =
  | { kind: "new"; name: string }
  | { kind: "open"; path: string }
  | { kind: "upload"; data: string; name: string }
  | { kind: "restore" }
  | { kind: "close" };
type Pending = {
  downloaded?: boolean;
  destination: Destination;
  session: Session;
  resolve: (proceed: boolean) => void;
};

async function snapshot() {
  if (useUI.getState().status !== "ready")
    throw new Error(
      "Wait for the core to reconnect before changing or saving the session.",
    );
  const session = await rpc.request(
    "session.get",
    undefined,
    AbortSignal.timeout(5000),
  );
  queries.setQueryData<Session>(["session.get"], (previous) =>
    reconcileSessionSnapshot(session, previous),
  );
  return session;
}

let activeCloseGuards = 0;
let fallbackCloseInstalled = false;

/** Fallback close protection when the workspace error boundary unmounts App. */
export function installFallbackCloseGuard() {
  if (fallbackCloseInstalled) return;
  fallbackCloseInstalled = true;
  void onCloseRequested(async () => {
    if (activeCloseGuards > 0) return true;
    const cached = queries.getQueryData<Session>(["session.get"]);
    if (!cached) return true;
    if (!cached.unsaved_changes && !cached.turn_running && useUI.getState().status === "ready") {
      return true;
    }
    return window.confirm(
      `Close badshop without saving “${cached.name}”? Choose Cancel to retry the workspace first.`,
    );
  }).catch(() => {});
}

/** A user save baseline is distinct from the core's crash-recovery autosave. */
export function useSessionActions(
  beforeLeaving?: () => Promise<boolean>,
  customSave?: (as: boolean, expected?: Session, cleanCopy?: boolean) => Promise<boolean>,
) {
  const [pending, setPending] = useState<Pending | null>(null);
  const [busy, setBusy] = useState(false);
  const current = useRef<Pending | null>(null);
  const working = useRef(false);

  const finish = useCallback((proceed: boolean) => {
    const item = current.current;
    current.current = null;
    setPending(null);
    item?.resolve(proceed);
  }, []);
  const cancel = useCallback(() => {
    if (!working.current) finish(false);
  }, [finish]);

  const save = useCallback(
    async (as = false, expected?: Session, cleanCopy = false): Promise<boolean> => {
      if (customSave) return customSave(as, expected, cleanCopy);
      const before = await snapshot();
      if (
        expected &&
        (before.id !== expected.id ||
          before.document_revision !== expected.document_revision)
      )
        throw new Error(
          "The session changed while this dialog was open. Review it and choose again.",
        );
      const path = before.path && !as && !cleanCopy ? before.path : await projectPath(true);
      if (!path) return false;
      const latest = await snapshot();
      if (
        latest.id !== before.id ||
        latest.document_revision !== before.document_revision
      )
        throw new Error(
          "The session changed while choosing a file. Save the current session again.",
        );
      const guard = { expected_revision: latest.document_revision };
      const saved = before.path && !as && !cleanCopy
        ? await action("session.save", guard)
        : await action("session.save_as", { path, ...(cleanCopy ? { clean_copy: true } : {}), ...guard });
      useUI.getState().set({ notice: cleanCopy ? `Clean copy saved to ${saved.path}` : `Saved to ${saved.path}` });
      return true;
    },
    [customSave],
  );

  const replace = useCallback(
    async (destination: Destination, session: Session, discard: boolean) => {
      const guard = {
        expected_revision: session.document_revision,
        discard_unsaved: discard,
      };
      if (destination.kind === "new")
        await action("session.new", { name: destination.name, ...guard });
      if (destination.kind === "open")
        await action("session.open", { path: destination.path, ...guard });
      if (destination.kind === "upload")
        await action("session.upload", { data: destination.data, name: destination.name, ...guard });
      if (destination.kind === "restore")
        await action("session.restore", guard);
    },
    [],
  );

  const request = useCallback(
    async (destination: Destination): Promise<boolean> => {
      if (current.current || working.current) return false;
      if (beforeLeaving && !(await beforeLeaving())) return false;
      let session: Session;
      try {
        session = await snapshot();
      } catch (error) {
        if (destination.kind !== "close") throw error;
        const cached = queries.getQueryData<Session>(["session.get"]);
        if (!cached) return true; // No document has been loaded in this window yet.
        // A disconnected cache cannot prove there were no changes after its last refresh.
        session = { ...cached, unsaved_changes: true };
      }
      if (current.current || working.current) return false;
      if (session.turn_running && destination.kind !== "close")
        throw new Error("Stop the agent before switching sessions.");
      if (!session.unsaved_changes && !session.turn_running) {
        await replace(destination, session, false);
        return true;
      }
      useUI.getState().set({ error: null, errorAction: null });
      return new Promise<boolean>((resolve) => {
        const item = { destination, session, resolve };
        current.current = item;
        setPending(item);
      });
    },
    [beforeLeaving, replace],
  );

  const decide = useCallback(
    async (choice: "save" | "discard" | "confirmed") => {
      const item = current.current;
      if (!item || working.current) return;
      working.current = true;
      setBusy(true);
      useUI.getState().set({ error: null, errorAction: null });
      try {
        let expected = item.session;
        if (
          item.destination.kind === "close" &&
          item.session.turn_running &&
          useUI.getState().status === "ready"
        ) {
          await action("chat.stop");
          expected = await snapshot();
        }
        if (choice === "save") {
          if (!(await save(false, expected))) return; // Canceling the file picker keeps this dialog.
          expected = await snapshot();
          if (expected.id !== item.session.id)
            throw new Error(
              "The active session changed. Review it before continuing.",
            );
          if (customSave) {
            if (expected.document_revision !== item.session.document_revision)
              throw new Error("The project changed during download. Download the latest revision before continuing.");
            // The anchor click only starts a download; even a cancelled transfer fires it.
            const next = { ...item, downloaded: true };
            current.current = next;
            setPending(next);
            return;
          }
          if (expected.unsaved_changes)
            throw new Error(
              "The session changed after Save. Save the latest changes before continuing.",
            );
        }
        if (
          item.destination.kind === "close" &&
          useUI.getState().status === "ready"
        ) {
          const latest = await snapshot();
          if (
            latest.id !== expected.id ||
            latest.document_revision !== expected.document_revision ||
            latest.turn_running
          )
            throw new Error(
              "The session changed while this dialog was open. Review it and choose again.",
            );
        }
        if (choice === "confirmed" && !item.downloaded) return;
        await replace(item.destination, expected, choice !== "save");
        finish(true);
      } catch (error) {
        // A tool or another client may have changed the session while the dialog was open.
        // Keep the dialog open, display the error, and require a fresh explicit choice.
        try {
          const latest = await snapshot();
          const next = { ...item, session: latest, downloaded: false };
          current.current = next;
          setPending(next);
        } catch {
          /* The original failure is more useful than a disconnected refresh. */
        }
        showError(error);
      } finally {
        working.current = false;
        setBusy(false);
      }
    },
    [customSave, finish, replace, save],
  );

  useEffect(() => {
    let disposed = false;
    activeCloseGuards += 1;
    const listener = onCloseRequested(async () => {
      try {
        return await request({ kind: "close" });
      } catch (error) {
        showError(error);
        return false;
      }
    });
    void listener
      .then((off) => {
        if (disposed) off();
      })
      .catch(showError);
    return () => {
      disposed = true;
      activeCloseGuards = Math.max(0, activeCloseGuards - 1);
      void listener.then((off) => off()).catch(() => {});
      current.current?.resolve(false);
      current.current = null;
    };
  }, [request]);

  const open = useCallback(async () => {
    const path = await projectPath(false);
    return path ? request({ kind: "open", path }) : false;
  }, [request]);

  return { pending, busy, request, open, save, cancel, decide, browserSave: !!customSave };
}

export function SaveChangesDialog({
  actions,
}: {
  actions: ReturnType<typeof useSessionActions>;
}) {
  const { pending, busy, cancel, decide } = actions;
  if (!pending) return null;
  const closing = pending.destination.kind === "close";
  const stopping = closing && pending.session.turn_running;
  return (
    <div className="modal-backdrop">
      <section
        className="modal save-changes-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="save-changes-title"
        aria-describedby="save-changes-description"
      >
        <h2 id="save-changes-title">
          Save changes to “{pending.session.name}”?
        </h2>
        <p id="save-changes-description">
          {stopping
            ? "The agent is still working. Continuing will stop it. "
            : ""}
          Save your work to a project file before{" "}
          {closing ? "closing badshop" : "switching sessions"}.
        </p>
        {pending.downloaded && <p role="status">Check your browser downloads. Continue only if the project file was saved.</p>}
        <ErrorNotice />
        <div className="dialog-actions">
          <button onClick={cancel} disabled={busy} autoFocus>
            Cancel
          </button>
          <button onClick={() => void decide("discard")} disabled={busy}>
            {stopping ? "Stop & discard" : "Discard changes"}
          </button>
          <button
            className="primary"
            onClick={() => void decide("save")}
            disabled={busy}
          >
            {busy
              ? "Working…"
              : actions.browserSave ? (pending.downloaded ? "Download again" : "Download project first")
              : stopping
                ? "Stop, save & close"
                : closing
                  ? "Save & close"
                  : "Save & continue"}
          </button>
          {pending.downloaded && <button className="primary" disabled={busy} onClick={() => void decide("confirmed")}>
            I saved the download — continue
          </button>}
        </div>
      </section>
    </div>
  );
}
