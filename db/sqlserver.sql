-- =============================================================================
-- Mule AI Documentation API — SQL Server schema (Azure SQL Database compatible)
-- =============================================================================
-- Run this in your database (SSMS, Azure Data Studio, or the Azure portal
-- query editor) before starting the service — or hand this file to your DBA.
--
-- Table names below are defaults, not requirements — the application never
-- executes DDL and only needs read/write permissions. If your DBA uses
-- different names, create the tables accordingly and set the matching
-- DB_DOCS_EVENTS_TABLE_WITH_SCHEMA / DB_APPS_METADATA_TABLE_WITH_SCHEMA env
-- vars (schema-qualified, e.g. integration.mule_docs_events — defaults use
-- dbo, SQL Server's own out-of-the-box schema). Column names and
-- shapes are identical to the PostgreSQL schema (db/postgres.sql) — they are
-- part of the storage contract (see app/services/storage/__init__.py) and
-- must stay the same across database backends.
-- =============================================================================

-- Tracks all documentation jobs (required — must be created manually)
IF OBJECT_ID(N'dbo.mule_docs_events', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.mule_docs_events (
        id            INT IDENTITY(1,1) PRIMARY KEY,
        job_id        NVARCHAR(255) NOT NULL UNIQUE,
        trigger_type  NVARCHAR(50)  NOT NULL,
        app_name      NVARCHAR(255) NOT NULL,
        branch        NVARCHAR(255) NOT NULL,
        asset_name    NVARCHAR(255) NULL,
        status        NVARCHAR(50)  NOT NULL DEFAULT 'pending',
        error_message NVARCHAR(MAX) NULL,
        input_tokens  BIGINT NULL,
        output_tokens BIGINT NULL,
        total_tokens  BIGINT NULL,
        created_at    DATETIMEOFFSET DEFAULT SYSDATETIMEOFFSET(),
        updated_at    DATETIMEOFFSET DEFAULT SYSDATETIMEOFFSET()
    );
END;

-- Stores API and RAML metadata per application (JSON stored as NVARCHAR(MAX))
-- (required — must be created manually)
IF OBJECT_ID(N'dbo.mule_apps_metadata', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.mule_apps_metadata (
        app_name         NVARCHAR(255) PRIMARY KEY,
        api_master_info  NVARCHAR(MAX) NULL,
        raml_master_info NVARCHAR(MAX) NULL,
        updated_at       DATETIMEOFFSET DEFAULT SYSDATETIMEOFFSET()
    );
END;
