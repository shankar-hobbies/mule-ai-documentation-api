"""SQL Server storage backend (Azure SQL Database or on-prem SQL Server).

All SQL Server / ODBC-specific code lives in this file and nowhere else.
The rest of the application only imports the function names re-exported by
``app/services/storage/__init__.py`` — see that file for the storage contract.

Selected with ``DB_TYPE=sqlserver``. ``DATABASE_URL`` must then hold a full
ODBC connection string, e.g.::

    DRIVER={ODBC Driver 18 for SQL Server};SERVER=tcp:myserver.database.windows.net,1433;DATABASE=mydb;UID=myuser;PWD=mypassword;Encrypt=yes;TrustServerCertificate=no;Connection Timeout=30

Requires the ``sqlserver`` optional dependency (``uv sync --extra sqlserver``)
and the Microsoft ODBC Driver 18 installed on the host OS (see README).

Connection strategy mirrors the Postgres backend:
- the docs-events table (job tracking) uses a shared connection pool,
  initialised once at app startup.
- the apps-metadata table (master info) opens a fresh connection per call, so
  those functions are safe to call from both async and sync (via
  ``asyncio.run()``) contexts.

Dialect notes (proven by the connectivity spike against Azure SQL):
- pyodbc cannot fetch DATETIMEOFFSET (ODBC type -155) natively — every
  connection registers an output converter for it.
- Upserts use MERGE (SQL Server has no ON CONFLICT).
- JSON is stored as NVARCHAR(MAX); ``json.dumps``/``json.loads`` happen here
  so fetch functions still return ``dict`` per the contract.

Table names (optionally schema-qualified, e.g. ``integration.mule_docs_events``)
are env-configurable — DBAs decide, we don't validate: the value is
interpolated into SQL as-is, same trust tier as DATABASE_URL itself (whoever
sets it already has full DB access). Defaults are schema-qualified with
``dbo`` since that's SQL Server's own out-of-the-box default schema.
"""

import json
import logging
import os
import struct
from datetime import datetime, timedelta, timezone

import aioodbc

logger = logging.getLogger(__name__)


def _table_from_env(var: str, default: str) -> str:
    return os.environ.get(var, default).strip() or default


APPS_METADATA_TABLE = _table_from_env("DB_APPS_METADATA_TABLE_WITH_SCHEMA", "dbo.mule_apps_metadata")
DOCS_EVENTS_TABLE = _table_from_env("DB_DOCS_EVENTS_TABLE_WITH_SCHEMA", "dbo.mule_docs_events")


def _handle_datetimeoffset(raw: bytes) -> datetime:
    """Decode SQL Server DATETIMEOFFSET (ODBC type -155): 20-byte struct of
    year, month, day, hour, minute, second (int16), fraction in ns/100
    (uint32), tz offset hours + minutes (int16)."""
    y, mo, d, h, mi, s, frac, tzh, tzm = struct.unpack("<6hI2h", raw)
    return datetime(y, mo, d, h, mi, s, frac // 1000,
                    timezone(timedelta(hours=tzh, minutes=tzm)))


def _register_converters(conn) -> None:
    conn._conn.add_output_converter(-155, _handle_datetimeoffset)


def _row_to_dict(cur, row) -> dict:
    return dict(zip([d[0] for d in cur.description], row))


# ── Connection pool (docs events) ────────────────────────────────────────────

_pool = None


async def init_db_pool() -> None:
    global _pool
    try:
        dsn = os.environ["DATABASE_URL"]
        _pool = await aioodbc.create_pool(dsn=dsn, minsize=1, maxsize=5, autocommit=True)
        logger.info("SQL Server connection pool initialised")
    except Exception as exc:
        logger.warning("Failed to initialise SQL Server pool: %s", exc)


async def close_db_pool() -> None:
    global _pool
    if _pool is not None:
        _pool.close()
        await _pool.wait_closed()
        logger.info("SQL Server connection pool closed")


def _get_pool():
    if _pool is None:
        raise RuntimeError("SQL Server pool not initialised — call init_db_pool() at startup")
    return _pool


# ── Job tracking (docs events) ───────────────────────────────────────────────

async def create_job(
    job_id: str, trigger_type: str, app_name: str, branch: str, asset_name: str = ""
) -> None:
    async with _get_pool().acquire() as conn:
        _register_converters(conn)
        async with conn.cursor() as cur:
            await cur.execute(
                f"""
                INSERT INTO {DOCS_EVENTS_TABLE}
                    (job_id, trigger_type, app_name, branch, asset_name, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 'pending', SYSDATETIMEOFFSET(), SYSDATETIMEOFFSET())
                """,
                job_id, trigger_type, app_name, branch, asset_name or None,
            )
    logger.info("[job:%s] Created (%s) app=%s branch=%s asset=%s", job_id[:8], trigger_type, app_name, branch, asset_name or "(none)")


