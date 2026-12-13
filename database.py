"""
DotaStat — PostgreSQL (asyncpg).

Переменная окружения: DATABASE_URL (на Render подставляется автоматически из render.yaml).
Если её нет — бот и Steam-вход продолжают работать, а функции БД отвечают «database_unavailable».
"""
import logging
import os
from typing import Any, Dict, List, Optional

import asyncpg

_pool: Optional[asyncpg.Pool] = None

# Время отдаём строкой в том же формате, что раньше давал SQLite: 2026-12-13 20:55:01 (UTC)
_TS = "'YYYY-MM-DD HH24:MI:SS'"

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS users (
    telegram_id BIGINT PRIMARY KEY,
    username    TEXT,
    first_name  TEXT,
    last_name   TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE users ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();

CREATE TABLE IF NOT EXISTS user_profiles (
    telegram_id      BIGINT PRIMARY KEY REFERENCES users(telegram_id) ON DELETE CASCADE,
    steam_account_id BIGINT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    auto_match_scanned_at TIMESTAMPTZ
);
ALTER TABLE user_profiles ADD COLUMN IF NOT EXISTS steam_account_id BIGINT;
ALTER TABLE user_profiles ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
ALTER TABLE user_profiles ADD COLUMN IF NOT EXISTS auto_match_scanned_at TIMESTAMPTZ;
ALTER TABLE user_profiles ADD COLUMN IF NOT EXISTS auto_match_last_match_id BIGINT;

CREATE TABLE IF NOT EXISTS support_tickets (
    id           BIGSERIAL PRIMARY KEY,
    user_id      BIGINT NOT NULL,
    username     TEXT,
    display_name TEXT,
    question     TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','reviewing','answered')),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    reviewed_at  TIMESTAMPTZ,
    answered_at  TIMESTAMPTZ,
    answer       TEXT
);
CREATE INDEX IF NOT EXISTS idx_support_user   ON support_tickets (user_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_support_status ON support_tickets (status, id DESC);

CREATE TABLE IF NOT EXISTS match_analyses (
    match_id BIGINT PRIMARY KEY,
    steam_account_id BIGINT,
    telegram_id BIGINT,
    status TEXT NOT NULL DEFAULT 'ready',
    source TEXT NOT NULL DEFAULT 'opendota_replay',
    payload JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_match_analyses_account ON match_analyses (steam_account_id, created_at DESC);

CREATE TABLE IF NOT EXISTS user_match_reports (
    telegram_id BIGINT NOT NULL REFERENCES users(telegram_id) ON DELETE CASCADE,
    steam_account_id BIGINT NOT NULL,
    match_id BIGINT NOT NULL,
    status TEXT NOT NULL DEFAULT 'processing'
        CHECK (status IN ('processing','sent','retry','skipped')),
    error TEXT,
    report_payload JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (telegram_id, match_id)
);
ALTER TABLE user_match_reports ADD COLUMN IF NOT EXISTS report_payload JSONB;
CREATE INDEX IF NOT EXISTS idx_user_match_reports_history
    ON user_match_reports (telegram_id, created_at DESC);
"""

_TICKET_COLS = (
    "id, user_id, username, display_name, question, status, answer, "
    f"to_char(created_at  AT TIME ZONE 'UTC', {_TS}) AS created_at, "
    f"to_char(reviewed_at AT TIME ZONE 'UTC', {_TS}) AS reviewed_at, "
    f"to_char(answered_at AT TIME ZONE 'UTC', {_TS}) AS answered_at"
)


class DatabaseUnavailable(RuntimeError):
    pass


# ───────────── подключение (используется в app.on_startup / on_cleanup) ─────────────

async def init_database(app=None) -> None:
    global _pool
    dsn = os.getenv("DATABASE_URL", "").strip()
    if not dsn:
        logging.warning("DATABASE_URL не задан — база данных отключена (аккаунты и поддержка не работают).")
        return
    try:
        _pool = await asyncpg.create_pool(dsn, min_size=1, max_size=5, command_timeout=30)
        async with _pool.acquire() as conn:
            await conn.execute(SCHEMA)
        if app is not None:
            app["db_pool"] = _pool
        logging.info("PostgreSQL подключён, таблицы готовы.")
    except Exception:
        _pool = None
        logging.exception("Не удалось подключиться к PostgreSQL")


async def close_database(app=None) -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


def get_pool(app=None) -> Optional[asyncpg.Pool]:
    return _pool


def _need_pool() -> asyncpg.Pool:
    if _pool is None:
        raise DatabaseUnavailable("database_unavailable")
    return _pool


# ───────────────────────── Steam-привязка ─────────────────────────

async def save_steam_account(telegram_id: int, account_id: int) -> None:
    pool = _need_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "INSERT INTO users (telegram_id) VALUES ($1) ON CONFLICT (telegram_id) DO NOTHING", telegram_id)
            await conn.execute(
                """INSERT INTO user_profiles (telegram_id, steam_account_id) VALUES ($1, $2)
                   ON CONFLICT (telegram_id) DO UPDATE SET
                       auto_match_last_match_id = CASE
                           WHEN user_profiles.steam_account_id IS DISTINCT FROM EXCLUDED.steam_account_id THEN NULL
                           ELSE user_profiles.auto_match_last_match_id
                       END,
                       steam_account_id = EXCLUDED.steam_account_id,
                       updated_at = NOW()""",
                telegram_id, account_id)


async def get_steam_account(telegram_id: int) -> Optional[int]:
    if _pool is None:
        return None
    async with _pool.acquire() as conn:
        return await conn.fetchval("SELECT steam_account_id FROM user_profiles WHERE telegram_id = $1", telegram_id)


# ───────────────────────── обращения в поддержку ─────────────────────────

async def create_ticket(user_id: int, username: str, display_name: str, question: str) -> int:
    pool = _need_pool()
    async with pool.acquire() as conn:
        return await conn.fetchval(
            "INSERT INTO support_tickets (user_id, username, display_name, question) VALUES ($1,$2,$3,$4) RETURNING id",
            user_id, username or "", display_name or "", question)


async def get_ticket(ticket_id: int) -> Optional[Dict[str, Any]]:
    pool = _need_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(f"SELECT {_TICKET_COLS} FROM support_tickets WHERE id = $1", ticket_id)
    return dict(row) if row else None


async def mark_reviewing(ticket_id: int) -> bool:
    """open → reviewing. True, только если статус реально изменился."""
    pool = _need_pool()
    async with pool.acquire() as conn:
        res = await conn.execute(
            "UPDATE support_tickets SET status='reviewing', reviewed_at=NOW() WHERE id=$1 AND status='open'", ticket_id)
    return res.endswith(" 1")


async def answer_ticket(ticket_id: int, answer: str) -> bool:
    pool = _need_pool()
    async with pool.acquire() as conn:
        res = await conn.execute(
            "UPDATE support_tickets SET status='answered', answer=$2, answered_at=NOW() WHERE id=$1", ticket_id, answer)
    return res.endswith(" 1")


async def user_tickets(user_id: int, limit: int = 50) -> List[Dict[str, Any]]:
    pool = _need_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"SELECT id, question, status, answer, "
            f"to_char(created_at AT TIME ZONE 'UTC', {_TS}) AS created_at, "
            f"to_char(reviewed_at AT TIME ZONE 'UTC', {_TS}) AS reviewed_at, "
            f"to_char(answered_at AT TIME ZONE 'UTC', {_TS}) AS answered_at "
            f"FROM support_tickets WHERE user_id=$1 ORDER BY id DESC LIMIT $2", user_id, limit)
    return [dict(r) for r in rows]


async def admin_overview(limit: int = 200) -> Dict[str, Any]:
    pool = _need_pool()
    async with pool.acquire() as conn:
        counts = await conn.fetchrow(
            "SELECT COUNT(*) FILTER (WHERE status IN ('open','reviewing')) AS open, "
            "COUNT(*) FILTER (WHERE status='answered') AS answered, COUNT(*) AS total FROM support_tickets")
        rows = await conn.fetch(
            f"SELECT {_TICKET_COLS} FROM support_tickets "
            f"ORDER BY CASE status WHEN 'open' THEN 0 ELSE 1 END, id DESC LIMIT $1", limit)
    return {"counts": dict(counts), "tickets": [dict(r) for r in rows]}


async def open_tickets(limit: int = 20) -> List[Dict[str, Any]]:
    pool = _need_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"SELECT {_TICKET_COLS} FROM support_tickets WHERE status IN ('open','reviewing') ORDER BY id DESC LIMIT $1", limit)
    return [dict(r) for r in rows]


# ───────────────────────── результаты разбора матчей ─────────────────────────

async def save_match_analysis(match_id: int, steam_account_id: Optional[int], payload: Dict[str, Any],
                              telegram_id: Optional[int] = None) -> None:
    """Persist replay analysis so it survives Render restarts."""
    import json
    pool = _need_pool()
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO match_analyses (match_id, steam_account_id, telegram_id, status, payload)
            VALUES ($1, $2, $3, 'ready', $4::jsonb)
            ON CONFLICT (match_id) DO UPDATE SET
                steam_account_id = EXCLUDED.steam_account_id,
                telegram_id = COALESCE(EXCLUDED.telegram_id, match_analyses.telegram_id),
                status = 'ready',
                payload = EXCLUDED.payload,
                updated_at = NOW()
            """,
            int(match_id), int(steam_account_id) if steam_account_id is not None else None, telegram_id, encoded,
        )


async def get_match_analysis(match_id: int, steam_account_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
    pool = _need_pool()
    async with pool.acquire() as conn:
        if steam_account_id is None:
            row = await conn.fetchrow(
                "SELECT payload FROM match_analyses WHERE match_id=$1", int(match_id))
        else:
            row = await conn.fetchrow(
                "SELECT payload FROM match_analyses WHERE match_id=$1 AND steam_account_id=$2",
                int(match_id), int(steam_account_id))
    if not row:
        return None
    value = row["payload"]
    if isinstance(value, str):
        import json
        return json.loads(value)
    return dict(value) if not isinstance(value, dict) else value


# ───────────────────────── automatic match watcher ─────────────────────────

async def list_linked_steam_users(limit: int = 50) -> List[Dict[str, Any]]:
    pool = _need_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT p.telegram_id, p.steam_account_id
               FROM user_profiles AS p
               LEFT JOIN LATERAL (
                   SELECT MAX(r.updated_at) AS last_report_at
                   FROM user_match_reports AS r
                   WHERE r.telegram_id = p.telegram_id
               ) AS activity ON TRUE
               WHERE p.steam_account_id IS NOT NULL
               ORDER BY COALESCE(p.auto_match_scanned_at, TIMESTAMPTZ '1970-01-01 00:00:00+00') ASC,
                        COALESCE(activity.last_report_at, p.updated_at) ASC,
                        p.telegram_id ASC
               LIMIT $1""",
            max(1, min(int(limit), 200)),
        )
    return [dict(row) for row in rows]


async def get_user_match_report_status(telegram_id: int, match_id: int) -> Optional[str]:
    pool = _need_pool()
    async with pool.acquire() as conn:
        value = await conn.fetchval(
            "SELECT status FROM user_match_reports WHERE telegram_id=$1 AND match_id=$2",
            int(telegram_id), int(match_id),
        )
    return str(value) if value is not None else None


async def claim_user_match_report(telegram_id: int, steam_account_id: int, match_id: int) -> bool:
    pool = _need_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO user_match_reports
                (telegram_id, steam_account_id, match_id, status, error)
            VALUES ($1, $2, $3, 'processing', NULL)
            ON CONFLICT (telegram_id, match_id) DO UPDATE SET
                steam_account_id = EXCLUDED.steam_account_id,
                status = 'processing',
                error = NULL,
                updated_at = NOW()
            WHERE user_match_reports.status = 'retry'
               OR (user_match_reports.status = 'processing'
                   AND user_match_reports.updated_at < NOW() - INTERVAL '30 minutes')
            RETURNING match_id
            """,
            int(telegram_id), int(steam_account_id), int(match_id),
        )
    return row is not None


async def finish_user_match_report(telegram_id: int, match_id: int, status: str, error: Optional[str] = None, report_payload: Optional[Dict[str, Any]] = None) -> None:
    import json
    if status not in {"sent", "retry", "skipped"}:
        raise ValueError("Invalid automatic match report status")
    pool = _need_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """UPDATE user_match_reports
               SET status=$3, error=$4,
                   report_payload=COALESCE($5::jsonb, report_payload), updated_at=NOW()
               WHERE telegram_id=$1 AND match_id=$2""",
            int(telegram_id), int(match_id), status, (error or "")[:500] or None,
            json.dumps(report_payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False) if report_payload is not None else None,
        )


async def mark_steam_user_scanned(telegram_id: int) -> None:
    """Advance the scan cursor so inactive accounts do not starve later users."""
    pool = _need_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE user_profiles SET auto_match_scanned_at=NOW() WHERE telegram_id=$1",
            int(telegram_id),
        )


