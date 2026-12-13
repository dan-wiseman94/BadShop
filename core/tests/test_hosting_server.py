import asyncio
import json
import os
import subprocess
import sys
import threading

import httpx
import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from badshop import __version__
from badshop.engine.cutout import CutoutParams
from badshop.providers.cli_provider import _cli_env
from badshop.server.main import main
from badshop.server.ws import bound_port, parse_allowed_origins, serve
from test_server_app import env as env
from test_server_app import run

ORIGIN = "https://editor.example:8443"


def test_server_import_is_lightweight():
    subprocess.run([sys.executable, "-c", """
import sys
import badshop.server.main
heavy = {"cv2", "rembg", "onnxruntime", "scipy", "skimage", "numba", "pymatting"}
assert not (loaded := heavy.intersection(sys.modules)), loaded
"""], check=True, timeout=30)


def test_health_while_session_worker_busy(env):
    async def body(app):
        async with await serve(app, "test", allowed_origins=[ORIGIN]) as server:
            started = asyncio.Event()
            release = threading.Event()
            loop = asyncio.get_running_loop()

            def work():
                loop.call_soon_threadsafe(started.set)
                release.wait(15)

            worker = asyncio.create_task(app._blocking(work))
            try:
                await asyncio.wait_for(started.wait(), 5)
                async with httpx.AsyncClient(trust_env=False, timeout=2) as client:
                    url = f"http://127.0.0.1:{bound_port(server)}/healthz?probe=1"
                    allowed = {"Origin": ORIGIN}
                    foreign = {"Origin": "https://unknown.example"}
                    get = await client.get(url, headers=allowed)
                    assert get.status_code == 200 and get.json() == {"status": "ok", "version": __version__}
                    assert get.headers["Content-Type"] == "application/json"
                    assert get.headers["Cache-Control"] == "no-store"
                    head = await client.head(url, headers=allowed)
                    assert head.status_code == 200 and head.content == b""
                    assert head.headers["Content-Length"] == str(len(get.content))
                    options = await client.options(url, headers=allowed)
                    assert options.status_code == 204 and options.content == b""
                    for response in (get, head, options):
                        assert response.headers["Access-Control-Allow-Origin"] == ORIGIN
                        assert response.headers["Vary"] == "Origin"
                        assert response.headers["Access-Control-Allow-Methods"] == "GET, HEAD, OPTIONS"
                    for headers, expected in (({}, 204), (foreign, 403)):
                        response = await client.options(url, headers=headers)
                        assert response.status_code == expected
                        assert "Access-Control-Allow-Origin" not in response.headers
                    response = await client.get(url, headers=foreign)
                    assert response.status_code == 200 and "Access-Control-Allow-Origin" not in response.headers
                    assert not worker.done()
            finally:
                release.set()
                await worker
    run(body)


def test_hosted_websocket_origin(env):
    async def body(app):
        async with await serve(app, "test", allowed_origins=[ORIGIN]) as server:
            url = f"ws://127.0.0.1:{bound_port(server)}/socket"
            async with connect(url, origin=ORIGIN) as ws:
                await ws.send(json.dumps({"type": "hello", "token": "test", "actor": "user"}))
                assert json.loads(await ws.recv())["actor"] == "user"
            with pytest.raises(InvalidStatus) as error:
                async with connect(url, origin="https://unknown.example"):
                    pytest.fail("unlisted origin upgraded")
            assert error.value.response.status_code == 403
    run(body)


@pytest.mark.parametrize("origin", ["*", "https://*.example", "https://x/", "https://x?", "https://x#f",
                                    "https://user@x", "https://x:65536", "https://x/path", "file://x"])
def test_invalid_allowed_origin(origin):
    with pytest.raises(ValueError, match="invalid allowed origin"):
        parse_allowed_origins([origin])


@pytest.fixture
def launches(env, monkeypatch):
    calls = []

    async def capture(*args, hosted):
        assert "BADSHOP_TOKEN" not in os.environ
        calls.append((*args, hosted))
        return 0

    monkeypatch.setattr("badshop.server.main._serve", capture)
    monkeypatch.delenv("BADSHOP_HOSTED", raising=False)
    return calls


