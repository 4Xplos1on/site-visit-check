"""Frozen offline tests for deriving `visual_facts.outdoor_unit_present` from fast photo checks.

Committed BEFORE the implementation per `goals/reonic-outdoor-unit-fact.md`:
1. Staked / empty outdoor spot -> `no` (and fires C4 `listener_heat_pump_outdoor_unit_mismatch`).
2. Outdoor spot with a unit box / object / present-unit line -> `yes` (and stays quiet).
3. Indoor or non-outdoor photo -> `unknown` (and stays quiet).
4. Outdoor spot with a vague, generic, uncertain, obstructed, or degraded line -> `unknown`
   (never a false `no`, stays quiet).
5. Local HTTP `/api/upload-photo` -> `/api/refine` seam populates `visual_facts.outdoor_unit_present`
   on both uncached and fast-cache-hit paths without touching any vision prompt text.

Run:
    python -m unittest reonic.listener.tests.test_outdoor_unit_fact -v
"""
from __future__ import annotations

import base64
import json
import re
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from typing import Any
from unittest import mock

from reonic import demo_server
from reonic.demo_server import AppState, make_handler
from reonic.listener import build_incremental_listener_proposals
from reonic.listener.adapter import derive_outdoor_unit_present
from reonic.visit_state import VisitSession


def _canned_existing_hp_llm(turn_id: str, quote: str):
    def _call(_sys: str, _user: str, _schema: Any = None) -> dict[str, Any]:
        return {
            "speaker_turns": [
                {
                    "line_id": turn_id,
                    "speaker_role": "homeowner",
                    "role_confidence": 0.95,
                    "is_question": False,
                }
            ],
            "claims": [
                {
                    "claim_key": "heater_type",
                    "value_display": "Existing heat pump outdoor unit outside",
                    "normalized_json": json.dumps(
                        {"type": "heat_pump", "already_installed_outside": True}
                    ),
                    "quote": quote,
                    "context_quote": "",
                    "line_id": turn_id,
                    "confidence": 0.94,
                }
            ],
            "site_measurements": [],
            "checklist_updates": [],
        }

    return _call


