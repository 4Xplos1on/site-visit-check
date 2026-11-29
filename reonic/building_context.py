"""Pre-Visit Building, Floorplan, CRM & Geospatial Prior Layer (Scope 2 — Role Admissibility).

Implements the Council #21 + GPT-6.2 Astra unanimous admissibility rules:
1. Pre-visit Floorplan & CRM priors NEVER auto-fill checklist fields, NEVER emit PASS, and NEVER
   fire blocking conflicts or mid-visit vibrations. They ONLY queue quiet 'measure / verify this'
   inspection cues and record non-blocking audit drift notes when site measurements disagree.
2. Geospatial priors (Google Solar API, LoD2, Zensus 2022) are strictly prep-only / silent background:
   zero field fills, zero clearances, zero conflicts, zero vibrations.
3. Interval clearance evaluation: FAIL only when max_available < min_required, PASS only when
   min_available >= max_required, otherwise MEASURE_REQUIRED. Drops universal Rohbau/DIN deductions
   and universal diagonal Kippmaß assumptions (German plans may already state clear heights; OEM
   handling orientation governs).
4. Unscaled floorplan scans (scale_verified=False) preserve room topology only and NEVER infer
   centimetre dimensions.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import json
import os
import re
import threading
from typing import Any, Dict, List, Optional, Tuple

_SEMANTIC_SCOPE_CACHE: Dict[str, Dict[str, Any]] = {}
_SEMANTIC_SCOPE_LOCK = threading.Lock()


def classify_checklist_blocks_semantic(
    block_catalog: List[Tuple[str, List[str]]],
    raw_client_context_md: Optional[str],
    *,
    timeout_sec: float = 8.0,
) -> Optional[Dict[str, Any]]:
    """Dynamically classify which checklist blocks are in scope for a free-form client note.

    Driven directly by the checklist's actual block names & segments (NOT two hardcoded product lists),
    cached in-memory by sha256(block_catalog + raw_client_context_md) so it runs ONCE per unique note
    (~0.8-1.5s) and 0 ms on every subsequent photo/check. Returns None when offline or disabled.
    """
    raw = str(raw_client_context_md or "").strip()
    if not raw or not block_catalog:
        return None
    if str(os.environ.get("SITEGATE_DISABLE_SEMANTIC_SCOPE", "0")).strip().lower() in ("1", "true", "yes"):
        return None
    # Keep only substantive technical blocks (skip duplicate admin/registration headings if present)
    dedup_blocks: List[Tuple[str, List[str]]] = []
    seen_b: set[str] = set()
    for bname, segs in block_catalog:
        bn = str(bname or "").strip()
        if not bn or bn.lower().startswith("step "):
            continue
        if bn.lower() not in seen_b:
            seen_b.add(bn.lower())
            dedup_blocks.append((bn, [str(s) for s in segs[:8]]))
    if len(dedup_blocks) < 2:
        return None

    sig_payload = json.dumps({"blocks": dedup_blocks, "md": raw}, sort_keys=True, ensure_ascii=False)
    cache_key = hashlib.sha256(sig_payload.encode("utf-8")).hexdigest()
    with _SEMANTIC_SCOPE_LOCK:
        cached = _SEMANTIC_SCOPE_CACHE.get(cache_key)
    if cached is not None:
        return dict(cached)

    try:
        from .baseline import _extract_json_block, has_gemini_auth, make_gemini_clients

        if not has_gemini_auth():
            return None
        clients = make_gemini_clients()
        client = clients[0] if isinstance(clients, tuple) else clients
        if client is None:
            return None
        from google import genai  # type: ignore

        blocks_desc = "\n".join(
            f'- "{bn}" (segments: {", ".join(segs)})' for bn, segs in dedup_blocks
        )
        prompt = (
            "You determine which checklist blocks belong to the customer's requested offer for a residential energy site visit.\n"
            f"Available checklist blocks:\n{blocks_desc}\n\n"
            f"Client pre-visit note:\n\"\"\"\n{raw[:2500]}\n\"\"\"\n\n"
            "Rules:\n"
            "1. Decide based ONLY on what the customer wants to QUOTE or INSTALL in this visit (any language, including paraphrases such as "
            "'generate our own electricity with roof modules' = PV, or 'air-source unit / Verdichter drawing heat from outside air' = Heat pump).\n"
            "2. Distinguish carefully between (a) what is being ordered/quoted vs (b) existing equipment mentioned only as background or explicitly kept/excluded/cancelled.\n"
            "3. If a block is explicitly excluded, cancelled, or another block is explicitly requested alone (e.g. 'only heating, nothing on any roof', 'Wärmepumpe gestrichen', 'heating not part of this'), put it in excluded_blocks.\n"
            "4. Battery storage or EV wallbox without heat pump implies PV/electrical scope (include PV unless roof/PV is explicitly excluded).\n"
            "5. If the note does NOT mention or imply what system(s) the customer wants (e.g. only address/household/general notes), set explicit_scope=false and include ALL blocks.\n"
            'Return ONLY valid JSON: {"explicit_scope": true|false, "included_blocks": ["<exact block name>"], "excluded_blocks": ["<exact block name>"]}'
        )
        model_name = os.environ.get("REONIC_SCOPE_MODEL", "gemini-3.5-flash-lite")
        cfg_kwargs: Dict[str, Any] = {
            "response_mime_type": "application/json",
            "temperature": 0,
        }
        if "gemini-4" in model_name:
            cfg_kwargs["thinking_config"] = genai.types.ThinkingConfig(thinking_level="LOW")
        cfg = genai.types.GenerateContentConfig(**cfg_kwargs)
        box: Dict[str, Any] = {}

        def _run() -> None:
            try:
                resp = client.models.generate_content(model=model_name, contents=prompt, config=cfg)
                box["parsed"] = _extract_json_block(resp.text or "")
            except Exception as exc:
                box["err"] = exc

        th = threading.Thread(target=_run, daemon=True)
        th.start()
        th.join(timeout=timeout_sec)
        parsed = box.get("parsed")
        if not isinstance(parsed, dict):
            return None

        valid_names = {bn.lower(): bn for bn, _ in dedup_blocks}
        inc = [valid_names[str(x).strip().lower()] for x in (parsed.get("included_blocks") or []) if str(x).strip().lower() in valid_names]
        exc = [valid_names[str(x).strip().lower()] for x in (parsed.get("excluded_blocks") or []) if str(x).strip().lower() in valid_names and valid_names[str(x).strip().lower()] not in inc]
        explicit = bool(parsed.get("explicit_scope", False)) and (bool(inc) or bool(exc))
        out = {
            "explicit_scope": explicit,
            "included_blocks": inc if explicit else [bn for bn, _ in dedup_blocks],
            "excluded_blocks": exc if explicit else [],
            "source": f"semantic_blocks:{model_name}",
        }
        with _SEMANTIC_SCOPE_LOCK:
            _SEMANTIC_SCOPE_CACHE[cache_key] = out
        return dict(out)
    except Exception:
        return None


# Canonical Role Admissibility table (not a weighted average: each source answers a distinct question)
ROLE_ADMISSIBILITY: Dict[str, Dict[str, Any]] = {
    "safety_statute": {
        "scope": 0,
        "can_auto_fill": False,
        "can_gate_or_coerce": True,
        "can_emit_pass": False,
        "can_block_handoff": True,
        "independent_of_checklist_visibility": True,
    },
    "human_override": {
        "scope": 3,
        "can_auto_fill": True,
        "can_gate_or_coerce": False,
        "can_emit_pass": True,
        "can_block_handoff": False,
        "survives_reanalysis": True,
    },
    "direct_measurement": {
        "scope": 3,
        "can_auto_fill": True,
        "can_gate_or_coerce": False,
        "can_emit_pass": True,
        "can_block_handoff": True,
        "sovereign_domain": "room_and_route_geometry",
    },
    "verified_photo_crop": {
        "scope": 3,
        "can_auto_fill": True,
        "can_gate_or_coerce": False,
        "can_emit_pass": True,
        "can_block_handoff": True,
        "requires_capture_medium": "installed_physical_hardware",
        "sovereign_domain": "visual_state_and_nameplate_glyphs",
    },
    "firm_or_oem_spec": {
        "scope": 1,
        "can_auto_fill": False,
        "can_gate_or_coerce": False,
        "can_emit_pass": False,
        "can_block_handoff": False,
        "describes": "selected_product_requirements_not_house_facts",
    },
    "consented_speech": {
        "scope": 3,
        "can_auto_fill": False,
        "can_gate_or_coerce": False,
        "can_emit_pass": False,
        "can_block_handoff": False,
        "can_raise_two_sided_conflict": True,
    },
    "floorplan_or_crm_prior": {
        "scope": 2,
        "can_auto_fill": False,
        "can_gate_or_coerce": False,
        "can_emit_pass": False,
        "can_block_handoff": False,
        "allowed_effect": "quiet_measure_cue_and_nonblocking_drift_note",
    },
    "geospatial_prior": {
        "scope": 2,
        "can_auto_fill": False,
        "can_gate_or_coerce": False,
        "can_emit_pass": False,
        "can_block_handoff": False,
        "allowed_effect": "prep_only_silent",
    },
}


@dataclass
class IntervalCM:
    """Bounded physical dimension interval in centimetres: [min_cm, max_cm]."""

    min_cm: float
    max_cm: float
    source: str
    axis: str  # "ceiling_height" | "doorway_width" | "battery_clearance"
    room_or_route: str = "heating_room"
    method: str = "measured"  # "measured" | "floorplan_nominal" | "firm_catalog"
    uncertainty_cm: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def evaluate_clearance_interval(
    available: Optional[IntervalCM],
    required_min_cm: float,
    required_max_cm: Optional[float] = None,
    *,
    is_measured: bool = True,
) -> Dict[str, Any]:
    """Strict interval clearance decision (Astra Q3):
    - Only measured site intervals may emit PASS or FAIL.
    - FAIL iff available.max_cm < required_min_cm.
    - PASS iff available.min_cm >= required_max_cm.
    - Otherwise MEASURE_REQUIRED (straddling interval or unmeasured prior).
    """
    req_max = required_min_cm if required_max_cm is None else max(required_min_cm, required_max_cm)
    if available is None:
        return {
            "verdict": "measure_required",
            "reason": "No measurement recorded yet.",
            "available": None,
            "required_cm": [required_min_cm, req_max],
        }
    if not is_measured:
        # Pre-visit floorplan priors NEVER emit PASS or FAIL — only a quiet measure cue.
        return {
            "verdict": "measure_required",
            "reason": (
                f"Pre-visit plan notes {available.min_cm:.0f} cm nominal {available.axis.replace('_', ' ')} "
                f"vs. {required_min_cm:.0f} cm selected product requirement; verify finished dimension on site."
            ),
            "available": available.to_dict(),
            "required_cm": [required_min_cm, req_max],
        }
    if available.max_cm < required_min_cm:
        return {
            "verdict": "fail",
            "reason": (
                f"Measured {available.axis.replace('_', ' ')} ({available.min_cm:.0f}-{available.max_cm:.0f} cm) "
                f"is below selected product requirement ({required_min_cm:.0f} cm) in {available.room_or_route}."
            ),
            "available": available.to_dict(),
            "required_cm": [required_min_cm, req_max],
        }
    if available.min_cm >= req_max:
        return {
            "verdict": "pass",
            "reason": (
                f"Measured {available.axis.replace('_', ' ')} ({available.min_cm:.0f}-{available.max_cm:.0f} cm) "
                f"clears required {req_max:.0f} cm in {available.room_or_route}."
            ),
            "available": available.to_dict(),
            "required_cm": [required_min_cm, req_max],
        }
    return {
        "verdict": "measure_required",
        "reason": (
            f"Measured interval ({available.min_cm:.0f}-{available.max_cm:.0f} cm) straddles requirement "
            f"({required_min_cm:.0f}-{req_max:.0f} cm); verify exact finished clearance on site."
        ),
        "available": available.to_dict(),
        "required_cm": [required_min_cm, req_max],
    }


def make_sample_efh_1978_prior() -> Dict[str, Any]:
    """Sample pre-visit building prior preset (explicitly marked demo data) for tests and walkthroughs."""
    return {
        "is_sample_demo_data": True,
        "building_id": "sample_efh_1978",
        "crm_prior": {
            "construction_year": 1978,
            "living_area_sqm": 140,
            "dwelling_units": 2,
            "heating_fuel_prior": "oil",
            "source_label": "Pre-visit CRM intake (unverified)",
        },
        "floorplan_prior": {
            "plan_year": 1978,
            "scale_verified": True,
            "rooms": {
                "heating_room": {
                    "label": "Basement Boiler Room",
                    "nominal_ceiling_cm": 225,
                    "nominal_doorway_cm": 90,
                }
            },
            "source_label": "1978 floorplan PDF (nominal prior)",
        },
        "geospatial_prior": {
            "provider": "LoD2_Zensus_prep_only",
            "roof_azimuth_deg": 185,
            "zensus_era_mode": "1949-1978",
            "prep_only": True,
        },
    }


def normalize_building_context(raw: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Sanitize untrusted pre-visit building/floorplan/CRM/geospatial payload into a read-only prior bundle."""
    if not raw or not isinstance(raw, dict):
        return None
    crm = dict(raw.get("crm_prior") or {}) if isinstance(raw.get("crm_prior"), dict) else {}
    fp = dict(raw.get("floorplan_prior") or {}) if isinstance(raw.get("floorplan_prior"), dict) else {}
    geo = dict(raw.get("geospatial_prior") or {}) if isinstance(raw.get("geospatial_prior"), dict) else {}

    # Enforce scale_verified guard: unscaled raster scans keep room labels ONLY, zero inferred dimensions!
    scale_verified = bool(fp.get("scale_verified", False))
    clean_rooms: Dict[str, Dict[str, Any]] = {}
    for room_key, rinfo in (fp.get("rooms") or {}).items():
        if not isinstance(rinfo, dict):
            continue
        entry: Dict[str, Any] = {"label": str(rinfo.get("label") or room_key)}
        if scale_verified:
            for dim_k in ("nominal_ceiling_cm", "nominal_doorway_cm", "area_sqm"):
                val = rinfo.get(dim_k)
                if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
                    entry[dim_k] = float(val)
        clean_rooms[str(room_key)] = entry

    fp_clean = {
        "plan_year": fp.get("plan_year"),
        "scale_verified": scale_verified,
        "rooms": clean_rooms,
        "source_label": str(fp.get("source_label") or "Pre-visit floorplan (nominal prior)"),
    }
    if geo:
        geo["prep_only"] = True

    return {
        "is_sample_demo_data": bool(raw.get("is_sample_demo_data", False)),
        "building_id": str(raw.get("building_id") or "previsit_site"),
        "crm_prior": crm,
        "floorplan_prior": fp_clean,
        "geospatial_prior": geo,
        "admissibility_contract": "priors_queue_quiet_checks_only_never_auto_fill_or_block",
    }