def test_desktop_ignores_hosting_environment(launches, monkeypatch):
    monkeypatch.setenv("PORT", "3000")
    monkeypatch.setenv("BADSHOP_HOST", "0.0.0.0")
    monkeypatch.setenv("BADSHOP_TOKEN", "secret")
    monkeypatch.setenv("BADSHOP_NO_STDIN_EOF", "1")
    monkeypatch.setenv("BADSHOP_ALLOWED_ORIGINS", ORIGIN)
    assert main(["serve"]) == 0
    host, port, token, origins, ignore_eof, hosted = launches[0]
    assert hosted is False
    assert (host, port, origins, ignore_eof) == ("127.0.0.1", 0, [], False)
    assert token and token != "secret"


def test_hosted_token_stays_out_of_child_environments(launches, monkeypatch):
    monkeypatch.setenv("BADSHOP_TOKEN", "secret")
    assert "BADSHOP_TOKEN" not in _cli_env(sys.executable)
    assert main(["serve", "--hosted", "--port", "0"]) == 0
    assert launches[0][2] == "secret"
    assert launches[0][-1] is True
    assert "BADSHOP_TOKEN" not in os.environ


def test_hosted_cli_environment(launches, monkeypatch):
    monkeypatch.setenv("BADSHOP_HOSTED", "1")
    for key, value in {"BADSHOP_HOST": "::", "BADSHOP_PORT": "8000", "BADSHOP_TOKEN": "env-token",
                       "BADSHOP_ALLOWED_ORIGINS": " https://one.example, https://two.example ",
                       "BADSHOP_NO_STDIN_EOF": "YES"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("PORT", raising=False)
    origins = ["https://one.example", "https://two.example"]
    assert main(["serve"]) == 0
    assert launches[-1] == ("::", 8000, "env-token", origins, True, True)
    monkeypatch.setenv("PORT", "8001")
    monkeypatch.setenv("BADSHOP_TOKEN", "env-token")
    assert main(["serve"]) == 0
    assert launches[-1][1] == 8001
    monkeypatch.setenv("BADSHOP_TOKEN", "env-token")
    assert main(["serve", "--host", "::1", "--port", "0", "--token", "cli", "--allowed-origin", ORIGIN]) == 0
    assert launches[-1] == ("::1", 0, "cli", [*origins, ORIGIN], True, True)


def test_hosted_cli_rejects_missing_token_and_invalid_origin(env, monkeypatch, capsys):
    monkeypatch.delenv("BADSHOP_TOKEN", raising=False)
    for flags, message in ((["--host", "0.0.0.0"], "require an explicit --token"),
                           (["--allowed-origin", "*"], "invalid allowed origin")):
        with pytest.raises(SystemExit) as error:
            main(["serve", *flags])
        assert error.value.code != 0 and message in capsys.readouterr().err


def test_hosted_process_survives_closed_stdin(env, monkeypatch):
    monkeypatch.setenv("BADSHOP_HOSTED", "1")
    monkeypatch.setenv("BADSHOP_TOKEN", "hosted-test-token")
    monkeypatch.delenv("BADSHOP_NO_STDIN_EOF", raising=False)

    async def scenario():
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "badshop.server", "serve", "--host", "0.0.0.0", "--port", "0",
            "--no-stdin-eof", stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
        try:
            line = await asyncio.wait_for(proc.stdout.readline(), 30)
            handshake = json.loads(line)
            assert handshake == {"host": "0.0.0.0", "port": handshake["port"]}
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(proc.wait(), 0.3)
            async with httpx.AsyncClient(trust_env=False) as client:
                response = await client.get(f"http://127.0.0.1:{handshake['port']}/healthz")
                assert response.json()["status"] == "ok"
        finally:
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), 10)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
    asyncio.run(scenario())


def test_default_cutout_model(monkeypatch):
    monkeypatch.delenv("BADSHOP_DEFAULT_CUTOUT_MODEL", raising=False)
    assert CutoutParams(image="subject").model == "u2net"
    for setting, expected in (("", "u2net"), ("u2netp", "u2netp"), ("silueta", "silueta")):
        monkeypatch.setenv("BADSHOP_DEFAULT_CUTOUT_MODEL", setting)
        assert CutoutParams(image="subject").model == expected
        assert CutoutParams.model_json_schema()["properties"]["model"]["default"] == expected
    monkeypatch.setenv("BADSHOP_DEFAULT_CUTOUT_MODEL", "unknown")
    with pytest.raises(ValueError, match="BADSHOP_DEFAULT_CUTOUT_MODEL.*u2netp.*silueta"):
        CutoutParams(image="subject")
    assert CutoutParams(image="subject", model="u2net").model == "u2net"
