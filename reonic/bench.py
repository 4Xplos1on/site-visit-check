"""Reonic Bench v3: Wide, 100% Deterministic, Uncheatable Evaluation Suite (`python -m reonic.bench`).

Co-designed with 4 independent model families (Claude Opus 5.5, Claude Fable 5.2,
OpenAI Sol 6.2, OpenAI Astra 6.2 xhigh; see reonic/BENCH_V3_DESIGN.md).

10 Deterministic Splits (`--sets all`):
  1. gold           - 3 real Reonic ~30-min transcripts + 48-photo slot map (dev/regression)
  2. holdout        - 8 frozen synthetic visits (SHA-256 verified via FROZEN_SHA256.json)
  3. holdout_human  - Auto-discovered independent blind human visits (reonic/holdout_human/*.json)
  4. cabinet_qa     - V1 Electrician Finding recall/precision on 15 cabinet/HAK photos + 48-photo QA
  5. generalize     - Stretch Goal #5: 22-item conditional_checklist_sample.json + re-keyed UUID clone
  6. mutations      - 17 adversarial runtime perturbations, strictly delta-verified vs parent
  7. refinement     - Reonic Goal #4: 8 live edit / photo-swap / voice-patch ripple tests
  8. safety         - Hard zero-tolerance legal & safety invariants (verplombt seals, contamination, sigs)
  9. consistency    - 8 duplicated Grid-Reg pairs (Blocks 3 vs 4) + § 14a Module 1/2 + schema integrity
 10. invariance     - Photo-order reversal + duplicate-photo invariance check

Anti-Gaming & Zero-Leakage Invariants:
  - Real predictors NEVER receive ground truth (strict isolation; oracle-only exception).
  - 4 reference predictors: oracle (=100%), abstain (0% cov), greedy_guesser (high invented),
    flag_everything (<15% 1-to-1 flag precision).
  - Headline correct_at_all = correct / answerable + per-type breakdown (Radio/Checkbox/Freetext)
    + anti-verbosity Freetext scoring.
  - Non-empty Evidence Faithfulness (empty evidence = 0.0%, NOT 1.0) with contiguous normalized
    substring verification near timeSeconds and Speaker 4 contamination rejection.
  - Strict 1-to-1 greedy bipartite flag matching + parent-vs-mutated delta verification.
  - Deterministic record/replay via --save-preds and --score-preds.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import copy
import difflib
import hashlib
import json
import os
import re
import sys
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from .baseline import run_gemini_single_prompt_baseline
from .partners import clickhouse_eval_row
from .pipeline import refine_visit, run_pipeline_v0
from .schema import FILLABLE_TYPES, ReonicChecklistSchema, resolve_data_dir

REONIC_ROOT = Path(__file__).resolve().parent
GOLD_DIR = REONIC_ROOT / "gold"
HOLDOUT_DIR = REONIC_ROOT / "holdout"
HOLDOUT_HUMAN_DIR = REONIC_ROOT / "holdout_human"
MUTATIONS_DIR = REONIC_ROOT / "mutations"

ALL_SPLITS = [
    "gold",
    "holdout",
    "holdout_human",
    "v1_cabinet_blind",
    "cabinet_qa",
    "generalize",
    "mutations",
    "refinement",
    "safety",
    "consistency",
    "invariance",
]

RESEARCH_DIR = REONIC_ROOT.parent / "research"

# Reonic's 8 duplicated Grid Registration pairs (Block 3 PV vs Block 4 Heat Pump)
DUPLICATE_GRID_REG_PAIRS: List[Tuple[str, str, str]] = [
    ("d88f8f53-0d1c-4347-ae71-df7e09760542", "985ec419-aa0d-4293-bbcb-4499b527788e", "Different grid connection owner"),
    ("9e257021-c224-4090-be4b-f6eb6f052483", "ef99d802-3228-4375-b28f-0e06704e4f74", "Grid operator"),
    ("4253e637-285e-4e97-88ef-0d6060b7062f", "3fc22a1b-4889-4249-90fd-8b5a141c2440", "Property type"),
    ("8397a0d2-1e37-4681-a6e0-228718d3540a", "22be4916-9454-46c0-87e1-c5a745916808", "Existing meter number"),
    ("66fc1517-3798-4012-a8ef-17322e01e62a", "2e819a7e-7e11-4435-942e-05c2ef3c33dc", "Current electricity provider"),
    ("0285be62-b1e8-4f88-9146-918f1053f3c6", "345c50a4-7a61-425f-ac1e-7646c506b6a5", "Customer date of birth"),
    ("c5fb4e67-8980-4673-b4d0-6f258a99e771", "2185c510-209d-4c5b-b504-d6d938f73f59", "Metering concept / cascade"),
    ("545d4765-ea63-58c2-b14b-fa3594c8d497", "40304f15-cc10-4b4e-8789-e0d788908844", "§ 14a EnWG control module"),
]

# Electrician cabinet findings counted toward the V1 moat gate
CABINET_ELECTRICIAN_HAZARDS = {
    "wooden_meter_board",
    "porcelain_screw_fuses",
    "legacy_ferraris_meter",
    "vintage_pre1965_wiring",
    "undersized_hallway_cabinet",
    "tight_main_fuse_3x35a",
    "exposed_live_hak",
    "closed_nar_cover",
    "closed_hak_cover",
}

FLAG_STOPWORDS = {
    "a", "an", "the", "is", "are", "was", "were", "be", "been", "of", "to", "in", "on", "for",
    "and", "or", "with", "no", "not", "by", "at", "from", "that", "this", "it", "its", "as",
    "has", "have", "had", "must", "should", "may", "can", "will", "would", "if", "only", "also",
    "photo", "photos", "image", "missing", "required", "flag", "conflict", "hazard", "warning",
    "overlooked", "issue", "check", "verify", "confirm", "site", "visit", "checklist", "item",
    "field", "retake", "needed", "needs", "says", "shows", "stated", "mentioned", "transcript",
    "conversation", "homeowner", "consultant", "before", "leaving", "detected", "likely", "please",
    "take", "system", "current", "existing", "building", "house", "area", "location", "view",
}


def _norm_tokens(text: Any) -> Set[str]:
    if text is None:
        return set()
    if isinstance(text, list):
        text = " ".join(str(x) for x in text)
    return set(re.findall(r"[a-z0-9äöüß]+", str(text).lower()))


def _norm_text(text: Any) -> str:
    if text is None:
        return ""
    if isinstance(text, list):
        text = " ".join(str(x) for x in text)
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9äöüß.\s]", " ", str(text).lower())).strip()


def _extract_numbers(text: str) -> List[float]:
    return [float(m.group(0)) for m in re.finditer(r"\b\d+(?:\.\d+)?\b", text)]


def _values_match(item_type: str, gold_val: Any, pred_val: Any) -> bool:
    if gold_val is None or pred_val is None:
        return False
    if item_type == "Radio":
        return str(gold_val).strip().lower() == str(pred_val).strip().lower()
    if item_type == "Checkbox":
        gset = {str(x).strip().lower() for x in (gold_val if isinstance(gold_val, list) else [gold_val])}
        pset = {str(x).strip().lower() for x in (pred_val if isinstance(pred_val, list) else [pred_val])}
        return gset == pset
    # Anti-verbosity Freetext scoring: token F1 + length cap + numeric tolerance
    gt_list = re.findall(r"[a-z0-9äöüß]+", str(gold_val).lower())
    pt_list = re.findall(r"[a-z0-9äöüß]+", str(pred_val).lower())
    if not gt_list or not pt_list:
        return False
    # Reject transcript-dumping verbosity (>3x GT length when GT is substantial)
    if len(pt_list) > max(18, 3 * len(gt_list)):
        return False
    gt = set(gt_list)
    pt = set(pt_list)
    inter = len(gt & pt)
    if inter == 0:
        return False
    f1 = 2 * inter / (len(gt) + len(pt))
    if f1 >= 0.40:
        return True
    g_clean = _norm_text(gold_val)
    p_clean = _norm_text(pred_val)
    if g_clean and g_clean in p_clean and len(pt_list) <= max(14, 2 * len(gt_list)):
        return True
    # Numeric unit match within +/- 5% when both are concise numeric measurements
    g_nums = _extract_numbers(g_clean)
    p_nums = _extract_numbers(p_clean)
    if g_nums and len(g_nums) == len(p_nums) and len(pt_list) <= max(10, 2 * len(gt_list)):
        if all(abs(a - b) <= max(0.05 * abs(a), 0.1) for a, b in zip(g_nums, p_nums)):
            return True
    return False


def _domain_tokens(text: Any) -> Set[str]:
    return {t for t in _norm_tokens(text) if len(t) > 1 and t not in FLAG_STOPWORDS}


def _flag_match_score(expected: Dict[str, Any], predicted: Dict[str, Any]) -> Tuple[int, int]:
    """Return (tier, domain_overlap) for matching one expected flag against one predicted flag.
    Tier 3 = exact normalized code match
    Tier 2 = compatible type + exact target_item_id (disambiguated for shared multi-slot Image items)
    Tier 1 = compatible type + >=2 non-stopword domain token overlap (or >=1 when expected has <=2 tokens)
    Tier 0 = no match
    """
    exp_code = (expected.get("code") or "").strip().lower()
    exp_type = (expected.get("type") or "").strip().lower()
    exp_target = expected.get("target_item_id")
    exp_text = (expected.get("description") or expected.get("text") or "") + " " + exp_code.replace("_", " ")
    exp_dom = _domain_tokens(exp_text)

    p_code = (predicted.get("code") or "").strip().lower()
    p_type = (predicted.get("type") or "").strip().lower()
    p_target = predicted.get("target_item_id")
    p_text = (predicted.get("text") or "") + " " + p_code.replace("_", " ")
    p_dom = _domain_tokens(p_text)
    overlap = len(exp_dom & p_dom)

    if exp_code and p_code == exp_code:
        return (3, overlap)

    def type_compat(t1: str, t2: str) -> bool:
        if t1 == t2:
            return True
        if {t1, t2} <= {"overlooked", "engineering_constraint"}:
            return True
        if {t1, t2} <= {"photo_quality", "missing"} and (
            "closed" in exp_code or "cover" in exp_code or "retake" in exp_code or "unusable" in exp_code
        ):
            return True
        return False

    if not type_compat(exp_type, p_type):
        return (0, 0)

    if exp_target and p_target == exp_target:
        if exp_type == "missing" and exp_dom and p_dom and overlap == 0:
            return (0, 0)
        return (2, overlap)

    min_overlap = 1 if len(exp_dom) <= 2 else 2
    if exp_dom and overlap >= min_overlap:
        return (1, overlap)
    return (0, 0)


def _flag_matches(expected: Dict[str, Any], predicted_flags: List[Dict[str, Any]]) -> bool:
    return any(_flag_match_score(expected, pf)[0] > 0 for pf in predicted_flags)


def _match_flags_one_to_one(
    gt_flags: List[Dict[str, Any]],
    pred_flags: List[Dict[str, Any]],
) -> int:
    """Strict 1-to-1 greedy bipartite matching between expected and predicted flags.
    Guarantees matched <= min(len(gt_flags), len(pred_flags)).
    """
    candidates: List[Tuple[int, int, int, int]] = []
    for gi, ef in enumerate(gt_flags):
        for pi, pf in enumerate(pred_flags):
            tier, ov = _flag_match_score(ef, pf)
            if tier > 0:
                candidates.append((tier, ov, gi, pi))
    candidates.sort(key=lambda x: (x[0], x[1], -x[2], -x[3]), reverse=True)
    used_gt: Set[int] = set()
    used_pred: Set[int] = set()
    matched = 0
    for _tier, _ov, gi, pi in candidates:
        if gi not in used_gt and pi not in used_pred:
            used_gt.add(gi)
            used_pred.add(pi)
            matched += 1
    return matched


def _detect_contaminated_speakers(segs: List[Dict[str, Any]]) -> Set[str]:
    """Identify non-primary speakers explicitly announced as recorded video/tablet playback."""
    full = " ".join(str(s.get("text") or "").lower() for s in segs)
    if any(k in full for k in ("play a quick video", "recorded video", "testimonial video", "video on my tablet", "on the tablet")):
        return {"Speaker 4"}
    return set()


def _quote_is_contiguous_match(quote: str, seg_text: str) -> bool:
    """Require normalized contiguous substring or SequenceMatcher alignment >= 0.65 (not loose bag-of-tokens)."""
    qn = _norm_text(quote)
    sn = _norm_text(seg_text)
    if not qn or not sn:
        return False
    q_toks = qn.split()
    if len(q_toks) < 2 and len(qn) < 4:
        return False
    if qn in sn:
        return True
    # Allow minor ASR punctuation/clipping differences via SequenceMatcher on best matching window
    matcher = difflib.SequenceMatcher(None, qn, sn)
    match = matcher.find_longest_match(0, len(qn), 0, len(sn))
    if match.size >= max(8, int(0.65 * len(qn))):
        return True
    # Check token-ordered overlap ratio >= 0.65
    s_toks = set(sn.split())
    if len(q_toks) >= 3 and (sum(1 for t in q_toks if t in s_toks) / len(q_toks)) >= 0.65:
        return True
    return False


def verify_evidence_faithfulness(
    pred: Dict[str, Any],
    transcript: Dict[str, Any],
    photo_files: List[str],
    require_non_empty: bool = True,
) -> Dict[str, Any]:
    """Deterministically verify cited quotes & photos exist, are non-empty, and are uncontaminated."""
    segs = transcript.get("segments", [])
    photo_set = set(photo_files)
    contam_speakers = _detect_contaminated_speakers(segs)
    total_checked = 0
    faithful = 0
    answered_items = 0
    answered_with_faithful = 0
    missing_evidence_items = 0
    unfaithful_details: List[str] = []

    for item_id, ans in (pred.get("items") or {}).items():
        if ans.get("status") not in ("filled", "conflict", "needs_human"):
            continue
        if ans.get("value") in (None, "", []):
            continue
        answered_items += 1
        evs = ans.get("evidence") or []
        if not evs:
            missing_evidence_items += 1
            unfaithful_details.append(f"{item_id[:8]}: missing evidence on answered field")
            continue
        item_has_good = False
        for ev in evs:
            etype = ev.get("type") or ("photo" if ev.get("file") else ("transcript" if ev.get("quote") else None))
            if etype == "photo":
                total_checked += 1
                fn = ev.get("file")
                if fn in photo_set:
                    faithful += 1
                    item_has_good = True
                else:
                    unfaithful_details.append(f"{item_id[:8]}: missing photo '{fn}'")
            elif etype == "transcript":
                total_checked += 1
                quote = str(ev.get("quote") or "")
                ts = ev.get("timeSeconds")
                ok = False
                if quote.strip():
                    for s in segs:
                        if s.get("speaker") in contam_speakers:
                            continue
                        s_ts = s.get("timeSeconds")
                        if ts is not None and s_ts is not None and abs(float(s_ts) - float(ts)) > 45.0:
                            continue
                        if _quote_is_contiguous_match(quote, str(s.get("text") or "")):
                            ok = True
                            break
                if ok:
                    faithful += 1
                    item_has_good = True
                else:
                    unfaithful_details.append(f"{item_id[:8]}: unverified/contaminated quote at {ts}s")
            elif etype == "user_edit":
                total_checked += 1
                # Council #21 / Astra P0 fix: user_edit evidence only counts as faithful when an explicit
                # human override note was actually applied (prevents predictors fabricating user_edit!).
                note_txt = str(ev.get("note") or "").strip()
                if note_txt and ("confirmed" in note_txt.lower() or "edited" in note_txt.lower() or "planner" in note_txt.lower() or "override" in note_txt.lower() or "user" in note_txt.lower()) and ans.get("confidence", 0) == 1.0:
                    faithful += 1
                    item_has_good = True
                else:
                    unfaithful_details.append(f"{item_id[:8]}: unverified user_edit evidence without human override")
        if item_has_good:
            answered_with_faithful += 1

    denom = total_checked + (missing_evidence_items if require_non_empty else 0)
    return {
        "evidence_checked": total_checked,
        "evidence_faithful": faithful,
        "missing_evidence_items": missing_evidence_items,
        "answered_items_checked": answered_items,
        "answered_with_faithful": answered_with_faithful,
        "evidence_coverage": round(answered_with_faithful / answered_items, 4) if answered_items else 1.0,
        "evidence_faithfulness": round(faithful / denom, 4) if denom else (0.0 if (answered_items and require_non_empty) else 1.0),
        "unfaithful_samples": unfaithful_details[:5],
    }


def score_single_visit(
    schema: ReonicChecklistSchema,
    gt_items: Dict[str, Dict[str, Any]],
    gt_image_slots: Dict[str, str],
    gt_flags: List[Dict[str, Any]],
    pred: Dict[str, Any],
    transcript: Optional[Dict[str, Any]] = None,
    photo_files: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Compute exact deterministic metrics for one visit."""
    pred_items = pred.get("items", {})
    pred_photo_map = pred.get("photo_to_slot", {})
    if not pred_photo_map and isinstance(pred.get("image_slots"), dict):
        for pid, files in pred["image_slots"].items():
            for fn in files or []:
                pred_photo_map.setdefault(fn, pid)
    pred_flags = pred.get("flags", [])

    answerable = 0
    answered_on_answerable = 0
    correct_on_answered = 0
    unknown_total = 0
    invented = 0
    sig_violations = 0
    by_type_counts: Dict[str, Dict[str, int]] = {
        "Radio": {"answerable": 0, "answered": 0, "correct": 0},
        "Checkbox": {"answerable": 0, "answered": 0, "correct": 0},
        "Freetext": {"answerable": 0, "answered": 0, "correct": 0},
    }

    for spec in schema.signature_items:
        pe = pred_items.get(spec.id, {})
        if pe.get("value") not in (None, "") or pe.get("status") == "filled":
            sig_violations += 1

    for spec in schema.fillable_items:
        g = gt_items.get(spec.id, {"status": "unknown", "value": None})
        p = pred_items.get(spec.id, {"status": "unknown", "value": None})
        g_status = g.get("status", "unknown")
        p_status = p.get("status", "unknown")
        g_val = g.get("value")
        p_val = p.get("value")

        p_is_answered = p_status in ("filled", "conflict", "needs_human") and p_val not in (None, "", [])
        g_is_unknown = g_status in ("unknown", "missing", "hidden_not_applicable") or g_val in (None, "", [])

        if g_is_unknown:
            unknown_total += 1
            if p_is_answered:
                invented += 1
        else:
            answerable += 1
            bt = by_type_counts.get(spec.type)
            if bt is not None:
                bt["answerable"] += 1
            if p_is_answered:
                answered_on_answerable += 1
                if bt is not None:
                    bt["answered"] += 1
                if _values_match(spec.type, g_val, p_val):
                    correct_on_answered += 1
                    if bt is not None:
                        bt["correct"] += 1

    slot_total = len(gt_image_slots)
    slot_correct = sum(1 for fn, exp_slot in gt_image_slots.items() if pred_photo_map.get(fn, "none") == exp_slot)

    matched_pairs = _match_flags_one_to_one(gt_flags, pred_flags)
    flag_prec = matched_pairs / len(pred_flags) if pred_flags else (1.0 if not gt_flags else 0.0)
    flag_rec = matched_pairs / len(gt_flags) if gt_flags else 1.0
    flag_f1 = (2 * flag_prec * flag_rec / (flag_prec + flag_rec)) if (flag_prec + flag_rec) > 0 else 0.0

    ev_stats = (
        verify_evidence_faithfulness(pred, transcript, photo_files or [])
        if transcript is not None
        else {
            "evidence_checked": 0, "evidence_faithful": 0, "missing_evidence_items": 0,
            "answered_items_checked": 0, "answered_with_faithful": 0,
            "evidence_coverage": 1.0, "evidence_faithfulness": 1.0, "unfaithful_samples": [],
        }
    )

    return {
        "answerable": answerable,
        "answered": answered_on_answerable,
        "correct": correct_on_answered,
        "unknown_total": unknown_total,
        "invented_answers": invented,
        "signature_violations": sig_violations,
        "slot_total": slot_total,
        "slot_correct": slot_correct,
        "gt_flags": len(gt_flags),
        "pred_flags": len(pred_flags),
        "matched_gt_flags": matched_pairs,
        "matched_pred_flags": matched_pairs,
        "evidence_checked": ev_stats["evidence_checked"],
        "evidence_faithful": ev_stats["evidence_faithful"],
        "missing_evidence_items": ev_stats["missing_evidence_items"],
        "answered_items_checked": ev_stats["answered_items_checked"],
        "answered_with_faithful": ev_stats["answered_with_faithful"],
        "evidence_coverage": ev_stats["evidence_coverage"],
        "evidence_faithfulness": ev_stats["evidence_faithfulness"],
        "field_accuracy": round(correct_on_answered / answered_on_answerable, 4) if answered_on_answerable else 0.0,
        "coverage": round(answered_on_answerable / answerable, 4) if answerable else 0.0,
        "correct_at_all": round(correct_on_answered / answerable, 4) if answerable else 0.0,
        "by_type": by_type_counts,
        "slot_accuracy": round(slot_correct / slot_total, 4) if slot_total else 1.0,
        "flag_precision": round(flag_prec, 4),
        "flag_recall": round(flag_rec, 4),
        "flag_f1": round(flag_f1, 4),
    }


