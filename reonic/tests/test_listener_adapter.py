"""Offline unit and SiteGate seam integration tests for `reonic/listener/`.

Runs 100% offline with a stub `llm` (zero network calls, zero private Reonic data):
    python -m unittest reonic.tests.test_listener_adapter
"""
from __future__ import annotations

import json
import re
import unittest
from types import SimpleNamespace
from typing import Any
from unittest import mock

from reonic.constraints import resolve_visit
from reonic.contract import PhotoTriage
from reonic.demo_server import _build_export_doc_in_lock
from reonic.listener import (
    analyze_listener_visit,
    build_listener_proposals,
    coerce_meter_cabinet_replacement,
    compute_planner_values,
    equipment_spec_to_model_lookup,
    evaluate_crosschecks,
    extract_from_lines_llm,
    extract_from_lines_offline,
    make_sitegate_llm,
    normalize_photo_finding,
    prune_superseded,
    sanitize_discrepancy,
    sanitize_extraction_result,
)
from reonic.partners import resolve_equipment_spec_from_pages
from reonic.schema import ReonicChecklistSchema
from reonic.visit_state import VisitSession

_EUR_RE = re.compile(r"(?:\u20ac|\bEUR\b|\beuros?\b)", re.IGNORECASE)
_OPEN_COVER_RE = re.compile(
    r"(?<!\bnot\s)(?<!\bnever\s)\b(?:open|remove|lift|unseal|look\s+behind)\s+"
    r"(?:the\s+)?(?:sealed\s+|closed\s+|lower\s+|front\s+){0,3}(?:cover|flap|panel|seal)\b",
    re.IGNORECASE,
)


def _assert_no_currency_anywhere(tc: unittest.TestCase, payload: Any) -> None:
    blob = json.dumps(payload, ensure_ascii=False)
    tc.assertNotIn("\u20ac", blob, f"Euro sign leaked into output: {blob}")
    tc.assertIsNone(_EUR_RE.search(blob), f"Currency text leaked into output: {blob}")


