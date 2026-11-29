"""Earned, monotonic confidence scoring for SiteGate photo verdicts and filled checklist answers.

Never asks a model "how sure are you". Every score in [0.0, 1.0] is computed
deterministically using multiplicative retention factors from objective signals:
  1. Model detail_visibility and quality_issues
  2. Category / slot routing ambiguity and bounding-box grounding
  3. Capture-medium and sharp service-paper-vs-nameplate gates
  4. Client pixel pre-check warnings (client_quality) and local aspect_256 pixel QA
  5. Optional fast parallel second-opinion audit (category/usability/orientation/framing agreement)
  6. Optional token log-probabilities when supported by the model endpoint
     (verified on gemini-4-hydrogen: HTTP 400 'Logprobs is not enabled for this model')

Strict invariants (verified offline in reonic/tests/test_confidence.py):
  - Monotonicity: multiplying by retention factors in (0, 1] guarantees that adding
    any worse signal NEVER raises confidence and strictly separates severity levels.
  - Paper-vs-nameplate gate: a service paper / inspection slip NEVER gets a
    high-confidence nameplate verdict (capped <= 0.18, needs_planner_confirm=True).
  - Can't-tell / not-checked gate: 'cannot_tell' or 'not_checked' NEVER gets a
    high-confidence verdict (capped <= 0.25 / 0.0, needs_planner_confirm=True).
  - Filled checklist answers inherit the lowest earned confidence across their
    evidence sources (except explicit human planner overrides -> 1.0).
"""
from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

# Frozen on the calibration half before any held-out test run (see reonic/confidence_eval/FROZEN.md).
DEFAULT_CONFIDENCE_THRESHOLD: float = 0.75

# Calibrated aspect_256 pixel QA thresholds matching reonic/web/client_qa.js.
CLIENT_QA_THRESHOLDS: Dict[str, float] = {
    "mean_lum_min": 58.0,
    "glare_ratio_max": 0.12,
    "lap_var_min": 250.0,
}

KNOWN_SITE_CATEGORIES: Set[str] = {
    "meter_cabinet",
    "hak",
    "hak_connection_box",
    "roof",
    "roof_surface",
    "roof_tile",
    "scaffolding",
    "solar_thermal",
    "heating",
    "heating_system",
    "heating_nameplate",
    "indoor_hp_location",
    "outdoor_hp_location",
    "wall_penetration_inside",
    "wall_penetration_outside",
    "meter_180",
}

NO_SLOT_SITE_CATEGORIES: Set[str] = {
    "existing_wallbox",
    "decentralized_dhw",
}

OFF_DOMAIN_CATEGORIES: Set[str] = {
    "other",
    "not_site_photo",
    "unusable",
    "",
}

NON_HARDWARE_MEDIA: Set[str] = {
    "printed_manual_or_brochure",
    "digital_screen_recapture",
    "brochure_or_printout",
    "screen_or_tablet",
}

# Category canonicalization for agreement checks between primary check and second opinion.
_CANON_CAT_MAP: Dict[str, str] = {
    "meter_cabinet": "meter_cabinet",
    "meter_180": "meter_cabinet",
    "hak": "hak",
    "hak_connection_box": "hak",
    "roof": "roof",
    "roof_surface": "roof",
    "roof_tile": "roof_tile",
    "heating": "heating",
    "heating_system": "heating",
    "heating_nameplate": "heating_nameplate",
    "scaffolding": "scaffolding",
    "solar_thermal": "solar_thermal",
    "indoor_hp_location": "indoor_hp_location",
    "outdoor_hp_location": "outdoor_hp_location",
    "wall_penetration_inside": "wall_penetration_inside",
    "wall_penetration_outside": "wall_penetration_outside",
    "other": "other",
    "not_site_photo": "other",
    "unusable": "other",
}

# Multiplicative retention factors in (0, 1) per distinct quality_issue token.
QUALITY_ISSUE_RETENTION: Dict[str, float] = {
    "model_timeout_or_error": 0.00,
    "offline_not_checked": 0.00,
    "service_paper_not_nameplate": 0.25,
    "brochure_or_screen_not_hardware": 0.25,
    "non_in_situ_capture": 0.25,
    "off_topic_cannot_tell": 0.30,
    "unreadable_label": 0.74,
    "finger_obstruction": 0.74,
    "blur": 0.76,
    "motion_blur": 0.76,
    "out_of_focus": 0.76,
    "dark": 0.76,
    "too_dark": 0.76,
    "underexposed": 0.76,
    "too_zoomed_in": 0.76,
    "cropped": 0.76,
    "flash_glare": 0.78,
    "sun_glare": 0.78,
    "overexposed": 0.78,
    "closed_cover": 0.80,
    "obstructed": 0.80,
    "rotated": 0.78,
    "pillarbox_crop": 0.78,
    "compression": 0.78,
}
DEFAULT_QUALITY_ISSUE_RETENTION: float = 0.84

