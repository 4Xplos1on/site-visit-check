"""SiteGate adapter for the pure conversation listener library.

Translates SiteGate transcript segments and active `PhotoRecord` items into
`{"active_discrepancies": [...]}` payloads that pass `VisitSession.apply_listener_proposals`
(`reonic/visit_state.py`) with zero unfaithful-quote or inactive-photo rejections.

Invariants enforced by this adapter:
- `claim_evidence.quote` is always a verbatim slice of ONE segment, >= 8 characters,
  matching whole-word boundaries (`(?<!\\w)...(?!\\w)`), with `turn_id` set to that segment's `turn_id`.
- `photo_evidence.photo_id` is always a real active SiteGate `photo_id` (never superseded).
- Measurement-only discrepancies carry NO `photo_evidence.photo_id` or `photo_evidence.file`.
- Equipment lookups delegate strictly to `reonic/partners.py` (zero model-memory fallback).
- Model calls take an injected `llm` callable; `llm=None` runs strictly offline.
"""
from __future__ import annotations

import concurrent.futures
import copy
import hashlib
import json
import os
import re
import tempfile
import threading
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Callable, Sequence

from .claims import (
    LlmCallable,
    extract_from_lines_llm,
    extract_from_lines_offline,
    extract_json_object,
    infer_speaker_roles_offline,
    resolve_explicit_speaker_roles,
    strip_currency_figures,
)
from .crosscheck import (
    compute_planner_values,
    evaluate_crosschecks,
    normalize_photo_finding,
    sanitize_discrepancy,
)

EquipmentLookupCallable = Callable[[str, str], dict[str, Any]]

_LEGACY_CABINET_CUE_LABELS: dict[str, str] = {
    "wooden_meter_board": "wooden or Pertinax mounting board",
    "porcelain_screw_fuses": "screw-in DIAZED/NEOZED porcelain fuses",
    "legacy_ferraris_meter": "legacy mechanical Ferraris meter",
    "vintage_pre1965_wiring": "pre-1965 wiring",
    "undersized_hallway_cabinet": "undersized hallway cabinet without spare space",
}

_YEAR_TOKEN_RE = re.compile(r"\b(19[5-9]\d|20[0-2]\d)\b")
_MIN_SITEGATE_QUOTE_LEN = 8
_LLM_CHUNK_SIZE = 40

# Canonical Reonic h360Offer item IDs and title fallbacks per listener discrepancy rule.
# For heating fuel / power rating, check explicit heating-fuel/power item titles first (custom schemas),
# then fall back to the fillable boiler-room notes item in Reonic's h360Offer schema (`f2efc498-...`);
# keep None when a custom schema has no matching item.
_LISTENER_RULE_ITEM_SPECS: dict[str, tuple[str | None, tuple[str, ...], bool]] = {
    # rule_id: (canonical_reonic_id, title_hints, prefer_title_first)
    "hot_water_tank_mismatch": (
        "c471ba62-0806-5e4d-9131-185f16d6cde8",
        ("how is hot water supplied", "hot water"),
        False,
    ),
    "heater_fuel_mismatch": (
        "d4af4152-9ee4-5e58-9dce-33e86e52124a",
        ("heating fuel", "heater fuel", "current heating fuel", "existing heating fuel"),
        True,
    ),
    "heater_power_mismatch": (
        "d4af4152-9ee4-5e58-9dce-33e86e52124a",
        ("rated heat output", "heater power", "boiler output", "heating output"),
        True,
    ),
    "meter_cabinet_vs_claim": (
        "3b4348d8-a9b0-525a-9ee7-8202a1121135",
        ("meter cabinet replacement", "meter cabinet"),
        False,
    ),
    "fuse_type_mismatch": (
        "3b4348d8-a9b0-525a-9ee7-8202a1121135",
        ("meter cabinet replacement", "meter cabinet"),
        False,
    ),
    "free_meter_slot_mismatch": (
        "3b4348d8-a9b0-525a-9ee7-8202a1121135",
        ("meter cabinet replacement", "meter cabinet"),
        False,
    ),
    "electrics_age_vs_cabinet": (
        "3b4348d8-a9b0-525a-9ee7-8202a1121135",
        ("meter cabinet replacement", "meter cabinet"),
        False,
    ),
    "roof_asbestos_warning": (
        "f8b590ff-224c-5eba-9502-bcc41cc93584",
        ("tile type", "roof tile"),
        False,
    ),
    "roof_tile_mismatch": (
        "f8b590ff-224c-5eba-9502-bcc41cc93584",
        ("tile type", "roof tile"),
        False,
    ),
    "solar_thermal_mismatch": (
        "e1a7e168-bb55-5bac-85e8-e887c82c5090",
        ("solar thermal system", "solar thermal"),
        False,
    ),
    "existing_pv_mismatch": (
        "bc769f23-5f28-5037-a5d3-1702f3248d88",
        ("existing pv",),
        False,
    ),
    "hp_distance_estimate_vs_measurement": (
        "afdd4ad2-67b8-5243-816c-a4d456315c6d",
        ("neighbouring buildings", "neighboring buildings"),
        False,
    ),
    "buffer_tank_clearance_constraint": (
        "02962ecf-d72e-5571-b8d8-9d22a9c0a90e",
        ("narrowest and lowest passage",),
        False,
    ),
    "heat_pump_outdoor_unit_mismatch": (
        "590f2bc8-9e36-59d8-9a33-97c5f0a92c61",
        ("more information about the outdoor area", "outdoor area"),
        False,
    ),
    "battery_space_mismatch": (
        "964aef9d-9e32-581f-8206-d86f5415876b",
        ("other customer wishes", "battery"),
        False,
    ),
    "additional_meter_not_photographed": (
        "bd38df96-9367-5adc-8c34-ce03b44eb6f5",
        ("meter number",),
        False,
    ),
}

_NAMEPLATE_POWER_LOCK = threading.Lock()
_NAMEPLATE_POWER_CACHE_BY_SHA: dict[str, float | None] = {}


def resolve_listener_target_item_id(
    rule_id_or_code: Any,
    *,
    schema: Any = None,
    fallback_target: str | None = None,
) -> str | None:
    """Resolve the matching checklist `target_item_id` for a listener discrepancy rule.

    - When `schema` is None: returns the canonical Reonic h360Offer item UUID if known (or `fallback_target`).
    - When `schema` is provided: validates against `schema.items_by_id` (supporting custom schemas via title
      matching) and returns `None` only when the schema has no matching item.
    """
    items_by_id = getattr(schema, "items_by_id", None) if schema is not None else None
    fillable = getattr(schema, "fillable_items", None) if schema is not None else None

    if fallback_target:
        ft = str(fallback_target).strip()
        if items_by_id is None or ft in items_by_id:
            return ft

    raw = str(rule_id_or_code or "").strip().lower()
    if raw.startswith("listener_"):
        raw = raw[len("listener_") :]

    spec_entry = _LISTENER_RULE_ITEM_SPECS.get(raw)
    if spec_entry is None:
        if "hot_water" in raw:
            spec_entry = _LISTENER_RULE_ITEM_SPECS["hot_water_tank_mismatch"]
        elif "heater_fuel" in raw or "fuel" in raw:
            spec_entry = _LISTENER_RULE_ITEM_SPECS["heater_fuel_mismatch"]
        elif "heater_power" in raw or "power_mismatch" in raw or "output" in raw:
            spec_entry = _LISTENER_RULE_ITEM_SPECS["heater_power_mismatch"]
        elif "meter_cabinet" in raw or "fuse_type" in raw or "meter_slot" in raw:
            spec_entry = _LISTENER_RULE_ITEM_SPECS["meter_cabinet_vs_claim"]
        elif "roof" in raw or "tile" in raw:
            spec_entry = _LISTENER_RULE_ITEM_SPECS["roof_asbestos_warning"]
        elif "solar_thermal" in raw:
            spec_entry = _LISTENER_RULE_ITEM_SPECS["solar_thermal_mismatch"]
        elif "existing_pv" in raw:
            spec_entry = _LISTENER_RULE_ITEM_SPECS["existing_pv_mismatch"]
        else:
            return None

    canon_id, title_hints, prefer_title_first = spec_entry
    if items_by_id is None:
        return canon_id

    def _find_by_title() -> str | None:
        search_pool = list(fillable or getattr(schema, "items_in_order", []) or [])
        for hint in title_hints:
            h_low = hint.lower()
            for it in search_pool:
                if getattr(it, "type", "") == "Signature":
                    continue
                if h_low in str(getattr(it, "title", "") or "").lower():
                    return str(it.id)
        return None

    if prefer_title_first:
        by_title = _find_by_title()
        if by_title:
            return by_title
        if canon_id and canon_id in items_by_id:
            return canon_id
        return None

    if canon_id and canon_id in items_by_id:
        return canon_id
    return _find_by_title()


def _infer_conflict_item_value(
    spec: Any,
    ld: dict[str, Any],
    ld_text: str,
) -> tuple[Any, list[str]] | None:
    """Compute a schema-conformant `(value, part_ids)` for an unknown item turned to `conflict`."""
    itype = str(getattr(spec, "type", "") or "")
    opts = list(getattr(spec, "option_texts", []) or [])
    rule = str(ld.get("rule_id") or ld.get("code") or "").strip().lower()
    if rule.startswith("listener_"):
        rule = rule[len("listener_") :]
    ce = ld.get("claim_evidence") or {}
    pe = ld.get("photo_evidence") or {}
    obs = str(pe.get("observed_value") or "").strip()
    obs_low = obs.lower()
    said = str(ce.get("value_display") or "").strip()

    def _match_opt(cand: str) -> tuple[str, list[str]] | None:
        pid = spec.part_id_for_text(cand)
        if pid:
            for opt in opts:
                if opt.lower() == cand.lower():
                    return opt, [pid]
            return cand, [pid]
        return None

    if itype == "Freetext":
        if said and obs:
            summary = f"Said: {said}; seen: {obs}"
        elif obs:
            summary = obs
        elif said:
            summary = said
        else:
            summary = ld_text
        summary = strip_currency_figures(summary).replace("\u2014", " - ").replace("?", "").strip()
        return (summary[:400], []) if summary else None

    if itype == "Checkbox":
        if "hot_water" in rule:
            chosen: list[str] = []
            if any(k in obs_low for k in ("instantaneous", "instant", "no storage tank", "clage", "under-sink")):
                m = _match_opt("Instantaneous water heater")
                if m:
                    chosen.append(m[0])
            elif "storage tank" in obs_low or "hot-water tank" in obs_low or "hot water tank" in obs_low:
                m = _match_opt("Storage tank for hot water")
                if m:
                    chosen.append(m[0])
            if chosen:
                pids = [p for c in chosen for p in [spec.part_id_for_text(c)] if p]
                return chosen, pids
        return None

    if itype == "Radio":
        cand: str | None = None
        if rule in ("meter_cabinet_vs_claim", "fuse_type_mismatch", "free_meter_slot_mismatch", "electrics_age_vs_cabinet"):
            cand = "Yes"
        elif rule == "roof_asbestos_warning":
            cand = next((o for o in opts if o.lower().startswith("other")), None)
        elif rule == "roof_tile_mismatch":
            for o in opts:
                if o.lower() in obs_low or obs_low.replace("tile type:", "").strip() in o.lower():
                    cand = o
                    break
        elif rule in ("solar_thermal_mismatch", "existing_pv_mismatch"):
            cand = "Yes" if "yes" in obs_low else ("No" if "no" in obs_low else None)
        elif rule == "hp_distance_estimate_vs_measurement":
            auth = ld.get("authoritative_value") if isinstance(ld.get("authoritative_value"), dict) else {}
            dist_m = auth.get("distance_m")
            if isinstance(dist_m, (int, float)):
                if dist_m < 5:
                    cand = "< 5 m"
                elif dist_m < 10:
                    cand = "5-10 m"
                elif dist_m < 20:
                    cand = "10-20 m"
                elif dist_m <= 50:
                    cand = "20-50 m"
                else:
                    cand = "Detached, over 50 m"
        if cand:
            return _match_opt(cand)
        return None

    return None


