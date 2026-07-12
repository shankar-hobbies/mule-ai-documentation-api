# Mule AI Documentation API

> Automatically generate, publish, and keep your MuleSoft API documentation up to date in Anypoint Exchange — powered by AI.

---

## What is this?

**Mule AI Documentation API** is a self-hosted service that reads your MuleSoft project directly from GitHub, understands both your **RAML contract** and your **actual XML flow implementations**, and generates a comprehensive API reference document — then publishes it straight to Anypoint Exchange, where your team already looks for API information.

That combination is the point: docs generated only from the spec describe what the API *promises*; this tool also reads what the code *does* — every flow, sub-flow, DataWeave transform, downstream system call, retry policy, and error handler — and documents the real behavior.

You do not need to know Python, AI, or anything about how this service works internally. You deploy it once, point it at your MuleSoft repositories, and it handles everything else.

Every time a developer pushes a change to main/master branch, the documentation updates automatically. The service parses your changed files, computes **exactly** which API endpoints/scheduled jobs were added, removed, or modified (deterministically — by code, not by AI guessing), and rewrites only those sections. A one-line commit costs cents, not a full regeneration.

**Quick answers to the questions you probably have:**

- **What do I need?** A GitHub repo, an Anypoint Platform account, an [Anthropic API key](https://console.anthropic.com/), and a  PostgreSQL or SQL Server database that your company use. Setup is copy-paste — see below.
- **Where does my code go?** From your GitHub (using your own token) to the Anthropic API (your own key) and to your own Exchange. There is no third-party vendor in between, no telemetry, nothing stored outside your infrastructure. Sensitive folders (`env/` configs), private keys, and any paths you configure are never read at all.
- **What does it cost to run?** Only your own Anthropic API usage. A full generation for a mid-size API costs well under a dollar; an incremental update typically costs a few cents. Every job records its exact token usage in your database so you always know.
- **What kinds of Mule apps work?** Standard Maven-layout apps with APIkit/HTTP endpoints, scheduler jobs, and event listeners (Anypoint MQ, JMS, SFTP, Kafka, etc.). Logic implemented in Java or scripting is documented at the orchestration level (the calls are documented; their internals aren't).
- **What if an incremental update ever goes wrong?** It's designed to fail safe — if source files can't be fetched or a change looks implausible, the run aborts and touches nothing. And `/generate-docs` rebuilds everything from scratch at any time, so the published doc is never more than one API call away from a clean state.

## How is this different from MuleSoft's built-in AI documentation?

Anypoint Exchange has an AI documentation feature (Agentforce). It solves a different, smaller problem:

| | Exchange AI docs (Agentforce) | **This project** |
|---|---|---|
| Reads | API specification only (RAML/OAS) | RAML Specification **and** implementation code (flows, DataWeave) |
| Documents | What the API promises | What the code actually does, reconciled with the contract |
| Updates | Manual, one-time, only for assets without docs | Automatic on every commit (webhook), plus on-demand full rebuilds |
| Requirements | Salesforce org with Agentforce enabled | Your own Anthropic API key and Postgres or MS SQL Server |
| Hosting | Salesforce-managed | Self-hosted, open source (MIT), You can run from your local too |

---

## What you get

- **Full documentation on demand** — Call one API endpoint and get a complete, structured API reference generated from your actual code and RAML spec.
- **Automatic incremental updates** — Push a commit to GitHub and the relevant documentation sections update themselves. No manual work.
- **Published to Anypoint Exchange** — Documentation lands in Exchange automatically, where your team and stakeholders already look for API information.
- **Covers every journey type** — HTTP endpoints, Scheduler jobs, and Event Listeners (Anypoint MQ, JMS, SFTP, Kafka, etc.) are all documented.
- **Reads your real code** — Documentation is generated from your actual XML flows and DataWeave transforms, not just from the RAML spec. What the code does is what gets documented.
- **Your code stays private** — The tool reads files from GitHub using your own token. Nothing is stored, logged, or sent anywhere except to the AI model for generation and then to your own Exchange. Sensitive folders (like your `env/` config directory) are never read.
- **Supports multiple MuleSoft repos** — One deployed instance of this service handles all your MuleSoft applications.

---

## How it works

### Full generation (`/generate-docs`)

Trigger this once per application, or any time you want to regenerate documentation from scratch.

```
GitHub repo
    │
    ├── RAML files ──────────────────────────────────────┐
    │   (src/main/resources/api/)                         ├─► AI merges both
    └── XML flows + DataWeave ───────────────────────────┘       │
        (src/main/mule/ + src/main/resources/)                   ▼
                                                         final-doc.md
                                                                  │
                                                                  ▼
                                                       Anypoint Exchange
```

### Incremental updates (`/webhook/github`)

Runs automatically every time a commit is pushed (or a PR is merged) to your target branch.

```
Commit pushed to GitHub
         │
         ▼
   Fetch changed files
         │
         ▼
   Classify which API journeys are affected
         │
         ▼
   Regenerate only the affected sections
         │
         ▼
   Update Anypoint Exchange
```

Both pipelines run as background jobs — your GitHub webhook receives an instant `202 Accepted` response, and the work happens asynchronously.

---

## Prerequisites

Before you start, make sure you have access to the following. All of these have free tiers.

| What you need | Why | Free tier? |
|---|---|---|
| GitHub account | Your MuleSoft repos live here | Yes |
| Anypoint Platform account | Documentation is published to Exchange here | Yes (30-day trial or Anypoint Platform account) |
| [Anthropic API key](https://console.anthropic.com/) | Powers the AI documentation generation | Yes ($5 free credits) |
| A database — [Supabase](https://supabase.com/) PostgreSQL **or** SQL Server (e.g. [Azure SQL](https://azure.microsoft.com/products/azure-sql/database/)) | Stores job history and API metadata | Yes (both) |
| Somewhere to run the service | Your own machine, a company server/VM, Azure, AWS, or a free PaaS (e.g. [Render](https://render.com/)) | Yes (several options) |

> **Note:** You can also run this locally for testing. The `/generate-docs` and `/sync` endpoints work locally. The `/webhook/github` endpoint requires a publicly accessible URL, so you would need a tunneling tool like [ngrok](https://ngrok.com/) for that.

---

## Setup — Step by Step

### Step 1: Create your database

The service supports **PostgreSQL** (default) and **SQL Server**. Pick one — the tables and columns are identical in both.

**Option A — PostgreSQL (Supabase):**

1. Create a new project at [supabase.com](https://supabase.com/).
2. Go to **SQL Editor** and run the following to create the two required tables (also available as [`db/postgres.sql`](db/postgres.sql) in this repo — hand that file to your DBA if you don't manage the database yourself). **Both tables are a prerequisite**: the application never executes DDL, so they must exist before the first run, and the app's database account only needs read/write permissions:

```sql
-- Tracks all documentation jobs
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

-- Stores API and RAML metadata per application
CREATE TABLE IF NOT EXISTS mule_apps_metadata (
    app_name         TEXT PRIMARY KEY,
    api_master_info  JSONB,
    raml_master_info JSONB,
    updated_at       TIMESTAMPTZ DEFAULT NOW()
);
```

Table names are defaults, not requirements — if your DBA prefers different names or a different schema, create the tables accordingly and set `DB_APPS_METADATA_TABLE_WITH_SCHEMA` / `DB_DOCS_EVENTS_TABLE_WITH_SCHEMA` (see the env vars table below), e.g. `integration.mule_docs_events`.

3. Go to **Project Settings → Database** and copy the **Connection string** (URI format). This is your `DATABASE_URL`. Leave `DB_TYPE` unset (or set `DB_TYPE=postgres`).

**Option B — SQL Server (Azure SQL Database or on-prem):**

1. In your database (Azure portal query editor, SSMS, or Azure Data Studio), run the following to create the two required tables (also available as [`db/sqlserver.sql`](db/sqlserver.sql) in this repo — hand that file to your DBA if you don't manage the database yourself). **Both tables are a prerequisite**: the application never executes DDL, so they must exist before the first run, and the app's database account only needs read/write permissions:

```sql
-- Tracks all documentation jobs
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
IF OBJECT_ID(N'dbo.mule_apps_metadata', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.mule_apps_metadata (
        app_name         NVARCHAR(255) PRIMARY KEY,
        api_master_info  NVARCHAR(MAX) NULL,
        raml_master_info NVARCHAR(MAX) NULL,
        updated_at       DATETIMEOFFSET DEFAULT SYSDATETIMEOFFSET()
    );
END;
```

Table names (schema-qualified, `dbo` by default) are defaults, not requirements — if your DBA prefers different names or a different schema, create the tables accordingly and set `DB_APPS_METADATA_TABLE_WITH_SCHEMA` / `DB_DOCS_EVENTS_TABLE_WITH_SCHEMA` (see the env vars table below), e.g. `integration.mule_docs_events`.

2. Set `DB_TYPE=sqlserver` and set `DATABASE_URL` to a full ODBC connection string:
   ```
   DRIVER={ODBC Driver 18 for SQL Server};SERVER=tcp:yourserver.database.windows.net,1433;DATABASE=yourdb;UID=youruser;PWD=yourpassword;Encrypt=yes;TrustServerCertificate=no;Connection Timeout=30
   ```
3. For Azure SQL: make sure SQL authentication is enabled and your host's IP is allowed (Azure portal → SQL server → **Networking** → firewall rules).
4. The SQL Server backend needs two extras the Postgres backend doesn't:
   - Python packages: install with `uv sync --extra sqlserver`
   - The **Microsoft ODBC Driver 18** installed on the machine that runs the service — on macOS: `brew tap microsoft/mssql-release && brew trust microsoft/mssql-release && HOMEBREW_ACCEPT_EULA=Y brew install msodbcsql18`. Windows and Linux installers are on [Microsoft's download page](https://learn.microsoft.com/sql/connect/odbc/download-odbc-driver-for-sql-server).

---

### Step 2: Gather your API keys

**GitHub Personal Access Token**

The recommended option is a **fine-grained token** — it limits the blast radius if the token ever leaks, because it can only *read* the specific repos you choose:

1. Go to GitHub → **Settings** → **Developer settings** → **Personal access tokens** → **Fine-grained tokens** → **Generate new token**.
2. Under **Repository access**, select **Only select repositories** and pick your MuleSoft repos.
3. Under **Permissions → Repository permissions**, set **Contents** to **Read-only**. Leave everything else at "No access".
4. Save the token. This is your `GITHUB_TOKEN`.

Alternatively, a classic token with the `repo` scope also works (**Tokens (classic)** → **Generate new token**), but note that it grants read/write access to *all* your repositories — prefer fine-grained.

**Anthropic API Key**
1. Go to [console.anthropic.com](https://console.anthropic.com/).
2. Create a new API key. This is your `ANTHROPIC_API_KEY`.

**Anypoint Platform credentials**
- `ANYPOINT_USERNAME` — your Anypoint Platform login email.
- `ANYPOINT_PASSWORD` — your Anypoint Platform password.
- `ANYPOINT_ORG_ID` — your organization ID. Find it in Anypoint Platform under **Access Management → Organization → Organization ID**.

**Choose your own API credentials**

This service protects its own endpoints with a simple username/password (sent as HTTP headers). You choose these values yourself:
- `API_USERNAME` — any username you want (e.g. `mule-doc-user`)
- `API_PASSWORD` — a strong, randomly generated password (e.g. `openssl rand -hex 16`)

These are **required** — the service rejects every request with `503` until both are set. Anyone who knows these credentials can trigger documentation jobs that call the AI model using **your** Anthropic API key, so treat them like any other secret.

**Webhook secret**

Generate a random secret string to secure the GitHub webhook connection:
```bash
# On Mac/Linux:
openssl rand -hex 32
```
Save this as `GITHUB_WEBHOOK_SECRET`. This is also **required** — the webhook endpoint rejects all events with `503` until it is set, so that an unconfigured deployment can never be triggered by forged webhook calls.

---

### Step 3: Run or deploy the service

Run it anywhere Python 3.11+ runs — your own machine, a company server or VM, Azure, AWS, or a free PaaS. Every host needs the same four things:

1. The code: fork or clone this repository.
2. Dependencies: `pip install uv && uv sync` (add `--extra sqlserver` if using SQL Server).
3. The environment variables from `.example.environment.configs` — via a `.env` file next to the code, or your platform's environment-variable settings.
4. The start command: `uvicorn main:app --host 0.0.0.0 --port 8000` (or your platform's assigned port).

A **public HTTPS URL is only needed for the GitHub webhook** (automatic incremental updates). `/generate-docs` and `/sync` work fine from a private machine.

Common setups:

- **Locally** — see [Running Locally](#running-locally). Fine as a permanent setup if you trigger documentation manually.
- **Your own server or cloud VM** (Azure, AWS, on-prem) — set the env vars, run uvicorn, and put it behind HTTPS (see [Security & Privacy](#security--privacy)).
- **A PaaS** (e.g. Render's free tier) — create a web service from your fork with the build/start commands above and set the env vars in the platform's dashboard.

> **Note for SQL Server users:** the host must allow installing the Microsoft ODBC Driver 18 (Step 1, Option B). Any laptop, server, or VM qualifies; some PaaS free tiers don't allow system packages — use PostgreSQL on those.

Once the service is running, note its public URL — you'll need it for the webhook.

---

### Step 4: Configure GitHub webhook

Do this for **each MuleSoft repository** you want automated documentation for.

1. Go to your MuleSoft GitHub repository → **Settings** → **Webhooks** → **Add webhook**.
2. Fill in:
   - **Payload URL:** `https://<your-service-url>/webhook/github`
   - **Content type:** `application/json`
   - **Secret:** the value you generated for `GITHUB_WEBHOOK_SECRET`
   - **Which events?** Select **Let me select individual events**, then check:
     - `Pushes`
     - `Pull requests`
3. Click **Add webhook**. GitHub will send a `ping` event — the service will respond with `pong`.

By default, the webhook only reacts to pushes/merges to the `main` branch. To change this, set `GITHUB_DOC_BRANCH_NAME` to your target branch name.

---

### Step 5: Generate your first documentation

Call the `/generate-docs` endpoint for each MuleSoft application you want to document. You can use any HTTP client (Postman, curl, etc.).

```bash
curl -X POST "https://<your-service-url>/generate-docs" \
  -H "X-Username: your_api_username" \
  -H "X-Password: your_api_password" \
  -G \
  --data-urlencode "app_name=your-mulesoft-repo-name" \
  --data-urlencode "branch=main" \
  --data-urlencode "asset_name=your-exchange-asset-id"
```

- `app_name` — the exact GitHub repository name (e.g. `order-api`)
- `branch` — the branch to read from (e.g. `main`)
- `asset_name` — the asset ID in Anypoint Exchange where the documentation will be published

The response contains a `job_id`. Check the status with:

```bash
curl "https://<your-service-url>/jobs/{job_id}" \
  -H "X-Username: your_api_username" \
  -H "X-Password: your_api_password"
```

Once status is `completed`, check your Anypoint Exchange — the documentation is live.

From this point on, every commit merged to your target branch automatically updates the documentation.

---

## API Reference

All endpoints except `/webhook/github` require authentication via HTTP headers:

```
X-Username: your_api_username
X-Password: your_api_password
```

| Method | Endpoint | Auth | Description |
|---|---|---|---|
| `POST` | `/generate-docs` | Required | Generate full documentation for a MuleSoft app and publish to Exchange |
| `POST` | `/webhook/github` | HMAC signature | Receives GitHub push/PR events and triggers incremental documentation updates |
| `POST` | `/sync` | Required | Manually trigger incremental update for a specific commit (useful for testing) |
| `GET` | `/ping` | Required | Health check — returns `{"status": "ok"}` |
| `GET` | `/jobs/{job_id}` | Required | Get the status of a specific job, including AI token usage (`input_tokens`, `output_tokens`, `total_tokens`) |
| `GET` | `/jobs/latest` | Required | Get the status of the most recent job |

### `/generate-docs` query parameters

| Parameter | Required | Description |
|---|---|---|
| `app_name` | Yes | GitHub repository name (must match exactly, case-sensitive) |
| `branch` | Yes | Branch to read from |
| `asset_name` | Yes | Anypoint Exchange asset ID to publish documentation to |

### `/sync` query parameters

| Parameter | Required | Description |
|---|---|---|
| `app_name` | Yes | GitHub repository name |
| `branch` | Yes | Branch name |
| `commit_sha` | Yes | Full commit SHA to process diffs from |
| `asset_name` | Yes | Anypoint Exchange asset ID |

---

## Environment Variables

Copy `.example.environment.configs` and rename it `.env` (for local use), or set the values as environment variables in your hosting platform's settings.

### Required

| Variable | Description |
|---|---|
| `GITHUB_TOKEN` | GitHub Personal Access Token — fine-grained with read-only Contents permission recommended (classic `repo` scope also works) |
| `GITHUB_OWNER` | GitHub username or organization name that owns your MuleSoft repos |
| `GITHUB_WEBHOOK_SECRET` | Secret string used to verify that webhook calls genuinely come from GitHub |
| `ANTHROPIC_API_KEY` | API key from [console.anthropic.com](https://console.anthropic.com/) |
| `DATABASE_URL` | Postgres URI (`DB_TYPE=postgres`) or full ODBC connection string (`DB_TYPE=sqlserver`) — see Step 1 |
| `ANYPOINT_USERNAME` | Your Anypoint Platform login email |
| `ANYPOINT_PASSWORD` | Your Anypoint Platform password |
| `ANYPOINT_ORG_ID` | Your Anypoint organization ID (found in Access Management) |
| `API_USERNAME` | Username to protect this service's own API endpoints (you choose this) |
| `API_PASSWORD` | Password to protect this service's own API endpoints (you choose this) |

### Optional

| Variable | Default | Description |
|---|---|---|
| `ANTHROPIC_MODEL` | `claude-sonnet-4-6` | Claude model used for generation — e.g. `claude-opus-4-8` (most capable, higher cost) or `claude-haiku-4-5` (cheapest, may reduce quality) |
| `DB_TYPE` | `postgres` | Database backend: `postgres` or `sqlserver` |
| `DB_APPS_METADATA_TABLE_WITH_SCHEMA` | `mule_apps_metadata` (Postgres) / `dbo.mule_apps_metadata` (SQL Server) | Table for API/RAML master info — optionally schema-qualified (e.g. `integration.mule_apps_metadata`); set only if your DBA used a different name or schema |
| `DB_DOCS_EVENTS_TABLE_WITH_SCHEMA` | `mule_docs_events` (Postgres) / `dbo.mule_docs_events` (SQL Server) | Table for job tracking — optionally schema-qualified; set only if your DBA used a different name or schema |
| `GITHUB_DOC_BRANCH_NAME` | `main` | Only webhook events for this branch will trigger documentation updates |
| `MULE_SRC_PATH` | `src/main/mule/` | Path where your MuleSoft XML flow files live |
| `MULE_RESOURCES_PATH` | `src/main/resources/` | Base path for resolving DataWeave and resource references |
| `MULE_SKIP_PATHS` | `src/main/resources/env/` | Comma-separated folder paths the tool will never read. Add any folders containing sensitive config files |
| `MULE_SKIP_FILES` | _(empty)_ | Comma-separated specific file paths to exclude — e.g. `src/main/mule/common-config.xml` if yours holds sensitive config rather than flows |
| `MULE_SKIP_EXTENSIONS` | `.ppk,.pem,.png,.jpg,.jpeg,.jar,.zip,.class` | Comma-separated file extensions to never read |
| `MULE_LISTENER_CONNECTORS` | `anypoint-mq,jms,sftp,ftp,file,db,kafka,sfdc` | Connector namespace fragments that identify event listener flows |

---

## Your MuleSoft Project Structure

This tool expects a standard MuleSoft Maven project layout. If your project was created with Anypoint Studio or the MuleSoft Maven archetype, it will work as-is.

```
your-mulesoft-repo/
├── src/
│   └── main/
│       ├── mule/                        ← XML flow files (read and documented)
│       │   ├── api.xml
│       │   ├── order-flow.xml
│       │   └── ...
│       └── resources/
│           ├── api/                     ← RAML specification files (read and documented)
│           │   ├── api.raml             ← Entry point (must exist)
│           │   ├── types/
│           │   └── ...
│           ├── dwl/                     ← DataWeave transforms (read for context)
│           ├── env/                     ← NEVER READ (skipped by default)
│           │   ├── dev.yaml
│           │   └── prod.yaml
│           └── ...
```

**The RAML entry point must be at:** `src/main/resources/api/api.raml`

If your project uses a different RAML entry point or a different folder for XML flows, see the [Customization](#customization) section.

---

## Security & Privacy

Your source code is sensitive. Here is exactly what this tool does and does not do with it.

**What is read:**
- RAML files under `src/main/resources/api/` — to understand the API contract
- XML flow files under `src/main/mule/` — to understand the implementation
- DataWeave `.dwl` files referenced from flows — to understand data transformations

**What is never read (by default):**
- The `src/main/resources/env/` folder — this is where MuleSoft developers put environment-specific config files (dev.yaml, prod.yaml, etc.) containing database URLs, passwords, and other secrets. This folder is skipped unconditionally.
- Any file with extension `.ppk` or `.pem` — private keys and certificates.
- Binary files (`.jar`, `.png`, `.zip`, `.class`, etc.) — not relevant to documentation.

**What happens to your code:**
- File contents are fetched from GitHub using your own `GITHUB_TOKEN` — no third party has access.
- File contents are sent to Anthropic (Claude) for AI processing. Anthropic's data handling policies apply. If you are on the Anthropic API (not Claude.ai), your data is not used for model training by default.
- Nothing is stored on disk permanently. Generated `final-doc.md` files are cleaned up after Exchange publishing.
- No file contents are stored in the database — only metadata (flow names, endpoint paths, journey IDs).

**Webhook security:**
- Every request to `/webhook/github` is verified with HMAC-SHA256 using your `GITHUB_WEBHOOK_SECRET`. Requests without a valid signature are rejected with `401 Unauthorized`.
- If `GITHUB_WEBHOOK_SECRET` is not configured, the webhook rejects **all** events with `503` rather than accepting them unverified.

**Hardening notes for your deployment:**
- **HTTPS only.** API credentials travel in HTTP headers, so only deploy behind HTTPS. PaaS hosts typically provide this automatically; on your own server or VM, put the service behind a TLS-terminating proxy (nginx, Caddy, or a cloud load balancer). Never call the service over plain `http://` across a network.
- **Auth fails closed.** If `API_USERNAME`/`API_PASSWORD` are not set, every endpoint returns `503` instead of running unauthenticated.
- **Watch your AI spend.** Every accepted job calls the Anthropic API on your key. Use strong credentials, and set a monthly spend limit in the Anthropic console as a backstop.
- **Only point it at repos you trust.** Documentation is generated from repository content. A malicious repo could embed instructions in code comments or RAML descriptions that steer the AI's output ("prompt injection"), shaping what gets published to your Exchange portal.

---

## Customization

### Different env folder name

If your project stores sensitive configs in a different folder (e.g. `src/main/resources/config/`):

```
MULE_SKIP_PATHS=src/main/resources/config/
```

To skip multiple folders:

```
MULE_SKIP_PATHS=src/main/resources/env/,src/main/resources/config/,src/main/resources/secrets/
```

### Exclude specific files

To exclude individual files from being read (e.g. a temporary RAML file):

```
MULE_SKIP_FILES=src/main/resources/api/temp.raml,src/main/mule/scratch.xml
```

Leave empty (or omit) to exclude nothing.

A common case: some teams keep only global connector configuration (hosts, credentials, secure-property placeholders) in `common-config.xml`, while others write documentable flows there. The tool reads it by default — if yours contains sensitive config instead of flows, exclude it explicitly:

```
MULE_SKIP_FILES=src/main/mule/common-config.xml
```

### Non-standard project layout

If your XML flows are not in `src/main/mule/`:

```
MULE_SRC_PATH=src/main/app/
```

### Event listener connectors

By default, the tool recognises these connectors as event listeners (non-HTTP triggers): `anypoint-mq`, `jms`, `sftp`, `ftp`, `file`, `db`, `kafka`, `sfdc`.

To add more, extend the list:

```
MULE_LISTENER_CONNECTORS=anypoint-mq,jms,sftp,ftp,file,db,kafka,sfdc,sqs,azure-service-bus
```

---

## Running Locally

If you want to run this service on your own machine — for testing, or as your permanent setup:

**Requirements:** Python 3.11 or newer.

```bash
# Clone the repo
git clone https://github.com/shankar-hobbies/mule-ai-documentation-api.git
cd mule-ai-documentation-api

# Install uv (Python package manager, fast)
pip install uv

# Install dependencies
uv sync

# Copy and fill in the example config
cp .example.environment.configs .env
# Edit .env and fill in your values

# Start the server
uv run uvicorn main:app --reload
```

The API will be available at `http://localhost:8000`.

You can test `/generate-docs` and `/sync` locally with no issues. The `/webhook/github` endpoint requires a publicly accessible URL. Use [ngrok](https://ngrok.com/) to expose your local server:

```bash
ngrok http 8000
# Use the https://xxxx.ngrok.io URL as your GitHub webhook Payload URL
```

The interactive API docs (Swagger UI) are available at `http://localhost:8000/docs` when running locally.

---

## Troubleshooting

**GitHub returns 401 Unauthorized**
Your `GITHUB_TOKEN` is missing, expired, or lacks permissions. Generate a new classic token with the `repo` scope checked.

**GitHub returns 404 on a repository**
The `app_name` you passed to `/generate-docs` must exactly match your GitHub repository name (case-sensitive). Also verify that `GITHUB_OWNER` is the correct GitHub username or organisation name.

**Documentation generation takes a long time**
This is expected for large MuleSoft projects. The AI model needs to process all your XML flows. The service uses streaming to avoid timeouts — it will complete as long as the service stays running. Note that free PaaS tiers may spin down after inactivity; re-trigger the job if needed.

**Anypoint Exchange publish fails with 4xx**
The `asset_name` must match the asset ID that already exists in your Exchange organization. The asset must be of type `rest-api` or `http-api`. Check that `ANYPOINT_ORG_ID` matches the organization where the asset lives.

**Webhook events are being ignored**
Check that:
1. The webhook is configured with both `Pushes` and `Pull requests` event types.
2. The `GITHUB_WEBHOOK_SECRET` in your environment exactly matches the secret you entered in GitHub.
3. The branch being pushed to matches `GITHUB_DOC_BRANCH_NAME` (default: `main`).

**`mule_docs_events` table not found on startup**
This table must be created manually in Supabase before starting the service. Run the SQL from [Step 1](#step-1-create-your-database-supabase).

---

## Tech Stack

You do not need to understand or know any of this to use the service. It is listed here for developers who are curious.

- **FastAPI** — Python web framework for the API endpoints
- **LangGraph** — orchestrates the multi-step AI pipeline (parallel RAML + code reading, incremental diffs)
- **Claude (Anthropic)** — AI model that reads MuleSoft flows and generates the documentation
- **asyncpg** — PostgreSQL driver for async database access (`DB_TYPE=postgres`)
- **aioodbc** — SQL Server / Azure SQL driver for async database access (`DB_TYPE=sqlserver`, optional extra)
- **Supabase** — managed PostgreSQL hosting (or any Postgres / SQL Server instance)
- **httpx** — async HTTP client for GitHub API and Anypoint API calls

### Database backend

The service ships with two interchangeable database backends, selected by the `DB_TYPE` env var:

- **PostgreSQL** (`DB_TYPE=postgres`, default) — `app/services/storage/postgres.py`, via asyncpg
- **SQL Server** (`DB_TYPE=sqlserver`) — `app/services/storage/sqlserver.py`, via aioodbc (tested against Azure SQL Database)

All database-specific code lives in exactly one file per backend. The rest of the application only calls the backend-agnostic functions re-exported by `app/services/storage/__init__.py` (the storage contract, documented in that file). Table and column names are identical across backends — the DDL scripts for your DBA live in `db/` (`db/postgres.sql`, `db/sqlserver.sql`). Other databases (e.g. Snowflake) can be added the same way: implement the same functions in a new module and add a branch to the switchboard. If you only use one database, you can delete the backend file you don't need.

---

## Contributing

Contributions are welcome. If you are a MuleSoft developer and something does not work the way you expect — please open an issue.

---

## License

MIT
