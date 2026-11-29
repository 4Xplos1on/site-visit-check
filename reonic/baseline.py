"""DONE 3: Single-prompt Gemini baseline for Reonic Site Visit Copilot.

Intentionally implements the naive hackathon approach ("one giant prompt" with
all photos + full transcript + checklist template) so bench.py can measure the
exact failure modes and prove whether the multi-stage pipeline beats it on the
frozen holdout and adversarial mutations.
"""
from __future__ import annotations

import base64
import io
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def load_resized_jpeg_bytes(image_path: Path, max_dim: int = 1024, quality: int = 85) -> bytes:
    """Resize large site-visit JPEGs (1+ MB -> ~80 KB) and honor EXIF orientation (M-0287 #2)
    so portrait iPhone photos never reach Gemini sideways."""
    raw = image_path.read_bytes()
    try:
        from PIL import Image, ImageOps  # type: ignore

        with Image.open(io.BytesIO(raw)) as im:
            exif_orient = im.getexif().get(274, 1) if hasattr(im, "getexif") else 1
            im = ImageOps.exif_transpose(im)
            w, h = im.size
            if max(w, h) <= max_dim and exif_orient == 1:
                return raw
            im = im.convert("RGB")
            if max(w, h) > max_dim:
                im.thumbnail((max_dim, max_dim))
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=quality)
            return buf.getvalue()
    except Exception:
        return raw

from .schema import ReonicChecklistSchema, resolve_images_dir

BASELINE_MODEL = os.environ.get("REONIC_BASELINE_MODEL", "gemini-4-hydrogen")


def _load_dotenv_if_present() -> None:
    """Load local .env file without ever printing or committing secrets."""
    candidates = [
        Path.cwd() / ".env",
        Path(__file__).resolve().parents[1] / ".env",
    ]
    env_override = os.environ.get("SITEGATE_ENV_FILE")
    if env_override:
        candidates.append(Path(env_override))
    for env_path in candidates:
        if env_path.exists():
            for line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k and k not in os.environ:
                    os.environ[k] = v


def _extract_json_block(text: str) -> Dict[str, Any]:
    text = text.strip()
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, flags=re.S)
    if m:
        text = m.group(1)
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1:
            text = text[start : end + 1]
    return json.loads(text)


def build_single_prompt(schema: ReonicChecklistSchema, transcript: Dict[str, Any], photo_files: List[str]) -> str:
    segs = transcript.get("segments", [])
    tr_lines = [
        f"[{s.get('timeSeconds', 0):.1f}s] {s.get('speaker', 'Speaker')}: {s.get('text', '')}"
        for s in segs
    ]
    return (
        "You are filling out a Reonic renewable-energy site-visit checklist from unsorted photos "
        "and a visit transcript. Return ONLY valid JSON with keys:\n"
        '  "items": { "<item_uuid>": { "status": "filled"|"unknown"|"conflict"|"needs_human"|"signature_human_only", '
        '"value": <string|list|null>, "part_ids": [<uuid>], "confidence": 0.0..1.0, '
        '"evidence": [{"type": "photo"|"transcript", ...}], "note": "..." } },\n'
        '  "photo_to_slot": { "<photo_basename>": "<image_part_uuid_or_none>" },\n'
        '  "flags": [ {"type": "missing"|"conflict"|"overlooked"|"photo_quality", "severity": "high"|"medium"|"low", '
        '"code": "...", "target_item_id": "<uuid_or_null>", "text": "..."} ]\n\n'
        "Rules: Leave Signature items empty (signature_human_only). Do not invent answers not supported by photos or transcript.\n\n"
        f"{schema.compact_prompt_summary()}\n\n"
        f"PHOTOS ATTACHED (in order): {json.dumps(photo_files)}\n\n"
        "TRANSCRIPT:\n" + "\n".join(tr_lines)
    )


def has_gemini_auth() -> bool:
    """Return True if google-genai SDK is installed AND either AI Studio GEMINI_API_KEY or Vertex AI ADC project env is configured."""
    import importlib.util

    _load_dotenv_if_present()
    try:
        if importlib.util.find_spec("google.genai") is None:
            return False
    except (ModuleNotFoundError, ValueError):
        return False
    return bool(
        os.environ.get("GEMINI_API_KEY")
        or os.environ.get("VERTEX_PROJECT")
        or os.environ.get("GOOGLE_CLOUD_PROJECT")
        or os.environ.get("GOOGLE_CLOUD_QUOTA_PROJECT")
    )


_GEMINI_CLIENT_LOCK = threading.RLock()
_GEMINI_CLIENT_CACHE_LOCK = _GEMINI_CLIENT_LOCK
_GEMINI_CLIENT_CACHE: Dict[Tuple[str, ...], Tuple[Any, Optional[Any], str]] = {}


def clear_gemini_client_cache() -> None:
    """Clear cached genai.Client singletons (primarily for tests switching credentials)."""
    with _GEMINI_CLIENT_LOCK:
        _GEMINI_CLIENT_CACHE.clear()


