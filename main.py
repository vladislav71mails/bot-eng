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

# Dispatcher создаётся до регистрации обработчиков.
dp = Dispatcher()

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



# Unified catalogue is the primary learner experience.
from lesson_engine import select_items, make_choices, skill_for_item
from learning_runtime import restore_session

def _new_catalogue_session(user_id, platform, mode, item_type=None, period="all", course_id=None):
    items = db.get_all_published_learning_items()
    if item_type:
        items = [x for x in items if x.get("item_type") == item_type]
    if course_id is not None:
        items = [x for x in items if int(x.get("course_id") or 0) == int(course_id)]
    if mode == "exam" and period != "all":
        timezone_name = db.get_user_study_timezone(user_id)
        recent_ids = set(db.get_recently_studied_item_ids(user_id, period, timezone_name))
        items = [item for item in items if int(item["id"]) in recent_ids]
    if not items:
        return None
    if mode != "exam":
        levels = db.get_user_skill_levels(user_id)
        progress = db.get_user_item_progress(user_id, [int(x["id"]) for x in items])
        items = select_items(items, levels, progress, 20 if mode == "mixed" else 12)
    if not items:
        return None
    session = {"user_id":user_id,"platform":platform,"mode":mode,"queue":items,
               "catalogue":db.get_all_published_learning_items(),"seen_cards":set(),
               "total_answered":0,"correct_count":0,"exam_mistakes":0,"answer_options":[]}
    record = db.start_persistent_learning_session(user_id, platform, mode, session)
    session["session_id"] = record["id"]
    session["exam_period"] = period
    if mode == "exam":
        db.create_exam_attempt(user_id, record["id"], period, len(items))
    return session

def _new_catalogue_resume(user_id, platform):
    record = db.get_resumable_learning_session(user_id, platform)
    if not record: return None
    session = restore_session(record, db.get_published_learning_items_by_ids(record.get("queue") or []))
    if not session["queue"]:
        db.update_learning_session(int(record["id"]), status="completed")
        return None
    session.update(user_id=user_id, platform=platform, catalogue=db.get_all_published_learning_items())
    db.update_learning_session(int(record["id"]), status="active", paused_at=None)
    return session

def _new_catalogue_render(session):
    item = session["queue"][0]
    kind = item.get("item_type")
    title = html_escape(str(item.get("title") or ""), quote=False)
    body = html_escape(str(item.get("body") or ""), quote=False)
    text = f"Материал {session['total_answered']+1} · {item.get('level','A1')} · {kind}\n\n"
    text += (f"Как переводится: <b>{title}</b>?" if kind in ("word","phrase") else f"<b>{title}</b>\n\n{body}")
    content = item.get("content") if isinstance(item.get("content"),dict) else {}
    question = str(content.get("question") or content.get("prompt") or "").strip()
    if question: text += f"\n\n❓ {html_escape(question,quote=False)}"
    if item.get("translation"): text += f"\n\nПеревод: {html_escape(str(item['translation']),quote=False)}"
    if item.get("example"): text += f"\nПример: {html_escape(str(item['example']),quote=False)}"
    if item.get("audio_url"): text += f"\n🎧 Аудио: {html_escape(str(item['audio_url']),quote=False)}"
    choices = content.get("options") if isinstance(content.get("options"),list) else []
    correct = str(content.get("correct_answer") or item.get("translation") or "")
    if not choices and correct: choices = make_choices(item, session["catalogue"])
    choices = list(dict.fromkeys(str(x) for x in choices if str(x).strip()))
    if correct and correct not in choices: choices.append(correct)
    if len(choices) < 2: choices = []
    random.shuffle(choices)
    session["answer_options"] = choices
    buttons = []
    for i, value in enumerate(choices[:8]):
        buttons.append((value[:55],f"catalogue:answer:{item['id']}:{i}"))
    if not buttons:
        if correct:
            buttons.append(("✍️ Ответить сообщением",f"catalogue:write:{item['id']}"))
        else:
            buttons.append(("Отметить как изученное ✓",f"catalogue:done:{item['id']}"))
    buttons += [("⏸ Пауза","catalogue:pause"),("🏁 Завершить","catalogue:finish"),("↩️ Меню","catalogue:menu")]
    return text, buttons

