import shutil
import base64
import tempfile
import os
import time

import pytest
from PIL import Image

from badshop.engine.errors import EngineError
from badshop.session import branches, project
from badshop.session.local_collection import LocalCollections
from badshop.session.media import MediaSources
from badshop.session.session import Session
from badshop.server.media_api import register
from badshop.server.rpc import FORBIDDEN
from test_server_app import Client, Failed, run, env as env


def test_preview_collection_enforces_age_and_bytes_without_touching_imports(tmp_path, monkeypatch):
    from badshop.session import media as module
    media = MediaSources(tmp_path / 'previews')
    media.root.mkdir()
    folders = [media.root / (str(index) * 32) for index in (1, 2, 3)]
    for folder in folders:
        folder.mkdir()
        (folder / 'frame.png').write_bytes(b'x' * 10)
    os.utime(folders[0], (time.time() - 90000, time.time() - 90000))
    monkeypatch.setattr(module, 'PREVIEW_BUDGET_BYTES', 15)
    media.collect(keep=folders[2].name)
    assert list(media.root.iterdir()) == [folders[2]]
    assert (folders[2] / 'frame.png').read_bytes() == b'x' * 10


def gif(path):
    images = [Image.new("RGB", (80, 60), color) for color in ("red", "green", "blue")]
    images[0].save(path, save_all=True, append_images=images[1:], duration=[100, 200, 300], loop=0)


def test_gif_timecodes_and_frozen_import_survive_source_removal(tmp_path):
    source = tmp_path / "reaction.gif"
    gif(source)
    media = MediaSources(tmp_path / "cache")
    preview = media.preview(str(source), "video", count=3)
    assert [c["time_s"] for c in preview["candidates"]] == [0, .1, .3]
    assert preview["sheet_data_url"].startswith("data:image/png;base64,")
    source.unlink()
    session = Session.new()
    result = media.import_selected(session, preview["id"], ["1"])
    meta = session.artifacts.meta[result["artifacts"][0]["id"]]
    assert session.artifacts.image(meta.id).getpixel((1, 1))[:3] == (0, 128, 0)
    assert "0.100s" in meta.source.title
    file = tmp_path / "saved.badshop"
    project.save(session, file)
    restored = project.open_project(file)
    assert "source_sha256" in restored.data.transcript[-1]["content"]
    assert "time_s" in restored.data.transcript[-1]["content"]


def test_crop_keeps_page_and_original_pixels(tmp_path):
    source = tmp_path / "scan.png"
    im = Image.new("RGB", (80, 60), "blue")
    im.save(source)
    media = MediaSources(tmp_path / "cache")
    preview = media.preview(str(source), "document")
    session = Session.new()
    branches.create(session, "Crop")
    result = media.import_selected(session, preview["id"], ["0"], crop=(5, 10, 35, 40))
    meta = session.artifacts.meta[result["artifacts"][0]["id"]]
    assert (meta.width, meta.height) == (30, 30)
    assert session.artifacts.meta[meta.original_id].width == 80
    assert meta.id in session.visible_artifact_ids()
    assert "Page 1" in meta.source.title
    assert result["provenance"]["crop"] == (5, 10, 35, 40)
    assert session.data.steps[-1].tool == "cutout"
    assert session.data.steps[-1].params["box"] == [5, 10, 35, 40]


def test_media_invalid_selection_and_crop_do_not_mutate(tmp_path):
    source = tmp_path / "reaction.gif"
    gif(source)
    media = MediaSources(tmp_path / "cache")
    preview = media.preview(str(source), "video", count=3)
    for ids, options in [(["../secret"], {}), (["0"], {"crop": [-1, 0, 20, 20]}),
                         (["0"], {"animate": True}), (["0", "0"], {})]:
        session = Session.new()
        with pytest.raises(EngineError):
            media.import_selected(session, preview["id"], ids, **options)
        assert not session.artifacts.ids()


def test_selected_frames_use_existing_animate_tool(tmp_path):
    source = tmp_path / "reaction.gif"
    gif(source)
    media = MediaSources(tmp_path / "cache")
    preview = media.preview(str(source), "video", count=3)
    session = Session.new()
    result = media.import_selected(session, preview["id"], ["0", "1", "2"], animate=True, delay=80)
    assert session.data.steps[-1].tool == "animate"
    assert session.data.steps[-1].params["delay"] == 80
    assert result["artifacts"][0]["frames"] == 3


