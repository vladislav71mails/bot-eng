"""Password-protected local vocabulary administration panel."""
import os
import re
import secrets
import unicodedata
from functools import wraps
from flask import Response
import json
import time
from datetime import timedelta

from dotenv import load_dotenv
from flask import Flask, jsonify, request, session, render_template
from supabase import create_client

load_dotenv()
app = Flask(__name__)
app.secret_key = os.getenv("WEB_SESSION_SECRET") or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
    MAX_CONTENT_LENGTH=2 * 1024 * 1024,
)
LOGIN_ATTEMPTS = {}
LOGIN_WINDOW_SECONDS = 15 * 60
LOGIN_MAX_ATTEMPTS = 5
if os.getenv("WEB_HTTPS_ONLY", "false").lower() == "true":
    app.config["SESSION_COOKIE_SECURE"] = True

password = os.getenv("WEB_ADMIN_PASSWORD", "")
url = os.getenv("SUPABASE_URL", "")
# Admin catalogue writes require a privileged server-side key; never expose it to the browser.
key = os.getenv("SUPABASE_SERVICE_ROLE_KEY") or os.getenv("SUPABASE_KEY", "")
db = create_client(url, key) if url and key else None
FIELDS = ("phrase", "transcription", "translation", "example", "example_translation", "category")
REQUIRED = ("phrase", "transcription", "translation", "example")
MAX_FIELD_LENGTHS = {"phrase": 200, "transcription": 200, "translation": 1000, "example": 2000, "example_translation": 2000, "category": 80}


def normalize_phrase(value):
    value = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return re.sub(r"\s+", " ", value).strip()


def auth(fn):
    @wraps(fn)
    def wrap(*args, **kwargs):
        if not session.get("auth"):
            return jsonify(error="unauthorized"), 401
        return fn(*args, **kwargs)
    return wrap


def ready():
    if db is None:
        return jsonify(error="Supabase credentials missing"), 503
    return None


def csrf():
    token = request.headers.get("X-CSRF-Token", "")
    return bool(token and session.get("csrf") and secrets.compare_digest(token, session["csrf"]))


def existing_phrases():
    rows = db.table("words").select("id,phrase").execute().data or []
    return rows


def validate_word(raw):
    if not isinstance(raw, dict):
        return None, "Запись должна быть JSON-объектом"
    row = {field: str(raw.get(field) or "").strip() for field in FIELDS}
    missing = [field for field in REQUIRED if not row[field]]
    if missing:
        return None, "Не заполнены обязательные поля: " + ", ".join(missing)
    row["category"] = row["category"] or "general"
    for field, maximum in MAX_FIELD_LENGTHS.items():
        if len(row[field]) > maximum:
            return None, f"Поле {field} превышает лимит {maximum} символов"
    return row, None


@app.get("/")
def home():
    return render_template("index.html")


@app.post("/login")
def login():
    if not password:
        return jsonify(error="Set WEB_ADMIN_PASSWORD in .env"), 503
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="Ожидается JSON с паролем"), 400
    client = request.remote_addr or "unknown"
    now = time.monotonic()
    attempts = [stamp for stamp in LOGIN_ATTEMPTS.get(client, []) if now - stamp < LOGIN_WINDOW_SECONDS]
    LOGIN_ATTEMPTS[client] = attempts
    if len(attempts) >= LOGIN_MAX_ATTEMPTS:
        return jsonify(error="Слишком много попыток входа. Повторите через 15 минут."), 429
    if not secrets.compare_digest(str(payload.get("password", "")), password):
        attempts.append(now)
        LOGIN_ATTEMPTS[client] = attempts
        return jsonify(error="Неверный пароль"), 403
    LOGIN_ATTEMPTS.pop(client, None)
    session.clear()
    session.permanent = True
    session["auth"] = True
    session["csrf"] = secrets.token_urlsafe(24)
    return jsonify(ok=True, csrf=session["csrf"])


@app.get("/api/session")
def status():
    return jsonify(logged_in=bool(session.get("auth")), csrf=session.get("csrf"))


@app.post("/logout")
@auth
def logout():
    if not csrf():
        return jsonify(error="CSRF check failed"), 403
    session.clear()
    return jsonify(ok=True)


@app.get("/api/words")
@auth
def words():
    error = ready()
    if error:
        return error
    data = db.table("words").select("*").order("phrase").execute().data or []
    return jsonify(data)


