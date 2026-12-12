"""Project files (.badshop), the CLI recipe inside them, and the autosave.

A project is a zip: `session.json` (the SessionData, `"schema": 2`), `artifacts/<sha256><ext>` for every
artifact the session references, and `recipe.json` (the finished edits as a `badshop run` recipe). A
project may come from anywhere, so opening one trusts nothing in it: member names are never used as paths,
only the two compression methods badshop writes are accepted, sizes are checked before anything is read
and members are read a chunk at a time, every artifact must hash to its id and decode as an image, and
every failure is an EngineError. save refuses a project over the same size limits, so badshop never
writes a file it would then refuse to open.
"""

import contextlib
import hashlib
import json
import os
import re
import secrets
import stat
import struct
import time
import zipfile
from typing import BinaryIO
import zlib
from pathlib import Path, PurePosixPath

from pydantic import ValidationError

from badshop.atomic import sync_directory
from badshop.cli.argparse_gen import to_argv
from badshop.engine import assets
from badshop.engine.errors import EngineError
from badshop.session.artifacts import ArtifactStore, short
from badshop.session.models import SCHEMA, ArtifactMeta, SessionData, StepError
from badshop.session.session import Session, referenced_ids, result_text
from badshop.tools import runner
from badshop.tools.registry import REGISTRY, map_image_refs

EXT = ".badshop"
SESSION_JSON = "session.json"
RECIPE_JSON = "recipe.json"
ARTIFACT_MEMBER = re.compile(r"^artifacts/([0-9a-f]{64})\.[a-z]{3,4}$")
ARTIFACT_ID = re.compile(r"^[0-9a-f]{64}$")
# The ids Session._next_id makes (s1, s2... and m1, m2...: ASCII digits, no leading zero). It reads every
# step and message id a session names, and int() fails on some others ("s²", thousands of digits). Nine
# digits is far past any real session. Matched with fullmatch, so a trailing new line is refused too.
STEP_ID = re.compile(r"s[1-9][0-9]{0,8}")
MESSAGE_ID = re.compile(r"m[1-9][0-9]{0,8}")
# Size limits, uncompressed, shared by save and open_project. session.json has its own, smaller one:
# json.loads and pydantic turn 16 MB of the worst-shaped JSON into about 1 GB of objects.
MAX_SESSION_BYTES = 16 * 2**20
MAX_MEMBER_BYTES = 512 * 2**20  # one artifact
MAX_PROJECT_BYTES = 2 * 2**30  # session.json and every artifact together
MAX_ARCHIVE_BYTES = MAX_PROJECT_BYTES + 64 * 2**20  # recipes and ZIP metadata included
MAX_DIRECTORY_BYTES = 8 * 2**20
MAX_MEMBERS = 10_000
READ_CHUNK = 2**20
# The only compression methods badshop writes. zipfile inflates BZIP2 and LZMA members with no output
# limit at all, so a few KB of them can become gigabytes before any size check sees a byte.
METHODS = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
DAMAGED_HINT = "it may have been cut short or changed by something else; open another copy"
TOO_BIG_HINT = ("export the pictures you want to keep and start a new session for more; large imported "
                "originals (uncompressed BMP or TIFF files) take the most room")
# A step saved while it waited for approval or ran has no turn or tool left to finish it after a reopen.
# One nobody approved is rejected, as a stopped turn rejects what waits (ApprovalGate.cancel_all), so no
# replay ever runs it; one that was approved or running failed.
UNAPPROVED_TEXT = "rejected: badshop closed before it was approved"
INTERRUPTED = ("approved", "running")
INTERRUPTED_ERROR = StepError(message="badshop closed before this step finished",
                              hint="replay the step to run it again")

# What zipfile and zlib raise on a damaged archive (JSON and pydantic errors are handled first).
_ZIP_ERRORS = (zipfile.BadZipFile, zipfile.LargeZipFile, OSError, EOFError, ValueError, RuntimeError,
               NotImplementedError, struct.error, zlib.error)


def _member(meta: ArtifactMeta) -> str:
    return f"artifacts/{meta.blob_id}{meta.ext}"


def _mb(n: int) -> str:
    return f"{n / 2**20:,.1f} MB"


