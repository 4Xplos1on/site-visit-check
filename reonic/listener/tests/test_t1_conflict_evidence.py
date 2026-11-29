"""Frozen T1/T2 acceptance tests for said-against-seen conflict evidence, row conflict status,
power-rating mismatches, and trusted voice-model speaker labels (agent L).

Covers `goals/reonic-listener-t1.md`:
1. CLAGE hot-water case ("We have a hot-water tank, it does everything." vs instantaneous-heater
   photo): conflict carries `target_item_id == c471ba62-0806-5e4d-9131-185f16d6cde8`, verbatim
   quote, non-null `turn_id`, `timeSeconds`, `speaker`, photo `file`, and checklist row turns
   to `status == "conflict"` with both values in evidence; rep override via `/api/refine` clears it.
2. Oil said against gas seen on nameplate: conflict carries matching schema `target_item_id`,
   quote with `timeSeconds`, `speaker`, `turn_id`, and photo `file`; row turns to `conflict`;
   spoken correction clears the conflict; custom schema with no match keeps `target_item_id=None`.
3. Power rating 18 kW said against 24 kW seen on nameplate fires with both sources (for both
   Homeowner and Rep declarative statements), and clears on spoken correction to 24 kW.
4. Power rating 18 kW said against 18.5 kW seen stays quiet (within tolerance).
5. Trusted labels (`Installer`/`Customer`/`Homeowner`, any case) map directly to
   installer/homeowner with zero model calls, even when `Customer` asks all the questions
   (where word-based guessing would fail).
6. Generic diarized labels (`Speaker 1`/`Speaker 2`, `A`/`B`) still fall back to guessing.
7. Staying rules: verbatim single-turn quotes, questions never emit claims, unknowns stay unknown,
   no heater age flags (R1), no question marks in on-screen flag copy, no euro figures, no em dashes.

Run:
    python -m unittest reonic.listener.tests.test_t1_conflict_evidence -v
"""
from __future__ import annotations

import json
import re
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from typing import Any
from unittest import mock

from reonic import demo_server
from reonic.constraints import resolve_visit
from reonic.contract import PhotoTriage
from reonic.demo_server import AppState, make_handler
from reonic.listener import (
    analyze_listener_visit,
    build_incremental_listener_proposals,
    build_listener_proposals,
    extract_from_lines_offline,
    infer_speaker_roles_offline,
)
from reonic.schema import ReonicChecklistSchema
from reonic.visit_state import VisitSession

HOT_WATER_ITEM_ID = "c471ba62-0806-5e4d-9131-185f16d6cde8"
BOILER_NOTES_ITEM_ID = "d4af4152-9ee4-5e58-9dce-33e86e52124a"

_EUR_RE = re.compile(r"(?:\u20ac|\bEUR\b|\beuros?\b)", re.IGNORECASE)
_ACCUSATORY_RE = re.compile(
    r"\b(?:homeowner\s+is\s+wrong|lied|lying|liar|dishonest|false\s+claim|wrongly\s+claimed|falsely)\b",
    re.IGNORECASE,
)


def _make_clage_triage(file_name: str = "upload_clage_t1.jpg") -> dict[str, Any]:
    return {
        "file": file_name,
        "category": "heating_system",
        "primary_slot_part_id": "cf3dbd61-61e9-54ff-9df5-a0ab3b3e57a2",
        "quality": "good",
        "quality_issues": [],
        "hazards": [],
        "visual_facts": {
            "detail_visibility": "visible",
            "manufacturer": "CLAGE",
            "heater_fuel": "electric",
        },
        "bounding_boxes": [
            {"label": "CLAGE electric water heater", "box_2d": [120, 260, 540, 680], "severity": "info"}
        ],
        "one_line_reason": "Checked: shows electric water heater (visible)",
        "component_scope": "whole_asset",
        "capture_medium": "installed_physical_hardware",
    }


