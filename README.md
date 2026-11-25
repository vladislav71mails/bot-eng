# English Study — Telegram + VK Teams

Python English phrase trainer using Supabase, Silero TTS, Telegram (aiogram) and VK Teams polling. Existing lessons, error pool, exam mode, pronunciation and account linking are preserved.

## Local vocabulary web panel

The `feature/english-study-dashboard` branch includes a password-protected local web panel that edits the same Supabase vocabulary table as the bot.

1. Install dependencies: `pip install -r requirements-web.txt`.
2. Add the panel variables to the real `.env` file (not only `.env.additions.example`):

```env
WEB_ADMIN_PASSWORD=your_unique_long_password
WEB_SESSION_SECRET=your_unique_random_secret
WEB_HOST=127.0.0.1
WEB_PORT=5050
WEB_HTTPS_ONLY=false
SUPABASE_SERVICE_ROLE_KEY=your_service_role_key
```

3. Run `migration-dashboard-v2.sql` once in the Supabase SQL Editor. It adds the translated-example and category fields if they are missing and creates lookup indexes. It does not delete existing data.
4. For smart review and reminders, back up the database and then run `migration-smart-review-reminders.sql`. It adds `last_review_at` to progress and reminder preferences to users; existing progress and users are preserved.
5. Start with `python web_admin.py` and open `http://127.0.0.1:5050`.

### Redesigned admin workspace

The local admin UI is organized into a workspace with dedicated sections: overview, courses, words, phrases, dialogues, listening, grammar, import/export, AI settings and legacy dictionary reference. The unified catalogue pages share a single editor and support filtering by search, CEFR level, publication status and course. Course records can be created, edited and published/unpublished; catalogue categories are managed separately.

The unified catalogue supports JSON package import using the `english-learning-catalogue-v1` envelope (`course` metadata plus an `items` array), with a server-side preview before insertion. Duplicate detection uses item type plus normalized title. Imported content is always saved as **draft**, and existing records are never overwritten. The export endpoint downloads courses, categories and all catalogue items (including drafts and archived entries) as one JSON backup. The legacy `words` table has its own separate export.

New admin endpoints:
- `GET /api/dashboard/summary`
- `POST /api/learning-items/import/preview` and `POST /api/learning-items/import`
- `GET /api/learning-items/export`
- `PUT /api/courses/<id>`
- `GET /api/learning-items` supports `type`, `status`, `level`, `category`, `course_id` and `q` filters.

### Panel features

- Add, edit and delete vocabulary entries.
- Store the Russian translation of the English example in `example_translation`.
- Assign categories (for example `phrasal verbs`, `work`, `travel`, `everyday`); categories are created simply by typing a new name.
- Search phrase, pronunciation, translation, examples and category on the server; browse results in pages of 50 and filter by category.
- Admin login is rate-limited (5 failed attempts per 15 minutes per client IP); authenticated sessions expire after 8 hours and requests are limited to 2 MB.
- Export the complete dictionary as a UTF-8 JSON backup.
- Select multiple phrases and assign a category in one operation.
- Rename a category across the whole dictionary without editing each phrase.
- Dashboard vocabulary is also used by the bot's personal progress system; review progress remains per user.
- Import up to 2,000 records from a JSON file or pasted JSON (2 MB maximum). The server validates fields, checks duplicates and returns a preview before insertion.
- Duplicate phrase comparison ignores case, Unicode compatibility differences and repeated/leading/trailing whitespace. Duplicates already in the database and duplicates inside the same import are skipped.

### JSON format

```json
[
  {
    "phrase": "figure out",
    "transcription": "фигэр аут",
    "translation": "разобраться, понять, выяснить",
    "example": "I need to figure out how this works.",
    "example_translation": "Мне нужно разобраться, как это работает.",
    "category": "phrasal verbs"
  }
]
```

Required fields: `phrase`, `transcription`, `translation`, `example`. Optional fields: `example_translation`, `category`. You can also wrap the array in an object with a `words` property.

The admin panel prefers `SUPABASE_SERVICE_ROLE_KEY` for server-side catalogue writes because the public anon key is restricted by RLS. Keep this key only in the local `.env`; never put it in HTML, JavaScript, a public repository, or a client app. The bot can continue using `SUPABASE_KEY`. Keep the panel bound to `127.0.0.1`; do not expose it publicly without HTTPS and additional security controls.

## Unified learning content catalogue

The admin panel now has a separate **Единый каталог учебных материалов** for content prepared by the administrator. Supported item types: `word`, `phrase`, `dialogue`, `listening`, and `grammar`. Each item has a CEFR level (A1–C2), category, topic, publication status, optional audio URL, tags, and a JSON field for type-specific structured data.

Before using the new catalogue, make a Supabase backup and ensure `migration-dashboard-v2.sql` has been applied (it provides the `words.category` and `words.example_translation` columns used by the import). Then run `migration-learning-catalogue.sql` once in the Supabase SQL Editor. This additive migration creates `learning_items`, adds indexes and an update timestamp trigger, and copies existing vocabulary rows into the catalogue as published word items. It does not delete or rewrite `words`, `user_progress`, users, or account links. Existing words are initially labelled A1 as a temporary import default; review and adjust their levels in the panel before relying on them for level-based lessons.

The web panel supports creating, editing, searching, filtering by type, publishing, saving drafts, and archiving learning items. Archiving is a soft status change; it does not physically delete the row. Only published materials are available to learner-facing lessons and exams. The Telegram and VK learner menus now launch the unified catalogue engine. New answers, spaced repetition, adaptive skill estimates and persistent sessions are written to the new learning tables; the legacy word tables remain intact as a backup and for account continuity.


