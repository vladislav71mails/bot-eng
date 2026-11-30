import tempfile
import unittest
from pathlib import Path

import local_store


class LocalStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.original = local_store.DB_PATH
        local_store.DB_PATH = Path(self.temp.name) / "learning.db"
        local_store.init_db()

    def tearDown(self):
        local_store.DB_PATH = self.original
        self.temp.cleanup()

    def test_insert_select_json_and_boolean_roundtrip(self):
        row = local_store.supabase.table("learning_items").insert({
            "item_type": "word", "title": "happen", "translation": "случаться",
            "status": "published", "content": {"pronunciation_ru": "хэ́пэн"},
            "tags": ["A1", "verb"],
        }).execute().data[0]
        self.assertIsInstance(row["id"], int)
        self.assertEqual(row["content"]["pronunciation_ru"], "хэ́пэн")
        self.assertEqual(row["tags"], ["A1", "verb"])
        rows = (local_store.supabase.table("learning_items").select("*")
                .eq("status", "published").order("id").limit(10).execute().data)
        self.assertEqual(rows[0]["title"], "happen")

    def test_update_is_recorded_in_durable_outbox(self):
        user = local_store.supabase.table("users").insert({"tg_id": 12345}).execute().data[0]
        local_store.supabase.table("users").update({
            "study_reminder_enabled": True, "study_reminder_time": "20:15"
        }).eq("id", user["id"]).execute()
        saved = local_store.supabase.table("users").select("*").eq("id", user["id"]).execute().data[0]
        self.assertTrue(saved["study_reminder_enabled"])
        self.assertEqual(saved["study_reminder_time"], "20:15")
        self.assertGreaterEqual(local_store.sync_status()["pending"], 2)

    def test_upsert_uses_composite_progress_key(self):
        user = local_store.supabase.table("users").insert({"tg_id": 77}).execute().data[0]
        payload = {"user_id": user["id"], "item_id": 9, "total_attempts": 1}
        local_store.supabase.table("user_item_progress").upsert(payload, on_conflict="user_id,item_id").execute()
        payload["total_attempts"] = 2
        result = local_store.supabase.table("user_item_progress").upsert(payload, on_conflict="user_id,item_id").execute()
        self.assertEqual(result.data[0]["total_attempts"], 2)
        count = local_store.supabase.table("user_item_progress").select("id").eq("user_id", user["id"]).execute().data
        self.assertEqual(len(count), 1)

    def test_settings_table_uses_user_id_primary_key(self):
        user = local_store.supabase.table("users").insert({"tg_id": 88}).execute().data[0]
        row = local_store.supabase.table("user_settings").upsert({
            "user_id": user["id"], "timezone": "Europe/Berlin",
            "notifications_enabled": True, "preferences": {"theme": "dark"},
        }, on_conflict="user_id").execute().data[0]
        self.assertEqual(row["user_id"], user["id"])
        self.assertTrue(row["notifications_enabled"])
        local_store.supabase.table("user_settings").update({
            "timezone": "Europe/Paris"
        }).eq("user_id", user["id"]).execute()
        saved = local_store.supabase.table("user_settings").select("*").eq("user_id", user["id"]).execute().data[0]
        self.assertEqual(saved["timezone"], "Europe/Paris")

    def test_delete_captures_rows_and_uses_correct_primary_key(self):
        user = local_store.supabase.table("users").insert({"tg_id": 99}).execute().data[0]
        local_store.supabase.table("user_settings").insert({"user_id": user["id"]}).execute()
        local_store.supabase.table("user_settings").delete().eq("user_id", user["id"]).execute()
        self.assertEqual(local_store.supabase.table("user_settings").select("*").execute().data, [])
        self.assertGreaterEqual(local_store.sync_status()["pending"], 2)


if __name__ == "__main__":
    unittest.main()
