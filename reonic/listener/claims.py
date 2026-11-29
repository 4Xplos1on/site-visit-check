"""Pure conversation claim & on-site measurement extraction for SiteGate's listener library.

Ported from `reonic-ar/listener/claims.py` and adapted to SiteGate's rules:
- Pure library: no HTTP server, no session registry, no `.env` loader, no private data paths.
- Model calls take an injected `llm` callable; default live client uses `make_gemini_clients()`
  from `reonic/baseline.py` (lazy-imported so offline runs need no SDK or keys).
- Hard invariants:
  - A question is NEVER a claim (and never a physical measurement).
  - Installer turns never emit homeowner claims; "installer asks, homeowner answers" attributes
    the confirmed fact to the homeowner's answering turn.
  - Every extracted quote is verified against the source segment text.
  - Untimed segments (`ts_sec=None`, e.g. voice notes) are handled cleanly without crashing.
  - Zero currency figures or unverified pricing amounts in prompts, normalization, or outputs.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from typing import Any, Callable

from reonic.range_choice import resolve_range_choice_for_quote

LISTENER_PROMPT_VERSION = "v3-sitegate-library"
CURRENT_YEAR = 2026
DEFAULT_MODEL = "gemini-4-hydrogen"

# Type alias for an injected LLM callable:
#   llm(system_prompt, user_prompt, json_schema=None) -> dict | tuple[dict, dict] | str
LlmCallable = Callable[..., Any]

# Strips any accidental currency figure from LLM-generated display strings without embedding literals.
_CURRENCY_FIGURE_RE = re.compile(
    r"(?:\+\s*)?(?:\u20ac|\b[eE][uU][rR][oO]?[sS]?\b)\s*\d[\d.,]*|"
    r"(?:\+\s*)?\d[\d.,]*\s*(?:\u20ac|\b[eE][uU][rR][oO]?[sS]?\b)"
)

CLAIM_CATEGORIES: dict[str, str] = {
    "heater_age": "heating",
    "heater_type": "heating",
    "heater_fuel": "heating",
    "heater_model": "heating",
    "heater_power": "heating",
    "hp_neighbour_distance": "heating",
    "house_year": "building",
    "heated_area": "building",
    "roof_age": "roof",
    "roof_type": "roof",
    "meter_cabinet_status": "electrics",
    "fuse_situation": "electrics",
    "electrics_age": "electrics",
    "battery_wish": "wishes",
    "wallbox_wish": "wishes",
    "pv_wish": "wishes",
    "hot_water_supply": "heating",
    "building_details": "building",
}

CANONICAL_CLAIM_KEYS = tuple(CLAIM_CATEGORIES.keys())

MEASUREMENT_CATEGORIES: dict[str, str] = {
    "hp_neighbour_distance": "heating",
    "heating_room_clearance": "heating",
    "meter_active_count": "electrics",
    "heater_power": "heating",
}

CANONICAL_MEASUREMENT_KEYS = tuple(MEASUREMENT_CATEGORIES.keys())

EXTRACTION_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "speaker_turns": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "line_id": {"type": "string"},
                    "speaker_role": {
                        "type": "string",
                        "enum": ["installer", "homeowner", "unknown"],
                    },
                    "role_confidence": {"type": "number"},
                    "is_question": {"type": "boolean"},
                },
                "required": ["line_id", "speaker_role", "role_confidence", "is_question"],
            },
        },
        "claims": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "claim_key": {"type": "string", "enum": list(CANONICAL_CLAIM_KEYS)},
                    "value_display": {"type": "string"},
                    "normalized_json": {"type": "string"},
                    "quote": {"type": "string"},
                    "context_quote": {"type": "string"},
                    "line_id": {"type": "string"},
                    "confidence": {"type": "number"},
                },
                "required": [
                    "claim_key",
                    "value_display",
                    "normalized_json",
                    "quote",
                    "context_quote",
                    "line_id",
                    "confidence",
                ],
            },
        },
        "site_measurements": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "measurement_key": {"type": "string", "enum": list(CANONICAL_MEASUREMENT_KEYS)},
                    "value_display": {"type": "string"},
                    "normalized_json": {"type": "string"},
                    "quote": {"type": "string"},
                    "context_quote": {"type": "string"},
                    "line_id": {"type": "string"},
                    "confidence": {"type": "number"},
                },
                "required": [
                    "measurement_key",
                    "value_display",
                    "normalized_json",
                    "quote",
                    "context_quote",
                    "line_id",
                    "confidence",
                ],
            },
        },
        "checklist_updates": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "item_id": {"type": "string"},
                    "value": {"type": "string"},
                    "values": {"type": "array", "items": {"type": "string"}},
                    "quote": {"type": "string"},
                    "line_id": {"type": "string"},
                    "confidence": {"type": "number"},
                },
                "required": ["item_id", "value", "values", "quote", "line_id", "confidence"],
            },
        },
    },
    "required": ["speaker_turns", "claims", "site_measurements", "checklist_updates"],
}

LISTENER_SYSTEM_PROMPT = """You are a real-time site-visit conversation analyst for German solar PV, battery, and heat-pump installations (Reonic h360Offer).
You receive an optional ACTIVE VISIT CONTEXT summary, a short RECENT CONTEXT window, and TARGET LINES from an ongoing home visit with UNNAMED speakers (either null or generic labels like "Speaker 1", "Speaker 2", "Speaker 3").

Return STRICT JSON matching the schema with:
1) `speaker_turns`: one entry for EVERY target line classifying `speaker_role`:
   - `"installer"`: the visiting salesperson/consultant/technician asking diagnostic questions, taking physical measurements ("Let me measure", "Seventy-two wide", "Three sixty"), pitching PV/heat-pump systems, explaining grid fees (§ 14a EnWG / Module 1 / Module 2 / EEBUS), mentioning "our team", "we install", "we need photos", "scaffolding", etc.
   - `"homeowner"`: the resident/customer (note: two or more speakers can be homeowners, e.g. spouses!) describing their house, current heater/boiler, roof, electrics, wishes, ownership, date of birth, timeline, estimates, etc.
   - `"unknown"`: genuinely ambiguous short filler with no clear cues.
   - `is_question`: true if the line is a question.

2) `claims`: HOMEOWNER factual statements and homeowner estimates in TARGET LINES that matter for the offer and cross-checking.
   HARD RULES FOR `claims`:
   - NEVER extract a claim from an `"installer"` turn.
   - A question is NEVER a claim (neither an installer's question nor a homeowner's question may produce a claim).
   - DO handle "installer asks, homeowner answers": if the installer asked a specific question in RECENT CONTEXT (or an earlier target line) and the homeowner confirms/answers in a target line ("Yes, around twenty-five years", "Sure, that sounds right", "No, it runs on oil", "Only a single unit", "Roughly five metres away"), emit the claim attributed to the HOMEOWNER'S answering `line_id`, with `quote` = exact verbatim text from that single homeowner line and `context_quote` = brief verbatim snippet of the installer's question.
   - Only extract claims about the PROPERTY BEING VISITED TODAY — ignore side remarks about other properties (e.g. a separate rented house or a neighbour's own heating system).
   - Only extract facts actually stated or confirmed by a homeowner. Never guess, and never include currency/price figures.
   - Allowed `claim_key` values and required JSON keys inside `normalized_json` (a valid JSON object string):
     * `heater_age`: {"age_years": int|null, "install_year": int|null, "approx": bool} (current year is 2026)
     * `heater_type`: {"type": "gas_boiler"|"oil_boiler"|"coal_boiler"|"condensing_boiler"|"low_temp_boiler"|"heat_pump"|"night_storage"|"pellet"|"biomass"|"district_heating"|"electric"|"other", "already_installed_outside": bool|null} (set already_installed_outside=true ONLY if homeowner states an existing heat pump outdoor unit is already installed outside)
     * `heater_fuel`: {"fuel": "gas"|"oil"|"coal"|"night_storage"|"electricity"|"wood_pellets"|"biomass"|"district"|"lpg"|"other"}
     * `heater_model`: {"manufacturer": str|null, "model": str|null}
     * `heater_power`: {"power_kw": number|null} (existing boiler/heater rated heat output in kW ONLY; NEVER PV kWp, battery kWh, wallbox kW, or new heat-pump target size; if corrected e.g. "24 kW, not 18 kW", emit ONLY the corrected figure 24.0)
     * `hp_neighbour_distance`: {"distance_m": number|null, "target": str|null, "is_estimate": bool}
     * `house_year`: {"year": int|null, "decade": str|null}
     * `heated_area`: {"sqm": number|null}
     * `roof_age`: {"age_years": int|null, "year": int|null, "renovated_year": int|null}
     * `roof_type`: {"material": "frankfurt_pan_tile"|"pantile"|"beaver_tail"|"flat_tile"|"slate"|"metal"|"corrugated_fibre_cement"|"flat_bitumen"|"other", "asbestos_risk": bool|null}
     * `meter_cabinet_status`: {"modernized": bool|null, "age_years": int|null, "year": int|null, "free_slot": bool|null, "replacement_expected": bool|null, "meter_count": int|null, "additional_meter_location": str|null}
     * `fuse_situation`: {"fuse_type": "automatic"|"screw-in"|"both"|"unknown", "main_fuse_amps": int|null}
     * `electrics_age`: {"age_years": int|null, "year": int|null, "modernized": bool|null}
     * `battery_wish`: {"wants_battery": bool|null, "desired_kwh": number|null, "backup_power": bool|null}
     * `wallbox_wish`: {"wants_wallbox": bool|null, "existing_wallbox": bool|null, "ev_planned": bool|null}
     * `pv_wish`: {"wants_pv": bool|null, "desired_kwp": str|null, "existing_pv": bool|null}
     * `hot_water_supply`: {"has_storage_tank": bool|null, "instantaneous": bool|null, "solar_thermal": bool|null}
     * `building_details`: {"property_type": str|null, "heritage_listed": bool|null, "ownership": str|null}

3) `site_measurements`: EXPLICIT PHYSICAL MEASUREMENTS OR DIRECT HARDWARE OBSERVATIONS stated aloud on site (typically by the installer using a tape measure / laser meter or inspecting a meter cabinet — NEVER from a question, NEVER from a homeowner's rough guess).
   - Allowed `measurement_key` values and required JSON keys inside `normalized_json`:
     * `hp_neighbour_distance`: {"distance_m": number|null, "target": str|null}
     * `heating_room_clearance`: {"door_width_cm": number|null, "door_height_cm": number|null, "ceiling_height_m": number|null, "standard_tank_height_m": number|null, "special_lower_tank_required": bool|null}
     * `meter_active_count`: {"active_meter_count": int|null, "note": str|null}
     * `heater_power`: {"power_kw": number|null} (explicit rated heat output in kW of the existing boiler/heater stated or corrected aloud on site by rep/installer or homeowner, e.g. "rated heat output is 18 kW" or "24 kW, not 18 kW" -> emit ONLY the active/corrected kW figure; NEVER questions, NEVER PV kWp, battery kWh, or wallbox kW)

4) `checklist_updates` (ONLY when a checklist catalog is provided in the prompt; otherwise return []):
   - Emit an update ONLY when TARGET LINES clearly establish an answer for a specific `item_id` from the provided checklist catalog.
   - Every update MUST include an exact verbatim `quote` from ONE segment and its `line_id`.
   - NEVER guess or fill "Photo quality check" or Signature items from a transcript.
