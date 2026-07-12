"""PostgreSQL storage backend.

All Postgres/asyncpg-specific code lives in this file and nowhere else.
The rest of the application only imports the function names re-exported by
``app/services/storage/__init__.py`` — see that file for the storage contract
and how to swap this backend for another database.

Connection strategy:
- the docs-events table (job tracking) uses a shared connection pool,
  initialised once at app startup.
- the apps-metadata table (master info) opens a fresh connection per call, so
  those functions are safe to call from both async and sync (via
  ``asyncio.run()``) contexts.

Table names (optionally schema-qualified) are env-configurable — DBAs decide,
we don't validate: the value is interpolated into SQL as-is, same trust tier
as DATABASE_URL itself (whoever sets it already has full DB access).
"""

import json
import logging
import os

import asyncpg

logger = logging.getLogger(__name__)


def _table_from_env(var: str, default: str) -> str:
    return os.environ.get(var, default).strip() or default


APPS_METADATA_TABLE = _table_from_env("DB_APPS_METADATA_TABLE_WITH_SCHEMA", "mule_apps_metadata")
DOCS_EVENTS_TABLE = _table_from_env("DB_DOCS_EVENTS_TABLE_WITH_SCHEMA", "mule_docs_events")

# ── Connection pool (docs events) ────────────────────────────────────────────

_pool = None


async def init_db_pool() -> None:
    global _pool
    try:
        url = os.environ["DATABASE_URL"]
        _pool = await asyncpg.create_pool(url, min_size=1, max_size=5)
        logger.info("Postgres connection pool initialised")
    except Exception as exc:
        logger.warning("Failed to initialise Postgres pool: %s", exc)


async def close_db_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        logger.info("Postgres connection pool closed")


def _get_pool():
    if _pool is None:
        raise RuntimeError("Postgres pool not initialised — call init_db_pool() at startup")
    return _pool


# ── Job tracking (docs events) ───────────────────────────────────────────────

async def create_job(
    job_id: str, trigger_type: str, app_name: str, branch: str, asset_name: str = ""
) -> None:
    await _get_pool().execute(
        f"""
        INSERT INTO {DOCS_EVENTS_TABLE}
            (job_id, trigger_type, app_name, branch, asset_name, status, created_at, updated_at)
        VALUES ($1, $2, $3, $4, $5, 'pending', now(), now())
        """,
        job_id, trigger_type, app_name, branch, asset_name or None,
    )
    logger.info("[job:%s] Created (%s) app=%s branch=%s asset=%s", job_id[:8], trigger_type, app_name, branch, asset_name or "(none)")


async def get_latest_asset_name(app_name: str) -> str | None:
    row = await _get_pool().fetchrow(
        f"""
        SELECT asset_name FROM {DOCS_EVENTS_TABLE}
        WHERE app_name = $1 AND asset_name IS NOT NULL AND asset_name != ''
        ORDER BY created_at DESC
        LIMIT 1
        """,
        app_name,
    )
    return row["asset_name"] if row else None


async def update_job(
    job_id: str, status: str, error_message: str | None = None,
    input_tokens: int | None = None, output_tokens: int | None = None,
    total_tokens: int | None = None,
) -> None:
    await _get_pool().execute(
        f"""
        UPDATE {DOCS_EVENTS_TABLE}
        SET status = $2, error_message = $3,
            input_tokens = COALESCE($4, input_tokens),
            output_tokens = COALESCE($5, output_tokens),
            total_tokens = COALESCE($6, total_tokens),
            updated_at = now()
        WHERE job_id = $1
        """,
        job_id, status, error_message, input_tokens, output_tokens, total_tokens,
    )
    logger.info("[job:%s] Status → %s", job_id[:8], status)


async def get_job(job_id: str) -> dict | None:
    row = await _get_pool().fetchrow(
        f"""
        SELECT id, job_id, trigger_type, app_name, branch, status,
               error_message, input_tokens, output_tokens, total_tokens,
               created_at, updated_at
        FROM {DOCS_EVENTS_TABLE}
        WHERE job_id = $1
        """,
        job_id,
    )
    return dict(row) if row else None


async def get_latest_job() -> dict | None:
    row = await _get_pool().fetchrow(
        f"""
        SELECT id, job_id, trigger_type, app_name, branch, status,
               error_message, input_tokens, output_tokens, total_tokens,
               created_at, updated_at
        FROM {DOCS_EVENTS_TABLE}
        ORDER BY created_at DESC
        LIMIT 1
        """
    )
    return dict(row) if row else None


# ── Master info (apps metadata) ──────────────────────────────────────────────
# Tables are a deployment prerequisite created by a DBA (DDL in db/postgres.sql);
# the application never executes DDL and needs only read/write permissions.


async def _connect() -> asyncpg.Connection:
    return await asyncpg.connect(os.environ["DATABASE_URL"])


async def upsert_api_master_info(app_name: str, data: dict) -> None:
    conn = await _connect()
    try:
        await conn.execute(
            f"""
            INSERT INTO {APPS_METADATA_TABLE} (app_name, api_master_info, updated_at)
            VALUES ($1, $2::jsonb, NOW())
            ON CONFLICT (app_name)
            DO UPDATE SET api_master_info = EXCLUDED.api_master_info, updated_at = NOW()
            """,
            app_name, json.dumps(data),
        )
        logger.info("Upserted api_master_info for %s", app_name)
    finally:
        await conn.close()


async def fetch_api_master_info(app_name: str) -> dict | None:
    conn = await _connect()
    try:
        row = await conn.fetchrow(
            f"SELECT api_master_info FROM {APPS_METADATA_TABLE} WHERE app_name = $1", app_name
        )
    finally:
        await conn.close()
    if row is None or row["api_master_info"] is None:
        logger.info("No api_master_info found for %s", app_name)
        return None
    value = row["api_master_info"]
    # asyncpg returns JSONB as a JSON string by default
    return json.loads(value) if isinstance(value, str) else dict(value)


async def upsert_raml_master_info(app_name: str, data: dict) -> None:
    conn = await _connect()
    try:
        await conn.execute(
            f"""
            INSERT INTO {APPS_METADATA_TABLE} (app_name, raml_master_info, updated_at)
            VALUES ($1, $2::jsonb, NOW())
            ON CONFLICT (app_name)
            DO UPDATE SET raml_master_info = EXCLUDED.raml_master_info, updated_at = NOW()
            """,
            app_name, json.dumps(data),
        )
        logger.info("Upserted raml_master_info for %s", app_name)
    finally:
        await conn.close()


async def fetch_raml_master_info(app_name: str) -> dict | None:
    conn = await _connect()
    try:
        row = await conn.fetchrow(
            f"SELECT raml_master_info FROM {APPS_METADATA_TABLE} WHERE app_name = $1", app_name
        )
    finally:
        await conn.close()
    if row is None or row["raml_master_info"] is None:
        logger.info("No raml_master_info found for %s", app_name)
        return None
    value = row["raml_master_info"]
    # asyncpg returns JSONB as a JSON string by default
    return json.loads(value) if isinstance(value, str) else dict(value)
