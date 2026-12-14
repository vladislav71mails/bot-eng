import os
import json
import random
import sqlite3
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from dotenv import load_dotenv
from local_store import supabase, init_db

load_dotenv()
init_db()

DEFAULT_STUDY_TIMEZONE = "Europe/Moscow"
# Moscow has not observed daylight saving time since 2014.
_MOSCOW_FIXED_OFFSET = timezone(timedelta(hours=3))
_TIMEZONE_ALIASES = {
    "moscow": "Europe/Moscow",
    "москва": "Europe/Moscow",
    "msk": "Europe/Moscow",
    "мск": "Europe/Moscow",
    "europe/moscow": "Europe/Moscow",
    "berlin": "Europe/Berlin",
    "берлин": "Europe/Berlin",
    "europe/berlin": "Europe/Berlin",
    "utc": "UTC",
    "gmt": "UTC",
}


def canonical_timezone(name: str | None, default: str = DEFAULT_STUDY_TIMEZONE) -> str:
    """Return an IANA name. Moscow stays valid when the tz database is missing."""
    raw = (name or "").strip().replace("\\", "/").replace("⁄", "/").replace("∕", "/")
    key = _TIMEZONE_ALIASES.get(raw.casefold(), raw or default)
    if _zone_exists(key):
        return key
    folded = key.casefold()
    for candidate in _known_zones():
        if candidate.casefold() == folded:
            return candidate
    if key == DEFAULT_STUDY_TIMEZONE:
        return key
    raise ValueError("Неизвестный часовой пояс. Например: Europe/Moscow")


def study_zone(name: str | None = None):
    """Timezone used for reminder delivery and exam day boundaries."""
    key = canonical_timezone(name)
    try:
        return ZoneInfo(key)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        if key == DEFAULT_STUDY_TIMEZONE:
            return _MOSCOW_FIXED_OFFSET
        raise ValueError("Неизвестный часовой пояс. Например: Europe/Moscow")


def _zone_exists(key: str) -> bool:
    try:
        ZoneInfo(key)
        return True
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return False


def _known_zones() -> set[str]:
    try:
        return set(available_timezones())
    except Exception:
        return set()


def get_or_create_user(platform: str, external_id: str | int) -> dict:
    col = "tg_id" if platform == "tg" else "vk_id"
    val = int(external_id) if platform == "tg" else str(external_id)

    res = supabase.table("users").select("*").eq(col, val).execute()
    if res.data:
        return res.data[0]

    try:
        new_user = supabase.table("users").insert({
            col: val,
            "study_reminder_timezone": DEFAULT_STUDY_TIMEZONE,
        }).execute()
        if new_user.data:
            return new_user.data[0]
    except sqlite3.IntegrityError:
        pass

    res = supabase.table("users").select("*").eq(col, val).execute()
    if res.data:
        return res.data[0]
    raise RuntimeError("Не удалось создать или найти пользователя")


def generate_vk_link_code(vk_chat_id: str) -> str:
    """Генерирует 4-значный код привязки в VK WorkSpace на 10 минут."""
    user = get_or_create_user("vk", vk_chat_id)
    code = f"{random.randint(1000, 9999)}"
    expires_at = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()

    supabase.table("users").update({
        "link_code": code,
        "link_code_expires_at": expires_at
    }).eq("id", user["id"]).execute()

    return code


def is_linked(user: dict) -> bool:
    """True если у профиля уже есть и tg_id, и vk_id."""
    return bool(user.get("tg_id") and user.get("vk_id"))


