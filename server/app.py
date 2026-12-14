"""Telefost API: accounts, codes, and private chats.

Postgres is used when DATABASE_URL connects. A bad or missing URL falls
back to SQLite so auth and chats keep working instead of returning 500.
"""

from __future__ import annotations

import hmac
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

log = logging.getLogger("telefost")
logging.basicConfig(level=logging.INFO)

VERSION = "0.5.0"
CODE_TTL = 600
NUMBER_TTL = 86400
USER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{4,31}$")


def now() -> int:
    return int(time.time())


def norm_phone(raw: str) -> str:
    digits = "".join(ch for ch in (raw or "") if ch.isdigit())
    if len(digits) < 8 or len(digits) > 15:
        raise HTTPException(status_code=422, detail="Нужен номер телефона")
    return "+" + digits


def public_user(row: dict) -> dict:
    return {
        "id": row["id"],
        "phone": row["phone"],
        "username": row["username"] or "",
        "display_name": row["display_name"] or "",
    }


class CodeRequest(BaseModel):
    phone: str


class CodeVerify(BaseModel):
    phone: str
    code: str = Field(min_length=6, max_length=6, pattern=r"^\d{6}$")
    username: str = ""
    display_name: str = ""


class ProfileUpdate(BaseModel):
    username: str = ""
    display_name: str = ""


class ProfileCreate(BaseModel):
    username: str = Field(min_length=5, max_length=32, pattern=r"^[A-Za-z][A-Za-z0-9_]{4,31}$")
    display_name: str = ""
    phone: str | None = None


class NumberSync(BaseModel):
    number: str
    owner: int = Field(gt=0)


class SendMessage(BaseModel):
    text: str = Field(min_length=1, max_length=4000)


