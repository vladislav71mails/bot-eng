import inspect
import unittest
from unittest.mock import patch

import db
import main
from learning_runtime import restore_session, serialize_session


def _dialogue():
    return {
        "id": 5,
        "item_type": "dialogue",
        "title": "Cafe",
        "level": "A1",
        "status": "published",
        "content": {
            "lines": [{"speaker": "Ann", "text": "Tea or coffee?"}],
            "comprehension_questions": [
                {
                    "question": "What does Ann offer?",
                    "options": ["tea", "water"],
                    "correct_answer": "tea",
                    "explanation": "она предлагает чай",
                },
                {
                    "question": "How many drinks?",
                    "options": ["two", "one"],
                    "correct_answer": "two / 2",
                    "explanation": "два напитка",
                },
            ],
        },
    }


def _session(item, **extra):
    session = {
        "user_id": "u1",
        "mode": "dialogue",
        "queue": [item],
        "catalogue": [item],
        "total_answered": 0,
        "cards_viewed": 0,
        "correct_count": 0,
        "exam_mistakes": 0,
        "answer_options": [],
        "card_stage": 0,
        "question_index": 0,
        "current_expected_answer": "",
        "answer_options_item_id": None,
        "answer_options_question_index": None,
        "srs_recorded_item_id": None,
        "card_result": None,
        "session_id": 1,
        "batch_ids": [item["id"]],
        "exam_wrong_item_ids": [],
        "awaiting_text_item_id": item["id"],
    }
    session.update(extra)
    return session