async def get_latest_asset_name(app_name: str) -> str | None:
    async with _get_pool().acquire() as conn:
        _register_converters(conn)
        async with conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT TOP 1 asset_name FROM {DOCS_EVENTS_TABLE}
                WHERE app_name = ? AND asset_name IS NOT NULL AND asset_name != ''
                ORDER BY created_at DESC
                """,
                app_name,
            )
            row = await cur.fetchone()
    return row[0] if row else None


async def update_job(
    job_id: str, status: str, error_message: str | None = None,
    input_tokens: int | None = None, output_tokens: int | None = None,
    total_tokens: int | None = None,
) -> None:
    async with _get_pool().acquire() as conn:
        _register_converters(conn)
        async with conn.cursor() as cur:
            await cur.execute(
                f"""
                UPDATE {DOCS_EVENTS_TABLE}
                SET status = ?, error_message = ?,
                    input_tokens = COALESCE(?, input_tokens),
                    output_tokens = COALESCE(?, output_tokens),
                    total_tokens = COALESCE(?, total_tokens),
                    updated_at = SYSDATETIMEOFFSET()
                WHERE job_id = ?
                """,
                status, error_message, input_tokens, output_tokens, total_tokens, job_id,
            )
    logger.info("[job:%s] Status → %s", job_id[:8], status)


async def get_job(job_id: str) -> dict | None:
    async with _get_pool().acquire() as conn:
        _register_converters(conn)
        async with conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT id, job_id, trigger_type, app_name, branch, status,
                       error_message, input_tokens, output_tokens, total_tokens,
                       created_at, updated_at
                FROM {DOCS_EVENTS_TABLE}
                WHERE job_id = ?
                """,
                job_id,
            )
            row = await cur.fetchone()
            return _row_to_dict(cur, row) if row else None


async def get_latest_job() -> dict | None:
    async with _get_pool().acquire() as conn:
        _register_converters(conn)
        async with conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT TOP 1 id, job_id, trigger_type, app_name, branch, status,
                       error_message, input_tokens, output_tokens, total_tokens,
                       created_at, updated_at
                FROM {DOCS_EVENTS_TABLE}
                ORDER BY created_at DESC
                """
            )
            row = await cur.fetchone()
            return _row_to_dict(cur, row) if row else None


# ── Master info (apps metadata) ──────────────────────────────────────────────
# Tables are a deployment prerequisite created by a DBA (DDL in db/sqlserver.sql);
# the application never executes DDL and needs only read/write permissions.

_MERGE_TEMPLATE = """
MERGE {table} AS target
USING (SELECT ? AS app_name, ? AS info) AS source
ON target.app_name = source.app_name
WHEN MATCHED THEN
    UPDATE SET {column} = source.info, updated_at = SYSDATETIMEOFFSET()
WHEN NOT MATCHED THEN
    INSERT (app_name, {column}, updated_at)
    VALUES (source.app_name, source.info, SYSDATETIMEOFFSET());
"""


async def _connect():
    conn = await aioodbc.connect(dsn=os.environ["DATABASE_URL"], autocommit=True)
    _register_converters(conn)
    return conn


async def _upsert_master_info(column: str, app_name: str, data: dict) -> None:
    conn = await _connect()
    try:
        async with conn.cursor() as cur:
            await cur.execute(
                _MERGE_TEMPLATE.format(table=APPS_METADATA_TABLE, column=column),
                app_name, json.dumps(data),
            )
        logger.info("Upserted %s for %s", column, app_name)
    finally:
        await conn.close()


async def _fetch_master_info(column: str, app_name: str) -> dict | None:
    conn = await _connect()
    try:
        async with conn.cursor() as cur:
            await cur.execute(
                f"SELECT {column} FROM {APPS_METADATA_TABLE} WHERE app_name = ?", app_name
            )
            row = await cur.fetchone()
    finally:
        await conn.close()
    if row is None or row[0] is None:
        logger.info("No %s found for %s", column, app_name)
        return None
    return json.loads(row[0])


async def upsert_api_master_info(app_name: str, data: dict) -> None:
    await _upsert_master_info("api_master_info", app_name, data)


async def fetch_api_master_info(app_name: str) -> dict | None:
    return await _fetch_master_info("api_master_info", app_name)


async def upsert_raml_master_info(app_name: str, data: dict) -> None:
    await _upsert_master_info("raml_master_info", app_name, data)


async def fetch_raml_master_info(app_name: str) -> dict | None:
    return await _fetch_master_info("raml_master_info", app_name)
