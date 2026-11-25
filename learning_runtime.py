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
        "correct_count": max(0, int(session.get("correct_count") or 0)),
        "exam_mistakes": max(0, int(session.get("exam_mistakes") or 0)),
        "seen_item_ids": [],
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

    raw_queue = record.get("queue") or []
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
        "correct_count": max(0, int(state.get("correct_count") or record.get("correct_count") or 0)),
        "exam_mistakes": max(0, int(state.get("exam_mistakes") or 0)),
        "seen_cards": seen,
        "status": status,
        "answer_options": [],
    }
