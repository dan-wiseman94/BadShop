"""End-to-end core regressions for the BadShop decision review remediation."""

import asyncio
import base64
import hashlib
import io
import json
import threading
import uuid
import zipfile

from PIL import Image

from badshop.agent.local_strategy import should_route_laser_eyes
from badshop.engine import manifest
from badshop.engine.discovery import is_public_domain_license
from badshop.server.app import CoreApp
from badshop.server.settings import Settings
from badshop.session import project, recipes, recovery, remix
from badshop.session.models import Source, Step
from badshop.session.session import Session
from test_server_app import Client, in_process, run, script
from test_server_app import env as env


def _png_bytes(color: str | tuple[int, int, int, int] | tuple[int, int, int], size=(24, 18), mode="RGB") -> bytes:
    buf = io.BytesIO()
    Image.new(mode, size, color).save(buf, "PNG")
    return buf.getvalue()


def test_failed_open_on_second_launch_preserves_prior_recovery_for_third_launch(env, tmp_path):
    damaged = tmp_path / "damaged.badshop"
    damaged.write_bytes(b"not a valid zip")

    async def flow():
        # Launch 1: create real autosaved work.
        app1 = CoreApp(Settings(), executor_factory=in_process)
        try:
            c1 = Client(app1)
            raw = base64.b64encode(_png_bytes("blue")).decode("ascii")
            imported_res = await c1.call("artifacts.import", data=raw, name="blue.png")
            aid = imported_res["working"]["id"]
            step = await c1.call("tools.run", tool="filter", params={"image": aid, "names": ["invert"]})
            output_id = step["outputs"][0]
            expected_bytes = app1.session.artifacts.data(output_id)
        finally:
            await app1.close()

        # Launch 2: first command is a failing session.open; user exits without restoring.
        app2 = CoreApp(Settings(), executor_factory=in_process)
        try:
            c2 = Client(app2)
            assert (await c2.call("session.get"))["restorable"]
            op_id = uuid.uuid4().hex
            frame = json.dumps({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "session.open",
                "params": {"path": str(damaged)},
                "operation_id": op_id,
            })
            reply = json.loads(await app2.dispatcher.handle(frame, "user"))
            assert "error" in reply
        finally:
            await app2.close()

        # Launch 3: prior recovery is still offered and restores the original step and exact bytes.
        app3 = CoreApp(Settings(), executor_factory=in_process)
        try:
            c3 = Client(app3)
            snap = await c3.call("session.get")
            assert snap["restorable"]
            restored = await c3.call("session.restore")
            assert len(restored["steps"]) == 1
            assert output_id in restored["artifacts"]
            assert app3.session.artifacts.data(output_id) == expected_bytes
        finally:
            await app3.close()

    asyncio.run(flow())


def test_operation_receipt_survives_session_restore_and_deduplicates(env):
    async def flow():
        export_op = uuid.uuid4().hex
        app1 = CoreApp(Settings(), executor_factory=in_process)
        try:
            c1 = Client(app1)
            raw = base64.b64encode(_png_bytes("green")).decode("ascii")
            aid = (await c1.call("artifacts.import", data=raw, name="green.png"))["working"]["id"]
            export_frame = json.dumps({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "export",
                "params": {"artifact_id": aid, "name": "receipt-check"},
                "context": app1._document_context(),
                "operation_id": export_op,
            })
            first_export = json.loads(await app1.dispatcher.handle(export_frame, "user"))
            assert "result" in first_export
            exported_path = first_export["result"]["path"]
        finally:
            await app1.close()

        app2 = CoreApp(Settings(), executor_factory=in_process)
        try:
            c2 = Client(app2)
            before = await c2.call("operations.get", operation_id=export_op)
            assert before["status"] == "committed"
            await c2.call("session.restore")
            after = await c2.call("operations.get", operation_id=export_op)
            assert after["status"] == "committed"
            assert after["result"]["path"] == exported_path
            # Re-submitting the same operation_id returns the cached receipt without writing a second file.
            retry_frame = json.dumps({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "export",
                "params": {"artifact_id": aid, "name": "receipt-check"},
                "context": app2._document_context(),
                "operation_id": export_op,
            })
            retried = json.loads(await app2.dispatcher.handle(retry_frame, "user"))
            assert retried["result"]["path"] == exported_path
        finally:
            await app2.close()

    asyncio.run(flow())


