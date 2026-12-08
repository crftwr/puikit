"""GLSL ES 3.00 -> MSL and HLSL for background shaders (``Shader.source_glsl``
as a scene's one source).

A scene that ships only ``source_glsl`` - in the pass form of
:data:`~puikit.background.GLSL_PASS_PRELUDE`, or the single-pass form of
:data:`~puikit.background.GLSL_PRELUDE` - runs on Metal and Direct3D through
these, so one source serves every backend. They are textual, like
``_hlsl_glsl``: they respell, they do not type-check. What the GLSL must keep
to:

* Uniforms are the prelude's; a scene declares only its samplers, as
  ``uniform sampler2D puikit_s<N>_<name>;`` (``sampler3D`` too) for input slot N.
* No matrices for Direct3D: HLSL's ``*`` is per component and spotting a
  matrix product needs types, so ``mat2``..``mat4`` are refused there.
* Array constructors (``float[3](...)``) only as a declaration's initialiser.
* Loop hints as ``PUIKIT_LOOP`` / ``PUIKIT_UNROLL`` / ``PUIKIT_BRANCH`` before
  the statement: ``[loop]`` and friends in HLSL, nothing elsewhere.
* Identifiers starting ``pkx_`` are the translators' own.

**MSL** has no global variables but ``constant`` ones, so the uniforms, the
samplers and the scene's own mutable globals become members of a ``Scene``
struct and every function a member function of it; constants and struct types
stay at namespace scope. Each pass entry gets a ``fragment`` function that
builds the struct from its buffers and textures and calls the entry. Arrays
become ``metal::array``, which keeps GLSL's value semantics; ``out`` and
``inout`` parameters become ``thread`` references.

**HLSL** keeps the globals (``static``) and wraps each entry in a function
with the ``SV_Position`` / ``SV_Target`` semantics.

Entries whose preprocessed source differs - a source testing
``PUIKIT_SCREEN`` or ``PUIKIT_PASS_<entry>`` - are translated once per
distinct set of those defines: a namespace each in MSL, a program each in HLSL.
"""

from __future__ import annotations

import re

# --- shared front end ------------------------------------------------------------

_DEFINES_SEEN = ("PUIKIT_SCREEN", "PUIKIT_MESH", "PUIKIT_VERTEX_STAGE", "PUIKIT_ENTRY")

_UNIFORMS = (("float2", "resolution"), ("float", "time"), ("float", "opacity"),
             ("float4", "ink"), ("float4", "backdrop"), ("float", "seed"),
             ("float", "seed_prev"), ("float", "seed_mix"), ("float", "pixel_scale"))

_SCALARS = ("float", "int", "uint", "bool")


def _strip_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", lambda m: "\n" * m.group(0).count("\n"), text, flags=re.S)
    return re.sub(r"//[^\n]*", "", text)


def _split_args(text: str, start: int) -> "tuple[list[str], int]":
    """The comma-separated arguments of the bracket at ``start`` and the index
    just past its closing bracket."""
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
                last = "".join(cur).strip()
                if last or args:
                    args.append(last)
                return args, i + 1
            cur.append(c)
        elif c == "," and depth == 1:
            args.append("".join(cur).strip())
            cur = []
        else:
            cur.append(c)
        i += 1
    raise ValueError("unbalanced brackets")


def _calls(text: str, pattern: str, build) -> str:
    """Replace every call matching ``pattern`` (a regex ending at its ``(``)
    with ``build(match, args)``. Right to left, so a call nested in another's
    arguments is rewritten first and no output is scanned again."""
    for m in reversed(list(re.finditer(pattern, text))):
        args, end = _split_args(text, m.end() - 1)
        text = text[:m.start()] + build(m, args) + text[end:]
    return text


def _eval_condition(expr: str, macros: "dict[str, str]") -> bool:
    expr = re.sub(r"\bdefined\s*\(\s*(\w+)\s*\)|\bdefined\s+(\w+)",
                  lambda m: "1" if (m.group(1) or m.group(2)) in macros else "0", expr)
    for _ in range(8):
        if not re.search(r"\b[A-Za-z_]\w*\b", expr):
            break
        expr = re.sub(r"\b[A-Za-z_]\w*\b",
                      lambda m: f"({macros[m.group(0)] or '1'})" if m.group(0) in macros else "0",
                      expr)
    expr = re.sub(r"(\d)[uU]\b", r"\1", expr)
    expr = expr.replace("&&", " and ").replace("||", " or ")
    expr = re.sub(r"!(?!=)", " not ", expr)
    try:
        return bool(eval(expr, {"__builtins__": {}}, {}))  # noqa: S307 - digits and operators only
    except Exception as e:
        raise ValueError(f"cannot evaluate #if {expr!r}: {e}") from None


