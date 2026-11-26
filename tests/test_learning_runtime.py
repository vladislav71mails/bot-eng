import unittest
from datetime import datetime, timezone

from learning_runtime import filter_exam_items, restore_session, serialize_session


class LearningRuntimeTests(unittest.TestCase):
    def test_serialize_queue_and_state(self):
        queue, state = serialize_session({
            "queue": [{"id": 7}, 8, {"id": "bad"}, -1],
            "mode": "exam",
            "total_answered": 3,
            "correct_count": 2,
            "exam_mistakes": 1,
            "seen_cards": {7, "8", "bad"},
            "awaiting_text_item_id": 7,
        })
        self.assertEqual(queue, [7, 8])
        self.assertEqual(state["mode"], "exam")
        self.assertEqual(state["total_answered"], 3)
        self.assertEqual(set(state["seen_item_ids"]), {7, 8})
        self.assertEqual(state["awaiting_text_item_id"], 7)

    def test_restore_preserves_order_and_only_published_content(self):
        record = {
            "id": 12,
            "status": "paused",
            "session_type": "mixed",
            "queue": [3, 1, 2, 99],
            "state": {"mode": "exam", "total_answered": 4, "seen_item_ids": [1], "awaiting_text_item_id": 3},
        }
        items = [
            {"id": 1, "title": "one", "status": "published"},
            {"id": 2, "title": "draft", "status": "draft"},
            {"id": 3, "title": "three", "status": "published"},
            {"id": 99, "title": "archived", "status": "archived"},
        ]
        restored = restore_session(record, items)
        self.assertEqual([item["id"] for item in restored["queue"]], [3, 1])
        self.assertEqual(restored["mode"], "exam")
        self.assertEqual(restored["total_answered"], 4)
        self.assertEqual(restored["seen_cards"], {1})
        self.assertEqual(restored["status"], "paused")
        self.assertEqual(restored["awaiting_text_item_id"], 3)

    def test_session_serialization_preserves_viewed_card_counter(self):
        from learning_runtime import serialize_session, restore_session
        queue, state = serialize_session({"mode":"word","queue":[{"id":3}],"cards_viewed":4})
        restored = restore_session({"status":"active","queue":queue,"state":state,"session_type":"word"}, [{"id":3,"status":"published"}])
        self.assertEqual(restored["cards_viewed"], 4)

    def test_session_serialization_preserves_batch_state(self):
        from learning_runtime import serialize_session, restore_session
        queue, state = serialize_session({
            "mode":"word","queue":[{"id":7}],"batch_ids":[7,8],
            "batch_complete":True,"item_type":"word","course_id":3,
            "exam_wrong_item_ids":[8],
        })
        self.assertEqual(queue,[7])
        restored=restore_session({
            "status":"active","queue":queue,"state":state,
            "session_type":"word","id":1,
        },[{"id":7,"status":"published"}])
        self.assertEqual(restored["batch_ids"],[7,8])
        self.assertTrue(restored["batch_complete"])
        self.assertEqual(restored["exam_wrong_item_ids"],[8])

    def test_spaced_review_intervals_follow_confirmation_schedule(self):
        from learning_runtime import review_interval_hours
        self.assertEqual([review_interval_hours(i) for i in range(1, 7)], [24, 72, 168, 336, 720, 1440])
        self.assertEqual(review_interval_hours(99), 1440)
        self.assertEqual(review_interval_hours(0), 24)

    def test_restore_rejects_completed_session(self):
        with self.assertRaises(ValueError):
            restore_session({"status": "completed", "queue": []}, [])

    def test_restore_rejects_invalid_queue_shape(self):
        with self.assertRaises(ValueError):
            restore_session({"status": "active", "queue": {}}, [])


    def test_exam_period_filters_published_items_by_local_day(self):
        now = datetime(2026, 11, 25, 18, 0, tzinfo=timezone.utc)
        items = [
            {"id": 1, "status": "published", "created_at": "2026-11-25T08:00:00Z"},
            {"id": 2, "status": "published", "created_at": "2026-11-24T23:59:59Z"},
            {"id": 3, "status": "draft", "created_at": "2026-11-25T09:00:00Z"},
            {"id": 4, "status": "published", "created_at": "invalid"},
        ]
        chosen = filter_exam_items(items, "today", now=now)
        self.assertEqual({item["id"] for item in chosen}, {1})

    def test_exam_week_and_two_week_windows(self):
        now = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)
        items = [
            {"id": 1, "status": "published", "created_at": "2026-11-24T00:00:00Z"},
            {"id": 2, "status": "published", "created_at": "2026-11-15T00:00:00Z"},
            {"id": 3, "status": "published", "created_at": "2026-11-01T00:00:00Z"},
        ]
        self.assertEqual({x["id"] for x in filter_exam_items(items, "week", now)}, {1})
        self.assertEqual({x["id"] for x in filter_exam_items(items, "two_weeks", now)}, {1, 2})

    def test_exam_all_includes_every_published_level(self):
        items = [
            {"id": 1, "status": "published", "level": "A1"},
            {"id": 2, "status": "published", "level": "C2"},
            {"id": 3, "status": "archived", "level": "B1"},
        ]
        self.assertEqual({x["id"] for x in filter_exam_items(items)}, {1, 2})

    def test_exam_rejects_unknown_period(self):
        with self.assertRaises(ValueError):
            filter_exam_items([], "month")


if __name__ == "__main__":
    unittest.main()
