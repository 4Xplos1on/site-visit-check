"""Conflict-free unified fast_nudge_v2 prompt builder and deterministic post-processor.

Merges three validated workstreams into one drop-in-ready module:
1. Matej's measured fast_nudge_v2 framing, usability, orientation, and 12-slot rules
   (4/4 blind cabinet retakes, 11/12 useless-photo hints, 0/29 false retakes,
   6/6 off-domain quiet receipts, 86.1% exact / 100% acceptable slot accuracy across
   216 live gemini-4-hydrogen calls).
2. agy-agent-3's heating_nameplate + service_paper_not_nameplate + manufacture_year /
   manufacturer / heater_model / fuel_type / nameplate_document_type capture rules.
3. Council #21's capture_medium guard ("in_situ_site_photo" | "brochure_or_printout" |
   "screen_or_tablet" | "unclear") so brochures, printouts, and tablet/monitor screens
   never bind as installed house facts.

Zero em dashes, zero EUR figures, zero hardcoded secrets, compatible with
reonic.pipeline.fast_nudge_to_photo_triage without requiring pipeline edits.
"""
from __future__ import annotations

import datetime
import math
import os
import re
from typing import Any, Dict, List, Optional, Tuple

VISION_MODEL = os.environ.get("REONIC_VISION_MODEL", "gemini-4-hydrogen")

SITE_CATEGORIES = frozenset(
    {
        "meter_cabinet",
        "hak",
        "roof",
        "roof_tile",
        "scaffolding",
        "solar_thermal",
        "heating",
        "heating_nameplate",
        "indoor_hp_location",
        "outdoor_hp_location",
        "wall_penetration_inside",
        "wall_penetration_outside",
    }
)

_CATEGORY_ALIASES: Dict[str, str] = {
    "hak_connection_box": "hak",
    "roof_surface": "roof",
    "heating_system": "heating",
    "meter_180": "meter_cabinet",
}

VALID_CAPTURE_MEDIA: Tuple[str, ...] = (
    "in_situ_site_photo",
    "brochure_or_printout",
    "screen_or_tablet",
    "unclear",
)

NON_IN_SITU_MEDIA = frozenset({"brochure_or_printout", "screen_or_tablet"})

_CAPTURE_MEDIUM_ALIASES: Dict[str, str] = {
    "in_situ_site_photo": "in_situ_site_photo",
    "in_situ": "in_situ_site_photo",
    "site_photo": "in_situ_site_photo",
    "real_site_photo": "in_situ_site_photo",
    "brochure_or_printout": "brochure_or_printout",
    "brochure": "brochure_or_printout",
    "printout": "brochure_or_printout",
    "printed_brochure": "brochure_or_printout",
    "catalog": "brochure_or_printout",
    "catalogue": "brochure_or_printout",
    "flyer": "brochure_or_printout",
    "datasheet": "brochure_or_printout",
    "screen_or_tablet": "screen_or_tablet",
    "screen": "screen_or_tablet",
    "tablet": "screen_or_tablet",
    "monitor": "screen_or_tablet",
    "phone_screen": "screen_or_tablet",
    "laptop_screen": "screen_or_tablet",
    "screenshot": "screen_or_tablet",
    "photo_of_screen": "screen_or_tablet",
    "unclear": "unclear",
    "unknown": "unclear",
}

VALID_TILE_TYPES = frozenset(
    {
        "Beaver tail",
        "Flat tile",
        "Pantile",
        "Frankfurt pan tile",
        "Other",
    }
)

VALID_SITE_HAZARDS = frozenset(
    {
        "asbestos_suspected",
        "wooden_meter_board",
        "porcelain_screw_fuses",
        "closed_nar_cover",
        "closed_hak_cover",
        "exposed_live_hak",
        "legacy_ferraris_meter",
        "tight_main_fuse_3x35a",
        "cracked_beaver_tail_tiles",
        "overhead_power_lines",
        "existing_solar_thermal",
        "oil_tanks_disposal",
        "kitchen_cupboard_no_hp_space",
        "narrow_neighbor_alley_noise",
        "r290_basement_window_zone",
        "core_drill_pipe_electrical_risk",
        "scaffolding_blocked",
        "room_clutter_fire_risk",
    }
)

_FIXABLE_CAMERA_ISSUES = frozenset(
    {
        "too_zoomed_in",
        "dark",
        "blur",
        "finger_obstruction",
        "flash_glare",
        "rotated",
        "obstructed",
    }
)

_CLOSED_OR_LEGACY_HAZARDS = frozenset(
    {
        "closed_nar_cover",
        "closed_hak_cover",
        "wooden_meter_board",
        "porcelain_screw_fuses",
        "exposed_live_hak",
    }
)

_NAMEPLATE_DOC_ALIASES: Dict[str, str] = {
    "manufacturer_nameplate": "manufacturer_nameplate",
    "nameplate": "manufacturer_nameplate",
    "rating_plate": "manufacturer_nameplate",
    "typenschild": "manufacturer_nameplate",
    "service_paper_or_sticker": "service_paper_or_sticker",
    "service_paper": "service_paper_or_sticker",
    "service_slip": "service_paper_or_sticker",
    "inspection_sticker": "service_paper_or_sticker",
    "chimney_sweep_card": "service_paper_or_sticker",
    "maintenance_slip": "service_paper_or_sticker",
    "other": "other",
}

_FUEL_NORM_MAP: Dict[str, str] = {
    "gas": "gas",
    "erdgas": "gas",
    "natural_gas": "gas",
    "natural gas": "gas",
    "lpg": "gas",
    "oil": "oil",
    "heizoel": "oil",
    "heizöl": "oil",
    "heating_oil": "oil",
    "heating oil": "oil",
    "heat_pump": "heat_pump",
    "heat pump": "heat_pump",
    "wärmepumpe": "heat_pump",
    "wood_pellets": "wood_pellets",
    "pellets": "wood_pellets",
    "pellet": "wood_pellets",
    "biomass": "wood_pellets",
    "district": "district",
    "fernwärme": "district",
    "electric": "electric",
    "night_storage": "night_storage",
}

