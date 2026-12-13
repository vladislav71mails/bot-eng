"""Pure helpers for serializing and restoring persistent learning sessions.

This module does not access the database or generate learning content.
"""
from __future__ import annotations

import random
from datetime import datetime, time, timedelta, timezone

ALLOWED_STATUSES = {"active", "paused", "completed", "abandoned"}
EXAM_PASS_PERCENT = 80
EXAM_QUESTION_LIMIT = 20
EXAM_PERIODS = {"all", "today", "week", "two_weeks"}


def _clean_answer_options(values) -> list[str]:
    """Keep the exact button order that was shown for the current card."""
    if not isinstance(values, list):
        return []
    cleaned = []
    for value in values:
        text = str(value).strip()
        if text and text not in cleaned:
            cleaned.append(text)
    return cleaned


def _optional_item_id(value):
    try:
        item_id = int(value)
    except (TypeError, ValueError):
        return None
    return item_id if item_id > 0 else None


def _card_stage(value) -> int:
    try:
        return 1 if int(value or 0) == 1 else 0
    except (TypeError, ValueError):
        return 0


def _card_result(value):
    return value if value in {"correct", "incorrect"} else None


def _stored_question_index(value) -> int:
    try:
        index = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return index if index >= 0 else 0


def serialize_session(session: dict) -> tuple[list[int], dict]:
    """Return JSON-safe queue IDs and runtime state for a database session row."""
    queue = session.get("queue") or []
    queue_ids = []
    for item in queue:
        value = item.get("id") if isinstance(item, dict) else item
        try:
            item_id = int(value)
        except (TypeError, ValueError):
            continue
        if item_id > 0:
            queue_ids.append(item_id)

    state = {
        "mode": str(session.get("mode") or "mixed")[:40],
        "total_answered": max(0, int(session.get("total_answered") or 0)),
        "cards_viewed": max(0, int(session.get("cards_viewed") or 0)),
        "correct_count": max(0, int(session.get("correct_count") or 0)),
        "exam_mistakes": max(0, int(session.get("exam_mistakes") or 0)),
        "seen_item_ids": [],
        "awaiting_text_item_id": session.get("awaiting_text_item_id"),
        "card_stage": _card_stage(session.get("card_stage")),
        "question_index": _stored_question_index(session.get("question_index")),
        "answer_options": _clean_answer_options(session.get("answer_options")),
        "current_expected_answer": str(session.get("current_expected_answer") or ""),
        "answer_options_item_id": _optional_item_id(session.get("answer_options_item_id")),
        "answer_options_question_index": _stored_question_index(session.get("answer_options_question_index")),
        "srs_recorded_item_id": _optional_item_id(session.get("srs_recorded_item_id")),
        "card_result": _card_result(session.get("card_result")),
        "batch_ids": [int(x) for x in (session.get("batch_ids") or []) if str(x).isdigit()],
        "batch_complete": bool(session.get("batch_complete")),
        "item_type": session.get("item_type"),
        "course_id": session.get("course_id"),
        "exam_wrong_item_ids": [int(x) for x in (session.get("exam_wrong_item_ids") or []) if str(x).isdigit()],
    }
    for value in session.get("seen_cards") or session.get("seen_item_ids") or []:
        try:
            item_id = int(value)
        except (TypeError, ValueError):
            continue
        if item_id > 0 and item_id not in state["seen_item_ids"]:
            state["seen_item_ids"].append(item_id)
    return queue_ids, state


def restore_session(record: dict, published_items: list[dict]) -> dict:
    """Rebuild runtime state, preserving queue order and excluding unpublished items."""
    if not isinstance(record, dict):
        raise ValueError("Session record must be an object")
    status = str(record.get("status") or "")
    if status not in {"active", "paused"}:
        raise ValueError("Only active or paused sessions can be restored")

    raw_queue = record.get("queue")
    if raw_queue is None:
        raw_queue = []
    if not isinstance(raw_queue, list):
        raise ValueError("Saved session queue must be a list")
    by_id = {}
    for item in published_items or []:
        try:
            item_id = int(item.get("id"))
        except (AttributeError, TypeError, ValueError):
            continue
        if item.get("status") == "published":
            by_id[item_id] = dict(item)

    queue = []
    for value in raw_queue:
        try:
            item_id = int(value)
        except (TypeError, ValueError):
            continue
        if item_id in by_id:
            queue.append(by_id[item_id])

    state = record.get("state") if isinstance(record.get("state"), dict) else {}
    seen = set()
    for value in state.get("seen_item_ids", []):
        try:
            seen.add(int(value))
        except (TypeError, ValueError):
            continue

    answer_options = _clean_answer_options(state.get("answer_options"))
    # Older snapshots stored the option list without the item id. Those options
    # belong to the card that was current, which is the head of the saved queue.
    answer_options_item_id = _optional_item_id(state.get("answer_options_item_id"))
    if answer_options and answer_options_item_id is None and queue:
        answer_options_item_id = int(queue[0]["id"])

    return {
        "session_id": record.get("id"),
        "mode": str(state.get("mode") or record.get("session_type") or "mixed"),
        "queue": queue,
        "total_answered": max(0, int(state.get("total_answered") or record.get("answered_count") or 0)),
        "cards_viewed": max(0, int(state.get("cards_viewed") or 0)),
        "correct_count": max(0, int(state.get("correct_count") or record.get("correct_count") or 0)),
        "exam_mistakes": max(0, int(state.get("exam_mistakes") or 0)),
        "seen_cards": seen,
        "status": status,
        "answer_options": answer_options,
        "current_expected_answer": str(state.get("current_expected_answer") or ""),
        "answer_options_item_id": answer_options_item_id,
        "srs_recorded_item_id": _optional_item_id(state.get("srs_recorded_item_id")),
        "card_result": _card_result(state.get("card_result")),
        "awaiting_text_item_id": state.get("awaiting_text_item_id"),
        "card_stage": _card_stage(state.get("card_stage")),
        "question_index": _stored_question_index(state.get("question_index")),
        "answer_options_question_index": _stored_question_index(
            state.get("question_index") if state.get("answer_options_question_index") is None
            else state.get("answer_options_question_index")
        ),
        "batch_ids": [int(x) for x in state.get("batch_ids", []) if str(x).isdigit()],
        "batch_complete": bool(state.get("batch_complete")),
        "item_type": state.get("item_type"),
        "course_id": state.get("course_id"),
        "exam_wrong_item_ids": [int(x) for x in state.get("exam_wrong_item_ids", []) if str(x).isdigit()],
    }


