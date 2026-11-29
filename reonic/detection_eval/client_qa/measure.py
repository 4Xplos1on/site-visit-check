"""Exact Python mirror of reonic/web/client_qa.js (SiteGateClientQA).

Pure-Python stdlib core (`measure`, `warn`, `target_size`) has zero third-party
dependencies and matches `SiteGateClientQA.measure` in IEEE-754 float64 to < 1e-10
on identical RGBA byte buffers.

Pillow is imported lazily only inside `measure_pil_image` / `measure_image_path`.
"""
from __future__ import annotations

import argparse
import base64
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

GLARE_PIXEL_THRESHOLD: float = 245.0

# Original uncalibrated numbers from reonic/web/index.html quickClientImageQA (160x160 squash).
LEGACY_THRESHOLDS: Dict[str, float] = {
    "mean_lum_min": 45.0,
    "glare_ratio_max": 0.2,
    "lap_var_min": 90.0,
}

# Calibrated defaults (aspect_256; see reonic/detection_eval/client_qa/RESULTS.md).
DEFAULT_THRESHOLDS: Dict[str, float] = {
    "mean_lum_min": 58.0,
    "glare_ratio_max": 0.12,
    "lap_var_min": 250.0,
}

RECOMMENDED_RESIZE_MODE: str = "aspect_256"

_ASPECT_MAX_SIDES: Dict[str, int] = {
    "aspect_160": 160,
    "aspect_256": 256,
    "aspect_320": 320,
}


def _js_round(value: float) -> int:
    """Match JavaScript Math.round() (round half toward +infinity) for positive numbers."""
    return int(value + 0.5)


def target_size(src_w: int, src_h: int, mode: Optional[str] = None) -> Tuple[int, int]:
    """Mirror SiteGateClientQA.targetSize(srcW, srcH, mode) -> (width, height)."""
    m = mode or RECOMMENDED_RESIZE_MODE
    if src_w <= 0 or src_h <= 0:
        raise ValueError(f"Invalid source dimensions: {src_w}x{src_h}")
    if m == "squash_160":
        return (160, 160)
    max_side = _ASPECT_MAX_SIDES.get(m)
    if max_side is None:
        raise ValueError(f"Unknown resize mode: {m}")
    longest = max(src_w, src_h)
    if longest <= max_side:
        return (max(3, _js_round(float(src_w))), max(3, _js_round(float(src_h))))
    scale = max_side / float(longest)
    return (
        max(3, _js_round(src_w * scale)),
        max(3, _js_round(src_h * scale)),
    )


def measure(
    image_data: Union[bytes, bytearray, memoryview, Sequence[int]],
    w: int,
    h: int,
) -> Dict[str, float]:
    """Exact mirror of SiteGateClientQA.measure(imageData, w, h).

    Args:
        image_data: Flat row-major RGBA buffer of length >= 4 * w * h (uint8 values 0..255).
        w: Width in pixels (> 0).
        h: Height in pixels (> 0).

    Returns:
        Dict with float keys `mean_lum`, `glare_ratio`, `lap_var`.
    """
    if not isinstance(w, int) or not isinstance(h, int) or isinstance(w, bool) or isinstance(h, bool) or w <= 0 or h <= 0:
        raise ValueError(f"Invalid image dimensions: {w}x{h}")
    n_px = w * h
    expected_len = n_px * 4
    if len(image_data) < expected_len:
        raise ValueError(f"RGBA buffer too short: expected >= {expected_len}, got {len(image_data)}")

    data = memoryview(image_data) if isinstance(image_data, (bytes, bytearray, memoryview)) else image_data

    lum = [0.0] * n_px
    lum_sum = 0.0
    bright = 0
    glare_cut = GLARE_PIXEL_THRESHOLD
    for j in range(n_px):
        i = j * 4
        y = 0.299 * data[i] + 0.587 * data[i + 1] + 0.114 * data[i + 2]
        lum[j] = y
        lum_sum += y
        if y > glare_cut:
            bright += 1

    mean_lum = lum_sum / n_px
    glare_ratio = bright / n_px

    lap_sum = 0.0
    lap_sq = 0.0
    n_lap = 0
    if w >= 3 and h >= 3:
        for r in range(1, h - 1):
            row_off = r * w
            for col in range(1, w - 1):
                idx = row_off + col
                lap = (
                    -4.0 * lum[idx]
                    + lum[idx - 1]
                    + lum[idx + 1]
                    + lum[idx - w]
                    + lum[idx + w]
                )
                lap_sum += lap
                lap_sq += lap * lap
                n_lap += 1

    if n_lap > 0:
        lap_mean = lap_sum / n_lap
        raw_var = (lap_sq / n_lap) - (lap_mean * lap_mean)
        lap_var = raw_var if raw_var > 0.0 else 0.0
    else:
        lap_var = 0.0

    return {
        "mean_lum": mean_lum,
        "glare_ratio": glare_ratio,
        "lap_var": lap_var,
    }


