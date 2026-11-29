"""Pure conversation listener library behind SiteGate's visit record (`reonic/visit_state.py`).

SiteGate's base engine never depends on this package; this package feeds SiteGate's
existing `VisitSession.apply_listener_proposals` seam with strict quote, active-photo,
and safety invariants.
"""
from __future__ import annotations

from .adapter import (
    analyze_listener_visit,
    apply_listener_conflict_hook,
    build_incremental_listener_proposals,
    build_listener_proposals,
    derive_outdoor_unit_present,
    equipment_spec_to_model_lookup,
    lookup_equipment_spec_via_partners,
    prune_superseded,
    resolve_listener_target_item_id,
)
from .claims import (
    CANONICAL_CLAIM_KEYS,
    CANONICAL_MEASUREMENT_KEYS,
    CLAIM_CATEGORIES,
    EXTRACTION_RESPONSE_SCHEMA,
    LISTENER_PROMPT_VERSION,
    MEASUREMENT_CATEGORIES,
    extract_from_lines_llm,
    extract_from_lines_offline,
    extract_json_object,
    infer_speaker_roles_offline,
    make_sitegate_llm,
    resolve_explicit_speaker_role,
    resolve_explicit_speaker_roles,
    resolve_precomputed_speaker_roles,
    sanitize_extraction_result,
    strip_currency_figures,
)
from .crosscheck import (
    HEATER_POWER_ABS_TOLERANCE_KW,
    HEATER_POWER_REL_TOLERANCE,
    coerce_meter_cabinet_replacement,
    compute_planner_values,
    evaluate_crosschecks,
    normalize_photo_finding,
    sanitize_discrepancy,
)

__all__ = [
    "CANONICAL_CLAIM_KEYS",
    "CANONICAL_MEASUREMENT_KEYS",
    "CLAIM_CATEGORIES",
    "EXTRACTION_RESPONSE_SCHEMA",
    "HEATER_POWER_ABS_TOLERANCE_KW",
    "HEATER_POWER_REL_TOLERANCE",
    "LISTENER_PROMPT_VERSION",
    "MEASUREMENT_CATEGORIES",
    "analyze_listener_visit",
    "apply_listener_conflict_hook",
    "build_incremental_listener_proposals",
    "build_listener_proposals",
    "coerce_meter_cabinet_replacement",
    "compute_planner_values",
    "derive_outdoor_unit_present",
    "equipment_spec_to_model_lookup",
    "evaluate_crosschecks",
    "extract_from_lines_llm",
    "extract_from_lines_offline",
    "extract_json_object",
    "infer_speaker_roles_offline",
    "lookup_equipment_spec_via_partners",
    "make_sitegate_llm",
    "normalize_photo_finding",
    "prune_superseded",
    "resolve_explicit_speaker_role",
    "resolve_explicit_speaker_roles",
    "resolve_listener_target_item_id",
    "resolve_precomputed_speaker_roles",
    "sanitize_discrepancy",
    "sanitize_extraction_result",
    "strip_currency_figures",
]