class Database:
    def __init__(self) -> None:
        self.kind = "sqlite"
        self.dsn = ""
        self.path = os.environ.get("SQLITE_PATH") or os.path.join(
            os.environ.get("DATA_DIR", "/tmp"), "telefost.db"
        )
        self._lock = threading.Lock()
        self._probe_postgres()
        self._migrate()

    def _probe_postgres(self) -> None:
        url = (os.environ.get("DATABASE_URL") or "").strip()
        if url.startswith("postgres://"):
            url = "postgresql://" + url[len("postgres://") :]
        if not url.startswith("postgresql://"):
            log.info("no postgres url, using sqlite at %s", self.path)
            return
        try:
            import psycopg

            with psycopg.connect(url, connect_timeout=5) as conn:
                conn.execute("SELECT 1")
            self.kind = "postgres"
            self.dsn = url
            log.info("postgres connected")
        except Exception as exc:
            log.warning("DATABASE_URL unusable (%s); falling back to sqlite", exc)

    def _adapt(self, sql: str) -> str:
        if self.kind == "postgres":
            out = []
            n = 1
            for ch in sql:
                if ch == "?":
                    out.append(f"%s")
                    # psycopg uses %s, not numbered, so just replace
                    n += 1
                else:
                    out.append(ch)
            return "".join(out).replace("%s", "%s")
        return sql

    @contextmanager
    def connect(self):
        if self.kind == "postgres":
            import psycopg
            from psycopg.rows import dict_row

            conn = psycopg.connect(self.dsn, row_factory=dict_row)
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
            return
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _migrate(self) -> None:
        if self.kind == "postgres":
            stmts = [
                """CREATE TABLE IF NOT EXISTS users (
                    id BIGSERIAL PRIMARY KEY,
                    phone TEXT UNIQUE NOT NULL,
                    username TEXT UNIQUE,
                    display_name TEXT NOT NULL DEFAULT '',
                    created_at BIGINT NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS auth_codes (
                    phone TEXT PRIMARY KEY,
                    code TEXT NOT NULL,
                    expires_at BIGINT NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS sessions (
                    token TEXT PRIMARY KEY,
                    user_id BIGINT NOT NULL REFERENCES users(id),
                    created_at BIGINT NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS messages (
                    id BIGSERIAL PRIMARY KEY,
                    sender_id BIGINT NOT NULL REFERENCES users(id),
                    recipient_id BIGINT NOT NULL REFERENCES users(id),
                    body TEXT NOT NULL,
                    created_at BIGINT NOT NULL
                )""",
                """CREATE INDEX IF NOT EXISTS messages_pair
                    ON messages (sender_id, recipient_id, id)""",
                """CREATE TABLE IF NOT EXISTS bot_numbers (
                    number TEXT PRIMARY KEY,
                    owner BIGINT NOT NULL,
                    updated_at BIGINT NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )""",
            ]
        else:
            stmts = [
                """CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    phone TEXT UNIQUE NOT NULL,
                    username TEXT UNIQUE,
                    display_name TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS auth_codes (
                    phone TEXT PRIMARY KEY,
                    code TEXT NOT NULL,
                    expires_at INTEGER NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS sessions (
                    token TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(id),
                    created_at INTEGER NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sender_id INTEGER NOT NULL REFERENCES users(id),
                    recipient_id INTEGER NOT NULL REFERENCES users(id),
                    body TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                )""",
                """CREATE INDEX IF NOT EXISTS messages_pair
                    ON messages (sender_id, recipient_id, id)""",
                """CREATE TABLE IF NOT EXISTS bot_numbers (
                    number TEXT PRIMARY KEY,
                    owner INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )""",
            ]
        with self.connect() as conn:
            for stmt in stmts:
                conn.execute(stmt)

    def execute(self, sql: str, args: tuple = ()) -> None:
        sql = sql.replace("?", "%s") if self.kind == "postgres" else sql
        with self._lock:
            with self.connect() as conn:
                conn.execute(sql, args)

    def one(self, sql: str, args: tuple = ()) -> dict | None:
        sql = sql.replace("?", "%s") if self.kind == "postgres" else sql
        with self._lock:
            with self.connect() as conn:
                cur = conn.execute(sql, args)
                row = cur.fetchone()
                if row is None:
                    return None
                return dict(row)

    def all(self, sql: str, args: tuple = ()) -> list[dict]:
        sql = sql.replace("?", "%s") if self.kind == "postgres" else sql
        with self._lock:
            with self.connect() as conn:
                cur = conn.execute(sql, args)
                return [dict(row) for row in cur.fetchall()]

    def insert_user(self, phone: str, username: str | None, display_name: str) -> dict:
        if self.kind == "postgres":
            row = self.one(
                """INSERT INTO users (phone, username, display_name, created_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT (phone) DO UPDATE SET phone = users.phone
                   RETURNING id, phone, username, display_name, created_at""",
                (phone, username, display_name, now()),
            )
            return row  # type: ignore[return-value]
        self.execute(
            """INSERT INTO users (phone, username, display_name, created_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(phone) DO NOTHING""",
            (phone, username, display_name, now()),
        )
        return self.user_by_phone(phone)  # type: ignore[return-value]

    def user_by_phone(self, phone: str) -> dict | None:
        return self.one(
            "SELECT id, phone, username, display_name, created_at FROM users WHERE phone = ?",
            (phone,),
        )

    def user_by_id(self, user_id: int) -> dict | None:
        return self.one(
            "SELECT id, phone, username, display_name, created_at FROM users WHERE id = ?",
            (user_id,),
        )

    def user_by_username(self, username: str) -> dict | None:
        return self.one(
            "SELECT id, phone, username, display_name, created_at FROM users WHERE lower(username) = lower(?)",
            (username,),
        )


db = Database()
app = FastAPI(title="Telefost API", version=VERSION)


def bearer(authorization: str | None) -> dict:
    if not authorization:
        raise HTTPException(status_code=401, detail="Сначала войди в аккаунт Telefost.")
    token = authorization.strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not token:
        raise HTTPException(status_code=401, detail="Сначала войди в аккаунт Telefost.")
    row = db.one(
        """SELECT u.id, u.phone, u.username, u.display_name
           FROM sessions s JOIN users u ON u.id = s.user_id
           WHERE s.token = ?""",
        (token,),
    )
    if not row:
        raise HTTPException(status_code=401, detail="Сначала войди в аккаунт Telefost.")
    return row


