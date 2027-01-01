# AWS Three-Tier Web App — Architecture & Solution Brief

Job-interview-ready overview of the deployed architecture: diagram, request flow, cost inventory, cost estimate, architectural characteristics, trade-offs, and talking points.

- **Workload:** shared todo-list SPA + REST API (React/Vite frontend, FastAPI backend, MariaDB data tier)
- **Region:** `ap-southeast-2` (Sydney) · **Domain:** `three-tier-web.kelviniu.com` (Cloudflare DNS)
- **Deployment:** golden AMIs baked per tier, launched by Auto Scaling groups behind Application Load Balancers
- **IaC status:** manual console/CLI build (see "Production hardening / roadmap")

---

## 1. Architecture Diagram

```mermaid
flowchart TB
    USER["Browser"]

    subgraph EDGE["Public edge / DNS"]
        CF["Cloudflare DNS<br/>CNAME three-tier-web → Public ALB<br/>(DNS only / grey cloud)"]
        ACM["AWS Certificate Manager<br/>public cert for three-tier-web.kelviniu.com"]
    end

    subgraph VPC["VPC 10.0.0.0/16 · 2 Availability Zones · DNS resolution + hostnames enabled"]
        direction TB

        subgraph PUB["Public subnets (AZ-a, AZ-b)"]
            ALB["Public ALB<br/>HTTPS :443 → todos-web-tg<br/>HTTP :80 → 301 HTTPS<br/>TLS 1.2+ · idle timeout 60s"]
            WEBASG["Web Auto Scaling Group<br/>2× t2.micro · Ubuntu 26.04 AMI<br/>nginx :80 serving Vite SPA<br/>/api/ reverse proxy → app.internal"]
        end

        subgraph APPPRIV["Private app subnets (AZ-a, AZ-b)"]
            IALB["Internal ALB (scheme: internal)<br/>HTTP :80 → todos-app-tg"]
            APPASG["App Auto Scaling Group<br/>2× t2.micro · Ubuntu 26.04 AMI<br/>Uvicorn :8000 · FastAPI (1 worker)"]
            VPCE["Secrets Manager Interface VPC Endpoint<br/>ENI per AZ · private DNS enabled"]
        end

        subgraph DATAPRIV["Private data subnets"]
            RDS[("Amazon RDS for MariaDB<br/>Single-AZ · database todos · table todos")]
        end

        R53["Private Route 53 zone: internal<br/>app.internal (alias A) → Internal ALB"]
    end

    IAM["IAM Role + Instance Profile<br/>secretsmanager:GetSecretValue on one secret<br/>credentials via IMDSv2"]
    SM["AWS Secrets Manager<br/>RDS-managed master secret<br/>auto-rotation every 7 days"]
    ECR["CloudWatch (optional)<br/>logs · metrics · alarms"]

    USER -->|"HTTPS 443"| CF
    CF --> ALB
    ACM -.->|"TLS cert"| ALB
    ALB -->|"HTTP :80 (web SG only)"| WEBASG
    WEBASG -->|"DNS lookup app.internal (UDP/TCP 53)"| R53
    R53 -.->|"private IPs"| IALB
    WEBASG -->|"HTTP :80 (internal ALB SG only)"| IALB
    IALB -->|"HTTP :8000 (app SG only)"| APPASG
    APPASG -->|"MySQL 3306 (RDS SG only)"| RDS
    APPASG -->|"HTTPS 443 GetSecretValue"| VPCE
    VPCE --> SM
    SM -.->|"username + password"| APPASG
    APPASG -.->|"instance role credentials"| IAM
    WEBASG -.->|"no AWS permissions"| IAM
    RDS -.->|"managed by RDS"| SM
    WEBASG -. "logs" .-> ECR
    APPASG -. "logs" .-> ECR
```

### Request flow (happy path)

