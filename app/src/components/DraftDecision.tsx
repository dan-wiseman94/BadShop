import { useEffect, useRef, useState } from "react";

export type DraftAction = "share" | "copy" | "save";

export function useDraftDecision(dirty: boolean, busy: boolean) {
  const [action, setAction] = useState<DraftAction>();
  const dialog = useRef<HTMLDialogElement>(null);
  const pending = useRef<((proceed: boolean) => void) | null>(null);

  useEffect(() => () => { pending.current?.(false); }, []);

  async function request(intent?: DraftAction) {
    if (busy) return false;
    if (!dirty) return true;
    if (!dialog.current || dialog.current.open) return false;
    setAction(intent);
    dialog.current.showModal();
    return new Promise<boolean>(resolve => { pending.current = resolve; });
  }

  function finish(proceed: boolean) {
    const resolve = pending.current;
    pending.current = null;
    dialog.current?.close();
    resolve?.(proceed);
  }

  return { dialog, request, finish, action };
}

export function DraftDecision({ decision, apply, discard, blocked, busy, applyLabel = "Apply changes", label = "Unsaved changes to this joke" }: {
  decision: ReturnType<typeof useDraftDecision>;
  apply: () => Promise<boolean>;
  discard: () => void;
  blocked: boolean;
  busy: boolean;
  applyLabel?: string;
  label?: string;
}) {
  const action = decision.action;
  const savedLabel = action === "share" ? "Share saved version" : action === "copy" ? "Copy saved version" : "Save current version";
  return <dialog className="quick-draft-decision" ref={decision.dialog} aria-label={label}
    onCancel={event => { event.preventDefault(); if (!busy) decision.finish(false); }}>
    <p>{action ? "You have unapplied changes. Using the current version keeps your draft here." : "Keep your changes before leaving?"}</p>
    <div className="quick-editor-actions">
      <button type="button" disabled={blocked || busy} onClick={async () => decision.finish(await apply())}>{action ? `Apply and ${action}` : applyLabel}</button>
      {action ? <button type="button" disabled={busy} onClick={() => decision.finish(true)}>{savedLabel}</button>
        : <button type="button" disabled={busy} onClick={() => { discard(); decision.finish(true); }}>Discard changes</button>}
      <button type="button" disabled={busy} autoFocus onClick={() => decision.finish(false)}>Keep editing</button>
    </div>
  </dialog>;
}
