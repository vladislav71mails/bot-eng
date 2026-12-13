import os
import json
import random
import asyncio
import threading
import time
import re
from html import escape as html_escape, unescape as html_unescape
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


# Unified catalogue is the primary learner experience.
from lesson_engine import select_items, make_choices, skill_for_item, answer_is_correct as lesson_engine_answer_is_correct
from learning_runtime import restore_session
from local_store import start_sync_worker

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
    if mode == "exam":
        random.shuffle(items)
        items = items[:20]
    else:
        levels = db.get_user_skill_levels(user_id)
        progress = db.get_user_item_progress(user_id, [int(x["id"]) for x in items])
        items = select_items(items, levels, progress, 20 if mode == "mixed" else 12)
    if not items:
        return None
    session = {"user_id":user_id,"platform":platform,"mode":mode,"queue":items,
               "catalogue":db.get_all_published_learning_items(),"seen_cards":set(),
               "total_answered":0,"cards_viewed":0,"correct_count":0,"exam_mistakes":0,"answer_options":[],
               "batch_ids":[int(x["id"]) for x in items] if mode != "exam" else [],
               "item_type":item_type,"course_id":course_id,"batch_complete":False,
               "exam_wrong_item_ids":[]}
    record = db.start_persistent_learning_session(user_id, platform, mode, session)
    session["session_id"] = record["id"]
    session["exam_period"] = period
    if mode == "exam":
        db.create_exam_attempt(user_id, record["id"], period, len(items))
    return session

def _new_batch_items(session, exclude_ids=None):
    """Select the next published batch while preserving the current topic/course scope."""
    items = db.get_all_published_learning_items()
    item_type = session.get("item_type")
    course_id = session.get("course_id")
    if item_type:
        items = [x for x in items if x.get("item_type") == item_type]
    if course_id is not None:
        items = [x for x in items if int(x.get("course_id") or 0) == int(course_id)]
    excluded = {int(x) for x in (exclude_ids or [])}
    items = [x for x in items if int(x["id"]) not in excluded]
    if not items:
        return []
    levels = db.get_user_skill_levels(session["user_id"])
    progress = db.get_user_item_progress(session["user_id"], [int(x["id"]) for x in items])
    return select_items(items, levels, progress, 20 if session.get("mode") == "mixed" else 12)


def _new_begin_batch_exam(session):
    ids = [int(x) for x in session.get("batch_ids") or []]
    items = db.get_published_learning_items_by_ids(ids)
    by_id = {int(x["id"]): x for x in items}
    session["queue"] = [by_id[x] for x in ids if x in by_id]
    if not session["queue"]:
        return False
    session["mode"] = "exam"
    session["batch_complete"] = False
    session["total_answered"] = 0
    session["cards_viewed"] = 0
    session["correct_count"] = 0
    session["exam_mistakes"] = 0
    session["exam_wrong_item_ids"] = []
    session["answer_options"] = []
    db.create_exam_attempt(session["user_id"], session["session_id"], "all", len(session["queue"]))
    _new_catalogue_snapshot(session, "active")
    return True


def _new_prepare_exam_retry(session):
    """After a failed batch exam, return only missed items to the two-stage study flow."""
    wrong_ids = list(dict.fromkeys(int(x) for x in session.get("exam_wrong_item_ids") or []))
    if not wrong_ids:
        return False
    items = db.get_published_learning_items_by_ids(wrong_ids)
    if not items:
        return False
    by_id = {int(x["id"]): x for x in items}
    session["queue"] = [by_id[x] for x in wrong_ids if x in by_id]
    session["mode"] = "word" if all(x.get("item_type") == "word" for x in session["queue"]) else "mixed"
    session["batch_ids"] = [int(x["id"]) for x in session["queue"]]
    session["batch_complete"] = False
    session["card_stage"] = 0
    session["total_answered"] = 0
    session["cards_viewed"] = 0
    session["correct_count"] = 0
    session["exam_mistakes"] = 0
    session["answer_options"] = []
    session["exam_wrong_item_ids"] = []
    _new_catalogue_snapshot(session, "active")
    return True


def _new_catalogue_resume(user_id, platform):
    record = db.get_resumable_learning_session(user_id, platform)
    if not record: return None
    session = restore_session(record, db.get_published_learning_items_by_ids(record.get("queue") or []))
    if not session["queue"] and not session.get("batch_complete"):
        db.update_learning_session(int(record["id"]), status="completed")
        return None
    session.update(user_id=user_id, platform=platform, catalogue=db.get_all_published_learning_items())
    db.update_learning_session(int(record["id"]), status="active", paused_at=None)
    return session

