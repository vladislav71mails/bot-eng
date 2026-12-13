import inspect
import unittest
from unittest.mock import patch

import main
from lesson_engine import answer_is_correct


# Typed answers go through _accept_text_answer in both messengers.
# Answer buttons go through _catalogue_answer_action in both messengers.
# These cases used to diverge: VK buttons compared the whole string with casefold().
SHARED_CASES = [
    ("кошка", "кошка / кот", True),
    ("кот", "кошка / кот", True),
    ("собака", "кошка / кот", False),
    ("ещё", "еще", True),
    ("еще", "ещё", True),
    ("Ёлка", "елка", True),
    ("привет", "привет; здравствуй", True),
    ("здравствуй", "привет | здравствуй", True),
    ("kitty", "кошка / кот; kitty", True),
    ("привет; здравствуй", "привет", True),
    ("при", "привет", False),
]


def _item(translation, item_id=5, item_type="word", **extra):
    item = {
        "id": item_id,
        "item_type": item_type,
        "title": "prompt",
        "translation": translation,
        "level": "A1",
        "content": {"explanation": "пояснение"},
    }
    item.update(extra)
    return item


def _session(item, mode="word", options=None, **extra):
    session = {
        "user_id": "u1",
        "mode": mode,
        "queue": [item],
        "catalogue": [item],
        "total_answered": 0,
        "cards_viewed": 0,
        "correct_count": 0,
        "exam_mistakes": 0,
        "answer_options": list(options or []),
        "card_stage": 0,
        "current_expected_answer": str(item.get("translation") or ""),
        "answer_options_item_id": item["id"],
        "srs_recorded_item_id": None,
        "card_result": None,
        "session_id": 1,
        "batch_ids": [item["id"]],
        "exam_wrong_item_ids": [],
        "awaiting_text_item_id": item["id"],
    }
    session.update(extra)
    return session