def resolve_peer(me: dict, peer: str) -> dict:
    raw = (peer or "").strip()
    if raw.startswith("@"):
        found = db.user_by_username(raw[1:])
    elif raw.isdigit() and not raw.startswith("+") and len(raw) < 8:
        found = db.user_by_id(int(raw))
    else:
        found = db.user_by_phone(norm_phone(raw))
    if not found:
        raise HTTPException(status_code=404, detail="Такого пользователя нет")
    if found["id"] == me["id"]:
        raise HTTPException(status_code=422, detail="Нельзя написать самому себе через этот чат")
    return found


def check_username(username: str, user_id: int | None) -> str | None:
    username = (username or "").strip()
    if not username:
        return None
    if not USER_RE.match(username):
        raise HTTPException(status_code=422, detail="Имя пользователя: латиница, от 5 символов")
    taken = db.user_by_username(username)
    if taken and taken["id"] != user_id:
        raise HTTPException(status_code=409, detail="Это имя уже занято")
    return username


@app.get("/")
def root() -> dict:
    return {"service": "Telefost API", "status": "ok", "version": VERSION}


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "service": "telefost-api"}


@app.get("/v1/status")
def status() -> dict:
    return {"service": "Telefost API", "version": VERSION, "db": db.kind}


@app.get("/v1/db/health")
def database_health() -> dict:
    db.one("SELECT 1 AS ok")
    return {"ok": True, "engine": db.kind}


@app.post("/v1/bot/numbers")
def sync_number(body: NumberSync, x_telefost_bot_key: str | None = Header(default=None)) -> dict:
    expected = os.environ.get("TELEFOST_BOT_KEY", "")
    if expected and x_telefost_bot_key != expected:
        raise HTTPException(status_code=401, detail="Неверный ключ бота")
    phone = norm_phone(body.number)
    db.execute(
        """INSERT INTO bot_numbers (number, owner, updated_at) VALUES (?, ?, ?)
           ON CONFLICT(number) DO UPDATE SET owner = excluded.owner, updated_at = excluded.updated_at"""
        if db.kind == "sqlite"
        else """INSERT INTO bot_numbers (number, owner, updated_at) VALUES (?, ?, ?)
           ON CONFLICT (number) DO UPDATE SET owner = EXCLUDED.owner, updated_at = EXCLUDED.updated_at""",
        (phone, body.owner, now()),
    )
    return {"ok": True, "number": phone, "owner": body.owner}


@app.post("/v1/auth/request-code")
def request_code(body: CodeRequest) -> dict:
    phone = norm_phone(body.phone)
    code = f"{secrets.randbelow(1_000_000):06d}"
    expires = now() + CODE_TTL
    if db.kind == "sqlite":
        db.execute(
            """INSERT INTO auth_codes (phone, code, expires_at) VALUES (?, ?, ?)
               ON CONFLICT(phone) DO UPDATE SET code = excluded.code, expires_at = excluded.expires_at""",
            (phone, code, expires),
        )
    else:
        db.execute(
            """INSERT INTO auth_codes (phone, code, expires_at) VALUES (?, ?, ?)
               ON CONFLICT (phone) DO UPDATE SET code = EXCLUDED.code, expires_at = EXCLUDED.expires_at""",
            (phone, code, expires),
        )
    return {"ok": True, "phone": phone, "code": code, "ttl": CODE_TTL}


@app.post("/v1/auth/verify")
def verify_code(body: CodeVerify) -> dict:
    phone = norm_phone(body.phone)
    row = db.one("SELECT phone, code, expires_at FROM auth_codes WHERE phone = ?", (phone,))
    if not row or row["code"] != body.code or int(row["expires_at"]) < now():
        raise HTTPException(status_code=401, detail="Неверный или просроченный код")
    username = check_username(body.username, None)
    existing = db.user_by_phone(phone)
    if username and existing:
        username = check_username(body.username, existing["id"])
    display = (body.display_name or "").strip()[:80]
    if existing:
        if username:
            db.execute("UPDATE users SET username = ? WHERE id = ?", (username, existing["id"]))
        if display:
            db.execute("UPDATE users SET display_name = ? WHERE id = ?", (display, existing["id"]))
        user = db.user_by_id(existing["id"])
    else:
        user = db.insert_user(phone, username, display)
    assert user is not None
    token = secrets.token_urlsafe(32)
    db.execute(
        "INSERT INTO sessions (token, user_id, created_at) VALUES (?, ?, ?)",
        (token, user["id"], now()),
    )
    db.execute("DELETE FROM auth_codes WHERE phone = ?", (phone,))
    return {"ok": True, "token": token, "token_type": "bearer", "user": public_user(user)}


