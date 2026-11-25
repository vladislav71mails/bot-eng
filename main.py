import os
import json
import random
import asyncio
import threading
import time
from html import escape as html_escape
from datetime import datetime
from zoneinfo import ZoneInfo
from dotenv import load_dotenv

# Telegram (aiogram 3)
from aiogram import Bot as TgBot, Dispatcher, F
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    FSInputFile,
)
from aiogram.filters import Command

from vk_client import VkWorkspaceBot
import db
import ai_tutor
from tts_engine import tts

load_dotenv()

SESSIONS: dict[str, dict] = {}
AI_TUTOR_SESSIONS: dict[str, list[dict]] = {}


def format_word_card(w: dict) -> str:
    phrase = html_escape(str(w.get("phrase") or ""), quote=False)
    transcription = html_escape(str(w.get("transcription") or ""), quote=False)
    translation = html_escape(str(w.get("translation") or ""), quote=False)
    example = html_escape(str(w.get("example") or ""), quote=False)
    example_translation = html_escape(str(w.get("example_translation") or ""), quote=False)
    return (
        f"🇬🇧 <b>{phrase}</b>\n"
        f"🗣 Произношение: <i>[{transcription}]</i>\n"
        f"🇷🇺 Перевод: <b>{translation}</b>\n"
        f"🎬 Пример: <i>«{example}»</i>\n" +
        (f"🇷🇺 Перевод примера: <i>«{example_translation}»</i>\n" if example_translation else "")
    )


def format_word_card_plain(w: dict) -> str:
    return (
        f"🇬🇧 {w['phrase']}\n"
        f"🗣 Произношение: [{w['transcription']}]\n"
        f"🇷🇺 Перевод: {w['translation']}\n"
        f"🎬 Пример: «{w['example']}»\n" + (f"🇷🇺 Перевод примера: «{w.get('example_translation','')}»\n" if w.get('example_translation') else "")
    )


def build_question(session: dict) -> tuple[dict, list[dict], bool]:
    """Build a study card or a multiple-choice question with unique answer options."""
    queue = session["queue"]
    current_word = queue[0]
    all_words = session["all_words"]
    mode = session["mode"]
    session["answer_options"] = []

    if mode == "sprint" and current_word["id"] not in session["seen_cards"]:
        session["seen_cards"].add(current_word["id"])
        buttons = [
            {"text": "🔊 Послушать", "cb": f"audio:{current_word['id']}"},
            {"text": "Дальше ➡️", "cb": "next_card"},
        ]
        return current_word, buttons, True

    correct = current_word["translation"]
    unique_distractors = {}
    for word in all_words:
        if word["id"] == current_word["id"]:
            continue
        value = str(word.get("translation") or "").strip()
        key = value.casefold()
        if value and key != correct.strip().casefold():
            unique_distractors.setdefault(key, value)
    wrong_options = random.sample(
        list(unique_distractors.values()),
        min(3, len(unique_distractors)),
    )
    options = wrong_options + [correct]
    random.shuffle(options)
    session["answer_options"] = options

    buttons = []
    for idx, option in enumerate(options):
        label = option if len(option) <= 60 else option[:57] + "…"
        buttons.append({"text": label, "cb": f"ans:{current_word['id']}:{idx}"})

    buttons.append({"text": "🔊 Произношение", "cb": f"audio:{current_word['id']}"})
    return current_word, buttons, False


def start_training(session_key: str, user_id: str, mode: str) -> dict | None:
    limit = 20 if mode == "exam" else 5
    words = db.get_lesson_words(user_id, mode=mode, limit=limit)
    if not words:
        return None

    SESSIONS[session_key] = {
        "user_id": user_id,
        "mode": mode,
        "queue": words,
        "all_words": db.get_all_words(),
        "seen_cards": set(),
        "exam_mistakes": 0,
        "total_answered": 0,
        "last_msg_id": None,  # id последнего сообщения бота (для удаления)
        "last_audio_msg_id": None,  # id голосовой озвучки, чтобы удалять вместе с карточкой
        "vk_step_message_ids": [],  # все сообщения текущего учебного шага в VK
    }
    return SESSIONS[session_key]


