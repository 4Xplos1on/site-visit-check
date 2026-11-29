# Stage JSON Contract (`reonic/contract.md`)

Shared schema between `VisitState`, pipeline stages, Matej's pure `renderOverlay` and `listener` modules, `reonic/bench.py`, HTTP server (`reonic/demo_server.py`), ClickHouse Cloud logging, and frontend UI. Matches `reonic/contract.py` and Reonic's official `checklist.types.ts` (76 items, 39 fillable fields, 18 image slots, 7 human-only signatures, plus 22-item synthetic fallback).

## Stage Flow

```
Stage 0 (Schema Compiler: reonic/schema.py)
  Input:  Any checklist JSON matching checklist.types.ts
  Output: ReonicChecklistSchema (items, ImagePart slots, ConditionalAction graph)

Unified VisitState (reonic/visit_state.py)
  Owns:   (visit_id, revision, access_token), active/superseded PhotoRecords (with object_label & upload_id),
          consent_audio (defaults False), planner overrides, dismissed hints, firm product sheet

Stage 1+2 (Fast Per-Photo Capture Check + Full Slot Router & Defect Extractor: reonic/pipeline.py)
  Client: <30ms JS canvas blur/luma pre-check
  Fast:   gemini-4-hydrogen (768px, LOW thinking) -> receipt + detail_visibility + tile_type + box_2d
  Full:   gemini-4-hydrogen (1024px, LOW thinking, separate sha256 cache tier) -> PhotoTriage[]

Stage 3 (Transcript & Voice Extractor: reonic/pipeline.py)
  Models: Gradium REST ASR (consented voice notes only) + gemini-4-neon (handles untimed turns cleanly)
  Output: raw_transcript_claims, raw_transcript_flags, raw_homeowner_followups (preserved in meta)

Stage 4 (Deterministic Cross-Check, Interrupt Policy & Spatial Risk Twin: reonic/constraints.py)
  Policy: reonic/interrupt_policy.json (human-written per-item interrupt table; zero fixed 3-hint cap)
  Output: FilledVisitResult (items, image_slots, flags, risk_score cost_class, spatial_zones[5],
          on_site_hints, held_open_count, not_captured_yet_count, lock_screen_preview)

Stage 5 (Live User Refinement & Dependent Ripple: reonic/pipeline.py::refine_visit)
  Input:  prior FilledVisitResult + user_overrides + added/removed/superseded photos + new voice segment
  Output: updated FilledVisitResult preserving all human overrides and raw pre-fusion conflicts
```

## 1. `PhotoTriage` (Stage 1+2 Output & Pure Overlay Input)

```json
{
  "file": "upload_a1b2c3d4e5.jpg",
  "category": "meter_cabinet",
  "primary_slot_part_id": "0af5cdb5-9c35-58dd-a7c0-f5274af0a9d9",
  "secondary_slot_part_ids": [],
  "quality": "good",
  "quality_issues": [],
  "retake_instruction": null,
  "hazards": ["wooden_meter_board", "porcelain_screw_fuses", "legacy_ferraris_meter"],
  "visual_facts": {
    "detail_visibility": "visible",
    "tile_type": null
  },
  "bounding_boxes": [
    {"label": "porcelain_screw_fuses", "box_2d": [320, 540, 520, 770], "severity": "high"}
  ],
  "confidence": 0.94,
  "one_line_reason": "Checked: shows meter cabinet (visible)"
}
```

Allowed `quality`: `"good" | "minor_issue" | "retake_required" | "not_checked"`.
Allowed `primary_slot_part_id`: exact `ImagePart.id` UUID from active schema, or `"none"`.

## 2. `ChecklistAnswer` (Per-Item Output)