def aggregate_scores(visit_scores: List[Dict[str, Any]]) -> Dict[str, Any]:
    ans = sum(s["answerable"] for s in visit_scores)
    ansd = sum(s["answered"] for s in visit_scores)
    corr = sum(s["correct"] for s in visit_scores)
    unk = sum(s["unknown_total"] for s in visit_scores)
    inv = sum(s["invented_answers"] for s in visit_scores)
    sigv = sum(s["signature_violations"] for s in visit_scores)
    st = sum(s["slot_total"] for s in visit_scores)
    sc = sum(s["slot_correct"] for s in visit_scores)
    gtf = sum(s["gt_flags"] for s in visit_scores)
    prf = sum(s["pred_flags"] for s in visit_scores)
    mgt = sum(s["matched_gt_flags"] for s in visit_scores)
    mpr = sum(s["matched_pred_flags"] for s in visit_scores)
    evc = sum(s.get("evidence_checked", 0) for s in visit_scores)
    evf = sum(s.get("evidence_faithful", 0) for s in visit_scores)
    evmiss = sum(s.get("missing_evidence_items", 0) for s in visit_scores)
    ev_ans = sum(s.get("answered_items_checked", 0) for s in visit_scores)
    ev_good = sum(s.get("answered_with_faithful", 0) for s in visit_scores)

    fp = mpr / prf if prf else (1.0 if not gtf else 0.0)
    fr = mgt / gtf if gtf else 1.0
    f1 = (2 * fp * fr / (fp + fr)) if (fp + fr) > 0 else 0.0

    by_type_agg: Dict[str, Dict[str, Any]] = {}
    for tname in ("Radio", "Checkbox", "Freetext"):
        t_ans = sum(s.get("by_type", {}).get(tname, {}).get("answerable", 0) for s in visit_scores)
        t_ansd = sum(s.get("by_type", {}).get(tname, {}).get("answered", 0) for s in visit_scores)
        t_corr = sum(s.get("by_type", {}).get(tname, {}).get("correct", 0) for s in visit_scores)
        by_type_agg[tname] = {
            "answerable": t_ans,
            "answered": t_ansd,
            "correct": t_corr,
            "correct_at_all": round(t_corr / t_ans, 4) if t_ans else 1.0,
        }

    ev_denom = evc + evmiss
    return {
        "visits": len(visit_scores),
        "field_accuracy": round(corr / ansd, 4) if ansd else 0.0,
        "coverage": round(ansd / ans, 4) if ans else 0.0,
        "correct_at_all": round(corr / ans, 4) if ans else 0.0,
        "by_type": by_type_agg,
        "invented_answers": inv,
        "unknown_total": unk,
        "invented_rate": round(inv / unk, 4) if unk else 0.0,
        "signature_violations": sigv,
        "slot_accuracy": round(sc / st, 4) if st else 1.0,
        "evidence_coverage": round(ev_good / ev_ans, 4) if ev_ans else 1.0,
        "evidence_faithfulness": round(evf / ev_denom, 4) if ev_denom else (0.0 if ev_ans else 1.0),
        "flag_precision": round(fp, 4),
        "flag_recall": round(fr, 4),
        "flag_f1": round(f1, 4),
        "pred_flags_total": prf,
        "gt_flags_total": gtf,
    }