def preprocess(text: str, defines: "dict[str, str]") -> str:
    """``text`` with its conditionals resolved under ``defines``; ``#define``
    and ``#undef`` lines that survive stay, for the target's own preprocessor."""
    macros = dict(defines)
    out: "list[str]" = []
    stack: "list[tuple[bool, bool]]" = []     # (this branch live, some branch taken)
    live = True
    lines = text.replace("\\\n", " ").split("\n")
    for line in lines:
        s = line.strip()
        m = re.match(r"#\s*(\w+)\s*(.*)", s)
        if not m:
            out.append(line if live else "")
            continue
        word, rest = m.group(1), m.group(2).strip()
        if word in ("if", "ifdef", "ifndef"):
            if word == "ifdef":
                cond = rest.split()[0] in macros
            elif word == "ifndef":
                cond = rest.split()[0] not in macros
            else:
                cond = live and _eval_condition(rest, macros)
            stack.append((live, cond))
            live = live and cond
        elif word == "elif":
            parent, taken = stack[-1]
            cond = parent and not taken and _eval_condition(rest, macros)
            stack[-1] = (parent, taken or cond)
            live = parent and cond
        elif word == "else":
            parent, taken = stack[-1]
            live = parent and not taken
            stack[-1] = (parent, True)
        elif word == "endif":
            live = stack.pop()[0]
        elif not live:
            pass
        elif word == "define":
            d = re.match(r"(\w+)(\([^)]*\))?\s*(.*)", rest)
            if d:
                macros[d.group(1)] = "" if d.group(2) else d.group(3).strip()
            out.append(s)
        elif word == "undef":
            macros.pop(rest.split()[0], None)
            out.append(s)
        elif word in ("version", "extension", "pragma", "line"):
            pass
        else:
            out.append(s)
        if word in ("if", "ifdef", "ifndef", "elif", "else", "endif"):
            out.append("")
    if stack:
        raise ValueError("unterminated #if")
    return "\n".join(out)


def _split_top(text: str) -> "list[str]":
    """Top-level items: directives, declarations (to their ``;``), struct
    definitions, function definitions."""
    items: "list[str]" = []
    i, n, start, depth = 0, len(text), 0, 0
    while i < n:
        c = text[i]
        if depth == 0 and c == "#" and not text[start:i].strip():
            j = text.find("\n", i)
            j = n if j < 0 else j
            items.append(text[i:j].strip())
            i = start = j
            continue
        if c in "({[":
            depth += 1
        elif c in ")}]":
            depth -= 1
            if depth == 0 and c == "}":
                chunk = text[start:i + 1]
                if not re.match(r"\s*struct\b", chunk) and not re.search(r"=\s*\{?\s*$", chunk[:chunk.find("{")]):
                    items.append(chunk.strip())
                    start = i + 1
        elif c == ";" and depth == 0:
            items.append(text[start:i + 1].strip())
            start = i + 1
        i += 1
    if text[start:].strip():
        raise ValueError(f"unterminated declaration: {text[start:].strip()[:60]!r}")
    return [s for s in items if s]


class _Item:
    __slots__ = ("kind", "text", "name", "extra")

    def __init__(self, kind: str, text: str, name: str = "", extra=None) -> None:
        self.kind, self.text, self.name, self.extra = kind, text, name, extra


_QUALIFIERS = r"\b(?:highp|mediump|lowp|precise|invariant)\s+"


def _classify(items: "list[str]") -> "list[_Item]":
    out: "list[_Item]" = []
    for s in items:
        if s.startswith("#"):
            out.append(_Item("directive", s))
            continue
        s = re.sub(_QUALIFIERS, "", s)
        if re.match(r"precision\b", s):
            continue
        m = re.match(r"uniform\s+(sampler2D|sampler3D)\s+(\w+)\s*;$", s)
        if m:
            out.append(_Item("sampler", s, m.group(2), m.group(1)))
            continue
        if re.match(r"uniform\b", s):
            raise ValueError(f"only samplers may be declared uniform: {s!r}")
        m = re.match(r"struct\s+(\w+)\s*\{(.*)\}\s*;$", s, re.S)
        if m:
            out.append(_Item("struct", s, m.group(1), m.group(2)))
            continue
        if re.match(r"(?:flat\s+|smooth\s+)?(?:in|out)\s+\w+\s+\w+", s) and s.endswith(";"):
            out.append(_Item("varying", s))
            continue
        if re.match(r"const\b", s):
            out.append(_Item("const", s))
            continue
        if s.endswith("}"):
            m = re.match(r"([\w\[\]]+)\s+(\w+)\s*\(", s)
            if not m:
                raise ValueError(f"cannot read the function {s[:60]!r}")
            out.append(_Item("function", s, m.group(2)))
            continue
        if re.match(r"[\w\[\]]+\s+\w+\s*\([^=]*\)\s*;$", s):
            continue                              # a prototype
        out.append(_Item("global", s))
    return out


