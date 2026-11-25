import os
import random
from datetime import datetime, timedelta, timezone
from supabase import create_client, Client
from dotenv import load_dotenv

load_dotenv()

supabase: Client = create_client(os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_KEY"))


def get_or_create_user(platform: str, external_id: str | int) -> dict:
    col = "tg_id" if platform == "tg" else "vk_id"
    val = int(external_id) if platform == "tg" else str(external_id)

    res = supabase.table("users").select("*").eq(col, val).execute()
    if res.data:
        return res.data[0]

    new_user = supabase.table("users").insert({col: val}).execute()
    return new_user.data[0]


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


def _merge_progress(source_user_id: str, target_user_id: str):
    """Merge progress without losing spaced-repetition timestamps."""
    if source_user_id == target_user_id:
        return

    src_rows = supabase.table("user_progress").select("*").eq("user_id", source_user_id).execute().data or []
    tgt_rows = supabase.table("user_progress").select("*").eq("user_id", target_user_id).execute().data or []
    tgt_map = {r["word_id"]: r for r in tgt_rows}

    for source in src_rows:
        word_id = source["word_id"]
        if word_id not in tgt_map:
            supabase.table("user_progress").update({
                "user_id": target_user_id
            }).eq("id", source["id"]).execute()
            continue

        target = tgt_map[word_id]
        merged_streak = max(target.get("correct_streak") or 0, source.get("correct_streak") or 0)
        merged_mistakes = (target.get("mistakes_count") or 0) + (source.get("mistakes_count") or 0)
        merged_in_pool = bool(target.get("in_mistakes_pool") or source.get("in_mistakes_pool"))

        next_values = [value for value in (target.get("next_review"), source.get("next_review")) if value]
        merged_next_review = min(next_values, key=_progress_datetime) if next_values else None
        last_values = [value for value in (target.get("last_review_at"), source.get("last_review_at")) if value]
        merged_last_review = max(last_values, key=_progress_datetime) if last_values else None

        supabase.table("user_progress").update({
            "correct_streak": merged_streak,
            "mistakes_count": merged_mistakes,
            "in_mistakes_pool": merged_in_pool,
            "next_review": merged_next_review,
            "last_review_at": merged_last_review,
        }).eq("id", target["id"]).execute()

        supabase.table("user_progress").delete().eq("id", source["id"]).execute()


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
            "study_reminder_timezone": temp_tg_user.get("study_reminder_timezone") or "Europe/Berlin",
            "last_reminder_date": temp_tg_user.get("last_reminder_date"),
        })
    supabase.table("users").update(target_update).eq("id", target_user["id"]).execute()

    if temp_tg_user:
        _merge_progress(temp_tg_user["id"], target_user["id"])
        supabase.table("users").delete().eq("id", temp_tg_user["id"]).execute()

    return True, "Аккаунт успешно привязан! Теперь прогресс в Telegram и VK WorkSpace общий."


def get_all_words() -> list[dict]:
    return supabase.table("words").select("*").execute().data


def get_user_stats(user_id: str) -> dict:
    all_words = get_all_words()
    prog = supabase.table("user_progress").select("*").eq("user_id", user_id).execute().data or []
    now = datetime.now(timezone.utc)
    learned = sum(1 for p in prog if (p.get("correct_streak") or 0) >= 3)
    mistakes = sum(1 for p in prog if p.get("in_mistakes_pool"))
    due = sum(
        1 for p in prog
        if p.get("next_review") and _progress_datetime(p["next_review"]) <= now
    )
    return {
        "total": len(all_words),
        "learned": learned,
        "mistakes": mistakes,
        "due": due,
        "new": max(0, len(all_words) - len(prog)),
    }


def _progress_datetime(value):
    if not value:
        return datetime.min.replace(tzinfo=timezone.utc)
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def get_lesson_words(user_id: str, mode: str = "sprint", limit: int = 5) -> list[dict]:
    """Select overdue words first and revisit old learned words when caught up."""
    all_words = {w["id"]: w for w in get_all_words()}
    progress = supabase.table("user_progress").select("*").eq("user_id", user_id).execute().data or []
    now = datetime.now(timezone.utc)
    progress_by_word = {p["word_id"]: p for p in progress}
    known = [(p, all_words[p["word_id"]]) for p in progress if p["word_id"] in all_words]

    if mode == "mistakes":
        selected = [(p, w) for p, w in known if p.get("in_mistakes_pool")]
        selected.sort(key=lambda item: (_progress_datetime(item[0].get("next_review")), -item[0].get("mistakes_count", 0)))
        return [w for _, w in selected[:limit]]
    if mode == "hardest":
        selected = sorted(known, key=lambda item: (-(item[0].get("mistakes_count") or 0), _progress_datetime(item[0].get("last_review_at"))))
        return [w for p, w in selected if p.get("mistakes_count", 0) > 0][:limit]
    if mode == "exam":
        pool = list(all_words.values())
        random.shuffle(pool)
        return pool[:limit]

    due = [(p, w) for p, w in known if _progress_datetime(p.get("next_review")) <= now]
    due.sort(key=lambda item: (
        not item[0].get("in_mistakes_pool", False),
        _progress_datetime(item[0].get("next_review")),
        -item[0].get("mistakes_count", 0),
    ))
    if mode == "review":
        candidates = due + [(p, w) for p, w in known if w["id"] not in {x[1]["id"] for x in due}]
        candidates.sort(key=lambda item: (
            not item[0].get("in_mistakes_pool", False),
            _progress_datetime(item[0].get("next_review")) > now,
            _progress_datetime(item[0].get("last_review_at")),
        ))
        return [w for _, w in candidates[:limit]]

    selected = [w for _, w in due[:limit]]
    new_words = [w for wid, w in all_words.items() if wid not in progress_by_word]
    selected.extend(new_words[:max(0, limit - len(selected))])
    if len(selected) < limit:
        selected_ids = {w["id"] for w in selected}
        old_known = [(p, w) for p, w in known if w["id"] not in selected_ids]
        old_known.sort(key=lambda item: _progress_datetime(item[0].get("last_review_at")))
        selected.extend(w for _, w in old_known[:limit - len(selected)])
    return selected

