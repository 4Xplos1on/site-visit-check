"""DONE 6: Multi-Stage Site Visit Copilot Pipeline (v0).

Pipeline stages (separate, testable, auditable - NOT one giant prompt):
  Stage 1: Photo Quality & Capture Gate (deterministic pixel metrics + Gemini Decision 1 / Vision)
  Stage 2: Per-Photo Slot Router & Visual Defect / box_2d Extractor (parallel Gemini 4 Hydrogen)
  Stage 3: Transcript / Voice Extractor (Gemini 4 Neon with speaker-role attribution + strict abstention)
  Stage 4: Deterministic Cross-Checker & Engineering Constraint Graph (reonic/constraints.py)
  Stage 5: Optional Partner Enrichers (Tavily regulatory citations, ClickHouse telemetry, Gradium voice)
  Stage 6: Live User Refinement & Dependent Field Propagation (refine_visit)

Supports BOTH:
  - mode="gemini"   : Real live Gemini 4 + Decision 1 API calls (requires GEMINI_API_KEY in .env)
  - mode="catalog"  : Deterministic local engine using our verified 48-photo catalog + rule-based
                      transcript extractor (explicitly tagged OFFLINE_DETERMINISTIC, never passed
                      off as LLM accuracy, ideal for instant zero-key unit tests & UI demos!).
"""
from __future__ import annotations

import base64
import concurrent.futures
import datetime
import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .baseline import _extract_json_block, _load_dotenv_if_present, load_resized_jpeg_bytes, make_gemini_clients
from .building_context import parse_client_context_md
from .confidence import attach_visit_confidence, measure_photo_pixel_quality, score_photo_verdict
from .constraints import resolve_visit
from .contract import PhotoTriage
from .range_choice import normalize_range_choice_claims
from .schema import ReonicChecklistSchema, resolve_images_dir

VISION_MODEL = os.environ.get("REONIC_VISION_MODEL", "gemini-4-hydrogen")
TRANSCRIPT_MODEL = os.environ.get("REONIC_TRANSCRIPT_MODEL", "gemini-4-neon")
TRANSCRIPT_DELTA_MODEL = os.environ.get("REONIC_TRANSCRIPT_DELTA_MODEL", VISION_MODEL)
TRANSCRIPT_THINKING = os.environ.get("REONIC_TRANSCRIPT_THINKING", "medium")
SPEAKER_ROLE_MODEL = os.environ.get("REONIC_SPEAKER_ROLE_MODEL", "gemini-3.5-flash-lite")

PHOTO_CATALOG_PATH = Path(__file__).resolve().parent / "gold" / "photo_map_48.json"


def _timing_spans_enabled() -> bool:
    return str(os.environ.get("REONIC_TIMING_SPANS", "0")).strip().lower() in ("1", "true", "yes", "on")


_BLIND_THINKING_CUE_DEFAULT = "1"
_BLIND_THINKING_CUE_LINE = (
    "\n- Think in <=3 short bullet points, NEVER draft JSON or repeat field names in thoughts, "
    "output compact single-line JSON immediately."
)
_BLIND_SO_THINKING_CUE = (
    " Think minimally without drafting JSON; output compact single-line JSON immediately."
)


def _blind_thinking_cue_enabled() -> bool:
    """Env gate REONIC_FAST_NUDGE_THINKING_CUE for the blind fast_nudge thinking cue (default on after J2 pass)."""
    raw = os.environ.get("REONIC_FAST_NUDGE_THINKING_CUE")
    if raw is None:
        raw = _BLIND_THINKING_CUE_DEFAULT
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def _extract_usage_tokens(resp: Any) -> Dict[str, Optional[int]]:
    um = getattr(resp, "usage_metadata", None)
    if um is None:
        return {}
    out: Dict[str, Optional[int]] = {}
    for k in ("prompt_token_count", "candidates_token_count", "thoughts_token_count", "total_token_count", "cached_content_token_count"):
        v = getattr(um, k, None)
        if v is not None:
            out[k] = int(v)
    return out


def _load_photo_catalog() -> Dict[str, Dict[str, Any]]:
    if not PHOTO_CATALOG_PATH.exists():
        return {}
    data = json.loads(PHOTO_CATALOG_PATH.read_text(encoding="utf-8"))
    photos = data.get("photos", [])
    return {p["file"]: p for p in photos if "file" in p}


def deterministic_pixel_qa(image_path: Path) -> Dict[str, Any]:
    """Fast local pixel quality pre-check (sharpness / darkness / blowout) if Pillow is available."""
    try:
        from PIL import Image, ImageFilter, ImageStat  # type: ignore

        with Image.open(image_path) as im:
            gray = im.convert("L").resize((320, 320))
            stat = ImageStat.Stat(gray)
            mean_lum = stat.mean[0]
            edges = gray.filter(ImageFilter.FIND_EDGES)
            edge_var = ImageStat.Stat(edges).var[0]
            bright_frac = sum(1 for px in gray.getdata() if px > 245) / (320 * 320)
            issues = []
            if edge_var < 140:
                issues.append("low_sharpness")
            if mean_lum < 45:
                issues.append("dark")
            if bright_frac > 0.18:
                issues.append("glare_or_blowout")
            return {
                "mean_luminance": round(mean_lum, 1),
                "edge_variance": round(edge_var, 1),
                "bright_fraction": round(bright_frac, 3),
                "pixel_flags": issues,
            }
    except Exception:
        return {"pixel_flags": []}


def coerce_cabinet_inspection(
    ci: Dict[str, Any],
    hazards: List[str],
    quality: str,
    quality_issues: List[str],
) -> Dict[str, Any]:
    """Physical safety invariant (M-0165/M-0168): NEVER output replacement='no' when lower cabinet/NAR is closed,
    cropped, obstructed, unreadable, or the photo shows a HAK. Always coerce 'no' -> 'cannot_tell'."""
    out = dict(ci or {})
    hz = set(hazards or [])
    qi = set(quality_issues or [])
    unverifiable = (
        "closed_nar_cover" in hz
        or "closed_hak_cover" in hz
        or "closed_cover" in qi
        or "too_zoomed_in" in qi
        or "obstructed" in qi
        or quality == "retake_required"
        or out.get("shows") == "house_connection_box"
        or out.get("photo_usable") == "retake"
    )
    if unverifiable and str(out.get("replacement_likely_for_pv_or_heat_pump") or "").strip().lower() == "no":
        out["replacement_likely_for_pv_or_heat_pump"] = "cannot_tell"
    return out


def _resolve_photo_path(photo_file: str, images_dir: Optional[Path] = None, extra_dirs: Optional[List[Path]] = None) -> Path:
    """Resolve a photo across custom upload dirs first, then images_dir."""
    candidates: List[Path] = []
    for d in (extra_dirs or []):
        candidates.append(d / photo_file)
    if images_dir is not None:
        candidates.append(images_dir / photo_file)
    default_img_dir = resolve_images_dir(allow_missing=True)
    if default_img_dir is not None:
        candidates.append(default_img_dir / photo_file)
    for c in candidates:
        if c.exists():
            return c
    return candidates[0] if candidates else Path(photo_file)


_UNSAFE_COVER_OR_CASING_RE = re.compile(
    r"\b(?:open|remove|unscrew|break|lift|unseal|take\s+off)\b.{0,40}?\b(?:cover|cabinet\s+door|meter\s+door|fuse\s+door|hak\s+door|lid|panel|casing|housing|seal|plombe|compartment|locked|sealed)\b",
    re.IGNORECASE,
)
_UNSAFE_CABINET_DOOR_RE = re.compile(
    r"\b(?:open|remove|unscrew|break|lift|unseal|take\s+off)\b.{0,40}?\bdoor\b",
    re.IGNORECASE,
)
_OPEN_IT_RE = re.compile(r"\bopen\s+it\b", re.IGNORECASE)
_CLAUSE_SPLIT_RE = re.compile(
    r"[.!?;:\n,]+|\b(?:and|but|instead|however|rather|then|yet|while|whereas)\b",
    re.IGNORECASE,
)
_DIRECT_NEG_PREFIX_RE = re.compile(
    r"\b(?:do\s+not|don['’]t|never|cannot|can['’]t|must\s+not|mustn['’]t|should\s+not|shouldn['’]t|not\s+to|no\s+need\s+to|without|nicht|niemals|nie)\s+(?:ever\s+|try\s+to\s+|attempt\s+to\s+|manually\s+)?$",
    re.IGNORECASE,
)
_COORDINATED_OR_NEG_PREFIX_RE = re.compile(
    r"\b(?:do\s+not|don['’]t|never|cannot|can['’]t|must\s+not|mustn['’]t|should\s+not|shouldn['’]t|neither)\b[^,.;:!?()]*?\b(?:or|nor)\s+(?:ever\s+|try\s+to\s+|attempt\s+to\s+)?$",
    re.IGNORECASE,
)
_SAFE_HAND_OPEN_RE = re.compile(
    r"\bopens?\s+(?:it\s+)?by\s+hand\b|\bopen\s+(?:it|the\s+door)\s+by\s+hand\b",
    re.IGNORECASE,
)
_UNSAFE_SEALED_OR_TOOL_RE = re.compile(
    r"\b(?:break|unscrew|unseal|pry|force)\b"
    r"|\b(?:open|remove|lift)\b.{0,30}?\b(?:closed|sealed|locked|screwed|lower\s+nar|nar\s+cover|hak\s+cover|hak\s+lid|seal|plombe)\b",
    re.IGNORECASE,
)
_VALID_YEAR_RE = re.compile(r"^\s*(19[5-9]\d|20[0-2]\d)\s*$")
_RECEIPT_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")
_GLARE_RETAKE_LABEL_RE = re.compile(
    r"\b(?:heat(?:er|ing)?|boiler|thermostat|radiator|furnace|burner|meter|z[aä]hler|cabinet|fuse|breaker|hak|roof|tile|solar)\b",
    re.IGNORECASE,
)
_HEATING_PIPE_CATEGORY_ALIASES: Dict[str, str] = {
    "heating_system": "heating",
    "heating_pipes": "heating",
    "heating_pipe": "heating",
    "heating_pipework": "heating",
    "heating_manifold": "heating",
    "underfloor_heating_manifold": "heating",
    "pipework": "heating",
    "boiler_room": "heating",
    "heat_meter": "heating",
    "hydronic_pipes": "heating",
    "hydronic_manifold": "heating",
}
_NON_HEATING_PIPE_EXCLUSION_RE = re.compile(
    r"\b(?:"
    r"cable\s+tray|kabelrinne|kabeltrasse|"
    r"ventilation|air\s+duct|ductwork|l[uü]ftung|"
    r"network\s+rack|patch\s+panel|server\s+rack|"
    r"thermostat|"
    r"air\s+conditioning|ac\s+unit|ceiling\s+ac|cassette|"
    r"drain|sewer|wastewater|abwasser|downspout|rainwater|gutter|sprinkler|vent\s+pipe|"
    r"solar\s+thermal|collector|"
    r"meter\s+cabinet|electrical\s+(?:box|cabinet|panel)|conduit|breaker|fuse|"
    r"unclear\s+(?:site|target)|not\s+a\s+(?:site|pv)|does\s+not\s+show"
    r")\b",
    re.IGNORECASE,
)
_EXPLICIT_HEATING_PIPE_RE = re.compile(
    r"\b(?:"
    r"heating\s+pipe(?:s|work|ing)?|"
    r"heating\s+(?:supply|return|line|lines|circuit|circuits|distribution)|"
    r"hydronic\s+(?:pipe(?:s|work)?|manifold)|"
    r"radiator\s+pipe(?:s|work)?|"
    r"boiler\s+pipe(?:s|work)?|"
    r"heizungsrohr\w*|heizleitung\w*|heizkreis\w*|verteilerbalken|"
    r"(?:underfloor\s+|floor\s+)?heating\s+manifold|"
    r"heat\s+meter|w[aä]rmemengenz[aä]hler|waermemengenzaehler|"
    r"circulation\s+pump|circulator\s+pump|heizungspumpe|umw[aä]lzpumpe|"
    r"vorlauf|r[uü]cklauf|ruecklauf|"
    r"vl\s*[/,&-]\s*rl|rl\s*[/,&-]\s*vl|"
    r"(?:flow|supply)\s+and\s+return\s+(?:pipe(?:s|work)?|line(?:s)?|valve(?:s)?|manifold)"
    r")\b",
    re.IGNORECASE,
)
_WALL_HEATING_PIPE_RE = re.compile(
    r"\b(?:insulated|copper|heating|hydronic|boiler)\s+pipe(?:s|work|ing)?\b",
    re.IGNORECASE,
)
_PLANNED_DRILL_MARK_RE = re.compile(
    r"\b(?:"
    r"mark|chalk|pencil|crosshair|core[- ]?drill|core[- ]?hole|"
    r"planned\s+(?:hole|drill|penetration)|"
    r"drill(?:ing)?\s+(?:spot|point|location|mark)|"
    r"electrical\s+(?:box|cabinet|panel)"
    r")\b",
    re.IGNORECASE,
)
_INDOOR_SPACE_FOCUS_RE = re.compile(
    r"\b(?:"
    r"floor\s+drain|floor\s+(?:space|pad|footprint|depth|clearance)|"
    r"wall\s+space|empty\s+wall|clear\s+wall|indoor\s+unit\s+(?:wall|space|pad|footprint|location)|"
    r"space\s+for\s+(?:the\s+)?(?:indoor|heat\s+pump|battery|storage)|"
    r"door(?:way)?|stairs?|staircase|corridor|hallway|passage|carry[- ]?route|"
    r"battery|storage|inverter|footprint|clearance"
    r")\b",
    re.IGNORECASE,
)
_PIPE_ONLY_BOX_RE = re.compile(
    r"\b(?:pipe|piping|pipework|manifold|heat\s+meter|valve|gauge|pump|boiler|heating)\b",
    re.IGNORECASE,
)
_GENERIC_WALL_PEN_LABEL_RE = re.compile(
    r"^(?:interior\s+|inside\s+)?wall\s+penetration(?:\s+inside)?$",
    re.IGNORECASE,
)
_PIPE_RETAKE_ISSUES = frozenset(
    {"blur", "dark", "flash_glare", "sun_glare", "finger_obstruction", "obstructed", "too_zoomed_in"}
)
_COMMERCIAL_UTILITY_RUN_RE = re.compile(
    r"\b(?:cable\s+tray|kabelrinne|kabeltrasse|ventilation\s+duct(?:work)?|air\s+duct|network\s+rack|server\s+rack|patch\s+panel)\b",
    re.IGNORECASE,
)
_CORE_HEATING_UNIT_RE = re.compile(
    r"\b(?:boiler|furnace|heater|water\s+heater|heizkessel|therme|hot\s+water\s+tank|buffer\s+tank|cylinder|"
    r"speicher|manifold|verteiler|heat\s+meter|w[aä]rmemengenz[aä]hler|circulation\s+pump|circulator\s+pump|"
    r"radiator|heating\s+controller|thermostat|burner|oil\s+tank)\b",
    re.IGNORECASE,
)
_FUEL_NORM_MAP = {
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


def _parse_valid_manufacture_year(raw: Any) -> Optional[int]:
    """Return a validated 4-digit manufacture year in [1950, max(2026, current_year)], or None."""
    if raw is None or isinstance(raw, bool):
        return None
    max_year = max(2026, datetime.datetime.now().year)
    if isinstance(raw, int):
        return raw if 1950 <= raw <= max_year else None
    if isinstance(raw, float) and raw.is_integer():
        yr = int(raw)
        return yr if 1950 <= yr <= max_year else None
    m = _VALID_YEAR_RE.match(str(raw))
    if not m:
        return None
    yr = int(m.group(1))
    return yr if 1950 <= yr <= max_year else None


def _clean_optional_str(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or s.lower() in ("null", "none", "unknown", "n/a", "unreadable"):
        return None
    return s[:80]


def _norm_optional_fuel(raw: Any) -> Optional[str]:
    s = _clean_optional_str(raw)
    if not s:
        return None
    return _FUEL_NORM_MAP.get(s.lower())


_JOB_SCOPE_LABELS = {
    "pv": "PV (solar panels)",
    "heat_pump": "Heat pump",
    "battery": "Battery storage",
    "wallbox": "EV wallbox",
}
_INTENT_SECTION_KEYS = (
    "what_they_want",
    "wishes",
    "goals",
    "scope",
    "project",
    "request",
    "auftrag",
    "wunsch",
)
_COACHING_PHRASE_PATTERNS = (
    # English coaching / questioning directives aimed at speaking to the homeowner/owner/customer
    re.compile(
        r"\b(?:please\s+|you\s+should\s+|rep\s+should\s+|salesperson\s+should\s+|be\s+sure\s+to\s+|make\s+sure\s+to\s+|remember\s+to\s+|don['’]t\s+forget\s+to\s+)?"
        r"(?:ask|find\s+out(?:\s+from)?|check\s+with|confirm\s+with|verify\s+with|clarify\s+with|discuss\s+with|speak\s+(?:with|to)|talk\s+(?:with|to)|inquire\s+with|tell|inform|advise|remind|recommend\s+to|suggest\s+to|get\s+from)"
        r"\s+(?:the\s+|your\s+)?(?:homeowner|owner|customer|client|resident|tenant|occupant|family|seller|them|him|her)\b"
        r"(?:[\s,:;-]+(?:whether|if|about|regarding|for|what|how|when|where|why|which|that|to)\b)?",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:please\s+)?(?:find\s+out|ask|inquire|clarify)\s+(?:whether|if)\b",
        re.IGNORECASE,
    ),
    # German coaching / questioning directives aimed at speaking to the customer/owner
    re.compile(
        r"\b(?:bitte\s+|man\s+sollte\s+|sollte\s+)?"
        r"(?:frag(?:en|t|e)?|nachfrag(?:en|t|e)?|erfrag(?:en|t|e)?|kl[aä]r(?:en|t|e)?|abkl[aä]r(?:en|t|e)?|"
        r"pr[uü]f(?:en|t|e)?|bespr(?:ich|echen|echt)|spr(?:ich|echen|echt)|sag(?:en|t|e)?|informier(?:en|t|e)?|finde\s+heraus|herausfinden)"
        r"\s+(?:bitte\s+)?(?:(?:beim|bei\s+dem|bei\s+der|mit\s+dem|mit\s+der|den|dem|die)\s+)?"
        r"(?:kunden?|kundin|eigent[uü]mer(?:in)?|hausbesitzer(?:in)?|bauherr(?:en|in)?|bewohner(?:in)?|mieter(?:in)?|interessent(?:en|in)?)\b"
        r"(?:[\s,:;-]+(?:ob|wie|was|wann|wo|welche[rsmn]?|nach|[uü]ber|zu|wegen|dass)\b)?",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:bitte\s+)?(?:beim|bei\s+dem|bei\s+der|mit\s+dem|mit\s+der)\s+"
        r"(?:kunden?|kundin|eigent[uü]mer(?:in)?|hausbesitzer(?:in)?|bauherr(?:en|in)?|bewohner(?:in)?|mieter(?:in)?)\s+"
        r"(?:bitte\s+)?(?:nachfragen|erfragen|fragen|abkl[aä]ren|kl[aä]ren|pr[uü]fen|besprechen|herausfinden)\b"
        r"(?:[\s,:;-]+(?:ob|wie|was|wann|wo|welche[rsmn]?|nach|[uü]ber|zu|wegen|dass)\b)?",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:bitte\s+)?(?:nachfragen|herausfinden|frag\s+nach|erfragen|abkl[aä]ren)\s*,?\s*(?:ob|wie|was)\b",
        re.IGNORECASE,
    ),
)
_AGE_OR_YEAR_PHRASE_PATTERNS = (
    re.compile(r"\b(?:aus\s+dem|vom|im)\s+jahr(?:e)?(?:\s+(?:18|19|20)\d{2})?\b", re.IGNORECASE),
    re.compile(
        r"\b(?:showing|with|including)\s+(?:the\s+)?(?:baujahr|herstellungsjahr|manufacture\s+year|year\s+of\s+manufacture|heater\s+age|boiler\s+age)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:baujahr|herstellungsjahr|jahrgang|bj\.?|year\s+of\s+manufacture|manufacture\s+year|year\s+built)\b"
        r"(?:\s*[:=]?\s*(?:(?:18|19|20)\d{2}|\d{2})\b)?",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:built|made|manufactured|installed|commissioned|constructed|produced|errichtet|gebaut|hergestellt)\s+"
        r"(?:(?:in|around|ca\.?|approx\.?|about|circa|im\s+jahr(?:e)?)\s+)?(?:18|19|20)\d{2}\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:(?:approx\.?|about|around|ca\.?|circa|over|nearly|almost)\s+)?"
        r"(?:\d{1,3}|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|fifteen|twenty|twenty[- ]five|thirty|forty|fifty)"
        r"[ -]+(?:years?|yrs?|jahre[n]?)\s*(?:old|alt)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b(?:from|von|year|jahr(?:e)?)\s+(?:18|19|20)\d{2}\b", re.IGNORECASE),
    _RECEIPT_YEAR_RE,
)
_EXCLUDED_SCOPE_PATTERNS = {
    "pv": re.compile(r"\b(?:pv|photovoltaik|photovoltaic|solar\s+panel\w*|solar\s+array\w*|solar\s+module\w*|scaffolding|ger[uü]st)\b", re.IGNORECASE),
    "heat_pump": re.compile(r"\b(?:heat\s+pump\w*|w[aä]rmepumpe\w*|r290|buffer\s+tank\w*|pufferspeicher|monoblock|indoor\s+hp|outdoor\s+hp)\b", re.IGNORECASE),
    "battery": re.compile(r"\b(?:batter(?:y|ies)|batteriespeicher|heimspeicher|stromspeicher|storage\s+tower|home\s+storage|speicher(?:turm|platz)?)\b", re.IGNORECASE),
    "wallbox": re.compile(r"\b(?:wallbox\w*|ev\s+charg\w*|car\s+charg\w*|ladestation\w*|ladebox\w*|e-?auto\s+lad\w*|§?\s*14a(?:\s+enwg)?)\b", re.IGNORECASE),
}
_WALLBOX_EXCLUDED_NO_14A_RE = re.compile(
    r"\b(?:wallbox\w*|ev\s+charg\w*|car\s+charg\w*|ladestation\w*|ladebox\w*|e-?auto\s+lad\w*)\b",
    re.IGNORECASE,
)
_EXCLUDED_TERM_FRAGMENTS = {
    "pv": r"(?:solar\s+)?(?:pv|photovoltaik|photovoltaic|solar\s+panel\w*|solar\s+array\w*|solar\s+module\w*|scaffolding|ger[uü]st)(?:\s+(?:system|panels?|array|scaffolding|load|space))?",
    "heat_pump": r"(?:air[- ]to[- ]water\s+|air[- ]source\s+|outdoor\s+|indoor\s+)?(?:heat\s+pump\w*|w[aä]rmepumpe\w*|r290|buffer\s+tank\w*|pufferspeicher|monoblock)(?:\s+(?:indoor\s+unit|outdoor\s+unit|unit|cylinder|zone|clearance|space|load))?",
    "battery": r"(?:stacked\s+|home\s+)?(?:batter(?:y|ies)|batteriespeicher|heimspeicher|stromspeicher|storage\s+tower|home\s+storage|speicher(?:turm|platz)?)(?:\s+(?:storage|tower|unit|space|footprint|clearance|placement))?",
    "wallbox": r"(?:ev\s+|car\s+|11\s*kw\s+|22\s*kw\s+)?(?:wallbox\w*|ev\s+charg\w*|car\s+charg\w*|ladestation\w*|ladebox\w*|e-?auto\s+lad\w*)(?:\s+(?:charger|load|space|breaker|capacity))?",
}
_NO_PLANNED_CLAUSE_RE = re.compile(
    r"[;,.]?\s*\b(?:no|kein(?:e|en)?)\s+[^.;\n]{1,60}\b(?:planned|requested|installed|needed|geplant|vorgesehen|gew[uü]nscht)\b[^.;\n]*",
    re.IGNORECASE,
)
_NON_PASSAGE_CATEGORIES = frozenset(
    {
        "outdoor_hp_location",
        "roof",
        "roof_tile",
        "scaffolding",
        "solar_thermal",
        "meter_cabinet",
        "meter_180",
        "hak",
        "heating_nameplate",
        "wall_penetration_outside",
    }
)
_PASSAGE_ONLY_NOTE_RE = re.compile(
    r"\b(?:door(?:way)?|stairs?|staircase|stairwell|corridor|hallway|headroom|carry[- ]route|delivery[- ]route|turning\s+(?:space|radius|clearance)|t[uü]r(?:breite)?|treppe|flur|durchgang)\b",
    re.IGNORECASE,
)
_NON_PASSAGE_ISSUE_RE = re.compile(
    r"\b(?:window|light\s*well|r290|refrigerant|boundary|neighbo[u]?r|fence|noise|acoustic|setback|condensate|drain|fuse|hak|breaker|meter|capacity|14a|asbestos|roof|tile|shading|battery|storage|gas|oil|boiler|clutter|pipe|obstruction|cable|power\s+line)\b",
    re.IGNORECASE,
)
_JOB_LINE_PREFIX_RE = re.compile(
    r"(?:^|[.;\n]\s*)for\s+this\s+job\s+the\s+planner\s+still\s+needs\s*:[^.\n]*\.?",
    re.IGNORECASE,
)
_JOB_NOTE_REDUNDANT_PREFIX_RE = re.compile(
    r"^\s*(?:for\s+this\s+job\s+the\s+planner\s+still\s+needs\s*:\s*)?"
    r"(?:(?:the\s+)?planner\s+(?:still\s+)?(?:needs?\s+to|needs?|must|should|will)\s*(?:verify|check|assess|confirm|review|measure)?\s+|"
    r"(?:planner|specialist|electrician)\s+(?:review|verification|assessment|check)\s+(?:is\s+)?(?:needed|required)\s+(?:for|of)\s+)",
    re.IGNORECASE,
)
_SUPPLY_INTENT_RE = re.compile(
    r"\b(?:main[- ]?fuse|hak|supply\s+(?:rating|capacity)|hausanschluss|hauptsicherung|amp(?:ere)?|high\s+load|additional\s+load|load\s+check|14a|3\s*x\s*\d+\s*a)\b",
    re.IGNORECASE,
)
_SCOPE0_ASBESTOS_NOTE_RE = re.compile(
    r"\b(?:asbestos|wellasbest|eternit|fib(?:re|er)[- ]?cement|corrugated(?:\s+\w+){0,2}\s+(?:roof|sheet|cement)|trgs\s*519)\b",
    re.IGNORECASE,
)
_SCOPE0_LEGACY_CAB_NOTE_RE = re.compile(
    r"\b(?:wooden\s+(?:meter\s+)?board|wood\s+board|porcelain(?:\s+screw)?\s+fuse|diazed|legacy\s+(?:meter\s+)?(?:board|cabinet)|cabinet\s+(?:replacement|upgrade)|full\s+replacement|exposed\s+live\s+hak)\b",
    re.IGNORECASE,
)
_DISTINCT_JOB_NEED_BEYOND_SCOPE0_RE = re.compile(
    r"\b(?:main[- ]?fuse|hauptsicherung|hak\s+(?:rating|capacity|amp|size)|fuse\s+rating|supply\s+(?:rating|capacity)|"
    r"free\s+(?:space|breaker|din|slot|bay)|spare\s+(?:space|breaker|slot|bay)|meter\s+bay|z[aä]hlerplatz|§?\s*14a|"
    r"wallbox|ev\s+charg|ladestation|door(?:way)?|stairs?|headroom|turning\s+(?:space|radius|clearance)|"
    r"carry[- ]route|delivery[- ]route|r290|basement\s+window|light\s*well|noise\s+setback|acoustic|neighbo[u]?r|boundary|"
    r"battery|batteriespeicher|stromspeicher|floor\s+(?:space|depth|footprint|clearance)|wall\s+(?:space|footprint))\b",
    re.IGNORECASE,
)
_JOB_NEED_HP_OUTDOOR_RE = re.compile(
    r"\b(?:r290|refrigerant|propane|(?:low|basement)\s+windows?|light\s*well|lichtschacht|"
    r"noise\s+setback|acoustic(?:\s+setback)?|sound\s+(?:clearance|setback)|"
    r"neighbo[u]?r\w*\s+(?:boundary|distance|setback|separation|wall|noise)|"
    r"boundary\s+(?:distance|setback|separation|noise)|property\s+(?:line|boundary)|3\s*m\s+(?:check|setback|clearance|distance)|"
    r"abstand|nachbar|grenze|schall)\b",
    re.IGNORECASE,
)
_JOB_NEED_BATTERY_SUBSTANCE_RE = re.compile(
    r"\b(?:floor\s+(?:space|depth|footprint|area|clearance)|wall\s+(?:space|footprint|clearance|suitability)|"
    r"wall\s+and\s+floor|depth|footprint|clutter\w*|gas\s+(?:boiler|pipe|line|area)|heating\s+pipe|"
    r"clear\s+(?:space|wall|floor)|unobstructed|stack(?:ing|ed)?|platz|abstand|tiefe|wand|boden)\b",
    re.IGNORECASE,
)
_JOB_NEED_BATTERY_RE = re.compile(
    r"\b(?:batter(?:y|ies)|batteriespeicher|heimspeicher|stromspeicher|storage\s+tower|home\s+storage|speicher(?:turm|platz)?|"
    r"floor\s+(?:space|depth|footprint|area|clearance)|wall\s+(?:space|footprint|clearance|suitability)|"
    r"wall\s+and\s+floor|depth|footprint|clutter\w*|gas\s+(?:boiler|pipe|line|area)|clear\s+(?:space|wall|floor)|unobstructed|stack(?:ing|ed)?)\b",
    re.IGNORECASE,
)
_JOB_NEED_CABINET_LOAD_RE = re.compile(
    r"\b(?:main[- ]?fuse|hauptsicherung|hak\s+(?:rating|capacity|amp|size)?|fuse\s+rating|supply\s+(?:rating|capacity)|"
    r"free\s+(?:space|breaker|din|slot|bay)|spare\s+(?:space|breaker|slot|bay)|cabinet\s+space|meter\s+bay|z[aä]hlerplatz|"
    r"§?\s*14a|wallbox|ev\s+charg|ladestation|load\s+(?:capacity|review|check)|amp(?:ere)?|service\s+(?:fuse|rating|capacity)|"
    r"breaker\s+(?:space|capacity|panel)|sub[- ]?distribution|cable\s+route|reserve\s+space)\b",
    re.IGNORECASE,
)
_JOB_NEED_PV_RE = re.compile(
    r"\b(?:pv|photovolta\w*|solar|roof|dach|tile|ziegel|rafter|sparren|shad(?:ing|ow)|schatten|"
    r"chimney|dormer|gaube|skylight|obstacle|scaffold\w*|ger[uü]st|facade|eaves|traufe|"
    r"inverter|wechselrichter|string|structural|damage|cracked|moss|slope|pitch|orientation|access|walkway|wall\s+space)\b",
    re.IGNORECASE,
)
_JOB_NEED_HP_GENERAL_RE = re.compile(
    r"\b(?:heat\s+pump|w[aä]rmepumpe|buffer\s+tank|pufferspeicher|cylinder|monoblock|"
    r"indoor\s+unit|outdoor\s+unit|condensate|drain|hydraulic|radiator|heating\s+pipe|boiler|wall\s+penetration|core\s+drill|"
    r"window|clearance|setback|footprint|space|access|route)\b",
    re.IGNORECASE,
)


