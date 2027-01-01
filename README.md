# Todos — AWS Three-Tier Web App

A small **shared todo list** (add, list, toggle complete, delete) rebuilt from an earlier FastAPI/Vite "notes" demo and deployed as a classic **three-tier, highly available AWS architecture**: a React SPA behind an HTTPS public ALB, nginx on EC2, a FastAPI API behind an internal ALB on private EC2, and a private Amazon RDS for MariaDB database. Credentials are served from AWS Secrets Manager through a VPC endpoint and refreshed automatically when RDS rotates them.

It is a portfolio/blog learning project: everything is intentionally explicit so the whole request path, credential flow, and failure/recovery behavior can be understood end to end.

- **Agent-facing design source of truth:** [`DESIGN.md`](./DESIGN.md) — architecture, API contract, retry/secret logic, UI design system, and runbook details. If the code and this README ever disagree, `DESIGN.md` and the code win.
- **Architecture brief (interview-ready):** [`ARCHITECTURE.md`](./ARCHITECTURE.md) — diagram, request/credential flows, cost inventory & estimate, solution-architect characteristics, trade-offs, and talking points.
- **Repository rules for contributors/agents:** [`AGENTS.md`](./AGENTS.md).

## Stack

| Tier | Technology |
|---|---|
| Frontend | React 19, Vite 8, TypeScript ~6, Tailwind CSS v4, Vitest 5 + Testing Library |
| Backend | FastAPI, SQLAlchemy 2.1 (sync), PyMySQL, Pydantic 2.14, boto3, Uvicorn |
| Database | Amazon RDS for MariaDB (Single-AZ, private subnets) |
| AWS | Route 53 (public + private hosted zones), Application Load Balancer (public + internal), EC2 Auto Scaling, IAM instance profiles + IMDSv2, Secrets Manager + interface VPC endpoint |

## Features

- **Add** a todo (`1–255` characters after trimming whitespace).
- **List** all todos, newest first.
- **Toggle complete** (true/false).
- **Delete** a todo.
- Footer status indicator showing API and database connectivity (`/api/health`), with accessible text labels.
- Credential caching, single-flight refresh, and automatic recovery when the RDS-managed secret rotates.

### Non-goals

- No authentication or accounts — anyone with the URL can read and modify the shared list.
- No editing an existing title, no filter tabs, no tags, no priority, no due dates.
- No multiple lists, no pagination, no search.
- No dark theme (the UI is light-only).

## Architecture

### Topology

```text
                                   Browser
                                      │  https://todos.example.com  (placeholder)
                                      ▼
                    Route 53 public hosted zone: example.com
                      alias record: todos.example.com → public ALB
                                      │
                                      ▼
          Public ALB  (internet-facing, public subnets, ≥2 AZs, ACM cert, TLS 1.2+)
            :443 HTTPS /*  ──▶  web target group :80   (health: GET / → 200)
            :80  HTTP      ──▶  301 redirect to HTTPS
                                      │
                 ┌────────────────────┴────────────────────┐
                 ▼ web subnet AZ-a                          ▼ web subnet AZ-b
        Web ASG: EC2 nginx :80                       Web ASG: EC2 nginx :80
        static React build (SPA fallback)            static React build (SPA fallback)
        location /api/ ──▶ http://app.internal       location /api/ ──▶ http://app.internal
                 │  plain HTTP inside the VPC (deliberate)
                 └────────────────────┬────────────────────┘
                                      ▼
                  Route 53 private hosted zone: internal  (associated with VPC)
                    app.internal  ── alias A ──▶  Internal ALB :80  (scheme: internal)
                                      │
                 ┌────────────────────┴────────────────────┐
                 ▼ private app subnet AZ-a                  ▼ private app subnet AZ-b
        App ASG: EC2 Uvicorn :8000, 1 worker         App ASG: EC2 Uvicorn :8000, 1 worker
        FastAPI behind internal ALB                  FastAPI behind internal ALB
        (IAM instance profile, IMDSv2)               (IAM instance profile, IMDSv2)
                 │ :3306 (no TLS)                             │ :443 GetSecretValue
                 ▼                                             ▼
        RDS MariaDB  (Single-AZ, private data       Secrets Manager interface VPC endpoint
        subnets, no public access, DB "todos")      (private app subnets, private DNS)
                                                              │
                                                              ▼
                                                    AWS Secrets Manager
                                                    RDS-managed master secret
                                                    7-day automatic rotation
                                                    encrypted with aws/secretsmanager
```