class AnswerEquivalenceTests(unittest.TestCase):
    def test_messengers_share_one_grader(self):
        tg_text = inspect.getsource(main.tg_ai_chat_message)
        vk_text = inspect.getsource(main.vk_message_cb)
        tg_buttons = inspect.getsource(main.tg_new_catalogue_action)
        vk_buttons = inspect.getsource(main.vk_button_cb)
        helper = inspect.getsource(main._apply_learner_answer)
        typed = inspect.getsource(main._accept_text_answer)
        buttons = inspect.getsource(main._catalogue_answer_action)

        self.assertIn("lesson_engine_answer_is_correct(", helper)
        self.assertNotIn(".casefold()", helper)
        for source in (tg_text, vk_text):
            self.assertIn("_accept_text_answer(", source)
            self.assertNotIn("lesson_engine_answer_is_correct(", source)
            self.assertNotIn(".casefold()", source)
        for source in (tg_buttons, vk_buttons):
            self.assertIn("_catalogue_answer_action(", source)
            self.assertNotIn("variants=", source)
            self.assertNotIn("lesson_engine_answer_is_correct(", source)
            self.assertNotIn(".casefold()", source)
        self.assertIn("_apply_learner_answer(", typed)
        self.assertIn("_apply_learner_answer(", buttons)
        self.assertNotIn("lesson_engine_answer_is_correct(", typed)
        self.assertNotIn("lesson_engine_answer_is_correct(", buttons)

    def test_plain_casefold_rejects_variants_the_shared_grader_accepts(self):
        self.assertNotEqual("кот".casefold(), "кошка / кот".casefold())
        self.assertNotEqual("здравствуй".casefold(), "привет; здравствуй".casefold())
        self.assertNotEqual("здравствуй".casefold(), "привет | здравствуй".casefold())
        self.assertNotEqual("елка".casefold(), "ёлка".casefold())
        self.assertTrue(answer_is_correct("кот", "кошка / кот"))
        self.assertTrue(answer_is_correct("здравствуй", "привет; здравствуй"))
        self.assertTrue(answer_is_correct("здравствуй", "привет | здравствуй"))
        self.assertTrue(answer_is_correct("елка", "ёлка"))

    @patch("main.db.refresh_user_skill_level")
    @patch("main.db.record_learning_item_answer")
    def test_typed_and_button_answers_match_on_telegram_and_vk(self, record, _refresh):
        for submitted, expected, should_pass in SHARED_CASES:
            with self.subTest(submitted=submitted, expected=expected):
                record.reset_mock()
                self.assertEqual(answer_is_correct(submitted, expected), should_pass)
                item = _item(expected)
                typed = main._accept_text_answer(_session(item), submitted)
                study_button = main._catalogue_answer_action(
                    _session(item, options=[submitted, "неверно"]),
                    "answer",
                    ["catalogue", "answer", "5", "0"],
                )
                exam_button = main._catalogue_answer_action(
                    _session(item, mode="exam", options=[submitted, "неверно"]),
                    "answer",
                    ["catalogue", "answer", "5", "0"],
                )

                self.assertEqual(typed["correct"], should_pass)
                self.assertEqual(study_button["correct"], should_pass)
                self.assertEqual(exam_button["correct"], should_pass)
                self.assertEqual(typed["feedback"], study_button["feedback"])
                self.assertEqual(typed["feedback"], exam_button["feedback"])
                self.assertEqual(typed["notice"], study_button["notice"])
                self.assertEqual(typed["expected"], expected)
                self.assertEqual(study_button["status"], "recall")
                self.assertEqual(exam_button["status"], "advance")
                self.assertEqual(record.call_count, 3)
                for call in record.call_args_list:
                    self.assertEqual(call.args[3], should_pass)
                    self.assertEqual(call.args[4], submitted)
                    self.assertEqual(call.args[5], expected)
                if should_pass:
                    self.assertEqual(typed["feedback"], "")
                    self.assertEqual(typed["notice"], "✅ Ответ принят.")
                else:
                    self.assertIn("❌ Неверно.", typed["feedback"])
                    self.assertIn(f"Правильный ответ: {expected}", typed["feedback"])
                    self.assertIn("пояснение", typed["feedback"])

    @patch("main.db.refresh_user_skill_level")
    @patch("main.db.record_learning_item_answer")
    def test_phrase_button_and_text_accept_semicolon_variant(self, record, _refresh):
        item = _item("доброе утро; доброе", item_type="phrase", item_id=8)
        typed = main._accept_text_answer(_session(item, mode="phrase"), "доброе")
        button = main._catalogue_answer_action(
            _session(item, mode="phrase", options=["доброе", "неверно"]),
            "answer",
            ["catalogue", "answer", "8", "0"],
        )
        self.assertTrue(typed["correct"])
        self.assertTrue(button["correct"])
        self.assertEqual(typed["feedback"], button["feedback"])
        self.assertEqual(button["status"], "recall")
        self.assertEqual(record.call_count, 2)
        self.assertTrue(all(call.args[3] for call in record.call_args_list))

    @patch("main.db.refresh_user_skill_level")
    @patch("main.db.record_learning_item_answer")
    def test_button_then_text_records_the_answer_once(self, record, _refresh):
        item = _item("ёлка")
        session = _session(item, options=["елка", "неверно"])
        button = main._catalogue_answer_action(session, "answer", ["catalogue", "answer", "5", "0"])
        typed = main._accept_text_answer(session, "елка")
        self.assertTrue(button["correct"])
        self.assertTrue(typed["correct"])
        self.assertEqual(record.call_count, 1)
        self.assertEqual(session["total_answered"], 1)
        self.assertEqual(session["correct_count"], 1)
        self.assertEqual(session["queue"], [])

    @patch("main.db.refresh_user_skill_level")
    @patch("main.db.record_learning_item_answer")
    def test_grammar_button_uses_listed_answer_not_translation(self, record, _refresh):
        item = _item("быть", item_id=7, item_type="grammar", content={"correct_answer": "am", "explanation": "форма"})
        session = _session(
            item,
            mode="grammar",
            options=["is", "быть"],
            current_expected_answer="am / is",
        )
        button = main._catalogue_answer_action(session, "answer", ["catalogue", "answer", "7", "0"])
        typed = main._accept_text_answer(
            _session(item, mode="grammar", current_expected_answer="am / is"),
            "is",
        )
        rejected = main._accept_text_answer(
            _session(item, mode="grammar", current_expected_answer="am / is"),
            "быть",
        )
        self.assertTrue(button["correct"])
        self.assertTrue(typed["correct"])
        self.assertFalse(rejected["correct"])
        self.assertEqual(button["status"], "advance")
        self.assertEqual(button["feedback"], typed["feedback"])
        self.assertIn("Правильный ответ: am / is", rejected["feedback"])
        self.assertEqual(record.call_count, 3)


if __name__ == "__main__":
    unittest.main()
