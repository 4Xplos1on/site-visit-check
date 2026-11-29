"""Unified VisitState engine for the merged Reonic Site Visit Copilot (`explore/reonic`).

Implements all Council #19 + Astra M-0226 + Step 1 v5 + Truthful Hints state & safety invariants:
1. Monotonic `(visit_id, revision)` atomic commit guard (`commit_visit_result`): late/stale async model responses
   NEVER overwrite a newer retake, photo upload, or planner correction.
2. Explicit `supersedes_photo_id` replacement + `object_label` + idempotent `upload_id`: retaking meter A supersedes
   ONLY meter A without clobbering meter B or creating duplicates on interrupted ACKs.
3. Content-addressed `sha256` PhotoTriage cache: retaking 1 photo only calls Gemini once, not on untouched photos.
4. Human planner `overrides` ALWAYS survive re-analysis, photo uploads, retakes, and voice notes.
5. Audio recording consent (`consent_audio`) defaults strictly to False (§ 201 StGB + EU AI Act Art. 50);
   denying audio leaves photo-only capture, checklist fill, and `h360Offer` export 100% functional.
6. Dismissed/shown hint memory (`dismiss_hint`, `filter_hints_no_repeat`): never repeats a dismissed hint unless
   new evidence changes the underlying evidence signature (Step 1 v5 + Truthful Hints Rule 7).
7. Per-firm product sheet (`sample_firm_sheet.json`) with one-tap confirmed updates, undo, and hard guardrails:
   house facts NEVER modify the firm sheet; safety rules are permanently locked; logs store visit_id only (no PII / no rep scoring).
8. Strict stateless merge seam (`apply_listener_proposals`) verifying exact single-turn verbatim quotes,
   active (non-superseded) photo IDs, and object-referent matching before admitting any conflict.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import secrets
import sys
import threading
import uuid
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


FIRM_SHEET_PATH = Path(__file__).resolve().parent / "sample_firm_sheet.json"

# Opt-in visit persistence: when this env var names a directory (outside the repo), every visit is written there as
# one JSON file and loaded back on start, so an engine restart keeps visits. Unset = memory only, as before.
VISIT_STORE_DIR_ENV = "REONIC_VISIT_STORE_DIR"
_VISIT_FILE_FORMAT = 1
_SAFE_VISIT_FILE_RE = re.compile(r"^[A-Za-z0-9_-]{1,96}$")


def visit_store_dir_from_env() -> Optional[Path]:
    """The opt-in visit store dir, or None. Refuses a dir inside the repo: the files hold visit access tokens."""
    raw = str(os.environ.get(VISIT_STORE_DIR_ENV) or "").strip()
    if not raw:
        return None
    path = Path(raw).expanduser()
    repo_root = Path(__file__).resolve().parent.parent
    resolved = path.resolve()
    if resolved == repo_root or repo_root in resolved.parents:
        raise ValueError(f"{VISIT_STORE_DIR_ENV} must point outside the repo (visit files hold access tokens)")
    return path


def _persist_log(msg: str) -> None:
    """One short line on stderr. Callers pass file names only: never a token, transcript or other visit content."""
    try:
        print(f"[visit-store] {msg}", file=sys.stderr, flush=True)
    except Exception:
        pass


def compute_sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compute_sha256_file(path: Path) -> str:
    if not path.exists():
        return hashlib.sha256(path.name.encode("utf-8")).hexdigest()
    return compute_sha256_bytes(path.read_bytes())


def _normalize_transcript_segments_for_hash(transcript_or_segments: Any) -> List[Dict[str, Any]]:
    if isinstance(transcript_or_segments, dict):
        raw_segs = transcript_or_segments.get("segments") or []
    elif isinstance(transcript_or_segments, list):
        raw_segs = transcript_or_segments
    else:
        raw_segs = []
    return [
        {
            "turn_id": str(s.get("turn_id") or "") if isinstance(s, dict) else "",
            "speaker": str(s.get("speaker") or "") if isinstance(s, dict) else "",
            "timeSeconds": s.get("timeSeconds") if isinstance(s, dict) else None,
            "source": str(s.get("source") or "") if isinstance(s, dict) else "",
            "text": str(s.get("text") or "") if isinstance(s, dict) else str(s),
        }
        for s in raw_segs
    ]


def compute_segment_hashes(transcript_or_segments: Any) -> List[str]:
    """Per-segment canonical SHA-256 prefixes used for prefix-incremental extraction (M-0338)."""
    norm = _normalize_transcript_segments_for_hash(transcript_or_segments)
    return [
        compute_sha256_bytes(
            json.dumps(seg, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        )[:16]
        for seg in norm
    ]


def compute_transcript_sha256(transcript_or_segments: Any) -> str:
    """Canonical SHA-256 of transcript segments so any added, edited, or removed turn invalidates caches."""
    norm = _normalize_transcript_segments_for_hash(transcript_or_segments)
    payload = json.dumps(norm, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return compute_sha256_bytes(payload)


@dataclass
class PhotoRecord:
    photo_id: str
    file: str
    sha256: str
    status: str = "active"  # "active" | "superseded" | "queued_offline"
    supersedes_photo_id: Optional[str] = None
    object_label: str = "primary"
    upload_id: Optional[str] = None
    job_cache_key: str = "blind"
    triage_status: str = "not_checked"  # "checked" | "preliminary" | "not_checked"
    triage: Optional[Dict[str, Any]] = None
    preliminary_nudge: Optional[Dict[str, Any]] = None
    receipt_text: str = ""
    revision_added: int = 1
    client_quality: Optional[Dict[str, Any]] = None
    fingerprint: Optional[Dict[str, Any]] = None
    duplicate_count: int = 0
    recorded_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        # Keep snapshot_meta payloads compact by omitting raw 64-float luma vectors from JSON wire meta
        if isinstance(d.get("fingerprint"), dict):
            d["fingerprint"] = {
                k: v for k, v in d["fingerprint"].items() if k not in ("luma64", "center64")
            }
        return d

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "PhotoRecord":
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in known})


@dataclass
class VisitSession:
    visit_id: str
    firm_id: str = "sample_firm_01"
    access_token: str = field(default_factory=lambda: secrets.token_urlsafe(16))
    revision: int = 0
    ui_ack_revision: int = 0
    mode: str = "catalog"
    consent_audio: bool = False
    ai_disclosed: bool = True
    transcript: Dict[str, Any] = field(default_factory=lambda: {"meetingName": "Live Site Visit", "segments": []})
    transcript_revision: int = 0
    transcript_sha256: str = ""
    building_context: Optional[Dict[str, Any]] = None
    client_context_md: str = ""
    client_context_md_sha256: str = ""
    photo_records: Dict[str, PhotoRecord] = field(default_factory=dict)
    photo_order: List[str] = field(default_factory=list)
    upload_id_to_photo_id: Dict[str, str] = field(default_factory=dict)
    overrides: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    dismissed_hints: Dict[str, str] = field(default_factory=dict)  # hint_key -> evidence_sig dismissed against
    vibrated_hint_keys: List[str] = field(default_factory=list)
    prior_transcript_claims: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    prior_transcript_flags: List[Dict[str, Any]] = field(default_factory=list)
    prior_homeowner_followups: List[Dict[str, Any]] = field(default_factory=list)
    listener_discrepancies: List[Dict[str, Any]] = field(default_factory=list)
    dedup_stats: Dict[str, int] = field(
        default_factory=lambda: {
            "exact_saved": 0,
            "perceptual_saved": 0,
            "inflight_coalesced": 0,
            "live_gate_saved": 0,
            "total_saved_calls": 0,
        }
    )
    result: Optional[Dict[str, Any]] = None
    result_revision: int = 0

    def record_dedup_hit(self, matched_photo_id: Optional[str], reason: str) -> None:
        """Records a deduplicated capture so nothing disappears silently (Matej M-0885 #6)."""
        if matched_photo_id and matched_photo_id in self.photo_records and reason != "live_gate_duplicate":
            self.photo_records[matched_photo_id].duplicate_count += 1
        if reason == "exact_sha256":
            self.dedup_stats["exact_saved"] = self.dedup_stats.get("exact_saved", 0) + 1
        elif reason == "perceptual_burst_duplicate":
            self.dedup_stats["perceptual_saved"] = self.dedup_stats.get("perceptual_saved", 0) + 1
        elif reason == "inflight_coalesced":
            self.dedup_stats["inflight_coalesced"] = self.dedup_stats.get("inflight_coalesced", 0) + 1
        elif reason == "live_gate_duplicate":
            self.dedup_stats["live_gate_saved"] = self.dedup_stats.get("live_gate_saved", 0) + 1
        self.dedup_stats["total_saved_calls"] = (
            self.dedup_stats.get("exact_saved", 0)
            + self.dedup_stats.get("perceptual_saved", 0)
            + self.dedup_stats.get("inflight_coalesced", 0)
            + self.dedup_stats.get("live_gate_saved", 0)
        )

    def next_revision(self) -> int:
        self.revision += 1
        return self.revision

    def to_persist_dict(self) -> Dict[str, Any]:
        """Every dataclass field (token included), for the opt-in visit file. Plain JSON types only."""
        out: Dict[str, Any] = {f.name: getattr(self, f.name) for f in fields(self)}
        out["photo_records"] = {pid: rec.to_dict() for pid, rec in self.photo_records.items()}
        return out

    @classmethod
    def from_persist_dict(cls, d: Any) -> "VisitSession":
        if not isinstance(d, dict):
            raise ValueError("visit snapshot is not an object")
        visit_id = d.get("visit_id")
        token = d.get("access_token")
        if not isinstance(visit_id, str) or not visit_id or not isinstance(token, str) or not token:
            raise ValueError("visit snapshot lacks visit_id or access_token")
        if not isinstance(d.get("revision", 0), int):
            raise ValueError("visit snapshot revision is not an int")
        known = {f.name for f in fields(cls)}
        kwargs = {k: v for k, v in d.items() if k in known}
        recs = d.get("photo_records") or {}
        if not isinstance(recs, dict):
            raise ValueError("visit snapshot photo_records is not an object")
        kwargs["photo_records"] = {str(pid): PhotoRecord.from_dict(r) for pid, r in recs.items()}
        return cls(**kwargs)

    def sync_transcript_revision(self) -> Tuple[int, str]:
        """Track canonical transcript content hash and bump transcript_revision whenever segments change."""
        sha = compute_transcript_sha256(self.transcript)
        if sha != self.transcript_sha256:
            self.transcript_sha256 = sha
            self.transcript_revision += 1
        return self.transcript_revision, self.transcript_sha256

    def set_building_context(self, building_context: Optional[Dict[str, Any]]) -> int:
        """Attach or update read-only Scope 2 pre-visit building/floorplan/CRM priors."""
        from .building_context import normalize_building_context

        self.building_context = normalize_building_context(building_context)
        return self.next_revision()

    def set_client_context_md(self, md_text: Optional[str], *, bump_revision: bool = True) -> Tuple[bool, int]:
        """Idempotently parse and merge iOS `client_context_md` into Scope 2 `building_context`.

        Returns (changed, revision). Unchanged Markdown is a no-op with zero revision bump.
        """
        raw = str(md_text or "")
        norm_sha = hashlib.sha256(raw.strip().encode("utf-8")).hexdigest() if raw.strip() else ""
        if norm_sha == self.client_context_md_sha256:
            return False, self.revision

        from .building_context import merge_building_contexts, parse_client_context_md

        parsed = parse_client_context_md(raw)
        self.client_context_md = raw
        self.client_context_md_sha256 = norm_sha
        self.building_context = merge_building_contexts(self.building_context, parsed)
        if bump_revision:
            return True, self.next_revision()
        return True, self.revision

    def _purge_superseded_photo_artifacts(self, prior: PhotoRecord) -> None:
        """Retake ripple purge (Council #21 / Astra Q4): remove stale listener discrepancies and
        per-photo flags referencing a superseded photo without touching sibling objects (e.g. meter #2)."""
        pid = prior.photo_id
        pfile = prior.file
        if self.listener_discrepancies:
            kept_ld: List[Dict[str, Any]] = []
            for d in self.listener_discrepancies:
                pe = d.get("photo_evidence") or {}
                d_pid = pe.get("photo_id") or d.get("photo_id")
                d_file = pe.get("file") or d.get("photo_file")
                if (d_pid and str(d_pid) == pid) or (d_file and str(d_file) == pfile):
                    continue
                kept_ld.append(d)
            self.listener_discrepancies = kept_ld
        if self.result and isinstance(self.result.get("meta"), dict):
            raw_flags = self.result["meta"].get("raw_transcript_flags")
            if isinstance(raw_flags, list):
                pid_prefix = pid[:6]
                cleaned_rf: List[Dict[str, Any]] = []
                for rf in raw_flags:
                    if not isinstance(rf, dict):
                        continue
                    code = str(rf.get("code") or "")
                    if code == f"photo_transcript_conflict_{pid_prefix}":
                        continue
                    evs = rf.get("evidence") or []
                    if any(isinstance(e, dict) and e.get("type") == "photo" and e.get("file") == pfile for e in evs):
                        continue
                    cleaned_rf.append(rf)
                self.result["meta"]["raw_transcript_flags"] = cleaned_rf

    def active_records(self) -> List[PhotoRecord]:
        return [
            self.photo_records[pid]
            for pid in self.photo_order
            if pid in self.photo_records and self.photo_records[pid].status == "active"
        ]

    def active_photo_files(self) -> List[str]:
        return [rec.file for rec in self.active_records()]

    def find_record_by_file(self, filename: str) -> Optional[PhotoRecord]:
        for pid in reversed(self.photo_order):
            rec = self.photo_records.get(pid)
            if rec and rec.file == filename and rec.status == "active":
                return rec
        return None

    def find_record_by_upload_id(self, upload_id: Optional[str]) -> Optional[PhotoRecord]:
        if not upload_id:
            return None
        pid = self.upload_id_to_photo_id.get(upload_id)
        return self.photo_records.get(pid) if pid else None

    def add_photo(
        self,
        filename: str,
        sha256: str,
        supersedes_photo_id: Optional[str] = None,
        status: str = "active",
        triage_status: str = "not_checked",
        client_quality: Optional[Dict[str, Any]] = None,
        object_label: str = "primary",
        upload_id: Optional[str] = None,
        job_cache_key: str = "blind",
    ) -> PhotoRecord:
        # Idempotent client upload_id guard: interrupted ACK retry NEVER duplicates a photo!
        if upload_id:
            existing = self.find_record_by_upload_id(upload_id)
            if existing is not None:
                return existing

        rev = self.next_revision()
        # Explicit photo-ID superseding: marks ONLY the named prior photo superseded (NEVER clobbers another object/meter!)
        if supersedes_photo_id and supersedes_photo_id in self.photo_records:
            prior = self.photo_records[supersedes_photo_id]
            prior.status = "superseded"
            self._purge_superseded_photo_artifacts(prior)
            if object_label == "primary" and prior.object_label:
                object_label = prior.object_label
        elif supersedes_photo_id:
            prior = self.find_record_by_file(supersedes_photo_id)
            if prior is not None:
                prior.status = "superseded"
                self._purge_superseded_photo_artifacts(prior)
                supersedes_photo_id = prior.photo_id
                if object_label == "primary" and prior.object_label:
                    object_label = prior.object_label

        pid = f"ph_{uuid.uuid4().hex[:10]}"
        rec = PhotoRecord(
            photo_id=pid,
            file=filename,
            sha256=sha256,
            status=status,
            supersedes_photo_id=supersedes_photo_id,
            object_label=object_label or "primary",
            upload_id=upload_id,
            job_cache_key=job_cache_key or "blind",
            triage_status=triage_status,
            revision_added=rev,
            client_quality=client_quality,
        )
        self.photo_records[pid] = rec
        self.photo_order.append(pid)
        if upload_id:
            self.upload_id_to_photo_id[upload_id] = pid
        return rec

    def remove_photo_by_file(self, filename: str) -> bool:
        rec = self.find_record_by_file(filename)
        if rec is None:
            return False
        self.next_revision()
        rec.status = "superseded"
        self._purge_superseded_photo_artifacts(rec)
        return True

    def commit_visit_result(
        self,
        expected_revision: int,
        result: Dict[str, Any],
    ) -> Tuple[bool, str]:
        """Atomic final revision guard (Astra M-0226 #1):
        NEVER lets a slow/late in-flight pipeline response overwrite a newer retake, photo, or planner override."""
        if expected_revision != self.revision:
            return False, f"stale_revision_discarded (expected={expected_revision}, current={self.revision})"
        filtered = self.apply_hint_memory(result)
        self.result = filtered
        self.result_revision = expected_revision
        return True, "committed"

    def dismiss_hint(self, hint_key: str, evidence_sig: str = "") -> int:
        """Remember a dismissed hint so it never fires again unless new evidence changes its signature (Rule 7).
        Council #21 / Astra fix: bumps ONLY ui_ack_revision (NEVER evidence revision!), so tapping Dismiss
        never aborts an in-flight /api/analyze commit and never closes open planner blockers."""
        self.dismissed_hints[hint_key] = evidence_sig
        self.ui_ack_revision += 1
        if self.result is not None:
            self.result = self.apply_hint_memory(self.result)
        return self.revision

    def apply_hint_memory(self, result: Dict[str, Any]) -> Dict[str, Any]:
        """Suppress dismissed hints whose evidence signature has not changed, and enforce max-2 vibration budget."""
        out = dict(result)
        hints = list(out.get("on_site_hints") or [])
        kept: List[Dict[str, Any]] = []
        vibrated = set(self.vibrated_hint_keys)
        for h in hints:
            h_copy = dict(h)
            hk = str(h_copy.get("hint_key") or h_copy.get("silent_text") or "")
            ev_sig = str(h_copy.get("evidence_sig") or "")
            if hk and hk in self.dismissed_hints and self.dismissed_hints[hk] == ev_sig:
                continue
            # Tiered vibration budget: vibrate only for blocker_vibrate, at most 2 distinct alerts per visit, never twice!
            should_vib = bool(h_copy.get("vibrate")) and hk not in vibrated and len(vibrated) < 2
            h_copy["vibrate_now"] = should_vib
            if should_vib and hk:
                vibrated.add(hk)
                self.vibrated_hint_keys.append(hk)
            kept.append(h_copy)
        out["on_site_hints"] = kept
        # Privacy-safe lock-screen text (Step 1 v5 L163: NEVER show defect/contradiction text on lock screen!)
        cnt = len(kept)
        out["lock_screen_preview"] = (
            f"{cnt} item{'s' if cnt != 1 else ''} to check" if cnt > 0 else "No items to check"
        )
        return out

    def commit_async_photo_result(
        self,
        photo_id: str,
        expected_revision: int,
        *,
        triage: Optional[Dict[str, Any]] = None,
        preliminary_nudge: Optional[Dict[str, Any]] = None,
        receipt_text: Optional[str] = None,
        triage_status: str = "checked",
    ) -> Tuple[bool, str]:
        """Revision-safe async commit: discards stale results if photo was superseded or a newer revision won."""
        rec = self.photo_records.get(photo_id)
        if rec is None:
            return False, "unknown_photo_id"
        if rec.status == "superseded":
            return False, "stale_photo_superseded"
        if expected_revision < rec.revision_added:
            return False, "stale_revision"
        if triage is not None:
            rec.triage = triage
        if preliminary_nudge is not None:
            rec.preliminary_nudge = preliminary_nudge
        if receipt_text is not None:
            rec.receipt_text = receipt_text
        rec.triage_status = triage_status
        return True, "committed"

    def append_turn(
        self,
        text: str,
        *,
        source: str = "voice_note",
        speaker: Optional[str] = None,
        time_seconds: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Append a real transcript/voice turn WITHOUT fabricating timestamps or speaker labels."""
        self.next_revision()
        segs = self.transcript.setdefault("segments", [])
        turn = {
            "turn_id": f"t_{uuid.uuid4().hex[:8]}",
            "source": source,
            "speaker": speaker or ("Unknown speaker" if source == "voice_note" else "Speaker"),
            "timeSeconds": time_seconds,  # None when untimed voice memo (never fake last_t + 8!)
            "text": text.strip(),
            "recorded_at": datetime.now(timezone.utc).isoformat(),
        }
        segs.append(turn)
        self.sync_transcript_revision()
        return turn

    def apply_listener_proposals(
        self,
        proposals: Dict[str, Any],
        expected_revision: Optional[int] = None,
    ) -> Tuple[bool, Dict[str, Any]]:
        """Strict stateless merge seam for Matej's pure listener module (Astra M-0226 #7 + Truthful Hints Rule 1):
        - Checks monotonic revision safety.
        - Requires a NON-EMPTY verbatim quote matching ONE individual transcript turn (never joined whole transcript!).
        - Requires any referenced photo_id / photo_file to be ACTIVE (not superseded!).
        - Downgrades object-referent mismatches (e.g. main_meter photo vs attic_meter claim) to needs_confirmation."""
        if expected_revision is not None and expected_revision < self.revision:
            return False, {"reason": "stale_revision_discarded", "current_revision": self.revision}

        segs = list(self.transcript.get("segments") or [])
        seg_by_id = {str(s.get("turn_id")): s for s in segs if s.get("turn_id")}
        active_recs = self.active_records()
        active_by_id = {r.photo_id: r for r in active_recs}
        active_by_file = {r.file: r for r in active_recs}

        accepted_discs: List[Dict[str, Any]] = []
        rejected_quotes = 0
        rejected_inactive_photos = 0
        downgraded_object_mismatch = 0

        for d in proposals.get("active_discrepancies") or []:
            if not isinstance(d, dict):
                continue
            ce = d.get("claim_evidence") or {}
            quote = str(ce.get("quote") or "").strip()
            # Rule 1 + Astra #7 + Opus #6: require >= 8 chars & whole-word verbatim match in ONE segment!
            if len(quote) < 8:
                rejected_quotes += 1
                continue
            q_pat = re.compile(r"(?<!\w)" + re.escape(quote) + r"(?!\w)", flags=re.IGNORECASE)
            turn_id = ce.get("turn_id") or ce.get("line_id")
            matched_seg = None
            if turn_id and str(turn_id) in seg_by_id:
                cand = seg_by_id[str(turn_id)]
                if q_pat.search(str(cand.get("text") or "")):
                    matched_seg = cand
            else:
                for cand in segs:
                    if q_pat.search(str(cand.get("text") or "")):
                        matched_seg = cand
                        break
            if matched_seg is None:
                rejected_quotes += 1
                continue

            # Require referenced photo to be ACTIVE (non-superseded!)
            pe = d.get("photo_evidence") or {}
            ref_pid = pe.get("photo_id") or d.get("photo_id")
            ref_file = pe.get("file") or d.get("photo_file")
            matched_photo = None
            if ref_pid:
                matched_photo = active_by_id.get(str(ref_pid))
                if matched_photo is None:
                    rejected_inactive_photos += 1
                    continue
            elif ref_file:
                matched_photo = active_by_file.get(str(ref_file))
                if matched_photo is None:
                    rejected_inactive_photos += 1
                    continue

            d_clean = dict(d)
            d_clean["verified_turn_id"] = matched_seg.get("turn_id")
            # Object-referent check: if speech & photo name different objects (e.g. attic_meter vs main_meter), ask confirmation!
            claim_obj = str(ce.get("object_ref") or d.get("object_ref") or "").strip().lower()
            photo_obj = (matched_photo.object_label or "").strip().lower() if matched_photo else ""
            if claim_obj and photo_obj and photo_obj != "primary" and claim_obj != photo_obj:
                d_clean["status"] = "needs_confirmation"
                d_clean["mismatch_note"] = (
                    f"Photo refers to '{photo_obj}' while spoken claim refers to '{claim_obj}': confirm if same object."
                )
                downgraded_object_mismatch += 1
            accepted_discs.append(d_clean)

        # Semantic-key merge (Council #21): preserve existing active discrepancies on other objects/topics,
        # while pruning any stale entries referencing now-superseded photos.
        def _disc_key(item: Dict[str, Any]) -> Tuple[str, str, str]:
            pe_i = item.get("photo_evidence") or {}
            p_anchor = str(pe_i.get("photo_id") or item.get("photo_id") or pe_i.get("file") or item.get("photo_file") or "")
            return (
                str(item.get("code") or item.get("discrepancy_type") or item.get("topic") or "listener"),
                str(item.get("target_item_id") or ""),
                p_anchor,
            )

        replace_all = bool(proposals.get("replace_all", False))
        prev_snapshot = copy.deepcopy(self.listener_discrepancies)
        if replace_all:
            merged_discs = accepted_discs
        else:
            merged_by_key: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
            for old_d in self.listener_discrepancies:
                pe_o = old_d.get("photo_evidence") or {}
                o_pid = pe_o.get("photo_id") or old_d.get("photo_id")
                o_file = pe_o.get("file") or old_d.get("photo_file")
                if o_pid and str(o_pid) not in active_by_id:
                    continue
                if o_file and str(o_file) not in active_by_file:
                    continue
                ce_o = old_d.get("claim_evidence") or {}
                o_quote = str(ce_o.get("quote") or "").strip()
                if o_quote:
                    oq_pat = re.compile(r"(?<!\w)" + re.escape(o_quote) + r"(?!\w)", flags=re.IGNORECASE)
                    if not any(oq_pat.search(str(s.get("text") or "")) for s in segs):
                        continue
                merged_by_key[_disc_key(old_d)] = old_d
            for new_d in accepted_discs:
                merged_by_key[_disc_key(new_d)] = new_d
            merged_discs = list(merged_by_key.values())

        self.listener_discrepancies = merged_discs
        if self.listener_discrepancies != prev_snapshot:
            self.next_revision()
        return True, {
            "accepted_discrepancies": len(accepted_discs),
            "total_active_discrepancies": len(self.listener_discrepancies),
            "rejected_unfaithful_quotes": rejected_quotes,
            "rejected_inactive_photos": rejected_inactive_photos,
            "downgraded_object_mismatch": downgraded_object_mismatch,
            "revision": self.revision,
        }

    def snapshot_meta(self, *, include_access_token: bool = False) -> Dict[str, Any]:
        meta: Dict[str, Any] = {
            "visit_id": self.visit_id,
            "firm_id": self.firm_id,
            "revision": self.revision,
            "ui_ack_revision": self.ui_ack_revision,
            "result_revision": self.result_revision,
            "transcript_revision": self.transcript_revision,
            "transcript_sha256": self.transcript_sha256[:12] if self.transcript_sha256 else "",
            "consent_audio": self.consent_audio,
            "ai_disclosed": self.ai_disclosed,
            "has_building_context": self.building_context is not None,
            "has_client_context_md": bool(
                self.building_context
                and (self.building_context.get("crm_prior") or {}).get("client_context_sections")
            ),
            "active_photos": [r.to_dict() for r in self.active_records()],
            "superseded_photo_count": sum(1 for r in self.photo_records.values() if r.status == "superseded"),
            "queued_offline_count": sum(1 for r in self.photo_records.values() if r.status == "queued_offline"),
            "override_count": len(self.overrides),
            "dismissed_hint_count": len(self.dismissed_hints),
            "dedup_stats": dict(self.dedup_stats),
            "dedup_dropped_count": sum(r.duplicate_count for r in self.active_records()),
        }
        if include_access_token:
            meta["access_token"] = self.access_token
        return meta


def _load_default_firm_sheet() -> Dict[str, Any]:
    if FIRM_SHEET_PATH.exists():
        return json.loads(FIRM_SHEET_PATH.read_text(encoding="utf-8"))
    return {
        "firm_id": "sample_firm_01",
        "firm_label": "Sample Installer Firm (Demo Product Sheet)",
        "is_sample_demo_data": True,
        "specs": {
            "buffer_tank_min_ceiling_cm": {"label": "Min ceiling height (cm)", "value": 196, "unit": "cm", "editable_by_firm": True},
            "min_doorway_width_cm": {"label": "Min doorway width (cm)", "value": 74, "unit": "cm", "editable_by_firm": True},
        },
        "safety_locked_rules": ["closed_cover_no_open", "cannot_tell_no_guess", "audio_consent_required"],
        "house_fact_keywords": ["cellar_height", "doorway_width", "narrow_passage", "meter_reading", "tile_type"],
    }


# Strict typed numeric bounds & Scope 0 safety floors for editable firm product specs (Council #21)
FIRM_SPEC_BOUNDS: Dict[str, Tuple[int, int]] = {
    "min_doorway_width_cm": (55, 150),
    "buffer_tank_min_ceiling_cm": (150, 320),
    "buffer_tank_standard_height_cm": (120, 280),
    "battery_min_wall_clearance_cm": (20, 200),
}

_HOUSE_REASON_RE = re.compile(
    r"\b(?:this\s+house|this\s+cellar|this\s+basement|this\s+visit|house\s*#\d+|customer(?:'s)?\s+cellar|homeowner(?:'s)?\s+door)\b",
    re.IGNORECASE,
)


class VisitStateStore:
    """Thread-safe VisitState registry + sha256 triage cache + project-scoped correction log + multi-tenant firm sheets."""

    def __init__(self, persist_dir: Optional[Path] = None) -> None:
        self._lock = threading.RLock()
        self.sessions: Dict[str, VisitSession] = {}
        self.inflight_uploads: Dict[Tuple[str, str, str, str], threading.Event] = {}
        self.triage_cache_by_sha256: Dict[str, Dict[str, Any]] = {}
        self.transcript_cache_by_key: Dict[str, Dict[str, Any]] = {}
        self.listener_transcript_cache_by_key: Dict[str, Dict[str, Any]] = {}
        self.last_transcript_seg_hashes_by_scope: Dict[str, List[str]] = {}
        self.last_listener_seg_hashes_by_scope: Dict[str, List[str]] = {}
        self.speaker_roles_by_session: Dict[str, Dict[str, str]] = {}
        self.correction_log: List[Dict[str, Any]] = []
        default_sheet = _load_default_firm_sheet()
        default_fid = str(default_sheet.get("firm_id") or "sample_firm_01")
        self._default_firm_id = default_fid
        self.firm_sheets: Dict[str, Dict[str, Any]] = {default_fid: default_sheet}
        self.firm_sheet_changes: List[Dict[str, Any]] = []
        # Opt-in persistence (None = memory only). Last written content hash per visit skips identical rewrites.
        self.persist_dir: Optional[Path] = None
        self._persisted_sha: Dict[str, str] = {}
        if persist_dir is not None:
            self.persist_dir = Path(persist_dir)
            self.persist_dir.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(self.persist_dir, 0o700)
            except OSError:
                pass
            self._load_persisted_visits()

    # ---- opt-in visit persistence (REONIC_VISIT_STORE_DIR) ------------------------------------------------------
    def _visit_file(self, visit_id: str) -> Path:
        assert self.persist_dir is not None
        if _SAFE_VISIT_FILE_RE.match(visit_id):
            name = visit_id
        else:
            name = "v_" + compute_sha256_bytes(visit_id.encode("utf-8"))[:40]
        return self.persist_dir / f"{name}.json"

    def persist_visit(self, visit_id: str) -> bool:
        """Write one visit to its file (temp file, then os.replace) when persistence is on. Never raises.

        Serialises and writes under the store lock, so the file always holds one consistent, newest snapshot.
        """
        if self.persist_dir is None or not visit_id:
            return False
        with self._lock:
            sess = self.sessions.get(visit_id)
            if sess is None:
                return False
            path = self._visit_file(visit_id)
            try:
                payload = {
                    "format": _VISIT_FILE_FORMAT,
                    "session": sess.to_persist_dict(),
                    "speaker_roles": dict(self.speaker_roles_by_session.get(visit_id) or {}),
                    "corrections": [c for c in self.correction_log if c.get("visit_id") == visit_id],
                }
                raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
            except (TypeError, ValueError):
                _persist_log(f"snapshot not saved, state not serialisable: {path.name}")
                return False
            sha = compute_sha256_bytes(raw)
            if self._persisted_sha.get(visit_id) == sha:
                return True
            tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
            try:
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
                fd = os.open(str(tmp), flags, 0o600)
                with os.fdopen(fd, "wb") as fh:
                    fh.write(raw)
                try:
                    os.chmod(tmp, 0o600)
                except OSError:
                    pass
                os.replace(tmp, path)
                self._persisted_sha[visit_id] = sha
                return True
            except OSError as exc:
                _persist_log(f"snapshot not saved ({type(exc).__name__}): {path.name}")
                try:
                    tmp.unlink()
                except OSError:
                    pass
                return False

    def delete_visit_file(self, visit_id: str) -> None:
        if self.persist_dir is None or not visit_id:
            return
        with self._lock:
            self._persisted_sha.pop(visit_id, None)
            path = self._visit_file(visit_id)
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                _persist_log(f"visit file not deleted ({type(exc).__name__}): {path.name}")

    def _load_persisted_visits(self) -> None:
        assert self.persist_dir is not None
        loaded = 0
        for path in sorted(self.persist_dir.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(data, dict) or data.get("format") != _VISIT_FILE_FORMAT:
                    raise ValueError("unknown visit file format")
                sess = VisitSession.from_persist_dict(data.get("session"))
                roles = data.get("speaker_roles") or {}
                corrections = data.get("corrections") or []
                if not isinstance(roles, dict) or not isinstance(corrections, list):
                    raise ValueError("bad side tables")
            except Exception:
                _persist_log(f"skipped unreadable visit file: {path.name}")
                continue
            with self._lock:
                self.sessions[sess.visit_id] = sess
                self._get_or_init_firm_sheet_unlocked(sess.firm_id)
                if roles:
                    self.speaker_roles_by_session[sess.visit_id] = {str(k): str(v) for k, v in roles.items()}
                known_ids = {c.get("id") for c in self.correction_log}
                self.correction_log.extend(
                    c for c in corrections if isinstance(c, dict) and c.get("id") not in known_ids
                )
            loaded += 1
        if loaded:
            _persist_log(f"loaded {loaded} visit file(s)")

    @property
    def firm_sheet(self) -> Dict[str, Any]:
        return self.firm_sheets[self._default_firm_id]

    @firm_sheet.setter
    def firm_sheet(self, value: Dict[str, Any]) -> None:
        self.firm_sheets[self._default_firm_id] = value

    def _get_or_init_firm_sheet_unlocked(self, firm_id: Optional[str] = None) -> Dict[str, Any]:
        fid = str(firm_id or self._default_firm_id).strip() or self._default_firm_id
        if fid not in self.firm_sheets:
            sheet = _load_default_firm_sheet()
            sheet["firm_id"] = fid
            self.firm_sheets[fid] = sheet
        return self.firm_sheets[fid]

    def get(self, visit_id: str) -> Optional[VisitSession]:
        with self._lock:
            return self.sessions.get(visit_id)

    def get_or_create(self, visit_id: str, mode: str = "catalog", firm_id: str = "sample_firm_01") -> VisitSession:
        with self._lock:
            sess = self.sessions.get(visit_id)
            if sess is None:
                sess = VisitSession(visit_id=visit_id, mode=mode, firm_id=firm_id)
                self.sessions[visit_id] = sess
                self._get_or_init_firm_sheet_unlocked(firm_id)
            return sess

    def get_cached_triage(
        self,
        sha256: str,
        tier: str = "full",
        *,
        firm_id: str = "default",
        extractor_version: str = "v2_blind",
    ) -> Optional[Dict[str, Any]]:
        """Blind perception cache keyed by (firm_id, tier, extractor_version, sha256) so pixel observations
        never leak across tenants, prompt versions, or speech/CRM stories (Astra Q2 + Sol #5)."""
        key = f"{firm_id}:{tier}:{extractor_version}:{sha256}"
        with self._lock:
            v = self.triage_cache_by_sha256.get(key)
            if v is None and firm_id == "default" and extractor_version == "v2_blind":
                v = self.triage_cache_by_sha256.get(f"{tier}:{sha256}")
            return copy.deepcopy(v) if v is not None else None

    def put_cached_triage(
        self,
        sha256: str,
        triage_dict: Dict[str, Any],
        tier: str = "full",
        *,
        firm_id: str = "default",
        extractor_version: str = "v2_blind",
    ) -> None:
        key = f"{firm_id}:{tier}:{extractor_version}:{sha256}"
        with self._lock:
            self.triage_cache_by_sha256[key] = copy.deepcopy(triage_dict)

    def get_cached_transcript_extract(self, cache_key: str) -> Optional[Dict[str, Any]]:
        """Return deep-copied cached Stage 3 transcript extraction keyed by transcript hash + schema/model."""
        with self._lock:
            entry = self.transcript_cache_by_key.get(cache_key)
            if entry is None:
                return None
            payload = entry.get("payload") if ("payload" in entry and "seg_hashes" in entry) else entry
            return copy.deepcopy(payload)

    def put_cached_transcript_extract(
        self,
        cache_key: str,
        payload: Dict[str, Any],
        seg_hashes: Optional[List[str]] = None,
        *,
        scope_prefix: Optional[str] = None,
        session_id: Optional[str] = None,
    ) -> None:
        hashes_copy = list(seg_hashes) if seg_hashes is not None else []
        eff_scope = scope_prefix or (cache_key.rsplit(":", 1)[0] if ":" in cache_key else cache_key)
        track_key = f"{eff_scope}::{session_id or ''}"
        with self._lock:
            self.transcript_cache_by_key[cache_key] = {
                "seg_hashes": hashes_copy,
                "payload": copy.deepcopy(payload),
            }
            if hashes_copy:
                self.last_transcript_seg_hashes_by_scope[track_key] = hashes_copy

    def find_longest_transcript_prefix(
        self,
        scope_prefix: str,
        seg_hashes: List[str],
        *,
        session_id: Optional[str] = None,
    ) -> Optional[Tuple[int, Dict[str, Any]]]:
        """Find longest cached Stage 3 prefix matching seg_hashes[:m] for append-only incremental extraction.
        Compares against the session's last analyzed revision before permitting delta extraction so editing an
        earlier segment in [A, B, C] -> [A, B', C] NEVER silently reuses [A] as a delta base."""
        if not seg_hashes:
            return None
        prefix = f"{scope_prefix}:"
        track_key = f"{scope_prefix}::{session_id or ''}"
        n = len(seg_hashes)
        best_len = 0
        best_payload: Optional[Dict[str, Any]] = None
        with self._lock:
            prev_hashes = self.last_transcript_seg_hashes_by_scope.get(track_key)
            if prev_hashes:
                p_len = len(prev_hashes)
                if n <= p_len or seg_hashes[:p_len] != prev_hashes:
                    return None
            for k, entry in self.transcript_cache_by_key.items():
                if not k.startswith(prefix):
                    continue
                eh = entry.get("seg_hashes") or []
                m = len(eh)
                if m > best_len and m < n and seg_hashes[:m] == eh:
                    best_len = m
                    best_payload = entry.get("payload")
        if best_payload is not None:
            return best_len, copy.deepcopy(best_payload)
        return None

    def get_cached_listener_extract(self, cache_key: str) -> Optional[Dict[str, Any]]:
        """Return deep-copied cached listener transcript state keyed by transcript hash + llm mode."""
        with self._lock:
            entry = self.listener_transcript_cache_by_key.get(cache_key)
            if entry is None:
                return None
            payload = entry.get("payload") if ("payload" in entry and "seg_hashes" in entry) else entry
            return copy.deepcopy(payload)

    def put_cached_listener_extract(
        self,
        cache_key: str,
        payload: Dict[str, Any],
        seg_hashes: Optional[List[str]] = None,
        *,
        scope_prefix: Optional[str] = None,
        session_id: Optional[str] = None,
    ) -> None:
        hashes_copy = list(seg_hashes) if seg_hashes is not None else []
        eff_scope = scope_prefix or (cache_key.rsplit(":", 1)[0] if ":" in cache_key else cache_key)
        track_key = f"{eff_scope}::{session_id or ''}"
        with self._lock:
            self.listener_transcript_cache_by_key[cache_key] = {
                "seg_hashes": hashes_copy,
                "payload": copy.deepcopy(payload),
            }
            if hashes_copy:
                self.last_listener_seg_hashes_by_scope[track_key] = hashes_copy

    def find_longest_listener_prefix(
        self,
        scope_prefix: str,
        seg_hashes: List[str],
        *,
        session_id: Optional[str] = None,
    ) -> Optional[Tuple[int, Dict[str, Any]]]:
        """Find longest cached listener prefix matching seg_hashes[:m] for append-only incremental extraction.
        Compares against the session's last analyzed revision so editing an earlier segment forces full_extract."""
        if not seg_hashes:
            return None
        prefix = f"{scope_prefix}:"
        track_key = f"{scope_prefix}::{session_id or ''}"
        n = len(seg_hashes)
        best_len = 0
        best_payload: Optional[Dict[str, Any]] = None
        with self._lock:
            prev_hashes = self.last_listener_seg_hashes_by_scope.get(track_key)
            if prev_hashes:
                p_len = len(prev_hashes)
                if n <= p_len or seg_hashes[:p_len] != prev_hashes:
                    return None
            for k, entry in self.listener_transcript_cache_by_key.items():
                if not k.startswith(prefix):
                    continue
                eh = entry.get("seg_hashes") or []
                m = len(eh)
                if m > best_len and m < n and seg_hashes[:m] == eh:
                    best_len = m
                    best_payload = entry.get("payload")
        if best_payload is not None:
            return best_len, copy.deepcopy(best_payload)
        return None

    def get_cached_speaker_roles(self, session_id: Optional[str]) -> Dict[str, str]:
        """Return cached raw-speaker-label -> role map for a visit session."""
        if not session_id:
            return {}
        with self._lock:
            return dict(self.speaker_roles_by_session.get(session_id) or {})

    def put_cached_speaker_roles(self, session_id: Optional[str], roles: Optional[Dict[str, str]]) -> None:
        """Cache verified raw-speaker-label -> role mappings for a visit session."""
        if not session_id or not roles:
            return
        clean = {
            str(k).strip(): str(v).strip().lower()
            for k, v in roles.items()
            if str(k).strip() and str(v).strip().lower() in ("installer", "homeowner", "video_or_other")
        }
        if not clean:
            return
        with self._lock:
            cur = self.speaker_roles_by_session.setdefault(session_id, {})
            cur.update(clean)

    def reset_session(self, visit_id: str) -> bool:
        suffix = f"::{visit_id}"
        with self._lock:
            for k in [k for k in self.last_transcript_seg_hashes_by_scope if k.endswith(suffix)]:
                self.last_transcript_seg_hashes_by_scope.pop(k, None)
            for k in [k for k in self.last_listener_seg_hashes_by_scope if k.endswith(suffix)]:
                self.last_listener_seg_hashes_by_scope.pop(k, None)
            self.speaker_roles_by_session.pop(visit_id, None)
            self.delete_visit_file(visit_id)
            return self.sessions.pop(visit_id, None) is not None

    def get_firm_thresholds(self, firm_id: Optional[str] = None) -> Dict[str, int]:
        """Return all active firm numeric thresholds used by constraints.py (multi-tenant safe)."""
        with self._lock:
            sheet = self._get_or_init_firm_sheet_unlocked(firm_id)
            specs = sheet.get("specs") or {}
            return {
                "min_doorway_width_cm": int((specs.get("min_doorway_width_cm") or {}).get("value", 74)),
                "buffer_tank_min_ceiling_cm": int((specs.get("buffer_tank_min_ceiling_cm") or {}).get("value", 196)),
                "buffer_tank_standard_height_cm": int((specs.get("buffer_tank_standard_height_cm") or {}).get("value", 210)),
                "battery_min_wall_clearance_cm": int((specs.get("battery_min_wall_clearance_cm") or {}).get("value", 50)),
            }

    def get_firm_sheet_snapshot(self, firm_id: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            sheet = self._get_or_init_firm_sheet_unlocked(firm_id)
            fid = str(sheet.get("firm_id") or self._default_firm_id)
            return {
                "firm_sheet": copy.deepcopy(sheet),
                "change_history": [c for c in self.firm_sheet_changes if c.get("firm_id", self._default_firm_id) == fid],
            }

    def apply_firm_spec_update(
        self,
        spec_key: str,
        new_value: Any,
        visit_id: str,
        reason: str = "",
        confirmed: bool = False,
        firm_id: Optional[str] = None,
    ) -> Tuple[bool, Dict[str, Any]]:
        """One-tap firm knowledge update with hard Scope 1 anti-poisoning guardrails (Step 1 v5 + Council #21):
        - Requires explicit confirmed=True (never silently updates firm sheet from a visit edit!).
        - Rejects safety-locked rules permanently.
        - Rejects house-specific facts (both key-channel and value/reason-channel poisoning!).
        - Enforces strict integer types and physical safety bounds [min, max] (zero int() DoS).
        - Partitioned by firm_id with replay-safe reversible undo."""
        with self._lock:
            sheet = self._get_or_init_firm_sheet_unlocked(firm_id)
            fid = str(sheet.get("firm_id") or self._default_firm_id)
            key_low = str(spec_key or "").strip().lower()
            if not confirmed:
                return False, {"error": "Explicit one-tap confirmation required (confirmed=True) to modify firm sheet."}
            locked = {str(r).lower() for r in (sheet.get("safety_locked_rules") or [])}
            if key_low in locked or any(lk in key_low for lk in ("sealed", "cover", "consent", "safety", "asbestos", "kfw", "signature", "cannot_tell")):
                return False, {"error": "Safety and legal rules are locked and cannot be modified by firm corrections.", "code": "safety_rule_locked"}
            house_kws = [str(k).lower() for k in (sheet.get("house_fact_keywords") or [])]
            specs = sheet.get("specs") or {}
            if spec_key not in specs:
                if any(hk in key_low for hk in house_kws) or "-" in key_low:
                    return False, {"error": "House-specific visit facts never modify the firm's product sheet.", "code": "house_fact_cannot_modify_firm_sheet"}
                return False, {"error": f"Unknown firm product spec key '{spec_key}'.", "code": "unknown_spec_key"}
            spec = specs[spec_key]
            if not spec.get("editable_by_firm", False):
                return False, {"error": f"Spec '{spec_key}' is read-only.", "code": "spec_read_only"}
            if reason and _HOUSE_REASON_RE.search(reason):
                return False, {
                    "error": "House-specific measurements or visit quirks cannot be applied as firm-wide product specs.",
                    "code": "house_fact_cannot_modify_firm_sheet",
                }
            # Strict typed bounds enforcement (prevents non-numeric '200 cm' HTTP 500 DoS & safety-floor bypass!)
            if spec_key in FIRM_SPEC_BOUNDS:
                lo, hi = FIRM_SPEC_BOUNDS[spec_key]
                if isinstance(new_value, bool) or not isinstance(new_value, (int, float)):
                    return False, {
                        "error": f"Spec '{spec_key}' requires an integer value in [{lo}, {hi}] cm.",
                        "code": "rejected_invalid_bounds",
                    }
                if isinstance(new_value, float) and not new_value.is_integer():
                    return False, {
                        "error": f"Spec '{spec_key}' requires a whole centimetre integer in [{lo}, {hi}] cm.",
                        "code": "rejected_invalid_bounds",
                    }
                iv = int(new_value)
                if iv < lo or iv > hi:
                    return False, {
                        "error": f"Spec '{spec_key}' value {iv} is outside safe physical bounds [{lo}, {hi}] cm.",
                        "code": "rejected_invalid_bounds",
                    }
                new_value = iv

            old_value = spec.get("value")
            spec["value"] = new_value
            change = {
                "change_id": f"fchg_{uuid.uuid4().hex[:8]}",
                "ts": datetime.now(timezone.utc).isoformat(),
                "firm_id": fid,
                "visit_id": visit_id,
                "spec_key": spec_key,
                "old_value": old_value,
                "new_value": new_value,
                "reason": reason,
                "undone": False,
            }
            self.firm_sheet_changes.append(change)
            return True, {"change": change, "firm_sheet": copy.deepcopy(sheet)}

    def undo_firm_spec_update(self, change_id: str) -> Tuple[bool, Dict[str, Any]]:
        """Replay-safe undo: marks target change undone and replays remaining active changes from base defaults
        so out-of-order (non-LIFO) undos NEVER corrupt current spec values."""
        with self._lock:
            target = next((c for c in reversed(self.firm_sheet_changes) if c["change_id"] == change_id and not c["undone"]), None)
            if target is None:
                return False, {"error": f"Active firm change '{change_id}' not found."}
            fid = str(target.get("firm_id") or self._default_firm_id)
            target["undone"] = True
            target["undone_at"] = datetime.now(timezone.utc).isoformat()

            # Deterministically replay remaining active changes for this firm from clean defaults
            rebuilt = _load_default_firm_sheet()
            rebuilt["firm_id"] = fid
            rebuilt_specs = rebuilt.get("specs") or {}
            for chg in self.firm_sheet_changes:
                if chg.get("firm_id", self._default_firm_id) == fid and not chg.get("undone"):
                    sk = chg.get("spec_key")
                    if sk in rebuilt_specs:
                        rebuilt_specs[sk]["value"] = chg.get("new_value")
            self.firm_sheets[fid] = rebuilt
            return True, {"undone_change": target, "firm_sheet": copy.deepcopy(rebuilt)}

    def record_correction(
        self,
        firm_id: str,
        visit_id: str,
        item_id: str,
        proposed_value: Any,
        corrected_value: Any,
        note: str = "",
        scope: str = "this_visit",
    ) -> Dict[str, Any]:
        """Store project-scoped proposed -> corrected pair (Step 1 v5: NO homeowner PII, NO salesperson IDs!)."""
        entry = {
            "id": f"corr_{uuid.uuid4().hex[:8]}",
            "ts": datetime.now(timezone.utc).isoformat(),
            "firm_id": firm_id,
            "visit_id": visit_id,
            "item_id": item_id,
            "proposed_value": proposed_value,
            "corrected_value": corrected_value,
            "note": note,
            "scope": scope,
            "is_regression_test_candidate": True,
        }
        with self._lock:
            self.correction_log.append(entry)
        return entry
