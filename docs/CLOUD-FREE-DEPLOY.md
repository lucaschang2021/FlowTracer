# FlowTracer 云部署指南 / Cloud deployment guide

## 公测使用的 Vercel 同源部署

[Web 公测](https://flowtracer-beta.vercel.app) 当前运行 `deda16f`（Vercel Services 同源双服务）。浏览器和 API 共用域名，`/api/*` 路由到 FastAPI，其余页面由 Vite 提供。

1. 从仓库根目录导入 Vercel 项目，使用根 [vercel.json](../vercel.json) 定义的前后端双服务与两条静态定时任务（`scheduled-collect` 每 4 小时、`daily-digest` 每日 08:30 `Asia/Shanghai`）。保留前端默认的相对 API 地址。
2. 连接支持 `pgvector` 的 Neon PostgreSQL 和 Upstash Redis。为后端提供 `DATABASE_URL_UNPOOLED` 或 `DATABASE_URL`、TLS `REDIS_URL`、独立随机 `JWT_SECRET`（≥ 32 字节）以及 `CRON_SECRET`（≥ 16 字节，用于保护 `/api/internal/schedules/*`）。首次请求在启用 `AUTO_MIGRATE` 时执行带锁迁移，当前目标为 `20261127_0012`。
3. 部署后查看 [存活检查](https://flowtracer-beta.vercel.app/api/v1/health/live) 和 [就绪检查](https://flowtracer-beta.vercel.app/api/v1/health/ready)。自建实例使用自己的域名，确认数据库与 Redis 均就绪，再测试注册、手动采集与推送配置。

默认使用模拟 AI 和向量提供方（`AI_PROVIDER=fake`）。切换真实大模型（`AI_PROVIDER=openai_compatible`）并重新部署后，可用 `Authorization: Bearer <CRON_SECRET>` 调用 `POST /api/internal/schedules/evaluate?rescore_fake=true&limit=10` 对同一批已入库原文生成新版本真模型评分对照。免费层用量和费用取决于各自账户。

**English.** Import the repository root with its two-service Vercel configuration (`vercel.json`, including `scheduled-collect` and `daily-digest` static schedules). Supply the backend with a pgvector-enabled PostgreSQL URL, a TLS Redis URL, a private `JWT_SECRET`, and `CRON_SECRET` (>= 16 chars) for schedule endpoints. Auto-migration targets `20261127_0012`. Verify both health endpoints before exercising manual collection or webhook delivery. The sections below describe the alternative split deployment with a standalone backend container.

## 分离部署备选方案 / Separate container and static frontend

## 0. $0 免费架构总览 / Zero-Cost Architecture

```text
Browser (Web SaaS SPA)
   │  HTTPS
   ▼
Cloudflare Pages / Vercel  (frontend/dist, SPA fallback)
   │  HTTPS + strict CORS_ALLOW_ORIGINS
   ▼
Render / Koyeb Free Docker Service (512 MiB RAM, 1 container)
   ├─ python scripts/run_cloud_container.py
   │   ├─ Startup: alembic upgrade head (AUTO_MIGRATE=true, 3x cold-start retry)
   │   ├─ API:     uvicorn app.main:app --host 0.0.0.0 --port $PORT
   │   └─ Worker:  celery worker --beat --concurrency=1 --pool=solo (EMBEDDED_WORKER=true)
   ├──► Neon / Supabase (Free PostgreSQL + pgvector, verified TLS)
   ├──► Upstash Redis   (Free TLS rediss://, CERT_REQUIRED)
   ├──► Free/Low-Cost OpenAI-Compatible LLM (or AI_PROVIDER=fake for instant smoke test)
   └──► Free Webhook Alerts (个人微信 Server酱/PushPlus / 企业微信 / 飞书 / 钉钉 / Slack / Discord / Generic HTTPS)
```

---

## 1. 创建免费 PostgreSQL + pgvector（Neon 推荐 / Supabase 备选）

### Neon（推荐，冷启动快且原生内置 `pgvector`）
1. 登录 [Neon](https://neon.tech) 创建免费 Project（区域建议与 Render/Koyeb 一致，例如 US East / Frankfurt / Singapore）。
2. 复制页面给出的连接字符串，通常形如：
   ```text
   postgresql://neondb_owner:<PASSWORD>@ep-xxx-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require&channel_binding=require
   ```
3. **只修改协议头**：将开头的 `postgresql://` 替换为 `postgresql+asyncpg://`，作为后端环境变量 `DATABASE_URL`：
   ```text
   postgresql+asyncpg://neondb_owner:<PASSWORD>@ep-xxx-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require&channel_binding=require
   ```
   > **自动兼容说明：** FlowTracer 的 `backend/app/db/session.py` 与 `backend/alembic/env.py` 会自动剥离 `asyncpg` 不直接识别的 `sslmode` 和 `channel_binding` 参数，并自动开启完整证书校验 TLS（`ssl.create_default_context()` / `CERT_REQUIRED`，绝不降级证书校验）。无需手动删除查询参数。

### Supabase（备选）
1. 在 [Supabase](https://supabase.com) 创建免费项目，在 SQL Editor 中确认 `CREATE EXTENSION IF NOT EXISTS vector;` 已启用。
2. 在 **Connect -> Transaction pooler / Direct connection** 复制连接串，并将前缀替换为 `postgresql+asyncpg://`（附带 `?sslmode=require`）。

---

## 2. 创建免费 TLS Redis（Upstash）

1. 登录 [Upstash](https://upstash.com) 创建免费 Redis 数据库（尽量选择与后端同区域）。
2. 在数据库详情页复制 **TLS 连接串**（以 `rediss://` 开头）：
   ```text
   rediss://default:<PASSWORD>@<HOST>.upstash.io:6379
   ```
3. 将同一个 `rediss://...` 链接填入后端以下 3 个环境变量：
   - `REDIS_URL`
   - `CELERY_BROKER_URL`
   - `CELERY_RESULT_BACKEND`
   > **自动 TLS 说明：** 当 `CELERY_BROKER_URL` / `CELERY_RESULT_BACKEND` 使用 `rediss://` 时，`backend/app/tasks/celery_app.py` 会自动附加 `ssl_cert_reqs=ssl.CERT_REQUIRED`，无需额外拼接参数。

---

## 3. 配置免费 LLM 与 Embedding（支持零 Key 秒级冒烟）

### 方案 A：先用零 Key 内置模拟模式快速打通全链路（强烈推荐首次部署）
无需任何模型 API Key，直接验证注册、模板导入、采集、机会看板与 Webhook 推送：
```env
AI_PROVIDER=fake
AI_MODEL=flowtracer-fake-v1
AI_INPUT_COST_PER_MILLION=0
AI_OUTPUT_COST_PER_MILLION=0
EMBEDDING_PROVIDER=fake
EMBEDDING_MODEL=flowtracer-fake-embedding-v1
EMBEDDING_INPUT_COST_PER_MILLION=0
```

### 方案 B：接入免费 / 超低价 OpenAI 兼容 HTTPS 接口
确认冒烟通过后，可将 `AI_PROVIDER` 切换为 `openai_compatible`（远程接口强制 HTTPS，不支持明文 HTTP）：

| 服务商 | `AI_BASE_URL` | 示例 `AI_MODEL` | 推荐 `AI_RESPONSE_FORMAT` |
| --- | --- | --- | --- |
| **Google AI Studio (Gemini 兼容)** | `https://generativelanguage.googleapis.com/v1beta/openai` | `gemini-2.0-flash` | `json_object` |
| **SiliconFlow（硅基流动，中文政策推荐）** | `https://api.siliconflow.cn/v1` | `Qwen/Qwen2.5-7B-Instruct` | `json_object` |
| **DeepSeek** | `https://api.deepseek.com/v1` | `deepseek-chat` | `json_object` |
| **Groq** | `https://api.groq.com/openai/v1` | `llama-3.3-70b-versatile` | `json_object` |

> **关键提示：** 非 OpenAI 官方模型通常不支持严格的 `json_schema` 结构化响应，请务必设置 `AI_RESPONSE_FORMAT=json_object`（若接口不支持 `response_format`，可设为 `text`，后端分析器会自动剥离 Markdown ```` ```json ```` 代码围栏并做严格 Schema 校验）。
>
> 如需开启语义记忆搜索（Memory Search），可同步配置 `EMBEDDING_PROVIDER=openai_compatible`、`EMBEDDING_BASE_URL`、`EMBEDDING_API_KEY`、`EMBEDDING_MODEL`（需输出 1536 维向量，如 `text-embedding-3-small` 或兼容 1536 维模型）；否则保持 `EMBEDDING_PROVIDER=fake` 即可，不影响政策/招投标/基金核心雷达与推送功能。

---

## 4. 部署单容器后端（Render 一键 Blueprint 或 Koyeb Docker）

先生成至少 32 字节的随机 `JWT_SECRET`（任选一种命令，切勿使用默认示例值）：
```powershell
# PowerShell (Windows)
-join ((48..57 + 65..90 + 97..122) | Get-Random -Count 48 | ForEach-Object {[char]$_})
```
```bash
# Linux / macOS / Git Bash
python3 -c "import secrets; print(secrets.token_urlsafe(36))"
```

### 方式 4A：Render Blueprint 一键部署（推荐，仓库内置 `render.yaml`）
1. 登录 [Render](https://render.com) -> **New + -> Blueprint** -> 连接你的 FlowTracer Git 仓库。
2. Render 会自动识别仓库根目录的 [`render.yaml`](../render.yaml)：
   - `runtime: docker`
   - `dockerfilePath: ./backend/Dockerfile`
   - `dockerContext: ./backend`
   - `dockerCommand: python scripts/run_cloud_container.py`
   - `healthCheckPath: /api/v1/health/live`
   - `plan: free`
3. 按提示填入所有必填环境变量（详见下方变量表），点击 **Apply** 等待构建完成。
4. 构建完成后，记录分配的后端域名，例如：`https://flowtracer-api.onrender.com`。
5. 浏览器访问 `https://flowtracer-api.onrender.com/api/v1/health/live` 确认返回 `{"status":"ok",...}`，访问 `/api/v1/health/ready` 确认 `database` 与 `redis` 均为 `"ok"`。

### 方式 4B：Koyeb Free Docker 部署（备选）
1. 登录 [Koyeb](https://www.koyeb.com) -> **Create Web Service -> GitHub** -> 选择仓库。
2. Builder 选择 **Dockerfile**：
   - Dockerfile path: `backend/Dockerfile`
   - Work directory / Build context: `backend`
   - Run command override: `python scripts/run_cloud_container.py`
   - Exposed port: `8000`（容器会自动读取平台注入的 `$PORT`，未设置时默认 `8000`）
   - Health check (HTTP): `/api/v1/health/live`
3. 添加下方环境变量并部署。

### 后端环境变量清单（严格匹配 `backend/app/core/config.py` 与 `run_cloud_container.py`）

| 变量名 | 推荐值 / 说明 | 是否必填 |
| --- | --- | --- |
| `FLOWTRACER_ENV` | `production` | 必填 |
| `FLOWTRACER_LOG_LEVEL` | `INFO` | 必填 |
| `FLOWTRACER_APP_VERSION` | `0.1.0` | 必填 |
| `FLOWTRACER_API_HOST` | `0.0.0.0` | 必填 |
| `FLOWTRACER_API_PORT` | `8000`（云平台会自动注入 `PORT` 覆盖监听端口） | 必填 |
| `DATABASE_URL` | 第 1 步得到的 `postgresql+asyncpg://...` | 必填 |
| `REDIS_URL` | 第 2 步得到的 `rediss://...` | 必填 |
| `CELERY_BROKER_URL` | 同 `REDIS_URL`（`rediss://...`） | 必填 |
| `CELERY_RESULT_BACKEND` | 同 `REDIS_URL`（`rediss://...`） | 必填 |
| `JWT_SECRET` | 32 字节以上高强度随机字符串 | 必填 |
| `AUTO_MIGRATE` | `true`（启动时自动执行 `alembic upgrade head`，含 3 次 Neon 冷启动退避重试） | 推荐 `true` |
| `EMBEDDED_WORKER` | `true`（同容器运行 `--pool=solo --concurrency=1` 低内存 Celery Worker + Beat） | 推荐 `true` |
| `AI_PROVIDER` | `fake`（首次冒烟）或 `openai_compatible` | 必填 |
| `AI_MODEL` | `flowtracer-fake-v1` 或对应模型名 | 必填 |
| `AI_RESPONSE_FORMAT` | `json_object`（OpenAI 兼容第三方模型推荐）或 `json_schema` | 推荐 |
| `AI_BASE_URL` | `https://...`（仅 `AI_PROVIDER=openai_compatible` 时必填） | 条件必填 |
| `AI_API_KEY` | 模型 API Key（仅 `AI_PROVIDER=openai_compatible` 时必填） | 条件必填 |
| `AI_INPUT_COST_PER_MILLION` | `0`（或实际单价） | 必填 |
| `AI_OUTPUT_COST_PER_MILLION` | `0`（或实际单价） | 必填 |
| `EMBEDDING_PROVIDER` | `fake` 或 `openai_compatible` | 必填 |
| `EMBEDDING_MODEL` | `flowtracer-fake-embedding-v1` 或 1536 维模型名 | 必填 |
| `EMBEDDING_BASE_URL` | `https://...`（仅 `EMBEDDING_PROVIDER=openai_compatible` 时必填） | 条件必填 |
| `EMBEDDING_API_KEY` | 向量 API Key（仅 `EMBEDDING_PROVIDER=openai_compatible` 时必填） | 条件必填 |
| `EMBEDDING_INPUT_COST_PER_MILLION` | `0`（或实际单价） | 必填 |
| `FREE_BETA_MAX_RADARS` | `3`（Free Beta 单用户软配额；`0` 为不限制） | 推荐 `3` |
| `FREE_BETA_MAX_SOURCES` | `15`（Free Beta 单用户软配额；`0` 为不限制） | 推荐 `15` |
| `FREE_BETA_DAILY_ANALYSES` | `50`（Free Beta 每日分析配额；`0` 为不限制） | 推荐 `50` |
| `CORS_ALLOW_ORIGINS` | 第 5 步前端部署完成后填写 `https://<your-pages-domain>`（严禁尾部 `/` 或 `*`） | 跨域必填 |

---

## 5. 部署前端到 Cloudflare Pages（或 Vercel）并绑定 CORS

### Cloudflare Pages（推荐，无限免费流量）
1. 登录 [Cloudflare Dashboard](https://dash.cloudflare.com) -> **Workers & Pages -> Create -> Pages -> Connect to Git**。
2. 构建配置：
   - **Root directory**: `frontend`
   - **Build command**: `npm run build`
   - **Build output directory**: `dist`
3. 环境变量（Production & Preview）：
   - `VITE_API_BASE_URL` = `https://<your-backend>/api/v1`（例如 `https://flowtracer-api.onrender.com/api/v1`）
   - `NODE_VERSION` = `20`（如默认 Node 低于 20 时指定）
4. 部署后，`frontend/public/_redirects` 会自动复制到 `frontend/dist/_redirects`（`/* /index.html 200`），保障所有 SPA 前端路由直接刷新返回 200。

### Vercel（备选）
1. 在 [Vercel](https://vercel.com) 导入仓库，**Root Directory** 设为 `frontend`（仓库已内置 `frontend/vercel.json` 路由重写规则）。
2. 添加环境变量 `VITE_API_BASE_URL=https://<your-backend>/api/v1` 并点击 **Deploy**。

### 回填后端 `CORS_ALLOW_ORIGINS`（关键最后一步！）
复制你的前端 HTTPS 域名（如 `https://flowtracer.pages.dev` 或 `https://flowtracer.vercel.app`），回到 Render / Koyeb 后端环境变量设置：
```env
CORS_ALLOW_ORIGINS=https://<your-pages-domain>
```
> **注意：** 必须为严格 `https://` Origin，**不要加末尾斜杠 `/`**，**不能使用通配符 `*`**；多个域名用英文逗号 `,` 分隔。保存后后端会自动重启生效。

---

## 6. 可选：启用免费 GitHub Actions 保活（防止 Render 免费层 15 分钟休眠）

仓库已内置按需启用的保活工作流 [`.github/workflows/cloud-keepalive.yml`](../.github/workflows/cloud-keepalive.yml)（每 14 分钟轻探一次 `/api/v1/health/live`，未配置变量时自动安静跳过，绝不破坏 Fork 或 CI）。

启用步骤：
1. 打开你的 GitHub 仓库 -> **Settings -> Secrets and variables -> Actions -> Variables**。
2. 点击 **New repository variable**：
   - Name: `FLOWTRACER_CLOUD_HEALTH_URL`
   - Value: `https://<your-backend>/api/v1/health/live`
3. 在 **Actions -> Cloud Keepalive** 点击 **Run workflow** 手动验证一次，确认输出 `Keepalive probe succeeded: HTTP 200 (status=ok).`。

---

## 7. 上线后 3 分钟真实冒烟清单 / 3-Minute Post-Deploy Smoke Checklist

1. **打开前端域名**：进入登录页，确认底部状态点变绿并显示 `服务已连接`（Web 模式）或 `本机 API 已就绪`（桌面模式）。
2. **注册账户**：切换到「注册」标签，使用邮箱和 10 位以上密码创建账户并自动进入星图。
3. **1 键导入官方模板**：在空画布点击 **「打开官方模板库」**（或右上角 **「官方模板」**），任选 1 个中美欧/联合国政策、招投标或科研基金模板，点击 **「导入并创建雷达」**，确认星图立即出现对应 Radar 行星且显示新建/绑定来源数量。
4. **手动触发一次采集**：点击 Radar 行星 -> **「来源与采集」** -> 点击任一来源的 **「手动采集」**，等待几秒确认状态流转至 `succeeded`（证明嵌入式 Celery Worker + Upstash Redis 正常运作）。
5. **验收机会看板**：点击顶部 **「机会」**，测试 `立即行动 · act_now` / `人工复核 · review` / `7 天内截止` 快捷筛选，点开详情测试预算货币格式与 **「复制来源链接」/「复制行动摘要」**。
6. **测试免费 Webhook / 个人微信推送**：进入 **「设置」** -> 在 **「免费 Webhook 实时推送与每日摘要」** 选择个人微信（Server酱 / PushPlus）或企业微信 / 飞书 / 钉钉 / Slack / Discord，填入 HTTPS Webhook 地址 -> **「保存推送配置」**（确认界面仅展示 `https://...xxxx` 脱敏目标）-> 点击 **「发送测试推送」**，确认微信或群聊收到测试告警卡片！

---

## 8. 免费额度边界与 $5/月 VPS 升级路径

### 免费层真实边界（透明说明）
- **Render Free Web Service**：512 MiB 内存（`--pool=solo --concurrency=1` 单并发采集与分析），无访问 15 分钟自动休眠（可通过第 6 步 Keepalive 缓解），月免费运行时长 750 小时（够跑 1 个完整单容器实例）。
- **Neon Free PostgreSQL**：0.5 GiB 存储与月度免费 CU-hours，闲置自动缩容（首请求冷启动约 1–3 秒，容器迁移已内置重试）。
- **Upstash Free Redis**：每月 500,000 次免费命令；嵌入式 Celery Beat 与低频轮询（建议来源间隔 `>= 60–180` 分钟）可稳定留在免费额度内。
- **免费 LLM API**：受限于免费层 RPM/TPM 速率限制，建议通过 `FREE_BETA_MAX_RADARS=3`、`FREE_BETA_MAX_SOURCES=15`、`FREE_BETA_DAILY_ANALYSES=50` 控制用量。需要透明说明：`FREE_BETA_DAILY_ANALYSES` 仅限制每日 `Analysis` 管线调用（新闻/信号智能分析），而政策/招投标/科研基金 `Opportunity` 机会评估运行在独立评估管线上、不计入 `FREE_BETA_DAILY_ANALYSES`；为约束总体 LLM 成本，建议同步调优来源的 `poll_interval_minutes`（如 `60–180` 分钟）与 `FREE_BETA_MAX_SOURCES`。

### 何时升级到 $5/月 VPS + `infra/compose.saas.yaml`
当出现以下任意信号时，建议平滑迁移到 1 台 $5/月 VPS（2 vCPU / 2–4 GiB RAM，如 Hetzner / Vultr / 阿里云 / 腾讯云轻量）：
- 活跃用户超过 5–10 人，或总来源数超过 30 个需要高并发采集；
- Upstash 免费月命令数接近上限，或需要无休眠的 24/7 毫秒级响应；
- 需要启用动态浏览器抓取或更高并发的 Celery Worker。

升级时无需修改业务代码：直接在 VPS 上使用仓库已内置的 [`infra/compose.saas.yaml`](../infra/compose.saas.yaml) 启动完整多容器栈（PostgreSQL + `pgvector` + Redis + API + 独立 Worker + Beat）：
- **必填独立密钥（fail-closed）**：`infra/compose.saas.yaml` 不内置 `JWT_SECRET` 或 `POSTGRES_PASSWORD` 回退值，缺少任一变量会直接拒绝启动；且当 `FLOWTRACER_ENV=production` 时，后端配置校验器会自动拒绝仓库中的公开示例 `JWT_SECRET`。请先通过上方随机命令分别生成独立的高强度 `JWT_SECRET`（>=32 字节）与 `POSTGRES_PASSWORD`。
- **默认仅监听本机回环**：`api`（`127.0.0.1:8000`）、`postgres`（`127.0.0.1:5432`）和 `redis`（`127.0.0.1:6379`）默认仅绑定 `127.0.0.1`（避免公网裸露未加密端口）；在 VPS 上推荐通过 Caddy / Nginx 终止 HTTPS TLS 后反向代理到 `127.0.0.1:8000`，并将前端 `VITE_API_BASE_URL` 指向该 HTTPS 域名、后端 `CORS_ALLOW_ORIGINS` 配对前端域名即可。