# ==========================================
# 1. TELEGRAM HANDLERS (AIOGRAM 3)
# ==========================================
tg_bot = TgBot(token=os.getenv("TG_BOT_TOKEN"))
dp = Dispatcher()


def tg_main_menu(user: dict) -> tuple[str, InlineKeyboardMarkup]:
    st = db.get_user_stats(user["id"])
    linked = db.is_linked(user)
    link_block = (
        "✅ Аккаунты Telegram и VK уже привязаны — прогресс общий.\n\n"
        if linked
        else (
            "Привязать аккаунт из VK WorkSpace / VK Teams:\n"
            "1. В боте VK нажмите «🔗 Код привязки» или напишите «код»\n"
            "2. Здесь отправьте: <code>/link 1234</code> (вместо 1234 — ваш код)\n\n"
        )
    )
    text = (
        f"📚 <b>Тренажёр английского</b>\n\n"
        f"Выучено слов: <b>{st['learned']} / {st['total']}</b>\n"
        f"В пуле ошибок: <b>{st['mistakes']}</b>\n"
        f"Ожидают повторения: <b>{st['due']}</b> · новых: <b>{st['new']}</b>\n\n"
        f"{link_block}"
        f"Материалы добавляются через веб-панель.\n\n"
        f"Напоминания: /reminder 19:00 Europe/Berlin · отключить: /reminder off"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🎯 Урок (5 слов)", callback_data="mode:sprint")],
            [InlineKeyboardButton(text="⚠️ Мои ошибки", callback_data="mode:mistakes")],
            [InlineKeyboardButton(text="📝 Экзамен (20 слов, макс. 2 ошибки)", callback_data="mode:exam")],
            [InlineKeyboardButton(text="🔥 Топ сложных слов", callback_data="mode:hardest")],
            [InlineKeyboardButton(text="🔁 Повторить старые слова", callback_data="mode:review")],
        ]
    )
    return text, kb


async def _tg_delete_last(session: dict | None, chat_id: int):
    """Удаляет предыдущее сообщение бота, если оно есть."""
    if not session:
        return
    msg_id = session.get("last_msg_id")
    if not msg_id:
        return
    try:
        await tg_bot.delete_message(chat_id, msg_id)
    except Exception:
        pass
    session["last_msg_id"] = None
    audio_id = session.get("last_audio_msg_id")
    if audio_id:
        try:
            await tg_bot.delete_message(chat_id, audio_id)
        except Exception:
            pass
        session["last_audio_msg_id"] = None


@dp.message(Command("start", "menu"))
async def tg_start(message: Message):
    user = db.get_or_create_user("tg", message.from_user.id)
    text, kb = tg_main_menu(user)
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@dp.message(Command("review"))
async def tg_review_command(message: Message):
    user = db.get_or_create_user("tg", message.from_user.id)
    key = f"tg:{message.from_user.id}"
    session = start_training(key, user["id"], "review")
    if not session:
        await message.answer("Пока нет слов с историей изучения. Сначала пройдите несколько уроков.")
        return
    await tg_send_step(message.chat.id, message.from_user.id, key)


@dp.message(Command("reminder"))
async def tg_reminder_command(message: Message):
    user = db.get_or_create_user("tg", message.from_user.id)
    parts = (message.text or "").split()
    if len(parts) == 1:
        enabled = user.get("study_reminder_enabled", False)
        when = user.get("study_reminder_time", "19:00")
        zone = user.get("study_reminder_timezone", "Europe/Berlin")
        await message.answer(
            f"Ежедневные напоминания: {'включены' if enabled else 'выключены'}.\n"
            f"Время: {when} ({zone}).\n\n"
            "Настроить: /reminder 19:00 Europe/Berlin\n"
            "Отключить: /reminder off"
        )
        return
    if parts[1].lower() == "off":
        db.set_study_reminder(user["id"], False)
        await message.answer("🔕 Ежедневные напоминания отключены.")
        return
    if len(parts) not in (2, 3):
        await message.answer("Формат: /reminder 19:00 Europe/Berlin или /reminder off")
        return
    zone = parts[2] if len(parts) == 3 else user.get("study_reminder_timezone", "Europe/Berlin")
    try:
        db.set_study_reminder(user["id"], True, parts[1], zone)
    except Exception as exc:
        await message.answer(f"Не удалось сохранить настройки: {exc}")
        return
    await message.answer(f"🔔 Напоминания включены: ежедневно в {parts[1]} ({zone}).")


