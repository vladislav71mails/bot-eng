import os
import sys
import json
import random
import asyncio
import threading
import time
import re
from pathlib import Path
from html import escape as html_escape, unescape as html_unescape
from datetime import datetime
from dotenv import load_dotenv

os.environ.setdefault("PYTHONUNBUFFERED", "1")
try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except Exception:
    pass

# Telegram (aiogram 3)
from aiogram import Bot as TgBot, Dispatcher, F
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    ReplyKeyboardMarkup,
    KeyboardButton,
    BotCommand,
    FSInputFile,
    ErrorEvent,
)
from aiogram.filters import Command
from aiogram.client.session.aiohttp import AiohttpSession

from vk_client import VkWorkspaceBot
import db
import ai_tutor
from tts_engine import tts

load_dotenv()

# Dispatcher создаётся до регистрации обработчиков.
dp = Dispatcher()

class LockedMap:
    """Thread-safe mapping for Telegram asyncio and the VK polling thread."""

    def __init__(self):
        self._lock = threading.RLock()
        self._data: dict = {}

    def get(self, key, default=None):
        with self._lock:
            return self._data.get(key, default)

    def pop(self, key, default=None):
        with self._lock:
            return self._data.pop(key, default)

    def __setitem__(self, key, value):
        with self._lock:
            self._data[key] = value

    def __getitem__(self, key):
        with self._lock:
            return self._data[key]

    def __contains__(self, key):
        with self._lock:
            return key in self._data

    def __len__(self):
        with self._lock:
            return len(self._data)


class TutorSessionMap(LockedMap):
    """In-memory AI history with SQLite (+ Supabase outbox) persistence."""

    def __init__(self):
        super().__init__()
        self._meta: dict = {}

    def get(self, key, default=None):
        with self._lock:
            if key in self._data:
                return self._data[key]
        saved = db.get_ai_tutor_session(key)
        if not saved:
            return default
        history = list(saved.get("history") or [])
        with self._lock:
            self._data[key] = history
            self._meta.setdefault(key, {
                "user_id": saved.get("user_id"),
                "mode": saved.get("mode") or "free",
                "dialogue_item_id": saved.get("dialogue_item_id"),
            })
        return history

    def __setitem__(self, key, value):
        history = list(value or [])
        with self._lock:
            self._data[key] = history
            info = dict(self._meta.get(key) or {})
        db.save_ai_tutor_session(
            key,
            history,
            user_id=info.get("user_id"),
            mode=info.get("mode") or "free",
            dialogue_item_id=info.get("dialogue_item_id"),
        )

    def pop(self, key, default=None):
        with self._lock:
            value = self._data.pop(key, default)
            self._meta.pop(key, None)
        db.clear_ai_tutor_session(key)
        return value

    def remember(self, key, *, user_id=None, mode="free", dialogue_item_id=None):
        with self._lock:
            self._meta[key] = {
                "user_id": user_id,
                "mode": mode,
                "dialogue_item_id": dialogue_item_id,
            }

    def meta(self, key) -> dict:
        with self._lock:
            return dict(self._meta.get(key) or {})


SESSIONS = LockedMap()
AI_TUTOR_SESSIONS = TutorSessionMap()


# Unified catalogue is the primary learner experience.
from lesson_engine import select_items, make_choices, skill_for_item, answer_is_correct as lesson_engine_answer_is_correct, BALANCED_SKILLS
from learning_runtime import restore_session, filter_exam_items
from local_store import start_sync_worker, database_diagnostics

REVIEW_QUEUE_MODES = {"due", "mistakes"}


def _queue_empty_message(mode: str) -> str:
    if mode == "due":
        return (
            "⏰ Сейчас нечего повторять: нет карточек, у которых подошёл срок. "
            "Они появятся здесь после занятий."
        )
    if mode == "mistakes":
        return (
            "❌ В работе над ошибками пока пусто. "
            "Сюда попадают карточки после неверных ответов."
        )
    return "Нет опубликованных материалов в этом разделе."


SKILL_NAMES = {
    "vocabulary": "Слова",
    "phrases": "Фразы",
    "grammar": "Грамматика",
    "listening": "Аудирование",
    "speaking": "Разговорная практика",
}


def _skill_label(skill: str) -> str:
    if skill == "other":
        return "Другое"
    return SKILL_NAMES.get(str(skill or ""), str(skill or ""))


def _skill_breakdown(skills: dict) -> str:
    """One line per skill that has answers: «Имя: верно/всего · точность%»."""
    skills = skills if isinstance(skills, dict) else {}
    keys = []
    for key in (*SKILL_NAMES, "other"):
        entry = skills.get(key) or {}
        if int(entry.get("attempts") or 0) > 0:
            keys.append(key)
    for key, entry in skills.items():
        if key in keys:
            continue
        if int((entry or {}).get("attempts") or 0) > 0:
            keys.append(key)
    if not keys:
        return "Пока нет ответов по навыкам."
    lines = []
    for key in keys:
        entry = skills.get(key) or {}
        attempts = int(entry.get("attempts") or 0)
        correct = int(entry.get("correct") or 0)
        accuracy = round(correct * 100 / attempts, 1) if attempts else 0.0
        accuracy_text = str(int(accuracy)) if accuracy == int(accuracy) else str(accuracy)
        lines.append(f"{_skill_label(key)}: {correct}/{attempts} · {accuracy_text}%")
    return "\n".join(lines)


def _format_learning_stats(stats: dict, levels: list, *, html: bool) -> str:
    """Shared statistics screen. Telegram keeps HTML and exam marks; VK stays plain."""
    due = int(stats.get("due_count") or 0)
    skills_body = _skill_breakdown(stats.get("skills"))
    if html:
        summary = (
            f"Ответов: {stats['attempts']} · правильных: {stats['accuracy']}%\n"
            f"К повторению сегодня: {due}\n"
            f"Освоено материалов: {stats['mastered_items']} · в работе над ошибками: {stats['mistakes_items']}"
        )
        level_rows = [
            f"{html_escape(_skill_label(x.get('skill')))}: <b>{html_escape(str(x.get('cefr_level') or ''))}</b>"
            f" · уверенность {round(float(x.get('confidence') or 0))}%"
            for x in levels or []
        ]
        levels_body = "\n".join(level_rows) if level_rows else "Пока нет данных по уровням."
        exam_rows = [
            f"{'✅' if e.get('passed') else '❌'} {html_escape(str(e.get('period') or ''))}: "
            f"{e.get('correct_answers', 0)}/{e.get('total_questions', 0)}"
            for e in stats.get("exams") or []
        ]
        exams_body = "\n".join(exam_rows) if exam_rows else "Экзаменов пока нет."
        return (
            "📊 <b>Статистика обучения</b>\n\n"
            f"{summary}\n\n"
            "<b>Уровни навыков</b>\n"
            f"{levels_body}\n\n"
            "<b>По навыкам</b>\n"
            f"{html_escape(skills_body)}\n\n"
            "<b>Последние экзамены</b>\n"
            f"{exams_body}"
        )
    summary = (
        f"Ответов: {stats['attempts']} · правильных: {stats['accuracy']}%\n"
        f"К повторению сегодня: {due}\n"
        f"Освоено: {stats['mastered_items']} · ошибки: {stats['mistakes_items']}"
    )
    level_rows = [
        f"{_skill_label(x.get('skill'))}: {x.get('cefr_level')} ({round(float(x.get('confidence') or 0))}%)"
        for x in levels or []
    ]
    levels_body = "\n".join(level_rows) if level_rows else "Пока нет данных."
    exam_rows = [
        f"{'PASS' if e.get('passed') else 'FAIL'} {e.get('period')}: "
        f"{e.get('correct_answers', 0)}/{e.get('total_questions', 0)}"
        for e in stats.get("exams") or []
    ]
    exams_body = "\n".join(exam_rows) if exam_rows else "Экзаменов пока нет."
    return (
        "📊 Статистика обучения\n"
        f"{summary}\n\n"
        "Уровни навыков\n"
        f"{levels_body}\n\n"
        "По навыкам\n"
        f"{skills_body}\n\n"
        "Последние экзамены\n"
        f"{exams_body}"
    )


def _select_catalogue_queue(items, user_id, mode):
    """Build a study queue. Due and mistake modes use the matching select_items filter."""
    if not items:
        return []
    levels = db.get_user_skill_levels(user_id)
    if not levels:
        preferred = db.get_preferred_level(user_id)
        if preferred:
            levels = [{"skill": skill, "cefr_level": preferred, "confidence": 40} for skill in BALANCED_SKILLS]
    progress = db.get_user_item_progress(user_id)
    session_type = mode if mode in REVIEW_QUEUE_MODES else "mixed"
    limit = 20 if mode in {"mixed", *REVIEW_QUEUE_MODES} else 12
    return select_items(items, levels, progress, limit, session_type=session_type)


def _new_catalogue_session(user_id, platform, mode, item_type=None, period="all", course_id=None):
    catalogue = db.get_all_published_learning_items(item_type=item_type, course_id=course_id)
    items = catalogue
    if mode == "exam":
        studied_ids = None
        if period != "all":
            timezone_name = db.get_user_study_timezone(user_id)
            studied_ids = db.get_recently_studied_item_ids(user_id, period, timezone_name)
        items = filter_exam_items(items, period, studied=studied_ids)
    else:
        items = _select_catalogue_queue(items, user_id, mode)
    if not items:
        return None
    session = {"user_id":user_id,"platform":platform,"mode":mode,"queue":items,
               "catalogue":catalogue,"seen_cards":set(),
               "total_answered":0,"cards_viewed":0,"correct_count":0,"exam_mistakes":0,"answer_options":[],
               "card_stage":0,"question_index":0,"current_expected_answer":"","answer_options_item_id":None,
               "answer_options_question_index":None,
               "srs_recorded_item_id":None,"card_result":None,
               "batch_ids":[int(x["id"]) for x in items] if mode != "exam" else [],
               "item_type":item_type,"course_id":course_id,"batch_complete":False,
               "exam_wrong_item_ids":[]}
    record = db.start_persistent_learning_session(user_id, platform, mode, session)
    session["session_id"] = record["id"]
    session["exam_period"] = period
    if mode == "exam":
        db.create_exam_attempt(user_id, record["id"], period, _answer_step_total(items))
    return session

