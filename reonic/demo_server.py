"""Unified HTTP engine server for the merged Reonic Site Visit Copilot (`explore/reonic`).

Run:
    python -m reonic.demo_server --port 8765

Architecture (Step 1 v5 + Astra M-0226 + Council #19 + Truthful Hints):
  - Single VisitStateStore with atomic lock + final monotonic `(visit_id, revision)` commit guard:
    slow/late async model calls NEVER overwrite a newer retake, photo upload, or planner correction.
  - Unified fast per-photo capture path (`/api/upload-photo` & `/api/fast-nudge`):
    runs fast 3.5s per-photo check + quiet receipt + optional transcript-so-far cross-check,
    then re-checks the growing visit deterministically in code (zero extra LLM calls per photo!).
  - Explicit `supersedes_photo_id` replacement + `object_label` + idempotent `upload_id` + `sha256` cache.
  - Human-written interrupt table (`interrupt_policy.json`), no fixed 3-hint cap, dismiss/no-repeat memory.
  - Audio consent defaults OFF (§ 201 StGB + EU AI Act Art. 50); photo-only mode works 100% with consent=False.
  - ClickHouse async persistence for BOTH corrections (`sitegate_corrections`) and visit flags (`sitegate_visit_flags`).
  - Tavily reserved strictly for tiered exact-model equipment datasheet lookups (`/api/equipment-lookup`);
    regulatory rules (KfW 458, VDE-AR-N 4100, TRGS 519, § 14a EnWG) come from our version-dated checked table.
  - One-tap confirmed firm product sheet updates + undo (`/api/firm-sheet`, `/api/firm-sheet/apply`, `/api/firm-sheet/undo`)
    with hard house-fact and safety-rule guardrails.
  - Strict stateless merge seam (`POST /api/listener-proposals`) for Matej's pure listener module.
"""
from __future__ import annotations

import argparse
import base64
import concurrent.futures
import copy
import hmac
import html as _html
import io
import json
import mimetypes
import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.parse
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

MAX_JSON_BYTES = 12 * 1024 * 1024  # 12 MB payload cap (Opus P2)

from .baseline import has_gemini_auth, make_gemini_clients
from .bench import GOLD_DIR, HOLDOUT_DIR, run_benchmark, validate_all_datasets
from .confidence import attach_visit_confidence, measure_photo_pixel_quality, score_photo_verdict
from .constraints import resolve_visit
from .contract import PhotoTriage
from .live_gate import gate_live_frame
from .photo_dedup import (
    compute_photo_fingerprint,
    match_live_gate_duplicate,
    match_visit_duplicate,
)
from .partners import (
    clickhouse_list_corrections,
    clickhouse_log_correction,
    clickhouse_log_visit_flags,
    clickhouse_top_missing_flags,
    fetch_tavily_equipment_spec,
    fetch_tavily_rule_citation,
    gradium_stt_token,
    gradium_transcribe_wav,
    gradium_tts_wav,
    partner_status_summary,
    vonage_send_retake_sms,
)
from .pipeline import (
    VISION_MODEL,
    _extract_transcript_deterministic,
    extract_job_context_for_vision,
    fast_classify_speaker_roles_gemini,
    fast_nudge_photo_gemini,
    fast_nudge_to_photo_triage,
    refine_visit,
    run_pipeline_v0,
)

LIVE_TRANSCRIPT_MODEL = os.environ.get("REONIC_LIVE_TRANSCRIPT_MODEL", VISION_MODEL)
LIVE_TRANSCRIPT_THINKING = os.environ.get("REONIC_LIVE_TRANSCRIPT_THINKING", "low")
LIVE_TRANSCRIPT_PARALLEL_SHARDS = int(os.environ.get("REONIC_LIVE_TRANSCRIPT_SHARDS", "10"))
LIVE_LISTENER_MODEL = os.environ.get("REONIC_LIVE_LISTENER_MODEL", "gemini-3.5-flash-lite")
LIVE_LISTENER_THINKING_BUDGET = int(os.environ.get("REONIC_LIVE_LISTENER_THINKING_BUDGET", "0"))
LIVE_LISTENER_CHUNK_SIZE = int(os.environ.get("REONIC_LIVE_LISTENER_CHUNK_SIZE", "55"))
from .schema import ReonicChecklistSchema, SYNTHETIC_CHECKLIST_PATH, resolve_data_dir, resolve_images_dir
from .schema_conformance_diff import audit_export_conformance
from .visit_state import (
    VisitSession,
    VisitStateStore,
    compute_segment_hashes,
    compute_sha256_bytes,
    compute_sha256_file,
    compute_transcript_sha256,
    visit_store_dir_from_env,
)

try:
    from .listener import (
        analyze_listener_visit,
        build_incremental_listener_proposals,
        build_listener_proposals,
        derive_outdoor_unit_present,
        make_sitegate_llm,
    )
except ImportError:
    analyze_listener_visit = None  # type: ignore[assignment]
    build_incremental_listener_proposals = None  # type: ignore[assignment]
    build_listener_proposals = None  # type: ignore[assignment]
    derive_outdoor_unit_present = None  # type: ignore[assignment]
    make_sitegate_llm = None  # type: ignore[assignment]

WEB_DIR = Path(__file__).resolve().parent / "web"


def _timing_spans_enabled() -> bool:
    return str(os.environ.get("REONIC_TIMING_SPANS", "0")).strip().lower() in ("1", "true", "yes", "on")

_VERSION_CACHE: Optional[Dict[str, Any]] = None


def _get_build_version() -> Dict[str, Any]:
    """Return running git commit/branch metadata for GET /api/version (M-0520)."""
    global _VERSION_CACHE
    if _VERSION_CACHE is not None:
        return dict(_VERSION_CACHE)
    repo_root = Path(__file__).resolve().parent.parent
    commit = "unknown"
    branch = "unknown"
    try:
        commit = (
            subprocess.check_output(
                ["git", "rev-parse", "--short", "HEAD"],
                cwd=str(repo_root),
                stderr=subprocess.DEVNULL,
                timeout=2.0,
            )
            .decode("utf-8", errors="replace")
            .strip()
            or "unknown"
        )
        branch = (
            subprocess.check_output(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                cwd=str(repo_root),
                stderr=subprocess.DEVNULL,
                timeout=2.0,
            )
            .decode("utf-8", errors="replace")
            .strip()
            or "unknown"
        )
    except Exception:
        pass
    _VERSION_CACHE = {"commit": commit, "branch": branch}
    return dict(_VERSION_CACHE)


class AppState:
    def __init__(self) -> None:
        # Opt-in visit persistence (REONIC_VISIT_STORE_DIR): visits and their uploaded photos live under that dir,
        # so a restart (or a reboot that clears the temp dir) finds both again. Unset = memory + temp dir, as before.
        visit_store_dir = visit_store_dir_from_env()
        if visit_store_dir is not None:
            self.uploads_dir = visit_store_dir / "uploads"
        else:
            self.uploads_dir = Path(tempfile.gettempdir()) / "sitegate_uploads"
        self.uploads_dir.mkdir(parents=True, exist_ok=True)
        # Clean public-clone startup: falls back to bundled 22-item synthetic checklist when Reonic zip is absent
        self.schema = ReonicChecklistSchema.from_file(allow_synthetic_fallback=True)
        self.template_name = "default"
        self.data_dir = resolve_data_dir(allow_missing=True)
        self.images_dir = resolve_images_dir(allow_missing=True) or self.uploads_dir
        self.store = VisitStateStore(persist_dir=visit_store_dir)
        # Condition variable sharing state.store._lock so long-poll GET /api/session?wait_for_rev=N wakes immediately on commit.
        self._revision_cond = threading.Condition(self.store._lock)
        # Per-visit single-worker background delta extraction coordinator (Move 2 ship-set fix):
        # lock ordering invariant is ALWAYS state.store._lock -> state._bg_delta_lock.
        self._bg_delta_lock = threading.Lock()
        self._bg_delta_slots: Dict[str, Dict[str, Any]] = {}
        # Optional test hook invoked just before atomic commit_visit_result (None in production)
        self._pre_commit_hook: Optional[Callable[[str, int, str], None]] = None
        # Pre-warm google.genai import & singleton HTTP client in background so first photo avoids ~1.5-2.5s cold init
        import sys as _sys

        if (
            "unittest" not in _sys.modules
            and str(os.environ.get("REONIC_WARMUP_CLIENTS", "1")).strip().lower() not in ("0", "false", "no", "off")
        ):
            def _warm_clients() -> None:
                try:
                    if has_gemini_auth():
                        make_gemini_clients()
                except Exception:
                    pass

            threading.Thread(target=_warm_clients, daemon=True).start()

    @property
    def sessions(self) -> Dict[str, VisitSession]:
        return self.store.sessions

    def _photo_sha(self, filename: str) -> str:
        for d in (self.uploads_dir, self.images_dir):
            p = d / filename
            if p.exists():
                return compute_sha256_file(p)
        return compute_sha256_bytes(filename.encode("utf-8"))

    def log_clickhouse_async(self, session_id: str, result: Dict[str, Any]) -> None:
        """Fire-and-forget daemon thread so ClickHouse latency/outage NEVER blocks photo capture or HTTP routes."""
        def _worker() -> None:
            try:
                clickhouse_log_visit_flags(session_id, result)
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True).start()

    def log_correction_async(self, entry: Dict[str, Any]) -> None:
        """Fire-and-forget daemon thread persisting project-scoped correction into ClickHouse `sitegate_corrections`."""
        def _worker() -> None:
            try:
                clickhouse_log_correction(entry)
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True).start()

    def notify_revision_in_lock(self) -> None:
        """Wake any GET /api/session long-poll waiters (caller MUST hold state.store._lock)."""
        self._revision_cond.notify_all()

    def is_background_delta_active(self, session_id: str) -> bool:
        """Return True while a background delta worker is running or has a queued job for `session_id`."""
        with self._bg_delta_lock:
            slot = self._bg_delta_slots.get(session_id)
            return bool(slot and (slot.get("running") or slot.get("pending_job") is not None))

    def invalidate_background_delta(self, session_id: str) -> None:
        """Invalidate any in-flight or queued background delta job for `session_id` so a newer sync wins."""
        with self._bg_delta_lock:
            slot = self._bg_delta_slots.get(session_id)
            if slot is not None:
                slot["latest_gen"] += 1
                slot["pending_job"] = None

    def schedule_background_delta(self, session_id: str, job: Dict[str, Any]) -> int:
        """Coalesce and schedule background Stage 3 delta extraction with strictly ONE worker per visit."""
        with self._bg_delta_lock:
            slot = self._bg_delta_slots.setdefault(
                session_id, {"running": False, "latest_gen": 0, "pending_job": None}
            )
            slot["latest_gen"] += 1
            gen = slot["latest_gen"]
            job_with_gen = dict(job)
            job_with_gen["gen"] = gen
            slot["pending_job"] = job_with_gen
            if not slot["running"]:
                slot["running"] = True
                threading.Thread(
                    target=_background_delta_worker,
                    args=(self, session_id),
                    daemon=True,
                    name=f"bg-delta-{session_id[:16]}",
                ).start()
            return gen

    def list_visits(self) -> List[Dict[str, Any]]:
        visits: List[Dict[str, Any]] = []
        for hf in sorted(HOLDOUT_DIR.glob("visit_*.json")):
            doc = json.loads(hf.read_text(encoding="utf-8"))
            visits.append(
                {
                    "id": doc["visit_id"],
                    "kind": "frozen_holdout",
                    "title": doc.get("title", doc["visit_id"]),
                    "photo_count": len(doc.get("photos", [])),
                    "segment_count": len(doc.get("transcript", {}).get("segments", [])),
                }
            )
        for i in (1, 2, 3):
            if self.data_dir is None:
                continue
            tp = self.data_dir / f"transcript-{i}.json"
            if tp.exists():
                tr = json.loads(tp.read_text(encoding="utf-8"))
                visits.append(
                    {
                        "id": f"real_transcript_{i}",
                        "kind": "real_transcript",
                        "title": tr.get("meetingName", f"Transcript {i}"),
                        "photo_count": 0,
                        "segment_count": len(tr.get("segments", [])),
                    }
                )
        return visits

    def load_visit_payload(self, visit_id: str) -> Dict[str, Any]:
        hf = HOLDOUT_DIR / f"{visit_id}.json"
        if hf.exists():
            return json.loads(hf.read_text(encoding="utf-8"))
        if visit_id.startswith("real_transcript_") and self.data_dir is not None:
            idx = visit_id.split("_")[-1]
            tp = self.data_dir / f"transcript-{idx}.json"
            tr = json.loads(tp.read_text(encoding="utf-8"))
            return {"visit_id": visit_id, "title": tr.get("meetingName", visit_id), "photos": [], "transcript": tr}
        raise KeyError(f"Unknown visit_id: {visit_id}")

    def list_photo_catalog(self) -> List[Dict[str, Any]]:
        pm = GOLD_DIR / "photo_map_48.json"
        if pm.exists():
            return json.loads(pm.read_text(encoding="utf-8")).get("photos", [])
        return [{"file": p.name, "category": "unknown", "quality": "good"} for p in sorted(self.images_dir.glob("*.jpeg"))]


def _sync_session_triages(sess: VisitSession, result: Dict[str, Any]) -> None:
    by_file = {pt.get("file"): pt for pt in (result.get("photo_triage") or []) if pt.get("file")}
    for rec in sess.active_records():
        pt = by_file.get(rec.file)
        if pt is not None:
            rec.triage = pt
            is_offtopic_checked = "off_topic_cannot_tell" in (pt.get("quality_issues") or [])
            rec.triage_status = (
                "not_checked" if (pt.get("quality") == "not_checked" and not is_offtopic_checked) else "checked"
            )
            if not rec.receipt_text:
                lbl = str(pt.get("category") or "photo").replace("_", " ")
                rec.receipt_text = (
                    "Not checked / can't tell: photo does not show a meter cabinet, roof, or heating system"
                    if is_offtopic_checked
                    else ("Saved (not checked yet)" if rec.triage_status == "not_checked" else f"Checked: shows {lbl}")
                )