1. Browser resolves `three-tier-web.kelviniu.com` via **Cloudflare DNS** (CNAME → public ALB, DNS-only).
2. **Public ALB** terminates TLS on `:443` with the ACM certificate and forwards to `todos-web-tg` (`:80`). `:80` redirects 301 to HTTPS.
3. **Web ASG** nginx serves the Vite build (`/usr/share/nginx/html`, SPA fallback, immutable hashed assets, security headers).
4. For `/api/*`, nginx resolves `app.internal` at request time through the VPC resolver (`169.254.169.253`), via the **Route 53 private hosted zone `internal`**, and proxies over HTTP to the **internal ALB**.
5. **Internal ALB** forwards to `todos-app-tg` (`:8000`) → **App ASG** running FastAPI/Uvicorn.
6. App connects to **RDS MariaDB** on `:3306` and fetches DB credentials from **Secrets Manager** through the interface **VPC endpoint** on `:443` (using instance-profile credentials delivered over IMDSv2).

### Database credential flow (rotation-safe)

```text
App starts / cache TTL (default 1h) expires / MySQL error 1045
  → boto3 SecretsManager.GetSecretValue (instance profile via IMDSv2)
  → resolves secretsmanager.ap-southeast-2.amazonaws.com via VPC private DNS
  → Secrets Manager interface VPC endpoint (private app subnets) → Secrets Manager
  → RDS-managed secret returns username + password
  → RDS endpoint (DB_HOST) + port (DB_PORT) + DB_NAME from launch-template user-data
  → connection-creator retries: 1045 = refresh once then retry; 2003/2006/2013 = backoff 0.25s/0.5s; other errors fail fast
  → transient AWS failure = serve cached creds for 30s cooldown; fatal/forced failure = 503 generic
```

No credentials, database passwords, private keys, or environment-specific secret values are baked into the AMIs.

---

## 2. Components & Responsibilities

| Layer | Component | Responsibility |
|---|---|---|
| DNS / TLS | Cloudflare DNS | Public CNAME to public ALB; ACM validation CNAME (DNS only) |
| DNS / TLS | AWS ACM | Public TLS cert for `three-tier-web.kelviniu.com`, auto-renewed |
| Edge | Public ALB + `todos-web-tg` | HTTPS termination, HTTP→HTTPS redirect, health checks `GET /`, load balancing to web ASG |
| Web tier | Web ASG (`todos-web-asg`) + launch template + golden AMI | 2× Ubuntu 26.04 instances in public subnets, no public IP, nginx serving SPA + proxying `/api/` |
| Internal routing | Route 53 private zone `internal` + `app.internal` | Stable DNS name for the internal ALB (ALB IPs change) |
| Internal LB | Internal ALB + `todos-app-tg` | Internal HTTP load balancing to app ASG, health checks `GET /healthz` |
| App tier | App ASG (`todos-app-asg`) + launch template + golden AMI | 2× Ubuntu 26.04 instances in private app subnets, systemd-managed uvicorn/FastAPI, user-data writes non-secret env file |
| Compute networking | VPC, public/private app/data subnets, IGW, route tables, 6 SGs | Network isolation and least-privilege SG chain; private tiers have no internet path (no NAT) |
| Data tier | RDS for MariaDB (`todos`) | Relational store, Single-AZ, private data subnets, no public access |
| Secrets | Secrets Manager RDS-managed secret | Rotating master credentials (every 7 days, managed by RDS, immutable secret) |
| Secrets path | Secrets Manager interface VPC endpoint | Private connectivity to Secrets Manager, endpoint policy restricted to `GetSecretValue` on one secret |
| Identity | IAM role + instance profile (`todos-app-instance-profile`) | EC2 trust, single inline permission `secretsmanager:GetSecretValue` on one secret ARN; web tier has no role |
| Compute API | IMDSv2 (required, hop limit 1) | Delivers instance-profile credentials and metadata to the app process |
| App config | Launch template user-data (cloud-init) | Writes `/etc/todos/backend.env` with `DB_SECRET_ARN`, `AWS_REGION`, `DB_HOST`, `DB_PORT`, `DB_NAME`; restarts service |