def _parse_dimension_cm(text: str, label_re: str) -> Optional[float]:
    """Parse an explicit numeric dimension with unit (cm or m) near a label in client_context_md."""
    m = re.search(
        rf"(?:{label_re})[^0-9\n]{{0,24}}(\d+(?:[.,]\d+)?)\s*(cm|m)\b",
        text,
        flags=re.IGNORECASE,
    )
    if not m:
        m = re.search(
            rf"(\d+(?:[.,]\d+)?)\s*(cm|m)\s*(?:{label_re})\b",
            text,
            flags=re.IGNORECASE,
        )
    if not m:
        return None
    val = float(m.group(1).replace(",", "."))
    unit = m.group(2).lower()
    cm = val * 100.0 if unit == "m" else val
    if cm < 30.0 or cm > 600.0:
        return None
    return round(cm, 1)


def _parse_scope_intent(
    sections: Dict[str, List[str]],
    body_lines: List[str],
) -> Tuple[List[str], List[str]]:
    """Parse explicit requested_scope and excluded_scope from client_context_md with negation handling.

    Prefers explicit intent sections ('What they want', 'Wishes', 'Goals', 'Scope', 'Project')
    so equipment mentions in '## House' (e.g. 'keeping gas boiler' or 'old roof') do not pollute
    purchasing intent; falls back to full body only when no explicit intent section has content.
    """
    intent_lines: List[str] = []
    for sec_key in ("what_they_want", "wishes", "goals", "scope", "project", "request", "auftrag", "wunsch"):
        if sections.get(sec_key):
            intent_lines.extend(sections[sec_key])
    scope_text = "\n".join(intent_lines if intent_lines else body_lines).lower()
    if not scope_text.strip():
        return [], []

    excluded_scope: List[str] = []
    # Explicit exclusions (English + German); note 'keeping existing gas boiler' alone is compatible
    # with a hybrid heat pump and therefore does NOT exclude heat_pump without an explicit negative.
    neg_pv_re = re.compile(
        r"\b(?:no|without|not\s+(?:wanting|looking\s+for|planning|installing)|don['’]t\s+(?:need|want)|kein[en]?|ohne)\s+"
        r"(?:solar\s+)?(?:pv|photovoltaik|photovoltaic|solar(?:\s+panels?|\s+system|\s+modules?)?|panels?|roof\s+modules?)\b"
        r"|\b(?:nothing\s+(?:goes\s+)?on\s+(?:any\s+)?roof|nichts\s+aufs\s+dach)\b"
        r"|\b(?:pv|photovoltaik|solar(?:anlage|module)?)\s+(?:ist\s+|wird\s+)?(?:gestrichen|entfällt|entfaellt|nicht\s+geplant)\b"
        r"|\b(?:air[- ]to[- ]water\s+|air[- ]source\s+)?(?:heat\s*pump|wärmepumpe|waermepumpe)\s+only\b"
        r"|\bonly\s+(?:a\s+|an\s+|the\s+)?(?:air[- ]to[- ]water\s+|air[- ]source\s+)?(?:heat\s*pump|wärmepumpe|waermepumpe|heating(?:\s+gets\s+replaced)?)\b"
        r"|\bnur\s+(?:eine\s+|die\s+)?(?:wärmepumpe|waermepumpe|heizung)\b"
    )
    neg_hp_explicit_re = re.compile(
        r"\b(?:no|without|not\s+(?:wanting|looking\s+for|planning|installing)|don['’]t\s+(?:need|want)|kein[en]?|ohne)\s+"
        r"(?:a\s+|an\s+|eine\s+)?(?:air[- ]to[- ]water\s+|air[- ]source\s+)?(?:heat\s*pump|wärmepumpe|waermepumpe)\b"
        r"|\b(?:heat\s*pump|heating|wärmepumpe|waermepumpe|heizung)[^.\n]{0,40}\b(?:gestrichen|entfällt|entfaellt|cancelled|canceled|not\s+part\s+of|nicht\s+teil|bleibt\s+bestehen)\b"
        r"|\b(?:pv|photovoltaik|solar(?:\s+pv)?)(?:\s*(?:\+|and|with|und|,)\s*"
        r"(?:[\d.,]+\s*kwh\s+|[\d.,]+\s*kw\s+|ev\s+|car\s+)?(?:system|battery(?:\s+storage)?|storage|speicher|wallbox|ev\s+charger|charger))*\s+only\b"
        r"|\bnur\s+(?:pv|solar|photovoltaik)\b"
    )
    neg_hp_indirect_re = re.compile(
        r"\bnot\s+replacing\s+(?:the\s+|existing\s+|our\s+)?(?:heating(?:\s+system)?|boiler)\b"
        r"|\b(?:gastherme|gasheizung|ölheizung|heizung)\s+bleibt\b"
    )
    neg_batt_re = re.compile(
        r"\b(?:no|without|don['’]t\s+(?:need|want)|kein[en]?|ohne)\s+(?:battery(?:\s+storage)?|storage|speicher)\b"
    )
    neg_wb_re = re.compile(
        r"\b(?:no|without|don['’]t\s+(?:need|want)|kein[en]?|ohne)\s+(?:wallbox|ev\s+charger|car\s+charger)\b"
    )

    # Strip negated clauses before scanning positive requested_scope so 'no PV, no battery' never adds PV or battery
    positive_text = re.sub(
        r"\b(?:no|without|not\s+(?:wanting|looking\s+for|planning|installing|replacing)|don['’]t\s+(?:need|want)|kein[en]?|ohne)\s+[^.,;\n]{0,60}",
        " ",
        scope_text,
    )
    positive_text = re.sub(
        r"[^.\n]{0,45}\b(?:gestrichen|entfällt|entfaellt|cancelled|canceled|not\s+part\s+of|nicht\s+teil)\b[^.\n]{0,20}",
        " ",
        positive_text,
    )
    pos_hp_present = bool(
        re.search(
            r"\b(?:heat\s*pump|air[- ]source\s+(?:unit|heating)|air[- ]to[- ]water|wärmepumpe|waermepumpe|luft[- ]wasser)\b"
            r"|\b(?:verdichter.{0,45}außenluft|wärme\s+aus\s+der\s+außenluft)\b",
            positive_text,
        )
    )

    if neg_pv_re.search(scope_text):
        excluded_scope.append("pv")
    # 'not replacing our boiler' excludes HP ONLY when a heat pump is NOT positively requested
    # (so 'Hybrid heat pump, not replacing our boiler' keeps heat_pump active!)
    if neg_hp_explicit_re.search(scope_text) or (neg_hp_indirect_re.search(scope_text) and not pos_hp_present):
        excluded_scope.append("heat_pump")
    if neg_batt_re.search(scope_text):
        excluded_scope.append("battery")
    if neg_wb_re.search(scope_text):
        excluded_scope.append("wallbox")

    requested_scope: List[str] = []
    if "pv" not in excluded_scope and re.search(
        r"\b(?:pv|solar|photovoltaik|photovoltaic|solarmodule|dachstrom|panels?|eigenen\s+strom\s+erzeugen|überschuss\s+einspeisen)\b"
        r"|\bmodules?\s+on\s+(?:the\s+)?roof\b",
        positive_text,
    ):
        requested_scope.append("pv")
    if "heat_pump" not in excluded_scope and pos_hp_present:
        requested_scope.append("heat_pump")
    if "wallbox" not in excluded_scope and re.search(r"\b(?:wallbox|ev\s+charger|car\s+charger|elektroauto)\b", positive_text):
        requested_scope.append("wallbox")
    if "battery" not in excluded_scope and re.search(r"\b(?:battery|storage|speicher|batteriespeicher)\b", positive_text):
        requested_scope.append("battery")

    return requested_scope, excluded_scope