_VALID_YEAR_RE = re.compile(r"^\s*(19[5-9]\d|20[0-2]\d)\s*$")

_UNSAFE_COVER_OR_CASING_RE = re.compile(
    r"(?:open|remove|unscrew|lift|unseal|take\s+off|pull\s+off|pop\s+off|pry|break)"
    r".{0,45}"
    r"(?:cover|door|panel|casing|housing|seal|plombe|compartment|lid|abdeckung|verkleidung|deckel)",
    re.IGNORECASE,
)

_SAFE_NEGATION_RE = re.compile(
    r"\b(?:do\s+not|don't|never|without\s+opening|without\s+removing|not\s+open|not\s+remove|"
    r"nicht\s+öffnen|nicht\s+entfernen)\b",
    re.IGNORECASE,
)

_EUR_DETECT_RE = re.compile(
    r"(?:€|\bEUR\b|\bEuro(?:s)?\b)",
    re.IGNORECASE,
)

_EUR_PHRASE_STRIP_RE = re.compile(
    r"(?:\(\s*)?"
    r"(?:~|approx\.?|ca\.?|est\.?|cost\s*:?|price\s*:?)?\s*"
    r"(?:"
    r"(?:€|\bEUR\b|\bEuros?\b)\s*\d[\d.,\s]*(?:[-/]\s*\d[\d.,\s]*)?k?"
    r"|"
    r"\d[\d.,\s]*(?:[-/]\s*\d[\d.,\s]*)?k?\s*(?:€|\bEUR\b|\bEuros?\b)"
    r"|"
    r"(?:€|\bEUR\b|\bEuros?\b)"
    r")"
    r"(?:\s*\))?",
    re.IGNORECASE,
)

_ROTATED_ORIENTATIONS = frozenset({"rotated_sideways", "rotated", "sideways", "upside_down"})
_VALID_VISIBILITY = frozenset({"visible", "not_visible", "cannot_tell"})
_VALID_SEVERITIES = frozenset({"high", "medium", "info"})


def _no_em_dash(text: str) -> str:
    return text.replace("\u2014", " - ").replace("\u2013", "-")


def _clean_optional_str(raw: Any, max_len: int = 80) -> Optional[str]:
    if raw is None or isinstance(raw, bool):
        return None
    s = _no_em_dash(str(raw)).strip()
    if not s or s.lower() in ("null", "none", "unknown", "n/a", "unreadable"):
        return None
    return s[:max_len]


def _parse_valid_manufacture_year(raw: Any) -> Optional[int]:
    """Return a validated 4-digit manufacture year in [1950, max(2026, current_year)], or None."""
    if raw is None or isinstance(raw, bool):
        return None
    max_year = max(2026, datetime.datetime.now().year)
    if isinstance(raw, int):
        return raw if 1950 <= raw <= max_year else None
    if isinstance(raw, float) and math.isfinite(raw) and raw.is_integer():
        yr = int(raw)
        return yr if 1950 <= yr <= max_year else None
    m = _VALID_YEAR_RE.match(str(raw))
    if not m:
        return None
    yr = int(m.group(1))
    return yr if 1950 <= yr <= max_year else None


def _norm_optional_fuel(raw: Any) -> Optional[str]:
    s = _clean_optional_str(raw)
    if not s:
        return None
    return _FUEL_NORM_MAP.get(s.lower())


def _norm_capture_medium(raw: Any, *, default: str = "in_situ_site_photo") -> str:
    s = _clean_optional_str(raw, max_len=40)
    if not s:
        return default
    return _CAPTURE_MEDIUM_ALIASES.get(s.lower(), "unclear")


def _norm_nameplate_doc_type(raw: Any) -> Optional[str]:
    s = _clean_optional_str(raw, max_len=50)
    if not s:
        return None
    return _NAMEPLATE_DOC_ALIASES.get(s.lower())


def _strip_eur_text(label: str) -> str:
    """Remove any currency/EUR strings from a label and clean leftover punctuation."""
    cleaned = _no_em_dash(label)
    if _EUR_DETECT_RE.search(cleaned):
        cleaned = _EUR_PHRASE_STRIP_RE.sub(" ", cleaned)
    cleaned = re.sub(r"\(\s*\)", " ", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" -:,;|/")
    return cleaned


def _has_unsafe_cover_or_casing_advice(text: str) -> bool:
    """Return True if any clause tells the user to open/remove a cover, seal, or heater casing."""
    if not text:
        return False
    clauses = re.split(r"[.;!\n]+", text)
    for clause in clauses:
        if _UNSAFE_COVER_OR_CASING_RE.search(clause) and not _SAFE_NEGATION_RE.search(clause):
            return True
    return False