def _new_catalogue_snapshot(session,status=None):
    if session and session.get("session_id"):
        db.save_learning_session_snapshot(session,status)
        if status == "completed" and session.get("mode") == "exam":
            db.complete_exam_attempt(
                session["session_id"],
                session.get("correct_count", 0),
                session.get("exam_mistakes", 0),
            )

async def _new_tg_show(chat_id,user_id,key):
    session=SESSIONS.get(key)
    if not session or not session["queue"]:
        if session: _new_catalogue_snapshot(session,"completed")
        SESSIONS.pop(key,None)
        text,kb=tg_main_menu(db.get_or_create_user("tg",user_id))
        summary = f"Результат: {session['correct_count']} верно из {session['total_answered']}. Ошибок: {session['exam_mistakes']}.\n\n" if session and session.get("mode") == "exam" else ""
        await tg_bot.send_message(chat_id,"🎉 Занятие завершено!\n"+summary+text,reply_markup=kb,parse_mode="HTML")
        return
    text,buttons=_new_catalogue_render(session)
    kb=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t,callback_data=c)] for t,c in buttons])
    _new_catalogue_snapshot(session)
    await tg_bot.send_message(chat_id,text,reply_markup=kb,parse_mode="HTML")

def _new_vk_show(chat_id,key):
    session=SESSIONS.get(key)
    if not session or not session["queue"]:
        if session: _new_catalogue_snapshot(session,"completed")
        SESSIONS.pop(key,None)
        summary = f"Результат: {session['correct_count']} верно из {session['total_answered']}. Ошибок: {session['exam_mistakes']}.\n\n" if session and session.get("mode") == "exam" else ""
        vk_send_menu(chat_id,db.get_or_create_user("vk",chat_id),"🎉 Занятие завершено!\n"+summary)
        return
    text,buttons=_new_catalogue_render(session)
    markup=[[{"text":t,"callbackData":c,"style":"base"}] for t,c in buttons]
    _new_catalogue_snapshot(session)
    vk_bot.send_text(chat_id=chat_id,text=text.replace("<b>","").replace("</b>",""),inline_keyboard_markup=json.dumps(markup,ensure_ascii=False))

