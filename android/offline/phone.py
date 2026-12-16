"""A single offline Quick edit, not a desktop session or a project format."""

import json

from PIL import Image, UnidentifiedImageError

from badshop.engine.common import load_image, to_rgb
from badshop.engine.errors import EngineError
from badshop.engine.filters import FilterParams, apply_filters
from badshop.engine.finish import DeepfryParams, deepfry_tool
from badshop.engine.result import Output
from badshop.engine.text import TextParams, caption


def render(source, recipe):
    params = json.loads(recipe)
    try:
        with load_image(bytes(source), ("JPEG", "PNG", "WEBP"), max_pixels=20_000_000) as original:
            original.thumbnail((1000, 1000), Image.Resampling.NEAREST, reducing_gap=None)
            image = to_rgb(original)
            image.info.clear()  # Discard EXIF, including location, from the private working copy.
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        raise EngineError("Choose a valid JPEG, PNG or WebP image up to 20 megapixels.") from exc
    if params.get("filter"):
        options = FilterParams(image="phone", names=[params["filter"]])
        image = apply_filters(options, image).outputs[0].image
    for key in ("headline", "punchline"):
        text = params.get(key, "").strip()
        if text:
            options = TextParams(image="phone", text=text, font="bundled", style=params["style"],
                                 bottom=key == "punchline", fit_exact=True, margin=min(image.size) // 35)
            image = caption(options, image).outputs[0].image
    if params.get("level"):
        options = DeepfryParams(image="phone", level=params["level"])
        image = deepfry_tool(options, image).outputs[0].image
    return Output("phone", image, "badshop.png").encode()
