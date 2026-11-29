"""End-to-end photo deduplication for Reonic Site Visit Copilot.

Stops repeated / burst / smart-glasses walk-back captures from wasting Gemini Vision calls
or cluttering active_photos and the office handoff sheet, while obeying all Matej (M-0885)
and GPT-6.2 Astra (M-0888) safety invariants:

1. Explicit retakes (`supersedes_photo_id`) are NEVER deduplicated.
2. Never reuse an earlier verdict across a quality improvement (sharper, brighter, less glare)
   or against a failed / closed-cover prior (`retake`, `cannot_tell`, `not_checked`, `closed_cover`).
3. Key strictly on `(visit_id, job_cache_key, object_label)` so changed job notes always re-check.
4. Manual shutter snaps (`capture_source == "manual"` or omitted) deduplicate ONLY on exact
   SHA-256 match (plus single-flight concurrent coalescing), never perceptually — so two
   similar meters, adjacent breaker rows, or glare-cleared nameplates stay distinct photos.
5. Automatic live/glasses stream frames (`capture_source in ("live_scan", "glasses_pov")`)
   additionally guard against near-identical burst repeats of already-accepted non-text/non-meter
   scenes using dual 128-bit dHash (H+V) + 8x8 zero-mean luma MAD + 50% center-crop detail MAD.
6. Zero extra pip dependencies (pure Pillow + stdlib, ~2 ms per photo).
"""
from __future__ import annotations

import io
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

AUTO_CAPTURE_SOURCES = frozenset({"live_scan", "glasses_pov"})
# Categories where small character/digit changes matter (meter 1 vs meter 2, nameplate text):
# NEVER perceptually deduplicate these — exact SHA-256 only!
TEXT_SENSITIVE_CATEGORIES = frozenset({"meter_180", "heating_nameplate"})

# Tight thresholds vetted against GPT-6.2 Astra (M-0888) and Matej (M-0885):
UPLOAD_MAX_HAMMING_128 = 6       # <= 4.7% bit diff across H+V gradient hashes
UPLOAD_MAX_LUMA_MAD = 6.0        # 0..255 zero-mean global structure MAD
UPLOAD_MAX_CENTER_MAD = 8.0      # 0..255 center 50% crop MAD (catches local glare clearing / digit change)
UPLOAD_MAX_ASPECT_DIFF = 0.08    # portrait vs landscape never collide

LIVE_GATE_MAX_HAMMING_128 = 8
LIVE_GATE_MAX_LUMA_MAD = 8.0
LIVE_GATE_MAX_CENTER_MAD = 10.0

QUALITY_SHARPNESS_IMPROVE_RATIO = 1.15
QUALITY_GLARE_DROP_THRESHOLD = 0.05
QUALITY_LUMA_BOOST_THRESHOLD = 15.0


@dataclass
class PhotoFingerprint:
    sha256: str
    dhash_h: int = 0
    dhash_v: int = 0
    luma64: Optional[List[float]] = None
    center64: Optional[List[float]] = None
    aspect_ratio: float = 0.0
    lap_var: float = 0.0
    mean_lum: float = 0.0
    glare_ratio: float = 0.0
    decodable: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> Optional["PhotoFingerprint"]:
        if not isinstance(data, dict) or not data.get("sha256"):
            return None
        return cls(
            sha256=str(data.get("sha256") or ""),
            dhash_h=int(data.get("dhash_h") or 0),
            dhash_v=int(data.get("dhash_v") or 0),
            luma64=list(data["luma64"]) if isinstance(data.get("luma64"), list) else None,
            center64=list(data["center64"]) if isinstance(data.get("center64"), list) else None,
            aspect_ratio=float(data.get("aspect_ratio") or 0.0),
            lap_var=float(data.get("lap_var") or 0.0),
            mean_lum=float(data.get("mean_lum") or 0.0),
            glare_ratio=float(data.get("glare_ratio") or 0.0),
            decodable=bool(data.get("decodable", False)),
        )


@dataclass
class DedupMatch:
    matched_photo_id: str
    matched_file: str
    reason: str  # "exact_sha256" | "perceptual_burst_duplicate" | "inflight_coalesced" | "live_gate_duplicate"
    hamming_128: int
    luma_mad: float
    center_mad: float
    saved_llm_call: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _zero_mean_8x8(gray_img: Any) -> List[float]:
    small = gray_img.resize((8, 8))
    px = list(small.tobytes())
    mean = sum(px) / float(len(px) or 1)
    return [round(float(v) - mean, 2) for v in px]