def _size_problem(session_bytes: int, artifact_bytes: dict[str, int]) -> str | None:
    """Why a project whose members have these uncompressed sizes is too big to open, or None."""
    if session_bytes > MAX_SESSION_BYTES:
        return f"session.json is {_mb(session_bytes)}, over the {_mb(MAX_SESSION_BYTES)} limit"
    for aid, size in artifact_bytes.items():
        if size > MAX_MEMBER_BYTES:
            return f"artifact {short(aid)} is {_mb(size)}, over the {_mb(MAX_MEMBER_BYTES)} limit"
    total = session_bytes + sum(artifact_bytes.values())
    if total > MAX_PROJECT_BYTES:
        return f"{_mb(total)} in all, over the {_mb(MAX_PROJECT_BYTES)} limit"
    return None


def export_recipe(session: Session) -> dict:
    """The session's finished edits as a CLI recipe, `{"vars": {}, "steps": [argv, ...]}`.

    Only done steps of tools that make images locally are included (not read-only looks, not network
    sources, not export). Image refs become `artifacts/<id><ext>` and each step writes its first output to
    `-o artifacts/<id><ext>`, so `badshop run recipe.json` inside an unzipped project rebuilds them."""

    def path_of(aid: str) -> str:
        meta = session.artifacts.meta.get(aid)
        if meta is None:
            raise EngineError(f"artifact {short(aid)} is missing from the session",
                              hint="this is a bug in badshop; export the images you want to keep")
        return _member(meta)

    steps = []
    for step in session.data.steps:
        spec = REGISTRY.get(step.tool)
        if step.status != "done" or spec is None or not spec.mutates or spec.network or spec.writes_files:
            continue
        raw = step.params
        if step.bypassed:
            spec = REGISTRY["transform"]
            raw = {"image": step.params["image"]}
        params = map_image_refs(spec.params, raw, path_of)
        argv = to_argv(spec, params)
        if step.outputs:  # before any "--": after it, "-o" would be read as a positional value
            at = argv.index("--") if "--" in argv else len(argv)
            argv[at:at] = ["-o", path_of(step.outputs[0])]
        steps.append(argv)
    return {"vars": {}, "steps": steps}


def _active_direction_ids(session: Session) -> set[str]:
    """Artifacts required by a cleaned active-direction copy (no undo/redo, inactive takes, deleted outputs, or chat)."""
    from badshop.session.session import _image_refs
    visible = session.visible_artifact_ids()
    ids: set[str] = {
        aid for aid in visible
        if aid in session.artifacts.meta and not session.artifacts.meta[aid].produced_by
    }
    ids.update(aid for aid in session.data.creative.source_roles.values() if aid in visible)
    for step in session.data.steps:
        ids.update(_image_refs(step), step.outputs, step.previous_outputs)
    pending = list(ids)
    while pending:
        item = session.artifacts.meta.get(pending.pop())
        if item is None:
            continue
        for ref in (*item.inputs, *([item.original_id] if item.original_id else [])):
            if ref not in ids:
                ids.add(ref)
                pending.append(ref)
    return ids & set(session.artifacts.ids())