async def get_auto_match_last_match_id(telegram_id: int) -> Optional[int]:
    pool = _need_pool()
    async with pool.acquire() as conn:
        value = await conn.fetchval(
            "SELECT auto_match_last_match_id FROM user_profiles WHERE telegram_id=$1",
            int(telegram_id),
        )
    return int(value) if value is not None else None


async def set_auto_match_baseline(telegram_id: int, match_id: int) -> bool:
    """Set the first-seen match as baseline; don't backfill old games on initial rollout."""
    pool = _need_pool()
    async with pool.acquire() as conn:
        value = await conn.fetchval(
            """UPDATE user_profiles SET auto_match_last_match_id=$2
               WHERE telegram_id=$1 AND auto_match_last_match_id IS NULL
               RETURNING auto_match_last_match_id""",
            int(telegram_id), int(match_id),
        )
    return value is not None


async def advance_auto_match_last_match_id(telegram_id: int, match_id: int) -> None:
    pool = _need_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """UPDATE user_profiles
               SET auto_match_last_match_id=GREATEST(COALESCE(auto_match_last_match_id, 0), $2)
               WHERE telegram_id=$1""",
            int(telegram_id), int(match_id),
        )


async def get_user_match_reports(telegram_id: int, limit: int = 30) -> List[Dict[str, Any]]:
    """Return only personalized reports claimed for this Telegram account."""
    pool = _need_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT match_id, status, report_payload,
                      to_char(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') AS created_at
               FROM user_match_reports
               WHERE telegram_id=$1 AND status='sent' AND report_payload IS NOT NULL
               ORDER BY created_at DESC LIMIT $2""",
            int(telegram_id), max(1, min(int(limit), 50)),
        )
    result = []
    for row in rows:
        payload = row["report_payload"]
        if isinstance(payload, str):
            import json
            payload = json.loads(payload)
        result.append({"match_id": int(row["match_id"]), "created_at": row["created_at"], "player": payload})
    return result
