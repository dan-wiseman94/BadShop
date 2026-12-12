"""User-only asset pack management, registered separately to keep CoreApp small."""
import base64
from typing import Annotated

from pydantic import Field

from badshop.engine.layouts import definitions
from badshop.session import packs, remix

Ids = Annotated[list[str], Field(min_length=1, max_length=100)]
Name = Annotated[str, Field(min_length=1, max_length=200)]


def register(app):
    @app.dispatcher.method("remix.inspect", actors="user")
    async def inspect_remix(actor: str, artifact_id: str, expected_revision: int):
        def inspect():
            app._check_idle()
            app._check_revision(expected_revision, "shared")
            return remix.inspect(app.session, artifact_id)
        return await app._blocking(inspect)

    @app.dispatcher.method("remix.export", actors="user")
    async def export_remix(actor: str, artifact_id: str, expected_revision: int, include_credits: bool = False):
        def write():
            app._check_idle()
            app._check_revision(expected_revision, "shared")
            return {"path": str(remix.export(app.session, artifact_id, include_credits))}
        return await app._blocking(write)

    @app.dispatcher.method("remix.download", actors="user")
    async def download_remix(actor: str, artifact_id: str, expected_revision: int, include_credits: bool = False):
        from badshop.engine.errors import EngineError
        from badshop.server.media_wire import BINARY_ARTIFACTS
        from badshop.session import scratch
        binary = BINARY_ARTIFACTS.get()

        def build():
            app._check_idle()
            app._check_revision(expected_revision, "shared")
            temp = scratch.temporary("media")
            try:
                from pathlib import Path
                exported = remix.export(app.session, artifact_id, include_credits, output_dir=Path(temp.name))
                size = exported.stat().st_size
                if size > 47 * 2**20:
                    raise EngineError("the editable remix exceeds the browser transfer budget",
                                      hint="browser project transfers support up to 47 MiB; share a shorter remix or use the desktop app")
                raw = exported.read_bytes()
                return {
                    "filename": f"remix-{app.session.artifacts.resolve(artifact_id)[:8]}.badshop",
                    "mime": "application/x-badshop",
                    "data": raw if binary else base64.b64encode(raw).decode("ascii"),
                }
            finally:
                temp.cleanup()

        return await app._blocking(build)

    @app.dispatcher.method("tools.preview", actors="user")
    async def preview(actor: str, tool: str, params: dict, expected_revision: int):
        def render():
            app._check_idle()
            app._check_revision(expected_revision, "previewed")
            return ["data:image/png;base64," + base64.b64encode(record.data).decode()
                    for record in app.session.preview_tool(tool, params)]
        return await app._blocking(render)

    @app.dispatcher.method("layouts.list", actors="user")
    async def layouts_list(actor: str):
        return definitions()

    @app.dispatcher.method("packs.list", actors="user")
    async def packs_list(actor: str):
        return packs.listing()

    @app.dispatcher.method("packs.install", actors="user")
    async def packs_install(actor: str, id: str):
        return await app._blocking(packs.install_builtin, app.library, id)

    @app.dispatcher.method("packs.export", actors="user")
    async def packs_export(actor: str, ids: Ids, path: str, name: Name = "My badshop pack"):
        return await app._blocking(packs.export_pack, app.library, ids, path, name)

    @app.dispatcher.method("packs.import", actors="user")
    async def packs_import(actor: str, path: str):
        return await app._blocking(packs.import_pack, app.library, path)
