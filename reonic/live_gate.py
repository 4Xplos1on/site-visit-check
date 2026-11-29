"""Fast, low-cost live-camera frame gate for On-Site Live Mode.

Purpose: sit in front of the ~4 s full `fast_nudge_photo_gemini` pipeline during
continuous live scanning so useless frames (blank walls, walking blur, pocket/dark,
off-topic scenes, severe glare) are dropped cheaply without categorizing individual
equipment slots.

Execution order:
  1. Local pixel pre-reject (<10 ms, 0 API calls) for extreme pitch-dark, completely
     flat/smeared, or severely blown-out frames (reuses iOS ClientQA metrics when sent).
  2. Primary: Gemini Decisions API (`gemini-decision-1` via `beta_client.decisions.create`,
     AI Studio v1beta, 0 output tokens, ~150-250 ms server-side) answering only two binary
     (`noul`) questions: `needed` and `clear`.
  3. Automatic fallback: `gemini-3.5-flash-lite` (`MEDIA_RESOLUTION_LOW`, 448 px, strict
     JSON schema, ~0.85-1.1 s on Vertex AI) whenever `beta_client` is unavailable
     (Vertex AI ADC hosts do not expose `/v1beta/decisions`) or Decisions API errors/429s.

Safety invariants:
  - Never marks a checklist item checked (gate-only trigger for `/api/upload-photo`).
  - Never emits heater age/years (R1), homeowner questions (R2), or cover-opening advice.
"""
from __future__ import annotations

import base64
import io
import json
import os
import re
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple

from .baseline import _extract_json_block, has_gemini_auth, make_gemini_clients

DECISION_MODEL = os.environ.get("REONIC_DECISION_MODEL", "gemini-decision-1")
FALLBACK_GATE_MODEL = os.environ.get("REONIC_LIVE_GATE_FALLBACK_MODEL", "gemini-3.5-flash-lite")
LIVE_GATE_MAX_DIM = int(os.environ.get("REONIC_LIVE_GATE_MAX_DIM", "448"))
LIVE_GATE_JPEG_QUALITY = int(os.environ.get("REONIC_LIVE_GATE_JPEG_QUALITY", "72"))
# Recall-first defaults (prefer false positives over false negatives):
# only drop a frame when the model is >=65% sure it is irrelevant or unusable (prob < 0.35),
# because the full ~4 s photo check still runs right after and catches subtle flaws.
LIVE_GATE_MIN_NEEDED_PROB = float(os.environ.get("REONIC_LIVE_GATE_MIN_NEEDED_PROB", "0.35"))
LIVE_GATE_MIN_CLEAR_PROB = float(os.environ.get("REONIC_LIVE_GATE_MIN_CLEAR_PROB", "0.35"))
LIVE_GATE_TIMEOUT_SEC = float(os.environ.get("REONIC_LIVE_GATE_TIMEOUT_SEC", "4.5"))

DECISION_NEEDED_INSTRUCTIONS = (
    "Does this image show anything that might matter for a residential solar or heat-pump site visit "
    "(electrical meter cabinet, fuses, house connection box, heating boiler, water tank, pipes, "
    "equipment nameplate, roof, roof tiles or corrugated roof panels, attic, house exterior, or "
    "outdoor wall/yard spot for a heat pump)? Lean YES if unsure; answer NO only for clearly "
    "irrelevant scenes (blank wall, floor, pocket, face, desk, mug, phone UI, empty hallway)."
)

DECISION_CLEAR_INSTRUCTIONS = (
    "Is the frame reasonably visible enough to inspect the subject (NOT severely blurred or out of focus, "
    "NOT pitch dark, NOT washed out by blinding glare, and NOT blocked by a finger or hand)? "
    "Lean YES for slightly dim or imperfect shots; answer NO only when clearly unusable."
)