---

## 3. Cost Inventory

### 3.1 What costs money

| Cost item | Charged by | Driver |
|---|---|---|
| Application Load Balancers (×2: public + internal) | Hourly per ALB + LCU-hours | Fixed existence cost per ALB, plus new/active connections, processed bytes, rule evaluations |
| EC2 instances (×4 × `t2.micro`) | On-demand hourly (or Savings Plan/RI) | Instance-seconds while running |
| EBS root volumes (×4, gp3) | Provisioned GB-month | Volume size per instance |
| EBS snapshots (web AMI + app AMI, plus any retained builders) | Snapshot GB-month | Stored AMI backing snapshots (incremental) |
| RDS for MariaDB | Instance-hour + storage GB-month + backups beyond provisioned + data transfer | Instance class, allocated storage, retention |
| Secrets Manager | Per secret per month + API request charges | 1 RDS-managed secret + negligible `GetSecretValue` calls (cached) |
| Secrets Manager interface VPC endpoint | Per AZ-hour + data processing | 2 AZ ENIs, ~2 × 730 h/month |
| Route 53 private hosted zone (`internal`) | Per hosted zone per month + query charges | 1 private zone, negligible private queries |
| Data transfer | Internet egress from ALB; cross-AZ data transfer | ALB→internet responses; cross-AZ hops (web↔internal ALB↔app↔RDS) |
| CloudWatch (optional, if enabled) | Logs ingestion/storage, custom metrics, alarms, dashboards | Not enabled by default in this build; recommended for production |
| Cloudflare (optional) | Plan subscription | Free plan used (DNS-only); Pro is optional |
| Public IPv4 addresses (none on final instances) | Hourly per public IPv4 | Builders only (temporary); production web/app instances have no public IP |
| NAT Gateway (not used) | Hourly + data processing | Deliberately avoided — app tier has no internet path; Secrets Manager uses a VPCE |
| AWS WAF, Shield Advanced (not used) | Per rule/ACL or subscription | Optional hardening |

### 3.2 What is free (no direct charge)

VPC, subnets, internet gateway, route tables, security groups, network ACLs, Elastic IPs (none used), target groups, ALB listeners/rules, Auto Scaling groups, launch templates, IAM roles/policies/instance profiles, EC2 key pairs, IMDSv2, ACM public certificates attached to ALB, Route 53 public hosted zone (not used here — Cloudflare is public DNS), inbound internet data transfer.

### 3.3 Monthly cost estimate

**Assumptions** (approximate on-demand list prices for `ap-southeast-2`, USD, 730 hours/month, low demo traffic <10 GB/month, no AWS Free Tier discount, no Savings Plans, Cloudflare Free, CloudWatch disabled; verify with AWS Pricing Calculator):

- 4 × `t2.micro` EC2 (2 web + 2 app), 10 GB gp3 root volume each
- 2 Application Load Balancers with minimal LCU usage
- 1 × RDS MariaDB `db.t4g.micro` Single-AZ, 20 GB gp3 storage
- 1 RDS-managed Secrets Manager secret, 1 interface VPC endpoint across 2 AZs
- 1 private Route 53 hosted zone, ACM cert attached to ALB
- 2 custom AMIs (~20 GB snapshots total)