@app.get("/api/words/page")
@auth
def words_page():
    error = ready()
    if error:
        return error
    try:
        page = max(1, int(request.args.get("page", "1")))
        per_page = min(100, max(10, int(request.args.get("per_page", "50"))))
    except ValueError:
        return jsonify(error="Некорректные параметры страницы"), 400
    search = re.sub(r"[^\w\s'-]", " ", request.args.get("q", "").strip(), flags=re.UNICODE)[:80].strip()
    category = request.args.get("category", "").strip()
    query = db.table("words").select("*", count="exact").order("phrase")
    if category:
        query = query.eq("category", category)
    if search:
        pattern = f"%{search}%"
        query = query.or_(
            f"phrase.ilike.{pattern},transcription.ilike.{pattern},"
            f"translation.ilike.{pattern},example.ilike.{pattern},"
            f"example_translation.ilike.{pattern},category.ilike.{pattern}"
        )
    start = (page - 1) * per_page
    result = query.range(start, start + per_page - 1).execute()
    total = result.count or 0
    return jsonify(data=result.data or [], total=total, page=page, per_page=per_page,
                   pages=max(1, (total + per_page - 1) // per_page))


@app.get("/api/categories")
@auth
def categories():
    error = ready()
    if error:
        return error
    rows = db.table("words").select("category").execute().data or []
    return jsonify(sorted({(row.get("category") or "general").strip() for row in rows if (row.get("category") or "general").strip()}, key=str.casefold))


@app.post("/api/words")
@auth
def add():
    if not csrf():
        return jsonify(error="CSRF check failed"), 403
    error = ready()
    if error:
        return error
    row, issue = validate_word(request.get_json(silent=True))
    if issue:
        return jsonify(error=issue), 400
    key_phrase = normalize_phrase(row["phrase"])
    if any(normalize_phrase(item["phrase"]) == key_phrase for item in existing_phrases()):
        return jsonify(error="Такая фраза уже есть в словаре"), 409
    result = db.table("words").insert(row).execute()
    return jsonify(result.data[0]), 201


@app.put("/api/words/<int:wid>")
@auth
def edit(wid):
    if not csrf():
        return jsonify(error="CSRF check failed"), 403
    error = ready()
    if error:
        return error
    raw = request.get_json(silent=True) or {}
    row = {field: str(raw[field] or "").strip() for field in FIELDS if field in raw}
    if not row.get("phrase") or not row.get("translation"):
        return jsonify(error="Фраза и перевод обязательны"), 400
    for field, value in row.items():
        if len(value) > MAX_FIELD_LENGTHS[field]:
            return jsonify(error=f"Поле {field} превышает лимит {MAX_FIELD_LENGTHS[field]} символов"), 400
    key_phrase = normalize_phrase(row["phrase"])
    if any(item["id"] != wid and normalize_phrase(item["phrase"]) == key_phrase
           for item in existing_phrases()):
        return jsonify(error="Такая фраза уже есть в словаре"), 409
    result = db.table("words").update(row).eq("id", wid).execute()
    return jsonify(result.data[0] if result.data else {"ok": True})


@app.post("/api/words/import/preview")
@auth
def preview_import_words():
    if not csrf():
        return jsonify(error="CSRF check failed"), 403
    error = ready()
    if error:
        return error
    if request.content_length and request.content_length > 2 * 1024 * 1024:
        return jsonify(error="Файл импорта не должен превышать 2 МБ"), 413
    payload = request.get_json(silent=True)
    records = payload.get("words") if isinstance(payload, dict) else payload
    if not isinstance(records, list):
        return jsonify(error="Ожидается массив JSON или объект с массивом words"), 400
    if len(records) > 2000:
        return jsonify(error="За один импорт можно загрузить не более 2000 записей"), 400
    seen = {normalize_phrase(item["phrase"]) for item in existing_phrases()}
    accepted, duplicates, invalid = [], [], []
    for index, raw in enumerate(records, start=1):
        row, issue = validate_word(raw)
        if issue:
            invalid.append({"index": index, "error": issue})
            continue
        normalized = normalize_phrase(row["phrase"])
        if normalized in seen:
            duplicates.append({"index": index, "phrase": row["phrase"]})
            continue
        seen.add(normalized)
        accepted.append(row)
    return jsonify(received=len(records), accepted=len(accepted),
                   duplicates=duplicates, invalid=invalid,
                   skipped=len(duplicates) + len(invalid))


@app.post("/api/words/import")
@auth
def import_words():
    if not csrf():
        return jsonify(error="CSRF check failed"), 403
    error = ready()
    if error:
        return error
    if request.content_length and request.content_length > 2 * 1024 * 1024:
        return jsonify(error="Файл импорта не должен превышать 2 МБ"), 413
    payload = request.get_json(silent=True)
    records = payload.get("words") if isinstance(payload, dict) else payload
    if not isinstance(records, list):
        return jsonify(error="Ожидается массив JSON или объект с массивом words"), 400
    if len(records) > 2000:
        return jsonify(error="За один импорт можно загрузить не более 2000 записей"), 400

    seen = {normalize_phrase(item["phrase"]) for item in existing_phrases()}
    accepted, duplicates, invalid = [], [], []
    for index, raw in enumerate(records, start=1):
        row, issue = validate_word(raw)
        if issue:
            invalid.append({"index": index, "error": issue})
            continue
        normalized = normalize_phrase(row["phrase"])
        if normalized in seen:
            duplicates.append({"index": index, "phrase": row["phrase"]})
            continue
        seen.add(normalized)
        accepted.append(row)

    inserted = 0
    for offset in range(0, len(accepted), 100):
        batch = accepted[offset:offset + 100]
        result = db.table("words").insert(batch).execute()
        inserted += len(result.data or [])
    return jsonify(inserted=inserted, duplicates=duplicates, invalid=invalid,
                   received=len(records), skipped=len(duplicates) + len(invalid))


@app.get("/api/words/export")
@auth
def export_words():
    error = ready()
    if error:
        return error
    data = db.table("words").select("*").order("phrase").execute().data or []
    payload = json.dumps({"words": data}, ensure_ascii=False, indent=2)
    return Response(
        payload,
        mimetype="application/json",
        headers={"Content-Disposition": 'attachment; filename="english_dictionary_backup.json"'}
    )


@app.post("/api/words/bulk-category")
@auth
def bulk_category():
    if not csrf():
        return jsonify(error="CSRF check failed"), 403
    error = ready()
    if error:
        return error
    payload = request.get_json(silent=True) or {}
    ids = payload.get("ids")
    category = str(payload.get("category") or "").strip()
    if not isinstance(ids, list) or not ids or len(ids) > 2000:
        return jsonify(error="Выберите от 1 до 2000 записей"), 400
    if not category or len(category) > 80:
        return jsonify(error="Название категории должно содержать от 1 до 80 символов"), 400
    try:
        clean_ids = list(dict.fromkeys(int(item) for item in ids))
    except (TypeError, ValueError):
        return jsonify(error="Некорректный список ID"), 400
    result = db.table("words").update({"category": category}).in_("id", clean_ids).execute()
    return jsonify(updated=len(result.data or []), category=category)


@app.post("/api/categories/rename")
@auth
def rename_category():
    if not csrf():
        return jsonify(error="CSRF check failed"), 403
    error = ready()
    if error:
        return error
    payload = request.get_json(silent=True) or {}
    old = str(payload.get("old") or "").strip()
    new = str(payload.get("new") or "").strip()
    if not old or not new or len(new) > 80:
        return jsonify(error="Укажите старое и новое название (до 80 символов)"), 400
    result = db.table("words").update({"category": new}).eq("category", old).execute()
    return jsonify(updated=len(result.data or []), old=old, new=new)


@app.delete("/api/words/<int:wid>")
@auth
def delete(wid):
    if not csrf():
        return jsonify(error="CSRF check failed"), 403
    error = ready()
    if error:
        return error
    db.table("words").delete().eq("id", wid).execute()
    return jsonify(ok=True)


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


LEARNING_TYPES = {"word", "phrase", "dialogue", "listening", "grammar"}
LEARNING_LEVELS = {"A1", "A2", "B1", "B2", "C1", "C2"}
LEARNING_STATUSES = {"draft", "published", "archived"}
LEARNING_LIMITS = {
    "title": 200, "body": 4000, "translation": 2000,
    "example": 4000, "example_translation": 4000,
    "category": 80, "topic": 120, "audio_url": 1000,
}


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
    if row["audio_url"]:
        from urllib.parse import urlparse
        parsed = urlparse(row["audio_url"])
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return None, "Ссылка на аудио должна начинаться с http:// или https://"
    return row, None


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
    query = db.table("learning_items").select("*", count="exact").order("updated_at", desc=True)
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
    if search:
        pattern = f"%{search}%"
        query = query.or_(f"title.ilike.{pattern},body.ilike.{pattern},translation.ilike.{pattern},category.ilike.{pattern},topic.ilike.{pattern}")
    start = (page - 1) * per_page
    result = query.range(start, start + per_page - 1).execute()
    total = result.count or 0
    return jsonify(data=result.data or [], total=total, page=page, per_page=per_page,
                   pages=max(1, (total + per_page - 1) // per_page))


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


@app.get("/api/dashboard/summary")
@auth
def dashboard_summary():
    error = ready()
    if error:
        return error
    try:
        items = db.table("learning_items").select("id,item_type,status").execute().data or []
        courses = db.table("learning_courses").select("id,status").execute().data or []
        categories = db.table("learning_categories").select("id").execute().data or []
        counts = {"total": len(items), "draft": 0, "published": 0, "archived": 0,
                  "by_type": {}, "courses": len(courses), "categories": len(categories)}
        for item in items:
            counts[item.get("status", "draft")] = counts.get(item.get("status", "draft"), 0) + 1
            kind = item.get("item_type", "unknown")
            counts["by_type"][kind] = counts["by_type"].get(kind, 0) + 1
        counts["published_courses"] = sum(1 for c in courses if c.get("status") == "published")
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
        items = db.table("learning_items").select("*").order("id").execute().data or []
        courses = db.table("learning_courses").select("*").order("id").execute().data or []
        categories = db.table("learning_categories").select("*").order("id").execute().data or []
        payload = {
            "format": "english-learning-catalogue-v1",
            "exported_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "course_records": courses,
            "categories": categories,
            "items": items,
        }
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


if __name__ == "__main__":
    if not password:
        print("Set WEB_ADMIN_PASSWORD in .env first")
    app.run(host=os.getenv("WEB_HOST", "127.0.0.1"),
            port=int(os.getenv("WEB_PORT", "5050")), debug=False)