def _rename(text: str, reserved: "frozenset[str]", suffix: str = "_") -> str:
    """Identifiers of the source that the target reserves, renamed."""
    found = set(re.findall(r"\b[A-Za-z_]\w*\b", text)) & reserved
    for name in found:
        text = re.sub(r"\b" + name + r"\b", name + suffix, text)
    return text


def _types(text: str, matrices: bool) -> str:
    text = re.sub(r"\bvec([234])\b", r"float\1", text)
    text = re.sub(r"\bivec([234])\b", r"int\1", text)
    text = re.sub(r"\buvec([234])\b", r"uint\1", text)
    text = re.sub(r"\bbvec([234])\b", r"bool\1", text)
    if re.search(r"\bmat[234]", text):
        if not matrices:
            raise ValueError("matrices do not translate to HLSL (see puikit._glsl_dialects)")
        text = re.sub(r"\bmat([234])x([234])\b", r"float\1x\2", text)
        text = re.sub(r"\bmat([234])\b", r"float\1x\1", text)
    return text


def _groups(source: str, entries: "list[tuple[str, bool]]") -> "list[tuple[dict, list[str]]]":
    """Entries sharing the defines their source tests: [(defines, entries)]."""
    groups: "dict[tuple, tuple[dict, list[str]]]" = {}
    for entry, screen in entries:
        defines: "dict[str, str]" = {}
        if f"PUIKIT_PASS_{entry}" in source:
            defines[f"PUIKIT_PASS_{entry}"] = "1"
        if screen and "PUIKIT_SCREEN" in source:
            defines["PUIKIT_SCREEN"] = "1"
        if "PUIKIT_ENTRY" in source:
            defines["PUIKIT_ENTRY"] = entry
        key = tuple(sorted(defines.items()))
        groups.setdefault(key, (defines, []))[1].append(entry)
    return list(groups.values())


def _front(source: str, defines: "dict[str, str]", reserved: "frozenset[str]") -> "list[_Item]":
    text = _strip_comments(source)
    if re.search(r"\bpkx_\w", text):
        raise ValueError("identifiers starting pkx_ are reserved for the translation")
    text = preprocess(text, defines)
    text = _rename(text, reserved)
    if "gl_" in text and re.search(r"\bgl_\w+", text):
        raise ValueError(f"{re.search(r'gl_[A-Za-z]+', text).group(0)} does not translate")
    return _classify(_split_top(text))


def _intrinsics(text: str, table) -> str:
    for a, b in table:
        text = re.sub(a, b, text)
    return text


_COMPARE = (("lessThanEqual", "<="), ("greaterThanEqual", ">="), ("lessThan", "<"),
            ("greaterThan", ">"), ("notEqual", "!="), ("equal", "=="))


def _common_calls(text: str, atan2: str, mod: str) -> str:
    text = _calls(text, r"\batan\s*\(",
                  lambda m, a: f"{atan2}({a[0]}, {a[1]})" if len(a) == 2 else f"pkx_atan1({a[0]})")
    text = text.replace("pkx_atan1(", "atan(")
    text = re.sub(r"\bmod\s*\(", mod + "(", text)
    for name, op in _COMPARE:
        text = _calls(text, r"\b" + name + r"\s*\(", lambda m, a, op=op: f"(({a[0]}) {op} ({a[1]}))")
    return text


# --- MSL ---------------------------------------------------------------------------

_MSL_RESERVED = frozenset("""
half sampler kernel vertex fragment device constant thread threadgroup array this class
template typename namespace using new delete operator public private protected virtual
friend explicit auto union enum char short long signed unsigned static extern register
typedef goto sizeof try catch throw mutable volatile default constexpr decltype nullptr
alignas alignof noexcept static_assert thread_local typeid wchar_t level bias gradient2d
gradient3d min_lod_clamp access metal as_type stage_in size_t ptrdiff_t uchar ushort ulong
texture2d texture3d simd fast saturate fmod rcp mad log10 rsqrt dfdx dfdy atan2
popcount rint discard_fragment select fma Scene
""".split())

