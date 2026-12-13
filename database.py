"""PostgreSQL persistence for DotaStat. DATABASE_URL is supplied by Render."""
import logging
import os
from typing import Optional

import asyncpg
from aiohttp import web

log = logging.getLogger(__name__)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS users (
    telegram_id BIGINT PRIMARY KEY,
    steam_id BIGINT UNIQUE,
    username VARCHAR(64) NOT NULL DEFAULT '',
    first_name VARCHAR(128) NOT NULL DEFAULT '',
    last_name VARCHAR(128) NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS user_profiles (
    telegram_id BIGINT PRIMARY KEY REFERENCES users(telegram_id) ON DELETE CASCADE,
    preferred_rank VARCHAR(32),
    settings JSONB NOT NULL DEFAULT '{}'::jsonb,
    favorites JSONB NOT NULL DEFAULT '[]'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS subscriptions (
    id BIGSERIAL PRIMARY KEY,
    telegram_id BIGINT NOT NULL REFERENCES users(telegram_id) ON DELETE CASCADE,
    plan_code VARCHAR(32) NOT NULL DEFAULT 'pro',
    status VARCHAR(24) NOT NULL DEFAULT 'inactive'
        CHECK (status IN ('inactive', 'pending', 'active', 'expired', 'cancelled', 'refunded')),
    starts_at TIMESTAMPTZ,
    expires_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_subscriptions_user_status
    ON subscriptions(telegram_id, status, expires_at DESC);

CREATE TABLE IF NOT EXISTS payments (
    id BIGSERIAL PRIMARY KEY,
    telegram_id BIGINT NOT NULL REFERENCES users(telegram_id) ON DELETE RESTRICT,
    provider VARCHAR(40) NOT NULL,
    provider_payment_id VARCHAR(160),
    amount_minor BIGINT NOT NULL CHECK (amount_minor >= 0),
    currency VARCHAR(8) NOT NULL,
    status VARCHAR(24) NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'paid', 'failed', 'cancelled', 'refunded')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    paid_at TIMESTAMPTZ,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    UNIQUE(provider, provider_payment_id)
);
CREATE INDEX IF NOT EXISTS idx_payments_user_created
    ON payments(telegram_id, created_at DESC);

CREATE TABLE IF NOT EXISTS user_activity (
    id BIGSERIAL PRIMARY KEY,
    telegram_id BIGINT REFERENCES users(telegram_id) ON DELETE SET NULL,
    event_type VARCHAR(64) NOT NULL,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_user_activity_user_created
    ON user_activity(telegram_id, created_at DESC);

INSERT INTO schema_migrations(version) VALUES (1) ON CONFLICT (version) DO NOTHING;
"""


def get_pool(app: web.Application) -> Optional[asyncpg.Pool]:
    return app.get("db_pool")


async def init_database(app: web.Application) -> None:
    database_url = os.getenv("DATABASE_URL", "").strip()
    if not database_url:
        log.warning("DATABASE_URL is not configured; persistent account features are disabled.")
        app["db_pool"] = None
        return

    if database_url.startswith("postgres://"):
        database_url = "postgresql://" + database_url[len("postgres://"):]
    pool = await asyncpg.create_pool(
        dsn=database_url,
        min_size=1,
        max_size=int(os.getenv("DB_POOL_MAX_SIZE", "5")),
        command_timeout=20,
        timeout=20,
        server_settings={"application_name": "dotastat-backend"},
    )
    try:
        async with pool.acquire() as conn:
            await conn.execute(SCHEMA_SQL)
            await conn.fetchval("SELECT 1")
    except Exception:
        await pool.close()
        raise

    app["db_pool"] = pool
    log.info("PostgreSQL connected; schema version 1 is ready.")


async def close_database(app: web.Application) -> None:
    pool = app.get("db_pool")
    if pool is not None:
        await pool.close()
        log.info("PostgreSQL connection pool closed.")
