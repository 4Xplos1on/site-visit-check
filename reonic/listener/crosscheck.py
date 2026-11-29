"""Deterministic photo-vs-transcript cross-check engine for SiteGate's listener library.

Ported from `reonic-ar/listener/crosscheck.py` with SiteGate's product & safety rules enforced:
- Every discrepancy has `speak_aloud: False` and non-accusatory "confirm privately" phrasing.
- Zero currency figures anywhere in outputs or metadata.
- Salesperson's own catches in Reonic's transcripts (T3 6 m estimate vs 3.60 m measured;
  T1 tank and ceiling height) are NEVER labelled "Real Contradiction"; they carry explicit
  attribution ("caught by the salesperson in transcript N" or marked constructed).
- Oil, coal, and night-storage heaters NEVER receive an age flag (KfW 458 speed bonus applies
  at any age; only gas and biomass have the 20-year threshold).
- "Can't tell" stays "can't tell" (lower meter-cabinet cover closed, sealed, cropped, or retake
  deterministically coerces replacement_likely="no" -> "cannot_tell").
- Never tells anyone to open or look behind a sealed/closed electrical cover.
- Measurement-only discrepancies carry NO synthetic `photo_evidence.photo_id` so SiteGate's
  `VisitSession.apply_listener_proposals` never rejects them as inactive photos.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from .claims import strip_currency_figures

CURRENT_YEAR = 2026
SUBSIDY_AGE_THRESHOLD_YEARS = 20
HEATER_AGE_GAP_THRESHOLD_YEARS = 5
# No default standard buffer tank height: missing tank height stays None unless supplied via product_sheet_tank_height_m.
DISTANCE_GAP_MIN_METRES = 0.75
# Rated heat output mismatch tolerance: flag only when |said - seen| exceeds BOTH 1.0 kW and 10% of max(said, seen).
# Keeps nominal rounding quiet (e.g. 18 vs 18.5 kW -> 0.5 kW / 2.7% stays quiet; 18 vs 24 kW -> 6 kW / 25% fires).
HEATER_POWER_ABS_TOLERANCE_KW = 1.0
HEATER_POWER_REL_TOLERANCE = 0.10
_NAMEPLATE_KW_RE = re.compile(r"(?<![a-z0-9])(\d+(?:[.,]\d+)?)\s*(?:kw|kilowatts?)(?![a-z])", re.IGNORECASE)

# Forbidden accusatory phrases — deterministic guardrail replaces them.
_ACCUSATORY_RE = re.compile(
    r"\b(?:lied|lying|liar|dishonest|false\s+claim|wrongly\s+claimed|falsely|"
    r"caught\s+(?:him|her|them|the\s+homeowner)|untrue|deceptive|misled|accuse)\b",
    re.IGNORECASE,
)

# Forbidden "Real Contradiction" label guardrail.
_REAL_CONTRADICTION_RE = re.compile(r"\breal\s+contradiction\b", re.IGNORECASE)

# Forbidden instruction to open or look behind a closed or sealed electrical cover or flap.
_UNSAFE_OPEN_COVER_RE = re.compile(
    r"(?<!\bnot\s)(?<!\bnever\s)\b(?:open|remove|lift|unseal|take\s+off|look\s+behind)\s+"
    r"(?:the\s+)?(?:sealed\s+|closed\s+|lower\s+|front\s+|nar\s+|hak\s+){0,3}"
    r"(?:cover|flap|panel|compartment|lid|seal|enclosure)\b",
    re.IGNORECASE,
)

# Cues indicating the lower section (NAR / lower cover) of a meter cabinet is not visible.
_LOWER_NOT_VISIBLE_RE = re.compile(
    r"(?:sealed\s+lower\s+cover|closed\s+lower\s+(?:cover|door|panel|compartment)|"
    r"lower\s+(?:cover|part|section|door|panel|compartment|area)\s+(?:is\s+)?(?:closed|sealed|cropped|obscured|blocked|hidden|not\s+visible|cut\s+off|out\s+of\s+frame)|"
    r"lower\s+part\s+not\s+visible|cannot\s+see\s+lower|too\s+far\s+away|meter[- ]only\s+close[- ]?up|leave\s+the\s+lower\s+cover\s+closed)",
    re.IGNORECASE,
)

_SCENE_ALIASES = {
    "meter_cabinet": "meter_cabinet",
    "meter-cabinet": "meter_cabinet",
    "zaehlerschrank": "meter_cabinet",
    "heater_nameplate": "heater_nameplate",
    "heater-nameplate": "heater_nameplate",
    "heater": "heater_nameplate",
    "heating_system": "heater_nameplate",
    "boiler_nameplate": "heater_nameplate",
    "boiler": "heater_nameplate",
    "heating_room": "heating_room",
    "heating-room": "heating_room",
    "heat_pump_spot": "heating_room",
    "boiler_room": "heating_room",
    "outdoor_unit_spot": "outdoor_unit_spot",
    "outdoor-unit-spot": "outdoor_unit_spot",
    "heat_pump_outdoor": "outdoor_unit_spot",
    "outdoor_unit": "outdoor_unit_spot",
    "on_site_measurement": "on_site_measurement",
    "battery_spot": "battery_spot",
    "battery-spot": "battery_spot",
    "battery_storage": "battery_spot",
    "storage_space": "battery_spot",
    "house_connection_box": "house_connection_box",
    "house-connection-box": "house_connection_box",
    "hak": "house_connection_box",
    "roof": "roof",
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _scrub_unsafe_cover_text(text: str) -> str:
    if not text:
        return ""
    return _UNSAFE_OPEN_COVER_RE.sub(
        "leave the closed cover untouched (often utility-sealed / verplombt) and flag for a licensed electrician",
        text,
    )


def _norm_yes_no_unknown(val: Any) -> str:
    if isinstance(val, bool):
        return "yes" if val else "no"
    s = str(val or "").strip().lower()
    if s in ("yes", "true", "1", "ok", "adequate", "readable", "present"):
        return "yes"
    if s in ("no", "false", "0", "inadequate", "insufficient", "unreadable", "absent"):
        return "no"
    return "unknown"


def _norm_replacement_likely(val: Any) -> str:
    if isinstance(val, bool):
        return "yes" if val else "no"
    s = str(val or "").strip().lower()
    if s in ("yes", "true", "1", "likely", "replace", "replacement_needed"):
        return "yes"
    if s in ("no", "false", "0", "unlikely", "ok", "no_replacement"):
        return "no"
    if s in ("cannot_tell", "can't tell", "cant_tell", "cannot tell", "cant tell", "indeterminate"):
        return "cannot_tell"
    return "unknown"


def _parse_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return int(round(val))
    m = re.search(r"\b(\d{4}|\d{1,3})\b", str(val))
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:
        return None


def _parse_float(val: Any, lo: float | None = None, hi: float | None = None) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val) if isinstance(val, (int, float)) else float(str(val).strip().replace(",", "."))
    except (TypeError, ValueError):
        m = re.search(r"(\d+(?:[.,]\d+)?)", str(val))
        if not m:
            return None
        try:
            f = float(m.group(1).replace(",", "."))
        except ValueError:
            return None
    if lo is not None and f < lo:
        return None
    if hi is not None and f > hi:
        return None
    return round(f, 2)


_OIL_RE = re.compile(r"(?:^|[\s_/,-])(?:oil|öl|heizöl|oel)(?:$|[\s_/,-])", re.IGNORECASE)
_COAL_RE = re.compile(r"(?:^|[\s_/,-])(?:coal|kohle|steinkohle|braunkohle|anthrazit)(?:$|[\s_/,-])", re.IGNORECASE)
_NIGHT_STORAGE_RE = re.compile(r"(?:night[\s_-]?storage|nachtspeicher)", re.IGNORECASE)
_GAS_RE = re.compile(r"(?:^|[\s_/,-])(?:gas|erdgas|natural\s+gas|brennwertgas|lpg|flüssiggas|propane)(?:$|[\s_/,-])", re.IGNORECASE)
_BIOMASS_RE = re.compile(r"(?:^|[\s_/,-])(?:wood[\s_-]?pellets?|pellets?|wood|holz|biomass|biomasse|scheitholz|hackschnitzel)(?:$|[\s_/,-])", re.IGNORECASE)


def _norm_fuel(val: Any) -> str:
    s = str(val or "").strip().lower()
    if not s or s in ("unknown", "none", "null"):
        return "unknown"
    if _NIGHT_STORAGE_RE.search(s):
        return "night_storage"
    if _COAL_RE.search(s):
        return "coal"
    if _OIL_RE.search(s):
        return "oil"
    if _BIOMASS_RE.search(s):
        return "wood_pellets"
    if any(k in s for k in ("lpg", "flüssiggas", "propane")):
        return "lpg"
    if _GAS_RE.search(s):
        return "gas"
    if any(k in s for k in ("district", "fernwärme", "nahwärme")):
        return "district"
    if any(k in s for k in ("electric", "strom", "heat pump", "wärmepumpe")):
        return "electricity"
    return s


_METER_ID_PLACEHOLDERS = {
    "", "unknown", "unreadable", "none", "null", "n/a", "na", "-", "?", "not visible", "not readable",
}

_METER_LOCATION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("attic", re.compile(r"\b(?:attic|dachgeschoss|dachboden|loft|top\s+flat)\b", re.IGNORECASE)),
    ("cellar", re.compile(r"\b(?:cellar|basement|keller|untergeschoss)\b", re.IGNORECASE)),
    ("downstairs", re.compile(r"\b(?:downstairs|ground\s+floor|erdgeschoss|granny\s+flat|einliegerwohnung|mother'?s)\b", re.IGNORECASE)),
    ("garage", re.compile(r"\bgarage\b", re.IGNORECASE)),
    ("hallway", re.compile(r"\b(?:hallway|flur|stairwell|treppenhaus)\b", re.IGNORECASE)),
    ("utility_room", re.compile(r"\b(?:utility\s+room|hausanschlussraum|technikraum|boiler\s+room|heating\s+room)\b", re.IGNORECASE)),
    ("outbuilding", re.compile(r"\b(?:outbuilding|barn|shed|annex|nebengebäude)\b", re.IGNORECASE)),
    ("upper_floor", re.compile(r"\b(?:upper\s+floor|first\s+floor|second\s+floor|obergeschoss)\b", re.IGNORECASE)),
]


def _extract_meter_ids(raw_f: dict[str, Any]) -> list[str]:
    candidates: list[Any] = []
    for list_key in ("meter_ids", "meter_numbers", "meter_serials", "meter_identifiers"):
        val = raw_f.get(list_key)
        if isinstance(val, list):
            candidates.extend(val)
        elif isinstance(val, str) and val.strip():
            candidates.extend(re.split(r"[,;/\s]+", val))
    for single_key in ("meter_id", "meter_number", "meter_serial", "meter_identifier", "serial_number"):
        val = raw_f.get(single_key)
        if isinstance(val, str) and val.strip():
            candidates.append(val)
        elif isinstance(val, int) and not isinstance(val, bool):
            candidates.append(str(val))
    cleaned: list[str] = []
    seen: set[str] = set()
    for c in candidates:
        s = re.sub(r"\s+", "", str(c or "").strip())
        if not s or s.lower() in _METER_ID_PLACEHOLDERS:
            continue
        if len(re.findall(r"[A-Za-z0-9]", s)) < 3:
            continue
        norm = s.upper()
        if norm not in seen:
            seen.add(norm)
            cleaned.append(norm)
    return cleaned


def _norm_meter_location(raw_loc: Any, label: str = "") -> str:
    raw_s = str(raw_loc or "").strip()
    if raw_s and raw_s.lower() not in _METER_ID_PLACEHOLDERS:
        for canon, pat in _METER_LOCATION_PATTERNS:
            if pat.search(raw_s):
                return canon
        return re.sub(r"\s+", " ", raw_s.lower())
    if label:
        for canon, pat in _METER_LOCATION_PATTERNS:
            if pat.search(label):
                return canon
    return ""


def _summarize_identified_meters(
    usable_meter_photos: list[dict[str, Any]],
    target_meters: int,
    extra_loc: str,
) -> dict[str, Any]:
    """Count distinct identified meters (NOT raw photo count) and check extra-location coverage."""
    distinct_ids: set[str] = set()
    confirmed_loc_counts: dict[str, int] = {}
    max_single_frame = 0

    for mp in usable_meter_photos:
        for mid in mp.get("meter_ids") or []:
            if mid:
                distinct_ids.add(str(mid).upper())
        vis = mp.get("meters_visible")
        vis_n = int(vis) if (vis is not None and int(vis) >= 1) else 1
        if vis_n > max_single_frame:
            max_single_frame = vis_n
        loc = _norm_meter_location(mp.get("meter_location"), mp.get("label") or "")
        if loc:
            confirmed_loc_counts[loc] = max(confirmed_loc_counts.get(loc, 0), vis_n)

    by_ids = len(distinct_ids)
    by_locations = sum(confirmed_loc_counts.values())
    by_single_frame = max_single_frame if usable_meter_photos else 0
    identified_meters = max(by_ids, by_locations, by_single_frame)

    extra_loc_norm = _norm_meter_location(extra_loc)
    has_distinct_ids_for_all = len(distinct_ids) >= target_meters
    has_confirmed_extra_location = bool(extra_loc_norm) and any(
        loc == extra_loc_norm or extra_loc_norm in loc or loc in extra_loc_norm
        for loc in confirmed_loc_counts
    )
    additional_location_covered = (
        True if not extra_loc_norm else (has_distinct_ids_for_all or has_confirmed_extra_location)
    )

    return {
        "identified_meters": identified_meters,
        "photo_count": len(usable_meter_photos),
        "identified_meter_ids": sorted(distinct_ids),
        "confirmed_locations": sorted(confirmed_loc_counts.keys()),
        "extra_loc_norm": extra_loc_norm,
        "additional_location_covered": additional_location_covered,
        "resolved": identified_meters >= target_meters and additional_location_covered,
    }


def _norm_roof_material(val: Any) -> str:
    s = str(val or "").strip().lower()
    if not s or s in ("unknown", "none", "null"):
        return "unknown"
    if any(k in s for k in ("asbestos", "eternit", "corrugated", "fibre cement", "fiber cement", "wellblech", "fazerzement", "faserzement")):
        return "corrugated_fibre_cement"
    if any(k in s for k in ("frankfurt", "frankfurter")):
        return "frankfurt_pan_tile"
    if any(k in s for k in ("beaver", "biberschwanz")):
        return "beaver_tail"
    if any(k in s for k in ("flat tile", "flachdachziegel", "glattziegel")):
        return "flat_tile"
    if any(k in s for k in ("pantile", "pfanne", "tonziegel", "clay", "concrete tile", "betondachstein", "dachpfanne")):
        return "pantile"
    if any(k in s for k in ("slate", "schiefer")):
        return "slate"
    if any(k in s for k in ("metal", "trapez", "standing seam", "blech")):
        return "metal"
    if any(k in s for k in ("bitumen", "flat roof", "flachdach", "membrane")):
        return "flat_bitumen"
    return s


def coerce_meter_cabinet_replacement(
    normalized: dict[str, Any],
    raw_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Keep "can't tell" as "can't tell": never say no replacement when lower part is not visible.

    Deterministically coerces `replacement_likely == "no"` -> `"cannot_tell"` whenever the
    lower compartment (NAR / SLS / lower cover) is closed, sealed, cropped, obstructed, retake,
    or not clearly visible. Never instructs opening a closed or sealed cover.
    """
    scene = normalized.get("scene")
    if scene not in ("meter_cabinet", "house_connection_box"):
        return normalized

    # Preserve explicit "cannot_tell" and never turn an unusable retake into "yes" or "no".
    if normalized.get("photo_usable") == "retake" and normalized.get("replacement_likely") in ("yes", "no"):
        normalized["replacement_likely"] = "cannot_tell"
        normalized["replacement_coerced"] = True
        normalized["replacement_coercion_reason"] = "photo marked retake; cabinet condition cannot be verified"
        normalized["electrician_judgment"] = (
            "Can't tell whether cabinet replacement is needed because the photo needs a retake; "
            "do not open closed covers; electrician to confirm."
        )
        return normalized

    if normalized.get("replacement_likely") != "no":
        return normalized

    raw_f = normalized.get("raw_findings") if isinstance(normalized.get("raw_findings"), dict) else {}
    inner = (
        raw_payload.get("result")
        if isinstance(raw_payload, dict) and isinstance(raw_payload.get("result"), dict)
        else (raw_payload if isinstance(raw_payload, dict) else {})
    )
    objects = inner.get("objects") if isinstance(inner.get("objects"), list) else []
    done_items = inner.get("done_items") if isinstance(inner.get("done_items"), list) else None

    reason = ""
    if scene == "house_connection_box":
        reason = "house connection box (HAK) only; main meter cabinet lower section not visible"
    elif normalized.get("photo_usable") == "retake":
        reason = "photo marked retake; lower cabinet section cannot be verified"
    else:
        for vis_key in ("lower_part_visible", "lower_section_visible", "lower_compartment_visible", "nar_visible", "lower_cover_open"):
            if vis_key in raw_f and raw_f.get(vis_key) is not None:
                v_str = str(raw_f.get(vis_key)).strip().lower()
                if raw_f.get(vis_key) is False or v_str in (
                    "no", "false", "0", "closed", "sealed", "cropped", "obscured", "hidden", "not_visible", "unknown"
                ):
                    reason = f"{vis_key}={v_str}"
                    break

        if not reason and raw_f.get("lower_cover_closed") in (True, "yes", "true", "1"):
            reason = "lower cover is closed"

        if not reason and normalized.get("seal_on_lower_cover") == "yes":
            reason = "lower cover is closed (lower connection compartment not visible)"
        elif not reason and normalized.get("seal_on_lower_cover") == "unknown":
            reason = "lower cabinet section is cropped, obscured, or not confirmed visible"

        if not reason and done_items is not None and "whole_cabinet_framed" not in done_items:
            reason = "whole meter cabinet not fully framed (lower section may be cropped)"

        if not reason:
            cue_blobs = [
                str(normalized.get("retake_reason") or ""),
                str(normalized.get("electrician_judgment") or ""),
                str(normalized.get("access_constraints") or ""),
            ]
            for obj in objects:
                if isinstance(obj, dict):
                    cue_blobs.append(str(obj.get("label") or ""))
                    cue_blobs.append(str(obj.get("note") or ""))
            joined = " | ".join(b for b in cue_blobs if b)
            m = _LOWER_NOT_VISIBLE_RE.search(joined)
            if m:
                reason = f"visual cue '{m.group(0)}' indicates lower section is not visible"

    if reason:
        normalized["replacement_likely"] = "cannot_tell"
        normalized["replacement_coerced"] = True
        normalized["replacement_coercion_reason"] = reason
        ej = str(normalized.get("electrician_judgment") or "")
        if not ej or any(k in ej.lower() for k in ("unlikely", "no replacement", "not needed", "suitable")):
            normalized["electrician_judgment"] = (
                f"Can't tell whether cabinet replacement is needed because the lower part is not visible "
                f"({reason}); leave closed covers untouched and have an electrician confirm."
            )
    return normalized