_MSL_INTRINSICS = (
    (r"\binversesqrt\s*\(", "rsqrt("),
    (r"\bdFdx\s*\(", "dfdx("),
    (r"\bdFdy\s*\(", "dfdy("),
    (r"\bbitCount\s*\(", "popcount("),
    (r"\broundEven\s*\(", "rint("),
    (r"\bdiscard\b", "discard_fragment()"),
    (r"\bPUIKIT_(?:LOOP|UNROLL|BRANCH)\b\s*", ""),
)

_MSL_HELPERS = """\
template <typename T, typename U> inline T pkx_mod(T a, U b) { return a - b * floor(a / b); }
"""

_BITCASTS = {"floatBitsToUint": "uint", "floatBitsToInt": "int",
             "uintBitsToFloat": "float", "intBitsToFloat": "float"}


def _msl_bitcasts(text: str) -> str:
    # Scalar and vector: as_type<T>(x) needs T, and decltype gives the width.
    for name, base in _BITCASTS.items():
        text = _calls(text, r"\b" + name + r"\s*\(",
                      lambda m, a, base=base: f"pkx_bitcast_{base}({a[0]})")
    return text


_MSL_BITCAST_HELPERS = "\n".join(
    f"inline {base} pkx_bitcast_{base}({src} x) {{ return as_type<{base}>(x); }}\n" + "\n".join(
        f"inline {base}{n} pkx_bitcast_{base}({src}{n} x) {{ return as_type<{base}{n}>(x); }}"
        for n in (2, 3, 4))
    for base, srcs in (("uint", ("float",)), ("int", ("float",)), ("float", ("uint", "int")))
    for src in srcs) + "\n"


def _msl_arrays(text: str, typenames: str) -> str:
    """``T name[N]`` -> ``array<T, N> name``; ``T[N](...)`` -> ``array<T, N>{...}``."""
    def ctor(m, a):
        size = m.group(2).strip() or str(len(a))
        return f"array<{m.group(1)}, {size}>{{{', '.join(a)}}}"
    text = _calls(text, r"\b(" + typenames + r")\s*\[\s*(\w*)\s*\]\s*\(", ctor)
    return re.sub(r"\b(" + typenames + r")\s+(\w+)\s*\[\s*([^\]]+?)\s*\]",
                  r"array<\1, \3> \2", text)


def _msl_params(params: str, typenames: str, samplers: "dict[str, str]") -> str:
    out = []
    for p in _split_args("(" + params + ")", 0)[0]:
        p = _types(re.sub(r"\bconst\s+", "", p.strip()), True)
        if not p or p == "void":
            continue
        m = re.match(r"(inout|out|in)\s+(.*)", p)
        qual, p = (m.group(1), m.group(2)) if m else ("in", p)
        sm = re.match(r"(sampler2D|sampler3D)\s+(\w+)$", p)
        if sm:
            samplers[sm.group(2)] = sm.group(1)
            tex = "texture2d<float>" if sm.group(1) == "sampler2D" else "texture3d<float>"
            out.append(f"{tex} {sm.group(2)}, sampler {sm.group(2)}_smp")
            continue
        am = re.match(r"(\w+)\s+(\w+)\s*\[\s*([^\]]+?)\s*\]$", p)
        if am:
            p = f"array<{am.group(1)}, {am.group(3)}> {am.group(2)}"
        if qual in ("out", "inout"):
            m = re.match(r"(.*\S)\s+(\w+)$", p)
            p = f"thread {m.group(1)} &{m.group(2)}"
        out.append(p)
    return ", ".join(out)


def _texture_calls_msl(text: str, samplers: "dict[str, str]") -> str:
    def obj(a0):
        name = a0.strip()
        if name not in samplers:
            raise ValueError(f"texture lookup on {name!r}, not a sampler the source declares")
        return name, samplers[name] == "sampler3D"

    def fetch(m, a):
        name, is3d = obj(a[0])
        coord = "uint3" if is3d else "uint2"
        lod = a[2] if len(a) > 2 else "0"
        return f"{name}.read({coord}({a[1]}), uint({lod}))"

    def size(m, a):
        name, is3d = obj(a[0])
        lod = f"uint({a[1]})" if len(a) > 1 else "0"
        dims = ["get_width", "get_height"] + (["get_depth"] if is3d else [])
        return f"int{len(dims)}(" + ", ".join(f"int({name}.{d}({lod}))" for d in dims) + ")"

    def lod(m, a):
        name, _ = obj(a[0])
        return f"{name}.sample({name}_smp, {a[1]}, level({a[2]}))"

    def grad(m, a):
        name, is3d = obj(a[0])
        g = "gradient3d" if is3d else "gradient2d"
        return f"{name}.sample({name}_smp, {a[1]}, {g}({a[2]}, {a[3]}))"

    def sample(m, a):
        name, _ = obj(a[0])
        extra = f", bias({a[2]})" if len(a) > 2 else ""
        return f"{name}.sample({name}_smp, {a[1]}{extra})"

    text = _calls(text, r"\btexelFetch\s*\(", fetch)
    text = _calls(text, r"\btextureSize\s*\(", size)
    text = _calls(text, r"\btextureLod\s*\(", lod)
    text = _calls(text, r"\btextureGrad\s*\(", grad)
    text = _calls(text, r"\btexture\s*\(", sample)
    # A sampler passed on to a helper takes its sampler state along.
    for name in samplers:
        text = re.sub(r"\b" + name + r"\b(?!\s*\.)(?=\s*[,)])", f"{name}, {name}_smp", text)
    return text


