"""Write puikit/shaderc/builtin.json: PuiKit's own shaders (the Scene
composite, puikit/backends/_scene_composite.py) compiled for every target, so
a machine with no glslang / SPIRV-Cross still runs them.

    python scripts/make_shader_bundle.py

Run it after changing one of those shaders; tests/test_shaderc.py fails
while the bundle lacks a stage.
"""

from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

os.environ["PUIKIT_SHADER_BUNDLE_RECORD"] = os.path.join(ROOT, "temp-unused.json")

from puikit import shaderc  # noqa: E402
from puikit.backends import _scene_composite  # noqa: E402


def main() -> None:
    if shaderc.missing() is not None:
        sys.exit(shaderc.missing())
    shaderc._bundled.clear()                 # compile, not read back
    shaderc._compile.cache_clear()
    shaderc._recorded.clear()
    for source, stage, defines in _scene_composite.STAGES:
        shaderc.compile_stage(source, stage, defines, name="puikit-builtin")
    os.environ.pop("PUIKIT_SHADER_BUNDLE_RECORD")
    n = shaderc.write_bundle(shaderc.BUILTIN, merge=False)
    print(f"{shaderc.BUILTIN}: {n} stages")


if __name__ == "__main__":
    main()