def _new_batch_items(session, exclude_ids=None):
    """Select the next published batch while preserving the current topic/course scope."""
    item_type = session.get("item_type")
    course_id = session.get("course_id")
    items = db.get_all_published_learning_items(item_type=item_type, course_id=course_id)
    excluded = {int(x) for x in (exclude_ids or [])}
    items = [x for x in items if int(x["id"]) not in excluded]
    if not items:
        return []
    return _select_catalogue_queue(items, session["user_id"], session.get("mode"))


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
    _clear_card_answer_state(session)
    db.create_exam_attempt(session["user_id"], session["session_id"], "all", _answer_step_total(session["queue"]))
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
    session["total_answered"] = 0
    session["cards_viewed"] = 0
    session["correct_count"] = 0
    session["exam_mistakes"] = 0
    session["exam_wrong_item_ids"] = []
    _clear_card_answer_state(session)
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


_POS_RU = {
    "noun": "существительное", "verb": "глагол", "adverb": "наречие",
    "adjective": "прилагательное", "adj": "прилагательное", "adv": "наречие",
    "pronoun": "местоимение", "preposition": "предлог", "conjunction": "союз",
    "interjection": "междометие", "determiner": "определитель",
    "article": "артикль", "noun / verb": "существительное / глагол",
    "verb / noun": "глагол / существительное",
}


def _catalogue_nav_buttons():
    return [("⏸ Пауза", "catalogue:pause"), ("🏁 Завершить", "catalogue:finish"), ("↩️ Меню", "catalogue:menu")]


def _clear_card_answer_state(session):
    """Drop answer buttons and the one-shot SRS guard when the card changes."""
    session["answer_options"] = []
    session["answer_options_item_id"] = None
    session["answer_options_question_index"] = None
    session["current_expected_answer"] = ""
    session["srs_recorded_item_id"] = None
    session["card_result"] = None
    session["card_stage"] = 0
    session["question_index"] = 0


def _card_stage(session) -> int:
    try:
        return 1 if int(session.get("card_stage") or 0) == 1 else 0
    except (TypeError, ValueError):
        return 0


def _srs_already_recorded(session, item_id) -> bool:
    recorded = session.get("srs_recorded_item_id")
    if recorded is None:
        return False
    try:
        return int(recorded) == int(item_id)
    except (TypeError, ValueError):
        return False


def _record_srs_once(session, item, correct, answer, expected, metadata=None) -> bool:
    """Append one SRS event per card. A repeated attempt on the same card is ignored."""
    if _srs_already_recorded(session, item.get("id")):
        return False
    skill = skill_for_item(item)
    db.record_learning_item_answer(
        session["user_id"],
        item["id"],
        skill,
        bool(correct),
        str(answer or ""),
        str(expected or ""),
        session.get("session_id"),
        metadata=metadata if isinstance(metadata, dict) else {"source": "answer", "graded": True},
    )
    db.refresh_user_skill_level(session["user_id"], skill)
    session["srs_recorded_item_id"] = int(item["id"])
    return True


def _commit_button_answer(session, item, correct, answer, expected, metadata=None) -> bool:
    if _srs_already_recorded(session, item.get("id")):
        return False
    if session.get("mode") == "exam" and not correct:
        session.setdefault("exam_wrong_item_ids", []).append(int(item["id"]))
    _record_srs_once(
        session, item, correct, answer, expected,
        metadata=metadata if isinstance(metadata, dict) else {"source": "answer", "graded": True},
    )
    session["total_answered"] = int(session.get("total_answered") or 0) + 1
    session["correct_count"] = int(session.get("correct_count") or 0) + int(bool(correct))
    session["exam_mistakes"] = int(session.get("exam_mistakes") or 0) + int(not correct)
    return True


def _leave_card(session):
    session["queue"].pop(0)
    _clear_card_answer_state(session)
    if session.get("mode") != "exam" and not session["queue"] and session.get("batch_ids"):
        session["batch_complete"] = True


def _complete_recall_card(session) -> bool:
    """Advance a study card. Grade it only when the learner has not already answered."""
    item = session["queue"][0]
    recorded = False
    if not _srs_already_recorded(session, item.get("id")):
        expected = str(session.get("current_expected_answer") or item.get("translation") or "")
        recorded = _record_srs_once(
            session, item, True, "revealed", expected,
            metadata={"source": "donecard", "graded": False},
        )
    session["queue"].pop(0)
    session["cards_viewed"] = int(session.get("cards_viewed") or 0) + 1
    _clear_card_answer_state(session)
    if not session["queue"]:
        session["batch_complete"] = True
    return recorded


def _alert_text(text: str, limit: int = 200) -> str:
    value = str(text or "").strip()
    if len(value) <= limit:
        return value
    return value[:limit - 1].rstrip() + "…"


def _item_questions(item) -> list[dict]:
    """Questions asked one after another for a dialogue, listening clip, or grammar item."""
    content = item.get("content") if isinstance(item.get("content"), dict) else {}
    kind = item.get("item_type")
    if kind == "dialogue":
        raw = content.get("comprehension_questions") or content.get("questions") or []
    elif kind == "listening":
        raw = content.get("questions") or content.get("comprehension_questions") or []
    elif kind == "grammar":
        raw = content.get("practice") or content.get("questions") or []
    else:
        return []
    if not isinstance(raw, list):
        return []
    return [question for question in raw if isinstance(question, dict)]


def _question_index(session, count: int | None = None) -> int:
    try:
        index = int(session.get("question_index") or 0)
    except (TypeError, ValueError):
        index = 0
    if index < 0:
        index = 0
    if count is None:
        return index
    if count <= 0:
        return 0
    if index >= count:
        return count - 1
    return index


def _current_question(session, item) -> dict:
    questions = _item_questions(item)
    if not questions:
        return {}
    return questions[_question_index(session, len(questions))]


def _answer_step_count(item) -> int:
    """One graded step per question. Items without a question list still count as one step."""
    if item.get("item_type") in ("dialogue", "listening", "grammar"):
        return max(1, len(_item_questions(item)))
    return 1


def _answer_step_total(items) -> int:
    return sum(_answer_step_count(item) for item in items or [])


def _remaining_answer_steps(session) -> int:
    queue = session.get("queue") or []
    remaining = 0
    for offset, queued in enumerate(queue):
        steps = _answer_step_count(queued)
        if offset == 0:
            remaining += steps - _question_index(session, steps)
        else:
            remaining += steps
    return remaining


def _advance_question(session, item) -> bool:
    """Move to the next question on this item. The queue stays until the last one."""
    questions = _item_questions(item)
    if len(questions) < 2:
        return False
    index = _question_index(session, len(questions))
    if index + 1 >= len(questions):
        return False
    next_index = index + 1
    _clear_card_answer_state(session)
    session["question_index"] = next_index
    return True


def _ensure_current_question(session, item, parts):
    """Reject a button that belongs to another item or an earlier question.

    Answer callbacks are catalogue:answer:<item>:<question>:<option>, with a
    legacy catalogue:answer:<item>:<option> form accepted only on question 0.
    """
    if len(parts) < 3 or int(parts[2]) != int(item["id"]):
        raise ValueError("stale")
    current = _question_index(session, max(1, len(_item_questions(item))))
    action = parts[1] if len(parts) > 1 else ""
    if action == "answer" and len(parts) >= 5:
        if int(parts[3]) != current:
            raise ValueError("stale")
        return int(parts[4])
    if action == "answer":
        if current != 0 or len(parts) < 4:
            raise ValueError("stale")
        return int(parts[3])
    if len(parts) >= 4:
        if int(parts[3]) != current:
            raise ValueError("stale")
    elif current != 0:
        raise ValueError("stale")
    return None


def _brief_explanation(item, question=None) -> str:
    content = item.get("content") if isinstance(item.get("content"), dict) else {}
    if not isinstance(question, dict):
        question = {}
    for value in (
        question.get("explanation"),
        question.get("comment"),
        content.get("explanation"),
        content.get("meaning_note"),
        content.get("usage_note"),
    ):
        text = str(value or "").strip()
        if text:
            return text
    return ""


def _wrong_answer_feedback(item, expected, question=None) -> str:
    lines = ["❌ Неверно."]
    shown = str(expected or "").strip() or str(item.get("translation") or "").strip()
    if shown:
        lines.append(f"Правильный ответ: {shown}")
    explanation = _brief_explanation(item, question)
    if explanation:
        lines.append(explanation)
    return "\n".join(lines)


def _expected_answer(session, item) -> str:
    """Grade words and phrases against their translation, never a stale generated key."""
    content = item.get("content") if isinstance(item.get("content"), dict) else {}
    if item.get("item_type") in ("word", "phrase"):
        return str(item.get("translation") or session.get("current_expected_answer") or "").strip()
    question = _current_question(session, item)
    return str(
        question.get("correct_answer")
        or session.get("current_expected_answer")
        or content.get("correct_answer")
        or item.get("translation")
        or ""
    ).strip()


def _apply_learner_answer(session, item, answer, *, source: str = "answer") -> dict:
    """Check one answer the same way for Telegram and VK, record it once, and build feedback.

    Slash, semicolon and pipe list accepted variants. The letter ё matches е.
    Callers decide whether the card stays open or advances.
    """
    question = _current_question(session, item)
    expected = _expected_answer(session, item)
    submitted = str(answer or "").strip()[:4000]
    correct = lesson_engine_answer_is_correct(submitted, expected)
    recorded = _commit_button_answer(
        session, item, correct, submitted, expected,
        metadata={"source": source, "graded": True, "question_index": _question_index(session)},
    )
    feedback = "" if correct else _wrong_answer_feedback(item, expected, question)
    return {
        "correct": correct,
        "expected": expected,
        "feedback": feedback,
        "recorded": recorded,
        "notice": "✅ Ответ принят." if correct else feedback,
    }


def _accept_text_answer(session, answer: str) -> dict:
    """Grade a typed answer. Telegram and VK both use this.

    A multi-question item stays open until its last question is answered.
    """
    item = session["queue"][0]
    result = _apply_learner_answer(session, item, answer, source="text")
    session["awaiting_text_item_id"] = None
    if not _advance_question(session, item):
        _leave_card(session)
    return result


