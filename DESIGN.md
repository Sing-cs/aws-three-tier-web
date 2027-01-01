# DESIGN.md — Todos on AWS Three-Tier App

Agent-facing source of truth for implementing and evolving this repo. Read alongside `AGENTS.md`. Every decision here is final unless the user changes it; if the API, schema, config, or UI contract changes, update this file in the same change. Human-facing docs (root `README.md`, `frontend/README.md`) are written separately.

## 1. Overview & Scope

Rebuild the existing FastAPI "notes" demo and Vite React "notes" UI into **Todos**: a single shared todo list deployed as a classic 3-tier HA app on AWS. This is a production-level learning demo for a portfolio/blog.

- **Features only:** add, list, toggle completed, delete. Single shared list, no auth.
- **Not in scope:** edit, filter tabs, due dates, tags, priority, accounts, multiple lists.
- Remove all notes code (API, model, UI, tests). The old notes table is not dropped. Target DB is a fresh AWS RDS MariaDB, so there are no migrations.
- Optional `backend/boto_demo.py` scratch script stays untouched and unrelated (its `app-dev` profile must never be copied into app code).
- Stack: FastAPI + SQLAlchemy 2.1 sync + PyMySQL + Pydantic 2.14 + boto3 + Uvicorn; React 19 + Vite 8 + TypeScript ~6 + Tailwind CSS v4 + Vitest 5.

## 2. System Architecture

### 2.1 AWS topology

```
                           Browser
                              │  https://todos.example.com
                              ▼
        Route 53 public hosted zone "example.com" (alias record "todos.example.com" is a placeholder)
                              │ alias
                              ▼
        Public ALB (internet-facing, public subnets AZ-a / AZ-b; ACM cert todos.example.com)
          :443 HTTPS /* ──▶ web target group :80   (health: GET / → 200)
          :80  HTTP      ──▶ 301 redirect to HTTPS
                              │
          ┌───────────────────┴────────────────────┐
          ▼ public subnet AZ-a                     ▼ public subnet AZ-b
   Web ASG: EC2 nginx :80                   Web ASG: EC2 nginx :80
   static React build + SPA fallback        static React build + SPA fallback
   /api/ ──▶ http://app.internal            /api/ ──▶ http://app.internal
          │  plain HTTP inside VPC (deliberate)   │
          └───────────────────┬────────────────────┘
                              ▼
        Route 53 private hosted zone "internal" (associated with VPC)
          app.internal ──alias A──▶ Internal ALB (scheme internal, private app subnets AZ-a / AZ-b)
          :80 HTTP /* ──▶ app target group :8000   (health: GET /healthz → 200)
                              │
          ┌───────────────────┴────────────────────┐
          ▼ private app subnet AZ-a                ▼ private app subnet AZ-b
   App ASG: EC2 Uvicorn :8000, 1 worker    App ASG: EC2 Uvicorn :8000, 1 worker
   FastAPI behind internal ALB              FastAPI behind internal ALB
          │                                         │
          │ :3306 (no TLS)                          │ :443 GetSecretValue
          ▼                                         ▼
   RDS MariaDB (Single-AZ, private data   Secrets Manager interface VPC endpoint
   subnets, no public access, DB "todos")  (private app subnets, 1 ENI/AZ, private DNS)
```

VPC: two AZs (AZ-a, AZ-b), public subnets for the public ALB and web ASG, private app subnets for the internal ALB and app ASG, private data subnets for RDS. VPC DNS support and DNS hostnames are enabled. Region comes from `AWS_REGION` (e.g. `ap-southeast-2`).

### 2.2 Request flow

1. Browser → Route 53 alias `todos.example.com` → public ALB HTTPS :443 (HTTP :80 redirects 301 to HTTPS).
2. Public ALB → web target group → nginx on a web EC2 instance (static SPA or `/api/` proxy).
3. nginx re-resolves `app.internal` at runtime via the Route 53 private zone → internal ALB.
4. Internal ALB → app target group → Uvicorn :8000 on an app EC2 instance.
5. FastAPI → RDS MariaDB :3306, and (when refreshing credentials) → Secrets Manager VPC endpoint :443.

### 2.3 Secrets rotation flow (RDS-managed secret, every 7 days)

```
T+7d  RDS/Secrets Manager changes the master password and promotes the new secret version;
      the old password is no longer accepted.
App thread A: existing pooled connection keeps working.
App thread B: pool needs a new connection (overflow/expiry/recycle)
  creator: creds, v = provider.get_credentials_with_version()   # cached old password (TTL up to 3600s)
  creator: pymysql.connect(...) ──▶ OperationalError errno 1045
  creator: provider.refresh_if_version(v)                       # forced, single-flight under refresh lock
             cache.version > v ? return cached creds (no AWS call)
                               : GetSecretValue ──▶ update cache, version += 1
  creator: sleep 0.25s, attempt 2 with new creds ──▶ connect succeeds
  creator: return raw DBAPI connection to SQLAlchemy pool ──▶ route receives it ──▶ SQL runs
```

- Retries happen **only inside the connection creator**, before SQLAlchemy hands a connection to a route and before any application SQL runs. This makes retrying safe for POST/PATCH/DELETE; there is no request-level replay.
- A second 1045 in the same creator call, or a refresh failure, raises. Connections dropped mid-request are not retried for writes; the next request recovers via `pool_pre_ping` + creator.

### 2.4 Backend internals