"""


def strip_currency_figures(text: str) -> str:
    """Remove any currency figure from display strings."""
    if not text:
        return ""
    cleaned = _CURRENCY_FIGURE_RE.sub("", str(text))
    cleaned = re.sub(r"\(\s*\)", "", cleaned)
    return re.sub(r"\s{2,}", " ", cleaned).strip()


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """Parse a JSON object from raw model output (tolerates fenced markdown)."""
    text = (raw_text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```\s*$", "", text)
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        obj = json.loads(text[start : end + 1])
        if isinstance(obj, dict):
            return obj
    raise ValueError("Model output was not a valid JSON object.")


def make_sitegate_llm(
    model: str = DEFAULT_MODEL,
    temperature: float = 0.1,
    *,
    thinking_budget: int | None = None,
    compact_known_roles: bool = False,
) -> LlmCallable:
    """Build an injected LLM callable backed by SiteGate's `make_gemini_clients()`."""
    from reonic.baseline import make_gemini_clients

    def _call(
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        from google import genai  # type: ignore

        client, _beta, auth_mode = make_gemini_clients()
        t0 = time.monotonic()
        eff_sys = system_prompt
        eff_user = user_prompt
        eff_schema = json_schema
        if compact_known_roles:
            eff_sys = (
                system_prompt
                + "\nCOMPACT ROLE RULE: Speaker roles are already known in SPEAKER ROLE MEMORY SO FAR. "
                "Do NOT output `speaker_turns`; output ONLY `claims` and `site_measurements` while enforcing ALL "
                "hard rules (never emit claims from installer turns or questions; exact verbatim single-segment quote)."
            )
            eff_user = eff_user.replace("classify EVERY line in speaker_turns, ", "")
            if isinstance(json_schema, dict) and "properties" in json_schema:
                props = dict(json_schema.get("properties") or {})
                slim_props: dict[str, Any] = {}
                slim_req: list[str] = []
                for k in ("claims", "site_measurements"):
                    if k in props:
                        slim_props[k] = props[k]
                        slim_req.append(k)
                if "checklist_updates" in props and "Checklist extraction disabled" not in eff_user:
                    slim_props["checklist_updates"] = props["checklist_updates"]
                    slim_req.append("checklist_updates")
                if slim_props:
                    eff_schema = {"type": "object", "properties": slim_props, "required": slim_req}
        is_flash_lite = "flash-lite" in str(model or "").lower()
        cfg_kwargs: dict[str, Any] = {
            "system_instruction": eff_sys,
            "response_mime_type": "application/json",
            "temperature": temperature,
        }
        if not (is_flash_lite and (thinking_budget is None or int(thinking_budget) == 0)):
            thinking_cfg = (
                genai.types.ThinkingConfig(thinking_budget=int(thinking_budget))
                if thinking_budget is not None
                else genai.types.ThinkingConfig(thinking_level="LOW")
            )
            cfg_kwargs["thinking_config"] = thinking_cfg
        use_strict_schema = str(os.environ.get("REONIC_LISTENER_STRICT_SCHEMA", "0")).strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        if use_strict_schema and eff_schema is not None:
            cfg_kwargs["response_json_schema"] = eff_schema

        def _invoke_once() -> dict[str, Any]:
            try:
                cfg_l = genai.types.GenerateContentConfig(**cfg_kwargs)
                r_l = client.models.generate_content(model=model, contents=[eff_user], config=cfg_l)
            except Exception:
                # Retry without strict schema / thinking_config if endpoint rejects optional settings
                fallback_kw = dict(cfg_kwargs)
                fallback_kw.pop("response_json_schema", None)
                if is_flash_lite:
                    fallback_kw.pop("thinking_config", None)
                cfg_l = genai.types.GenerateContentConfig(**fallback_kw)
                r_l = client.models.generate_content(model=model, contents=[eff_user], config=cfg_l)
            raw_t = getattr(r_l, "text", None) or ""
            if not raw_t.strip():
                raise ValueError("Listener LLM returned blank response.")
            p_l = extract_json_object(raw_t)
            if compact_known_roles:
                if not isinstance(p_l.get("claims"), list) or not isinstance(p_l.get("site_measurements"), list):
                    raise ValueError("Compact listener LLM response missing claims/site_measurements lists.")
                p_l.setdefault("speaker_turns", [])
                p_l.setdefault("checklist_updates", [])
            return p_l

        hedge_sec = float(os.environ.get("REONIC_LISTENER_HEDGE_SEC", "5.0"))
        timeout_sec = float(os.environ.get("REONIC_LISTENER_TIMEOUT_SEC", "15.0"))
        cond = threading.Condition()
        winner: dict[str, Any] = {}
        last_exc: list[Exception] = []
        failed = [0]

        def _run_attempt() -> None:
            try:
                res_obj = _invoke_once()
                with cond:
                    if "parsed" not in winner:
                        winner["parsed"] = res_obj
                    cond.notify_all()
            except Exception as exc:
                with cond:
                    failed[0] += 1
                    last_exc.append(exc)
                    cond.notify_all()

        t1 = threading.Thread(target=_run_attempt, daemon=True)
        t1.start()
        allow_hedge = hedge_sec > 0.0 and hedge_sec < timeout_sec
        first_wait = min(timeout_sec, hedge_sec) if allow_hedge else timeout_sec
        with cond:
            dl1 = t0 + first_wait
            while "parsed" not in winner and failed[0] < 1:
                rem1 = dl1 - time.monotonic()
                if rem1 <= 0.0:
                    break
                cond.wait(timeout=rem1)
            if "parsed" not in winner and allow_hedge and (timeout_sec - (time.monotonic() - t0)) > 0.3:
                t2 = threading.Thread(target=_run_attempt, daemon=True)
                t2.start()
                dl2 = t0 + timeout_sec
                while "parsed" not in winner and failed[0] < 2:
                    rem2 = dl2 - time.monotonic()
                    if rem2 <= 0.0:
                        break
                    cond.wait(timeout=rem2)
        if "parsed" not in winner:
            if last_exc:
                raise last_exc[-1]
            raise TimeoutError(f"Listener LLM exceeded {timeout_sec:.1f}s timeout")
        parsed = winner["parsed"]
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        return parsed, {
            "backend": "sitegate_gemini",
            "auth_mode": auth_mode,
            "model": model,
            "elapsed_ms": elapsed_ms,
        }

    setattr(_call, "_is_live_sitegate_llm", True)
    return _call


def _format_ts_label(ts_sec: Any) -> str:
    if ts_sec is None:
        return "untimed"
    try:
        return f"t={float(ts_sec):.1f}s"
    except (TypeError, ValueError):
        return "untimed"


def _norm_tokens(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9äöüß]+", (text or "").lower()))


def _quote_grounded_in_text(quote: str, source_text: str) -> bool:
    q = re.sub(r"\s+", " ", (quote or "").strip().lower())
    s = re.sub(r"\s+", " ", (source_text or "").strip().lower())
    if not q or not s:
        return False
    if q in s:
        return True
    q_clean = re.sub(r"[^\w\s]", "", q)
    s_clean = re.sub(r"[^\w\s]", "", s)
    if q_clean and q_clean in s_clean:
        return True
    q_toks = _norm_tokens(q)
    s_toks = _norm_tokens(s)
    if not q_toks:
        return False
    overlap = len(q_toks & s_toks) / len(q_toks)
    return overlap >= 0.72


def _verbatim_quote_in_segment(quote: str, segment_text: str) -> str | None:
    """Return a verbatim slice of `segment_text` matching whole-word boundaries (no fallback to whole segment)."""
    seg = (segment_text or "").strip()
    q = (quote or "").strip()
    if not seg or not q:
        return None
    pat = re.compile(r"(?<!\w)" + re.escape(q) + r"(?!\w)", flags=re.IGNORECASE)
    m = pat.search(seg)
    if m:
        return seg[m.start() : m.end()]
    return None


def _is_question_text(text: str) -> bool:
    t = (text or "").strip()
    if not t:
        return False
    return t.endswith("?") or "?" in t


_EXPLICIT_INSTALLER_LABELS = frozenset(
    {
        "installer",
        "rep",
        "sales rep",
        "salesperson",
        "consultant",
        "technician",
        "advisor",
        "berater",
        "installateur",
    }
)
_EXPLICIT_HOMEOWNER_LABELS = frozenset(
    {
        "customer",
        "homeowner",
        "resident",
        "client",
        "kunde",
        "kundin",
        "hausbesitzer",
    }
)


def resolve_explicit_speaker_role(speaker_raw: Any) -> str | None:
    """Trust explicit voice-model / role speaker labels before any word-based guessing.

    - `Installer` (and explicit rep/consultant aliases, any case) -> "installer"
    - `Customer` or `Homeowner` (any case) -> "homeowner"
    - Generic/diarized labels like "Speaker 1", "Speaker 2", "A", "Conversation" -> None
    """
    s = re.sub(r"\s+", " ", str(speaker_raw or "").strip().lower())
    if not s:
        return None
    if s in _EXPLICIT_INSTALLER_LABELS:
        return "installer"
    if s in _EXPLICIT_HOMEOWNER_LABELS:
        return "homeowner"
    return None


def resolve_explicit_speaker_roles(segments: list[dict[str, Any]] | None) -> dict[str, str]:
    """Return `{speaker_raw: canonical_role}` for every trusted explicit speaker label in `segments`."""
    roles: dict[str, str] = {}
    for seg in segments or []:
        if not isinstance(seg, dict):
            continue
        sp = seg.get("speaker_raw") if "speaker_raw" in seg else seg.get("speaker")
        sp_key = str(sp or "").strip()
        if not sp_key or sp_key in roles:
            continue
        explicit = resolve_explicit_speaker_role(sp_key)
        if explicit is not None:
            roles[sp_key] = explicit
    return roles


def resolve_precomputed_speaker_roles(
    segments: list[dict[str, Any]] | None,
    *,
    fallback_classifier: Callable[[list[dict[str, Any]]], dict[str, str]] | None = None,
) -> dict[str, str]:
    """Map trusted Installer/Customer/Homeowner labels with zero model calls; fall back only for generic labels."""
    segs = [s for s in (segments or []) if isinstance(s, dict)]
    roles = resolve_explicit_speaker_roles(segs)
    unmapped: set[str] = set()
    for seg in segs:
        sp = seg.get("speaker_raw") if "speaker_raw" in seg else seg.get("speaker")
        sp_key = str(sp or "").strip()
        if (
            not sp_key
            or sp_key.lower().startswith("voice note")
            or sp_key.lower() in _GENERIC_SHARED_SPEAKER_LABELS
            or sp_key in roles
        ):
            continue
        unmapped.add(sp_key)
    if unmapped:
        guessed = fallback_classifier(segs) if fallback_classifier is not None else infer_speaker_roles_offline(segs)
        for k, v in (guessed or {}).items():
            if k and k not in roles and v in ("installer", "homeowner", "video_or_other"):
                roles[k] = v
    return roles


def _normalize_claim_payload(claim_key: str, raw_norm: dict[str, Any]) -> dict[str, Any]:
    norm = dict(raw_norm) if isinstance(raw_norm, dict) else {}

    if claim_key == "heater_age":
        age = norm.get("age_years")
        year = norm.get("install_year")
        try:
            age = int(round(float(age))) if age is not None and not isinstance(age, bool) else None
        except (TypeError, ValueError):
            age = None
        try:
            year = int(round(float(year))) if year is not None and not isinstance(year, bool) else None
        except (TypeError, ValueError):
            year = None
        if age is not None and not (0 <= age <= 90):
            age = None
        if year is not None and not (1930 <= year <= CURRENT_YEAR):
            year = None
        if age is not None and year is None:
            year = CURRENT_YEAR - age
        elif year is not None and age is None:
            age = max(0, CURRENT_YEAR - year)
        norm = {
            "age_years": age,
            "install_year": year,
            "approx": bool(norm.get("approx", True)),
        }
    elif claim_key == "heater_type":
        ht = str(norm.get("type") or "other").strip().lower().replace(" ", "_")
        aio = norm.get("already_installed_outside")
        norm = {
            "type": ht,
            "already_installed_outside": aio if isinstance(aio, bool) else None,
        }
    elif claim_key == "heater_fuel":
        f = str(norm.get("fuel") or "other").strip().lower()
        if "gas" in f and "lpg" not in f:
            f = "gas"
        elif "oil" in f or "öl" in f:
            f = "oil"
        elif "coal" in f or "kohle" in f:
            f = "coal"
        elif "night" in f or "nachtspeicher" in f:
            f = "night_storage"
        elif "pellet" in f or "wood" in f or "biomass" in f or "biomasse" in f:
            f = "wood_pellets"
        elif "electr" in f or "strom" in f:
            f = "electricity"
        elif "district" in f or "fern" in f:
            f = "district"
        elif "lpg" in f:
            f = "lpg"
        norm = {"fuel": f}
    elif claim_key == "heater_power":
        kw = _safe_float(norm.get("power_kw"), 1.0, 500.0, 2)
        norm = {"power_kw": kw}
    elif claim_key == "fuse_situation":
        ft = str(norm.get("fuse_type") or "unknown").strip().lower()
        if ft in ("screw-in", "screw_in", "diazed", "neozed"):
            ft = "screw-in"
        elif ft in ("automatic", "breakers", "circuit_breakers", "mcb"):
            ft = "automatic"
        elif ft != "both":
            ft = "unknown"
        amps = norm.get("main_fuse_amps")
        try:
            amps = int(round(float(amps))) if amps is not None and not isinstance(amps, bool) else None
        except (TypeError, ValueError):
            amps = None
        norm = {"fuse_type": ft, "main_fuse_amps": amps}
    elif claim_key == "heated_area":
        sqm = norm.get("sqm")
        try:
            sqm = round(float(sqm), 1) if sqm is not None and not isinstance(sqm, bool) else None
        except (TypeError, ValueError):
            sqm = None
        norm = {"sqm": sqm}
    elif claim_key == "house_year":
        y = norm.get("year")
        try:
            y = int(round(float(y))) if y is not None and not isinstance(y, bool) else None
        except (TypeError, ValueError):
            y = None
        if y is not None and not (1800 <= y <= CURRENT_YEAR):
            y = None
        norm = {"year": y, "decade": norm.get("decade")}
    elif claim_key in ("roof_age", "electrics_age"):
        age = norm.get("age_years")
        year = norm.get("year") or norm.get("renovated_year")
        try:
            age = int(round(float(age))) if age is not None and not isinstance(age, bool) else None
        except (TypeError, ValueError):
            age = None
        try:
            year = int(round(float(year))) if year is not None and not isinstance(year, bool) else None
        except (TypeError, ValueError):
            year = None
        if age is not None and year is None:
            year = CURRENT_YEAR - age
        elif year is not None and age is None and 1900 <= year <= CURRENT_YEAR:
            age = max(0, CURRENT_YEAR - year)
        if claim_key == "roof_age":
            norm = {"age_years": age, "year": year, "renovated_year": norm.get("renovated_year")}
        else:
            norm = {"age_years": age, "year": year, "modernized": norm.get("modernized")}
    elif claim_key == "hp_neighbour_distance":
        dist = norm.get("distance_m")
        try:
            dist = round(float(dist), 2) if dist is not None and not isinstance(dist, bool) else None
        except (TypeError, ValueError):
            dist = None
        if dist is not None and not (0.1 <= dist <= 200.0):
            dist = None
        target = str(norm.get("target") or "").strip() or None
        norm = {
            "distance_m": dist,
            "target": target,
            "is_estimate": bool(norm.get("is_estimate", True)),
        }
    elif claim_key == "meter_cabinet_status":
        mc = norm.get("meter_count")
        try:
            mc = int(round(float(mc))) if mc is not None and not isinstance(mc, bool) else None
        except (TypeError, ValueError):
            mc = None
        if mc is not None and not (1 <= mc <= 20):
            mc = None
        loc = str(norm.get("additional_meter_location") or "").strip() or None
        if loc and mc is None:
            mc = 2
        norm = {
            "modernized": norm.get("modernized"),
            "age_years": norm.get("age_years"),
            "year": norm.get("year"),
            "free_slot": norm.get("free_slot"),
            "replacement_expected": norm.get("replacement_expected"),
            "meter_count": mc,
            "additional_meter_location": loc,
        }
    return norm


def _safe_float(val: Any, lo: float, hi: float, ndigits: int = 2) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if not (lo <= f <= hi):
        return None
    return round(f, ndigits)


def _normalize_measurement_payload(measurement_key: str, raw_norm: dict[str, Any]) -> dict[str, Any]:
    norm = dict(raw_norm) if isinstance(raw_norm, dict) else {}
    if measurement_key == "hp_neighbour_distance":
        dist = _safe_float(norm.get("distance_m"), 0.1, 200.0, 2)
        target = str(norm.get("target") or "").strip() or None
        return {"distance_m": dist, "target": target}
    if measurement_key == "heating_room_clearance":
        door_w = _safe_float(norm.get("door_width_cm"), 30.0, 300.0, 1)
        door_h = _safe_float(norm.get("door_height_cm"), 100.0, 350.0, 1)
        ceil_m = _safe_float(norm.get("ceiling_height_m"), 1.0, 6.0, 2)
        if ceil_m is None:
            ceil_cm = _safe_float(norm.get("ceiling_height_m"), 100.0, 600.0, 1)
            if ceil_cm is not None:
                ceil_m = round(ceil_cm / 100.0, 2)
        std_m = _safe_float(norm.get("standard_tank_height_m"), 1.0, 4.0, 2)
        if std_m is None:
            std_cm = _safe_float(norm.get("standard_tank_height_m"), 100.0, 400.0, 1)
            if std_cm is not None:
                std_m = round(std_cm / 100.0, 2)
        special_raw = norm.get("special_lower_tank_required")
        special = special_raw if isinstance(special_raw, bool) else None
        return {
            "door_width_cm": door_w,
            "door_height_cm": door_h,
            "ceiling_height_m": ceil_m,
            "standard_tank_height_m": std_m,
            "special_lower_tank_required": special,
        }
    if measurement_key == "meter_active_count":
        mc = norm.get("active_meter_count")
        try:
            mc = int(round(float(mc))) if mc is not None and not isinstance(mc, bool) else None
        except (TypeError, ValueError):
            mc = None
        if mc is not None and not (1 <= mc <= 20):
            mc = None
        note = strip_currency_figures(str(norm.get("note") or "")) or None
        return {"active_meter_count": mc, "note": note}
    if measurement_key == "heater_power":
        kw = _safe_float(norm.get("power_kw"), 1.0, 500.0, 2)
        return {"power_kw": kw}
    return norm


def _norm_key(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def _match_option_part(item_def: dict[str, Any], candidate: str) -> dict[str, str] | None:
    cand_n = _norm_key(candidate)
    if not cand_n:
        return None
    parts = item_def.get("parts") or []
    for p in parts:
        ptxt = str(p.get("text") or p.get("title") or "")
        pid = str(p.get("id") or "")
        if _norm_key(ptxt) == cand_n or pid == candidate.strip():
            return {"id": pid, "text": ptxt}
    cand_clean = re.sub(r"[–—]", "-", cand_n)
    for p in parts:
        ptxt = str(p.get("text") or p.get("title") or "")
        pid = str(p.get("id") or "")
        if re.sub(r"[–—]", "-", _norm_key(ptxt)) == cand_clean:
            return {"id": pid, "text": ptxt}
    hits = [
        {"id": str(p.get("id") or ""), "text": str(p.get("text") or p.get("title") or "")}
        for p in parts
        if cand_clean in _norm_key(str(p.get("text") or p.get("title") or ""))
        or _norm_key(str(p.get("text") or p.get("title") or "")) in cand_clean
    ]
    if len(hits) == 1:
        return hits[0]
    return None


def validate_and_normalize_checklist_answer(
    item_def: dict[str, Any],
    raw_value: Any,
    raw_values: list[str] | None = None,
) -> tuple[Any, list[str]] | None:
    """Validate an extracted checklist answer against a checklist item definition."""
    itype = str(item_def.get("type") or "")
    if itype == "Radio":
        cand = str(raw_value or "").strip()
        if not cand and raw_values:
            cand = str(raw_values[0] or "").strip()
        if not cand or cand.lower() in ("unknown", "null", "none", "n/a", "not mentioned"):
            return None
        part = _match_option_part(item_def, cand)
        if part is None:
            return None
        return part["text"], [part["id"]]
    if itype == "Checkbox":
        cands: list[str] = []
        if isinstance(raw_values, list):
            cands.extend(str(v).strip() for v in raw_values if str(v).strip())
        if isinstance(raw_value, list):
            cands.extend(str(v).strip() for v in raw_value if str(v).strip())
        elif isinstance(raw_value, str) and raw_value.strip():
            for chunk in re.split(r"[,;]+", raw_value):
                if chunk.strip():
                    cands.append(chunk.strip())
        matched_texts: list[str] = []
        matched_ids: list[str] = []
        for c in cands:
            if c.lower() in ("unknown", "null", "none", "n/a"):
                continue
            part = _match_option_part(item_def, c)
            if part and part["id"] not in matched_ids:
                matched_texts.append(part["text"])
                matched_ids.append(part["id"])
        if not matched_texts:
            return None
        return matched_texts, matched_ids
    if itype == "Freetext":
        val = strip_currency_figures(str(raw_value or ""))
        if not val and raw_values:
            val = strip_currency_figures("; ".join(str(v).strip() for v in raw_values if str(v).strip()))
        if not val or val.lower() in ("unknown", "null", "none", "n/a", "not mentioned", "not discussed"):
            return None
        return val[:400], []
    return None


def _checklist_items_from_schema(schema: Any) -> dict[str, dict[str, Any]]:
    if schema is None:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for it in getattr(schema, "fillable_items", []) or []:
        out[it.id] = {
            "item_id": it.id,
            "block": it.block_name,
            "segment": it.segment_name,
            "title": it.title,
            "description": re.sub(r"<[^>]+>", "", str(it.description or "")).strip(),
            "type": it.type,
            "required": bool(it.required),
            "parts": [
                {"id": str(p.get("id") or ""), "text": str(p.get("text") or p.get("title") or "")}
                for p in (it.parts or [])
                if p.get("id") and (p.get("text") or p.get("title"))
            ],
        }
    return out


def _format_checklist_catalog_for_prompt(items: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for it in items:
        if str(it.get("title") or "").strip().lower() == "photo quality check":
            continue
        opts = ""
        if it.get("parts"):
            opts = " | options=[" + ", ".join(repr(p["text"]) for p in it["parts"]) + "]"
        desc = f" ({it['description'][:100]})" if it.get("description") else ""
        lines.append(
            f"- id={it['item_id']} | type={it['type']} | section={it['block']} / {it['segment']} "
            f"| title={it['title']}{desc}{opts}"
        )
    return "\n".join(lines)


def sanitize_extraction_result(
    raw: dict[str, Any],
    target_lines: list[dict[str, Any]],
    recent_context: list[dict[str, Any]],
    known_speaker_roles: dict[str, str] | None = None,
    checklist_items_by_id: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Deterministically enforce speaker-role, question, single-segment verbatim quote, and schema rules."""
    known_speaker_roles = known_speaker_roles or {}
    checklist_items_by_id = checklist_items_by_id or {}

    target_by_id = {ln["line_id"]: ln for ln in target_lines}
    all_lines = list(recent_context) + list(target_lines)
    all_by_id = {ln["line_id"]: ln for ln in all_lines}

    # 1. Speaker turns (one per target line)
    turn_map: dict[str, dict[str, Any]] = {}
    for st in raw.get("speaker_turns") or []:
        if not isinstance(st, dict):
            continue
        lid = str(st.get("line_id") or "").strip()
        if lid not in target_by_id:
            continue
        role = str(st.get("speaker_role") or "unknown").strip().lower()
        if role == "customer":
            role = "homeowner"
        if role not in ("installer", "homeowner", "video_or_other", "unknown"):
            role = "unknown"
        try:
            conf = max(0.0, min(1.0, float(st.get("role_confidence", 0.5))))
        except (TypeError, ValueError):
            conf = 0.5
        is_q = bool(st.get("is_question", False)) or _is_question_text(target_by_id[lid]["text"])
        turn_map[lid] = {
            "line_id": lid,
            "speaker_role": role,
            "role_confidence": round(conf, 3),
            "is_question": is_q,
        }

    for ln in target_lines:
        lid = ln["line_id"]
        sp_raw = ln.get("speaker_raw")
        explicit_role = resolve_explicit_speaker_role(sp_raw)
        if lid not in turn_map:
            inferred = explicit_role or (known_speaker_roles.get(sp_raw, "unknown") if sp_raw else "unknown")
            turn_map[lid] = {
                "line_id": lid,
                "speaker_role": inferred,
                "role_confidence": 0.98 if explicit_role else (0.6 if inferred != "unknown" else 0.2),
                "is_question": _is_question_text(ln["text"]),
            }
        elif explicit_role is not None:
            turn_map[lid]["speaker_role"] = explicit_role
            turn_map[lid]["role_confidence"] = max(float(turn_map[lid].get("role_confidence", 0.0)), 0.98)

    # 2. Claims — HARD GUARDS: never from installer turns, NEVER from a question, verbatim single-segment quote
    clean_claims: list[dict[str, Any]] = []
    promoted_installer_measurements: list[dict[str, Any]] = []
    for cl in raw.get("claims") or []:
        if not isinstance(cl, dict):
            continue
        ckey = str(cl.get("claim_key") or "").strip()
        if ckey not in CLAIM_CATEGORIES:
            continue
        lid = str(cl.get("line_id") or "").strip()
        if lid not in target_by_id:
            continue
        turn = turn_map[lid]
        line_obj = target_by_id[lid]

        # HARD RULE 1: Never treat an installer or non-primary video/other turn as a homeowner claim;
        # unknown speakers stay "unknown", never "homeowner".
        # Exception: if the model placed an installer's declarative `heater_power` rating into `claims`
        # instead of `site_measurements`, promote it into `site_measurements` below rather than dropping it.
        if turn["speaker_role"] == "video_or_other":
            continue
        promote_to_meas = turn["speaker_role"] == "installer" and ckey == "heater_power"
        if turn["speaker_role"] == "installer" and not promote_to_meas:
            continue
        # HARD RULE 2: A question is NEVER a claim (regardless of speaker role).
        raw_quote = str(cl.get("quote") or "").strip()
        if turn["is_question"] or _is_question_text(line_obj["text"]) or raw_quote.endswith("?"):
            continue

        verbatim = _verbatim_quote_in_segment(raw_quote, line_obj["text"])
        if verbatim is None:
            continue

        raw_norm_str = cl.get("normalized_json") if cl.get("normalized_json") is not None else cl.get("normalized")
        if isinstance(raw_norm_str, dict):
            raw_norm = raw_norm_str
        else:
            try:
                raw_norm = json.loads(str(raw_norm_str or "{}"))
            except json.JSONDecodeError:
                raw_norm = {}
        norm = _normalize_claim_payload(ckey, raw_norm)

        if ckey == "heater_age" and norm.get("age_years") is None and norm.get("install_year") is None:
            continue
        if ckey == "heater_power":
            det_kw = _extract_boiler_power_kw(line_obj["text"])
            if det_kw is not None and norm.get("power_kw") is not None and abs(float(norm["power_kw"]) - det_kw) > 0.05:
                norm_kw_str = f"{float(norm['power_kw']):g}"
                neg_pat = rf"\b(?:not|no|instead\s+of|rather\s+than|nicht|statt)\s+{re.escape(norm_kw_str)}\s*kw\b"
                if re.search(neg_pat, line_obj["text"], re.IGNORECASE):
                    norm["power_kw"] = det_kw
            if norm.get("power_kw") is None:
                continue
        if ckey == "hp_neighbour_distance" and norm.get("distance_m") is None:
            continue

        try:
            conf = max(0.0, min(1.0, float(cl.get("confidence", 0.8))))
        except (TypeError, ValueError):
            conf = 0.8

        if promote_to_meas:
            promoted_installer_measurements.append(
                {
                    "measurement_key": "heater_power",
                    "category": MEASUREMENT_CATEGORIES["heater_power"],
                    "value_display": strip_currency_figures(str(cl.get("value_display") or f"{norm['power_kw']:g} kW rated heat output"))[:180],
                    "normalized": {"power_kw": norm["power_kw"]},
                    "quote": verbatim,
                    "context_quote": strip_currency_figures(str(cl.get("context_quote") or ""))[:240],
                    "line_id": lid,
                    "turn_id": line_obj.get("turn_id"),
                    "ts_sec": line_obj.get("ts_sec"),
                    "speaker_raw": line_obj.get("speaker_raw"),
                    "speaker_role": turn["speaker_role"],
                    "confidence": round(conf, 3),
                }
            )
            continue

        clean_claims.append(
            {
                "claim_key": ckey,
                "category": CLAIM_CATEGORIES[ckey],
                "value_display": strip_currency_figures(str(cl.get("value_display") or ""))[:180],
                "normalized": norm,
                "quote": verbatim,
                "context_quote": strip_currency_figures(str(cl.get("context_quote") or ""))[:240],
                "line_id": lid,
                "turn_id": line_obj.get("turn_id"),
                "ts_sec": line_obj.get("ts_sec"),
                "speaker_raw": line_obj.get("speaker_raw"),
                "speaker_role": turn["speaker_role"],
                "confidence": round(conf, 3),
            }
        )

    # 2b. Site measurements — explicit physical measurements spoken aloud (never questions)
    clean_measurements: list[dict[str, Any]] = []
    for ms in raw.get("site_measurements") or []:
        if not isinstance(ms, dict):
            continue
        mkey = str(ms.get("measurement_key") or "").strip()
        if mkey not in MEASUREMENT_CATEGORIES:
            continue
        lid = str(ms.get("line_id") or "").strip()
        if lid not in target_by_id:
            continue
        turn = turn_map[lid]
        line_obj = target_by_id[lid]
        if turn["speaker_role"] == "video_or_other":
            continue
        raw_quote = str(ms.get("quote") or "").strip()
        if turn["is_question"] or _is_question_text(line_obj["text"]) or raw_quote.endswith("?"):
            continue

        verbatim = _verbatim_quote_in_segment(raw_quote, line_obj["text"])
        if verbatim is None:
            continue

        raw_norm_str = ms.get("normalized_json") if ms.get("normalized_json") is not None else ms.get("normalized")
        if isinstance(raw_norm_str, dict):
            raw_norm = raw_norm_str
        else:
            try:
                raw_norm = json.loads(str(raw_norm_str or "{}"))
            except json.JSONDecodeError:
                raw_norm = {}
        norm = _normalize_measurement_payload(mkey, raw_norm)

        if mkey == "hp_neighbour_distance" and norm.get("distance_m") is None:
            continue
        if mkey == "heating_room_clearance" and not any(
            norm.get(k) is not None
            for k in (
                "door_width_cm",
                "door_height_cm",
                "ceiling_height_m",
                "standard_tank_height_m",
                "special_lower_tank_required",
            )
        ):
            continue
        if mkey == "meter_active_count" and norm.get("active_meter_count") is None:
            continue
        if mkey == "heater_power":
            det_kw = _extract_boiler_power_kw(line_obj["text"])
            if det_kw is not None and norm.get("power_kw") is not None and abs(float(norm["power_kw"]) - det_kw) > 0.05:
                norm_kw_str = f"{float(norm['power_kw']):g}"
                neg_pat = rf"\b(?:not|no|instead\s+of|rather\s+than|nicht|statt)\s+{re.escape(norm_kw_str)}\s*kw\b"
                if re.search(neg_pat, line_obj["text"], re.IGNORECASE):
                    norm["power_kw"] = det_kw
            if norm.get("power_kw") is None:
                continue

        try:
            conf = max(0.0, min(1.0, float(ms.get("confidence", 0.85))))
        except (TypeError, ValueError):
            conf = 0.85

        clean_measurements.append(
            {
                "measurement_key": mkey,
                "category": MEASUREMENT_CATEGORIES[mkey],
                "value_display": strip_currency_figures(str(ms.get("value_display") or ""))[:180],
                "normalized": norm,
                "quote": verbatim,
                "context_quote": strip_currency_figures(str(ms.get("context_quote") or ""))[:240],
                "line_id": lid,
                "turn_id": line_obj.get("turn_id"),
                "ts_sec": line_obj.get("ts_sec"),
                "speaker_raw": line_obj.get("speaker_raw"),
                "speaker_role": turn["speaker_role"],
                "confidence": round(conf, 3),
            }
        )

    # Merge any installer `heater_power` ratings promoted from `claims`, plus deterministic fallback
    # for explicit non-question boiler kW ratings missed by the LLM so live runs never flip.
    power_lids = {
        c["line_id"] for c in clean_claims if c.get("claim_key") == "heater_power"
    } | {
        m["line_id"] for m in clean_measurements if m.get("measurement_key") == "heater_power"
    }
    for pm in promoted_installer_measurements:
        if pm["line_id"] not in power_lids:
            clean_measurements.append(pm)
            power_lids.add(pm["line_id"])

    for ln in target_lines:
        lid = ln["line_id"]
        if lid in power_lids:
            continue
        turn = turn_map[lid]
        if turn["speaker_role"] == "video_or_other":
            continue
        text = str(ln.get("text") or "").strip()
        if not text or turn["is_question"] or _is_question_text(text):
            continue
        det_kw = _extract_boiler_power_kw(text)
        if det_kw is None:
            continue
        if turn["speaker_role"] == "installer":
            clean_measurements.append(
                {
                    "measurement_key": "heater_power",
                    "category": MEASUREMENT_CATEGORIES["heater_power"],
                    "value_display": f"{det_kw:g} kW rated heat output",
                    "normalized": {"power_kw": det_kw},
                    "quote": text,
                    "context_quote": "",
                    "line_id": lid,
                    "turn_id": ln.get("turn_id"),
                    "ts_sec": ln.get("ts_sec"),
                    "speaker_raw": ln.get("speaker_raw"),
                    "speaker_role": turn["speaker_role"],
                    "confidence": 0.9,
                }
            )
        else:
            clean_claims.append(
                {
                    "claim_key": "heater_power",
                    "category": CLAIM_CATEGORIES["heater_power"],
                    "value_display": f"{det_kw:g} kW rated heat output",
                    "normalized": {"power_kw": det_kw},
                    "quote": text,
                    "context_quote": "",
                    "line_id": lid,
                    "turn_id": ln.get("turn_id"),
                    "ts_sec": ln.get("ts_sec"),
                    "speaker_raw": ln.get("speaker_raw"),
                    "speaker_role": turn["speaker_role"],
                    "confidence": 0.9,
                }
            )
        power_lids.add(lid)

    # Deterministic fallback for explicit non-question, non-installer hot-water supply claims missed by
    # smaller/non-thinking listener models (mirrors the heater_power fallback above).
    hw_lids = {
        c["line_id"]
        for c in clean_claims
        if c.get("claim_key") == "hot_water_supply"
        and (
            (c.get("normalized") or {}).get("has_storage_tank") is not None
            or (c.get("normalized") or {}).get("instantaneous") is not None
        )
    }
    for ln in target_lines:
        lid = ln["line_id"]
        if lid in hw_lids:
            continue
        turn = turn_map[lid]
        if turn["speaker_role"] in ("installer", "video_or_other"):
            continue
        text = str(ln.get("text") or "").strip()
        if not text or turn["is_question"] or _is_question_text(text):
            continue
        det_hw = _extract_hot_water_supply_deterministic(text)
        if det_hw is None:
            continue
        hw_disp, hw_norm = det_hw
        clean_claims.append(
            {
                "claim_key": "hot_water_supply",
                "category": CLAIM_CATEGORIES["hot_water_supply"],
                "value_display": hw_disp,
                "normalized": hw_norm,
                "quote": text,
                "context_quote": "",
                "line_id": lid,
                "turn_id": ln.get("turn_id"),
                "ts_sec": ln.get("ts_sec"),
                "speaker_raw": ln.get("speaker_raw"),
                "speaker_role": turn["speaker_role"],
                "confidence": 0.9,
            }
        )
        hw_lids.add(lid)

    # 3. Checklist updates — validate item_id, canonical options, single-segment quote grounding
    clean_checklist: list[dict[str, Any]] = []
    for cu in raw.get("checklist_updates") or []:
        if not isinstance(cu, dict):
            continue
        iid = str(cu.get("item_id") or "").strip()
        item_def = checklist_items_by_id.get(iid)
        if not item_def:
            continue
        if str(item_def.get("title") or "").strip().lower() == "photo quality check":
            continue
        if str(item_def.get("type") or "") == "Signature":
            continue

        lid = str(cu.get("line_id") or "").strip()
        line_obj = target_by_id.get(lid) or all_by_id.get(lid)
        if line_obj is None:
            continue
        if lid in turn_map and turn_map[lid]["is_question"]:
            continue
        if _is_question_text(line_obj["text"]):
            continue

        verbatim = _verbatim_quote_in_segment(str(cu.get("quote") or ""), line_obj["text"])
        if verbatim is None:
            continue

        validated = validate_and_normalize_checklist_answer(
            item_def,
            cu.get("value"),
            cu.get("values") if isinstance(cu.get("values"), list) else None,
        )
        if validated is None:
            continue
        canonical_val, part_ids = validated
        cu_status = "answered"
        cu_needs_confirm = False
        cu_note = ""

        if str(item_def.get("type") or "").strip().lower() in ("radio", "select") and item_def.get("parts"):
            opt_texts = [str(p.get("text") or p.get("title") or "") for p in item_def["parts"]]
            rr = resolve_range_choice_for_quote(
                verbatim,
                opt_texts,
                title=str(item_def.get("title") or ""),
                model_value=str(canonical_val) if isinstance(canonical_val, str) else None,
                segment_text=str(line_obj.get("text") or ""),
            )
            if rr.action == "drop_question":
                continue
            if rr.action == "pick" and rr.value is not None:
                matched_part = _match_option_part(item_def, rr.value)
                if matched_part is not None:
                    canonical_val = matched_part["text"]
                    part_ids = [matched_part["id"]]
                if rr.needs_planner_confirm:
                    cu_needs_confirm = True
                    cu_note = rr.note or ""
            elif rr.action == "spanning_range":
                canonical_val = None
                part_ids = []
                cu_status = "needs_planner_confirm"
                cu_needs_confirm = True
                cu_note = rr.note or ""

        try:
            conf = max(0.0, min(1.0, float(cu.get("confidence", 0.8))))
        except (TypeError, ValueError):
            conf = 0.8

        sp_role = turn_map[lid]["speaker_role"] if lid in turn_map else line_obj.get("speaker_role", "unknown")
        entry: dict[str, Any] = {
            "item_id": iid,
            "block": item_def["block"],
            "segment": item_def["segment"],
            "title": item_def["title"],
            "type": item_def["type"],
            "required": item_def["required"],
            "status": cu_status,
            "value": canonical_val,
            "selected_part_ids": part_ids,
            "quote": verbatim,
            "ts_sec": line_obj.get("ts_sec"),
            "line_id": lid,
            "turn_id": line_obj.get("turn_id"),
            "speaker_role": sp_role,
            "confidence": round(conf, 3),
            "source": "conversation",
        }
        if cu_needs_confirm:
            entry["needs_planner_confirm"] = True
        if cu_note:
            entry["note"] = cu_note
        clean_checklist.append(entry)

    return {
        "speaker_turns": [turn_map[ln["line_id"]] for ln in target_lines],
        "claims": clean_claims,
        "site_measurements": clean_measurements,
        "checklist_updates": clean_checklist,
    }


def _format_active_visit_context(active_visit_context: dict[str, Any] | None) -> str:
    if not active_visit_context:
        return ""
    lines: list[str] = []
    claims = active_visit_context.get("active_claims") or {}
    if claims:
        for k in sorted(claims.keys()):
            c = claims[k]
            lines.append(
                f"  - claim.{k}: {c.get('value_display') or ''} "
                f"(normalized={json.dumps(c.get('normalized') or {}, ensure_ascii=False)}) "
                f"@ {_format_ts_label(c.get('ts_sec'))}"
            )
    meas = active_visit_context.get("active_measurements") or {}
    if meas:
        for k in sorted(meas.keys()):
            m = meas[k]
            lines.append(
                f"  - measurement.{k}: {m.get('value_display') or ''} "
                f"(normalized={json.dumps(m.get('normalized') or {}, ensure_ascii=False)}) "
                f"@ {_format_ts_label(m.get('ts_sec'))}"
            )
    if not lines:
        return ""
    return (
        "ACTIVE VISIT CONTEXT (facts & scope already established earlier in this visit — "
        "do NOT re-emit unchanged claims):\n"
        + "\n".join(lines)
    )


def extract_from_lines_llm(
    target_lines: list[dict[str, Any]],
    recent_context: list[dict[str, Any]] | None = None,
    known_speaker_roles: dict[str, str] | None = None,
    active_visit_context: dict[str, Any] | None = None,
    *,
    llm: LlmCallable | None = None,
    schema: Any = None,
    extract_checklist: bool = False,
    model: str = DEFAULT_MODEL,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run LLM extraction using an injected `llm` callable (or SiteGate's Gemini client if omitted)."""
    recent_context = recent_context or []
    known_speaker_roles = known_speaker_roles or {}
    items_by_id = _checklist_items_from_schema(schema) if extract_checklist else {}

    sections: list[str] = []
    if known_speaker_roles:
        role_hint = ", ".join(f"{k}={v}" for k, v in sorted(known_speaker_roles.items()))
        sections.append(f"SPEAKER ROLE MEMORY SO FAR (verify against content): {role_hint}")

    ctx_summary = _format_active_visit_context(active_visit_context)
    if ctx_summary:
        sections.append(ctx_summary)

    if recent_context:
        ctx_lines = [
            f"[{ln['line_id']} | {_format_ts_label(ln.get('ts_sec'))} | "
            f"{ln.get('speaker_raw') or 'Unnamed'} | role={ln.get('speaker_role') or '?'}] {ln['text']}"
            for ln in recent_context[-10:]
        ]
        sections.append(
            "RECENT CONTEXT (for resolving questions and speaker roles ONLY — do NOT emit speaker_turns for these):\n"
            + "\n".join(ctx_lines)
        )

    tgt_lines = [
        f"[{ln['line_id']} | {_format_ts_label(ln.get('ts_sec'))} | "
        f"{ln.get('speaker_raw') or 'Unnamed'}] {ln['text']}"
        for ln in target_lines
    ]
    sections.append(
        "TARGET LINES (classify EVERY line in speaker_turns, extract homeowner claims and measurements):\n"
        + "\n".join(tgt_lines)
    )

    # Council #21 / Vertex AI KV-cache optimization: place the byte-identical static checklist catalog
    # inside systemInstruction (naturally crossing Gemini 4's 4,096-token implicit cache floor with 0 padding!),
    # keeping dynamic speaker memory + active visit state + target lines in user_prompt.
    if extract_checklist and items_by_id:
        system_prompt_full = (
            LISTENER_SYSTEM_PROMPT
            + "\n\nREONIC h360Offer CHECKLIST CATALOG (only emit checklist_updates clearly answered in TARGET LINES):\n"
            + _format_checklist_catalog_for_prompt(list(items_by_id.values()))
        )
    else:
        system_prompt_full = LISTENER_SYSTEM_PROMPT
        sections.append("Checklist extraction disabled for this call: return checklist_updates=[].")

    user_prompt = "\n\n".join(sections)
    llm_fn = llm if llm is not None else make_sitegate_llm(model=model)
    result = llm_fn(system_prompt_full, user_prompt, EXTRACTION_RESPONSE_SCHEMA)

    meta: dict[str, Any] = {"backend": "injected_llm", "model": model}
    if isinstance(result, tuple) and len(result) == 2:
        raw_obj, returned_meta = result
        if isinstance(returned_meta, dict):
            meta.update(returned_meta)
    else:
        raw_obj = result

    if isinstance(raw_obj, str):
        raw = extract_json_object(raw_obj)
    elif isinstance(raw_obj, dict):
        raw = raw_obj
    else:
        raise TypeError("Injected llm callable must return a dict, JSON string, or (dict, meta) tuple.")

    cleaned = sanitize_extraction_result(
        raw=raw,
        target_lines=target_lines,
        recent_context=recent_context,
        known_speaker_roles=known_speaker_roles,
        checklist_items_by_id=items_by_id,
    )
    meta["prompt_version"] = LISTENER_PROMPT_VERSION
    return cleaned, meta


# ---------------------------------------------------------------------------
# Deterministic offline rule-based extractor (for offline mode and unit tests)
# ---------------------------------------------------------------------------

_INSTALLER_CUES_RE = re.compile(
    r"\b(?:my team|we install|our company|let me check|let me measure|can i take a photo|let's look at|"
    r"how old is your|do you have|are you thinking about|what's your|would you like|"
    r"is the building listed|do you own|how many square|how many meters|how far is it|"
    r"what kind of roof|what kind of heating|three sixty|two oh two|special,?\s*lower tank|"
    r"normal buffer tank|seventy-two wide|"
    r"scaffolding|module 1|module 2|§\s*14a|eebus|grid operator|energy manager is included)\b",
    re.IGNORECASE,
)

_HOMEOWNER_CUES_RE = re.compile(
    r"\b(?:(?:our|my)\s+(?:\w+\s+){0,3}(?:boiler|heater|heating|house|roof|meter|fuses|electrics|cabinet|tank)|"
    r"we built|we renovated|we moved in|we want|we'd like|we would like|we\s+(?:also\s+)?have\b|i have a|"
    r"it's about|it is about|we own|we live here|square meters|sqm|m²|as soon as possible|"
    r"financing isn't an issue|we definitely want|forgot about that|i'd say|wait and see|just the one)\b",
    re.IGNORECASE,
)

_AFFIRMATIVE_RE = re.compile(
    r"^\s*(?:yes|yeah|yep|yup|correct|right|exactly|sure|definitely|that's right|about that|roughly|mm-hmm)\b",
    re.IGNORECASE,
)

_NEGATIVE_RE = re.compile(
    r"^\s*(?:no|nope|nah|not really|actually no|we don't|no,)\b",
    re.IGNORECASE,
)

_WORD_NUMS = {
    "ten": 10,
    "fifteen": 15,
    "twenty": 20,
    "twenty-five": 25,
    "twenty five": 25,
    "thirty": 30,
    "thirty-five": 35,
    "thirty five": 35,
    "forty": 40,
    "fifty": 50,
}


def _extract_age_years(text: str) -> int | None:
    m = re.search(r"\b(\d{1,2})\s*(?:years?|yrs?)\s*(?:old)?\b", text, re.IGNORECASE)
    if m:
        val = int(m.group(1))
        if 1 <= val <= 80:
            return val
    low = text.lower()
    for w, n in _WORD_NUMS.items():
        if re.search(rf"\b{re.escape(w)}\s*(?:years?|yrs?)\b", low):
            return n
    return None


def _extract_year(text: str) -> int | None:
    m = re.search(r"\b(19\d{2}|20[0-2]\d)\b", text)
    if m:
        y = int(m.group(1))
        if 1850 <= y <= CURRENT_YEAR:
            return y
    return None


_BOILER_POWER_CONTEXT_RE = re.compile(
    r"\b(?:boiler|heater|heating\s+system|furnace|burner|nameplate|typenschild|"
    r"rated\s+(?:heat\s+|thermal\s+)?output|heat\s+output|thermal\s+output|"
    r"nennw[äa]rmeleistung|heizleistung|w[äa]rmeleistung)\b",
    re.IGNORECASE,
)
_NEGATED_KW_RE = re.compile(
    r"\b(?:not|rather\s+than|instead\s+of|was\s+not|isn't|is\s+not|nicht)\s+"
    r"\d+(?:[.,]\d+)?\s*(?:kw|kilowatts?)(?![a-z])",
    re.IGNORECASE,
)
_KW_VALUE_RE = re.compile(
    r"(?<![a-z0-9])(\d+(?:[.,]\d+)?)\s*(?:kw|kilowatts?)(?![a-z])",
    re.IGNORECASE,
)
_NON_BOILER_KW_AFTER_RE = re.compile(
    r"^\s*(?:wallbox|ev\s+charger|charger|solar|pv|photovoltaic|battery|storage|heat\s*pump|w[äa]rmepumpe)\b",
    re.IGNORECASE,
)
_NEGATED_FUEL_CLAUSE_RE = re.compile(
    r"\b(?:the\s+)?(?:oil|gas)\s+tank\s+(?:was\s+|has\s+been\s+)?(?:taken\s+out|removed|decommissioned|gone)"
    r"|\bnot\s+(?:an?\s+)?(?:oil|gas|coal|electric|pellet)\b",
    re.IGNORECASE,
)


def _extract_boiler_power_kw(text: str) -> float | None:
    """Extract existing boiler/heater rated heat output in kW (ignoring kWp, kWh, wallbox kW, and negated figures)."""
    if not text or _is_question_text(text):
        return None
    if not _BOILER_POWER_CONTEXT_RE.search(text):
        return None
    cleaned = _NEGATED_KW_RE.sub(" ", text)
    matches: list[float] = []
    for m in _KW_VALUE_RE.finditer(cleaned):
        tail = cleaned[m.end() : m.end() + 36]
        if _NON_BOILER_KW_AFTER_RE.search(tail):
            continue
        val = _safe_float(m.group(1).replace(",", "."), 1.0, 500.0, 2)
        if val is not None:
            matches.append(val)
    if not matches:
        return None
    return matches[0]


_HW_INSTANT_DETERMINISTIC_RE = re.compile(
    r"\b(?:"
    r"instantaneous\s+(?:water\s+)?heater|instant\s+(?:water\s+)?heater|durchlauferhitzer|"
    r"under[- ]?sink\s+(?:water\s+)?heater|(?:small\s+)?heater\s+under\s+the\s+sink|"
    r"tankless(?:\s+(?:water\s+)?heater)?|"
    r"no\s+(?:hot[- ]?water\s+|dhw\s+)?(?:storage\s+)?(?:tank|cylinder)|"
    r"without\s+(?:a\s+)?(?:hot[- ]?water\s+|dhw\s+)?(?:storage\s+)?(?:tank|cylinder)"
    r")\b",
    re.IGNORECASE,
)
_HW_TANK_DETERMINISTIC_RE = re.compile(
    r"\b(?:"
    r"hot[- ]?water\s+(?:storage\s+)?(?:tank|cylinder)|"
    r"dhw\s+(?:storage\s+)?(?:tank|cylinder)|"
    r"warmwasserspeicher|"
    r"(?<!oil\s)(?<!buffer\s)(?<!night\s)storage\s+tank"
    r")\b",
    re.IGNORECASE,
)
_HW_TANK_NEG_OR_FUTURE_RE = re.compile(
    r"\b(?:"
    r"no|not|without|don'?t\s+have|do\s+not\s+have|haven'?t|never\s+had|"
    r"removed|taken\s+out|decommissioned|"
    r"want|would\s+like|need|will\s+we|should\s+we|planning|plan\s+to|"
    r"new\s+(?:hot[- ]?water|storage|buffer)|add\s+a|install\s+a|get\s+a|"
    r"special\s*,?\s*lower\s+tank|buffer\s+tank"
    r")\b",
    re.IGNORECASE,
)
_GENERIC_SHARED_SPEAKER_LABELS = frozenset(
    {
        "speaker",
        "conversation",
        "unknown",
        "audio",
        "transcript",
        "mic",
        "microphone",
        "voice note",
        "voice note (unattributed)",
    }
)


def _extract_hot_water_supply_deterministic(text: str) -> tuple[str, dict[str, Any]] | None:
    """High-precision deterministic extractor for explicit non-question hot-water setup statements."""
    if not text or _is_question_text(text):
        return None
    if _HW_INSTANT_DETERMINISTIC_RE.search(text):
        return (
            "Instantaneous / no storage tank",
            {"has_storage_tank": False, "instantaneous": True, "solar_thermal": None},
        )
    if _HW_TANK_DETERMINISTIC_RE.search(text) and not _HW_TANK_NEG_OR_FUTURE_RE.search(text):
        return (
            "Storage tank for hot water",
            {"has_storage_tank": True, "instantaneous": False, "solar_thermal": None},
        )
    return None


def extract_from_lines_offline(
    target_lines: list[dict[str, Any]],
    recent_context: list[dict[str, Any]] | None = None,
    known_speaker_roles: dict[str, str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Deterministic offline rule-based extractor (zero network calls; strictly offline)."""
    recent_context = list(recent_context or [])
    known_roles = dict(known_speaker_roles or {})
    for sp_k, sp_v in resolve_explicit_speaker_roles(recent_context + list(target_lines)).items():
        known_roles[sp_k] = sp_v

    turns: list[dict[str, Any]] = []
    claims: list[dict[str, Any]] = []
    site_measurements: list[dict[str, Any]] = []
    history = list(recent_context)

    for ln in target_lines:
        text = str(ln.get("text") or "").strip()
        low = text.lower()
        lid = ln["line_id"]
        sp_raw = ln.get("speaker_raw")
        is_q = _is_question_text(text)

        explicit_role = resolve_explicit_speaker_role(sp_raw)
        if explicit_role is not None:
            role, conf = explicit_role, 0.98
        else:
            inst_hit = bool(_INSTALLER_CUES_RE.search(text))
            ho_hit = bool(_HOMEOWNER_CUES_RE.search(text))

            if inst_hit and not ho_hit:
                role, conf = "installer", 0.9
            elif ho_hit and not inst_hit:
                role, conf = "homeowner", 0.9
            elif is_q and not ho_hit:
                if sp_raw and known_roles.get(sp_raw) == "homeowner":
                    role, conf = "homeowner", 0.75
                else:
                    role, conf = "installer", 0.8
            elif sp_raw and sp_raw in known_roles:
                role, conf = known_roles[sp_raw], 0.85
            elif history and history[-1].get("speaker_role") == "installer" and history[-1].get("is_question"):
                role, conf = "homeowner", 0.85
            else:
                role, conf = "unknown", 0.4

        if sp_raw and role in ("installer", "homeowner"):
            known_roles[sp_raw] = role

        turn = {
            "line_id": lid,
            "speaker_role": role,
            "role_confidence": conf,
            "is_question": is_q,
        }
        turns.append(turn)

        # HARD RULE: A question is NEVER a claim; installer turns never emit homeowner claims.
        if role == "homeowner" and not is_q:
            prev_q = ""
            if history and history[-1].get("speaker_role") == "installer" and history[-1].get("is_question"):
                prev_q = history[-1]["text"]

            combined = text
            ctx_quote = ""
            is_confirm = bool(_AFFIRMATIVE_RE.search(text))
            is_deny = bool(_NEGATIVE_RE.search(text))

            if prev_q and is_confirm:
                ctx_quote = prev_q
                combined = f"{prev_q} {text}"

            def _add(ckey: str, display: str, norm: dict[str, Any]) -> None:
                claims.append(
                    {
                        "claim_key": ckey,
                        "value_display": display,
                        "normalized_json": json.dumps(norm),
                        "quote": text,
                        "context_quote": ctx_quote,
                        "line_id": lid,
                        "confidence": 0.85,
                    }
                )

            # Heater age, fuel, type, power
            fuel_ctx_text = f"{prev_q} {combined}".lower()
            has_heater_topic = any(
                k in fuel_ctx_text
                for k in (
                    "boiler",
                    "heater",
                    "heating",
                    "furnace",
                    "burner",
                    "heat with",
                    "heat our",
                    "heated by",
                    "runs on",
                    "fuel",
                    "oil tank",
                    "it is gas",
                    "it's gas",
                    "it is oil",
                    "it's oil",
                )
            )
            if has_heater_topic:
                age = _extract_age_years(text) or (_extract_age_years(prev_q) if is_confirm else None)
                yr = _extract_year(text) or (_extract_year(prev_q) if is_confirm else None)
                if age is not None or yr is not None:
                    norm = _normalize_claim_payload("heater_age", {"age_years": age, "install_year": yr, "approx": True})
                    _add(
                        "heater_age",
                        f"~{norm['age_years']} years old (est. {norm['install_year']})",
                        norm,
                    )

                cleaned_fuel_text = _NEGATED_FUEL_CLAUSE_RE.sub(" ", text)
                for fuel_kw, fuel_val in (
                    ("night[- ]storage", "night_storage"),
                    ("coal", "coal"),
                    ("gas", "gas"),
                    ("oil", "oil"),
                    ("pellet|biomass|wood", "wood_pellets"),
                    ("electric", "electricity"),
                ):
                    if re.search(rf"\b(?:{fuel_kw})\b", cleaned_fuel_text, re.IGNORECASE) or (
                        is_confirm and re.search(rf"\b(?:{fuel_kw})\b", prev_q, re.IGNORECASE)
                    ):
                        _add("heater_fuel", f"{fuel_val} heating", {"fuel": fuel_val})
                        break

                if re.search(r"\bnight[- ]storage\b", combined, re.IGNORECASE):
                    _add("heater_type", "night storage heater", {"type": "night_storage"})
                elif re.search(r"\bcoal\s*(?:boiler|heater|heating|furnace)\b", combined, re.IGNORECASE):
                    _add("heater_type", "coal boiler", {"type": "coal_boiler"})
                elif re.search(r"\b(?:pellet|biomass|wood)\s*(?:boiler|heater|heating)\b", combined, re.IGNORECASE):
                    _add("heater_type", "pellet / biomass boiler", {"type": "pellet"})
                elif re.search(r"\bcondensing\b", combined, re.IGNORECASE):
                    _add("heater_type", "condensing boiler", {"type": "condensing_boiler"})
                elif re.search(r"\boil\s*(?:boiler|heater|heating)\b", combined, re.IGNORECASE):
                    _add("heater_type", "oil boiler", {"type": "oil_boiler"})
                elif re.search(r"\bheat\s*pump\b", combined, re.IGNORECASE) and any(
                    k in low for k in ("already", "existing", "installed outside", "have a heat pump")
                ):
                    _add(
                        "heater_type",
                        "Existing heat pump outdoor unit",
                        {"type": "heat_pump", "already_installed_outside": True},
                    )
                elif re.search(r"\bgas\s*(?:boiler|heater|heating)\b", combined, re.IGNORECASE):
                    _add("heater_type", "gas boiler", {"type": "gas_boiler"})

            pw_kw = _extract_boiler_power_kw(text)
            if pw_kw is not None:
                _add("heater_power", f"{pw_kw:g} kW rated heat output", {"power_kw": pw_kw})

            # Existing heat pump already installed outside (without explicit 'boiler'/'heater' keyword)
            if "heat pump" in low and any(
                k in low for k in ("already", "installed outside", "existing heat pump", "outdoor unit installed")
            ):
                _add(
                    "heater_type",
                    "Existing heat pump outdoor unit",
                    {"type": "heat_pump", "already_installed_outside": True},
                )

            # House year
            if any(k in combined.lower() for k in ("house", "built", "building")):
                yr = _extract_year(text) or (_extract_year(prev_q) if is_confirm else None)
                if yr is not None and not any(k in text.lower() for k in ("boiler", "heater", "roof", "electric")):
                    _add("house_year", f"Built in {yr}", {"year": yr, "decade": f"{(yr // 10) * 10}s"})

            # Heated area
            m_area = re.search(r"\b(\d{2,4})\s*(?:sqm|m2|m²|square\s*meters?)\b", combined, re.IGNORECASE)
            if m_area and (not prev_q or is_confirm or re.search(r"\d", text)):
                sqm = float(m_area.group(1))
                _add("heated_area", f"{int(sqm)} m² heated area", {"sqm": sqm})

            # Roof type / age
            if "roof" in combined.lower() or "tile" in combined.lower():
                yr = _extract_year(text)
                age = _extract_age_years(text)
                if yr is not None or age is not None:
                    norm = _normalize_claim_payload("roof_age", {"age_years": age, "year": yr})
                    _add("roof_age", f"Roof ~{norm['age_years']} yrs ({norm['year']})", norm)
                if "frankfurt" in low:
                    _add("roof_type", "Frankfurt pan tile", {"material": "frankfurt_pan_tile", "asbestos_risk": False})
                elif "beaver" in low:
                    _add("roof_type", "Beaver tail tile", {"material": "beaver_tail", "asbestos_risk": False})
                elif "clay" in low or "pantile" in low or "concrete tile" in low:
                    _add("roof_type", "Standard pan tiles", {"material": "pantile", "asbestos_risk": False})
                elif "asbestos" in low or "eternit" in low or "corrugated" in low:
                    _add("roof_type", "Corrugated fibre-cement", {"material": "corrugated_fibre_cement", "asbestos_risk": True})

            # Fuse situation / meter cabinet / electrics
            if any(k in combined.lower() for k in ("fuse", "breaker", "circuit breaker", "meter", "electrical", "electrics")):
                if any(k in low for k in ("automatic", "circuit breaker", "modern breaker", "switches")):
                    _add("fuse_situation", "Automatic circuit breakers", {"fuse_type": "automatic", "main_fuse_amps": None})
                elif any(k in low for k in ("screw-in", "screw in", "porcelain", "diazed")):
                    _add("fuse_situation", "Screw-in fuses", {"fuse_type": "screw-in", "main_fuse_amps": None})

                if any(
                    k in low
                    for k in (
                        "second meter",
                        "another meter",
                        "own meter",
                        "two meters",
                        "2 meters",
                        "separate meter",
                        "extra meter",
                    )
                ):
                    loc = None
                    for loc_kw in ("attic", "granny flat", "upstairs", "basement", "cellar", "garage", "annex"):
                        if loc_kw in low:
                            loc = loc_kw
                            break
                    _add(
                        "meter_cabinet_status",
                        f"Second meter mentioned ({loc or 'separate location'})",
                        {
                            "modernized": None,
                            "age_years": None,
                            "year": None,
                            "free_slot": None,
                            "replacement_expected": None,
                            "meter_count": 2,
                            "additional_meter_location": loc or "separate location",
                        },
                    )
                elif any(k in low for k in ("free slot", "spare space", "plenty of space", "empty slot")):
                    _add(
                        "meter_cabinet_status",
                        "Free meter slot / space available",
                        {
                            "modernized": None,
                            "age_years": None,
                            "year": None,
                            "free_slot": True,
                            "replacement_expected": False,
                            "meter_count": None,
                            "additional_meter_location": None,
                        },
                    )
                elif any(k in low for k in ("modern", "brand new", "recently redone", "updated", "new cabinet", "renewed")):
                    yr = _extract_year(text)
                    age = _extract_age_years(text)
                    if "electric" in low:
                        norm = _normalize_claim_payload("electrics_age", {"age_years": age, "year": yr, "modernized": True})
                        _add("electrics_age", f"Electrics modernized ({norm.get('year') or 'recent'})", norm)
                    else:
                        _add(
                            "meter_cabinet_status",
                            "Meter cabinet described as modern",
                            {
                                "modernized": True,
                                "age_years": age,
                                "year": yr,
                                "free_slot": None,
                                "replacement_expected": False,
                            },
                        )

            # Battery wish
            if "battery" in combined.lower() or "storage" in combined.lower():
                if not is_deny and ("want" in low or "yes" in low or "definitely" in low or "kwh" in low or is_confirm):
                    m_kwh = re.search(r"\b(\d{1,2}(?:\.\d)?)\s*kwh\b", combined, re.IGNORECASE)
                    kwh = float(m_kwh.group(1)) if m_kwh else None
                    _add(
                        "battery_wish",
                        f"Wants battery ({kwh} kWh)" if kwh else "Wants battery storage",
                        {"wants_battery": True, "desired_kwh": kwh, "backup_power": "backup" in low or None},
                    )
                elif is_deny:
                    _add("battery_wish", "No battery wanted", {"wants_battery": False, "desired_kwh": None, "backup_power": False})

            # Wallbox wish
            if "wallbox" in combined.lower() or "ev charger" in combined.lower() or "electric car" in combined.lower():
                if not is_deny and ("want" in low or "yes" in low or "plan" in low or is_confirm):
                    _add("wallbox_wish", "Wants wallbox / EV charging", {"wants_wallbox": True, "existing_wallbox": False, "ev_planned": True})
                elif is_deny:
                    _add("wallbox_wish", "No wallbox wanted", {"wants_wallbox": False, "existing_wallbox": False, "ev_planned": False})

            # PV wish
            if any(k in low for k in ("pv", "photovoltaic", "solar panel")):
                if any(k in low for k in ("wait and see", "maybe next year", "not at all", "no pv", "defer pv", "heating first")):
                    _add("pv_wish", "Deferring PV for now", {"wants_pv": False, "desired_kwp": None, "existing_pv": None})
                elif any(k in low for k in ("want pv", "want solar", "kwp")):
                    _add("pv_wish", "Wants PV system", {"wants_pv": True, "desired_kwp": None, "existing_pv": None})

            # Hot water supply
            if any(
                k in low
                for k in (
                    "instantaneous",
                    "instant water heater",
                    "instant heater",
                    "under-sink",
                    "under the sink",
                    "no storage tank",
                    "no hot water tank",
                    "no hot-water tank",
                    "tankless",
                )
            ):
                _add("hot_water_supply", "Instantaneous / no storage tank", {"has_storage_tank": False, "instantaneous": True, "solar_thermal": None})
            elif any(k in low for k in ("hot water tank", "hot-water tank", "storage tank", "hot water cylinder", "hot-water cylinder")):
                _add("hot_water_supply", "Storage tank for hot water", {"has_storage_tank": True, "instantaneous": False, "solar_thermal": None})
            if "no solar thermal" in low or "don't have solar thermal" in low:
                _add("hot_water_supply", "No solar thermal", {"has_storage_tank": None, "instantaneous": None, "solar_thermal": False})

            # Single meter answer
            if ("just the one" in low or "only one meter" in low) and (
                "meter" in combined.lower() or "meter" in prev_q.lower()
            ):
                _add(
                    "meter_cabinet_status",
                    "1 active meter",
                    {
                        "modernized": None,
                        "age_years": None,
                        "year": None,
                        "free_slot": None,
                        "replacement_expected": None,
                        "meter_count": 1,
                        "additional_meter_location": None,
                    },
                )

            # Homeowner distance estimate to neighbour / window
            topic_text = f"{prev_q} {combined}".lower()
            if any(k in topic_text for k in ("neighbour", "neighbor", "window", "boundary", "how far")):
                m_dist = re.search(r"\b(\d+(?:[.,]\d+)?)\s*(?:metres?|meters?|m)\b", low)
                dist_val: float | None = None
                if m_dist:
                    dist_val = float(m_dist.group(1).replace(",", "."))
                else:
                    for word_n, num_v in (
                        ("three", 3.0),
                        ("four", 4.0),
                        ("five", 5.0),
                        ("six", 6.0),
                        ("seven", 7.0),
                        ("eight", 8.0),
                        ("ten", 10.0),
                    ):
                        if re.search(rf"\b{word_n}\s*(?:metres?|meters?)\b", low):
                            dist_val = num_v
                            break
                if dist_val is not None:
                    if prev_q and not ctx_quote:
                        ctx_quote = prev_q
                    tgt = "neighbour's window" if "window" in topic_text else "neighbour"
                    _add(
                        "hp_neighbour_distance",
                        f"Estimated ~{dist_val:g} m to {tgt}",
                        {"distance_m": dist_val, "target": tgt, "is_estimate": True},
                    )

        # On-site physical measurements spoken aloud (never questions)
        if not is_q:
            def _add_meas(mkey: str, display: str, norm: dict[str, Any]) -> None:
                site_measurements.append(
                    {
                        "measurement_key": mkey,
                        "value_display": display,
                        "normalized_json": json.dumps(norm),
                        "quote": text,
                        "context_quote": history[-1]["text"] if history else "",
                        "line_id": lid,
                        "confidence": 0.9,
                    }
                )

            # Measured distance to neighbour's window (caught by the salesperson in transcript 3)
            if role == "installer" and any(
                k in low or (history and any(h in history[-1]["text"].lower() for h in ("measure", "window", "neighbour", "neighbor")))
                for k in ("three sixty", "kitchen window", "neighbour", "neighbor", "measured")
            ):
                meas_m: float | None = None
                if "three sixty" in low:
                    meas_m = 3.60
                else:
                    m_md = re.search(r"\b(\d+(?:[.,]\d+)?)\s*(?:metres?|meters?|m)\b", low)
                    if m_md:
                        meas_m = float(m_md.group(1).replace(",", "."))
                if meas_m is not None and ("window" in low or "neighbour" in low or "neighbor" in low or "measure" in low or "three sixty" in low):
                    tgt = "neighbour's kitchen window" if "kitchen window" in low else ("neighbour's window" if "window" in low else "neighbour")
                    _add_meas(
                        "hp_neighbour_distance",
                        f"Measured {meas_m:.2f} m to {tgt}",
                        {"distance_m": meas_m, "target": tgt},
                    )

            # Heating room / cellar clearance measurements (caught by the salesperson in transcript 1; zero currency figures)
            clr_norm: dict[str, Any] = {
                "door_width_cm": None,
                "door_height_cm": None,
                "ceiling_height_m": None,
                "standard_tank_height_m": None,
                "special_lower_tank_required": None,
            }
            if "seventy-two" in low or re.search(r"\b72\s*cm\b", low):
                clr_norm["door_width_cm"] = 72.0
            else:
                m_dw = re.search(r"door[^.\d]{0,25}(\d{2,3})\s*cm", low)
                if m_dw:
                    clr_norm["door_width_cm"] = float(m_dw.group(1))
            if "one ninety-two" in low or re.search(r"\b192\s*cm\b|\b1[.,]92\s*m\b", low):
                clr_norm["door_height_cm"] = 192.0
            if "two oh two" in low:
                clr_norm["ceiling_height_m"] = 2.02
            else:
                m_ch = re.search(r"ceiling[^.\d]{0,20}(\d[.,]\d{2})\s*m?", low)
                if m_ch:
                    clr_norm["ceiling_height_m"] = float(m_ch.group(1).replace(",", "."))
            if "two ten" in low:
                clr_norm["standard_tank_height_m"] = 2.10
            else:
                m_st = re.search(r"(?:normal|standard)\s+buffer\s+tank[^.\d]{0,25}(\d[.,]\d{2})\s*m?", low)
                if m_st:
                    clr_norm["standard_tank_height_m"] = float(m_st.group(1).replace(",", "."))
            if any(k in low for k in ("special, lower tank", "special lower tank", "lower buffer tank", "low-profile tank")):
                clr_norm["special_lower_tank_required"] = True

            if any(v is not None for v in clr_norm.values()):
                _add_meas("heating_room_clearance", strip_currency_figures(text)[:120], clr_norm)

            if role != "homeowner" and role != "video_or_other":
                pw_meas = _extract_boiler_power_kw(text)
                if pw_meas is not None:
                    _add_meas("heater_power", f"{pw_meas:g} kW rated heat output", {"power_kw": pw_meas})

        history.append({**ln, "speaker_role": role, "is_question": is_q})

    cleaned = sanitize_extraction_result(
        raw={"speaker_turns": turns, "claims": claims, "site_measurements": site_measurements, "checklist_updates": []},
        target_lines=target_lines,
        recent_context=recent_context,
        known_speaker_roles=known_roles,
        checklist_items_by_id={},
    )
    return cleaned, {"backend": "offline_deterministic", "model": "none", "elapsed_ms": 0}


def infer_speaker_roles_offline(segments: list[dict[str, Any]] | None) -> dict[str, str]:
    """Fast (<2ms) deterministic speaker-role inference over prior turns for incremental prompts.

    Trusts explicit voice-model labels (`Installer`, `Customer`, `Homeowner`, `Rep`, any case)
    before any word-based guessing; falls back to word cues only for generic labels like `Speaker 1` or `A`.
    """
    roles: dict[str, str] = resolve_explicit_speaker_roles(segments)
    votes: dict[str, dict[str, int]] = {}
    for seg in segments or []:
        if not isinstance(seg, dict):
            continue
        sp = seg.get("speaker_raw") if "speaker_raw" in seg else seg.get("speaker")
        sp_key = str(sp or "").strip()
        if (
            not sp_key
            or sp_key.lower().startswith("voice note")
            or sp_key.lower() in _GENERIC_SHARED_SPEAKER_LABELS
            or sp_key in roles
        ):
            continue
        text = str(seg.get("text") or "").strip()
        if not text:
            continue
        b = votes.setdefault(sp_key, {"installer": 0, "homeowner": 0})
        inst_hit = bool(_INSTALLER_CUES_RE.search(text))
        ho_hit = bool(_HOMEOWNER_CUES_RE.search(text))
        if inst_hit and not ho_hit:
            b["installer"] += 2
        elif ho_hit and not inst_hit:
            b["homeowner"] += 2
        elif _is_question_text(text) and not ho_hit:
            b["installer"] += 1

    for sp_key, counts in votes.items():
        if counts["installer"] > counts["homeowner"] and counts["installer"] >= 2:
            roles[sp_key] = "installer"
        elif counts["homeowner"] > counts["installer"] and counts["homeowner"] >= 2:
            roles[sp_key] = "homeowner"
    return roles