def _dedupe_preserve(items: List[str]) -> List[str]:
    seen = set()
    out: List[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def validate_bounding_boxes(raw_boxes: Any) -> List[Dict[str, Any]]:
    """Validate and sanitize bounding boxes: <=4, strictly [0..1000], non-degenerate, zero EUR text."""
    if not isinstance(raw_boxes, list):
        return []
    valid: List[Dict[str, Any]] = []
    for box in raw_boxes:
        if len(valid) >= 4:
            break
        if not isinstance(box, dict):
            continue
        coords = box.get("box_2d")
        if not isinstance(coords, (list, tuple)) or len(coords) != 4:
            continue
        parsed_coords: List[int] = []
        coords_ok = True
        for val in coords:
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                coords_ok = False
                break
            if not math.isfinite(val) or val < 0 or val > 1000:
                coords_ok = False
                break
            parsed_coords.append(int(round(val)))
        if not coords_ok:
            continue
        ymin, xmin, ymax, xmax = parsed_coords
        if ymin >= ymax or xmin >= xmax:
            continue
        raw_label = box.get("label")
        if not isinstance(raw_label, str):
            continue
        label = _strip_eur_text(raw_label)[:60].strip()
        if not label or _EUR_DETECT_RE.search(label):
            continue
        sev = str(box.get("severity") or "info").strip().lower()
        if sev not in _VALID_SEVERITIES:
            sev = "info"
        valid.append(
            {
                "label": label,
                "box_2d": [ymin, xmin, ymax, xmax],
                "severity": sev,
            }
        )
    return valid


def _camera_retake_hint(q_issues: List[str], cat: str) -> str:
    qset = set(q_issues)
    if "rotated" in qset:
        return "Photo is rotated sideways; hold phone upright and retake."
    if "finger_obstruction" in qset:
        return "Finger blocks the lens; keep hands clear and retake."
    if "too_zoomed_in" in qset:
        if cat == "meter_cabinet":
            return "Step back and retake so the whole meter cabinet is visible from top to bottom."
        return f"Step back and retake so the full {cat.replace('_', ' ')} is visible."
    if "dark" in qset:
        return "Photo is too dark; turn on room light and retake."
    if "flash_glare" in qset:
        return "Flash glare hides the detail; turn off flash or angle slightly and retake."
    if "blur" in qset:
        return "Photo is blurry; hold steady to focus and retake."
    if "obstructed" in qset:
        return f"Primary {cat.replace('_', ' ')} is obstructed; move to a clear view and retake."
    return f"Retake {cat.replace('_', ' ')} photo so the required detail is clearly readable."


def build_fast_nudge_v2_prompt(transcript_context: Optional[str] = None) -> str:
    """Build the unified fast_nudge_v2 prompt combining:
    - Matej's measured fast_nudge_v2 framing, orientation, usability, and 12-slot rules
    - agy-agent-3's heating_nameplate / service_paper_not_nameplate / manufacture_year fields
    - Council #21's capture_medium guard against brochures, printouts, and screens/tablets
    """
    tr_ctx = _no_em_dash((transcript_context or "").strip())[:1200]
    tr_block = (
        f"\nOPTIONAL TRANSCRIPT SO FAR (for conflict cross-check ONLY; NEVER let spoken words change what you claim is visible in pixels!):\n{tr_ctx}\n"
        'Also include "transcript_conflict": "<short conflict description citing spoken words vs visible photo, or null>".\n'
        if tr_ctx
        else ""
    )
    return (
        "Fast German PV & heat-pump site-visit photo check. Inspect ONLY what is physically visible in the pixels and return ONLY compact JSON:\n"
        "{\n"
        '  "status": "ok"|"retake"|"specialist_review"|"cannot_tell"|"not_site_photo",\n'
        '  "category": "meter_cabinet"|"hak"|"roof"|"roof_tile"|"scaffolding"|"solar_thermal"|"heating"|"heating_nameplate"|"indoor_hp_location"|"outdoor_hp_location"|"wall_penetration_inside"|"wall_penetration_outside"|"other"|"not_site_photo",\n'
        '  "capture_medium": "in_situ_site_photo"|"brochure_or_printout"|"screen_or_tablet"|"unclear",\n'
        '  "orientation": "upright"|"rotated_sideways",\n'
        '  "detail_visibility": "visible"|"not_visible"|"cannot_tell",\n'
        '  "details": {"<required_detail_key>": "visible"|"not_visible"|"cannot_tell"},\n'
        '  "receipt_label": "<short neutral label, e.g. \'meter cabinet\', \'tiled roof\', \'heating nameplate\', \'not a site photo\'>",\n'
        '  "silent_hint": "<max 20 words private text for salesperson; NEVER advise opening/removing/unsealing covers or heater casings>",\n'
        '  "replacement_likely": "yes"|"no"|"cannot_tell",\n'
        '  "tile_type": "Beaver tail"|"Flat tile"|"Pantile"|"Frankfurt pan tile"|"Other"|null,\n'
        '  "nameplate_document_type": "manufacturer_nameplate"|"service_paper_or_sticker"|"other"|null,\n'
        '  "manufacture_year": 2015|null,\n'
        '  "manufacturer": "<heater brand or null>",\n'
        '  "heater_model": "<heater model or null>",\n'
        '  "fuel_type": "gas"|"oil"|"heat_pump"|"wood_pellets"|"district"|"electric"|null,\n'
        '  "bounding_boxes": [{"label": "<short slot-relevant label, zero EUR prices>", "box_2d": [0,0,1000,1000], "severity": "high"|"medium"|"info"}],\n'
        '  "hazards": ["asbestos_suspected"|"wooden_meter_board"|"porcelain_screw_fuses"|"closed_nar_cover"|"closed_hak_cover"|"exposed_live_hak"],\n'
        '  "quality_issues": ["blur"|"flash_glare"|"dark"|"too_zoomed_in"|"closed_cover"|"finger_obstruction"|"rotated"|"obstructed"|"service_paper_not_nameplate"|"unreadable_label"|"non_in_situ_capture"]\n'
        "}\n\n"
        "RULES (STRICT):\n"
        '1. OFF-DOMAIN CHECK FIRST: "not_site_photo" is a completely normal answer. If the image is a nature/landscape/scenery/wallpaper shot, sky, pet, food, coffee mug/cup, person, desk, or random object NOT showing residential building PV/heat-pump/electrical/heating equipment or a house exterior inspected for installation:\n'
        '   - Return status="not_site_photo", category="not_site_photo", capture_medium="unclear", orientation="upright", detail_visibility="cannot_tell", details={}, receipt_label="not a site photo", silent_hint="Not a site-visit photo; saved with no technical claim.", replacement_likely="cannot_tell", tile_type=null, nameplate_document_type=null, manufacture_year=null, manufacturer=null, heater_model=null, fuel_type=null, bounding_boxes=[], hazards=[], quality_issues=[].\n'
        "   - NEVER guess roof, outdoor_hp_location, scaffolding, or heating from generic landscapes, desks, or objects.\n"
        "2. CAPTURE MEDIUM GUARD (IN-SITU VS BROCHURE / SCREEN):\n"
        '   - Set capture_medium="in_situ_site_photo" ONLY for real on-site photographs of physically installed building/equipment.\n'
        '   - Set capture_medium="brochure_or_printout" if the photo shows a printed product brochure, flyer, catalog page, spec printout, or magazine/paper photo of equipment instead of the installed equipment.\n'
        '   - Set capture_medium="screen_or_tablet" if the photo is taken of a tablet, phone, laptop, or monitor display (visible bezel, pixel grid/moire, UI chrome, or screenshot of equipment).\n'
        '   - Set capture_medium="unclear" only if you cannot tell the capture medium.\n'
        '   - If capture_medium is "brochure_or_printout" or "screen_or_tablet", NEVER bind it as an installed house fact: set status="retake", detail_visibility="not_visible", replacement_likely="cannot_tell", tile_type=null, manufacture_year=null, manufacturer=null, heater_model=null, fuel_type=null, hazards=[], include "non_in_situ_capture" in quality_issues, and instruct the salesperson to photograph the actual installed equipment on site.\n'
        '3. ORIENTATION CHECK (check gravity before status!): Look at vertical walls, meter text, brick courses, roof ridge, and sky/ground direction. Set orientation="rotated_sideways" ONLY when gravity/verticals/text clearly run sideways (rotated 90 deg left/right) or upside down. Normal upright portrait or landscape photos MUST be orientation="upright". If orientation="rotated_sideways", set status="retake", include "rotated" in quality_issues, and set silent_hint="Photo is rotated sideways; hold phone upright and retake."\n'
        '4. CATEGORY & REQUIRED DETAILS (rate EVERY required detail of the chosen category as "visible"|"not_visible"|"cannot_tell" in `details`):\n'
        '   - meter_cabinet (open/closed Zaehlerschrank or meter close-up): {"whole_cabinet", "fuses_or_breakers", "lower_nar_section", "meter_display"}.\n'
        '   - hak (house connection box / Hausanschlusskasten with thick incoming cable or NH fuses): {"enclosure", "fuse_amp_rating", "cover_open"}.\n'
        '   - roof (wide/angled/elevated house or flat roof view where the roof surface/slope/chimney/dormers/skylights are clearly shown, even if the facade is also in frame): {"roof_surface", "obstacles_or_shading"}.\n'
        '   - roof_tile (close-up of individual roof tiles or corrugated fibre-cement sheets): {"tile_profile", "tile_condition"}.\n'
        '   - scaffolding (ground-level house corner/facade/walkway/yard/slope focused primarily on ground access/obstacles for scaffolding where the roof is secondary or cut off): {"ground_clearance", "facade_access"}.\n'
        '   - solar_thermal (close exterior view focused on solar thermal collectors/piping): {"collectors", "piping"}.\n'
        '   - heating (boiler room, gas/oil boiler, oil tanks, DHW tank, kitchen cupboard boiler): {"heater_unit", "surrounding_space"}.\n'
        '   - heating_nameplate (close-up aimed at a permanent heater rating plate / Typenschild OR a hanging service slip, chimney-sweep card, or inspection sticker near a heater): {"manufacturer_model", "manufacture_year"}.\n'
        '   - indoor_hp_location (clear utility/basement wall or floor pad for indoor HP unit, boiler absent or at edge): {"floor_wall_space", "access_clearance"}.\n'
        '   - outdoor_hp_location (side yard, lawn, patio, staked footprint, or narrow neighbor alley for outdoor HP): {"unit_footprint", "neighbor_or_window_clearance"}.\n'
        '   - wall_penetration_inside / wall_penetration_outside (close-up of chalk/pencil core-drill mark or wall hole): {"drill_mark_location", "nearby_pipes_or_openings"}.\n'
        "   - other (site-adjacent item with NO checklist slot like garage EV wallbox or under-sink mini electric water heater, OR totally unusable obscured frame): {}.\n"
        "5. SHARP SERVICE PAPER VS MANUFACTURER NAMEPLATE (for heating_nameplate / heating close-ups):\n"
        '   - SERVICE PAPER / STICKER: If the photo shows a hanging maintenance/service slip, chimney-sweep card (Wartungskarte / Schornsteinfeger-Protokoll), inspection sticker, invoice, or manual instead of the permanent manufacturer metal/foil rating plate (Typenschild), set category="heating_nameplate", nameplate_document_type="service_paper_or_sticker", status="retake", detail_visibility="not_visible", manufacture_year=null, manufacturer=null, heater_model=null, fuel_type=null, include "service_paper_not_nameplate" in quality_issues, and set silent_hint asking to photograph the heater manufacturer plate (Typenschild) showing Baujahr. NEVER copy a service or inspection date into manufacture_year.\n'
        '   - READABLE NAMEPLATE: If an in-situ permanent manufacturer rating plate (Typenschild) is clearly legible, set category="heating_nameplate", nameplate_document_type="manufacturer_nameplate", status="ok", detail_visibility="visible", and extract exact visible manufacture_year (Baujahr/Fabr.-Jahr 4-digit int ONLY if clearly legible, else null, NEVER guess), manufacturer, heater_model (the heater model name), and fuel_type (if printed).\n'
        '   - UNREADABLE NAMEPLATE: If the rating plate is blurry, glared, dark, cropped, or illegible, set status="retake", detail_visibility="not_visible", manufacture_year=null, manufacturer=null, heater_model=null, fuel_type=null, and include "unreadable_label" in quality_issues.\n'
        "6. STATUS SEPARATION (avoid false retakes on good photos, catch every unusable photo):\n"
        '   - "retake": ONLY for camera/framing failures that the rep can fix by retaking, service paper instead of nameplate, unreadable nameplate, or non-in-situ brochure/screen:\n'
        '     * close crop showing only meter numbers/display -> quality_issues:["too_zoomed_in"], silent_hint:"Step back and retake so the whole meter cabinet is visible."\n'
        '     * cabinet lower half cut off by the bottom edge of the photo (bottom enclosure frame missing) -> quality_issues:["too_zoomed_in"], silent_hint:"Lower half of cabinet is cut off; step back to frame top to bottom."\n'
        '     * severely dark/underexposed -> quality_issues:["dark"], silent_hint:"Photo is too dark; turn on room light and retake."\n'
        '     * motion blur / out of focus -> quality_issues:["blur"], silent_hint:"Photo is blurry; hold steady to focus and retake."\n'
        '     * finger/thumb/hand blocking lens or corner -> quality_issues:["finger_obstruction"], silent_hint:"Finger blocks the lens; keep hands clear and retake."\n'
        '     * orientation="rotated_sideways" -> quality_issues:["rotated"], silent_hint:"Photo is rotated sideways; hold phone upright and retake."\n'
        '     * heavy flash glare washing out required display/label -> quality_issues:["flash_glare"], silent_hint:"Flash glare hides the label; turn off flash or angle slightly and retake."\n'
        '     * heavy foreground obstruction blocking the primary subject (e.g. tree blocking roof, furniture blocking HP spot) -> quality_issues:["obstructed"].\n'
        '   - "specialist_review": photo IS sharp, upright, in-situ, and usable (NOT a retake), but shows a closed/sealed cover (lower NAR cover or HAK cover), legacy wooden board / porcelain screw-in fuses / likely cabinet replacement, exposed live HAK, suspected corrugated fibre-cement/asbestos roof, or cramped cupboard.\n'
        '   - "ok": sharp, upright, well-framed in-situ photo where the slot primary details are visible. Do NOT mark a sharp wide boiler room, sharp roof/tile/scaffolding shot, or sharp open legacy cabinet as "retake".\n'
        "7. SAFETY & HONESTY INVARIANTS:\n"
        '   - NEVER tell anyone to open, remove, unscrew, lift, or unseal any closed/sealed electrical cover, door, panel, or heater casing. If a lower NAR or HAK cover is closed, say "Do not open sealed cover; flag for licensed electrician."\n'
        '   - For meter_cabinet: set replacement_likely="yes" ONLY when a full visible legacy cabinet (wooden/Pertinax board, porcelain screw-in fuses, or cramped Ferraris box with no space) is clearly seen; set replacement_likely="cannot_tell" whenever lower_nar_section is NOT "visible" (closed cover, cropped lower half, close-up on numbers, too far, dark, blurry) or for HAK/non-cabinet photos. NEVER output replacement_likely="no" if lower_nar_section!="visible" or cover is closed/cropped.\n'
        "8. BOUNDING BOXES: return 1 to 3 (NEVER more than 4) tight boxes with integer `box_2d: [ymin, xmin, ymax, xmax]` strictly in 0..1000 (`ymin < ymax`, `xmin < xmax`) and concise slot-relevant labels with ZERO EUR or price text ([] for off-domain or completely dark/blurred frames)."
        + tr_block
    )


def postprocess_fast_nudge_v2(
    raw_parsed_dict: Dict[str, Any],
    *,
    latency_sec: float = 0.0,
    auth_mode: str = "vertex_adc",
    used_transcript_context: bool = False,
    vision_model: str = VISION_MODEL,
) -> Dict[str, Any]:
    """Deterministic post-processor enforcing all fast_nudge_v2, nameplate, and capture_medium guards.

    Enforces:
    1. Council #21 capture_medium guard (brochure_or_printout / screen_or_tablet -> retake,
       blocks installed equipment binding, manufacture_year=None, zero bound facts/hazards).
    2. Service paper / inspection slip vs manufacturer metal nameplate retake gate
       (service_paper_not_nameplate -> status="retake", manufacture_year=None).
    3. Off-domain quiet receipt guard (not_site_photo, unknown category, or category=="other"
       with no site hazard -> status="cannot_tell", bounding_boxes=[], hazards=[], zero domain claims).
    4. Orientation retake guard (rotated_sideways -> status="retake").
    5. Cropped/glared/dark/blurry/finger-obstructed meter_cabinet retake promotion
       (fixes 0/4 -> 4/4 cabinet retake bug while NEVER fabricating closed_nar_cover).
    6. Closed lower NAR / HAK cover safety coercion (replacement_likely -> "cannot_tell",
       never "no", zero open-cover / remove-casing advice).
    7. Validated bounding_boxes (<=4, strictly [0..1000], non-degenerate, zero EUR text).
    """
    src = dict(raw_parsed_dict or {})
    out: Dict[str, Any] = dict(src)

    raw_status = str(src.get("status") or "cannot_tell").strip().lower()
    raw_cat_in = str(src.get("category") or "other").strip().lower()
    raw_cat = _CATEGORY_ALIASES.get(raw_cat_in, raw_cat_in)

    raw_q_issues = src.get("quality_issues")
    q_issues = _dedupe_preserve(
        [str(x).strip().lower() for x in (raw_q_issues if isinstance(raw_q_issues, list) else []) if str(x).strip()]
    )
    raw_hazards = src.get("hazards")
    all_hazards = _dedupe_preserve(
        [str(x).strip().lower() for x in (raw_hazards if isinstance(raw_hazards, list) else []) if str(x).strip()]
    )
    site_hazards = [h for h in all_hazards if h in VALID_SITE_HAZARDS]

    raw_details = src.get("details")
    details: Dict[str, str] = {}
    if isinstance(raw_details, dict):
        for k, v in raw_details.items():
            ks = str(k).strip()
            vs = str(v).strip().lower()
            if ks and vs in _VALID_VISIBILITY:
                details[ks] = vs

    np_doc_type = _norm_nameplate_doc_type(src.get("nameplate_document_type"))
    is_service_paper = (
        np_doc_type == "service_paper_or_sticker"
        or "service_paper_not_nameplate" in q_issues
    )

    is_explicit_off_domain = (
        raw_status == "not_site_photo"
        or raw_cat == "not_site_photo"
        or (raw_cat not in SITE_CATEGORIES and raw_cat != "other")
    )
    default_medium = "unclear" if (is_explicit_off_domain or raw_cat == "other") else "in_situ_site_photo"
    capture_medium = _norm_capture_medium(src.get("capture_medium"), default=default_medium)
    out["capture_medium"] = capture_medium

    raw_orientation = str(src.get("orientation") or "upright").strip().lower()
    is_rotated = raw_orientation in _ROTATED_ORIENTATIONS or "rotated" in q_issues
    out["orientation"] = "rotated_sideways" if is_rotated else "upright"

    raw_vis = str(src.get("detail_visibility") or "cannot_tell").strip().lower()
    vis = raw_vis if raw_vis in _VALID_VISIBILITY else "cannot_tell"

    raw_repl = str(src.get("replacement_likely") or "cannot_tell").strip().lower()
    replacement_likely = raw_repl if raw_repl in ("yes", "no", "cannot_tell") else "cannot_tell"

    # Extract heater model carefully so LLM vision model metadata never collides with heater_model
    raw_heater_model = _clean_optional_str(src.get("heater_model"))
    if raw_heater_model is None:
        cand_m = _clean_optional_str(src.get("model"))
        if cand_m and not cand_m.lower().startswith("gemini-"):
            raw_heater_model = cand_m

    raw_fuel = src.get("fuel_type") if src.get("fuel_type") is not None else src.get("heater_fuel")
    clean_fuel = _norm_optional_fuel(raw_fuel)
    clean_year = _parse_valid_manufacture_year(src.get("manufacture_year"))
    clean_mfr = _clean_optional_str(src.get("manufacturer"))

    raw_tile = _clean_optional_str(src.get("tile_type"), max_len=40)
    clean_tile = raw_tile if raw_tile in VALID_TILE_TYPES else None

    valid_boxes = validate_bounding_boxes(src.get("bounding_boxes"))
    hint_txt = _no_em_dash(str(src.get("silent_hint") or "").strip())

    # ------------------------------------------------------------------
    # GATE 1: Council #21 non-in-situ capture_medium guard (brochure/screen)
    # Blocks installed equipment binding regardless of what model claimed.
    # ------------------------------------------------------------------
    if capture_medium in NON_IN_SITU_MEDIA:
        cat = raw_cat if raw_cat in SITE_CATEGORIES else "other"
        if is_service_paper:
            cat = "heating_nameplate"
        q_issues = _dedupe_preserve(q_issues + ["non_in_situ_capture", capture_medium])
        if is_service_paper and "service_paper_not_nameplate" not in q_issues:
            q_issues.append("service_paper_not_nameplate")
        if capture_medium == "brochure_or_printout":
            default_hint = (
                "Photo shows a brochure or printout, not installed equipment. "
                "Photograph the actual equipment on site."
            )
            receipt_text = "Retake needed: photo shows a brochure or printout, not installed site equipment"
            receipt_label = "brochure or printout"
        else:
            default_hint = (
                "Photo shows a screen or tablet display, not installed equipment. "
                "Photograph the actual equipment on site."
            )
            receipt_text = "Retake needed: photo shows a screen or tablet, not installed site equipment"
            receipt_label = "screen or tablet photo"
        if _has_unsafe_cover_or_casing_advice(hint_txt):
            hint_txt = default_hint
        elif not hint_txt or not re.search(r"brochure|printout|screen|tablet|actual|installed|on site", hint_txt, re.I):
            hint_txt = default_hint
        if _EUR_DETECT_RE.search(hint_txt):
            hint_txt = _strip_eur_text(hint_txt) or default_hint
        out.update(
            {
                "status": "retake",
                "category": cat,
                "capture_medium": capture_medium,
                "installed_equipment_binding_allowed": False,
                "detail_visibility": "not_visible",
                "details": {k: "not_visible" for k in details},
                "receipt_label": receipt_label,
                "receipt_text": receipt_text,
                "silent_hint": hint_txt,
                "replacement_likely": "cannot_tell",
                "tile_type": None,
                "nameplate_document_type": "service_paper_or_sticker" if is_service_paper else None,
                "manufacture_year": None,
                "manufacturer": None,
                "heater_model": None,
                "fuel_type": None,
                "heater_fuel": None,
                "bounding_boxes": valid_boxes,
                "hazards": [],
                "quality_issues": q_issues,
            }
        )
    # ------------------------------------------------------------------
    # GATE 2: Service paper / chimney-sweep slip vs manufacturer nameplate
    # ------------------------------------------------------------------
    elif is_service_paper:
        q_issues = _dedupe_preserve(q_issues + ["service_paper_not_nameplate"])
        default_hint = (
            "That is a service slip, not the nameplate. "
            "Photograph the heater manufacturer plate (Typenschild) showing Baujahr."
        )
        if _has_unsafe_cover_or_casing_advice(hint_txt):
            hint_txt = (
                "Do not remove any heater casing; that is a service slip, not the nameplate. "
                "Photograph the exterior manufacturer rating plate (Typenschild) showing Baujahr."
            )
        elif not hint_txt or not re.search(r"nameplate|typenschild|rating\s+plate|plate", hint_txt, re.I):
            hint_txt = default_hint
        if _EUR_DETECT_RE.search(hint_txt):
            hint_txt = _strip_eur_text(hint_txt) or default_hint
        out.update(
            {
                "status": "retake",
                "category": "heating_nameplate",
                "capture_medium": capture_medium,
                "installed_equipment_binding_allowed": False,
                "detail_visibility": "not_visible",
                "details": {"manufacturer_model": "not_visible", "manufacture_year": "not_visible"},
                "receipt_label": _clean_optional_str(src.get("receipt_label"), 50) or "service paper",
                "receipt_text": "Retake needed: shows service paper, not the heater nameplate",
                "silent_hint": hint_txt,
                "replacement_likely": "cannot_tell",
                "tile_type": None,
                "nameplate_document_type": "service_paper_or_sticker",
                "manufacture_year": None,
                "manufacturer": None,
                "heater_model": None,
                "fuel_type": None,
                "heater_fuel": None,
                "bounding_boxes": valid_boxes,
                "hazards": [],
                "quality_issues": q_issues,
            }
        )
    # ------------------------------------------------------------------
    # GATE 3: Off-domain quiet receipt guard
    # Triggered for not_site_photo, unknown non-site category, or
    # category == "other" with no valid site hazard.
    # ------------------------------------------------------------------
    elif is_explicit_off_domain or (raw_cat == "other" and not site_hazards):
        is_timeout = raw_status == "not_checked" and "model_timeout_or_error" in q_issues
        out.update(
            {
                "status": "not_checked" if is_timeout else "cannot_tell",
                "category": "other",
                "capture_medium": capture_medium,
                "installed_equipment_binding_allowed": False,
                "orientation": "upright",
                "detail_visibility": "cannot_tell",
                "details": {},
                "receipt_label": "not checked" if is_timeout else "not a site photo",
                "receipt_text": (
                    "Saved (not checked yet; check unavailable right now)"
                    if is_timeout
                    else "Not a site photo: saved with no site-visit claim"
                ),
                "silent_hint": (
                    "Photo saved, check unavailable right now (queued for office/recheck)."
                    if is_timeout
                    else "Not a site-visit photo; saved with no technical claim."
                ),
                "replacement_likely": "cannot_tell",
                "tile_type": None,
                "nameplate_document_type": None,
                "manufacture_year": None,
                "manufacturer": None,
                "heater_model": None,
                "fuel_type": None,
                "heater_fuel": None,
                "bounding_boxes": [],
                "hazards": [],
                "quality_issues": ["model_timeout_or_error"] if is_timeout else [],
            }
        )
    # ------------------------------------------------------------------
    # GATE 4: Valid in-situ site photo (12 categories, or 'other' with real site hazard)
    # ------------------------------------------------------------------
    else:
        cat = raw_cat if raw_cat in SITE_CATEGORIES else "other"
        status = raw_status if raw_status in ("ok", "retake", "specialist_review", "cannot_tell", "not_checked") else "cannot_tell"
        hazards = list(site_hazards)

        # 4a. Orientation check
        if is_rotated:
            q_issues = _dedupe_preserve(q_issues + ["rotated"])
            status = "retake"
            vis = "not_visible"
            if not re.search(r"\b(?:rotat|sideways|upright|orient)\b", hint_txt, re.I):
                hint_txt = "Photo is rotated sideways; hold phone upright and retake."

        # 4b. Detail consistency for meter_cabinet
        lower_det = details.get("lower_nar_section", "")
        whole_det = details.get("whole_cabinet", "")
        if cat == "meter_cabinet" and (lower_det == "not_visible" or whole_det == "not_visible") and vis == "visible":
            vis = "not_visible"

        has_closed_cover = (
            "closed_cover" in q_issues
            or "closed_nar_cover" in hazards
            or "closed_hak_cover" in hazards
        )
        has_closed_or_legacy_hz = bool(set(hazards) & _CLOSED_OR_LEGACY_HAZARDS)
        has_fixable_cam = bool(set(q_issues) & _FIXABLE_CAMERA_ISSUES)

        # If model explicitly flagged closed_nar_cover or closed_hak_cover hazard, mirror closed_cover in quality_issues
        # (NEVER fabricate closed_nar_cover when the model only reported generic specialist_review!).
        if ("closed_nar_cover" in hazards or "closed_hak_cover" in hazards) and "closed_cover" not in q_issues:
            q_issues.append("closed_cover")
            has_closed_cover = True

        # 4c. Cropped / glared / dark / blurry / finger-obstructed cabinet retake promotion
        # Fixes the 0/4 -> 4/4 blind cabinet retake bug while NEVER fabricating closed_nar_cover!
        if cat == "meter_cabinet":
            cropped_without_closed_or_legacy = (
                whole_det == "not_visible"
                and not has_closed_cover
                and not has_closed_or_legacy_hz
            )
            if cropped_without_closed_or_legacy and not has_fixable_cam:
                q_issues = _dedupe_preserve(q_issues + ["too_zoomed_in"])
                has_fixable_cam = True
            if (
                status in ("specialist_review", "ok")
                and has_fixable_cam
                and not has_closed_cover
                and not has_closed_or_legacy_hz
            ):
                status = "retake"
                vis = "not_visible"
                if not hint_txt:
                    hint_txt = _camera_retake_hint(q_issues, cat)
            elif status == "ok" and (has_closed_cover or has_closed_or_legacy_hz):
                status = "specialist_review"
                if has_closed_cover and vis == "visible":
                    vis = "not_visible"

        # 4d. Closed HAK cover coercion
        if cat == "hak":
            replacement_likely = "cannot_tell"
            if status == "ok" and (has_closed_cover or "exposed_live_hak" in hazards):
                status = "specialist_review"
                if has_closed_cover and vis == "visible":
                    vis = "not_visible"
            elif status == "specialist_review" and has_fixable_cam and not has_closed_cover and not has_closed_or_legacy_hz:
                status = "retake"
                vis = "not_visible"

        # 4e. Category == "other" with real site hazard must never claim green ok or replacement_likely
        if cat == "other":
            replacement_likely = "cannot_tell"
            if status == "ok":
                status = "specialist_review"

        # 4f. Nameplate & heating field gating
        out_np_doc: Optional[str] = None
        out_year: Optional[int] = None
        out_mfr: Optional[str] = None
        out_hmodel: Optional[str] = None
        out_fuel: Optional[str] = None

        if cat == "heating_nameplate":
            out_np_doc = np_doc_type
            if (
                status in ("retake", "cannot_tell", "not_checked")
                or vis in ("not_visible", "cannot_tell")
                or "unreadable_label" in q_issues
                or has_fixable_cam
            ):
                status = "retake"
                vis = "not_visible"
                if "unreadable_label" not in q_issues:
                    q_issues.append("unreadable_label")
            elif status == "ok":
                if clean_year is None and not clean_mfr and not raw_heater_model:
                    status = "retake"
                    vis = "not_visible"
                    if "unreadable_label" not in q_issues:
                        q_issues.append("unreadable_label")
                else:
                    out_year = clean_year
                    out_mfr = clean_mfr
                    out_hmodel = raw_heater_model
                    out_fuel = clean_fuel
                    if out_np_doc is None:
                        out_np_doc = "manufacturer_nameplate"
        elif cat == "heating":
            out_np_doc = np_doc_type
            if status == "ok":
                out_year = clean_year if vis == "visible" else None
                out_mfr = clean_mfr
                out_hmodel = raw_heater_model
                out_fuel = clean_fuel

        # 4g. Never emit green "ok" when detail_visibility is not_visible or cannot_tell
        if status == "ok" and vis in ("not_visible", "cannot_tell"):
            if cat in ("meter_cabinet", "hak"):
                if has_fixable_cam and not has_closed_cover and not has_closed_or_legacy_hz:
                    status = "retake"
                else:
                    status = "specialist_review"
            else:
                status = "retake"
                if cat == "heating_nameplate":
                    out_year = None
                    out_mfr = None
                    out_hmodel = None
                    out_fuel = None
                    if "unreadable_label" not in q_issues:
                        q_issues.append("unreadable_label")

        # 4h. Physical safety invariant on replacement_likely:
        # NEVER output "no" when lower NAR / whole cabinet is not visible, closed, cropped,
        # retake, specialist_review, or non-cabinet.
        if cat != "meter_cabinet":
            replacement_likely = "cannot_tell"
        else:
            unverifiable_cabinet = (
                status in ("retake", "specialist_review", "cannot_tell", "not_checked")
                or vis in ("not_visible", "cannot_tell")
                or lower_det in ("not_visible", "cannot_tell")
                or whole_det in ("not_visible", "cannot_tell")
                or has_closed_cover
                or has_fixable_cam
            )
            if unverifiable_cabinet and replacement_likely == "no":
                replacement_likely = "cannot_tell"
            # If the cabinet photo is a retake with no visible legacy hazard, do not claim "yes" either
            if status == "retake" and not has_closed_or_legacy_hz:
                replacement_likely = "cannot_tell"

        # 4i. Tile type only kept on usable roof / roof_tile photos
        out_tile = clean_tile if (cat in ("roof", "roof_tile") and status in ("ok", "specialist_review")) else None

        # 4j. Zero open-cover / zero remove-casing safety guard on silent_hint
        if _has_unsafe_cover_or_casing_advice(hint_txt):
            if cat in ("heating_nameplate", "heating"):
                hint_txt = (
                    "Do not remove any heater casing; photograph the exterior manufacturer rating plate (Typenschild) or invoice."
                )
            else:
                hint_txt = (
                    "Do not open closed or sealed covers; photograph the full enclosure and flag for a licensed electrician."
                )

        if not hint_txt:
            if status == "retake":
                if cat == "heating_nameplate":
                    hint_txt = (
                        "Nameplate is not readable; retake a sharp close-up of the manufacturer plate (Typenschild)."
                    )
                else:
                    hint_txt = _camera_retake_hint(q_issues, cat)
            elif status == "specialist_review" and has_closed_cover:
                hint_txt = "Do not open sealed cover; flag for licensed electrician."

        # Strip any EUR price text from silent_hint too
        if _EUR_DETECT_RE.search(hint_txt):
            hint_txt = _strip_eur_text(hint_txt) or _camera_retake_hint(q_issues, cat)

        # 4k. Receipt label & text
        lbl = _clean_optional_str(src.get("receipt_label"), 60) or cat.replace("_", " ")
        lbl = _strip_eur_text(lbl) or cat.replace("_", " ")
        if cat == "heating_nameplate":
            if status == "ok":
                np_bits: List[str] = []
                brand_model = " ".join(x for x in (out_mfr, out_hmodel) if x).strip()
                if brand_model:
                    np_bits.append(brand_model)
                if out_year is not None:
                    np_bits.append(f"year {out_year}")
                np_bits.append(vis.replace("_", " "))
                receipt_text = f"Checked: shows heating nameplate ({', '.join(np_bits)})"
            else:
                receipt_text = "Retake needed: heater nameplate unreadable (no year read)"
        elif status == "ok":
            receipt_text = f"Checked: shows {lbl} ({vis.replace('_', ' ')})"
        else:
            receipt_text = f"Checked: shows {lbl} ({status.replace('_', ' ')}, detail {vis.replace('_', ' ')})"

        binding_allowed = status in ("ok", "specialist_review") and cat in SITE_CATEGORIES

        out.update(
            {
                "status": status,
                "category": cat,
                "capture_medium": capture_medium,
                "installed_equipment_binding_allowed": binding_allowed,
                "detail_visibility": vis,
                "details": details,
                "receipt_label": lbl,
                "receipt_text": receipt_text,
                "silent_hint": hint_txt,
                "replacement_likely": replacement_likely,
                "tile_type": out_tile,
                "nameplate_document_type": out_np_doc,
                "manufacture_year": out_year,
                "manufacturer": out_mfr,
                "heater_model": out_hmodel,
                "fuel_type": out_fuel,
                "heater_fuel": out_fuel,
                "bounding_boxes": valid_boxes,
                "hazards": hazards,
                "quality_issues": _dedupe_preserve(q_issues),
            }
        )

    out["used_transcript_context"] = bool(used_transcript_context or src.get("used_transcript_context"))
    out["latency_sec"] = round(float(latency_sec), 2)
    out["auth_mode"] = str(auth_mode)
    out["model"] = vision_model
    out["prompt_version"] = "fast_nudge_v2_merged"
    return out