# Multiplicative retention factors per distinct client_quality / pixel QA warning.
CLIENT_WARNING_RETENTION: Dict[str, float] = {
    "too_dark": 0.78,
    "possible_blur": 0.78,
    "glare_blowout": 0.80,
}
DEFAULT_CLIENT_WARNING_RETENTION: float = 0.86

_METER_CLOSEUP_RE = re.compile(
    r"\b(?:close-?up|zoomed|1\.8\.0|meter\s+display|meter\s+dial|meter\s+reading|lcd|digits\s+only|serial\s+number\s+only)\b",
    re.IGNORECASE,
)
_ROOF_BOUNDARY_RE = re.compile(
    r"\b(?:solar\s+thermal|collector|scaffolding|facade|walkway|yard|driveway)\b",
    re.IGNORECASE,
)
_HEATING_BOUNDARY_RE = re.compile(
    r"\b(?:nameplate|typenschild|rating\s+plate|indoor\s+unit|floor\s+pad|utility\s+wall)\b",
    re.IGNORECASE,
)


def _clamp01(val: float) -> float:
    if not math.isfinite(val):
        return 0.0
    return max(0.0, min(1.0, val))


def _norm_tokens(values: Any) -> List[str]:
    if not isinstance(values, (list, tuple, set)):
        return []
    seen: Set[str] = set()
    out: List[str] = []
    for item in values:
        tok = str(item or "").strip().lower()
        if tok and tok not in seen:
            seen.add(tok)
            out.append(tok)
    return out


def _has_valid_bounding_box(boxes: Any) -> bool:
    if not isinstance(boxes, list) or not boxes:
        return False
    for b in boxes:
        if not isinstance(b, dict):
            continue
        coords = b.get("box_2d")
        if not isinstance(coords, (list, tuple)) or len(coords) != 4:
            continue
        if any(isinstance(v, bool) for v in coords):
            continue
        try:
            vals = [float(v) for v in coords]
        except (TypeError, ValueError):
            continue
        ymin, xmin, ymax, xmax = vals
        if (
            all(math.isfinite(v) and 0.0 <= v <= 1000.0 for v in vals)
            and ymax > ymin
            and xmax > xmin
            and (ymax - ymin) * (xmax - xmin) >= 100.0
        ):
            return True
    return False


def extract_client_quality_warnings(
    client_quality: Optional[Mapping[str, Any]],
    pixel_qa: Optional[Mapping[str, Any]] = None,
) -> List[str]:
    """Extract normalized client/pixel pre-check warnings from client_quality and/or pixel_qa."""
    seen: Set[str] = set()
    warnings: List[str] = []

    def _add(tok: str) -> None:
        t = tok.strip().lower()
        alias = {
            "dark": "too_dark",
            "low_sharpness": "possible_blur",
            "blur": "possible_blur",
            "glare_or_blowout": "glare_blowout",
            "glare": "glare_blowout",
        }.get(t, t)
        if alias and alias not in seen:
            seen.add(alias)
            warnings.append(alias)

    for src in (client_quality, pixel_qa):
        if not isinstance(src, Mapping):
            continue
        for key in ("warnings", "pixel_flags"):
            for w in _norm_tokens(src.get(key)):
                _add(w)
        mean_lum = src.get("mean_lum")
        if isinstance(mean_lum, (int, float)) and not isinstance(mean_lum, bool):
            if float(mean_lum) < CLIENT_QA_THRESHOLDS["mean_lum_min"]:
                _add("too_dark")
        glare_ratio = src.get("glare_ratio")
        if isinstance(glare_ratio, (int, float)) and not isinstance(glare_ratio, bool):
            if float(glare_ratio) > CLIENT_QA_THRESHOLDS["glare_ratio_max"]:
                _add("glare_blowout")
        lap_var = src.get("lap_var")
        if isinstance(lap_var, (int, float)) and not isinstance(lap_var, bool):
            if float(lap_var) < CLIENT_QA_THRESHOLDS["lap_var_min"]:
                _add("possible_blur")

    return warnings