def _new_catalogue_render(session):
    item = session["queue"][0]
    kind = item.get("item_type")
    content = item.get("content") if isinstance(item.get("content"), dict) else {}
    title = html_escape(str(item.get("title") or ""), quote=False)
    body = html_escape(str(item.get("body") or ""), quote=False)
    is_exam = session.get("mode") == "exam"
    answered = max(0, int(session.get('total_answered') or 0)) if is_exam else max(0, int(session.get('cards_viewed') or 0))
    remaining_including_current = len(session.get('queue') or [])
    session_total = answered + remaining_including_current
    current_position = answered + 1
    remaining_after_current = max(0, remaining_including_current - 1)
    text = (
        f"📚 {current_position}/{session_total}  ·  {item.get('level', 'A1')}  ·  {kind}\n"
        f"━━━━━━━━━━━━\n"
    )

    questions = []
    if not is_exam and kind in ("word", "phrase"):
        translation = str(item.get("translation") or "").strip()
        pos_raw = str(content.get("part_of_speech") or content.get("pos") or "").strip().lower()
        pos_map = {
            "noun": "существительное", "verb": "глагол", "adverb": "наречие",
            "adjective": "прилагательное", "adj": "прилагательное", "adv": "наречие",
            "pronoun": "местоимение", "preposition": "предлог", "conjunction": "союз",
            "interjection": "междометие", "determiner": "определитель",
            "article": "артикль", "noun / verb": "существительное / глагол",
            "verb / noun": "глагол / существительное",
        }
        pos = " / ".join(pos_map.get(part.strip(), part.strip()) for part in pos_raw.split("/")) if pos_raw else ""
        pronunciation = str(content.get("pronunciation_ru") or "").strip()
        ipa = str(content.get("pronunciation_ipa") or content.get("ipa") or "").strip()
        explanation = str(content.get("explanation") or content.get("meaning_note") or "").strip()
        example = str(item.get("example") or content.get("example") or "").strip()
        example_translation = str(item.get("example_translation") or content.get("example_translation") or "").strip()
        example_pronunciation = str(content.get("example_pronunciation_ru") or "").strip()
        usage = str(content.get("usage_note") or "").strip()
        text += f"\n\n{title}"
        if pronunciation:
            text += f"\n🔤 {pronunciation}"
        else:
            text += "\n⚠️ Транскрипция не добавлена."
        if ipa:
            text += f"\nIPA: {ipa}"
        if pos:
            text += f"\nЧасть речи: {pos}"
        if translation:
            text += f"\n\nПеревод: {translation}"
        if explanation:
            text += f"\n\n💡 {explanation}"
        if example:
            text += f"\n\n💬 {example}"
            if example_pronunciation:
                text += f"\n🔤 {example_pronunciation}"
            else:
                text += "\n⚠️ Транскрипция примера не добавлена."
        if example_translation:
            text += f"\n{example_translation}"
        if usage:
            text += f"\n\nℹ️ {usage}"
        session["answer_options"] = []
        session["current_expected_answer"] = str(item.get("translation") or "")
        buttons = [("🔊 Слово", f"catalogue:audio-word:{item['id']}"),
                   ("🔊 Пример", f"catalogue:audio-example:{item['id']}"),
                   ("➡️ Следующее слово", f"catalogue:donecard:{item['id']}")]
        buttons += [("⏸ Пауза", "catalogue:pause"), ("🏁 Завершить", "catalogue:finish"), ("↩️ Меню", "catalogue:menu")]
        return text, buttons

    if kind == "dialogue":
        text += f"<b>{title}</b>\n"
        lines = content.get("lines") if isinstance(content.get("lines"), list) else []
        for line in lines[:30]:
            if isinstance(line, dict):
                speaker = html_escape(str(line.get("speaker") or ""), quote=False)
                utterance = html_escape(str(line.get("text") or ""), quote=False)
                text += f"\n<b>{speaker}:</b> {utterance}"
        questions = content.get("comprehension_questions") or content.get("questions") or []
    elif kind == "listening":
        text += f"<b>{title}</b>\n\n{body or 'Прослушай материал и ответь на вопрос.'}"
        if item.get("audio_url"):
            text += f"\n\n🎧 <a href=\"{html_escape(str(item['audio_url']), quote=True)}\">Открыть аудио</a>"
        else:
            transcript = str(content.get("transcript") or "").strip()
            if transcript:
                text += "\n\n<b>Текст для чтения (аудио не прикреплено):</b>\n" + html_escape(transcript, quote=False)
        questions = content.get("questions") or content.get("comprehension_questions") or []
    elif kind == "grammar":
        text += f"<b>{title}</b>\n\n{body}"
        rule = str(content.get("rule") or "").strip()
        if rule and rule not in body:
            text += "\n\n" + html_escape(rule, quote=False)
        questions = content.get("practice") or content.get("questions") or []
    else:
        # Word/phrase cards must not reveal the translation before the learner answers.
        text += f"\n\n<b>Переведи:</b> {title}" if is_exam else f"Как переводится: <b>{title}</b>?"
        # Russian phonetic transcription is not a translation hint and is safe to show in exams.
        pronunciation_ru = str(content.get("pronunciation_ru") or "").strip()
        pronunciation_note = "" if is_exam else str(content.get("pronunciation_note") or "").strip()
        if pronunciation_ru:
            text += f"\n\n<b>🔤 Произношение:</b> {html_escape(pronunciation_ru, quote=False)}"
        else:
            text += "\n\n⚠️ <i>Русская транскрипция пока не добавлена.</i>"
        if not is_exam:
            text += "\n\n🔊 <b>Прослушать произношение</b> (аудио ниже)"
        if pronunciation_note:
            text += f"\n💡 {html_escape(pronunciation_note, quote=False)}"
        example = "" if is_exam else str(item.get("example") or content.get("example") or "").strip()
        example_translation = "" if is_exam else str(item.get("example_translation") or content.get("example_translation") or "").strip()
        if example:
            text += f"\n\n💬 <b>Пример:</b> {html_escape(example, quote=False)}"
        if example_translation:
            text += f"\n<blockquote>{html_escape(example_translation, quote=False)}</blockquote>"
        note = "" if is_exam else str(content.get("usage_note") or content.get("explanation") or "").strip()
        note_translation = "" if is_exam else str(content.get("usage_note_translation") or content.get("explanation_translation") or "").strip()
        if note:
            text += f"\n\nℹ️ {html_escape(note, quote=False)}"
        if note_translation:
            text += f"\n{html_escape(note_translation, quote=False)}"

    question = questions[0] if questions and isinstance(questions[0], dict) else {}
    prompt = "" if is_exam else str(question.get("question") or content.get("question") or content.get("prompt") or "").strip()
    if prompt:
        text += f"\n\n❓ {html_escape(prompt, quote=False)}"
    # Vocabulary exams must always grade against this exact item's translation.
    # A stale/generated content.correct_answer must never override a word's translation.
    if kind in ("word", "phrase"):
        expected = str(item.get("translation") or "").strip()
    else:
        expected = str(question.get("correct_answer") or content.get("correct_answer") or item.get("translation") or "").strip()
    # Всегда генерируем варианты (и в экзамене тоже), чтобы не писать текст вручную
    raw_choices = question.get("options") if isinstance(question.get("options"), list) else content.get("options")
    choices = list(raw_choices) if isinstance(raw_choices, list) else []
    if not choices or is_exam:
        choices = make_choices(item, session.get("catalogue") or [item])
    choices = list(dict.fromkeys(str(value).strip() for value in choices if str(value).strip()))
    if expected and expected not in choices:
        choices.append(expected)
    if len(choices) < 2:
        choices = []
    random.shuffle(choices)
    session["answer_options"] = choices
    session["current_expected_answer"] = expected
    buttons = [(value[:55], f"catalogue:answer:{item['id']}:{i}") for i, value in enumerate(choices[:8])]
    if not is_exam and kind in ("word", "phrase"):
        buttons.insert(0, ("🔊 Прослушать произношение", f"catalogue:audio:{item['id']}"))
    if not choices:
        if expected:
            buttons.append(("✍️ Ответить сообщением", f"catalogue:write:{item['id']}"))
        else:
            buttons.append(("Отметить как изученное ✓", f"catalogue:done:{item['id']}"))
    buttons += [("⏸ Пауза", "catalogue:pause"), ("🏁 Завершить", "catalogue:finish"), ("↩️ Меню", "catalogue:menu")]
    return text, buttons