def parse_client_context_md(markdown_text: Optional[str]) -> Optional[Dict[str, Any]]:
    """Deterministically parse Samo's iOS `context.md` (`client_context_md`) into a Scope 2 prior bundle.

    Respects Council #21 / GPT-6.2 Astra admissibility rules:
    - Blank template headings with no body content return None (zero noise).
    - Extracted values ONLY feed quiet inspection_cues and non-blocking audit_discrepancies.
    - NEVER auto-fills checklist fields, NEVER emits PASS, NEVER blocks handoff or vibrates.
    """
    if not markdown_text or not isinstance(markdown_text, str):
        return None

    sections: Dict[str, List[str]] = {}
    current_sec = "general"
    body_lines: List[str] = []

    for raw_line in markdown_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#"):
            sec_title = line.lstrip("#").strip().lower()
            current_sec = re.sub(r"[^a-z0-9]+", "_", sec_title).strip("_") or "general"
            continue
        cleaned = re.sub(r"^[-*•]\s+", "", line).strip()
        if not cleaned:
            continue
        sections.setdefault(current_sec, []).append(cleaned)
        body_lines.append(cleaned)

    if not body_lines:
        return None

    full_text = "\n".join(body_lines)
    low_text = full_text.lower()

    crm: Dict[str, Any] = {
        "source_label": "Client context note (context.md)",
        "client_context_sections": {k: v[:10] for k, v in sections.items()},
        "raw_client_context_md": markdown_text.strip()[:4000],
    }

    # 1. Construction year (pre-1993 roof inspection cue)
    m_yr = re.search(
        r"\b(?:built|baujahr|year\s+built|constructed|erichtet|errichtet|house\s+from|haus\s+aus)\D{0,12}((?:18|19|20)\d{2})\b",
        full_text,
        flags=re.IGNORECASE,
    )
    if not m_yr:
        m_yr = re.search(
            r"\b((?:18|19|20)\d{2})\s+(?:house|building|home|efh|zfh|einfamilienhaus|zweifamilienhaus|build)\b",
            full_text,
            flags=re.IGNORECASE,
        )
    if m_yr:
        yr = int(m_yr.group(1))
        if 1850 <= yr <= 2026:
            crm["construction_year"] = yr

    m_area = re.search(r"\b(\d{2,4})\s*(?:m2|m²|sqm|qm)\b", low_text)
    if m_area:
        crm["living_area_sqm"] = int(m_area.group(1))

    # 2. Dwelling units (2+ units -> quiet cue to check for second meter cabinet)
    m_units = re.search(
        r"\b([2-9])\s*(?:dwelling\s+units?|apartments?|flats?|units?|wohneinheiten?|familien)\b",
        low_text,
    )
    if m_units:
        crm["dwelling_units"] = int(m_units.group(1))
    elif re.search(
        r"\b(?:two[- ]family|zweifamilienhaus|granny\s+flat|einliegerwohnung|attic\s+(?:apartment|flat)|separate\s+meter|second\s+meter)\b",
        low_text,
    ):
        crm["dwelling_units"] = 2

    # 3. Existing heating fuel prior (non-blocking drift check only)
    if re.search(r"\b(?:oil\s+(?:boiler|heater|heating|tank)|heating\s+oil|ölheizung|oelheizung|ölkessel)\b", low_text):
        crm["heating_fuel_prior"] = "oil"
    elif re.search(r"\b(?:gas\s+(?:boiler|heater|heating)|gasheizung|gaskessel)\b", low_text):
        crm["heating_fuel_prior"] = "gas"
    elif re.search(r"\b(?:night\s+storage|nachtspeicher|electric\s+heating)\b", low_text):
        crm["heating_fuel_prior"] = "electric"

    # 4. Requested and explicitly excluded installation scope (negation-aware, intent-section first)
    requested_scope, excluded_scope = _parse_scope_intent(sections, body_lines)
    if requested_scope:
        crm["requested_scope"] = requested_scope
    if excluded_scope:
        crm["excluded_scope"] = excluded_scope

    # 5. Watch-out notes from "## Watch out for" (or similar heading)
    watch_items: List[str] = []
    for sec_key, sec_lines in sections.items():
        if "watch" in sec_key or "risk" in sec_key or "caution" in sec_key or "achtung" in sec_key:
            for item in sec_lines:
                clipped = item[:220].strip()
                if clipped and clipped not in watch_items:
                    watch_items.append(clipped)
    if watch_items:
        crm["watch_out_items"] = watch_items[:8]

    # 6. Optional explicit nominal dimensions typed in notes (requires explicit cm or m unit)
    nom_ceil = _parse_dimension_cm(full_text, r"ceiling(?:\s+height)?|deckenhöhe|deckenhoehe|headroom")
    nom_door = _parse_dimension_cm(full_text, r"door(?:way)?(?:\s+width)?|passage|corridor|tür(?:breite)?|tuer(?:breite)?")
    fp: Dict[str, Any] = {
        "plan_year": crm.get("construction_year"),
        "scale_verified": False,
        "rooms": {},
        "source_label": "Client context note (context.md nominal prior)",
    }
    if nom_ceil is not None or nom_door is not None:
        room_entry: Dict[str, Any] = {"label": "Noted Room / Route"}
        if nom_ceil is not None:
            room_entry["nominal_ceiling_cm"] = nom_ceil
        if nom_door is not None:
            room_entry["nominal_doorway_cm"] = nom_door
        fp["scale_verified"] = True
        fp["rooms"] = {"heating_room": room_entry}

    return normalize_building_context(
        {
            "is_sample_demo_data": False,
            "building_id": "client_context_md",
            "crm_prior": crm,
            "floorplan_prior": fp,
            "geospatial_prior": {},
        }
    )


