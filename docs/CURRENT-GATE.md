# FlowTracer 当前阶段闸门

更新时间：2026-11-28（公网 Web 公测与仓库主分支同步）。

## Web 公测部署与验收范围

公网部署已推进至 `feat/vercel-zero-card@deda16f`（经 `73df045` → `22ca45c` → `e5ea15a` → `deda16f`，基于已复审的 `c41645a`）：
- `73df045` / `22ca45c`：Vercel 同源前后端 + Neon PostgreSQL + Upstash Redis 公网冒烟通过（注册、刷新会话、导入雷达、Federal Register 200 抓 / 154 入库 / 46 跳过、机会页首屏优先展示已评分卡片与 `演示评分` 标识、星图空白平移与阻尼缩放、窄屏 0 横向滚动）。
- `e5ea15a`：线上复测确认 Grants.gov 旧 RSS 已永久失效（TLS 证书链失败且页面退化为 HTML SPA），替换为官方 NSF 即将截止资助项目 RSS（线上实测 4/4 `succeeded` 并即时评分）；修复 SAM.gov 301 重定向越界（旧 `site_policy_denied` 已消除，当前收尾阶段仍存在 `internal_collection_error` 待单独排查）；加固 `SafeFetcher` IPv4 优先与 TLS 证书失败非重试。
- `deda16f`：新增个人微信双通道（Server酱 `serverchan` / PushPlus `pushplus`，Alembic 扩展迁移 `20261127_0012` 已自动升库）、Vercel Production 静态定时任务 `scheduled-collect`（每 4 小时）与 `daily-digest`（每日 08:30 CST）及 `CRON_SECRET` 保护的同批真模型重评接口。本地后端 `ruff`/`mypy`/`architecture_gate`（`p0_total=0, introduced=0`）/`test_contract_freeze` 全过，`pytest` 250/250，前端 `tsc`/`vitest` 43/43/`vite build` 通过。
- 仍待公网配置与实测：在 Vercel 配置 `CRON_SECRET` 验收定时执行、接入真实 `openai_compatible` 大模型做同批原文评分对照、实测真实个人微信/群机器人送达。桌面发行沿用独立验收记录。