def save(session: Session, path: Path, *, clean_copy: bool = False) -> Path:
    """Write the session to `path` (".badshop" is added when missing) and return the path written.

    Only the artifacts the session references are stored. With `clean_copy=True`, inactive branches,
    undo/redo snapshots, conversation messages, and provider transcripts are omitted without mutating
    the open session. The zip is written to a new temporary file in the same folder and moved over
    `path` in one step, so a crash mid-save leaves the previous file whole."""
    if not clean_copy:
        session.data.collect_history()
    path = Path(path)
    if path.suffix.lower() != EXT:
        path = path.with_name(path.name + EXT)
    if clean_copy:
        data_source = session.data.model_copy(deep=True, update={
            "branches": {},
            "active_branch_id": None,
            "undo_branch_id": None,
            "manual_undo": [],
            "manual_redo": [],
            "history_nodes": {},
            "messages": [],
            "transcript": [],
        })
        referenced = _active_direction_ids(session)
    else:
        data_source = session.data
        referenced = session.referenced_ids()
    missing = referenced.difference(session.artifacts.meta)
    if missing:
        raise EngineError(f"can't save: artifact {short(min(missing))} is missing from the session",
                          hint="this is a bug in badshop; export the images you want to keep")
    # The desktop lists images in insertion order. Preserve that order across Save and Open.
    keep = [aid for aid in session.artifacts.meta if aid in referenced]
    blobs = {session.artifacts.meta[aid].blob_id: aid for aid in keep}
    if len(blobs) + 2 > MAX_MEMBERS:
        raise EngineError("can't save: too many project members", hint=TOO_BIG_HINT)
    payload = data_source.model_dump(mode="json", by_alias=True)
    payload["artifacts"] = {aid: session.artifacts.meta[aid].model_dump(mode="json", by_alias=True)
                            for aid in keep}
    # Plain ASCII JSON: a lone surrogate (which a JSON client can send in any text) is written as an
    # escape and read back unchanged, where UTF-8 could not encode it at all.
    session_json = json.dumps(payload, indent=1).encode("ascii")
    recipe_json = (json.dumps(export_recipe(session), indent=2) + "\n").encode("ascii")
    problem = _size_problem(len(session_json), {blob: session.artifacts.size(aid) for blob, aid in blobs.items()})
    if problem:
        raise EngineError(f"can't save {path.name}: the project would be too big to open again ({problem})",
                          hint=TOO_BIG_HINT)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(8)}.part")
    created = False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # "x" makes a new file the way any saved file is made, so the umask sets its mode (mkstemp's 0600
        # would stay on the project after os.replace). An existing project keeps its own mode.
        with open(tmp, "xb") as fh:
            created = True
            with zipfile.ZipFile(fh, "w") as zf:
                zf.writestr(SESSION_JSON, session_json, zipfile.ZIP_DEFLATED)
                zf.writestr(RECIPE_JSON, recipe_json, zipfile.ZIP_DEFLATED)
                for aid in blobs.values():  # publish shared bytes once, preserving every logical use in metadata
                    zf.writestr(_member(session.artifacts.meta[aid]), session.artifacts.data(aid))
            fh.flush()
            os.fsync(fh.fileno())
        with contextlib.suppress(FileNotFoundError):
            os.chmod(tmp, stat.S_IMODE(path.stat().st_mode))
        with tmp.open("rb") as file:
            _preflight(path, file)
        _preserve_legacy(path, decoder=session.artifacts.decoder)
        os.replace(tmp, path)
        sync_directory(path.parent)
    except BaseException as e:
        if created:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
        if isinstance(e, OSError):
            raise EngineError(f"can't save {path} ({e})", hint="check the folder exists and is writable, "
                              "and the disk isn't full") from None
        raise
    return path


def _damaged(path: Path, what: str, hint: str = DAMAGED_HINT) -> EngineError:
    return EngineError(f"{path.name} is damaged: {what}", hint=hint)


def _too_big(path: Path, what: str) -> EngineError:
    return EngineError(f"{path.name} is too big to open ({what})",
                       hint="badshop never saves a project this big, so something else changed or made it; "
                            "open another copy")


def _unsafe(name: str) -> bool:
    """A member name that would land outside a folder if anything ever extracted it."""
    return (name.startswith("/") or "\\" in name or bool(re.match(r"[A-Za-z]:", name))
            or ".." in PurePosixPath(name).parts)