def _as_aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def exam_window_start(period: str, now=None) -> datetime | None:
    """Inclusive start of a learner exam window. None means the whole catalogue.

    Today starts at midnight in the timezone carried by now. Week scopes are
    rolling windows of 7 and 14 days ending at now. The bot and the database
    query both use this boundary.
    """
    if period not in EXAM_PERIODS:
        raise ValueError("Unknown exam period")
    if period == "all":
        return None
    current = _as_aware(now or datetime.now(timezone.utc))
    if period == "today":
        return datetime.combine(current.date(), time.min, tzinfo=current.tzinfo)
    return current - timedelta(days=7 if period == "week" else 14)


def _parse_moment(raw, current: datetime) -> datetime:
    if isinstance(raw, datetime):
        moment = raw
    else:
        moment = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(current.tzinfo)


def _studied_ids_in_window(studied, period: str, now) -> set[int]:
    """Ids the learner studied inside the exam window.

    Bare ids were already limited by exam_window_start. Mark dicts carry
    studied_at (or an answer event created_at) and are filtered here.
    A catalogue item's publication date is never a study mark.
    """
    current = _as_aware(now or datetime.now(timezone.utc))
    start = exam_window_start(period, current)
    found = set()
    for value in studied or []:
        if isinstance(value, dict):
            raw_id = value.get("item_id", value.get("id"))
            raw_time = value.get("studied_at", value.get("answered_at", value.get("created_at")))
            try:
                item_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            if raw_time is None:
                found.add(item_id)
                continue
            try:
                moment = _parse_moment(raw_time, current)
            except (TypeError, ValueError):
                continue
            if start <= moment <= current:
                found.add(item_id)
        else:
            try:
                found.add(int(value))
            except (TypeError, ValueError):
                continue
    return found


def filter_exam_items(
    items: list[dict],
    period: str = "all",
    now=None,
    rng=None,
    studied=None,
    limit: int = EXAM_QUESTION_LIMIT,
) -> list[dict]:
    """Choose one exam queue for every messenger.

    "all" shuffles the published catalogue. "today", "week" and "two_weeks"
    keep published items the learner studied in that window. Publication date
    does not qualify an item. The queue is capped at limit (20 by default).
    """
    if period not in EXAM_PERIODS:
        raise ValueError("Unknown exam period")
    published = [dict(item) for item in (items or []) if item.get("status") == "published"]
    if period == "all":
        selected = published
    else:
        allowed_ids = _studied_ids_in_window(studied, period, now)
        selected = []
        for item in published:
            try:
                item_id = int(item.get("id"))
            except (TypeError, ValueError):
                continue
            if item_id in allowed_ids:
                selected.append(item)
    (rng or random).shuffle(selected)
    return selected[:max(0, int(limit))]


def exam_passed(
    correct_answers: int,
    mistakes: int,
    total_questions: int,
    pass_percent: int = EXAM_PASS_PERCENT,
) -> bool:
    """Pass when every planned question was answered and at least pass_percent were correct."""
    correct = max(0, int(correct_answers))
    wrong = max(0, int(mistakes))
    total = max(0, int(total_questions))
    answered = correct + wrong
    if total <= 0 or answered < total:
        return False
    return correct * 100 >= int(pass_percent) * answered


def review_interval_hours(correct_streak: int) -> int:
    """Return the next successful recall interval: 1, 3, 7, 14, 30, then 60 days."""
    try:
        streak = max(1, int(correct_streak))
    except (TypeError, ValueError):
        streak = 1
    intervals = (24, 72, 168, 336, 720, 1440)
    return intervals[min(streak - 1, len(intervals) - 1)]