class TestSiteGateListenerAdapter(unittest.TestCase):
    """End-to-end SiteGate seam tests with VisitSession and stub LLM (offline)."""

    def test_visit_session_adapter_apply_proposals_and_resolve_visit_with_stub_llm(self) -> None:
        """Build VisitSession, add segments + active photos, run adapter with stub llm,
        apply via apply_listener_proposals, and assert accepted with 0 quote/photo rejections."""
        sess = VisitSession("visit_stub_01")
        t_q = sess.append_turn(
            "How is the meter cabinet and roof looking?",
            source="transcript",
            speaker="Speaker 1",
            time_seconds=10.0,
        )
        t_cab = sess.append_turn(
            "Our meter cabinet was modernized recently with automatic circuit breakers.",
            source="transcript",
            speaker="Speaker 2",
            time_seconds=15.0,
        )
        # Also include an untimed voice note (timeSeconds=None) to verify zero crash on untimed turns!
        t_roof = sess.append_turn(
            "Our roof has standard clay pantiles and was redone ten years ago.",
            source="voice_note",
            speaker="Voice note (unattributed)",
            time_seconds=None,
        )

        p_cab = sess.add_photo("cabinet_old.jpg", "sha_cab_1", object_label="main_meter")
        p_cab.triage_status = "checked"
        p_cab.triage = PhotoTriage(
            file="cabinet_old.jpg",
            category="meter_cabinet",
            primary_slot_part_id="none",
            quality="good",
            hazards=["wooden_meter_board", "porcelain_screw_fuses"],
            cabinet_inspection={
                "shows": "meter_cabinet",
                "fuses": "screw_in_diazed_or_neozed",
                "replacement_likely_for_pv_or_heat_pump": "yes",
                "photo_usable": "good",
            },
            one_line_reason="Legacy wooden meter board with screw-in fuses",
        ).to_dict()

        p_roof = sess.add_photo("roof_corrugated.jpg", "sha_roof_1", object_label="primary")
        p_roof.triage_status = "checked"
        p_roof.triage = PhotoTriage(
            file="roof_corrugated.jpg",
            category="roof_surface",
            primary_slot_part_id="none",
            quality="good",
            hazards=["asbestos_suspected"],
            visual_facts={"tile_type": "Other"},
            one_line_reason="Corrugated grey fibre-cement roof sheets",
        ).to_dict()

        stub_calls: list[dict[str, Any]] = []

        def _stub_llm(system_prompt: str, user_prompt: str, json_schema: dict[str, Any] | None = None) -> dict[str, Any]:
            stub_calls.append({"system_len": len(system_prompt), "user_len": len(user_prompt)})
            return {
                "speaker_turns": [
                    {"line_id": t_q["turn_id"], "speaker_role": "installer", "role_confidence": 0.95, "is_question": True},
                    {"line_id": t_cab["turn_id"], "speaker_role": "homeowner", "role_confidence": 0.96, "is_question": False},
                    {"line_id": t_roof["turn_id"], "speaker_role": "homeowner", "role_confidence": 0.92, "is_question": False},
                ],
                "claims": [
                    {
                        "claim_key": "meter_cabinet_status",
                        "value_display": "Modernized meter cabinet",
                        "normalized_json": json.dumps({"modernized": True, "replacement_expected": False}),
                        "quote": "Our meter cabinet was modernized recently",
                        "context_quote": t_q["text"],
                        "line_id": t_cab["turn_id"],
                        "confidence": 0.94,
                    },
                    {
                        "claim_key": "fuse_situation",
                        "value_display": "Automatic circuit breakers",
                        "normalized_json": json.dumps({"fuse_type": "automatic", "main_fuse_amps": None}),
                        "quote": "automatic circuit breakers",
                        "context_quote": "",
                        "line_id": t_cab["turn_id"],
                        "confidence": 0.94,
                    },
                    {
                        "claim_key": "roof_type",
                        "value_display": "Clay pantiles",
                        "normalized_json": json.dumps({"material": "pantile", "asbestos_risk": False}),
                        "quote": "Our roof has standard clay pantiles",
                        "context_quote": "",
                        "line_id": t_roof["turn_id"],
                        "confidence": 0.91,
                    },
                ],
                "site_measurements": [],
                "checklist_updates": [],
            }

        proposals = build_listener_proposals(
            sess.transcript["segments"],
            sess.active_records(),
            llm=_stub_llm,
        )
        self.assertEqual(len(stub_calls), 1)
        discs = proposals["active_discrepancies"]
        rule_ids = {d["rule_id"] for d in discs}
        self.assertIn("fuse_type_mismatch", rule_ids)
        self.assertIn("meter_cabinet_vs_claim", rule_ids)
        self.assertIn("roof_asbestos_warning", rule_ids)

        # Feed directly into SiteGate's strict seam!
        ok, info = sess.apply_listener_proposals(proposals, expected_revision=sess.revision)
        self.assertTrue(ok)
        self.assertEqual(info["rejected_unfaithful_quotes"], 0)
        self.assertEqual(info["rejected_inactive_photos"], 0)
        self.assertEqual(info["accepted_discrepancies"], len(discs))
        self.assertGreaterEqual(info["accepted_discrepancies"], 3)

        active_ids = {p_cab.photo_id, p_roof.photo_id}
        turn_ids = {t_cab["turn_id"], t_roof["turn_id"]}
        for d in sess.listener_discrepancies:
            self.assertFalse(d["speak_aloud"])
            self.assertNotIn("\u2014", d["banner_text"])
            self.assertNotIn("confirm privately", d["banner_text"].lower())
            self.assertGreaterEqual(len(d["claim_evidence"]["quote"]), 8)
            self.assertIn(d["claim_evidence"]["turn_id"], turn_ids)
            self.assertEqual(d["verified_turn_id"], d["claim_evidence"]["turn_id"])
            self.assertIn(d["photo_evidence"]["photo_id"], active_ids)
            self.assertIsNone(_OPEN_COVER_RE.search(json.dumps(d)))
        _assert_no_currency_anywhere(self, proposals)

        # Verify seamless merge into SiteGate's resolve_visit() flags (even with synthetic schema fallback!)
        schema = ReonicChecklistSchema.from_file(allow_synthetic_fallback=True)
        triages = [
            PhotoTriage(**{k: v for k, v in rec.triage.items() if k in PhotoTriage.__dataclass_fields__})
            for rec in sess.active_records()
            if rec.triage
        ]
        res = resolve_visit(
            schema=schema,
            photo_triages=triages,
            transcript_claims={},
            transcript_segments=sess.transcript["segments"],
            listener_discrepancies=sess.listener_discrepancies,
        )
        flag_codes = {f["code"] for f in res["flags"]}
        self.assertIn("listener_fuse_type_mismatch", flag_codes)
        self.assertIn("listener_meter_cabinet_vs_claim", flag_codes)
        self.assertIn("listener_roof_asbestos_warning", flag_codes)

    def test_proposal_on_superseded_photo_is_rejected_and_adapter_ignores_superseded(self) -> None:
        """A proposal targeting a superseded photo is rejected by apply_listener_proposals,
        and build_listener_proposals never emits proposals referencing superseded photos."""
        sess = VisitSession("visit_superseded")
        t1 = sess.append_turn(
            "Our meter cabinet was modernized recently with automatic circuit breakers.",
            source="transcript",
            speaker="Speaker 2",
            time_seconds=20.0,
        )
        old_photo = sess.add_photo("old_cab.jpg", "sha_old", object_label="main_meter")
        old_photo.triage_status = "checked"
        old_photo.triage = {
            "file": "old_cab.jpg",
            "category": "meter_cabinet",
            "quality": "good",
            "hazards": ["wooden_meter_board", "porcelain_screw_fuses"],
            "cabinet_inspection": {
                "fuses": "screw_in_diazed_or_neozed",
                "replacement_likely_for_pv_or_heat_pump": "yes",
            },
        }
        # Retake supersedes old_photo with a clean modern open cabinet photo!
        new_photo = sess.add_photo(
            "new_cab.jpg",
            "sha_new",
            supersedes_photo_id=old_photo.photo_id,
            object_label="main_meter",
        )
        new_photo.triage_status = "checked"
        new_photo.triage = {
            "file": "new_cab.jpg",
            "category": "meter_cabinet",
            "quality": "good",
            "hazards": [],
            "visual_facts": {"lower_part_visible": "yes", "seal_on_lower_cover": "no"},
            "cabinet_inspection": {
                "fuses": "circuit_breakers",
                "replacement_likely_for_pv_or_heat_pump": "no",
            },
        }
        self.assertEqual(sess.photo_records[old_photo.photo_id].status, "superseded")
        self.assertEqual(sess.photo_records[new_photo.photo_id].status, "active")

        # 1. Explicit stale proposal referencing the superseded photo_id MUST be rejected by SiteGate!
        stale_proposal = {
            "active_discrepancies": [
                {
                    "rule_id": "meter_cabinet_vs_claim",
                    "code": "listener_meter_cabinet_vs_claim",
                    "text": "Stale discrepancy on superseded photo",
                    "claim_evidence": {
                        "turn_id": t1["turn_id"],
                        "quote": "meter cabinet was modernized recently",
                    },
                    "photo_evidence": {
                        "photo_id": old_photo.photo_id,
                        "file": old_photo.file,
                    },
                }
            ]
        }
        ok, info = sess.apply_listener_proposals(stale_proposal, expected_revision=sess.revision)
        self.assertTrue(ok)
        self.assertEqual(info["rejected_inactive_photos"], 1)
        self.assertEqual(info["accepted_discrepancies"], 0)
        self.assertEqual(sess.listener_discrepancies, [])

        # 2. Even if caller accidentally passes ALL photo_records (superseded + active) to adapter,
        # adapter filters out superseded photos and produces zero stale proposals!
        def _stub_llm(_sys: str, _usr: str, _schema: Any = None) -> dict[str, Any]:
            return {
                "speaker_turns": [
                    {"line_id": t1["turn_id"], "speaker_role": "homeowner", "role_confidence": 0.95, "is_question": False},
                ],
                "claims": [
                    {
                        "claim_key": "meter_cabinet_status",
                        "value_display": "Modernized meter cabinet",
                        "normalized_json": json.dumps({"modernized": True, "replacement_expected": False}),
                        "quote": "Our meter cabinet was modernized recently",
                        "context_quote": "",
                        "line_id": t1["turn_id"],
                        "confidence": 0.9,
                    }
                ],
                "site_measurements": [],
                "checklist_updates": [],
            }

        props = build_listener_proposals(
            sess.transcript["segments"],
            list(sess.photo_records.values()),
            llm=_stub_llm,
        )
        self.assertEqual(props["active_discrepancies"], [])
        ok2, info2 = sess.apply_listener_proposals(props, expected_revision=sess.revision)
        self.assertTrue(ok2)
        self.assertEqual(info2["rejected_inactive_photos"], 0)
        self.assertEqual(info2["rejected_unfaithful_quotes"], 0)

    def test_prune_superseded_drops_accepted_discrepancy_after_retake_and_export_does_not_cite_it(self) -> None:
        """Accept a photo-backed discrepancy, supersede its photo, prune, and verify export never cites it."""
        sess = VisitSession("visit_retake_prune_export")
        sess.append_turn(
            "Our meter cabinet was modernized recently with automatic circuit breakers, and our roof has standard clay pantiles.",
            source="transcript",
            speaker="Speaker 2",
            time_seconds=20.0,
        )
        sess.append_turn("What is the spacing from this wall to the adjacent property window?", speaker="Speaker 1", time_seconds=40.0)
        sess.append_turn("It's about 6 metres to the side boundary window.", speaker="Speaker 2", time_seconds=45.0)
        sess.append_turn("Let me check with the laser meter.", speaker="Speaker 1", time_seconds=48.0)
        sess.append_turn("Laser measured 3.60 m to the neighbour's side window.", speaker="Speaker 1", time_seconds=55.0)

        old_cab = sess.add_photo("old_cab_retake.jpg", "sha_old_cab", object_label="main_meter")
        old_cab.triage_status = "checked"
        old_cab.triage = PhotoTriage(
            file="old_cab_retake.jpg",
            category="meter_cabinet",
            primary_slot_part_id="none",
            quality="good",
            hazards=["wooden_meter_board", "porcelain_screw_fuses"],
            cabinet_inspection={
                "shows": "meter_cabinet",
                "fuses": "screw_in_diazed_or_neozed",
                "replacement_likely_for_pv_or_heat_pump": "yes",
                "photo_usable": "good",
            },
            one_line_reason="Legacy wooden meter board with screw-in fuses",
        ).to_dict()

        roof_photo = sess.add_photo("roof_still_active.jpg", "sha_roof_act", object_label="roof_south")
        roof_photo.triage_status = "checked"
        roof_photo.triage = PhotoTriage(
            file="roof_still_active.jpg",
            category="roof_surface",
            primary_slot_part_id="none",
            quality="good",
            hazards=["asbestos_suspected"],
            visual_facts={"tile_type": "Other"},
            one_line_reason="Corrugated grey fibre-cement roof sheets",
        ).to_dict()

        # 1. Discrepancies on old_cab, roof_photo, and measurement-only are accepted.
        props = build_listener_proposals(sess.transcript["segments"], sess.active_records(), llm=None)
        ok, info = sess.apply_listener_proposals(props, expected_revision=sess.revision)
        self.assertTrue(ok)
        self.assertEqual(info["rejected_inactive_photos"], 0)
        accepted_rules = {d["rule_id"] for d in sess.listener_discrepancies}
        self.assertIn("meter_cabinet_vs_claim", accepted_rules)
        self.assertIn("fuse_type_mismatch", accepted_rules)
        self.assertIn("roof_asbestos_warning", accepted_rules)
        self.assertIn("hp_distance_estimate_vs_measurement", accepted_rules)

        # 2. Retake supersedes old_cab with a clean modern cabinet photo.
        new_cab = sess.add_photo(
            "new_cab_clean.jpg",
            "sha_new_cab",
            supersedes_photo_id=old_cab.photo_id,
            object_label="main_meter",
        )
        new_cab.triage_status = "checked"
        new_cab.triage = PhotoTriage(
            file="new_cab_clean.jpg",
            category="meter_cabinet",
            primary_slot_part_id="none",
            quality="good",
            hazards=[],
            visual_facts={"lower_part_visible": "yes", "seal_on_lower_cover": "no"},
            cabinet_inspection={
                "shows": "meter_cabinet",
                "fuses": "circuit_breakers",
                "replacement_likely_for_pv_or_heat_pump": "no",
                "photo_usable": "good",
            },
            one_line_reason="Modern meter cabinet with circuit breakers",
        ).to_dict()

        # 3. Fast upload rebuild prunes superseded listener discrepancies against active photo IDs.
        sess.listener_discrepancies = prune_superseded(
            sess.listener_discrepancies,
            {r.photo_id for r in sess.active_records()},
        )
        remaining_rules = {d["rule_id"] for d in sess.listener_discrepancies}
        self.assertNotIn("meter_cabinet_vs_claim", remaining_rules)
        self.assertNotIn("fuse_type_mismatch", remaining_rules)
        # Unrelated active photo discrepancy and measurement-only discrepancy survive pruning.
        self.assertIn("roof_asbestos_warning", remaining_rules)
        self.assertIn("hp_distance_estimate_vs_measurement", remaining_rules)

        # 4. Rebuild visit result and export document -> export MUST NOT cite old_cab or its pruned discrepancies.
        schema = ReonicChecklistSchema.from_file(allow_synthetic_fallback=True)
        active_triages = [
            PhotoTriage(**{k: v for k, v in rec.triage.items() if k in PhotoTriage.__dataclass_fields__})
            for rec in sess.active_records()
            if rec.triage
        ]
        rebuilt = resolve_visit(
            schema=schema,
            photo_triages=active_triages,
            transcript_claims={},
            transcript_segments=sess.transcript["segments"],
            listener_discrepancies=sess.listener_discrepancies,
        )
        ok_commit, _ = sess.commit_visit_result(sess.revision, rebuilt)
        self.assertTrue(ok_commit)

        export_doc = _build_export_doc_in_lock(SimpleNamespace(schema=schema), sess.visit_id, sess)
        export_blob = json.dumps(export_doc, ensure_ascii=False)
        cited_sections_blob = json.dumps(
            {
                "items": export_doc["items"],
                "imageSlots": export_doc["imageSlots"],
                "flags": export_doc["flags"],
                "on_site_hints": export_doc["on_site_hints"],
                "listener_discrepancies": export_doc["listener_discrepancies"],
                "risk_impact_summary": export_doc["risk_impact_summary"],
            },
            ensure_ascii=False,
        )
        self.assertNotIn(old_cab.photo_id, cited_sections_blob)
        self.assertNotIn(old_cab.file, export_blob)
        self.assertNotIn("meter_cabinet_vs_claim", export_blob)
        self.assertNotIn("fuse_type_mismatch", export_blob)
        # Still cites the remaining active-photo and measurement-only discrepancies.
        self.assertIn("roof_asbestos_warning", cited_sections_blob)
        self.assertIn("hp_distance_estimate_vs_measurement", cited_sections_blob)

    def test_question_turn_produces_no_claim_stub_llm_and_offline(self) -> None:
        """A question is NEVER a claim — neither installer questions nor homeowner questions."""
        sess = VisitSession("visit_q")
        t_inst_q = sess.append_turn(
            "Is your gas boiler around 30 years old?",
            source="transcript",
            speaker="Speaker 1",
            time_seconds=12.0,
        )
        t_ho_q = sess.append_turn(
            "Could our gas boiler be 30 years old?",
            source="transcript",
            speaker="Speaker 2",
            time_seconds=16.0,
        )

        # Stub LLM deliberately attempts to emit claims on BOTH question turns -> sanitizer MUST drop both!
        def _aggressive_stub(_sys: str, _usr: str, _schema: Any = None) -> dict[str, Any]:
            return {
                "speaker_turns": [
                    {"line_id": t_inst_q["turn_id"], "speaker_role": "installer", "role_confidence": 0.9, "is_question": True},
                    {"line_id": t_ho_q["turn_id"], "speaker_role": "homeowner", "role_confidence": 0.9, "is_question": True},
                ],
                "claims": [
                    {
                        "claim_key": "heater_age",
                        "value_display": "30 years",
                        "normalized_json": '{"age_years": 30}',
                        "quote": t_inst_q["text"],
                        "context_quote": "",
                        "line_id": t_inst_q["turn_id"],
                        "confidence": 0.9,
                    },
                    {
                        "claim_key": "heater_age",
                        "value_display": "30 years",
                        "normalized_json": '{"age_years": 30}',
                        "quote": t_ho_q["text"],
                        "context_quote": "",
                        "line_id": t_ho_q["turn_id"],
                        "confidence": 0.9,
                    },
                ],
                "site_measurements": [],
                "checklist_updates": [],
            }

        photo_np = sess.add_photo("np_2015.jpg", "sha_np")
        photo_np.triage_status = "checked"
        photo_np.triage = {
            "file": "np_2015.jpg",
            "category": "heating_nameplate",
            "quality": "good",
            "visual_facts": {
                "manufacturer": "Viessmann",
                "model": "Vitodens 200-W",
                "manufacture_year": 2015,
                "heater_fuel": "gas",
                "is_constructed": True,
            },
        }

        analysis_llm = analyze_listener_visit(sess.transcript["segments"], sess.active_records(), llm=_aggressive_stub)
        self.assertEqual(analysis_llm["active_claims"], {})
        self.assertEqual(analysis_llm["active_discrepancies"], [])

        analysis_off = analyze_listener_visit(sess.transcript["segments"], sess.active_records(), llm=None)
        self.assertEqual(analysis_off["active_claims"], {})
        self.assertEqual(analysis_off["active_discrepancies"], [])

    def test_no_euro_sign_or_eur_in_any_output_even_when_input_mentions_currency(self) -> None:
        """No euro sign or 'EUR' appears in any proposal or planner value even if spoken/returned by LLM."""
        sess = VisitSession("visit_no_eur")
        t1 = sess.append_turn(
            "Utility doorway measured 72 cm wide by 192 cm tall at the timber frame.",
            source="transcript",
            speaker="Speaker 1",
            time_seconds=494.0,
        )
        t2 = sess.append_turn(
            "Boiler room ceiling measures 2.02 m while the standard buffer tank requires 2.10 m, so a low-profile tank is needed (+715 EUR).",
            source="transcript",
            speaker="Speaker 1",
            time_seconds=519.0,
        )

        # Stub LLM intentionally injects currency strings into value_display and payload
        def _stub_with_currency(_sys: str, _usr: str, _schema: Any = None) -> dict[str, Any]:
            return {
                "speaker_turns": [
                    {"line_id": t1["turn_id"], "speaker_role": "installer", "role_confidence": 0.95, "is_question": False},
                    {"line_id": t2["turn_id"], "speaker_role": "installer", "role_confidence": 0.95, "is_question": False},
                ],
                "claims": [],
                "site_measurements": [
                    {
                        "measurement_key": "heating_room_clearance",
                        "value_display": "Door 72 cm x 192 cm",
                        "normalized_json": json.dumps({"door_width_cm": 72.0, "door_height_cm": 192.0}),
                        "quote": "Utility doorway measured 72 cm wide by 192 cm tall",
                        "context_quote": "",
                        "line_id": t1["turn_id"],
                        "confidence": 0.9,
                    },
                    {
                        "measurement_key": "heating_room_clearance",
                        "value_display": "Ceiling 2.02 m vs 2.10 m tank (+715 EUR / \u20ac715)",
                        "normalized_json": json.dumps(
                            {
                                "ceiling_height_m": 2.02,
                                "standard_tank_height_m": 2.10,
                                "special_lower_tank_required": True,
                            }
                        ),
                        "quote": "Boiler room ceiling measures 2.02 m while the standard buffer tank requires 2.10 m",
                        "context_quote": "",
                        "line_id": t2["turn_id"],
                        "confidence": 0.92,
                    },
                ],
                "checklist_updates": [],
            }

        analysis = analyze_listener_visit(sess.transcript["segments"], [], llm=_stub_with_currency)
        proposals = {"active_discrepancies": analysis["active_discrepancies"]}
        self.assertEqual(len(proposals["active_discrepancies"]), 1)
        disc = proposals["active_discrepancies"][0]
        self.assertEqual(disc["rule_id"], "buffer_tank_clearance_constraint")
        # Measurement-only: MUST carry no photo_id so SiteGate accepts cleanly!
        self.assertNotIn("photo_id", disc.get("photo_evidence") or {})
        self.assertNotIn("file", disc.get("photo_evidence") or {})
        # Salesperson catch attribution — NEVER "Real Contradiction"!
        self.assertNotIn("real contradiction", json.dumps(disc).lower())
        self.assertIn("caught by the salesperson in transcript 1", disc["headline"].lower())

        ok, info = sess.apply_listener_proposals(proposals, expected_revision=sess.revision)
        self.assertTrue(ok)
        self.assertEqual(info["accepted_discrepancies"], 1)
        self.assertEqual(info["rejected_unfaithful_quotes"], 0)
        self.assertEqual(info["rejected_inactive_photos"], 0)
        _assert_no_currency_anywhere(self, analysis)
        _assert_no_currency_anywhere(self, sess.listener_discrepancies)

    def test_measurement_only_t3_distance_carries_no_photo_id_and_credits_salesperson(self) -> None:
        """6 m estimate vs 3.60 m measured carries no synthetic photo_id, passes apply_listener_proposals,
        and is labelled 'caught by the salesperson in transcript 3' (never 'Real Contradiction')."""
        sess = VisitSession("visit_t3_dist")
        sess.append_turn("What is the spacing from this wall to the adjacent property window?", speaker="Speaker 1", time_seconds=1065.0)
        t_est = sess.append_turn("It's about 6 metres to the side boundary window.", speaker="Speaker 2", time_seconds=1071.0)
        sess.append_turn("Let me check with the laser meter.", speaker="Speaker 1", time_seconds=1074.0)
        sess.append_turn("Laser measured 3.60 m to the neighbour's side window.", speaker="Speaker 1", time_seconds=1084.0)

        analysis = analyze_listener_visit(sess.transcript["segments"], [], llm=None)
        proposals = {"active_discrepancies": analysis["active_discrepancies"]}
        self.assertEqual(len(proposals["active_discrepancies"]), 1)
        disc = proposals["active_discrepancies"][0]
        self.assertEqual(disc["rule_id"], "hp_distance_estimate_vs_measurement")
        self.assertEqual(disc["claim_evidence"]["turn_id"], t_est["turn_id"])
        self.assertNotIn("photo_id", disc.get("photo_evidence") or {})
        self.assertNotIn("real contradiction", json.dumps(disc).lower())
        self.assertIn("caught by the salesperson in transcript 3", disc["headline"].lower())
        self.assertEqual(analysis["planner_values"]["hp_neighbour_distance"]["distance_m"], 3.6)
        self.assertEqual(analysis["planner_values"]["hp_neighbour_distance"]["source"], "measured")

        ok, info = sess.apply_listener_proposals(proposals, expected_revision=sess.revision)
        self.assertTrue(ok)
        self.assertEqual(info["accepted_discrepancies"], 1)
        self.assertEqual(info["rejected_unfaithful_quotes"], 0)
        self.assertEqual(info["rejected_inactive_photos"], 0)
        _assert_no_currency_anywhere(self, analysis)

    def test_unchecked_photo_never_produces_contradiction(self) -> None:
        """A SiteGate photo with triage_status='not_checked' stays unchecked ('can't tell')."""
        sess = VisitSession("visit_unchecked")
        sess.append_turn("Our meter cabinet is modern with automatic circuit breakers.", speaker="Speaker 2", time_seconds=12.0)
        p = sess.add_photo("pending.jpg", "sha_pend", triage_status="not_checked")
        p.triage = {"file": "pending.jpg", "category": "meter_cabinet", "quality": "not_checked", "hazards": ["wooden_meter_board"]}

        props = build_listener_proposals(sess.transcript["segments"], sess.active_records(), llm=None)
        self.assertEqual(props["active_discrepancies"], [])


