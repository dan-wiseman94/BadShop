"""One agent turn (spec §5.4): ask the model, run its tool calls through the session with approvals,
feed the results back, and repeat until it answers without calls, the user stops it, the step budget
runs out, or it keeps making invalid calls."""

import asyncio
import hashlib
import json
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from badshop.agent.approval import ApprovalGate, needs_approval
from badshop.agent.context import (CHANGES_NOTE, build_messages, image_placeholder, model_result,
                                   tool_definitions, validate_request_budget)
from badshop.agent.provider import Provider, ProviderError, Reply, ToolCallRequest
from badshop.session.invocation_policy import ExecutionBudget, FINISH_TOOLS
from badshop.engine.errors import EngineError
from badshop.session.models import ArtifactMeta, Message, Part, Step
from badshop.session.session import RUNNABLE, Emit, Session
from badshop.tools import registry

Blocking = Callable[..., Awaitable[Any]]  # asyncio.to_thread, or the server's locked version of it

STOPPED = "stopped by the user"
FAILED = "the turn failed"


@dataclass
class TurnConfig:
    approval_mode: str = "ask_changes"  # read at every call: the server can switch it mid-turn
    step_budget: int = 40  # executed steps per turn
    max_invalid: int = 3  # consecutive invalid calls end the turn
    max_requests: int = 25  # total model completion requests per turn
    max_duration_s: float = 300.0  # wall-clock seconds across model requests in one turn
    before_request: Callable[[], None] | None = None  # recheck the app's current network policy
    pause_requested: bool = False
    budget: ExecutionBudget = field(init=False)

    def __post_init__(self):
        self.budget = ExecutionBudget(self.step_budget)


def _arguments(call: ToolCallRequest) -> dict:
    args = call.arguments
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except (ValueError, RecursionError):  # deep nesting ("[[[[..." to the token limit) is RecursionError
            raise EngineError(f"the arguments for {call.name} are not valid JSON",
                              hint="send the arguments as one JSON object") from None
    if not isinstance(args, dict):
        raise EngineError(f"the arguments for {call.name} must be a JSON object",
                          hint="send the arguments as one JSON object")
    return args


def _error_text(e: EngineError) -> str:
    return f"error: {e.message}" + (f"\nhint: {e.hint}" if e.hint else "")


def _conversation_call(call: ToolCallRequest) -> dict:
    args = call.arguments if isinstance(call.arguments, str) else json.dumps(call.arguments)
    entry = {"id": call.id, "name": call.name, "arguments": args}
    if call.thought_signature:
        entry["provider_metadata"] = {'google.thought_signature': call.thought_signature}
    return entry


# The functions below run through `blocking` (a worker thread), like every other session call.

def _attachments(session: Session, refs: list[str]) -> list[ArtifactMeta]:
    return [session.artifacts.meta[session.artifacts.resolve(r)] for r in refs]


def _record(session: Session, *entries: dict) -> None:
    """Append to the canonical conversation transcript. It is session state like any other, so the autosave
    hook hears of it: a restored session never has a call whose answer was only in memory."""
    from badshop.session.conversation import canonical
    session.data.transcript.extend(canonical(entry) for entry in entries)
    session.on_change()


def _changes_note(session: Session) -> Message | None:
    """The user's changes since the agent's last turn as one system note, taken, recorded and added to the
    chat in one call: a Stop that lands while it runs can't lose them (spec 5.3)."""
    changes = session.take_changes()
    if not changes:
        return None
    note = "\n".join([CHANGES_NOTE, *(f"- {c}" for c in changes)])
    # Show edits locally, but never turn them into a provider instruction on strict retries.
    if session.data.model_context_mode != "attachments_only":
        _record(session, {"role": "user", "content": note})
    return session.add_message("system_note", [Part(type="text", text=note)])


def _find(session: Session, step_id: str) -> Step | None:
    """The step, or None when the user deleted it (Session.step would raise)."""
    return next((s for s in session.data.steps if s.id == step_id), None)