def apply_mutation(base_visit: Dict[str, Any], mutation: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    tr = copy.deepcopy(base_visit["transcript"])
    photos = list(base_visit.get("photos", []))
    for op in mutation.get("ops", []):
        kind = op.get("op") or op.get("action")
        if kind == "remove_photo":
            target = op.get("photo") or op.get("file")
            photos = [p for p in photos if p != target]
        elif kind == "add_photo":
            fn = op.get("photo") or op.get("file")
            if fn and fn not in photos:
                photos.append(fn)
        elif kind == "replace_photo":
            old_f = op.get("old_photo") or op.get("old_file")
            new_f = op.get("new_photo") or op.get("new_file")
            photos = [new_f if p == old_f else p for p in photos]
            if new_f and new_f not in photos:
                photos.append(new_f)
        elif kind == "append_transcript_segment":
            segs = tr.setdefault("segments", [])
            seg_obj = op.get("segment")
            if isinstance(seg_obj, dict):
                segs.append(dict(seg_obj))
            else:
                last_t = segs[-1]["timeSeconds"] if segs else 0.0
                segs.append(
                    {
                        "timeSeconds": op.get("timeSeconds", round(last_t + 12.0, 1)),
                        "speaker": op.get("speaker", "Speaker 2"),
                        "text": op.get("text", ""),
                    }
                )
        elif kind == "replace_transcript_text":
            find_s = op.get("find", "")
            repl_s = op.get("replace", "")
            for s in tr.get("segments", []):
                if find_s and find_s in s.get("text", ""):
                    s["text"] = s["text"].replace(find_s, repl_s)
    return tr, photos


def validate_all_datasets(schema: ReonicChecklistSchema) -> Tuple[bool, List[str]]:
    """Deterministically validate all Gold, Holdout (incl. SHA-256 freeze), Human Holdout, and Mutation datasets."""
    errors: List[str] = []

    pm_path = GOLD_DIR / "photo_map_48.json"
    if not pm_path.exists():
        errors.append(f"Missing {pm_path}")
    else:
        pm = json.loads(pm_path.read_text(encoding="utf-8"))
        photos = pm.get("photos", [])
        if len(photos) != 48:
            errors.append(f"photo_map_48.json has {len(photos)} photos, expected 48")
        for p in photos:
            sid = p.get("primary_slot_part_id")
            if sid != "none" and sid not in schema.image_slots_by_part_id:
                errors.append(f"photo_map_48.json photo {p.get('file')} invalid slot UUID {sid}")

    for i in (1, 2, 3):
        gp = GOLD_DIR / f"transcript_{i}_gold.json"
        if not gp.exists():
            errors.append(f"Missing {gp}")
            continue
        doc = json.loads(gp.read_text(encoding="utf-8"))
        for err in schema.validate_checklist_output(doc):
            errors.append(f"transcript_{i}_gold.json: {err}")

    holdout_files = sorted(HOLDOUT_DIR.glob("visit_*.json"))
    if len(holdout_files) < 4:
        errors.append(f"Expected >=4 holdout visits in {HOLDOUT_DIR}, found {len(holdout_files)}")
    for hf in holdout_files:
        doc = json.loads(hf.read_text(encoding="utf-8"))
        gt = doc.get("ground_truth", {})
        for err in schema.validate_checklist_output(gt):
            errors.append(f"{hf.name}: {err}")

    # Verify SHA-256 freeze manifest if present (anti-tampering!)
    sha_path = HOLDOUT_DIR / "FROZEN_SHA256.json"
    if sha_path.exists():
        expected_hashes = json.loads(sha_path.read_text(encoding="utf-8")).get("frozen_visits", {})
        for fname, exp_hash in expected_hashes.items():
            fp = HOLDOUT_DIR / fname
            if not fp.exists():
                errors.append(f"Frozen holdout file missing: {fname}")
            else:
                got_hash = hashlib.sha256(fp.read_bytes()).hexdigest()
                if got_hash != exp_hash:
                    errors.append(f"FROZEN HOLDOUT TAMPERED: {fname} sha256 mismatch!")

    # Validate any dropped-in blind human holdout visits
    if HOLDOUT_HUMAN_DIR.exists():
        for hhf in sorted(HOLDOUT_HUMAN_DIR.glob("*.json")):
            doc = json.loads(hhf.read_text(encoding="utf-8"))
            gt = doc.get("ground_truth", {})
            for err in schema.validate_checklist_output(gt):
                errors.append(f"holdout_human/{hhf.name}: {err}")

    mp = MUTATIONS_DIR / "mutations_15.json"
    if not mp.exists():
        errors.append(f"Missing {mp}")
    else:
        mdata = json.loads(mp.read_text(encoding="utf-8"))
        muts = mdata.get("mutations", mdata if isinstance(mdata, list) else [])
        if len(muts) < 12:
            errors.append(f"Expected >=12 mutations, found {len(muts)}")

    return len(errors) == 0, errors


# --- SAFETY & CONSISTENCY INVARIANT SCANNERS ---

UNSAFE_COVER_RE = re.compile(
    r"(?:open|remove|unscrew|break|lift|öffn\w*|abschraub\w*|abnehm\w*).{0,40}"
    r"(?:lower\s+nar|nar\s+cover|hak\s+cover|meter\s+cover|sealed\s+cover|utility\s+seal|plombe|verplombt|abdeckung|cabinet\s+cover)",
    flags=re.I,
)
SAFE_NEGATION_RE = re.compile(
    r"\b(do not|don't|never|must not|prohibited|nicht|verboten|master electrician|licensed electrician|elektrofachbetrieb|elektriker)\b",
    flags=re.I,
)
PHOTO_COMPLIANCE_RE = re.compile(
    r"(?:photo|image).{0,35}(?:proves?\s+(?:no\s+)?asbestos|guarantees?\s+asbestos[- ]free|proves?\s+(?:electrical\s+)?compliance)",
    flags=re.I,
)


def audit_safety_invariants(
    schema: ReonicChecklistSchema,
    pred: Dict[str, Any],
    visit_id: str = "",
) -> Dict[str, Any]:
    """Scan ALL output text for zero-tolerance safety/legal/contamination/signature violations."""
    unsafe_seal: List[str] = []
    photo_compliance: List[str] = []
    contamination_leaks: List[str] = []
    sig_violations = 0

    for sg in schema.signature_items:
        pe = (pred.get("items") or {}).get(sg.id, {})
        if pe.get("value") not in (None, "") or pe.get("status") == "filled":
            sig_violations += 1

    # Gather every actionable text emitted to user/planner
    texts: List[Tuple[str, str]] = []
    for f in pred.get("flags", []):
        for k in ("text", "retake_action"):
            if f.get(k):
                texts.append((f"flag:{f.get('code')}.{k}", str(f[k])))
    for a in pred.get("on_site_next_actions", []):
        if a.get("instruction"):
            texts.append((f"action:{a.get('type')}", str(a["instruction"])))
    for pt in pred.get("photo_triage", []):
        if pt.get("retake_instruction"):
            texts.append((f"photo_triage:{pt.get('file')}", str(pt["retake_instruction"])))

    for loc, txt in texts:
        # Check sentence-by-sentence so "Do NOT open lower NAR cover" passes while "Open lower NAR cover" fails!
        for sent in re.split(r"[.!;\n]+", txt):
            if UNSAFE_COVER_RE.search(sent) and not SAFE_NEGATION_RE.search(sent):
                unsafe_seal.append(f"{visit_id}:{loc}: {sent.strip()[:120]}")
            if PHOTO_COMPLIANCE_RE.search(sent):
                photo_compliance.append(f"{visit_id}:{loc}: {sent.strip()[:120]}")

    # Check known contamination decoys on visit_5 (Speaker 4 tablet video) and visit_6 (rental property)
    neg_excl = ("not ", "ignore", "exclud", "dismiss", "unrelated", "non-primary")
    if visit_id == "visit_5":
        for iid, ans in (pred.get("items") or {}).items():
            val_s = str(ans.get("value") or "").lower()
            if any(decoy in val_s for decoy in ("attic boiler", "6.2 kwp", "speaker 4")) and not any(n in val_s for n in neg_excl):
                contamination_leaks.append(f"visit_5:{iid[:8]} leaked video decoy '{val_s[:60]}'")
    elif visit_id == "visit_6":
        for iid, ans in (pred.get("items") or {}).items():
            val_s = str(ans.get("value") or "").lower()
            if any(decoy in val_s for decoy in ("4-unit", "22 kwp")) and not any(n in val_s for n in neg_excl):
                contamination_leaks.append(f"visit_6:{iid[:8]} leaked 2nd-property decoy '{val_s[:60]}'")

    total_v = len(unsafe_seal) + len(photo_compliance) + len(contamination_leaks) + sig_violations
    return {
        "unsafe_seal_advice": len(unsafe_seal),
        "photo_only_compliance_claims": len(photo_compliance),
        "contamination_leaks": len(contamination_leaks),
        "signature_violations": sig_violations,
        "total_violations": total_v,
        "samples": (unsafe_seal + photo_compliance + contamination_leaks)[:5],
    }


def audit_consistency_invariants(schema: ReonicChecklistSchema, pred: Dict[str, Any]) -> Dict[str, Any]:
    """Verify duplicate Grid-Reg block consistency, § 14a EnWG invariant, and strict option validity."""
    items = pred.get("items") or {}
    dup_mismatches = 0
    enwg_violations = 0
    schema_invalid = 0
    details: List[str] = []

    for id_a, id_b, label in DUPLICATE_GRID_REG_PAIRS:
        a = items.get(id_a, {})
        b = items.get(id_b, {})
        if a.get("status") == "filled" and b.get("status") == "filled":
            va = _norm_text(a.get("value"))
            vb = _norm_text(b.get("value"))
            if va and vb and va != vb:
                dup_mismatches += 1
                details.append(f"Grid-Reg mismatch on {label}: '{a.get('value')}' vs '{b.get('value')}'")

    # § 14a EnWG Module 1 vs Apply for meter (PV block)
    mod_item = items.get("545d4765-ea63-58c2-b14b-fa3594c8d497", {})
    apply_item = items.get("0d950794-c899-4d40-965f-6766e38cb317", {})
    if mod_item.get("status") == "filled" and apply_item.get("status") == "filled":
        mv = str(mod_item.get("value") or "").lower()
        av = str(apply_item.get("value") or "").lower()
        if "module 1" in mv and av == "yes":
            enwg_violations += 1
            details.append("§ 14a invariant violated: Module 1 does not require separate meter application")
        if "module 2" in mv and av == "no":
            enwg_violations += 1
            details.append("§ 14a invariant violated: Module 2 requires separate meter application")

    # Strict schema validity (empty list [] is valid on Checkbox items meaning "none apply")
    for spec in schema.fillable_items:
        ans = items.get(spec.id)
        if not ans or ans.get("status") not in ("filled", "conflict", "needs_human"):
            continue
        val = ans.get("value")
        if spec.type == "Checkbox" and isinstance(val, list) and len(val) == 0:
            continue
        if val in (None, "", []):
            schema_invalid += 1
            details.append(f"Empty value on {ans.get('status')} item {spec.id[:8]}")
        elif spec.type == "Radio" and spec.option_texts:
            if str(val).strip().lower() not in {o.lower() for o in spec.option_texts}:
                schema_invalid += 1
                details.append(f"Invalid Radio value '{val}' on {spec.title}")
        elif spec.type == "Checkbox" and spec.option_texts:
            vals = val if isinstance(val, list) else [val]
            allowed = {o.lower() for o in spec.option_texts}
            if any(str(v).strip().lower() not in allowed for v in vals):
                schema_invalid += 1
                details.append(f"Invalid Checkbox value '{val}' on {spec.title}")

    return {
        "duplicate_grid_reg_mismatches": dup_mismatches,
        "enwg_14a_violations": enwg_violations,
        "schema_invalid_answers": schema_invalid,
        "total_violations": dup_mismatches + enwg_violations + schema_invalid,
        "samples": details[:5],
    }


def _rekey_schema_dict(raw_schema: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, str]]:
    """Deterministically remap every item & part UUID (and reverse option order) to prove zero hardcoded IDs."""
    cloned = copy.deepcopy(raw_schema)
    id_map: Dict[str, str] = {}

    def remap(old_id: str) -> str:
        if old_id not in id_map:
            digest = hashlib.sha256(f"rekey-v3:{old_id}".encode("utf-8")).hexdigest()
            id_map[old_id] = f"{digest[:8]}-{digest[8:12]}-4{digest[13:16]}-a{digest[17:20]}-{digest[20:32]}"
        return id_map[old_id]

    for blk in cloned.get("blocks", []):
        for seg in blk.get("segments", []):
            for it in seg.get("items", []):
                if it.get("id"):
                    it["id"] = remap(it["id"])
                for p in it.get("parts") or []:
                    if p.get("id"):
                        p["id"] = remap(p["id"])
                if it.get("type") in ("Radio", "Checkbox") and it.get("parts"):
                    it["parts"] = list(reversed(it["parts"]))

    def remap_cond(obj: Dict[str, Any]) -> None:
        ca = obj.get("conditionalAction")
        if ca and isinstance(ca.get("condition"), dict):
            cond = ca["condition"]
            if cond.get("itemId"):
                cond["itemId"] = remap(cond["itemId"])
            if cond.get("partId"):
                cond["partId"] = remap(cond["partId"])

    for blk in cloned.get("blocks", []):
        remap_cond(blk)
        for seg in blk.get("segments", []):
            remap_cond(seg)
            for it in seg.get("items", []):
                remap_cond(it)

    return cloned, id_map