def apply_listener_conflict_hook(
    *,
    ld: dict[str, Any],
    schema: Any,
    items: dict[str, dict[str, Any]],
    transcript_segments: Sequence[dict[str, Any]],
    apply_item_status: bool = False,
    ld_text: str = "",
    user_overrides: dict[str, Any] | None = None,
    ev_list: list[dict[str, Any]] | None = None,
    target_item_id: str | None = None,
) -> tuple[str | None, list[dict[str, Any]]]:
    """Pure listener-side implementation for SiteGate's single constraints.py hook.

    1. Resolves `target_item_id` against `schema` (keeping `None` only when custom schema has no match).
    2. Builds complete `ev_list` carrying verbatim `quote`, `turn_id`, `timeSeconds` (when timed),
       `speaker`, and photo `file` (plus both values in `value` / `observed_value`).
    3. When `apply_item_status=True` on an open conflict, flips `items[target_item_id]` to
       `status="conflict"` (never overwriting Signature or rep-overridden items) and keeps both
       sources in the item's `evidence`.
    """
    ld_code = str(ld.get("code") or ld.get("rule_id") or "")
    resolved_target = (
        target_item_id
        if (target_item_id is not None and target_item_id in getattr(schema, "items_by_id", {}))
        else resolve_listener_target_item_id(
            ld_code,
            schema=schema,
            fallback_target=ld.get("target_item_id"),
        )
    )

    if ev_list is None:
        ce = ld.get("claim_evidence") or {}
        pe = ld.get("photo_evidence") or {}
        out_ev: list[dict[str, Any]] = []
        raw_quote = str(ce.get("quote") or "").strip()
        if raw_quote:
            # Backfill missing turn_id, timeSeconds, or speaker directly from transcript_segments
            matched_seg: dict[str, Any] | None = None
            raw_tid = ld.get("verified_turn_id") or ce.get("turn_id") or ce.get("line_id")
            if raw_tid:
                for seg in transcript_segments or ():
                    if isinstance(seg, dict) and str(seg.get("turn_id") or seg.get("line_id") or "") == str(raw_tid):
                        matched_seg = seg
                        break
            if matched_seg is None:
                q_pat = re.compile(r"(?<!\w)" + re.escape(raw_quote) + r"(?!\w)", flags=re.IGNORECASE)
                for seg in transcript_segments or ():
                    if isinstance(seg, dict) and q_pat.search(str(seg.get("text") or "")):
                        matched_seg = seg
                        break
            if matched_seg is None:
                q_low = raw_quote.lower()
                for seg in transcript_segments or ():
                    if isinstance(seg, dict) and q_low and q_low in str(seg.get("text") or "").lower():
                        matched_seg = seg
                        break

            eff_turn_id = (
                ld.get("verified_turn_id")
                or ce.get("turn_id")
                or (matched_seg.get("turn_id") if matched_seg else None)
                or ce.get("line_id")
            )
            if not eff_turn_id and matched_seg is not None:
                for idx_s, seg in enumerate(transcript_segments or (), start=1):
                    if seg is matched_seg:
                        eff_turn_id = f"ln_{idx_s:04d}"
                        break

            ts_raw = ce.get("timeSeconds")
            if ts_raw is None:
                ts_raw = ce.get("ts_sec")
            if ts_raw is None and matched_seg is not None:
                ts_raw = matched_seg.get("timeSeconds") if "timeSeconds" in matched_seg else matched_seg.get("ts_sec")
            ts_val: float | None = None
            if ts_raw is not None:
                try:
                    ts_val = round(float(ts_raw), 2)
                except (TypeError, ValueError):
                    ts_val = None

            speaker_val = (
                ce.get("speaker")
                or ce.get("speaker_raw")
                or (matched_seg.get("speaker") if matched_seg else None)
                or (matched_seg.get("speaker_raw") if matched_seg else None)
                or ce.get("speaker_role")
            )
            speaker_str = str(speaker_val).strip() if speaker_val is not None and str(speaker_val).strip() else None

            tr_ev: dict[str, Any] = {
                "type": "transcript",
                "quote": raw_quote,
                "turn_id": eff_turn_id,
            }
            if ts_val is not None:
                tr_ev["timeSeconds"] = ts_val
            if speaker_str:
                tr_ev["speaker"] = speaker_str
            if ce.get("value_display"):
                tr_ev["value"] = strip_currency_figures(str(ce["value_display"]))
            out_ev.append(tr_ev)

        if pe.get("file"):
            ph_ev: dict[str, Any] = {"type": "photo", "file": pe["file"]}
            if pe.get("observed_value"):
                ph_ev["observed_value"] = strip_currency_figures(str(pe["observed_value"]))
            out_ev.append(ph_ev)
    else:
        out_ev = list(ev_list)

    if (
        apply_item_status
        and resolved_target
        and resolved_target in items
        and resolved_target not in (user_overrides or {})
        and items[resolved_target].get("type") != "Signature"
    ):
        row = items[resolved_target]
        spec = getattr(schema, "items_by_id", {}).get(resolved_target)
        # Merge both sources into the checklist row's evidence (deduplicated)
        existing_ev = list(row.get("evidence") or [])
        seen_sigs = {json.dumps(e, sort_keys=True, ensure_ascii=False) for e in existing_ev if isinstance(e, dict)}
        for ev in out_ev:
            if not isinstance(ev, dict):
                continue
            sig = json.dumps(ev, sort_keys=True, ensure_ascii=False)
            if sig not in seen_sigs:
                seen_sigs.add(sig)
                existing_ev.append(ev)
        row["evidence"] = existing_ev

        ce = ld.get("claim_evidence") or {}
        pe = ld.get("photo_evidence") or {}
        said_val = strip_currency_figures(str(ce.get("value_display") or "")).strip()
        seen_val = strip_currency_figures(str(pe.get("observed_value") or "")).strip()
        conflict_note = (
            f"CONFLICT: Said '{said_val}'; seen '{seen_val}'."
            if (said_val and seen_val)
            else (ld_text or "CONFLICT between spoken statement and site photo.")
        ).replace("\u2014", " - ").replace("?", "")

        cur_val = row.get("value")
        has_valid_val = (
            (isinstance(cur_val, list) and len(cur_val) > 0)
            or (isinstance(cur_val, str) and bool(cur_val.strip()))
        )
        if has_valid_val:
            row["status"] = "conflict"
            row["note"] = conflict_note
            if float(row.get("confidence") or 0.0) <= 0.0:
                row["confidence"] = 0.85
        elif spec is not None:
            inferred = _infer_conflict_item_value(spec, ld, ld_text)
            if inferred is not None:
                new_val, new_pids = inferred
                row["status"] = "conflict"
                row["value"] = new_val
                row["part_ids"] = new_pids
                row["confidence"] = 0.85
                row["note"] = conflict_note

    return resolved_target, out_ev


def _resolve_local_photo_path(photo_file: str) -> Path | None:
    if not photo_file:
        return None
    safe_name = Path(photo_file).name
    candidates: list[Path] = []
    try:
        from reonic.visit_state import visit_store_dir_from_env

        store_dir = visit_store_dir_from_env()
        if store_dir is not None:
            candidates.append(store_dir / "uploads" / safe_name)
    except Exception:
        pass
    candidates.append(Path(tempfile.gettempdir()) / "sitegate_uploads" / safe_name)
    try:
        from reonic.schema import resolve_images_dir

        img_dir = resolve_images_dir(allow_missing=True)
        if img_dir is not None:
            candidates.append(img_dir / safe_name)
    except Exception:
        pass
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _enrich_nameplate_power_kw_blind(
    photo_findings: list[dict[str, Any]],
    active_claims: dict[str, dict[str, Any]],
    active_measurements: dict[str, dict[str, Any]],
    active_meta: dict[str, dict[str, str]],
    *,
    llm: LlmCallable | None,
    allow_cache_replay: bool = False,
    allow_live_vision: bool = False,
) -> None:
    """100% blind, sha256-cached nameplate kW reader when a live server visit has a spoken power rating
    and an active nameplate photo whose fast triage did not extract `rated_output_kw`.

    - Makes live vision calls ONLY when `llm` is a live `make_sitegate_llm()` callable or
      `allow_live_vision=True` (propagated from a live cached transcript state when a fresh
      photo arrives after transcript caching; never in offline or stub-LLM tests).
    - When `allow_cache_replay=True` (e.g. cache-hit departure replays where `llm=None`),
      reuses any previously cached sha256 reading with zero network calls.
    - Passes ZERO transcript text to vision (preserves Council #21 Modality Firewall).
    - Caches by exact photo sha256 so repeated turns on the same photo cost 0 ms while fresh
      photo bytes always get a genuine blind vision read.
    """
    is_live = bool(allow_live_vision or (llm is not None and getattr(llm, "_is_live_sitegate_llm", False)))
    if not is_live and not allow_cache_replay:
        return

    # Whenever a live run already knows a nameplate's rated_output_kw (e.g. from fast_nudge silent_hint
    # or visual_facts), record it in the sha256 cache so subsequent cache-hit replays (where demo_server
    # reuses cached triage without preliminary_nudge.silent_hint and calls analyze_listener_visit with llm=None)
    # still have the exact rated_output_kw with zero network calls.
    if is_live:
        for pf in photo_findings:
            if (
                pf.get("scene") == "heater_nameplate"
                and pf.get("photo_usable") not in ("retake", "not_checked")
                and pf.get("rated_output_kw") is not None
            ):
                pid_known = str(pf.get("photo_id") or "")
                sha_known = str((active_meta.get(pid_known) or {}).get("sha256") or "").strip()
                if sha_known:
                    try:
                        kw_val = round(float(pf["rated_output_kw"]), 2)
                    except (TypeError, ValueError):
                        kw_val = None
                    if kw_val is not None:
                        with _NAMEPLATE_POWER_LOCK:
                            _NAMEPLATE_POWER_CACHE_BY_SHA[sha_known] = kw_val

    if "heater_power" not in active_claims and "heater_power" not in active_measurements:
        return

    targets = [
        pf
        for pf in photo_findings
        if pf.get("scene") == "heater_nameplate"
        and pf.get("photo_usable") not in ("retake", "not_checked")
        and pf.get("rated_output_kw") is None
        and pf.get("file")
    ]
    if not targets:
        return

    for pf in targets:
        pfile = str(pf.get("file") or "")
        pid = str(pf.get("photo_id") or "")
        sha = str((active_meta.get(pid) or {}).get("sha256") or "").strip()

        if sha:
            with _NAMEPLATE_POWER_LOCK:
                if sha in _NAMEPLATE_POWER_CACHE_BY_SHA:
                    cached_val = _NAMEPLATE_POWER_CACHE_BY_SHA.get(sha)
                    if cached_val is not None:
                        pf["rated_output_kw"] = cached_val
                    continue

        img_path = _resolve_local_photo_path(pfile)
        if img_path is None:
            continue
        if not sha:
            try:
                sha = hashlib.sha256(img_path.read_bytes()).hexdigest()
            except OSError:
                continue

        with _NAMEPLATE_POWER_LOCK:
            cached_hit = sha in _NAMEPLATE_POWER_CACHE_BY_SHA
            cached_val = _NAMEPLATE_POWER_CACHE_BY_SHA.get(sha)
        if cached_hit:
            if cached_val is not None:
                pf["rated_output_kw"] = cached_val
            continue

        if not is_live:
            continue

        parsed_kw: float | None = None
        try:
            from google import genai  # type: ignore
            from reonic.baseline import load_resized_jpeg_bytes, make_gemini_clients

            client, _beta, _auth = make_gemini_clients()
            raw_bytes = load_resized_jpeg_bytes(img_path, max_dim=768)
            prompt = (
                "Read ONLY what is printed on this heating equipment nameplate (Typenschild). "
                "Extract the rated heat output in kW (Nennwaermeleistung / Rated heat output). "
                'Return ONLY compact JSON: {"rated_output_kw": <number or null>}. '
                "Return null if no kW heat output rating is clearly printed."
            )
            cfg = genai.types.GenerateContentConfig(
                thinking_config=genai.types.ThinkingConfig(thinking_level="LOW"),
                response_mime_type="application/json",
                temperature=0,
            )
            resp = client.models.generate_content(
                model="gemini-4-hydrogen",
                contents=[genai.types.Part.from_bytes(data=raw_bytes, mime_type="image/jpeg"), prompt],
                config=cfg,
            )
            obj = extract_json_object(getattr(resp, "text", None) or "")
            raw_kw = obj.get("rated_output_kw")
            if raw_kw is not None and not isinstance(raw_kw, bool):
                val = float(str(raw_kw).strip().replace(",", "."))
                if 1.0 <= val <= 500.0:
                    parsed_kw = round(val, 2)
        except Exception:
            parsed_kw = None

        with _NAMEPLATE_POWER_LOCK:
            _NAMEPLATE_POWER_CACHE_BY_SHA[sha] = parsed_kw
        if parsed_kw is not None:
            pf["rated_output_kw"] = parsed_kw