def _stable_answer_choices(session, item, expected, raw_choices, *, is_exam: bool) -> list[str]:
    """Reuse saved options so an old message and a restored session stay aligned."""
    item_id = int(item["id"])
    expected_text = str(expected or "")
    current_question = _question_index(session, max(1, len(_item_questions(item))))
    try:
        saved_for = int(session.get("answer_options_item_id"))
    except (TypeError, ValueError):
        saved_for = None
    try:
        saved_question = int(session.get("answer_options_question_index"))
    except (TypeError, ValueError):
        saved_question = 0
    saved = session.get("answer_options")
    if (
        saved_for == item_id
        and saved_question == current_question
        and str(session.get("current_expected_answer") or "") == expected_text
        and isinstance(saved, list)
    ):
        return [str(value) for value in saved]
    choices = list(raw_choices) if isinstance(raw_choices, list) else []
    if not choices or is_exam:
        choices = make_choices(item, session.get("catalogue") or [item])
    choices = list(dict.fromkeys(str(value).strip() for value in choices if str(value).strip()))
    if expected_text and expected_text not in choices:
        choices.append(expected_text)
    if len(choices) < 2:
        choices = []
    random.shuffle(choices)
    session["answer_options"] = choices
    session["answer_options_item_id"] = item_id
    session["answer_options_question_index"] = current_question
    session["current_expected_answer"] = expected_text
    return choices


def _study_word_details(item, content) -> dict:
    pos_raw = str(content.get("part_of_speech") or content.get("pos") or "").strip().lower()
    pos = " / ".join(_POS_RU.get(part.strip(), part.strip()) for part in pos_raw.split("/")) if pos_raw else ""
    return {
        "translation": str(item.get("translation") or "").strip(),
        "pos": pos,
        "pronunciation": str(content.get("pronunciation_ru") or "").strip(),
        "ipa": str(content.get("pronunciation_ipa") or content.get("ipa") or "").strip(),
        "explanation": str(content.get("explanation") or content.get("meaning_note") or "").strip(),
        "example": str(item.get("example") or content.get("example") or "").strip(),
        "example_translation": str(item.get("example_translation") or content.get("example_translation") or "").strip(),
        "example_pronunciation": str(content.get("example_pronunciation_ru") or "").strip(),
        "usage": str(content.get("usage_note") or "").strip(),
    }


def _render_study_word_card(session, item, content, title, text):
    """Two-step recall for words and phrases outside an exam."""
    details = _study_word_details(item, content)
    raw_choices = content.get("options") if isinstance(content.get("options"), list) else None
    choices = _stable_answer_choices(session, item, details["translation"], raw_choices, is_exam=False)
    stage = _card_stage(session)
    text += f"\n\n{title}"
    if details["pronunciation"]:
        text += f"\n🔤 {details['pronunciation']}"
    else:
        text += "\n⚠️ Транскрипция не добавлена."
    if details["ipa"]:
        text += f"\nIPA: {details['ipa']}"
    if details["pos"]:
        text += f"\nЧасть речи: {details['pos']}"
    buttons = [
        ("🔊 Слово", f"catalogue:audio-word:{item['id']}"),
        ("🔊 Пример", f"catalogue:audio-example:{item['id']}"),
    ]
    if stage == 0:
        text += "\n\nВспомни перевод."
        if choices:
            buttons += [(_choice_button_text(value), f"catalogue:answer:{item['id']}:{index}") for index, value in enumerate(choices[:8])]
        else:
            buttons.append(("👁 Проверить", f"catalogue:nextstage:{item['id']}"))
    else:
        if session.get("card_result") == "incorrect":
            text += "\n\n❌ Неверно."
            if details["translation"]:
                text += f"\nПравильный ответ: {details['translation']}"
        elif session.get("card_result") == "correct":
            text += "\n\n✅ Верно."
        if details["translation"]:
            text += f"\n\nПеревод: {details['translation']}"
        if details["explanation"]:
            text += f"\n\n💡 {details['explanation']}"
        if details["example"]:
            text += f"\n\n💬 {details['example']}"
            if details["example_pronunciation"]:
                text += f"\n🔤 {details['example_pronunciation']}"
            else:
                text += "\n⚠️ Транскрипция примера не добавлена."
        if details["example_translation"]:
            text += f"\n{details['example_translation']}"
        if details["usage"]:
            text += f"\n\nℹ️ {details['usage']}"
        buttons += [
            ("🔁 Ещё раз", f"catalogue:repeatcard:{item['id']}"),
            ("➡️ Дальше", f"catalogue:donecard:{item['id']}"),
        ]
    buttons += _catalogue_nav_buttons()
    return text, buttons


def _catalogue_answer_action(session, action, parts) -> dict:
    """Grade an answer button. Unknown actions do not write a correct SRS event."""
    item = session["queue"][0]
    if action == "done":
        _ensure_current_question(session, item, parts)
        expected = str(session.get("current_expected_answer") or "")
        _commit_button_answer(
            session, item, True, "completed", expected,
            metadata={"source": "done", "graded": False},
        )
        if not _advance_question(session, item):
            _leave_card(session)
        return {"status": "advance", "correct": True, "feedback": "", "notice": "✅ Ответ принят."}
    if action != "answer":
        return {"status": "unknown", "correct": False, "feedback": "", "notice": ""}
    option_index = _ensure_current_question(session, item, parts)
    options = session.get("answer_options") or []
    answer = options[option_index]
    graded = _apply_learner_answer(session, item, answer, source="answer")
    recall = session.get("mode") != "exam" and item.get("item_type") in ("word", "phrase")
    if recall:
        session["card_stage"] = 1
        session["card_result"] = "correct" if graded["correct"] else "incorrect"
        return {"status": "recall", **graded}
    if not _advance_question(session, item):
        _leave_card(session)
    return {"status": "advance", **graded}


def _new_catalogue_render(session):
    item = session["queue"][0]
    kind = item.get("item_type")
    content = item.get("content") if isinstance(item.get("content"), dict) else {}
    title = html_escape(str(item.get("title") or ""), quote=False)
    body = html_escape(str(item.get("body") or ""), quote=False)
    is_exam = session.get("mode") == "exam"
    answered = max(0, int(session.get('total_answered') or 0)) if is_exam else max(0, int(session.get('cards_viewed') or 0))
    remaining_including_current = _remaining_answer_steps(session) if is_exam else len(session.get('queue') or [])
    session_total = answered + remaining_including_current
    current_position = answered + 1
    remaining_after_current = max(0, remaining_including_current - 1)
    text = (
        f"📚 {current_position}/{session_total}  ·  {item.get('level', 'A1')}  ·  {kind}\n"
        f"━━━━━━━━━━━━\n"
    )

    if not is_exam and kind in ("word", "phrase"):
        return _render_study_word_card(session, item, content, title, text)

    if kind == "dialogue":
        text += f"<b>{title}</b>\n"
        lines = content.get("lines") if isinstance(content.get("lines"), list) else []
        for line in lines[:30]:
            if isinstance(line, dict):
                speaker = html_escape(str(line.get("speaker") or ""), quote=False)
                utterance = html_escape(str(line.get("text") or ""), quote=False)
                text += f"\n<b>{speaker}:</b> {utterance}"
    elif kind == "listening":
        text += f"<b>{title}</b>\n\n{body or 'Прослушай материал и ответь на вопрос.'}"
        if item.get("audio_url"):
            text += "\n\n🎧 Слушай запись ниже."
        else:
            transcript = str(content.get("transcript") or "").strip()
            if transcript:
                text += "\n\n<b>Текст для чтения (аудио не прикреплено):</b>\n" + html_escape(transcript, quote=False)
    elif kind == "grammar":
        text += f"<b>{title}</b>\n\n{body}"
        rule = str(content.get("rule") or "").strip()
        if rule and rule not in body:
            text += "\n\n" + html_escape(rule, quote=False)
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

    questions = _item_questions(item) if kind in ("dialogue", "listening", "grammar") else []
    question = _current_question(session, item) if questions else {}
    if len(questions) > 1:
        number = _question_index(session, len(questions)) + 1
        text += f"\n\nВопрос {number} из {len(questions)}"
    if kind in ("dialogue", "listening", "grammar"):
        prompt = str(question.get("question") or "").strip()
    else:
        prompt = "" if is_exam else str(content.get("question") or content.get("prompt") or "").strip()
    if prompt:
        text += f"\n\n❓ {html_escape(prompt, quote=False)}"
    # Vocabulary exams must always grade against this exact item's translation.
    # A stale/generated content.correct_answer must never override a word's translation.
    if kind in ("word", "phrase"):
        expected = str(item.get("translation") or "").strip()
    else:
        expected = str(question.get("correct_answer") or content.get("correct_answer") or item.get("translation") or "").strip()
    # Всегда генерируем варианты (и в экзамене тоже), чтобы не писать текст вручную.
    # A restored session keeps the same option order, so old callback indexes stay valid.
    raw_choices = question.get("options") if isinstance(question.get("options"), list) else content.get("options")
    choices = _stable_answer_choices(session, item, expected, raw_choices, is_exam=is_exam)
    question_index = _question_index(session, len(questions)) if questions else 0
    if kind in ("dialogue", "listening", "grammar"):
        buttons = [(_choice_button_text(value), f"catalogue:answer:{item['id']}:{question_index}:{i}") for i, value in enumerate(choices[:8])]
        if kind == "listening" and item.get("audio_url"):
            buttons.insert(0, ("🔁 Повторить аудио", f"catalogue:replay-audio:{item['id']}"))
        if kind == "dialogue":
            buttons.insert(0, ("🔊 Озвучить диалог", f"catalogue:audio-dialogue:{item['id']}"))
        if not choices:
            if expected:
                buttons.append(("✍️ Ответить сообщением", f"catalogue:write:{item['id']}:{question_index}"))
            else:
                buttons.append(("Отметить как изученное ✓", f"catalogue:done:{item['id']}:{question_index}"))
    else:
        buttons = [(_choice_button_text(value), f"catalogue:answer:{item['id']}:{i}") for i, value in enumerate(choices[:8])]
        if not is_exam and kind in ("word", "phrase"):
            buttons.insert(0, ("🔊 Прослушать произношение", f"catalogue:audio:{item['id']}"))
        if not choices:
            if expected:
                buttons.append(("✍️ Ответить сообщением", f"catalogue:write:{item['id']}"))
            else:
                buttons.append(("Отметить как изученное ✓", f"catalogue:done:{item['id']}"))
    buttons += [("⏸ Пауза", "catalogue:pause"), ("🏁 Завершить", "catalogue:finish"), ("↩️ Меню", "catalogue:menu")]
    return text, buttons

