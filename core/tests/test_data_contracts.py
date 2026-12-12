"""Protected boundary cases for the RPC dispatcher and ZIP preflight."""

import asyncio
from io import BytesIO
import json
from pathlib import Path
from random import Random
import zipfile

import pytest

from badshop.archives import check_directory
from badshop.server.rpc import Dispatcher
from badshop.session.artifacts import ArtifactStore
from badshop.session.models import SessionData, Step
from badshop.session.session import Session


FIXTURE = Path(__file__).parent / "fixtures" / "rpc_archive_contracts.json"
CONTRACTS = json.loads(FIXTURE.read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", CONTRACTS["rpc"], ids=lambda row: row["name"])
def test_rpc_dispatcher_data_contracts(case):
    dispatcher = Dispatcher()
    calls = []

    @dispatcher.method("probe", actors=case["actors"])
    async def probe(actor):
        calls.append(actor)
        return actor

    request = {"jsonrpc": "2.0", "id": 1, "method": "probe", **case.get("fields", {})}
    raw = json.dumps([request] if case.get("batch") else request)
    reply = json.loads(asyncio.run(dispatcher.handle(raw, case["actor"])))
    if case["error"] is None:
        assert calls == [case["actor"]]
        assert reply == {"jsonrpc": "2.0", "id": 1, "result": case["actor"]}
    else:
        assert not calls, "rejected request reached the handler"
        assert reply["id"] == (None if case.get("batch") else 1)
        assert reply["error"]["code"] == case["error"]
        assert "result" not in reply


def build_archive(count):
    stream = BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for index in range(count):
            archive.writestr(f"entry-{index}", b"x")
        directory_start = stream.tell()
    # Stored entries, no comment or ZIP64. The fixed end record follows the directory.
    size = stream.tell()
    return stream, dict(archive_bytes=size, directory_bytes=size - directory_start - zipfile.sizeEndCentDir,
                        members=count)


@pytest.mark.parametrize("case", CONTRACTS["archive"], ids=lambda row: row["name"])
def test_archive_preflight_data_contracts(case):
    stream, limits = build_archive(2)
    if case["exceeded"] is None:
        check_directory(stream, **limits)
        assert stream.tell() == 0
    else:
        limits[case["exceeded"]] -= 1
        with pytest.raises(ValueError):
            check_directory(stream, **limits)


def test_seeded_volume_archive_and_timeline_linear_budget(tmp_path):
    class CountingBytesIO(BytesIO):
        def __init__(self, initial_bytes: bytes):
            super().__init__(initial_bytes)
            self.bytes_read = 0

        def read(self, size: int | None = -1) -> bytes:
            chunk = super().read(size)
            self.bytes_read += len(chunk)
            return chunk

    rng = Random(42)
    raw_stream, limits = build_archive(1200)
    payload = raw_stream.getvalue()
    assert len(payload) > 100_000
    counted = CountingBytesIO(payload)
    check_directory(counted, **limits)
    # O(1) end-of-central-directory preflight must not scan O(N) archive bytes.
    assert counted.bytes_read <= 70_000
    assert counted.tell() == 0

    steps = [
        Step(id=f"s{i}", index=i, invocation_id=f"{i:032x}", tool="deepfry",
             params={"seed": rng.randrange(2**31)}, actor="user", status="done")
        for i in range(1, 251)
    ]
    data = SessionData(id="scale", name="Scale", created_at=0, steps=steps)
    serialized = data.model_dump_json(by_alias=True)
    assert len(serialized) < 160_000
    restored = SessionData.model_validate_json(serialized)
    assert restored.steps == steps
    session = Session(restored, ArtifactStore(), output_dir=tmp_path)
    try:
        comparisons = 0
        original_steps = session.data.steps

        class CountingSteps(list):
            def __iter__(self):
                nonlocal comparisons
                for item in super().__iter__():
                    comparisons += 1
                    yield item

        session.data.steps = CountingSteps(original_steps)
        for step in (steps[0], steps[124], steps[-1]):
            assert session.step(step.id) == step
        # Three single-pass scans of 250 steps: at most 1 + 125 + 250 = 376 step visits (never O(N^2)).
        assert comparisons == 376
    finally:
        session.artifacts.close()