```
sync route ──▶ Session (sessionmaker: autoflush=False, autocommit=False)
                   │ checkout
                   ▼
               QueuePool (pool_pre_ping=True, pool_recycle=1800s, pool_size=2,
                          max_overflow=3, pool_timeout=5s, hide_parameters=True)
                   │ new/stale connection
                   ▼
               creator connect() ── max 3 attempts total; backoff 0.25s then 0.5s
                   │
                   ├─▶ provider.get_credentials_with_version() ◀── cache hit (TTL 3600s, no cooldown)
                   │        │ miss/expired (or cooldown elapsed)
                   │        ▼
                   │   refresh lock (single-flight; state lock not held during network)
                   │        ▼
                   │   boto3 secretsmanager client ── GetSecretValue
                   │        (botocore retries: 3 total attempts; connect 2s, read 3s)
                   │        ├─ success: update cache, version += 1
                   │        ├─ transient + cached creds: stale fallback, 30s cooldown, TTL not extended
                   │        └─ fatal / forced failure: CredentialError
                   │
                   ├─▶ pymysql.connect(host, port, user, password, database, connect_timeout=2,
                   │                   read_timeout=5, write_timeout=5, charset="utf8mb4")
                   │        ├─ errno 1045 (first time): provider.refresh_if_version(v) ──▶ retry
                   │        ├─ errno 2003/2006/2013: backoff ──▶ retry with same cached creds
                   │        └─ 1044/1049/1040/InterfaceError/other: raise immediately
                   └─▶ success: raw connection returned to pool
```

## 3. Infrastructure & Ops Runbook

### 3.1 DNS, TLS, routing

- **Public DNS/TLS:** Route 53 public hosted zone `example.com` with alias record `todos.example.com` pointing at the public ALB. ACM certificate for placeholder `todos.example.com` in the same region. ALB listeners use TLS 1.2+ security policy.
- **Public ALB listeners:** `:443 HTTPS /*` → web target group `:80`; `:80 HTTP` → 301 redirect to HTTPS. Web TG health check `GET /` → 200.
- **Web tier:** Auto Scaling Group across public subnets in ≥2 AZs, ≥2 instances, registered with the public ALB target group, ALB health checks.
- **Private DNS:** Route 53 private hosted zone `internal`, associated with the VPC. `app.internal` alias A → internal ALB. This is how nginx reaches the internal ALB without hardcoded IPs.
- **Internal ALB listeners:** `:80 HTTP /*` → app target group `:8000`. App TG health check `GET /healthz` → 200, timeout 5s, interval 15s, healthy threshold 2, unhealthy threshold 3, grace period 60–90s. `GET /health` is a liveness alias of `/healthz` for generic external probes (the ALB itself uses `/healthz`).
- **App tier:** Auto Scaling Group in private app subnets across ≥2 AZs, ≥2 instances, no public IP, IAM instance profile, IMDSv2 required; one Uvicorn worker per instance.

### 3.2 Routing and security group matrix

| Component | Inbound | Outbound / notes |
|---|---|---|
| Public ALB SG | 443, 80 from internet (`0.0.0.0/0`, `::/0`) | To web SG :80 |
| Web SG | 80 from public ALB SG only | To internal ALB SG :80; VPC DNS :53 needed for `app.internal`; default-deny otherwise |
| Internal ALB SG | 80 from web SG only | To app SG :8000 |
| App SG | 8000 from internal ALB SG only | 3306 to RDS SG; 443 to Secrets Manager VPCE SG; DNS 53 to VPC resolver; no internet |
| RDS SG | 3306 from app SG only | RDS only |
| Secrets Manager VPCE SG | 443 from app SG only | Endpoint ENIs only |

App tier has no internet egress at runtime. OS patching/SSM via SSM interface endpoints + S3 gateway endpoint (or NAT) is optional and outside application scope.

### 3.3 Secrets Manager and data tier

- **RDS:** MariaDB, Single-AZ, private data subnets, no public access, fresh database `todos`, SG in 3306 from app SG only. Encryption at rest uses the AWS-managed `aws/secretsmanager` key (no customer KMS key, no KMS endpoint, no KMS permission in app policy). Connection is plain (no DB TLS). Backups, deletion protection, and parameter group tuning are hardening items (§3.9).
- **Master secret:** RDS-managed secret in Secrets Manager, automatic rotation every 7 days, encrypted with `aws/secretsmanager`. It holds only `username` and `password` for the RDS master user and is immutable (only RDS updates it on rotation); the app uses that user for now. The RDS endpoint host is not secret: it comes from `DB_HOST` (plus optional `DB_PORT`) in the app environment / launch-template user-data. If a custom/older secret includes `host`, `port`, or `dbname`/`database`, those values win; otherwise `DB_HOST` (required with an RDS-managed secret), `DB_PORT` (default 3306), and `DB_NAME` supply them.
- **Secrets Manager interface VPC endpoint:** `com.amazonaws.<region>.secretsmanager` in the private app subnets, one ENI per AZ, private DNS enabled, SG in 443 from app SG only. Endpoint policy restricts to `secretsmanager:GetSecretValue` on the secret ARN.
- App code uses the normal boto3/Secrets Manager hostname; private DNS resolves it to the endpoint. No internet path is needed.

### 3.4 nginx on web instances

Serves the static Vite build with SPA fallback and proxies only `/api/`. Core directives:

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

