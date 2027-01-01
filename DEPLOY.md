# Manual EC2 Deployment Runbook (Golden AMIs for Auto Scaling)

Step-by-step console/shell guide to deploy the web tier (nginx + React build) and app tier (FastAPI + Uvicorn) on separate EC2 instances, then bake each into an AMI for use in Auto Scaling groups behind target groups.

Written to be followed from scratch — skip the phases/resources you already have.

**Assumptions**

- Region: `ap-southeast-2`
- Domain: `todos.example.com` (replace with your domain)
- Two Availability Zones
- Example CIDRs from a `10.0.0.0/16` VPC (replace with yours)
- Ubuntu Server **26.04 LTS (x86_64)** for both AMIs
- Instance type `t2.micro` (if the console rejects it for the 26.04 AMI, use `t3.micro`)

See `DESIGN.md` §3 for the target architecture and `README.md` for application details.

---

## 0. Foundations (build once, or skip what exists)

### 0.1 VPC and subnets

If starting from scratch:

- VPC `todos-vpc`, `10.0.0.0/16`, DNS hostnames + DNS resolution enabled.
- 2 AZs, 3 subnet pairs:

| Tier | Subnets | Route table |
|---|---|---|
| Public (web + builders) | `10.0.1.0/24`, `10.0.2.0/24` | `0.0.0.0/0` → Internet Gateway |
| Private app | `10.0.11.0/24`, `10.0.12.0/24` | local only (no NAT) |
| Private data | `10.0.21.0/24`, `10.0.22.0/24` | local only |

- Attach an Internet Gateway; public subnets should auto-assign public IPv4 (builders need it).

### 0.2 RDS + managed secret (skip if already in place)

- RDS for MariaDB, Single-AZ, subnet group = private data subnets, public access **No**.
- Initial database `todos`; credentials managed by Secrets Manager with 7-day rotation.
- SG `todos-rds-sg`: inbound `3306` from `todos-app-sg` only.
- Copy the **secret ARN** — needed on the app builder, in the IAM policy, and in the VPCE policy.
- Note: the RDS-managed secret contains only `username` and `password` — no `host`, `port`, or `dbname` — and is immutable (only RDS updates it). So `DB_NAME=todos` and `DB_HOST=<rds-endpoint-without-port>` are required (env fallbacks in `config.py`). `DB_PORT` is optional (default `3306`). The RDS endpoint is not secret, so it lives in env/user-data; the password never does.

### 0.3 Security groups

Create these SGs in `todos-vpc`:

| SG | Inbound | Outbound |
|---|---|---|
| `todos-alb-public-sg` | 80, 443 from `0.0.0.0/0` | 80 → `todos-web-sg` |
| `todos-web-sg` | 80 from `todos-alb-public-sg` | 80 → `todos-internal-alb-sg`; UDP/TCP 53 → `169.254.169.253/32` (VPC DNS) |
| `todos-internal-alb-sg` | 80 from `todos-web-sg` | 8000 → `todos-app-sg` |
| `todos-app-sg` | 8000 from `todos-internal-alb-sg` | 3306 → `todos-rds-sg`; 443 → `todos-vpce-sg`; UDP/TCP 53 → `169.254.169.253/32` |
| `todos-vpce-sg` | 443 from `todos-app-sg` | none needed |
| `todos-builder-sg` (temporary) | SSH 22 from **My IP** | Allow all (for internet clone/install) |

Outbound rules targeting another SG are set via **Destination → Security group**. The app SG is deliberately default-deny for internet egress; builders get internet via `todos-builder-sg` attached alongside.

### 0.4 IAM for the app tier

- IAM → Roles → Create role → AWS service → EC2 → name `todos-app-role`.
- Inline policy `todos-app-secret-read`:

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Action": "secretsmanager:GetSecretValue",
    "Resource": "<your RDS-managed secret ARN>"
  }]
}
```

- Create instance profile `todos-app-instance-profile` and add `todos-app-role`.
- Web tier needs no role (unless you later want SSM: add `AmazonSSMManagedInstanceCore` + SSM VPC endpoints).

### 0.5 Secrets Manager VPC endpoint

- VPC → Endpoints → Create endpoint → AWS services → `com.amazonaws.<region>.secretsmanager`.
- Subnets: both private **app** subnets; SG: `todos-vpce-sg`; **Enable DNS name** checked.
- Policy: Custom, restricted to:

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Principal": "*",
    "Action": "secretsmanager:GetSecretValue",
    "Resource": "<your RDS-managed secret ARN>"
  }]
}
```

