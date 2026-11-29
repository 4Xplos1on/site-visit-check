import test from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const overlay = require("../web/overlay.js");
const resize = require("../web/image_resize.js");

const {
  computeContainRect,
  scaleBoxToRect,
  validBoxes,
  formatPlainLabel,
  stripEuroFigures,
  draw,
  clear,
  drawBoxesOnCanvas,
  SEVERITY_COLORS,
} = overlay;

const {
  computeTargetSize,
  estimateDataUrlBytes,
  normalizeOptions,
  resizeFile,
} = resize;

function assertClose(actual, expected, eps = 1e-6, label = "") {
  assert.ok(
    Math.abs(actual - expected) <= eps,
    `${label} expected ~${expected}, got ${actual}`
  );
}

function makeMockCanvas(width = 400, height = 300, left = 0, top = 0) {
  const calls = [];
  const ctx = {
    fillStyle: "",
    strokeStyle: "",
    lineWidth: 1,
    font: "",
    setTransform(...args) { calls.push(["setTransform", args]); },
    clearRect(...args) { calls.push(["clearRect", args]); },
    fillRect(...args) { calls.push(["fillRect", args]); },
    strokeRect(...args) { calls.push(["strokeRect", args]); },
    beginPath() { calls.push(["beginPath"]); },
    moveTo(...args) { calls.push(["moveTo", args]); },
    lineTo(...args) { calls.push(["lineTo", args]); },
    rect(...args) { calls.push(["rect", args]); },
    roundRect(...args) { calls.push(["roundRect", args]); },
    fill() { calls.push(["fill"]); },
    stroke() { calls.push(["stroke"]); },
    measureText(txt) { return { width: String(txt).length * 7 }; },
    fillText(...args) { calls.push(["fillText", args]); },
  };
  return {
    width,
    height,
    isConnected: true,
    calls,
    ctx,
    getBoundingClientRect() {
      return { left, top, width, height };
    },
    getContext(kind) {
      return kind === "2d" ? ctx : null;
    },
  };
}

/* ==================== computeContainRect ==================== */

test("computeContainRect: landscape media in square container (top/bottom letterbox)", () => {
  // 16:9 media inside 400x400 stage -> w=400, h=225, y=(400-225)/2 = 87.5
  const fit = computeContainRect(400, 400, 1600, 900);
  assertClose(fit.x, 0, 1e-6, "x");
  assertClose(fit.y, 87.5, 1e-6, "y");
  assertClose(fit.w, 400, 1e-6, "w");
  assertClose(fit.h, 225, 1e-6, "h");
});

test("computeContainRect: portrait media in landscape container (left/right pillarbox)", () => {
  // 3:4 portrait media inside 800x400 stage -> h=400, w=300, x=(800-300)/2 = 250
  const fit = computeContainRect(800, 400, 900, 1200);
  assertClose(fit.x, 250, 1e-6, "x");
  assertClose(fit.y, 0, 1e-6, "y");
  assertClose(fit.w, 300, 1e-6, "w");
  assertClose(fit.h, 400, 1e-6, "h");
});

test("computeContainRect: portrait photo inside SiteGate phone HUD box", () => {
  // Real Reonic portrait photo 768x1376 in 348x360 HUD box
  const fit = computeContainRect(348, 360, 768, 1376);
  const expectedW = 360 * (768 / 1376);
  assertClose(fit.h, 360, 1e-6, "h");
  assertClose(fit.w, expectedW, 1e-6, "w");
  assertClose(fit.x, (348 - expectedW) / 2, 1e-6, "x");
  assertClose(fit.y, 0, 1e-6, "y");
});

test("computeContainRect: ultra-wide landscape letterboxed inside portrait phone box", () => {
  // 2000x500 (4:1) in 360x400 -> w=360, h=90, y=155
  const fit = computeContainRect(360, 400, 2000, 500);
  assertClose(fit.x, 0, 1e-6, "x");
  assertClose(fit.y, 155, 1e-6, "y");
  assertClose(fit.w, 360, 1e-6, "w");
  assertClose(fit.h, 90, 1e-6, "h");
});

test("computeContainRect: exact aspect ratio match has zero letterbox offsets", () => {
  const fit = computeContainRect(640, 480, 1280, 960);
  assert.deepEqual(fit, { x: 0, y: 0, w: 640, h: 480 });
});