def normalize_photo_finding(payload: dict[str, Any], finding_id: str) -> dict[str, Any]:
    """Normalize a photo finding payload into a clean canonical record."""
    inner = payload.get("result") if isinstance(payload.get("result"), dict) else payload
    raw_scene = str(inner.get("scene") or payload.get("scene") or "other").strip().lower()
    scene = _SCENE_ALIASES.get(raw_scene, "other")

    raw_f = inner.get("findings") if isinstance(inner.get("findings"), dict) else {}
    if not raw_f and isinstance(payload.get("findings"), dict):
        raw_f = payload["findings"]

    photo_usable = str(raw_f.get("photo_usable") or "good").strip().lower()
    if photo_usable not in ("good", "usable_minor_issue", "retake", "not_checked"):
        photo_usable = "usable_minor_issue"

    manufacturer = str(
        raw_f.get("manufacturer")
        or raw_f.get("brand")
        or raw_f.get("heater_brand")
        or ""
    ).strip()
    model_name = str(
        raw_f.get("model")
        or raw_f.get("model_name")
        or raw_f.get("heater_model")
        or ""
    ).strip()

    raw_year = (
        raw_f.get("manufacture_year")
        or raw_f.get("year")
        or raw_f.get("year_built")
        or raw_f.get("heater_year")
        or raw_f.get("build_year")
    )
    manufacture_year = _parse_int(raw_year)
    if manufacture_year is not None and not (1950 <= manufacture_year <= CURRENT_YEAR):
        manufacture_year = None

    age_years = _parse_int(raw_f.get("age_years"))
    if age_years is not None and not (0 <= age_years <= 80):
        age_years = None
    if manufacture_year is None and age_years is not None:
        manufacture_year = CURRENT_YEAR - age_years
    elif age_years is None and manufacture_year is not None:
        age_years = max(0, CURRENT_YEAR - manufacture_year)

    heater_fuel = _norm_fuel(raw_f.get("heater_fuel") or raw_f.get("fuel"))
    heater_type = str(raw_f.get("heater_type") or raw_f.get("type") or "unknown").strip().lower()
    rated_output_kw: float | None = None
    for kw_key in ("rated_output_kw", "power_kw", "nominal_power_kw", "thermal_output_kw", "output_kw", "heating_output_kw"):
        if raw_f.get(kw_key) is not None:
            rated_output_kw = _parse_float(raw_f.get(kw_key), 1.0, 500.0)
            if rated_output_kw is not None:
                break

    fuse_raw = str(raw_f.get("fuse_type") or "unknown").strip().lower()
    if fuse_raw in ("screw-in", "screw_in", "diazed", "neozed"):
        fuse_type = "screw-in"
    elif fuse_raw in ("automatic", "circuit_breakers", "mcb"):
        fuse_type = "automatic"
    elif fuse_raw == "both":
        fuse_type = "both"
    else:
        fuse_type = "unknown"

    age_cues = [
        str(c).strip()
        for c in (raw_f.get("age_cues") if isinstance(raw_f.get("age_cues"), list) else [])
        if str(c).strip()
    ]

    label = str(payload.get("label") or inner.get("label") or scene.replace("_", " ").title())
    is_constructed = bool(
        payload.get("is_constructed")
        or inner.get("is_constructed")
        or raw_f.get("is_constructed")
        or "[constructed" in label.lower()
        or "constructed example" in label.lower()
        or "constructed preset" in label.lower()
    )
    provenance = str(
        payload.get("provenance")
        or inner.get("provenance")
        or raw_f.get("provenance")
        or ("constructed" if is_constructed else "live_or_recorded")
    ).strip()

    # Keep photo_id strictly as supplied (do NOT synthesize fake photo_ids if absent).
    raw_pid = payload.get("photo_id") or inner.get("photo_id") or ""
    photo_id = str(raw_pid).strip() if raw_pid else ""
    photo_file = str(payload.get("file") or inner.get("file") or "").strip()
    object_label = str(payload.get("object_label") or inner.get("object_label") or "").strip()

    retake_reason = _scrub_unsafe_cover_text(strip_currency_figures(str(raw_f.get("retake_reason") or "").strip()))
    electrician_judgment = _scrub_unsafe_cover_text(strip_currency_figures(str(raw_f.get("electrician_judgment") or "").strip()))

    if rated_output_kw is None and scene == "heater_nameplate" and photo_usable not in ("retake", "not_checked"):
        for txt_blob in (label, str(raw_f.get("one_line_reason") or ""), str(raw_f.get("silent_hint") or "")):
            m_kw = _NAMEPLATE_KW_RE.search(txt_blob)
            if m_kw:
                rated_output_kw = _parse_float(m_kw.group(1), 1.0, 500.0)
                if rated_output_kw is not None:
                    break

    normalized = {
        "finding_id": finding_id,
        "scene": scene,
        "photo_id": photo_id,
        "file": photo_file,
        "object_label": object_label,
        "label": strip_currency_figures(label),
        "is_constructed": is_constructed,
        "provenance": provenance,
        "captured_at": str(payload.get("captured_at") or _now_iso()),
        "photo_usable": photo_usable,
        "retake_reason": retake_reason,
        # Meter cabinet / HAK
        "fuse_type": fuse_type,
        "free_meter_slot": _norm_yes_no_unknown(raw_f.get("free_meter_slot")),
        "type_plate_readable": _norm_yes_no_unknown(
            raw_f.get("nameplate_readable") or raw_f.get("type_plate_readable")
        ),
        "seal_on_lower_cover": _norm_yes_no_unknown(raw_f.get("seal_on_lower_cover")),
        "replacement_likely": _norm_replacement_likely(raw_f.get("replacement_likely")),
        "replacement_coerced": False,
        "replacement_coercion_reason": "",
        "age_cues": age_cues,
        "main_fuse_amps": str(raw_f.get("main_fuse_amps") or "").strip(),
        "meters_visible": _parse_int(raw_f.get("meters_visible")),
        "meter_ids": _extract_meter_ids(raw_f),
        "meter_location": _norm_meter_location(
            raw_f.get("meter_location") or raw_f.get("location") or (object_label if object_label.lower() != "primary" else ""),
            label,
        ),
        "electrician_judgment": electrician_judgment,
        # Heater nameplate
        "manufacturer": manufacturer,
        "model": model_name,
        "manufacture_year": manufacture_year,
        "age_years": age_years,
        "heater_type": heater_type,
        "heater_fuel": heater_fuel,
        "rated_output_kw": rated_output_kw,
        # Heating room / Battery spot / Outdoor unit measurements
        "space_adequate": _norm_yes_no_unknown(
            raw_f.get("space_adequate") if raw_f.get("space_adequate") is not None else raw_f.get("battery_space_ok")
        ),
        "stacking_possible": _norm_yes_no_unknown(raw_f.get("stacking_possible")),
        "access_constraints": _scrub_unsafe_cover_text(strip_currency_figures(str(raw_f.get("access_constraints") or "").strip())),
        "hot_water_tank_visible": _norm_yes_no_unknown(raw_f.get("hot_water_tank_visible")),
        "instantaneous_heater_visible": _norm_yes_no_unknown(raw_f.get("instantaneous_heater_visible")),
        "hot_water_unit_label": strip_currency_figures(str(raw_f.get("hot_water_unit_label") or "").strip()),
        "outdoor_unit_present": _norm_yes_no_unknown(raw_f.get("outdoor_unit_present")),
        "measured_distance_m": _parse_float(raw_f.get("measured_distance_m"), 0.1, 200.0),
        "distance_target": str(raw_f.get("distance_target") or "").strip(),
        "door_width_cm": _parse_float(raw_f.get("door_width_cm"), 30.0, 300.0),
        "door_height_cm": _parse_float(raw_f.get("door_height_cm"), 100.0, 350.0),
        "ceiling_height_m": _parse_float(raw_f.get("ceiling_height_m"), 1.0, 6.0),
        "standard_tank_height_m": _parse_float(raw_f.get("standard_tank_height_m"), 1.0, 4.0),
        "special_lower_tank_required": _norm_yes_no_unknown(raw_f.get("special_lower_tank_required")),
        # Roof
        "tile_type": _norm_roof_material(raw_f.get("tile_type") or raw_f.get("roof_tile_type")),
        "asbestos_risk": _norm_yes_no_unknown(
            raw_f.get("asbestos_risk") if raw_f.get("asbestos_risk") is not None else raw_f.get("asbestos_suspected")
        ),
        "solar_thermal_visible": _norm_yes_no_unknown(raw_f.get("solar_thermal_visible")),
        "existing_pv_visible": _norm_yes_no_unknown(raw_f.get("existing_pv_visible")),
        "raw_findings": raw_f,
    }
    return coerce_meter_cabinet_replacement(normalized, raw_payload=payload)