@pytest.mark.parametrize("selection,options", [(["0", "1"], {}), (["0"], {"crop": [0, 0, 20, 20]}),
                                                (["0", "1"], {"animate": True})])
def test_media_storage_failure_is_atomic_for_images_history_and_branch(tmp_path, monkeypatch, selection, options):
    from badshop.session import artifacts
    source = tmp_path / "reaction.gif"
    gif(source)
    media = MediaSources(tmp_path / "cache")
    preview = media.preview(str(source), "video", count=3)
    events, changes = [], []
    session = Session.new(emit=lambda *args: events.append(args), on_change=lambda: changes.append(True))
    branches.create(session, "Keep this branch")
    before, notes = session.data.model_dump(), list(session.changes)
    timeline, document = session.data.steps, session.data
    events.clear()
    changes.clear()
    allowed = ["0", "1"] if options.get("animate") else ["0"]
    limit = sum((media.root / preview["id"] / f"{id}.png").stat().st_size for id in allowed)
    monkeypatch.setattr(artifacts, "MAX_STORED_BYTES", limit)
    with pytest.raises(EngineError, match="storage limit"):
        media.import_selected(session, preview["id"], selection, **options)
    assert session.data.model_dump() == before and session.changes == notes
    assert session.data is document and session.data.steps is timeline
    assert session.artifacts.ids() == [] and events == [] and changes == []


def test_changed_cached_frame_is_rejected(tmp_path):
    source = tmp_path / "scan.png"
    Image.new("RGB", (30, 30), "red").save(source)
    media = MediaSources(tmp_path / "cache")
    preview = media.preview(str(source), "document")
    (media.root / preview["id"] / "0.png").write_bytes(b"changed")
    with pytest.raises(EngineError, match="changed"):
        media.import_selected(Session.new(), preview["id"], ["0"])


def test_malformed_pdf_is_actionable_and_leaves_no_preview(tmp_path):
    pdf = tmp_path / "page.pdf"
    pdf.write_bytes(b"%PDF-1.4\n")
    with pytest.raises(EngineError, match="PDF could not be opened"):
        MediaSources(tmp_path / "cache").preview(str(pdf), "document")
    assert not (tmp_path / "cache").exists()


def test_real_pdf_page_and_region(tmp_path, monkeypatch):
    path = tmp_path / "pages.pdf"
    Image.new("RGB", (80, 60), "red").save(path, "PDF", save_all=True,
            append_images=[Image.new("RGB", (80, 60), "blue")])
    media = MediaSources(tmp_path / "cache")
    monkeypatch.setattr(shutil, "which", lambda _: None)
    preview = media.preview(str(path), "document", page=2)
    assert preview["candidates"][0]["page"] == 2
    assert (preview["width"], preview["height"]) == (1000, 750)
    with pytest.raises(EngineError, match="2 pages"):
        media.preview(str(path), "document", page=3)
    path.unlink()
    session = Session.new()
    result = media.import_selected(session, preview["id"], ["0"], crop=(10, 10, 30, 30))
    assert result["artifacts"][0]["width"] == 20
    output = result["artifacts"][0]["id"]
    red, green, blue = session.artifacts.image(output).getpixel((10, 10))[:3]
    assert red < 10 and green < 10 and blue > 240  # Pillow's PDF fixture embeds JPEG pixels.
    saved = tmp_path / "page.badshop"
    project.save(session, saved)
    restored = project.open_project(saved)
    assert restored.artifacts.data(output) == session.artifacts.data(output)


