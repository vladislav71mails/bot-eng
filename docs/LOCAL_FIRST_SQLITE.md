# SQLite-first deployment

The Telegram bot, VK bot and web administration panel now use the same local SQLite repository (`data/learning.db`). Supabase is retained as a cloud replica. Local learner and catalogue writes do not wait for Supabase; a durable `sync_outbox` retries cloud writes in the background.

## Safe first migration from Supabase

1. Stop the bot and web panel.
2. Keep the existing Supabase database unchanged and take a backup.
3. Pull this branch and install requirements:
```powershell
python -m pip install -r requirements.txt
python -m pip install -r requirements-web.txt
```
4. Ensure `.env` contains `SUPABASE_URL` and `SUPABASE_SERVICE_ROLE_KEY`.
5. Run the one-time read-only cloud import:
```powershell
python migrate_supabase_to_sqlite.py
```
6. Check the printed row counts. The script imports stable IDs and does not delete or update Supabase rows.
7. Start the bot and admin panel. Both must use the same `LEARNING_DB_PATH` and therefore the same SQLite file.

If the local database already contains data, the importer refuses to proceed. Use `--merge` only after taking a local backup and confirming that cloud IDs are compatible with local rows.

## Runtime behavior

- SQLite is the source used by learner and admin operations.
- Supabase credentials are not required to open lessons or save local progress.
- With cloud credentials configured, `sync_outbox` retries failed writes with exponential backoff and survives restarts.
- Do not delete the local database to troubleshoot sync. Back it up first.
- Keep the existing Supabase project and tables; this rollout does not reset cloud progress.

Default database path: `data/learning.db`. Override it with `LEARNING_DB_PATH` in `.env`.

## Rollout limitation

The initial import is a deliberate operator step and must finish before launching this branch against a populated Supabase project. This prevents local IDs from colliding with existing cloud IDs. The current sync worker pushes local changes to Supabase; it does not yet pull changes made by a separate application host. Telegram, VK and the admin panel are expected to share one SQLite file on the same host.