/**
 * Offline Node tests for SiteGateClientQA (`reonic/web/client_qa.js`).
 *
 * Verifies:
 *   1. Pinned calibrated defaults (`aspect_256`, mean_lum_min=58, glare_ratio_max=0.12, lap_var_min=250)
 *      and legacy threshold compatibility (45 / 0.20 / 90).
 *   2. Canned metric boundary cases for every warning code and multi-warning combinations.
 *   3. targetSize() geometry for landscape, portrait, 12 MP phone, small images, and squash_160.
 *   4. Exact 5-image numerical parity between JS (`client_qa.js`) and Python (`measure.py`)
 *      to < 1e-10 across all three metrics.
 *   5. Performance budget check (< 30 ms per image in Node).
 *
 * Run: `node --test reonic/tests/test_client_qa.mjs`
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { performance } from 'node:perf_hooks';
import { createRequire } from 'node:module';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const REPO_ROOT = path.resolve(__dirname, '..', '..');

const require = createRequire(import.meta.url);
const SiteGateClientQA = require('../web/client_qa.js');

/**
 * Deterministic 5-image synthetic RGBA fixture suite (exact mirror of test_client_qa_py.py).
 * Zero external image dependencies.
 */
function buildFiveFixtureImages() {
  const fixtures = [];

  // 1. Sharp high-contrast structured grid (160x160): clean, no warnings
  {
    const w = 160, h = 160;
    const data = new Uint8ClampedArray(w * h * 4);
    for (let r = 0; r < h; r++) {
      for (let c = 0; c < w; c++) {
        const i = (r * w + c) * 4;
        const stripe = ((r >> 2) + (c >> 2)) & 1;
        const border = (r % 16 === 0 || c % 16 === 0);
        const v = border ? 225 : (stripe ? 165 : 85);
        data[i] = v;
        data[i + 1] = Math.min(255, v + 5);
        data[i + 2] = Math.max(0, v - 8);
        data[i + 3] = 255;
      }
    }
    fixtures.push({ name: 'sharp_structured_160x160', w, h, data, expectedWarnings: [] });
  }

  // 2. Dark cellar scene (256x140): mean_lum well below 58 -> too_dark (and low lap_var)
  {
    const w = 256, h = 140;
    const data = new Uint8ClampedArray(w * h * 4);
    for (let r = 0; r < h; r++) {
      for (let c = 0; c < w; c++) {
        const i = (r * w + c) * 4;
        const v = 18 + (((r * 3 + c * 5) % 19));
        data[i] = v;
        data[i + 1] = v + 2;
        data[i + 2] = Math.max(0, v - 3);
        data[i + 3] = 255;
      }
    }
    fixtures.push({
      name: 'dark_cellar_256x140',
      w,
      h,
      data,
      expectedWarnings: ['too_dark'],
    });
  }

  // 3. Flash glare blowout (256x144): ~25% pixels saturated at 255 + sharp edges elsewhere
  {
    const w = 256, h = 144;
    const data = new Uint8ClampedArray(w * h * 4);
    for (let r = 0; r < h; r++) {
      for (let c = 0; c < w; c++) {
        const i = (r * w + c) * 4;
        const inHotspot = (r >= 24 && r < 96 && c >= 64 && c < 192);
        if (inHotspot) {
          data[i] = 255;
          data[i + 1] = 254;
          data[i + 2] = 252;
        } else {
          const edge = ((r >> 1) ^ (c >> 1)) & 1;
          const v = edge ? 155 : 65;
          data[i] = v;
          data[i + 1] = v;
          data[i + 2] = v;
        }
        data[i + 3] = 255;
      }
    }
    fixtures.push({
      name: 'glare_flash_256x144',
      w,
      h,
      data,
      expectedWarnings: ['glare_blowout'],
    });
  }

  // 4. Smooth defocused gradient (256x140): normal brightness, zero glare, near-zero lap_var
  {
    const w = 256, h = 140;
    const data = new Uint8ClampedArray(w * h * 4);
    for (let r = 0; r < h; r++) {
      for (let c = 0; c < w; c++) {
        const i = (r * w + c) * 4;
        const v = Math.floor(85 + (80 * c) / (w - 1) + (25 * r) / (h - 1));
        data[i] = v;
        data[i + 1] = v;
        data[i + 2] = Math.max(0, v - 10);
        data[i + 3] = 255;
      }
    }
    fixtures.push({
      name: 'smooth_blur_256x140',
      w,
      h,
      data,
      expectedWarnings: ['possible_blur'],
    });
  }

  // 5. Portrait deterministic textured scene (143x256): LCG noise in safe range -> clean
  {
    const w = 143, h = 256;
    const data = new Uint8ClampedArray(w * h * 4);
    let state = 20261128;
    const nextByte = () => {
      state = (Math.imul(state, 1664525) + 1013904223) >>> 0;
      return (state >>> 24) & 255;
    };
    for (let j = 0; j < w * h; j++) {
      const i = j * 4;
      // Keep luminance strictly inside [60, 210] with strong local contrast
      data[i] = 65 + (nextByte() % 140);
      data[i + 1] = 65 + (nextByte() % 140);
      data[i + 2] = 65 + (nextByte() % 140);
      data[i + 3] = 255;
    }
    fixtures.push({ name: 'portrait_textured_143x256', w, h, data, expectedWarnings: [] });
  }

  return fixtures;
}

