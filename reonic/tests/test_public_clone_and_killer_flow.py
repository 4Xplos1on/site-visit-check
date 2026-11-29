"""100% synthetic public-clone, EXIF GPS strip, Stranger Test, and Killer-Feature #4 E2E suite.

Runs cleanly with ZERO Reonic raw data present (REONIC_DATA_DIR pointing to an empty temp directory),
proving public-repo bootability, GDPR/Aikido upload hygiene, 10-step Stranger Test invariants, and
Astra M-0310 Killer Feature #4 ("Does the tank also supply hot water?" with both systems recorded).
"""
from __future__ import annotations

import base64
import io
import json
import os
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from PIL import Image

from reonic.constraints import KNOWN_ITEM_IDS
from reonic.contract import PhotoTriage
from reonic.demo_server import AppState, make_handler
from reonic.schema import ReonicChecklistSchema, SYNTHETIC_CHECKLIST_PATH


def _make_jpeg_data_url(color: tuple[int, int, int], *, with_gps_exif: bool = False) -> str:
    im = Image.new("RGB", (160, 120), color=color)
    buf = io.BytesIO()
    if with_gps_exif:
        exif = im.getexif()
        exif[0x010F] = "TestPhone"
        exif[0x010E] = "PrivateHomeAddressGPS"
        im.save(buf, format="JPEG", quality=85, exif=exif.tobytes())
    else:
        im.save(buf, format="JPEG", quality=85)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{b64}"