def test_concurrent_session_get_only_observes_committed_edit(env, monkeypatch):
    async def body(app):
        client = Client(app)
        raw = base64.b64encode(_png_bytes("red")).decode("ascii")
        aid = (await client.call("artifacts.import", data=raw, name="red.png"))["working"]["id"]
        entered, release = threading.Event(), threading.Event()
        original = project.autosave

        def controlled(session, **kw):
            if session.data.steps and session.data.steps[-1].status == "done":
                entered.set()
                assert release.wait(10)
            return original(session, **kw)

        monkeypatch.setattr(project, "autosave", controlled)
        task = asyncio.create_task(client.call("tools.run", tool="filter", params={"image": aid, "names": ["invert"]}))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            during = await client.call("session.get")
            assert all(s["status"] != "done" for s in during["steps"])
            on_disk = await asyncio.to_thread(recovery.load, project.autosave_path())
            try:
                assert on_disk.data.steps[0].status == "error"
            finally:
                on_disk.artifacts.close()
        finally:
            release.set()
            await task
        after = await client.call("session.get")
        assert after["steps"][0]["status"] == "done" and len(after["steps"][0]["outputs"]) == 1

    run(body)


def test_undone_import_pruned_from_saved_archive_and_clean_copy_strips_branches(env, tmp_path):
    async def body(app):
        client = Client(app)
        red_bytes = _png_bytes((250, 10, 20), size=(29, 17))
        yellow_bytes = _png_bytes((240, 230, 15), size=(31, 19))
        red = (await client.call("artifacts.import", data=base64.b64encode(red_bytes).decode("ascii"), name="red.png"))["working"]["id"]
        snap1 = await client.call("session.get")
        await client.call("history.undo", expected_revision=snap1["document_revision"])
        yellow = (await client.call("artifacts.import", data=base64.b64encode(yellow_bytes).decode("ascii"), name="yellow.png"))["working"]["id"]

        saved_path = tmp_path / "after-undo.badshop"
        await client.call("session.save_as", path=str(saved_path))
        with zipfile.ZipFile(saved_path) as zf:
            session_meta = json.loads(zf.read("session.json"))
            assert red not in session_meta["artifacts"]
            assert yellow in session_meta["artifacts"]
            member_digests = {hashlib.sha256(zf.read(name)).hexdigest() for name in zf.namelist() if name.startswith("artifacts/")}
            assert hashlib.sha256(red_bytes).hexdigest() not in member_digests
            assert hashlib.sha256(yellow_bytes).hexdigest() in member_digests

        # Create another branch with blue, switch back, and verify clean_copy strips inactive branches & hidden images.
        snap2 = await client.call("session.get")
        await client.call("branches.create", name="Secret branch", expected_revision=snap2["document_revision"])
        blue_bytes = _png_bytes((10, 40, 240), size=(23, 21))
        blue = (await client.call("artifacts.import", data=base64.b64encode(blue_bytes).decode("ascii"), name="blue.png"))["working"]["id"]
        listing = await client.call("branches.list")
        original_branch = next(b["id"] for b in listing["branches"] if b["name"] == "Original")
        await client.call("branches.switch", id=original_branch)
        snap3 = await client.call("session.get")
        assert snap3["retained_hidden_artifacts"] >= 1

        clean_path = tmp_path / "clean.badshop"
        await client.call("session.save_as", path=str(clean_path), clean_copy=True)
        with zipfile.ZipFile(clean_path) as zf:
            clean_meta = json.loads(zf.read("session.json"))
            assert blue not in clean_meta["artifacts"]
            assert clean_meta["branches"] == {}
            assert yellow in clean_meta["artifacts"]

        # Binary session.download and session.upload round-trip
        dl_frame = json.dumps({
            "jsonrpc": "2.0",
            "id": 77,
            "method": "session.download",
            "params": {"clean_copy": True},
            "response_encoding": "binary-artifact-v1",
        })
        binary_reply = await app.dispatcher.handle(dl_frame, "user")
        assert isinstance(binary_reply, bytes) and binary_reply.startswith(b"BSM1")
        header_len = int.from_bytes(binary_reply[4:8], "big")
        archive_bytes = binary_reply[8 + header_len:]
        uploaded = await client.call(
            "session.upload",
            data=base64.b64encode(archive_bytes).decode("ascii"),
            name="roundtrip.badshop",
            discard_unsaved=True,
        )
        assert yellow in uploaded["artifacts"] and blue not in uploaded["artifacts"]

    run(body)