@dp.message(Command("link"))
async def tg_link_account(message: Message):
    parts = (message.text or "").strip().split()
    if len(parts) != 2:
        await message.answer(
            "Введите 4-значный код из VK:\n<code>/link 4829</code>\n\n"
            "Код можно получить в боте VK WorkSpace / VK Teams кнопкой «🔗 Код привязки» или командой «код».",
            parse_mode="HTML",
        )
        return

    ok, msg = db.link_tg_by_code(message.from_user.id, parts[1])
    if not ok:
        await message.answer(f"❌ {msg}")
        return

    user = db.get_or_create_user("tg", message.from_user.id)
    text, kb = tg_main_menu(user)
    await message.answer(f"✅ {msg}\n\n{text}", reply_markup=kb, parse_mode="HTML")


@dp.message(F.text.contains("|"))
async def tg_reject_chat_word(message: Message):
    await message.answer("Добавление слов через чат отключено. Все учебные материалы добавляются только через веб-панель.")


@dp.message(Command("talk"))
async def tg_talk_start(message: Message):
    if not ai_tutor.get_settings()["enabled"]:
        await message.answer("AI-собеседник отключён. Включи его в веб-панели.")
        return
    AI_TUTOR_SESSIONS[f"tg:{message.from_user.id}"] = []
    await message.answer("🗣 Разговорная практика включена. Пиши по-английски; для выхода отправь /stop_talk.")


@dp.message(Command("stop_talk"))
async def tg_talk_stop(message: Message):
    AI_TUTOR_SESSIONS.pop(f"tg:{message.from_user.id}", None)
    await message.answer("Разговорная практика завершена. Напиши /menu, чтобы открыть меню.")


@dp.message(F.text)
async def tg_ai_chat_message(message: Message):
    history = AI_TUTOR_SESSIONS.get(f"tg:{message.from_user.id}")
    if history is None:
        return
    history.append({"role": "user", "content": (message.text or "")[:4000]})
    try:
        answer = await ai_tutor.chat(history)
        history.append({"role": "assistant", "content": answer})
        del history[:-12]
        await message.answer(answer)
    except Exception as exc:
        if history and history[-1].get("role") == "user":
            history.pop()
        await message.answer(f"Не удалось получить ответ AI: {exc}")


async def tg_send_step(chat_id: int, tg_user_id: int, session_key: str):
    session = SESSIONS.get(session_key)

    # Удаляем предыдущее сообщение бота (вопрос / карточку / результат)
    await _tg_delete_last(session, chat_id)

    if not session or not session["queue"]:
        user = db.get_or_create_user("tg", tg_user_id)
        text, kb = tg_main_menu(user)
        prefix = "🎉 <b>Тренировка завершена!</b>\n\n"
        if session and session["mode"] == "exam":
            passed = session["exam_mistakes"] <= 2
            verdict = "✅ Экзамен сдан!" if passed else "❌ Экзамен не сдан."
            prefix = f"{verdict} Ошибок: {session['exam_mistakes']} (допустимо до 2)\n\n"
        SESSIONS.pop(session_key, None)
        await tg_bot.send_message(chat_id, prefix + text, reply_markup=kb, parse_mode="HTML")
        return

    word, buttons, is_card = build_question(session)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=b["text"], callback_data=b["cb"])] for b in buttons]
    )

    if is_card:
        text = f"🆕 <b>Запомни фразу:</b>\n\n{format_word_card(word)}"
        msg = await tg_bot.send_message(chat_id, text, reply_markup=kb, parse_mode="HTML")
    else:
        q_num = session["total_answered"] + 1
        q_left = len(session["queue"])
        text = (
            f"❓ Вопрос #{q_num} (осталось: {q_left})\n\n"
            f"Как переводится:\n🇬🇧 <b>{html_escape(word['phrase'], quote=False)}</b> <i>[{html_escape(word['transcription'], quote=False)}]</i>?"
        )
        msg = await tg_bot.send_message(chat_id, text, reply_markup=kb, parse_mode="HTML")

    session["last_msg_id"] = msg.message_id