def test_real_video_frames(tmp_path, monkeypatch):
    from pathlib import Path
    import cv2
    import numpy as np
    source = tmp_path / "clip.mp4"
    writer = cv2.VideoWriter(str(source), cv2.VideoWriter_fourcc(*"mp4v"), 3.0, (80, 60))
    if writer.isOpened():
        try:
            for bgr in ((0, 0, 255), (0, 255, 0), (255, 0, 0)):
                writer.write(np.full((60, 80, 3), bgr, dtype=np.uint8))
        finally:
            writer.release()
    else:
        writer.release()
        shutil.copyfile(Path(__file__).resolve().parent / "fixtures/clip_sample.mp4", source)
    monkeypatch.setattr(shutil, "which", lambda _: None)
    media = MediaSources(tmp_path / "cache")
    preview = media.preview(str(source), "video", count=3)
    assert len(preview["candidates"]) == 3
    assert [c["time_s"] for c in preview["candidates"]] == [0, .3333, .6667]
    with pytest.raises(EngineError, match="no video"):
        media.preview(str(source), "video", start=2)
    source.unlink()
    session = Session.new()
    result = media.import_selected(session, preview["id"], ["2"])
    output = result["artifacts"][0]["id"]
    red, green, blue = session.artifacts.image(output).getpixel((10, 10))[:3]
    assert red < 10 and green < 10 and blue > 240
    saved = tmp_path / "clip.badshop"
    project.save(session, saved)
    assert project.open_project(saved).artifacts.data(output) == session.artifacts.data(output)


@pytest.mark.parametrize("content", [b"not a video", b"#EXTM3U\nhttp://127.0.0.1/private.ts\n"])
def test_invalid_video_and_network_playlist_leave_no_cache(tmp_path, content):
    source = tmp_path / "clip.mp4"
    source.write_bytes(content)
    with pytest.raises(EngineError, match="could not be decoded"):
        MediaSources(tmp_path / "cache").preview(str(source), "video")
    assert not (tmp_path / "cache").exists()


def test_collection_index_dedup_search_and_roundtrip(tmp_path):
    photos = tmp_path / "photos"
    photos.mkdir()
    Image.new("RGB", (40, 30), "red").save(photos / "dog.png")
    shutil.copyfile(photos / "dog.png", photos / "same.png")
    Image.new("RGB", (40, 30), "blue").save(photos / ".private.png")
    collections = LocalCollections(tmp_path / "index")
    summary = collections.index(str(photos))
    assert summary["count"] == 2 and summary["duplicates"] == 1
    entry = collections.search(summary["id"], "dog")[0]
    assert "relative" not in entry
    collections.update(summary["id"], entry["id"], ["disappointed", "dog"], "Facing left in an office")
    fresh = LocalCollections(tmp_path / "index")
    assert fresh.search(summary["id"], "disappointed office")[0]["id"] == entry["id"]
    session = Session.new()
    result = fresh.restore(session, summary["id"], entry["id"])
    assert result["working"]["source"]["kind"] == "local-collection"
    assert "disappointed" in session.data.transcript[-1]["content"]
    assert str(photos) not in session.data.transcript[-1]["content"]
    fresh.index(str(photos))
    assert fresh.search(summary["id"], "office")


def test_collection_no_symlink_escape_and_changed_file_rejected(tmp_path, symlinks):
    photos = tmp_path / "photos"
    photos.mkdir()
    outside = tmp_path / "private.png"
    Image.new("RGB", (40, 30), "red").save(outside)
    (photos / "link.png").symlink_to(outside)
    (photos / "outside").symlink_to(tmp_path, target_is_directory=True)
    Image.new("RGB", (40, 30), "blue").save(photos / "dog.png")
    collections = LocalCollections(tmp_path / "index")
    summary = collections.index(str(photos))
    assert summary["count"] == 1
    entry = collections.search(summary["id"])[0]
    Image.new("RGB", (40, 30), "green").save(photos / "dog.png")
    with pytest.raises(EngineError, match="changed"):
        collections.restore(Session.new(), summary["id"], entry["id"])
    collections.index(str(photos))
    (photos / "dog.png").unlink()
    (photos / "dog.png").symlink_to(outside)
    with pytest.raises(EngineError, match="link"):
        collections.restore(Session.new(), summary["id"], entry["id"])


def test_collection_changed_file_rejected_without_symlinks(tmp_path):
    photos = tmp_path / "photos"
    photos.mkdir()
    Image.new("RGB", (40, 30), "blue").save(photos / "dog.png")
    collections = LocalCollections(tmp_path / "index")
    summary = collections.index(str(photos))
    entry = collections.search(summary["id"])[0]
    Image.new("RGB", (40, 30), "green").save(photos / "dog.png")
    with pytest.raises(EngineError, match="changed"):
        collections.restore(Session.new(), summary["id"], entry["id"])