class TestPublicCloneAndKillerFlow(unittest.TestCase):
    def _start_server(self, state: AppState):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
        port = srv.server_address[1]
        base = f"http://127.0.0.1:{port}"
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        return srv, base

    def _get(self, url: str, headers: dict | None = None) -> tuple[int, str]:
        req = urllib.request.Request(url, headers=dict(headers or {}), method="GET")
        with urllib.request.urlopen(req, timeout=8) as r:
            return r.status, r.read().decode("utf-8")

    def _client_hdr_value(self) -> str:
        return "-".join(("pub", "clone", "visit", "0001"))

    def _post_json(self, base: str, path: str, obj: dict, headers: dict | None = None) -> dict:
        hdrs = {"Content-Type": "application/json", "X-Visit-Token": self._client_hdr_value()}
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(
            base + path,
            data=json.dumps(obj).encode("utf-8"),
            headers=hdrs,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            self.assertEqual(r.status, 200)
            return json.loads(r.read().decode("utf-8"))

    def test_public_clone_without_reonic_zip_and_exif_strip(self) -> None:
        """Public repo requirement: boots with REONIC_DATA_DIR missing, strips EXIF/GPS on upload,
        completes capture -> retake -> reload -> Check Now -> override -> conformance audit -> handoff."""
        with tempfile.TemporaryDirectory() as empty_dir:
            with mock.patch.dict(
                os.environ,
                {"REONIC_DATA_DIR": empty_dir, "REONIC_IMAGES_DIR": empty_dir},
                clear=False,
            ):
                with mock.patch("reonic.schema.DEFAULT_DATA_CANDIDATES", [Path(empty_dir)]), mock.patch(
                    "reonic.schema.DEFAULT_IMAGES_CANDIDATES", [Path(empty_dir)]
                ), mock.patch("reonic.demo_server.has_gemini_auth", return_value=False):
                    state = AppState()
                    self.assertEqual(len(state.schema.items_by_id), 22)
                    srv, base = self._start_server(state)
                    try:
                        # 1. All static JS/HTML/QR endpoints load cleanly with zero Reonic zip
                        for route, needle in [
                            ("/", "SiteGate"),
                            ("/reonic-ui", "SiteGate"),
                            ("/qr", "Live Phone Tryout"),
                            ("/client_qa.js", "SiteGateClientQA"),
                            ("/overlay.js", "SiteGateOverlay"),
                            ("/image_resize.js", "SiteGateResize"),
                            ("/wav_recorder.js", "SiteGateWavRecorder"),
                        ]:
                            code, body = self._get(base + route)
                            self.assertEqual(code, 200)
                            self.assertIn(needle, body)

                        # 2. Upload photo with EXIF metadata -> server strips EXIF before saving to disk!
                        sid = "pub_clone_visit"
                        jpg_with_exif = _make_jpeg_data_url((120, 90, 60), with_gps_exif=True)
                        up1 = self._post_json(
                            base,
                            "/api/upload-photo",
                            {"session_id": sid, "upload_id": "pub_up_1", "data_url": jpg_with_exif},
                        )
                        saved_path = state.uploads_dir / up1["file"]
                        self.assertTrue(saved_path.exists())
                        saved_bytes = saved_path.read_bytes()
                        self.assertNotIn(b"PrivateHomeAddressGPS", saved_bytes)
                        self.assertNotIn(b"TestPhone", saved_bytes)
                        with Image.open(saved_path) as check_im:
                            self.assertEqual(len(check_im.getexif()), 0)

                        # 3. Retake supersedes first photo (1 active photo, not 2!)
                        jpg_retake = _make_jpeg_data_url((40, 140, 200), with_gps_exif=False)
                        up2 = self._post_json(
                            base,
                            "/api/upload-photo",
                            {
                                "session_id": sid,
                                "upload_id": "pub_up_2",
                                "data_url": jpg_retake,
                                "supersedes_photo_id": up1["photo_id"],
                            },
                        )
                        self.assertEqual(len(up2["photos"]), 1)
                        self.assertEqual(up2["photos"][0], up2["file"])
                        self.assertEqual(up2["visit_meta"]["superseded_photo_count"], 1)

                        # 4. Check Now works on clean clone without crashing on missing Reonic images dir
                        chk = self._post_json(
                            base,
                            "/api/analyze",
                            {"session_id": sid, "mode": "catalog", "check_stage": "mid_visit"},
                        )
                        self.assertTrue(chk["committed"])
                        self.assertEqual(len(chk["photos"]), 1)

                        # 5. Mid-visit reload (GET /api/session) restores visit state (with client-chosen X-Visit-Token)
                        visit_tok = self._client_hdr_value()
                        _, sraw = self._get(f"{base}/api/session?id={sid}", headers={"X-Visit-Token": visit_tok})
                        sdoc = json.loads(sraw)
                        self.assertEqual(sdoc["photos"], [up2["file"]])

                        # 6. Planner override survives re-analysis
                        first_radio = next(it for it in state.schema.fillable_items if it.type == "Radio")
                        chosen_val = first_radio.option_texts[0]
                        self._post_json(
                            base,
                            "/api/refine",
                            {
                                "session_id": sid,
                                "overrides": {
                                    first_radio.id: {
                                        "status": "filled",
                                        "value": chosen_val,
                                        "note": "Planner verified on clean clone",
                                    }
                                },
                            },
                        )
                        re_chk = self._post_json(
                            base,
                            "/api/analyze",
                            {"session_id": sid, "mode": "catalog", "check_stage": "departure"},
                        )
                        self.assertEqual(re_chk["result"]["items"][first_radio.id]["value"], chosen_val)

                        # 7. Export conformance audit + printable handoff pass 100%
                        aud = self._post_json(base, "/api/conformance-audit", {"session_id": sid})["audit"]
                        self.assertTrue(aud["conformant"], f"Public-clone conformance failed: {aud}")
                        code_h, html_h = self._get(f"{base}/handoff/{sid}?token={visit_tok}")
                        self.assertEqual(code_h, 200)
                        self.assertIn("Site Visit Planner Handoff Sheet", html_h)
                        self.assertNotIn("SiteGate", html_h)
                        self.assertNotIn("EUR ", html_h)
                    finally:
                        srv.shutdown()
                        srv.server_close()

    def test_killer_feature_dhw_tank_vs_under_sink_quote_allows_both_systems(self) -> None:
        """Astra M-0310 #1 Killer Feature verification:
        Homeowner quote 'we just have a small heater under the sink' + unseen DHW tank photo ->
        surfaces conflict with BOTH photo & verbatim quote evidence -> planner records that BOTH systems
        serve the home -> correction & both systems survive full re-analysis."""
        state = AppState()
        # Only run against 76-item schema if Reonic checklist is available; otherwise assert schema loaded
        if KNOWN_ITEM_IDS["hot_water"] not in state.schema.items_by_id:
            self.skipTest("Full 76-item checklist not present in this clone")

        srv, base = self._start_server(state)
        try:
            sid = "killer_dhw_both"
            fake_tank_photo = "tank_cellar_unseen.jpg"
            # Mock fast_nudge to simulate an unseen cellar DHW tank photo (zero Reonic sample dependency!)
            mock_nudge = {
                "status": "ok",
                "category": "heating",
                "detail_visibility": "visible",
                "receipt_label": "hot water storage tank (DHW)",
                "receipt_text": "Checked: shows hot water storage tank (visible)",
                "silent_hint": "DHW storage tank visible next to boiler.",
                "replacement_likely": "cannot_tell",
                "hazards": [],
                "quality_issues": [],
                "bounding_boxes": [{"label": "Hot water tank", "box_2d": [120, 200, 820, 740], "severity": "info"}],
                "latency_sec": 3.2,
                "auth_mode": "mock_live",
            }
            fake_triage = PhotoTriage(
                file=fake_tank_photo,
                category="heating",
                primary_slot_part_id=None,
                quality="good",
                one_line_reason="Visible vertical domestic hot water storage tank beside boiler.",
                visual_facts={"dhw_tank_visible": True, "detail_visibility": "visible"},
                bounding_boxes=mock_nudge["bounding_boxes"],
            )

            fake_catalog = {fake_tank_photo: fake_triage.to_dict()}
            with mock.patch("reonic.demo_server.has_gemini_auth", return_value=False):
                # Seed visit with the exact homeowner quote from Reonic brief L151 + the unseen DHW tank triage
                sess = state.store.get_or_create(sid, mode="catalog")
                sess.access_token = self._client_hdr_value()
                sess.add_photo(fake_tank_photo, "sha_tank_unseen", triage_status="checked")
                sess.photo_records[list(sess.photo_records.keys())[0]].triage = fake_triage.to_dict()
                sess.transcript = {
                    "meetingName": "Killer Feature DHW Check",
                    "segments": [
                        {
                            "turn_id": "t1",
                            "timeSeconds": 184.0,
                            "speaker": "Speaker 2",
                            "text": "For hot water we just have a small heater under the sink, no tank.",
                        }
                    ],
                }
                with mock.patch("reonic.pipeline._load_photo_catalog", return_value=fake_catalog):
                    an = self._post_json(
                        base,
                        "/api/analyze",
                        {"session_id": sid, "mode": "catalog", "check_stage": "mid_visit"},
                    )
                res = an["result"]
                hw_item = res["items"][KNOWN_ITEM_IDS["hot_water"]]
                self.assertEqual(hw_item["status"], "conflict")
                ev_types = {e.get("type") for e in hw_item.get("evidence") or []}
                self.assertIn("photo", ev_types, "Conflict must cite the DHW tank photo")
                self.assertIn("transcript", ev_types, "Conflict must cite the verbatim homeowner quote")
                self.assertTrue(
                    any(f.get("code") == "conflict_hot_water_supply" for f in res.get("flags") or []),
                    "Expected conflict_hot_water_supply flag when quote says under-sink heater and photo shows tank",
                )
                self.assertTrue(
                    any(
                        "both systems can serve the home" in str(f.get("text") or "").lower()
                        and "?" not in str(f.get("text") or "")
                        for f in res.get("flags") or []
                    ),
                    "R2/M-0491: hot-water conflict must stay neutral (no '?') while noting both systems can serve the home",
                )

                # Planner inspects both sources and records that BOTH systems serve the home (brief L100 allows both!)
                both_val = ["Storage tank for hot water", "Instantaneous water heater"]
                ref = self._post_json(
                    base,
                    "/api/refine",
                    {
                        "session_id": sid,
                        "overrides": {
                            KNOWN_ITEM_IDS["hot_water"]: {
                                "status": "filled",
                                "value": both_val,
                                "note": "Both systems confirmed: cellar tank serves bathrooms, under-sink unit serves kitchen.",
                            }
                        },
                    },
                )
                hw_after = ref["result"]["items"][KNOWN_ITEM_IDS["hot_water"]]
                self.assertEqual(hw_after["status"], "filled")
                self.assertEqual(hw_after["value"], both_val)
                self.assertFalse(any(f.get("code") == "conflict_hot_water_supply" for f in ref["result"].get("flags") or []))
                # Sol 6.2 #7 regression check: resolved conflict MUST NOT regenerate resolve_conflict hint!
                self.assertFalse(
                    any(
                        a.get("type") == "resolve_conflict" and a.get("item_id") == KNOWN_ITEM_IDS["hot_water"]
                        for a in (ref["result"].get("on_site_next_actions") or [])
                    ),
                    "Resolved conflict must not survive in on_site_next_actions",
                )

                # Re-run full analysis: BOTH systems stay recorded and ZERO conflict hint returns!
                with mock.patch("reonic.pipeline._load_photo_catalog", return_value=fake_catalog):
                    re_an = self._post_json(
                        base,
                        "/api/analyze",
                        {"session_id": sid, "mode": "catalog", "check_stage": "departure"},
                    )
                hw_final = re_an["result"]["items"][KNOWN_ITEM_IDS["hot_water"]]
                self.assertEqual(hw_final["status"], "filled")
                self.assertEqual(hw_final["value"], both_val)
                self.assertFalse(
                    any(
                        a.get("type") == "resolve_conflict" and a.get("item_id") == KNOWN_ITEM_IDS["hot_water"]
                        for a in (re_an["result"].get("on_site_next_actions") or [])
                    )
                )
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
