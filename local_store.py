"""SQLite-first persistence with a Supabase-compatible query surface.

The compatibility surface keeps the existing bot/admin call sites stable while
all reads and writes happen locally. Mutations are recorded in a durable outbox.
The sync worker is deliberately opt-in until the initial cloud import is complete.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

load_dotenv()

PROJECT_ROOT = Path(__file__).resolve().parent


def _resolve_db_path(raw_path: str | os.PathLike[str]) -> Path:
    """Resolve relative database paths from the project directory, never process CWD."""
    path = Path(raw_path).expanduser()
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path.resolve()


DB_PATH = _resolve_db_path(os.getenv("LEARNING_DB_PATH", "data/learning.db"))
DB_PATH.parent.mkdir(parents=True, exist_ok=True)

JSON_COLUMNS = {"content", "tags", "queue", "state", "metadata", "details", "preferences", "history"}
TABLES = {
    "users": """
        id TEXT PRIMARY KEY, tg_id INTEGER UNIQUE, vk_id TEXT UNIQUE,
        link_code TEXT, link_code_expires_at TEXT,
        study_reminder_enabled INTEGER NOT NULL DEFAULT 0,
        study_reminder_time TEXT DEFAULT '19:00',
        study_reminder_timezone TEXT DEFAULT 'Europe/Moscow',
        last_reminder_date TEXT, created_at TEXT
    """,
    "learning_categories": """
        id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,
        description TEXT NOT NULL DEFAULT '', created_at TEXT
    """,
    "learning_courses": """
        id INTEGER PRIMARY KEY, title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
        level TEXT NOT NULL DEFAULT 'A1', category_id INTEGER, status TEXT NOT NULL DEFAULT 'draft',
        created_at TEXT, updated_at TEXT
    """,
    "learning_items": """
        id INTEGER PRIMARY KEY, item_type TEXT NOT NULL, title TEXT NOT NULL,
        body TEXT NOT NULL DEFAULT '', translation TEXT NOT NULL DEFAULT '',
        example TEXT NOT NULL DEFAULT '', example_translation TEXT NOT NULL DEFAULT '',
        level TEXT NOT NULL DEFAULT 'A1', category TEXT NOT NULL DEFAULT 'general',
        topic TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'draft',
        audio_url TEXT NOT NULL DEFAULT '', content TEXT NOT NULL DEFAULT '{}',
        tags TEXT NOT NULL DEFAULT '[]', course_id INTEGER, created_at TEXT, updated_at TEXT,
        UNIQUE(item_type, title)
    """,
    "user_item_progress": """
        id INTEGER PRIMARY KEY, user_id TEXT NOT NULL, item_id INTEGER NOT NULL,
        correct_streak INTEGER NOT NULL DEFAULT 0, mistakes_count INTEGER NOT NULL DEFAULT 0,
        mastery_score INTEGER NOT NULL DEFAULT 0, in_mistakes_pool INTEGER NOT NULL DEFAULT 0,
        total_attempts INTEGER NOT NULL DEFAULT 0, correct_answers INTEGER NOT NULL DEFAULT 0,
        next_review TEXT, last_review_at TEXT, updated_at TEXT,
        UNIQUE(user_id, item_id)
    """,
    "learning_sessions": """
        id INTEGER PRIMARY KEY, user_id TEXT NOT NULL, platform TEXT NOT NULL DEFAULT 'tg',
        session_type TEXT NOT NULL DEFAULT 'mixed', status TEXT NOT NULL DEFAULT 'active',
        current_item_id INTEGER, queue TEXT NOT NULL DEFAULT '[]', state TEXT NOT NULL DEFAULT '{}',
        items_total INTEGER NOT NULL DEFAULT 0, answered_count INTEGER NOT NULL DEFAULT 0,
        correct_count INTEGER NOT NULL DEFAULT 0, started_at TEXT, paused_at TEXT,
        ended_at TEXT, updated_at TEXT
    """,
    "answer_events": """
        id INTEGER PRIMARY KEY, user_id TEXT NOT NULL, item_id INTEGER NOT NULL,
        session_id INTEGER, skill TEXT NOT NULL, is_correct INTEGER NOT NULL,
        response_text TEXT NOT NULL DEFAULT '', expected_text TEXT NOT NULL DEFAULT '',
        response_time_ms INTEGER, metadata TEXT NOT NULL DEFAULT '{}', created_at TEXT
    """,
    "user_skill_levels": """
        id INTEGER PRIMARY KEY, user_id TEXT NOT NULL, skill TEXT NOT NULL,
        cefr_level TEXT NOT NULL DEFAULT 'A1', confidence REAL NOT NULL DEFAULT 0,
        sample_count INTEGER NOT NULL DEFAULT 0, updated_at TEXT,
        UNIQUE(user_id, skill)
    """,
    "exam_attempts": """
        id INTEGER PRIMARY KEY, user_id TEXT NOT NULL, session_id INTEGER,
        period TEXT NOT NULL DEFAULT 'all', total_questions INTEGER NOT NULL DEFAULT 0,
        correct_answers INTEGER NOT NULL DEFAULT 0, mistakes INTEGER NOT NULL DEFAULT 0,
        passed INTEGER NOT NULL DEFAULT 0, details TEXT NOT NULL DEFAULT '{}',
        started_at TEXT, completed_at TEXT
    """,
    "user_settings": """
        user_id TEXT PRIMARY KEY, timezone TEXT NOT NULL DEFAULT 'Europe/Moscow',
        notifications_enabled INTEGER NOT NULL DEFAULT 0, notification_time TEXT DEFAULT '19:00',
        preferences TEXT NOT NULL DEFAULT '{}', updated_at TEXT
    """,
    "ai_tutor_sessions": """
        id INTEGER PRIMARY KEY, session_key TEXT NOT NULL UNIQUE, user_id TEXT,
        history TEXT NOT NULL DEFAULT '[]', mode TEXT NOT NULL DEFAULT 'free',
        dialogue_item_id INTEGER, updated_at TEXT
    """,
}

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()

def _pk(table: str) -> str:
    return "user_id" if table == "user_settings" else "id"

_db_initialized = False
_db_initialized_path = None
_db_init_lock = threading.Lock()

def _connect():
    con = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA busy_timeout=30000")
    return con

class _session:
    """Open a connection and always close it. sqlite's own context manager does not."""
    def __enter__(self):
        self.con = _connect()
        return self.con
    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                if self.con.in_transaction:
                    self.con.commit()
            else:
                self.con.rollback()
        finally:
            self.con.close()
        return False

