"""HLSL -> GLSL ES 3.00 for background shaders (``puikit.background.glsl_from_hlsl``).

A background scene written for Direct3D (``Shader.source_hlsl``) mostly needs
respelling to run on OpenGL ES 3 (Android) or WebGL2: the types, a handful of
intrinsics, texture declarations and sampling, entry signatures, array
initialisers and ``mul``'s operand order. This does that, textually. It does
**not** type-check: GLSL ES has no implicit int -> float or scalar -> vector
conversions, so HLSL that leans on them (``float x = 1;``, ``max(v, 0)``,
``float3 c = 0.0;``, a float4 assigned to a float3) must say what it means in
the HLSL itself - harmless there - before it translates cleanly.

Conventions the output follows (see docs/backgrounds.md, "GLSL passes"):

* An entry ``float4 name(float4 pos : SV_Position) : SV_Target`` becomes
  ``vec4 name(vec4 pos)``; the pass prelude's ``main`` calls it.
* ``Texture2D name : register(tN)`` becomes ``uniform sampler2D puikit_sN_name``
  (``Texture3D`` -> ``sampler3D``), and every use of ``name`` follows; the
  renderer binds a sampler uniform named ``puikit_s<N>_...`` to unit N. Sampler
  states are dropped (a GL texture carries its own sampling).
* HLSL matrices are row-major in their constructors and GLSL's column-major,
  with the same arguments, so ``mul(a, b)`` becomes ``(b) * (a)``.
"""

from __future__ import annotations

import re

_TYPES = (
    (r"\bfloat([234])x\1\b", r"mat\1"),
    (r"\bhalf([234])\b", r"vec\1"),
    (r"\bfloat([234])\b", r"vec\1"),
    (r"\bint([234])\b", r"ivec\1"),
    (r"\buint([234])\b", r"uvec\1"),
    (r"\bbool([234])\b", r"bvec\1"),
    (r"\bhalf\b", "float"),
    (r"\bmin16float\b", "float"),
)

_INTRINSICS = (
    (r"\blerp\(", "mix("),
    (r"\bfrac\(", "fract("),
    (r"\brsqrt\(", "inversesqrt("),
    (r"\batan2\(", "atan("),
    (r"\bddx\(", "dFdx("),
    (r"\bddy\(", "dFdy("),
    (r"\basuint\(", "floatBitsToUint("),
    (r"\basint\(", "floatBitsToInt("),
    (r"\basfloat\(", "uintBitsToFloat("),
    (r"\bcountbits\(", "bitCount("),
    (r"\bfirstbithigh\(", "findMSB("),
    (r"\bfirstbitlow\(", "findLSB("),
    (r"\breversebits\(", "bitfieldReverse("),
)

# Helpers for intrinsics GLSL lacks, emitted only when used. Overloads cover the
# float and vector forms HLSL accepts.
_HELPERS = {
    "saturate": "{t} saturate({t} x) {{ return clamp(x, 0.0, 1.0); }}",
    "fmod": "{t} fmod({t} a, {t} b) {{ return a - b * trunc(a / b); }}",
    "rcp": "{t} rcp({t} x) {{ return 1.0 / x; }}",
    "log10": "{t} log10({t} x) {{ return log(x) * 0.4342944819032518; }}",
    "mad": "{t} mad({t} a, {t} b, {t} c) {{ return a * b + c; }}",
}
_FLOATS = ("float", "vec2", "vec3", "vec4")


def _strip_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", lambda m: "\n" * m.group(0).count("\n"), text, flags=re.S)
    return re.sub(r"//[^\n]*", "", text)


