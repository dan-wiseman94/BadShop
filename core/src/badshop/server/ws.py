"""The WebSocket transport (spec §5.6): a token handshake, then JSON-RPC 2.0 in text frames both ways."""

import asyncio
import contextlib
import hmac
import json
import logging
import re
import socket
import sys
from dataclasses import dataclass
from collections.abc import Callable, Iterable, Sequence
from urllib.parse import urlsplit

from websockets.asyncio.server import Server, ServerConnection
from websockets.asyncio.server import serve as ws_serve
from websockets.exceptions import ConnectionClosed
from websockets.datastructures import Headers
from websockets.http11 import Request, Response
from websockets.frames import CloseCode
from pydantic import ValidationError

from badshop import __version__
from badshop.build_identity import build_identity
from badshop.server.protocol import PROTOCOL_VERSION, DocumentContext, Welcome
from badshop.server.app import CoreApp
from badshop.server.auth import actor_token
from badshop.server.queues import MessageQueue
from badshop.server.rpc import INTERNAL_ERROR
from badshop.server import rpc
from badshop.server.grants import AdapterGrant

HELLO_TIMEOUT_S = 10.0
MAX_HELLO_BYTES = 16 * 1024
MAX_CONNECTIONS = 64
MAX_MESSAGE = 64 * 2**20  # a big photo sent to artifacts.import as base64
MAX_REQUESTS = 64  # never retain an unbounded number of long-running calls per socket
MAX_REQUEST_BYTES = 64 * 2**20
ACTOR = re.compile(r"user|updater|cli:(claude|codex|gemini)")  # agent:* actors live in the core, never on a socket
ORIGINS = [None, "tauri://localhost", "http://tauri.localhost", "https://tauri.localhost",
           re.compile(r"http://(?:127\.0\.0\.1|localhost|\[::1\]):[0-9]+")]

log = logging.getLogger("badshop.server")


def parse_allowed_origins(raw: Iterable[str]) -> list[str]:
    origins = []
    for item in raw:
        origin = item.strip()
        if not re.fullmatch(r"https?://(?:[a-zA-Z0-9.-]+|\[[a-fA-F0-9:.]+\])(?::[0-9]+)?", origin):
            raise ValueError(f"invalid allowed origin {origin!r}: expected http(s)://host[:port]")
        try:
            urlsplit(origin).port  # validate the IPv6 literal and port range
        except ValueError as error:
            raise ValueError(f"invalid allowed origin {origin!r}: {error}") from error
        origins.append(origin)
    return origins


class _HealthConnection(ServerConnection):
    # websockets 16 rejects every method except GET before process_request and
    # Request has no method field. Adapt only these two exact health routes.
    _prefix: bytes | None = b""
    health_method = "GET"

    def data_received(self, data: bytes) -> None:
        if self._prefix is not None:
            data = self._prefix + data
            for method in (b"HEAD", b"OPTIONS"):
                route = method + b" /healthz"
                if data.startswith((route + b" ", route + b"?")):
                    self.health_method = method.decode("ascii")
                    data = b"GET" + data[len(method):]
                    break
                if route.startswith(data):
                    self._prefix = data
                    return
            self._prefix = None
        super().data_received(data)


@dataclass
class _Clients:
    users: int = 0  # open connections whose actor is "user"
    total: int = 0  # total concurrent WebSocket connections