def measure_photo_pixel_quality(photo_path: Path) -> Optional[Dict[str, Any]]:
    """Fast (~15ms) local aspect_256 pixel pre-check mirroring reonic/web/client_qa.js.

    Returns None cleanly if Pillow is unavailable or the file cannot be decoded.
    """
    try:
        from PIL import Image, ImageOps  # type: ignore

        with Image.open(photo_path) as im:
            im = ImageOps.exif_transpose(im)
            src_w, src_h = im.size
            if src_w <= 0 or src_h <= 0:
                return None
            longest = max(src_w, src_h)
            if longest > 256:
                scale = 256.0 / float(longest)
                w = max(3, int(src_w * scale + 0.5))
                h = max(3, int(src_h * scale + 0.5))
            else:
                w, h = max(3, src_w), max(3, src_h)
            rgb = im.convert("RGB").resize((w, h), Image.Resampling.BILINEAR)
            import sys

            np_mod = sys.modules.get("numpy")
            if np_mod is not None:
                arr = np_mod.asarray(rgb, dtype=np_mod.float32)
                lum = 0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]
                mean_lum = float(lum.mean())
                glare_ratio = float((lum > 245.0).mean())
                if w >= 3 and h >= 3:
                    lap = (
                        -4.0 * lum[1:-1, 1:-1]
                        + lum[1:-1, :-2]
                        + lum[1:-1, 2:]
                        + lum[:-2, 1:-1]
                        + lum[2:, 1:-1]
                    )
                    lap_var = float(lap.var())
                else:
                    lap_var = 0.0
            else:
                gray = rgb.convert("L")
                hist = gray.histogram()
                n_px = w * h
                mean_lum = sum(i * c for i, c in enumerate(hist)) / n_px
                glare_ratio = sum(hist[246:]) / n_px
                data = gray.tobytes()
                n_lap = (h - 2) * (w - 2) if (w >= 3 and h >= 3) else 0
                if n_lap > 0:
                    lap_sum = 0
                    lap_sq = 0
                    for r in range(1, h - 1):
                        ro = r * w
                        c_row = data[ro + 1 : ro + w - 1]
                        l_row = data[ro : ro + w - 2]
                        r_row = data[ro + 2 : ro + w]
                        u_row = data[ro - w + 1 : ro - 1]
                        d_row = data[ro + w + 1 : ro + 2 * w - 1]
                        for c_px, l_px, r_px, u_px, d_px in zip(c_row, l_row, r_row, u_row, d_row):
                            v = l_px + r_px + u_px + d_px - (c_px << 2)
                            lap_sum += v
                            lap_sq += v * v
                    lap_mean = lap_sum / n_lap
                    raw_var = (lap_sq / n_lap) - (lap_mean * lap_mean)
                    lap_var = raw_var if raw_var > 0.0 else 0.0
                else:
                    lap_var = 0.0

            warnings: List[str] = []
            if mean_lum < CLIENT_QA_THRESHOLDS["mean_lum_min"]:
                warnings.append("too_dark")
            if glare_ratio > CLIENT_QA_THRESHOLDS["glare_ratio_max"]:
                warnings.append("glare_blowout")
            if lap_var < CLIENT_QA_THRESHOLDS["lap_var_min"]:
                warnings.append("possible_blur")

            return {
                "mean_lum": round(mean_lum, 2),
                "glare_ratio": round(glare_ratio, 4),
                "lap_var": round(lap_var, 2),
                "width": w,
                "height": h,
                "warnings": warnings,
            }
    except Exception:
        return None