def _as_it_is(step: Step) -> str:
    """The answer for a call whose step something other than this turn settled while it waited: how it
    ended (a run's result, a rejection and its note), or what it is now."""
    if step.status in ("done", "error", "rejected") and step.result_text:
        return model_result(step)
    return f"not run: the user changed this step (it is {step.status} now)"


def _propose(session: Session, message_id: str, tool: str, raw: dict, actor: str,
             reason: str | None, allowed_refs: set[str] | None = None) -> tuple[Step, dict | None]:
    """Propose the call as a step of the reply's message. Returns the step and the message as JSON, now
    listing it (dumped here, under the caller's lock)."""
    step = session.propose(tool, raw, actor, reason, allowed_refs=allowed_refs)
    message = next((m for m in session.data.messages if m.id == message_id), None)
    if message is None:
        return step, None
    message.step_ids.append(step.id)
    session.on_change()
    return step, message.model_dump(mode="json")


def _reject(session: Session, step_id: str, note: str) -> str:
    """Carry out the user's rejection. Returns what the model hears back."""
    step = _find(session, step_id)
    if step is None:
        return "not run: the user deleted this step"
    if step.status not in RUNNABLE:  # settled elsewhere while it waited: answer with what happened
        return _as_it_is(step)
    session.reject(step_id, note)
    return f"rejected by user: {note}"


def _execute(session: Session, step_id: str, params: dict | None,
             cancel: threading.Event, budget: ExecutionBudget) -> tuple[str, list[str]]:
    """Run an approved step through shared admission and return what the model hears back plus new outputs."""
    step = _find(session, step_id)
    if step is None:
        return "not run: the user deleted this step", []
    if step.status not in RUNNABLE:  # settled elsewhere while it waited: answer with what happened
        return _as_it_is(step), list(step.outputs)
    step = session.run_approved(step_id, params, cancel=cancel, budget=budget)
    if step.status == 'rejected':
        return model_result(step), []
    text = model_result(step)  # structured coordinates and bounded untrusted source text for the model
    if params is not None:
        text = f"the user edited the parameters before it ran: {json.dumps(step.params)}\n{text}"
    return text, list(step.outputs)


def _wind_up(session: Session, message_id: str | None, unanswered: dict[str, str | None], note: str) -> None:
    """After Stop (or a failure): reject the steps this turn left waiting, and answer every call left
    without a result, so the transcript stays one a provider accepts. Only steps still `proposed` or
    `approved` are rejected; a step something else settled is answered as it is, a deleted one as deleted,
    and nothing here raises over a step that changed or is gone."""
    message = next((m for m in session.data.messages if m.id == message_id), None)
    ours = [*(message.step_ids if message else []), *(s for s in unanswered.values() if s)]
    stopped = set()
    for step_id in dict.fromkeys(ours):
        step = _find(session, step_id)
        if step is not None and step.status in RUNNABLE:
            session.reject(step_id, note)
            stopped.add(step_id)
    entries = []
    for call_id, step_id in unanswered.items():
        step = _find(session, step_id) if step_id else None
        if step_id is None or step_id in stopped:
            content = f"not run: {note}"
        elif step is None:  # it finished, then the user deleted it, before this turn could answer
            content = "the user deleted this step"
        else:
            content = _as_it_is(step)  # a result that came in as Stop landed, or a step settled elsewhere
        entries.append({"role": "tool", "tool_call_id": call_id, "content": content})
    if entries:
        _record(session, *entries)


async def _to_the_end(aw: Awaitable[None]) -> None:
    """Finish the wind-up even if the turn is cancelled again (chat.stop, then the client going away;
    on_client_gone, then close()), then pass that cancellation on."""
    task = asyncio.ensure_future(aw)
    again = False
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            again = True
    task.result()
    if again:
        raise asyncio.CancelledError


