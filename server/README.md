# Telefost

Свой сервер: бот номеров и админка.

- `/bot` — выдаёт номер `+888…` и код на сутки
- `/admin` — аккаунты, номера, коды. Пароль: переменная `TELEFOST_ADMIN_PASSWORD`, иначе `telefost`
- `/v1/auth/verify` — вход по этому номеру и коду
- Чаты видны только своему аккаунту

Если `DATABASE_URL` — живой Postgres, используется он. Если адрес мёртвый, сервер поднимает SQLite и не отвечает 500.

```
pip install -r requirements.txt
SQLITE_PATH=/tmp/telefost.db uvicorn app:app --host 0.0.0.0 --port 8080
```

На Render: корень `server`, команда `uvicorn app:app --host 0.0.0.0 --port $PORT`. Сломанный `DATABASE_URL` убери.