@app.get("/v1/me")
def me(authorization: str | None = Header(default=None)) -> dict:
    return public_user(bearer(authorization))


@app.patch("/v1/me")
def update_me(body: ProfileUpdate, authorization: str | None = Header(default=None)) -> dict:
    user = bearer(authorization)
    username = check_username(body.username, user["id"])
    display = (body.display_name or "").strip()[:80]
    if username is not None:
        db.execute("UPDATE users SET username = ? WHERE id = ?", (username, user["id"]))
    if body.display_name:
        db.execute("UPDATE users SET display_name = ? WHERE id = ?", (display, user["id"]))
    updated = db.user_by_id(user["id"])
    return public_user(updated)  # type: ignore[arg-type]


@app.get("/v1/users/search")
def search_users(q: str, authorization: str | None = Header(default=None)) -> dict:
    me_row = bearer(authorization)
    query = q.strip().lstrip("@")
    if len(query) < 2:
        return {"users": []}
    like = f"%{query}%"
    rows = db.all(
        """SELECT id, phone, username, display_name FROM users
           WHERE id != ? AND (phone LIKE ? OR username LIKE ? OR display_name LIKE ?)
           ORDER BY id LIMIT 20""",
        (me_row["id"], like, like, like),
    )
    return {"users": [public_user(row) for row in rows]}


@app.post("/v1/profiles", status_code=201)
def create_profile(body: ProfileCreate) -> JSONResponse:
    username = check_username(body.username, None)
    phone = norm_phone(body.phone) if body.phone else f"+990{secrets.randbelow(10**10):010d}"
    if db.user_by_phone(phone):
        raise HTTPException(status_code=409, detail="Этот номер уже зарегистрирован")
    user = db.insert_user(phone, username, (body.display_name or "").strip()[:80])
    return JSONResponse(status_code=201, content=public_user(user))


@app.post("/v1/echo")
def echo(payload: dict[str, Any]) -> dict:
    return {"ok": True, "payload": payload}


@app.get("/v1/chats")
def list_chats(authorization: str | None = Header(default=None)) -> dict:
    user = bearer(authorization)
    uid = user["id"]
    rows = db.all(
        """SELECT peer.id AS peer_id, peer.phone, peer.username, peer.display_name,
                  m.body AS last_text, m.created_at AS last_at, m.sender_id
           FROM messages m
           JOIN users peer ON peer.id = CASE WHEN m.sender_id = ? THEN m.recipient_id ELSE m.sender_id END
           WHERE m.id IN (
               SELECT MAX(id) FROM messages
               WHERE sender_id = ? OR recipient_id = ?
               GROUP BY CASE WHEN sender_id = ? THEN recipient_id ELSE sender_id END
           )
           ORDER BY m.id DESC""",
        (uid, uid, uid, uid),
    )
    chats = []
    for row in rows:
        chats.append(
            {
                "peer_id": row["peer_id"],
                "peer": row["phone"],
                "username": row["username"] or "",
                "display_name": row["display_name"] or "",
                "last_text": row["last_text"],
                "last_at": row["last_at"],
                "from_me": row["sender_id"] == uid,
            }
        )
    return {"chats": chats}


@app.get("/v1/chats/{peer}")
def get_chat(peer: str, authorization: str | None = Header(default=None)) -> dict:
    user = bearer(authorization)
    other = resolve_peer(user, peer)
    rows = db.all(
        """SELECT id, sender_id, body, created_at FROM messages
           WHERE (sender_id = ? AND recipient_id = ?) OR (sender_id = ? AND recipient_id = ?)
           ORDER BY id DESC LIMIT 200""",
        (user["id"], other["id"], other["id"], user["id"]),
    )
    rows.reverse()
    return {
        "peer": public_user(other),
        "messages": [
            {
                "id": row["id"],
                "from_me": row["sender_id"] == user["id"],
                "text": row["body"],
                "created_at": row["created_at"],
            }
            for row in rows
        ],
    }