def init_db(*, force: bool = False):
    global _db_initialized, _db_initialized_path
    path = str(DB_PATH)
    if not force and _db_initialized and _db_initialized_path == path:
        return
    with _db_init_lock:
        if not force and _db_initialized and _db_initialized_path == path:
            return
        with _session() as con:
            for table, schema in TABLES.items():
                con.execute(f'CREATE TABLE IF NOT EXISTS "{table}" ({schema})')
            con.execute("""CREATE TABLE IF NOT EXISTS sync_outbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT, table_name TEXT NOT NULL,
                operation TEXT NOT NULL, row_id TEXT NOT NULL, payload TEXT NOT NULL,
                created_at TEXT NOT NULL, next_attempt_at TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT,
                UNIQUE(table_name, operation, row_id, payload)
            )""")
            con.execute("CREATE INDEX IF NOT EXISTS sync_outbox_due_idx ON sync_outbox(next_attempt_at, id)")
            con.execute("CREATE INDEX IF NOT EXISTS learning_items_status_idx ON learning_items(status, level, item_type)")
            con.execute("CREATE INDEX IF NOT EXISTS learning_items_status_type_course_idx ON learning_items(status, item_type, course_id)")
            con.execute("CREATE UNIQUE INDEX IF NOT EXISTS learning_items_type_title_ci_idx ON learning_items(item_type, lower(trim(title)))")
            con.execute("CREATE INDEX IF NOT EXISTS answer_events_user_date_idx ON answer_events(user_id, created_at)")
            con.execute("CREATE INDEX IF NOT EXISTS sessions_user_status_idx ON learning_sessions(user_id, status, started_at)")
            con.execute("CREATE INDEX IF NOT EXISTS progress_user_review_idx ON user_item_progress(user_id, next_review)")
            # Older databases defaulted reminders to Europe/Berlin. Rewrite that untouched default once.
            con.execute("CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            done = con.execute(
                "SELECT 1 FROM schema_meta WHERE key='reminder_default_moscow'"
            ).fetchone()
            if not done:
                con.execute("""
                    UPDATE users
                    SET study_reminder_timezone='Europe/Moscow'
                    WHERE IFNULL(study_reminder_enabled, 0)=0
                      AND study_reminder_timezone='Europe/Berlin'
                      AND last_reminder_date IS NULL
                """)
                con.execute(
                    "INSERT INTO schema_meta(key, value) VALUES('reminder_default_moscow', '1')"
                )
            started = con.execute(
                "SELECT 1 FROM schema_meta WHERE key='session_started_at_backfill'"
            ).fetchone()
            if not started:
                con.execute("""
                    UPDATE learning_sessions
                    SET started_at=COALESCE(NULLIF(started_at, ''), updated_at, datetime('now'))
                    WHERE started_at IS NULL OR trim(started_at)=''
                """)
                con.execute("""
                    UPDATE exam_attempts
                    SET started_at=COALESCE(NULLIF(started_at, ''), completed_at, datetime('now'))
                    WHERE started_at IS NULL OR trim(started_at)=''
                """)
                con.execute(
                    "INSERT INTO schema_meta(key, value) VALUES('session_started_at_backfill', '1')"
                )
        _db_initialized = True
        _db_initialized_path = path