- **Security headers (`always`):** HSTS (`max-age=31536000; includeSubDomains`), CSP `default-src 'self'; connect-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: strict-origin-when-cross-origin`, `Permissions-Policy` disabling camera/microphone/geolocation. Because of `add_header` inheritance, any location with its own `add_header` must re-include the snippet.
- **Caching:** `index.html` → `Cache-Control: no-cache`; hashed `/assets/*` → `public, max-age=31536000, immutable`. Any `add_header` in a location drops server-level headers unless re-included.
- **Health:** `/healthz` is never proxied; only `/api/` is proxied to the app. `/health` is a liveness alias of `/healthz` for generic external probes and is likewise never proxied. App `/api/health` is used only by the SPA footer/ops.
- **Real client IP (optional):** with `http_realip_module`, `set_real_ip_from <public ALB subnet CIDRs>; real_ip_header X-Forwarded-For; real_ip_recursive on;`.
- Keepalive to upstream/internal ALB is not required; per-request proxy connections are acceptable for this scale.

### 3.5 Uvicorn and systemd on app instances

- One worker per instance: `uvicorn backend.app:app --host 0.0.0.0 --port 8000 --workers 1 --timeout-keep-alive 65 --proxy-headers --forwarded-allow-ips=<internal ALB subnet CIDRs>`.
- Run under systemd as a non-root app user with `Restart=always`, `TimeoutStopSec=40` (lets in-flight requests finish), graceful shutdown on SIGTERM.
- `--timeout-keep-alive 65` exceeds the ALB idle timeout (60s). `--proxy-headers` trusts forwarded headers only from internal ALB subnet CIDRs.
- Environment (`DB_SECRET_ARN`, `AWS_REGION`, `DB_HOST`, optional `DB_PORT` default 3306, `DB_NAME`, optional TTL) comes from the instance/service environment; never bake credentials into the instance. `DB_HOST` (RDS endpoint without port) is required because the RDS-managed secret contains only username/password.

### 3.6 ALB settings

- Public and internal ALB idle timeout: **60s**.
- Target group `deregistration_delay`: **30–60s** so in-flight requests drain before instances terminate.
- Public ALB: HTTPS 443 + HTTP 80→HTTPS 301; ACM cert in-region; TLS 1.2+ policy.
- Internal ALB: HTTP 80 only (inside VPC); scheme `internal`; app health `GET /healthz` as in §3.1.
- Target group stickiness: not needed (stateless API). Cross-zone load balancing: enabled.

### 3.7 Database bootstrap (`init_db`)

- Fresh RDS MariaDB has no `todos` table; there are no migrations and nothing drops old tables.
- Run once after RDS/secret/IAM/VPCE exist: `cd backend && uv run python -m backend.init_db` from an app instance or any host with DB + secret access.
- `backend.init_db` builds the engine/provider from env using the same modes as the app, runs `Base.metadata.create_all` exactly once. On MySQL/MariaDB it first acquires `SELECT GET_LOCK('todos_init_db', 30)` on the DDL connection (if result is not 1, raise), runs `create_all`, and releases the lock in `finally`; on SQLite it just runs `create_all`. Idempotent and safe to run twice.
- The FastAPI lifespan never runs DDL.

### 3.8 IAM (minimum for app tier)

- App EC2 instance profile: `secretsmanager:GetSecretValue` on the master secret ARN only (plus any SSM core policy only if SSM is used for patching/ops). No static access keys, no `profile_name`, no KMS permissions for Secrets Manager (service-side encryption uses `aws/secretsmanager`).
- Web EC2 instance profile: no Secrets Manager or DB access. SSM core policy only if SSM is used.
- IMDSv2 required (`http_tokens = required`, hop limit 1 unless a container needs more).
- Do not reuse `boto_demo.py`'s local `app-dev` profile or any hardcoded credentials.

### 3.9 Hardening checklist

- Least-privilege IAM instance profiles; separate roles for web and app.
- IMDSv2 required; no SSH keys / port 22; no SSM Session Manager access by default (SSM for patching only if adopted).
- IMDS/app SG default-deny; no app or RDS internet path; only the listed SG flows.
- RDS: storage encryption at rest, automated backups with retention, deletion protection, final snapshot on delete, parameter group tuned for `utf8mb4`, UTC time zone, and sane `max_connections` for the ASG.
- CloudWatch: logs (app systemd journal/nginx JSON or text), alarms (ALB 5xx, target unhealthy, RDS CPU/storage/connections), ALB access logs to S3, CloudTrail enabled, AWS Budgets alarm.
- ACM/ALB TLS 1.2+; HTTP→HTTPS 301; HSTS at nginx.
- Restrict the Secrets Manager endpoint policy to the one secret ARN and `GetSecretValue`.
- Future: WAF, IaC (Terraform/CDK), private web tier via internal ALB/NAT, DB TLS, non-master app DB user (see §7).

## 4. Backend Design (`backend/`)

### 4.1 Stack and layout

Python ≥3.12, `uv` project with `uv.lock` committed. Runtime deps: FastAPI, SQLAlchemy 2.1 sync, PyMySQL, Pydantic 2.14, boto3, Uvicorn. New dev deps: pytest, httpx. No ruff/mypy/CI for now (known gap §7); backend verification is pytest only.

```
backend/
  pyproject.toml, uv.lock, .env.example, boto_demo.py   # boto_demo.py untouched
  src/backend/
    __init__.py     # minimal package init (placeholder main() may be removed or left harmless)
    config.py       # frozen Settings from env
    secrets.py      # DbCredentials, CredentialError, SecretsManagerCredentialProvider
    models.py       # Base(DeclarativeBase), Todo
    schemas.py      # Pydantic request/response models
    db.py           # build_engine, creator retry loop, session factory
    app.py          # create_app, lifespan, routes, middleware, handlers, module app
    init_db.py      # one-off schema bootstrap (python -m backend.init_db)
  tests/            # conftest + api/health/secrets/retry/init tests
```

