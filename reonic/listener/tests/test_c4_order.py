"""Frozen offline tests for C4 hot-water said-vs-seen call-order stability (goals/reonic-c4-order.md).

Committed BEFORE the fix so every requirement is locked in advance:
1. Speech-after-photos (app call order: /api/upload-photo, then line-by-line /api/analyze with
   replace_transcript=True and check_stage="mid_visit", then "Before you leave"):
   - Even when the CLAGE photo check returns coarse `component_scope="hot_water_tank"` alongside
     CLAGE / electric instantaneous water heater cues, the hot-water claim arriving after the photo
     raises `listener_hot_water_tank_mismatch` in the fast reply, survives background delta,
     survives the next mid-visit sync, and survives the departure leave check (with cached listener
     state so departure does not re-extract from scratch).
2. Speech-first (app call order: line-by-line /api/analyze mid_visit, then /api/upload-photo):
   - Incremental mid-visit syncs persist listener transcript state so uploading the CLAGE photo
     raises `listener_hot_water_tank_mismatch` immediately on the photo-upload response.
3. Extraction & single-speaker resilience:
   - Generic single-channel `"Speaker"` labels are never globally locked to `"installer"`.
   - When the smaller listener model omits an explicit non-question, non-installer hot-water claim
     (both directions: tank said vs CLAGE seen, and under-sink heater said vs storage tank seen),
     the deterministic fallback still extracts it cleanly.
4. Matching-quiet & safety invariants:
   - `"Just a small instant heater."` against the CLAGE photo stays quiet even when
     `component_scope="hot_water_tank"` is returned.
   - Questions, installer turns, and future-wish sentences stay quiet.
   - A genuine hot-water storage tank photo still flags against an under-sink heater claim.
   - Uploading a later `indoor_hp_location` photo (`hot_water_tank_visible="unknown"`) does not
     clobber an earlier CLAGE photo's hot-water observation.
5. No `line_id` collision between `RECENT CONTEXT` and `TARGET LINES` on unturned segments, and
   `normalized` dict tolerance when `normalized_json` is omitted.

Run:
    python -m unittest reonic.listener.tests.test_c4_order -v
"""
from __future__ import annotations

import base64
import io
import json
import re
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import patch

from PIL import Image

from reonic import demo_server
from reonic.demo_server import AppState, make_handler
from reonic.listener.adapter import build_incremental_listener_proposals
from reonic.listener.claims import infer_speaker_roles_offline, sanitize_extraction_result
from reonic.visit_state import VisitSession


def _make_dummy_jpeg_data_url(seed: int = 1) -> str:
    im = Image.new("RGB", (128, 96), color=((seed * 37) % 255, (seed * 73) % 255, (seed * 19) % 255))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=85)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _http_json(
    base_url: str,
    path: str,
    *,
    method: str = "POST",
    payload: Optional[Dict[str, Any]] = None,
    token: str = "",
    timeout: float = 20.0,
) -> Tuple[int, Dict[str, Any], float]:
    headers: Dict[str, str] = {}
    if token:
        headers["X-Visit-Token"] = token
    data: Optional[bytes] = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(base_url + path, data=data, headers=headers, method=method)
    t0 = time.monotonic()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = json.loads(resp.read().decode("utf-8"))
        return resp.status, body, time.monotonic() - t0


def _clage_nudge(*, component_scope: str = "hot_water_tank") -> Dict[str, Any]:
    """Exact live fast_nudge shape seen on CLAGE uploads (including coarse hot_water_tank scope)."""
    return {
        "status": "ok",
        "category": "heating",
        "capture_medium": "installed_physical_hardware",
        "component_scope": component_scope,
        "detail_visibility": "visible",
        "receipt_label": "electric water heater",
        "receipt_text": "Checked: shows electric water heater (visible)",
        "silent_hint": "Electric instantaneous water heater on tiled wall.",
        "replacement_likely": "not_applicable",
        "manufacturer": "CLAGE",
        "heater_model": None,
        "heater_fuel": "electric",
        "bounding_boxes": [
            {"label": "electric water heater", "box_2d": [180, 300, 620, 700], "severity": "info"}
        ],
        "hazards": [],
        "quality_issues": [],
        "confidence": 0.9,
        "confidence_basis": ["detail_visible", "status_ok"],
        "needs_planner_confirm": False,
    }


