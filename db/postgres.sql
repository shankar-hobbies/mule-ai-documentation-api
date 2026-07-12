-- =============================================================================
-- Mule AI Documentation API — PostgreSQL schema
-- =============================================================================
-- Run this in your PostgreSQL / Supabase SQL editor before starting the
-- service (or hand this file to your DBA).
--
-- Table names below are defaults, not requirements — the application never
-- executes DDL and only needs read/write permissions. If your DBA uses
-- different names, create the tables accordingly and set the matching
-- DB_DOCS_EVENTS_TABLE_WITH_SCHEMA / DB_APPS_METADATA_TABLE_WITH_SCHEMA env
-- vars (optionally schema-qualified, e.g. integrations.mule_docs_events).
-- Column names and
-- shapes are part of the storage contract (see app/services/storage/__init__.py)
-- and must stay the same across database backends.
-- =============================================================================

-- Tracks all documentation jobs (required — must be created manually)
CREATE TABLE IF NOT EXISTS mule_docs_events (
    id            SERIAL PRIMARY KEY,
    job_id        TEXT UNIQUE NOT NULL,
    trigger_type  TEXT NOT NULL,
    app_name      TEXT NOT NULL,
    branch        TEXT NOT NULL,
    asset_name    TEXT,
    status        TEXT NOT NULL DEFAULT 'pending',
    error_message TEXT,
    input_tokens  BIGINT,
    output_tokens BIGINT,
    total_tokens  BIGINT,
    created_at    TIMESTAMPTZ DEFAULT NOW(),
    updated_at    TIMESTAMPTZ DEFAULT NOW()
);

-- Stores API and RAML metadata per application (required — must be created manually)
CREATE TABLE IF NOT EXISTS mule_apps_metadata (
    app_name         TEXT PRIMARY KEY,
    api_master_info  JSONB,
    raml_master_info JSONB,
    updated_at       TIMESTAMPTZ DEFAULT NOW()
);
