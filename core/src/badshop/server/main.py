"""`badshop-core`: the headless core that the desktop shell (and, from Plan 5, MCP proxies) talk to."""

import argparse
import asyncio
import contextlib
import json
import os
import secrets
import signal
import socket
import sys
import threading
import time
from pathlib import Path
from collections.abc import Callable

from badshop import __version__
from badshop.engine.errors import EngineError
from badshop.server.app import CoreApp
from badshop.server.lease import runtime_lease
from badshop.server.settings import load_settings
from badshop.server.ws import bound_port, parse_allowed_origins, serve


_LOOPBACK = {"127.0.0.1", "::1", "localhost"}


def _port(text: str) -> int:
    n = int(text) if text.isdigit() else -1
    if not 0 <= n <= 65535:
        raise argparse.ArgumentTypeError(f"{text!r} is not a port number (0-65535; 0 picks a free one)")
    return n


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="badshop-core", description="The badshop core: sessions, tools and the "
                                "agent, served to the app over a local WebSocket.")
    p.add_argument("--version", action="version", version=f"badshop-core {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="serve the WebSocket API and /healthz")
    s.add_argument("--hosted", action="store_true",
                   default=os.getenv("BADSHOP_HOSTED", "").strip().lower() in {"1", "true", "yes"},
                   help="read server defaults from the hosting environment")
    s.add_argument("--host")
    s.add_argument("--port", type=_port)
    s.add_argument("--token", help="required for non-loopback hosts")
    s.add_argument("--allowed-origin", action="append", default=[],
                   help="allow this exact browser origin (repeatable)")
    s.add_argument("--no-stdin-eof", action="store_true",
                   help="keep serving after stdin closes")
    m = sub.add_parser("mcp", help="serve CLI-scoped MCP tools over stdio")
    m.add_argument("--connect", required=True)
    credential = m.add_mutually_exclusive_group()
    credential.add_argument("--token", help="legacy alternative to the BADSHOP_MCP_TOKEN environment variable")
    credential.add_argument("--credential-file", type=Path, help=argparse.SUPPRESS)
    m.add_argument("--actor", choices=("cli:claude", "cli:codex", "cli:gemini"), required=True)
    m.add_argument("--heartbeat-seconds", type=float, default=60, help=argparse.SUPPRESS)
    return p


def _stdout_to_stderr() -> None:
    """After the handshake stdout carries nothing more: point it at stderr (the log), so a stray print from a
    library or the tool worker can neither break the protocol nor block on a pipe nobody reads."""
    sys.stdout.flush()
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())


def _install_stop() -> asyncio.Event:
    """From now on SIGINT (Ctrl-C) and SIGTERM (the shell quitting) set the returned event instead of
    killing the process."""
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows event loops have no signal handlers
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
    return stop


def _windows_pipe_eof(fd: int, stopped: Callable[[], bool]) -> bool | None:
    """Watch a Windows pipe without a pending ReadFile; None selects normal file reads.

    A blocked read on inherited stdin can stall a spawned Python interpreter's initial
    tell/seek checks (CPython bpo-34780). This watcher is the pipe's only reader, so it can
    safely drain exactly the available bytes without holding an empty synchronous read.
    """
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetFileType.argtypes = [wintypes.HANDLE]
    kernel.GetFileType.restype = wintypes.DWORD
    kernel.PeekNamedPipe.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                                    ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
                                    ctypes.POINTER(wintypes.DWORD)]
    kernel.PeekNamedPipe.restype = wintypes.BOOL
    handle = msvcrt.get_osfhandle(fd)  # borrowed handle; fd retains ownership
    if kernel.GetFileType(handle) != 3:  # FILE_TYPE_PIPE
        return None
    available = wintypes.DWORD()
    while not stopped():
        if not kernel.PeekNamedPipe(handle, None, 0, None, ctypes.byref(available), None):
            # Other failures preserve the existing behavior for unreadable stdin.
            # Never fall back to a blocking read after a failed pipe query.
            return ctypes.get_last_error() in (109, 233)  # BROKEN_PIPE, PIPE_NOT_CONNECTED
        if available.value:
            if not os.read(fd, min(available.value, 65536)):
                return True
        else:
            time.sleep(.05)
    return False