def _choice_button_text(value) -> str:
    """Keep the full option. Telegram buttons allow 64 bytes; only then trim by bytes."""
    text = str(value or "").strip()
    encoded = text.encode("utf-8")
    if len(encoded) <= 64:
        return text
    return encoded[:64].decode("utf-8", errors="ignore").rstrip()


def _new_plain_text(text):
    """Convert generated HTML-style formatting into consistent plain text for both chat platforms."""
    return html_unescape(re.sub(r"<[^>]*>", "", str(text or "")))


def _new_catalogue_snapshot(session,status=None):
    if session and session.get("session_id"):
        db.save_learning_session_snapshot(session,status)


# Same filename allowlist as web_admin.local_clip_name. Clips are files the admin uploaded.
_CLIP_NAME = re.compile(r"^[0-9a-f]{32}\.(mp3|m4a|ogg|opus|wav|webm|mp4|aac)$")
_CLIPS_DIR = Path(__file__).resolve().parent / "media" / "clips"


def _clip_file(audio_url):
    url = str(audio_url or "").strip()
    prefix = "/media/clips/"
    if not url.startswith(prefix):
        return None
    name = url[len(prefix):]
    if not _CLIP_NAME.fullmatch(name):
        return None
    root = _CLIPS_DIR.resolve()
    path = (root / name).resolve()
    if path.parent != root or not path.is_file():
        return None
    return path


async def _tg_send_listening_clip(chat_id, session):
    item = (session.get("queue") or [None])[0]
    if not isinstance(item, dict) or item.get("item_type") != "listening":
        return
    url = str(item.get("audio_url") or "").strip()
    path = _clip_file(url)
    try:
        if path is not None:
            ext = path.suffix.lower()
            media = FSInputFile(path)
            if ext in {".ogg", ".opus"}:
                sent = await tg_bot.send_voice(chat_id, media)
            elif ext in {".mp4", ".webm"}:
                sent = await tg_bot.send_video(chat_id, media)
            else:
                sent = await tg_bot.send_audio(chat_id, media)
        elif url.startswith(("http://", "https://")):
            sent = await tg_bot.send_audio(chat_id, url)
        else:
            return
        session.setdefault("last_audio_msg_ids", []).append(sent.message_id)
        session["last_audio_msg_id"] = sent.message_id
    except Exception as exc:
        print(f"[Study] Listening clip was not sent: {exc}")


def _vk_send_listening_clip(chat_id, session):
    item = (session.get("queue") or [None])[0]
    if not isinstance(item, dict) or item.get("item_type") != "listening":
        return
    url = str(item.get("audio_url") or "").strip()
    path = _clip_file(url)
    try:
        if path is not None:
            if path.suffix.lower() in {".ogg", ".opus"}:
                response = vk_bot.send_voice(chat_id, str(path))
            else:
                response = vk_bot.send_file(chat_id, str(path))
        elif url.startswith(("http://", "https://")):
            response = vk_bot.send_text(chat_id, "Аудио: " + url)
        else:
            return
        _vk_track_message(session, response)
    except Exception as exc:
        print(f"[VK] Listening clip was not sent: {exc}")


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
        await asyncio.to_thread(_new_catalogue_snapshot, session, "active")
        return
    if session and not session["queue"] and session.get("mode") == "exam":
        await asyncio.to_thread(_new_catalogue_snapshot, session, "completed")
        attempt=await asyncio.to_thread(db.complete_exam_attempt, session["session_id"], session.get("correct_count",0), session.get("exam_mistakes",0))
        if attempt and session.get("exam_wrong_item_ids") and _new_prepare_exam_retry(session):
            await tg_bot.send_message(chat_id, "Экзамен пройден, но ошибки остались. Вернул эти слова на повторение." if attempt.get("passed") else "Экзамен не пройден. Ошибочные слова вернул в обучение — повторим их карточками.")
            await _new_tg_show(chat_id,user_id,key)
            return
    if not session or not session["queue"]:
        if session: await asyncio.to_thread(_new_catalogue_snapshot, session, "completed")
        SESSIONS.pop(key,None)
        text,kb=tg_main_menu(await asyncio.to_thread(db.get_or_create_user, "tg", user_id))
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
    kb=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t,callback_data=c)] for t,c in buttons])
    await asyncio.to_thread(_new_catalogue_snapshot, session)
    previous_card_id = session.get("last_msg_id")
    card_ready = False
    if previous_card_id:
        try:
            await tg_bot.edit_message_text(text=text, chat_id=chat_id, message_id=previous_card_id, reply_markup=kb, parse_mode="HTML")
            card_ready = True
        except Exception as exc:
            if "message is not modified" in str(exc).lower():
                card_ready = True
            else:
                print(f"[Study] Telegram card edit failed, sending replacement: {exc}")
                try:
                    await tg_bot.delete_message(chat_id, previous_card_id)
                except Exception:
                    pass
    if not card_ready:
        sent = await tg_bot.send_message(chat_id,text,reply_markup=kb,parse_mode="HTML")
        session["last_msg_id"] = sent.message_id
    await _tg_send_listening_clip(chat_id, session)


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
    _vk_send_listening_clip(chat_id, session)


@dp.callback_query(F.data.startswith("learn:"))
async def tg_new_learning_menu(cb: CallbackQuery):
    action=cb.data.split(":",1)[1]; user=await asyncio.to_thread(db.get_or_create_user, "tg", cb.from_user.id); key=f"tg:{cb.from_user.id}"
    await cb.answer()
    if action=="courses":
        courses=db.get_published_learning_courses()
        if not courses:
            info = database_diagnostics()
            print("[CATALOGUE][tg] no published courses "
                  f"path={info['path']} size={info['size_bytes']} "
                  f"published_courses={info['published_courses']} "
                  f"courses_by_status={info.get('courses_by_status', {})}", flush=True)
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
        session=await asyncio.to_thread(_new_catalogue_resume, user["id"], "tg")
        if not session: await cb.message.answer("Нет сохранённого занятия для продолжения."); return
    elif action=="stats":
        levels=await asyncio.to_thread(db.get_user_skill_levels, user["id"]); stats=await asyncio.to_thread(db.get_learning_statistics, user["id"])
        await cb.message.answer(_format_learning_stats(stats, levels, html=True), parse_mode="HTML"); return
    elif action=="talk":
        if ai_tutor.get_settings()["enabled"]: AI_TUTOR_SESSIONS[key]=[]; await cb.message.answer("🗣 Диалог начат. Пиши по-английски; /stop_talk — выход.")
        else: await cb.message.answer("Включи локального AI-собеседника в веб-панели.")
        return
    elif action=="reminders":
        text, kb = tg_reminder_view(user)
        await cb.message.answer(text, reply_markup=kb, parse_mode="HTML"); return
    elif action.startswith("reminder:time:") or action=="reminder:on":
        chosen = "19:00" if action=="reminder:on" else action.split(":", 2)[2]
        already = bool(user.get("study_reminder_enabled")) and str(user.get("study_reminder_time") or "") == chosen
        if already:
            return
        try:
            await asyncio.to_thread(db.set_study_reminder, user["id"], True, chosen, db.DEFAULT_STUDY_TIMEZONE)
        except Exception as exc:
            await cb.message.answer(f"Ошибка: {exc}")
            return
        user = await asyncio.to_thread(db.get_or_create_user, "tg", cb.from_user.id)
        text, kb = tg_reminder_view(user)
        await _tg_edit_or_send(cb.message, text, kb)
        return
    elif action=="reminder:off":
        if not user.get("study_reminder_enabled"):
            return
        await asyncio.to_thread(db.set_study_reminder, user["id"], False)
        user = await asyncio.to_thread(db.get_or_create_user, "tg", cb.from_user.id)
        text, kb = tg_reminder_view(user)
        await _tg_edit_or_send(cb.message, text, kb)
        return
    elif action=="settings":
        await cb.message.answer(tg_settings_text(user), parse_mode="HTML"); return
    else:
        course_id = int(action.split(":",1)[1]) if action.startswith("course:") else None
        mode="exam" if action.startswith("exam:") else ("mixed" if course_id is not None else action)
        period=action.split(":",1)[1] if action.startswith("exam:") else "all"
        item_type=None if mode in ("mixed","exam", *REVIEW_QUEUE_MODES) or course_id is not None else mode
        try: session=await asyncio.to_thread(_new_catalogue_session,user["id"],"tg",mode,item_type,period,course_id)
        except Exception as exc: await cb.message.answer(f"Ошибка каталога: {exc}. Примени миграции каталога и прогресса."); return
        if not session:
            info = database_diagnostics()
            print("[CATALOGUE][tg] empty learning selection "
                  f"mode={mode} item_type={item_type} course_id={course_id} "
                  f"path={info['path']} size={info['size_bytes']} "
                  f"published_items={info['published_items']} "
                  f"by_type={info['published_items_by_type']} "
                  f"items_by_status={info.get('items_by_status', {})}", flush=True)
            if mode in REVIEW_QUEUE_MODES:
                text, kb = tg_main_menu(user)
                await cb.message.answer(_queue_empty_message(mode) + "\n\n" + text, reply_markup=kb, parse_mode="HTML")
            else:
                await cb.message.answer("Нет опубликованных материалов в этом разделе.")
            return
    SESSIONS[key]=session
    await _new_tg_show(cb.message.chat.id,cb.from_user.id,key)