**VPC layout:** two AZs. Public subnets hold the public ALB and web ASG; private app subnets hold the internal ALB and app ASG; private data subnets hold RDS. VPC DNS support and DNS hostnames are enabled.

### Request flow

1. **Browser → public ALB.** DNS resolves `todos.example.com` through a Route 53 alias record to the public ALB on HTTPS `:443`. HTTP `:80` returns a `301` redirect to HTTPS.
2. **Public ALB → web tier.** The ALB forwards to the web target group on nginx `:80` in the public subnets.
3. **nginx → `app.internal`.** For `/api/` requests, nginx re-resolves `app.internal` at request time using the Route 53 private zone `internal` (`resolver 169.254.169.253`) and proxies over plain HTTP to the internal ALB.
4. **Internal ALB → app tier.** The internal ALB forwards to the app target group on Uvicorn `:8000` in the private app subnets.
5. **App → RDS / Secrets Manager.** FastAPI connects to RDS MariaDB on `:3306`, and during a credential refresh calls the Secrets Manager interface VPC endpoint on `:443`, which uses private DNS to reach Secrets Manager.

Why this shape:

- **The browser stays same-origin.** It only ever talks to `https://todos.example.com`; the API is served under `/api/*` by the same origin, so there is **no CORS** middleware and no API base URL to configure.
- **Web → app is plain HTTP inside the VPC.** TLS terminates at the public ALB; the hop from nginx to the internal ALB stays on the private network (a deliberate simplification).
- **The app tier has no internet path.** It reaches RDS and Secrets Manager (via the VPC endpoint) over private networking only, and rotates its credentials through the instance profile on IMDSv2.

### Credential rotation and retry

The RDS-managed secret rotates automatically every 7 days. The backend handles this without restarting and without replaying writes:

- **TTL cache + single-flight refresh.** Credentials are cached in memory for `DB_SECRET_CACHE_TTL_SECONDS` (default `3600`). On expiry, one thread performs the `GetSecretValue` call under a refresh lock while other threads keep using the cache; waiters re-check freshness after acquiring the lock, so one AWS call serves everyone.
- **Reactive refresh on `1045`.** When a new MySQL connection fails with `OperationalError` errno `1045` (access denied — the old password was rotated), the connection creator calls `refresh_if_version(observed_version)`. If another thread already refreshed (cache version is newer), the cached credentials are returned with **no** AWS call; otherwise a forced refresh fetches the new password.
- **Bounded connection retries.** The creator makes up to **3 attempts** total with 0.25s then 0.5s backoff:
  - `1045` — refresh credentials once, then retry; a second `1045` raises.
  - `2003`, `2006`, `2013` — transient connection errors; back off and retry with the same cached credentials.
  - Everything else (`1044`, `1049`, `1040`, `InterfaceError`, …) raises immediately.
- **Botocore retries.** The Secrets Manager client is configured with `total_max_attempts=3` (standard mode), so AWS API-level retries are owned by botocore; the application adds no extra AWS retry loop.
- **Safe for writes.** All retries happen inside the SQLAlchemy connection creator, **before** a connection is handed to a route and before any SQL is sent. `POST`/`PATCH`/`DELETE` therefore cannot be applied twice by a retry; there is no request-level replay. A connection dropped mid-request is not retried for writes — the next request recovers via `pool_pre_ping` and the creator.
- **Stale fallback only for transient AWS failures.** On throttling, 5xx/`InternalServiceError`, or botocore network/timeout errors during a normal (non-forced) refresh, the provider logs a warning and keeps serving cached credentials for a **30s cooldown** (without extending the cache TTL), then retries AWS. Fatal errors (`AccessDenied`, `ResourceNotFound`, malformed/invalid secret, missing credentials, etc.) fail fast with a `CredentialError`, and a forced refresh never falls back to stale credentials. Persistent failures surface as `503 {"detail":"Service unavailable"}`.