def _merge_catalogue_progress(source_user_id: str, target_user_id: str):
    """Move/merge all new-catalogue progress before deleting a temporary linked user."""
    if source_user_id == target_user_id:
        return

    source_rows = supabase.table("user_item_progress").select("*").eq("user_id", source_user_id).execute().data or []
    target_rows = supabase.table("user_item_progress").select("*").eq("user_id", target_user_id).execute().data or []
    target_by_item = {int(row["item_id"]): row for row in target_rows}
    for source in source_rows:
        item_id = int(source["item_id"])
        target = target_by_item.get(item_id)
        if not target:
            supabase.table("user_item_progress").update({"user_id": target_user_id}).eq("id", source["id"]).execute()
            continue
        next_values = [v for v in (target.get("next_review"), source.get("next_review")) if v]
        last_values = [v for v in (target.get("last_review_at"), source.get("last_review_at")) if v]
        supabase.table("user_item_progress").update({
            "correct_streak": max(int(target.get("correct_streak") or 0), int(source.get("correct_streak") or 0)),
            "mistakes_count": int(target.get("mistakes_count") or 0) + int(source.get("mistakes_count") or 0),
            "mastery_score": max(int(target.get("mastery_score") or 0), int(source.get("mastery_score") or 0)),
            "in_mistakes_pool": bool(target.get("in_mistakes_pool") or source.get("in_mistakes_pool")),
            "total_attempts": int(target.get("total_attempts") or 0) + int(source.get("total_attempts") or 0),
            "correct_answers": int(target.get("correct_answers") or 0) + int(source.get("correct_answers") or 0),
            "next_review": min(next_values, key=_progress_datetime) if next_values else None,
            "last_review_at": max(last_values, key=_progress_datetime) if last_values else None,
        }).eq("id", target["id"]).execute()
        supabase.table("user_item_progress").delete().eq("id", source["id"]).execute()

    source_levels = supabase.table("user_skill_levels").select("*").eq("user_id", source_user_id).execute().data or []
    target_levels = supabase.table("user_skill_levels").select("*").eq("user_id", target_user_id).execute().data or []
    target_by_skill = {row["skill"]: row for row in target_levels}
    level_order = {"A1": 1, "A2": 2, "B1": 3, "B2": 4, "C1": 5, "C2": 6}
    for source in source_levels:
        target = target_by_skill.get(source["skill"])
        if not target:
            supabase.table("user_skill_levels").update({"user_id": target_user_id}).eq("id", source["id"]).execute()
            continue
        best_level = max((target.get("cefr_level") or "A1", source.get("cefr_level") or "A1"), key=lambda x: level_order.get(x, 1))
        supabase.table("user_skill_levels").update({
            "cefr_level": best_level,
            "confidence": max(float(target.get("confidence") or 0), float(source.get("confidence") or 0)),
            "sample_count": int(target.get("sample_count") or 0) + int(source.get("sample_count") or 0),
        }).eq("id", target["id"]).execute()
        supabase.table("user_skill_levels").delete().eq("id", source["id"]).execute()

    for table in ("answer_events", "learning_sessions", "exam_attempts"):
        supabase.table(table).update({"user_id": target_user_id}).eq("user_id", source_user_id).execute()

    source_settings = supabase.table("user_settings").select("*").eq("user_id", source_user_id).execute().data or []
    target_settings = supabase.table("user_settings").select("user_id").eq("user_id", target_user_id).execute().data or []
    if source_settings:
        if target_settings:
            supabase.table("user_settings").delete().eq("user_id", source_user_id).execute()
        else:
            supabase.table("user_settings").update({"user_id": target_user_id}).eq("user_id", source_user_id).execute()


def link_tg_by_code(tg_user_id: int, code: str) -> tuple[bool, str]:
    """Привязывает tg_user_id к профилю VK по 4-значному коду."""
    clean_code = code.strip()
    if not (clean_code.isdigit() and len(clean_code) == 4):
        return False, "Код должен состоять из 4 цифр. Пример: /link 4829"

    now = datetime.now(timezone.utc)
    res = supabase.table("users").select("*").eq("link_code", clean_code).execute()
    if not res.data:
        return False, "Неверный код привязки. Запросите новый код в VK WorkSpace."

    target_user = res.data[0]
    expires_raw = target_user.get("link_code_expires_at")
    if not expires_raw or _progress_datetime(expires_raw) < now:
        return False, "Срок действия кода истёк (10 минут). Сгенерируйте новый в VK WorkSpace."

    # Если этот tg_user_id уже был привязан к другой строке — отвязываем
    already = supabase.table("users").select("*").eq("tg_id", int(tg_user_id)).execute().data
    temp_tg_user = None
    for row in already:
        if row["id"] != target_user["id"]:
            temp_tg_user = row
            supabase.table("users").update({"tg_id": None}).eq("id", row["id"]).execute()

    # Привязываем Telegram к строке VK и сбрасываем использованный код.
    # Если у временного TG-профиля были включены напоминания, переносим настройки.
    target_update = {
        "tg_id": int(tg_user_id),
        "link_code": None,
        "link_code_expires_at": None,
    }
    if temp_tg_user and temp_tg_user.get("study_reminder_enabled") and not target_user.get("study_reminder_enabled"):
        target_update.update({
            "study_reminder_enabled": True,
            "study_reminder_time": temp_tg_user.get("study_reminder_time") or "19:00",
            "study_reminder_timezone": temp_tg_user.get("study_reminder_timezone") or DEFAULT_STUDY_TIMEZONE,
            "last_reminder_date": temp_tg_user.get("last_reminder_date"),
        })
    supabase.table("users").update(target_update).eq("id", target_user["id"]).execute()

    if temp_tg_user:
        _merge_catalogue_progress(temp_tg_user["id"], target_user["id"])
        supabase.table("users").delete().eq("id", temp_tg_user["id"]).execute()

    return True, "Аккаунт успешно привязан! Теперь прогресс в Telegram и VK WorkSpace общий."


def _progress_datetime(value):
    if not value:
        return datetime.min.replace(tzinfo=timezone.utc)
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def get_published_learning_items(item_type: str | None = None, level: str | None = None, limit: int = 100) -> list[dict]:
    """Return only published content from the new administrator-managed catalogue."""
    query = supabase.table("learning_items").select("*").eq("status", "published").order("id")
    if item_type:
        query = query.eq("item_type", item_type)
    if level:
        query = query.eq("level", level.upper())
    return query.limit(max(1, min(int(limit), 500))).execute().data or []





def get_published_learning_courses() -> list[dict]:
    return (
        supabase.table("learning_courses").select("*")
        .eq("status", "published").order("title").execute().data or []
    )