## Current bot experience

The primary Telegram and VK menus now use the unified learning catalogue: mixed lessons, words, phrases, listening, dialogues, grammar, thematic courses, exams, statistics, conversation practice, reminders and settings. New lesson sessions are stored in `learning_sessions`; answers update `answer_events` and `user_item_progress`; per-skill CEFR estimates are recalculated as enough answers accumulate. Paused sessions, including pending typed-answer exercises, can be resumed after a bot restart.

The exam choices are based on actual learner history: today, the last 7 days, the last 14 days, or every published catalogue item. Scoped exams include items with answer events in the selected time window, not merely items that were recently created. Completed exam scores are saved in `exam_attempts`.

For multiple-choice exercises, put authored options and the correct answer in the material's JSON field, for example:

```json
{
  "question": "What did the speaker say?",
  "options": ["Option A", "Option B", "Option C"],
  "correct_answer": "Option B"
}
```

For a free-text task, provide `question` and `correct_answer` without `options`. The bot asks the learner to type the answer. Text comparison is exact apart from letter case and surrounding whitespace; for open-ended conversation practice use the separately configured AI tutor.

Before starting the new bot flow, back up Supabase and apply the migrations in this order:
1. `migration-dashboard-v2.sql`
2. `migration-learning-catalogue.sql`
3. `migration-learning-courses.sql`
4. `migration-learning-progress.sql`

If the legacy reminder columns have not already been created, also apply `migration-smart-review-reminders.sql` once. Do not apply the same migration repeatedly unless it is explicitly written to be repeatable. The learning migrations preserve the old dictionary, users, account links and legacy progress; they do not reset or delete them.

## Learning progress and adaptive skill model

Apply the learning migrations in this order after making a Supabase backup: `migration-dashboard-v2.sql` → `migration-learning-catalogue.sql` → `migration-learning-courses.sql` → `migration-learning-progress.sql`. The second migration creates:
- `user_item_progress`: per-item spaced repetition, mastery score, streaks and mistakes;
- `answer_events`: append-only answer history for analytics and skill estimation;
- `learning_sessions`: persistent session state, queue, pause/resume and counters;
- `user_skill_levels`: independent CEFR estimates for vocabulary, phrases, grammar, listening and speaking.

The legacy `user_progress` table is not dropped or modified by this migration. The primary Telegram and VK learning flow now writes to these new tables. The legacy `user_progress` table remains untouched.

## Optional local AI conversation tutor (LM Studio Bionic)

The bot can use LM Studio Bionic as an optional English conversation tutor. The bot and Bionic should run on the same PC. Bionic exposes an OpenAI-compatible local API; in Bionic, enable the Local Server / Local API server and note its address and port. The default configured address is `http://127.0.0.1:1234/v1`, but use the exact address shown by your Bionic installation.

1. Start Bionic and load a local language model.
2. Enable its Local Server / Local API server.
3. Open the local admin panel and use the **AI-собеседник · Bionic** section.
4. Enter the exact model identifier shown by Bionic, keep the URL local (localhost / 127.0.0.1), and enable the module.
5. If Bionic's local server requires an API token, put it in the real `.env` file as `BIONIC_API_KEY=...` and restart the bot. Never commit the token.
6. In Telegram, start a practice session with `/talk`; finish with `/stop_talk`.

AI conversation is opt-in and disabled by default. The current tutor session is held in bot memory and is not written to the official learning catalogue or database. If Bionic is stopped, normal lessons continue to work. The local AI settings are stored in the ignored `ai_settings.json` file on the PC. The settings API only accepts loopback URLs; do not expose the admin panel publicly.


## Smart review and daily reminders

The exam mode now uses a fixed set of up to 20 questions; wrong answers count toward the two-error limit but do not silently add extra questions. The bot prioritizes words whose `next_review` time has arrived, then new words. When the learner has caught up on new material, it brings back previously studied words, starting with the least recently reviewed. The dedicated **🔁 Повторить старые слова** mode (or Telegram `/review`) practices words with existing progress only.

Correct answers gradually extend the interval (12 hours, 1 day, 3 days, 7 days, 14 days, then 30 days). Multiple-choice distractors are unique, and answer callbacks are checked against the active question and its actual options so stale buttons cannot record an answer for a different word. Account linking also preserves review timestamps and reminder preferences when progress is merged. A wrong answer resets the correct streak, adds the word to the mistakes pool and schedules another attempt after 10 minutes. This is a lightweight SM-2-inspired schedule rather than a claim of a scientifically calibrated model.

Daily reminders are opt-in:
- Telegram: `/reminder 19:00 Europe/Berlin`
- Check current setting: `/reminder`
- Disable: `/reminder off`
- VK Teams: `напоминание 19:00 Europe/Berlin` or `напоминание выкл`

The timezone uses an IANA name such as `Europe/Berlin` or `Europe/Moscow`. The reminder scheduler runs inside the bot process; therefore reminders are sent only while `main.py` is running. If Telegram and VK are linked, Telegram is preferred to avoid duplicate notifications. The new reminder settings default to disabled.

## Bot run

Set the existing Telegram/VK/Supabase environment variables from `.env.example`, install `requirements.txt`, then run `python main.py`.

## Security reminder

Do not commit `.env`. If secrets were ever committed to Git history or shared in chat, rotate them. Never paste real credentials into issues or messages.

The GitHub Actions workflow checks Python syntax and the dashboard's inline JavaScript syntax on pushes to this feature branch. This is an incremental upgrade, not a deployment. Test against a backup Supabase project before using it with production vocabulary. The in-memory login rate limiter is intended for this single-process local panel, not as a replacement for a reverse proxy or production-grade rate limiter.