class _Turn:
    def __init__(self, session: Session, provider: Provider, gate: ApprovalGate, cfg: TurnConfig,
                 emit: Emit, blocking: Blocking):
        self.session, self.provider, self.gate, self.cfg = session, provider, gate, cfg
        self.emit, self.blocking = emit, blocking
        self.allowed_refs: set[str] | None = None
        self.invalid = 0  # consecutive invalid calls
        self.message_id: str | None = None  # the assistant message of the reply being handled
        self.unanswered: dict[str, str | None] = {}  # its call ids without a result -> their step ids
        self.inflight: asyncio.Task | None = None  # the session call under way
        self.stopping: threading.Event | None = None  # the executing step's own stop signal: Stop sets it
        self.error_details: dict = {}
        self.error: str | None = None  # the provider's error message

    async def call(self, fn: Callable, *args: Any) -> Any:
        """`fn(*args)` through `blocking`, shielded from cancellation: Stop waits for it to end rather
        than abandon a thread halfway through changing the session."""
        self.inflight = asyncio.ensure_future(self.blocking(fn, *args))
        result = await asyncio.shield(self.inflight)
        self.inflight = None
        return result

    async def message(self, role: str, parts: list[Part]) -> str:
        m = await self.call(self.session.add_message, role, parts)
        self.emit("message.done", {"message": m.model_dump(mode="json")})
        return m.id

    async def answer(self, call_id: str, content: str, invocation_id: str | None = None) -> None:
        self.unanswered.pop(call_id, None)  # before recording: Stop must never answer a call twice
        await self.call(_record, self.session, {"role": "tool", "tool_call_id": call_id, "content": content,
                                               "invocation_id": invocation_id})

    async def answer_rest(self, content: str) -> None:
        for call_id in list(self.unanswered):
            await self.answer(call_id, content)

    def delta(self, chunk: str) -> None:
        self.emit("message.delta", {"text": chunk})

    async def run(self, text: str, images: list[ArtifactMeta], *, retry: bool = False) -> str:
        note = await self.call(_changes_note, self.session)
        if note is not None:
            self.emit("message.done", {"message": note.model_dump(mode="json")})
        if not retry:
            lines = ([text] if text else []) + [image_placeholder(m) for m in images]
            await self.call(_record, self.session, {"role": "user", "content": "\n".join(lines)})
            await self.message("user", ([Part(type="text", text=text)] if text else [])
                               + [Part(type="image", artifact_id=m.id) for m in images])
        if getattr(self.session.data, "model_context_mode", "project") == "attachments_only":
            if retry:
                from badshop.agent.context import turn_attachment_scope
                explicit, outputs = await self.call(turn_attachment_scope, self.session)
                self.allowed_refs = set(explicit) | outputs
            else:
                self.allowed_refs = {m.id for m in images}
        else:
            self.allowed_refs = None
        tools = tool_definitions()
        # Continuation envelopes are optional and tied to this exact adapter,
        # configured model and branch. They never authorize document operations.
        scope = json.dumps([type(self.provider).__module__, type(self.provider).__qualname__,
                            self.provider.actor, self.provider.model,
                            self.session.data.id, self.session.data.active_branch_id, 1])
        self.continuation_scope = hashlib.sha256(scope.encode()).hexdigest()
        turn_started = time.monotonic()
        turn_requests = 0
        turn_duration_ms = 0.0
        turn_input_tokens = 0
        turn_output_tokens = 0
        turn_has_input = False
        turn_has_output = False
        turn_missing_usage = 0
        turn_request_bytes = 0
        while True:
            if self.cfg.pause_requested:
                return "paused"
            if turn_requests >= self.cfg.max_requests:
                self.error = f"Turn paused after {self.cfg.max_requests} model requests; send a message to continue."
                return "request_budget"
            if (time.monotonic() - turn_started) >= self.cfg.max_duration_s:
                return self._time_limit()
            messages = await self.call(build_messages, self.session,
                                       self.provider.context_policy.full_image_ids,
                                       self.provider.context_policy.continuation_metadata, self.continuation_scope)
            try:
                validate_request_budget(messages, tools)
                if self.cfg.before_request is not None:
                    self.cfg.before_request()
                started = time.monotonic()
                remaining = self.cfg.max_duration_s - (started - turn_started)
                if remaining <= 0:
                    return self._time_limit()
                deadline = asyncio.timeout(remaining)
                try:
                    async with deadline:
                        reply = await self.provider.complete(messages, tools, self.delta)
                except TimeoutError:
                    if not deadline.expired():
                        raise  # preserve an independent transport timeout
                    return self._time_limit()
                duration_ms = (time.monotonic() - started) * 1000
                request_bytes = len(json.dumps({'messages': messages, 'tools': tools}, ensure_ascii=True).encode('ascii'))
                turn_requests += 1
                turn_duration_ms += duration_ms
                turn_request_bytes += request_bytes
                if reply.input_tokens is not None:
                    turn_input_tokens += reply.input_tokens
                    turn_has_input = True
                if reply.output_tokens is not None:
                    turn_output_tokens += reply.output_tokens
                    turn_has_output = True
                if reply.input_tokens is None or reply.output_tokens is None:
                    turn_missing_usage += 1
                self.completion = {
                    'requested_model': self.provider.model,
                    'actual_model': reply.actual_model,
                    'input_tokens': reply.input_tokens,
                    'output_tokens': reply.output_tokens,
                    'duration_ms': duration_ms,
                    'request_bytes': request_bytes,
                    'turn_requests': turn_requests,
                    'turn_duration_ms': turn_duration_ms,
                    'turn_input_tokens': turn_input_tokens if turn_has_input else None,
                    'turn_output_tokens': turn_output_tokens if turn_has_output else None,
                    'turn_missing_usage': turn_missing_usage,
                    'turn_request_bytes': turn_request_bytes,
                }
                from badshop.session.conversation import bounded_history
                history = self.session.data.transcript
                self.completion['omitted_turns'] = (sum(entry.get('role') == 'user' for entry in history)
                    - sum(entry.get('role') == 'user' for entry in bounded_history(history)))
            except ProviderError as e:
                self.error = str(e)
                if e.category != 'unknown' or not e.retryable:
                    self.error_details = {'error_category': e.category, 'retryable': e.retryable}
                return "provider_error"
            reason = await self.handle(reply)
            if reason:
                return reason

    def _time_limit(self) -> str:
        self.error = f"Turn paused after {self.cfg.max_duration_s:g}s; send a message to continue."
        return "time_budget"

    async def handle(self, reply: Reply) -> str | None:
        entry: dict = {"role": "assistant", "content": reply.text}
        if getattr(self, 'completion', None):
            entry['completion'] = self.completion
        if reply.tool_calls:  # OpenAI's shape: content may be null when the reply only calls tools
            entry.update(content=reply.text or None, calls=[_conversation_call(c) for c in reply.tool_calls])
            entry['continuation_scope'] = getattr(self, 'continuation_scope', None)
        self.unanswered = {c.id: None for c in reply.tool_calls}
        await self.call(_record, self.session, entry)
        self.message_id = await self.message("assistant",
                                             [Part(type="text", text=reply.text)] if reply.text else [])
        if not reply.tool_calls:
            return "done"
        why = reply.text.strip()[:500] or None  # the model's stated reason, shown on approval cards
        for call in reply.tool_calls:
            if self.cfg.pause_requested or (self.session.data.pause_before_finish and call.name in FINISH_TOOLS):
                await self.answer_rest("not run: paused for manual corrections; wait for the user to resume")
                return "paused"
            if self.cfg.budget.exhausted:
                await self.answer_rest(f"not run: this turn's budget of {self.cfg.step_budget} steps is used "
                                       "up; the user can send a message to continue")
                return "budget"
            await self.handle_call(call, why)
            if self.invalid >= self.cfg.max_invalid:
                await self.answer_rest(f"not run: {self.cfg.max_invalid} invalid calls in a row ended the "
                                       "turn")
                return "invalid_calls"
        return None

    async def handle_call(self, call: ToolCallRequest, why: str | None) -> None:
        try:
            spec = registry.get(call.name)
            args = _arguments(call)
            step, message = await self.call(_propose, self.session, self.message_id, call.name, args,
                                            self.provider.actor, why, self.allowed_refs)
        except EngineError as e:  # bad JSON, unknown tool, bad or user-only parameters, unknown artifact
            self.invalid += 1
            await self.answer(call.id, _error_text(e))
            return
        self.invalid = 0
        self.unanswered[call.id] = step.id
        if message is not None:  # the reply again, now listing the step: clients upsert messages by id
            self.emit("message.done", {"message": message})
        params = None
        if step.lock_review or needs_approval(spec, self.cfg.approval_mode):
            decision = await self.gate.request(step)
            if decision.decision == "reject":
                content = await self.call(_reject, self.session, step.id, decision.note or "no reason given")
                await self.answer(call.id, content, step.invocation_id)
                return
            params = decision.params if decision.decision == "edit" else None
            step.lock_approved = True
        self.stopping = threading.Event()  # one per step: it goes with this call and no other
        content, outputs = await self.call(_execute, self.session, step.id, params, self.stopping, self.cfg.budget)
        if self.allowed_refs is not None and outputs:
            self.allowed_refs.update(outputs)
        self.stopping = None
        await self.answer(call.id, content, step.invocation_id)

    async def stop(self, note: str) -> None:
        """Stop mid-turn: reject waiting approvals, stop the step being executed, let the session call under
        way finish, then leave the session and its transcript consistent."""
        self.gate.cancel_all(note)
        if self.stopping is not None:  # this step's call only, whether or not it has reached the executor
            self.stopping.set()
        if self.inflight is not None:
            await asyncio.wait([self.inflight])  # a stopped tool ends at once; its step records how it ended
        await self.blocking(_wind_up, self.session, self.message_id, dict(self.unanswered), note)