def get_all_published_learning_items(
    page_size: int = 500,
    item_type: str | None = None,
    course_id: int | None = None,
) -> list[dict]:
    """Fetch the published catalogue in bounded pages, optionally narrowed by type/course."""
    page_size = max(50, min(int(page_size), 1000))
    rows = []
    start = 0
    while True:
        query = (
            supabase.table("learning_items").select("*")
            .eq("status", "published")
        )
        if item_type:
            query = query.eq("item_type", item_type)
        if course_id is not None:
            query = query.eq("course_id", int(course_id))
        batch = query.order("id").range(start, start + page_size - 1).execute().data or []
        rows.extend(batch)
        if len(batch) < page_size:
            break
        start += page_size
    return rows




def get_user_study_timezone(user_id: str) -> str:
    settings = (
        supabase.table("user_settings").select("timezone")
        .eq("user_id", user_id).limit(1).execute().data or []
    )
    raw = str(settings[0]["timezone"]) if settings and settings[0].get("timezone") else ""
    if not raw:
        rows = (
            supabase.table("users").select("study_reminder_timezone")
            .eq("id", user_id).limit(1).execute().data or []
        )
        raw = str(rows[0].get("study_reminder_timezone") or "") if rows else ""
    try:
        return canonical_timezone(raw or DEFAULT_STUDY_TIMEZONE)
    except ValueError:
        return DEFAULT_STUDY_TIMEZONE


def get_recently_studied_item_ids(user_id: str, period: str, timezone_name: str = DEFAULT_STUDY_TIMEZONE) -> list[int]:
    """Return catalogue item IDs answered by this learner in the selected exam window."""
    if period not in {"today", "week", "two_weeks"}:
        raise ValueError("Unsupported recent-study period")
    from learning_runtime import exam_window_start
    now = datetime.now(study_zone(timezone_name))
    start = exam_window_start(period, now)
    rows = (
        supabase.table("answer_events").select("item_id")
        .eq("user_id", user_id).gte("created_at", start.astimezone(timezone.utc).isoformat())
        .order("created_at", desc=True).limit(2000).execute().data or []
    )
    ids = []
    for row in rows:
        try:
            item_id = int(row.get("item_id"))
        except (TypeError, ValueError):
            continue
        if item_id not in ids:
            ids.append(item_id)
    return ids


def start_persistent_learning_session(
    user_id: str, platform: str, session_type: str, runtime_session: dict
) -> dict:
    """Abandon stale open sessions and persist a fresh runtime queue."""
    from learning_runtime import serialize_session

    if platform not in {"tg", "vk"}:
        raise ValueError("Unsupported platform")
    abandon_open_learning_sessions(user_id, platform)
    queue_ids, state = serialize_session(runtime_session)
    return create_learning_session(
        user_id, platform, session_type, queue_ids, state=state
    )


def save_learning_session_snapshot(session: dict, status: str | None = None) -> dict:
    """Persist the current queue and counters after each meaningful state change."""
    from learning_runtime import serialize_session

    session_id = session.get("session_id")
    if not session_id:
        raise ValueError("Runtime session has no persistent session_id")
    queue_ids, state = serialize_session(session)
    changes = {
        "queue": queue_ids,
        "state": state,
        "answered_count": state["total_answered"],
        "correct_count": state["correct_count"],
        "current_item_id": queue_ids[0] if queue_ids else None,
    }
    if status is not None:
        changes["status"] = status
        if status in {"completed", "abandoned"}:
            changes["ended_at"] = datetime.now(timezone.utc).isoformat()
        elif status == "paused":
            changes["paused_at"] = datetime.now(timezone.utc).isoformat()
    return update_learning_session(int(session_id), **changes)


def get_published_learning_items_by_ids(item_ids: list[int]) -> list[dict]:
    """Load a saved session queue without exposing draft or archived catalogue items."""
    clean_ids = []
    for value in item_ids:
        try:
            item_id = int(value)
        except (TypeError, ValueError):
            continue
        if item_id > 0 and item_id not in clean_ids:
            clean_ids.append(item_id)
    if not clean_ids:
        return []
    return (
        supabase.table("learning_items").select("*")
        .eq("status", "published").in_("id", clean_ids).execute().data or []
    )


def get_resumable_learning_session(user_id: str, platform: str) -> dict | None:
    """Return the newest active/paused session for one user and platform."""
    if platform not in {"tg", "vk"}:
        raise ValueError("Unsupported platform")
    rows = (
        supabase.table("learning_sessions").select("*")
        .eq("user_id", user_id).eq("platform", platform)
        .in_("status", ["active", "paused"])
        .order("started_at", desc=True).limit(1).execute().data or []
    )
    return rows[0] if rows else None


def abandon_open_learning_sessions(user_id: str, platform: str) -> int:
    """Close any active/paused sessions before starting a fresh one."""
    if platform not in {"tg", "vk"}:
        raise ValueError("Unsupported platform")
    now = datetime.now(timezone.utc).isoformat()
    result = (
        supabase.table("learning_sessions")
        .update({"status": "abandoned", "ended_at": now, "updated_at": now})
        .eq("user_id", user_id).eq("platform", platform)
        .in_("status", ["active", "paused"]).execute()
    )
    return len(result.data or [])