def merge_building_contexts(
    existing: Optional[Dict[str, Any]],
    incoming_md_ctx: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Merge parsed `client_context_md` priors into existing `building_context` non-destructively."""
    if incoming_md_ctx is None:
        if existing and existing.get("building_id") == "client_context_md":
            return None
        if existing and isinstance(existing.get("crm_prior"), dict):
            cleaned = dict(existing)
            crm_clean = dict(existing["crm_prior"])
            crm_clean.pop("client_context_sections", None)
            crm_clean.pop("watch_out_items", None)
            cleaned["crm_prior"] = crm_clean
            return normalize_building_context(cleaned)
        return existing

    if existing is None or existing.get("building_id") == "client_context_md":
        return normalize_building_context(incoming_md_ctx)

    merged = {
        "is_sample_demo_data": existing.get("is_sample_demo_data", False),
        "building_id": existing.get("building_id") or "previsit_site",
        "crm_prior": dict(existing.get("crm_prior") or {}),
        "floorplan_prior": dict(existing.get("floorplan_prior") or {}),
        "geospatial_prior": dict(existing.get("geospatial_prior") or {}),
    }
    in_crm = incoming_md_ctx.get("crm_prior") or {}
    # Always refresh live client_context_md sections, watch-out items, scope intent, and raw markdown
    for k in ("client_context_sections", "watch_out_items", "requested_scope", "excluded_scope", "raw_client_context_md"):
        if k in in_crm:
            merged["crm_prior"][k] = in_crm[k]
        else:
            merged["crm_prior"].pop(k, None)
    # Fill missing CRM priors from client_context_md without clobbering structured CRM records
    for k in ("construction_year", "dwelling_units", "heating_fuel_prior"):
        if k in in_crm and k not in merged["crm_prior"]:
            merged["crm_prior"][k] = in_crm[k]

    # Only adopt nominal floorplan dimensions from client_context_md if no verified floorplan already exists
    in_fp = incoming_md_ctx.get("floorplan_prior") or {}
    if not merged["floorplan_prior"].get("scale_verified") and in_fp.get("scale_verified"):
        merged["floorplan_prior"] = dict(in_fp)

    return normalize_building_context(merged)


def evaluate_building_priors(
    building_context: Optional[Dict[str, Any]],
    *,
    measured_ceiling_cm: Optional[Tuple[float, float]] = None,
    measured_doorway_cm: Optional[Tuple[float, float]] = None,
    selected_tank_height_cm: int = 210,
    min_doorway_cm: int = 74,
    observed_fuel: Optional[str] = None,
    observed_meter_count: int = 0,
    has_roof_photo: bool = False,
    has_hak_photo: bool = False,
) -> Dict[str, Any]:
    """Produce quiet inspection_cues[] and non-blocking audit_discrepancies[] from Scope 2 priors.

    GUARANTEES:
    - NEVER returns auto-filled checklist values or PASS verdicts.
    - NEVER returns blocking conflicts or haptic alerts.
    - Geospatial priors produce ZERO cues and ZERO discrepancies (prep-only silent).
    - Stale floorplan/CRM differing from site measurements produces non-blocking audit drift ONLY.
    """
    ctx = normalize_building_context(building_context)
    if ctx is None:
        return {
            "active": False,
            "inspection_cues": [],
            "audit_discrepancies": [],
            "geospatial_prep_only": {},
        }

    cues: List[Dict[str, Any]] = []
    drift_notes: List[Dict[str, Any]] = []
    crm = ctx.get("crm_prior") or {}
    fp = ctx.get("floorplan_prior") or {}
    geo = ctx.get("geospatial_prior") or {}

    # 1. Floorplan room nominal dimensions -> quiet 'measure this' cues (or non-blocking drift if measured!)
    rooms = fp.get("rooms") or {}
    scale_verified = bool(fp.get("scale_verified", False))
    for room_key, rinfo in rooms.items():
        rlabel = rinfo.get("label") or room_key
        nom_ceil = rinfo.get("nominal_ceiling_cm") if scale_verified else None
        nom_door = rinfo.get("nominal_doorway_cm") if scale_verified else None

        if nom_ceil is not None:
            if measured_ceiling_cm is None:
                cues.append(
                    {
                        "cue_id": f"prior_measure_ceiling:{room_key}",
                        "source_class": "floorplan_prior",
                        "priority": "quiet",
                        "vibrate": False,
                        "blocks_handoff": False,
                        "action": "measure_on_site",
                        "target_field": "ceiling_height_cm",
                        "room": room_key,
                        "text": (
                            f"Pre-visit plan ({fp.get('plan_year') or 'undated'}) lists {nom_ceil:.0f} cm nominal ceiling "
                            f"in {rlabel} (selected tank: {selected_tank_height_cm} cm). Measure finished ceiling height on site."
                        ),
                    }
                )
            else:
                m_lo, m_hi = measured_ceiling_cm
                m_mid = (m_lo + m_hi) / 2.0
                if abs(m_mid - nom_ceil) >= 5.0:
                    drift_notes.append(
                        {
                            "kind": "as_built_vs_floorplan_drift",
                            "blocking": False,
                            "field": "ceiling_height_cm",
                            "room": room_key,
                            "prior_value_cm": nom_ceil,
                            "measured_interval_cm": [m_lo, m_hi],
                            "note": (
                                f"Audit note (non-blocking): pre-visit floorplan listed {nom_ceil:.0f} cm nominal ceiling "
                                f"in {rlabel}, while site measurement is {m_lo:.0f}-{m_hi:.0f} cm. Site measurement governs."
                            ),
                        }
                    )

        if nom_door is not None:
            if measured_doorway_cm is None:
                cues.append(
                    {
                        "cue_id": f"prior_measure_doorway:{room_key}",
                        "source_class": "floorplan_prior",
                        "priority": "quiet",
                        "vibrate": False,
                        "blocks_handoff": False,
                        "action": "measure_on_site",
                        "target_field": "doorway_width_cm",
                        "room": room_key,
                        "text": (
                            f"Pre-visit plan lists {nom_door:.0f} cm nominal doorway for {rlabel} "
                            f"(firm minimum: {min_doorway_cm} cm). Measure clear finished doorway width on site."
                        ),
                    }
                )
            else:
                d_lo, d_hi = measured_doorway_cm
                d_mid = (d_lo + d_hi) / 2.0
                if abs(d_mid - nom_door) >= 5.0:
                    drift_notes.append(
                        {
                            "kind": "as_built_vs_floorplan_drift",
                            "blocking": False,
                            "field": "doorway_width_cm",
                            "room": room_key,
                            "prior_value_cm": nom_door,
                            "measured_interval_cm": [d_lo, d_hi],
                            "note": (
                                f"Audit note (non-blocking): pre-visit floorplan listed {nom_door:.0f} cm nominal doorway "
                                f"for {rlabel}, while site measurement is {d_lo:.0f}-{d_hi:.0f} cm. Site measurement governs."
                            ),
                        }
                    )

    # 2. CRM priors -> quiet inspection cues ONLY (never asbestos finding, never proves 2nd meter)
    build_year = crm.get("construction_year")
    if isinstance(build_year, int) and build_year <= 1993 and not has_roof_photo:
        cues.append(
            {
                "cue_id": "prior_check_roof_material",
                "source_class": "crm_prior",
                "priority": "quiet",
                "vibrate": False,
                "blocks_handoff": False,
                "action": "capture_target",
                "target_field": "roof_covering",
                "text": (
                    f"Pre-visit CRM notes build year {build_year} (pre-1993): capture a clear roof covering photo "
                    "(this is an inspection cue only, not an asbestos finding)."
                ),
            }
        )

    dwellings = crm.get("dwelling_units")
    if isinstance(dwellings, int) and dwellings >= 2 and observed_meter_count < 2:
        cues.append(
            {
                "cue_id": "prior_check_second_meter",
                "source_class": "crm_prior",
                "priority": "quiet",
                "vibrate": False,
                "blocks_handoff": False,
                "action": "capture_target",
                "target_field": "meter_cabinet",
                "text": (
                    f"Pre-visit CRM lists {dwellings} dwelling units: check whether a second meter cabinet exists "
                    "(e.g. attic or hallway) and photograph each meter separately."
                ),
            }
        )

    crm_fuel = str(crm.get("heating_fuel_prior") or "").strip().lower()
    obs_fuel = str(observed_fuel or "").strip().lower()
    if crm_fuel and obs_fuel and crm_fuel != obs_fuel:
        drift_notes.append(
            {
                "kind": "crm_vs_site_drift",
                "blocking": False,
                "field": "heating_fuel",
                "prior_value": crm_fuel,
                "site_value": obs_fuel,
                "note": (
                    f"Audit note (non-blocking): pre-visit CRM listed '{crm_fuel}' heating, "
                    f"while site evidence indicates '{obs_fuel}'. Verify heating nameplate & commissioning record."
                ),
            }
        )

    # 3. Client context.md requested scope & watch-out cues (strictly quiet, never auto-fill or block)
    req_scope = set(crm.get("requested_scope") or [])
    if "wallbox" in req_scope and (req_scope & {"heat_pump", "pv"}) and not has_hak_photo:
        cues.append(
            {
                "cue_id": "prior_check_hak_wallbox",
                "source_class": "client_context_md",
                "priority": "quiet",
                "vibrate": False,
                "blocks_handoff": False,
                "action": "capture_target",
                "target_field": "hak_connection_box",
                "text": (
                    "Client note requests a wallbox alongside PV/heat pump: capture a clear photo of the closed "
                    "house connection box (HAK) and main fuse rating."
                ),
            }
        )

    has_door_cue = any(c.get("target_field") == "doorway_width_cm" for c in cues)
    if "battery" in req_scope and measured_doorway_cm is None and not has_door_cue:
        cues.append(
            {
                "cue_id": "prior_check_battery_route",
                "source_class": "client_context_md",
                "priority": "quiet",
                "vibrate": False,
                "blocks_handoff": False,
                "action": "measure_on_site",
                "target_field": "doorway_width_cm",
                "text": (
                    "Client note requests battery storage: capture the installation wall and note the narrowest "
                    "doorway/carry passage width."
                ),
            }
        )

    watch_out_items = crm.get("watch_out_items") or []
    for idx_w, wtext in enumerate(watch_out_items):
        cues.append(
            {
                "cue_id": f"client_context_watch_out:{idx_w + 1}",
                "source_class": "client_context_md",
                "priority": "quiet",
                "vibrate": False,
                "blocks_handoff": False,
                "action": "verify_on_site",
                "target_field": "client_context_note",
                "text": f"Client note (watch out): {wtext}",
            }
        )

    return {
        "active": True,
        "building_id": ctx["building_id"],
        "is_sample_demo_data": ctx["is_sample_demo_data"],
        "scale_verified": scale_verified,
        "client_context_active": bool(crm.get("client_context_sections")),
        "watch_out_count": len(watch_out_items),
        "inspection_cues": cues,
        "audit_discrepancies": drift_notes,
        "geospatial_prep_only": geo,  # Strictly silent background
    }