[公网入口](https://flowtracer-beta.vercel.app) · [部署配置与健康检查](CLOUD-FREE-DEPLOY.md)

## Wave 6 本地复审

总控签发 6.2 Astra 对 `feat/saas-web-mvp@c41645aa30aee11965810aca25d0d25905cfdbb8` 的独立复审。基线 `fb6a70b94051faa96f250fea897bfb3e8d0b8a7c`。本轮核对两个 Webhook P1、0010 升级切换规则和对应回归，可使用现有镜像运行独立、仅回环可访问的临时实库。功能分支推送另需用户授权。

**裁定：功能分支推送技术 GO，P0=0、P1=0，保留一项 P2。** 本结论适用上述精确提交。公网部署、真实第三方 Webhook 端点送达及持续采集仍待独立验收。

| 上轮问题 | 本轮证据 |
| --- | --- |
| 慢批次重复推送及旧领取回写 | PostgreSQL 测试中 39 条通知送出 39 次。前 38 条各模拟耗时 8 秒，第 39 条在第 304 秒领取，重叠调度额外发送 0 条。旧领取的迟到回写无法覆盖下一次领取结果。见 `backend/tests/test_saas_postgres_e2e.py:1519`、`:1581`。 |
| 停用、删除或轮换后继续使用旧配置 | 每次领取重新读配置；实库测试覆盖两次领取之间停用、删除、轮换地址，以及旧目标成功和失败时的新目标状态。已领取且已在发送中的请求可以完成。见 `backend/app/services/webhook_delivery_store.py:253`、`backend/tests/test_saas_postgres_e2e.py:1757`。 |
| 0010 升级后历史重放 | 已有 `last_sent_at` 的配置只选创建时间严格晚于该时刻的未跟踪未读通知；无该值的配置使用初始回看窗口。旧版没有逐条回执，因此创建时间等于或早于分界线的历史漏发也不会自动补送。见 `backend/alembic/versions/20261125_0011_webhook_delivery_tracking.py:47`、`backend/tests/test_saas_postgres_e2e.py:616`。 |

剩余 P2：旧请求在途时，如果用户删除配置，随即用完全相同的供应商和地址重建，旧请求仍可能把错误和退避时间写到新配置。用真实 ORM 和内存 SQLite 确认旧配置的匹配条件仍命中新记录。后续可按配置创建代次匹配，并覆盖同地址重建用例。见 `backend/app/services/webhook_delivery_store.py:80`。

总控独立使用 PostgreSQL 16.15、pgvector 0.8.6、Redis 7.4.11 复跑。Alembic 空库升级至 0011，模型校验无差异；专项实库验收 7/7，另一个全新数据库中的既有六套回归 96/96（4 项警告），共 103/103。发送器为模拟端点。两套数据库所在的专属容器均已清理，按本轮标签复核残留为 0。此次仅更新本地闸门记录。

## Wave 5 本地验收

总控签发基于 `feat/saas-web-mvp@ab50387` 的 20 个修复文件的本地验收。使用已有镜像与独立临时 PostgreSQL 16、pgvector 和 Redis，执行新增 6 项实库测试以及 opportunity、resources、intelligence、notifications、alpha_e2e、acquisition_change 六套回归。通过后清理专属容器、本地提交修复并对该提交独立复审。

验收通过，签发 6.2 Astra 对本地提交 `fb6a70b94051faa96f250fea897bfb3e8d0b8a7c` 的独立复审，父提交 `ab50387`。使用 PostgreSQL 16.15、pgvector 0.8.6、Redis 7.4.11，新增实库测试 6/6。既有六套首轮 94/96，两个迁移子进程误选系统 Python；改用当前测试解释器后，从另一组全新容器复跑 96/96（4 项警告）。两轮均按所有者标签与 ID 清理，专属容器残留均为 0。Web API 15/15、Rust 桌面截止窗口定向测试 1/1、OpenAPI 快照通过。Webhook 使用模拟发送器。

**总控与 6.2 Astra 复审结论为 NO-GO。** 已实测通过旧 0010 带数据升级、失败账户与正常账户公平派发，以及两连接逆序提交后的补送。冻结功能分支推送与对外公测。以下行号对应 `fb6a70b`。

| 级别 | 证据 | 复验条件 |
| --- | --- | --- |
| P1 | `backend/app/services/webhook_dispatch.py:498` 在批首取一次时间，后续所有通知均以此作为领取时间。用候选派发器、SQLite 和模拟发送器，前 38 条各按 8 秒计，第 39 条领取时已距离批首 304 秒。领取超时阈值为 300 秒，第二个派发任务同时发出了第 39 条。39 条通知产生 40 次发送。台账完成更新只按通知 ID 定位（`backend/app/services/webhook_delivery_store.py:218`）。 | 每次实际领取时单独计时，回写须对应当前这次领取。慢批次与第二个任务重叠时，第 39 条只发送一次，过期任务不能覆盖后续投递结果。 |
| P1 | `backend/app/services/webhook_dispatch.py:521`、`:533` 对每条通知复用批首读到的目标配置。用两条通知验证，在第一条的模拟发送器内提交停用后，尚未领取的第二条仍被发送。已轮换的旧地址也走同一代码路径。 | 每条领取时读取有效配置及目标，验证在两次领取间停用、删除和轮换。已撤销的目标不再接收后续通知，旧配置的回写不能覆盖新配置。 |
| P2 | 0010 的旧配置只有最近发送时间，0011 的逐条台账初始为空，首次选择可重放近 24 小时已投递但仍未读的通知（`backend/app/services/webhook_delivery_store.py:84`）。 | 明确升级切换时对历史通知的补发规则，用已送未读、未送未读和新通知验证。 |

## 2026-11-25 修复候选复审

总控签发本地复审，分支为 `feat/saas-web-mvp`，前次候选为 `8bae54dee2881a1264279eb2f4b9234c541c756f`，本次候选为 `ab503875f15de7a8c24303eef531da835cf84b70`。范围包括三次修复提交、12 项既有问题、旧数据库升级兼容性及交接测试证据，并裁定该候选的功能分支推送申请。

**裁定为 NO-GO，暂缓将本候选推至 `origin/feat/saas-web-mvp`。** 本地远端跟踪引用为 `8501c72`，正常推送会发布 4 个提交，含 `8bae54d` 的 README。该分支已被 README 用作公测用户的克隆入口。下列三项 P1 阻止放行，行号对应 `ab50387`。

| P1 | 复核证据 | 放行前的复验 |
| --- | --- | --- |
| 已使用旧版 0010 的数据库不会获得三个新列 | 远端跟踪提交已有 `20261123_0010`。候选在同一迁移中追加通知游标及摘要三列，而 ORM 直接读取它们。实测 Alembic 从旧 0010 到当前 head 为 **0 步**。见 `backend/alembic/versions/20261123_0010_saas_webhook_configs.py:40`。 | 保留旧 0010 的定义，新增后继迁移。用旧提交实际升级至 0010，写入示例配置，再以新候选升级，验证字段、原数据与 Webhook 读写。同时覆盖空库安装。 |
| 一个账户投递失败可阻塞其他账户 | 调度按全局时间取最早 50 条，失败后只在这 50 条中跳过该账户。使用候选派发函数、SQLite 和模拟发送器，A 有最早 50 条且首条持续失败，B 有第 51 条且发送器正常。连续三轮只尝试 A 的首条，B 被尝试 0 次。见 `backend/app/services/webhook_dispatch.py:494`。 | 为不同账户保留处理机会，给失败项退避。A 故障期间 B 须能送达，A 恢复后积压须能补送。 |
| 已提交的通知可能永久落在游标之前 | 通知时间默认取 PostgreSQL 的事务开始时间。若先开始的事务后提交，派发器可先送达另一事务的通知并推进游标。用候选查询和 SQLite 模拟该可见顺序，旧时间的通知已入库但未被查询选中。见 `backend/app/models/notification.py:86`、`backend/app/services/webhook_dispatch.py:467`。 | 按通知身份可靠跟踪待发与送达；用两个 PostgreSQL 连接逆序提交，再以重叠派发任务核对漏发和重复投递。 |

**其他复审发现**

- P2：同账户并发导入同一模板时，雷达和来源的存在性在配额锁之前查询；后一请求可能错误返回 429 或撞上唯一约束。应按当次事务的最新状态判定复用。见 `backend/app/services/saas_presets.py:253`。
- P2：重新导入旧模板时，复用的 URL 来源只补评分配置，旧 `single_page` 和空采集配置仍会保留。应验证升级前的默认来源能发现详情，同时保留用户主动设置。见 `backend/app/services/saas_presets.py:198`。
- P2：复用来源时可覆盖用户显式选择。实测 `policy_profile_enabled=false` 及 `profile_version=freelance-v1` 两种来源经合并后均改按政策规则评分，影响已绑定它们的雷达。见 `backend/app/services/saas_presets.py:72`。
- P2：Web 临期筛选已传双边时间窗口；桌面 IPC 丢弃 `deadlineAfter`，会把仍标为 active 的过期公告计入列表和总数。测试还断言该字段被丢弃。见 `frontend/src/api/desktop.ts:128`、`frontend/src/api/web.test.ts:1088`。
- 每日额度按 `Analysis` 记录计数；机会评分另行调用模型。部署说明应明确这个额度的成本覆盖范围。见 `backend/app/services/saas_quotas.py:99`、`docs/CLOUD-FREE-DEPLOY.md:222`。

**本轮验证与交接证据**

- 总控在候选源码上独立复跑：模板/配额 ORM、Webhook 和 SaaS 路由共 26 项通过，日期、预算、多字体 PDF 和无标题 PDF 定向 6 项通过。Web API 15 项、TypeScript、OpenAPI 快照和提交差异空白检查通过。Compose 静态配置缺密钥退出 1，提供测试值退出 0，API、PostgreSQL、Redis 的默认发布端口均绑定回环地址。
- 交接方报告 PostgreSQL 16 新库验证包括 5 个模板、14 个来源、19 条绑定，核心五套 84/84，另跑的采集变更套件 10/12。后两项固定 `attempt_started_at` 为 2026-10-05 并与实际完成时间相减，已超过 int32 毫秒范围。这些用法在基线即存在；应修复测试时钟并复跑。交接所述 `verify_pg_e2e.py` 未随候选提交，本次没有独立复跑这份脚本、真实 PostgreSQL 或公网投递。

## Free Beta Web SaaS 分支审阅

总控签发本地审阅。分支为 `feat/saas-web-mvp`，基线为 `7751f39d765aa56fa2252b0d12c1a731a4e1417e`，候选为 `8bae54dee2881a1264279eb2f4b9234c541c756f`。范围包括四个提交的代码、迁移、接口契约、部署配置、中英 README 及本地定向验证。合并和公测部署须另行裁定。

**总控结论为 NO-GO。** 下表记录本候选的 6 项 P1。完成修复及对应回归后重新审阅。

| P1 | 证据（行号基于 `8bae54d`） | 复验条件 |
| --- | --- | --- |
| 首次应用模板违反外键 | `backend/app/services/saas_presets.py:254`。新来源和绑定在同一次 flush 中写入。用候选 ORM 和立即外键做本地验证，实际顺序为 `radars → radar_sources`，随后外键失败。现有接口测试使用内存假会话。 | 空账户在 PostgreSQL 首次应用模板成功，再次应用时复用原对象。 |
| 公采和科研模板的评分路径错误 | `backend/app/services/saas_presets.py:99`、`backend/app/services/opportunity_evaluation.py:172`。Grants.gov 模板在入库和评分时均实际选到 `freelance-v1`。科研模板的 `academic` 雷达被评分查询排除。 | 从模板创建到抓取、入库、评分，采购和科研用例均得到预期政策规则及评分记录。 |
| 日常操作不执行公测配额 | `backend/app/services/saas_quotas.py:115`。雷达和来源限额仅在导入模板时调用，每日分析限额没有生产调用者。 | 对手动创建、模板和实际分析任务执行账户配额，并覆盖并发和重试。 |
| Webhook 批量通知会漏发 | `backend/app/services/webhook_dispatch.py:487`。每批最多 50 条，用投递时间作为下一批创建时间的下界。同账户首批成功即可跳过第 51 条已存在的通知。测试推送及摘要也能推进同一时间戳。 | 51 条合格通知跨批次完整送达，发送测试、摘要、出现单条失败时均不跳过待发通知。 |
| 截止时间丢失明确的时区偏移 | `backend/app/services/opportunity_facts.py:385`。普通输入 `2026-12-31T17:00:00+08:00` 实际得到 `17:00Z`，正确值为 `09:00Z`。 | 正负偏移日期换算与 UTC 一致，过期过滤和提醒使用同一时刻。 |
| 生产 Compose 接受仓库公开的 JWT 签名密钥 | `infra/compose.saas.yaml:29`。缺少环境配置时使用固定示例值，API 默认向所有接口发布端口，部署指南同时将这份 Compose 推荐给 VPS。后端的长度校验接受该示例值。 | 用于共享部署时缺少独立密钥应拒绝启动，本地快速启动须限制监听范围或使用独立生成的密钥。 |

**其他 P2**

- 10 个 URL 来源模板均采用 `single_page`。当入口为列表页时，只监测列表本身，无法从中采集详情页独有的公告与附件。按来源验证详情发现范围及去重。见 `backend/app/domains/preset_catalog.py:65`。
- 默认 Web 来源的 MIME 白名单与运行策略取交集后排除 PDF，普通 URL 来源会在解析器前被拒绝。见 `backend/app/services/acquisition_policy.py:186`。
- PDF 解码为所有字体合用一张字符映射，字体重用同一字形编码时会改变原文。见 `backend/app/services/pdf_parser.py:83`。
- `USD 2-5 million` 的预算区间被解析为 2 至 5,000,000 美元。两个端点应分别为 2,000,000 和 5,000,000。见 `backend/app/services/opportunity_facts.py:471`。
- “7 天内截止”和“30 天内截止”只传上界，服务端查询会包含已过期公告。分页和总数均需按完整时间窗口查询。见 `frontend/src/features/opportunities/OpportunityPage.tsx:264`。
- README 快速开始默认克隆 `main`。本地 `origin/HEAD → origin/main@7751f39`，该提交没有下一步所用的 `infra/compose.saas.yaml`。公开说明应指定可用的 Beta 分支或已含该文件的发布引用。见 `README.md:100`。

本地定向验证为后端 101 项通过（模拟传输及运行器，另 1 项未选），Web API 14 项通过，TypeScript 类型检查、OpenAPI 快照及 Git 空白检查通过。README 的 46 处相对链接和锚点（23 个不同目标）在候选树中均可解析。后端借用已安装依赖的 Python 环境，加载本工作树源码。首次导入的外键验证使用 SQLite 内存表与候选 ORM，PostgreSQL 迁移及首次导入、公网持续运行和真实 Webhook 送达仍待验证。

## 当前状态：Backend READY_FOR_FRONTEND；FE-G1–G4 PRODUCT ACCEPTED；INT/Release 尚未准入

- 总控验收代码 `7789fac068915d1846cfcc4d266a1da95b715f5b`：G3 **ALLOW_WITH_P2**，P0/P1=0。最终提交独立 UI 回归 69/69 passed（0 retry、6.7m）；未变源码继承 23/23 unit、22/22 Rust、typecheck/Web build 与锁定离线 debug 构建。真实原生进程重开恢复，以及非空 Signals→Bookmark/Memory 搜索、Opportunity 评分/只读载荷、两类通知已读链均取得隔离数据库证据。见 [G3 验收记录](FE-001-G3-ADMISSION.md#最终产品验收2026-10-24)。下文旧待验收文字仅记录各自历史检查点。
- G4 总控 ALLOW_WITH_P2：产品代码 `679b03210ae8710a1dc7fab697543e3cdb0cd9ad`，完整 UI 71/71、锁定 currentUser NSIS 及实际安装/启动/正常退出/重开/离线提示通过。实际安装路径与计划不同、中间向导未完整观察，详见 [G4 验收](FE-001-G4-ADMISSION.md)。G1–G3 已合并 PR #88。G4 已由 PR #89 合并，合并提交为 `7751f39d765aa56fa2252b0d12c1a731a4e1417e`。其后由总控另签精确 post-merge main 的 INT-001；INT/Release/教程未完成或准入。Browser disabled / PLUGIN-1 deferred 不变；下文条件准入及待验收文字仅属各自历史。

- 2026-10-23 用户视觉裁定：在 FE-G3 候选中移除共享背景随鼠标移动的视差，保留原星空自主动画、旋转及 Radar/画布手势；下文 POINTER39 仅为 G2 历史验收证据，不是继续保留该效果的现行要求。此裁定不批准 G4、Integration 或 Release。
- 2026-10-24 较早 G3 检查点（已由上方最终验收取代）：当时已观察离线演示及隔离真实账户的原生进程重开恢复；隔离后端定向 4 passed，注册/登录、空页面、Radar 创建及恢复已验证，当时尚无非空 Memory/Opportunity 原生证据。详见 [G3 记录](FE-001-G3-ADMISSION.md)；该历史检查点本身未批准 G4/Integration/Release。

- 总控采纳 FE-G2-PRODUCT-GATE73 的 ALLOW：代码 `74059db8d9c5f2e62e027f89c6b5b8f4d9cf49bb`、现状提交 `f8ec2ed972be9c1f52429097820a767b6c3ab381`，承诺的 AUTH/Radar/Source/collect/Signals/视觉与键盘范围验收通过；P0/P1/P2=0/0/1（pointer附加复位断言）。审查者参与过 motion30/记录，属于过程隔离评审而非完全独立第三方；总控独立采集的原生/API/数据库与测试证据分列保留。不将G2通过等同完整FE或集成/发布通过。
- G3 实现分支 `feat/fe-001-g3` 与 G2 原分支保留。G3 已在上方精确代码提交验收；旧实现 lease 均已在 checkpoint 失效。G4 启动须满足上方条件并使用新任务；INT/Release/教程另行准入，Browser/Plugin 不恢复。

### G2 验收输入快照（下列旧“待验收”文字记录当时边界，由上方 GATE73 裁定取代）

- 已核实合并的 Backend 产品基线为 `fc180a1d2eba32935fba6ee6c128f9b2d7015574`；本轮未核验或声明当前远端 SHA。G1 基线为 `24e2ebd14ac559ae9251424f30a4295f3006e0a0`。当前本地代码候选 `feat/fe-001-g2-api@74059db8d9c5f2e62e027f89c6b5b8f4d9cf49bb`，已包含 wire27、motion30、pointer39、CAMERA53/56 与测试工具安全修复；现状文档可作后续独立提交，不混作代码验证 SHA。未 push、未 merge，不得冒充 main/远端。
- Backend **READY_FOR_FRONTEND** 只表示 Static/Native Alpha v0.1 后端交接就绪。FE-G1 骨架已独立验收；总控在 2026-10-13 对 `24e2...` 完成 source/scope、typecheck、13 unit、web build 与 13 UI E2E 检查。后续 G2 原生链路证据与新版视觉验收分别记录，不回填为 G1 基线的独立原生复跑。
- [FE-001-G2 准入](FE-001-G2-ADMISSION.md)冻结真实接口范围。Radar CRUD、Source create/bind/分页/单次 collect poll、Signals 列表/详情及 lifecycle/focus 已实现。VERIFY62 在 `755ba90205a1b13f8215e32c620efe941535bffb` 上唯一 full UI `45/45 passed`（4.1m，0 retries）。670的 typecheck/15 unit/20 Rust/locked-offline desktop build PASS；740只改Vitest开发依赖，VERIFY67重新取得15 unit/typecheck/build及全依赖/生产依赖audit均0。按独立安全65引用未变产品/生产依赖的UI、Rust、native证据，不混称同一次全量。
- 真实原生 FLOW31 已通过 1 个 Radar、1 个 RSS Source 绑定、唯一 collect queued、guarded 离线生产处理、UI 自动 `queued → succeeded` 且计数 `1/1/0/0`、Signals 真实列表/详情（77.6、正文）及返回 Canvas；这关闭指定原生链路缺口，但不是 Worker/Router/WS/notification、完整安全矩阵或全面 native E2E。PACKAGE32（SHA-256 `BB2B948AF880F0DF4C0878CCBE47C4385F4DCEEBDD8EC042628251369B30280D`）随后在 NATIVE35/36 中真实启动并通过离线 Demo 旋转/前景分离/详情面板观察；初始静止由应用“减少动态效果”开启造成，仅关闭该应用偏好，未改系统设置。原生未独立计时完整 120s 周期，精确周期依据 CSS 与此前 Edge 定向证据。
- POINTER39 根据用户明确要求增加共享背景的小幅鼠标视差（水平最大 12px、垂直最大 9px、180ms 平滑），不移动 Radar/导航/面板，不改变拖动缩放或 Backend；quiet/system reduced-motion 关闭跟随，失焦/离开/拖动复位。typecheck/web build 通过；一次 Edge 定向集取得 4 PASS、1 测试解析 FAIL、1 未运行，失败是 CSS 将零位移序列化为单值 `0px`。ASSERTION40 只规范化测试读取，针对未完成两项取得 2/2 PASS；不冒充一次六项全绿。PACKAGE42 离线桌面构建通过，新 exe SHA-256 `8B2A0D1D5E641BB0366BCF10691E7C313F9C960C17BF2A447C4BBAFA6B8384C6`，PREVIEW43 已打开到离线 Demo；精确指针位移断言来自 Edge，不声明全面 native/E2E。resume/keyboard 后由 NATIVE51 定向关闭，见下文；FE-G2 仍未产品验收。
- 仍禁用/阻塞：Dynamic/Advanced Browser **disabled**（`BROWSER_DYNAMIC_ENABLED=False`，`allow_browser=True` fail-closed）；R3 真实执行为 **BLOCKED**，须另签 B 阶段 lease；R4/R5 未准入。R3 离线增量位于分支 `feat/acq1-r3-fail-closed-offline`（docs/54/55/56/59 在该分支，**未合并**）。
- 阶段分离：FE-G2 operation admission 不等于 FE-001 产品验收。Integration（INT-001）与 Release（REL-001）仍未准入；PLUGIN-1 为 **POST-v0.1 / deferred**，不构成 Frontend 前置条件。
- NATIVE-LIFECYCLE51 已在隔离原生环境验证同一 Radar `active → paused → active`，对应 pause/resume 各一次成功 POST；Tab/Enter、取消确认、确认后焦点恢复及 Escape 返回节点均通过。CLEANUP52 已精确清理本轮测试窗口、账号、tmpfs 数据与专属容器/网络，其他资源未动。不代表完整 FE-G2 产品验收。
- CAMERA53 只在节点数0→非0时自动fit，修正首个Radar不可见和详情过时说明。除早期13项定向外，现已进入755的45项full与最新desktop包；新exe SHA256 `AC2A2361B02A7BBFC053C27F0AA647F26E9EFBAC809A013FE74BDB41103ACD14`，未重新启动原生认证。当前候选已本地提交，产品Stage Gate仍须单独裁定。
- CAMERA-REVIEW54 两文件 SHA 匹配，源码复核 P0/P1/P2=`0/0/1`，无源码 BLOCK；P2 为 viewport 回归未显式构造旧 camera 必定离屏的前置条件，后续需补强确定性，不把 13 项通过写成该缺陷修复前必定失败的证明。未因此重跑认证或完整原生流程；源码复核不替代最终提交的 Stage Gate。
- CAMERA-REGRESSION56 已加强 REVIEW54 的离屏前置：聚焦空画布并右移超过一屏，以真实 worldX 确认旧相机坐标 < -500px，再断言不按 F 新节点完整可见；typecheck/build 与唯一 create 目标 1 PASS。RECORD55 的 README 标识检查失败保留；本轮补齐 CAMERA53 标识重新定向检查。REVIEW57 只读裁定后停点，不提供 full regression、原生包更新或提交许可。
- REVIEW57 已裁定该测试前置P2关闭，P0/P1/P2=0/0/0。VERIFY59曾因旧entry断言230s而10PASS/1FAIL/34未运行；REPAIR60仅对齐已批准120s并目标PASS，755随后45项全绿。失败证据保留，不将未运行项改写为通过。
- AUDIT64归因开发链Vitest/mocker/tinypool的moderate1/critical2；独立安全65裁定P1、非已证实桌面运行漏洞。SECURITY66仅pin Vitest4.1.11+lock，禁用安装scripts、无audit-fix/force；生产依赖变化0、tinypool移除。首个PS审计包装失败保留；VERIFY67显式审计全依赖及omit-dev均0、15unit/typecheck/build PASS，独立69复核关闭状态。Browser仍disabled，Backend/API/schema/生产依赖未变。
- SECURITY-CLOSURE69 已独立核SHA/锁图，确认安全P1关闭、源码/依赖P0/P1/P2=0/0/0，认可未变UI/Rust/native证据继承。DOC70 四份现状文档身份/必要引用/代码未变/diffcheck PASS。代码 `74059db...` 为 READY_FOR_G2_PRODUCT_REVIEW；仍保留 REVIEW46 附加pointer断言P2，不准入G3/INT/Release。总控 DOC71 仅记录该结果并定向检查；COMMIT72 仅允许四文档本地提交，截止23:18+08、MaxIterations=1，无push/PR/merge，完成即STOP。
- 执行权：上述实施/验证/预览 lease 均在各自 checkpoint 停点；EVIDENCE37/38 因原 FE 执行端 Git 权限失败，未写文档，不能追认成功。50/51/52/53 已停点；CAMERA-REVIEW54 为单独有界只读源码复核，NATIVE-CAMERA-RECORD55 仅同步四份现状文档并定向检查后停点。记录不授权后续修改、原生验证、commit/push/PR/merge 或下一阶段。G2 尚未产品验收，G3、INT-001 与 REL-001 仍未准入；下一操作须按 `GOVERNANCE-V2 §12` 另签。
- 能力与证据指针：`docs/68-ACQ1-CAPABILITY-MANIFEST.md`（I1 能力清单）、`docs/69`（阶段报告）、`docs/70`（交付包说明书）、`docs/71`（收口计划）。

## 历史操作记录（以下不提供 live authority）

- PR #83 已 MERGED；精确 merge/main `673f4b8f30bd1f7229510a1db8872e680b5a1fee`。CONTROL_EPOCH=GOV-2.1 已生效。下面 FT-GOV-V2.1 候选记录已结束，仅作历史，不表示 epoch 仍待生效。
- 当前操作：总控只修订现有 [GOVERNANCE-V2 §11.6](GOVERNANCE-V2.md#116-r3-host-binding-最小补充合同2026-10-02控制-pr-合并后可申请新-lease)、本 gate 与看板，冻结 H1 最小 offline adapter 边界；此控制 PR 合并前不实施 H1。
- 只读审查已结束：Backend Preflight-02 部分报告因错误依赖路径停点。总控通过 Git tree 核实真实依赖为 `contract_v2.py → dnr_offline/contract.py`；这是路径核验错误，不是新增 R3 安全缺陷，不再重复整次 preflight。
- 来源资产 `a3980682b7fd306f130250978c3ef6dade224233` 仅供新 lease 审查/复用；旧 scope REVOKED。Backend 当前 STOPPED，fetch-only lease 与 preflight lease 均已结束。旧 dirty/untracked 全保留。
- R3 BLOCKED、Browser dynamic disabled / runtime NO_GO；R4/R5、正式 WP3/WP4+、PLUGIN、Frontend、Integration、Release 未准入。静态 DAG 不被 Browser 自动 veto，但仍需独立实际依赖准入。
- 当前验收：仅三文档差异、链接/边界一致性、v2/v2.1 回归、独立 P0/P1=0。不得跑 PR #82 或业务测试、Browser/Docker/CDP/session/install，不改业务/API/Schema/production config。
- 合并后总控可另签 H1（一次 offline increment + 一次 targeted verification），未绑定 native/tunnel ports 仍明确 NO_GO；失败 REPORT+STOP，不自续 repair/commit/push/下一增量。H2 和真实执行须另签许可。

```text
Task ID: FT-GOV21-R3-HOST-CONTRACT-01
Control Epoch: GOV-2.1
Parent Goal: Freeze minimum host binding needed for R3
Exact Baseline: 673f4b8f30bd1f7229510a1db8872e680b5a1fee
Exact Branch: codex/r3-host-binding-contract
Authorized Operation: One three-document contract increment and one document validation
Allowed Files: docs/GOVERNANCE-V2.md, docs/CURRENT-GATE.md, docs/02-DELIVERY-BOARD.md
Allowed Tools: apply_patch; read-only Git/file/link checks
Forbidden Operations: business/test/install/runtime/network publication/merge/old task continuation
Max Iterations: 1
Hard Deadline: 15 minutes from operation start
Expected Evidence: Scope/link checks, H1 boundary and unchanged safety invariant, no drift
Stop Condition: One validation result or failure/deadline/revocation; no implicit commit
Next Authority Owner: FlowTracer controller
```

## 历史：FT-GOV-V2.1 修订候选与已完成操作

## 当前最高控制：FT-GOV-V2.1

- 来源基准：`main@335c6a2da418b2d3b2c4c70b59ee3d20d08c08cb`，包含 PR #80 Governance v2、#81 composite contract、#82 offline harness。合并后的 main 是该基准后代，不要求等于父基准。
- `CONTROL_INTERRUPT=ACTIVE` 已于总控收到指令即时生效，不等 PR。仓库 epoch：GOV-2.1 **待本修订 exact-head 合并**；下面旧许可无后续执行权。唯一核心治理为 [GOVERNANCE-V2 §12](GOVERNANCE-V2.md#12-governance-v21--live-authority--in-flight-task-control)。
- 本阶段唯一范围：四份现有控制文档修订、独立治理 Review、控制 PR/精确合并；每一步另签有界操作 lease。不是旧工程 Goal 的恢复。
- Capability：R3 BLOCKED、Browser dynamic disabled / runtime NO_GO；Execution Authority：旧工程 NONE。原 Backend 与 GitHub 角色均 STOPPED、无活动命令，完整快照在 §12.5。Backend `a3980682b7fd306f130250978c3ef6dade224233` 仅是角色报告的中断前历史产物，未在本阶段验收/发布；不恢复收尾、测试或提交。
- 原始 dirty/untracked、历史失败与已消费 session 全保留；总控工作树既有 `backend/tests/test_error_paths.py` 删除改动及 `.r3-control/` 不纳入本 PR，不恢复/清除。
- PR #82 的离线证据按 evidence-once 引用，输入未变不重跑；OFFLINE HARNESS READY 不等于 R3 PASS。PR #79 DO NOT MERGE，须另签针对 v2/v2.1/current main 的重评或 supersede/close。
- 禁止业务/API/Schema/migration、Browser/Docker/session、依赖安装、production config、R4/R5、正式 WP3/WP4+、PLUGIN/Frontend/Integration/Release。v2 Risk/DAG/A1/安全 invariant 保持；本修订不授权下游。
- 必读：本文件、GOVERNANCE-V2、00-PROJECT-CONTROL、02-DELIVERY-BOARD 的本次范围；不回读整套历史。
- 验收：仅四文档 diff/链接/合同一致性、v2 回归、epoch/lease/checkpoint/revocation/等待/循环/状态分离、FT-GOV-002；独立 P0/P1=0。不重复任何业务或 PR #82 测试，不运行 runtime。
- 合并后声明 CONTROL_EPOCH=GOV-2.1 并 STOP。不自动恢复旧 Backend；未来任何工程须完整 NEW TASK AUTHORITY，泛称“继续”不是 operation lease。

### 当前修订操作 record（候选；后续步骤须重新签发）

```text
Task ID: FT-GOV-V2.1-DOC-01
Control Epoch: GOV-2.1 operational amendment; repository activation pending merge
Parent Goal: Record FT-GOV-V2.1 without restoring engineering authority
Exact Baseline: 335c6a2da418b2d3b2c4c70b59ee3d20d08c08cb
Exact Branch: codex/governance-v2-1
Authorized Operation: One governance-only documentation increment and one targeted document validation
Allowed Files: docs/GOVERNANCE-V2.md, docs/CURRENT-GATE.md, docs/00-PROJECT-CONTROL.md, docs/02-DELIVERY-BOARD.md
Allowed Tools: apply_patch; read-only Git/file/link checks
Forbidden Operations: business edits, tests, install, runtime, push/PR/merge, old task continuation
Max Iterations: 1
Hard Deadline: 15 minutes from this operation start; no self-extension
Expected Evidence: Four-document diff, v2 invariant preservation, scope/link checks, task snapshots
Stop Condition: Document check result or failure/deadline/revocation; no automatic repair/commit
Next Authority Owner: FlowTracer controller, under FT-GOV-V2.1 user package
```

已完成中断快照 lease（两个原角色，单次只读、15 minutes、无 runtime/测试/提交）已 EXPIRED。新 Review/commit/publication/merge record 必须绑定届时精确 SHA，不由上述 Parent Goal 自动推导。

## 历史控制记录（以下准入/下一步文字不再提供 live authority）

## 现行治理切换（本控制 PR 合并后生效）

### R3 composite 离线实施包（本次控制 PR 合并后才准入）

- 来源：`main@35ae356d292c5300f39f99f0726c829ad270b744`，Governance v2 PR #80 已合并；原来源 SHA 保留作历史，不要求 HEAD 与来源相等。
- 唯一新范围：[GOVERNANCE-V2 §11](GOVERNANCE-V2.md#11-r3-composite-最小合同与离线实施包2026-10-01) 的 `composite_v1/` 十文件离线 harness/validator/fixture；不继续库存页 patch loop，不准入真实 Browser/Docker/session。
- Backend 已只读确认 WP4 静态路径依赖 WP1/WP2；仍缺降级/预算/Circuit/Throttle 等精确规则，本包不准入 Router 或削减其产品目标。
- 原 Backend 在唯一 worktree 保留 Plan A 四份 dirty 与历史资产，只提交新白名单。离线通过只能为 `OFFLINE HARNESS READY`，不能称 R3 PASS。
- 本阶段验收：三现有 docs 白名单、diff/link/契约一致性、独立 Review P0/P1=0；不跑业务测试/Browser/Docker。合并后总控另发精确 Backend 离线任务，后续真实执行须审核实际 candidate/hash/plan 后另签唯一许可。
- PR #79 已按 Governance v2 重评为 README-only@`0217c8ea06ea0888e0c699816b6d8e3c368af7a1`，总控静态复核通过，仍 OPEN，等待人类直接合并确认；不追认合并。

- 阶段：Governance v2 CONTROL REBASELINE — GOVERNANCE ONLY；唯一核心治理文档 [GOVERNANCE-V2](GOVERNANCE-V2.md)。来源 `main@31fa751a3c074111f14b640a727a972eb996ef05`（PR #78）；合并后的 main 应为来源后代，不要求相等。
- BE-1..BE-8、AG-0..AG-6、ACQ WP-1/WP-2 完成；R1/R1C/R1D/R1E/R2C 已验收证据原样保留。PR #77/#78 是离线候选交付，不是 R3 PASS。
- R3：**BLOCKED / GOVERNANCE_REBASELINE_REQUIRED**；新的合同只验真实 DynamicFetcher application policy、无网络旁路与可信关联。现有 source_observation/inventory 失败不证明旁路，也不证明成功：inventory 完美性债务 P2；安全归因尚未建立为 P1 未决。
- Browser dynamic **disabled**；R4/R5、正式 WP-3 未准入。已有执行硬化/资源上限/监督、NetworkPolicy 和受控出口不降低。
- WP-4..WP-8、PLUGIN-1、Frontend、Integration、Release **仍未准入**。Browser 不再自动 veto 静态能力；合并后仅可申请 Static/Native Capability DAG 的 Dependency Re-evaluation，须另签实际工作包。
- 当前 Backend Plan A 停点并保留未提交资产；上节 composite 离线包合并前不实施。本阶段不执行任何 Browser/Docker/session，不继续库存页 patch loop。已消费的 session01/02/03 历史事实与标记保留，不追认成功或重试。
- PR #79 重评情况以上节为准；本控制包同步看板 Governance v2 DAG，不让旧串行行反向覆盖现行准入。
- 必读：本文件、GOVERNANCE-V2、00 总控基线、22 Master、29 Work Packages；历史 37/41/49 只在审计时引用，不回读全套。
- 本阶段验收：8 个指定 Markdown 文件白名单；历史 37/41/49 去除新增标记后与来源 Git blob 原文一致；R1..R2C 资产无 diff；相对链接/安全约束/准入/架构一致性、git diff --check；独立治理 Review P0/P1=0。不重复业务全量测试，不运行 Docker。
- 原 Governance v2 包合并后的 STOP 已执行；本次合并后仅可由总控签发上节离线实施包。不得自动执行 R3 session 或 WP-4。

## 历史阶段与证据（以下旧许可/串行语义已由上节 supersede）

- 本控制提交的来源基准：`main@c584fd06ff136025dc6a0aba9815291b16682aa2`；该基准包含 R2C-A4 受控出口证据 PR #68。控制 PR 合并后的 `main` 应为此提交的后代，不要求与父基准 SHA 相等。
- 已完成：ACQ-1 Preflight、Contract Freeze、WP-1（ACQ-1A + H0）与 WP-2（ACQ-1B + D-static）均已通过总控验收并合并。
- WP-2 验收：实现提交 `90c4645c95a96608a35565ca90b022dfb2f1f1a7`，merge commit `70a3b0462e9a9303ddb3f5be56c84ed5d2fead40`；286 passed、coverage 87.61%、P0/P1/P2 = 0/0/0。归档见 `docs/36-ACQ1-WP2-ACCEPTANCE.md`。
- Architecture Governance：AG-0 至 AG-6 全部完成，Architecture Governance Pass 整体结项。AG-5 Conditional Memory Policy 以 no-code characterization audit 收口；AG-6 在 `main@81a9739c986eaef50fa43ba9a7d32689bceddf03` 完成 no-code Final Compatibility Gate 并判定 PASS，无新增代码或 commit。
- AG-5 结论：Memory ownership/bookmark/filter、cosine distance、稳定排序与 top-k 保持在 PostgreSQL/pgvector SQL；六位量化不单独抽取；当前没有 retention contract，不新增或虚构 retention。
- AG-6 证据：Architecture `existing=130 / introduced=0 / resolved=27 / P0=0 / P1=114 / P2=16`，`EX-001/EX-003/EX-004/EX-007` 全部关闭；356 passed、coverage 88.12%（不低于 87.61%）；OpenAPI check、Alembic 空库 upgrade/downgrade/re-upgrade、current `20260830_0004`、alembic check、Compose、Ruff 与 Mypy 均通过，无 API/Schema/ACQ 漂移。
- Preflight 结论：`docs/38-ACQ1-WP3-PREFLIGHT-ADMISSION.md` 准入的证据 Spike 已执行并按 fail-closed 判定 **BLOCKED**；执行分支 `feat/acq-1b-browser-preflight-spike` 的 base/HEAD 均为 `b7cd7b1ce6e1d36bd7607c75f9883367cce6e623`，工作树 clean，无代码、commit、push 或 PR，候选镜像与全部临时资源已精确删除。
- 阻塞缺陷：P0×1（download 默认拒绝无双层证明）；P1×5（hang/回收、DynamicFetcher runtime、双 worker queue 隔离、durable lock/SBOM/双构建、Chromium/engine license）；P2×2（仅 `n=1` 资源样本、BuildKit cache 归属不精确）。完整记录见 `docs/40-ACQ1-WP3-PREFLIGHT-BLOCKED-REPORT.md`。
- R1 结论：PR #54 已通过独立复审与 Backend CI 并合并；R1 P0/P1/P2=`0/0/0`。两次锁定 no-cache 构建、规范化文件系统身份、SBOM/license、301-entry tree、非 root/read-only/network-none 离线运行与精确清理证据完整。
- R2 结论：PR #56 已通过独立复审与 Backend CI 并合并；R2 P0/P1/P2=`0/0/0`。Browser 与独立 control-client 对相同 host-gateway endpoint 的相反可达性、A/AAAA DNS canary、受控 CONNECT/redirect/rebinding 策略、真实运行态硬化与精确清理均形成机器可验证证据。
- R3 首次执行结论：**BLOCKED**，P0/P1/P2=`0/1/0`。R1 锁定镜像只包含 Chromium Headless Shell，而 Scrapling DynamicFetcher 实际要求完整 Chromium executable；DynamicFetcher 未能启动，矩阵未继续，失败项目与临时资源已精确清理。
- R1C 结论：PR #60 已通过独立复审与 Backend CI 并合并；候选提交 `787a0df0548e05431fa60426f48f239ba7195465`，merge commit `df0c3512080f384dbd6c820d7627cbe721e37422`，P0/P1/P2=`0/0/0`。完整 Chromium、双 no-cache 构建、规范化身份、SBOM/license、UID 10001 DynamicFetcher 与受控 Crashpad 目录证据完整。
- R2C 首次执行结论：**BLOCKED**，P0/P1/P2=`0/1/0`。Chrome、browser tree、Debian inventory、SBOM/license 均匹配 R1C，但 full-root normalized identity 无法由合并后的权威来源重建；网络矩阵未启动，临时对象已精确清理。
- R1D 结论：PR #63 已通过独立复审、Backend CI 并合并；candidate `a804a371ec99615278c2cd60f442dc58299ff7c5`，merge commit `db9c4fad0ca826b472d18d85c69db53848cfcd94`，P0/P1/P2=`0/0/0`。两次 no-cache 构建的 Runtime Identity v2 逐路径 manifest 字节一致，完整 Chromium、SBOM/license、UID 10001 DynamicFetcher、Crashpad、历史资产保护及精确清理证据完整。
- R2C-A2 结论：**BLOCKED**，P0/P1/P2=`0/1/0`。网络矩阵前的 Runtime Identity v2 门禁发现 10,340 个路径中仅 `/etc/shadow` 字节跨日漂移；Chrome、browser tree、Debian、SBOM/license 与 runtime/audit 边界均匹配，网络矩阵未启动，临时对象已精确清理。
- R1E 结论：PR #66 已通过独立复审、Backend CI 并合并；最终 head `3636dd261ece31c046406aa7b2279f6f7bd7dad8`，merge commit `cac5b4e1908801ff4ed1a96c2388a0a71653d6ee`，P0/P1/P2=`0/0/0`。`/etc/shadow` 保持完整纳入 identity，锁定非密码账户 `sp_lstchg=0`；双 manifest authority 为 payload SHA `5f4cf5acdf06a86f9b8907375f6f8f239ecf18152762b889f1e254b01e447e3b`、manifest SHA `f8d8bd0b64dfac53e244b00f29fbc9f18ed44b94491323b3f49ba2af191912e8`。
- R2C 结论：PR #68 已通过独立复审、Backend CI 并合并；最终 head `e4f636bd88ba8c298ca7b1ec1e074b5bcd1351e1`，merge commit `c584fd06ff136025dc6a0aba9815291b16682aa2`，P0/P1/P2=`0/0/0`。A4 双 no-cache 构建与 R1E 逐路径 Runtime Identity v2 完全一致；受控出口、旁路拒绝、真实 DynamicFetcher 和精确清理证据均通过。旧 A3 BLOCKED 证据保持不变。
- 当前停点：仅 R3 Application interception matrix 待本控制 PR 合并后重新准入；R4-R5 与 WP-3 正式实现继续暂停。见 `docs/49-ACQ1-WP3-R3-REACTIVATION.md`。
- R3 最新增量控制事项（2026-09-28）：Backend 报告 Worker WebSocket 的原生 CDP 候选阴性；R3 仍 **BLOCKED**。最小 DNR 能力控制包 PR #70 已 Review/合并，control `a95282098ccac934cd17577fbd5de22b6eb8d0f8`、merge `e55dd6deb7fd956b4fba5824331ebda1f0e8d7bd`；见 `docs/50-R3-WORKER-WS-NATIVE-GATE-PROPOSAL.md` 与 `docs/51-R3-DNR-CAPABILITY-EXPERIMENT.md`。收到总控精确启动基准后，仅可执行隔离离线产物/定向测试，真实 session 仍须总控确认执行输入 hash 后另行许可。不得把该实验或其阳性结果视为正式 R3 PASS；R4 及全部下游准入不变。
- 未准入：WP-3 正式实现及 WP-4..WP-8；生产 Browser、Router、Discovery、Change、Opportunity；PLUGIN-1；Frontend、Integration 与 Release。
- 2026-09-29 离线来源裁定：PR #74 已合并，merge commit `ff70c198acb74b764435485611ec67484bcc7262`；`docs/52-R3-RUNTIME-SOURCE-ADDENDUM.md` 的离线来源裁定已生效。修正 DNR debug request 时间假设，明确 v2 回执观察时间、有限只读 inventory 候选与编排闭包；不签发真实 Browser/Docker/session 许可，R3 仍 **BLOCKED**、runtime **NO-GO**，R4/R5 未准入。
- 2026-09-29 离线候选交付：PR #75 已通过独立离线 Review（P0/P1/P2=`0/0/0`）与 Backend CI 并合并；最终 head `59d3d2ffb9704fa3f548c69622abb3c2f6dd67f2`，merge commit `a0d917f088c5010a307533818beb0af54ffe76e8`。23 项静态输入哈希匹配 Git blob，原始输入清单 SHA256=`3bd0bea662db53716d5cc355ac96a56b8ae50270ab2e9cd58e0f67478e6917e7`。这仅是离线候选交付，不是原生 DNR/R3 PASS；独立 controller authority 尚未签发，实际入口仍禁用，R3 **BLOCKED**、runtime **NO-GO**、R4/R5 未准入状态不变。
- 内部来源预检：本控制 PR 合并后，`docs/53-R3-INTERNAL-SOURCE-PROBE.md` 只准离线接线；实际 session 须由总控另签精确许可。不得启动 Browser/Docker、访问采集目标或四臂验证；R3 仍 **BLOCKED**、runtime **NO-GO**，R4/R5 未准入。

WP-3 的阶段名称、顺序、允许范围和安全原则已由 `docs/22-ACQ1-MASTER-BASELINE.md`、`docs/23-ACQ1-ACQUISITION-CONTRACT.md`、ADR-023/026 与 `docs/29-ACQ1-WORK-PACKAGES.md` 冻结。R1C/R1D/R1E/R2C 已提供 Browser runtime、供应链身份和受控出口实证；应用拦截、强制回收/资源样本及双 worker 隔离仍分别等待 R3-R5，不得以已有证据推定通过。

历史下一步（不再是当前许可）：旧控制包曾要求 R3→R4→R5 串行证据，之后独立 WP-3 Admission。现行下一步仅依本文件顶部与 GOVERNANCE-V2，当前不运行任何 session 或下游工作包。
