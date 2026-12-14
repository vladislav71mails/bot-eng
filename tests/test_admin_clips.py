import io
import tempfile
import unittest
from pathlib import Path

import web_admin


def listening(**extra):
    row = {
        "title": "A short scene",
        "item_type": "listening",
        "level": "A2",
        "status": "draft",
        "body": "Listen and choose.",
        "content": {"transcript": "Let's meet outside."},
    }
    row.update(extra)
    return row


class ClipValidationTests(unittest.TestCase):
    def test_local_clip_is_accepted(self):
        name = "a" * 32 + ".mp3"
        row, error = web_admin.validate_learning_item(listening(audio_url=f"/media/clips/{name}"))
        self.assertIsNone(error)
        self.assertEqual(row["audio_url"], f"/media/clips/{name}")

    def test_https_clip_is_accepted(self):
        _, error = web_admin.validate_learning_item(listening(audio_url="https://example.com/scene.mp3"))
        self.assertIsNone(error)

    def test_traversal_and_plain_text_are_rejected(self):
        for url in ("/media/clips/../secret.mp3", "not a url", "javascript:alert(1)", "/tmp/scene.mp3"):
            _, error = web_admin.validate_learning_item(listening(audio_url=url))
            self.assertIsNotNone(error, url)

    def test_word_requires_example_pronunciation(self):
        _, error = web_admin.validate_learning_item({
            "title": "hi",
            "item_type": "word",
            "body": "hi",
            "translation": "привет",
            "example": "Hi there.",
            "example_translation": "Привет.",
            "content": {"pronunciation_ru": "хай"},
        })
        self.assertIn("example_pronunciation_ru", error)


class ClipUploadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.original = web_admin.CLIPS_DIR
        web_admin.CLIPS_DIR = Path(self.tmp.name)
        self.client = web_admin.app.test_client()
        with self.client.session_transaction() as sess:
            sess["auth"] = True
            sess["csrf"] = "csrf-test"

    def tearDown(self):
        web_admin.CLIPS_DIR = self.original
        self.tmp.cleanup()

    def test_upload_preview_and_logout(self):
        response = self.client.post(
            "/api/media/clips",
            data={"file": (io.BytesIO(b"clip-bytes"), "scene.mp3")},
            headers={"X-CSRF-Token": "csrf-test"},
        )
        self.assertEqual(response.status_code, 200)
        url = response.get_json()["audio_url"]
        self.assertTrue(web_admin.local_clip_name(url))
        served = self.client.get(url)
        try:
            self.assertEqual(served.status_code, 200)
            self.assertEqual(served.data, b"clip-bytes")
        finally:
            served.close()
        logged_out = self.client.post("/logout", headers={"X-CSRF-Token": "csrf-test"})
        self.assertEqual(logged_out.status_code, 200)
        hidden = self.client.get(url)
        self.assertEqual(hidden.status_code, 401)

    def test_bad_extension_is_rejected(self):
        response = self.client.post(
            "/api/media/clips",
            data={"file": (io.BytesIO(b"nope"), "scene.exe")},
            headers={"X-CSRF-Token": "csrf-test"},
        )
        self.assertEqual(response.status_code, 400)

    def test_home_has_mobile_and_clip_controls(self):
        page = self.client.get("/").get_data(as_text=True)
        for marker in ("menuToggle", "liExamplePronunciation", "liClipUpload", "guideListen", "renderRecent", "p.get('q')", "view-users", "data-view=\"users\"", "sUsers", "users-layout", "syncEnabled", "sync-actions", "migration-sync-align.sql"):
            self.assertIn(marker, page)
