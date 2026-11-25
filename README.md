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
```

3. Run `migration-dashboard-v2.sql` once in the Supabase SQL Editor. It adds the translated-example and category fields if they are missing and creates lookup indexes. It does not delete existing data.
4. For smart review and reminders, back up the database and then run `migration-smart-review-reminders.sql`. It adds `last_review_at` to progress and reminder preferences to users; existing progress and users are preserved.
5. Start with `python web_admin.py` and open `http://127.0.0.1:5050`.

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

Keep the panel bound to `127.0.0.1`; do not expose it publicly without HTTPS and additional security controls. Supabase credentials remain server-side.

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