@dp.callback_query(F.data.startswith("mode:"))
async def tg_mode_select(cb: CallbackQuery):
    mode = cb.data.split(":")[1]
    user = db.get_or_create_user("tg", cb.from_user.id)
    s_key = f"tg:{cb.from_user.id}"
    session = start_training(s_key, user["id"], mode)
    if not session:
        await cb.answer("В этом разделе пока нет слов!", show_alert=True)
        return
    await cb.answer()
    # Удаляем сообщение с меню (чтобы не копилось)
    try:
        await cb.message.delete()
    except Exception:
        pass
    await tg_send_step(cb.message.chat.id, cb.from_user.id, s_key)


@dp.callback_query(F.data == "next_card")
async def tg_next_card(cb: CallbackQuery):
    await cb.answer()
    await tg_send_step(cb.message.chat.id, cb.from_user.id, f"tg:{cb.from_user.id}")


@dp.callback_query(F.data.startswith("audio:"))
async def tg_play_audio(cb: CallbackQuery):
    word_id = int(cb.data.split(":")[1])
    words = {w["id"]: w for w in db.get_all_words()}
    if word_id in words:
        audio_path = tts.get_audio_path(words[word_id]["phrase"], word_id)
        session = SESSIONS.get(f"tg:{cb.from_user.id}")
        if session and session.get("last_audio_msg_id"):
            try:
                await tg_bot.delete_message(cb.message.chat.id, session["last_audio_msg_id"])
            except Exception:
                pass
            session["last_audio_msg_id"] = None
        sent_voice = await tg_bot.send_voice(cb.message.chat.id, FSInputFile(audio_path))
        if session:
            session["last_audio_msg_id"] = sent_voice.message_id
    await cb.answer("🔊")


@dp.callback_query(F.data.startswith("ans:"))
async def tg_answer(cb: CallbackQuery):
    parts = cb.data.split(":")
    if len(parts) != 3:
        await cb.answer("Некорректный ответ. Откройте /menu")
        return
    _, word_id_str, option_index_str = parts
    s_key = f"tg:{cb.from_user.id}"
    session = SESSIONS.get(s_key)
    if not session or not session["queue"]:
        await cb.answer("Сессия устарела. Нажмите /menu")
        return
    current_word = session["queue"][0]
    try:
        word_id = int(word_id_str)
        option_index = int(option_index_str)
    except ValueError:
        await cb.answer("Некорректный ответ")
        return
    options = session.get("answer_options") or []
    if word_id != current_word["id"] or not (0 <= option_index < len(options)):
        await cb.answer("Этот вопрос уже устарел. Дождитесь следующего.")
        return
    is_right = options[option_index] == current_word["translation"]
    session["answer_options"] = []
    session["queue"].pop(0)
    session["total_answered"] += 1
    db.record_answer(session["user_id"], word_id, is_right)

    if is_right:
        await cb.answer("✅ Верно!")
        try:
            await cb.message.edit_text(
                f"✅ <b>Верно!</b>\n🇬🇧 {html_escape(current_word['phrase'], quote=False)} — {html_escape(current_word['translation'], quote=False)}",
                parse_mode="HTML",
            )
        except Exception:
            pass
    else:
        await cb.answer("❌ Ошибка!", show_alert=True)
        try:
            await cb.message.edit_text(
                f"❌ <b>Ошибка!</b> Добавлено в работу над ошибками.\n"
                f"🇬🇧 {html_escape(current_word['phrase'], quote=False)} — {html_escape(current_word['translation'], quote=False)}\n"
                f"🎬 {html_escape(current_word['example'], quote=False)}",
                parse_mode="HTML",
            )
        except Exception:
            pass
        if session["mode"] == "exam":
            session["exam_mistakes"] += 1
        else:
            session["queue"].append(current_word)

    await asyncio.sleep(1.2)
    await tg_send_step(cb.message.chat.id, cb.from_user.id, s_key)


