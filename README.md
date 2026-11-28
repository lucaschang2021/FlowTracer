# FlowTracer

**面向高可信场景的双语（CN/EN）AI 情报与机会发现系统——聚焦政府政策、公共招投标、科研资助与行业信号，支持 Web SaaS 与 Tauri 2 桌面端双模运行，以原始证据留存、版本化变更追踪、确定性风控过滤与长期 `pgvector` 记忆为核心构建。**

[打开 Web 公测](https://flowtracer-beta.vercel.app) · [部署指南](docs/CLOUD-FREE-DEPLOY.md) · [架构决策](docs/01-ARCHITECTURE-DECISIONS.md) · [后端开发](backend/DEVELOPMENT.md) · [验收记录](docs/CURRENT-GATE.md) · [English](#english)

**第一次使用**　注册后，在官方模板中导入「美国联邦基金与政府采购雷达」，选择 Federal Register RSS 或「NSF 即将截止资助项目 (RSS)」点击「手动采集」。在信号页查看原文，在机会页默认先浏览已评分卡片、推荐理由与原文链接。

**2026-11-27/28 公测记录**　公测站当前部署 `deda16f`（Vercel 同源双服务 + Neon PostgreSQL + Upstash Redis，自动迁移至 `20261127_0012`）。线上已验收：注册与刷新恢复会话、星图空白平移/阻尼缩放/双击聚焦、窄屏无横向滚动、Federal Register 手动采集（抓取 200 条、入库 154 条、跳过 46 条）、以及替换永久失效 Grants.gov RSS 后的官方「NSF 即将截止资助项目 (RSS)」（4 抓 / 4 入库 / 4 信号分析 / 4 即时评分，`succeeded`）。已上线个人微信（Server酱 / PushPlus）与 6 平台群机器人配置界面，并在 Vercel 激活 `scheduled-collect`（每 4 小时）与 `daily-digest`（每日 08:30 CST）定时任务。`CRON_SECRET` 生效实测、真实大模型评分对照、真实微信/群机器人送达及 SAM.gov 收尾异常排查仍待公网验收。

---

## 核心工程亮点（为什么不是简单的 LLM 套壳）

1. **可溯源证据链与版本化变更情报**
   - `RawItem` 保留抓取原始证据 → 全局 `Document` 确定性去重 → `AcquisitionSnapshot` 记录内容指纹与版本演化（主动捕获招标更正、延期、终止与政策修订）→ 版本化 `Opportunity` 评分与**严格只读行动复核清单**（强约束 `requires_human_approval=true`，绝不代用户执行投标、申报、报价或付款）。
2. **确定性规则内核 + 可审计 AI 分析**
   - 评分采用 `Decimal` 精确加权计算，杜绝浮点漂移；在既有 `freelance-v1` 之外内置 `policy-tender-grant-v1` 确定性硬过滤策略（识别已过期截止时间、中英文已截止/终止/撤回公告、预算与币种下限、地区与资质关键词硬性排除），所有模型调用均通过 `AIUsageRecord` 记录 token 与成本审计。
3. **纵深安全防御（Defense-in-Depth）**
   - **安全抓取器**：[`backend/app/services/safe_fetcher.py`](backend/app/services/safe_fetcher.py) 实施自定义 IP 绑定与逐跳校验，阻断 SSRF、DNS Rebinding、非公开地址、非法重定向与解压炸弹。
   - **零外部依赖有界 PDF 解析**：[`backend/app/services/pdf_parser.py`](backend/app/services/pdf_parser.py) 仅用 Python 标准库提取政策/招标 PDF 文本，强制 `<= 5 MiB`、`<= 200` 页与流/累计 `zlib` 解压上限，加密或超限文件一律 fail-closed。
   - **脱敏 Webhook 推送**：支持个人微信（Server酱 `serverchan` / PushPlus `pushplus`）、企业微信、飞书、钉钉、Slack、Discord 与通用 HTTPS 共 8 个免费通道（SSRF 校验 + IPv4 优先 + 禁止重定向），`GET /api/v1/webhooks/config` 仅返回脱敏目标（如 `https://open.feishu.cn/...abcd`），绝不回显或日志打印原始密钥链接。
   - **桌面端隔离**：Tauri 2 生产环境强制 CSP `connect-src 'none'`，所有鉴权令牌仅驻留原生 Rust 内存桥，不落盘浏览器存储。
4. **可执行的架构治理（Architecture Gate）**
   - 通过 [`ARCHITECTURE.toml`](ARCHITECTURE.toml) 与基于 AST 的 `backend/architecture_gate` 在 CI 强制执行 7 层依赖边界、禁止模块导入期外部 I/O 与基线零回归。
5. **Web / Desktop 双模交付与 $0 云端部署包**
   - React 19 + Vite 双模适配层（[`frontend/src/api/web.ts`](frontend/src/api/web.ts) + [`frontend/src/api/desktop.ts`](frontend/src/api/desktop.ts)）在浏览器下走内存 Access Token + `sessionStorage` 单飞（single-flight）401 刷新，在 Tauri 下零改动保留原生 IPC。
   - 内置 5 套官方双语 Radar 模板与 14 个中美欧及联合国公开政策/招标/基金源（`GET /api/v1/presets`, `POST /api/v1/presets/{preset_id}/apply`）、每日定时 Webhook 摘要、Free Beta 软配额（`FREE_BETA_MAX_*`），以及兼容 Neon/Supabase TLS、Upstash `rediss://` 和 Cloudflare Pages/Vercel 的单容器 UID-10001 云端运行器（[`backend/scripts/run_cloud_container.py`](backend/scripts/run_cloud_container.py) + [`render.yaml`](render.yaml)）。

---

## 系统架构与数据流水线

```text
+----------------------------------+      +------------------------------------+
| Web SaaS (Cloudflare / Vercel)   |      | Tauri 2 Desktop (Windows NSIS)     |
| React 19 + Vite · web.ts fetch   |      | CSP connect-src 'none' · Rust IPC  |
+----------------+-----------------+      +-----------------+------------------+
                 | HTTPS + Strict CORS                      | Native Bridge
                 +--------------------+---------------------+
                                      v
+------------------------------------------------------------------------------+
| FastAPI (/api/v1 REST + /api/v1/ws) + Celery Worker / Beat                   |
| Auth (Argon2 + JWT) · Presets · Masked Webhooks · Soft Quotas · OpenAPI      |
+-----------+------------------------------------------------------+-----------+
            |                                                      |
            v                                                      v
+-----------------------+                             +------------------------+
| Acquisition & Parsing |                             | PostgreSQL 16          |
| - Safe Fetcher (SSRF) |                             | + pgvector (HNSW)      |
| - RSS / Scrapling     |                             | - RawItem / Document   |
| - Bounded PDF Parser  |                             | - AcquisitionSnapshot  |
| - WP-3 Browser: OFF   |                             | - Analysis / Memory    |
+-----------+-----------+                             | - Opportunity / Scores |
            |                                         | - UserWebhookConfig    |
            v                                         +-----------+------------+
+----------------------------------------+                        |
| Deterministic Policy + Auditable AI    |                        |
| - policy-tender-grant-v1 / freelance   |                        |
| - Decimal scoring + AIUsageRecord      |                        |
| - Read-only action checklist           |                        |
+-----------+----------------------------+                        |
            |                                                     |
            +------------------------+----------------------------+
                                     v
           +----------------------------------------------------+
           | Redis 7.4 (Upstash TLS rediss:// or Local)         |
           | Memory Search · In-App Notifications · Free 8-Way  |
           | Webhooks (ServerChan/PushPlus/WeCom/Feishu/etc.)   |
           +----------------------------------------------------+
```

---

## 技术栈

| 层级 | 技术与精确版本（源自锁文件与清单） |
| --- | --- |
| 后端运行时与 API | Python `3.13`（`>=3.13,<3.14`）、FastAPI `>=0.116`、Uvicorn `>=0.35`、Pydantic `>=2.11`、Argon2 `>=25`、PyJWT `>=2.10` |
| 数据与向量记忆 | PostgreSQL `16` + `pgvector 0.8.6`（`pgvector/pgvector:0.8.6-pg16-bookworm`）、SQLAlchemy `2.x` Async、Alembic `>=1.16` |
| 异步队列与缓存 | Redis `7.4.11`（`redis:7.4.11-alpine3.21` / Upstash `rediss://`）、Celery `>=5.5`（Worker + Beat） |
| 采集与文档解析 | `httpx >=0.28`、`defusedxml >=0.7`、`scrapling 0.4.15`（静态解析）、零依赖有界 PDF 提取器（stdlib） |
| 前端与桌面端 | React `19.3.0`、TypeScript `5.9.3`、Vite `7.3.7`、Tauri `2.12.3`（Rust 2021、`reqwest 0.12.24`、`tokio 1.53.2`） |
| 质量与架构门禁 | Ruff `>=0.12`、Mypy `>=1.16`（`strict = true`）、Pytest `>=8.4`、Vitest `4.1.11`、Playwright `1.64.0`、AST `architecture_gate` |
| 部署与托管 | Render Blueprint（`render.yaml`）、Cloudflare Pages（`_redirects`）、Vercel（`vercel.json`）、Docker Compose（`infra/compose.saas.yaml`） |

---

## 快速开始

### 路径 A：直接体验或自行部署

[打开公测](https://flowtracer-beta.vercel.app) 即可注册使用。自行部署可选与公测相同的 Vercel 同源架构，或运行独立容器及后台任务。[部署指南](docs/CLOUD-FREE-DEPLOY.md)

### 路径 B：本地开发（Docker Compose / Windows 一键脚本）

**方式 1：SaaS Web MVP 本地栈（含 API + Worker + Beat + Postgres + Redis）**

以下本地启动步骤直接基于仓库默认分支 `main`。
> **安全要求：** `infra/compose.saas.yaml` 默认仅绑定本机回环地址（`127.0.0.1`）且拒绝缺失独立密钥的启动——必须提供唯一的 `JWT_SECRET`（≥ 32 字节，不得使用仓库公开示例值）与 `POSTGRES_PASSWORD`。

```bash
git clone https://github.com/lucaschang2021/FlowTracer.git
cd FlowTracer

# 生成本次部署专属密钥（切勿复用示例值）
export JWT_SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(36))')"
export POSTGRES_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"

# 启动后端 5 服务栈（默认仅监听 127.0.0.1，默认使用 fake AI/Embedding，可按 backend/.env.example 接入 Ollama 或云端模型）
docker compose -f infra/compose.saas.yaml up -d --build postgres redis
docker compose -f infra/compose.saas.yaml run --rm api alembic upgrade head
docker compose -f infra/compose.saas.yaml up -d --build api worker beat

# 检查就绪状态
curl http://127.0.0.1:8000/api/v1/health/ready
```

Windows 宿主机也可使用一键辅助脚本 [`scripts/dev-web-mvp.ps1`](scripts/dev-web-mvp.ps1)（自动加载 `backend/.env`、为本地缺失密钥生成独立随机 `JWT_SECRET` / `POSTGRES_PASSWORD`、执行迁移并探活 `/api/v1/health/ready`）：

```powershell
powershell -ExecutionPolicy Bypass -File scripts/dev-web-mvp.ps1
```

**方式 2：启动前端 Web 开发服务器（端口 `1420`，内置 `/api` 代理至 `http://127.0.0.1:8000`）**

```bash
cd frontend
npm ci
npm run dev
```

浏览器打开 `http://127.0.0.1:1420` 即可在 Web 模式下注册、1 键导入官方政策/招标/基金模板并测试推送。若需经典 Alpha 后端 4 服务栈，可使用 [`infra/compose.yaml`](infra/compose.yaml)；宿主机 `uv` 开发与测试命令见 [`backend/DEVELOPMENT.md`](backend/DEVELOPMENT.md)，桌面客户端说明见 [`frontend/README.md`](frontend/README.md)。

---

## 项目结构

```text
FlowTracer/
├── backend/                     FastAPI API、Celery 任务、领域策略、Alembic 迁移、架构门与测试
│   ├── app/                     api/ core/ db/ domains/ models/ providers/ schemas/ services/ tasks/
│   ├── alembic/                 0001..0012 数据库迁移链（0010–0012 覆盖 Webhook 配置、投递台账与个人微信通道）
│   ├── architecture_gate/       基于 AST 的 7 层架构依赖与导入期 I/O 检查器
│   ├── openapi/                 冻结 OpenAPI 契约快照（flowtracer-alpha-v0.1.json）
│   ├── vercel_entry.py          Vercel Fluid Compute 同源入口、有界内联采集与定时调度路由
│   └── scripts/                 run_cloud_container.py（单容器云监督器）、export_openapi.py 等
├── frontend/                    React 19 + Vite Web/Tauri 双模客户端
│   ├── public/_redirects        Cloudflare Pages SPA 回退配置
│   ├── vercel.json              Vercel SPA 重写配置
│   ├── src/                     api/（web.ts + desktop.ts）、app/、features/（presets/opportunities/notifications/sources）
│   ├── src-tauri/               Tauri 2 Rust 原生内存桥与 Windows NSIS 配置
│   └── tests/                   Playwright 端到端 UI 测试集
├── infra/                       compose.saas.yaml（SaaS 本地栈）与 compose.yaml（Alpha 基础栈）
├── scripts/                     dev-web-mvp.ps1（Windows 本地一键开发启动脚本）
├── .github/workflows/           backend.yml（CI）与 cloud-keepalive.yml（按需免费保活）
├── docs/                        架构决策、阶段闸门、验收报告与 $0 云部署手册
├── ARCHITECTURE.toml            冻结的 7 层架构治理规则与不回归基线
├── vercel.json                  Vercel Services 同源前后端与 Schedules 静态定时任务配置
└── render.yaml                  Render 免费单容器 Blueprint 部署清单
```

---

## 验证记录与已知边界

> **测试类型透明声明：** 下述全部自动化测试均在**离线隔离环境**下使用 Fake Provider、本地数据库或注入 Mock Transport 执行，确保确定性与零公网污染；**不等同于**公网长期高负载压测或外部商业 LLM 线上基准测试。

### 已核实验证数据

| 基线 / 增量 | 精确代码提交 | 独立验证结果 |
| --- | --- | --- |
| `main` 后端独立验收 | `0115529` | Pytest **504 passed** / **89.49% coverage**，Ruff、Mypy、架构门、空库迁移循环、OpenAPI 快照与 4 服务容器启动全通过（[记录](docs/78-ACQ1-INDEPENDENT-ACCEPTANCE.md)） |
| `main` 前端 G1–G4 本地验收 | `7789fac` / `679b032` | Playwright 完整 UI **71/71 passed** + Windows `currentUser` NSIS 真实安装/启动/重开冒烟（[记录](frontend/RELEASE-CANDIDATE.md)） |
| `feat/saas-web-mvp` Wave 1–3 独立复核 | `09809ec`、`ae8234f`、`8501c72` | 后端：`ruff`（172 文件）、`mypy --strict`（121 源文件）、`export_openapi.py --check`、`architecture_gate check`（`introduced=0, p0_total=0, resolved=29`）、`test_architecture_gate.py` **13/13**、`test_contract_freeze.py` **2/2**、Wave 2 合并离线 `pytest` **354/354**（+ 18 项离线 Opportunity 测试）、Wave 3 云运行时 `pytest` **36/36**。<br>前端：`tsc --noEmit`、`vitest` **37/37**、`vite build`（63 模块，产出 `dist/_redirects`）。 |
| Web 公测打磨、预设修复与个人微信/定时调度 | `22ca45c`、`e5ea15a`、`deda16f` | 后端：`ruff`/`mypy`/`architecture_gate`（`p0_total=0, introduced=0`）/`test_contract_freeze` 全过，`pytest` **250/250 passed**；桌面 Rust 契约 `cargo test` **23/23**；前端 `tsc --noEmit`、`vitest` **43/43**、`vite build` 通过；公网 [flowtracer-beta.vercel.app](https://flowtracer-beta.vercel.app) 验证就绪检查、机会页首屏、星图平移/阻尼缩放、窄屏 0 横向滚动与 NSF 即将截止 RSS 4/4 即时评分。 |

**PostgreSQL 回归**　`c41645a` 使用 PostgreSQL 16 完成 7 项专项和 96 项既有回归，Webhook 使用模拟发送端。[详细验收记录](docs/CURRENT-GATE.md)

### 明确的能力边界与非目标

- **无头浏览器禁用（fail-closed）**：ACQ-1 WP-3 Dynamic/Advanced Browser 保持 `disabled`，暂不抓取必须依赖反爬绕过或登录态渲染的站点。
- **只读决策辅助，绝不自动外部执行**：Opportunity Action Payload 强制 `requires_human_approval=true`，不存在自动投标、自动申报、自动外联或自动付款能力。
- **数据库演进**：Alembic `0010`–`0012`（`user_webhook_configs`、`webhook_alert_deliveries` 及个人微信通道扩展）均为向后兼容扩展，不破坏已有数据契约。
- **尚未覆盖**：公网真实大模型评分基准对照、`CRON_SECRET` 实配后的定时任务公网执行记录、真实个人微信/群机器人送达验收、SAM.gov 收尾异常排查、多币种实时汇率换算及 `PLUGIN-1` 插件生态仍在后续阶段推进中。

---

## 核心文档导航

| 文档 | 说明 |
| --- | --- |
| [云部署指南](docs/CLOUD-FREE-DEPLOY.md) | Vercel 同源公测与分离部署、依赖配置和健康检查 |
| [架构决策记录（ADR）](docs/01-ARCHITECTURE-DECISIONS.md) | 领域模型、存储选型、安全约束与系统演化决策 |
| [架构治理规范](docs/ARCHITECTURE-GOVERNANCE.md) | 7 层依赖模型与 `ARCHITECTURE.toml` 门禁规则说明 |
| [当前阶段闸门](docs/CURRENT-GATE.md) | 仓库治理状态与历史验收里程碑 |
| [交付看板](docs/02-DELIVERY-BOARD.md) | Alpha v0.1 阶段交付进度追踪 |
| [后端开发指南](backend/DEVELOPMENT.md) | 宿主机 `uv` 环境、Alembic 迁移与质量检查命令 |
| [后端契约基线](docs/03-BACKEND-CONTRACT-BASELINE.md) | REST / WebSocket 接口规范与冻结契约 |
| [采集与安全契约](docs/23-ACQ1-ACQUISITION-CONTRACT.md) | SSRF、robots、限速与资源预算安全边界 |
| [Opportunity Radar 契约](docs/24-ACQ1-OPPORTUNITY-RADAR.md) | 机会发现、评分与只读行动载荷规范 |
| [后端独立验收记录](docs/78-ACQ1-INDEPENDENT-ACCEPTANCE.md) | `0115529` 基线 504 测试 / 89.49% 覆盖率复核证据 |
| [前端与桌面客户端说明](frontend/README.md) | Web / Tauri 2 开发与测试指南 |
| [前端发布候选验收记录](frontend/RELEASE-CANDIDATE.md) | G1–G4 71/71 UI 与 Windows NSIS 本地验收记录 |

---

## English

**A bilingual (CN/EN) AI Intelligence & Opportunity Discovery System for high-trust workflows—tracking government policies, public tenders/procurement, research grants, and industry signals across both Web SaaS and Tauri 2 Desktop, built on raw evidence preservation, versioned change tracking, deterministic risk/eligibility filtering, and long-term `pgvector` Memory.**

[Open the web beta](https://flowtracer-beta.vercel.app) · [Deployment guide](docs/CLOUD-FREE-DEPLOY.md) · [Architecture decisions](docs/01-ARCHITECTURE-DECISIONS.md) · [Acceptance record](docs/CURRENT-GATE.md) · [中文](#flowtracer)

**Try the public beta.** Register, import the US federal grants and procurement preset, then manually collect the Federal Register RSS or NSF Upcoming Funding Deadlines RSS feed. Open a signal to inspect its source or browse scored opportunities with direct source links.

**Public beta status, 2026-11-27/28.** The Vercel deployment at `deda16f` serves the web client and API on one origin with Neon PostgreSQL (`20261127_0012`) and Upstash Redis. Live checks verified registration/session refresh, Star Map drag-pan and damped zoom, zero narrow-viewport overflow, Federal Register collection (200 fetched, 154 stored, 46 skipped), and the replacement NSF Upcoming Funding Deadlines RSS (4/4 stored, analyzed, and scored after retiring the broken Grants.gov XML feed). Personal WeChat channels (ServerChan and PushPlus) and Vercel static schedules (`scheduled-collect`, `daily-digest`) are deployed and active; production `CRON_SECRET` execution, real LLM scoring benchmarks, live WeChat/bot delivery, and SAM.gov crawl closeout remain pending verification.

### Core Engineering Highlights

- **Traceable Evidence & Change Intelligence:** `RawItem` raw evidence preservation → global `Document` deduplication → `AcquisitionSnapshot` versioned change tracking (catching tender amendments, deadline extensions, and cancellations) → versioned `Opportunity` scoring with strictly read-only action checklists (`requires_human_approval=true`).
- **Deterministic Rules + Auditable AI:** Exact `Decimal` weighted scoring; `policy-tender-grant-v1` deterministic hard disqualifiers (expired deadlines, CN/EN closed/cancelled notices, budget/currency floors, region, and eligibility keywords) alongside legacy `freelance-v1`; per-call token and cost auditing via `AIUsageRecord`.
- **Defense-in-Depth Security:**
  - Custom IP-pinned fetcher ([`backend/app/services/safe_fetcher.py`](backend/app/services/safe_fetcher.py)) defending against SSRF, DNS rebinding, non-public targets, unauthorized redirects, and decompression bombs.
  - Zero-dependency bounded PDF text extractor ([`backend/app/services/pdf_parser.py`](backend/app/services/pdf_parser.py), stdlib-only, `<= 5 MiB`, `<= 200` pages, per-stream and cumulative `zlib` caps, fail-closed on encrypted/oversized files).
  - SSRF-safe 8-channel free Webhook push (`serverchan`, `pushplus`, `wecom`, `feishu`, `dingtalk`, `slack`, `discord`, `generic`) with IPv4-first resolution and masked config (`GET /api/v1/webhooks/config` never echoes raw secret URLs).
  - Tauri 2 production CSP `connect-src 'none'` with a memory-only native Rust auth bridge.
- **Executable Architecture Governance:** [`ARCHITECTURE.toml`](ARCHITECTURE.toml) + AST-based `backend/architecture_gate` enforcing 7-layer dependency rules, zero import-time external I/O, and no-regression baselines.
- **Dual-Mode Delivery & $0 Cloud Pack:** React 19 + Vite dual-mode client ([`frontend/src/api/web.ts`](frontend/src/api/web.ts) + [`frontend/src/api/desktop.ts`](frontend/src/api/desktop.ts)), 5 official bilingual Radar templates & 14 public CN/EN sources (`GET /api/v1/presets`, `POST /api/v1/presets/{preset_id}/apply`), scheduled daily webhook digests, Free Beta soft quotas, and single-container UID-10001 cloud runner ([`backend/scripts/run_cloud_container.py`](backend/scripts/run_cloud_container.py) + [`render.yaml`](render.yaml)) supporting Neon/Supabase verified TLS, Upstash `rediss://`, and Cloudflare Pages / Vercel SPA hosting.

### Technology Stack

| Layer | Verified Stack |
| --- | --- |
| Backend & API | Python `3.13`, FastAPI `>=0.116`, Uvicorn `>=0.35`, Pydantic `>=2.11`, Argon2 `>=25`, PyJWT `>=2.10` |
| Persistence & Memory | PostgreSQL `16` + `pgvector 0.8.6`, SQLAlchemy `2.x` Async, Alembic `>=1.16` |
| Queue & Cache | Redis `7.4.11` (or Upstash TLS `rediss://`), Celery `>=5.5` Worker & Beat |
| Acquisition & Parsing | `httpx >=0.28`, `defusedxml >=0.7`, `scrapling 0.4.15` (static), stdlib bounded PDF extractor |
| Web & Desktop UI | React `19.3.0`, TypeScript `5.9.3`, Vite `7.3.7`, Tauri `2.12.3` (`reqwest 0.12.24`, `tokio 1.53.2`) |
| Verification & Cloud | Ruff, Mypy (`strict`), Pytest, Vitest `4.1.11`, Playwright `1.64.0`, AST `architecture_gate`, Render / Cloudflare Pages / Vercel |

### Quick Start

1. **Hosted beta or self-hosting.** [Open FlowTracer](https://flowtracer-beta.vercel.app) or follow the [deployment guide](docs/CLOUD-FREE-DEPLOY.md) for the same-origin Vercel setup and the separate container option.
2. **Path B — Local Development:**
   - Clone the repository: `git clone https://github.com/lucaschang2021/FlowTracer.git && cd FlowTracer`.
   - Backend stack (`infra/compose.saas.yaml` binds loopback `127.0.0.1` by default and refuses to start without unique secrets): export unique `JWT_SECRET` (32+ bytes, never the checked-in example value) and `POSTGRES_PASSWORD`, then run `docker compose -f infra/compose.saas.yaml up -d --build postgres redis`, `alembic upgrade head`, and `up -d --build api worker beat` (or on Windows run `powershell -ExecutionPolicy Bypass -File scripts/dev-web-mvp.ps1`, which generates unique local secrets automatically; the classic 4-service stack remains in `infra/compose.yaml`).
   - Frontend dev server (port `1420` with `/api` proxy to `127.0.0.1:8000`): `cd frontend && npm ci && npm run dev`.

### Verification Evidence & Known Boundaries

- **PostgreSQL regression at `c41645a`.** Seven targeted cases and 96 existing regression cases passed on PostgreSQL 16 with a simulated webhook sender. [Acceptance record](docs/CURRENT-GATE.md)

- **`main` Baseline Acceptance:** Backend commit `0115529` passed **504 tests / 89.49% coverage** ([acceptance record](docs/78-ACQ1-INDEPENDENT-ACCEPTANCE.md)); Frontend G1–G4 local acceptance passed **71/71 Playwright UI tests** plus Windows NSIS install/launch/reopen smoke ([release candidate](frontend/RELEASE-CANDIDATE.md)).
- **`feat/saas-web-mvp` Wave 1–3 Independent Verification (`09809ec`, `ae8234f`, `8501c72`):** Backend `ruff` (172 files), `mypy --strict` (121 source files), `export_openapi.py --check`, `architecture_gate check` (`introduced=0, p0_total=0, resolved=29`), `test_architecture_gate.py` **13/13**, `test_contract_freeze.py` **2/2**, Wave 2 combined offline `pytest` **354/354** (+ 18 offline opportunity tests), and Wave 3 cloud runtime `pytest` **36/36**; Frontend `tsc --noEmit`, `vitest` **37/37**, and `vite build` (63 modules, including `dist/_redirects`).
- **Explicit Boundaries:** WP-3 headless browser remains `disabled` (fail-closed); no automated external submission/bidding/payment exists (`requires_human_approval=true`); Alembic `0010`–`0012` expand webhook configuration, delivery tracking, and personal WeChat channels non-destructively; automated tests above run **offline** with Fake providers or mocked transports—live LLM benchmarking, scheduled production runs with `CRON_SECRET`, real WeChat/bot delivery, and multi-tenant billing remain pending.
