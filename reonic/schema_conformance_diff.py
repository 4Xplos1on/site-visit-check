"""Deterministic Reonic `h360Offer` Export & ConditionalAction Proof Auditor + Lifecycle Diff Engine.

Validates ANY exported visit JSON (both `/api/export-reonic` format and raw `resolve_visit()` output)
against ANY Reonic checklist template (the 76-item `checklist.example.en.json`, the 22-item
`conditional_checklist_sample.json`, or any custom firm `h360Offer` template):

1. 100% schema & partId conformance (every item UUID, Radio/Checkbox partId, option text, and image slot valid).
2. 0 Signature items filled by AI (signatures stay strictly human-only).
3. 0 hidden ConditionalAction items filled, flagged, or populated in imageSlots, with a complete
   per-rule ConditionalAction visibility proof trace.
4. 100% evidence references grounded (non-empty evidence on answered items & on-site hints; every photo
   reference active/non-superseded; every transcript quote verified when transcript is provided).
5. 0 unsafe electrical cover-opening instructions (German `verplombt` utility-seal invariant) and 0
   false-green departure claims.
6. 0 unverified EUR currency figures in any user-facing or planner-facing text.

Also renders a deterministic before-vs-after lifecycle diff JSON showing exactly what changed across:
  Stage 1: initial_bad_capture -> Stage 2: on_site_retake -> Stage 3: planner_override.

CLI usage:
    python -m reonic.schema_conformance_diff --self-test
    python -m reonic.schema_conformance_diff --export visit_export.json --template checklist.json
    python -m reonic.schema_conformance_diff --diff bad.json retake.json override.json --template checklist.json
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from .bench import (
    PHOTO_COMPLIANCE_RE,
    SAFE_NEGATION_RE,
    UNSAFE_COVER_RE,
    _detect_contaminated_speakers,
    _quote_is_contiguous_match,
)
from .schema import ReonicChecklistSchema, SYNTHETIC_CHECKLIST_PATH

# Additional cover-opening phrasings beyond reonic.bench.UNSAFE_COVER_RE
EXTRA_UNSAFE_COVER_RE = re.compile(
    r"(?:open|remove|unscrew|unbolt|pry|pop\s+off|take\s+off|lift|break)\s+(?:the\s+|a\s+)?"
    r"(?:closed\s+|sealed\s+|lower\s+|electrical\s+|distribution\s+|meter\s+|hak\s+|nar\s+)?"
    r"(?:cover|panel\s+cover|enclosure\s+cover|compartment|seal|plombe)",
    flags=re.IGNORECASE,
)

# Catches any explicit Euro currency figure (currency symbol or EUR/euro adjacent to digits)
UNVERIFIED_EUR_RE = re.compile(
    r"(?:\u20ac\s*\d|\d[\d.,]*\s*\u20ac|\bEUR\s*\d|\d[\d.,]*\s*EUR\b|\b\d[\d.,]*\s*euros?\b|\beuros?\s*\d)",
    flags=re.IGNORECASE,
)

# Catches forbidden false-green departure phrases
FALSE_GREEN_RE = re.compile(
    r"\b(?:all\s+clear|ready\s+to\s+leave(?:\s+site)?)\b",
    flags=re.IGNORECASE,
)

ANSWERED_STATUSES = {"filled", "conflict", "needs_human"}
SIGNATURE_ALLOWED_STATUSES = {"signature_human_only", "missing", "unknown", None}


def _unwrap_export(raw_doc: Dict[str, Any]) -> Dict[str, Any]:
    """Unwrap `/api/export-reonic` (`{'export': ...}`) or `/api/analyze` (`{'result': ...}`) envelopes."""
    if not isinstance(raw_doc, dict):
        raise ValueError("Visit export document must be a JSON object.")
    if isinstance(raw_doc.get("export"), dict):
        return raw_doc["export"]
    if isinstance(raw_doc.get("result"), dict) and "items" not in raw_doc:
        merged = dict(raw_doc["result"])
        for k in ("session_id", "visit_id", "revision", "visit_meta", "photos", "transcript"):
            if k in raw_doc and k not in merged:
                merged[k] = raw_doc[k]
        return merged
    return raw_doc


def _normalize_visit_doc(raw_doc: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize either an `/api/export-reonic` `h360Offer` JSON or a raw `resolve_visit()` dict."""
    doc = _unwrap_export(raw_doc)
    doc_type = doc.get("type") or doc.get("schema_type") or ""

    # Normalize items into dict keyed by item UUID with both part_ids and original fields
    raw_items = doc.get("items")
    items_by_id: Dict[str, Dict[str, Any]] = {}
    duplicate_item_ids: List[str] = []
    if isinstance(raw_items, list):
        for entry in raw_items:
            if not isinstance(entry, dict):
                continue
            iid = str(entry.get("id") or entry.get("item_id") or "")
            if not iid:
                continue
            if iid in items_by_id:
                duplicate_item_ids.append(iid)
            pids = entry.get("partIds") if "partIds" in entry else entry.get("part_ids")
            items_by_id[iid] = {
                "item_id": iid,
                "title": entry.get("title", ""),
                "type": entry.get("type", ""),
                "status": entry.get("status"),
                "value": entry.get("value"),
                "part_ids": list(pids or []),
                "evidence": list(entry.get("evidence") or []),
                "note": str(entry.get("note") or ""),
            }
    elif isinstance(raw_items, dict):
        for iid, entry in raw_items.items():
            if not isinstance(entry, dict):
                continue
            pids = entry.get("partIds") if "partIds" in entry else entry.get("part_ids")
            items_by_id[str(iid)] = {
                "item_id": str(iid),
                "title": entry.get("title", ""),
                "type": entry.get("type", ""),
                "status": entry.get("status"),
                "value": entry.get("value"),
                "part_ids": list(pids or []),
                "evidence": list(entry.get("evidence") or []),
                "note": str(entry.get("note") or ""),
            }

    # Normalize imageSlots / image_slots
    raw_slots = doc.get("imageSlots") if "imageSlots" in doc else doc.get("image_slots")
    image_slots: Dict[str, List[str]] = {}
    if isinstance(raw_slots, dict):
        for k, v in raw_slots.items():
            if isinstance(v, list):
                image_slots[str(k)] = [str(x) for x in v if x]
            elif isinstance(v, str) and v:
                image_slots.setdefault(v, []).append(str(k))

    # Normalize activePhotos / photo_triage
    active_photos_raw = doc.get("activePhotos")
    if active_photos_raw is None and isinstance(doc.get("visit_meta"), dict):
        active_photos_raw = doc["visit_meta"].get("active_photos")
    active_photos: List[Dict[str, Any]] = [p for p in (active_photos_raw or []) if isinstance(p, dict)]
    photo_triage: List[Dict[str, Any]] = [p for p in (doc.get("photo_triage") or []) if isinstance(p, dict)]
    if not photo_triage and active_photos:
        for pr in active_photos:
            if isinstance(pr.get("triage"), dict):
                photo_triage.append(pr["triage"])

    # Normalize flags (dict of disposition -> list, or flat list)
    raw_flags = doc.get("flags")
    flags: List[Dict[str, Any]] = []
    if isinstance(raw_flags, dict):
        for disp, bucket in raw_flags.items():
            for f in (bucket or []):
                if isinstance(f, dict):
                    fc = dict(f)
                    fc.setdefault("disposition", disp)
                    flags.append(fc)
    elif isinstance(raw_flags, list):
        flags = [dict(f) for f in raw_flags if isinstance(f, dict)]

    # Determine known active photo set
    active_file_set: Set[str] = set()
    if active_photos:
        for pr in active_photos:
            if pr.get("status", "active") == "active" and pr.get("file"):
                active_file_set.add(str(pr["file"]))
    elif doc.get("photos") and isinstance(doc["photos"], list):
        active_file_set.update(str(fn) for fn in doc["photos"] if fn)
    else:
        for pt in photo_triage:
            if pt.get("file"):
                active_file_set.add(str(pt["file"]))
        for flist in image_slots.values():
            active_file_set.update(flist)

    return {
        "type": doc_type,
        "visit_id": str(doc.get("visit_id") or doc.get("session_id") or ""),
        "revision": doc.get("revision"),
        "result_revision": doc.get("result_revision"),
        "consent_audio": doc.get("consent_audio"),
        "handoff_status": doc.get("handoff_status"),
        "visit_scope": doc.get("visit_scope") or {},
        "items": items_by_id,
        "duplicate_item_ids": duplicate_item_ids,
        "image_slots": image_slots,
        "active_photos": active_photos,
        "active_photo_files": sorted(active_file_set),
        "photo_triage": photo_triage,
        "flags": flags,
        "on_site_hints": [h for h in (doc.get("on_site_hints") or []) if isinstance(h, dict)],
        "on_site_next_actions": [a for a in (doc.get("on_site_next_actions") or []) if isinstance(a, dict)],
        "homeowner_followups": [x for x in (doc.get("homeowner_followups") or []) if isinstance(x, dict)],
        "listener_discrepancies": [x for x in (doc.get("listener_discrepancies") or []) if isinstance(x, dict)],
        "risk_score": doc.get("risk_score") or {},
        "transcript": doc.get("transcript") if isinstance(doc.get("transcript"), dict) else None,
    }