def _index(path: Path, zf: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    """Artifact id -> member. Refuses names that could climb out of a folder and compression methods
    badshop never writes (every member, read or not)."""
    found: dict[str, zipfile.ZipInfo] = {}
    if len(zf.infolist()) > MAX_MEMBERS:
        raise _too_big(path, "too many members")
    names = set()
    for info in zf.infolist():
        if info.filename in names:
            raise _damaged(path, f"member {info.filename!r} is stored twice")
        names.add(info.filename)
        if _unsafe(info.filename):
            raise EngineError(f"{path.name} isn't a safe badshop project: it holds a file named "
                              f"{info.filename!r}",
                              hint="badshop never writes names like that; don't open this file")
        if info.compress_type not in METHODS:
            raise EngineError(f"{path.name} isn't a badshop project: {info.filename!r} is compressed in a "
                              "way badshop never writes", hint="open a .badshop file saved by badshop")
        m = ARTIFACT_MEMBER.match(info.filename)
        if m:
            if m[1] in found:
                raise _damaged(path, f"artifact {short(m[1])} is stored twice")
            found[m[1]] = info
    return found


def _read(path: Path, zf: zipfile.ZipFile, info: zipfile.ZipInfo, cap: int) -> bytes:
    """A member's bytes, never more than `cap` of them in memory.

    The declared size is checked first, but it can lie: zipfile cuts a member down to its declared size
    (then fails its CRC) only after inflating, and one read() of a DEFLATE member may inflate up to 2 GiB.
    Reading a chunk at a time keeps every inflate step small, and the running total is checked as it
    grows, so this holds whatever the headers say."""
    if info.file_size > cap:
        raise _too_big(path, f"{info.filename} is {_mb(info.file_size)}, over the {_mb(cap)} limit")
    chunks: list[bytes] = []
    total = 0
    with zf.open(info) as fh:
        while chunk := fh.read(READ_CHUNK):
            total += len(chunk)
            if total > cap:
                raise _too_big(path, f"{info.filename} holds more than {_mb(cap)}")
            chunks.append(chunk)
    return b"".join(chunks)



def _imported_transcript(path: Path, entries: list[dict]) -> list[dict]:
    """Validate persisted provider messages, never treating a file's notes as app instructions.

    Schema 1–3 store transient system change notes. Discard those on import: the app
    reconstructs current state from validated steps, while UI messages retain history.
    Missing tool answers are allowed for interrupted autosaves; agent.context fills them.
    """
    def invalid():
        return _damaged(path, "invalid conversation history",
                        hint="open a known-good copy; the current project has not been replaced")

    if len(entries) > 50_000:
        raise invalid()
    result, pending = [], set()
    for entry in entries:
        invocation_id = entry.get('invocation_id')
        if invocation_id is not None and (not isinstance(invocation_id, str)
                                         or re.fullmatch(r'[0-9a-f]{32}', invocation_id) is None):
            raise invalid()
        completion = entry.get('completion')
        if completion is not None:
            from badshop.session.conversation import CompletionInfo
            try:
                completion = CompletionInfo.model_validate(completion).model_dump(exclude_defaults=True)
            except ValidationError:
                raise invalid() from None
        continuation_scope = entry.get('continuation_scope')
        if continuation_scope is not None and (not isinstance(continuation_scope, str)
                                                or not ARTIFACT_ID.fullmatch(continuation_scope)):
            raise invalid()
        if 'calls' in entry:
            from badshop.session.conversation import provider_message
            try:
                entry = provider_message(entry, thought_signatures=True)
            except (ValidationError, KeyError, TypeError):
                raise invalid() from None
        role = entry.get("role")
        if not isinstance(role, str) or role not in {"user", "assistant", "tool", "system", "developer"}:
            raise invalid()
        content = entry.get("content")
        if content is not None and not isinstance(content, str):
            raise invalid()
        if content is None and role != "assistant":
            raise invalid()
        if role in {"system", "developer"}:
            continue
        message = {"role": role, "content": content}
        if invocation_id is not None:
            if role != 'tool':
                raise invalid()
            message['invocation_id'] = invocation_id
        if completion is not None:
            message['completion'] = completion
        if continuation_scope is not None:
            message['continuation_scope'] = continuation_scope
        calls = entry.get("tool_calls")
        if role == "assistant" and content is None and not calls:
            raise invalid()
        if role != "assistant" and calls is not None:
            raise invalid()
        if role == "tool":
            call_id = entry.get("tool_call_id")
            if not isinstance(call_id, str) or call_id not in pending:
                raise invalid()
            pending.remove(call_id)
            message["tool_call_id"] = call_id
        else:
            pending = set()
        if calls is not None:
            if not isinstance(calls, list) or len(calls) > 128:
                raise invalid()
            normalized = []
            for call in calls:
                if not isinstance(call, dict):
                    raise invalid()
                call_id, function = call.get("id"), call.get("function")
                if (not isinstance(call_id, str) or not 1 <= len(call_id) <= 1024
                        or call_id in pending or call.get("type") != "function"
                        or not isinstance(function, dict)):
                    raise invalid()
                name, arguments = function.get("name"), function.get("arguments")
                if not isinstance(name, str) or not 1 <= len(name) <= 128 or not isinstance(arguments, str):
                    raise invalid()
                pending.add(call_id)
                normalized_call = {"id": call_id, "type": "function",
                                   "function": {"name": name, "arguments": arguments}}
                signature = call.get("thought_signature")
                if isinstance(signature, str) and 1 <= len(signature) <= 65536:
                    normalized_call["thought_signature"] = signature
                normalized.append(normalized_call)
            message["tool_calls"] = normalized
        result.append(message)
    from badshop.session.conversation import canonical
    return [canonical(entry) for entry in result]



def _session_data(path: Path, raw: bytes) -> SessionData:
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError) as e:  # UnicodeDecodeError is a ValueError too
        raise _damaged(path, f"session.json isn't JSON ({e})") from None
    schema = payload.get("schema") if isinstance(payload, dict) else None
    if type(schema) is not int or schema < 1:
        raise _damaged(path, "session.json has no schema number")
    if schema > SCHEMA:
        raise EngineError(f"{path.name} was saved by a newer badshop (project schema {schema}; "
                          f"this badshop reads schema {SCHEMA})", hint="update badshop to open it")
    try:
        from badshop.session.history import migrate
        data = SessionData.model_validate(migrate(payload))
    except ValidationError as e:
        raise _damaged(path, "session.json isn't a badshop session", hint=runner.explain(e)) from None
    if schema >= 6:
        if any('blob_id' not in meta for meta in payload.get('artifacts', {}).values()):
            raise _damaged(path, 'artifact byte identity is missing')
        if any(not {'invocation_id', 'output_ports', 'input_bindings'} <= step.keys()
               for step in payload.get('steps', [])):
            raise _damaged(path, 'step invocation identity is missing')
    data.transcript = _imported_transcript(path, data.transcript)
    if len({step.id for step in data.steps}) != len(data.steps):
        raise _damaged(path, "duplicate step ids")
    if [step.index for step in data.steps] != list(range(1, len(data.steps) + 1)):
        raise _damaged(path, "step indexes are not in timeline order")
    if len({message.id for message in data.messages}) != len(data.messages):
        raise _damaged(path, "duplicate message ids")
    if schema < 6:
        from badshop.tools.registry import image_refs
        producers = {}
        for step in data.steps:
            spec = REGISTRY.get(step.tool)
            if spec:
                step.input_bindings = {aid: producers[aid] for aid in image_refs(spec.params, step.params)
                                       if aid in producers}
            step.output_ports = {f'legacy:{i}': aid for i, aid in enumerate(step.outputs or step.previous_outputs)}
            producers.update({aid: (step.invocation_id, key) for key, aid in step.output_ports.items()})
    from badshop.tools.registry import image_refs
    invocations = set()
    for step in data.steps:
        if step.invocation_id in invocations:
            raise _damaged(path, 'duplicate invocation ids')
        if any(invocation not in invocations for invocation, port in step.input_bindings.values()):
            raise _damaged(path, 'input binding does not name an earlier invocation')
        invocations.add(step.invocation_id)
        if set(step.output_ports.values()) != set(step.outputs or step.previous_outputs):
            raise _damaged(path, 'named outputs do not match step outputs')
        if step.tool not in REGISTRY:
            continue  # preserved as opaque data; the application permits read-only inspection
        try:  # stored params were validated when the step was made; anything else was changed since
            runner.validate(step.tool, step.params)
        except EngineError as e:
            raise _damaged(path, f"step {step.index} ({step.tool}) has bad parameters", hint=e.hint) from None
        if not step.input_bindings.keys() <= set(image_refs(REGISTRY[step.tool].params, step.params)):
            raise _damaged(path, 'input binding does not name a parameter image')
    for aid, meta in data.artifacts.items():
        if not ARTIFACT_ID.match(aid) or meta.id != aid:
            raise _damaged(path, f"artifact {aid[:16]!r} is listed under the wrong id")
    # every id Session._next_id reads: an odd one would make each later propose() or add_message() fail
    named = [(f"step {step.index} has", step.id, STEP_ID) for step in data.steps]
    for n, message in enumerate(data.messages, 1):
        named.append((f"message {n} has", message.id, MESSAGE_ID))
        named += [(f"message {n} names a step by", sid, STEP_ID) for sid in message.step_ids]
    named += [(f"artifact {short(aid)} names its step by", meta.produced_by, STEP_ID)
              for aid, meta in data.artifacts.items() if meta.produced_by is not None]
    for what, name, pattern in named:
        if not pattern.fullmatch(name):
            raise _damaged(path, f"{what} an id badshop never makes ({name[:16]!r})")
    # v1 had no directions; defaults migrate it without changing its timeline or pixels.
    data.schema_ = SCHEMA
    if data.active_branch_id is not None and data.active_branch_id not in data.branches:
        raise _damaged(path, "the active creative direction is missing")
    for bid, branch in [*data.branches.items(), *((s.id, s) for s in [*data.manual_undo, *data.manual_redo])]:
        state = data.branch_state(branch)
        if bid != branch.id:
            raise _damaged(path, "a creative direction is listed under the wrong id")
        if any(aid not in data.artifacts for aid in branch.artifact_ids):
            raise _damaged(path, "a creative direction references a missing artifact")
        # Reuse the same step/parameter/id checks, without nesting branch data recursively.
        branch_payload = {"schema": schema, "id": data.id, "name": branch.name,
                          "created_at": branch.created_at, "steps": [s.model_dump() for s in state.steps],
                          "messages": [m.model_dump() for m in state.messages],
                          "transcript": state.transcript}
        validated = _session_data(path, json.dumps(branch_payload).encode("ascii"))
        state.steps, state.transcript = validated.steps, validated.transcript
        # Serialized counters are only hints. Recompute from validated IDs so
        # an older/manual writer cannot make a retained undo ID reusable.
        step_ids = [step.id for step in state.steps] + [sid for message in state.messages for sid in message.step_ids]
        branch.max_step_number = max((int(sid[1:]) for sid in step_ids), default=0)
        branch.max_message_number = max((int(message.id[1:]) for message in state.messages), default=0)
        data.set_branch_state(branch, state)
    data.collect_history()
    return data