def get_user_item_progress(user_id: str, item_ids: list[int] | None = None) -> list[dict]:
    query = supabase.table("user_item_progress").select("*").eq("user_id", user_id)
    if item_ids is not None:
        if not item_ids:
            return []
        query = query.in_("item_id", [int(item_id) for item_id in item_ids])
    return query.execute().data or []


def record_learning_item_answer(
    user_id: str,
    item_id: int,
    skill: str,
    is_correct: bool,
    response_text: str = "",
    expected_text: str = "",
    session_id: int | None = None,
    response_time_ms: int | None = None,
    metadata: dict | None = None,
) -> dict:
    """Append an answer event and update spaced-repetition mastery for one catalogue item."""
    allowed_skills = {"vocabulary", "phrases", "grammar", "listening", "speaking"}
    if skill not in allowed_skills:
        raise ValueError("Unknown learning skill")
    now = datetime.now(timezone.utc)
    rows = (
        supabase.table("user_item_progress").select("*")
        .eq("user_id", user_id).eq("item_id", int(item_id)).execute().data or []
    )
    previous = rows[0] if rows else {}
    old_streak = int(previous.get("correct_streak") or 0)
    old_mistakes = int(previous.get("mistakes_count") or 0)
    old_attempts = int(previous.get("total_attempts") or 0)
    old_correct = int(previous.get("correct_answers") or 0)
    old_mastery = int(previous.get("mastery_score") or 0)

    if is_correct:
        streak = old_streak + 1
        mistakes = old_mistakes
        in_pool = bool(previous.get("in_mistakes_pool")) and streak < 3
        from learning_runtime import review_interval_hours
        interval_hours = review_interval_hours(streak)
        mastery = min(100, old_mastery + (8 if old_attempts else 12))
    else:
        streak = 0
        mistakes = old_mistakes + 1
        in_pool = True
        interval_hours = 10 / 60
        mastery = max(0, old_mastery - 15)

    progress = {
        "user_id": user_id,
        "item_id": int(item_id),
        "correct_streak": streak,
        "mistakes_count": mistakes,
        "mastery_score": mastery,
        "in_mistakes_pool": in_pool,
        "total_attempts": old_attempts + 1,
        "correct_answers": old_correct + (1 if is_correct else 0),
        "next_review": (now + timedelta(hours=interval_hours)).isoformat(),
        "last_review_at": now.isoformat(),
        "updated_at": now.isoformat(),
    }
    supabase.table("answer_events").insert({
        "user_id": user_id,
        "item_id": int(item_id),
        "session_id": session_id,
        "skill": skill,
        "is_correct": bool(is_correct),
        "response_text": str(response_text or "")[:4000],
        "expected_text": str(expected_text or "")[:4000],
        "response_time_ms": response_time_ms,
        "metadata": metadata if isinstance(metadata, dict) else {},
    }).execute()
    saved = supabase.table("user_item_progress").upsert(
        progress, on_conflict="user_id,item_id"
    ).execute().data
    return saved[0] if saved else progress


def create_learning_session(
    user_id: str,
    platform: str,
    session_type: str,
    item_ids: list[int],
    state: dict | None = None,
) -> dict:
    if platform not in {"tg", "vk"}:
        raise ValueError("Unsupported platform")
    clean_ids = [int(item_id) for item_id in item_ids[:500]]
    now = datetime.now(timezone.utc).isoformat()
    result = supabase.table("learning_sessions").insert({
        "user_id": user_id,
        "platform": platform,
        "session_type": str(session_type or "mixed")[:40],
        "status": "active",
        "queue": clean_ids,
        "state": state if isinstance(state, dict) else {},
        "items_total": len(clean_ids),
        "started_at": now,
        "updated_at": now,
    }).execute()
    return result.data[0]


def update_learning_session(session_id: int, **changes) -> dict:
    allowed = {
        "status", "current_item_id", "queue", "state",
        "answered_count", "correct_count", "paused_at", "ended_at",
    }
    payload = {key: value for key, value in changes.items() if key in allowed}
    if not payload:
        raise ValueError("No supported session fields supplied")
    if "status" in payload and payload["status"] not in {"active", "paused", "completed", "abandoned"}:
        raise ValueError("Invalid session status")
    payload["updated_at"] = datetime.now(timezone.utc).isoformat()
    result = supabase.table("learning_sessions").update(payload).eq("id", int(session_id)).execute()
    if not result.data:
        raise ValueError("Learning session not found")
    return result.data[0]



def create_exam_attempt(user_id: str, session_id: int, period: str, total_questions: int) -> dict:
    if period not in {"today", "week", "two_weeks", "all"}:
        raise ValueError("Invalid exam period")
    result = supabase.table("exam_attempts").insert({
        "user_id": user_id,
        "session_id": int(session_id),
        "period": period,
        "total_questions": max(0, int(total_questions)),
        "started_at": datetime.now(timezone.utc).isoformat(),
    }).execute()
    return result.data[0]


