"""User-picked local media previews. Extracted pixels are frozen before selection.

No local path becomes an agent tool argument. Preview caches contain rendered frames, source names,
and hashes, not the video/PDF itself. Importing records page/time/crop evidence in the project.
"""
import base64
import hashlib
import io
import json
import math
import shutil
import tempfile
import time
import uuid
from contextlib import closing, nullcontext
from pathlib import Path

from PIL import Image, ImageOps

from badshop.engine import assets
from badshop.engine.errors import EngineError
from badshop.engine.sources import contact_sheet
from badshop.session.artifacts import IMPORT_FORMATS as IMAGE_FORMATS
from badshop.session.models import Source

MAX_BYTES = 200 * 2**20
MAX_PIXELS = 32_000_000
PREVIEW_BUDGET_BYTES = 256 * 2**20
PREVIEW_TTL_SECONDS = 24 * 3600
VIDEO_FORMATS = "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,mpegts,mpeg,ogg,asf,flv"
VIDEO_SUFFIXES = frozenset({
    ".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".ts", ".mts",
    ".mpeg", ".mpg", ".ogv", ".ogg", ".wmv", ".asf", ".flv", ".3gp",
})


def picked_path(value: str, *, directory=False) -> Path:
    try:
        path = Path(value).expanduser()
        if not path.is_absolute() or not (path.is_dir() if directory else path.is_file()):
            raise ValueError()
        return path.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        raise EngineError("choose an existing absolute folder path" if directory else
                          "choose an existing absolute file path") from None


def source_bytes(path: Path) -> bytes:
    if path.stat().st_size > MAX_BYTES:
        raise EngineError("source file exceeds the 200 MB import limit")
    with path.open("rb") as file:
        data = file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise EngineError("source file exceeds the 200 MB import limit")
    return data


def png(image):
    output = io.BytesIO()
    image.save(output, "PNG")
    return output.getvalue()


def small_image(image):
    if image.width * image.height > MAX_PIXELS:
        raise EngineError("source image is too large; use a smaller scan")
    upright = ImageOps.exif_transpose(image).convert("RGBA")
    return ImageOps.contain(upright, (1000, 1000), Image.Resampling.NEAREST) if max(upright.size) > 1000 else upright


def data_url(image, size=250):
    thumb = ImageOps.contain(image, (size, size), Image.Resampling.NEAREST)
    return "data:image/png;base64," + base64.b64encode(png(thumb)).decode("ascii")


def _open_video_capture(frozen: Path):
    import os
    import sys
    os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = (
        f"protocol_whitelist;file|whitelist;{VIDEO_FORMATS}"
    )
    import cv2
    capture = cv2.VideoCapture(str(frozen), cv2.CAP_FFMPEG)
    if not capture.isOpened() and sys.platform == "darwin":
        # Intel macOS opencv-python-headless wheels omit bundled FFmpeg and decode via AVFoundation.
        capture.release()
        capture = cv2.VideoCapture(str(frozen), cv2.CAP_AVFOUNDATION)
    return cv2, capture