def score_photo_verdict(
    nudge: Mapping[str, Any],
    *,
    client_quality: Optional[Mapping[str, Any]] = None,
    pixel_qa: Optional[Mapping[str, Any]] = None,
    second_opinion: Optional[Mapping[str, Any]] = None,
    slot_part_id: Optional[str] = None,
    avg_logprob: Optional[float] = None,
    threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
) -> Dict[str, Any]:
    """Compute earned, strictly monotonic confidence fields for a photo verdict.

    Returns ONLY the three additive contract fields:
      - confidence: float in [0.0, 1.0]
      - confidence_basis: list[str]
      - needs_planner_confirm: bool
    """
    basis: List[str] = []
    status = str(nudge.get("status") or "").strip().lower()
    cat = str(nudge.get("category") or "").strip().lower()
    vis = str(nudge.get("detail_visibility") or "").strip().lower()
    q_issues = _norm_tokens(nudge.get("quality_issues"))
    hazards = _norm_tokens(nudge.get("hazards"))
    capture_medium = str(nudge.get("capture_medium") or "installed_physical_hardware").strip().lower()
    comp_scope = str(nudge.get("component_scope") or "whole_asset").strip().lower()
    np_doc = str(nudge.get("nameplate_document_type") or "").strip().lower()
    repl = str(nudge.get("replacement_likely") or "").strip().lower()
    receipt_lbl = str(nudge.get("receipt_label") or "")
    silent_hint = str(nudge.get("silent_hint") or "")
    text_blob = f"{receipt_lbl} {silent_hint}"

    client_warnings = extract_client_quality_warnings(client_quality, pixel_qa)

    # Hard zero: timeout, error, offline, or not_checked
    if (
        status == "not_checked"
        or bool(nudge.get("error"))
        or "model_timeout_or_error" in q_issues
        or "offline_not_checked" in q_issues
    ):
        basis.append("not_checked_or_error")
        for w in client_warnings:
            basis.append(f"client_warning:{w}")
        return {
            "confidence": 0.0,
            "confidence_basis": basis,
            "needs_planner_confirm": True,
        }

    score = 0.95
    hard_cap = 1.0

    # 1. detail_visibility (monotonic: visible > not_visible > cannot_tell > missing)
    if vis == "visible":
        basis.append("detail_visible")
    elif vis == "not_visible":
        score *= 0.76
        basis.append("detail_not_visible")
        if status == "ok":
            score *= 0.50
            hard_cap = min(hard_cap, 0.35)
            basis.append("contradiction_ok_but_not_visible")
    elif vis == "cannot_tell":
        score *= 0.35
        hard_cap = min(hard_cap, 0.25)
        basis.append("detail_cannot_tell")
    else:
        score *= 0.28
        hard_cap = min(hard_cap, 0.22)
        basis.append("detail_visibility_missing")

    # 2. Status gate (monotonic: ok >= specialist_review > retake > cannot_tell > unknown)
    if status == "ok":
        basis.append("status_ok")
    elif status == "specialist_review":
        score *= 0.96
        basis.append("status_specialist_review")
    elif status == "retake":
        score *= 0.85
        basis.append("status_retake")
    elif status in ("cannot_tell", "not_site_photo"):
        score *= 0.35
        hard_cap = min(hard_cap, 0.25)
        basis.append(f"status_{status}")
    else:
        score *= 0.25
        hard_cap = min(hard_cap, 0.20)
        basis.append("status_missing_or_unknown")

    # 3. Paper-vs-nameplate gate (service paper NEVER gets a high-confidence nameplate verdict)
    is_service_paper = (
        np_doc == "service_paper_or_sticker"
        or "service_paper_not_nameplate" in q_issues
    )
    if is_service_paper:
        score *= 0.25
        hard_cap = min(hard_cap, 0.18)
        basis.append("gate_service_paper_not_nameplate")
    elif cat == "heating_nameplate":
        if np_doc == "manufacturer_nameplate":
            basis.append("gate_manufacturer_nameplate")
        elif np_doc == "other":
            score *= 0.65
            hard_cap = min(hard_cap, 0.45)
            basis.append("nameplate_doc_type_other")
        else:
            score *= 0.82
            basis.append("nameplate_doc_type_missing")
        if status == "ok" and nudge.get("manufacture_year") is None:
            score *= 0.84
            basis.append("nameplate_year_unreadable")
        if comp_scope == "burner_unit":
            score *= 0.90
            basis.append("nameplate_burner_unit_scope")

    # 4. Capture medium gate (non-hardware brochure/screen NEVER gets high confidence)
    if (
        capture_medium in NON_HARDWARE_MEDIA
        or "brochure_or_screen_not_hardware" in q_issues
        or "non_in_situ_capture" in q_issues
    ):
        score *= 0.25
        hard_cap = min(hard_cap, 0.20)
        basis.append(f"gate_non_hardware:{capture_medium}")
    elif capture_medium == "customer_invoice_or_protocol":
        score *= 0.84
        basis.append("capture_medium_document")
    elif capture_medium in ("cannot_tell", "unclear"):
        score *= 0.72
        hard_cap = min(hard_cap, 0.40)
        basis.append("capture_medium_unclear")

    # 5. Category & slot routing ambiguity
    if cat in OFF_DOMAIN_CATEGORIES:
        score *= 0.35
        hard_cap = min(hard_cap, 0.25)
        basis.append(f"category_off_domain:{cat or 'missing'}")
    elif cat in NO_SLOT_SITE_CATEGORIES:
        score *= 0.75
        basis.append(f"category_no_checklist_slot:{cat}")
    elif cat in KNOWN_SITE_CATEGORIES:
        route_ambiguous = False
        if slot_part_id == "none":
            score *= 0.76
            route_ambiguous = True
            basis.append("slot_unmapped")
        if cat == "meter_cabinet":
            if "too_zoomed_in" in q_issues or _METER_CLOSEUP_RE.search(text_blob):
                score *= 0.82
                route_ambiguous = True
                basis.append("ambiguous_slot_meter_closeup")
            if repl == "cannot_tell":
                score *= 0.88
                basis.append("cabinet_replacement_cannot_tell")
        elif cat in ("roof", "roof_surface"):
            if "asbestos_suspected" in hazards:
                # Corrugated fibre-cement / asbestos spans roof_surface vs roof_tile and requires specialist TRGS 519 review
                score *= 0.78
                route_ambiguous = True
                basis.append("ambiguous_slot_roof_asbestos_specialist")
            elif "existing_solar_thermal" in hazards or _ROOF_BOUNDARY_RE.search(text_blob):
                score *= 0.93
                route_ambiguous = True
                basis.append("ambiguous_slot_roof_boundary")
        elif cat in ("heating", "heating_system"):
            if _HEATING_BOUNDARY_RE.search(text_blob):
                score *= 0.93
                route_ambiguous = True
                basis.append("ambiguous_slot_heating_boundary")
        if not route_ambiguous:
            basis.append("unambiguous_slot_route")
    else:
        score *= 0.35
        hard_cap = min(hard_cap, 0.28)
        basis.append(f"category_unknown:{cat}")

    # 6. Model quality_issues (strictly monotonic multiplicative retention)
    already_gated = {
        "service_paper_not_nameplate",
        "brochure_or_screen_not_hardware",
        "non_in_situ_capture",
    }
    for qi in q_issues:
        if qi in already_gated:
            continue
        ret = QUALITY_ISSUE_RETENTION.get(qi, DEFAULT_QUALITY_ISSUE_RETENTION)
        score *= ret
        basis.append(f"quality_issue:{qi}")

    # 7. Closed cover hazard (even if model omitted 'closed_cover' from quality_issues)
    if ("closed_nar_cover" in hazards or "closed_hak_cover" in hazards) and "closed_cover" not in q_issues:
        score *= QUALITY_ISSUE_RETENTION["closed_cover"]
        basis.append("hazard:closed_cover")

    # 8. Client / local pixel QA warnings (strictly monotonic multiplicative retention)
    for cw in client_warnings:
        ret = CLIENT_WARNING_RETENTION.get(cw, DEFAULT_CLIENT_WARNING_RETENTION)
        score *= ret
        basis.append(f"client_warning:{cw}")

    # 9. Bounding-box visual grounding (site categories only)
    if cat in KNOWN_SITE_CATEGORIES:
        if _has_valid_bounding_box(nudge.get("bounding_boxes")):
            basis.append("grounded_box")
        else:
            score *= 0.92
            basis.append("no_grounded_box")

    # 10. Optional independent fast second-opinion cross-check (agreement-earned confidence!)
    if isinstance(second_opinion, Mapping):
        so_err = second_opinion.get("error")
        if so_err:
            score *= 0.92
            basis.append("second_opinion_unavailable")
        else:
            so_cat = _CANON_CAT_MAP.get(str(second_opinion.get("category") or "").strip().lower(), "other")
            pri_cat = _CANON_CAT_MAP.get(cat, "other")
            so_usable = str(second_opinion.get("usable") or "").strip().lower()
            so_orient = str(second_opinion.get("orientation") or "upright").strip().lower()
            so_frame = str(second_opinion.get("framing_issue") or "none").strip().lower()

            so_disagreed = False
            if so_cat != pri_cat:
                score *= 0.72
                so_disagreed = True
                basis.append(f"second_opinion_category_disagree:{pri_cat}_vs_{so_cat}")

            pri_usable = "yes" if status in ("ok", "specialist_review") else ("retake" if status == "retake" else "cannot_tell")
            if so_usable == "cannot_tell":
                score *= 0.65
                hard_cap = min(hard_cap, 0.45)
                so_disagreed = True
                basis.append("second_opinion_cannot_tell")
            elif so_usable in ("yes", "retake") and so_usable != pri_usable:
                score *= 0.68
                so_disagreed = True
                basis.append(f"second_opinion_usable_disagree:{pri_usable}_vs_{so_usable}")

            if so_orient in ("rotated_sideways", "rotated", "sideways", "upside_down"):
                score *= 0.65
                so_disagreed = True
                basis.append("second_opinion_rotated_sideways")

            if so_frame not in ("", "none", "ok", "null"):
                score *= 0.70
                so_disagreed = True
                basis.append(f"second_opinion_framing_issue:{so_frame}")

            if not so_disagreed:
                basis.append("second_opinion_agree")

    # 11. Optional token log-probability retention (when endpoint returns avg_logprobs <= 0)
    if avg_logprob is not None and isinstance(avg_logprob, (int, float)) and math.isfinite(avg_logprob):
        lp = min(0.0, float(avg_logprob))
        lp_ret = max(0.50, min(1.0, math.exp(min(0.0, lp + 0.05) * 0.35)))
        if lp_ret < 0.999:
            score *= lp_ret
            basis.append(f"low_token_logprob:{lp:.3f}")
        else:
            basis.append("token_logprob_high")

    final_conf = round(_clamp01(min(score, hard_cap)), 4)
    needs_confirm = final_conf < float(threshold)
    if needs_confirm:
        basis.append(f"below_threshold:{threshold:.2f}")

    return {
        "confidence": final_conf,
        "confidence_basis": basis,
        "needs_planner_confirm": needs_confirm,
    }


