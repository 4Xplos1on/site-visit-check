/**
 * SiteGate Client-Side Photo Resize Module (reonic/web/image_resize.js)
 *
 * Shrinks phone camera photos before client QA, JSON upload (12 MB MAX_JSON_BYTES
 * cap on 4G), and localStorage offline cellar queueing.
 *
 * API:
 *   window.SiteGateResize.resizeFile(file, { maxDim: 1280, quality: 0.85 })
 *     -> Promise<{ dataUrl, width, height, bytes }>
 *
 * Behavior:
 *   - Respects EXIF orientation via `createImageBitmap(file, { imageOrientation: "from-image" })`
 *     when available, falling back to `HTMLImageElement` decoding.
 *   - Never upscales images that already fit within `maxDim`.
 *   - If decoding or canvas encoding fails for any reason, returns the original
 *     file's data URL without throwing.
 *
 * Browser global: window.SiteGateResize
 * Node export:    module.exports
 */
(function (root) {
  "use strict";

  const DEFAULT_MAX_DIM = 1280;
  const DEFAULT_QUALITY = 0.85;
  const DEFAULT_MIME_TYPE = "image/jpeg";

  function normalizeOptions(opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const maxDim =
      typeof o.maxDim === "number" && Number.isFinite(o.maxDim) && o.maxDim > 0
        ? Math.floor(o.maxDim)
        : DEFAULT_MAX_DIM;
    const rawQ =
      typeof o.quality === "number" && Number.isFinite(o.quality)
        ? o.quality
        : DEFAULT_QUALITY;
    const quality = Math.min(1, Math.max(0.1, rawQ));
    const mimeType =
      typeof o.mimeType === "string" && o.mimeType.startsWith("image/")
        ? o.mimeType
        : DEFAULT_MIME_TYPE;
    return { maxDim, quality, mimeType };
  }

  /**
   * Compute target pixel dimensions fitting within `maxDim` while preserving aspect ratio.
   * Never upscales images whose longest edge is already <= `maxDim`.
   */
  function computeTargetSize(srcWidth, srcHeight, maxDim = DEFAULT_MAX_DIM) {
    if (
      typeof srcWidth !== "number" ||
      typeof srcHeight !== "number" ||
      !Number.isFinite(srcWidth) ||
      !Number.isFinite(srcHeight) ||
      srcWidth <= 0 ||
      srcHeight <= 0
    ) {
      return { width: 0, height: 0, scale: 1, resized: false };
    }

    const w0 = Math.round(srcWidth);
    const h0 = Math.round(srcHeight);
    if (
      typeof maxDim !== "number" ||
      !Number.isFinite(maxDim) ||
      maxDim <= 0
    ) {
      return { width: w0, height: h0, scale: 1, resized: false };
    }

    const longest = Math.max(srcWidth, srcHeight);
    if (longest <= maxDim) {
      return { width: w0, height: h0, scale: 1, resized: false };
    }

    const scale = maxDim / longest;
    if (srcWidth >= srcHeight) {
      return {
        width: Math.max(1, Math.round(maxDim)),
        height: Math.max(1, Math.round(srcHeight * scale)),
        scale,
        resized: true,
      };
    }
    return {
      width: Math.max(1, Math.round(srcWidth * scale)),
      height: Math.max(1, Math.round(maxDim)),
      scale,
      resized: true,
    };
  }

  /**
   * Compute exact decoded binary byte size of a base64 data URL (or UTF-8 byte length otherwise).
   */
  function estimateDataUrlBytes(dataUrl) {
    if (typeof dataUrl !== "string" || !dataUrl.length) return 0;
    const commaIdx = dataUrl.indexOf(",");
    if (commaIdx === -1) return dataUrl.length;
    const header = dataUrl.slice(0, commaIdx);
    const body = dataUrl.slice(commaIdx + 1).replace(/\s+/g, "");
    if (/;base64$/i.test(header)) {
      if (!body.length) return 0;
      let padding = 0;
      if (body.endsWith("==")) padding = 2;
      else if (body.endsWith("=")) padding = 1;
      return Math.max(0, Math.floor((body.length * 3) / 4) - padding);
    }
    try {
      return decodeURIComponent(body).length;
    } catch {
      return body.length;
    }
  }

  function readFileAsDataUrl(file) {
    return new Promise((resolve, reject) => {
      if (typeof FileReader !== "function") {
        reject(new Error("FileReader is unavailable"));
        return;
      }
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result || ""));
      reader.onerror = () => reject(reader.error || new Error("Failed to read file"));
      reader.readAsDataURL(file);
    });
  }

  async function decodeImageSource(file) {
    // Preferred path: createImageBitmap with EXIF orientation support.
    if (typeof createImageBitmap === "function") {
      try {
        const bitmap = await createImageBitmap(file, {
          imageOrientation: "from-image",
        });
        if (bitmap && bitmap.width > 0 && bitmap.height > 0) {
          return {
            source: bitmap,
            width: bitmap.width,
            height: bitmap.height,
            cleanup: () => {
              if (typeof bitmap.close === "function") bitmap.close();
            },
          };
        }
        if (bitmap && typeof bitmap.close === "function") bitmap.close();
      } catch {
        // Fall through to HTMLImageElement decoding below.
      }
    }

    // Fallback path: HTMLImageElement via object URL (or data URL if URL.createObjectURL missing).
    if (typeof Image !== "function") {
      throw new Error("Image decoding is unavailable in this environment");
    }

    let objUrl = null;
    let srcUrl = null;
    if (typeof URL !== "undefined" && typeof URL.createObjectURL === "function") {
      objUrl = URL.createObjectURL(file);
      srcUrl = objUrl;
    } else {
      srcUrl = await readFileAsDataUrl(file);
    }

    try {
      const img = await new Promise((resolve, reject) => {
        const el = new Image();
        el.onload = () => resolve(el);
        el.onerror = () => reject(new Error("Image element failed to decode file"));
        el.src = srcUrl;
      });
      if (!img.naturalWidth || !img.naturalHeight) {
        throw new Error("Decoded image has zero dimensions");
      }
      return {
        source: img,
        width: img.naturalWidth,
        height: img.naturalHeight,
        cleanup: () => {
          if (objUrl && typeof URL !== "undefined" && typeof URL.revokeObjectURL === "function") {
            URL.revokeObjectURL(objUrl);
          }
        },
      };
    } catch (err) {
      if (objUrl && typeof URL !== "undefined" && typeof URL.revokeObjectURL === "function") {
        URL.revokeObjectURL(objUrl);
      }
      throw err;
    }
  }

  /**
   * Resize a File/Blob photo to fit within `maxDim` and encode as JPEG.
   * Falls back cleanly to the original file's data URL if decoding or encoding fails.
   */
  async function resizeFile(file, opts) {
    if (!file) {
      throw new TypeError("resizeFile requires a File or Blob");
    }
    const { maxDim, quality, mimeType } = normalizeOptions(opts);

    let decoded = null;
    try {
      if (typeof document === "undefined" || typeof document.createElement !== "function") {
        throw new Error("Canvas document is unavailable");
      }
      decoded = await decodeImageSource(file);
      const target = computeTargetSize(decoded.width, decoded.height, maxDim);
      if (target.width <= 0 || target.height <= 0) {
        throw new Error("Computed target dimensions are invalid");
      }

      const canvas = document.createElement("canvas");
      canvas.width = target.width;
      canvas.height = target.height;
      const ctx = canvas.getContext("2d");
      if (!ctx) {
        throw new Error("2D canvas context unavailable");
      }

      if (mimeType === "image/jpeg") {
        ctx.fillStyle = "#ffffff";
        ctx.fillRect(0, 0, target.width, target.height);
      }
      ctx.imageSmoothingEnabled = true;
      if ("imageSmoothingQuality" in ctx) {
        ctx.imageSmoothingQuality = "high";
      }
      ctx.drawImage(decoded.source, 0, 0, target.width, target.height);

      const dataUrl = canvas.toDataURL(mimeType, quality);
      if (!dataUrl || !dataUrl.startsWith("data:image/")) {
        throw new Error("Canvas failed to encode data URL");
      }

      // Release backing buffer promptly on mobile browsers.
      canvas.width = 0;
      canvas.height = 0;

      return {
        dataUrl,
        width: target.width,
        height: target.height,
        bytes: estimateDataUrlBytes(dataUrl),
      };
    } catch {
      const origDataUrl = await readFileAsDataUrl(file);
      const fallbackBytes =
        typeof file.size === "number" && Number.isFinite(file.size) && file.size > 0
          ? file.size
          : estimateDataUrlBytes(origDataUrl);
      return {
        dataUrl: origDataUrl,
        width: 0,
        height: 0,
        bytes: fallbackBytes,
      };
    } finally {
      if (decoded && typeof decoded.cleanup === "function") {
        decoded.cleanup();
      }
    }
  }

  const api = {
    resizeFile,
    computeTargetSize,
    estimateDataUrlBytes,
    normalizeOptions,
    DEFAULT_MAX_DIM,
    DEFAULT_QUALITY,
  };

  if (typeof root !== "undefined" && root) {
    root.SiteGateResize = api;
  }
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
})(typeof window !== "undefined" ? window : globalThis);