class MediaSources:
    def __init__(self, root=None):
        self.root = Path(root) if root else assets.data_dir() / "media-previews"

    def _folder(self, id):
        if len(id) != 32 or any(c not in "0123456789abcdef" for c in id):
            raise EngineError("invalid media preview id")
        return self.root / id

    def capture(self, *, _scratch=None):
        from badshop.session.capture import capture_image
        image = capture_image()
        if image is None:
            return None
        with image, (nullcontext(_scratch) if _scratch else tempfile.TemporaryDirectory(prefix="badshop-media-")) as scratch:
            if image.width * image.height > MAX_PIXELS:
                raise EngineError("captured desktop exceeds the 32 megapixel limit")
            path = Path(scratch) / "Screen capture.png"
            image.save(path, "PNG")
            return self._preview(str(path), "document", _scratch=scratch, _capture=True)

    def discard(self, id):
        folder = self._folder(id)
        if folder.is_dir() and not folder.is_symlink():
            shutil.rmtree(folder)

    def collect(self, *, keep=None):
        """Bound disposable previews by age, count and bytes; imported copies are independent."""
        if not self.root.exists():
            return
        folders = sorted((path for path in self.root.iterdir() if path.is_dir() and not path.is_symlink()
                          and len(path.name) == 32 and all(c in '0123456789abcdef' for c in path.name)),
                         key=lambda path: path.stat().st_mtime, reverse=True)
        used, retained = 0, 0
        for folder in sorted(folders, key=lambda path: path.name != keep):
            files = list(folder.iterdir())
            if any(path.is_symlink() or not path.is_file() for path in files):
                continue  # never follow an unexpected filesystem tree
            size = sum(path.stat().st_size for path in files)
            if folder.name == keep and size > PREVIEW_BUDGET_BYTES:
                self.discard(keep)
                raise EngineError('preview exceeds the temporary storage budget', hint='choose fewer pages or frames')
            expired = time.time() - folder.stat().st_mtime > PREVIEW_TTL_SECONDS
            if folder.name != keep and (expired or retained >= 16 or used + size > PREVIEW_BUDGET_BYTES):
                self.discard(folder.name)
            else:
                used += size
                retained += 1

    def preview(self, path: str, kind: str, start=0.0, end=None, count=8, page=1, *, _scratch=None):
        try:
            return self._preview(path, kind, start, end, count, page, _scratch=_scratch)
        except (OSError, ValueError, EOFError, Image.DecompressionBombError):
            raise EngineError("source could not be decoded", hint="choose a supported image, PDF, GIF or video") from None

    def _preview(self, path: str, kind: str, start=0.0, end=None, count=8, page=1, *, _scratch=None, _capture=False):
        if kind not in ("video", "document") or not 1 <= count <= 12 or not 1 <= page <= 100000:
            raise EngineError("invalid media preview options")
        if not math.isfinite(start) or start < 0 or (end is not None and (not math.isfinite(end) or end <= start)):
            raise EngineError("choose a nonnegative start and a later end time")
        chosen = picked_path(path)
        raw = source_bytes(chosen)
        original_hash = hashlib.sha256(raw).hexdigest()
        frames, warnings = [], []
        with (nullcontext(_scratch) if _scratch else tempfile.TemporaryDirectory(prefix="badshop-media-")) as temp:
            frozen = Path(temp) / ("source" + chosen.suffix.lower())
            frozen.write_bytes(raw)
            if kind == "document":
                if chosen.suffix.lower() == ".pdf":
                    # PDFium stays in the existing isolated, cancellable media worker.
                    import pypdfium2 as pdfium
                    try:
                        with pdfium.PdfDocument(raw) as document:
                            if page > len(document):
                                raise EngineError(f"this PDF has {len(document)} pages; choose an earlier page")
                            with closing(document[page - 1]) as selected_page:
                                width, height = selected_page.get_size()
                                if not all(math.isfinite(v) and v > 0 for v in (width, height)):
                                    raise EngineError("PDF page dimensions are invalid")
                                with closing(selected_page.render(scale=1000 / max(width, height),
                                        no_smoothtext=True, no_smoothimage=True, no_smoothpath=True,
                                        limit_image_cache=True)) as bitmap:
                                    image = bitmap.to_pil().convert("RGBA")
                                    frames = [(image, {"page": page, "label": f"Page {page}"})]
                    except pdfium.PdfiumError:
                        raise EngineError("PDF could not be opened or rendered",
                                          hint="choose an unencrypted, valid PDF") from None
                else:
                    with Image.open(io.BytesIO(raw), formats=IMAGE_FORMATS) as image:
                        image.seek(page - 1)
                        frames = [(small_image(image), {"page": page, "label": f"Page {page}"})]
            elif chosen.suffix.lower() == ".gif":
                with Image.open(io.BytesIO(raw), formats=("GIF",)) as image:
                    if image.width * image.height > MAX_PIXELS:
                        raise EngineError("GIF dimensions exceed the preview limit")
                    timings = []
                    elapsed = 0.0
                    for index in range(min(image.n_frames, 3000)):
                        image.seek(index)
                        timings.append(elapsed)
                        elapsed += max(10, image.info.get("duration", 100)) / 1000
                    stop = min(end if end is not None else elapsed, elapsed)
                    available = [i for i, t in enumerate(timings) if start <= t < stop]
                    if not available:
                        raise EngineError("no GIF frames in that time range")
                    indices = list(dict.fromkeys(available[min(len(available) - 1, i * len(available) // count)]
                                                 for i in range(count)))
                    for index in indices:
                        image.seek(index)
                        frames.append((small_image(image), {"time_s": round(timings[index], 4),
                                      "frame": index, "label": f"Frame {index + 1} · {timings[index]:.3f}s"}))
                    if image.n_frames > 3000:
                        warnings.append("Only the first 3000 GIF frames were considered.")
            else:
                if chosen.suffix.lower() not in VIDEO_SUFFIXES or raw.lstrip().upper().startswith(b"#EXTM3U"):
                    raise EngineError("video could not be decoded",
                                      hint="choose a supported local clip or an earlier time")
                cv2, capture = _open_video_capture(frozen)
                try:
                    if not capture.isOpened():
                        raise EngineError("video could not be decoded",
                                          hint="choose a supported local clip or an earlier time")
                    width = int(capture.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
                    height = int(capture.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
                    if width <= 0 or height <= 0:
                        raise EngineError("this file has no video stream")
                    if width * height > MAX_PIXELS:
                        raise EngineError("video dimensions exceed the preview limit")
                    fps = float(capture.get(cv2.CAP_PROP_FPS) or 0.0)
                    total_frames = float(capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0.0)
                    if not math.isfinite(fps) or fps <= 0:
                        fps = 25.0
                    if not math.isfinite(total_frames) or total_frames <= 0:
                        probed = 0
                        while probed < 900 and capture.grab():
                            probed += 1
                        total_frames = float(probed)
                        capture.release()
                        _, capture = _open_video_capture(frozen)
                    duration = total_frames / fps if math.isfinite(total_frames) and total_frames > 0 else 0.0
                    if not math.isfinite(duration) or duration <= start:
                        raise EngineError("no video at that start time")
                    stop = min(end if end is not None else start + 30, duration)
                    if stop - start > 120:
                        raise EngineError("preview at most 120 seconds at once")
                    deadline = time.monotonic() + 45
                    current_frame = 0
                    for index in range(count):
                        timestamp = start + (stop - start) * index / count
                        if time.monotonic() >= deadline:
                            raise EngineError("video preview timed out; choose a shorter clip")
                        target_frame = max(0, int(timestamp * fps + 1e-6))
                        if 0 <= target_frame - current_frame <= 90:
                            while current_frame < target_frame and capture.grab():
                                current_frame += 1
                            ok, bgr = capture.read()
                            current_frame = current_frame + 1 if ok and bgr is not None else -1000
                        else:
                            if not capture.set(cv2.CAP_PROP_POS_FRAMES, target_frame):
                                capture.set(cv2.CAP_PROP_POS_MSEC, timestamp * 1000.0)
                            ok, bgr = capture.read()
                            if not ok or bgr is None:
                                capture.set(cv2.CAP_PROP_POS_MSEC, timestamp * 1000.0)
                                ok, bgr = capture.read()
                            current_frame = target_frame + 1 if ok and bgr is not None else -1000
                        if not ok or bgr is None:
                            continue
                        if time.monotonic() >= deadline:
                            raise EngineError("video preview timed out; choose a shorter clip")
                        fh, fw = bgr.shape[:2]
                        if fw * fh > MAX_PIXELS:
                            raise EngineError("video dimensions exceed the preview limit")
                        frames.append((small_image(Image.fromarray(bgr[:, :, ::-1], "RGB")),
                                       {"time_s": round(timestamp, 4), "label": f"At {timestamp:.3f}s"}))
                finally:
                    capture.release()
                warnings.append("Video times are requested seek positions; the selected frame is frozen for replay.")
        if not frames:
            raise EngineError("no frames could be extracted")
        self.root.mkdir(parents=True, exist_ok=True)
        self.collect()
        id = uuid.uuid4().hex
        folder = self._folder(id)
        folder.mkdir()
        candidates, panels = [], []
        for index, (image, detail) in enumerate(frames):
            candidate_id = str(index)
            blob = png(image)
            (folder / f"{candidate_id}.png").write_bytes(blob)
            candidates.append({"id": candidate_id, **detail, "width": image.width, "height": image.height,
                               "sha256": hashlib.sha256(blob).hexdigest(), "thumbnail_data_url": data_url(image, 1000 if kind == "document" else 250)})
            panels.append((index + 1, image, detail["label"]))
        record = {"id": id, "source_name": chosen.name, "source_sha256": original_hash, "kind": kind,
                  "width": frames[0][0].width, "height": frames[0][0].height, "candidates": candidates,
                  "warnings": warnings, "sheet_data_url": data_url(contact_sheet(panels), 1000)}
        if _capture:
            record["capture"] = True
        stored = {k: v for k, v in record.items() if k != "sheet_data_url"}
        stored["candidates"] = [{k: v for k, v in item.items() if k != "thumbnail_data_url"}
                                for item in candidates]
        (folder / "preview.json").write_text(json.dumps(stored))
        self.collect(keep=id)
        return record

    def import_selected(self, session, preview_id, candidate_ids, crop=None, animate=False, delay=100):
        with session.atomic_import():
            return self._import_selected(session, preview_id, candidate_ids, crop, animate, delay)

    def _import_selected(self, session, preview_id, candidate_ids, crop=None, animate=False, delay=100):
        folder = self._folder(preview_id)
        try:
            if (folder / "preview.json").stat().st_size > 4 * 2**20:
                raise EngineError("preview metadata is too large")
            record = json.loads((folder / "preview.json").read_text())
        except (OSError, ValueError):
            raise EngineError("preview expired; open the source again") from None
        if not candidate_ids or len(candidate_ids) > 12 or len(set(candidate_ids)) != len(candidate_ids):
            raise EngineError("select between one and twelve distinct frames")
        if animate and len(candidate_ids) < 2:
            raise EngineError("select at least two frames for animation")
        if crop is not None and len(candidate_ids) != 1:
            raise EngineError("crop one frame or page at a time")
        if not 20 <= delay <= 10000:
            raise EngineError("animation delay must be between 20 and 10000 milliseconds")
        by_id = {c["id"]: c for c in record["candidates"]}
        prepared = []
        for id in candidate_ids:
            if not id.isdecimal() or len(id) > 2 or id not in by_id:
                raise EngineError("selected frame is not in this preview")
            item = by_id[id]
            blob = (folder / f"{id}.png").read_bytes()
            if hashlib.sha256(blob).hexdigest() != item["sha256"]:
                raise EngineError("preview pixels changed; open the source again")
            with session.artifacts._open(blob, item["label"]) as im:
                if crop is not None:
                    if len(crop) != 4 or not all(isinstance(v, int) for v in crop):
                        raise EngineError("crop must contain four integer coordinates")
                    x0, y0, x1, y1 = crop
                    if not 0 <= x0 < x1 <= im.width or not 0 <= y0 < y1 <= im.height:
                        raise EngineError("crop must fit inside the selected preview")
                    prepared.append((png(im.crop(crop)), item))
                else:
                    prepared.append((blob, item))
        imported = []
        for blob, item in prepared:
            label = f"{record['source_name']} {item['label']}"
            title = label + (f" crop {list(crop)}" if crop is not None else "")
            source = Source(kind="screen-capture" if record.get("capture") else "local-media", title=title)
            # A screen-region import must not embed private pixels outside the chosen region.
            if crop is not None and not record.get("capture"):
                original = session.import_image((folder / f"{item['id']}.png").read_bytes(), label,
                                                Source(kind="local-media", title=label))
                step = session.run_tool("cutout", {"image": original.id, "box": list(crop), "no_ai": True}, "user")
                if step.status != "done":
                    raise EngineError(step.error.message if step.error else "source crop failed")
                meta = session.artifacts.meta[step.outputs[0]]
                meta = meta.model_copy(update={"source": source, "original_id": original.id if meta.id != original.id else None})
                session.artifacts.meta[meta.id] = meta
            else:
                meta = session.import_image(blob, label, source)
            imported.append(meta)
        details = {"source_name": record["source_name"], "source_sha256": record["source_sha256"],
                   "kind": record["kind"], "selected": [{k: v for k, v in by_id[id].items()
                   if k not in ("thumbnail_data_url", "sha256")} for id in candidate_ids], "crop": crop}
        session.record_source_note(f"Imported selected media from {record['source_name']}", details,
                                   [m.id for m in imported])
        if animate:
            step = session.run_tool("animate", {"images": [m.id for m in imported], "delay": delay}, "user")
            if step.status != "done":
                raise EngineError(step.error.message if step.error else "animation failed")
            imported = [session.artifacts.meta[aid] for aid in step.outputs]
        return {"artifacts": [m.model_dump(mode="json") for m in imported], "provenance": details}