| Cost item | Basis | Est. USD / month |
|---|---|---:|
| 2 × ALB hourly | 2 × ~$0.029/h × 730 h | ~$42 |
| ALB LCU usage | low traffic | ~$1–3 |
| 4 × EC2 `t2.micro` | 4 × ~$0.015/h × 730 h | ~$44 |
| EBS gp3 root volumes | 40 GB × ~$0.096/GB-mo | ~$4 |
| AMI EBS snapshots | ~20 GB incremental × ~$0.05/GB-mo | ~$1 |
| RDS `db.t4g.micro` Single-AZ (`db.t3.micro` adds ~$3) | ~$0.022/h × 730 h | ~$16 |
| RDS storage (gp3) | 20 GB × ~$0.138/GB-mo | ~$3 |
| RDS automated backups | within provisioned storage (assumed) | ~$0 |
| Secrets Manager secret + requests | $0.40/secret + negligible requests | ~$0.50 |
| Secrets Manager interface VPC endpoint | 2 AZ × ~$0.014/AZ-h × 730 h | ~$20 |
| Route 53 private hosted zone | $0.50/zone + negligible queries | ~$0.50 |
| ACM certificate | attached to ALB | $0 |
| Cloudflare DNS | Free plan (Pro optional ~$20) | $0 |
| Data transfer | low internet egress + cross-AZ | ~$2–5 |
| **Total (baseline)** | | **≈ $133–140 / month (~$4.50/day)** |
| Optional CloudWatch logs/alarms | if enabled | +$0–5 |
| Optional Cloudflare Pro | if enabled | +$20 |

**Cost drivers:** the two ALBs (~32%), four EC2 instances (~32%), the 2-AZ Secrets Manager VPC endpoint (~15%), and RDS (~14%). The VPC endpoint and ALBs are fixed hourly costs even at zero traffic — the app's no-NAT, private-secrets design trades a NAT Gateway (~$32+/month + data) for the VPCE (~$20/month) and avoids public egress from the app tier.

**One-time costs:** no setup/licensing fees; only incremental AMI snapshot storage. Non-infrastructure costs are engineering time (see §4.4). Delete ALBs/ASGs/RDS/VPCE when not in use to stop hourly charges; keep AMI snapshots if you want to relaunch cheaply.

**Ways to reduce cost (trade-offs):**
- Set ASG min/desired to 1 (or 1 web / 1 app) → saves ~$22/month but loses two-AZ HA.
- Use `t3.micro`/`t4g.micro` with Savings Plans/Reserved Instances for longer runs; ARM (`t4g`) requires arm64 AMIs.
- Replace the internal ALB with an alternative internal routing/load-balancing approach (e.g., service discovery + app-level or nginx upstream list) — complex and loses managed health checks; not recommended for a learning reference.
- Single-AZ deployment would remove cross-AZ transfer and could cut endpoint hours; not HA.
- Teardown after demo is the biggest saving: ~$4.50/day while running.

**Production cost delta to expect:** Multi-AZ RDS roughly doubles RDS cost (+~$16/month); WAF adds ~$6–10+/month; centralized logging/alarms +$5–15/month; larger `t3.small`/`t3.medium` instances and higher desired capacity scale linearly; NAT Gateway +~$32/month if adopted for private web tier/patching.

---

## 4. Solution Architect Briefing

### 4.1 Architecture characteristics (quality attributes)

