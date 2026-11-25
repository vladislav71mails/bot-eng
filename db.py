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
    """Переносит прогресс со старого TG-профиля в целевой объединённый профиль."""
    if source_user_id == target_user_id:
        return

    src_rows = supabase.table("user_progress").select("*").eq("user_id", source_user_id).execute().data
    tgt_rows = supabase.table("user_progress").select("*").eq("user_id", target_user_id).execute().data
    tgt_map = {r["word_id"]: r for r in tgt_rows}

    for s in src_rows:
        wid = s["word_id"]
        if wid not in tgt_map:
            supabase.table("user_progress").update({
                "user_id": target_user_id
            }).eq("id", s["id"]).execute()
        else:
            t = tgt_map[wid]
            merged_streak = max(t["correct_streak"], s["correct_streak"])
            merged_mistakes = t["mistakes_count"] + s["mistakes_count"]
            merged_in_pool = t["in_mistakes_pool"] or s["in_mistakes_pool"]
            merged_next_rev = min(t["next_review"], s["next_review"])

            supabase.table("user_progress").update({
                "correct_streak": merged_streak,
                "mistakes_count": merged_mistakes,
                "in_mistakes_pool": merged_in_pool,
                "next_review": merged_next_rev
            }).eq("id", t["id"]).execute()

            supabase.table("user_progress").delete().eq("id", s["id"]).execute()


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
    if not expires_raw or datetime.fromisoformat(expires_raw) < now:
        return False, "Срок действия кода истёк (10 минут). Сгенерируйте новый в VK WorkSpace."

    # Если этот tg_user_id уже был привязан к другой строке — отвязываем
    already = supabase.table("users").select("*").eq("tg_id", int(tg_user_id)).execute().data
    temp_tg_user = None
    for row in already:
        if row["id"] != target_user["id"]:
            temp_tg_user = row
            supabase.table("users").update({"tg_id": None}).eq("id", row["id"]).execute()

    # Привязываем Telegram к строке VK и сбрасываем использованный код
    supabase.table("users").update({
        "tg_id": int(tg_user_id),
        "link_code": None,
        "link_code_expires_at": None
    }).eq("id", target_user["id"]).execute()

    if temp_tg_user:
        _merge_progress(temp_tg_user["id"], target_user["id"])
        supabase.table("users").delete().eq("id", temp_tg_user["id"]).execute()

    return True, "Аккаунт успешно привязан! Теперь прогресс в Telegram и VK WorkSpace общий."


def get_all_words() -> list[dict]:
    return supabase.table("words").select("*").execute().data


def get_user_stats(user_id: str) -> dict:
    all_words = get_all_words()
    prog = supabase.table("user_progress").select("*").eq("user_id", user_id).execute().data

    learned = sum(1 for p in prog if p["correct_streak"] >= 3)
    mistakes = sum(1 for p in prog if p["in_mistakes_pool"])
    return {
        "total": len(all_words),
        "learned": learned,
        "mistakes": mistakes
    }


def get_lesson_words(user_id: str, mode: str = "sprint", limit: int = 5) -> list[dict]:
    all_words = {w["id"]: w for w in get_all_words()}
    prog_res = supabase.table("user_progress").select("*").eq("user_id", user_id).execute().data
    prog_map = {p["word_id"]: p for p in prog_res}
    now = datetime.now(timezone.utc)

    if mode == "mistakes":
        mistake_ids = [p["word_id"] for p in prog_res if p["in_mistakes_pool"]]
        return [all_words[wid] for wid in mistake_ids if wid in all_words][:limit]

    if mode == "hardest":
        sorted_prog = sorted(prog_res, key=lambda x: x["mistakes_count"], reverse=True)
        hard_ids = [p["word_id"] for p in sorted_prog if p["mistakes_count"] > 0]
        return [all_words[wid] for wid in hard_ids if wid in all_words][:limit]

    if mode == "exam":
        words_list = list(all_words.values())
        random.shuffle(words_list)
        return words_list[:20]

    due_words = []
    new_words = []
    for wid, word in all_words.items():
        if wid not in prog_map:
            new_words.append(word)
        else:
            next_rev = datetime.fromisoformat(prog_map[wid]["next_review"])
            if next_rev <= now:
                due_words.append(word)

    random.shuffle(due_words)
    random.shuffle(new_words)
    selected = (due_words + new_words)[:limit]

    if not selected:
        selected = random.sample(list(all_words.values()), min(limit, len(all_words)))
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
            "next_review": (now + timedelta(hours=12 if is_correct else 0)).isoformat()
        }
        supabase.table("user_progress").insert(data).execute()
        return

    row = res[0]
    if is_correct:
        new_streak = row["correct_streak"] + 1
        in_mistakes = row["in_mistakes_pool"] if new_streak < 3 else False
        hours = [12, 24, 72, 168, 336][min(new_streak - 1, 4)]
        supabase.table("user_progress").update({
            "correct_streak": new_streak,
            "in_mistakes_pool": in_mistakes,
            "next_review": (now + timedelta(hours=hours)).isoformat()
        }).eq("id", row["id"]).execute()
    else:
        supabase.table("user_progress").update({
            "correct_streak": 0,
            "mistakes_count": row["mistakes_count"] + 1,
            "in_mistakes_pool": True,
            "next_review": now.isoformat()
        }).eq("id", row["id"]).execute()