@dp.callback_query(F.data.startswith("learn:"))
async def tg_new_learning_menu(cb: CallbackQuery):
    action=cb.data.split(":",1)[1]; user=db.get_or_create_user("tg",cb.from_user.id); key=f"tg:{cb.from_user.id}"
    await cb.answer()
    if action=="courses":
        courses=db.get_published_learning_courses()
        rows=[[InlineKeyboardButton(text=(c["title"][:60]),callback_data=f"learn:course:{c['id']}")] for c in courses]
        rows.append([InlineKeyboardButton(text="↩️ Меню",callback_data="learn:menu")])
        await cb.message.answer("🧭 <b>Тематические курсы</b>\nВыбери программу:",reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),parse_mode="HTML")
        return
    if action=="exams":
        kb=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t,callback_data="learn:exam:"+p)] for t,p in [("Сегодня","today"),("7 дней","week"),("14 дней","two_weeks"),("Весь каталог","all")]]+[[InlineKeyboardButton(text="↩️ Меню",callback_data="learn:menu")]])
        await cb.message.answer("📝 Выбери экзамен по опубликованным материалам:",reply_markup=kb); return
    if action=="menu":
        text,kb=tg_main_menu(user); await cb.message.answer(text,reply_markup=kb,parse_mode="HTML"); return
    if action=="resume":
        session=_new_catalogue_resume(user["id"],"tg")
        if not session: await cb.message.answer("Нет сохранённого занятия для продолжения."); return
    elif action=="stats":
        levels=db.get_user_skill_levels(user["id"]); stats=db.get_learning_statistics(user["id"])
        names={"vocabulary":"Слова","phrases":"Фразы","grammar":"Грамматика","listening":"Аудирование","speaking":"Разговорная практика"}
        rows=[f"{names.get(x['skill'],x['skill'])}: <b>{x['cefr_level']}</b> · уверенность {round(float(x.get('confidence') or 0))}%" for x in levels]
        summary=f"Ответов: {stats['attempts']} · правильных: {stats['accuracy']}%\nОсвоено материалов: {stats['mastered_items']} · в работе над ошибками: {stats['mistakes_items']}"
        exams=[f"{'✅' if e.get('passed') else '❌'} {e.get('period')}: {e.get('correct_answers',0)}/{e.get('total_questions',0)}" for e in stats["exams"]]
        await cb.message.answer("📊 <b>Статистика обучения</b>\n\n"+summary+"\n\n<b>Уровни навыков</b>\n"+("\n".join(rows) if rows else "Пока нет данных по уровням.")+"\n\n<b>Последние экзамены</b>\n"+("\n".join(exams) if exams else "Экзаменов пока нет."),parse_mode="HTML"); return
    elif action=="talk":
        if ai_tutor.get_settings()["enabled"]: AI_TUTOR_SESSIONS[key]=[]; await cb.message.answer("🗣 Диалог начат. Пиши по-английски; /stop_talk — выход.")
        else: await cb.message.answer("Включи локального AI-собеседника в веб-панели.")
        return
    elif action=="reminders":
        enabled=bool(user.get("study_reminder_enabled"))
        kb=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔔 Включить · 19:00",callback_data="learn:reminder:on")],
            [InlineKeyboardButton(text="🔕 Выключить",callback_data="learn:reminder:off")],
            [InlineKeyboardButton(text="↩️ Меню",callback_data="learn:menu")],
        ])
        await cb.message.answer(f"Уведомления сейчас {'включены' if enabled else 'выключены'}. Часовой пояс: {db.get_user_study_timezone(user['id'])}.",reply_markup=kb); return
    elif action=="reminder:on":
        db.set_study_reminder(user["id"],True,"19:00",db.get_user_study_timezone(user["id"]))
        await cb.message.answer("🔔 Ежедневные напоминания включены на 19:00."); return
    elif action=="reminder:off":
        db.set_study_reminder(user["id"],False)
        await cb.message.answer("🔕 Ежедневные напоминания выключены."); return
    elif action=="settings":
        await cb.message.answer("⚙️ Уровни по навыкам пересчитываются автоматически по ответам. Часовой пояс уведомлений можно изменить командой /reminder 19:00 Europe/Berlin."); return
    else:
        course_id = int(action.split(":",1)[1]) if action.startswith("course:") else None
        mode="exam" if action.startswith("exam:") else ("mixed" if course_id is not None else action)
        period=action.split(":",1)[1] if action.startswith("exam:") else "all"
        item_type=None if mode in ("mixed","exam") or course_id is not None else mode
        try: session=_new_catalogue_session(user["id"],"tg",mode,item_type,period,course_id)
        except Exception as exc: await cb.message.answer(f"Ошибка каталога: {exc}. Примени миграции каталога и прогресса."); return
        if not session: await cb.message.answer("Нет опубликованных материалов в этом разделе."); return
    SESSIONS[key]=session
    await _new_tg_show(cb.message.chat.id,cb.from_user.id,key)

@dp.callback_query(F.data.startswith("catalogue:"))
async def tg_new_catalogue_action(cb: CallbackQuery):
    key=f"tg:{cb.from_user.id}"; session=SESSIONS.get(key)
    if not session: await cb.answer("Нет активного занятия"); return
    parts=cb.data.split(":"); action=parts[1]
    if action=="pause":
        _new_catalogue_snapshot(session,"paused"); SESSIONS.pop(key,None)
        await cb.answer("Сохранено"); await cb.message.answer("⏸ На паузе. Продолжи через меню."); return
    if action in ("finish","menu"):
        _new_catalogue_snapshot(session,"completed" if action=="finish" else "abandoned"); SESSIONS.pop(key,None)
        await cb.answer("Завершено"); text,kb=tg_main_menu(db.get_or_create_user("tg",cb.from_user.id)); await cb.message.answer(text,reply_markup=kb,parse_mode="HTML"); return
    if action=="write":
        item=session["queue"][0]
        if int(parts[2]) != int(item["id"]): await cb.answer("Вопрос устарел"); return
        session["awaiting_text_item_id"]=int(item["id"])
        await cb.answer()
        await cb.message.answer("Отправь ответ одним сообщением на английском.")
        return
    item=session["queue"][0]
    try:
        if int(parts[2])!=int(item["id"]): raise ValueError()
        answer=session["answer_options"][int(parts[3])] if action=="answer" else "completed"
    except (IndexError,ValueError):
        await cb.answer("Ответ устарел"); return
    content=item.get("content") if isinstance(item.get("content"),dict) else {}
    expected=str(content.get("correct_answer") or item.get("translation") or "")
    correct=(answer.casefold()==expected.casefold()) if action=="answer" else True
    skill=skill_for_item(item)
    db.record_learning_item_answer(session["user_id"],item["id"],skill,correct,answer,expected,session.get("session_id"))
    db.refresh_user_skill_level(session["user_id"],skill)
    session["queue"].pop(0); session["total_answered"]+=1; session["correct_count"]+=int(correct); session["exam_mistakes"]+=int(not correct); session["answer_options"]=[]
    _new_catalogue_snapshot(session); await cb.answer("Верно" if correct else "Ответ записан",show_alert=not correct)
    await _new_tg_show(cb.message.chat.id,cb.from_user.id,key)

