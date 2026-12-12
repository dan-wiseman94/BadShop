"""Run inside the Linux runtime image with its default environment and user."""

import asyncio
import importlib
import importlib.util
import json
import os
import sys
from pathlib import Path
from urllib.request import Request, urlopen

from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

ORIGIN = "https://badshop.pages.dev"
TOKEN = "container-smoke-token"
ADDRESS = "127.0.0.1:18080"


def _check_health():
    request = Request(f"http://{ADDRESS}/healthz", headers={"Origin": ORIGIN})
    with urlopen(request, timeout=10) as response:
        assert response.status == 200 and json.load(response)["status"] == "ok"
        assert response.headers["Access-Control-Allow-Origin"] == ORIGIN


async def check_server():
    proc = await asyncio.create_subprocess_exec(
        "badshop-core", "serve", stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        env={**os.environ, "BADSHOP_TOKEN": TOKEN, "BADSHOP_ALLOWED_ORIGINS": ORIGIN, "PORT": "18080"},
    )
    try:
        line = await asyncio.wait_for(proc.stdout.readline(), 120)
        assert json.loads(line) == {"host": "0.0.0.0", "port": 18080}, line
        await asyncio.to_thread(_check_health)

        url = f"ws://{ADDRESS}"
        async with connect(url, origin=ORIGIN) as ws:
            await ws.send(json.dumps({"type": "hello", "actor": "user", "token": TOKEN}))
            welcome = json.loads(await asyncio.wait_for(ws.recv(), 10))
            assert welcome["type"] == "welcome" and welcome["actor"] == "user", welcome
        try:
            async with connect(url, origin="https://evil.example"):
                raise AssertionError("unlisted browser origin upgraded")
        except InvalidStatus as error:
            assert error.response.status_code == 403, error
        proc.terminate()
        assert await asyncio.wait_for(proc.wait(), 30) == 0, proc.returncode
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


def main():
    assert os.environ["BADSHOP_HOSTED"] == "1"
    for name in ("LICENSE", "model-licenses.md", "THIRD_PARTY_NOTICES.md"):
        assert (Path("/usr/share/doc/badshop") / name).read_bytes(), name
    for name in ("pytest", "ruff", "hypothesis"):
        assert importlib.util.find_spec(name) is None, f"development dependency present: {name}"
    importlib.import_module("badshop.server.main")
    heavy = {"cv2", "rembg", "onnxruntime", "scipy", "skimage", "numba", "pymatting"}
    assert not (loaded := heavy.intersection(sys.modules)), f"eager imports: {loaded}"
    asyncio.run(check_server())
    for name in ("onnxruntime", "numba", "cv2", "rembg"):
        importlib.import_module(name)
    print("Container smoke passed")


if __name__ == "__main__":
    main()