def _new_plain_text(text):
    """Convert generated HTML-style formatting into consistent plain text for both chat platforms."""
    return html_unescape(re.sub(r"<[^>]*>", "", str(text or "")))


def _new_catalogue_snapshot(session,status=None):
    if session and session.get("session_id"):
        db.save_learning_session_snapshot(session,status)


async def _new_tg_show(chat_id,user_id,key):
    session=SESSIONS.get(key)
    if session and not session.get("queue") and session.get("batch_complete"):
        text = "🎉 Пачка изучена! Карточки просмотрены, но освоение подтвердится только экзаменом.\nЧто делаем дальше?"
        rows = [
            [InlineKeyboardButton(text="↻ Повторить эту пачку",callback_data="catalogue:repeatbatch")],
            [InlineKeyboardButton(text="➕ Добавить новые слова",callback_data="catalogue:addbatch")],
            [InlineKeyboardButton(text="📝 Пройти экзамен",callback_data="catalogue:batchexam")],
            [InlineKeyboardButton(text="⏸ Пауза",callback_data="catalogue:pause")],
            [InlineKeyboardButton(text="↩️ Меню",callback_data="catalogue:menu")],
        ]
        sent=await tg_bot.send_message(chat_id,text,reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
        session["last_msg_id"]=sent.message_id
        _new_catalogue_snapshot(session,"active")
        return
    if session and not session["queue"] and session.get("mode") == "exam":
        _new_catalogue_snapshot(session,"completed")
        attempt=db.complete_exam_attempt(session["session_id"],session.get("correct_count",0),session.get("exam_mistakes",0))
        if attempt and session.get("exam_wrong_item_ids") and _new_prepare_exam_retry(session):
            await tg_bot.send_message(chat_id, "Экзамен пройден, но ошибки остались. Вернул эти слова на повторение." if attempt.get("passed") else "Экзамен не пройден. Ошибочные слова вернул в обучение — повторим их карточками.")
            await _new_tg_show(chat_id,user_id,key)
            return
    if not session or not session["queue"]:
        if session: _new_catalogue_snapshot(session,"completed")
        SESSIONS.pop(key,None)
        text,kb=tg_main_menu(db.get_or_create_user("tg",user_id))
        summary = f"Результат: {session['correct_count']} верно из {session['total_answered']}. Ошибок: {session['exam_mistakes']}.\n\n" if session and session.get("mode") == "exam" else ""
        await tg_bot.send_message(chat_id,"🎉 Занятие завершено!\n"+summary+text,reply_markup=kb,parse_mode="HTML")
        return
    # Keep the study chat clean: remove the previous card and its voice message.
    audio_message_ids = list(session.get("last_audio_msg_ids") or [])
    if session.get("last_audio_msg_id") and session["last_audio_msg_id"] not in audio_message_ids:
        audio_message_ids.append(session["last_audio_msg_id"])
    for audio_message_id in audio_message_ids:
        try:
            await tg_bot.delete_message(chat_id, audio_message_id)
        except Exception:
            pass
    session["last_audio_msg_ids"] = []
    session["last_audio_msg_id"] = None
    text,buttons=_new_catalogue_render(session)
    text=_new_plain_text(text)
    kb=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t,callback_data=c)] for t,c in buttons])
    await asyncio.to_thread(_new_catalogue_snapshot, session)
    previous_card_id = session.get("last_msg_id")
    if previous_card_id:
        try:
            await tg_bot.edit_message_text(text=text, chat_id=chat_id, message_id=previous_card_id, reply_markup=kb)
            return
        except Exception as exc:
            if "message is not modified" in str(exc).lower():
                return
            print(f"[Study] Telegram card edit failed, sending replacement: {exc}")
            try:
                await tg_bot.delete_message(chat_id, previous_card_id)
            except Exception:
                pass
    sent = await tg_bot.send_message(chat_id,text,reply_markup=kb)
    session["last_msg_id"] = sent.message_id