def lookup_equipment_spec_via_partners(
    manufacturer: str,
    exact_model: str,
    *,
    allow_keyless: bool = True,
) -> dict[str, Any]:
    """Delegate equipment spec lookups strictly to SiteGate's `reonic/partners.py`."""
    from reonic.partners import fetch_tavily_equipment_spec

    return fetch_tavily_equipment_spec(
        manufacturer=manufacturer,
        exact_model=exact_model,
        allow_keyless=allow_keyless,
    )


def equipment_spec_to_model_lookup(spec: dict[str, Any] | None) -> dict[str, Any] | None:
    """Convert a `reonic/partners.py` equipment spec result into a cross-check year range.

    Strictly follows Step 1 v5:
    - Never guesses from model memory.
    - Returns None if the exact model was not verified or if sources disagree on production years.
    - Marks every returned range `is_estimate=True` and `always_confirm=True`.
    """
    if not isinstance(spec, dict):
        return None
    if spec.get("status") != "verified_confirm":
        return None
    if spec.get("disagreements"):
        return None

    primary = spec.get("primary_source") or {}
    raw_years = list(primary.get("years") or [])
    if not raw_years:
        for src in spec.get("sources") or []:
            raw_years.extend(src.get("years") or [])

    parsed_years: list[int] = []
    for item in raw_years:
        for match in _YEAR_TOKEN_RE.findall(str(item)):
            y = int(match)
            if 1950 <= y <= 2026:
                parsed_years.append(y)

    if not parsed_years:
        return None

    citations = [
        {
            "url": s.get("url"),
            "title": s.get("title"),
            "source_tier": s.get("source_tier"),
            "published_date": s.get("published_date"),
        }
        for s in (spec.get("sources") or [])
        if s.get("url")
    ]
    return {
        "ok": True,
        "year_min": min(parsed_years),
        "year_max": max(parsed_years),
        "source": str(spec.get("mode") or "tavily_partners"),
        "is_estimate": True,
        "always_confirm": True,
        "citations": citations,
    }


def _extract_segments_list(segments: Any) -> list[dict[str, Any]]:
    if isinstance(segments, dict):
        raw_list = segments.get("segments") or []
    elif isinstance(segments, Sequence) and not isinstance(segments, (str, bytes)):
        raw_list = list(segments)
    else:
        raw_list = []

    normalized: list[dict[str, Any]] = []
    for idx, seg in enumerate(raw_list, start=1):
        if not isinstance(seg, dict):
            continue
        text = str(seg.get("text") or "").strip()
        if not text:
            continue
        raw_turn_id = seg.get("turn_id")
        turn_id = str(raw_turn_id).strip() if raw_turn_id is not None and str(raw_turn_id).strip() else None
        line_id = turn_id or str(seg.get("line_id") or f"ln_{idx:04d}")
        ts_raw = seg.get("timeSeconds") if "timeSeconds" in seg else seg.get("ts_sec")
        ts_sec: float | None
        if ts_raw is None:
            ts_sec = None
        else:
            try:
                ts_sec = round(float(ts_raw), 2)
            except (TypeError, ValueError):
                ts_sec = None
        sp_raw = seg.get("speaker") if "speaker" in seg else seg.get("speaker_raw")
        speaker_raw = str(sp_raw).strip() if sp_raw is not None and str(sp_raw).strip() else None
        normalized.append(
            {
                "line_id": line_id,
                "turn_id": turn_id,
                "ts_sec": ts_sec,
                "speaker_raw": speaker_raw,
                "text": text,
                "source": str(seg.get("source") or "transcript"),
            }
        )
    return normalized


def _photo_to_dict(photo: Any) -> dict[str, Any] | None:
    if isinstance(photo, dict):
        return dict(photo)
    if hasattr(photo, "to_dict") and callable(photo.to_dict):
        return dict(photo.to_dict())
    return None


def _map_quality_to_usable(quality: str) -> str:
    q = str(quality or "").strip().lower()
    if q == "good":
        return "good"
    if q in ("minor_issue", "usable_minor_issue"):
        return "usable_minor_issue"
    if q in ("retake_required", "retake"):
        return "retake"
    if q == "not_checked":
        return "not_checked"
    return "usable_minor_issue"


_TANK_POSITIVE_CUES = (
    "storage tank",
    "dhw cylinder",
    "hot water tank",
    "hot-water tank",
    "hot water cylinder",
    "hot-water cylinder",
    "warmwasserspeicher",
)
_TANK_NEGATIVE_CUES = (
    "no storage tank",
    "no hot water tank",
    "no hot-water tank",
    "no dhw tank",
    "no dhw cylinder",
    "no tank",
    "without storage tank",
    "without a storage tank",
    "without a tank",
    "tankless",
)
_INSTANTANEOUS_DHW_CUES = (
    "instantaneous water heater",
    "instantaneous heater",
    "instant water heater",
    "instant heater",
    "durchlauferhitzer",
    "under-sink water heater",
    "under sink water heater",
    "under-sink heater",
    "under sink heater",
    "decentralized dhw",
    "decentralized electric water heater",
    "decentralized water heater",
    "point-of-use water heater",
    "point of use water heater",
    "tankless water heater",
    "tankless",
)
_INSTANTANEOUS_DHW_BRANDS = ("clage",)

_OUTDOOR_SPOT_CATEGORIES = frozenset(
    {
        "outdoor_hp_location",
        "outdoor_unit_spot",
        "outdoor-unit-spot",
        "heat_pump_outdoor",
        "outdoor_unit",
    }
)
_OUTDOOR_DEGRADED_QUALITY_ISSUES = frozenset(
    {
        "blur",
        "dark",
        "obstructed",
        "finger_obstruction",
        "too_zoomed_in",
        "flash_glare",
        "sun_glare",
        "brochure_or_screen_not_hardware",
        "off_topic_cannot_tell",
    }
)
_OUTDOOR_HARDWARE_UNIT_RE = re.compile(
    r"\b(?:"
    r"compressor(?:\s+unit|\s+housing)?|kompressor|"
    r"fan\s+grilles?|fan\s+grills?|l[uü]ftergitter|"
    r"condenser(?:\s+unit)?|evaporator|"
    r"monobloc[k]?(?:\s+(?:heat[\s-]*pump|unit))?|"
    r"split\s+unit|ac\s+unit|air\s+condition(?:er|ing)(?:\s+outdoor\s+unit|\s+unit)?|"
    r"existing\s+(?:heat[\s-]*pump|outdoor[\s-]*unit|hp\s+(?:outdoor\s+)?unit|au(?:ß|ss)eneinheit|w[aä]rmepumpe)"
    r")\b",
    re.IGNORECASE,
)
_OUTDOOR_UNIT_MENTION_RE = re.compile(
    r"\b(?:"
    r"(?:outdoor|exterior|external|air[\s-]+to[\s-]+water)\s+(?:heat[\s-]*pump|w[aä]rmepumpe|hp)(?:\s+(?:outdoor\s+)?unit)?|"
    r"(?:heat[\s-]*pump|w[aä]rmepumpe|hp)\s+(?:outdoor\s+)?unit|"
    r"heat[\s-]*pump|w[aä]rmepumpe|"
    r"(?:outdoor|exterior|external)[\s-]*unit|"
    r"au(?:ß|ss)eneinheit"
    r")\b",
    re.IGNORECASE,
)
_UNIT_NEGATION_PREFIX_RE = re.compile(
    r"(?:\b(?:no|without|not\s+an?|missing|empty\s+of|kein(?:e|en)?|ohne)\s+(?:existing\s+|installed\s+|visible\s+|a\s+|an\s+|the\s+)?)$",
    re.IGNORECASE,
)
_UNIT_PLANNED_PREFIX_RE = re.compile(
    r"(?:\b(?:for|f[uü]r|planned|geplante[rn]?|proposed|marked|future|potential|intended|target|possible|desired|new|"
    r"suitable\s+for|space\s+for|area\s+for|spot\s+for|location\s+for|pad\s+for|clearance\s+for|rules\s+for|placement\s+for|"
    r"installing|placing|mounting|siting)\s+(?:a\s+|an\s+|the\s+|eine[rn]?\s+|potential\s+|planned\s+|proposed\s+|future\s+|new\s+|outdoor\s+|hp\s+){0,3})$",
    re.IGNORECASE,
)
_UNIT_LOCATION_SUFFIX_RE = re.compile(
    r"^\s*(?:location|spot|area|space|footprint|pad|placement|"
    r"installation\s+(?:area|spot|site|location|space|pad)|"
    r"site|zone|position|clearance|setback|routing|mounting\s+(?:area|spot|location)|"
    r"standort|platz|aufstellort)\b",
    re.IGNORECASE,
)
_OUTDOOR_UNIT_INSTALLED_VERB_RE = re.compile(
    r"\b(?:unit|heat[\s-]*pump|w[aä]rmepumpe|au(?:ß|ss)eneinheit)\s+(?:is\s+|ist\s+)?(?:already\s+|bereits\s+)?(?:installed|mounted|standing|placed|present|visible|sichtbar|montiert)\b",
    re.IGNORECASE,
)
_OUTDOOR_UNCERTAIN_OR_AMBIGUOUS_RE = re.compile(
    r"\b(?:"
    r"cannot\s+tell|can't\s+tell|unclear|unsure|not\s+clear|not\s+sure|uncertain|ambiguous|doubt|"
    r"hard\s+to\s+(?:see|tell)|difficult\s+to\s+(?:see|tell)|cannot\s+see|can't\s+see|not\s+visible|"
    r"too\s+far|distant|partially\s+visible|hidden|"
    r"obscured|obstructed|blocked|shadowed|shaded|blurry|blur|glare|"
    r"covered|tarp|tarped|tarpaulin|clutter(?:ed)?|retake|unusable|"
    r"possibly|might\s+be|could\s+be|maybe|review\s+details|unidentified|"
    r"equipment|machine|appliance|device|enclosure|housing|casing|cabinet|wallbox|"
    r"ventilation\s+unit|air\s+handler|"
    r"(?:white|grey|gray|metal|large|small|square|rectangular|plastic|electrical|utility|wall|outdoor|unknown)\s+box|"
    r"(?:possible|unknown|unidentified|small|large|old|grey|gray|white|metal)\s+unit|"
    r"unknown\s+object|object\s+(?:against|near|by|on|in)|something"
    r")\b",
    re.IGNORECASE,
)
_BOX_AMBIGUOUS_UNIT_RE = re.compile(
    r"\b(?:"
    r"box|unit|pump|fan|heater|boiler|equipment|machine|appliance|device|"
    r"enclosure|housing|casing|cabinet|module|tank|cylinder|apparatus|"
    r"tarp|tarpaulin|cover(?:ed)?|object|clutter|obstacle|unknown|wallbox"
    r")\b",
    re.IGNORECASE,
)
_OUTDOOR_EXPLICIT_EMPTY_RE = re.compile(
    r"\b(?:"
    r"no\s+(?:outdoor\s+)?(?:heat[\s-]*pump|unit)\b|"
    r"without\s+(?:an?\s+)?(?:outdoor\s+)?(?:heat[\s-]*pump|unit)\b|"
    r"empty\s+(?:planned\s+)?(?:spot|footprint|lawn|yard|pad|area|space)\b|"
    r"survey\s+stakes?|wooden\s+stakes?|staked\s+footprint|"
    r"marked\s+(?:installation\s+)?(?:area|space|spot|footprint|pad)|"
    r"planned\s+(?:hp|heat[\s-]*pump|outdoor)\s+(?:footprint|spot|location|pad|placement)|"
    r"marking\s+the\s+(?:hp|heat[\s-]*pump)\s+footprint|"
    r"proposed\s+outdoor\s+(?:hp|heat[\s-]*pump)"
    r")",
    re.IGNORECASE,
)
_OUTDOOR_SURFACE_FEATURE_RE = re.compile(
    r"\b(?:"
    r"wall|facade|house|building|exterior|lawn|grass|garden|yard|backyard|side\s+yard|"
    r"patio|terrace|decking|walkway|pathway|gravel|passage|alley|driveway|courtyard|"
    r"paving|paved|concrete(?:\s+pad)?|slab|ground|soil|fence|hedge|window|stakes?|"
    r"boundary|property\s+line|neighbo[u]?r|clearance|setback|spacing|distance|footprint|pad|scale|corner"
    r")\b",
    re.IGNORECASE,
)
_OUTDOOR_CLEAR_CONTEXT_RE = re.compile(
    r"\b(?:"
    r"visible|clear\s+view|clearance|setback|distance|access|narrow|"
    r"empty|blank|open|flat|level|marked|stakes?|proposed|planned|"
    r"placement|for\s+(?:potential\s+)?(?:outdoor\s+)?(?:heat[\s-]*pump|hp|outdoor\s+unit)|"
    r"sloped|paved|verify|check\s+(?:minimum\s+|neighbor\s+|access|clearance)"
    r")\b",
    re.IGNORECASE,
)
_OUTDOOR_BOILERPLATE_RE = re.compile(
    r"^(?:checked(?:\s*\(cached\))?:\s*shows\s+outdoor\s+(?:heat[\s-]*pump|hp|unit)\s+(?:location|spot)(?:\s*\([^)]*\))?|"
    r"outdoor\s+(?:heat[\s-]*pump|hp|unit)\s+(?:location|spot)|"
    r"photo\s+verified\.?|"
    r"saved\s*\([^)]*\))$",
    re.IGNORECASE,
)