### 4.2 Settings and configuration modes

`Settings` (frozen dataclass) from env via `Settings.from_env()`:

| Env var | Meaning |
|---|---|
| `DB_SECRET_ARN` | If set, selects Secrets Manager mode and takes precedence over `DATABASE_URL`. |
| `DATABASE_URL` | URL mode when `DB_SECRET_ARN` is unset. Local dev: MariaDB URL or `sqlite:///./dev.db`; tests: in-memory SQLite. |
| `DB_HOST` | RDS endpoint hostname (without port). Fallback when the secret JSON has no `host`; required in secret mode with an RDS-managed `rds!` secret (which has only `username`/`password`). A secret `host` wins. |
| `DB_PORT` | Optional port fallback, integer `1–65535`, default `3306`; used when the secret JSON has no `port`. A secret `port` wins. |
| `DB_NAME` | Database name fallback when the secret has no `dbname`/`database` key. |
| `AWS_REGION` | Region for the boto3 Secrets Manager client (optional in URL/SQLite mode). |
| `DB_SECRET_CACHE_TTL_SECONDS` | Credential cache TTL, default `3600`; must be a positive number. |

- **Secret mode** when `DB_SECRET_ARN` is set; else **URL mode** when `DATABASE_URL` is set. Neither → clear `RuntimeError` at startup.
- Missing/invalid **environment** configuration (e.g. non-positive TTL, unparsable values) fails startup. Once configured, an unreachable DB or AWS must **not** fail app startup.
- Existing notes config/API/model must not remain.

### 4.3 Secrets Manager credential provider (`secrets.py`)

- `DbCredentials` (frozen): `host`, `port`, `username`, `password`, `database`. `CredentialError` carries safe messages only.
- **Secret JSON:** an RDS-managed secret (`rds!db-...`) contains only `username` and `password` and is immutable (only RDS updates it); custom/older secrets may also include `host`, `port`, and `dbname`/`database` (ignore `engine`, `dbInstanceIdentifier`). **Secret fields take precedence when present.** `username`/`password` always come from the secret. `host`: secret `host`, else `DB_HOST`; neither → `CredentialError`. `port`: secret `port`, else `DB_PORT`, else `3306`; either source is an int or numeric string in 1–65535. Database: secret `dbname` or `database`, else `DB_NAME`; neither → `CredentialError` at startup/first use. Validate non-empty strings; `DB_PORT` is an integer 1–65535 (invalid → startup failure). Error messages name only the offending field, never values. `SecretBinary` is not supported → `CredentialError`.
- **boto3 client:** created lazily (secret mode only, first refresh; never at import, never in SQLite tests), injectable for tests, via:
  `boto3.session.Session().client("secretsmanager", region_name=settings.aws_region_or_None, config=Config(retries={"total_max_attempts": 3, "mode": "standard"}, connect_timeout=2, read_timeout=3))`.
  No `profile_name`, no static credentials: default boto3 chain (EC2 instance profile via IMDSv2). Never hardcode `"app-dev"`.