class TestOutdoorUnitFactDerivation(unittest.TestCase):
    """Frozen unit + seam tests for `derive_outdoor_unit_present`."""

    def test_staked_empty_spot_derives_no_and_flags_c4_conflict(self) -> None:
        # 1a. Live fast-check shape for a staked empty spot (no pre-seeded visual_facts)
        staked_nudge = {
            "status": "ok",
            "category": "outdoor_hp_location",
            "detail_visibility": "visible",
            "receipt_label": "outdoor heat pump location",
            "receipt_text": "Checked: shows outdoor heat pump location (visible)",
            "silent_hint": "Clear view of outdoor wall area and marked space for heat pump unit.",
            "bounding_boxes": [
                {
                    "label": "marked installation area",
                    "box_2d": [646, 305, 765, 530],
                    "severity": "info",
                }
            ],
            "hazards": [],
            "quality_issues": [],
        }
        self.assertEqual(derive_outdoor_unit_present(staked_nudge), "no")

        # 1b. Live fast-check shape for an empty wall + garden outdoor spot (05-outdoor-unit-spot style)
        empty_garden_nudge = {
            "status": "ok",
            "category": "outdoor_hp_location",
            "detail_visibility": "visible",
            "receipt_label": "outdoor heat pump location",
            "receipt_text": "Checked: shows outdoor heat pump location (visible)",
            "silent_hint": "Outdoor wall and garden area visible; verify clearance to window and fence.",
            "bounding_boxes": [],
            "hazards": [],
            "quality_issues": [],
        }
        self.assertEqual(derive_outdoor_unit_present(empty_garden_nudge), "no")

        # 1c. Triage alias `outdoor_unit_spot` with empty staked lawn description
        alias_triage = {
            "category": "outdoor_unit_spot",
            "quality": "good",
            "visual_facts": {"detail_visibility": "visible"},
            "bounding_boxes": [{"label": "wooden survey stakes", "box_2d": [500, 300, 750, 700]}],
            "one_line_reason": "Side lawn with survey stakes marking proposed heat pump placement.",
        }
        self.assertEqual(derive_outdoor_unit_present(alias_triage), "no")

        # 1d. Feeds cleanly into listener C4 cross-check when triage has only detail_visibility
        sentence = "We already have a heat pump outdoor unit installed outside on the side lawn."
        sess = VisitSession("ouf_staked_empty")
        turn = sess.append_turn(sentence, speaker="Speaker 2", time_seconds=1782.0)
        rec = sess.add_photo("staked_spot.jpg", "sha_staked_spot", object_label="outdoor_unit_spot")
        rec.triage_status = "checked"
        rec.triage = {
            "file": "staked_spot.jpg",
            "category": "outdoor_hp_location",
            "quality": "good",
            "quality_issues": [],
            "hazards": [],
            "visual_facts": {"detail_visibility": "visible"},
            "bounding_boxes": staked_nudge["bounding_boxes"],
            "one_line_reason": staked_nudge["receipt_text"],
        }
        rec.preliminary_nudge = staked_nudge

        props = build_incremental_listener_proposals(
            [turn],
            sess.active_records(),
            llm=_canned_existing_hp_llm(turn["turn_id"], "heat pump outdoor unit installed outside"),
        )
        discs = props["active_discrepancies"]
        self.assertEqual([d["rule_id"] for d in discs], ["heat_pump_outdoor_unit_mismatch"])
        self.assertEqual(discs[0]["code"], "listener_heat_pump_outdoor_unit_mismatch")
        self.assertEqual(discs[0]["photo_evidence"]["photo_id"], rec.photo_id)
        self.assertEqual(discs[0]["photo_evidence"]["file"], "staked_spot.jpg")

    def test_spot_with_unit_box_or_unit_line_derives_yes_and_stays_quiet(self) -> None:
        unit_box_cases = [
            ("heat pump outdoor unit", "boxes"),
            ("outdoor unit", "bounding_boxes"),
            ("Außeneinheit", "bounding_boxes"),
            ("compressor unit", "bounding_boxes"),
            ("fan grille", "bounding_boxes"),
            ("heat pump", "bounding_boxes"),
        ]
        for label, key in unit_box_cases:
            with self.subTest(box_label=label):
                stub = {
                    "status": "ok",
                    "category": "outdoor_hp_location",
                    "detail_visibility": "visible",
                    "receipt_text": "Checked: shows outdoor heat pump location (visible)",
                    "silent_hint": "Outdoor wall and garden area visible; verify clearance to window.",
                    key: [{"label": label, "box_2d": [250, 200, 720, 680], "severity": "info"}],
                }
                self.assertEqual(derive_outdoor_unit_present(stub), "yes")

        # `objects` field naming a unit
        objects_stub = {
            "status": "ok",
            "category": "outdoor_hp_location",
            "detail_visibility": "visible",
            "receipt_text": "Checked: shows outdoor heat pump location (visible)",
            "silent_hint": "Side yard wall visible.",
            "objects": ["exterior wall", "Außeneinheit"],
        }
        self.assertEqual(derive_outdoor_unit_present(objects_stub), "yes")

        # Descriptive line naming an existing unit even with empty boxes
        line_cases = [
            "Existing heat pump outdoor unit visible against the side wall.",
            "Outdoor unit with fan grille mounted on concrete pad.",
            "Außeneinheit an der Hauswand sichtbar; Abstand prüfen.",
            "Compressor housing installed beside basement window.",
        ]
        for hint in line_cases:
            with self.subTest(silent_hint=hint):
                stub = {
                    "status": "ok",
                    "category": "outdoor_hp_location",
                    "detail_visibility": "visible",
                    "receipt_text": "Checked: shows outdoor heat pump location (visible)",
                    "silent_hint": hint,
                    "bounding_boxes": [],
                }
                self.assertEqual(derive_outdoor_unit_present(stub), "yes")

        # Must NOT emit a false conflict when a unit box is present
        sentence = "We already have a heat pump outdoor unit installed outside on the side lawn."
        sess = VisitSession("ouf_unit_present")
        turn = sess.append_turn(sentence, speaker="Speaker 2", time_seconds=100.0)
        rec = sess.add_photo("unit_present.jpg", "sha_unit_present", object_label="outdoor_unit_spot")
        rec.triage_status = "checked"
        rec.triage = {
            "file": "unit_present.jpg",
            "category": "outdoor_hp_location",
            "quality": "good",
            "visual_facts": {"detail_visibility": "visible"},
            "bounding_boxes": [
                {"label": "heat pump outdoor unit", "box_2d": [260, 220, 740, 680], "severity": "info"}
            ],
            "one_line_reason": "Checked: shows outdoor heat pump location (visible)",
        }
        rec.preliminary_nudge = {
            "status": "ok",
            "category": "outdoor_hp_location",
            "detail_visibility": "visible",
            "receipt_text": "Checked: shows outdoor heat pump location (visible)",
            "silent_hint": "Heat pump outdoor unit visible next to wall.",
            "bounding_boxes": rec.triage["bounding_boxes"],
        }
        props = build_incremental_listener_proposals(
            [turn],
            sess.active_records(),
            llm=_canned_existing_hp_llm(turn["turn_id"], "heat pump outdoor unit installed outside"),
        )
        self.assertEqual(props["active_discrepancies"], [])

    def test_indoor_photo_derives_unknown_and_stays_quiet(self) -> None:
        indoor_cases = [
            {
                "status": "ok",
                "category": "indoor_hp_location",
                "detail_visibility": "visible",
                "receipt_text": "Checked: shows indoor heat pump location (visible)",
                "silent_hint": "Clear utility room wall and tiled floor for indoor heat pump placement.",
                "bounding_boxes": [],
            },
            {
                "status": "ok",
                "category": "heating_system",
                "detail_visibility": "visible",
                "receipt_text": "Checked: shows boiler (visible)",
                "silent_hint": "Wall-mounted gas boiler visible in basement.",
                "bounding_boxes": [{"label": "gas boiler", "box_2d": [100, 200, 700, 600]}],
            },
            {
                "status": "ok",
                "category": "meter_cabinet",
                "detail_visibility": "visible",
                "receipt_text": "Checked: shows meter cabinet (visible)",
                "silent_hint": "Open meter cabinet in hallway.",
                "bounding_boxes": [],
            },
            {
                "status": "ok",
                "category": "roof_surface",
                "detail_visibility": "visible",
                "receipt_text": "Checked: shows tiled roof (visible)",
                "silent_hint": "Pitched roof with clay pantiles visible.",
                "bounding_boxes": [],
            },
        ]
        for stub in indoor_cases:
            with self.subTest(category=stub["category"]):
                self.assertEqual(derive_outdoor_unit_present(stub), "unknown")

        sentence = "We already have a heat pump outdoor unit installed outside on the side lawn."
        sess = VisitSession("ouf_indoor")
        turn = sess.append_turn(sentence, speaker="Speaker 2", time_seconds=42.0)
        rec = sess.add_photo("indoor_room.jpg", "sha_indoor")
        rec.triage_status = "checked"
        rec.triage = {
            "file": "indoor_room.jpg",
            "category": "indoor_hp_location",
            "quality": "good",
            "visual_facts": {"detail_visibility": "visible"},
            "one_line_reason": "Clear basement wall for indoor heat pump unit.",
        }
        props = build_incremental_listener_proposals(
            [turn],
            sess.active_records(),
            llm=_canned_existing_hp_llm(turn["turn_id"], "heat pump outdoor unit installed outside"),
        )
        self.assertEqual(props["active_discrepancies"], [])

    def test_outdoor_spot_with_vague_or_degraded_line_derives_unknown_and_stays_quiet(self) -> None:
        vague_cases = [
            # Generic boilerplate only (no concrete empty-spot description)
            {
                "status": "ok",
                "category": "outdoor_hp_location",
                "detail_visibility": "visible",
                "receipt_text": "Checked: shows outdoor heat pump location (visible)",
                "silent_hint": "Photo verified.",
                "bounding_boxes": [],
            },
            # Vague line without clear physical scene description
            {
                "status": "ok",
                "category": "outdoor_hp_location",
                "detail_visibility": "visible",
                "receipt_text": "Checked: shows outdoor heat pump location (visible)",
                "silent_hint": "Outdoor area checked; review details on site.",
                "bounding_boxes": [],
            },
            # Empty silent_hint with only template receipt_text
            {
                "status": "ok",
                "category": "outdoor_hp_location",
                "detail_visibility": "visible",
                "receipt_text": "Checked: shows outdoor heat pump location (visible)",
                "silent_hint": "",
                "bounding_boxes": [],
            },
            # Uncertainty / obstruction in line
            {
                "status": "ok",
                "category": "outdoor_hp_location",
                "detail_visibility": "visible",
                "receipt_text": "Checked: shows outdoor heat pump location (visible)",
                "silent_hint": "Outdoor yard partially obscured by bushes; hard to tell what is against the wall.",
                "bounding_boxes": [],
            },
            # Ambiguous hardware / covered object near wall
            {
                "status": "ok",
                "category": "outdoor_hp_location",
                "detail_visibility": "visible",
                "receipt_text": "Checked: shows outdoor heat pump location (visible)",
                "silent_hint": "Outdoor wall area with a white metal box near the corner; check on site.",
                "bounding_boxes": [],
            },
            # Degraded / retake / cannot_tell visibility
            {
                "status": "retake",
                "category": "outdoor_hp_location",
                "detail_visibility": "not_visible",
                "receipt_text": "Retake needed: outdoor heat pump location - too blurry",
                "silent_hint": "Outdoor wall and lawn visible, but photo is blurry.",
                "quality_issues": ["blur"],
                "bounding_boxes": [],
            },
            {
                "status": "ok",
                "category": "outdoor_hp_location",
                "detail_visibility": "cannot_tell",
                "receipt_text": "Checked: shows outdoor heat pump location (cannot tell)",
                "silent_hint": "Outdoor wall and garden area visible.",
                "bounding_boxes": [],
            },
            {
                "status": "ok",
                "category": "outdoor_hp_location",
                "detail_visibility": "visible",
                "receipt_text": "Checked: shows outdoor heat pump location (visible)",
                "silent_hint": "Outdoor wall and patio area visible.",
                "quality_issues": ["obstructed"],
                "bounding_boxes": [],
            },
        ]
        for idx, stub in enumerate(vague_cases):
            with self.subTest(case=idx, hint=stub.get("silent_hint")):
                self.assertEqual(derive_outdoor_unit_present(stub), "unknown")

        # Vague outdoor spot MUST NOT fire a false C4 conflict
        sentence = "We already have a heat pump outdoor unit installed outside on the side lawn."
        sess = VisitSession("ouf_vague")
        turn = sess.append_turn(sentence, speaker="Speaker 2", time_seconds=80.0)
        rec = sess.add_photo("vague_outdoor.jpg", "sha_vague")
        rec.triage_status = "checked"
        rec.triage = {
            "file": "vague_outdoor.jpg",
            "category": "outdoor_hp_location",
            "quality": "good",
            "visual_facts": {"detail_visibility": "visible"},
            "one_line_reason": "Checked: shows outdoor heat pump location (visible)",
        }
        rec.preliminary_nudge = vague_cases[1]
        props = build_incremental_listener_proposals(
            [turn],
            sess.active_records(),
            llm=_canned_existing_hp_llm(turn["turn_id"], "heat pump outdoor unit installed outside"),
        )
        self.assertEqual(props["active_discrepancies"], [])

    def test_upload_photo_populates_visual_facts_and_survives_fast_cache_for_c4(self) -> None:
        state = AppState()
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
        port = server.server_address[1]
        base = f"http://127.0.0.1:{port}"
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()

        def _post(path: str, payload: dict[str, Any], tok: str) -> dict[str, Any]:
            req = urllib.request.Request(
                base + path,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Visit-Token": tok},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                return json.loads(resp.read().decode("utf-8"))

        empty_spot_bytes = base64.b64encode(b"\xff\xd8\xff\xe0MOCK_EMPTY_STAKED_SPOT\xff\xd9").decode("ascii")
        unit_present_bytes = base64.b64encode(b"\xff\xd8\xff\xe0MOCK_UNIT_PRESENT_SPOT\xff\xd9").decode("ascii")

        def _fake_fast_nudge(photo_path: Any, transcript_context: Any = None) -> dict[str, Any]:
            raw = photo_path.read_bytes()
            if b"MOCK_UNIT_PRESENT_SPOT" in raw:
                return {
                    "status": "ok",
                    "category": "outdoor_hp_location",
                    "capture_medium": "installed_physical_hardware",
                    "component_scope": "whole_asset",
                    "detail_visibility": "visible",
                    "receipt_label": "outdoor heat pump location",
                    "receipt_text": "Checked: shows outdoor heat pump location (visible)",
                    "silent_hint": "Heat pump outdoor unit visible against the exterior wall.",
                    "replacement_likely": "not_applicable",
                    "bounding_boxes": [
                        {"label": "heat pump outdoor unit", "box_2d": [260, 220, 740, 680], "severity": "info"}
                    ],
                    "hazards": [],
                    "quality_issues": [],
                    "confidence": 0.9,
                    "confidence_basis": ["stub"],
                    "needs_planner_confirm": False,
                }
            return {
                "status": "ok",
                "category": "outdoor_hp_location",
                "capture_medium": "installed_physical_hardware",
                "component_scope": "whole_asset",
                "detail_visibility": "visible",
                "receipt_label": "outdoor heat pump location",
                "receipt_text": "Checked: shows outdoor heat pump location (visible)",
                "silent_hint": "Clear view of outdoor wall area and marked space for heat pump unit.",
                "replacement_likely": "not_applicable",
                "bounding_boxes": [
                    {"label": "marked installation area", "box_2d": [646, 305, 765, 530], "severity": "info"}
                ],
                "hazards": [],
                "quality_issues": [],
                "confidence": 0.9,
                "confidence_basis": ["stub"],
                "needs_planner_confirm": False,
            }

        def _make_canned_llm(*_a: Any, **_kw: Any):
            def _call(_sys: str, user_prompt: str, _sch: Any = None) -> dict[str, Any]:
                m = re.search(r"\[(t_[a-f0-9]+)\s*\|", user_prompt)
                lid = m.group(1) if m else "t_unknown"
                return _canned_existing_hp_llm(lid, "heat pump outdoor unit installed outside")(
                    _sys, user_prompt, _sch
                )

            return _call

        try:
            with (
                mock.patch.object(demo_server, "has_gemini_auth", return_value=True),
                mock.patch.object(demo_server, "fast_nudge_photo_gemini", side_effect=_fake_fast_nudge),
                mock.patch.object(demo_server, "make_sitegate_llm", side_effect=_make_canned_llm),
            ):
                # Visit 1 (uncached) and Visit 2 (fast cache hit on identical image bytes)
                for idx, (sid, tok) in enumerate(
                    [
                        ("ouf_http_uncached", "ouf_token_uncached_0123456789"),
                        ("ouf_http_cached", "ouf_token_cached_012345678900"),
                    ]
                ):
                    up = _post(
                        "/api/upload-photo",
                        {
                            "session_id": sid,
                            "upload_id": f"{sid}_p1",
                            "object_label": "outdoor_unit_spot",
                            "check_stage": "mid_visit",
                            "data_url": f"data:image/jpeg;base64,{empty_spot_bytes}",
                        },
                        tok,
                    )
                    if idx == 1:
                        self.assertTrue(up["nudge"].get("cache_hit"))
                    triage_vf = up["result"]["photo_triage"][0]["visual_facts"]
                    self.assertEqual(triage_vf.get("outdoor_unit_present"), "no")

                    ref = _post(
                        "/api/refine",
                        {
                            "session_id": sid,
                            "append_segment": {
                                "speaker": "Speaker 2",
                                "timeSeconds": 1782.0,
                                "text": "We already have a heat pump outdoor unit installed outside on the side lawn.",
                            },
                            "check_stage": "mid_visit",
                        },
                        tok,
                    )
                    self.assertTrue(ref["committed"])
                    codes = [f.get("code") for f in ref["result"]["flags"]]
                    self.assertIn("listener_heat_pump_outdoor_unit_mismatch", codes)
                    _post("/api/reset-session", {"session_id": sid}, tok)

                # Visit 3: unit present -> visual_facts.outdoor_unit_present == "yes" and NO conflict
                sid3, tok3 = "ouf_http_present", "ouf_token_present_01234567890"
                up3 = _post(
                    "/api/upload-photo",
                    {
                        "session_id": sid3,
                        "upload_id": f"{sid3}_p1",
                        "object_label": "outdoor_unit_spot",
                        "check_stage": "mid_visit",
                        "data_url": f"data:image/jpeg;base64,{unit_present_bytes}",
                    },
                    tok3,
                )
                self.assertEqual(
                    up3["result"]["photo_triage"][0]["visual_facts"].get("outdoor_unit_present"),
                    "yes",
                )
                ref3 = _post(
                    "/api/refine",
                    {
                        "session_id": sid3,
                        "append_segment": {
                            "speaker": "Speaker 2",
                            "timeSeconds": 1782.0,
                            "text": "We already have a heat pump outdoor unit installed outside on the side lawn.",
                        },
                        "check_stage": "mid_visit",
                    },
                    tok3,
                )
                self.assertTrue(ref3["committed"])
                codes3 = [f.get("code") for f in ref3["result"]["flags"]]
                self.assertNotIn("listener_heat_pump_outdoor_unit_mismatch", codes3)
                _post("/api/reset-session", {"session_id": sid3}, tok3)
        finally:
            server.shutdown()
            server.server_close()

    def test_all_three_cache_hit_paths_populate_outdoor_unit_present(self) -> None:
        """Every cache-hit branch (cached_raw_nudge, cached_nudge, legacy fallback) must
        preserve K's stored-nudge contract AND populate visual_facts.outdoor_unit_present."""
        state = AppState()
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
        port = server.server_address[1]
        base = f"http://127.0.0.1:{port}"
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()

        def _post(path: str, payload: dict[str, Any], tok: str) -> dict[str, Any]:
            req = urllib.request.Request(
                base + path,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Visit-Token": tok},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                return json.loads(resp.read().decode("utf-8"))

        firm_id = VisitSession("ouf_firm_probe").firm_id

        # 1. cached_raw_nudge path (pre-O cache entry missing visual_facts.outdoor_unit_present)
        raw_bytes = b"\xff\xd8\xff\xe0O2_CACHE_RAW_EMPTY_SPOT\xff\xd9"
        raw_sha = demo_server.compute_sha256_bytes(demo_server._strip_exif_gps_bytes(raw_bytes))
        raw_nudge = {
            "status": "ok",
            "category": "outdoor_hp_location",
            "capture_medium": "installed_physical_hardware",
            "component_scope": "whole_asset",
            "detail_visibility": "visible",
            "receipt_label": "outdoor heat pump location",
            "receipt_text": "Checked: shows outdoor heat pump location (visible)",
            "silent_hint": "Clear view of outdoor wall area and marked space for heat pump unit.",
            "replacement_likely": "not_applicable",
            "bounding_boxes": [
                {"label": "marked installation area", "box_2d": [646, 305, 765, 530], "severity": "info"}
            ],
            "hazards": [],
            "quality_issues": [],
            "confidence": 0.88,
            "confidence_basis": ["detail_visible", "status_ok", "second_opinion_agree"],
            "needs_planner_confirm": False,
        }
        state.store.put_cached_triage(
            raw_sha,
            {
                "file": "cached_raw.jpg",
                "category": "outdoor_hp_location",
                "primary_slot_part_id": "none",
                "quality": "good",
                "quality_issues": [],
                "hazards": [],
                "visual_facts": {"detail_visibility": "visible"},
                "bounding_boxes": raw_nudge["bounding_boxes"],
                "one_line_reason": raw_nudge["receipt_text"],
                "cached_raw_nudge": dict(raw_nudge),
            },
            tier="fast",
            firm_id=firm_id,
        )

        # 2. cached_nudge (final only, no cached_raw_nudge) with an outdoor unit present -> "yes"
        final_bytes = b"\xff\xd8\xff\xe0O2_CACHE_FINAL_UNIT_PRESENT\xff\xd9"
        final_sha = demo_server.compute_sha256_bytes(demo_server._strip_exif_gps_bytes(final_bytes))
        final_nudge = {
            "status": "ok",
            "category": "outdoor_hp_location",
            "capture_medium": "installed_physical_hardware",
            "component_scope": "whole_asset",
            "detail_visibility": "visible",
            "receipt_label": "outdoor heat pump location",
            "receipt_text": "Checked: shows outdoor heat pump location (visible)",
            "silent_hint": "Existing heat pump outdoor unit visible against the side wall.",
            "replacement_likely": "not_applicable",
            "bounding_boxes": [
                {"label": "heat pump outdoor unit", "box_2d": [260, 220, 740, 680], "severity": "info"}
            ],
            "hazards": [],
            "quality_issues": [],
            "confidence": 0.91,
            "confidence_basis": ["detail_visible", "status_ok", "grounded_box"],
            "needs_planner_confirm": False,
        }
        state.store.put_cached_triage(
            final_sha,
            {
                "file": "cached_final.jpg",
                "category": "outdoor_hp_location",
                "primary_slot_part_id": "none",
                "quality": "good",
                "quality_issues": [],
                "hazards": [],
                "visual_facts": {"detail_visibility": "visible"},
                "bounding_boxes": [],
                "one_line_reason": final_nudge["receipt_text"],
                "cached_nudge": dict(final_nudge),
            },
            tier="fast",
            firm_id=firm_id,
        )

        # 3. Legacy fallback (neither cached_raw_nudge nor cached_nudge) -> "no" from triage fields
        fb_bytes = b"\xff\xd8\xff\xe0O2_CACHE_FALLBACK_EMPTY_SPOT\xff\xd9"
        fb_sha = demo_server.compute_sha256_bytes(demo_server._strip_exif_gps_bytes(fb_bytes))
        state.store.put_cached_triage(
            fb_sha,
            {
                "file": "cached_fallback.jpg",
                "category": "outdoor_hp_location",
                "primary_slot_part_id": "none",
                "quality": "good",
                "quality_issues": [],
                "hazards": [],
                "visual_facts": {"detail_visibility": "visible"},
                "bounding_boxes": [
                    {"label": "wooden survey stakes", "box_2d": [500, 300, 750, 700], "severity": "info"}
                ],
                "one_line_reason": "Side lawn with survey stakes marking proposed heat pump placement.",
            },
            tier="fast",
            firm_id=firm_id,
        )

        stub_live = mock.MagicMock(side_effect=AssertionError("live vision must not run on cache hit"))
        try:
            with (
                mock.patch.object(demo_server, "has_gemini_auth", return_value=True),
                mock.patch.object(demo_server, "fast_nudge_photo_gemini", stub_live),
            ):
                cases = [
                    ("o2_cache_raw", "o2_tok_raw_01234567890123", raw_bytes, "no", raw_nudge["silent_hint"]),
                    ("o2_cache_final", "o2_tok_final_012345678901", final_bytes, "yes", final_nudge["silent_hint"]),
                    ("o2_cache_fb", "o2_tok_fb_012345678901234", fb_bytes, "no", None),
                ]
                for sid, tok, img_bytes, expected_fact, expected_hint in cases:
                    with self.subTest(path=sid):
                        up = _post(
                            "/api/upload-photo",
                            {
                                "session_id": sid,
                                "upload_id": f"{sid}_p1",
                                "object_label": "outdoor_unit_spot",
                                "check_stage": "mid_visit",
                                "data_url": "data:image/jpeg;base64," + base64.b64encode(img_bytes).decode("ascii"),
                            },
                            tok,
                        )
                        self.assertTrue(up["nudge"].get("cache_hit"))
                        if expected_hint is not None:
                            self.assertEqual(up["nudge"].get("silent_hint"), expected_hint)
                        vf = up["result"]["photo_triage"][0]["visual_facts"]
                        self.assertEqual(vf.get("outdoor_unit_present"), expected_fact)
                        _post("/api/reset-session", {"session_id": sid}, tok)
                stub_live.assert_not_called()
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
