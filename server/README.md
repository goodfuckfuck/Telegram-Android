# Telefost API

Accounts, login codes, and private chats. Each token sees only its own dialogs.

If `DATABASE_URL` is a working Postgres URL, that database is used and the schema is created on startup. If the URL is missing or dead, the API uses SQLite at `SQLITE_PATH` (default `/tmp/telefost.db`) instead of returning 500.

## Run

```
pip install -r requirements.txt
SQLITE_PATH=/tmp/telefost.db uvicorn app:app --host 0.0.0.0 --port 8080
```

## Render

Point the existing `telefost-api` service at this repo, root directory `server`, start command:

```
uvicorn app:app --host 0.0.0.0 --port $PORT
```

Clear the broken `DATABASE_URL`, or set it to a live Postgres URL. Optional: `TELEFOST_BOT_KEY` for `POST /v1/bot/numbers`.