# ==========================================
# 2. VK WORKSPACE / VK TEAMS HANDLERS
# ==========================================
vk_api_url = os.getenv("VK_API_URL", "https://myteam.mail.ru/bot/v1").rstrip("/")
vk_token = os.getenv("VK_BOT_TOKEN", "")

print(f"[VK] API URL: {vk_api_url}")
print(f"[VK] Token present: {bool(vk_token)}")

vk_bot = VkWorkspaceBot(
    token=vk_token,
    api_url_base=vk_api_url,
)


def vk_send_menu(chat_id: str, user: dict, prefix: str = ""):
    st = db.get_user_stats(user["id"])
    linked = db.is_linked(user)
    link_line = (
        "✅ Telegram и VK уже привязаны — прогресс общий.\n"
        if linked
        else "Привязка к Telegram: кнопка «🔗 Код привязки» или напишите «код».\n"
    )
    text = (
        f"{prefix}"
        f"📚 Тренажёр английского\n\n"
        f"Выучено слов: {st['learned']} / {st['total']}\n"
        f"В пуле ошибок: {st['mistakes']}\n"
        f"Ожидают повторения: {st['due']} · новых: {st['new']}\n\n"
        f"{link_line}"
        f"Добавить слово:\nслово | произношение | перевод | пример\n\n"
        f"Напоминания: напоминание 19:00 Europe/Berlin · отключить: напоминание выкл"
    )
    markup = [
        [{"text": "🎯 Урок (5 слов)", "callbackData": "mode:sprint", "style": "primary"}],
        [{"text": "⚠️ Мои ошибки", "callbackData": "mode:mistakes", "style": "attention"}],
        [{"text": "📝 Экзамен (20 слов)", "callbackData": "mode:exam", "style": "base"}],
        [{"text": "🔥 Топ сложных слов", "callbackData": "mode:hardest", "style": "base"}],
        [{"text": "🔁 Повторить старые слова", "callbackData": "mode:review", "style": "base"}],
        [{"text": "🔗 Код привязки к TG", "callbackData": "link:gen", "style": "base"}],
    ]
    try:
        vk_bot.send_text(
            chat_id=chat_id,
            text=text,
            inline_keyboard_markup=json.dumps(markup, ensure_ascii=False),
        )
    except Exception as e:
        print(f"[VK] send_menu error: {e}")


def _vk_message_id(response):
    """Extract VK Teams message ID from common response shapes."""
    if not isinstance(response, dict):
        return None
    for key in ("msgId", "messageId", "message_id", "id"):
        value = response.get(key)
        if value:
            return str(value)
    for key in ("message", "result", "data"):
        nested = response.get(key)
        if isinstance(nested, dict):
            found = _vk_message_id(nested)
            if found:
                return found
    return None


def _vk_track_message(session: dict, response):
    msg_id = _vk_message_id(response)
    if msg_id:
        session.setdefault("vk_step_message_ids", []).append(msg_id)
    else:
        print(f"[VK] Could not extract sent message ID: {response}")


def _vk_delete_step_messages(bot: VkWorkspaceBot, chat_id: str, session: dict):
    ids = session.get("vk_step_message_ids") or []
    for msg_id in ids:
        try:
            result = bot.delete_message(chat_id, msg_id)
            print(f"[VK] deleted message {msg_id}: {result}")
        except Exception as e:
            print(f"[VK] delete message {msg_id} failed: {e}")
    session["vk_step_message_ids"] = []