test("computeContainRect: handles zero, negative, or missing dimensions safely", () => {
  assert.deepEqual(computeContainRect(0, 300, 800, 600), { x: 0, y: 0, w: 0, h: 0 });
  assert.deepEqual(computeContainRect(400, -10, 800, 600), { x: 0, y: 0, w: 0, h: 0 });
  assert.deepEqual(computeContainRect(400, 300, 0, 0), { x: 0, y: 0, w: 400, h: 300 });
  assert.deepEqual(computeContainRect(400, 300, NaN, 600), { x: 0, y: 0, w: 400, h: 300 });
});

/* ==================== validBoxes ==================== */

test("validBoxes: accepts valid SiteGate bounding boxes and normalizes labels & severities", () => {
  const out = validBoxes([
    { label: "porcelain_screw_fuses", box_2d: [320, 540, 520, 770], severity: "high" },
    { label: "closed_nar_cover", box_2d: [600, 100, 900, 800], severity: "MEDIUM" },
    { label: "Ferraris meter", box_2d: [0, 0, 1000, 1000], severity: "info" },
  ]);
  assert.equal(out.length, 3);
  assert.deepEqual(out[0], {
    label: "Porcelain screw fuses",
    box_2d: [320, 540, 520, 770],
    severity: "high",
  });
  assert.deepEqual(out[1], {
    label: "Closed NAR cover",
    box_2d: [600, 100, 900, 800],
    severity: "medium",
  });
  assert.deepEqual(out[2], {
    label: "Ferraris meter",
    box_2d: [0, 0, 1000, 1000],
    severity: "info",
  });
});

test("validBoxes: drops every invalid box case (out of range, inverted, zero area, malformed)", () => {
  const cases = [
    null,
    undefined,
    "not an object",
    42,
    [],
    {},
    { label: "Missing box_2d", severity: "high" },
    { label: "Short box", box_2d: [10, 20, 30], severity: "high" },
    { label: "Long box", box_2d: [10, 20, 30, 40, 50], severity: "high" },
    { label: "String coords", box_2d: ["10", "20", "30", "40"], severity: "high" },
    { label: "NaN coord", box_2d: [NaN, 20, 300, 400], severity: "high" },
    { label: "Infinity coord", box_2d: [10, 20, Infinity, 400], severity: "high" },
    { label: "Negative ymin", box_2d: [-1, 100, 300, 400], severity: "high" },
    { label: "Negative xmin", box_2d: [100, -0.1, 300, 400], severity: "high" },
    { label: "Over 1000 ymax", box_2d: [100, 100, 1001, 400], severity: "high" },
    { label: "Over 1000 xmax", box_2d: [100, 100, 400, 1000.5], severity: "high" },
    { label: "Inverted Y", box_2d: [600, 100, 200, 400], severity: "high" },
    { label: "Inverted X", box_2d: [100, 800, 400, 200], severity: "high" },
    { label: "Both inverted", box_2d: [900, 900, 100, 100], severity: "high" },
    { label: "Zero height", box_2d: [300, 100, 300, 400], severity: "high" },
    { label: "Zero width", box_2d: [100, 250, 400, 250], severity: "high" },
    { label: "Zero point", box_2d: [500, 500, 500, 500], severity: "high" },
  ];
  assert.deepEqual(validBoxes(cases), []);
  assert.deepEqual(validBoxes(null), []);
  assert.deepEqual(validBoxes(undefined), []);
  assert.deepEqual(validBoxes({ box_2d: [0, 0, 100, 100] }), []);
});

test("validBoxes: enforces maxBoxes=4 default without letting invalid entries consume slots", () => {
  const input = [
    { label: "Bad inverted", box_2d: [500, 500, 100, 100], severity: "high" },
    { label: "Box 1", box_2d: [10, 10, 100, 100], severity: "high" },
    { label: "Bad OOB", box_2d: [10, 10, 100, 1200], severity: "high" },
    { label: "Box 2", box_2d: [110, 110, 200, 200], severity: "medium" },
    { label: "Box 3", box_2d: [210, 210, 300, 300], severity: "info" },
    { label: "Box 4", box_2d: [310, 310, 400, 400], severity: "high" },
    { label: "Box 5 dropped", box_2d: [410, 410, 500, 500], severity: "high" },
    { label: "Box 6 dropped", box_2d: [510, 510, 600, 600], severity: "info" },
  ];
  const out = validBoxes(input);
  assert.equal(out.length, 4);
  assert.deepEqual(
    out.map((b) => b.label),
    ["Box 1", "Box 2", "Box 3", "Box 4"]
  );
  assert.equal(validBoxes(input, 2).length, 2);
  assert.equal(validBoxes(input, 0).length, 0);
});