def sanitize_discrepancy(disc: dict[str, Any]) -> dict[str, Any]:
    """Enforce non-accusatory phrasing, speak_aloud=False, no currency figures, no unsafe cover advice, and no 'Real Contradiction'."""
    out = dict(disc)
    out["speak_aloud"] = False

    for field_name in ("headline", "banner_text", "why_it_matters", "confirm_privately", "text", "summary"):
        if field_name not in out or out[field_name] is None:
            continue
        txt = str(out.get(field_name) or "").strip()
        txt = _ACCUSATORY_RE.sub("different from what was noted", txt)
        txt = _REAL_CONTRADICTION_RE.sub("discrepancy to confirm", txt)
        txt = _scrub_unsafe_cover_text(txt)
        txt = strip_currency_figures(txt)
        txt = txt.replace("\u2014", " - ")
        out[field_name] = txt

    if out.get("banner_text"):
        bt = re.sub(r"\s*[-,;:]?\s*confirm\s+privately\.?", "", str(out["banner_text"]), flags=re.IGNORECASE).strip()
        out["banner_text"] = bt
    if out.get("confirm_privately") and "confirm privately" not in out["confirm_privately"].lower():
        out["confirm_privately"] = "Confirm privately: " + out["confirm_privately"]

    # Also scrub observed_value in photo_evidence if present
    pe = out.get("photo_evidence")
    if isinstance(pe, dict) and pe.get("observed_value"):
        pe_clean = dict(pe)
        pe_clean["observed_value"] = _scrub_unsafe_cover_text(
            strip_currency_figures(str(pe_clean["observed_value"]))
        )
        out["photo_evidence"] = pe_clean

    return out


def _claim_ev(claim: dict[str, Any] | None) -> dict[str, Any]:
    if not claim:
        return {}
    ts_raw = claim.get("ts_sec")
    ts_val: float | None = None
    if ts_raw is not None:
        try:
            ts_val = round(float(ts_raw), 2)
        except (TypeError, ValueError):
            ts_val = None
    speaker_raw = str(claim.get("speaker_raw") or claim.get("speaker") or "").strip()
    speaker_role = str(claim.get("speaker_role") or "unknown").strip() or "unknown"
    ev: dict[str, Any] = {
        "claim_id": claim.get("claim_id") or claim.get("measurement_id") or "",
        "quote": claim.get("quote", ""),
        "context_quote": claim.get("context_quote", ""),
        "ts_sec": ts_val,
        "speaker": speaker_raw or speaker_role,
        "speaker_role": speaker_role,
        "value_display": strip_currency_figures(str(claim.get("value_display", ""))),
    }
    if ts_val is not None:
        ev["timeSeconds"] = ts_val
    if speaker_raw:
        ev["speaker_raw"] = speaker_raw
    if claim.get("turn_id"):
        ev["turn_id"] = claim["turn_id"]
    if claim.get("line_id"):
        ev["line_id"] = claim["line_id"]
    if claim.get("object_ref"):
        ev["object_ref"] = claim["object_ref"]
    return ev


def _photo_ev(
    pf: dict[str, Any],
    observed_value: str,
    is_model_estimate: bool = False,
) -> dict[str, Any]:
    is_constructed = bool(pf.get("is_constructed"))
    ev: dict[str, Any] = {
        "finding_id": pf.get("finding_id", ""),
        "scene": pf.get("scene", "other"),
        "label": strip_currency_figures(str(pf.get("label", ""))),
        "observed_value": strip_currency_figures(observed_value),
        "is_model_estimate": is_model_estimate,
        "is_constructed": is_constructed,
        "provenance": str(pf.get("provenance") or ("constructed" if is_constructed else "live_or_recorded")),
    }
    # Only include photo_id / file when backed by a real active photo (never synthetic measurement IDs!).
    pid = str(pf.get("photo_id") or "").strip()
    pfile = str(pf.get("file") or "").strip()
    if pid:
        ev["photo_id"] = pid
    if pfile:
        ev["file"] = pfile
    return ev