def score_photo_triage_dict(
    pt_dict: Mapping[str, Any],
    *,
    client_quality: Optional[Mapping[str, Any]] = None,
    pixel_qa: Optional[Mapping[str, Any]] = None,
    second_opinion: Optional[Mapping[str, Any]] = None,
    threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
) -> Dict[str, Any]:
    """Score a serialized PhotoTriage dict using the exact same monotonic photo scorer."""
    quality = str(pt_dict.get("quality") or "not_checked").strip().lower()
    cat = str(pt_dict.get("category") or "other").strip().lower()
    vf = pt_dict.get("visual_facts") if isinstance(pt_dict.get("visual_facts"), Mapping) else {}
    ci = pt_dict.get("cabinet_inspection") if isinstance(pt_dict.get("cabinet_inspection"), Mapping) else {}
    q_issues = _norm_tokens(pt_dict.get("quality_issues"))
    hazards = _norm_tokens(pt_dict.get("hazards"))

    if quality == "not_checked":
        status = "cannot_tell" if "off_topic_cannot_tell" in q_issues else "not_checked"
    elif quality == "retake_required":
        status = "retake"
    elif quality == "minor_issue":
        status = "specialist_review"
    else:
        status = "ok"

    vis = str(vf.get("detail_visibility") or "").strip().lower()
    if not vis:
        if status in ("not_checked", "cannot_tell") or cat in OFF_DOMAIN_CATEGORIES:
            vis = "cannot_tell"
        elif status == "retake":
            vis = "not_visible"
        elif "closed_cover" in q_issues or "closed_nar_cover" in hazards or "closed_hak_cover" in hazards:
            vis = "not_visible"
        else:
            vis = "visible"

    synth_nudge = {
        "status": status,
        "category": cat,
        "detail_visibility": vis,
        "capture_medium": pt_dict.get("capture_medium", "installed_physical_hardware"),
        "component_scope": pt_dict.get("component_scope", "whole_asset"),
        "nameplate_document_type": vf.get("nameplate_document_type"),
        "manufacture_year": vf.get("manufacture_year"),
        "replacement_likely": ci.get("replacement_likely_for_pv_or_heat_pump", "cannot_tell"),
        "quality_issues": list(pt_dict.get("quality_issues") or []),
        "hazards": list(pt_dict.get("hazards") or []),
        "bounding_boxes": list(pt_dict.get("bounding_boxes") or []),
        "receipt_label": cat.replace("_", " "),
        "silent_hint": str(pt_dict.get("retake_instruction") or pt_dict.get("one_line_reason") or ""),
    }
    return score_photo_verdict(
        synth_nudge,
        client_quality=client_quality,
        pixel_qa=pixel_qa,
        second_opinion=second_opinion,
        slot_part_id=str(pt_dict.get("primary_slot_part_id") or "none"),
        threshold=threshold,
    )