def _norm_explicit_outdoor_present(raw: Any) -> str | None:
    if raw is True:
        return "yes"
    if raw is False:
        return "no"
    if raw is None:
        return None
    s = str(raw).strip().lower()
    if s in ("yes", "true", "present"):
        return "yes"
    if s in ("no", "false", "absent"):
        return "no"
    if s in ("unknown", "cannot_tell", "not_sure"):
        return "unknown"
    return None


def _text_names_outdoor_unit(text: str) -> bool:
    """Return True when text names a physically present outdoor heat-pump unit (not a planned spot)."""
    s = str(text or "").strip()
    if not s:
        return False
    for m in _OUTDOOR_HARDWARE_UNIT_RE.finditer(s):
        if not _UNIT_NEGATION_PREFIX_RE.search(s[: m.start()]):
            return True
    for m in _OUTDOOR_UNIT_INSTALLED_VERB_RE.finditer(s):
        if not _UNIT_NEGATION_PREFIX_RE.search(s[: m.start()]):
            return True
    for m in _OUTDOOR_UNIT_MENTION_RE.finditer(s):
        prefix = s[: m.start()]
        suffix = s[m.end() :]
        if _UNIT_NEGATION_PREFIX_RE.search(prefix):
            continue
        if _UNIT_PLANNED_PREFIX_RE.search(prefix):
            continue
        if _UNIT_LOCATION_SUFFIX_RE.search(suffix):
            continue
        return True
    return False


def _box_could_be_unit(label: str) -> bool:
    """Return True when a box/object label could plausibly be an installed unit or unknown hardware."""
    s = str(label or "").strip()
    if not s:
        return False
    for m in _BOX_AMBIGUOUS_UNIT_RE.finditer(s):
        prefix = s[: m.start()]
        suffix = s[m.end() :]
        if _UNIT_NEGATION_PREFIX_RE.search(prefix):
            continue
        if _UNIT_PLANNED_PREFIX_RE.search(prefix):
            continue
        if _UNIT_LOCATION_SUFFIX_RE.search(suffix):
            continue
        return True
    return False


def _extract_entity_labels(source: dict[str, Any]) -> list[str]:
    labels: list[str] = []
    for key in ("bounding_boxes", "boxes", "objects"):
        items = source.get(key)
        if not isinstance(items, list):
            continue
        for item in items:
            if isinstance(item, dict):
                lbl = str(item.get("label") or item.get("name") or "").strip()
            else:
                lbl = str(item or "").strip()
            if lbl:
                labels.append(lbl)
    return labels


def derive_outdoor_unit_present(
    photo_result: dict[str, Any] | None,
    preliminary_nudge: dict[str, Any] | None = None,
) -> str:
    """Derive `visual_facts.outdoor_unit_present` (`yes`, `no`, or `unknown`) from fast photo check
    or triage fields without editing any vision prompt text.

    Conservative anti-false-no contract:
    - `yes` when an outdoor-spot photo names a present unit in boxes, objects, or descriptive lines.
    - `no` ONLY when the photo is an outdoor-spot photo (`outdoor_hp_location` or alias), usable and
      visible, nothing names a unit, no uncertainty/obstruction/ambiguous-object cue is present, and
      the photo output gives concrete empty/planned outdoor-spot description (never boilerplate alone).
    - `unknown` otherwise (non-outdoor/indoor photos, degraded/retake photos, or vague lines).
    """
    src = photo_result if isinstance(photo_result, dict) else {}
    nudge = preliminary_nudge if isinstance(preliminary_nudge, dict) else {}
    vf = src.get("visual_facts") if isinstance(src.get("visual_facts"), dict) else {}

    explicit = _norm_explicit_outdoor_present(
        vf.get("outdoor_unit_present")
        if "outdoor_unit_present" in vf
        else (src.get("outdoor_unit_present") if "outdoor_unit_present" in src else nudge.get("outdoor_unit_present"))
    )
    if explicit is not None:
        return explicit

    raw_cat = str(src.get("category") or nudge.get("category") or "").strip().lower()
    if raw_cat not in _OUTDOOR_SPOT_CATEGORIES:
        return "unknown"

    quality = str(src.get("quality") or "").strip().lower()
    status = str(src.get("status") or nudge.get("status") or "").strip().lower()
    detail_vis = str(
        vf.get("detail_visibility")
        or src.get("detail_visibility")
        or nudge.get("detail_visibility")
        or ""
    ).strip().lower()
    q_issues = {
        str(q).strip().lower()
        for q in (list(src.get("quality_issues") or []) + list(nudge.get("quality_issues") or []))
        if str(q).strip()
    }
    if (
        quality in ("retake_required", "retake", "not_checked")
        or status in ("retake", "cannot_tell", "not_checked", "not_site_photo")
        or detail_vis in ("not_visible", "cannot_tell")
        or bool(q_issues & _OUTDOOR_DEGRADED_QUALITY_ISSUES)
    ):
        return "unknown"

    entity_labels = _extract_entity_labels(src) + _extract_entity_labels(nudge)
    for lbl in entity_labels:
        if _text_names_outdoor_unit(lbl):
            return "yes"

    all_lines = [
        str(nudge.get("silent_hint") or "").strip(),
        str(src.get("silent_hint") or "").strip(),
        str(src.get("one_line_reason") or "").strip(),
        str(nudge.get("receipt_text") or "").strip(),
        str(src.get("receipt_text") or "").strip(),
        str(nudge.get("receipt_label") or "").strip(),
        str(src.get("receipt_label") or "").strip(),
    ]
    non_empty_lines = [ln for ln in all_lines if ln]
    for ln in non_empty_lines:
        if _text_names_outdoor_unit(ln):
            return "yes"

    for lbl in entity_labels:
        if _box_could_be_unit(lbl):
            return "unknown"

    combined_all = " | ".join(non_empty_lines + entity_labels)
    if _OUTDOOR_UNCERTAIN_OR_AMBIGUOUS_RE.search(combined_all):
        return "unknown"

    if vf.get("staked_footprint_visible") is True or vf.get("empty_planned_spot") is True:
        return "no"

    descriptive_lines = [ln for ln in non_empty_lines if not _OUTDOOR_BOILERPLATE_RE.match(ln)]
    descriptive_blob = " | ".join(descriptive_lines + entity_labels)
    if not descriptive_blob:
        return "unknown"

    if _OUTDOOR_EXPLICIT_EMPTY_RE.search(descriptive_blob):
        return "no"

    # T2C live miss #2: a usable outdoor_hp_location photo with status="ok" (or good triage) and a
    # concrete outdoor-spot scene description with no unit words, no ambiguous boxes, and no doubt
    # cues gives "no" steadily even when the line omits a clearing keyword from _OUTDOOR_CLEAR_CONTEXT_RE.
    is_clean_ok = status in ("ok", "") and quality not in ("minor_issue", "usable_minor_issue")
    if _OUTDOOR_SURFACE_FEATURE_RE.search(descriptive_blob) and (
        is_clean_ok or _OUTDOOR_CLEAR_CONTEXT_RE.search(descriptive_blob)
    ):
        return "no"

    return "unknown"