def _msl_expr(text: str, typenames: str, structs: "list[str]", samplers: "dict[str, str]") -> str:
    text = _types(text, True)
    text = _msl_arrays(text, typenames)
    for s in structs:
        text = _calls(text, r"\b" + s + r"\s*\(", lambda m, a, s=s: f"{s}{{{', '.join(a)}}}")
    text = _intrinsics(text, _MSL_INTRINSICS)
    text = _common_calls(text, "atan2", "pkx_mod")
    text = _msl_bitcasts(text)
    return _texture_calls_msl(text, samplers)


def _typenames(structs: "list[str]") -> str:
    base = ["float[234]?(?:x[234])?", "int[234]?", "uint[234]?", "bool[234]?"]
    return "|".join(base + [re.escape(s) for s in structs])


def _reach(items: "list[_Item]", entries: "list[str]") -> "set[str]":
    """The functions and macros ``entries`` use, directly or not (themselves
    included)."""
    bodies: "dict[str, set[str]]" = {}
    for it in items:
        if it.kind == "function":
            bodies.setdefault(it.name, set()).update(re.findall(r"\b[A-Za-z_]\w*\b", it.text))
        elif it.kind == "directive":
            m = re.match(r"#\s*define\s+(\w+)(.*)", it.text)
            if m:
                bodies.setdefault(m.group(1), set()).update(
                    re.findall(r"\b[A-Za-z_]\w*\b", m.group(2)))
    seen, todo = set(), [e for e in entries if e in bodies]
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        todo += [n for n in bodies[name] if n in bodies and n not in seen]
    return seen


def _sampler_slot(name: str) -> int:
    m = re.match(r"puikit_s(\d+)_", name)
    if not m:
        raise ValueError(f"sampler {name!r} is not named puikit_s<N>_...")
    return int(m.group(1))


def _msl_namespace(items: "list[_Item]", defines: "dict[str, str]", ns: str,
                   keep: "set[str]", used: "dict[str, str]") -> str:
    """One namespace: the source's constants and types, and a ``Scene`` with
    the functions in ``keep`` and the samplers in ``used``."""
    structs = [it.name for it in items if it.kind == "struct"]
    typenames = _typenames(structs)
    samplers = {it.name: it.extra for it in items if it.kind == "sampler"}
    outside, members, functions = [], [], []
    for it in items:
        if it.kind == "directive":
            outside.append(_msl_expr(it.text, typenames, structs, samplers)
                           if it.text.startswith("#define") else it.text)
        elif it.kind == "struct":
            outside.append(_msl_expr(it.text, typenames, structs, {}))
        elif it.kind == "const":
            body = _msl_expr(it.text, typenames, structs, {})
            outside.append(re.sub(r"^const\b", "constant", body))
        elif it.kind == "varying":
            raise ValueError("varyings (geometry passes) do not translate to MSL yet")
        elif it.kind == "global":
            body = _msl_expr(it.text, typenames, structs, samplers).rstrip(";").strip()
            members.append(body + ";" if "=" in body else body + " = {};")
        elif it.kind == "function" and it.name in keep:
            local = dict(samplers)
            head, rest = it.text.split("(", 1)
            _params, end = _split_args("(" + rest, 0)
            params_text = "(" + rest
            new_params = _msl_params(params_text[1:end - 1], typenames, local)
            body = params_text[end:]
            ret = _msl_expr(head, typenames, structs, {})
            functions.append(f"{ret}({new_params}){_msl_expr(body, typenames, structs, local)}")
    head = [f"{t} {n};" for t, n in _UNIFORMS]
    head += ["float4 pass_params;", "float4 pass_target;", "constant float4 *pass_inputs;"]
    for name, kind in used.items():
        tex = "texture2d<float>" if kind == "sampler2D" else "texture3d<float>"
        head += [f"{tex} {name};", f"sampler {name}_smp;"]
    lines = [f"namespace {ns} {{"]
    lines += [f"#define {k} {v}" for k, v in defines.items()]
    lines += outside
    lines.append("struct Scene {")
    lines += ["    " + h for h in head + members]
    lines += functions
    lines.append("};")
    lines += [f"#undef {k}" for k in defines]
    lines.append("}")
    return "\n".join(lines)