def test_user_only_media_rpc(env):
    async def scenario(app):
        if "media.preview" not in app.dispatcher.names():
            register(app)
        client = Client(app, "agent:test")
        with pytest.raises(Failed) as failure:
            await client.call("media.preview", path="/private/clip.mp4", kind="video")
        assert failure.value.code == FORBIDDEN
        for method in ("media.status", "media.cancel"):
            with pytest.raises(Failed) as failure:
                await client.call(method)
            assert failure.value.code == FORBIDDEN
        user = Client(app, "user")
        readiness = await user.call("media.status")
        assert readiness == {"video": True, "pdf": True}
        assert await user.call("media.cancel") == {"cancelled": False}
    run(scenario)


def test_uploaded_media_uses_existing_worker_and_cleans_staging_files(env, tmp_path, monkeypatch):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    source = tmp_path / "page.pdf"
    Image.new("RGB", (80, 60), "blue").save(source, format="PDF")
    data = base64.b64encode(source.read_bytes()).decode()

    async def scenario(app):
        user = Client(app, "user")
        before = app.session.data.model_dump()
        for params in ({}, {"path": str(source), "data": data}, {"data": "not base64!"}):
            with pytest.raises(Failed):
                await user.call("media.preview", kind="document", **params)
        preview = await user.call("media.preview", kind="document", data=data, name="../page.pdf")
        assert preview["source_name"] == "page.pdf"
        assert app.session.data.model_dump() == before  # preview is not an import
        assert not list(scratch.iterdir())
        imported = await user.call("media.import", preview_id=preview["id"], candidate_ids=["0"])
        assert imported["artifacts"][0]["width"] == 1000
        with pytest.raises(Failed):
            await user.call("media.preview", kind="document", data=base64.b64encode(b"invalid").decode(), name="bad.pdf")
        assert set(scratch.iterdir()) == {app.session.artifacts._blobs.root}
        from badshop.session.scratch import MARKER
        assert set(app.session.artifacts._blobs.root.iterdir()) == (
            set(app.session.artifacts._data.values()) | {app.session.artifacts._blobs.root / MARKER})
        assert len(app.session.visible_artifact_ids()) > 0
    run(scenario)
    assert not list(scratch.iterdir())  # closing the core releases its remaining session blobs


def test_reindex_drops_descriptions_when_pixels_change(tmp_path):
    photos = tmp_path / "photos"
    photos.mkdir()
    path = photos / "dog.png"
    Image.new("RGB", (40, 30), "red").save(path)
    collection = LocalCollections(tmp_path / "index")
    summary = collection.index(str(photos))
    entry = collection.search(summary["id"])[0]
    collection.update(summary["id"], entry["id"], ["dog"], "Dog facing left")
    Image.new("RGB", (40, 30), "blue").save(path)
    collection.index(str(photos))
    changed = collection.search(summary["id"])[0]
    assert changed["tags"] == [] and changed["description"] == ""


def test_full_resolution_noisy_scan_can_import_its_own_preview(tmp_path):
    import numpy as np
    source = tmp_path / "scan.png"
    Image.fromarray(np.random.default_rng(123).integers(0, 256, (1000, 1000, 3), dtype=np.uint8)).save(source)
    media = MediaSources(tmp_path / "cache")
    preview = media.preview(str(source), "document")
    assert (media.root / preview["id"] / "preview.json").stat().st_size < 10000
    assert media.import_selected(Session.new(), preview["id"], ["0"])["artifacts"]


def test_media_and_collection_import_refuse_pending_agent_turn(env):
    async def scenario(app):
        if "media.import" not in app.dispatcher.names():
            register(app)
        client = Client(app)
        app._starting = True
        for method, params in (("media.import", {"preview_id": "a" * 32, "candidate_ids": ["0"]}),
                               ("collections.import", {"collection_id": "a" * 32, "id": "b" * 32})):
            with pytest.raises(Failed, match="still working"):
                await client.call(method, **params)
        assert not app.session.data.transcript
        app._starting = False
    run(scenario)
