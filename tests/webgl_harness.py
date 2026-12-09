"""Runs the web client's render-graph executor (client.js makeRenderGraph) in
headless Chrome, WebGL2 on SwiftShader, and reads its frame back - so the
JavaScript executor is checked against the Python one on Metal with the same
graphs (docs/render_graph.md §8).

The page holds the executor's code cut out of client.js (``glCompile`` /
``glLink`` and the render-graph section) and the wire message inline, draws
one frame at a time, and writes the canvas's pixels into the DOM, which
``--dump-dom`` hands back.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

CLIENT = Path(__file__).resolve().parent.parent / "puikit" / "backends" / "web" / "client.js"

_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "google-chrome", "chromium", "chromium-browser", "chrome",
)


def chrome() -> "str | None":
    env = os.environ.get("PUIKIT_CHROME")
    if env:
        return env
    for c in _CANDIDATES:
        path = c if os.path.isabs(c) else shutil.which(c)
        if path and os.path.exists(path):
            return path
    return None


def _executor_source() -> str:
    text = CLIENT.read_text(encoding="utf-8")
    start = text.index("  function glCompile(")
    end = text.index("  // A scene with passes and textures (the \"graph\" message)")
    rg_start = text.index("  // A Scene(graph=) (puikit.gpu.graph, layer 2)")
    rg_end = text.index("  // How finely to render the shader background here")
    return text[start:end] + text[rg_start:rg_end]


_PAGE = """<!DOCTYPE html><html><body><pre id="out"></pre><script>
(function () {
%(code)s
  const W = %(w)d, H = %(h)d, FRAMES = %(frames)s, VALUES = %(values)s;
  const out = document.getElementById("out");
  const canvas = document.createElement("canvas");
  canvas.width = W; canvas.height = H;
  const gl = canvas.getContext("webgl2", { premultipliedAlpha: true, antialias: false,
    preserveDrawingBuffer: true });
  const warnings = [];
  const warn = console.warn;
  console.warn = (...a) => { warnings.push(a.join(" ")); warn(...a); };
  const g = makeRenderGraph(gl, %(wire)s, true);
  if (!g) { out.textContent = JSON.stringify({ error: warnings.join("\\n") || "not built" }); return; }
  function go() {
    const frames = [];
    for (const f of FRAMES) {
      if (f.values) g.setParams(f.values, 0, false);
      g.draw(W, H, { time: f.time, opacity: 1, ink: [1, 1, 1, 1], backdrop: [0, 0, 0, 1],
        seed: 0, seedPrev: 0, seedMix: 1, pixelScale: 1 }, null, 1);
      const px = new Uint8Array(W * H * 4);
      gl.readPixels(0, 0, W, H, gl.RGBA, gl.UNSIGNED_BYTE, px);
      let s = "";
      for (let i = 0; i < px.length; i += 8192) s += String.fromCharCode.apply(null, px.subarray(i, i + 8192));
      frames.push(btoa(s));
    }
    out.textContent = JSON.stringify({ frames, warnings, error: gl.getError() ? "gl error " + gl.getError() : null });
  }
  if (g.ready) go(); else g.onReady = go;
  setTimeout(() => { if (!out.textContent) out.textContent = JSON.stringify({ error: "timed out: " + warnings.join("\\n") }); }, 8000);
})();
</script></body></html>"""


class WebGLError(RuntimeError):
    pass


def run(wire: dict, width: int, height: int, frames: "list[dict]") -> "list[bytes]":
    """Each of ``frames`` (``{"time": t, "values": {...}}``) drawn by the
    client's executor: RGBA rows, top first, premultiplied (the foreground's
    composite, which leaves the frame as the graph drew it)."""
    exe = chrome()
    if exe is None:
        raise WebGLError("no Chrome")
    page = _PAGE % {"code": _executor_source(), "w": width, "h": height,
                    "frames": json.dumps(frames), "values": "null", "wire": json.dumps(wire)}
    with tempfile.TemporaryDirectory(prefix="puikit-webgl-") as tmp:
        html = Path(tmp) / "page.html"
        html.write_text(page, encoding="utf-8")
        done = subprocess.run(
            [exe, "--headless=new", *os.environ.get("PUIKIT_CHROME_GL", "--use-angle=swiftshader --enable-unsafe-swiftshader").split(),
             "--disable-gpu-sandbox", "--no-first-run", "--no-default-browser-check",
             f"--user-data-dir={tmp}/profile", "--virtual-time-budget=20000",
             "--dump-dom", html.as_uri()],
            capture_output=True, text=True, timeout=120)
    m = re.search(r'<pre id="out">(.*?)</pre>', done.stdout, re.S)
    if not m or not m.group(1):
        raise WebGLError("no result: " + done.stderr[-2000:])
    import html as _html
    result = json.loads(_html.unescape(m.group(1)))
    if result.get("error"):
        raise WebGLError(result["error"])
    out = []
    row = width * 4
    for f in result["frames"]:
        raw = base64.b64decode(f)
        # readPixels gives the bottom row first.
        out.append(b"".join(raw[(height - 1 - y) * row:(height - y) * row] for y in range(height)))
    return out