async def run_turn(session: Session, provider: Provider, gate: ApprovalGate, text: str,
                   attachments: list[str], cfg: TurnConfig, emit: Emit,
                   blocking: Blocking = asyncio.to_thread, *, retry: bool = False) -> str:
    """Run one turn and return why it ended: "done", "budget", "invalid_calls" or "provider_error".

    With retry=True, resume the persisted transcript at the next provider completion without adding
    another user message or replaying completed tools. The server only permits this after a provider error.

    Stop is cancelling the task that runs this: pending approvals are rejected, a running tool is killed,
    `turn.finished {"reason": "stopped"}` is emitted and CancelledError propagates. Any other exception
    ends the turn with `turn.finished {"reason": "error"}` and propagates. A cancel that lands while the
    turn winds up (a second Stop, or a Stop on a failing turn) waits for the wind-up to end, then
    propagates. An attachment that doesn't resolve raises EngineError before anything is recorded or
    emitted."""
    images = [] if retry else await blocking(_attachments, session, attachments)
    turn = _Turn(session, provider, gate, cfg, emit, blocking)
    emit("turn.started", {})
    try:
        reason = await turn.run(text, images, retry=retry)
    except asyncio.CancelledError:
        try:
            await _to_the_end(turn.stop(STOPPED))
        finally:
            emit("turn.finished", {"reason": "stopped"})
        raise
    except Exception as e:
        try:
            await _to_the_end(turn.stop(FAILED))
        finally:
            emit("turn.finished", {"reason": "error", "error": f"{type(e).__name__}: {e}"})
        raise
    emit("turn.finished", {"reason": reason, **({"error": turn.error} if turn.error else {}), **turn.error_details})
    return reason