def _infer_hot_water_visual_state(
    triage: dict[str, Any],
    preliminary_nudge: dict[str, Any] | None,
    *,
    cat: str,
    usable: str,
    hz_set: set[str],
    vf: dict[str, Any],
) -> tuple[bool, Any, str, str]:
    """Infer `(has_hw_cue, tank_vis, inst_vis, unit_label)` from a usable checked photo.

    Never upgrades `retake` or `not_checked` photos out of unknown ("can't tell" stays "can't tell").
    Works for both fresh live photo checks (with `preliminary_nudge`) and cached triages.
    """
    comp_scope = str(triage.get("component_scope") or "").strip().lower()
    hw_raw = vf.get("hot_water_supply")
    hw_str = " ".join(str(x) for x in hw_raw).lower() if isinstance(hw_raw, list) else str(hw_raw or "").lower()
    mfr = str(
        vf.get("manufacturer")
        or vf.get("brand")
        or (preliminary_nudge or {}).get("manufacturer")
        or ""
    ).strip()
    mfr_low = mfr.lower()
    fuel_low = str(
        vf.get("heater_fuel")
        or vf.get("fuel")
        or (preliminary_nudge or {}).get("heater_fuel")
        or ""
    ).strip().lower()

    desc_parts = [
        str(triage.get("one_line_reason") or "").strip(),
        str((preliminary_nudge or {}).get("silent_hint") or "").strip(),
        str((preliminary_nudge or {}).get("receipt_label") or "").strip(),
        str((preliminary_nudge or {}).get("receipt_text") or "").strip(),
        " ".join(
            str(b.get("label") or "").strip()
            for b in (triage.get("bounding_boxes") or [])
            if isinstance(b, dict) and b.get("label")
        ),
    ]
    desc_low = " | ".join(p.lower() for p in desc_parts if p)

    has_neg_tank_cue = any(k in desc_low for k in _TANK_NEGATIVE_CUES)
    reason_has_tank = (
        usable != "retake"
        and any(k in desc_low for k in _TANK_POSITIVE_CUES)
        and not has_neg_tank_cue
    )
    concrete_tank_yes = (
        vf.get("dhw_tank_visible") is True
        or "storage tank" in hw_str
        or "hot water tank" in hw_str
        or "hot-water tank" in hw_str
        or reason_has_tank
    )

    explicit_inst_struct = (
        "decentralized_dhw_under_sink" in hz_set
        or cat == "decentralized_dhw"
        or any(
            k in hw_str
            for k in (
                "instantaneous",
                "instant water heater",
                "instant heater",
                "under-sink",
                "under sink",
                "tankless",
                "durchlauferhitzer",
            )
        )
    )
    explicit_inst_desc = usable != "retake" and (
        any(k in desc_low for k in _INSTANTANEOUS_DHW_CUES)
        or (
            cat in ("heating_system", "heating", "indoor_hp_location", "heating_room", "decentralized_dhw")
            and (
                "electric water heater" in desc_low
                or ("water heater" in desc_low and mfr_low in _INSTANTANEOUS_DHW_BRANDS)
            )
            and not any(
                k in desc_low
                for k in (
                    "cylinder",
                    "storage tank",
                    "hot water tank",
                    "hot-water tank",
                    "warmwasserspeicher",
                    "combi boiler",
                )
            )
            and (
                mfr_low in _INSTANTANEOUS_DHW_BRANDS
                or any(b in desc_low for b in _INSTANTANEOUS_DHW_BRANDS)
                or fuel_low in ("electric", "electricity")
            )
        )
    )
    # Coarse vision enum `component_scope == "hot_water_tank"` must not override explicit
    # instantaneous/CLAGE cues (fast_nudge has no separate instantaneous-heater component_scope enum).
    sees_inst = bool(usable != "retake" and not concrete_tank_yes and (explicit_inst_struct or explicit_inst_desc))
    explicit_tank_yes = bool(concrete_tank_yes or (comp_scope == "hot_water_tank" and not sees_inst))

    if vf.get("hot_water_tank_visible") is not None:
        tank_vis: Any = vf["hot_water_tank_visible"]
    elif explicit_tank_yes:
        tank_vis = "yes"
    elif sees_inst or (usable != "retake" and has_neg_tank_cue and not explicit_tank_yes):
        tank_vis = "no"
    else:
        tank_vis = "unknown"

    inst_vis = "yes" if sees_inst else ("no" if explicit_tank_yes else "unknown")

    unit_label = ""
    if sees_inst:
        if mfr:
            unit_label = f"{mfr} electric instantaneous water heater"
        elif "under-sink" in desc_low or "under sink" in desc_low or "decentralized_dhw_under_sink" in hz_set:
            unit_label = "under-sink instantaneous water heater"
        else:
            unit_label = "instantaneous electric water heater"

    has_hw_cue = bool(explicit_tank_yes or sees_inst or vf.get("hot_water_tank_visible") is not None)
    return has_hw_cue, tank_vis, inst_vis, unit_label