def _transcript_quote_verified(quote: str, transcript_segments: Optional[Sequence[Mapping[str, Any]]]) -> bool:
    q = quote.strip()
    if len(q) < 4:
        return False
    if not transcript_segments:
        return True
    pat = re.compile(r"(?<!\w)" + re.escape(q) + r"(?!\w)", flags=re.IGNORECASE)
    return any(pat.search(str(seg.get("text") or "")) for seg in transcript_segments)


def _score_evidence_source(
    ev: Mapping[str, Any],
    *,
    photo_confidences: Mapping[str, float],
    transcript_segments: Optional[Sequence[Mapping[str, Any]]] = None,
) -> Tuple[float, str]:
    """Return (confidence, source_tag) for a single evidence item."""
    etype = str(ev.get("type") or "").strip().lower()
    if not etype:
        if ev.get("file"):
            etype = "photo"
        elif ev.get("quote"):
            etype = "transcript"
        elif ev.get("note"):
            etype = "user_edit"

    explicit_raw = ev.get("confidence")
    explicit_conf: Optional[float] = None
    if isinstance(explicit_raw, (int, float)) and not isinstance(explicit_raw, bool) and math.isfinite(float(explicit_raw)):
        explicit_conf = _clamp01(float(explicit_raw))

    if etype == "user_edit":
        return 1.0, "user_edit"

    if etype == "photo":
        fname = str(ev.get("file") or "").strip()
        if fname and fname in photo_confidences:
            p_conf = _clamp01(float(photo_confidences[fname]))
            if explicit_conf is not None:
                p_conf = min(p_conf, explicit_conf)
            return p_conf, f"photo:{fname}"
        if explicit_conf is not None:
            return explicit_conf, f"photo:{fname or 'unknown'}"
        return 0.0, f"ungrounded_photo:{fname or 'missing'}"

    if etype in ("transcript", "voice_note"):
        quote = str(ev.get("quote") or "").strip()
        if len(quote) < 8:
            base = 0.35
            tag = f"{etype}:short_or_missing_quote"
        elif transcript_segments is not None and not _transcript_quote_verified(quote, transcript_segments):
            base = 0.15
            tag = f"{etype}:unverified_quote"
        else:
            is_timed = ev.get("timeSeconds") is not None
            speaker = str(ev.get("speaker") or "").strip().lower()
            unattributed = (not speaker) or ("unattributed" in speaker) or ("unknown" in speaker)
            if etype == "voice_note" or not is_timed or unattributed:
                base = 0.72
                tag = f"{etype}:untimed_or_unattributed_quote"
            else:
                base = 0.85
                tag = f"{etype}:verified_quote"
        if explicit_conf is not None:
            base = min(base, explicit_conf)
        return _clamp01(base), tag

    if etype == "rule":
        has_ref = bool(ev.get("rule") or ev.get("url") or ev.get("quote") or ev.get("note"))
        base = 0.90 if has_ref else 0.45
        if explicit_conf is not None:
            base = min(base, explicit_conf)
        return _clamp01(base), "rule"

    if etype in ("checklist_item", "required_slot"):
        base = 0.75
        if explicit_conf is not None:
            base = min(base, explicit_conf)
        return _clamp01(base), etype

    return (explicit_conf if explicit_conf is not None else 0.20), f"unknown_source:{etype or 'empty'}"