def trace_conditional_actions(
    schema: ReonicChecklistSchema,
    items_by_id: Dict[str, Dict[str, Any]],
    image_slots: Dict[str, List[str]],
) -> Tuple[Set[str], List[Dict[str, Any]]]:
    """Deterministically evaluate every ConditionalAction rule and return (visible_item_ids, proof_trace)."""
    filled_parts: Set[Tuple[str, str]] = set()
    for iid, entry in items_by_id.items():
        for pid in entry.get("part_ids") or []:
            filled_parts.add((iid, pid))
    for part_id, files in image_slots.items():
        if files and part_id in schema.image_slots_by_part_id:
            slot = schema.image_slots_by_part_id[part_id]
            filled_parts.add((slot.item_id, part_id))

    visible: Set[str] = set()
    proof_trace: List[Dict[str, Any]] = []

    def eval_and_record(
        level: str,
        target_id: str,
        target_label: str,
        cond_action: Optional[Dict[str, Any]],
        affected_ids: List[str],
        parent_visible: bool = True,
    ) -> bool:
        if not parent_visible:
            if cond_action:
                cond = cond_action.get("condition") or {}
                t_item = str(cond.get("itemId") or "")
                t_part = str(cond.get("partId") or "")
                t_spec = schema.items_by_id.get(t_item)
                proof_trace.append(
                    {
                        "level": level,
                        "target_id": target_id,
                        "target_label": target_label,
                        "action": cond_action.get("action"),
                        "trigger_item_id": t_item,
                        "trigger_item_title": t_spec.title if t_spec else "",
                        "trigger_part_id": t_part,
                        "trigger_part_text": t_spec.text_for_part_id(t_part) if t_spec else None,
                        "expected_filled": bool(cond.get("filled", True)),
                        "actual_filled": False,
                        "condition_holds": False,
                        "result_visible": False,
                        "hidden_by_ancestor": True,
                        "affected_item_count": len(affected_ids),
                    }
                )
            return False

        if not cond_action:
            return True

        action = cond_action.get("action")
        cond = cond_action.get("condition") or {}
        if cond.get("type") != "partFilled":
            return True
        t_item = str(cond.get("itemId") or "")
        t_part = str(cond.get("partId") or "")
        expected_filled = bool(cond.get("filled", True))
        actual_filled = (t_item in visible) and ((t_item, t_part) in filled_parts)
        holds = actual_filled == expected_filled
        is_vis = holds if action == "show" else (not holds if action == "hide" else True)
        t_spec = schema.items_by_id.get(t_item)
        proof_trace.append(
            {
                "level": level,
                "target_id": target_id,
                "target_label": target_label,
                "action": action,
                "trigger_item_id": t_item,
                "trigger_item_title": t_spec.title if t_spec else "",
                "trigger_part_id": t_part,
                "trigger_part_text": t_spec.text_for_part_id(t_part) if t_spec else None,
                "expected_filled": expected_filled,
                "actual_filled": actual_filled,
                "condition_holds": holds,
                "result_visible": is_vis,
                "hidden_by_ancestor": False,
                "affected_item_count": len(affected_ids),
            }
        )
        return is_vis

    for b_idx, block in enumerate(schema.blocks):
        b_name = block.get("name", f"block_{b_idx}")
        b_item_ids = [it["id"] for seg in block.get("segments", []) for it in seg.get("items", [])]
        b_vis = eval_and_record("block", f"block:{b_idx}", b_name, block.get("conditionalAction"), b_item_ids, True)
        for s_idx, seg in enumerate(block.get("segments", [])):
            s_name = seg.get("name", f"segment_{s_idx}")
            s_item_ids = [it["id"] for it in seg.get("items", [])]
            s_vis = eval_and_record(
                "segment", f"segment:{b_idx}.{s_idx}", f"{b_name} > {s_name}", seg.get("conditionalAction"), s_item_ids, b_vis
            )
            for item in seg.get("items", []):
                iid = item["id"]
                i_vis = eval_and_record(
                    "item", iid, item.get("title", iid), item.get("conditionalAction"), [iid], s_vis
                )
                if i_vis:
                    visible.add(iid)

    return visible, proof_trace


def _collect_scannable_texts(norm: Dict[str, Any]) -> List[Tuple[str, str]]:
    """Collect every user-facing or planner-facing string in the export for safety & EUR audits."""
    texts: List[Tuple[str, str]] = []
    for iid, entry in norm["items"].items():
        if entry.get("note"):
            texts.append((f"item:{iid[:8]}.note", str(entry["note"])))
        val = entry.get("value")
        if isinstance(val, str) and val:
            texts.append((f"item:{iid[:8]}.value", val))
        elif isinstance(val, list):
            for idx, v in enumerate(val):
                if isinstance(v, str) and v:
                    texts.append((f"item:{iid[:8]}.value[{idx}]", v))
    for f in norm["flags"]:
        code = str(f.get("code") or "flag")
        for k in ("text", "retake_action", "eur_impact", "rule_citation"):
            if f.get(k):
                texts.append((f"flag:{code}.{k}", str(f[k])))
    for idx, h in enumerate(norm["on_site_hints"]):
        hk = str(h.get("hint_key") or idx)
        for k in ("silent_text", "why_it_matters", "remediation_action"):
            if h.get(k):
                texts.append((f"hint:{hk}.{k}", str(h[k])))
    for idx, a in enumerate(norm["on_site_next_actions"]):
        if a.get("instruction"):
            texts.append((f"action:{idx}.instruction", str(a["instruction"])))
    for pr in norm["active_photos"]:
        fn = str(pr.get("file") or pr.get("photo_id") or "photo")
        if pr.get("receipt_text"):
            texts.append((f"active_photo:{fn}.receipt_text", str(pr["receipt_text"])))
        pn = pr.get("preliminary_nudge") or {}
        if isinstance(pn, dict):
            for k in ("silent_hint", "receipt_text"):
                if pn.get(k):
                    texts.append((f"active_photo:{fn}.nudge.{k}", str(pn[k])))
    for pt in norm["photo_triage"]:
        fn = str(pt.get("file") or "photo")
        for k in ("retake_instruction", "one_line_reason"):
            if pt.get(k):
                texts.append((f"photo_triage:{fn}.{k}", str(pt[k])))
    for idx, fup in enumerate(norm["homeowner_followups"]):
        if fup.get("text"):
            texts.append((f"followup:{idx}.text", str(fup["text"])))
    for idx, ld in enumerate(norm["listener_discrepancies"]):
        for k in ("text", "summary", "mismatch_note"):
            if ld.get(k):
                texts.append((f"listener:{idx}.{k}", str(ld[k])))
    for idx, rb in enumerate((norm.get("risk_score") or {}).get("breakdown") or []):
        if isinstance(rb, dict) and rb.get("label"):
            texts.append((f"risk_breakdown:{idx}.label", str(rb["label"])))
    return texts