| Characteristic | How it is achieved | Notes / limits |
|---|---|---|
| **Three-tier separation** | Public web tier (nginx/SPA), private app tier (FastAPI), private data tier (RDS) in distinct subnets | Clear blast-radius boundaries and SG chain |
| **High availability (tier 1–2)** | Web ASG and App ASG span 2 AZs; public and internal ALBs span 2 AZs; ALB health checks + ASG replacement | Web/app survive single-AZ or single-instance failure |
| **Data tier availability** | RDS Single-AZ | Deliberate trade-off: data AZ outage causes downtime; production fix is Multi-AZ |
| **Statelessness / horizontal scale** | No server sessions; todos in RDS; 1 uvicorn worker per instance; ASG can add instances | Connection pool per instance 2+3 overflow; RDS `max_connections` becomes limiting factor at scale |
| **Self-healing** | ALB target health checks (`/` web, `/healthz` app) + ASG ELB health checks on, grace 60s/90s; `Restart=always` | Liveness endpoints deliberately do not touch DB, avoiding fleet replacement storms during DB blips |
| **Security — network** | Only public ALB internet-exposed (443/80); web instances no public IP and SG only from ALB SG; app/data private subnets with no internet route (no NAT); strict SG references | Web→app is plain HTTP inside VPC (deliberate simplification) |
| **Security — identity & secrets** | Separate app instance profile with only `secretsmanager:GetSecretValue` on one ARN; IMDSv2 required, hop limit 1; no SSH/SSM by default; no AWS permissions on web tier | Secrets never baked into AMI/user-data; endpoint policy also restricted |
| **Credential rotation resilience** | RDS-managed secret rotates every 7 days; TTL cache (1h), single-flight refresh, reactive refresh on MySQL 1045, bounded connection retries, 30s stale fallback for transient AWS errors | No restarts or duplicated writes; forced refresh never serves stale creds |
| **Transport security** | TLS 1.2+ at public ALB, HTTP→HTTPS 301, HSTS, CSP, nosniff, Referrer-Policy, Permissions-Policy at nginx | App→RDS plain (no DB TLS) — future hardening |
| **Performance / startup** | Golden AMIs pre-install nginx/venv/code; boot just starts services (~seconds); user-data writes non-secret env; keep-alive 65s > ALB idle 60s | Fast scale-out and instance replacement; no runtime `npm install`/`pip install` |
| **Operational simplicity** | Two AMIs + two launch templates; no containers/orchestrator; systemd services; nginx + uvicorn | Updates require AMI rebuild + LT version + ASG instance refresh (manual today) |
| **Observability** | Liveness `/healthz`, `/health`; readiness `/api/health`; request IDs (`X-Request-ID`); systemd journal/nginx logs on instances | No centralized CloudWatch agent/dashboards/alarms by default — known gap |
| **Cost profile** | Low fixed compute (4 burstable instances), no NAT, serverless-free control plane, pay-per-hour ALBs/VPCE | ~$135/month baseline; fixed hourly components dominate at low traffic |
| **Deployability / repeatability** | Golden AMI pattern (immutable infrastructure), launch templates, cloud-init for non-secret config | Manual console build today; Terraform/CDK + CI/CD are natural next steps |

### 4.2 When to use this architecture

- Small-to-medium **internal or low-to-moderate traffic** web apps: SPA + synchronous REST API + relational database.
- Teams that want **explicit, inspectable infrastructure** on EC2 without container orchestration or serverless lock-in.
- Workloads with **private backend and database tiers**, least-privilege IAM, and managed credential rotation as baseline requirements.
- **Reference/learning architecture** for classic AWS three-tier design: VPC subnets, ALB, ASG, golden AMIs, private DNS, VPC endpoints, RDS-managed secrets.
- Environments where **no NAT** is desired to cut cost and remove app-tier internet egress.

### 4.3 When NOT to use / choose another pattern

| Scenario | Better fit | Why |
|---|---|---|
| Spiky, unpredictable, internet-scale traffic | Serverless (API Gateway/Lambda/Aurora Serverless) or containers (ECS/EKS/Fargate) + CDN | ASG/ALB scale slower and per-hour fixed cost dominates at low/medium; RDS Single-AZ is a bottleneck |
| Frequent continuous deployments (many/day) | Containers + CI/CD (ECS/EKS/Elastic Beanstalk), blue/green | Golden AMI rebuild + LT update is minutes-to-tens-of-minutes per tier and not built into this manual setup |
| Strict HA/SLA on data tier | Multi-AZ RDS / Aurora; multi-region DR | Single-AZ RDS is a single point of failure |
| Microservices/large engineering org | ECS/EKS, service mesh, API gateway | Two-tier monolith design is simpler but not intended for many services |
| Built-in auth, WAF, rate limiting required day 1 | Add Cognito/OIDC, WAF, API throttling | Current app has no auth, no WAF (known gaps) |
| Very small demo/personal project | Single EC2 / Lightsail / Elastic Beanstalk | Two ALBs + VPCE (~$65/month fixed) are expensive for a hobby demo |

### 4.4 Why use this architecture (benefits and trade-offs)

