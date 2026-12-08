"""tests/test_web_api.py — FastAPI REST API, Upload, Inline Edit, Re-edit, Settings & LAN PIN Auth."""

from __future__ import annotations

import json
import unittest

from tests.harness import DeskHarness, make_docx_bytes, make_png_bytes


class WebApiTests(unittest.TestCase):
    def test_upload_edit_reedit_export_and_settings_flow(self) -> None:
        with DeskHarness() as h:
            client = h.make_client(lan_mode=False)

            # 1. Health & status
            self.assertEqual(client.get("/api/health").status_code, 200)
            self.assertEqual(client.get("/").status_code, 200)

            # 2. Manual PR upload with .docx + press photo
            docx_bytes = make_docx_bytes(
                [
                    "DHAKA: Grameen Solar Energy signed a Tk900 crore power agreement with North Bengal Textile Association on Tuesday to install rooftop panels across 45 mills."
                ]
            )
            photo_bytes = make_png_bytes(600, 400)
            up = client.post(
                "/api/stories/upload",
                data={"subject": "Grameen Solar Tk900cr pact", "sender": "reporter@newsroom.org"},
                files=[
                    ("files", ("solar_pact.docx", docx_bytes, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")),
                    ("files", ("ceremony.png", photo_bytes, "image/png")),
                ],
            )
            self.assertEqual(up.status_code, 200)
            up_data = up.json()
            self.assertEqual(up_data["disposition"], "ACCEPTED")
            sid = up_data["story_id"]

            # 3. Flush queue -> story becomes READY
            fl = client.post("/api/actions/flush")
            self.assertEqual(fl.status_code, 200)
            self.assertEqual(fl.json()["edited"], 1)

            detail = client.get(f"/api/stories/{sid}").json()
            self.assertEqual(detail["status"], "READY")
            self.assertEqual(len(detail["attachments"]), 2)
            photo_att = [a for a in detail["attachments"] if a["role"] == "photo"][0]

            # 4. Serve photo blob & verify path traversal / unknown digest returns 404
            self.assertEqual(client.get(f"/api/blobs/{photo_att['sha256']}").status_code, 200)
            self.assertEqual(client.get("/api/blobs/not-a-valid-sha").status_code, 404)
            self.assertEqual(client.get("/api/blobs/" + "0" * 64).status_code, 404)

            # 5. Inline copy edit + check off flag + mark published
            patch_res = client.patch(
                f"/api/stories/{sid}",
                json={
                    "headline": "Grameen Solar signs Tk900 crore textile power pact",
                    "checked_flags": [0],
                    "status": "PUBLISHED",
                },
            )
            self.assertEqual(patch_res.status_code, 200)
            patched = patch_res.json()
            self.assertTrue(patched["editor_edited"])
            self.assertEqual(patched["status"], "PUBLISHED")
            self.assertEqual(patched["checked_flags"], [0])

            # 6. Single-story Re-edit with custom instruction
            re_res = client.post(
                f"/api/stories/{sid}/reedit",
                json={"instruction": "Lead with the 45 textile mills figure."},
            )
            self.assertEqual(re_res.status_code, 200)
            self.assertEqual(re_res.json()["status"], "READY")

            # 7. On-demand .docx and .zip downloads
            docx_resp = client.get(f"/api/stories/{sid}/export/docx")
            self.assertEqual(docx_resp.status_code, 200)
            self.assertTrue(docx_resp.content.startswith(b"PK"))

            zip_resp = client.get(f"/api/stories/{sid}/export/zip")
            self.assertEqual(zip_resp.status_code, 200)
            self.assertTrue(zip_resp.content.startswith(b"PK"))

            # 8. Settings GET never exposes raw secrets
            settings_resp = client.get("/api/settings")
            self.assertEqual(settings_resp.status_code, 200)
            raw_dump = json.dumps(settings_resp.json())
            self.assertNotIn("supersecretapppass", raw_dump)
            self.assertNotIn("fake-gemini-key-1234", raw_dump)
            self.assertNotIn("fake-openrouter-key-5678", raw_dump)

            # 9. Settings PUT validates config cleanly
            bad_put = client.put("/api/settings", json={"config": {"mailbox": {"typo": 1}}})
            self.assertEqual(bad_put.status_code, 400)

    def test_lan_mode_enforces_desk_pin_cookie_auth(self) -> None:
        with DeskHarness(desk_pin="654321") as h:
            client = h.make_client(lan_mode=True)

            # Unauthenticated API requests blocked with 401
            self.assertEqual(client.get("/api/stories").status_code, 401)
            self.assertEqual(client.get("/api/status").status_code, 401)
            # Auth status & health stay accessible
            auth = client.get("/api/auth/status").json()
            self.assertTrue(auth["lan_mode"])
            self.assertFalse(auth["authenticated"])

            # Wrong PIN -> 401
            self.assertEqual(client.post("/api/auth/login", json={"pin": "000000"}).status_code, 401)

            # Correct PIN -> sets cookie -> API succeeds
            ok = client.post("/api/auth/login", json={"pin": "654321"})
            self.assertEqual(ok.status_code, 200)
            self.assertEqual(client.get("/api/stories").status_code, 200)

            # Logout clears cookie -> 401 again
            client.post("/api/auth/logout")
            self.assertEqual(client.get("/api/stories").status_code, 401)


if __name__ == "__main__":
    unittest.main()
