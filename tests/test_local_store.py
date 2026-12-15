import tempfile
import unittest
from pathlib import Path

import local_store


class LocalStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.original = local_store.DB_PATH
        local_store.DB_PATH = Path(self.temp.name) / "learning.db"
        local_store.init_db()

    def tearDown(self):
        local_store.DB_PATH = self.original
        self.temp.cleanup()

    def test_relative_database_path_is_resolved_from_project_root(self):
        expected = local_store.PROJECT_ROOT / "data" / "learning.db"
        self.assertEqual(local_store._resolve_db_path("data/learning.db"), expected.resolve())

    def test_absolute_database_path_is_preserved(self):
        absolute = Path(self.temp.name) / "custom.db"
        self.assertEqual(local_store._resolve_db_path(absolute), absolute.resolve())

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
        self.assertGreaterEqual(local_store.sync_status()["pending"], 1)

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
        self.assertGreaterEqual(local_store.sync_status()["pending"], 1)

    def test_init_db_is_idempotent_for_the_same_path(self):
        local_store.init_db()
        path = local_store._db_initialized_path
        self.assertEqual(path, str(local_store.DB_PATH))
        local_store.init_db()
        self.assertEqual(local_store._db_initialized_path, path)
        rows = local_store.supabase.table("users").select("*").execute().data
        self.assertEqual(rows, [])

    def test_sync_settings_and_snapshot_queue(self):
        saved = local_store.set_sync_settings(enabled=False, interval=15)
        self.assertFalse(saved["enabled"])
        self.assertEqual(saved["interval"], 15)
        user = local_store.supabase.table("users").insert({"tg_id": 4242}).execute().data[0]
        queued = local_store.enqueue_snapshot(["users"])
        self.assertGreaterEqual(queued["queued"], 1)
        status = local_store.sync_status()
        self.assertGreaterEqual(status["pending"], 1)
        self.assertIn("users", status["tables"])
        payload = local_store._remote_payload("users", {
            "id": user["id"],
            "study_reminder_enabled": 1,
            "last_reminder_date": "2026-12-14T10:00:00+00:00",
            "tags": "not-used",
        })
        self.assertTrue(payload["study_reminder_enabled"])
        self.assertEqual(payload["last_reminder_date"], "2026-12-14")
        item_payload = local_store._remote_payload("learning_items", {
            "tags": '["a"]', "content": '{"x":1}', "is_correct": 0,
        })
        self.assertEqual(item_payload["tags"], ["a"])
        self.assertEqual(item_payload["content"], {"x": 1})
        session_payload = local_store._remote_payload("learning_sessions", {
            "id": 19, "user_id": user["id"], "started_at": None,
            "paused_at": None, "updated_at": "2026-12-13T09:57:30+00:00",
        })
        self.assertEqual(session_payload["started_at"], "2026-12-13T09:57:30+00:00")
        self.assertNotIn("paused_at", session_payload)
        order = local_store._outbox_order_sql()
        self.assertIn("WHEN 'users' THEN 0", order)
        self.assertIn("WHEN 'answer_events' THEN 9", order)

    def test_new_session_stores_started_at(self):
        import db
        user = local_store.supabase.table("users").insert({"tg_id": 4243}).execute().data[0]
        session = db.create_learning_session(user["id"], "tg", "word", [1, 2])
        self.assertTrue(session.get("started_at"))

    def test_outbox_keeps_one_job_per_row(self):
        user = local_store.supabase.table("users").insert({"tg_id": 4244}).execute().data[0]
        local_store.supabase.table("users").update({"study_reminder_time": "08:00"}).eq("id", user["id"]).execute()
        local_store.supabase.table("users").update({"study_reminder_time": "12:00"}).eq("id", user["id"]).execute()
        with local_store._session() as con:
            jobs = con.execute(
                "SELECT COUNT(*) AS n FROM sync_outbox WHERE table_name='users' AND row_id=?",
                (user["id"],),
            ).fetchone()
        self.assertEqual(jobs["n"], 1)

    def test_orphan_sessions_are_reattached_to_remaining_user(self):
        user = local_store.supabase.table("users").insert({"tg_id": 4245}).execute().data[0]
        ghost = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        with local_store._session() as con:
            con.execute(
                "INSERT INTO learning_sessions(user_id, platform, session_type, status, queue, state) VALUES(?,?,?,?,?,?)",
                (ghost, "tg", "word", "abandoned", "[]", "{}"),
            )
        result = local_store.repair_orphan_user_fks()
        self.assertEqual(result["moved"], 1)
        saved = local_store.supabase.table("learning_sessions").select("user_id").execute().data
        self.assertEqual(saved[0]["user_id"], user["id"])

    def test_orphan_progress_merges_into_existing_item(self):
        user = local_store.supabase.table("users").insert({"tg_id": 4246}).execute().data[0]
        local_store.supabase.table("user_item_progress").insert({
            "user_id": user["id"], "item_id": 7, "total_attempts": 2, "correct_answers": 1,
        }).execute()
        ghost = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        with local_store._session() as con:
            con.execute(
                "INSERT INTO user_item_progress(user_id, item_id, total_attempts, correct_answers, in_mistakes_pool) VALUES(?,?,?,?,?)",
                (ghost, 7, 3, 2, 1),
            )
        result = local_store.repair_orphan_user_fks()
        self.assertEqual(result["merged"], 1)
        rows = local_store.supabase.table("user_item_progress").select("*").eq("user_id", user["id"]).execute().data
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["total_attempts"], 5)
        self.assertEqual(rows[0]["correct_answers"], 3)
        self.assertTrue(rows[0]["in_mistakes_pool"])


if __name__ == "__main__":
    unittest.main()
