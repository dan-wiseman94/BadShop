"""Cutouts: a box with its background knocked out, a hard oval, or a plain rectangle, ported from
reference/badshop.py."""

import os
from typing import Annotated, ClassVar, Literal, cast, get_args

from PIL import Image, ImageDraw, ImageFilter
from pydantic import Field

from badshop.engine import assets, manifest
from badshop.engine.common import check_size, clamp_box, has_alpha, rgb, to_rgb
from badshop.engine.errors import EngineError
from badshop.engine.result import EngineResult, Output
from badshop.engine.types import Box, Color, ImageRef, Params, Point

Polygon = Annotated[list[Point], Field(min_length=3, max_length=100)]

# Model -> weights licence -> upstream source (checked 2026-09-26; rembg's own code is MIT):
#   u2net            -> Apache-2.0 -> https://github.com/xuebinqin/U-2-Net
#   u2netp, silueta  -> Apache-2.0 -> U²-Net derivatives via rembg v0.0.0 (2026-12-11)
#   u2net_human_seg  -> Apache-2.0 -> https://github.com/xuebinqin/U-2-Net
#   isnet-anime      -> Apache-2.0 -> https://github.com/SkyTNT/anime-segmentation
#   birefnet-general -> MIT        -> https://github.com/ZhengPeng7/BiRefNet
# Never rembg's own default, bria-rmbg (BRIA licence: commercial use needs a paid agreement).
RembgModel = Literal["u2net", "u2netp", "silueta", "u2net_human_seg", "isnet-anime", "birefnet-general"]


def default_cutout_model() -> RembgModel:
    model = os.environ.get("BADSHOP_DEFAULT_CUTOUT_MODEL") or "u2net"
    choices = get_args(RembgModel)
    if model not in choices:
        raise ValueError(f"BADSHOP_DEFAULT_CUTOUT_MODEL must be one of {', '.join(choices)}")
    return cast(RembgModel, model)

_SESSIONS: dict[str, object] = {}  # model -> rembg session; at most one, kept until another model is used


def rembg_session(model: str) -> object:
    """rembg's session for `model`, reused while the process lives: building one takes 1-2 s and about
    400 MB of memory (birefnet-general several times that), so only the last model used stays loaded.
    The weights come through manifest.ensure_rembg_model, so a first download reports progress and
    rembg's own downloader never runs or prints."""
    session = _SESSIONS.get(model)
    if session is not None:
        return session
    drop_sessions()  # free the other model before loading this one
    try:
        assets.configure_rembg()  # points rembg at the verified cache before importing it
        from rembg import new_session
        manifest.ensure_rembg_model(model)
    except ImportError:
        raise EngineError("rembg is not installed", hint='pip install "rembg[cpu]", or use no_ai') from None
    except EngineError as e:  # the download failed: same message as any asset download, plus no_ai
        raise EngineError(e.message, hint=f"{e.hint}, or use no_ai" if e.hint else "use no_ai") from e
    try:
        session = new_session(model)
    # OSError: the weights vanished after the download and rembg's own download failed (requests'
    # errors are OSErrors). ValueError: rembg's own checksum check failed then.
    except (OSError, ValueError) as e:
        raise EngineError(f"couldn't download the {model} background-removal model ({e})",
                          hint="check the internet connection; it is only downloaded once, "
                               "or use no_ai") from None
    _SESSIONS[model] = session
    return session


def drop_sessions() -> None:
    """Forget every cached rembg session (frees their memory once nothing else holds them)."""
    _SESSIONS.clear()


def dilate(alpha, n):
    """Grow a hard mask by n px with a round brush (square if OpenCV is missing)."""
    try:
        import cv2
        import numpy as np
        k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * n + 1, 2 * n + 1))
        return Image.fromarray(cv2.dilate(np.array(alpha), k))
    except ImportError:
        return alpha.filter(ImageFilter.MaxFilter(2 * n + 1))