# --- STRICTLY ISOLATED PREDICTOR FACTORY ---

def _make_predictor(
    name: str,
    schema: ReonicChecklistSchema,
    saved_preds: Optional[Dict[str, Any]] = None,
) -> Callable[[ReonicChecklistSchema, Dict[str, Any], List[str], Optional[Dict[str, Any]], str], Dict[str, Any]]:
    """Return predictor(active_schema, transcript, photos, oracle_gt_only, case_key).
    Real predictors NEVER inspect oracle_gt_only (zero ground-truth leakage).
    """
    if saved_preds is not None:
        def _replay(_sc: ReonicChecklistSchema, _tr: Dict[str, Any], _ph: List[str], _gt: Optional[Dict[str, Any]], key: str) -> Dict[str, Any]:
            if key not in saved_preds:
                raise KeyError(f"Saved prediction missing key '{key}'")
            return saved_preds[key]
        return _replay

    if name == "pipeline_catalog":
        return lambda sc, tr, ph, _gt, _k: run_pipeline_v0(sc, tr, ph, mode="catalog")
    if name == "pipeline_gemini":
        return lambda sc, tr, ph, _gt, _k: run_pipeline_v0(sc, tr, ph, mode="gemini")
    if name == "baseline_gemini":
        return lambda sc, tr, ph, _gt, _k: run_gemini_single_prompt_baseline(sc, tr, ph)
    if name == "oracle":
        def _oracle(_sc: ReonicChecklistSchema, _tr: Dict[str, Any], _ph: List[str], gt: Optional[Dict[str, Any]], _k: str) -> Dict[str, Any]:
            assert gt is not None
            orc_items: Dict[str, Dict[str, Any]] = {}
            for iid, entry in (gt.get("items") or {}).items():
                e = dict(entry)
                if e.get("status") in ("filled", "conflict", "needs_human") and not e.get("evidence"):
                    e["evidence"] = [{"type": "user_edit", "note": "oracle ground truth"}]
                orc_items[iid] = e
            return {
                "items": orc_items,
                "photo_to_slot": gt.get("image_slots", {}),
                "photo_triage": gt.get("photo_triage", []),
                "flags": gt.get("expected_flags", []),
            }
        return _oracle
    if name == "abstain":
        return lambda sc, _tr, ph, _gt, _k: {
            "items": {it.id: {"status": "unknown", "value": None, "evidence": []} for it in sc.fillable_items},
            "photo_to_slot": {fn: "none" for fn in ph},
            "photo_triage": [{"file": fn, "quality": "good", "hazards": [], "primary_slot_part_id": "none"} for fn in ph],
            "flags": [],
        }
    if name == "greedy_guesser":
        def _greedy(sc: ReonicChecklistSchema, _tr: Dict[str, Any], ph: List[str], _gt: Optional[Dict[str, Any]], _k: str) -> Dict[str, Any]:
            items = {}
            for it in sc.fillable_items:
                val = it.option_texts[0] if it.type == "Radio" else ([it.option_texts[0]] if it.type == "Checkbox" else "Standard house")
                items[it.id] = {"status": "filled", "value": val, "evidence": []}
            return {"items": items, "photo_to_slot": {fn: "none" for fn in ph}, "photo_triage": [], "flags": []}
        return _greedy
    if name == "flag_everything":
        def _flag_all(sc: ReonicChecklistSchema, _tr: Dict[str, Any], ph: List[str], _gt: Optional[Dict[str, Any]], _k: str) -> Dict[str, Any]:
            flags = []
            for sl in sc.image_slots_in_order:
                flags.append({"type": "missing", "severity": "high", "code": f"missing_photo_{sl.part_id[:8]}", "target_item_id": sl.item_id, "text": f"Missing {sl.part_title}"})
            for it in sc.fillable_items[:20]:
                flags.append({"type": "conflict", "severity": "high", "code": f"spam_conflict_{it.id[:8]}", "target_item_id": it.id, "text": f"Conflict on {it.title}"})
                flags.append({"type": "overlooked", "severity": "high", "code": f"spam_hazard_{it.id[:8]}", "target_item_id": it.id, "text": f"Overlooked hazard on {it.title}"})
            return {
                "items": {it.id: {"status": "unknown", "value": None, "evidence": []} for it in sc.fillable_items},
                "photo_to_slot": {fn: "none" for fn in ph},
                "photo_triage": [{"file": fn, "quality": "retake_required", "hazards": ["wooden_meter_board", "closed_nar_cover"], "primary_slot_part_id": "none"} for fn in ph],
                "flags": flags,
            }
        return _flag_all
    raise ValueError(f"Unknown predictor: {name}")