def _finish_interrupted(data: SessionData, artifacts: ArtifactStore) -> None:
    """Steps saved while waiting for approval or running (an autosave taken mid-turn): nothing can finish
    them after a reopen, because the turn and the worker are gone."""
    now = time.time()
    for step in data.steps:
        if step.status == "proposed":
            step.status, step.finished_at, step.result_text = "rejected", now, UNAPPROVED_TEXT
        elif step.status in INTERRUPTED:
            step.status, step.finished_at = "error", now
            step.error = INTERRUPTED_ERROR.model_copy()
            step.result_text = result_text(step, artifacts)


def _preserve_legacy(path: Path, *, decoder=None) -> None:
    """Keep a verified, byte-identical pre-v6 archive before format replacement.

    Never replace an earlier backup. Publication is exclusive and only happens
    after the bounded project reader has verified metadata and every image.
    """
    if not path.exists():
        return
    try:
        with path.open('rb') as file, zipfile.ZipFile(_preflight(path, file)) as archive:
            raw = _read(path, archive, archive.getinfo(SESSION_JSON), MAX_SESSION_BYTES)
            payload = json.loads(raw)
            schema = payload.get('schema') if isinstance(payload, dict) else None
    except (zipfile.BadZipFile, KeyError, ValueError):
        return  # Saving over a non-project file is not a format migration.
    if type(schema) is not int or not 1 <= schema < SCHEMA:
        return
    temporary = path.with_name(f'.{path.name}.{secrets.token_hex(8)}.backup.part')
    try:
        with path.open('rb') as source, temporary.open('xb') as target:
            remaining = MAX_ARCHIVE_BYTES
            while chunk := source.read(min(READ_CHUNK, remaining + 1)):
                remaining -= len(chunk)
                if remaining < 0:
                    raise _too_big(path, 'legacy backup exceeds the archive limit')
                target.write(chunk)
            target.flush()
            os.fsync(target.fileno())
        verified = open_project(temporary, decoder=decoder)
        verified.artifacts.close()
        index = 0
        while True:
            suffix = f'-{index}' if index else ''
            backup = path.with_name(f'{path.stem}.pre-v{SCHEMA}{suffix}{EXT}')
            try:
                if os.name == 'nt':
                    os.rename(temporary, backup)
                else:
                    os.link(temporary, backup)
                break
            except FileExistsError:
                index += 1
        sync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def _preflight(path: Path, file: BinaryIO) -> BinaryIO:
    """Bound directory allocation on the stream ZipFile will actually read."""
    from badshop.archives import check_directory

    try:
        check_directory(file, archive_bytes=MAX_ARCHIVE_BYTES,
                        directory_bytes=MAX_DIRECTORY_BYTES, members=MAX_MEMBERS)
    except ValueError as e:
        raise _too_big(path, str(e)) from None
    return file