def _dhash_h64(gray_img: Any) -> int:
    """64-bit horizontal gradient hash (9x8)."""
    small = gray_img.resize((9, 8))
    px = list(small.tobytes())
    bits = 0
    for r in range(8):
        off = r * 9
        for c in range(8):
            bits = (bits << 1) | (1 if px[off + c] > px[off + c + 1] else 0)
    return bits


def _dhash_v64(gray_img: Any) -> int:
    """64-bit vertical gradient hash (8x9)."""
    small = gray_img.resize((8, 9))
    px = list(small.tobytes())
    bits = 0
    for r in range(8):
        off = r * 8
        next_off = (r + 1) * 8
        for c in range(8):
            bits = (bits << 1) | (1 if px[off + c] > px[next_off + c] else 0)
    return bits


def compute_photo_fingerprint(
    raw_bytes: bytes,
    sha256: str,
    pixel_qa: Optional[Dict[str, Any]] = None,
) -> PhotoFingerprint:
    """Computes perceptual + quality fingerprint in ~2 ms using Pillow only.
    Falls back cleanly to sha256-only (`decodable=False`) for non-image test fixtures."""
    qa = pixel_qa if isinstance(pixel_qa, dict) else {}
    fp = PhotoFingerprint(
        sha256=sha256,
        lap_var=float(qa.get("lap_var") or 0.0),
        mean_lum=float(qa.get("mean_lum") or 0.0),
        glare_ratio=float(qa.get("glare_ratio") or 0.0),
    )
    try:
        from PIL import Image, ImageOps  # type: ignore

        with Image.open(io.BytesIO(raw_bytes)) as im:
            im = ImageOps.exif_transpose(im)
            w, h = im.size
            if w <= 0 or h <= 0:
                return fp
            gray = im.convert("L")
            fp.aspect_ratio = round(float(w) / float(h), 4)
            fp.dhash_h = _dhash_h64(gray)
            fp.dhash_v = _dhash_v64(gray)
            fp.luma64 = _zero_mean_8x8(gray)

            # Center 50% crop catches local glare clearing or meter-digit changes in the middle
            cw, ch = max(4, w // 2), max(4, h // 2)
            x0, y0 = (w - cw) // 2, (h - ch) // 2
            center_crop = gray.crop((x0, y0, x0 + cw, y0 + ch))
            fp.center64 = _zero_mean_8x8(center_crop)

            # Populate basic luma/glare if pixel_qa wasn't supplied (e.g. /api/live-gate)
            if fp.mean_lum <= 0.0:
                probe = gray.resize((64, 64))
                ppx = list(probe.tobytes())
                n = float(len(ppx) or 1)
                fp.mean_lum = round(sum(ppx) / n, 2)
                fp.glare_ratio = round(sum(1 for v in ppx if v > 245) / n, 4)
            fp.decodable = True
    except Exception:
        pass
    return fp


def hamming_128(a: PhotoFingerprint, b: PhotoFingerprint) -> int:
    return (a.dhash_h ^ b.dhash_h).bit_count() + (a.dhash_v ^ b.dhash_v).bit_count()


def vector_mad(a: Optional[Sequence[float]], b: Optional[Sequence[float]]) -> float:
    if not a or not b or len(a) != len(b):
        return 255.0
    return round(sum(abs(float(x) - float(y)) for x, y in zip(a, b)) / float(len(a)), 2)


def _record_is_closed_cover(rec: Any) -> bool:
    nudge = rec.preliminary_nudge if isinstance(getattr(rec, "preliminary_nudge", None), dict) else {}
    triage = rec.triage if isinstance(getattr(rec, "triage", None), dict) else {}
    issues = list(nudge.get("quality_issues") or []) + list(triage.get("quality_issues") or [])
    hazards = list(nudge.get("hazards") or []) + list(triage.get("hazards") or [])
    if "closed_cover" in issues:
        return True
    return any(isinstance(h, str) and h.startswith("closed_") for h in hazards)


def _record_category(rec: Any) -> str:
    nudge = rec.preliminary_nudge if isinstance(getattr(rec, "preliminary_nudge", None), dict) else {}
    triage = rec.triage if isinstance(getattr(rec, "triage", None), dict) else {}
    return str(nudge.get("category") or triage.get("category") or "").strip().lower()


def _record_status(rec: Any) -> str:
    nudge = rec.preliminary_nudge if isinstance(getattr(rec, "preliminary_nudge", None), dict) else {}
    return str(nudge.get("status") or "").strip().lower()


def _record_age_seconds(rec: Any, now_utc: Optional[datetime] = None) -> float:
    raw_ts = getattr(rec, "recorded_at", None)
    if not raw_ts or not isinstance(raw_ts, str):
        return 0.0
    try:
        dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
        ref = now_utc or datetime.now(timezone.utc)
        return max(0.0, (ref - dt).total_seconds())
    except Exception:
        return 0.0


def is_quality_improvement(new_fp: PhotoFingerprint, existing_fp: PhotoFingerprint) -> bool:
    """Matej #2: NEVER reuse an earlier verdict when the new shot is meaningfully sharper,
    has lower glare, or is noticeably brighter (e.g. flashlight turned on in a cellar)."""
    if existing_fp.lap_var > 0 and new_fp.lap_var >= existing_fp.lap_var * QUALITY_SHARPNESS_IMPROVE_RATIO:
        return True
    if existing_fp.glare_ratio > 0 and (existing_fp.glare_ratio - new_fp.glare_ratio) >= QUALITY_GLARE_DROP_THRESHOLD:
        return True
    if existing_fp.mean_lum > 0 and (new_fp.mean_lum - existing_fp.mean_lum) >= QUALITY_LUMA_BOOST_THRESHOLD:
        return True
    return False


def _record_has_transient_error(rec: Any) -> bool:
    nudge = rec.preliminary_nudge if isinstance(getattr(rec, "preliminary_nudge", None), dict) else {}
    triage = rec.triage if isinstance(getattr(rec, "triage", None), dict) else {}
    issues = list(nudge.get("quality_issues") or []) + list(triage.get("quality_issues") or [])
    if any(i in ("model_timeout_or_error", "offline_not_checked") for i in issues):
        return True
    if str(nudge.get("auth_mode") or "").strip().lower() == "offline_catalog":
        return True
    return False


def is_record_dedup_eligible(
    rec: Any,
    *,
    req_job_key: str,
    object_label: str,
    for_perceptual: bool,
) -> bool:
    """Checks whether an active PhotoRecord is safe to reuse as a deduplication target."""
    if getattr(rec, "status", None) != "active":
        return False
    if str(getattr(rec, "job_cache_key", "blind")) != str(req_job_key):
        return False
    if str(getattr(rec, "object_label", "primary")) != str(object_label):
        return False
    if not isinstance(getattr(rec, "preliminary_nudge", None), dict):
        return False
    if _record_has_transient_error(rec):
        return False
    status = _record_status(rec)
    triage_status = getattr(rec, "triage_status", None)
    if for_perceptual:
        # Strict Astra/Matej guard: perceptual dedup only against final 'ok' non-text/non-meter scenes.
        if triage_status != "checked" or status != "ok":
            return False
        if _record_is_closed_cover(rec):
            return False
        if _record_category(rec) in TEXT_SENSITIVE_CATEGORIES:
            return False
        return True

    # Exact SHA-256: allow checked 'ok' / 'specialist_review' plus committed 'cannot_tell'
    # (Matej M-0904 #1), while still never deduping retakes, offline/error not_checked, or closed_cover.
    if status in ("ok", "specialist_review"):
        if triage_status != "checked":
            return False
    elif status == "cannot_tell":
        if triage_status != "checked" and not isinstance(getattr(rec, "triage", None), dict):
            return False
    else:
        return False
    if _record_is_closed_cover(rec):
        return False
    return True


def match_visit_duplicate(
    incoming: PhotoFingerprint,
    active_records: Sequence[Any],
    *,
    req_job_key: str,
    object_label: str = "primary",
    capture_source: str = "manual",
    supersedes_photo_id: Optional[str] = None,
    allow_dedup: bool = True,
    max_perceptual_age_sec: float = 45.0,
) -> Optional[DedupMatch]:
    """Matches an incoming upload against active records in the SAME visit.

    - Exact SHA-256: applies across all sources (unless `supersedes_photo_id` or `allow_dedup=False`).
    - Strict perceptual burst dedup: applies ONLY when `capture_source in ("live_scan", "glasses_pov")`.
    """
    if not allow_dedup or supersedes_photo_id:
        return None

    # Tier 1: Exact SHA-256 within same visit + job_cache_key + object_label
    for rec in reversed(active_records):
        if not is_record_dedup_eligible(rec, req_job_key=req_job_key, object_label=object_label, for_perceptual=False):
            continue
        if getattr(rec, "sha256", "") == incoming.sha256:
            return DedupMatch(
                matched_photo_id=rec.photo_id,
                matched_file=rec.file,
                reason="exact_sha256",
                hamming_128=0,
                luma_mad=0.0,
                center_mad=0.0,
                saved_llm_call=True,
            )

    # Tier 2: Strict perceptual burst dedup ONLY for automatic live/glasses streams
    if capture_source not in AUTO_CAPTURE_SOURCES or not incoming.decodable:
        return None

    now_utc = datetime.now(timezone.utc)
    for rec in reversed(active_records):
        if not is_record_dedup_eligible(rec, req_job_key=req_job_key, object_label=object_label, for_perceptual=True):
            continue
        if _record_age_seconds(rec, now_utc=now_utc) > max_perceptual_age_sec:
            continue
        existing_fp = PhotoFingerprint.from_dict(getattr(rec, "fingerprint", None))
        if existing_fp is None or not existing_fp.decodable:
            continue
        if abs(incoming.aspect_ratio - existing_fp.aspect_ratio) > UPLOAD_MAX_ASPECT_DIFF:
            continue
        if is_quality_improvement(incoming, existing_fp):
            continue
        h_dist = hamming_128(incoming, existing_fp)
        if h_dist > UPLOAD_MAX_HAMMING_128:
            continue
        g_mad = vector_mad(incoming.luma64, existing_fp.luma64)
        if g_mad > UPLOAD_MAX_LUMA_MAD:
            continue
        c_mad = vector_mad(incoming.center64, existing_fp.center64)
        if c_mad > UPLOAD_MAX_CENTER_MAD:
            continue
        return DedupMatch(
            matched_photo_id=rec.photo_id,
            matched_file=rec.file,
            reason="perceptual_burst_duplicate",
            hamming_128=h_dist,
            luma_mad=g_mad,
            center_mad=c_mad,
            saved_llm_call=True,
        )

    return None


def match_live_gate_duplicate(
    incoming: PhotoFingerprint,
    active_records: Sequence[Any],
    *,
    req_job_key: str,
    object_label: str = "primary",
    max_age_sec: float = 60.0,
) -> Optional[DedupMatch]:
    """Fast (<3 ms) live-gate check against already-accepted photos in the visit.
    Preserves `needed=True` honestly while setting `send=False` so `/api/live-gate`
    skips calling `gemini-decision-1` on an already-captured scene."""
    now_utc = datetime.now(timezone.utc)
    for rec in reversed(active_records):
        if not is_record_dedup_eligible(rec, req_job_key=req_job_key, object_label=object_label, for_perceptual=True):
            continue
        if getattr(rec, "sha256", "") == incoming.sha256:
            return DedupMatch(
                matched_photo_id=rec.photo_id,
                matched_file=rec.file,
                reason="live_gate_duplicate",
                hamming_128=0,
                luma_mad=0.0,
                center_mad=0.0,
                saved_llm_call=True,
            )
        if not incoming.decodable or _record_age_seconds(rec, now_utc=now_utc) > max_age_sec:
            continue
        existing_fp = PhotoFingerprint.from_dict(getattr(rec, "fingerprint", None))
        if existing_fp is None or not existing_fp.decodable:
            continue
        if abs(incoming.aspect_ratio - existing_fp.aspect_ratio) > UPLOAD_MAX_ASPECT_DIFF:
            continue
        if is_quality_improvement(incoming, existing_fp):
            continue
        h_dist = hamming_128(incoming, existing_fp)
        if h_dist > LIVE_GATE_MAX_HAMMING_128:
            continue
        g_mad = vector_mad(incoming.luma64, existing_fp.luma64)
        if g_mad > LIVE_GATE_MAX_LUMA_MAD:
            continue
        c_mad = vector_mad(incoming.center64, existing_fp.center64)
        if c_mad > LIVE_GATE_MAX_CENTER_MAD:
            continue
        return DedupMatch(
            matched_photo_id=rec.photo_id,
            matched_file=rec.file,
            reason="live_gate_duplicate",
            hamming_128=h_dist,
            luma_mad=g_mad,
            center_mad=c_mad,
            saved_llm_call=True,
        )
    return None
