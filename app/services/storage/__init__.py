"""Storage backend switchboard.

The application depends only on the 11 functions re-exported below — the
storage contract. All database-specific code (drivers, SQL dialect,
connection handling) lives in exactly one backend module per database in
this package:

    DB_TYPE=postgres   ->  postgres.py   (default; asyncpg, DATABASE_URL is a postgresql:// URI)
    DB_TYPE=sqlserver  ->  sqlserver.py  (aioodbc;  DATABASE_URL is an ODBC connection string)

The application never executes DDL: both tables are a deployment prerequisite
created by a DBA from the scripts in ``db/`` at the repo root, and the app's
database account needs only read/write permissions. Table names are
env-configurable and optionally schema-qualified (``DB_APPS_METADATA_TABLE_WITH_SCHEMA``,
``DB_DOCS_EVENTS_TABLE_WITH_SCHEMA`` — Postgres defaults ``mule_apps_metadata``
/ ``mule_docs_events``; SQL Server defaults ``dbo.mule_apps_metadata`` /
``dbo.mule_docs_events``) so a DBA can use whatever naming/schema convention
their org requires; the value is used as-is, unvalidated — see the constants
at the top of each backend module.

To add another backend (e.g. Snowflake): create a sibling module implementing
these same 11 functions with identical signatures and return shapes, and add
a branch below. Table and column names stay the same — see ``db/`` at the
repo root for the DDL scripts to hand to your DBA. If you only ever use one
database, you can delete the backend file(s) you don't need.

Nothing outside this package may import a backend module directly or touch
a database driver.

The contract:
- Job tracking (default table ``mule_docs_events``):
    init_db_pool()                      — called once at app startup
    close_db_pool()                     — called once at app shutdown
    create_job(job_id, trigger_type, app_name, branch, asset_name="")
    get_latest_asset_name(app_name)     -> str | None
    update_job(job_id, status, error_message=None,
               input_tokens=None, output_tokens=None, total_tokens=None)
    get_job(job_id)                     -> dict | None
    get_latest_job()                    -> dict | None
- Master info (default table ``mule_apps_metadata``; callable from sync
  contexts via ``asyncio.run()``, so these must not depend on the shared pool):
    upsert_api_master_info(app_name, data)
    fetch_api_master_info(app_name)     -> dict | None
    upsert_raml_master_info(app_name, data)
    fetch_raml_master_info(app_name)    -> dict | None
"""

import os

from dotenv import load_dotenv

# This module is imported before main.py's load_dotenv() runs, so load the
# .env here too (idempotent; never overrides real environment variables).
load_dotenv()

DB_TYPE = os.environ.get("DB_TYPE", "postgres").strip().lower()

if DB_TYPE == "postgres":
    from app.services.storage.postgres import (
        close_db_pool,
        create_job,
        fetch_api_master_info,
        fetch_raml_master_info,
        get_job,
        get_latest_asset_name,
        get_latest_job,
        init_db_pool,
        update_job,
        upsert_api_master_info,
        upsert_raml_master_info,
    )
elif DB_TYPE == "sqlserver":
    from app.services.storage.sqlserver import (
        close_db_pool,
        create_job,
        fetch_api_master_info,
        fetch_raml_master_info,
        get_job,
        get_latest_asset_name,
        get_latest_job,
        init_db_pool,
        update_job,
        upsert_api_master_info,
        upsert_raml_master_info,
    )
else:
    raise RuntimeError(
        f"Unsupported DB_TYPE '{DB_TYPE}' — set DB_TYPE to 'postgres' or 'sqlserver'"
    )

__all__ = [
    "DB_TYPE",
    "init_db_pool",
    "close_db_pool",
    "create_job",
    "get_latest_asset_name",
    "update_job",
    "get_job",
    "get_latest_job",
    "upsert_api_master_info",
    "fetch_api_master_info",
    "upsert_raml_master_info",
    "fetch_raml_master_info",
]
