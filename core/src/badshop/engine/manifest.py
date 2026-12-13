"""Every file badshop downloads on first use: the fonts, the face detector and the background removers.
The app lists them (assets.status), pre-downloads them (assets.download) and maps assets.PROGRESS
events back to them by name."""

import os
from dataclasses import dataclass
from pathlib import Path

from badshop.engine import assets, faces, text, vision_packages
from badshop.engine.errors import EngineError


@dataclass(frozen=True)
class Asset:
    name: str  # exactly the name cached() is called with, so PROGRESS events map to assets
    label: str  # what Settings shows
    url: str
    approx_mb: int
    size: int | None = None
    sha256: str | None = None
    md5: str | None = None  # rembg pins its models by md5
    rembg_model: str | None = None  # set for rembg's models, which live where rembg looks for them


_ANTON = text.FONT_DOWNLOADS["Anton-Regular.ttf"]
_COMIC = text.FONT_DOWNLOADS["ComicNeue-Bold.ttf"]
# rembg's own release files, URLs and md5s as in rembg's session classes (a test compares them).
# Each is stored as <model>.onnx: birefnet-general comes from BiRefNet-general-epoch_244.onnx.
_REMBG = "https://github.com/danielgatis/rembg/releases/download/v0.0.0/"
_QWEN = ("https://huggingface.co/bartowski/Qwen_Qwen3.5-0.8B-GGUF/resolve/"
         "f36b1ea49a332ede8fe5f389bbf5b3575ef71f48/")


def _qwen_asset(filename: str, label: str, size: int, sha256: str) -> Asset:
    return Asset(f"local-vision/{filename}", label, _QWEN + filename + "?download=true",
                 round(size / 2**20), size=size, sha256=sha256)


ASSETS: tuple[Asset, ...] = (
    Asset("fonts/Anton-Regular.ttf", "Anton font (an Impact lookalike)", _ANTON.url, 1,
          size=_ANTON.size, sha256=_ANTON.sha256),
    Asset("fonts/ComicNeue-Bold.ttf", "Comic Neue Bold font (a Comic Sans lookalike)", _COMIC.url, 1,
          size=_COMIC.size, sha256=_COMIC.sha256),
    Asset("face_detection_yunet_2023mar.onnx", "YuNet face finder", faces.YUNET.url, 1,
          size=faces.YUNET.size, sha256=faces.YUNET.sha256),
    Asset("rembg/u2net.onnx", "U2-Net background remover", _REMBG + "u2net.onnx", 168,
          size=175997641, md5="60024c5c889badc19c04ad937298a77b", rembg_model="u2net",
          sha256="8d10d2f3bb75ae3b6d527c77944fc5e7dcd94b29809d47a739a7a728a912b491"),
    Asset("rembg/u2netp.onnx", "U2-Net-P background remover (lightweight)", _REMBG + "u2netp.onnx", 4,
          size=4574861, md5="8e83ca70e441ab06c318d82300c84806", rembg_model="u2netp",
          sha256="309c8469258dda742793dce0ebea8e6dd393174f89934733ecc8b14c76f4ddd8"),
    Asset("rembg/silueta.onnx", "Silueta background remover (compact)", _REMBG + "silueta.onnx", 42,
          size=44173029, md5="55e59e0d8062d2f5d013f4725ee84782", rembg_model="silueta",
          sha256="75da6c8d2f8096ec743d071951be73b4a8bc7b3e51d9a6625d63644f90ffeedb"),
    Asset("rembg/u2net_human_seg.onnx", "U2-Net background remover for people",
          _REMBG + "u2net_human_seg.onnx", 168,
          size=175997641, md5="c09ddc2e0104f800e3e1bb4652583d1f", rembg_model="u2net_human_seg",
          sha256="01eb6a29a5c4d8edb30b56adad9bb3a2a0535338e480724a213e0acfd2d1c73c"),
    Asset("rembg/isnet-anime.onnx", "IS-Net background remover for cartoons",
          _REMBG + "isnet-anime.onnx", 168,
          size=176069933, md5="6f184e756bb3bd901c8849220a83e38e", rembg_model="isnet-anime",
          sha256="f15622d853e8260172812b657053460e20806f04b9e05147d49af7bed31a6e99"),
    Asset("rembg/birefnet-general.onnx", "BiRefNet background remover (cleaner edges, large)",
          _REMBG + "BiRefNet-general-epoch_244.onnx", 928,
          size=972666916, md5="7a35a0141cbbc80de11d9c9a28f52697", rembg_model="birefnet-general",
          sha256="58f621f00f5d756097615970a88a791584600dcf7c45b18a0a6267535a1ebd3c"),
)

