"""CoreApp: the headless core behind the local API (spec 5.6, 7).

It owns the open session, the tool executor, the approval gate and the agent turn. JSON-RPC methods
become session calls; session changes become events for every subscriber. No sockets here:
server/ws.py (Task 13) connects clients and calls `dispatcher.handle`, `subscribe` and
`on_client_gone`."""

import asyncio
import base64
import binascii
import contextlib
import io
import hmac
import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid
from contextlib import nullcontext
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from contextvars import ContextVar
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, ValidationError

from badshop import files
from badshop.agent import approval
from badshop.agent.approval import ApprovalGate
from badshop.session.invocation_policy import FINISH_TOOLS
from badshop.agent.fake import ScriptedProvider
from badshop.agent.provider import Provider, ProviderError
from badshop.providers import local_vision, profiles
from badshop.providers.litellm_provider import LiteLLMProvider, close_clients
from badshop.providers.perplexity_provider import MODEL_PREFIX as PERPLEXITY_PREFIX, PerplexityProvider
from badshop.providers.cli_provider import CLIProvider, discover_clis, inspect_cli
from badshop.providers.cli_turn import run_cli_turn
from badshop.agent.loop import TurnConfig, _to_the_end, run_turn
from badshop.engine import assets, manifest
from badshop.engine.common import fit, has_alpha, to_rgb
from badshop.engine.errors import EngineError
from badshop.server import local_runtime, materials_api, rpc
from badshop.server.rpc import INVALID_PARAMS, Dispatcher, RpcError
from badshop.server.protocol import DocumentContext, GLOBAL_EVENTS
from badshop.server.contracts import METHODS
from badshop.server.run_state import RunState
from badshop.server.grants import AdapterGrant, AdapterGrants
from badshop.server.settings import ApprovalMode, RecentProject, Settings, load_settings, save_settings
from badshop.session import branches, project
from badshop.session.library import AssetDetails, AssetLibrary
from badshop.session.novelty import NoveltyMemory, NoveltyMode
from badshop.session.execution import Executor
from badshop.session.models import Source, Step
from badshop.session.session import RUNNABLE, Session
from badshop.session.worker import WorkerExecutor
from badshop.tools import REGISTRY, registry, runner

log = logging.getLogger("badshop.server")
_COMMIT_EVENTS: ContextVar[list | None] = ContextVar('commit_events', default=None)

Send = Callable[[str], Awaitable[None]]
SessionName = Annotated[str, Field(min_length=1, max_length=200)]
DocumentRevision = Annotated[int, Field(strict=True, ge=0)]
DiscardUnsaved = Annotated[bool, Field(strict=True)]
MaxPx = Annotated[int, Field(ge=16, le=4096)]
Verdict = Literal["approve", "reject", "edit"]
MAX_IMPORT_BYTES = 200 * 2**20  # a picked file bigger than this is refused before it is read
MAX_PASTE_BYTES = 47 * 2**20  # base64 plus JSON must fit ws.MAX_MESSAGE; see app/src/data.ts
UPDATE_STOP_TIMEOUT_S = 15.0
DOWNLOAD_PROGRESS_INTERVAL_S = 0.2
CHAT_DELTA_INTERVAL_S = 0.04
CHAT_DELTA_BATCH_CHARS = 16 * 1024
NO_PROVIDER_HINT = "add a profile with providers.save and select it with providers.select, or use badshop chat --model"


@dataclass
class _Download:
    cancel: threading.Event
    task: asyncio.Task
    next_progress_at: float = float("-inf")


def _user_path(path: str) -> Path:
    """A path the user picked in a file dialog. Relative paths would depend on the core's working
    folder, so they are refused, and so is "~name/..." for a user this computer doesn't have."""
    try:
        p: Path | None = files.expand_user_path(path)
    except RuntimeError:  # pathlib can't find that user's home folder
        p = None
    if p is None or not p.is_absolute():
        raise EngineError(f"{path} is not an absolute path", hint="pick the file with the file dialog")
    return p


def _in_autosave_folder(p: Path) -> bool:
    """A file there is badshop's, never the user's project: the next launch's claim_autosave moves the
    autosave aside. Touches the disk (it resolves links), so it runs in a worker thread."""
    try:
        return p.resolve().parent == project.autosave_path().parent.resolve()
    except (OSError, RuntimeError):  # a symlink loop (Python 3.12 raises RuntimeError): not that folder
        return False


def _too_big(name: str, limit: int, hint: str = "use a smaller copy") -> EngineError:
    return EngineError(f"{name} is too big to import",
                       hint=f"the limit is {limit // 2**20} MiB. {hint}")


def _read_import(path: Path) -> bytes:
    try:
        if path.stat().st_size > MAX_IMPORT_BYTES:
            raise _too_big(path.name, MAX_IMPORT_BYTES)
        return path.read_bytes()
    except OSError as e:
        raise EngineError(f"can't read {path} ({e.strerror or e})",
                          hint="check that the file exists and is readable") from None


def _pasted_size(data: str) -> int:
    """The bytes valid base64 `data` decodes to, known from its length alone (the padding comes off)."""
    return len(data) * 3 // 4 - data[-2:].count("=")


def _decode_paste(data: str) -> bytes:
    """Pasted image bytes. Runs in a worker thread: a big paste must not stall the event loop."""
    try:
        return base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise RpcError(INVALID_PARAMS, "data is not base64") from None


def _write_json(path: Path, value: Any) -> None:
    try:
        path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    except OSError as e:
        raise EngineError(f"can't write {path} ({e.strerror or e})",
                          hint="check that the folder exists and is writable") from None


def _artifact_payload(session: Session, ref: str, max_px: int | None) -> dict:
    """The artifact's stored bytes, or (with max_px) a PNG no bigger than max_px on its longest side."""
    store = session.artifacts
    aid = store.resolve(ref)
    meta = store.meta[aid]
    from badshop.server.media_wire import BINARY_ARTIFACTS, MAX_BYTES
    if max_px is None:
        if store.size(aid) > MAX_BYTES:
            raise EngineError('the original exceeds the image view budget', hint='request a thumbnail or export the original')
        data, mime = store.data(aid), meta.mime
    else:
        def render():
            with store.image(aid) as im:
                converted = im.convert("RGBA") if has_alpha(im) else to_rgb(im)
                try:
                    small, _ = fit(converted, max_px)
                    try:
                        with io.BytesIO() as buf:
                            small.save(buf, "PNG")
                            return buf.getvalue()
                    finally:
                        if small is not converted:
                            small.close()
                finally:
                    converted.close()
        data = store.representation(aid, ('thumbnail-v1', 0, max_px, 'alpha-preserved', 'PNG'), render)
        mime = 'image/png'
    return {"meta": meta.model_dump(mode="json"), "mime": mime,
            "data": data if BINARY_ARTIFACTS.get() else base64.b64encode(data).decode("ascii")}


def _tool_entry(spec: registry.ToolSpec, trusted: bool) -> dict:
    return {"name": spec.name, "summary": spec.summary, "description": spec.description,
            "category": spec.category, "mutates": spec.mutates, "network": spec.network,
            "read_only": spec.read_only, "writes_files": spec.writes_files,
            "cli_positionals": list(spec.params.POSITIONAL), "cli_flags": spec.params.FLAGS,
            "schema": registry.ui_schema(spec) if trusted else registry.llm_schema(spec)}


_MATERIAL_PUBLICATION: ContextVar[threading.Event | None] = ContextVar('material_publication', default=None)