def test_attachments_only_context_mode_excludes_unattached_project_images(env):
    captured_requests: list[dict] = []

    async def body(app):
        client = Client(app)
        red_bytes = _png_bytes((220, 0, 0), size=(50, 32))
        await client.call("artifacts.import", data=base64.b64encode(red_bytes).decode("ascii"), name="private.png")
        snap_default = await client.call("session.get")
        assert len(snap_default["context_preview_ids"]) == 1

        snap_strict = await client.call("session.set_context_mode", mode="attachments_only")
        assert snap_strict["model_context_mode"] == "attachments_only"
        assert snap_strict["context_preview_ids"] == []

        await client.call("settings.set", values={"fake_provider_script": script(env, [{"text": "Hello back."}])})
        provider = app._get_provider()
        orig_complete = provider.complete

        async def spy_complete(messages, tools, on_delta):
            captured_requests.append(messages)
            return await orig_complete(messages, tools, on_delta)

        provider.complete = spy_complete
        await client.call("session.set_approval_mode", mode="ask_all")
        await client.call("chat.send", text="Hello", attachments=[])
        assert (await client.event("turn.finished"))["reason"] == "done"
        assert len(captured_requests) == 1
        serialized = json.dumps(captured_requests[0])
        assert "image_url" not in serialized
        assert "Hello" in serialized
        assert snap_default["context_preview_ids"][0][:8] not in serialized
        assert "Since your last turn" not in serialized
        assert any(m.role == "system_note" for m in app.session.data.messages)

    run(body)


def test_attachments_only_keeps_approval_pending_for_unattached_substitution(env):
    import pytest
    from test_server_app import Failed

    async def body(app):
        client = Client(app)
        first = app.session.import_image(_png_bytes("red"), "supplied.png")
        other = app.session.import_image(_png_bytes("blue"), "unattached.png")
        await client.call("session.set_context_mode", mode="attachments_only")
        await client.call("chat.send", text="Show this", attachments=[first.id])
        step = (await client.event("approval.needed"))["step"]
        with pytest.raises(Failed, match="not attached"):
            await client.call("approval.respond", step_id=step["id"], decision="edit", params={"image": other.id})
        assert (await client.call("session.get"))["pending_approvals"] == [step["id"]]
        await client.call("approval.respond", step_id=step["id"], decision="reject")
        await client.event("turn.finished")
        assert app.session.step(step["id"]).outputs == []

    run(body, Settings(approval_mode="ask_all", fake_provider_script=script(env, [
        {"tool_calls": [{"name": "view", "arguments": {"image": "$latest_image"}}]}, {"text": "OK"},
    ])))


def test_attachments_only_retry_and_followup_rebuild_visual_context(env):
    async def body(app):
        client = Client(app)
        await client.call("settings.set", values={"fake_provider_script": script(env, [
            {"text": "earlier project answer"}, {"error": "offline"}, {"text": "retry ok"}, {"text": "ok"},
        ])})
        provider = app._get_provider()
        await client.call("chat.send", text="earlier project brief")
        await client.event("turn.finished")
        client.events.clear()
        await client.call("session.set_context_mode", mode="attachments_only")
        image = app.session.import_image(_png_bytes((15, 30, 70)), "selected.png")
        await client.call("chat.send", text="Use my selection", attachments=[image.id])
        assert (await client.event("turn.finished"))["reason"] == "provider_error"
        other = app.session.import_image(_png_bytes((55, 77, 100)), "not-selected.png")
        app.session.record_source_note("Local collection", {"file": "unattached-metadata.png"}, [other.id])
        client.events.clear()
        await client.call("chat.retry")
        assert (await client.event("turn.finished"))["reason"] == "done"
        retry = json.dumps(provider.received[-1])
        assert "Use my selection" in retry and "image_url" in retry and image.id[:8] in retry
        assert "unattached-metadata.png" not in retry
        assert other.id[:8] not in retry and "earlier project" not in retry
        client.events.clear()
        await client.call("chat.send", text="New brief", attachments=[])
        await client.event("turn.finished")
        followup = json.dumps(provider.received[-1])
        assert "New brief" in followup and "image_url" not in followup and image.id[:8] not in followup

    run(body)