def _storage_tank_nudge() -> Dict[str, Any]:
    return {
        "status": "ok",
        "category": "heating",
        "capture_medium": "installed_physical_hardware",
        "component_scope": "hot_water_tank",
        "detail_visibility": "visible",
        "receipt_label": "hot water tank",
        "receipt_text": "Checked: shows boiler and 300 l hot water tank (visible)",
        "silent_hint": "Gas boiler and floor-standing 300 l hot water storage tank visible.",
        "replacement_likely": "not_applicable",
        "manufacturer": "Viessmann",
        "heater_model": None,
        "heater_fuel": "gas",
        "bounding_boxes": [
            {"label": "hot water tank", "box_2d": [150, 450, 850, 820], "severity": "info"}
        ],
        "hazards": [],
        "quality_issues": [],
        "confidence": 0.9,
        "confidence_basis": ["detail_visible", "status_ok"],
        "needs_planner_confirm": False,
    }


def _indoor_hp_wall_nudge() -> Dict[str, Any]:
    return {
        "status": "ok",
        "category": "indoor_hp_location",
        "capture_medium": "installed_physical_hardware",
        "component_scope": "whole_asset",
        "detail_visibility": "visible",
        "receipt_label": "indoor heat pump location",
        "receipt_text": "Checked: shows indoor heat pump location (visible)",
        "silent_hint": "Clear cellar wall with space for indoor heat pump unit.",
        "replacement_likely": "not_applicable",
        "bounding_boxes": [],
        "hazards": [],
        "quality_issues": [],
        "confidence": 0.9,
        "confidence_basis": ["detail_visible", "status_ok"],
        "needs_planner_confirm": False,
    }


def _extract_target_lines_from_prompt(user_prompt: str) -> List[Tuple[str, str, str]]:
    """Parse `[line_id | ts | speaker] text` entries strictly from the TARGET LINES section."""
    if "TARGET LINES" not in user_prompt:
        return []
    after = user_prompt.split("TARGET LINES", 1)[1]
    out: List[Tuple[str, str, str]] = []
    for raw_ln in after.splitlines():
        m = re.match(r"^\[([^|\]]+)\s*\|[^|\]]*\|\s*([^\]]+)\]\s*(.+)$", raw_ln.strip())
        if m:
            out.append((m.group(1).strip(), m.group(2).strip(), m.group(3).strip()))
    return out


def _make_stub_listener_llm(*, drop_hot_water: bool = False, call_counter: Optional[Dict[str, int]] = None):
    """Stubbed listener LLM mirroring live gemini-3.5-flash-lite replies."""

    def _factory(*_args: Any, **_kwargs: Any):
        def _call(_sys: str, user_prompt: str, _schema: Any = None) -> Tuple[Dict[str, Any], Dict[str, Any]]:
            if call_counter is not None:
                call_counter["calls"] = call_counter.get("calls", 0) + 1
            turns: List[Dict[str, Any]] = []
            claims: List[Dict[str, Any]] = []
            for lid, spk, txt in _extract_target_lines_from_prompt(user_prompt):
                low = txt.lower()
                is_q = "?" in txt
                if spk.lower() in ("speaker 1", "installer"):
                    role = "installer"
                elif spk.lower() in ("speaker 2", "customer", "homeowner"):
                    role = "homeowner"
                else:
                    role = "installer" if is_q or "good morning" in low or "thank you" in low else "homeowner"
                turns.append(
                    {
                        "line_id": lid,
                        "speaker_role": role,
                        "role_confidence": 0.9,
                        "is_question": is_q,
                    }
                )
                if role == "homeowner" and not is_q and not drop_hot_water:
                    if "hot-water tank" in low and "want" not in low and "new" not in low:
                        claims.append(
                            {
                                "claim_key": "hot_water_supply",
                                "value_display": "Hot-water storage tank",
                                "normalized_json": json.dumps(
                                    {"has_storage_tank": True, "instantaneous": False, "solar_thermal": None}
                                ),
                                "quote": txt,
                                "context_quote": "",
                                "line_id": lid,
                                "confidence": 0.92,
                            }
                        )
                    elif "small instant heater" in low or "heater under the sink" in low:
                        claims.append(
                            {
                                "claim_key": "hot_water_supply",
                                "value_display": "Instantaneous water heater",
                                "normalized_json": json.dumps(
                                    {"has_storage_tank": False, "instantaneous": True, "solar_thermal": None}
                                ),
                                "quote": txt,
                                "context_quote": "",
                                "line_id": lid,
                                "confidence": 0.92,
                            }
                        )
            return {
                "speaker_turns": turns,
                "claims": claims,
                "site_measurements": [],
                "checklist_updates": [],
            }, {"backend": "stub", "model": "stub-flash-lite", "elapsed_ms": 5}

        return _call

    return _factory


