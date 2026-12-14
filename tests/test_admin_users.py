import tempfile
import unittest
from pathlib import Path

import local_store
import db
import web_admin


class AdminUsersTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.original = local_store.DB_PATH
        local_store.DB_PATH = Path(self.temp.name) / "learning.db"
        local_store._db_initialized = False
        local_store.init_db()
        self.client = web_admin.app.test_client()
        with self.client.session_transaction() as sess:
            sess["auth"] = True
            sess["csrf"] = "csrf-test"

        self.tg = local_store.supabase.table("users").insert({
            "tg_id": 701,
            "study_reminder_enabled": True,
            "study_reminder_time": "19:00",
            "study_reminder_timezone": "Europe/Moscow",
        }).execute().data[0]
        self.vk = local_store.supabase.table("users").insert({
            "vk_id": "vk-admin-1",
            "study_reminder_enabled": False,
            "study_reminder_timezone": "Europe/Berlin",
        }).execute().data[0]
        item = local_store.supabase.table("learning_items").insert({
            "item_type": "word", "title": "apple", "translation": "яблоко",
            "status": "published", "level": "A1",
        }).execute().data[0]
        local_store.supabase.table("answer_events").insert({
            "user_id": self.tg["id"], "item_id": item["id"], "skill": "vocabulary",
            "is_correct": True, "response_text": "яблоко", "expected_text": "яблоко",
        }).execute()
        local_store.supabase.table("learning_sessions").insert({
            "user_id": self.tg["id"], "platform": "tg", "session_type": "word",
            "status": "completed", "answered_count": 1, "correct_count": 1, "items_total": 1,
        }).execute()

    def tearDown(self):
        local_store.DB_PATH = self.original
        local_store._db_initialized = False
        self.temp.cleanup()

    def test_list_requires_auth(self):
        anon = web_admin.app.test_client()
        response = anon.get("/api/users")
        self.assertEqual(response.status_code, 401)

    def test_list_filters_and_activity(self):
        listing = self.client.get("/api/users").get_json()
        self.assertEqual(listing["summary"]["total"], 2)
        self.assertEqual(listing["summary"]["telegram"], 1)
        self.assertEqual(listing["summary"]["vk"], 1)
        ids = {row["id"] for row in listing["data"]}
        self.assertEqual(ids, {self.tg["id"], self.vk["id"]})
        tg_row = next(row for row in listing["data"] if row["id"] == self.tg["id"])
        self.assertEqual(tg_row["activity"]["attempts"], 1)
        self.assertEqual(tg_row["activity"]["sessions"], 1)

        only_vk = self.client.get("/api/users?platform=vk").get_json()
        self.assertEqual([row["id"] for row in only_vk["data"]], [self.vk["id"]])
        reminders = self.client.get("/api/users?reminder=on").get_json()
        self.assertEqual([row["id"] for row in reminders["data"]], [self.tg["id"]])
        search = self.client.get("/api/users?q=701").get_json()
        self.assertEqual([row["id"] for row in search["data"]], [self.tg["id"]])

    def test_detail_settings_and_delete(self):
        detail = self.client.get("/api/users/" + self.tg["id"]).get_json()
        self.assertEqual(detail["user"]["tg_id"], 701)
        self.assertEqual(detail["stats"]["attempts"], 1)
        self.assertEqual(detail["events"][0]["item_title"], "apple")
        self.assertEqual(detail["sessions"][0]["platform"], "tg")

        saved = self.client.put(
            "/api/users/" + self.tg["id"] + "/settings",
            json={
                "study_reminder_enabled": True,
                "study_reminder_time": "08:00",
                "study_reminder_timezone": "UTC",
            },
            headers={"X-CSRF-Token": "csrf-test"},
        )
        self.assertEqual(saved.status_code, 200)
        body = saved.get_json()
        self.assertEqual(body["study_reminder_time"], "08:00")
        self.assertEqual(body["study_reminder_timezone"], "UTC")

        missing_csrf = self.client.put(
            "/api/users/" + self.tg["id"] + "/settings",
            json={"study_reminder_enabled": False},
        )
        self.assertEqual(missing_csrf.status_code, 403)

        deleted = self.client.delete(
            "/api/users/" + self.tg["id"],
            headers={"X-CSRF-Token": "csrf-test"},
        )
        self.assertEqual(deleted.status_code, 200)
        listing = self.client.get("/api/users").get_json()
        self.assertEqual(listing["summary"]["total"], 1)
        self.assertEqual(
            local_store.supabase.table("answer_events").select("id").eq("user_id", self.tg["id"]).execute().data,
            [],
        )

    def test_dashboard_includes_user_count(self):
        summary = self.client.get("/api/dashboard/summary").get_json()
        self.assertEqual(summary["users"], 2)

    def test_sync_status_and_settings_api(self):
        status = self.client.get("/api/sync/status").get_json()
        self.assertIn("pending", status)
        self.assertIn("tables", status)
        saved = self.client.post(
            "/api/sync/settings",
            json={"enabled": False, "interval": 45},
            headers={"X-CSRF-Token": "csrf-test"},
        )
        self.assertEqual(saved.status_code, 200)
        body = saved.get_json()
        self.assertFalse(body["enabled"])
        self.assertEqual(body["interval"], 45)
        queued = self.client.post(
            "/api/sync/enqueue",
            json={"tables": ["users"]},
            headers={"X-CSRF-Token": "csrf-test"},
        )
        self.assertEqual(queued.status_code, 200)
        self.assertGreaterEqual(queued.get_json()["queued"], 2)

    def test_db_helpers_filter_linked_accounts(self):
        linked = local_store.supabase.table("users").insert({
            "tg_id": 702, "vk_id": "vk-linked",
        }).execute().data[0]
        rows = db.list_admin_users(platform="linked")
        self.assertEqual([row["id"] for row in rows], [linked["id"]])


if __name__ == "__main__":
    unittest.main()
