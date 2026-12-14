import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import local_store
import db


class ReminderTimezoneTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.original = local_store.DB_PATH
        local_store.DB_PATH = Path(self.temp.name) / "learning.db"
        local_store.init_db()

    def tearDown(self):
        local_store.DB_PATH = self.original
        self.temp.cleanup()

    def test_moscow_and_aliases_are_accepted(self):
        self.assertEqual(db.canonical_timezone("Europe/Moscow"), "Europe/Moscow")
        self.assertEqual(db.canonical_timezone("москва"), "Europe/Moscow")
        self.assertEqual(db.canonical_timezone("MSK"), "Europe/Moscow")
        self.assertEqual(db.canonical_timezone("europe/moscow"), "Europe/Moscow")

    def test_unknown_timezone_is_rejected(self):
        with self.assertRaises(ValueError):
            db.canonical_timezone("Not/AZone")

    def test_moscow_offset_is_utc_plus_3_all_year(self):
        zone = db.study_zone("Europe/Moscow")
        winter = datetime(2026, 1, 15, 12, 0, tzinfo=zone)
        summer = datetime(2026, 7, 15, 12, 0, tzinfo=zone)
        self.assertEqual(winter.utcoffset(), timedelta(hours=3))
        self.assertEqual(summer.utcoffset(), timedelta(hours=3))

    def test_set_reminder_saves_moscow(self):
        user = local_store.supabase.table("users").insert({"tg_id": 501}).execute().data[0]
        saved = db.set_study_reminder(user["id"], True, "19:00", "Europe/Moscow")
        self.assertTrue(saved["study_reminder_enabled"])
        self.assertEqual(saved["study_reminder_time"], "19:00")
        self.assertEqual(saved["study_reminder_timezone"], "Europe/Moscow")
        self.assertEqual(db.get_user_study_timezone(user["id"]), "Europe/Moscow")

    def test_legacy_berlin_default_is_rewritten_once(self):
        user = local_store.supabase.table("users").insert({
            "tg_id": 502,
            "study_reminder_enabled": False,
            "study_reminder_timezone": "Europe/Berlin",
        }).execute().data[0]
        with local_store._session() as con:
            con.execute("DELETE FROM schema_meta WHERE key='reminder_default_moscow'")
        local_store.init_db(force=True)
        saved = local_store.supabase.table("users").select("*").eq("id", user["id"]).execute().data[0]
        self.assertEqual(saved["study_reminder_timezone"], "Europe/Moscow")

        local_store.supabase.table("users").update({
            "study_reminder_timezone": "Europe/Berlin"
        }).eq("id", user["id"]).execute()
        local_store.init_db(force=True)
        kept = local_store.supabase.table("users").select("*").eq("id", user["id"]).execute().data[0]
        self.assertEqual(kept["study_reminder_timezone"], "Europe/Berlin")

    def test_status_text_shows_the_clock_only_while_enabled(self):
        enabled = db.describe_study_reminder({"study_reminder_enabled": True, "study_reminder_time": "08:00"})
        self.assertIn("08:00", enabled)
        self.assertIn("включены", enabled)
        disabled = db.describe_study_reminder({"study_reminder_enabled": False, "study_reminder_time": "08:00"})
        self.assertIn("выключены", disabled)
        self.assertNotIn("08:00", disabled)

    def test_status_text_names_the_saved_zone(self):
        text = db.describe_study_reminder({
            "study_reminder_enabled": True,
            "study_reminder_time": "08:00",
            "study_reminder_timezone": "Europe/Berlin",
        })
        self.assertIn("08:00", text)
        self.assertIn("Берлин", text)
        self.assertNotIn("Москва", text)

    def test_due_review_counts_split_overdue_before_local_midnight(self):
        zone = db.study_zone("Europe/Moscow")
        now = datetime(2026, 6, 15, 15, 0, tzinfo=zone)
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        progress = [
            {"next_review": (day_start - timedelta(hours=1)).isoformat()},
            {"next_review": (now - timedelta(minutes=5)).isoformat()},
            {"next_review": (now + timedelta(hours=1)).isoformat()},
            {"next_review": "2020-01-01T00:00:00Z"},
            {"next_review": "2020-01-01T00:00:00"},
            {"next_review": None},
            {"next_review": "not-a-date"},
            {"next_review": ""},
        ]
        self.assertEqual(db._due_review_counts(progress, now, day_start), (4, 3))

    def test_statistics_count_due_cards_and_keep_skill_totals(self):
        user = local_store.supabase.table("users").insert({
            "tg_id": 701,
            "study_reminder_timezone": "Europe/Moscow",
        }).execute().data[0]
        zone = db.study_zone("Europe/Moscow")
        now = datetime.now(zone)
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        due_today = (day_start + (now - day_start) / 2).isoformat() if now > day_start else now.isoformat()
        rows = [
            {"user_id": user["id"], "item_id": 1, "next_review": (day_start - timedelta(minutes=1)).isoformat()},
            {"user_id": user["id"], "item_id": 2, "next_review": due_today},
            {"user_id": user["id"], "item_id": 3, "next_review": (now + timedelta(days=1)).isoformat()},
            {"user_id": user["id"], "item_id": 4},
            {"user_id": user["id"], "item_id": 5, "next_review": "not-a-date"},
        ]
        for row in rows:
            local_store.supabase.table("user_item_progress").insert(row).execute()
        local_store.supabase.table("answer_events").insert({
            "user_id": user["id"], "item_id": 1, "skill": "vocabulary", "is_correct": True,
        }).execute()
        local_store.supabase.table("answer_events").insert({
            "user_id": user["id"], "item_id": 2, "skill": "vocabulary", "is_correct": False,
        }).execute()
        local_store.supabase.table("answer_events").insert({
            "user_id": user["id"], "item_id": 3, "skill": "phrases", "is_correct": True,
        }).execute()
        stats = db.get_learning_statistics(user["id"])
        self.assertEqual(stats["due_count"], 2)
        self.assertEqual(stats["overdue_count"], 1)
        self.assertEqual(stats["skills"]["vocabulary"], {"attempts": 2, "correct": 1})
        self.assertEqual(stats["skills"]["phrases"], {"attempts": 1, "correct": 1})

        import main
        text = main._format_learning_stats(
            stats,
            [{"skill": "vocabulary", "cefr_level": "A2", "confidence": 40}],
            html=False,
        )
        self.assertIn("К повторению сегодня: 2", text)
        self.assertIn("Слова: 1/2 · 50%", text)
        self.assertIn("Фразы: 1/1 · 100%", text)
        self.assertIn("Слова: A2", text)
        self.assertNotIn("vocabulary", text)
        self.assertNotIn("phrases", text)

    def test_stats_screen_uses_russian_names_for_both_messengers(self):
        import main
        stats = {
            "attempts": 4,
            "accuracy": 50.0,
            "due_count": 3,
            "mastered_items": 1,
            "mistakes_items": 2,
            "skills": {
                "phrases": {"attempts": 1, "correct": 0},
                "vocabulary": {"attempts": 3, "correct": 2},
                "other": {"attempts": 2, "correct": 2},
            },
            "exams": [{"passed": True, "period": "week", "correct_answers": 8, "total_questions": 10}],
        }
        levels = [{"skill": "listening", "cefr_level": "B1", "confidence": 70}]
        plain = main._format_learning_stats(stats, levels, html=False)
        html = main._format_learning_stats(stats, levels, html=True)
        for text in (plain, html):
            self.assertIn("К повторению сегодня: 3", text)
            self.assertIn("Слова: 2/3 · 66.7%", text)
            self.assertIn("Фразы: 0/1 · 0%", text)
            self.assertIn("Другое: 2/2 · 100%", text)
            self.assertNotIn("vocabulary", text)
            self.assertNotIn("phrases", text)
            self.assertNotIn("listening", text)
        self.assertIn("Аудирование: B1", plain)
        self.assertIn("PASS week: 8/10", plain)
        self.assertIn("✅ week: 8/10", html)
        self.assertIn("<b>По навыкам</b>", html)
        empty = main._format_learning_stats(
            {"attempts": 0, "accuracy": 0, "due_count": 0, "mastered_items": 0, "mistakes_items": 0, "skills": {}, "exams": []},
            [],
            html=False,
        )
        self.assertIn("Пока нет ответов по навыкам.", empty)
        self.assertIn("Пока нет данных.", empty)

    def test_set_study_timezone_keeps_the_reminder_switch(self):
        user = local_store.supabase.table("users").insert({
            "tg_id": 801,
            "study_reminder_enabled": False,
            "study_reminder_time": "08:00",
            "study_reminder_timezone": "Europe/Moscow",
        }).execute().data[0]
        local_store.supabase.table("user_settings").upsert({
            "user_id": user["id"],
            "timezone": "Europe/Moscow",
            "notifications_enabled": False,
            "notification_time": "08:00",
        }, on_conflict="user_id").execute()
        saved = db.set_study_timezone(user["id"], "берлин")
        self.assertEqual(saved["study_reminder_timezone"], "Europe/Berlin")
        self.assertFalse(saved["study_reminder_enabled"])
        self.assertEqual(saved["study_reminder_time"], "08:00")
        settings = local_store.supabase.table("user_settings").select("*").eq("user_id", user["id"]).execute().data[0]
        self.assertEqual(settings["timezone"], "Europe/Berlin")
        self.assertFalse(settings["notifications_enabled"])
        self.assertEqual(settings["notification_time"], "08:00")

    def test_vk_reminder_markup_has_times_zones_and_off(self):
        import main
        rows = main.vk_reminder_markup({
            "study_reminder_enabled": True,
            "study_reminder_time": "19:00",
            "study_reminder_timezone": "Europe/Berlin",
        })
        buttons = [button for row in rows for button in row]
        callbacks = [button["callbackData"] for button in buttons]
        for value in ("08:00", "12:00", "19:00", "22:00"):
            self.assertIn(f"learn:reminder:time:{value}", callbacks)
        for zone in ("Europe/Moscow", "Europe/Berlin", "UTC"):
            self.assertIn(f"learn:reminder:zone:{zone}", callbacks)
        self.assertIn("learn:reminder:off", callbacks)
        self.assertIn("learn:menu", callbacks)
        labels = {button["callbackData"]: button["text"] for button in buttons}
        self.assertTrue(labels["learn:reminder:time:19:00"].startswith("✅"))
        self.assertFalse(labels["learn:reminder:time:08:00"].startswith("✅"))
        self.assertTrue(labels["learn:reminder:zone:Europe/Berlin"].startswith("✅"))
        self.assertFalse(labels["learn:reminder:zone:Europe/Moscow"].startswith("✅"))
        for callback in callbacks:
            self.assertLessEqual(len(callback.encode("utf-8")), 64)

        disabled = main.vk_reminder_markup({
            "study_reminder_enabled": False,
            "study_reminder_time": "19:00",
            "study_reminder_timezone": "Europe/Moscow",
        })
        disabled_buttons = [button for row in disabled for button in row]
        disabled_callbacks = [button["callbackData"] for button in disabled_buttons]
        self.assertNotIn("learn:reminder:off", disabled_callbacks)
        disabled_labels = {button["callbackData"]: button["text"] for button in disabled_buttons}
        self.assertTrue(disabled_labels["learn:reminder:zone:Europe/Moscow"].startswith("✅"))
        self.assertFalse(disabled_labels["learn:reminder:time:19:00"].startswith("✅"))

    def test_vk_time_button_keeps_the_zone_and_does_not_start_a_session(self):
        import main
        local_store.supabase.table("users").insert({
            "vk_id": "vk-time",
            "study_reminder_enabled": False,
            "study_reminder_time": "19:00",
            "study_reminder_timezone": "Europe/Berlin",
        }).execute()
        bot = MagicMock()
        main.SESSIONS.pop("vk:vk-time", None)
        main.vk_button_cb(bot, "vk-time", "learn:reminder:time:08:00", "q1")
        saved = local_store.supabase.table("users").select("*").eq("vk_id", "vk-time").execute().data[0]
        self.assertTrue(saved["study_reminder_enabled"])
        self.assertEqual(saved["study_reminder_time"], "08:00")
        self.assertEqual(saved["study_reminder_timezone"], "Europe/Berlin")
        self.assertNotIn("vk:vk-time", main.SESSIONS)
        self.assertIn("08:00", bot.send_text.call_args.kwargs["text"])
        self.assertIn("Берлин", bot.send_text.call_args.kwargs["text"])
        bot.send_text.reset_mock()
        main.vk_button_cb(bot, "vk-time", "learn:reminder:time:08:00", "q2")
        bot.send_text.assert_not_called()

    def test_vk_zone_button_changes_only_the_zone(self):
        import main
        local_store.supabase.table("users").insert({
            "vk_id": "vk-zone",
            "study_reminder_enabled": False,
            "study_reminder_time": "12:00",
            "study_reminder_timezone": "Europe/Moscow",
        }).execute()
        bot = MagicMock()
        main.vk_button_cb(bot, "vk-zone", "learn:reminder:zone:UTC", "q1")
        saved = local_store.supabase.table("users").select("*").eq("vk_id", "vk-zone").execute().data[0]
        self.assertFalse(saved["study_reminder_enabled"])
        self.assertEqual(saved["study_reminder_time"], "12:00")
        self.assertEqual(saved["study_reminder_timezone"], "UTC")
        self.assertNotIn("vk:vk-zone", main.SESSIONS)
        markup = bot.send_text.call_args.kwargs["inline_keyboard_markup"]
        self.assertIn("✅ UTC", markup)
        self.assertNotIn("learn:reminder:off", markup)
        bot.send_text.reset_mock()
        main.vk_button_cb(bot, "vk-zone", "learn:reminder:zone:UTC", "q2")
        bot.send_text.assert_not_called()

    def test_catalogue_is_read_once_for_a_ready_batch(self):
        import main
        first = local_store.supabase.table("users").insert({
            "tg_id": 901,
            "study_reminder_enabled": True,
            "study_reminder_time": "00:00",
            "study_reminder_timezone": "Europe/Moscow",
        }).execute().data[0]
        second = local_store.supabase.table("users").insert({
            "tg_id": 902,
            "study_reminder_enabled": True,
            "study_reminder_time": "00:00",
            "study_reminder_timezone": "Europe/Moscow",
        }).execute().data[0]
        zone = db.study_zone("Europe/Moscow")
        yesterday = (datetime.now(zone) - timedelta(days=1)).isoformat()
        local_store.supabase.table("user_item_progress").insert({
            "user_id": first["id"], "item_id": 1, "next_review": yesterday,
        }).execute()
        send = AsyncMock()
        with patch.object(db, "get_all_published_learning_items", return_value=[{"id": 1}, {"id": 2}]) as catalogue, \
                patch.object(main.tg_bot, "send_message", send):
            asyncio.run(main._send_study_reminders())
        self.assertEqual(catalogue.call_count, 1)
        self.assertEqual(send.await_count, 2)
        by_chat = {call.args[0]: call.args[1] for call in send.await_args_list}
        self.assertIn("К повторению сегодня: 1", by_chat[901])
        self.assertIn("К повторению сегодня: 0", by_chat[902])
        self.assertIn("из 2", by_chat[901])
        self.assertEqual(second["tg_id"], 902)

    def test_catalogue_is_not_read_when_nobody_is_ready(self):
        import main
        today = datetime.now(db.study_zone("Europe/Moscow")).date().isoformat()
        local_store.supabase.table("users").insert({
            "tg_id": 903,
            "study_reminder_enabled": True,
            "study_reminder_time": "00:00",
            "study_reminder_timezone": "Europe/Moscow",
            "last_reminder_date": today,
        }).execute()
        local_store.supabase.table("users").insert({
            "tg_id": 904,
            "study_reminder_enabled": True,
            "study_reminder_time": "00:00",
            "study_reminder_timezone": "Europe/Moscow",
            "last_reminder_date": today,
        }).execute()
        send = AsyncMock()
        with patch.object(db, "get_all_published_learning_items", return_value=[{"id": 1}]) as catalogue, \
                patch.object(main.tg_bot, "send_message", send):
            asyncio.run(main._send_study_reminders())
        self.assertEqual(catalogue.call_count, 0)
        self.assertEqual(send.await_count, 0)

    def test_get_or_create_user_is_idempotent(self):
        first = db.get_or_create_user("tg", 9101)
        second = db.get_or_create_user("tg", 9101)
        self.assertEqual(first["id"], second["id"])
        vk_first = db.get_or_create_user("vk", "chat-9101")
        vk_second = db.get_or_create_user("vk", "chat-9101")
        self.assertEqual(vk_first["id"], vk_second["id"])