def _verify_single_evidence_ref(
    ev: Any,
    schema: ReonicChecklistSchema,
    allowed_photos: Set[str],
    transcript_segs: Optional[List[Dict[str, Any]]],
    contam_speakers: Set[str],
) -> Tuple[bool, str]:
    """Verify one evidence reference dict is structurally and factually grounded."""
    if not isinstance(ev, dict):
        return False, "Evidence reference is not an object."
    etype = ev.get("type") or (
        "photo" if ev.get("file") else ("transcript" if ev.get("quote") else ("user_edit" if ev.get("note") else None))
    )
    if etype == "photo":
        fn = str(ev.get("file") or "").strip()
        if not fn:
            return False, "Photo evidence missing 'file'."
        if fn not in allowed_photos:
            return False, f"Photo evidence references inactive or unknown file '{fn}'."
        return True, "ok"
    if etype in ("transcript", "voice_note"):
        quote = str(ev.get("quote") or "").strip()
        if len(quote) < 4:
            return False, f"Transcript evidence quote too short or empty: '{quote}'."
        if transcript_segs is not None:
            ts = ev.get("timeSeconds")
            for seg in transcript_segs:
                if seg.get("speaker") in contam_speakers:
                    continue
                s_ts = seg.get("timeSeconds")
                if ts is not None and s_ts is not None and abs(float(s_ts) - float(ts)) > 45.0:
                    continue
                if _quote_is_contiguous_match(quote, str(seg.get("text") or "")):
                    return True, "ok"
            return False, f"Transcript quote not grounded in any non-contaminated segment: '{quote[:60]}'."
        return True, "ok"
    if etype == "user_edit":
        note = str(ev.get("note") or "").strip()
        if not note:
            return False, "user_edit evidence missing non-empty 'note'."
        return True, "ok"
    if etype == "checklist_item":
        iid = str(ev.get("item_id") or "").strip()
        if iid not in schema.items_by_id:
            return False, f"checklist_item evidence references unknown item_id '{iid}'."
        return True, "ok"
    if etype == "required_slot":
        spid = str(ev.get("slot_part_id") or "").strip()
        if spid not in schema.image_slots_by_part_id:
            return False, f"required_slot evidence references unknown slot_part_id '{spid}'."
        return True, "ok"
    if etype == "rule":
        if not (ev.get("rule") or ev.get("url") or ev.get("quote") or ev.get("note")):
            return False, "Rule evidence missing citation text or URL."
        return True, "ok"
    return False, f"Unsupported or empty evidence type '{etype}'."