test("validBoxes & formatPlainLabel: strips euro figures everywhere and keeps plain words", () => {
  const samples = [
    ["Old meter cabinet (€3,500)", "Old meter cabinet"],
    ["Asbestos roof EUR 4,480", "Asbestos roof"],
    ["Replacement ~2.500-4.000 € needed", "Replacement needed"],
    ["Cabinet upgrade (1,800 to 3,200 euros)", "Cabinet upgrade"],
    ["Subsidy loss ~€4k+", "Subsidy loss"],
    ["€ 2,000", "Flagged area"],
    ["", "Flagged area"],
    ["wooden_meter_board", "Wooden meter board"],
    ["exposed_live_hak", "Exposed live HAK"],
  ];
  for (const [raw, expected] of samples) {
    const cleaned = formatPlainLabel(raw);
    assert.equal(cleaned, expected, `raw=${JSON.stringify(raw)}`);
    assert.equal(/[€]|\bEUR\b|\beuros?\b/i.test(cleaned), false, `euro leaked in ${cleaned}`);
  }
  assert.equal(stripEuroFigures("EUR 4.480"), "");
});

test("SEVERITY_COLORS: defines palettes for both SiteGate and coach severities", () => {
  for (const k of ["high", "medium", "info", "low", "action", "warning", "ok"]) {
    assert.ok(SEVERITY_COLORS[k], `missing severity ${k}`);
    assert.ok(SEVERITY_COLORS[k].stroke.startsWith("#"));
    assert.ok(SEVERITY_COLORS[k].badgeBg.startsWith("#"));
  }
});

/* ==================== 0-1000 to pixel scaling ==================== */

test("scaleBoxToRect: maps full frame [0,0,1000,1000] identically to contain rect", () => {
  const fit = computeContainRect(400, 400, 1600, 900); // {x:0, y:87.5, w:400, h:225}
  const px = scaleBoxToRect([0, 0, 1000, 1000], fit);
  assertClose(px.x, fit.x);
  assertClose(px.y, fit.y);
  assertClose(px.w, fit.w);
  assertClose(px.h, fit.h);
});

test("scaleBoxToRect: scales [ymin, xmin, ymax, xmax] accurately with letterbox offset", () => {
  // Stage 400x400, landscape 16:9 -> fit = { x: 0, y: 87.5, w: 400, h: 225 }
  const fit = computeContainRect(400, 400, 1600, 900);
  // Asymmetric coords so swapping x/y would immediately fail!
  // ymin=200, xmin=100, ymax=600, xmax=850
  const px = scaleBoxToRect([200, 100, 600, 850], fit);
  assertClose(px.x, 0 + 0.1 * 400, 1e-6, "x");
  assertClose(px.y, 87.5 + 0.2 * 225, 1e-6, "y");
  assertClose(px.w, 0.75 * 400, 1e-6, "w");
  assertClose(px.h, 0.4 * 225, 1e-6, "h");
});

test("scaleBoxToRect: scales accurately with portrait pillarbox offset", () => {
  // Stage 800x400, portrait 3:4 -> fit = { x: 250, y: 0, w: 300, h: 400 }
  const fit = computeContainRect(800, 400, 900, 1200);
  // ymin=320, xmin=540, ymax=520, xmax=770
  const px = scaleBoxToRect([320, 540, 520, 770], fit);
  assertClose(px.x, 250 + 0.54 * 300, 1e-6, "x");
  assertClose(px.y, 0 + 0.32 * 400, 1e-6, "y");
  assertClose(px.w, 0.23 * 300, 1e-6, "w");
  assertClose(px.h, 0.2 * 400, 1e-6, "h");
});

/* ==================== draw / clear / still-only guard ==================== */