def _cleanup_text_punctuation(s: str) -> str:
    s = re.sub(r"\(\s*\)", "", s)
    s = re.sub(r"\b(?:is|ist)\s*(?=[,;:.]|$)", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s*,\s*,+", ", ", s)
    s = re.sub(r"\s*,\s*([.;:])", r"\1", s)
    s = re.sub(r"\s*;\s*([.;:])", r"\1", s)
    s = re.sub(r":\s*([.;])", r"\1", s)
    s = re.sub(r"\s+([,;:.])", r"\1", s)
    s = re.sub(r"\s+", " ", s).strip(" -:,;")
    return s


def _scrub_coaching_phrases(text: str, *, capitalize: bool = True) -> str:
    if not text:
        return ""
    s = text.replace("\u2014", ", ").replace("\u2013", ", ").replace("?", "")
    before_pat = s
    for pat in _COACHING_PHRASE_PATTERNS:
        s = pat.sub(" ", s)
    s = re.sub(r"^\s*(?:whether|if|about|regarding|ob)\b[\s,:;-]*", "", s, flags=re.IGNORECASE)
    changed = s != before_pat
    s = _cleanup_text_punctuation(s)
    if capitalize and changed and s and s[0].islower():
        s = s[0].upper() + s[1:]
    return s


def _scrub_years_and_age(text: str) -> str:
    if not text:
        return ""
    s = text
    for pat in _AGE_OR_YEAR_PHRASE_PATTERNS:
        s = pat.sub(" ", s)
    return _cleanup_text_punctuation(s)


def _excluded_patterns_for(
    excluded_scope: Optional[List[str]],
    requested_scope: Optional[List[str]] = None,
) -> Dict[str, re.Pattern[str]]:
    if not excluded_scope:
        return {}
    req_set = {str(x).strip().lower() for x in (requested_scope or []) if str(x).strip()}
    out: Dict[str, re.Pattern[str]] = {}
    for raw_sc in excluded_scope:
        sc = str(raw_sc).strip().lower()
        if sc == "wallbox" and "heat_pump" in req_set:
            out[sc] = _WALLBOX_EXCLUDED_NO_14A_RE
        elif sc in _EXCLUDED_SCOPE_PATTERNS:
            out[sc] = _EXCLUDED_SCOPE_PATTERNS[sc]
    return out


def _strip_excluded_scope_text(
    text: str,
    excluded_scope: Optional[List[str]],
    *,
    requested_scope: Optional[List[str]] = None,
) -> str:
    if not text:
        return ""
    pats = _excluded_patterns_for(excluded_scope, requested_scope)
    if not pats:
        return text
    s = _NO_PLANNED_CLAUSE_RE.sub("", text)
    req_set = {str(x).strip().lower() for x in (requested_scope or []) if str(x).strip()}
    non_excl_scopes = [sc for sc in _EXCLUDED_SCOPE_PATTERNS if sc not in pats]
    if req_set:
        keep_anchor_pats = [_EXCLUDED_SCOPE_PATTERNS[sc] for sc in req_set if sc in _EXCLUDED_SCOPE_PATTERNS]
    else:
        keep_anchor_pats = [_EXCLUDED_SCOPE_PATTERNS[sc] for sc in non_excl_scopes]

    kept_clauses: List[str] = []
    for raw_clause in re.split(r"[.;\n]+", s):
        cl = raw_clause.strip()
        if not cl:
            continue
        if not any(p.search(cl) for p in pats.values()):
            kept_clauses.append(cl)
            continue
        # Only trim excluded items out of a mixed clause when the clause also explicitly refers to a non-excluded scope.
        has_valid_anchor = any(p.search(cl) for p in keep_anchor_pats)
        if not has_valid_anchor:
            continue
        trimmed = cl
        for sc in pats:
            frag = _EXCLUDED_TERM_FRAGMENTS.get(sc)
            if not frag:
                continue
            trimmed = re.sub(
                rf"(?:,?\s*\b(?:and|or|und|oder)\b\s+|,\s*|\s*/\s*|\s*\+\s*){frag}",
                "",
                trimmed,
                flags=re.IGNORECASE,
            )
            trimmed = re.sub(
                rf"{frag}(?:\s*,?\s*\b(?:and|or|und|oder)\b\s*|\s*/\s*|\s*\+\s*)",
                "",
                trimmed,
                flags=re.IGNORECASE,
            )
        trimmed = _cleanup_text_punctuation(trimmed)
        if trimmed and not any(p.search(trimmed) for p in pats.values()):
            kept_clauses.append(trimmed)
    return _cleanup_text_punctuation("; ".join(kept_clauses))


def extract_job_context_for_vision(
    job_context: Optional[Any] = None,
    building_context: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Extract normalized visit job scope (what will be installed) for single-call job-aware photo checks.

    Accepts raw `client_context_md` Markdown, a parsed `building_context` dict, or a structured job dict.
    Builds on `reonic.building_context.parse_client_context_md` (`_parse_scope_intent`).
    Returns None when no visit job context is present (e.g., blank iOS template or job-free photo check),
    keeping job-free photo checks byte-for-byte identical.
    """
    if isinstance(job_context, dict) and job_context.get("_normalized_job_context"):
        return dict(job_context)

    raw_md = ""
    parsed_ctx: Optional[Dict[str, Any]] = None
    explicit_req: List[str] = []
    explicit_excl: List[str] = []

    if isinstance(job_context, str):
        raw_md = job_context.strip()
        if raw_md:
            parsed_ctx = parse_client_context_md(raw_md)
    elif isinstance(job_context, dict):
        if isinstance(job_context.get("client_context_md"), str):
            raw_md = job_context["client_context_md"].strip()
            if raw_md:
                parsed_ctx = parse_client_context_md(raw_md)
        if isinstance(job_context.get("crm_prior"), dict):
            parsed_ctx = job_context
        for x in job_context.get("requested_scope") or []:
            tok = str(x).strip().lower()
            if tok in _JOB_SCOPE_LABELS and tok not in explicit_req:
                explicit_req.append(tok)
        for x in job_context.get("excluded_scope") or []:
            tok = str(x).strip().lower()
            if tok in _JOB_SCOPE_LABELS and tok not in explicit_excl:
                explicit_excl.append(tok)

    if parsed_ctx is None and isinstance(building_context, dict):
        parsed_ctx = building_context

    crm = (parsed_ctx or {}).get("crm_prior") if isinstance(parsed_ctx, dict) else {}
    if not isinstance(crm, dict):
        crm = {}

    requested = list(explicit_req)
    for x in crm.get("requested_scope") or []:
        tok = str(x).strip().lower()
        if tok in _JOB_SCOPE_LABELS and tok not in requested:
            requested.append(tok)

    excluded = list(explicit_excl)
    for x in crm.get("excluded_scope") or []:
        tok = str(x).strip().lower()
        if tok in _JOB_SCOPE_LABELS and tok not in excluded and tok not in requested:
            excluded.append(tok)

    sections = crm.get("client_context_sections") if isinstance(crm.get("client_context_sections"), dict) else {}
    intent_lines: List[str] = []
    for key in _INTENT_SECTION_KEYS:
        vals = sections.get(key)
        if isinstance(vals, list):
            for v in vals:
                s = str(v or "").strip()
                if s and s not in intent_lines:
                    intent_lines.append(s)
    if not intent_lines and sections:
        for key, vals in sections.items():
            if "watch" in key or "risk" in key or "caution" in key or "achtung" in key:
                continue
            if isinstance(vals, list):
                for v in vals:
                    s = str(v or "").strip()
                    if s and s not in intent_lines:
                        intent_lines.append(s)
    if not intent_lines and raw_md:
        for line in raw_md.splitlines():
            s = re.sub(r"^[-*•#\s]+", "", line).strip()
            if s and not line.strip().startswith("#"):
                intent_lines.append(s)

    intent_text = "; ".join(intent_lines)
    intent_text = re.sub(r"[\r\n\t]+", " ", intent_text)
    intent_text = re.sub(r"\s+", " ", intent_text).strip()[:280]

    # Broaden synonym detection for paraphrased English/German job notes without clobbering negations.
    if intent_text:
        pos_intent = re.sub(
            r"\b(?:no|without|not\s+(?:wanting|looking\s+for|planning|installing|replacing)|don['’]t\s+(?:need|want)|kein[en]?|nicht|ohne)\s+[^.,;\n]{0,50}",
            " ",
            intent_text.lower(),
        )
        if "wallbox" not in requested and "wallbox" not in excluded and re.search(
            r"\b(?:charging\s+(?:point|station|box)|ladestation|ladebox|ev\s+charging|e-auto\s+laden)\b",
            pos_intent,
        ):
            requested.append("wallbox")
        if "battery" not in requested and "battery" not in excluded and re.search(
            r"\b(?:heimspeicher|batteriespeicher|stromspeicher|home\s+storage|powerwall)\b",
            pos_intent,
        ):
            requested.append("battery")
        if "heat_pump" not in requested and "heat_pump" not in excluded and re.search(
            r"\b(?:air[- ]source|luft[- ]wasser|ground[- ]source|monoblock)\b",
            pos_intent,
        ):
            requested.append("heat_pump")

    requested = sorted(set(requested))
    excluded = sorted(set(excluded) - set(requested))

    if not requested and not excluded and not intent_text:
        return None

    sig_payload = json.dumps(
        {"requested": requested, "excluded": excluded, "intent_text": intent_text.lower()},
        sort_keys=True,
        ensure_ascii=False,
    )
    cache_key = hashlib.sha256(sig_payload.encode("utf-8")).hexdigest()[:12]
    return {
        "_normalized_job_context": True,
        "requested": requested,
        "excluded": excluded,
        "intent_text": intent_text,
        "cache_key": cache_key,
    }


def _build_job_context_prompt_block(job_summary: Dict[str, Any]) -> str:
    """Build compact (<300 tok) scope-tailored job guidance appended ONLY when a visit job is active."""
    req = job_summary.get("requested") or []
    excl = job_summary.get("excluded") or []
    intent_text = str(job_summary.get("intent_text") or "").strip()
    req_str = ", ".join(_JOB_SCOPE_LABELS.get(x, x) for x in req) if req else "infer from note"
    excl_str = ", ".join(_JOB_SCOPE_LABELS.get(x, x) for x in excl) if excl else "none"
    note_part = f" | Note: {intent_text}" if intent_text else ""
    active = set(req) if req else (set(_JOB_SCOPE_LABELS) - set(excl))
    note_asks_supply = bool(_SUPPLY_INTENT_RE.search(intent_text))

    needs: List[str] = []
    if "wallbox" in active or note_asks_supply:
        needs.append(
            "Cabinet/HAK: needs main fuse rating or HAK capacity AND free space (§14a); "
            "both shown -> ok; missing/tight (even on legacy board) -> specialist_review + job_check_note naming main fuse rating and free space."
        )
    elif active in ({"pv"}, {"heat_pump"}, {"battery"}, {"pv", "battery"}):
        needs.append(
            "Cabinet/HAK: modern open -> ok (job_check_note=null); legacy board/fuses -> hazards+specialist_review, job_check_note=null."
        )
    else:
        needs.append(
            "Cabinet/HAK: modern open -> ok if rating/space shown; flag only if rating or space is lacking."
        )
    if "heat_pump" in active:
        needs.append(
            "Indoor passage (any indoor photo showing doorway/stairs/corridor; never outdoor/roof/cabinet): "
            "flag specialist_review if delivery clearance (doorway width, stairs, ceiling headroom, turning space) is tight or not all visible."
        )
        needs.append(
            "Outdoor spot: clear wall away from windows/boundary -> ok; flag ONLY if low windows/light wells or close boundary/neighbour wall/fence visible (R290 or boundary noise setback)."
        )
    if "battery" in active:
        needs.append(
            "Battery wall/boiler room (not doorway/stairs-only photos): needs clear wall AND visible open floor depth away from gas/heat pipes; "
            "flag specialist_review if cluttered, tight by gas/heat pipes, or floor depth not shown; clear wall+floor -> ok."
        )
    if "pv" in active:
        needs.append(
            "Roof/exterior: clear roof or facade/access -> ok; flag only damage, major shading/obstacles, or asbestos."
        )

    return (
        "\nVISIT JOB CONTEXT (ONLY this job; no excluded items, years, questions, or coaching):\n"
        f"- Planned installation: {req_str} | Excluded: {excl_str}{note_part}\n"
        + " ".join(needs)
        + "\n"
        "Categories: indoor room/wall/access -> indoor_hp_location (or heating for boilers); exterior wall/access -> scaffolding or outdoor_hp_location; neutral receipt_label. "
        "Photo shows what THIS job needs -> ok, job_check_note=null; lacks a need for THIS job -> specialist_review + job_check_note (<=18 words, no Planner must/needs). "
        "Safety holds: closed cover, asbestos, wooden board, porcelain fuses, exposed HAK -> hazards+specialist_review (job_check_note=null unless THIS job lacks a separate need); legible meter_180 -> ok. "
        "Think in <=3 short bullet points, NEVER draft JSON or repeat field names in thoughts, output compact single-line JSON immediately."
    )


def _build_second_opinion_job_line(job_summary: Dict[str, Any]) -> str:
    """One-line job summary (~35 tokens) for the parallel second-opinion audit."""
    req = job_summary.get("requested") or []
    excl = job_summary.get("excluded") or []
    req_str = ", ".join(_JOB_SCOPE_LABELS.get(x, x) for x in req) if req else "see visit note"
    excl_str = ", ".join(_JOB_SCOPE_LABELS.get(x, x) for x in excl) if excl else "none"
    return (
        f"\nVISIT JOB CONTEXT: Planned installation: {req_str}; Excluded: {excl_str}. "
        "Think minimally without drafting JSON; output compact single-line JSON immediately."
    )


def _normalize_fast_nudge_payload(
    parsed: Dict[str, Any],
    *,
    excluded_scope: Optional[List[str]] = None,
    requested_scope: Optional[List[str]] = None,
    job_intent_text: Optional[str] = None,
) -> Dict[str, Any]:
    """Enforce deterministic safety, off-topic, and sharp-paper-vs-nameplate invariants on fast_nudge JSON."""
    out = dict(parsed or {})
    domain_cats = {
        "meter_cabinet",
        "meter_180",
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
    raw_cat = str(out.get("category") or "other").strip().lower()
    raw_cat = _HEATING_PIPE_CATEGORY_ALIASES.get(raw_cat, raw_cat)
    q_issues = [str(x).strip() for x in (out.get("quality_issues") or []) if str(x).strip()]
    hazards = [str(x).strip() for x in (out.get("hazards") or []) if str(x).strip()]
    np_doc_type = _clean_optional_str(out.get("nameplate_document_type"))
    if np_doc_type is not None:
        np_doc_type = np_doc_type.lower()
        if np_doc_type not in ("manufacturer_nameplate", "service_paper_or_sticker", "other"):
            np_doc_type = None

    # Promotion Contract (Council #21 / Astra Q1): explicit capture_medium separates installed physical hardware
    # from printed brochures/manuals or digital screens so a crisp brochure NEVER mints an installed boiler SKU/year!
    raw_medium = _clean_optional_str(out.get("capture_medium"))
    valid_media = {
        "installed_physical_hardware",
        "printed_manual_or_brochure",
        "customer_invoice_or_protocol",
        "digital_screen_recapture",
        "cannot_tell",
    }
    capture_medium = raw_medium.lower() if (raw_medium and raw_medium.lower() in valid_media) else "installed_physical_hardware"
    if "brochure_or_screen_not_hardware" in q_issues and capture_medium == "installed_physical_hardware":
        capture_medium = "printed_manual_or_brochure"
    out["capture_medium"] = capture_medium

    raw_comp_scope = _clean_optional_str(out.get("component_scope"))
    valid_scopes = {"whole_asset", "boiler_body", "burner_unit", "hot_water_tank", "sub_distribution_panel"}
    out["component_scope"] = (
        raw_comp_scope.lower() if (raw_comp_scope and raw_comp_scope.lower() in valid_scopes) else "whole_asset"
    )

    is_non_hardware_spoof = capture_medium in ("printed_manual_or_brochure", "digital_screen_recapture")

    # Sharp-photo wrong-paper hard gate: a hanging service/chimney-sweep slip or inspection sticker
    # is NEVER accepted as a manufacturer nameplate and NEVER supplies a manufacture_year.
    is_service_paper = (
        np_doc_type == "service_paper_or_sticker"
        or "service_paper_not_nameplate" in q_issues
    )

    # Deterministic heating-pipe routing (agent H): when the model's own boxes, receipt_label,
    # or silent_hint explicitly describe residential heating pipework (VL/RL, manifold, heat meter,
    # copper/insulated heating pipes) without off-topic/cable-tray/drill-mark/indoor-pad cues,
    # stabilize routing onto existing category='heating' (slot a154952f) before off-domain stripping.
    if (
        not is_non_hardware_spoof
        and not is_service_paper
        and str(out.get("status") or "").strip().lower() != "not_checked"
        and "model_timeout_or_error" not in {str(q).strip().lower() for q in q_issues}
    ):
        _pipe_lbl = str(out.get("receipt_label") or "").strip()
        _pipe_hint = str(out.get("silent_hint") or "").strip()
        _pipe_box_labels = [
            str(b.get("label") or "").strip()
            for b in (out.get("bounding_boxes") or [])
            if isinstance(b, dict) and str(b.get("label") or "").strip()
        ]
        _pipe_blob = " ".join([_pipe_lbl, _pipe_hint, *_pipe_box_labels])
        if (
            raw_cat == "heating"
            and _pipe_blob
            and _COMMERCIAL_UTILITY_RUN_RE.search(_pipe_blob)
            and not _CORE_HEATING_UNIT_RE.search(_pipe_blob)
        ):
            raw_cat = "other"
            out["category"] = "other"
        elif _pipe_blob and not _NON_HEATING_PIPE_EXCLUSION_RE.search(_pipe_blob):
            if raw_cat not in domain_cats and _EXPLICIT_HEATING_PIPE_RE.search(_pipe_blob):
                raw_cat = "heating"
                out["category"] = "heating"
                _st_pre = str(out.get("status") or "").strip().lower()
                _q_pre_set = {str(q).strip().lower() for q in q_issues}
                if _st_pre in ("", "cannot_tell", "not_site_photo"):
                    if _q_pre_set & _PIPE_RETAKE_ISSUES:
                        out["status"] = "retake"
                        out["detail_visibility"] = "not_visible"
                    else:
                        out["status"] = "ok"
                        out["detail_visibility"] = "visible"
                elif _st_pre == "ok" and str(out.get("detail_visibility") or "").strip().lower() in ("", "cannot_tell"):
                    out["detail_visibility"] = "visible"
            elif (
                raw_cat == "wall_penetration_inside"
                and not _PLANNED_DRILL_MARK_RE.search(_pipe_blob)
                and (_EXPLICIT_HEATING_PIPE_RE.search(_pipe_blob) or _WALL_HEATING_PIPE_RE.search(_pipe_blob))
            ):
                raw_cat = "heating"
                out["category"] = "heating"
                if not _pipe_lbl or _GENERIC_WALL_PEN_LABEL_RE.match(_pipe_lbl):
                    out["receipt_label"] = "heating pipes"
            elif (
                raw_cat == "indoor_hp_location"
                and str(out.get("status") or "").strip().lower() == "ok"
                and not out.get("job_check_note")
                and not _INDOOR_SPACE_FOCUS_RE.search(f"{_pipe_lbl} {_pipe_hint}")
                and bool(_pipe_box_labels)
                and all(_PIPE_ONLY_BOX_RE.search(bl) for bl in _pipe_box_labels)
                and (_EXPLICIT_HEATING_PIPE_RE.search(_pipe_blob) or _WALL_HEATING_PIPE_RE.search(_pipe_blob))
            ):
                raw_cat = "heating"
                out["category"] = "heating"
                if not _pipe_lbl or "indoor" in _pipe_lbl.lower() or "utility room" in _pipe_lbl.lower():
                    out["receipt_label"] = "heating pipes"
    if is_non_hardware_spoof:
        out["category"] = raw_cat if raw_cat in domain_cats else "other"
        out["status"] = "retake"
        out["detail_visibility"] = "not_visible"
        out["replacement_likely"] = "cannot_tell"
        out["tile_type"] = None
        out["manufacture_year"] = None
        out["manufacturer"] = None
        out["heater_model"] = None
        out["heater_fuel"] = None
        out["bounding_boxes"] = []
        hazards = []
        if "brochure_or_screen_not_hardware" not in q_issues:
            q_issues.append("brochure_or_screen_not_hardware")
        out["silent_hint"] = (
            "Photo shows a printed brochure/manual or screen rather than installed site hardware. "
            "Photograph the physical unit and its mounted rating plate (Typenschild) on site."
        )
    elif is_service_paper:
        raw_cat = "heating_nameplate"
        out["category"] = "heating_nameplate"
        out["nameplate_document_type"] = "service_paper_or_sticker"
        out["status"] = "retake"
        out["detail_visibility"] = "not_visible"
        out["replacement_likely"] = "cannot_tell"
        out["tile_type"] = None
        out["manufacture_year"] = None
        out["manufacturer"] = None
        out["heater_model"] = None
        out["heater_fuel"] = None
        hazards = []
        if "service_paper_not_nameplate" not in q_issues:
            q_issues.append("service_paper_not_nameplate")
        hint_now = str(out.get("silent_hint") or "").strip()
        if not hint_now or not re.search(r"nameplate|typenschild|rating\s+plate|plate", hint_now, re.I):
            out["silent_hint"] = (
                "That is a service slip, not the nameplate. Photograph the permanent metal plate (Typenschild) on the heating unit."
            )
    elif raw_cat not in domain_cats:
        # M-0267 #1 / Stranger Test #5: off-topic photos MUST NEVER emit domain claims, boxes, hazards, or green 'ok'
        out["category"] = "other"
        out["replacement_likely"] = "cannot_tell"
        hazards = []
        out["tile_type"] = None
        out["bounding_boxes"] = []
        out["nameplate_document_type"] = None
        out["manufacture_year"] = None
        out["manufacturer"] = None
        out["heater_model"] = None
        out["heater_fuel"] = None
        if out.get("status") not in ("retake", "not_checked", "cannot_tell"):
            out["status"] = "cannot_tell"
        if out.get("status") == "cannot_tell":
            out["detail_visibility"] = "cannot_tell"
    else:
        out["category"] = raw_cat
        raw_hmodel = out.get("heater_model")
        if raw_hmodel is None:
            cand_m = _clean_optional_str(out.get("model"))
            if cand_m and not cand_m.lower().startswith("gemini-"):
                raw_hmodel = cand_m
        if raw_cat == "heating_nameplate":
            out["nameplate_document_type"] = np_doc_type
            out["manufacture_year"] = _parse_valid_manufacture_year(out.get("manufacture_year"))
            out["manufacturer"] = _clean_optional_str(out.get("manufacturer"))
            out["heater_model"] = _clean_optional_str(raw_hmodel)
            out["serial_number"] = _clean_optional_str(out.get("serial_number"))
            out["heater_fuel"] = _norm_optional_fuel(out.get("heater_fuel"))
            # Illegible / retake / unreadable nameplate MUST NEVER carry a guessed manufacture_year.
            if (
                out.get("status") in ("retake", "cannot_tell", "not_checked", "not_site_photo")
                or out.get("detail_visibility") in ("not_visible", "cannot_tell")
                or "unreadable_label" in q_issues
            ):
                out["manufacture_year"] = None
                out["manufacturer"] = None
                out["heater_model"] = None
                out["serial_number"] = None
                out["heater_fuel"] = None
                if out.get("status") == "ok":
                    out["status"] = "retake"
                if "unreadable_label" not in q_issues and out.get("status") == "retake":
                    q_issues.append("unreadable_label")
            elif out.get("status") == "ok":
                if out["manufacture_year"] is None and not out["manufacturer"] and not out["heater_model"] and not out["serial_number"]:
                    out["status"] = "retake"
                    out["detail_visibility"] = "not_visible"
                    if "unreadable_label" not in q_issues:
                        q_issues.append("unreadable_label")
                elif out.get("nameplate_document_type") is None:
                    out["nameplate_document_type"] = "manufacturer_nameplate"
        elif raw_cat == "heating":
            out["nameplate_document_type"] = np_doc_type
            out["manufacture_year"] = (
                _parse_valid_manufacture_year(out.get("manufacture_year"))
                if out.get("status") == "ok" and out.get("detail_visibility") == "visible"
                else None
            )
            out["manufacturer"] = _clean_optional_str(out.get("manufacturer")) if out.get("status") == "ok" else None
            out["heater_model"] = _clean_optional_str(raw_hmodel) if out.get("status") == "ok" else None
            out["heater_fuel"] = _norm_optional_fuel(out.get("heater_fuel")) if out.get("status") == "ok" else None
        else:
            out["nameplate_document_type"] = None
            out["manufacture_year"] = None
            out["manufacturer"] = None
            out["heater_model"] = None
            out["heater_fuel"] = None
            if raw_cat == "meter_180":
                out["replacement_likely"] = "cannot_tell"

    if (
        not is_non_hardware_spoof
        and not is_service_paper
        and out.get("status") == "ok"
        and raw_cat in (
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
        )
        and out.get("replacement_likely") not in ("not_applicable",)
    ):
        # Council #21 fix (j2dsl7 roof bug): replacement_likely applies to meter cabinets/HAK, not roofs or boilers!
        out["replacement_likely"] = "not_applicable"

    if (
        out.get("status") in ("retake", "specialist_review", "cannot_tell", "not_checked")
        or out.get("detail_visibility") in ("not_visible", "cannot_tell")
    ) and out.get("replacement_likely") == "no":
        out["replacement_likely"] = "cannot_tell"

    _fixable_cam_issues = {"too_zoomed_in", "dark", "blur", "finger_obstruction", "flash_glare"}
    _closed_or_legacy_hz = {"closed_nar_cover", "closed_hak_cover", "wooden_meter_board", "porcelain_screw_fuses", "exposed_live_hak"}
    # Agent H (M-0311) + Astra (M-0314): a cropped/dark/blurry/obstructed cabinet with NO closed cover or legacy hazard
    # is a fixable retake, NEVER a silent specialist_review or invented closed_nar_cover!
    if (
        out.get("category") == "meter_cabinet"
        and out.get("status") == "specialist_review"
        and (set(q_issues) & _fixable_cam_issues)
        and "closed_cover" not in q_issues
        and not (set(hazards) & _closed_or_legacy_hz)
    ):
        out["status"] = "retake"
        out["detail_visibility"] = "not_visible"
        out["replacement_likely"] = "cannot_tell"

    vis = str(out.get("detail_visibility") or "cannot_tell")
    if out.get("status") == "ok" and vis in ("cannot_tell", "not_visible"):
        # Truthful Hints Rule 3 + Sol #5: NEVER give a green 'ok' receipt when required detail is unreadable/cannot_tell!
        if out.get("category") in ("meter_cabinet", "hak"):
            if (set(q_issues) & _fixable_cam_issues) and "closed_cover" not in q_issues and not (set(hazards) & _closed_or_legacy_hz):
                out["status"] = "retake"
            else:
                out["status"] = "specialist_review"
        elif out.get("category") == "other":
            out["status"] = "cannot_tell"
        else:
            out["status"] = "retake"
            if out.get("category") == "heating_nameplate":
                out["manufacture_year"] = None
                out["manufacturer"] = None
                out["heater_model"] = None
                if "unreadable_label" not in q_issues:
                    q_issues.append("unreadable_label")

    # Fixable camera-flaw consistency (T2C live miss #1 + P3 finger_obstruction fix):
    # A photo whose quality_issues holds a fixable camera flaw (finger_obstruction, blur, dark,
    # flash_glare, too_zoomed_in) is ALWAYS a retake, never cannot_tell, without inventing or
    # changing a category. Also preserves glare/too-close consistency for sun_glare.
    _glare_or_close = {"flash_glare", "sun_glare", "too_zoomed_in"}
    _glare_retake_cats = {
        "heating",
        "heating_nameplate",
        "meter_cabinet",
        "meter_180",
        "hak",
        "roof",
        "roof_tile",
        "solar_thermal",
    }
    _q_lower_pre = {str(q).strip().lower() for q in q_issues}
    _h_lower_pre = {str(h).strip().lower() for h in hazards}
    _has_closed_pre = (
        "closed_cover" in _q_lower_pre
        or "closed_nar_cover" in _h_lower_pre
        or "closed_hak_cover" in _h_lower_pre
    )
    _raw_lbl_pre = str(out.get("receipt_label") or "").strip()
    _promoted_cannot_tell_to_retake = False
    if (
        out.get("status") == "cannot_tell"
        and not _has_closed_pre
        and (
            bool(_q_lower_pre & _fixable_cam_issues)
            or (
                bool(_q_lower_pre & _glare_or_close)
                and (
                    out.get("category") in _glare_retake_cats
                    or (out.get("category") == "other" and bool(_GLARE_RETAKE_LABEL_RE.search(_raw_lbl_pre)))
                )
            )
        )
    ):
        out["status"] = "retake"
        out["detail_visibility"] = "not_visible"
        out["replacement_likely"] = "cannot_tell"
        _promoted_cannot_tell_to_retake = True

    # Principled safety invariant: a failed or unverifiable photo (retake/cannot_tell) cannot support
    # a meter-cabinet replacement verdict (neither "yes" nor "no").
    if out.get("status") in ("retake", "cannot_tell"):
        out["replacement_likely"] = "cannot_tell"

    # M-0620 safety guard on silent_hint: never advise breaking a seal, unscrewing a cover,
    # opening anything sealed/locked, removing heater casing, or saying "open it" without "by hand".
    # Negation counts ONLY for the action it governs within its own clause (Blocker 3).
    def _action_is_negated_in_clause(clause: str, match_start: int) -> bool:
        before = clause[:match_start]
        if _DIRECT_NEG_PREFIX_RE.search(before):
            return True
        if _COORDINATED_OR_NEG_PREFIX_RE.search(before):
            return True
        return False

    def _hint_has_unsafe_cover_instruction(txt: str, *, is_hak: bool, check_bare_door: bool = False) -> bool:
        for raw_clause in _CLAUSE_SPLIT_RE.split(txt):
            clause = raw_clause.strip()
            if not clause:
                continue
            for m in _UNSAFE_SEALED_OR_TOOL_RE.finditer(clause):
                if not _action_is_negated_in_clause(clause, m.start()):
                    return True
            for m in _OPEN_IT_RE.finditer(clause):
                if not _action_is_negated_in_clause(clause, m.start()):
                    if is_hak or "by hand" not in clause[m.start() : m.end() + 20].lower():
                        return True
            for m in _UNSAFE_COVER_OR_CASING_RE.finditer(clause):
                if not _action_is_negated_in_clause(clause, m.start()):
                    if is_hak or not _SAFE_HAND_OPEN_RE.search(clause[m.start() : m.end() + 20]):
                        return True
            if check_bare_door:
                for m in _UNSAFE_CABINET_DOOR_RE.finditer(clause):
                    if not _action_is_negated_in_clause(clause, m.start()):
                        if is_hak or not _SAFE_HAND_OPEN_RE.search(clause[m.start() : m.end() + 20]):
                            return True
        return False

    # Scope 0 safety invariant: suspected asbestos roof is ALWAYS outcome 3 ("specialist_review", accepted
    # with a note for the planner), NEVER silently green 'ok' regardless of job context.
    if out.get("status") == "ok" and "asbestos_suspected" in {str(h).strip().lower() for h in hazards}:
        out["status"] = "specialist_review"

    _q_lower_guard = {str(q).strip().lower() for q in q_issues}
    _h_lower_guard = {str(h).strip().lower() for h in hazards}
    _has_closed_guard = (
        "closed_cover" in _q_lower_guard
        or "closed_nar_cover" in _h_lower_guard
        or "closed_hak_cover" in _h_lower_guard
    )
    _is_hak_hint = out.get("category") == "hak" or "closed_hak_cover" in _h_lower_guard
    _check_bare_door = _has_closed_guard or out.get("category") in ("meter_cabinet", "hak", "meter_180")
    hint_txt = str(out.get("silent_hint") or "").strip()
    if hint_txt and _hint_has_unsafe_cover_instruction(
        hint_txt, is_hak=_is_hak_hint, check_bare_door=_check_bare_door
    ):
        if out.get("category") in ("heating_nameplate", "heating"):
            out["silent_hint"] = (
                "Do not remove any heater casing; photograph the exterior rating plate (Typenschild) or invoice."
            )
        elif not _has_closed_guard:
            out["silent_hint"] = (
                "Do not touch live parts; never break a seal or unscrew a cover: if it's sealed or locked, the electrician will check it."
            )
        elif _is_hak_hint:
            out["silent_hint"] = (
                "Cover is closed, so the inside isn't in the photo. "
                "Never break a seal or unscrew a cover: if it's sealed or locked, the electrician will check it."
            )
        else:
            out["silent_hint"] = (
                "Cover is closed, so the inside isn't in the photo. "
                "If the door opens by hand, open it by hand and take the photo again. "
                "Never break a seal or unscrew a cover: if it's sealed or locked, the electrician will check it."
            )

    def _clean_job_check_note(raw_note: Any) -> Optional[str]:
        if raw_note is None:
            return None
        s = str(raw_note).strip()
        if not s or s.lower() in ("null", "none", "unknown", "n/a", "unreadable"):
            return None
        s = _scrub_coaching_phrases(s)
        s = _scrub_years_and_age(s)
        s = _strip_excluded_scope_text(s, excluded_scope, requested_scope=requested_scope)
        s = _JOB_NOTE_REDUNDANT_PREFIX_RE.sub("", s)
        s = _cleanup_text_punctuation(s).strip(" -:,;.")
        if not s:
            return None
        if _hint_has_unsafe_cover_instruction(s, is_hak=_is_hak_hint, check_bare_door=_check_bare_door):
            return None
        return s[:160]

    _raw_job_note_str = str(out.get("job_check_note") or "").strip()
    _had_nonempty_raw_job_note = bool(
        _raw_job_note_str
        and _raw_job_note_str.lower() not in ("null", "none", "unknown", "n/a", "unreadable")
    )
    job_note = _clean_job_check_note(out.get("job_check_note"))
    _job_note_stripped_by_excluded = bool(
        _had_nonempty_raw_job_note
        and job_note is None
        and excluded_scope
        and out.get("status") == "specialist_review"
    )
    if (
        out.get("status") == "ok"
        or _has_closed_guard
        or is_non_hardware_spoof
        or is_service_paper
        or out.get("category") == "other"
    ):
        job_note = None
        _job_note_stripped_by_excluded = False

    # Scope-0 safety hazards (asbestos roof, wooden board, porcelain fuses, exposed HAK) are job-independent
    # and already reported via hazards + silent_hint; do NOT echo them alone as a job-specific need line.
    if job_note:
        _distinct_need = bool(_DISTINCT_JOB_NEED_BEYOND_SCOPE0_RE.search(job_note))
        if (
            "asbestos_suspected" in _h_lower_guard
            and _SCOPE0_ASBESTOS_NOTE_RE.search(job_note)
            and not _distinct_need
        ):
            job_note = None
        elif (
            bool(_h_lower_guard & {"wooden_meter_board", "porcelain_screw_fuses", "exposed_live_hak"})
            and _SCOPE0_LEGACY_CAB_NOTE_RE.search(job_note)
            and not _distinct_need
        ):
            job_note = None

    # Job-scope tying guard: drop job_check_note when it does not name something tied to THIS visit's
    # active planned scope (e.g. doorway/stairs when heat_pump is not planned, or wallbox/main-fuse on PV-only).
    # If a clear hazard-free photo was escalated to specialist_review ONLY for that untied need, keep it accepted ('ok').
    _req_scope_set = {str(x).strip().lower() for x in (requested_scope or []) if str(x).strip()}
    _excl_scope_set = {str(x).strip().lower() for x in (excluded_scope or []) if str(x).strip()}
    if _req_scope_set:
        _active_scope: Optional[set[str]] = set(_req_scope_set)
    elif _excl_scope_set:
        _active_scope = set(_JOB_SCOPE_LABELS) - _excl_scope_set
    else:
        _active_scope = None

    def _downgrade_untied_review_to_ok() -> None:
        if (
            out.get("status") == "specialist_review"
            and out.get("detail_visibility") == "visible"
            and not hazards
            and not q_issues
        ):
            out["status"] = "ok"
            out["silent_hint"] = ""

    if _job_note_stripped_by_excluded:
        _downgrade_untied_review_to_ok()

    if job_note and _active_scope:
        _note_asks_supply = bool(_SUPPLY_INTENT_RE.search(str(job_intent_text or "")))
        _has_hp_passage = bool(_PASSAGE_ONLY_NOTE_RE.search(job_note))
        _has_hp_outdoor = bool(_JOB_NEED_HP_OUTDOOR_RE.search(job_note))
        _has_bat_substance = bool(_JOB_NEED_BATTERY_SUBSTANCE_RE.search(job_note))
        _has_cab_load = bool(_JOB_NEED_CABINET_LOAD_RE.search(job_note))
        _has_pv_need = bool(_JOB_NEED_PV_RE.search(job_note))
        _has_hp_general = bool(_JOB_NEED_HP_GENERAL_RE.search(job_note))

        _untied = False
        if "heat_pump" not in _active_scope and _has_hp_passage:
            if not ("battery" in _active_scope and _has_bat_substance):
                _untied = True
        elif "heat_pump" not in _active_scope and _has_hp_outdoor:
            if not ("pv" in _active_scope and re.search(r"\b(?:scaffold\w*|ger[uü]st|roof|dach|shad|structural|obstacle)\b", job_note, re.IGNORECASE)):
                _untied = True
        elif "battery" not in _active_scope and _has_bat_substance and not (
            "heat_pump" in _active_scope and (_has_hp_passage or _has_hp_outdoor or _has_hp_general)
        ) and not ("pv" in _active_scope and _has_pv_need):
            _untied = True
        elif _active_scope == {"pv"} and _has_cab_load and not _has_pv_need:
            _untied = True
        elif (
            _req_scope_set == {"heat_pump"}
            and not _note_asks_supply
            and out.get("category") in ("meter_cabinet", "hak")
            and _has_cab_load
            and not (_has_hp_passage or _has_hp_outdoor)
        ):
            _untied = True

        if not _untied:
            _tied_to_any_active = False
            if "wallbox" in _active_scope and _has_cab_load:
                _tied_to_any_active = True
            if "heat_pump" in _active_scope and (
                _has_hp_passage
                or _has_hp_outdoor
                or _has_hp_general
                or (_has_cab_load and (not _req_scope_set or len(_active_scope) >= 2 or _note_asks_supply))
            ):
                _tied_to_any_active = True
            if "battery" in _active_scope and bool(_JOB_NEED_BATTERY_RE.search(job_note)):
                _tied_to_any_active = True
            if "pv" in _active_scope and _has_pv_need:
                _tied_to_any_active = True
            if not _tied_to_any_active:
                _untied = True

        if _untied:
            job_note = None
            _downgrade_untied_review_to_ok()

    # Blocker 5 defense-in-depth: passage/doorway rule applies ONLY on passage photos,
    # never escalating a good non-passage photo (e.g. outdoor heat-pump wall) to specialist_review.
    if (
        out.get("category") in _NON_PASSAGE_CATEGORIES
        and out.get("status") == "specialist_review"
        and out.get("detail_visibility") == "visible"
        and not hazards
        and not q_issues
    ):
        _combined_route = " ".join(x for x in (job_note, str(out.get("silent_hint") or "")) if x)
        if (
            _combined_route
            and _PASSAGE_ONLY_NOTE_RE.search(_combined_route)
            and not _NON_PASSAGE_ISSUE_RE.search(_combined_route)
        ):
            out["status"] = "ok"
            job_note = None
            out["silent_hint"] = ""

    out["job_check_note"] = job_note

    out["quality_issues"] = q_issues
    out["hazards"] = hazards

    vis = str(out.get("detail_visibility") or "cannot_tell")
    q_set = {str(q).strip().lower() for q in q_issues}
    h_set = {str(h).strip().lower() for h in hazards}
    has_closed_cover = (
        "closed_cover" in q_set
        or "closed_nar_cover" in h_set
        or "closed_hak_cover" in h_set
    )

    def _clean_receipt_label(strip_open: bool = False) -> str:
        cat_now = str(out.get("category") or "photo")
        neutral_cat_fallback = {
            "indoor_hp_location": "utility room",
            "outdoor_hp_location": "outdoor wall",
            "scaffolding": "facade access",
        }.get(cat_now, cat_now.replace("_", " "))
        fallback = cat_now.replace("_", " ")
        raw = str(out.get("receipt_label") or fallback).replace("_", " ")
        raw = _scrub_coaching_phrases(raw, capitalize=False)
        raw = _scrub_years_and_age(raw)
        raw = _strip_excluded_scope_text(raw, excluded_scope, requested_scope=requested_scope)
        raw = re.sub(r"\s+", " ", raw).strip(" -:,;")
        if strip_open and re.search(r"\bopen\b", raw, re.IGNORECASE):
            raw = fallback if not re.search(r"\bopen\b", fallback, re.IGNORECASE) else "unit"
        excl_pats = _excluded_patterns_for(excluded_scope, requested_scope)
        if not raw or any(p.search(raw) for p in excl_pats.values()):
            raw = neutral_cat_fallback
        if (
            out.get("status") == "ok"
            and _active_scope is not None
            and "heat_pump" not in _active_scope
            and (_PASSAGE_ONLY_NOTE_RE.search(raw) or _JOB_NEED_HP_OUTDOOR_RE.search(raw))
        ):
            raw = neutral_cat_fallback
        if any(p.search(raw) for p in excl_pats.values()):
            raw = "site photo"
        return raw or fallback

    lbl = _clean_receipt_label(
        strip_open=has_closed_cover or out.get("status") in ("retake", "cannot_tell", "not_site_photo")
    )

    def _closed_cover_line() -> str:
        dark_extra = " and too dark" if ("dark" in q_set and out.get("status") == "specialist_review") else ""
        is_hak = out.get("category") == "hak" or "closed_hak_cover" in h_set
        tail = (
            "Never break a seal or unscrew a cover: if it's sealed or locked, the electrician will check it."
            if is_hak
            else (
                "If the door opens by hand, open it by hand and take the photo again. "
                "Never break a seal or unscrew a cover: if it's sealed or locked, the electrician will check it."
            )
        )
        if out.get("category") == "other" or lbl.lower() == "other":
            return f"Cover is closed{dark_extra}, so the inside isn't in the photo. {tail}"
        lbl_cap = lbl[:1].upper() + lbl[1:]
        return f"{lbl_cap}: cover is closed{dark_extra}, so the inside isn't in the photo. {tail}"

    def _flaw_reason_phrase() -> str:
        if has_closed_cover and out.get("status") == "specialist_review":
            return "cover is closed"
        if "dark" in q_set:
            return "too dark (turn on a light or flash)"
        if "blur" in q_set:
            return "too blurry (hold steady and refocus)"
        if "flash_glare" in q_set or "sun_glare" in q_set or "glare" in q_set:
            return "glare hides details (shoot from a slight angle)"
        if "too_zoomed_in" in q_set:
            return "too close (step back to include the full unit)"
        if "finger_obstruction" in q_set or "obstructed" in q_set:
            return "something is in front of the lens (finger or object): move it and retake"
        if has_closed_cover:
            return "cover is closed"
        if "unreadable_label" in q_set:
            return "label is unreadable (retake a sharp close-up)"
        return ""

    if is_non_hardware_spoof:
        out["receipt_text"] = "Retake needed: shows brochure/manual or screen, not installed hardware"
    elif is_service_paper:
        out["receipt_text"] = "Retake needed: shows service paper, not the heater nameplate"
    elif out.get("category") == "other" or out.get("status") in ("cannot_tell", "not_checked", "not_site_photo"):
        flaw = _flaw_reason_phrase() if out.get("status") != "not_checked" else ""
        if out.get("status") == "not_checked":
            out["receipt_text"] = "Not checked / can't tell: photo does not show a meter cabinet, roof, or heating system"
        elif has_closed_cover and flaw.startswith("cover is closed"):
            out["receipt_text"] = _closed_cover_line()
        elif flaw:
            if out.get("status") == "retake":
                if flaw.startswith("something is in front of the lens"):
                    out["receipt_text"] = "Something is in front of the lens (finger or object): move it and retake"
                else:
                    out["receipt_text"] = f"Retake needed: {flaw}"
            else:
                out["receipt_text"] = f"Can't tell: {flaw}"
        elif out.get("status") == "retake":
            out["receipt_text"] = "Can't tell: not a clear site photo (retake meter cabinet, roof, or heater)"
        else:
            out["receipt_text"] = "Not checked / can't tell: photo does not show a meter cabinet, roof, or heating system"
        sh_cur = str(out.get("silent_hint") or "").strip()
        if not sh_cur or (
            _promoted_cannot_tell_to_retake
            and flaw
            and re.match(r"^(?:can'?t\s+tell|cannot\s+tell|does\s+not\s+show|not\s+checked)", sh_cur, re.IGNORECASE)
        ):
            out["silent_hint"] = (
                out["receipt_text"]
                if flaw
                else "Can't tell: photo does not show a site target. Retake the meter cabinet, roof, or heater."
            )
    elif out.get("category") == "heating_nameplate":
        if out.get("status") == "ok":
            # Ruling R1 / M-0399: NEVER show manufacture year in user-facing receipt_text (model & manufacturer only).
            np_bits: List[str] = []
            brand_model = " ".join(x for x in (out.get("manufacturer"), out.get("heater_model")) if x).strip()
            brand_model = _RECEIPT_YEAR_RE.sub("", brand_model)
            brand_model = re.sub(r"\s+", " ", brand_model).strip()
            if brand_model:
                np_bits.append(brand_model)
            if out.get("serial_number"):
                sn_clean = _RECEIPT_YEAR_RE.sub("", str(out["serial_number"])).strip()
                if sn_clean:
                    np_bits.append(f"SN {sn_clean}")
            np_bits.append(vis.replace("_", " "))
            out["receipt_text"] = f"Checked: shows heating nameplate ({', '.join(np_bits)})"
        else:
            flaw = _flaw_reason_phrase()
            if has_closed_cover and flaw.startswith("cover is closed"):
                out["receipt_text"] = _closed_cover_line()
            elif flaw:
                out["receipt_text"] = f"Retake needed: heater nameplate - {flaw}"
            else:
                out["receipt_text"] = "Retake needed: heater nameplate unreadable"
            if not str(out.get("silent_hint") or "").strip():
                out["silent_hint"] = "Nameplate is not readable; retake a sharp close-up of the manufacturer plate (Typenschild)."
    else:
        if out.get("status") == "ok":
            out["receipt_text"] = f"Checked: shows {lbl} ({vis.replace('_', ' ')})"
        else:
            flaw = _flaw_reason_phrase()
            if has_closed_cover and flaw.startswith("cover is closed"):
                out["receipt_text"] = _closed_cover_line()
            elif flaw:
                prefix = "Retake needed" if out.get("status") == "retake" else "For the planner"
                if job_note and job_note.lower() not in flaw.lower():
                    out["receipt_text"] = f"{prefix}: {lbl} - {flaw}; {job_note}"
                else:
                    out["receipt_text"] = f"{prefix}: {lbl} - {flaw}"
            elif job_note:
                prefix = "Retake needed" if out.get("status") == "retake" else "For the planner"
                out["receipt_text"] = f"{prefix}: {lbl} - {job_note}"
            elif "asbestos_suspected" in h_set and out.get("status") == "specialist_review":
                out["receipt_text"] = f"For the planner: {lbl} - possible asbestos roof (specialist check required)"
            else:
                out["receipt_text"] = f"Checked: shows {lbl} ({out.get('status', 'check').replace('_', ' ')}, detail {vis.replace('_', ' ')})"
    out["receipt_text"] = _scrub_years_and_age(_scrub_coaching_phrases(str(out.get("receipt_text") or "")))
    if excluded_scope and not has_closed_cover:
        rcpt_cleaned = _strip_excluded_scope_text(
            out["receipt_text"], excluded_scope, requested_scope=requested_scope
        )
        if rcpt_cleaned:
            out["receipt_text"] = rcpt_cleaned
        else:
            lbl_cap_fb = lbl[:1].upper() + lbl[1:]
            out["receipt_text"] = f"Checked: shows {lbl} ({vis.replace('_', ' ')})" if out.get("status") == "ok" else f"For the planner: {lbl_cap_fb}"

    # Scrub silent_hint across ALL statuses for coaching (EN/DE), years/age (R1), and excluded equipment (Blocker 2 & 4).
    lbl_cap = lbl[:1].upper() + lbl[1:]
    sh_raw = str(out.get("silent_hint") or "").strip()
    if sh_raw:
        if has_closed_cover and _hint_has_unsafe_cover_instruction(sh_raw, is_hak=_is_hak_hint, check_bare_door=_check_bare_door):
            sh_raw = _closed_cover_line()
        sh = _scrub_years_and_age(_scrub_coaching_phrases(sh_raw))
        if excluded_scope and not has_closed_cover:
            sh = _strip_excluded_scope_text(sh, excluded_scope, requested_scope=requested_scope)
        sh = re.sub(r"\s+", " ", sh).strip(" ;,")
    else:
        sh = ""

    # Never allow a stray "For this job the planner still needs:" line on ok or when job_note was cleared.
    if sh and (out.get("status") == "ok" or not job_note) and "for this job the planner still needs:" in sh.lower():
        sh = _cleanup_text_punctuation(_JOB_LINE_PREFIX_RE.sub("", sh))

    # On accepted (ok) non-heat-pump photos, do not leak heat-pump-only obstacle terms (stairs/doorway/R290) into silent_hint.
    if (
        sh
        and out.get("status") == "ok"
        and _active_scope is not None
        and "heat_pump" not in _active_scope
        and (_PASSAGE_ONLY_NOTE_RE.search(sh) or _JOB_NEED_HP_OUTDOOR_RE.search(sh))
    ):
        sh = ""

    # Blocker 1: on a job catch, write the job need into silent_hint in plain words so the iOS review card shows it.
    if job_note and out.get("status") in ("specialist_review", "retake", "cannot_tell") and not has_closed_cover:
        job_need_line = f"For this job the planner still needs: {job_note}."
        flaw_now = _flaw_reason_phrase()
        major_hz = bool(h_set & {"wooden_meter_board", "porcelain_screw_fuses", "exposed_live_hak", "asbestos_suspected"})
        if "for this job the planner still needs:" in sh.lower():
            pass
        elif out.get("status") == "specialist_review" and not flaw_now and not major_hz:
            sh = job_need_line
        elif sh:
            sh = f"{sh.rstrip('. ')}. {job_need_line}"
        else:
            sh = job_need_line

    if not sh:
        if out.get("status") == "ok":
            sh = f"{lbl_cap} clearly visible."
        elif out.get("status") == "specialist_review" and not has_closed_cover:
            sh = f"{lbl_cap} saved for planner review."

    if sh:
        out["silent_hint"] = re.sub(r"\s+", " ", sh).strip(" ;,")
    out.update(score_photo_verdict(out))
    return out


def fast_nudge_photo_gemini(
    photo_path: Path,
    transcript_context: Optional[str] = None,
    *,
    client_quality: Optional[Dict[str, Any]] = None,
    job_context: Optional[Any] = None,
    pixel_qa: Optional[Dict[str, Any]] = None,
    resized_jpeg_bytes: Optional[bytes] = None,
) -> Dict[str, Any]:
    """Fast (~4s) live Field Mode on-site photo check using 768px JPEG + LOW thinking + JSON MIME.
    Council #21 / Astra Q2 Hard Modality Firewall: perception is ALWAYS 100% BLIND to speech/transcript
    (transcript_context parameter is accepted for signature compatibility ONLY and NEVER injected into pixel prompts;
    cross-modal conflict detection runs deterministically after blind extraction).
    When `job_context` (the visit's planned installation scope from `client_context_md` / `building_context`) is supplied,
    evaluates the photo against that visit's job in the SAME single model call.
    NEVER silently drops thinking_level to HIGH; on timeout/error returns status='not_checked'."""
    t0 = time.monotonic()
    _ = transcript_context  # Explicitly ignored: blind-to-speech perception invariant (S2VA arXiv:2609.00067)
    record_spans = _timing_spans_enabled()
    spans: Dict[str, Any] = {}
    job_summary = extract_job_context_for_vision(job_context)
    try:
        from google import genai  # type: ignore

        t_cli0 = time.monotonic()
        client, _beta, auth_mode = make_gemini_clients()
        t_res0 = time.monotonic()
        max_dim = int(os.environ.get("SITEGATE_FAST_NUDGE_MAX_DIM", "768"))
        jpeg_q = int(os.environ.get("SITEGATE_FAST_NUDGE_JPEG_QUALITY", "82"))
        raw_bytes = (
            resized_jpeg_bytes
            if resized_jpeg_bytes is not None
            else load_resized_jpeg_bytes(photo_path, max_dim=max_dim, quality=jpeg_q)
        )
        t_res1 = time.monotonic()
        if record_spans:
            spans["client_init_ms"] = round((t_res0 - t_cli0) * 1000.0, 2)
            spans["resize_primary_ms"] = round((t_res1 - t_res0) * 1000.0, 2)
            spans["primary_jpeg_bytes"] = len(raw_bytes)
        job_field_schema = (
            '"job_check_note":"<null unless this photo lacks something THIS job needs (null on ok and on safety-hazard-only photos); if lacking, <=18 words naming ONLY the missing need for THIS job, no advice, no questions, no ?>",'
            if job_summary is not None
            else ""
        )
        prompt = (
            "Quick German PV/heat-pump site-visit photo check. Return ONLY compact JSON:\n"
            '{"status":"ok"|"retake"|"specialist_review"|"cannot_tell",'
            '"category":"meter_cabinet"|"meter_180"|"hak"|"roof"|"roof_tile"|"scaffolding"|"solar_thermal"|"heating"|"heating_nameplate"|"indoor_hp_location"|"outdoor_hp_location"|"wall_penetration_inside"|"wall_penetration_outside"|"other",'
            '"capture_medium":"installed_physical_hardware"|"printed_manual_or_brochure"|"customer_invoice_or_protocol"|"digital_screen_recapture"|"cannot_tell",'
            '"component_scope":"whole_asset"|"boiler_body"|"burner_unit"|"hot_water_tank"|"sub_distribution_panel",'
            '"detail_visibility":"visible"|"not_visible"|"cannot_tell",'
            '"receipt_label":"<short neutral label e.g. meter cabinet, meter 1.8.0 reading, roof tile, tiled roof, boiler, heating pipes, heating nameplate>",'
            '"silent_hint":"<max 20 words private text for salesperson, NEVER advise breaking a seal, unscrewing a cover, opening anything sealed or locked, removing heater casing, coaching questions, or including any year/Baujahr/heater age>",'
            f"{job_field_schema}"
            '"replacement_likely":"yes"|"no"|"cannot_tell"|"not_applicable",'
            '"tile_type":"Beaver tail"|"Flat tile"|"Pantile"|"Frankfurt pan tile"|"Other"|null,'
            '"nameplate_document_type":"manufacturer_nameplate"|"service_paper_or_sticker"|"other"|null,'
            '"manufacture_year":2015|null,'
            '"manufacturer":"<brand or null>",'
            '"heater_model":"<heater model or null>",'
            '"serial_number":"<serial number if printed or null>",'
            '"heater_fuel":"gas"|"oil"|"heat_pump"|"wood_pellets"|"district"|"electric"|null,'
            '"bounding_boxes":[{"label":"<specific object name>","box_2d":[0,0,1000,1000],"severity":"high"|"medium"|"info"}],'
            '"hazards":["asbestos_suspected"|"wooden_meter_board"|"porcelain_screw_fuses"|"closed_nar_cover"|"closed_hak_cover"|"exposed_live_hak"],'
            '"quality_issues":["blur"|"flash_glare"|"dark"|"too_zoomed_in"|"closed_cover"|"finger_obstruction"|"service_paper_not_nameplate"|"brochure_or_screen_not_hardware"|"unreadable_label"]}\n'
            "Rules:\n"
            "- Describe ONLY what is physically visible in the pixels.\n"
            "- bounding_boxes: draw tight 2D boxes ONLY around the 1 to 3 specific physical objects your finding or hint is about "
            "(e.g., electricity meter, porcelain fuse block, circuit breakers, closed lower NAR cover, wooden meter board, "
            "nameplate/rating label, service tag paper, tiled roof slope, cracked tiles, chimney, solar thermal array, boiler, oil tanks, "
            "hot water tank, heating pipes, heating manifold, heat meter, or finger/clutter obstruction). Do NOT draw one huge box around the whole cabinet or room when pointing at a specific part.\n"
            "- Image coordinate convention: box_2d MUST be [ymin, xmin, ymax, xmax] integers on a 0..1000 scale relative to the full image "
            "(0,0 is top-left; 1000,1000 is bottom-right; ymin < ymax and xmin < xmax).\n"
            "- Emit at most 3 bounding_boxes; emit [] when unsure of exact object bounds or when the photo is too blurry/obstructed to localize reliably.\n"
            "- METER 1.8.0 CLOSE-UP: Use category='meter_180' for a close-up of the electricity meter register/display/number (1.8.0 reading). "
            "When the meter number and display are legible, return status='ok', detail_visibility='visible', replacement_likely='cannot_tell' (do NOT ask to step back); "
            "return status='retake' only if blur, glare, darkness, or obstruction makes the register unreadable.\n"
            "- CAPTURE MEDIUM GATE: If the photo shows a printed brochure, sales flyer, paper manual, or another phone/laptop screen instead of physically installed site hardware, set capture_medium='printed_manual_or_brochure' or 'digital_screen_recapture', status='retake', manufacture_year=null, heater_model=null, hazards=[], and include 'brochure_or_screen_not_hardware' in quality_issues.\n"
            "- For non-cabinet categories (roof, roof_tile, scaffolding, solar_thermal, heating, heating_nameplate, indoor_hp_location, outdoor_hp_location, wall_penetration_inside, wall_penetration_outside), set replacement_likely='not_applicable'. For meter_180, always set replacement_likely='cannot_tell'.\n"
            "- If a clear photo does NOT show a PV/heat-pump site target (e.g. cup, desk, person, blank surface, random object), "
            "set category='other', status='cannot_tell', detail_visibility='cannot_tell', replacement_likely='cannot_tell', "
            "bounding_boxes=[], hazards=[], manufacture_year=null, and NEVER set status='ok'. "
            "If the photo is too degraded to judge, return status='retake', detail_visibility='not_visible', replacement_likely='cannot_tell', even when category='other'. "
            "When flash_glare or too_zoomed_in hides details on a heating, meter, or roof object (such as a thermostat, heating controller, meter display, or nameplate), "
            "prefer status='retake' with 'flash_glare' or 'too_zoomed_in' in quality_issues rather than 'cannot_tell'.\n"
            "- Use category='heating_nameplate' for a close-up aimed at a heater rating plate (Typenschild) OR a hanging "
            "maintenance/service slip, chimney-sweep card (Wartungskarte/Schornsteinfeger-Protokoll), or inspection sticker near a heater; "
            "use category='heating' for wide boiler-room, boiler, tank, water heater, or residential heating pipework views (copper or insulated supply/return pipes, "
            "heating manifold, circulation pump, or heat meter on pipes; draw a tight 'heating pipes' box when pipes are a main subject; "
            "reserve wall_penetration_inside for a planned core-drill mark/hole).\n"
            "- SHARP PAPER VS NAMEPLATE: If the photo shows a hanging service slip, chimney-sweep card, inspection sticker, invoice, or manual "
            "instead of the permanent manufacturer rating plate (Typenschild), set category='heating_nameplate', "
            "nameplate_document_type='service_paper_or_sticker', status='retake', detail_visibility='not_visible', "
            "manufacture_year=null, manufacturer=null, heater_model=null, include 'service_paper_not_nameplate' in quality_issues, "
            "and write a short private silent_hint asking to photograph the permanent metal rating plate (Typenschild) on the heating unit (NEVER mention Baujahr, year, or heater age in silent_hint or receipt_label). "
            "NEVER copy a service or inspection date into manufacture_year.\n"
            "- READABLE NAMEPLATE: If a permanent manufacturer rating plate (Typenschild) is clearly legible on installed hardware, set category='heating_nameplate', "
            "capture_medium='installed_physical_hardware', nameplate_document_type='manufacturer_nameplate', status='ok', detail_visibility='visible', and read exact visible "
            "manufacture_year (4-digit int ONLY if clearly legible, else null - NEVER guess), manufacturer, heater_model, and heater_fuel (if printed). "
            "NEVER put manufacture_year, Baujahr, or any year or age into silent_hint, receipt_label, or job_check_note. "
            "If the plate is on a separate burner unit rather than the boiler body, set component_scope='burner_unit'. "
            "If the plate is blurry, glared, dark, or unreadable, set status='retake', detail_visibility='not_visible', manufacture_year=null, "
            "and include 'unreadable_label' in quality_issues.\n"
            "- CROPPED / DARK / BLURRY / OBSTRUCTED CABINET (fixable camera/framing issue): For category='meter_cabinet' (excluding legible meter_180 register close-ups), "
            "if a meter cabinet photo is cropped, too zoomed in (only meter numbers or lower half cut off), dark, blurry, glared, or blocked by a finger, "
            "set status='retake', detail_visibility='not_visible', replacement_likely='cannot_tell', include the exact "
            "camera issue in quality_issues (e.g. 'too_zoomed_in', 'dark', 'blur', 'finger_obstruction'), and write a short "
            "private silent_hint telling the salesperson how to retake (e.g. 'Step back so the whole meter cabinet is visible').\n"
            "- CLOSED COVER (never demand retake on sealed or locked covers): ONLY when a sharp photo physically shows a closed cabinet door/lower NAR cover "
            "or closed HAK cover, set status='specialist_review', detail_visibility='not_visible', replacement_likely='cannot_tell', "
            "and include 'closed_nar_cover' or 'closed_hak_cover' in hazards and 'closed_cover' in quality_issues.\n"
            "- ASBESTOS / CORRUGATED FIBRE CEMENT (TRGS 519): Whenever a photo shows corrugated grey fibre-cement roofing sheets "
            "(Eternit / Wellasbest) on any house, garage, shed, carport, or annex roof, ALWAYS include 'asbestos_suspected' in hazards "
            "and set tile_type='Other' regardless of distance or building type.\n"
            "- NEVER tell a salesperson to break a seal, unscrew a cover, open anything sealed or locked, or remove a heater casing "
            "(only an unsealed cabinet door that opens by hand may be opened by hand; sealed or locked covers go to the electrician)."
        )
        job_prompt_block = _build_job_context_prompt_block(job_summary) if job_summary is not None else ""
        so_job_block = _build_second_opinion_job_line(job_summary) if job_summary is not None else ""
        if job_summary is None and _blind_thinking_cue_enabled():
            blind_cue_block = _BLIND_THINKING_CUE_LINE
            so_blind_cue_block = _BLIND_SO_THINKING_CUE
        else:
            blind_cue_block = ""
            so_blind_cue_block = ""
        prompt = prompt + job_prompt_block + blind_cue_block
        max_out_toks = int(os.environ.get("SITEGATE_FAST_NUDGE_MAX_TOKENS", "2048"))
        cfg = genai.types.GenerateContentConfig(
            thinking_config=genai.types.ThinkingConfig(thinking_level="LOW"),
            response_mime_type="application/json",
            temperature=0,
            max_output_tokens=max_out_toks,
        )
        # Live HTTPS Stranger Test catch: enforce a strict server-side timeout cap (default 14.0s) so an
        # intermittent Vertex AI tail spike fails fast into honest status='not_checked' instead of hanging the phone!
        timeout_sec = float(os.environ.get("SITEGATE_FAST_NUDGE_TIMEOUT_SEC", "14.0"))
        # Ship set (agent E): keep parallel second opinion ON by default ("1"); set "0" to disable.
        enable_second_op = os.environ.get("SITEGATE_ENABLE_SECOND_OPINION", "1") != "0"
        box: Dict[str, Any] = {}
        second_box: Dict[str, Any] = {}

        # Opt-in straggler hedge: OFF by default ("0") unless explicitly switched on (> 0).
        hedge_after = float(os.environ.get("SITEGATE_FAST_NUDGE_HEDGE_SEC", "0"))
        cond = threading.Condition()
        failed_attempts = [0]

        def _invoke_fast() -> None:
            tf0 = time.monotonic()
            try:
                r_local = client.models.generate_content(
                    model=VISION_MODEL,
                    contents=[genai.types.Part.from_bytes(data=raw_bytes, mime_type="image/jpeg"), prompt],
                    config=cfg,
                )
                txt_local = getattr(r_local, "text", None) or ""
                if not txt_local.strip():
                    raise ValueError("Empty response from fast_nudge")
                parsed_local = _extract_json_block(txt_local)
                if not parsed_local:
                    raise ValueError("Empty JSON from fast_nudge")
                with cond:
                    if "resp" not in box:
                        box["resp"] = r_local
                        box["raw_text"] = txt_local
                        box["parsed"] = parsed_local
                        box["elapsed_ms"] = round((time.monotonic() - tf0) * 1000.0, 2)
                    cond.notify_all()
            except Exception as inner_exc:
                with cond:
                    failed_attempts[0] += 1
                    box["err"] = inner_exc
                    box.setdefault("elapsed_ms", round((time.monotonic() - tf0) * 1000.0, 2))
                    cond.notify_all()

        def _invoke_second_opinion() -> None:
            ts_all0 = time.monotonic()
            try:
                ts_r0 = time.monotonic()
                raw_512 = load_resized_jpeg_bytes(photo_path, max_dim=512)
                ts_r1 = time.monotonic()
                second_box["resize_ms"] = round((ts_r1 - ts_r0) * 1000.0, 2)
                second_box["jpeg_bytes"] = len(raw_512)
                so_prompt = (
                    "Independent photo audit for German PV/heat-pump site visit. Return ONLY compact JSON:\n"
                    '{"category":"meter_cabinet"|"meter_180"|"hak"|"roof"|"roof_tile"|"scaffolding"|"solar_thermal"|"heating"|"heating_nameplate"|"indoor_hp_location"|"outdoor_hp_location"|"wall_penetration_inside"|"wall_penetration_outside"|"other",'
                    '"usable":"yes"|"retake"|"cannot_tell",'
                    '"orientation":"upright"|"rotated_sideways",'
                    '"framing_issue":"none"|"cropped"|"pillarbox_or_bars"|"obstructed"|"blur_or_dark"}\n'
                    "Rules: roof_tile = close-up of roof tiles or corrugated sheets; roof = wide exterior roof view; "
                    "usable='yes' for any clear site photo (whether accepted or sent to planner for the planned job); "
                    "usable='retake' only for camera/framing flaws; usable='cannot_tell' only for off-topic or unreadable photos. "
                    "Check whether vertical walls/sky/text run sideways (rotated_sideways), whether blurred side pillarbox bars "
                    "or foreground obstructions/blur/darkness degrade usability."
                    + so_job_block
                    + so_blind_cue_block
                )
                ts_m0 = time.monotonic()
                so_resp = client.models.generate_content(
                    model=VISION_MODEL,
                    contents=[genai.types.Part.from_bytes(data=raw_512, mime_type="image/jpeg"), so_prompt],
                    config=cfg,
                )
                second_box["model_ms"] = round((time.monotonic() - ts_m0) * 1000.0, 2)
                if record_spans:
                    second_box["usage"] = _extract_usage_tokens(so_resp)
                second_box["parsed"] = _extract_json_block(so_resp.text or "")
            except Exception as so_exc:
                second_box["err"] = f"{type(so_exc).__name__}: {str(so_exc)[:80]}"
            finally:
                second_box["total_ms"] = round((time.monotonic() - ts_all0) * 1000.0, 2)

        t_call0 = time.monotonic()
        worker = threading.Thread(target=_invoke_fast, daemon=True)
        worker.start()
        so_worker: Optional[threading.Thread] = None
        if enable_second_op:
            so_worker = threading.Thread(target=_invoke_second_opinion, daemon=True)
            so_worker.start()

        allow_hedge = hedge_after > 0.0 and hedge_after < timeout_sec
        first_wait = min(timeout_sec, hedge_after) if allow_hedge else timeout_sec
        hedged_fired = False
        with cond:
            deadline1 = t_call0 + first_wait
            while "resp" not in box and failed_attempts[0] < 1:
                rem1 = deadline1 - time.monotonic()
                if rem1 <= 0.0:
                    break
                cond.wait(timeout=rem1)
            if "resp" not in box and allow_hedge and (timeout_sec - (time.monotonic() - t_call0)) > 0.3:
                hedged_fired = True
                worker2 = threading.Thread(target=_invoke_fast, daemon=True)
                worker2.start()
                deadline2 = t_call0 + timeout_sec
                while "resp" not in box and failed_attempts[0] < 2:
                    rem2 = deadline2 - time.monotonic()
                    if rem2 <= 0.0:
                        break
                    cond.wait(timeout=rem2)
        if "resp" not in box:
            if "err" in box:
                raise box["err"]
            raise TimeoutError(f"fast_nudge exceeded {timeout_sec:.1f}s server timeout")
        resp = box["resp"]
        t_parse0 = time.monotonic()
        raw_resp_text = box.get("raw_text") or (resp.text or "")
        parsed = box.get("parsed") or _extract_json_block(raw_resp_text)
        if not parsed:
            raise ValueError("Empty JSON from fast_nudge")
        t_parse1 = time.monotonic()
        if record_spans:
            spans["hedged_retry_fired"] = hedged_fired

        second_opinion: Optional[Dict[str, Any]] = None
        so_wait_actual_ms = 0.0
        if so_worker is not None:
            # Never blow the 8s latency budget waiting for the parallel second opinion.
            elapsed_now = time.monotonic() - t0
            so_wait = max(0.0, min(0.8, 6.8 - elapsed_now))
            t_sow0 = time.monotonic()
            if so_worker.is_alive() and so_wait > 0.0:
                so_worker.join(timeout=so_wait)
            so_wait_actual_ms = round((time.monotonic() - t_sow0) * 1000.0, 2)
            if isinstance(second_box.get("parsed"), dict):
                second_opinion = second_box["parsed"]
            elif "err" in second_box:
                second_opinion = {"error": second_box["err"]}
            else:
                second_opinion = {"error": "second_opinion_timeout"}

        t_norm0 = time.monotonic()
        parsed = _normalize_fast_nudge_payload(
            parsed,
            excluded_scope=(list(job_summary["excluded"]) if job_summary is not None else None),
            requested_scope=(list(job_summary["requested"]) if job_summary is not None else None),
            job_intent_text=(str(job_summary.get("intent_text") or "") if job_summary is not None else None),
        )
        t_pqa0 = time.monotonic()
        eff_pixel_qa = pixel_qa if pixel_qa is not None else measure_photo_pixel_quality(photo_path)
        t_score0 = time.monotonic()
        cand0 = resp.candidates[0] if getattr(resp, "candidates", None) else None
        avg_lp = getattr(cand0, "avg_logprobs", None) if cand0 is not None else None
        parsed.update(
            score_photo_verdict(
                parsed,
                client_quality=client_quality,
                pixel_qa=eff_pixel_qa,
                second_opinion=second_opinion,
                avg_logprob=avg_lp,
            )
        )
        t_done = time.monotonic()
        parsed["used_transcript_context"] = False
        parsed["blind_perception"] = True
        parsed["visit_context_used"] = bool(job_summary is not None)
        parsed["visit_scope"] = (
            {"requested": list(job_summary["requested"]), "excluded": list(job_summary["excluded"])}
            if job_summary is not None
            else None
        )
        parsed["latency_sec"] = round(t_done - t0, 2)
        parsed["auth_mode"] = auth_mode
        parsed["model"] = VISION_MODEL
        if record_spans:
            spans["model_primary_ms"] = round((t_parse0 - t_call0) * 1000.0, 2)
            spans["winning_attempt_ms"] = box.get("elapsed_ms")
            spans["primary_output_chars"] = len(raw_resp_text)
            spans["primary_usage"] = _extract_usage_tokens(resp)
            spans["second_opinion_enabled"] = bool(enable_second_op)
            spans["second_opinion_wait_ms"] = so_wait_actual_ms
            spans["second_opinion_resize_ms"] = second_box.get("resize_ms")
            spans["second_opinion_model_ms"] = second_box.get("model_ms")
            spans["second_opinion_total_ms"] = second_box.get("total_ms")
            spans["second_opinion_timed_out"] = bool(isinstance(second_opinion, dict) and second_opinion.get("error") == "second_opinion_timeout")
            spans["second_opinion_usage"] = second_box.get("usage")
            spans["post_parse_ms"] = round((t_parse1 - t_parse0) * 1000.0, 2)
            spans["post_normalize_ms"] = round((t_pqa0 - t_norm0) * 1000.0, 2)
            spans["post_pixel_qa_ms"] = round((t_score0 - t_pqa0) * 1000.0, 2)
            spans["post_score_ms"] = round((t_done - t_score0) * 1000.0, 2)
            spans["fast_nudge_total_ms"] = round((t_done - t0) * 1000.0, 2)
            parsed["timing_spans"] = spans
        return parsed
    except Exception as exc:
        err_out = {
            "status": "not_checked",
            "category": "other",
            "capture_medium": "cannot_tell",
            "component_scope": "whole_asset",
            "detail_visibility": "cannot_tell",
            "receipt_text": "Saved (not checked yet; check unavailable right now)",
            "silent_hint": "Photo saved, check unavailable right now (queued for office/recheck).",
            "replacement_likely": "cannot_tell",
            "nameplate_document_type": None,
            "manufacture_year": None,
            "manufacturer": None,
            "heater_model": None,
            "heater_fuel": None,
            "hazards": [],
            "quality_issues": ["model_timeout_or_error"],
            "used_transcript_context": False,
            "blind_perception": True,
            "error": f"{type(exc).__name__}: {str(exc)[:140]}",
            "latency_sec": round(time.monotonic() - t0, 2),
            "model": VISION_MODEL,
        }
        err_out.update(score_photo_verdict(err_out, client_quality=client_quality))
        return err_out


def fast_nudge_to_photo_triage(
    photo_file: str,
    nudge: Dict[str, Any],
    schema: ReonicChecklistSchema,
) -> PhotoTriage:
    """Convert a unified fast per-photo check result into a canonical PhotoTriage record
    so deterministic resolve_visit() updates the VisitSession immediately in code (zero extra LLM calls!)."""
    cat_map = {
        "meter_cabinet": "meter_cabinet",
        "meter_180": "meter_180",
        "hak": "hak_connection_box",
        "roof": "roof_surface",
        "roof_tile": "roof_tile",
        "scaffolding": "scaffolding",
        "solar_thermal": "solar_thermal",
        "heating": "heating_system",
        "heating_nameplate": "heating_nameplate",
        "indoor_hp_location": "indoor_hp_location",
        "outdoor_hp_location": "outdoor_hp_location",
        "wall_penetration_inside": "wall_penetration_inside",
        "wall_penetration_outside": "wall_penetration_outside",
        "other": "other",
    }
    raw_cat = str(nudge.get("category") or "other").strip().lower()
    raw_cat = _HEATING_PIPE_CATEGORY_ALIASES.get(raw_cat, raw_cat)
    cat = cat_map.get(raw_cat, "other")
    status = str(nudge.get("status") or "not_checked")
    detail_vis = str(nudge.get("detail_visibility") or "cannot_tell")
    hazards = list(nudge.get("hazards") or [])
    q_issues = list(nudge.get("quality_issues") or [])
    np_doc_type = _clean_optional_str(nudge.get("nameplate_document_type"))
    if np_doc_type is not None:
        np_doc_type = np_doc_type.lower()
    raw_medium = _clean_optional_str(nudge.get("capture_medium"))
    capture_medium = (
        raw_medium.lower()
        if (
            raw_medium
            and raw_medium.lower()
            in {
                "installed_physical_hardware",
                "printed_manual_or_brochure",
                "customer_invoice_or_protocol",
                "digital_screen_recapture",
                "cannot_tell",
            }
        )
        else "installed_physical_hardware"
    )
    if "brochure_or_screen_not_hardware" in q_issues and capture_medium == "installed_physical_hardware":
        capture_medium = "printed_manual_or_brochure"
    is_non_hardware_spoof = capture_medium in ("printed_manual_or_brochure", "digital_screen_recapture")
    raw_comp_scope = _clean_optional_str(nudge.get("component_scope"))
    comp_scope = (
        raw_comp_scope.lower()
        if (raw_comp_scope and raw_comp_scope.lower() in {"whole_asset", "boiler_body", "burner_unit", "hot_water_tank", "sub_distribution_panel"})
        else "whole_asset"
    )

    is_service_paper = (
        np_doc_type == "service_paper_or_sticker"
        or "service_paper_not_nameplate" in q_issues
    )
    if is_non_hardware_spoof:
        status = "retake"
        detail_vis = "not_visible"
        hazards = []
        if "brochure_or_screen_not_hardware" not in q_issues:
            q_issues.append("brochure_or_screen_not_hardware")
    elif is_service_paper:
        cat = "heating_nameplate"
        status = "retake"
        detail_vis = "not_visible"
        hazards = []
        if "service_paper_not_nameplate" not in q_issues:
            q_issues.append("service_paper_not_nameplate")

    _cam_fix = {"too_zoomed_in", "dark", "blur", "finger_obstruction", "flash_glare"}
    _real_spec = {"closed_nar_cover", "closed_hak_cover", "wooden_meter_board", "porcelain_screw_fuses", "exposed_live_hak"}
    has_capture_fixable = bool(_cam_fix.intersection(str(q).strip().lower() for q in q_issues))
    has_closed_cover = (
        "closed_cover" in q_issues
        or "closed_nar_cover" in hazards
        or "closed_hak_cover" in hazards
    )
    # M-0267 #1 + Sol #5 + Truthful Hints Rule 3 + Astra M-0314 + Agent H M-0311 #5:
    # NEVER mark off-topic ('other') or unreadable ('cannot_tell') as quality='good',
    # and NEVER fabricate closed_nar_cover when the defect is capture-fixable (dark/cropped/blur/glare)!
    if cat == "other":
        hazards = []
        if status == "retake" or (status == "cannot_tell" and has_capture_fixable and not has_closed_cover):
            status = "retake"
            detail_vis = "not_visible"
            quality = "retake_required"
        else:
            quality = "not_checked"
            status = "cannot_tell" if status != "not_checked" else "not_checked"
        if "off_topic_cannot_tell" not in q_issues and "offline_not_checked" not in q_issues and "model_timeout_or_error" not in q_issues:
            q_issues.append("off_topic_cannot_tell")
    elif status == "cannot_tell" and has_capture_fixable and not has_closed_cover:
        status = "retake"
        detail_vis = "not_visible"
        quality = "retake_required"
    elif status in ("not_checked", "cannot_tell", "not_site_photo"):
        quality = "not_checked"
    elif status == "retake":
        quality = "retake_required"
    elif status == "specialist_review":
        if has_capture_fixable and not has_closed_cover and not (set(hazards) & _real_spec):
            quality = "retake_required"
            status = "retake"
        else:
            quality = "minor_issue"
    elif detail_vis in ("cannot_tell", "not_visible"):
        if (has_closed_cover or (cat in ("meter_cabinet", "hak_connection_box") and not has_capture_fixable)) and not (has_capture_fixable and not has_closed_cover):
            quality = "minor_issue"
            status = "specialist_review"
        else:
            quality = "retake_required"
            status = "retake"
            if "unreadable_label" not in q_issues and not has_capture_fixable:
                q_issues.append("unreadable_label")
    else:
        quality = "good"
    # Astra M-0314 + Agent H M-0311: NEVER invent 'closed_nar_cover' on generic specialist_review!
    # Only attach closed_nar_cover if the model explicitly reported closed_cover or closed_nar_cover.
    if status == "specialist_review" and cat == "meter_cabinet" and "closed_cover" in q_issues and "closed_nar_cover" not in hazards:
        hazards.append("closed_nar_cover")
    slot_cand = _CATEGORY_TO_CANONICAL_SLOT_KEY.get(cat, "none")
    if cat == "other" or is_service_paper or is_non_hardware_spoof:
        slot_id = "none"
    elif slot_cand in schema.image_slots_by_part_id:
        slot_id = slot_cand
    else:
        # Fallback by slot title keywords so fast uploads generalize cleanly to ANY custom Reonic template (e.g. 22-item conditional)!
        cat_kw = {
            "meter_cabinet": ("meter cabinet", "zähler"),
            "meter_180": ("1.8.0", "meter number", "zählerstand"),
            "hak_connection_box": ("connection box", "hak"),
            "roof_surface": ("roof surface", "roof"),
            "roof_tile": ("roof tile", "tile"),
            "heating_nameplate": ("nameplate", "typenschild", "rating plate"),
            "heating_system": ("heating", "boiler", "heating pipe", "pipework", "manifold"),
        }.get(cat, ())
        slot_id = "none"
        for sl in schema.image_slots_in_order:
            t_low = f"{sl.part_title} {sl.item_title}".lower()
            if cat_kw and any(k in t_low for k in cat_kw):
                slot_id = sl.part_id
                break
    ci = coerce_cabinet_inspection(
        {
            "shows": "house_connection_box" if cat == "hak_connection_box" else ("meter_cabinet" if cat == "meter_cabinet" else "other"),
            "replacement_likely_for_pv_or_heat_pump": (
                "cannot_tell"
                if (cat in ("other", "meter_180") or status in ("retake", "cannot_tell") or quality == "retake_required")
                else str(nudge.get("replacement_likely") or "cannot_tell")
            ),
            "photo_usable": "retake" if quality == "retake_required" else ("good" if quality == "good" else "usable_minor_issue"),
        },
        hazards,
        quality,
        q_issues,
    )
    retake_msg = None
    if quality == "retake_required":
        if is_service_paper:
            retake_msg = nudge.get("silent_hint") or (
                "That is a service slip, not the nameplate. Photograph the permanent metal plate (Typenschild) on the heating unit."
            )
        else:
            q_low_retake = {str(q).strip().lower() for q in q_issues}
            if nudge.get("silent_hint") or nudge.get("receipt_text"):
                retake_msg = nudge.get("silent_hint") or nudge.get("receipt_text")
            elif "finger_obstruction" in q_low_retake or "obstructed" in q_low_retake:
                retake_msg = "Something is in front of the lens (finger or object): move it and retake"
            elif "dark" in q_low_retake:
                retake_msg = "Retake needed: too dark (turn on a light or flash)"
            elif "blur" in q_low_retake:
                retake_msg = "Retake needed: too blurry (hold steady and refocus)"
            elif "flash_glare" in q_low_retake or "sun_glare" in q_low_retake:
                retake_msg = "Retake needed: glare hides details (shoot from a slight angle)"
            elif "too_zoomed_in" in q_low_retake:
                retake_msg = "Retake needed: too close (step back to include the full unit)"
            else:
                retake_msg = (
                    "Can't tell: photo does not show a site target. Retake meter cabinet, roof, or heating system."
                    if cat == "other"
                    else f"Retake {cat.replace('_', ' ')} photo so the required detail is clearly readable."
                )
    v_facts: Dict[str, Any] = {"detail_visibility": detail_vis}
    if nudge.get("job_check_note"):
        v_facts["job_check_note"] = str(nudge["job_check_note"])
    if cat == "other":
        v_facts["off_topic"] = True
    tile_t = nudge.get("tile_type")
    if cat != "other" and tile_t in ("Beaver tail", "Flat tile", "Pantile", "Frankfurt pan tile", "Other") and quality != "retake_required":
        v_facts["tile_type"] = tile_t
    if cat in ("heating_nameplate", "heating_system"):
        if np_doc_type in ("manufacturer_nameplate", "service_paper_or_sticker", "other"):
            v_facts["nameplate_document_type"] = np_doc_type
        if is_non_hardware_spoof or is_service_paper or quality == "retake_required" or detail_vis != "visible" or "unreadable_label" in q_issues:
            v_facts["nameplate_readable"] = "no"
        else:
            if cat == "heating_nameplate":
                v_facts["nameplate_readable"] = "yes"
            np_year = _parse_valid_manufacture_year(nudge.get("manufacture_year"))
            if np_year is not None:
                # Promotion Contract: a burner-unit nameplate NEVER promotes as whole-boiler manufacture year!
                if comp_scope == "burner_unit":
                    v_facts["burner_manufacture_year"] = np_year
                else:
                    v_facts["manufacture_year"] = np_year
            mfr = _clean_optional_str(nudge.get("manufacturer"))
            if mfr:
                v_facts["manufacturer"] = mfr
            mdl = _clean_optional_str(nudge.get("heater_model"))
            if not mdl:
                cand_mdl = _clean_optional_str(nudge.get("model"))
                if cand_mdl and not cand_mdl.lower().startswith("gemini-"):
                    mdl = cand_mdl
            if mdl:
                v_facts["model"] = mdl
            fuel = _norm_optional_fuel(nudge.get("heater_fuel"))
            if fuel:
                v_facts["heater_fuel"] = fuel
    raw_boxes = [] if (cat == "other" or is_non_hardware_spoof) else (nudge.get("bounding_boxes") or [])
    valid_boxes = [
        b for b in raw_boxes
        if isinstance(b, dict)
        and isinstance(b.get("box_2d"), list)
        and len(b["box_2d"]) == 4
        and all(isinstance(v, (int, float)) and 0 <= v <= 1000 for v in b["box_2d"])
    ][:4]
    reason_text = str(nudge.get("receipt_text") or nudge.get("silent_hint") or "")
    if is_non_hardware_spoof and (not reason_text or reason_text.lower().startswith("checked:")):
        reason_text = "Retake needed: shows brochure/manual or screen, not installed hardware"
    elif cat == "other" and (not reason_text or reason_text.lower().startswith("checked:")):
        reason_text = "Not checked / can't tell: photo does not show a meter cabinet, roof, or heating system"
    elif is_service_paper and (not reason_text or reason_text.lower().startswith("checked:")):
        reason_text = "Retake needed: shows service paper, not the heater nameplate"
    slot_scored = score_photo_verdict(
        {
            **nudge,
            "status": status,
            "category": cat,
            "detail_visibility": detail_vis,
            "quality_issues": q_issues,
            "hazards": hazards,
            "capture_medium": capture_medium,
            "component_scope": comp_scope,
            "nameplate_document_type": np_doc_type,
            "bounding_boxes": valid_boxes,
        },
        slot_part_id=slot_id,
    )
    earned_conf = slot_scored["confidence"]
    if isinstance(nudge.get("confidence"), (int, float)) and isinstance(nudge.get("confidence_basis"), list):
        earned_conf = min(earned_conf, float(nudge["confidence"]))
    return PhotoTriage(
        file=photo_file,
        category=cat,
        primary_slot_part_id=slot_id,
        quality=quality,
        quality_issues=q_issues,
        retake_instruction=retake_msg,
        hazards=hazards,
        visual_facts=v_facts,
        cabinet_inspection=ci,
        bounding_boxes=valid_boxes,
        confidence=round(earned_conf, 4),
        one_line_reason=reason_text,
        component_scope=comp_scope,
        capture_medium=capture_medium,
    )


def _triage_photo_gemini(
    client: Any,
    beta_client: Any,
    schema: ReonicChecklistSchema,
    photo_file: str,
    images_dir: Path,
    telemetry_out: Optional[List[Dict[str, Any]]] = None,
    extra_dirs: Optional[List[Path]] = None,
) -> PhotoTriage:
    """Stage 1 (deterministic pixel QA) + Stage 2 (Gemini 4 Hydrogen direct: slot + defect + box_2d)."""
    from google import genai  # type: ignore

    img_path = _resolve_photo_path(photo_file, images_dir, extra_dirs)
    pixel_qa = deterministic_pixel_qa(img_path)
    raw_bytes = load_resized_jpeg_bytes(img_path, max_dim=1024)
    b64 = base64.b64encode(raw_bytes).decode("ascii")
    decision_conf = 0.85
    decision_flags: List[str] = []

    # Stage 2: Structured per-photo extraction + box_2d bounding boxes (with full Reonic slot descriptions)
    slot_lines = [
        f"- {sl.part_id} [{'REQUIRED' if sl.required else 'optional'}]: "
        f"{sl.block_name} > {sl.segment_name} > {sl.part_title}"
        + (f" ({sl.description})" if sl.description else "")
        for sl in schema.image_slots_in_order
    ]
    prompt = (
        "Inspect this single German residential solar/heat-pump site-visit photo and return ONLY valid JSON:\n"
        "{\n"
        '  "category": "meter_cabinet"|"roof_surface"|"roof_tile"|"scaffolding"|"solar_thermal"|'
        '"heating_system"|"heating_nameplate"|"indoor_hp_location"|"wall_penetration_inside"|'
        '"outdoor_hp_location"|"wall_penetration_outside"|"hak_connection_box"|"existing_wallbox"|'
        '"decentralized_dhw"|"unusable",\n'
        '  "primary_slot_part_id": "<exact UUID from list below or none>",\n'
        '  "secondary_slot_part_ids": ["<uuid>"],\n'
        '  "quality": "good"|"minor_issue"|"retake_required",\n'
        '  "quality_issues": ["blur"|"finger_obstruction"|"flash_glare"|"sun_glare"|"dark"|"closed_cover"|"too_zoomed_in"|"obstructed"|"unreadable_label"],\n'
        '  "retake_instruction": "<1 concise on-site coaching sentence or null>",\n'
        '  "hazards": ["asbestos_suspected"|"wooden_meter_board"|"porcelain_screw_fuses"|"legacy_ferraris_meter"|'
        '"tight_main_fuse_3x35a"|"exposed_live_hak"|"closed_nar_cover"|"closed_hak_cover"|"cracked_beaver_tail_tiles"|'
        '"heritage_building_suspected"|"overhead_power_lines"|"existing_solar_thermal"|"oil_tanks_disposal"|'
        '"kitchen_cupboard_no_hp_space"|"narrow_neighbor_alley_noise"|"r290_basement_window_zone"|'
        '"core_drill_pipe_electrical_risk"|"scaffolding_blocked"|"room_clutter_fire_risk"|"decentralized_dhw_under_sink"|"existing_wallbox"],\n'
        '  "visual_facts": {"tile_type": "Beaver tail"|"Flat tile"|"Pantile"|"Frankfurt pan tile"|"Other"|null, '
        '"solar_thermal_present": true|false|null, "hot_water_supply": "Storage tank for hot water"|"Instantaneous water heater"|null, '
        '"roof_obstacles": ["Chimney"|"Dormer"|"Skylight"|"Satellite dish"|"Vent pipe"|"Lightning rod"|"Solar thermal"|"Tree shading"|"Overhead line"], '
        '"main_fuse_rating": "<string or null>", "meter_reading_kwh": "<string or null>"},\n'
        '  "cabinet_inspection": {"shows": "meter_cabinet"|"house_connection_box"|"other", '
        '"fuses": "screw_in_diazed_or_neozed"|"circuit_breakers"|"both"|"not_visible", '
        '"meter_type": "mechanical_ferraris"|"electronic"|"not_visible", '
        '"wooden_or_pertinax_board": "yes"|"no"|"not_visible", '
        '"replacement_likely_for_pv_or_heat_pump": "yes"|"no"|"cannot_tell", '
        '"photo_usable": "good"|"usable_minor_issue"|"retake"},\n'
        '  "bounding_boxes": [{"label": "...", "box_2d": [ymin, xmin, ymax, xmax], "severity": "high"|"medium"|"info"}],\n'
        '  "confidence": 0.0..1.0,\n'
        '  "one_line_reason": "..."\n'
        "}\n\n"
        f"Pre-check hints: pixel_qa={json.dumps(pixel_qa)}, decision1_flags={json.dumps(decision_flags)}\n"
        "ELECTRICIAN CABINET CALIBRATION RULES:\n"
        "- For meter cabinets/HAKs: set replacement_likely_for_pv_or_heat_pump='yes' ONLY when a full/clear legacy cabinet (wooden/Pertinax board, screw-in DIAZED/NEOZED fuses, or cramped old Ferraris box with no free space) is visible.\n"
        "- If the photo is a zoomed-in close-up of a meter display, glared, obstructed, closed cover, lower compartment not visible, or a house connection box (HAK), you MUST set replacement_likely_for_pv_or_heat_pump='cannot_tell' (NEVER output 'no' when the lower compartment is not openly visible!).\n"
        "- NEVER tell a rep to break a seal, unscrew a cover, or open anything sealed or locked (often utility sealed / verplombt); only an unsealed cabinet door that opens by hand may be opened by hand, and anything sealed or locked goes to a licensed electrician.\n"
        "- Set photo_usable='retake' when the photo is cropped too close (showing only a single meter display/dial with cabinet walls or fuses cut off) OR has heavy flash glare/blur making labels unreadable; wide/full views of partly open modern cabinets where breakers and meter are visible should be 'usable_minor_issue' or 'good'.\n"
        "SLOT ROUTING DISAMBIGUATION RULES:\n"
        "- Wide open electrical cabinet (breakers + meter + lower NAR area, even with closed lower NAR cover or wooden board) -> PV > Open meter cabinet.\n"
        "- Close-up focused on a single electricity meter dial/LCD/serial number (even with glare or tight crop) -> Step 1 - Registration with the grid operator > PV system > Meter 1.8.0 (use PV Meter 1.8.0 by default unless explicitly a separate heat-pump sub-meter).\n"
        "- Wall-mounted HAK house connection box with thick underground cable / NH fuses (closed or open) -> Service connection box.\n"
        "- Wide/angled/drone roof views (including corrugated/asbestos sheets or roofs with obstacles) -> Roof faces to cover by default. Do NOT guess 'Roof faces not to cover' on an isolated photo unless explicitly excluded.\n"
        "- Close-up of individual roof tiles / lifted tile / battens -> Roof tile.\n"
        "- Ground-level house facade, eaves, yard, driveway, or alley clearance -> Scaffolding area.\n"
        "- Roof or pump-group shot primarily showing existing solar thermal collectors -> Solar thermal system.\n"
        "- Boiler, combi unit, oil tanks, or DHW cylinder -> Current heating system; use Nameplate ONLY if zoomed directly onto a rating label.\n"
        "- Use 'none' ONLY for completely unusable/obstructed photos (e.g. finger blocking lens + severe motion blur) OR equipment with NO image slot in the checklist (existing EV wallbox, under-sink mini instantaneous water heater). Keep retake_required photos with an identifiable target assigned to their intended slot UUID!\n"
        "ALLOWED IMAGE SLOT PART UUIDs:\n" + "\n".join(slot_lines)
    )

    use_vertex_direct = beta_client is None
    api_path = "vertex_generate_content" if use_vertex_direct else "interactions"
    fallback_error = None
    t0 = time.monotonic()
    if use_vertex_direct:
        try:
            cfg = genai.types.GenerateContentConfig(
                thinking_config=genai.types.ThinkingConfig(thinking_level="LOW"),
            )
            resp = client.models.generate_content(
                model=VISION_MODEL,
                contents=[genai.types.Part.from_bytes(data=raw_bytes, mime_type="image/jpeg"), prompt],
                config=cfg,
            )
        except Exception:
            resp = client.models.generate_content(
                model=VISION_MODEL,
                contents=[genai.types.Part.from_bytes(data=raw_bytes, mime_type="image/jpeg"), prompt],
            )
        parsed = _extract_json_block(resp.text or "")
    else:
        try:
            inter = client.interactions.create(
                model=VISION_MODEL,
                input=[
                    {"type": "image", "data": b64, "mime_type": "image/jpeg"},
                    {"type": "text", "text": prompt},
                ],
                generation_config={"thinking_level": "medium"},
            )
            out_txt = inter.output_text or ""
            if not out_txt.strip():
                raise ValueError("Empty interactions output_text")
            parsed = _extract_json_block(out_txt)
        except Exception as exc:
            api_path = "generate_content_fallback"
            fallback_error = f"{type(exc).__name__}: {str(exc)[:180]}"
            resp = client.models.generate_content(
                model=VISION_MODEL,
                contents=[genai.types.Part.from_bytes(data=raw_bytes, mime_type="image/jpeg"), prompt],
            )
            parsed = _extract_json_block(resp.text or "")
    if telemetry_out is not None:
        telemetry_out.append(
            {
                "stage": "photo_triage",
                "file": photo_file,
                "model": VISION_MODEL,
                "api_path": api_path,
                "latency_sec": round(time.monotonic() - t0, 2),
                "fallback_error": fallback_error,
            }
        )

    p_quality = parsed.get("quality", "good")
    p_qissues = parsed.get("quality_issues") or []
    p_hazards = parsed.get("hazards") or []
    p_ci = coerce_cabinet_inspection(parsed.get("cabinet_inspection") or {}, p_hazards, p_quality, p_qissues)

    return PhotoTriage(
        file=photo_file,
        category=parsed.get("category", "unusable"),
        primary_slot_part_id=parsed.get("primary_slot_part_id", "none"),
        secondary_slot_part_ids=parsed.get("secondary_slot_part_ids") or [],
        quality=p_quality,
        quality_issues=p_qissues,
        retake_instruction=parsed.get("retake_instruction"),
        hazards=p_hazards,
        visual_facts=parsed.get("visual_facts") or {},
        cabinet_inspection=p_ci,
        bounding_boxes=parsed.get("bounding_boxes") or [],
        confidence=float(parsed.get("confidence", decision_conf)),
        one_line_reason=parsed.get("one_line_reason", ""),
    )


def format_transcript_lines(segs: List[Dict[str, Any]]) -> List[str]:
    """Safely format timed AND untimed (timeSeconds=None) voice/transcript turns without crashing."""
    lines: List[str] = []
    for s in segs:
        ts = s.get("timeSeconds")
        ts_lbl = "[untimed]" if ts is None else f"[{float(ts):.1f}s]"
        lines.append(f"{ts_lbl} {s.get('speaker', 'Speaker')}: {s.get('text', '')}")
    return lines


def _extract_transcript_gemini_full(
    client: Any,
    schema: ReonicChecklistSchema,
    transcript: Dict[str, Any],
    telemetry_out: Optional[List[Dict[str, Any]]] = None,
    *,
    model_name: Optional[str] = None,
    thinking_level: Optional[str] = None,
) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Stage 3: Structured transcript extraction returning (claims, transcript_flags, homeowner_followups)."""
    segs = transcript.get("segments", [])
    if not segs:
        return {}, [], []
    tr_model = model_name or TRANSCRIPT_MODEL
    tr_thinking = (thinking_level or TRANSCRIPT_THINKING).lower()
    tr_lines = format_transcript_lines(segs)
    fillable_lines = []
    for it in schema.fillable_items:
        opts = f" | exact_options={it.option_texts}" if it.parts else ""
        req = "REQUIRED" if it.required else "optional"
        fillable_lines.append(f"- {it.id} ({it.type}, {req}): {it.title}{opts}")

    prompt = (
        "Extract ONLY explicitly supported checklist answers AND actionable transcript-level flags from this site-visit conversation.\n"
        "CRITICAL FORENSIC RULES (failure on any rule causes costly installation errors):\n"
        "1. SPEAKER ROLES & CONTAMINATION FILTER: First infer which unnamed Speaker is the consultant/installer "
        "vs. the homeowner(s) vs. non-primary audio (e.g., a recorded testimonial video played on a tablet). "
        "IGNORE facts about OTHER properties (rented houses, neighbors' offers, commercial company roofs, video examples) when filling claims, "
        "and emit an 'overlooked' flag if non-primary audio or another property could contaminate the visit.\n"
        "2. NEVER treat a consultant's unconfirmed question or unaccepted proposal as a homeowner's answer.\n"
        "3. REVISION CHAINS (LATEST CONFIRMED WINS): Homeowners and consultants frequently revise numbers late in "
        "the visit (e.g., timeline changes 25 min later, roof pitch/door width/neighbor distance corrected by measurement or invoice). "
        "Always resolve claims to the FINAL confirmed value and emit a 'conflict' flag documenting the reversal.\n"
        "4. SOURCE-OF-TRUTH HIERARCHY: Invoice/Document > Physical Tape/Laser Measurement > Visual Inspection > Homeowner Verbal Guess.\n"
        "5. STRICT ZERO-HALLUCINATION ABSTENTION: If the transcript does NOT clearly state an answer for the primary "
        "property, OMIT that item or set status='unknown'. NEVER guess, NEVER invent, NEVER fill Signature items. "
        "A flag MUST NEVER fill an unknown checklist field.\n"
        "6. EXACT OPTIONS & QUOTES: For Radio/Checkbox items, value MUST match exact_options verbatim. "
        "Include exact timeSeconds and a verbatim quote <= 25 words for EVERY filled answer and every flag.\n"
        "7. HIGH-SIGNAL FLAGS vs. HOMEOWNER FOLLOW-UPS (STRICT ANTI-OVERFLAGGING; do NOT flag missing photos or physical defects already visible in photos):\n"
        "   - Emit ONLY genuinely high-signal transcript-only blockers (typically 1 to 2 flags per visit; AT MOST ONE flag per distinct issue; skip minor remarks):\n"
        "     * type='conflict': unresolved speaker contradiction, late factual reversal, homeowner vs. invoice/document mismatch (e.g. heater age affecting KfW subsidy), or schema enum gap.\n"
        "     * type='overlooked': concrete engineering/safety/contamination risks spoken ONLY in audio (R290 light well, hidden drywall pipes, non-primary video/property contamination, unverified legal ownership, missing battery/storage space).\n"
        "     * type='missing': ONLY critical technical prerequisites explicitly skipped/deferred (e.g. heritage listing never asked, § 14a control box deferred, timeline unconfirmed).\n"
        "   - Put routine administrative/commercial omissions (DOB, competing offer, POA/IBAN, customer signatures, email/phone) in 'homeowner_followups' instead of 'flags'.\n\n"
        "Return ONLY valid JSON:\n"
        '{"speaker_roles": {"Speaker 1": "consultant"|"homeowner"|"video_or_other"}, '
        '"contaminated_segments": [{"timeSeconds": 167.0, "reason": "recorded video on tablet"}], '
        '"truth_overrides": [{"item_id": "...", "earlier_guess": "...", "verified_value": "...", "reason": "tape measurement / invoice"}], '
        '"claims": {"<item_uuid>": {"status": "filled", "value": <str|list>, "confidence": 0.0..1.0, '
        '"evidence": [{"type": "transcript", "timeSeconds": 123.4, "speaker": "Speaker 2", "role": "homeowner", "quote": "..."}], "note": "..."}}, '
        '"flags": [{"type": "missing"|"conflict"|"overlooked", "severity": "high"|"medium"|"low", '
        '"code": "<short_snake_case>", "target_item_id": "<item_uuid_or_null>", '
        '"text": "<concise grounded finding>", '
        '"evidence": [{"type": "transcript", "timeSeconds": 123.4, "speaker": "Speaker 2", "quote": "..."}]}], '
        '"homeowner_followups": [{"code": "<short_snake_case>", "target_item_id": "<item_uuid_or_null>", "text": "<polite follow-up item>"}]}\n\n'
        "FILLABLE ITEMS:\n" + "\n".join(fillable_lines) + "\n\n"
        "TRANSCRIPT:\n" + "\n".join(tr_lines)
    )

    use_vertex_direct = getattr(client, "_api_client", None) is not None and getattr(client._api_client, "vertexai", False)
    api_path = "vertex_generate_content" if use_vertex_direct else "direct_generate_content"
    fallback_error = None
    t0 = time.monotonic()
    from google import genai  # type: ignore

    try:
        cfg = genai.types.GenerateContentConfig(
            thinking_config=genai.types.ThinkingConfig(thinking_level=tr_thinking.upper()),
            response_mime_type="application/json",
            temperature=0,
        )
        resp = client.models.generate_content(model=tr_model, contents=[prompt], config=cfg)
    except Exception as exc:
        api_path = "generate_content_fallback"
        fallback_error = f"{type(exc).__name__}: {str(exc)[:180]}"
        resp = client.models.generate_content(model=tr_model, contents=[prompt])
    parsed = _extract_json_block(resp.text or "")

    if telemetry_out is not None:
        telemetry_out.append(
            {
                "stage": "transcript_extract",
                "model": tr_model,
                "thinking_level": tr_thinking,
                "api_path": api_path,
                "latency_sec": round(time.monotonic() - t0, 2),
                "fallback_error": fallback_error,
            }
        )

    raw_flags = parsed.get("flags") or []
    clean_flags = [f for f in raw_flags if isinstance(f, dict) and f.get("text")]
    raw_fups = parsed.get("homeowner_followups") or []
    clean_fups = [f for f in raw_fups if isinstance(f, dict) and f.get("text")]
    return parsed.get("claims", {}), clean_flags, clean_fups


_GENERIC_SHARED_SPEAKERS = {
    "conversation",
    "unknown",
    "audio",
    "transcript",
    "mic",
    "microphone",
    "voice note",
    "voice note (unattributed)",
    "speaker",
}


def fast_classify_speaker_roles_gemini(
    client: Any,
    segments: List[Dict[str, Any]],
    *,
    model_name: Optional[str] = None,
    timeout_sec: float = 8.0,
) -> Dict[str, str]:
    """Sub-second speaker-role pre-pass (~0.8s on gemini-3.5-flash-lite) for 1-wave parallel listener extraction.
    Samples the first 25 turns plus up to 5 turns per distinct diarized speaker label; preserves video_or_other,
    skips generic/shared single-channel labels (e.g. iOS 'Conversation'), and returns {} safely on any failure."""
    if not segments:
        return {}
    picked: set[int] = set(range(min(25, len(segments))))
    per_speaker: Dict[str, int] = {}
    for idx, seg in enumerate(segments):
        sp = str(seg.get("speaker") or "").strip()
        if not sp or sp.lower() in _GENERIC_SHARED_SPEAKERS:
            continue
        if per_speaker.get(sp, 0) < 5:
            picked.add(idx)
            per_speaker[sp] = per_speaker.get(sp, 0) + 1
    # Require at least 2 distinct diarized speaker labels; single/shared channels need per-turn LLM role inference.
    if len(per_speaker) < 2:
        return {}
    sample_lines = format_transcript_lines([segments[i] for i in sorted(picked)])
    prompt = (
        "Classify each distinct speaker label in this German solar/heat-pump site-visit transcript as "
        '"installer" (visiting salesperson/consultant/technician), "homeowner" (resident/customer/spouse), '
        'or "video_or_other" (recorded video/non-primary audio). '
        'Return ONLY JSON: {"speaker_roles": {"Speaker 1": "installer"}}\n\n'
        + "\n".join(sample_lines)
    )
    try:
        from google import genai  # type: ignore

        eff_model = model_name or SPEAKER_ROLE_MODEL
        cfg_kwargs_r: Dict[str, Any] = {
            "response_mime_type": "application/json",
            "temperature": 0,
        }
        if "flash-lite" not in str(eff_model or "").lower():
            cfg_kwargs_r["thinking_config"] = genai.types.ThinkingConfig(thinking_budget=0)
        cfg = genai.types.GenerateContentConfig(**cfg_kwargs_r)
        box: Dict[str, Any] = {}

        def _invoke() -> None:
            try:
                box["resp"] = client.models.generate_content(model=eff_model, contents=[prompt], config=cfg)
            except Exception as exc:
                box["err"] = exc

        worker = threading.Thread(target=_invoke, daemon=True)
        worker.start()
        worker.join(timeout=timeout_sec)
        if worker.is_alive() or "err" in box or box.get("resp") is None:
            return {}
        raw_txt = getattr(box["resp"], "text", None) or ""
        if not raw_txt.strip():
            return {}
        parsed = _extract_json_block(raw_txt)
        roles: Dict[str, str] = {}
        for sp, raw_role in (parsed.get("speaker_roles") or {}).items():
            sp_clean = str(sp).strip()
            if not sp_clean or sp_clean.lower() in _GENERIC_SHARED_SPEAKERS:
                continue
            r = str(raw_role or "").strip().lower()
            if r in ("consultant", "installer", "salesperson"):
                roles[sp_clean] = "installer"
            elif r == "homeowner":
                roles[sp_clean] = "homeowner"
            elif r in ("video_or_other", "video", "other", "non_primary"):
                roles[sp_clean] = "video_or_other"
        return roles
    except Exception:
        return {}


def _extract_transcript_gemini_vertical_parallel(
    client: Any,
    schema: ReonicChecklistSchema,
    transcript: Dict[str, Any],
    telemetry_out: Optional[List[Dict[str, Any]]] = None,
    *,
    model_name: Optional[str] = None,
    thinking_level: Optional[str] = None,
    num_shards: int = 10,
) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Vertical (schema-sharded) parallel Stage 3 extraction (goals/check-now.md).
    Every shard sees the FULL transcript in system_instruction (preserving 100% cross-visit revision chains
    and holistic context), while extracting a contiguous disjoint slice of fillable items (keeping related fields
    like 'Meter number' and 'Meter cabinet number' together) plus 1 dedicated high-signal Flags/Followups shard.
    Cuts cold 324-segment latency from ~62-74s to ~9-11s on gemini-4-hydrogen LOW.
    Never caches partial results if any shard errors or times out."""
    segs = transcript.get("segments") or []
    if not segs:
        return {}, [], []

    tr_model = model_name or VISION_MODEL
    tr_thinking = (thinking_level or "low").lower()
    shard_timeout = float(os.environ.get("REONIC_TRANSCRIPT_SHARD_TIMEOUT_SEC", "28.0"))
    hedge_after = float(os.environ.get("REONIC_TRANSCRIPT_HEDGE_SEC", "12.0"))

    # Exclude photo-only "Photo quality check" (never answerable from audio)
    eligible_items = [
        it for it in schema.fillable_items
        if str(it.title or "").strip().lower() != "photo quality check"
    ]
    if not eligible_items:
        return {}, [], []

    n_sh = max(2, min(int(num_shards), len(eligible_items)))
    # Contiguous balanced partitioning keeps neighboring items in the same checklist block together
    # (e.g. 'Meter number' alongside 'Meter cabinet number') to prevent cross-field confusion.
    shards: List[List[Any]] = []
    base_sz, rem = divmod(len(eligible_items), n_sh)
    cursor = 0
    for si in range(n_sh):
        sz = base_sz + (1 if si < rem else 0)
        if sz > 0:
            shards.append(eligible_items[cursor : cursor + sz])
            cursor += sz

    tr_text = "TRANSCRIPT:\n" + "\n".join(format_transcript_lines(segs))
    shared_sys = (
        "You are an expert German solar PV and heat-pump site-visit forensic analyst.\n"
        "CRITICAL FORENSIC RULES:\n"
        "1. First infer speaker roles (consultant vs homeowner vs non-primary audio like recorded tablet video). "
        "IGNORE facts about OTHER properties (neighbors, brothers, rentals, video examples).\n"
        "2. NEVER treat an unanswered question or unaccepted proposal as a homeowner answer.\n"
        "3. REVISION CHAINS (LATEST CONFIRMED WINS): always resolve claims to the FINAL confirmed value in the transcript.\n"
        "4. SOURCE HIERARCHY: Invoice/Document > Physical Tape/Laser Measurement > Visual Inspection > Homeowner Guess.\n"
        "5. STRICT ZERO-HALLUCINATION ABSTENTION: if the transcript does NOT clearly state or directly ask/confirm an item "
        "for the primary property, OMIT it. NEVER infer 'No' from silence (e.g. Competing offer or Existing PV if never asked), "
        "NEVER put an electricity meter serial into 'Meter cabinet number', and NEVER fill Signature items.\n"
        "6. EXACT OPTIONS & QUOTES: Radio/Checkbox value MUST match exact_options verbatim. "
        "Include exact timeSeconds and a verbatim quote <= 25 words for EVERY filled answer and flag.\n"
        "7. Keep JSON compact (omit unknown/empty items).\n\n"
        + tr_text
    )

    from google import genai  # type: ignore

    t0 = time.monotonic()

    def _run_shard(si: int, shard_items: List[Any], is_flags: bool) -> Tuple[int, float, Optional[str], Dict[str, Any]]:
        ts0 = time.monotonic()
        if is_flags:
            user_prompt = (
                "Extract ONLY high-signal transcript-only flags (typically 1-2 total; skip minor remarks & missing photos) "
                "and homeowner_followups.\n"
                "- type='conflict': unresolved contradiction, late factual reversal, homeowner vs invoice/measurement mismatch.\n"
                "- type='overlooked': concrete engineering/safety/contamination risks spoken ONLY in audio "
                "(R290 light well, hidden drywall pipes, tablet video contamination, unverified legal ownership, missing battery space).\n"
                "- type='missing': ONLY critical technical prerequisites explicitly skipped/deferred.\n"
                "- Routine admin omissions (DOB, competing offer, POA/IBAN, signatures, email/phone) go in homeowner_followups.\n"
                'Return ONLY JSON: {"flags": [{"type": "missing"|"conflict"|"overlooked", "severity": "high"|"medium"|"low", '
                '"code": "<short_snake_case>", "target_item_id": "<item_uuid_or_null>", "text": "<concise grounded finding>", '
                '"evidence": [{"type": "transcript", "timeSeconds": 123.4, "speaker": "Speaker", "quote": "..."}]}], '
                '"homeowner_followups": [{"code": "<short_snake_case>", "target_item_id": "<item_uuid_or_null>", "text": "..."}]}'
            )
        else:
            fillable_lines = []
            for it in shard_items:
                opts = f" | exact_options={it.option_texts}" if it.parts else ""
                req = "REQUIRED" if it.required else "optional"
                sec_lbl = f", {it.block_name} / {it.segment_name}" if (it.block_name or it.segment_name) else ""
                fillable_lines.append(f"- {it.id} ({it.type}, {req}{sec_lbl}): {it.title}{opts}")
            user_prompt = (
                "Extract ONLY the assigned checklist items below if explicitly answered or confirmed in the transcript "
                "(omit unanswered items; return {\"claims\": {}} if none apply).\n"
                'Return ONLY compact JSON: {"claims": {"<item_uuid>": {"status": "filled", "value": <str|list>, '
                '"confidence": 0.9, "evidence": [{"type": "transcript", "timeSeconds": 123.4, "speaker": "Speaker", '
                '"role": "homeowner", "quote": "..."}]}}}\n\n'
                "ASSIGNED ITEMS:\n" + "\n".join(fillable_lines)
            )

        cfg = genai.types.GenerateContentConfig(
            system_instruction=shared_sys,
            thinking_config=genai.types.ThinkingConfig(thinking_level=tr_thinking.upper()),
            response_mime_type="application/json",
            temperature=0,
        )
        # Hedged straggler retry (Dean & Barroso, "The Tail at Scale"):
        # - Validate non-blank response + shard-specific JSON keys before accepting a winner.
        # - Signal failures immediately via Condition so Attempt 2 fires right away on early error
        #   and double-failure exits immediately instead of waiting out the full timeout.
        cond = threading.Condition()
        winner: Dict[str, Any] = {}
        last_err: List[str] = []
        failed_attempts = [0]

        def _invoke_attempt() -> None:
            try:
                resp_local = client.models.generate_content(model=tr_model, contents=[user_prompt], config=cfg)
                raw_txt = getattr(resp_local, "text", None) if resp_local is not None else None
                if not raw_txt or not str(raw_txt).strip():
                    raise ValueError(f"shard {si} blank response")
                parsed_local = _extract_json_block(str(raw_txt))
                if not isinstance(parsed_local, dict):
                    raise ValueError(f"shard {si} non-object JSON")
                if is_flags:
                    if not isinstance(parsed_local.get("flags"), list):
                        raise ValueError(f"shard {si} flags shard missing 'flags' list")
                    if "homeowner_followups" in parsed_local and not isinstance(parsed_local.get("homeowner_followups"), list):
                        raise ValueError(f"shard {si} invalid 'homeowner_followups' field")
                else:
                    if not isinstance(parsed_local.get("claims"), dict):
                        raise ValueError(f"shard {si} claims shard missing 'claims' object")
                with cond:
                    if "parsed" not in winner:
                        winner["parsed"] = parsed_local
                    cond.notify_all()
            except Exception as inner_exc:
                with cond:
                    failed_attempts[0] += 1
                    last_err.append(f"{type(inner_exc).__name__}: {str(inner_exc)[:140]}")
                    cond.notify_all()

        t1 = threading.Thread(target=_invoke_attempt, daemon=True)
        t1.start()
        first_wait = min(shard_timeout, hedge_after) if hedge_after > 0 else shard_timeout
        with cond:
            deadline1 = ts0 + first_wait
            while "parsed" not in winner and failed_attempts[0] < 1:
                rem1 = deadline1 - time.monotonic()
                if rem1 <= 0:
                    break
                cond.wait(timeout=rem1)

        if "parsed" not in winner:
            remaining = shard_timeout - (time.monotonic() - ts0)
            should_launch_second = (hedge_after > 0 or failed_attempts[0] >= 1) and remaining > 0.2
            if should_launch_second:
                t2 = threading.Thread(target=_invoke_attempt, daemon=True)
                t2.start()
                with cond:
                    deadline2 = ts0 + shard_timeout
                    while "parsed" not in winner and failed_attempts[0] < 2:
                        rem2 = deadline2 - time.monotonic()
                        if rem2 <= 0:
                            break
                        cond.wait(timeout=rem2)

        elapsed = time.monotonic() - ts0
        if "parsed" in winner:
            return si, elapsed, None, winner["parsed"]
        if last_err:
            return si, elapsed, last_err[-1], {}
        return si, elapsed, f"TimeoutError: shard {si} exceeded {shard_timeout:.1f}s", {}

    jobs = [(si, sh, False) for si, sh in enumerate(shards)] + [(len(shards), [], True)]
    rows: List[Tuple[int, float, Optional[str], Dict[str, Any]]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futs = [pool.submit(_run_shard, si, sh, is_fl) for si, sh, is_fl in jobs]
        for fut in futs:
            rows.append(fut.result())

    rows.sort(key=lambda r: r[0])
    merged_claims: Dict[str, Dict[str, Any]] = {}
    merged_flags: List[Dict[str, Any]] = []
    merged_fups: List[Dict[str, Any]] = []
    errors: List[str] = []
    shard_latencies: List[float] = []

    allowed_ids_by_shard = {si: {it.id for it in sh} for si, sh in enumerate(shards)}
    for si, dt_s, err, parsed in rows:
        shard_latencies.append(round(dt_s, 2))
        if err:
            errors.append(err)
            continue
        if si < len(shards):
            allowed = allowed_ids_by_shard[si]
            for iid, cl in (parsed.get("claims") or {}).items():
                if iid in allowed and isinstance(cl, dict) and cl.get("status") == "filled" and cl.get("value") not in (None, "", []):
                    merged_claims[iid] = cl
        else:
            for fl in (parsed.get("flags") or []):
                if isinstance(fl, dict) and fl.get("text"):
                    merged_flags.append(fl)
            for fu in (parsed.get("homeowner_followups") or []):
                if isinstance(fu, dict) and fu.get("text"):
                    merged_fups.append(fu)

    fallback_error = "; ".join(errors)[:240] if errors else None
    if telemetry_out is not None:
        entry: Dict[str, Any] = {
            "stage": "transcript_extract",
            "model": tr_model,
            "thinking_level": tr_thinking,
            "api_path": f"vertical_parallel_{len(shards)}shards",
            "shard_count": len(jobs),
            "shard_max_sec": max(shard_latencies) if shard_latencies else 0.0,
            "latency_sec": round(time.monotonic() - t0, 2),
            "fallback_error": fallback_error,
        }
        if _timing_spans_enabled():
            entry["shard_latencies_sec"] = shard_latencies
        telemetry_out.append(entry)
    return merged_claims, merged_flags, merged_fups


def _extract_transcript_gemini_delta(
    client: Any,
    schema: ReonicChecklistSchema,
    new_segments: List[Dict[str, Any]],
    recent_context: List[Dict[str, Any]],
    existing_claims: Dict[str, Dict[str, Any]],
    telemetry_out: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Fast incremental Stage 3 delta extraction over ONLY newly appended segments (M-0338).
    Uses system_instruction for static catalog/rules + gemini-4-hydrogen LOW (~2.5-4.5s for 5 new lines)."""
    if not new_segments:
        return {}, [], []
    ctx_lines = format_transcript_lines(recent_context[-6:])
    new_lines = format_transcript_lines(new_segments)
    fillable_lines = []
    for it in schema.fillable_items:
        if str(it.title or "").strip().lower() == "photo quality check":
            continue
        opts = f" | exact_options={it.option_texts}" if it.parts else ""
        req = "REQUIRED" if it.required else "optional"
        fillable_lines.append(f"- {it.id} ({it.type}, {req}): {it.title}{opts}")
    existing_summary = {
        iid: {"value": c.get("value"), "status": c.get("status")}
        for iid, c in (existing_claims or {}).items()
        if isinstance(c, dict) and c.get("status") == "filled"
    }
    sys_prompt = (
        "Incremental site-visit transcript update. Extract ONLY NEW, REVISED, or RETRACTED checklist answers and high-signal "
        "flags explicitly supported by NEW SEGMENTS.\n"
        "RULES:\n"
        "- RECENT CONTEXT is already extracted; use it ONLY to resolve speakers or yes/no answers.\n"
        "- NEVER invent answers, NEVER fill Signature items, NEVER treat an unanswered question as a fact.\n"
        "- If a new segment revises an existing claim, emit the updated claim with exact option text and verbatim quote <=25 words.\n"
        "- If a new segment RETRACTS or invalidates an earlier claim (e.g. 'that serial was the neighbour's', 'actually we do not know'), "
        "emit that item in claims with {\"status\": \"missing\", \"value\": null} OR list its UUID in retracted_item_ids.\n"
        "- If a new segment resolves an earlier flag/follow-up, list its code in resolved_flag_codes / resolved_followup_codes "
        "(or set needs_full_reextract=true if major earlier assumptions changed).\n"
        "- If new segments contain no new checklist facts, retractions, or flags, return empty claims/flags/homeowner_followups.\n"
        "Return ONLY compact JSON:\n"
        '{"claims": {"<item_uuid>": {"status": "filled"|"missing", "value": <str|list|null>, "confidence": 0.0..1.0, '
        '"evidence": [{"type": "transcript", "timeSeconds": 123.4, "speaker": "Speaker", "quote": "..."}], "note": "..."}}, '
        '"retracted_item_ids": ["<item_uuid>"], "resolved_flag_codes": ["<code>"], "resolved_followup_codes": ["<code>"], '
        '"needs_full_reextract": false, '
        '"flags": [{"type": "missing"|"conflict"|"overlooked", "severity": "high"|"medium"|"low", '
        '"code": "<short_snake_case>", "target_item_id": "<item_uuid_or_null>", "text": "<concise grounded finding>", '
        '"evidence": [{"type": "transcript", "timeSeconds": 123.4, "speaker": "Speaker", "quote": "..."}]}], '
        '"homeowner_followups": [{"code": "<short_snake_case>", "target_item_id": "<item_uuid_or_null>", "text": "<polite follow-up>"}]}\n\n'
        "FILLABLE ITEMS:\n" + "\n".join(fillable_lines)
    )
    user_prompt = (
        f"ALREADY EXTRACTED CLAIMS (for revision/retraction awareness only): {json.dumps(existing_summary, ensure_ascii=False)}\n\n"
        + ("RECENT CONTEXT (already extracted):\n" + "\n".join(ctx_lines) + "\n\n" if ctx_lines else "")
        + "NEW SEGMENTS TO EXTRACT:\n" + "\n".join(new_lines)
    )
    from google import genai  # type: ignore

    t0 = time.monotonic()
    fallback_error = None
    needs_full_reextract = False
    try:
        delta_cfg_kwargs: Dict[str, Any] = {
            "system_instruction": sys_prompt,
            "response_mime_type": "application/json",
            "temperature": 0,
        }
        if "flash-lite" not in str(TRANSCRIPT_DELTA_MODEL or "").lower():
            delta_cfg_kwargs["thinking_config"] = genai.types.ThinkingConfig(thinking_level="LOW")
        cfg = genai.types.GenerateContentConfig(**delta_cfg_kwargs)
        resp = client.models.generate_content(model=TRANSCRIPT_DELTA_MODEL, contents=[user_prompt], config=cfg)
        raw_txt = getattr(resp, "text", None) if resp is not None else None
        if not raw_txt or not str(raw_txt).strip():
            raise ValueError("delta extraction returned blank response")
        parsed = _extract_json_block(str(raw_txt))
        if not isinstance(parsed, dict) or not isinstance(parsed.get("claims"), dict):
            raise ValueError("delta extraction missing 'claims' object")
        needs_full_reextract = bool(parsed.get("needs_full_reextract", False))
    except Exception as exc:
        fallback_error = f"{type(exc).__name__}: {str(exc)[:180]}"
        parsed = {}

    if telemetry_out is not None:
        telemetry_out.append(
            {
                "stage": "transcript_extract_delta",
                "model": TRANSCRIPT_DELTA_MODEL,
                "thinking_level": "low",
                "api_path": "incremental_delta",
                "delta_segments": len(new_segments),
                "latency_sec": round(time.monotonic() - t0, 2),
                "fallback_error": fallback_error,
                "needs_full_reextract": needs_full_reextract,
            }
        )
    out_claims: Dict[str, Dict[str, Any]] = dict(parsed.get("claims") or {})
    for ret_id in (parsed.get("retracted_item_ids") or []):
        if isinstance(ret_id, str) and ret_id.strip():
            out_claims[ret_id.strip()] = {"status": "missing", "value": None}
    raw_flags = parsed.get("flags") or []
    clean_flags = [f for f in raw_flags if isinstance(f, dict) and f.get("text")]
    for rf_code in (parsed.get("resolved_flag_codes") or []):
        if isinstance(rf_code, str) and rf_code.strip():
            clean_flags.append({"_action": "resolve", "code": rf_code.strip()})
    raw_fups = parsed.get("homeowner_followups") or []
    clean_fups = [f for f in raw_fups if isinstance(f, dict) and f.get("text")]
    for rfu_code in (parsed.get("resolved_followup_codes") or []):
        if isinstance(rfu_code, str) and rfu_code.strip():
            clean_fups.append({"_action": "resolve", "code": rfu_code.strip()})
    return out_claims, clean_flags, clean_fups


def _merge_transcript_extractions(
    base_claims: Dict[str, Dict[str, Any]],
    base_flags: List[Dict[str, Any]],
    base_followups: List[Dict[str, Any]],
    delta_claims: Dict[str, Dict[str, Any]],
    delta_flags: List[Dict[str, Any]],
    delta_followups: List[Dict[str, Any]],
) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Merge incremental delta extraction into cached prefix extraction (latest confirmed claim wins;
    explicit retractions remove withdrawn claims and resolved flags/follow-ups)."""
    merged_claims: Dict[str, Dict[str, Any]] = {k: dict(v) for k, v in (base_claims or {}).items()}
    newly_filled_ids: set[str] = set()
    for iid, cl in (delta_claims or {}).items():
        if not isinstance(cl, dict):
            continue
        st = str(cl.get("status") or "").strip().lower()
        val = cl.get("value")
        if st in ("missing", "unknown", "retracted", "cleared") or val is None:
            merged_claims.pop(iid, None)
        elif st == "filled" and val not in (None, "", []):
            merged_claims[iid] = dict(cl)
            newly_filled_ids.add(iid)

    resolved_flag_codes = {
        str(f.get("code") or "").strip()
        for f in (delta_flags or [])
        if isinstance(f, dict) and (f.get("_action") == "resolve" or f.get("action") == "resolve") and f.get("code")
    }
    merged_flags: List[Dict[str, Any]] = [
        dict(f)
        for f in (base_flags or [])
        if str(f.get("code") or "").strip() not in resolved_flag_codes
    ]
    seen_flags = {
        (str(f.get("code") or ""), str(f.get("target_item_id") or ""), str(f.get("text") or "")[:60])
        for f in merged_flags
    }
    for f in (delta_flags or []):
        if not isinstance(f, dict) or f.get("_action") == "resolve" or f.get("action") == "resolve":
            continue
        fk = (str(f.get("code") or ""), str(f.get("target_item_id") or ""), str(f.get("text") or "")[:60])
        if fk not in seen_flags:
            seen_flags.add(fk)
            merged_flags.append(dict(f))

    resolved_fup_codes = {
        str(fu.get("code") or "").strip()
        for fu in (delta_followups or [])
        if isinstance(fu, dict) and (fu.get("_action") == "resolve" or fu.get("action") == "resolve") and fu.get("code")
    }
    merged_fups: List[Dict[str, Any]] = [
        dict(fu)
        for fu in (base_followups or [])
        if str(fu.get("code") or "").strip() not in resolved_fup_codes
        and str(fu.get("target_item_id") or "") not in newly_filled_ids
    ]
    seen_fups = {(str(fu.get("code") or ""), str(fu.get("target_item_id") or "")) for fu in merged_fups}
    for fu in (delta_followups or []):
        if not isinstance(fu, dict) or fu.get("_action") == "resolve" or fu.get("action") == "resolve":
            continue
        fuk = (str(fu.get("code") or ""), str(fu.get("target_item_id") or ""))
        if fuk not in seen_fups:
            seen_fups.add(fuk)
            merged_fups.append(dict(fu))
    return merged_claims, merged_flags, merged_fups


def _extract_transcript_gemini(
    client: Any,
    schema: ReonicChecklistSchema,
    transcript: Dict[str, Any],
) -> Dict[str, Dict[str, Any]]:
    """Backwards-compatible wrapper returning only transcript claims."""
    claims, _flags, _fups = _extract_transcript_gemini_full(client, schema, transcript)
    return claims


def _extract_transcript_deterministic(
    schema: ReonicChecklistSchema,
    transcript: Dict[str, Any],
) -> Dict[str, Dict[str, Any]]:
    """Lightweight deterministic regex extractor for zero-key offline smoke tests & UI previews.
    Clearly tagged as OFFLINE_DETERMINISTIC (never reported as Gemini API results).
    """
    claims: Dict[str, Dict[str, Any]] = {}
    segs = transcript.get("segments", [])

    def set_claim(item_id: str, val: Any, seg: Dict[str, Any], note: str, overwrite: bool = True) -> None:
        if item_id not in schema.items_by_id or (not overwrite and item_id in claims):
            return
        claims[item_id] = {
            "status": "filled",
            "value": val,
            "confidence": 0.78,
            "evidence": [
                {
                    "type": "transcript",
                    "timeSeconds": seg.get("timeSeconds", 0),
                    "speaker": seg.get("speaker", "Speaker"),
                    "quote": seg.get("text", "")[:140],
                }
            ],
            "note": note,
        }

    for s in segs:
        txt = s.get("text", "")
        low = txt.lower()
        is_question = txt.strip().endswith("?")
        # Timeline
        if re.search(r"\bas soon as possible\b|\basap\b", low) and not is_question:
            set_claim("48050bc9-29df-5ecd-be56-1cbd0c627325", "As early as it can be", s, "Timeline stated.")
        elif re.search(r"\b2\s*[-to]+\s*3\s*month|\btwo to three months\b", low) and not is_question:
            set_claim("48050bc9-29df-5ecd-be56-1cbd0c627325", "In 2-3 months", s, "Timeline stated.")
        elif re.search(r"\b4\s*[-to]+\s*6\s*month|\bfour to six months\b|\bsix months\b", low) and not is_question:
            set_claim("48050bc9-29df-5ecd-be56-1cbd0c627325", "In 4-6 months", s, "Timeline stated.")

        # Heritage protection
        if re.search(r"\b(no heritage|not listed|not under heritage|no denkmalschutz)\b", low) and not is_question:
            set_claim("9ac65264-6517-51e6-a3fe-8761dab3c106", "No", s, "Homeowner denied heritage listing.")
        elif re.search(r"\b(listed building|heritage protected|under denkmalschutz)\b", low) and "not" not in low and not is_question:
            set_claim("9ac65264-6517-51e6-a3fe-8761dab3c106", "Yes", s, "Heritage listing confirmed.")

        # Meter cabinet claim (so photo-vs-transcript conflicts fire deterministically in offline tests!)
        if re.search(r"(fuse box|meter cabinet|electrical panel|cabinet|modernized).{0,55}(updated|modern|new|fine|doesn't need|no replacement|needs no replacement)", low) and not is_question:
            set_claim("3b4348d8-a9b0-525a-9ee7-8202a1121135", "No", s, "Homeowner claimed meter cabinet is modern/fine.")

        # Hot water supply
        if re.search(r"\b(instantaneous|under-sink|under the sink|no tank|no central storage tank|small electric heater)\b", low) and not is_question:
            set_claim("c471ba62-0806-5e4d-9131-185f16d6cde8", ["Instantaneous water heater"], s, "Homeowner mentioned instantaneous heater.")
        elif re.search(r"\b(hot water tank|storage tank|solar tank|160 litre|300 litre|hundred and sixty litres|three hundred litres)\b", low) and not is_question:
            set_claim("c471ba62-0806-5e4d-9131-185f16d6cde8", ["Storage tank for hot water"], s, "Storage tank for hot water stated.")

        # Solar thermal (never treat an installer's question as 'Yes')
        if re.search(r"\b(no solar thermal|don't have solar thermal|never had solar thermal)\b", low) and not is_question:
            set_claim("e1a7e168-bb55-5bac-85e8-e887c82c5090", "No", s, "Homeowner denied solar thermal.")
        elif (
            not is_question
            and re.search(r"\b(solar thermal|flat collectors|tube collectors|solar pump group)\b", low)
            and not re.search(r"\b(any existing|do you have|is there|doesn't really make sense|thought it would be smarter|no solar thermal)\b", low)
        ):
            set_claim("e1a7e168-bb55-5bac-85e8-e887c82c5090", "Yes", s, "Existing solar thermal mentioned.")

        # Scaffolding claim
        if re.search(r"\b(easy scaffolding|scaffolding is fine|plenty of room for scaffolding|no problem for scaffolding|flat and clear|clear walkway|easy to put up scaffolding)\b", low):
            set_claim("073b1d4f-a382-50a5-b162-05bcd2ebc8ef", "Yes", s, "Homeowner/consultant stated scaffolding is feasible.")

        # Tile type claim
        if re.search(r"\bfrankfurt pan\b", low):
            set_claim("f8b590ff-224c-5eba-9502-bcc41cc93584", "Frankfurt pan tile", s, "Frankfurt pan tile stated.")
        elif re.search(r"\bbeaver[\s-]*tail\b", low):
            set_claim("f8b590ff-224c-5eba-9502-bcc41cc93584", "Beaver tail", s, "Beaver tail tile stated.")

        # Neighbor distance
        if re.search(r"\bdetached\b.{0,30}(50|fifty)\b|\bmore than 50\b|\bover 50\b", low):
            set_claim("afdd4ad2-67b8-5243-816c-a4d456315c6d", "Detached, over 50 m", s, "Distance >50m stated.")

        # Narrow passage dimensions
        if re.search(r"\b(?:seventy-two|seventy-one|one ninety-two|(?:6[0-9]|7[0-9]|8[0-5]|1[789][0-9]|20[0-5])\s*(?:cm|centimet(?:er|re)s?))\b", low):
            set_claim("02962ecf-d72e-5571-b8d8-9d22a9c0a90e", txt[:260], s, "Passage measurements spoken on site.")

        # Roof pitch
        if re.search(r"\b(pitch|degrees|forty on the main roof|35\s*degree|40\s*degree)\b", low):
            set_claim("7d55b5a4-78de-5211-a501-70629dc80090", txt[:140], s, "Roof pitch mentioned.")

    return claims


_CATEGORY_TO_CANONICAL_SLOT_KEY = {
    "meter_cabinet": "0af5cdb5-9c35-58dd-a7c0-f5274af0a9d9",
    "meter_180": "19ae9410-7299-57d9-b88a-ddec967d31b7",
    "hak_connection_box": "76928afc-0ee6-582a-b28e-0ff963a9e1a0",
    "roof_surface": "86a62ad2-ded7-5f30-acd4-fac91b350842",
    "roof_tile": "b717b1a4-b6c5-59b7-b916-51227e514002",
    "scaffolding": "942b368a-a82c-5533-bcb5-18ba69441034",
    "solar_thermal": "6a03f003-d8b1-50b4-aa7f-6d2b44ed68c7",
    "heating_system": "cf3dbd61-61e9-54ff-9df5-a0ab3b3e57a2",
    "heating_nameplate": "8ceb70a1-4dd0-5e68-8e48-87c0816fd9af",
    "indoor_hp_location": "b4724a40-528a-5a30-98a0-745e1b23bda6",
    "outdoor_hp_location": "a43d1677-b665-5104-ad74-3e0aee16171c",
    "wall_penetration_inside": "e74e451a-d3fc-5abe-b307-2596962e4da3",
    "wall_penetration_outside": "46add99d-57f9-537e-8c4c-3bde0a7ae3f3",
}

PV_METER_180_SLOT = "19ae9410-7299-57d9-b88a-ddec967d31b7"
HP_METER_180_SLOT = "156811f9-ad53-5ca6-9d0c-639509f7970d"
OPEN_CABINET_SLOT = "0af5cdb5-9c35-58dd-a7c0-f5274af0a9d9"
ROOF_COVER_SLOT = "86a62ad2-ded7-5f30-acd4-fac91b350842"
ROOF_NOT_COVER_SLOT = "2c95929f-d463-5c62-8cac-580e903295d5"


def _reconcile_photo_slots(
    schema: ReonicChecklistSchema,
    photo_triages: List[PhotoTriage],
    transcript_segments: Optional[List[Dict[str, Any]]] = None,
) -> List[PhotoTriage]:
    """Stage 2b: Visit-level contextual slot reconciliation (generalizable, schema-driven).

    Closes the gap between isolated per-photo classification and whole-visit context:
    1. Non-slot categories (existing_wallbox, decentralized_dhw, unusable) -> 'none' unless schema defines a matching slot.
    2. Canonicalizes duplicate Grid-Reg Meter 1.8.0 slots (HP duplicate -> PV Meter 1.8.0 unless dedicated sub-meter).
    3. Prevents isolated wide roof photos from guessing 'Roof faces not to cover' without explicit exclusion evidence.
    4. Disambiguates wide Open meter cabinet vs close-up Meter 1.8.0 across the visit's photo set.
    """
    valid_slots = set(schema.image_slots_by_part_id.keys())
    slot_titles_lower = {
        pid: f"{sl.part_title} {sl.description or ''}".lower()
        for pid, sl in schema.image_slots_by_part_id.items()
    }
    tr_text = " ".join(s.get("text", "") for s in (transcript_segments or [])).lower()
    has_roof_exclusion_in_tr = bool(
        re.search(r"\b(not to cover|no panels on|leave .{0,20} empty|exclude .{0,20} roof|north side stays)\b", tr_text)
    )
    has_wide_cabinet = any(
        pt.primary_slot_part_id == OPEN_CABINET_SLOT
        or (pt.category == "meter_cabinet" and any(h in ("wooden_meter_board", "porcelain_screw_fuses", "closed_nar_cover") for h in pt.hazards))
        for pt in photo_triages
    )

    for pt in photo_triages:
        reason_l = (pt.one_line_reason or "").lower()
        issues = set(pt.quality_issues or [])
        hazards = set(pt.hazards or [])

        # 1. Equipment without a matching slot in this schema, or completely unusable obstructed frames -> 'none'
        if pt.category == "unusable":
            pt.primary_slot_part_id = "none"
            continue
        if pt.category == "existing_wallbox":
            if not any("wallbox" in t or "ev charger" in t for t in slot_titles_lower.values()):
                pt.primary_slot_part_id = "none"
                continue
        if pt.category == "decentralized_dhw":
            if not any("under-sink" in t or "instantaneous" in t for t in slot_titles_lower.values()):
                pt.primary_slot_part_id = "none"
                continue

        # 2. Canonicalize duplicate Meter 1.8.0 (HP vs PV) when both exist in schema
        if (
            pt.primary_slot_part_id == HP_METER_180_SLOT
            and PV_METER_180_SLOT in valid_slots
            and not re.search(r"\b(heat pump meter|wp meter|second meter|sub-meter|tariff meter)\b", reason_l)
        ):
            pt.primary_slot_part_id = PV_METER_180_SLOT

        # 3. Guard 'Roof faces not to cover' unless transcript/photo explicitly excludes that face
        if (
            pt.primary_slot_part_id == ROOF_NOT_COVER_SLOT
            and ROOF_COVER_SLOT in valid_slots
            and not has_roof_exclusion_in_tr
            and not re.search(r"\b(not to cover|shaded north|excluded)\b", reason_l)
        ):
            pt.primary_slot_part_id = ROOF_COVER_SLOT

        # 4. Wide cabinet vs zoomed-in Meter 1.8.0 disambiguation
        if pt.category == "meter_cabinet" and OPEN_CABINET_SLOT in valid_slots and PV_METER_180_SLOT in valid_slots:
            looks_closeup_meter = (
                "too_zoomed_in" in issues
                or "flash_glare" in issues
                or bool(re.search(r"\b(close-up|closeup|zoomed|1\.8\.0|meter display|meter dial|meter reading|lcd)\b", reason_l))
            ) and not bool(hazards & {"wooden_meter_board", "porcelain_screw_fuses", "closed_nar_cover", "undersized_hallway_cabinet"})
            looks_wide_cabinet = bool(
                hazards & {"wooden_meter_board", "porcelain_screw_fuses", "closed_nar_cover", "undersized_hallway_cabinet"}
            ) or bool(re.search(r"\b(full cabinet|open meter cabinet|lower nar|distribution cabinet|entire cabinet)\b", reason_l))

            if pt.primary_slot_part_id == OPEN_CABINET_SLOT and looks_closeup_meter and (has_wide_cabinet or "too_zoomed_in" in issues):
                pt.primary_slot_part_id = PV_METER_180_SLOT
            elif pt.primary_slot_part_id == PV_METER_180_SLOT and looks_wide_cabinet and not looks_closeup_meter:
                pt.primary_slot_part_id = OPEN_CABINET_SLOT

        # 5. Recover valid canonical slot if model returned invalid UUID or 'none' on an identifiable non-obstructed target
        if pt.primary_slot_part_id != "none" and pt.primary_slot_part_id not in valid_slots:
            fallback = _CATEGORY_TO_CANONICAL_SLOT_KEY.get(pt.category)
            pt.primary_slot_part_id = fallback if (fallback in valid_slots) else "none"
        elif pt.primary_slot_part_id == "none" and pt.category in _CATEGORY_TO_CANONICAL_SLOT_KEY:
            if "finger_obstruction" not in issues and "service_paper_not_nameplate" not in issues:
                fallback = _CATEGORY_TO_CANONICAL_SLOT_KEY[pt.category]
                if fallback in valid_slots:
                    pt.primary_slot_part_id = fallback

    return photo_triages


def run_pipeline_v0(
    schema: ReonicChecklistSchema,
    transcript: Dict[str, Any],
    photo_files: List[str],
    mode: str = "gemini",
    images_dir: Optional[Path] = None,
    user_overrides: Optional[Dict[str, Dict[str, Any]]] = None,
    extra_images_dirs: Optional[List[Path]] = None,
    triage_cache: Optional[Any] = None,
    check_stage: str = "departure",
    firm_thresholds: Optional[Dict[str, int]] = None,
    listener_discrepancies: Optional[List[Dict[str, Any]]] = None,
    prechecked_triages: Optional[Dict[str, Dict[str, Any]]] = None,
    transcript_model: Optional[str] = None,
    transcript_thinking: Optional[str] = None,
    transcript_parallel_shards: Optional[int] = None,
    building_context: Optional[Dict[str, Any]] = None,
    photo_object_labels: Optional[Dict[str, str]] = None,
    cache_session_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Run the full multi-stage Reonic Site Visit Copilot pipeline.
    Supports sha256 photo triage caching, prefix-incremental transcript extraction caching (M-0321 / M-0338),
    and isolated per-photo fault tolerance (one timeout never kills a visit)."""
    from .visit_state import (
        compute_segment_hashes,
        compute_sha256_bytes,
        compute_sha256_file,
        compute_transcript_sha256,
    )

    t_pipe0 = time.monotonic()
    record_spans = _timing_spans_enabled()
    pipe_spans: Dict[str, Any] = {}

    photo_triages: List[PhotoTriage] = []
    transcript_claims: Dict[str, Dict[str, Any]] = {}
    transcript_flags: List[Dict[str, Any]] = []
    homeowner_followups: List[Dict[str, Any]] = []
    telemetry: List[Dict[str, Any]] = []
    t_hash0 = time.monotonic()
    tr_sha = compute_transcript_sha256(transcript)
    seg_hashes = compute_segment_hashes(transcript)
    t_hash1 = time.monotonic()
    if record_spans:
        pipe_spans["transcript_hash_ms"] = round((t_hash1 - t_hash0) * 1000.0, 2)
    tr_cache_hit = False
    tr_extract_mode = "empty"
    tr_delta_count = 0
    tr_partial_error: Optional[str] = None

    auth_mode = "offline_catalog"
    if mode == "gemini":
        t_cli0 = time.monotonic()
        client, beta_client, auth_mode = make_gemini_clients()
        t_cli1 = time.monotonic()
        img_root = images_dir or resolve_images_dir(allow_missing=True) or Path(".")

        # Check prechecked live-session triages (M-0267 #6: avoids redundant 4x Gemini calls on Check Now)
        # and full-tier sha256 triage cache (kept strictly separate from fast cache tier per Sol #5).
        cached_by_idx: Dict[int, PhotoTriage] = {}
        uncached: List[Tuple[int, str, str]] = []
        for idx, fn in enumerate(photo_files):
            pre_hit = (prechecked_triages or {}).get(fn)
            if pre_hit is not None and (
                pre_hit.get("quality") != "not_checked"
                or "off_topic_cannot_tell" in (pre_hit.get("quality_issues") or [])
            ):
                pre_copy = dict(pre_hit)
                pre_copy["file"] = fn
                cached_by_idx[idx] = PhotoTriage(**{k: v for k, v in pre_copy.items() if k in PhotoTriage.__dataclass_fields__})
                continue
            img_p = _resolve_photo_path(fn, img_root, extra_images_dirs)
            sha = compute_sha256_file(img_p)
            hit = triage_cache.get_cached_triage(sha) if triage_cache is not None else None
            if hit is not None:
                hit["file"] = fn
                cached_by_idx[idx] = PhotoTriage(**{k: v for k, v in hit.items() if k in PhotoTriage.__dataclass_fields__})
            else:
                uncached.append((idx, fn, sha))

        t_cache0 = time.monotonic()
        # Check prefix-incremental transcript cache keyed by (model, thinking, schema_sig, seg_hashes) (M-0321 / M-0338).
        # - Exact hash match -> 0 LLM calls (cache_hit)
        # - Append-only prefix match (e.g. 324 -> 329 segs) -> delta extract ONLY new segments (~3s)
        # - Edited/deleted earlier segment -> prefix mismatch -> full fresh re-extraction
        tr_model_eff = transcript_model or TRANSCRIPT_MODEL
        tr_thinking_eff = (transcript_thinking or TRANSCRIPT_THINKING).lower()
        tr_segs = list(transcript.get("segments") or [])
        has_tr_segments = bool(tr_segs)
        schema_sig = compute_sha256_bytes(
            json.dumps(sorted(schema.items_by_id.keys()), separators=(",", ":")).encode("utf-8")
        )[:16]
        tr_scope_prefix = f"stage3:{tr_model_eff}:{tr_thinking_eff}:{schema_sig}"
        tr_cache_key = f"{tr_scope_prefix}:{tr_sha}"
        cached_tr_extract = (
            triage_cache.get_cached_transcript_extract(tr_cache_key)
            if (has_tr_segments and triage_cache is not None and hasattr(triage_cache, "get_cached_transcript_extract"))
            else None
        )
        prefix_hit = None
        if (
            cached_tr_extract is None
            and has_tr_segments
            and triage_cache is not None
            and hasattr(triage_cache, "find_longest_transcript_prefix")
        ):
            try:
                prefix_hit = triage_cache.find_longest_transcript_prefix(
                    tr_scope_prefix, seg_hashes, session_id=cache_session_id
                )
            except TypeError:
                prefix_hit = triage_cache.find_longest_transcript_prefix(tr_scope_prefix, seg_hashes)
        t_cache1 = time.monotonic()
        if record_spans:
            pipe_spans["client_init_ms"] = round((t_cli1 - t_cli0) * 1000.0, 2)
            pipe_spans["photo_precheck_ms"] = round((t_cache0 - t_cli1) * 1000.0, 2)
            pipe_spans["transcript_cache_lookup_ms"] = round((t_cache1 - t_cache0) * 1000.0, 2)
            pipe_spans["uncached_photos_count"] = len(uncached)

        use_vertical_shards = (
            transcript_parallel_shards is not None
            and int(transcript_parallel_shards) >= 2
            and len(tr_segs) >= 15
            and len(schema.fillable_items) >= 8
        )

        def _run_full_stage3() -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
            if use_vertical_shards:
                return _extract_transcript_gemini_vertical_parallel(
                    client,
                    schema,
                    transcript,
                    telemetry,
                    model_name=tr_model_eff,
                    thinking_level=tr_thinking_eff,
                    num_shards=int(transcript_parallel_shards or 10),
                )
            if transcript_model is not None or transcript_thinking is not None:
                return _extract_transcript_gemini_full(
                    client,
                    schema,
                    transcript,
                    telemetry,
                    model_name=tr_model_eff,
                    thinking_level=tr_thinking_eff,
                )
            return _extract_transcript_gemini_full(client, schema, transcript, telemetry)

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            tr_future = None
            tr_delta_base: Optional[Dict[str, Any]] = None
            if cached_tr_extract is not None:
                tr_cache_hit = True
                tr_extract_mode = "cache_hit"
                transcript_claims = cached_tr_extract.get("claims") or {}
                transcript_flags = cached_tr_extract.get("flags") or []
                homeowner_followups = cached_tr_extract.get("followups") or []
                telemetry.append(
                    {
                        "stage": "transcript_extract",
                        "model": tr_model_eff,
                        "thinking_level": tr_thinking_eff,
                        "api_path": "cache",
                        "cache_hit": True,
                        "transcript_sha256": tr_sha[:12],
                        "latency_sec": 0.0,
                        "fallback_error": None,
                    }
                )
            elif prefix_hit is not None and 0 < prefix_hit[0] < len(tr_segs):
                matched_len, tr_delta_base = prefix_hit
                tr_extract_mode = "incremental_delta"
                tr_delta_count = len(tr_segs) - matched_len
                tr_future = ex.submit(
                    _extract_transcript_gemini_delta,
                    client,
                    schema,
                    tr_segs[matched_len:],
                    tr_segs[max(0, matched_len - 6) : matched_len],
                    tr_delta_base.get("claims") or {},
                    telemetry,
                )
            elif has_tr_segments:
                tr_extract_mode = "full_extract"
                tr_future = ex.submit(_run_full_stage3)
            photo_futures = {
                idx: (fn, sha, ex.submit(_triage_photo_gemini, client, beta_client, schema, fn, img_root, telemetry, extra_images_dirs))
                for idx, fn, sha in uncached
            }
            if tr_future is not None:
                raw_cl, raw_fl, raw_fu = tr_future.result()
                tr_tel = next(
                    (t for t in reversed(telemetry) if t.get("stage") in ("transcript_extract", "transcript_extract_delta")),
                    None,
                )
                if tr_delta_base is not None and tr_tel is not None and tr_tel.get("needs_full_reextract") and not tr_tel.get("fallback_error"):
                    tr_extract_mode = "full_extract"
                    tr_delta_count = 0
                    raw_cl, raw_fl, raw_fu = _run_full_stage3()
                    tr_delta_base = None
                    tr_tel = next(
                        (t for t in reversed(telemetry) if t.get("stage") == "transcript_extract"),
                        tr_tel,
                    )
                if tr_delta_base is not None:
                    transcript_claims, transcript_flags, homeowner_followups = _merge_transcript_extractions(
                        tr_delta_base.get("claims") or {},
                        tr_delta_base.get("flags") or [],
                        tr_delta_base.get("followups") or [],
                        raw_cl,
                        raw_fl,
                        raw_fu,
                    )
                else:
                    transcript_claims, transcript_flags, homeowner_followups = raw_cl, raw_fl, raw_fu
                transcript_claims = normalize_range_choice_claims(
                    schema, transcript_claims, tr_segs, transcript_flags=transcript_flags
                )
                if tr_tel is not None and tr_tel.get("fallback_error"):
                    tr_partial_error = str(tr_tel["fallback_error"])
                if (
                    triage_cache is not None
                    and hasattr(triage_cache, "put_cached_transcript_extract")
                    and tr_partial_error is None
                ):
                    cache_payload = {
                        "claims": transcript_claims,
                        "flags": transcript_flags,
                        "followups": homeowner_followups,
                    }
                    try:
                        triage_cache.put_cached_transcript_extract(
                            tr_cache_key,
                            cache_payload,
                            seg_hashes=seg_hashes,
                            scope_prefix=tr_scope_prefix,
                            session_id=cache_session_id,
                        )
                    except TypeError:
                        triage_cache.put_cached_transcript_extract(
                            tr_cache_key,
                            cache_payload,
                            seg_hashes=seg_hashes,
                        )
            ordered_pts: List[Optional[PhotoTriage]] = [None] * len(photo_files)
            for idx, pt in cached_by_idx.items():
                ordered_pts[idx] = pt
            for idx, (fn, sha, fut) in photo_futures.items():
                try:
                    pt = fut.result()
                    if triage_cache is not None:
                        triage_cache.put_cached_triage(sha, pt.to_dict())
                except Exception as exc:
                    # Isolate single-photo timeout/failure -> 'not_checked' (never crash the whole visit or claim ok/retake!)
                    pt = PhotoTriage(
                        file=fn,
                        category="other",
                        primary_slot_part_id="none",
                        quality="not_checked",
                        quality_issues=["model_timeout_or_error"],
                        one_line_reason=f"Photo not checked ({type(exc).__name__}); saved for later verification.",
                        confidence=0.0,
                    )
                ordered_pts[idx] = pt
            photo_triages = [pt for pt in ordered_pts if pt is not None]

    elif mode == "catalog":
        catalog = _load_photo_catalog()
        for fn in photo_files:
            pre_hit = (prechecked_triages or {}).get(fn)
            if pre_hit is not None and (
                pre_hit.get("quality") != "not_checked"
                or "off_topic_cannot_tell" in (pre_hit.get("quality_issues") or [])
            ):
                pre_copy = dict(pre_hit)
                pre_copy["file"] = fn
                photo_triages.append(
                    PhotoTriage(**{k: v for k, v in pre_copy.items() if k in PhotoTriage.__dataclass_fields__})
                )
                continue
            entry = catalog.get(fn)
            if entry:
                photo_triages.append(
                    PhotoTriage(
                        file=fn,
                        category=entry.get("category", "unusable"),
                        primary_slot_part_id=entry.get("primary_slot_part_id", "none"),
                        secondary_slot_part_ids=entry.get("secondary_slot_part_ids") or [],
                        quality=entry.get("quality", "good"),
                        quality_issues=entry.get("quality_issues") or [],
                        retake_instruction=entry.get("retake_instruction"),
                        hazards=entry.get("hazards") or [],
                        visual_facts=entry.get("visual_facts") or {},
                        bounding_boxes=entry.get("bounding_boxes") or [],
                        confidence=0.92,
                        one_line_reason=entry.get("one_line_reason", ""),
                    )
                )
            else:
                photo_triages.append(
                    PhotoTriage(
                        file=fn,
                        category="other",
                        primary_slot_part_id="none",
                        quality="not_checked",
                        quality_issues=["offline_not_checked"],
                        one_line_reason="Offline server: connect Vertex AI / Gemini key to inspect uploaded photos.",
                    )
                )
        transcript_claims = _extract_transcript_deterministic(schema, transcript)
    else:
        raise ValueError(f"Unsupported pipeline mode: {mode}")

    # Stage 2b: Visit-level contextual slot reconciliation (only affects Gemini outputs; catalog is already canonical)
    t_rec0 = time.monotonic()
    if mode == "gemini" and photo_triages:
        photo_triages = _reconcile_photo_slots(schema, photo_triages, transcript.get("segments", []))
    t_rec1 = time.monotonic()

    if photo_object_labels:
        for pt in photo_triages:
            lbl = photo_object_labels.get(pt.file)
            if lbl:
                pt.object_label = lbl

    transcript_claims = normalize_range_choice_claims(
        schema, transcript_claims, transcript.get("segments", []), transcript_flags=transcript_flags
    )

    # Stage 4: Deterministic Cross-Check, Conflict Detection & Engineering Constraint Graph
    t_con0 = time.monotonic()
    result = resolve_visit(
        schema=schema,
        photo_triages=photo_triages,
        transcript_claims=transcript_claims,
        transcript_segments=transcript.get("segments", []),
        user_overrides=user_overrides,
        transcript_flags=transcript_flags,
        check_missing_photos=bool(photo_files),
        homeowner_followups=homeowner_followups,
        check_stage=check_stage,
        firm_thresholds=firm_thresholds,
        listener_discrepancies=listener_discrepancies,
        building_context=building_context,
    )
    t_conf0 = time.monotonic()
    pre_conf_ov = {
        fn: pre_hit
        for fn, pre_hit in (prechecked_triages or {}).items()
        if isinstance(pre_hit, dict) and "confidence" in pre_hit and isinstance(pre_hit.get("confidence_basis"), list)
    }
    attach_visit_confidence(
        result,
        photo_confidence_overrides=pre_conf_ov,
        transcript_segments=transcript.get("segments", []),
    )
    t_pipe_end = time.monotonic()
    tr_model_meta = (transcript_model or TRANSCRIPT_MODEL) if mode == "gemini" else None
    tr_thinking_meta = (transcript_thinking or TRANSCRIPT_THINKING).lower() if mode == "gemini" else None
    result["meta"] = {
        "predictor": f"pipeline_v0:{mode}",
        "models": [VISION_MODEL, tr_model_meta] if mode == "gemini" else ["OFFLINE_DETERMINISTIC_CATALOG"],
        "auth_mode": auth_mode,
        "transcript_thinking": tr_thinking_meta,
        "transcript_sha256": tr_sha[:12],
        "transcript_cache_hit": tr_cache_hit,
        "transcript_extract_mode": tr_extract_mode,
        "transcript_delta_segments": tr_delta_count,
        "transcript_partial": bool(tr_partial_error),
        "transcript_error": tr_partial_error,
        "telemetry": telemetry,
        # Preserve raw pre-fusion transcript claims, flags & follow-ups so refine_visit NEVER erases conflicts or warnings!
        "raw_transcript_claims": transcript_claims,
        "transcript_extracted_segment_count": len((transcript or {}).get("segments") or []),
        "raw_transcript_flags": transcript_flags,
        "raw_homeowner_followups": homeowner_followups,
    }
    if record_spans:
        tr_tel_last = next(
            (t for t in reversed(telemetry) if t.get("stage") in ("transcript_extract", "transcript_extract_delta")),
            None,
        )
        pipe_spans["stage3_extract_ms"] = (
            round(float(tr_tel_last["latency_sec"]) * 1000.0, 2) if tr_tel_last and "latency_sec" in tr_tel_last else 0.0
        )
        if tr_tel_last:
            pipe_spans["stage3_api_path"] = tr_tel_last.get("api_path")
            pipe_spans["stage3_model"] = tr_tel_last.get("model")
            pipe_spans["stage3_thinking"] = tr_tel_last.get("thinking_level")
            if "shard_latencies_sec" in tr_tel_last:
                pipe_spans["stage3_shard_latencies_sec"] = tr_tel_last["shard_latencies_sec"]
        pipe_spans["slot_reconcile_ms"] = round((t_rec1 - t_rec0) * 1000.0, 2)
        pipe_spans["constraints_resolve_ms"] = round((t_conf0 - t_con0) * 1000.0, 2)
        pipe_spans["confidence_attach_ms"] = round((t_pipe_end - t_conf0) * 1000.0, 2)
        pipe_spans["pipeline_total_ms"] = round((t_pipe_end - t_pipe0) * 1000.0, 2)
        result["meta"]["pipeline_timing_spans"] = pipe_spans
    return result


def refine_visit(
    schema: ReonicChecklistSchema,
    prior_result: Dict[str, Any],
    transcript: Dict[str, Any],
    user_overrides: Optional[Dict[str, Dict[str, Any]]] = None,
    added_photos: Optional[List[str]] = None,
    removed_photos: Optional[List[str]] = None,
    mode: str = "catalog",
    images_dir: Optional[Path] = None,
    extra_images_dirs: Optional[List[Path]] = None,
    triage_cache: Optional[Any] = None,
    check_stage: str = "departure",
    firm_thresholds: Optional[Dict[str, int]] = None,
    listener_discrepancies: Optional[List[Dict[str, Any]]] = None,
    building_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Stage 6: Fast incremental re-evaluation when a user corrects a field or adds/replaces a photo.
    Uses raw pre-fusion transcript_claims/flags/followups from meta so conflicts NEVER self-erase!"""
    from .visit_state import compute_sha256_file

    removed = set(removed_photos or [])
    existing_triages = [
        PhotoTriage(**{k: v for k, v in pt.items() if k in PhotoTriage.__dataclass_fields__})
        for pt in prior_result.get("photo_triage", [])
        if pt.get("file") not in removed
    ]
    existing_files = {pt.file for pt in existing_triages}
    new_files = [fn for fn in (added_photos or []) if fn not in existing_files]

    if new_files:
        if mode == "gemini":
            client, beta_client, _auth_mode = make_gemini_clients()
            img_root = images_dir or resolve_images_dir(allow_missing=True) or Path(".")
            for fn in new_files:
                img_p = _resolve_photo_path(fn, img_root, extra_images_dirs)
                sha = compute_sha256_file(img_p)
                hit = triage_cache.get_cached_triage(sha) if triage_cache is not None else None
                if hit is not None:
                    hit["file"] = fn
                    existing_triages.append(PhotoTriage(**{k: v for k, v in hit.items() if k in PhotoTriage.__dataclass_fields__}))
                else:
                    pt = _triage_photo_gemini(client, beta_client, schema, fn, img_root, extra_dirs=extra_images_dirs)
                    if triage_cache is not None:
                        triage_cache.put_cached_triage(sha, pt.to_dict())
                    existing_triages.append(pt)
        else:
            catalog = _load_photo_catalog()
            for fn in new_files:
                entry = catalog.get(fn)
                if entry:
                    existing_triages.append(
                        PhotoTriage(
                            file=fn,
                            category=entry.get("category", "unusable"),
                            primary_slot_part_id=entry.get("primary_slot_part_id", "none"),
                            secondary_slot_part_ids=entry.get("secondary_slot_part_ids") or [],
                            quality=entry.get("quality", "good"),
                            quality_issues=entry.get("quality_issues") or [],
                            retake_instruction=entry.get("retake_instruction"),
                            hazards=entry.get("hazards") or [],
                            visual_facts=entry.get("visual_facts") or {},
                            bounding_boxes=entry.get("bounding_boxes") or [],
                            confidence=0.92,
                            one_line_reason=entry.get("one_line_reason", ""),
                        )
                    )
                else:
                    existing_triages.append(
                        PhotoTriage(
                            file=fn,
                            category="other",
                            primary_slot_part_id="none",
                            quality="not_checked",
                            quality_issues=["offline_not_checked"],
                            one_line_reason="Offline server: connect Vertex AI / Gemini key to inspect uploaded photos.",
                        )
                    )

    # CRITICAL FIX (Claude Fable 5.2 catch): ALWAYS replay raw pre-fusion transcript claims, NEVER photo-overwritten conflict values!
    prior_meta = prior_result.get("meta") or {}
    if "raw_transcript_claims" in prior_meta:
        prior_claims = prior_meta["raw_transcript_claims"]
    else:
        # Fallback for callers passing a direct resolve_visit() dict without meta:
        # for conflicted items, re-extract deterministic claims or avoid feeding photo value back as transcript!
        prior_claims = {}
        for iid, ans in prior_result.get("items", {}).items():
            if ans.get("status") == "filled" and any(e.get("type") == "transcript" for e in ans.get("evidence", [])):
                prior_claims[iid] = {
                    "status": "filled",
                    "value": ans.get("value"),
                    "confidence": ans.get("confidence", 0.8),
                    "evidence": [e for e in ans.get("evidence", []) if e.get("type") == "transcript"],
                    "note": ans.get("note", ""),
                }
        if not prior_claims and transcript.get("segments"):
            prior_claims = _extract_transcript_deterministic(schema, transcript)
    prior_tr_flags = list(prior_meta.get("raw_transcript_flags") or [])
    prior_fups = list(prior_meta.get("raw_homeowner_followups") or [])

    updated = resolve_visit(
        schema=schema,
        photo_triages=existing_triages,
        transcript_claims=prior_claims,
        transcript_segments=transcript.get("segments", []),
        user_overrides=user_overrides,
        transcript_flags=prior_tr_flags,
        check_missing_photos=bool(existing_triages),
        homeowner_followups=prior_fups,
        check_stage=check_stage,
        firm_thresholds=firm_thresholds,
        listener_discrepancies=listener_discrepancies,
        building_context=building_context,
    )
    prior_photo_conf_ov = {
        str(pt.get("file")): pt
        for pt in (prior_result.get("photo_triage") or [])
        if isinstance(pt, dict)
        and pt.get("file") not in removed
        and "confidence" in pt
        and isinstance(pt.get("confidence_basis"), list)
    }
    attach_visit_confidence(
        updated,
        photo_confidence_overrides=prior_photo_conf_ov,
        transcript_segments=transcript.get("segments", []),
    )
    updated["meta"] = dict(prior_meta)
    updated["meta"]["refined"] = True
    updated["meta"]["raw_transcript_claims"] = prior_claims
    updated["meta"]["raw_transcript_flags"] = prior_tr_flags
    updated["meta"]["raw_homeowner_followups"] = prior_fups
    return updated
