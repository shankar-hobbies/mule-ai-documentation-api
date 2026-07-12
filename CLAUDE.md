# CLAUDE.md — Project Rules

## Security / Data Access Rules

- Never read `.env` or any dotenv file at the project root
- Never read files from `src/main/resources/env/`
- Never read files with extensions `.ppk` or `.pem`
- Never read `common-config.xml`
- Never commit `GITHUB_TOKEN`, `ANTHROPIC_API_KEY`, or any secrets to version control

## Architecture Notes

- ALL database-specific code (drivers, SQL, connection handling) lives in `app/services/storage/` — one file per backend: `postgres.py` (asyncpg, default) and `sqlserver.py` (aioodbc, optional extra `uv sync --extra sqlserver`), selected at import time by the `DB_TYPE` env var in `__init__.py`. The rest of the app imports only the 12 backend-agnostic functions re-exported by `app/services/storage/__init__.py` (the storage contract). Never import a backend module directly or add SQL/driver code outside `app/services/storage/`
- SQL Server dialect gotchas (proven against Azure SQL): pyodbc cannot fetch DATETIMEOFFSET (ODBC type -155) — every connection registers `_handle_datetimeoffset` as an output converter; upserts use MERGE; `SELECT TOP 1` instead of LIMIT; JSON stored as NVARCHAR(MAX) with json.dumps/loads at the storage layer; host machine must have Microsoft ODBC Driver 18 installed (some PaaS free tiers don't allow system packages — those pair with Postgres). No Docker in this project — the user doesn't use it
- Deployment is hosting-agnostic: adopters may run locally, on their own servers/VMs, Azure, AWS, or a PaaS. Never assume a specific platform in code or docs — Render appears only as one brief example
- Journey/master info (`mule_apps_metadata` functions) use a fresh connection per call (no shared pool) — safe to call from both async and sync (via `asyncio.run()`) contexts; job-tracking (`mule_docs_events` functions) use the shared pool initialised at startup
- Full pipeline (`app/graph/pipeline.py`): raml_agent + code_reader run in parallel → upsert master info to DB → merge docs → publish to Anypoint Exchange
- Incremental pipeline (`app/graph/webhook_pipeline.py`): deterministic worklist design — `app/agents/worklist_builder.py` fetches changed files AT THE COMMIT SHA (3 retries + backoff), re-parses flows, set-diffs old vs new master info via per-flow `content_hash` (sha256 of the flow element, added in `_parse_flows_from_xml`) → exact `{modified, removed, added}` journey lists. NO LLM classifier (classifier_agent/fallback_agent/consolidator files remain only for their helpers — do not re-wire them into the graph). `refresh_master_info` reuses the worklist's computed flows/journeys (fast path). Legacy master info without hashes falls back to file-level attribution
- FAIL-SAFE CONTRACT (added after a fetch failure wiped all docs): fetched files are the source of truth; if any changed file can't be fetched after retries, or parses to zero flows where flows existed, or the diff implies implausible mass removal (all journeys, or > max(2, half)), the worklist ABORTS → route to cleanup → END: no deletions, no DB upsert, no publish; errors recorded on the job; `/sync` is the manual retry. `refresh_master_info` legacy paths likewise abort rather than upsert partial state. NEVER change abort semantics to "continue with what we have"
- Section writing (`write_sections` in `section_updater_agent.py`): removed journeys deleted deterministically (no LLM); new+modified journeys documented in ONE batched LLM call per ≤5 journeys (`_BATCH_SECTION_SYSTEM_PROMPT`) — commit diffs sent once, per-journey relevant flow XML blocks only (never whole files), current section for modified, RAML contract for new endpoints, JSON response `{journey_id: section|"no_change"}`, per-entry validation + single-entry fallback
- ToC is NEVER LLM-generated: `app/agents/toc_builder.py:rebuild_toc()` rebuilds it deterministically from actual `## ` headers in both pipelines (merger post-step + write_sections/structural refresher)
- The final doc has NO "Data Types & Schemas" or "Notes & Gaps" sections (user removed them): the merger prompt forbids them and both pipelines strip them deterministically via `strip_sections(doc, BANNED_SECTIONS)` from `toc_builder.py` (merger post-step, `write_sections`, structural refresher — so legacy docs heal on any run); the structural refresher maintains only Examples + Downstream Systems & Integrations
- Endpoint URI params are ALWAYS normalized to RAML's `{param}` notation at extraction (`_normalize_uri_params` in `code_reader_agent.py`) — APIkit flow names spell them `(param)`, which would otherwise give one endpoint two identities and duplicate doc sections
- Scheduler/listener section headers are ALWAYS canonical `Scheduler:{flow name}` / `Listener:{flow name}` (the incremental pipeline's section-lookup key via `_journey_id_to_header`) — never left to the LLM: `canonicalize_journey_headers` (in `section_updater_agent.py`) rewrites any header containing the flow name to canonical form (longest flow names first; ambiguity = non-fatal error, never a guess) and runs in BOTH pipelines (merger post-step before `rebuild_toc` + start of `write_sections`, so legacy/annotated headers heal on any run)
- Section schema contract: every LLM-generated section is validated against `_REQUIRED_SUBSECTIONS` per journey type (endpoint: Description/Request/Response/Implementation; scheduler+listener: Description/Implementation) with one corrective re-ask (`_enforce_section_schema`); headers normalized via `_ensure_section_header`; the merger strips numbered `## 1. Foo` headers post-generation. New-journey sections include the endpoint's RAML contract slice (via `_gather_raml_contract`) even on code-only commits
- `GITHUB_DOC_BRANCH_NAME` env var controls which branch triggers the webhook pipeline (default: `main`)
- Non-fatal errors go into `PipelineState.errors` or `WebhookState.errors` — never crash the pipeline
- `publish_to_exchange` parameter has been removed from all endpoints and state — Exchange is always attempted when `asset_name` is provided; skip logic lives entirely in `anypoint_exchange_agent.py` (`if not asset_name`)
- LLM client (`llm/claude_client.py`) uses `streaming=True` and `timeout=900` to prevent Cloudflare 502s on large repos; the model comes from the `ANTHROPIC_MODEL` env var (default `claude-sonnet-4-6`), read at call time in `get_llm()` — never hardcode model IDs anywhere

## Configurable Path / Skip Constants

All path and skip constants in `app/agents/code_reader_agent.py` are driven by env vars (read at module load time). Do not hardcode path values — use the env vars:

| Env var | Default | Controls |
|---|---|---|
| `MULE_SRC_PATH` | `src/main/mule/` | Where to look for Mule XML flow files |
| `MULE_RESOURCES_PATH` | `src/main/resources/` | Base path for resolving DWL/resource references |
| `MULE_SKIP_PATHS` | `src/main/resources/env/` | Comma-separated folder prefixes — never read |
| `MULE_SKIP_FILES` | _(empty)_ | Comma-separated exact file paths — never read |
| `MULE_SKIP_EXTENSIONS` | `.ppk,.pem,.png,...` | Comma-separated extensions — never read |

`SKIP_PATHS` (list) and `SKIP_FILES` (set) are exported from `code_reader_agent.py` and imported by `diff_fetcher.py`. `services/github_client.py` reads `MULE_SKIP_PATHS` independently (no circular import).

## Storage

- `mule_apps_metadata` table (PostgreSQL/Supabase):
  - `app_name TEXT PRIMARY KEY`
  - `api_master_info JSONB` — flow/journey metadata
  - `raml_master_info JSONB` — RAML contract metadata
  - `updated_at TIMESTAMPTZ`
- NO DDL in application code (user's rule): both tables are a deployment prerequisite created by a DBA from `db/postgres.sql` / `db/sqlserver.sql`; the app account needs only read/write permissions. Never re-add table auto-creation
- Table names are env-configurable and optionally schema-qualified (`DB_APPS_METADATA_TABLE_WITH_SCHEMA`, `DB_DOCS_EVENTS_TABLE_WITH_SCHEMA` — Postgres defaults `mule_apps_metadata`/`mule_docs_events`, SQL Server defaults `dbo.mule_apps_metadata`/`dbo.mule_docs_events`). Deliberately UNVALIDATED — the value is interpolated into SQL as-is (`_table_from_env` in each backend); same trust tier as `DATABASE_URL` (whoever sets it already has full DB access), so validation would be security theater without closing any real gap. SQL Server has no hardcoded `dbo.` literal anywhere — the schema is part of the table-name value itself
- `mule_docs_events` table — job tracking. Includes `input_tokens`/`output_tokens`/`total_tokens` (BIGINT, nullable) — summed per job across all LLM calls via the ContextVar-based `UsageTracker` in `llm/claude_client.py` (started in `background_runners.py`, written by `update_job()`)
- DDL scripts for DBAs live in `db/` (`db/postgres.sql`); table/column names are part of the storage contract and stay identical across backends
- `final-doc.md` lives on disk at `docs/generated/{app_name}-{branch}-final-doc.md`