def database_diagnostics() -> dict[str, Any]:
    """Return safe startup diagnostics shared by the bot and admin service."""
    init_db()
    with _session() as con:
        published_items = con.execute(
            "SELECT COUNT(*) FROM learning_items WHERE lower(trim(status))='published'"
        ).fetchone()[0]
        published_courses = con.execute(
            "SELECT COUNT(*) FROM learning_courses WHERE lower(trim(status))='published'"
        ).fetchone()[0]
        items_by_type = {
            row["item_type"]: row["n"]
            for row in con.execute(
                "SELECT item_type, COUNT(*) AS n FROM learning_items "
                "WHERE lower(trim(status))='published' GROUP BY item_type ORDER BY item_type"
            ).fetchall()
        }
        items_by_status = {
            row["status"] or "<NULL>": row["n"]
            for row in con.execute(
                "SELECT status, COUNT(*) AS n FROM learning_items GROUP BY status ORDER BY status"
            ).fetchall()
        }
        courses_by_status = {
            row["status"] or "<NULL>": row["n"]
            for row in con.execute(
                "SELECT status, COUNT(*) AS n FROM learning_courses GROUP BY status ORDER BY status"
            ).fetchall()
        }
    return {
        "path": str(DB_PATH),
        "exists": DB_PATH.is_file(),
        "size_bytes": DB_PATH.stat().st_size if DB_PATH.is_file() else 0,
        "published_items": published_items,
        "published_courses": published_courses,
        "published_items_by_type": items_by_type,
        "items_by_status": items_by_status,
        "courses_by_status": courses_by_status,
    }


def _decode(row):
    if row is None:
        return None
    item = dict(row)
    for key in JSON_COLUMNS.intersection(item):
        raw = item[key]
        if isinstance(raw, str):
            try: item[key] = json.loads(raw)
            except (TypeError, ValueError): pass
    for key in ("study_reminder_enabled", "in_mistakes_pool", "is_correct", "notifications_enabled", "passed"):
        if key in item and item[key] is not None:
            item[key] = bool(item[key])
    return item

def _encode_value(key, value):
    if key in JSON_COLUMNS and value is not None:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if isinstance(value, bool):
        return int(value)
    return value

@dataclass
class Result:
    data: list[dict]

class _Not:
    def __init__(self, query): self.query = query
    def is_(self, column, value): return self.query._where(column, "IS NOT" if value == "null" else "!=", None if value == "null" else value)