test("draw: draws on still IMG, refuses VIDEO, and clears cleanly", () => {
  const canvas = makeMockCanvas(400, 400);
  const videoEl = {
    tagName: "VIDEO",
    isConnected: true,
    style: { display: "block" },
    videoWidth: 1280,
    videoHeight: 720,
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 400, height: 400 }),
  };
  const boxes = [
    { label: "porcelain_screw_fuses (€2,500)", box_2d: [320, 540, 520, 770], severity: "high" },
  ];

  // Must NEVER draw on <video>
  assert.equal(draw(canvas, videoEl, boxes), 0);
  assert.equal(canvas.calls.filter(([n]) => n === "strokeRect").length, 0);

  // Draws on visible loaded <img>
  const imgEl = {
    tagName: "IMG",
    isConnected: true,
    complete: true,
    src: "data:image/jpeg;base64,/9j/test",
    naturalWidth: 768,
    naturalHeight: 1376,
    style: { display: "block" },
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 400, height: 400 }),
  };
  canvas.calls.length = 0;
  const count = draw(canvas, imgEl, boxes);
  assert.equal(count, 1);
  assert.equal(canvas.calls.filter(([n]) => n === "strokeRect").length, 1);
  const textCalls = canvas.calls.filter(([n]) => n === "fillText");
  assert.equal(textCalls.length, 1);
  assert.equal(textCalls[0][1][0], "Porcelain screw fuses");

  // clear() wipes canvas
  canvas.calls.length = 0;
  clear(canvas);
  assert.ok(canvas.calls.some(([n]) => n === "clearRect"));
});

test("drawBoxesOnCanvas: accounts for offset stageRect inside flex container", () => {
  // Canvas is 348x220; centered landscape img inside it is 348x87 at top=66.5
  const canvas = makeMockCanvas(348, 220, 10, 20);
  const stageRect = { left: 10, top: 86.5, width: 348, height: 87 };
  const drawn = drawBoxesOnCanvas(
    canvas,
    [{ label: "Roof section", box_2d: [0, 0, 1000, 1000], severity: "info" }],
    1600,
    400,
    stageRect
  );
  assert.equal(drawn, 1);
  const strokeCall = canvas.calls.find(([n]) => n === "strokeRect");
  assert.ok(strokeCall);
  const [x, y, w, h] = strokeCall[1];
  assertClose(x, 0, 1e-6, "x");
  assertClose(y, 66.5, 1e-6, "y");
  assertClose(w, 348, 1e-6, "w");
  assertClose(h, 87, 1e-6, "h");
});

test("drawBoxesOnCanvas: clamps label pill strictly inside pillarboxed portrait image rect", () => {
  // Portrait 768x1376 in 348x360 HUD stage -> fit = { x: ~73.53, y: 0, w: ~200.93, h: 360 }
  const canvas = makeMockCanvas(348, 360, 0, 0);
  const fit = computeContainRect(348, 360, 768, 1376);
  const drawn = drawBoxesOnCanvas(
    canvas,
    [{ label: "Legacy porcelain screw fuses on wooden board", box_2d: [300, 700, 600, 990], severity: "high" }],
    768,
    1376,
    { left: 0, top: 0, width: 348, height: 360 }
  );
  assert.equal(drawn, 1);
  const pillCall = canvas.calls.find(([n]) => n === "roundRect" || n === "rect");
  assert.ok(pillCall, "expected pill rect call");
  const [px, py, pw, ph] = pillCall[1];
  assert.ok(px >= fit.x, `pill left ${px} spilled left of image ${fit.x}`);
  assert.ok(px + pw <= fit.x + fit.w + 1e-6, `pill right ${px + pw} spilled right of image ${fit.x + fit.w}`);
  assert.ok(py >= fit.y, `pill top ${py} spilled above image ${fit.y}`);
  assert.ok(py + ph <= fit.y + fit.h + 1e-6, `pill bottom ${py + ph} spilled below image ${fit.y + fit.h}`);
});

/* ==================== image_resize target-size maths & fallback ==================== */

