"""Assemble the offline APK assets. All runtime downloads are pinned and build-time only."""

import base64
import hashlib
import io
import shutil
import tarfile
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json

from PIL import Image

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
VERSION = "0.29.3"
INTEGRITY = "22UBuhOJawj7vKUnS7/F3xK+515LJdjiMAHoCfuS6/PbHiOrSQVnYwDe+2sbVwiOZ3sMMexdXICew6NqOMQGgA=="
ENGINE = ("__init__", "assets", "common", "errors", "filters", "finish", "result", "text", "types")


def fetch(url, digest):
    path = HERE / "build" / "cache" / url.split("/")[-1]
    path.parent.mkdir(exist_ok=True, parents=True)
    if path.exists():
        data = path.read_bytes()
    else:
        with urllib.request.urlopen(url, timeout=90) as response:
            data = response.read()
    if hashlib.new(f"sha{len(digest) * 8}", data).digest() != digest:
        path.unlink(missing_ok=True)
        raise ValueError(f"Checksum mismatch for {path.name}")
    if not path.exists():
        path.write_bytes(data)
    return data


def runtime(target):
    target.mkdir(parents=True, exist_ok=True)
    package = fetch(f"https://registry.npmjs.org/pyodide/-/pyodide-{VERSION}.tgz", base64.b64decode(INTEGRITY))
    with tarfile.open(fileobj=io.BytesIO(package), mode="r:gz") as tar:
        for name in ("pyodide.js", "pyodide.asm.js", "pyodide.asm.wasm", "pyodide-lock.json", "python_stdlib.zip"):
            (target / name).write_bytes(tar.extractfile("package/" + name).read())
    # Follow only these packages' dependencies in the verified Pyodide lockfile.
    locked = json.loads((target / "pyodide-lock.json").read_bytes())["packages"]
    required = set()

    def include(key):
        key = key.replace("_", "-")
        if key not in required:
            required.add(key)
            for dep in locked[key]["depends"]:
                include(dep)

    for name in ("pillow", "numpy", "pydantic", "platformdirs", "ssl"):
        include(name)

    def wheel(key):
        name = locked[key]["file_name"]
        url = f"https://cdn.jsdelivr.net/pyodide/v{VERSION}/full/{name}"
        (target / name).write_bytes(fetch(url, bytes.fromhex(locked[key]["sha256"])))

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(wheel, sorted(required)))


def prepare():
    site = HERE / "build" / "site"
    offline = site / "offline"
    if offline.exists():
        shutil.rmtree(offline)
    shutil.copytree(HERE / "offline", offline, ignore=shutil.ignore_patterns("*.py", "__pycache__"))
    with zipfile.ZipFile(offline / "engine.zip", "w", zipfile.ZIP_DEFLATED) as bundle:
        src = ROOT / "core/src"
        bundle.write(src / "badshop/__init__.py", "badshop/__init__.py")
        for name in ENGINE:
            path = f"badshop/engine/{name}.py"
            bundle.write(src / path, path)
        bundle.write(HERE / "offline/phone.py", "phone.py")
    icon = HERE / "build/res/drawable-nodpi/badshop.png"
    icon.parent.mkdir(exist_ok=True, parents=True)
    with Image.open(ROOT / "app/src-tauri/icons/512x512.png") as source:
        source.resize((192, 192), Image.Resampling.NEAREST).save(icon)
    shutil.copy(ROOT / "app/public/samples/pigeon.png", offline)
    shutil.copy(ROOT / "LICENSE", offline / "LICENSE.txt")
    runtime(offline / "python")


if __name__ == "__main__":
    prepare()