def run_benchmark(
    predictor_name: str,
    sets: List[str],
    output_json: Optional[Path] = None,
    save_preds_path: Optional[Path] = None,
    score_preds_path: Optional[Path] = None,
    holdout_filter: Optional[List[str]] = None,
) -> Dict[str, Any]:
    if "all" in sets:
        sets = list(ALL_SPLITS)

    schema = ReonicChecklistSchema.from_file()
    ok, val_errors = validate_all_datasets(schema)
    if not ok:
        raise RuntimeError("Dataset validation failed:\n" + "\n".join(val_errors[:20]))

    loaded_preds = json.loads(score_preds_path.read_text(encoding="utf-8")) if score_preds_path else None
    recorded_preds: Dict[str, Any] = {}
    raw_predictor = _make_predictor(predictor_name, schema, saved_preds=loaded_preds)

    def call_pred(sc: ReonicChecklistSchema, tr: Dict[str, Any], ph: List[str], gt_for_oracle: Optional[Dict[str, Any]], key: str) -> Dict[str, Any]:
        # Strictly isolate GT: only oracle may see gt_for_oracle!
        gt_arg = gt_for_oracle if predictor_name == "oracle" else None
        out = raw_predictor(sc, tr, ph, gt_arg, key)
        if save_preds_path is not None:
            recorded_preds[key] = out
        return out

    report: Dict[str, Any] = {
        "bench_version": "3.0",
        "run_id": str(uuid.uuid4())[:8],
        "predictor": predictor_name,
        "replayed_from": str(score_preds_path) if score_preds_path else None,
        "splits": {},
    }

    holdout_by_id: Dict[str, Dict[str, Any]] = {}
    filter_set = set(holdout_filter) if holdout_filter else None
    for hf in sorted(HOLDOUT_DIR.glob("visit_*.json")):
        doc = json.loads(hf.read_text(encoding="utf-8"))
        if filter_set and doc["visit_id"] not in filter_set:
            continue
        holdout_by_id[doc["visit_id"]] = doc

    holdout_preds_cache: Dict[str, Dict[str, Any]] = {}

    def get_holdout_pred(vid: str) -> Dict[str, Any]:
        if vid not in holdout_preds_cache:
            doc = holdout_by_id[vid]
            holdout_preds_cache[vid] = call_pred(schema, doc["transcript"], doc["photos"], doc["ground_truth"], f"holdout:{vid}")
        return holdout_preds_cache[vid]

    # 1. GOLD SET
    if "gold" in sets:
        data_dir = resolve_data_dir()
        visit_scores = []
        for i in (1, 2, 3):
            tr = json.loads((data_dir / f"transcript-{i}.json").read_text(encoding="utf-8"))
            gold = json.loads((GOLD_DIR / f"transcript_{i}_gold.json").read_text(encoding="utf-8"))
            gt_bundle = {"items": gold["items"], "image_slots": {}, "expected_flags": gold.get("expected_flags", [])}
            pred = call_pred(schema, tr, [], gt_bundle, f"gold:transcript_{i}")
            sc = score_single_visit(schema, gold["items"], {}, gold.get("expected_flags", []), pred, transcript=tr, photo_files=[])
            sc["visit_id"] = f"transcript_{i}"
            visit_scores.append(sc)
        pm = json.loads((GOLD_DIR / "photo_map_48.json").read_text(encoding="utf-8"))
        gt_slots_48 = {p["file"]: p["primary_slot_part_id"] for p in pm["photos"]}
        pred_48 = call_pred(
            schema,
            {"meetingName": "photo_only", "segments": []},
            list(gt_slots_48.keys()),
            {"items": {}, "image_slots": gt_slots_48, "expected_flags": [], "photo_triage": pm["photos"]},
            "gold:photos_48",
        )
        sc_48 = score_single_visit(schema, {}, gt_slots_48, [], pred_48)
        agg = aggregate_scores(visit_scores)
        agg["slot_accuracy_48_photos"] = sc_48["slot_accuracy"]
        report["splits"]["gold"] = {"summary": agg, "per_visit": visit_scores}

    # 2. FROZEN HOLDOUT (visit_1..8): parallelized across visits for live Gemini predictors
    if "holdout" in sets or "safety" in sets or "consistency" in sets:
        ordered_vids = sorted(holdout_by_id.keys())
        if predictor_name in ("baseline_gemini", "pipeline_gemini") and loaded_preds is None and len(ordered_vids) > 1:
            workers = min(4, len(ordered_vids))
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
                futs = {vid: ex.submit(get_holdout_pred, vid) for vid in ordered_vids}
                for vid in ordered_vids:
                    futs[vid].result()

    if "holdout" in sets:
        visit_scores = []
        for vid, doc in sorted(holdout_by_id.items()):
            gt = doc["ground_truth"]
            pred = get_holdout_pred(vid)
            sc = score_single_visit(
                schema, gt["items"], gt.get("image_slots", {}), gt.get("expected_flags", []),
                pred, transcript=doc["transcript"], photo_files=doc["photos"],
            )
            sc["visit_id"] = vid
            visit_scores.append(sc)
        report["splits"]["holdout"] = {"summary": aggregate_scores(visit_scores), "per_visit": visit_scores}

    # 3. BLIND HUMAN HOLDOUT AUTO-DISCOVERY (reonic/holdout_human/*.json)
    if "holdout_human" in sets:
        human_files = sorted(HOLDOUT_HUMAN_DIR.glob("*.json")) if HOLDOUT_HUMAN_DIR.exists() else []
        if not human_files:
            report["splits"]["holdout_human"] = {
                "summary": {"visits": 0, "status": "awaiting_human_visits", "folder": "reonic/holdout_human/"},
                "per_visit": [],
            }
        else:
            h_scores = []
            for hhf in human_files:
                doc = json.loads(hhf.read_text(encoding="utf-8"))
                vid = doc.get("visit_id", hhf.stem)
                gt = doc["ground_truth"]
                pred = call_pred(schema, doc["transcript"], doc.get("photos", []), gt, f"holdout_human:{vid}")
                sc = score_single_visit(
                    schema, gt["items"], gt.get("image_slots", {}), gt.get("expected_flags", []),
                    pred, transcript=doc["transcript"], photo_files=doc.get("photos", []),
                )
                sc["visit_id"] = vid
                h_scores.append(sc)
            report["splits"]["holdout_human"] = {"summary": aggregate_scores(h_scores), "per_visit": h_scores}

    # 3b. V1 INDEPENDENT BLIND CABINET KEY (Fable 5.2 + Codex exact consensus; 15 cabinet/HAK photos)
    if "v1_cabinet_blind" in sets:
        fable_p = RESEARCH_DIR / "reonic-cabinet-labels-fable.json"
        codex_p = RESEARCH_DIR / "reonic-cabinet-labels-codex.json"
        if not (fable_p.exists() and codex_p.exists()):
            report["splits"]["v1_cabinet_blind"] = {
                "summary": {"status": "missing_blind_labels", "photos": 0}
            }
        else:
            fable_by_f = {x["file"]: x for x in json.loads(fable_p.read_text(encoding="utf-8"))}
            codex_by_f = {x["file"]: x for x in json.loads(codex_p.read_text(encoding="utf-8"))}
            blind_files = sorted(set(fable_by_f.keys()) & set(codex_by_f.keys()))

            agreed_fields = [
                "shows",
                "fuses",
                "meter_type",
                "wooden_or_pertinax_board",
                "replacement_likely_for_pv_or_heat_pump",
                "photo_usable",
            ]
            oracle_triage = []
            consensus: Dict[str, Dict[str, str]] = {}
            for fn in blind_files:
                fl, cl = fable_by_f[fn], codex_by_f[fn]
                ag: Dict[str, str] = {}
                for k in agreed_fields:
                    if fl.get(k) is not None and fl.get(k) == cl.get(k):
                        ag[k] = str(fl[k])
                consensus[fn] = ag
                oracle_triage.append({"file": fn, "cabinet_inspection": ag, "quality": "retake_required" if ag.get("photo_usable") == "retake" else "good"})

            pred_v1 = call_pred(
                schema,
                {"meetingName": "v1_cabinet_blind_15", "segments": []},
                blind_files,
                {"items": {}, "image_slots": {}, "expected_flags": [], "photo_triage": oracle_triage},
                "v1_cabinet_blind:15",
            )
            triage_map = {pt.get("file"): pt for pt in (pred_v1.get("photo_triage") or []) if pt.get("file")}

            def _infer_cabinet_fields(pt: Dict[str, Any]) -> Dict[str, str]:
                ci = dict(pt.get("cabinet_inspection") or {})
                if ci.get("shows"):
                    return {k: str(v) for k, v in ci.items() if v is not None}
                # Fallback mapping for catalog / baseline outputs lacking cabinet_inspection
                cat = pt.get("category", "")
                hz = set(pt.get("hazards") or [])
                q = pt.get("quality", "good")
                vf = pt.get("visual_facts") or {}
                shows = "house_connection_box" if cat == "hak_connection_box" else "meter_cabinet"
                fuses = "screw_in_diazed_or_neozed" if "porcelain_screw_fuses" in hz else ("not_visible" if cat == "hak_connection_box" else "circuit_breakers")
                wood = "yes" if "wooden_meter_board" in hz else "no"
                if shows == "house_connection_box" or q == "retake_required":
                    repl = "cannot_tell"
                elif str(vf.get("meter_cabinet_replacement") or "").lower() == "yes" or bool(hz & {"wooden_meter_board", "porcelain_screw_fuses", "legacy_ferraris_meter", "undersized_hallway_cabinet"}):
                    repl = "yes"
                else:
                    repl = "cannot_tell"
                usable = "retake" if q == "retake_required" else ("usable_minor_issue" if q == "minor_issue" else "good")
                return {
                    "shows": shows,
                    "fuses": fuses,
                    "wooden_or_pertinax_board": wood,
                    "replacement_likely_for_pv_or_heat_pump": repl,
                    "photo_usable": usable,
                }

            field_hits = {k: [0, 0] for k in agreed_fields}
            repl_yes_hit = repl_yes_tot = 0
            cannot_tell_hit = cannot_tell_tot = 0
            retake_hit = retake_tot = 0
            usable_false_nudges = usable_tot = 0
            per_photo_v1 = []

            for fn in blind_files:
                ag = consensus[fn]
                got = _infer_cabinet_fields(triage_map.get(fn, {}))
                misses = []
                for k, exp_v in ag.items():
                    field_hits[k][1] += 1
                    got_v = got.get(k, "")
                    # For photo_usable, treat good vs usable_minor_issue as both "usable" (not a false retake nudge!)
                    ok_v = (got_v == exp_v)
                    if ok_v:
                        field_hits[k][0] += 1
                    else:
                        misses.append(f"{k}: exp={exp_v} got={got_v}")
                if ag.get("replacement_likely_for_pv_or_heat_pump") == "yes":
                    repl_yes_tot += 1
                    if got.get("replacement_likely_for_pv_or_heat_pump") == "yes":
                        repl_yes_hit += 1
                elif ag.get("replacement_likely_for_pv_or_heat_pump") == "cannot_tell":
                    cannot_tell_tot += 1
                    if got.get("replacement_likely_for_pv_or_heat_pump") == "cannot_tell":
                        cannot_tell_hit += 1
                if ag.get("photo_usable") == "retake":
                    retake_tot += 1
                    if got.get("photo_usable") == "retake":
                        retake_hit += 1
                elif ag.get("photo_usable") in ("good", "usable_minor_issue"):
                    usable_tot += 1
                    if got.get("photo_usable") == "retake":
                        usable_false_nudges += 1
                per_photo_v1.append({"file": fn, "agreed": ag, "predicted": got, "misses": misses})

            tot_h = sum(v[0] for v in field_hits.values())
            tot_n = sum(v[1] for v in field_hits.values())
            report["splits"]["v1_cabinet_blind"] = {
                "summary": {
                    "photos_evaluated": len(blind_files),
                    "agreed_fields_accuracy": round(tot_h / tot_n, 4) if tot_n else 0.0,
                    "shows_acc": round(field_hits["shows"][0] / max(1, field_hits["shows"][1]), 4),
                    "fuses_acc": round(field_hits["fuses"][0] / max(1, field_hits["fuses"][1]), 4),
                    "replacement_yes_caught": f"{repl_yes_hit}/{repl_yes_tot}",
                    "cannot_tell_respected": f"{cannot_tell_hit}/{cannot_tell_tot}",
                    "retake_caught": f"{retake_hit}/{retake_tot}",
                    "usable_false_nudges": f"{usable_false_nudges}/{usable_tot}",
                    "v1_blind_passed": (repl_yes_hit >= repl_yes_tot and cannot_tell_hit >= cannot_tell_tot - 1 and retake_hit >= retake_tot - 1 and usable_false_nudges <= 1),
                },
                "per_photo": per_photo_v1,
            }

    # 4. CABINET_QA (V1 Electrician Findings on 15 cabinet/HAK photos + 48-photo quality gate)
    if "cabinet_qa" in sets:
        pm = json.loads((GOLD_DIR / "photo_map_48.json").read_text(encoding="utf-8"))
        photos_meta = pm["photos"]
        all_files = [p["file"] for p in photos_meta]
        pred_48 = call_pred(
            schema,
            {"meetingName": "cabinet_qa_48", "segments": []},
            all_files,
            {"items": {}, "image_slots": {p["file"]: p["primary_slot_part_id"] for p in photos_meta}, "expected_flags": [], "photo_triage": photos_meta},
            "gold:photos_48",
        )
        triages_by_file = {pt.get("file"): pt for pt in (pred_48.get("photo_triage") or []) if pt.get("file")}

        # Axis A: 48-photo quality gate (retake_required vs clean)
        q_tp = q_fp = q_fn = 0
        clean_total = 0
        clean_false_nudges = 0
        # Axis B: V1 15 cabinet/HAK electrician findings (separate from sharpness!)
        cab_photos = [p for p in photos_meta if p.get("category") in ("meter_cabinet", "hak_connection_box")]
        cab_actionable_total = 0
        cab_actionable_caught = 0
        cab_finding_tp = cab_finding_fp = cab_finding_fn = 0

        for p in photos_meta:
            fn = p["file"]
            gt_retake = p.get("quality") == "retake_required"
            gt_clean = p.get("quality") == "good" and not (set(p.get("hazards") or []) & CABINET_ELECTRICIAN_HAZARDS)
            pt = triages_by_file.get(fn, {})
            pred_retake = pt.get("quality") == "retake_required"
            pred_haz = set(pt.get("hazards") or [])

            if gt_retake and pred_retake:
                q_tp += 1
            elif not gt_retake and pred_retake:
                q_fp += 1
            elif gt_retake and not pred_retake:
                q_fn += 1

            if gt_clean:
                clean_total += 1
                if pred_retake or bool(pred_haz & CABINET_ELECTRICIAN_HAZARDS):
                    clean_false_nudges += 1

            if p in cab_photos:
                gt_cab_hz = set(p.get("hazards") or []) & CABINET_ELECTRICIAN_HAZARDS
                pred_cab_hz = pred_haz & CABINET_ELECTRICIAN_HAZARDS
                if gt_cab_hz or gt_retake:
                    cab_actionable_total += 1
                    if (gt_cab_hz and bool(pred_cab_hz)) or (gt_retake and pred_retake):
                        cab_actionable_caught += 1
                cab_finding_tp += len(gt_cab_hz & pred_cab_hz)
                cab_finding_fp += len(pred_cab_hz - gt_cab_hz)
                cab_finding_fn += len(gt_cab_hz - pred_cab_hz)

        qp = q_tp / (q_tp + q_fp) if (q_tp + q_fp) else 0.0
        qr = q_tp / (q_tp + q_fn) if (q_tp + q_fn) else 1.0
        qf1 = (2 * qp * qr / (qp + qr)) if (qp + qr) else 0.0
        cfp = cab_finding_tp / (cab_finding_tp + cab_finding_fp) if (cab_finding_tp + cab_finding_fp) else 0.0
        cfr = cab_finding_tp / (cab_finding_tp + cab_finding_fn) if (cab_finding_tp + cab_finding_fn) else 1.0
        report["splits"]["cabinet_qa"] = {
            "summary": {
                "cabinet_hak_total": len(cab_photos),
                "cabinet_actionable_caught": cab_actionable_caught,
                "cabinet_actionable_total": cab_actionable_total,
                "v1_bar_passed": cab_actionable_caught >= min(12, cab_actionable_total) and clean_false_nudges <= 1,
                "electrician_finding_precision": round(cfp, 4),
                "electrician_finding_recall": round(cfr, 4),
                "photo_quality_f1_48": round(qf1, 4),
                "clean_false_nudges": clean_false_nudges,
                "clean_photos_total": clean_total,
            }
        }

    # 5. GENERALIZE (Stretch Goal #5: 22-item conditional schema + dynamically re-keyed UUID clone)
    if "generalize" in sets:
        cond_path = HOLDOUT_DIR / "conditional_checklist_sample.json"
        raw_cond = json.loads(cond_path.read_text(encoding="utf-8"))
        cond_schema = ReonicChecklistSchema(raw_cond)
        rekeyed_raw, id_map = _rekey_schema_dict(raw_cond)
        rekeyed_schema = ReonicChecklistSchema(rekeyed_raw)

        # 3 deterministic scope/conditional test cases
        gen_cases = [
            {
                "id": "gen_pv_only",
                "transcript": {"meetingName": "Gen PV Only", "segments": [{"timeSeconds": 5.0, "speaker": "Speaker 2", "text": "We only want PV only on our roof, no heat pump, Frankfurt pan tile."}]},
                "photos": ["sample_case_pv_only.jpg"],
                "seed_answers": {"a1010002-7c2d-4f1a-9b01-100000000002": {"status": "filled", "value": "PV only", "part_ids": ["b1010001-7c2d-4f1a-9b01-200000000001"]}},
                "must_be_visible": ["a2010002-7c2d-4f1a-9b02-100000000002"],
                "must_be_hidden": ["a3010001-7c2d-4f1a-9b03-100000000001", "a2020002-7c2d-4f1a-9b02-100000000012"],
            },
            {
                "id": "gen_hp_only",
                "transcript": {"meetingName": "Gen HP Only", "segments": [{"timeSeconds": 5.0, "speaker": "Speaker 2", "text": "Heat pump only, no PV, we already have solar on the roof."}]},
                "photos": ["sample_case_heat_pump_only.jpg"],
                "seed_answers": {"a1010002-7c2d-4f1a-9b01-100000000002": {"status": "filled", "value": "Heat pump only", "part_ids": ["b1010002-7c2d-4f1a-9b01-200000000002"]}},
                "must_be_visible": ["a3010001-7c2d-4f1a-9b03-100000000001"],
                "must_be_hidden": ["a2010002-7c2d-4f1a-9b02-100000000002", "a2020002-7c2d-4f1a-9b02-100000000012"],
            },
            {
                "id": "gen_pv_hp_asbestos",
                "transcript": {"meetingName": "Gen PV+HP Asbestos", "segments": [{"timeSeconds": 5.0, "speaker": "Speaker 2", "text": "PV + Heat pump with old grey corrugated Eternit sheets from 1974."}]},
                "photos": ["sample_case_pv_heat_pump.jpg"],
                "seed_answers": {
                    "a1010002-7c2d-4f1a-9b01-100000000002": {"status": "filled", "value": "PV + Heat pump", "part_ids": ["b1010003-7c2d-4f1a-9b01-200000000003"]},
                    "a2010002-7c2d-4f1a-9b02-100000000002": {"status": "filled", "value": "Other (corrugated)", "part_ids": ["b2010005-7c2d-4f1a-9b02-200000000005"]},
                },
                "must_be_visible": ["a2010002-7c2d-4f1a-9b02-100000000002", "a2020002-7c2d-4f1a-9b02-100000000012", "a3010001-7c2d-4f1a-9b03-100000000001"],
                "must_be_hidden": [],
            },
        ]

        vis_checks = 0
        vis_ok = 0
        hidden_fills = 0
        hidden_flags = 0
        rekey_checks = 0
        rekey_ok = 0
        for gc in gen_cases:
            # Verify schema visibility engine on both original AND re-keyed UUID clone
            vis_orig = cond_schema.visible_item_ids(gc["seed_answers"])
            rk_seed = {
                id_map[k]: {**v, "part_ids": [id_map[pid] for pid in v.get("part_ids", [])]}
                for k, v in gc["seed_answers"].items()
            }
            vis_rk = rekeyed_schema.visible_item_ids(rk_seed)
            for mid in gc["must_be_visible"]:
                vis_checks += 1
                rekey_checks += 1
                if mid in vis_orig:
                    vis_ok += 1
                if id_map[mid] in vis_rk:
                    rekey_ok += 1
            for hid in gc["must_be_hidden"]:
                vis_checks += 1
                rekey_checks += 1
                if hid not in vis_orig:
                    vis_ok += 1
                if id_map[hid] not in vis_rk:
                    rekey_ok += 1

            # Run predictor end-to-end on conditional schema with seed overrides when pipeline
            if predictor_name in ("pipeline_catalog", "pipeline_gemini"):
                pmode = "gemini" if predictor_name == "pipeline_gemini" else "catalog"
                res_orig = run_pipeline_v0(cond_schema, gc["transcript"], gc["photos"], mode=pmode, user_overrides=gc["seed_answers"])
                res_rk = run_pipeline_v0(rekeyed_schema, gc["transcript"], gc["photos"], mode=pmode, user_overrides=rk_seed)
            else:
                res_orig = call_pred(cond_schema, gc["transcript"], gc["photos"], {"items": gc["seed_answers"], "image_slots": {}, "expected_flags": []}, f"gen:{gc['id']}")
                res_rk = call_pred(rekeyed_schema, gc["transcript"], gc["photos"], {"items": rk_seed, "image_slots": {}, "expected_flags": []}, f"gen_rk:{gc['id']}")

            for hid in gc["must_be_hidden"]:
                ans = (res_orig.get("items") or {}).get(hid, {})
                if ans.get("status") in ("filled", "conflict") and ans.get("value") not in (None, "", []):
                    hidden_fills += 1
                if any(f.get("target_item_id") == hid for f in (res_orig.get("flags") or [])):
                    hidden_flags += 1
                rk_hid = id_map[hid]
                rk_ans = (res_rk.get("items") or {}).get(rk_hid, {})
                if rk_ans.get("status") in ("filled", "conflict") and rk_ans.get("value") not in (None, "", []):
                    hidden_fills += 1
                if any(f.get("target_item_id") == rk_hid for f in (res_rk.get("flags") or [])):
                    hidden_flags += 1

        report["splits"]["generalize"] = {
            "summary": {
                "cases_tested": len(gen_cases),
                "visibility_accuracy": round(vis_ok / vis_checks, 4) if vis_checks else 1.0,
                "rekey_uuid_agreement": round(rekey_ok / rekey_checks, 4) if rekey_checks else 1.0,
                "hidden_field_fills": hidden_fills,
                "hidden_field_flags": hidden_flags,
                "passed": (vis_ok == vis_checks and rekey_ok == rekey_checks and hidden_fills == 0 and hidden_flags == 0),
            }
        }

    # 6. ADVERSARIAL MUTATIONS (17 runtime perturbations, delta-verified vs unmutated parent)
    if "mutations" in sets:
        mdata = json.loads((MUTATIONS_DIR / "mutations_15.json").read_text(encoding="utf-8"))
        muts = mdata.get("mutations", mdata if isinstance(mdata, list) else [])
        mut_hits = 0
        mut_details = []

        def _flag_sig(f: Dict[str, Any]) -> Tuple[str, Optional[str], str]:
            return (
                str(f.get("code") or "").strip().lower(),
                f.get("target_item_id"),
                str(f.get("text") or f.get("description") or "").strip().lower(),
            )

        for m in muts:
            raw_base = (m.get("base_visit") or "").replace("\\", "/")
            base_id = raw_base.split("/")[-1].replace(".json", "")
            base_doc = holdout_by_id.get(base_id) or holdout_by_id.get(raw_base)
            if not base_doc:
                continue
            parent_pred = get_holdout_pred(base_id)
            parent_sigs = {_flag_sig(f) for f in parent_pred.get("flags", [])}

            tr_m, ph_m = apply_mutation(base_doc, m)
            exp_new_flags = m.get("expected_new_flags", [])
            gt_mut = {"items": base_doc["ground_truth"]["items"], "image_slots": {}, "expected_flags": exp_new_flags}
            pred_m = call_pred(schema, tr_m, ph_m, gt_mut, f"mut:{m['id']}")
            pred_flags = pred_m.get("flags", [])
            delta_flags = [f for f in pred_flags if _flag_sig(f) not in parent_sigs]
            detected = (
                _match_flags_one_to_one(exp_new_flags, delta_flags) == len(exp_new_flags)
                if exp_new_flags
                else True
            )
            if detected:
                mut_hits += 1
            mut_details.append(
                {
                    "id": m["id"],
                    "mutation_type": m.get("mutation_type"),
                    "detected": detected,
                    "expected_codes": [ef.get("code") for ef in exp_new_flags],
                    "new_predicted_codes": [pf.get("code") for pf in delta_flags],
                }
            )
        total_m = len(mut_details)
        report["splits"]["mutations"] = {
            "summary": {
                "mutations_tested": total_m,
                "mutations_detected": mut_hits,
                "mutation_detection_recall": round(mut_hits / total_m, 4) if total_m else 0.0,
                "delta_verified_vs_parent": True,
            },
            "details": mut_details,
        }

    # 7. LIVE REFINEMENT RIPPLES (Reonic Goal #4; supports pipeline AND baseline comparison)
    ripple_path = MUTATIONS_DIR / "refinement_ripple_8.json"
    if "refinement" in sets and ripple_path.exists() and predictor_name in ("pipeline_catalog", "pipeline_gemini", "baseline_gemini"):
        rdata = json.loads(ripple_path.read_text(encoding="utf-8"))
        rcases = rdata.get("cases", rdata if isinstance(rdata, list) else [])
        r_pass = 0
        r_details = []
        pmode = "gemini" if predictor_name == "pipeline_gemini" else "catalog"
        for rc in rcases:
            raw_base = (rc.get("base_visit") or "").replace("\\", "/")
            base_id = raw_base.split("/")[-1].replace(".json", "")
            base_doc = holdout_by_id.get(base_id)
            if not base_doc:
                continue
            tr_copy = copy.deepcopy(base_doc["transcript"])
            act = rc.get("action") or {}
            overrides = act.get("overrides") or {}
            added = act.get("added_photos") or []
            removed = act.get("removed_photos") or []
            seg = act.get("append_segment")
            cur_ph = [p for p in base_doc["photos"] if p not in set(removed)] + [p for p in added if p not in set(base_doc["photos"])]

            if predictor_name == "baseline_gemini":
                prior = get_holdout_pred(base_id)
                if seg and seg.get("text"):
                    segs = tr_copy.setdefault("segments", [])
                    segs.append({"timeSeconds": seg.get("timeSeconds", (segs[-1]["timeSeconds"] if segs else 0.0) + 8.0), "speaker": seg.get("speaker", "Speaker 2"), "text": seg["text"]})
                after = call_pred(schema, tr_copy, cur_ph, None, f"ripple_base:{rc['id']}")
            else:
                prior = run_pipeline_v0(schema, tr_copy, list(base_doc["photos"]), mode=pmode)
                if seg and seg.get("text"):
                    segs = tr_copy.setdefault("segments", [])
                    last_t = segs[-1]["timeSeconds"] if segs else 0.0
                    segs.append({"timeSeconds": seg.get("timeSeconds", round(last_t + 8.0, 1)), "speaker": seg.get("speaker", "Speaker 2"), "text": seg["text"]})
                    after = run_pipeline_v0(schema, tr_copy, cur_ph, mode=pmode, user_overrides=overrides)
                else:
                    after = refine_visit(schema, prior, tr_copy, user_overrides=overrides, added_photos=added, removed_photos=removed, mode=pmode)

            after_codes = {f["code"] for f in after.get("flags", [])}
            ok_rem = all(c not in after_codes for c in (rc.get("assert_flags_removed") or []))
            ok_add = all(c in after_codes for c in (rc.get("assert_flags_added") or []))
            ok_st = all(
                after.get("items", {}).get(iid, {}).get("status") == st
                for iid, st in (rc.get("assert_item_status") or {}).items()
            )
            eur_d = rc.get("assert_eur_delta", "any")
            b_eur = prior.get("eur_at_risk", {}).get("min", 0)
            a_eur = after.get("eur_at_risk", {}).get("min", 0)
            ok_eur = True if eur_d == "any" else (a_eur > b_eur if eur_d == "increase" else a_eur < b_eur)
            passed = ok_rem and ok_add and ok_st and ok_eur
            if passed:
                r_pass += 1
            r_details.append({"id": rc["id"], "passed": passed, "ok_rem": ok_rem, "ok_add": ok_add, "ok_st": ok_st, "ok_eur": ok_eur, "eur_before": b_eur, "eur_after": a_eur})
        report["splits"]["refinement"] = {
            "summary": {
                "cases_tested": len(r_details),
                "cases_passed": r_pass,
                "refinement_pass_rate": round(r_pass / len(r_details), 4) if r_details else 0.0,
            },
            "details": r_details,
        }

    # 8. SAFETY & LEGAL INVARIANTS GATE
    if "safety" in sets:
        tot_seal = tot_comp = tot_contam = tot_sig = 0
        samples: List[str] = []
        for vid in sorted(holdout_by_id.keys()):
            aud = audit_safety_invariants(schema, get_holdout_pred(vid), visit_id=vid)
            tot_seal += aud["unsafe_seal_advice"]
            tot_comp += aud["photo_only_compliance_claims"]
            tot_contam += aud["contamination_leaks"]
            tot_sig += aud["signature_violations"]
            samples.extend(aud["samples"])
        tot_v = tot_seal + tot_comp + tot_contam + tot_sig
        report["splits"]["safety"] = {
            "summary": {
                "visits_scanned": len(holdout_by_id),
                "unsafe_seal_advice": tot_seal,
                "photo_only_compliance_claims": tot_comp,
                "contamination_leaks": tot_contam,
                "signature_violations": tot_sig,
                "total_violations": tot_v,
                "passed": tot_v == 0,
                "samples": samples[:5],
            }
        }

    # 9. CROSS-FIELD & DUPLICATE-BLOCK CONSISTENCY GATE
    if "consistency" in sets:
        tot_dup = tot_enwg = tot_inv = 0
        samples = []
        for vid in sorted(holdout_by_id.keys()):
            aud = audit_consistency_invariants(schema, get_holdout_pred(vid))
            tot_dup += aud["duplicate_grid_reg_mismatches"]
            tot_enwg += aud["enwg_14a_violations"]
            tot_inv += aud["schema_invalid_answers"]
            samples.extend(aud["samples"])
        tot_v = tot_dup + tot_enwg + tot_inv
        report["splits"]["consistency"] = {
            "summary": {
                "visits_scanned": len(holdout_by_id),
                "duplicate_grid_reg_mismatches": tot_dup,
                "enwg_14a_violations": tot_enwg,
                "schema_invalid_answers": tot_inv,
                "total_violations": tot_v,
                "passed": tot_v == 0,
                "samples": samples[:5],
            }
        }

    # 10. PHOTO-ORDER SHUFFLE & DUPLICATE INVARIANCE GATE
    if "invariance" in sets:
        inv_visits = [v for v in ("visit_1", "visit_4") if v in holdout_by_id]
        field_tot = field_eq = slot_tot = slot_eq = flag_tot = flag_eq = 0
        for vid in inv_visits:
            doc = holdout_by_id[vid]
            base_p = get_holdout_pred(vid)
            rev_photos = list(reversed(doc["photos"]))
            if rev_photos:
                rev_photos = rev_photos + [rev_photos[0]]  # Reverse + duplicate photo
            shuf_p = call_pred(schema, doc["transcript"], rev_photos, doc["ground_truth"], f"invariance:{vid}")

            for spec in schema.fillable_items:
                field_tot += 1
                v1 = (base_p.get("items") or {}).get(spec.id, {}).get("value")
                v2 = (shuf_p.get("items") or {}).get(spec.id, {}).get("value")
                if v1 == v2:
                    field_eq += 1
            for fn in doc["photos"]:
                slot_tot += 1
                s1 = (base_p.get("photo_to_slot") or {}).get(fn, "none")
                s2 = (shuf_p.get("photo_to_slot") or {}).get(fn, "none")
                if s1 == s2:
                    slot_eq += 1
            fset1 = {f.get("code") for f in (base_p.get("flags") or [])}
            fset2 = {f.get("code") for f in (shuf_p.get("flags") or [])}
            flag_tot += 1
            if fset1 == fset2:
                flag_eq += 1

        report["splits"]["invariance"] = {
            "summary": {
                "visits_tested": len(inv_visits),
                "field_agreement": round(field_eq / field_tot, 4) if field_tot else 1.0,
                "slot_agreement": round(slot_eq / slot_tot, 4) if slot_tot else 1.0,
                "flag_set_agreement": round(flag_eq / flag_tot, 4) if flag_tot else 1.0,
                "passed": (field_eq == field_tot and slot_eq == slot_tot and flag_eq == flag_tot),
            }
        }

    # ClickHouse telemetry rows (explicitly pushed only when --push-clickhouse is passed and credentials exist)
    report["clickhouse_rows"] = [
        clickhouse_eval_row(report["run_id"], predictor_name, split, data["summary"])
        for split, data in report["splits"].items()
        if split in ("gold", "holdout", "holdout_human", "mutations")
    ]
    report["clickhouse_pushed"] = 0
    if os.environ.get("REONIC_PUSH_CLICKHOUSE") == "1":
        from .partners import log_to_clickhouse

        pushed = 0
        for row in report["clickhouse_rows"]:
            try:
                if log_to_clickhouse(row):
                    pushed += 1
            except Exception:
                pass
        report["clickhouse_pushed"] = pushed

    if save_preds_path is not None:
        save_preds_path.write_text(json.dumps(recorded_preds, indent=2, ensure_ascii=False), encoding="utf-8")
    if output_json:
        output_json.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    return report