def _new_vk_show(chat_id,key):
    session=SESSIONS.get(key)
    if session and not session.get("queue") and session.get("batch_complete"):
        rows=[
            [{"text":"↻ Повторить эту пачку","callbackData":"catalogue:repeatbatch"}],
            [{"text":"➕ Добавить новые слова","callbackData":"catalogue:addbatch"}],
            [{"text":"📝 Пройти экзамен","callbackData":"catalogue:batchexam"}],
            [{"text":"⏸ Пауза","callbackData":"catalogue:pause"}],
            [{"text":"↩️ Меню","callbackData":"catalogue:menu"}],
        ]
        response=vk_bot.send_text(chat_id=chat_id,text="🎉 Пачка изучена! Просмотр карточек не считается освоением. Подтверди знания экзаменом или продолжи обучение.",inline_keyboard_markup=json.dumps(rows,ensure_ascii=False))
        _vk_track_message(session,response)
        _new_catalogue_snapshot(session,"active")
        return
    if session and not session["queue"] and session.get("mode") == "exam":
        _new_catalogue_snapshot(session,"completed")
        attempt=db.complete_exam_attempt(session["session_id"],session.get("correct_count",0),session.get("exam_mistakes",0))
        if attempt and session.get("exam_wrong_item_ids") and _new_prepare_exam_retry(session):
            vk_bot.send_text(chat_id=chat_id,text="Экзамен пройден, но ошибки остались. Вернул эти слова на повторение." if attempt.get("passed") else "Экзамен не пройден. Ошибочные слова вернул в обучение — повторим их карточками.")
            _new_vk_show(chat_id,key)
            return
    if not session or not session["queue"]:
        if session: _new_catalogue_snapshot(session,"completed")
        SESSIONS.pop(key,None)
        summary = f"Результат: {session['correct_count']} верно из {session['total_answered']}. Ошибок: {session['exam_mistakes']}.\n\n" if session and session.get("mode") == "exam" else ""
        vk_send_menu(chat_id,db.get_or_create_user("vk",chat_id),"🎉 Занятие завершено!\n"+summary)
        return
    _vk_delete_step_messages(vk_bot, chat_id, session)
    text,buttons=_new_catalogue_render(session)
    markup=[[{"text":t,"callbackData":c,"style":"base"}] for t,c in buttons]
    _new_catalogue_snapshot(session)
    plain_text = _new_plain_text(text)
    response = vk_bot.send_text(chat_id=chat_id,text=plain_text,inline_keyboard_markup=json.dumps(markup,ensure_ascii=False))
    _vk_track_message(session, response)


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
            [InlineKeyboardButton(text="🔔 Включить · 19:00 (Москва)",callback_data="learn:reminder:on")],
            [InlineKeyboardButton(text="🕗 08:00",callback_data="learn:reminder:time:08:00"),
             InlineKeyboardButton(text="🕛 12:00",callback_data="learn:reminder:time:12:00")],
            [InlineKeyboardButton(text="🕖 19:00",callback_data="learn:reminder:time:19:00"),
             InlineKeyboardButton(text="🕙 22:00",callback_data="learn:reminder:time:22:00")],
            [InlineKeyboardButton(text="🔕 Выключить",callback_data="learn:reminder:off")],
            [InlineKeyboardButton(text="↩️ Меню",callback_data="learn:menu")],
        ])
        await cb.message.answer(f"Уведомления сейчас {'включены' if enabled else 'выключены'}. Часовой пояс: {db.get_user_study_timezone(user['id'])}.",reply_markup=kb); return
    elif action.startswith("reminder:time:"):
        t = action.split(":", 2)[2]  # 08:00, 12:00 и т.д.
        try:
            db.set_study_reminder(user["id"], True, t, "Europe/Moscow")
            await cb.message.answer(f"🔔 Напоминания включены ежедневно в {t} (Москва).")
        except Exception as exc:
            await cb.message.answer(f"Ошибка: {exc}")
        return
    elif action=="reminder:on":
        db.set_study_reminder(user["id"],True,"19:00",db.get_user_study_timezone(user["id"]))
        await cb.message.answer("🔔 Ежедневные напоминания включены на 19:00."); return
    elif action=="reminder:off":
        db.set_study_reminder(user["id"],False)
        await cb.message.answer("🔕 Ежедневные напоминания выключены."); return
    elif action=="settings":
     await cb.message.answer("⚙️ Уровни по навыкам пересчитываются автоматически по ответам.\nЧасовой пояс уведомлений по умолчанию — Москва (Europe/Moscow).\nИзменить: /reminder 19:00 Europe/Moscow"); return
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
        await cb.answer("На паузе")
        await cb.message.answer("⏸ Занятие поставлено на паузу.\nПрогресс сохранён. Продолжить можно кнопкой «▶️ Продолжить занятие» в главном меню.")
        return
    if action=="finish":
        _new_catalogue_snapshot(session,"completed"); SESSIONS.pop(key,None)
        await cb.answer("Завершено")
        text, kb = tg_main_menu(db.get_or_create_user("tg", cb.from_user.id))
        await cb.message.answer("🏁 Занятие завершено (прогресс зафиксирован).\n\n" + text, reply_markup=kb, parse_mode="HTML")
        return
    if action=="menu":
        _new_catalogue_snapshot(session,"abandoned"); SESSIONS.pop(key,None)
        await cb.answer("В меню")
        text, kb = tg_main_menu(db.get_or_create_user("tg", cb.from_user.id))
        await cb.message.answer("↩️ Возврат в меню (текущее занятие прервано).\n\n" + text, reply_markup=kb, parse_mode="HTML")
        return
    if action in ("repeatbatch", "addbatch", "batchexam"):
        if action == "repeatbatch":
            items=db.get_published_learning_items_by_ids(session.get("batch_ids") or [])
            by_id={int(x["id"]):x for x in items}
            session["queue"]=[by_id[int(x)] for x in session.get("batch_ids") or [] if int(x) in by_id]
            session["mode"]="word" if all(x.get("item_type")=="word" for x in session["queue"]) else "mixed"
            session["batch_complete"]=False
            session["card_stage"]=0
            session["total_answered"]=0
            session["cards_viewed"]=0
        elif action == "addbatch":
            new_items=_new_batch_items(session,session.get("batch_ids") or [])
            if not new_items:
                await cb.answer("Больше новых опубликованных материалов в этом разделе нет",show_alert=True); return
            session["queue"].extend(new_items)
            session.setdefault("batch_ids",[]).extend(int(x["id"]) for x in new_items)
            session["batch_complete"]=False
            session["card_stage"]=0
        else:
            if not _new_begin_batch_exam(session):
                await cb.answer("Не удалось подготовить экзамен по этой пачке",show_alert=True); return
        _new_catalogue_snapshot(session,"active")
        await cb.answer("Готово")
        await _new_tg_show(cb.message.chat.id,cb.from_user.id,key)
        return
    if action in ("nextstage", "donecard", "repeatcard"):
        item=session["queue"][0]
        if int(parts[2]) != int(item["id"]) or session.get("mode") == "exam" or item.get("item_type") not in ("word", "phrase"):
            await cb.answer("Карточка уже изменилась", show_alert=True); return
        if action == "nextstage":
            session["card_stage"] = 1
        elif action == "repeatcard":
            session["card_stage"] = 0
        else:
            session["queue"].pop(0)
            session["cards_viewed"] = int(session.get("cards_viewed") or 0) + 1
            session["card_stage"] = 0
            if not session["queue"]:
                session["batch_complete"] = True
        _new_catalogue_snapshot(session)
        await cb.answer()
        await _new_tg_show(cb.message.chat.id, cb.from_user.id, key)
        return
    if action in ("audio", "audio-word", "audio-example"):
        item=session["queue"][0]
        if session.get("mode") == "exam" or int(parts[2]) != int(item["id"]) or item.get("item_type") not in ("word", "phrase"):
            await cb.answer("Аудио недоступно для этого вопроса", show_alert=True); return
        content = item.get("content") if isinstance(item.get("content"), dict) else {}
        audio_text = str(item.get("title") or "").strip() if action != "audio-example" else str(item.get("example") or content.get("example") or "").strip()
        if not audio_text:
            await cb.answer("Пример отсутствует", show_alert=True); return
        await cb.answer("Готовлю произношение…")
        try:
            audio_path = await asyncio.to_thread(tts.get_audio_path, audio_text, int(item["id"]))
            voice_msg = await tg_bot.send_voice(cb.message.chat.id, FSInputFile(audio_path))
            session.setdefault("last_audio_msg_ids", []).append(voice_msg.message_id)
            session["last_audio_msg_id"] = voice_msg.message_id
        except Exception as exc:
            print(f"[TTS] Telegram on-demand audio failed: {exc}")
            await cb.message.answer("Не удалось подготовить аудио. Попробуй позже.")
        return
    if action=="write":
        item=session["queue"][0]
        if int(parts[2]) != int(item["id"]): await cb.answer("Вопрос устарел"); return
        session["awaiting_text_item_id"]=int(item["id"])
        await cb.answer()
        await cb.message.answer("Напиши перевод по-русски одним сообщением." if item.get("item_type") in ("word","phrase") else "Напиши правильный ответ одним сообщением.")
        return
    item=session["queue"][0]
    try:
        if int(parts[2])!=int(item["id"]): raise ValueError()
        answer=session["answer_options"][int(parts[3])] if action=="answer" else "completed"
    except (IndexError,ValueError):
        await cb.answer("Ответ устарел"); return
    content=item.get("content") if isinstance(item.get("content"),dict) else {}
    expected=str(session.get("current_expected_answer") or content.get("correct_answer") or item.get("translation") or "")
    correct=lesson_engine_answer_is_correct(answer, expected) if action=="answer" else True
    if session.get("mode") == "exam" and not correct:
        session.setdefault("exam_wrong_item_ids", []).append(int(item["id"]))
    skill=skill_for_item(item)
    db.record_learning_item_answer(session["user_id"],item["id"],skill,correct,answer,expected,session.get("session_id"))
    db.refresh_user_skill_level(session["user_id"],skill)
    session["queue"].pop(0); session["total_answered"]+=1; session["correct_count"]+=int(correct); session["exam_mistakes"]+=int(not correct); session["answer_options"]=[]
    if session.get("mode") != "exam" and not session["queue"] and session.get("batch_ids"):
        session["batch_complete"] = True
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
    audio_ids = list(session.get("last_audio_msg_ids") or [])
    if session.get("last_audio_msg_id") and session["last_audio_msg_id"] not in audio_ids:
        audio_ids.append(session["last_audio_msg_id"])
    for audio_id in audio_ids:
        try:
            await tg_bot.delete_message(chat_id, audio_id)
        except Exception:
            pass
    session["last_audio_msg_ids"] = []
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
        if int(study_session.get("awaiting_text_item_id") or 0) != int(item.get("id") or 0):
            study_session["awaiting_text_item_id"] = None
            await message.answer("Этот вопрос уже сменился. Открой актуальный вопрос и отправь ответ ещё раз.")
            return
        answer=(message.text or "").strip()[:4000]
        content=item.get("content") if isinstance(item.get("content"),dict) else {}
        expected=(str(item.get("translation") or "").strip() if item.get("item_type") in ("word", "phrase")
                  else str(study_session.get("current_expected_answer") or content.get("correct_answer") or item.get("translation") or "").strip())
        correct=lesson_engine_answer_is_correct(answer, expected)
        if study_session.get("mode") == "exam" and not correct:
            study_session.setdefault("exam_wrong_item_ids", []).append(int(item["id"]))
        skill=skill_for_item(item)
        db.record_learning_item_answer(study_session["user_id"],item["id"],skill,correct,answer,expected,study_session.get("session_id"))
        db.refresh_user_skill_level(study_session["user_id"],skill)
        study_session["queue"].pop(0); study_session["total_answered"]+=1; study_session["correct_count"]+=int(correct); study_session["exam_mistakes"]+=int(not correct); study_session["awaiting_text_item_id"]=None
        if study_session.get("mode") != "exam" and not study_session["queue"] and study_session.get("batch_ids"):
            study_session["batch_complete"] = True; study_session["current_expected_answer"]=""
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