FLASH_LITE_GATE_PROMPT = (
    "Fast recall-first live-camera gate for a residential solar and heat-pump site inspection. "
    "Do NOT categorize specific equipment slots. Prefer letting borderline frames through rather than missing real equipment.\n"
    "1) needed (bool): true if the frame shows anything that might matter for a house energy site visit "
    "(electrical panel/meter cabinet/fuses, heating boiler/tank/pipes, nameplate, roof/tiles/corrugated panels/attic, "
    "outdoor wall/yard spot, technical room). Lean true when unsure; false ONLY for clearly irrelevant scenes "
    "(blank wall, floor, pocket, face, coffee mug, desk, phone UI).\n"
    "2) clear (bool): true if reasonably visible (even if slightly dim); false ONLY if clearly unusable "
    "(severely blurry/out-of-focus, pitch dark, finger-blocked, or blinding glare).\n"
    "Return JSON: {needed, clear, send (true when needed AND clear), hint (<=5 plain words, "
    "no years/ages, no questions, never advise opening any cover)}."
)

_FLASH_LITE_SCHEMA: Dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "needed": {"type": "BOOLEAN"},
        "clear": {"type": "BOOLEAN"},
        "send": {"type": "BOOLEAN"},
        "hint": {"type": "STRING"},
    },
    "required": ["needed", "clear", "send", "hint"],
}

_FORBIDDEN_HINT_RE = re.compile(
    r"(\?|\b(19\d{2}|20\d{2})\b|\b(years?\s+old|age|baujahr|open|unscrew|remove\s+cover|break\s+seal)\b)",
    re.IGNORECASE,
)


def _resize_jpeg_bytes(raw_bytes: bytes, max_dim: int = LIVE_GATE_MAX_DIM, quality: int = LIVE_GATE_JPEG_QUALITY) -> bytes:
    """Honor EXIF orientation and shrink to compact 448 px JPEG (~10-25 KB) for sub-second gating."""
    try:
        from PIL import Image, ImageOps  # type: ignore

        with Image.open(io.BytesIO(raw_bytes)) as im:
            im = ImageOps.exif_transpose(im)
            im = im.convert("RGB")
            if max(im.size) > max_dim:
                im.thumbnail((max_dim, max_dim))
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=quality)
            return buf.getvalue()
    except Exception:
        return raw_bytes