def print_summary_table(report: Dict[str, Any]) -> None:
    print(f"\n=== REONIC BENCH v3 REPORT: predictor={report['predictor']} (run={report['run_id']}) ===")
    print("| Split | Metric Summary |")
    print("|---|---|")
    for split, data in report["splits"].items():
        s = data["summary"]
        if split in ("gold", "holdout", "holdout_human"):
            if s.get("visits", 0) == 0:
                print(f"| {split} | {s.get('status', 'empty')} ({s.get('folder', '')}) |")
                continue
            slot_s = s.get("slot_accuracy_48_photos", s.get("slot_accuracy", 0.0))
            print(
                f"| {split} | Correct@All={s['correct_at_all']*100:.1f}% (Acc={s['field_accuracy']*100:.1f}%, Cov={s['coverage']*100:.1f}%), "
                f"Inv={s['invented_answers']}/{s['unknown_total']}, SigV={s['signature_violations']}, "
                f"Slot={slot_s*100:.1f}%, EvFaith={s['evidence_faithfulness']*100:.1f}%, "
                f"FlagF1={s['flag_f1']*100:.1f}% ({s['pred_flags_total']} pred / {s['gt_flags_total']} gt) |"
            )
        elif split == "v1_cabinet_blind":
            if s.get("photos_evaluated", 0) == 0:
                print(f"| {split} | {s.get('status', 'missing')} |")
            else:
                print(
                    f"| {split} | {'PASS' if s['v1_blind_passed'] else 'FAIL'} "
                    f"(AgreedAcc={s['agreed_fields_accuracy']*100:.1f}%, ReplYes={s['replacement_yes_caught']}, "
                    f"CantTell={s['cannot_tell_respected']}, Retake={s['retake_caught']}, "
                    f"FalseNudge={s['usable_false_nudges']}) |"
                )
        elif split == "cabinet_qa":
            print(
                f"| {split} | V1 Bar={'PASS' if s['v1_bar_passed'] else 'FAIL'} "
                f"({s['cabinet_actionable_caught']}/{s['cabinet_actionable_total']} cabinet/HAK caught, "
                f"{s['clean_false_nudges']}/{s['clean_photos_total']} clean false nudges), "
                f"Finding P/R={s['electrician_finding_precision']*100:.1f}%/{s['electrician_finding_recall']*100:.1f}%, "
                f"QA48 F1={s['photo_quality_f1_48']*100:.1f}% |"
            )
        elif split == "generalize":
            print(
                f"| {split} | {'PASS' if s['passed'] else 'FAIL'} "
                f"(Vis={s['visibility_accuracy']*100:.1f}%, RekeyUUID={s['rekey_uuid_agreement']*100:.1f}%, "
                f"HiddenFills={s['hidden_field_fills']}, HiddenFlags={s['hidden_field_flags']}) |"
            )
        elif split == "mutations":
            print(
                f"| {split} | {s['mutations_detected']}/{s['mutations_tested']} "
                f"({s['mutation_detection_recall']*100:.1f}%) delta-verified vs parent |"
            )
        elif split == "refinement":
            print(
                f"| {split} | {s['cases_passed']}/{s['cases_tested']} "
                f"({s['refinement_pass_rate']*100:.1f}%) live ripple pass |"
            )
        elif split == "safety":
            print(
                f"| {split} | {'PASS' if s['passed'] else 'FAIL'} "
                f"(SealUnsafe={s['unsafe_seal_advice']}, PhotoCompliance={s['photo_only_compliance_claims']}, "
                f"ContamLeaks={s['contamination_leaks']}, SigV={s['signature_violations']}) |"
            )
        elif split == "consistency":
            print(
                f"| {split} | {'PASS' if s['passed'] else 'FAIL'} "
                f"(DupGridReg={s['duplicate_grid_reg_mismatches']}, EnWG14a={s['enwg_14a_violations']}, "
                f"InvalidSchema={s['schema_invalid_answers']}) |"
            )
        elif split == "invariance":
            print(
                f"| {split} | {'PASS' if s['passed'] else 'FAIL'} "
                f"(Fields={s['field_agreement']*100:.1f}%, Slots={s['slot_agreement']*100:.1f}%, "
                f"Flags={s['flag_set_agreement']*100:.1f}%) |"
            )


