"""Password-protected local vocabulary administration panel."""
import os
import re
import secrets
import unicodedata
import uuid
from functools import wraps
from pathlib import Path
from flask import Response
import json
import time
from datetime import datetime, timezone, timedelta

from dotenv import load_dotenv
from flask import Flask, jsonify, request, send_file, session, render_template
from local_store import (
    supabase as db,
    start_sync_worker,
    sync_status,
    sync_once,
    set_sync_settings,
    enqueue_snapshot,
    retry_failed_sync,
    database_diagnostics,
)
import db as learning_db

load_dotenv()
app = Flask(__name__)
app.secret_key = os.getenv("WEB_SESSION_SECRET") or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
    MAX_CONTENT_LENGTH=42 * 1024 * 1024,
)
LOGIN_ATTEMPTS = {}
LOGIN_WINDOW_SECONDS = 15 * 60
LOGIN_MAX_ATTEMPTS = 5
if os.getenv("WEB_HTTPS_ONLY", "false").lower() == "true":
    app.config["SESSION_COOKIE_SECURE"] = True

password = os.getenv("WEB_ADMIN_PASSWORD", "")
# The administration panel reads/writes the same local SQLite database as both bots.
# Cloud synchronization runs in the background and is not required for admin operations.
start_sync_worker()
_db_info = database_diagnostics()
print(
    "[DB][admin] SQLite "
    f"path={_db_info['path']} exists={_db_info['exists']} size={_db_info['size_bytes']} "
    f"published_items={_db_info['published_items']} "
    f"published_courses={_db_info['published_courses']} "
    f"by_type={_db_info['published_items_by_type']}",
    flush=True,
)