def _measure_quick_pixel_qa(raw_bytes: bytes, client_quality: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Use iOS ClientQA metrics if supplied; otherwise compute compact 128 px luma/glare/blur stats."""
    if isinstance(client_quality, dict):
        mean_lum = client_quality.get("mean_lum")
        glare_ratio = client_quality.get("glare_ratio")
        lap_var = client_quality.get("lap_var")
        if mean_lum is not None and glare_ratio is not None and lap_var is not None:
            try:
                return {
                    "mean_lum": float(mean_lum),
                    "glare_ratio": float(glare_ratio),
                    "lap_var": float(lap_var),
                    "warnings": list(client_quality.get("warnings") or []),
                }
            except (TypeError, ValueError):
                pass
    try:
        from PIL import Image, ImageOps  # type: ignore

        with Image.open(io.BytesIO(raw_bytes)) as im:
            im = ImageOps.exif_transpose(im).convert("L")
            im.thumbnail((128, 128))
            w, h = im.size
            px = im.tobytes()
            n = max(1, len(px))
            mean_lum = sum(px) / n
            glare_ratio = sum(1 for v in px if v > 245) / n
            lap_sum = 0.0
            lap_sq = 0.0
            n_lap = 0
            if w >= 3 and h >= 3:
                for r in range(1, h - 1):
                    off = r * w
                    for c in range(1, w - 1):
                        i = off + c
                        lap = -4.0 * px[i] + px[i - 1] + px[i + 1] + px[i - w] + px[i + w]
                        lap_sum += lap
                        lap_sq += lap * lap
                        n_lap += 1
            lap_mean = lap_sum / n_lap if n_lap else 0.0
            lap_var = max(0.0, (lap_sq / n_lap) - (lap_mean * lap_mean)) if n_lap else 0.0
            warnings = []
            if mean_lum < 58.0:
                warnings.append("too_dark")
            if glare_ratio > 0.12:
                warnings.append("glare_blowout")
            if lap_var < 250.0:
                warnings.append("possible_blur")
            return {
                "mean_lum": round(mean_lum, 2),
                "glare_ratio": round(glare_ratio, 4),
                "lap_var": round(lap_var, 2),
                "warnings": warnings,
            }
    except Exception:
        return {}


def _local_pixel_reject(qa: Dict[str, Any]) -> Optional[Tuple[bool, bool, str]]:
    """Ultra-conservative local reject for pitch-black/completely-flat frames only (0 API calls).

    Tuned for high recall so dim basements or bright white cabinets still reach the Gemini gate.
    Returns `(needed, clear, hint)` if rejected locally, or `None` to proceed to Gemini.
    """
    if not qa:
        return None
    mean_lum = float(qa.get("mean_lum", 128.0))
    glare_ratio = float(qa.get("glare_ratio", 0.0))
    lap_var = float(qa.get("lap_var", 500.0))

    if mean_lum < 18.0:
        return False, False, "Too dark — turn on a light"
    if glare_ratio > 0.70:
        return False, False, "Heavy glare — tilt slightly"
    if lap_var < 12.0:
        return False, False, "Blank or smeared — aim steadily"
    return None


def _default_hint(needed: bool, clear: bool, qa: Dict[str, Any]) -> str:
    if needed and clear:
        return "Clear shot — capturing"
    if not needed:
        return "Aim at cabinet, heater or roof"
    warnings = set(qa.get("warnings") or [])
    if "too_dark" in warnings:
        return "Too dark — turn on a light"
    if "glare_blowout" in warnings:
        return "Strong glare — tilt slightly"
    return "Hold steady for a sharper shot"


def _sanitize_hint(hint: Optional[str], needed: bool, clear: bool, qa: Dict[str, Any]) -> str:
    raw = str(hint or "").strip()
    if not raw or _FORBIDDEN_HINT_RE.search(raw):
        return _default_hint(needed, clear, qa)
    words = raw.split()
    if len(words) > 7:
        raw = " ".join(words[:7])
    return raw


def _extract_noul_answer(ans_obj: Any) -> Tuple[float, float]:
    """Read a Decisions API `noul` answer cleanly across SDK objects and dicts.

    Returns `(yes_prob, confidence)` in `0.0..1.0`.
    """
    if ans_obj is None:
        return 0.0, 0.0
    if isinstance(ans_obj, dict):
        raw_val = ans_obj.get("noul")
        if raw_val is None:
            raw_val = ans_obj.get("value")
        conf = ans_obj.get("confidence")
        prob = ans_obj.get("probability")
    else:
        raw_val = getattr(ans_obj, "noul", None)
        if raw_val is None:
            raw_val = getattr(ans_obj, "value", None)
        conf = getattr(ans_obj, "confidence", None)
        prob = getattr(ans_obj, "probability", None)

    if isinstance(raw_val, bool):
        yes_prob = 0.85 if raw_val else 0.15
    elif isinstance(raw_val, (int, float)):
        yes_prob = float(raw_val)
    elif isinstance(raw_val, str):
        yes_prob = 0.85 if raw_val.strip().lower() in ("true", "yes", "1") else 0.15
    elif prob is not None:
        yes_prob = float(prob)
    else:
        yes_prob = 0.0

    yes_prob = round(max(0.0, min(1.0, yes_prob)), 3)
    if conf is not None:
        confidence = float(conf)
    else:
        confidence = yes_prob if yes_prob >= 0.5 else (1.0 - yes_prob)
    return yes_prob, round(max(0.0, min(1.0, confidence)), 3)


def _run_with_timeout(fn: Callable[[], Any], timeout_sec: float) -> Any:
    box: Dict[str, Any] = {}
    done = threading.Event()

    def _worker() -> None:
        try:
            box["val"] = fn()
        except Exception as exc:
            box["err"] = exc
        finally:
            done.set()

    threading.Thread(target=_worker, daemon=True).start()
    if not done.wait(timeout_sec):
        raise TimeoutError(f"Live gate timed out after {timeout_sec:.1f}s")
    if "err" in box:
        raise box["err"]
    return box.get("val")


def _call_decision_api(beta_client: Any, jpeg_bytes: bytes, timeout_sec: float) -> Tuple[float, float, float, float]:
    b64 = base64.b64encode(jpeg_bytes).decode("ascii")

    def _invoke() -> Any:
        return beta_client.decisions.create(
            model=DECISION_MODEL,
            input=[
                {"type": "image", "data": b64, "mime_type": "image/jpeg"},
                {"type": "text", "text": "Gate this live site-visit camera frame."},
            ],
            questions={
                "needed": {"type": "noul", "instructions": DECISION_NEEDED_INSTRUCTIONS},
                "clear": {"type": "noul", "instructions": DECISION_CLEAR_INSTRUCTIONS},
            },
        )

    dec = _run_with_timeout(_invoke, timeout_sec)
    answers = dec.get("answers") if isinstance(dec, dict) else getattr(dec, "answers", None)
    if answers is None:
        raise ValueError("Empty answers from gemini-decision-1")
    ans_needed = answers.get("needed") if isinstance(answers, dict) else getattr(answers, "needed", None)
    ans_clear = answers.get("clear") if isinstance(answers, dict) else getattr(answers, "clear", None)
    needed_prob, needed_conf = _extract_noul_answer(ans_needed)
    clear_prob, clear_conf = _extract_noul_answer(ans_clear)
    return needed_prob, needed_conf, clear_prob, clear_conf


def _call_flash_lite_gate(client: Any, jpeg_bytes: bytes, timeout_sec: float) -> Tuple[bool, bool, str]:
    from google import genai  # type: ignore

    cfg_kwargs: Dict[str, Any] = {
        "response_mime_type": "application/json",
        "response_schema": _FLASH_LITE_SCHEMA,
        "temperature": 0,
        "max_output_tokens": 64,
    }
    media_res = getattr(getattr(genai.types, "MediaResolution", None), "MEDIA_RESOLUTION_LOW", None)
    if media_res is not None:
        cfg_kwargs["media_resolution"] = media_res
    cfg = genai.types.GenerateContentConfig(**cfg_kwargs)

    def _invoke() -> Any:
        return client.models.generate_content(
            model=FALLBACK_GATE_MODEL,
            contents=[
                genai.types.Part.from_bytes(data=jpeg_bytes, mime_type="image/jpeg"),
                FLASH_LITE_GATE_PROMPT,
            ],
            config=cfg,
        )

    resp = _run_with_timeout(_invoke, timeout_sec)
    raw_text = (getattr(resp, "text", None) or "").strip()
    if not raw_text:
        raise ValueError("Empty response from flash-lite live gate")
    try:
        parsed = json.loads(raw_text)
    except Exception:
        parsed = _extract_json_block(raw_text)
    if isinstance(parsed, list) and parsed:
        parsed = parsed[0]
    if not isinstance(parsed, dict):
        raise ValueError("Non-object JSON from flash-lite live gate")
    needed = bool(parsed.get("needed", False))
    clear = bool(parsed.get("clear", False))
    hint = str(parsed.get("hint") or "").strip()
    return needed, clear, hint


_DECISION_CLIENT_LOCK = threading.Lock()
_DECISION_CLIENT_CACHE: Dict[str, Any] = {}


def _get_dedicated_decision_client() -> Optional[Any]:
    """Return a cached AI Studio v1beta client for `REONIC_DECISION_API_KEY` if set.

    Lets Vertex AI ADC hosts keep their main engine on Vertex while running `/api/live-gate`
    on `gemini-decision-1` (~250-450 ms, 0 output tokens) without switching the whole server.
    """
    key = (os.environ.get("REONIC_DECISION_API_KEY") or "").strip()
    if not key:
        return None
    with _DECISION_CLIENT_LOCK:
        hit = _DECISION_CLIENT_CACHE.get(key)
        if hit is not None:
            return hit
        from google import genai  # type: ignore

        cli = genai.Client(api_key=key, http_options={"api_version": "v1beta", "timeout": 30_000})
        _DECISION_CLIENT_CACHE[key] = cli
        return cli


def gate_live_frame(
    raw_bytes: bytes,
    *,
    client_quality: Optional[Dict[str, Any]] = None,
    min_needed_prob: float = LIVE_GATE_MIN_NEEDED_PROB,
    min_clear_prob: float = LIVE_GATE_MIN_CLEAR_PROB,
    timeout_sec: float = LIVE_GATE_TIMEOUT_SEC,
    clients_override: Optional[Tuple[Any, Any, str]] = None,
) -> Dict[str, Any]:
    """Decide cheaply whether a live camera frame is worth sending to `/api/upload-photo`."""
    t0 = time.monotonic()
    qa = _measure_quick_pixel_qa(raw_bytes, client_quality=client_quality)

    local_hit = _local_pixel_reject(qa)
    if local_hit is not None:
        needed, clear, hint = local_hit
        return {
            "needed": needed,
            "clear": clear,
            "send": False,
            "confidence": 0.95,
            "needed_confidence": 0.95,
            "clear_confidence": 0.95,
            "hint": hint,
            "engine": "local_pixel_qa",
            "fallback_reason": None,
            "latency_ms": int(round((time.monotonic() - t0) * 1000.0)),
        }

    dedicated_beta = None if clients_override is not None else _get_dedicated_decision_client()
    if clients_override is None and dedicated_beta is None and not has_gemini_auth():
        return {
            "needed": False,
            "clear": False,
            "send": False,
            "confidence": 0.0,
            "needed_confidence": 0.0,
            "clear_confidence": 0.0,
            "hint": "Live gate offline",
            "engine": "offline",
            "fallback_reason": "no_gemini_auth",
            "latency_ms": int(round((time.monotonic() - t0) * 1000.0)),
        }

    if clients_override is not None:
        client, beta_client, _auth_mode = clients_override
    else:
        client = None
        beta_client = dedicated_beta
        if has_gemini_auth():
            client, default_beta, _auth_mode = make_gemini_clients()
            if beta_client is None:
                beta_client = default_beta
    jpeg_bytes = _resize_jpeg_bytes(raw_bytes)

    use_decision = str(os.environ.get("REONIC_LIVE_GATE_USE_DECISION_API", "1")).strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )
    fallback_reason: Optional[str] = None

    # Primary: Gemini Decisions API (v1beta, AI Studio key, 0 output tokens)
    # Recall-first threshold: reject ONLY when prob < 0.35 (>=65% sure it is irrelevant or unusable).
    if use_decision and beta_client is not None and hasattr(beta_client, "decisions"):
        try:
            needed_prob, needed_conf, clear_prob, clear_conf = _call_decision_api(beta_client, jpeg_bytes, timeout_sec)
            needed = needed_prob >= min_needed_prob
            clear = clear_prob >= min_clear_prob
            send = bool(needed and clear)
            conf = round(min(needed_prob, clear_prob) if send else max(1.0 - needed_prob, 1.0 - clear_prob), 3)
            hint = _default_hint(needed, clear, qa)
            return {
                "needed": needed,
                "clear": clear,
                "send": send,
                "needed_prob": needed_prob,
                "clear_prob": clear_prob,
                "confidence": conf,
                "needed_confidence": needed_conf,
                "clear_confidence": clear_conf,
                "hint": hint,
                "engine": DECISION_MODEL,
                "fallback_reason": None,
                "latency_ms": int(round((time.monotonic() - t0) * 1000.0)),
            }
        except Exception as exc:
            fallback_reason = f"decision_api_error:{type(exc).__name__}"
    elif use_decision:
        fallback_reason = "decision_api_requires_ai_studio_key"

    # Automatic fast fallback: gemini-3.5-flash-lite (works on both Vertex AI ADC and AI Studio)
    if client is not None:
        try:
            needed, clear, raw_hint = _call_flash_lite_gate(client, jpeg_bytes, timeout_sec)
            send = bool(needed and clear)
            hint = _sanitize_hint(raw_hint, needed, clear, qa)
            return {
                "needed": needed,
                "clear": clear,
                "send": send,
                "confidence": 0.85 if send else 0.8,
                "needed_confidence": 0.85,
                "clear_confidence": 0.85,
                "hint": hint,
                "engine": FALLBACK_GATE_MODEL,
                "fallback_reason": fallback_reason,
                "latency_ms": int(round((time.monotonic() - t0) * 1000.0)),
            }
        except Exception as exc:
            return {
                "needed": False,
                "clear": False,
                "send": False,
                "confidence": 0.0,
                "needed_confidence": 0.0,
                "clear_confidence": 0.0,
                "hint": "Live check busy — hold steady",
                "engine": "error",
                "fallback_reason": f"{fallback_reason or 'primary'}|{type(exc).__name__}",
                "latency_ms": int(round((time.monotonic() - t0) * 1000.0)),
            }

    return {
        "needed": False,
        "clear": False,
        "send": False,
        "confidence": 0.0,
        "needed_confidence": 0.0,
        "clear_confidence": 0.0,
        "hint": "Live gate unavailable",
        "engine": "offline",
        "fallback_reason": fallback_reason or "no_client",
        "latency_ms": int(round((time.monotonic() - t0) * 1000.0)),
    }