def add_new_word(phrase: str, transcription: str, translation: str, example: str, example_translation: str = ""):
    supabase.table("words").insert({
        "phrase": phrase.strip(),
        "transcription": transcription.strip(),
        "translation": translation.strip(),
        "example": example.strip(),
        "example_translation": example_translation.strip()
    }).execute()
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
    """Переносит прогресс со старого TG-профиля в целевой объединённый профиль."""
    if source_user_id == target_user_id:
        return

    src_rows = supabase.table("user_progress").select("*").eq("user_id", source_user_id).execute().data
    tgt_rows = supabase.table("user_progress").select("*").eq("user_id", target_user_id).execute().data
    tgt_map = {r["word_id"]: r for r in tgt_rows}

    for s in src_rows:
        wid = s["word_id"]
        if wid not in tgt_map:
            supabase.table("user_progress").update({
                "user_id": target_user_id
            }).eq("id", s["id"]).execute()
        else:
            t = tgt_map[wid]
            merged_streak = max(t["correct_streak"], s["correct_streak"])
            merged_mistakes = t["mistakes_count"] + s["mistakes_count"]
            merged_in_pool = t["in_mistakes_pool"] or s["in_mistakes_pool"]
            merged_next_rev = min(t["next_review"], s["next_review"])

            supabase.table("user_progress").update({
                "correct_streak": merged_streak,
                "mistakes_count": merged_mistakes,
                "in_mistakes_pool": merged_in_pool,
                "next_review": merged_next_rev
            }).eq("id", t["id"]).execute()

            supabase.table("user_progress").delete().eq("id", s["id"]).execute()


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
    if not expires_raw or datetime.fromisoformat(expires_raw) < now:
        return False, "Срок действия кода истёк (10 минут). Сгенерируйте новый в VK WorkSpace."

    # Если этот tg_user_id уже был привязан к другой строке — отвязываем
    already = supabase.table("users").select("*").eq("tg_id", int(tg_user_id)).execute().data
    temp_tg_user = None
    for row in already:
        if row["id"] != target_user["id"]:
            temp_tg_user = row
            supabase.table("users").update({"tg_id": None}).eq("id", row["id"]).execute()

    # Привязываем Telegram к строке VK и сбрасываем использованный код
    supabase.table("users").update({
        "tg_id": int(tg_user_id),
        "link_code": None,
        "link_code_expires_at": None
    }).eq("id", target_user["id"]).execute()

    if temp_tg_user:
        _merge_progress(temp_tg_user["id"], target_user["id"])
        supabase.table("users").delete().eq("id", temp_tg_user["id"]).execute()

    return True, "Аккаунт успешно привязан! Теперь прогресс в Telegram и VK WorkSpace общий."


def get_all_words() -> list[dict]:
    return supabase.table("words").select("*").execute().data


def get_user_stats(user_id: str) -> dict:
    all_words = get_all_words()
    prog = supabase.table("user_progress").select("*").eq("user_id", user_id).execute().data

    learned = sum(1 for p in prog if p["correct_streak"] >= 3)
    mistakes = sum(1 for p in prog if p["in_mistakes_pool"])
    return {
        "total": len(all_words),
        "learned": learned,
        "mistakes": mistakes
    }


def get_lesson_words(user_id: str, mode: str = "sprint", limit: int = 5) -> list[dict]:
    all_words = {w["id"]: w for w in get_all_words()}
    prog_res = supabase.table("user_progress").select("*").eq("user_id", user_id).execute().data
    prog_map = {p["word_id"]: p for p in prog_res}
    now = datetime.now(timezone.utc)

    if mode == "mistakes":
        mistake_ids = [p["word_id"] for p in prog_res if p["in_mistakes_pool"]]
        return [all_words[wid] for wid in mistake_ids if wid in all_words][:limit]

    if mode == "hardest":
        sorted_prog = sorted(prog_res, key=lambda x: x["mistakes_count"], reverse=True)
        hard_ids = [p["word_id"] for p in sorted_prog if p["mistakes_count"] > 0]
        return [all_words[wid] for wid in hard_ids if wid in all_words][:limit]

    if mode == "exam":
        words_list = list(all_words.values())
        random.shuffle(words_list)
        return words_list[:20]

    due_words = []
    new_words = []
    for wid, word in all_words.items():
        if wid not in prog_map:
            new_words.append(word)
        else:
            next_rev = datetime.fromisoformat(prog_map[wid]["next_review"])
            if next_rev <= now:
                due_words.append(word)

    random.shuffle(due_words)
    random.shuffle(new_words)
    selected = (due_words + new_words)[:limit]

    if not selected:
        selected = random.sample(list(all_words.values()), min(limit, len(all_words)))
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
            "next_review": (now + timedelta(hours=12 if is_correct else 0)).isoformat()
        }
        supabase.table("user_progress").insert(data).execute()
        return

    row = res[0]
    if is_correct:
        new_streak = row["correct_streak"] + 1
        in_mistakes = row["in_mistakes_pool"] if new_streak < 3 else False
        hours = [12, 24, 72, 168, 336][min(new_streak - 1, 4)]
        supabase.table("user_progress").update({
            "correct_streak": new_streak,
            "in_mistakes_pool": in_mistakes,
            "next_review": (now + timedelta(hours=hours)).isoformat()
        }).eq("id", row["id"]).execute()
    else:
        supabase.table("user_progress").update({
            "correct_streak": 0,
            "mistakes_count": row["mistakes_count"] + 1,
            "in_mistakes_pool": True,
            "next_review": now.isoformat()
        }).eq("id", row["id"]).execute()


def add_new_word(phrase: str, transcription: str, translation: str, example: str):
    supabase.table("words").insert({
        "phrase": phrase.strip(),
        "transcription": transcription.strip(),
        "translation": translation.strip(),
        "example": example.strip()
    }).execute()