## Repository layout

```text
aws-three-tier-web/
├── README.md                 # This guide (human-facing)
├── DESIGN.md                 # Agent-facing design source of truth
├── AGENTS.md                 # Repository rules for agents/contributors
├── backend/
│   ├── pyproject.toml        # uv project, deps, pytest config
│   ├── uv.lock
│   ├── .env.example          # Environment variable reference (no real values)
│   ├── boto_demo.py          # Unrelated scratch script — not used by the app
│   ├── src/backend/
│   │   ├── config.py         # Frozen Settings from env
│   │   ├── secrets.py        # Secrets Manager credential provider (TTL, single-flight, fallback)
│   │   ├── models.py         # SQLAlchemy Base + Todo model
│   │   ├── schemas.py        # Pydantic request/response schemas
│   │   ├── db.py             # Engine builder + connection-creator retry loop
│   │   ├── app.py            # FastAPI app factory, routes, middleware, error handlers
│   │   └── init_db.py        # One-off schema bootstrap (python -m backend.init_db)
│   └── tests/                # pytest: api, health, secrets, retry, init_db, config
└── frontend/
    ├── package.json          # Scripts + deps (dev/build/lint/preview/test/test:watch)
    ├── vite.config.ts        # React + Tailwind plugins, /api dev proxy, Vitest config
    ├── index.html
    ├── public/favicon.svg
    └── src/
        ├── main.tsx
        ├── index.css         # Tailwind v4 CSS-first @theme tokens
        ├── App.tsx           # Page state, loading/mutation/health handling
        ├── api.ts            # Types, ApiError, apiFetch, endpoint helpers
        ├── components/       # AddTodoForm, TodoItem, StatusFooter
        ├── test/setup.ts     # jest-dom setup
        └── App.test.tsx      # Vitest + Testing Library tests
```

## Local development

### Prerequisites

