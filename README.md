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
4. Start with `python web_admin.py` and open `http://127.0.0.1:5050`.

### Panel features

- Add, edit and delete vocabulary entries.
- Store the Russian translation of the English example in `example_translation`.
- Assign categories (for example `phrasal verbs`, `work`, `travel`, `everyday`); categories are created simply by typing a new name.
- Search phrase, pronunciation, translation, examples and category; filter by category.
- Export the complete dictionary as a UTF-8 JSON backup.
- Select multiple phrases and assign a category in one operation.
- Rename a category across the whole dictionary without editing each phrase.
- Import up to 2,000 records from a JSON file or pasted JSON. The panel previews valid rows and duplicates; the server checks again before inserting.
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

## Bot run

Set the existing Telegram/VK/Supabase environment variables from `.env.example`, install `requirements.txt`, then run `python main.py`.

## Security reminder

Do not commit `.env`. If secrets were ever committed to Git history or shared in chat, rotate them. Never paste real credentials into issues or messages.

This is an incremental upgrade, not a deployment. Test against a backup Supabase project before using it with production vocabulary.
