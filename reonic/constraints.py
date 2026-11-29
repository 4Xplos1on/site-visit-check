"""Deterministic German Solar/HP Engineering Constraint Graph & Conflict Resolver.

Runs after visual + transcript extraction AND on every live user edit or photo upload.
Catches:
1. Photo-vs-transcript contradictions (blocking handoff until resolved).
2. Physical/regulatory specialist-check flags (possible asbestos TRGS 519, VDE-AR-N 4100 meter cabinet).
3. Cross-item compound electrical & spatial constraints (HP + wallbox vs. 3x35A HAK,
   narrow basement door / low ceiling vs. 210cm buffer tank, R290 window zones).
4. Photo quality & missing required-slot enforcement (zero invented answers).
5. Live on-site next actions ("before you leave the house").
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .building_context import (
    IntervalCM,
    classify_checklist_blocks_semantic,
    evaluate_building_priors,
    evaluate_clearance_interval,
)
from .contract import ChecklistAnswer, FlagItem, PhotoTriage
from .range_choice import normalize_range_choice_claims
from .schema import ReonicChecklistSchema

# Scope 0 immutable German safety & statutory flags: evaluated INDEPENDENTLY of firm checklist visibility
# so hiding a checklist block via ConditionalAction can NEVER silence federal law or electrical safety!
SCOPE0_STATUTORY_CODES = frozenset({
    "asbestos_roof_suspected",
    "asbestos_era_roof_no_photo",
    "old_meter_cabinet_replacement",
    "closed_nar_cover_unverified",
    "closed_hak_cover",
    "exposed_live_hak",
    "compound_electrical_overload_hp_wallbox",
    "unverified_hak_capacity_with_wallbox",
    "r290_basement_window_zone",
})

INTERRUPT_POLICY_PATH = Path(__file__).resolve().parent / "interrupt_policy.json"


def load_interrupt_policy() -> Dict[str, Any]:
    """Load the human-written per-item interrupt table (Step 1 v5 L76-85 + Rule 6)."""
    if INTERRUPT_POLICY_PATH.exists():
        return json.loads(INTERRUPT_POLICY_PATH.read_text(encoding="utf-8"))
    return {"max_vibrations_per_visit": 2, "policies": {}}

# Canonical item IDs from Reonic's checklist.example.en.json (also matched by title fallback
# so the engine generalizes to any checklist built from the same blocks).
KNOWN_ITEM_IDS = {
    "desired_size": "445b48d9-79d8-57c7-a706-22ed483f5c7a",
    "heritage": "9ac65264-6517-51e6-a3fe-8761dab3c106",
    "scaffolding": "073b1d4f-a382-50a5-b162-05bcd2ebc8ef",
    "tile_type": "f8b590ff-224c-5eba-9502-bcc41cc93584",
    "meter_replacement": "3b4348d8-a9b0-525a-9ee7-8202a1121135",
    "hot_water": "c471ba62-0806-5e4d-9131-185f16d6cde8",
    "solar_thermal": "e1a7e168-bb55-5bac-85e8-e887c82c5090",
    "narrow_passage": "02962ecf-d72e-5571-b8d8-9d22a9c0a90e",
    "hp_neighbor_distance": "afdd4ad2-67b8-5243-816c-a4d456315c6d",
    "enwg_14a": "545d4765-ea63-58c2-b14b-fa3594c8d497",
}

KNOWN_SLOT_IDS = {
    "meter_cabinet": "0af5cdb5-9c35-58dd-a7c0-f5274af0a9d9",
    "roof_cover": "86a62ad2-ded7-5f30-acd4-fac91b350842",
    "roof_tile": "b717b1a4-b6c5-59b7-b916-51227e514002",
    "scaffolding_area": "942b368a-a82c-5533-bcb5-18ba69441034",
    "solar_thermal": "6a03f003-d8b1-50b4-aa7f-6d2b44ed68c7",
    "current_heating": "cf3dbd61-61e9-54ff-9df5-a0ab3b3e57a2",
    "heating_nameplate": "8ceb70a1-4dd0-5e68-8e48-87c0816fd9af",
    "indoor_unit": "b4724a40-528a-5a30-98a0-745e1b23bda6",
    "wall_pen_in": "e74e451a-d3fc-5abe-b307-2596962e4da3",
    "outdoor_unit": "a43d1677-b665-5104-ad74-3e0aee16171c",
    "wall_pen_out": "46add99d-57f9-537e-8c4c-3bde0a7ae3f3",
    "hak_box": "76928afc-0ee6-582a-b28e-0ff963a9e1a0",
    "meter_180_pv": "19ae9410-7299-57d9-b88a-ddec967d31b7",
}

LEGACY_CABINET_HAZARDS = {
    "wooden_meter_board",
    "porcelain_screw_fuses",
    "legacy_ferraris_meter",
    "vintage_pre1965_wiring",
    "undersized_hallway_cabinet",
}

# Actionability priority for selecting the single primary photo issue code parsed by
# iOS Backend.swift (`needs on-site action \(([a-z_]+)\)`). Full list stays in flag["issue_codes"].
PHOTO_ISSUE_PRIORITY: Tuple[str, ...] = (
    "closed_cover",
    "finger_obstruction",
    "blur",
    "dark",
    "flash_glare",
    "too_zoomed_in",
    "unreadable_label",
)
_PHOTO_ISSUE_RANK: Dict[str, int] = {code: idx for idx, code in enumerate(PHOTO_ISSUE_PRIORITY)}
_FLAG_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")
_FLAG_UNSAFE_BREAK_UNSCREW_RE = re.compile(r"\b(?:break|unscrew)\b", re.IGNORECASE)
_FLAG_OPEN_IT_RE = re.compile(r"\bopen\s+it\b", re.IGNORECASE)
_FLAG_NAMED_LINE_FALLBACKS: Dict[str, str] = {
    "finger_obstruction": "Something is in front of the lens (finger or object): move it and retake.",
    "obstructed": "Something is in front of the lens: move it and retake.",
    "blur": "Too blurry (hold steady and refocus).",
    "dark": "Too dark (turn on a light or flash).",
    "flash_glare": "Glare hides details (shoot from a slight angle).",
    "sun_glare": "Glare hides details (shoot from a slight angle).",
    "too_zoomed_in": "Too close (step back to include the full unit).",
    "unreadable_label": "Label is unreadable (retake a sharp close-up).",
    "service_paper_not_nameplate": "Shows service paper, not the heater nameplate.",
    "brochure_or_screen_not_hardware": (
        "Photo shows a brochure/manual or screen rather than installed hardware. "
        "Photograph the installed unit and its mounted Typenschild on site."
    ),
}


def _select_primary_photo_issue(
    quality_issues: Optional[List[str]],
    *,
    fallback: str = "retake_required",
) -> Tuple[str, List[str]]:
    """Normalize quality_issues to [a-z_]+ codes and pick the single highest-priority primary code."""
    seen: set[str] = set()
    norm_codes: List[str] = []
    for raw in quality_issues or []:
        code = re.sub(r"[^a-z_]+", "_", str(raw or "").strip().lower()).strip("_")
        if code and code not in seen:
            seen.add(code)
            norm_codes.append(code)
    if not norm_codes:
        fb = re.sub(r"[^a-z_]+", "_", str(fallback or "retake_required").strip().lower()).strip("_") or "retake_required"
        return fb, [fb]
    ranked = [c for c in norm_codes if c in _PHOTO_ISSUE_RANK]
    if ranked:
        primary = min(ranked, key=lambda c: _PHOTO_ISSUE_RANK[c])
    else:
        non_generic = [c for c in norm_codes if c != "off_topic_cannot_tell"]
        primary = non_generic[0] if non_generic else norm_codes[0]
    return primary, norm_codes


def _sanitize_photo_flag_line(line: Optional[str], primary_code: str) -> str:
    """Enforce P2 hygiene on non-closed-cover photo flag lines (no year, ?, em/en dash, or break/unscrew)."""
    fallback = _FLAG_NAMED_LINE_FALLBACKS.get(primary_code, "Retake this photo clearly.")
    raw = str(line or "").strip()
    if not raw:
        return fallback
    cleaned = raw.replace("\u2014", ", ").replace("\u2013", ", ").replace("?", "")
    cleaned = _FLAG_YEAR_RE.sub("", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned)
    cleaned = re.sub(r"\s+([,;:.])", r"\1", cleaned).strip(" ,;:-")
    if not cleaned:
        return fallback
    if _FLAG_UNSAFE_BREAK_UNSCREW_RE.search(cleaned):
        return fallback
    if _FLAG_OPEN_IT_RE.search(cleaned) and "by hand" not in cleaned.lower():
        return fallback
    return cleaned


def _find_item_id(schema: ReonicChecklistSchema, key: str, title_substr: str) -> Optional[str]:
    cid = KNOWN_ITEM_IDS.get(key)
    if cid and cid in schema.items_by_id:
        return cid
    low = title_substr.lower()
    for it in schema.items_in_order:
        if low in it.title.lower():
            return it.id
    return None


def _listener_conflict_evidence_hook(
    ld: Dict[str, Any],
    schema: ReonicChecklistSchema,
    items: Dict[str, Dict[str, Any]],
    transcript_segments: List[Dict[str, Any]],
    *,
    apply_item_status: bool = False,
    ld_text: str = "",
    user_overrides: Optional[Dict[str, Any]] = None,
    ev_list: Optional[List[Dict[str, Any]]] = None,
    target_item_id: Optional[str] = None,
) -> Tuple[Optional[str], List[Dict[str, Any]]]:
    """Named hook delegating listener target_item_id, full transcript/photo evidence,
    and conflict row status sync to `reonic.listener.adapter.apply_listener_conflict_hook`."""
    try:
        from .listener.adapter import apply_listener_conflict_hook
    except ImportError:
        ld_target = target_item_id if (target_item_id and target_item_id in schema.items_by_id) else ld.get("target_item_id")
        if ld_target is not None and ld_target not in schema.items_by_id:
            ld_target = None
        if ev_list is not None:
            return ld_target, list(ev_list)
        ce = ld.get("claim_evidence") or {}
        pe = ld.get("photo_evidence") or {}
        fallback_ev: List[Dict[str, Any]] = []
        if ce.get("quote"):
            fallback_ev.append({"type": "transcript", "quote": ce["quote"], "turn_id": ld.get("verified_turn_id") or ce.get("turn_id")})
        if pe.get("file"):
            fallback_ev.append({"type": "photo", "file": pe["file"]})
        return ld_target, fallback_ev

    return apply_listener_conflict_hook(
        ld=ld,
        schema=schema,
        items=items,
        transcript_segments=transcript_segments,
        apply_item_status=apply_item_status,
        ld_text=ld_text,
        user_overrides=user_overrides,
        ev_list=ev_list,
        target_item_id=target_item_id,
    )


def _set_choice(
    schema: ReonicChecklistSchema,
    items: Dict[str, Dict[str, Any]],
    item_id: Optional[str],
    value: Any,
    status: str,
    evidence: List[Dict[str, Any]],
    confidence: float,
    note: str,
) -> None:
    if not item_id or item_id not in schema.items_by_id:
        return
    spec = schema.items_by_id[item_id]
    part_ids: List[str] = []
    if spec.type == "Radio" and isinstance(value, str):
        pid = spec.part_id_for_text(value)
        if pid:
            part_ids = [pid]
    elif spec.type == "Checkbox" and isinstance(value, list):
        for v in value:
            pid = spec.part_id_for_text(str(v))
            if pid:
                part_ids.append(pid)
    items[item_id] = ChecklistAnswer(
        item_id=item_id,
        title=spec.title,
        type=spec.type,
        status=status,
        value=value,
        part_ids=part_ids,
        confidence=confidence,
        evidence=evidence,
        note=note,
    ).to_dict()


def _parse_cm_measurements(text: str) -> List[int]:
    """Extract plausible doorway/ceiling centimetre figures (e.g. '72 cm', '68 centimeters', '2.05 m')."""
    if not text:
        return []
    vals: List[int] = []
    for m in re.finditer(r"\b(\d{2,3})\s*(?:cm|centimet(?:er|re)s?)\b", text, flags=re.I):
        vals.append(int(m.group(1)))
    for m in re.finditer(r"\b([12]\.\d{1,2})\s*m\b", text, flags=re.I):
        vals.append(int(round(float(m.group(1)) * 100)))
    return vals


def _parse_labeled_dimensions_cm(text: str) -> Dict[str, Optional[Tuple[float, float]]]:
    """Parse labeled site dimensions with optional +/- tolerance into (min_cm, max_cm) intervals.
    Solves the <170 cm vaulted-cellar blind spot AND wires battery wall clearance cleanly."""
    if not text:
        return {"ceiling": None, "doorway": None, "battery": None}

    def _extract_for_cue(cue_pat: str) -> Optional[Tuple[float, float]]:
        # Pattern 1: cue followed by number (e.g. 'ceiling 165 cm', 'ceiling height 202 +/- 1 cm', 'ceiling 2.02 m')
        p_after = re.compile(
            rf"(?:{cue_pat})[^\d]{{0,24}}?(\d{{1,3}}(?:[.,]\d{{1,2}})?)\s*(?:(?:\+/-|±)\s*(\d{{1,2}}(?:[.,]\d{{1,2}})?))?\s*(cm|centimet(?:er|re)s?|zentimeter|m)\b",
            re.IGNORECASE,
        )
        # Pattern 2: number followed by cue (e.g. '202 +/- 1 cm ceiling', '72 cm narrow door', '1.65 m vaulted ceiling')
        p_before = re.compile(
            rf"\b(\d{{1,3}}(?:[.,]\d{{1,2}})?)\s*(?:(?:\+/-|±)\s*(\d{{1,2}}(?:[.,]\d{{1,2}})?))?\s*(cm|centimet(?:er|re)s?|zentimeter|m)\b[^\n,;.]{{0,24}}?(?:{cue_pat})",
            re.IGNORECASE,
        )
        candidates: List[Tuple[float, float]] = []
        for rx in (p_after, p_before):
            for m in rx.finditer(text):
                raw_v = float(m.group(1).replace(",", "."))
                unit = m.group(3).lower()
                scale = 100.0 if unit == "m" else 1.0
                val_cm = raw_v * scale
                tol_cm = float(m.group(2).replace(",", ".")) * (100.0 if (m.group(2) and unit == "m" and float(m.group(2).replace(",", ".")) < 1.0) else 1.0) if m.group(2) else 0.0
                if 15.0 <= val_cm <= 450.0:
                    candidates.append((val_cm - tol_cm, val_cm + tol_cm))
        if not candidates:
            return None
        # Conservative transport-path bottleneck: take the tightest (minimum max_cm) measured value
        return min(candidates, key=lambda iv: iv[1])

    # The passage line asks for both the narrowest width and the lowest height. Read "72 x 190 cm",
    # "72 by 190 cm", "0.72 x 1.90 m" (smaller = width, larger = height) and "190 cm high" (height).
    num = r"(\d{1,3}(?:[.,]\d{1,2})?)"
    unit_rx = r"(cm|centimet(?:er|re)s?|zentimeter|m)"
    pair_widths: List[Tuple[float, float]] = []
    pair_heights: List[Tuple[float, float]] = []
    for m in re.finditer(
        rf"\b{num}\s*(?:{unit_rx}\s*)?(?:x|×|by|mal)\s*{num}\s*{unit_rx}\b", text, re.IGNORECASE
    ):
        scale = 100.0 if m.group(4).lower() == "m" else 1.0
        a, b = float(m.group(1).replace(",", ".")) * scale, float(m.group(3).replace(",", ".")) * scale
        lo, hi = min(a, b), max(a, b)
        if 15.0 <= lo <= 450.0 and 15.0 <= hi <= 450.0:
            pair_widths.append((lo, lo))
            pair_heights.append((hi, hi))
    for m in re.finditer(rf"\b{num}\s*{unit_rx}\s+(?:high|tall|hoch)\b", text, re.IGNORECASE):
        v = float(m.group(1).replace(",", ".")) * (100.0 if m.group(2).lower() == "m" else 1.0)
        if 15.0 <= v <= 450.0:
            pair_heights.append((v, v))

    def _tightest(found: Optional[Tuple[float, float]], extra: List[Tuple[float, float]]) -> Optional[Tuple[float, float]]:
        cands = ([found] if found else []) + extra
        return min(cands, key=lambda iv: iv[1]) if cands else None

    return {
        "ceiling": _tightest(
            _extract_for_cue(r"ceiling|ceil|raumh[öo]he|deckenh[öo]he|cellar\s+height|basement\s+height|headroom"),
            pair_heights,
        ),
        "doorway": _tightest(
            _extract_for_cue(r"door(?:way)?|t[üu]r(?:breite)?|passage|wide|width|opening|narrow"), pair_widths
        ),
        "battery": _extract_for_cue(r"battery\s+(?:wall\s+)?clearance|wall\s+clearance|speicher\s+abstand"),
    }


SHARED_ELECTRICAL_ITEM_IDS = frozenset({
    KNOWN_ITEM_IDS["meter_replacement"],
    KNOWN_ITEM_IDS["enwg_14a"],
})

SHARED_ELECTRICAL_SLOT_IDS = frozenset({
    KNOWN_SLOT_IDS["meter_cabinet"],
})


def _infer_visit_scope(
    schema: ReonicChecklistSchema,
    items: Dict[str, Dict[str, Any]],
    photo_triages: List[PhotoTriage],
    transcript_segments: List[Dict[str, Any]],
) -> Dict[str, bool]:
    """Deterministically infer active PV / Heat Pump scope from site evidence ONLY (never client_context_md)."""
    tr_text = " ".join(s.get("text", "") for s in transcript_segments).lower()
    explicit_wants_hp = bool(
        re.search(
            r"\b(?:quote|want|need|add|install|get|looking\s+for|include|also)\b[^.,;\n]{0,36}\b(?:heat\s*pump|wärmepumpe|waermepumpe)\b"
            r"|\b(?:heat\s*pump|wärmepumpe|waermepumpe)\s+(?:as\s+well|too|also|and\s+pv|plus\s+pv)\b",
            tr_text,
        )
    )
    explicit_wants_pv = bool(
        re.search(
            r"\b(?:quote|want|need|add|install|get|looking\s+for|include|also)\b[^.,;\n]{0,36}\b(?:pv|photovoltaic|solar(?:\s+panels?|\s+system)?)\b"
            r"|\b(?:pv|solar)\s+(?:as\s+well|too|also|and\s+(?:a\s+)?heat\s*pump)\b",
            tr_text,
        )
    )
    explicit_hp_only = bool(
        re.search(r"\b(heat pump only|only (?:a |the )?heat pump|not looking for pv|don't (?:need|want) pv|no pv planned|already have (?:a )?(?:pv|solar))\b", tr_text)
    ) and not explicit_wants_pv
    explicit_pv_only = bool(
        re.search(r"\b(pv only|solar only|only (?:pv|solar)|no heat pump planned|not replacing .{0,20}heating|keeping our (?:gas|oil|heating))\b", tr_text)
    ) and not explicit_wants_hp

    pv_cats = {"roof_surface", "roof_tile", "scaffolding", "solar_thermal"}
    hp_cats = {"heating_system", "heating_nameplate", "indoor_hp_location", "outdoor_hp_location", "wall_penetration_inside", "wall_penetration_outside", "decentralized_dhw"}

    pv_photo_signal = any(pt.category in pv_cats for pt in photo_triages)
    hp_photo_signal = any(pt.category in hp_cats for pt in photo_triages)
    pv_text_signal = bool(re.search(r"\b(pv|photovoltaic|solar module|solar panel|kwp|inverter|roof tile|scaffolding|wallbox|battery storage)\b", tr_text))
    hp_text_signal = bool(re.search(r"\b(heat pump|wärmepumpe|r290|buffer tank|hot water tank|radiator|underfloor heating|boiler|oil tank|wall penetration|core hole)\b", tr_text))

    # Shared electrical items (meter cabinet replacement, § 14a EnWG) apply to BOTH PV and HP,
    # so filling meter_replacement from a meter cabinet photo MUST NOT falsely turn off HP!
    pv_item_signal = any(
        items.get(it.id, {}).get("status") in ("filled", "conflict")
        for it in schema.fillable_items
        if it.block_name.lower() == "pv"
        and it.id not in SHARED_ELECTRICAL_ITEM_IDS
        and "meter cabinet" not in it.segment_name.lower()
    )
    hp_item_signal = any(
        items.get(it.id, {}).get("status") in ("filled", "conflict")
        for it in schema.fillable_items
        if it.block_name.lower() == "heat pump"
        and it.id not in SHARED_ELECTRICAL_ITEM_IDS
    )

    has_pv = (pv_photo_signal or pv_text_signal or pv_item_signal or explicit_wants_pv) and not explicit_hp_only
    has_hp = (hp_photo_signal or hp_text_signal or hp_item_signal or explicit_wants_hp) and not explicit_pv_only

    # If scope is genuinely ambiguous / empty, keep both blocks active rather than silently dropping required checks
    if not has_pv and not has_hp:
        return {"pv": True, "hp": True}
    return {"pv": has_pv, "hp": has_hp}


def _infer_capture_scope(
    schema: ReonicChecklistSchema,
    items: Dict[str, Dict[str, Any]],
    photo_triages: List[PhotoTriage],
    transcript_segments: List[Dict[str, Any]],
    building_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, bool]:
    """Infer scope for capture-request gating ONLY (missing-photo flags & not_captured_yet_count).

    Council #21 admissibility boundary:
    - Never used for blind perception, checklist answer autofills, or Scope 0 statutory hazards.
    - Explicit live homeowner intent in transcript ALWAYS supersedes pre-visit client_context_md.
    - Explicit pre-visit scope intent in client_context_md suppresses out-of-scope capture nags even
      if a stray photo of existing equipment was snapped, while ambiguous/blank context keeps both active.
    """
    ev_scope = _infer_visit_scope(schema, items, photo_triages, transcript_segments)
    crm = (building_context or {}).get("crm_prior") if isinstance(building_context, dict) else None
    if not isinstance(crm, dict):
        return ev_scope

    # General checklist-block-driven semantic scope classifier (cached by sha256; runs once per unique note)
    raw_md = str(crm.get("raw_client_context_md") or "").strip()
    sem_scope: Optional[Dict[str, Any]] = None
    if raw_md:
        block_catalog = [
            (str(b.get("name") or ""), [str(s.get("name") or "") for s in (b.get("segments") or [])])
            for b in (schema.raw.get("blocks") or [])
            if isinstance(b, dict)
        ]
        sem_scope = classify_checklist_blocks_semantic(block_catalog, raw_md)

    if sem_scope and sem_scope.get("explicit_scope"):
        inc_low = {str(b).strip().lower() for b in (sem_scope.get("included_blocks") or [])}
        exc_low = {str(b).strip().lower() for b in (sem_scope.get("excluded_blocks") or [])}
        ctx_pv = ("pv" in inc_low) and ("pv" not in exc_low)
        ctx_hp = ("heat pump" in inc_low) and ("heat pump" not in exc_low)
        if not ctx_pv and not ctx_hp:
            ctx_pv = "pv" not in exc_low
            ctx_hp = "heat pump" not in exc_low
        if not ctx_pv and not ctx_hp:
            return {"pv": True, "hp": True}
    else:
        req = {str(x).strip().lower() for x in (crm.get("requested_scope") or []) if x}
        excl = {str(x).strip().lower() for x in (crm.get("excluded_scope") or []) if x}
        has_ctx_intent = bool(req & {"pv", "heat_pump", "battery", "wallbox"}) or bool(excl & {"pv", "heat_pump"})
        if not has_ctx_intent:
            return ev_scope

        ctx_pv = bool(req & {"pv", "battery", "wallbox"}) and ("pv" not in excl)
        ctx_hp = ("heat_pump" in req) and ("heat_pump" not in excl)
        if not ctx_pv and not ctx_hp:
            # Context excluded something without naming a valid target -> safe fallback
            ctx_pv = "pv" not in excl
            ctx_hp = "heat_pump" not in excl
        if not ctx_pv and not ctx_hp:
            return {"pv": True, "hp": True}

    # Site-first override: explicit live homeowner statement in transcript always wins over pre-visit notes
    # Ignore salesperson/interviewer turns, strip question clauses ('?'), and strip negated clauses ('don't want PV').
    _rep_speakers = {"salesperson", "rep", "sales rep", "interviewer", "berater", "verkäufer", "verkaeufer", "installer", "technician"}
    tr_statements: List[str] = []
    for s in transcript_segments:
        spk = str(s.get("speaker") or "").strip().lower()
        if spk in _rep_speakers:
            continue
        raw_t = str(s.get("text") or "").strip()
        if not raw_t:
            continue
        # Remove any question sentences/clauses containing '?'
        cleaned_t = re.sub(r"[^.!?\n]*\?", " ", raw_t).strip()
        if cleaned_t:
            tr_statements.append(cleaned_t)
    tr_text = " ".join(tr_statements).lower()
    if tr_text.strip():
        tr_positive = re.sub(
            r"\b(?:don['’]t|do\s+not|didn['’]t|won['’]t|not\s+(?:wanting|looking\s+for|planning|installing|replacing)|no|without|never|kein[en]?|nicht|ohne)\s+[^.,;\n]{0,50}",
            " ",
            tr_text,
        )
        tr_wants_hp = bool(
            re.search(
                r"\b(?:quote|want|need|add|install|get|looking\s+for|include|also)\b[^.,;\n]{0,36}\b(?:heat\s*pump|wärmepumpe|waermepumpe)\b"
                r"|\b(?:heat\s*pump|wärmepumpe|waermepumpe)\s+(?:as\s+well|too|also|and\s+pv|plus\s+pv)\b",
                tr_positive,
            )
        )
        tr_wants_pv = bool(
            re.search(
                r"\b(?:quote|want|need|add|install|get|looking\s+for|include|also)\b[^.,;\n]{0,36}\b(?:pv|photovoltaic|solar(?:\s+panels?|\s+system)?)\b"
                r"|\b(?:pv|solar)\s+(?:as\s+well|too|also|and\s+(?:a\s+)?heat\s*pump)\b",
                tr_positive,
            )
        )
        tr_hp_only = bool(
            re.search(
                r"\b(heat pump only|only (?:a |the )?heat pump|not looking for pv|don['’]t (?:need|want) (?:any )?(?:pv|solar)|do not (?:need|want) (?:any )?(?:pv|solar)|no pv planned)\b",
                tr_text,
            )
        ) and not tr_wants_pv
        tr_pv_only = bool(
            re.search(
                r"\b(pv only|solar only|only (?:pv|solar)|no heat pump planned|don['’]t (?:need|want) (?:a |any )?heat pump|not replacing .{0,20}heating)\b",
                tr_text,
            )
        ) and not tr_wants_hp

        if tr_wants_hp:
            ctx_hp = True
        if tr_wants_pv:
            ctx_pv = True
        if tr_hp_only:
            ctx_pv, ctx_hp = False, True
        elif tr_pv_only:
            ctx_pv, ctx_hp = True, False

    return {"pv": ctx_pv, "hp": ctx_hp}


def _slot_in_capture_scope(slot: Any, capture_scope: Dict[str, bool]) -> bool:
    """Return True if a required image slot belongs to the active capture scope.

    Open meter cabinet (fc1b7bf0) sits under block 'PV' in Reonic's template, but is shared electrical
    infrastructure required for both PV and Heat Pump visits (supported by Reonic's own HP-only visit).
    """
    if slot.part_id in SHARED_ELECTRICAL_SLOT_IDS:
        return bool(capture_scope.get("pv") or capture_scope.get("hp"))
    bname = slot.block_name.lower()
    if bname == "pv":
        return bool(capture_scope.get("pv"))
    if bname == "heat pump":
        return bool(capture_scope.get("hp"))
    return True


def resolve_visit(
    schema: ReonicChecklistSchema,
    photo_triages: List[PhotoTriage],
    transcript_claims: Dict[str, Dict[str, Any]],
    transcript_segments: Optional[List[Dict[str, Any]]] = None,
    user_overrides: Optional[Dict[str, Dict[str, Any]]] = None,
    transcript_flags: Optional[List[Dict[str, Any]]] = None,
    check_missing_photos: Optional[bool] = None,
    homeowner_followups: Optional[List[Dict[str, Any]]] = None,
    check_stage: str = "departure",
    firm_thresholds: Optional[Dict[str, int]] = None,
    listener_discrepancies: Optional[List[Dict[str, Any]]] = None,
    building_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Fuse visual evidence, transcript claims, pre-visit priors, and deterministic engineering rules."""
    user_overrides = user_overrides or {}
    transcript_segments = transcript_segments or []
    transcript_flags = transcript_flags or []
    listener_discrepancies = listener_discrepancies or []
    firm_thresholds = firm_thresholds or {}
    min_door_cm = int(firm_thresholds.get("min_doorway_width_cm", 74))
    min_ceil_cm = int(firm_thresholds.get("buffer_tank_min_ceiling_cm", 196))
    std_tank_cm = int(firm_thresholds.get("buffer_tank_standard_height_cm", 210))
    min_batt_cm = int(firm_thresholds.get("battery_min_wall_clearance_cm", 50))
    followups_out: List[Dict[str, Any]] = list(homeowner_followups or [])
    evaluate_missing_photos = bool(photo_triages) if check_missing_photos is None else bool(check_missing_photos)
    # Leaving with no photo at all: the departure check must still say what is missing (a mid-visit read stays quiet).
    if check_stage == "departure" and not photo_triages:
        evaluate_missing_photos = True
    flags: List[Dict[str, Any]] = []
    on_site_actions: List[Dict[str, Any]] = []

    def add_flag(f: FlagItem) -> None:
        # Deduplicate by (code, target_item_id, entity_id) so distinct physical assets (e.g. meter #1 vs meter #2) NEVER collapse!
        for existing in flags:
            if (
                existing["code"] == f.code
                and existing.get("target_item_id") == f.target_item_id
                and existing.get("entity_id") == f.entity_id
            ):
                return
        flags.append(f.to_dict())

    # 1. Initialize every fillable & signature item strictly as unknown / signature_human_only
    items: Dict[str, Dict[str, Any]] = {}
    for spec in schema.fillable_items:
        items[spec.id] = ChecklistAnswer(
            item_id=spec.id,
            title=spec.title,
            type=spec.type,
            status="unknown",
            value=None,
            part_ids=[],
            confidence=0.0,
            evidence=[],
            note="Not stated in transcript or visible in photos.",
        ).to_dict()
    for sg in schema.signature_items:
        items[sg.id] = ChecklistAnswer(
            item_id=sg.id,
            title=sg.title,
            type="Signature",
            status="signature_human_only",
            value=None,
            part_ids=[],
            confidence=1.0,
            evidence=[],
            note="Signature must be completed by a human on device.",
        ).to_dict()

    # 2. Populate from transcript claims (only valid schema items, never signatures)
    norm_transcript_claims = normalize_range_choice_claims(
        schema, transcript_claims, transcript_segments, transcript_flags=transcript_flags
    )
    for item_id, claim in norm_transcript_claims.items():
        if item_id not in schema.items_by_id:
            continue
        spec = schema.items_by_id[item_id]
        if spec.type == "Signature":
            continue
        status = claim.get("status", "unknown")
        if status == "filled" and claim.get("value") not in (None, "", []):
            _set_choice(
                schema,
                items,
                item_id,
                claim["value"],
                "filled",
                claim.get("evidence", []),
                float(claim.get("confidence", 0.8)),
                claim.get("note", "Extracted from site-visit conversation."),
            )
            if claim.get("needs_planner_confirm") is True:
                items[item_id]["needs_planner_confirm"] = True
            if claim.get("range_confirm_reason"):
                items[item_id]["range_confirm_reason"] = str(claim["range_confirm_reason"])
        elif claim.get("needs_planner_confirm") is True:
            items[item_id]["evidence"] = list(claim.get("evidence") or [])
            if claim.get("note"):
                items[item_id]["note"] = str(claim["note"])
            items[item_id]["needs_planner_confirm"] = True
            if claim.get("range_confirm_reason"):
                items[item_id]["range_confirm_reason"] = str(claim["range_confirm_reason"])

    # 3. Route photos into image slots & enforce photo-quality gate
    image_slots: Dict[str, List[str]] = {sl.part_id: [] for sl in schema.image_slots_in_order}
    primary_image_slots: Dict[str, List[PhotoTriage]] = {sl.part_id: [] for sl in schema.image_slots_in_order}
    photo_to_slot: Dict[str, str] = {}
    all_hazards: Dict[str, List[PhotoTriage]] = {}

    # Filter out non-hardware captures (brochures/manuals/screens) from physical slot/hazard/zone promotion
    hardware_triages: List[PhotoTriage] = []
    for pt in photo_triages:
        is_non_hw = getattr(pt, "capture_medium", "installed_physical_hardware") in (
            "printed_manual_or_brochure",
            "digital_screen_recapture",
        ) or "brochure_or_screen_not_hardware" in (pt.quality_issues or [])
        if is_non_hw:
            photo_to_slot[pt.file] = "none"
            primary_code, issue_codes = _select_primary_photo_issue(
                pt.quality_issues,
                fallback="brochure_or_screen_not_hardware",
            )
            retake_txt = _sanitize_photo_flag_line(
                pt.retake_instruction
                or pt.one_line_reason
                or (
                    "Photo shows a brochure/manual or screen rather than installed hardware. "
                    "Photograph the installed unit and its mounted Typenschild on site."
                ),
                primary_code,
            )
            add_flag(
                FlagItem(
                    type="photo_quality",
                    severity="high",
                    code="photo_brochure_not_hardware",
                    text=f"Photo {pt.file} needs on-site action ({primary_code}): {retake_txt}",
                    evidence=[{"type": "photo", "file": pt.file}],
                    retake_action=retake_txt,
                    entity_id=pt.object_label if pt.object_label != "primary" else None,
                    issue_codes=issue_codes,
                )
            )
            on_site_actions.append(
                {
                    "priority": "high",
                    "type": "retake_photo",
                    "file": pt.file,
                    "instruction": retake_txt,
                }
            )
            continue
        hardware_triages.append(pt)

        # Enforce M-0620 / German utility-seal safety invariant (verplombt) on EVERY closed-cover photo triage
        if any(h in ("closed_nar_cover", "closed_hak_cover") for h in pt.hazards) or "closed_cover" in pt.quality_issues:
            if "closed_hak_cover" in pt.hazards or pt.category == "hak_connection_box":
                pt.retake_instruction = (
                    "Cover is closed, so the inside isn't in the photo. "
                    "Never break a seal or unscrew a cover: if it's sealed or locked, the electrician will check it."
                )
            else:
                pt.retake_instruction = (
                    "Cover is closed, so the inside isn't in the photo. "
                    "If the door opens by hand, open it by hand and take the photo again. "
                    "Never break a seal or unscrew a cover: if it's sealed or locked, the electrician will check it."
                )
        for hz in pt.hazards:
            all_hazards.setdefault(hz, []).append(pt)

        if pt.quality == "retake_required" and pt.primary_slot_part_id == "none":
            photo_to_slot[pt.file] = "none"
            has_closed_unusable = "closed_cover" in (pt.quality_issues or []) or any(
                h in ("closed_nar_cover", "closed_hak_cover") for h in pt.hazards
            )
            primary_code, issue_codes = _select_primary_photo_issue(
                pt.quality_issues,
                fallback="closed_cover" if has_closed_unusable else "retake_required",
            )
            if has_closed_unusable and pt.retake_instruction:
                flag_line = pt.retake_instruction
            else:
                flag_line = _sanitize_photo_flag_line(
                    pt.retake_instruction or pt.one_line_reason,
                    primary_code,
                )
            is_sealed_unusable = has_closed_unusable and not bool(
                set(issue_codes) - {"closed_cover", "off_topic_cannot_tell"}
            )
            add_flag(
                FlagItem(
                    type="photo_quality",
                    severity="high",
                    code="photo_unusable_retake",
                    text=f"Photo {pt.file} needs on-site action ({primary_code}): {flag_line}",
                    evidence=[{"type": "photo", "file": pt.file}],
                    retake_action=None if is_sealed_unusable else flag_line,
                    entity_id=pt.object_label if pt.object_label != "primary" else None,
                    issue_codes=issue_codes,
                )
            )
            if not is_sealed_unusable:
                on_site_actions.append(
                    {
                        "priority": "high",
                        "type": "retake_photo",
                        "file": pt.file,
                        "instruction": flag_line,
                    }
                )
            continue

        # Assign valid photo to slot if slot exists in schema.
        # M-0397 fix: a closed meter cabinet cover (closed_cover / closed_nar_cover) does NOT satisfy
        # the "Open meter cabinet" slot, so keep image_slots[meter_cabinet] open until an open shot arrives.
        is_closed_cabinet_photo = (
            pt.primary_slot_part_id == KNOWN_SLOT_IDS["meter_cabinet"]
            and (
                "closed_cover" in (pt.quality_issues or [])
                or "closed_nar_cover" in (pt.hazards or [])
            )
        )
        assigned = (
            "none"
            if is_closed_cabinet_photo
            else (pt.primary_slot_part_id if pt.primary_slot_part_id in image_slots else "none")
        )
        photo_to_slot[pt.file] = assigned
        if assigned != "none" and pt.file not in image_slots[assigned]:
            image_slots[assigned].append(pt.file)
            primary_image_slots[assigned].append(pt)
        for sec in pt.secondary_slot_part_ids:
            if sec == KNOWN_SLOT_IDS["meter_cabinet"] and is_closed_cabinet_photo:
                continue
            if sec in image_slots and pt.file not in image_slots[sec]:
                image_slots[sec].append(pt.file)

        if pt.quality == "retake_required":
            capture_fixable_qa = {"dark", "blur", "too_zoomed_in", "flash_glare", "finger_obstruction"}
            has_capture_fixable_qa = bool(capture_fixable_qa.intersection(str(q).strip().lower() for q in pt.quality_issues))
            # Avoid duplicate closed-cover flags ONLY when closed_nar_cover is the sole issue (no capture-fixable defect).
            if "closed_nar_cover" in pt.hazards and not has_capture_fixable_qa:
                continue
            has_other_qa_issue = bool(set(pt.quality_issues) - {"closed_cover"})
            code = "photo_closed_cover" if ("closed_cover" in pt.quality_issues and not has_other_qa_issue) else "photo_quality_retake"
            # Council #21 / M-0620 safety: NEVER demand a retake or vibrate on a sealed closed cover!
            is_sealed_only = code == "photo_closed_cover" or (
                any(h in ("closed_nar_cover", "closed_hak_cover") for h in pt.hazards) and not has_other_qa_issue
            )
            is_hak_closed = "closed_hak_cover" in pt.hazards or pt.category == "hak_connection_box"
            primary_code, issue_codes = _select_primary_photo_issue(
                pt.quality_issues,
                fallback="closed_cover" if is_sealed_only else "retake_required",
            )
            if "closed_cover" in pt.quality_issues:
                if is_sealed_only:
                    safe_retake = (
                        "Cover is closed, so the inside isn't in the photo. "
                        "Never break a seal or unscrew a cover: if it's sealed or locked, the electrician will check it."
                        if is_hak_closed
                        else (
                            "Cover is closed, so the inside isn't in the photo. "
                            "If the door opens by hand, open it by hand and take the photo again. "
                            "Never break a seal or unscrew a cover: if it's sealed or locked, the electrician will check it."
                        )
                    )
                else:
                    safe_retake = (
                        "Retake with better lighting and a clear view. "
                        "Never break a seal or unscrew a cover: if it's sealed or locked, the electrician will check it."
                    )
            else:
                safe_retake = _sanitize_photo_flag_line(
                    pt.retake_instruction or pt.one_line_reason,
                    primary_code,
                )
            add_flag(
                FlagItem(
                    type="photo_quality",
                    severity="high" if "closed_cover" in pt.quality_issues else "medium",
                    code=code,
                    text=f"Photo {pt.file} needs on-site action ({primary_code}): {safe_retake}",
                    evidence=[{"type": "photo", "file": pt.file}],
                    retake_action=None if is_sealed_only else safe_retake,
                    entity_id=pt.object_label if pt.object_label != "primary" else None,
                    issue_codes=issue_codes,
                )
            )
            if not is_sealed_only:
                on_site_actions.append(
                    {
                        "priority": "high",
                        "type": "retake_photo",
                        "file": pt.file,
                        "instruction": safe_retake,
                    }
                )

    # 4. Fuse visual facts into checklist fields & detect Photo-vs-Transcript CONTRADICTIONS
    def fuse_field(
        item_key: str,
        title_hint: str,
        visual_val: Any,
        visual_photos: List[PhotoTriage],
        conflict_code: str,
        conflict_reason: str,
        eur_impact: Optional[str] = None,
        rule_citation: Optional[str] = None,
        prefer_status_if_no_conflict: str = "filled",
    ) -> None:
        item_id = _find_item_id(schema, item_key, title_hint)
        if not item_id:
            return
        cur = items[item_id]
        photo_ev = [{"type": "photo", "file": p.file, "label": p.category} for p in visual_photos]
        if cur["status"] == "unknown":
            _set_choice(
                schema,
                items,
                item_id,
                visual_val,
                prefer_status_if_no_conflict,
                photo_ev,
                0.9,
                f"Derived from photo evidence ({', '.join(p.file for p in visual_photos)}).",
            )
            return

        # Compare transcript claim vs visual evidence
        t_val = cur["value"]
        is_conflict = False
        if isinstance(visual_val, list) and isinstance(t_val, list):
            if set(map(str.lower, visual_val)) != set(map(str.lower, t_val)):
                is_conflict = True
        elif str(visual_val).strip().lower() != str(t_val).strip().lower():
            is_conflict = True

        if is_conflict:
            merged_ev = list(cur.get("evidence", [])) + photo_ev
            _set_choice(
                schema,
                items,
                item_id,
                visual_val,  # Photo usually beats spoken guess, flagged as conflict for human confirmation
                "conflict",
                merged_ev,
                0.85,
                f"CONFLICT: Transcript suggested '{t_val}', but photo shows '{visual_val}'. {conflict_reason}",
            )
            clean_title = str(cur.get("title") or "").rstrip("?").strip()
            add_flag(
                FlagItem(
                    type="conflict",
                    severity="high",
                    code=conflict_code,
                    target_item_id=item_id,
                    text=f"Photo vs. conversation conflict on '{clean_title}': transcript says '{t_val}', photo shows '{visual_val}'. {conflict_reason}",
                    evidence=merged_ev,
                    retake_action=f"Verify '{clean_title}' from site evidence before handoff.",
                    eur_impact=eur_impact,
                    rule_citation=rule_citation,
                )
            )
            on_site_actions.append(
                {
                    "priority": "high",
                    "type": "resolve_conflict",
                    "item_id": item_id,
                    "instruction": f"Conflict on {clean_title}: conversation noted '{t_val}', photo shows '{visual_val}'. Verify on site.",
                }
            )
        else:
            # Corroborated by BOTH sources -> boost confidence & attach both evidences
            cur["evidence"] = list(cur.get("evidence", [])) + photo_ev
            cur["confidence"] = min(0.98, max(float(cur.get("confidence", 0.8)), 0.95))

    # 4a. Meter cabinet replacement (VDE-AR-N 4100) — Multi-object aware (Council #21 fix: Cabinet #1 legacy
    # NEVER silences Cabinet #2 sealed cover! Distinct object_labels keep their own entity-scoped flags.)
    legacy_cab_photos = [
        p for p in hardware_triages if any(h in LEGACY_CABINET_HAZARDS for h in p.hazards)
    ]
    closed_nar_photos = [p for p in hardware_triages if "closed_nar_cover" in p.hazards]
    legacy_labels = {p.object_label for p in legacy_cab_photos}
    legacy_files = {p.file for p in legacy_cab_photos}
    if legacy_cab_photos:
        legacy_ent = legacy_cab_photos[0].object_label if len(legacy_labels) == 1 and legacy_cab_photos[0].object_label != "primary" else None
        fuse_field(
            "meter_replacement",
            "Meter cabinet replacement",
            "Yes",
            legacy_cab_photos,
            "conflict_meter_cabinet",
            "Legacy wooden backing board, porcelain DIAZED fuses, or analog Ferraris meter indicates likely VDE-AR-N 4100 cabinet replacement (electrician to confirm).",
            eur_impact="High cost class: likely meter cabinet replacement",
            rule_citation="VDE-AR-N 4100 (German meter cabinet technical connection rule)",
        )
        # Canonical 1-flag-per-anchor dedup: emit old_meter_cabinet_replacement only if conflict_meter_cabinet did not already fire
        if not any(f["code"] == "conflict_meter_cabinet" for f in flags):
            add_flag(
                FlagItem(
                    type="overlooked",
                    severity="high",
                    code="old_meter_cabinet_replacement",
                    target_item_id=_find_item_id(schema, "meter_replacement", "Meter cabinet replacement"),
                    text="Outdated meter cabinet (wooden board / screw fuses / legacy Ferraris meter): full replacement likely required under VDE-AR-N 4100 (electrician to confirm).",
                    evidence=[{"type": "photo", "file": p.file} for p in legacy_cab_photos],
                    eur_impact="High cost class: likely meter cabinet replacement",
                    rule_citation="VDE-AR-N 4100",
                    entity_id=legacy_ent,
                )
            )
    # Independent check (NOT elif!): preserve closed_nar_cover on any distinct cabinet (e.g. cabinet B while A is legacy)
    distinct_closed_nar = [
        p for p in closed_nar_photos
        if p.file not in legacy_files and (not legacy_cab_photos or (p.object_label != "primary" and p.object_label not in legacy_labels))
    ]
    if distinct_closed_nar:
        mc_id = _find_item_id(schema, "meter_replacement", "Meter cabinet replacement")
        if mc_id and items[mc_id]["status"] == "unknown":
            _set_choice(
                schema,
                items,
                mc_id,
                "Not sure",
                "needs_human",
                [{"type": "photo", "file": p.file} for p in distinct_closed_nar],
                0.55,
                "Modern upper cabinet seen, but lower NAR cover is closed; cannot verify SLS switch or AC surge protection (USS).",
            )
        # Group by object_label so 2 distinct sealed cabinets emit separate entity-keyed flags
        closed_by_ent: Dict[Optional[str], List[PhotoTriage]] = {}
        for p in distinct_closed_nar:
            ek = p.object_label if p.object_label != "primary" else None
            closed_by_ent.setdefault(ek, []).append(p)
        for ent_key, grp in closed_by_ent.items():
            ent_tag = f" [{ent_key}]" if ent_key else ""
            add_flag(
                FlagItem(
                    type="photo_quality",
                    severity="high",
                    code="closed_nar_cover_unverified",
                    target_item_id=mc_id,
                    text=(
                        f"Meter cabinet cover{ent_tag} is closed, so the inside isn't in the photo "
                        "(cannot verify SLS switch or surge protection). "
                        "If the door opens by hand, open it by hand and take the photo again. "
                        "Never break a seal or unscrew a cover: if it's sealed or locked, the electrician will check it."
                    ),
                    evidence=[{"type": "photo", "file": p.file} for p in grp],
                    retake_action=None,
                    eur_impact="Medium cost class: unverified electrical retrofit scope",
                    rule_citation="VDE-AR-N 4100 (German meter cabinet technical connection rule)",
                    entity_id=ent_key,
                )
            )

    # 4b. Corrugated fibre cement / possible asbestos roof (specialist to confirm)
    asbestos_photos = [p for p in photo_triages if "asbestos_suspected" in p.hazards]
    transcript_full_text = " ".join(s.get("text", "") for s in transcript_segments).lower()
    mentions_asbestos_era = bool(
        re.search(r"\b(asbestos|eternit|wellasbest|corrugated|seventies|197\d|198\d|fiber cement|fibre cement)\b", transcript_full_text)
    )
    mentions_unphotographed_annex = bool(
        re.search(r"(did not get a photo|no photo|never photographed|didn't photograph).{0,80}(annex|shed|garage|eternit|corrugated|roof)", transcript_full_text)
        or (mentions_asbestos_era and "did not walk behind" in transcript_full_text)
    )
    if asbestos_photos:
        add_flag(
            FlagItem(
                type="overlooked",
                severity="high",
                code="asbestos_roof_suspected",
                target_item_id=_find_item_id(schema, "tile_type", "Tile type"),
                text="Possible asbestos roof (corrugated grey fibre cement / Wellasbest): specialist inspection and lab verification required before PV mounting (TRGS 519).",
                evidence=[{"type": "photo", "file": p.file} for p in asbestos_photos],
                eur_impact="High cost class: possible asbestos remediation / roof scope change",
                rule_citation="TRGS 519 (specialist assessment required)",
            )
        )
        tile_id = _find_item_id(schema, "tile_type", "Tile type")
        if tile_id and items[tile_id]["status"] == "unknown":
            # Generalize across arbitrary Reonic templates (e.g. 'Other' vs 'Other (corrugated)')
            tile_spec = schema.items_by_id[tile_id]
            other_opt = next((opt for opt in tile_spec.option_texts if opt.lower().startswith("other")), "Other")
            _set_choice(
                schema,
                items,
                tile_id,
                other_opt,
                "needs_human",
                [{"type": "photo", "file": p.file} for p in asbestos_photos],
                0.9,
                "Corrugated fibre cement sheets detected (possible asbestos; specialist to confirm).",
            )
    elif mentions_asbestos_era and (mentions_unphotographed_annex or not any(p.category == "roof_tile" for p in photo_triages)):
        add_flag(
            FlagItem(
                type="overlooked",
                severity="high",
                code="asbestos_era_roof_no_photo",
                target_item_id=_find_item_id(schema, "tile_type", "Tile type"),
                text="Transcript mentions pre-1993 / 1970s / Eternit corrugated roof with NO close-up roof photo: possible asbestos risk (specialist to confirm under TRGS 519).",
                retake_action="Photograph the proposed annex/roof covering up close and verify installation year.",
                eur_impact="High cost class: possible asbestos assessment / roof scope change",
                rule_citation="TRGS 519 (specialist assessment required)",
            )
        )
        if mentions_unphotographed_annex:
            add_flag(
                FlagItem(
                    type="missing",
                    severity="high",
                    code="missing_annex_roof_photo",
                    target_item_id="ae350379-0ab5-5375-9d5c-ff9c5d21efd8",
                    text="Missing photo: proposed 1970s annex/garage roof surface mentioned in transcript was never photographed.",
                    retake_action="Photograph the annex roof surface before leaving site.",
                )
            )

    # 4c. Roof tile type from non-asbestos close-up photos
    tile_photos = [
        p for p in photo_triages
        if p.visual_facts.get("tile_type") in ("Beaver tail", "Flat tile", "Pantile", "Frankfurt pan tile")
    ]
    if tile_photos:
        # Prefer close-up tile photos over wide shots
        closeup_tiles = [p for p in tile_photos if p.category == "roof_tile"] or tile_photos
        detected_types = sorted({p.visual_facts["tile_type"] for p in closeup_tiles})
        if len(detected_types) == 1:
            fuse_field(
                "tile_type",
                "Tile type",
                detected_types[0],
                closeup_tiles,
                "conflict_tile_type",
                "Roof tile type determines hook/mounting hardware and breakage risk.",
            )
        else:
            tile_id = _find_item_id(schema, "tile_type", "Tile type")
            add_flag(
                FlagItem(
                    type="overlooked",
                    severity="medium",
                    code="mixed_roof_tile_types",
                    target_item_id=tile_id,
                    text=f"Multiple roof tile types detected across photos ({', '.join(detected_types)}): confirm main vs. dormer/annex mounting hardware.",
                    evidence=[{"type": "photo", "file": p.file} for p in closeup_tiles],
                )
            )
    if all_hazards.get("cracked_beaver_tail_tiles"):
        add_flag(
            FlagItem(
                type="overlooked",
                severity="high",
                code="cracked_fragile_roof_tiles",
                target_item_id=_find_item_id(schema, "tile_type", "Tile type"),
                text="Cracked/fractured red clay beaver-tail tiles observed: roof repair and specialized beaver-tail mounting hooks needed before PV install.",
                evidence=[{"type": "photo", "file": p.file} for p in all_hazards["cracked_beaver_tail_tiles"]],
                eur_impact="High cost class: roof repair / replacement tiles",
            )
        )

    # 4d. Existing solar thermal
    st_photos = [p for p in photo_triages if "existing_solar_thermal" in p.hazards or p.visual_facts.get("solar_thermal_present") is True]
    if st_photos:
        fuse_field(
            "solar_thermal",
            "solar thermal system",
            "Yes",
            st_photos,
            "conflict_solar_thermal",
            "Roof photo shows existing flat-plate solar thermal collectors occupying PV area.",
        )

    # 4e. Hot water supply (DHW storage tank vs. instantaneous/under-sink heater)
    def _has_dhw(p: PhotoTriage, needle: str) -> bool:
        val = p.visual_facts.get("hot_water_supply")
        if isinstance(val, list):
            return any(needle.lower() in str(x).lower() for x in val)
        if isinstance(val, str):
            return needle.lower() in val.lower()
        return False

    dhw_tank_photos = [
        p for p in photo_triages if _has_dhw(p, "storage tank") or p.visual_facts.get("dhw_tank_visible") is True
    ]
    dhw_inst_photos = [p for p in photo_triages if "decentralized_dhw_under_sink" in p.hazards or _has_dhw(p, "instantaneous")]
    if dhw_tank_photos and dhw_inst_photos:
        fuse_field(
            "hot_water",
            "How is hot water supplied",
            ["Storage tank for hot water", "Instantaneous water heater"],
            dhw_tank_photos + dhw_inst_photos,
            "conflict_hot_water_supply",
            "Photos show BOTH a central storage tank and a decentralized under-sink heater.",
        )
    elif dhw_tank_photos:
        fuse_field(
            "hot_water",
            "How is hot water supplied",
            ["Storage tank for hot water"],
            dhw_tank_photos,
            "conflict_hot_water_supply",
            "Boiler room photo shows a floor-standing storage tank while conversation mentioned another unit (both systems can serve the home; verify hot-water setup for the offer).",
        )
    elif dhw_inst_photos:
        fuse_field(
            "hot_water",
            "How is hot water supplied",
            ["Instantaneous water heater"],
            dhw_inst_photos,
            "conflict_hot_water_supply",
            "Photo shows a decentralized electric under-sink water heater; heat pump retrofit needs DHW scoping.",
        )

    # 4f. Scaffolding feasibility (only flag blocked if NO clean scaffolding photo exists for the primary access)
    scaff_blocked = [p for p in photo_triages if "scaffolding_blocked" in p.hazards and p.category == "scaffolding"]
    if scaff_blocked:
        fuse_field(
            "scaffolding",
            "Can scaffolding be put up",
            "No",
            scaff_blocked,
            "conflict_scaffolding",
            "Exterior photo shows unstable muddy slope, glass conservatory (Wintergarten), or heavy obstruction blocking standard scaffolding.",
            eur_impact="High cost class: special scaffolding / access equipment",
        )

    # 4g. Heritage / Denkmalschutz
    heritage_photos = [p for p in photo_triages if "heritage_building_suspected" in p.hazards]
    if heritage_photos:
        her_id = _find_item_id(schema, "heritage", "heritage protection")
        if her_id and items[her_id]["status"] == "filled" and str(items[her_id]["value"]).lower() == "no":
            add_flag(
                FlagItem(
                    type="conflict",
                    severity="high",
                    code="conflict_heritage_suspected",
                    target_item_id=her_id,
                    text="Homeowner stated building is not listed, but photo shows a historic half-timbered house (Fachwerkhaus): verify local Denkmalschutz permit before quoting.",
                    evidence=list(items[her_id]["evidence"]) + [{"type": "photo", "file": p.file} for p in heritage_photos],
                )
            )
            items[her_id]["status"] = "conflict"
        else:
            add_flag(
                FlagItem(
                    type="overlooked",
                    severity="high",
                    code="heritage_building_check",
                    target_item_id=her_id,
                    text="Historic half-timbered facade (Fachwerkhaus) detected: verify Denkmalschutz / heritage restrictions before designing PV or exterior HP.",
                    evidence=[{"type": "photo", "file": p.file} for p in heritage_photos],
                )
            )

    # 4h. Outdoor HP neighbor proximity & planner acoustic check
    narrow_alley_photos = [p for p in photo_triages if "narrow_neighbor_alley_noise" in p.hazards]
    if narrow_alley_photos:
        fuse_field(
            "hp_neighbor_distance",
            "neighbouring buildings",
            "< 5 m",
            narrow_alley_photos,
            "conflict_neighbor_distance",
            "Outdoor unit location sits close to neighbouring building/windows in a narrow passage: planner acoustic check and airflow clearance review needed.",
            rule_citation="Planner acoustic check (local noise limits for air-source heat pumps)",
        )
        add_flag(
            FlagItem(
                type="overlooked",
                severity="high",
                code="narrow_alley_ta_laerm_noise",
                target_item_id="590f2bc8-9e36-59d8-9a33-97c5f0a92c61",
                text="Outdoor heat pump unit close to neighbour windows in a narrow passage: planner acoustic check and cold-air recirculation check required.",
                evidence=[{"type": "photo", "file": p.file} for p in narrow_alley_photos],
                rule_citation="Planner acoustic check (local noise limits for air-source heat pumps)",
            )
        )

    # 4i. Deterministic Blind-Nameplate Manufacture Year vs. Spoken Boiler Age/Year Contradiction (Council #21)
    # Catches e.g. spoken "boiler is from 1995" / "30 years old" vs blind physical boiler_body nameplate year 2015
    # WITHOUT ever leaking transcript into vision prompts! Burner-unit plates are strictly excluded.
    nameplate_year_photos = [
        p for p in hardware_triages
        if p.category in ("heating_nameplate", "heating_system")
        and getattr(p, "component_scope", "whole_asset") != "burner_unit"
        and isinstance((p.visual_facts or {}).get("manufacture_year"), int)
    ]
    # Ruling R1 / M-0371 / M-0491: heater manufacture year / age conflict is retired and never emitted.

    # 5. CROSS-ITEM ENGINEERING CONSTRAINT GRAPH (Compound Blockers!)
    # Evaluate wallbox per-segment in chronological order (latest statement wins) + photo beats spoken denial!
    transcript_has_wallbox = False
    for seg in transcript_segments:
        stxt = (seg.get("text") or "").lower()
        if re.search(r"\b(no wallbox|don't (?:need|want|have) (?:a )?wallbox|without (?:a )?wallbox)\b", stxt):
            transcript_has_wallbox = False
        elif re.search(r"\b(wallbox|ev charger)\b", stxt):
            transcript_has_wallbox = True
    wallbox_photos = [p for p in photo_triages if p.category == "existing_wallbox" or "existing_wallbox" in p.hazards]
    has_wallbox = bool(wallbox_photos) or transcript_has_wallbox
    has_hp_intent = any(
        items[iid]["status"] != "unknown"
        for iid in (_find_item_id(schema, "hot_water", "hot water"), _find_item_id(schema, "hp_neighbor_distance", "neighbouring"))
        if iid
    ) or ("heat pump" in transcript_full_text) or bool(all_hazards.get("oil_tanks_disposal")) or bool(all_hazards.get("kitchen_cupboard_no_hp_space"))
    has_tight_hak = bool(all_hazards.get("tight_main_fuse_3x35a"))

    if has_hp_intent and has_wallbox and (has_tight_hak or legacy_cab_photos):
        add_flag(
            FlagItem(
                type="engineering_constraint",
                severity="high",
                code="compound_electrical_overload_hp_wallbox",
                target_item_id=_find_item_id(schema, "enwg_14a", "14a EnWG"),
                text="COMPOUND ELECTRICAL CHECK: Heat pump + EV wallbox on a 3x35A HAK or legacy meter cabinet exceeds standard continuous load margin. VNB capacity check + § 14a EnWG controllable load setup required.",
                evidence=[{"type": "photo", "file": p.file} for p in (all_hazards.get("tight_main_fuse_3x35a", []) + wallbox_photos + legacy_cab_photos)],
                eur_impact="High cost class: HAK/grid upgrade + § 14a control setup",
                rule_citation="§ 14a EnWG / VDE-AR-N 4100",
            )
        )
    elif has_hp_intent and has_wallbox and all_hazards.get("closed_hak_cover"):
        add_flag(
            FlagItem(
                type="overlooked",
                severity="high",
                code="unverified_hak_capacity_with_wallbox",
                target_item_id=_find_item_id(schema, "enwg_14a", "14a EnWG"),
                text="Unverified HAK main service capacity while combining heat pump + existing EV wallbox: document HAK rating label or request VNB capacity confirmation.",
                evidence=[{"type": "photo", "file": p.file} for p in (all_hazards.get("closed_hak_cover", []) + wallbox_photos)],
                eur_impact="Medium cost class: possible HAK capacity upgrade",
                rule_citation="§ 14a EnWG / VDE-AR-N 4100",
            )
        )

    # 5a-pre. Apply locked human planner overrides BEFORE compound clearance checks (Council #21 / Astra Q4):
    # A planner correcting '68 cm' -> '90 cm' (or entering '202 +/- 1 cm ceiling') immediately updates
    # downstream clearance evaluations and resolves conflicts on those overridden items!
    for item_id, ov in user_overrides.items():
        if item_id not in schema.items_by_id:
            continue
        spec = schema.items_by_id[item_id]
        if spec.type == "Signature":
            continue
        _set_choice(
            schema,
            items,
            item_id,
            ov.get("value"),
            ov.get("status", "filled"),
            list(items[item_id].get("evidence", [])) + [{"type": "user_edit", "note": ov.get("note", "Confirmed by user")}],
            1.0,
            ov.get("note", "Confirmed/edited by user."),
        )
        flags = [
            f for f in flags
            if not (f.get("type") == "conflict" and f.get("target_item_id") == item_id)
        ]
        on_site_actions = [
            a for a in on_site_actions
            if not (a.get("type") == "resolve_conflict" and a.get("item_id") == item_id)
        ]

    # 5b. Narrow passage / low ceiling / battery clearance vs. firm product sheet thresholds (interval-safe)
    pass_id = _find_item_id(schema, "narrow_passage", "narrowest and lowest passage")
    measured_ceil_iv: Optional[Tuple[float, float]] = None
    measured_door_iv: Optional[Tuple[float, float]] = None
    if pass_id and items[pass_id]["status"] == "filled":
        val_txt = str(items[pass_id]["value"])
        labeled_dims = _parse_labeled_dimensions_cm(val_txt)
        measured_ceil_iv = labeled_dims["ceiling"]
        measured_door_iv = labeled_dims["doorway"]
        measured_batt_iv = labeled_dims["battery"]

        clearance_failed = False
        clearance_high = False
        clearance_reasons: List[str] = []

        if measured_ceil_iv is not None:
            _ceil_scope = _infer_capture_scope(
                schema, items, photo_triages, transcript_segments, building_context=building_context
            )
            _hp_tank_applicable = ("tank" in val_txt.lower()) or (
                bool(building_context) and bool(_ceil_scope.get("hp", True))
            )
            ceil_req = max(min_ceil_cm, std_tank_cm) if _hp_tank_applicable else min_ceil_cm
            c_eval = evaluate_clearance_interval(
                IntervalCM(measured_ceil_iv[0], measured_ceil_iv[1], source="site_measurement", axis="ceiling_height"),
                required_min_cm=ceil_req,
                is_measured=True,
            )
            if c_eval["verdict"] == "fail":
                clearance_failed = True
                clearance_high = clearance_high or (measured_ceil_iv[1] < max(175, ceil_req - 4))
                clearance_reasons.append(c_eval["reason"])

        if measured_door_iv is not None:
            d_eval = evaluate_clearance_interval(
                IntervalCM(measured_door_iv[0], measured_door_iv[1], source="site_measurement", axis="doorway_width"),
                required_min_cm=min_door_cm,
                is_measured=True,
            )
            if d_eval["verdict"] == "fail":
                clearance_failed = True
                clearance_high = clearance_high or (measured_door_iv[1] < max(60, min_door_cm - 2))
                clearance_reasons.append(d_eval["reason"])

        if measured_batt_iv is not None:
            b_eval = evaluate_clearance_interval(
                IntervalCM(measured_batt_iv[0], measured_batt_iv[1], source="site_measurement", axis="battery_clearance"),
                required_min_cm=min_batt_cm,
                is_measured=True,
            )
            if b_eval["verdict"] == "fail":
                clearance_failed = True
                clearance_reasons.append(b_eval["reason"])

        # Fallback for unlabeled short numeric strings (e.g. '68 cm / 2.02 m') preserving backward compatibility
        if measured_ceil_iv is None and measured_door_iv is None and measured_batt_iv is None:
            cms = _parse_cm_measurements(val_txt)
            if any(c < min_door_cm for c in cms) or any(170 <= c < min_ceil_cm for c in cms):
                clearance_failed = True
                clearance_high = any(c < max(60, min_door_cm - 2) for c in cms) or any(170 <= c < max(175, min_ceil_cm - 4) for c in cms)

        if clearance_failed:
            reason_suffix = f" {' '.join(clearance_reasons)}" if clearance_reasons else ""
            add_flag(
                FlagItem(
                    type="engineering_constraint",
                    severity="high" if clearance_high else "medium",
                    code="narrow_passage_tank_clearance",
                    target_item_id=pass_id,
                    text=f"Tight passage/ceiling dimensions ({items[pass_id]['value']}) vs. firm spec (door >= {min_door_cm} cm, ceiling >= {min_ceil_cm} cm): special low-profile tank or handling equipment required.{reason_suffix}",
                    evidence=items[pass_id].get("evidence", []),
                    eur_impact="Medium cost class: special low tank / handling equipment",
                )
            )

    # 5c. Kitchen cupboard combi boiler -> zero indoor unit space
    if all_hazards.get("kitchen_cupboard_no_hp_space"):
        add_flag(
            FlagItem(
                type="engineering_constraint",
                severity="high",
                code="kitchen_combi_no_indoor_space",
                target_item_id=_find_item_id(schema, "narrow_passage", "narrowest and lowest passage"),
                text="Current gas combi boiler is recessed inside a kitchen cupboard: no space for heat pump indoor unit or DHW/buffer tank. Full relocation and pipe rerouting required.",
                evidence=[{"type": "photo", "file": p.file} for p in all_hazards["kitchen_cupboard_no_hp_space"]],
                eur_impact="High cost class: indoor unit relocation & plumbing reroute",
            )
        )

    # 5d. Other high-value physical hazards (strictly safe German utility-seal wording)
    hazard_flag_map = [
        ("exposed_live_hak", "high", "Exposed live NH fuses inside unsealed HAK (electrical safety hazard; utility seal broken).", None),
        (
            "closed_hak_cover",
            "medium",
            "House connection box (HAK) cover is closed, so the inside isn't in the photo (main fuse rating cannot be verified). "
            "Never break a seal or unscrew a cover: if it's sealed or locked, the electrician will check it.",
            None,
        ),
        ("oil_tanks_disposal", "medium", "Existing heating oil tanks detected: include certified tank cleaning & disposal in heat pump quote.", None),
        ("r290_basement_window_zone", "medium", "Low basement windows beside proposed outdoor HP wall: check R290 (propane) safety protection zone.", None),
        ("core_drill_pipe_electrical_risk", "high", "Marked interior core-drill spot sits dangerously close to vertical copper pipe and electrical cabinet.", "Verify wall routing with line detector and shift core-drill mark."),
        ("overhead_power_lines", "medium", "Overhead power/utility lines or roof mast (Dachstander) near roofline: check crane/scaffolding safety clearances and shading.", None),
        ("room_clutter_fire_risk", "medium", "Boiler room heavily cluttered (cardboard boxes under gas boiler): homeowner must clear floor space before installation.", None),
    ]
    for h_code, sev, msg, retake in hazard_flag_map:
        if all_hazards.get(h_code):
            add_flag(
                FlagItem(
                    type="overlooked",
                    severity=sev,
                    code=h_code,
                    text=msg,
                    evidence=[{"type": "photo", "file": p.file} for p in all_hazards[h_code]],
                    retake_action=retake,
                )
            )

    # 5e. Fuse POSITIVE Photo quality check Checkboxes (148134d0 PV / 025b3032 HP) from Stage 1/2 vision QA.
    # Both checkboxes live inside "Step 1 - Registration with the grid operator" (meter cabinet / HAK documentation).
    # Distinguish photographic defects (blur/glare/dark/finger) from content-only closed_cover so closed NAR
    # covers do NOT falsely wipe out lighting/reflection checks, while unusable/severe photographic defects
    # cleanly yield value=[] (none pass).
    if photo_triages:
        photo_defect_tags = {"blur", "sun_glare", "flash_glare", "dark", "finger_obstruction"}
        has_unusable_photo_defect = any(
            pt.category == "unusable"
            or (
                pt.quality == "retake_required"
                and bool(set(pt.quality_issues or []) & photo_defect_tags)
                and "closed_cover" not in (pt.quality_issues or [])
            )
            for pt in photo_triages
        )
        grid_reg_photos = [
            pt for pt in photo_triages if pt.category in ("meter_cabinet", "hak_connection_box")
        ]
        lighting_scope = grid_reg_photos or photo_triages
        lighting_issues = set()
        for pt in lighting_scope:
            lighting_issues.update(pt.quality_issues or [])
        for pt in photo_triages:
            if pt.quality == "retake_required":
                lighting_issues.update(set(pt.quality_issues or []) & photo_defect_tags)
        all_q_issues = set()
        for pt in photo_triages:
            all_q_issues.update(pt.quality_issues or [])

        photo_evs = [{"type": "photo", "file": pt.file, "label": pt.category} for pt in (grid_reg_photos or photo_triages)[:3]]
        pq_scope = _infer_visit_scope(schema, items, photo_triages, transcript_segments)
        pq_items = [it for it in schema.fillable_items if it.type == "Checkbox" and "photo quality" in it.title.lower()]
        for pq_spec in pq_items:
            if items[pq_spec.id]["status"] != "unknown":
                continue
            seg_low = pq_spec.segment_name.lower()
            if "pv" in seg_low and not pq_scope["pv"]:
                continue
            if "heat pump" in seg_low and not pq_scope["hp"]:
                continue
            if not grid_reg_photos and not has_unusable_photo_defect:
                continue
            if has_unusable_photo_defect:
                _set_choice(
                    schema,
                    items,
                    pq_spec.id,
                    [],
                    "filled",
                    photo_evs,
                    0.9,
                    "Severe photographic defect detected (blur, glare, or obstruction); none of the quality checks pass.",
                )
                continue
            passed_opts: List[str] = []
            for opt in pq_spec.option_texts:
                ol = opt.lower()
                if "reflection" in ol and not (lighting_issues & {"flash_glare", "sun_glare"}):
                    passed_opts.append(opt)
                elif "brightness" in ol and "dark" not in lighting_issues:
                    passed_opts.append(opt)
                elif "finger" in ol and not (all_q_issues & {"finger_obstruction", "obstructed"}) and "closed_cover" not in lighting_issues:
                    passed_opts.append(opt)
                elif (
                    "different angles" in ol
                    and (len(grid_reg_photos) >= 2 or (len(photo_triages) >= 4 and not (all_q_issues & {"obstructed", "closed_cover"})))
                    and not (all_q_issues & {"too_zoomed_in", "pillarbox_crop", "blur"})
                ):
                    passed_opts.append(opt)
            _set_choice(
                schema,
                items,
                pq_spec.id,
                passed_opts,
                "filled",
                photo_evs,
                0.9,
                "Verified from Stage 1/2 photo quality inspection across captured visit photos.",
            )

    # 6. Overrides already applied before Step 5b compound clearances; ensure any late conflict on overridden items stays cleared.
    for item_id in user_overrides.keys():
        flags = [
            f for f in flags
            if not (f.get("type") == "conflict" and f.get("target_item_id") == item_id)
        ]
        on_site_actions = [
            a for a in on_site_actions
            if not (a.get("type") == "resolve_conflict" and a.get("item_id") == item_id)
        ]

    # Semantic topic-bucket table shared by Stage 3 transcript flags (6b) AND stateless listener discrepancies (6c)
    topic_buckets = [
        ("meter_cabinet", ("meter cabinet", "meter_cabinet", "fuse box", "wooden board", "ferraris", "nar cover", "vde-ar-n", "diazed", "neozed")),
        ("asbestos", ("asbestos", "eternit", "wellasbest", "corrugated", "trgs 519")),
        ("hot_water", ("hot water", "dhw", "storage tank", "instantaneous")),
        ("solar_thermal", ("solar thermal", "collectors")),
        ("scaffolding", ("scaffolding", "conservatory", "wintergarten")),
        ("narrow_passage", ("narrow passage", "door width", "ceiling height", "buffer tank", "kippmass", "kippmaß")),
        ("hak_wallbox", ("hak", "3x35", "wallbox", "overload", "nh fuse")),
        ("roof_tile", ("beaver tail", "cracked tile", "roof tile")),
        ("heritage", ("heritage", "denkmalschutz", "fachwerk")),
        ("neighbor_alley", ("narrow alley", "ta lärm", "ta larm", "neighbor distance")),
        ("r290", ("r290", "light well", "lichtschacht", "basement window")),
        ("oil_tank", ("oil tank", "oil stain", "heating oil", "tank disposal")),
        ("core_drill", ("core drill", "core-drill", "copper pipe", "wall penetration")),
        ("overhead_lines", ("overhead", "power line", "dachständer", "dachstander", "roof mast")),
        ("clutter", ("clutter", "cardboard", "clear floor", "boxes under")),
        ("kitchen_combi", ("kitchen cupboard", "combi boiler", "no indoor space")),
        ("photo_quality", ("blur", "glare", "retake", "unusable photo", "too dark", "pillarbox", "cropped")),
    ]

    def _bucket(text_s: str) -> Optional[str]:
        tl = text_s.lower()
        for bname, kws in topic_buckets:
            if any(k in tl for k in kws):
                return bname
        return None

    def _extend_unique_evidence(target_ev: List[Dict[str, Any]], incoming: List[Dict[str, Any]]) -> None:
        seen_ev = {json.dumps(e, sort_keys=True, ensure_ascii=False) for e in target_ev if isinstance(e, dict)}
        for ev in incoming:
            if not isinstance(ev, dict):
                continue
            sig = json.dumps(ev, sort_keys=True, ensure_ascii=False)
            if sig not in seen_ev:
                seen_ev.add(sig)
                target_ev.append(ev)

    # 6b. Merge grounded transcript-level flags (Stage 3) without duplicating deterministic flags
    # or ever modifying unknown checklist fields.
    for tf in transcript_flags:
        if not isinstance(tf, dict):
            continue
        f_type = str(tf.get("type") or "overlooked").strip().lower()
        if f_type not in ("missing", "conflict", "overlooked", "engineering_constraint"):
            continue
        f_code = str(tf.get("code") or f"transcript_{f_type}").strip().lower()
        if f_code.startswith("missing_photo"):
            continue  # Missing-photo slots are enforced deterministically in step 7
        # Ruling R1 / M-0491: never emit retired heater/boiler age flags from any stage
        if "boiler_age" in f_code or "heater_age" in f_code:
            continue
        f_text = str(tf.get("text") or "").strip()
        if not f_text:
            continue
        # Ruling R2 / M-0491 / M-0476: strip em dashes and '?' from model-generated flag copy
        f_text = f_text.replace("\u2014", " - ").replace("?", ".")
        f_text = re.sub(r"\s{2,}", " ", f_text).strip()
        f_target = tf.get("target_item_id")
        if f_target is not None and f_target not in schema.items_by_id:
            f_target = None
        f_sev = str(tf.get("severity") or "medium").strip().lower()
        if f_sev not in ("high", "medium", "low"):
            f_sev = "medium"
        # Skip if deterministic stage already flagged same target_item_id (canonical 1-flag-per-anchor) or user resolved conflict
        if f_type == "conflict" and f_target and f_target in user_overrides:
            continue
        if f_target and any(existing.get("target_item_id") == f_target for existing in flags):
            continue
        # M-0932: never let a model-generated 'missing' transcript flag claim an already-filled passage
        # was not measured (e.g. 82 cm spoken -> false cellar_passage_dimensions_missing), while still
        # allowing specific missing sub-dimension flags (e.g. missing_passage_height when only width was said).
        if f_type == "missing" and pass_id:
            pass_item_6b = items.get(pass_id)
            if pass_item_6b and pass_item_6b.get("status") == "filled":
                low_pf = f"{f_code} {f_text}".lower()
                targets_passage = (f_target == pass_id) or any(
                    k in low_pf
                    for k in ("passage", "doorway", "cellar door", "kellertür", "kellertuer", "durchgang")
                )
                if targets_passage:
                    pdims = _parse_labeled_dimensions_cm(str(pass_item_6b.get("value") or ""))
                    has_w = pdims.get("doorway") is not None
                    has_h = pdims.get("ceiling") is not None
                    asks_h_only = any(k in low_pf for k in ("height", "höhe", "hoehe", "ceiling")) and not any(
                        k in low_pf for k in ("width", "breite")
                    )
                    asks_w_only = any(k in low_pf for k in ("width", "breite")) and not any(
                        k in low_pf for k in ("height", "höhe", "hoehe", "ceiling")
                    )
                    if (has_w and has_h) or (has_w and not asks_h_only) or (has_h and not asks_w_only):
                        continue
        tf_bucket = _bucket(f"{f_code} {f_text}")
        if tf_bucket:
            dup_existing = next((ex for ex in flags if _bucket(f"{ex.get('code', '')} {ex.get('text', '')}") == tf_bucket), None)
            if dup_existing is not None:
                # Fold grounded transcript evidence into the existing deterministic flag instead of double-counting!
                if isinstance(tf.get("evidence"), list):
                    _extend_unique_evidence(dup_existing.setdefault("evidence", []), tf["evidence"])
                continue
        # Route low-severity or administrative/commercial omissions to homeowner_followups instead of alert spam
        low_ft = f"{f_code} {f_text}".lower()
        if (
            f_type == "missing"
            and (
                f_sev == "low"
                or any(
                    k in low_ft
                    for k in (
                        "date of birth", "dob", "power of attorney", "poa", "iban", "bic",
                        "competing offer", "signature", "email", "phone number", "billing address",
                    )
                )
            )
        ):
            followups_out.append({"code": f_code, "target_item_id": f_target, "text": f_text, "evidence": tf.get("evidence") or []})
            continue
        add_flag(
            FlagItem(
                type=f_type,
                severity=f_sev,
                code=f_code,
                target_item_id=f_target,
                text=f_text,
                evidence=tf.get("evidence") if isinstance(tf.get("evidence"), list) else [],
            )
        )

    # 6c. Merge verified stateless listener module discrepancies into planner flags & on-site actions (Opus #6 + Agent H M-0311 #2 dedup)
    _overridden_buckets = {
        b for b in (
            _bucket(schema.items_by_id[iid].title)
            for iid in user_overrides.keys()
            if iid in schema.items_by_id
        )
        if b
    }
    for idx_ld, ld in enumerate(listener_discrepancies):
        if not isinstance(ld, dict):
            continue
        ld_status = str(ld.get("status") or "conflict").lower()
        ld_code = str(ld.get("code") or f"listener_discrepancy_{idx_ld + 1}")
        # Ruling R1 / M-0491: never emit retired heater/boiler age flags
        if "boiler_age" in ld_code.lower() or "heater_age" in ld_code.lower():
            continue
        ld_text = str(ld.get("text") or ld.get("summary") or ld.get("mismatch_note") or "Listener discrepancy detected between speech and photo.").strip()
        # M-0476: strip em dashes and R2-adjacent "confirm privately" phrasing from user-facing flag text
        ld_text = ld_text.replace("\u2014", " - ").replace("  ", " ")
        ld_text = re.sub(r"\s*[-,;:]?\s*confirm\s+privately\.?", "", ld_text, flags=re.IGNORECASE).strip()
        ld_text = re.sub(r"\s+([.,;:])", r"\1", ld_text)
        if ld_text and not ld_text.endswith("."):
            ld_text += "."
        pe = ld.get("photo_evidence") or {}
        ld_target, ev_list = _listener_conflict_evidence_hook(
            ld, schema, items, transcript_segments, apply_item_status=False
        )
        is_confirm = ld_status == "needs_confirmation"
        ld_bucket = _bucket(f"{ld_code} {ld_text}")
        # M-0476 / R9 C7: if the user already overrode the target item (or its topic bucket) via /api/refine,
        # the listener conflict is resolved and MUST NOT remain unresolved!
        if (ld_target and ld_target in user_overrides) or (ld_bucket and ld_bucket in _overridden_buckets):
            continue
        # Deduplicate against pre-existing non-listener conflict flags on same target_item_id or semantic topic bucket (prevents duplicate meter-cabinet conflict!)
        dup_conflict = None
        if ld_target:
            dup_conflict = next(
                (
                    ex for ex in flags
                    if ex.get("type") == "conflict"
                    and not str(ex.get("code") or "").startswith("listener_")
                    and ex.get("target_item_id") == ld_target
                ),
                None,
            )
        if dup_conflict is None and ld_bucket:
            dup_conflict = next(
                (
                    ex for ex in flags
                    if ex.get("type") == "conflict"
                    and not str(ex.get("code") or "").startswith("listener_")
                    and _bucket(f"{ex.get('code', '')} {ex.get('text', '')}") == ld_bucket
                ),
                None,
            )
        if dup_conflict is not None:
            _extend_unique_evidence(dup_conflict.setdefault("evidence", []), ev_list)
            for act in on_site_actions:
                if act.get("type") == "resolve_conflict" and (
                    (dup_conflict.get("target_item_id") and act.get("item_id") == dup_conflict.get("target_item_id"))
                    or (ld_bucket and _bucket(str(act.get("instruction") or "")) == ld_bucket)
                ):
                    _extend_unique_evidence(act.setdefault("evidence", []), ev_list)
                    break
            if not is_confirm:
                _listener_conflict_evidence_hook(
                    ld,
                    schema,
                    items,
                    transcript_segments,
                    apply_item_status=True,
                    ld_text=ld_text,
                    user_overrides=user_overrides,
                    ev_list=ev_list,
                    target_item_id=dup_conflict.get("target_item_id") or ld_target,
                )
            continue
        # If listener found a conflict on the same topic as a weaker non-conflict overlooked flag (e.g. old_meter_cabinet_replacement),
        # keep one canonical flag by folding the overlooked photo evidence into the conflict flag instead of double-flagging!
        if not is_confirm and ld_bucket:
            weaker_idx = next(
                (
                    i for i, ex in enumerate(flags)
                    if ex.get("type") == "overlooked" and _bucket(f"{ex.get('code', '')} {ex.get('text', '')}") == ld_bucket
                ),
                None,
            )
            if weaker_idx is not None:
                weaker = flags.pop(weaker_idx)
                _extend_unique_evidence(ev_list, weaker.get("evidence") or [])
                if ld_target is None and weaker.get("target_item_id"):
                    ld_target = weaker["target_item_id"]
        add_flag(
            FlagItem(
                type="overlooked" if is_confirm else "conflict",
                severity="medium" if is_confirm else "high",
                code=ld_code,
                target_item_id=ld_target,
                text=ld_text,
                evidence=ev_list,
                disposition="unresolved",
            )
        )
        if not is_confirm:
            _listener_conflict_evidence_hook(
                ld,
                schema,
                items,
                transcript_segments,
                apply_item_status=True,
                ld_text=ld_text,
                user_overrides=user_overrides,
                ev_list=ev_list,
                target_item_id=ld_target,
            )
        if not is_confirm and ev_list:
            on_site_actions.append(
                {
                    "priority": "high",
                    "type": "resolve_conflict",
                    "file": pe.get("file"),
                    "item_id": ld_target,
                    "instruction": ld_text,
                    "evidence": ev_list,
                }
            )

    # 7. Evaluate ConditionalAction visibility, enforce hidden-item abstention, & scope-gate missing REQUIRED photos
    visible_ids = schema.visible_item_ids(items, image_slots)
    # Strictly enforce hidden items in arbitrary conditional checklists (signatures permanently remain signature_human_only, value=None).
    for iid in list(items.keys()):
        if iid not in visible_ids and items[iid].get("type") != "Signature":
            items[iid]["status"] = "hidden_not_applicable"
            items[iid]["value"] = None
            items[iid]["part_ids"] = []
            items[iid]["evidence"] = []
            items[iid]["note"] = "Hidden by checklist ConditionalAction rule."
            items[iid]["needs_planner_confirm"] = False
            items[iid].pop("range_confirm_reason", None)
    # Council #21 Statutory Independence: NEVER silence Scope 0 federal safety/law flags even if a firm hides the item!
    flags = [
        f for f in flags
        if f.get("target_item_id") is None
        or f.get("target_item_id") in visible_ids
        or f.get("code") in SCOPE0_STATUTORY_CODES
    ]

    visit_scope = _infer_capture_scope(
        schema, items, photo_triages, transcript_segments, building_context=building_context
    )

    def _item_in_capture_scope(spec: Any, capture_scope: Dict[str, bool]) -> bool:
        """Return True if a checklist item belongs to the active offer scope.
        Shared electrical infrastructure (meter cabinet / HAK) stays in scope for both PV and Heat Pump."""
        if spec.id in (KNOWN_ITEM_IDS.get("meter_replacement"), KNOWN_ITEM_IDS.get("meter_180")):
            return bool(capture_scope.get("pv") or capture_scope.get("hp"))
        bname = (spec.block_name or "").lower()
        seg_low = (spec.segment_name or "").lower()
        # A segment inside the PV or Heat pump block belongs to that block ("PV: Customer basics",
        # "PV: Meter cabinet"); the keyword rule covers only segments outside both blocks.
        if bname not in ("pv", "heat pump") and any(k in seg_low for k in ("meter", "connection box", "electrical", "basic customer")):
            return bool(capture_scope.get("pv") or capture_scope.get("hp"))
        if any(p.get("id") in SHARED_ELECTRICAL_SLOT_IDS for p in (spec.parts or [])):
            return bool(capture_scope.get("pv") or capture_scope.get("hp"))
        if bname == "pv":
            return bool(capture_scope.get("pv"))
        if bname == "heat pump":
            return bool(capture_scope.get("hp"))
        return True

    # C5 scope visibility: mark unfilled out-of-scope items as hidden_not_applicable so e.g. PV items are
    # shown as "not part of this offer" and never counted as missing on a heat-pump-only visit.
    # Never overwrite already filled/conflict/needs_human site evidence or human-only Signatures!
    for iid, spec in schema.items_by_id.items():
        if iid not in items or iid not in visible_ids or items[iid].get("type") == "Signature":
            continue
        if (
            not _item_in_capture_scope(spec, visit_scope)
            and items[iid].get("status") in ("unknown", "missing")
            and not items[iid].get("needs_planner_confirm")
        ):
            items[iid]["status"] = "hidden_not_applicable"
            items[iid]["note"] = "Not part of this offer (out of visit scope)."

    solar_thermal_item_id = _find_item_id(schema, "solar_thermal", "solar thermal system")
    solar_thermal_confirmed_yes = bool(
        solar_thermal_item_id
        and items.get(solar_thermal_item_id, {}).get("status") in ("filled", "conflict")
        and str(items[solar_thermal_item_id].get("value") or "").strip().lower() == "yes"
    )
    has_excluded_roof_mention = bool(
        re.search(r"\b(not to cover|no panels on|leave .{0,20} empty|exclude .{0,20} roof|north side stays)\b", transcript_full_text)
    )
    PRIMARY_CRITICAL_SLOTS = {
        KNOWN_SLOT_IDS["meter_cabinet"],
        KNOWN_SLOT_IDS["roof_cover"],
        KNOWN_SLOT_IDS["roof_tile"],
        KNOWN_SLOT_IDS["heating_nameplate"],
    }

    # Explicit per-slot status table (accepted | review | missing | not_applicable) for iOS & planner handoff
    image_slot_status: Dict[str, str] = {}
    for slot in schema.image_slots_in_order:
        in_vis = slot.item_id in visible_ids
        in_cap = _slot_in_capture_scope(slot, visit_scope)
        is_excl_roof = slot.part_id == "2c95929f-d463-5c62-8cac-580e903295d5" and not has_excluded_roof_mention
        is_unconf_st = slot.part_id == KNOWN_SLOT_IDS["solar_thermal"] and not solar_thermal_confirmed_yes
        if not in_vis or not in_cap or is_excl_roof or is_unconf_st:
            image_slot_status[slot.part_id] = "not_applicable"
            continue
        slot_photos = list(primary_image_slots.get(slot.part_id, []))
        vp = [p for p in slot_photos if p.quality not in ("retake_required", "not_checked")]
        if slot.part_id == KNOWN_SLOT_IDS["roof_tile"]:
            vp = [p for p in vp if "asbestos_suspected" not in p.hazards]
        has_closed_meter = False
        if slot.part_id == KNOWN_SLOT_IDS["meter_cabinet"]:
            vp = [
                p
                for p in vp
                if "closed_cover" not in (p.quality_issues or [])
                and "closed_nar_cover" not in (p.hazards or [])
            ]
            has_closed_meter = any(
                p.category == "meter_cabinet"
                and ("closed_cover" in (p.quality_issues or []) or "closed_nar_cover" in (p.hazards or []))
                for p in photo_triages
            )
        if vp:
            image_slot_status[slot.part_id] = "accepted"
        elif slot_photos or has_closed_meter:
            image_slot_status[slot.part_id] = "review"
        elif slot.required:
            image_slot_status[slot.part_id] = "missing"
        else:
            image_slot_status[slot.part_id] = "not_applicable"
    if evaluate_missing_photos:
        missing_secondary_slots = []
        for slot in schema.image_slots_in_order:
            if slot.item_id not in visible_ids:
                continue
            # Scope-aware missing-photo gating (respects client_context_md + shared electrical cabinet):
            if not _slot_in_capture_scope(slot, visit_scope):
                continue
            # Never flag 'Roof faces not to cover' unless an excluded roof face is actually mentioned
            if slot.part_id == "2c95929f-d463-5c62-8cac-580e903295d5" and not has_excluded_roof_mention:
                continue
            # Only require Solar Thermal photo when solar thermal actually exists on site
            if slot.part_id == KNOWN_SLOT_IDS["solar_thermal"] and not solar_thermal_confirmed_yes:
                continue
            # Required primary slots must be satisfied by a primary-routed photo (not merely a secondary cross-ref).
            # Corrugated fibre-cement asbestos sheets also do not satisfy a PV roof-tile close-up slot.
            valid_primary = [
                p
                for p in primary_image_slots.get(slot.part_id, [])
                if p.quality not in ("retake_required", "not_checked")
            ]
            if slot.part_id == KNOWN_SLOT_IDS["roof_tile"]:
                valid_primary = [p for p in valid_primary if "asbestos_suspected" not in p.hazards]
            if slot.part_id == KNOWN_SLOT_IDS["meter_cabinet"]:
                valid_primary = [
                    p
                    for p in valid_primary
                    if "closed_cover" not in (p.quality_issues or [])
                    and "closed_nar_cover" not in (p.hazards or [])
                ]
                # Safety rule (Council #17 + M-0397): keep image_slots['Open meter cabinet'] unfilled when
                # only a closed-cover photo exists, while letting closed_nar_cover_unverified (specialist_review)
                # own the flag instead of emitting a contradictory retake hint to open a sealed cover.
                if not valid_primary and any(
                    p.category == "meter_cabinet"
                    and ("closed_cover" in (p.quality_issues or []) or "closed_nar_cover" in (p.hazards or []))
                    for p in photo_triages
                ):
                    continue
            if slot.required and not valid_primary:
                is_primary_critical = slot.part_id in PRIMARY_CRITICAL_SLOTS
                on_site_actions.append(
                    {
                        "priority": "high" if is_primary_critical else "medium",
                        "type": "capture_missing_photo",
                        "slot_part_id": slot.part_id,
                        "instruction": f"Capture missing required photo: {slot.part_title}.",
                    }
                )
                if is_primary_critical:
                    slot_where = f"{slot.block_name} > {slot.segment_name}"
                    if (
                        slot.part_id in SHARED_ELECTRICAL_SLOT_IDS or slot.item_id in SHARED_ELECTRICAL_ITEM_IDS
                    ) and not visit_scope.get("pv"):
                        slot_where = re.sub(r"^\s*PV\s*:\s*", "", slot.segment_name or "") or "Meter cabinet"
                    add_flag(
                        FlagItem(
                            type="missing",
                            severity="high",
                            code=f"missing_photo_{slot.part_id[:8]}",
                            target_item_id=slot.item_id,
                            text=f"Missing required photo: '{slot.part_title}' ({slot_where}).",
                            retake_action=f"Take photo: {slot.part_title} ({slot.description or slot.item_title}).",
                            disposition="retake",
                        )
                    )
                else:
                    missing_secondary_slots.append(slot)

        # Anti-fatigue grouping for secondary installation slots: keep individual flag if 1 missing,
        # consolidate into ONE concise actionable flag when >= 2 secondary slots are missing (full list stays in on_site_next_actions).
        if len(missing_secondary_slots) == 1:
            slot = missing_secondary_slots[0]
            slot_where = f"{slot.block_name} > {slot.segment_name}"
            if (
                slot.part_id in SHARED_ELECTRICAL_SLOT_IDS or slot.item_id in SHARED_ELECTRICAL_ITEM_IDS
            ) and not visit_scope.get("pv"):
                slot_where = re.sub(r"^\s*PV\s*:\s*", "", slot.segment_name or "") or "Meter cabinet"
            add_flag(
                FlagItem(
                    type="missing",
                    severity="medium",
                    code=f"missing_photo_{slot.part_id[:8]}",
                    target_item_id=slot.item_id,
                    text=f"Missing required photo: '{slot.part_title}' ({slot_where}).",
                    retake_action=f"Take photo: {slot.part_title} ({slot.description or slot.item_title}).",
                    disposition="retake",
                )
            )
        elif len(missing_secondary_slots) >= 2:
            def _slot_block_label(s: Any) -> str:
                if (
                    s.part_id in SHARED_ELECTRICAL_SLOT_IDS or s.item_id in SHARED_ELECTRICAL_ITEM_IDS
                ) and not visit_scope.get("pv"):
                    return re.sub(r"^\s*PV\s*:\s*", "", s.segment_name or "") or "Meter cabinet"
                return s.block_name

            slot_names = "; ".join(f"{s.part_title} ({_slot_block_label(s)})" for s in missing_secondary_slots)
            add_flag(
                FlagItem(
                    type="missing",
                    severity="medium",
                    code="missing_secondary_photos",
                    target_item_id=missing_secondary_slots[0].item_id,
                    text=f"Missing {len(missing_secondary_slots)} installation detail photos before leaving site: {slot_names}.",
                    retake_action=f"Capture missing detail photos: {slot_names}.",
                    disposition="retake",
                )
            )

        # Check 4 (Before you leave): list missing in-scope required / offer-critical non-image facts in on_site_next_actions
        if check_stage == "departure":
            _OFFER_CRITICAL_FACT_PREFIXES = ("4de79312", "b4da743f", "faf31360", "d9a11fbf", "9e18fc3f", "bd6aa2b7", "a2aa5384")
            for iid, spec in schema.items_by_id.items():
                if iid not in items or iid not in visible_ids:
                    continue
                if spec.type not in ("Radio", "Checkbox", "Freetext"):
                    continue
                if not _item_in_capture_scope(spec, visit_scope):
                    continue
                if items[iid].get("status") != "unknown":
                    continue
                is_offer_crit = any(iid.startswith(pfx) for pfx in _OFFER_CRITICAL_FACT_PREFIXES)
                if not (spec.required or is_offer_crit):
                    continue
                # Shared electrical items (meter cabinet) sit in Reonic's PV block; on a visit without PV,
                # name only the segment so a heat-pump visit shows no "PV >" item.
                mf_where = f"{spec.block_name} > {spec.segment_name}"
                if iid in SHARED_ELECTRICAL_ITEM_IDS and not visit_scope.get("pv"):
                    mf_where = re.sub(r"^\s*PV\s*:\s*", "", spec.segment_name or "") or "Meter cabinet"
                on_site_actions.append(
                    {
                        "priority": "high" if is_offer_crit else "medium",
                        "urgency": "now" if is_offer_crit else "later",
                        "type": "missing_fact",
                        "item_id": iid,
                        "target_item_id": iid,
                        "instruction": f"Missing required info: {spec.title} ({mf_where}).",
                    }
                )
                # The app's leave sheet reads result.flags only. Flag offer-critical facts only, and only when
                # no other 'missing' flag already asks for the item (an overlooked note on the same item, e.g.
                # neighbour noise, does not ask for the value). No '?' (the app drops question sentences) and no
                # straight apostrophe (the app takes the text between the first two as the headline).
                if not is_offer_crit or any(
                    f.get("target_item_id") == iid and f.get("type") == "missing" for f in flags
                ):
                    continue
                mf_title = (spec.title or "").strip().rstrip("?").strip().replace("'", "’")
                add_flag(
                    FlagItem(
                        type="missing",
                        severity="medium",
                        code=f"missing_fact_{iid[:8]}",
                        target_item_id=iid,
                        text=f"Missing required info: '{mf_title}' ({mf_where}).",
                        retake_action=f"Record before leaving: {mf_title}.",
                    )
                )

    # Tag distinct Council #17 export disposition on every flag: retake | specialist_review | unresolved
    SPECIALIST_CODES = {
        "closed_nar_cover_unverified",
        "closed_hak_cover",
        "photo_closed_cover",
        "asbestos_roof_suspected",
        "asbestos_era_roof_no_photo",
        "exposed_live_hak",
        "old_meter_cabinet_replacement",
        "compound_electrical_overload_hp_wallbox",
        "unverified_hak_capacity_with_wallbox",
        "heritage_building_check",
        "narrow_alley_ta_laerm_noise",
        "r290_basement_window_zone",
    }
    for f in flags:
        c = f.get("code", "")
        if c in SPECIALIST_CODES:
            f["disposition"] = "specialist_review"
        elif f.get("type") == "photo_quality" or c.startswith("missing_photo") or c in ("missing_secondary_photos", "missing_annex_roof_photo"):
            f["disposition"] = "retake"
        else:
            f["disposition"] = "unresolved"

    # Reonic 2nd-call verified impact categories (installation rework / second-trip driver / subsidy doc risk)
    risk_impact_summary = {
        "installation_rework": [
            f["code"] for f in flags
            if f.get("disposition") == "specialist_review" or f.get("type") == "engineering_constraint"
        ],
        "second_trip_drivers": [
            f["code"] for f in flags
            if f.get("disposition") == "retake" or f.get("type") == "conflict"
        ],
        "subsidy_doc_risks": [
            f["code"] for f in flags
            if any(k in f"{f.get('code', '')} {f.get('text', '')}".lower() for k in ("nameplate", "heater age", "boiler age", "kfw", "subsidy", "chimney"))
        ],
    }

    # Determine planner handoff gate + 5-Zone Spatial Install-Risk Twin + Cost Class
    HIGH_PRIORITY_SPECIALIST_CODES = {
        "asbestos_roof_suspected",
        "asbestos_era_roof_no_photo",
        "old_meter_cabinet_replacement",
        "exposed_live_hak",
    }
    blocking_flags = [
        f for f in flags
        if f["severity"] == "high"
        and (
            f["type"] in ("conflict", "photo_quality", "engineering_constraint")
            or f.get("code") in HIGH_PRIORITY_SPECIALIST_CODES
        )
    ]
    handoff_status = "blocked_resolve_first" if blocking_flags else "ready_for_planner"
    if check_stage == "departure" and not photo_triages and not transcript_segments:
        handoff_status = "nothing_captured_yet"  # an empty visit is never ready for the planner

    # Internal relative risk weights & cost classes (low / medium / high): zero unverified EUR figures on judged UI/flags
    RISK_WEIGHTS = {
        "asbestos_roof_suspected": (100, "high", "Possible asbestos roof (specialist to confirm)"),
        "asbestos_era_roof_no_photo": (100, "high", "Possible asbestos roof without close-up photo"),
        "old_meter_cabinet_replacement": (40, "high", "Likely VDE-AR-N 4100 meter cabinet replacement"),
        "conflict_meter_cabinet": (40, "high", "Homeowner vs. photo meter cabinet conflict"),
        "closed_nar_cover_unverified": (25, "medium", "Closed NAR cover (electrician check needed)"),
        "compound_electrical_overload_hp_wallbox": (35, "high", "HP + wallbox grid capacity & § 14a check"),
        "unverified_hak_capacity_with_wallbox": (25, "medium", "Unverified HAK capacity with wallbox"),
        "cracked_fragile_roof_tiles": (35, "high", "Cracked beaver-tail roof repair before PV"),
        "conflict_scaffolding": (30, "high", "Special scaffolding / access check"),
        "kitchen_combi_no_indoor_space": (40, "high", "Indoor HP unit relocation & plumbing"),
        "narrow_passage_tank_clearance": (20, "medium", "Tight passage / low-profile tank clearance"),
        "photo_unusable_retake": (10, "low", "Unusable photo retake (second-trip driver)"),
        "photo_quality_retake": (10, "low", "Photo quality retake (second-trip driver)"),
        "photo_closed_cover": (15, "medium", "Closed electrical cover (electrician review)"),
    }

    def _zone_for_flag(f: Dict[str, Any]) -> Optional[str]:
        c = (f.get("code") or "").lower()
        t = (f.get("text") or "").lower()
        if any(k in c or k in t for k in ("asbestos", "tile", "roof", "solar_thermal", "overhead_power")):
            return "roof"
        if any(k in c or k in t for k in ("meter", "cabinet", "nar", "hak", "fuse", "wallbox", "overload")):
            return "meter_hak"
        if any(k in c or k in t for k in ("hot_water", "boiler", "oil_tank", "passage", "tank", "kitchen_combi", "core_drill", "clutter", "indoor", "nameplate")):
            return "heating_access"
        if any(k in c or k in t for k in ("scaffolding", "neighbor", "alley", "r290", "outdoor", "heritage", "patio")):
            return "outdoor_hp"
        if c == "photo_unusable_retake":
            return None
        return "grid_admin"

    # Default every zone to "uninspected" (NEVER default to false green before evidence exists!)
    zone_meta = {
        "roof": {"label": "1. Roof & Tiles", "status": "uninspected", "cost_class": "none", "risk_points": 0, "flags": [], "photos": []},
        "meter_hak": {"label": "2. Meter Cabinet & HAK", "status": "uninspected", "cost_class": "none", "risk_points": 0, "flags": [], "photos": []},
        "heating_access": {"label": "3. Boiler Room & Access", "status": "uninspected", "cost_class": "none", "risk_points": 0, "flags": [], "photos": []},
        "outdoor_hp": {"label": "4. Outdoor HP & Scaffolding", "status": "uninspected", "cost_class": "none", "risk_points": 0, "flags": [], "photos": []},
        "grid_admin": {"label": "5. Grid Reg (§ 14a) & Admin", "status": "uninspected", "cost_class": "none", "risk_points": 0, "flags": [], "photos": []},
    }
    cat_to_zone = {
        "roof_surface": "roof", "roof_tile": "roof", "solar_thermal": "roof", "unusable": "roof",
        "meter_cabinet": "meter_hak", "hak_connection_box": "meter_hak", "existing_wallbox": "meter_hak",
        "heating_system": "heating_access", "heating_nameplate": "heating_access", "indoor_hp_location": "heating_access",
        "wall_penetration_inside": "heating_access", "decentralized_dhw": "heating_access",
        "outdoor_hp_location": "outdoor_hp", "wall_penetration_outside": "outdoor_hp", "scaffolding": "outdoor_hp",
    }
    for pt in hardware_triages:
        # Agent H M-0311 #9 + Council #21: off-topic ('other'), unusable, brochure/screen, or unchecked photos
        # MUST NEVER mark a spatial zone green ('inspected')!
        if pt.category in ("other", "unusable") or pt.quality == "not_checked":
            continue
        z = cat_to_zone.get(pt.category)
        if not z:
            continue
        zone_meta[z]["photos"].append(pt.file)
        if zone_meta[z]["status"] == "uninspected":
            zone_meta[z]["status"] = "inspected"

    risk_points_total = 0
    seen_risk_buckets = set()
    risk_breakdown: List[Dict[str, Any]] = []
    class_rank = {"none": 0, "low": 1, "medium": 2, "high": 3}

    for f in flags:
        z = _zone_for_flag(f)
        if z in zone_meta:
            zone_meta[z]["flags"].append(f["code"])
            if f["severity"] == "high":
                zone_meta[z]["status"] = "red"
            elif f["severity"] == "medium" and zone_meta[z]["status"] != "red":
                zone_meta[z]["status"] = "amber"
        code = f["code"]
        if code in RISK_WEIGHTS:
            pts, cclass, label = RISK_WEIGHTS[code]
            if label not in seen_risk_buckets:
                seen_risk_buckets.add(label)
                risk_points_total += pts
                if z in zone_meta:
                    zone_meta[z]["risk_points"] += pts
                    if class_rank[cclass] > class_rank[zone_meta[z]["cost_class"]]:
                        zone_meta[z]["cost_class"] = cclass
                risk_breakdown.append({"zone": z or "unclassified", "code": code, "cost_class": cclass, "label": label, "points": pts})
        elif f["type"] == "missing" and f["severity"] == "high":
            label = "Missing required photo (second-trip risk)"
            if label not in seen_risk_buckets:
                seen_risk_buckets.add(label)
                risk_points_total += 10
                if z in zone_meta:
                    zone_meta[z]["risk_points"] += 10
                    if class_rank["low"] > class_rank[zone_meta[z]["cost_class"]]:
                        zone_meta[z]["cost_class"] = "low"
                risk_breakdown.append({"zone": z or "unclassified", "code": code, "cost_class": "low", "label": label, "points": 10})

    overall_cost_class = (
        "high" if any(b["cost_class"] == "high" for b in risk_breakdown)
        else "medium" if any(b["cost_class"] == "medium" for b in risk_breakdown)
        else "low" if risk_breakdown
        else "none"
    )

    # Step 1 v5 + Truthful Hints Rules 1, 6, 7: Human-written interrupt table (interrupt_policy.json) decides
    # what interrupts the salesperson vs. goes silently to the planner. NO arbitrary 3-hint cap!
    policy_doc = load_interrupt_policy()
    policies = policy_doc.get("policies") or {}
    default_pol = policies.get("default_unknown") or {
        "changes_quote_before_next_visit": True,
        "can_settle_safely_on_site": False,
        "tier": "planner_note",
        "mid_visit_allowed": False,
        "reason": "Unmapped item stays unresolved (needs_review).",
    }

    def _policy_for_action(act: Dict[str, Any]) -> Dict[str, Any]:
        atype = str(act.get("type") or "")
        if atype == "retake_photo":
            return policies.get("retake_photo", default_pol)
        if atype == "resolve_conflict":
            return policies.get("resolve_conflict", default_pol)
        if atype == "capture_missing_photo":
            if act.get("priority") == "high":
                return policies.get("capture_missing_photo_critical", default_pol)
            return policies.get("capture_missing_photo_secondary", default_pol)
        return default_pol

    for act in on_site_actions:
        pol = _policy_for_action(act)
        act["tier"] = pol.get("tier", "planner_note")
        act["policy_reason"] = pol.get("reason", "")
        can_interrupt = bool(pol.get("changes_quote_before_next_visit")) and bool(pol.get("can_settle_safely_on_site"))
        stage_ok = True if check_stage == "departure" else bool(pol.get("mid_visit_allowed"))
        if can_interrupt and stage_ok:
            act["urgency"] = "now"
        elif act.get("type") == "capture_missing_photo" and not stage_ok:
            act["urgency"] = "not_captured_yet"
        elif pol.get("tier") == "planner_note" and not pol.get("changes_quote_before_next_visit"):
            act["urgency"] = "can_wait_for_install"
        else:
            act["urgency"] = "needs_review"

    EXPLICIT_DEFERRABLE_CODES = {"missing_secondary_photos", "oil_tanks_disposal", "room_clutter_fire_risk"}
    for f in flags:
        c = f.get("code", "")
        pol = policies.get(c)
        if pol:
            f["tier"] = pol.get("tier", "planner_note")
        if f.get("disposition") == "specialist_review":
            f["urgency"] = "office_can_handle"
        elif f.get("disposition") == "retake" and f.get("severity") == "high":
            f["urgency"] = "now"
        elif f.get("type") == "conflict":
            f["urgency"] = "now"
        elif c in EXPLICIT_DEFERRABLE_CODES or (c.startswith("missing_photo_") and f.get("severity") != "high"):
            f["urgency"] = "can_wait_for_install"
        elif c.startswith("missing_fact_"):
            f["urgency"] = "now"  # only offer-critical facts are flagged (check 4)
        else:
            f["urgency"] = "needs_review"

    # Build ALL qualifying evidence-backed private on_site_hints (NO arbitrary 3-item cap; sorted blocker_vibrate first!)
    # Enforce Rule 1 (Opus #6 tightened): transcript quote MUST be >= 8 chars & match whole words in ONE segment!
    seg_texts = [str(s.get("text") or "") for s in transcript_segments]

    def _verify_evidence_refs(refs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        valid_refs: List[Dict[str, Any]] = []
        active_files_set = {p.file for p in photo_triages}
        for ev in refs:
            if not isinstance(ev, dict):
                continue
            et = ev.get("type")
            if et == "photo":
                if ev.get("file") in active_files_set:
                    valid_refs.append(ev)
            elif et == "transcript":
                q = str(ev.get("quote") or "").strip()
                if len(q) >= 8:
                    q_pat = re.compile(r"(?<!\w)" + re.escape(q) + r"(?!\w)", flags=re.IGNORECASE)
                    if any(q_pat.search(st) for st in seg_texts):
                        valid_refs.append(ev)
            elif et in ("checklist_item", "required_slot", "user_edit"):
                valid_refs.append(ev)
        return valid_refs

    raw_hints: List[Dict[str, Any]] = []
    seen_hint_keys = set()
    tier_rank = {"blocker_vibrate": 0, "should_fix": 1, "planner_note": 2}
    for act in on_site_actions:
        if act.get("urgency") != "now":
            continue
        txt = str(act.get("instruction") or "").strip()
        if not txt:
            continue
        ev_refs: List[Dict[str, Any]] = []
        if act.get("file"):
            ev_refs.append({"type": "photo", "file": act["file"]})
        if act.get("item_id"):
            ev_refs.append({"type": "checklist_item", "item_id": act["item_id"]})
            ev_refs.extend((items.get(act["item_id"]) or {}).get("evidence") or [])
        if act.get("slot_part_id"):
            ev_refs.append({"type": "required_slot", "slot_part_id": act["slot_part_id"]})
        if isinstance(act.get("evidence"), list):
            ev_refs.extend(act["evidence"])
        had_transcript_refs = any(e.get("type") == "transcript" for e in ev_refs)
        verified_refs = _verify_evidence_refs(ev_refs)
        has_verified_transcript = any(e.get("type") == "transcript" for e in verified_refs)
        has_concrete_backing = any(
            e.get("type") in ("photo", "transcript", "required_slot", "user_edit") for e in verified_refs
        )
        # Rule 1 + M-0289 #1 hard gate: if a hint relies on transcript quotes and ALL quotes fail verbatim check,
        # OR if only a bare checklist_item reference exists with zero concrete backing -> drop the hint!
        if (had_transcript_refs and not has_verified_transcript) or not has_concrete_backing:
            continue
        anchor = act.get("file") or act.get("item_id") or act.get("slot_part_id") or txt[:40]
        hint_key = f"{act.get('type')}:{anchor}"
        if hint_key in seen_hint_keys:
            continue
        seen_hint_keys.add(hint_key)
        ev_sig = hashlib.sha256(json.dumps(verified_refs, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:12]
        tier = str(act.get("tier") or "should_fix")
        raw_hints.append(
            {
                "hint_key": hint_key,
                "evidence_sig": ev_sig,
                "tier": tier,
                "vibrate": tier == "blocker_vibrate",
                "priority": act.get("priority", "high"),
                "type": act.get("type"),
                "urgency": "now",
                "silent_text": txt,
                "why_it_matters": act.get("policy_reason") or "Affects installer quote or plan before next visit.",
                "remediation_action": txt,
                "evidence_refs": verified_refs[:6],
                "private_to_rep": True,
            }
        )
    # Highest-priority blockers first, then should_fix (NO fixed 3-item cap per Step 1 v5 L75!)
    on_site_hints = sorted(raw_hints, key=lambda h: (tier_rank.get(h["tier"], 9), 0 if h["priority"] == "high" else 1))

    # Count neutral open/held items and uncaptured required slots (so silence NEVER looks like all-clear!)
    not_captured_yet_count = sum(
        1
        for slot in schema.image_slots_in_order
        if slot.required
        and slot.item_id in visible_ids
        and _slot_in_capture_scope(slot, visit_scope)
        and slot.part_id != "2c95929f-d463-5c62-8cac-580e903295d5"
        and not (slot.part_id == KNOWN_SLOT_IDS["solar_thermal"] and not solar_thermal_confirmed_yes)
        and not primary_image_slots.get(slot.part_id)
    )
    held_open_count = sum(
        1 for it in items.values() if it.get("status") in ("needs_human", "conflict")
    ) + sum(1 for pt in photo_triages if pt.quality == "not_checked")

    unverified_count = sum(
        1 for it in items.values() if it.get("status") in ("unknown", "needs_human", "conflict")
    )
    lock_screen_preview = (
        f"{len(on_site_hints)} item{'s' if len(on_site_hints) != 1 else ''} to check"
        if on_site_hints
        else "No items to check"
    )

    # Scope 2 Pre-Visit Building / Floorplan / CRM / Geospatial Prior Evaluation (quiet cues & non-blocking drift ONLY)
    observed_fuel_site: Optional[str] = None
    for pt in hardware_triages:
        hf = (pt.visual_facts or {}).get("heater_fuel")
        if hf:
            observed_fuel_site = str(hf)
            break
    if not observed_fuel_site:
        if re.search(r"\b(converted to gas|gas boiler|gas heater|gasheizung)\b", transcript_full_text):
            observed_fuel_site = "gas"
        elif re.search(r"\b(oil boiler|oil heater|oil tank|ölheizung)\b", transcript_full_text):
            observed_fuel_site = "oil"
    observed_meter_entities = {
        pt.object_label if pt.object_label != "primary" else pt.file
        for pt in hardware_triages
        if pt.category == "meter_cabinet"
    }
    building_priors = evaluate_building_priors(
        building_context,
        measured_ceiling_cm=measured_ceil_iv,
        measured_doorway_cm=measured_door_iv,
        selected_tank_height_cm=std_tank_cm,
        min_doorway_cm=min_door_cm,
        observed_fuel=observed_fuel_site,
        observed_meter_count=len(observed_meter_entities),
        has_roof_photo=any(pt.category in ("roof_surface", "roof_tile") for pt in hardware_triages),
        has_hak_photo=any(pt.category == "hak_connection_box" for pt in hardware_triages),
    )

    # Council #24 Scope 0 Final Outbound Safety & Hygiene Filter (runs LAST on every outgoing artifact)
    _unsafe_open_re = re.compile(
        r"(?<!\bnot\s)(?<!\bnever\s)\b(?:open|remove|lift|unseal|take\s+off|look\s+behind)\s+"
        r"(?:the\s+)?(?:sealed\s+|closed\s+|lower\s+|front\s+|nar\s+|hak\s+){0,3}"
        r"(?:cover|flap|panel|compartment|lid|seal|enclosure)\b",
        re.IGNORECASE,
    )
    _safe_cover_rep = "leave the closed cover untouched (often utility-sealed / verplombt) and flag for a licensed electrician"
    for iid, it in items.items():
        if it.get("type") == "Signature":
            it["status"] = "signature_human_only"
            it["value"] = None
            it["part_ids"] = []
            it["evidence"] = []
    for f in flags:
        if f.get("text"):
            f["text"] = _unsafe_open_re.sub(_safe_cover_rep, str(f["text"]))
        if f.get("retake_action"):
            f["retake_action"] = _unsafe_open_re.sub(_safe_cover_rep, str(f["retake_action"]))
        if f.get("type") == "conflict" or f.get("code") in SCOPE0_STATUTORY_CODES:
            f["speak_aloud"] = False
    for h in on_site_hints:
        if h.get("silent_text"):
            h["silent_text"] = _unsafe_open_re.sub(_safe_cover_rep, str(h["silent_text"]))
        if h.get("remediation_action"):
            h["remediation_action"] = _unsafe_open_re.sub(_safe_cover_rep, str(h["remediation_action"]))
        h["speak_aloud"] = False
    for act in on_site_actions:
        if act.get("instruction"):
            act["instruction"] = _unsafe_open_re.sub(_safe_cover_rep, str(act["instruction"]))

    return {
        "schema_type": schema.type,
        "visit_scope": visit_scope,
        "check_stage": check_stage,
        "handoff_status": handoff_status,
        "blocking_flag_count": len(blocking_flags),
        "visible_item_count": len(visible_ids),
        "unverified_item_count": unverified_count,
        "held_open_count": held_open_count,
        "not_captured_yet_count": not_captured_yet_count,
        "lock_screen_preview": lock_screen_preview,
        "building_priors": building_priors,
        "risk_impact_summary": risk_impact_summary,
        "risk_score": {
            "points": risk_points_total,
            "cost_class": overall_cost_class,
            "breakdown": risk_breakdown,
        },
        # Backwards-compatible numeric delta alias for refinement_ripple_8 assertions (unitless relative points, NOT euro figures)
        "eur_at_risk": {
            "min": risk_points_total,
            "max": risk_points_total,
            "cost_class": overall_cost_class,
            "breakdown": risk_breakdown,
        },
        "spatial_zones": zone_meta,
        "items": items,
        "image_slots": image_slots,
        "image_slot_status": image_slot_status,
        "photo_to_slot": photo_to_slot,
        "photo_triage": [p.to_dict() for p in photo_triages],
        "flags": flags,
        "homeowner_followups": followups_out,
        "on_site_hints": on_site_hints,
        "on_site_next_actions": on_site_actions,
    }