def complete_exam_attempt(session_id: int, correct_answers: int, mistakes: int) -> dict | None:
    rows = (
        supabase.table("exam_attempts").select("*")
        .eq("session_id", int(session_id)).is_("completed_at", "null")
        .order("started_at", desc=True).limit(1).execute().data or []
    )
    if not rows:
        return None
    row = rows[0]
    now = datetime.now(timezone.utc).isoformat()
    from learning_runtime import exam_passed
    correct_answers = max(0, int(correct_answers))
    mistakes = max(0, int(mistakes))
    total = int(row.get("total_questions") or 0)
    passed = exam_passed(correct_answers, mistakes, total)
    result = supabase.table("exam_attempts").update({
        "correct_answers": correct_answers,
        "mistakes": mistakes,
        "passed": passed,
        "completed_at": now,
    }).eq("id", row["id"]).execute().data
    return result[0] if result else None



def _due_review_counts(progress, now, day_start) -> tuple[int, int]:
    """Count arrived reviews, and the subset strictly before the local midnight."""
    from lesson_engine import _parsed_review_time

    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    if day_start.tzinfo is None:
        day_start = day_start.replace(tzinfo=timezone.utc)
    due_count = 0
    overdue_count = 0
    for row in progress or []:
        parsed = _parsed_review_time(row.get("next_review") if isinstance(row, dict) else None)
        if parsed is None or parsed > now:
            continue
        due_count += 1
        if parsed < day_start:
            overdue_count += 1
    return due_count, overdue_count


def get_learning_statistics(user_id: str) -> dict:
    events = (
        supabase.table("answer_events").select("skill,is_correct,created_at")
        .eq("user_id", user_id).order("created_at", desc=True).limit(5000).execute().data or []
    )
    progress = (
        supabase.table("user_item_progress").select("mastery_score,in_mistakes_pool,next_review")
        .eq("user_id", user_id).execute().data or []
    )
    exams = (
        supabase.table("exam_attempts").select("*").eq("user_id", user_id)
        .not_.is_("completed_at", "null").order("completed_at", desc=True)
        .limit(10).execute().data or []
    )
    correct = sum(1 for row in events if row.get("is_correct"))
    skills = {}
    for row in events:
        skill = row.get("skill") or "other"
        entry = skills.setdefault(skill, {"attempts": 0, "correct": 0})
        entry["attempts"] += 1
        entry["correct"] += int(bool(row.get("is_correct")))
    zone = study_zone(get_user_study_timezone(user_id))
    now = datetime.now(zone)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    due_count, overdue_count = _due_review_counts(progress, now, day_start)
    return {
        "attempts": len(events),
        "correct": correct,
        "accuracy": round(correct * 100 / len(events), 1) if events else 0.0,
        "mastered_items": sum(1 for row in progress if int(row.get("mastery_score") or 0) >= 80),
        "mistakes_items": sum(1 for row in progress if row.get("in_mistakes_pool")),
        "due_count": due_count,
        "overdue_count": overdue_count,
        "skills": skills,
        "exams": exams,
    }


def get_user_skill_levels(user_id: str) -> list[dict]:
    return (
        supabase.table("user_skill_levels").select("*")
        .eq("user_id", user_id).execute().data or []
    )