- This must exist before testing the app builder — private DNS makes the builder resolve Secrets Manager to this endpoint too.

### 0.6 DNS and ACM (start early — validation is async)

- Public DNS can stay with your existing provider (e.g. **Cloudflare**) or use a Route 53 public hosted zone. A public Route 53 zone is **optional** when Cloudflare manages the domain; the **private** Route 53 zone for `app.internal` is still required later (§4.4).
- ACM → Request a public certificate → `todos.example.com` (your domain) in the **same region as the ALBs** → DNS validation → create the validation CNAME with your DNS provider → wait for **Issued**.
  - Cloudflare: add the CNAME as **DNS only (grey cloud)** — an orange-cloud record breaks ACM validation. Validation typically takes 1–10 minutes after the record resolves.
  - Route 53: use the validation CNAME that ACM provides (or "Create records in Route 53" if the zone is in the same account).

---

## 1. Bake the web AMI

### 1.1 Launch builder

EC2 → Launch instance:

- Name `todos-web-builder`, AMI **Ubuntu Server 26.04 LTS (x86_64)**, `t2.micro`.
- Key pair: create `todos-builder-key` (download `.pem` — builders only, never baked into AMIs).
- Network: `todos-vpc`, a **public** subnet, auto-assign public IP **Enable**.
- SGs: `todos-builder-sg`.
- Advanced → Metadata version: **V2 only (require tokens)**.
- Launch, then from your machine: `ssh -i todos-builder-key.pem ubuntu@<builder-public-ip>`.

### 1.2 Install nginx + build the SPA on the builder

```bash
sudo apt-get update
sudo apt-get install -y nginx git curl
sudo rm -f /etc/nginx/sites-enabled/default

# Node 20+ (NodeSource 24.x works; nvm is an alternative)
curl -fsSL https://deb.nodesource.com/setup_24.x | sudo -E bash -
sudo apt-get install -y nodejs

cd /tmp
git clone https://github.com/Sing-cs/aws-three-tier-web.git
cd aws-three-tier-web/frontend
npm ci
npm run build
```

If the repo is private, use a short-lived token/SSH deploy key — do not leave credentials on the instance.

### 1.3 Install the static files and nginx config

```bash
sudo rm -rf /usr/share/nginx/html/*
sudo cp -a /tmp/aws-three-tier-web/frontend/dist/. /usr/share/nginx/html/

sudo mkdir -p /etc/nginx/snippets
sudo tee /etc/nginx/snippets/security-headers.conf >/dev/null <<'EOF'
add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;
add_header Content-Security-Policy "default-src 'self'; connect-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'" always;
add_header X-Content-Type-Options "nosniff" always;
add_header Referrer-Policy "strict-origin-when-cross-origin" always;
add_header Permissions-Policy "camera=(), microphone=(), geolocation=()" always;
EOF
```

Create `/etc/nginx/sites-available/todos` containing the `server { ... }` block from `DESIGN.md` §3.4 (resolver `169.254.169.253`, `set $app_upstream app.internal`, `/api/` proxy, caching, `include` of the snippet in the server block and in every location that declares `add_header`). Then:

```bash
sudo ln -s /etc/nginx/sites-available/todos /etc/nginx/sites-enabled/todos
sudo nginx -t
sudo systemctl enable --now nginx
sudo systemctl reload nginx
curl -I http://localhost/          # expect 200
```

`/api/` requests will return 502 on the builder — `app.internal` doesn't exist yet. That's expected because nginx uses runtime DNS resolution.

### 1.4 Clean and stop

```bash
sudo rm -rf /tmp/aws-three-tier-web
history -c
sudo rm -f /home/ubuntu/.ssh/authorized_keys /root/.ssh/authorized_keys
sudo cloud-init clean --logs
sudo shutdown -h now
```

---

## 2. Bake the app AMI

### 2.1 Launch builder

- Name `todos-app-builder`, AMI Ubuntu Server 26.04 LTS (x86_64), `t2.micro`, key pair `todos-builder-key`.
- Network: **public** subnet, public IP enabled.
- SGs: **both** `todos-builder-sg` (SSH + internet) and `todos-app-sg` (RDS + Secrets Manager VPCE access). SG rules are additive, so this works.
- Advanced → IAM instance profile: `todos-app-instance-profile`; Metadata version: V2 only.
- SSH in as `ubuntu`.

### 2.2 Install runtime and code

