"""tests/test_web_api.py — FastAPI REST API, Upload, Inline Edit, Re-edit, Settings & LAN PIN Auth."""

from __future__ import annotations

import io
import json
import unittest
import zipfile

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

            # 9. Settings PUT validates config cleanly & persists collect_since + lookback_days
            bad_put = client.put("/api/settings", json={"config": {"mailbox": {"typo": 1}}})
            self.assertEqual(bad_put.status_code, 400)

            cur_cfg = settings_resp.json()["config"]
            self.assertEqual(cur_cfg["mailbox"]["collect_since"], "")
            self.assertEqual(cur_cfg["mailbox"]["lookback_days"], 5)

            cur_cfg["mailbox"]["collect_since"] = "2026-12-10T11:45"
            cur_cfg["mailbox"]["lookback_days"] = 14
            ok_put = client.put("/api/settings", json={"config": cur_cfg})
            self.assertEqual(ok_put.status_code, 200)
            saved_mb = ok_put.json()["config"]["mailbox"]
            self.assertEqual(saved_mb["collect_since"], "2026-12-10T11:45:00")
            self.assertEqual(saved_mb["lookback_days"], 14)

            cur_cfg["mailbox"]["collect_since"] = "invalid-timestamp"
            bad_cutoff = client.put("/api/settings", json={"config": cur_cfg})
            self.assertEqual(bad_cutoff.status_code, 400)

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

    def test_zip_batch_upload_splits_stories_pairs_photos_and_deletes(self) -> None:
        with DeskHarness() as h:
            client = h.make_client(lan_mode=False)

            doc_a = make_docx_bytes(
                [
                    "DHAKA: Robi Axiata launched a Tk450 crore rural 4G tower expansion programme across northern districts on Monday."
                ]
            )
            doc_bn = make_docx_bytes(
                [
                    "ঢাকা: আইইইই বাংলাদেশ শাখা আজ ঢাকায় বার্ষিক প্রকৌশল সম্মেলন আয়োজন করেছে বলে এক সংবাদ বিজ্ঞপ্তিতে জানানো হয়েছে।"
                ]
            )
            doc_bijoy = make_docx_bytes(
                ["†`‡ki A_©‰bwZK Dbœq‡b †K›`ªxq e¨vsK bZzb cÖKí Pvjy K‡i‡Q Ges e¨emvqxiv †mB cÖK‡í †hvM w`‡q‡Qb|"]
            )
            photo_robi = make_png_bytes(600, 400, color=(40, 90, 140))
            photo_ieee = make_png_bytes(600, 400, color=(140, 70, 50))

            zbuf = io.BytesIO()
            with zipfile.ZipFile(zbuf, "w") as zf:
                zf.writestr("PRs/Robi.docx", doc_a)
                zf.writestr("PRs/Robi.png", photo_robi)
                zf.writestr("PRs/Robi_Copy.docx", doc_a)  # Exact duplicate
                zf.writestr("PRs/PR_IEEE_TAK.docx", doc_bn)
                zf.writestr("PRs/PR_IEE_TAK.png", photo_ieee)  # Fuzzy stem match
                zf.writestr("PRs/NCC_Bijoy.docx", doc_bijoy)
                zf.writestr("__MACOSX/._Robi.docx", b"junk")

            resp = client.post(
                "/api/stories/upload",
                files=[("files", ("PRs.zip", zbuf.getvalue(), "application/zip"))],
            )
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertTrue(body["batch"])
            self.assertEqual(body["accepted"], 2)
            self.assertEqual(body["skipped_dup"], 1)
            self.assertEqual(body["needs_check"], 1)

            inbox = client.get("/api/stories?view=inbox").json()["items"]
            self.assertEqual(len(inbox), 3)
            by_file = {s["primary_filename"]: s for s in inbox}
            self.assertEqual(by_file["Robi.docx"]["photo_count"], 1)
            self.assertEqual(by_file["PR_IEEE_TAK.docx"]["photo_count"], 1)

            # Delete one story cleanly
            del_id = by_file["Robi.docx"]["id"]
            self.assertEqual(client.delete(f"/api/stories/{del_id}").status_code, 200)
            self.assertEqual(client.get(f"/api/stories/{del_id}").status_code, 404)

    def test_security_host_csrf_imap_exfil_and_session_revocation(self) -> None:
        with DeskHarness(desk_pin="654321") as h:
            local = h.make_client(lan_mode=False)

            # Localhost mode blocks DNS-rebinding Host headers
            self.assertEqual(
                local.get("/api/settings", headers={"Host": "evil.attacker.example"}).status_code,
                403,
            )
            # Cross-origin / cross-site mutating API requests blocked
            self.assertEqual(
                local.post("/api/actions/flush", headers={"Origin": "https://evil.example"}).status_code,
                403,
            )
            self.assertEqual(
                local.post("/api/actions/flush", headers={"Sec-Fetch-Site": "cross-site"}).status_code,
                403,
            )

            # test-imap refuses to send stored password to a different host/email/port
            exfil = local.post(
                "/api/settings/test-imap",
                json={"imap_host": "attacker.example", "imap_port": 993, "email_address": "inbox@newsroom.org"},
            )
            self.assertEqual(exfil.status_code, 400)

            # PUT /api/settings refuses to change IMAP_HOST while keeping stored EMAIL_PASSWORD
            put_exfil = local.put(
                "/api/settings",
                json={"secrets": {"IMAP_HOST": "attacker.example"}},
            )
            self.assertEqual(put_exfil.status_code, 400)

            # LAN mode session revocation on logout replay AND on PIN rotation
            lan = h.make_client(lan_mode=True)
            login = lan.post("/api/auth/login", json={"pin": "654321"})
            self.assertEqual(login.status_code, 200)
            saved_cookie = login.cookies.get("opendesk_session")
            self.assertIsNotNone(saved_cookie)

            # Logout revokes server-side session so replaying old cookie fails with 401
            lan.post("/api/auth/logout")
            lan.cookies.set("opendesk_session", saved_cookie)
            self.assertEqual(lan.get("/api/stories").status_code, 401)

            # Re-login, rotate PIN -> existing session immediately revoked
            lan.cookies.clear()
            self.assertEqual(lan.post("/api/auth/login", json={"pin": "654321"}).status_code, 200)
            self.assertEqual(
                lan.put("/api/settings", json={"secrets": {"DESK_PIN": "999888"}}).status_code,
                200,
            )
            self.assertEqual(lan.get("/api/stories").status_code, 401)
            self.assertEqual(lan.post("/api/auth/login", json={"pin": "999888"}).status_code, 200)
            self.assertEqual(lan.get("/api/stories").status_code, 200)

    def test_unicode_blob_filename_pasted_dash_pr_style_override_and_corrupt_config(self) -> None:
        with DeskHarness() as h:
            client = h.make_client(lan_mode=False)

            # 1. Non-Latin-1 photo filename serves cleanly with RFC 5987 Content-Disposition & private cache
            photo = make_png_bytes(600, 400)
            pr_text = (
                "Dhaka Bank Limited announced a Tk600 crore SME credit facility on Tuesday.\n"
                "--\n"
                "The second section after a dash divider confirms 40 per cent growth across 12 districts in Bangladesh."
            )
            up = client.post(
                "/api/stories/upload",
                data={"raw_text": pr_text, "subject": "ব্যাংক সংবাদ"},
                files=[("files", ("ছবি “launch”.png", photo, "image/png"))],
            )
            self.assertEqual(up.status_code, 200)
            body = up.json()
            self.assertEqual(body["disposition"], "ACCEPTED")
            self.assertGreaterEqual(body["story"]["word_count"], 25)
            photo_att = [a for a in body["story"]["attachments"] if a["role"] == "photo"][0]

            blob_resp = client.get(f"/api/blobs/{photo_att['sha256']}")
            self.assertEqual(blob_resp.status_code, 200)
            self.assertIn("filename*=UTF-8''", blob_resp.headers["content-disposition"])
            self.assertTrue(blob_resp.headers["cache-control"].startswith("private,"))

            # 2. Style guide save writes to state/style_guide.md (not repo root style_guide.md)
            sg_put = client.put("/api/settings", json={"style_guide": "# Custom House Rules\n- Always use British English."})
            self.assertEqual(sg_put.status_code, 200)
            self.assertTrue((h.root / "state" / "style_guide.md").is_file())
            self.assertFalse((h.root / "style_guide.md").is_file())
            self.assertIn("override", sg_put.json()["diagnostics"]["style_guide_source"])

            # 3. Booting with corrupt config.json still opens Settings & Status so user can repair it
            (h.root / "config.json").write_text("{ corrupt json", encoding="utf-8")
            broken_client = h.make_client(lan_mode=False)
            st_resp = broken_client.get("/api/status")
            self.assertEqual(st_resp.status_code, 200)
            self.assertTrue(st_resp.json()["config_health"]["config_error"])
            set_resp = broken_client.get("/api/settings")
            self.assertEqual(set_resp.status_code, 200)
            self.assertTrue(set_resp.json()["diagnostics"]["config_error"])

    def test_favicon_svg_and_index_brand_mark(self) -> None:
        with DeskHarness() as h:
            client = h.make_client(lan_mode=False)
            for path in ("/favicon.svg", "/favicon.ico"):
                fav = client.get(path)
                self.assertEqual(fav.status_code, 200)
                self.assertIn("image/svg+xml", fav.headers["content-type"])
                self.assertIn("<svg", fav.text)

            idx = client.get("/")
            self.assertEqual(idx.status_code, 200)
            self.assertIn('rel="icon" type="image/svg+xml" href="data:image/svg+xml,', idx.text)
            self.assertIn('class="brand-mark"', idx.text)


if __name__ == "__main__":
    unittest.main()