def record_answer(user_id: str, word_id: int, is_correct: bool):
    res = supabase.table("user_progress").select("*").eq("user_id", user_id).eq("word_id", word_id).execute().data
    now = datetime.now(timezone.utc)

    if not res:
        data = {
            "user_id": user_id,
            "word_id": word_id,
            "correct_streak": 1 if is_correct else 0,
            "mistakes_count": 0 if is_correct else 1,
            "in_mistakes_pool": not is_correct,
            "next_review": (now + timedelta(hours=12) if is_correct else now + timedelta(minutes=10)).isoformat(),
            "last_review_at": now.isoformat()
        }
        supabase.table("user_progress").insert(data).execute()
        return

    row = res[0]
    if is_correct:
        new_streak = (row.get("correct_streak") or 0) + 1
        in_mistakes = row["in_mistakes_pool"] if new_streak < 3 else False
        hours = [12, 24, 72, 168, 336, 720][min(new_streak - 1, 5)]
        supabase.table("user_progress").update({
            "correct_streak": new_streak,
            "in_mistakes_pool": in_mistakes,
            "last_review_at": now.isoformat(),
            "next_review": (now + timedelta(hours=hours)).isoformat()
        }).eq("id", row["id"]).execute()
    else:
        supabase.table("user_progress").update({
            "correct_streak": 0,
            "mistakes_count": (row.get("mistakes_count") or 0) + 1,
            "in_mistakes_pool": True,
            "last_review_at": now.isoformat(),
            "next_review": (now + timedelta(minutes=10)).isoformat()
        }).eq("id", row["id"]).execute()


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


def get_all_published_learning_items(page_size: int = 500) -> list[dict]:
    """Fetch the complete published catalogue in bounded pages."""
    page_size = max(50, min(int(page_size), 1000))
    rows = []
    start = 0
    while True:
        batch = (
            supabase.table("learning_items").select("*")
            .eq("status", "published").order("id")
            .range(start, start + page_size - 1).execute().data or []
        )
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
    if settings and settings[0].get("timezone"):
        return str(settings[0]["timezone"])
    rows = (
        supabase.table("users").select("study_reminder_timezone")
        .eq("id", user_id).limit(1).execute().data or []
    )
    return str(rows[0].get("study_reminder_timezone") or "Europe/Berlin") if rows else "Europe/Berlin"


def get_recently_studied_item_ids(user_id: str, period: str, timezone_name: str = "Europe/Berlin") -> list[int]:
    """Return catalogue item IDs answered by this learner in the selected exam window."""
    from zoneinfo import ZoneInfo
    if period not in {"today", "week", "two_weeks"}:
        raise ValueError("Unsupported recent-study period")
    try:
        zone = ZoneInfo(timezone_name)
    except Exception:
        zone = ZoneInfo("Europe/Berlin")
    now = datetime.now(zone)
    if period == "today":
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    else:
        start = now - timedelta(days=7 if period == "week" else 14)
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
        interval_hours = (12, 24, 72, 168, 336, 720)[min(streak - 1, 5)]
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
    result = supabase.table("learning_sessions").insert({
        "user_id": user_id,
        "platform": platform,
        "session_type": str(session_type or "mixed")[:40],
        "status": "active",
        "queue": clean_ids,
        "state": state if isinstance(state, dict) else {},
        "items_total": len(clean_ids),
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
    correct_answers = max(0, int(correct_answers))
    mistakes = max(0, int(mistakes))
    total = int(row.get("total_questions") or 0)
    passed = (correct_answers + mistakes >= total) and mistakes <= 2
    result = supabase.table("exam_attempts").update({
        "correct_answers": correct_answers,
        "mistakes": mistakes,
        "passed": passed,
        "completed_at": now,
    }).eq("id", row["id"]).execute().data
    return result[0] if result else None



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
    return {
        "attempts": len(events),
        "correct": correct,
        "accuracy": round(correct * 100 / len(events), 1) if events else 0.0,
        "mastered_items": sum(1 for row in progress if int(row.get("mastery_score") or 0) >= 80),
        "mistakes_items": sum(1 for row in progress if row.get("in_mistakes_pool")),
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

def add_new_word(phrase: str, transcription: str, translation: str, example: str, example_translation: str = ""):
    supabase.table("words").insert({
        "phrase": phrase.strip(),
        "transcription": transcription.strip(),
        "translation": translation.strip(),
        "example": example.strip(),
        "example_translation": example_translation.strip()
    }).execute()


def set_study_reminder(user_id: str, enabled: bool, reminder_time: str = "19:00", timezone_name: str = "Europe/Berlin") -> dict:
    """Save a user's daily reminder preference."""
    payload = {"study_reminder_enabled": enabled}
    if enabled:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        try:
            ZoneInfo(timezone_name)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("Неизвестный часовой пояс. Например: Europe/Berlin")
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


def get_reminder_users() -> list[dict]:
    return supabase.table("users").select(
        "id,tg_id,vk_id,study_reminder_enabled,study_reminder_time,study_reminder_timezone,last_reminder_date"
    ).eq("study_reminder_enabled", True).execute().data or []


def mark_reminder_sent(user_id: str, local_date: str):
    supabase.table("users").update({"last_reminder_date": local_date}).eq("id", user_id).execute()