class Query:
    def __init__(self, table):
        if table not in TABLES: raise ValueError(f"Unknown local table: {table}")
        self.table = table
        self.columns = "*"
        self.filters = []
        self.params = []
        self.sorts = []
        self.max_rows = None
        self.offset = 0
        self.action = "select"
        self.payload = None
        self.conflict = None
        self.not_ = _Not(self)
        self.count_mode = None

    def select(self, columns="*", count=None): 
        self.columns=columns
        self.action="select"
        self.count_mode = count  # игнорируем, но не падаем
        return self
    def insert(self, values): self.action="insert"; self.payload=values; return self
    def update(self, values): self.action="update"; self.payload=values; return self
    def upsert(self, values, on_conflict=None): self.action="upsert"; self.payload=values; self.conflict=on_conflict; return self
    def delete(self): self.action="delete"; return self
    def _where(self, col, op, value):
        if not col.replace("_","").isalnum(): raise ValueError("Invalid column")
        if op == "IN":
            vals=list(value)
            if not vals: self.filters.append(("0", "", []))
            else: self.filters.append((f'"{col}" IN ({",".join("?" for _ in vals)})', "", [_encode_value(col,v) for v in vals]))
        elif op in ("IS","IS NOT") and value is None:
            self.filters.append((f'"{col}" {op} NULL', "", []))
        else:
            self.filters.append((f'"{col}" {op} ?', "", [_encode_value(col,value)]))
        return self
    def eq(self,c,v): return self._where(c,"=",v)
    def neq(self,c,v): return self._where(c,"!=",v)
    def gt(self,c,v): return self._where(c,">",v)
    def gte(self,c,v): return self._where(c,">=",v)
    def lt(self,c,v): return self._where(c,"<",v)
    def lte(self,c,v): return self._where(c,"<=",v)
    def is_(self,c,v): return self._where(c,"IS",None if v=="null" else v)
    def in_(self,c,v): return self._where(c,"IN",v)
    def order(self,c,desc=False):
        if not c.replace("_","").isalnum(): raise ValueError("Invalid sort column")
        self.sorts.append(f'"{c}" {"DESC" if desc else "ASC"}'); return self
    def limit(self,n): self.max_rows=max(0,int(n)); return self
    def range(self,start,end): self.offset=max(0,int(start)); self.max_rows=max(0,int(end)-int(start)+1); return self

    def execute(self):
        init_db()
        with _session() as con:
            where = " WHERE " + " AND ".join(x[0] for x in self.filters) if self.filters else ""
            params=[p for f in self.filters for p in f[2]]
            if self.action != "select":
                con.execute("BEGIN IMMEDIATE")
            if self.action == "select":
                sql=f'SELECT {self.columns} FROM "{self.table}"{where}'
                if self.sorts: sql += " ORDER BY " + ",".join(self.sorts)
                if self.max_rows is not None: sql += " LIMIT ? OFFSET ?"; params += [self.max_rows,self.offset]
                elif self.offset: sql += " LIMIT -1 OFFSET ?"; params += [self.offset]
                return Result([_decode(x) for x in con.execute(sql,params).fetchall()])
            if self.action == "delete":
                key_col = _pk(self.table)
                prior = con.execute(f'SELECT * FROM "{self.table}"{where}',params).fetchall()
                con.execute(f'DELETE FROM "{self.table}"{where}',params)
                deleted = [_decode(x) or {} for x in prior]
                for olddata in deleted:
                    _enqueue(con,self.table,"delete",olddata.get(key_col),{})
                con.execute("COMMIT")
                return Result(deleted)
            values = self.payload if isinstance(self.payload,list) else [self.payload]
            output=[]
            for raw in values:
                if not isinstance(raw,dict): raise ValueError("Mutation payload must be an object")
                row=dict(raw)
                # Only new user rows get an id. Putting it on UPDATE rewrote the primary key
                # and detached progress, settings, and reminders from the learner.
                if self.action == "insert" and self.table=="users" and not row.get("id"):
                    row["id"]=str(uuid.uuid4())
                if self.action == "insert" and "created_at" in TABLES[self.table] and "created_at" not in row:
                    row["created_at"]=_now()
                if "updated_at" in TABLES[self.table] and "updated_at" not in row:
                    row["updated_at"]=_now()
                cols=list(row)
                vals=[_encode_value(k,row[k]) for k in cols]
                if self.action == "insert":
                    marks=",".join("?" for _ in cols)
                    cur=con.execute(f'INSERT INTO "{self.table}" ({",".join(chr(34)+c+chr(34) for c in cols)}) VALUES ({marks})',vals)
                    if "id" not in row: row["id"]=cur.lastrowid
                elif self.action == "upsert":
                    keys=[x.strip() for x in (self.conflict or "id").split(",")]
                    marks=",".join("?" for _ in cols)
                    updates=[c for c in cols if c not in keys]
                    conflict=",".join(f'"{k}"' for k in keys)
                    tail=(" DO UPDATE SET "+",".join(f'"{c}"=excluded."{c}"' for c in updates)) if updates else " DO NOTHING"
                    con.execute(f'INSERT INTO "{self.table}" ({",".join(chr(34)+c+chr(34) for c in cols)}) VALUES ({marks}) ON CONFLICT ({conflict}){tail}',vals)
                    keyvals=[row[k] for k in keys]
                    found=con.execute(f'SELECT * FROM "{self.table}" WHERE '+ " AND ".join(f'"{k}"=?' for k in keys),keyvals).fetchone()
                    row=_decode(found) or row
                else:
                    key_col = _pk(self.table)
                    prior = con.execute(f'SELECT * FROM "{self.table}"{where}',params).fetchall()
                    sets=",".join(f'"{c}"=?' for c in cols)
                    cur=con.execute(f'UPDATE "{self.table}" SET {sets}{where}',vals+params)
                    if cur.rowcount==0: continue
                    for oldrow in prior:
                        olddata = _decode(oldrow) or {}
                        key_value = olddata.get(key_col)
                        rowdb = con.execute(f'SELECT * FROM "{self.table}" WHERE "{key_col}"=?',(key_value,)).fetchone()
                        saved = _decode(rowdb) if rowdb else olddata
                        output.append(saved)
                        _enqueue(con,self.table,"upsert",key_value,saved)
                    continue
                key_col = _pk(self.table)
                rowdb=con.execute(f'SELECT * FROM "{self.table}" WHERE "{key_col}"=?',(row.get(key_col),)).fetchone() if row.get(key_col) is not None else None
                saved=_decode(rowdb) if rowdb else row
                output.append(saved)
                _enqueue(con,self.table,"upsert",saved.get(key_col),saved)
            con.execute("COMMIT")
            return Result(output)

USER_FK_TABLES = (
    "learning_sessions", "answer_events", "exam_attempts",
    "user_item_progress", "user_skill_levels", "user_settings",
    "ai_tutor_sessions",
)
CONFLICT_TARGET = {
    "users": "id",
    "user_settings": "user_id",
    "user_item_progress": "user_id,item_id",
    "user_skill_levels": "user_id,skill",
    "ai_tutor_sessions": "session_key",
}

def _enqueue(con, table, operation, row_id, payload):
    if row_id is None: return
    now=_now()
    blob=json.dumps(payload,ensure_ascii=False,default=str)
    existing=con.execute(
        """SELECT id FROM sync_outbox
           WHERE table_name=? AND operation=? AND row_id=?
           ORDER BY id DESC LIMIT 1""",
        (table, operation, str(row_id)),
    ).fetchone()
    if existing:
        con.execute(
            """UPDATE sync_outbox
               SET payload=?, created_at=?, next_attempt_at=?, attempts=0, last_error=NULL
               WHERE id=?""",
            (blob, now, now, existing["id"]),
        )
        con.execute(
            """DELETE FROM sync_outbox
               WHERE table_name=? AND operation=? AND row_id=? AND id!=?""",
            (table, operation, str(row_id), existing["id"]),
        )
        return
    con.execute("""INSERT OR IGNORE INTO sync_outbox
        (table_name,operation,row_id,payload,created_at,next_attempt_at)
        VALUES(?,?,?,?,?,?)""",
        (table,operation,str(row_id),blob,now,now))