def _hw_conflict_flags(result: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not isinstance(result, dict):
        return []
    return [
        f
        for f in (result.get("flags") or [])
        if isinstance(f, dict)
        and f.get("type") == "conflict"
        and str(f.get("code") or "") == "listener_hot_water_tank_mismatch"
    ]


class TestC4HotWaterOrder(unittest.TestCase):
    """Frozen tests for speech-after-photos, speech-first, background delta, and matching-quiet."""

    def setUp(self) -> None:
        self.state = AppState()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.state))
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def _wait_bg_settled(self, sid: str, tok: str, timeout: float = 5.0) -> Dict[str, Any]:
        deadline = time.monotonic() + timeout
        last_body: Dict[str, Any] = {}
        while time.monotonic() < deadline:
            _, body, _ = _http_json(self.base, f"/api/session?session_id={sid}", method="GET", token=tok)
            last_body = body
            meta = ((body.get("result") or {}).get("meta") or {})
            if not meta.get("background_delta_pending"):
                return body
            time.sleep(0.06)
        return last_body

    def test_01_speech_after_photos_clage_hot_water_tank_scope_fires_fast_and_survives_bg_next_and_leave(self) -> None:
        """Photos first (CLAGE returning component_scope='hot_water_tank'), then spoken lines one by one
        via /api/analyze (replace_transcript=True, mid_visit), then next line, then departure leave check."""
        sid = "c4_order_after_photos"
        tok = "c4-order-tok-after-0123456789"
        llm_calls: Dict[str, int] = {"calls": 0}

        def _fake_stage3_full(*_a: Any, **_kw: Any):
            return {}, [], []

        def _fake_stage3_delta(*_a: Any, **_kw: Any):
            time.sleep(0.18)
            return {}, [], []

        segs = [
            {"speaker": "Speaker 1", "timeSeconds": 4.0, "text": "Good morning, let us inspect your heating setup."},
            {"speaker": "Speaker 1", "timeSeconds": 10.0, "text": "How is hot water supplied in the house?"},
            {"speaker": "Speaker 2", "timeSeconds": 16.0, "text": "We have a hot-water tank, it does everything."},
            {"speaker": "Speaker 1", "timeSeconds": 24.0, "text": "Thank you, I have everything I need for now."},
        ]

        with (
            patch.object(demo_server, "has_gemini_auth", return_value=True),
            patch.object(demo_server, "fast_nudge_photo_gemini", return_value=_clage_nudge(component_scope="hot_water_tank")),
            patch.object(demo_server, "make_sitegate_llm", side_effect=_make_stub_listener_llm(call_counter=llm_calls)),
            patch("reonic.pipeline.make_gemini_clients", return_value=(object(), None, "stub")),
            patch("reonic.pipeline._extract_transcript_gemini_full", side_effect=_fake_stage3_full),
            patch("reonic.pipeline._extract_transcript_gemini_delta", side_effect=_fake_stage3_delta),
        ):
            # 1. Photo first (CLAGE with component_scope='hot_water_tank')
            st_u, up, _ = _http_json(
                self.base,
                "/api/upload-photo",
                token=tok,
                payload={
                    "session_id": sid,
                    "upload_id": f"{sid}_clage",
                    "data_url": _make_dummy_jpeg_data_url(1),
                    "object_label": "primary",
                    "check_stage": "mid_visit",
                },
            )
            self.assertEqual(st_u, 200)
            clage_file = up["file"]

            # 2. Spoken lines 1 and 2 via app's syncTranscript shape
            for k in (1, 2):
                st_k, b_k, _ = _http_json(
                    self.base,
                    "/api/analyze",
                    token=tok,
                    payload={
                        "session_id": sid,
                        "mode": "gemini",
                        "check_stage": "mid_visit",
                        "replace_transcript": True,
                        "transcript": {"meetingName": "Live Site Visit", "segments": segs[:k]},
                    },
                )
                self.assertEqual(st_k, 200)
                self.assertEqual(_hw_conflict_flags(b_k.get("result")), [])

            # 3. Line 3: hot-water claim arrives on mid_visit fast path -> MUST fire in fast reply!
            st_hw, b_hw, dt_hw = _http_json(
                self.base,
                "/api/analyze",
                token=tok,
                payload={
                    "session_id": sid,
                    "mode": "gemini",
                    "check_stage": "mid_visit",
                    "replace_transcript": True,
                    "transcript": {"meetingName": "Live Site Visit", "segments": segs[:3]},
                },
            )
            self.assertEqual(st_hw, 200)
            self.assertLess(dt_hw, 1.5)
            self.assertEqual((b_hw["result"].get("meta") or {}).get("transcript_extract_mode"), "incremental_sentence")
            hw_fast = _hw_conflict_flags(b_hw.get("result"))
            self.assertEqual(len(hw_fast), 1, f"Expected hot-water conflict in fast reply, got flags={b_hw['result'].get('flags')}")
            ev_types = {e.get("type") for e in hw_fast[0].get("evidence") or []}
            self.assertEqual(ev_types, {"transcript", "photo"})
            self.assertTrue(any(e.get("file") == clage_file for e in hw_fast[0].get("evidence") or []))

            # 4. Wait for background delta to settle -> conflict MUST survive!
            bg_body = self._wait_bg_settled(sid, tok)
            self.assertFalse(((bg_body.get("result") or {}).get("meta") or {}).get("background_delta_pending"))
            self.assertEqual(len(_hw_conflict_flags(bg_body.get("result"))), 1, "Background delta overwrote hot-water conflict")

            # 5. Next mid-visit sync (Line 4 appended) -> conflict MUST survive!
            st_next, b_next, dt_next = _http_json(
                self.base,
                "/api/analyze",
                token=tok,
                payload={
                    "session_id": sid,
                    "mode": "gemini",
                    "check_stage": "mid_visit",
                    "replace_transcript": True,
                    "transcript": {"meetingName": "Live Site Visit", "segments": segs[:4]},
                },
            )
            self.assertEqual(st_next, 200)
            self.assertLess(dt_next, 1.5)
            self.assertEqual(len(_hw_conflict_flags(b_next.get("result"))), 1, "Next mid-visit sync lost hot-water conflict")
            rev_before_leave = b_next["revision"]

            # 6. Wait for trailing bg delta then run "Before you leave" (departure) -> survives with 0 new LLM calls!
            bg_after_next = self._wait_bg_settled(sid, tok)
            rev_before_leave = max(rev_before_leave, int(bg_after_next.get("revision") or 0))
            calls_before_leave = llm_calls["calls"]
            st_dep, b_dep, _ = _http_json(
                self.base,
                "/api/analyze",
                token=tok,
                payload={
                    "session_id": sid,
                    "mode": "gemini",
                    "check_stage": "departure",
                    "expected_revision": rev_before_leave,
                },
            )
            self.assertEqual(st_dep, 200)
            self.assertEqual(len(_hw_conflict_flags(b_dep.get("result"))), 1, "Leave check lost hot-water conflict")
            self.assertEqual(
                llm_calls["calls"],
                calls_before_leave,
                "Leave check should reuse cached listener transcript state instead of re-extracting all lines",
            )

    def test_02_speech_first_incremental_lines_then_clage_upload_fires_immediately(self) -> None:
        """Speech first (line-by-line /api/analyze mid_visit), then CLAGE photo upload -> conflict
        must fire immediately on the /api/upload-photo response (no waiting for Before you leave)."""
        sid = "c4_order_speech_first"
        tok = "c4-order-tok-first-0123456789"
        segs = [
            {"speaker": "Speaker 1", "timeSeconds": 4.0, "text": "Good morning, let us inspect your heating setup."},
            {"speaker": "Speaker 1", "timeSeconds": 10.0, "text": "How is hot water supplied in the house?"},
            {"speaker": "Speaker 2", "timeSeconds": 16.0, "text": "We have a hot-water tank, it does everything."},
        ]

        with (
            patch.object(demo_server, "has_gemini_auth", return_value=True),
            patch.object(demo_server, "fast_nudge_photo_gemini", return_value=_clage_nudge(component_scope="hot_water_tank")),
            patch.object(demo_server, "make_sitegate_llm", side_effect=_make_stub_listener_llm()),
            patch("reonic.pipeline.make_gemini_clients", return_value=(object(), None, "stub")),
            patch("reonic.pipeline._extract_transcript_gemini_full", return_value=({}, [], [])),
            patch("reonic.pipeline._extract_transcript_gemini_delta", return_value=({}, [], [])),
        ):
            for k in (1, 2, 3):
                st_k, b_k, _ = _http_json(
                    self.base,
                    "/api/analyze",
                    token=tok,
                    payload={
                        "session_id": sid,
                        "mode": "gemini",
                        "check_stage": "mid_visit",
                        "replace_transcript": True,
                        "transcript": {"meetingName": "Live Site Visit", "segments": segs[:k]},
                    },
                )
                self.assertEqual(st_k, 200)
                self.assertEqual(_hw_conflict_flags(b_k.get("result")), [])

            # Wait briefly for bg delta, then upload CLAGE photo
            self._wait_bg_settled(sid, tok)
            st_u, up, _ = _http_json(
                self.base,
                "/api/upload-photo",
                token=tok,
                payload={
                    "session_id": sid,
                    "upload_id": f"{sid}_clage",
                    "data_url": _make_dummy_jpeg_data_url(2),
                    "object_label": "primary",
                    "check_stage": "mid_visit",
                },
            )
            self.assertEqual(st_u, 200)
            hw_up = _hw_conflict_flags(up.get("result"))
            self.assertEqual(
                len(hw_up),
                1,
                f"Speech-first CLAGE photo upload must raise hot-water conflict immediately; got flags={up['result'].get('flags')}",
            )
            ev_types = {e.get("type") for e in hw_up[0].get("evidence") or []}
            self.assertEqual(ev_types, {"transcript", "photo"})

    def test_03_single_speaker_label_and_dropped_llm_claim_still_fire_both_directions(self) -> None:
        """Even with single-channel 'Speaker' labels and a stubbed LLM that misses hot_water_supply,
        explicit non-question claims fire in both directions (tank vs CLAGE; under-sink vs storage tank)."""
        # Generic 'Speaker' label must never be globally voted as 'installer'
        installer_heavy_segs = [
            {"speaker": "Speaker", "text": "Good morning, let me check your boiler and meter cabinet."},
            {"speaker": "Speaker", "text": "How old is your boiler?"},
            {"speaker": "Speaker", "text": "Can I take a photo of the meter cabinet?"},
            {"speaker": "Speaker", "text": "How is the hot water supplied?"},
        ]
        self.assertNotIn("Speaker", infer_speaker_roles_offline(installer_heavy_segs))

        cases = [
            ("clage_inverse", _clage_nudge(component_scope="hot_water_tank"), "We have a hot-water tank, it does everything.", 3),
            ("tank_brief", _storage_tank_nudge(), "For hot water, we just have a small heater under the sink.", 4),
        ]
        for label, nudge_payload, hw_sentence, seed in cases:
            with self.subTest(case=label):
                sid = f"c4_order_drop_{label}"
                tok = f"c4-order-tok-{label}-0123456789"
                segs = [
                    {"speaker": "Speaker", "timeSeconds": 4.0, "text": "Good morning, let me check your heating system."},
                    {"speaker": "Speaker", "timeSeconds": 8.0, "text": "How is hot water supplied here?"},
                    {"speaker": "Speaker", "timeSeconds": 14.0, "text": hw_sentence},
                    {"speaker": "Speaker", "timeSeconds": 20.0, "text": "Thanks, let us check the roof next."},
                ]
                with (
                    patch.object(demo_server, "has_gemini_auth", return_value=True),
                    patch.object(demo_server, "fast_nudge_photo_gemini", return_value=nudge_payload),
                    patch.object(demo_server, "make_sitegate_llm", side_effect=_make_stub_listener_llm(drop_hot_water=True)),
                    patch("reonic.pipeline.make_gemini_clients", return_value=(object(), None, "stub")),
                    patch("reonic.pipeline._extract_transcript_gemini_full", return_value=({}, [], [])),
                    patch("reonic.pipeline._extract_transcript_gemini_delta", return_value=({}, [], [])),
                ):
                    _http_json(
                        self.base,
                        "/api/upload-photo",
                        token=tok,
                        payload={
                            "session_id": sid,
                            "upload_id": f"{sid}_p1",
                            "data_url": _make_dummy_jpeg_data_url(seed),
                            "object_label": "primary",
                            "check_stage": "mid_visit",
                        },
                    )
                    for k in (1, 2):
                        _http_json(
                            self.base,
                            "/api/analyze",
                            token=tok,
                            payload={
                                "session_id": sid,
                                "mode": "gemini",
                                "check_stage": "mid_visit",
                                "replace_transcript": True,
                                "transcript": {"meetingName": "Live Site Visit", "segments": segs[:k]},
                            },
                        )
                    _, b_hw, _ = _http_json(
                        self.base,
                        "/api/analyze",
                        token=tok,
                        payload={
                            "session_id": sid,
                            "mode": "gemini",
                            "check_stage": "mid_visit",
                            "replace_transcript": True,
                            "transcript": {"meetingName": "Live Site Visit", "segments": segs[:3]},
                        },
                    )
                    self.assertEqual(len(_hw_conflict_flags(b_hw.get("result"))), 1)
                    bg_b = self._wait_bg_settled(sid, tok)
                    self.assertEqual(len(_hw_conflict_flags(bg_b.get("result"))), 1)
                    _, b_next, _ = _http_json(
                        self.base,
                        "/api/analyze",
                        token=tok,
                        payload={
                            "session_id": sid,
                            "mode": "gemini",
                            "check_stage": "mid_visit",
                            "replace_transcript": True,
                            "transcript": {"meetingName": "Live Site Visit", "segments": segs[:4]},
                        },
                    )
                    self.assertEqual(len(_hw_conflict_flags(b_next.get("result"))), 1)

    def test_04_clage_matching_quiet_and_later_indoor_photo_safety(self) -> None:
        """CLAGE + 'Just a small instant heater.' stays quiet even with component_scope='hot_water_tank';
        questions/future-wishes/installer turns stay quiet; a later indoor_hp_location photo does not
        erase an earlier CLAGE photo's hot-water observation."""
        # 1. Matching-quiet case on CLAGE with component_scope='hot_water_tank'
        sid_q = "c4_order_quiet"
        tok_q = "c4-order-tok-quiet-0123456789"
        quiet_segs = [
            {"speaker": "Speaker 1", "timeSeconds": 4.0, "text": "How is the hot water supplied?"},
            {"speaker": "Speaker 2", "timeSeconds": 10.0, "text": "Just a small instant heater."},
            {"speaker": "Speaker 2", "timeSeconds": 16.0, "text": "Do we have a hot-water tank?"},
            {"speaker": "Speaker 2", "timeSeconds": 22.0, "text": "We want a new hot-water tank with the heat pump."},
            {"speaker": "Installer", "timeSeconds": 28.0, "text": "We have a hot-water tank model in our catalog."},
        ]
        with (
            patch.object(demo_server, "has_gemini_auth", return_value=True),
            patch.object(demo_server, "fast_nudge_photo_gemini", return_value=_clage_nudge(component_scope="hot_water_tank")),
            patch.object(demo_server, "make_sitegate_llm", side_effect=_make_stub_listener_llm()),
            patch("reonic.pipeline.make_gemini_clients", return_value=(object(), None, "stub")),
            patch("reonic.pipeline._extract_transcript_gemini_full", return_value=({}, [], [])),
            patch("reonic.pipeline._extract_transcript_gemini_delta", return_value=({}, [], [])),
        ):
            _http_json(
                self.base,
                "/api/upload-photo",
                token=tok_q,
                payload={
                    "session_id": sid_q,
                    "upload_id": f"{sid_q}_clage",
                    "data_url": _make_dummy_jpeg_data_url(5),
                    "object_label": "primary",
                    "check_stage": "mid_visit",
                },
            )
            for k in range(1, len(quiet_segs) + 1):
                _, b_k, _ = _http_json(
                    self.base,
                    "/api/analyze",
                    token=tok_q,
                    payload={
                        "session_id": sid_q,
                        "mode": "gemini",
                        "check_stage": "mid_visit",
                        "replace_transcript": True,
                        "transcript": {"meetingName": "Live Site Visit", "segments": quiet_segs[:k]},
                    },
                )
                self.assertEqual(
                    _hw_conflict_flags(b_k.get("result")),
                    [],
                    f"False hot-water conflict on quiet turn {k}: {quiet_segs[k - 1]['text']!r}",
                )

        # 2. Later indoor_hp_location photo (tank_vis='unknown') must NOT clobber CLAGE hot-water conflict
        sid_2 = "c4_order_two_hroom"
        tok_2 = "c4-order-tok-two-hr-0123456789"
        nudge_seq = iter([_clage_nudge(component_scope="hot_water_tank"), _indoor_hp_wall_nudge()])
        with (
            patch.object(demo_server, "has_gemini_auth", return_value=True),
            patch.object(demo_server, "fast_nudge_photo_gemini", side_effect=lambda *_a, **_kw: next(nudge_seq)),
            patch.object(demo_server, "make_sitegate_llm", side_effect=_make_stub_listener_llm()),
            patch("reonic.pipeline.make_gemini_clients", return_value=(object(), None, "stub")),
            patch("reonic.pipeline._extract_transcript_gemini_full", return_value=({}, [], [])),
            patch("reonic.pipeline._extract_transcript_gemini_delta", return_value=({}, [], [])),
        ):
            _http_json(
                self.base,
                "/api/upload-photo",
                token=tok_2,
                payload={
                    "session_id": sid_2,
                    "upload_id": f"{sid_2}_clage",
                    "data_url": _make_dummy_jpeg_data_url(6),
                    "object_label": "primary",
                    "check_stage": "mid_visit",
                },
            )
            _http_json(
                self.base,
                "/api/upload-photo",
                token=tok_2,
                payload={
                    "session_id": sid_2,
                    "upload_id": f"{sid_2}_wall",
                    "data_url": _make_dummy_jpeg_data_url(7),
                    "object_label": "indoor_wall",
                    "check_stage": "mid_visit",
                },
            )
            segs_2 = [
                {"speaker": "Speaker 1", "timeSeconds": 4.0, "text": "How is the hot water supplied?"},
                {"speaker": "Speaker 2", "timeSeconds": 10.0, "text": "We have a hot-water tank, it does everything."},
            ]
            for k in (1, 2):
                _, b_k, _ = _http_json(
                    self.base,
                    "/api/analyze",
                    token=tok_2,
                    payload={
                        "session_id": sid_2,
                        "mode": "gemini",
                        "check_stage": "mid_visit",
                        "replace_transcript": True,
                        "transcript": {"meetingName": "Live Site Visit", "segments": segs_2[:k]},
                    },
                )
            self.assertEqual(len(_hw_conflict_flags(b_k.get("result"))), 1)

    def test_05_incremental_no_line_id_collision_and_normalized_dict_accepted(self) -> None:
        """Unturned recent_context and target lines must never collide on line_id='ln_0001', and
        sanitize_extraction_result must accept a raw 'normalized' dict when 'normalized_json' is absent."""
        seen_prompts: List[str] = []

        def _capture_llm(_sys: str, user_prompt: str, _sch: Any = None) -> Dict[str, Any]:
            seen_prompts.append(user_prompt)
            targets = _extract_target_lines_from_prompt(user_prompt)
            lid = targets[0][0] if targets else "ln_0001"
            return {
                "speaker_turns": [{"line_id": lid, "speaker_role": "homeowner", "role_confidence": 0.9, "is_question": False}],
                "claims": [
                    {
                        "claim_key": "hot_water_supply",
                        "value_display": "Hot-water tank",
                        "normalized": {"has_storage_tank": True, "instantaneous": False},
                        "quote": "We have a hot-water tank, it does everything.",
                        "context_quote": "",
                        "line_id": lid,
                        "confidence": 0.9,
                    }
                ],
                "site_measurements": [],
                "checklist_updates": [],
            }

        sess = VisitSession("c4_line_id_test")
        rec = sess.add_photo("clage_lid.jpg", "sha_clage_lid", triage_status="checked")
        rec.triage = {
            "file": "clage_lid.jpg",
            "category": "heating_system",
            "quality": "good",
            "component_scope": "hot_water_tank",
            "visual_facts": {"detail_visibility": "visible", "manufacturer": "CLAGE", "heater_fuel": "electric"},
            "bounding_boxes": [{"label": "electric water heater"}],
            "one_line_reason": "Checked: shows electric water heater (visible)",
        }
        rec.preliminary_nudge = _clage_nudge(component_scope="hot_water_tank")

        recent_ctx = [
            {"speaker": "Speaker 1", "timeSeconds": 4.0, "text": "Good morning, let us inspect your house."},
            {"speaker": "Speaker 1", "timeSeconds": 10.0, "text": "How is the hot water supplied?"},
        ]
        new_seg = [{"speaker": "Speaker 2", "timeSeconds": 16.0, "text": "We have a hot-water tank, it does everything."}]

        props = build_incremental_listener_proposals(
            new_seg,
            sess.active_records(),
            recent_context=recent_ctx,
            prior_segments=recent_ctx,
            llm=_capture_llm,
        )
        self.assertEqual(len(seen_prompts), 1)
        prompt = seen_prompts[0]
        ctx_part, tgt_part = prompt.split("TARGET LINES", 1)
        ctx_ids = set(re.findall(r"^\[([^|\]]+)\s*\|", ctx_part, flags=re.MULTILINE))
        tgt_ids = set(re.findall(r"^\[([^|\]]+)\s*\|", tgt_part, flags=re.MULTILINE))
        self.assertTrue(ctx_ids and tgt_ids)
        self.assertEqual(ctx_ids & tgt_ids, set(), f"line_id collision between context {ctx_ids} and target {tgt_ids}")
        self.assertEqual([d["rule_id"] for d in props["active_discrepancies"]], ["hot_water_tank_mismatch"])

        # Direct sanitize_extraction_result check for 'normalized' dict without 'normalized_json'
        cleaned = sanitize_extraction_result(
            raw={
                "speaker_turns": [{"line_id": "new_1", "speaker_role": "homeowner", "role_confidence": 0.9, "is_question": False}],
                "claims": [
                    {
                        "claim_key": "hot_water_supply",
                        "value_display": "Hot-water tank",
                        "normalized": {"has_storage_tank": True, "instantaneous": False},
                        "quote": "We have a hot-water tank, it does everything.",
                        "line_id": "new_1",
                        "confidence": 0.9,
                    }
                ],
                "site_measurements": [],
                "checklist_updates": [],
            },
            target_lines=[{"line_id": "new_1", "text": "We have a hot-water tank, it does everything.", "speaker_raw": "Speaker 2"}],
            recent_context=[],
        )
        self.assertEqual(len(cleaned["claims"]), 1)
        self.assertTrue(cleaned["claims"][0]["normalized"].get("has_storage_tank"))


if __name__ == "__main__":
    unittest.main()
