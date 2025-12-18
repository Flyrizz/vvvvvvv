# Telegram bot for Railway (Railpack-ready)

## Deploy
1. Create a new Railway project from this repo/zip.
2. Set Variables:
   - `BOT_TOKEN` — Telegram bot token (required)
   - `WEBHOOK_SECRET` — any long random string (recommended)
   - `WEBHOOK_PATH` — default `/webhook` (optional)
   - `DB_PATH` — recommended `/data/bot.db` if you use a Railway Volume (optional)

Railway provides:
- `PORT`
- `RAILWAY_PUBLIC_DOMAIN`

If `RAILWAY_PUBLIC_DOMAIN` (or `WEBHOOK_DOMAIN`) exists, the bot runs in **webhook** mode.
Otherwise it runs in **polling** mode.

## Healthcheck / quick test
To quickly confirm deployment works without Telegram:
- set `MODE=hello`
- redeploy
Then open `/` or `/health`.

To return to the bot:
- remove `MODE` (or set it empty)
- redeploy

## Notes about DB persistence
SQLite file is stored at `DB_PATH` (defaults to `./bot.db`).
For persistence on Railway, attach a Volume and set `DB_PATH=/data/bot.db`.


---

## Если Railway пишет: "Error creating build plan with Railpack"

1) Убедись, что в репозитории лежат **файлы проекта**, а не один архив `.zip`.
   В корне должны быть `requirements.txt`, `start.py`, `railpack.json`.

2) В Railway → Service → Settings → **Root Directory** должно быть `/` (или путь к папке, где лежит `requirements.txt`).  

3) В Railway → Variables:
   - `BOT_TOKEN=...`
   - (для проверки деплоя) `MODE=hello`