def vk_send_step(chat_id: str, session_key: str):
    session = SESSIONS.get(session_key)
    if session:
        _vk_delete_step_messages(vk_bot, chat_id, session)
    if not session or not session["queue"]:
        user = db.get_or_create_user("vk", chat_id)
        prefix = "🎉 Тренировка завершена!\n\n"
        if session and session["mode"] == "exam":
            passed = session["exam_mistakes"] <= 2
            verdict = "✅ Экзамен сдан!" if passed else "❌ Экзамен не сдан."
            prefix = f"{verdict} Ошибок: {session['exam_mistakes']} (допустимо до 2)\n\n"
        SESSIONS.pop(session_key, None)
        vk_send_menu(chat_id, user, prefix=prefix)
        return

    word, buttons, is_card = build_question(session)
    markup = [[{"text": b["text"], "callbackData": b["cb"], "style": "base"}] for b in buttons]

    try:
        if is_card:
            text = f"🆕 Запомни фразу:\n\n{format_word_card_plain(word)}"
            response = vk_bot.send_text(
                chat_id=chat_id,
                text=text,
                inline_keyboard_markup=json.dumps(markup, ensure_ascii=False),
            )
            _vk_track_message(session, response)
        else:
            q_num = session["total_answered"] + 1
            q_left = len(session["queue"])
            text = (
                f"❓ Вопрос #{q_num} (осталось: {q_left})\n\n"
                f"Как переводится:\n🇬🇧 {word['phrase']} [{word['transcription']}]?"
            )
            response = vk_bot.send_text(
                chat_id=chat_id,
                text=text,
                inline_keyboard_markup=json.dumps(markup, ensure_ascii=False),
            )
            _vk_track_message(session, response)
    except Exception as e:
        print(f"[VK] send_step error: {e}")


def vk_message_cb(bot: VkWorkspaceBot, chat_id: str, text: str):
    print(f"[VK] message from {chat_id}: {text[:80]!r}")
    clean_text = (text or "").strip()
    user = db.get_or_create_user("vk", chat_id)

    if clean_text.lower() in ("/link", "код", "привязка", "/start", "старт", "меню", "/menu", "start"):
        if clean_text.lower() in ("/link", "код", "привязка"):
            code = db.generate_vk_link_code(chat_id)
            bot.send_text(
                chat_id=chat_id,
                text=(
                    f"🔗 Ваш 4-значный код привязки: {code}\n"
                    f"Действует 10 минут.\n\n"
                    f"Отправьте в Telegram-боте команду:\n/link {code}"
                ),
            )
            return
        vk_send_menu(chat_id, user)
        return

    if clean_text.lower().startswith("напоминание"):
        parts = clean_text.split()
        try:
            if len(parts) > 1 and parts[1].lower() in ("выкл", "off", "стоп"):
                db.set_study_reminder(user["id"], False)
                bot.send_text(chat_id=chat_id, text="🔕 Ежедневные напоминания отключены.")
            else:
                reminder_time = parts[1] if len(parts) > 1 else "19:00"
                zone = parts[2] if len(parts) > 2 else user.get("study_reminder_timezone", "Europe/Berlin")
                db.set_study_reminder(user["id"], True, reminder_time, zone)
                bot.send_text(chat_id=chat_id, text=f"🔔 Напоминания включены: ежедневно в {reminder_time} ({zone}). Для отключения напишите «напоминание выкл».")
        except Exception as exc:
            bot.send_text(chat_id=chat_id, text=f"Не удалось сохранить настройки: {exc}")
        return

    ai_key = f"vk:{chat_id}"
    if clean_text.lower() in ("диалог", "разговор", "начать диалог"):
        if not ai_tutor.get_settings()["enabled"]:
            bot.send_text(chat_id=chat_id, text="AI-собеседник отключён в веб-панели.")
        else:
            AI_TUTOR_SESSIONS[ai_key] = []
            bot.send_text(chat_id=chat_id, text="Разговорная практика включена. Пишите по-английски; выход: «стоп диалог».")
        return
    if clean_text.lower() in ("стоп диалог", "закончить диалог"):
        AI_TUTOR_SESSIONS.pop(ai_key, None)
        bot.send_text(chat_id=chat_id, text="Разговорная практика завершена.")
        return
    history = AI_TUTOR_SESSIONS.get(ai_key)
    if history is not None:
        history.append({"role": "user", "content": clean_text[:4000]})
        try:
            answer = ai_tutor.chat_sync(history)
            history.append({"role": "assistant", "content": answer})
            del history[:-12]
            bot.send_text(chat_id=chat_id, text=answer)
        except Exception as exc:
            if history and history[-1].get("role") == "user":
                history.pop()
            bot.send_text(chat_id=chat_id, text=f"Не удалось получить ответ AI: {exc}")
        return
    if "|" in clean_text:
        parts = [p.strip() for p in clean_text.split("|")]
        if len(parts) in (4, 5):
            try:
                db.add_new_word(*parts)
                bot.send_text(chat_id=chat_id, text=f"✅ Добавлено: {parts[0]} — {parts[2]}")
            except Exception as e:
                bot.send_text(chat_id=chat_id, text=f"Ошибка: {e}")
        else:
            bot.send_text(
                chat_id=chat_id,
                text="Формат: слово | произношение | перевод | пример | перевод примера (необязательно)",
            )
        return

    vk_send_menu(chat_id, user)