def score_filled_answer(
    answer: Mapping[str, Any],
    *,
    photo_confidences: Mapping[str, float],
    transcript_segments: Optional[Sequence[Mapping[str, Any]]] = None,
    threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
) -> Dict[str, Any]:
    """Give a checklist answer the confidence of its evidence (lowest of its sources).

    Marks needs_planner_confirm=True when confidence < threshold (or status is conflict/needs_human).
    Explicit planner overrides (user_edit evidence with filled status) confirm the answer (1.0).
    """
    status = str(answer.get("status") or "unknown").strip().lower()
    if status == "signature_human_only":
        return {
            "confidence": 1.0,
            "confidence_basis": ["signature_human_only"],
            "needs_planner_confirm": False,
        }
    if status in ("unknown", "hidden_not_applicable", "missing"):
        range_confirm_reason = str(answer.get("range_confirm_reason") or "").strip()
        if status == "unknown" and (range_confirm_reason or answer.get("needs_planner_confirm") is True):
            return {
                "confidence": 0.0,
                "confidence_basis": [f"status:{status}", range_confirm_reason or "planner_confirm_required"],
                "needs_planner_confirm": True,
            }
        return {
            "confidence": 0.0,
            "confidence_basis": [f"status:{status}"],
            "needs_planner_confirm": False,
        }

    evidence = [e for e in (answer.get("evidence") or []) if isinstance(e, Mapping)]
    if not evidence:
        return {
            "confidence": 0.0,
            "confidence_basis": ["no_evidence", f"below_threshold:{threshold:.2f}"],
            "needs_planner_confirm": True,
        }

    if status == "filled" and any(str(e.get("type") or "").strip().lower() == "user_edit" for e in evidence):
        return {
            "confidence": 1.0,
            "confidence_basis": ["planner_override"],
            "needs_planner_confirm": False,
        }

    scored_sources: List[Tuple[float, str]] = [
        _score_evidence_source(
            ev,
            photo_confidences=photo_confidences,
            transcript_segments=transcript_segments,
        )
        for ev in evidence
    ]
    min_conf, weakest_tag = min(scored_sources, key=lambda pair: pair[0])
    basis = [f"min_evidence_source:{weakest_tag}"]
    if len(scored_sources) > 1:
        basis.append(f"evidence_source_count:{len(scored_sources)}")

    range_confirm_reason = str(answer.get("range_confirm_reason") or "").strip()
    if status == "conflict":
        min_conf = min(min_conf, 0.40)
        basis.append("status_conflict")
    elif status == "needs_human":
        min_conf = min(min_conf, 0.45)
        basis.append("status_needs_human")
    if range_confirm_reason == "range_boundary":
        min_conf = min(min_conf, min_conf * 0.82)
        basis.append("range_boundary")
    elif range_confirm_reason:
        basis.append(range_confirm_reason)

    final_conf = round(_clamp01(min_conf), 4)
    forced_confirm = bool(range_confirm_reason) or (
        answer.get("needs_planner_confirm") is True and "confidence_basis" not in answer
    )
    needs_confirm = (final_conf < float(threshold)) or status in ("conflict", "needs_human") or forced_confirm
    if final_conf < float(threshold):
        basis.append(f"below_threshold:{threshold:.2f}")
    if forced_confirm and not range_confirm_reason:
        basis.append("planner_confirm_required")

    return {
        "confidence": final_conf,
        "confidence_basis": basis,
        "needs_planner_confirm": needs_confirm,
    }


