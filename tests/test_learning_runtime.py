import unittest

from learning_runtime import restore_session, serialize_session


class LearningRuntimeTests(unittest.TestCase):
    def test_serialize_queue_and_state(self):
        queue, state = serialize_session({
            "queue": [{"id": 7}, 8, {"id": "bad"}, -1],
            "mode": "exam",
            "total_answered": 3,
            "correct_count": 2,
            "exam_mistakes": 1,
            "seen_cards": {7, "8", "bad"},
        })
        self.assertEqual(queue, [7, 8])
        self.assertEqual(state["mode"], "exam")
        self.assertEqual(state["total_answered"], 3)
        self.assertEqual(set(state["seen_item_ids"]), {7, 8})

    def test_restore_preserves_order_and_only_published_content(self):
        record = {
            "id": 12,
            "status": "paused",
            "session_type": "mixed",
            "queue": [3, 1, 2, 99],
            "state": {"mode": "exam", "total_answered": 4, "seen_item_ids": [1]},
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

    def test_restore_rejects_completed_session(self):
        with self.assertRaises(ValueError):
            restore_session({"status": "completed", "queue": []}, [])

    def test_restore_rejects_invalid_queue_shape(self):
        with self.assertRaises(ValueError):
            restore_session({"status": "active", "queue": {}}, [])


if __name__ == "__main__":
    unittest.main()