- **Backend:** [`uv`](https://docs.astral.sh/uv/) and **Python ≥ 3.12**.
- **Frontend:** **Node 20+** (developed on Node 24) and npm.

### Backend

```bash
cd backend
uv sync
```

`backend/.env.example` is a reference only — copy it to `.env` if you like, but **uvicorn does not read `.env` automatically**: either pass `--env-file .env` to uvicorn or export the variables in your shell.

Run against a local SQLite file (no database server needed):

```bash
# 1. Create the todos table (idempotent)
DATABASE_URL=sqlite:///./dev.db uv run python -m backend.init_db

# 2. Start the API with auto-reload
DATABASE_URL=sqlite:///./dev.db uv run uvicorn backend.app:app --reload --port 8000
```

Or point at a local MariaDB/MySQL instance:

```bash
DATABASE_URL=mysql+pymysql://user:password@127.0.0.1:3306/todos uv run python -m backend.init_db
DATABASE_URL=mysql+pymysql://user:password@127.0.0.1:3306/todos uv run uvicorn backend.app:app --reload --port 8000
```

Notes:

- `dev.db` (and any `*.db`) is gitignored.
- Importing `backend.app` needs **no** environment variables (settings are resolved lazily at startup). Starting the app requires either `DB_SECRET_ARN` or `DATABASE_URL`; if neither is set, startup raises `RuntimeError`. Secret mode (`DB_SECRET_ARN`) takes precedence over `DATABASE_URL`.
- Secret mode needs real AWS and database access, so local development and tests use URL mode (SQLite).
- `backend/boto_demo.py` is an unrelated scratch script that uses a local `app-dev` AWS profile. The app never imports it; do not copy its profile or credentials into application code.

### Frontend

```bash
cd frontend
npm install
npm run dev
```

Open <http://localhost:5173>. The Vite dev server proxies `/api` to `http://127.0.0.1:8000`, so run the backend on port 8000 as shown above. See [`frontend/README.md`](./frontend/README.md) for frontend details.

## Configuration

All backend settings come from environment variables (read via `Settings.from_env()`):

| Variable | Required | Default | Meaning |
|---|---|---|---|
| `DB_SECRET_ARN` | Secret mode | — | ARN of the RDS-managed Secrets Manager secret. When set, selects Secrets Manager mode and **takes precedence** over `DATABASE_URL`. |
| `DATABASE_URL` | URL mode | — | SQLAlchemy URL used when `DB_SECRET_ARN` is unset. Local options: `sqlite:///./dev.db` or `mysql+pymysql://user:password@127.0.0.1:3306/todos`. |
| `DB_HOST` | Secret mode when the secret has no `host` | — | RDS endpoint hostname (without port) used as a fallback when the secret JSON has no `host` key. Required in secret mode with an RDS-managed `rds!` secret, which contains only `username`/`password`. A `host` in the secret takes precedence. |
| `DB_PORT` | No | `3306` | Database port fallback used when the secret JSON has no `port` key. Integer `1–65535`. A `port` in the secret wins. |
| `DB_NAME` | No | — | Database name fallback when the secret JSON has no `dbname`/`database` key. |
| `AWS_REGION` | Secret mode needs a region from somewhere | — | Region for the boto3 Secrets Manager client. Optional in URL/SQLite mode. |
| `DB_SECRET_CACHE_TTL_SECONDS` | No | `3600` | Credential cache TTL in seconds; must be a positive number. |

Invalid environment values (for example a non-positive TTL or unparsable number) fail startup. Once configured, an unreachable database or AWS does **not** fail startup.

### Secret JSON shape

An **RDS-managed secret** (`rds!db-...`) contains **only** `username` and `password`:

```json
{
  "username": "admin",
  "password": "<managed by RDS>"
}
```

The secret is immutable — Secrets Manager rejects edits and only RDS updates it during rotation. It has no `host`, `port`, or database name. Therefore, in secret mode with an RDS-managed secret, `DB_HOST` (the RDS endpoint, without port) and `DB_NAME` are required environment variables, and `DB_PORT` is optional (default `3306`). The RDS endpoint is not secret, so it lives in the environment / launch-template user-data; the credentials stay in Secrets Manager so rotation keeps working.

Custom or older secrets may also include `host`, `port`, and `dbname`/`database` (plus `engine` and `dbInstanceIdentifier`, which are ignored):

```json
{
  "username": "admin",
  "password": "<managed by RDS>",
  "host": "todos-db.xxxxxx.<region>.rds.amazonaws.com",
  "port": 3306,
  "dbname": "todos",
  "engine": "mariadb",
  "dbInstanceIdentifier": "todos-db"
}
```

- `username` and `password` always come from the secret.
- **Secret fields take precedence when present.** Resolution order:
  - `host`: secret `host`, else `DB_HOST`. Neither → `CredentialError`.
  - `port`: secret `port`, else `DB_PORT`, else `3306`. Either source may be an integer or numeric string (`1–65535`).
  - database name: secret `dbname` or `database`, else `DB_NAME`. Neither → `CredentialError`.
- `SecretBinary` is not supported.
- Error messages name only the offending field, never its value; passwords and raw secret JSON are never logged.

### AWS credentials

The backend creates its boto3 Secrets Manager client lazily using the **default AWS credential chain** — on EC2 that is the instance profile delivered over IMDSv2. There is **no** `profile_name`, no static access key, and no hardcoded credential anywhere in the app. Local development may use any standard AWS method (environment variables, shared credentials file, SSO, etc.). The app needs no KMS permissions because the secret is encrypted with the AWS-managed `aws/secretsmanager` key.

## API reference

The API is served under `/api/*`; `/healthz` is a separate liveness endpoint. All handlers are synchronous and run in FastAPI's threadpool. Every response echoes an `X-Request-ID` header (an incoming short printable value ≤64 characters is reused; otherwise a new `uuid4().hex` is generated).

| Method | Path | Success | Errors | Notes |
|---|---|---|---|---|
| `GET` | `/healthz` | `200 {"status":"ok"}` | — | Liveness for the internal ALB target group. No DB, secret, or AWS access. Never proxied by nginx. |
| `GET` | `/health` | `200 {"status":"ok"}` | — | Liveness alias of `/healthz` for generic external probes. No DB, secret, or AWS access. Never proxied by nginx (only `/api/` is). |
| `GET` | `/api/health` | `200 {"status":"ok","db":"connected"}` | `503 {"status":"unavailable"}` | Runs `SELECT 1`. Used by the SPA footer and ops. Failures are logged server-side only; no host or exception detail in the body. |
| `GET` | `/api/todos` | `200 Todo[]` | — | Ordered newest first (`created_at DESC, id DESC`). No pagination. |
| `POST` | `/api/todos` | `201 Todo` | `422` | Body `{"title": "..."}`. Title is trimmed, then must be `1–255` characters. |
| `PATCH` | `/api/todos/{id}` | `200 Todo` | `404`, `422` | Body `{"completed": true}` — must be a JSON boolean. Missing todo → `{"detail":"Todo not found"}`. |
| `DELETE` | `/api/todos/{id}` | `204` empty body | `404` | Missing todo → `{"detail":"Todo not found"}`. |

**Todo shape**

```json
{
  "id": 1,
  "title": "Write the docs",
  "completed": false,
  "created_at": "2026-01-01T12:00:00Z",
  "updated_at": "2026-01-01T12:00:00Z"
}
```

`created_at` and `updated_at` are ISO 8601 UTC timestamps with a `Z` suffix. No host field is ever returned.

**Errors**

- `422` — FastAPI/Pydantic validation errors (e.g. blank or >255-character title, extra fields, non-boolean `completed`, missing required fields), returned as the standard `detail` array.
- `404` — unknown todo id, or unknown routes (including the removed `/api/notes*` paths).
- `503 {"detail":"Service unavailable"}` — generic response for database `OperationalError` or credential `CredentialError` failures. No hostnames, credentials, or tracebacks leak into the body.

### Examples

```bash
# Liveness (app instance / internal ALB)
curl -i http://localhost:8000/healthz
# 200 {"status":"ok"}

# Readiness (API + DB)
curl -i http://localhost:8000/api/health
# 200 {"status":"ok","db":"connected"}

# List todos
curl -i http://localhost:8000/api/todos
# 200 [ ...newest first... ]

# Create a todo
curl -i -X POST http://localhost:8000/api/todos \
  -H 'Content-Type: application/json' \
  -d '{"title":"Write the docs"}'
# 201 {"id":1,"title":"Write the docs","completed":false,"created_at":"...Z","updated_at":"...Z"}

# Toggle complete
curl -i -X PATCH http://localhost:8000/api/todos/1 \
  -H 'Content-Type: application/json' \
  -d '{"completed":true}'
# 200 {"id":1,"title":"Write the docs","completed":true,...}

# Delete (204, empty body)
curl -i -X DELETE http://localhost:8000/api/todos/1
```

When running through the frontend dev server, use `http://localhost:5173/api/...` instead; in AWS, use `https://todos.example.com/api/...`.

## Testing and quality

```bash
# Backend tests (pytest; in-memory SQLite, no real AWS calls)
cd backend && uv run pytest

# Frontend lint, tests, and production build
cd frontend && npm run lint && npm test && npm run build
```

Backend development dependencies are `pytest` and `httpx` only. There is currently **no** ruff, mypy, or CI pipeline for the backend — this is a known gap (see below). Frontend tests use Vitest with jsdom and Testing Library.

## Production deployment guide

This is a condensed version of the runbook in [`DESIGN.md`](./DESIGN.md) §3. Everything is provisioned manually (console/CLI); there is no IaC yet.

### 1. DNS and TLS

- Create a Route 53 public hosted zone `example.com` and an alias record `todos.example.com` pointing at the public ALB (`todos.example.com` is a placeholder name).
- Request an ACM certificate for `todos.example.com` in the same region as the ALB.
- Public ALB listeners: `:443 HTTPS /*` → web target group `:80` (TLS 1.2+ security policy); `:80 HTTP` → `301` redirect to HTTPS.

### 2. VPC and networking

- Two AZs with public subnets (public ALB, web ASG), private app subnets (internal ALB, app ASG), and private data subnets (RDS).
- Enable VPC DNS support and DNS hostnames.
- Private Route 53 hosted zone `internal` associated with the VPC, with `app.internal` as an alias A record to the internal ALB.

### 3. RDS MariaDB

- Fresh **RDS for MariaDB**, **Single-AZ** (deliberate data-tier trade-off; web and app tiers are HA), in private data subnets, **no public access**.
- Initial database `todos`, `utf8mb4` charset, RDS security group allowing `3306` from the app security group only.
- RDS-managed master secret in Secrets Manager with automatic rotation every 7 days, encrypted with the AWS-managed `aws/secretsmanager` key (no customer KMS key, no KMS endpoint, no KMS permission in the app policy).
- The app connects without DB TLS (plain inside private subnets).
- Consider the hardening items in `DESIGN.md` §3.9: storage encryption, automated backups with retention, deletion protection, final snapshot, parameter group tuned for `utf8mb4`/UTC and `max_connections`.

### 4. Bootstrap the schema (`init_db`)

The app never runs DDL at startup. After RDS, the secret, IAM, and the VPC endpoint exist, run the bootstrap **once** from an app instance (or any host with DB and secret access) using the same environment variables as the app:

```bash
cd backend && uv run python -m backend.init_db
```

`backend.init_db` builds the engine from the same env modes as the app. On MySQL/MariaDB it acquires `SELECT GET_LOCK('todos_init_db', 30)`, runs `Base.metadata.create_all`, and releases the lock; on SQLite it simply runs `create_all`. It is idempotent and safe to run twice.

### 5. App tier environment, IAM, and Secrets Manager endpoint

**Environment on app instances** (via systemd unit or service environment):

- `DB_SECRET_ARN` — ARN of the RDS-managed secret
- `AWS_REGION` — e.g. `ap-southeast-2`
- `DB_HOST` — RDS endpoint hostname **without port** (from the RDS console → Connectivity & security → Endpoint). Required because the RDS-managed secret has no `host` key; a `host` in the secret wins if present.
- `DB_PORT` — optional, default `3306`; used only if the secret has no `port` key
- `DB_NAME=todos` — fallback if the secret has no `dbname`/`database` key (required for an RDS-managed secret)
- `DB_SECRET_CACHE_TTL_SECONDS` — optional, default `3600`

Never bake credentials into the instance or the AMI. The RDS endpoint is not secret, but the password never goes in env/user-data — it comes from Secrets Manager.

**IAM instance profile (app tier)** — least privilege, only `secretsmanager:GetSecretValue` on the one secret ARN:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": "secretsmanager:GetSecretValue",
      "Resource": "arn:aws:secretsmanager:<region>:<account-id>:secret:<secret-name>-<suffix>"
    }
  ]
}
```

No KMS permission is needed with `aws/secretsmanager`. Require IMDSv2 on instances (`http_tokens = required`, hop limit `1`). The web instance profile should have no Secrets Manager or DB access. Add SSM core policy only if you adopt SSM for patching/ops.

**Secrets Manager interface VPC endpoint:**

- Service `com.amazonaws.<region>.secretsmanager` in the **private app subnets**, one ENI per AZ, **private DNS enabled**.
- Security group inbound `443` from the app security group only.
- Endpoint policy restricted to `secretsmanager:GetSecretValue` on the secret ARN.
- The app uses the normal boto3 Secrets Manager hostname; private DNS resolves it to the endpoint, so **no NAT or internet path** is required.

### 6. nginx on web instances

The web tier serves the Vite build from `/usr/share/nginx/html` and proxies only `/api/` to the app through `app.internal`. Core configuration (from `DESIGN.md` §3.4):

```nginx
# /etc/nginx/snippets/security-headers.conf
add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;
add_header Content-Security-Policy "default-src 'self'; connect-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'" always;
add_header X-Content-Type-Options "nosniff" always;
add_header Referrer-Policy "strict-origin-when-cross-origin" always;
add_header Permissions-Policy "camera=(), microphone=(), geolocation=()" always;
```

```nginx
resolver 169.254.169.253 valid=10s ipv6=off;   # VPC resolver; runtime re-resolution of app.internal
resolver_timeout 2s;