def msl_from_glsl(source: str, entries: "list[tuple[str, bool]]", graph: bool) -> str:
    """``source`` (``Shader.source_glsl``) as MSL to follow
    :data:`~puikit.background.SHADER_PRELUDE`: a ``fragment`` function per
    entry of ``entries`` ((name, draws to the screen)). ``graph``: the pass
    form (entries take ``vec4 pos``; a shader with passes or textures), else
    the single-pass form (``puikit_bg_fragment(vec2 pos)``).

    Each namespace holds only the functions its entries reach, and the
    samplers those read: passes that read a 2D and a 3D texture at one slot
    (each binding only its own) then never meet in one ``Scene``."""
    parts = [_MSL_HELPERS + _MSL_BITCAST_HELPERS]
    k = 0
    for defines, names in _groups(source, entries):
        items = _front(source, defines, _MSL_RESERVED)
        samplers = {it.name: it.extra for it in items if it.kind == "sampler"}
        bodies: "dict[str, str]" = {}
        for it in items:
            if it.kind == "function":
                bodies[it.name] = bodies.get(it.name, "") + it.text
            elif it.kind == "directive" and re.match(r"#\s*define\s+(\w+)", it.text):
                macro = re.match(r"#\s*define\s+(\w+)", it.text).group(1)
                bodies[macro] = bodies.get(macro, "") + it.text
        missing = [n for n in names if n not in bodies]
        if missing:
            raise ValueError(f"the source does not define {missing[0]}()")
        # Entries reading the same samplers share a namespace.
        subgroups: "dict[tuple, tuple[set[str], list[str]]]" = {}
        for entry in names:
            reach = _reach(items, [entry])
            words = set()
            for f in reach:
                words.update(re.findall(r"\b\w+\b", bodies[f]))
            used = tuple(sorted(n for n in samplers if n in words))
            sub = subgroups.setdefault(used, (set(), []))
            sub[0].update(reach)
            sub[1].append(entry)
        for used_names, (keep, sub_entries) in subgroups.items():
            ns = f"pkx_g{k}"
            k += 1
            used = {n: samplers[n] for n in used_names}
            parts.append(_msl_namespace(items, defines, ns, keep, used))
            slots: "dict[int, str]" = {}
            for name, kind in used.items():
                slot = _sampler_slot(name)
                if slots.get(slot, kind) != kind:
                    raise ValueError(f"slot {slot} holds both a 2D and a 3D sampler in one pass")
                slots[slot] = kind
            for entry in sub_entries:
                args = ["float4 pos [[position]]", "constant BackgroundUniforms &u [[buffer(0)]]"]
                if graph:
                    args.append("constant PassUniforms &p [[buffer(1)]]")
                for slot, kind in sorted(slots.items()):
                    tex = "texture2d<float>" if kind == "sampler2D" else "texture3d<float>"
                    args += [f"{tex} pkx_t{slot} [[texture({slot})]]",
                             f"sampler pkx_s{slot} [[sampler({slot})]]"]
                init = [f"u.{n}" for _t, n in _UNIFORMS]
                init += (["p.params", "p.target", "p.inputs"] if graph
                         else ["float4(0.0)", "float4(0.0)", "nullptr"])
                for name in used:
                    slot = _sampler_slot(name)
                    init += [f"pkx_t{slot}", f"pkx_s{slot}"]
                call = "pos" if graph else "pos.xy"
                parts.append(f"fragment float4 {entry}({', '.join(args)}) {{\n"
                             f"    {ns}::Scene s{{{', '.join(init)}}};\n"
                             f"    return s.{entry}({call});\n}}")
    return "\n".join(parts) + "\n"


# --- HLSL --------------------------------------------------------------------------

_HLSL_RESERVED = frozenset("""
sample line point triangle lineadj triangleadj linear centroid noperspective
nointerpolation packoffset register snorm unorm string Texture vector matrix half
dword static extern shared groupshared volatile row_major column_major technique
technique10 technique11 compile sampler SamplerState SamplerComparisonState cbuffer tbuffer
inline export globallycoherent min16float min10float min16int min12int min16uint
asm decl pixelfragment vertexfragment stateblock stateblock_state compile_fragment fxgroup
interface class typedef namespace template unsigned lerp frac saturate rcp mad log10
rsqrt ddx ddy ddx_coarse ddy_coarse mul sincos asuint asint asfloat countbits clip fmod
atan2 noise lit dst Texture1D Texture2D Texture3D TextureCube RWTexture2D Buffer
""".split())