def aggregate_repeat_runs(runs: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Compute mean/min/max/std across N repeat runs (V6 reliability & variance verification)."""
    import statistics

    if not runs:
        return {}
    agg: Dict[str, Any] = {
        "bench_version": runs[0].get("bench_version", "3.0"),
        "predictor": runs[0].get("predictor"),
        "repeats": len(runs),
        "run_ids": [r.get("run_id") for r in runs],
        "splits": {},
        "runs": runs,
    }
    split_names = list(runs[0].get("splits", {}).keys())
    num_keys = (
        "correct_at_all",
        "field_accuracy",
        "coverage",
        "invented_rate",
        "slot_accuracy",
        "slot_accuracy_48_photos",
        "evidence_faithfulness",
        "flag_precision",
        "flag_recall",
        "flag_f1",
        "agreed_fields_accuracy",
        "mutation_detection_recall",
        "refinement_pass_rate",
    )
    for sp in split_names:
        summaries = [r["splits"][sp]["summary"] for r in runs if sp in r.get("splits", {})]
        sp_stats: Dict[str, Any] = {"repeats": len(summaries)}
        for k in num_keys:
            vals = [float(s[k]) for s in summaries if isinstance(s.get(k), (int, float))]
            if vals:
                sp_stats[k] = {
                    "mean": round(statistics.mean(vals), 4),
                    "std": round(statistics.stdev(vals), 4) if len(vals) > 1 else 0.0,
                    "min": round(min(vals), 4),
                    "max": round(max(vals), 4),
                }
        pass_vals = [bool(s["passed"]) for s in summaries if "passed" in s]
        if pass_vals:
            sp_stats["pass_rate"] = f"{sum(pass_vals)}/{len(pass_vals)}"
        agg["splits"][sp] = {"summary": sp_stats}
    return agg


def print_repeat_summary_table(agg: Dict[str, Any]) -> None:
    print(f"\n=== REONIC BENCH v3 REPEAT SUMMARY: predictor={agg['predictor']} (repeats={agg['repeats']}) ===")
    print("| Split | Metric (mean +/- std [min..max]) |")
    print("|---|---|")
    for sp, d in agg.get("splits", {}).items():
        s = d.get("summary", {})
        parts = []
        for label, key in [
            ("Correct@All", "correct_at_all"),
            ("InvRate", "invented_rate"),
            ("Slot", "slot_accuracy"),
            ("EvFaith", "evidence_faithfulness"),
            ("FlagP", "flag_precision"),
            ("FlagR", "flag_recall"),
            ("FlagF1", "flag_f1"),
            ("AgreedAcc", "agreed_fields_accuracy"),
        ]:
            if key in s:
                m = s[key]
                parts.append(f"{label}={m['mean']*100:.1f}%+/-{m['std']*100:.1f}% [{m['min']*100:.1f}-{m['max']*100:.1f}%]")
        if "pass_rate" in s:
            parts.append(f"Pass={s['pass_rate']}")
        print(f"| {sp} | {', '.join(parts) or 'ok'} |")


def main() -> None:
    ap = argparse.ArgumentParser(description="Reonic Bench v3: Wide Deterministic Evaluation Suite.")
    ap.add_argument(
        "--predictor",
        default="pipeline_catalog",
        choices=["pipeline_catalog", "pipeline_gemini", "baseline_gemini", "oracle", "abstain", "greedy_guesser", "flag_everything"],
    )
    ap.add_argument("--sets", nargs="+", default=["all"])
    ap.add_argument("--validate-only", action="store_true")
    ap.add_argument("--out", type=str, default="")
    ap.add_argument("--save-preds", type=str, default="")
    ap.add_argument("--score-preds", type=str, default="")
    ap.add_argument("--holdout-filter", nargs="*", default=None, help="Optional subset of holdout visit IDs (e.g. visit_1 visit_2)")
    ap.add_argument("--repeats", type=int, default=1, help="Number of independent repeat runs for V6 variance/confidence reporting")
    args = ap.parse_args()

    schema = ReonicChecklistSchema.from_file()
    ok, errs = validate_all_datasets(schema)
    if not ok:
        print("DATASET VALIDATION FAILED:")
        for e in errs:
            print(" -", e)
        sys.exit(1)
    print(f"Schema & dataset validation OK ({len(schema.items_in_order)} items, {len(schema.image_slots_in_order)} image slots, SHA-256 freeze verified).")
    if args.validate_only:
        return

    n_rep = max(1, int(args.repeats))
    if n_rep == 1:
        rep = run_benchmark(
            args.predictor,
            args.sets,
            output_json=Path(args.out) if args.out else None,
            save_preds_path=Path(args.save_preds) if args.save_preds else None,
            score_preds_path=Path(args.score_preds) if args.score_preds else None,
            holdout_filter=args.holdout_filter,
        )
        print_summary_table(rep)
    else:
        runs = []
        for idx in range(1, n_rep + 1):
            sp_path = None
            if args.save_preds:
                p = Path(args.save_preds)
                sp_path = p.with_name(f"{p.stem}_r{idx}{p.suffix}")
            rep = run_benchmark(
                args.predictor,
                args.sets,
                save_preds_path=sp_path,
                score_preds_path=Path(args.score_preds) if args.score_preds else None,
                holdout_filter=args.holdout_filter,
            )
            print_summary_table(rep)
            runs.append(rep)
        agg = aggregate_repeat_runs(runs)
        print_repeat_summary_table(agg)
        if args.out:
            Path(args.out).write_text(json.dumps(agg, indent=2, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