def warn(
    metrics: Optional[Mapping[str, Any]],
    thresholds: Optional[Mapping[str, float]] = None,
) -> List[str]:
    """Exact mirror of SiteGateClientQA.warn(metrics, thresholds) -> list[str]."""
    if not metrics:
        return []
    t = dict(DEFAULT_THRESHOLDS)
    if thresholds:
        t.update(thresholds)
    warnings: List[str] = []
    mean_lum = metrics.get("mean_lum")
    if isinstance(mean_lum, (int, float)) and not isinstance(mean_lum, bool) and mean_lum < t["mean_lum_min"]:
        warnings.append("too_dark")
    glare_ratio = metrics.get("glare_ratio")
    if isinstance(glare_ratio, (int, float)) and not isinstance(glare_ratio, bool) and glare_ratio > t["glare_ratio_max"]:
        warnings.append("glare_blowout")
    lap_var = metrics.get("lap_var")
    if isinstance(lap_var, (int, float)) and not isinstance(lap_var, bool) and lap_var < t["lap_var_min"]:
        warnings.append("possible_blur")
    return warnings


def resize_pil_for_qa(
    im: Any,
    resize_mode: Optional[str] = None,
    resample_name: str = "bilinear",
) -> Tuple[bytes, int, int]:
    """Resize a PIL Image using `target_size` and return (rgba_bytes, w, h).

    Uses BILINEAR by default to approximate browser Canvas `drawImage` downscaling
    (and supports 'lanczos' / 'bicubic' / 'box' for sensitivity comparisons).
    """
    from PIL import Image, ImageOps  # type: ignore

    oriented = ImageOps.exif_transpose(im)
    w, h = target_size(oriented.width, oriented.height, resize_mode)
    resampling_map = {
        "bilinear": Image.Resampling.BILINEAR,
        "bicubic": Image.Resampling.BICUBIC,
        "lanczos": Image.Resampling.LANCZOS,
        "box": Image.Resampling.BOX,
        "hamming": Image.Resampling.HAMMING,
    }
    resampler = resampling_map.get(resample_name.lower(), Image.Resampling.BILINEAR)
    rgba = oriented.convert("RGBA").resize((w, h), resampler)
    return rgba.tobytes(), w, h


def measure_pil_image(
    im: Any,
    resize_mode: Optional[str] = None,
    resample_name: str = "bilinear",
) -> Dict[str, Any]:
    """Resize a PIL Image and compute metrics + target dimensions."""
    rgba_bytes, w, h = resize_pil_for_qa(im, resize_mode=resize_mode, resample_name=resample_name)
    metrics = measure(rgba_bytes, w, h)
    metrics["width"] = w
    metrics["height"] = h
    return metrics


def measure_image_path(
    path: Union[str, Path],
    resize_mode: Optional[str] = None,
    resample_name: str = "bilinear",
) -> Dict[str, Any]:
    """Open an image path with Pillow and compute client QA metrics."""
    from PIL import Image  # type: ignore

    with Image.open(path) as im:
        return measure_pil_image(im, resize_mode=resize_mode, resample_name=resample_name)


def _cli_main(argv: Optional[Sequence[str]] = None) -> int:
    """Small JSON CLI for cross-runtime JS<->Python parity checks."""
    parser = argparse.ArgumentParser(description="SiteGateClientQA Python mirror CLI")
    parser.add_argument(
        "--stdin-batch",
        action="store_true",
        help="Read JSON array of {w, h, rgba_b64} from stdin and output JSON metrics array.",
    )
    args = parser.parse_args(argv)
    if args.stdin_batch:
        payload = json.load(sys.stdin)
        results = []
        for item in payload:
            raw = base64.b64decode(item["rgba_b64"])
            m = measure(raw, int(item["w"]), int(item["h"]))
            results.append(m)
        json.dump(results, sys.stdout)
        return 0
    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(_cli_main())