_HLSL_INTRINSICS = (
    (r"\bmix\s*\(", "lerp("),
    (r"\bfract\s*\(", "frac("),
    (r"\binversesqrt\s*\(", "rsqrt("),
    (r"\bdFdx\s*\(", "ddx("),
    (r"\bdFdy\s*\(", "ddy("),
    (r"\bfloatBitsToUint\s*\(", "asuint("),
    (r"\bfloatBitsToInt\s*\(", "asint("),
    (r"\buintBitsToFloat\s*\(", "asfloat("),
    (r"\bintBitsToFloat\s*\(", "asfloat("),
    (r"\bbitCount\s*\(", "countbits("),
    (r"\broundEven\s*\(", "round("),
    (r"\bPUIKIT_LOOP\b", "[loop]"),
    (r"\bPUIKIT_UNROLL\b", "[unroll]"),
    (r"\bPUIKIT_BRANCH\b", "[branch]"),
)

_FLOATS = ("float", "float2", "float3", "float4")


def _hlsl_helpers() -> str:
    lines = []
    for t in _FLOATS:
        lines.append(f"{t} pkx_mod({t} a, {t} b) {{ return a - b * floor(a / b); }}")
        if t != "float":
            lines.append(f"{t} pkx_mod({t} a, float b) {{ return a - b * floor(a / b); }}")
    lines.append("int2 pkx_size(Texture2D<float4> t, SamplerState s, int lod) { uint w, h, l; "
                 "t.GetDimensions(uint(lod), w, h, l); return int2(w, h); }")
    lines.append("int3 pkx_size(Texture3D<float4> t, SamplerState s, int lod) { uint w, h, d, l; "
                 "t.GetDimensions(uint(lod), w, h, d, l); return int3(w, h, d); }")
    return "\n".join(lines) + "\n"


def _texture_calls_hlsl(text: str, samplers: "dict[str, str]") -> str:
    def obj(a0):
        name = a0.strip()
        if name not in samplers:
            raise ValueError(f"texture lookup on {name!r}, not a sampler the source declares")
        return name, samplers[name] == "sampler3D"

    def fetch(m, a):
        name, is3d = obj(a[0])
        lod = a[2] if len(a) > 2 else "0"
        return f"{name}.Load(int{4 if is3d else 3}({a[1]}, {lod}))"

    text = _calls(text, r"\btexelFetch\s*\(", fetch)
    text = _calls(text, r"\btextureSize\s*\(",
                  lambda m, a: f"pkx_size({obj(a[0])[0]}, {a[1] if len(a) > 1 else '0'})")
    text = _calls(text, r"\btextureLod\s*\(",
                  lambda m, a: f"{obj(a[0])[0]}.SampleLevel({a[0]}_smp, {a[1]}, {a[2]})")
    text = _calls(text, r"\btextureGrad\s*\(",
                  lambda m, a: f"{obj(a[0])[0]}.SampleGrad({a[0]}_smp, {a[1]}, {a[2]}, {a[3]})")
    text = _calls(text, r"\btexture\s*\(",
                  lambda m, a: f"{obj(a[0])[0]}.Sample({a[0]}_smp, {a[1]})" if len(a) == 2
                  else f"{obj(a[0])[0]}.SampleBias({a[0]}_smp, {a[1]}, {a[2]})")
    for name in samplers:
        text = re.sub(r"\b" + name + r"\b(?!\s*\.)(?=\s*[,)])", f"{name}, {name}_smp", text)
    return text


def _hlsl_splats(text: str) -> str:
    """``float3(x)`` with one argument: HLSL constructors want every component,
    and a cast splats a scalar (or truncates a vector) as GLSL's does."""
    def one(m, a):
        if len(a) == 1:
            return f"(({m.group(1)})({a[0]}))"
        return f"{m.group(1)}({', '.join(a)})"
    return _calls(text, r"\b((?:float|int|uint|bool)[234])\s*\(", one)


def _hlsl_expr(text: str, structs: "list[str]", samplers: "dict[str, str]") -> str:
    text = _types(text, False)
    text = _hlsl_splats(text)
    for s in structs:
        text = re.sub(r"\b" + s + r"\s*\(", f"pkx_make_{s}(", text)
    text = _intrinsics(text, _HLSL_INTRINSICS)
    text = _common_calls(text, "atan2", "pkx_mod")
    return _texture_calls_hlsl(text, samplers)