def _split_args(text: str, start: int) -> "tuple[list[str], int]":
    """The comma-separated arguments of the call whose ``(`` is at ``start``,
    and the index just past its ``)``."""
    depth, args, cur, i = 0, [], [], start
    while i < len(text):
        c = text[i]
        if c in "([{":
            depth += 1
            if depth > 1:
                cur.append(c)
        elif c in ")]}":
            depth -= 1
            if depth == 0:
                args.append("".join(cur).strip())
                return args, i + 1
            cur.append(c)
        elif c == "," and depth == 1:
            args.append("".join(cur).strip())
            cur = []
        else:
            cur.append(c)
        i += 1
    raise ValueError("unbalanced parentheses")


def _rewrite_calls(text: str, name: str, build) -> str:
    """Replace every call ``name(...)`` with ``build(args)``, innermost first."""
    pattern = re.compile(r"\b" + re.escape(name) + r"\s*\(")
    while True:
        found = [m for m in pattern.finditer(text)]
        if not found:
            return text
        # The last match is never inside an earlier one's arguments' start.
        m = found[-1]
        args, end = _split_args(text, m.end() - 1)
        text = text[:m.start()] + build(args) + text[end:]


def _rewrite_methods(text: str, method: str, build) -> str:
    """Replace ``obj.method(...)`` with ``build(obj, args)``."""
    pattern = re.compile(r"\b(\w+)\s*\.\s*" + method + r"\s*\(")
    while True:
        found = list(pattern.finditer(text))
        if not found:
            return text
        m = found[-1]
        args, end = _split_args(text, m.end() - 1)
        text = text[:m.start()] + build(m.group(1), args) + text[end:]