def make_gemini_clients() -> tuple[Any, Optional[Any], str]:
    """Return cached (client, beta_client_or_none, auth_mode) using GEMINI_API_KEY or Vertex AI ADC.
    Singleton keyed by credential tuple avoids ~0.7-2.7s client init overhead per photo upload (M-0319 #4)."""
    _load_dotenv_if_present()
    from google import genai  # type: ignore

    api_key = os.environ.get("GEMINI_API_KEY") or ""
    if api_key:
        cache_key = ("ai_studio", api_key)
        with _GEMINI_CLIENT_LOCK:
            hit = _GEMINI_CLIENT_CACHE.get(cache_key)
            if hit is not None:
                return hit
            client = genai.Client(api_key=api_key, http_options={"timeout": 120_000})
            beta_client = genai.Client(
                api_key=api_key,
                http_options={"api_version": "v1beta", "timeout": 120_000},
            )
            val = (client, beta_client, "ai_studio_api_key")
            _GEMINI_CLIENT_CACHE[cache_key] = val
            return val

    project = (
        os.environ.get("VERTEX_PROJECT")
        or os.environ.get("GOOGLE_CLOUD_PROJECT")
        or os.environ.get("GOOGLE_CLOUD_QUOTA_PROJECT")
        or ""
    )
    if project:
        location = os.environ.get("VERTEX_LOCATION") or os.environ.get("GOOGLE_CLOUD_LOCATION") or "global"
        cache_key = ("vertex", project, location)
        with _GEMINI_CLIENT_LOCK:
            hit = _GEMINI_CLIENT_CACHE.get(cache_key)
            if hit is not None:
                return hit
            client = genai.Client(
                vertexai=True,
                project=project,
                location=location,
                http_options={"timeout": 120_000},
            )
            val = (client, None, f"vertexai_adc:{project}/{location}")
            _GEMINI_CLIENT_CACHE[cache_key] = val
            return val

    raise RuntimeError(
        "Neither GEMINI_API_KEY nor GOOGLE_CLOUD_QUOTA_PROJECT/GOOGLE_CLOUD_PROJECT found in environment or .env. "
        "Put your business-account Gemini key in .env (gitignored) or run on a Vertex AI ADC machine."
    )


def run_gemini_single_prompt_baseline(
    schema: ReonicChecklistSchema,
    transcript: Dict[str, Any],
    photo_files: List[str],
    images_dir: Optional[Path] = None,
    model: str = BASELINE_MODEL,
) -> Dict[str, Any]:
    """Run one single Gemini call with all photos + transcript + schema."""
    from google import genai  # type: ignore

    client, _beta, auth_mode = make_gemini_clients()
    img_root = images_dir or resolve_images_dir()
    prompt_text = build_single_prompt(schema, transcript, photo_files)

    # Prefer Interactions API (Berlin Gemini 4 Builder Guide), fallback to generate_content
    contents: List[Any] = [{"type": "text", "text": prompt_text}]
    gen_parts: List[Any] = [prompt_text]
    for fn in photo_files:
        p = img_root / fn
        if p.exists():
            raw_b = load_resized_jpeg_bytes(p, max_dim=1024)
            b64 = base64.b64encode(raw_b).decode("ascii")
            contents.append({"type": "image", "data": b64, "mime_type": "image/jpeg"})
            gen_parts.append(genai.types.Part.from_bytes(data=raw_b, mime_type="image/jpeg"))

    raw_text = ""
    api_path = "vertex_generate_content" if auth_mode.startswith("vertexai") else "interactions"
    fallback_error = None
    t0 = time.monotonic()
    if auth_mode.startswith("vertexai"):
        try:
            cfg = genai.types.GenerateContentConfig(
                thinking_config=genai.types.ThinkingConfig(thinking_level="LOW"),
            )
            resp = client.models.generate_content(model=model, contents=gen_parts, config=cfg)
        except Exception:
            resp = client.models.generate_content(model=model, contents=gen_parts)
        raw_text = resp.text or ""
    else:
        try:
            interaction = client.interactions.create(
                model=model,
                input=contents,
                generation_config={"thinking_level": "medium"},
            )
            raw_text = interaction.output_text or ""
            if not raw_text.strip():
                raise ValueError("Empty interactions output_text")
        except Exception as exc:
            api_path = "generate_content_fallback"
            fallback_error = f"{type(exc).__name__}: {str(exc)[:180]}"
            resp = client.models.generate_content(model=model, contents=gen_parts)
            raw_text = resp.text or ""
    elapsed = round(time.monotonic() - t0, 2)

    parsed = _extract_json_block(raw_text)
    parsed.setdefault("meta", {})["predictor"] = f"gemini_single_prompt:{model}"
    parsed["meta"]["auth_mode"] = auth_mode
    parsed["meta"]["telemetry"] = {
        "api_path": api_path,
        "latency_sec": elapsed,
        "fallback_error": fallback_error,
    }
    return parsed
