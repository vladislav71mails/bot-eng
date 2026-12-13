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

DB_PATH = Path(os.getenv("LEARNING_DB_PATH", "data/learning.db"))
DB_PATH.parent.mkdir(parents=True, exist_ok=True)

JSON_COLUMNS = {"content", "tags", "queue", "state", "metadata", "details", "preferences"}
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
}

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()

def _pk(table: str) -> str:
    return "user_id" if table == "user_settings" else "id"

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

def init_db():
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
        con.execute("CREATE UNIQUE INDEX IF NOT EXISTS learning_items_type_title_ci_idx ON learning_items(item_type, lower(trim(title)))")
        con.execute("CREATE INDEX IF NOT EXISTS answer_events_user_date_idx ON answer_events(user_id, created_at)")
        con.execute("CREATE INDEX IF NOT EXISTS sessions_user_status_idx ON learning_sessions(user_id, status, started_at)")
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

def _enqueue(con, table, operation, row_id, payload):
    if row_id is None: return
    now=_now()
    con.execute("""INSERT OR IGNORE INTO sync_outbox
        (table_name,operation,row_id,payload,created_at,next_attempt_at)
        VALUES(?,?,?,?,?,?)""",
        (table,operation,str(row_id),json.dumps(payload,ensure_ascii=False,default=str),now,now))

class LocalClient:
    def table(self,name): return Query(name)

init_db()
supabase = LocalClient()

def sync_status():
    with _session() as con:
        row=con.execute("SELECT COUNT(*) AS pending, MIN(created_at) AS oldest FROM sync_outbox").fetchone()
        return dict(row)

def sync_once(batch_size=50):
    """Push queued local mutations to Supabase; safe to call repeatedly."""
    url=os.getenv("SUPABASE_URL")
    key=os.getenv("SUPABASE_SERVICE_ROLE_KEY") or os.getenv("SUPABASE_KEY")
    if not url or not key: return {"sent":0,"pending":sync_status()["pending"],"configured":False}
    from supabase import create_client
    remote=create_client(url,key)
    with _session() as con:
        jobs=con.execute("SELECT * FROM sync_outbox WHERE next_attempt_at<=? ORDER BY id LIMIT ?",(_now(),batch_size)).fetchall()
    sent=0
    for job in jobs:
        try:
            payload=json.loads(job["payload"])
            q=remote.table(job["table_name"])
            if job["operation"]=="delete":
                q.delete().eq("user_id" if job["table_name"]=="user_settings" else "id", int(job["row_id"]) if job["table_name"] not in ("users","user_settings") else job["row_id"]).execute()
            else:
                q.upsert(payload,on_conflict="id" if job["table_name"]!="user_settings" else "user_id").execute()
            with _session() as con: con.execute("DELETE FROM sync_outbox WHERE id=?",(job["id"],))
            sent+=1
        except Exception as exc:
            attempts=int(job["attempts"])+1
            delay=min(3600, 5*(2**min(attempts,10)))
            with _session() as con:
                con.execute("UPDATE sync_outbox SET attempts=?,last_error=?,next_attempt_at=? WHERE id=?",
                    (attempts,str(exc)[:1000],datetime.fromtimestamp(time.time()+delay,timezone.utc).isoformat(),job["id"]))
    return {"sent":sent,"pending":sync_status()["pending"],"configured":True}

_sync_started=False
_sync_lock=threading.Lock()
def start_sync_worker(interval=30):
    global _sync_started
    with _sync_lock:
        if _sync_started: return
        _sync_started=True
    def run():
        while True:
            try: sync_once()
            except Exception: pass
            time.sleep(max(5,int(interval)))
    threading.Thread(target=run,name="sqlite-supabase-sync",daemon=True).start()