@app.post("/v1/chats/{peer}/messages")
def send_chat_message(peer: str, body: SendMessage, authorization: str | None = Header(default=None)) -> dict:
    user = bearer(authorization)
    other = resolve_peer(user, peer)
    created = now()
    if db.kind == "postgres":
        row = db.one(
            """INSERT INTO messages (sender_id, recipient_id, body, created_at)
               VALUES (?, ?, ?, ?) RETURNING id""",
            (user["id"], other["id"], body.text, created),
        )
        message_id = row["id"]  # type: ignore[index]
    else:
        with db._lock:
            with db.connect() as conn:
                cur = conn.execute(
                    "INSERT INTO messages (sender_id, recipient_id, body, created_at) VALUES (?, ?, ?, ?)",
                    (user["id"], other["id"], body.text, created),
                )
                message_id = cur.lastrowid
    return {"id": message_id, "text": body.text, "created_at": created, "peer": other["phone"]}


def setting_get(key: str) -> str | None:
    row = db.one("SELECT value FROM settings WHERE key = ?", (key,))
    return None if row is None else str(row["value"])


def setting_put(key: str, value: str) -> None:
    sql = (
        """INSERT INTO settings (key, value) VALUES (?, ?)
           ON CONFLICT(key) DO UPDATE SET value = excluded.value"""
        if db.kind == "sqlite"
        else """INSERT INTO settings (key, value) VALUES (?, ?)
           ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"""
    )
    db.execute(sql, (key, value))


def store_code(phone: str, code: str, ttl: int) -> None:
    expires = now() + ttl
    sql = (
        """INSERT INTO auth_codes (phone, code, expires_at) VALUES (?, ?, ?)
           ON CONFLICT(phone) DO UPDATE SET code = excluded.code, expires_at = excluded.expires_at"""
        if db.kind == "sqlite"
        else """INSERT INTO auth_codes (phone, code, expires_at) VALUES (?, ?, ?)
           ON CONFLICT (phone) DO UPDATE SET code = EXCLUDED.code, expires_at = EXCLUDED.expires_at"""
    )
    db.execute(sql, (phone, code, expires))


def admin_password() -> str:
    saved = setting_get("admin_password")
    if saved:
        return saved
    password = os.environ.get("TELEFOST_ADMIN_PASSWORD") or "telefost"
    setting_put("admin_password", password)
    return password


def admin_ok(request: Request) -> bool:
    token = request.cookies.get("telefost_admin") or ""
    saved = setting_get("admin_session") or ""
    return bool(token) and bool(saved) and hmac.compare_digest(token, saved)


def require_admin(request: Request) -> None:
    if not admin_ok(request):
        raise HTTPException(status_code=401, detail="Нужен вход в админку")


_issue_times: list[float] = []


def issue_number() -> dict:
    moment = time.time()
    while _issue_times and _issue_times[0] < moment - 60:
        _issue_times.pop(0)
    if len(_issue_times) >= 30:
        raise HTTPException(status_code=429, detail="Слишком часто. Подожди минуту.")
    for _ in range(30):
        phone = "+888" + f"{secrets.randbelow(100_000_000):08d}"
        if db.user_by_phone(phone) or db.one("SELECT number FROM bot_numbers WHERE number = ?", (phone,)):
            continue
        code = f"{secrets.randbelow(1_000_000):06d}"
        sql = (
            """INSERT INTO bot_numbers (number, owner, updated_at) VALUES (?, 0, ?)
               ON CONFLICT(number) DO NOTHING"""
            if db.kind == "sqlite"
            else """INSERT INTO bot_numbers (number, owner, updated_at) VALUES (?, 0, ?)
               ON CONFLICT (number) DO NOTHING"""
        )
        db.execute(sql, (phone, now()))
        store_code(phone, code, NUMBER_TTL)
        _issue_times.append(moment)
        return {"ok": True, "phone": phone, "code": code, "ttl": NUMBER_TTL, "name": "Telefost"}
    raise HTTPException(status_code=503, detail="Не удалось выдать номер")