def vk_message_cb(bot: VkWorkspaceBot, chat_id: str, text: str):
    print(f"[VK] message from {chat_id}: {text[:80]!r}")
    clean_text = (text or "").strip()
    user = db.get_or_create_user("vk", chat_id)
    study_key=f"vk:{chat_id}"
    study_session=SESSIONS.get(study_key)
    if study_session and study_session.get("awaiting_text_item_id") and study_session.get("queue"):
        item=study_session["queue"][0]
        if int(study_session.get("awaiting_text_item_id") or 0) != int(item.get("id") or 0):
            study_session["awaiting_text_item_id"] = None
            bot.send_text(chat_id=chat_id,text="Этот вопрос уже сменился. Открой актуальный вопрос и отправь ответ ещё раз.")
            return
        content=item.get("content") if isinstance(item.get("content"),dict) else {}
        expected=(str(item.get("translation") or "").strip() if item.get("item_type") in ("word", "phrase")
                  else str(study_session.get("current_expected_answer") or content.get("correct_answer") or item.get("translation") or "").strip())
        correct=lesson_engine_answer_is_correct(clean_text, expected)
        if study_session.get("mode") == "exam" and not correct:
            study_session.setdefault("exam_wrong_item_ids", []).append(int(item["id"]))
        skill=skill_for_item(item)
        db.record_learning_item_answer(study_session["user_id"],item["id"],skill,correct,clean_text[:4000],expected,study_session.get("session_id"))
        db.refresh_user_skill_level(study_session["user_id"],skill)
        study_session["queue"].pop(0); study_session["total_answered"]+=1; study_session["correct_count"]+=int(correct); study_session["exam_mistakes"]+=int(not correct); study_session["awaiting_text_item_id"]=None
        if study_session.get("mode") != "exam" and not study_session["queue"] and study_session.get("batch_ids"):
            study_session["batch_complete"] = True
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
        if action in ("repeatbatch", "addbatch", "batchexam"):
            if action == "repeatbatch":
                items=db.get_published_learning_items_by_ids(session.get("batch_ids") or [])
                by_id={int(x["id"]):x for x in items}
                session["queue"]=[by_id[int(x)] for x in session.get("batch_ids") or [] if int(x) in by_id]
                session["mode"]="word" if all(x.get("item_type")=="word" for x in session["queue"]) else "mixed"
                session["batch_complete"]=False
                session["card_stage"]=0
                session["total_answered"]=0
                session["cards_viewed"]=0
            elif action == "addbatch":
                new_items=_new_batch_items(session,session.get("batch_ids") or [])
                if not new_items:
                    bot.answer_callback_query(query_id=query_id,text="Больше новых материалов нет",show_alert=True); return
                session["queue"].extend(new_items)
                session.setdefault("batch_ids",[]).extend(int(x["id"]) for x in new_items)
                session["batch_complete"]=False
                session["card_stage"]=0
            else:
                if not _new_begin_batch_exam(session):
                    bot.answer_callback_query(query_id=query_id,text="Не удалось подготовить экзамен",show_alert=True); return
            _new_catalogue_snapshot(session,"active")
            bot.answer_callback_query(query_id=query_id,text="Готово")
            _new_vk_show(chat_id,s_key)
            return
        if action in ("nextstage", "donecard", "repeatcard"):
            item=session["queue"][0]
            if int(parts[2]) != int(item["id"]) or session.get("mode") == "exam" or item.get("item_type") not in ("word", "phrase"):
                bot.answer_callback_query(query_id=query_id,text="Карточка уже изменилась",show_alert=True); return
            if action == "nextstage":
                session["card_stage"] = 1
            elif action == "repeatcard":
                session["card_stage"] = 0
            else:
                session["queue"].pop(0)
                session["cards_viewed"] = int(session.get("cards_viewed") or 0) + 1
                session["card_stage"] = 0
                if not session["queue"]:
                    session["batch_complete"] = True
            _new_catalogue_snapshot(session)
            bot.answer_callback_query(query_id=query_id,text="Готово")
            _new_vk_show(chat_id,s_key)
            return
        if action in ("audio", "audio-word", "audio-example"):
            item=session["queue"][0]
            if session.get("mode") == "exam" or int(parts[2]) != int(item["id"]) or item.get("item_type") not in ("word", "phrase"):
                bot.answer_callback_query(query_id=query_id,text="Аудио недоступно",show_alert=True); return
            content=item.get("content") if isinstance(item.get("content"),dict) else {}
            audio_text=str(item.get("title") or "").strip() if action != "audio-example" else str(item.get("example") or content.get("example") or "").strip()
            if not audio_text:
                bot.answer_callback_query(query_id=query_id,text="Пример отсутствует",show_alert=True); return
            bot.answer_callback_query(query_id=query_id,text="Готовлю произношение…")
            try:
                audio_path=tts.get_audio_path(audio_text,int(item["id"]))
                response=bot.send_voice(chat_id=chat_id,file_path=audio_path)
                _vk_track_message(session,response)
            except Exception as exc:
                print(f"[TTS] VK on-demand audio failed: {exc}")
                bot.send_text(chat_id=chat_id,text="Не удалось подготовить аудио. Попробуй позже.")
            return
        if action=="write":
            item=session["queue"][0]
            if int(parts[2]) != int(item["id"]): bot.answer_callback_query(query_id=query_id,text="Вопрос устарел"); return
            session["awaiting_text_item_id"]=int(item["id"])
            bot.answer_callback_query(query_id=query_id,text="Отправь ответ сообщением")
            bot.send_text(chat_id=chat_id,text="Напиши перевод по-русски одним сообщением." if item.get("item_type") in ("word","phrase") else "Напиши правильный ответ одним сообщением.")
            return
        item=session["queue"][0]
        try:
            if int(parts[2])!=int(item["id"]): raise ValueError()
            answer=session["answer_options"][int(parts[3])] if action=="answer" else "completed"
        except (IndexError,ValueError):
            bot.answer_callback_query(query_id=query_id,text="Ответ устарел"); return
        content=item.get("content") if isinstance(item.get("content"),dict) else {}
        expected=str(session.get("current_expected_answer") or content.get("correct_answer") or item.get("translation") or "")
        correct=answer.casefold()==expected.casefold() if action=="answer" else True
        if session.get("mode") == "exam" and not correct:
            session.setdefault("exam_wrong_item_ids", []).append(int(item["id"]))
        skill=skill_for_item(item)
        db.record_learning_item_answer(session["user_id"],item["id"],skill,correct,answer,expected,session.get("session_id"))
        db.refresh_user_skill_level(session["user_id"],skill)
        session["queue"].pop(0); session["total_answered"]+=1; session["correct_count"]+=int(correct); session["exam_mistakes"]+=int(not correct); session["answer_options"]=[]
        if session.get("mode") != "exam" and not session["queue"] and session.get("batch_ids"):
            session["batch_complete"] = True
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

    else:
        bot.answer_callback_query(query_id=query_id, text="Неизвестная команда. Открой меню через /start")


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
                    stats = db.get_learning_statistics(user["id"])
                    total_items = len(db.get_all_published_learning_items())
                    due_text = (
                        f"📚 Пора продолжить английский!\n"
                        f"Освоено материалов: {stats['mastered_items']} из {total_items} · в работе над ошибками: {stats['mistakes_items']}\n"
                        f"Откройте /menu и выберите занятие или повторение."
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
    start_sync_worker()
    print("SQLite local database initialized; cloud sync worker started.")
    print("Запуск VK WorkSpace / VK Teams бота в фоновом потоке...")
    vk_thread = threading.Thread(target=run_vk_bot, daemon=True)
    vk_thread.start()

    print("Запуск ежедневных напоминаний...")
    asyncio.create_task(study_reminder_loop())
    print("Запуск Telegram бота...")
    await dp.start_polling(tg_bot)


if __name__ == "__main__":
    asyncio.run(main())