def vk_button_cb(bot: VkWorkspaceBot, chat_id: str, cb_data: str, query_id: str):
    print(f"[VK] button from {chat_id}: {cb_data}")
    s_key = f"vk:{chat_id}"
    user = db.get_or_create_user("vk", chat_id)

    if cb_data == "link:gen":
        code = db.generate_vk_link_code(chat_id)
        bot.answer_callback_query(query_id=query_id, text=f"Код: {code}")
        bot.send_text(
            chat_id=chat_id,
            text=(
                f"🔗 Код привязки к Telegram: {code}\n"
                f"Действует 10 минут.\n\n"
                f"В Telegram напишите:\n/link {code}"
            ),
        )
        return

    if cb_data.startswith("mode:"):
        mode = cb_data.split(":")[1]
        session = start_training(s_key, user["id"], mode)
        if not session:
            bot.answer_callback_query(
                query_id=query_id,
                text="В этом разделе пока нет слов!",
                show_alert=True,
            )
            return
        bot.answer_callback_query(query_id=query_id, text="Поехали!")
        vk_send_step(chat_id, s_key)

    elif cb_data == "next_card":
        bot.answer_callback_query(query_id=query_id, text="")
        vk_send_step(chat_id, s_key)

    elif cb_data.startswith("audio:"):
        word_id = int(cb_data.split(":")[1])
        words = {w["id"]: w for w in db.get_all_words()}
        session = SESSIONS.get(s_key)
        if word_id in words:
            try:
                audio_path = tts.get_audio_path(words[word_id]["phrase"], word_id)
            except Exception as e:
                print(f"[VK] TTS generation failed for word {word_id}: {type(e).__name__}: {e}")
                bot.send_text(chat_id=chat_id, text="Не удалось создать аудиофайл. Попробуйте ещё раз позже.")
            else:
                try:
                    response = bot.send_voice(chat_id=chat_id, file_path=audio_path)
                except Exception as e:
                    print(f"[VK] sendVoice failed for word {word_id}: {type(e).__name__}: {e}")
                    bot.send_text(chat_id=chat_id, text="Не удалось отправить озвучку. Попробуйте ещё раз.")
                else:
                    # Не считать успешную отправку ошибкой из-за необязательного учёта ID.
                    try:
                        if session is not None:
                            _vk_track_message(session, response)
                    except Exception as e:
                        print(f"[VK] voice sent, but message tracking failed: {type(e).__name__}: {e}")
        bot.answer_callback_query(query_id=query_id, text="🔊")

    elif cb_data.startswith("ans:"):
        parts = cb_data.split(":")
        if len(parts) != 3:
            bot.answer_callback_query(query_id=query_id, text="Ошибка данных")
            return
        try:
            word_id, option_index = int(parts[1]), int(parts[2])
        except ValueError:
            bot.answer_callback_query(query_id=query_id, text="Ошибка данных")
            return
        session = SESSIONS.get(s_key)
        if not session or not session["queue"]:
            bot.answer_callback_query(query_id=query_id, text="Напишите /start для меню")
            return
        current_word = session["queue"][0]
        options = session.get("answer_options") or []
        if word_id != current_word["id"] or not (0 <= option_index < len(options)):
            bot.answer_callback_query(query_id=query_id, text="Этот вопрос уже устарел")
            return
        is_right = options[option_index] == current_word["translation"]
        session["answer_options"] = []
        session["queue"].pop(0)
        session["total_answered"] += 1
        db.record_answer(session["user_id"], word_id, is_right)

        if is_right:
            bot.answer_callback_query(query_id=query_id, text="✅ Верно!")
            response = bot.send_text(
                chat_id=chat_id,
                text=f"✅ Верно!\n🇬🇧 {current_word['phrase']} — {current_word['translation']}",
            )
            _vk_track_message(session, response)
        else:
            bot.answer_callback_query(query_id=query_id, text="❌ Ошибка!", show_alert=True)
            response = bot.send_text(
                chat_id=chat_id,
                text=(
                    f"❌ Ошибка! Добавлено в работу над ошибками.\n"
                    f"🇬🇧 {current_word['phrase']} — {current_word['translation']}\n"
                    f"🎬 {current_word['example']}"
                ),
            )
            _vk_track_message(session, response)
            if session["mode"] == "exam":
                session["exam_mistakes"] += 1
            else:
                session["queue"].append(current_word)


        time.sleep(0.5)
        vk_send_step(chat_id, s_key)