class CutoutParams(Params):
    POSITIONAL: ClassVar = ("image",)
    image: ImageRef = Field(description="image to cut from")
    box: Box | None = Field(None, description="rectangle to cut, pixel coords; omit to use the whole image")
    model: RembgModel = Field(default_factory=default_cutout_model,
                              json_schema_extra=lambda schema: schema.update(default=default_cutout_model()),
                              description="background remover: u2net (usual default), u2netp (lightweight), "
                              "silueta (compact), "
                              "u2net_human_seg (people), isnet-anime (cartoons), birefnet-general (cleaner)")
    threshold: int = Field(128, ge=0, le=255, description="alpha cutoff 0-255")
    grow: int = Field(0, ge=0, le=50, description="dilate the mask N px to drag in a halo of old background")
    no_ai: bool = Field(False, description="skip background removal; keep the whole rectangle")
    oval: bool = Field(False, description="cut a hard-edged ellipse filling the box instead (face-only swap)")
    sticker: int | None = Field(None, ge=1, le=100, description="add an N px flat outline around the shape")
    sticker_color: Color = Field("white", description="outline color for sticker")
    keep_regions: list[Polygon] = Field(default_factory=list, max_length=32,
        description="Restore source pixels inside polygons in original image coordinates")
    remove_regions: list[Polygon] = Field(default_factory=list, max_length=32,
        description="Remove pixels inside polygons in original image coordinates; removal wins overlaps")


def cutout(p: CutoutParams, image: Image.Image) -> EngineResult:
    # reference/badshop.py cmd_cutout; the store already loads images upright
    src = image
    im = src.convert("RGBA") if has_alpha(src) else to_rgb(src)
    box = clamp_box(p.box, im.size) if p.box else (0, 0, im.width, im.height)
    piece = im.crop(box)

    if p.oval:  # the 2010 face-swap-app look: a hard-edged ellipse, no background removal
        alpha = Image.new("L", piece.size, 0)
        ImageDraw.Draw(alpha).ellipse([0, 0, piece.width - 1, piece.height - 1], fill=255)
        piece = piece.convert("RGBA")
        piece.putalpha(alpha)
    elif p.no_ai:
        piece = piece.convert("RGBA")
    else:
        session = rembg_session(p.model)
        from rembg import remove  # importable: rembg_session imported rembg

        mask = remove(piece.convert("RGB"), session=session).getchannel("A")
        alpha = mask.point(lambda v: 255 if v >= p.threshold else 0)
        if p.grow:
            alpha = alpha.filter(ImageFilter.MaxFilter(2 * p.grow + 1))
        piece = piece.convert("RGBA")  # keep the original pixels, so a grown mask shows real old background
        piece.putalpha(alpha)

    if p.keep_regions or p.remove_regions:
        alpha = piece.getchannel("A").point(lambda v: 255 if v >= p.threshold else 0)
        draw = ImageDraw.Draw(alpha)
        for polygons, fill in ((p.keep_regions, 255), (p.remove_regions, 0)):
            for polygon in polygons:
                draw.polygon([(x - box[0], y - box[1]) for x, y in polygon], fill=fill)
        piece.putalpha(alpha)

    opaque = piece.getbbox()
    if opaque is None:
        raise EngineError("nothing was kept: the background remover found no subject in that box",
                          hint="try a bigger box, a different model, or no_ai")
    piece = piece.crop(opaque)
    hist = piece.getchannel("A").histogram()
    coverage = sum(hist[1:]) / (piece.width * piece.height)

    if p.sticker:  # thick flat outline behind the shape, like a sticker-pack cutout
        n = p.sticker
        check_size(piece.width + 2 * n + 2, piece.height + 2 * n + 2)
        padded = Image.new("RGBA", (piece.width + 2 * n + 2, piece.height + 2 * n + 2), (0, 0, 0, 0))
        padded.paste(piece, (n + 1, n + 1))
        hard = padded.getchannel("A").point(lambda v: 255 if v else 0)
        backing = Image.new("RGBA", padded.size, rgb(p.sticker_color) + (255,))
        backing.putalpha(dilate(hard, n))
        piece = Image.alpha_composite(backing, padded)

    lines = [f"size: {piece.width}x{piece.height}", f"opaque: {coverage:.0%} of the cutout's bounding box"]
    if coverage < 0.15:
        lines.append("warning: very little was kept; the box may have missed the subject")
    return EngineResult(outputs=[Output("cutout", piece, "{stem}_cutout.png")], lines=lines,
                        data={"coverage": coverage})