# ==========================================
# 1. TELEGRAM HANDLERS (AIOGRAM 3)
# ==========================================
tg_bot = TgBot(token=os.getenv("TG_BOT_TOKEN"))


def tg_main_menu(user: dict) -> tuple[str, InlineKeyboardMarkup]:
    linked = db.is_linked(user)
    text = (
        "🇬🇧 <b>English Learning</b>\n\n"
        "Единая программа по опубликованным материалам. Уровень и прогресс ведутся отдельно по каждому навыку.\n"
        + ("✅ Telegram и VK связаны — прогресс общий.\n" if linked else "Связать VK: получи код в VK и отправь /link 1234.\n")
        + "Напоминания: /reminder · настройка: /reminder 19:00 Europe/Berlin"
    )
    rows = [
        [InlineKeyboardButton(text="📚 Смешанное занятие", callback_data="learn:mixed")],
        [InlineKeyboardButton(text="🔤 Слова", callback_data="learn:word"), InlineKeyboardButton(text="💬 Фразы", callback_data="learn:phrase")],
        [InlineKeyboardButton(text="🎧 Аудирование", callback_data="learn:listening"), InlineKeyboardButton(text="🗣 Диалоги", callback_data="learn:dialogue")],
        [InlineKeyboardButton(text="📖 Грамматика", callback_data="learn:grammar")],
        [InlineKeyboardButton(text="🧭 Тематические курсы", callback_data="learn:courses")],
        [InlineKeyboardButton(text="📝 Экзамены", callback_data="learn:exams")],
        [InlineKeyboardButton(text="📊 Статистика", callback_data="learn:stats")],
        [InlineKeyboardButton(text="🗨 Разговорная практика", callback_data="learn:talk")],
        [InlineKeyboardButton(text="🔔 Уведомления", callback_data="learn:reminders"), InlineKeyboardButton(text="⚙️ Настройки", callback_data="learn:settings")],
        [InlineKeyboardButton(text="▶️ Продолжить занятие", callback_data="learn:resume")],
    ]
    return text, InlineKeyboardMarkup(inline_keyboard=rows)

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
    session = _new_catalogue_session(user["id"], "tg", "word", "word")
    if not session:
        await message.answer("В каталоге пока нет опубликованных слов.")
        return
    SESSIONS[key] = session
    await _new_tg_show(message.chat.id, message.from_user.id, key)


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
    study_key=f"tg:{message.from_user.id}"
    study_session=SESSIONS.get(study_key)
    if study_session and study_session.get("awaiting_text_item_id") and study_session.get("queue"):
        item=study_session["queue"][0]
        answer=(message.text or "").strip()[:4000]
        content=item.get("content") if isinstance(item.get("content"),dict) else {}
        expected=str(content.get("correct_answer") or item.get("translation") or "").strip()
        correct=bool(expected) and answer.casefold()==expected.casefold()
        skill=skill_for_item(item)
        db.record_learning_item_answer(study_session["user_id"],item["id"],skill,correct,answer,expected,study_session.get("session_id"))
        db.refresh_user_skill_level(study_session["user_id"],skill)
        study_session["queue"].pop(0); study_session["total_answered"]+=1; study_session["correct_count"]+=int(correct); study_session["exam_mistakes"]+=int(not correct); study_session["awaiting_text_item_id"]=None
        _new_catalogue_snapshot(study_session)
        await message.answer("✅ Ответ принят." if correct else f"❌ Ответ записан. Ожидалось: {expected or 'проверь материал и пример'}.")
        await _new_tg_show(message.chat.id,message.from_user.id,study_key)
        return
    history = AI_TUTOR_SESSIONS.get(f"tg:{message.from_user.id}")
    if history is None:
        if "|" in (message.text or ""):
            await message.answer("Добавление слов через чат отключено. Все учебные материалы добавляются только через веб-панель.")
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
    legacy_mode = cb.data.split(":")[1]
    mode = "exam" if legacy_mode == "exam" else ("mixed" if legacy_mode == "sprint" else "word")
    item_type = None if mode in ("exam", "mixed") else "word"
    user = db.get_or_create_user("tg", cb.from_user.id)
    s_key = f"tg:{cb.from_user.id}"
    try:
        session = _new_catalogue_session(user["id"], "tg", mode, item_type)
    except Exception as exc:
        await cb.answer("Каталог недоступен", show_alert=True)
        await cb.message.answer(f"Ошибка каталога: {exc}. Примени SQL-миграции.")
        return
    if not session:
        await cb.answer("Нет опубликованных материалов", show_alert=True)
        return
    SESSIONS[s_key] = session
    await cb.answer("Поехали!")
    await _new_tg_show(cb.message.chat.id, cb.from_user.id, s_key)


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
    text = (
        f"{prefix}🇬🇧 English Learning\n\n"
        "Единая программа по опубликованным материалам. Прогресс и уровень отслеживаются отдельно по каждому навыку.\n"
        "Напоминания: напоминание 19:00 Europe/Berlin · отключить: напоминание выкл"
    )
    markup = [
        [{"text":"📚 Смешанное занятие","callbackData":"learn:mixed","style":"primary"}],
        [{"text":"🔤 Слова","callbackData":"learn:word"},{"text":"💬 Фразы","callbackData":"learn:phrase"}],
        [{"text":"🎧 Аудирование","callbackData":"learn:listening"},{"text":"🗣 Диалоги","callbackData":"learn:dialogue"}],
        [{"text":"📖 Грамматика","callbackData":"learn:grammar"}],
        [{"text":"🧭 Тематические курсы","callbackData":"learn:courses"}],
        [{"text":"📝 Экзамены","callbackData":"learn:exams"}],
        [{"text":"📊 Статистика","callbackData":"learn:stats"}],
        [{"text":"🗨 Разговорная практика","callbackData":"learn:talk"}],
        [{"text":"🔔 Уведомления","callbackData":"learn:reminders"},{"text":"⚙️ Настройки","callbackData":"learn:settings"}],
        [{"text":"▶️ Продолжить","callbackData":"learn:resume"},{"text":"🔗 Код привязки к TG","callbackData":"link:gen"}],
    ]
    try:
        vk_bot.send_text(chat_id=chat_id, text=text, inline_keyboard_markup=json.dumps(markup, ensure_ascii=False))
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
    study_key=f"vk:{chat_id}"
    study_session=SESSIONS.get(study_key)
    if study_session and study_session.get("awaiting_text_item_id") and study_session.get("queue"):
        item=study_session["queue"][0]
        content=item.get("content") if isinstance(item.get("content"),dict) else {}
        expected=str(content.get("correct_answer") or item.get("translation") or "").strip()
        correct=bool(expected) and clean_text.casefold()==expected.casefold()
        skill=skill_for_item(item)
        db.record_learning_item_answer(study_session["user_id"],item["id"],skill,correct,clean_text[:4000],expected,study_session.get("session_id"))
        db.refresh_user_skill_level(study_session["user_id"],skill)
        study_session["queue"].pop(0); study_session["total_answered"]+=1; study_session["correct_count"]+=int(correct); study_session["exam_mistakes"]+=int(not correct); study_session["awaiting_text_item_id"]=None
        _new_catalogue_snapshot(study_session)
        bot.send_text(chat_id=chat_id,text="Ответ принят." if correct else f"Ответ записан. Ожидалось: {expected or 'проверь материал и пример'}.")
        _new_vk_show(chat_id,study_key)
        return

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
        bot.send_text(chat_id=chat_id, text="Добавление слов через чат отключено. Все учебные материалы добавляются только через веб-панель.")
        return

    vk_send_menu(chat_id, user)