def _make_gas_nameplate_triage(
    file_name: str = "upload_np_24kw.jpg",
    *,
    rated_output_kw: float | None = 24.0,
) -> dict[str, Any]:
    vf: dict[str, Any] = {
        "detail_visibility": "visible",
        "nameplate_document_type": "manufacturer_nameplate",
        "nameplate_readable": "yes",
        "manufacturer": "THERMORA",
        "model": "HX-24 C",
        "manufacture_year": 1998,
        "heater_fuel": "gas",
    }
    if rated_output_kw is not None:
        vf["rated_output_kw"] = rated_output_kw
    return {
        "file": file_name,
        "category": "heating_nameplate",
        "primary_slot_part_id": "8ceb70a1-4dd0-5e68-8e48-87c0816fd9af",
        "quality": "good",
        "quality_issues": [],
        "hazards": [],
        "visual_facts": vf,
        "one_line_reason": "Checked: shows heating nameplate (THERMORA HX-24 C, SN 98-004417, visible)",
        "component_scope": "boiler_body",
        "capture_medium": "installed_physical_hardware",
    }


def _make_custom_unmatched_schema() -> ReonicChecklistSchema:
    return ReonicChecklistSchema(
        {
            "type": "h360Offer",
            "blocks": [
                {
                    "name": "Custom Block",
                    "segments": [
                        {
                            "name": "Custom Segment",
                            "items": [
                                {
                                    "id": "custom-roof-pitch-0001",
                                    "type": "Freetext",
                                    "title": "Roof pitch",
                                    "required": False,
                                }
                            ],
                        }
                    ],
                }
            ],
        }
    )


def _assert_staying_rules(tc: unittest.TestCase, flag: dict[str, Any]) -> None:
    blob = json.dumps(flag, ensure_ascii=False)
    tc.assertIsNone(_EUR_RE.search(blob), f"Currency leaked into flag: {blob}")
    tc.assertIsNone(_ACCUSATORY_RE.search(blob), f"Accusatory wording leaked into flag: {blob}")
    tc.assertNotIn("heater_age", str(flag.get("code") or "").lower())
    tc.assertNotIn("boiler_age", str(flag.get("code") or "").lower())
    text = str(flag.get("text") or "")
    tc.assertNotIn("\u2014", text, f"Em dash found in flag text: {text!r}")
    tc.assertNotIn("?", text, f"Question mark found in flag text: {text!r}")
    tc.assertFalse(flag.get("speak_aloud", False))


