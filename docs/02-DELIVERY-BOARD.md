# FlowTracer Alpha v0.1 交付看板

## Web 公测 · 2026-11-27/28

| 交付项 | 版本与证据 |
| --- | --- |
| Web SaaS 功能基线 | `c41645a`，PostgreSQL 专项与回归共 103 项通过。[验收记录](CURRENT-GATE.md) |
| 公网 Web 构建与体验打磨 | `73df045` → `22ca45c`（Vercel 同源前后端、机会页首屏排序、采集明细、星图平移/阻尼缩放、窄屏 0 横向滚动）。[体验公测](https://flowtracer-beta.vercel.app) |
| 预设源修复与 Fetcher 加固 | `e5ea15a`：替换永久失效的 Grants.gov RSS 为官方 NSF 即将截止 RSS（线上实测 4/4 `succeeded` 并即时评分），修复 SAM.gov 重定向路径，加固 `SafeFetcher` IPv4 优先与 TLS 快速报错。 |
| 个人微信推送与 Vercel 定时调度 | `deda16f`：新增 Server酱 / PushPlus 个人微信通道（迁移 `20261127_0012`）、Vercel `scheduled-collect` / `daily-digest` 静态调度（控制台已 Active）及真模型同批重评接口；后端 `pytest` 250/250、前端 `vitest` 43/43。 |
| 后续公网验收 | 配置 `CRON_SECRET` 实测定时任务、接入真实 `openai_compatible` 模型对照评分、真实个人微信/群机器人送达与 SAM.gov 收尾异常排查。 |
| 桌面 G4 | PR #89 已合并，合并提交 `7751f39`。 |

## 桌面 Alpha 阶段历史快照

**M0：架构初步冻结 — 已完成**

**当前阶段：Backend READY_FOR_FRONTEND；FE-G1–G4 已本地验收；INT/Release 尚未准入**

Backend Alpha Core、Architecture Governance Pass 与 Static/Native ACQ-1 已完成。G2 验收代码 `74059db`，G3 验收代码 `7789fac068915d1846cfcc4d266a1da95b715f5b`：总控完整 UI 69/69（0 retry）、原生布局重开、真实 Signals→Memory 收藏/搜索/备注/移除、Opportunity 86.55/只读载荷及两类通知已读均已有隔离证据；P0/P1=0，两个 P2 见 [G3 记录](FE-001-G3-ADMISSION.md)。G4 在 `679b032` 本地验收：71 UI、currentUser NSIS 及安装/启动/正常退出/重开/离线提示通过，路径及观察限制见 [G4 记录](FE-001-G4-ADMISSION.md)。G1–G3 已合并 PR #88，G4 尚待合并；INT 须从其精确 post-merge main 另签。GitHub 产品接入事实以 PR/merge SHA 为准，不将本地验收冒充 main。Browser disabled、R3 incomplete/deferred；PLUGIN-1 deferred；INT-001、REL-001 与教程未准入。

本次来源基准：`main@1c7b15a7a285cd183a94ddca460f023163700a4c`（PR #85 merge）；新控制 PR 合并后 main 是其后代。现行合同 [GOVERNANCE-V2 §12](GOVERNANCE-V2.md#12-governance-v21--live-authority--in-flight-task-control)、§11.6/§11.7 与 [CURRENT-GATE](CURRENT-GATE.md) 优先，历史行不提供执行权。PR #79 DO NOT MERGE；本修订不处理其共享状态。

## 工作项

| ID | 工作项 | 负责人窗口 | 状态 | 依赖 | 验收产物 |
| --- | --- | --- | --- | --- | --- |
| FE-G1..G3 | 星图、真实产品链、Galaxy/本机布局、Memory/Opportunity/REST 通知 | Frontend / 总控 | 已验收（代码 7789fac，P0/P1=0） | Backend READY_FOR_FRONTEND | 69 UI、23 unit、22 Rust；原生/API/数据库证据见 FE-001-G3-ADMISSION |
| FE-G4 | Windows 发行候选 | G4 任务 / 总控 | PRODUCT ACCEPTED / ALLOW_WITH_P2；本地尚待合并 | main@6cc2e06；代码679b032 | 71 UI、NSIS、安装/退出/重开/离线提示；见 G4 记录；非 INT/Release PASS |
| FT-GOV-V2.1 | Live Authority / In-Flight Control Amendment | 总控 | 完成（PR #83 合并，旧工程未恢复） | main@335c6a2；FT-GOV-002 | merge 673f4b8；GOVERNANCE-V2 §12；GOV-2.1 |
| R3-HOST-CONTRACT | 最小 host approval/runtime/监督绑定合同 | 总控 | 完成（PR #84 合并） | GOV-2.1 | merge a215051；GOVERNANCE-V2 §11.6 |
| R3-H1-OFFLINE | Host identity/监督/cleanup 离线 adapter | Backend / GitHub | 完成（仅离线；PR #85 合并） | R3-HOST-CONTRACT | candidate 7f4a108；merge 1c7b15a；24/24 与 Backend CI PASS；非 runtime PASS |
| R3-FAIL-CLOSED | SDK 吞 callback 异常的拒绝边界 | 总控 | 合同候选；源码层 P1 未决，runtime NO_GO | H2-INTERFACE-01 已 STOP | GOVERNANCE-V2 §11.7；下一 SDK/设计 lease，未准入实现 |
| ARC-001 | Alpha 范围与非目标 | 总控 | 完成 | - | `00-PROJECT-CONTROL.md` |
| ARC-002 | 核心技术决策 ADR | 总控 | 完成 | ARC-001 | `01-ARCHITECTURE-DECISIONS.md` |
| ARC-003 | 领域模型与 ERD | 总控 | 完成 | ARC-002 | `03-BACKEND-CONTRACT-BASELINE.md` |
| ARC-004 | Pipeline 状态机 | 总控 | 完成 | ARC-003 | `03-BACKEND-CONTRACT-BASELINE.md` |
| ARC-005 | REST API 契约 | 总控 | 完成 | ARC-003 | `03-BACKEND-CONTRACT-BASELINE.md` |
| ARC-006 | WebSocket 事件契约 | 总控 | 完成 | ARC-004 | `03-BACKEND-CONTRACT-BASELINE.md` |
| ARC-007 | AI 与评分规格 | 总控 | 完成 | ARC-003 | `03-BACKEND-CONTRACT-BASELINE.md` |
| ARC-008 | 安全与部署规格 | 总控 | 完成 | ARC-002 | `01-ARCHITECTURE-DECISIONS.md`、`03-BACKEND-CONTRACT-BASELINE.md` |
| ARC-AG0 | Architecture Governance 合同冻结与严重度校准 | Architecture / 总控 | 完成（已合并） | ARC-008 | PR #42、PR #43、`ARCHITECTURE.toml`、`ARCHITECTURE-GOVERNANCE.md` |
| ARC-AG1 | Executable Gate Foundation | Backend / Architecture | 完成（已验收、已合并） | ARC-AG0 | PR #44、machine baseline、Architecture CI/gate/tests |
| ARC-AG2 | Intelligence 纯领域策略与兼容委托 | Backend / Architecture | 完成（已验收、已合并） | ARC-AG1 | PR #45、`backend/app/domains/intelligence_policy.py` |
| ARC-AG3 | Acquisition Ports 与最小 DI | Backend / Architecture | 完成（已验收、已合并） | ARC-AG2 | PR #47、候选 `ce26640e3c2f994c8036b18a2c2b984dee045c53`、merge commit `190a71754a7a0f3a5de3e664bbfa77e4eea945bc`；Architecture Gate `existing=152 / introduced=0 / resolved=5 / P0=0`，Backend CI success |
| ARC-AG4 | Composition and Import Safety | Backend / Architecture | 完成（已验收、已合并） | ARC-AG3 | PR #49、候选 `78ddf49ed6ddf94204465cd16dd96163cb93d834`、merge commit `f1494c7f843782523f728913e08774331ec8163f`；Architecture Gate `existing=130 / introduced=0 / resolved=27 / P0=0`，CI run `34029206838` SUCCESS |
| ARC-AG5 | Conditional Memory Policy | Backend / Architecture | 完成（no-code characterization audit） | ARC-AG4 | Memory ownership/bookmark/filter、cosine distance、稳定排序、top-k 保持 PostgreSQL/pgvector SQL；六位量化不单独抽取；无 retention contract；无代码/commit/测试变更，`introduced P0/P1/P2=0` |
| ARC-AG6 | Final Compatibility Gate / Architecture Governance Pass 结项 | Backend / Architecture | 完成（no-code PASS） | ARC-AG5 | `main@81a9739c986eaef50fa43ba9a7d32689bceddf03`；Architecture `existing=130 / introduced=0 / resolved=27 / P0=0 / P1=114 / P2=16`；EX-001/003/004/007 关闭；356 passed、88.12%；OpenAPI/Alembic/Schema/ACQ/Compose/Ruff/Mypy 通过且零漂移 |
| PM-001 | Backend 执行任务包 | 总控 | 完成 | ARC-003..008 | `10-BACKEND-WORK-PACKAGE.md` |
| BE-0 | 工程盘点与实施计划 | Backend | 完成（已验收） | PM-001 | `11-BE-0-ACCEPTANCE.md` |
| PM-002 | BE-1 工程基线 | 总控 | 完成 | BE-0 | `04-BE1-ENGINEERING-BASELINE.md` |
| ENV-001 | Docker Desktop / WSL 2 环境 | 用户 / 总控 | 完成 | PM-002 | Docker/Compose/WSL 2/`hello-world` 复核通过 |
| PM-003 | BE-1 阶段准入 | 总控 | 完成 | PM-002、ENV-001 | `12-BE-1-ADMISSION.md` |
| BE-1 | 基础骨架与本地基础设施 | Backend | 完成（已验收、已合并） | PM-003 | PR #4、代码、空迁移、测试、Compose 与阶段报告 |
| PM-004 | BE-2 数据与认证基线及准入 | 总控 | 完成 | BE-1 | `05-BE2-DATA-AUTH-BASELINE.md`、`13-BE-2-ADMISSION.md` |
| BE-2 | 数据模型、迁移、认证与用户 | Backend | 完成（已验收、已合并） | PM-004 | PR #6、代码、迁移、测试、OpenAPI 与阶段报告 |
| PM-005 | BE-3 Radar/Source 基线及准入 | 总控 | 完成 | BE-2 | `06-BE3-RADAR-SOURCE-BASELINE.md`、`14-BE-3-ADMISSION.md`、PR #7 |
| BE-3 | Radar 与 Source 管理 | Backend | 完成（已验收、已合并） | PM-005 | PR #8、CRUD、绑定、URL 规范化、测试、OpenAPI 与阶段报告 |
| PM-006 | BE-4 采集基线及准入 | 总控 | 完成 | BE-3 | `07-BE4-ACQUISITION-BASELINE.md`、`15-BE-4-ADMISSION.md`、PR #10 |
| BE-4 | RSS、URL 采集与任务调度 | Backend | 完成（已验收、已合并） | PM-006 | PR #11、采集 Pipeline、测试、安全复审与阶段报告 |
| PM-007 | BE-5 Intelligence 基线及准入 | 总控 | 完成 | BE-4 | `08-BE5-INTELLIGENCE-BASELINE.md`、`16-BE-5-ADMISSION.md`、PR #12 |
| BE-5 | 清洗、AI 分析、评分与成本 | Backend | 完成（已验收、已合并） | PM-007 | PR #14、Document/Analysis、Provider、评分、Usage、Intelligence API、测试与阶段报告 |
| PM-008 | BE-6 Vector Memory 基线及准入 | 总控 | 完成 | BE-5 | `09-BE6-MEMORY-BASELINE.md`、`17-BE-6-ADMISSION.md`、ADR-018、PR #15 |
| BE-6 | Vector Memory 与知识库接口 | Backend | 完成（已验收、已合并） | PM-008 | PR #19、Chunk/Embedding、HNSW、Bookmark、Memory Search、测试与阶段报告 |
| PM-009 | BE-7 Notification/WebSocket/恢复基线及准入 | 总控 | 完成 | BE-6 | `18-BE7-NOTIFICATION-WS-BASELINE.md`、`19-BE-7-ADMISSION.md`、ADR-019、PR #20 |
| BE-7 | Notification、WebSocket 与恢复 | Backend | 完成（已验收、已合并） | PM-009 | PR #23、Notification、在线事件、CollectionRun retry、补偿调度、测试与阶段报告 |
| PM-010 | BE-8 稳定化与前端交接基线及准入 | 总控 | 完成 | BE-7 | `20-BE8-STABILIZATION-HANDOFF-BASELINE.md`、`21-BE-8-ADMISSION.md`、ADR-020、PR #24 |
| BE-8 | 后端稳定化与前端交接 | Backend | 完成（已验收、已合并） | PM-010 | PR #26、236 tests、OpenAPI 冻结、离线闭环、迁移/运行证据与前端交接包 |
| PM-011 | ACQ-1 Preflight 准入 | 总控 | 完成 | BE-8 | `26-ACQ1-PREFLIGHT-ADMISSION.md`、ADR-021 |
| ACQ-1-PF | ACQ-1 工程盘点与实施计划 | Backend / Architecture | 完成（已验收） | PM-011 | `27-ACQ1-PREFLIGHT-ACCEPTANCE.md`、ACQ-1A..H 计划、契约影响、测试矩阵与风险报告 |
| PM-012 | ACQ-1 Contract Freeze 准入 | 总控 | 完成 | ACQ-1-PF | `28-ACQ1-CONTRACT-FREEZE-ADMISSION.md` |
| ACQ-1-CF | Acquisition / Opportunity / Safety 契约冻结 | Architecture / 总控 | 完成（已验收、已合并） | PM-012 | PR #30、ADR-022..026、`22-ACQ1-MASTER-BASELINE.md`、`23-ACQ1-ACQUISITION-CONTRACT.md`、`24-ACQ1-OPPORTUNITY-RADAR.md`、`25-ACQ1-ACCEPTANCE.md`、`29-ACQ1-WORK-PACKAGES.md`、`30-ACQ1-CONTRACT-FREEZE-ACCEPTANCE.md` |
| PM-013 | ACQ-1 WP-1（ACQ-1A + H0）准入 | 总控 | 完成（已合并） | ACQ-1-CF | PR #31、`31-ACQ1-WP1-ADMISSION.md` |
| PM-014 | ACQ-1 WP-1 精确枚举/Profile/Policy Addendum | 总控 | 完成（已合并） | PM-013 | PR #32、ADR-027、`32-ACQ1-WP1-CONTRACT-ADDENDUM.md` |
| ACQ-1-WP1 | Source Contract、安全内核、预算与运行状态 | Backend | 完成（已验收、已合并） | PM-013、PM-014 | PR #33、`33-ACQ1-WP1-ACCEPTANCE.md`、Migration、Source API、lease recovery、Policy、264 tests/87.76% |
| PM-015 | ACQ-1 WP-2（ACQ-1B + D-static）准入 | 总控 | 完成（已合并） | ACQ-1-WP1 | PR #35、`34-ACQ1-WP2-ADMISSION.md` |
| PM-016 | ACQ-1 WP-2 quality v1 / writer / family-evidence 契约 Addendum | 总控 | 完成（已合并） | PM-015 | PR #37、ADR-028、`35-ACQ1-WP2-CONTRACT-ADDENDUM.md` |
| ACQ-1-WP2 | Static Adapter、Scrapling parser、quality v1 | Backend | 完成（已验收、已合并） | PM-015、PM-016 | PR #39、`36-ACQ1-WP2-ACCEPTANCE.md`、286 passed、87.61%、P0/P1/P2=0/0/0 |
| PM-017 | ACQ-1 WP-2 Stage Gate 验收归档 | 总控 | 完成（PR #40 已合并） | ACQ-1-WP2 | `36-ACQ1-WP2-ACCEPTANCE.md`、merge commit `70a3b0462e9a9303ddb3f5be56c84ed5d2fead40`、PR #40 merge commit `f4b58c1ec0d20d075b98d5a9ca3d146d0b4deb56` |
| PM-018 | ACQ-1 WP-3 架构/契约冻结与正式准入 | 总控 | 正式 Browser 未准入 | 实际 R3/R4/R5 安全依赖 | `GOVERNANCE-V2.md`；37 为历史记录，不作现行许可 |
| PM-019 | ACQ-1 WP-3 Compatibility/Isolation Preflight 准入 | 总控 | 完成（PR #41 已合并） | PM-017、ADR-029/030 | `38-ACQ1-WP3-PREFLIGHT-ADMISSION.md`；只准入证据实验，不准入正式 WP-3 |
| ACQ-1-WP3-PF | Browser 兼容性、不可变构建、egress、queue/worker 与资源隔离 Spike | Backend | 已执行；BLOCKED | PM-019 | `40-ACQ1-WP3-PREFLIGHT-BLOCKED-REPORT.md`；P0×1/P1×5/P2×2，无代码/commit/push/PR，临时资源已清理 |
| PM-020 | ACQ-1 WP-3 Remediation Evidence 顺序闸门准入 | 总控 | 完成（PR #53 已合并） | ACQ-1-WP3-PF、ADR-031 | `41-ACQ1-WP3-REMEDIATION-EVIDENCE-ADMISSION.md`；仅 R1→R5 证据/原型，不准入正式 WP-3 |
| ACQ-1-WP3-R1 | Locked image、SBOM/license 与双 no-cache 构建证据 | Backend / Architecture | 完成（PR #54 已验收合并） | PM-020 | `42-ACQ1-WP3-REMEDIATION-EVIDENCE-PACKAGE.md`；commit `89ed802f4f2ac608a260f68637f1aaf541cd3143`；merge `34364d0082e4ecdbe4331d77a21ef6d25c2fca8a`；P0/P1/P2=0/0/0 |
| ACQ-1-WP3-R2 | Production-shaped controlled egress proxy/namespace 证据 | Backend / Architecture | 完成（PR #56 已验收合并） | ACQ-1-WP3-R1 | `43-ACQ1-WP3-R2-ACTIVATION.md`、`42-ACQ1-WP3-REMEDIATION-EVIDENCE-PACKAGE.md`；commit `7c6e778e05c34bb8341d6898eea729de5dc311b2`；merge `c5799082ba8e0ae5edf8ddfb861e24de784cdf93`；P0/P1/P2=0/0/0 |
| ACQ-1-WP3-R3 | Application policy / no-bypass / credible correlation | Backend / 总控 | BLOCKED；offline harness PR #82 已合并；旧执行权撤销 | R1E/R2C evidence 复用；新 lease 未签 | `GOVERNANCE-V2.md` §5/§11/§12；44/49 保留历史；离线通过不等于 R3 PASS |
| ACQ-1-WP3-R1C | Full Chromium runtime compatibility remediation | Backend / Architecture | 完成（PR #60 已验收合并） | ACQ-1-WP3-R3 BLOCKED | `45-ACQ1-WP3-R3-RUNTIME-REMEDIATION.md`、`42-ACQ1-WP3-REMEDIATION-EVIDENCE-PACKAGE.md`；candidate `787a0df0548e05431fa60426f48f239ba7195465`；merge `df0c3512080f384dbd6c820d7627cbe721e37422`；P0/P1/P2=0/0/0 |
| ACQ-1-WP3-R1D | Runtime Identity v2 与 runtime/audit 边界修复 | Backend / Architecture | 完成（PR #63 已验收合并） | ACQ-1-WP3-R2C BLOCKED | ADR-032、`47-ACQ1-WP3-R1D-RUNTIME-IDENTITY.md`；candidate `a804a371ec99615278c2cd60f442dc58299ff7c5`；merge `db9c4fad0ca826b472d18d85c69db53848cfcd94`；P0/P1/P2=0/0/0 |
| ACQ-1-WP3-R1E | Deterministic account metadata 与跨日 Runtime Identity v2 修复 | Backend / Architecture | 完成（PR #66 已验收合并） | ACQ-1-WP3-R2C-A2 BLOCKED | ADR-033、`48-ACQ1-WP3-R1E-DETERMINISTIC-ACCOUNT.md`；head `3636dd261ece31c046406aa7b2279f6f7bd7dad8`；merge `cac5b4e1908801ff4ed1a96c2388a0a71653d6ee`；P0/P1/P2=0/0/0 |
| ACQ-1-WP3-R2C | R1C/R1D/R1E 完整 Chromium 上的 controlled egress 完整回归 | Backend / Architecture | 完成（PR #68 已验收合并） | ACQ-1-WP3-R1E Accepted | A4 head `e4f636bd88ba8c298ca7b1ec1e074b5bcd1351e1`；merge `c584fd06ff136025dc6a0aba9815291b16682aa2`；P0/P1/P2=0/0/0；`42-ACQ1-WP3-REMEDIATION-EVIDENCE-PACKAGE.md` |
| ACQ-1-WP3-R4..R5 | 回收/资源与双 worker 隔离证据 | Backend | 未准入 | 各自主 invariant 与实际安全输入 | `GOVERNANCE-V2.md` §6；41 为历史，不重复扩张 R3 |
| ACQ-1-WP3 | Dynamic/Advanced Browser、隔离 worker/queue 与受控 egress | Backend | 正式实现未准入 | PM-018 后续正式 Admission PR 合并 | `29-ACQ1-WORK-PACKAGES.md`；不得由 Preflight 直接续做 |
| ACQ-1-WP4..8 | ACQ-1 后续工作包（总览；明细见下列各行） | Backend | Phase 0-5 完成；独立验收通过；**READY_FOR_FRONTEND** | 已满足 `docs/71` §6 条件 1-8 | `29-ACQ1-WORK-PACKAGES.md`、`docs/71`–`docs/78` |
| ACQ-1-CLOSURE | P1/P2 修复 → WP-4..WP-8 整链收口 | Backend / 审核方 | 交付侧完成且独立复核通过；P0/P1=0 | 精确代码提交 `01155294f151cb1c453ddbaf8af6ed34ef3228c1` | `docs/71`–`docs/78`；504 tests / 89.49%；迁移、OpenAPI、运行态通过；Frontend 仍须独立准入 |
| ACQ-1-WP4-CONTRACT | WP-4 Router 降级/Circuit/Throttle 规则冻结与实现 | Backend / Architecture | I1 实现+阶段验收完成；**生产路径已于收口 Phase 1 完成** | WP-1 + WP-2 已验收；ADR-038 | ADR-034/038、`docs/57/58/60/73`；router-v1 |
| ACQ-1-WP5 | Controlled Discovery（四 scope/Frontier/评分/硬预算/取消恢复） | Backend / Architecture | I1 完成（规划与 Frontier 状态）；**I2 完成（crawl 执行，2026-10-06 收口 Phase 2 准入）；整体收口以 `docs/74` 证据为准** | WP-4 已验收；ADR-035 冻结；I2 经 ADR-039 准入 | ADR-035/ADR-039、`docs/61-ACQ1-WP5-DISCOVERY-CONTRACT.md`（§17 I2 注记）、`docs/62` 报告、`docs/74`（I2 报告）；discovery-v1 / discovery-crawl-v1 |
| ACQ-1-WP6 | Version Evidence / Change Intelligence（Artifact/Snapshot/ChangeEvent/三指纹/materiality/removed/backfill） | Backend / Architecture | I1 完成（shadow-write）；**I2 完成（writer 切换 + 读取 API，2026-10-06 收口 Phase 3 准入；semantic-change-v1 未启用，记录边界）**；收口证据见 `docs/75` | WP-5 已验收；ADR-036 冻结；I2 经 ADR-040 准入 | ADR-036/ADR-040、`docs/63`（§17 I2 注记）、`docs/64`、`docs/75`；迁移 `20261005_0005`、`20261006_0008` |
| ACQ-1-WP7 | Opportunity Radar（radar enum/三表/Hard Filter/score v1/Provider/Action Payload/Notification XOR/REST） | Backend / Architecture | I1 完成（本地 job 全管线）；**I2 生命周期与重评完成（2026-10-06 收口 Phase 4 准入；平台授权工作流/FX/外部执行仍不扩张）**；收口证据见 `docs/76` | WP-6 已验收；ADR-037 冻结；I2 经 ADR-041 准入 | ADR-037/ADR-041、`docs/65`（§12 I2 注记）、`docs/66`、`docs/76`；opportunity-score-v1；迁移 `20261005_0006`、`20261006_0009` |
| ACQ-1-WP8 | ACQ-1 Final（价值闭环 E2E、可重复启动、性能基线、秘密扫描、能力清单与交接文档） | Backend / Architecture | 完成；独立验收通过；**READY_FOR_FRONTEND** | Browser 分支保持 disabled；Frontend 未自动准入 | `docs/67`–`docs/78`；交付侧 500/92.29% 为历史证据；独立 504 passed/89.49% 见 `docs/78` |
| ACQ-1-WP3-B | R3 真实执行证据（B 阶段） | Backend | 未准入；离线增量就绪 | 需真实执行 lease + 锁定环境 | R3 离线增量与 `docs/54/55/56/59` 位于分支 `feat/acq1-r3-fail-closed-offline`（未合并）；R3 仍 BLOCKED |
| PLUGIN-1 | 后续插件工作包 | 待定 | **POST-v0.1 / deferred** | 不在 Alpha v0.1 关键路径；不阻塞 FE-001 | 尚无正式准入或架构基线；不得视为已实现 |
| FE-001 | 前端产品阶段 | Frontend | G1–G4 已本地验收；G4 尚待合并 | Backend `fc180a1`；分阶段准入 | G3 7789fac / G4 679b032；安装候选验收不自动进入 INT-001 |
| FE-001-G1 | 桌面 UI 骨架与用户确认视觉 | Frontend | 本地候选已独立验收；未 push/未 merge | Backend `fc180a1` | local `24e2ebd`；source/scope、typecheck、13 unit、web build、13 UI E2E；后续 G2 原生证据不回填为 G1 独立复跑 |
| FE-001-G2 | 真实 API 接入 | Frontend | PRODUCT ACCEPTED（代码 74059db；记录 f8ec2ed） | G1 + 冻结Handoff/OpenAPI | Radar CRUD、Source/collect/poll、Signals；45 UI、20 Rust、15 unit、锁定原生构建及审计；FLOW31/NATIVE51 的原生链与历史失败分列保留，见 [G2 记录](FE-001-G2-ADMISSION.md)。G3 的后续验收见其独立行，不回填为 G2 当时证据 |
| FE-G2-CAMERA56 | 首个 Radar 可见性回归补强 | Frontend | REVIEW57 P0/P1/P2=0/0/0 | CAMERA53 / REVIEW54 | 空画布右移超过一屏、旧camera坐标<-500px，创建后不按F完整可见；目标PASS且进入755 full45，新包已包含；不替代G2产品门 |
| FE-G2-CLOSURE69 | 当前代码候选安全/证据收口 | Frontend | READY_FOR_G2_PRODUCT_REVIEW | `74059db8d9c5f2e62e027f89c6b5b8f4d9cf49bb` | 独立69确认P1关闭，认可未变45UI/20Rust/native继承；DOC70四文档身份/必要引用/无新代码/diffcheck PASS；既有附加pointer断言P2保留，不自动批准G2/G3/INT/Release |
| FE-G2-GATE73 | 真数据闭环验收 | Controller / Frontend | PRODUCT ACCEPTED；P0/P1/P2=0/0/1 | 代码74059db / 记录f8ec2ed | AUTH/Radar/Source/Signals/视觉键盘范围通过，过程隔离评审的独立性限制已披露；完整FE仍未通过 |
| FE-001-G3 | Galaxy/持久布局与真实导航 | Frontend | PRODUCT ACCEPTED / ALLOW_WITH_P2（代码 7789fac） | G2 Accepted，feat/fe-001-g3 | [G3 验收记录](FE-001-G3-ADMISSION.md)；69 UI、23 unit、22 Rust、原生非空产品链与重开恢复；G4 条件准入，INT/Release/教程尚未准入 |
| INT-001 | 集成与缺陷修复 | Integration | 未准入 | ACQ-1、FE-001 | E2E 报告与缺陷闭环 |
| REL-001 | GitHub Alpha 发布 | Release | 未准入 | INT-001 | 仓库、CI、Tag、Release |

## 汇报格式

每次总控汇报固定包含：

1. 已完成。
2. 当前进行。
3. 风险或阻塞。
4. 下一步及阶段准入情况。

## 变更控制

- 新需求先进入范围评估，不直接插入开发任务。
- 影响数据库、API 或 Pipeline 的变更必须记录 ADR 或修订现有 ADR。
- 已通过阶段闸门后发生破坏性契约变更，必须同时给出迁移和回归测试计划。
- P0：核心闭环不可用或数据/凭据安全问题；P1：核心功能严重受损；P2：有替代路径；P3：体验优化。
- 现行处置：P0/P1 阻断受影响真实依赖路径；P2 记录继续，只有证据证明安全 invariant 失效才重分类；不把 Browser 局部 BLOCK 扩大为静态 DAG 全局 veto。

