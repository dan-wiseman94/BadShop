"""Real Inspector endpoint: SDK -> stdio -> WS -> worker, then cleanup."""
import asyncio
import base64
import io
import os
from pathlib import Path
import sys

import psutil
from PIL import Image
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.types import ImageContent


def test_disposable_inspector_view_and_cleanup(tmp_path):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    user_config = tmp_path / "user-config"
    user_config.mkdir()
    sentinel = user_config / "settings.json"
    sentinel.write_text('{"approval_mode":"ask_all"}')
    original = sentinel.read_bytes()
    script = Path(__file__).resolve().parents[2] / "scripts" / "inspect_mcp.py"
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(script), "--scratch-parent", str(scratch)],
        env={**os.environ, "BADSHOP_CONFIG_DIR": str(user_config)},
    )
    baseline = {p.pid for p in psutil.Process().children(recursive=True)}
    children = []

    async def body():
        with (tmp_path / "stderr.log").open("w+") as log:
            async with stdio_client(params, errlog=log) as (read, write):
                async with ClientSession(read, write, read_timeout_seconds=30) as client:
                    await client.initialize()
                    listed = await client.list_tools()
                    assert "view" in {tool.name for tool in listed.tools}
                    log.seek(0)
                    aid = next(line.split(": ", 1)[1].strip() for line in log
                               if line.startswith("Sample image: "))
                    result = await client.call_tool("view", {"image": aid})
                    assert not result.is_error
                    content = next(c for c in result.content if isinstance(c, ImageContent))
                    with Image.open(io.BytesIO(base64.b64decode(content.data))) as image:
                        assert image.size == (64, 64)
                        assert image.convert("RGB").getpixel((0, 0)) == (255, 0, 255)
                    assert list(scratch.glob("badshop-inspector-*/data"))
                    children.extend(
                        p for p in psutil.Process().children(recursive=True) if p.pid not in baseline
                    )
                    assert children
    asyncio.run(body())
    assert sentinel.read_bytes() == original
    assert not list(scratch.iterdir())
    _, alive = psutil.wait_procs(children, timeout=5)
    assert not alive