class TestT1ConflictEvidenceAndSpeakerLabels(unittest.TestCase):
    """Frozen acceptance suite for goals/reonic-listener-t1.md."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.schema = ReonicChecklistSchema.from_file(allow_synthetic_fallback=True)

    def test_01_clage_hot_water_conflict_has_full_evidence_turns_row_to_conflict_and_refine_clears(self) -> None:
        """CLAGE case: conflict carries item ID, turn_id, timeSeconds, speaker, photo file;
        checklist row switches from filled -> conflict with both values in evidence;
        rep correction through /api/refine clears the conflict and restores filled."""
        sentence = "We have a hot-water tank, it does everything."
        sess = VisitSession("t1_clage_case")
        # Simulate iOS /api/analyze segments (no turn_id supplied by client!)
        sess.transcript = {
            "meetingName": "CLAGE T1 Check",
            "segments": [
                {"speaker": "Installer", "timeSeconds": 6.0, "text": "How is your hot water supplied?"},
                {"speaker": "Customer", "timeSeconds": 12.0, "text": sentence},
            ],
        }
        p_clage = sess.add_photo("real04-instant-water-heater.jpg", "sha_clage_t1")
        p_clage.triage_status = "checked"
        p_clage.triage = _make_clage_triage(p_clage.file)

        props = build_listener_proposals(sess.transcript["segments"], sess.active_records(), llm=None)
        discs = props["active_discrepancies"]
        self.assertEqual([d["rule_id"] for d in discs], ["hot_water_tank_mismatch"])
        d = discs[0]
        self.assertEqual(d["target_item_id"], HOT_WATER_ITEM_ID)
        self.assertEqual(d["claim_evidence"]["quote"], sentence)
        self.assertTrue(d["claim_evidence"].get("turn_id"))
        self.assertEqual(d["claim_evidence"].get("timeSeconds"), 12.0)
        self.assertEqual(d["claim_evidence"].get("speaker"), "Customer")
        self.assertEqual(d["photo_evidence"].get("file"), p_clage.file)

        ok, info = sess.apply_listener_proposals(props, expected_revision=sess.revision)
        self.assertTrue(ok)
        self.assertEqual(info["rejected_unfaithful_quotes"], 0)
        self.assertEqual(info["rejected_inactive_photos"], 0)

        # Stage 3 previously filled the hot-water item as "Storage tank for hot water" (green).
        stage3_claims = {
            HOT_WATER_ITEM_ID: {
                "status": "filled",
                "value": ["Storage tank for hot water"],
                "confidence": 0.85,
                "evidence": [
                    {
                        "type": "transcript",
                        "timeSeconds": 12.0,
                        "speaker": "Customer",
                        "quote": sentence,
                    }
                ],
                "note": "Extracted from site-visit conversation.",
            }
        }
        triages = [
            PhotoTriage(**{k: v for k, v in p_clage.triage.items() if k in PhotoTriage.__dataclass_fields__})
        ]
        res = resolve_visit(
            schema=self.schema,
            photo_triages=triages,
            transcript_claims=stage3_claims,
            transcript_segments=sess.transcript["segments"],
            listener_discrepancies=sess.listener_discrepancies,
            check_stage="departure",
        )

        hw_flags = [f for f in res["flags"] if f.get("code") == "listener_hot_water_tank_mismatch"]
        self.assertEqual(len(hw_flags), 1, f"Expected hot-water conflict flag, got {res['flags']}")
        f_hw = hw_flags[0]
        self.assertEqual(f_hw["type"], "conflict")
        self.assertEqual(f_hw["target_item_id"], HOT_WATER_ITEM_ID)
        _assert_staying_rules(self, f_hw)

        tr_evs = [e for e in f_hw["evidence"] if e.get("type") == "transcript"]
        ph_evs = [e for e in f_hw["evidence"] if e.get("type") == "photo"]
        self.assertEqual(len(tr_evs), 1)
        self.assertEqual(len(ph_evs), 1)
        self.assertEqual(tr_evs[0]["quote"], sentence)
        self.assertTrue(tr_evs[0].get("turn_id"))
        self.assertEqual(tr_evs[0].get("timeSeconds"), 12.0)
        self.assertEqual(tr_evs[0].get("speaker"), "Customer")
        self.assertEqual(ph_evs[0].get("file"), p_clage.file)

        # Row MUST follow the conflict: status == "conflict" (not "filled") with both evidences kept.
        hw_row = res["items"][HOT_WATER_ITEM_ID]
        self.assertEqual(hw_row["status"], "conflict")
        row_ev_types = {e.get("type") for e in hw_row.get("evidence") or []}
        self.assertIn("transcript", row_ev_types)
        self.assertIn("photo", row_ev_types)

        # Rep correction through HTTP /api/refine clears the conflict and restores filled.
        state = AppState()
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
        port = server.server_address[1]
        base = f"http://127.0.0.1:{port}"
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        try:
            sid, tok = "t1_clage_http", "t1_clage_visit_token_0123456789"
            with state.store._lock:
                s_http = state.store.get_or_create(sid, mode="catalog")
                s_http.access_token = tok
                s_http.transcript = dict(sess.transcript)
                rec = s_http.add_photo(p_clage.file, "sha_clage_http", triage_status="checked")
                rec.triage = _make_clage_triage(rec.file)
                props_h = build_listener_proposals(s_http.transcript["segments"], s_http.active_records(), llm=None)
                s_http.apply_listener_proposals(props_h, expected_revision=s_http.revision)
                res_init = demo_server._rebuild_visit_result_in_lock(state, s_http, check_stage="departure")
                s_http.commit_visit_result(s_http.revision, res_init)
                self.assertEqual(s_http.result["items"][HOT_WATER_ITEM_ID]["status"], "conflict")

            req = urllib.request.Request(
                base + "/api/refine",
                data=json.dumps(
                    {
                        "session_id": sid,
                        "overrides": {
                            HOT_WATER_ITEM_ID: {
                                "value": ["Instantaneous water heater"],
                                "status": "filled",
                                "note": "Rep confirmed CLAGE instantaneous unit on site",
                            }
                        },
                        "check_stage": "departure",
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Visit-Token": tok},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                ref = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(ref["committed"])
            self.assertEqual(ref["result"]["items"][HOT_WATER_ITEM_ID]["status"], "filled")
            self.assertEqual(ref["result"]["items"][HOT_WATER_ITEM_ID]["value"], ["Instantaneous water heater"])
            remaining_hw = [
                f for f in ref["result"]["flags"] if f.get("code") == "listener_hot_water_tank_mismatch"
            ]
            self.assertEqual(remaining_hw, [])
        finally:
            server.shutdown()
            server.server_close()

    def test_02_oil_said_against_gas_seen_carries_time_speaker_item_id_and_custom_schema_keeps_none(self) -> None:
        """Oil said against gas nameplate seen: carries timeSeconds, speaker, turn_id, photo file,
        matching item ID, flips row to conflict, clears on spoken correction, and keeps None on unmatched custom schema."""
        sess = VisitSession("t1_oil_vs_gas")
        sess.append_turn("What kind of heating do you have now?", speaker="Rep", time_seconds=8.0)
        t_oil = sess.append_turn(
            "We heat with oil, the tank is in the cellar.",
            speaker="Homeowner",
            time_seconds=12.0,
        )
        p_np = sess.add_photo("02-heater-nameplate.jpg", "sha_np_oil_gas")
        p_np.triage_status = "checked"
        p_np.triage = _make_gas_nameplate_triage(p_np.file, rated_output_kw=24.0)

        props = build_incremental_listener_proposals(
            [t_oil],
            sess.active_records(),
            recent_context=sess.transcript["segments"][:-1],
            prior_segments=sess.transcript["segments"][:-1],
            llm=None,
        )
        self.assertEqual([d["rule_id"] for d in props["active_discrepancies"]], ["heater_fuel_mismatch"])
        d = props["active_discrepancies"][0]
        self.assertEqual(d["target_item_id"], BOILER_NOTES_ITEM_ID)
        self.assertEqual(d["claim_evidence"]["turn_id"], t_oil["turn_id"])
        self.assertEqual(d["claim_evidence"].get("timeSeconds"), 12.0)
        self.assertEqual(d["claim_evidence"].get("speaker"), "Homeowner")
        self.assertEqual(d["photo_evidence"].get("file"), p_np.file)

        ok, _ = sess.apply_listener_proposals(props, expected_revision=sess.revision)
        self.assertTrue(ok)

        triages = [
            PhotoTriage(**{k: v for k, v in p_np.triage.items() if k in PhotoTriage.__dataclass_fields__})
        ]
        res = resolve_visit(
            schema=self.schema,
            photo_triages=triages,
            transcript_claims={},
            transcript_segments=sess.transcript["segments"],
            listener_discrepancies=sess.listener_discrepancies,
            check_stage="departure",
        )
        fuel_flags = [f for f in res["flags"] if f.get("code") == "listener_heater_fuel_mismatch"]
        self.assertEqual(len(fuel_flags), 1)
        f_fuel = fuel_flags[0]
        self.assertEqual(f_fuel["target_item_id"], BOILER_NOTES_ITEM_ID)
        _assert_staying_rules(self, f_fuel)
        tr_ev = next(e for e in f_fuel["evidence"] if e.get("type") == "transcript")
        ph_ev = next(e for e in f_fuel["evidence"] if e.get("type") == "photo")
        self.assertIn("heat with oil", tr_ev["quote"].lower())
        self.assertEqual(tr_ev.get("timeSeconds"), 12.0)
        self.assertEqual(tr_ev.get("speaker"), "Homeowner")
        self.assertEqual(tr_ev.get("turn_id"), t_oil["turn_id"])
        self.assertEqual(ph_ev.get("file"), p_np.file)
        self.assertEqual(res["items"][BOILER_NOTES_ITEM_ID]["status"], "conflict")

        # Custom schema with no matching boiler/fuel item MUST keep target_item_id=None
        res_custom = resolve_visit(
            schema=_make_custom_unmatched_schema(),
            photo_triages=triages,
            transcript_claims={},
            transcript_segments=sess.transcript["segments"],
            listener_discrepancies=sess.listener_discrepancies,
            check_stage="departure",
        )
        custom_fuel_flags = [f for f in res_custom["flags"] if f.get("code") == "listener_heater_fuel_mismatch"]
        self.assertEqual(len(custom_fuel_flags), 1)
        self.assertIsNone(custom_fuel_flags[0]["target_item_id"])

        # Spoken correction clears the oil-vs-gas conflict on incremental append_segment path
        prior_before_fix = list(sess.transcript["segments"])
        t_fix = sess.append_turn(
            "Sorry, I mixed that up: it is gas, the oil tank was taken out a long time ago.",
            speaker="Homeowner",
            time_seconds=60.0,
        )
        props_fix = build_incremental_listener_proposals(
            [t_fix],
            sess.active_records(),
            recent_context=prior_before_fix[-6:],
            prior_segments=prior_before_fix,
            llm=None,
        )
        ok_fix, _ = sess.apply_listener_proposals(props_fix, expected_revision=sess.revision)
        self.assertTrue(ok_fix)
        self.assertEqual(
            [d for d in sess.listener_discrepancies if d.get("rule_id") == "heater_fuel_mismatch"],
            [],
        )

    def test_03_power_rating_18kw_said_against_24kw_seen_fires_and_clears_on_correction(self) -> None:
        """18 kW said against 24 kW seen on nameplate fires with full evidence and turns row to conflict,
        both for Rep and Homeowner declarative statements, and clears on spoken correction to 24 kW."""
        for speaker_lbl, utterance in (
            ("Rep", "For the existing boiler record, its rated heat output is 18 kW."),
            ("Homeowner", "Our existing gas boiler has a rated heat output of 18 kW."),
        ):
            with self.subTest(speaker=speaker_lbl):
                sess = VisitSession(f"t1_power_18_vs_24_{speaker_lbl}")
                t_pow = sess.append_turn(utterance, speaker=speaker_lbl, time_seconds=12.0)
                p_np = sess.add_photo("02-heater-nameplate.jpg", f"sha_np_{speaker_lbl}")
                p_np.triage_status = "checked"
                p_np.triage = _make_gas_nameplate_triage(p_np.file, rated_output_kw=24.0)

                props = build_incremental_listener_proposals(
                    [t_pow],
                    sess.active_records(),
                    recent_context=[],
                    prior_segments=[],
                    llm=None,
                )
                self.assertEqual(
                    [d["rule_id"] for d in props["active_discrepancies"]],
                    ["heater_power_mismatch"],
                )
                d = props["active_discrepancies"][0]
                self.assertEqual(d["target_item_id"], BOILER_NOTES_ITEM_ID)
                self.assertIn("18 kW", d["claim_evidence"]["quote"])
                self.assertEqual(d["claim_evidence"]["turn_id"], t_pow["turn_id"])
                self.assertEqual(d["claim_evidence"].get("timeSeconds"), 12.0)
                self.assertEqual(d["claim_evidence"].get("speaker"), speaker_lbl)
                self.assertEqual(d["photo_evidence"].get("file"), p_np.file)
                self.assertIn("24 kW", json.dumps(d))

                ok, info = sess.apply_listener_proposals(props, expected_revision=sess.revision)
                self.assertTrue(ok)
                self.assertEqual(info["rejected_unfaithful_quotes"], 0)
                self.assertEqual(info["rejected_inactive_photos"], 0)

                triages = [
                    PhotoTriage(**{k: v for k, v in p_np.triage.items() if k in PhotoTriage.__dataclass_fields__})
                ]
                res = resolve_visit(
                    schema=self.schema,
                    photo_triages=triages,
                    transcript_claims={},
                    transcript_segments=sess.transcript["segments"],
                    listener_discrepancies=sess.listener_discrepancies,
                    check_stage="departure",
                )
                pow_flags = [f for f in res["flags"] if f.get("code") == "listener_heater_power_mismatch"]
                self.assertEqual(len(pow_flags), 1)
                f_pow = pow_flags[0]
                self.assertEqual(f_pow["target_item_id"], BOILER_NOTES_ITEM_ID)
                _assert_staying_rules(self, f_pow)
                tr_ev = next(e for e in f_pow["evidence"] if e.get("type") == "transcript")
                ph_ev = next(e for e in f_pow["evidence"] if e.get("type") == "photo")
                self.assertEqual(tr_ev.get("timeSeconds"), 12.0)
                self.assertEqual(tr_ev.get("speaker"), speaker_lbl)
                self.assertEqual(tr_ev.get("turn_id"), t_pow["turn_id"])
                self.assertEqual(ph_ev.get("file"), p_np.file)
                self.assertIn("24 kW", f_pow["text"])
                self.assertEqual(res["items"][BOILER_NOTES_ITEM_ID]["status"], "conflict")

                # Spoken correction to 24 kW clears the power mismatch
                prior_before_fix = list(sess.transcript["segments"])
                t_fix = sess.append_turn(
                    "Correction to my earlier statement: this boiler's nameplate states a rated heat output of 24 kW, not 18 kW.",
                    speaker=speaker_lbl,
                    time_seconds=34.0,
                )
                props_fix = build_incremental_listener_proposals(
                    [t_fix],
                    sess.active_records(),
                    recent_context=prior_before_fix[-6:],
                    prior_segments=prior_before_fix,
                    llm=None,
                )
                ok_fix, _ = sess.apply_listener_proposals(props_fix, expected_revision=sess.revision)
                self.assertTrue(ok_fix)
                self.assertEqual(
                    [x for x in sess.listener_discrepancies if x.get("rule_id") == "heater_power_mismatch"],
                    [],
                )

    def test_04_power_rating_18_against_18_5_stays_quiet_and_questions_or_non_boiler_kw_ignored(self) -> None:
        """18 kW said against 18.5 kW seen is within tolerance and stays quiet;
        questions and PV kWp / battery kWh / wallbox kW never fire a boiler power mismatch."""
        sess = VisitSession("t1_power_tol")
        sess.append_turn(
            "Our existing boiler has a rated heat output of 18 kW.",
            speaker="Customer",
            time_seconds=15.0,
        )
        p_np = sess.add_photo("np_18_5kw.jpg", "sha_np_185")
        p_np.triage_status = "checked"
        p_np.triage = _make_gas_nameplate_triage(p_np.file, rated_output_kw=18.5)

        props = build_listener_proposals(sess.transcript["segments"], sess.active_records(), llm=None)
        self.assertEqual(
            [d for d in props["active_discrepancies"] if d["rule_id"] == "heater_power_mismatch"],
            [],
        )

        # Question is never a claim; PV kWp / battery kWh / EV wallbox 11 kW never trigger boiler power mismatch
        sess_q = VisitSession("t1_power_non_boiler")
        sess_q.append_turn("Is the existing boiler rated at 18 kW?", speaker="Customer", time_seconds=10.0)
        sess_q.append_turn("We want a 10 kWp solar roof, a 10 kWh battery, and an 11 kW wallbox.", speaker="Customer", time_seconds=20.0)
        p_24 = sess_q.add_photo("np_24kw.jpg", "sha_np_24_q")
        p_24.triage_status = "checked"
        p_24.triage = _make_gas_nameplate_triage(p_24.file, rated_output_kw=24.0)

        props_q = build_listener_proposals(sess_q.transcript["segments"], sess_q.active_records(), llm=None)
        self.assertEqual(
            [d for d in props_q["active_discrepancies"] if d["rule_id"] == "heater_power_mismatch"],
            [],
        )

    def test_05_installer_customer_and_homeowner_labels_trusted_with_no_model_call(self) -> None:
        """Installer/Customer (any case) and Homeowner labels map deterministically with zero model calls,
        even when Customer asks the diagnostic questions so word-based heuristics would guess wrong."""
        # Deliberately inverted word cues: Customer asks installer-style questions; Installer uses "we have"/"we install".
        segs = [
            {
                "turn_id": "t1",
                "timeSeconds": 5.0,
                "speaker": "Customer",
                "text": "How old is your heat pump model? Do you have a battery option?",
            },
            {
                "turn_id": "t2",
                "timeSeconds": 11.0,
                "speaker": "Customer",
                "text": "What kind of roof works best? How many square meters do you need?",
            },
            {
                "turn_id": "t3",
                "timeSeconds": 18.0,
                "speaker": "Installer",
                "text": "We have a standard heat pump line and our house visits cover the roof and meter cabinet.",
            },
            {
                "turn_id": "t4",
                "timeSeconds": 25.0,
                "speaker": "Customer",
                "text": "We heat with oil, the tank is in the cellar.",
            },
        ]

        # 1. infer_speaker_roles_offline trusts the labels even with inverted question/statement cues
        roles_off = infer_speaker_roles_offline(segs)
        self.assertEqual(roles_off.get("Installer"), "installer")
        self.assertEqual(roles_off.get("Customer"), "homeowner")

        # Case insensitivity + Homeowner alias
        mixed_case_segs = [
            {"turn_id": "m1", "timeSeconds": 1.0, "speaker": "INSTALLER", "text": "We have a new boiler."},
            {"turn_id": "m2", "timeSeconds": 2.0, "speaker": "customer", "text": "Do you have a free slot?"},
            {"turn_id": "m3", "timeSeconds": 3.0, "speaker": "Homeowner", "text": "How old is your warranty?"},
        ]
        roles_mc = infer_speaker_roles_offline(mixed_case_segs)
        self.assertEqual(roles_mc.get("INSTALLER"), "installer")
        self.assertEqual(roles_mc.get("customer"), "homeowner")
        self.assertEqual(roles_mc.get("Homeowner"), "homeowner")

        # 2. extract_from_lines_offline assigns trusted roles to EVERY turn and blocks questions/installer claims
        norm_lines = [
            {
                "line_id": s["turn_id"],
                "turn_id": s["turn_id"],
                "ts_sec": s["timeSeconds"],
                "speaker_raw": s["speaker"],
                "text": s["text"],
            }
            for s in segs
        ]
        extracted, _ = extract_from_lines_offline(norm_lines)
        role_by_id = {t["line_id"]: t["speaker_role"] for t in extracted["speaker_turns"]}
        self.assertEqual(role_by_id["t1"], "homeowner")
        self.assertEqual(role_by_id["t2"], "homeowner")
        self.assertEqual(role_by_id["t3"], "installer")
        self.assertEqual(role_by_id["t4"], "homeowner")
        # Questions t1/t2 emit 0 claims; Installer turn t3 emits 0 homeowner claims; Customer t4 emits oil claim
        self.assertEqual([c["line_id"] for c in extracted["claims"]], ["t4"])

        # 3. analyze_listener_visit applies trusted roles with zero model calls
        with mock.patch("reonic.pipeline.fast_classify_speaker_roles_gemini", side_effect=AssertionError("Must not call model")):
            analysis = analyze_listener_visit(segs, [], llm=None)
        self.assertEqual(analysis["speaker_roles"].get("Installer"), "installer")
        self.assertEqual(analysis["speaker_roles"].get("Customer"), "homeowner")

    def test_06_generic_speaker_labels_still_use_word_based_guess(self) -> None:
        """Generic labels like Speaker 1 / Speaker 2 and A / B still fall back to word-based role guessing."""
        for inst_lbl, ho_lbl in (("Speaker 1", "Speaker 2"), ("A", "B")):
            with self.subTest(installer=inst_lbl, homeowner=ho_lbl):
                segs = [
                    {
                        "turn_id": "g1",
                        "timeSeconds": 5.0,
                        "speaker": inst_lbl,
                        "text": "Let me check your boiler. What kind of heating do you have?",
                    },
                    {
                        "turn_id": "g2",
                        "timeSeconds": 10.0,
                        "speaker": inst_lbl,
                        "text": "Can I take a photo of the meter cabinet? Let me measure the door width.",
                    },
                    {
                        "turn_id": "g3",
                        "timeSeconds": 15.0,
                        "speaker": ho_lbl,
                        "text": "Our house was built in 1986 and our boiler runs on gas.",
                    },
                    {
                        "turn_id": "g4",
                        "timeSeconds": 22.0,
                        "speaker": ho_lbl,
                        "text": "We have a hot-water tank and we definitely want a battery.",
                    },
                ]
                roles = infer_speaker_roles_offline(segs)
                self.assertEqual(roles.get(inst_lbl), "installer")
                self.assertEqual(roles.get(ho_lbl), "homeowner")


if __name__ == "__main__":
    unittest.main()
