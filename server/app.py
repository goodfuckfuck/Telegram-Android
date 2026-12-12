"""Telefost API: accounts, codes, and private chats.

Postgres is used when DATABASE_URL connects. A bad or missing URL falls
back to SQLite so auth and chats keep working instead of returning 500.
"""

from __future__ import annotations

import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Any

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

log = logging.getLogger("telefost")
logging.basicConfig(level=logging.INFO)

VERSION = "0.4.0"
CODE_TTL = 600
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