def glsl_from_hlsl(source: str) -> str:
    """``source`` (HLSL, as ``Shader.source_hlsl`` holds it) as GLSL ES 3.00
    for the GLSL pass prelude. See the module docstring for what it does and
    what the HLSL must already spell out."""
    text = _strip_comments(source)
    # fxc attributes and storage classes GLSL does not have.
    # [loop], [unroll] and [branch] stay as the GLSL preludes' empty macros, so
    # a GLSL source made from this keeps them for hlsl_from_glsl to restore.
    text = re.sub(r"\[(loop|unroll|branch)\]\s*", lambda m: f"PUIKIT_{m.group(1).upper()} ", text)
    text = re.sub(r"\[(unroll|loop|branch|flatten|fastopt|forcecase|call)(\(\s*\d+\s*\))?\]\s*", "", text)
    text = re.sub(r"\bstatic\s+const\b", "const", text)
    text = re.sub(r"\bstatic\s+inline\b", "", text)
    text = re.sub(r"(^|[;{}\n])(\s*)static\s+", r"\1\2", text)
    text = re.sub(r"\binline\s+", "", text)
    for a, b in _TYPES:
        text = re.sub(a, b, text)
    # C-style casts: (vec3)(x) / (vec3)x / (int)x -> constructors.
    text = re.sub(r"\(\s*((?:[iub]?vec[234])|float|int|uint|bool)\s*\)\s*\(", r"\1(", text)
    text = re.sub(r"\(\s*((?:[iub]?vec[234])|float|int|uint|bool)\s*\)\s*([\w.]+)", r"\1(\2)", text)
    # Float literal suffixes.
    text = re.sub(r"(\d\.\d*|\.\d+|\d)(?:[eE][+-]?\d+)?[fFhH]\b",
                  lambda m: m.group(0)[:-1], text)
    for a, b in _INTRINSICS:
        text = re.sub(a, b, text)
    # Entry points.
    text = re.sub(r"\bvec4\s+(\w+)\s*\(\s*vec4\s+(\w+)\s*:\s*SV_Position\s*\)\s*:\s*SV_Target\d?",
                  r"vec4 \1(vec4 \2)", text)
    text = re.sub(r"\s*:\s*SV_\w+", "", text)
    # Textures and samplers.
    samplers: dict[str, str] = {}

    def texture_decl(m):
        kind, name, slot = m.group(1), m.group(2), m.group(3)
        glname = f"puikit_s{slot}_{name}"
        samplers[name] = glname
        gltype = {"Texture2D": "sampler2D", "Texture3D": "sampler3D",
                  "TextureCube": "samplerCube"}[kind]
        return f"uniform {gltype} {glname};"
    text = re.sub(r"\b(Texture2D|Texture3D|TextureCube)(?:\s*<[^>]*>)?\s+(\w+)\s*:\s*register\(\s*t(\d+)\s*\)\s*;",
                  texture_decl, text)
    sampler_names = set(re.findall(r"\bSamplerState\s+(\w+)", text))
    text = re.sub(r"\bSamplerState\s+\w+\s*(?::\s*register\(\s*s\d+\s*\))?\s*;", "", text)
    for name, glname in samplers.items():
        text = re.sub(r"\b" + re.escape(name) + r"\b", glname, text)
    text = _rewrite_methods(text, "SampleLevel", lambda o, a: f"textureLod({o}, {a[1]}, float({a[2]}))")
    text = _rewrite_methods(text, "SampleGrad", lambda o, a: f"textureGrad({o}, {a[1]}, {a[2]}, {a[3]})")
    text = _rewrite_methods(text, "Sample", lambda o, a: f"texture({o}, {a[1]})")

    def dimensions(o, a):
        axes = "xyz"
        return "(" + ", ".join(f"{v} = uint(textureSize({o}, 0).{axes[i]})"
                               for i, v in enumerate(a)) + ")"
    text = _rewrite_methods(text, "GetDimensions", dimensions)
    # A texture passed into a helper.
    text = re.sub(r"\bTexture2D\b", "sampler2D", text)
    text = re.sub(r"\bTexture3D\b", "sampler3D", text)
    # A sampler state still named (passed into a helper) has nothing to stand for.
    for name in sampler_names:
        text = re.sub(r",\s*SamplerState\s+" + re.escape(name) + r"\b", "", text)
        text = re.sub(r",\s*\b" + re.escape(name) + r"\b(?=\s*[,)])", "", text)
    # mul: row-major constructors in HLSL, column-major in GLSL, same arguments.
    text = _rewrite_calls(text, "mul", lambda a: f"(({a[1]}) * ({a[0]}))")
    # sincos(x, s, c) -> s = sin(x), c = cos(x)
    text = _rewrite_calls(text, "sincos", lambda a: f"({a[1]} = sin({a[0]}), {a[2]} = cos({a[0]}))")
    # Array initialisers: T name[N] = { ... };  ->  T name[N] = T[N]( ... );
    def array_init(m):
        qual, typ, name, size, body = m.group(1), m.group(2), m.group(3), m.group(4), m.group(5)
        body = body.strip().rstrip(",")
        return f"{qual}{typ} {name}[{size}] = {typ}[{size}]({body});"
    text = re.sub(r"(\bconst\s+|)(\w+)\s+(\w+)\s*\[\s*(\w*)\s*\]\s*=\s*\{(.*?)\}\s*;",
                  array_init, text, flags=re.S)
    # HLSL broadcasts a scalar exponent over a vector; GLSL's pow does not, and a
    # built-in cannot be overloaded, so pow goes through overloads of its own.
    helpers = []
    if re.search(r"\bpow\s*\(", text):
        text = re.sub(r"\bpow\s*\(", "puikit_pow(", text)
        helpers.append("float puikit_pow(float x, float y) { return pow(x, y); }")
        for t in _FLOATS[1:]:
            helpers.append(f"{t} puikit_pow({t} x, {t} y) {{ return pow(x, y); }}")
            helpers.append(f"{t} puikit_pow({t} x, float y) {{ return pow(x, {t}(y)); }}")
    # Helpers for the intrinsics GLSL lacks.
    for name, template in _HELPERS.items():
        if re.search(r"\b" + name + r"\s*\(", text):
            helpers += [template.format(t=t) for t in _FLOATS]
    head = "\n".join(helpers)
    return (head + "\n" if head else "") + text