def open_project(path: Path, **session_kw) -> Session:
    """Open a project as a new Session (`session_kw` go to Session: executor, emit, output_dir, on_change).

    Reads only session.json and the listed `artifacts/<sha256><ext>` members, a chunk at a time and within
    the size limits. Checks the schema (a newer one is refused), every step's tool and params, that every
    step and message id is one badshop makes, every artifact's hash and that it decodes as an image badshop
    imports, and that every artifact the session references is present. A step saved while waiting for
    approval comes back rejected; one saved while approved or running comes back failed. Every failure is
    an EngineError; nothing outside the returned Session changes."""
    path = Path(path)
    if path.suffix == '.sqlite' and path.resolve().parent == autosave_path().resolve().parent:
        from badshop.session.recovery import load
        return load(path, **session_kw)
    try:
        with path.open("rb") as file, zipfile.ZipFile(_preflight(path, file)) as zf:
            members = _index(path, zf)
            try:
                info = zf.getinfo(SESSION_JSON)
            except KeyError:
                raise EngineError(f"{path.name} isn't a badshop project (it has no session.json)",
                                  hint="open a .badshop file saved by badshop") from None
            data = _session_data(path, _read(path, zf, info, MAX_SESSION_BYTES))
            missing = [aid for aid, meta in data.artifacts.items() if meta.blob_id not in members]
            if missing:
                raise _damaged(path, f"artifact {short(missing[0])} is missing")
            problem = _size_problem(info.file_size, {meta.blob_id: members[meta.blob_id].file_size
                                                   for meta in data.artifacts.values()})
            if problem:
                raise _too_big(path, problem)
            artifacts = ArtifactStore(decoder=session_kw.get("decoder"))
            decoded_blobs: dict[str, tuple[ArtifactMeta, Path]] = {}
            for aid, meta in data.artifacts.items():
                cached = decoded_blobs.get(meta.blob_id)
                if cached is not None:
                    template, blob_path = cached
                    artifacts.add_verified_use(
                        template, blob_path, identity=aid, label=meta.label,
                        produced_by=meta.produced_by, source=meta.source,
                        original_id=meta.original_id, invocation_id=meta.invocation_id,
                        output_key=meta.output_key, input_ids=meta.inputs,
                        legacy_identity=meta.legacy_identity,
                    )
                    continue
                blob = _read(path, zf, members[meta.blob_id], MAX_MEMBER_BYTES)
                if hashlib.sha256(blob).hexdigest() != meta.blob_id:
                    raise _damaged(path, f"artifact {short(aid)} doesn't match its id")
                try:  # decodes through the import formats only (never EPS), within MAX_IMPORT_PIXELS
                    first = artifacts.add(blob, meta.label, produced_by=meta.produced_by, source=meta.source,
                                          original_id=meta.original_id, identity=aid,
                                          invocation_id=meta.invocation_id, output_key=meta.output_key,
                                          input_ids=meta.inputs, legacy_identity=meta.legacy_identity)
                except EngineError as e:
                    raise _damaged(path, f"artifact {short(aid)} can't be opened: {e.message}") from None
                decoded_blobs[meta.blob_id] = (first, artifacts._data[first.id])
    except EngineError:
        raise
    except (FileNotFoundError, IsADirectoryError, PermissionError) as e:
        raise EngineError(f"can't open {path} ({e.strerror or e})", hint="check the path") from None
    except _ZIP_ERRORS as e:
        raise EngineError(f"{path.name} isn't a badshop project, or it is damaged ({type(e).__name__}: {e})",
                          hint="open a .badshop file saved by badshop; " + DAMAGED_HINT) from None
    return _restore(path, data, artifacts, session_kw)