- **Cache state:** credentials, version counter, `fetched_at` (monotonic via injectable clock), `last_failure_at`. TTL default 3600s, env-configurable. Cooldown is 30s.
- `get_credentials_with_version() -> (creds, version)`: return cache if within TTL and not in cooldown. Expired/missing → single-flight refresh using a dedicated refresh lock; **do not hold the state lock during the network call** (cache reads continue while refresh is in flight). After acquiring the refresh lock, re-check freshness so one AWS call serves all waiters. On success: increment version, set `fetched_at`, clear cooldown. `get_credentials()` is a convenience wrapper if useful.
- **Stale fallback (non-forced refresh only):** on transient failures — throttling, 5xx/`InternalServiceError`, botocore network/timeout errors (`EndpointConnectionError`, `ConnectTimeoutError`, `ReadTimeoutError`, `ConnectionClosedError`) — if cached credentials exist: log warning, set `last_failure_at = now` (30s cooldown so requests don't hammer AWS), do **not** extend `fetched_at`, return stale creds. During cooldown, skip AWS and return cache. After cooldown, retry AWS.
- **Fail fast (never stale fallback; raise `CredentialError` with error code only):** `AccessDeniedException`, `ResourceNotFoundException`, `InvalidRequestException`, `InvalidParameterException`, `DecryptionFailure`/`DecryptionFailureException`, `UnrecognizedClientException`/`InvalidSignatureException`, `NoCredentialsError`, malformed JSON, invalid/missing fields, binary secret. BotoCore client-creation errors (`NoRegionError`, `ProfileNotFound`) surface as `CredentialError`.
- `refresh_if_version(observed_version) -> creds`: called by the creator after 1045. Under the refresh lock: if cache version > observed version, another thread already refreshed → return current creds with **no AWS call**; else force fetch (no stale fallback), on success increment version.
- Botocore owns API retries (3 total attempts); the provider adds no retry loop. Never log/include password or raw secret in messages, exceptions, or chained causes (`from None` where needed to prevent leaking SDK internals). Log only ARN, field names, error codes.

### 4.4 Engine and creator retry (`db.py`)

- **Secret mode engine:**
  `create_engine(URL.create("mysql+pymysql"), creator=connect, pool_pre_ping=True, pool_recycle=1800, pool_size=2, max_overflow=3, pool_timeout=5, hide_parameters=True)`.
  All connection args go inside `pymysql.connect(...)` (creator bypasses URL): `host`, `port`, `user`, `password`, `database`, `connect_timeout=2`, `read_timeout=5`, `write_timeout=5`, `charset="utf8mb4"`.
- **`connect()` retry loop:** max 3 attempts total (constant), backoff 0.25s then 0.5s (injectable sleep). Per attempt: `creds, version = provider.get_credentials_with_version()`, then `pymysql.connect(...)`. Handle `pymysql.err.OperationalError`, extracting errno only when `exc.args and isinstance(exc.args[0], int)`:

| Errno | Action |
|---|---|
| 1045 (auth failure) | First occurrence in this creator call: call `provider.refresh_if_version(version)` once, backoff if attempts remain, retry with new creds. Second 1045 or refresh failure raises. No second refresh. |
| 2003, 2006, 2013 | Backoff (if attempts remain) and retry with same cached creds; no secret refresh. |
| 1044, 1049, 1040, string-only args, any other OperationalError | Raise immediately; no retry, no refresh. |
| `InterfaceError` or anything else | Raise immediately. |
| Attempts exhausted | Raise last error. |

- **URL mode:** in-memory SQLite (`sqlite://` or URL containing `:memory:`) → `StaticPool` + `connect_args={"check_same_thread": False}`; file SQLite → default pool with `check_same_thread=False`; non-SQLite → `pool_pre_ping=True`, `pool_recycle=1800`, `pool_size=2`, `max_overflow=3`, `pool_timeout=5`, `hide_parameters=True`. For `mysql+pymysql`, add `connect_args` defaults `connect_timeout=2`, `read_timeout=5`, `write_timeout=5` without clobbering explicit URL query values.
- `sessionmaker(bind=engine, autoflush=False, autocommit=False)`. Engine and session factory are stored on `app.state` and `engine.dispose()` runs in lifespan `finally`.
- **`init_db`:** see §3.7.

### 4.5 Data model (`todos`)

`Base(DeclarativeBase)`; table `todos` with `__table_args__ = {"mysql_charset": "utf8mb4"}`.

| Column | Type | Rules |
|---|---|---|
| `id` | Integer | Primary key; no redundant separate index. |
| `title` | String(255) | Not null. |
| `completed` | Boolean | Not null, default `False` (app-side). |
| `created_at` | DateTime | Not null, app-side default: `datetime.now(timezone.utc).replace(tzinfo=None)`. |
| `updated_at` | DateTime | Not null, same UTC-naive default and `onupdate`. |

Store UTC as naive datetimes; API serializes `created_at`/`updated_at` as ISO 8601 UTC with `Z` suffix.

### 4.6 Pydantic schemas (`schemas.py`)

- `TitleStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]` — strip **before** length validation.
- `TodoCreate`: `extra="forbid"`, `title: TitleStr`.
- `TodoUpdate`: `extra="forbid"`, `completed: StrictBool` (required, no default; accepts only JSON booleans).
- `TodoOut`: `model_config = ConfigDict(from_attributes=True)`; `id`, `title`, `completed`, `created_at`, `updated_at` (UTC `Z`). No host field anywhere.
- `HealthOut`: `{status, db}`; liveness: `{status}`.
- 422 responses come from Pydantic/FastAPI validation only; never raise manual `HTTPException(422, "<string>")`.

### 4.7 API contract

All handlers are sync `def` (run in the threadpool). No CORS middleware: same-origin through public ALB/nginx.

| Method | Path | Success | Errors | Behavior |
|---|---|---|---|---|
| GET | `/healthz` | 200 `{"status":"ok"}` | — | Liveness for internal ALB. No DB, secret, or AWS access. Never proxied by nginx. |
| GET | `/health` | 200 `{"status":"ok"}` | — | Liveness alias of `/healthz` for generic external probes. No DB, secret, or AWS access. Never proxied by nginx (only `/api/` is). |
| GET | `/api/health` | 200 `{"status":"ok","db":"connected"}` | 503 `{"status":"unavailable"}` | Runs `SELECT 1` via engine. Exceptions logged server-side only; no detail or host in body. Used by SPA footer and ops. |
| GET | `/api/todos` | 200 `Todo[]` | — | Ordered `created_at DESC, id DESC`. No pagination (deliberate). |
| POST | `/api/todos` | 201 `Todo` | 422 | Body `{title}`. Add, commit, refresh, serialize within session. |
| PATCH | `/api/todos/{todo_id}` | 200 `Todo` | 404, 422 | Body `{completed}`. Missing → `{"detail":"Todo not found"}`. |
| DELETE | `/api/todos/{todo_id}` | 204 empty body | 404 | Return explicit `Response(status_code=204)`. Missing → `{"detail":"Todo not found"}`. |
| any | `/api/notes*` | — | 404 | Notes API removed entirely. |

Use SQLAlchemy 2 style (`select`, `session.scalars`, `session.get`). Authored responses contain no host field.

### 4.8 Errors, logging, request IDs, lifespan

- **Exception handlers:** SQLAlchemy `OperationalError` and `CredentialError` → log with request id → 503 `{"detail":"Service unavailable"}` (generic, no leak). Unhandled errors → default 500, no traceback in response.
- **Request ID middleware:** reuse incoming `X-Request-ID` if it is short/printable (≤64 chars), else generate `uuid4().hex`; store on `request.state`; echo `X-Request-ID` on every response. Include it where available in logs: startup/shutdown, secret refresh/fallback outcomes, DB retry attempts, health failures, 5xx handlers.
- **Logging:** stdlib logging only. No secrets, no SQL parameters (`hide_parameters=True`, `echo=False`); keep `botocore`/`boto3` loggers at WARNING. No host in API bodies.
- **Lifespan:** resolve settings lazily (module import works without env vars and without constructing AWS clients). Secret mode builds the provider; optional best-effort pre-warm logs a warning on failure and does **not** abort startup. URL mode resolves `DATABASE_URL`. Neither configured → `RuntimeError`. No DDL at startup. Dispose engine in `finally`.
- **Testability:** `create_app(database_url=..., credential_provider=...)` injection; API works under `with TestClient(app)`. Module-level `app = create_app()`; importing `backend.app` with no env succeeds; starting it with neither env raises `RuntimeError`.

### 4.9 Backend test plan (`cd backend && uv run pytest`)

SQLite in-memory only; no real AWS calls. `conftest`: injected in-memory SQLite URL (`StaticPool`, `check_same_thread=False`), explicit `Base.metadata.create_all` in fixture, `with TestClient(app) as client`; fake Secrets Manager client (RDS-managed JSON, call counter, can raise `ClientError` codes or botocore exceptions); fake clock; monkeypatched `pymysql.connect` and sleep for retry tests.

- **API/health:** `/healthz` 200 even with DB broken; `/health` 200 (alias of `/healthz`) even with DB broken; `/api/health` 200 connected and 503 generic `{"status":"unavailable"}` with broken engine (no exception/host in body); empty list; create trims title, returns `completed=false`, `Z` timestamps, 201; whitespace-only/blank/256-char/extra-field → 422; 255-char and padded-to-255-after-trim accepted; newest-first list; PATCH true/false persists on re-fetch; PATCH missing `completed`, with `title`, or extra key → 422; PATCH/DELETE unknown id → 404 `{"detail":"Todo not found"}`; DELETE 204 empty body then gone, second delete 404; `/api/notes` 404; import `backend.app` without env works; module-level app startup with neither env raises; `OperationalError`/`CredentialError` handler → 503 generic (e.g. broken engine or monkeypatched session); MySQL DDL compiles with `CHARSET=utf8mb4`; UTC ISO `Z` serialization.
- **Provider:** RDS-managed JSON parse (`username`/`password` only) with `host` from `DB_HOST` and `port` from `DB_PORT`/default; secret `host`/`port`/`dbname` override env fallbacks; missing host (no secret `host` and no `DB_HOST`) / missing database → `CredentialError`; `DB_HOST`/`DB_PORT`/`port` validation (invalid `DB_PORT` → startup failure); invalid JSON, missing `username`/`password`, binary → `CredentialError`; TTL cache hit (1 call); TTL expiry refetch; force refresh; real concurrency (`ThreadPoolExecutor` + `Barrier`): concurrent TTL refresh = 1 AWS call, concurrent `refresh_if_version` = 1 AWS call, newer-version `refresh_if_version` = 0 AWS calls; stale fallback only on transient errors (throttling/`InternalServiceError`/`EndpointConnectionError`) + 30s cooldown + no TTL extension + refetch after cooldown; `AccessDenied`/`ResourceNotFound`/malformed fail fast even with cached creds; forced refresh failure raises; secrets never in `str(exc)`/`repr(exc)`; client config uses `total_max_attempts=3`.
- **Creator retry:** 1045 → one `refresh_if_version` → success; persistent 1045 → one refresh only then raise; 2003/2006/2013 retried with no refresh and 0.25s/0.5s sleep schedule; 1044/1049/1040/string-only `OperationalError`/`InterfaceError` not retried; exhaustion raises last error; connect kwargs include timeouts and `charset="utf8mb4"`.
- **init_db:** idempotent create on SQLite (twice, no error); MySQL lock path mocked (lock acquired → create → release; lock failure raises).

## 5. Frontend Design (`frontend/`)

### 5.1 Stack, cleanup, layout

React 19 + Vite 8 + TS ~6, Tailwind CSS v4 (`tailwindcss` + `@tailwindcss/vite`, CSS-first `@theme` in `src/index.css`, **no** `tailwind.config.js`), plain `fetch`, Vitest 5 + jsdom + `@testing-library/react` + `@testing-library/dom` + `@testing-library/jest-dom` + `@testing-library/user-event`. No router, state library, or icon library (inline SVG only).

- **Delete Vite leftovers:** `src/App.css`, `src/assets/hero.png`, `src/assets/react.svg`, `src/assets/vite.svg`, `public/icons.svg`.
- Replace `public/favicon.svg` with a simple checkmark icon; `index.html` title `Todos` + meta description.
- Keep dev proxy `/api` → `http://127.0.0.1:8000` (dev server port 5173).
- `vite.config.ts`: `defineConfig` from `vitest/config`; plugins `[react(), tailwindcss()]`; `test: { environment: "jsdom", globals: true, setupFiles: "./src/test/setup.ts" }`. `src/test/setup.ts` imports `@testing-library/jest-dom/vitest` (inside `src` so `tsc -b` picks up types).
- `package.json` scripts: keep `dev`, `build`, `lint`, `preview`; add `"test": "vitest run"`, `"test:watch": "vitest"`.
- Files: `src/main.tsx` (keep `StrictMode`), `src/index.css`, `src/App.tsx`, `src/api.ts` (types, `ApiError`, `apiFetch`, `fetchTodos`, `createTodo`, `updateTodo`, `deleteTodo`, `fetchHealth`), `src/components/AddTodoForm.tsx`, `src/components/TodoItem.tsx`, `src/components/StatusFooter.tsx`, `src/test/setup.ts`, `src/App.test.tsx` (optional `api.test.ts`).

### 5.2 Types and API helper

```ts
type Todo = { id: number; title: string; completed: boolean; created_at: string; updated_at: string };
type Health = { status: string; db: string };
```

- `apiFetch<T>(path, init)`: add JSON `Content-Type` only when a body is sent; 15s timeout via `AbortSignal.timeout(15000)` combined with an optional caller signal; network/timeout failures → `ApiError` with `status = null`, message `"Unable to reach the API"`.
- 204 → return `undefined` **without** parsing the body. Otherwise read `text()` and parse JSON safely.
- Non-ok → extract FastAPI `detail` (string or validation array) if possible, else `Request failed (<status>)`; throw `ApiError(status, message)`. Non-JSON error bodies (e.g. nginx 502 HTML) use the safe fallback message without crashing.
- Endpoint helpers: `fetchTodos(signal?)` → `GET /api/todos`; `createTodo(title)` → `POST /api/todos` `{title}`; `updateTodo(id, completed)` → `PATCH /api/todos/{id}` `{completed}`; `deleteTodo(id)` → `DELETE /api/todos/{id}`; `fetchHealth(signal?)` → `GET /api/health`.

### 5.3 Data flow and state rules

- On mount, load todos and health **independently**; a health failure must not block or affect todos.
- StrictMode-safe effects: `AbortController` + ignore guard; no synchronous `setState` at effect top that trips `react-hooks/set-state-in-effect` (define the async loader inside the effect or a stable helper). Initial state is loading.
- **List states:** loading → loading row, never empty state during load. Load error → error banner + Retry button, no empty state. Empty state only when loaded with 0 items. Loaded list → rows + counter `"X of Y done"` only when `Y > 0`.
- **Mutations are pessimistic (no optimistic UI):** add → `POST` returns `Todo` → prepend; toggle → `PATCH` returns `Todo` → replace by `id`; delete → `DELETE` 204 → remove. Input clears only on successful add and is kept on failure. Disable affected controls while their mutation is pending. Checkbox is controlled by server state and never flips on a failed PATCH.
- **Mutation errors:** separate banner (`role="alert"`, no dismiss button); cleared at the start of the next mutation attempt; never replaces the list/load-error state. Load errors and mutation errors are independent.
- **Health:** fetched once on mount; no polling. Footer states: loading `"Checking status…"`; 200 with `status === "ok"` and `db === "connected"` → `"API connected · DB connected"` (green dot); `ApiError` with status 503 → `"API connected · DB unavailable"` (amber dot); network/timeout/other → `"API unreachable"` (red dot). Text labels are always present (never color-only), `aria-live="polite"`, no host shown anywhere.

### 5.4 UI design system (light only)

Minimal polished design; Tailwind utility classes plus `@theme` tokens in `src/index.css`; set `color-scheme: light`; no dark theme. Accent `indigo-600`, success `emerald-500`, warning `amber-500`, danger `red-600`. Icons are inline SVG with `aria-hidden="true"`.

- **Page:** `bg-slate-50` (#f8fafc); centered single column `max-w-xl mx-auto px-4 py-10 sm:py-16`.
- **Header (above card):** indigo-600 rounded-xl square `h-10 w-10` with white check icon; wordmark `Todos` (`text-3xl font-semibold tracking-tight text-slate-900`); subtitle `Shared todo list` (`text-sm text-slate-500`).
- **Card:** `bg-white border border-slate-200 rounded-2xl shadow-sm p-5 sm:p-6 space-y-5`.
- **Add form:** input `h-11 rounded-xl border-slate-300 placeholder "What needs to be done?"`, `sr-only` label `New todo`, `maxLength={255}`, `focus-visible:ring-2` indigo-500, text `text-base`/`text-slate-900`; Add button `h-11 px-5 rounded-xl bg-indigo-600 text-white font-medium hover:bg-indigo-700 disabled:opacity-50 disabled:cursor-not-allowed`, disabled when `title.trim()` is empty or submitting; focus stays in the input after a successful add.
- **List rows:** `group flex items-center gap-3 py-3`, divider `border-slate-100`; checkbox `h-5 w-5 accent-indigo-600` with focus-visible ring; label wraps the title (`min-w-0 break-words text-slate-700`; completed → `line-through text-slate-400`). Delete icon button: `type="button"`, `h-9 w-9 rounded-lg text-slate-400 hover:text-red-600 hover:bg-red-50`, inline trash SVG (`aria-hidden`), `aria-label` set to `Delete "<title>"`. Hide delete on hover-capable devices only until hover/focus: `[@media(hover:hover)]:opacity-0 group-hover:opacity-100 group-focus-within:opacity-100 focus-visible:opacity-100` (always visible on touch; keyboard-accessible).
- **Loading row:** subtle placeholder/skeleton row (no spinner dependency); **Empty state:** centered `py-10`, slate-200 check-circle icon, `No todos yet`, `Add your first task above.`
- **Error banner:** `rounded-xl border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700`, `role="alert"`.
- **Footer (below card):** `text-xs text-slate-500 flex items-center justify-center gap-2`, with status dot and text label; `aria-live="polite"`.
- Every interactive element has a visible `focus-visible` ring; AA contrast.

### 5.5 Components and accessibility

- `App`: owns todos/health/loading/load-error/mutation-error/health states; renders header, card (`AddTodoForm`, list/loading/empty/error, counter), footer.
- `AddTodoForm`: controlled title input, client-side no-op on blank/whitespace submit, calls parent `onAdd`; disables button while pending; parent clears input only on success.
- `TodoItem`: row with controlled checkbox (`checked={todo.completed}`), title label, delete button; per-row pending disables checkbox and delete; calls parent `onToggle`/`onDelete`.
- `StatusFooter`: takes health state and renders the three states from §5.3.
- Keep types, API, and constants out of component files (`react-refresh/only-export-components`).
- ESLint/TS: `tsconfig.app.json` has `verbatimModuleSyntax`, `erasableSyntaxOnly`, `noUnusedLocals`; no `any`; use `import type`; tests import `describe/it/expect/vi` explicitly from `vitest` (or use typed globals) and import `@testing-library/jest-dom/vitest` via setup.

### 5.6 Frontend test plan (`vitest`, jsdom)

Mock global `fetch` with `vi.stubGlobal`, routing by URL + method; use `userEvent.setup()`. Cover: loading then list; empty state; add sends `POST {title}`, prepends new todo, clears input; whitespace-only keeps Add disabled; toggle sends `PATCH {completed:true}` and applies returned state; delete sends `DELETE` with no body and removes row (204 not parsed); load failure shows `role="alert"` + Retry refetches; failed add keeps input text and shows mutation error; failed toggle leaves checkbox state unchanged; footer connected / DB unavailable (503) / API unreachable (network) states; health failure does not block todos; optional long-title wrapping. `npm install` creates `node_modules` and updates `package-lock.json`.

## 6. Local Development & Verification Commands

- **Backend deps:** `cd backend && uv sync` (regenerates/updates `uv.lock`; commit lock changes).
- **Backend tests only:** `cd backend && uv run pytest`.
- **Frontend deps:** `cd frontend && npm install` (updates `package-lock.json`).
- **Frontend verification (all must pass):** `cd frontend && npm run lint && npm test && npm run build`.
- **Local run:** backend URL mode via `DATABASE_URL=sqlite:///./dev.db` (or local MariaDB) with `backend/.env.example` as reference; first run `DATABASE_URL=sqlite:///./dev.db uv run python -m backend.init_db`, then app at `DATABASE_URL=sqlite:///./dev.db uv run uvicorn backend.app:app --reload --port 8000` (uvicorn does not read `.env` automatically — export vars or pass `--env-file .env`); frontend `npm run dev` on 5173 proxies `/api` to `127.0.0.1:8000`. Secret mode needs real AWS/DB access and is not used for local SQLite tests.
- **DB bootstrap (AWS, after RDS/secret exist):** `cd backend && uv run python -m backend.init_db`.
- No backend lint/type-check/CI commands exist yet; do not claim they were run.

## 7. Deliberate Trade-offs & Known Gaps

- **Single-AZ RDS:** data tier is not HA; web and app tiers are HA across two AZs. Mitigate with backups/snapshots and planned maintenance.
- **No auth:** anyone can read, add, toggle, or delete the shared list. Future: Cognito/OIDC, per-user ownership checks, rate limiting.
- **No pagination:** the full list is returned and sorted in the DB, so it is unbounded. Future: cursor or limit cap.
- **No DB TLS:** traffic app→RDS is plain inside private subnets. Future: `DB_SSL_CA` + `require_secure_transport` on RDS.
- **No Alembic/migrations:** one-off `init_db` only creates the table; schema evolution needs a plan. Future: Alembic baseline and migrations.
- **Web EC2 in public subnets:** per user choice. Mitigate with no public IP, SG open only from public ALB SG, no SSH, SSM only if adopted; future private web tier + internal ALB/NAT.
- **HTTP web→app inside VPC:** deliberate simplification; TLS termination happens at the public ALB only.
- **RDS master user used by app:** broad privileges. Future: DML-only app user (`SELECT/INSERT/UPDATE/DELETE` on `todos`) with a separate secret.
- **AWS-managed KMS key:** no customer-managed key, key policy control, or KMS endpoint needed.
- **No WAF, manual provisioning/no IaC:** console/CLI setup is manual; future WAF and Terraform/CDK.
- **No backend lint/type checker/CI:** pytest only for now; ruff/mypy/CI are documented gaps.
- **Secrets rotation window:** a rotated secret leaves the cache stale until TTL expiry or the first 1045 forces a refresh; transient refresh failures may serve stale creds during the 30s cooldown. Persistent refresh failures surface as 503, not stale credentials.

## 8. Conventions for Agents

- Read `AGENTS.md` and this file before changing anything; follow `AGENTS.md` rules (use subagents, ask before DB schema changes, follow this UI design system, test changes).
- Keep code, tests, and this document consistent. Any change to API contract, schema, config/env vars, error shapes, architecture, or UI states requires updating `DESIGN.md` in the same task.
- Do not reintroduce notes code, `boto_demo.py` patterns (`profile_name="app-dev"`), hardcoded secrets/ARNs, or host fields in API output.
- Never log or embed secrets, passwords, raw secret JSON, SQL parameters, or credentials in tests; use fake values in tests.
- Run verification after changes: backend `cd backend && uv run pytest`; frontend `cd frontend && npm run lint && npm test && npm run build`; never assume code works untested.
- Keep responses concise; human docs live in `README.md` and `frontend/README.md` (maintained separately) — this file is the agent-facing source of truth.