async def _hello(ws: ServerConnection, token: str, app: CoreApp) -> tuple[str, AdapterGrant | None, str | None] | None:
    """The actor the first message names, or None once the connection is closed with 1008."""
    try:
        raw = await asyncio.wait_for(ws.recv(), HELLO_TIMEOUT_S)
    except TimeoutError:
        await ws.close(CloseCode.POLICY_VIOLATION, "no hello")
        return None
    if not isinstance(raw, str) or len(raw) > MAX_HELLO_BYTES:
        await ws.close(CloseCode.POLICY_VIOLATION, "the first message must be a hello")
        return None
    try:
        msg = json.loads(raw)
    except (ValueError, RecursionError):  # not JSON, or nested too deep for the parser
        msg = None
    given = msg.get("token") if isinstance(msg, dict) else None
    actor = msg.get("actor") if isinstance(msg, dict) else None
    if not isinstance(msg, dict) or msg.get("type") != "hello":
        reason = "the first message must be a hello"
    elif not isinstance(actor, str) or not ACTOR.fullmatch(actor):
        reason = "unknown actor"
    elif 'protocol' in msg and (type(msg['protocol']) is not int or msg['protocol'] != PROTOCOL_VERSION):
        reason = "incompatible protocol; update the app and core together"
    elif not isinstance(given, str):
        reason = "bad token"
    elif actor.startswith('cli:') and hasattr(app, 'authenticate_cli'):
        try:
            context = DocumentContext.model_validate(msg['context']) if 'context' in msg else None
        except ValidationError:
            await ws.close(CloseCode.POLICY_VIOLATION, 'invalid document context')
            return None
        grant = app.authenticate_cli(given, actor, token, context)
        if grant is not None:
            # Capture the run before sending welcome, while this exact bearer
            # is still current. Discovery sockets never get a run assignment.
            run_id = (grant.run_id if grant.run_token is not None
                      and hmac.compare_digest(given, grant.run_token) else None)
            return grant.execution_actor, grant, run_id
        reason = 'bad token'
    elif not hmac.compare_digest(given.encode("utf-8", "surrogatepass"), actor_token(token, actor).encode("utf-8")):
        reason = 'bad token'
    else:
        return actor, None, None
    await ws.close(CloseCode.POLICY_VIOLATION, reason)
    return None


async def _write(ws: ServerConnection, outbox: asyncio.Queue) -> None:
    """The connection's only writer: replies and events leave in the order they were queued."""
    with contextlib.suppress(ConnectionClosed):
        while True:
            await ws.send(await outbox.get())


async def _answer(app: CoreApp, raw: str, actor: str, enqueue: Callable[[str], None],
                  grant: AdapterGrant | None = None, connection_run_id: str | None = None) -> None:
    request_id = None
    try:
        if grant is not None:
            try:
                request = json.loads(raw)
            except (ValueError, RecursionError):
                request = None  # The dispatcher reports malformed JSON normally.
            if isinstance(request, dict) and isinstance(request.get('method'), str):
                candidate = request.get('id')
                request_id = candidate if isinstance(candidate, (str, int)) and not isinstance(candidate, bool) else None
                if not grant.standalone:
                    if connection_run_id is not None and grant.run_id != connection_run_id:
                        raise rpc.RpcError(rpc.FORBIDDEN, 'This CLI connection belongs to another run.')
                    if connection_run_id is None and request['method'] != 'tools.list':
                        raise rpc.RpcError(rpc.FORBIDDEN, 'This CLI connection has no active run authorization.')
                context, run_id = app.authorize_cli(grant, request['method'])
                request.pop('context', None)
                request.pop('run_id', None)
                request.pop('operation_id', None)
                if context is not None:
                    request['context'] = context
                if run_id is not None:
                    request['run_id'] = run_id
                raw = json.dumps(request)
        reply = await app.dispatcher.handle(raw, actor)
    except rpc.RpcError as error:
        reply = rpc.error_response(request_id, error)
    except Exception:  # the dispatcher answers every frame itself, so this is a bug; still answer
        log.exception("a request crashed the dispatcher")
        reply = json.dumps({"jsonrpc": "2.0", "id": None, "error": {
            "code": INTERNAL_ERROR, "message": "internal error",
            "data": {"hint": "Check the current session before repeating this action.", "outcome": "unknown"}}})
    if reply is not None:
        enqueue(reply)


