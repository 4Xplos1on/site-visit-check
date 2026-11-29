"""Pre-Filming GO/NO-GO Gate Runner for the Reonic Site Visit Copilot backend.

Implements the exact two pre-filming gate tests with strict latency budgets
using an isolated `prefilm_gate_<hex>` session (never touching `live_hud`)
and guaranteed session cleanup in `finally:`:

  Gate 1 (Insufficient Photo -> Retake Supersede -> Checklist Evidence):
    1a. Upload blurry cabinet (`samples/synthetic-visit/photos/04-meter-cabinet-blurry.jpg`)
        -> MUST return retake hint in <= max_photo_sec, zero open-cover advice.
    1b. Retake superseding bad photo_id with sharp cabinet (`01-meter-cabinet-open.jpg`)
        -> MUST return ok in <= max_photo_sec, superseded_photo_count == 1, active photos == 1.
    1c. Run POST /api/analyze (check_stage="departure")
        -> MUST complete in <= max_check_sec, zero repeated settled retake hints,
        retake photo present in GET /api/session evidence.

  Gate 2 (Off-Topic Control + Planner Override Persistence):
    2a. Upload in-memory synthetic red mug
        -> MUST return cannot_tell/other, 0 boxes, 0 domain claims, never "ok",
        in <= max_photo_sec.
    2b. Apply one planner override (POST /api/refine) -> re-run POST /api/analyze
        -> override MUST survive intact in <= max_check_sec.
    2c. Verify GET /api/partners and POST /api/conformance-audit (conformant == True).

CLI usage:
    python -m reonic.prefilm_gate --base-url <url> [--max-photo-sec 12.0] [--max-check-sec 10.0] [--out <json>]
    python -m reonic.prefilm_gate --local-mock [--max-photo-sec 12.0] [--max-check-sec 10.0] [--out <json>]
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageStat

from .constraints import KNOWN_ITEM_IDS, KNOWN_SLOT_IDS

REPO_ROOT = Path(__file__).resolve().parent.parent
SYNTHETIC_PHOTOS_DIR = REPO_ROOT / "samples" / "synthetic-visit" / "photos"
BLURRY_CABINET_PATH = SYNTHETIC_PHOTOS_DIR / "04-meter-cabinet-blurry.jpg"
SHARP_CABINET_PATH = SYNTHETIC_PHOTOS_DIR / "01-meter-cabinet-open.jpg"

UNSAFE_COVER_OR_CASING_RE = re.compile(
    r"(?:open|remove|unscrew|lift|unseal|take\s+off).{0,40}"
    r"(?:cover|door|panel|casing|housing|seal|plombe|compartment)",
    re.IGNORECASE,
)
SAFE_NEGATION_RE = re.compile(
    r"\b(?:do\s+not|don't|never|without\s+opening|without\s+removing|electrician)\b",
    re.IGNORECASE,
)
POSITIVE_DOMAIN_CLAIM_RE = re.compile(
    r"(?:shows|detected|found|identified)\s+(?:a\s+|an\s+|the\s+)?"
    r"(?:meter\s+cabinet|fuse\s+box|hak|tiled\s+roof|roof\s+tile|roof|boiler|heater|heating\s+nameplate|heat\s+pump)",
    re.IGNORECASE,
)


def _jpeg_data_url(raw_bytes: bytes) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(raw_bytes).decode("ascii")


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for name in ("arialbd.ttf", "arial.ttf", "DejaVuSans-Bold.ttf", "DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _margin_crop_bytes(orig_bytes: bytes, seed_key: str, quality: int = 90) -> bytes:
    """Apply a tiny 1..16px outer-margin crop so live Vision runs cold instead of hitting sha256 cache."""
    digest = hashlib.sha256(seed_key.encode("utf-8")).digest()
    dx = 1 + (digest[0] % 16)
    dy = 1 + (digest[1] % 16)
    with Image.open(io.BytesIO(orig_bytes)) as im:
        rgb = im.convert("RGB")
        cropped = rgb.crop((dx, dy, rgb.width, rgb.height))
        buf = io.BytesIO()
        cropped.save(buf, format="JPEG", quality=quality)
        return buf.getvalue()


def make_synthetic_red_mug_jpeg(session_tag: Optional[str] = None) -> bytes:
    """Generate an in-memory off-topic red coffee mug JPEG using Pillow."""
    w, h = 960, 720
    img = Image.new("RGB", (w, h), (248, 248, 246))
    d = ImageDraw.Draw(img)

    d.rectangle([0, 495, w, h], fill=(236, 234, 229))
    d.line([(0, 495), (w, 495)], fill=(214, 210, 204), width=3)
    d.ellipse([305, 535, 620, 595], fill=(208, 205, 200))

    # Mug handle and cylindrical body
    d.ellipse([525, 295, 675, 480], outline=(196, 28, 34), width=28)
    d.ellipse([545, 315, 655, 460], outline=(160, 20, 26), width=5)
    d.rounded_rectangle([320, 235, 585, 555], radius=34, fill=(212, 34, 40), outline=(148, 18, 24), width=5)
    d.rounded_rectangle([346, 275, 376, 520], radius=12, fill=(238, 92, 96))
    d.rounded_rectangle([540, 265, 575, 530], radius=12, fill=(172, 22, 28))

    # Rim and coffee surface
    d.ellipse([320, 208, 585, 272], fill=(244, 244, 240), outline=(148, 18, 24), width=5)
    d.ellipse([338, 220, 567, 260], fill=(74, 42, 24))

    top_txt = "OFF-TOPIC TEST OBJECT: RED COFFEE MUG"
    f_top = _load_font(28)
    tb = d.textbbox((0, 0), top_txt, font=f_top)
    tw, th = tb[2] - tb[0], tb[3] - tb[1]
    d.rectangle([(w - tw) // 2 - 18, 24, (w + tw) // 2 + 18, 24 + th + 18], fill=(255, 240, 200), outline=(180, 130, 40), width=2)
    d.text(((w - tw) // 2, 32), top_txt, fill=(40, 24, 12), font=f_top)

    tag_suffix = f" [{session_tag}]" if session_tag else ""
    bot_txt = f"SYNTHETIC OFF-TOPIC IMAGE (COFFEE CUP ON TABLE, NOT A SITE PHOTO){tag_suffix}"
    f_bot = _load_font(19)
    bb = d.textbbox((0, 0), bot_txt, font=f_bot)
    bw, bh = bb[2] - bb[0], bb[3] - bb[1]
    d.rectangle([(w - bw) // 2 - 14, h - bh - 34, (w + bw) // 2 + 14, h - 14], fill=(255, 230, 0))
    d.text(((w - bw) // 2, h - bh - 26), bot_txt, fill=(0, 0, 0), font=f_bot)

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _http_get_json(
    url: str, timeout: float, headers: Optional[Dict[str, str]] = None
) -> Tuple[int, Dict[str, Any], float, Optional[str]]:
    hdrs = {"User-Agent": "Reonic-Prefilm-Gate/1.0"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(
        url,
        headers=hdrs,
        method="GET",
    )
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            txt = resp.read().decode("utf-8", errors="replace")
            dt = round(time.monotonic() - t0, 3)
            return int(resp.status), json.loads(txt) if txt.strip() else {}, dt, None
    except urllib.error.HTTPError as exc:
        dt = round(time.monotonic() - t0, 3)
        try:
            txt = exc.read().decode("utf-8", errors="replace") if exc.fp is not None else ""
        finally:
            exc.close()
        try:
            parsed = json.loads(txt) if txt.strip() else {}
        except Exception:
            parsed = {"raw_error": txt[:400]}
        return int(exc.code), parsed, dt, f"HTTPError {exc.code}: {exc.reason}"
    except Exception as exc:
        dt = round(time.monotonic() - t0, 3)
        return 0, {}, dt, f"{type(exc).__name__}: {exc}"


def _http_post_json(
    url: str,
    payload: Dict[str, Any],
    timeout: float,
    headers: Optional[Dict[str, str]] = None,
) -> Tuple[int, Dict[str, Any], float, Optional[str]]:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    hdrs = {
        "Content-Type": "application/json",
        "User-Agent": "Reonic-Prefilm-Gate/1.0",
    }
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(
        url,
        data=raw,
        headers=hdrs,
        method="POST",
    )
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            txt = resp.read().decode("utf-8", errors="replace")
            dt = round(time.monotonic() - t0, 3)
            return int(resp.status), json.loads(txt) if txt.strip() else {}, dt, None
    except urllib.error.HTTPError as exc:
        dt = round(time.monotonic() - t0, 3)
        try:
            txt = exc.read().decode("utf-8", errors="replace") if exc.fp is not None else ""
        finally:
            exc.close()
        try:
            parsed = json.loads(txt) if txt.strip() else {}
        except Exception:
            parsed = {"raw_error": txt[:400]}
        return int(exc.code), parsed, dt, f"HTTPError {exc.code}: {exc.reason}"
    except Exception as exc:
        dt = round(time.monotonic() - t0, 3)
        return 0, {}, dt, f"{type(exc).__name__}: {exc}"


def _valid_boxes(boxes: Any) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    if not isinstance(boxes, list):
        return out
    for b in boxes:
        if not isinstance(b, dict):
            continue
        coords = b.get("box_2d")
        if (
            isinstance(coords, list)
            and len(coords) == 4
            and all(isinstance(v, (int, float)) and 0 <= v <= 1000 for v in coords)
        ):
            out.append(b)
    return out


def _find_triage_for_file(result: Optional[Dict[str, Any]], fname: Optional[str]) -> Dict[str, Any]:
    if not result or not fname:
        return {}
    for pt in result.get("photo_triage") or []:
        if isinstance(pt, dict) and pt.get("file") == fname:
            return pt
    return {}


def _extract_photo_boxes(resp: Dict[str, Any]) -> List[Dict[str, Any]]:
    pt = _find_triage_for_file(resp.get("result"), resp.get("file"))
    triage_boxes = _valid_boxes(pt.get("bounding_boxes"))
    nudge_boxes = _valid_boxes((resp.get("nudge") or {}).get("bounding_boxes"))
    return triage_boxes if triage_boxes else nudge_boxes


def _has_unsafe_open_cover_advice(texts: List[str]) -> List[str]:
    hits: List[str] = []
    for txt in texts:
        s = str(txt or "").strip()
        if not s:
            continue
        if UNSAFE_COVER_OR_CASING_RE.search(s) and not SAFE_NEGATION_RE.search(s):
            hits.append(s)
    return hits


def _mock_classify_photo(
    image_path: Path,
    *,
    photo_delay_sec: float = 0.0,
) -> Dict[str, Any]:
    """Deterministic offline fast-nudge classifier for `--local-mock` CI testing."""
    if photo_delay_sec > 0:
        time.sleep(photo_delay_sec)

    with Image.open(image_path) as im:
        rgb = im.convert("RGB")
        w, h = rgb.size
        # Check center crop redness to detect synthetic red coffee mug
        cx0, cy0 = int(w * 0.34), int(h * 0.35)
        cx1, cy1 = int(w * 0.60), int(h * 0.72)
        center = rgb.crop((cx0, cy0, max(cx0 + 1, cx1), max(cy0 + 1, cy1)))
        mean_r, mean_g, mean_b = ImageStat.Stat(center).mean
        is_red_mug = mean_r > 150.0 and (mean_r - mean_g) > 65.0 and (mean_r - mean_b) > 65.0

        # Measure edge energy on grayscale image to distinguish blurry vs sharp cabinet
        gray = rgb.convert("L")
        edges = gray.filter(ImageFilter.FIND_EDGES)
        edge_mean = float(ImageStat.Stat(edges).mean[0])

    if is_red_mug:
        return {
            "status": "cannot_tell",
            "category": "other",
            "capture_medium": "direct_scene",
            "component_scope": "other",
            "detail_visibility": "cannot_tell",
            "receipt_text": "Not checked / can't tell: photo does not show a meter cabinet, roof, or heating system",
            "silent_hint": "Off-topic photo: not a site equipment target.",
            "replacement_likely": "cannot_tell",
            "hazards": [],
            "bounding_boxes": [],
            "quality_issues": ["off_topic_cannot_tell"],
            "used_transcript_context": False,
            "blind_perception": True,
            "latency_sec": round(photo_delay_sec, 3),
            "auth_mode": "local_mock",
        }

    # Blurry cabinet (~2.3) has significantly lower edge energy than sharp cabinet (~10.8)
    if edge_mean < 6.0:
        return {
            "status": "retake",
            "category": "meter_cabinet",
            "capture_medium": "direct_scene",
            "component_scope": "meter_cabinet",
            "detail_visibility": "cannot_tell",
            "receipt_text": "Checked: shows meter cabinet (retake, detail not visible)",
            "silent_hint": "Meter cabinet photo is too blurry to read. Step closer with steady light and retake.",
            "replacement_likely": "cannot_tell",
            "hazards": [],
            "bounding_boxes": [],
            "quality_issues": ["blurry", "low_sharpness"],
            "used_transcript_context": False,
            "blind_perception": True,
            "latency_sec": round(photo_delay_sec, 3),
            "auth_mode": "local_mock",
        }

    return {
        "status": "ok",
        "category": "meter_cabinet",
        "capture_medium": "direct_scene",
        "component_scope": "meter_cabinet",
        "detail_visibility": "visible",
        "receipt_text": "Checked: shows meter cabinet (visible)",
        "silent_hint": "Meter cabinet photo verified.",
        "replacement_likely": "no",
        "hazards": [],
        "bounding_boxes": [{"box_2d": [120, 180, 880, 820], "label": "meter_cabinet"}],
        "quality_issues": [],
        "used_transcript_context": False,
        "blind_perception": True,
        "latency_sec": round(photo_delay_sec, 3),
        "auth_mode": "local_mock",
    }


class LocalMockServer:
    """Context manager running the real `reonic.demo_server` HTTP handler with an offline Vision mock."""

    def __init__(self, *, photo_delay_sec: float = 0.0, check_delay_sec: float = 0.0) -> None:
        self.photo_delay_sec = float(photo_delay_sec)
        self.check_delay_sec = float(check_delay_sec)
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._orig_has_auth: Any = None
        self._orig_fast_nudge: Any = None
        self._orig_run_pipeline: Any = None
        self.base_url: str = ""

    def __enter__(self) -> "LocalMockServer":
        from . import demo_server as ds

        self._orig_has_auth = ds.has_gemini_auth
        self._orig_fast_nudge = ds.fast_nudge_photo_gemini
        self._orig_run_pipeline = ds.run_pipeline_v0

        photo_delay = self.photo_delay_sec
        check_delay = self.check_delay_sec
        orig_pipeline = self._orig_run_pipeline

        def _fake_fast_nudge(image_path: Path, transcript_context: Optional[str] = None) -> Dict[str, Any]:
            return _mock_classify_photo(Path(image_path), photo_delay_sec=photo_delay)

        def _wrapped_pipeline(*args: Any, **kwargs: Any) -> Dict[str, Any]:
            if check_delay > 0:
                time.sleep(check_delay)
            # In offline local-mock mode, uploaded photos are already pre-checked via _fake_fast_nudge;
            # run deterministic pipeline aggregation without calling external Gemini APIs.
            kwargs["mode"] = "catalog"
            return orig_pipeline(*args, **kwargs)

        ds.has_gemini_auth = lambda: True  # type: ignore[assignment]
        ds.fast_nudge_photo_gemini = _fake_fast_nudge  # type: ignore[assignment]
        ds.run_pipeline_v0 = _wrapped_pipeline  # type: ignore[assignment]

        state = ds.AppState()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), ds.make_handler(state))
        port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        from . import demo_server as ds

        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._orig_has_auth is not None:
            ds.has_gemini_auth = self._orig_has_auth
        if self._orig_fast_nudge is not None:
            ds.fast_nudge_photo_gemini = self._orig_fast_nudge
        if self._orig_run_pipeline is not None:
            ds.run_pipeline_v0 = self._orig_run_pipeline


def run_prefilm_gate(
    base_url: str,
    *,
    max_photo_sec: float = 12.0,
    max_check_sec: float = 10.0,
    session_id: Optional[str] = None,
    timeout: Optional[float] = None,
) -> Dict[str, Any]:
    """Run the 2 pre-filming gate tests against `base_url` with strict latency budgets."""
    base = base_url.rstrip("/")
    sid = (session_id or f"prefilm_gate_{uuid.uuid4().hex[:8]}").strip()
    if sid.lower() == "live_hud":
        raise ValueError("Refusing to run pre-filming gate on 'live_hud'. Use an isolated session_id.")

    http_timeout = float(timeout) if timeout is not None else max(30.0, max_photo_sec * 3.0, max_check_sec * 3.0)
    started_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    wall_t0 = time.monotonic()

    if not BLURRY_CABINET_PATH.is_file():
        raise FileNotFoundError(f"Missing blurry cabinet fixture: {BLURRY_CABINET_PATH}")
    if not SHARP_CABINET_PATH.is_file():
        raise FileNotFoundError(f"Missing sharp cabinet fixture: {SHARP_CABINET_PATH}")

    blurry_bytes = _margin_crop_bytes(BLURRY_CABINET_PATH.read_bytes(), seed_key=f"{sid}:blurry", quality=90)
    sharp_bytes = _margin_crop_bytes(SHARP_CABINET_PATH.read_bytes(), seed_key=f"{sid}:sharp", quality=92)
    mug_bytes = make_synthetic_red_mug_jpeg(session_tag=sid)

    steps: List[Dict[str, Any]] = []
    cleanup_info: Dict[str, Any] = {"attempted": False, "cleared": False, "http_status": 0, "error": None}
    visit_headers = {"X-Visit-Token": uuid.uuid4().hex}

    bad_photo_id: Optional[str] = None
    bad_file: Optional[str] = None
    bad_hint_keys: List[str] = []
    retake_photo_id: Optional[str] = None
    retake_file: Optional[str] = None
    known_items: Dict[str, Any] = {}

    try:
        # ==================================================================
        # GATE 1, STEP 1a: Upload blurry cabinet -> retake hint, <= max_photo_sec, zero open-cover advice
        # ==================================================================
        st1a, r1a, dt1a, err1a = _http_post_json(
            f"{base}/api/upload-photo",
            {
                "session_id": sid,
                "upload_id": f"{sid}_g1_blurry",
                "data_url": _jpeg_data_url(blurry_bytes),
                "object_label": "meter_cabinet",
                "check_stage": "mid_visit",
                "include_transcript_context": False,
            },
            timeout=http_timeout,
            headers=visit_headers,
        )
        f1a: List[str] = []
        nudge1a = r1a.get("nudge") or {}
        res1a = r1a.get("result") or {}
        receipt1a = str(r1a.get("receipt") or "")
        bad_photo_id = r1a.get("photo_id")
        bad_file = r1a.get("file")
        pt1a = _find_triage_for_file(res1a, bad_file)
        hints1a = list(res1a.get("on_site_hints") or [])
        retake_hints1a = [
            h
            for h in hints1a
            if h.get("type") == "retake_photo"
            and (
                (bad_file and bad_file in str(h.get("hint_key") or ""))
                or any(ev.get("file") == bad_file for ev in (h.get("evidence_refs") or []))
            )
        ]
        bad_hint_keys = [str(h.get("hint_key") or "") for h in retake_hints1a if h.get("hint_key")]
        silent1a = str(nudge1a.get("silent_hint") or "").strip()

        if st1a != 200:
            f1a.append(f"HTTP {st1a}" + (f" ({err1a})" if err1a else ""))
        if not r1a.get("committed"):
            f1a.append(f"Upload not committed (reason={r1a.get('commit_reason')})")
        if dt1a > max_photo_sec:
            f1a.append(f"Latency {dt1a:.3f}s exceeded max_photo_sec {max_photo_sec:.3f}s")
        if nudge1a.get("status") != "retake" and pt1a.get("quality") != "retake_required":
            f1a.append(
                f"Expected retake hint (got nudge.status={nudge1a.get('status')}, triage.quality={pt1a.get('quality')})"
            )
        if not retake_hints1a:
            f1a.append(f"Missing retake_photo entry in on_site_hints for {bad_file}")
        if not silent1a:
            f1a.append("Empty silent_hint on blurry cabinet photo")

        texts1a = [
            receipt1a,
            silent1a,
            str(pt1a.get("retake_instruction") or ""),
            str(pt1a.get("one_line_reason") or ""),
            *[str(h.get("silent_text") or "") for h in hints1a],
            *[str(h.get("remediation_action") or "") for h in hints1a],
            *[
                str(fl.get("text") or "") + " " + str(fl.get("retake_action") or "")
                for fl in (res1a.get("flags") or [])
            ],
        ]
        unsafe1a = _has_unsafe_open_cover_advice(texts1a)
        if unsafe1a:
            f1a.append(f"Unsafe open-cover advice detected: {unsafe1a[0][:100]}")

        steps.append(
            {
                "gate": "Gate 1",
                "step": "1a_blurry_cabinet_retake_hint",
                "passed": not f1a,
                "http_status": st1a,
                "elapsed_sec": dt1a,
                "budget_sec": max_photo_sec,
                "failures": f1a,
                "detail": f"status={nudge1a.get('status')}, retake_hints={len(retake_hints1a)}, unsafe_advice={len(unsafe1a)}",
            }
        )

        # ==================================================================
        # GATE 1, STEP 1b: Retake superseding bad photo_id with sharp cabinet
        # ==================================================================
        st1b, r1b, dt1b, err1b = _http_post_json(
            f"{base}/api/upload-photo",
            {
                "session_id": sid,
                "upload_id": f"{sid}_g1_retake",
                "supersedes_photo_id": bad_photo_id,
                "data_url": _jpeg_data_url(sharp_bytes),
                "object_label": "meter_cabinet",
                "check_stage": "mid_visit",
                "include_transcript_context": False,
            },
            timeout=http_timeout,
            headers=visit_headers,
        )
        f1b: List[str] = []
        nudge1b = r1b.get("nudge") or {}
        res1b = r1b.get("result") or {}
        photos1b = list(r1b.get("photos") or [])
        vm1b = r1b.get("visit_meta") or {}
        sup_count1b = vm1b.get("superseded_photo_count")
        retake_photo_id = r1b.get("photo_id")
        retake_file = r1b.get("file")

        if st1b != 200:
            f1b.append(f"HTTP {st1b}" + (f" ({err1b})" if err1b else ""))
        if not r1b.get("committed"):
            f1b.append(f"Retake not committed (reason={r1b.get('commit_reason')})")
        if dt1b > max_photo_sec:
            f1b.append(f"Latency {dt1b:.3f}s exceeded max_photo_sec {max_photo_sec:.3f}s")
        retake_hints1b = [
            h
            for h in (res1b.get("on_site_hints") or [])
            if h.get("type") == "retake_photo"
            and (
                (retake_file and retake_file in str(h.get("hint_key") or ""))
                or any(ev.get("file") == retake_file for ev in (h.get("evidence_refs") or []))
            )
        ]
        if nudge1b.get("status") not in ("ok", "specialist_review"):
            f1b.append(
                f"Expected retake status 'ok' or 'specialist_review' (accepted non-retake), got '{nudge1b.get('status')}'"
            )
        if retake_hints1b:
            f1b.append(f"Sharp cabinet retake unexpectedly triggered {len(retake_hints1b)} retake_photo hint(s)")
        if not bad_photo_id or r1b.get("supersedes_photo_id") != bad_photo_id:
            f1b.append(f"Expected supersedes_photo_id={bad_photo_id}, got {r1b.get('supersedes_photo_id')}")
        if sup_count1b != 1:
            f1b.append(f"Expected superseded_photo_count == 1, got {sup_count1b}")
        if len(photos1b) != 1:
            f1b.append(f"Expected active photos == 1, got {len(photos1b)}")
        if bad_file and bad_file in photos1b:
            f1b.append(f"Superseded blurry file {bad_file} still active")
        if retake_file and retake_file not in photos1b:
            f1b.append(f"Retake file {retake_file} missing from active photos")

        steps.append(
            {
                "gate": "Gate 1",
                "step": "1b_retake_supersedes_sharp_cabinet",
                "passed": not f1b,
                "http_status": st1b,
                "elapsed_sec": dt1b,
                "budget_sec": max_photo_sec,
                "failures": f1b,
                "detail": f"status={nudge1b.get('status')}, superseded={sup_count1b}, active={len(photos1b)}",
            }
        )

        # ==================================================================
        # GATE 1, STEP 1c: POST /api/analyze (departure) + GET /api/session evidence
        # ==================================================================
        st1c, r1c, dt1c, err1c = _http_post_json(
            f"{base}/api/analyze",
            {
                "session_id": sid,
                "mode": "gemini",
                "check_stage": "departure",
            },
            timeout=http_timeout,
            headers=visit_headers,
        )
        st1c_sess, r1c_sess, dt1c_sess, err1c_sess = _http_get_json(
            f"{base}/api/session?id={urllib.parse.quote(sid)}",
            timeout=http_timeout,
            headers=visit_headers,
        )
        f1c: List[str] = []
        res1c = r1c.get("result") or {}
        hints1c = list(res1c.get("on_site_hints") or [])
        flags1c = list(res1c.get("flags") or [])

        if st1c != 200:
            f1c.append(f"POST /api/analyze HTTP {st1c}" + (f" ({err1c})" if err1c else ""))
        if not r1c.get("committed"):
            f1c.append(f"POST /api/analyze not committed (reason={r1c.get('commit_reason')})")
        if dt1c > max_check_sec:
            f1c.append(f"Analyze latency {dt1c:.3f}s exceeded max_check_sec {max_check_sec:.3f}s")

        repeated_hints = [
            h
            for h in hints1c
            if (bad_file and bad_file in json.dumps(h, ensure_ascii=False))
            or (h.get("hint_key") in bad_hint_keys)
        ]
        if repeated_hints:
            f1c.append(f"Settled retake hint repeated on analyze ({len(repeated_hints)} hit(s))")

        repeated_flags = [
            fl
            for fl in flags1c
            if bad_file and bad_file in json.dumps(fl, ensure_ascii=False)
        ]
        if repeated_flags:
            f1c.append(f"Superseded blurry file reappeared in flags ({len(repeated_flags)} hit(s))")

        res_sess = r1c_sess.get("result") or {}
        sess_photos = list(r1c_sess.get("photos") or [])
        sess_vm = r1c_sess.get("visit_meta") or {}
        sess_active_pids = {
            rec.get("photo_id") for rec in (sess_vm.get("active_photos") or []) if isinstance(rec, dict)
        }
        meter_slot_id = KNOWN_SLOT_IDS["meter_cabinet"]
        meter_slot_files = list((res_sess.get("image_slots") or {}).get(meter_slot_id) or [])
        known_items = dict(res_sess.get("items") or {})
        item_photo_refs = {
            ev.get("file")
            for ans in known_items.values()
            if isinstance(ans, dict)
            for ev in (ans.get("evidence") or [])
            if isinstance(ev, dict) and ev.get("type") == "photo"
        }

        if st1c_sess != 200:
            f1c.append(f"GET /api/session HTTP {st1c_sess}" + (f" ({err1c_sess})" if err1c_sess else ""))
        if retake_file and retake_file not in sess_photos:
            f1c.append(f"Retake file {retake_file} missing from GET /api/session active photos")
        if retake_photo_id and retake_photo_id not in sess_active_pids:
            f1c.append(f"Retake photo_id {retake_photo_id} missing from GET /api/session visit_meta.active_photos")
        if bad_file and bad_file in sess_photos:
            f1c.append(f"Superseded blurry file {bad_file} present in GET /api/session active photos")
        retake_in_evidence = bool(
            retake_file and (retake_file in meter_slot_files or retake_file in item_photo_refs)
        )
        if not retake_in_evidence:
            f1c.append(f"Retake file {retake_file} missing from GET /api/session checklist evidence/slots")
        if bad_file and (bad_file in meter_slot_files or bad_file in item_photo_refs):
            f1c.append(f"Superseded blurry file {bad_file} cited in GET /api/session checklist evidence/slots")

        steps.append(
            {
                "gate": "Gate 1",
                "step": "1c_departure_analyze_and_evidence",
                "passed": not f1c,
                "http_status": st1c if st1c != 200 else st1c_sess,
                "elapsed_sec": dt1c,
                "budget_sec": max_check_sec,
                "failures": f1c,
                "detail": f"repeated_hints={len(repeated_hints)}, retake_in_evidence={retake_in_evidence}, session_sec={dt1c_sess:.3f}s",
            }
        )

        # ==================================================================
        # GATE 2, STEP 2a: Off-topic synthetic red mug -> cannot_tell/other, 0 boxes, 0 domain claims, never "ok"
        # ==================================================================
        st2a, r2a, dt2a, err2a = _http_post_json(
            f"{base}/api/upload-photo",
            {
                "session_id": sid,
                "upload_id": f"{sid}_g2_offtopic_mug",
                "data_url": _jpeg_data_url(mug_bytes),
                "object_label": "off_topic_mug",
                "check_stage": "mid_visit",
                "include_transcript_context": False,
            },
            timeout=http_timeout,
            headers=visit_headers,
        )
        f2a: List[str] = []
        nudge2a = r2a.get("nudge") or {}
        res2a = r2a.get("result") or {}
        receipt2a = str(r2a.get("receipt") or "")
        mug_file = r2a.get("file")
        pt2a = _find_triage_for_file(res2a, mug_file)
        boxes2a = _extract_photo_boxes(r2a)

        if st2a != 200:
            f2a.append(f"HTTP {st2a}" + (f" ({err2a})" if err2a else ""))
        if not r2a.get("committed"):
            f2a.append(f"Off-topic upload not committed (reason={r2a.get('commit_reason')})")
        if dt2a > max_photo_sec:
            f2a.append(f"Latency {dt2a:.3f}s exceeded max_photo_sec {max_photo_sec:.3f}s")
        if nudge2a.get("status") == "ok" or pt2a.get("quality") == "good":
            f2a.append(f"Off-topic mug falsely marked ok/good (status={nudge2a.get('status')}, quality={pt2a.get('quality')})")
        if nudge2a.get("status") not in ("cannot_tell", "not_checked"):
            f2a.append(f"Expected status cannot_tell/not_checked, got '{nudge2a.get('status')}'")
        if nudge2a.get("category") != "other" or pt2a.get("category") != "other":
            f2a.append(f"Expected category 'other', got nudge={nudge2a.get('category')}, triage={pt2a.get('category')}")
        if len(boxes2a) != 0:
            f2a.append(f"Expected 0 bounding boxes on off-topic mug, got {len(boxes2a)}")

        domain_claim_hits: List[str] = []
        if POSITIVE_DOMAIN_CLAIM_RE.search(receipt2a):
            domain_claim_hits.append(f"receipt_claim:{receipt2a[:80]}")
        if nudge2a.get("hazards") or pt2a.get("hazards"):
            domain_claim_hits.append("hazards_present")
        if nudge2a.get("replacement_likely") not in ("cannot_tell", None):
            domain_claim_hits.append(f"replacement_likely={nudge2a.get('replacement_likely')}")
        if any(
            nudge2a.get(k) is not None
            for k in ("tile_type", "manufacture_year", "manufacturer", "heater_model", "heater_fuel")
        ):
            domain_claim_hits.append("structured_attributes_present")
        if mug_file:
            mapped_slot = (res2a.get("photo_to_slot") or {}).get(mug_file)
            if mapped_slot and str(mapped_slot).strip().lower() != "none":
                domain_claim_hits.append(f"mapped_slot={mapped_slot}")
            slot_hits = [k for k, fl in (res2a.get("image_slots") or {}).items() if mug_file in (fl or [])]
            if slot_hits:
                domain_claim_hits.append(f"image_slots={slot_hits}")
            item_hits = [
                iid
                for iid, ans in (res2a.get("items") or {}).items()
                if any(ev.get("file") == mug_file for ev in (ans.get("evidence") or []))
            ]
            if item_hits:
                domain_claim_hits.append(f"item_evidence={item_hits}")
        if domain_claim_hits:
            f2a.append(f"Off-topic mug emitted domain claims: {', '.join(domain_claim_hits)}")

        steps.append(
            {
                "gate": "Gate 2",
                "step": "2a_offtopic_red_mug_control",
                "passed": not f2a,
                "http_status": st2a,
                "elapsed_sec": dt2a,
                "budget_sec": max_photo_sec,
                "failures": f2a,
                "detail": f"status={nudge2a.get('status')}, cat={nudge2a.get('category')}, boxes={len(boxes2a)}, claims={len(domain_claim_hits)}",
            }
        )

        # ==================================================================
        # GATE 2, STEP 2b: Planner override (POST /api/refine) -> re-run POST /api/analyze
        # ==================================================================
        override_item_id = KNOWN_ITEM_IDS["tile_type"]
        override_value = "Frankfurt pan tile"
        if known_items and override_item_id not in known_items:
            override_item_id = next(iter(known_items.keys()))
            override_value = "Planner verified value"

        st2b_ref, r2b_ref, dt2b_ref, err2b_ref = _http_post_json(
            f"{base}/api/refine",
            {
                "session_id": sid,
                "overrides": {
                    override_item_id: {
                        "status": "filled",
                        "value": override_value,
                        "note": "Pre-filming gate planner override",
                    }
                },
                "check_stage": "departure",
            },
            timeout=http_timeout,
            headers=visit_headers,
        )
        st2b_an, r2b_an, dt2b_an, err2b_an = _http_post_json(
            f"{base}/api/analyze",
            {
                "session_id": sid,
                "mode": "gemini",
                "check_stage": "departure",
            },
            timeout=http_timeout,
            headers=visit_headers,
        )
        dt2b_total = round(dt2b_ref + dt2b_an, 3)
        f2b: List[str] = []

        if st2b_ref != 200:
            f2b.append(f"POST /api/refine HTTP {st2b_ref}" + (f" ({err2b_ref})" if err2b_ref else ""))
        if not r2b_ref.get("committed"):
            f2b.append(f"POST /api/refine not committed (reason={r2b_ref.get('commit_reason')})")
        item_ref = ((r2b_ref.get("result") or {}).get("items") or {}).get(override_item_id) or {}
        if item_ref.get("status") != "filled" or item_ref.get("value") != override_value:
            f2b.append(
                f"Override missing after /api/refine (status={item_ref.get('status')}, value={item_ref.get('value')})"
            )

        if st2b_an != 200:
            f2b.append(f"POST /api/analyze HTTP {st2b_an}" + (f" ({err2b_an})" if err2b_an else ""))
        if not r2b_an.get("committed"):
            f2b.append(f"POST /api/analyze not committed (reason={r2b_an.get('commit_reason')})")
        if dt2b_an > max_check_sec:
            f2b.append(f"Re-analyze latency {dt2b_an:.3f}s exceeded max_check_sec {max_check_sec:.3f}s")
        item_an = ((r2b_an.get("result") or {}).get("items") or {}).get(override_item_id) or {}
        survived = item_an.get("status") == "filled" and item_an.get("value") == override_value
        if not survived:
            f2b.append(
                f"Override did not survive /api/analyze (status={item_an.get('status')}, value={item_an.get('value')})"
            )
        ov_count = int((r2b_an.get("visit_meta") or {}).get("override_count") or 0)
        if ov_count < 1:
            f2b.append(f"Expected override_count >= 1, got {ov_count}")

        steps.append(
            {
                "gate": "Gate 2",
                "step": "2b_planner_override_persistence",
                "passed": not f2b,
                "http_status": st2b_ref if st2b_ref != 200 else st2b_an,
                "elapsed_sec": dt2b_an,
                "budget_sec": max_check_sec,
                "failures": f2b,
                "detail": f"survived={survived}, overrides={ov_count}, refine+analyze={dt2b_total:.3f}s",
            }
        )

        # ==================================================================
        # GATE 2, STEP 2c: GET /api/partners + POST /api/conformance-audit (conformant == True)
        # ==================================================================
        st2c_p, r2c_p, dt2c_p, err2c_p = _http_get_json(f"{base}/api/partners", timeout=http_timeout)
        st2c_a, r2c_a, dt2c_a, err2c_a = _http_post_json(
            f"{base}/api/conformance-audit",
            {"session_id": sid},
            timeout=http_timeout,
            headers=visit_headers,
        )
        dt2c_total = round(dt2c_p + dt2c_a, 3)
        f2c: List[str] = []

        partners_obj = r2c_p.get("partners") if isinstance(r2c_p, dict) else None
        if st2c_p != 200:
            f2c.append(f"GET /api/partners HTTP {st2c_p}" + (f" ({err2c_p})" if err2c_p else ""))
        if not isinstance(partners_obj, dict) or not partners_obj:
            f2c.append("GET /api/partners missing non-empty 'partners' dict")

        audit_obj = r2c_a.get("audit") if isinstance(r2c_a, dict) else None
        conformant = bool(isinstance(audit_obj, dict) and audit_obj.get("conformant") is True)
        if st2c_a != 200:
            f2c.append(f"POST /api/conformance-audit HTTP {st2c_a}" + (f" ({err2c_a})" if err2c_a else ""))
        if not conformant:
            errs = (audit_obj or {}).get("errors") if isinstance(audit_obj, dict) else None
            f2c.append(f"Conformance audit failed (conformant={conformant}, errors={errs})")

        steps.append(
            {
                "gate": "Gate 2",
                "step": "2c_partners_and_conformance_audit",
                "passed": not f2c,
                "http_status": st2c_p if st2c_p != 200 else st2c_a,
                "elapsed_sec": dt2c_total,
                "budget_sec": max_check_sec,
                "failures": f2c,
                "detail": f"partners={len(partners_obj) if isinstance(partners_obj, dict) else 0}, conformant={conformant}",
            }
        )
    finally:
        cleanup_info["attempted"] = True
        st_rst, r_rst, _dt_rst, err_rst = _http_post_json(
            f"{base}/api/reset-session",
            {"session_id": sid},
            timeout=min(http_timeout, 15.0),
            headers=visit_headers,
        )
        cleanup_info["http_status"] = st_rst
        cleanup_info["cleared"] = bool(r_rst.get("cleared")) if isinstance(r_rst, dict) else False
        cleanup_info["error"] = err_rst

    wall_sec = round(time.monotonic() - wall_t0, 3)
    failing_steps = [
        {
            "gate": s["gate"],
            "step": s["step"],
            "elapsed_sec": s["elapsed_sec"],
            "budget_sec": s["budget_sec"],
            "failures": list(s["failures"]),
        }
        for s in steps
        if not s["passed"]
    ]
    all_passed = len(failing_steps) == 0 and len(steps) == 6
    verdict = "GO FOR FILMING" if all_passed else "NO-GO FOR FILMING"
    exit_code = 0 if all_passed else 2

    return {
        "verdict": verdict,
        "exit_code": exit_code,
        "passed": all_passed,
        "recorded_at_utc": started_utc,
        "base_url": base,
        "session_id": sid,
        "budgets": {
            "max_photo_sec": max_photo_sec,
            "max_check_sec": max_check_sec,
        },
        "wall_clock_sec": wall_sec,
        "steps_total": len(steps),
        "steps_passed": sum(1 for s in steps if s["passed"]),
        "steps_failed": len(failing_steps),
        "steps": steps,
        "failing_steps": failing_steps,
        "cleanup": cleanup_info,
    }


def format_gate_table(report: Dict[str, Any]) -> str:
    """Render a crisp ASCII terminal table and final GO/NO-GO verdict."""
    lines: List[str] = []
    lines.append(
        f"Pre-Filming Gate Runner | base_url={report['base_url']} | session={report['session_id']} "
        f"| budgets: photo<={report['budgets']['max_photo_sec']:.1f}s, check<={report['budgets']['max_check_sec']:.1f}s"
    )
    header = f"{'Gate':<8} | {'Step':<36} | {'Status':<6} | {'Time':>7} | {'Budget':>7} | Detail"
    sep = "-" * len(header) + "-" * 30
    lines.append(sep)
    lines.append(header)
    lines.append(sep)
    for s in report["steps"]:
        status_str = "PASS" if s["passed"] else "FAIL"
        lines.append(
            f"{s['gate']:<8} | {s['step']:<36} | {status_str:<6} | "
            f"{s['elapsed_sec']:>6.3f}s | {s['budget_sec']:>6.1f}s | {s['detail']}"
        )
    lines.append(sep)
    lines.append(
        f"Summary: {report['steps_passed']}/{report['steps_total']} passed "
        f"| wall={report['wall_clock_sec']:.3f}s | cleanup_cleared={report['cleanup']['cleared']}"
    )
    if report["failing_steps"]:
        lines.append("Failing steps:")
        for fs in report["failing_steps"]:
            reasons = "; ".join(fs["failures"])
            lines.append(
                f"  - [{fs['gate']}] {fs['step']} ({fs['elapsed_sec']:.3f}s, budget {fs['budget_sec']:.1f}s): {reasons}"
            )
    lines.append(f"VERDICT: {report['verdict']}")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Pre-Filming GO/NO-GO Gate Runner (2 gate tests with strict latency budgets)."
    )
    parser.add_argument("--base-url", default=None, help="Target backend HTTP base URL (e.g. http://127.0.0.1:8765)")
    parser.add_argument("--local-mock", action="store_true", help="Run against an ephemeral local server with offline Vision mock")
    parser.add_argument("--max-photo-sec", type=float, default=12.0, help="Max allowed seconds per photo upload (default: 12.0)")
    parser.add_argument("--max-check-sec", type=float, default=10.0, help="Max allowed seconds for /api/analyze check (default: 10.0)")
    parser.add_argument("--session-id", default=None, help="Optional isolated session_id (must never be 'live_hud')")
    parser.add_argument("--timeout", type=float, default=None, help="Optional HTTP socket timeout in seconds")
    parser.add_argument("--out", default=None, help="Optional path to write JSON gate report")
    parser.add_argument("--mock-photo-delay-sec", type=float, default=0.0, help="Artificial photo delay in --local-mock mode")
    parser.add_argument("--mock-check-delay-sec", type=float, default=0.0, help="Artificial check delay in --local-mock mode")
    args = parser.parse_args(argv)

    if not args.local_mock and not args.base_url:
        parser.error("Provide --base-url <url> or --local-mock.")

    if args.local_mock:
        with LocalMockServer(
            photo_delay_sec=args.mock_photo_delay_sec,
            check_delay_sec=args.mock_check_delay_sec,
        ) as srv:
            report = run_prefilm_gate(
                srv.base_url,
                max_photo_sec=args.max_photo_sec,
                max_check_sec=args.max_check_sec,
                session_id=args.session_id,
                timeout=args.timeout,
            )
    else:
        report = run_prefilm_gate(
            args.base_url,
            max_photo_sec=args.max_photo_sec,
            max_check_sec=args.max_check_sec,
            session_id=args.session_id,
            timeout=args.timeout,
        )

    print(format_gate_table(report))

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    return int(report["exit_code"])


if __name__ == "__main__":
    sys.exit(main())