def attach_visit_confidence(
    result: Dict[str, Any],
    *,
    photo_confidence_overrides: Optional[Mapping[str, Mapping[str, Any]]] = None,
    client_quality_by_file: Optional[Mapping[str, Mapping[str, Any]]] = None,
    transcript_segments: Optional[Sequence[Mapping[str, Any]]] = None,
    threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
) -> Dict[str, Any]:
    """Attach additive confidence, confidence_basis, and needs_planner_confirm to a visit result in-place."""
    overrides = photo_confidence_overrides or {}
    cq_map = client_quality_by_file or {}
    photo_conf_by_file: Dict[str, float] = {}

    for pt in result.get("photo_triage") or []:
        if not isinstance(pt, dict):
            continue
        fname = str(pt.get("file") or "")
        ov = overrides.get(fname)
        if ov is not None and "confidence" in ov:
            c_val = round(_clamp01(float(ov["confidence"])), 4)
            scored = {
                "confidence": c_val,
                "confidence_basis": list(ov.get("confidence_basis") or []),
                "needs_planner_confirm": bool(ov.get("needs_planner_confirm", c_val < threshold)),
            }
        else:
            scored = score_photo_triage_dict(
                pt,
                client_quality=cq_map.get(fname),
                threshold=threshold,
            )
        pt["confidence"] = scored["confidence"]
        pt["confidence_basis"] = scored["confidence_basis"]
        pt["needs_planner_confirm"] = scored["needs_planner_confirm"]
        if fname:
            photo_conf_by_file[fname] = scored["confidence"]

    items = result.get("items")
    if isinstance(items, dict):
        for ans in items.values():
            if not isinstance(ans, dict):
                continue
            scored_ans = score_filled_answer(
                ans,
                photo_confidences=photo_conf_by_file,
                transcript_segments=transcript_segments,
                threshold=threshold,
            )
            ans["confidence"] = scored_ans["confidence"]
            ans["confidence_basis"] = scored_ans["confidence_basis"]
            ans["needs_planner_confirm"] = scored_ans["needs_planner_confirm"]

    return result