function findPythonBinary() {
  for (const bin of ['python', 'python3']) {
    try {
      execFileSync(bin, ['--version'], { stdio: 'ignore' });
      return bin;
    } catch {
      // try next
    }
  }
  return null;
}

test('pinned calibrated defaults and legacy thresholds match specification', () => {
  assert.equal(SiteGateClientQA.RECOMMENDED_RESIZE_MODE, 'aspect_256');
  assert.deepEqual(SiteGateClientQA.DEFAULT_THRESHOLDS, {
    mean_lum_min: 58,
    glare_ratio_max: 0.12,
    lap_var_min: 250,
  });
  assert.deepEqual(SiteGateClientQA.LEGACY_THRESHOLDS, {
    mean_lum_min: 45,
    glare_ratio_max: 0.2,
    lap_var_min: 90,
  });
});

test('warn() pins calibrated threshold boundaries on canned metric values', () => {
  const clean = { mean_lum: 118.4, glare_ratio: 0.0427, lap_var: 568.7 };
  assert.deepEqual(SiteGateClientQA.warn(clean), []);

  // Exact boundary values: < mean_lum_min, > glare_ratio_max, < lap_var_min
  assert.deepEqual(
    SiteGateClientQA.warn({ mean_lum: 58.0, glare_ratio: 0.12, lap_var: 250.0 }),
    []
  );
  assert.deepEqual(
    SiteGateClientQA.warn({ mean_lum: 57.99, glare_ratio: 0.01, lap_var: 500.0 }),
    ['too_dark']
  );
  assert.deepEqual(
    SiteGateClientQA.warn({ mean_lum: 140.0, glare_ratio: 0.1201, lap_var: 500.0 }),
    ['glare_blowout']
  );
  assert.deepEqual(
    SiteGateClientQA.warn({ mean_lum: 140.0, glare_ratio: 0.01, lap_var: 249.99 }),
    ['possible_blur']
  );

  // Calibrated baseline catches that legacy thresholds missed:
  // fyapcn (retake_required: blur + sun_glare)
  const fyapcn = { mean_lum: 155.44, glare_ratio: 0.1627, lap_var: 132.3 };
  assert.deepEqual(SiteGateClientQA.warn(fyapcn), ['glare_blowout', 'possible_blur']);
  assert.deepEqual(SiteGateClientQA.warn(fyapcn, SiteGateClientQA.LEGACY_THRESHOLDS), []);

  // y6e1xe (retake_required: pillarbox_crop + blur)
  const y6e1xe = { mean_lum: 146.0, glare_ratio: 0.0, lap_var: 239.5 };
  assert.deepEqual(SiteGateClientQA.warn(y6e1xe), ['possible_blur']);
  assert.deepEqual(SiteGateClientQA.warn(y6e1xe, SiteGateClientQA.LEGACY_THRESHOLDS), []);

  // Lowest clean non-blur photo r6syot (aspect_256) stays quiet
  const r6syot = { mean_lum: 150.85, glare_ratio: 0.0041, lap_var: 366.0 };
  assert.deepEqual(SiteGateClientQA.warn(r6syot), []);

  // Combined all-three trigger
  assert.deepEqual(
    SiteGateClientQA.warn({ mean_lum: 20.0, glare_ratio: 0.35, lap_var: 40.0 }),
    ['too_dark', 'glare_blowout', 'possible_blur']
  );
});