def test_bundled_font_works_in_remix_and_legacy_paste_preserves_soft_alpha(tmp_path):
    session = Session.new(output_dir=tmp_path)
    src = session.import_image(_png_bytes((30, 60, 90), size=(120, 90)), "portrait.png")
    step = session.run_tool("text", {
        "image": src.id,
        "text": "KEEP THIS",
        "font": "bundled",
        "preserve_case": True,
        "preserve_line_breaks": True,
        "fit_exact": True,
    }, "user")
    assert step.status == "done"
    summary = remix.inspect(session, step.outputs[0])
    assert summary["step_count"] == 1
    exported = remix.export(session, step.outputs[0])
    reopened = project.open_project(exported, output_dir=tmp_path)
    assert reopened.data.steps[0].params["font"] == "bundled"

    # Legacy paste step saved without `hard_alpha` keeps `hard_alpha=False` on restore.
    legacy = Session.new(output_dir=tmp_path)
    base = legacy.import_image(_png_bytes((0, 0, 255), size=(10, 10)), "base.png")
    piece = legacy.artifacts.add(_png_bytes((255, 0, 0, 128), size=(4, 4), mode="RGBA"), "soft.png")
    out = legacy.artifacts.add(_png_bytes((128, 0, 127), size=(10, 10)), "legacy-out.png", produced_by="s1")
    legacy.data.steps.append(Step(
        id="s1", index=1, tool="paste", actor="user", status="done",
        params={"base": base.id, "piece": piece.id, "at": [0, 0], "width": 4},
        outputs=[out.id], output_ports={"result": out.id},
    ))
    legacy_file = project.save(legacy, tmp_path / "legacy-paste.badshop")
    restored_legacy = project.open_project(legacy_file, output_dir=tmp_path)
    assert restored_legacy.data.steps[0].params["hard_alpha"] is False


def test_shared_credits_omit_malformed_links_without_losing_the_record(tmp_path):
    session = Session.new(output_dir=tmp_path)
    item = session.import_image(_png_bytes("red"), "sample", Source(
        kind="url", creator="Artist", url="https://example.org:invalid/path?token=private",
        page="https://[bad-host/?token=private",
    ))
    row = recipes.credits(session, item.id)["sources"][0]
    assert row["url"] is None and row["page"] is None and row["creator"] == "Artist"