```bash
sudo apt-get update
sudo apt-get install -y git curl ca-certificates python3 python3-venv

# uv, system-wide
curl -LsSf https://astral.sh/uv/install.sh | sudo env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh
uv --version

# Non-root service user
sudo useradd --system --create-home --shell /usr/sbin/nologin backend

# Code
cd /tmp
git clone https://github.com/Sing-cs/aws-three-tier-web.git
sudo mkdir -p /opt/backend
sudo cp -a /tmp/aws-three-tier-web/backend/. /opt/backend/
sudo chown -R backend:backend /opt/backend

# Production venv (dev deps excluded), pinned to system Python 3.12+
sudo -u backend -H bash -c 'cd /opt/backend && /usr/local/bin/uv sync --frozen --no-dev --python /usr/bin/python3'
/opt/backend/.venv/bin/uvicorn --version
```

### 2.3 systemd unit

`/etc/systemd/system/todos-backend.service`:

```ini
[Unit]
Description=Todos API (Uvicorn)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=backend
Group=backend
WorkingDirectory=/opt/backend
EnvironmentFile=/etc/todos/backend.env
ExecStart=/opt/backend/.venv/bin/uvicorn backend.app:app --host 0.0.0.0 --port 8000 --workers 1 --timeout-keep-alive 65 --proxy-headers --forwarded-allow-ips=<private-app-subnet-cidrs>
Restart=always
RestartSec=5
TimeoutStopSec=40
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
```

Replace `--forwarded-allow-ips` with your two **private app subnet** CIDRs, e.g. `10.0.11.0/24,10.0.12.0/24` (the internal ALB ENIs live there).

```bash
sudo systemctl daemon-reload
sudo systemctl enable todos-backend
```

### 2.4 Test with a temporary env file, then run `init_db` once

An RDS-managed secret (`rds!db-...`) contains only `username` and `password`, so `DB_HOST` is **required** (find it in RDS console → your DB → **Connectivity & security** → **Endpoint**, without the `:3306` suffix). `DB_PORT` is optional (default `3306`); `DB_NAME` is required for an RDS-managed secret. Never put the password in this file — it always comes from Secrets Manager.

```bash
sudo mkdir -p /etc/todos
sudo tee /etc/todos/backend.env >/dev/null <<'EOF'
DB_SECRET_ARN=arn:aws:secretsmanager:<region>:<account>:secret:<name>-<suffix>
AWS_REGION=ap-southeast-2
DB_HOST=todos-db.xxxxxx.<region>.rds.amazonaws.com
DB_PORT=3306
DB_NAME=todos
DB_SECRET_CACHE_TTL_SECONDS=3600
EOF
sudo chown root:backend /etc/todos/backend.env
sudo chmod 640 /etc/todos/backend.env

sudo systemctl start todos-backend
curl -s http://127.0.0.1:8000/healthz            # {"status":"ok"}
curl -i http://127.0.0.1:8000/api/health         # 200, db connected
sudo journalctl -u todos-backend -n 50 --no-pager

# One-time, idempotent schema bootstrap
sudo -u backend bash -c 'set -a; . /etc/todos/backend.env; set +a; cd /opt/backend && .venv/bin/python -m backend.init_db'
```

If `/api/health` returns 503, check in order: builder has `todos-app-sg` + profile, `todos-app-sg` outbound 3306→RDS SG and 443→VPCE SG, RDS SG inbound from app SG, VPCE DNS enabled and VPCE SG inbound 443 from app SG, `DB_SECRET_ARN`/`AWS_REGION`/`DB_HOST`/`DB_NAME` correct (`host is missing` means neither the secret nor `DB_HOST` provided a host).

### 2.5 Remove environment-specific file, clean, stop

```bash
sudo systemctl stop todos-backend
sudo rm -f /etc/todos/backend.env        # injected by launch template user-data at boot
sudo rm -rf /tmp/aws-three-tier-web
history -c
sudo rm -f /home/ubuntu/.ssh/authorized_keys /root/.ssh/authorized_keys
sudo cloud-init clean --logs
sudo shutdown -h now
```

The unit stays **enabled**; on boot without the env file it will fail/retry briefly until user-data writes `/etc/todos/backend.env` and restarts it.

---

## 3. Create the AMIs

For each stopped builder:

1. EC2 → Instances → select instance → Actions → Image and templates → **Create image**.
2. Name `todos-web-2026-01-01` / `todos-app-2026-01-01`, description, leave "No reboot" (already stopped) → Create image.
3. EC2 → AMIs → wait for state **available**.
4. Terminate both builders; delete the `todos-builder-key` key pair (and `todos-builder-sg` if no longer baking).

---

## 4. Target groups, ALBs, DNS

### 4.1 Target groups

EC2 → Target Groups → Create:

