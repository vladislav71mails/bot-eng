import random
import unittest
from datetime import datetime, timedelta, timezone

from learning_runtime import (
    exam_passed,
    exam_window_start,
    filter_exam_items,
    restore_session,
    serialize_session,
)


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

    def test_session_serialization_preserves_card_answers(self):
        queue, state = serialize_session({
            "mode": "word",
            "queue": [{"id": 5}],
            "card_stage": 1,
            "answer_options": ["груша", "яблоко", "груша", "  "],
            "current_expected_answer": "яблоко",
            "answer_options_item_id": 5,
            "srs_recorded_item_id": 5,
            "card_result": "incorrect",
        })
        self.assertEqual(state["answer_options"], ["груша", "яблоко"])
        self.assertEqual(state["current_expected_answer"], "яблоко")
        self.assertEqual(state["card_stage"], 1)
        self.assertEqual(state["answer_options_item_id"], 5)
        self.assertEqual(state["srs_recorded_item_id"], 5)
        self.assertEqual(state["card_result"], "incorrect")
        restored = restore_session(
            {"id": 4, "status": "paused", "queue": queue, "state": state, "session_type": "word"},
            [{"id": 5, "status": "published", "title": "apple"}],
        )
        self.assertEqual(restored["answer_options"], ["груша", "яблоко"])
        self.assertEqual(restored["current_expected_answer"], "яблоко")
        self.assertEqual(restored["card_stage"], 1)
        self.assertEqual(restored["answer_options_item_id"], 5)
        self.assertEqual(restored["srs_recorded_item_id"], 5)
        self.assertEqual(restored["card_result"], "incorrect")

    def test_restore_old_session_without_answer_fields(self):
        restored = restore_session(
            {"status": "active", "queue": [3], "state": {"mode": "word"}, "session_type": "word"},
            [{"id": 3, "status": "published"}],
        )
        self.assertEqual(restored["answer_options"], [])
        self.assertEqual(restored["current_expected_answer"], "")
        self.assertEqual(restored["card_stage"], 0)
        self.assertEqual(restored["question_index"], 0)
        self.assertEqual(restored["answer_options_question_index"], 0)
        self.assertIsNone(restored["answer_options_item_id"])
        self.assertIsNone(restored["srs_recorded_item_id"])
        self.assertIsNone(restored["card_result"])

    def test_restore_binds_saved_options_to_current_card(self):
        restored = restore_session(
            {
                "status": "active",
                "queue": [8, 9],
                "state": {"answer_options": ["a", "b"], "current_expected_answer": "b", "card_stage": "1"},
                "session_type": "word",
            },
            [{"id": 8, "status": "published"}, {"id": 9, "status": "published"}],
        )
        self.assertEqual(restored["answer_options_item_id"], 8)
        self.assertEqual(restored["card_stage"], 1)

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


    def test_question_index_roundtrip(self):
        queue, state = serialize_session({
            "mode": "dialogue",
            "queue": [{"id": 4}],
            "question_index": 2,
            "answer_options": ["tea", "coffee"],
            "answer_options_question_index": 2,
            "answer_options_item_id": 4,
            "current_expected_answer": "coffee",
        })
        self.assertEqual(state["question_index"], 2)
        self.assertEqual(state["answer_options_question_index"], 2)
        restored = restore_session(
            {"id": 1, "status": "active", "queue": queue, "state": state, "session_type": "dialogue"},
            [{"id": 4, "status": "published", "title": "Cafe"}],
        )
        self.assertEqual(restored["question_index"], 2)
        self.assertEqual(restored["answer_options_question_index"], 2)
        self.assertEqual(restored["answer_options"], ["tea", "coffee"])

    def test_exam_window_matches_today_and_rolling_weeks(self):
        now = datetime(2026, 11, 25, 18, 30, tzinfo=timezone.utc)
        self.assertEqual(exam_window_start("today", now), datetime(2026, 11, 25, 0, 0, tzinfo=timezone.utc))
        self.assertEqual(exam_window_start("week", now), now - timedelta(days=7))
        self.assertEqual(exam_window_start("two_weeks", now), now - timedelta(days=14))
        self.assertIsNone(exam_window_start("all", now))

    def test_exam_period_keeps_items_studied_today_not_items_published_today(self):
        now = datetime(2026, 11, 25, 18, 0, tzinfo=timezone.utc)
        items = [
            {"id": 1, "status": "published", "created_at": "2020-01-01T00:00:00Z"},
            {"id": 2, "status": "published", "created_at": "2026-11-25T08:00:00Z"},
            {"id": 3, "status": "draft", "created_at": "2026-11-25T09:00:00Z"},
            {"id": 4, "status": "published", "created_at": "2026-11-25T10:00:00Z"},
        ]
        studied = [
            {"item_id": 1, "studied_at": "2026-11-25T08:00:00Z"},
            {"item_id": 2, "studied_at": "2026-11-24T23:59:59Z"},
            {"item_id": 3, "studied_at": "2026-11-25T09:00:00Z"},
            {"item_id": 4, "studied_at": "invalid"},
        ]
        chosen = filter_exam_items(items, "today", now=now, studied=studied, rng=random.Random(1))
        self.assertEqual([item["id"] for item in chosen], [1])

    def test_exam_week_and_two_week_windows_use_study_time(self):
        now = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)
        items = [
            {"id": 1, "status": "published", "created_at": "2020-01-01T00:00:00Z"},
            {"id": 2, "status": "published", "created_at": "2026-11-25T00:00:00Z"},
            {"id": 3, "status": "published", "created_at": "2026-11-25T00:00:00Z"},
        ]
        studied = [
            {"item_id": 1, "studied_at": "2026-11-24T00:00:00Z"},
            {"item_id": 2, "studied_at": "2026-11-15T00:00:00Z"},
            {"item_id": 3, "studied_at": "2026-11-01T00:00:00Z"},
        ]
        self.assertEqual({x["id"] for x in filter_exam_items(items, "week", now=now, studied=studied)}, {1})
        self.assertEqual({x["id"] for x in filter_exam_items(items, "two_weeks", now=now, studied=studied)}, {1, 2})

    def test_exam_all_includes_every_published_level_and_caps_the_queue(self):
        items = [
            {"id": 1, "status": "published", "level": "A1"},
            {"id": 2, "status": "published", "level": "C2"},
            {"id": 3, "status": "archived", "level": "B1"},
        ]
        self.assertEqual({x["id"] for x in filter_exam_items(items)}, {1, 2})
        many = [{"id": index, "status": "published", "level": "A1"} for index in range(1, 26)]
        self.assertEqual(len(filter_exam_items(many, rng=random.Random(2))), 20)

    def test_scoped_exam_accepts_ids_already_limited_to_the_window(self):
        items = [
            {"id": 8, "status": "published", "created_at": "2020-01-01T00:00:00Z"},
            {"id": 9, "status": "published", "created_at": "2026-11-25T00:00:00Z"},
        ]
        chosen = filter_exam_items(items, "today", studied=[8], rng=random.Random(1))
        self.assertEqual([item["id"] for item in chosen], [8])

    def test_exam_rejects_unknown_period(self):
        with self.assertRaises(ValueError):
            filter_exam_items([], "month")
        with self.assertRaises(ValueError):
            exam_window_start("month")

    def test_exam_pass_is_eighty_percent_for_short_and_long_queues(self):
        self.assertTrue(exam_passed(16, 4, 20))
        self.assertFalse(exam_passed(15, 5, 20))
        self.assertTrue(exam_passed(17, 3, 20))
        self.assertTrue(exam_passed(10, 2, 12))
        self.assertFalse(exam_passed(9, 3, 12))
        self.assertFalse(exam_passed(10, 0, 12))
        self.assertFalse(exam_passed(0, 0, 0))


if __name__ == "__main__":
    unittest.main()