@dp.callback_query(F.data.startswith("catalogue:"))
async def tg_new_catalogue_action(cb: CallbackQuery):
    key=f"tg:{cb.from_user.id}"; session=SESSIONS.get(key)
    if not session: await cb.answer("Нет активного занятия"); return
    parts=cb.data.split(":"); action=parts[1]
    if action=="pause":
        await asyncio.to_thread(_new_catalogue_snapshot, session, "paused"); SESSIONS.pop(key,None)
        await cb.answer("На паузе")
        await cb.message.answer("⏸ Занятие поставлено на паузу.\nПрогресс сохранён. Продолжить можно кнопкой «▶️ Продолжить занятие» в главном меню.")
        return
    if action=="finish":
        await asyncio.to_thread(_new_catalogue_snapshot, session, "completed"); SESSIONS.pop(key,None)
        await cb.answer("Завершено")
        text, kb = tg_main_menu(await asyncio.to_thread(db.get_or_create_user, "tg", cb.from_user.id))
        await cb.message.answer("🏁 Занятие завершено (прогресс зафиксирован).\n\n" + text, reply_markup=kb, parse_mode="HTML")
        return
    if action=="menu":
        await asyncio.to_thread(_new_catalogue_snapshot, session, "abandoned"); SESSIONS.pop(key,None)
        await cb.answer("В меню")
        text, kb = tg_main_menu(await asyncio.to_thread(db.get_or_create_user, "tg", cb.from_user.id))
        await cb.message.answer("↩️ Возврат в меню (текущее занятие прервано).\n\n" + text, reply_markup=kb, parse_mode="HTML")
        return
    if action in ("repeatbatch", "addbatch", "batchexam"):
        if action == "repeatbatch":
            items=db.get_published_learning_items_by_ids(session.get("batch_ids") or [])
            by_id={int(x["id"]):x for x in items}
            session["queue"]=[by_id[int(x)] for x in session.get("batch_ids") or [] if int(x) in by_id]
            session["mode"]="word" if all(x.get("item_type")=="word" for x in session["queue"]) else "mixed"
            session["batch_complete"]=False
            _clear_card_answer_state(session)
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
        await asyncio.to_thread(_new_catalogue_snapshot, session, "active")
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
            await asyncio.to_thread(_complete_recall_card, session)
        await asyncio.to_thread(_new_catalogue_snapshot, session)
        await cb.answer()
        await _new_tg_show(cb.message.chat.id, cb.from_user.id, key)
        return
    if action == "replay-audio":
        item=session["queue"][0]
        if item.get("item_type") != "listening" or int(parts[2]) != int(item["id"]):
            await cb.answer("Аудио недоступно", show_alert=True); return
        await cb.answer("Повторяю запись…")
        await _tg_send_listening_clip(cb.message.chat.id, session)
        return
    if action == "audio-dialogue":
        item=session["queue"][0]
        if item.get("item_type") != "dialogue" or int(parts[2]) != int(item["id"]):
            await cb.answer("Озвучка недоступна", show_alert=True); return
        speech = _dialogue_speech(item)
        if not speech:
            await cb.answer("В диалоге нет реплик", show_alert=True); return
        await cb.answer("Готовлю озвучку…")
        try:
            audio_path = await asyncio.to_thread(tts.get_audio_path, speech, int(item["id"]))
            voice_msg = await tg_bot.send_voice(cb.message.chat.id, FSInputFile(audio_path))
            session.setdefault("last_audio_msg_ids", []).append(voice_msg.message_id)
            session["last_audio_msg_id"] = voice_msg.message_id
        except Exception as exc:
            print(f"[TTS] Telegram dialogue audio failed: {exc}")
            await cb.message.answer("Не удалось озвучить диалог. Попробуй позже.")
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
        try:
            _ensure_current_question(session, item, parts)
        except (IndexError, ValueError):
            await cb.answer("Вопрос устарел"); return
        session["awaiting_text_item_id"]=int(item["id"])
        await cb.answer()
        await cb.message.answer("Напиши перевод по-русски одним сообщением." if item.get("item_type") in ("word","phrase") else "Напиши правильный ответ одним сообщением.")
        return
    try:
        result = await asyncio.to_thread(lambda: _catalogue_answer_action(session, action, parts))
    except (IndexError, ValueError):
        await cb.answer("Ответ устарел"); return
    if result["status"] == "unknown":
        await cb.answer("Неизвестное действие"); return
    await asyncio.to_thread(_new_catalogue_snapshot, session)
    if result["status"] == "recall":
        if result["correct"]:
            await cb.answer("Верно")
        else:
            await cb.answer(_alert_text(result["feedback"]), show_alert=True)
        await _new_tg_show(cb.message.chat.id, cb.from_user.id, key)
        return
    if result["feedback"]:
        await cb.answer()
        try:
            await cb.message.edit_text(result["feedback"], reply_markup=InlineKeyboardMarkup(inline_keyboard=[]))
        except Exception:
            await cb.message.answer(result["feedback"])
        # Keep this message. The next card is sent below it.
        session["last_msg_id"] = None
    else:
        await cb.answer("Верно")
    await _new_tg_show(cb.message.chat.id, cb.from_user.id, key)



# ==========================================
# 1. TELEGRAM HANDLERS (AIOGRAM 3)
# ==========================================
def _telegram_session() -> AiohttpSession:
    proxy = (
        os.getenv("TELEGRAM_PROXY")
        or os.getenv("HTTPS_PROXY")
        or os.getenv("HTTP_PROXY")
        or ""
    ).strip() or None
    kwargs = {"timeout": 60.0}
    if proxy:
        kwargs["proxy"] = proxy
        print("[TG] Using proxy for api.telegram.org", flush=True)
    return AiohttpSession(**kwargs)


tg_bot = TgBot(token=os.getenv("TG_BOT_TOKEN"), session=_telegram_session())


def tg_launch_keyboard() -> ReplyKeyboardMarkup:
    """Buttons that stay above the input, so opening the chat does not require typing."""
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="▶️ Занятие"), KeyboardButton(text="📋 Меню")],
            [KeyboardButton(text="🔤 Слова"), KeyboardButton(text="💬 Фразы")],
            [KeyboardButton(text="🎧 Аудирование"), KeyboardButton(text="📖 Грамматика")],
            [KeyboardButton(text="⏰ Повторить к сроку"), KeyboardButton(text="❌ Только ошибки")],
            [KeyboardButton(text="🔔 Уведомления"), KeyboardButton(text="⚙️ Настройки")],
        ],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Кнопки внизу запускают бота",
    )


TG_LAUNCH_ACTIONS = {
    "▶️ Занятие": "mixed",
    "📋 Меню": "menu",
    "🔤 Слова": "word",
    "💬 Фразы": "phrase",
    "🎧 Аудирование": "listening",
    "📖 Грамматика": "grammar",
    "⏰ Повторить к сроку": "due",
    "❌ Только ошибки": "mistakes",
    "🔔 Уведомления": "reminders",
    "⚙️ Настройки": "settings",
}


def tg_reminder_view(user: dict) -> tuple[str, InlineKeyboardMarkup]:
    enabled = bool(user.get("study_reminder_enabled"))
    current = str(user.get("study_reminder_time") or "")
    text = f"<b>{db.describe_study_reminder(user)}</b>\n\nОдно время на все дни. Выбранное время заменяет предыдущее."
    def label(icon: str, value: str) -> str:
        return f"{'✅ ' if enabled and current == value else ''}{icon} {value}"
    rows = [
        [InlineKeyboardButton(text=label("🕗", "08:00"), callback_data="learn:reminder:time:08:00"),
         InlineKeyboardButton(text=label("🕛", "12:00"), callback_data="learn:reminder:time:12:00")],
        [InlineKeyboardButton(text=label("🕖", "19:00"), callback_data="learn:reminder:time:19:00"),
         InlineKeyboardButton(text=label("🕙", "22:00"), callback_data="learn:reminder:time:22:00")],
    ]
    if enabled:
        rows.append([InlineKeyboardButton(text="🔕 Выключить", callback_data="learn:reminder:off")])
    rows.append([InlineKeyboardButton(text="↩️ Меню", callback_data="learn:menu")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def _tg_edit_or_send(message: Message, text: str, keyboard: InlineKeyboardMarkup):
    try:
        await message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")
    except Exception:
        await message.answer(text, reply_markup=keyboard, parse_mode="HTML")


async def _tg_begin(message: Message, user: dict, mode: str, item_type: str | None):
    key = f"tg:{message.from_user.id}"
    if AI_TUTOR_SESSIONS.get(key) is not None:
        AI_TUTOR_SESSIONS.pop(key, None)
        await message.answer("Разговорную практику поставил на паузу, чтобы начать карточки. /talk — вернуться к диалогу.")
    try:
        session = await asyncio.to_thread(_new_catalogue_session, user["id"], "tg", mode, item_type)
    except Exception as exc:
        await message.answer(f"Ошибка каталога: {exc}. Примени миграции каталога и прогресса.")
        return
    if not session:
        if mode in REVIEW_QUEUE_MODES:
            text, kb = tg_main_menu(user)
            await message.answer(_queue_empty_message(mode) + "\n\n" + text, reply_markup=kb, parse_mode="HTML")
        else:
            await message.answer("Нет опубликованных материалов в этом разделе.")
        return
    SESSIONS[key] = session
    await _new_tg_show(message.chat.id, message.from_user.id, key)


def _dialogue_speech(item) -> str:
    content = item.get("content") if isinstance(item.get("content"), dict) else {}
    lines = content.get("lines") if isinstance(content.get("lines"), list) else []
    parts = []
    for line in lines[:20]:
        if isinstance(line, dict):
            speaker = str(line.get("speaker") or "").strip()
            utterance = str(line.get("text") or "").strip()
            parts.append(f"{speaker}: {utterance}" if speaker else utterance)
        elif str(line).strip():
            parts.append(str(line).strip())
    return ". ".join(part for part in parts if part)


def study_home_text(user: dict, *, html: bool = False) -> str:
    title = "<b>Eng Training</b>" if html else "Eng Training"
    status = db.describe_study_reminder(user)
    if html:
        status = f"<b>{status}</b>"
    cards = "<b>Карточки</b>" if html else "Карточки"
    exam = "<b>Экзамен</b>" if html else "Экзамен"
    level = db.get_preferred_level(user["id"]) if user.get("id") else ""
    level_line = f"Выбранный уровень: {level}\n\n" if level else "Выбери уровень A1–C2 кнопками ниже.\n\n"
    return (
        f"🇬🇧 {title}\n\n{status}\n\n"
        f"{cards} — учишь материал и сразу видишь перевод с примером.\n"
        f"{exam} — проверка уже изученного без подсказок, проход от 80%.\n\n"
        f"{level_line}"
        "Команды: /review · /talk · /stop_talk · /link 4829"
    )


def tg_level_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=level, callback_data="learn:level:"+level) for level in ("A1", "A2", "B1")],
        [InlineKeyboardButton(text=level, callback_data="learn:level:"+level) for level in ("B2", "C1", "C2")],
    ])


