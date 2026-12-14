import unittest
from unittest.mock import patch

import main


def _word(item_id=5, translation="яблоко", **extra):
    item = {
        "id": item_id,
        "item_type": "word",
        "title": "apple",
        "translation": translation,
        "level": "A1",
        "example": "An apple",
        "example_translation": "Одно яблоко",
        "content": {
            "explanation": "фрукт",
            "pronunciation_ru": "эпл",
            "usage_note": "исчисляемое",
        },
    }
    item.update(extra)
    return item


def _session(item, **extra):
    session = {
        "user_id": "u1",
        "mode": "word",
        "queue": [item],
        "catalogue": [item, {"id": 6, "item_type": "word", "translation": "груша"}],
        "total_answered": 0,
        "cards_viewed": 0,
        "correct_count": 0,
        "exam_mistakes": 0,
        "answer_options": [],
        "card_stage": 0,
        "current_expected_answer": "",
        "answer_options_item_id": None,
        "srs_recorded_item_id": None,
        "card_result": None,
        "session_id": 1,
        "batch_ids": [item["id"]],
        "exam_wrong_item_ids": [],
    }
    session.update(extra)
    return session


class CatalogueStageTests(unittest.TestCase):
    def test_review_queues_are_in_telegram_and_vk_menus(self):
        user = {"study_reminder_enabled": False}
        _text, keyboard = main.tg_main_menu(user)
        callbacks = [button.callback_data for row in keyboard.inline_keyboard for button in row]
        labels = [button.text for row in keyboard.inline_keyboard for button in row]
        self.assertIn("learn:due", callbacks)
        self.assertIn("learn:mistakes", callbacks)
        self.assertIn("⏰ Повторить к сроку", labels)
        self.assertIn("❌ Только ошибки", labels)
        for callback in callbacks:
            self.assertLessEqual(len(callback.encode("utf-8")), 64)

        reply_labels = [button.text for row in main.tg_launch_keyboard().keyboard for button in row]
        self.assertIn("⏰ Повторить к сроку", reply_labels)
        self.assertIn("❌ Только ошибки", reply_labels)
        self.assertEqual(main.TG_LAUNCH_ACTIONS["⏰ Повторить к сроку"], "due")
        self.assertEqual(main.TG_LAUNCH_ACTIONS["❌ Только ошибки"], "mistakes")

        home = [button["callbackData"] for row in main.vk_launch_markup() for button in row]
        sections = [button["callbackData"] for row in main.vk_sections_markup() for button in row]
        self.assertIn("learn:due", home)
        self.assertIn("learn:mistakes", home)
        self.assertIn("learn:due", sections)
        self.assertIn("learn:mistakes", sections)
        self.assertIn("подошёл срок", main._queue_empty_message("due"))
        self.assertIn("ошибками пока пусто", main._queue_empty_message("mistakes"))

    def test_recall_stage_hides_answer_and_offers_choices_or_reveal(self):
        item = _word()
        text, buttons = main._new_catalogue_render(_session(item))
        labels = [label for label, _callback in buttons]
        callbacks = [callback for _label, callback in buttons]
        self.assertIn("apple", text)
        self.assertNotIn("Перевод:", text)
        self.assertNotIn("фрукт", text)
        self.assertNotIn("An apple", text)
        self.assertIn("Вспомни перевод.", text)
        self.assertTrue(any(callback.startswith("catalogue:answer:5:") for callback in callbacks))
        self.assertNotIn("catalogue:nextstage:5", callbacks)
        self.assertNotIn("catalogue:donecard:5", callbacks)
        self.assertIn("catalogue:audio-word:5", callbacks)
        self.assertIn("catalogue:audio-example:5", callbacks)
        for callback in callbacks:
            self.assertLessEqual(len(callback.encode("utf-8")), 64)
        self.assertNotIn("🔁 Ещё раз", labels)

    def test_recall_without_choices_uses_nextstage(self):
        item = _word(translation="")
        text, buttons = main._new_catalogue_render(_session(item, catalogue=[item]))
        callbacks = [callback for _label, callback in buttons]
        self.assertIn("catalogue:nextstage:5", callbacks)
        self.assertFalse(any(callback.startswith("catalogue:answer:") for callback in callbacks))
        self.assertNotIn("Перевод:", text)

    def test_review_stage_shows_answer_and_navigation(self):
        item = _word()
        session = _session(item, card_stage=1, card_result="incorrect", current_expected_answer="яблоко", answer_options_item_id=5, answer_options=["груша", "яблоко"])
        text, buttons = main._new_catalogue_render(session)
        callbacks = [callback for _label, callback in buttons]
        labels = [label for label, _callback in buttons]
        self.assertIn("Правильный ответ: яблоко", text)
        self.assertIn("Перевод: яблоко", text)
        self.assertIn("фрукт", text)
        self.assertIn("An apple", text)
        self.assertIn("исчисляемое", text)
        self.assertIn("🔁 Ещё раз", labels)
        self.assertIn("➡️ Дальше", labels)
        self.assertIn("catalogue:repeatcard:5", callbacks)
        self.assertIn("catalogue:donecard:5", callbacks)
        self.assertFalse(any(callback.startswith("catalogue:answer:") for callback in callbacks))
        self.assertEqual(session["answer_options"], ["груша", "яблоко"])

    def test_saved_options_keep_their_order(self):
        item = _word()
        session = _session(
            item,
            answer_options=["груша", "яблоко"],
            current_expected_answer="яблоко",
            answer_options_item_id=5,
        )
        _, first = main._new_catalogue_render(session)
        _, second = main._new_catalogue_render(session)
        self.assertEqual(first, second)
        self.assertIn(("груша", "catalogue:answer:5:0"), first)
        self.assertIn(("яблоко", "catalogue:answer:5:1"), first)

    def test_exam_word_is_not_a_two_step_card(self):
        item = _word()
        text, buttons = main._new_catalogue_render(_session(item, mode="exam", card_stage=1))
        callbacks = [callback for _label, callback in buttons]
        self.assertNotIn("Перевод:", text)
        self.assertNotIn("An apple", text)
        self.assertNotIn("фрукт", text)
        self.assertFalse(any(callback.startswith("catalogue:repeatcard:") for callback in callbacks))
        self.assertFalse(any(callback.startswith("catalogue:nextstage:") for callback in callbacks))
        self.assertTrue(any(callback.startswith("catalogue:answer:5:") for callback in callbacks))

    @patch("main.db.refresh_user_skill_level")
    @patch("main.db.record_learning_item_answer")
    def test_wrong_recall_shows_feedback_and_records_srs_once(self, record, _refresh):
        item = _word()
        session = _session(
            item,
            answer_options=["груша", "яблоко"],
            current_expected_answer="яблоко",
            answer_options_item_id=5,
        )
        result = main._catalogue_answer_action(session, "answer", ["catalogue", "answer", "5", "0"])
        self.assertEqual(result["status"], "recall")
        self.assertFalse(result["correct"])
        self.assertIn("Правильный ответ: яблоко", result["feedback"])
        self.assertIn("фрукт", result["feedback"])
        self.assertEqual(session["card_stage"], 1)
        self.assertEqual(session["card_result"], "incorrect")
        self.assertEqual(session["queue"][0]["id"], 5)
        self.assertEqual(session["total_answered"], 1)
        self.assertEqual(session["exam_mistakes"], 1)
        self.assertEqual(record.call_count, 1)
        again = main._catalogue_answer_action(session, "answer", ["catalogue", "answer", "5", "0"])
        self.assertEqual(again["status"], "recall")
        self.assertEqual(session["total_answered"], 1)
        self.assertEqual(record.call_count, 1)
        self.assertFalse(main._complete_recall_card(session))
        self.assertEqual(record.call_count, 1)
        self.assertEqual(session["queue"], [])
        self.assertTrue(session["batch_complete"])

    @patch("main.db.refresh_user_skill_level")
    @patch("main.db.record_learning_item_answer")
    def test_unanswered_donecard_records_once(self, record, _refresh):
        item = _word()
        session = _session(item, current_expected_answer="яблоко")
        self.assertTrue(main._complete_recall_card(session))
        self.assertEqual(record.call_count, 1)
        args, kwargs = record.call_args
        self.assertTrue(args[3])
        self.assertEqual(args[4], "revealed")
        self.assertEqual(kwargs["metadata"]["source"], "donecard")
        self.assertEqual(kwargs["metadata"]["graded"], False)

    @patch("main.db.refresh_user_skill_level")
    @patch("main.db.record_learning_item_answer")
    def test_unknown_action_does_not_record_correct_answer(self, record, _refresh):
        session = _session(_word(), answer_options=["груша", "яблоко"], current_expected_answer="яблоко")
        result = main._catalogue_answer_action(session, "mystery", ["catalogue", "mystery", "5"])
        self.assertEqual(result["status"], "unknown")
        record.assert_not_called()
        self.assertEqual(session["queue"][0]["id"], 5)

    @patch("main.db.refresh_user_skill_level")
    @patch("main.db.record_learning_item_answer")
    def test_done_still_marks_studied_explicitly(self, record, _refresh):
        item = {"id": 9, "item_type": "grammar", "title": "Be", "content": {}}
        session = _session(item, mode="grammar", current_expected_answer="")
        result = main._catalogue_answer_action(session, "done", ["catalogue", "done", "9"])
        self.assertEqual(result["status"], "advance")
        self.assertTrue(result["correct"])
        self.assertEqual(record.call_count, 1)
        self.assertTrue(record.call_args.args[3])
        self.assertEqual(record.call_args.args[4], "completed")
        self.assertEqual(session["queue"], [])

    @patch("main.db.refresh_user_skill_level")
    @patch("main.db.record_learning_item_answer")
    def test_exam_wrong_answer_keeps_advancing_with_feedback(self, record, _refresh):
        item = _word()
        session = _session(item, mode="exam", answer_options=["груша", "яблоко"], current_expected_answer="яблоко", answer_options_item_id=5)
        result = main._catalogue_answer_action(session, "answer", ["catalogue", "answer", "5", "0"])
        self.assertEqual(result["status"], "advance")
        self.assertFalse(result["correct"])
        self.assertIn("Правильный ответ: яблоко", result["feedback"])
        self.assertEqual(session["queue"], [])
        self.assertEqual(session["exam_wrong_item_ids"], [5])
        self.assertEqual(record.call_count, 1)

    def test_vk_start_and_menu_commands_ignore_bot_suffix(self):
        self.assertEqual(main._vk_command_name("/start"), "start")
        self.assertEqual(main._vk_command_name("/START"), "start")
        self.assertEqual(main._vk_command_name("/start@eng_bot"), "start")
        self.assertEqual(main._vk_command_name("start"), "start")
        self.assertEqual(main._vk_command_name("старт"), "старт")
        self.assertEqual(main._vk_command_name("/menu"), "menu")
        self.assertEqual(main._vk_command_name("/menu@eng_bot"), "menu")
        self.assertEqual(main._vk_command_name("меню"), "меню")
        self.assertEqual(main._vk_command_name("/link 4829"), "link")
        self.assertEqual(main._vk_command_name("/review@bot"), "review")

    @patch("main.db.start_persistent_learning_session", return_value={"id": 1})
    @patch("main.db.get_user_item_progress", return_value=[])
    @patch("main.db.get_user_skill_levels", return_value=[])
    @patch("main.db.get_all_published_learning_items")
    def test_session_loads_catalogue_once(self, get_all, *_rest):
        published = [
            {"id": 1, "status": "published", "item_type": "word", "title": "a", "translation": "а", "level": "A1"},
            {"id": 2, "status": "published", "item_type": "word", "title": "b", "translation": "б", "level": "A1"},
        ]
        get_all.return_value = published
        session = main._new_catalogue_session("u1", "tg", "word", "word")
        self.assertEqual(get_all.call_count, 1)
        self.assertIs(session["catalogue"], published)
        self.assertGreaterEqual(len(session["queue"]), 1)


if __name__ == "__main__":
    unittest.main()