class TelegramStartupTests(unittest.IsolatedAsyncioTestCase):
    async def test_telegram_stays_alive_when_set_my_commands_fails(self):
        import os
        import main

        async def stop_after_start(*_args, **_kwargs):
            raise asyncio.CancelledError()

        with patch.dict(os.environ, {"TG_BOT_TOKEN": "test-token"}), \
                patch.object(main.tg_bot, "set_my_commands", new=AsyncMock(side_effect=ConnectionError("offline"))), \
                patch.object(main.dp, "start_polling", new=AsyncMock(side_effect=stop_after_start)) as polling:
            with self.assertRaises(asyncio.CancelledError):
                await main._run_telegram()
        polling.assert_awaited()

    async def test_telegram_retries_after_polling_network_error(self):
        import os
        import main

        with patch.dict(os.environ, {"TG_BOT_TOKEN": "test-token"}), \
                patch.object(main.tg_bot, "set_my_commands", new=AsyncMock()), \
                patch.object(main.dp, "start_polling", new=AsyncMock(side_effect=ConnectionError("Cannot connect to host api.telegram.org"))), \
                patch.object(main.asyncio, "sleep", new=AsyncMock(side_effect=asyncio.CancelledError)) as slept:
            with self.assertRaises(asyncio.CancelledError):
                await main._run_telegram()
        slept.assert_awaited()


if __name__ == "__main__":
    unittest.main()