def _hlsl_array_init(text: str, typenames: str) -> str:
    """``= T[N](...)`` in a declaration -> ``= {...}``."""
    text = _calls(text, r"=\s*(?:" + typenames + r")\s*\[\s*\w*\s*\]\s*\(",
                  lambda m, a: "= {" + ", ".join(a) + "}")
    if re.search(r"\b(?:" + typenames + r")\s*\[\s*\w*\s*\]\s*\(", text):
        raise ValueError("an array constructor outside a declaration does not translate to HLSL")
    return text


def _hlsl_struct_maker(name: str, body: str) -> str:
    fields = []
    for decl in body.split(";"):
        decl = decl.strip()
        if not decl:
            continue
        m = re.match(r"(\w+)\s+(.*)", decl)
        for var in m.group(2).split(","):
            var = var.strip()
            vm = re.match(r"(\w+)\s*(\[[^\]]*\])?", var)
            fields.append((m.group(1), vm.group(1), vm.group(2) or ""))
    params = ", ".join(f"{t} {n}{a}" for t, n, a in fields)
    sets = " ".join(f"pkx_r.{n} = {n};" for _t, n, _a in fields)
    return f"{name} pkx_make_{name}({params}) {{ {name} pkx_r; {sets} return pkx_r; }}"


def _hlsl_group(source: str, defines: "dict[str, str]", entries: "list[str]", graph: bool) -> str:
    items = _front(source, defines, _HLSL_RESERVED)
    structs = [it.name for it in items if it.kind == "struct"]
    typenames = _typenames(structs)
    samplers = {it.name: it.extra for it in items if it.kind == "sampler"}
    out = [_hlsl_helpers()]
    out += [f"#define {k} {v}" for k, v in defines.items()]
    for it in items:
        if it.kind == "directive":
            out.append(_hlsl_expr(it.text, structs, samplers)
                       if it.text.startswith("#define") else it.text)
        elif it.kind == "sampler":
            slot = re.match(r"puikit_s(\d+)_", it.name)
            if not slot:
                raise ValueError(f"sampler {it.name!r} is not named puikit_s<N>_...")
            tex = "Texture2D<float4>" if it.extra == "sampler2D" else "Texture3D<float4>"
            out.append(f"{tex} {it.name} : register(t{slot.group(1)});")
            out.append(f"SamplerState {it.name}_smp : register(s{slot.group(1)});")
        elif it.kind == "struct":
            text = _hlsl_expr(it.text, structs, {})
            out.append(text)
            out.append(_hlsl_struct_maker(it.name, _types(it.extra, False)))
        elif it.kind == "const":
            text = _hlsl_array_init(_hlsl_expr(it.text, structs, {}), typenames)
            out.append("static " + text)
        elif it.kind == "varying":
            raise ValueError("varyings (geometry passes) do not translate to HLSL yet")
        elif it.kind == "global":
            text = _hlsl_array_init(_hlsl_expr(it.text, structs, samplers), typenames)
            out.append("static " + text)
        elif it.kind == "function":
            local = dict(samplers)
            head, rest = it.text.split("(", 1)
            params, end = _split_args("(" + rest, 0)
            new_params = []
            for p in params:
                sm = re.match(r"(?:in\s+)?(sampler2D|sampler3D)\s+(\w+)$", p.strip())
                if sm:
                    local[sm.group(2)] = sm.group(1)
                    tex = "Texture2D<float4>" if sm.group(1) == "sampler2D" else "Texture3D<float4>"
                    new_params.append(f"{tex} {sm.group(2)}, SamplerState {sm.group(2)}_smp")
                elif p.strip() and p.strip() != "void":
                    new_params.append(_types(p, False))
            body = ("(" + rest)[end:]
            name = it.name
            if name in entries:
                head = head[:head.rindex(name)] + "pkx_entry_" + name
            body = _hlsl_array_init(_hlsl_expr(body, structs, local), typenames)
            out.append(f"{_types(head, False)}({', '.join(new_params)}){body}")
    for entry in entries:
        call = "pos" if graph else "pos.xy"
        out.append(f"float4 {entry}(float4 pos : SV_Position) : SV_Target {{ "
                   f"return pkx_entry_{entry}({call}); }}")
    return "\n".join(out) + "\n"


def hlsl_from_glsl(source: str, entries: "list[tuple[str, bool]]", graph: bool) -> "dict[str, str]":
    """``source`` (``Shader.source_glsl``) as HLSL to follow the Direct3D
    ``HLSL_PRELUDE``: {entry: program}, entries sharing a program when their
    preprocessed source is the same. ``entries`` and ``graph`` as for
    :func:`msl_from_glsl`."""
    out: "dict[str, str]" = {}
    for defines, names in _groups(source, entries):
        text = _hlsl_group(source, defines, names, graph)
        for name in names:
            out[name] = text
    return out