class CoreApp:
    """Create it inside the running event loop (it binds to that loop), and `await close()` when done."""

    def __init__(self, settings: Settings | None = None,
                 executor_factory: Callable[..., Executor] = WorkerExecutor,
                 *, hosted: bool | None = None):
        self._loop = asyncio.get_running_loop()
        self.core_instance_id = uuid.uuid4().hex
        self._hosted = (bool(hosted) if hosted is not None
                        else os.getenv("BADSHOP_HOSTED", "").strip().lower() in {"1", "true", "yes"})
        self._event_seq = 0
        self._event_lock = threading.Lock()
        self._view_lock = threading.Lock()
        self._recovery_eligible = False
        self._restored_operations: list[dict] = []
        self.settings = settings if settings is not None else load_settings()
        # The last run's autosave, moved aside before this run can autosave over it: the restore offer
        # (spec 9, 10) that session.get reports and session.restore takes.
        self._restorable = self._claim_autosave()
        self._executor_factory = executor_factory
        self._executor = self._new_executor()
        # Reuse worker supervision for decoding, with its own worker so a long
        # editing tool cannot prevent previews or imports from responding.
        self._decoder = self._executor_factory(timeout_s=30.0, max_rss_mb=1024)
        self._approval_preview_running = False
        self._lock = asyncio.Lock()  # one session call (and so one tool) at a time
        self._media_slots = asyncio.Semaphore(2)
        self._media_pending = 0
        self._settings_lock = asyncio.Lock()  # serialize policy transition and persisted acknowledgement
        self._network_transition = False
        self._update_leases: dict[str, asyncio.Event] = {}
        self._provider_probes: set[asyncio.Task] = set()
        self._subscribers: dict[asyncio.Queue, asyncio.Task] = {}
        self._tasks: set[asyncio.Task] = set()  # background work (auto replays, cleanups)
        self._run: RunState | None = None
        self._starting = False  # a provider/keychain lookup reserved the next turn
        self._start_generation = 0  # Stop invalidates a lookup even before _turn exists
        self._approval_generation = 0  # disconnect/replacement also invalidates proposals still being saved
        self._switching = 0  # session.new / session.open calls under way: no turn may start meanwhile
        self._provider: Provider | None = None
        self._connection: tuple[str, str] | None = None
        self._cli_providers: dict[tuple[str, str], CLIProvider] = {}
        self._grants = AdapterGrants()
        self._local_runtime = local_runtime.LocalVisionRuntime()
        self._local_vision = local_vision.LocalVisionProvider(self._local_runtime.endpoint, local_runtime.available)
        self._retired_clis: list[CLIProvider] = []
        self._cli_cancels: dict[int, tuple[Step, threading.Event]] = {}
        self._retry_session: Session | None = None
        self._profiles_error: EngineError | None = None
        try:
            self._profiles = profiles.load_profiles()
        except EngineError as e:
            self._profiles, self._profiles_error = {}, e
            log.warning("provider profiles could not be loaded; tools and sessions remain available")
        self._dirty = False  # the session changed since the last autosave
        # Autosave is recovery, not a user Save. Revisions never repeat during this core's lifetime,
        # including when a saved session id is opened again, so dialogs can safely guard replacement.
        self._document_revision = 0
        self._saved_revision = 0
        self._closed = False
        # Two gates: the in-app turn's (Stop cancels it) and the CLI agents' (only a closed UI, a new or
        # opened session, or close() cancels it). Both check an edit's image ids against the open session.
        self.gate = ApprovalGate(self._emit, resolve=self._resolve_ref)
        self._cli_gate = ApprovalGate(self._emit, resolve=self._resolve_ref)
        self.path: Path | None = None  # the project file the session was opened from or saved to
        self.session = self._new_session("Untitled")
        self._dirty = False  # nothing autosaves until the session changes: an untouched core leaves none
        self._recovery_eligible = False
        self._prev_progress = assets.PROGRESS
        assets.PROGRESS = self._on_progress
        self._downloads: dict[str, _Download] = {}
        self._prev_cancel = assets.CANCEL
        assets.CANCEL = self._download_cancelled
        self.dispatcher = Dispatcher(contracts=METHODS, check_context=self._check_request_context,
                                     execute_operation=self._execute_operation)
        self._register()
        self.library = AssetLibrary(decoder=getattr(self._decoder, "decode", None))
        self.novelty = NoveltyMemory()
        from badshop.server.media_api import register as register_media
        register_media(self)
        from badshop.server.packs_api import register as register_packs
        register_packs(self)
        from badshop.server.retro_api import register as register_retro
        register_retro(self)
        self._stop_materials = materials_api.register(self)
        self._committed_view = self._capture_committed_view()

    # --- plumbing -------------------------------------------------------------------------------

    @property
    def _turn(self) -> asyncio.Task | None:
        return self._run.task if self._run else None

    @property
    def _turn_cfg(self) -> TurnConfig | None:
        return self._run.config if self._run and self._run.task else None

    @property
    def _cli_turn_actor(self) -> str | None:
        return self._run.cli_actor if self._run and self._run.task else None

    def _new_executor(self) -> Executor:
        return self._executor_factory(timeout_s=self.settings.tool_timeout_s,
                                      max_rss_mb=self.settings.tool_memory_mb)

    def _output_dir(self) -> Path:
        chosen = self.settings.output_dir
        return Path(chosen).expanduser() if chosen else files.default_output_dir()

    def _session_kw(self) -> dict:
        """What every session is made with; `_own` gives it its emit once it exists."""
        if getattr(self._decoder, "_closed", False):
            with contextlib.suppress(Exception):
                self._decoder.close()
            self._decoder = self._executor_factory(timeout_s=30.0, max_rss_mb=1024)
            if hasattr(self, "library"):
                self.library.decoder = getattr(self._decoder, "decode", None)
        return {"executor": self._executor, "output_dir": self._output_dir(), "on_change": self._changed,
                "decoder": getattr(self._decoder, "decode", None)}

    def _own(self, session: Session) -> Session:
        """Only the open session can publish changes. Cleanup of an old session
        must not be stamped with the replacement document's wire context."""
        def emit(method: str, params: dict) -> None:
            if self.session is session:
                self._emit(method, params)

        def changed() -> None:
            if getattr(self, "session", None) is session:
                self._changed()

        session.emit = emit
        session.on_change = changed
        session.no_remote = self.settings.no_remote
        session.source_defaults = {'allow_sources': self.settings.source_allowlist,
                                   'rights': self.settings.rights_filter, 'orientation': self.settings.source_orientation}
        return session

    def _new_session(self, name: str) -> Session:
        session = self._own(Session.new(name, **self._session_kw()))
        session.data.approval_mode = self.settings.approval_mode
        # Pinned image ids belong to one project; new documents have no such artifacts.
        session.data.creative = self.settings.creative_defaults.model_copy(update={"source_roles": {}}, deep=True)
        if local_vision.PROFILE_ID in self._profiles and local_runtime.available():
            session.data.provider_profile_id = local_vision.PROFILE_ID
        return session

    def _changed(self) -> None:  # Session.on_change: called from whichever thread changed it
        self._document_revision += 1
        self._dirty = True
        self._recovery_eligible = True

    def _resolve_ref(self, ref: str) -> str:  # the gates' check of an edit's image ids (thread-safe, no disk)
        return self.session.artifacts.resolve(ref)

    def _log(self, level: str, message: str) -> None:
        self._emit("core.log", {"level": level, "message": message})

    @staticmethod
    def _claim_autosave() -> Path | None:
        """Keep the last run's autosave for the restore offer. claim_autosave never raises (a file it can't
        move stays for the next launch); should it ever, that only costs the offer: it is logged (no client
        is connected yet) and the core starts anyway."""
        try:
            return project.claim_autosave()
        except (EngineError, OSError) as e:
            log.warning("can't keep the last autosave to offer restoring it: %s", getattr(e, "message", e))
            return None

    def _autosave(self, *, strict=False) -> None:
        """Commit under the document lock; mutations cannot acknowledge failed durability."""
        if not self._dirty and not self._restored_operations:
            return
        try:
            if self._restored_operations:
                project.autosave(self.session, extra_operations=tuple(self._restored_operations))
            else:
                project.autosave(self.session)
        except (EngineError, OSError) as e:
            self._log("warning", f"autosave failed: {getattr(e, 'message', e)}")
            if strict:
                raise
        else:
            self._dirty = False  # a failed recovery write must be retried, including on close
            self._restored_operations.clear()
            self._refresh_committed_view()
        if hasattr(self, "novelty") and self.settings.remember_history and self.session.data.creative.remember_history:
            try:
                self.novelty.remember(self.session)
            except (EngineError, OSError):
                log.warning("creative history could not be updated")

    async def _operation_get(self, actor: str, operation_id: Annotated[str, Field(pattern=r'^[0-9a-f]{32}$')]) -> dict:
        from badshop.session import recovery
        def read():
            paths = [project.autosave_path()]
            if self._restorable and self._restorable.suffix == '.sqlite':
                paths.append(self._restorable)
            for path in paths:
                receipt = recovery.operation(path, operation_id)
                if receipt:
                    result = {key: receipt[key] for key in ('id', 'method', 'document_id', 'status', 'created_at', 'result')}
                    document = self.session if path == project.autosave_path() else recovery.load(path)
                    try:
                        steps = [*document.data.steps, *(step for branch in document.data.branches.values()
                                  for step in document.data.branch_state(branch).steps)]
                        result['steps'] = list({step.invocation_id: {
                            'invocation_id': step.invocation_id, 'step_id': step.id, 'status': step.status,
                            'batch_row': step.batch_row, 'batch_item': step.batch_item,
                        } for step in steps if step.operation_id == operation_id}.values())
                    finally:
                        if document is not self.session:
                            document.artifacts.close()
                    return result
            return {'id': operation_id, 'status': 'not_found'}
        async with self._lock:
            return await asyncio.to_thread(read)

    async def _storage_inspect(self, actor: str) -> dict:
        from badshop.session import recovery
        async with self._lock:
            def inspect():
                return {'recovery': recovery.inspect(project.autosave_path().parent), 'library': self.library.issues()}
            return await asyncio.to_thread(inspect)

    async def _execute_operation(self, method, params, actor, invoke):
        from badshop.session import recovery
        identity = rpc.OPERATION_ID.get() or uuid.uuid4().hex
        owner = rpc.REQUEST_OWNERSHIP.get()
        document = owner.context.document_id if owner else self.session.data.id
        branch = owner.context.branch_id if owner else self.session.data.active_branch_id
        fingerprint = hashlib.sha256(recovery._encoded([method, params, actor, document, branch])).hexdigest()
        receipt = {'id': identity, 'fingerprint': fingerprint, 'method': method,
                   'document_id': document, 'status': 'pending', 'created_at': time.time(), 'result': None}
        # Intent publication is serialized with all document writes. Never replay a
        # pending receipt: a worker or external file write may already have run.
        def begin():
            paths = [project.autosave_path()]
            if self._restorable and self._restorable.suffix == '.sqlite':
                paths.append(self._restorable)
            for path in paths:
                try:
                    found = recovery.operation(path, identity)
                except EngineError:
                    # A damaged previous launch must not disable a newly owned
                    # document. Old/legacy requests cannot prove that boundary
                    # and remain fail-closed; the active receipt store never skips.
                    if path == project.autosave_path() or owner is None:
                        raise
                    self._check_request_context(owner)
                    continue
                if found is not None:
                    return found
            if owner:
                self._check_request_context(owner)
            if reason := self.session.read_only_reason():
                if method not in ('session.new', 'session.open', 'session.upload', 'session.download',
                                  'session.restore', 'session.save', 'session.save_as',
                                  'export', 'chat.stop', 'chat.pause', 'recipes.stop'):
                    raise EngineError(reason)
            if method in ('session.new', 'session.open', 'session.upload', 'session.restore'):
                self._guard_replacement(params.get('expected_revision'), params.get('discard_unsaved', False))
            return recovery.record_intent(project.autosave_path(), receipt)
        # Intent durability does not write a recovery head: a failed first command on a
        # fresh launch must never displace `previous.sqlite` on the next restart.
        async with (nullcontext() if method in ('chat.stop', 'chat.pause', 'recipes.stop') else self._lock):
            pending = asyncio.ensure_future(asyncio.to_thread(begin))
            await _to_the_end(pending)
            found = pending.result()
        if found:
            if found['fingerprint'] != fingerprint:
                raise EngineError('operation identity was reused for another command')
            if found['status'] == 'committed' and found['result'] is not None:
                return found['result']
            raise RpcError(-32003, 'This operation already has a durable receipt.',
                           {'operation_id': identity, 'outcome': found['status'],
                            'hint': 'Inspect the current session and operation status before taking another action.'})
        async def complete():
            token = rpc.OPERATION_ID.set(identity)
            try:
                result = await invoke()
            finally:
                rpc.OPERATION_ID.reset(token)
            receipt['status'] = 'committed'
            encoded = recovery._encoded(result)
            receipt['result'] = result if len(encoded) <= 2**20 else None
            async with self._lock:
                def finish():
                    if self._recovery_eligible or recovery.has_committed_document(project.autosave_path()):
                        recovery.save(self.session, project.autosave_path(), operation=receipt,
                                      extra_operations=tuple(self._restored_operations))
                        self._restored_operations.clear()
                        self._dirty = False
                        self._refresh_committed_view()
                    else:
                        recovery.complete_operation(project.autosave_path(), receipt)
                await _to_the_end(asyncio.to_thread(finish))
            return result

        if method == "steps.edit" and params.get("replay") == "local":
            # An admitted edit keeps running under the session lock even if its
            # socket closes. Finish publishing its terminal receipt as well.
            task = asyncio.create_task(complete())
            await _to_the_end(task)
            return task.result()
        if method in ("materials.acquire", "artifacts.import", "library.import"):
            # Cancellation can still stop a download or file read. Once the
            # import has reached publication, finish its durable receipt.
            publishing = threading.Event()

            async def import_with_receipt():
                token = _MATERIAL_PUBLICATION.set(publishing)
                try:
                    return await complete()
                finally:
                    _MATERIAL_PUBLICATION.reset(token)

            task = asyncio.create_task(import_with_receipt())
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                if not publishing.is_set():
                    task.cancel()
                await _to_the_end(asyncio.gather(task, return_exceptions=True))
                raise
        return await complete()

    async def _blocking(self, fn: Callable[..., Any], *args: Any, publishing_import: bool = False, **kw: Any) -> Any:
        """Run a session call in a thread, one at a time, then autosave if anything changed. This is
        the `blocking` run_turn gets. A thread can't be interrupted, so if the caller is cancelled the
        lock is held until the thread ends, and only then does the cancellation go on: the lock is never
        released while a thread is inside the session. (run_turn's Stop stops its step's tool through
        that step's own cancel event, even while the call still waits here for the lock; close() calls
        the executor's cancel() for any other call.)"""
        def work() -> Any:
            owner = rpc.REQUEST_OWNERSHIP.get()
            if owner:
                self._check_request_context(owner)
                owner.started = True
            events = []
            token = _COMMIT_EVENTS.set(events)
            try:
                try:
                    return fn(*args, **kw)
                finally:
                    if owner:
                        owner.context = DocumentContext.model_validate(self._document_context())
                    self._autosave(strict=True)
                    if not self._dirty:
                        self._refresh_committed_view()
                    _COMMIT_EVENTS.reset(token)
                    token = None
                    for method, params in events:
                        self._emit(method, params)
            finally:
                if token is not None:
                    _COMMIT_EVENTS.reset(token)

        async with self._lock:
            if publishing_import and (publishing := _MATERIAL_PUBLICATION.get()) is not None:
                publishing.set()
            fut = asyncio.ensure_future(asyncio.to_thread(work))
            try:
                return await asyncio.shield(fut)
            except asyncio.CancelledError:
                while not fut.done():
                    try:
                        await asyncio.wait({fut})
                    except asyncio.CancelledError:
                        pass
                if not fut.cancelled():
                    fut.exception()  # mark it retrieved: the caller is gone, so is its result
                raise

    def _check_request_context(self, owner: rpc.RequestOwnership) -> None:
        expected = owner.context
        actual = self._document_context()
        fields = ['core_instance_id', 'document_id', 'document_incarnation']
        if owner.method not in ('chat.stop', 'chat.pause'):
            fields.append('branch_id')
        if owner.check_revision and owner.method not in ('chat.stop', 'chat.pause', 'recipes.stop', 'approval.respond'):
            fields.append('revision')
        stale_run = owner.run_id is not None and (
            self._run is None or self._run.id != owner.run_id or self._run.outcome is not None)
        if owner.authorization_id:
            grant = self._grants.get(owner.authorization_id)
            stale_run = stale_run or grant is None or grant.revoked or (
                not grant.standalone and grant.run_id != owner.run_id)
        if any(getattr(expected, field) != actual[field] for field in fields) or stale_run:
            raise RpcError(-32002, 'The document changed before this action could run.',
                           {'hint': 'Refresh the session and review the action before trying again.',
                            'outcome': 'unknown' if owner.started else 'not_started'})

    def authenticate_cli(self, token: str, actor: str, user_token: str,
                         context: DocumentContext | None = None) -> AdapterGrant | None:
        grant = self._grants.authenticate(token, actor)
        if grant is not None:
            return grant
        from badshop.server.auth import actor_token
        if not hmac.compare_digest(token.encode('utf-8', 'surrogatepass'), actor_token(user_token, actor).encode()):
            return None
        if context is not None:
            actual = self._document_context()
            if any(getattr(context, key) != actual[key] for key in (
                    'core_instance_id', 'document_id', 'document_incarnation', 'branch_id')):
                return None
        # Explicit standalone MCP credentials remain supported, but their
        # connection is bound to this document and direction, not self.session forever.
        grant = self._grants.issue(actor, self.session.incarnation, standalone=True)
        grant.branch_id = self.session.data.active_branch_id
        return grant

    def authorize_cli(self, grant: AdapterGrant, method: str) -> tuple[dict | None, str | None]:
        from badshop.server.protocol import CLI_METHODS
        if method not in CLI_METHODS:
            raise RpcError(rpc.FORBIDDEN, 'This method is outside the CLI grant scope.')
        if self._closed or grant.revoked or grant.document_incarnation != self.session.incarnation:
            raise RpcError(rpc.FORBIDDEN, 'The CLI authorization has ended.')
        if method == 'tools.list':
            return None, None  # MCP discovery may run before the provider starts a turn.
        if grant.branch_id != self.session.data.active_branch_id:
            raise RpcError(rpc.FORBIDDEN, 'The CLI authorization belongs to another direction.')
        if not grant.standalone and (self._run is None or self._turn is None or
                                    self._run.outcome is not None or grant.run_id != self._run.id):
            raise RpcError(rpc.FORBIDDEN, 'The CLI has no active run authorization.')
        return self._document_context(), grant.run_id

    async def _close_cli(self, provider: CLIProvider) -> None:
        if grant := self._grants.get(getattr(provider, 'authorization_id', None)):
            self._grants.revoke(grant)
        await _to_the_end(provider.close())

    async def _retire_clis(self, *, keep_profile: str | None = None) -> None:
        retiring = [self._cli_providers.pop(key) for key in list(self._cli_providers) if key[1] != keep_profile]
        await _to_the_end(asyncio.gather(*(self._close_cli(provider) for provider in retiring)))

    def _emit(self, method: str, params: dict) -> None:
        """Queue an event for every subscriber. Callable from any thread (session calls run in threads)."""
        events = _COMMIT_EVENTS.get()
        if events is not None and method not in GLOBAL_EVENTS and method != 'message.delta':
            # Payloads may contain mutable step dictionaries; freeze at publication time.
            events.append((method, json.loads(json.dumps(params))))
            if method == 'step.started':
                # Publish admission before a long worker call, without announcing
                # an uncommitted running step or delaying visible progress to its end.
                self._autosave(strict=True)
                pending = list(events)
                events.clear()
                token = _COMMIT_EVENTS.set(None)
                try:
                    for event, payload in pending:
                        self._emit(event, payload)
                finally:
                    _COMMIT_EVENTS.reset(token)
            return
        with self._event_lock:
            self._event_seq += 1
            envelope = {"core_instance_id": self.core_instance_id, "event_seq": self._event_seq}
            if method not in GLOBAL_EVENTS:
                envelope["context"] = self._document_context()
            msg = rpc.notification(method, params, **envelope)
            try:
                # Queue even on the event loop: all emitters observe one ordering.
                self._loop.call_soon_threadsafe(self._deliver, msg)
            except RuntimeError:  # the loop is closed: nobody is listening any more
                pass

    def _document_context(self) -> dict:
        return DocumentContext(core_instance_id=self.core_instance_id, document_id=self.session.data.id,
                               document_incarnation=self.session.incarnation,
                               branch_id=self.session.data.active_branch_id,
                               revision=self._document_revision, event_seq=self._event_seq).model_dump()

    def _deliver(self, msg: str) -> None:
        for queue, pump in list(self._subscribers.items()):
            try:
                queue.put_nowait(msg)
            except asyncio.QueueFull:
                self._subscribers.pop(queue, None)
                pump.cancel()
                if queue.on_overflow:
                    queue.on_overflow()

    async def _pump(self, queue: asyncio.Queue, send: Send) -> None:
        """Send one subscriber its events in order; a failed send drops the subscriber."""
        while True:
            msg = await queue.get()
            try:
                await send(msg)
            except Exception:
                log.debug("dropping a subscriber whose send failed", exc_info=True)
                self._subscribers.pop(queue, None)
                return

    def subscribe(self, send: Send, *, on_overflow: Callable[[], None] | None = None) -> Callable[[], None]:
        """Receive every event (a JSON-RPC notification string) through `send`, in order. Returns the
        function that unsubscribes."""
        from badshop.server.queues import MessageQueue
        queue = MessageQueue(on_overflow=on_overflow)
        pump = self._loop.create_task(self._pump(queue, send))
        self._subscribers[queue] = pump

        def unsubscribe() -> None:
            if self._subscribers.pop(queue, None) is not None:
                pump.cancel()

        return unsubscribe

    def _spawn(self, coro: Awaitable[Any]) -> asyncio.Task:
        # Background turns/replays have their own explicit Session ownership;
        # they must not inherit the initiating RPC's pre-checkpoint revision.
        token = rpc.REQUEST_OWNERSHIP.set(None)
        try:
            task = self._loop.create_task(coro)
        finally:
            rpc.REQUEST_OWNERSHIP.reset(token)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _on_progress(self, name: str, done: int, total: int | None) -> None:  # assets.PROGRESS
        # Direct downloads can report chunks faster than the renderer can read. Sample UI updates here so
        # tool workers keep their existing progress heartbeats and deadline behavior.
        download = self._downloads.get(name)
        if download is not None:
            now = time.monotonic()
            if done != total and now < download.next_progress_at:
                return
            download.next_progress_at = now + DOWNLOAD_PROGRESS_INTERVAL_S
        self._emit("asset.progress", {"name": name, "done": done, "total": total})

    def _capture_committed_view(self) -> dict:
        """Capture the durable document projection; never called before a commit completes."""
        visible = self.session.visible_artifact_ids()
        from badshop.agent.context import preview_context_image_ids
        from badshop.session.conversation import CompletionInfo
        usage = next((entry['completion'] for entry in reversed(self.session.data.transcript)
                      if entry.get('completion')), None)
        return {**self.session.data.model_dump(mode="json", by_alias=True, exclude={"manual_undo", "manual_redo", "history_nodes", "branches"}),
                "context": self._document_context(),
                "read_only_reason": self.session.read_only_reason(),
                "provider_usage": CompletionInfo.model_validate(usage).model_dump(mode='json') if usage else None,
                "manual_history": {
                    "undo": self.session.data.manual_undo[-1].name if self.session.data.manual_undo else None,
                    "redo": self.session.data.manual_redo[-1].name if self.session.data.manual_redo else None},
                "artifacts": {aid: meta.model_dump(mode="json") for aid, meta in self.session.artifacts.meta.items()
                              if aid in visible},
                "retained_hidden_artifacts": len(self.session.referenced_ids() - visible),
                "context_preview_ids": preview_context_image_ids(self.session),
                "path": str(self.path) if self.path else None,
                "document_revision": self._document_revision,
                "unsaved_changes": self._document_revision != self._saved_revision}

    def _refresh_committed_view(self) -> None:
        view = self._capture_committed_view()
        with self._view_lock:
            self._committed_view = view

    def _current_event_seq(self) -> int:
        with self._event_lock:
            return self._event_seq

    def _overlay_transient(self, base: dict) -> dict:
        from badshop.session.session import BYPASS_TOOLS
        return {**base,
                "context": {**base["context"], "event_seq": self._current_event_seq()},
                "run_id": self._run.id if self._run else None,
                "last_turn_outcome": self._run.outcome if self._run else None,
                "scripted_provider": bool(self.settings.fake_provider_script or os.environ.get("BADSHOP_FAKE_PROVIDER")),
                "stream_text": self._run.stream_text if self._run and self._run.outcome is None else '',
                "bypass_tools": sorted(BYPASS_TOOLS),
                "turn_running": self._turn is not None or self._starting,
                "batch_running": getattr(self, '_recipe_cancel', None) is not None,
                "pending_approvals": self.gate.pending() + self._cli_gate.pending(),
                "restorable": str(self._restorable) if self._restorable else None}

    def _snapshot(self) -> dict:
        """The session as saved (SessionData by alias) plus what the app knows about it."""
        return self._overlay_transient(self._capture_committed_view())

    def _check_idle(self) -> None:
        if self._network_transition:
            raise EngineError("network mode is changing", hint="wait for Local only to finish switching")
        if getattr(self, '_recipe_cancel', None) is not None:
            raise EngineError('a recipe batch is running', hint='stop the batch or wait for it to finish')
        if self._closed:
            raise EngineError("badshop is closing")
        if self._turn is not None or self._starting:
            raise EngineError("the agent is still working", hint="press Stop, or wait for the turn to finish")

    def _check_revision(self, expected_revision: int | None, operation: str) -> None:
        """Called under the session lock, immediately before a guarded replacement or file write."""
        if expected_revision is not None and expected_revision != self._document_revision:
            raise EngineError(f"the session changed before it could be {operation}",
                              hint="review the latest changes and try again")

    def _cancel_approvals(self, note: str) -> None:
        """Reject every step waiting for approval, the turn's and the CLI agents'."""
        self._approval_generation += 1
        self.gate.cancel_all(note)
        self._cli_gate.cancel_all(note)

    def _get_provider(self) -> Provider:
        profile_id = self.session.data.provider_profile_id
        if profile_id:
            profile = self._profile(profile_id)
            return self._make_provider(profile)
        if self._provider is None:
            path = self.settings.fake_provider_script or os.environ.get("BADSHOP_FAKE_PROVIDER")
            if not path:
                raise EngineError("no model provider is set up yet", hint=NO_PROVIDER_HINT)
            self._provider = ScriptedProvider.from_file(Path(path))
        return self._provider

    def _check_profiles(self) -> None:
        if self._profiles_error is not None:
            raise self._profiles_error

    def _profile(self, profile_id: str) -> profiles.Profile:
        self._check_profiles()
        if profile_id not in self._profiles:
            raise EngineError("provider profile not found", hint="select an existing profile or add one")
        return self._profiles[profile_id]

    def set_connection(self, url: str, token: str) -> None:
        """The listener supplies its loopback address before CLI providers may launch MCP proxies."""
        from badshop.diagnostics import register_secret
        register_secret(token)
        self._connection = (url, token)

    def _check_provider_network(self, profile: profiles.Profile) -> None:
        profiles.require_secure_transport(profile)
        if profile.id == local_vision.PROFILE_ID:
            return
        if self.settings.no_remote or self._network_transition:
            from urllib.parse import urlsplit
            host = urlsplit(profile.api_base or '').hostname
            if profile.kind != 'local' or not profiles.is_loopback_host(host):
                raise EngineError('Local only requires a local provider at a loopback address')

    def _make_provider(self, profile: profiles.Profile):
        self._check_provider_network(profile)
        if profile.id == local_vision.PROFILE_ID:
            from badshop.agent.local_strategy import LocalEditStrategy
            return LocalEditStrategy(self._local_vision, self.session)
        if profile.kind == "cli":
            if self._connection is None:
                raise EngineError("the local core connection is not ready")
            key = (self.session.data.id, profile.id)
            cached = self._cli_providers.get(key)
            if cached and cached.profile == profile:
                return cached
            from badshop.diagnostics import register_secret
            url, _ = self._connection
            grant = self._grants.issue(f'cli:{profile.cli}', self.session.incarnation, profile.id)
            register_secret(grant.token)
            try:
                provider = CLIProvider(profile, url, grant.token, managed=True)
            except BaseException:
                self._grants.revoke(grant)
                raise
            provider.authorization_id = grant.id
            provider.actor = grant.execution_actor
            if cached:
                if old_grant := self._grants.get(cached.authorization_id):
                    self._grants.revoke(old_grant)
                self._retired_clis.append(cached)
            self._cli_providers[key] = provider
            return provider
        provider = LiteLLMProvider
        model = profile.model
        if profile.kind == "api" and model.startswith(PERPLEXITY_PREFIX):
            provider = PerplexityProvider
            model = model.removeprefix(PERPLEXITY_PREFIX)
        from urllib.parse import urlsplit
        loopback = profiles.is_loopback_host(urlsplit(profile.api_base or "").hostname)
        extra = {} if provider is PerplexityProvider else {
            "trust_env": not (self.settings.no_remote or loopback)
        }
        return provider(model, api_base=profile.api_base,
                        api_key=profiles.resolve_key(profile), actor=f"agent:{profile.id}",
                        capability_overrides=profile.capability_overrides, **extra)

    # --- the agent turn -------------------------------------------------------------------------

    async def _turn_main(self, run: RunState, provider: Provider, text: str,
                         attachments: list[str], retry: bool = False) -> None:
        session, cfg = run.session, run.config
        finished = False  # run_turn announced the end itself
        terminal = None
        pending_text = io.StringIO()
        flush_handle: asyncio.TimerHandle | None = None

        def flush_text() -> None:
            nonlocal flush_handle
            if flush_handle is not None:
                flush_handle.cancel()
                flush_handle = None
            if pending_text.tell():
                chunk = pending_text.getvalue()
                pending_text.seek(0)
                pending_text.truncate()
                if self._run is run and self.session is session:
                    run.stream_text += chunk
                    self._emit("message.delta", {"text": chunk, 'run_id': run.id})

        def emit(method: str, params: dict) -> None:
            nonlocal finished, flush_handle, terminal
            if self._run is not run or self.session is not session:
                return
            if method == 'turn.finished' and not run.finish(params):
                return
            if method == 'turn.finished':
                self._grants.end_run(run.id)
            if method == 'message.delta' and run.outcome is not None:
                return
            # Providers may drain many buffered chunks without yielding to the socket writer.
            if method == "message.delta":
                pending_text.write(params["text"])
                if pending_text.tell() >= CHAT_DELTA_BATCH_CHARS:
                    flush_text()
                elif flush_handle is None:
                    flush_handle = self._loop.call_later(CHAT_DELTA_INTERVAL_S, flush_text)
                return
            flush_text()  # a completed message or turn must never be followed by its old deltas
            if method == 'message.done':
                run.stream_text = ''
            finished = finished or method == "turn.finished"
            if method == "turn.finished":
                terminal = dict(params)
                self._retry_session = session if params.get("reason") == "provider_error" and params.get("retryable") is not False else None
                return  # publish only after the final document revision commits
            self._emit(method, {**params, 'run_id': run.id})
            if method == "turn.started":
                self._emit("provider.status", {"profile_id": session.data.provider_profile_id, "status": "busy"})

        try:
            if isinstance(provider, CLIProvider):
                await run_cli_turn(self, run, provider, text, attachments, emit, retry=retry)
            else:
                await run_turn(session, provider, self.gate, text, attachments, cfg, emit,
                               blocking=self._blocking, retry=retry)
        except asyncio.CancelledError:  # stopped
            flush_text()
            if not finished:
                emit("turn.finished", {"reason": "stopped"})
        except Exception as e:  # the turn broke: say so, and keep the core serving
            flush_text()
            log.exception("the agent turn failed")
            self._log("error", f"the agent turn failed ({type(e).__name__}: {e})")
            if not finished:
                emit("turn.finished", {"reason": "error", "error": f"{type(e).__name__}: {e}"})
        finally:
            try:
                await self._blocking(session.on_change)  # retain task ownership through the final commit
            except (EngineError, OSError) as error:
                terminal = {'reason': 'error', 'error': f'The final state could not be saved: {getattr(error, "message", str(error))}'}
                run.outcome = {**terminal, 'run_id': run.id}
            finally:
                run.task = None
            if terminal is not None and self._run is run and self.session is session:
                self._emit('provider.status', {'profile_id': session.data.provider_profile_id,
                    'status': 'error' if terminal.get('error') else 'ready', 'error': terminal.get('error')})
                self._emit('turn.finished', {**terminal, 'run_id': run.id})

    async def _stop_turn(self, note: str) -> bool:
        """Cancel the running turn and wait for it to end. run_turn rejects the steps it left waiting
        (Task 11), and `_reject_waiting` makes sure: a stopped turn never leaves a step "proposed". CLI
        agents' calls are not the turn's and keep waiting. False if no turn was running."""
        starting = self._starting
        self._start_generation += 1  # pending provider setup must never start after Stop
        task, session, cli_actor = self._turn, self.session, self._cli_turn_actor
        if task is None:
            return starting
        self._grants.end_run(self._run.id)
        if self._cli_turn_actor:
            for step, cancel in self._cli_cancels.values():
                if step.actor == cli_actor:
                    cancel.set()
        task.cancel()
        await asyncio.wait({task})
        if self._turn is task:  # cancelled before it ever ran: its own cleanup never happened
            self._run.task = None
            if self._run.finish({'reason': 'stopped'}):
                self._emit("turn.finished", self._run.outcome)
        await self._blocking(self._reject_waiting, session, note, cli_actor)
        return True

    @staticmethod
    def _reject_waiting(session: Session, note: str, cli_actor: str | None = None) -> None:
        """The safety net behind run_turn's own wind-up: an agent step still proposed is rejected. Under
        the lock, so two stops at once (a closed client, then close()) reject each step once."""
        for step in list(session.data.steps):
            if step.status == "proposed" and (step.actor.startswith("agent:") or step.actor == cli_actor):
                session.reject(step.id, note)

    def on_client_gone(self) -> None:
        """The last user client disconnected: stop the agent's turn and reject every pending approval
        (a CLI agent's too), so nothing waits for a user who isn't there. The core keeps serving, and
        the next client sees the session as it was left."""
        self._cancel_approvals("the user closed the app")
        if getattr(self, '_recipe_cancel', None) is not None:
            self._recipe_cancel.set()
        for download in self._downloads.values():
            download.cancel.set()
        self._start_generation += 1  # also invalidate sends still queued for _lock
        if self._turn is not None or self._starting:
            self._spawn(self._stop_turn("the user closed the app"))

    async def close(self) -> None:
        """Stop the turn and background work, autosave, close the executor, drop the subscribers."""
        if self._closed:
            return
        self._closed = True
        self._grants.close()
        await self._stop_materials()
        probes = list(self._provider_probes)
        for task in probes:
            task.cancel()
        await asyncio.gather(*probes, return_exceptions=True)
        if getattr(self, '_recipe_cancel', None) is not None:
            self._recipe_cancel.set()
        downloads = list(self._downloads.values())
        for download in downloads:
            download.cancel.set()
        self._cancel_approvals("badshop is closing")
        await self._stop_turn("badshop is closing")
        await self._local_runtime.close()
        await asyncio.gather(*(self._close_cli(p) for p in [*self._cli_providers.values(), *self._retired_clis]),
                             return_exceptions=True)
        self._cli_providers.clear()
        self._retired_clis.clear()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        self._executor.cancel()  # kill a tool a replay is running; nothing runs on this executor again
        self._decoder.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self._blocking(lambda: None)  # a last autosave, if anything changed
        await asyncio.to_thread(self._executor.close)
        if self._decoder is not self._executor:
            await asyncio.to_thread(self._decoder.close)
        pumps = list(self._subscribers.values())
        self._subscribers.clear()
        for pump in pumps:
            pump.cancel()
        await asyncio.gather(*pumps, return_exceptions=True)
        await asyncio.gather(*(download.task for download in downloads), return_exceptions=True)
        if assets.PROGRESS == self._on_progress:
            assets.PROGRESS = self._prev_progress
        if assets.CANCEL == self._download_cancelled:
            assets.CANCEL = self._prev_cancel
        await close_clients()
        await asyncio.to_thread(self.session.artifacts.close)

    # --- methods: session -----------------------------------------------------------------------

    def _register(self) -> None:
        for name, handler, actors in (
            ("operations.get", self._operation_get, "user"),
            ("storage.inspect", self._storage_inspect, "user"),
            ("sources.status", self._sources_status, "user"),
            ("novelty.recent", self._novelty_recent, "user"),
            ("novelty.clear", self._novelty_clear, "user"),
            ("library.list", self._library_list, "user"),
            ("library.page", self._library_page, "user"),
            ("library.save", self._library_save, "user"),
            ("library.update", self._library_update, "user"),
            ("library.import", self._library_import, "user"),
            ("library.remove", self._library_remove, "user"),
            ("library.thumbnail", self._library_thumbnail, "user"),
            ("branches.list", self._branches_list, "user"),
            ("branches.create", self._branches_create, "user"),
            ("branches.switch", self._branches_switch, "user"),
            ("branches.rename", self._branches_rename, "user"),
            ("branches.remove", self._branches_remove, "user"),
            ("session.new", self._session_new, "user"),
            ("session.get", self._session_get, "user"),
            ("session.open", self._session_open, "user"),
            ("session.upload", self._session_upload, "user"),
            ("session.download", self._session_download, "user"),
            ("session.restore", self._session_restore, "user"),
            ("projects.recent", self._projects_recent, "user"),
            ("projects.forget", self._projects_forget, "user"),
            ("session.save", self._session_save, "user"),
            ("session.save_as", self._session_save_as, "user"),
            ("session.export_recipe", self._session_export_recipe, "user"),
            ("session.set_approval_mode", self._session_set_approval_mode, "user"),
            ("session.set_context_mode", self._session_set_context_mode, "user"),
            ("chat.send", self._chat_send, "user"),
            ("chat.stop", self._chat_stop, "user"),
            ("chat.pause", self._chat_pause, "user"),
            ("chat.undo", self._chat_undo, "user"),
            ("history.undo", self._history_undo, "user"),
            ("history.redo", self._history_redo, "user"),
            ("chat.finish_checkpoint", self._chat_finish_checkpoint, "user"),
            ("chat.retry", self._chat_retry, "user"),
            ("providers.list", self._providers_list, "user"),
            ("providers.save", self._providers_save, "user"),
            ("providers.add", self._providers_save, "user"),
            ("providers.delete", self._providers_delete, "user"),
            ("providers.select", self._providers_select, "user"),
            ("providers.on_device", self._providers_on_device, "user"),
            ("providers.test", self._providers_test, "user"),
            ("providers.detect", self._providers_detect, "user"),
            ("diagnostics.get", self._diagnostics_get, "user"),
            ("tools.list", self._tools_list, "any"),
            ("tools.run", self._tools_run, "any"),
            ("steps.edit", self._steps_edit, "user"),
            ("steps.preview", self._steps_preview, "user"),
            ("previews.plan", self._previews_plan, "user"),
            ("steps.controls", self._steps_controls, "user"),
            ("steps.replay_from", self._steps_replay_from, "user"),
            ("steps.delete", self._steps_delete, "user"),
            ("approval.respond", self._approval_respond, "user"),
            ("approval.preview", self._approval_preview, "user"),
            ("artifacts.get", self._artifacts_get, "any"),
            ("artifacts.import", self._artifacts_import, "user"),
            ("export", self._export, "user"),
            ("settings.get", self._settings_get, "user"),
            ("settings.set", self._settings_set, "user"),
            ("updates.begin", self._updates_begin, "updater"),
            ("updates.end", self._updates_end, "updater"),
            ("assets.status", self._assets_status, "user"),
            ("assets.download", self._assets_download, "user"),
            ("assets.cancel", self._assets_cancel, "user"),
        ):
            self.dispatcher.method(name, actors=actors)(handler)

    def _guard_replacement(self, expected_revision, discard_unsaved):
        self._check_idle()
        if expected_revision is not None:
            self._check_revision(expected_revision, 'replaced')
            if self._document_revision != self._saved_revision and not discard_unsaved:
                raise EngineError('the session has unsaved changes',
                                  hint='Save the project or explicitly discard its changes')

    async def _switch(self, replace: Callable[[], None], note: str,
                      expected_revision: int | None = None, discard_unsaved: bool = False) -> dict:
        """session.new, session.open and session.restore: `replace` swaps the session in, under the lock.
        From the idle check until the swap is done no turn can start (chat.send refuses while `_switching`),
        so a turn never runs on a session that is being replaced; `replace` checks again under the lock. CLI
        calls still waiting for approval belong to the old session: they are rejected once it is gone, even
        when the caller of this method was cancelled (a swap whose thread has started always finishes; one
        cancelled while it waits for the lock never starts, and then nothing changes)."""
        self._check_idle()
        replaced = False
        retired_session: Session | None = None

        def guarded_replace() -> None:
            nonlocal replaced, retired_session
            self._check_idle()
            # Legacy clients omit the token. Desktop clients opt into both checks; they run after
            # any queued mutation, before loading files, swapping sessions, or cancelling approvals.
            self._guard_replacement(expected_revision, discard_unsaved)
            before = self.session
            try:
                replace()
            finally:
                replaced = self.session is not before
                if replaced:
                    before.emit = lambda *_a: None
                    before.on_change = lambda: None
                    retired_session = before

        self._switching += 1
        previous_incarnation = self.session.incarnation
        try:
            await self._blocking(guarded_replace)
        finally:
            self._switching -= 1
            if replaced:
                self._grants.revoke_document(previous_incarnation)
                self._run = None
                self._retry_session = None
                self._cancel_approvals(note)
                for key, provider in list(self._cli_providers.items()):
                    self._cli_providers.pop(key)
                    await self._close_cli(provider)
                if retired_session is not None:
                    await asyncio.to_thread(retired_session.artifacts.close)
        return self._snapshot()

    async def _session_new(self, actor: str, name: SessionName = "Untitled",
                           expected_revision: DocumentRevision | None = None,
                           discard_unsaved: DiscardUnsaved = False) -> dict:
        def replace() -> None:
            self._check_idle()
            self.session, self.path = self._new_session(name), None
            self._changed()
            self._saved_revision = self._document_revision

        return await self._switch(replace, "the user started a new session", expected_revision, discard_unsaved)

    async def _session_get(self, actor: str) -> dict:
        with self._view_lock:
            committed = dict(self._committed_view)
        return self._overlay_transient(committed)

    def _remember_project(self) -> None:
        if self.path is None or not self.settings.remember_history:
            return
        try:
            path = str(self.path.absolute())
            preview = next((s.outputs[0] for s in reversed(self.session.data.steps)
                            if s.status == "done" and s.outputs), None)
            if preview is None:
                preview = next(iter(sorted(self.session.visible_artifact_ids())), None)
            thumbnail = _artifact_payload(self.session, preview, 128)["data"] if preview else None
            entry = RecentProject(path=path, name=self.session.data.name, opened_at=time.time(), thumbnail=thumbnail)
            rows = [entry, *(item for item in self.settings.recent_projects if item.path != path)][:20]
            updated = self.settings.model_copy(update={"recent_projects": rows})
            save_settings(updated)
            self.settings = updated
        except (EngineError, OSError, ValidationError) as error:
            self._log("warning", f"Project is available, but its recent-project preview could not be saved: {error}")

    async def _projects_recent(self, actor: str) -> list[dict]:
        def listing():
            return [{**row.model_dump(), "available": Path(row.path).is_file()} for row in self.settings.recent_projects]
        return await self._blocking(listing)

    async def _projects_forget(self, actor: str, path: str) -> dict:
        def forget():
            updated = self.settings.model_copy(update={"recent_projects": [row for row in self.settings.recent_projects if row.path != path]})
            save_settings(updated)
            self.settings = updated
            return {"forgotten": True}
        return await self._blocking(forget)

    def _open_project(self, path: Path) -> Session:
        session = project.open_project(path, **self._session_kw())
        session.data.approval_mode = max(session.data.approval_mode, self.settings.approval_mode,
                                         key=approval.MODES.index)
        return session

    async def _session_open(self, actor: str, path: str, expected_revision: DocumentRevision | None = None,
                            discard_unsaved: DiscardUnsaved = False) -> dict:
        p = _user_path(path)

        def load() -> None:
            self._check_idle()
            session = self._open_project(p)  # any failure: the session is untouched
            # a file in the autosave folder is badshop's, not the user's project: Save must not write there
            self.session, self.path = self._own(session), None if _in_autosave_folder(p) else p
            self._changed()
            self._saved_revision = self._document_revision
            self._remember_project()

        return await self._switch(load, "the user opened another session", expected_revision, discard_unsaved)

    async def _session_restore(self, actor: str, expected_revision: DocumentRevision | None = None,
                               discard_unsaved: DiscardUnsaved = False) -> dict:
        """Open the last run's autosave (the offer the snapshot's `restorable` names) as an unsaved
        session. Taking the offer uses it up; a failed restore changes nothing."""
        def load() -> None:
            from badshop.session import recovery
            self._check_idle()
            if self._restorable is None:
                raise EngineError("there is no autosaved session to restore",
                                  hint="the last run left no autosaved session, or it was restored already")
            session = self._open_project(self._restorable)
            inherited = (recovery.operations_for_document(self._restorable, session.data.id)
                         if self._restorable.suffix == ".sqlite" else [])
            self.session, self.path, self._restorable = self._own(session), None, None
            self._restored_operations.extend(inherited)
            self._changed()  # recovery is unsaved; from now on this run's autosave holds it

        return await self._switch(load, "the user restored the autosaved session", expected_revision, discard_unsaved)

    async def _session_save(self, actor: str, expected_revision: DocumentRevision | None = None) -> dict:
        def save() -> Path:
            self._check_revision(expected_revision, "saved")
            if self.path is None:
                raise EngineError("this session has no project file yet", hint="use Save As to pick one")
            saved = project.save(self.session, self.path)
            self._saved_revision = self._document_revision
            self._remember_project()
            return saved

        return {"path": str(await self._blocking(save))}

    def _project_stem(self) -> str:
        return re.sub(r"[^A-Za-z0-9._-]+", "-", self.session.data.name).strip("-._")[:120] or "Untitled"

    async def _session_save_as(self, actor: str, path: str | None = None,
                               expected_revision: DocumentRevision | None = None,
                               clean_copy: bool = False) -> dict:
        if path is None and not self._hosted:
            raise RpcError(INVALID_PARAMS, "choose a path to save the project")

        def save() -> Path:
            self._check_revision(expected_revision, "saved")
            if path is None:
                self._check_idle()
                p = files.final_path(self._output_dir(), "badshop-" + self._project_stem(), project.EXT)
            else:
                p = _user_path(path)
            if _in_autosave_folder(p):  # the next launch would move the "project" out of the user's way
                folder = project.autosave_path().parent
                raise EngineError(f"can't save a project in {folder}: it is badshop's autosave folder",
                                  hint="pick another folder for the project")
            if path is None:
                # Reserve an unused server filename. Never overwrite another operator's copy.
                with p.open("xb"):
                    pass
            try:
                if clean_copy:
                    return project.save(self.session, p, clean_copy=True)
                self.path = project.save(self.session, p)
            except BaseException:
                if path is None and p.exists() and not p.stat().st_size:
                    p.unlink(missing_ok=True)
                raise
            self._saved_revision = self._document_revision
            self._remember_project()
            return self.path

        return {"path": str(await self._blocking(save))}

    async def _session_download(self, actor: str, clean_copy: bool = False,
                                expected_revision: DocumentRevision | None = None) -> dict:
        from badshop.server.media_wire import BINARY_ARTIFACTS
        from badshop.session import scratch
        binary = BINARY_ARTIFACTS.get()

        def build() -> dict:
            self._check_idle()
            self._check_revision(expected_revision, "downloaded")
            temp = scratch.temporary("media")
            try:
                safe = self._project_stem()
                suffix = "-clean" if clean_copy else ""
                filename = f"{safe}{suffix}.badshop"
                written = project.save(self.session, Path(temp.name) / "download.badshop", clean_copy=clean_copy)
                size = written.stat().st_size
                if size > MAX_PASTE_BYTES:
                    raise EngineError("the project exceeds the browser transfer budget",
                                      hint=f"browser project transfers support up to {MAX_PASTE_BYTES // 2**20} MiB; save a clean copy, export finished images, or use the desktop app")
                raw = written.read_bytes()
                # A read-only transfer can't know if a browser saved or cancelled the file.
                # Only a durable project save can advance the shared save baseline.
                return {
                    "filename": filename,
                    "mime": "application/x-badshop",
                    "data": raw if binary else base64.b64encode(raw).decode("ascii"),
                }
            finally:
                temp.cleanup()

        return await self._blocking(build)

    async def _session_upload(self, actor: str, data: str, name: SessionName = "Uploaded.badshop",
                              expected_revision: DocumentRevision | None = None,
                              discard_unsaved: DiscardUnsaved = False) -> dict:
        from badshop.session import scratch
        if _pasted_size(data) > MAX_PASTE_BYTES:
            raise _too_big(name, MAX_PASTE_BYTES, "Use the desktop app for larger project archives.")
        raw = await asyncio.to_thread(_decode_paste, data)
        temp = await asyncio.to_thread(scratch.temporary, "media")
        try:
            staged = Path(temp.name) / "Uploaded.badshop"
            await asyncio.to_thread(staged.write_bytes, raw)

            def load() -> None:
                self._check_idle()
                session = self._open_project(staged)
                self.session, self.path = self._own(session), None
                self._changed()
                self._saved_revision = self._document_revision

            return await self._switch(load, "the user uploaded another session", expected_revision, discard_unsaved)
        finally:
            await asyncio.to_thread(temp.cleanup)

    async def _session_export_recipe(self, actor: str, path: str) -> dict:
        p = _user_path(path)
        await self._blocking(lambda: _write_json(p, project.export_recipe(self.session)))
        return {"path": str(p)}

    async def _session_set_approval_mode(self, actor: str, mode: ApprovalMode) -> dict:
        def apply() -> None:
            self.session.data.approval_mode = mode
            self._changed()

        await self._blocking(apply)
        if self._turn_cfg is not None:  # the running turn follows the switch from its next tool call
            self._turn_cfg.approval_mode = mode
        return self._snapshot()

    async def _session_set_context_mode(self, actor: str,
                                        mode: Literal["project", "attachments_only"]) -> dict:
        def apply() -> None:
            self._check_idle()
            if self.session.data.model_context_mode != mode:
                self._retry_session = None  # never resume a wider, already prepared request
            self.session.data.model_context_mode = mode
            self._changed()

        await self._blocking(apply)
        return self._snapshot()

    # --- reusable assets and independent creative directions -----------------------------------

    async def _library_list(self, actor: str, query: str = "", tags: list[str] | None = None) -> list[dict]:
        return await self._blocking(self.library.list, query, tags)

    async def _library_page(self, actor: str, query: Annotated[str, Field(max_length=1000)] = "",
                            tags: list[str] | None = None, offset: Annotated[int, Field(ge=0)] = 0,
                            limit: Annotated[int, Field(ge=1, le=100)] = 50) -> dict:
        return await self._blocking(self.library.page, query, tags or [], offset, limit)

    async def _library_save(self, actor: str, artifact_id: str, name: SessionName,
                            tags: list[str] | None = None, metadata: AssetDetails | None = None) -> dict:
        return await self._blocking(lambda: self.library.save(self.session, artifact_id, name, tags or [],
                                                             metadata or AssetDetails()))

    async def _library_update(self, actor: str, id: str, name: SessionName | None = None,
                              tags: list[str] | None = None, metadata: AssetDetails | None = None) -> dict:
        return await self._blocking(self.library.update, id, name, tags, metadata)

    async def _library_import(self, actor: str, id: str, expected_revision: DocumentRevision | None = None) -> dict:
        def restore():
            self._check_idle()
            self._check_revision(expected_revision, "used to import saved material")
            base_revision = self._document_revision
            with branches.manual_edit(self.session, "import saved material"):
                result = self.library.restore(self.session, id)
            return {**result, **materials_api.import_receipt(base_revision, self._document_revision)}
        return await self._blocking(restore, publishing_import=True)

    async def _library_remove(self, actor: str, id: str) -> dict:
        return await self._blocking(self.library.remove, id)

    async def _library_thumbnail(self, actor: str, id: str, max_px: MaxPx = 256) -> dict:
        return await self._blocking(self.library.thumbnail, id, max_px)

    async def _branches_list(self, actor: str) -> dict:
        return await self._blocking(lambda: branches.listing(self.session))

    async def _change_branch(self, fn, expected_revision: int | None) -> dict:
        self._check_idle()
        self._switching += 1
        changed = False
        try:
            def change() -> None:
                nonlocal changed
                self._check_idle()
                self._check_revision(expected_revision, "branched")
                fn()
                changed = True
                # API retry state and CLI resume ids refer to the previous direction.
                self._retry_session = None
            await self._blocking(change)
        finally:
            try:
                if changed:
                    self._grants.revoke_document(self.session.incarnation)
                    self._run = None
                    self._cancel_approvals("the user changed creative direction")
                    retiring = list(self._cli_providers.values())
                    self._cli_providers.clear()
                    # Even a cancelled request which finished its locked mutation cannot leave a
                    # process cached for the wrong direction. close() also drains retired providers.
                    self._retired_clis.extend(retiring)
                    for provider in retiring:
                        await self._close_cli(provider)
                        self._retired_clis.remove(provider)
            finally:
                self._switching -= 1
        return self._snapshot()

    async def _branches_create(self, actor: str, name: SessionName, from_step: str | None = None,
                               expected_revision: DocumentRevision | None = None) -> dict:
        return await self._change_branch(lambda: branches.create(self.session, name, from_step),
                                         expected_revision)

    async def _branches_switch(self, actor: str, id: str,
                               expected_revision: DocumentRevision | None = None) -> dict:
        return await self._change_branch(lambda: branches.switch(self.session, id), expected_revision)

    async def _branches_rename(self, actor: str, id: str, name: SessionName) -> dict:
        return await self._blocking(lambda: branches.rename(self.session, id, name))

    async def _branches_remove(self, actor: str, id: str) -> dict:
        return await self._blocking(lambda: branches.remove(self.session, id))

    # --- methods: chat --------------------------------------------------------------------------

    async def _novelty_recent(self, actor: str) -> list[dict]:
        return await self._blocking(lambda: self.novelty.recent(self.session))

    async def _sources_status(self, actor: str) -> list[dict]:
        from badshop.engine.discovery import source_status
        # Derive observations from the existing session history; configuration
        # alone is never promoted to a health result. Older projects remain unknown.
        health = {}
        for step in self.session.data.steps:
            if step.tool == "discover" and isinstance(step.data, dict):
                observations = step.data.get("source_health")
                if isinstance(observations, dict):
                    health.update({name: {**value, "step_id": step.id} for name, value in observations.items()
                                   if isinstance(value, dict) and value.get("status") in ("failed", "responded")})
        return [{**item, "health": health.get(item["id"], {"status": "not checked"})} for item in source_status()]

    async def _novelty_clear(self, actor: str) -> dict:
        return await self._blocking(self.novelty.clear)

    async def _chat_send(self, actor: str, text: str, attachments: list[str] | None = None,
                         novelty: NoveltyMode | None = None) -> dict:
        self._check_idle()
        if self._switching:
            raise EngineError("the session is being replaced", hint="send the message again once it has opened")
        # Keep start atomic with provider/session changes, including while keyring is unlocking.
        generation = self._start_generation
        async with self._lock:
            if owner := rpc.REQUEST_OWNERSHIP.get():
                self._check_request_context(owner)
                owner.started = True
            self._check_idle()
            if self._switching:
                raise EngineError("the session is being replaced")
            if generation != self._start_generation:
                raise EngineError("the provider start was stopped")
            if novelty:
                text = self.novelty.request(self.session, text, novelty)
            return await self._prepare_turn(text, attachments or [])

    async def _prepare_turn(self, text: str, attachments: list[str], *, retry: bool = False) -> dict:
        """Called with _lock held. Reserve setup so Stop also covers a slow keychain unlock.

        A cancelled request must hold the lock until its lookup thread finishes: loading a fake
        provider writes _provider, and releasing early would let it overwrite newer settings.
        """
        self._starting = True
        self._start_generation += 1
        generation = self._start_generation
        try:
            # A managed CLI owns its resume thread and may keep a process alive.
            # The prompt alone cannot remove earlier context from that thread.
            if self.session.data.model_context_mode == "attachments_only":
                await self._retire_clis()
            future = asyncio.ensure_future(asyncio.to_thread(self._get_provider))
            try:
                provider = await asyncio.shield(future)
            except asyncio.CancelledError:
                while not future.done():
                    try:
                        await asyncio.wait({future})
                    except asyncio.CancelledError:
                        pass
                if not future.cancelled():
                    future.exception()
                raise
            if self._closed or generation != self._start_generation:
                raise EngineError("the provider start was stopped")
            if self._switching:
                raise EngineError("the session is being replaced")
            return self._start_turn(provider, text, attachments, retry=retry)
        finally:
            self._starting = False

    def _start_turn(self, provider: Provider, text: str, attachments: list[str], *, retry: bool = False) -> dict:
        session = self.session
        ids = [session.artifacts.resolve(a) for a in attachments or []]  # a bad ref fails now, not mid-turn
        cfg = TurnConfig(approval_mode=session.data.approval_mode, step_budget=self.settings.step_budget)
        if session.data.provider_profile_id:
            profile = self._profile(session.data.provider_profile_id)
            cfg.before_request = lambda: self._check_provider_network(profile)
        if not retry:
            branches.begin_turn(session)
        self._run = run = RunState(session, cfg)
        self._retry_session = None
        run.task = self._spawn(self._turn_main(run, provider, text, ids, retry))
        return {"started": True}

    async def _chat_retry(self, actor: str) -> dict:
        generation = self._start_generation
        async with self._lock:
            if owner := rpc.REQUEST_OWNERSHIP.get():
                self._check_request_context(owner)
                owner.started = True
            self._check_idle()
            if self._switching or self._retry_session is not self.session:
                raise EngineError("there is no failed provider turn to retry")
            if generation != self._start_generation:
                raise EngineError("the provider start was stopped")
            return await self._prepare_turn("", [], retry=True)

    async def _chat_stop(self, actor: str) -> dict:
        return {"stopped": await self._stop_turn("stopped by the user")}

    async def _chat_pause(self, actor: str) -> dict:
        if self._turn_cfg is None or self._turn is None:
            raise EngineError("there is no running turn to pause")
        self._turn_cfg.pause_requested = True
        if self.gate.pending() or self._cli_gate.pending() or (self._cli_turn_actor and not self._cli_cancels):
            await self._stop_turn("paused for manual corrections")
        return {"requested": True}

    async def _chat_undo(self, actor: str) -> dict:
        return await self._change_branch(lambda: branches.undo_turn(self.session), None)

    async def _chat_finish_checkpoint(self, actor: str, enabled: bool) -> dict:
        def change() -> None:
            self._check_idle()
            self.session.data.pause_before_finish = enabled
            self._changed()
        await self._blocking(change)
        return self._snapshot()

    # --- methods: tools and steps ---------------------------------------------------------------

    async def _tools_list(self, actor: str) -> list[dict]:
        trusted = runner.is_trusted(actor)
        return [_tool_entry(spec, trusted) for spec in REGISTRY.values()]

    async def _tools_run(self, actor: str, tool: str, params: dict | None = None) -> dict:
        """The user's tools run at once. Any other actor's call is proposed, then waits for the approval
        the session's mode asks for (spec 7), exactly like the in-app agent's calls."""
        if getattr(self, '_recipe_cancel', None) is not None:
            raise EngineError('a recipe batch is running')
        raw = params or {}
        if runner.is_trusted(actor):
            def manual_run():
                with branches.manual_edit(self.session, tool):
                    return self.session.run_tool(tool, raw, actor)
            step = await self._blocking(manual_run)
            return step.model_dump(mode="json")
        result = await self._cli_call(actor, tool, raw)
        if owner := rpc.REQUEST_OWNERSHIP.get():
            if grant := self._grants.get(owner.authorization_id):
                if not grant.standalone and grant.run_id == owner.run_id and result["status"] == "done":
                    grant.output_ids.update(result["outputs"])
        return result

    async def _cli_call(self, actor: str, tool: str, raw: dict) -> dict:
        """A CLI agent's call: proposed as that actor (so the session applies the untrusted rules), then it
        waits in the CLI gate, then it runs. However it ends, its step never stays waiting: a rejection or
        an edit the session refuses rejects it, and so does a caller that stops waiting (Task 13 cancels a
        closed connection's requests). chat.stop never touches it: Stop is about the in-app turn."""
        got: dict[str, Any] = {}
        generation = self._approval_generation

        def propose() -> Step:
            if actor == self._cli_turn_actor and self._turn_cfg is not None:
                if self._turn_cfg.pause_requested or (self.session.data.pause_before_finish and tool in FINISH_TOOLS):
                    self._turn_cfg.pause_requested = True
                    raise EngineError("paused for manual corrections")
            if actor == self._cli_turn_actor and self._turn_cfg is not None:
                if self._turn_cfg.budget.exhausted:
                    raise EngineError("this turn's tool budget is used up", hint="ask the user to continue")
            got["session"] = self.session  # read under the lock: the session the step really went into
            got["budget"] = self._turn_cfg.budget if actor == self._cli_turn_actor and self._turn_cfg else None
            owner = rpc.REQUEST_OWNERSHIP.get()
            grant = self._grants.get(owner.authorization_id) if owner and owner.authorization_id else None
            allowed_refs = ((grant.allowed_input_ids | grant.output_ids)
                            if (grant is not None and grant.allowed_input_ids is not None) else None)
            got["step"] = self.session.propose(tool, raw, actor,
                                              visible_only=bool(owner and owner.authorization_id),
                                              allowed_refs=allowed_refs)
            if actor == self._cli_turn_actor and self._run and self._run.assistant_message_id:
                message = next((m for m in self.session.data.messages if m.id == self._run.assistant_message_id), None)
                if message:
                    message.step_ids.append(got["step"].id)
                    self._emit("message.done", {"message": message.model_dump(mode="json")})
            got["cancel"] = threading.Event()
            self._cli_cancels[id(got["step"])] = (got["step"], got["cancel"])
            return got["step"]

        try:
            step = await self._blocking(propose)
            session, edited = got["session"], None
            if step.lock_review or approval.needs_approval(registry.get(tool), session.data.approval_mode):
                if generation != self._approval_generation or session is not self.session:
                    step = await self._settle_owned(session, step, "the session changed or the user disconnected")
                    return step.model_dump(mode="json")
                decision = await self._cli_gate.request(step)
                if decision.decision == "reject":
                    step = await self._settle_owned(session, step, decision.note)
                    return step.model_dump(mode="json")
                edited = decision.params if decision.decision == "edit" else None
                step.lock_approved = True
            task = asyncio.create_task(self._blocking(session.run_approved, step.id, edited,
                                                       cancel=got["cancel"], budget=got["budget"]))
            got["task"] = task
            step = await asyncio.shield(task)
            return step.model_dump(mode="json")
        except RpcError:
            if 'step' not in got:
                raise
            step = await self._settle_owned(got['session'], got['step'], 'the run authorization ended')
            return step.model_dump(mode='json')
        except asyncio.CancelledError:
            async def cleanup() -> None:
                if "cancel" in got:
                    got["cancel"].set()
                if "step" in got:
                    self._cli_gate.cancel(got["step"].id, expected=got["step"])
                if "task" in got:
                    await asyncio.gather(got["task"], return_exceptions=True)
                if "step" in got:  # settle before relinquishing ownership, even under a second Stop
                    await self._settle_owned(got["session"], got["step"], "the agent stopped waiting")
            await _to_the_end(cleanup())
            raise
        finally:
            if "step" in got:
                self._cli_cancels.pop(id(got["step"]), None)
            if actor == self._cli_turn_actor and self._turn_cfg is not None and self._turn_cfg.pause_requested:
                paused_turn = self._turn
                async def finish_pause() -> None:
                    if self._turn is paused_turn:
                        await self._stop_turn("paused for manual corrections")
                self._spawn(finish_pause())

    async def _settle_owned(self, session: Session, step: Step, note: str | None) -> Step:
        """Revocation forbids new work, not cleanup of the already-owned proposal."""
        def settle():
            if any(candidate is step for candidate in session.data.steps):
                return self._settle(session, step.id, note)
            # A deleted or replaced timeline may reuse the display ID. Never
            # resolve that ID against its new owner just to settle this caller.
            if step.status in RUNNABLE:
                step.status, step.finished_at = 'rejected', time.time()
                step.result_text = 'rejected by user' + (f': {note}' if note else '')
            return step
        token = rpc.REQUEST_OWNERSHIP.set(None)
        try:
            return await self._blocking(settle)
        finally:
            rpc.REQUEST_OWNERSHIP.reset(token)

    @staticmethod
    def _settle(session: Session, step_id: str, note: str | None) -> Step:
        """Reject a step that is still waiting to run; one that ran or was rejected already stays as it is."""
        step = session.step(step_id)
        return session.reject(step_id, note) if step.status in RUNNABLE else step

    async def _previews_plan(self, actor: str, params: dict, expected_revision: DocumentRevision,
                             scope: Literal["step", "final"] = "step", step_id: str | None = None,
                             tool: str | None = None) -> dict:
        if (step_id is None) == (tool is None):
            raise EngineError("choose either a recorded step or a tool to preview")

        def plan():
            self._check_revision(expected_revision, "previewed")
            try:
                self._check_idle()
            except EngineError as error:
                return {"eligible": False, "scope": "step", "later_steps": 0, "can_apply_local": False,
                        "reason": "busy", "message": error.message}
            return self.session.plan_preview(params, scope, step_id=step_id, tool=tool)

        return await self._blocking(plan)

    async def _steps_preview(self, actor: str, step_id: str, params: dict, final_result: bool = False,
                             expected_revision: DocumentRevision | None = None) -> list[str]:
        def preview() -> list[str]:
            self._check_idle()
            self._check_revision(expected_revision, "previewed")
            return [base64.b64encode(record.data).decode("ascii")
                    for record in self.session.preview_edit(step_id, params, final_result=final_result)]
        return await self._blocking(preview)

    async def _steps_controls(self, actor: str, step_id: str,
                              locked_fields: list[str] | None = None, bypassed: bool | None = None) -> dict:
        def change() -> dict:
            from badshop.session.session import BYPASS_TOOLS
            self._check_idle()
            step = self.session.step(step_id)
            self.session._refuse_busy(self.session.data.steps)
            if locked_fields is not None and (len(locked_fields) > 30 or any(key not in step.params for key in locked_fields)):
                raise EngineError("choose existing parameter names to lock")
            if bypassed is not None and step.tool not in BYPASS_TOOLS:
                raise EngineError("this tool cannot be bypassed")
            if bypassed and self.session.artifacts.meta[step.params["image"]].frames > 1:
                raise EngineError("bypass is only available for still images")
            if locked_fields is not None:
                step.locked_fields = list(dict.fromkeys(locked_fields))
                self.session.changes.append(f"the user locked settings on step {step.index}: {step.locked_fields}")
            if bypassed is not None and bypassed != step.bypassed:
                self.session.edit(step_id, step.params)
                step.bypassed = bypassed
                self.session.replay_from(step_id)
            self._changed()
            return self._snapshot()
        def tracked_change():
            with branches.manual_edit(self.session, "change effect controls"):
                change()
            return self._snapshot()
        return await self._blocking(tracked_change)

    async def _steps_edit(self, actor: str, step_id: str, params: dict, auto_replay: bool | None = None,
                          replay: Literal["none", "local"] | None = None) -> dict:
        if replay is not None and auto_replay is not None:
            raise EngineError("choose replay or auto_replay for this edit")
        if replay == "local":
            def apply() -> dict:
                self._check_idle()
                self.session._refuse_busy(self.session.data.steps)
                blocker = self.session.local_replay_blocker(step_id)
                if blocker:
                    step, _, reason = blocker
                    return {"stale": [], "replay": {
                        "status": "blocked", "completed_invocations": [], "revision": self._document_revision,
                        "blocker": {"step_id": step.id, "invocation_id": step.invocation_id,
                                    "message": f"Step {step.index} ({step.tool}) {reason}."},
                    }}
                with branches.manual_edit(self.session, "edit step"):
                    stale = self.session.edit(step_id, params)
                    processed = self.session.replay_from(step_id, local_only=True)
                completed = [step.invocation_id for step in processed if step.status == "done"]
                outcome = {"status": "done", "completed_invocations": completed, "revision": self._document_revision}
                if processed and (failed := processed[-1]).status == "error":
                    outcome.update(status="failed", failed_step={
                        "step_id": failed.id, "invocation_id": failed.invocation_id,
                        "message": failed.error.message, "hint": failed.error.hint,
                    })
                return {"stale": [step.id for step in stale], "replay": outcome}

            return await self._blocking(apply)

        def edit() -> tuple[Session, list[Step], list[Step]]:
            with branches.manual_edit(self.session, "edit step"):
                return self.session, self.session.data.steps, self.session.edit(step_id, params)

        session, timeline, stale = await self._blocking(edit)
        if replay is None and (self.settings.auto_replay if auto_replay is None else auto_replay) and stale:
            self._spawn(self._auto_replay(session, timeline, step_id))
        return {"stale": [s.id for s in stale]}

    async def _auto_replay(self, session: Session, timeline: list[Step], step_id: str) -> None:
        try:
            # Branch switches replace the timeline inside the same Session, including a round trip.
            await self._blocking(lambda: session.replay_from(step_id)
                                 if session is self.session and session.data.steps is timeline else [])
        except Exception as e:  # nobody awaits this task: report instead of raising
            log.exception("auto replay failed")
            self._log("warning", f"replay failed: {getattr(e, 'message', e)}")

    async def _steps_replay_from(self, actor: str, step_id: str, use_cache: bool = True) -> list[dict]:
        # use_cache=False runs every step again, even one whose inputs did not change (spec 2, criterion 4)
        steps = await self._blocking(lambda: self.session.replay_from(step_id, use_cache=use_cache))
        return [s.model_dump(mode="json") for s in steps]

    async def _steps_delete(self, actor: str, step_id: str) -> dict:
        def remove():
            with branches.manual_edit(self.session, "delete step"):
                self.session.delete_last(step_id)
        await self._blocking(remove)
        return {"deleted": step_id}

    async def _history_undo(self, actor: str, expected_revision: DocumentRevision | None = None) -> dict:
        return await self._change_branch(lambda: branches.manual_restore(self.session), expected_revision)

    async def _history_redo(self, actor: str, expected_revision: DocumentRevision | None = None) -> dict:
        return await self._change_branch(lambda: branches.manual_restore(self.session, redo=True), expected_revision)

    async def _approval_preview(self, actor: str, step_id: str, invocation_id: str,
                                expected_revision: DocumentRevision, params: dict | None = None) -> dict:
        async with self._lock:
            self._check_revision(expected_revision, "previewed")
            if self._approval_preview_running:
                raise EngineError("a proposal preview is already rendering")
            gate = self._cli_gate if self._cli_gate.waiting_step(step_id) is not None else self.gate
            step = gate.waiting_step(step_id)
            session = self.session
            branch = session.data.active_branch_id
            if step is None or step.invocation_id != invocation_id or session.step(step_id) is not step:
                raise EngineError("this proposal is no longer waiting")
            validated = session.validate_step_params(step_id, step.params if params is None else params)
            call = session.local_preview_call(step.tool, validated, portable=params is None)
            self._approval_preview_running = True
        try:
            # The gate stays available throughout the render. Captured inputs
            # are immutable and the preview cannot publish session artifacts.
            task = asyncio.create_task(asyncio.to_thread(session.executor.run, call))
            await _to_the_end(task)
            outcome = task.result()
            if gate.waiting_step(step_id) is not step or session is not self.session or branch != session.data.active_branch_id:
                raise EngineError("this proposal is no longer waiting")
            self._check_revision(expected_revision, "previewed")
            if not outcome.ok:
                raise EngineError(outcome.error_message or "the proposal could not be rendered", hint=outcome.error_hint)
            return {"invocation_id": invocation_id, "revision": expected_revision,
                    "images": [base64.b64encode(record.data).decode("ascii") for record in outcome.outputs]}
        finally:
            self._approval_preview_running = False

    async def _approval_respond(self, actor: str, step_id: str, decision: Verdict, params: dict | None = None,
                                note: str | None = None) -> dict:
        # The gate checks an edit (valid as the user's, image ids in the session): a bad one is an
        # EngineError and the step waits on. A step in neither gate is the turn gate's clean EngineError.
        gate = self._cli_gate if step_id in self._cli_gate.pending() else self.gate
        if decision == "edit" and isinstance(params, dict) and step_id in gate.pending():
            # Keep invalid edits waiting: accepting the decision first would lose the approval card.
            self.session.validate_step_params(step_id, params)
        gate.respond(step_id, decision, params, note)
        return {"ok": True}

    # --- methods: artifacts and files -----------------------------------------------------------

    async def _artifacts_get(self, actor: str, id: str, max_px: MaxPx | None = None) -> dict:
        # Artifacts are immutable, so the viewer stays live while a tool runs.
        # A managed CLI must pass the tool gate before it can fetch result bytes.
        owner = rpc.REQUEST_OWNERSHIP.get()
        session = self.session
        if owner and owner.authorization_id:
            self._check_request_context(owner)
            grant = self._grants.get(owner.authorization_id)
            if grant is None:
                raise RpcError(rpc.FORBIDDEN, "The CLI authorization has ended.")
            if grant.standalone:
                if session.artifacts.resolve(id) not in session.visible_artifact_ids():
                    raise RpcError(rpc.FORBIDDEN, "This artifact is outside the CLI direction.")
            elif id not in grant.output_ids:
                raise RpcError(rpc.FORBIDDEN, "The artifact is not a completed CLI tool output.")
        result = await self._media_read(_artifact_payload, session, id, max_px)
        if owner and owner.authorization_id:
            self._check_request_context(owner)
        return result

    async def _media_read(self, function, *args):
        """Bound queued decoder buffers independently of document/control operations."""
        if self._media_pending >= 32:
            raise EngineError('the image view queue is full', hint='wait for current previews to finish')
        self._media_pending += 1
        try:
            async with self._media_slots:
                pending = asyncio.ensure_future(asyncio.to_thread(function, *args))
                await _to_the_end(pending)
                return pending.result()
        finally:
            self._media_pending -= 1

    async def _artifacts_import(self, actor: str, path: str | None = None, data: str | None = None,
                                name: str | None = None, source: Source | None = None,
                                expected_revision: DocumentRevision | None = None) -> dict:
        session = self.session
        timeline = session.data.steps
        if (path is None) == (data is None):
            raise RpcError(INVALID_PARAMS, "give either path or data",
                           {"hint": "path: a file the user picked; data: the image bytes in base64"})
        blob: bytes | None = None
        if path is not None:
            p = _user_path(path)
            blob = await asyncio.to_thread(_read_import, p)
            label = name or p.name
        elif _pasted_size(data) > MAX_PASTE_BYTES:
            raise _too_big(name or "the pasted image", MAX_PASTE_BYTES,
                           "Import it from a file or paste a smaller copy.")
        else:
            label = name or ""

        def do() -> dict:  # the store turns a file name into a label ("pasted" when there is none)
            if self.session is not session or session.data.steps is not timeline:
                raise EngineError("the session changed while the image was being read",
                                  hint="import the image again into the current session")
            self._check_revision(expected_revision, "used to import the image")
            base_revision = self._document_revision
            with branches.manual_edit(self.session, "import image"):
                working = self.session.import_image(_decode_paste(data) if blob is None else blob, label, source)
            original = self.session.artifacts.meta.get(working.original_id or "", working)
            return materials_api.import_result(working, original, base_revision, self._document_revision)

        return await self._blocking(do, publishing_import=True)

    async def _export(self, actor: str, artifact_id: str, name: str | None = None) -> dict:
        path = await self._blocking(lambda: self.session.export(artifact_id, name))
        return {"path": str(path)}

    # --- methods: providers -------------------------------------------------------------------

    def _cleanup_key(self, key_ref: str) -> None:
        try:
            profiles.delete_key(key_ref)
        except EngineError:
            self._log("warning", "an unused provider key could not be removed from the OS keychain")

    async def _providers_list(self, actor: str) -> list[dict]:
        self._check_profiles()
        return [p.model_dump(mode="json") for p in self._profiles.values()]

    async def _providers_save(self, actor: str, profile: dict, api_key: str | None = None) -> dict:
        retiring: list[CLIProvider] = []

        def save() -> dict:
            self._check_idle()
            self._check_profiles()
            p = profiles.parse_profile(profile)
            profiles.require_secure_transport(p)
            if p.id == local_vision.PROFILE_ID:
                raise EngineError("manage On-device AI in Settings → Assets")
            if p.kind == "cli" and api_key is not None:
                raise EngineError("CLI profiles use the CLI's own subscription login")
            old = self._profiles.get(p.id)
            if p.api_key_ref is not None and (old is None or p.api_key_ref != old.api_key_ref):
                raise EngineError("a profile cannot reference another provider's key")
            new_ref = None
            if api_key is not None:
                if not api_key.strip():
                    raise EngineError("the API key must not be empty")
                # Write a new key slot so a failed config write cannot replace the working credential.
                new_ref = f"{p.id}:{uuid.uuid4().hex}"
                profiles.store_key(new_ref, api_key)
                p = p.model_copy(update={"api_key_ref": new_ref, "api_key_env": None})
            elif (p.kind != "cli" and old and old.api_key_ref and not p.api_key_env
                  and "api_key_ref" not in profile
                  and old.kind == p.kind and old.api_base == p.api_base):
                # Omitted keeps the existing key only when kind and server URL stay identical;
                # changing kind/api_base clears it so a cloud secret is never sent to a new endpoint.
                p = p.model_copy(update={"api_key_ref": old.api_key_ref})
            if p.api_key_env:
                p = p.model_copy(update={"api_key_ref": None})
            updated = {**self._profiles, p.id: p}
            try:
                profiles.save_profiles(updated)
            except EngineError:
                if new_ref:
                    self._cleanup_key(new_ref)
                raise
            self._profiles = updated
            for key, provider in list(self._cli_providers.items()):
                if key[1] == p.id and provider.profile != p:
                    self._cli_providers.pop(key)
                    retiring.append(provider)
                    self._retired_clis.append(provider)
            if old and old.api_key_ref and old.api_key_ref != p.api_key_ref:
                self._cleanup_key(old.api_key_ref)
            return p.model_dump(mode="json")
        try:
            return await self._blocking(save)
        finally:
            # Persistence finishes before retirement. Failed saves keep the working
            # provider; cancellation after persistence still owns its cleanup.
            for provider in retiring:
                await self._close_cli(provider)
                self._retired_clis.remove(provider)

    async def _providers_select(self, actor: str, profile_id: str) -> dict:
        def select() -> None:
            self._check_idle()
            self._profile(profile_id)
            self.session.data.provider_profile_id = profile_id
            self._changed()
        try:
            await self._blocking(select)
        finally:
            await self._retire_clis(keep_profile=self.session.data.provider_profile_id)
        self._emit("provider.status", {"profile_id": profile_id, "status": "selected"})
        return self._snapshot()

    async def _providers_on_device(self, actor: str) -> dict:
        self._check_idle()
        self._check_profiles()
        if not local_runtime.available():
            raise EngineError("finish the On-device AI download first")
        session = self.session
        try:
            await self._local_runtime.endpoint()
        except ProviderError as e:
            raise EngineError(str(e)) from e

        def enable() -> None:
            self._check_idle()
            self._check_profiles()
            if self.session is not session:
                raise EngineError("the project changed during setup", hint="choose On-device AI in Settings")
            profile = profiles.Profile(id=local_vision.PROFILE_ID, kind="local",
                                       label=local_vision.LABEL, model="badshop")
            if self._profiles.get(profile.id) != profile:
                updated = {**self._profiles, profile.id: profile}
                profiles.save_profiles(updated)
                self._profiles = updated
            self.session.data.provider_profile_id = profile.id
            self._changed()
        try:
            await self._blocking(enable)
        finally:
            await self._retire_clis(keep_profile=self.session.data.provider_profile_id)
        self._emit("provider.status", {"profile_id": local_vision.PROFILE_ID, "status": "selected"})
        return self._snapshot()

    async def _providers_delete(self, actor: str, profile_id: str) -> dict:
        retiring: list[CLIProvider] = []
        def delete() -> None:
            self._check_idle()
            p = self._profile(profile_id)
            updated = {k: v for k, v in self._profiles.items() if k != profile_id}
            profiles.save_profiles(updated)
            self._profiles = updated
            for key, provider in list(self._cli_providers.items()):
                if key[1] == profile_id:
                    self._cli_providers.pop(key)
                    retiring.append(provider)
                    self._retired_clis.append(provider)
            if p.api_key_ref:
                self._cleanup_key(p.api_key_ref)
            if self.session.data.provider_profile_id == profile_id:
                self.session.data.provider_profile_id = None
                self._changed()
        try:
            await self._blocking(delete)
        finally:
            for provider in retiring:
                await self._close_cli(provider)
                self._retired_clis.remove(provider)
        return {"deleted": True}

    async def _providers_test(self, actor: str, profile_id: str, probe: bool = False) -> dict:
        # Capability inspection is offline. A paid test completion requires probe=true.
        task = asyncio.current_task()
        if probe:
            self._provider_probes.add(task)
        try:
            profile = self._profile(profile_id)
            if profile.kind == "cli":
                info = await asyncio.to_thread(inspect_cli, profile.cli, profile.executable)
                result = {"profile_id": profile_id, "status": "ready" if info["supported"] else "error",
                          **info, "capabilities": {"vision": True, "tool_calls": True}, "probed": False,
                          "warnings": ["Gemini CLI support is experimental"] if profile.cli == "gemini" else []}
                self._emit("provider.status", result)
                return result
            provider = await self._blocking(lambda: self._make_provider(self._profile(profile_id)))
            capabilities = await asyncio.to_thread(provider.check_capabilities)
            if probe:
                self._check_provider_network(profile)
                await provider.complete([{"role": "user", "content": "Reply with OK."}], [], lambda _: None)
            result = {"profile_id": profile_id, "status": "ready", "capabilities": capabilities,
                      "probed": probe, "warnings": getattr(provider, "warnings", [])}
        except (ProviderError, EngineError) as e:
            result = {"profile_id": profile_id, "status": "error", "error": str(e)}
        except asyncio.CancelledError:
            if not self._network_transition:
                raise
            result = {"profile_id": profile_id, "status": "error", "error": "Connection test cancelled: Local only is being enabled"}
        finally:
            self._provider_probes.discard(task)
        self._emit("provider.status", result)
        return result

    async def _providers_detect(self, actor: str) -> list[dict]:
        return await asyncio.to_thread(discover_clis)

    async def _diagnostics_get(self, actor: str) -> dict:
        from badshop.diagnostics import diagnostic_report
        return await asyncio.to_thread(diagnostic_report)

    # --- methods: settings and assets -----------------------------------------------------------

    async def _settings_get(self, actor: str) -> dict:
        return {**self.settings.model_dump(mode="json"), "effective_output_dir": str(self._output_dir()),
                "hosted_mode": self._hosted}

    async def _updates_begin(self, actor: str) -> dict:
        # The native updater owns HTTP, but core owns privacy policy. A lease is
        # released only AFTER the native HTTP future has completed or been dropped.
        if self.settings.no_remote or self._network_transition:
            raise EngineError("Local only blocks app update checks and downloads",
                              hint="turn off Local only in Settings to check for updates")
        if len(self._update_leases) >= 4:
            raise EngineError("an update operation is already running")
        lease = uuid.uuid4().hex
        self._update_leases[lease] = asyncio.Event()
        return {"lease": lease}

    async def _updates_end(self, actor: str, lease: str) -> dict:
        stopped = self._update_leases.pop(lease, None)
        if stopped is not None:
            stopped.set()
        return {"ended": stopped is not None}

    async def _settings_set(self, actor: str, values: dict) -> dict:
        async with self._settings_lock:
            # Reject invalid input before stopping anything. _apply_settings merges again under
            # the session lock, preserving changes queued behind an executing tool.
            try:
                proposed = Settings.model_validate({**self.settings.model_dump(), **values})
            except ValidationError as e:
                raise RpcError(INVALID_PARAMS, "invalid settings", {"hint": runner.explain(e)}) from None
            self._network_transition = proposed.no_remote and not self.settings.no_remote
            try:
                if self._network_transition:
                    updates = list(self._update_leases.values())
                    self._emit("updates.cancel", {})
                    await self._stop_materials()
                    probes = list(self._provider_probes)
                    for task in probes:
                        task.cancel()
                    downloads = list(self._downloads.values())
                    for download in downloads:
                        download.cancel.set()
                    if getattr(self, '_recipe_cancel', None) is not None:
                        self._recipe_cancel.set()
                    self._cancel_approvals("Local only is being enabled")
                    await self._stop_turn("Local only is being enabled")
                    await asyncio.gather(*probes, return_exceptions=True)
                    await self._retire_clis()
                    await asyncio.gather(*(download.task for download in downloads), return_exceptions=True)
                    try:
                        async with asyncio.timeout(UPDATE_STOP_TIMEOUT_S):
                            await asyncio.gather(*(stopped.wait() for stopped in updates))
                    except TimeoutError:
                        raise EngineError("could not confirm that the app update stopped",
                                          hint="Local only has not been enabled. Cancel the update or restart badshop, then try again") from None
                return (await self._blocking(self._apply_settings, values)).model_dump(mode="json")
            finally:
                self._network_transition = False

    def _apply_settings(self, values: dict) -> Settings:
        """Runs in a thread under the lock, so no tool is running while the executor is swapped, and the
        values merge into the settings as they are now: changes queued behind a running tool apply in
        order and none is lost."""
        try:
            new = Settings.model_validate({**self.settings.model_dump(), **values})
        except ValidationError as e:
            raise RpcError(INVALID_PARAMS, "invalid settings", {"hint": runner.explain(e)}) from None
        save_settings(new)
        old, self.settings = self.settings, new
        self._own(self.session)
        if (new.tool_timeout_s, new.tool_memory_mb) != (old.tool_timeout_s, old.tool_memory_mb):
            retired, self._executor = self._executor, self._new_executor()
            self.session.executor = self._executor
            retired.close()
        self.session.output_dir = self._output_dir()
        if new.fake_provider_script != old.fake_provider_script:
            self._provider = None
        return new

    async def _assets_status(self, actor: str) -> list[dict]:
        return await asyncio.to_thread(manifest.status)

    async def _assets_download(self, actor: str, name: str) -> dict:
        if self.settings.no_remote or self._network_transition:
            raise EngineError('remote downloads are disabled in Local only mode')
        # Not under the lock: a 170 MB model download must not hold up tools. Progress arrives as
        # asset.progress events through assets.PROGRESS.
        manifest.get_asset(name)
        if self._closed:
            raise EngineError("badshop is closing")
        if name in self._downloads:
            raise EngineError("this asset is already downloading")
        signal = threading.Event()
        def guarded_download() -> Path:
            from badshop.session import netpolicy
            with assets.thread_network_guard(netpolicy.refuse_private, netpolicy.connect_public):
                return manifest.download(name)
        task = asyncio.create_task(asyncio.to_thread(guarded_download))
        self._downloads[name] = _Download(signal, task)

        def finished(done: asyncio.Task) -> None:
            self._downloads.pop(name, None)
            if not done.cancelled():
                done.exception()  # observe a failure even if the requesting socket has gone away

        task.add_done_callback(finished)
        try:
            return {"path": str(await asyncio.shield(task))}
        except asyncio.CancelledError:
            signal.set()  # cancelling an asyncio waiter cannot interrupt its worker thread
            raise

    def _download_cancelled(self, name: str) -> bool:
        pending = self._downloads.get(name)
        return bool(pending and pending.cancel.is_set())

    async def _assets_cancel(self, actor: str, name: str) -> dict:
        pending = self._downloads.get(name)
        active = pending is not None and not pending.task.done()
        if active:
            pending.cancel.set()
        return {"cancelled": active}