def _preserve_legacy_paste_alpha(steps: list) -> None:
    """Compatibility for schema <= 6 paste steps recorded before `hard_alpha` existed.

    Remove when pre-hard-alpha paste compatibility is retired in a future major project schema.
    """
    for step in steps:
        if isinstance(step, dict):
            params = step.get("params")
            if step.get("tool") == "paste" and isinstance(params, dict) and "hard_alpha" not in params:
                step["params"] = {**params, "hard_alpha": False}
        elif step.tool == "paste" and "hard_alpha" not in step.params:
            step.params = {**step.params, "hard_alpha": False}


def _restore(path, data, artifacts, session_kw):
    """Shared normalization and reference validation for archive and local recovery."""
    # Immutable provenance is a DAG. Iterative traversal bounds Python stack use
    # even for a long valid edit chain and refuses forged self/cross-use cycles.
    visited, visiting = set(), set()
    for aid in artifacts.meta:
        stack = [(aid, False)]
        while stack:
            current, exiting = stack.pop()
            if exiting:
                visiting.remove(current)
                visited.add(current)
                continue
            if current in visiting:
                raise _damaged(path, f'artifact {short(current)} has cyclic provenance')
            if current in visited:
                continue
            meta = artifacts.meta.get(current)
            if meta is None:
                raise _damaged(path, f'artifact {short(current)} is missing')
            visiting.add(current)
            stack.append((current, True))
            stack.extend((parent, False) for parent in {*meta.inputs, *([meta.original_id] if meta.original_id else [])})
    _finish_interrupted(data, artifacts)
    _preserve_legacy_paste_alpha(data.steps)
    for recipe in data.recipes:
        if isinstance(recipe, dict):
            _preserve_legacy_paste_alpha(recipe.get("steps", []))
    session = Session(data, artifacts, **session_kw)  # Session makes data.artifacts the store's metas
    missing = session.referenced_ids() - set(artifacts.ids())
    for branch in [*data.branches.values(), *data.manual_undo, *data.manual_redo]:
        state = data.branch_state(branch)
        branch_data = SessionData(id=data.id, name=branch.name, created_at=branch.created_at,
                                  steps=state.steps, messages=state.messages, transcript=state.transcript)
        _finish_interrupted(branch_data, artifacts)
        _preserve_legacy_paste_alpha(branch_data.steps)
        state.steps, state.transcript = branch_data.steps, branch_data.transcript
        data.set_branch_state(branch, state)
        missing |= referenced_ids(branch_data, artifacts.meta) - set(artifacts.ids())
    if missing:
        raise _damaged(path, f"artifact {short(min(missing))} is missing")
    return session