class TestPortedOfflineListenerRules(unittest.TestCase):
    """Ported offline listener unit tests (zero network, zero private Reonic files)."""

    def test_installer_asks_homeowner_answers_boiler_age(self) -> None:
        lines = [
            {"line_id": "t1", "turn_id": "t1", "ts_sec": 100.0, "speaker_raw": "Speaker 1", "text": "Is the gas boiler around 30 years old?"},
            {"line_id": "t2", "turn_id": "t2", "ts_sec": 105.5, "speaker_raw": "Speaker 2", "text": "Yes, roughly about that, around thirty years."},
        ]
        res, _meta = extract_from_lines_offline(lines)
        self.assertEqual(res["speaker_turns"][0]["speaker_role"], "installer")
        self.assertTrue(res["speaker_turns"][0]["is_question"])
        self.assertEqual(res["speaker_turns"][1]["speaker_role"], "homeowner")
        keys = {c["claim_key"] for c in res["claims"]}
        self.assertIn("heater_age", keys)
        age_c = next(c for c in res["claims"] if c["claim_key"] == "heater_age")
        self.assertEqual(age_c["line_id"], "t2")
        self.assertEqual(age_c["normalized"]["age_years"], 30)
        self.assertIn("30 years old", age_c["context_quote"])

    def test_homeowner_statements_across_offer_topics(self) -> None:
        segs = [
            {"turn_id": "t1", "timeSeconds": 10.0, "speaker": "Speaker 1", "text": "Tell me about the house and what you're looking for today?"},
            {"turn_id": "t2", "timeSeconds": 16.0, "speaker": "Speaker 2", "text": "Our house was built in 1984 and has about 165 square meters of heated area."},
            {"turn_id": "t3", "timeSeconds": 25.0, "speaker": "Speaker 2", "text": "Our roof has clay pantiles and was redone in 2010."},
            {"turn_id": "t4", "timeSeconds": 34.0, "speaker": "Speaker 2", "text": "Our meter cabinet has modern automatic circuit breakers with a free slot."},
            {"turn_id": "t5", "timeSeconds": 42.0, "speaker": "Speaker 2", "text": "We definitely want a 10 kWh battery and a wallbox for our electric car."},
        ]
        analysis = analyze_listener_visit(segs, [], llm=None)
        active = analysis["active_claims"]
        self.assertEqual(active["house_year"]["normalized"]["year"], 1984)
        self.assertEqual(active["heated_area"]["normalized"]["sqm"], 165.0)
        self.assertIn("roof_type", active)
        self.assertIn("roof_age", active)
        self.assertEqual(active["fuse_situation"]["normalized"]["fuse_type"], "automatic")
        self.assertTrue(active["meter_cabinet_status"]["normalized"]["free_slot"])
        self.assertTrue(active["battery_wish"]["normalized"]["wants_battery"])
        self.assertEqual(active["battery_wish"]["normalized"]["desired_kwh"], 10.0)
        self.assertTrue(active["wallbox_wish"]["normalized"]["wants_wallbox"])

    def test_sanitizer_drops_installer_claims_questions_and_hallucinated_quotes(self) -> None:
        target = [
            {"line_id": "ln_1", "turn_id": "ln_1", "ts_sec": 5.0, "text": "Is your boiler 30 years old?", "speaker_raw": "Speaker 1"},
            {"line_id": "ln_2", "turn_id": "ln_2", "ts_sec": 9.0, "text": "Yes, our gas boiler is 30 years old.", "speaker_raw": "Speaker 2"},
        ]
        raw_llm = {
            "speaker_turns": [
                {"line_id": "ln_1", "speaker_role": "installer", "role_confidence": 0.95, "is_question": True},
                {"line_id": "ln_2", "speaker_role": "homeowner", "role_confidence": 0.95, "is_question": False},
            ],
            "claims": [
                {
                    "claim_key": "heater_age",
                    "value_display": "30 yrs",
                    "normalized_json": '{"age_years": 30}',
                    "quote": "Is your boiler 30 years old?",
                    "context_quote": "",
                    "line_id": "ln_1",
                    "confidence": 0.9,
                },
                {
                    "claim_key": "heated_area",
                    "value_display": "250 sqm",
                    "normalized_json": '{"sqm": 250}',
                    "quote": "Completely invented quote not in transcript at all",
                    "context_quote": "",
                    "line_id": "ln_2",
                    "confidence": 0.9,
                },
                {
                    "claim_key": "heater_age",
                    "value_display": "30 years old",
                    "normalized_json": '{"age_years": 30}',
                    "quote": "Yes, our gas boiler is 30 years old.",
                    "context_quote": "Is your boiler 30 years old?",
                    "line_id": "ln_2",
                    "confidence": 0.95,
                },
            ],
            "site_measurements": [],
            "checklist_updates": [],
        }
        cleaned = sanitize_extraction_result(raw_llm, target_lines=target, recent_context=[])
        self.assertEqual(len(cleaned["claims"]), 1)
        self.assertEqual(cleaned["claims"][0]["line_id"], "ln_2")
        self.assertEqual(cleaned["claims"][0]["normalized"]["install_year"], 1996)

    def test_oil_coal_and_night_storage_never_receive_age_flag(self) -> None:
        """Oil, coal, and night-storage heaters qualify at any age -> ZERO age flags."""
        for label, utterance, fuel, htype in (
            ("oil", "Our oil boiler is about twenty-five years old.", "oil", "oil_boiler"),
            ("coal", "Our coal boiler is about 30 years old.", "coal", "coal_boiler"),
            ("night_storage", "Our night-storage heater is about 30 years old.", "night_storage", "night_storage"),
        ):
            segs = [{"turn_id": "t1", "timeSeconds": 50.0, "speaker": "Speaker 2", "text": utterance}]
            # 1. Younger readable nameplate (2018) -> 0 age flags
            pf_young = {
                "photo_id": f"ph_{label}_young",
                "status": "active",
                "scene": "heater_nameplate",
                "findings": {"heater_fuel": fuel, "heater_type": htype, "manufacture_year": 2018, "photo_usable": "good"},
            }
            self.assertEqual(
                build_listener_proposals(segs, [pf_young], llm=None)["active_discrepancies"],
                [],
                f"Expected 0 age flags for {label} (readable nameplate)",
            )
            # 2. Unreadable / retake nameplate -> 0 age flags
            pf_blur = {
                "photo_id": f"ph_{label}_blur",
                "status": "active",
                "scene": "heater_nameplate",
                "findings": {"heater_fuel": fuel, "heater_type": htype, "nameplate_readable": "no", "photo_usable": "retake"},
            }
            self.assertEqual(
                build_listener_proposals(segs, [pf_blur], llm=None)["active_discrepancies"],
                [],
                f"Expected 0 age flags for {label} (unreadable nameplate)",
            )

        # 3. Oil boiler with datasheet lookup estimate -> STILL 0 age flags
        oil_segs = [{"turn_id": "t1", "timeSeconds": 100.0, "speaker": "Speaker 2", "text": "Our oil boiler is 30 years old."}]
        oil_pf = {
            "photo_id": "ph_oil_model",
            "status": "active",
            "scene": "heater_nameplate",
            "findings": {"manufacturer": "Buderus", "model": "Logano G125", "heater_fuel": "oil", "photo_usable": "good"},
        }

        def _fake_partners_oil(_mfg: str, _mdl: str) -> dict[str, Any]:
            return {
                "status": "verified_confirm",
                "mode": "tavily_test",
                "primary_source": {"years": ["2015-2021"]},
                "sources": [{"url": "https://example.org/oil", "years": ["2015-2021"]}],
                "disagreements": [],
            }

        self.assertEqual(
            build_listener_proposals(oil_segs, [oil_pf], llm=None, equipment_lookup=_fake_partners_oil)["active_discrepancies"],
            [],
        )

        # 4. Biomass / pellet boiler DOES require >=20 years -> flags constructed age mismatch
        pellet_segs = [{"turn_id": "t1", "timeSeconds": 60.0, "speaker": "Speaker 2", "text": "Our pellet boiler is about 25 years old."}]
        pellet_pf = {
            "photo_id": "ph_pellet_2016",
            "status": "active",
            "scene": "heater_nameplate",
            "is_constructed": True,
            "findings": {"heater_fuel": "wood_pellets", "heater_type": "pellet", "manufacture_year": 2016, "photo_usable": "good"},
        }
        pellet_props = build_listener_proposals(pellet_segs, [pellet_pf], llm=None)
        self.assertEqual([d["rule_id"] for d in pellet_props["active_discrepancies"]], ["heater_age_vs_nameplate"])
        self.assertIn("subsidy", pellet_props["active_discrepancies"][0]["impact_areas"])
        self.assertTrue(pellet_props["active_discrepancies"][0]["is_constructed_example"])
        self.assertIn("[constructed example]", pellet_props["active_discrepancies"][0]["headline"].lower())

    def test_cannot_tell_stays_cannot_tell_and_never_advises_opening_sealed_cover(self) -> None:
        """Closed/sealed/cropped/retake meter cabinet coerces replacement_likely -> cannot_tell;
        unsafe open-cover advice is scrubbed everywhere."""
        closed_cab = normalize_photo_finding(
            {
                "scene": "meter_cabinet",
                "photo_id": "ph_closed",
                "findings": {
                    "fuse_type": "automatic",
                    "free_meter_slot": "yes",
                    "seal_on_lower_cover": "yes",
                    "replacement_likely": "no",
                    "photo_usable": "usable_minor_issue",
                    "retake_reason": "Open the sealed lower cover to check fuses.",
                    "electrician_judgment": "Look behind the front flap; replacement unlikely.",
                },
            },
            finding_id="pf_closed",
        )
        self.assertEqual(closed_cab["replacement_likely"], "cannot_tell")
        self.assertTrue(closed_cab["replacement_coerced"])
        self.assertIn("can't tell", closed_cab["electrician_judgment"].lower())
        self.assertIsNone(_OPEN_COVER_RE.search(closed_cab["retake_reason"]))
        self.assertIsNone(_OPEN_COVER_RE.search(closed_cab["electrician_judgment"]))

        # Cropped / unknown lower cover also coerces to cannot_tell
        cropped = normalize_photo_finding(
            {
                "scene": "meter_cabinet",
                "photo_id": "ph_crop",
                "findings": {"fuse_type": "automatic", "seal_on_lower_cover": "unknown", "replacement_likely": "no", "photo_usable": "good"},
            },
            finding_id="pf_crop",
        )
        self.assertEqual(cropped["replacement_likely"], "cannot_tell")
        self.assertTrue(cropped["replacement_coerced"])

        # Retake photo coerces BOTH "yes" and "no" -> "cannot_tell"
        retake_cab = normalize_photo_finding(
            {
                "scene": "meter_cabinet",
                "photo_id": "ph_retake",
                "findings": {"replacement_likely": "yes", "photo_usable": "retake"},
            },
            finding_id="pf_retake",
        )
        self.assertEqual(retake_cab["replacement_likely"], "cannot_tell")
        self.assertTrue(retake_cab["replacement_coerced"])

        # Explicitly open & visible lower section preserves "no"
        open_cab = normalize_photo_finding(
            {
                "scene": "meter_cabinet",
                "photo_id": "ph_open",
                "findings": {
                    "fuse_type": "automatic",
                    "seal_on_lower_cover": "no",
                    "lower_part_visible": "yes",
                    "replacement_likely": "no",
                    "photo_usable": "good",
                },
            },
            finding_id="pf_open",
        )
        self.assertEqual(open_cab["replacement_likely"], "no")
        self.assertFalse(open_cab["replacement_coerced"])

        # Direct coercion helper preserves already-cannot_tell
        direct = coerce_meter_cabinet_replacement({"scene": "meter_cabinet", "replacement_likely": "cannot_tell"})
        self.assertEqual(direct["replacement_likely"], "cannot_tell")

    def test_two_unidentified_cabinet_photos_do_not_suppress_attic_meter_alert(self) -> None:
        """Counts distinct identified meters (not raw photos); attic coverage resolves only on
        distinct meter IDs or confirmed attic location."""
        sess = VisitSession("visit_attic_meter")
        sess.append_turn("And how many meters are active?", speaker="Speaker 1", time_seconds=729.0)
        sess.append_turn("Just the one.", speaker="Speaker 2", time_seconds=732.0)
        t_attic = sess.append_turn(
            "Actually, the attic flat is still on its own meter, I forgot about that.",
            speaker="Speaker 2",
            time_seconds=737.0,
        )

        p1 = sess.add_photo("cab_1.jpg", "sha_1")
        p1.triage_status = "checked"
        p1.triage = {"file": "cab_1.jpg", "category": "meter_cabinet", "quality": "minor_issue", "hazards": ["closed_nar_cover"]}
        p2 = sess.add_photo("cab_2.jpg", "sha_2")
        p2.triage_status = "checked"
        p2.triage = {"file": "cab_2.jpg", "category": "meter_cabinet", "quality": "good", "hazards": []}

        props_unresolved = build_listener_proposals(sess.transcript["segments"], sess.active_records(), llm=None)
        rule_ids = [d["rule_id"] for d in props_unresolved["active_discrepancies"]]
        self.assertIn("additional_meter_not_photographed", rule_ids)
        disc = next(d for d in props_unresolved["active_discrepancies"] if d["rule_id"] == "additional_meter_not_photographed")
        self.assertEqual(disc["claim_evidence"]["turn_id"], t_attic["turn_id"])
        self.assertEqual(disc["photo_evidence"]["photo_id"], p2.photo_id)
        self.assertEqual(disc["authoritative_value"]["identified_meters"], 1)
        self.assertEqual(disc["authoritative_value"]["meter_photo_count"], 2)
        self.assertFalse(disc["authoritative_value"]["additional_location_covered"])

        ok, info = sess.apply_listener_proposals(props_unresolved, expected_revision=sess.revision)
        self.assertTrue(ok)
        self.assertEqual(info["rejected_unfaithful_quotes"], 0)
        self.assertEqual(info["rejected_inactive_photos"], 0)

        # Adding a confirmed attic meter photo resolves the alert cleanly!
        p_attic = sess.add_photo("cab_attic.jpg", "sha_3", object_label="attic_meter")
        p_attic.triage_status = "checked"
        p_attic.triage = {
            "file": "cab_attic.jpg",
            "category": "meter_cabinet",
            "quality": "good",
            "hazards": [],
            "visual_facts": {"meter_location": "attic", "meters_visible": 1},
        }
        p1.triage["visual_facts"] = {"meter_location": "cellar", "meters_visible": 1}
        props_resolved = build_listener_proposals(sess.transcript["segments"], sess.active_records(), llm=None)
        self.assertNotIn("additional_meter_not_photographed", [d["rule_id"] for d in props_resolved["active_discrepancies"]])

    def test_adequate_ceiling_215m_does_not_flag_lower_tank(self) -> None:
        pf = normalize_photo_finding(
            {
                "scene": "heating_room",
                "photo_id": "ph_ok_ceiling",
                "findings": {"door_width_cm": 71, "door_height_cm": 198, "ceiling_height_m": 2.15, "photo_usable": "good"},
            },
            finding_id="pf_ok",
        )
        self.assertEqual(evaluate_crosschecks({}, [pf]), [])

    def test_partners_equipment_lookup_bridge_offline_without_model_memory(self) -> None:
        """Equipment lookup uses reonic/partners.py verified exact-model pages (no model-memory fallback)."""
        pages = [
            {
                "url": "https://viessmann.de/datasheets/vitodens-200-w-b2hb",
                "title": "Viessmann Vitodens 200-W B2HB Technical Data",
                "source_tier": "tier1_manufacturer_domain",
                "published_date": "2020-05-01",
                "raw_content": "Model Vitodens 200-W B2HB production series 2015-2020, height: 700 mm.",
            }
        ]
        spec = resolve_equipment_spec_from_pages("Viessmann", "Vitodens 200-W B2HB", pages, mode_tag="tavily_offline_test")
        converted = equipment_spec_to_model_lookup(spec)
        self.assertIsNotNone(converted)
        assert converted is not None
        self.assertEqual(converted["year_min"], 2015)
        self.assertEqual(converted["year_max"], 2020)
        self.assertTrue(converted["is_estimate"])
        self.assertTrue(converted["always_confirm"])

        # Unverified model returns None (never invents years from memory)
        unverified = resolve_equipment_spec_from_pages("Viessmann", "Vitodens 999-XYZ", pages, mode_tag="tavily_offline_test")
        self.assertIsNone(equipment_spec_to_model_lookup(unverified))

        # Wire into build_listener_proposals on a constructed gas boiler missing nameplate year
        sess = VisitSession("visit_equip")
        t1 = sess.append_turn("Our gas boiler is about 30 years old.", speaker="Speaker 2", time_seconds=88.0)
        p_np = sess.add_photo("np_model.jpg", "sha_np_m")
        p_np.triage_status = "checked"
        p_np.triage = {
            "file": "np_model.jpg",
            "category": "heating_nameplate",
            "quality": "good",
            "visual_facts": {
                "manufacturer": "Viessmann",
                "model": "Vitodens 200-W B2HB",
                "heater_fuel": "gas",
                "is_constructed": True,
            },
        }
        props = build_listener_proposals(
            sess.transcript["segments"],
            sess.active_records(),
            llm=None,
            equipment_lookup=lambda mfg, mdl: spec,
        )
        self.assertEqual(len(props["active_discrepancies"]), 1)
        d = props["active_discrepancies"][0]
        self.assertEqual(d["rule_id"], "heater_age_vs_nameplate")
        self.assertTrue(d["photo_evidence"]["is_model_estimate"])
        self.assertEqual(d["claim_evidence"]["turn_id"], t1["turn_id"])
        self.assertEqual(d["photo_evidence"]["photo_id"], p_np.photo_id)
        ok, info = sess.apply_listener_proposals(props, expected_revision=sess.revision)
        self.assertTrue(ok)
        self.assertEqual(info["accepted_discrepancies"], 1)
        self.assertEqual(info["rejected_unfaithful_quotes"], 0)
        self.assertEqual(info["rejected_inactive_photos"], 0)
        _assert_no_currency_anywhere(self, props)

    def test_tone_and_safety_sanitizer_blocks_accusations_real_contradiction_and_open_cover(self) -> None:
        raw = {
            "discrepancy_id": "disc_test",
            "rule_id": "test",
            "claim_key": "heater_age",
            "severity": "high",
            "impact_areas": ["subsidy"],
            "speak_aloud": True,
            "headline": "Real Contradiction: homeowner lied about boiler age (+715 EUR)",
            "banner_text": "Caught the homeowner making a false claim; open the sealed cover for \u20ac500.",
            "why_it_matters": "Look behind the front flap to verify.",
            "confirm_privately": "Remove the closed cover and ask about invoice.",
        }
        clean = sanitize_discrepancy(raw)
        self.assertFalse(clean["speak_aloud"])
        self.assertNotIn("lied", clean["headline"].lower())
        self.assertNotIn("real contradiction", clean["headline"].lower())
        self.assertNotIn("false claim", clean["banner_text"].lower())
        self.assertNotIn("\u2014", clean["banner_text"])
        self.assertNotIn("confirm privately", clean["banner_text"].lower())
        self.assertIn("confirm privately", clean["confirm_privately"].lower())
        self.assertIsNone(_OPEN_COVER_RE.search(clean["banner_text"]))
        self.assertIsNone(_OPEN_COVER_RE.search(clean["why_it_matters"]))
        self.assertIsNone(_OPEN_COVER_RE.search(clean["confirm_privately"]))
        _assert_no_currency_anywhere(self, clean)

    def test_multi_scene_contradictions_fuel_asbestos_battery_and_hot_water(self) -> None:
        sess = VisitSession("visit_multi")
        sess.append_turn(
            "Our heating runs on oil, we have no hot water tank, our roof has standard clay pantiles, and we definitely want a 10 kWh battery.",
            speaker="Speaker 2",
            time_seconds=50.0,
        )
        p_gas = sess.add_photo("p_gas.jpg", "s1")
        p_gas.triage_status = "checked"
        p_gas.triage = {"file": "p_gas.jpg", "category": "heating_nameplate", "quality": "good", "visual_facts": {"heater_fuel": "gas"}}
        p_roof = sess.add_photo("p_roof.jpg", "s2")
        p_roof.triage_status = "checked"
        p_roof.triage = {"file": "p_roof.jpg", "category": "roof_surface", "quality": "good", "hazards": ["asbestos_suspected"]}
        p_batt = sess.add_photo("p_batt.jpg", "s3")
        p_batt.triage_status = "checked"
        p_batt.triage = {
            "file": "p_batt.jpg",
            "category": "battery_spot",
            "quality": "good",
            "visual_facts": {"space_adequate": "no", "access_constraints": "narrow 65cm cellar stair"},
        }
        p_room = sess.add_photo("p_room.jpg", "s4")
        p_room.triage_status = "checked"
        p_room.triage = {
            "file": "p_room.jpg",
            "category": "indoor_hp_location",
            "quality": "good",
            "visual_facts": {"hot_water_supply": "Storage tank for hot water"},
        }

        props = build_listener_proposals(sess.transcript["segments"], sess.active_records(), llm=None)
        rule_ids = {d["rule_id"] for d in props["active_discrepancies"]}
        self.assertIn("heater_fuel_mismatch", rule_ids)
        self.assertIn("roof_asbestos_warning", rule_ids)
        self.assertIn("battery_space_mismatch", rule_ids)
        self.assertIn("hot_water_tank_mismatch", rule_ids)

        ok, info = sess.apply_listener_proposals(props, expected_revision=sess.revision)
        self.assertTrue(ok)
        self.assertEqual(info["accepted_discrepancies"], len(props["active_discrepancies"]))
        self.assertEqual(info["rejected_unfaithful_quotes"], 0)
        self.assertEqual(info["rejected_inactive_photos"], 0)
        _assert_no_currency_anywhere(self, props)

    def test_make_sitegate_llm_uses_reonic_baseline_make_gemini_clients_offline(self) -> None:
        """Verify make_sitegate_llm delegates cleanly to reonic.baseline.make_gemini_clients (mocked)."""
        fake_resp = mock.Mock()
        fake_resp.text = json.dumps(
            {
                "speaker_turns": [{"line_id": "t1", "speaker_role": "homeowner", "role_confidence": 0.9, "is_question": False}],
                "claims": [
                    {
                        "claim_key": "house_year",
                        "value_display": "Built in 1982",
                        "normalized_json": '{"year": 1982, "decade": "1980s"}',
                        "quote": "Our house was built in 1982.",
                        "context_quote": "",
                        "line_id": "t1",
                        "confidence": 0.95,
                    }
                ],
                "site_measurements": [],
                "checklist_updates": [],
            }
        )
        fake_client = mock.Mock()
        fake_client.models.generate_content.return_value = fake_resp
        fake_genai = mock.MagicMock()

        with (
            mock.patch("reonic.baseline.make_gemini_clients", return_value=(fake_client, None, "mock_vertex")),
            mock.patch.dict("sys.modules", {"google": mock.MagicMock(genai=fake_genai), "google.genai": fake_genai}),
        ):
            llm_fn = make_sitegate_llm(model="gemini-4-hydrogen")
            cleaned, meta = extract_from_lines_llm(
                [{"line_id": "t1", "turn_id": "t1", "ts_sec": None, "speaker_raw": "Speaker 2", "text": "Our house was built in 1982."}],
                llm=llm_fn,
            )
        self.assertEqual(meta["backend"], "sitegate_gemini")
        self.assertEqual(meta["auth_mode"], "mock_vertex")
        self.assertEqual(len(cleaned["claims"]), 1)
        self.assertEqual(cleaned["claims"][0]["normalized"]["year"], 1982)

    def test_verify_sitegate_quote_strict_whole_word_with_no_segment_fallback(self) -> None:
        """_verify_sitegate_quote accepts ONLY exact whole-word matches >= 8 chars; never falls back to seg_text."""
        from reonic.listener.adapter import _verify_sitegate_quote

        seg = {
            "turn_id": "t_long",
            "text": "Our meter cabinet was modernized recently with automatic circuit breakers.",
        }
        # Exact whole-word substring >= 8 chars passes
        self.assertEqual(
            _verify_sitegate_quote("meter cabinet was modernized recently", seg),
            "meter cabinet was modernized recently",
        )
        # Unrelated quote on a long segment MUST return None (no fallback to seg_text!)
        self.assertIsNone(_verify_sitegate_quote("Boiler-room clearance constraint measured", seg))
        # Empty quote on a long segment MUST return None
        self.assertIsNone(_verify_sitegate_quote("", seg))
        # Sub-word partial slice MUST return None (whole-word boundary required)
        self.assertIsNone(_verify_sitegate_quote("odernized recently", seg))
        # Short quote (< 8 chars) MUST return None even when present in segment
        self.assertIsNone(_verify_sitegate_quote("cabinet", seg))

        # End-to-end: a stub LLM emitting a non-verbatim/unrelated quote produces 0 discrepancies
        sess = VisitSession("visit_no_fallback")
        t1 = sess.append_turn(
            "We are walking down to the cellar now to inspect the utility room.",
            speaker="Speaker 2",
            time_seconds=30.0,
        )
        p_cab = sess.add_photo("old_cab.jpg", "sha_old")
        p_cab.triage_status = "checked"
        p_cab.triage = {
            "file": "old_cab.jpg",
            "category": "meter_cabinet",
            "quality": "good",
            "hazards": ["wooden_meter_board", "porcelain_screw_fuses"],
            "cabinet_inspection": {"fuses": "screw_in_diazed_or_neozed", "replacement_likely_for_pv_or_heat_pump": "yes"},
        }

        def _bad_quote_stub(_sys: str, _usr: str, _schema: Any = None) -> dict[str, Any]:
            return {
                "speaker_turns": [{"line_id": t1["turn_id"], "speaker_role": "homeowner", "role_confidence": 0.9, "is_question": False}],
                "claims": [
                    {
                        "claim_key": "meter_cabinet_status",
                        "value_display": "Modernized cabinet",
                        "normalized_json": json.dumps({"modernized": True, "replacement_expected": False}),
                        "quote": "Our meter cabinet was modernized recently",
                        "context_quote": "",
                        "line_id": t1["turn_id"],
                        "confidence": 0.9,
                    }
                ],
                "site_measurements": [],
                "checklist_updates": [],
            }

        props = build_listener_proposals(sess.transcript["segments"], sess.active_records(), llm=_bad_quote_stub)
        self.assertEqual(props["active_discrepancies"], [])

    def test_clearance_rule_without_spoken_measurement_emits_no_quoted_claim(self) -> None:
        """With no spoken clearance measurement, crosscheck emits no synthetic/borrowed quote and adapter emits 0 quoted proposals."""
        pf_low = normalize_photo_finding(
            {
                "scene": "heating_room",
                "photo_id": "ph_low_ceil",
                "findings": {
                    "door_width_cm": 72,
                    "ceiling_height_m": 1.95,
                    "standard_tank_height_m": 2.10,
                    "photo_usable": "good",
                },
            },
            finding_id="pf_low",
        )
        unrelated_claims = {
            "heater_type": {
                "claim_id": "clm_unrelated",
                "claim_key": "heater_type",
                "quote": "We have a standard gas boiler downstairs.",
                "turn_id": "t_u1",
                "line_id": "t_u1",
                "speaker_role": "homeowner",
                "value_display": "gas boiler",
                "normalized": {"type": "gas_boiler"},
            }
        }
        discs = evaluate_crosschecks(unrelated_claims, [pf_low], active_measurements={})
        self.assertEqual(len(discs), 1)
        self.assertEqual(discs[0]["rule_id"], "buffer_tank_clearance_constraint")
        self.assertEqual(discs[0]["claim_evidence"], {})
        self.assertNotIn("quote", discs[0]["claim_evidence"])
        self.assertNotIn("boiler-room clearance constraint measured", json.dumps(discs[0]).lower())
        self.assertNotIn("standard gas boiler downstairs", json.dumps(discs[0]).lower())

        # Through the SiteGate adapter with an unrelated long turn -> NEVER attaches that turn as a verified quote!
        sess = VisitSession("visit_photo_only_clearance")
        sess.append_turn(
            "We have a standard gas boiler downstairs that heats the radiators.",
            speaker="Speaker 2",
            time_seconds=40.0,
        )
        p_room = sess.add_photo("room_low.jpg", "sha_room_low")
        p_room.triage_status = "checked"
        p_room.triage = {
            "file": "room_low.jpg",
            "category": "heating_room",
            "quality": "good",
            "visual_facts": {"ceiling_height_m": 1.95, "standard_tank_height_m": 2.10},
        }
        props = build_listener_proposals(sess.transcript["segments"], sess.active_records(), llm=None)
        self.assertEqual(
            [d for d in props["active_discrepancies"] if d["rule_id"] == "buffer_tank_clearance_constraint"],
            [],
        )

    def test_unknown_speaker_stays_unknown_never_homeowner(self) -> None:
        """Unknown speakers must keep speaker_role='unknown' in turns, claims, and claim_evidence (never 'homeowner')."""
        target = [
            {
                "line_id": "ln_u1",
                "turn_id": "ln_u1",
                "ts_sec": 12.0,
                "text": "The roof has standard clay pantiles and looks intact.",
                "speaker_raw": None,
            },
            {
                "line_id": "ln_u2",
                "turn_id": "ln_u2",
                "ts_sec": 18.0,
                "text": "The house was built in 1988.",
                "speaker_raw": "Voice note (unattributed)",
            },
        ]
        raw_llm = {
            "speaker_turns": [
                {"line_id": "ln_u1", "speaker_role": "unknown", "role_confidence": 0.3, "is_question": False},
                # ln_u2 deliberately omitted -> defaults to "unknown"
            ],
            "claims": [
                {
                    "claim_key": "roof_type",
                    "value_display": "Clay pantiles",
                    "normalized_json": json.dumps({"material": "pantile", "asbestos_risk": False}),
                    "quote": "The roof has standard clay pantiles",
                    "context_quote": "",
                    "line_id": "ln_u1",
                    "confidence": 0.85,
                },
                {
                    "claim_key": "house_year",
                    "value_display": "Built in 1988",
                    "normalized_json": json.dumps({"year": 1988, "decade": "1980s"}),
                    "quote": "The house was built in 1988.",
                    "context_quote": "",
                    "line_id": "ln_u2",
                    "confidence": 0.85,
                },
            ],
            "site_measurements": [],
            "checklist_updates": [],
        }
        cleaned = sanitize_extraction_result(raw_llm, target_lines=target, recent_context=[])
        self.assertEqual([t["speaker_role"] for t in cleaned["speaker_turns"]], ["unknown", "unknown"])
        self.assertEqual(len(cleaned["claims"]), 2)
        for cl in cleaned["claims"]:
            self.assertEqual(cl["speaker_role"], "unknown")
            self.assertNotEqual(cl["speaker_role"], "homeowner")

        # End-to-end through adapter + crosscheck: claim_evidence also preserves "unknown"
        sess = VisitSession("visit_unknown_sp")
        t1 = sess.append_turn(
            "The roof has standard clay pantiles and looks intact.",
            source="voice_note",
            speaker="Voice note (unattributed)",
            time_seconds=None,
        )
        p_roof = sess.add_photo("roof_asb.jpg", "sha_ra")
        p_roof.triage_status = "checked"
        p_roof.triage = {
            "file": "roof_asb.jpg",
            "category": "roof_surface",
            "quality": "good",
            "hazards": ["asbestos_suspected"],
        }

        def _unknown_stub(_sys: str, _usr: str, _schema: Any = None) -> dict[str, Any]:
            return {
                "speaker_turns": [{"line_id": t1["turn_id"], "speaker_role": "unknown", "role_confidence": 0.3, "is_question": False}],
                "claims": [
                    {
                        "claim_key": "roof_type",
                        "value_display": "Clay pantiles",
                        "normalized_json": json.dumps({"material": "pantile", "asbestos_risk": False}),
                        "quote": "The roof has standard clay pantiles",
                        "context_quote": "",
                        "line_id": t1["turn_id"],
                        "confidence": 0.85,
                    }
                ],
                "site_measurements": [],
                "checklist_updates": [],
            }

        analysis = analyze_listener_visit(sess.transcript["segments"], sess.active_records(), llm=_unknown_stub)
        self.assertEqual(analysis["active_claims"]["roof_type"]["speaker_role"], "unknown")
        self.assertEqual(len(analysis["active_discrepancies"]), 1)
        self.assertEqual(analysis["active_discrepancies"][0]["claim_evidence"]["speaker_role"], "unknown")

    def test_missing_cabinet_detail_stays_unknown_not_seal_on_lower_cover_yes(self) -> None:
        """A missing or obscured cabinet detail must keep seal_on_lower_cover='unknown', never fabricate 'yes'."""
        from reonic.listener.adapter import _collect_active_findings

        for vis in ("cannot_tell", "not_visible", ""):
            sess = VisitSession(f"visit_cab_unknown_{vis or 'empty'}")
            p = sess.add_photo("cab_obscured.jpg", f"sha_{vis}")
            p.triage_status = "checked"
            p.triage = {
                "file": "cab_obscured.jpg",
                "category": "meter_cabinet",
                "quality": "minor_issue",
                "hazards": [],
                "quality_issues": [],
                "visual_facts": {"detail_visibility": vis} if vis else {},
                "cabinet_inspection": {"replacement_likely_for_pv_or_heat_pump": "no"},
            }
            findings, _meta = _collect_active_findings(sess.active_records())
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0]["seal_on_lower_cover"], "unknown")
            self.assertEqual(findings[0]["replacement_likely"], "cannot_tell")

        # Contrast: an explicit closed_nar_cover hazard DOES set seal_on_lower_cover="yes"
        sess_sealed = VisitSession("visit_cab_sealed")
        p_s = sess_sealed.add_photo("cab_sealed.jpg", "sha_sealed")
        p_s.triage_status = "checked"
        p_s.triage = {
            "file": "cab_sealed.jpg",
            "category": "meter_cabinet",
            "quality": "minor_issue",
            "hazards": ["closed_nar_cover"],
            "visual_facts": {},
            "cabinet_inspection": {"replacement_likely_for_pv_or_heat_pump": "no"},
        }
        findings_s, _ = _collect_active_findings(sess_sealed.active_records())
        self.assertEqual(findings_s[0]["seal_on_lower_cover"], "yes")
        self.assertEqual(findings_s[0]["replacement_likely"], "cannot_tell")

    def test_missing_tank_height_stays_null_and_product_sheet_default_never_labelled_measured(self) -> None:
        """Missing tank height must remain None (never 2.10 m labelled 'measured'); product-sheet default must be labelled 'product sheet'."""
        meas_no_tank_height = {
            "heating_room_clearance": {
                "measurement_id": "ms_clr_1",
                "quote": "Boiler room ceiling measures 2.02 m across the corner.",
                "line_id": "t_clr",
                "turn_id": "t_clr",
                "ts_sec": 516.0,
                "speaker_role": "installer",
                "normalized": {
                    "door_width_cm": 72.0,
                    "door_height_cm": 192.0,
                    "ceiling_height_m": 2.02,
                    "standard_tank_height_m": None,
                    "special_lower_tank_required": None,
                },
            }
        }

        # 1. Missing tank height with no product sheet -> stays None (null), never defaults to 2.10 m
        planner_missing = compute_planner_values({}, active_measurements=meas_no_tank_height)
        btc_missing = planner_missing["buffer_tank_clearance"]
        self.assertIsNone(btc_missing["standard_tank_height_m"])
        self.assertIsNone(btc_missing["standard_tank_height_source"])
        self.assertIsNone(btc_missing["special_lower_tank_required"])
        self.assertNotIn("2.1", json.dumps(btc_missing))
        self.assertEqual(evaluate_crosschecks({}, [], active_measurements=meas_no_tank_height), [])

        # 1b. Explicit special_lower_tank_required=True with missing tank height -> still stays None, never 2.10 m
        meas_special_no_h = {
            "heating_room_clearance": {
                **meas_no_tank_height["heating_room_clearance"],
                "normalized": {
                    **meas_no_tank_height["heating_room_clearance"]["normalized"],
                    "special_lower_tank_required": True,
                },
            }
        }
        discs_special = evaluate_crosschecks({}, [], active_measurements=meas_special_no_h)
        self.assertEqual(len(discs_special), 1)
        self.assertIsNone(discs_special[0]["authoritative_value"]["standard_tank_height_m"])
        self.assertIsNone(discs_special[0]["authoritative_value"]["standard_tank_height_source"])
        self.assertNotIn("2.10", json.dumps(discs_special[0]))

        # 2. Product-sheet default supplied -> labelled "product sheet", NEVER "measured", measured field stays None
        planner_sheet = compute_planner_values(
            {},
            active_measurements=meas_no_tank_height,
            product_sheet_tank_height_m=2.10,
        )
        btc_sheet = planner_sheet["buffer_tank_clearance"]
        self.assertIsNone(btc_sheet["standard_tank_height_m"])
        self.assertEqual(btc_sheet["product_sheet_tank_height_m"], 2.10)
        self.assertEqual(btc_sheet["standard_tank_height_source"], "product sheet")
        self.assertEqual(btc_sheet["source"], "product sheet")
        self.assertNotEqual(btc_sheet["source"], "measured")
        self.assertTrue(btc_sheet["special_lower_tank_required"])

        discs_sheet = evaluate_crosschecks(
            {},
            [],
            active_measurements=meas_no_tank_height,
            product_sheet_tank_height_m=2.10,
        )
        self.assertEqual(len(discs_sheet), 1)
        auth_sheet = discs_sheet[0]["authoritative_value"]
        self.assertIsNone(auth_sheet["standard_tank_height_m"])
        self.assertEqual(auth_sheet["product_sheet_tank_height_m"], 2.10)
        self.assertEqual(auth_sheet["standard_tank_height_source"], "product sheet")
        self.assertEqual(auth_sheet["source"], "product sheet")
        self.assertIn("product sheet", discs_sheet[0]["headline"].lower())
        self.assertIn("product sheet", discs_sheet[0]["banner_text"].lower())

        # 3. Explicitly measured/spoken tank height -> standard_tank_height_m set and labelled "measured"
        meas_explicit = {
            "heating_room_clearance": {
                **meas_no_tank_height["heating_room_clearance"],
                "normalized": {
                    **meas_no_tank_height["heating_room_clearance"]["normalized"],
                    "standard_tank_height_m": 2.10,
                },
            }
        }
        planner_meas = compute_planner_values({}, active_measurements=meas_explicit)
        btc_meas = planner_meas["buffer_tank_clearance"]
        self.assertEqual(btc_meas["standard_tank_height_m"], 2.10)
        self.assertEqual(btc_meas["standard_tank_height_source"], "measured")
        self.assertEqual(btc_meas["source"], "measured")

    def test_roof_asbestos_warning_uses_neutral_rule_check_not_prohibited_in_germany(self) -> None:
        """Roof asbestos warning must not state blanket 'prohibited in Germany'; use neutral planner check wording."""
        pf_roof = normalize_photo_finding(
            {
                "scene": "roof",
                "photo_id": "ph_roof_asb_rule",
                "findings": {"asbestos_risk": "yes", "tile_type": "corrugated_fibre_cement", "photo_usable": "good"},
            },
            finding_id="pf_roof_rule",
        )
        claims = {
            "roof_type": {
                "claim_id": "clm_rt_1",
                "claim_key": "roof_type",
                "quote": "Our roof has standard clay pantiles.",
                "line_id": "t_r1",
                "turn_id": "t_r1",
                "speaker_role": "homeowner",
                "value_display": "Clay pantiles",
                "normalized": {"material": "pantile", "asbestos_risk": False},
            }
        }
        discs = evaluate_crosschecks(claims, [pf_roof])
        self.assertEqual([d["rule_id"] for d in discs], ["roof_asbestos_warning"])
        blob = json.dumps(discs[0], ensure_ascii=False).lower()
        self.assertNotIn("prohibited in germany", blob)
        self.assertNotIn("prohibited", blob)
        self.assertIn("planner to check the applicable rule", discs[0]["why_it_matters"].lower())

    def test_roof_asbestos_warning_quotes_actual_speech_never_invents_standard_safe_roofing(self) -> None:
        """Roof asbestos banner must quote only what was actually said, never invent 'standard/safe roofing'."""
        pf_roof = normalize_photo_finding(
            {
                "scene": "roof",
                "photo_id": "ph_roof_asb_quote",
                "findings": {"asbestos_risk": "yes", "tile_type": "corrugated_fibre_cement", "photo_usable": "good"},
            },
            finding_id="pf_roof_quote",
        )
        # 1. Only a roof_age claim exists -> must quote the actual roof_age utterance, never invent roofing material
        age_claims = {
            "roof_age": {
                "claim_id": "clm_ra_1",
                "claim_key": "roof_age",
                "quote": "The roof dates back to 1978.",
                "line_id": "t_ra1",
                "turn_id": "t_ra1",
                "speaker_role": "homeowner",
                "value_display": "1978",
                "normalized": {"year": 1978},
            }
        }
        discs_age = evaluate_crosschecks(age_claims, [pf_roof])
        self.assertEqual([d["rule_id"] for d in discs_age], ["roof_asbestos_warning"])
        self.assertNotIn("standard/safe roofing", json.dumps(discs_age[0]).lower())
        self.assertIn('"The roof dates back to 1978."', discs_age[0]["banner_text"])
        self.assertNotIn("\u2014", discs_age[0]["banner_text"])
        self.assertNotIn("confirm privately", discs_age[0]["banner_text"].lower())
        self.assertIn("confirm privately", discs_age[0]["confirm_privately"].lower())

        # 2. Unknown speaker roof claim -> quotes what was said without inventing "Homeowner" or "standard/safe roofing"
        unknown_claims = {
            "roof_type": {
                "claim_id": "clm_rt_u",
                "claim_key": "roof_type",
                "quote": "The shed roof has metal panels.",
                "line_id": "t_ru1",
                "turn_id": "t_ru1",
                "speaker_role": "unknown",
                "value_display": "Metal panels",
                "normalized": {"material": "metal"},
            }
        }
        discs_unk = evaluate_crosschecks(unknown_claims, [pf_roof])
        self.assertEqual([d["rule_id"] for d in discs_unk], ["roof_asbestos_warning"])
        self.assertNotIn("standard/safe roofing", discs_unk[0]["banner_text"].lower())
        self.assertNotIn("homeowner", discs_unk[0]["banner_text"].lower())
        self.assertIn('"The shed roof has metal panels."', discs_unk[0]["banner_text"])

        # 2b. Preserve C4 agreement guard: explicit corrugated fibre-cement claim matches photo (no false contradiction)
        agreed_asbestos_claims = {
            "roof_type": {
                "claim_id": "clm_rt_asb",
                "claim_key": "roof_type",
                "quote": "The shed roof has grey corrugated sheets.",
                "line_id": "t_ru2",
                "turn_id": "t_ru2",
                "speaker_role": "unknown",
                "value_display": "Grey corrugated sheets",
                "normalized": {"material": "corrugated"},
            }
        }
        self.assertEqual(evaluate_crosschecks(agreed_asbestos_claims, [pf_roof]), [])

        # 3. Empty quote fallback -> emits no invented claim and no empty quotation marks
        empty_quote_claims = {
            "roof_age": {
                "claim_id": "clm_ra_empty",
                "claim_key": "roof_age",
                "quote": "",
                "line_id": "t_re1",
                "turn_id": "t_re1",
                "speaker_role": "unknown",
                "value_display": "1980",
                "normalized": {"year": 1980},
            }
        }
        discs_empty = evaluate_crosschecks(empty_quote_claims, [pf_roof])
        self.assertEqual([d["rule_id"] for d in discs_empty], ["roof_asbestos_warning"])
        self.assertNotIn("standard/safe roofing", discs_empty[0]["banner_text"].lower())
        self.assertNotIn('""', discs_empty[0]["banner_text"])

    def test_seal_mapping_blurry_or_cannot_tell_stays_unknown_and_crosscheck_never_words_closed_sealed(self) -> None:
        """Blurry or cannot_tell cabinet maps to seal_on_lower_cover='unknown' (never 'sealed'),
        and crosscheck coercion wording never says 'closed/sealed'."""
        from reonic.listener.adapter import _collect_active_findings

        # 1. Blurry and cannot_tell cabinets stay seal_on_lower_cover="unknown" with no "sealed" wording
        for case_name, q_issues, vf in (
            ("blurry", ["blurry"], {}),
            ("cannot_tell", [], {"detail_visibility": "cannot_tell"}),
            ("not_visible", [], {"detail_visibility": "not_visible"}),
        ):
            sess = VisitSession(f"visit_seal_map_{case_name}")
            p = sess.add_photo(f"cab_{case_name}.jpg", f"sha_{case_name}")
            p.triage_status = "checked"
            p.triage = {
                "file": f"cab_{case_name}.jpg",
                "category": "meter_cabinet",
                "quality": "minor_issue",
                "hazards": [],
                "quality_issues": q_issues,
                "visual_facts": vf,
                "cabinet_inspection": {"replacement_likely_for_pv_or_heat_pump": "no"},
            }
            findings, _meta = _collect_active_findings(sess.active_records())
            self.assertEqual(len(findings), 1, case_name)
            f0 = findings[0]
            self.assertEqual(f0["seal_on_lower_cover"], "unknown", case_name)
            self.assertEqual(f0["replacement_likely"], "cannot_tell", case_name)
            self.assertNotIn("sealed", f0["replacement_coercion_reason"].lower(), case_name)
            self.assertNotIn("closed/sealed", f0["replacement_coercion_reason"].lower(), case_name)
            self.assertNotIn("sealed", f0["electrician_judgment"].lower(), case_name)

        # 2. Explicit closed_nar_cover / seal_on_lower_cover="yes" coerces to cannot_tell without "closed/sealed" wording
        sess_closed = VisitSession("visit_seal_map_closed")
        p_c = sess_closed.add_photo("cab_closed.jpg", "sha_closed")
        p_c.triage_status = "checked"
        p_c.triage = {
            "file": "cab_closed.jpg",
            "category": "meter_cabinet",
            "quality": "minor_issue",
            "hazards": ["closed_nar_cover"],
            "quality_issues": [],
            "visual_facts": {},
            "cabinet_inspection": {"replacement_likely_for_pv_or_heat_pump": "no"},
        }
        findings_c, _ = _collect_active_findings(sess_closed.active_records())
        self.assertEqual(len(findings_c), 1)
        fc = findings_c[0]
        self.assertEqual(fc["seal_on_lower_cover"], "yes")
        self.assertEqual(fc["replacement_likely"], "cannot_tell")
        self.assertNotIn("closed/sealed", fc["replacement_coercion_reason"].lower())
        self.assertNotIn("sealed", fc["replacement_coercion_reason"].lower())
        self.assertIn("lower cover is closed", fc["replacement_coercion_reason"].lower())
        self.assertNotIn("closed/sealed", fc["electrician_judgment"].lower())


if __name__ == "__main__":
    unittest.main()