def test_layout_reports_headline_truncation_and_discovery_credits_assets_contracts(tmp_path, monkeypatch):
    # Layout text-fit truncation diagnostics
    session = Session.new(output_dir=tmp_path)
    src = session.import_image(_png_bytes((100, 120, 140), size=(80, 80)), "icon.png")
    long_yes = "W" * 290 + "YES"
    step = session.run_tool("layout", {
        "template": "desktop-error",
        "images": [src.id],
        "title": long_yes,
        "captions": ["Short punchline"],
    }, "user")
    assert step.status == "done"
    assert "Headline" in step.data["truncated_fields"]
    assert step.data["text_fit"]["title"]["status"] == "truncated"
    assert step.data["text_fit"]["title"]["omitted_chars"] > 0
    assert "truncated text in Headline" in step.result_text

    # Public-domain license negation
    assert is_public_domain_license("Not public domain") is False
    assert is_public_domain_license("CC BY 4.0") is False
    assert is_public_domain_license("All rights reserved") is False
    assert is_public_domain_license("CC0 1.0 Universal") is True
    assert is_public_domain_license("Public Domain Mark 1.0") is True
    assert is_public_domain_license("No known copyright restrictions") is True

    # Credits URL query sanitization
    credited = session.import_image(
        _png_bytes((20, 30, 40)),
        "sourced.png",
        Source(
            kind="url",
            url="https://cdn.example.com/photo.png?token=secret123&X-Amz-Signature=deadbeef&id=42",
            page="https://example.com/item?utm_source=feed&fbclid=abc&page=7#frag",
            title="Museum piece",
            license="CC0",
        ),
    )
    info = recipes.credits(session, credited.id)
    assert info["sources"][0]["url"] == "https://cdn.example.com/photo.png?id=42"
    assert info["sources"][0]["page"] == "https://example.com/item?page=7"

    # Local strategy caption vs laser-eyes routing
    assert should_route_laser_eyes("Put laser eyes on the person on the left") is True
    assert should_route_laser_eyes("Add a caption saying NO LASER EYES") is False
    assert should_route_laser_eyes('Write "laser eyes" at the top') is False
    assert should_route_laser_eyes("Make this photo without laser eyes") is False

    # Same-size corrupted asset reports present=True, verified=False
    monkeypatch.setenv("BADSHOP_DATA_DIR", str(tmp_path / "assets-data"))
    monkeypatch.setattr(manifest, "_VERIFIED_CACHE", {})
    anton = manifest.get_asset("fonts/Anton-Regular.ttf")
    anton_path = manifest.asset_path(anton)
    anton_path.parent.mkdir(parents=True, exist_ok=True)
    anton_path.write_bytes(b"\x00" * anton.size)
    row = next(item for item in manifest.status() if item["name"] == anton.name)
    assert row["present"] is True and row["verified"] is False


def test_turn_tracks_cumulative_requests_and_enforces_request_budget(env):
    async def body(app):
        client = Client(app)
        turns = [
            {"tool_calls": [{"name": "canvas", "arguments": {"width": 12, "height": 12, "background": "red"}}],
             "input_tokens": 120, "output_tokens": 30},
            {"text": "All done.", "input_tokens": 180, "output_tokens": 20},
        ]
        await client.call("settings.set", values={"fake_provider_script": script(env, turns), "approval_mode": "auto"})
        await client.call("session.set_approval_mode", mode="auto")
        await client.call("chat.send", text="Make a tiny canvas")
        done = await client.event("turn.finished")
        assert done["reason"] == "done"
        snap = await client.call("session.get")
        assert snap["context"]["event_seq"] >= 1
        usage = snap["provider_usage"]
        assert usage["turn_requests"] == 2
        assert usage["turn_input_tokens"] == 300
        assert usage["turn_output_tokens"] == 50
        assert usage["turn_request_bytes"] >= usage["request_bytes"]


    run(body)


def test_browser_download_is_not_a_durable_save(env):
    async def body(app):
        client = Client(app)
        await client.call("artifacts.import", data=base64.b64encode(_png_bytes("red")).decode("ascii"))
        snap = await client.call("session.get")
        assert snap["unsaved_changes"] is True
        clean_dl = await client.call("session.download", clean_copy=True)
        assert clean_dl["filename"].endswith("-clean.badshop")
        assert (await client.call("session.get"))["unsaved_changes"] is True
        full_dl = await client.call("session.download", clean_copy=False)
        assert full_dl["filename"].endswith(".badshop")
        assert (await client.call("session.get"))["unsaved_changes"] is True

    run(body)