def snapshot() -> dict:
    numbers = db.all(
        """SELECT b.number, b.updated_at, c.code, c.expires_at,
                  u.id AS user_id, u.display_name, u.username
           FROM bot_numbers b
           LEFT JOIN auth_codes c ON c.phone = b.number
           LEFT JOIN users u ON u.phone = b.number
           ORDER BY b.updated_at DESC LIMIT 100"""
    )
    users = db.all(
        """SELECT id, phone, username, display_name, created_at
           FROM users ORDER BY id DESC LIMIT 100"""
    )
    counts = db.one("SELECT COUNT(*) AS users FROM users") or {"users": 0}
    messages = db.one("SELECT COUNT(*) AS messages FROM messages") or {"messages": 0}
    return {
        "name": "Telefost",
        "users": counts["users"],
        "messages": messages["messages"],
        "numbers": numbers,
        "accounts": [public_user(row) | {"created_at": row["created_at"]} for row in users],
    }


PAGE = """<!doctype html>
<html lang="ru">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Telefost</title>
<style>
  :root { color-scheme: light; }
  * { box-sizing: border-box; }
  body { margin: 0; font: 16px/1.45 system-ui, sans-serif; background: #eef3f8; color: #14202b; }
  header { background: #168acd; color: white; padding: 18px 20px; }
  header b { font-size: 22px; }
  main { max-width: 880px; margin: 0 auto; padding: 20px; }
  a { color: #168acd; }
  .card { background: white; border-radius: 16px; padding: 18px; margin: 0 0 14px; box-shadow: 0 1px 2px rgba(0,0,0,.06); }
  button, .btn { border: 0; background: #168acd; color: white; border-radius: 12px; padding: 12px 16px; font: inherit; cursor: pointer; }
  input { width: 100%; padding: 12px; border-radius: 12px; border: 1px solid #d5dee7; font: inherit; }
  table { width: 100%; border-collapse: collapse; }
  td, th { text-align: left; padding: 8px 6px; border-bottom: 1px solid #eef2f6; font-size: 14px; }
  .big { font-size: 28px; letter-spacing: .04em; }
  .muted { color: #5d6d7c; }
  .row { display: flex; gap: 10px; flex-wrap: wrap; }
</style>
<header><b>Telefost</b><div>__SUB__</div></header>
<main>__BODY__</main>
</html>"""


def page(sub: str, body: str) -> HTMLResponse:
    return HTMLResponse(PAGE.replace("__SUB__", sub).replace("__BODY__", body))


@app.get("/", response_model=None)
def home(request: Request):
    if "text/html" in request.headers.get("accept", ""):
        return page(
            "свой сервер",
            """<div class="card"><h1>Telefost</h1>
            <p>Номер для входа выдаёт бот. Админка показывает аккаунты и коды.</p>
            <div class="row">
              <a class="btn" href="/bot">Получить номер</a>
              <a class="btn" href="/admin">Админ-панель</a>
            </div></div>""",
        )
    return {"service": "Telefost", "status": "ok", "version": VERSION}


@app.get("/bot", response_class=HTMLResponse)
def bot_page() -> HTMLResponse:
    return page(
        "бот номеров",
        """<div class="card">
        <h1>Получить номер</h1>
        <p class="muted">Нажми кнопку. Номер и код вводишь в приложении Telefost. Код живёт сутки.</p>
        <button onclick="take()">Получить номер</button>
        <p id="out" class="big"></p>
        <p id="code" class="big"></p>
        </div>
        <script>
        async function take() {
          const r = await fetch('/v1/bot/issue', {method:'POST'});
          const d = await r.json();
          if (!r.ok) { document.getElementById('out').textContent = d.detail || 'Ошибка'; return; }
          document.getElementById('out').textContent = d.phone;
          document.getElementById('code').textContent = 'Код: ' + d.code;
        }
        </script>""",
    )


@app.post("/v1/bot/issue")
def bot_issue() -> dict:
    return issue_number()