def _make_disc(
    rule_id: str,
    claim_key: str,
    severity: str,
    impact_areas: list[str],
    headline: str,
    banner_text: str,
    why_it_matters: str,
    confirm_privately: str,
    claim: dict[str, Any] | None,
    pf: dict[str, Any],
    observed_value: str,
    is_model_estimate: bool = False,
    authoritative_value: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    now = _now_iso()
    extra_dict = dict(extra or {})
    is_constructed = bool(pf.get("is_constructed")) or bool(extra_dict.get("is_constructed_example"))
    if is_constructed:
        if "[constructed" not in headline.lower():
            headline = f"[Constructed Example] {headline}"
        if "[constructed" not in banner_text.lower():
            banner_text = f"[Constructed Example] {banner_text}"
    photo_ev = _photo_ev(pf, observed_value, is_model_estimate=is_model_estimate)
    if is_constructed:
        photo_ev["is_constructed"] = True
        if photo_ev["provenance"] == "live_or_recorded":
            photo_ev["provenance"] = "constructed"

    default_origin = "constructed" if is_constructed else "observed"
    origin = str(extra_dict.get("evidence_origin") or default_origin)

    payload: dict[str, Any] = {
        "discrepancy_id": f"disc_{rule_id}",
        "rule_id": rule_id,
        "claim_key": claim_key,
        "severity": severity,
        "impact_areas": impact_areas,
        "speak_aloud": False,
        "is_constructed_example": is_constructed,
        "evidence_origin": origin,
        "headline": headline,
        "banner_text": banner_text,
        "why_it_matters": why_it_matters,
        "confirm_privately": confirm_privately,
        "claim_evidence": _claim_ev(claim),
        "photo_evidence": photo_ev,
        "status": "open",
        "resolution_note": "",
        "created_at": now,
        "updated_at": now,
    }
    if authoritative_value is not None:
        payload["authoritative_value"] = authoritative_value
    if extra_dict:
        payload.update(extra_dict)
    payload["is_constructed_example"] = is_constructed
    payload["evidence_origin"] = origin
    return sanitize_discrepancy(payload)


def _resolve_effective_heater_fuel(
    heater_pf: dict[str, Any] | None,
    active_claims: dict[str, dict[str, Any]],
) -> str:
    if heater_pf and heater_pf.get("heater_fuel") not in (None, "", "unknown"):
        return _norm_fuel(heater_pf["heater_fuel"])
    hf_claim = active_claims.get("heater_fuel")
    if hf_claim:
        f = _norm_fuel((hf_claim.get("normalized") or {}).get("fuel"))
        if f != "unknown":
            return f
    for raw_ht in (
        (active_claims.get("heater_type") or {}).get("normalized", {}).get("type"),
        heater_pf.get("heater_type") if heater_pf else None,
        (active_claims.get("heater_age") or {}).get("quote"),
    ):
        ht = str(raw_ht or "").strip().lower()
        if not ht:
            continue
        if _NIGHT_STORAGE_RE.search(ht):
            return "night_storage"
        if _COAL_RE.search(ht):
            return "coal"
        if _OIL_RE.search(ht):
            return "oil"
        if _BIOMASS_RE.search(ht):
            return "wood_pellets"
        if _GAS_RE.search(ht):
            return "gas"
    return "unknown"


def _classify_kfw_speed_bonus_age_rule(
    heater_pf: dict[str, Any] | None,
    active_claims: dict[str, dict[str, Any]],
) -> str:
    """Classify KfW 458 climate-speed bonus age rule.

    - Oil, coal, and night-storage heaters qualify at ANY age -> 'any_age_eligible' (NEVER age-flagged).
    - Only gas and biomass heaters require >=20 years -> 'requires_20yr'.
    - Everything else / unknown -> 'other'.
    """
    fuel = _resolve_effective_heater_fuel(heater_pf, active_claims)
    ht_blobs = " ".join(
        str(x or "").lower()
        for x in (
            heater_pf.get("heater_type") if heater_pf else "",
            (active_claims.get("heater_type") or {}).get("normalized", {}).get("type"),
            (active_claims.get("heater_type") or {}).get("value_display"),
            (active_claims.get("heater_fuel") or {}).get("value_display"),
            (active_claims.get("heater_age") or {}).get("quote"),
        )
    )
    if (
        fuel in ("oil", "coal", "night_storage")
        or _OIL_RE.search(ht_blobs)
        or _COAL_RE.search(ht_blobs)
        or _NIGHT_STORAGE_RE.search(ht_blobs)
    ):
        return "any_age_eligible"
    if (
        fuel in ("gas", "lpg", "wood_pellets", "biomass")
        or _GAS_RE.search(ht_blobs)
        or _BIOMASS_RE.search(ht_blobs)
    ):
        return "requires_20yr"
    return "other"


def compute_planner_values(
    active_claims: dict[str, dict[str, Any]],
    active_measurements: dict[str, dict[str, Any]] | None = None,
    photo_findings: list[dict[str, Any]] | None = None,
    product_sheet_tank_height_m: float | None = None,
) -> dict[str, dict[str, Any]]:
    """Return authoritative values for downstream planning (measurements always beat estimates)."""
    active_measurements = active_measurements or {}
    photo_findings = photo_findings or []
    planner: dict[str, dict[str, Any]] = {}

    # 1. Heat-pump distance to neighbour (measured value supersedes homeowner estimate)
    dist_claim = active_claims.get("hp_neighbour_distance")
    dist_meas = active_measurements.get("hp_neighbour_distance")
    dist_pf = next(
        (
            pf
            for pf in reversed(photo_findings)
            if pf.get("photo_usable") not in ("retake", "not_checked") and pf.get("measured_distance_m") is not None
        ),
        None,
    )
    est_m = (dist_claim.get("normalized") or {}).get("distance_m") if dist_claim else None
    meas_m = (dist_meas.get("normalized") or {}).get("distance_m") if dist_meas else None
    meas_target = (dist_meas.get("normalized") or {}).get("target") if dist_meas else None
    meas_quote = dist_meas.get("quote", "") if dist_meas else ""
    meas_ts = dist_meas.get("ts_sec") if dist_meas else None
    if meas_m is None and dist_pf is not None:
        meas_m = dist_pf.get("measured_distance_m")
        meas_target = dist_pf.get("distance_target") or None
        meas_quote = dist_pf.get("label", "")

    if meas_m is not None:
        planner["hp_neighbour_distance"] = {
            "distance_m": meas_m,
            "target": meas_target or ((dist_claim.get("normalized") or {}).get("target") if dist_claim else None),
            "source": "measured",
            "supersedes_estimate_m": est_m,
            "quote": meas_quote,
            "ts_sec": meas_ts,
        }
    elif est_m is not None:
        planner["hp_neighbour_distance"] = {
            "distance_m": est_m,
            "target": (dist_claim.get("normalized") or {}).get("target") if dist_claim else None,
            "source": "homeowner_estimate_unverified",
            "supersedes_estimate_m": None,
            "quote": dist_claim.get("quote", "") if dist_claim else "",
            "ts_sec": dist_claim.get("ts_sec") if dist_claim else None,
        }

    # 2. Active meter count
    cab_claim = active_claims.get("meter_cabinet_status")
    meter_meas = active_measurements.get("meter_active_count")
    mc_claim = (cab_claim.get("normalized") or {}).get("meter_count") if cab_claim else None
    mc_loc = (cab_claim.get("normalized") or {}).get("additional_meter_location") if cab_claim else None
    mc_meas = (meter_meas.get("normalized") or {}).get("active_meter_count") if meter_meas else None
    active_count = mc_meas if mc_meas is not None else mc_claim
    if active_count is not None or mc_loc:
        planner["active_meter_count"] = {
            "count": int(active_count) if active_count is not None else 2,
            "additional_meter_location": mc_loc,
            "source": "verified_on_site" if mc_meas is not None else "conversation",
        }

    # 3. Boiler-room / buffer-tank clearance measurement (zero currency figures)
    clr_meas = active_measurements.get("heating_room_clearance")
    clr_pf = next(
        (
            pf
            for pf in reversed(photo_findings)
            if pf.get("photo_usable") not in ("retake", "not_checked")
            and pf.get("scene") == "heating_room"
            and any(
                pf.get(k) is not None and pf.get(k) != "unknown"
                for k in ("door_width_cm", "ceiling_height_m", "special_lower_tank_required")
            )
        ),
        None,
    )
    if clr_meas or clr_pf:
        cn = (clr_meas.get("normalized") or {}) if clr_meas else {}
        door_w = cn.get("door_width_cm") if cn.get("door_width_cm") is not None else (clr_pf.get("door_width_cm") if clr_pf else None)
        door_h = cn.get("door_height_cm") if cn.get("door_height_cm") is not None else (clr_pf.get("door_height_cm") if clr_pf else None)
        ceil_m = cn.get("ceiling_height_m") if cn.get("ceiling_height_m") is not None else (clr_pf.get("ceiling_height_m") if clr_pf else None)
        # Missing tank height stays None (null) - NEVER fabricate a 2.10 m default labelled "measured".
        measured_std_m = (
            cn.get("standard_tank_height_m")
            if cn.get("standard_tank_height_m") is not None
            else (clr_pf.get("standard_tank_height_m") if clr_pf else None)
        )
        sheet_std_m = (
            round(float(product_sheet_tank_height_m), 2)
            if (measured_std_m is None and product_sheet_tank_height_m is not None)
            else None
        )
        ref_std_m = measured_std_m if measured_std_m is not None else sheet_std_m
        std_source = (
            "measured"
            if measured_std_m is not None
            else ("product sheet" if sheet_std_m is not None else None)
        )
        special = cn.get("special_lower_tank_required")
        if special is None and clr_pf:
            if clr_pf.get("special_lower_tank_required") == "yes":
                special = True
            elif clr_pf.get("special_lower_tank_required") == "no":
                special = False
        if special is None and ceil_m is not None and ref_std_m is not None and float(ceil_m) < float(ref_std_m):
            special = True
        has_room_meas = any(v is not None for v in (door_w, door_h, ceil_m))
        clearance_entry: dict[str, Any] = {
            "door_width_cm": door_w,
            "door_height_cm": door_h,
            "ceiling_height_m": ceil_m,
            "standard_tank_height_m": measured_std_m,
            "standard_tank_height_source": std_source,
            "special_lower_tank_required": special,
            "source": (
                "product sheet"
                if sheet_std_m is not None
                else ("measured" if (measured_std_m is not None or has_room_meas) else "unknown")
            ),
        }
        if sheet_std_m is not None:
            clearance_entry["product_sheet_tank_height_m"] = sheet_std_m
            clearance_entry["room_dimensions_source"] = "measured" if has_room_meas else "unknown"
        planner["buffer_tank_clearance"] = clearance_entry

    # 4. Meter cabinet replacement status (reflects cannot_tell coercion)
    latest_cab = next((pf for pf in reversed(photo_findings) if pf.get("scene") == "meter_cabinet"), None)
    if latest_cab:
        planner["meter_cabinet_replacement"] = {
            "replacement_likely": latest_cab.get("replacement_likely", "unknown"),
            "coerced": bool(latest_cab.get("replacement_coerced", False)),
            "coercion_reason": latest_cab.get("replacement_coercion_reason", ""),
            "photo_id": latest_cab.get("photo_id", ""),
        }

    return planner


def evaluate_crosschecks(
    active_claims: dict[str, dict[str, Any]],
    photo_findings: list[dict[str, Any]],
    model_lookups: dict[str, dict[str, Any]] | None = None,
    active_measurements: dict[str, dict[str, Any]] | None = None,
    claim_history: list[dict[str, Any]] | None = None,
    product_sheet_tank_height_m: float | None = None,
) -> list[dict[str, Any]]:
    """Compare active homeowner claims against on-site measurements and usable photo findings."""
    model_lookups = model_lookups or {}
    active_measurements = active_measurements or {}
    claim_history = claim_history or []
    discrepancies: dict[str, dict[str, Any]] = {}

    latest_by_scene: dict[str, dict[str, Any]] = {}
    all_by_scene: dict[str, list[dict[str, Any]]] = {}
    usable_meter_photos: list[dict[str, Any]] = []
    for pf in photo_findings:
        if pf.get("photo_usable") == "not_checked":
            continue
        all_by_scene.setdefault(pf["scene"], []).append(pf)
        if pf.get("photo_usable") == "retake":
            continue
        latest_by_scene[pf["scene"]] = pf
        if pf["scene"] == "meter_cabinet":
            usable_meter_photos.append(pf)

    # ------------------------------------------------------------------
    # MEASUREMENT RULE 1 (caught by the salesperson in transcript 3):
    # Homeowner distance estimate vs measured heat-pump clearance to neighbour.
    # Never labelled "Real Contradiction"; measurement-only carries NO synthetic photo_id.
    # ------------------------------------------------------------------
    dist_claim = active_claims.get("hp_neighbour_distance")
    dist_meas = active_measurements.get("hp_neighbour_distance")
    dist_pf = next(
        (
            pf
            for pf in reversed(photo_findings)
            if pf.get("photo_usable") not in ("retake", "not_checked") and pf.get("measured_distance_m") is not None
        ),
        None,
    )
    if dist_claim and (dist_meas or dist_pf):
        # Require distinct observations when both come from transcript turns (never same line).
        same_turn = (
            dist_meas is not None
            and dist_claim.get("line_id")
            and dist_claim.get("line_id") == dist_meas.get("line_id")
        )
        claimed_m = (dist_claim.get("normalized") or {}).get("distance_m")
        if dist_meas and not same_turn and (dist_meas.get("normalized") or {}).get("distance_m") is not None:
            measured_m = float(dist_meas["normalized"]["distance_m"])
            target = (
                dist_meas["normalized"].get("target")
                or (dist_claim.get("normalized") or {}).get("target")
                or "neighbour's window"
            )
            ts_lbl = f"t={dist_meas.get('ts_sec')}s" if dist_meas.get("ts_sec") is not None else "untimed"
            is_t3_match = (
                claimed_m is not None
                and abs(float(claimed_m) - 6.0) < 0.05
                and abs(measured_m - 3.60) < 0.05
            )
            catch_attr = (
                "caught by the salesperson in transcript 3"
                if is_t3_match
                else "caught by the salesperson via on-site measurement"
            )
            # Measurement-only: NO photo_id / NO file so SiteGate never rejects a synthetic id!
            meas_pf: dict[str, Any] = {
                "finding_id": dist_meas.get("measurement_id") or dist_meas.get("line_id") or "meas_hp_dist",
                "scene": "on_site_measurement",
                "label": f"On-site tape/laser measurement ({ts_lbl})",
                "provenance": catch_attr,
            }
            meas_obs = f"Measured {measured_m:.2f} m to {target} (\"{dist_meas.get('quote', '')}\")"
            meas_ts = dist_meas.get("ts_sec")
            meas_quote = dist_meas.get("quote", "")
        elif dist_pf is not None and dist_pf.get("measured_distance_m") is not None:
            measured_m = float(dist_pf["measured_distance_m"])
            target = (
                dist_pf.get("distance_target")
                or (dist_claim.get("normalized") or {}).get("target")
                or "neighbour's window"
            )
            meas_pf = dist_pf
            meas_obs = f"Measured {measured_m:.2f} m to {target} ({dist_pf.get('label', 'outdoor spot')})"
            meas_ts = None
            meas_quote = ""
            catch_attr = "constructed" if dist_pf.get("is_constructed") else "measured on site"
        else:
            measured_m = None
            target = "neighbour's window"
            meas_pf = {}
            meas_obs = ""
            meas_ts = None
            meas_quote = ""
            catch_attr = ""

        if claimed_m is not None and measured_m is not None:
            gap_m = abs(float(claimed_m) - measured_m)
            rel_gap = gap_m / max(0.5, float(claimed_m))
            if gap_m >= DISTANCE_GAP_MIN_METRES or rel_gap >= 0.20:
                discrepancies["hp_distance_estimate_vs_measurement"] = _make_disc(
                    rule_id="hp_distance_estimate_vs_measurement",
                    claim_key="hp_neighbour_distance",
                    severity="high",
                    impact_areas=["technical", "economics"],
                    headline=(
                        f"Heat-pump clearance ({catch_attr}): estimated ~{float(claimed_m):g} m, "
                        f"measured {measured_m:.2f} m to {target}"
                    ),
                    banner_text=(
                        f"Homeowner estimated ~{float(claimed_m):g} m to the {target}; measured distance is "
                        f"{measured_m:.2f} m ({catch_attr}) — keep the measured {measured_m:.2f} m value for "
                        f"heat-pump placement and planner acoustic check, confirm privately."
                    ),
                    why_it_matters=(
                        "Heat-pump outdoor-unit placement, sound-emission planning, and line routing require the "
                        "measured on-site distance rather than a rough homeowner estimate. Keeping the measured "
                        f"{measured_m:.2f} m value prevents a planning error or late unit relocation."
                    ),
                    confirm_privately=(
                        f"Confirm privately that the planned outdoor-unit spot is documented at {measured_m:.2f} m "
                        f"to the {target} (replacing the ~{float(claimed_m):g} m estimate in the planner handoff)."
                    ),
                    claim=dist_claim,
                    pf=meas_pf,
                    observed_value=meas_obs,
                    authoritative_value={
                        "distance_m": measured_m,
                        "unit": "m",
                        "target": target,
                        "source": "measured",
                        "supersedes_estimate_m": float(claimed_m),
                        "measurement_ts_sec": meas_ts,
                        "measurement_quote": meas_quote,
                    },
                    extra={
                        "evidence_origin": "constructed" if meas_pf.get("is_constructed") else "salesperson_catch",
                        "catch_attribution": catch_attr,
                    },
                )

    # ------------------------------------------------------------------
    # MEASUREMENT RULE 3 (caught by the salesperson in transcript 1):
    # Boiler-room / cellar clearance measurement changing buffer-tank choice.
    # Zero currency figures; never labelled "Real Contradiction"; no synthetic photo_id.
    # ------------------------------------------------------------------
    clr_meas = active_measurements.get("heating_room_clearance")
    clr_pf = next(
        (
            pf
            for pf in reversed(photo_findings)
            if pf.get("photo_usable") not in ("retake", "not_checked")
            and pf.get("scene") == "heating_room"
            and any(
                pf.get(k) is not None and pf.get(k) != "unknown"
                for k in ("door_width_cm", "ceiling_height_m", "special_lower_tank_required")
            )
        ),
        None,
    )
    if clr_meas or clr_pf:
        cn = (clr_meas.get("normalized") or {}) if clr_meas else {}
        door_w = cn.get("door_width_cm") if cn.get("door_width_cm") is not None else (clr_pf.get("door_width_cm") if clr_pf else None)
        door_h = cn.get("door_height_cm") if cn.get("door_height_cm") is not None else (clr_pf.get("door_height_cm") if clr_pf else None)
        ceil_m = cn.get("ceiling_height_m") if cn.get("ceiling_height_m") is not None else (clr_pf.get("ceiling_height_m") if clr_pf else None)
        # Missing tank height stays None (null); product-sheet default is only used when explicitly supplied and labelled "product sheet".
        measured_std_m = (
            cn.get("standard_tank_height_m")
            if cn.get("standard_tank_height_m") is not None
            else (clr_pf.get("standard_tank_height_m") if clr_pf else None)
        )
        sheet_std_m = (
            round(float(product_sheet_tank_height_m), 2)
            if (measured_std_m is None and product_sheet_tank_height_m is not None)
            else None
        )
        ref_std_m = measured_std_m if measured_std_m is not None else sheet_std_m
        std_source = (
            "measured"
            if measured_std_m is not None
            else ("product sheet" if sheet_std_m is not None else None)
        )
        special = cn.get("special_lower_tank_required")
        if special is None and clr_pf and clr_pf.get("special_lower_tank_required") == "yes":
            special = True

        tight_ceiling = ceil_m is not None and ref_std_m is not None and float(ceil_m) < float(ref_std_m)
        very_narrow_door = door_w is not None and float(door_w) < 65.0
        if tight_ceiling or special is True or very_narrow_door:
            dim_parts: list[str] = []
            if door_w is not None:
                dh_txt = f" x {int(round(float(door_h)))} cm" if door_h is not None else ""
                dim_parts.append(f"door {int(round(float(door_w)))} cm{dh_txt}")
            if ceil_m is not None:
                if (tight_ceiling or special is True) and measured_std_m is not None:
                    dim_parts.append(f"ceiling {float(ceil_m):.2f} m (normal buffer tank needs ~{float(measured_std_m):.2f} m)")
                elif (tight_ceiling or special is True) and sheet_std_m is not None:
                    dim_parts.append(f"ceiling {float(ceil_m):.2f} m (product sheet tank height {float(sheet_std_m):.2f} m)")
                else:
                    dim_parts.append(f"ceiling {float(ceil_m):.2f} m")
            dim_summary = ", ".join(dim_parts) if dim_parts else "tight boiler-room clearance"
            needs_lower_tank = bool(tight_ceiling or special is True)
            is_t1_match = (
                (ceil_m is not None and abs(float(ceil_m) - 2.02) < 0.05)
                or (door_w is not None and abs(float(door_w) - 72.0) < 1.0 and needs_lower_tank)
            )
            if clr_pf is not None and clr_pf.get("is_constructed"):
                catch_attr = "constructed"
            elif is_t1_match:
                catch_attr = "caught by the salesperson in transcript 1"
            else:
                catch_attr = "caught by the salesperson via on-site measurement"
            if needs_lower_tank:
                headline = f"Buffer-tank clearance ({catch_attr}): {dim_summary} — special lower tank required"
                banner_text = (
                    f"Measured {dim_summary} ({catch_attr}): standard buffer tank will not clear upright, "
                    "so planner must spec a special lower buffer tank — confirm privately."
                )
                obs_text = f"Measured {dim_summary}; special lower buffer tank required"
            else:
                headline = f"Boiler-room access ({catch_attr}): narrow {dim_summary} — verify tank/unit passage width"
                banner_text = (
                    f"Measured {dim_summary} ({catch_attr}): narrow access width may restrict standard tank/unit "
                    "delivery — verify passage clearance for planner, confirm privately."
                )
                obs_text = f"Measured {dim_summary}; narrow door passage requires planner check"

            # Only attach claim_evidence when a spoken measurement quote actually exists.
            # Never synthesize a quote or borrow an unrelated claim when there is no spoken measurement.
            spoken_clr_quote = str(clr_meas.get("quote") or "").strip() if clr_meas else ""
            if clr_meas and spoken_clr_quote:
                ref_claim: dict[str, Any] | None = {
                    "claim_id": clr_meas.get("measurement_id", "meas_clearance"),
                    "quote": spoken_clr_quote,
                    "context_quote": clr_meas.get("context_quote", ""),
                    "line_id": clr_meas.get("line_id"),
                    "turn_id": clr_meas.get("turn_id"),
                    "ts_sec": clr_meas.get("ts_sec"),
                    "speaker_role": clr_meas.get("speaker_role") or "unknown",
                    "value_display": dim_summary,
                }
            else:
                ref_claim = None

            if clr_pf is not None:
                ref_pf = clr_pf
            else:
                ts_lbl = f"t={clr_meas.get('ts_sec')}s" if (clr_meas and clr_meas.get("ts_sec") is not None) else "untimed"
                # Measurement-only: NO photo_id / NO file so SiteGate never rejects a synthetic id!
                ref_pf = {
                    "finding_id": (clr_meas.get("measurement_id") or clr_meas.get("line_id") or "meas_clearance") if clr_meas else "meas_clearance",
                    "scene": "heating_room",
                    "label": f"Boiler-room measurement ({ts_lbl})",
                    "provenance": catch_attr,
                }
            if measured_std_m is not None:
                why_clearance = (
                    f"The stated standard buffer tank requires ~{float(measured_std_m):.2f} m clearance; quoting a standard tank when the "
                    "room ceiling is lower or the cellar door is too narrow causes an installation-day blocker and "
                    "component change."
                )
            elif sheet_std_m is not None:
                why_clearance = (
                    f"Against the product sheet tank height ({float(sheet_std_m):.2f} m), quoting a standard tank when the "
                    "room ceiling is lower or the cellar door is too narrow causes an installation-day blocker and "
                    "component change."
                )
            else:
                why_clearance = (
                    "Quoting a standard buffer tank when the boiler-room ceiling or cellar door clearance is too tight "
                    "causes an installation-day blocker and component change."
                )
            has_room_meas = any(v is not None for v in (door_w, door_h, ceil_m))
            auth_val: dict[str, Any] = {
                "door_width_cm": door_w,
                "door_height_cm": door_h,
                "ceiling_height_m": ceil_m,
                "standard_tank_height_m": measured_std_m,
                "standard_tank_height_source": std_source,
                "special_lower_tank_required": needs_lower_tank,
                "source": (
                    "product sheet"
                    if sheet_std_m is not None
                    else ("measured" if (measured_std_m is not None or has_room_meas) else "unknown")
                ),
            }
            if sheet_std_m is not None:
                auth_val["product_sheet_tank_height_m"] = sheet_std_m
                auth_val["room_dimensions_source"] = "measured" if has_room_meas else "unknown"
            discrepancies["buffer_tank_clearance_constraint"] = _make_disc(
                rule_id="buffer_tank_clearance_constraint",
                claim_key="heating_room_clearance",
                severity="high",
                impact_areas=["technical", "economics"],
                headline=headline,
                banner_text=banner_text,
                why_it_matters=why_clearance,
                confirm_privately=(
                    "Confirm privately that the offer specifies the low-profile buffer tank with documented door and "
                    "ceiling measurements so the planner does not default to a standard-height tank."
                ),
                claim=ref_claim,
                pf=ref_pf,
                observed_value=obs_text,
                authoritative_value=auth_val,
                extra={
                    "evidence_origin": "constructed" if (clr_pf and clr_pf.get("is_constructed")) else "salesperson_catch",
                    "catch_attribution": catch_attr,
                },
            )

    # ------------------------------------------------------------------
    # 1. HEATER AGE vs NAMEPLATE
    # Oil, coal, and night-storage heaters qualify for KfW 458 speed bonus at ANY age —
    # NEVER raise an age flag for oil, coal, or night-storage heaters.
    # ------------------------------------------------------------------
    heater_pf = latest_by_scene.get("heater_nameplate")
    any_heater_pfs = all_by_scene.get("heater_nameplate") or []
    heater_age_claim = active_claims.get("heater_age")
    if heater_age_claim and (heater_pf or any_heater_pfs):
        ref_heater_pf = heater_pf or (any_heater_pfs[-1] if any_heater_pfs else None)
        kfw_age_rule = _classify_kfw_speed_bonus_age_rule(ref_heater_pf, active_claims)
        requires_20yr_bonus = kfw_age_rule == "requires_20yr"
        if kfw_age_rule != "any_age_eligible":
            effective_fuel = _resolve_effective_heater_fuel(ref_heater_pf, active_claims)
            fuel_label = "biomass" if effective_fuel == "wood_pellets" else (effective_fuel if effective_fuel != "unknown" else "gas/biomass")
            norm = heater_age_claim.get("normalized") or {}
            claimed_age = norm.get("age_years")
            claimed_year = norm.get("install_year")
            if claimed_age is None and claimed_year is not None:
                claimed_age = max(0, CURRENT_YEAR - int(claimed_year))
            if claimed_year is None and claimed_age is not None:
                claimed_year = CURRENT_YEAR - int(claimed_age)

            if heater_pf and claimed_year is not None and claimed_age is not None:
                model_desc = " ".join(x for x in (heater_pf.get("manufacturer"), heater_pf.get("model")) if x).strip()
                model_label = f" ({model_desc})" if model_desc else ""
                is_constructed = bool(heater_pf.get("is_constructed"))
                np_year = heater_pf.get("manufacture_year")
                if np_year is not None:
                    np_age = max(0, CURRENT_YEAR - int(np_year))
                    gap = abs(int(claimed_year) - int(np_year))
                    crosses_subsidy = (
                        requires_20yr_bonus
                        and ((claimed_age >= SUBSIDY_AGE_THRESHOLD_YEARS) != (np_age >= SUBSIDY_AGE_THRESHOLD_YEARS))
                    )
                    if gap >= HEATER_AGE_GAP_THRESHOLD_YEARS or crosses_subsidy:
                        impact = ["subsidy", "economics"] if requires_20yr_bonus else ["technical", "economics"]
                        subsidy_note = (
                            "This crosses the 20-year German BEG / KfW 458 climate-speed bonus threshold "
                            "(Klimageschwindigkeitsbonus — only gas and biomass heaters require >=20 years; "
                            "oil, coal, and night-storage qualify at any age; never state a subsidy outcome on site). "
                            if crosses_subsidy
                            else ""
                        )
                        banner_tail = "subsidy eligibility and economics may change" if requires_20yr_bonus else "boiler age and lifetime assumptions differ"
                        discrepancies["heater_age_vs_nameplate"] = _make_disc(
                            rule_id="heater_age_vs_nameplate",
                            claim_key="heater_age",
                            severity="high" if requires_20yr_bonus else "medium",
                            impact_areas=impact,
                            headline=f"Heater age mismatch: said ~{claimed_age} years, nameplate reads {np_year} (~{np_age} yrs)",
                            banner_text=(
                                f"Homeowner said the heater is ~{claimed_age} years old; nameplate reads "
                                f"{np_year} (~{np_age} years old{model_label}): {banner_tail}, confirm privately."
                            ),
                            why_it_matters=(
                                f"{subsidy_note}A nameplate year caps age but does not prove commissioning date; "
                                "verify against the boiler invoice or chimney-sweep protocol."
                            ),
                            confirm_privately=(
                                f"Confirm privately with the homeowner (e.g. check the boiler invoice or chimney-sweep "
                                f"protocol) whether the heater was replaced or refurbished in {np_year}."
                            ),
                            claim=heater_age_claim,
                            pf=heater_pf,
                            observed_value=f"Nameplate year {np_year} (~{np_age} yrs old){model_label}",
                            is_model_estimate=False,
                            extra={"is_constructed_example": is_constructed},
                        )
                else:
                    # Fallback to verified equipment datasheet lookup from reonic/partners.py (never model memory!)
                    lookup = model_lookups.get(heater_pf["finding_id"])
                    if lookup and lookup.get("ok") and lookup.get("year_min") and lookup.get("year_max"):
                        y_min = int(lookup["year_min"])
                        y_max = int(lookup["year_max"])
                        est_max_age = max(0, CURRENT_YEAR - y_min)
                        outside_window = (claimed_year < y_min - 3) or (claimed_year > y_max + 3)
                        crosses_subsidy = (
                            requires_20yr_bonus
                            and claimed_age >= SUBSIDY_AGE_THRESHOLD_YEARS
                            and est_max_age < SUBSIDY_AGE_THRESHOLD_YEARS
                        )
                        if outside_window or crosses_subsidy:
                            impact = ["subsidy", "economics"] if requires_20yr_bonus else ["technical", "economics"]
                            discrepancies["heater_age_vs_nameplate"] = _make_disc(
                                rule_id="heater_age_vs_nameplate",
                                claim_key="heater_age",
                                severity="high" if requires_20yr_bonus else "medium",
                                impact_areas=impact,
                                headline=(
                                    f"Heater age mismatch (datasheet estimate): said ~{claimed_age} yrs (~{claimed_year}), "
                                    f"{model_desc or 'model'} produced ~{y_min}-{y_max}"
                                ),
                                banner_text=(
                                    f"Homeowner said the heater is ~{claimed_age} years old; datasheet for "
                                    f"{model_desc or heater_pf.get('model')} lists production ~{y_min}–{y_max} (estimate) — "
                                    f"{'subsidy and economics may change' if requires_20yr_bonus else 'boiler age differs'}, confirm privately."
                                ),
                                why_it_matters=(
                                    "Based on cited equipment production years, the boiler may be younger than stated "
                                    "(production years cap age but do not prove commissioning date)."
                                    + (
                                        " For gas and biomass heaters, German BEG / KfW 458 requires >=20 years for the "
                                        "climate-speed bonus (oil, coal, and night-storage qualify at any age)."
                                        if requires_20yr_bonus
                                        else ""
                                    )
                                ),
                                confirm_privately=(
                                    "Confirm privately using the physical nameplate, boiler invoice, or chimney-sweep protocol "
                                    f"(production window {y_min}–{y_max} must be confirmed against site documents)."
                                ),
                                claim=heater_age_claim,
                                pf=heater_pf,
                                observed_value=(
                                    f"Model {model_desc or heater_pf.get('model')} production {y_min}–{y_max} "
                                    f"({lookup.get('source', 'datasheet_estimate')})"
                                ),
                                is_model_estimate=True,
                                extra={"is_constructed_example": is_constructed},
                            )
                    elif requires_20yr_bonus and (
                        heater_pf.get("type_plate_readable") == "no"
                        or (heater_pf.get("manufacture_year") is None and not heater_pf.get("model"))
                    ):
                        reason = heater_pf.get("retake_reason") or "nameplate year not readable in frame"
                        discrepancies["heater_age_nameplate_unreadable"] = _make_disc(
                            rule_id="heater_age_nameplate_unreadable",
                            claim_key="heater_age",
                            severity="high",
                            impact_areas=["subsidy", "economics"],
                            headline=f"{fuel_label.title()} boiler age unverified: said ~{claimed_age} years, nameplate year unreadable",
                            banner_text=(
                                f"Homeowner said the {fuel_label} heater is ~{claimed_age} years old; nameplate year unreadable "
                                f"({reason}): retake the nameplate or document invoice/chimney-sweep protocol, confirm privately."
                            ),
                            why_it_matters=(
                                "For gas and biomass heaters, German BEG / KfW 458 climate-speed bonus requires documented proof of "
                                ">=20 years age (oil, coal, and night-storage qualify at any age)."
                            ),
                            confirm_privately=(
                                "Confirm privately and retake a sharp, glare-free close-up of the metal nameplate "
                                "(not a hanging service tag), or photograph the boiler invoice / chimney-sweep protocol."
                            ),
                            claim=heater_age_claim,
                            pf=heater_pf,
                            observed_value=f"Nameplate year unreadable ({reason})",
                            is_model_estimate=False,
                            extra={"is_constructed_example": is_constructed},
                        )
            elif requires_20yr_bonus and (not heater_pf) and any_heater_pfs and claimed_age is not None:
                last_bad = any_heater_pfs[-1]
                reason = last_bad.get("retake_reason") or "photo marked retake / nameplate unreadable"
                discrepancies["heater_age_nameplate_unreadable"] = _make_disc(
                    rule_id="heater_age_nameplate_unreadable",
                    claim_key="heater_age",
                    severity="high",
                    impact_areas=["subsidy", "economics"],
                    headline=f"{fuel_label.title()} boiler age unverified: said ~{claimed_age} years, nameplate photo needs retake",
                    banner_text=(
                        f"Homeowner said the {fuel_label} heater is ~{claimed_age} years old; nameplate year unreadable "
                        f"({reason}): retake the nameplate before leaving, confirm privately."
                    ),
                    why_it_matters=(
                        "For gas and biomass heaters, German BEG / KfW 458 climate-speed bonus requires documented proof of "
                        ">=20 years age (oil, coal, and night-storage qualify at any age)."
                    ),
                    confirm_privately=(
                        "Confirm privately and retake a sharp, well-lit photo of the boiler nameplate, or ask "
                        "to photograph the original invoice / chimney-sweep protocol."
                    ),
                    claim=heater_age_claim,
                    pf=last_bad,
                    observed_value=f"Nameplate unreadable / retake ({reason})",
                    is_model_estimate=False,
                    extra={"is_constructed_example": bool(last_bad.get("is_constructed"))},
                )

    # 2. HEATER FUEL vs NAMEPLATE
    heater_fuel_claim = active_claims.get("heater_fuel")
    if heater_pf and heater_fuel_claim:
        claimed_fuel = _norm_fuel((heater_fuel_claim.get("normalized") or {}).get("fuel"))
        photo_fuel = heater_pf.get("heater_fuel", "unknown")
        if claimed_fuel != "unknown" and photo_fuel != "unknown" and claimed_fuel != photo_fuel:
            discrepancies["heater_fuel_mismatch"] = _make_disc(
                rule_id="heater_fuel_mismatch",
                claim_key="heater_fuel",
                severity="high",
                impact_areas=["subsidy", "economics", "technical"],
                headline=f"Heater fuel mismatch: said {claimed_fuel}, nameplate indicates {photo_fuel}",
                banner_text=(
                    f"Homeowner mentioned {claimed_fuel} heating; nameplate photo indicates {photo_fuel} — "
                    "subsidy rules, tank disposal, and offer pricing differ, confirm privately."
                ),
                why_it_matters=(
                    "Oil vs gas vs electric systems have different decommissioning work (e.g. oil tank removal), "
                    "German subsidy rules, and annual baseline fuel cost calculations."
                ),
                confirm_privately=(
                    "Confirm privately which fuel the current heating system uses and whether any old oil/gas "
                    "connection or tank remains on site."
                ),
                claim=heater_fuel_claim,
                pf=heater_pf,
                observed_value=f"Nameplate fuel: {photo_fuel}",
            )

    # 2b. HEATER POWER RATING (kW) vs NAMEPLATE
    heater_power_claim = active_claims.get("heater_power")
    heater_power_meas = active_measurements.get("heater_power")
    power_source: dict[str, Any] | None = None
    if heater_power_claim and heater_power_meas:
        c_ts = heater_power_claim.get("ts_sec")
        m_ts = heater_power_meas.get("ts_sec")
        if c_ts is not None and m_ts is not None:
            power_source = heater_power_meas if float(m_ts) >= float(c_ts) else heater_power_claim
        else:
            power_source = heater_power_meas
    else:
        power_source = heater_power_meas or heater_power_claim

    if heater_pf and power_source:
        claimed_kw = _parse_float((power_source.get("normalized") or {}).get("power_kw"), 1.0, 500.0)
        photo_kw = _parse_float(heater_pf.get("rated_output_kw"), 1.0, 500.0)
        if claimed_kw is not None and photo_kw is not None:
            diff_kw = abs(claimed_kw - photo_kw)
            rel_diff = diff_kw / max(claimed_kw, photo_kw)
            if diff_kw > HEATER_POWER_ABS_TOLERANCE_KW and rel_diff > HEATER_POWER_REL_TOLERANCE:
                discrepancies["heater_power_mismatch"] = _make_disc(
                    rule_id="heater_power_mismatch",
                    claim_key="heater_power",
                    severity="high",
                    impact_areas=["technical", "economics"],
                    headline=(
                        f"Heater rated heat output mismatch: said {claimed_kw:g} kW, "
                        f"nameplate reads {photo_kw:g} kW"
                    ),
                    banner_text=(
                        f"Visit statement noted rated heat output of {claimed_kw:g} kW; "
                        f"nameplate photo reads {photo_kw:g} kW. Confirm the existing boiler rating before sizing."
                    ),
                    why_it_matters=(
                        "Rated heat output printed on the existing boiler nameplate differs from the spoken figure "
                        f"(tolerance: max({HEATER_POWER_ABS_TOLERANCE_KW:g} kW, {int(HEATER_POWER_REL_TOLERANCE * 100)}%)). "
                        "Confirm the equipment rating so the planner has accurate existing-boiler data separate from building heat load."
                    ),
                    confirm_privately=(
                        f"Confirm privately that the photographed nameplate ({photo_kw:g} kW) belongs to the boiler "
                        f"being replaced and update the recorded rated heat output from {claimed_kw:g} kW."
                    ),
                    claim=power_source,
                    pf=heater_pf,
                    observed_value=f"Nameplate rated heat output: {photo_kw:g} kW",
                    authoritative_value={
                        "said_kw": claimed_kw,
                        "seen_kw": photo_kw,
                        "unit": "kW",
                        "tolerance_abs_kw": HEATER_POWER_ABS_TOLERANCE_KW,
                        "tolerance_rel": HEATER_POWER_REL_TOLERANCE,
                    },
                )

    # ------------------------------------------------------------------
    # EVIDENCE-GAP RULE 2 (forgotten second active meter, e.g. attic in T1):
    # Counts distinct identified meters, never raw photo count.
    # ------------------------------------------------------------------
    cab_claim_any = active_claims.get("meter_cabinet_status")
    meter_meas = active_measurements.get("meter_active_count")
    prior_single_meter = next(
        (
            c
            for c in claim_history
            if c.get("claim_key") == "meter_cabinet_status"
            and (c.get("normalized") or {}).get("meter_count") == 1
        ),
        None,
    )
    if cab_claim_any or meter_meas:
        cab_norm_any = (cab_claim_any.get("normalized") or {}) if cab_claim_any else {}
        claimed_meters = cab_norm_any.get("meter_count")
        meas_meters = (meter_meas.get("normalized") or {}).get("active_meter_count") if meter_meas else None
        extra_loc = str(cab_norm_any.get("additional_meter_location") or "").strip()
        effective_meters = max(
            int(claimed_meters) if claimed_meters is not None else 0,
            int(meas_meters) if meas_meters is not None else 0,
            2 if extra_loc else 0,
        )
        if effective_meters >= 2:
            target_meters = effective_meters
            meter_cov = _summarize_identified_meters(usable_meter_photos, target_meters, extra_loc)
            identified_meters = meter_cov["identified_meters"]
            photo_count = meter_cov["photo_count"]

            revised_from_one = (
                prior_single_meter is not None
                and cab_claim_any is not None
                and prior_single_meter.get("claim_id") != cab_claim_any.get("claim_id")
            )

            if not meter_cov["resolved"]:
                loc_phrase = f" ({extra_loc})" if extra_loc else ""
                if usable_meter_photos:
                    ref_pf = usable_meter_photos[-1]
                else:
                    # No meter photo yet: omit photo_id/file so SiteGate never rejects a synthetic id.
                    ref_pf = {
                        "finding_id": "none_captured",
                        "scene": "meter_cabinet",
                        "label": "Captured meter photos",
                    }
                if identified_meters == 0:
                    photo_obs = (
                        f"0 identified meters captured yet; all {target_meters} active meters "
                        f"(including{loc_phrase or ' second meter'}) must be photographed"
                    )
                elif identified_meters >= target_meters and not meter_cov["additional_location_covered"]:
                    photo_obs = (
                        f"{identified_meters} meter(s) seen across {photo_count} cabinet photo(s), but "
                        f"second meter{loc_phrase} coverage is unresolved (no distinct meter ID or confirmed{loc_phrase} location)"
                    )
                elif photo_count > identified_meters:
                    photo_obs = (
                        f"Only {identified_meters} identified meter across {photo_count} cabinet photos "
                        f"(latest: {ref_pf.get('photo_id') or ref_pf.get('label')}; no distinct meter ID or confirmed{loc_phrase} location); "
                        f"second active meter{loc_phrase} not confirmed"
                    )
                else:
                    photo_obs = (
                        f"Only {identified_meters} identified meter photographed so far (latest: {ref_pf.get('photo_id') or ref_pf.get('label')}); "
                        f"second active meter{loc_phrase} not photographed"
                    )
                revision_prefix = (
                    f"Homeowner initially said 1 active meter (\"{prior_single_meter.get('quote', '')}\"), then remembered a second active meter{loc_phrase}; "
                    if revised_from_one and prior_single_meter is not None
                    else f"Homeowner mentioned a second active meter{loc_phrase}; "
                )
                ref_claim = cab_claim_any or {
                    "claim_id": meter_meas.get("measurement_id", "meas_meter") if meter_meas else "meas_meter",
                    "quote": meter_meas.get("quote", "") if meter_meas else "",
                    "context_quote": meter_meas.get("context_quote", "") if meter_meas else "",
                    "line_id": meter_meas.get("line_id") if meter_meas else None,
                    "turn_id": meter_meas.get("turn_id") if meter_meas else None,
                    "ts_sec": meter_meas.get("ts_sec") if meter_meas else None,
                    "speaker_role": (meter_meas.get("speaker_role") or "unknown") if meter_meas else "unknown",
                    "value_display": f"{target_meters} active meters",
                }
                extra_fields: dict[str, Any] = {
                    "forgotten_meter_revision": revised_from_one,
                    "evidence_origin": "evidence_gap",
                }
                if revised_from_one and prior_single_meter is not None:
                    extra_fields["prior_claim_evidence"] = _claim_ev(prior_single_meter)
                headline_detail = (
                    f"{extra_loc} meter coverage unresolved"
                    if identified_meters >= target_meters and not meter_cov["additional_location_covered"]
                    else f"only {identified_meters} of {target_meters} identified meters photographed"
                )
                discrepancies["additional_meter_not_photographed"] = _make_disc(
                    rule_id="additional_meter_not_photographed",
                    claim_key="meter_cabinet_status",
                    severity="high",
                    impact_areas=["economics", "technical", "safety"],
                    headline=f"Second active meter{loc_phrase}: {headline_detail}",
                    banner_text=(
                        f"{revision_prefix}only {identified_meters} identified meter(s) verified so far "
                        f"(across {photo_count} cabinet photo(s); {extra_loc or 'second meter'} unresolved) — "
                        "meter merging, grid registration, and electrical scope depend on photographing the second meter, confirm privately."
                    ),
                    why_it_matters=(
                        "A forgotten second active electricity meter (such as an attic flat or granny flat) changes "
                        "grid-operator registration, meter-merging decisions, and electrical scope. Leaving without "
                        "photographing both distinct meters risks a return trip."
                    ),
                    confirm_privately=(
                        f"Confirm privately where the second active meter{loc_phrase} is located, whether the meters will be merged, "
                        "and photograph its cabinet, fuses, and meter number before leaving (without opening closed covers)."
                    ),
                    claim=ref_claim,
                    pf=ref_pf,
                    observed_value=photo_obs,
                    authoritative_value={
                        "active_meter_count": target_meters,
                        "additional_meter_location": extra_loc or None,
                        "revised_from_one": revised_from_one,
                        "identified_meters": identified_meters,
                        "photographed_meters": identified_meters,
                        "meter_photo_count": photo_count,
                        "identified_meter_ids": meter_cov["identified_meter_ids"],
                        "confirmed_meter_locations": meter_cov["confirmed_locations"],
                        "additional_location_covered": meter_cov["additional_location_covered"],
                    },
                    extra=extra_fields,
                )

    # 3. METER CABINET & ELECTRICS AGE vs METER CABINET PHOTO
    cabinet_pf = latest_by_scene.get("meter_cabinet")
    if cabinet_pf:
        fuse_claim = active_claims.get("fuse_situation")
        if fuse_claim:
            claimed_fuse = str((fuse_claim.get("normalized") or {}).get("fuse_type") or "unknown").lower()
            photo_fuse = cabinet_pf.get("fuse_type", "unknown")
            if (
                claimed_fuse == "automatic"
                and photo_fuse in ("screw-in", "both")
            ) or (
                claimed_fuse == "screw-in"
                and photo_fuse == "automatic"
            ):
                discrepancies["fuse_type_mismatch"] = _make_disc(
                    rule_id="fuse_type_mismatch",
                    claim_key="fuse_situation",
                    severity="high",
                    impact_areas=["safety", "economics"],
                    headline=f"Fuse type mismatch: said {claimed_fuse}, cabinet photo shows {photo_fuse}",
                    banner_text=(
                        f"Homeowner said fuses are {claimed_fuse}; meter cabinet photo shows {photo_fuse} fuses — "
                        "electrical rework likely needed (electrician to confirm), confirm privately."
                    ),
                    why_it_matters=(
                        "Screw-in Diazed/Neozed fuses often indicate an older distribution board that may require "
                        "modernization or cabinet replacement before adding PV, a battery, or a heat pump."
                    ),
                    confirm_privately=(
                        "Confirm privately whether there is another newer sub-distribution board, leave closed covers "
                        "untouched, and flag the photo for the licensed electrician."
                    ),
                    claim=fuse_claim,
                    pf=cabinet_pf,
                    observed_value=f"Fuse type: {photo_fuse}",
                )

        cab_claim = active_claims.get("meter_cabinet_status")
        if cab_claim:
            cab_norm = cab_claim.get("normalized") or {}
            if cab_norm.get("free_slot") is True and cabinet_pf.get("free_meter_slot") == "no":
                discrepancies["free_meter_slot_mismatch"] = _make_disc(
                    rule_id="free_meter_slot_mismatch",
                    claim_key="meter_cabinet_status",
                    severity="medium",
                    impact_areas=["economics", "technical"],
                    headline="Meter space mismatch: homeowner expected free space, cabinet photo shows no free slot",
                    banner_text=(
                        "Homeowner mentioned spare space in the meter cabinet; photo shows no free meter bay/DIN rail — "
                        "cabinet expansion or replacement likely (electrician to confirm), confirm privately."
                    ),
                    why_it_matters=(
                        "A packed meter cabinet without spare DIN-rail or meter space can add significant electrical "
                        "upgrade work that must be included in the offer."
                    ),
                    confirm_privately=(
                        "Confirm privately if there is a second distribution cabinet and have the electrician "
                        "confirm whether an expansion or replacement cabinet is required."
                    ),
                    claim=cab_claim,
                    pf=cabinet_pf,
                    observed_value="Free meter slot: no",
                )

            claims_modern_cab = (
                cab_norm.get("modernized") is True
                or cab_norm.get("replacement_expected") is False
                or (cab_norm.get("year") is not None and int(cab_norm["year"]) >= 2012)
                or (cab_norm.get("age_years") is not None and int(cab_norm["age_years"]) <= 14)
            )
            if claims_modern_cab and cabinet_pf.get("replacement_likely") == "yes":
                cues = ", ".join(cabinet_pf.get("age_cues") or []) or "obsolete cabinet cues"
                discrepancies["meter_cabinet_vs_claim"] = _make_disc(
                    rule_id="meter_cabinet_vs_claim",
                    claim_key="meter_cabinet_status",
                    severity="high",
                    impact_areas=["economics", "safety", "technical"],
                    headline="Meter cabinet condition mismatch: described as modern/OK, photo flags likely replacement",
                    banner_text=(
                        f"Homeowner described the meter cabinet as modern/adequate; photo shows {cues} "
                        "(replacement likely, electrician to confirm) — offer scope may change, confirm privately."
                    ),
                    why_it_matters=(
                        "An unexpected meter-cabinet replacement is one of the largest unbudgeted installation surprises "
                        "on PV and heat-pump projects and should be verified before quoting."
                    ),
                    confirm_privately=(
                        "Confirm privately when the electrical work was done (e.g. if only sockets/sub-panel were "
                        "updated, not the main meter cabinet), leave closed covers untouched, and route the photo to the electrician."
                    ),
                    claim=cab_claim,
                    pf=cabinet_pf,
                    observed_value=f"Replacement likely ({cues})",
                )

        elec_claim = active_claims.get("electrics_age")
        if elec_claim and "meter_cabinet_vs_claim" not in discrepancies:
            e_norm = elec_claim.get("normalized") or {}
            claims_recent_elec = (
                e_norm.get("modernized") is True
                or (e_norm.get("year") is not None and int(e_norm["year"]) >= 2012)
                or (e_norm.get("age_years") is not None and int(e_norm["age_years"]) <= 14)
            )
            if claims_recent_elec and (
                cabinet_pf.get("replacement_likely") == "yes"
                or cabinet_pf.get("fuse_type") in ("screw-in", "both")
            ):
                cues = ", ".join(cabinet_pf.get("age_cues") or []) or f"fuse type {cabinet_pf.get('fuse_type')}"
                discrepancies["electrics_age_vs_cabinet"] = _make_disc(
                    rule_id="electrics_age_vs_cabinet",
                    claim_key="electrics_age",
                    severity="high",
                    impact_areas=["economics", "safety"],
                    headline="Electrics age mismatch: said recently modernized, meter cabinet shows older hardware",
                    banner_text=(
                        f"Homeowner said electrics were updated recently; meter cabinet photo shows {cues} "
                        "(replacement likely, electrician to confirm) — confirm privately."
                    ),
                    why_it_matters=(
                        "Partial interior rewiring sometimes leaves the main meter board untouched; quoting without "
                        "including a main cabinet upgrade creates a costly surprise on installation day."
                    ),
                    confirm_privately=(
                        "Confirm privately whether the recent electrical work covered the main meter cabinet or only "
                        "interior circuits, leave closed covers untouched, and flag for the licensed electrician."
                    ),
                    claim=elec_claim,
                    pf=cabinet_pf,
                    observed_value=f"Cabinet photo: {cues}",
                )

    # 4. ROOF ASBESTOS / TILE TYPE vs ROOF PHOTO
    roof_pf = latest_by_scene.get("roof")
    if roof_pf:
        roof_type_claim = active_claims.get("roof_type")
        roof_age_claim = active_claims.get("roof_age")
        roof_claims_asbestos = bool(
            roof_type_claim
            and (
                (roof_type_claim.get("normalized") or {}).get("asbestos_risk") is True
                or _norm_roof_material((roof_type_claim.get("normalized") or {}).get("material")) == "corrugated_fibre_cement"
            )
        )
        if roof_pf.get("asbestos_risk") == "yes" and (roof_type_claim or roof_age_claim) and not roof_claims_asbestos:
            ref_claim = roof_type_claim or roof_age_claim
            assert ref_claim is not None
            spoken_quote = str(ref_claim.get("quote") or "").strip()
            speaker_role = str(ref_claim.get("speaker_role") or "unknown").strip().lower()
            if spoken_quote:
                speaker_prefix = "Homeowner said" if speaker_role == "homeowner" else "Quoted in visit"
                roof_banner = (
                    f'{speaker_prefix} "{spoken_quote}"; roof photo shows corrugated fibre-cement '
                    "(possible asbestos) - safety & mounting feasibility affected."
                )
            else:
                roof_banner = (
                    "Roof photo shows corrugated fibre-cement (possible asbestos) - "
                    "safety & mounting feasibility affected."
                )
            discrepancies["roof_asbestos_warning"] = _make_disc(
                rule_id="roof_asbestos_warning",
                claim_key=ref_claim["claim_key"],
                severity="high",
                impact_areas=["safety", "economics"],
                headline="Roof material safety flag: photo indicates possible asbestos / fibre-cement sheets",
                banner_text=roof_banner,
                why_it_matters=(
                    "Older corrugated fibre-cement roofs may contain asbestos; drilling or mounting PV on suspected "
                    "asbestos requires specialist assessment or roof remediation first - planner to check the applicable rule."
                ),
                confirm_privately=(
                    "Confirm privately when the roof covering was installed and whether an asbestos-free certificate "
                    "or renovation invoice exists before quoting PV mounting."
                ),
                claim=ref_claim,
                pf=roof_pf,
                observed_value="Roof photo: corrugated fibre-cement / possible asbestos",
            )
        elif roof_type_claim:
            claimed_mat = _norm_roof_material((roof_type_claim.get("normalized") or {}).get("material"))
            photo_mat = roof_pf.get("tile_type", "unknown")
            # "other" is the photo check saying it could not name the tile, not a tile it saw.
            # An asbestos-suspected roof photo agrees with a homeowner who said corrugated fibre-cement.
            said_and_seen_agree = claimed_mat == "corrugated_fibre_cement" and roof_pf.get("asbestos_risk") == "yes"
            if (
                claimed_mat not in ("unknown", "other")
                and photo_mat not in ("unknown", "other")
                and claimed_mat != photo_mat
                and not said_and_seen_agree
            ):
                discrepancies["roof_tile_mismatch"] = _make_disc(
                    rule_id="roof_tile_mismatch",
                    claim_key="roof_type",
                    severity="medium",
                    impact_areas=["economics", "technical"],
                    headline=f"Roof tile mismatch: said {claimed_mat.replace('_', ' ')}, photo shows {photo_mat.replace('_', ' ')}",
                    banner_text=(
                        f"Homeowner mentioned {claimed_mat.replace('_', ' ')} tiles; roof photo looks like "
                        f"{photo_mat.replace('_', ' ')} — mounting hardware and labor differ, confirm privately."
                    ),
                    why_it_matters=(
                        "Roof tile type (e.g. beaver tail vs Frankfurt pan tile vs slate) determines roof hooks, "
                        "installation time, and spare-tile requirements."
                    ),
                    confirm_privately=(
                        "Confirm privately using a close-up roof tile photo (or spare tiles in the garage/attic) "
                        "so the planner specs the right mounting hooks."
                    ),
                    claim=roof_type_claim,
                    pf=roof_pf,
                    observed_value=f"Tile type: {photo_mat.replace('_', ' ')}",
                )

    # 5. BATTERY WISH vs BATTERY STORAGE SPACE PHOTO
    batt_pf = latest_by_scene.get("battery_spot")
    batt_claim = active_claims.get("battery_wish")
    if batt_pf and batt_claim:
        b_norm = batt_claim.get("normalized") or {}
        if b_norm.get("wants_battery") is True and (
            batt_pf.get("space_adequate") == "no" or batt_pf.get("stacking_possible") == "no"
        ):
            reason = batt_pf.get("access_constraints") or "insufficient floor/wall clearance"
            discrepancies["battery_space_mismatch"] = _make_disc(
                rule_id="battery_space_mismatch",
                claim_key="battery_wish",
                severity="high",
                impact_areas=["technical", "economics"],
                headline="Battery space constraint: homeowner wants battery, photo shows tight space/access",
                banner_text=(
                    f"Homeowner wants battery storage; storage spot photo flags space/stacking constraints ({reason}) — "
                    "alternative location or smaller stack may be needed, confirm privately."
                ),
                why_it_matters=(
                    "Battery stacks require clearance, load-bearing floor/wall space, and passage width; catching "
                    "space limits on site avoids a second measuring trip."
                ),
                confirm_privately=(
                    "Confirm privately whether an alternate wall or cellar room is available and take quick "
                    "clearance measurements before leaving."
                ),
                claim=batt_claim,
                pf=batt_pf,
                observed_value=f"Battery spot space adequate: {batt_pf.get('space_adequate')} ({reason})",
            )

    # 6. SOLAR THERMAL / EXISTING PV vs ROOF PHOTO
    if roof_pf:
        hw_claim = active_claims.get("hot_water_supply")
        if hw_claim:
            st = (hw_claim.get("normalized") or {}).get("solar_thermal")
            vis = roof_pf.get("solar_thermal_visible")
            if (st is False and vis == "yes") or (st is True and vis == "no"):
                discrepancies["solar_thermal_mismatch"] = _make_disc(
                    rule_id="solar_thermal_mismatch",
                    claim_key="hot_water_supply",
                    severity="medium",
                    impact_areas=["technical", "economics"],
                    headline="Solar thermal mismatch between conversation and roof photo",
                    banner_text=(
                        f"Homeowner said solar thermal={'yes' if st else 'no'}; roof photo indicates "
                        f"solar thermal visible={vis} — usable roof area and hydraulic plan affected, confirm privately."
                    ),
                    why_it_matters=(
                        "Existing solar thermal collectors occupy south-facing roof area and affect whether to "
                        "integrate or remove them when installing PV and a heat pump."
                    ),
                    confirm_privately=(
                        "Confirm privately whether the collectors on the roof are active solar thermal panels "
                        "and if the homeowner plans to keep or remove them."
                    ),
                    claim=hw_claim,
                    pf=roof_pf,
                    observed_value=f"Solar thermal visible: {vis}",
                )

        pv_claim = active_claims.get("pv_wish")
        if pv_claim:
            ex_pv = (pv_claim.get("normalized") or {}).get("existing_pv")
            vis_pv = roof_pf.get("existing_pv_visible")
            if (ex_pv is False and vis_pv == "yes") or (ex_pv is True and vis_pv == "no"):
                discrepancies["existing_pv_mismatch"] = _make_disc(
                    rule_id="existing_pv_mismatch",
                    claim_key="pv_wish",
                    severity="medium",
                    impact_areas=["technical", "economics"],
                    headline="Existing PV mismatch between conversation and roof photo",
                    banner_text=(
                        f"Homeowner stated existing PV={'yes' if ex_pv else 'no'}; roof photo shows "
                        f"existing PV={vis_pv} — grid registration and inverter plan affected, confirm privately."
                    ),
                    why_it_matters=(
                        "Existing PV or balcony solar changes grid-operator registration, meter merging, and "
                        "available roof area."
                    ),
                    confirm_privately=(
                        "Confirm privately whether there is an existing PV or balcony solar system on the property."
                    ),
                    claim=pv_claim,
                    pf=roof_pf,
                    observed_value=f"Existing PV visible: {vis_pv}",
                )

    # 7. HOT WATER STORAGE TANK vs HEATING ROOM / DHW PHOTO (both directions)
    hroom_pf = next(
        (
            pf
            for pf in reversed(all_by_scene.get("heating_room") or [])
            if pf.get("photo_usable") not in ("retake", "not_checked")
            and (
                pf.get("hot_water_tank_visible") in ("yes", "no")
                or pf.get("instantaneous_heater_visible") in ("yes", "no")
            )
        ),
        latest_by_scene.get("heating_room"),
    )
    hw_claim = active_claims.get("hot_water_supply")
    if hroom_pf and hw_claim:
        hw_norm = hw_claim.get("normalized") or {}
        has_tank = hw_norm.get("has_storage_tank")
        is_inst = hw_norm.get("instantaneous")
        vis_tank = hroom_pf.get("hot_water_tank_visible")
        vis_inst = hroom_pf.get("instantaneous_heater_visible")
        unit_label = str(hroom_pf.get("hot_water_unit_label") or "").strip()

        says_no_tank = (has_tank is False) or (has_tank is None and is_inst is True)
        says_has_tank = has_tank is True
        sees_tank = vis_tank == "yes"
        sees_no_tank_inst = (vis_tank == "no") or (vis_inst == "yes" and vis_tank != "yes")

        if says_no_tank and sees_tank:
            discrepancies["hot_water_tank_mismatch"] = _make_disc(
                rule_id="hot_water_tank_mismatch",
                claim_key="hot_water_supply",
                severity="medium",
                impact_areas=["technical", "economics"],
                headline="Hot-water setup check: conversation noted no storage tank, photo shows a hot-water storage tank",
                banner_text=(
                    "Conversation noted an instantaneous heater or no storage tank, while the photo shows "
                    "a hot-water storage tank. Check hot-water setup for heat-pump sizing."
                ),
                why_it_matters=(
                    "Whether an existing hot-water cylinder can be reused or a new tank must be added directly "
                    "affects heat-pump offer scope and boiler-room footprint."
                ),
                confirm_privately=(
                    "Confirm privately whether the cylinder shown in the photo is a domestic hot-water tank "
                    "or a buffer tank and whether it is still in use."
                ),
                claim=hw_claim,
                pf=hroom_pf,
                observed_value="Hot-water storage tank visible in photo",
            )
        elif says_has_tank and sees_no_tank_inst:
            seen_phrase = f"a {unit_label} and no storage tank visible" if unit_label else "no hot-water storage tank visible"
            obs_phrase = f"{unit_label} visible (no storage tank)" if unit_label else "No hot-water storage tank visible"
            discrepancies["hot_water_tank_mismatch"] = _make_disc(
                rule_id="hot_water_tank_mismatch",
                claim_key="hot_water_supply",
                severity="high",
                impact_areas=["technical", "economics"],
                headline=f"Hot-water setup check: conversation noted a hot-water tank, photo shows {seen_phrase}",
                banner_text=(
                    f"Conversation noted a hot-water storage tank, while the photo shows {seen_phrase}. "
                    "Check whether a separate storage tank exists elsewhere before sizing the heat pump."
                ),
                why_it_matters=(
                    "Decentralized instantaneous electric water heating versus a central hot-water storage tank "
                    "changes heat-pump domestic hot-water integration, tank sizing, and pipework scope."
                ),
                confirm_privately=(
                    "Confirm privately whether hot water is supplied only by instantaneous heaters or whether "
                    "a separate storage tank is installed in another room."
                ),
                claim=hw_claim,
                pf=hroom_pf,
                observed_value=obs_phrase,
            )

    # 8. EXISTING HEAT PUMP OUTDOOR UNIT CLAIM vs EMPTY PLANNED OUTDOOR SPOT PHOTO
    outdoor_pf = latest_by_scene.get("outdoor_unit_spot")
    ht_claim = active_claims.get("heater_type")
    if outdoor_pf and ht_claim:
        ht_norm = ht_claim.get("normalized") or {}
        claims_existing_hp_outside = (
            str(ht_norm.get("type") or "").strip().lower() == "heat_pump"
            and (
                ht_norm.get("already_installed_outside") is True
                or bool(re.search(r"\b(?:already|existing|installed)\b", str(ht_claim.get("quote") or ""), re.IGNORECASE))
            )
        )
        if claims_existing_hp_outside and outdoor_pf.get("outdoor_unit_present") == "no":
            discrepancies["heat_pump_outdoor_unit_mismatch"] = _make_disc(
                rule_id="heat_pump_outdoor_unit_mismatch",
                claim_key="heater_type",
                severity="high",
                impact_areas=["technical", "economics"],
                headline="Outdoor heat pump mismatch: conversation mentions an existing unit outside, photo shows an empty planned spot",
                banner_text=(
                    "Homeowner mentioned an existing heat pump outdoor unit outside; outdoor location photo shows "
                    "an empty planned footprint with no outdoor unit visible — confirm privately."
                ),
                why_it_matters=(
                    "Whether an outdoor heat pump unit is already installed or only planned changes equipment scope, "
                    "hydraulic routing, and electrical sizing."
                ),
                confirm_privately=(
                    "Confirm privately whether an outdoor heat pump unit is installed on another side of the house "
                    "or whether this staked spot is for a planned new unit."
                ),
                claim=ht_claim,
                pf=outdoor_pf,
                observed_value="Outdoor location photo: empty planned footprint (no outdoor unit visible)",
            )

    return list(discrepancies.values())