def save_user_skill_level(user_id: str, skill: str, cefr_level: str, confidence: float, sample_count: int) -> dict:
    if skill not in {"vocabulary", "phrases", "grammar", "listening", "speaking"}:
        raise ValueError("Unknown learning skill")
    if cefr_level not in {"A1", "A2", "B1", "B2", "C1", "C2"}:
        raise ValueError("Unknown CEFR level")
    confidence = max(0.0, min(100.0, float(confidence)))
    payload = {
        "user_id": user_id,
        "skill": skill,
        "cefr_level": cefr_level,
        "confidence": confidence,
        "sample_count": max(0, int(sample_count)),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    result = supabase.table("user_skill_levels").upsert(
        payload, on_conflict="user_id,skill"
    ).execute().data
    return result[0] if result else payload


def refresh_user_skill_level(user_id: str, skill: str, window: int = 20) -> dict:
    """Re-estimate a skill only after at least ten new answers since last evaluation."""
    from lesson_engine import estimate_skill_level

    allowed = {"vocabulary", "phrases", "grammar", "listening", "speaking"}
    if skill not in allowed:
        raise ValueError("Unknown learning skill")
    current_rows = (
        supabase.table("user_skill_levels").select("*")
        .eq("user_id", user_id).eq("skill", skill).limit(1).execute().data or []
    )
    current = current_rows[0] if current_rows else {}
    new_query = (
        supabase.table("answer_events").select("id,is_correct,created_at")
        .eq("user_id", user_id).eq("skill", skill)
    )
    if current.get("updated_at"):
        new_query = new_query.gt("created_at", current["updated_at"])
    new_events = new_query.order("created_at", desc=False).limit(50).execute().data or []
    if len(new_events) < 10:
        return current or {
            "user_id": user_id, "skill": skill, "cefr_level": "A1",
            "confidence": 0, "sample_count": 0,
        }

    recent_events = (
        supabase.table("answer_events").select("is_correct")
        .eq("user_id", user_id).eq("skill", skill)
        .order("created_at", desc=True).limit(max(10, min(int(window), 50)))
        .execute().data or []
    )
    results = [bool(row.get("is_correct")) for row in reversed(recent_events)]
    level, confidence, _ = estimate_skill_level(
        current.get("cefr_level") or "A1", results
    )
    return save_user_skill_level(
        user_id, skill, level, confidence,
        int(current.get("sample_count") or 0) + len(new_events),
    )

_TIMEZONE_LABELS = {
    "Europe/Moscow": "Москва",
    "Europe/Berlin": "Берлин",
    "UTC": "UTC",
}


def timezone_label(name: str | None) -> str:
    """Russian name of a study zone. An unknown saved value falls back to Moscow."""
    try:
        key = canonical_timezone(name or DEFAULT_STUDY_TIMEZONE)
    except ValueError:
        key = DEFAULT_STUDY_TIMEZONE
    return _TIMEZONE_LABELS.get(key, key)


def describe_study_reminder(user: dict) -> str:
    """Say whether the daily reminder is on, and name its clock and zone."""
    if not bool(user.get("study_reminder_enabled")):
        return "Уведомления выключены."
    when = str(user.get("study_reminder_time") or "").strip() or "19:00"
    zone = timezone_label(user.get("study_reminder_timezone"))
    return f"Уведомления включены: каждый день в {when} ({zone})."


def set_study_reminder(user_id: str, enabled: bool, reminder_time: str = "19:00", timezone_name: str = DEFAULT_STUDY_TIMEZONE) -> dict:
    """Save a user's daily reminder preference."""
    payload = {"study_reminder_enabled": enabled}
    if enabled:
        timezone_name = canonical_timezone(timezone_name)
        if len(reminder_time) != 5 or reminder_time[2] != ":":
            raise ValueError("Время должно быть в формате ЧЧ:ММ")
        try:
            hour, minute = (int(part) for part in reminder_time.split(":"))
        except ValueError:
            raise ValueError("Время должно быть в формате ЧЧ:ММ")
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError("Время должно быть в формате ЧЧ:ММ")
        payload.update({
            "study_reminder_time": reminder_time,
            "study_reminder_timezone": timezone_name,
        })
    result = supabase.table("users").update(payload).eq("id", user_id).execute()
    settings_payload = {
        "user_id": user_id,
        "timezone": timezone_name if enabled else get_user_study_timezone(user_id),
        "notifications_enabled": bool(enabled),
    }
    if enabled:
        settings_payload["notification_time"] = reminder_time
    supabase.table("user_settings").upsert(settings_payload, on_conflict="user_id").execute()
    return result.data[0] if result.data else payload


def set_study_timezone(user_id: str, timezone_name: str) -> dict:
    """Change only the study timezone. The reminder stays on or off as it was."""
    timezone_name = canonical_timezone(timezone_name)
    result = supabase.table("users").update({
        "study_reminder_timezone": timezone_name,
    }).eq("id", user_id).execute()
    saved = result.data[0] if result.data else {}
    existing = (
        supabase.table("user_settings").select("user_id")
        .eq("user_id", user_id).limit(1).execute().data or []
    )
    settings_payload = {"user_id": user_id, "timezone": timezone_name}
    if not existing and saved:
        settings_payload["notifications_enabled"] = bool(saved.get("study_reminder_enabled"))
        if saved.get("study_reminder_time"):
            settings_payload["notification_time"] = saved["study_reminder_time"]
    supabase.table("user_settings").upsert(settings_payload, on_conflict="user_id").execute()
    return saved or {"study_reminder_timezone": timezone_name}


def get_reminder_users() -> list[dict]:
    return supabase.table("users").select(
        "id,tg_id,vk_id,study_reminder_enabled,study_reminder_time,study_reminder_timezone,last_reminder_date"
    ).eq("study_reminder_enabled", True).execute().data or []


def get_preferred_level(user_id: str) -> str:
    rows = (
        supabase.table("user_settings").select("preferences")
        .eq("user_id", user_id).limit(1).execute().data or []
    )
    prefs = rows[0].get("preferences") if rows else {}
    if isinstance(prefs, str):
        try:
            prefs = json.loads(prefs)
        except (TypeError, ValueError):
            prefs = {}
    level = str((prefs or {}).get("preferred_level") or "").upper()
    return level if level in {"A1", "A2", "B1", "B2", "C1", "C2"} else ""


def set_preferred_level(user_id: str, level: str) -> dict:
    chosen = str(level or "").upper()
    if chosen not in {"A1", "A2", "B1", "B2", "C1", "C2"}:
        raise ValueError("Уровень должен быть A1–C2")
    existing = (
        supabase.table("user_settings").select("*")
        .eq("user_id", user_id).limit(1).execute().data or []
    )
    prefs = dict(existing[0].get("preferences") or {}) if existing else {}
    if not isinstance(prefs, dict):
        prefs = {}
    prefs["preferred_level"] = chosen
    payload = {
        "user_id": user_id,
        "preferences": prefs,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    if existing:
        timezone_name = existing[0].get("timezone") or DEFAULT_STUDY_TIMEZONE
        payload["timezone"] = timezone_name
        payload["notifications_enabled"] = bool(existing[0].get("notifications_enabled"))
        if existing[0].get("notification_time"):
            payload["notification_time"] = existing[0]["notification_time"]
    result = supabase.table("user_settings").upsert(payload, on_conflict="user_id").execute()
    return result.data[0] if result.data else payload


def get_active_course_title(user_id: str) -> str:
    rows = (
        supabase.table("learning_sessions").select("state")
        .eq("user_id", user_id).order("started_at", desc=True).limit(5).execute().data or []
    )
    for row in rows:
        state = row.get("state") if isinstance(row.get("state"), dict) else {}
        course_id = state.get("course_id")
        if not course_id:
            continue
        courses = (
            supabase.table("learning_courses").select("title")
            .eq("id", int(course_id)).limit(1).execute().data or []
        )
        if courses:
            return str(courses[0].get("title") or "").strip()
    return ""


def get_ai_tutor_session(session_key: str) -> dict | None:
    rows = (
        supabase.table("ai_tutor_sessions").select("*")
        .eq("session_key", str(session_key)).limit(1).execute().data or []
    )
    return rows[0] if rows else None


def save_ai_tutor_session(
    session_key: str,
    history: list,
    user_id: str | None = None,
    mode: str = "free",
    dialogue_item_id: int | None = None,
) -> dict:
    payload = {
        "session_key": str(session_key),
        "history": list(history or [])[-40:],
        "mode": str(mode or "free")[:40],
        "dialogue_item_id": int(dialogue_item_id) if dialogue_item_id else None,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    if user_id:
        payload["user_id"] = user_id
    existing = get_ai_tutor_session(session_key)
    if existing:
        result = supabase.table("ai_tutor_sessions").update(payload).eq("id", existing["id"]).execute()
        return result.data[0] if result.data else {**existing, **payload}
    result = supabase.table("ai_tutor_sessions").insert(payload).execute()
    return result.data[0] if result.data else payload


def clear_ai_tutor_session(session_key: str) -> None:
    supabase.table("ai_tutor_sessions").delete().eq("session_key", str(session_key)).execute()


def tutor_context(user_id: str, dialogue_item: dict | None = None) -> dict:
    """Facts injected into the AI tutor system prompt."""
    levels = get_user_skill_levels(user_id)
    preferred = get_preferred_level(user_id)
    speaking = next((row for row in levels if row.get("skill") == "speaking"), None)
    sample = speaking or (max(levels, key=lambda row: float(row.get("confidence") or 0)) if levels else None)
    cefr = str((sample or {}).get("cefr_level") or preferred or "A1")
    progress = get_user_item_progress(user_id)
    mistake_ids = [int(row["item_id"]) for row in progress if row.get("in_mistakes_pool") and row.get("item_id") is not None]
    mistakes = []
    if mistake_ids:
        items = get_published_learning_items_by_ids(mistake_ids[:8])
        mistakes = [
            f"{item.get('title') or ''} — {item.get('translation') or item.get('item_type') or ''}".strip(" —")
            for item in items
        ]
    roleplay = None
    if dialogue_item and dialogue_item.get("item_type") == "dialogue":
        content = dialogue_item.get("content") if isinstance(dialogue_item.get("content"), dict) else {}
        lines = content.get("lines") if isinstance(content.get("lines"), list) else []
        script = []
        for line in lines[:20]:
            if isinstance(line, dict):
                script.append(f"{line.get('speaker') or 'Speaker'}: {line.get('text') or ''}")
            else:
                script.append(str(line))
        roleplay = {
            "title": str(dialogue_item.get("title") or dialogue_item.get("body") or "Dialogue"),
            "script": "\n".join(script),
        }
    return {
        "cefr_level": cefr,
        "mistakes": mistakes,
        "course_title": get_active_course_title(user_id),
        "roleplay": roleplay,
    }


def mark_reminder_sent(user_id: str, local_date: str):
    supabase.table("users").update({"last_reminder_date": local_date}).eq("id", user_id).execute()


def _user_search_haystack(row: dict) -> str:
    return " ".join(str(row.get(key) or "") for key in ("id", "tg_id", "vk_id")).lower()


def list_admin_users(q: str = "", platform: str = "", reminder: str = "") -> list[dict]:
    """All learner accounts, newest first. Search and filters stay in Python for SQLite."""
    rows = supabase.table("users").select("*").order("created_at", desc=True).execute().data or []
    needle = (q or "").strip().lower()
    platform = (platform or "").strip().lower()
    reminder = (reminder or "").strip().lower()
    out = []
    for row in rows:
        if platform == "tg" and not row.get("tg_id"):
            continue
        if platform == "vk" and not row.get("vk_id"):
            continue
        if platform == "linked" and not (row.get("tg_id") and row.get("vk_id")):
            continue
        if reminder == "on" and not row.get("study_reminder_enabled"):
            continue
        if reminder == "off" and row.get("study_reminder_enabled"):
            continue
        if needle and needle not in _user_search_haystack(row):
            continue
        out.append(row)
    return out


def users_overview(rows: list[dict] | None = None) -> dict:
    rows = rows if rows is not None else list_admin_users()
    return {
        "total": len(rows),
        "telegram": sum(1 for row in rows if row.get("tg_id")),
        "vk": sum(1 for row in rows if row.get("vk_id")),
        "linked": sum(1 for row in rows if row.get("tg_id") and row.get("vk_id")),
        "reminders": sum(1 for row in rows if row.get("study_reminder_enabled")),
    }


def attach_user_activity(users: list[dict]) -> list[dict]:
    """Add answer/session totals for the current page of users."""
    ids = [row["id"] for row in users if row.get("id")]
    if not ids:
        return users
    events = (
        supabase.table("answer_events").select("user_id,is_correct,created_at")
        .in_("user_id", ids).execute().data or []
    )
    sessions = (
        supabase.table("learning_sessions").select("user_id,status")
        .in_("user_id", ids).execute().data or []
    )
    by_events = {}
    for event in events:
        entry = by_events.setdefault(event["user_id"], {"attempts": 0, "correct": 0, "last_answer_at": None})
        entry["attempts"] += 1
        entry["correct"] += int(bool(event.get("is_correct")))
        stamp = event.get("created_at")
        if stamp and (not entry["last_answer_at"] or str(stamp) > str(entry["last_answer_at"])):
            entry["last_answer_at"] = stamp
    by_sessions = {}
    for session in sessions:
        entry = by_sessions.setdefault(session["user_id"], {"sessions": 0, "open_sessions": 0})
        entry["sessions"] += 1
        if session.get("status") in {"active", "paused"}:
            entry["open_sessions"] += 1
    for row in users:
        stats = by_events.get(row["id"], {"attempts": 0, "correct": 0, "last_answer_at": None})
        sess = by_sessions.get(row["id"], {"sessions": 0, "open_sessions": 0})
        attempts = int(stats["attempts"])
        row["activity"] = {
            "attempts": attempts,
            "correct": int(stats["correct"]),
            "accuracy": round(stats["correct"] * 100 / attempts, 1) if attempts else 0.0,
            "last_answer_at": stats["last_answer_at"],
            "sessions": int(sess["sessions"]),
            "open_sessions": int(sess["open_sessions"]),
            "linked": bool(row.get("tg_id") and row.get("vk_id")),
        }
    return users


def _item_lookup(item_ids) -> dict:
    clean = []
    for value in item_ids or []:
        try:
            item_id = int(value)
        except (TypeError, ValueError):
            continue
        if item_id > 0 and item_id not in clean:
            clean.append(item_id)
    if not clean:
        return {}
    rows = (
        supabase.table("learning_items").select("id,title,item_type,level")
        .in_("id", clean).execute().data or []
    )
    return {int(row["id"]): row for row in rows}


def get_admin_user(user_id: str) -> dict | None:
    """Full learner card for the administration panel."""
    rows = supabase.table("users").select("*").eq("id", user_id).limit(1).execute().data or []
    if not rows:
        return None
    user = rows[0]
    stats = get_learning_statistics(user_id)
    levels = get_user_skill_levels(user_id)
    events = (
        supabase.table("answer_events").select("*")
        .eq("user_id", user_id).order("created_at", desc=True).limit(50).execute().data or []
    )
    sessions = (
        supabase.table("learning_sessions")
        .select("id,platform,session_type,status,answered_count,correct_count,items_total,started_at,ended_at,updated_at")
        .eq("user_id", user_id).order("started_at", desc=True).limit(20).execute().data or []
    )
    titles = _item_lookup([row.get("item_id") for row in events])
    for event in events:
        item = titles.get(int(event["item_id"])) if event.get("item_id") is not None else None
        event["item_title"] = (item or {}).get("title") or ""
        event["item_type"] = (item or {}).get("item_type") or ""
    return {
        "user": user,
        "stats": stats,
        "levels": levels,
        "events": events,
        "sessions": sessions,
        "exams": stats.get("exams") or [],
    }


def update_admin_user_settings(user_id: str, enabled: bool, reminder_time: str, timezone_name: str) -> dict:
    if not supabase.table("users").select("id").eq("id", user_id).limit(1).execute().data:
        raise KeyError("user")
    timezone_name = canonical_timezone(timezone_name or DEFAULT_STUDY_TIMEZONE)
    set_study_timezone(user_id, timezone_name)
    return set_study_reminder(user_id, bool(enabled), reminder_time or "19:00", timezone_name)


def delete_admin_user(user_id: str) -> bool:
    """Remove a learner and every progress row that points at them."""
    if not supabase.table("users").select("id").eq("id", user_id).limit(1).execute().data:
        return False
    for table in (
        "answer_events",
        "user_item_progress",
        "learning_sessions",
        "exam_attempts",
        "user_skill_levels",
        "user_settings",
    ):
        supabase.table(table).delete().eq("user_id", user_id).execute()
    supabase.table("users").delete().eq("id", user_id).execute()
    return True