**Benefits**
- **Clear tier isolation:** browser touches only the public ALB and nginx; app and DB have no internet path; each tier has its own SG boundary.
- **Self-healing and HA for stateless tiers:** ALB health checks + ASG replacement + multi-AZ; broken app processes are replaced, not left running.
- **Secrets done right for EC2:** RDS-managed rotation, IMDSv2 instance profile, least-privilege IAM, VPC endpoint with private DNS — no static keys or baked credentials.
- **Fast, immutable scale-out:** golden AMIs boot in seconds; code/runtime installs happen once at build time; new instances are identical.
- **No NAT, private DNS, same-origin API:** app tier needs no internet; nginx `app.internal` keeps internal ALB reachable without hardcoded IPs; SPA has no CORS because API is same-origin under `/api/`.
- **Cost-aware:** burstable instances and no NAT; only pay for two ALBs and VPCE as fixed overhead. Easy to tear down.

**Trade-offs / known gaps (be explicit in interviews)**
- RDS Single-AZ (not HA); DB TLS disabled; app uses RDS master user (not DML-only app user).
- No authentication on the todo list; no WAF/rate limiting; no pagination.
- Manual provisioning (no IaC); manual AMI/LT updates (no CI/CD); no centralized logging/metrics/alarms by default.
- Golden AMI updates take time and require instance refresh; no blue/green or canary by default.
- Plain HTTP between web and internal ALB inside VPC; TLS terminates at public ALB only.
- Secrets endpoint is in private app subnets; builder needs temporary internet + app SG/profile (not baked into AMI).
- Two ALBs and the VPCE are fixed costs even at zero traffic; no cost optimization like Savings Plans in baseline.

### 4.5 Implementation time estimate (manual console build)

| Phase | Typical time (experienced AWS engineer) |
|---|---:|
| VPC/subnets/SGs/IAM/VPCE/RDS + managed secret | 2–3 h (plus ~10–20 min RDS provisioning wait) |
| ACM cert request + DNS validation + Cloudflare CNAME | 30–60 min (validation wait minutes) |
| Web builder: install nginx, build SPA, config, test, clean, create web AMI | 1–1.5 h |
| App builder: Python/uv setup, systemd, env test, `init_db`, clean, create app AMI | 1–1.5 h |
| Target groups, public/internal ALBs, private Route 53 zone, launch templates, ASGs, Cloudflare record | 1.5–2.5 h |
| Verification, failure/replacement test, troubleshooting | 1–2 h |
| **Total hands-on** | **≈ 7–10 hours → 1–2 working days** |

First-time/learning build is typically 2–3 days due to IAM/SG/DNS/secret-shape debugging. Add ~2–4 days to codify as Terraform/CDK, and ~3–5 days for CI/CD image pipeline + centralized observability + hardening (Multi-AZ RDS, WAF, SSM, auth).

### 4.6 Interview talking points

**"Walk me through a request."**
Cloudflare DNS → public ALB TLS termination → `todos-web-tg` → nginx serves SPA; `/api/*` proxied to `app.internal` (private Route 53 alias → internal ALB) → `todos-app-tg` → uvicorn/FastAPI → RDS; credentials from Secrets Manager over the interface VPC endpoint using the instance profile.

**"Why two load balancers?"**
Public ALB is internet-facing and terminates TLS; internal ALB is private and load-balances the app tier so the app SG accepts traffic only from the internal ALB. It keeps the app tier private, decouples web and app scaling, and gives managed health checks for both tiers. ALB ENIs can change IPs, so private DNS `app.internal` provides a stable name.

**"How does the app get database credentials?"**
Instance profile (least privilege: `GetSecretValue` on one secret ARN only) via IMDSv2 → Secrets Manager through the VPC endpoint; RDS-managed secret rotates every 7 days; TTL cache + single-flight refresh; MySQL 1045 triggers a forced refresh; transient AWS failures fall back to cached credentials for 30s; fatal/forced failures return 503 without leaking details. Credentials never touch the AMI/user-data.

