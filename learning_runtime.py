"""Pure helpers for serializing and restoring persistent learning sessions.

This module does not access the database or generate learning content.
"""
from __future__ import annotations

ALLOWED_STATUSES = {"active", "paused", "completed", "abandoned"}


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
        "card_stage": 1 if int(session.get("card_stage") or 0) == 1 else 0,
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
        "answer_options": [],
        "awaiting_text_item_id": state.get("awaiting_text_item_id"),
        "card_stage": 1 if int(state.get("card_stage") or 0) == 1 else 0,
        "batch_ids": [int(x) for x in state.get("batch_ids", []) if str(x).isdigit()],
        "batch_complete": bool(state.get("batch_complete")),
        "item_type": state.get("item_type"),
        "course_id": state.get("course_id"),
        "exam_wrong_item_ids": [int(x) for x in state.get("exam_wrong_item_ids", []) if str(x).isdigit()],
    }


def filter_exam_items(items: list[dict], period: str = "all", now=None, rng=None) -> list[dict]:
    """Filter published catalogue items for all/today/7-day/14-day exams.

    Today starts at midnight in the timezone carried by now. Week scopes are
    rolling windows ending at now. Invalid creation dates are excluded from
    bounded scopes but remain eligible for the all-items exam.
    """
    import random
    from datetime import datetime, time, timedelta, timezone

    allowed = {"all", "today", "week", "two_weeks"}
    if period not in allowed:
        raise ValueError("Unknown exam period")
    published = [dict(item) for item in (items or []) if item.get("status") == "published"]
    if period == "all":
        selected = published
    else:
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        if period == "today":
            start = datetime.combine(current.date(), time.min, tzinfo=current.tzinfo)
        else:
            start = current - timedelta(days=7 if period == "week" else 14)
        selected = []
        for item in published:
            raw = item.get("created_at")
            if not raw:
                continue
            try:
                created = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
                created = created.astimezone(current.tzinfo)
            except (TypeError, ValueError):
                continue
            if start <= created <= current:
                selected.append(item)
    (rng or random).shuffle(selected)
    return selected


def review_interval_hours(correct_streak: int) -> int:
    """Return the next successful recall interval: 1, 3, 7, 14, 30, then 60 days."""
    try:
        streak = max(1, int(correct_streak))
    except (TypeError, ValueError):
        streak = 1
    intervals = (24, 72, 168, 336, 720, 1440)
    return intervals[min(streak - 1, len(intervals) - 1)]
