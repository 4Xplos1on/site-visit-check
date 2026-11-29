/**
 * SiteGate on-phone image quality pre-check (pure JS, browser + Node).
 *
 * Pure functions:
 *   SiteGateClientQA.measure(imageData, w, h) -> { mean_lum, glare_ratio, lap_var }
 *   SiteGateClientQA.warn(metrics, thresholds) -> string[]
 *   SiteGateClientQA.targetSize(srcW, srcH, mode) -> { width, height }
 *
 * Exact algorithmic mirror of reonic/detection_eval/client_qa/measure.py.
 * Uses IEEE-754 float64 throughout so JS and Python agree to < 1e-10 on identical RGBA bytes.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === 'object') {
    root.SiteGateClientQA = api;
  }
})(typeof globalThis !== 'undefined' ? globalThis : (typeof window !== 'undefined' ? window : this), function () {
  'use strict';

  const GLARE_PIXEL_THRESHOLD = 245;

  // Original uncalibrated numbers from reonic/web/index.html quickClientImageQA (160x160 squash).
  const LEGACY_THRESHOLDS = Object.freeze({
    mean_lum_min: 45,
    glare_ratio_max: 0.2,
    lap_var_min: 90,
  });

  // Calibrated defaults (aspect_256; see reonic/detection_eval/client_qa/RESULTS.md).
  const DEFAULT_THRESHOLDS = Object.freeze({
    mean_lum_min: 58,
    glare_ratio_max: 0.12,
    lap_var_min: 250,
  });

  const RECOMMENDED_RESIZE_MODE = 'aspect_256';

  /**
   * Compute target canvas size before running measure().
   * Modes:
   *   - 'squash_160': legacy 160x160 aspect-squashing resize.
   *   - 'aspect_256': preserve aspect ratio, longest side <= 256 px.
   *   - 'aspect_160': preserve aspect ratio, longest side <= 160 px.
   *   - 'aspect_320': preserve aspect ratio, longest side <= 320 px.
   */
  function targetSize(srcW, srcH, mode) {
    const m = mode || RECOMMENDED_RESIZE_MODE;
    if (!Number.isFinite(srcW) || !Number.isFinite(srcH) || srcW <= 0 || srcH <= 0) {
      throw new RangeError(`Invalid source dimensions: ${srcW}x${srcH}`);
    }
    if (m === 'squash_160') {
      return { width: 160, height: 160 };
    }
    const maxSideMap = {
      aspect_160: 160,
      aspect_256: 256,
      aspect_320: 320,
    };
    const maxSide = maxSideMap[m];
    if (!maxSide) {
      throw new RangeError(`Unknown resize mode: ${m}`);
    }
    const longest = Math.max(srcW, srcH);
    if (longest <= maxSide) {
      return { width: Math.max(3, Math.round(srcW)), height: Math.max(3, Math.round(srcH)) };
    }
    const scale = maxSide / longest;
    return {
      width: Math.max(3, Math.round(srcW * scale)),
      height: Math.max(3, Math.round(srcH * scale)),
    };
  }

  /**
   * Measure mean luminance, glare blowout pixel ratio (Y > 245), and 4-neighbor Laplacian variance.
   *
   * @param {ImageData|Uint8ClampedArray|Uint8Array|number[]} imageData RGBA buffer or Canvas ImageData
   * @param {number} [w] width in pixels (required if imageData is a raw RGBA array)
   * @param {number} [h] height in pixels (required if imageData is a raw RGBA array)
   * @returns {{ mean_lum: number, glare_ratio: number, lap_var: number }}
   */
  function measure(imageData, w, h) {
    let data = imageData;
    let width = w;
    let height = h;
    if (imageData && typeof imageData === 'object' && imageData.data && typeof imageData.data.length === 'number') {
      data = imageData.data;
      if (width === undefined) width = imageData.width;
      if (height === undefined) height = imageData.height;
    }
    if (!data || typeof data.length !== 'number') {
      throw new TypeError('imageData must be an ImageData object or RGBA array');
    }
    if (!Number.isInteger(width) || !Number.isInteger(height) || width <= 0 || height <= 0) {
      throw new RangeError(`Invalid image dimensions: ${width}x${height}`);
    }
    const nPx = width * height;
    if (data.length < nPx * 4) {
      throw new RangeError(`RGBA buffer too short: expected >= ${nPx * 4}, got ${data.length}`);
    }

    const lum = new Float64Array(nPx);
    let sum = 0;
    let bright = 0;
    for (let i = 0, j = 0; j < nPx; i += 4, j++) {
      const y = 0.299 * data[i] + 0.587 * data[i + 1] + 0.114 * data[i + 2];
      lum[j] = y;
      sum += y;
      if (y > GLARE_PIXEL_THRESHOLD) {
        bright++;
      }
    }
    const meanLum = sum / nPx;
    const glareRatio = bright / nPx;

    let lapSum = 0;
    let lapSq = 0;
    let nLap = 0;
    if (width >= 3 && height >= 3) {
      for (let r = 1; r < height - 1; r++) {
        const rowOff = r * width;
        for (let col = 1; col < width - 1; col++) {
          const idx = rowOff + col;
          const lap =
            -4 * lum[idx] +
            lum[idx - 1] +
            lum[idx + 1] +
            lum[idx - width] +
            lum[idx + width];
          lapSum += lap;
          lapSq += lap * lap;
          nLap++;
        }
      }
    }
    const lapMean = nLap > 0 ? lapSum / nLap : 0;
    const rawVar = nLap > 0 ? (lapSq / nLap) - (lapMean * lapMean) : 0;
    const lapVar = rawVar > 0 ? rawVar : 0;

    return {
      mean_lum: meanLum,
      glare_ratio: glareRatio,
      lap_var: lapVar,
    };
  }

  /**
   * Convert measured metrics into warning codes using the supplied (or default) thresholds.
   *
   * @param {{ mean_lum: number, glare_ratio: number, lap_var: number }} metrics
   * @param {{ mean_lum_min?: number, glare_ratio_max?: number, lap_var_min?: number }} [thresholds]
   * @returns {string[]} Warning codes subset of ['too_dark', 'glare_blowout', 'possible_blur']
   */
  function warn(metrics, thresholds) {
    if (!metrics || typeof metrics !== 'object') {
      return [];
    }
    const t = Object.assign({}, DEFAULT_THRESHOLDS, thresholds || {});
    const warnings = [];
    if (typeof metrics.mean_lum === 'number' && metrics.mean_lum < t.mean_lum_min) {
      warnings.push('too_dark');
    }
    if (typeof metrics.glare_ratio === 'number' && metrics.glare_ratio > t.glare_ratio_max) {
      warnings.push('glare_blowout');
    }
    if (typeof metrics.lap_var === 'number' && metrics.lap_var < t.lap_var_min) {
      warnings.push('possible_blur');
    }
    return warnings;
  }

  /**
   * Browser helper: run on an HTMLImageElement / ImageBitmap / HTMLCanvasElement.
   */
  function quickCheckElement(imageEl, opts) {
    const o = opts || {};
    const mode = o.resizeMode || RECOMMENDED_RESIZE_MODE;
    const srcW = imageEl.naturalWidth || imageEl.width;
    const srcH = imageEl.naturalHeight || imageEl.height;
    const sz = targetSize(srcW, srcH, mode);
    const canvas = document.createElement('canvas');
    canvas.width = sz.width;
    canvas.height = sz.height;
    const ctx = canvas.getContext('2d');
    ctx.drawImage(imageEl, 0, 0, sz.width, sz.height);
    const imgData = ctx.getImageData(0, 0, sz.width, sz.height);
    const metrics = measure(imgData, sz.width, sz.height);
    const warnings = warn(metrics, o.thresholds);
    return {
      mean_lum: Math.round(metrics.mean_lum),
      glare_ratio: Number(metrics.glare_ratio.toFixed(4)),
      lap_var: Math.round(metrics.lap_var),
      width: sz.width,
      height: sz.height,
      warnings: warnings,
      raw: metrics,
    };
  }

  /**
   * Browser drop-in replacement for quickClientImageQA(dataUrl) in reonic/web/index.html.
   */
  function quickCheckDataUrl(dataUrl, opts) {
    return new Promise(function (resolve) {
      const im = new Image();
      im.onload = function () {
        try {
          resolve(quickCheckElement(im, opts));
        } catch (_err) {
          resolve({ warnings: [] });
        }
      };
      im.onerror = function () {
        resolve({ warnings: [] });
      };
      im.src = dataUrl;
    });
  }

  return Object.freeze({
    GLARE_PIXEL_THRESHOLD: GLARE_PIXEL_THRESHOLD,
    LEGACY_THRESHOLDS: LEGACY_THRESHOLDS,
    DEFAULT_THRESHOLDS: DEFAULT_THRESHOLDS,
    RECOMMENDED_RESIZE_MODE: RECOMMENDED_RESIZE_MODE,
    targetSize: targetSize,
    measure: measure,
    warn: warn,
    quickCheckElement: quickCheckElement,
    quickCheckDataUrl: quickCheckDataUrl,
  });
});