server {
    listen 80 default_server;
    server_name _;
    server_tokens off;
    client_max_body_size 16k;
    keepalive_timeout 75s;                      # must exceed public ALB idle timeout (60s)
    root /usr/share/nginx/html;                 # Vite build output
    index index.html;

    # Security headers live in snippets/security-headers.conf and are included at server
    # level AND in every location that declares add_header (nginx inheritance is all-or-nothing).
    include /etc/nginx/snippets/security-headers.conf;

    location / {
        try_files $uri $uri/ /index.html;
    }
    location = /index.html {
        include /etc/nginx/snippets/security-headers.conf;
        add_header Cache-Control "no-cache" always;
    }
    location /assets/ {
        include /etc/nginx/snippets/security-headers.conf;
        add_header Cache-Control "public, max-age=31536000, immutable" always;
        try_files $uri =404;
    }

    location = /api { return 404; }             # no bare /api redirect

    location /api/ {
        set $app_upstream app.internal;         # variable forces runtime DNS resolution
        proxy_pass http://$app_upstream;        # no URI part → /api/... path preserved
        proxy_http_version 1.1;
        proxy_set_header Host $host;            # explicit; public ALB preserves Host
        # Do NOT set X-Forwarded-Proto here: pass through the public ALB value.
        proxy_connect_timeout 2s;
        proxy_send_timeout 15s;
        proxy_read_timeout 15s;
    }
}
```

Important details:

- **`add_header` inheritance is all-or-nothing.** Any `location` that declares its own `add_header` (like `/index.html` and `/assets/`) must re-include the security headers snippet, or server-level headers are silently dropped for that location. All headers use `always` so they are sent on error responses too.
- **Caching:** `index.html` is `no-cache`; content-hashed `/assets/*` are `public, max-age=31536000, immutable`.
- **`/healthz` is never proxied.** Only `location /api/` reaches the app; the internal ALB sends its health checks directly to app instances.
- `location = /api { return 404; }` prevents a bare `/api` redirect; `/api/...` paths are passed through unchanged.
- `X-Forwarded-Proto` is passed through from the public ALB — do not overwrite it.

### 7. Uvicorn and systemd on app instances

```bash
uvicorn backend.app:app --host 0.0.0.0 --port 8000 --workers 1 \
  --timeout-keep-alive 65 --proxy-headers \
  --forwarded-allow-ips=<internal ALB subnet CIDRs>
```

- One worker per instance; run under systemd as a non-root app user with `Restart=always` and `TimeoutStopSec=40` so in-flight requests finish on graceful `SIGTERM` shutdown.
- `--timeout-keep-alive 65` exceeds the ALB idle timeout (60s).
- `--proxy-headers` trusts forwarded headers only from the internal ALB subnet CIDRs.

### 8. Load balancers and target groups

| Setting | Value |
|---|---|
| Public ALB | internet-facing, public subnets ≥2 AZs, HTTPS 443 (ACM, TLS 1.2+) + HTTP 80→301, idle timeout 60s |
| Web target group | HTTP `:80`, health check `GET /` → 200, deregistration delay 30–60s |
| Internal ALB | scheme `internal`, private app subnets ≥2 AZs, HTTP `:80` only, idle timeout 60s |
| App target group | HTTP `:8000`, health check `GET /healthz` → 200; timeout 5s, interval 15s, healthy threshold 2, unhealthy threshold 3, grace period 60–90s, deregistration delay 30–60s |
| Both | Cross-zone load balancing enabled; stickiness not needed (stateless API) |

### 9. Security group matrix

| Component | Inbound | Outbound / notes |
|---|---|---|
| Public ALB SG | 443, 80 from internet (`0.0.0.0/0`, `::/0`) | To web SG `:80` |
| Web SG | 80 from public ALB SG only | To internal ALB SG `:80`; VPC DNS `:53` for `app.internal`; default-deny otherwise |
| Internal ALB SG | 80 from web SG only | To app SG `:8000` |
| App SG | 8000 from internal ALB SG only | `3306` to RDS SG; `443` to Secrets Manager VPCE SG; DNS `:53` to VPC resolver; **no internet** |
| RDS SG | 3306 from app SG only | RDS only |
| Secrets Manager VPCE SG | 443 from app SG only | Endpoint ENIs only |

OS patching via SSM (interface endpoints + S3 gateway endpoint, or NAT) is optional and outside the application scope.

### 10. Health checks: liveness vs readiness

- **`GET /healthz` is liveness.** It returns `200 {"status":"ok"}` without touching the database, the secret, or AWS. The internal ALB target group checks this endpoint. If the DB or Secrets Manager has a transient problem, all app instances still report healthy — the ALB does not pull the fleet out of rotation or trigger a restart loop, and DB failures surface honestly as per-request `503 {"detail":"Service unavailable"}` responses.
- **`GET /health` is a liveness alias** of `/healthz` (same `200 {"status":"ok"}`), provided for generic external probes. It also performs no DB/secret/AWS work. In production neither endpoint is proxied by nginx — only `/api/` reaches the app, while the internal ALB sends its own health checks directly to app instances.
- **`GET /api/health` is readiness.** It runs `SELECT 1` and returns `200 {"status":"ok","db":"connected"}` or `503 {"status":"unavailable"}`. The SPA footer uses it to show "API connected · DB connected", "API connected · DB unavailable", or "API unreachable". It is for visibility/ops, not for ALB health checks (an ALB that checked the DB would mark every instance unhealthy during a database blip).

## Deliberate trade-offs and known gaps

These are conscious choices for a learning demo, not oversights:

| Area | Current choice | Impact / mitigation |
|---|---|---|
| Data tier HA | RDS MariaDB is **Single-AZ** | Data tier is not HA; web and app tiers are HA across two AZs. Mitigate with backups/snapshots and planned maintenance. |
| Auth | **No authentication** | Anyone can read, add, toggle, or delete the shared list. Future: Cognito/OIDC, per-user ownership checks, rate limiting. |
| Listing | **No pagination** | The full list is returned and sorted in the DB, so it is unbounded. Future: cursor or limit cap. |
| DB encryption in transit | **No DB TLS** | App→RDS traffic is plain inside private subnets. Future: `DB_SSL_CA` + `require_secure_transport` on RDS. |
| Schema evolution | **No Alembic/migrations** | One-off `init_db` only creates the table. Future: Alembic baseline and migrations. |
| Web tier placement | **Web EC2 in public subnets** | Chosen per user preference. Mitigate with no public IP, SG open only from the public ALB SG, no SSH, SSM only if adopted. Future: private web tier + internal ALB/NAT. |
| Web→app transport | **Plain HTTP inside the VPC** | Deliberate simplification; TLS terminates at the public ALB only. |
| DB user | **RDS master user** | Broad privileges for the app. Future: DML-only app user (`SELECT/INSERT/UPDATE/DELETE` on `todos`) with a separate secret. |
| Secret encryption | **AWS-managed KMS key** (`aws/secretsmanager`) | No customer-managed key, key policy control, or KMS endpoint needed. |
| Edge/provisioning | **No WAF; manual provisioning, no IaC** | Console/CLI setup is manual. Future: WAF and Terraform/CDK. |
| Backend quality gates | **pytest only** | No ruff, mypy, or CI for the backend yet. |
| Rotation window | **Stale cache until TTL or `1045`** | After rotation, the cache may hold the old password until TTL expiry (default 1h) or the first `1045` forces a refresh. Transient refresh failures may serve stale credentials during the 30s cooldown; persistent failures return `503`, never stale credentials. |

## Possible next steps

- **Auth:** Cognito or OIDC login, per-user todo ownership checks, and rate limiting.
- **Pagination:** cursor or capped `limit` on `GET /api/todos`.
- **Multi-AZ RDS** (and a read replica if needed) for data-tier HA.
- **DB TLS:** `DB_SSL_CA` support plus `require_secure_transport` on RDS.
- **Alembic** baseline and migrations instead of one-off `init_db`.
- **Dedicated DML-only app DB user** (`SELECT/INSERT/UPDATE/DELETE` on `todos`) stored in its own secret.
- **Customer-managed KMS key (CMK)** with key policy control for the secret.
- **AWS WAF** in front of the public ALB.
- **Infrastructure as code** (Terraform or AWS CDK).
- **Backend tooling and CI:** ruff, mypy, and a pipeline running pytest + lint + frontend tests/build.
- **Private web tier** behind an internal ALB (with NAT/endpoints for egress) instead of EC2 in public subnets.
