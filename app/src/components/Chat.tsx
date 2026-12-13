import { ProposalPreview } from "./ProposalPreview";
import { Button } from "./Button";
import { SelectField } from "./Fields";
import { memo, useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { defaultRangeExtractor, useVirtualizer } from '@tanstack/react-virtual';
import { useDocumentProjection } from '../documentProjection';
import Markdown from "react-markdown";
import { ArrowUp, Square, Paperclip, Scissors, Check, X, SlidersHorizontal, RotateCcw } from "lucide-react";
import { action, run, useCoreQuery, useSession } from "../data";
import { useUI } from "../store";
import { useStream } from '../stream';
import { ArtifactThumb } from "./Viewer";
import { openLink } from "../native";
import type { Params, NoveltyMode } from "../types";
import { creativeRequest, creativeStyles } from "../creative";
import "../creative.css";
import { ON_DEVICE } from "../constants";
import { ThemeIcon } from "./ThemeIcon";

export function Chat({
  attachments,
  onAttachments,
  onImport,
  onBrowseMaterials,
  onPaste,
  onConnect,
  onViewImage,
  onViewStep,
  onBeforeSend,
  onDuplicateTake,
  draft,
  onDraftConsumed,
}: {
  attachments: string[];
  onAttachments: (next: string[]) => void;
  onImport: () => void;
  onBrowseMaterials?: () => void;
  onPaste: (event: React.ClipboardEvent) => void;
  onConnect?: () => void;
  onViewImage?: () => void;
  onViewStep?: () => void;
  onBeforeSend?: () => Promise<boolean>;
  onDuplicateTake?: () => void;
  draft?: { id: string; text: string };
  onDraftConsumed?: (id: string) => void;
}) {
  const { data: session } = useSession();
  const { stepsById } = useDocumentProjection(session);
  const { data: profiles } = useCoreQuery("providers.list");
  const destination = profiles?.find(profile => profile.id === session?.provider_profile_id);
  const text = useUI(state => state.chatDraft);
  const classic = useUI(state => state.theme === "classic");
  const setText = useUI(state => state.setChatDraft);
  const [style, setStyle] = useState("");
  const [novelty, setNovelty] = useState<NoveltyMode | "">("");
  const [notes, setNotes] = useState<Record<string, string>>({});
  const [sending, setSending] = useState(false);
  const currentAttachments = useRef(attachments);
  currentAttachments.current = attachments;
  const lastDraft = useRef<string | null>(null);
  useEffect(() => {
    if (!draft || draft.id === lastDraft.current || sending) return;
    lastDraft.current = draft.id;
    setText((previous) => (previous.trim() ? `${previous}\n\n${draft.text}` : draft.text));
    onDraftConsumed?.(draft.id);
  }, [draft, sending, onDraftConsumed]);
  const history = useRef<HTMLDivElement>(null);
  const [focusedMessage, setFocusedMessage] = useState<number | null>(null);
  const windowed = (session?.messages.length ?? 0) > 100;
  const virtual = useVirtualizer({
    count: session?.messages.length ?? 0,
    getScrollElement: () => history.current,
    getItemKey: index => session!.messages[index].id,
    estimateSize: () => 180,
    overscan: 6,
    enabled: windowed,
    rangeExtractor: range => [...new Set([...defaultRangeExtractor(range),
      ...(focusedMessage !== null && focusedMessage < (session?.messages.length ?? 0) ? [focusedMessage] : [])])].sort((a, b) => a - b),
  });
  const messageRows = windowed ? virtual.getVirtualItems()
    : (session?.messages ?? []).map((message, index) => ({ key: message.id, index, start: 0 }));
  const following = useRef(true);
  const viewedSession = useRef<string | undefined>(undefined);
  const errorAction = useUI((state) => state.errorAction);
  const stream = useStream(state => state.text);
  const { data: providerEvents } = useQuery<Params[]>({
    queryKey: ["provider-events"],
    queryFn: () => [],
    enabled: false,
  });
  const ready = useUI((s) => s.status === "ready");
  const hasProvider = !!session?.provider_profile_id;
  const needsProvider = ready && !!session && !hasProvider && !session.scripted_provider;
  const canResume = session?.last_turn_outcome?.reason === "paused" ||
    (session?.last_turn_outcome?.reason === "stopped" && !!session?.undo_branch_id);
  useEffect(() => {
    const node = history.current;
    if (!node) return;
    if (viewedSession.current !== session?.id) {
      viewedSession.current = session?.id;
      following.current = true;
      node.scrollTop = 0;
    }
    if (!session?.messages.length && !stream && !session?.pending_approvals.length) return;
    if (following.current) node.scrollTop = node.scrollHeight;
  }, [session?.id, session?.messages.length, stream, session?.pending_approvals.length, virtual.getTotalSize()]);
  const send = (takes: 1 | 3 = 1) =>
    run(async () => {
      if ((!text.trim() && !attachments.length) || sending || session?.turn_running || !ready || needsProvider) return;
      if (onBeforeSend && !(await onBeforeSend())) return;
      following.current = true;
      setSending(true);
      const generation = useUI.getState().documentGeneration;
      try {
        await action("chat.send", {
          text: creativeRequest(text, style, takes),
          attachments,
          ...(novelty ? { novelty } : {}),
        });
        if (useUI.getState().documentGeneration === generation) {
          setText((current) => current === text ? "" : current);
          onAttachments(currentAttachments.current.filter((id) => !attachments.includes(id)));
        }
      } finally {
        setSending(false);
      }
    });
  return (
    <section className="chat pane window" aria-label="Chat">
      <div className="pane-heading title-bar">
        <span className={classic ? "pane-title" : undefined}>{classic && <ThemeIcon name="tools" size={16} />}Art direction</span>
        <span className={`connection-dot ${ready && !needsProvider ? "online" : ""}`}>
          {!ready ? "Connecting" : needsProvider ? "AI not connected" : "Ready"}
        </span>
      </div>
      {(session?.turn_running || session?.undo_branch_id || canResume) && (
        <div className="manual-turn-controls">
          {session?.turn_running && <button onClick={() => run(() => action("chat.pause"))}>Pause after operation</button>}
          {!session?.turn_running && session?.undo_branch_id && <>
            <button onClick={() => run(async () => {
              if (!onBeforeSend || await onBeforeSend()) await action("chat.undo");
            })}>Undo AI turn</button>
            {onDuplicateTake && <button onClick={onDuplicateTake}>Duplicate take</button>}
          </>}
          {!session?.turn_running && canResume && !needsProvider && (
            <button disabled={sending} onClick={() => run(async () => {
              if (session?.pause_before_finish) await action("chat.finish_checkpoint", { enabled: false });
              await action("chat.send", {
                text: "Resume the previous request using the current corrected images and locked settings. Finishing effects are now allowed."
              });
            })}>Resume and allow finishing</button>
          )}
        </div>
      )}
      <div
        className="chat-history"
        ref={history}
        tabIndex={0}
        aria-label="Conversation history"
        onFocusCapture={event => {
          const row = (event.target as HTMLElement).closest<HTMLElement>('[data-message-index]');
          setFocusedMessage(row ? Number(row.dataset.messageIndex) : null);
        }}
        onScroll={() => {
          const node = history.current;
          if (node) following.current = node.scrollHeight - node.clientHeight - node.scrollTop < 40;
        }}
      >
        {needsProvider && <div className="chat-provider">
          <p>Connect a provider to direct edits from chat.</p>
          <button className="primary" onClick={onConnect}>Connect AI</button>
        </div>}
        {!needsProvider && !session?.messages.length && (
          <div className="chat-welcome">
            <div className="welcome-label">The cut &amp; paste department</div>
            <h1>
              Cut. Paste.
              <br />
              <span>Make it worse.</span>
            </h1>
            <p>
              {session?.provider_profile_id === ON_DEVICE
                ? "Add a photo, then describe one edit you want to make."
                : "Tell your agent what to cut, paste, caption, or absolutely ruin."}
            </p>
            <div className="example-prompts">
              {(session?.provider_profile_id === ON_DEVICE
                ? ["Put laser eyes on the person on the left.", "Deep fry this photo.", "Add a caption that says “MONDAY”."]
                : [
                    "Put laser eyes on this.",
                    "Make it look like a 2005 forum signature.",
                    "Find a cat. Deep fry it. Add “stonks”.",
                  ]
              ).map((prompt) => (
                <button key={prompt} onClick={() => setText(prompt)}>
                  {prompt}
                  <ArrowUp size={13} />
                </button>
              ))}
            </div>
            <div className="welcome-note">
              <Scissors size={14} />
              Real pixels. No image generation.
            </div>
          </div>
        )}
        <div style={windowed ? { height: virtual.getTotalSize(), position: 'relative' } : undefined}>
        {messageRows.map(row => { const message = session!.messages[row.index]; return (
          <article key={message.id} className={`message ${message.role}`}
            data-index={row.index} data-message-index={row.index}
            aria-label={`Message ${row.index + 1} of ${session!.messages.length}`}
            ref={windowed ? virtual.measureElement : undefined}
            style={windowed ? { position: 'absolute', top: 0, left: 0, width: '100%', paddingBottom: 23, marginBottom: 0, transform: `translateY(${row.start}px)` } : undefined}>
            <div className="message-name">
              {classic && <span className="classic-avatar" aria-hidden="true">{message.role === "user" ? ":)" : "✂"}</span>}
              {message.role === "user"
                ? "You"
                : message.role === "system_note"
                  ? "Session update"
                  : "badshop"}
              <span>{message.role === "assistant" ? "Art director" : ""}</span>
            </div>
            {message.content.map((part, i) =>
              part.type === "text" ? (
                <ChatMarkdown key={i} text={part.text ?? ""} />
              ) : part.artifact_id ? (
                <ArtifactThumb
                  key={i}
                  id={part.artifact_id}
                  onClick={() => { useUI.getState().set({ selectedArtifact: part.artifact_id! }); onViewImage?.(); }}
                />
              ) : null,
            )}
            {message.step_ids.length > 0 && (
              <div className="tool-chips">
                {message.step_ids.map((id) => {
                  const step = stepsById.get(id);
                  return (
                    <button
                      key={id}
                      onClick={() => { useUI.getState().set({ selectedStep: id, selectedArtifact: null }); onViewStep?.(); }}
                    >
                      {step?.status === "done" ? <Check size={12} /> : <SlidersHorizontal size={12} />}{" "}
                      {step?.tool ?? id}
                    </button>
                  );
                })}
              </div>
            )}
          </article>
        ); })}
        </div>
        {stream && (
          <article className="message assistant streaming">
            <div className="message-name">
              {classic && <span className="classic-avatar" aria-hidden="true">✂</span>}
              badshop<span>Art director</span>
            </div>
            <ChatMarkdown text={stream} />
          </article>
        )}
        {session?.pending_approvals.map((id) => {
          const step = stepsById.get(id);
          if (!step) return null;
          const inputs = [...new Set(Object.values(step.params).flat().filter((value): value is string =>
            typeof value === "string" && !!session.artifacts[value]))];
          return (
            <div key={step.invocation_id ?? id} className="approval-card">
              <div className="approval-heading">
                <span className="pending-dot" />
                Your call
              </div>
              <h3>{step.tool}{inputs[0] ? ` · ${session.artifacts[inputs[0]].label}` : ""}</h3>
              {step.reason && <p>{step.reason}</p>}
              {!!inputs.length && <div className="attachments">
                {inputs.map(input => <ArtifactThumb key={input} id={input}
                  onClick={() => { useUI.getState().set({ selectedArtifact: input }); onViewImage?.(); }} />)}
              </div>}
              <details><summary>Proposal parameters</summary><pre>{JSON.stringify(step.params, null, 2)}</pre></details>
              <ProposalPreview step={step} revision={session.document_revision} />
              <input
                aria-label={`Rejection note for ${step.id}`}
                placeholder="Optional note for the agent"
                value={notes[id] ?? ""}
                onChange={(e) => setNotes({ ...notes, [id]: e.target.value })}
              />
              <div className="approval-actions">
                <Button
                  className="primary"
                  onClick={() =>
                    run(() =>
                      action("approval.respond", {
                        step_id: id,
                        decision: "approve",
                      }),
                    )
                  }
                  label="Approve"
                  icon={Check}
                  iconSize={14}
                />
                <Button
                  onClick={() => { useUI.getState().set({ selectedStep: id, selectedArtifact: null }); onViewStep?.(); }}
                  label="Edit proposal"
                  icon={SlidersHorizontal}
                  iconSize={14}
                />
                <Button
                  onClick={() =>
                    run(() =>
                      action("approval.respond", {
                        step_id: id,
                        decision: "reject",
                        note: notes[id] || "Rejected by the user",
                      }),
                    )
                  }
                  label="Reject"
                  icon={X}
                  iconSize={14}
                />
              </div>
            </div>
          );
        })}
        {session?.turn_running && !stream && (
          <div className="working">
            <span />
            Agent is working…
          </div>
        )}
        {!!providerEvents?.length && (
          <details className="provider-events">
            <summary>CLI event log ({providerEvents.length})</summary>
            {providerEvents.map((event, index) => (
              <pre key={index}>
                {String(event.cli)}
                {event.parse_error ? " / could not parse event" : ""}\n
                {String(event.raw)}
              </pre>
            ))}
          </details>
        )}
        <div aria-hidden="true" />
      </div>
      <div className="composer">
        <details className="chat-options">
          <summary>Direction options</summary>
          <label><input type="checkbox" checked={session?.pause_before_finish ?? false}
            disabled={!ready || needsProvider || session?.turn_running}
            onChange={(event) => run(() => action("chat.finish_checkpoint", { enabled: event.target.checked }))} /> Pause before finishing effects</label>
        <SelectField
          label="Visual context"
          labelClassName="creative-direction"
          aria-label="Visual context"
          value={session?.model_context_mode ?? "project"}
          disabled={!ready || sending || session?.turn_running}
          onChange={(event) => run(() => action("session.set_context_mode", {
            mode: event.target.value as "project" | "attachments_only",
          }))}
          options={[
            ["project", "Active canvas & recent edits"] as const,
            ["attachments_only", "Attached images only"] as const,
          ]}
        />
        <SelectField
          label="Novelty"
          labelClassName="creative-direction"
          aria-label="Novelty direction"
          value={novelty}
          disabled={sending || session?.turn_running}
          onChange={(event) => setNovelty(event.target.value as NoveltyMode | "")}
          options={[
            ["", "Follow my request"] as const,
            ["different-format", "Different visual format"] as const,
            ["change-setting", "Keep joke, change setting"] as const,
            ["another-era", "Another era"] as const,
            ["avoid-recent", "Avoid recent images / formats"] as const,
          ]}
        />
        <SelectField
          label="Style"
          labelClassName="creative-direction"
          aria-label="Creative style"
          disabled={sending || session?.turn_running}
          title={creativeStyles.find((item) => item.id === style)?.summary}
          bind={[style, setStyle]}
          options={[
            ["", "Follow my prompt"] as const,
            ...creativeStyles.map((item) => [item.id, item.name] as const),
          ]}
        />
        </details>
        {session?.provider_usage && <details>
          <summary>Last model turn</summary>
          <p>{session.provider_usage.actual_model ?? session.provider_usage.requested_model ?? 'Model not reported'}
            {(session.provider_usage.turn_requests ?? 1) > 1 ? ` · ${session.provider_usage.turn_requests} requests` : ''}
            {' · '}{(((session.provider_usage.turn_duration_ms && session.provider_usage.turn_duration_ms > 0)
              ? session.provider_usage.turn_duration_ms : session.provider_usage.duration_ms) / 1000).toFixed(1)} seconds
            {' · '}{Math.ceil(((session.provider_usage.turn_request_bytes && session.provider_usage.turn_request_bytes > 0)
              ? session.provider_usage.turn_request_bytes : session.provider_usage.request_bytes) / 1024)} KiB estimated before transport.</p>
          <p>Input tokens: {(session.provider_usage.turn_input_tokens ?? session.provider_usage.input_tokens) ?? 'not reported'}.
            {' '}Output tokens: {(session.provider_usage.turn_output_tokens ?? session.provider_usage.output_tokens) ?? 'not reported'}.
            {(session.provider_usage.turn_missing_usage ?? 0) > 0 ? ` (${session.provider_usage.turn_missing_usage} request(s) did not report token counts.)` : ''}
            {' '}Cost is not estimated.</p>
          {!!session.provider_usage.omitted_turns && <p>{session.provider_usage.omitted_turns} older turns were omitted
            {' '}to stay within the context budget. The complete history remains in your project.</p>}
        </details>}
        {session && !needsProvider && (() => {
          const autoContext = session.model_context_mode === "attachments_only" ? [] : (session.context_preview_ids ?? []);
          const attached = [...new Set(attachments)].filter(aid => !!session.artifacts[aid]);
          const implicit = autoContext.filter(aid => !attached.includes(aid) && !!session.artifacts[aid]);
          const outgoing = [...attached, ...implicit];
          return (
            <div className="outgoing-context-note" aria-label="Images visible to AI">
              <strong>{destination ? `${destination.label} · ${destination.model || destination.cli}` : session.scripted_provider ? "Scripted provider" : session.provider_profile_id}</strong>
              <small>{session.model_context_mode === "attachments_only" ? "This brief, attached images and this turn’s results only."
                : "Includes recent conversation, project notes and tool results."}</small>
              <small className="muted">
                {outgoing.length === 0
                  ? (session.model_context_mode === "attachments_only"
                      ? "Attached images only: no project images will be sent until you attach one."
                      : "No project images in AI context yet.")
                  : `Context: ${outgoing.length} image${outgoing.length === 1 ? "" : "s"} (${attached.length} attached${implicit.length ? `, ${implicit.length} from active project` : ""}).`}
              </small>
              {destination?.kind === "cli" ? <small>CLI tools request images as needed. The CLI controls its own retention.</small>
                : outgoing.length > 0 && <small>Up to 8 previews per request, subject to size limits.</small>}
              {!!implicit.length && <div className="attachments">{implicit.map(aid =>
                <ArtifactThumb key={aid} id={aid} label={`From active project: ${session.artifacts[aid].label}`}
                  onClick={() => { useUI.getState().set({ selectedArtifact: aid }); onViewImage?.(); }} />)}</div>}
            </div>
          );
        })()}

        <div className="attachments" role="group" aria-label="Draft attachments">
          {attachments.map((id) => {
            const label = session?.artifacts?.[id]?.label ?? id.slice(0, 8);
            return (
              <div key={id}>
                <ArtifactThumb id={id} />
                <button
                  title="Remove attachment"
                  aria-label={`Remove attachment ${label}`}
                  onClick={() => onAttachments(attachments.filter((a) => a !== id))}
                >
                  <X size={12} />
                </button>
              </div>
            );
          })}
        </div>
        <textarea
          aria-label="Message your agent"
          placeholder="Make something terrible…"
          value={text}
          onChange={(e) => setText(e.target.value)}
          onPaste={onPaste}
          onKeyDown={(event) => {
            if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
              event.preventDefault();
              send();
            }
          }}
        />
        <div className="composer-actions">
          {onBrowseMaterials && <button type="button" onClick={onBrowseMaterials}>Attach material</button>}
          <button aria-label="Attach images" title="Attach images" onClick={onImport}>
            <Paperclip size={17} />
          </button>
          <span>Enter to send</span>
          <Button
            type="button"
            title="Make three different compositions; uses more steps"
            disabled={!ready || needsProvider || (!text.trim() && !attachments.length) || sending || session?.turn_running}
            onClick={() => send(3)}
            label="Three takes"
          />
          {session?.turn_running || sending ? (
            <button className="stop" onClick={() => run(() => action("chat.stop"))}>
              <Square size={13} fill="currentColor" />
              Stop
            </button>
          ) : (
            <button
              className="send"
              aria-label="Send message"
              disabled={!ready || needsProvider || (!text.trim() && !attachments.length) || sending}
              onClick={() => send()}
            >
              <ArrowUp size={19} />
            </button>
          )}
        </div>
      </div>
      <div className="chat-foot">
        <span>You can change every step.</span>
        {errorAction === "retry-turn" && (
          <Button
            disabled={needsProvider || session?.turn_running || sending}
            title="Retry failed provider turn"
            onClick={() => run(() => action("chat.retry"))}
            label="Retry turn"
            icon={RotateCcw}
            iconSize={11}
          />
        )}
      </div>
    </section>
  );
}

const ChatMarkdown = memo(function ChatMarkdown({ text }: { text: string }) {
  return (
    <Markdown
      allowedElements={[
        "p",
        "strong",
        "em",
        "code",
        "pre",
        "ul",
        "ol",
        "li",
        "blockquote",
        "h1",
        "h2",
        "h3",
        "hr",
        "br",
        "a",
      ]}
      components={{
        a: ({ href, children }) => (
          <a
            href={href}
            target="_blank"
            rel="noopener noreferrer"
            onClick={(event) => {
              event.preventDefault();
              if (href && /^https?:\/\//i.test(href)) {
                run(() => openLink(href));
              }
            }}
          >
            {children}
          </a>
        ),
      }}
    >
      {text}
    </Markdown>
  );
});