def _stop_at_stdin_eof(stop: asyncio.Event) -> None:
    """When stdin is not a terminal, set `stop` once stdin reaches end of file (spec §5.7). The desktop
    shell spawns the core with a stdin pipe it never writes to: if the shell dies without stopping the core,
    its end of the pipe closes, and the core stops as on SIGTERM instead of running on with nobody to serve.
    Anything written to stdin is read and dropped. A terminal is left alone (Ctrl-C stops the core there)."""
    if sys.stdin is None:  # started without a stdin at all (fd 0 closed): nothing to watch
        return
    try:
        fd = sys.stdin.fileno()
    except (OSError, ValueError):
        return
    if os.isatty(fd):
        return
    loop = asyncio.get_running_loop()

    def at_eof() -> None:
        if stop.is_set():  # a signal came first
            return
        stop.set()  # before the message: a dead shell may have taken the stderr pipe with it
        with contextlib.suppress(OSError):
            print("badshop-core: stdin closed (whoever started the core is gone); stopping",
                  file=sys.stderr, flush=True)

    def wait_for_eof() -> None:
        try:
            pipe_eof = _windows_pipe_eof(fd, stop.is_set) if os.name == "nt" else None
            if pipe_eof is False:
                return
            if pipe_eof is None:
                while os.read(fd, 65536):
                    pass
        except OSError:  # an unreadable stdin (GNU nohup gives it /dev/null opened write-only)
            return
        with contextlib.suppress(RuntimeError):  # the loop has closed: the core stopped already
            loop.call_soon_threadsafe(at_eof)

    threading.Thread(target=wait_for_eof, name="badshop-stdin", daemon=True).start()


async def _serve(host: str, port: int, token: str, allowed_origins: list[str], no_stdin_eof: bool,
                 *, hosted: bool = False) -> int:
    from badshop.session import scratch
    await asyncio.to_thread(scratch.collect)
    # Bind before the app exists: CoreApp sets the last run's autosave aside for its restore offer as soon
    # as it is made (Task 12), and a start that can't listen must leave it for the next one to offer.
    try:
        listener = socket.create_server((host, port), family=socket.AF_INET6 if ":" in host else socket.AF_INET,
                                        dualstack_ipv6=host == "::" and socket.has_dualstack_ipv6())
    except OSError as e:
        print(f"badshop-core: can't listen on {host}:{port} ({e.strerror or e})", file=sys.stderr)
        return 1
    try:
        app = CoreApp(load_settings(), hosted=hosted)
        server = await serve(app, token, sock=listener, allowed_origins=allowed_origins)
        connect_host = "127.0.0.1" if host in {"0.0.0.0", "::", ""} else host
        if ":" in connect_host:
            connect_host = f"[{connect_host}]"
        app.set_connection(f"ws://{connect_host}:{bound_port(server)}", token)
    except BaseException:
        listener.close()
        raise
    try:
        stop = _install_stop()  # before the handshake line: the shell may stop the core as soon as it reads it
        if not no_stdin_eof:
            _stop_at_stdin_eof(stop)
        handshake = ({"port": bound_port(server), "token": token} if host in _LOOPBACK
                     else {"host": host, "port": bound_port(server)})
        print(json.dumps(handshake), flush=True)
        _stdout_to_stderr()
        await stop.wait()
    finally:
        server.close()  # every client gets 1001; each connection cancels the requests it still has open
        app.session.executor.cancel()  # a tool one of them is running stops now, not at its time limit
        await server.wait_closed()  # returns once every connection and every request has ended
        await app.close()  # stops the turn (as if the UI had closed), autosaves, closes the tool worker
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    a = parser.parse_args(argv)
    from badshop.diagnostics import configure_logging
    configure_logging()
    if a.cmd == "mcp":
        from badshop.mcp.proxy import run_stdio
        credential = a.credential_file or a.token or os.environ.get("BADSHOP_MCP_TOKEN")
        if credential is None:
            parser.error("the MCP bridge requires BADSHOP_MCP_TOKEN or an explicit credential")
        asyncio.run(run_stdio(a.connect, credential, a.actor, heartbeat_s=a.heartbeat_seconds))
        return 0
    env = os.environ if a.hosted else {}
    if a.token is None:
        a.token = env.get("BADSHOP_TOKEN")
    os.environ.pop("BADSHOP_TOKEN", None)  # Never inherited by workers or providers.
    if a.host is None:
        a.host = env.get("BADSHOP_HOST") or "127.0.0.1"
    if a.host not in _LOOPBACK and not (a.token or "").strip():
        parser.error("non-loopback hosts require an explicit --token or hosted BADSHOP_TOKEN")
    a.no_stdin_eof |= env.get("BADSHOP_NO_STDIN_EOF", "").strip().lower() in {"1", "true", "yes"}
    configured = [o for o in env.get("BADSHOP_ALLOWED_ORIGINS", "").split(",") if o.strip()]
    try:
        if a.port is None:
            a.port = _port(env.get("PORT") or env.get("BADSHOP_PORT") or "0")
        origins = parse_allowed_origins([*configured, *a.allowed_origin])
    except (argparse.ArgumentTypeError, ValueError) as error:
        parser.error(str(error))
    try:
        # Acquire before CoreApp claims recovery or loads mutable settings. Hold until
        # its final autosave and worker cleanup finish, including startup failures.
        with runtime_lease():
            return asyncio.run(_serve(a.host, a.port, a.token or secrets.token_urlsafe(32), origins, a.no_stdin_eof,
                                      hosted=bool(a.hosted)))
    except EngineError as e:
        print(f"badshop-core: {e.message}\nhint: {e.hint}", file=sys.stderr)
        return 1