async def _connection(app: CoreApp, token: str, clients: _Clients, ws: ServerConnection) -> None:
    grant = None
    try:
        identity = await _hello(ws, token, app)
        if identity is None:
            return
        actor, grant, connection_run_id = identity
        await ws.send(Welcome(actor=grant.actor if grant else actor, version=__version__, build_id=build_identity(),
                              core_instance_id=app.core_instance_id, event_seq=app._event_seq,
                              capabilities=['document-context', 'ordered-events', 'binary-artifact-v1'] +
                                           (['cli-session-grant'] if grant and not grant.standalone else []),
                              context=app._document_context() if grant and grant.standalone else None).model_dump_json())
    except ConnectionClosed:  # gone before the handshake finished
        if grant is not None and grant.standalone:
            app._grants.revoke(grant)
        return
    outbox = MessageQueue()
    closing: asyncio.Task | None = None

    def overload() -> None:
        nonlocal closing
        if closing is None:
            closing = asyncio.create_task(ws.close(CloseCode.TRY_AGAIN_LATER, "client is too far behind"))

    def enqueue(message: str) -> None:
        if closing is not None:
            return
        try:
            outbox.put_nowait(message)
        except asyncio.QueueFull:
            overload()

    async def send(message: str) -> None:
        if actor == "user" or (actor == "updater" and json.loads(message)["method"] == "updates.cancel"):
            enqueue(message)

    writer = asyncio.create_task(_write(ws, outbox))
    requests: set[asyncio.Task] = set()  # in flight; the strong refs keep them alive
    request_bytes = 0
    unsubscribe = app.subscribe(send, on_overflow=overload) if actor in ("user", "updater") else None
    if actor == "user":
        clients.users += 1
    try:
        async for raw in ws:
            if not isinstance(raw, str):
                await ws.close(CloseCode.UNSUPPORTED_DATA, "JSON-RPC goes in text frames")
                break
            # Each request runs as its own task, so a long tools.run never holds up an approval.respond.
            size = sys.getsizeof(raw)
            if len(requests) >= MAX_REQUESTS or request_bytes + size > MAX_REQUEST_BYTES:
                overload()
                break
            request_bytes += size
            task = asyncio.create_task(_answer(app, raw, actor, enqueue, grant, connection_run_id))
            requests.add(task)
            def finished(task, size=size):
                nonlocal request_bytes
                requests.discard(task)
                request_bytes -= size
            task.add_done_callback(finished)
    except ConnectionClosed:  # an error code, or no close frame at all: the UI process died
        pass
    finally:
        if grant is not None and grant.standalone:
            app._grants.revoke(grant)
        if unsubscribe is not None:
            unsubscribe()
        writer.cancel()
        pending = list(requests)
        for task in pending:  # nobody is left to read the answers
            task.cancel()
        if actor == "user":
            clients.users -= 1
            if clients.users == 0:
                app.on_client_gone()  # the UI is gone: stop the turn, reject what waits for approval
        # Wait for them: a call already in a session thread finishes first, and the server's
        # wait_closed() (so main's app.close()) only returns once every request has ended.
        await asyncio.gather(writer, *pending, *([closing] if closing else []), return_exceptions=True)


async def serve(app: CoreApp, token: str, host: str = "127.0.0.1", port: int = 0, *,
                sock: socket.socket | None = None, allowed_origins: Sequence[str] | None = None) -> Server:
    """Listen for clients of `app` on host:port (port 0: a free one), or on `sock`, a socket that is
    already listening (main binds it before it makes the app). `close()` the returned server (it closes
    `sock` too), then `await wait_closed()`: every connection gets 1001, and it returns once every
    request has ended."""
    clients = _Clients()
    origins = [*ORIGINS, *parse_allowed_origins(allowed_origins or ())]

    def process_request(connection: _HealthConnection, request: Request) -> Response | None:
        if request.path.partition("?")[0] != "/healthz":
            return None
        headers = Headers({"Cache-Control": "no-store", "Content-Type": "application/json", "Connection": "close"})
        supplied = request.headers.get_all("Origin")
        allowed = len(supplied) == 1 and any(
            rule.fullmatch(supplied[0]) if isinstance(rule, re.Pattern) else rule == supplied[0]
            for rule in origins
        )
        if allowed:
            headers["Access-Control-Allow-Origin"] = supplied[0]
            headers["Access-Control-Allow-Methods"] = "GET, HEAD, OPTIONS"
            headers["Vary"] = "Origin"
        if connection.health_method == "OPTIONS":
            if supplied and not allowed:
                return Response(403, "Forbidden", headers)
            return Response(204, "No Content", headers)
        body = json.dumps({"status": "ok", "version": __version__}).encode()
        headers["Content-Length"] = str(len(body))
        return Response(200, "OK", headers, b"" if connection.health_method == "HEAD" else body)

    async def handler(ws: ServerConnection) -> None:
        if clients.total >= MAX_CONNECTIONS:
            await ws.close(CloseCode.TRY_AGAIN_LATER, "too many local connections")
            return
        clients.total += 1
        try:
            await _connection(app, token, clients, ws)
        finally:
            clients.total -= 1

    where = {"sock": sock} if sock is not None else {"host": host, "port": port}
    # compression=None: on loopback deflate only costs CPU, and most payloads are base64 images anyway
    return await ws_serve(handler, max_size=MAX_MESSAGE, compression=None, origins=origins,
                          create_connection=_HealthConnection, process_request=process_request, **where)


def bound_port(server: Server) -> int:
    return server.sockets[0].getsockname()[1]