def autosave_path() -> Path:
    """Where the open session is saved after every change (spec §9)."""
    return assets.data_dir() / "autosave" / "session.sqlite"


def autosave(session: Session, *, extra_operations=()) -> None:
    """Save the open session to the data dir (spec §9); raises EngineError like save."""
    from badshop.session.recovery import collect, save as save_recovery
    save_recovery(session, autosave_path(), extra_operations=extra_operations)
    # Collection failure must not turn a committed recovery into a failed save.
    with contextlib.suppress(OSError):
        collect(autosave_path().parent)


def claim_autosave() -> Path | None:
    """Set the autosave the last run left behind out of this run's way, and return it (None: there is none).

    A core calls this once at launch, before its session can change. Every autosave commits
    `autosave/session.sqlite`, so without this the new session's first change would overwrite what a
    crashed run left there before anyone could restore it (spec §9: the next launch offers to restore it;
    §10: a restarted core reopens it). The file is moved to `autosave/previous.sqlite` and that path is
    returned. With nothing to move (the last run changed nothing, or crashed again before it did), a
    previous.sqlite that no later run replaced is still returned, so the offer outlives a crash loop.
    Creates nothing and never raises: a file that can't be moved stays where it is and None is returned
    (a folder that refuses the rename usually refuses the autosave's temp file too, so the file waits for the
    next launch)."""
    path = autosave_path()
    previous = path.with_name('previous.sqlite')
    try:
        if path.exists():
            from badshop.session.recovery import has_committed_document, settle
            settle(path)
            if has_committed_document(path):
                with contextlib.suppress(FileNotFoundError):
                    os.replace(path, previous)
            else:
                path.unlink(missing_ok=True)
        if previous.is_file():
            return previous
        # Old ZIP recovery is a migration input, never overwritten by the new writer.
        # Restoring it validates all bytes, then the next change commits SQLite.
        legacy = path.with_name(f'session{EXT}')
        backup = path.with_name(f'previous{EXT}')
        with contextlib.suppress(FileNotFoundError):
            os.replace(legacy, backup)
        if backup.is_file():
            return backup
        preserved = list(path.parent.glob('corrupt-*.sqlite'))
        return max(preserved, key=lambda p: p.stat().st_mtime) if preserved else None
    except EngineError as error:
        # Preserve an unreadable standalone database as evidence, so fresh work
        # can still autosave. Never separate a database from an unsettled journal,
        # or replace a store belonging to a newer supported-format migration.
        companions = [path.with_name(path.name + suffix) for suffix in ('-journal', '-wal', '-shm')]
        if error.message == 'could not settle interrupted recovery' and not any(p.exists() for p in companions):
            preserved = path.with_name(f'corrupt-{secrets.token_hex(8)}.sqlite')
            try:
                os.replace(path, preserved)
                return preserved
            except OSError:
                pass
        return path
    except OSError:
        return None