def test_review_edge_cases_attachments_only_hex_zero_byte_recovery_deleted_clean_copy_and_remix_sanitization(tmp_path, env):
    import pytest
    from badshop.agent.context import build_messages
    from badshop.engine.errors import EngineError
    from badshop.session import remix

    # 1. attachments_only ignores bare hex substrings in prose and blocks unattached tool refs
    session = Session.new(output_dir=tmp_path)
    secret_img = session.import_image(_png_bytes((9, 8, 7)), "secret.png")
    session.data.model_context_mode = "attachments_only"
    session.add_message("user", [])
    session.data.transcript.append({"role": "user", "content": f"Do not inspect {secret_img.id[:8]} please"})
    built = build_messages(session)
    user_payload = json.dumps(built[-1], ensure_ascii=True)
    assert "data:image/png;base64," not in user_payload
    assert secret_img.id[:8] not in json.dumps(built[-1]["content"], ensure_ascii=True).split("Current project state")[-1]
    with pytest.raises(EngineError, match="not attached to the current turn"):
        session.propose("view", {"image": secret_img.id}, "agent:test", allowed_refs=set())

    # 2. Zero-byte or uninitialized version-0 session.sqlite never displaces previous.sqlite
    autosave_file = project.autosave_path()
    previous_file = autosave_file.with_name("previous.sqlite")
    saved_session = Session.new("Good Recovery", output_dir=tmp_path)
    saved_session.import_image(_png_bytes((1, 2, 3)), "keep.png")
    project.autosave(saved_session)
    claimed = project.claim_autosave()
    assert claimed == previous_file and previous_file.is_file()
    autosave_file.write_bytes(b"")
    assert project.claim_autosave() == previous_file
    assert not autosave_file.exists()

    # 3. clean_copy=True prunes deleted step outputs even without branches
    clean_test = Session.new("Prune Deleted", output_dir=tmp_path)
    src = clean_test.import_image(_png_bytes((40, 50, 60)), "base.png")
    s1 = clean_test.run_tool("canvas", {"width": 16, "height": 16, "background": "blue"}, "user")
    deleted_out = s1.outputs[0]
    deleted_blob = clean_test.artifacts.meta[deleted_out].blob_id
    clean_test.delete_last(s1.id)
    clean_archive = project.save(clean_test, tmp_path / "pruned-deleted.badshop", clean_copy=True)
    with zipfile.ZipFile(clean_archive) as zf:
        names = set(zf.namelist())
        saved_json = json.loads(zf.read("session.json"))
    assert deleted_out not in saved_json["artifacts"]
    assert f"artifacts/{deleted_blob}" not in names
    assert src.id in saved_json["artifacts"]

    # 4. Remix inspect and export sanitize Source query secrets, and legacy recipe paste preserves hard_alpha=False
    credited_session = Session.new("Remix Sanitize", output_dir=tmp_path)
    credited_img = credited_session.import_image(
        _png_bytes((70, 80, 90)),
        "museum.png",
        Source(
            kind="url",
            url="https://cdn.example.com/art.png?token=topsecret&id=9",
            page="https://example.com/art?utm_medium=social&view=full#top",
            title="Art",
            license="CC0",
        ),
    )
    t_step = credited_session.run_tool("text", {"image": credited_img.id, "text": "WOW", "font": "bundled"}, "user")
    inspected = remix.inspect(credited_session, t_step.outputs[0])
    assert inspected["sources"][0]["url"] == "https://cdn.example.com/art.png?id=9"
    assert inspected["sources"][0]["page"] == "https://example.com/art?view=full"
    exported_remix = remix.export(credited_session, t_step.outputs[0], include_credits=True, output_dir=tmp_path)
    reopened_remix = project.open_project(exported_remix, output_dir=tmp_path)
    remix_sources = [m.source for m in reopened_remix.artifacts.meta.values() if m.source]
    assert remix_sources[0].url == "https://cdn.example.com/art.png?id=9"
    assert remix_sources[0].page == "https://example.com/art?view=full"

    legacy_recipe_session = Session.new("Legacy Recipe", output_dir=tmp_path)
    legacy_recipe_session.data.recipes.append({
        "version": 2,
        "name": "old-paste",
        "inputs": {"base": {"kind": "image", "default": None}, "piece": {"kind": "image", "default": None}},
        "steps": [{"tool": "paste", "params": {"base": "$input:base", "piece": "$input:piece", "at": [0, 0], "width": 4}}],
    })
    saved_recipe_proj = project.save(legacy_recipe_session, tmp_path / "legacy-recipe.badshop")
    reopened_recipe_proj = project.open_project(saved_recipe_proj, output_dir=tmp_path)
    assert reopened_recipe_proj.data.recipes[0]["steps"][0]["params"]["hard_alpha"] is False