def auth(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if not session.get("auth"):
            return jsonify(error="unauthorized"), 401
        return fn(*args, **kwargs)
    return wrapped


def ready():
    return None


def delete_item_dependents(item_ids):
    """Remove learner records before catalogue rows; works with legacy FK constraints too."""
    clean_ids = sorted({int(value) for value in item_ids if value is not None})
    for offset in range(0, len(clean_ids), 500):
        chunk = clean_ids[offset:offset + 500]
        # Delete referencing rows explicitly instead of relying on ON DELETE CASCADE,
        # which may be missing in databases created from older migrations.
        db.table("answer_events").delete().in_("item_id", chunk).execute()
        db.table("user_item_progress").delete().in_("item_id", chunk).execute()
    return len(clean_ids)


def csrf():
    token = request.headers.get("X-CSRF-Token", "")
    expected = session.get("csrf", "")
    return bool(token and expected and secrets.compare_digest(token, expected))


@app.get("/")
def home():
    return render_template("index.html")


@app.post("/login")
def login():
    if not password:
        return jsonify(error="Set WEB_ADMIN_PASSWORD in .env"), 503
    now = time.time()
    client_ip = request.remote_addr or "unknown"
    attempts = LOGIN_ATTEMPTS.get(client_ip, [])
    attempts = [stamp for stamp in attempts if now - stamp < LOGIN_WINDOW_SECONDS]
    if len(attempts) >= LOGIN_MAX_ATTEMPTS:
        LOGIN_ATTEMPTS[client_ip] = attempts
        return jsonify(error="Too many login attempts. Try again in 15 minutes."), 429
    supplied = str((request.get_json(silent=True) or {}).get("password", ""))
    if not secrets.compare_digest(supplied, password):
        attempts.append(now)
        LOGIN_ATTEMPTS[client_ip] = attempts
        return jsonify(error="Wrong password"), 403
    LOGIN_ATTEMPTS.pop(client_ip, None)
    session.clear()
    session["auth"] = True
    session["csrf"] = secrets.token_urlsafe(32)
    session.permanent = True
    return jsonify(ok=True, csrf=session["csrf"])


@app.post("/logout")
def logout():
    if session.get("auth") and not csrf():
        return jsonify(error="CSRF check failed"), 403
    session.clear()
    return jsonify(ok=True)


@app.get("/api/session")
def status():
    return jsonify(logged_in=bool(session.get("auth")), csrf=session.get("csrf"))
@app.get('/api/ai/settings')
@auth
def get_ai_settings():
    import ai_tutor
    return jsonify(ai_tutor.get_settings())


@app.post('/api/ai/settings')
@auth
def update_ai_settings():
    if not csrf():
        return jsonify(error='CSRF check failed'), 403
    import ai_tutor
    try:
        saved = ai_tutor.save_settings(request.get_json(silent=True) or {})
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    except OSError:
        app.logger.exception('Could not save AI settings')
        return jsonify(error='Не удалось сохранить локальные настройки AI'), 500
    return jsonify(saved)


@app.get("/api/sync/status")
@auth
def admin_sync_status():
    return jsonify(sync_status())


@app.post("/api/sync/settings")
@auth
def admin_sync_settings():
    if not csrf():
        return jsonify(error="CSRF check failed"), 403
    raw = request.get_json(silent=True) or {}
    enabled = raw.get("enabled")
    interval = raw.get("interval")
    try:
        saved = set_sync_settings(
            enabled=None if enabled is None else bool(enabled),
            interval=None if interval in (None, "") else interval,
        )
    except (TypeError, ValueError) as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(saved)


@app.post("/api/sync/run")
@auth
def admin_sync_run():
    if not csrf():
        return jsonify(error="CSRF check failed"), 403
    try:
        batch = int((request.get_json(silent=True) or {}).get("batch_size") or 50)
    except (TypeError, ValueError):
        batch = 50
    try:
        return jsonify(sync_once(batch))
    except Exception:
        app.logger.exception("Manual Supabase sync failed")
        return jsonify(error="Не удалось выполнить синхронизацию"), 503


@app.post("/api/sync/enqueue")
@auth
def admin_sync_enqueue():
    if not csrf():
        return jsonify(error="CSRF check failed"), 403
    raw = request.get_json(silent=True) or {}
    tables = raw.get("tables")
    if tables is not None and not isinstance(tables, list):
        return jsonify(error="tables должен быть списком"), 400
    try:
        return jsonify(enqueue_snapshot(tables))
    except Exception:
        app.logger.exception("Could not enqueue snapshot")
        return jsonify(error="Не удалось поставить строки в очередь"), 503


@app.post("/api/sync/retry")
@auth
def admin_sync_retry():
    if not csrf():
        return jsonify(error="CSRF check failed"), 403
    return jsonify(retry_failed_sync())


CLIPS_DIR = Path(__file__).resolve().parent / "media" / "clips"
CLIP_EXTENSIONS = {".mp3", ".m4a", ".ogg", ".opus", ".wav", ".webm", ".mp4", ".aac"}
CLIP_MAX_BYTES = 40 * 1024 * 1024
JSON_IMPORT_MAX_BYTES = 2 * 1024 * 1024
_CLIP_URL = re.compile(r"^/media/clips/([0-9a-f]{32}\.(?:mp3|m4a|ogg|opus|wav|webm|mp4|aac))$")

LEARNING_TYPES = {"word", "phrase", "dialogue", "listening", "grammar"}
LEARNING_LEVELS = {"A1", "A2", "B1", "B2", "C1", "C2"}
LEARNING_STATUSES = {"draft", "published", "archived"}
LEARNING_LIMITS = {
    "title": 200, "body": 4000, "translation": 2000,
    "example": 4000, "example_translation": 4000,
    "category": 80, "topic": 120, "audio_url": 1000,
}


def local_clip_name(url):
    """Accept only a clip stored by this panel. Reject external paths and traversal."""
    match = _CLIP_URL.fullmatch(str(url or "").strip())
    return match.group(1) if match else None


def json_import_too_large():
    size = request.content_length
    if size is None:
        size = len(request.get_data(cache=True) or b"")
    if size > JSON_IMPORT_MAX_BYTES:
        return jsonify(error="Пакет больше 2 МБ"), 413
    return None


def normalize_course_level(value, default="A2"):
    """Accept a CEFR level or a range such as A2-B1; use its first level."""
    match = re.search(r"(?<![A-Z0-9])(A1|A2|B1|B2|C1|C2)(?![A-Z0-9])", str(value or "").upper())
    return match.group(1) if match else default


def validate_learning_item(raw):
    if not isinstance(raw, dict):
        return None, "Материал должен быть JSON-объектом"
    row = {}
    for field, maximum in LEARNING_LIMITS.items():
        value = str(raw.get(field) or "").strip()
        if len(value) > maximum:
            return None, f"Поле {field} превышает лимит {maximum} символов"
        row[field] = value
    row["item_type"] = str(raw.get("item_type") or "word").strip().lower()
    row["level"] = str(raw.get("level") or "A1").strip().upper()
    row["status"] = str(raw.get("status") or "draft").strip().lower()
    row["category"] = row["category"] or "general"
    row["content"] = raw.get("content") if isinstance(raw.get("content"), dict) else {}
    raw_tags = raw.get("tags", [])
    if not isinstance(raw_tags, list) or len(raw_tags) > 30:
        return None, "Теги должны быть массивом не более чем из 30 элементов"
    tags = []
    for tag in raw_tags:
        value = str(tag).strip()
        if value and len(value) <= 40 and value.casefold() not in {x.casefold() for x in tags}:
            tags.append(value)
    row["tags"] = tags
    raw_course_id = raw.get("course_id")
    if raw_course_id in (None, ""):
        row["course_id"] = None
    else:
        try:
            row["course_id"] = int(raw_course_id)
            if row["course_id"] <= 0:
                raise ValueError()
        except (TypeError, ValueError):
            return None, "Некорректный ID курса"
    if not row["title"]:
        return None, "Название материала обязательно"
    if row["item_type"] not in LEARNING_TYPES:
        return None, "Неизвестный тип материала"
    if row["level"] not in LEARNING_LEVELS:
        return None, "Уровень должен быть от A1 до C2"
    if row["status"] not in LEARNING_STATUSES:
        return None, "Неизвестный статус публикации"
    if not isinstance(row["content"], dict) or len(json.dumps(row["content"], ensure_ascii=False)) > 20000:
        return None, "Дополнительные данные должны быть JSON-объектом до 20 КБ"
    if row["item_type"] in {"word", "phrase"}:
        required_fields = {
            "body": row["body"],
            "translation": row["translation"],
            "example": row["example"],
            "example_translation": row["example_translation"],
            "content.pronunciation_ru": str(row["content"].get("pronunciation_ru") or "").strip(),
            "content.example_pronunciation_ru": str(row["content"].get("example_pronunciation_ru") or "").strip(),
        }
        missing = [name for name, value in required_fields.items() if not str(value or "").strip()]
        if missing:
            return None, "Для слова/фразы обязательны поля: " + ", ".join(missing)
        note = str(row["content"].get("pronunciation_note") or "").strip()
        if len(note) > 600:
            return None, "Подсказка произношения не должна превышать 600 символов"
        row["content"]["pronunciation_ru"] = str(row["content"].get("pronunciation_ru") or "").strip()
        row["content"]["example_pronunciation_ru"] = str(row["content"].get("example_pronunciation_ru") or "").strip()
        row["content"]["pronunciation_note"] = note
    if row["audio_url"] and not local_clip_name(row["audio_url"]):
        from urllib.parse import urlparse
        parsed = urlparse(row["audio_url"])
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return None, "Загрузите свою вырезку или укажите ссылку http:// или https://"
    return row, None


@app.get("/api/system/catalogue-diagnostics")
@auth
def catalogue_diagnostics():
    """Expose the exact SQLite file and raw publication status distribution to admins."""
    try:
        return jsonify(database_diagnostics())
    except Exception:
        app.logger.exception("Could not build catalogue diagnostics")
        return jsonify(error="Не удалось прочитать диагностику каталога"), 503


@app.get("/api/courses")
@auth
def learning_courses():
    error = ready()
    if error:
        return error
    rows = db.table("learning_courses").select("*").order("title").execute().data or []
    return jsonify(rows)


@app.post("/api/courses")
@auth
def create_learning_course():
    if not csrf():
        return jsonify(error="CSRF check failed"), 403
    error = ready()
    if error:
        return error
    raw = request.get_json(silent=True) or {}
    title = str(raw.get("title") or "").strip()
    description = str(raw.get("description") or "").strip()
    level = str(raw.get("level") or "A1").upper()
    status = str(raw.get("status") or "draft").lower()
    category_id = raw.get("category_id")
    if not title or len(title) > 200 or len(description) > 4000:
        return jsonify(error="Название курса обязательно (до 200 символов), описание — до 4000"), 400
    if level not in LEARNING_LEVELS or status not in LEARNING_STATUSES:
        return jsonify(error="Некорректный уровень или статус курса"), 400
    try:
        category_id = int(category_id) if category_id not in (None, "") else None
    except (TypeError, ValueError):
        return jsonify(error="Некорректная категория курса"), 400
    row = {"title": title, "description": description, "level": level, "status": status, "category_id": category_id}
    try:
        result = db.table("learning_courses").insert(row).execute()
        return jsonify(result.data[0]), 201
    except Exception:
        app.logger.exception("Could not create learning course")
        return jsonify(error="Не удалось создать курс. Проверь название и категорию."), 409


@app.get("/api/learning-categories")
@auth
def learning_categories():
    error = ready()
    if error:
        return error
    rows = db.table("learning_categories").select("*").order("name").execute().data or []
    return jsonify(rows)


@app.post("/api/learning-categories")
@auth
def create_learning_category():
    if not csrf():
        return jsonify(error="CSRF check failed"), 403
    error = ready()
    if error:
        return error
    raw = request.get_json(silent=True) or {}
    name = str(raw.get("name") or "").strip()
    description = str(raw.get("description") or "").strip()
    if not name or len(name) > 80 or len(description) > 1000:
        return jsonify(error="Название категории обязательно (до 80 символов)"), 400
    try:
        result = db.table("learning_categories").insert({"name": name, "description": description}).execute()
        return jsonify(result.data[0]), 201
    except Exception:
        return jsonify(error="Такая категория уже существует или не может быть создана"), 409


@app.get("/api/learning-items")
@auth
def learning_items():
    error = ready()
    if error:
        return error
    try:
        page = max(1, int(request.args.get("page", "1")))
        per_page = min(100, max(10, int(request.args.get("per_page", "25"))))
    except ValueError:
        return jsonify(error="Некорректные параметры страницы"), 400
    item_type = request.args.get("type", "").strip().lower()
    status = request.args.get("status", "").strip().lower()
    search = re.sub(r"[^\w\s'-]", " ", request.args.get("q", "").strip(), flags=re.UNICODE)[:80].strip()
    query = db.table("learning_items").select("*").order("updated_at", desc=True)
    if item_type:
        if item_type not in LEARNING_TYPES:
            return jsonify(error="Неизвестный тип материала"), 400
        query = query.eq("item_type", item_type)
    if status:
        if status not in LEARNING_STATUSES:
            return jsonify(error="Неизвестный статус"), 400
        query = query.eq("status", status)
    level = request.args.get("level", "").strip().upper()
    if level:
        if level not in LEARNING_LEVELS:
            return jsonify(error="Неизвестный уровень"), 400
        query = query.eq("level", level)
    category = request.args.get("category", "").strip()
    if category:
        query = query.eq("category", category)
    course_id = request.args.get("course_id", "").strip()
    if course_id:
        try:
            query = query.eq("course_id", int(course_id))
        except ValueError:
            return jsonify(error="Некорректный ID курса"), 400
    # Search in Python so the endpoint works with both SQLite and Supabase adapters.
    # The local SQLite adapter intentionally does not implement PostgREST .or_().
    if search:
        matches, offset = [], 0
        while True:
            batch = query.order("id").range(offset, offset + 999).execute().data or []
            matches.extend(
                row for row in batch
                if any(search.casefold() in str(row.get(field) or "").casefold()
                       for field in ("title", "body", "translation", "category", "topic"))
            )
            if len(batch) < 1000:
                break
            offset += 1000
            if offset >= 50000:
                return jsonify(error="Слишком много материалов для поиска: лимит 50 000"), 413
        total = len(matches)
        start = (page - 1) * per_page
        rows = matches[start:start + per_page]
    else:
        start = (page - 1) * per_page
        rows = query.range(start, start + per_page - 1).execute().data or []
        # Count with the same filters, without relying on adapter-specific count support.
        total_query = db.table("learning_items").select("id")
        if item_type: total_query = total_query.eq("item_type", item_type)
        if status: total_query = total_query.eq("status", status)
        if level: total_query = total_query.eq("level", level)
        if category: total_query = total_query.eq("category", category)
        if course_id:
            total_query = total_query.eq("course_id", int(course_id))
        total = len(total_query.execute().data or [])
    return jsonify(data=rows, total=total, page=page, per_page=per_page,
                   pages=max(1, (total + per_page - 1) // per_page))


@app.get("/api/learning-items/<int:item_id>")
@auth
def get_learning_item(item_id):
    error = ready()
    if error:
        return error
    rows = db.table("learning_items").select("*").eq("id", item_id).limit(1).execute().data or []
    if not rows:
        return jsonify(error="Материал не найден"), 404
    return jsonify(rows[0])


@app.post("/api/media/clips")
@auth
def upload_clip():
    """Store a short clip the admin already has. This does not download or cut video."""
    if not csrf():
        return jsonify(error="CSRF check failed"), 403
    incoming = request.files.get("file")
    if incoming is None or not incoming.filename:
        return jsonify(error="Выбери файл вырезки"), 400
    ext = Path(incoming.filename).suffix.lower()
    if ext not in CLIP_EXTENSIONS:
        return jsonify(error="Формат: mp3, m4a, ogg, opus, wav, aac, webm или mp4"), 400
    CLIPS_DIR.mkdir(parents=True, exist_ok=True)
    name = f"{uuid.uuid4().hex}{ext}"
    dest = CLIPS_DIR / name
    try:
        incoming.save(dest)
        size = dest.stat().st_size
        if size <= 0 or size > CLIP_MAX_BYTES:
            dest.unlink(missing_ok=True)
            return jsonify(error="Файл пустой или больше 40 МБ"), 400
    except Exception:
        dest.unlink(missing_ok=True)
        app.logger.exception("Could not store listening clip")
        return jsonify(error="Не удалось сохранить вырезку"), 500
    return jsonify(audio_url=f"/media/clips/{name}", name=name, bytes=size)


@app.get("/media/clips/<name>")
@auth
def serve_clip(name):
    safe = local_clip_name(f"/media/clips/{Path(str(name)).name}")
    if not safe:
        return jsonify(error="Файл не найден"), 404
    root = CLIPS_DIR.resolve()
    path = (root / safe).resolve()
    if path.parent != root or not path.is_file():
        return jsonify(error="Файл не найден"), 404
    return send_file(path, conditional=True, max_age=0)


@app.post("/api/learning-items")
@auth
def create_learning_item():
    if not csrf():
        return jsonify(error="CSRF check failed"), 403
    error = ready()
    if error:
        return error
    row, issue = validate_learning_item(request.get_json(silent=True))
    if issue:
        return jsonify(error=issue), 400
    try:
        result = db.table("learning_items").insert(row).execute()
        return jsonify(result.data[0]), 201
    except Exception:
        app.logger.exception("Could not create learning item")
        return jsonify(error="Не удалось создать материал. Проверь, нет ли такого названия и типа."), 409


@app.put("/api/learning-items/<int:item_id>")
@auth
def update_learning_item(item_id):
    if not csrf():
        return jsonify(error="CSRF check failed"), 403
    error = ready()
    if error:
        return error
    row, issue = validate_learning_item(request.get_json(silent=True))
    if issue:
        return jsonify(error=issue), 400
    try:
        result = db.table("learning_items").update(row).eq("id", item_id).execute()
        if not result.data:
            return jsonify(error="Материал не найден"), 404
        return jsonify(result.data[0])
    except Exception:
        app.logger.exception("Could not update learning item")
        return jsonify(error="Не удалось сохранить материал. Возможно, уже существует запись с таким названием и типом."), 409


@app.delete("/api/learning-items/<int:item_id>")
@auth
def archive_learning_item(item_id):
    if not csrf():
        return jsonify(error="CSRF check failed"), 403
    error = ready()
    if error:
        return error
    result = db.table("learning_items").update({"status": "archived"}).eq("id", item_id).execute()
    if not result.data:
        return jsonify(error="Материал не найден"), 404
    return jsonify(ok=True, item=result.data[0])



def normalize_phrase(value):
    """Normalize a phrase for reliable duplicate detection."""
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = text.casefold()
    return re.sub(r"\s+", " ", text).strip()


def normalize_learning_title(item_type, title):
    return (str(item_type or "").strip().casefold(), normalize_phrase(title))


def learning_items_from_payload(payload):
    if isinstance(payload, dict):
        records = payload.get("items")
        if records is None and isinstance(payload.get("learning_items"), list):
            records = payload["learning_items"]
    else:
        records = payload
    return records if isinstance(records, list) else None




def _chunks(values, size=500):
    for offset in range(0, len(values), size):
        yield values[offset:offset + size]


def _delete_learning_dependents(item_ids, session_ids=None):
    """Explicitly remove progress/history before catalogue rows (works with legacy FK schemas)."""
    clean_ids = sorted({int(value) for value in item_ids if value is not None})
    session_ids = sorted({int(value) for value in (session_ids or []) if value is not None})
    for chunk in _chunks(clean_ids):
        db.table("answer_events").delete().in_("item_id", chunk).execute()
        db.table("user_item_progress").delete().in_("item_id", chunk).execute()
    for chunk in _chunks(session_ids):
        db.table("exam_attempts").delete().in_("session_id", chunk).execute()
        db.table("learning_sessions").delete().in_("id", chunk).execute()


def _sessions_touching_items(item_ids):
    """Find saved sessions whose current item or queued items reference deleted catalogue rows."""
    wanted = {int(value) for value in item_ids}
    if not wanted:
        return []
    rows, start = [], 0
    while True:
        batch = (db.table("learning_sessions").select("id,current_item_id,queue")
                 .order("id").range(start, start + 999).execute().data or [])
        rows.extend(batch)
        if len(batch) < 1000:
            break
        start += 1000
        if start >= 50000:
            raise ValueError("Session cleanup safety limit is 50,000 rows")
    affected = []
    for row in rows:
        queue = row.get("queue") if isinstance(row.get("queue"), list) else []
        refs = set()
        for value in queue:
            try:
                refs.add(int(value))
            except (TypeError, ValueError):
                pass
        try:
            current = int(row.get("current_item_id"))
            refs.add(current)
        except (TypeError, ValueError):
            pass
        if refs & wanted:
            affected.append(int(row["id"]))
    return affected


@app.post("/api/learning-items/bulk-delete")
@auth
def bulk_delete_learning_items():
    if not csrf():
        return jsonify(error="CSRF check failed"), 403
    error = ready()
    if error:
        return error
    payload = request.get_json(silent=True) or {}
    filters = payload.get("filters") if isinstance(payload.get("filters"), dict) else {}
    item_type = str(filters.get("type") or "").strip().lower()
    if item_type not in LEARNING_TYPES:
        return jsonify(error="Не указан корректный раздел материалов"), 400
    if payload.get("confirmation") != "УДАЛИТЬ ВСЁ":
        return jsonify(error="Требуется подтверждение «УДАЛИТЬ ВСЁ»"), 400
    try:
        query = db.table("learning_items").select("id").eq("item_type", item_type)
        filter_status = str(filters.get("status") or "").strip().lower()
        level = str(filters.get("level") or "").strip().upper()
        category = str(filters.get("category") or "").strip()
        course_id = str(filters.get("course_id") or "").strip()
        if filter_status:
            if filter_status not in LEARNING_STATUSES:
                return jsonify(error="Некорректный фильтр статуса"), 400
            query = query.eq("status", filter_status)
        if level:
            if level not in LEARNING_LEVELS:
                return jsonify(error="Некорректный фильтр уровня"), 400
            query = query.eq("level", level)
        if category:
            query = query.eq("category", category)
        if course_id:
            query = query.eq("course_id", int(course_id))
        ids, offset = [], 0
        while True:
            batch = query.order("id").range(offset, offset + 999).execute().data or []
            ids.extend(int(row["id"]) for row in batch)
            if len(batch) < 1000:
                break
            offset += 1000
            if offset >= 50000:
                raise ValueError("Достигнут лимит 50 000 материалов за операцию")
        affected_sessions = _sessions_touching_items(ids)
        _delete_learning_dependents(ids, affected_sessions)
        for chunk in _chunks(ids):
            db.table("learning_items").delete().in_("id", chunk).execute()
        return jsonify(ok=True, deleted=len(ids), item_type=item_type,
                       deleted_sessions=len(affected_sessions))
    except Exception as exc:
        app.logger.exception("Could not bulk-delete learning items")
        return jsonify(error=f"Не удалось удалить материалы раздела {item_type}: {type(exc).__name__}: {exc}"), 503

@app.post("/api/learning-items/bulk")
@auth
def bulk_learning_items():
    if not csrf():
        return jsonify(error="CSRF check failed"), 403
    error = ready()
    if error:
        return error
    payload = request.get_json(silent=True) or {}
    ids = payload.get("ids")
    status = str(payload.get("status") or "").strip().lower()
    if status not in LEARNING_STATUSES:
        return jsonify(error="Некорректный статус"), 400
    try:
        if payload.get("all_matching") is True:
            filters = payload.get("filters") or {}
            if not isinstance(filters, dict):
                return jsonify(error="Некорректные фильтры"), 400
            item_type = str(filters.get("type") or "").strip().lower()
            if item_type not in LEARNING_TYPES:
                return jsonify(error="Для массовой публикации укажи тип раздела"), 400
            query = db.table("learning_items").select("id").eq("item_type", item_type)
            filter_status = str(filters.get("status") or "").strip().lower()
            level = str(filters.get("level") or "").strip().upper()
            category = str(filters.get("category") or "").strip()
            course_id = str(filters.get("course_id") or "").strip()
            if filter_status:
                if filter_status not in LEARNING_STATUSES: return jsonify(error="Некорректный фильтр статуса"), 400
                query = query.eq("status", filter_status)
            if level:
                if level not in LEARNING_LEVELS: return jsonify(error="Некорректный фильтр уровня"), 400
                query = query.eq("level", level)
            if category: query = query.eq("category", category)
            if course_id:
                query = query.eq("course_id", int(course_id))
            matching_ids = []
            offset = 0
            while True:
                batch = query.order("id").range(offset, offset + 999).execute().data or []
                matching_ids.extend(int(row["id"]) for row in batch)
                if len(batch) < 1000: break
                offset += 1000
                if offset >= 20000: raise ValueError("Слишком много материалов: лимит 20 000 за одну операцию")
            if not matching_ids:
                return jsonify(updated=0, status=status)
            updated_count = 0
            for offset in range(0, len(matching_ids), 500):
                result = db.table("learning_items").update({"status": status}).in_("id", matching_ids[offset:offset + 500]).execute()
                updated_count += len(result.data or [])
            return jsonify(updated=updated_count, status=status)
        if not isinstance(ids, list) or not ids or len(ids) > 2000:
            return jsonify(error="Выберите от 1 до 2000 материалов"), 400
        clean_ids = list(dict.fromkeys(int(value) for value in ids))
        if any(value <= 0 for value in clean_ids): raise ValueError()
        result = db.table("learning_items").update({"status": status}).in_("id", clean_ids).execute()
        return jsonify(updated=len(result.data or []), status=status)
    except (TypeError, ValueError):
        return jsonify(error="Некорректный список ID или фильтры"), 400

@app.get("/api/learning-items/template/<item_type>")
@auth
def learning_item_template(item_type):
    if item_type not in LEARNING_TYPES:
        return jsonify(error="Неизвестный тип материала"), 404
    item = {"item_type": item_type, "title": "Example title", "level": "A1", "status": "draft", "category": "general", "topic": "introductions", "body": "Learning content goes here", "translation": "Перевод", "example": "A natural example sentence.", "example_translation": "Перевод примера", "content": {}, "tags": []}
    if item_type == "dialogue": item["content"] = {"speakers": ["Alex", "Sam"], "lines": [{"speaker": "Alex", "text": "How's it going?"}, {"speaker": "Sam", "text": "Pretty good, thanks."}], "comprehension_questions": [{"question": "How does Sam feel?", "correct_answer": "Pretty good"}]}
    elif item_type == "listening": item["content"] = {"transcript": "A short original listening text.", "questions": [{"question": "What is the main idea?", "options": ["A", "B", "C"], "correct_answer": "A"}]}
    elif item_type == "grammar": item["content"] = {"rule": "Explain the grammar point.", "structure": "Subject + verb", "common_mistakes": ["Example mistake"], "practice": [{"question": "Choose the correct form.", "options": ["is", "are"], "correct_answer": "is"}]}
    else: item["content"] = {"part_of_speech": "noun" if item_type == "word" else "expression", "pronunciation": "", "pronunciation_ru": "", "example_pronunciation_ru": "", "pronunciation_note": "", "register": "neutral", "collocations": [], "synonyms": [], "notes": ""}
    payload = {"format": "english-learning-catalogue-v1", "items": [item]}
    return Response(json.dumps(payload, ensure_ascii=False, indent=2), mimetype="application/json", headers={"Content-Disposition": "attachment; filename=template_" + item_type + ".json"})

AI_GENERATION_PROMPTS = {
    "word": """Ты — эксперт по современному английскому и методист CEFR. Создай качественный учебный словарь для русскоязычного ученика.
Верни ТОЛЬКО валидный JSON без markdown, в формате english-learning-catalogue-v1.
Для каждого word обязательны: title (английское слово/фраза-лексема), level, status="draft", category, topic, body (краткое объяснение значения на английском), translation (точный русский перевод), example (естественный оригинальный пример на английском), example_translation (точный перевод примера на русский), content.part_of_speech, content.pronunciation_ru, content.example_pronunciation_ru, content.pronunciation_note, content.pronunciation (IPA необязательное), content.register, content.collocations, content.synonyms, content.notes, tags.
content.pronunciation_ru — ОБЯЗАТЕЛЬНАЯ русская фонетическая транскрипция самого слова, читаемая русскоязычным и максимально приближенная к реальному произношению. Не IPA и не механическая транслитерация. Отмечай ударение знаком ´. Не подменяй английские звуки русскими, если это сильно искажает произношение. Для th, английского r, æ, ɜː, ə, дифтонгов и иных звуков, которые кириллица передаёт неточно, кратко объясняй артикуляцию в pronunciation_note. pronunciation_note оставляй пустой, если особых пояснений не нужно. Не включай IPA в pronunciation_ru. content.example_pronunciation_ru — ОБЯЗАТЕЛЬНАЯ русская фонетическая транскрипция всей английской примерной фразы: передавай связную речь, редукции, слияния и ударения естественно, а не пословно; кириллица должна помогать прочитать фразу вслух. Отмечай ударение знаком ´; при необходимости кратко поясняй трудные звуки или linking в pronunciation_note. Пример и перевод должны быть естественными, не дублировать значение дословно. Словарь полезен в реальной речи; избегай редких слов и искусственных примеров. Формат content — объект.""",
    "phrase": """Ты — эксперт по разговорному английскому и CEFR. Создай учебный набор устойчивых выражений, phrasal verbs и живых фраз для русскоязычного ученика.
Верни ТОЛЬКО валидный JSON без markdown, в формате english-learning-catalogue-v1.
Для каждой phrase обязательны: title (точное выражение), level, status="draft", category, topic, body (объяснение функции/значения на английском), translation (точный русский смысл), example (оригинальный естественный диалог/пример на английском), example_translation (перевод на русский), content.pronunciation_ru, content.example_pronunciation_ru, content.pronunciation_note, content.register, content.function, content.alternatives, content.notes, tags.
content.pronunciation_ru — ОБЯЗАТЕЛЬНАЯ русская фонетическая транскрипция самой фразы. content.example_pronunciation_ru — ОБЯЗАТЕЛЬНАЯ отдельная русская фонетическая транскрипция всей английской примерной фразы (поля example), передающая естественное связное произношение, редукции, linking и ударения; не IPA и не буквенная транслитерация. Указывай ударение знаком ´. Не оставляй поле пустым и не заменяй его транскрипцией только заглавного выражения. pronunciation_note кратко объясняет важные звуки, которые кириллица передаёт неточно (например, th, английский r, æ/ɜː, schwa); оставляй пустым, если пояснение не нужно. Не копируй copyrighted dialogue/subtitles. Каждая фраза должна иметь конкретный разговорный контекст, не быть просто набором слов.""",
    "dialogue": """Ты методист английского CEFR. Создай оригинальные учебные диалоги для русскоязычного ученика. Верни только JSON english-learning-catalogue-v1. Каждый item: item_type=dialogue, title, level, status=draft, category, topic, body, translation, example, example_translation, content={speakers, lines:[{speaker,text}], comprehension_questions:[{question,options,correct_answer}]}, tags. Диалоги живые, естественные, с полезной лексикой. Все тексты оригинальные, не копируй сериалы, фильмы или субтитры.""",
    "listening": """Ты методист английского CEFR. Создай оригинальные задания на аудирование для русскоязычного ученика. Верни только JSON english-learning-catalogue-v1. Каждый item: item_type=listening, title, level, status=draft, category, topic, body, translation, example, example_translation, content={transcript,questions:[{question,options,correct_answer}]}, tags. Вопросы проверяют смысл, а варианты правдоподобны. Текст оригинальный, не копируй защищённые материалы.""",
    "grammar": """Ты методист английского CEFR. Создай практический материал по грамматике для русскоязычного ученика. Верни только JSON english-learning-catalogue-v1. Каждый item: item_type=grammar, title, level, status=draft, category, topic, body, translation, example, example_translation, content={rule,structure,common_mistakes,practice:[{question,options,correct_answer}]}, tags. Правило краткое, контрастные примеры, ошибки русскоязычных, упражнения с ответами. Не создавай дубликаты тем."""
}

@app.get("/api/ai-prompt/<item_type>")
@auth
def ai_generation_prompt(item_type):
    if item_type not in AI_GENERATION_PROMPTS:
        return jsonify(error="Неизвестный тип AI-шаблона"), 404
    prompt = AI_GENERATION_PROMPTS[item_type] + "\n\nЗапрос пользователя: создай [N] материалов, тема [TOPIC], уровень [LEVEL], цель [GOAL].\nОбязательно проверь валидность JSON, полноту полей, корректность русской транскрипции слов и фраз. Для word/phrase не пропускай pronunciation_ru."
    return Response(prompt, mimetype="text/plain; charset=utf-8",
                  headers={"Content-Disposition": f'attachment; filename="ai_prompt_{item_type}.txt"'})

@app.delete("/api/learning-items/<int:item_id>/permanent")
@auth
def permanently_delete_learning_item(item_id):
    if not csrf():
        return jsonify(error="CSRF check failed"), 403
    error = ready()
    if error:
        return error
    try:
        exists = db.table("learning_items").select("id").eq("id", item_id).limit(1).execute().data or []
        if not exists:
            return jsonify(error="Материал не найден"), 404
        affected_sessions = _sessions_touching_items([item_id])
        _delete_learning_dependents([item_id], affected_sessions)
        db.table("learning_items").delete().eq("id", item_id).execute()
        return jsonify(ok=True, deleted_id=item_id)
    except Exception as exc:
        app.logger.exception("Could not permanently delete learning item")
        return jsonify(error=f"Удаление не удалось: {type(exc).__name__}: {exc}"), 409


@app.delete("/api/courses/<int:course_id>")
@auth
def permanently_delete_learning_course(course_id):
    if not csrf():
        return jsonify(error="CSRF check failed"), 403
    error = ready()
    if error:
        return error
    try:
        exists = db.table("learning_courses").select("id,title").eq("id", course_id).limit(1).execute().data or []
        if not exists:
            return jsonify(error="Курс не найден"), 404
        # Keep catalogue items: detach them before deleting the course.
        db.table("learning_items").update({"course_id": None}).eq("course_id", course_id).execute()
        db.table("learning_courses").delete().eq("id", course_id).execute()
        return jsonify(ok=True, deleted_course=exists[0])
    except Exception:
        app.logger.exception("Could not permanently delete learning course")
        return jsonify(error="Не удалось удалить курс. Экспортируй каталог и проверь связи."), 409

@app.delete("/api/learning-categories/<int:category_id>")
@auth
def permanently_delete_learning_category(category_id):
    if not csrf():
        return jsonify(error="CSRF check failed"), 403
    error = ready()
    if error:
        return error
    try:
        exists = db.table("learning_categories").select("id,name").eq("id", category_id).limit(1).execute().data or []
        if not exists:
            return jsonify(error="Категория не найдена"), 404
        db.table("learning_courses").update({"category_id": None}).eq("category_id", category_id).execute()
        db.table("learning_categories").delete().eq("id", category_id).execute()
        return jsonify(ok=True, deleted_category=exists[0])
    except Exception:
        app.logger.exception("Could not permanently delete learning category")
        return jsonify(error="Не удалось удалить категорию. Проверь связанные курсы."), 409

@app.post("/api/catalogue/reset")
@auth
def reset_catalogue():
    if not csrf():
        return jsonify(error="CSRF check failed"), 403
    error = ready()
    if error:
        return error
    raw = request.get_json(silent=True) or {}
    if raw.get("confirmation") != "УДАЛИТЬ ВСЁ":
        return jsonify(error="Требуется точное подтверждение «УДАЛИТЬ ВСЁ»"), 400
    try:
        def fetch_all_ids(table_name):
            rows, start = [], 0
            while True:
                batch = db.table(table_name).select("id").order("id").range(start, start + 999).execute().data or []
                rows.extend(batch)
                if len(batch) < 1000:
                    break
                start += 1000
                if start >= 50000:
                    raise ValueError("Catalogue reset safety limit is 50,000 rows per table")
            return rows

        items = fetch_all_ids("learning_items")
        courses = fetch_all_ids("learning_courses")
        categories = fetch_all_ids("learning_categories")
        item_ids = [int(row["id"]) for row in items]
        session_rows = fetch_all_ids("learning_sessions")
        session_ids = [int(row["id"]) for row in session_rows]
        actual = {"items": len(items), "courses": len(courses), "categories": len(categories)}
        expected = raw.get("expected_counts")
        if isinstance(expected, dict) and expected != actual:
            return jsonify(error="Каталог изменился после загрузки сводки. Обнови страницу и повтори подтверждение.", counts=actual), 409

        # Explicit cleanup is intentional: older installations may have non-cascading FK constraints.
        _delete_learning_dependents(item_ids, session_ids)
        # Skill estimates are no longer meaningful after the entire catalogue is removed.
        db.table("user_skill_levels").delete().neq("id", 0).execute()
        for table_name, rows in (("learning_items", items),
                                 ("learning_courses", courses),
                                 ("learning_categories", categories)):
            ids = [int(row["id"]) for row in rows if row.get("id") is not None]
            for chunk in _chunks(ids):
                db.table(table_name).delete().in_("id", chunk).execute()
        return jsonify(ok=True, deleted=actual,
                       note="История ответов, прогресс, занятия и экзамены каталога удалены; аккаунты и настройки пользователей сохранены")
    except Exception as exc:
        app.logger.exception("Could not reset learning catalogue")
        return jsonify(error=f"Очистка не завершена: {type(exc).__name__}: {exc}."), 503


@app.get("/api/dashboard/summary")
@auth
def dashboard_summary():
    error = ready()
    if error:
        return error
    try:
        items, start = [], 0
        while True:
            batch = db.table("learning_items").select("id,item_type,status").order("id").range(start, start + 999).execute().data or []
            items.extend(batch)
            if len(batch) < 1000:
                break
            start += 1000
            if start >= 50000:
                raise ValueError("Catalogue summary safety limit is 50,000 items")
        def fetch_summary_rows(table_name, columns):
            rows, start = [], 0
            while True:
                batch = db.table(table_name).select(columns).order("id").range(start, start + 999).execute().data or []
                rows.extend(batch)
                if len(batch) < 1000:
                    break
                start += 1000
                if start >= 50000:
                    raise ValueError("Dashboard summary safety limit is 50,000 rows per table")
            return rows
        courses = fetch_summary_rows("learning_courses", "id,status")
        categories = fetch_summary_rows("learning_categories", "id")
        counts = {"total": len(items), "draft": 0, "published": 0, "archived": 0,
                  "by_type": {}, "courses": len(courses), "categories": len(categories)}
        for item in items:
            counts[item.get("status", "draft")] = counts.get(item.get("status", "draft"), 0) + 1
            kind = item.get("item_type", "unknown")
            counts["by_type"][kind] = counts["by_type"].get(kind, 0) + 1
        counts["published_courses"] = sum(1 for c in courses if c.get("status") == "published")
        counts["users"] = learning_db.users_overview().get("total", 0)
        counts["recent"] = db.table("learning_items").select(
            "id,title,item_type,level,status,updated_at"
        ).order("updated_at", desc=True).limit(8).execute().data or []
        return jsonify(counts)
    except Exception:
        app.logger.exception("Could not load dashboard summary")
        return jsonify(error="Не удалось загрузить сводку каталога. Проверь SQL-миграции."), 503


@app.get("/api/learning-items/export")
@auth
def export_learning_items():
    error = ready()
    if error:
        return error
    try:
        query = db.table("learning_items").select("*").order("id")
        item_type = request.args.get("type", "").strip().lower()
        status = request.args.get("status", "").strip().lower()
        level = request.args.get("level", "").strip().upper()
        category = request.args.get("category", "").strip()
        course_id = request.args.get("course_id", "").strip()
        raw_ids = request.args.get("ids", "").strip()
        if item_type:
            if item_type not in LEARNING_TYPES: return jsonify(error="Неизвестный тип материала"), 400
            query = query.eq("item_type", item_type)
        if status:
            if status not in LEARNING_STATUSES: return jsonify(error="Неизвестный статус"), 400
            query = query.eq("status", status)
        if level:
            if level not in LEARNING_LEVELS: return jsonify(error="Неизвестный уровень"), 400
            query = query.eq("level", level)
        if category:
            query = query.eq("category", category)
        if course_id: query = query.eq("course_id", int(course_id))
        if raw_ids:
            try:
                ids = list(dict.fromkeys(int(value) for value in raw_ids.split(",") if value.strip()))
                if not ids or len(ids) > 2000 or any(value <= 0 for value in ids): raise ValueError()
            except ValueError: return jsonify(error="Некорректный список ID"), 400
            query = query.in_("id", ids)
        items = []
        start = 0
        while True:
            batch = query.range(start, start + 999).execute().data or []
            items.extend(batch)
            if len(batch) < 1000:
                break
            start += 1000
            if start >= 20000:
                raise ValueError("Export exceeds 20,000 item safety limit")
        include_meta = request.args.get("metadata", "true").lower() != "false"
        courses = db.table("learning_courses").select("*").order("id").execute().data or [] if include_meta else []
        categories = db.table("learning_categories").select("*").order("id").execute().data or [] if include_meta else []
        payload = {"format": "english-learning-catalogue-v1", "exported_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "course_records": courses, "categories": categories, "items": items}
        return Response(json.dumps(payload, ensure_ascii=False, indent=2), mimetype="application/json",
                        headers={"Content-Disposition": 'attachment; filename="english_learning_catalogue_backup.json"'})
    except Exception:
        app.logger.exception("Could not export learning catalogue")
        return jsonify(error="Не удалось экспортировать каталог"), 503


@app.post("/api/learning-items/import/preview")
@auth
def preview_learning_import():
    if not csrf():
        return jsonify(error="CSRF check failed"), 403
    too_large = json_import_too_large()
    if too_large:
        return too_large
    error = ready()
    if error:
        return error
    payload = request.get_json(silent=True)
    records = learning_items_from_payload(payload)
    if records is None:
        return jsonify(error="Ожидается массив items в JSON-пакете"), 400
    if len(records) > 2000:
        return jsonify(error="За один импорт можно загрузить не более 2000 материалов"), 400
    try:
        existing_rows = db.table("learning_items").select("item_type,title").execute().data or []
        seen = {normalize_learning_title(x.get("item_type"), x.get("title")) for x in existing_rows}
        accepted, duplicates, invalid = [], [], []
        for index, raw in enumerate(records, start=1):
            row, issue = validate_learning_item(raw)
            if issue:
                invalid.append({"index": index, "error": issue})
                continue
            key_title = normalize_learning_title(row["item_type"], row["title"])
            if key_title in seen:
                duplicates.append({"index": index, "title": row["title"], "item_type": row["item_type"]})
                continue
            seen.add(key_title)
            accepted.append(row)
        course = payload.get("course") if isinstance(payload, dict) else None
        course_info = None
        if course is not None:
            if not isinstance(course, dict) or not str(course.get("title") or "").strip():
                invalid.append({"index": 0, "error": "Метаданные курса должны содержать title"})
            else:
                raw_course_level = course.get("recommended_level") or course.get("level") or "A2"
                course_info = {"title": str(course.get("title")).strip()[:200],
                               "description": str(course.get("description") or "")[:4000],
                               "level": normalize_course_level(raw_course_level)}
        return jsonify(received=len(records), accepted=len(accepted), duplicates=duplicates,
                       invalid=invalid, skipped=len(duplicates)+len(invalid), course=course_info)
    except Exception:
        app.logger.exception("Could not preview learning import")
        return jsonify(error="Не удалось проверить пакет. Проверь структуру и наличие миграций."), 503


@app.post("/api/learning-items/import")
@auth
def import_learning_items():
    if not csrf():
        return jsonify(error="CSRF check failed"), 403
    too_large = json_import_too_large()
    if too_large:
        return too_large
    error = ready()
    if error:
        return error
    payload = request.get_json(silent=True)
    records = learning_items_from_payload(payload)
    if records is None:
        return jsonify(error="Ожидается массив items в JSON-пакете"), 400
    if len(records) > 2000:
        return jsonify(error="За один импорт можно загрузить не более 2000 материалов"), 400
    try:
        existing_rows = db.table("learning_items").select("item_type,title").execute().data or []
        seen = {normalize_learning_title(x.get("item_type"), x.get("title")) for x in existing_rows}
        accepted, duplicates, invalid = [], [], []
        for index, raw in enumerate(records, start=1):
            row, issue = validate_learning_item(raw)
            if issue:
                invalid.append({"index": index, "error": issue})
                continue
            key_title = normalize_learning_title(row["item_type"], row["title"])
            if key_title in seen:
                duplicates.append({"index": index, "title": row["title"], "item_type": row["item_type"]})
                continue
            seen.add(key_title)
            accepted.append(row)

        category_id_map = {}
        for category in payload.get("categories", []) if isinstance(payload, dict) else []:
            if not isinstance(category, dict) or not str(category.get("name") or "").strip():
                continue
            name = str(category["name"]).strip()[:80]
            found = db.table("learning_categories").select("id").eq("name", name).limit(1).execute().data or []
            if found:
                category_id_map[category.get("id")] = found[0]["id"]
            else:
                created = db.table("learning_categories").insert({
                    "name": name, "description": str(category.get("description") or "")[:1000]
                }).execute().data or []
                if created:
                    category_id_map[category.get("id")] = created[0]["id"]

        course_id_map = {}
        course_records = payload.get("course_records", []) if isinstance(payload, dict) else []
        for course_record in course_records:
            if not isinstance(course_record, dict) or not str(course_record.get("title") or "").strip():
                continue
            title = str(course_record["title"]).strip()[:200]
            found = db.table("learning_courses").select("id").eq("title", title).limit(1).execute().data or []
            if found:
                new_id = found[0]["id"]
            else:
                level = normalize_course_level(course_record.get("level"), "A1")
                category_id = category_id_map.get(course_record.get("category_id"))
                created = db.table("learning_courses").insert({
                    "title": title, "description": str(course_record.get("description") or "")[:4000],
                    "level": level, "status": "draft", "category_id": category_id
                }).execute().data or []
                new_id = created[0]["id"] if created else None
            if new_id is not None:
                course_id_map[course_record.get("id")] = new_id

        course_id = None
        course = payload.get("course") if isinstance(payload, dict) else None
        if isinstance(course, dict) and str(course.get("title") or "").strip():
            title = str(course["title"]).strip()[:200]
            matches = db.table("learning_courses").select("id").eq("title", title).limit(1).execute().data or []
            if matches:
                course_id = matches[0]["id"]
            else:
                level = normalize_course_level(course.get("recommended_level") or course.get("level"), "A2")
                created = db.table("learning_courses").insert({
                    "title": title, "description": str(course.get("description") or "")[:4000],
                    "level": level, "status": "draft", "category_id": None
                }).execute().data or []
                if created:
                    course_id = created[0]["id"]

        valid_course_ids = {x["id"] for x in (db.table("learning_courses").select("id").execute().data or [])}
        for row in accepted:
            original_course_id = row["course_id"]
            if original_course_id in course_id_map:
                row["course_id"] = course_id_map[original_course_id]
            elif original_course_id is None and course_id is not None:
                row["course_id"] = course_id
            elif row["course_id"] not in valid_course_ids:
                row["course_id"] = None
            row["status"] = "draft"

        inserted = 0
        for offset in range(0, len(accepted), 100):
            result = db.table("learning_items").insert(accepted[offset:offset+100]).execute()
            inserted += len(result.data or [])
        return jsonify(inserted=inserted, duplicates=duplicates, invalid=invalid,
                       received=len(records), skipped=len(duplicates)+len(invalid), course_id=course_id,
                       imported_courses=len(course_id_map))
    except Exception:
        app.logger.exception("Could not import learning catalogue")
        return jsonify(error="Импорт не выполнен. Проверь SQL-миграции и связи курсов."), 503



@app.get("/api/courses/<int:course_id>/export")
@auth
def export_learning_course(course_id):
    error = ready()
    if error:
        return error
    try:
        course_rows = db.table("learning_courses").select("*").eq("id", course_id).limit(1).execute().data or []
        if not course_rows:
            return jsonify(error="Курс не найден"), 404
        items = db.table("learning_items").select("*").eq("course_id", course_id).order("id").execute().data or []
        course = course_rows[0]
        payload = {"format": "english-learning-catalogue-v1", "course": {"title": course.get("title"), "description": course.get("description") or "", "level": course.get("level") or "A1", "category_id": course.get("category_id")}, "items": items}
        return Response(json.dumps(payload, ensure_ascii=False, indent=2), mimetype="application/json", headers={"Content-Disposition": f"attachment; filename=course_{course_id}_export.json"})
    except Exception:
        app.logger.exception("Could not export learning course")
        return jsonify(error="Не удалось экспортировать курс"), 503

@app.get("/api/courses/template")
@auth
def learning_course_template():
    payload = {"format":"english-learning-catalogue-v1","course":{"title":"Course title","description":"Course description and goals","level":"A2","category":"Daily Life"},"items":[{"item_type":"word","title":"figure out","level":"A2","status":"draft","category":"Daily Life","topic":"Problem solving","body":"To understand or solve something","translation":"разобраться, понять","example":"I need to figure out what happened.","example_translation":"Мне нужно разобраться, что произошло.","content":{"part_of_speech":"phrasal verb","pronunciation":"/ˈfɪɡjər aʊt/","pronunciation_ru":"фи́гэр аут","pronunciation_note":"Слова figure и out произносятся слитно, без паузы.","register":"neutral","collocations":["figure out a problem","figure out how"],"synonyms":["understand","solve"],"notes":""},"tags":[]}]}
    return Response(json.dumps(payload, ensure_ascii=False, indent=2), mimetype="application/json", headers={"Content-Disposition": "attachment; filename=course_template.json"})

@app.get("/api/courses/<int:course_id>/items")
@auth
def course_items(course_id):
    error = ready()
    if error:
        return error
    try:
        exists = db.table("learning_courses").select("id").eq("id", course_id).limit(1).execute().data or []
        if not exists:
            return jsonify(error="Курс не найден"), 404
        rows = db.table("learning_items").select("*").eq("course_id", course_id).order("item_type").order("title").execute().data or []
        return jsonify(rows)
    except Exception:
        app.logger.exception("Could not list course items")
        return jsonify(error="Не удалось загрузить материалы курса"), 503

@app.post("/api/courses/<int:course_id>/items")
@auth
def attach_course_items(course_id):
    if not csrf():
        return jsonify(error="CSRF check failed"), 403
    error = ready()
    if error:
        return error
    ids = (request.get_json(silent=True) or {}).get("ids")
    if not isinstance(ids, list) or not ids or len(ids) > 2000:
        return jsonify(error="Выберите от 1 до 2000 материалов"), 400
    try:
        clean_ids = list(dict.fromkeys(int(value) for value in ids))
        if any(value <= 0 for value in clean_ids):
            raise ValueError()
        exists = db.table("learning_courses").select("id").eq("id", course_id).limit(1).execute().data or []
        if not exists:
            return jsonify(error="Курс не найден"), 404
        result = db.table("learning_items").update({"course_id": course_id}).in_("id", clean_ids).execute()
        return jsonify(updated=len(result.data or []), course_id=course_id)
    except (TypeError, ValueError):
        return jsonify(error="Некорректный список ID"), 400
    except Exception:
        app.logger.exception("Could not attach course items")
        return jsonify(error="Не удалось добавить материалы в курс"), 503

@app.post("/api/courses/<int:course_id>/items/attach-matching")
@auth
def attach_matching_course_items(course_id):
    """Attach matching catalogue items to a course without creating duplicate rows."""
    if not csrf():
        return jsonify(error="CSRF check failed"), 403
    raw = request.get_json(silent=True) or {}
    item_type = str(raw.get("item_type") or "").strip().lower()
    status = str(raw.get("status") or "published").strip().lower()
    only_unassigned = raw.get("only_unassigned", True) is not False
    if item_type and item_type not in LEARNING_TYPES:
        return jsonify(error="Неизвестный тип материала"), 400
    if status not in LEARNING_STATUSES:
        return jsonify(error="Некорректный статус"), 400
    try:
        course = db.table("learning_courses").select("id").eq("id", course_id).limit(1).execute().data or []
        if not course:
            return jsonify(error="Курс не найден"), 404
        query = db.table("learning_items").select("id").eq("status", status)
        if item_type:
            query = query.eq("item_type", item_type)
        if only_unassigned:
            query = query.is_("course_id", "null")
        ids, offset = [], 0
        while True:
            batch = query.order("id").range(offset, offset + 999).execute().data or []
            ids.extend(int(row["id"]) for row in batch)
            if len(batch) < 1000:
                break
            offset += 1000
            if offset >= 50000:
                return jsonify(error="Слишком много материалов за одну операцию (лимит 50 000)"), 413
        updated = 0
        for chunk in _chunks(ids):
            result = db.table("learning_items").update({"course_id": course_id}).in_("id", chunk).execute()
            updated += len(result.data or [])
        return jsonify(ok=True, updated=updated, course_id=course_id, status=status,
                       item_type=item_type or None, only_unassigned=only_unassigned)
    except Exception:
        app.logger.exception("Could not bulk-attach course items")
        return jsonify(error="Не удалось массово добавить материалы в курс"), 503


@app.get("/api/courses/<int:course_id>/health")
@auth
def course_learning_health(course_id):
    try:
        course_rows = db.table("learning_courses").select("*").eq("id", course_id).limit(1).execute().data or []
        if not course_rows:
            return jsonify(error="Курс не найден"), 404
        rows, offset = [], 0
        while True:
            batch = db.table("learning_items").select("*").eq("course_id", course_id).order("id").range(offset, offset + 999).execute().data or []
            rows.extend(batch)
            if len(batch) < 1000:
                break
            offset += 1000
            if offset >= 50000:
                return jsonify(error="Слишком много материалов для диагностики (лимит 50 000)"), 413
        by_status = {key: 0 for key in LEARNING_STATUSES}
        by_type = {key: 0 for key in LEARNING_TYPES}
        invalid = []
        published_learning = 0
        for item in rows:
            item_status = item.get("status") or "draft"
            kind = item.get("item_type") or "unknown"
            by_status[item_status] = by_status.get(item_status, 0) + 1
            by_type[kind] = by_type.get(kind, 0) + 1
            if item_status == "published" and kind in {"word", "phrase"}:
                published_learning += 1
                content = item.get("content") if isinstance(item.get("content"), dict) else {}
                missing = [field for field, value in (
                    ("основной текст", item.get("body")),
                    ("перевод", item.get("translation")),
                    ("пример", item.get("example")),
                    ("перевод примера", item.get("example_translation")),
                    ("транскрипция", content.get("pronunciation_ru")),
                    ("транскрипция примера", content.get("example_pronunciation_ru")),
                ) if not str(value or "").strip()]
                if missing:
                    invalid.append({"id": item.get("id"), "title": item.get("title"), "missing": missing})
        course = course_rows[0]
        return jsonify(course=course, total=len(rows), by_status=by_status, by_type=by_type,
                       published_learning=published_learning, invalid=invalid,
                       bot_ready=course.get("status") == "published" and published_learning > 0 and not invalid)
    except Exception:
        app.logger.exception("Could not inspect course readiness")
        return jsonify(error="Не удалось проверить готовность курса"), 503


@app.delete("/api/courses/<int:course_id>/items/<int:item_id>")
@auth
def detach_course_item(course_id, item_id):
    if not csrf():
        return jsonify(error="CSRF check failed"), 403
    error = ready()
    if error:
        return error
    try:
        result = db.table("learning_items").update({"course_id": None}).eq("id", item_id).eq("course_id", course_id).execute()
        if not result.data:
            return jsonify(error="Материал не найден в этом курсе"), 404
        return jsonify(ok=True)
    except Exception:
        app.logger.exception("Could not detach course item")
        return jsonify(error="Не удалось убрать материал из курса"), 503

@app.put("/api/courses/<int:course_id>")
@auth
def update_learning_course(course_id):
    if not csrf():
        return jsonify(error="CSRF check failed"), 403
    error = ready()
    if error:
        return error
    raw = request.get_json(silent=True) or {}
    row = {}
    if "title" in raw:
        row["title"] = str(raw.get("title") or "").strip()
    if "description" in raw:
        row["description"] = str(raw.get("description") or "").strip()
    if "level" in raw:
        row["level"] = str(raw.get("level") or "").upper()
    if "status" in raw:
        row["status"] = str(raw.get("status") or "").lower()
    if not row or ("title" in row and (not row["title"] or len(row["title"]) > 200)):
        return jsonify(error="Проверь название курса"), 400
    if "description" in row and len(row["description"]) > 4000:
        return jsonify(error="Описание слишком длинное"), 400
    if row.get("level", "A1") not in LEARNING_LEVELS or row.get("status", "draft") not in LEARNING_STATUSES:
        return jsonify(error="Некорректный уровень или статус"), 400
    try:
        result = db.table("learning_courses").update(row).eq("id", course_id).execute()
        if not result.data:
            return jsonify(error="Курс не найден"), 404
        return jsonify(result.data[0])
    except Exception:
        app.logger.exception("Could not update learning course")
        return jsonify(error="Не удалось обновить курс"), 409


_USER_ID = re.compile(r"^[0-9a-fA-F-]{8,64}$")


def _clean_user_id(raw) -> str | None:
    value = str(raw or "").strip()
    if not value or not _USER_ID.fullmatch(value):
        return None
    return value


@app.get("/api/users")
@auth
def admin_users():
    error = ready()
    if error:
        return error
    try:
        page = max(1, int(request.args.get("page") or 1))
        per_page = min(50, max(1, int(request.args.get("per_page") or 25)))
    except (TypeError, ValueError):
        return jsonify(error="Некорректная страница"), 400
    try:
        rows = learning_db.list_admin_users(
            q=request.args.get("q") or "",
            platform=request.args.get("platform") or "",
            reminder=request.args.get("reminder") or "",
        )
        total = len(rows)
        pages = max(1, (total + per_page - 1) // per_page)
        page = min(page, pages)
        start = (page - 1) * per_page
        chunk = learning_db.attach_user_activity(rows[start:start + per_page])
        return jsonify({
            "data": chunk,
            "page": page,
            "pages": pages,
            "total": total,
            "summary": learning_db.users_overview(),
        })
    except Exception:
        app.logger.exception("Could not list users")
        return jsonify(error="Не удалось загрузить пользователей"), 503


@app.get("/api/users/<user_id>")
@auth
def admin_user_detail(user_id):
    error = ready()
    if error:
        return error
    clean = _clean_user_id(user_id)
    if not clean:
        return jsonify(error="Некорректный пользователь"), 400
    try:
        payload = learning_db.get_admin_user(clean)
    except Exception:
        app.logger.exception("Could not load user %s", clean)
        return jsonify(error="Не удалось загрузить профиль пользователя"), 503
    if not payload:
        return jsonify(error="Пользователь не найден"), 404
    return jsonify(payload)


@app.put("/api/users/<user_id>/settings")
@auth
def admin_user_settings(user_id):
    if not csrf():
        return jsonify(error="CSRF check failed"), 403
    error = ready()
    if error:
        return error
    clean = _clean_user_id(user_id)
    if not clean:
        return jsonify(error="Некорректный пользователь"), 400
    raw = request.get_json(silent=True) or {}
    enabled = bool(raw.get("study_reminder_enabled"))
    when = str(raw.get("study_reminder_time") or "19:00").strip()
    zone = str(raw.get("study_reminder_timezone") or learning_db.DEFAULT_STUDY_TIMEZONE).strip()
    try:
        saved = learning_db.update_admin_user_settings(clean, enabled, when, zone)
    except KeyError:
        return jsonify(error="Пользователь не найден"), 404
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    except Exception:
        app.logger.exception("Could not update user settings %s", clean)
        return jsonify(error="Не удалось сохранить настройки"), 503
    return jsonify(saved)


@app.delete("/api/users/<user_id>")
@auth
def admin_user_delete(user_id):
    if not csrf():
        return jsonify(error="CSRF check failed"), 403
    error = ready()
    if error:
        return error
    clean = _clean_user_id(user_id)
    if not clean:
        return jsonify(error="Некорректный пользователь"), 400
    try:
        deleted = learning_db.delete_admin_user(clean)
    except Exception:
        app.logger.exception("Could not delete user %s", clean)
        return jsonify(error="Не удалось удалить пользователя"), 503
    if not deleted:
        return jsonify(error="Пользователь не найден"), 404
    return jsonify(ok=True, user_id=clean)


if __name__ == "__main__":
    if not password:
        print("Set WEB_ADMIN_PASSWORD in .env first")
    host = os.getenv("WEB_HOST", "127.0.0.1")
    port = int(os.getenv("WEB_PORT", "5050"))
    from waitress import serve
    print(f"Админка: http://{host}:{port}")
    serve(app, host=host, port=port)