| Setting | `todos-web-tg` | `todos-app-tg` |
|---|---|---|
| Target type | Instances | Instances |
| Protocol / port | HTTP / 80 | HTTP / 8000 |
| VPC | `todos-vpc` | `todos-vpc` |
| Health check protocol/path | HTTP `/` | HTTP `/healthz` |
| Advanced health check | healthy 2, unhealthy 3, interval 15s, timeout 5s, success 200 | same |
| Deregistration delay | 45s | 45s |
| Stickiness | off | off |

### 4.2 Public ALB

EC2 → Load Balancers → Create → Application Load Balancer:

- Name `todos-public-alb`, **Internet-facing**, IPv4, VPC `todos-vpc`, public subnets in both AZs, SG `todos-alb-public-sg`.
- Listener HTTPS `:443` → forward to `todos-web-tg`; certificate = ACM cert; security policy TLS 1.2+ (e.g. `ELBSecurityPolicy-TLS13-1-2-2021-06`).
- Add listener HTTP `:80` → Redirect to HTTPS `:443`, status 301.
- Attributes: idle timeout `60` (default).

### 4.3 Internal ALB

- Name `todos-internal-alb`, **Internal**, VPC `todos-vpc`, **private app** subnets in both AZs, SG `todos-internal-alb-sg`.
- Listener HTTP `:80` → forward to `todos-app-tg`.
- Idle timeout `60`.

### 4.4 Route 53 (private `app.internal`) and public DNS

The web tier's nginx proxies `/api/` to `http://app.internal`, so the private hosted zone is **required** — without it nginx returns **502 Bad Gateway** on `/api/*` even when both ASGs are healthy.

**Private hosted zone (required)**

1. VPC → Your VPCs → `todos-vpc` → Actions → Edit VPC settings → enable **DNS resolution** and **DNS hostnames** (private hosted zones and the VPC resolver `169.254.169.253` need both).
2. Route 53 → Hosted zones → **Create hosted zone**:
   - Domain name: `internal`
   - Type: **Private hosted zone for VPC**
   - VPC: `todos-vpc`, region matching the ALBs
   - Create. Confirm the hosted zone shows `todos-vpc` under **Associated VPCs**.
3. In the `internal` zone → **Create record**:
   - Record name: `app` (becomes `app.internal`)
   - Record type: `A`
   - **Alias** enabled
   - Route traffic to: **Alias to Application and Classic Load Balancer** → region → `todos-internal-alb` DNS name
   - Routing policy: Simple → Create.
4. Security groups that make the name usable from web instances:
   - `todos-web-sg` outbound **UDP/TCP 53 → `169.254.169.253/32`** (VPC DNS resolver)
   - `todos-web-sg` outbound **TCP 80 → `todos-internal-alb-sg`**
   - `todos-internal-alb-sg` inbound **TCP 80 from `todos-web-sg`**; outbound **TCP 8000 → `todos-app-sg`**
5. Verify from a web/app instance (or a temporary debug instance in a web subnet): `getent hosts app.internal` should return the internal ALB's private IPs; `curl -i http://app.internal/api/health` should return 200.

Alternative without the private zone: change nginx `set $app_upstream` to the internal ALB's DNS name and rebuild the web AMI. The `internal` private hosted zone is the documented design because ALB IPs change and it keeps the config readable.

**Public DNS (choose one)**

- **Cloudflare (no Route 53 public zone needed):**
  - DNS → Records → Add record: Type `CNAME`, Name `todos` (or `three-tier-web`), Target `<todos-public-alb DNS name>` (e.g. `three-tier-web-public-alb-123456789.ap-southeast-2.elb.amazonaws.com`), Proxy status **DNS only (grey cloud)**, TTL Auto.
  - Keep the ACM validation CNAME grey-clouded too.
  - If you want the orange cloud (proxied): set SSL/TLS mode to **Full (strict)** and replace `0.0.0.0/0` in `todos-alb-public-sg` with Cloudflare's published IP ranges on 443/80.
  - Test: `curl -i https://todos.example.com/` and `curl -i https://todos.example.com/api/health`.
- **Route 53 (alternative):**
  - Create a public hosted zone for your domain (or use the existing one), point the registrar's NS records at the Route 53 name servers, then create record `todos` type `A`, Alias → Application and Classic Load Balancer → `todos-public-alb`. If the zone is `example.com`, this is `todos.example.com`.

**Verify the whole public path**

```bash
curl -i https://todos.example.com/                 # 200, Vite index.html with security headers
curl -i https://todos.example.com/api/health       # 200 {"status":"ok","db":"connected"}
```