def run_vk_bot():
    if not vk_token:
        print("[VK] VK_BOT_TOKEN не задан — VK-бот не запущен")
        return
    vk_bot.message_handler = vk_message_cb
    vk_bot.button_handler = vk_button_cb
    print("[VK] Polling started…")
    try:
        # Быстрая проверка, что API отвечает
        self_info = vk_bot._get("self/get")
        print(f"[VK] self/get OK: {self_info}")
    except Exception as e:
        print(f"[VK] self/get FAILED: {e}")
        print("[VK] Проверьте VK_API_URL и VK_BOT_TOKEN в .env")
        print("     Правильный URL можно узнать у Metabot командой /start")
    vk_bot.start_polling()


async def study_reminder_loop():
    """Send opted-in daily reminders in each user's configured timezone."""
    while True:
        try:
            for user in db.get_reminder_users():
                try:
                    zone = ZoneInfo(user.get("study_reminder_timezone") or "Europe/Berlin")
                    local_now = datetime.now(zone)
                    if local_now.strftime("%H:%M") < (user.get("study_reminder_time") or "19:00"):
                        continue
                    local_date = local_now.date().isoformat()
                    if str(user.get("last_reminder_date") or "")[:10] == local_date:
                        continue
                    stats = db.get_user_stats(user["id"])
                    due_text = (
                        f"📚 Пора повторить английский!\n"
                        f"Выучено: {stats['learned']} из {stats['total']} · в пуле ошибок: {stats['mistakes']}\n"
                        f"Начните с кнопки «Повторить старые слова» или команды /review."
                    )
                    delivered = False
                    if user.get("tg_id"):
                        try:
                            await tg_bot.send_message(int(user["tg_id"]), due_text)
                            delivered = True
                        except Exception as exc:
                            print(f"[Reminder] Telegram delivery failed for user {user['id']}: {exc}")
                    if not delivered and user.get("vk_id"):
                        try:
                            vk_bot.send_text(chat_id=str(user["vk_id"]), text=due_text)
                            delivered = True
                        except Exception as exc:
                            print(f"[Reminder] VK delivery failed for user {user['id']}: {exc}")
                    if delivered:
                        db.mark_reminder_sent(user["id"], local_date)
                except Exception as exc:
                    print(f"[Reminder] User {user.get('id')} failed: {exc}")
        except Exception as exc:
            print(f"[Reminder] Scheduler error: {exc}")
        await asyncio.sleep(30)


async def main():
    print("Запуск VK WorkSpace / VK Teams бота в фоновом потоке...")
    vk_thread = threading.Thread(target=run_vk_bot, daemon=True)
    vk_thread.start()

    print("Запуск ежедневных напоминаний...")
    asyncio.create_task(study_reminder_loop())
    print("Запуск Telegram бота...")
    await dp.start_polling(tg_bot)


if __name__ == "__main__":
    asyncio.run(main())
