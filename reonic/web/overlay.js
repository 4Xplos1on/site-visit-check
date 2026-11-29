/**
 * SiteGate AR Box Overlay Module (reonic/web/overlay.js)
 *
 * Pure still-photo bounding-box renderer for SiteGate (`explore/reonic`).
 * Ported from Matej's AR coach (`computeContainRect`, `drawBoxesOnCanvas`,
 * `SEVERITY_COLORS`) and adapted to SiteGate's `photo_triage[].bounding_boxes`:
 *   { label, box_2d: [ymin, xmin, ymax, xmax] (0..1000), severity }
 *
 * Invariants:
 *   - Draws ONLY on a visible still <img> (e.g. #hudImg), never over live <video>.
 *   - Drops invalid boxes (out of 0..1000 range, inverted, zero area, non-numeric, > maxBoxes).
 *   - Plain-word labels only; strips euro / currency figures everywhere.
 *   - Matches CSS `object-fit: contain` accurately, including on window resize.
 *
 * Browser global: window.SiteGateOverlay
 * Node export:    module.exports
 */
(function (root) {
  "use strict";

  const DEFAULT_MAX_BOXES = 4;
  const MAX_LABEL_CHARS = 52;

  const SEVERITY_COLORS = Object.freeze({
    // SiteGate canonical severities
    high: Object.freeze({
      stroke: "#ef4444",
      fill: "rgba(239, 68, 68, 0.18)",
      badgeBg: "#991b1b",
      badgeText: "#fee2e2",
    }),
    medium: Object.freeze({
      stroke: "#f59e0b",
      fill: "rgba(245, 158, 11, 0.16)",
      badgeBg: "#92400e",
      badgeText: "#fef3c7",
    }),
    info: Object.freeze({
      stroke: "#38bdf8",
      fill: "rgba(56, 189, 248, 0.13)",
      badgeBg: "#075985",
      badgeText: "#e0f2fe",
    }),
    low: Object.freeze({
      stroke: "#38bdf8",
      fill: "rgba(56, 189, 248, 0.13)",
      badgeBg: "#075985",
      badgeText: "#e0f2fe",
    }),
    // Compatibility aliases from Matej's AR coach
    action: Object.freeze({
      stroke: "#ef4444",
      fill: "rgba(239, 68, 68, 0.18)",
      badgeBg: "#991b1b",
      badgeText: "#fee2e2",
    }),
    warning: Object.freeze({
      stroke: "#f59e0b",
      fill: "rgba(245, 158, 11, 0.16)",
      badgeBg: "#92400e",
      badgeText: "#fef3c7",
    }),
    ok: Object.freeze({
      stroke: "#22c55e",
      fill: "rgba(34, 197, 94, 0.14)",
      badgeBg: "#166534",
      badgeText: "#dcfce7",
    }),
  });

  const UPPERCASE_ACRONYMS = new Set([
    "HAK",
    "NAR",
    "PV",
    "DIN",
    "DHW",
    "LED",
    "LCD",
    "AC",
    "DC",
    "HP",
    "SLS",
    "FI",
    "RCD",
    "EV",
  ]);

  // Strip currency figures and euro markers so no unverified euro numbers appear on screen.
  const EURO_PREFIX_RE =
    /~?\s*(?:€|\bEUR\b|\beuros?\b)\s*(?:~|approx\.?|about|ca\.?)?\s*\d[\d.,\s']*(?:[kKmM]\b)?\+?(?:\s*(?:[-–—]|to)\s*~?\s*(?:€|\bEUR\b|\beuros?\b)?\s*(?:~|approx\.?|about|ca\.?)?\s*\d[\d.,\s']*(?:[kKmM]\b)?\+?)?/gi;
  const EURO_SUFFIX_RE =
    /(?:~|approx\.?|about|ca\.?)?\s*\d[\d.,\s']*(?:[kKmM]\b)?\+?(?:\s*(?:[-–—]|to)\s*(?:~|approx\.?|about|ca\.?)?\s*\d[\d.,\s']*(?:[kKmM]\b)?\+?)?\s*(?:€|\bEUR\b|\beuros?\b)/gi;
  const EURO_STRAY_RE = /€|\bEUR\b|\beuros?\b/gi;

  function stripEuroFigures(text) {
    if (text == null) return "";
    let s = String(text);
    s = s.replace(EURO_PREFIX_RE, " ");
    s = s.replace(EURO_SUFFIX_RE, " ");
    s = s.replace(EURO_STRAY_RE, " ");
    // Remove empty wrappers or dangling punctuation left behind after stripping
    s = s.replace(/\(\s*[-–—,:;·~+]*\s*\)/g, " ");
    s = s.replace(/\[\s*[-–—,:;·~+]*\s*\]/g, " ");
    s = s.replace(/\s+/g, " ").trim();
    s = s.replace(/^[-–—,:;·/|~+]+\s*/, "").replace(/\s*[-–—,:;·/|~+]+$/, "").trim();
    return s;
  }

  function formatPlainLabel(rawLabel, fallback = "Flagged area") {
    let s = stripEuroFigures(rawLabel);
    if (!s) return fallback;
    // Convert snake_case / kebab_case tokens into plain words
    s = s.replace(/[_]+/g, " ").replace(/\s+/g, " ").trim();
    if (!s) return fallback;

    const words = s.split(" ").map((word, idx) => {
      const upper = word.toUpperCase();
      if (UPPERCASE_ACRONYMS.has(upper)) return upper;
      if (idx === 0 && word === word.toLowerCase()) {
        return word.charAt(0).toUpperCase() + word.slice(1);
      }
      return word;
    });

    const plain = words.join(" ").trim();
    if (!plain) return fallback;
    return plain.length > MAX_LABEL_CHARS
      ? plain.slice(0, MAX_LABEL_CHARS - 1).trimEnd() + "…"
      : plain;
  }

  function normalizeSeverity(severity) {
    if (typeof severity !== "string") return "info";
    const key = severity.trim().toLowerCase();
    return Object.prototype.hasOwnProperty.call(SEVERITY_COLORS, key) ? key : "info";
  }

  /**
   * Filter and normalize SiteGate bounding boxes.
   * Drops boxes that are malformed, out of [0, 1000], inverted, zero-area,
   * or beyond `maxBoxes` (default 4).
   */
  function validBoxes(boxes, maxBoxes = DEFAULT_MAX_BOXES) {
    if (!Array.isArray(boxes) || boxes.length === 0) return [];
    const limit =
      typeof maxBoxes === "number" && Number.isFinite(maxBoxes)
        ? Math.max(0, Math.floor(maxBoxes))
        : DEFAULT_MAX_BOXES;
    if (limit === 0) return [];

    const out = [];
    for (let i = 0; i < boxes.length && out.length < limit; i++) {
      const b = boxes[i];
      if (!b || typeof b !== "object" || Array.isArray(b)) continue;
      const coords = b.box_2d;
      if (!Array.isArray(coords) || coords.length !== 4) continue;

      const ymin = coords[0];
      const xmin = coords[1];
      const ymax = coords[2];
      const xmax = coords[3];

      if (
        typeof ymin !== "number" ||
        typeof xmin !== "number" ||
        typeof ymax !== "number" ||
        typeof xmax !== "number"
      ) {
        continue;
      }
      if (
        !Number.isFinite(ymin) ||
        !Number.isFinite(xmin) ||
        !Number.isFinite(ymax) ||
        !Number.isFinite(xmax)
      ) {
        continue;
      }
      if (ymin < 0 || xmin < 0 || ymax > 1000 || xmax > 1000) continue;
      if (ymin >= ymax || xmin >= xmax) continue;

      const clean = {
        label: formatPlainLabel(b.label),
        box_2d: [ymin, xmin, ymax, xmax],
        severity: normalizeSeverity(b.severity),
      };
      if (typeof b.note === "string") {
        const cleanNote = formatPlainLabel(b.note, "");
        if (cleanNote) clean.note = cleanNote;
      }
      out.push(clean);
    }
    return out;
  }

  /**
   * Compute the rendered rectangle of media (mediaW x mediaH) fitted inside
   * a stage (stageW x stageH) with CSS `object-fit: contain`.
   */
  function computeContainRect(stageW, stageH, mediaW, mediaH) {
    if (
      !Number.isFinite(stageW) ||
      !Number.isFinite(stageH) ||
      stageW <= 0 ||
      stageH <= 0
    ) {
      return { x: 0, y: 0, w: 0, h: 0 };
    }
    if (
      !Number.isFinite(mediaW) ||
      !Number.isFinite(mediaH) ||
      mediaW <= 0 ||
      mediaH <= 0
    ) {
      return { x: 0, y: 0, w: stageW, h: stageH };
    }
    const stageRatio = stageW / stageH;
    const mediaRatio = mediaW / mediaH;
    if (mediaRatio > stageRatio) {
      const w = stageW;
      const h = stageW / mediaRatio;
      return { x: 0, y: (stageH - h) / 2, w, h };
    }
    const h = stageH;
    const w = stageH * mediaRatio;
    return { x: (stageW - w) / 2, y: 0, w, h };
  }

  /**
   * Scale a validated [ymin, xmin, ymax, xmax] box on 0..1000 into pixel coordinates
   * inside a contain rect `{ x, y, w, h }`.
   */
  function scaleBoxToRect(box2d, containRect) {
    const [ymin, xmin, ymax, xmax] = box2d;
    return {
      x: containRect.x + (xmin / 1000) * containRect.w,
      y: containRect.y + (ymin / 1000) * containRect.h,
      w: ((xmax - xmin) / 1000) * containRect.w,
      h: ((ymax - ymin) / 1000) * containRect.h,
    };
  }

  /**
   * Clear a canvas immediately and detach it from resize redraws.
   */
  const activeBindings = new Map(); // canvas -> { imgEl, src, boxes, maxBoxes, gen, onLoad, ro }
  let resizeListenerBound = false;

  function unbindCanvas(canvas) {
    const prev = activeBindings.get(canvas);
    if (!prev) return;
    if (prev.onLoad && prev.imgEl && typeof prev.imgEl.removeEventListener === "function") {
      prev.imgEl.removeEventListener("load", prev.onLoad);
    }
    if (prev.ro && typeof prev.ro.disconnect === "function") {
      prev.ro.disconnect();
    }
    activeBindings.delete(canvas);
  }

  function clearCanvasSurface(canvas) {
    if (!canvas || typeof canvas.getContext !== "function") return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    if (typeof ctx.setTransform === "function") {
      ctx.setTransform(1, 0, 0, 1, 0, 0);
    }
    ctx.clearRect(0, 0, canvas.width || 0, canvas.height || 0);
  }

  function clear(canvas) {
    if (!canvas) return;
    unbindCanvas(canvas);
    clearCanvasSurface(canvas);
  }

  /**
   * Low-level box renderer ported from Matej's AR coach.
   * Optional `stageRect` lets callers place the contain rect inside an offset
   * child element (e.g. #hudImg centered inside #hudBox).
   */
  function drawBoxesOnCanvas(canvas, objects, mediaW, mediaH, stageRect, maxBoxes = DEFAULT_MAX_BOXES) {
    if (!canvas || typeof canvas.getContext !== "function") return 0;

    const rect =
      typeof canvas.getBoundingClientRect === "function"
        ? canvas.getBoundingClientRect()
        : { left: 0, top: 0, width: canvas.width || 0, height: canvas.height || 0 };
    const dpr = (typeof window !== "undefined" && window.devicePixelRatio) || 1;
    const cw = Math.max(0, Math.round(rect.width));
    const ch = Math.max(0, Math.round(rect.height));

    if (cw === 0 || ch === 0) {
      clearCanvasSurface(canvas);
      return 0;
    }

    canvas.width = Math.round(cw * dpr);
    canvas.height = Math.round(ch * dpr);

    const ctx = canvas.getContext("2d");
    if (!ctx) return 0;
    if (typeof ctx.setTransform === "function") {
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    }
    ctx.clearRect(0, 0, cw, ch);

    const cleaned = validBoxes(objects, maxBoxes);
    if (!cleaned.length) return 0;

    let fit;
    if (
      stageRect &&
      Number.isFinite(stageRect.width) &&
      Number.isFinite(stageRect.height) &&
      stageRect.width > 0 &&
      stageRect.height > 0
    ) {
      const inner = computeContainRect(stageRect.width, stageRect.height, mediaW, mediaH);
      fit = {
        x: (stageRect.left - rect.left) + inner.x,
        y: (stageRect.top - rect.top) + inner.y,
        w: inner.w,
        h: inner.h,
      };
    } else {
      fit = computeContainRect(cw, ch, mediaW, mediaH);
    }

    if (fit.w <= 0 || fit.h <= 0) return 0;

    const placedPills = [];
    function overlapsAny(rx, ry, rw, rh) {
      return placedPills.some(
        (p) =>
          rx < p.x + p.w + 4 &&
          rx + rw + 4 > p.x &&
          ry < p.y + p.h + 3 &&
          ry + rh + 3 > p.y
      );
    }

    let drawnCount = 0;
    for (const obj of cleaned) {
      const px = scaleBoxToRect(obj.box_2d, fit);
      const { x, y, w, h } = px;
      if (w < 4 || h < 4) continue;

      const pal = SEVERITY_COLORS[obj.severity] || SEVERITY_COLORS.info;
      ctx.fillStyle = pal.fill;
      ctx.fillRect(x, y, w, h);

      ctx.strokeStyle = pal.stroke;
      ctx.lineWidth = 1.5;
      ctx.strokeRect(x, y, w, h);

      const corner = Math.min(18, w * 0.25, h * 0.25);
      ctx.lineWidth = 3.2;
      ctx.beginPath();
      ctx.moveTo(x, y + corner); ctx.lineTo(x, y); ctx.lineTo(x + corner, y);
      ctx.moveTo(x + w - corner, y); ctx.lineTo(x + w, y); ctx.lineTo(x + w, y + corner);
      ctx.moveTo(x + w, y + h - corner); ctx.lineTo(x + w, y + h); ctx.lineTo(x + w - corner, y + h);
      ctx.moveTo(x + corner, y + h); ctx.lineTo(x, y + h); ctx.lineTo(x, y + h - corner);
      ctx.stroke();

      const fullText = formatPlainLabel(
        obj.note ? `${obj.label} · ${obj.note}` : obj.label
      );

      ctx.font = "600 12px -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif";
      const textW =
        typeof ctx.measureText === "function"
          ? ctx.measureText(fullText).width
          : fullText.length * 7;
      // Clamp label pills inside the letterboxed rendered image rect (never spill into pillarbox bars!)
      const imgMinX = fit.x + 4;
      const imgMaxX = Math.max(imgMinX + 24, fit.x + fit.w - 4);
      const imgMinY = fit.y + 4;
      const imgMaxY = Math.max(imgMinY + 22, fit.y + fit.h - 4);
      const pillW = Math.min(Math.max(24, imgMaxX - imgMinX), textW + 14);
      const pillH = 22;
      const pillX = Math.max(imgMinX, Math.min(x, imgMaxX - pillW));

      const candidateYs = [
        y - pillH - 4,
        y + 5,
        y + h - pillH - 5,
        y + h + 4,
      ].map((cy) => Math.max(imgMinY, Math.min(cy, imgMaxY - pillH)));

      let pillY = candidateYs[0];
      let placed = false;
      for (const cy of candidateYs) {
        if (!overlapsAny(pillX, cy, pillW, pillH)) {
          pillY = cy;
          placed = true;
          break;
        }
      }
      if (!placed) {
        for (let step = 1; step <= 6; step++) {
          const cy = Math.min(imgMaxY - pillH, pillY + step * (pillH + 4));
          if (!overlapsAny(pillX, cy, pillW, pillH)) {
            pillY = cy;
            break;
          }
        }
      }
      placedPills.push({ x: pillX, y: pillY, w: pillW, h: pillH });

      ctx.fillStyle = pal.badgeBg;
      ctx.beginPath();
      if (typeof ctx.roundRect === "function") {
        ctx.roundRect(pillX, pillY, pillW, pillH, 5);
      } else {
        ctx.rect(pillX, pillY, pillW, pillH);
      }
      ctx.fill();
      ctx.strokeStyle = pal.stroke;
      ctx.lineWidth = 1;
      ctx.stroke();

      ctx.fillStyle = pal.badgeText;
      ctx.fillText(fullText, pillX + 7, pillY + 15, pillW - 14);
      drawnCount++;
    }
    return drawnCount;
  }

  function isStillImageElement(el) {
    if (!el || typeof el !== "object") return false;
    const tag = String(el.tagName || el.nodeName || "").toUpperCase();
    return tag === "IMG";
  }

  function isElementVisible(el) {
    if (!el) return false;
    if (el.isConnected === false) return false;
    if (el.style && el.style.display === "none") return false;
    if (typeof window !== "undefined" && typeof window.getComputedStyle === "function") {
      try {
        const cs = window.getComputedStyle(el);
        if (cs && (cs.display === "none" || cs.visibility === "hidden")) return false;
      } catch {
        // Ignore in non-DOM test environments
      }
    }
    return true;
  }

  function getImageSourceKey(imgEl) {
    return String(imgEl.currentSrc || imgEl.src || "");
  }

  function renderBoundCanvas(canvas, binding) {
    const { imgEl, src, boxes } = binding;
    if (!isStillImageElement(imgEl) || !isElementVisible(imgEl)) {
      clearCanvasSurface(canvas);
      return 0;
    }
    // Never draw stale boxes if the <img> src changed underneath us.
    if (src && getImageSourceKey(imgEl) !== src) {
      clear(canvas);
      return 0;
    }
    const mediaW = imgEl.naturalWidth || 0;
    const mediaH = imgEl.naturalHeight || 0;
    if (!mediaW || !mediaH) {
      clearCanvasSurface(canvas);
      return 0;
    }
    const imgRect =
      typeof imgEl.getBoundingClientRect === "function"
        ? imgEl.getBoundingClientRect()
        : null;
    if (imgRect && (imgRect.width <= 0 || imgRect.height <= 0)) {
      clearCanvasSurface(canvas);
      return 0;
    }
    return drawBoxesOnCanvas(canvas, boxes, mediaW, mediaH, imgRect, binding.maxBoxes);
  }

  function ensureResizeListener() {
    if (resizeListenerBound) return;
    if (typeof window === "undefined" || typeof window.addEventListener !== "function") {
      return;
    }
    resizeListenerBound = true;
    window.addEventListener("resize", () => {
      for (const [canvas, binding] of Array.from(activeBindings.entries())) {
        if (canvas.isConnected === false) {
          unbindCanvas(canvas);
          continue;
        }
        renderBoundCanvas(canvas, binding);
      }
    });
  }

  /**
   * Draw validated SiteGate bounding boxes onto `canvas` aligned to still photo `imgEl`.
   * Never draws over <video> or hidden/changed images; redraws automatically on resize.
   */
  function draw(canvas, imgEl, boxes, maxBoxes = DEFAULT_MAX_BOXES) {
    if (!canvas) return 0;
    unbindCanvas(canvas);

    // Strictly still <img> only — never live video.
    if (!isStillImageElement(imgEl)) {
      clearCanvasSurface(canvas);
      return 0;
    }

    const cleaned = validBoxes(boxes, maxBoxes);
    if (!cleaned.length || !isElementVisible(imgEl)) {
      clearCanvasSurface(canvas);
      return 0;
    }

    const binding = {
      imgEl,
      src: getImageSourceKey(imgEl),
      boxes: cleaned,
      maxBoxes,
      onLoad: null,
      ro: null,
    };
    activeBindings.set(canvas, binding);
    ensureResizeListener();

    if (typeof ResizeObserver === "function") {
      try {
        const ro = new ResizeObserver(() => {
          const cur = activeBindings.get(canvas);
          if (cur === binding) renderBoundCanvas(canvas, binding);
        });
        ro.observe(canvas);
        ro.observe(imgEl);
        binding.ro = ro;
      } catch {
        // Ignore if mock element cannot be observed
      }
    }

    // If image hasn't finished decoding yet, clear stale boxes and draw once loaded.
    if (!imgEl.complete || !imgEl.naturalWidth || !imgEl.naturalHeight) {
      clearCanvasSurface(canvas);
      if (typeof imgEl.addEventListener === "function") {
        const onLoad = () => {
          imgEl.removeEventListener("load", onLoad);
          const cur = activeBindings.get(canvas);
          if (cur === binding) {
            binding.src = getImageSourceKey(imgEl);
            renderBoundCanvas(canvas, binding);
          }
        };
        binding.onLoad = onLoad;
        imgEl.addEventListener("load", onLoad);
      }
      return 0;
    }

    return renderBoundCanvas(canvas, binding);
  }

  const api = {
    draw,
    clear,
    validBoxes,
    computeContainRect,
    scaleBoxToRect,
    drawBoxesOnCanvas,
    formatPlainLabel,
    stripEuroFigures,
    SEVERITY_COLORS,
  };

  if (typeof root !== "undefined" && root) {
    root.SiteGateOverlay = api;
  }
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
})(typeof window !== "undefined" ? window : globalThis);