`https://<public-alb-dns-name>` will show a certificate warning/error because the ACM cert is for your domain, not the ALB hostname — use the custom domain (or `curl -k` for ALB-DNS testing only).

---

## 5. Launch templates

EC2 → Launch Templates → Create launch template.

**Web — `todos-web-lt`**

- AMI `todos-web-2026-01-01`; instance type `t2.micro`; key pair: proceed without.
- Network settings: SG `todos-web-sg`; auto-assign public IP **Disable**; subnet: don't specify.
- Advanced: IAM instance profile none; Metadata version **V2 only**; hop limit 1. No user data.

**App — `todos-app-lt`**

- AMI `todos-app-2026-01-01`; instance type `t2.micro`; key pair: proceed without.
- Network settings: SG `todos-app-sg`; auto-assign public IP **Disable**.
- Advanced: IAM instance profile `todos-app-instance-profile`; Metadata version **V2 only**; hop limit 1.
- User data (cloud-init on Ubuntu):

```yaml
#cloud-config
write_files:
  - path: /etc/todos/backend.env
    owner: "root:backend"
    permissions: "0640"
    content: |
      DB_SECRET_ARN=arn:aws:secretsmanager:<region>:<account>:secret:<name>-<suffix>
      AWS_REGION=ap-southeast-2
      DB_HOST=todos-db.xxxxxx.<region>.rds.amazonaws.com
      DB_PORT=3306
      DB_NAME=todos
      DB_SECRET_CACHE_TTL_SECONDS=3600
runcmd:
  - systemctl restart todos-backend
```

(`backend.env` contains only the secret ARN/region, the RDS endpoint host/port, and the DB name — never credentials. The role + instance profile supply AWS permissions; Secrets Manager supplies the username/password from the RDS-managed secret. `DB_HOST` is required because that secret has no `host` key; never put the password in this file or user-data.)

---

## 6. Auto Scaling groups

EC2 → Auto Scaling Groups → Create Auto Scaling group.

| Setting | `todos-web-asg` | `todos-app-asg` |
|---|---|---|
| Launch template | `todos-web-lt` | `todos-app-lt` |
| VPC / subnets | public subnets in both AZs | private app subnets in both AZs |
| Load balancing | attach existing ALB target group `todos-web-tg`; turn on ELB health checks | attach `todos-app-tg`; ELB health checks on |
| Health check grace | 60s | 90s |
| Group size | desired 2, min 2, max 4 | desired 2, min 2, max 4 |
| Tags | `Name=todos-web-instance` (propagate) | `Name=todos-app-instance` (propagate) |

Optional: target-tracking policy on average CPU 50%. Cross-zone is on by default.

---

## 7. Verify

1. Target groups page: both TGs show 2 healthy targets (give app instances ~1–3 min after user-data runs).
2. `curl -i https://todos.example.com/api/health` → `200 {"status":"ok","db":"connected"}`.
3. Open `https://todos.example.com`, add/toggle/delete a todo.
4. Termination test: terminate one instance per ASG; ASG launches a replacement from the AMI, re-registers, becomes healthy without manual steps.
5. Updating later: rebuild the relevant AMI → create a new launch template version pointing at it → ASG → Instance refresh (start, min healthy 50–100%), or edit the ASG to the new version.

## Things that trip people up

- **Don't bake network/SG/IAM/env values that vary**: subnets, public IP, SG, instance profile are launch-time. The app env file is written by user-data.
- **`init_db` must run once before the API serves `/api/todos`**; `/api/health` only runs `SELECT 1` and can be green before the table exists. During the bake is the natural place.
- **Remove builder `authorized_keys`, shell history, and temp env files** before creating the AMI; no builder keys or credentials end up in the image.
- **Private web/ALB test on the builder**: only `GET /` works locally; `/api/` returns 502 until `app.internal` exists.
- **`/api/*` returns 502 from nginx in production**: public ALB → web tier works (`GET /` is 200) but nginx cannot resolve/reach `app.internal`. Check: private hosted zone `internal` associated with `todos-vpc` and `app` alias record → internal ALB; VPC DNS resolution/hostnames enabled; `todos-web-sg` outbound 53 → VPC resolver and 80 → `todos-internal-alb-sg`; internal ALB listener HTTP 80 → `todos-app-tg`. A 503 usually means the internal ALB is reachable but the app target group has no healthy targets.
- **No SSH/SSM into production instances by design**; runtime troubleshooting means CloudWatch (optional agent) or temporarily adding SSM (`AmazonSSMManagedInstanceCore` + ssm/ssmmessages/ec2messages interface endpoints, plus S3 gateway endpoint — app tier has no internet path).