test('targetSize() preserves aspect ratio for aspect_256 and squashes for squash_160', () => {
  assert.deepEqual(SiteGateClientQA.targetSize(1408, 768, 'aspect_256'), { width: 256, height: 140 });
  assert.deepEqual(SiteGateClientQA.targetSize(768, 1376, 'aspect_256'), { width: 143, height: 256 });
  assert.deepEqual(SiteGateClientQA.targetSize(4032, 3024, 'aspect_256'), { width: 256, height: 192 });
  assert.deepEqual(SiteGateClientQA.targetSize(120, 80, 'aspect_256'), { width: 120, height: 80 });
  assert.deepEqual(SiteGateClientQA.targetSize(1408, 768, 'squash_160'), { width: 160, height: 160 });
});

test('measure() accepts both ImageData-shaped objects and raw RGBA arrays', () => {
  const [f0] = buildFiveFixtureImages();
  const mRaw = SiteGateClientQA.measure(f0.data, f0.w, f0.h);
  const mObj = SiteGateClientQA.measure({ data: f0.data, width: f0.w, height: f0.h });
  assert.deepEqual(mRaw, mObj);
  assert.throws(() => SiteGateClientQA.measure(new Uint8Array(10), 10, 10), RangeError);
});

test('5-image deterministic parity between JS client_qa.js and Python measure.py', () => {
  const fixtures = buildFiveFixtureImages();
  const jsResults = fixtures.map(f => SiteGateClientQA.measure(f.data, f.w, f.h));

  // Verify expected warnings on all 5 synthetic cases
  for (let i = 0; i < fixtures.length; i++) {
    const ws = SiteGateClientQA.warn(jsResults[i]);
    assert.deepEqual(
      ws,
      fixtures[i].expectedWarnings,
      `Unexpected warnings for ${fixtures[i].name}: got ${JSON.stringify(ws)} metrics=${JSON.stringify(jsResults[i])}`
    );
  }

  // Cross-check live exact parity against Python mirror
  const pyBin = findPythonBinary();
  assert.ok(pyBin, 'Python binary must be available for JS<->Python parity test');
  const payload = fixtures.map(f => ({
    w: f.w,
    h: f.h,
    rgba_b64: Buffer.from(f.data.buffer, f.data.byteOffset, f.data.byteLength).toString('base64'),
  }));
  const measurePyPath = path.join(REPO_ROOT, 'reonic', 'detection_eval', 'client_qa', 'measure.py');
  const stdout = execFileSync(
    pyBin,
    [measurePyPath, '--stdin-batch'],
    {
      cwd: REPO_ROOT,
      input: JSON.stringify(payload),
      encoding: 'utf8',
      maxBuffer: 16 * 1024 * 1024,
    }
  );
  const pyResults = JSON.parse(stdout);
  assert.equal(pyResults.length, 5);

  for (let i = 0; i < 5; i++) {
    for (const key of ['mean_lum', 'glare_ratio', 'lap_var']) {
      const diff = Math.abs(jsResults[i][key] - pyResults[i][key]);
      assert.ok(
        diff < 1e-10,
        `Parity mismatch on fixture[${i}] (${fixtures[i].name}).${key}: js=${jsResults[i][key]} py=${pyResults[i][key]} diff=${diff}`
      );
    }
  }
});

test('aspect_256 measure()+warn() stays well under 30 ms budget in Node', () => {
  const w = 256, h = 192;
  const buf = new Uint8ClampedArray(w * h * 4);
  for (let i = 0; i < buf.length; i += 4) {
    buf[i] = (i * 13) & 255;
    buf[i + 1] = (i * 29) & 255;
    buf[i + 2] = (i * 47) & 255;
    buf[i + 3] = 255;
  }
  for (let i = 0; i < 20; i++) {
    SiteGateClientQA.warn(SiteGateClientQA.measure(buf, w, h));
  }
  const t0 = performance.now();
  const iters = 100;
  for (let i = 0; i < iters; i++) {
    SiteGateClientQA.warn(SiteGateClientQA.measure(buf, w, h));
  }
  const meanMs = (performance.now() - t0) / iters;
  assert.ok(meanMs < 30.0, `Expected mean < 30 ms, got ${meanMs.toFixed(3)} ms`);
});