VISION_WEIGHTS = (
    _qwen_asset("Qwen_Qwen3.5-0.8B-Q4_K_M.gguf", "AI model", 579615840,
                "fb044e93939a70469c905781334f5de1e6c8b608ced6cbc8c9249bd4127d9526"),
    _qwen_asset("mmproj-Qwen_Qwen3.5-0.8B-f16.gguf", "image recognition", 204987104,
                "1dc1351c82e41b48edb55fd6ddfa7ca60fb5a16b3d5abf3ce7054880dd022847"),
)


def vision_assets() -> tuple[Asset, ...]:
    keys = vision_packages.selected()
    runtime = []
    for key in keys:
        filename, size, sha256 = vision_packages.PACKAGES[key]
        runtime.append(Asset(f"local-vision/{filename}", "GPU support" if key == "cuda-libraries" else
                             "local AI runtime", vision_packages.BASE + filename,
                             round(size / 2**20), size=size, sha256=sha256))
    return (*VISION_WEIGHTS, *runtime) if keys else ()


def get_asset(name: str) -> Asset:
    for a in (*ASSETS, *vision_assets()):
        if a.name == name:
            return a
    raise EngineError(f"unknown asset {name!r}", hint=f"assets: {', '.join(a.name for a in ASSETS)}")


def asset_path(a: Asset) -> Path:
    """Find the pinned cache file without importing the background-removal runtime."""
    if a.rembg_model is None:
        return assets.data_dir() / a.name
    # Match configure_rembg's defaults and BaseSession.model_dir's per-model layout.
    # Settings calls this for every model on first run. Importing rembg here
    # starts ONNX and can compile Numba kernels even when no model is requested.
    home = os.environ.get("U2NET_HOME") or os.environ.get("REMBG_HOME", str(assets.data_dir() / "rembg"))
    return Path(os.path.expanduser(home)) / "models" / a.rembg_model / f"{a.rembg_model}.onnx"


_VERIFIED_CACHE: dict[tuple[str, int, int], bool] = {}


def is_present(a: Asset) -> bool:
    """True when a file of the pinned byte size is present on disk."""
    path = asset_path(a)
    return path.is_file() and (a.size is None or path.stat().st_size == a.size)


def is_verified(a: Asset) -> bool:
    """True when the on-disk file passes its pinned size and checksum verification (cached by mtime/size)."""
    path = asset_path(a)
    try:
        st = path.stat()
    except OSError:
        return False
    if not path.is_file() or (a.size is not None and st.st_size != a.size):
        return False
    key = (str(path), st.st_mtime_ns, st.st_size)
    cached_ok = _VERIFIED_CACHE.get(key)
    if cached_ok is not None:
        return cached_ok
    ok = assets._valid_file(path, a.sha256, a.size, a.md5)
    _VERIFIED_CACHE[key] = ok
    return ok


def status() -> list[dict]:
    from badshop.engine.cutout import default_cutout_model

    default = default_cutout_model()
    return [{"name": a.name, "label": a.label + (" (the default)" if a.rembg_model == default else ""),
             "approx_mb": a.approx_mb, "present": is_present(a), "verified": is_verified(a)}
            for a in (*ASSETS, *vision_assets())]


def _fetch(a: Asset) -> Path:
    return assets.cached(a.name, a.url, sha256=a.sha256, size=a.size, md5=a.md5, dest=asset_path(a))


def download(name: str) -> Path:
    """Download one asset now (a cache hit when present); progress goes to assets.PROGRESS."""
    return _fetch(get_asset(name))


def ensure_rembg_model(model: str) -> Path:
    """rembg's weights for `model`, downloaded through cached() (progress, pinned size and md5) into the
    file rembg's session class opens, so rembg's own downloader (pooch) never runs or prints."""
    for a in ASSETS:
        if a.rembg_model == model:
            assets.configure_rembg()
            return _fetch(a)
    offered = ", ".join(a.rembg_model for a in ASSETS if a.rembg_model)
    raise EngineError(f"{model} is not a background remover badshop offers", hint=f"models: {offered}")