class MultiQuestionTests(unittest.TestCase):
    def test_render_walks_dialogue_questions_in_order(self):
        item = _dialogue()
        text, buttons = main._new_catalogue_render(_session(item))
        callbacks = [callback for _label, callback in buttons]
        self.assertIn("What does Ann offer?", text)
        self.assertIn("Вопрос 1 из 2", text)
        self.assertNotIn("How many drinks?", text)
        self.assertIn("Tea or coffee?", text)
        self.assertTrue(any(callback.startswith("catalogue:answer:5:0:") for callback in callbacks))
        for callback in callbacks:
            self.assertLessEqual(len(callback.encode("utf-8")), 64)

        later, later_buttons = main._new_catalogue_render(_session(item, question_index=1))
        later_callbacks = [callback for _label, callback in later_buttons]
        self.assertIn("How many drinks?", later)
        self.assertIn("Вопрос 2 из 2", later)
        self.assertNotIn("What does Ann offer?", later)
        self.assertTrue(any(callback.startswith("catalogue:answer:5:1:") for callback in later_callbacks))

    def test_exam_shows_the_current_question_and_counts_every_step(self):
        item = _dialogue()
        text, _buttons = main._new_catalogue_render(_session(item, mode="exam"))
        self.assertIn("What does Ann offer?", text)
        self.assertIn("1/2", text)
        self.assertNotIn("How many drinks?", text)

    def test_grammar_and_listening_use_their_own_question_lists(self):
        grammar = {
            "id": 6,
            "item_type": "grammar",
            "title": "To be",
            "level": "A1",
            "body": "The verb be.",
            "content": {
                "rule": "Use am with I.",
                "practice": [{"question": "I ___ happy.", "options": ["am", "is"], "correct_answer": "am"}],
                "questions": [{"question": "SHOULD NOT SHOW", "correct_answer": "no"}],
            },
        }
        listening = {
            "id": 7,
            "item_type": "listening",
            "title": "Station",
            "level": "A1",
            "body": "Listen.",
            "content": {
                "transcript": "The train leaves at six.",
                "questions": [{"question": "When does it leave?", "options": ["six", "seven"], "correct_answer": "six"}],
                "comprehension_questions": [{"question": "IGNORE THIS", "correct_answer": "no"}],
            },
        }
        grammar_text, _grammar_buttons = main._new_catalogue_render(_session(grammar, mode="grammar"))
        listening_text, _listening_buttons = main._new_catalogue_render(_session(listening, mode="listening"))
        self.assertIn("I ___ happy.", grammar_text)
        self.assertNotIn("SHOULD NOT SHOW", grammar_text)
        self.assertIn("When does it leave?", listening_text)
        self.assertIn("The train leaves at six.", listening_text)
        self.assertNotIn("IGNORE THIS", listening_text)

    @patch("main.db.refresh_user_skill_level")
    @patch("main.db.record_learning_item_answer")
    def test_buttons_and_typed_answers_record_each_question_once(self, record, _refresh):
        item = _dialogue()
        button_session = _session(
            item,
            answer_options=["water", "tea"],
            answer_options_item_id=5,
            answer_options_question_index=0,
            current_expected_answer="tea",
        )
        wrong = main._catalogue_answer_action(button_session, "answer", ["catalogue", "answer", "5", "0", "0"])
        self.assertFalse(wrong["correct"])
        self.assertEqual(wrong["status"], "advance")
        self.assertIn("Правильный ответ: tea", wrong["feedback"])
        self.assertIn("она предлагает чай", wrong["feedback"])
        self.assertNotIn("два напитка", wrong["feedback"])
        self.assertEqual(button_session["question_index"], 1)
        self.assertEqual(button_session["queue"][0]["id"], 5)
        self.assertEqual(button_session["total_answered"], 1)
        with self.assertRaises(ValueError):
            main._catalogue_answer_action(button_session, "answer", ["catalogue", "answer", "5", "0", "0"])
        button_session["answer_options"] = ["one", "two"]
        button_session["answer_options_item_id"] = 5
        button_session["answer_options_question_index"] = 1
        button_session["current_expected_answer"] = "two / 2"
        right = main._catalogue_answer_action(button_session, "answer", ["catalogue", "answer", "5", "1", "1"])
        self.assertTrue(right["correct"])
        self.assertEqual(button_session["queue"], [])
        self.assertEqual(record.call_count, 2)

        record.reset_mock()
        typed = _session(item)
        first = main._accept_text_answer(typed, "tea")
        second = main._accept_text_answer(typed, "2")
        self.assertTrue(first["correct"])
        self.assertTrue(second["correct"])
        self.assertEqual(typed["queue"], [])
        self.assertEqual(record.call_count, 2)
        self.assertEqual([call.args[3] for call in record.call_args_list], [True, True])

    def test_saved_question_index_restores_the_same_prompt(self):
        item = _dialogue()
        session = _session(item, question_index=1, mode="dialogue")
        main._new_catalogue_render(session)
        queue, state = serialize_session(session)
        restored = restore_session(
            {"id": 3, "status": "paused", "queue": queue, "state": state, "session_type": "dialogue"},
            [item],
        )
        restored["catalogue"] = [item]
        text, _buttons = main._new_catalogue_render(restored)
        self.assertEqual(restored["question_index"], 1)
        self.assertIn("How many drinks?", text)
        self.assertNotIn("What does Ann offer?", text)

    @patch("main.db.create_exam_attempt")
    @patch("main.db.start_persistent_learning_session", return_value={"id": 9})
    @patch("main.db.get_recently_studied_item_ids", return_value=[2, 3])
    @patch("main.db.get_user_study_timezone", return_value="Europe/Moscow")
    @patch("main.db.get_all_published_learning_items")
    def test_bot_exam_uses_studied_items_and_counts_every_question(self, get_all, _tz, _recent, _start, create):
        dialogue = _dialogue()
        dialogue["id"] = 2
        dialogue["created_at"] = "2020-01-01T00:00:00Z"
        published_today = {
            "id": 1, "status": "published", "item_type": "word", "title": "new",
            "translation": "новый", "created_at": "2026-12-13T00:00:00Z", "level": "A1",
        }
        word = {
            "id": 3, "status": "published", "item_type": "word", "title": "old",
            "translation": "старый", "created_at": "2019-01-01T00:00:00Z", "level": "C2",
        }
        get_all.return_value = [published_today, dialogue, word]
        session = main._new_catalogue_session("u1", "tg", "exam", None, "today")
        self.assertEqual({item["id"] for item in session["queue"]}, {2, 3})
        self.assertEqual(session["question_index"], 0)
        self.assertEqual(create.call_args.args[3], 3)

    @patch("main.db.create_exam_attempt")
    @patch("main.db.start_persistent_learning_session", return_value={"id": 9})
    @patch("main.db.get_recently_studied_item_ids")
    @patch("main.db.get_user_study_timezone", return_value="Europe/Moscow")
    @patch("main.db.get_all_published_learning_items")
    def test_full_catalogue_exam_caps_at_twenty_without_a_study_window(self, get_all, _tz, recent, _start, create):
        get_all.return_value = [
            {"id": index, "status": "published", "item_type": "word", "title": f"w{index}", "translation": "слово", "level": "A1"}
            for index in range(1, 26)
        ]
        session = main._new_catalogue_session("u1", "tg", "exam", None, "all")
        self.assertEqual(len(session["queue"]), 20)
        self.assertEqual(create.call_args.args[3], 20)
        recent.assert_not_called()

    def test_exam_rules_are_shared_by_the_bot_and_the_database(self):
        session_source = inspect.getsource(main._new_catalogue_session)
        completion_source = inspect.getsource(db.complete_exam_attempt)
        studied_source = inspect.getsource(db.get_recently_studied_item_ids)
        self.assertIn("filter_exam_items(", session_source)
        self.assertNotIn("items[:20]", session_source)
        self.assertIn("exam_passed(", completion_source)
        self.assertNotIn("mistakes <= 2", completion_source)
        self.assertIn("exam_window_start(", studied_source)


if __name__ == "__main__":
    unittest.main()
