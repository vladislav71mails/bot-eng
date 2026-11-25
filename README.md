# English Study — Telegram + VK Teams

Python English phrase trainer using Supabase, Silero TTS, Telegram (aiogram) and VK Teams polling. Existing lessons, error pool, exam mode, pronunciation and account linking are preserved.

## Local vocabulary web panel

The `feature/english-study-dashboard` branch includes a password-protected web panel for editing vocabulary. It uses the same Supabase database as the bot.

1. Install the existing bot requirements and then run `pip install -r requirements-web.txt`.
2. Copy `templates/index.html` into the project's `templates/` folder.
3. Run `migration.sql` in Supabase SQL Editor once. It adds `example_translation` and seeds `make sense` and `screw up` if absent.
4. Add these variables to `.env`, choosing a long unique password and secret:

```env
WEB_ADMIN_PASSWORD=long_unique_password
WEB_SESSION_SECRET=long_random_secret
WEB_HOST=127.0.0.1
WEB_PORT=5050
WEB_HTTPS_ONLY=false
```

5. Start the panel: `python web_admin.py`. Open `http://127.0.0.1:5050`.

The panel supports phrase search, add/edit/delete, pronunciation, translation, example and translated example. Keep it on localhost; do not expose it to the Internet without HTTPS, reverse proxy hardening and stronger login protections. Supabase credentials are server-side.


## Bot run

Set the existing Telegram/VK/Supabase environment variables from `.env.example`, install `requirements.txt`, then run `python main.py`.


## Security reminder

Do not commit `.env`. If secrets were ever committed to Git history, rotate Telegram, VK and Supabase credentials; deleting the file from a later commit is not sufficient.


## Phrase format

Current bot input: `phrase | pronunciation | translation | English example`. The web panel adds optional Russian example translation and category.


This branch is an incremental upgrade, not a full rewrite or deployment. Test it with a backup Supabase project before switching production users.