class LocalClient:
    def table(self,name): return Query(name)

init_db()
supabase = LocalClient()

BOOL_COLUMNS = {
    "study_reminder_enabled", "in_mistakes_pool", "is_correct",
    "notifications_enabled", "passed",
}
JSON_REMOTE_COLUMNS = JSON_COLUMNS
TEXT_ID_TABLES = {"users", "user_settings"}
SYNC_TABLES = tuple(TABLES)
SYNC_PRIORITY = {
    "users": 0,
    "learning_categories": 1,
    "learning_courses": 2,
    "learning_items": 3,
    "user_settings": 4,
    "user_item_progress": 5,
    "learning_sessions": 6,
    "user_skill_levels": 7,
    "exam_attempts": 8,
    "answer_events": 9,
    "ai_tutor_sessions": 10,
}
OPTIONAL_TIMESTAMPS = {
    "paused_at", "ended_at", "completed_at", "next_review", "last_review_at",
    "link_code_expires_at", "last_reminder_date",
}
REQUIRED_TIMESTAMPS = {"started_at", "created_at", "updated_at"}

def _meta_get(key, default=""):
    init_db()
    with _session() as con:
        row = con.execute("SELECT value FROM schema_meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default

def _meta_set(key, value):
    init_db()
    with _session() as con:
        con.execute(
            "INSERT INTO schema_meta(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )

def get_sync_settings() -> dict:
    raw_interval = _meta_get("sync_interval", "30")
    try:
        interval = max(5, min(3600, int(raw_interval)))
    except (TypeError, ValueError):
        interval = 30
    last_result = _meta_get("sync_last_result", "")
    parsed = None
    if last_result:
        try:
            parsed = json.loads(last_result)
        except (TypeError, ValueError):
            parsed = last_result
    return {
        "enabled": _meta_get("sync_enabled", "1") == "1",
        "interval": interval,
        "last_run": _meta_get("sync_last_run", "") or None,
        "last_result": parsed,
        "last_error": _meta_get("sync_last_error", "") or None,
    }

def set_sync_settings(enabled=None, interval=None) -> dict:
    if enabled is not None:
        _meta_set("sync_enabled", "1" if enabled else "0")
    if interval is not None:
        value = max(5, min(3600, int(interval)))
        _meta_set("sync_interval", str(value))
    _sync_wake.set()
    return get_sync_settings()

def _credentials():
    url = (os.getenv("SUPABASE_URL") or "").strip()
    service = (os.getenv("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
    fallback = (os.getenv("SUPABASE_KEY") or "").strip()
    return url, service or fallback, bool(service)

def _blank(value) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())

def _remote_payload(table: str, payload: dict) -> dict:
    """SQLite types → PostgREST/Supabase types."""
    row = {}
    for key, value in (payload or {}).items():
        if key in BOOL_COLUMNS:
            row[key] = bool(value) if value is not None else False
            continue
        if key in JSON_REMOTE_COLUMNS:
            if isinstance(value, str):
                try:
                    value = json.loads(value)
                except (TypeError, ValueError):
                    value = {} if key != "tags" else []
            if key == "tags" and not isinstance(value, list):
                value = []
            row[key] = value
            continue
        if key == "last_reminder_date" and value:
            text = str(value)
            row[key] = text[:10] if len(text) >= 10 else text
            continue
        if key in {"study_reminder_time", "notification_time"} and value:
            text = str(value).strip()
            row[key] = text[:5] if len(text) >= 5 else text
            continue
        row[key] = value
    fallback = row.get("updated_at") or row.get("created_at") or row.get("started_at") or _now()
    for key in REQUIRED_TIMESTAMPS:
        if key in row and _blank(row.get(key)):
            row[key] = fallback
        elif key == "started_at" and table in {"learning_sessions", "exam_attempts"} and _blank(row.get(key)):
            row[key] = fallback
    if table in {"learning_sessions", "exam_attempts"} and _blank(row.get("started_at")):
        row["started_at"] = fallback
    for key in OPTIONAL_TIMESTAMPS:
        if key in row and _blank(row.get(key)):
            row.pop(key, None)
    return row

def _outbox_order_sql() -> str:
    upsert_cases = " ".join(
        f"WHEN '{name}' THEN {rank}" for name, rank in SYNC_PRIORITY.items()
    )
    return (
        "CASE WHEN operation='delete' THEN 100 - CASE table_name "
        f"{upsert_cases} ELSE 50 END ELSE CASE table_name {upsert_cases} ELSE 50 END END, id"
    )

def _remote_id(table: str, row_id):
    if table in TEXT_ID_TABLES:
        return str(row_id)
    try:
        return int(row_id)
    except (TypeError, ValueError):
        return row_id

def sync_status():
    init_db()
    with _session() as con:
        pending = con.execute("SELECT COUNT(*) AS n FROM sync_outbox").fetchone()["n"]
        due = con.execute(
            "SELECT COUNT(*) AS n FROM sync_outbox WHERE next_attempt_at<=?", (_now(),)
        ).fetchone()["n"]
        failed = con.execute(
            "SELECT COUNT(*) AS n FROM sync_outbox WHERE attempts>0"
        ).fetchone()["n"]
        oldest = con.execute("SELECT MIN(created_at) AS v FROM sync_outbox").fetchone()["v"]
        errors = con.execute(
            """SELECT table_name, operation, row_id, attempts, last_error, next_attempt_at
               FROM sync_outbox WHERE last_error IS NOT NULL
               ORDER BY attempts DESC, id DESC LIMIT 20"""
        ).fetchall()
    url, key, has_service = _credentials()
    settings = get_sync_settings()
    return {
        "pending": pending,
        "due": due,
        "failed": failed,
        "oldest": oldest,
        "errors": [dict(row) for row in errors],
        "configured": bool(url and key),
        "has_service_role": has_service,
        "enabled": settings["enabled"],
        "interval": settings["interval"],
        "last_run": settings["last_run"],
        "last_result": settings["last_result"],
        "last_error": settings["last_error"],
        "tables": list(SYNC_TABLES),
        "worker": _sync_started,
    }

def enqueue_snapshot(tables=None) -> dict:
    """Queue current local rows for upsert so an empty/outdated cloud copy can catch up."""
    wanted = [name for name in (tables or SYNC_TABLES) if name in TABLES]
    queued = 0
    init_db()
    repair_orphan_user_fks()
    compact_outbox()
    with _session() as con:
        for table in wanted:
            rows = con.execute(f'SELECT * FROM "{table}"').fetchall()
            for row in rows:
                data = _decode(row) or {}
                key_value = data.get(_pk(table))
                if key_value is None:
                    continue
                _enqueue(con, table, "upsert", key_value, data)
                queued += 1
    return {"queued": queued, "tables": wanted, "pending": sync_status()["pending"]}

def compact_outbox() -> int:
    """Keep one job per table/operation/row, the newest payload."""
    init_db()
    with _session() as con:
        cur = con.execute("""
            DELETE FROM sync_outbox
            WHERE id NOT IN (
                SELECT MAX(id) FROM sync_outbox GROUP BY table_name, operation, row_id
            )
        """)
        return cur.rowcount if cur.rowcount is not None else 0

def _later_stamp(left, right):
    values = [value for value in (left, right) if value]
    if not values:
        return None
    return max(str(value) for value in values)

def _earlier_stamp(left, right):
    values = [value for value in (left, right) if value]
    if not values:
        return None
    return min(str(value) for value in values)

def repair_orphan_user_fks() -> dict:
    """Reattach leftover rows after account linking without breaking unique keys."""
    init_db()
    moved = 0
    merged = 0
    with _session() as con:
        users = [row["id"] for row in con.execute("SELECT id FROM users").fetchall()]
        if len(users) != 1:
            return {"target": None, "moved": 0, "merged": 0, "users": len(users)}
        target = users[0]
        for table in ("learning_sessions", "answer_events", "exam_attempts", "ai_tutor_sessions"):
            cur = con.execute(
                f'''UPDATE "{table}" SET user_id=?
                    WHERE user_id IS NOT NULL AND user_id NOT IN (SELECT id FROM users)''',
                (target,),
            )
            moved += cur.rowcount or 0
        orphans = con.execute(
            """SELECT * FROM user_item_progress
               WHERE user_id IS NOT NULL AND user_id NOT IN (SELECT id FROM users)"""
        ).fetchall()
        for orphan in orphans:
            existing = con.execute(
                "SELECT * FROM user_item_progress WHERE user_id=? AND item_id=?",
                (target, orphan["item_id"]),
            ).fetchone()
            if existing:
                con.execute(
                    """UPDATE user_item_progress SET
                        correct_streak=?, mistakes_count=?, mastery_score=?,
                        in_mistakes_pool=?, total_attempts=?, correct_answers=?,
                        next_review=?, last_review_at=?, updated_at=?
                       WHERE id=?""",
                    (
                        max(int(existing["correct_streak"] or 0), int(orphan["correct_streak"] or 0)),
                        int(existing["mistakes_count"] or 0) + int(orphan["mistakes_count"] or 0),
                        max(int(existing["mastery_score"] or 0), int(orphan["mastery_score"] or 0)),
                        1 if existing["in_mistakes_pool"] or orphan["in_mistakes_pool"] else 0,
                        int(existing["total_attempts"] or 0) + int(orphan["total_attempts"] or 0),
                        int(existing["correct_answers"] or 0) + int(orphan["correct_answers"] or 0),
                        _earlier_stamp(existing["next_review"], orphan["next_review"]),
                        _later_stamp(existing["last_review_at"], orphan["last_review_at"]),
                        _now(),
                        existing["id"],
                    ),
                )
                con.execute("DELETE FROM user_item_progress WHERE id=?", (orphan["id"],))
                merged += 1
            else:
                con.execute(
                    "UPDATE user_item_progress SET user_id=? WHERE id=?",
                    (target, orphan["id"]),
                )
                moved += 1
        skill_orphans = con.execute(
            """SELECT * FROM user_skill_levels
               WHERE user_id IS NOT NULL AND user_id NOT IN (SELECT id FROM users)"""
        ).fetchall()
        for orphan in skill_orphans:
            existing = con.execute(
                "SELECT * FROM user_skill_levels WHERE user_id=? AND skill=?",
                (target, orphan["skill"]),
            ).fetchone()
            if existing:
                con.execute("DELETE FROM user_skill_levels WHERE id=?", (orphan["id"],))
                merged += 1
            else:
                con.execute(
                    "UPDATE user_skill_levels SET user_id=? WHERE id=?",
                    (target, orphan["id"]),
                )
                moved += 1
        settings_orphans = con.execute(
            """SELECT user_id FROM user_settings
               WHERE user_id NOT IN (SELECT id FROM users)"""
        ).fetchall()
        target_settings = con.execute(
            "SELECT user_id FROM user_settings WHERE user_id=?", (target,)
        ).fetchone()
        for orphan in settings_orphans:
            if target_settings:
                con.execute("DELETE FROM user_settings WHERE user_id=?", (orphan["user_id"],))
                merged += 1
            else:
                con.execute(
                    "UPDATE user_settings SET user_id=? WHERE user_id=?",
                    (target, orphan["user_id"]),
                )
                moved += 1
                target_settings = {"user_id": target}
    return {"target": target, "moved": moved, "merged": merged, "users": 1}

def _conflict_target(table: str) -> str:
    return CONFLICT_TARGET.get(table, "id")

def _is_unique_violation(exc) -> bool:
    text = str(exc).lower()
    return "23505" in text or "duplicate key" in text

def _is_fk_violation(exc) -> bool:
    text = str(exc)
    return "23503" in text or "foreign key" in text.lower()

def _upsert_remote_row(remote, table: str, prepared: dict):
    """Upsert one cloud row, recovering from unique/session FK clashes."""
    try:
        remote.table(table).upsert(prepared, on_conflict=_conflict_target(table)).execute()
        return
    except Exception as exc:
        if table == "user_item_progress" and _is_unique_violation(exc):
            update = {key: value for key, value in prepared.items() if key != "id"}
            remote.table(table).update(update).eq("user_id", prepared["user_id"]).eq(
                "item_id", prepared["item_id"]
            ).execute()
            return
        if table == "user_skill_levels" and _is_unique_violation(exc):
            update = {key: value for key, value in prepared.items() if key != "id"}
            remote.table(table).update(update).eq("user_id", prepared["user_id"]).eq(
                "skill", prepared["skill"]
            ).execute()
            return
        if table == "answer_events" and _is_fk_violation(exc) and "session_id" in str(exc):
            prepared = dict(prepared)
            prepared["session_id"] = None
            remote.table(table).upsert(prepared, on_conflict="id").execute()
            return
        raise

def _upsert_remote_user(remote, local_row: dict, cache: dict) -> str:
    """Place the local user in Supabase. If tg_id/vk_id already exist, reuse that row."""
    local_id = str(local_row["id"])
    if local_id in cache:
        return cache[local_id]
    payload = _remote_payload("users", local_row)
    try:
        remote.table("users").upsert(payload, on_conflict="id").execute()
        cache[local_id] = local_id
        return local_id
    except Exception as exc:
        if not _is_unique_violation(exc):
            raise
        for column in ("tg_id", "vk_id"):
            value = local_row.get(column)
            if value in (None, ""):
                continue
            found = remote.table("users").select("id").eq(column, value).limit(1).execute().data or []
            if not found:
                continue
            cloud_id = str(found[0]["id"])
            update = {key: val for key, val in payload.items() if key != "id"}
            if update:
                remote.table("users").update(update).eq("id", cloud_id).execute()
            cache[local_id] = cloud_id
            return cloud_id
        raise

def _current_local_row(con, table: str, row_id) -> dict | None:
    if table not in TABLES or row_id in (None, ""):
        return None
    key = _pk(table)
    lookup = row_id if table in TEXT_ID_TABLES else _remote_id(table, row_id)
    found = con.execute(f'SELECT * FROM "{table}" WHERE "{key}"=?', (lookup,)).fetchone()
    return _decode(found) if found else None

def _prepare_child_payload(con, remote, table: str, payload: dict, user_cache: dict, row_id=None) -> dict | None:
    """Use the live local row, map user_id onto the cloud user, skip dead parents."""
    current = _current_local_row(con, table, row_id)
    if current:
        payload = current
    elif table != "users":
        return None
    row = _remote_payload(table, payload)
    if table == "users":
        local = current or con.execute("SELECT * FROM users WHERE id=?", (str(payload.get("id") or ""),)).fetchone()
        local = _decode(local) if local is not None and not isinstance(local, dict) else local
        if not local:
            return None
        mapped = _upsert_remote_user(remote, local, user_cache)
        row["id"] = mapped
        return row
    user_id = row.get("user_id")
    if user_id:
        local = con.execute("SELECT * FROM users WHERE id=?", (str(user_id),)).fetchone()
        if not local:
            return None
        row["user_id"] = _upsert_remote_user(remote, _decode(local), user_cache)
    if table in {"user_item_progress", "user_skill_levels", "ai_tutor_sessions"}:
        row.pop("id", None)
    if table == "answer_events" and row.get("session_id") is not None:
        session = _current_local_row(con, "learning_sessions", row.get("session_id"))
        if session:
            session_row = _remote_payload("learning_sessions", session)
            session_user = con.execute("SELECT * FROM users WHERE id=?", (str(session.get("user_id") or ""),)).fetchone()
            if session_user:
                session_row["user_id"] = _upsert_remote_user(remote, _decode(session_user), user_cache)
                try:
                    remote.table("learning_sessions").upsert(session_row, on_conflict="id").execute()
                except Exception:
                    row["session_id"] = None
            else:
                row["session_id"] = None
        else:
            row["session_id"] = None
    return row

def retry_failed_sync() -> dict:
    init_db()
    with _session() as con:
        cur = con.execute(
            "UPDATE sync_outbox SET next_attempt_at=?, attempts=0 WHERE attempts>0 OR last_error IS NOT NULL",
            (_now(),),
        )
        updated = cur.rowcount if cur.rowcount is not None else 0
    _sync_wake.set()
    return {"retried": updated, "pending": sync_status()["pending"]}

def sync_once(batch_size=50):
    """Push queued local mutations to Supabase; safe to call repeatedly."""
    url, key, _has_service = _credentials()
    if not url or not key:
        status = sync_status()
        return {"sent": 0, "pending": status["pending"], "configured": False, "failed": status["failed"]}
    repair_orphan_user_fks()
    compact_outbox()
    from supabase import create_client
    remote = create_client(url, key)
    with _session() as con:
        jobs = con.execute(
            "SELECT * FROM sync_outbox WHERE next_attempt_at<=? "
            f"ORDER BY {_outbox_order_sql()} LIMIT ?",
            (_now(), max(1, min(int(batch_size), 200))),
        ).fetchall()
    sent = 0
    errors = 0
    skipped = 0
    user_cache = {}
    for job in jobs:
        try:
            payload = json.loads(job["payload"]) if job["operation"] != "delete" else {}
            q = remote.table(job["table_name"])
            if job["operation"] == "delete":
                key_name = "user_id" if job["table_name"] == "user_settings" else "id"
                q.delete().eq(key_name, _remote_id(job["table_name"], job["row_id"])).execute()
            else:
                with _session() as con:
                    prepared = _prepare_child_payload(
                        con, remote, job["table_name"], payload, user_cache, job["row_id"]
                    )
                if prepared is None:
                    with _session() as con:
                        con.execute("DELETE FROM sync_outbox WHERE id=?", (job["id"],))
                    skipped += 1
                    continue
                _upsert_remote_row(remote, job["table_name"], prepared)
            with _session() as con:
                con.execute("DELETE FROM sync_outbox WHERE id=?", (job["id"],))
            sent += 1
        except Exception as exc:
            errors += 1
            attempts = int(job["attempts"]) + 1
            delay = min(3600, 5 * (2 ** min(attempts, 10)))
            with _session() as con:
                con.execute(
                    "UPDATE sync_outbox SET attempts=?,last_error=?,next_attempt_at=? WHERE id=?",
                    (
                        attempts,
                        str(exc)[:1000],
                        datetime.fromtimestamp(time.time() + delay, timezone.utc).isoformat(),
                        job["id"],
                    ),
                )
    result = {
        "sent": sent,
        "errors": errors,
        "skipped": skipped,
        "pending": sync_status()["pending"],
        "configured": True,
        "failed": sync_status()["failed"],
    }
    _meta_set("sync_last_run", _now())
    _meta_set("sync_last_result", json.dumps(result))
    if errors:
        _meta_set("sync_last_error", f"{errors} job(s) failed in last batch")
    elif sent:
        _meta_set("sync_last_error", "")
    return result

_sync_started=False
_sync_lock=threading.Lock()
_sync_wake=threading.Event()

def start_sync_worker(interval=30):
    global _sync_started
    if interval and _meta_get("sync_interval", "") == "":
        _meta_set("sync_interval", str(max(5, int(interval))))
    with _sync_lock:
        if _sync_started:
            _sync_wake.set()
            return
        _sync_started=True
    def run():
        while True:
            settings = get_sync_settings()
            if settings["enabled"]:
                try:
                    sync_once()
                except Exception as exc:
                    _meta_set("sync_last_error", str(exc)[:1000])
            _sync_wake.wait(timeout=max(5, int(settings["interval"])))
            _sync_wake.clear()
    threading.Thread(target=run,name="sqlite-supabase-sync",daemon=True).start()