@app.get("/admin", response_class=HTMLResponse)
def admin_page(request: Request) -> HTMLResponse:
    if not admin_ok(request):
        return page(
            "админ-панель",
            """<div class="card"><h1>Вход</h1>
            <form method="post" action="/admin/login">
            <p><input name="password" type="password" placeholder="Пароль" autofocus></p>
            <button>Войти</button>
            <p class="muted">Пока не задан TELEFOST_ADMIN_PASSWORD, пароль: telefost. Смени его после входа.</p>
            </form></div>""",
        )
    return page(
        "админ-панель",
        """<div class="card">
        <div class="row">
          <button onclick="issue()">Выдать номер</button>
          <form method="post" action="/admin/logout"><button type="submit">Выйти</button></form>
        </div>
        <p id="fresh" class="big"></p>
        <p>Аккаунтов: <b id="users">…</b> · сообщений: <b id="messages">…</b></p>
        </div>
        <div class="card"><h2>Номера</h2><table id="numbers"></table></div>
        <div class="card"><h2>Аккаунты</h2><table id="accounts"></table></div>
        <div class="card"><h2>Сменить пароль</h2>
        <form method="post" action="/admin/password">
          <p><input name="password" placeholder="Новый пароль" minlength="6"></p>
          <button>Сохранить</button>
        </form></div>
        <script>
        function esc(s){return (s??'').toString().replace(/[&<>]/g, c => ({'&':'&','<':'<','>':'>'}[c]));}
        async function load() {
          const r = await fetch('/admin/api/state');
          if (r.status === 401) { location.reload(); return; }
          const d = await r.json();
          document.getElementById('users').textContent = d.users;
          document.getElementById('messages').textContent = d.messages;
          document.getElementById('numbers').innerHTML = '<tr><th>Номер</th><th>Код</th><th>Аккаунт</th></tr>' +
            d.numbers.map(n => '<tr><td>'+esc(n.number)+'</td><td>'+esc(n.code||'использован')+'</td><td>'+esc(n.display_name||'')+'</td></tr>').join('');
          document.getElementById('accounts').innerHTML = '<tr><th>Номер</th><th>Имя</th><th>Логин</th></tr>' +
            d.accounts.map(a => '<tr><td>'+esc(a.phone)+'</td><td>'+esc(a.display_name)+'</td><td>'+esc(a.username)+'</td></tr>').join('');
        }
        async function issue() {
          const r = await fetch('/v1/bot/issue', {method:'POST'});
          const d = await r.json();
          document.getElementById('fresh').textContent = r.ok ? (d.phone + '  код ' + d.code) : (d.detail||'Ошибка');
          load();
        }
        load();
        </script>""",
    )


@app.post("/admin/login")
async def admin_login(request: Request) -> Response:
    from urllib.parse import parse_qs
    raw = (await request.body()).decode()
    password = parse_qs(raw).get("password", [""])[0]
    if not hmac.compare_digest(password, admin_password()):
        return HTMLResponse("Неверный пароль. <a href='/admin'>Назад</a>", status_code=401)
    token = secrets.token_urlsafe(24)
    setting_put("admin_session", token)
    response = Response(status_code=303, headers={"Location": "/admin"})
    response.set_cookie("telefost_admin", token, httponly=True, samesite="lax", max_age=60 * 60 * 24 * 14)
    return response


@app.post("/admin/logout")
def admin_logout() -> Response:
    setting_put("admin_session", "")
    response = Response(status_code=303, headers={"Location": "/admin"})
    response.delete_cookie("telefost_admin")
    return response


@app.post("/admin/password")
async def admin_password_change(request: Request) -> Response:
    require_admin(request)
    from urllib.parse import parse_qs
    raw = (await request.body()).decode()
    password = parse_qs(raw).get("password", [""])[0]
    if len(password) < 6:
        raise HTTPException(status_code=422, detail="Пароль короче 6 символов")
    setting_put("admin_password", password)
    return Response(status_code=303, headers={"Location": "/admin"})


@app.get("/admin/api/state")
def admin_state(request: Request) -> dict:
    require_admin(request)
    return snapshot()