def tg_settings_text(user: dict) -> str:
    if db.is_linked(user):
        link = "VK уже привязан, прогресс общий."
    else:
        link = "Привязка VK: возьми код в боте VK и отправь сюда <code>/link 1234</code>."
    return (
        "⚙️ <b>Настройки</b>\n\n"
        f"{db.describe_study_reminder(user)}\n"
        "Уровни навыков считаются по ответам.\n\n"
        + link
    )


async def _tg_handle_launch(message: Message, user: dict, action: str):
    if action == "menu":
        text, keyboard = tg_main_menu(user)
        await message.answer(text, reply_markup=keyboard, parse_mode="HTML")
        return
    if action == "reminders":
        text, keyboard = tg_reminder_view(user)
        await message.answer(text, reply_markup=keyboard, parse_mode="HTML")
        return
    if action == "settings":
        await message.answer(tg_settings_text(user), parse_mode="HTML")
        return
    item_type = None if action in {"mixed", *REVIEW_QUEUE_MODES} else action
    await _tg_begin(message, user, action, item_type)


def tg_main_menu(user: dict) -> tuple[str, InlineKeyboardMarkup]:
    text = study_home_text(user, html=True)
    rows = [
        [InlineKeyboardButton(text="📚 Смешанное занятие", callback_data="learn:mixed")],
        [InlineKeyboardButton(text="🔤 Слова", callback_data="learn:word"), InlineKeyboardButton(text="💬 Фразы", callback_data="learn:phrase")],
        [InlineKeyboardButton(text="🎧 Аудирование", callback_data="learn:listening"), InlineKeyboardButton(text="🗣 Диалоги", callback_data="learn:dialogue")],
        [InlineKeyboardButton(text="📖 Грамматика", callback_data="learn:grammar")],
        [InlineKeyboardButton(text="⏰ Повторить к сроку", callback_data="learn:due")],
        [InlineKeyboardButton(text="❌ Только ошибки", callback_data="learn:mistakes")],
        [InlineKeyboardButton(text="🧭 Тематические курсы", callback_data="learn:courses")],
        [InlineKeyboardButton(text="📝 Экзамены", callback_data="learn:exams")],
        [InlineKeyboardButton(text="📊 Статистика", callback_data="learn:stats")],
        [InlineKeyboardButton(text="🗨 Разговорная практика", callback_data="learn:talk")],
        [InlineKeyboardButton(text="🎭 Ролевой диалог", callback_data="learn:roleplay")],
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


@dp.error()
async def tg_unhandled_error(event: ErrorEvent):
    print(f"[TG] handler error: {event.exception!r}", flush=True)
    update = event.update
    message = update.message
    if message is None and update.callback_query is not None:
        message = update.callback_query.message
    if message is not None:
        try:
            await message.answer("Не удалось выполнить команду. Напиши /menu и попробуй ещё раз.")
        except Exception:
            pass
    return True


@dp.message(Command("start", "menu"))
async def tg_start(message: Message):
    try:
        user = await asyncio.to_thread(db.get_or_create_user, "tg", message.from_user.id)
        await message.answer(study_home_text(user, html=True), reply_markup=tg_launch_keyboard(), parse_mode="HTML")
    except Exception as exc:
        print(f"[TG] /start|/menu failed: {exc}", flush=True)
        await message.answer("Не удалось открыть меню. Попробуй /menu ещё раз.")


@dp.message(Command("review"))
async def tg_review_command(message: Message):
    user = await asyncio.to_thread(db.get_or_create_user, "tg", message.from_user.id)
    await _tg_begin(message, user, "due", None)


def _reminder_usage() -> str:
    return "Формат: /reminder 19:00 Europe/Moscow или /reminder off"


def _reminder_status(user: dict) -> str:
    return (
        db.describe_study_reminder(user) + "\n\n"
        "Посмотреть в чате: кнопка «🔔 Уведомления».\n"
        "Изменить: /reminder 19:00 Europe/Moscow\n"
        "Отключить: /reminder off"
    )


def reminder_reply(user: dict, text: str) -> str:
    """Apply /reminder or «напоминание» and return the message to send back."""
    parts = (text or "").strip().split()
    if not parts:
        return _reminder_usage()
    command = parts[0].lstrip("/").split("@", 1)[0].lower()
    args = parts[1:]
    if command not in {"reminder", "напоминание"}:
        return _reminder_usage()
    if args and args[0].lower() in {"off", "выкл", "стоп"}:
        db.set_study_reminder(user["id"], False)
        return "🔕 Ежедневные напоминания отключены."
    if not args and command == "reminder":
        return _reminder_status(user)
    if len(args) > 2:
        return _reminder_usage()
    when = args[0] if args else "19:00"
    zone = args[1] if len(args) == 2 else db.get_user_study_timezone(user["id"])
    try:
        saved = db.set_study_reminder(user["id"], True, when, zone)
    except ValueError as exc:
        raise ValueError(f"Не удалось сохранить настройки: {exc}") from exc
    saved_zone = saved.get("study_reminder_timezone") or zone
    saved_time = saved.get("study_reminder_time") or when
    return f"🔔 Напоминания включены: ежедневно в {saved_time} ({saved_zone})."


@dp.message(Command("reminder"))
async def tg_reminder_command(message: Message):
    user = await asyncio.to_thread(db.get_or_create_user, "tg", message.from_user.id)
    try:
        await message.answer(reminder_reply(user, message.text or ""))
    except ValueError as exc:
        await message.answer(str(exc))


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

    user = await asyncio.to_thread(db.get_or_create_user, "tg", message.from_user.id)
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
    launch = TG_LAUNCH_ACTIONS.get((message.text or "").strip())
    if launch:
        user = await asyncio.to_thread(db.get_or_create_user, "tg", message.from_user.id)
        await _tg_handle_launch(message, user, launch)
        return
    study_key=f"tg:{message.from_user.id}"
    study_session=SESSIONS.get(study_key)
    if study_session and study_session.get("awaiting_text_item_id") and study_session.get("queue"):
        item=study_session["queue"][0]
        if int(study_session.get("awaiting_text_item_id") or 0) != int(item.get("id") or 0):
            study_session["awaiting_text_item_id"] = None
            await message.answer("Этот вопрос уже сменился. Открой актуальный вопрос и отправь ответ ещё раз.")
            return
        result = await asyncio.to_thread(lambda: _accept_text_answer(study_session, message.text or ""))
        await asyncio.to_thread(_new_catalogue_snapshot, study_session)
        await message.answer(result["notice"])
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

print(f"[VK] API URL: {vk_api_url}", flush=True)
print(f"[VK] Token present: {bool(vk_token)}", flush=True)

vk_bot = VkWorkspaceBot(
    token=vk_token,
    api_url_base=vk_api_url,
)


def _vk_buttons(rows: list) -> str:
    return json.dumps(rows, ensure_ascii=False)


def vk_launch_markup() -> list:
    """Same launcher as the Telegram keyboard. VK shows it under the message."""
    return [
        [{"text": "▶️ Занятие", "callbackData": "learn:mixed", "style": "primary"},
         {"text": "📋 Меню", "callbackData": "learn:menu"}],
        [{"text": "🔤 Слова", "callbackData": "learn:word"},
         {"text": "💬 Фразы", "callbackData": "learn:phrase"}],
        [{"text": "🎧 Аудирование", "callbackData": "learn:listening"},
         {"text": "📖 Грамматика", "callbackData": "learn:grammar"}],
        [{"text": "⏰ Повторить к сроку", "callbackData": "learn:due"},
         {"text": "❌ Только ошибки", "callbackData": "learn:mistakes"}],
        [{"text": "🔔 Уведомления", "callbackData": "learn:reminders"},
         {"text": "⚙️ Настройки", "callbackData": "learn:settings"}],
    ]


def vk_send_menu(chat_id: str, user: dict, prefix: str = ""):
    text = f"{prefix}{study_home_text(user)}"
    try:
        vk_bot.send_text(chat_id=chat_id, text=text, inline_keyboard_markup=_vk_buttons(vk_launch_markup()))
    except Exception as e:
        print(f"[VK] send_menu error: {e}")


def vk_sections_markup() -> list:
    return [
        [{"text": "📚 Смешанное занятие", "callbackData": "learn:mixed", "style": "primary"}],
        [{"text": "🔤 Слова", "callbackData": "learn:word"}, {"text": "💬 Фразы", "callbackData": "learn:phrase"}],
        [{"text": "🎧 Аудирование", "callbackData": "learn:listening"}, {"text": "🗣 Диалоги", "callbackData": "learn:dialogue"}],
        [{"text": "📖 Грамматика", "callbackData": "learn:grammar"}],
        [{"text": "⏰ Повторить к сроку", "callbackData": "learn:due"}],
        [{"text": "❌ Только ошибки", "callbackData": "learn:mistakes"}],
        [{"text": "🧭 Тематические курсы", "callbackData": "learn:courses"}],
        [{"text": "📝 Экзамены", "callbackData": "learn:exams"}],
        [{"text": "📊 Статистика", "callbackData": "learn:stats"}],
        [{"text": "🗨 Разговорная практика", "callbackData": "learn:talk"}],
        [{"text": "🔔 Уведомления", "callbackData": "learn:reminders"}, {"text": "⚙️ Настройки", "callbackData": "learn:settings"}],
        [{"text": "▶️ Продолжить", "callbackData": "learn:resume"}, {"text": "🔗 Код привязки", "callbackData": "link:gen"}],
    ]


def vk_send_sections(chat_id: str, user: dict, prefix: str = ""):
    text = f"{prefix}{study_home_text(user)}\n\nВсе разделы:"
    try:
        vk_bot.send_text(chat_id=chat_id, text=text, inline_keyboard_markup=_vk_buttons(vk_sections_markup()))
    except Exception as e:
        print(f"[VK] send_sections error: {e}")


def vk_settings_text(user: dict) -> str:
    link = "Telegram уже привязан, прогресс общий." if db.is_linked(user) else "Код привязки ниже. Отправь его в Telegram: /link 1234"
    return f"⚙️ Настройки\n\n{db.describe_study_reminder(user)}\nУровни навыков считаются по ответам.\n\n{link}"


def _stored_reminder_zone(user: dict) -> str:
    try:
        return db.canonical_timezone(user.get("study_reminder_timezone") or db.DEFAULT_STUDY_TIMEZONE)
    except ValueError:
        return db.DEFAULT_STUDY_TIMEZONE


def vk_reminder_markup(user: dict) -> list:
    """Time buttons match Telegram. Zone buttons keep the choice even while reminders are off."""
    enabled = bool(user.get("study_reminder_enabled"))
    current = str(user.get("study_reminder_time") or "")
    zone = _stored_reminder_zone(user)

    def time_label(icon: str, value: str) -> str:
        mark = "✅ " if enabled and current == value else ""
        return f"{mark}{icon} {value}"

    def zone_label(title: str, name: str) -> str:
        mark = "✅ " if zone == name else ""
        return f"{mark}{title}"

    rows = [
        [
            {"text": time_label("🕗", "08:00"), "callbackData": "learn:reminder:time:08:00"},
            {"text": time_label("🕛", "12:00"), "callbackData": "learn:reminder:time:12:00"},
        ],
        [
            {"text": time_label("🕖", "19:00"), "callbackData": "learn:reminder:time:19:00"},
            {"text": time_label("🕙", "22:00"), "callbackData": "learn:reminder:time:22:00"},
        ],
        [
            {"text": zone_label("Москва", "Europe/Moscow"), "callbackData": "learn:reminder:zone:Europe/Moscow"},
            {"text": zone_label("Берлин", "Europe/Berlin"), "callbackData": "learn:reminder:zone:Europe/Berlin"},
            {"text": zone_label("UTC", "UTC"), "callbackData": "learn:reminder:zone:UTC"},
        ],
    ]
    if enabled:
        rows.append([{"text": "🔕 Выключить", "callbackData": "learn:reminder:off"}])
    rows.append([{"text": "↩️ Меню", "callbackData": "learn:menu"}])
    return rows


def _vk_open_reminders(bot, chat_id: str, user: dict, query_id: str | None = None):
    if query_id:
        bot.answer_callback_query(query_id=query_id, text="Уведомления")
    text = (
        f"{db.describe_study_reminder(user)}\n\n"
        "Одно время на все дни. Выбранное время заменяет предыдущее."
    )
    bot.send_text(chat_id=chat_id, text=text, inline_keyboard_markup=_vk_buttons(vk_reminder_markup(user)))


def _vk_handle_launch(bot: VkWorkspaceBot, chat_id: str, user: dict, action: str):
    if action == "menu":
        vk_send_sections(chat_id, user)
        return
    if action == "reminders":
        _vk_open_reminders(bot, chat_id, user)
        return
    if action == "settings":
        rows = [[{"text": "🔗 Код привязки", "callbackData": "link:gen"},
                 {"text": "↩️ Меню", "callbackData": "learn:menu"}]]
        bot.send_text(chat_id=chat_id, text=vk_settings_text(user), inline_keyboard_markup=_vk_buttons(rows))
        return
    item_type = None if action in {"mixed", *REVIEW_QUEUE_MODES} else action
    key = f"vk:{chat_id}"
    try:
        session = _new_catalogue_session(user["id"], "vk", action, item_type)
    except Exception as exc:
        bot.send_text(chat_id=chat_id, text=f"Ошибка каталога: {exc}. Примени миграции каталога и прогресса.")
        return
    if not session:
        if action in REVIEW_QUEUE_MODES:
            vk_send_sections(chat_id, user, prefix=_queue_empty_message(action) + "\n\n")
        else:
            bot.send_text(chat_id=chat_id, text="Нет опубликованных материалов в этом разделе.")
        return
    SESSIONS[key] = session
    _new_vk_show(chat_id, key)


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


def _vk_command_name(text: str) -> str:
    """First token of a VK message as a slash-command name, without @bot suffix."""
    clean = html_unescape(text or "").replace("\u00a0", " ").strip().lower()
    if not clean:
        return ""
    token = clean.split()[0]
    if token.startswith("/"):
        token = token[1:]
    return token.split("@", 1)[0]


def vk_message_cb(bot: VkWorkspaceBot, chat_id: str, text: str):
    print(f"[VK] message from {chat_id}: {text[:80]!r}", flush=True)
    clean_text = (text or "").strip()
    user = db.get_or_create_user("vk", chat_id)
    launch = TG_LAUNCH_ACTIONS.get(clean_text)
    if launch:
        _vk_handle_launch(bot, chat_id, user, launch)
        return
    study_key=f"vk:{chat_id}"
    study_session=SESSIONS.get(study_key)
    if study_session and study_session.get("awaiting_text_item_id") and study_session.get("queue"):
        item=study_session["queue"][0]
        if int(study_session.get("awaiting_text_item_id") or 0) != int(item.get("id") or 0):
            study_session["awaiting_text_item_id"] = None
            bot.send_text(chat_id=chat_id,text="Этот вопрос уже сменился. Открой актуальный вопрос и отправь ответ ещё раз.")
            return
        result = _accept_text_answer(study_session, clean_text)
        _new_catalogue_snapshot(study_session)
        bot.send_text(chat_id=chat_id, text=result["notice"])
        _new_vk_show(chat_id, study_key)
        return

    command = _vk_command_name(clean_text)
    if command in ("link", "код", "привязка") or clean_text.lower() in ("код", "привязка"):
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
    if command in ("start", "menu", "старт", "меню"):
        vk_send_menu(chat_id, user)
        return

    lowered = clean_text.lower()
    if command in {"review", "повторить", "повторение"} or lowered in {"повторить к сроку"}:
        _vk_handle_launch(bot, chat_id, user, "due")
        return

    if lowered.startswith("напоминание") or lowered.startswith("/reminder") or lowered.startswith("/напоминание"):
        try:
            bot.send_text(chat_id=chat_id, text=reminder_reply(user, clean_text))
        except ValueError as exc:
            bot.send_text(chat_id=chat_id, text=str(exc))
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
            if not courses:
                info = database_diagnostics()
                print("[CATALOGUE][vk] no published courses "
                      f"path={info['path']} size={info['size_bytes']} "
                      f"published_courses={info['published_courses']} "
                      f"courses_by_status={info.get('courses_by_status', {})}", flush=True)
            rows=[[{"text":c["title"][:60],"callbackData":f"learn:course:{c['id']}"}] for c in courses]
            bot.answer_callback_query(query_id=query_id,text="Курсы")
            bot.send_text(chat_id=chat_id,text="🧭 Тематические курсы:",inline_keyboard_markup=json.dumps(rows,ensure_ascii=False)); return
        if action=="exams":
            bot.answer_callback_query(query_id=query_id,text="Выбери экзамен")
            rows=[[{"text":t,"callbackData":"learn:exam:"+p}] for t,p in [("Сегодня","today"),("7 дней","week"),("14 дней","two_weeks"),("Весь каталог","all")]]
            bot.send_text(chat_id=chat_id,text="📝 Экзамены:",inline_keyboard_markup=json.dumps(rows,ensure_ascii=False)); return
        if action=="menu":
            bot.answer_callback_query(query_id=query_id,text="Меню"); vk_send_sections(chat_id,user); return
        if action=="resume":
            session=_new_catalogue_resume(user["id"],"vk")
            if not session: bot.answer_callback_query(query_id=query_id,text="Нет сохранённого занятия",show_alert=True); return
        elif action=="stats":
            levels=db.get_user_skill_levels(user["id"]); stats=db.get_learning_statistics(user["id"])
            bot.answer_callback_query(query_id=query_id,text="Статистика")
            bot.send_text(chat_id=chat_id,text=_format_learning_stats(stats, levels, html=False)); return
        elif action=="talk":
            if ai_tutor.get_settings()["enabled"]: AI_TUTOR_SESSIONS[f"vk:{chat_id}"]=[]; bot.send_text(chat_id=chat_id,text="Диалог начат. Пиши по-английски; выход: стоп диалог.")
            else: bot.send_text(chat_id=chat_id,text="Включи AI-собеседника в веб-панели.")
            bot.answer_callback_query(query_id=query_id,text="Готово"); return
        elif action=="reminders":
            _vk_open_reminders(bot, chat_id, user, query_id); return
        elif action.startswith("reminder:time:") or action=="reminder:on":
            chosen = "19:00" if action=="reminder:on" else action.split(":", 2)[2]
            if bool(user.get("study_reminder_enabled")) and str(user.get("study_reminder_time") or "") == chosen:
                bot.answer_callback_query(query_id=query_id, text="Уведомления")
                return
            try:
                db.set_study_reminder(user["id"], True, chosen, _stored_reminder_zone(user))
            except Exception as exc:
                bot.answer_callback_query(query_id=query_id, text="Ошибка", show_alert=True)
                bot.send_text(chat_id=chat_id, text=f"Ошибка: {exc}")
                return
            _vk_open_reminders(bot, chat_id, db.get_or_create_user("vk", chat_id), query_id)
            return
        elif action.startswith("reminder:zone:"):
            try:
                chosen = db.canonical_timezone(action.split(":", 2)[2])
            except ValueError as exc:
                bot.answer_callback_query(query_id=query_id, text="Ошибка", show_alert=True)
                bot.send_text(chat_id=chat_id, text=f"Ошибка: {exc}")
                return
            if _stored_reminder_zone(user) == chosen:
                bot.answer_callback_query(query_id=query_id, text="Уведомления")
                return
            db.set_study_timezone(user["id"], chosen)
            _vk_open_reminders(bot, chat_id, db.get_or_create_user("vk", chat_id), query_id)
            return
        elif action=="reminder:off":
            if not user.get("study_reminder_enabled"):
                bot.answer_callback_query(query_id=query_id, text="Уведомления")
                return
            db.set_study_reminder(user["id"], False)
            _vk_open_reminders(bot, chat_id, db.get_or_create_user("vk", chat_id), query_id)
            return
        elif action=="settings":
            bot.answer_callback_query(query_id=query_id,text="Настройки")
            rows=[[{"text":"🔗 Код привязки","callbackData":"link:gen"},{"text":"↩️ Меню","callbackData":"learn:menu"}]]
            bot.send_text(chat_id=chat_id,text=vk_settings_text(user),inline_keyboard_markup=_vk_buttons(rows)); return
        else:
            course_id = int(action.split(":",1)[1]) if action.startswith("course:") else None
            mode="exam" if action.startswith("exam:") else ("mixed" if course_id is not None else action)
            period=action.split(":",1)[1] if action.startswith("exam:") else "all"
            item_type=None if mode in ("mixed","exam", *REVIEW_QUEUE_MODES) or course_id is not None else mode
            try: session=_new_catalogue_session(user["id"],"vk",mode,item_type,period,course_id)
            except Exception as exc:
                bot.answer_callback_query(query_id=query_id,text="Ошибка каталога",show_alert=True); bot.send_text(chat_id=chat_id,text=f"Ошибка: {exc}. Примени миграции каталога и прогресса."); return
            if not session:
                info = database_diagnostics()
                print("[CATALOGUE][vk] empty learning selection "
                      f"mode={mode} item_type={item_type} course_id={course_id} "
                      f"path={info['path']} size={info['size_bytes']} "
                      f"published_items={info['published_items']} "
                      f"by_type={info['published_items_by_type']} "
                      f"items_by_status={info.get('items_by_status', {})}", flush=True)
                if mode in REVIEW_QUEUE_MODES:
                    bot.answer_callback_query(query_id=query_id,text="Пока пусто")
                    vk_send_sections(chat_id, user, prefix=_queue_empty_message(mode) + "\n\n")
                else:
                    bot.answer_callback_query(query_id=query_id,text="Нет опубликованных материалов",show_alert=True)
                return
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
                _clear_card_answer_state(session)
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
                _complete_recall_card(session)
            _new_catalogue_snapshot(session)
            bot.answer_callback_query(query_id=query_id,text="Готово")
            _new_vk_show(chat_id,s_key)
            return
        if action == "replay-audio":
            item=session["queue"][0]
            if item.get("item_type") != "listening" or int(parts[2]) != int(item["id"]):
                bot.answer_callback_query(query_id=query_id,text="Аудио недоступно",show_alert=True); return
            bot.answer_callback_query(query_id=query_id,text="Повторяю запись…")
            _vk_send_listening_clip(chat_id, session)
            return
        if action == "audio-dialogue":
            item=session["queue"][0]
            if item.get("item_type") != "dialogue" or int(parts[2]) != int(item["id"]):
                bot.answer_callback_query(query_id=query_id,text="Озвучка недоступна",show_alert=True); return
            speech=_dialogue_speech(item)
            if not speech:
                bot.answer_callback_query(query_id=query_id,text="Нет реплик",show_alert=True); return
            bot.answer_callback_query(query_id=query_id,text="Готовлю озвучку…")
            try:
                audio_path=tts.get_audio_path(speech,int(item["id"]))
                response=bot.send_voice(chat_id=chat_id,file_path=audio_path)
                _vk_track_message(session,response)
            except Exception as exc:
                print(f"[TTS] VK dialogue audio failed: {exc}")
                bot.send_text(chat_id=chat_id,text="Не удалось озвучить диалог. Попробуй позже.")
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
            try:
                _ensure_current_question(session, item, parts)
            except (IndexError, ValueError):
                bot.answer_callback_query(query_id=query_id,text="Вопрос устарел"); return
            session["awaiting_text_item_id"]=int(item["id"])
            bot.answer_callback_query(query_id=query_id,text="Отправь ответ сообщением")
            bot.send_text(chat_id=chat_id,text="Напиши перевод по-русски одним сообщением." if item.get("item_type") in ("word","phrase") else "Напиши правильный ответ одним сообщением.")
            return
        try:
            result = _catalogue_answer_action(session, action, parts)
        except (IndexError, ValueError):
            bot.answer_callback_query(query_id=query_id,text="Ответ устарел"); return
        if result["status"] == "unknown":
            bot.answer_callback_query(query_id=query_id,text="Неизвестное действие"); return
        _new_catalogue_snapshot(session)
        if result["status"] == "recall":
            if result["correct"]:
                bot.answer_callback_query(query_id=query_id,text="Верно")
            else:
                bot.answer_callback_query(query_id=query_id,text=_alert_text(result["feedback"]),show_alert=True)
            _new_vk_show(chat_id,s_key)
            return
        if result["feedback"]:
            bot.answer_callback_query(query_id=query_id,text="Неверно")
            bot.send_text(chat_id=chat_id,text=result["feedback"])
        else:
            bot.answer_callback_query(query_id=query_id,text="Ответ записан")
        _new_vk_show(chat_id,s_key)
        return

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
        print("[VK] VK_BOT_TOKEN не задан — VK-бот не запущен", flush=True)
        return
    vk_bot.message_handler = vk_message_cb
    vk_bot.button_handler = vk_button_cb
    print("[VK] Polling started…", flush=True)
    try:
        # Быстрая проверка, что API отвечает
        self_info = vk_bot._get("self/get")
        print(f"[VK] self/get OK: {self_info}", flush=True)
    except Exception as e:
        print(f"[VK] self/get FAILED: {e}", flush=True)
        print("[VK] Проверьте VK_API_URL и VK_BOT_TOKEN в .env", flush=True)
        print("     Правильный URL можно узнать у Metabot командой /start", flush=True)
    while True:
        try:
            vk_bot.start_polling()
            return
        except Exception as e:
            print(f"[VK] polling crashed: {e}", flush=True)
            time.sleep(5)


def _reminder_text(stats: dict, total_items: int) -> str:
    return (
        "📚 Пора продолжить английский!\n"
        f"Освоено материалов: {stats['mastered_items']} из {total_items} · в работе над ошибками: {stats['mistakes_items']}\n"
        f"К повторению сегодня: {int(stats.get('due_count') or 0)}\n"
        "Откройте /menu и выберите занятие или повторение."
    )


async def _send_study_reminders():
    """Send today's reminder. The published catalogue is read once per ready batch."""
    ready = []
    users = await asyncio.to_thread(db.get_reminder_users)
    for user in users:
        try:
            zone = db.study_zone(user.get("study_reminder_timezone"))
            local_now = datetime.now(zone)
            if local_now.strftime("%H:%M") < (user.get("study_reminder_time") or "19:00"):
                continue
            local_date = local_now.date().isoformat()
            if str(user.get("last_reminder_date") or "")[:10] == local_date:
                continue
            ready.append((user, local_date))
        except Exception as exc:
            print(f"[Reminder] User {user.get('id')} failed: {exc}", flush=True)
    if not ready:
        return
    catalogue = await asyncio.to_thread(db.get_all_published_learning_items)
    total_items = len(catalogue)
    for user, local_date in ready:
        try:
            stats = await asyncio.to_thread(db.get_learning_statistics, user["id"])
            due_text = _reminder_text(stats, total_items)
            delivered = False
            if user.get("tg_id"):
                try:
                    await tg_bot.send_message(int(user["tg_id"]), due_text)
                    delivered = True
                except Exception as exc:
                    print(f"[Reminder] Telegram delivery failed for user {user['id']}: {exc}", flush=True)
            if not delivered and user.get("vk_id"):
                try:
                    await asyncio.to_thread(vk_bot.send_text, str(user["vk_id"]), due_text)
                    delivered = True
                except Exception as exc:
                    print(f"[Reminder] VK delivery failed for user {user['id']}: {exc}", flush=True)
            if delivered:
                await asyncio.to_thread(db.mark_reminder_sent, user["id"], local_date)
        except Exception as exc:
            print(f"[Reminder] User {user.get('id')} failed: {exc}", flush=True)


async def study_reminder_loop():
    """Send opted-in daily reminders in each user's configured timezone."""
    while True:
        try:
            await _send_study_reminders()
        except Exception as exc:
            print(f"[Reminder] Scheduler error: {exc}")
        await asyncio.sleep(30)


TG_BOT_COMMANDS = [
    BotCommand(command="start", description="Открыть меню"),
    BotCommand(command="menu", description="Открыть меню"),
    BotCommand(command="reminder", description="Когда включены уведомления"),
]


async def _run_telegram():
    """Keep Telegram polling alive. VK already runs in another thread."""
    token = (os.getenv("TG_BOT_TOKEN") or "").strip()
    if not token:
        print("[TG] TG_BOT_TOKEN не задан — Telegram-бот не запущен, VK продолжает работу", flush=True)
        while True:
            await asyncio.sleep(3600)

    delay = 5
    while True:
        try:
            try:
                await tg_bot.set_my_commands(TG_BOT_COMMANDS)
            except Exception as exc:
                print(f"[TG] set_my_commands failed: {exc}", flush=True)
            print("Запуск Telegram бота...", flush=True)
            await dp.start_polling(tg_bot)
            delay = 5
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[TG] сеть/polling: {exc}", flush=True)
            print(f"[TG] повтор через {delay}с; VK-бот продолжает работу", flush=True)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)


async def main():
    start_sync_worker()
    info = database_diagnostics()
    print(
        "[DB] SQLite "
        f"path={info['path']} exists={info['exists']} size={info['size_bytes']} "
        f"published_items={info['published_items']} "
        f"published_courses={info['published_courses']} "
        f"by_type={info['published_items_by_type']}",
        flush=True,
    )
    print("SQLite local database initialized; cloud sync worker started.", flush=True)
    print("Запуск VK WorkSpace / VK Teams бота в фоновом потоке...", flush=True)
    vk_thread = threading.Thread(target=run_vk_bot, daemon=True)
    vk_thread.start()

    print("Запуск ежедневных напоминаний...", flush=True)
    asyncio.create_task(study_reminder_loop())
    await _run_telegram()


if __name__ == "__main__":
    asyncio.run(main())