```json
{
  "item_id": "c471ba62-0806-5e4d-9131-185f16d6cde8",
  "title": "How is the hot water supplied?",
  "type": "Checkbox",
  "status": "conflict",
  "value": ["Storage tank for hot water"],
  "part_ids": ["33bc3992-3e9b-5b6c-88a4-05902ba4fa06"],
  "evidence": [
    {"type": "transcript", "timeSeconds": 120.0, "speaker": "Speaker 2", "quote": "we just have an instantaneous heater"},
    {"type": "photo", "file": "sample_heating_system.jpg", "label": "heating_system"}
  ],
  "note": "CONFLICT: Transcript suggested ['Instantaneous water heater'], but photo shows ['Storage tank for hot water']."
}
```

Allowed `status`: `"filled" | "unknown" | "missing" | "conflict" | "needs_human" | "signature_human_only" | "hidden_not_applicable"`.
Invariants:
- `Signature` items MUST always stay `"signature_human_only"` with `value: null`.
- Unknown items MUST stay `"unknown"` with `value: null` (target: 0 invented answers).
- Human overrides MUST survive re-analysis, photo uploads, retakes, and voice notes.

## 3. `FlagItem`, `spatial_zones`, and `risk_score` (Zero Unverified Euro Figures)

```json
{
  "handoff_status": "blocked_resolve_first",
  "blocking_flag_count": 2,
  "held_open_count": 1,
  "not_captured_yet_count": 2,
  "lock_screen_preview": "1 item to check",
  "risk_score": {
    "points": 140,
    "cost_class": "high",
    "breakdown": [
      {"zone": "roof", "code": "asbestos_roof_suspected", "cost_class": "high", "label": "Possible asbestos roof (specialist to confirm)", "points": 100},
      {"zone": "meter_hak", "code": "old_meter_cabinet_replacement", "cost_class": "high", "label": "Likely VDE-AR-N 4100 meter cabinet replacement", "points": 40}
    ]
  },
  "spatial_zones": {
    "roof": {"label": "1. Roof & Tiles", "status": "red", "cost_class": "high", "risk_points": 100, "flags": ["asbestos_roof_suspected"], "photos": ["..."]},
    "meter_hak": {"label": "2. Meter Cabinet & HAK", "status": "red", "cost_class": "high", "risk_points": 40, "flags": ["old_meter_cabinet_replacement"], "photos": ["..."]},
    "heating_access": {"label": "3. Boiler Room & Access", "status": "uninspected", "cost_class": "none", "risk_points": 0, "flags": [], "photos": []},
    "outdoor_hp": {"label": "4. Outdoor HP & Scaffolding", "status": "uninspected", "cost_class": "none", "risk_points": 0, "flags": [], "photos": []},
    "grid_admin": {"label": "5. Grid Reg (§ 14a) & Admin", "status": "uninspected", "cost_class": "none", "risk_points": 0, "flags": [], "photos": []}
  }
}
```

## 4. Stateless Listener Merge Seam (`POST /api/listener-proposals`)

Accepts `{session_id, expected_revision, proposals: {active_discrepancies: [...]}}`.
Verified by `VisitSession.apply_listener_proposals()`:
- Requires `consent_audio == True` (HTTP 403 when off).
- Requires verbatim quote `>= 8` characters matching whole words in ONE individual transcript segment.
- Requires referenced `photo_id` / `file` to be ACTIVE (non-superseded).
- Downgrades object-referent mismatches (e.g., `main_meter` photo vs. `attic_meter` claim) to `needs_confirmation`.

## 5. ClickHouse Project-Scoped Corrections (`sitegate_corrections`)

```json
{
  "correction_id": "corr_a1b2c3d4",
  "firm_id": "sample_firm_01",
  "visit_id": "live_hud",
  "item_id": "f8b590ff-224c-5eba-9502-bcc41cc93584",
  "proposed_value": "\"Beaver tail\"",
  "corrected_value": "\"Frankfurt pan tile\"",
  "scope": "this_visit",
  "note": "Confirmed by planner"
}
```

Zero homeowner PII and zero salesperson IDs are stored (EU AI Act compliance).