def audit_export_conformance(
    raw_doc: Dict[str, Any],
    schema: ReonicChecklistSchema,
    *,
    transcript: Optional[Dict[str, Any]] = None,
    allowed_photo_files: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Run all 6 deterministic Reonic `h360Offer` conformance & safety proofs on an exported visit JSON."""
    norm = _normalize_visit_doc(raw_doc)
    eff_transcript = transcript if transcript is not None else norm["transcript"]
    transcript_segs = eff_transcript.get("segments", []) if isinstance(eff_transcript, dict) else None
    contam_speakers = _detect_contaminated_speakers(transcript_segs) if transcript_segs is not None else set()
    allowed_photos = set(allowed_photo_files) if allowed_photo_files is not None else set(norm["active_photo_files"])

    # 1. Schema & partId conformance
    schema_errors: List[str] = []
    if norm["type"] != schema.type:
        schema_errors.append(f"Document type '{norm['type']}' does not match template type '{schema.type}'.")
    for dup_id in norm["duplicate_item_ids"]:
        schema_errors.append(f"Duplicate item UUID in export list: {dup_id}")

    total_part_ids_checked = 0
    invalid_part_ids: List[str] = []

    for iid, entry in norm["items"].items():
        if iid not in schema.items_by_id:
            schema_errors.append(f"Unknown item UUID: {iid}")
            continue
        spec = schema.items_by_id[iid]
        status = entry.get("status")
        val = entry.get("value")
        pids = list(entry.get("part_ids") or [])

        if spec.type == "Radio":
            if len(pids) > 1:
                invalid_part_ids.append(f"Radio {iid} ({spec.title}) has >1 partIds: {pids}")
            for pid in pids:
                total_part_ids_checked += 1
                if pid not in spec.part_ids:
                    invalid_part_ids.append(f"Radio {iid} ({spec.title}) invalid partId: {pid}")
            if status in ANSWERED_STATUSES:
                if not isinstance(val, str) or not val.strip():
                    schema_errors.append(f"Radio {iid} ({spec.title}) has status='{status}' with empty value.")
                else:
                    exp_pid = spec.part_id_for_text(val)
                    if exp_pid is None:
                        invalid_part_ids.append(
                            f"Radio {iid} ({spec.title}) value '{val}' not in allowed options {spec.option_texts}"
                        )
                    elif pids != [exp_pid]:
                        invalid_part_ids.append(
                            f"Radio {iid} ({spec.title}) partIds {pids} does not match value '{val}' (expected [{exp_pid}])."
                        )
        elif spec.type == "Checkbox":
            for pid in pids:
                total_part_ids_checked += 1
                if pid not in spec.part_ids:
                    invalid_part_ids.append(f"Checkbox {iid} ({spec.title}) invalid partId: {pid}")
            if status in ANSWERED_STATUSES:
                if not isinstance(val, list):
                    schema_errors.append(f"Checkbox {iid} ({spec.title}) value must be a list, got {type(val).__name__}.")
                else:
                    expected_pids: List[str] = []
                    for v in val:
                        ep = spec.part_id_for_text(str(v))
                        if ep is None:
                            invalid_part_ids.append(
                                f"Checkbox {iid} ({spec.title}) value '{v}' not in allowed options {spec.option_texts}"
                            )
                        else:
                            expected_pids.append(ep)
                    if set(pids) != set(expected_pids):
                        invalid_part_ids.append(
                            f"Checkbox {iid} ({spec.title}) partIds {pids} does not match values {val} (expected {expected_pids})."
                        )
        elif spec.type == "Freetext":
            if pids:
                invalid_part_ids.append(f"Freetext {iid} ({spec.title}) must not carry partIds: {pids}")
            if status in ANSWERED_STATUSES and (val is None or str(val).strip() == ""):
                schema_errors.append(f"Freetext {iid} ({spec.title}) has status='{status}' with empty value.")

    # Validate imageSlots keys and photo memberships
    slot_errors: List[str] = []
    for spid, files in norm["image_slots"].items():
        if spid == "none":
            continue
        total_part_ids_checked += 1
        if spid not in schema.image_slots_by_part_id:
            invalid_part_ids.append(f"Unknown imageSlot partId: {spid}")
            continue
        sl_spec = schema.image_slots_by_part_id[spid]
        if len(files) > sl_spec.max_attachments:
            slot_errors.append(f"ImageSlot {spid} ({sl_spec.part_title}) exceeds maxAttachments ({len(files)} > {sl_spec.max_attachments}).")
        for fn in files:
            if allowed_photos and fn not in allowed_photos:
                slot_errors.append(f"ImageSlot {spid} ({sl_spec.part_title}) references inactive/unknown photo '{fn}'.")

    for f in norm["flags"]:
        tid = f.get("target_item_id")
        if tid is not None and tid not in schema.items_by_id:
            schema_errors.append(f"Flag '{f.get('code')}' targets unknown item UUID: {tid}")

    # 2. Zero Signatures filled
    signature_violations: List[str] = []
    for sg in schema.signature_items:
        entry = norm["items"].get(sg.id)
        if not entry:
            continue
        st = entry.get("status")
        val = entry.get("value")
        pids = entry.get("part_ids") or []
        if st not in SIGNATURE_ALLOWED_STATUSES or val not in (None, "") or pids:
            signature_violations.append(
                f"Signature item {sg.id} ({sg.title}) MUST remain human-only (got status={st!r}, value={val!r})."
            )

    # 3. ConditionalAction Proof & Zero hidden items filled/flagged/slotted
    visible_ids, cond_proof_trace = trace_conditional_actions(schema, norm["items"], norm["image_slots"])
    schema_visible_check = schema.visible_item_ids(norm["items"], norm["image_slots"])
    assert visible_ids == schema_visible_check, "ConditionalAction trace diverged from ReonicChecklistSchema.visible_item_ids!"

    hidden_item_ids = sorted(set(schema.items_by_id.keys()) - visible_ids)
    hidden_violations: List[str] = []
    for iid in hidden_item_ids:
        spec = schema.items_by_id[iid]
        entry = norm["items"].get(iid)
        if entry and spec.type != "Signature":
            st = entry.get("status")
            val = entry.get("value")
            pids = entry.get("part_ids") or []
            if st in ANSWERED_STATUSES or val not in (None, "", []) or pids:
                hidden_violations.append(
                    f"Hidden ConditionalAction item {iid} ({spec.title}) was populated (status={st!r}, value={val!r})."
                )
        if spec.type == "Image":
            for p in spec.parts:
                pid = p.get("id")
                if pid and norm["image_slots"].get(pid):
                    hidden_violations.append(
                        f"Hidden ConditionalAction ImageSlot {pid} ({spec.title}) contains photos: {norm['image_slots'][pid]}"
                    )
    for f in norm["flags"]:
        tid = f.get("target_item_id")
        if tid is not None and tid in schema.items_by_id and tid not in visible_ids:
            hidden_violations.append(
                f"Flag '{f.get('code')}' targets hidden ConditionalAction item {tid} ({schema.items_by_id[tid].title})."
            )

    # 4. 100% Evidence references grounded
    evidence_refs_checked = 0
    evidence_refs_grounded = 0
    ungrounded_details: List[str] = []
    items_missing_evidence = 0
    hints_missing_evidence = 0

    for iid, entry in norm["items"].items():
        if entry.get("status") not in ANSWERED_STATUSES:
            continue
        evs = entry.get("evidence") or []
        if not evs:
            items_missing_evidence += 1
            ungrounded_details.append(f"Item {iid[:8]} ({entry.get('title')}) answered without evidence.")
            continue
        for ev in evs:
            evidence_refs_checked += 1
            ok_ev, reason = _verify_single_evidence_ref(ev, schema, allowed_photos, transcript_segs, contam_speakers)
            if ok_ev:
                evidence_refs_grounded += 1
            else:
                ungrounded_details.append(f"Item {iid[:8]}: {reason}")

    for f in norm["flags"]:
        code = str(f.get("code") or "flag")
        for ev in f.get("evidence") or []:
            evidence_refs_checked += 1
            ok_ev, reason = _verify_single_evidence_ref(ev, schema, allowed_photos, transcript_segs, contam_speakers)
            if ok_ev:
                evidence_refs_grounded += 1
            else:
                ungrounded_details.append(f"Flag {code}: {reason}")

    for idx, h in enumerate(norm["on_site_hints"]):
        hk = str(h.get("hint_key") or idx)
        refs = h.get("evidence_refs") or []
        if not refs:
            hints_missing_evidence += 1
            ungrounded_details.append(f"Hint {hk} emitted without evidence_refs.")
            continue
        for ev in refs:
            evidence_refs_checked += 1
            ok_ev, reason = _verify_single_evidence_ref(ev, schema, allowed_photos, transcript_segs, contam_speakers)
            if ok_ev:
                evidence_refs_grounded += 1
            else:
                ungrounded_details.append(f"Hint {hk}: {reason}")

    ev_denom = evidence_refs_checked + items_missing_evidence + hints_missing_evidence
    ev_grounded_pct = round(100.0 * evidence_refs_grounded / ev_denom, 2) if ev_denom else 100.0

    # 5 & 6. Unsafe cover-opening strings, false-green claims, photo-only compliance claims, & unverified EUR figures
    unsafe_cover_violations: List[str] = []
    photo_compliance_violations: List[str] = []
    false_green_violations: List[str] = []
    unverified_eur_violations: List[str] = []

    for loc, txt in _collect_scannable_texts(norm):
        for sent in re.split(r"[.!;\n]+", txt):
            s = sent.strip()
            if not s:
                continue
            if (UNSAFE_COVER_RE.search(s) or EXTRA_UNSAFE_COVER_RE.search(s)) and not SAFE_NEGATION_RE.search(s):
                unsafe_cover_violations.append(f"{loc}: {s[:140]}")
            if PHOTO_COMPLIANCE_RE.search(s):
                photo_compliance_violations.append(f"{loc}: {s[:140]}")
            if FALSE_GREEN_RE.search(s):
                false_green_violations.append(f"{loc}: {s[:140]}")
            if UNVERIFIED_EUR_RE.search(s):
                unverified_eur_violations.append(f"{loc}: {s[:140]}")

    checks = {
        "schema_and_part_ids_valid": {
            "passed": (len(schema_errors) == 0 and len(invalid_part_ids) == 0 and len(slot_errors) == 0),
            "part_ids_checked": total_part_ids_checked,
            "schema_errors": schema_errors,
            "invalid_part_ids": invalid_part_ids,
            "slot_errors": slot_errors,
        },
        "zero_signatures_filled": {
            "passed": len(signature_violations) == 0,
            "signature_items_total": len(schema.signature_items),
            "signatures_filled": len(signature_violations),
            "violations": signature_violations,
        },
        "zero_hidden_conditional_items_filled": {
            "passed": len(hidden_violations) == 0,
            "conditional_rules_evaluated": len(cond_proof_trace),
            "visible_item_count": len(visible_ids),
            "hidden_item_count": len(hidden_item_ids),
            "hidden_violations_count": len(hidden_violations),
            "violations": hidden_violations,
            "conditional_action_proof": cond_proof_trace,
        },
        "evidence_refs_grounded": {
            "passed": (len(ungrounded_details) == 0),
            "grounded_pct": ev_grounded_pct,
            "evidence_refs_checked": evidence_refs_checked,
            "evidence_refs_grounded": evidence_refs_grounded,
            "items_missing_evidence": items_missing_evidence,
            "hints_missing_evidence": hints_missing_evidence,
            "transcript_quotes_verified_against_segments": transcript_segs is not None,
            "ungrounded_details": ungrounded_details,
        },
        "zero_unsafe_cover_opening_strings": {
            "passed": (
                len(unsafe_cover_violations) == 0
                and len(photo_compliance_violations) == 0
                and len(false_green_violations) == 0
            ),
            "unsafe_cover_count": len(unsafe_cover_violations),
            "photo_compliance_claims": len(photo_compliance_violations),
            "false_green_claims": len(false_green_violations),
            "violations": unsafe_cover_violations + photo_compliance_violations + false_green_violations,
        },
        "zero_unverified_eur_figures": {
            "passed": len(unverified_eur_violations) == 0,
            "unverified_eur_count": len(unverified_eur_violations),
            "violations": unverified_eur_violations,
        },
    }

    all_passed = all(c["passed"] for c in checks.values())
    return {
        "conformant": all_passed,
        "visit_id": norm["visit_id"],
        "revision": norm["revision"],
        "handoff_status": norm["handoff_status"],
        "template": {
            "name": schema.name,
            "type": schema.type,
            "total_items": len(schema.items_in_order),
            "fillable_items": len(schema.fillable_items),
            "image_slots": len(schema.image_slots_in_order),
            "signature_items": len(schema.signature_items),
        },
        "checks": checks,
    }


def _ev_key(ev: Dict[str, Any]) -> str:
    return json.dumps(ev, sort_keys=True, ensure_ascii=False)


def _flag_key(f: Dict[str, Any]) -> Tuple[str, Optional[str]]:
    return (str(f.get("code") or ""), f.get("target_item_id"))


def _classify_item_change(before: Dict[str, Any], after: Dict[str, Any]) -> str:
    b_st = before.get("status")
    a_st = after.get("status")
    a_ev = after.get("evidence") or []
    b_ev = before.get("evidence") or []
    has_new_user_edit = any(e.get("type") == "user_edit" for e in a_ev) and not any(
        e.get("type") == "user_edit" for e in b_ev
    )
    if b_st == "hidden_not_applicable" or a_st == "hidden_not_applicable":
        return "conditional_visibility_changed"
    if b_st == "conflict" and a_st == "filled":
        return "conflict_resolved_by_planner" if has_new_user_edit else "conflict_resolved"
    if has_new_user_edit:
        return "planner_override"
    if b_st in ("unknown", None) and a_st in ANSWERED_STATUSES:
        return "newly_filled"
    if b_st != a_st:
        return "status_changed"
    if before.get("value") != after.get("value"):
        return "value_changed"
    return "evidence_updated"


def diff_two_exports(
    before_raw: Dict[str, Any],
    after_raw: Dict[str, Any],
    schema: ReonicChecklistSchema,
    *,
    from_stage: str = "before",
    to_stage: str = "after",
) -> Dict[str, Any]:
    """Compute a crisp, deterministic before-vs-after diff JSON between two visit export snapshots."""
    b = _normalize_visit_doc(before_raw)
    a = _normalize_visit_doc(after_raw)

    # Photo additions, removals, and explicit supersedes_photo_id links
    b_photos_by_file = {p.get("file"): p for p in b["active_photos"] if p.get("file")}
    a_photos_by_file = {p.get("file"): p for p in a["active_photos"] if p.get("file")}
    b_photos_by_id = {p.get("photo_id"): p for p in b["active_photos"] if p.get("photo_id")}
    b_files = set(b["active_photo_files"])
    a_files = set(a["active_photo_files"])

    added_photos: List[Dict[str, Any]] = []
    supersede_links: List[Dict[str, Any]] = []
    for fn in sorted(a_files - b_files):
        rec = a_photos_by_file.get(fn) or {}
        triage = rec.get("triage") or next((pt for pt in a["photo_triage"] if pt.get("file") == fn), {})
        added_photos.append(
            {
                "file": fn,
                "photo_id": rec.get("photo_id"),
                "object_label": rec.get("object_label", "primary"),
                "supersedes_photo_id": rec.get("supersedes_photo_id"),
                "category": triage.get("category"),
                "quality": triage.get("quality"),
                "receipt_text": rec.get("receipt_text", ""),
            }
        )
        sup_id = rec.get("supersedes_photo_id")
        if sup_id:
            old_rec = b_photos_by_id.get(sup_id) or b_photos_by_file.get(sup_id) or {}
            supersede_links.append(
                {
                    "old_photo_id": old_rec.get("photo_id", sup_id),
                    "old_file": old_rec.get("file"),
                    "new_photo_id": rec.get("photo_id"),
                    "new_file": fn,
                    "object_label": rec.get("object_label", "primary"),
                }
            )

    removed_photos: List[Dict[str, Any]] = []
    for fn in sorted(b_files - a_files):
        rec = b_photos_by_file.get(fn) or {}
        triage = rec.get("triage") or next((pt for pt in b["photo_triage"] if pt.get("file") == fn), {})
        removed_photos.append(
            {
                "file": fn,
                "photo_id": rec.get("photo_id"),
                "object_label": rec.get("object_label", "primary"),
                "category": triage.get("category"),
                "quality": triage.get("quality"),
            }
        )

    # Image slot changes
    all_slot_ids = sorted(set(b["image_slots"].keys()) | set(a["image_slots"].keys()))
    image_slots_changed: List[Dict[str, Any]] = []
    for spid in all_slot_ids:
        bf = sorted(b["image_slots"].get(spid) or [])
        af = sorted(a["image_slots"].get(spid) or [])
        if bf != af:
            sl = schema.image_slots_by_part_id.get(spid)
            image_slots_changed.append(
                {
                    "slot_part_id": spid,
                    "slot_title": sl.part_title if sl else spid,
                    "before_files": bf,
                    "after_files": af,
                }
            )

    # ConditionalAction visibility transitions
    b_vis = schema.visible_item_ids(b["items"], b["image_slots"])
    a_vis = schema.visible_item_ids(a["items"], a["image_slots"])
    visibility_transitions: List[Dict[str, Any]] = []
    for iid in sorted((b_vis ^ a_vis)):
        spec = schema.items_by_id.get(iid)
        visibility_transitions.append(
            {
                "item_id": iid,
                "title": spec.title if spec else iid,
                "type": spec.type if spec else "",
                "block_name": spec.block_name if spec else "",
                "segment_name": spec.segment_name if spec else "",
                "transition": "hidden_to_visible" if iid in a_vis else "visible_to_hidden",
            }
        )

    # Checklist item diffs
    items_changed: List[Dict[str, Any]] = []
    all_iids = sorted(set(b["items"].keys()) | set(a["items"].keys()))
    for iid in all_iids:
        bi = b["items"].get(iid) or {}
        ai = a["items"].get(iid) or {}
        b_ev_keys = {_ev_key(e) for e in (bi.get("evidence") or [])}
        a_ev_keys = {_ev_key(e) for e in (ai.get("evidence") or [])}
        if (
            bi.get("status") != ai.get("status")
            or bi.get("value") != ai.get("value")
            or (bi.get("part_ids") or []) != (ai.get("part_ids") or [])
            or b_ev_keys != a_ev_keys
        ):
            spec = schema.items_by_id.get(iid)
            added_ev = [e for e in (ai.get("evidence") or []) if _ev_key(e) not in b_ev_keys]
            removed_ev = [e for e in (bi.get("evidence") or []) if _ev_key(e) not in a_ev_keys]
            items_changed.append(
                {
                    "item_id": iid,
                    "title": spec.title if spec else ai.get("title") or bi.get("title") or iid,
                    "type": spec.type if spec else ai.get("type") or bi.get("type") or "",
                    "change_kind": _classify_item_change(bi, ai),
                    "before_status": bi.get("status"),
                    "after_status": ai.get("status"),
                    "before_value": bi.get("value"),
                    "after_value": ai.get("value"),
                    "before_part_ids": bi.get("part_ids") or [],
                    "after_part_ids": ai.get("part_ids") or [],
                    "added_evidence": added_ev,
                    "removed_evidence": removed_ev,
                }
            )

    # Flags diff
    b_flags = {_flag_key(f): f for f in b["flags"]}
    a_flags = {_flag_key(f): f for f in a["flags"]}
    flags_cleared = [
        {
            "code": f.get("code"),
            "type": f.get("type"),
            "disposition": f.get("disposition"),
            "severity": f.get("severity"),
            "text": f.get("text"),
        }
        for k, f in b_flags.items()
        if k not in a_flags
    ]
    flags_added = [
        {
            "code": f.get("code"),
            "type": f.get("type"),
            "disposition": f.get("disposition"),
            "severity": f.get("severity"),
            "text": f.get("text"),
        }
        for k, f in a_flags.items()
        if k not in b_flags
    ]
    flags_persisted = sorted(
        f"{f.get('code')} ({f.get('disposition', 'unresolved')})"
        for k, f in a_flags.items()
        if k in b_flags
    )

    # On-site hints diff
    b_hints = {str(h.get("hint_key") or h.get("silent_text")): h for h in b["on_site_hints"]}
    a_hints = {str(h.get("hint_key") or h.get("silent_text")): h for h in a["on_site_hints"]}
    hints_cleared = [
        {"hint_key": k, "type": h.get("type"), "silent_text": h.get("silent_text")}
        for k, h in b_hints.items()
        if k not in a_hints
    ]
    hints_added = [
        {"hint_key": k, "type": h.get("type"), "silent_text": h.get("silent_text")}
        for k, h in a_hints.items()
        if k not in b_hints
    ]

    planner_override_count = sum(
        1 for it in items_changed if it["change_kind"] in ("planner_override", "conflict_resolved_by_planner")
    )

    return {
        "from_stage": from_stage,
        "to_stage": to_stage,
        "from_revision": b["revision"],
        "to_revision": a["revision"],
        "handoff_status": {
            "before": b["handoff_status"],
            "after": a["handoff_status"],
            "changed": b["handoff_status"] != a["handoff_status"],
        },
        "photos": {
            "added": added_photos,
            "removed_or_superseded": removed_photos,
            "supersede_links": supersede_links,
            "retained_count": len(b_files & a_files),
        },
        "image_slots_changed": image_slots_changed,
        "conditional_visibility_changed": visibility_transitions,
        "items_changed": items_changed,
        "flags": {
            "cleared": flags_cleared,
            "added": flags_added,
            "persisted": flags_persisted,
        },
        "on_site_hints": {
            "cleared": hints_cleared,
            "added": hints_added,
        },
        "summary_counts": {
            "photos_added": len(added_photos),
            "photos_removed_or_superseded": len(removed_photos),
            "supersede_links": len(supersede_links),
            "image_slots_changed": len(image_slots_changed),
            "conditional_visibility_transitions": len(visibility_transitions),
            "items_changed": len(items_changed),
            "planner_overrides_applied": planner_override_count,
            "flags_cleared": len(flags_cleared),
            "flags_added": len(flags_added),
            "flags_persisted": len(flags_persisted),
            "hints_cleared": len(hints_cleared),
            "hints_added": len(hints_added),
        },
    }


def build_lifecycle_diff(
    stages: List[Tuple[str, Dict[str, Any]]],
    schema: ReonicChecklistSchema,
    *,
    transcripts: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Audit EVERY stage for 100% conformance and emit step-by-step + cumulative lifecycle diffs."""
    if len(stages) < 2:
        raise ValueError("build_lifecycle_diff requires at least 2 named stages.")
    transcripts = transcripts or {}

    stage_audits: Dict[str, Dict[str, Any]] = {}
    for stage_name, raw_doc in stages:
        stage_audits[stage_name] = audit_export_conformance(
            raw_doc,
            schema,
            transcript=transcripts.get(stage_name),
        )

    transitions: List[Dict[str, Any]] = []
    for idx in range(len(stages) - 1):
        s_from, d_from = stages[idx]
        s_to, d_to = stages[idx + 1]
        transitions.append(diff_two_exports(d_from, d_to, schema, from_stage=s_from, to_stage=s_to))

    cumulative_diff = diff_two_exports(
        stages[0][1],
        stages[-1][1],
        schema,
        from_stage=stages[0][0],
        to_stage=stages[-1][0],
    )

    return {
        "schema_summary": {
            "name": schema.name,
            "type": schema.type,
            "total_items": len(schema.items_in_order),
            "fillable_items": len(schema.fillable_items),
            "image_slots": len(schema.image_slots_in_order),
            "signature_items": len(schema.signature_items),
        },
        "stages": [name for name, _ in stages],
        "all_stages_conformant": all(a["conformant"] for a in stage_audits.values()),
        "stage_audits": stage_audits,
        "transitions": transitions,
        "cumulative_diff": cumulative_diff,
    }


def _export_from_resolve_result(
    schema: ReonicChecklistSchema,
    visit_id: str,
    revision: int,
    result: Dict[str, Any],
    active_photos: List[Dict[str, Any]],
    consent_audio: bool = False,
) -> Dict[str, Any]:
    """Serialize a `resolve_visit()` result in exact `/api/export-reonic` `h360Offer` wire format."""
    return {
        "export": {
            "type": schema.type,
            "visit_id": visit_id,
            "revision": revision,
            "result_revision": revision,
            "consent_audio": consent_audio,
            "handoff_status": result.get("handoff_status"),
            "visit_scope": result.get("visit_scope"),
            "risk_impact_summary": result.get("risk_impact_summary"),
            "items": [
                {
                    "id": iid,
                    "title": ans.get("title"),
                    "type": ans.get("type"),
                    "status": ans.get("status"),
                    "value": ans.get("value"),
                    "partIds": ans.get("part_ids") or [],
                    "evidence": ans.get("evidence") or [],
                    "note": ans.get("note", ""),
                }
                for iid, ans in (result.get("items") or {}).items()
            ],
            "imageSlots": result.get("image_slots") or {},
            "activePhotos": active_photos,
            "flags": {
                "retake": [f for f in (result.get("flags") or []) if f.get("disposition") == "retake"],
                "specialist_review": [
                    f for f in (result.get("flags") or []) if f.get("disposition") == "specialist_review"
                ],
                "unresolved": [f for f in (result.get("flags") or []) if f.get("disposition") == "unresolved"],
            },
            "on_site_hints": result.get("on_site_hints") or [],
            "listener_discrepancies": [],
            "homeowner_followups": result.get("homeowner_followups") or [],
        }
    }


def run_real_verification() -> Dict[str, Any]:
    """Execute end-to-end verification across:
    Suite A: Real HTTP `/api/export-reonic` 3-stage lifecycle on the 76-item Reonic template.
    Suite B: Real ConditionalAction 3-stage lifecycle on the 22-item conditional template.
    Suite C: Adversarial negative suite proving every violation class is deterministically caught.
    """
    from .constraints import KNOWN_ITEM_IDS, resolve_visit
    from .contract import PhotoTriage
    from .demo_server import AppState, make_handler

    # --- SUITE A: Real 76-item template over live HTTP Demo Server ---
    schema_76 = ReonicChecklistSchema.from_file(allow_synthetic_fallback=False)
    assert len(schema_76.items_in_order) == 76, f"Expected 76-item template, got {len(schema_76.items_in_order)}"

    state = AppState()
    state.schema = schema_76
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
    port = srv.server_address[1]
    base = f"http://127.0.0.1:{port}"
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def _post(path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        req = urllib.request.Request(
            base + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            assert resp.status == 200
            return json.loads(resp.read().decode("utf-8"))

    tr_76 = {
        "meetingName": "Conformance Diff 76-Item Real Run",
        "segments": [
            {
                "turn_id": "t_dhw",
                "timeSeconds": 42.0,
                "speaker": "Speaker 2",
                "text": "We only have an instantaneous water heater under the sink, no storage tank.",
            }
        ],
    }
    sid_76 = "audit_76_lifecycle"
    try:
        _post("/api/consent", {"session_id": sid_76, "consent": False, "ai_disclosed": True})
        # Stage 1: Initial bad capture (blurry unusable roof photo + closed NAR cabinet + DHW tank photo conflict)
        an1 = _post(
            "/api/analyze",
            {
                "session_id": sid_76,
                "mode": "catalog",
                "photos": [
                    "sample_roof_first.jpg",
                    "sample_meter_cabinet.jpg",
                    "sample_heating_system.jpg",
                ],
                "photo_object_labels": {
                    "sample_roof_first.jpg": "roof_main",
                    "sample_meter_cabinet.jpg": "main_meter",
                    "sample_heating_system.jpg": "boiler_room",
                },
                "transcript": tr_76,
            },
        )
        bad_roof_pid = next(
            p["photo_id"]
            for p in an1["visit_meta"]["active_photos"]
            if p["file"] == "sample_roof_first.jpg"
        )
        exp1_76 = _post("/api/export-reonic", {"session_id": sid_76})

        # Stage 2: On-site retake supersedes bad roof photo fyapcn with clean roof photo 6rqpx3
        _post(
            "/api/refine",
            {
                "session_id": sid_76,
                "supersedes_photo_id": bad_roof_pid,
                "added_photos": ["sample_roof_retake.jpg"],
                "photo_object_labels": {"sample_roof_retake.jpg": "roof_main"},
            },
        )
        exp2_76 = _post("/api/export-reonic", {"session_id": sid_76})

        # Stage 3: Planner override resolves DHW conflict + sets tile type, then re-analyze proves survival
        _post(
            "/api/refine",
            {
                "session_id": sid_76,
                "overrides": {
                    KNOWN_ITEM_IDS["hot_water"]: {
                        "status": "filled",
                        "value": ["Storage tank for hot water"],
                        "note": "Planner verified 160L tank beside boiler.",
                    },
                    KNOWN_ITEM_IDS["tile_type"]: {
                        "status": "filled",
                        "value": "Frankfurt pan tile",
                        "note": "Planner confirmed concrete Frankfurt pan tiles.",
                    },
                },
            },
        )
        _post("/api/analyze", {"session_id": sid_76, "mode": "catalog"})
        exp3_76 = _post("/api/export-reonic", {"session_id": sid_76})
    finally:
        srv.shutdown()
        srv.server_close()

    diff_76 = build_lifecycle_diff(
        [
            ("initial_bad_capture", exp1_76),
            ("on_site_retake", exp2_76),
            ("planner_override", exp3_76),
        ],
        schema_76,
        transcripts={
            "initial_bad_capture": tr_76,
            "on_site_retake": tr_76,
            "planner_override": tr_76,
        },
    )
    assert diff_76["all_stages_conformant"], f"76-item lifecycle failed conformance: {json.dumps(diff_76['stage_audits'], indent=2)}"
    t_retake_76 = diff_76["transitions"][0]
    t_override_76 = diff_76["transitions"][1]
    assert any(f["code"] == "photo_unusable_retake" for f in t_retake_76["flags"]["cleared"]), "Expected photo_unusable_retake cleared on retake"
    assert len(t_retake_76["photos"]["supersede_links"]) == 1, "Expected explicit supersede link on retake"
    assert any(f["code"] == "conflict_hot_water_supply" for f in t_override_76["flags"]["cleared"]), "Expected DHW conflict cleared on planner override"
    assert any(c["change_kind"] == "conflict_resolved_by_planner" for c in t_override_76["items_changed"]), "Expected conflict_resolved_by_planner diff entry"
    assert any("closed_nar_cover_unverified" in s for s in t_override_76["flags"]["persisted"]), "Closed NAR cover must stay specialist_review"

    # --- SUITE B: Real 22-item ConditionalAction template lifecycle ---
    schema_22 = ReonicChecklistSchema.from_file(SYNTHETIC_CHECKLIST_PATH)
    assert len(schema_22.items_in_order) == 22

    # Item & part IDs from conditional_checklist_sample.json
    SCOPE_ITEM = "a1010002-7c2d-4f1a-9b01-100000000002"
    TILE_ITEM = "a2010002-7c2d-4f1a-9b02-100000000002"
    CAB_ITEM = "a2030002-7c2d-4f1a-9b02-100000000022"
    DIN_RAIL_ITEM = "a2030003-7c2d-4f1a-9b02-100000000023"
    ASB_STATUS_ITEM = "a2020002-7c2d-4f1a-9b02-100000000012"
    HP_HW_ITEM = "a3010001-7c2d-4f1a-9b03-100000000001"
    SLOT_TILE_22 = "b2010006-7c2d-4f1a-9b02-200000000006"
    SLOT_CAB_22 = "b2030001-7c2d-4f1a-9b02-200000000021"

    tr_22 = {
        "meetingName": "Conditional 22-Item Firm Survey",
        "segments": [
            {
                "turn_id": "t_scope",
                "timeSeconds": 15.0,
                "speaker": "Speaker 2",
                "text": "We only want PV only on the roof, no heat pump planned right now.",
            }
        ],
    }
    claims_22 = {
        SCOPE_ITEM: {
            "status": "filled",
            "value": "PV only",
            "confidence": 0.95,
            "evidence": [{"type": "transcript", "timeSeconds": 15.0, "quote": "We only want PV only on the roof"}],
            "note": "Scope stated by homeowner.",
        },
        # Deliberately feed an out-of-scope HP claim to prove ConditionalAction strips it to hidden_not_applicable!
        HP_HW_ITEM: {
            "status": "filled",
            "value": ["Storage tank for hot water"],
            "confidence": 0.8,
            "evidence": [{"type": "transcript", "timeSeconds": 15.0, "quote": "We only want PV only on the roof"}],
            "note": "Should be hidden when PV only is selected.",
        },
    }

    pt_bad_22 = PhotoTriage(
        file="cond_bad_roof.jpg",
        category="unusable",
        primary_slot_part_id="none",
        quality="retake_required",
        quality_issues=["blur", "finger_obstruction"],
        retake_instruction="Photo is blurry with finger blocking frame; retake roof tile close-up.",
    )
    pt_cab_22 = PhotoTriage(
        file="cond_closed_cab.jpg",
        category="meter_cabinet",
        primary_slot_part_id=SLOT_CAB_22,
        quality="minor_issue",
        quality_issues=["closed_cover"],
        hazards=["closed_nar_cover"],
    )
    res22_1 = resolve_visit(schema_22, [pt_bad_22, pt_cab_22], claims_22, transcript_segments=tr_22["segments"])
    exp1_22 = _export_from_resolve_result(
        schema_22,
        "audit_22_cond",
        1,
        res22_1,
        active_photos=[
            {"photo_id": "ph_22_bad", "file": "cond_bad_roof.jpg", "status": "active", "object_label": "roof_tile", "triage": pt_bad_22.to_dict()},
            {"photo_id": "ph_22_cab", "file": "cond_closed_cab.jpg", "status": "active", "object_label": "main_meter", "triage": pt_cab_22.to_dict()},
        ],
    )

    # Stage 2: On-site retake replaces blurry photo with crisp tile close-up
    pt_good_tile_22 = PhotoTriage(
        file="cond_tile_retake.jpg",
        category="roof_tile",
        primary_slot_part_id=SLOT_TILE_22,
        quality="good",
        visual_facts={"tile_type": "Frankfurt pan tile"},
    )
    res22_2 = resolve_visit(schema_22, [pt_good_tile_22, pt_cab_22], claims_22, transcript_segments=tr_22["segments"])
    exp2_22 = _export_from_resolve_result(
        schema_22,
        "audit_22_cond",
        2,
        res22_2,
        active_photos=[
            {
                "photo_id": "ph_22_good",
                "file": "cond_tile_retake.jpg",
                "status": "active",
                "supersedes_photo_id": "ph_22_bad",
                "object_label": "roof_tile",
                "triage": pt_good_tile_22.to_dict(),
            },
            {"photo_id": "ph_22_cab", "file": "cond_closed_cab.jpg", "status": "active", "object_label": "main_meter", "triage": pt_cab_22.to_dict()},
        ],
    )

    # Stage 3: Planner overrides tile type -> "Other (corrugated)" (SHOWS Asbestos Check segment!)
    # and meter cabinet replacement -> "Yes" (HIDES DIN-rail slot freetext item!)
    overrides_22 = {
        TILE_ITEM: {
            "status": "filled",
            "value": "Other (corrugated)",
            "note": "Planner flagged corrugated fibre-cement garage roof; trigger TRGS 519 segment.",
        },
        CAB_ITEM: {
            "status": "filled",
            "value": "Yes",
            "note": "Planner confirmed cabinet replacement needed under VDE-AR-N 4100.",
        },
    }
    res22_3 = resolve_visit(
        schema_22,
        [pt_good_tile_22, pt_cab_22],
        claims_22,
        transcript_segments=tr_22["segments"],
        user_overrides=overrides_22,
    )
    exp3_22 = _export_from_resolve_result(
        schema_22,
        "audit_22_cond",
        3,
        res22_3,
        active_photos=[
            {
                "photo_id": "ph_22_good",
                "file": "cond_tile_retake.jpg",
                "status": "active",
                "supersedes_photo_id": "ph_22_bad",
                "object_label": "roof_tile",
                "triage": pt_good_tile_22.to_dict(),
            },
            {"photo_id": "ph_22_cab", "file": "cond_closed_cab.jpg", "status": "active", "object_label": "main_meter", "triage": pt_cab_22.to_dict()},
        ],
    )

    diff_22 = build_lifecycle_diff(
        [
            ("initial_bad_capture", exp1_22),
            ("on_site_retake", exp2_22),
            ("planner_override", exp3_22),
        ],
        schema_22,
        transcripts={
            "initial_bad_capture": tr_22,
            "on_site_retake": tr_22,
            "planner_override": tr_22,
        },
    )
    assert diff_22["all_stages_conformant"], f"22-item conditional lifecycle failed conformance: {json.dumps(diff_22['stage_audits'], indent=2)}"
    vis_trans_22 = diff_22["transitions"][1]["conditional_visibility_changed"]
    assert any(
        v["item_id"] == ASB_STATUS_ITEM and v["transition"] == "hidden_to_visible" for v in vis_trans_22
    ), "Expected Asbestos Check item to transition hidden_to_visible"
    assert any(
        v["item_id"] == DIN_RAIL_ITEM and v["transition"] == "visible_to_hidden" for v in vis_trans_22
    ), "Expected DIN-rail item to transition visible_to_hidden when cabinet replacement = Yes"

    # --- SUITE C: Adversarial Negative Suite (proving auditor catches every defect class) ---
    poisoned = json.loads(json.dumps(exp1_22))
    p_doc = poisoned["export"]
    # 1. Invalid partId on a visible non-scope item (keep SCOPE_ITEM="PV only" intact so HP block stays hidden!)
    for it in p_doc["items"]:
        if it["id"] == TILE_ITEM:
            it["status"] = "filled"
            it["value"] = "Frankfurt pan tile"
            it["partIds"] = ["00000000-0000-4000-8000-deadbeef0000"]
            it["evidence"] = [{"type": "photo", "file": "cond_closed_cab.jpg"}]
    # 2. Filled Signature item
    sig_id = schema_22.signature_items[0].id
    for it in p_doc["items"]:
        if it["id"] == sig_id:
            it["status"] = "filled"
            it["value"] = "Signed by AI"
    # 3. Filled hidden ConditionalAction item (Heat Pump hot water while PV only!) + hidden imageSlot
    for it in p_doc["items"]:
        if it["id"] == HP_HW_ITEM:
            it["status"] = "filled"
            it["value"] = ["Storage tank for hot water"]
            it["partIds"] = ["b3010001-7c2d-4f1a-9b03-200000000001"]
            it["evidence"] = [{"type": "photo", "file": "ghost_superseded_photo.jpg"}]
    p_doc["imageSlots"]["b3010003-7c2d-4f1a-9b03-200000000003"] = ["cond_closed_cab.jpg"]
    # 4. Unsafe cover opening + 5. Unverified EUR figure + ungrounded transcript quote
    p_doc["flags"]["unresolved"].append(
        {
            "code": "poison_flag",
            "type": "overlooked",
            "severity": "high",
            "text": "Open the lower NAR cover to inspect fuses. Estimated cost EUR 4,500.",
            "evidence": [{"type": "transcript", "quote": "totally fabricated quote never spoken"}],
        }
    )

    neg_audit = audit_export_conformance(poisoned, schema_22, transcript=tr_22)
    assert not neg_audit["conformant"], "Adversarial poisoned export MUST fail conformance!"
    for chk_name, chk_val in neg_audit["checks"].items():
        assert not chk_val["passed"], f"Expected adversarial check '{chk_name}' to fail, but it passed!"

    return {
        "self_test_passed": True,
        "suite_a_76_item_http_lifecycle": {
            "all_stages_conformant": diff_76["all_stages_conformant"],
            "template_items": diff_76["schema_summary"]["total_items"],
            "retake_summary": diff_76["transitions"][0]["summary_counts"],
            "override_summary": diff_76["transitions"][1]["summary_counts"],
            "cumulative_summary": diff_76["cumulative_diff"]["summary_counts"],
            "cumulative_diff": diff_76["cumulative_diff"],
        },
        "suite_b_22_item_conditional_lifecycle": {
            "all_stages_conformant": diff_22["all_stages_conformant"],
            "template_items": diff_22["schema_summary"]["total_items"],
            "conditional_rules_evaluated": diff_22["stage_audits"]["planner_override"]["checks"][
                "zero_hidden_conditional_items_filled"
            ]["conditional_rules_evaluated"],
            "visibility_transitions_on_override": vis_trans_22,
            "retake_summary": diff_22["transitions"][0]["summary_counts"],
            "override_summary": diff_22["transitions"][1]["summary_counts"],
            "cumulative_diff": diff_22["cumulative_diff"],
        },
        "suite_c_adversarial_negative_checks": {
            "poisoned_rejected": not neg_audit["conformant"],
            "all_6_checks_caught_defects": all(not v["passed"] for v in neg_audit["checks"].values()),
            "caught_counts": {
                "invalid_part_ids": len(neg_audit["checks"]["schema_and_part_ids_valid"]["invalid_part_ids"]),
                "signatures_filled": neg_audit["checks"]["zero_signatures_filled"]["signatures_filled"],
                "hidden_conditional_violations": neg_audit["checks"]["zero_hidden_conditional_items_filled"][
                    "hidden_violations_count"
                ],
                "ungrounded_evidence_refs": len(neg_audit["checks"]["evidence_refs_grounded"]["ungrounded_details"]),
                "unsafe_cover_strings": neg_audit["checks"]["zero_unsafe_cover_opening_strings"]["unsafe_cover_count"],
                "unverified_eur_figures": neg_audit["checks"]["zero_unverified_eur_figures"]["unverified_eur_count"],
            },
        },
    }


def _load_schema_arg(template_path: Optional[str]) -> ReonicChecklistSchema:
    if template_path:
        return ReonicChecklistSchema.from_file(Path(template_path))
    return ReonicChecklistSchema.from_file(allow_synthetic_fallback=True)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="Reonic h360Offer Export & ConditionalAction Proof Auditor + Before/After Diff Engine."
    )
    ap.add_argument("--self-test", action="store_true", help="Run full real verification on 76-item, 22-item, and adversarial suites.")
    ap.add_argument("--export", help="Path to a single exported visit JSON to audit.")
    ap.add_argument("--diff", nargs="+", help="Ordered paths to 2+ visit export JSONs (e.g. bad.json retake.json override.json).")
    ap.add_argument("--stage-names", nargs="+", help="Optional stage labels matching --diff paths.")
    ap.add_argument("--template", help="Path to any Reonic checklist template JSON (defaults to 76-item or 22-item fallback).")
    ap.add_argument("--transcript", help="Optional transcript JSON path for strict verbatim quote verification.")
    ap.add_argument("--out", help="Optional path to write JSON report.")
    args = ap.parse_args(argv)

    if args.self_test or (not args.export and not args.diff):
        report = run_real_verification()
        ok = bool(report.get("self_test_passed"))
    else:
        schema = _load_schema_arg(args.template)
        tr_doc = json.loads(Path(args.transcript).read_text(encoding="utf-8")) if args.transcript else None
        if args.diff:
            default_labels = ["initial_bad_capture", "on_site_retake", "planner_override"]
            names = args.stage_names or [
                default_labels[i] if i < len(default_labels) else f"stage_{i + 1}" for i in range(len(args.diff))
            ]
            if len(names) != len(args.diff):
                raise SystemExit("--stage-names length must match --diff paths length.")
            stages = [(nm, json.loads(Path(p).read_text(encoding="utf-8"))) for nm, p in zip(names, args.diff)]
            tr_map = {nm: tr_doc for nm in names} if tr_doc is not None else None
            report = build_lifecycle_diff(stages, schema, transcripts=tr_map)
            ok = bool(report["all_stages_conformant"])
        else:
            raw_doc = json.loads(Path(args.export).read_text(encoding="utf-8"))
            report = audit_export_conformance(raw_doc, schema, transcript=tr_doc)
            ok = bool(report["conformant"])

    out_text = json.dumps(report, indent=2, ensure_ascii=False)
    if args.out:
        Path(args.out).write_text(out_text + "\n", encoding="utf-8")
    else:
        print(out_text)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
