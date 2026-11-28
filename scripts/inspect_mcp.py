"""Disposable real core + stdio MCP endpoint for MCP Inspector (development only)."""
from __future__ import annotations

import argparse
import asyncio
import io
import logging
import os
import secrets
import sys
import tempfile
from pathlib import Path


async def serve(image: Path | None, root: Path) -> None:
    # Set isolation before importing anything that resolves application directories.
    for key in list(os.environ):
        if key.startswith("BADSHOP_"):
            del os.environ[key]
    for key, folder in (("CONFIG_DIR", "config"), ("DATA_DIR", "data"),
                        ("LOG_DIR", "logs"), ("OUT", "exports")):
        os.environ[f"BADSHOP_{key}"] = str(root / folder)
    os.environ["PYTHON_KEYRING_BACKEND"] = "keyring.backends.null.Keyring"
    os.environ["REMBG_HOME"] = str(root / "models")
    os.environ["U2NET_HOME"] = str(root / "models")

    from PIL import Image
    from badshop.diagnostics import configure_logging
    from badshop.mcp.proxy import run_stdio
    from badshop.server.app import CoreApp
    from badshop.server.auth import actor_token
    from badshop.server.settings import Settings
    from badshop.server.ws import bound_port, serve as serve_ws

    configure_logging()
    app = CoreApp(Settings(approval_mode="auto", no_remote=True,
                           output_dir=str(root / "exports")))
    server = None
    try:
        if image:
            data = image.read_bytes()
        else:
            sample = io.BytesIO()
            Image.new("RGB", (64, 64), "magenta").save(sample, format="PNG")
            data = sample.getvalue()
        artifact = app.session.import_image(data, image.stem if image else "inspector-sample")
        token = secrets.token_urlsafe(32)
        server = await serve_ws(app, token)
        url = f"ws://127.0.0.1:{bound_port(server)}"
        app.set_connection(url, token)
        print(f"Disposable Inspector session: {root}\nSample image: {artifact.id}",
              file=sys.stderr, flush=True)
        await run_stdio(url, actor_token(token, "cli:codex"), "cli:codex")
    finally:
        if server:
            server.close()
            app.session.executor.cancel()
            await server.wait_closed()
        app.session.artifacts.close()
        await app.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", type=Path, help="Import a copy of this image instead of the sample")
    parser.add_argument("--scratch-parent", type=Path, help="Existing parent for the disposable directory")
    args = parser.parse_args()
    try:
        with tempfile.TemporaryDirectory(prefix="badshop-inspector-", dir=args.scratch_parent) as folder:
            try:
                asyncio.run(serve(args.image, Path(folder).resolve()))
            finally:
                # Windows cannot remove the disposable log while its handler is open.
                logging.shutdown()
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
