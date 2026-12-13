"""One-time, idempotent import of the current Supabase learning data into SQLite.

Run before starting the bots after deploying the SQLite-first branch:
    python migrate_supabase_to_sqlite.py
The script never deletes or modifies cloud rows. It refuses to overwrite a
non-empty local database unless --merge is supplied.
"""
import argparse
import os
from dotenv import load_dotenv
from supabase import create_client
from local_store import supabase as local, sync_status, _connect, TABLES

load_dotenv()

TABLE_ORDER = [
    "users", "learning_categories", "learning_courses", "learning_items",
    "user_settings", "user_item_progress", "learning_sessions",
    "answer_events", "user_skill_levels", "exam_attempts",
]
CONFLICT_KEYS = {
    "user_settings": "user_id",
    "user_item_progress": "user_id,item_id",
    "user_skill_levels": "user_id,skill",
}

def count_local():
    with _connect() as con:
        return {name: con.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0] for name in TABLE_ORDER}

def fetch_all(remote, table, page_size=500):
    rows=[]
    start=0
    while True:
        order_column = "user_id" if table == "user_settings" else "id"
        batch=(remote.table(table).select("*").order(order_column).range(start,start+page_size-1).execute().data or [])
        rows.extend(batch)
        if len(batch)<page_size: break
        start += page_size
    return rows

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--merge",action="store_true",help="merge into a non-empty local DB using stable cloud IDs")
    args=parser.parse_args()
    url=os.getenv("SUPABASE_URL")
    key=os.getenv("SUPABASE_SERVICE_ROLE_KEY") or os.getenv("SUPABASE_KEY")
    if not url or not key:
        raise SystemExit("Set SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY in .env")
    counts=count_local()
    if any(counts.values()) and not args.merge:
        raise SystemExit("Local DB is not empty. Back it up, inspect it, then rerun with --merge if intended.")
    remote=create_client(url,key)
    imported={}
    for table in TABLE_ORDER:
        rows=fetch_all(remote,table)
        imported[table]=len(rows)
        conflict=CONFLICT_KEYS.get(table,"id")
        for offset in range(0,len(rows),100):
            local.table(table).upsert(rows[offset:offset+100],on_conflict=conflict).execute()
        print(f"{table}: {len(rows)} rows imported")
    # This is a one-time bootstrap: imported rows already exist in Supabase,
    # so they must not be queued for a redundant upload.
    if not any(counts.values()):
        with _connect() as con:
            con.execute("DELETE FROM sync_outbox")
    print("Import complete. Cloud data was read only; no Supabase rows were changed.")
    print("Local counts:",count_local())

if __name__=="__main__":
    main()
