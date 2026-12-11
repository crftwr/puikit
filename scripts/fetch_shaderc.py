"""Fetch puikit-shaderc into this checkout's ``puikit/_bin/`` (#308).

``puikit.shaderc`` compiles GLSL with this library when it is there (then
with ``glslang`` and ``spirv-cross`` on PATH). It is needed only where shaders
are compiled - developing them, making a bundle, the tests - never by an app
whose bundle holds every stage it draws. This script is for a development
checkout, and ``make venv`` runs it on macOS and Windows; an application that
compiles at run time ships its own copy in the bundled package's ``_bin/``.

It fetches the release pinned in ``TAG`` from crftwr/puikit-bin-deps and checks
the download against its SHA-256 in ``PINS``. The tag it installed is written
beside the library (``puikit-shaderc.tag``), so running it again costs nothing.

- macOS: one universal dylib (arm64 + x86_64, macOS 14.0+).
- Windows: one DLL per architecture (x64, arm64).
- Linux: none published yet; install glslang and spirv-cross instead.

    python scripts/fetch_shaderc.py [--dest DIR] [--force]
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import io
import os
import platform
import sys
import urllib.request
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

#: The puikit-bin-deps release. Its ABI must be the one puikit/shaderc/_lib.py
#: knows (ABI there).
TAG = "puikit-shaderc-vulkan-sdk-1.4.363.0-1"

#: target -> SHA-256 of ``<TAG>-<target>.zip``.
PINS = {
    "macos-universal": "f3757efd2a2a5a8c57bdd7cd535b9700524da61085846dcdb703225fb8e43d4f",
    "windows-x64": "249caba8a5ac1475d7856365117199d251582005df67c0149af5b1b335511b5b",
    "windows-arm64": "7731162717c114fe0819edf7a3ab8425df147b7225148a89c6e79b862794c7e4",
}

URL = "https://github.com/crftwr/puikit-bin-deps/releases/download/{tag}/{tag}-{target}.zip"


def target() -> str | None:
    if sys.platform == "darwin":
        return "macos-universal"
    if sys.platform == "win32":
        arm = platform.machine().lower() in ("arm64", "aarch64")
        return "windows-arm64" if arm else "windows-x64"
    return None


def library_name(tgt: str) -> str:
    return "libpuikit-shaderc.dylib" if tgt.startswith("macos") else "puikit-shaderc.dll"


def loads(path: str) -> bool:
    try:
        ctypes.CDLL(path).pks_abi
    except (OSError, AttributeError):
        return False
    return True


def fetch(url: str, sha256: str) -> bytes:
    print(f"fetching {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "puikit-fetch-shaderc"})
    with urllib.request.urlopen(req) as resp:
        data = resp.read()
    got = hashlib.sha256(data).hexdigest()
    if got != sha256:
        raise SystemExit(f"SHA-256 mismatch for {url}\n  expected {sha256}\n  got      {got}")
    return data


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dest", default=os.path.join(ROOT, "puikit", "_bin"),
                    help="directory to put the library in (default: puikit/_bin/)")
    ap.add_argument("--force", action="store_true", help="fetch even if it is in place")
    args = ap.parse_args()
    tgt = target()
    if tgt is None:
        print("No prebuilt puikit-shaderc for this platform; PuiKit uses glslang and "
              "spirv-cross on PATH instead. Skipping.")
        return 0
    name = library_name(tgt)
    dest = os.path.join(args.dest, name)
    stamp = os.path.join(args.dest, "puikit-shaderc.tag")
    if not args.force and os.path.exists(dest) and os.path.exists(stamp):
        with open(stamp, encoding="utf-8") as f:
            if f.read().strip() == TAG:
                print(f"{TAG} already in {dest}")
                return 0
    data = fetch(URL.format(tag=TAG, target=tgt), PINS[tgt])
    os.makedirs(args.dest, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        payload = z.read(f"{TAG}-{tgt}/{name}")
    # Written aside and moved in, so a running process holding the old one
    # (Windows) fails the move here rather than leaving half a library.
    with open(dest + ".new", "wb") as out:
        out.write(payload)
    os.replace(dest + ".new", dest)
    if not loads(dest):
        raise SystemExit(f"{dest} does not load")
    with open(stamp, "w", encoding="utf-8") as f:
        f.write(TAG + "\n")
    print(f"installed {TAG} in {dest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