test("computeTargetSize: landscape, portrait, square, boundary, no-upscale, extreme aspect", () => {
  // 12MP landscape iPhone photo 4032x3024 -> 1280x960
  const land = computeTargetSize(4032, 3024, 1280);
  assert.equal(land.width, 1280);
  assert.equal(land.height, 960);
  assert.equal(land.resized, true);
  assertClose(land.scale, 1280 / 4032);

  // Portrait phone photo 3024x4032 -> 960x1280
  const port = computeTargetSize(3024, 4032, 1280);
  assert.equal(port.width, 960);
  assert.equal(port.height, 1280);
  assert.equal(port.resized, true);
  assertClose(port.scale, 1280 / 4032);

  // Square photo 2048x2048 -> 1280x1280
  const sq = computeTargetSize(2048, 2048, 1280);
  assert.equal(sq.width, 1280);
  assert.equal(sq.height, 1280);
  assert.equal(sq.resized, true);

  // Already fits -> never upscale
  const small = computeTargetSize(800, 600, 1280);
  assert.deepEqual(small, { width: 800, height: 600, scale: 1, resized: false });

  // Exact boundary -> no resize needed
  const exact = computeTargetSize(1280, 960, 1280);
  assert.deepEqual(exact, { width: 1280, height: 960, scale: 1, resized: false });

  // Custom maxDim
  const custom = computeTargetSize(1600, 1200, 800);
  assert.equal(custom.width, 800);
  assert.equal(custom.height, 600);
  assert.equal(custom.resized, true);

  // Extreme panoramic aspect ratio never collapses smaller edge to 0
  const pano = computeTargetSize(10000, 2, 1280);
  assert.equal(pano.width, 1280);
  assert.equal(pano.height, 1);
  assert.equal(pano.resized, true);

  // Invalid inputs
  assert.deepEqual(computeTargetSize(0, 1000, 1280), { width: 0, height: 0, scale: 1, resized: false });
  assert.deepEqual(computeTargetSize(-100, 1000, 1280), { width: 0, height: 0, scale: 1, resized: false });
  assert.deepEqual(computeTargetSize(800, 600, 0), { width: 800, height: 600, scale: 1, resized: false });
});

test("estimateDataUrlBytes & normalizeOptions: exact base64 byte count and option clamping", () => {
  // 3 bytes ("abc") -> "YWJj" (no padding)
  assert.equal(estimateDataUrlBytes("data:image/jpeg;base64,YWJj"), 3);
  // 2 bytes ("ab") -> "YWI=" (1 pad)
  assert.equal(estimateDataUrlBytes("data:image/jpeg;base64,YWI="), 2);
  // 1 byte ("a") -> "YQ==" (2 pads)
  assert.equal(estimateDataUrlBytes("data:image/jpeg;base64,YQ=="), 1);
  assert.equal(estimateDataUrlBytes(""), 0);

  assert.deepEqual(normalizeOptions(), {
    maxDim: 1280,
    quality: 0.85,
    mimeType: "image/jpeg",
  });
  assert.deepEqual(normalizeOptions({ maxDim: 768, quality: 2.5 }), {
    maxDim: 768,
    quality: 1,
    mimeType: "image/jpeg",
  });
  assert.deepEqual(normalizeOptions({ maxDim: -5, quality: 0.01 }), {
    maxDim: 1280,
    quality: 0.1,
    mimeType: "image/jpeg",
  });
});

test("resizeFile: falls back to original file data URL when decoding fails", async () => {
  const origFileReader = globalThis.FileReader;
  const origCreateImageBitmap = globalThis.createImageBitmap;
  const origDataUrl = "data:image/heic;base64,YWJjZA=="; // 4 bytes

  try {
    globalThis.createImageBitmap = async () => {
      throw new Error("Unsupported format");
    };
    globalThis.FileReader = class MockFileReader {
      readAsDataURL() {
        queueMicrotask(() => {
          this.result = origDataUrl;
          if (typeof this.onload === "function") this.onload();
        });
      }
    };

    const fakeFile = { name: "photo.heic", size: 4, type: "image/heic" };
    const res = await resizeFile(fakeFile, { maxDim: 1280, quality: 0.85 });
    assert.deepEqual(res, {
      dataUrl: origDataUrl,
      width: 0,
      height: 0,
      bytes: 4,
    });
  } finally {
    globalThis.FileReader = origFileReader;
    globalThis.createImageBitmap = origCreateImageBitmap;
  }
});
