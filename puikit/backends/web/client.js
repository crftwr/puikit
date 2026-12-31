/* PuiKit web backend — browser client.
 *
 * A dumb pixel replayer plus an input reporter. The Python backend does all the
 * base-unit -> pixel math and font resolution, so every frame is a flat list of
 * ops in CSS pixels with ready-made CSS font/color strings; this file only
 * paints them onto a <canvas> and streams normalized input back. Nothing here
 * knows what a widget, a base unit, or a layout is.
 */
"use strict";

(function () {
  const canvas = document.getElementById("screen");
  const ctx = canvas.getContext("2d");
  let dpr = window.devicePixelRatio || 1;
  const images = new Map(); // asset id -> HTMLImageElement
  let lastFrame = null; // the latest frame, redrawn when an image it uses arrives
  let clipDepth = 0;
  // A hidden <input> owns IME composition while a text field is focused; while
  // it does, the window-level key handler stands down (see keydown below).
  let ime = null;
  let imeActive = false;
  let shuttingDown = false;
  // Set on every UI render so the post-effect pass re-uploads the UI canvas as
  // a texture only when it actually changed (its own clock still runs each frame).
  let fxUiDirty = true;
  // PostEffect.drop_shadow: a soft shadow under the text only (not the fills),
  // down and to the right, as the macOS backend draws it. Null for none.
  let textShadow = null;
  function setDropShadow(strength) {
    if (!(strength > 0)) { textShadow = null; } else {
      const depth = 0.6 + strength * 1.4; // CSS px
      textShadow = {
        color: "rgba(0,0,0," + Math.min(0.6, 0.2 + strength * 0.45) + ")",
        blur: Math.max(0.1, strength * 1.6), dx: depth * 0.5, dy: depth,
      };
    }
    if (lastFrame) render(lastFrame);
  }
  // A canvas shadow is in device pixels, untouched by the transform.
  function applyTextShadow() {
    if (!textShadow) return false;
    ctx.save();
    ctx.shadowColor = textShadow.color;
    ctx.shadowBlur = textShadow.blur * dpr;
    ctx.shadowOffsetX = textShadow.dx * dpr;
    ctx.shadowOffsetY = textShadow.dy * dpr;
    return true;
  }

  // --- websocket ---------------------------------------------------------

  const wsURL = (location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/ws";
  let ws = null;

  function connect() {
    ws = new WebSocket(wsURL);
    ws.onopen = async () => {
      await preloadFonts();
      sendResize();
    };
    ws.onmessage = (ev) => {
      let msg;
      try {
        msg = JSON.parse(ev.data);
      } catch (e) {
        return;
      }
      dispatch(msg);
    };
    ws.onclose = () => {
      // The Python process went away (app quit or died). Try to close the tab,
      // else show an "exited" notice instead of a frozen last frame.
      ws = null;
      shutdown();
    };
  }

  function send(obj) {
    if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(obj));
  }

  async function preloadFonts() {
    if (!document.fonts) return;
    // Preload every declared face before the first frame so nothing is drawn (and
    // visually mismeasured) against an OS fallback while a face is still loading.
    // The CJK faces are large (~16 MB each) and optional: we eagerly load them
    // (no unicode-range lazy-load — the Python measurement assumes the real face
    // is present), and a missing file just rejects its load() and is skipped.
    const specs = [
      '400 16px "PuiMono"', '700 16px "PuiMono"',
      '400 16px "PuiSans"', '700 16px "PuiSans"',
      '400 16px "PuiMonoCJK"', '400 16px "PuiSansCJK"',
    ];
    try {
      await Promise.all(specs.map((s) => document.fonts.load(s).catch(() => {})));
    } catch (e) {
      /* fall back to whatever the browser has */
    }
  }

  // --- message dispatch --------------------------------------------------

  function dispatch(msg) {
    switch (msg.type) {
      case "defs":
        // Pieces of frames to come, kept until the server starts them over
        // (web_backend._frame_parts).
        if (msg.reset) pieces.clear();
        for (const [id, ops] of msg.defs) pieces.set(id, ops);
        break;
      case "frame":
        lastFrame = msg;
        render(msg);
        // The server sends the next frame once this one is drawn, the newest
        // it has by then (_web_server.send_frame).
        send({ type: "drawn" });
        break;
      case "asset": {
        // Only a URL comes down the socket; the image is fetched on its own
        // request, so a large one does not hold up the frames behind it.
        // decode() resolves once the picture is decoded (off the main thread in
        // current engines), so the first drawImage does not decode it inline.
        // The frame that referenced it was drawn without it: draw the latest
        // frame again now that it is here.
        const img = new Image();
        img.src = msg.url;
        img.decode().then(() => {
          images.set(msg.id, img);
          if (lastFrame) render(lastFrame);
        }, () => { /* unreadable: drawn as nothing, like before */ });
        break;
      }
      case "cursor":
        canvas.style.cursor = msg.shape || "default";
        break;
      case "open_url":
        window.open(msg.url, "_blank", "noopener");
        break;
      case "ime":
        handleIme(msg);
        break;
      case "shutdown":
        shutdown();
        break;
      case "background":
        if (msg.kind === "shader" || msg.kind === "graph" || msg.kind === "rgraph") bg.setShader(msg);
        else bg.clear();
        break;
      case "foreground":
        if (msg.kind === "shader" || msg.kind === "graph" || msg.kind === "rgraph") fg.setShader(msg);
        else fg.clear();
        break;
      case "scene_params":
        (msg.layer === "foreground" ? fg : bg).setParams(msg);
        break;
      case "budget":
        bg.setBudget(msg.background);
        fg.setBudget(msg.foreground);
        break;
      case "posteffect":
        setDropShadow(msg.on ? msg.drop_shadow || 0 : 0);
        if (msg.on && fx.composites(msg)) fx.setEffect(msg);
        else fx.clear();
        break;
    }
  }

  // The app has exited. Try to close the tab — browsers only allow this for a
  // tab a script opened, so a webbrowser-launched tab usually can't self-close —
  // and if it's still here a moment later, replace the frozen last frame with a
  // clear "exited" notice.
  function shutdown() {
    if (shuttingDown) return;
    shuttingDown = true;
    bg.clear();
    fx.clear();
    try {
      window.close();
    } catch (e) {
      /* ignore */
    }
    setTimeout(showExitNotice, 200);
  }

  function showExitNotice() {
    if (document.getElementById("exit-notice")) return;
    const d = document.createElement("div");
    d.id = "exit-notice";
    d.textContent = "Application closed — you can close this tab.";
    Object.assign(d.style, {
      position: "fixed", inset: "0", display: "flex",
      alignItems: "center", justifyContent: "center",
      background: "#181818", color: "#9aa0a6",
      font: '15px -apple-system, system-ui, sans-serif', zIndex: "10",
    });
    document.body.appendChild(d);
  }

  // --- rendering ---------------------------------------------------------

  function resetClips() {
    while (clipDepth > 0) {
      ctx.restore();
      clipDepth--;
    }
  }

  // A frame's pieces, by id (web_backend._frame_parts): a frame is a list of
  // them, each placed moved down by its dy.
  const pieces = new Map();

  function paintPieces(msg) {
    const temp = new Map(msg.tdefs || []);
    let missing = false;
    for (const entry of msg.list) {
      const id = typeof entry === "number" ? entry : entry[0];
      const dy = typeof entry === "number" ? 0 : entry[1];
      const ops = id < 0 ? temp.get(id) : pieces.get(id);
      if (!ops) { missing = true; continue; }
      if (!dy) {
        for (let i = 0; i < ops.length; i++) paint(ops[i]);
        continue;
      }
      for (let i = 0; i < ops.length; i++) {
        const op = ops[i];
        if (op[0] === "clip") {
          // A clip saves the canvas state: moved by its rect, not the
          // transform, or the move would come back with its unclip.
          paint(["clip", op[1], op[2] + dy, op[3], op[4]]);
        } else {
          ctx.translate(0, dy);
          paint(op);
          ctx.translate(0, -dy);
        }
      }
    }
    if (missing) send({ type: "defs_missing" });
  }

  function render(msg) {
    const ops = msg.ops || [];
    // The CSS size this frame was laid out for (from the server). Size the
    // backing store to match it and clear+paint in one synchronous call, so the
    // canvas is never composited blank. Between frames the backing store keeps
    // the last bitmap, which the browser CSS-scales to the live window size —
    // that is what avoids a black flash while a resize's reflowed frame is in
    // flight (setting canvas.width/height at resize time would clear it).
    const fw = msg.w || window.innerWidth;
    const fh = msg.h || window.innerHeight;
    const bw = Math.max(1, Math.round(fw * dpr));
    const bh = Math.max(1, Math.round(fh * dpr));
    if (canvas.width !== bw || canvas.height !== bh) {
      canvas.width = bw;
      canvas.height = bh;
    }
    resetClips();
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, fw, fh);
    if (msg.list) paintPieces(msg);
    else for (let i = 0; i < ops.length; i++) paint(ops[i]);
    resetClips();
    fxUiDirty = true; // the UI changed; the post-effect pass should re-sample it
  }

  function roundRectPath(x, y, w, h, r) {
    if (r == null) r = Math.min(w, h) / 2; // pill / circle
    r = Math.max(0, Math.min(r, w / 2, h / 2));
    ctx.beginPath();
    if (ctx.roundRect) {
      ctx.roundRect(x, y, w, h, r);
    } else {
      ctx.moveTo(x + r, y);
      ctx.arcTo(x + w, y, x + w, y + h, r);
      ctx.arcTo(x + w, y + h, x, y + h, r);
      ctx.arcTo(x, y + h, x, y, r);
      ctx.arcTo(x, y, x + w, y, r);
      ctx.closePath();
    }
  }

  // Ink extents of a grid glyph, as [xOffsetFromDrawX, width], keyed by
  // "font\0glyph". This is the one measurement the Python side cannot make for
  // itself: the glyph may be drawn from the browser's own fallback stack, and
  // the font tables Python reads carry advances only, no ink. Cached because
  // measureText is not free and the same glyphs recur on every frame.
  const inkCache = new Map();

  function inkOf(text, font) {
    const key = font + " " + text;
    let ink = inkCache.get(key);
    if (ink === undefined) {
      const m = ctx.measureText(text); // caller has already set ctx.font
      const l = m.actualBoundingBoxLeft, r = m.actualBoundingBoxRight;
      // textAlign is "left", so actualBoundingBoxLeft measures LEFTWARD from
      // the draw x: the ink starts at -l and runs l + r wide. Older engines
      // report neither; there the glyph is simply left where it is.
      ink = (typeof l === "number" && typeof r === "number") ? [-l, l + r] : null;
      inkCache.set(key, ink);
    }
    return ink;
  }

  // Seat a solo grid glyph inside the cell the grid gives it. Placing it at its
  // own column keeps the *columns* right but not the glyph: it was drawn for
  // whatever box its face provides, which can be wider than one column, so its
  // ink would cross into the neighbour (U+2661 HEART is the visible case).
  //
  // Mirrors MacOSBackend._solo_fit, deliberately as the *smallest* correction
  // that works — where a glyph sits inside its box is usually designed and must
  // not be second-guessed. Ink that already fits is left exactly as drawn
  // (U+3002 IDEOGRAPHIC FULL STOP hugs the left of its em on purpose, and a CJK
  // ideograph's slack in a two-column slot is the face's own side bearing); ink
  // that overhangs an edge is nudged the minimum distance back inside; only ink
  // genuinely wider than the cell is scaled, horizontally, so the baseline and
  // every vertical metric stay exactly where they were.
  function seatGridCell(text, x, baseline, cellW, font) {
    const ink = inkOf(text, font);
    if (ink === null || ink[1] <= 0) { ctx.fillText(text, x, baseline); return; }
    const scale = ink[1] > cellW ? cellW / ink[1] : 1;
    const left = scale * ink[0];
    let shift = 0;
    if (left + scale * ink[1] > cellW) shift = cellW - (left + scale * ink[1]);
    if (left + shift < 0) shift = -left;
    if (scale === 1 && Math.abs(shift) < 0.01) { ctx.fillText(text, x, baseline); return; }
    // x -> scale*x + tX with tX = x*(1 - scale) + shift, composed so the ink
    // lands at x + left + shift. Vertical is untouched.
    ctx.save();
    ctx.translate(x + shift, 0);
    ctx.scale(scale, 1);
    ctx.translate(-x, 0);
    ctx.fillText(text, x, baseline);
    ctx.restore();
  }

  function paint(op) {
    const k = op[0];
    switch (k) {
      case "fill": {
        const [, x, y, w, h, color] = op;
        ctx.fillStyle = color;
        ctx.fillRect(x, y, w, h);
        break;
      }
      case "box": {
        const [, x, y, w, h, stroke, fill, lw] = op;
        if (fill) {
          ctx.fillStyle = fill;
          ctx.fillRect(x, y, w, h);
        }
        if (stroke) {
          ctx.strokeStyle = stroke;
          ctx.lineWidth = lw;
          // Inset by half a line so the 1px stroke stays inside the rect.
          ctx.strokeRect(x + lw / 2, y + lw / 2, w - lw, h - lw);
        }
        break;
      }
      case "rrect": {
        const [, x, y, w, h, radius, stroke, fill, lw] = op;
        roundRectPath(x, y, w, h, radius);
        if (fill) {
          ctx.fillStyle = fill;
          ctx.fill();
        }
        if (stroke) {
          ctx.strokeStyle = stroke;
          ctx.lineWidth = lw;
          ctx.stroke();
        }
        break;
      }
      case "check": {
        const [, x, y, w, h, color] = op;
        ctx.strokeStyle = color;
        ctx.lineWidth = Math.max(1.2, w * 0.12);
        ctx.lineCap = "round";
        ctx.lineJoin = "round";
        ctx.beginPath();
        ctx.moveTo(x + w * 0.22, y + h * 0.52);
        ctx.lineTo(x + w * 0.42, y + h * 0.72);
        ctx.lineTo(x + w * 0.78, y + h * 0.28);
        ctx.stroke();
        break;
      }
      case "chevron": {
        const [, x, y, w, h, expanded, color] = op;
        ctx.strokeStyle = color;
        ctx.lineWidth = Math.max(1.2, w * 0.12);
        ctx.lineCap = "round";
        ctx.lineJoin = "round";
        ctx.beginPath();
        if (expanded) {
          ctx.moveTo(x + w * 0.25, y + h * 0.4);
          ctx.lineTo(x + w * 0.5, y + h * 0.65);
          ctx.lineTo(x + w * 0.75, y + h * 0.4);
        } else {
          ctx.moveTo(x + w * 0.4, y + h * 0.25);
          ctx.lineTo(x + w * 0.65, y + h * 0.5);
          ctx.lineTo(x + w * 0.4, y + h * 0.75);
        }
        ctx.stroke();
        break;
      }
      case "polyline": {
        // The points: base64 of little-endian float32 pairs, px from (x, y).
        const [, x, y, color, width, data] = op;
        const bytes = Uint8Array.from(atob(data), (c) => c.charCodeAt(0));
        const pts = new DataView(bytes.buffer);
        ctx.strokeStyle = color;
        ctx.lineWidth = width;
        ctx.lineCap = "round";
        ctx.lineJoin = "round";
        ctx.beginPath();
        for (let i = 0; i + 8 <= bytes.length; i += 8) {
          ctx.lineTo(x + pts.getFloat32(i, true), y + pts.getFloat32(i + 4, true));
        }
        ctx.stroke();
        break;
      }
      case "text": {
        const [, x, baseline, text, font, color, underline, strike] = op;
        const shadowed = applyTextShadow();
        ctx.font = font;
        ctx.fontKerning = "none";
        ctx.textBaseline = "alphabetic";
        ctx.textAlign = "left";
        ctx.fillStyle = color;
        ctx.fillText(text, x, baseline);
        if (underline || strike) {
          const w = ctx.measureText(text).width;
          ctx.strokeStyle = color;
          ctx.lineWidth = 1;
          ctx.beginPath();
          const ly = underline ? baseline + 1.5 : baseline - 4;
          ctx.moveTo(x, ly);
          ctx.lineTo(x + w, ly);
          ctx.stroke();
        }
        if (shadowed) ctx.restore();
        break;
      }
      case "gtext": {
        // Grid-aligned text: each cell (a batched column-run of primary-font
        // glyphs, or a single wide/CJK glyph) is drawn at its own precomputed x,
        // so a wide glyph fills its full column span instead of its narrower
        // natural advance. Underline/strike is one continuous line across the
        // run's total column width (xStart..xStart+totalW), not per cell.
        const [, font, color, baseline, underline, strike, xStart, totalW, cells] = op;
        const shadowed = applyTextShadow();
        ctx.font = font;
        ctx.fontKerning = "none";
        ctx.textBaseline = "alphabetic";
        ctx.textAlign = "left";
        ctx.fillStyle = color;
        for (let i = 0; i < cells.length; i++) {
          const cell = cells[i];
          // A third field marks a solo glyph and names the cell it must sit in.
          if (cell.length > 2) seatGridCell(cell[0], cell[1], baseline, cell[2], font);
          else ctx.fillText(cell[0], cell[1], baseline);
        }
        if (underline || strike) {
          ctx.strokeStyle = color;
          ctx.lineWidth = 1;
          ctx.beginPath();
          const ly = underline ? baseline + 1.5 : baseline - 4;
          ctx.moveTo(xStart, ly);
          ctx.lineTo(xStart + totalW, ly);
          ctx.stroke();
        }
        if (shadowed) ctx.restore();
        break;
      }
      case "dim": {
        const [, x, y, w, h] = op;
        ctx.fillStyle = "rgba(0,0,0,0.5)";
        ctx.fillRect(x, y, w, h);
        break;
      }
      case "shadow": {
        const [, x, y, w, h, radius, color] = op;
        ctx.save();
        ctx.shadowColor = "rgba(0,0,0,0.35)";
        // The blur radius is a fixed softness, independent of the corner radius.
        ctx.shadowBlur = 16;
        ctx.shadowOffsetY = 4;
        ctx.fillStyle = color || "rgba(0,0,0,1)";
        // draw_shadow's contract: radius null/0 is a SQUARE silhouette (matching
        // a square draw_box panel); only a positive radius rounds the corners to
        // match a rounded panel. (Unlike round_rect, where null means a pill —
        // which is why this must not route through roundRectPath's null default.)
        if (radius && radius > 0) {
          roundRectPath(x, y, w, h, radius);
          ctx.fill();
        } else {
          ctx.fillRect(x, y, w, h);
        }
        ctx.restore();
        break;
      }
      case "sbar": {
        const [, x, y, w, h, pos, ratio, thumb, track, orientation] = op;
        ctx.fillStyle = track;
        ctx.fillRect(x, y, w, h);
        ctx.fillStyle = thumb;
        if (orientation === "horizontal") {
          const len = Math.max(6, w * ratio);
          const off = (w - len) * pos;
          roundRectPath(x + off, y + h * 0.25, len, h * 0.5, h * 0.25);
        } else {
          const len = Math.max(6, h * ratio);
          const off = (h - len) * pos;
          roundRectPath(x + w * 0.25, y + off, w * 0.5, len, w * 0.25);
        }
        ctx.fill();
        break;
      }
      case "img": {
        const [, id, sx, sy, sw, sh, dx, dy, dw, dh, alpha] = op;
        const img = images.get(id);
        if (img) {
          ctx.save();
          ctx.globalAlpha = alpha;
          try {
            ctx.drawImage(img, sx, sy, sw, sh, dx, dy, dw, dh);
          } catch (e) {
            /* image not decoded yet */
          }
          ctx.restore();
        }
        break;
      }
      case "clip": {
        const [, x, y, w, h] = op;
        ctx.save();
        clipDepth++;
        ctx.beginPath();
        ctx.rect(x, y, w, h);
        ctx.clip();
        break;
      }
      case "unclip": {
        if (clipDepth > 0) {
          ctx.restore();
          clipDepth--;
        }
        break;
      }
    }
  }

  // --- sizing ------------------------------------------------------------

  function sendResize() {
    dpr = window.devicePixelRatio || 1;
    const w = window.innerWidth;
    const h = window.innerHeight;
    // Only update the CSS (display) size — NOT the backing store. Resizing the
    // backing store here would clear the canvas to black until the reflowed
    // frame arrives; instead the browser scales the last bitmap to the new CSS
    // size, and render() resizes the backing store when it paints the new frame.
    canvas.style.width = w + "px";
    canvas.style.height = h + "px";
    send({ type: "resize", w: w, h: h, dpr: dpr });
  }

  window.addEventListener("resize", sendResize);

  // --- input -------------------------------------------------------------

  function mods(e) {
    return { shift: e.shiftKey, ctrl: e.ctrlKey, alt: e.altKey, meta: e.metaKey };
  }

  // Combos the browser should keep (reload / close / new tab / devtools), so
  // the page stays controllable; everything else goes to the app.
  const BROWSER_KEYS = new Set(["r", "w", "t", "n", "l"]);
  function browserOwns(e) {
    if (e.key === "F5" || e.key === "F11" || e.key === "F12") return true;
    if ((e.metaKey || e.ctrlKey) && BROWSER_KEYS.has(e.key.toLowerCase())) return true;
    return false;
  }

  window.addEventListener("keydown", (e) => {
    // While a text field is focused the hidden IME input owns the keyboard;
    // its own handler forwards command keys, so stand down here.
    if (imeActive) return;
    if (browserOwns(e)) return;
    // Bare modifier presses carry no PuiKit key; let them pass.
    if (["Shift", "Control", "Alt", "Meta", "CapsLock"].includes(e.key)) return;
    e.preventDefault();
    send({ type: "key", key: e.key, mods: mods(e) });
  });

  function pos(e) {
    const r = canvas.getBoundingClientRect();
    return { x: e.clientX - r.left, y: e.clientY - r.top };
  }

  const BUTTONS = { 0: "left", 1: "middle", 2: "right" };

  canvas.addEventListener("mousedown", (e) => {
    // Don't steal focus from the IME input mid-composition; the app drives
    // focus back to the canvas via an "ime end" message when a field blurs.
    if (!imeActive) canvas.focus();
    const p = pos(e);
    send({ type: "mouse", kind: "down", x: p.x, y: p.y, button: BUTTONS[e.button] || "left", mods: mods(e) });
  });
  window.addEventListener("mouseup", (e) => {
    const p = pos(e);
    send({ type: "mouse", kind: "up", x: p.x, y: p.y, button: BUTTONS[e.button] || "left", mods: mods(e) });
  });

  // Coalesce mouse moves to one per animation frame — a drag or hover fires far
  // more often than a frame, and the app only needs the latest position.
  let pendingMove = null;
  let moveScheduled = false;
  function flushMove() {
    moveScheduled = false;
    if (pendingMove) {
      send(pendingMove);
      pendingMove = null;
    }
  }
  window.addEventListener("mousemove", (e) => {
    const p = pos(e);
    pendingMove = { type: "mouse", kind: "move", x: p.x, y: p.y, mods: mods(e) };
    if (!moveScheduled) {
      moveScheduled = true;
      requestAnimationFrame(flushMove);
    }
  });

  // Coalesce wheel events like moves: a trackpad fires far more often than a
  // frame, and each scroll re-renders the page. Accumulate the deltas and send
  // one summed scroll per animation frame so a heavy page (a wrapping text
  // block) can't fall behind an input flood.
  let pendingScroll = null;
  let scrollScheduled = false;
  function flushScroll() {
    scrollScheduled = false;
    if (pendingScroll) {
      send(pendingScroll);
      pendingScroll = null;
    }
  }
  canvas.addEventListener(
    "wheel",
    (e) => {
      e.preventDefault();
      const p = pos(e);
      if (pendingScroll) {
        pendingScroll.dx += e.deltaX;
        pendingScroll.dy += e.deltaY;
        pendingScroll.x = p.x;
        pendingScroll.y = p.y;
        pendingScroll.mods = mods(e);
      } else {
        pendingScroll = { type: "mouse", kind: "scroll", x: p.x, y: p.y, dx: e.deltaX, dy: e.deltaY, mods: mods(e) };
      }
      if (!scrollScheduled) {
        scrollScheduled = true;
        requestAnimationFrame(flushScroll);
      }
    },
    { passive: false }
  );

  canvas.addEventListener("contextmenu", (e) => e.preventDefault());

  // --- IME ---------------------------------------------------------------
  //
  // A hidden, caret-positioned <input> engages the OS IME (composition +
  // candidate window) while a text widget is focused. The widget draws the
  // preedit itself (fed by `ime_preedit`), so the input's own text is kept
  // transparent; committed text comes back via `ime_commit`.

  function sendPreedit(text) {
    send({ type: "ime_preedit", text: text || "", caret: (text || "").length });
  }
  function sendCommit(text) {
    if (text) send({ type: "ime_commit", text: text });
  }

  function handleIme(msg) {
    if (!ime) return;
    if (msg.action === "begin") {
      imeActive = true;
      ime.value = "";
      ime.focus();
    } else if (msg.action === "end") {
      imeActive = false;
      ime.value = "";
      ime.blur();
      canvas.focus();
    } else if (msg.action === "caret") {
      ime.style.left = Math.round(msg.x) + "px";
      ime.style.top = Math.round(msg.y) + "px";
      ime.style.height = Math.round(msg.h) + "px";
    }
  }

  (function setupIme() {
    ime = document.createElement("input");
    ime.type = "text";
    ime.autocapitalize = "off";
    ime.autocomplete = "off";
    ime.spellcheck = false;
    ime.setAttribute("aria-hidden", "true");
    Object.assign(ime.style, {
      position: "fixed", left: "0px", top: "0px", width: "1px", height: "16px",
      padding: "0", margin: "0", border: "none", outline: "none",
      background: "transparent", color: "transparent", caretColor: "transparent",
      zIndex: "0",
    });
    document.body.appendChild(ime);

    let composing = false;

    ime.addEventListener("compositionstart", () => {
      composing = true;
    });
    ime.addEventListener("compositionupdate", (e) => {
      // The in-progress composition (marked text); the widget draws it. Do NOT
      // touch ime.value here — the IME owns the input's value during
      // composition, and clearing it aborts the composition after one character.
      sendPreedit(e.data || "");
    });
    ime.addEventListener("compositionend", (e) => {
      composing = false;
      sendPreedit("");
      if (e.data) sendCommit(e.data);
      // Safe to reset now that composition is over, so the next one starts empty.
      ime.value = "";
    });
    ime.addEventListener("input", (e) => {
      // While composing, the IME owns the value — never disturb it here.
      if (e.isComposing || composing) return;
      // Direct (non-IME) typing commits here; a composition commit reports
      // inputType "insertCompositionText" and is handled by compositionend
      // above, so only a plain "insertText" is a direct keystroke to forward.
      if (e.inputType === "insertText" && e.data) sendCommit(e.data);
      ime.value = "";
    });

    const IME_CMD = new Set([
      "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Enter", "Tab",
      "Escape", "Backspace", "Delete", "Home", "End", "PageUp", "PageDown",
    ]);
    ime.addEventListener("keydown", (e) => {
      if (e.isComposing) return; // the IME owns keys during composition
      if (browserOwns(e)) return;
      // Command keys and modifier chords (copy/paste/select-all) go to the app;
      // plain printable keys fall through to fire input / composition events.
      if (IME_CMD.has(e.key) || ((e.ctrlKey || e.metaKey || e.altKey) && e.key.length === 1)) {
        e.preventDefault();
        send({ type: "key", key: e.key, mods: mods(e) });
      }
    });
  })();

  // --- WebGL shader background -------------------------------------------
  //
  // A GPU fragment shader painted on its own canvas *behind* the (transparent)
  // UI canvas. Python sends either one GLSL program ("shader") or a scene with
  // textures and passes ("graph": the programs, the textures by URL, the
  // targets and the steps, resolved by PuiKit) plus the uniforms; this runs the
  // clock and renders. Where the UI dissolves its surface fills
  // (set_surface_opacity) or drops them (reveal_mode), this scene shows through.
  //
  // It rests as the desktop backends do (Shader.idle): after IDLE_S without
  // input a "freeze" scene coasts to a stop over RAMP_DOWN_S and holds its last
  // frame, a "fade" scene keeps its speed and dissolves into its backdrop over
  // the same span; input brings it back over RAMP_UP_S, with a fresh seed
  // blended in over SEED_BLEND_S (PuiKit's SceneSeed). Parked, nothing is
  // drawn. Reduced motion freezes and never fades. It draws no faster than the
  // scene's frame_rate (60 when it names none).

  const IDLE_S = 15, RAMP_DOWN_S = 40, RAMP_UP_S = 15, SEED_BLEND_S = 6, DEFAULT_FPS = 60;

  // Input on the page: the background wakes (or keeps going), and so do the
  // post effect's roll.
  const activity = {
    last: performance.now(),
    listeners: [],
    note() {
      this.last = performance.now();
      for (const f of this.listeners) f();
    },
    used(now) { return (now - this.last) / 1000 < IDLE_S; },
  };
  for (const type of ["keydown", "pointerdown", "pointermove", "wheel", "touchstart"]) {
    window.addEventListener(type, () => activity.note(), { capture: true, passive: true });
  }

  function smooth(t) { const c = Math.max(0, Math.min(1, t)); return c * c * (3 - 2 * c); }
  function approach(current, target, dt) {
    if (target > current) return Math.min(target, current + dt / RAMP_UP_S);
    return Math.max(target, current - dt / RAMP_DOWN_S);
  }

  const bgCanvas = document.createElement("canvas");
  // z-index 0 (not -1): a negative z-index would paint behind the body's own
  // in-flow content and be hidden. The UI canvas is z-index 1, above this.
  Object.assign(bgCanvas.style, {
    position: "fixed", left: "0", top: "0", zIndex: "0", display: "none",
  });
  document.body.appendChild(bgCanvas);

  // GLSL ES 3.00 (WebGL2): scenes use uint bit-hashes and indexed arrays.
  const BG_VERT = "#version 300 es\nin vec2 p;\nvoid main(){ gl_Position = vec4(p,0.0,1.0); }";

  function glCompile(gl, type, src, what) {
    const s = gl.createShader(type);
    gl.shaderSource(s, src);
    gl.compileShader(s);
    if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) {
      console.warn("PuiKit " + what + " failed to compile:", gl.getShaderInfoLog(s));
      gl.deleteShader(s);
      return null;
    }
    return s;
  }

  function glLink(gl, vert, frag, what) {
    const vs = glCompile(gl, gl.VERTEX_SHADER, vert, what);
    const fs = glCompile(gl, gl.FRAGMENT_SHADER, frag, what);
    if (!vs || !fs) return null;
    const p = gl.createProgram();
    gl.attachShader(p, vs);
    gl.attachShader(p, fs);
    gl.bindAttribLocation(p, 0, "p");
    gl.linkProgram(p);
    gl.deleteShader(vs);
    gl.deleteShader(fs);
    if (!gl.getProgramParameter(p, gl.LINK_STATUS)) {
      console.warn("PuiKit " + what + " failed to link:", gl.getProgramInfoLog(p));
      gl.deleteProgram(p);
      return null;
    }
    return p;
  }

  // A scene with passes and textures (the "graph" message): PuiKit's Metal /
  // Direct3D model on WebGL2 - the targets allocated, the textures fetched and
  // decoded, the once passes baked, then every frame the frame passes run in
  // order, the last one to the canvas. Inputs bind by slot: a program's sampler
  // named puikit_s<N>_... is unit N (PuiKit's GLSL_PASS_PRELUDE). Targets are
  // linear, clamp-to-edge, no mips; textures carry their own wrap and mip modes.
  const GRAPH_UNIFORMS = ["resolution", "time", "opacity", "ink", "backdrop", "seed",
    "seed_prev", "seed_mix", "pixel_scale", "pass_params", "pass_target", "pass_inputs"];

  function makeGraph(gl, msg) {
    const halfFloat = !!(gl.getExtension("EXT_color_buffer_float") ||
      gl.getExtension("EXT_color_buffer_half_float"));
    if (!halfFloat) console.warn("PuiKit: no float render targets - the scene renders in 8 bits.");
    const programs = [];
    for (const src of msg.programs) {
      const p = glLink(gl, BG_VERT, src, "background pass");
      if (!p) { programs.forEach((q) => gl.deleteProgram(q.id)); return null; }
      const loc = GRAPH_UNIFORMS.map((n) => gl.getUniformLocation(p, n));
      gl.useProgram(p);
      const count = gl.getProgramParameter(p, gl.ACTIVE_UNIFORMS);
      for (let i = 0; i < count; i++) {
        const name = gl.getActiveUniform(p, i).name;
        const m = /^puikit_s(\d)_/.exec(name);
        if (m) gl.uniform1i(gl.getUniformLocation(p, name), Number(m[1]));
      }
      programs.push({ id: p, loc });
    }
    const targets = msg.targets.map((t) => ({
      scale: t.scale || 1, size: t.size, half: t.format !== "rgba8",
      is3d: !!(t.size && t.size.length === 3), tex: null, fbo: null, w: 0, h: 0, d: 1,
    }));
    const steps = (list) => list.map((s) => ({
      program: s.program, output: s.output == null ? -1 : s.output,
      inputs: s.inputs.map((r) => ({ texture: r[0] === "texture", index: r[1] })),
      params: new Float32Array(s.params),
    }));
    const once = steps(msg.once), frame = steps(msg.frame);
    const backdrop = new Float32Array(msg.backdrop);
    const specs = msg.textures || [];
    const textures = new Array(specs.length).fill(null);
    const sizes = specs.map(() => [1, 1]);
    let pending = specs.length, failed = false, baked = false, drawW = 0, drawH = 0;
    let onReady = null, dead = false;

    // Fetched and decoded off the main thread; the raw bytes, with no colour
    // management, top row first - the same v-to-rows mapping as Metal and D3D.
    specs.forEach((spec, i) => {
      fetch(spec.url)
        .then((r) => { if (!r.ok) throw new Error(r.status); return r.blob(); })
        .then((b) => createImageBitmap(b, {
          colorSpaceConversion: "none", premultiplyAlpha: "none", imageOrientation: "none",
        }))
        .then((bmp) => {
          if (dead) { bmp.close(); return; }
          const t = gl.createTexture();
          gl.bindTexture(gl.TEXTURE_2D, t);
          gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, false);
          gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL, false);
          gl.pixelStorei(gl.UNPACK_COLORSPACE_CONVERSION_WEBGL, gl.NONE);
          gl.texImage2D(gl.TEXTURE_2D, 0, spec.srgb ? gl.SRGB8_ALPHA8 : gl.RGBA8,
            gl.RGBA, gl.UNSIGNED_BYTE, bmp);
          sizes[i] = [bmp.width, bmp.height];
          bmp.close();
          const mips = spec.mipmaps !== false;
          if (mips) gl.generateMipmap(gl.TEXTURE_2D);
          gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER,
            mips ? gl.LINEAR_MIPMAP_LINEAR : gl.LINEAR);
          gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
          const wrap = (w) => (w === "clamp" ? gl.CLAMP_TO_EDGE : gl.REPEAT);
          gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, wrap(spec.wrap_u || "repeat"));
          gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, wrap(spec.wrap_v || "clamp"));
          textures[i] = t;
          if (--pending === 0 && onReady) onReady();
        })
        .catch((e) => {
          console.warn("PuiKit background texture not read:", spec.url, e);
          failed = true;
        });
    });

    function allocate(w, h) {
      if (w === drawW && h === drawH) return;
      drawW = w; drawH = h;
      for (const t of targets) {
        let nw, nh, nd;
        if (t.size) { nw = t.size[0]; nh = t.size[1]; nd = t.is3d ? t.size[2] : 1; }
        else { nw = Math.max(1, Math.floor(w * t.scale)); nh = Math.max(1, Math.floor(h * t.scale)); nd = 1; }
        if (t.tex && t.w === nw && t.h === nh && t.d === nd) continue;
        if (t.tex) gl.deleteTexture(t.tex);
        if (t.fbo) gl.deleteFramebuffer(t.fbo);
        t.w = nw; t.h = nh; t.d = nd;
        t.tex = gl.createTexture();
        t.fbo = gl.createFramebuffer();
        const half = t.half && halfFloat;
        const internal = half ? gl.RGBA16F : gl.RGBA8;
        const type = half ? gl.HALF_FLOAT : gl.UNSIGNED_BYTE;
        const kind = t.is3d ? gl.TEXTURE_3D : gl.TEXTURE_2D;
        gl.bindTexture(kind, t.tex);
        if (t.is3d) gl.texImage3D(kind, 0, internal, nw, nh, nd, 0, gl.RGBA, type, null);
        else gl.texImage2D(kind, 0, internal, nw, nh, 0, gl.RGBA, type, null);
        gl.texParameteri(kind, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
        gl.texParameteri(kind, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
        gl.texParameteri(kind, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
        gl.texParameteri(kind, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
        if (t.is3d) gl.texParameteri(kind, gl.TEXTURE_WRAP_R, gl.CLAMP_TO_EDGE);
        else {
          gl.bindFramebuffer(gl.FRAMEBUFFER, t.fbo);
          gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, t.tex, 0);
        }
      }
      gl.bindFramebuffer(gl.FRAMEBUFFER, null);
    }

    const inputSizes = new Float32Array(32);
    // The part of a target a frame draws (draw's fraction): all of an absolute
    // one, the fraction of a drawable-sized one.
    let part = 1;
    const used = (t) => (t.size ? 1 : part);
    function run(s, w, h, u, buf, slice) {
      const p = programs[s.program];
      const out = s.output >= 0 ? targets[s.output] : null;
      const of = out ? used(out) : part;
      const ow = (out ? out.w : w) * of, oh = (out ? out.h : h) * of, od = out ? out.d : 1;
      if (!out) gl.bindFramebuffer(gl.FRAMEBUFFER, null);
      else {
        gl.bindFramebuffer(gl.FRAMEBUFFER, out.fbo);
        if (out.is3d) gl.framebufferTextureLayer(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, out.tex, 0, slice);
      }
      gl.viewport(0, 0, Math.ceil(ow), Math.ceil(oh));
      gl.useProgram(p.id);
      const l = p.loc;
      if (l[0]) gl.uniform2f(l[0], w * part, h * part);
      if (l[1]) gl.uniform1f(l[1], u.time);
      if (l[2]) gl.uniform1f(l[2], u.opacity);
      if (l[3]) gl.uniform4fv(l[3], u.ink);
      if (l[4]) gl.uniform4fv(l[4], backdrop);
      if (l[5]) gl.uniform1f(l[5], u.seed);
      if (l[6]) gl.uniform1f(l[6], u.seedPrev);
      if (l[7]) gl.uniform1f(l[7], u.seedMix);
      if (l[8]) gl.uniform1f(l[8], u.pixelScale);
      if (l[9]) gl.uniform4fv(l[9], s.params);
      if (l[10]) gl.uniform4f(l[10], ow, oh, od, slice);
      inputSizes.fill(0);
      s.inputs.forEach((ref, i) => {
        gl.activeTexture(gl.TEXTURE0 + i);
        if (ref.texture) {
          gl.bindTexture(gl.TEXTURE_2D, textures[ref.index]);
          inputSizes[i * 4] = sizes[ref.index][0];
          inputSizes[i * 4 + 1] = sizes[ref.index][1];
          inputSizes[i * 4 + 2] = 1;
          inputSizes[i * 4 + 3] = 1;
        } else {
          const t = targets[ref.index];
          gl.bindTexture(t.is3d ? gl.TEXTURE_3D : gl.TEXTURE_2D, t.tex);
          // PassUniforms.inputs[i]: the part in use, and its fraction in w.
          const f = used(t);
          inputSizes[i * 4] = t.w * f; inputSizes[i * 4 + 1] = t.h * f;
          inputSizes[i * 4 + 2] = t.d; inputSizes[i * 4 + 3] = f;
        }
      });
      if (l[11]) gl.uniform4fv(l[11], inputSizes);
      gl.bindBuffer(gl.ARRAY_BUFFER, buf);
      gl.enableVertexAttribArray(0);
      gl.vertexAttribPointer(0, 2, gl.FLOAT, false, 0, 0);
      gl.drawArrays(gl.TRIANGLES, 0, 3);
      // Unbind the inputs, so the next pass may render into one of them.
      s.inputs.forEach((ref, i) => {
        gl.activeTexture(gl.TEXTURE0 + i);
        gl.bindTexture(gl.TEXTURE_2D, null);
        gl.bindTexture(gl.TEXTURE_3D, null);
      });
      gl.activeTexture(gl.TEXTURE0);
    }

    return {
      // Called once every texture is on the GPU (the scene can then draw).
      set onReady(f) { onReady = f; },
      // Built and its textures up: a frame now is a frame of the scene.
      get ready() { return !failed && pending === 0; },
      // Draw one frame onto the canvas (w x h); a clear until the textures are
      // up, and for good if the scene could not be built. ``fraction`` draws
      // only that bottom-left part (GL's origin) of the canvas and of the
      // drawable-sized targets, as a smaller canvas would be drawn.
      draw(w, h, u, buf, fraction = 1) {
        if (failed || pending > 0) {
          gl.bindFramebuffer(gl.FRAMEBUFFER, null);
          gl.viewport(0, 0, w, h);
          gl.clearColor(0, 0, 0, 0);
          gl.clear(gl.COLOR_BUFFER_BIT);
          return;
        }
        allocate(w, h);
        if (!baked) {
          for (const s of once) {
            const t = targets[s.output];
            for (let z = 0; z < t.d; z++) run(s, w, h, u, buf, z);
          }
          baked = true;
        }
        part = fraction;
        for (const s of frame) run(s, w, h, u, buf, 0);
        part = 1;
      },
      release() {
        dead = true;
        programs.forEach((p) => gl.deleteProgram(p.id));
        for (const t of targets) {
          if (t.tex) gl.deleteTexture(t.tex);
          if (t.fbo) gl.deleteFramebuffer(t.fbo);
        }
        textures.forEach((t) => t && gl.deleteTexture(t));
      },
    };
  }

  // A Scene(graph=) (puikit.gpu.graph, layer 2): the graph as data
  // (puikit/gpu/_wire.py) - each pipeline's stages already GLSL ES 3.00,
  // what they bind by name, each uniform block's constants packed and where
  // its built-ins and parameters go - run here with nothing compiled but the
  // shaders. Every pass renders into a texture, the screen pass into one of
  // the frame's size; a composite pass then draws that frame onto the canvas,
  // upside down (the stages negate y, so rows land as on Metal and Direct3D:
  // row 0 at the top, v = 0 - shaderc's ESSL), times the opacity and the
  // fade, over the backdrop as a background. Parameters ease here
  // (setParams), as ParamState does in Python.

  const RG_FORMATS = {
    "rgba8unorm": ["RGBA8", "RGBA", "UNSIGNED_BYTE"],
    "bgra8unorm": ["RGBA8", "RGBA", "UNSIGNED_BYTE"],
    "rgba8unorm-srgb": ["SRGB8_ALPHA8", "RGBA", "UNSIGNED_BYTE"],
    "bgra8unorm-srgb": ["SRGB8_ALPHA8", "RGBA", "UNSIGNED_BYTE"],
    "r8unorm": ["R8", "RED", "UNSIGNED_BYTE"],
    "rg8unorm": ["RG8", "RG", "UNSIGNED_BYTE"],
    "r16float": ["R16F", "RED", "HALF_FLOAT", 16],
    "rg16float": ["RG16F", "RG", "HALF_FLOAT", 16],
    "rgba16float": ["RGBA16F", "RGBA", "HALF_FLOAT", 16],
    "r32float": ["R32F", "RED", "FLOAT", 32],
    "rg32float": ["RG32F", "RG", "FLOAT", 32],
    "rgba32float": ["RGBA32F", "RGBA", "FLOAT", 32],
    "depth32float": ["DEPTH_COMPONENT32F", "DEPTH_COMPONENT", "FLOAT"],
  };
  // Vertex formats: [GL type, normalized, integer].
  const RG_VERTEX = {
    float32: ["FLOAT", false, false], float16: ["HALF_FLOAT", false, false],
    unorm8: ["UNSIGNED_BYTE", true, false], snorm8: ["BYTE", true, false],
    unorm16: ["UNSIGNED_SHORT", true, false], snorm16: ["SHORT", true, false],
    uint8: ["UNSIGNED_BYTE", false, true], sint8: ["BYTE", false, true],
    uint16: ["UNSIGNED_SHORT", false, true], sint16: ["SHORT", false, true],
    uint32: ["UNSIGNED_INT", false, true], sint32: ["INT", false, true],
  };
  const RG_TOPOLOGY = { "point-list": "POINTS", "line-list": "LINES", "line-strip": "LINE_STRIP",
    "triangle-list": "TRIANGLES", "triangle-strip": "TRIANGLE_STRIP" };
  const RG_COMPARE = { never: "NEVER", less: "LESS", equal: "EQUAL", "less-equal": "LEQUAL",
    greater: "GREATER", "not-equal": "NOTEQUAL", "greater-equal": "GEQUAL", always: "ALWAYS" };
  const RG_FACTOR = { zero: "ZERO", one: "ONE", src: "SRC_COLOR", "one-minus-src": "ONE_MINUS_SRC_COLOR",
    "src-alpha": "SRC_ALPHA", "one-minus-src-alpha": "ONE_MINUS_SRC_ALPHA", dst: "DST_COLOR",
    "one-minus-dst": "ONE_MINUS_DST_COLOR", "dst-alpha": "DST_ALPHA",
    "one-minus-dst-alpha": "ONE_MINUS_DST_ALPHA" };
  const RG_OP = { add: "FUNC_ADD", subtract: "FUNC_SUBTRACT", "reverse-subtract": "FUNC_REVERSE_SUBTRACT",
    min: "MIN", max: "MAX" };
  const RG_ADDRESS = { "clamp-to-edge": "CLAMP_TO_EDGE", repeat: "REPEAT", "mirror-repeat": "MIRRORED_REPEAT" };
  const RG_COMPONENTS = { float: 1, int: 1, vec2: 2, vec3: 3, vec4: 4, color: 4, mat4: 16 };

  function b64bytes(s) {
    const bin = atob(s), out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
    return out;
  }
  function srgbToLinear(c) { return c <= 0.04045 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4); }

  // puikit.gpu.graph.ParamState: targets set at event rate, approached each
  // frame by their smooth (seconds, exponential); int and mat4 jump.
  function makeParamState(params, values) {
    const defs = {}, current = {}, target = {}, tau = {};
    let last = null, version = 0;
    for (const p of params) { defs[p.name] = p; current[p.name] = p.default; target[p.name] = p.default; }
    const smoothable = (p) => p.type !== "int" && p.type !== "mat4";
    const same = (a, b) => (Array.isArray(a) ? a.every((v, i) => v === b[i]) : a === b);
    const state = {
      get version() { return version; },
      get settled() { return Object.keys(tau).length === 0; },
      set(vals, transition) {
        for (const name in vals) {
          const p = defs[name];
          if (!p) continue;
          const v = vals[name];
          const t = transition == null ? p.smooth : Math.max(0, transition);
          target[name] = v;
          if (t <= 0 || !smoothable(p)) {
            delete tau[name];
            if (!same(current[name], v)) { current[name] = v; version++; }
          } else tau[name] = t;
        }
      },
      jump() {
        const names = Object.keys(tau);
        if (!names.length) return;
        for (const n of names) { current[n] = target[n]; delete tau[n]; }
        version++;
      },
      step(now) {
        const dt = last === null ? 0 : Math.max(0, Math.min(0.25, now - last));
        last = now;
        for (const name of Object.keys(tau)) {
          const k = dt > 0 ? 1 - Math.exp(-dt / tau[name]) : 0;
          const cur = current[name], goal = target[name];
          let next, done;
          if (Array.isArray(goal)) {
            next = goal.map((g, i) => cur[i] + (g - cur[i]) * k);
            done = next.every((c, i) => Math.abs(goal[i] - c) <= 1e-4 * Math.max(1, Math.abs(goal[i])));
          } else {
            next = cur + (goal - cur) * k;
            done = Math.abs(goal - next) <= 1e-4 * Math.max(1, Math.abs(goal));
          }
          current[name] = done ? goal : next;
          if (done) delete tau[name];
          if (k > 0) version++;
        }
      },
      // What a block gets: a colour linear 0..1 (sRGB 0-255 as declared).
      value(name) {
        const p = defs[name], v = current[name];
        if (p.type === "color") {
          return [srgbToLinear(v[0] / 255), srgbToLinear(v[1] / 255), srgbToLinear(v[2] / 255), v[3] / 255];
        }
        return v;
      },
      count(name) { return Math.max(0, Math.round(current[name])); },
    };
    state.set(values || {}, 0);
    return state;
  }

  const RG_COMPOSITE_VERT = "#version 300 es\nvoid main(){ vec2 p = vec2(float((gl_VertexID << 1) & 2)," +
    " float(gl_VertexID & 2)); gl_Position = vec4(p * 2.0 - 1.0, 0.0, 1.0); }";
  // The frame (row 0 at its top) into the canvas's bottom-left w x h, times
  // params.x: premultiplied as a foreground (params.y 1), over the backdrop
  // as a background - _metal_scene.COMPOSITE's rule.
  const RG_COMPOSITE_FRAG = `#version 300 es
precision highp float;
uniform highp sampler2D frame;
uniform vec4 backdrop;
uniform vec4 params;
out vec4 color;
void main() {
  ivec2 size = textureSize(frame, 0);
  ivec2 p = ivec2(gl_FragCoord.xy);
  if (p.x >= size.x || p.y >= size.y) { color = vec4(0.0); return; }
  vec4 c = texelFetch(frame, ivec2(p.x, size.y - 1 - p.y), 0) * params.x;
  color = params.y > 0.5 ? c : vec4(backdrop.rgb * (1.0 - c.a) + c.rgb, 1.0);
}`;

  function makeRenderGraph(gl, wire, transparent) {
    const fail = (why) => { console.warn("PuiKit render graph not drawn:", why); return null; };
    if (wire.version !== 1) return fail("message version " + wire.version);
    const extFloat = !!gl.getExtension("EXT_color_buffer_float");
    const extHalf = extFloat || !!gl.getExtension("EXT_color_buffer_half_float");
    gl.getExtension("OES_texture_float_linear");
    const renderable = (fmt) => {
      const bits = RG_FORMATS[fmt] && RG_FORMATS[fmt][3];
      return !bits || (bits === 16 ? extHalf : extFloat);
    };
    // Targets: a format this GL cannot render to takes its fallback, and the
    // pipelines then are the ones made with PUIKIT_FALLBACK_<name> defined.
    let fallback = false;
    const texSpecs = {};
    for (const t of wire.textures) {
      const spec = Object.assign({}, t);
      if (t.kind === "target" && !renderable(t.format)) {
        if (!t.fallback) return fail("this browser cannot render to " + t.format + " (" + t.name + ")");
        spec.format = t.fallback;
        fallback = true;
      }
      if (!RG_FORMATS[spec.format]) return fail("format " + spec.format);
      texSpecs[t.name] = spec;
    }

    const programs = {};
    const dropAll = () => Object.values(programs).forEach((p) => gl.deleteProgram(p.id));
    for (const pl of wire.pipelines) {
      const src = fallback && pl.fallback ? pl.fallback : pl;
      const id = glLink(gl, src.vertex, src.fragment, "render graph pipeline " + pl.name);
      if (!id) { dropAll(); return null; }
      gl.useProgram(id);
      for (const binding in pl.blocks) {
        const idx = gl.getUniformBlockIndex(id, pl.blocks[binding]);
        if (idx !== gl.INVALID_INDEX) gl.uniformBlockBinding(id, idx, Number(binding));
      }
      for (const binding in pl.textures) {
        const loc = gl.getUniformLocation(id, pl.textures[binding]);
        if (loc) gl.uniform1i(loc, Number(binding));
      }
      const base = gl.getUniformLocation(id, "SPIRV_Cross_BaseInstance");
      if (base) gl.uniform1i(base, 0);
      programs[pl.name] = { id, pl };
    }
    const composite = glLink(gl, RG_COMPOSITE_VERT, RG_COMPOSITE_FRAG, "render graph composite");
    if (!composite) { dropAll(); return null; }
    const compLoc = { frame: gl.getUniformLocation(composite, "frame"),
      backdrop: gl.getUniformLocation(composite, "backdrop"), params: gl.getUniformLocation(composite, "params") };

    const params = makeParamState(wire.params, wire.values);
    const samplers = {};
    for (const s of wire.samplers) {
      const id = gl.createSampler();
      const lin = s.filter === "linear";
      const mip = s.mipmap_filter;
      gl.samplerParameteri(id, gl.TEXTURE_MAG_FILTER, lin ? gl.LINEAR : gl.NEAREST);
      gl.samplerParameteri(id, gl.TEXTURE_MIN_FILTER, mip === "none" ? (lin ? gl.LINEAR : gl.NEAREST)
        : lin ? (mip === "linear" ? gl.LINEAR_MIPMAP_LINEAR : gl.LINEAR_MIPMAP_NEAREST)
          : (mip === "linear" ? gl.NEAREST_MIPMAP_LINEAR : gl.NEAREST_MIPMAP_NEAREST));
      const a = s.address;
      gl.samplerParameteri(id, gl.TEXTURE_WRAP_S, gl[RG_ADDRESS[a[0]] || "CLAMP_TO_EDGE"]);
      gl.samplerParameteri(id, gl.TEXTURE_WRAP_T, gl[RG_ADDRESS[a[1]] || "CLAMP_TO_EDGE"]);
      gl.samplerParameteri(id, gl.TEXTURE_WRAP_R, gl[RG_ADDRESS[a[2]] || "CLAMP_TO_EDGE"]);
      samplers[s.name] = id;
    }

    // What arrives by URL (buffers, images) is waited for; until all is in,
    // a frame is the bare clear.
    let pending = 0, failed = false, onReady = null, dead = false;
    const arrived = () => { if (--pending === 0 && !failed && onReady) onReady(); };
    const lost = (what, e) => { console.warn("PuiKit render graph: " + what + " not read:", e); failed = true; };
    const fetchBytes = (url) => fetch(url).then((r) => { if (!r.ok) throw new Error(r.status); return r.arrayBuffer(); })
      .then((b) => new Uint8Array(b));

    const buffers = {};
    for (const b of wire.buffers) {
      const kind = b.usage === "index" ? gl.ELEMENT_ARRAY_BUFFER
        : b.usage === "uniform" ? gl.UNIFORM_BUFFER : gl.ARRAY_BUFFER;
      const entry = buffers[b.name] = { id: gl.createBuffer(), kind, b };
      const upload = (bytes) => {
        if (dead) return;
        if (kind === gl.ELEMENT_ARRAY_BUFFER) gl.bindVertexArray(null);
        gl.bindBuffer(kind, entry.id);
        gl.bufferData(kind, bytes, gl.STATIC_DRAW);
        gl.bindBuffer(kind, null);
      };
      if (b.url) { pending++; fetchBytes(b.url).then((x) => { upload(x); arrived(); }).catch((e) => lost(b.name, e)); }
      else upload(b64bytes(b.data));
    }

    const textures = {};   // name -> { tex, kind, w, h, d, levels, spec }
    function makeTexture(spec, w, h, d) {
      const f = RG_FORMATS[spec.format];
      const is3d = d > 1;
      const kind = is3d ? gl.TEXTURE_3D : gl.TEXTURE_2D;
      const levels = spec.mip_levels === "full"
        ? Math.floor(Math.log2(Math.max(w, h))) + 1 : Math.max(1, spec.mip_levels || 1);
      const tex = gl.createTexture();
      gl.bindTexture(kind, tex);
      if (is3d) gl.texStorage3D(kind, levels, gl[f[0]], w, h, d);
      else gl.texStorage2D(kind, levels, gl[f[0]], w, h);
      // Unsampled by a sampler object (the composite), still complete.
      gl.texParameteri(kind, gl.TEXTURE_MIN_FILTER, levels > 1 ? gl.LINEAR_MIPMAP_LINEAR : gl.LINEAR);
      gl.texParameteri(kind, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
      gl.bindTexture(kind, null);
      return { tex, kind, w, h, d, levels, spec };
    }
    function uploadImage(spec, source, w, h) {
      if (dead) return;
      const t = makeTexture(spec, w, h, 1);
      const f = RG_FORMATS[spec.format];
      gl.bindTexture(gl.TEXTURE_2D, t.tex);
      gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, false);
      gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL, false);
      gl.pixelStorei(gl.UNPACK_COLORSPACE_CONVERSION_WEBGL, gl.NONE);
      gl.pixelStorei(gl.UNPACK_ALIGNMENT, 1);
      if (source instanceof Uint8Array) gl.texSubImage2D(gl.TEXTURE_2D, 0, 0, 0, w, h, gl[f[1]], gl[f[2]], source);
      else gl.texSubImage2D(gl.TEXTURE_2D, 0, 0, 0, gl[f[1]], gl[f[2]], source);
      if (t.levels > 1) gl.generateMipmap(gl.TEXTURE_2D);
      gl.bindTexture(gl.TEXTURE_2D, null);
      textures[spec.name] = t;
    }
    const decode = (blob) => createImageBitmap(blob, {
      colorSpaceConversion: "none", premultiplyAlpha: "none", imageOrientation: "none" });
    for (const t of wire.textures) {
      const spec = texSpecs[t.name];
      if (t.kind === "target") {
        if (t.size !== "screen") {
          const [w, h, d] = t.size;
          textures[t.name] = makeTexture(spec, w, h, d || 1);
        }
        continue;
      }
      if (t.width) {          // raw rows, top first
        if (t.url) {
          pending++;
          fetchBytes(t.url).then((x) => { uploadImage(spec, x, t.width, t.height); arrived(); })
            .catch((e) => lost(t.name, e));
        } else uploadImage(spec, b64bytes(t.data), t.width, t.height);
        continue;
      }
      pending++;
      const blob = t.url ? fetch(t.url).then((r) => { if (!r.ok) throw new Error(r.status); return r.blob(); })
        : Promise.resolve(new Blob([b64bytes(t.file)]));
      blob.then(decode).then((bmp) => { uploadImage(spec, bmp, bmp.width, bmp.height); bmp.close(); arrived(); })
        .catch((e) => lost(t.name, e));
    }

    // Per draw: its vertex array, and a uniform buffer for each Block with
    // the block's bytes (constants in) to write the per-frame fields over.
    const draws = [];
    for (const ps of wire.passes) {
      for (const d of ps.draws) {
        const prog = programs[d.pipeline];
        const vao = gl.createVertexArray();
        gl.bindVertexArray(vao);
        prog.pl.buffers.forEach((layout, slot) => {
          gl.bindBuffer(gl.ARRAY_BUFFER, buffers[d.vertex_buffers[slot]].id);
          for (const [loc, fmt, offset] of layout.attributes) {
            const m = /^([a-z]+\d+)(?:x(\d))?$/.exec(fmt);
            const [type, norm, integer] = RG_VERTEX[m[1]];
            const n = m[2] ? Number(m[2]) : 1;
            gl.enableVertexAttribArray(loc);
            if (integer) gl.vertexAttribIPointer(loc, n, gl[type], layout.stride, offset);
            else gl.vertexAttribPointer(loc, n, gl[type], norm, layout.stride, offset);
            gl.vertexAttribDivisor(loc, layout.step === "instance" ? 1 : 0);
          }
        });
        if (d.index_buffer) gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, buffers[d.index_buffer].id);
        gl.bindVertexArray(null);
        gl.bindBuffer(gl.ARRAY_BUFFER, null);
        const blocks = [];
        for (const binding in d.bindings) {
          const v = d.bindings[binding];
          if (v.block === undefined) continue;
          const bytes = b64bytes(v.block);
          const ubo = gl.createBuffer();
          gl.bindBuffer(gl.UNIFORM_BUFFER, ubo);
          gl.bufferData(gl.UNIFORM_BUFFER, bytes.byteLength, gl.DYNAMIC_DRAW);
          blocks.push({ binding: Number(binding), ubo, bytes, view: new DataView(bytes.buffer), fields: v.fields });
        }
        gl.bindBuffer(gl.UNIFORM_BUFFER, null);
        d._rt = { prog, vao, blocks };
        draws.push(d._rt);
      }
    }

    const fbo = gl.createFramebuffer();
    let screen = null, screenW = 0, screenH = 0, attached = 0;
    const baked = new Map();
    const clearColor = (c, u) => (c === "clear" ? (transparent ? [0, 0, 0, 0] : u.backdrop) : c);

    function fitScreen(w, h) {
      if (w === screenW && h === screenH && screen) return;
      screenW = w; screenH = h;
      if (screen) gl.deleteTexture(screen.tex);
      screen = makeTexture({ format: "rgba8unorm", mip_levels: 1 }, w, h, 1);
      for (const t of wire.textures) {
        if (t.kind !== "target" || t.size !== "screen") continue;
        if (textures[t.name]) gl.deleteTexture(textures[t.name].tex);
        textures[t.name] = makeTexture(texSpecs[t.name],
          Math.max(1, Math.floor(w * t.scale)), Math.max(1, Math.floor(h * t.scale)), 1);
      }
    }

    const texOf = (name) => (name === wire.screen ? screen : textures[name]);

    function builtin(name, u, size, z) {
      switch (name) {
        case "time": return u.time;
        case "frame": return u.frame;
        case "resolution": return [screenW, screenH];
        case "aspect": return screenW / Math.max(1, screenH);
        case "pixel_scale": return u.pixelScale;
        case "seed": return u.seed;
        case "seed_prev": return u.seedPrev;
        case "seed_mix": return u.seedMix;
        case "slice": return z;
        case "target_size": return size;
        case "opacity": return u.opacity;
      }
      return 0;
    }

    function writeField(view, [offset, kind, count, stride, source], u, size, z) {
      let v = source[0] === "param" ? params.value(source[1]) : builtin(source[1], u, size, z);
      if (!Array.isArray(v)) v = [v];
      for (let i = 0; i < count; i++) {
        const at = stride ? offset + Math.floor(i / 4) * stride + (i % 4) * 4 : offset + i * 4;
        const x = v[i] || 0;
        if (kind === "f") view.setFloat32(at, x, true);
        else if (kind === "i") view.setInt32(at, Math.round(x), true);
        else view.setUint32(at, Math.max(0, Math.round(x)), true);
      }
    }

    function setState(pl) {
      const blend = pl.targets[0] && pl.targets[0].blend;
      if (blend) {
        gl.enable(gl.BLEND);
        const [co, cs, cd] = blend.color, [ao, as, ad] = blend.alpha;
        gl.blendEquationSeparate(gl[RG_OP[co]], gl[RG_OP[ao]]);
        gl.blendFuncSeparate(gl[RG_FACTOR[cs]], gl[RG_FACTOR[cd]], gl[RG_FACTOR[as]], gl[RG_FACTOR[ad]]);
      } else gl.disable(gl.BLEND);
      const prim = pl.primitive;
      if (prim.cull === "none") gl.disable(gl.CULL_FACE);
      else { gl.enable(gl.CULL_FACE); gl.cullFace(prim.cull === "front" ? gl.FRONT : gl.BACK); }
      // y is negated in the stages, which turns the winding over.
      gl.frontFace(prim.front === "ccw" ? gl.CW : gl.CCW);
      const ds = pl.depth_stencil;
      if (ds) {
        gl.enable(gl.DEPTH_TEST);
        gl.depthFunc(gl[RG_COMPARE[ds.compare]]);
        gl.depthMask(!!ds.write);
      } else gl.disable(gl.DEPTH_TEST);
    }

    function runPass(ps, u) {
      const first = texOf(ps.color[0].target);
      const slices = ps.slices ? first.d : 1;
      for (let z = 0; z < slices; z++) {
        gl.bindFramebuffer(gl.FRAMEBUFFER, fbo);
        ps.color.forEach((c, i) => {
          const t = texOf(c.target);
          const slice = ps.slices && i === 0 ? z : c.slice;
          if (t.d > 1) gl.framebufferTextureLayer(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0 + i, t.tex, c.level, slice);
          else gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0 + i, gl.TEXTURE_2D, t.tex, c.level);
        });
        for (let i = ps.color.length; i < attached; i++) {
          gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0 + i, gl.TEXTURE_2D, null, 0);
        }
        attached = ps.color.length;
        gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.DEPTH_ATTACHMENT, gl.TEXTURE_2D,
          ps.depth ? textures[ps.depth.target].tex : null, 0);
        gl.drawBuffers(ps.color.map((_, i) => gl.COLOR_ATTACHMENT0 + i));
        const level = ps.color[0].level;
        const vw = Math.max(1, first.w >> level), vh = Math.max(1, first.h >> level);
        gl.viewport(0, 0, vw, vh);
        gl.disable(gl.SCISSOR_TEST);
        gl.colorMask(true, true, true, true);
        ps.color.forEach((c, i) => {
          if (c.load === "clear") gl.clearBufferfv(gl.COLOR, i, clearColor(c.clear, u));
        });
        if (ps.depth && ps.depth.load === "clear") {
          gl.depthMask(true);
          gl.clearBufferfv(gl.DEPTH, 0, [ps.depth.clear]);
        }
        const size = [vw, vh, first.d];
        for (const d of ps.draws) {
          const rt = d._rt, pl = rt.prog.pl;
          gl.useProgram(rt.prog.id);
          setState(pl);
          gl.bindVertexArray(rt.vao);
          for (const b of rt.blocks) {
            for (const f of b.fields) writeField(b.view, f, u, size, z);
            gl.bindBuffer(gl.UNIFORM_BUFFER, b.ubo);
            gl.bufferSubData(gl.UNIFORM_BUFFER, 0, b.bytes);
            gl.bindBufferBase(gl.UNIFORM_BUFFER, b.binding, b.ubo);
          }
          for (const binding in d.bindings) {
            const v = d.bindings[binding], n = Number(binding);
            if (v.texture !== undefined) {
              const t = texOf(v.texture);
              gl.activeTexture(gl.TEXTURE0 + n);
              gl.bindTexture(t.kind, t.tex);
              gl.bindSampler(n, samplers[v.sampler]);
            } else if (v.buffer !== undefined) {
              gl.bindBufferBase(gl.UNIFORM_BUFFER, n, buffers[v.buffer].id);
            }
          }
          const count = Array.isArray(d.count) ? params.count(d.count[1]) : d.count;
          const instances = Array.isArray(d.instances) ? params.count(d.instances[1]) : d.instances;
          const mode = gl[RG_TOPOLOGY[pl.primitive.topology]];
          if (count > 0 && instances > 0) {
            if (d.index_buffer) {
              const big = buffers[d.index_buffer].b.index_format === "uint32";
              gl.drawElementsInstanced(mode, count, big ? gl.UNSIGNED_INT : gl.UNSIGNED_SHORT,
                d.first * (big ? 4 : 2), instances);
            } else gl.drawArraysInstanced(mode, d.first, count, instances);
          }
          for (const binding in d.bindings) {
            const v = d.bindings[binding], n = Number(binding);
            if (v.texture !== undefined) {
              gl.activeTexture(gl.TEXTURE0 + n);
              gl.bindTexture(gl.TEXTURE_2D, null);
              gl.bindTexture(gl.TEXTURE_3D, null);
              gl.bindSampler(n, null);
            }
          }
        }
      }
      gl.bindVertexArray(null);
      gl.activeTexture(gl.TEXTURE0);
    }

    function resetState() {
      gl.disable(gl.BLEND);
      gl.disable(gl.CULL_FACE);
      gl.disable(gl.DEPTH_TEST);
      gl.depthMask(true);
      gl.bindFramebuffer(gl.FRAMEBUFFER, null);
    }

    let frameNo = 0;
    return {
      set onReady(f) { onReady = f; },
      get ready() { return !failed && pending === 0; },
      get settled() { return params.settled; },
      params,
      setParams(values, transition, jump) {
        params.set(values, transition);
        if (jump) params.jump();
      },
      draw(w, h, u, buf, fraction = 1) {
        params.step(performance.now() / 1000);
        if (failed || pending > 0) {
          resetState();
          gl.viewport(0, 0, w, h);
          gl.clearColor(0, 0, 0, 0);
          gl.clear(gl.COLOR_BUFFER_BIT);
          return;
        }
        const sw = Math.max(1, Math.round(w * fraction)), sh = Math.max(1, Math.round(h * fraction));
        fitScreen(sw, sh);
        const frame = Object.assign({ frame: frameNo++ }, u);
        const version = params.version;
        wire.passes.forEach((ps, i) => {
          if (ps.when === "frame") return;
          const ran = baked.get(i);
          if (ran === undefined || (ps.when === "change" && ran !== version)) {
            runPass(ps, frame);
            baked.set(i, version);
          }
        });
        for (const ps of wire.passes) if (ps.when === "frame") runPass(ps, frame);
        resetState();
        gl.viewport(0, 0, w, h);
        gl.useProgram(composite);
        gl.activeTexture(gl.TEXTURE0);
        gl.bindTexture(gl.TEXTURE_2D, screen.tex);
        gl.uniform1i(compLoc.frame, 0);
        gl.uniform4fv(compLoc.backdrop, u.backdrop);
        // A graph that answers its opacity itself is put over the backdrop whole.
        gl.uniform4f(compLoc.params, wire.opacity === "scene" ? 1 : u.opacity,
          transparent ? 1 : 0, 0, 0);
        gl.drawArrays(gl.TRIANGLES, 0, 3);
        gl.bindTexture(gl.TEXTURE_2D, null);
      },
      release() {
        dead = true;
        dropAll();
        gl.deleteProgram(composite);
        Object.values(samplers).forEach((s) => gl.deleteSampler(s));
        Object.values(buffers).forEach((b) => gl.deleteBuffer(b.id));
        Object.values(textures).forEach((t) => gl.deleteTexture(t.tex));
        if (screen) gl.deleteTexture(screen.tex);
        for (const d of draws) {
          gl.deleteVertexArray(d.vao);
          d.blocks.forEach((b) => gl.deleteBuffer(b.ubo));
        }
        gl.deleteFramebuffer(fbo);
      },
    };
  }

  // How finely to render the shader background here, measured and changed
  // without steps: puikit/backends/_render_scale.py, ported (the same
  // constants and rule). The canvas keeps the scene's own scale; a frame draws
  // a fraction of it, shown stretched (bg.draw), so nothing is rebuilt.
  const RS = { BUDGET: 0.25, MIN: 0.3, STEP: 0.05, WARM: 2, FIT: 4, NOISE: 1.15, RESIZE: 4,
    FADE_IN: 1.5, EASE: 0.5, GIVE_UP: 40, ROUNDS: 3, MOVE: 0.15 };
  function rsFit(samples) {
    const xs = samples.map(([f]) => f * f), ys = samples.map(([, ms]) => ms);
    const mx = xs.reduce((a, b) => a + b, 0) / xs.length, my = ys.reduce((a, b) => a + b, 0) / ys.length;
    const v = xs.reduce((a, x) => a + (x - mx) ** 2, 0);
    if (samples.length < 3 || v < 1e-4) return [0, my / Math.max(mx, 1e-6)];
    const b = xs.reduce((a, x, i) => a + (x - mx) * (ys[i] - my), 0) / v;
    return b <= 0 ? [0, my / Math.max(mx, 1e-6)] : [my - b * mx, b];
  }
  function rsSolve(a, b, allowed) {
    if (b <= 0 || allowed <= a) return RS.MIN;
    return Math.max(RS.MIN, Math.min(1, Math.sqrt((allowed - a) / b)));
  }
  class ScaleCalibration {
    constructor() { this.budget = RS.BUDGET; this.key = null; this.fadeIn = false; this.factor = 1; this.model = null;
      this.allowed = 0; this.cur = 1; this.measuring = false; this.frames = 0; this.samples = [];
      this.ease = null; this.doneAt = null; this.confirming = false; this.confirmLeft = 0; }
    reset() { this.key = null; this.measuring = false; this.confirming = false; this.ease = null; this.doneAt = null; }
    setBudget(b) {
      b = Math.max(0.01, Math.min(1, +b || RS.BUDGET));
      if (b === this.budget) return;
      this.budget = b;
      if (this.key !== null) this.key = ":";     // no scene's key: measured again
    }
    get pending() { return this.key === null; }
    begin(key, fadeIn, now, adaptive = true) {
      if (key === this.key) return;
      this.confirming = false;
      if (!adaptive) {   // Shader.adaptive_scale off: not measured, whole, faded in from now
        this.key = key; this.fadeIn = fadeIn; this.measuring = false; this.ease = null;
        this.doneAt = fadeIn ? now : null; this.factor = this.cur = 1; this.model = null;
        return;
      }
      const start = this.fraction(now);
      this.key = key; this.fadeIn = fadeIn;
      this.measuring = true; this.frames = 0; this.samples = []; this.ease = null; this.doneAt = null;
      this.cur = fadeIn ? RS.MIN : start;
    }
    fraction(now) {
      if (this.measuring) return this.cur;
      if (this.ease) {
        const [f0, f1, t0] = this.ease;
        let t = (now - t0) / RS.EASE;
        if (t >= 1) { this.ease = null; return f1; }
        t = t * t * (3 - 2 * t);
        return f0 + (f1 - f0) * t;
      }
      return this.factor;
    }
    record(ms, rate, now, fraction) {
      if (!this.measuring) return false;
      this.frames += 1;
      this.allowed = this.budget * 1000 / Math.max(1, rate);
      if (ms === null || this.frames <= RS.WARM) {
        if (!this.samples.length && this.frames >= RS.GIVE_UP) return this.decide(this.cur, now);
        return false;
      }
      if (fraction === undefined) fraction = this.cur;
      if (this.confirming) {
        // The rise's answer timed again, still hidden (the GPU woken from idle
        // by now), and moved by what it costs - as _render_scale's checks.
        if (Math.abs(fraction - this.cur) > 1e-3) return false;
        this.samples.push([fraction, ms]);
        if (this.samples.length < RS.RESIZE) return false;
        const sorted = this.samples.map(([, m]) => m).sort((x, y) => x - y), n = sorted.length;
        const med = n % 2 ? sorted[(n - 1) / 2] : (sorted[n / 2 - 1] + sorted[n / 2]) / 2;
        const base = this.cur;
        this.model = [0, med / Math.max(base * base, 1e-6)];
        let f = base * Math.sqrt(this.allowed / Math.max(med, 0.1));
        f = Math.max(RS.MIN, Math.min(1, Math.max(base - RS.MOVE, Math.min(base + RS.MOVE, f))));
        this.confirmLeft -= 1;
        this.cur = f;
        if (Math.abs(f - base) >= RS.STEP / 2 && this.confirmLeft > 0) {
          this.samples = []; this.frames = 0;
          return false;
        }
        this.confirming = false;
        return this.decide(f, now);
      }
      this.samples.push([fraction, ms]);
      const [a, b] = this.model = rsFit(this.samples);
      if (!this.fadeIn) {
        return this.samples.length >= RS.RESIZE ? this.decide(rsSolve(a, b, this.allowed), now) : false;
      }
      const nxt = Math.min(1, this.cur + RS.STEP);
      const spread = new Set(this.samples.map(([f]) => f.toFixed(3))).size;
      if (this.samples.length < RS.FIT || spread < 3) {
        const last = this.samples.slice(-2).map(([, m]) => m).sort((x, y) => x - y);
        const recent = last.length === 2 ? (last[0] + last[1]) / 2 : last[0];
        if (recent > this.allowed * RS.NOISE) {
          const done = this.samples.filter(([, m]) => m <= this.allowed).map(([f]) => f);
          return this.confirm(done.length ? Math.max(...done) : RS.MIN, now);
        }
        if (this.cur >= 1) return this.confirm(1, now);
        this.cur = nxt;
        return false;
      }
      if (a + b * nxt * nxt > this.allowed || this.cur >= 1)
        return this.confirm(Math.min(nxt, rsSolve(a, b, this.allowed)), now);
      this.cur = nxt;
      return false;
    }
    confirm(factor) {
      this.confirming = true; this.confirmLeft = RS.ROUNDS;
      this.cur = factor; this.samples = []; this.frames = 0;
      return false;
    }
    decide(factor, now) {
      const start = this.cur;
      this.measuring = false; this.confirming = false; this.factor = factor; this.doneAt = now;
      if (Math.abs(start - factor) > 1e-3) this.ease = [start, factor, now];
      return true;
    }
    // Hidden while a new scene is measured (the rise - soft and sharpening -
    // is never seen), then faded in from the backdrop over FADE_IN.
    opacity(now) {
      if (this.pending) return 0;
      if (!this.fadeIn) return 1;
      if (this.measuring) return 0;
      if (this.doneAt === null) return 1;
      const t = Math.min(1, (now - this.doneAt) / RS.FADE_IN);
      return t * t * (3 - 2 * t);
    }
    appearing(now) {
      return this.fadeIn && !this.measuring && this.doneAt !== null && now - this.doneAt < RS.FADE_IN;
    }
  }

  // One scene on one canvas: the background (behind the UI) or the foreground
  // (over everything, the post effect included: cleared to transparent, its
  // premultiplied colour composited by the page, taking no pointer events).
  function makeScene(canvas, transparent) {
    let gl = null, buf = null;
    let prog = null, loc = {}, graph = null;
    let current = null, rafId = 0;
    // The rest state: the scene's own clock (advanced by what is drawn, so a
    // parked scene resumes where it stopped), its rate and fade ramps, and the
    // seed (a fresh one when set, another blended in after parking).
    let clock = 0, rate = 1, fade = 1, lastTick = 0, lastDrawn = 0;
    let seed = 0, seedPrev = 0, seedMix = 1, reseedOwed = false;
    // Set when the canvas got a new frame, for the post effect to re-sample it.
    let drew = false;
    // The fraction of its scale the scene renders at (ScaleCalibration), the
    // part of the canvas the last frame drew (canvas pixels, from the bottom
    // left), and how much of the scene to show.
    const scaleCal = new ScaleCalibration();
    let sizeSeen = "", sizeSince = 0, shownPart = [1, 1], shownOpacity = 1;
    const syncPx = new Uint8Array(4);

    function ensureGl() {
      if (gl) return gl;
      // preserveDrawingBuffer so the post-effect pass can sample this canvas as
      // a texture (its content would otherwise be cleared after compositing).
      gl = canvas.getContext("webgl2", {
        premultipliedAlpha: transparent, antialias: false, preserveDrawingBuffer: true,
      });
      if (gl) {
        buf = gl.createBuffer();
        gl.bindBuffer(gl.ARRAY_BUFFER, buf);
        // One fullscreen triangle (covers the viewport, no index buffer).
        gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 3, -1, -1, 3]), gl.STATIC_DRAW);
      }
      return gl;
    }

    function drop() {
      if (graph) { graph.release(); graph = null; }
      if (prog) { gl.deleteProgram(prog); prog = null; }
    }

    function setShader(msg) {
      if (!ensureGl()) {
        console.warn("PuiKit: WebGL2 unavailable - no shader background.");
        return; // leave the plain page background
      }
      if (msg.kind === "graph" || msg.kind === "rgraph") {
        const g = msg.kind === "rgraph" ? makeRenderGraph(gl, msg.graph, transparent) : makeGraph(gl, msg);
        if (!g) return; // a broken scene degrades to no background, never throws
        drop();
        graph = g;
        graph.onReady = () => { lastDrawn = 0; wake(); };
      } else {
        const np = glLink(gl, BG_VERT, msg.source, "background shader");
        if (!np) return;
        drop();
        prog = np;
        loc = {};
        for (const n of ["resolution", "time", "opacity", "ink", "backdrop", "pixel_scale",
          "seed", "seed_prev", "seed_mix"]) {
          loc[n] = gl.getUniformLocation(prog, n);
        }
      }
      current = {
        ink: new Float32Array(msg.ink),
        backdrop: new Float32Array(msg.backdrop),
        opacity: msg.opacity,
        speed: msg.speed,
        scale: Math.max(0.1, Math.min(1, msg.resolution_scale || 1)),
        // Shader.pixel_density: render pixels per CSS pixel, at most the
        // display's own (see puikit.background.Shader.render_scale).
        density: msg.pixel_density || 0,
        reducedMotion: !!msg.reduced_motion,
        fades: msg.idle === "fade",
        frameRate: msg.frame_rate > 0 ? msg.frame_rate : DEFAULT_FPS,
        adaptive: msg.adaptive_scale !== false,
      };
      clock = 0; rate = 1; fade = 1; lastDrawn = 0;
      seed = Math.floor(Math.random() * 65536); seedPrev = seed; seedMix = 1; reseedOwed = false;
      current.id = (current.id || 0) + Math.random();
      scaleCal.reset();          // measured again, faded in
      canvas.style.opacity = "0";
      canvas.style.display = "block";
      activity.note();
      wake();
    }

    function clear() {
      current = null;
      if (gl) drop();
      // Nothing shown here any more: give the drawing buffer back (it is kept
      // with preserveDrawingBuffer), not when a scene is set again.
      canvas.width = 1;
      canvas.height = 1;
      canvas.style.display = "none";
      if (rafId) { cancelAnimationFrame(rafId); rafId = 0; }
    }

    function wake() {
      if (current && !rafId) {
        lastTick = performance.now();
        rafId = requestAnimationFrame(frame);
      }
    }
    activity.listeners.push(wake);

    function canvasSize() {
      const scale = current.density > 0
        ? Math.max(0.1, Math.min(1, current.density / dpr)) : current.scale;
      return [Math.max(1, Math.round(window.innerWidth * dpr * scale)),
        Math.max(1, Math.round(window.innerHeight * dpr * scale)), scale];
    }

    // Draw a frame at ``f`` of the scene's scale into the canvas's bottom-left
    // part, and show that part stretched over the window: the canvas's CSS box
    // grown so the part covers it, half a pixel in from the far edges, past
    // which the frame did not draw. Set with the frame, so the two land in the
    // same composite.
    function draw(f = 1) {
      const [w, h, scale] = canvasSize();
      if (canvas.width !== w || canvas.height !== h) {
        canvas.width = w;
        canvas.height = h;
      }
      const lw = w * f, lh = h * f;
      const px = Math.max(0.5, lw - (f < 1 ? 0.5 : 0)), py = Math.max(0.5, lh - (f < 1 ? 0.5 : 0));
      const cw = window.innerWidth * w / px, ch = window.innerHeight * h / py;
      canvas.style.width = cw + "px";
      canvas.style.height = ch + "px";
      canvas.style.top = (window.innerHeight - ch) + "px";
      shownPart = [px / w, py / h];
      const opacity = current.opacity * smooth(fade);
      if (transparent) {
        // Nothing of the last frame stays: what the scene leaves (alpha 0, or
        // discarded) shows what is under it.
        gl.bindFramebuffer(gl.FRAMEBUFFER, null);
        gl.viewport(0, 0, w, h);
        gl.clearColor(0, 0, 0, 0);
        gl.clear(gl.COLOR_BUFFER_BIT);
      }
      if (graph) {
        graph.draw(w, h, {
          time: clock, opacity, ink: current.ink, backdrop: current.backdrop, seed, seedPrev,
          seedMix: smooth(seedMix), pixelScale: dpr * scale * f,
        }, buf, f);
      } else {
        gl.bindFramebuffer(gl.FRAMEBUFFER, null);
        gl.viewport(0, 0, Math.ceil(lw), Math.ceil(lh));
        gl.useProgram(prog);
        gl.bindBuffer(gl.ARRAY_BUFFER, buf);
        gl.enableVertexAttribArray(0);
        gl.vertexAttribPointer(0, 2, gl.FLOAT, false, 0, 0);
        if (loc.resolution) gl.uniform2f(loc.resolution, lw, lh);
        if (loc.time) gl.uniform1f(loc.time, clock);
        if (loc.opacity) gl.uniform1f(loc.opacity, opacity);
        if (loc.ink) gl.uniform4fv(loc.ink, current.ink);
        if (loc.backdrop) gl.uniform4fv(loc.backdrop, current.backdrop);
        if (loc.pixel_scale) gl.uniform1f(loc.pixel_scale, dpr * scale * f);
        if (loc.seed) gl.uniform1f(loc.seed, seed);
        if (loc.seed_prev) gl.uniform1f(loc.seed_prev, seedPrev);
        if (loc.seed_mix) gl.uniform1f(loc.seed_mix, smooth(seedMix));
        gl.drawArrays(gl.TRIANGLES, 0, 3);
      }
      drew = true;
    }

    function frame(now) {
      rafId = 0;
      if (!current || !gl || !(prog || graph)) return;
      const dt = Math.max(0, Math.min(0.25, (now - lastTick) / 1000));
      lastTick = now;
      const used = activity.used(now);
      const still = current.reducedMotion;
      const dissolves = current.fades && !still;
      const fadeTarget = dissolves && !used ? 0 : 1;
      fade = approach(fade, fadeTarget, dt);
      rate = dissolves ? (fade > 0 ? 1 : 0) : approach(rate, used && !still ? 1 : 0, dt);
      clock += dt * smooth(rate) * current.speed;
      if (reseedOwed && used && !still) {
        seedPrev = seed; seedMix = 0;
        seed = Math.floor(Math.random() * 65536);
        reseedOwed = false;
      }
      if (seedMix < 1) seedMix = Math.min(1, seedMix + dt / SEED_BLEND_S);
      // A render graph's parameters still easing keep it drawing.
      const parked = rate <= 0 && fade === fadeTarget && !(graph && graph.settled === false);
      // The scale: measured when the scene or the settled size is new.
      const [cw0, ch0] = canvasSize();
      const sizeKey = cw0 + "x" + ch0;
      if (sizeKey !== sizeSeen) { sizeSeen = sizeKey; sizeSince = now; }
      const sec = now / 1000;
      if (now - sizeSince >= 300 && (prog || (graph && graph.ready))) {
        scaleCal.begin(current.id + ":" + sizeKey, scaleCal.pending || !scaleCal.key.startsWith(current.id + ":"), sec,
             current.adaptive !== false);
      }
      const op = scaleCal.opacity(sec);
      if (op !== shownOpacity) { shownOpacity = op; canvas.style.opacity = String(op); }
      const f = scaleCal.fraction(sec);
      const changing = scaleCal.measuring || Math.abs(f - scaleCal.factor) > 1e-4;
      // Due once the interval less half a tick has passed: the tick nearest
      // it draws, whichever side it falls (puikit/backends/_frame_gate.py).
      const interval = 1000 / current.frameRate;
      if (scaleCal.pending) {
        // Not measurable yet: hidden (opacity 0).
      } else if (scaleCal.measuring) {
        // Timed from an idle GPU to its end: a one-pixel read waits for each.
        gl.readPixels(0, 0, 1, 1, gl.RGBA, gl.UNSIGNED_BYTE, syncPx);
        const t0 = performance.now();
        lastDrawn = now;
        draw(f);
        gl.readPixels(0, 0, 1, 1, gl.RGBA, gl.UNSIGNED_BYTE, syncPx);
        scaleCal.record(performance.now() - t0, current.frameRate, sec, f);
      } else if (changing || parked || fade < 1 || lastDrawn === 0 || now - lastDrawn >= interval - 0.5 * Math.min(dt * 1000, interval)) {
        lastDrawn = now;
        draw(f);
      }
      // A scene still fading in keeps the ticks coming for its opacity.
      if (parked && !scaleCal.appearing(sec)) reseedOwed = true;
      else rafId = requestAnimationFrame(frame);
    }

    // A resize must redraw a parked scene at the new size.
    window.addEventListener("resize", () => { if (current) { lastDrawn = 0; wake(); } });

    return {
      setShader, clear,
      // A render graph's new parameter targets (Backend.set_scene_params):
      // eased from here, a parked scene drawn until they settle.
      setParams(msg) {
        if (!graph || !graph.setParams) return;
        graph.setParams(msg.values, msg.transition, current && current.reducedMotion);
        wake();
      },
      // Its share of the GPU (Backend.set_scene_budget): measured again.
      setBudget(b) { scaleCal.setBudget(b); wake(); },
      // Whether the canvas changed since the last call (the post effect asks).
      takeDrawn() { const d = drew; drew = false; return d; },
      // The part of the canvas the scene is in (bottom left), and how much of
      // it to show, for the post effect that samples the canvas.
      get part() { return shownPart; },
      get opacity() { return shownOpacity; },
    };
  }

  const bg = makeScene(bgCanvas, false);

  // The foreground's canvas: over the UI (z 1) and the post effect (z 2).
  const fgCanvas = document.createElement("canvas");
  Object.assign(fgCanvas.style, {
    position: "fixed", left: "0", top: "0", zIndex: "3", display: "none",
    pointerEvents: "none",
  });
  document.body.appendChild(fgCanvas);
  const fg = makeScene(fgCanvas, true);

  // --- WebGL post effect (CRT / phosphor) --------------------------------
  //
  // A full-frame effect composited over everything: it samples the shader
  // background canvas and the UI canvas as textures, blends them, and applies
  // the CRT look (bloom, scanlines, vignette, tint, glow, roll) to its
  // own canvas on top. That canvas is pointer-events:none, so input still
  // reaches the UI canvas beneath it.

  const fxCanvas = document.createElement("canvas");
  Object.assign(fxCanvas.style, {
    position: "fixed", left: "0", top: "0", zIndex: "2",
    display: "none", pointerEvents: "none",
  });
  document.body.appendChild(fxCanvas);

  const FX_VERT =
    "#version 300 es\nin vec2 p; out vec2 vUV;" +
    "void main(){ vUV = p*0.5+0.5; gl_Position = vec4(p,0.0,1.0); }";
  // The look is macOS's (xefm#1034), whose colour stages are Core Image's
  // built-in filters, so the others match them: on the UI only, in linear
  // light - CIColorMonochrome (the luma, Rec. 709, overlaid with the tint),
  // CIColorControls (contrast about 0.5, then saturation about the luma, then
  // brightness added) and CIBloom (the brighter of the frame and a Gaussian
  // blur of it, radius as sigma, times the intensity). Then the UI over the
  // background, then macOS's layers over both: dark rows 2 pt in 4 from the
  // top, a vignette on an ellipse fitting the window (clear to 0.55 of the
  // half-extent, darkest at 1.45), and the roll band (144 pt, brightest 85 %
  // down it). Flicker is not drawn (macOS draws none).
  const FX_FRAG = `#version 300 es
precision highp float;
uniform sampler2D uUI;
uniform sampler2D uBg;
uniform vec2 uRes;           // pixels
uniform float uDpr;          // pixels a point
uniform vec3 uTint;          // linear
uniform float uHasTint, uHasBg;
uniform vec2 uBgPart;        // the canvas's part the scene is in (bg.part)
uniform float uBgOpacity;
uniform vec3 uControls;      // contrast, saturation, brightness (glow); 1, 1, 0 for none
uniform float uBloom, uBloomRadius, uScanline, uVignette;
uniform float uRollTop, uRollAlpha;   // the band's top (points from the top), its peak alpha
uniform vec3 uRollColor;
in vec2 vUV;
out vec4 outColor;
const vec3 L709 = vec3(0.2125, 0.7154, 0.0721);
vec3 toLin(vec3 c) { return mix(c / 12.92, pow((c + 0.055) / 1.055, vec3(2.4)), step(0.04045, c)); }
vec3 toSrgb(vec3 l) { l = clamp(l, 0.0, 1.0);
  return mix(l * 12.92, 1.055 * pow(l, vec3(1.0 / 2.4)) - 0.055, step(0.0031308, l)); }
// The UI's colour at uv, graded, linear and premultiplied.
vec4 graded(vec2 uv) {
  vec4 ui = texture(uUI, uv);
  vec3 c = toLin(ui.rgb);
  if (uHasTint > 0.5) {
    float l = dot(c, L709);
    c = mix(2.0 * l * uTint, 1.0 - 2.0 * (1.0 - l) * (1.0 - uTint), step(0.5, l));
  }
  c = (c - 0.5) * uControls.x + 0.5;
  float l2 = dot(c, L709);
  c = l2 + uControls.y * (c - l2) + uControls.z;
  return vec4(c * ui.a, ui.a);
}
void main() {
  vec2 uv = vUV;
  vec4 ui = graded(uv);
  if (uBloom > 0.0 && uBloomRadius > 0.0) {
    // A Gaussian of sigma = radius, from three rings of eight taps.
    vec4 sum = ui * 0.2;
    float wsum = 0.2;
    vec2 px = 1.0 / uRes;
    for (int r = 1; r <= 3; r++) {
      float d = float(r) * 0.75 * uBloomRadius;
      float w = exp(-d * d / (2.0 * uBloomRadius * uBloomRadius)) * float(r);
      for (int i = 0; i < 8; i++) {
        float a = (float(i) + 0.5 * float(r)) / 8.0 * 6.2831853;
        sum += graded(uv + vec2(cos(a), sin(a)) * d * px) * w;
        wsum += w;
      }
    }
    ui = max(ui, uBloom * sum / wsum);
  }
  // The UI over the background (in its own encoding, as the compositor does).
  vec3 bg = uHasBg > 0.5 ? texture(uBg, uv * uBgPart).rgb * uBgOpacity : vec3(0.094);
  float a = clamp(ui.a, 0.0, 1.0);
  vec3 uiS = a > 0.0 ? toSrgb(ui.rgb / a) : vec3(0.0);
  vec3 col = mix(bg, uiS, a);
  // macOS's layers over both, in order: scanlines, vignette, the roll band.
  float yPt = (1.0 - uv.y) * uRes.y / uDpr;
  if (uScanline > 0.0 && fract(yPt / 4.0) < 0.5) col *= 1.0 - min(uScanline, 0.7);
  if (uVignette > 0.0) {
    float d = length((uv - 0.5) / 0.5);
    col *= 1.0 - min(uVignette, 1.0) * clamp((d - 0.55) / 0.9, 0.0, 1.0);
  }
  if (uRollAlpha > 0.0) {
    float pos = (yPt - uRollTop) / 144.0;
    if (pos > 0.0 && pos < 1.0) {
      float k = pos <= 0.85 ? pos / 0.85 : (1.0 - pos) / 0.15;
      col = mix(col, uRollColor, uRollAlpha * k);
    }
  }
  outColor = vec4(col, 1.0);
}`;

  const fx = (function () {
    let gl = null, prog = null, buf = null, loc = {}, uiTex = null, bgTex = null;
    let current = null, rafId = 0;

    function makeTex() {
      const t = gl.createTexture();
      gl.bindTexture(gl.TEXTURE_2D, t);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, 1, 1, 0, gl.RGBA, gl.UNSIGNED_BYTE,
        new Uint8Array([24, 24, 24, 255]));
      return t;
    }
    function compile(type, src) {
      const s = gl.createShader(type);
      gl.shaderSource(s, src); gl.compileShader(s);
      if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) {
        console.warn("PuiKit post-effect shader failed:", gl.getShaderInfoLog(s));
        return null;
      }
      return s;
    }
    function ensureGl() {
      if (gl) return gl;
      gl = fxCanvas.getContext("webgl2", { premultipliedAlpha: false, antialias: false });
      if (!gl) return null;
      buf = gl.createBuffer();
      gl.bindBuffer(gl.ARRAY_BUFFER, buf);
      gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 3, -1, -1, 3]), gl.STATIC_DRAW);
      const vs = compile(gl.VERTEX_SHADER, FX_VERT);
      const fs = compile(gl.FRAGMENT_SHADER, FX_FRAG);
      const p = gl.createProgram();
      gl.attachShader(p, vs); gl.attachShader(p, fs); gl.linkProgram(p);
      if (!gl.getProgramParameter(p, gl.LINK_STATUS)) {
        console.warn("PuiKit post-effect link failed:", gl.getProgramInfoLog(p));
        gl = null; return null;
      }
      prog = p;
      for (const u of ["uUI", "uBg", "uBgPart", "uBgOpacity", "uRes", "uDpr", "uTint", "uHasTint",
        "uHasBg", "uControls", "uBloom", "uBloomRadius", "uScanline", "uVignette",
        "uRollTop", "uRollAlpha", "uRollColor"]) {
        loc[u] = gl.getUniformLocation(prog, u);
      }
      loc.p = gl.getAttribLocation(prog, "p");
      gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, true); // canvas top row -> texture top
      uiTex = makeTex();
      bgTex = makeTex();
      return gl;
    }

    // Anything to composite (drop_shadow alone is drawn with the text).
    function composites(msg) {
      return !!(msg.tint || msg.bloom > 0 || msg.scanline > 0 || msg.vignette > 0 ||
        msg.glow > 0 || msg.roll > 0);
    }

    function setEffect(msg) {
      if (!ensureGl()) {
        console.warn("PuiKit: WebGL2 unavailable - no post effect.");
        return;
      }
      const lin = (v) => { v /= 255; return v <= 0.04045 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); };
      const g = msg.glow || 0, bl = msg.bloom || 0;
      const tint = msg.tint || null;
      // The roll band's colour, as macOS's: the tint (or a phosphor green)
      // lifted by 110 a channel.
      const rc = (tint || [170, 255, 185]).slice(0, 3).map((c) => Math.min(255, c + 110) / 255);
      current = {
        tint: tint ? tint.slice(0, 3).map(lin) : null,
        bloom: bl, scanline: msg.scanline || 0, vignette: msg.vignette || 0,
        roll: msg.roll || 0,
        // CIColorControls as macOS sets it for glow.
        controls: [1 + g * 0.15, 1 + g * 0.4, g * 0.12],
        // CIBloom's radius, capped below the scanline pitch when lines are drawn.
        bloomRadius: (msg.scanline > 0 ? Math.min(bl * 18, 2) : bl * 18),
        rollColor: rc,
      };
      roll.next = performance.now() + rand(5000, 13000);
      roll.start = 0;
      fxUiDirty = true;
      drawnW = 0;
      fxCanvas.style.display = "block";
      if (!rafId) rafId = requestAnimationFrame(frame);
    }
    function clear() {
      current = null;
      fxCanvas.style.display = "none";
      if (rafId) { cancelAnimationFrame(rafId); rafId = 0; }
    }

    // The roll stops with the background when the page goes idle (and Python
    // drops it under reduced motion).
    let drawnW = 0, drawnH = 0, wasRolling = false;
    // The roll, as macOS schedules it: a band sweeps down over 1.6-3.2 s every
    // 5-13 s, starting only while the page is used; one under way finishes.
    const roll = { next: 0, start: 0, dur: 0 };
    function rand(a, b) { return a + Math.random() * (b - a); }

    function frame(now) {
      rafId = 0;
      if (!current || !gl) return;
      rafId = requestAnimationFrame(frame);
      const used = activity.used(now);
      let rollTop = 0, rollOn = false;
      if (current.roll > 0) {
        if (!roll.start && used && now >= roll.next) { roll.start = now; roll.dur = rand(1600, 3200); }
        if (roll.start) {
          const p = (now - roll.start) / roll.dur;
          if (p >= 1) { roll.start = 0; roll.next = now + rand(5000, 13000); }
          else { rollOn = true; rollTop = p * (window.innerHeight + 144) - 144; }
        }
      }
      const moving = rollOn || wasRolling;
      wasRolling = rollOn;
      const w = Math.max(1, Math.round(window.innerWidth * dpr));
      const h = Math.max(1, Math.round(window.innerHeight * dpr));
      const hasBg = bgCanvas.style.display !== "none";
      const bgChanged = bg.takeDrawn();
      // Nothing changed: the last composite still stands.
      if (!moving && !fxUiDirty && !bgChanged && w === drawnW && h === drawnH) return;
      drawnW = w; drawnH = h;
      if (fxCanvas.width !== w || fxCanvas.height !== h) { fxCanvas.width = w; fxCanvas.height = h; }
      fxCanvas.style.width = window.innerWidth + "px";
      fxCanvas.style.height = window.innerHeight + "px";

      // Re-upload the UI and the background only when they changed.
      if (fxUiDirty) {
        gl.bindTexture(gl.TEXTURE_2D, uiTex);
        gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, canvas);
        fxUiDirty = false;
      }
      if (hasBg && bgChanged) {
        gl.bindTexture(gl.TEXTURE_2D, bgTex);
        gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, bgCanvas);
      }

      gl.viewport(0, 0, w, h);
      gl.useProgram(prog);
      gl.bindBuffer(gl.ARRAY_BUFFER, buf);
      gl.enableVertexAttribArray(loc.p);
      gl.vertexAttribPointer(loc.p, 2, gl.FLOAT, false, 0, 0);
      gl.activeTexture(gl.TEXTURE0); gl.bindTexture(gl.TEXTURE_2D, uiTex); gl.uniform1i(loc.uUI, 0);
      gl.activeTexture(gl.TEXTURE1); gl.bindTexture(gl.TEXTURE_2D, bgTex); gl.uniform1i(loc.uBg, 1);
      const t = current;
      gl.uniform2f(loc.uRes, w, h);
      gl.uniform1f(loc.uDpr, dpr);
      gl.uniform3fv(loc.uTint, t.tint || [0, 0, 0]);
      gl.uniform1f(loc.uHasTint, t.tint ? 1 : 0);
      gl.uniform1f(loc.uHasBg, hasBg ? 1 : 0);
      gl.uniform2f(loc.uBgPart, bg.part[0], bg.part[1]);
      gl.uniform1f(loc.uBgOpacity, bg.opacity);
      gl.uniform3fv(loc.uControls, t.controls);
      gl.uniform1f(loc.uBloom, t.bloom);
      gl.uniform1f(loc.uBloomRadius, t.bloomRadius * dpr);
      gl.uniform1f(loc.uScanline, t.scanline);
      gl.uniform1f(loc.uVignette, t.vignette);
      gl.uniform1f(loc.uRollTop, rollTop);
      gl.uniform1f(loc.uRollAlpha, rollOn ? t.roll * 0.9 : 0);
      gl.uniform3fv(loc.uRollColor, t.rollColor);
      gl.drawArrays(gl.TRIANGLES, 0, 3);
    }

    return { setEffect, clear, composites };
  })();

  // --- go ----------------------------------------------------------------

  canvas.focus();
  connect();
})();