def _rebuild_visit_result_in_lock(
    state: AppState,
    sess: VisitSession,
    *,
    check_stage: str = "mid_visit",
    extra_tr_flags: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Deterministically re-aggregate ALL currently active photos, transcript claims, listener discrepancies,
    and planner overrides IN CODE (<2ms) under state.store._lock (fixes Sol #4 + Opus #3 concurrent-upload race!)."""
    all_triages: List[PhotoTriage] = []
    for r_act in sess.active_records():
        if r_act.triage:
            pt_obj = PhotoTriage(**{k: v for k, v in r_act.triage.items() if k in PhotoTriage.__dataclass_fields__})
            if r_act.object_label and pt_obj.object_label == "primary":
                pt_obj.object_label = r_act.object_label
            all_triages.append(pt_obj)
    prior_meta = copy.deepcopy((sess.result or {}).get("meta") or {})
    raw_claims = prior_meta.get("raw_transcript_claims")
    if raw_claims is None:
        raw_claims = _extract_transcript_deterministic(state.schema, sess.transcript)
    raw_tr_flags = list(prior_meta.get("raw_transcript_flags") or [])
    if extra_tr_flags:
        raw_tr_flags.extend(extra_tr_flags)
    raw_fups = list(prior_meta.get("raw_homeowner_followups") or [])
    firm_thresholds = state.store.get_firm_thresholds(sess.firm_id)

    result = resolve_visit(
        schema=state.schema,
        photo_triages=all_triages,
        transcript_claims=raw_claims,
        transcript_segments=sess.transcript.get("segments", []),
        user_overrides=sess.overrides,
        transcript_flags=raw_tr_flags,
        check_missing_photos=bool(all_triages),
        homeowner_followups=raw_fups,
        check_stage=check_stage,
        firm_thresholds=firm_thresholds,
        listener_discrepancies=sess.listener_discrepancies,
        building_context=sess.building_context,
    )
    photo_ov: Dict[str, Dict[str, Any]] = {}
    cq_map: Dict[str, Dict[str, Any]] = {}
    for r_act in sess.active_records():
        if isinstance(r_act.client_quality, dict):
            cq_map[r_act.file] = r_act.client_quality
        if isinstance(r_act.triage, dict) and isinstance(r_act.triage.get("confidence_basis"), list):
            photo_ov[r_act.file] = r_act.triage
        elif isinstance(r_act.preliminary_nudge, dict) and isinstance(r_act.preliminary_nudge.get("confidence_basis"), list):
            photo_ov[r_act.file] = r_act.preliminary_nudge
    attach_visit_confidence(
        result,
        photo_confidence_overrides=photo_ov,
        client_quality_by_file=cq_map,
        transcript_segments=sess.transcript.get("segments", []),
    )
    result["meta"] = {
        **prior_meta,
        "predictor": f"pipeline_v0:fast_incremental:{sess.mode}",
        "raw_transcript_claims": raw_claims,
        "raw_transcript_flags": raw_tr_flags,
        "raw_homeowner_followups": raw_fups,
    }
    return result


def _build_live_listener_llm(compact_known_roles: bool = False) -> Optional[Any]:
    if make_sitegate_llm is None:
        return None
    try:
        return make_sitegate_llm(
            model=LIVE_LISTENER_MODEL,
            temperature=0.0,
            thinking_budget=LIVE_LISTENER_THINKING_BUDGET,
            compact_known_roles=compact_known_roles,
        )
    except TypeError:
        return make_sitegate_llm()


_GENERIC_LISTENER_SPEAKERS = {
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

_EXPLICIT_SPEAKER_ROLE_MAP = {
    "installer": "installer",
    "consultant": "installer",
    "salesperson": "installer",
    "technician": "installer",
    "rep": "installer",
    "homeowner": "homeowner",
    "customer": "homeowner",
    "resident": "homeowner",
    "client": "homeowner",
}


def _infer_explicit_speaker_roles(segs: List[Dict[str, Any]]) -> Dict[str, str]:
    """Deterministically map explicit non-generic role labels (e.g. iOS 'Installer'/'Customer') in 0 ms."""
    roles: Dict[str, str] = {}
    for seg in segs or []:
        if not isinstance(seg, dict):
            continue
        sp = str(seg.get("speaker") if "speaker" in seg else seg.get("speaker_raw") or "").strip()
        if not sp or sp.lower() in _GENERIC_LISTENER_SPEAKERS:
            continue
        mapped = _EXPLICIT_SPEAKER_ROLE_MAP.get(sp.lower())
        if mapped:
            roles[sp] = mapped
    return roles


def _count_normalized_listener_segments(segs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Return substantive non-blank turns matching reonic.listener.adapter._extract_segments_list."""
    return [s for s in (segs or []) if isinstance(s, dict) and str(s.get("text") or "").strip()]


def _norm_diarized_role(val: Any) -> str:
    r = str(val or "").strip().lower()
    if r == "customer":
        return "homeowner"
    return r


def _can_use_compact_known_roles(
    target_segs: List[Dict[str, Any]],
    known_roles: Optional[Dict[str, str]],
) -> bool:
    """Permit slim-schema speaker_turns omission ONLY when every distinct speaker in target_segs is a
    diarized non-generic label mapped in known_roles (with both installer and homeowner roles present).
    Shared/single-channel labels (e.g. iOS 'Conversation') or newly appearing speakers keep full per-turn classification."""
    if not target_segs or not known_roles:
        return False
    valid_roles = {
        str(k).strip(): _norm_diarized_role(v)
        for k, v in known_roles.items()
        if str(k).strip()
        and str(k).strip().lower() not in _GENERIC_LISTENER_SPEAKERS
        and _norm_diarized_role(v) in ("installer", "homeowner", "video_or_other")
    }
    if len(valid_roles) < 2:
        return False
    role_values = set(valid_roles.values())
    if "installer" not in role_values or "homeowner" not in role_values:
        return False
    seen_speakers: set[str] = set()
    for seg in target_segs:
        sp = str(seg.get("speaker") if "speaker" in seg else seg.get("speaker_raw") or "").strip()
        if not sp or sp.lower() in _GENERIC_LISTENER_SPEAKERS:
            return False
        if sp not in valid_roles:
            return False
        seen_speakers.add(sp)
    return bool(seen_speakers)


def _compute_listener_proposals_outside_lock(
    state: AppState,
    segs_snap: List[Dict[str, Any]],
    photos_snap: List[Dict[str, Any]],
    mode_snap: str,
    *,
    session_id: Optional[str] = None,
) -> Optional[Tuple[Dict[str, Any], Dict[str, Any]]]:
    """Run pure listener outside lock with prefix-incremental caching and 1-wave parallel cold extraction.
    - Exact match: 0 LLM calls (<2ms deterministic photo crosscheck).
    - Append-only growth: resumes from cached normalized `processed_count` (never raw segment index) so
      blank/dropped turns in the prefix can NEVER skip appended corrections.
    - Cold multi-chunk (>40 segs): runs ~0.8s speaker-role pre-pass then 1 parallel wave when all speakers are diarized.
    - Edited/deleted earlier segment: prefix mismatch -> full fresh re-extraction with replace_all=True."""
    if build_listener_proposals is None or not segs_snap:
        return None
    t_lst0 = time.monotonic()
    record_spans = _timing_spans_enabled()
    lst_spans: Dict[str, Any] = {}
    norm_segs = _count_normalized_listener_segments(segs_snap)
    if not norm_segs:
        return {"active_discrepancies": [], "replace_all": True}, {
            "listener_transcript_cache_hit": True,
            "listener_extract_mode": "empty",
            "listener_delta_segments": 0,
        }
    use_llm = bool(mode_snap == "gemini" and has_gemini_auth() and make_sitegate_llm)
    t_hc0 = time.monotonic()
    tr_sha = compute_transcript_sha256(segs_snap)
    seg_hashes = compute_segment_hashes(segs_snap)
    lst_scope = f"listener:{f'llm:{LIVE_LISTENER_MODEL}' if use_llm else 'offline'}"
    lst_key = f"{lst_scope}:{tr_sha}"
    exact_state = state.store.get_cached_listener_extract(lst_key)
    prefix_hit = (
        None
        if exact_state is not None
        else state.store.find_longest_listener_prefix(lst_scope, seg_hashes, session_id=session_id)
    )
    t_hc1 = time.monotonic()
    if record_spans:
        lst_spans["hash_and_cache_ms"] = round((t_hc1 - t_hc0) * 1000.0, 2)
        lst_spans["model"] = LIVE_LISTENER_MODEL if use_llm else "offline"
        lst_spans["thinking_budget"] = LIVE_LISTENER_THINKING_BUDGET
    listener_cache_hit = exact_state is not None
    listener_extract_mode = "cache_hit" if listener_cache_hit else "full_extract"
    listener_delta_count = 0
    role_classify_ms = 0.0
    use_compact_used = False
    analysis_timing: Optional[Dict[str, Any]] = None
    try:
        if analyze_listener_visit is not None:
            if exact_state is not None:
                analysis = analyze_listener_visit(
                    segs_snap,
                    photos_snap,
                    llm=None,
                    preextracted_transcript_state=exact_state,
                    start_offset=None,
                )
            elif prefix_hit is not None and 0 < prefix_hit[0] < len(segs_snap):
                _matched_len, base_state = prefix_hit
                prior_processed = int((base_state or {}).get("processed_count", 0))
                if prior_processed < 0 or prior_processed > len(norm_segs):
                    prior_processed = 0
                pending_norm = norm_segs[prior_processed:]
                if not pending_norm:
                    listener_cache_hit = True
                    listener_extract_mode = "cache_hit"
                    listener_delta_count = 0
                    analysis = analyze_listener_visit(
                        segs_snap,
                        photos_snap,
                        llm=None,
                        preextracted_transcript_state=base_state,
                        start_offset=None,
                    )
                else:
                    listener_extract_mode = "incremental_delta"
                    listener_delta_count = len(pending_norm)
                    base_roles = dict(state.store.get_cached_speaker_roles(session_id))
                    base_roles.update((base_state or {}).get("known_roles") or {})
                    base_roles.update(_infer_explicit_speaker_roles(pending_norm))
                    use_compact = _can_use_compact_known_roles(pending_norm, base_roles)
                    use_compact_used = use_compact
                    llm_fn = _build_live_listener_llm(compact_known_roles=use_compact) if use_llm else None
                    analysis = analyze_listener_visit(
                        segs_snap,
                        photos_snap,
                        llm=llm_fn,
                        preextracted_transcript_state=base_state,
                        start_offset=prior_processed,
                        precomputed_speaker_roles=base_roles or None,
                        chunk_size=LIVE_LISTENER_CHUNK_SIZE,
                        max_workers=10,
                    )
                if isinstance(analysis.get("speaker_roles"), dict):
                    state.store.put_cached_speaker_roles(session_id, analysis["speaker_roles"])
                if isinstance(analysis.get("transcript_state"), dict):
                    state.store.put_cached_listener_extract(
                        lst_key,
                        analysis["transcript_state"],
                        seg_hashes=seg_hashes,
                        scope_prefix=lst_scope,
                        session_id=session_id,
                    )
            else:
                pre_roles: Dict[str, str] = dict(state.store.get_cached_speaker_roles(session_id))
                pre_roles.update(_infer_explicit_speaker_roles(norm_segs))
                distinct_non_generic = {
                    str(s.get("speaker") if "speaker" in s else s.get("speaker_raw") or "").strip()
                    for s in norm_segs
                    if str(s.get("speaker") if "speaker" in s else s.get("speaker_raw") or "").strip()
                    and str(s.get("speaker") if "speaker" in s else s.get("speaker_raw") or "").strip().lower()
                    not in _GENERIC_LISTENER_SPEAKERS
                }
                missing_diarized = [sp for sp in distinct_non_generic if sp not in pre_roles]
                if use_llm and len(distinct_non_generic) >= 2 and missing_diarized and len(norm_segs) >= 6:
                    t_rc0 = time.monotonic()
                    try:
                        client_r, _, _ = make_gemini_clients()
                        classified = fast_classify_speaker_roles_gemini(client_r, segs_snap)
                        if classified:
                            pre_roles.update(classified)
                            state.store.put_cached_speaker_roles(session_id, classified)
                    except Exception:
                        pass
                    role_classify_ms = round((time.monotonic() - t_rc0) * 1000.0, 2)
                use_compact = _can_use_compact_known_roles(norm_segs, pre_roles)
                use_compact_used = use_compact
                llm_fn = _build_live_listener_llm(compact_known_roles=use_compact) if use_llm else None
                analysis = analyze_listener_visit(
                    segs_snap,
                    photos_snap,
                    llm=llm_fn,
                    precomputed_speaker_roles=pre_roles or None,
                    chunk_size=LIVE_LISTENER_CHUNK_SIZE,
                    max_workers=10,
                )
                if isinstance(analysis.get("speaker_roles"), dict):
                    state.store.put_cached_speaker_roles(session_id, analysis["speaker_roles"])
                if isinstance(analysis.get("transcript_state"), dict):
                    state.store.put_cached_listener_extract(
                        lst_key,
                        analysis["transcript_state"],
                        seg_hashes=seg_hashes,
                        scope_prefix=lst_scope,
                        session_id=session_id,
                    )
            if isinstance(analysis.get("timing_ms"), dict):
                analysis_timing = analysis["timing_ms"]
            proposals = {"active_discrepancies": analysis.get("active_discrepancies") or [], "replace_all": True}
        else:
            llm_fn = _build_live_listener_llm(compact_known_roles=False) if use_llm else None
            proposals = build_listener_proposals(segs_snap, photos_snap, llm=llm_fn)
            if isinstance(proposals, dict):
                proposals["replace_all"] = True
    except Exception:
        return None
    meta: Dict[str, Any] = {
        "listener_transcript_cache_hit": listener_cache_hit,
        "listener_extract_mode": listener_extract_mode,
        "listener_delta_segments": listener_delta_count,
    }
    if record_spans:
        lst_spans["role_classify_ms"] = role_classify_ms
        lst_spans["compact_known_roles"] = use_compact_used
        lst_spans["extract_mode"] = listener_extract_mode
        if analysis_timing is not None:
            lst_spans["adapter_timing_ms"] = analysis_timing
        lst_spans["listener_total_ms"] = round((time.monotonic() - t_lst0) * 1000.0, 2)
        meta["listener_timing_spans"] = lst_spans
    return proposals, meta


def _commit_listener_proposals_in_lock(
    state: AppState,
    sess: VisitSession,
    proposals: Dict[str, Any],
    meta: Dict[str, Any],
    *,
    expected_revision: int,
    check_stage: str,
    rebuild_result: bool = True,
) -> Dict[str, Any]:
    prev_discs = copy.deepcopy(sess.listener_discrepancies)
    ok_p, info = sess.apply_listener_proposals(proposals, expected_revision=expected_revision)
    if ok_p and rebuild_result and sess.result is not None and sess.listener_discrepancies != prev_discs:
        orig_pred = (sess.result.get("meta") or {}).get("predictor")
        fresh = _rebuild_visit_result_in_lock(state, sess, check_stage=check_stage)
        if orig_pred:
            fresh.setdefault("meta", {})["predictor"] = orig_pred
        sess.commit_visit_result(sess.revision, fresh)
    if sess.result is not None:
        sess.result.setdefault("meta", {}).update(meta)
    return {**info, **meta}


def _refresh_listener_proposals(
    state: AppState,
    sess: VisitSession,
    *,
    expected_revision: int,
    check_stage: str,
    rebuild_result: bool = True,
) -> Optional[Dict[str, Any]]:
    """Run Matej's pure listener outside lock and commit via VisitSession.apply_listener_proposals."""
    if build_listener_proposals is None:
        return None
    with state.store._lock:
        segs_snap = copy.deepcopy(sess.transcript.get("segments") or [])
        if not segs_snap:
            if sess.listener_discrepancies:
                sess.listener_discrepancies = []
                if rebuild_result and sess.result is not None:
                    fresh = _rebuild_visit_result_in_lock(state, sess, check_stage=check_stage)
                    sess.commit_visit_result(sess.revision, fresh)
            return None
        photos_snap = [r.to_dict() for r in sess.active_records()]
        mode_snap = sess.mode
        sid_snap = sess.visit_id

    computed = _compute_listener_proposals_outside_lock(state, segs_snap, photos_snap, mode_snap, session_id=sid_snap)
    if computed is None:
        return None
    proposals, meta = computed
    with state.store._lock:
        return _commit_listener_proposals_in_lock(
            state,
            sess,
            proposals,
            meta,
            expected_revision=expected_revision,
            check_stage=check_stage,
            rebuild_result=rebuild_result,
        )


def _refresh_listener_incremental(
    state: AppState,
    sess: VisitSession,
    *,
    new_segments: List[Dict[str, Any]],
    expected_revision: int,
    check_stage: str,
    rebuild_result: bool = True,
    hook_op: str = "incremental_listener",
) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    """C4 incremental said-vs-seen hook: inspect ONLY newly appended sentence(s) against active
    photos on gemini-4-hydrogen (no full-transcript re-extraction), then commit with revision check."""
    if not new_segments:
        return False, "no_new_segments", None
    new_ids = {str(s.get("turn_id") or "") for s in new_segments if s.get("turn_id")}
    with state.store._lock:
        all_segs = copy.deepcopy(sess.transcript.get("segments") or [])
        prior_segs = (
            [s for s in all_segs if str(s.get("turn_id") or "") not in new_ids]
            if new_ids
            else all_segs[: max(0, len(all_segs) - len(new_segments))]
        )
        photos_snap = [r.to_dict() for r in sess.active_records()]
        mode_snap = sess.mode
        sid_snap = sess.visit_id

    proposals: Dict[str, Any] = {"active_discrepancies": [], "replace_all": False}
    pending_cache_put: Optional[Tuple[str, Dict[str, Any], List[str], str, str, Optional[Dict[str, str]]]] = None
    use_llm = bool(mode_snap == "gemini" and has_gemini_auth() and make_sitegate_llm)
    lst_scope = f"listener:{f'llm:{LIVE_LISTENER_MODEL}' if use_llm else 'offline'}"
    all_norm = _count_normalized_listener_segments(all_segs)
    prior_norm = _count_normalized_listener_segments(prior_segs)
    norm_new = _count_normalized_listener_segments(new_segments)

    prior_state: Optional[Dict[str, Any]] = None
    can_chain_state = False
    if analyze_listener_visit is not None and all_norm:
        if not prior_norm:
            can_chain_state = True
        else:
            prior_tr_sha = compute_transcript_sha256(prior_segs)
            prior_state = state.store.get_cached_listener_extract(f"{lst_scope}:{prior_tr_sha}")
            if prior_state is not None and int(prior_state.get("processed_count", -1)) == len(prior_norm):
                can_chain_state = True

    if can_chain_state and analyze_listener_visit is not None:
        base_roles = dict(state.store.get_cached_speaker_roles(sid_snap))
        if isinstance(prior_state, dict):
            base_roles.update(prior_state.get("known_roles") or {})
        base_roles.update(_infer_explicit_speaker_roles(all_norm))
        delta_norm = all_norm[len(prior_norm) :]
        use_compact_inc = _can_use_compact_known_roles(delta_norm, base_roles)
        llm_fn = _build_live_listener_llm(compact_known_roles=use_compact_inc) if use_llm else None
        try:
            analysis = analyze_listener_visit(
                all_segs,
                photos_snap,
                llm=llm_fn,
                preextracted_transcript_state=prior_state,
                start_offset=len(prior_norm),
                precomputed_speaker_roles=base_roles or None,
                chunk_size=LIVE_LISTENER_CHUNK_SIZE,
                max_workers=10,
            )
            proposals = {
                "active_discrepancies": analysis.get("active_discrepancies") or [],
                "replace_all": bool(prior_state is not None),
            }
            ts_state = analysis.get("transcript_state")
            if isinstance(ts_state, dict):
                all_tr_sha = compute_transcript_sha256(all_segs)
                all_seg_hashes = compute_segment_hashes(all_segs)
                sp_roles = analysis.get("speaker_roles") if isinstance(analysis.get("speaker_roles"), dict) else None
                pending_cache_put = (
                    f"{lst_scope}:{all_tr_sha}",
                    ts_state,
                    all_seg_hashes,
                    lst_scope,
                    sid_snap,
                    sp_roles,
                )
        except Exception:
            proposals = {"active_discrepancies": [], "replace_all": False}
    elif build_incremental_listener_proposals is not None:
        cached_roles = state.store.get_cached_speaker_roles(sid_snap)
        cached_roles.update(_infer_explicit_speaker_roles(prior_segs))
        cached_roles.update(_infer_explicit_speaker_roles(new_segments))
        use_compact_inc = _can_use_compact_known_roles(norm_new, cached_roles)
        llm_fn = _build_live_listener_llm(compact_known_roles=use_compact_inc) if use_llm else None
        try:
            proposals = build_incremental_listener_proposals(
                new_segments,
                photos_snap,
                recent_context=prior_segs[-6:],
                prior_segments=prior_segs,
                known_speaker_roles=cached_roles or None,
                llm=llm_fn,
            )
        except Exception:
            proposals = {"active_discrepancies": [], "replace_all": False}

    if state._pre_commit_hook is not None:
        state._pre_commit_hook(sess.visit_id, expected_revision, hook_op)

    with state.store._lock:
        if expected_revision != sess.revision:
            return (
                False,
                f"stale_revision_discarded (expected={expected_revision}, current={sess.revision})",
                {"reason": "stale_revision_discarded", "current_revision": sess.revision},
            )
        ok_p, info = sess.apply_listener_proposals(proposals, expected_revision=expected_revision)
        if not ok_p:
            return False, str((info or {}).get("reason") or "listener_rejected"), info
        if pending_cache_put is not None:
            p_key, p_ts, p_hashes, p_scope, p_sid, p_roles = pending_cache_put
            state.store.put_cached_listener_extract(
                p_key,
                p_ts,
                seg_hashes=p_hashes,
                scope_prefix=p_scope,
                session_id=p_sid,
            )
            if p_roles:
                state.store.put_cached_speaker_roles(p_sid, p_roles)
        if rebuild_result:
            orig_pred = ((sess.result or {}).get("meta") or {}).get("predictor")
            fresh = _rebuild_visit_result_in_lock(state, sess, check_stage=check_stage)
            if orig_pred:
                fresh.setdefault("meta", {})["predictor"] = orig_pred
            ok_c, reason = sess.commit_visit_result(sess.revision, fresh)
            if ok_c:
                state.log_clickhouse_async(sess.visit_id, sess.result or fresh)
            return ok_c, reason, info
        return True, "committed", info


class _BufferedTranscriptCacheView:
    """Read-through view of VisitStateStore for background Stage 3 delta extraction.

    Reads existing photo and transcript caches, while buffering transcript cache writes until
    the atomic revision-checked commit succeeds (so a superseded background job can never
    corrupt `last_transcript_seg_hashes_by_scope` for a newer sync).
    """

    def __init__(self, store: VisitStateStore) -> None:
        self._store = store
        self.pending_transcript_puts: List[
            Tuple[str, Dict[str, Any], Optional[List[str]], Optional[str], Optional[str]]
        ] = []

    def get_cached_triage(self, *args: Any, **kwargs: Any) -> Any:
        return self._store.get_cached_triage(*args, **kwargs)

    def put_cached_triage(self, *args: Any, **kwargs: Any) -> None:
        return None

    def get_cached_transcript_extract(self, cache_key: str) -> Optional[Dict[str, Any]]:
        return self._store.get_cached_transcript_extract(cache_key)

    def find_longest_transcript_prefix(
        self,
        scope_prefix: str,
        seg_hashes: List[str],
        *,
        session_id: Optional[str] = None,
    ) -> Optional[Tuple[int, Dict[str, Any]]]:
        return self._store.find_longest_transcript_prefix(scope_prefix, seg_hashes, session_id=session_id)

    def put_cached_transcript_extract(
        self,
        cache_key: str,
        payload: Dict[str, Any],
        seg_hashes: Optional[List[str]] = None,
        *,
        scope_prefix: Optional[str] = None,
        session_id: Optional[str] = None,
    ) -> None:
        self.pending_transcript_puts.append(
            (
                cache_key,
                copy.deepcopy(payload),
                list(seg_hashes) if seg_hashes is not None else None,
                scope_prefix,
                session_id,
            )
        )

    def flush_to_store(self) -> None:
        for cache_key, payload, seg_hashes, scope_prefix, session_id in self.pending_transcript_puts:
            self._store.put_cached_transcript_extract(
                cache_key,
                payload,
                seg_hashes=seg_hashes,
                scope_prefix=scope_prefix,
                session_id=session_id,
            )


def _execute_one_background_delta_job(state: AppState, session_id: str, job: Dict[str, Any]) -> None:
    """Run normal Stage 3 delta extraction outside lock and commit only if revision & generation still match."""
    with state.store._lock:
        with state._bg_delta_lock:
            slot = state._bg_delta_slots.get(session_id)
            if slot is None or slot.get("latest_gen") != job["gen"]:
                return
        sess = state.store.get(session_id)
        if (
            sess is None
            or sess is not job["sess"]
            or sess.revision != job["expected_revision"]
            or sess.transcript_sha256 != job["tr_sha"]
        ):
            return

    cache_view: Optional[_BufferedTranscriptCacheView] = None
    bg_res: Optional[Dict[str, Any]] = None
    for _attempt in range(2):
        cache_view = _BufferedTranscriptCacheView(state.store)
        bg_res = run_pipeline_v0(
            state.schema,
            job["tr_snap"],
            job["active_files"],
            mode=job["mode"],
            user_overrides=job["ov_snap"],
            images_dir=state.images_dir,
            extra_images_dirs=[state.uploads_dir],
            triage_cache=cache_view,
            check_stage=job["check_stage"],
            firm_thresholds=job["ft_snap"],
            listener_discrepancies=job["ld_snap"],
            prechecked_triages=job["prechecked_map"],
            transcript_model=LIVE_TRANSCRIPT_MODEL,
            transcript_thinking=LIVE_TRANSCRIPT_THINKING,
            transcript_parallel_shards=LIVE_TRANSCRIPT_PARALLEL_SHARDS,
            building_context=job["bctx_snap"],
            photo_object_labels=job["obj_labels_snap"],
            cache_session_id=session_id,
        )
        if not (bg_res.get("meta") or {}).get("transcript_partial"):
            break
        # Re-check staleness before retrying a transient partial/503 error
        with state.store._lock:
            with state._bg_delta_lock:
                slot = state._bg_delta_slots.get(session_id)
                if slot is None or slot.get("latest_gen") != job["gen"]:
                    return
            sess_chk = state.store.get(session_id)
            if (
                sess_chk is None
                or sess_chk is not job["sess"]
                or sess_chk.revision != job["expected_revision"]
                or sess_chk.transcript_sha256 != job["tr_sha"]
            ):
                return
    if bg_res is None or cache_view is None or (bg_res.get("meta") or {}).get("transcript_partial"):
        return

    with state.store._lock:
        with state._bg_delta_lock:
            slot = state._bg_delta_slots.get(session_id)
            if slot is None or slot.get("latest_gen") != job["gen"]:
                return
        sess = state.store.get(session_id)
        if (
            sess is None
            or sess is not job["sess"]
            or sess.revision != job["expected_revision"]
            or sess.transcript_sha256 != job["tr_sha"]
        ):
            return
        cache_view.flush_to_store()
        prior_meta = (sess.result or {}).get("meta") or {}
        bg_meta = bg_res.setdefault("meta", {})
        for k in (
            "listener_transcript_cache_hit",
            "listener_extract_mode",
            "listener_delta_segments",
            "listener_timing_spans",
        ):
            if k in prior_meta and k not in bg_meta:
                bg_meta[k] = copy.deepcopy(prior_meta[k])
        bg_meta["background_delta_pending"] = False
        bg_meta["background_delta_committed"] = True
        new_rev = sess.next_revision()
        ok_bg, _ = sess.commit_visit_result(new_rev, bg_res)
        if ok_bg:
            state.notify_revision_in_lock()
            state.log_clickhouse_async(session_id, sess.result or bg_res)
            state.store.persist_visit(session_id)


def _background_delta_worker(state: AppState, session_id: str) -> None:
    """Single per-visit background worker loop draining coalesced delta jobs sequentially."""
    while True:
        with state.store._lock:
            with state._bg_delta_lock:
                slot = state._bg_delta_slots.get(session_id)
                if slot is None or slot.get("pending_job") is None:
                    if slot is not None:
                        slot["running"] = False
                    state.notify_revision_in_lock()
                    return
                job = slot["pending_job"]
                slot["pending_job"] = None
        try:
            _execute_one_background_delta_job(state, session_id, job)
        except Exception:
            pass


def _build_export_doc_in_lock(state: AppState, session_id: str, sess: VisitSession) -> Dict[str, Any]:
    r = sess.result or {}
    return {
        "type": state.schema.type,
        "visit_id": session_id,
        "revision": sess.revision,
        "result_revision": sess.result_revision,
        "consent_audio": sess.consent_audio,
        "handoff_status": r.get("handoff_status"),
        "visit_scope": r.get("visit_scope"),
        "risk_impact_summary": r.get("risk_impact_summary"),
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
            for iid, ans in (r.get("items") or {}).items()
        ],
        "imageSlots": r.get("image_slots") or {},
        "activePhotos": [pr.to_dict() for pr in sess.active_records()],
        "flags": {
            "retake": [f for f in (r.get("flags") or []) if f.get("disposition") == "retake"],
            "specialist_review": [f for f in (r.get("flags") or []) if f.get("disposition") == "specialist_review"],
            "unresolved": [f for f in (r.get("flags") or []) if f.get("disposition") == "unresolved"],
        },
        "on_site_hints": r.get("on_site_hints") or [],
        "building_priors": r.get("building_priors") or {"active": False, "inspection_cues": [], "audit_discrepancies": []},
        "listener_discrepancies": list(sess.listener_discrepancies),
        "homeowner_followups": r.get("homeowner_followups") or [],
    }


def _render_handoff_html(state: AppState, session_id: str, sess: VisitSession) -> bytes:
    r = sess.result or {}
    items = list((r.get("items") or {}).values())
    flags = list(r.get("flags") or [])
    active_photos = sess.active_records()
    # The page names photos by their number on this page, never by the engine's file name.
    photo_no = {pr.file: i + 1 for i, pr in enumerate(active_photos)}
    _file_re = re.compile(r"\b(?:Photo\s+)?upload_[0-9A-Za-z]+\.(?:jpe?g|png|heic)\b", re.IGNORECASE)

    def _clean(text: Any) -> str:
        return _file_re.sub(lambda m: f"Photo {photo_no[m.group(0).split()[-1]]}" if m.group(0).split()[-1] in photo_no else "Photo", str(text or ""))

    def _is_edited(it: dict) -> bool:
        return any(ev.get("type") == "user_edit" for ev in (it.get("evidence") or []))

    def _said_at(it: dict) -> set:
        return {ev.get("timeSeconds") for ev in (it.get("evidence") or []) if ev.get("type") == "transcript" and ev.get("timeSeconds") is not None}

    # An answer read from the same sentence as one the rep corrected may be stale: say so instead of showing it as plain.
    corrected_at: dict = {}
    for it in items:
        if _is_edited(it):
            for t in _said_at(it):
                corrected_at.setdefault(t, str(it.get("title") or ""))

    filled_rows = []
    for it in items:
        st = str(it.get("status") or "unknown")
        if st not in ("filled", "conflict", "needs_human"):
            continue
        val = it.get("value")
        val_txt = ", ".join(str(x) for x in val) if isinstance(val, list) else str(val or "")
        edited = _is_edited(it)
        # One entry per photo and per quote (the longest quote at a time wins).
        photos_seen: list = []
        quotes: dict = {}
        notes: list = []
        for ev in (it.get("evidence") or []):
            if ev.get("type") == "photo" and ev.get("file"):
                if ev["file"] not in photos_seen:
                    photos_seen.append(ev["file"])
            elif ev.get("quote"):
                key = ev.get("timeSeconds", "untimed")
                if len(str(ev["quote"])) > len(quotes.get(key, "")):
                    quotes[key] = str(ev["quote"])
            elif ev.get("note") and ev.get("type") != "user_edit":
                notes.append(str(ev["note"]))
        ev_bits = []
        if edited:
            ev_bits.append("Set on site by the rep")
        for f in photos_seen:
            ev_bits.append(f"Photo {photo_no[f]}" if f in photo_no else "Photo (replaced since)")
        for key, q in quotes.items():
            label = "Said before the correction" if edited else "Quote"
            ev_bits.append(f"{label} ({_html.escape(str(key))}s): \"{_html.escape(q[:100])}\"")
        for n in notes:
            ev_bits.append(f"Planner edit: {_html.escape(n)}")
        stale_of = None if edited else next((corrected_at[t] for t in _said_at(it) if t in corrected_at), None)
        if stale_of:
            st = "check after correction"
            ev_bits.insert(0, f"Check: the rep corrected '{_html.escape(stale_of)}' from the same sentence")
        filled_rows.append(
            f"<tr><td><strong>{_html.escape(str(it.get('title') or ''))}</strong></td>"
            f"<td>{_html.escape(st)}</td>"
            f"<td>{_html.escape(val_txt)}</td>"
            f"<td>{'; '.join(ev_bits) or 'No citation'}</td></tr>"
        )
    flag_rows = "".join(
        f"<li><strong>[{_html.escape(str(f.get('severity') or '').upper())} | {_html.escape(str(f.get('disposition') or 'unresolved'))}]</strong> "
        f"{_html.escape(_clean(f.get('text')))}"
        + (f" <em>(Ref: {_html.escape(str(f['rule_citation']))})</em>" if f.get("rule_citation") else "")
        + "</li>"
        for f in flags
    ) or "<li>No open flags recorded.</li>"
    tok_qs = f"?token={urllib.parse.quote(sess.access_token)}" if sess.access_token else ""
    dedup_dropped = sum(int(getattr(pr, "duplicate_count", 0) or 0) for pr in active_photos)
    photo_cards = "".join(
        f"<div class='pcard'><img src='/photos/{urllib.parse.quote(pr.file)}{tok_qs}' alt='Photo {i + 1}' />"
        f"<div class='pcap'><strong>Photo {i + 1}</strong> ({_html.escape(pr.object_label)})"
        + (
            f" <span style='color:#64748b;'>(+{int(getattr(pr, 'duplicate_count', 0) or 0)} repeat{'s' if int(getattr(pr, 'duplicate_count', 0) or 0) != 1 else ''} skipped)</span>"
            if int(getattr(pr, "duplicate_count", 0) or 0) > 0
            else ""
        )
        + f"<br/>{_html.escape(_clean(pr.receipt_text or pr.triage_status))}</div></div>"
        for i, pr in enumerate(active_photos)
    ) or "<p>No active photos attached.</p>"
    sig_rows = "".join(
        f"<div class='sigline'><span>{_html.escape(sig.title)}</span><span class='sigbox'>Human signature required (never AI-filled)</span></div>"
        for sig in state.schema.signature_items
    )
    doc = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Site Visit Planner Handoff - {_html.escape(session_id)}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; color:#0f172a; background:#f8f9fb; margin:0; padding:24px; }}
  .sheet {{ max-width:960px; margin:0 auto; background:#fff; border:1px solid #e2e8f0; border-radius:12px; padding:28px; }}
  .hdr {{ display:flex; justify-content:space-between; align-items:flex-start; border-bottom:2px solid #2563eb; padding-bottom:14px; margin-bottom:20px; }}
  .btn {{ background:#2563eb; color:#fff; border:none; border-radius:8px; padding:9px 16px; font-weight:600; cursor:pointer; }}
  h1 {{ margin:0 0 4px; font-size:22px; }} h2 {{ font-size:16px; margin:22px 0 10px; color:#1e293b; }}
  table {{ width:100%; border-collapse:collapse; font-size:13px; }}
  th, td {{ text-align:left; border-bottom:1px solid #e2e8f0; padding:8px 10px; vertical-align:top; }}
  th {{ background:#f1f5f9; font-weight:600; }}
  .pgrid {{ display:grid; grid-template-columns:repeat(auto-fill, minmax(180px, 1fr)); gap:12px; }}
  .pcard {{ border:1px solid #e2e8f0; border-radius:8px; overflow:hidden; background:#f8fafc; }}
  .pcard img {{ width:100%; height:130px; object-fit:cover; display:block; }}
  .pcap {{ padding:8px; font-size:12px; }}
  .sigline {{ display:flex; justify-content:space-between; padding:10px 0; border-bottom:1px dashed #cbd5e1; font-size:13px; }}
  .sigbox {{ color:#64748b; font-style:italic; }}
  @media print {{ body {{ background:#fff; padding:0; }} .sheet {{ border:none; padding:0; }} .no-print {{ display:none; }} }}
</style></head><body><div class="sheet">
  <div class="hdr">
    <div>
      <h1>Site Visit Planner Handoff Sheet</h1>
      <div style="font-size:13px; color:#475569;">Visit: <strong>{_html.escape(session_id)}</strong> | Revision {sess.revision} | Template: {_html.escape(state.schema.type)} ({len(state.schema.fillable_items)} fillable items) | Status: <strong>{_html.escape(str(r.get('handoff_status') or 'open'))}</strong></div>
      <div style="font-size:12px; color:#64748b; margin-top:4px;">Audio consent: {'ON' if sess.consent_audio else 'OFF (photo-only)'} | Open items: {r.get('held_open_count', 0)} | Not captured yet: {r.get('not_captured_yet_count', 0)}{f' | Duplicates skipped: {dedup_dropped}' if dedup_dropped > 0 else ''}</div>
    </div>
    <button class="btn no-print" onclick="window.print()">Print / Save PDF</button>
  </div>
  <h2>Flags, Retakes &amp; Specialist Reviews ({len(flags)})</h2>
  <ul style="font-size:13px; line-height:1.55;">{flag_rows}</ul>
  <h2>Verified &amp; Flagged Checklist Answers ({len(filled_rows)})</h2>
  <table><thead><tr><th>Checklist Item</th><th>Status</th><th>Value</th><th>Evidence</th></tr></thead>
  <tbody>{''.join(filled_rows) or '<tr><td colspan="4">No checklist answers filled yet.</td></tr>'}</tbody></table>
  <h2>Active Site Photos ({len(active_photos)})</h2>
  <div class="pgrid">{photo_cards}</div>
  <h2>Signatures (Strictly Human-Only)</h2>
  {sig_rows}
</div></body></html>"""
    return doc.encode("utf-8")


def _strip_exif_gps_bytes(raw_img: bytes) -> bytes:
    """Re-encode real uploaded images without EXIF/GPS metadata (Aikido/GDPR hygiene).
    Falls back cleanly to raw bytes for synthetic/minimal test fixtures that Pillow cannot decode."""
    try:
        from PIL import Image, ImageOps  # type: ignore

        with Image.open(io.BytesIO(raw_img)) as im:
            im = ImageOps.exif_transpose(im)
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=88)
            return buf.getvalue()
    except Exception:
        return raw_img


def _strip_exif_and_prepare_bytes(
    raw_img: bytes,
    *,
    max_dim: int = 768,
    quality: int = 82,
) -> Tuple[bytes, Optional[bytes]]:
    """Single-decode EXIF strip + model-ready JPEG resize so fast_nudge skips a second disk decode."""
    try:
        from PIL import Image, ImageOps  # type: ignore

        with Image.open(io.BytesIO(raw_img)) as im:
            im = ImageOps.exif_transpose(im)
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
            buf_full = io.BytesIO()
            im.save(buf_full, format="JPEG", quality=88)
            full_bytes = buf_full.getvalue()
            w, h = im.size
            if max(w, h) <= max_dim:
                resized_bytes = full_bytes
            else:
                rgb_copy = im.convert("RGB") if im.mode != "RGB" else im.copy()
                rgb_copy.thumbnail((max_dim, max_dim))
                buf_res = io.BytesIO()
                rgb_copy.save(buf_res, format="JPEG", quality=quality)
                resized_bytes = buf_res.getvalue()
            return full_bytes, resized_bytes
    except Exception:
        return raw_img, None


def _has_unauthorized_photo_refs_in_lock(
    state: AppState,
    sess: VisitSession,
    photo_names: Optional[List[str]],
    *,
    is_admin: bool,
) -> bool:
    """Block non-admin callers from attaching photos not already owned by this visit (Astra M-0520/C9).

    Matches exact stored filenames only and rejects any path separator/traversal segment.
    """
    if not _require_token_enabled() or is_admin or not photo_names:
        return False
    owned = {str(r.file) for r in sess.photo_records.values()} | {
        str(fn) for fn in sess.active_photo_files()
    }
    for fn in photo_names:
        raw = str(fn)
        if not raw or "/" in raw or "\\" in raw or Path(raw).name != raw or raw not in owned:
            return True
    return False


def _apply_client_context_md_in_lock(sess: VisitSession, body: Dict[str, Any]) -> None:
    """Ingest free-form project Markdown notes (iOS client_context_md) as read-only Scope 2 priors."""
    md_raw = body.get("client_context_md")
    if isinstance(md_raw, str):
        sess.set_client_context_md(md_raw, bump_revision=False)


def _require_token_enabled() -> bool:
    """C9 (M-0415 / M-0435 / M-0463): visit/photo/session/admin token gates are DENY BY DEFAULT.

    Explicitly set REONIC_REQUIRE_TOKEN=0 (or SITEGATE_REQUIRE_TOKEN=0) only for local-only dev.
    """
    raw = os.environ.get("REONIC_REQUIRE_TOKEN")
    if raw is None:
        raw = os.environ.get("SITEGATE_REQUIRE_TOKEN")
    if raw is None:
        return True
    return str(raw).strip().lower() not in ("0", "false", "no", "off")


def _get_or_create_authorized_session_in_lock(
    state: AppState,
    session_id: str,
    *,
    mode: str,
    incoming_token: str = "",
    is_admin: bool = False,
    require_token: Optional[bool] = None,
) -> Tuple[Optional[VisitSession], bool, bool, Optional[Dict[str, Any]]]:
    """Atomic create-or-authorize session lookup (caller MUST hold state.store._lock).

    Supports BOTH:
      - Client-chosen X-Visit-Token (M-0464/M-0465): if incoming_token (>=16 chars) is sent on the
        creating call, the engine binds it as sess.access_token and omits access_token from responses.
      - Engine-chosen fallback: if no client token is sent on creation, engine generates a random token
        and emits visit_meta.access_token ONLY on that creating response.
    Any subsequent request for an existing visit without matching X-Visit-Token (or admin token)
    gets 403 {"error": ..., "code": "visit_token_required"} and NEVER receives access_token (M-0463).
    """
    req_tok = _require_token_enabled() if require_token is None else bool(require_token)
    tok = str(incoming_token or "").strip()
    existing = state.store.sessions.get(session_id)
    if existing is None:
        sess = state.store.get_or_create(session_id, mode=mode)
        if tok and len(tok) >= 16:
            sess.access_token = tok
            return sess, True, False, None
        return sess, True, True, None
    if req_tok and not is_admin:
        if not (tok and existing.access_token and hmac.compare_digest(tok, existing.access_token)):
            return None, False, False, {
                "error": "Invalid or missing visit access token",
                "code": "visit_token_required",
            }
    return existing, False, False, None


def _finalize_upload_nudge_confidence(
    nudge: Dict[str, Any],
    slot_part_id: str,
    *,
    client_quality: Optional[Dict[str, Any]],
    pixel_qa: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Preserve any parallel second-opinion earned confidence from fast_nudge_photo_gemini,
    while monotonically folding in client_quality / pixel_qa / slot routing."""
    re_scored = score_photo_verdict(
        nudge,
        client_quality=client_quality,
        pixel_qa=pixel_qa,
        slot_part_id=slot_part_id,
    )
    if isinstance(nudge.get("confidence"), (int, float)) and isinstance(nudge.get("confidence_basis"), list):
        base_conf = float(nudge["confidence"])
        base_basis = list(nudge["confidence_basis"])
        if client_quality:
            no_cq = score_photo_verdict(nudge, pixel_qa=pixel_qa, slot_part_id=slot_part_id)
            if no_cq["confidence"] > 0.0:
                ratio = re_scored["confidence"] / no_cq["confidence"]
                base_conf = round(min(base_conf, base_conf * ratio, re_scored["confidence"]), 4)
            else:
                base_conf = min(base_conf, re_scored["confidence"])
            for tag in re_scored["confidence_basis"]:
                if tag.startswith("client_warning:") and tag not in base_basis:
                    base_basis.append(tag)
        else:
            base_conf = round(min(base_conf, re_scored["confidence"]), 4)
        from .confidence import DEFAULT_CONFIDENCE_THRESHOLD as _CONF_THR

        needs_c = base_conf < _CONF_THR
        if needs_c and not any(t.startswith("below_threshold:") for t in base_basis):
            base_basis.append(f"below_threshold:{_CONF_THR:.2f}")
        return {
            "confidence": base_conf,
            "confidence_basis": base_basis,
            "needs_planner_confirm": needs_c,
        }
    return re_scored


def _handle_unified_photo_capture(
    state: AppState,
    body: Dict[str, Any],
    *,
    incoming_token: str = "",
    is_admin: bool = False,
) -> Tuple[int, Dict[str, Any]]:
    """Unified fast per-photo capture path used by BOTH /api/upload-photo AND /api/fast-nudge (Step 1 v5 + Sol + Opus):
    1. Enforces C9 visit-token auth BEFORE touching disk or session state (M-0463/M-0464).
    2. Idempotent `upload_id` checked BEFORE writing bytes to disk (zero orphan files on retry!).
    3. Registers photo under VisitState lock with explicit `supersedes_photo_id` and `object_label`.
    4. Runs fast single-photo check (~3.5s on Gemini 4 Hydrogen, separate 'fast' sha256 cache tier)
       OR honest 'not_checked' offline record when no model key is present.
    5. Under lock, if this photo is still active (NOT superseded), commits its triage AND rebuilds the
       deterministic visit aggregate across ALL active photos so concurrent uploads NEVER drop hazards!"""
    t_photo_req0 = time.monotonic()
    record_spans = _timing_spans_enabled()
    photo_spans: Dict[str, Any] = {}
    data_url = str(body.get("data_url") or "")
    if "," in data_url:
        data_url = data_url.split(",", 1)[1]
    if not data_url:
        return 400, {"error": "Missing base64 image data_url"}

    session_id = str(body.get("session_id") or "live_hud")
    mode = "gemini" if has_gemini_auth() else "catalog"
    check_stage = str(body.get("check_stage") or "mid_visit")
    use_transcript_ctx = bool(body.get("include_transcript_context", False))
    upload_id = body.get("upload_id")
    object_label = str(body.get("object_label") or "primary")
    capture_source = str(body.get("capture_source") or "manual").strip().lower()
    allow_dedup = bool(body.get("allow_dedup", True))
    supersedes_photo_id = body.get("supersedes_photo_id")

    with state.store._lock:
        sess, _created, emit_token, auth_err = _get_or_create_authorized_session_in_lock(
            state,
            session_id,
            mode=mode,
            incoming_token=incoming_token,
            is_admin=is_admin,
        )
        if auth_err is not None or sess is None:
            return 403, auth_err or {"error": "Invalid or missing visit access token", "code": "visit_token_required"}
        sess.mode = mode
        _apply_client_context_md_in_lock(sess, body)
        req_job_summary = extract_job_context_for_vision(sess.client_context_md, sess.building_context)
        req_job_key = req_job_summary["cache_key"] if req_job_summary is not None else "blind"
        expected_rev = body.get("expected_revision")
        if expected_rev is not None and int(expected_rev) < sess.revision:
            return 200, {
                "session_id": session_id,
                "stale_discarded": True,
                "revision": sess.revision,
                "photos": sess.active_photo_files(),
                "visit_meta": sess.snapshot_meta(include_access_token=emit_token),
                "result": sess.result,
            }

        # Idempotent retry check BEFORE writing bytes to disk (Opus P2: zero orphan files!).
        # Blocker 7: compare job_cache_key before reusing so changed job notes force a fresh check.
        if upload_id:
            dup = sess.find_record_by_upload_id(str(upload_id))
            if dup is not None and dup.job_cache_key == req_job_key:
                dup_nudge = dup.preliminary_nudge if isinstance(dup.preliminary_nudge, dict) else {}
                dup_conf = (
                    {
                        "confidence": dup_nudge["confidence"],
                        "confidence_basis": list(dup_nudge.get("confidence_basis") or []),
                        "needs_planner_confirm": bool(dup_nudge.get("needs_planner_confirm", True)),
                    }
                    if "confidence" in dup_nudge
                    else score_photo_verdict(dup_nudge, client_quality=dup.client_quality)
                )
                return 200, {
                    "session_id": session_id,
                    "duplicate_ignored": True,
                    "revision": sess.revision,
                    "photo_id": dup.photo_id,
                    "file": dup.file,
                    "url": f"/photos/{dup.file}",
                    "receipt": dup.receipt_text or "Already saved",
                    "nudge": dup.preliminary_nudge,
                    "confidence": dup_conf["confidence"],
                    "confidence_basis": dup_conf["confidence_basis"],
                    "needs_planner_confirm": dup_conf["needs_planner_confirm"],
                    "photos": sess.active_photo_files(),
                    "visit_meta": sess.snapshot_meta(include_access_token=emit_token),
                    "transcript": sess.transcript,
                    "result": sess.result,
                }

        # Fast pre-check inside lock: auth + stale_revision + upload_id dedup BEFORE decoding/writing image bytes!
        pass

    # Decode, strip EXIF/GPS, prepare resized vision bytes, hash, and persist OUTSIDE VisitStateStore._lock!
    t_dec0 = time.monotonic()
    decoded_bytes = base64.b64decode(data_url)
    t_dec1 = time.monotonic()
    _fn_max_dim = int(os.environ.get("SITEGATE_FAST_NUDGE_MAX_DIM", "768"))
    _fn_jpeg_q = int(os.environ.get("SITEGATE_FAST_NUDGE_JPEG_QUALITY", "82"))
    raw_img, pre_resized_jpeg = _strip_exif_and_prepare_bytes(
        decoded_bytes, max_dim=_fn_max_dim, quality=_fn_jpeg_q
    )
    t_exif1 = time.monotonic()
    sha = compute_sha256_bytes(raw_img)
    fname = f"upload_{uuid.uuid4().hex[:10]}.jpg"
    fpath = state.uploads_dir / fname
    fpath.write_bytes(raw_img)
    t_disk1 = time.monotonic()
    client_quality = body.get("client_quality") if isinstance(body.get("client_quality"), dict) else None
    server_pixel_qa = measure_photo_pixel_quality(fpath)
    incoming_fp = compute_photo_fingerprint(raw_img, sha, pixel_qa=server_pixel_qa or client_quality)
    if record_spans:
        photo_spans["pre_lock_ms"] = round((t_dec0 - t_photo_req0) * 1000.0, 2)
        photo_spans["b64_decode_ms"] = round((t_dec1 - t_dec0) * 1000.0, 2)
        photo_spans["strip_exif_ms"] = round((t_exif1 - t_dec1) * 1000.0, 2)
        photo_spans["sha_and_write_ms"] = round((t_disk1 - t_exif1) * 1000.0, 2)
        photo_spans["uploaded_bytes"] = len(raw_img)

    def _build_dedup_response(sess_obj: VisitSession, matched_rec: Any, dedup_info: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        # Matej M-0885 #4: return stored final nudge whole (all contract fields preserved)
        stored_nudge = copy.deepcopy(matched_rec.preliminary_nudge) if isinstance(matched_rec.preliminary_nudge, dict) else {}
        if stored_nudge:
            stored_nudge["cache_hit"] = True
            stored_nudge["dedup_hit"] = True
            stored_nudge["latency_sec"] = 0.0
        dup_conf = (
            {
                "confidence": stored_nudge["confidence"],
                "confidence_basis": list(stored_nudge.get("confidence_basis") or []),
                "needs_planner_confirm": bool(stored_nudge.get("needs_planner_confirm", True)),
            }
            if "confidence" in stored_nudge
            else score_photo_verdict(stored_nudge, client_quality=matched_rec.client_quality)
        )
        out_d: Dict[str, Any] = {
            "session_id": session_id,
            "duplicate_ignored": True,
            "revision": sess_obj.revision,
            "photo_id": matched_rec.photo_id,
            "file": matched_rec.file,
            "url": f"/photos/{matched_rec.file}",
            "receipt": matched_rec.receipt_text or "Already saved",
            "nudge": stored_nudge if stored_nudge else matched_rec.preliminary_nudge,
            "confidence": dup_conf["confidence"],
            "confidence_basis": dup_conf["confidence_basis"],
            "needs_planner_confirm": dup_conf["needs_planner_confirm"],
            "photos": sess_obj.active_photo_files(),
            "visit_meta": sess_obj.snapshot_meta(include_access_token=emit_token),
            "transcript": sess_obj.transcript,
            "result": sess_obj.result,
        }
        if dedup_info is not None:
            out_d["dedup_match"] = dedup_info
        return out_d

    # Astra M-0888 #3: Single-flight coalescing for concurrent identical uploads in the same visit.
    # Wait OUTSIDE state.store._lock if another thread is currently evaluating identical (visit, sha, job, label).
    own_inflight_key: Optional[Tuple[str, str, str, str]] = None
    own_inflight_ev: Optional[threading.Event] = None
    waited_for_inflight = False

    while True:
        wait_ev: Optional[threading.Event] = None
        with state.store._lock:
            sess = state.store.get(session_id)
            if sess is None:
                try:
                    fpath.unlink(missing_ok=True)
                except Exception:
                    pass
                return 404, {"error": f"Session '{session_id}' no longer exists"}
            if body.get("transcript"):
                sess.transcript = body["transcript"]
                sess.sync_transcript_revision()
            if isinstance(body.get("client_context_md"), str):
                sess.set_client_context_md(body["client_context_md"], bump_revision=False)

            req_job_summary = extract_job_context_for_vision(sess.client_context_md, sess.building_context)
            req_job_key = req_job_summary["cache_key"] if req_job_summary is not None else "blind"

            dup = sess.find_record_by_upload_id(str(upload_id)) if upload_id else None
            if dup is not None and dup.job_cache_key == req_job_key:
                try:
                    fpath.unlink(missing_ok=True)
                except Exception:
                    pass
                return 200, _build_dedup_response(sess, dup)

            # In-visit exact SHA-256 + strict automatic-stream perceptual dedup (Matej M-0885 + Astra M-0888)
            if dup is None and allow_dedup and not supersedes_photo_id:
                d_match = match_visit_duplicate(
                    incoming_fp,
                    sess.active_records(),
                    req_job_key=req_job_key,
                    object_label=object_label,
                    capture_source=capture_source,
                    supersedes_photo_id=None,
                    allow_dedup=True,
                )
                if d_match is not None:
                    matched_rec = sess.photo_records.get(d_match.matched_photo_id)
                    if matched_rec is not None:
                        try:
                            fpath.unlink(missing_ok=True)
                        except Exception:
                            pass
                        sess.record_dedup_hit(matched_rec.photo_id, d_match.reason)
                        return 200, _build_dedup_response(sess, matched_rec, d_match.to_dict())

                # Check if an identical upload is currently in-flight for this visit/job/label
                sf_key = (session_id, sha, req_job_key, object_label)
                existing_ev = state.store.inflight_uploads.get(sf_key)
                if existing_ev is not None and not waited_for_inflight:
                    wait_ev = existing_ev
                elif existing_ev is None:
                    own_inflight_key = sf_key
                    own_inflight_ev = threading.Event()
                    state.store.inflight_uploads[sf_key] = own_inflight_ev

            if wait_ev is None:
                if dup is not None:
                    # Blocker 7: same upload_id retried after job notes changed -> re-check this photo in place
                    # without creating a duplicate active photo record.
                    existing_path = state.uploads_dir / dup.file
                    if dup.sha256 == sha and existing_path.exists():
                        try:
                            fpath.unlink(missing_ok=True)
                        except Exception:
                            pass
                        fname = dup.file
                        fpath = existing_path
                    else:
                        dup.file = fname
                        dup.sha256 = sha
                    sess._purge_superseded_photo_artifacts(dup)
                    dup.status = "active"
                    dup.job_cache_key = req_job_key
                    dup.triage_status = "not_checked"
                    dup.client_quality = body.get("client_quality")
                    dup.fingerprint = incoming_fp.to_dict()
                    dup.revision_added = sess.next_revision()
                    rec = dup
                else:
                    rec = sess.add_photo(
                        fname,
                        sha,
                        supersedes_photo_id=supersedes_photo_id,
                        triage_status="not_checked",
                        client_quality=body.get("client_quality"),
                        object_label=object_label,
                        upload_id=str(upload_id) if upload_id else None,
                        job_cache_key=req_job_key,
                    )
                    rec.fingerprint = incoming_fp.to_dict()
                start_rev = sess.revision
                firm_id_snap = sess.firm_id
                raw_md_snap = str(((sess.building_context or {}).get("crm_prior") or {}).get("raw_client_context_md") or "").strip()
                job_ctx_md_snap = sess.client_context_md
                building_ctx_snap = copy.deepcopy(sess.building_context)
                break

        # Wait outside lock for concurrent leader to finish Vision check, then recheck active status/job
        waited_for_inflight = True
        wait_ev.wait(timeout=25.0)
        with state.store._lock:
            sess_after = state.store.get(session_id)
            if sess_after is not None and allow_dedup and not supersedes_photo_id:
                req_job_after = extract_job_context_for_vision(sess_after.client_context_md, sess_after.building_context)
                req_job_key_after = req_job_after["cache_key"] if req_job_after is not None else "blind"
                d_after = match_visit_duplicate(
                    incoming_fp,
                    sess_after.active_records(),
                    req_job_key=req_job_key_after,
                    object_label=object_label,
                    capture_source=capture_source,
                    supersedes_photo_id=None,
                    allow_dedup=True,
                )
                if d_after is not None:
                    matched_after = sess_after.photo_records.get(d_after.matched_photo_id)
                    if matched_after is not None:
                        try:
                            fpath.unlink(missing_ok=True)
                        except Exception:
                            pass
                        d_after.reason = "inflight_coalesced"
                        sess_after.record_dedup_hit(matched_after.photo_id, "inflight_coalesced")
                        return 200, _build_dedup_response(sess_after, matched_after, d_after.to_dict())
        # Leader did not produce a reusable active 'ok' (e.g., retake/error): loop once to run normally.

    try:
        # Warm semantic scope cache OUTSIDE state.store._lock in parallel with fast_nudge (M-0657 #3):
        # prevents an up-to-8s LLM call from ever executing while holding the global store lock!
        _scope_warm_thread: Optional[threading.Thread] = None
        if raw_md_snap and has_gemini_auth():
            _block_cat_snap = [
                (str(b.get("name") or ""), [str(sg.get("name") or "") for sg in (b.get("segments") or [])])
                for b in (state.schema.blocks or [])
            ]

            def _warm_scope_cache() -> None:
                try:
                    from .building_context import classify_checklist_blocks_semantic

                    classify_checklist_blocks_semantic(_block_cat_snap, raw_md_snap)
                except Exception:
                    pass

            _scope_warm_thread = threading.Thread(target=_warm_scope_cache, daemon=True)
            _scope_warm_thread.start()

        # Run per-photo check OUTSIDE the store lock (blind to speech/transcript per Council #21 / S2VA;
        # reads ONLY the visit's planned job scope from client_context_md / building_context in the same call).
        # Cache key partitions by canonical job scope so identical photos under different jobs never collide.
        job_summary = extract_job_context_for_vision(job_ctx_md_snap, building_ctx_snap)
        cache_ver = f"v2_job_{job_summary['cache_key']}" if job_summary is not None else "v2_blind"
        cached_triage = state.store.get_cached_triage(
            sha, tier="fast", firm_id=firm_id_snap, extractor_version=cache_ver
        )

        if cached_triage is not None:
            cached_triage["file"] = fname
            cached_triage["object_label"] = rec.object_label
            new_pt = PhotoTriage(**{k: v for k, v in cached_triage.items() if k in PhotoTriage.__dataclass_fields__})
            cached_raw_nudge = cached_triage.get("cached_raw_nudge")
            cached_final_nudge = cached_triage.get("cached_nudge")
            if isinstance(cached_raw_nudge, dict):
                nudge = copy.deepcopy(cached_raw_nudge)
                conf_info = _finalize_upload_nudge_confidence(
                    nudge,
                    new_pt.primary_slot_part_id,
                    client_quality=client_quality,
                    pixel_qa=server_pixel_qa,
                )
                nudge.update(conf_info)
                nudge["latency_sec"] = 0.0
                nudge["cache_hit"] = True
                new_pt.confidence = conf_info["confidence"]
            elif isinstance(cached_final_nudge, dict):
                nudge = copy.deepcopy(cached_final_nudge)
                nudge["latency_sec"] = 0.0
                nudge["cache_hit"] = True
                if isinstance(nudge.get("confidence"), (int, float)) and isinstance(nudge.get("confidence_basis"), list):
                    new_pt.confidence = float(nudge["confidence"])
                else:
                    conf_info = _finalize_upload_nudge_confidence(
                        nudge,
                        new_pt.primary_slot_part_id,
                        client_quality=client_quality,
                        pixel_qa=server_pixel_qa,
                    )
                    nudge.update(conf_info)
                    new_pt.confidence = conf_info["confidence"]
            else:
                if new_pt.category == "other":
                    c_status = "retake" if new_pt.quality == "retake_required" else "cannot_tell"
                    c_receipt = new_pt.one_line_reason or "Not checked / can't tell: photo does not show a site target (cached)"
                elif new_pt.quality == "retake_required":
                    c_status = "retake"
                    c_receipt = new_pt.one_line_reason or f"Retake needed (cached): {new_pt.category.replace('_', ' ')}"
                elif new_pt.quality == "minor_issue":
                    c_status = "specialist_review"
                    c_receipt = new_pt.one_line_reason or f"Specialist review (cached): {new_pt.category.replace('_', ' ')}"
                elif new_pt.quality == "not_checked":
                    c_status = "not_checked"
                    c_receipt = new_pt.one_line_reason or "Saved (not checked yet)"
                else:
                    c_status = "ok"
                    c_receipt = new_pt.one_line_reason or f"Checked (cached): shows {new_pt.category.replace('_', ' ')}"
                vf_cached = new_pt.visual_facts or {}
                c_job_note = None if c_status == "ok" else vf_cached.get("job_check_note")
                c_hint = new_pt.retake_instruction or new_pt.one_line_reason or "Photo verified."
                if c_status == "ok" and "for this job the planner still needs:" in c_hint.lower():
                    c_hint = "Photo verified."
                elif c_job_note and c_status in ("specialist_review", "retake", "cannot_tell"):
                    if "for this job the planner still needs:" not in c_hint.lower():
                        c_hint = f"For this job the planner still needs: {c_job_note}."
                nudge = {
                    "status": c_status,
                    "category": new_pt.category,
                    "capture_medium": new_pt.capture_medium,
                    "component_scope": new_pt.component_scope,
                    "detail_visibility": vf_cached.get("detail_visibility", "visible" if new_pt.quality == "good" else "cannot_tell"),
                    "receipt_label": new_pt.category.replace("_", " "),
                    "receipt_text": c_receipt,
                    "job_check_note": c_job_note,
                    "silent_hint": c_hint,
                    "replacement_likely": (new_pt.cabinet_inspection or {}).get("replacement_likely_for_pv_or_heat_pump", "cannot_tell"),
                    "nameplate_document_type": vf_cached.get("nameplate_document_type"),
                    "manufacture_year": vf_cached.get("manufacture_year"),
                    "manufacturer": vf_cached.get("manufacturer"),
                    "heater_model": vf_cached.get("model"),
                    "serial_number": vf_cached.get("serial_number"),
                    "heater_fuel": vf_cached.get("heater_fuel"),
                    "bounding_boxes": list(new_pt.bounding_boxes or []),
                    "hazards": list(new_pt.hazards or []),
                    "quality_issues": list(new_pt.quality_issues or []),
                    "used_transcript_context": False,
                    "blind_perception": True,
                    "visit_context_used": bool(job_summary is not None),
                    "visit_scope": (
                        {"requested": list(job_summary["requested"]), "excluded": list(job_summary["excluded"])}
                        if job_summary is not None
                        else None
                    ),
                    "latency_sec": 0.0,
                    "cache_hit": True,
                }
                conf_info = score_photo_verdict(
                    nudge,
                    client_quality=client_quality,
                    pixel_qa=server_pixel_qa,
                    slot_part_id=new_pt.primary_slot_part_id,
                )
                nudge.update(conf_info)
                new_pt.confidence = conf_info["confidence"]
            new_pt.visual_facts = dict(new_pt.visual_facts or {})
            if (
                derive_outdoor_unit_present is not None
                and new_pt.category in ("outdoor_hp_location", "outdoor_unit_spot")
                and new_pt.visual_facts.get("outdoor_unit_present") is None
            ):
                new_pt.visual_facts["outdoor_unit_present"] = derive_outdoor_unit_present(new_pt.to_dict(), nudge)
            t_stat = "checked" if (new_pt.quality != "not_checked" or "off_topic_cannot_tell" in (new_pt.quality_issues or [])) else "not_checked"
        elif has_gemini_auth():
            t_fn0 = time.monotonic()
            fn_kwargs: Dict[str, Any] = {
                "pixel_qa": server_pixel_qa,
                "resized_jpeg_bytes": pre_resized_jpeg,
            }
            if job_summary is not None:
                fn_kwargs["job_context"] = job_summary
            try:
                nudge = dict(fast_nudge_photo_gemini(fpath, transcript_context=None, **fn_kwargs))
            except TypeError:
                if job_summary is not None:
                    try:
                        nudge = dict(fast_nudge_photo_gemini(fpath, transcript_context=None, job_context=job_summary))
                    except TypeError:
                        nudge = dict(fast_nudge_photo_gemini(fpath, transcript_context=None))
                else:
                    nudge = dict(fast_nudge_photo_gemini(fpath, transcript_context=None))
            t_fn1 = time.monotonic()
            raw_nudge_snapshot = copy.deepcopy(nudge)
            new_pt = fast_nudge_to_photo_triage(fname, nudge, state.schema)
            t_slot1 = time.monotonic()
            new_pt.object_label = rec.object_label
            new_pt.visual_facts = dict(new_pt.visual_facts or {})
            if (
                derive_outdoor_unit_present is not None
                and new_pt.category in ("outdoor_hp_location", "outdoor_unit_spot")
                and new_pt.visual_facts.get("outdoor_unit_present") is None
            ):
                new_pt.visual_facts["outdoor_unit_present"] = derive_outdoor_unit_present(new_pt.to_dict(), nudge)
            conf_info = _finalize_upload_nudge_confidence(
                nudge,
                new_pt.primary_slot_part_id,
                client_quality=client_quality,
                pixel_qa=server_pixel_qa,
            )
            nudge.update(conf_info)
            nudge["cache_hit"] = False
            new_pt.confidence = conf_info["confidence"]
            t_stat = "checked" if (new_pt.quality != "not_checked" or "off_topic_cannot_tell" in (new_pt.quality_issues or [])) else "not_checked"
            if t_stat == "checked":
                cache_payload = new_pt.to_dict()
                cache_payload["object_label"] = "primary"  # Cache pixel observation only, never per-visit asset binding!
                cache_payload["confidence"] = conf_info["confidence"]
                cache_payload["confidence_basis"] = conf_info["confidence_basis"]
                cache_payload["needs_planner_confirm"] = conf_info["needs_planner_confirm"]
                cache_payload["cached_raw_nudge"] = raw_nudge_snapshot
                cache_payload["cached_nudge"] = copy.deepcopy(nudge)
                state.store.put_cached_triage(
                    sha, cache_payload, tier="fast", firm_id=firm_id_snap, extractor_version=cache_ver
                )
            t_rescore1 = time.monotonic()
            if record_spans:
                photo_spans["register_and_pre_qa_ms"] = round((t_fn0 - t_disk1) * 1000.0, 2)
                photo_spans["fast_nudge_call_ms"] = round((t_fn1 - t_fn0) * 1000.0, 2)
                photo_spans["slot_routing_ms"] = round((t_slot1 - t_fn1) * 1000.0, 2)
                photo_spans["rescore_and_cache_put_ms"] = round((t_rescore1 - t_slot1) * 1000.0, 2)
                if isinstance(nudge.get("timing_spans"), dict):
                    photo_spans["fast_nudge"] = dict(nudge["timing_spans"])
        else:
            nudge = {
                "status": "not_checked",
                "category": "other",
                "capture_medium": "cannot_tell",
                "detail_visibility": "cannot_tell",
                "receipt_label": "other",
                "receipt_text": "Saved (not checked: offline server)",
                "silent_hint": "Photo saved as not checked (connect Vertex AI / Gemini key for live photo check).",
                "replacement_likely": "cannot_tell",
                "bounding_boxes": [],
                "hazards": [],
                "quality_issues": [],
                "used_transcript_context": False,
                "blind_perception": True,
                "latency_sec": 0.01,
                "auth_mode": "offline_catalog",
            }
            new_pt = fast_nudge_to_photo_triage(fname, nudge, state.schema)
            new_pt.object_label = rec.object_label
            conf_info = score_photo_verdict(
                nudge,
                client_quality=client_quality,
                pixel_qa=server_pixel_qa,
                slot_part_id=new_pt.primary_slot_part_id,
            )
            nudge.update(conf_info)
            new_pt.confidence = conf_info["confidence"]
            t_stat = "not_checked"

        receipt_text = str(nudge.get("receipt_text") or f"Checked: shows {new_pt.category.replace('_', ' ')}")
        extra_tr_flags: List[Dict[str, Any]] = []

        if state._pre_commit_hook is not None:
            state._pre_commit_hook(session_id, start_rev, "upload_photo")

        triage_dict = new_pt.to_dict()
        triage_dict["confidence"] = nudge["confidence"]
        triage_dict["confidence_basis"] = list(nudge["confidence_basis"])
        triage_dict["needs_planner_confirm"] = bool(nudge["needs_planner_confirm"])

        if _scope_warm_thread is not None:
            _scope_warm_thread.join(timeout=3.0)

        # Atomic commit under store lock (Sol #4 + Opus #3 fix):
        # - If photo was superseded while in flight -> discard cleanly!
        # - If photo is still active (even if another concurrent photo bumped revision!) -> commit triage & rebuild
        #   aggregate deterministically from ALL currently active photos so ZERO hazards are ever lost!
        t_commit0 = time.monotonic()
        with state.store._lock:
            ok_photo, photo_reason = sess.commit_async_photo_result(
                rec.photo_id,
                expected_revision=start_rev,
                triage=triage_dict,
                preliminary_nudge=nudge,
                receipt_text=receipt_text,
                triage_status=t_stat,
            )
            t_reb0 = time.monotonic()
            if ok_photo:
                # Astra M-0368 #2 fix: if listener transcript state is already cached, refresh photo discrepancies
                # deterministically (<2ms, 0 LLM calls) so superseded-photo conflicts clear immediately on retake!
                segs_now = sess.transcript.get("segments") or []
                if segs_now and analyze_listener_visit is not None:
                    tr_sha_now = compute_transcript_sha256(segs_now)
                    cached_lst = (
                        state.store.get_cached_listener_extract(f"listener:llm:{LIVE_LISTENER_MODEL}:{tr_sha_now}")
                        or state.store.get_cached_listener_extract(f"listener:offline:{tr_sha_now}")
                    )
                    if cached_lst is not None:
                        try:
                            refreshed = analyze_listener_visit(
                                segs_now,
                                [r.to_dict() for r in sess.active_records()],
                                llm=None,
                                preextracted_transcript_state=cached_lst,
                                start_offset=len(segs_now),
                            )
                            sess.apply_listener_proposals(
                                {"active_discrepancies": refreshed.get("active_discrepancies") or []},
                                expected_revision=sess.revision,
                            )
                        except Exception:
                            pass
                fresh_res = _rebuild_visit_result_in_lock(
                    state, sess, check_stage=check_stage, extra_tr_flags=extra_tr_flags
                )
                fresh_res["meta"]["auth_mode"] = nudge.get("auth_mode", "offline_catalog")
                ok_res, res_reason = sess.commit_visit_result(sess.revision, fresh_res)
                committed = ok_res
                if committed:
                    state.notify_revision_in_lock()
                    state.log_clickhouse_async(session_id, sess.result or fresh_res)
            else:
                committed = False
                res_reason = photo_reason
            t_commit1 = time.monotonic()

            out = {
                "session_id": session_id,
                "revision": sess.revision,
                "committed": committed,
                "stale_discarded": not committed,
                "commit_reason": res_reason,
                "photo_id": rec.photo_id,
                "supersedes_photo_id": rec.supersedes_photo_id,
                "object_label": rec.object_label,
                "file": fname,
                "url": f"/photos/{fname}",
                "mode": mode,
                "receipt": receipt_text,
                "nudge": nudge,
                "confidence": nudge["confidence"],
                "confidence_basis": nudge["confidence_basis"],
                "needs_planner_confirm": nudge["needs_planner_confirm"],
                "photos": sess.active_photo_files(),
                "visit_meta": sess.snapshot_meta(include_access_token=emit_token),
                "transcript": sess.transcript,
                "result": sess.result,
            }
            if record_spans:
                photo_spans["commit_and_flags_ms"] = round((t_commit1 - t_commit0) * 1000.0, 2)
                photo_spans["rebuild_flags_ms"] = round((t_commit1 - t_reb0) * 1000.0, 2)
                photo_spans["total_server_ms"] = round((t_commit1 - t_photo_req0) * 1000.0, 2)
                out["timing_spans"] = photo_spans
        return 200, out
    finally:
        if own_inflight_key is not None and own_inflight_ev is not None:
            with state.store._lock:
                if state.store.inflight_uploads.get(own_inflight_key) is own_inflight_ev:
                    state.store.inflight_uploads.pop(own_inflight_key, None)
            own_inflight_ev.set()


def make_handler(state: AppState):
    class Handler(BaseHTTPRequestHandler):
        def setup(self) -> None:
            super().setup()
            try:
                self.request.settimeout(30.0)
            except Exception:
                pass

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, obj: Any, status: int = 200) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            if length > MAX_JSON_BYTES:
                raise ValueError("PAYLOAD_TOO_LARGE")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            obj = json.loads(raw.decode("utf-8"))
            self._post_body = obj
            return obj

        def _persist_touched_visit(self) -> None:
            """After a POST (response already sent), save the visit it named. No-op unless persistence is on."""
            if state.store.persist_dir is None:
                return
            body = getattr(self, "_post_body", None)
            if not isinstance(body, dict):
                return
            sid = str(body.get("session_id") or body.get("visit_id") or "").strip()
            for cand in ([sid] if sid else ["live_hud", "live"]):
                try:
                    state.store.persist_visit(cand)
                except Exception:
                    pass

        def _extract_token(
            self,
            parsed_qs: Dict[str, List[str]],
            body: Optional[Dict[str, Any]] = None,
            *,
            allow_query: bool = False,
        ) -> str:
            auth_hdr = str(self.headers.get("Authorization") or "").strip()
            bearer = auth_hdr[7:].strip() if auth_hdr.lower().startswith("bearer ") else ""
            q_tok = (parsed_qs.get("token") or [""])[0] if allow_query else ""
            return str(
                self.headers.get("X-Visit-Token")
                or self.headers.get("X-Admin-Token")
                or bearer
                or q_tok
                or ""
            ).strip()

        def _is_admin_token(self, tok: str) -> bool:
            admin_tok = str(os.environ.get("REONIC_ADMIN_TOKEN") or "").strip()
            return bool(admin_tok and tok and hmac.compare_digest(tok, admin_tok))

        def _check_admin_token(self, parsed_qs: Dict[str, List[str]], body: Optional[Dict[str, Any]] = None) -> bool:
            if not _require_token_enabled():
                return True
            return self._is_admin_token(self._extract_token(parsed_qs, body, allow_query=False))

        def _check_session_token(
            self,
            sess: Optional[VisitSession],
            parsed_qs: Dict[str, List[str]],
            body: Optional[Dict[str, Any]] = None,
            *,
            allow_query: bool = False,
        ) -> bool:
            """Visit-scoped token gate (DENY BY DEFAULT per C9 / M-0415 / M-0435 / M-0463)."""
            if not _require_token_enabled():
                return True
            tok = self._extract_token(parsed_qs, body, allow_query=allow_query)
            if self._is_admin_token(tok):
                return True
            if sess is None:
                return False
            return bool(tok and sess.access_token and hmac.compare_digest(tok, sess.access_token))

        def _send_visit_token_required(self) -> None:
            self._send_json(
                {"error": "Invalid or missing visit access token", "code": "visit_token_required"},
                403,
            )

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path

            if path == "/" or path == "/index.html":
                html = (WEB_DIR / "index.html").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return

            if path in ("/reonic-ui", "/reonic-ui.html"):
                target = (WEB_DIR / "reonic_ui.html").resolve()
                if not target.is_relative_to(WEB_DIR.resolve()) or not target.is_file():
                    self.send_error(HTTPStatus.NOT_FOUND, "Not found")
                    return
                html = target.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return

            if path in ("/overlay.js", "/image_resize.js", "/wav_recorder.js", "/client_qa.js"):
                target = (WEB_DIR / path.lstrip("/")).resolve()
                if not target.is_relative_to(WEB_DIR.resolve()) or not target.is_file():
                    self.send_error(HTTPStatus.NOT_FOUND, "Not found")
                    return
                raw = target.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return

            if path == "/qr":
                pub = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
                page = (
                    "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
                    "<meta name='viewport' content='width=device-width,initial-scale=1'>"
                    "<title>Live Phone Tryout QR</title>"
                    "<style>body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;background:#f8f9fb;color:#0f172a;margin:0;padding:28px;}"
                    ".wrap{max-width:780px;margin:0 auto;display:grid;gap:18px;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));}"
                    ".card{background:#fff;border:1px solid #e2e8f0;border-radius:14px;padding:22px;text-align:center;box-shadow:0 2px 8px rgba(15,23,42,.05);}"
                    ".qr{width:210px;height:210px;border-radius:10px;border:1px solid #e2e8f0;margin:12px auto;display:block;}"
                    ".url{font-family:ui-monospace,monospace;font-size:12px;background:#f1f5f9;padding:8px 10px;border-radius:8px;word-break:break-all;margin:10px 0;}"
                    ".btn{display:inline-block;background:#2563eb;color:#fff;text-decoration:none;padding:10px 18px;border-radius:8px;font-weight:600;}"
                    "</style></head><body><div style='max-width:780px;margin:0 auto 18px;text-align:center;'>"
                    "<h1 style='margin:0 0 6px;'>30-Second Live Phone Tryout</h1>"
                    "<p style='margin:0;color:#475569;'>Scan on any phone (no login, mic OFF by default). Your photo syncs live to the Planner screen.</p></div>"
                    "<div class='wrap'>"
                    "<div class='card'><h2>1. Field Phone (Reonic-Style UI)</h2>"
                    "<img id='qrPhone' class='qr' alt='Phone Tryout QR' onerror=\"this.style.display='none'\" />"
                    "<div id='urlPhone' class='url'></div><a id='lnkPhone' class='btn'>Open Field Phone</a></div>"
                    "<div class='card'><h2>2. Planner 2nd Screen</h2>"
                    "<img id='qrPlanner' class='qr' alt='Planner QR' onerror=\"this.style.display='none'\" />"
                    "<div id='urlPlanner' class='url'></div><a id='lnkPlanner' class='btn' style='background:#0f172a;'>Open Planner Screen</a></div>"
                    "</div>"
                    f"<script>const base={json.dumps(pub)}||window.location.origin;"
                    "const uP=base+'/reonic-ui?view=phone&new=1';const uPl=base+'/reonic-ui?view=planner';"
                    "document.getElementById('urlPhone').textContent=uP;document.getElementById('lnkPhone').href=uP;"
                    "document.getElementById('urlPlanner').textContent=uPl;document.getElementById('lnkPlanner').href=uPl;"
                    "document.getElementById('qrPhone').src='https://api.qrserver.com/v1/create-qr-code/?size=220x220&data='+encodeURIComponent(uP);"
                    "document.getElementById('qrPlanner').src='https://api.qrserver.com/v1/create-qr-code/?size=220x220&data='+encodeURIComponent(uPl);"
                    "</script></body></html>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                self.wfile.write(page)
                return

            if path.startswith("/handoff/"):
                sid = urllib.parse.unquote(path[len("/handoff/"):]).strip("/") or "live_hud"
                qs = urllib.parse.parse_qs(parsed.query)
                with state.store._lock:
                    sess = state.store.get(sid)
                    if not self._check_session_token(sess, qs, allow_query=True):
                        self.send_error(HTTPStatus.FORBIDDEN, "Invalid or missing visit access token")
                        return
                    if not sess or sess.result is None:
                        self.send_error(HTTPStatus.NOT_FOUND, "Session not found")
                        return
                    page = _render_handoff_html(state, sid, sess)
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                self.wfile.write(page)
                return

            if path.startswith("/retake/"):
                sid = urllib.parse.unquote(path[len("/retake/"):]).strip("/") or "live_hud"
                safe_sid = "".join(ch for ch in sid if ch.isalnum() or ch in ("_", "-")) or "live_hud"
                qs = urllib.parse.parse_qs(parsed.query)
                sup_raw = (qs.get("supersedes") or [""])[0]
                safe_sup = "".join(ch for ch in sup_raw if ch.isalnum() or ch in ("_", "-", ".")) or None
                page = (
                    f"<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
                    f"<title>Site Visit Retake Upload</title></head><body style='font-family:sans-serif;background:#0b1120;color:#e6edf7;padding:24px;'>"
                    f"<h2>Upload Missing Site Photo (Visit: {safe_sid})</h2>"
                    f"<p>Snap or select the requested photo below; it attaches directly to the planner checklist.</p>"
                    f"<input id='f' type='file' accept='image/*' capture='environment' /><div id='st' style='margin-top:12px;'></div>"
                    f"<script>document.getElementById('f').onchange=e=>{{const fl=e.target.files[0];if(!fl)return;const rd=new FileReader();"
                    f"rd.onload=async()=>{{const st=document.getElementById('st');st.textContent='Uploading & checking...';"
                    f"const upId='retake_'+Date.now()+'_'+Math.random().toString(16).slice(2,8);"
                    f"const resp=await fetch('/api/upload-photo',{{method:'POST',headers:{{'Content-Type':'application/json'}},"
                    f"body:JSON.stringify({{session_id:{json.dumps(safe_sid)},upload_id:upId,supersedes_photo_id:{json.dumps(safe_sup)},data_url:rd.result}})}});"
                    f"if(!resp.ok){{st.textContent='Upload failed (HTTP '+resp.status+'). Retry.';return;}}"
                    f"const r=await resp.json();st.textContent='Uploaded '+r.file+' (revision '+r.revision+'). '+String(r.receipt||'');}};"
                    f"rd.readAsDataURL(fl);}};</script></body></html>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                self.wfile.write(page)
                return

            if path.startswith("/photos/"):
                fname = Path(urllib.parse.unquote(path[len("/photos/"):])).name
                qs = urllib.parse.parse_qs(parsed.query)
                if _require_token_enabled():
                    tok = self._extract_token(qs, allow_query=True)
                    authorized = self._is_admin_token(tok)
                    if not authorized and tok:
                        with state.store._lock:
                            authorized = any(
                                bool(s.access_token)
                                and hmac.compare_digest(tok, s.access_token)
                                and (
                                    any(pr.file == fname for pr in s.photo_records.values())
                                    or fname in s.active_photo_files()
                                )
                                for s in state.store.sessions.values()
                            )
                    if not authorized:
                        self.send_error(HTTPStatus.FORBIDDEN, "Invalid or missing visit access token")
                        return
                target = state.images_dir / fname
                if not target.exists():
                    target = state.uploads_dir / fname
                if not target.exists() or target.parent.resolve() not in (state.images_dir.resolve(), state.uploads_dir.resolve()):
                    self.send_error(HTTPStatus.NOT_FOUND, "Photo not found")
                    return
                raw = target.read_bytes()
                ctype = mimetypes.guess_type(target.name)[0] or "image/jpeg"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return

            if path == "/api/schema":
                self._send_json(
                    {
                        "type": state.schema.type,
                        "blocks": state.schema.blocks,
                        "fillable_count": len(state.schema.fillable_items),
                        "image_slot_count": len(state.schema.image_slots_in_order),
                        "signature_count": len(state.schema.signature_items),
                        "has_gemini_key": has_gemini_auth(),
                        "require_token": _require_token_enabled(),
                        "token_contract": "client_or_server_bound_v1",
                    }
                )
                return

            if path == "/api/version":
                ver = _get_build_version()
                self._send_json(
                    {
                        "ok": True,
                        "commit": ver["commit"],
                        "branch": ver["branch"],
                        "require_token": _require_token_enabled(),
                        "token_contract": "client_or_server_bound_v1",
                        "stt_token_gated": _require_token_enabled(),
                        "has_gemini_key": has_gemini_auth(),
                    }
                )
                return

            if path == "/api/live-evals":
                reonic_dir = Path(__file__).resolve().parent
                files = {
                    "v3_holdout_5_8_baseline": reonic_dir / "bench_v3_baseline_gemini_5_8.json",
                    "v3_holdout_5_8_pipeline": reonic_dir / "bench_v3_pipeline_gemini_5_8.json",
                    "v31_holdout_5_8_pipeline": reonic_dir / "bench_v31_pipeline_gemini_5_8.json",
                    "v1_cabinet_tuned": reonic_dir / "bench_v1_cabinet_blind_gemini_v3.json",
                    "v3_fast_nudge_latency": reonic_dir / "bench_v3_fast_nudge_latency.json",
                    "v5_live_e2e_pass_test": reonic_dir / "bench_v5_live_e2e_pass_test.json",
                    "v5_offdomain_hydrogen_vs_carbon": reonic_dir / "bench_v5_offdomain_hydrogen_vs_carbon.json",
                    "v5_tavily_10_heaters": reonic_dir / "bench_v5_tavily_10_heaters.json",
                    "v5_gradium_live_proof": reonic_dir / "bench_v5_gradium_live_proof.json",
                }
                payload = {}
                for k, fp in files.items():
                    if fp.exists():
                        payload[k] = json.loads(fp.read_text(encoding="utf-8"))
                self._send_json({"live_evals": payload})
                return

            if path == "/api/partners":
                self._send_json({"partners": partner_status_summary()})
                return

            if path == "/api/analytics":
                qs = urllib.parse.parse_qs(parsed.query)
                if not self._check_admin_token(qs):
                    self._send_json({"error": "Invalid or missing admin token"}, 403)
                    return
                with state.store._lock:
                    local_map = {sid: {"result": s.result} for sid, s in state.store.sessions.items() if s.result}
                self._send_json({"analytics": clickhouse_top_missing_flags(local_map)})
                return

            if path == "/api/corrections":
                qs = urllib.parse.parse_qs(parsed.query)
                if not self._check_admin_token(qs):
                    self._send_json({"error": "Invalid or missing admin token"}, 403)
                    return
                with state.store._lock:
                    local_copy = list(state.store.correction_log)
                res = clickhouse_list_corrections(local_copy)
                self._send_json(res)
                return

            if path == "/api/firm-sheet":
                qs = urllib.parse.parse_qs(parsed.query)
                if not self._check_admin_token(qs):
                    self._send_json({"error": "Invalid or missing admin token"}, 403)
                    return
                self._send_json(state.store.get_firm_sheet_snapshot())
                return

            if path == "/api/session":
                qs = urllib.parse.parse_qs(parsed.query)
                sid = (qs.get("id") or qs.get("session_id") or ["live_hud"])[0]
                wait_for_rev: Optional[int] = None
                raw_wrev = (qs.get("wait_for_rev") or qs.get("wait_for_revision") or [None])[0]
                if raw_wrev is not None:
                    try:
                        wait_for_rev = int(raw_wrev)
                    except (TypeError, ValueError):
                        wait_for_rev = None
                wait_timeout = 10.0
                raw_wt = (qs.get("wait_timeout") or [None])[0]
                if raw_wt is not None:
                    try:
                        wait_timeout = max(0.0, min(25.0, float(raw_wt)))
                    except (TypeError, ValueError):
                        wait_timeout = 10.0
                err_code = 0
                err_payload: Optional[Dict[str, Any]] = None
                session_payload: Optional[Dict[str, Any]] = None
                with state.store._lock:
                    sess = state.store.get(sid)
                    if not self._check_session_token(sess, qs, allow_query=False):
                        err_code = 403
                    elif not sess:
                        err_code = 404
                        err_payload = {"error": f"Session '{sid}' not found"}
                    else:
                        if wait_for_rev is not None and sess.revision < wait_for_rev and wait_timeout > 0.0:
                            started_bg_pending = bool(
                                ((sess.result or {}).get("meta") or {}).get("background_delta_pending")
                                or state.is_background_delta_active(sid)
                            )
                            deadline = time.monotonic() + wait_timeout
                            while sess.revision < wait_for_rev:
                                cur_sess = state.store.get(sid)
                                if cur_sess is not sess:
                                    break
                                if started_bg_pending and not state.is_background_delta_active(sid):
                                    break
                                rem = deadline - time.monotonic()
                                if rem <= 0.0:
                                    break
                                state._revision_cond.wait(timeout=rem)
                        session_payload = {
                            "session_id": sid,
                            "revision": sess.revision,
                            "visit_meta": sess.snapshot_meta(include_access_token=False),
                            "transcript": copy.deepcopy(sess.transcript),
                            "photos": sess.active_photo_files(),
                            "result": copy.deepcopy(sess.result),
                        }
                if err_code == 403:
                    self._send_visit_token_required()
                elif err_payload is not None:
                    self._send_json(err_payload, err_code)
                else:
                    self._send_json(session_payload)
                return

            if path == "/api/sessions":
                qs = urllib.parse.parse_qs(parsed.query)
                if not self._check_admin_token(qs):
                    self._send_json({"error": "Invalid or missing admin token"}, 403)
                    return
                with state.store._lock:
                    live_list = [
                        {
                            "session_id": s_id,
                            "revision": s_obj.revision,
                            "photo_count": len(s_obj.active_photo_files()),
                            "has_result": s_obj.result is not None,
                        }
                        for s_id, s_obj in state.store.sessions.items()
                        if not s_id.startswith("wb_")
                    ]
                live_list.sort(key=lambda x: (x["photo_count"] > 0, x["revision"]), reverse=True)
                self._send_json({"sessions": live_list[:20]})
                return

            if path == "/api/visits":
                qs = urllib.parse.parse_qs(parsed.query)
                if not self._check_admin_token(qs):
                    self._send_json({"error": "Invalid or missing admin token"}, 403)
                    return
                self._send_json({"visits": state.list_visits()})
                return

            if path == "/api/photos":
                qs = urllib.parse.parse_qs(parsed.query)
                if not self._check_admin_token(qs):
                    self._send_json({"error": "Invalid or missing admin token"}, 403)
                    return
                self._send_json({"photos": state.list_photo_catalog()})
                return

            self.send_error(HTTPStatus.NOT_FOUND, "Not found")

        def do_POST(self) -> None:
            self._post_body = None
            try:
                self._do_post_routes()
            finally:
                self._persist_touched_visit()

        def _do_post_routes(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                body = self._read_json()
                req_tok = self._extract_token(qs, body, allow_query=False)
                is_admin = self._is_admin_token(req_tok)

                if path == "/api/consent":
                    session_id = str(body.get("session_id") or "live_hud")
                    with state.store._lock:
                        sess, _created, emit_token, auth_err = _get_or_create_authorized_session_in_lock(
                            state,
                            session_id,
                            mode="gemini" if has_gemini_auth() else "catalog",
                            incoming_token=req_tok,
                            is_admin=is_admin,
                        )
                        if auth_err is not None or sess is None:
                            self._send_visit_token_required()
                            return
                        sess.consent_audio = bool(body.get("consent", False))
                        sess.ai_disclosed = bool(body.get("ai_disclosed", True))
                        sess.next_revision()
                        self._send_json(
                            {
                                "session_id": session_id,
                                "revision": sess.revision,
                                "consent_audio": sess.consent_audio,
                                "ai_disclosed": sess.ai_disclosed,
                                "photo_only_mode": not sess.consent_audio,
                                "visit_meta": sess.snapshot_meta(include_access_token=emit_token),
                            }
                        )
                    return

                if path in ("/api/upload-photo", "/api/fast-nudge"):
                    code, resp_obj = _handle_unified_photo_capture(
                        state, body, incoming_token=req_tok, is_admin=is_admin
                    )
                    self._send_json(resp_obj, code)
                    return

                if path == "/api/live-gate":
                    session_id = str(body.get("session_id") or "").strip()
                    if _require_token_enabled() and not is_admin:
                        if not session_id or not req_tok:
                            self._send_visit_token_required()
                            return
                        with state.store._lock:
                            existing = state.store.sessions.get(session_id)
                            if existing is not None:
                                if not self._check_session_token(existing, qs, body, allow_query=False):
                                    self._send_visit_token_required()
                                    return
                            elif len(req_tok) < 16:
                                self._send_visit_token_required()
                                return
                            else:
                                _sess, _created, _emit, auth_err = _get_or_create_authorized_session_in_lock(
                                    state,
                                    session_id,
                                    mode="gemini" if has_gemini_auth() else "catalog",
                                    incoming_token=req_tok,
                                    is_admin=is_admin,
                                )
                                if auth_err is not None:
                                    self._send_visit_token_required()
                                    return
                    data_url = str(body.get("data_url") or "")
                    if "," in data_url:
                        data_url = data_url.split(",", 1)[1]
                    if not data_url:
                        self._send_json({"error": "Missing base64 image data_url"}, 400)
                        return
                    try:
                        raw_img = base64.b64decode(data_url)
                    except Exception:
                        self._send_json({"error": "Invalid base64 image data_url"}, 400)
                        return
                    client_quality = body.get("client_quality") if isinstance(body.get("client_quality"), dict) else None
                    # Fast (<3 ms) in-visit live-gate dedup before calling gemini-decision-1
                    if session_id and bool(body.get("allow_dedup", True)):
                        t_lg0 = time.monotonic()
                        lg_fp = compute_photo_fingerprint(raw_img, compute_sha256_bytes(raw_img), pixel_qa=client_quality)
                        with state.store._lock:
                            lg_sess = state.store.sessions.get(session_id)
                            if lg_sess is not None:
                                lg_job = extract_job_context_for_vision(lg_sess.client_context_md, lg_sess.building_context)
                                lg_job_key = lg_job["cache_key"] if lg_job is not None else "blind"
                                lg_match = match_live_gate_duplicate(
                                    lg_fp,
                                    lg_sess.active_records(),
                                    req_job_key=lg_job_key,
                                )
                                if lg_match is not None:
                                    lg_sess.record_dedup_hit(lg_match.matched_photo_id, "live_gate_duplicate")
                                    self._send_json(
                                        {
                                            "session_id": session_id,
                                            "needed": True,
                                            "clear": True,
                                            "send": False,
                                            "confidence": 0.99,
                                            "hint": "Already captured",
                                            "engine": "local_dedup",
                                            "duplicate_of": lg_match.matched_photo_id,
                                            "dedup_match": lg_match.to_dict(),
                                            "latency_ms": max(1, int((time.monotonic() - t_lg0) * 1000)),
                                        }
                                    )
                                    return
                    verdict = gate_live_frame(raw_img, client_quality=client_quality)
                    self._send_json({"session_id": session_id or None, **verdict})
                    return

                if path == "/api/dismiss-hint":
                    session_id = str(body.get("session_id") or "live_hud")
                    hint_key = str(body.get("hint_key") or "").strip()
                    evidence_sig = str(body.get("evidence_sig") or "")
                    if not hint_key:
                        self._send_json({"error": "Missing hint_key"}, 400)
                        return
                    with state.store._lock:
                        sess = state.store.get(session_id)
                        if not self._check_session_token(sess, qs, body, allow_query=False):
                            self._send_visit_token_required()
                            return
                        if not sess:
                            self._send_json({"error": "Session not found"}, 404)
                            return
                        rev = sess.dismiss_hint(hint_key, evidence_sig)
                        self._send_json(
                            {
                                "session_id": session_id,
                                "revision": rev,
                                "dismissed": hint_key,
                                "result": sess.result,
                            }
                        )
                    return

                if path == "/api/rule-citation":
                    code = str(body.get("code") or "old_meter_cabinet_replacement")
                    query = str(body.get("query") or code)
                    self._send_json({"citation": fetch_tavily_rule_citation(code, query)})
                    return

                if path == "/api/equipment-lookup":
                    if _require_token_enabled() and not is_admin:
                        sid_eq = str(body.get("session_id") or "").strip()
                        with state.store._lock:
                            sess_eq = state.store.get(sid_eq) if sid_eq else None
                            if not self._check_session_token(sess_eq, qs, body, allow_query=False):
                                self._send_visit_token_required()
                                return
                    mfg = str(body.get("manufacturer") or "").strip()
                    mdl = str(body.get("exact_model") or "").strip()
                    if not mdl:
                        self._send_json({"error": "Missing exact_model string from nameplate"}, 400)
                        return
                    self._send_json({"lookup": fetch_tavily_equipment_spec(mfg, mdl)})
                    return

                if path == "/api/building-context":
                    session_id = str(body.get("session_id") or "live_hud")
                    with state.store._lock:
                        sess, _created, emit_token, auth_err = _get_or_create_authorized_session_in_lock(
                            state,
                            session_id,
                            mode="gemini" if has_gemini_auth() else "catalog",
                            incoming_token=req_tok,
                            is_admin=is_admin,
                        )
                        if auth_err is not None or sess is None:
                            self._send_visit_token_required()
                            return
                        if body.get("preset") == "sample_efh_1978":
                            from .building_context import make_sample_efh_1978_prior

                            rev = sess.set_building_context(make_sample_efh_1978_prior())
                        elif body.get("building_context") is not None:
                            rev = sess.set_building_context(body.get("building_context"))
                        elif isinstance(body.get("client_context_md"), str):
                            _, rev = sess.set_client_context_md(body.get("client_context_md"), bump_revision=True)
                        else:
                            rev = sess.set_building_context(None)

                        if sess.result is not None:
                            fresh_res = _rebuild_visit_result_in_lock(
                                state, sess, check_stage=str(sess.result.get("check_stage") or "mid_visit")
                            )
                            sess.commit_visit_result(sess.revision, fresh_res)
                            priors_out = fresh_res.get("building_priors")
                        else:
                            from .building_context import evaluate_building_priors

                            ft = state.store.get_firm_thresholds(sess.firm_id)
                            priors_out = evaluate_building_priors(
                                sess.building_context,
                                selected_tank_height_cm=int(ft.get("buffer_tank_standard_height_cm", 210)),
                                min_doorway_cm=int(ft.get("min_doorway_width_cm", 74)),
                            )
                        bctx_resp = {
                            "session_id": session_id,
                            "revision": rev,
                            "building_context": copy.deepcopy(sess.building_context),
                            "building_priors": copy.deepcopy(priors_out),
                            "visit_meta": sess.snapshot_meta(include_access_token=emit_token),
                            "result": copy.deepcopy(sess.result),
                        }
                    self._send_json(bctx_resp)
                    return

                if path == "/api/firm-sheet/apply":
                    if not self._check_admin_token(qs, body):
                        self._send_json({"error": "Invalid or missing admin token"}, 403)
                        return
                    ok, payload = state.store.apply_firm_spec_update(
                        spec_key=str(body.get("spec_key") or ""),
                        new_value=body.get("new_value"),
                        visit_id=str(body.get("visit_id") or "live_hud"),
                        reason=str(body.get("reason") or ""),
                        confirmed=bool(body.get("confirmed", False)),
                        firm_id=body.get("firm_id"),
                    )
                    if ok:
                        chg = payload["change"]
                        corr = state.store.record_correction(
                            chg["firm_id"],
                            chg["visit_id"],
                            chg["spec_key"],
                            chg["old_value"],
                            chg["new_value"],
                            note=chg.get("reason", ""),
                            scope="firm_product_sheet",
                        )
                        state.log_correction_async(corr)
                    self._send_json(payload, 200 if ok else 400)
                    return

                if path == "/api/firm-sheet/undo":
                    if not self._check_admin_token(qs, body):
                        self._send_json({"error": "Invalid or missing admin token"}, 403)
                        return
                    ok, payload = state.store.undo_firm_spec_update(str(body.get("change_id") or ""))
                    self._send_json(payload, 200 if ok else 400)
                    return

                if path == "/api/stt-token":
                    # Native app: a single-use Gradium token for live speech to text. The key stays here.
                    session_id = str(body.get("session_id") or "live_hud")
                    with state.store._lock:
                        sess, _created, emit_token, auth_err = _get_or_create_authorized_session_in_lock(
                            state,
                            session_id,
                            mode="gemini" if has_gemini_auth() else "catalog",
                            incoming_token=req_tok,
                            is_admin=is_admin,
                        )
                        if auth_err is not None or sess is None:
                            self._send_visit_token_required()
                            return
                        if body.get("consent") is True:
                            sess.consent_audio = True
                        allowed = bool(sess.consent_audio)
                        vm_stt = sess.snapshot_meta(include_access_token=emit_token)
                    if not allowed:
                        self._send_json(
                            {
                                "error": "Recording consent required before listening.",
                                "consent_audio": False,
                                "visit_meta": vm_stt,
                            },
                            403,
                        )
                        return
                    out = dict(gradium_stt_token())
                    if emit_token:
                        out["visit_meta"] = vm_stt
                    self._send_json(out, 503 if out.get("error") else 200)
                    return

                if path == "/api/tts":
                    # Native app: speak one short private hint (voice assistant). Audio is not stored.
                    sid_tts = str(body.get("session_id") or "").strip()
                    strict_tts = str(os.environ.get("REONIC_TTS_REQUIRE_TOKEN", "0")).strip().lower() in ("1", "true", "yes", "on")
                    if (sid_tts or strict_tts) and _require_token_enabled() and not is_admin:
                        with state.store._lock:
                            sess_tts = state.store.get(sid_tts) if sid_tts else None
                            if not self._check_session_token(sess_tts, qs, body, allow_query=False):
                                self._send_visit_token_required()
                                return
                    text = str(body.get("text") or "").strip()
                    if not text:
                        self._send_json({"error": "Missing text"}, 400)
                        return
                    try:
                        wav = gradium_tts_wav(text, body.get("voice_id"))
                    except Exception as exc:  # noqa: BLE001
                        self._send_json({"error": f"Speech unavailable: {str(exc)[:120]}"}, 503)
                        return
                    self._send_json({"format": "wav", "audio_base64": base64.b64encode(wav).decode("ascii")})
                    return

                if path == "/api/voice-note":
                    session_id = str(body.get("session_id") or "live_hud")
                    with state.store._lock:
                        sess, _created, emit_token, auth_err = _get_or_create_authorized_session_in_lock(
                            state,
                            session_id,
                            mode="gemini" if has_gemini_auth() else "catalog",
                            incoming_token=req_tok,
                            is_admin=is_admin,
                        )
                        if auth_err is not None or sess is None:
                            self._send_visit_token_required()
                            return
                        explicit_consent = body.get("consent")
                        if explicit_consent is True:
                            sess.consent_audio = True
                        elif explicit_consent is False:
                            sess.consent_audio = False
                        if not sess.consent_audio:
                            self._send_json(
                                {
                                    "error": "Recording consent required (§ 201 StGB / EU AI Act Art. 50). Photo-only mode remains active.",
                                    "consent_audio": False,
                                    "photo_only_mode": True,
                                    "visit_meta": sess.snapshot_meta(include_access_token=emit_token),
                                },
                                403,
                            )
                            return
                        if isinstance(body.get("client_context_md"), str):
                            sess.set_client_context_md(body["client_context_md"], bump_revision=False)

                    audio_b64 = str(body.get("audio_base64") or "")
                    if "," in audio_b64:
                        audio_b64 = audio_b64.split(",", 1)[1]
                    if not audio_b64:
                        self._send_json({"error": "Missing base64 WAV audio_base64"}, 400)
                        return
                    wav_bytes = base64.b64decode(audio_b64)
                    asr = gradium_transcribe_wav(wav_bytes, language=str(body.get("language") or "en"))
                    if asr.get("text"):
                        with state.store._lock:
                            if not sess.consent_audio:
                                self._send_json({"error": "Consent revoked before committing voice note."}, 403)
                                return
                            turn = sess.append_turn(asr["text"], source="voice_note", speaker="Voice note (unattributed)", time_seconds=None)
                            start_rev = sess.revision
                        # C4 fast incremental hook: inspect only the newly dictated turn against active photos
                        _refresh_listener_incremental(
                            state,
                            sess,
                            new_segments=[turn],
                            expected_revision=start_rev,
                            check_stage="mid_visit",
                            rebuild_result=True,
                            hook_op="voice_note",
                        )
                    with state.store._lock:
                        self._send_json(
                            {
                                "session_id": session_id,
                                "revision": sess.revision,
                                "visit_meta": sess.snapshot_meta(include_access_token=emit_token),
                                "asr": asr,
                                "result": sess.result,
                            }
                        )
                    return

                if path == "/api/reset-session":
                    session_id = str(body.get("session_id") or "live_hud")
                    files_to_unlink: List[str] = []
                    with state.store._lock:
                        sess_old = state.store.sessions.get(session_id)
                        if sess_old is not None and not self._check_session_token(sess_old, qs, body, allow_query=False):
                            self._send_visit_token_required()
                            return
                        if sess_old is not None:
                            cand_files = {pr.file for pr in sess_old.photo_records.values() if pr.file}
                            other_files = {
                                pr.file
                                for oid, osess in state.store.sessions.items()
                                if oid != session_id
                                for pr in osess.photo_records.values()
                                if pr.file
                            }
                            files_to_unlink = sorted(cand_files - other_files)
                        cleared = state.store.sessions.pop(session_id, None) is not None
                        state.invalidate_background_delta(session_id)
                        state.store.delete_visit_file(session_id)
                    deleted_uploads = 0
                    uploads_root = state.uploads_dir.resolve()
                    for fn in files_to_unlink:
                        target = (uploads_root / Path(fn).name).resolve()
                        if target.parent == uploads_root and target.is_file():
                            try:
                                target.unlink()
                                deleted_uploads += 1
                            except OSError:
                                pass
                    self._send_json(
                        {"session_id": session_id, "cleared": cleared, "deleted_uploads": deleted_uploads}
                    )
                    return

                if path == "/api/listener-proposals":
                    session_id = str(body.get("session_id") or "live_hud")
                    with state.store._lock:
                        sess = state.store.get(session_id)
                        if not self._check_session_token(sess, qs, body, allow_query=False):
                            self._send_visit_token_required()
                            return
                        if not sess:
                            self._send_json({"error": "Session not found"}, 404)
                            return
                        segs_now = sess.transcript.get("segments") or []
                        has_uploaded_tr = any(
                            s.get("source") not in ("live_audio", "voice_note", "microphone") for s in segs_now
                        )
                        is_live_audio = (
                            body.get("source") in ("live_audio", "voice_note", "microphone")
                            or any(s.get("source") in ("live_audio", "voice_note", "microphone") for s in segs_now)
                            or (body.get("source") != "uploaded_transcript" and not has_uploaded_tr)
                        )
                        if is_live_audio and not sess.consent_audio:
                            self._send_json({"error": "Audio consent is off; live-audio listener proposals blocked (photo-only mode)."}, 403)
                            return
                        ok_p, info = sess.apply_listener_proposals(body.get("proposals") or {}, expected_revision=body.get("expected_revision"))
                        # Opus #6 fix: immediately merge verified listener discrepancies into sess.result & flags!
                        if ok_p and sess.result is not None:
                            fresh_res = _rebuild_visit_result_in_lock(state, sess, check_stage=str(sess.result.get("check_stage") or "mid_visit"))
                            sess.commit_visit_result(sess.revision, fresh_res)
                        self._send_json({"session_id": session_id, "accepted": ok_p, "result": sess.result, **info})
                    return

                if path == "/api/analyze":
                    t_an0 = time.monotonic()
                    record_an_spans = _timing_spans_enabled()
                    an_spans: Dict[str, Any] = {}
                    visit_id = body.get("visit_id")
                    session_id = str(body.get("session_id") or visit_id or "live_hud")
                    mode = body.get("mode", "catalog")
                    if mode == "gemini" and not has_gemini_auth():
                        mode = "catalog"

                    with state.store._lock:
                        sess, _created, emit_token, auth_err = _get_or_create_authorized_session_in_lock(
                            state,
                            session_id,
                            mode=mode,
                            incoming_token=req_tok,
                            is_admin=is_admin,
                        )
                        if auth_err is not None or sess is None:
                            self._send_visit_token_required()
                            return
                        expected_rev = body.get("expected_revision")
                        if expected_rev is not None and int(expected_rev) < sess.revision:
                            self._send_json(
                                {
                                    "session_id": session_id,
                                    "stale_discarded": True,
                                    "revision": sess.revision,
                                    "visit_meta": sess.snapshot_meta(include_access_token=emit_token),
                                    "photos": sess.active_photo_files(),
                                    "transcript": sess.transcript,
                                    "result": sess.result,
                                }
                            )
                            return

                        if body.get("reset_overrides") is True:
                            sess.overrides = {}
                        if isinstance(body.get("client_context_md"), str):
                            sess.set_client_context_md(body["client_context_md"], bump_revision=False)

                        replace_photos = bool(body.get("replace_photos", False)) or bool(visit_id)
                        transcript_explicitly_replaced = False
                        analyze_incremental_segs: Optional[List[Dict[str, Any]]] = None
                        prev_segs_before_replace = copy.deepcopy((sess.transcript or {}).get("segments") or [])
                        had_prior_result = sess.result is not None
                        if visit_id:
                            if _require_token_enabled() and not is_admin:
                                self._send_json(
                                    {"error": "Admin token required to load catalog visit_id", "code": "admin_token_required"},
                                    403,
                                )
                                return
                            payload = state.load_visit_payload(visit_id)
                            transcript = body.get("transcript") if "transcript" in body and isinstance(body.get("transcript"), dict) else payload["transcript"]
                            req_photos = body.get("photos") if body.get("photos") is not None else payload.get("photos", [])
                            sess.transcript = transcript
                            sess.sync_transcript_revision()
                            transcript_explicitly_replaced = True
                        else:
                            # Sol #3 + Opus #2 fix: NEVER wipe server-owned transcript or photos on Check Now,
                            # unless caller explicitly sets replace_transcript=True (including clearing to empty segments)!
                            has_tr_field = "transcript" in body and isinstance(body.get("transcript"), dict)
                            if has_tr_field and (body.get("replace_transcript") or not (sess.transcript or {}).get("segments")):
                                incoming_tr = body["transcript"]
                                incoming_segs = list(incoming_tr.get("segments") or []) if isinstance(incoming_tr, dict) else []
                                if (
                                    body.get("replace_transcript")
                                    and had_prior_result
                                    and len(prev_segs_before_replace) > 0
                                    and len(incoming_segs) > len(prev_segs_before_replace)
                                ):
                                    prev_hashes = compute_segment_hashes(prev_segs_before_replace)
                                    in_hashes = compute_segment_hashes(incoming_segs)
                                    if in_hashes[: len(prev_hashes)] == prev_hashes:
                                        appended_slice = incoming_segs[len(prev_hashes) :]
                                        nonblank_delta = [
                                            s for s in appended_slice
                                            if isinstance(s, dict) and str(s.get("text") or "").strip()
                                        ]
                                        if 1 <= len(nonblank_delta) <= 2:
                                            analyze_incremental_segs = copy.deepcopy(appended_slice)
                                sess.transcript = incoming_tr
                                sess.sync_transcript_revision()
                                transcript_explicitly_replaced = bool(body.get("replace_transcript"))
                            req_photos = body.get("photos")
                            if _has_unauthorized_photo_refs_in_lock(state, sess, req_photos, is_admin=is_admin):
                                self._send_json(
                                    {"error": "Cannot attach unowned photo filename to visit", "code": "photo_ownership_required"},
                                    403,
                                )
                                return

                        if transcript_explicitly_replaced and not (sess.transcript or {}).get("segments"):
                            sess.listener_discrepancies = []

                        existing_active = set(sess.active_photo_files())
                        photos_mutated = False
                        photo_labels = body.get("photo_object_labels") or {}
                        if req_photos is not None:
                            for fn in req_photos:
                                if fn not in existing_active:
                                    sess.add_photo(fn, state._photo_sha(fn), object_label=str(photo_labels.get(fn) or "primary"))
                                    photos_mutated = True
                            if replace_photos:
                                for fn in list(existing_active):
                                    if fn not in set(req_photos):
                                        sess.remove_photo_by_file(fn)
                                        photos_mutated = True
                        for fn in list(body.get("removed_photos") or []):
                            if sess.remove_photo_by_file(fn):
                                photos_mutated = True

                        sess.mode = mode
                        start_rev = sess.next_revision()
                        active_files = sess.active_photo_files()
                        obj_labels_snap = {r.file: r.object_label for r in sess.active_records() if r.object_label}
                        tr_snap = copy.deepcopy(sess.transcript)
                        ov_snap = copy.deepcopy(sess.overrides)
                        ft_snap = state.store.get_firm_thresholds(sess.firm_id)
                        ld_snap = copy.deepcopy(sess.listener_discrepancies)
                        bctx_snap = copy.deepcopy(sess.building_context)
                        prechecked_map = None
                        if not visit_id and not bool(body.get("force_full_vision", False)):
                            prechecked_map = {
                                rec.file: copy.deepcopy(rec.triage)
                                for rec in sess.active_records()
                                if rec.triage and rec.triage_status == "checked"
                            }
                        photos_snap_for_listener = [r.to_dict() for r in sess.active_records()]
                        all_photos_prechecked = bool(prechecked_map is not None) and all(
                            fn in prechecked_map for fn in active_files
                        )
                    check_stage = str(body.get("check_stage") or "departure")
                    t_an_par0 = time.monotonic()
                    if record_an_spans:
                        an_spans["lock_prep_ms"] = round((t_an_par0 - t_an0) * 1000.0, 2)

                    # Fast prefix-incremental sentence path for live app syncTranscript() (C10, no app change):
                    # when mid_visit replace_transcript strictly starts with stored transcript (+1..2 new turns)
                    # and all photos are already checked, process ONLY the new segments via _refresh_listener_incremental.
                    use_analyze_incremental = (
                        analyze_incremental_segs is not None
                        and check_stage == "mid_visit"
                        and not visit_id
                        and not photos_mutated
                        and not bool(body.get("force_full_vision", False))
                        and body.get("reset_overrides") is not True
                        and all_photos_prechecked
                    )
                    if use_analyze_incremental and analyze_incremental_segs is not None:
                        ok_c, reason, inc_info = _refresh_listener_incremental(
                            state,
                            sess,
                            new_segments=analyze_incremental_segs,
                            expected_revision=start_rev,
                            check_stage=check_stage,
                            rebuild_result=True,
                            hook_op="analyze",
                        )
                        with state.store._lock:
                            if ok_c and sess.result is not None:
                                nonblank_cnt = len(_count_normalized_listener_segments(analyze_incremental_segs))
                                sess.result.setdefault("meta", {}).update(
                                    {
                                        "transcript_extract_mode": "incremental_sentence",
                                        "transcript_delta_segments": nonblank_cnt,
                                        "listener_extract_mode": "incremental_delta",
                                        "listener_delta_segments": nonblank_cnt,
                                        "background_delta_pending": True,
                                    }
                                )
                                bg_job = {
                                    "sess": sess,
                                    "expected_revision": sess.revision,
                                    "tr_sha": sess.transcript_sha256,
                                    "tr_snap": copy.deepcopy(sess.transcript),
                                    "active_files": sess.active_photo_files(),
                                    "obj_labels_snap": {
                                        r.file: r.object_label for r in sess.active_records() if r.object_label
                                    },
                                    "ov_snap": copy.deepcopy(sess.overrides),
                                    "ft_snap": state.store.get_firm_thresholds(sess.firm_id),
                                    "ld_snap": copy.deepcopy(sess.listener_discrepancies),
                                    "bctx_snap": copy.deepcopy(sess.building_context),
                                    "prechecked_map": copy.deepcopy(prechecked_map),
                                    "mode": mode,
                                    "check_stage": check_stage,
                                }
                                state.schedule_background_delta(session_id, bg_job)
                            analyze_resp = {
                                "session_id": session_id,
                                "revision": sess.revision,
                                "committed": ok_c,
                                "stale_discarded": not ok_c,
                                "commit_reason": reason,
                                "visit_meta": sess.snapshot_meta(include_access_token=emit_token),
                                "transcript": copy.deepcopy(sess.transcript),
                                "photos": sess.active_photo_files(),
                                "result": copy.deepcopy(sess.result),
                            }
                            if record_an_spans:
                                t_an_end = time.monotonic()
                                an_spans["incremental_sentence_ms"] = round((t_an_end - t_an_par0) * 1000.0, 2)
                                an_spans["total_server_ms"] = round((t_an_end - t_an0) * 1000.0, 2)
                                an_spans["mode"] = "incremental_sentence"
                                analyze_resp["timing_spans"] = an_spans
                        self._send_json(analyze_resp)
                        return

                    # Non-fast-path analyze supersedes any queued/in-flight background delta for this visit.
                    state.invalidate_background_delta(session_id)

                    # Execute pipeline (Stage 3 + Vision) and Listener transcript extraction ALWAYS IN PARALLEL
                    # outside lock (even on visit_id or uncached photos!). If photos were uncached, we re-run the
                    # deterministic <2ms crosscheck against the freshly cached listener state after photo sync (0 extra LLM calls).
                    segs_for_listener = tr_snap.get("segments") or []
                    run_listener_parallel = bool(segs_for_listener and build_listener_proposals is not None)
                    listener_precomputed = None
                    if run_listener_parallel:
                        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as par_ex:
                            pipe_fut = par_ex.submit(
                                run_pipeline_v0,
                                state.schema,
                                tr_snap,
                                active_files,
                                mode=mode,
                                user_overrides=ov_snap,
                                images_dir=state.images_dir,
                                extra_images_dirs=[state.uploads_dir],
                                triage_cache=state.store,
                                check_stage=check_stage,
                                firm_thresholds=ft_snap,
                                listener_discrepancies=ld_snap,
                                prechecked_triages=prechecked_map,
                                transcript_model=LIVE_TRANSCRIPT_MODEL,
                                transcript_thinking=LIVE_TRANSCRIPT_THINKING,
                                transcript_parallel_shards=LIVE_TRANSCRIPT_PARALLEL_SHARDS,
                                building_context=bctx_snap,
                                photo_object_labels=obj_labels_snap,
                                cache_session_id=session_id,
                            )
                            lst_fut = par_ex.submit(
                                _compute_listener_proposals_outside_lock,
                                state,
                                segs_for_listener,
                                photos_snap_for_listener,
                                mode,
                                session_id=session_id,
                            )
                            result = pipe_fut.result()
                            listener_precomputed = lst_fut.result()
                    else:
                        result = run_pipeline_v0(
                            state.schema,
                            tr_snap,
                            active_files,
                            mode=mode,
                            user_overrides=ov_snap,
                            images_dir=state.images_dir,
                            extra_images_dirs=[state.uploads_dir],
                            triage_cache=state.store,
                            check_stage=check_stage,
                            firm_thresholds=ft_snap,
                            listener_discrepancies=ld_snap,
                            prechecked_triages=prechecked_map,
                            transcript_model=LIVE_TRANSCRIPT_MODEL,
                            transcript_thinking=LIVE_TRANSCRIPT_THINKING,
                            transcript_parallel_shards=LIVE_TRANSCRIPT_PARALLEL_SHARDS,
                            building_context=bctx_snap,
                            photo_object_labels=obj_labels_snap,
                            cache_session_id=session_id,
                        )
                    t_an_par1 = time.monotonic()
                    if record_an_spans:
                        an_spans["parallel_wall_ms"] = round((t_an_par1 - t_an_par0) * 1000.0, 2)
                        if isinstance((result.get("meta") or {}).get("pipeline_timing_spans"), dict):
                            an_spans["pipeline"] = dict(result["meta"]["pipeline_timing_spans"])
                        if listener_precomputed is not None and isinstance((listener_precomputed[1] or {}).get("listener_timing_spans"), dict):
                            an_spans["listener"] = dict(listener_precomputed[1]["listener_timing_spans"])

                    if state._pre_commit_hook is not None:
                        state._pre_commit_hook(session_id, start_rev, "analyze")

                    if (result.get("meta") or {}).get("transcript_partial"):
                        with state.store._lock:
                            partial_resp = {
                                "error": (result.get("meta") or {}).get("transcript_error") or "Transcript extraction incomplete",
                                "transcript_partial": True,
                                "session_id": session_id,
                                "revision": sess.revision,
                                "committed": False,
                                "stale_discarded": False,
                                "commit_reason": "transcript_partial_error",
                                "visit_meta": sess.snapshot_meta(include_access_token=emit_token),
                                "transcript": copy.deepcopy(sess.transcript),
                                "photos": sess.active_photo_files(),
                                "result": copy.deepcopy(sess.result),
                            }
                        self._send_json(partial_resp, 503)
                        return

                    # ATOMIC FINAL REVISION CHECK (Astra M-0226 #1): commit result + precomputed listener together under lock!
                    need_post_sync_listener = False
                    with state.store._lock:
                        ok_c, reason = sess.commit_visit_result(start_rev, result)
                        if ok_c:
                            state.notify_revision_in_lock()
                            _sync_session_triages(sess, result)
                            state.log_clickhouse_async(session_id, sess.result or result)
                            if segs_for_listener:
                                if listener_precomputed is not None and (all_photos_prechecked or not active_files):
                                    proposals, lst_meta = listener_precomputed
                                    _commit_listener_proposals_in_lock(
                                        state,
                                        sess,
                                        proposals,
                                        lst_meta,
                                        expected_revision=start_rev,
                                        check_stage=check_stage,
                                        rebuild_result=True,
                                    )
                                else:
                                    need_post_sync_listener = True
                    if need_post_sync_listener:
                        # Photo triages just arrived: re-crosscheck deterministically using the cached listener state (<2ms, 0 LLM calls)
                        # while preserving the original parallel listener_extract_mode telemetry!
                        orig_lst_meta = listener_precomputed[1] if listener_precomputed is not None else None
                        _refresh_listener_proposals(
                            state, sess, expected_revision=start_rev, check_stage=check_stage, rebuild_result=True
                        )
                        if orig_lst_meta:
                            with state.store._lock:
                                if sess.result is not None:
                                    sess.result.setdefault("meta", {}).update(orig_lst_meta)
                    with state.store._lock:
                        analyze_resp = {
                            "session_id": session_id,
                            "revision": sess.revision,
                            "committed": ok_c,
                            "stale_discarded": not ok_c,
                            "commit_reason": reason,
                            "visit_meta": sess.snapshot_meta(include_access_token=emit_token),
                            "transcript": copy.deepcopy(sess.transcript),
                            "photos": sess.active_photo_files(),
                            "result": copy.deepcopy(sess.result),
                        }
                        if record_an_spans:
                            t_an_end = time.monotonic()
                            an_spans["commit_and_merge_ms"] = round((t_an_end - t_an_par1) * 1000.0, 2)
                            an_spans["total_server_ms"] = round((t_an_end - t_an0) * 1000.0, 2)
                            analyze_resp["timing_spans"] = an_spans
                    self._send_json(analyze_resp)
                    return

                if path == "/api/refine":
                    session_id = str(body.get("session_id") or "live")
                    with state.store._lock:
                        sess = state.store.get(session_id)
                        if not self._check_session_token(sess, qs, body, allow_query=False):
                            self._send_visit_token_required()
                            return
                        if not sess or sess.result is None:
                            self._send_json({"error": "Session not found; run /api/analyze first."}, 404)
                            return

                        expected_rev = body.get("expected_revision")
                        if expected_rev is not None and int(expected_rev) < sess.revision:
                            self._send_json(
                                {
                                    "session_id": session_id,
                                    "stale_discarded": True,
                                    "revision": sess.revision,
                                    "photos": sess.active_photo_files(),
                                    "transcript": sess.transcript,
                                    "result": sess.result,
                                }
                            )
                            return

                        if body.get("client_context_md") is not None:
                            _apply_client_context_md_in_lock(sess, body)
                        # Record project-scoped proposed -> corrected pairs & persist async to ClickHouse!
                        prior_items = (sess.result or {}).get("items") or {}
                        new_overrides = body.get("overrides") or {}
                        new_corrs: List[Dict[str, Any]] = []
                        for iid, ov in new_overrides.items():
                            proposed_v = (prior_items.get(iid) or {}).get("value")
                            corr_entry = state.store.record_correction(
                                sess.firm_id,
                                session_id,
                                iid,
                                proposed_v,
                                ov.get("value"),
                                note=str(ov.get("note") or ""),
                                scope="this_visit",
                            )
                            new_corrs.append(corr_entry)
                        sess.overrides.update(new_overrides)

                        added = list(body.get("added_photos") or [])
                        removed = list(body.get("removed_photos") or [])
                        if _has_unauthorized_photo_refs_in_lock(state, sess, added, is_admin=is_admin):
                            self._send_json(
                                {"error": "Cannot attach unowned photo filename to visit", "code": "photo_ownership_required"},
                                403,
                            )
                            return
                        supersedes_id = body.get("supersedes_photo_id")
                        photo_labels = body.get("photo_object_labels") or {}
                        if supersedes_id:
                            rec_old = sess.photo_records.get(supersedes_id) or sess.find_record_by_file(supersedes_id)
                            if rec_old is not None and rec_old.file not in removed:
                                removed.append(rec_old.file)
                                rec_old.status = "superseded"
                        for fn in removed:
                            sess.remove_photo_by_file(fn)
                        for fn in added:
                            if fn not in set(sess.active_photo_files()):
                                sess.add_photo(
                                    fn,
                                    state._photo_sha(fn),
                                    supersedes_photo_id=supersedes_id,
                                    object_label=str(photo_labels.get(fn) or "primary"),
                                )

                        new_seg = body.get("append_segment")
                        appended_turn: Optional[Dict[str, Any]] = None
                        if new_seg and new_seg.get("text"):
                            appended_turn = sess.append_turn(
                                new_seg["text"],
                                source="transcript",
                                speaker=new_seg.get("speaker"),
                                time_seconds=new_seg.get("timeSeconds"),
                            )
                            start_rev = sess.revision
                        else:
                            start_rev = sess.next_revision()
                        state.invalidate_background_delta(session_id)
                        check_stage_req = str(body.get("check_stage") or "departure")
                        prior_meta_ref = (sess.result or {}).get("meta") if isinstance(sess.result, dict) else {}
                        prior_tr_claims = (prior_meta_ref or {}).get("raw_transcript_claims") or {}
                        prior_tr_count = int((prior_meta_ref or {}).get("transcript_extracted_segment_count") or 0)
                        cur_seg_count = len((sess.transcript or {}).get("segments") or [])
                        needs_departure_transcript_sync = (
                            check_stage_req == "departure"
                            and cur_seg_count > 0
                            and (not prior_tr_claims or cur_seg_count > prior_tr_count)
                        )
                        use_incremental_sentence = appended_turn is not None and not (added or removed or supersedes_id) and not needs_departure_transcript_sync
                        use_full_pipeline = bool(body.get("full_pipeline", False)) or needs_departure_transcript_sync or (
                            appended_turn is not None and not use_incremental_sentence
                        )

                        prior_result_snap = copy.deepcopy(sess.result)
                        tr_snap = copy.deepcopy(sess.transcript)
                        files_snap = sess.active_photo_files()
                        obj_labels_snap_ref = {r.file: r.object_label for r in sess.active_records() if r.object_label}
                        ov_snap = copy.deepcopy(sess.overrides)
                        mode_snap = sess.mode
                        ft_snap = state.store.get_firm_thresholds(sess.firm_id)
                        ld_snap = copy.deepcopy(sess.listener_discrepancies)
                        bctx_snap = copy.deepcopy(sess.building_context)
                        bctx_snap_ref = bctx_snap
                        prechecked_map = None
                        if not bool(body.get("force_full_vision", False)):
                            prechecked_map = {
                                rec.file: copy.deepcopy(rec.triage)
                                for rec in sess.active_records()
                                if rec.triage and rec.triage_status == "checked"
                            } or None
                        all_photos_prechecked_ref = bool(prechecked_map is not None) and all(
                            fn in prechecked_map for fn in files_snap
                        )

                    for ce in new_corrs:
                        state.log_correction_async(ce)

                    check_stage = str(body.get("check_stage") or "departure")
                    segs_ref = tr_snap.get("segments") or []
                    listener_pre_ref = None
                    if use_incremental_sentence and appended_turn is not None:
                        # C4 fast incremental hook: check only the new sentence against active photos
                        ok_c, reason, _ = _refresh_listener_incremental(
                            state,
                            sess,
                            new_segments=[appended_turn],
                            expected_revision=start_rev,
                            check_stage=check_stage,
                            rebuild_result=True,
                            hook_op="refine",
                        )
                    else:
                        if use_full_pipeline:
                            if segs_ref and build_listener_proposals is not None:
                                with state.store._lock:
                                    photos_snap_ref = [r.to_dict() for r in sess.active_records()]
                                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as par_ref:
                                    pipe_fut = par_ref.submit(
                                        run_pipeline_v0,
                                        state.schema,
                                        tr_snap,
                                        files_snap,
                                        mode=mode_snap,
                                        user_overrides=ov_snap,
                                        images_dir=state.images_dir,
                                        extra_images_dirs=[state.uploads_dir],
                                        triage_cache=state.store,
                                        check_stage=check_stage,
                                        firm_thresholds=ft_snap,
                                        listener_discrepancies=ld_snap,
                                        prechecked_triages=prechecked_map,
                                        transcript_model=LIVE_TRANSCRIPT_MODEL,
                                        transcript_thinking=LIVE_TRANSCRIPT_THINKING,
                                        transcript_parallel_shards=LIVE_TRANSCRIPT_PARALLEL_SHARDS,
                                        building_context=bctx_snap_ref,
                                        photo_object_labels=obj_labels_snap_ref,
                                        cache_session_id=session_id,
                                    )
                                    lst_fut = par_ref.submit(
                                        _compute_listener_proposals_outside_lock,
                                        state,
                                        segs_ref,
                                        photos_snap_ref,
                                        mode_snap,
                                        session_id=session_id,
                                    )
                                    updated = pipe_fut.result()
                                    listener_pre_ref = lst_fut.result()
                            else:
                                updated = run_pipeline_v0(
                                    state.schema,
                                    tr_snap,
                                    files_snap,
                                    mode=mode_snap,
                                    user_overrides=ov_snap,
                                    images_dir=state.images_dir,
                                    extra_images_dirs=[state.uploads_dir],
                                    triage_cache=state.store,
                                    check_stage=check_stage,
                                    firm_thresholds=ft_snap,
                                    listener_discrepancies=ld_snap,
                                    prechecked_triages=prechecked_map,
                                    transcript_model=LIVE_TRANSCRIPT_MODEL,
                                    transcript_thinking=LIVE_TRANSCRIPT_THINKING,
                                    transcript_parallel_shards=LIVE_TRANSCRIPT_PARALLEL_SHARDS,
                                    building_context=bctx_snap_ref,
                                    photo_object_labels=obj_labels_snap_ref,
                                    cache_session_id=session_id,
                                )
                        else:
                            updated = refine_visit(
                                state.schema,
                                prior_result_snap,
                                tr_snap,
                                user_overrides=ov_snap,
                                added_photos=added,
                                removed_photos=removed,
                                mode=mode_snap,
                                images_dir=state.images_dir,
                                extra_images_dirs=[state.uploads_dir],
                                triage_cache=state.store,
                                check_stage=check_stage,
                                firm_thresholds=ft_snap,
                                listener_discrepancies=ld_snap,
                                building_context=bctx_snap_ref,
                            )

                        if state._pre_commit_hook is not None:
                            state._pre_commit_hook(session_id, start_rev, "refine")

                        if (updated.get("meta") or {}).get("transcript_partial"):
                            with state.store._lock:
                                ref_partial_resp = {
                                    "error": (updated.get("meta") or {}).get("transcript_error") or "Transcript extraction incomplete",
                                    "transcript_partial": True,
                                    "session_id": session_id,
                                    "revision": sess.revision,
                                    "committed": False,
                                    "stale_discarded": False,
                                    "commit_reason": "transcript_partial_error",
                                    "visit_meta": sess.snapshot_meta(include_access_token=False),
                                    "transcript": copy.deepcopy(sess.transcript),
                                    "photos": sess.active_photo_files(),
                                    "result": copy.deepcopy(sess.result),
                                }
                            self._send_json(ref_partial_resp, 503)
                            return

                        need_post_sync_listener_ref = False
                        with state.store._lock:
                            ok_c, reason = sess.commit_visit_result(start_rev, updated)
                            if ok_c:
                                state.notify_revision_in_lock()
                                _sync_session_triages(sess, updated)
                                state.log_clickhouse_async(session_id, sess.result or updated)
                                if segs_ref and (use_full_pipeline or added or removed or supersedes_id):
                                    if (
                                        listener_pre_ref is not None
                                        and (all_photos_prechecked_ref or not files_snap)
                                        and not added
                                        and not removed
                                        and not supersedes_id
                                    ):
                                        proposals_r, lst_meta_r = listener_pre_ref
                                        _commit_listener_proposals_in_lock(
                                            state,
                                            sess,
                                            proposals_r,
                                            lst_meta_r,
                                            expected_revision=start_rev,
                                            check_stage=check_stage,
                                            rebuild_result=True,
                                        )
                                    else:
                                        need_post_sync_listener_ref = True
                        if ok_c and appended_turn is not None:
                            _refresh_listener_incremental(
                                state,
                                sess,
                                new_segments=[appended_turn],
                                expected_revision=start_rev,
                                check_stage=check_stage,
                                rebuild_result=True,
                                hook_op="refine_listener",
                            )
                        elif need_post_sync_listener_ref:
                            orig_lst_meta_ref = listener_pre_ref[1] if listener_pre_ref is not None else None
                            _refresh_listener_proposals(
                                state, sess, expected_revision=start_rev, check_stage=check_stage, rebuild_result=True
                            )
                            if orig_lst_meta_ref:
                                with state.store._lock:
                                    if sess.result is not None:
                                        sess.result.setdefault("meta", {}).update(orig_lst_meta_ref)
                    with state.store._lock:
                        refine_resp = {
                            "session_id": session_id,
                            "revision": sess.revision,
                            "committed": ok_c,
                            "stale_discarded": not ok_c,
                            "commit_reason": reason,
                            "visit_meta": sess.snapshot_meta(include_access_token=False),
                            "transcript": copy.deepcopy(sess.transcript),
                            "photos": sess.active_photo_files(),
                            "result": copy.deepcopy(sess.result),
                        }
                    self._send_json(refine_resp)
                    return

                if path == "/api/bench":
                    if not self._check_admin_token(qs, body):
                        self._send_json({"error": "Invalid or missing admin token"}, 403)
                        return
                    predictor = body.get("predictor", "pipeline_catalog")
                    ok, errs = validate_all_datasets(state.schema)
                    if not ok:
                        self._send_json({"error": "Dataset validation incomplete", "details": errs[:10]}, 400)
                        return
                    rep = run_benchmark(predictor, ["gold", "holdout", "mutations"])
                    self._send_json(rep)
                    return

                if path == "/api/export-reonic":
                    session_id = str(body.get("session_id") or "live")
                    with state.store._lock:
                        sess = state.store.get(session_id)
                        if not self._check_session_token(sess, qs, body, allow_query=False):
                            self._send_visit_token_required()
                            return
                        if not sess or sess.result is None:
                            self._send_json({"error": "Session not found; run /api/analyze first."}, 404)
                            return
                        if (sess.result.get("meta") or {}).get("transcript_partial"):
                            self._send_json({"error": "Cannot export incomplete visit: transcript extraction failed."}, 503)
                            return
                        export_doc = _build_export_doc_in_lock(state, session_id, sess)
                    self._send_json({"export": export_doc})
                    return

                if path == "/api/conformance-audit":
                    raw_exp = body.get("export")
                    if raw_exp is not None:
                        report = audit_export_conformance(
                            raw_exp,
                            state.schema,
                            transcript=body.get("transcript"),
                            allowed_photo_files=body.get("allowed_photo_files"),
                        )
                        self._send_json({"audit": report})
                        return
                    session_id = str(body.get("session_id") or "live_hud")
                    with state.store._lock:
                        sess = state.store.get(session_id)
                        if not self._check_session_token(sess, qs, body, allow_query=False):
                            self._send_visit_token_required()
                            return
                        if not sess or sess.result is None:
                            self._send_json({"error": "Session not found; run /api/analyze first."}, 404)
                            return
                        export_doc = _build_export_doc_in_lock(state, session_id, sess)
                        tr_snap = copy.deepcopy(sess.transcript)
                        files_snap = sess.active_photo_files()
                    report = audit_export_conformance(
                        export_doc,
                        state.schema,
                        transcript=tr_snap,
                        allowed_photo_files=files_snap,
                    )
                    self._send_json({"session_id": session_id, "audit": report})
                    return

                if path == "/api/switch-template":
                    if not self._check_admin_token(qs, body):
                        self._send_json({"error": "Invalid or missing admin token"}, 403)
                        return
                    tpl = str(body.get("template") or "default").strip().lower()
                    with state.store._lock:
                        if tpl in ("conditional_22", "conditional", "22"):
                            state.schema = ReonicChecklistSchema.from_file(SYNTHETIC_CHECKLIST_PATH)
                            state.template_name = "conditional_22"
                        elif tpl in ("default", "reonic_76", "76"):
                            state.schema = ReonicChecklistSchema.from_file(allow_synthetic_fallback=True)
                            state.template_name = "default"
                        else:
                            self._send_json({"error": "Unknown template. Use 'default' or 'conditional_22'."}, 400)
                            return
                        self._send_json(
                            {
                                "template": state.template_name,
                                "type": state.schema.type,
                                "fillable_count": len(state.schema.fillable_items),
                                "image_slot_count": len(state.schema.image_slots_in_order),
                                "signature_count": len(state.schema.signature_items),
                            }
                        )
                    return

                if path in ("/stt/transcribe", "/api/stt/transcribe"):
                    if body.get("consent") is not True:
                        self._send_json({"error": "Recording consent required before listening.", "code": "consent_required"}, 403)
                        return
                    session_id = str(body.get("session_id") or "").strip()
                    with state.store._lock:
                        sess = state.store.get(session_id) if session_id else None
                        if _require_token_enabled() and not self._check_session_token(sess, qs, body, allow_query=False):
                            self._send_visit_token_required()
                            return
                        if sess is None or not sess.consent_audio:
                            self._send_json(
                                {"error": "Recording consent required before listening.", "code": "consent_required"},
                                403,
                            )
                            return
                    from . import stt_relay

                    try:
                        wav = base64.b64decode(str(body.get("audio_base64") or ""))
                    except Exception:
                        wav = b""
                    if len(wav) < 2_000:
                        self._send_json({"error": "Missing audio_base64 (16 kHz mono WAV)"}, 400)
                        return
                    if len(wav) > stt_relay.MAX_WAV_BYTES:
                        self._send_json({"error": "Audio piece too long"}, 413)
                        return
                    started = time.time()
                    try:
                        text = stt_relay.transcribe(wav, str(body.get("context") or ""))
                    except Exception as exc:
                        self._send_json({"error": f"Speech to text unavailable: {str(exc)[:160]}"}, 503)
                        return
                    self._send_json(
                        {"text": text, "seconds": round(time.time() - started, 2), "model": stt_relay.MODEL}
                    )
                    return

                if path == "/api/send-retake-sms":
                    to_num = str(body.get("to") or "+490000000000")
                    sid = str(body.get("session_id") or "live_hud")
                    missing = list(body.get("missing_items") or [])
                    supersedes_pid = body.get("supersedes_photo_id")
                    with state.store._lock:
                        sess = state.store.get(sid)
                        if not self._check_session_token(sess, qs, body, allow_query=False):
                            self._send_visit_token_required()
                            return
                        if not missing and sess and sess.result:
                            missing = [
                                a.get("instruction", "")
                                for a in (sess.result.get("on_site_next_actions") or [])[:3]
                                if a.get("instruction")
                            ]
                    # Opus #5 fix: NEVER trust client Host header for SMS link; use configured PUBLIC_BASE_URL!
                    public_base = os.environ.get("PUBLIC_BASE_URL", "http://127.0.0.1:8765").rstrip("/")
                    qs_sup = f"?supersedes={urllib.parse.quote(str(supersedes_pid))}" if supersedes_pid else ""
                    upload_url = f"{public_base}/retake/{urllib.parse.quote(sid)}{qs_sup}"
                    res = vonage_send_retake_sms(to_num, missing or ["missing site photo"], upload_link=upload_url)
                    self._send_json({"sms": res})
                    return

                self.send_error(HTTPStatus.NOT_FOUND, "Not found")
            except ValueError as exc:
                if str(exc) == "PAYLOAD_TOO_LARGE":
                    self._send_json({"error": "Request payload exceeds 12 MB limit."}, 413)
                else:
                    self._send_json({"error": "Invalid JSON request body."}, 400)
            except KeyError:
                self._send_json({"error": "Requested resource not found."}, 404)
            except Exception:
                # Opus #5 fix: never leak raw internal trace/exception text to clients
                self._send_json({"error": "Internal server error."}, 500)

    return Handler


def main() -> None:
    ap = argparse.ArgumentParser(description="Run Reonic Site Visit Copilot unified engine server.")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()

    state = AppState()
    server = ThreadingHTTPServer((args.host, args.port), make_handler(state))
    server.daemon_threads = True
    print(f"Reonic Site Visit Copilot running at http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.server_close()


if __name__ == "__main__":
    main()