def vk_button_cb(bot: VkWorkspaceBot, chat_id: str, cb_data: str, query_id: str):
    print(f"[VK] button from {chat_id}: {cb_data}")
    s_key = f"vk:{chat_id}"
    user = db.get_or_create_user("vk", chat_id)

    if cb_data.startswith("learn:"):
        action=cb_data.split(":",1)[1]
        if action=="courses":
            courses=db.get_published_learning_courses()
            rows=[[{"text":c["title"][:60],"callbackData":f"learn:course:{c['id']}"}] for c in courses]
            bot.answer_callback_query(query_id=query_id,text="Курсы")
            bot.send_text(chat_id=chat_id,text="🧭 Тематические курсы:",inline_keyboard_markup=json.dumps(rows,ensure_ascii=False)); return
        if action=="exams":
            bot.answer_callback_query(query_id=query_id,text="Выбери экзамен")
            rows=[[{"text":t,"callbackData":"learn:exam:"+p}] for t,p in [("Сегодня","today"),("7 дней","week"),("14 дней","two_weeks"),("Весь каталог","all")]]
            bot.send_text(chat_id=chat_id,text="📝 Экзамены:",inline_keyboard_markup=json.dumps(rows,ensure_ascii=False)); return
        if action=="menu":
            bot.answer_callback_query(query_id=query_id,text="Меню"); vk_send_menu(chat_id,user); return
        if action=="resume":
            session=_new_catalogue_resume(user["id"],"vk")
            if not session: bot.answer_callback_query(query_id=query_id,text="Нет сохранённого занятия",show_alert=True); return
        elif action=="stats":
            levels=db.get_user_skill_levels(user["id"]); stats=db.get_learning_statistics(user["id"])
            body="\n".join(f"{x['skill']}: {x['cefr_level']} ({round(float(x.get('confidence') or 0))}%)" for x in levels) or "Пока нет данных."
            exams="\n".join(f"{'PASS' if e.get('passed') else 'FAIL'} {e.get('period')}: {e.get('correct_answers',0)}/{e.get('total_questions',0)}" for e in stats["exams"]) or "Экзаменов пока нет."
            summary=f"Ответов: {stats['attempts']} · правильных: {stats['accuracy']}%\nОсвоено: {stats['mastered_items']} · ошибки: {stats['mistakes_items']}"
            bot.answer_callback_query(query_id=query_id,text="Статистика"); bot.send_text(chat_id=chat_id,text="📊 Статистика обучения\n"+summary+"\n\nУровни навыков\n"+body+"\n\nПоследние экзамены\n"+exams); return
        elif action=="talk":
            if ai_tutor.get_settings()["enabled"]: AI_TUTOR_SESSIONS[f"vk:{chat_id}"]=[]; bot.send_text(chat_id=chat_id,text="Диалог начат. Пиши по-английски; выход: стоп диалог.")
            else: bot.send_text(chat_id=chat_id,text="Включи AI-собеседника в веб-панели.")
            bot.answer_callback_query(query_id=query_id,text="Готово"); return
        elif action=="reminders":
            enabled=bool(user.get("study_reminder_enabled"))
            rows=[[{"text":"🔔 Включить · 19:00","callbackData":"learn:reminder:on"}],[{"text":"🔕 Выключить","callbackData":"learn:reminder:off"}]]
            bot.answer_callback_query(query_id=query_id,text="Уведомления")
            bot.send_text(chat_id=chat_id,text=f"Уведомления сейчас {'включены' if enabled else 'выключены'}. Часовой пояс: {db.get_user_study_timezone(user['id'])}.",inline_keyboard_markup=json.dumps(rows,ensure_ascii=False)); return
        elif action=="reminder:on":
            db.set_study_reminder(user["id"],True,"19:00",db.get_user_study_timezone(user["id"]))
            bot.answer_callback_query(query_id=query_id,text="Включено"); bot.send_text(chat_id=chat_id,text="🔔 Напоминания включены на 19:00."); return
        elif action=="reminder:off":
            db.set_study_reminder(user["id"],False)
            bot.answer_callback_query(query_id=query_id,text="Выключено"); bot.send_text(chat_id=chat_id,text="🔕 Напоминания выключены."); return
        elif action=="settings":
            bot.answer_callback_query(query_id=query_id,text="Настройки"); bot.send_text(chat_id=chat_id,text="Уровни навыков пересчитываются автоматически. Часовой пояс: команда «напоминание 19:00 Europe/Berlin»."); return
        else:
            course_id = int(action.split(":",1)[1]) if action.startswith("course:") else None
            mode="exam" if action.startswith("exam:") else ("mixed" if course_id is not None else action)
            period=action.split(":",1)[1] if action.startswith("exam:") else "all"
            item_type=None if mode in ("mixed","exam") or course_id is not None else mode
            try: session=_new_catalogue_session(user["id"],"vk",mode,item_type,period,course_id)
            except Exception as exc:
                bot.answer_callback_query(query_id=query_id,text="Ошибка каталога",show_alert=True); bot.send_text(chat_id=chat_id,text=f"Ошибка: {exc}. Примени миграции каталога и прогресса."); return
            if not session: bot.answer_callback_query(query_id=query_id,text="Нет опубликованных материалов",show_alert=True); return
        SESSIONS[s_key]=session; bot.answer_callback_query(query_id=query_id,text="Начинаем"); _new_vk_show(chat_id,s_key); return
    if cb_data.startswith("catalogue:"):
        parts=cb_data.split(":"); session=SESSIONS.get(s_key)
        if not session: bot.answer_callback_query(query_id=query_id,text="Нет занятия",show_alert=True); return
        action=parts[1]
        if action=="pause":
            _new_catalogue_snapshot(session,"paused"); SESSIONS.pop(s_key,None); bot.answer_callback_query(query_id=query_id,text="Сохранено"); bot.send_text(chat_id=chat_id,text="⏸ Занятие на паузе. Нажми «Продолжить»."); return
        if action in ("finish","menu"):
            _new_catalogue_snapshot(session,"completed" if action=="finish" else "abandoned"); SESSIONS.pop(s_key,None); bot.answer_callback_query(query_id=query_id,text="Завершено"); vk_send_menu(chat_id,user); return
        if action=="write":
            item=session["queue"][0]
            if int(parts[2]) != int(item["id"]): bot.answer_callback_query(query_id=query_id,text="Вопрос устарел"); return
            session["awaiting_text_item_id"]=int(item["id"])
            bot.answer_callback_query(query_id=query_id,text="Отправь ответ сообщением")
            bot.send_text(chat_id=chat_id,text="Напиши ответ одним сообщением на английском.")
            return
        item=session["queue"][0]
        try:
            if int(parts[2])!=int(item["id"]): raise ValueError()
            answer=session["answer_options"][int(parts[3])] if action=="answer" else "completed"
        except (IndexError,ValueError):
            bot.answer_callback_query(query_id=query_id,text="Ответ устарел"); return
        content=item.get("content") if isinstance(item.get("content"),dict) else {}
        expected=str(content.get("correct_answer") or item.get("translation") or "")
        correct=answer.casefold()==expected.casefold() if action=="answer" else True
        skill=skill_for_item(item)
        db.record_learning_item_answer(session["user_id"],item["id"],skill,correct,answer,expected,session.get("session_id"))
        db.refresh_user_skill_level(session["user_id"],skill)
        session["queue"].pop(0); session["total_answered"]+=1; session["correct_count"]+=int(correct); session["exam_mistakes"]+=int(not correct); session["answer_options"]=[]
        _new_catalogue_snapshot(session); bot.answer_callback_query(query_id=query_id,text="Ответ записан"); _new_vk_show(chat_id,s_key); return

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
        legacy_mode = cb_data.split(":")[1]
        mode = "exam" if legacy_mode == "exam" else ("mixed" if legacy_mode == "sprint" else "word")
        item_type = None if mode in ("exam", "mixed") else "word"
        try:
            session = _new_catalogue_session(user["id"], "vk", mode, item_type)
        except Exception as exc:
            bot.answer_callback_query(query_id=query_id, text="Каталог недоступен", show_alert=True)
            bot.send_text(chat_id=chat_id, text=f"Ошибка каталога: {exc}. Примени SQL-миграции.")
            return
        if not session:
            bot.answer_callback_query(query_id=query_id, text="Нет опубликованных материалов", show_alert=True)
            return
        SESSIONS[s_key] = session
        bot.answer_callback_query(query_id=query_id, text="Поехали!")
        _new_vk_show(chat_id, s_key)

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