**"What happens if an AZ fails?"**
Public/internal ALBs and both ASGs span two AZs; surviving instances stay healthy and serve traffic, ASG launches replacements in the healthy AZ. RDS is Single-AZ, so a failure of the data AZ causes downtime until the instance recovers/fails over — the known gap fixed by Multi-AZ RDS.

**"How do you deploy a new version?"**
Build/test → bake new tier AMI → create a new launch-template version → ASG instance refresh (start with min healthy 50–100%) or blue/green at the ASG level; old AMIs deregistered after verification. Current bottleneck is manual AMI build; next step is CI/CD producing AMIs and automated instance refresh.

**"How would you scale it?"**
Add ASG target-tracking (~50% average CPU or ALB request count) on web/app ASGs; raise desired/min/max; scale RDS vertically or add read replicas/caching; consider CloudFront for static assets to offload nginx/ALB. Note per-instance DB pool 2+3 means concurrency is bounded by RDS `max_connections`.

**"What are the single points of failure?"**
RDS Single-AZ, single region, manual ops (no IaC/CI-CD), no WAF/auth, no central logging/alarms; public ALB itself is managed multi-AZ; web/app are multi-AZ. Mitigations: Multi-AZ RDS, backups/PITR, WAF, CloudWatch alarms, Cognito/OIDC, Terraform + CI/CD, multi-region disaster recovery if required.

**"Why EC2 golden AMIs instead of serverless/containers?"**
For this learning/reference workload, EC2 + golden AMIs make the full request path, SGs, IMDSv2, systemd, nginx, and OS-level behavior explicit and cheap at low traffic. Serverless (API Gateway/Lambda/Aurora Serverless) would reduce ops and scale on demand but requires a different data/API design, cold-start considerations, and shifts cost to per-request; containers (ECS/EKS/Fargate) add image/orchestration complexity and control-plane cost. The architecture is also naturally lift-and-shift for a team already comfortable with EC2.

**"How would you secure it further for production?"**
Multi-AZ RDS + encryption + backups; TLS to RDS; DML-only app DB user; WAF + rate limiting + auth; SSM Session Manager instead of SSH; CloudWatch agent/logs/alarms + ALB access logs + CloudTrail + AWS Budgets; private web tier behind internal ALB/NAT or endpoints; IaC + CI/CD with image scanning; delete builder key/SG; enforce IMDSv2/SG baseline at account level.

**"What did you build/learn?"**
End-to-end manual three-tier AWS deployment: VPC subnet design, 6-SG least-privilege chain, two ALBs, target groups, ASGs with ELB health checks, golden AMIs + launch-template user-data, private Route 53 alias, interface VPC endpoint + private DNS, RDS-managed rotated secret with cached refresh/retry logic, same-origin SPA proxy, and security headers.

---

## 5. Production Hardening / Roadmap

- **IaC:** Terraform or CDK for repeatable VPC, SGs, ALBs, ASGs, RDS, IAM, Route 53, Cloudflare records; remote state + plan reviews.
- **CI/CD:** automated tests → AMI build (EC2 Image Builder/Packer) → new launch-template version → ASG instance refresh/CodeDeploy blue-green.
- **Availability:** Multi-AZ RDS, automated backups/PITR, deletion protection.
- **Security:** Cognito/OIDC auth, WAF, rate limiting, TLS to RDS, non-master DML-only DB user, SSM Session Manager, Secrets Manager caching further tuning, account-level IMDSv2 enforcement.
- **Observability:** CloudWatch agent/logs, dashboards, alarms (ALB 5xx, target unhealthy, RDS CPU/storage/connections), ALB access logs to S3, CloudTrail, AWS Budgets alarm.
- **Scale/performance:** ASG target tracking, RDS read replicas/parameter tuning, CloudFront in front of nginx/static assets, consider private web tier.
- **Cost governance:** Savings Plans for steady state, CloudWatch budget alarms, scheduled scale-down out of hours, teardown for demos.

---

*Cost and timing figures are estimates for planning/interview discussion; use AWS Pricing Calculator with your actual region, sizes, traffic, and account free-tier status for a firm quote.*