def _triage_to_finding_payloads(
    photo_id: str,
    photo_file: str,
    object_label: str,
    triage: dict[str, Any],
    recorded_at: str = "",
    preliminary_nudge: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Map one SiteGate `PhotoTriage` dict to one or more listener finding payloads."""
    quality = str(triage.get("quality") or "not_checked").strip().lower()
    if quality == "not_checked":
        return []

    usable = _map_quality_to_usable(quality)
    cat = str(triage.get("category") or "other").strip().lower()
    hazards = [str(h).strip() for h in (triage.get("hazards") or []) if str(h).strip()]
    hz_set = set(hazards)
    q_issues = {str(q).strip() for q in (triage.get("quality_issues") or []) if str(q).strip()}
    vf = triage.get("visual_facts") if isinstance(triage.get("visual_facts"), dict) else {}
    ci = triage.get("cabinet_inspection") if isinstance(triage.get("cabinet_inspection"), dict) else {}

    # Detail visibility "cannot_tell" / "not_visible" stays cannot_tell — never upgrade to clear "no".
    detail_vis = str(vf.get("detail_visibility") or "").strip().lower()
    is_constructed = bool(triage.get("is_constructed") or vf.get("is_constructed"))
    base_meta: dict[str, Any] = {
        "photo_id": photo_id,
        "file": photo_file,
        "object_label": object_label,
        "captured_at": recorded_at,
        "is_constructed": is_constructed,
    }
    if triage.get("provenance") or vf.get("provenance"):
        base_meta["provenance"] = str(triage.get("provenance") or vf.get("provenance"))

    payloads: list[dict[str, Any]] = []

    if cat == "meter_cabinet":
        fuses_raw = str(ci.get("fuses") or vf.get("fuse_type") or "unknown").strip().lower()
        if fuses_raw == "screw_in_diazed_or_neozed" or "porcelain_screw_fuses" in hz_set:
            fuse_type = "screw-in"
        elif fuses_raw == "circuit_breakers":
            fuse_type = "automatic"
        elif fuses_raw in ("screw-in", "automatic", "both"):
            fuse_type = fuses_raw
        else:
            fuse_type = "unknown"

        legacy_cues = [
            _LEGACY_CABINET_CUE_LABELS[h] for h in hazards if h in _LEGACY_CABINET_CUE_LABELS
        ]
        seal_closed = (
            "closed_nar_cover" in hz_set
            or "closed_hak_cover" in hz_set
            or "closed_cover" in q_issues
        )
        # Missing/obscured cabinet detail stays "unknown" - never fabricate seal_on_lower_cover="yes".
        seal_val = "yes" if seal_closed else (vf.get("seal_on_lower_cover") or "unknown")

        rep_raw = ci.get("replacement_likely_for_pv_or_heat_pump") or vf.get("replacement_likely")
        if not rep_raw:
            rep_raw = "yes" if legacy_cues else "cannot_tell"
        if detail_vis in ("not_visible", "cannot_tell") and str(rep_raw).strip().lower() == "no":
            rep_raw = "cannot_tell"

        free_slot = "no" if "undersized_hallway_cabinet" in hz_set else vf.get("free_meter_slot", "unknown")
        loc = vf.get("meter_location") or (object_label if object_label and object_label.lower() != "primary" else "")

        findings: dict[str, Any] = {
            "photo_usable": usable,
            "retake_reason": triage.get("retake_instruction") or "",
            "fuse_type": fuse_type,
            "free_meter_slot": free_slot,
            "seal_on_lower_cover": seal_val,
            "replacement_likely": rep_raw,
            "age_cues": legacy_cues,
            "meters_visible": vf.get("meters_visible"),
            "meter_location": loc,
            "electrician_judgment": triage.get("one_line_reason") or "",
        }
        for id_key in ("meter_id", "meter_ids", "meter_number", "meter_serial"):
            if vf.get(id_key) is not None:
                findings[id_key] = vf[id_key]
        if vf.get("lower_part_visible") is not None:
            findings["lower_part_visible"] = vf["lower_part_visible"]
        payloads.append(
            {
                **base_meta,
                "scene": "meter_cabinet",
                "label": triage.get("one_line_reason") or f"Meter cabinet ({photo_file})",
                "findings": findings,
            }
        )

    elif cat in ("hak_connection_box", "hak"):
        seal_closed = "closed_hak_cover" in hz_set or "closed_cover" in q_issues
        payloads.append(
            {
                **base_meta,
                "scene": "house_connection_box",
                "label": triage.get("one_line_reason") or f"HAK ({photo_file})",
                "findings": {
                    "photo_usable": usable,
                    "retake_reason": triage.get("retake_instruction") or "",
                    "main_fuse_amps": vf.get("main_fuse_rating") or "",
                    "seal_on_lower_cover": "yes" if seal_closed else (vf.get("seal_on_lower_cover") or "unknown"),
                    "replacement_likely": "cannot_tell",
                },
            }
        )

    elif cat in ("roof_surface", "roof_tile", "roof", "solar_thermal"):
        asb = "yes" if "asbestos_suspected" in hz_set else vf.get("asbestos_risk", "unknown")
        tile_t = vf.get("tile_type") or ("corrugated_fibre_cement" if "asbestos_suspected" in hz_set else "unknown")
        st_vis: Any = vf.get("solar_thermal_visible", "unknown")
        if "existing_solar_thermal" in hz_set or vf.get("solar_thermal_present") is True or cat == "solar_thermal":
            st_vis = "yes"
        elif vf.get("solar_thermal_present") is False:
            st_vis = "no"
        payloads.append(
            {
                **base_meta,
                "scene": "roof",
                "label": triage.get("one_line_reason") or f"Roof ({photo_file})",
                "findings": {
                    "photo_usable": usable,
                    "retake_reason": triage.get("retake_instruction") or "",
                    "tile_type": tile_t,
                    "asbestos_risk": asb,
                    "solar_thermal_visible": st_vis,
                    "existing_pv_visible": vf.get("existing_pv_visible", "unknown"),
                },
            }
        )

    elif cat in ("heating_nameplate", "heating_system", "heating"):
        has_nameplate_info = cat == "heating_nameplate" or any(
            vf.get(k) is not None
            for k in (
                "manufacturer",
                "brand",
                "model",
                "manufacture_year",
                "year",
                "age_years",
                "heater_fuel",
                "fuel",
                "heater_type",
                "nameplate_readable",
                "rated_output_kw",
                "power_kw",
                "nominal_power_kw",
                "thermal_output_kw",
                "output_kw",
            )
        ) or ("unreadable_label" in q_issues)
        if has_nameplate_info:
            np_readable = vf.get("nameplate_readable")
            if np_readable is None:
                np_readable = "no" if ("unreadable_label" in q_issues or usable == "retake") else "unknown"
            rated_kw = (
                vf.get("rated_output_kw")
                if vf.get("rated_output_kw") is not None
                else (
                    vf.get("power_kw")
                    if vf.get("power_kw") is not None
                    else (
                        vf.get("nominal_power_kw")
                        if vf.get("nominal_power_kw") is not None
                        else (
                            vf.get("thermal_output_kw")
                            if vf.get("thermal_output_kw") is not None
                            else (
                                vf.get("output_kw")
                                if vf.get("output_kw") is not None
                                else (preliminary_nudge or {}).get("rated_output_kw")
                            )
                        )
                    )
                )
            )
            payloads.append(
                {
                    **base_meta,
                    "scene": "heater_nameplate",
                    "label": triage.get("one_line_reason") or f"Heater nameplate ({photo_file})",
                    "findings": {
                        "photo_usable": usable,
                        "retake_reason": triage.get("retake_instruction") or "",
                        "manufacturer": vf.get("manufacturer") or vf.get("brand") or "",
                        "model": vf.get("model") or vf.get("model_name") or "",
                        "manufacture_year": vf.get("manufacture_year") or vf.get("year"),
                        "age_years": vf.get("age_years"),
                        "heater_fuel": vf.get("heater_fuel") or vf.get("fuel") or "unknown",
                        "heater_type": vf.get("heater_type") or "unknown",
                        "rated_output_kw": rated_kw,
                        "nameplate_readable": np_readable,
                        "one_line_reason": triage.get("one_line_reason") or "",
                        "silent_hint": (preliminary_nudge or {}).get("silent_hint") or "",
                    },
                }
            )
        has_hw_cue, tank_vis, inst_vis, unit_label = _infer_hot_water_visual_state(
            triage,
            preliminary_nudge,
            cat=cat,
            usable=usable,
            hz_set=hz_set,
            vf=vf,
        )
        has_room_info = (
            has_hw_cue
            or any(
                vf.get(k) is not None
                for k in ("hot_water_supply", "hot_water_tank_visible", "dhw_tank_visible", "door_width_cm", "ceiling_height_m", "special_lower_tank_required", "space_adequate")
            )
            or bool(hz_set & {"kitchen_cupboard_no_hp_space", "decentralized_dhw_under_sink"})
        )
        if has_room_info:
            payloads.append(
                {
                    **base_meta,
                    "scene": "heating_room",
                    "label": triage.get("one_line_reason") or f"Heating room ({photo_file})",
                    "findings": {
                        "photo_usable": usable,
                        "retake_reason": triage.get("retake_instruction") or "",
                        "hot_water_tank_visible": tank_vis,
                        "instantaneous_heater_visible": inst_vis,
                        "hot_water_unit_label": unit_label,
                        "space_adequate": "no" if "kitchen_cupboard_no_hp_space" in hz_set else vf.get("space_adequate", "unknown"),
                        "door_width_cm": vf.get("door_width_cm"),
                        "door_height_cm": vf.get("door_height_cm"),
                        "ceiling_height_m": vf.get("ceiling_height_m"),
                        "standard_tank_height_m": vf.get("standard_tank_height_m"),
                        "special_lower_tank_required": vf.get("special_lower_tank_required", "unknown"),
                    },
                }
            )

    elif cat in ("indoor_hp_location", "heating_room", "decentralized_dhw"):
        _has_hw_cue, tank_vis, inst_vis, unit_label = _infer_hot_water_visual_state(
            triage,
            preliminary_nudge,
            cat=cat,
            usable=usable,
            hz_set=hz_set,
            vf=vf,
        )
        payloads.append(
            {
                **base_meta,
                "scene": "heating_room",
                "label": triage.get("one_line_reason") or f"Heating room ({photo_file})",
                "findings": {
                    "photo_usable": usable,
                    "retake_reason": triage.get("retake_instruction") or "",
                    "hot_water_tank_visible": tank_vis,
                    "instantaneous_heater_visible": inst_vis,
                    "hot_water_unit_label": unit_label,
                    "space_adequate": "no" if "kitchen_cupboard_no_hp_space" in hz_set else vf.get("space_adequate", "unknown"),
                    "door_width_cm": vf.get("door_width_cm"),
                    "door_height_cm": vf.get("door_height_cm"),
                    "ceiling_height_m": vf.get("ceiling_height_m"),
                    "standard_tank_height_m": vf.get("standard_tank_height_m"),
                    "special_lower_tank_required": vf.get("special_lower_tank_required", "unknown"),
                },
            }
        )

    elif cat in ("outdoor_hp_location", "outdoor_unit_spot"):
        outdoor_present = derive_outdoor_unit_present(triage, preliminary_nudge)
        payloads.append(
            {
                **base_meta,
                "scene": "outdoor_unit_spot",
                "label": triage.get("one_line_reason") or f"Outdoor HP spot ({photo_file})",
                "findings": {
                    "photo_usable": usable,
                    "retake_reason": triage.get("retake_instruction") or "",
                    "measured_distance_m": vf.get("measured_distance_m"),
                    "distance_target": vf.get("distance_target") or "",
                    "outdoor_unit_present": outdoor_present,
                },
            }
        )

    elif cat in ("battery_spot", "battery_storage"):
        payloads.append(
            {
                **base_meta,
                "scene": "battery_spot",
                "label": triage.get("one_line_reason") or f"Battery spot ({photo_file})",
                "findings": {
                    "photo_usable": usable,
                    "retake_reason": triage.get("retake_instruction") or "",
                    "space_adequate": vf.get("space_adequate", "unknown"),
                    "stacking_possible": vf.get("stacking_possible", "unknown"),
                    "access_constraints": vf.get("access_constraints") or "",
                },
            }
        )

    return payloads


def _collect_active_findings(
    active_photos: Sequence[Any],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, str]]]:
    """Convert active SiteGate `PhotoRecord` items or finding dicts into normalized listener findings.

    Strictly ignores any photo whose `status` is not `"active"` (e.g. `"superseded"`).
    """
    findings: list[dict[str, Any]] = []
    active_meta: dict[str, dict[str, str]] = {}
    seq = 0

    for item in active_photos or []:
        rec = _photo_to_dict(item)
        if not rec:
            continue
        status = rec.get("status")
        if status is not None and str(status).strip().lower() != "active":
            continue

        pid = str(rec.get("photo_id") or "").strip()
        pfile = str(rec.get("file") or "").strip()
        obj_label = str(rec.get("object_label") or "primary").strip()
        psha = str(rec.get("sha256") or "").strip()
        if pid:
            active_meta[pid] = {"photo_id": pid, "file": pfile, "object_label": obj_label, "sha256": psha}

        # Case 1: Caller passed a direct finding dict `{scene, findings, photo_id, ...}`
        if "scene" in rec and ("findings" in rec or isinstance(rec.get("result"), dict)):
            seq += 1
            norm = normalize_photo_finding(rec, finding_id=f"pf_{seq:04d}")
            if norm.get("photo_usable") != "not_checked":
                findings.append(norm)
            continue

        # Case 2: SiteGate PhotoRecord (or PhotoRecord.to_dict()) with `triage`
        triage_status = str(rec.get("triage_status") or "").strip().lower()
        triage = rec.get("triage")
        if triage_status == "not_checked" or not isinstance(triage, dict):
            continue
        for payload in _triage_to_finding_payloads(
            photo_id=pid,
            photo_file=pfile,
            object_label=obj_label,
            triage=triage,
            recorded_at=str(rec.get("recorded_at") or ""),
            preliminary_nudge=rec.get("preliminary_nudge") if isinstance(rec.get("preliminary_nudge"), dict) else None,
        ):
            seq += 1
            norm = normalize_photo_finding(payload, finding_id=f"pf_{seq:04d}")
            if norm.get("photo_usable") != "not_checked":
                findings.append(norm)

    return findings, active_meta


def _verify_sitegate_quote(
    quote: str,
    seg: dict[str, Any],
) -> str | None:
    """Enforce SiteGate's exact `apply_listener_proposals` quote check:
    the exact quote (>= 8 chars) must appear whole-word in ONE segment (never fall back to seg_text)."""
    seg_text = str(seg.get("text") or "").strip()
    candidate = (quote or "").strip()
    if len(seg_text) < _MIN_SITEGATE_QUOTE_LEN or len(candidate) < _MIN_SITEGATE_QUOTE_LEN:
        return None

    pat = re.compile(r"(?<!\w)" + re.escape(candidate) + r"(?!\w)", flags=re.IGNORECASE)
    m = pat.search(seg_text)
    if not m:
        return None
    exact_slice = seg_text[m.start() : m.end()].strip()
    return exact_slice if len(exact_slice) >= _MIN_SITEGATE_QUOTE_LEN else None


def analyze_listener_visit(
    segments: Any,
    active_photos: Sequence[Any],
    *,
    llm: LlmCallable | None = None,
    equipment_lookup: EquipmentLookupCallable | None = None,
    preextracted_transcript_state: dict[str, Any] | None = None,
    start_offset: int | None = None,
    precomputed_speaker_roles: dict[str, str] | None = None,
    chunk_size: int | None = None,
    max_workers: int = 10,
    product_sheet_tank_height_m: float | None = None,
) -> dict[str, Any]:
    """Run full pure stateless listener analysis and return visit-compatible proposals + details.
    Supports prefix-incremental extraction (M-0338) and 1-wave parallel cold extraction:
    - Exact cache hit (processed_count >= len(norm_segs)): 0 LLM calls (<2ms deterministic crosscheck).
    - Append-only growth (0 < start_offset < len(norm_segs)): extracts ONLY norm_segs[start_offset:].
    - Cold multi-chunk LLM extraction (>1 chunk): if `precomputed_speaker_roles` is provided, runs ALL
      chunks in ONE parallel wave and merges chronologically; otherwise runs chunk 0 first to infer
      speaker roles and then all remaining chunks in one parallel wave."""
    t_all0 = time.monotonic()
    record_spans = str(os.environ.get("REONIC_TIMING_SPANS", "0")).strip().lower() in ("1", "true", "yes", "on")
    norm_segs = _extract_segments_list(segments)
    seg_by_line_id = {s["line_id"]: s for s in norm_segs}
    photo_findings, active_meta = _collect_active_findings(active_photos)
    t_prep1 = time.monotonic()

    if preextracted_transcript_state is not None:
        history: list[dict[str, Any]] = copy.deepcopy(preextracted_transcript_state.get("history_tail") or [])
        known_roles: dict[str, str] = copy.deepcopy(preextracted_transcript_state.get("known_roles") or {})
        claim_history: list[dict[str, Any]] = copy.deepcopy(preextracted_transcript_state.get("claim_history") or [])
        active_claims: dict[str, dict[str, Any]] = copy.deepcopy(preextracted_transcript_state.get("active_claims") or {})
        active_measurements: dict[str, dict[str, Any]] = copy.deepcopy(
            preextracted_transcript_state.get("active_measurements") or {}
        )
        claim_seq = int(preextracted_transcript_state.get("claim_seq") or len(claim_history))
        meas_seq = int(preextracted_transcript_state.get("meas_seq") or len(active_measurements))
        if start_offset is None:
            offset_start = int(preextracted_transcript_state.get("processed_count", len(norm_segs)))
        else:
            offset_start = max(0, int(start_offset))
    else:
        history = []
        known_roles = {}
        claim_history = []
        active_claims = {}
        active_measurements = {}
        claim_seq = 0
        meas_seq = 0
        offset_start = 0

    # Trust explicit voice-model / role speaker labels (Installer, Customer, Homeowner, Rep)
    # via the precomputed_speaker_roles pathway BEFORE any word-based or LLM guessing.
    explicit_roles = resolve_explicit_speaker_roles(norm_segs)
    for sp_k, sp_v in explicit_roles.items():
        known_roles[sp_k] = sp_v

    if precomputed_speaker_roles:
        for sp_k, sp_v in precomputed_speaker_roles.items():
            norm_v = "homeowner" if str(sp_v or "").strip().lower() == "customer" else str(sp_v or "").strip().lower()
            if sp_k and sp_k not in explicit_roles and norm_v in ("installer", "homeowner", "video_or_other"):
                known_roles.setdefault(str(sp_k), norm_v)

    def _merge_chunk_result(chunk: list[dict[str, Any]], extracted: dict[str, Any]) -> None:
        nonlocal claim_seq, meas_seq
        turn_by_id = {t["line_id"]: t for t in extracted.get("speaker_turns") or []}
        for ln in chunk:
            t = turn_by_id.get(ln["line_id"])
            sp_raw = ln.get("speaker_raw")
            sp_role = explicit_roles.get(sp_raw) if sp_raw in explicit_roles else (t["speaker_role"] if t else "unknown")
            is_q = t["is_question"] if t else False
            if sp_raw and sp_raw not in explicit_roles and sp_role in ("installer", "homeowner", "video_or_other"):
                known_roles[sp_raw] = sp_role
            history.append({**ln, "speaker_role": sp_role, "is_question": is_q})

        for cl in extracted.get("claims") or []:
            claim_seq += 1
            ckey = cl["claim_key"]
            prev = active_claims.get(ckey)
            rec = dict(cl)
            rec["claim_id"] = f"clm_{claim_seq:04d}"
            rec["supersedes_claim_id"] = prev["claim_id"] if prev else None
            claim_history.append(rec)
            active_claims[ckey] = rec
            if ckey == "heater_power":
                active_measurements.pop("heater_power", None)

        for ms in extracted.get("site_measurements") or []:
            meas_seq += 1
            mkey = ms["measurement_key"]
            rec = dict(ms)
            rec["measurement_id"] = f"ms_{meas_seq:04d}"
            prev_m = active_measurements.get(mkey)
            if mkey == "heating_room_clearance" and prev_m is not None:
                merged_norm = dict(prev_m.get("normalized") or {})
                for k, v in (rec.get("normalized") or {}).items():
                    if v is not None:
                        merged_norm[k] = v
                rec_q = str(rec.get("quote") or "").strip()
                use_rec_quote = len(rec_q) >= _MIN_SITEGATE_QUOTE_LEN
                base_turn = rec if use_rec_quote else prev_m
                merged_rec = dict(base_turn)
                merged_rec["measurement_id"] = rec["measurement_id"]
                merged_rec["normalized"] = merged_norm
                active_measurements[mkey] = merged_rec
            else:
                active_measurements[mkey] = rec
                if mkey == "heater_power":
                    active_claims.pop("heater_power", None)

    t_extract0 = time.monotonic()
    chunk_latencies_ms: list[float] = []
    eff_chunk_size = max(10, int(chunk_size or _LLM_CHUNK_SIZE))
    pending_offsets = list(range(offset_start, len(norm_segs), eff_chunk_size))
    if pending_offsets:
        if llm is not None and len(pending_offsets) > 1:
            # Launch ALL chunks in ONE parallel wave only when every distinct speaker label in the
            # pending slice is already mapped in known_roles; otherwise run chunk 0 first to infer roles.
            pending_speakers = {
                str(ln.get("speaker_raw") or "").strip()
                for ln in norm_segs[offset_start:]
                if str(ln.get("speaker_raw") or "").strip()
            }
            has_precomputed_roles = (
                bool(pending_speakers)
                and len(pending_speakers) >= 2
                and all(sp in known_roles for sp in pending_speakers)
            )
            if not has_precomputed_roles:
                off0 = pending_offsets[0]
                chunk0 = norm_segs[off0 : off0 + eff_chunk_size]
                tc0 = time.monotonic()
                ext0, _m0 = extract_from_lines_llm(
                    target_lines=chunk0,
                    recent_context=history[-10:],
                    known_speaker_roles=known_roles,
                    active_visit_context={
                        "active_claims": active_claims,
                        "active_measurements": active_measurements,
                    },
                    llm=llm,
                    extract_checklist=False,
                )
                chunk_latencies_ms.append(round((time.monotonic() - tc0) * 1000.0, 2))
                _merge_chunk_result(chunk0, ext0)
                parallel_offsets = pending_offsets[1:]
            else:
                parallel_offsets = pending_offsets

            roles_snap = dict(known_roles)
            claims_snap = copy.deepcopy(active_claims)
            meas_snap = copy.deepcopy(active_measurements)

            def _run_chunk(off_i: int) -> tuple[list[dict[str, Any]], dict[str, Any], float]:
                tc_i = time.monotonic()
                ch_i = norm_segs[off_i : off_i + eff_chunk_size]
                ctx_raw = norm_segs[max(0, off_i - 10) : off_i]
                ctx_i = [
                    {**ln, "speaker_role": roles_snap.get(ln.get("speaker_raw") or "", "unknown"), "is_question": False}
                    for ln in ctx_raw
                ]
                ext_i, _mi = extract_from_lines_llm(
                    target_lines=ch_i,
                    recent_context=ctx_i,
                    known_speaker_roles=roles_snap,
                    active_visit_context={
                        "active_claims": claims_snap,
                        "active_measurements": meas_snap,
                    },
                    llm=llm,
                    extract_checklist=False,
                )
                return ch_i, ext_i, round((time.monotonic() - tc_i) * 1000.0, 2)

            if parallel_offsets:
                workers = max(1, min(int(max_workers or 10), len(parallel_offsets)))
                with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                    futs = [pool.submit(_run_chunk, off_i) for off_i in parallel_offsets]
                    for fut in futs:
                        ch_i, ext_i, dt_i = fut.result()
                        chunk_latencies_ms.append(dt_i)
                        _merge_chunk_result(ch_i, ext_i)
        else:
            for offset in pending_offsets:
                chunk = norm_segs[offset : offset + eff_chunk_size]
                tc_s = time.monotonic()
                if llm is not None:
                    extracted, _meta = extract_from_lines_llm(
                        target_lines=chunk,
                        recent_context=history[-10:],
                        known_speaker_roles=known_roles,
                        active_visit_context={
                            "active_claims": active_claims,
                            "active_measurements": active_measurements,
                        },
                        llm=llm,
                        extract_checklist=False,
                    )
                else:
                    extracted, _meta = extract_from_lines_offline(
                        target_lines=chunk,
                        recent_context=history[-10:],
                        known_speaker_roles=known_roles,
                    )
                chunk_latencies_ms.append(round((time.monotonic() - tc_s) * 1000.0, 2))
                _merge_chunk_result(chunk, extracted)
    t_extract1 = time.monotonic()

    # Optional verified equipment datasheet lookup via reonic/partners.py (zero model-memory fallback)
    model_lookups: dict[str, dict[str, Any]] = {}
    if equipment_lookup is not None:
        for pf in photo_findings:
            if (
                pf.get("scene") == "heater_nameplate"
                and pf.get("photo_usable") not in ("retake", "not_checked")
                and pf.get("model")
                and pf.get("manufacture_year") is None
            ):
                spec = equipment_lookup(pf.get("manufacturer") or "", pf["model"])
                converted = equipment_spec_to_model_lookup(spec)
                if converted is not None:
                    model_lookups[pf["finding_id"]] = converted

    used_live_llm = bool(
        (llm is not None and getattr(llm, "_is_live_sitegate_llm", False))
        or bool((preextracted_transcript_state or {}).get("used_live_llm"))
    )

    _enrich_nameplate_power_kw_blind(
        photo_findings,
        active_claims,
        active_measurements,
        active_meta,
        llm=llm,
        allow_cache_replay=bool(preextracted_transcript_state is not None),
        allow_live_vision=used_live_llm,
    )

    planner_values = compute_planner_values(
        active_claims=active_claims,
        active_measurements=active_measurements,
        photo_findings=photo_findings,
        product_sheet_tank_height_m=product_sheet_tank_height_m,
    )
    raw_discs = evaluate_crosschecks(
        active_claims=active_claims,
        photo_findings=photo_findings,
        model_lookups=model_lookups,
        active_measurements=active_measurements,
        claim_history=claim_history,
        product_sheet_tank_height_m=product_sheet_tank_height_m,
    )

    # Adapt every discrepancy strictly to SiteGate's `VisitSession.apply_listener_proposals` seam.
    adapted_discs = _adapt_discrepancies_for_sitegate(raw_discs, norm_segs, active_meta)

    out_analysis: dict[str, Any] = {
        "active_discrepancies": adapted_discs,
        "active_claims": active_claims,
        "active_measurements": active_measurements,
        "planner_values": planner_values,
        "speaker_roles": known_roles,
        "transcript_state": {
            "known_roles": known_roles,
            "claim_history": claim_history,
            "active_claims": active_claims,
            "active_measurements": active_measurements,
            "history_tail": [
                {**h, "text": strip_currency_figures(str(h.get("text") or ""))}
                for h in history[-10:]
            ],
            "claim_seq": claim_seq,
            "meas_seq": meas_seq,
            "processed_count": len(norm_segs),
            "used_live_llm": used_live_llm,
        },
    }
    if record_spans:
        t_all1 = time.monotonic()
        out_analysis["timing_ms"] = {
            "prep_ms": round((t_prep1 - t_all0) * 1000.0, 2),
            "extract_ms": round((t_extract1 - t_extract0) * 1000.0, 2),
            "chunk_latencies_ms": chunk_latencies_ms,
            "crosscheck_and_adapt_ms": round((t_all1 - t_extract1) * 1000.0, 2),
            "total_ms": round((t_all1 - t_all0) * 1000.0, 2),
        }
    return out_analysis


def prune_superseded(
    discrepancies: Sequence[dict[str, Any]] | None,
    active_photo_ids: Iterable[Any],
) -> list[dict[str, Any]]:
    """Drop any discrepancy whose photo evidence no longer points at an active photo.

    Measurement-only discrepancies (carrying neither `photo_id` nor `file`) are kept intact.
    Photo-backed discrepancies are kept only when their `photo_id` (or `file` if `photo_id`
    is absent) is present in `active_photo_ids`.
    """
    active_ids: set[str] = set()
    for item in active_photo_ids or ():
        if isinstance(item, dict):
            val = str(item.get("photo_id") or "").strip()
        elif hasattr(item, "photo_id"):
            val = str(getattr(item, "photo_id") or "").strip()
        else:
            val = str(item or "").strip()
        if val:
            active_ids.add(val)

    kept: list[dict[str, Any]] = []
    for disc in discrepancies or ():
        if not isinstance(disc, dict):
            continue
        pe = disc.get("photo_evidence") if isinstance(disc.get("photo_evidence"), dict) else {}
        ref_pid = str(pe.get("photo_id") or disc.get("photo_id") or "").strip()
        ref_file = str(pe.get("file") or disc.get("photo_file") or "").strip()
        if ref_pid:
            if ref_pid not in active_ids:
                continue
        elif ref_file:
            if ref_file not in active_ids:
                continue
        kept.append(dict(disc))
    return kept


def _adapt_discrepancies_for_sitegate(
    raw_discs: Sequence[dict[str, Any]],
    norm_segs: Sequence[dict[str, Any]],
    active_meta: dict[str, dict[str, str]],
) -> list[dict[str, Any]]:
    """Adapt every discrepancy strictly to SiteGate's `VisitSession.apply_listener_proposals` seam."""
    seg_by_line_id = {s["line_id"]: s for s in norm_segs}
    adapted_discs: list[dict[str, Any]] = []
    for disc in raw_discs:
        d = dict(disc)
        ce = dict(d.get("claim_evidence") or {})
        raw_q = str(ce.get("quote") or "").strip()
        if len(raw_q) < _MIN_SITEGATE_QUOTE_LEN:
            continue
        lid = str(ce.get("turn_id") or ce.get("line_id") or "").strip()
        matched_seg = seg_by_line_id.get(lid) if lid else None
        verified_quote: str | None = None
        if matched_seg is not None:
            verified_quote = _verify_sitegate_quote(raw_q, matched_seg)
        else:
            for cand in norm_segs:
                vq = _verify_sitegate_quote(raw_q, cand)
                if vq is not None:
                    matched_seg = cand
                    verified_quote = vq
                    break
        if matched_seg is None or verified_quote is None:
            continue

        ce["quote"] = verified_quote
        effective_turn_id = matched_seg.get("turn_id") or matched_seg.get("line_id")
        if effective_turn_id:
            ce["turn_id"] = effective_turn_id
            ce["line_id"] = effective_turn_id
        else:
            ce.pop("turn_id", None)
        seg_ts = matched_seg.get("ts_sec")
        if seg_ts is not None:
            ce["ts_sec"] = float(seg_ts)
            ce["timeSeconds"] = float(seg_ts)
        else:
            ce.pop("timeSeconds", None)
        seg_speaker = matched_seg.get("speaker_raw")
        if seg_speaker:
            ce["speaker_raw"] = str(seg_speaker)
            ce["speaker"] = str(seg_speaker)
        elif not ce.get("speaker"):
            ce["speaker"] = str(ce.get("speaker_role") or "unknown")
        d["claim_evidence"] = ce

        pe = dict(d.get("photo_evidence") or {})
        raw_pid = str(pe.get("photo_id") or "").strip()
        is_measurement_only = (
            pe.get("scene") == "on_site_measurement"
            or (d.get("rule_id") in ("hp_distance_estimate_vs_measurement", "buffer_tank_clearance_constraint") and not raw_pid)
            or (d.get("rule_id") == "additional_meter_not_photographed" and not raw_pid)
        )
        if is_measurement_only:
            pe.pop("photo_id", None)
            pe.pop("file", None)
            d.pop("photo_id", None)
            d.pop("photo_file", None)
            d["photo_evidence"] = pe
        elif raw_pid:
            meta = active_meta.get(raw_pid)
            if meta is None:
                continue
            pe["photo_id"] = meta["photo_id"]
            if meta["file"]:
                pe["file"] = meta["file"]
            else:
                pe.pop("file", None)
            d["photo_evidence"] = pe
        else:
            pe.pop("photo_id", None)
            pe.pop("file", None)
            d["photo_evidence"] = pe

        d["code"] = f"listener_{d['rule_id']}"
        d["text"] = d.get("banner_text") or d.get("headline") or ""
        d["summary"] = d.get("headline") or ""
        if not d.get("target_item_id"):
            d["target_item_id"] = resolve_listener_target_item_id(d.get("rule_id"), schema=None)

        adapted_discs.append(sanitize_discrepancy(d))
    return adapted_discs


def build_incremental_listener_proposals(
    new_segments: Any,
    active_photos: Sequence[Any],
    *,
    recent_context: Any = None,
    prior_segments: Any = None,
    known_speaker_roles: dict[str, str] | None = None,
    llm: LlmCallable | None = None,
    equipment_lookup: EquipmentLookupCallable | None = None,
    product_sheet_tank_height_m: float | None = None,
) -> dict[str, Any]:
    """Fast incremental said-vs-seen pass over ONLY newly arrived sentence(s) and active photos.

    Avoids re-running full-transcript extraction or multi-chunk listener passes: runs at most
    ONE extraction call on `new_segments` (with a tiny recent-context window for Q&A pairing
    and fast deterministic speaker-role memory from `prior_segments`), then runs deterministic
    cross-checks against active photos and returns `replace_all=False` proposals ready for
    `VisitSession.apply_listener_proposals` (switching to `replace_all=True` only when the
    newly arrived sentence explicitly resolves a prior said-vs-seen conflict).
    """
    norm_new = _extract_segments_list(new_segments)
    if not norm_new:
        return {"active_discrepancies": [], "replace_all": False}

    norm_ctx = _extract_segments_list(recent_context)[-6:] if recent_context else []
    new_lids = {ln["line_id"] for ln in norm_new}
    for c_idx, c_ln in enumerate(norm_ctx, start=1):
        if not c_ln.get("turn_id") and c_ln["line_id"] in new_lids:
            c_ln["line_id"] = f"ctx_{c_idx:04d}"
    norm_prior = _extract_segments_list(prior_segments) if prior_segments else []
    roles: dict[str, str] = {}
    if norm_prior:
        roles.update(infer_speaker_roles_offline(norm_prior))
    elif norm_ctx:
        roles.update(infer_speaker_roles_offline(norm_ctx))
    if known_speaker_roles:
        roles.update(known_speaker_roles)
    # Trusted explicit labels (Installer / Customer / Homeowner / Rep) always take precedence
    roles.update(resolve_explicit_speaker_roles(norm_prior + norm_ctx + norm_new))

    for ln in norm_ctx:
        sp_raw = ln.get("speaker_raw")
        ln["speaker_role"] = roles.get(sp_raw, "unknown") if sp_raw else "unknown"
        ln["is_question"] = bool(ln["text"].strip().endswith("?") or "?" in ln["text"])

    photo_findings, active_meta = _collect_active_findings(active_photos)

    if llm is not None:
        extracted, _meta = extract_from_lines_llm(
            target_lines=norm_new,
            recent_context=norm_ctx,
            known_speaker_roles=roles,
            active_visit_context=None,
            llm=llm,
            extract_checklist=False,
        )
    else:
        extracted, _meta = extract_from_lines_offline(
            target_lines=norm_new,
            recent_context=norm_ctx,
            known_speaker_roles=roles,
        )

    active_claims: dict[str, dict[str, Any]] = {}
    claim_history: list[dict[str, Any]] = []
    for idx, cl in enumerate(extracted.get("claims") or [], start=1):
        rec = dict(cl)
        rec["claim_id"] = f"clm_inc_{idx:04d}"
        rec["supersedes_claim_id"] = active_claims[cl["claim_key"]]["claim_id"] if cl["claim_key"] in active_claims else None
        claim_history.append(rec)
        active_claims[cl["claim_key"]] = rec

    active_measurements: dict[str, dict[str, Any]] = {}
    for idx, ms in enumerate(extracted.get("site_measurements") or [], start=1):
        rec = dict(ms)
        rec["measurement_id"] = f"ms_inc_{idx:04d}"
        active_measurements[ms["measurement_key"]] = rec

    model_lookups: dict[str, dict[str, Any]] = {}
    if equipment_lookup is not None:
        for pf in photo_findings:
            if (
                pf.get("scene") == "heater_nameplate"
                and pf.get("photo_usable") not in ("retake", "not_checked")
                and pf.get("model")
                and pf.get("manufacture_year") is None
            ):
                spec = equipment_lookup(pf.get("manufacturer") or "", pf["model"])
                converted = equipment_spec_to_model_lookup(spec)
                if converted is not None:
                    model_lookups[pf["finding_id"]] = converted

    _enrich_nameplate_power_kw_blind(
        photo_findings,
        active_claims,
        active_measurements,
        active_meta,
        llm=llm,
        allow_cache_replay=True,
    )

    raw_discs = evaluate_crosschecks(
        active_claims=active_claims,
        photo_findings=photo_findings,
        model_lookups=model_lookups,
        active_measurements=active_measurements,
        claim_history=claim_history,
        product_sheet_tank_height_m=product_sheet_tank_height_m,
    )
    adapted_discs = _adapt_discrepancies_for_sitegate(raw_discs, norm_new, active_meta)

    # Spoken-correction resolution check (0 extra LLM calls):
    # If the new sentence states a claim/measurement on key K that agrees with active photos
    # (no discrepancy on K) while prior_segments had an earlier conflicting claim on K,
    # recompute the visit's active discrepancies with the new sentence superseding K and return replace_all=True.
    new_keys = set(active_claims.keys()) | set(active_measurements.keys())
    new_disc_keys = {str(d.get("claim_key") or "") for d in raw_discs}
    settled_keys = new_keys - new_disc_keys
    if settled_keys and norm_prior:
        prior_ext, _ = extract_from_lines_offline(
            target_lines=norm_prior,
            recent_context=[],
            known_speaker_roles=roles,
        )
        prior_claims: dict[str, dict[str, Any]] = {}
        prior_history: list[dict[str, Any]] = []
        for idx, cl in enumerate(prior_ext.get("claims") or [], start=1):
            rec = dict(cl)
            rec["claim_id"] = f"clm_prior_{idx:04d}"
            prior_history.append(rec)
            prior_claims[cl["claim_key"]] = rec
        prior_meas: dict[str, dict[str, Any]] = {}
        for idx, ms in enumerate(prior_ext.get("site_measurements") or [], start=1):
            rec = dict(ms)
            rec["measurement_id"] = f"ms_prior_{idx:04d}"
            prior_meas[ms["measurement_key"]] = rec

        prior_discs = evaluate_crosschecks(
            active_claims=prior_claims,
            photo_findings=photo_findings,
            model_lookups=model_lookups,
            active_measurements=prior_meas,
            claim_history=prior_history,
            product_sheet_tank_height_m=product_sheet_tank_height_m,
        )
        if any(str(d.get("claim_key") or "") in settled_keys for d in prior_discs):
            merged_claims = dict(prior_claims)
            merged_meas = dict(prior_meas)
            for ck, cv in active_claims.items():
                merged_claims[ck] = cv
                if ck == "heater_power":
                    merged_meas.pop("heater_power", None)
            for mk, mv in active_measurements.items():
                merged_meas[mk] = mv
                if mk == "heater_power":
                    merged_claims.pop("heater_power", None)
            merged_raw = evaluate_crosschecks(
                active_claims=merged_claims,
                photo_findings=photo_findings,
                model_lookups=model_lookups,
                active_measurements=merged_meas,
                claim_history=prior_history + claim_history,
                product_sheet_tank_height_m=product_sheet_tank_height_m,
            )
            merged_adapted = _adapt_discrepancies_for_sitegate(merged_raw, norm_prior + norm_new, active_meta)
            return {"active_discrepancies": merged_adapted, "replace_all": True}

    return {"active_discrepancies": adapted_discs, "replace_all": False}


def build_listener_proposals(
    segments: Any,
    active_photos: Sequence[Any],
    *,
    llm: LlmCallable | None = None,
    equipment_lookup: EquipmentLookupCallable | None = None,
    preextracted_transcript_state: dict[str, Any] | None = None,
    product_sheet_tank_height_m: float | None = None,
) -> dict[str, Any]:
    """Build `{"active_discrepancies": [...]}` ready for `VisitSession.apply_listener_proposals`.

    Args:
        segments: Transcript segment list (e.g. `session.transcript["segments"]`) or transcript dict.
        active_photos: Active SiteGate `PhotoRecord` objects, `PhotoRecord.to_dict()` dicts, or
            normalized photo finding dicts. Any non-active (e.g. superseded) photo is ignored.
        llm: Optional injected LLM callable `(system_prompt, user_prompt, json_schema=None)`.
            When `None`, runs strictly offline using deterministic extraction.
            For live Gemini calls, pass `make_sitegate_llm()` (backed by `reonic/baseline.py`).
        equipment_lookup: Optional callable `(manufacturer, exact_model) -> dict` compatible with
            `reonic.partners.fetch_tavily_equipment_spec`. Defaults to `None` (no network).
        preextracted_transcript_state: Optional cached transcript claims/measurements dict to skip
            chunked LLM re-extraction when the transcript has not changed.
        product_sheet_tank_height_m: Optional product-sheet reference buffer tank height (m).
            When provided without a measured tank height, it is labelled `"product sheet"`, never `"measured"`.
    """
    analysis = analyze_listener_visit(
        segments=segments,
        active_photos=active_photos,
        llm=llm,
        equipment_lookup=equipment_lookup,
        preextracted_transcript_state=preextracted_transcript_state,
        product_sheet_tank_height_m=product_sheet_tank_height_m,
    )
    return {"active_discrepancies": analysis["active_discrepancies"]}
