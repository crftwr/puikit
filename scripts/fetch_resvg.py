"""Fetch puikit-resvg into this checkout's ``puikit/_bin/``.

``puikit._resvg`` decodes SVG with this library - resvg's C API, the same
pictures on every backend (Direct2D's own SVG draws no text, and the terminals
and Android read none). Without it SVG is drawn only where the platform reads
it (macOS, the web backend) and is an unknown format elsewhere. This script is
for a development checkout, and ``make venv`` runs it on macOS and Windows; an
application ships its own copy in the bundled package's ``_bin/``.

It fetches the release pinned in ``TAG`` from crftwr/puikit-bin-deps and checks
the download against its SHA-256 in ``PINS``. The tag it installed is written
beside the library (``puikit-resvg.tag``), so running it again costs nothing.

- macOS: one universal dylib (arm64 + x86_64, macOS 14.0+).
- Windows: one DLL per architecture (x64, arm64).
- Linux: none published yet.

    python scripts/fetch_resvg.py [--dest DIR] [--force]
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

#: The puikit-bin-deps release: resvg's version and the rebuild count.
TAG = "puikit-resvg-0.51.0-1"

#: target -> SHA-256 of ``<TAG>-<target>.zip``.
PINS = {
    "macos-universal": "7503ebd4fa0263640e475d23a7534b19ce8e7590057081235e92d99c450324b4",
    "windows-x64": "b4cf6f0cc101fee91e84a84a4b02e0bbd02e8ef4ad1ca54a53e5e60a557fc7e6",
    "windows-arm64": "906578c903c50e8ffbc91ff260ed0fdca7bd8bd516f5b90218eed0dd4216f7f6",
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
    return "libpuikit-resvg.dylib" if tgt.startswith("macos") else "puikit-resvg.dll"


def loads(path: str) -> bool:
    try:
        ctypes.CDLL(path).resvg_render
    except (OSError, AttributeError):
        return False
    return True


def fetch(url: str, sha256: str) -> bytes:
    print(f"fetching {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "puikit-fetch-resvg"})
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
        print("No prebuilt puikit-resvg for this platform; SVG stays undecoded. Skipping.")
        return 0
    name = library_name(tgt)
    dest = os.path.join(args.dest, name)
    stamp = os.path.join(args.dest, "puikit-resvg.tag")
    if not args.force and os.path.exists(dest) and os.path.exists(stamp):
        with open(stamp, encoding="utf-8") as f:
            if f.read().strip() == TAG:
                print(f"{TAG} already in {dest}")
                return 0
    if not PINS.get(tgt):
        print(f"No {TAG} release for {tgt} yet. Skipping.")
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
