# OpenQMS 开发进度

**更新日期**: 2026-07-23
**当前分支**: `feature/us-e2e-01-spec-a`
**最近提交**: US-E2E-01 epic hybrid walk 10/10 PASS（`docs/e2e/reports/US-E2E-01-2026-07-23-2/`）；小模型兜底：tags normalize / doc-gate remap / lateral fill

> **2026-07-08 更新**：US-E2E-01 已从单文件 v7 升级为 **epic 合集 v8.1 定稿**（`docs/user-stories/US-E2E-01-capa-8d-closed-loop/`，README + 10 子故事，经 3 轮评审修订）。配套 gap analysis 已完成（`docs/superpowers/specs/2026-07-08-us-e2e-01-gap-analysis.md`）。原 v6 缺口清单（11 项已完成）对应 v7 范围，v8.1 扩展为 10 子故事后的待办见文末「US-E2E-01 v8.1 待办任务」。

详细路线图见 `docs/ROADMAP.md`，本文件为当前阶段的快速看板。

### 2026-12-02 — 门禁复测后的业务修复

- FMEA 的详情与历史版本统一校验工厂和产品线。首次送审、退回重提在锁内校验当前分析图及风险证据。按参考表修正 22 组 AP 偏差。DFMEA 与 PFMEA 均可从第七步下载结果。两者的后端门禁分别为 60 项、104 项通过，Chromium 门禁分别为 4 项、7 项通过。PFMEA 到控制计划的定向回归覆盖已批准快照、工艺特性拆分、检测方法和部分同步。
- 账号撤厂会清除对应产线授权，版本检查拦住过期编辑表单。委派管理员的开户、账号列表、授权和删除均受管理范围约束，并发停用、降级和删除保留最后一名启用管理员。审核计划与发现项、质量目标和 IQC、SCAR 的直接访问补齐厂线检查。 [权限范围](docs/permissions.md)
- 控制计划后端 85 项、前端 4 项及 Chromium 7 项全部通过。工程师可基于批准快照发起修订，负责人可填写理由退回，重提批准后发布新版。期间现场文件、CAPA 和 SPC 继续读取上次发布内容。版本保留量具、SPC 和采用的 GR&R 证据。 [控制计划门禁](docs/user-stories/US-E2E-02-fmea-lifecycle/control-plan-human-gates.md)
- MSA 后端门禁与旧服务回归 110 项、Chromium 4 项全部通过。修正五类研究的计算或证据判断，偏倚研究实测送审、负责人复核和 Markdown 独立报告。 [MSA 门禁](docs/user-stories/US-E2E-02-fmea-lifecycle/msa-human-gates.md)
- SPC 后端 133 项业务门禁、12 项报告校验器及 Chromium 8 项全部通过。控制图可绑定批准版控制计划和适用量测证据。更正保留原读数和告警，复发告警可回查前次处置。能力计算支持单侧规格，按项目准则给结论。正式监控报告含冻结基线、规则版本和原始读数，下载后通过独立复算。 [SPC 门禁](docs/user-stories/US-E2E-02-fmea-lifecycle/spc-human-gates.md)
- IQC 判定拦截缺项、样本不足及错批证据。RMA 结案需记录实收、处置凭证与数量核对，Chromium 正反用例均通过。PPAP 对客资料包和 IQC 正式 Excel 已在 Chromium 下载并分别通过独立文件校验。
- IQC 后端门禁 159 项、Chromium 7 项通过。来料收货、检验方案冻结、抽样查表、复检库存转移、处置和 8D/SCAR 联动已复测。IQC、SCAR、质量目标和历史 IQC 专项共 477 项通过。 [IQC 门禁](docs/user-stories/US-E2E-03-supplier-quality/iqc-human-gates.md)
- SCAR 后端门禁 160 项、Chromium 分两轮共 12 项通过。正式发单、更正、收件和阶段证据保留原版及回执。可独立核对原始回复、仓库处置、首件实测、效果验证和关闭签核。外部实际投递使用人工交付登记。 [SCAR 门禁](docs/user-stories/US-E2E-03-supplier-quality/scar-human-gates.md)
- APQP 后端门禁和旧服务回归 138 项、Chromium 6 项全部通过。阶段送审冻结证据版本，评审读取真实试产、量测和批准记录；项目详情可登记条件、退回或下载阶段结果。已通过独立校验的实际下载场景为初始项目，五阶段离线样例单独校验。 [APQP 门禁](docs/user-stories/US-E2E-02-fmea-lifecycle/apqp-human-gates.md)
- 客户审核后端门禁 125 项、既有服务回归 31 项及 Chromium 13 项全部通过。签发后保留报告版本、独立复核与对客送达凭证，问题关闭须逐项核对，正式 Excel 可独立读取。 [客户审核门禁](docs/user-stories/US-E2E-04-customer-quality/customer-audit-human-gates.md)
- 内部审核后端 117 项、Chromium 10 项全部通过。覆盖主审核员资格、夜班补审、发现项整改、正式签发和关闭拦截。管理评审可保留有截止时间和范围的内审证据快照。 [内部审核门禁](docs/user-stories/US-E2E-05-quality-governance/internal-audit-human-gates.md)
- PPAP 后端门禁与旧服务回归 144 项、Chromium 6 项通过。保留制造范围、送审材料及退回前的附件。内审、对客提交和客户决定分别登记，关联 APQP 正式放行校验。Chromium 对实际下载 ZIP 独立核对提交范围和附件。 [PPAP 门禁](docs/user-stories/US-E2E-02-fmea-lifecycle/ppap-human-gates.md)
- 质量目标后端 120 项、Chromium 11 项通过。审批冻结目标版本，周期实绩可追溯到正式首判和实际发运。确认未达标生成责任人的跟进任务，经批准更正时保留旧周期结果。正式 Excel 下载已独立复算。 [质量目标门禁](docs/user-stories/US-E2E-05-quality-governance/quality-goal-human-gates.md)
- 供应商后端 150 项、Chromium 6 项通过。供应商资料、供货准入、证书、绩效口径、质量评分和两类 Excel 已实测。 [供应商门禁](docs/user-stories/US-E2E-03-supplier-quality/supplier-human-gates.md)
- 供应商风险后端 132 项、Chromium 5 项通过。已验证原始风险证据、正式复核、处置记录、风险地图下钻与正式 Excel。 [供应商风险门禁](docs/user-stories/US-E2E-03-supplier-quality/supplier-risk-human-gates.md)
- 客诉退货后端 186 项、Chromium 10 项通过。已验证正式客诉结案、RMA 部分实收与并发、逐件处置、闭环整改和两类正式 Excel 的文件读取。 [客诉退货门禁](docs/user-stories/US-E2E-04-customer-quality/complaint-rma-human-gates.md)
- 管理评审后端 114 项、Chromium 12 项全部通过。质量工作台后端 65 项、Chromium 15 项全部通过。账号后端 108 项、Chromium 20 项全部通过。 [管理评审门禁](docs/user-stories/US-E2E-05-quality-governance/management-review-human-gates.md)
- CAPA 后端门禁 103 项、Chromium 12 项全部通过。新增浏览器验证覆盖两项根因分别登记纠正措施、三批实测和原始凭据。实际下载的 PPT 和 Excel 已通过独立校验。 [CAPA 门禁](docs/user-stories/US-E2E-01-capa-8d-closed-loop/capa-8d-human-gates.md)
- Agent 运行时工作树的后端 59 项和 Chromium 8 项全部通过。真实 IQC 拒收凭据可由员工确认保存为 SCAR 草稿。业务页面保留经理审批、人工交付凭证和正式版本，重试复用同一记录。工作树和主仓的共用迁移待合流协调。 [质量 Agent 门禁](docs/user-stories/US-E2E-08-quality-agent/quality-agent-human-gates.md)
- 最终 `make check` 后端 4,305 项通过、0 项失败、5 项按环境跳过。前端类型检查和生产构建全通过，三个前端模块门禁共 19 项通过。MES 测试使用独立队列验证真实事务回滚、同步游标和同一事件 ID 重投，原有预期失败和意外通过标记已清除。

### 2026-12-01 — 20 个模块使用统一业务门禁

`make check-module-gates` 和默认 `make e2e` 使用已确认的模块用例。账号、FMEA、CAPA 三份旧通用浏览器用例已经退役。迁入后的账号 5 项和 PFMEA 建草稿 1 项通过真实 Chromium。Agent 的旧只读试点并入同一份浏览器门禁，常规回归 4 项通过，完整门禁 8 项中 4 项通过、4 项未满足产品目标。独有技术回归仍按既有入口运行。 [模块门禁与专项入口](docs/e2e.md)

统一入口收集 43 个模块与测试层组合，均成功。实跑抽查中，工作台后端 65 项中 20 项通过、45 项未通过，PFMEA Chromium 7 项中 2 项通过、5 项未通过。两次均按失败返回，新浏览器入口已清理本次容器和数据卷。

### 2026-12-01 — 质量 Agent 门禁测试已执行

[质量 Agent 门禁](docs/user-stories/US-E2E-08-quality-agent/quality-agent-human-gates.md)覆盖 24 个已确认场景。运行时工作树基于 `99f75c6c` 实跑 58 项新增门禁，33 项通过、25 项失败、0 项跳过。另有 65 项既有策略与 Harness 测试和 1 项既有 Chromium 回归通过。待验收缺口包括模块取数接线、角色入口、三种草稿模式、跨模块草稿、连接状态和业务撤销预览。

### 2026-12-01 — 账号、角色与厂线授权门禁测试已执行

[账号授权门禁](docs/user-stories/US-E2E-07-system-settings/account-access-human-gates.md)覆盖 20 个已确认场景。隔离 PostgreSQL 和 Chromium 实跑 120 项新增门禁，56 项通过、64 项失败、0 项跳过。另有 105 项既有后端测试和 10 项既有前端测试通过。待验收缺口包括分配页面、同厂产线隔离、撤厂后残留授权、审计前后值和旧表单并发。

### 2026-12-01 — 质量工作台门禁测试已执行

[质量工作台门禁](docs/user-stories/US-E2E-06-quality-workbench/quality-workbench-human-gates.md)覆盖 20 个已确认场景。隔离 PostgreSQL 和 Chromium 实跑 80 项产品门禁，26 项通过、54 项失败、0 项跳过。另有后端 61 项及前端 32 项既有基线通过。待验收缺口包括首页分区、指标及下钻、个人待办、集团统计范围、撤权及并发审计。

### 2026-12-01 — 管理评审门禁测试已执行

[管理评审门禁](docs/user-stories/US-E2E-05-quality-governance/management-review-human-gates.md)覆盖 20 个验收场景。隔离 PostgreSQL 与 Chromium 实跑 108 项产品门禁，22 项通过、86 项失败、0 项跳过。另有 75 项基线测试与 18 项离线 Excel 校验通过。待验收缺口包括建档取数、签发与关闭、行动派发与验证、并发、产品线授权和正式导出。

### 2026-12-01 — 质量目标门禁测试已执行

[质量目标门禁](docs/user-stories/US-E2E-05-quality-governance/quality-goal-human-gates.md)覆盖 20 个验收场景。隔离 PostgreSQL 与 Chromium 实跑 112 项产品门禁，30 项通过、82 项失败、0 项跳过。另有 75 项基线测试和 18 项离线 Excel 校验通过。待验收缺口包括目标创建、审批版本与并发、实绩单位与周期、厂线权限、未达标任务、管理评审快照及正式导出。

### 2026-12-01 — 内部审核门禁测试已执行

[内部审核门禁](docs/user-stories/US-E2E-05-quality-governance/internal-audit-human-gates.md)覆盖 20 个验收场景。隔离 PostgreSQL 和 Chromium 实跑 111 项产品门禁，20 项通过、91 项失败、0 项跳过。另有 48 项既有审核与管理评审测试和 16 项离线 Excel 校验通过。待验收缺口包括三年覆盖、审核资格与独立性、正式签发和结案、同厂产品线权限、管理评审取数及正式导出。

### 2026-12-01 — CAPA／8D 门禁测试已执行

[CAPA／8D 门禁](docs/user-stories/US-E2E-01-capa-8d-closed-loop/capa-8d-human-gates.md)覆盖 22 个验收场景。独立 PostgreSQL 与 Chromium 实跑 96 项产品门禁，45 通过、51 失败、0 跳过。既有 CAPA 后端基线 578 项和离线 Excel 校验 17 项均通过。缺口包括同源建单、D3 遏制核对、D4 至 D6 证据、D8 文档换版、人工相似风险评估、产品线权限和 Excel 导出。

### 2026-12-01 — 客户审核门禁测试已执行

[客户审核门禁](docs/user-stories/US-E2E-04-customer-quality/customer-audit-human-gates.md)覆盖 18 个验收场景。独立 PostgreSQL 和 Chromium 实跑 125 项产品门禁，30 通过、95 失败、0 跳过。另有 13 项独立 Excel 校验器和 31 项既有审核基线通过。缺口包括建档、发现项登记、F01 补件与版本确认、结案权限与并发、统计下钻和证据导出。

### 2026-12-01 — 客户投诉与退货（RMA）门禁测试已执行

[客户投诉与退货门禁](docs/user-stories/US-E2E-04-customer-quality/complaint-rma-human-gates.md)覆盖 20 个验收场景。独立 PostgreSQL 和 Chromium 实跑 149 项产品门禁，35 通过、114 失败、0 跳过。另有 30 项独立 Excel 校验器测试通过。缺口包括建单、回复和结案证据、退货实收和归责、PPM 统计、关联范围、产品线授权与并发、结案文件导出。

### 2026-12-01 — SCAR 供应商纠正措施门禁测试已执行

[SCAR 供应商纠正措施门禁](docs/user-stories/US-E2E-03-supplier-quality/scar-human-gates.md)覆盖 18 个业务验收场景。独立 PostgreSQL 和 Chromium 实跑 126 项产品门禁，32 通过、94 失败、0 跳过。另有 22 项独立 Excel 校验器测试通过。缺口包括草稿与发单、重复建单、回复历史、效果验证、并发关闭、关联风险复核、产品线权限及整改报告导出。

### 2026-12-01 — IQC 来料检验门禁测试已执行

[IQC 来料检验门禁](docs/user-stories/US-E2E-03-supplier-quality/iqc-human-gates.md)覆盖 18 个业务验收场景。独立 PostgreSQL 和 Chromium 实跑 123 项产品门禁，31 通过、92 失败、0 跳过。另有 23 项检验报告校验器测试通过。缺口包括收货建单、抽样查表、判定授权与并发、批次隔离与放行、让步核量、复检统计、检验报告和历史时间线。

### 2026-12-01 — 供应商风险门禁测试已执行

[供应商风险门禁](docs/user-stories/US-E2E-03-supplier-quality/supplier-risk-human-gates.md)覆盖 16 个业务验收场景。实跑 120 项产品门禁，45 通过、75 失败、0 跳过。另有 17 项独立 Excel 校验器测试通过。缺口包括供货范围及规则版本、ERP 缺数、预警去重与人工关闭、部分直接请求和风险地图越权、地图渲染及导出证据。

### 2026-12-01 — 供应商档案与绩效门禁测试已执行

[供应商档案与绩效门禁](docs/user-stories/US-E2E-03-supplier-quality/supplier-human-gates.md)覆盖 16 个验收场景。实跑 139 项产品门禁，47 通过、92 失败、0 跳过。另有 14 项 Excel 文件校验器测试通过。缺口包括准入范围与证据、PPM 和交付口径、评价复核与复评任务、授权与并发审批，以及导出文件追溯。

### 2026-12-01 — APQP 门禁测试已执行

[APQP 质量先期策划门禁](docs/user-stories/US-E2E-02-fmea-lifecycle/apqp-human-gates.md)覆盖 18 个验收场景。实跑 116 项产品门禁，18 通过、98 失败、0 跳过。另有 14 项结果文件校验器测试通过。缺口包括 Gate 0 与证据完整性、试产和 PPAP 放行、Safe Launch 退出与移交、评审并发与授权、版本复评和结果下载。

### 2026-12-01 — PPAP 门禁测试已执行

[PPAP 生产件批准门禁](docs/user-stories/US-E2E-02-fmea-lifecycle/ppap-human-gates.md)覆盖 16 个验收场景。实跑 112 项产品门禁，36 通过、76 失败、0 跳过。另有 12 项资料包校验器测试通过。缺口包括留存与证据校验、客户决定和临时放行、旧版归档、APQP 第四阶段条件、产品线与并发审批。

### 2026-12-01 — SPC 门禁测试已执行

[SPC 统计过程控制门禁](docs/user-stories/US-E2E-02-fmea-lifecycle/spc-human-gates.md)覆盖 16 个业务场景，实跑 132 项产品门禁，68 通过、64 失败、0 跳过。另有 12 项报告校验器测试通过。后续缺口包括控制限审批与 MSA 证据、采样去重、判异和能力算法、同厂产品线授权、告警闭环与报告下载。

### 2026-12-01 — MSA 门禁业务口径已确认

[MSA 测量系统分析门禁](docs/user-stories/US-E2E-02-fmea-lifecycle/msa-human-gates.md)覆盖 15 个业务场景，包括校准与异常影响、五类研究、报告和控制计划证据。已确认 GR&R 按用途判定、由授权质量负责人确认正式证据，以及量具失准后的历史批次评估与恢复条件。 已实跑 93 项产品门禁，39 通过、54 失败、0 跳过。另有 9 项报告校验器测试通过。缺口包括校准落库、研究数据与算法、权限、正式确认、控制计划证据及文件入口。

### 2026-12-01 — 控制计划门禁业务口径已确认

[控制计划人工门禁](docs/user-stories/US-E2E-02-fmea-lifecycle/control-plan-human-gates.md)包含 14 个业务场景，覆盖控制明细、异常反应、批准生效、文件与 PFMEA 变更。手工建草稿及送审的来源要求、差异应用后经审批换版，以及阶段和客户要求的适用条件均已确认。 新增并实跑 79 项产品门禁，24 通过、55 失败、0 跳过。另有 7 项文件校验器测试通过。缺口包括直接批准、产品线授权、PFMEA 导入与同步、修订和导出入口、量测关联与历史追溯。

### 2026-12-01 — PFMEA 门禁业务口径已确认

[PFMEA 人工流程门禁](docs/user-stories/US-E2E-02-fmea-lifecycle/pfmea-human-gates.md)包含 20 个业务验收场景。已确认影响适用性与送审条件，以及批准版本与控制计划的衔接。有范围编辑权限的工程师可自行开启修订草稿，主管负责批准。PF-17 已补充工装变更场景及授权反例。 新增并实跑 105 项产品门禁，44 通过、61 失败、0 跳过。另有 14 项文件校验器测试通过。主要缺口包括送审完整性、授权范围、修订入口、结果文件和控制计划选择待评审版本。

### 2026-12-01 — DFMEA 人工流程目标测试

新增[独立于实现的业务验收场景](docs/user-stories/US-E2E-02-fmea-lifecycle/dfmea-human-gates.feature)，覆盖七步编制、风险处置、授权、退回重提、批准和版本追溯。AP 期望已对照手册覆盖全部 1,000 组合法评分。后端、前端和浏览器的用例与实测结果见[门禁测试记录](docs/user-stories/US-E2E-02-fmea-lifecycle/dfmea-human-gates.md)。本次共执行 68 项，27 通过、41 失败、0 跳过。当前开放项包括送审完整性、风险处置、同厂产品线授权、工程师发起修订、AP 查表偏差和第七步文件生成。

DF-10 已补充实际结果文件的逐字段验收，覆盖产品结构、失效模式、影响、原因、控制、S/O/D 和初评／复评得分。[泵体 DFMEA 结果文件样例](docs/user-stories/US-E2E-02-fmea-lifecycle/dfmea-pump-result.md)可用于对照生成物。

### 2026-11-29 — DFMEA 人工流程门禁核对

首个模块的[验收表](docs/development/dfmea-acceptance.md)已整理七步编制、送审、权限和历史版本的放行与拦截样例。三处 AP 实现相对本地手册均有 22/1,000 组偏差。待对齐逐条 H/M 风险处置与送审时的内容校验。生产逻辑与 CI 沿用原配置，验证范围和数据库用例跳过情况见表末。

### 2026-09-29 — Agent 模块权限内核（独立切片）

- 对照 [权限设计](docs/superpowers/specs/2026-09-26-qms-agent-module-permissions-design.md) 核对并修订 [实施计划](docs/superpowers/plans/2026-09-26-agent-module-permission-kernel.md)：CAPA 持有声明；派生数据按来源能力及投影校验，脱敏权限不能复用为原文权限。
- 已实现纯策略目录（调用前核对服务端规范声明）、身份×插件×任务交集（全域范围须验证 GROUP ADMIN / 行级豁免）、审批下限/模块专用员工资格、来源投影限制与显式交付守卫；CAPA 试点能力仍为 `DENY`，**未接入生产入口**。业务锚点和边界见 [能力盘点](docs/development/agent-module-capability-inventory.md)。
- 验证：新内核与旧 Agent/工厂作用域聚焦回归通过；完整 `make check-backend` 未通过（1909 passed、34 failed、2 errors，另有 skipped/xfail/xpass），独立复现 `qms_test` 缺少 FMEA 版本 trigger；旧 PPT review seed、嵌入表列等另有失败，未在本切片修改。
- 下一步：先确认设计 §6 的租户绑定、插件身份/可信部署、任务授权持久化、CAPA 脱敏投影及外发矩阵，再另行规划只读 8D 试点；不要把内核测试通过当成实际授权上线。

### 2026-09-29 — 独立测试库基线恢复

- 旧 `qms_test` 的 Alembic 版本虽为 `20260727_warranty_factory_id`，但缺少 FMEA/控制计划版本 trigger 和 `document_embeddings.embedding` 列；在该库运行 `make check-backend` 得到 34 failed、2 errors。新建 `qms_test_baseline` 并从空库迁移到 head 后，上次失败的 36 项全部通过，完整后端套件为 1974 passed、5 skipped、3 xfailed、2 xpassed。
- 已把旧库改名保留为 `qms_test_drifted_20260929`，重新创建默认 `qms_test` 并从迁移构建。默认 `make check` 通过：后端同上，前端 TypeScript 检查与构建通过。此项为本地测试库修复，没有改动业务数据库或生产代码。
- 下一步：确定只读 8D 试点的首个开发切片，再补齐对应实施规格；身份/租户绑定、任务授权持久化及 CAPA 脱敏投影是当前建议的起点。

### 2026-09-29 — 只读 8D 首切片设计与计划

- 设计阶段选定单报告任务授权持久化与 CAPA D4 元数据投影作为首切片；[设计规格](docs/superpowers/specs/2026-09-29-agent-readonly-8d-foundation-design.md)按审查意见增加多租户逐事务隔离前置条件及完整投影摘要。单租户内部基础现已实施，见下节。
- [实施计划](docs/superpowers/plans/2026-09-29-agent-readonly-8d-foundation.md)按测试先行顺序执行了单租户任务表、服务和投影；多租户路径在逐事务绑定和无 `public` 回退的测试验收前关闭；能力仍为 `DENY`，不提供插件或 HTTP 读取入口。
- 后续依赖：多租户隔离改造及验收独立安排；外部交付尚未开放。

### 2026-09-29 — 只读 8D 内部基础

- `agent_read_tasks` 表及迁移、单报告任务生命周期服务已实现。服务仅在 `TENANT_MODE=single` 运行；创建时按服务端 CAPA 记录确定工厂与产品线，检查时重验操作者权限、范围、有效期及撤销状态，并记录安全审计。
- CAPA D4 元数据投影使用明确字段白名单，在同一只读 `REPEATABLE READ` 快照中读取报告和验证子记录，对完整投影计算 SHA-256 摘要。新增验证记录、修改结论会改变摘要；投影不包含 D4 自由文本。
- 集成测试覆盖真实持久化任务生成 `Grant` 后，规范能力 `capa.d4.summary.masked.v1` 的 `DENY` 仍使 `authorize()` 拒绝交付；非单租户模式在任务服务查询和投影开启会话前拒绝。未新增 HTTP、插件或模型读取入口。
- 验证：任务及投影聚焦测试 30 passed；新建隔离库从空库迁移后，新任务表的升级/约束/降级 3 项测试通过。首次新库 `make check` 通过：后端 1969 passed、43 skipped、3 xfailed、2 xpassed，前端 TypeScript 检查和构建通过。原默认 `qms_test` 虽标记为新 head，仍缺少控制计划版本 trigger 和基础角色，导致全量测试失败；已保留为 `qms_test_drifted_task4_20260929`，并将经全量验证的新库改名为默认 `qms_test`。默认 `make check` 复跑通过：后端 2007 passed、5 skipped、3 xfailed、2 xpassed，前端 TypeScript 检查和构建通过。
- 后续连续复跑定位到 `tests/test_spc_fmea_match.py` 的夹具会对共享 `qms_test` 执行 `drop_all/create_all`，抹掉迁移 trigger 和角色种子，造成下一轮全量失败。该夹具现使用独立临时库；回归测试先复现 trigger 丢失、修复后 11 passed。恢复默认测试库后，连续两次 `make check` 均通过：后端各 2008 passed、5 skipped、3 xfailed、2 xpassed，前端 TypeScript 检查和构建通过；首轮后确认 trigger 与基础角色仍存在。漂移库保留为 `qms_test_drifted_fixture_20260929`。
- 下一步：先独立完成逐事务租户绑定、无 `public` 回退及提交/回滚/连接复用/租户缺表等隔离验收；插件身份与外发控制再单独设计、评审。当前单租户内部基础不代表能力批准或多租户可用。

---

## 系统级 E2E 测试套件（M0+M1，已落地）

浏览器全栈 E2E（Playwright + 专用 docker-compose e2e profile），手动 `make e2e`，**不接入 CI**。

- **M0 基建**：`docker-compose.e2e.yml`（独立库 qms_e2e + 卷 pgdata_e2e + 端口 5433/8001/5174，redis 不暴露，AI 服务 `profiles:["ai-infra"]`，`!override` 端口）；`E2E_MODE` config + 生产门控条件路由；确定性幂等 `seed_e2e`（2 工厂/产品线含 DC-DC-100 默认/5 账号 + UserProductLine/已知 PFMEA-E2E-001 + 8D-E2E-001）；`/api/e2e/seed-state` 只读（账号密码单一来源）+ `/api/e2e/cleanup` 白名单 FK 逆序单事务删（禁用 version 触发器）；`make e2e*` 目标（先 db/redis→migrate→backend/frontend）；`tsconfig.e2e.json` + `@types/node`；helpers/fixtures/global.setup（5 角色 UI 登录→storageState）+ guards。
- **M1 流程**（3/4，④原延后现可解封）：①登录+RBAC+工厂隔离 ②FMEA 生命周期 ③CAPA 8D 生命周期。④看板下钻此前仅实现一半（`KPICard` onClick + 列表页 query param 已有；widget→navigate 接线 + `dashboardDrilldown.ts` 缺失），**本轮已补齐**（见下文「仪表盘下钻」）；E2E Task 13 下钻 spec 可据此解封（follow-up）。
- **生产代码**：仅 `data-e2e` testid（`CAPAListPage` 的 `product_line_code` 为已批准的 bug 修复例外）。
- **验证**：M1 套件 9 passed / 1 skipped（无 LLM 凭证时 AI spec skip-with-warning）；backend e2e 端点测试 2 passed；`make check` + e2e tsc 干净；生产门控 `[]`（TENANT_MODE=production 时 `/api/e2e/*` 不载入）。
- **已知摩擦**：backend 登录限流（`auth.py` 10 次/5min 内存）在反复跑 Playwright 时可能让 `global.setup` 超时——重启 e2e backend 即恢复（未改生产代码）。
- spec: `docs/superpowers/specs/2026-07-01-system-e2e-test-suite-design.md`；plan: `docs/superpowers/plans/2026-07-01-system-e2e-test-suite.md`；指南: `docs/e2e.md`。

---

## 测试库隔离 + Schema 漂移修复（2026-07-27，US-E2E-02 后续）

- **Schema 漂移已修**：qms dev 库此前 alembic stamp 滞后 + 列被带外手加 + 31 个未跟踪 ` 2.py` Finder 副本导致假多头。已重建 qms 到 head `20260727_warranty_factory_id` 并重 seed（备份 `/tmp/qms_backup_20260727_122825.sql`）；`stage_runs`/`shipment.factory_id` 迁移改为幂等；新增 `warranty_records.factory_id` 迁移；`audit_plans.factory_id` 补进模型（反向漂移）。
- **测试库隔离（对齐 CI + 守卫）**：`make check-backend` 现默认 `TEST_DATABASE_URL=qms_test`（与 CI 一致），新增 `check-test-db` 目标用 psycopg 自动建库 + `alembic upgrade head`（不依赖本机 psql/createdb）。`conftest.py` 加 `_assert_not_seed_db` 守卫：未显式设 `TEST_DATABASE_URL` 而回落到种子库 `qms` 时直接 `RuntimeError`（`ALLOW_SEED_DB_TESTS=1` 可显式绕过）。
- **验证**：脏 qms_test（旧 create_all schema + 无 stamp）经用户确认后 drop 重建到 head（151 表，users 有 role_id/legacy_role/factory_id，warranty.factory_id NOT NULL）；backend 全绿 `1906 passed / 4 skipped / 3 xfailed / 2 xpassed / 0 failed`；守卫三路径（拒绝种子库 / 显式 qms_test 通过 / ALLOW_SEED_DB_TESTS 绕过）均正确；`make check-frontend` tsc+build 绿。
- **后续**：126 个 ` 2.` Finder 副本已删（0 git-tracked）；残留的 `__pycache__` ` 2.cpython-*.pyc` 无害，可后续清理。

---

## US-E2E-01 8D 全程闭环 — 特性缺口清单（2026-07-03 审计）

对照 `docs/user-stories/US-E2E-01-capa-8d-closed-loop.md`（v6，定稿）逐条审计当前系统实现的结果。**结论：故事结构上无法端到端通过**，需先补齐以下产品实现，再写故事级 spec `capa-story-closed-loop.spec.ts`。审计口径：代码路径（models/api/services/state_machines + frontend components/e2e），未跑运行时。

**进度**：11 项全部完成（P0-1~P0-4 / P1-5~P1-10 / P2-11 全部落地）

### 已完成 ✅（约 50%）

- [x] **CAPA 8D 状态机 D1→D2→…→D8_CLOSURE 严格顺序** —— `backend/app/state_machines/eightd_state.py`
- [x] **权限模型**：D1-D6 需编辑权限、D7→D8 需 `canApprove('capa')` —— `backend/app/api/capa.py:189 advance_capa`
- [x] **建单 + D 步字段 + 状态转换审计** —— `CAPAEightD` 模型 `models/capa.py:11-40`；服务层每次 advance 写 `AuditLog`
- [x] **D2 AI 草拟按钮** —— `AIDraftButton.tsx` + `useAIDraft.ts`
- [x] **D4/D5/D7 推荐 API + 面板骨架** —— `api/capa.py:276-461`；`D4RecPanel.tsx` / `D5RecPanel.tsx` / `D7RecPanel.tsx`（⚠️ 有骨架但缺阶段/来源丰富度，见"待补 P0-2/P0-3"）
- [x] **3 类推荐源实现** —— `FMEAGraphSource`、`SemanticSearchSource`（pgvector + FTS RRF）、`HistoricalCAPASource`（已关闭 8D D2→D2 语义匹配）、`RuleEngineSource` + LLM 融合（`match_source: "llm"`）

### 待补（P0 — 补齐后故事才能落地）

1. [x] **P0-1 D4 现场根因验证子流程** — 故事验收：「根因必须经现场验证才可确认；验证记录（方法/结果/证据）落库且可追溯；未验证的根因不能推进 D4→D5」
   - 当前 `d4_root_cause` 只是单个 `Text` 列，**无** 方法/结果/证据字段，**无** 附件表关联，**无** D4→D5 阻断校验
   - **交付物**：新表 `capa_root_cause_verification`（`capa_id, root_cause_text, method, result, evidence_attachments(JSONB), verified_by, verified_at, is_verified`）+ API（create/list/update） + `D4RecPanel` 增加「候选根因 → 验证卡」子面板（method 输入 / result 选择 / 证据附件上传）+ `advance_capa` 在 `D4_ROOT_CAUSE → D5_CORRECTION` 时校验至少 1 条 `is_verified=true` 记录 (Spec A 已落地，commit 见 git log)
2. [x] **P0-2 AI 推荐 12 阶段可视化 DAG 面板** — 故事验收：「触发 D4/D5 推荐后，流程编排面板出现，展示 12 阶段（名称/来源/状态 pending·running·done·skipped·error/命中数·摘要）」
   - 当前 `D4RecPanel.tsx` 仅按 `match_source` 分组（5 组），无 stage/status 概念；后端也无 stage 事件流
   - **交付物**：新服务 `RecommendationOrchestrator` 把现有 sources 组织成 12 阶段执行图，返回 `{stages: [{name, source, status, hit_count, summary, error?}], items: [...]}`；`D4/D5RecPanel` 增加 `<RecommendationDAG>` 组件（12 节点 + 状态色 + 命中数徽标）；无 LLM 凭证时相关阶段 `status="skipped"` 且带 reason (Spec B 已落地，commit 见 git log)
3. [x] **P0-3 AI 推荐来源 provenance 落地到 UI + testid** — 故事验收：「最终推荐列表非空、**每条带来源标签**」
   - 后端已有 `match_source`（linked/keyword/rule/llm/historical_capa/semantic_search/fmea_graph）但 UI 层无 `data-e2e` 钩子
   - **交付物**：`<RecItem>` 渲染 `<Tag data-e2e="rec-source-{source}">` + 阶段命中位置徽标；每条推荐 payload 增加 `stage_index` 便于 UI 关联到 DAG 节点 (Spec B 已落地，commit 见 git log)
4. [x] **P0-4 AI 采纳审计留痕** — 故事验收：「AI 推荐采纳 + 根因验证记录留痕（含来源）」
   - `grep "adopt_recommendation|recommendation_audit"` = 0 命中；当前采纳只把文本追加到 `d4_root_cause`/`d5_correction`，未记录 which item / from which source / at what stage
   - **交付物**：新表 `capa_ai_adoption`（`capa_id, d_step, adopted_text, source, stage_index, item_ref, adopted_by, adopted_at`）；D4/D5/D7 采纳按钮点击时 insert 记录并写 `AuditLog(action='ADOPT_RECOMMENDATION', metadata={source, stage})` (Spec A 已落地，commit 见 git log)

### 待补（P1 — 4 类推荐源接入）

5. [x] **P1-5 SPC 异常关联推荐源**（故事阶段 6）— 已有 SPC 判异算法（`spc_service.py`），需新增 `SPCAnomalySource` 类：查询该产品线近 30 天判异记录 → 关联到候选失效模式 → 输出到 D4 推荐；无 SPC 数据时 `status="skipped"` reason="产品线暂无 SPC 图" (Spec B 已落地，commit 见 git log)
6. [x] **P1-6 IQC 来料检验推荐源**（故事阶段 8）— 已有 IQC 模型（`iqc_materials`），新增 `IQCSource`：本批 + 历史来料不良趋势 → D4 推荐；这两个（5、6）由于底层数据已在系统内，接入成本最低，建议先做 (Spec B 已落地，commit 见 git log)
7. [x] **P1-7 供货历史推荐源**（故事阶段 9）— 已有 `supplier_quality_service`，新增 `SupplierHistorySource`：供应商评级/历史 PPM/SCAR 状态 → D4 推荐 (Spec B 已落地，commit 见 git log)
8. [x] **P1-8 MES 设备/过程数据推荐源**（故事阶段 7）— `mes_connector.py` 存在但仅为连接骨架；需评估：先做 mock 数据源接入 vs 等真实 MES 集成 (Spec B 已落地，commit 见 git log)
9. [x] **P1-9 同类型产品 KB 检索**（故事阶段 4）— 需按 `product_types` 主数据聚合跨工厂共享 KB，扩展 `SemanticSearchSource` 增加 `product_type` 过滤维度或新增 `SameTypeProductKBSource` (Spec B 已落地，commit 见 git log)
10. [x] **P1-10 经验教训库结构化**（故事阶段 5）— 当前 `HistoricalCAPASource` 只做 D2 语义匹配；建议新增 `capa_lessons_learned` 表（`capa_id, lesson_text, category, tags`）或从 D7/D8 抽取字段，让 lessons 检索更精准 (Spec B 已落地，commit 见 git log)

### 待补（P2 — 故事级 E2E）

11. [x] **P2-11 `capa-story-closed-loop.spec.ts`** — 用 `E2E-STORY-CAPA-001` 前缀（故事主角单号），覆盖 10 步主流程 + 12 阶段 DAG 结构断言（`data-e2e="rec-stage-{n}"` 状态属性）+ 7 条 TRANSITION 审计断言（`GET /api/audit-logs?target_id=...` 断 1 CREATE + 7 TRANSITION，D1-D7 operator=engineer、D7-D8 operator=manager）+ AI 采纳留痕断言（`capa_ai_adoption` 表通过 seed-state 端点回读）+ viewer 只读断言（`/capa` 列表看到关闭 8D、详情打开、`capa-create`/`capa-advance` 隐藏）
    - LLM 无凭证时 AI 断言 `test.skip` + 核心闭环照跑（沿用 `_guards/ai-credentials.guard.spec.ts` 模式）
    - 前置：现有 `capa.spec.ts` / `capa-ai-draft.spec.ts` 保持不变（M1 冒烟），故事 spec 与之并行
    - 落地（`frontend/e2e/specs/m1-core/capa-story-closed-loop.spec.ts`）：单测覆盖 10 步闭环（engineer D1..D7 → manager D7→D8 → viewer 只读）。**实现取舍**：审计回读走 `GET /api/admin/logs/audit?table_name=capa_eightd`（admin token）按 `record_id` + 时间窗客户端过滤（原 PROGRESS 写的 `/api/audit-logs?target_id` 端点不存在，`admin/logs/audit` 无 `record_id` 过滤参数，客户端过滤等价且无需新增后端端点）；AI 采纳留痕同样从审计日志回读（`ADOPT_RECOMMENDATION` 的 `changed_fields` 含 `source` + `stage_index`），不另建 seed-state adoptions 端点。DAG 断言用实际 testid `rec-dag-stage-{n}` + `data-status`（非 `rec-stage-{n}`）。viewer 只读：D4 推荐恒非空（`RuleEngineSource` 默认候选兜底），无需关联 FMEA 即可断言 provenance + 采纳；`CAPAListPage` 新增 `canEdit('capa')` 门控隐藏 `capa-create`（viewer 真正只读）

### 补齐建议顺序

`[x] P0-1 (D4 验证) → [x] P0-4 (采纳审计) → [x] P0-2 (DAG 面板) → [x] P0-3 (provenance UI) → [x] P1-5/6 (SPC/IQC 源) → [ ] P2-11 (故事 spec) → [x] P1-7~10 (MES/供货/同类型/lessons，视实际 ROI 决定)`

理由：D4 验证 + 采纳审计是**数据模型缺口**，先落表结构；DAG + provenance 是**观测层缺口**，依赖 orchestrator；4 类源里 SPC/IQC 数据已在库最优先；MES/供货/同类型/lessons 优先级由业务实际数据密度决定。

### 参考

- 故事：`docs/user-stories/US-E2E-01-capa-8d-closed-loop.md`
- 现有 E2E 覆盖度：`frontend/e2e/specs/m1-core/capa.spec.ts`（~10%，仅 D1→D2）+ `capa-ai-draft.spec.ts`（~5%，仅按钮可见性）
- 相关既有代码：`backend/app/services/{capa_service,capa_recommendation_service,recommendation_sources}.py`、`frontend/src/components/capa/{D4,D5,D7}RecPanel.tsx`

---

## 一、已经开发完成

### Phase 1 — 基础平台 + 核心模块 ✅
- MVP 闭环：JWT + 7 角色 RBAC、产品线 JSONB 图、PFMEA/DFMEA 编辑器、8D/CAPA 工作流、仪表盘、审计日志
- 控制计划编辑器（与 FMEA 双向联动）
- SPC 控制图（X-bar R / I-MR / 直方图 / P/NP/C/U + 8 大判异规则 + Cp/Cpk）
- MSA 测量系统分析（GR&R、偏倚、线性、稳定性、计数型 Kappa）
- 特殊特性（CC/SC）贯穿管理、产品安全特性管理、质量目标、内部审核、管理评审、FMEA/CP 版本管理

### Phase 2 — 供应商 / 客户质量 ✅
- 供应商档案 + 准入审批 + A/B/C/D 评级
- IQC（AQL/ISO 2859-1 抽样引擎，含克隆重检）
- 供货质量看板（PPM / 批次合格率 / 准时率 / 排名）
- SCAR 5 态生命周期 + 8D 闭环
- 客诉、RMA、客户质量看板（含 0 公里 PPM、保修费用、满意度、客户审核摘要）
- 客户审核、APQP（5 阶段门）、PPAP（AIAG 18 要素 + 5 态）
- 产品线选择器、CSR/VOC → 控制计划同步、Excel 导入导出

### Phase 3 — AI + 知识图谱 ✅
- Neo4j 基础设施 + JSONB 双 Repository
- G6 v5 图谱可视化（FMEA 嵌入 tab + `/knowledge-graph` 全局页）
- 全局知识库（跨 FMEA 统计 + 相似节点搜索 + 响应白名单脱敏）
- LLM RAG 语义搜索（pgvector + 全文 + RRF 融合，6 实体）
- FMEA 编辑智能推荐（混合规则 + 图相似 + LLM，多 Provider）
- 8D D4/D5 全混合推荐管道（4 D4 源 + 3 D5 源 + FusionEngine + LLMFusionLayer）
- 变更影响分析（BFS + AP 预测 + 影响评分）
- SPC-FMEA 异常关联推荐、D7 预防复发提示
- 多人协同编辑（乐观锁 + 短轮询在线状态 + 三方 diff）

### Phase 4 — 高级分析 + 生态集成 ✅
- MES / PLM / ERP 三大连接器（Mock + REST，Outbox 可靠推送，凭证 Fernet 加密）
- 8D 报告 AI 草拟、质量趋势 AI 解读
- 经验教训智能推送（5 源融合）
- 控制计划智能校验（4 规则引擎）
- IQC 抽样方案智能优化（10 规则 + 多级审批）
- 供应商风险智能预警（10 规则 + 4 级 + 邮件/Webhook + SCAR/CAPA 闭环）
- 管理评审报告自动生成、供应链风险地图（热力图 + 时间线 + 对比）
- 自定义拖拽看板（react-grid-layout + 18 widget）
- 多工厂部署（factory_id 行级隔离 + 三层 Scope）
- SaaS 多租户（schema-per-tenant + JWT 域隔离）

### Phase 4+ — FMEA 体验优化（已合并到 main） ✅
- PFMEA 七步法生成向导（Step 0 范围 → Step 6 确认）
- DFMEA 向导增强（5T 工具/趋势 AI 推荐 + PC/DC AI 推荐 + 工具结构引导）
- FMEA 版本快照只读查看器、安全删除（draft/rework）
- 产品类型主数据（`product_types` 表，跨工厂共享）
- 图谱布局清晰度（边色/方向切换/PNG 导出背景合成）
- 结构树拖拽迁移 `@dnd-kit`、推荐缓存与作用域修复

### 当前分支 `fix/dashboard-admin-pages` 已落地（未合 main）
1. **管理后台增强**（2026-06-26 起）
   - 用户管理页（创建 + 列表 + 启停 + 删除 + 工厂访问/角色/密码编辑）
   - 日志管理页（audit / login / system 三 tab 分页）
   - `system_logs` 表 + DBLogHandler（异步队列 + 每租户 drain）
   - `login_audit_logs` 表 + 登录成功/失败捕获
2. **仪表盘下钻**（设计 2026-06-26；**2026-07-03 补齐实现**）
   - 注：此前 PROGRESS 误记为已落地（`b82967c` 实为 customer-quality 的 searchParams 修复，非下钻），实际仅 `KPICard` onClick + 列表页 query param 就绪，widget→navigate 接线 + `dashboardDrilldown.ts` 缺失；本轮补齐。
   - KPI 卡片 → 过滤列表/详情页、Alert 行可点击、Pending 聚合 → 类别菜单
   - 后端：`pending_breakdown` 分项计数 / FMEA `pending` 过滤 / SPC `abnormal` 过滤（近 7 天 open 告警的 IC 子查询）
   - 前端：`dashboardDrilldown.ts` 权限映射 + `useDashboardDrilldown` hook、`KpiPendingWidget` 受控 Dropdown、IQC/SPC/MSA/MES drilldown、`AlertRow` a11y（hover/键盘/灰显）、无目标模块权限时灰显禁用
3. **P0 Agent Base — AI-driven QMS 基座**（2026-06-29 ~ 06-30，合并 `178487b`）
   - 6 张 `agent_*` 表 + `audit_logs` 扩 `factory_id/tenant_schema/correlation_id`
   - `@agent_tool` 注册表 + 三级权限网关（readonly / draft / commit）
   - 5 元组白名单（user × tool × module × min_level × max_scope）+ HITL 待办审批 + 状态机（approve/reject/modify）
   - 三层记忆（Redis 短期 + `task_state` JSONB + `agent_memory` 入队）
   - Guardrails（输入注入启发式 + 输出脱敏/清洗）
   - 自研 tool-calling 主循环（基于 openai/anthropic SDK，**未引入 pydantic-ai** — 与 pinned pydantic 2.9.2 冲突）
   - API 路由：sessions / messages / actions / whitelist（含 factory_id + `check_factory_access`）
   - 82 个测试（含 4 个 P0 验收用例：readonly 隔离 / draft 不落库 / commit 三态 / guardrails）
4. **P1-B：质量趋势解读迁移到 Agent 基座**（2026-06-30，合并 `4102de5`）
   - `quality_trend_service` LLM 调用切到 `provider_adapter.complete_json` + `audit.write_audit_raw`
   - config-check 前置于 cache（修回归）、严格 provider 白名单、每调用本地 httpx、路由测试 assert kwargs
   - 5 个 TDD 任务，全分支回归绿
5. **P1-C：FMEA 智能推荐迁移到 Agent 基座**（2026-07-01，6 任务 TDD 已落地）
   - `RecommendationService.recommend()` 的 LLM 调用从旧 `LLMProvider.complete()` 迁到 `provider_adapter.complete_json`
   - 新增两态审计 `_write_recommend_audit`（`success` / `llm_failed`），仅覆盖 `need_llm=True` 路径
   - 抽 `_tenant_schema` 到共享 `core/tenant.py`（dashboard + fmea 路由共用）；`build_client` 前置于 cache 检查
   - 丢 `llm_provider` ctor 参数 + `self.llm`；`llm_available` 穿透 `_get_cached`/`_cache_result`
   - 混合 rule-fallback UX、缓存行为、5 态 `source` 状态机**不变**；未配置 LLM 静默 rule 降级（200，不审计，不 503）
   - 经 4 轮 spec/plan 对抗评审（17+ 修复合并入计划），零中间红 commit；41 推荐测试绿
6. **P1-D：剩余 4 个 LLM 消费者迁移到 Agent 基座**（2026-07-01，5 任务 TDD 全部落地）
   - **8D D4/D5 混合推荐**：`LLMFusionLayer.enrich()` 返回 `LLMOutcome`（attempted/succeeded/failed 两阶段计数）；`HybridRecommendationPipeline` 迁到 `(db, pc, embedding_provider)`，写入 3 态审计 `llm_recommend`（`success`/`partial`/`llm_failed`）；D4/D5 路由 `build_client` 解析 `pc` + 透传 audit ctx + `await db.commit()`；LLM 未配置静默降级，不 503
   - **RAG 语义搜索问答**：`SearchService.ask()` 顶部解析 `pc`（no-results 早返回 `llm_available=pc is not None`），`complete_json` + 2 态审计 `llm_rag_qa`（哨兵 `record_id=uuid5` + `table_name="rag_qa"` + sort/dedup `correlation_id`）；路由改 503 守卫为 embedding-only + commit；hybrid 200 sources-only 保留
   - **管理评审报告**：`_enrich_with_llm`/`_generate_executive_summary` 改返回 outcome（`section_attempted`/`section_failed_keys`/`summary_failed`）；`generate_report` 重算 `llm_enriched` + `pc.model` 空值保护 + 2 态审计（与 CRUD 审计并存，骑乘 service L264 commit，路由无 commit）
   - **CAPA draft D2-D8**：仅换 `complete_json`（`llm_model_name` 空值保护，503 保留），**保留现有 `AI_DRAFT` 审计**不引入 `write_audit_raw`；`capa_capabilities`（`:112`）改 `build_client` 探测，`draft_capabilities`（`:480`）不动
   - 全消费者 timeout 来源不变（D4/D5 2s / mgmt `REPORT_LLM_TIMEOUT` / RAG httpx 30s / CAPA draft `CAPA_DRAFT_LLM_TIMEOUT`）；`LLMProvider` 类保留给 `ai_config_service` 自检
   - 经 3 轮 spec + 3 轮 plan 评审（11+7 findings 全闭合）+ 4 任务子代理逐任务评审 + opus 全分支评审；948 backend 测试绿 + frontend build 绿
7. 杂项：`a178b5d` 清理 5 个 Finder 复制的 ' 2.*' 文档文件；`e91b1ad`/`97cf6d3` Makefile 用 venv 绝对路径跑 pytest；`f80c27a` SCAR 测试改 `SCAR-TEST-*` 避免种子碰撞

---

## 二、还没有开发（已规划，待启动或进行中）

### 紧邻待启动
- **P1 LLM 迁移收尾**（P1-D 后剩余项）
  - P1-B + P1-C + P1-D 全部落地：4 个 LLM 消费者（8D D4/D5 / RAG 搜索 / 管理评审报告 / CAPA draft）已迁到 `provider_adapter.complete_json` + `write_audit_raw`
  - 经核实 **SPC-FMEA 异常关联 / D7 预防复发 / 经验教训推送均无 LLM 调用**（纯规则/图匹配），早先 PROGRESS 列入"剩余 LLM 调用点"有误
  - 仅剩 `ai_config_service` 自检仍用旧 `LLMProvider`（诊断用途，单独处理，不迁）
  - 后续可选：旧 `LLMProvider` 类在 `ai_config` 自检也切基座后删除；P0 follow-up（embedding worker / 多工具 LLM 循环 / Anthropic shaping）排期
- **系统级端到端（E2E）测试套件**（2026-06-30 新增需求）
  - 目标：对所有代码更改进行系统级端到端测试，覆盖每次合并/发版前的回归
  - 已落地（TDD 计划 14 任务）：
    - Task 3 `seed_e2e` / `seed-state` endpoint / `backend/tests/test_e2e_endpoints.py`：确定性 E2E 种子（2 工厂 / 1 产品线 / 5 账号 / 1 PFMEA / 1 CAPA）+ `GET /api/e2e/seed-state`
  - 待 brainstorm 的范围：模块覆盖（FMEA / CAPA / IQC / SPC / MSA / 客户质量 / 供应商质量 / Admin / Agent Base）、层次（API 契约 + 浏览器 UI 流 + RBAC 角色矩阵 + 多工厂 `factory_id` 隔离）、运行方式（docker-compose 整栈 vs in-process）
  - 候选工具：后端 pytest + httpx；前端 Playwright（仓库已有 `mcp__plugin_playwright`）；位置建议 `backend/tests/e2e/` + `frontend/e2e/`，或新增顶层 `e2e/`
  - 与现有 `make check`（单元层）分离为独立 target，避免 CI 时长爆炸
  - 下一步：Task 4 cleanup endpoint + 后续 E2E spec 任务

### P2 — Copilot（对话式助手）
- 前端 UI 侧栏（`ProtectedRoute` 接入待做）
- Readonly tools 扩展：查 FMEA / SPC / 客诉 / 8D / 供应商
- Draft tools 扩展：8D 草稿生成 + PFMEA 行建议
- 验收：工程师可用自然语言查数 + 生成草稿落入编辑器

### P3 — 流程自动化（客诉 → 8D 端到端）
- 任务队列 / worker
- Agent 拆解 D1–D8 起草 → 待办审批 → 落库
- 一条客诉全流程 agent 产出草稿、人审批后入库、全程可审计

### 从 P0 拆出的独立后续任务
1. **embedding worker 支持 `agent_memory`**
   - 当前 worker 用固定 `table_field_map`，**不认识 `agent_memory`**
   - P0 仅验收 queued 入队 + 非向量 fallback 检索；向量检索待 worker 增强
   - 需把 `agent_memory` 加入 worker，upsert `document_embeddings` 后置 `ready/failed`
2. **既有随机 `record_id` 写审计调用点的兼容修复**
   - 如 `quality_trend_service` 等
   - P0 只保证新增 agent 审计使用可追溯主键 + `factory_id/correlation_id`，**未触碰旧调用点**
3. **真正的多工具 LLM 循环**
   - P0 harness 主循环目前是骨架，需补完多轮 tool-call 调度
4. **Anthropic tool_result 完整 shaping**
   - 当前 provider_adapter 偏 OpenAI 形态，Anthropic 侧的 tool_result 结构需补齐
5. `fix/dashboard-admin-pages` 分支整体合并回 `main`（含 Admin 增强 + 仪表盘下钻 + P0 Agent Base）

### ROADMAP 之外的历史缺口（待按当前代码复核）

以下为历史记录，不代表本次已验证仍然存在；实际排期前先复现或测量。
- 测试套件仍在补齐，部分历史模块缺 `factory_id` fixture 回填
- 登录无速率限制
- Redis 已配置但**未实现缓存逻辑**
- 前端 bundle 5.5MB，需代码分割
- 部分 Alembic 迁移号重叠，需规整

---

## 三、当前阻塞 / 风险点

### 设计/技术决策已规避的"曾经阻塞"
- ~~引入 pydantic-ai 做 agent 基座~~ — 与项目 pinned **pydantic 2.9.2 冲突**，已切换到**自研 tool-calling 循环 + 现有 openai/anthropic SDK**（spec `f57fcff` 记录决策）
- ~~LLM 推荐"AI 建议暂不可用"误导~~ — 三因叠加（Docker 镜像缺 SDK / OpenAIProvider 忽略 `llm_base_url` / 硬编码 `response_format=json_object` 被 Ark/DeepSeek 拒绝），已诊断；`llm_timeout=5s` < Ark 实际 ~9s 导致静默 rule_fallback，需把 `/admin/ai-config` 默认值上调到 15–30s
- ~~Worktree 执行 superpowers 计划~~ — `worktree.baseRef=fresh` 缺已 commit 的 plan + 当前代码状态，已改为 `baseRef=head`；backend 测试需 `SECRET_KEY=test-secret-key`；worktree frontend 需 `npm install`

### 当前实际待解（需要决策/手动操作）
1. **P1 后续迁移排期**：P1-B + P1-C 已落地，剩余旧 LLM 调用点（8D D4/D5 / SPC-FMEA / D7 / 经验教训推送）未排迁移顺序
2. **P0 follow-up 优先级未排期**：embedding worker / 随机 record_id 修复 / 多工具循环 / Anthropic shaping 四项已识别但未挑顺序
3. **`fix/dashboard-admin-pages` 合 main 时机**：分支已领先 108 个 commit，含 P0 Agent Base 大变更（6 新表 + audit_logs schema 扩展）+ P1-B/C 迁移，合并前需：
   - 完整运行 backend `pytest` + frontend `npm run lint` + `tsc --noEmit`
   - 在干净 DB 上跑 `alembic upgrade head` 验证迁移
   - 评审者过 P0 Agent Base 整体（已逐 commit review，但 PR 级总览未做）
4. **LLM Provider 兼容性**：Anthropic 的 `tool_result` 结构与 OpenAI 不一致，provider_adapter 当前仅 OpenAI 形态完善，切到 Claude provider 会跑不通（P1-B/C 都走 OpenAI 形态 `complete_json`，未触碰此缺口）
5. **数据库基线**：历史记录提及“部分 Alembic 迁移号重叠”。应先检查当前迁移链与已部署数据库版本，再决定处理方式；本记录不授权直接 squash 已部署迁移。

### 非阻塞但需关注
- 前端 5.5MB bundle，代码分割工作未排期
- Redis 配置在但缓存层为空（agent harness 短期记忆是首次实际用上 Redis 的地方）
- 测试套件 `factory_id` fixture 仍在按模块回填，跨模块测试偶发因 fixture 缺失失败

---

## 四、当前在做

| 项目 | 状态 | 位置 |
|---|---|---|
| P0 Agent Base | ✅ 已合并 `178487b`，82 测试通过 | `fix/dashboard-admin-pages` |
| P1-B 质量趋势迁移 | ✅ 已落地（`4102de5`） | `fix/dashboard-admin-pages` |
| P1-C FMEA 推荐迁移 | ✅ 已落地（6 任务 TDD，41 推荐测试绿） | `fix/dashboard-admin-pages` |
| P1-D 剩余 LLM 消费者迁移 | ✅ 已落地（5 任务 TDD：D4/D5 + RAG + 管理评审 + CAPA draft，948 测试绿） | `fix/dashboard-admin-pages` |
| Admin 用户/日志/工厂编辑 | ✅ 已落地（`cfde81c` 等） | `fix/dashboard-admin-pages` |
| 仪表盘下钻 | ✅ 已落地（本轮补齐 widget→navigate 接线 + `dashboardDrilldown.ts`；`b82967c` 实为 customer-quality 修复，非下钻） | `fix/dashboard-admin-pages` |
| `fix/dashboard-admin-pages` → `main` 合并 | 🟡 待统一回归 + PR 评审（已领先 125 commit） | — |
| US-E2E-01 epic v8.1 定稿 + gap analysis | ✅ 已落地（README + 10 子故事转定稿 + gap 报告，3 轮评审修订） | `feature/us-e2e-01-spec-a` |
| US-E2E-01 v8.1 实现（10 子故事） | 🟡 进行中（01.1–01.9 已落地；待 01.10 PPT） | — |
| US-E2E-01 verify skill 同步 | 🟡 契约修复第十九轮（01.3 同步 01.7 FAIL 传播；全 skill 去 PASS-NOTE→备注列）。仍 🟡 未 RED/GREEN 行为测 | — |
| 01.10 PPT 输出 | ✅ 已落地（PPT generator + sub-agent 3-round review + admin review-skill management + frontend） | `feature/us-e2e-01-spec-a` |

---

## US-E2E-01 v8.1 待办任务（2026-07-08 录入）

US-E2E-01 已升级为 epic 合集 v8.1 定稿（`docs/user-stories/US-E2E-01-capa-8d-closed-loop/`，README + 10 子故事）。配套 gap analysis：`docs/superpowers/specs/2026-07-08-us-e2e-01-gap-analysis.md`。以下为按 gap 分析结论排定的实现任务，按优先级 + 交付顺序。

### P0 — 收尾（编排器已就绪，补硬 gap）

- [x] **01.2 12 源推荐收尾** — LLM 未配置严格 `BLOCKED`（orchestrator 顶部 pc=None→`RecommendationResult(blocked=True)` + D4/D5 endpoint 422+`detail.blocked` + 前端 `rec-blocked-banner`）；`RecommendationCache.stage_runs` JSONB 列 + 新增 CAPA 专属 `_cache_capa_result` write-only 写入路径（report_id 键 + uq_cache_capa upsert）+ `_serialize_capa_suggestions`（D5 单次遍历互斥）；e2e 拆 `capa-story-ai-recommend.spec.ts`（AI，无凭证 skip 整测）+ `capa-story-closed-loop.spec.ts`（非 AI 始终照跑）。切片 A（A1-A7）全部 review-clean。
  → **A3 已完成**：`RecommendationCache.stage_runs` JSONB 列 + Alembic 迁移 `20260709_capa_cache_stage_runs` + `backend/tests/migrations/` PG 迁移测试基础设施（`mig_db_url` fixture + `_cfg` helper），B1 可复用。
- [x] **01.3 D4 验证 + D7 + 审批壳状态机细化切片** — 新增 `D7_COMPLETED`/`D8_GATE_PENDING`/`D8_APPROVAL_PENDING` 3 状态 + 驳回回退边 + `capa_d7_node_action.status=pending` + edge 权限 + `update_capa` 冻结守卫；9 任务已落地，backend 测试绿
- [x] **01.3 D4 验证 method 枚举 + 回退计数器切片** — `CapaRootCauseVerification.method` 自由文本→枚举（measurement/observation/reproduction）+ CHECK 约束 + 迁移测试；`conclusion`（pending/passed/failed）+ `d4_retry_count` 回退计数器 + 双行锁递增 + 审计 `D4_VERIFICATION_PASSED`/`D4_VERIFICATION_FAILED`；服务层 `create_verification`/`update_verification` 结论驱动，`is_verified` 派生；同记录并发仅 +1，跨记录并发 +2（commit `8ccb29c5`）
### P1 — 新建/收尾

- [x] **01.1 D3 遏制全链路新建** — 4 类数据导入（在途/库存、发货/物流、IQC、SPC 判异）+ 受影响范围分析报告（5 项）+ AI 遏制建议（带 provenance）；ERP 数据模型（`ERPInventoryBalance`/`ERPShipment`）+ `capa_draft` 的 containment_actions 可复用；补 D3→D4 闸口（`advance_capa` 当前不检查 d3_interim 非空）。**实现态 v4（2026-07-12）**
  - **Task 12 E2E seed 扩展** ✅：D3 源数据 7 表 upsert + 7 独立 CAPA + 幂等 + E2E_MODE 守卫测试（`backend/app/seed_e2e.py` / `seed_e2e_constants.py` / `tests/e2e/test_seed_e2e_d3.py`）；附 `shipment_records.factory_id` 迁移补齐 schema drift
- [x] **01.4 8D↔FMEA 双向收尾** — 三源反查（header / D4 `source_ref` / D7 confirmed|auto_filled，含 Prevention）+ 同厂同 PL 写不变量 + factory/effective 过滤 + FMEA 可见性 404 + D4 Cause 选择器 + D7 Prevention 持久化/fingerprint + `FMEA_LINKAGE_CREATED` + deep-link/`activeRelatedNodeId` + reverse-lookup indexes + E2E `capa-story-fmea-linkage`（4/4）。spec: `docs/superpowers/specs/2026-07-14-us-e2e-01.4-fmea-linkage-design.md`；plan: `docs/superpowers/plans/2026-07-15-us-e2e-01.4-fmea-linkage.md`
  - **Deploy note 01.4**: D7 `recommendation_hash` now includes prevention fields; in-flight D7 CAPAs with pre-change hashes may need re-confirm/skip before D7 completion gate passes.
- [x] **01.5 8D→SCAR 触发新建** — 1:1 CAPA↔SCAR（`capa.scar_ref_id` + `scar.capa_ref_id` 双边 partial unique）+ `POST /capa/{id}/trigger-scar`（body `supplier_id` 必填，D3+ 非 ARCHIVED，同厂同 PL，FOR UPDATE + IntegrityError→400）+ GET `linked_scar`/`d3_affected_lots` 投影 + `SCAR_STATUS_SYNCED` 审计（CAPA 行不写状态）+ link-capa 硬化（SCAR CREATE + CAPA EDIT）+ FE CAPADetail 触发 Modal + seed `8D-E2E-SCAR-001` + E2E `capa-story-scar-trigger`。spec: `docs/superpowers/specs/2026-07-15-us-e2e-01.5-scar-trigger-design.md`；plan: `docs/superpowers/plans/2026-07-16-us-e2e-01.5-scar-trigger.md`（worktree commits `98f7e539`..`c5f4e970`）
- [x] **01.6 8D→供应商风险新建** — D7_COMPLETED 写 `supplier_risk_capa_inputs` outbox（severity/disposition/repeat 检测）+ 30s worker `evaluate_supplier_risk_in_tx` + `SUPPLIER_RISK_INPUT_SENT`；`POST /capa/{id}/confirm-repeat`（CAPA EDIT ∧ SUPPLIER_RISK EDIT）+ `SUPPLIER_RISK_CHANGED`；GET 投影 `supplier_risk_input`；FE `SupplierRiskInputCard`；E2E seed `8D-E2E-RISK-001`/`8D-E2E-RISK-HIST-001` + `capa-story-supplier-risk-input`。
  - **Deploy note 01.6**: (1) R11 须经 `seed_supplier_risk_configs`（e2e seed 已调；生产/新厂 seed 后确认 R11 存在）；(2) backend lifespan 启动 risk input worker loop（30s）— 进程不跑 loop 则 outbox 永挂 pending；(3) `capa.supplier_id` 生命周期：D7+ 锁定更换；create API 可带 `supplier_id` 但历史 create 路径未必设置，须在 D7 前通过 update/ORM 写入，否则 advance 不写 outbox。

### P2 — 新建/收尾

- [x] **01.7 D8 文档更新门禁新建** — 3 表 `capa_docg_*` + `generate_impact_analysis` 三阶段（BLOCKED/stale/CAS/C9）+ `run_audit`（diff_engine 版本间 diff + 关键点覆盖 + 空清单守卫）+ `record_defer`/`confirm_no_affected` + `_d8_doc_gate_gate`（C8/C9，defer 仍阻断）+ 7 路由 + `DocGatePanel`（全局推进排除 D8_GATE_PENDING）+ E2E seed `8D-E2E-DOCGATE-001` + `capa-story-doc-gate.spec.ts`；窄范围只审 CP/FMEA（C1）。plan: `docs/superpowers/plans/2026-07-13-us-e2e-01.7-doc-update-gate.md`。**终审第七轮修复**（3 P0 + 5 P1）：drop full UQ 允许重试、field 级覆盖判定、None baseline 不崩、CP item_id+完整 snapshot、空清单→done→confirm、phase3 refresh+rebuild candidates、defer owner 工厂校验、审计事件链补全；+10 回归测试 + advance-flow/TOCTOU gate 接入修复。**终审第 20–24 轮**：历史 hash 双算法 + backfill 全量 demote C9；preflight 可执行处置 + `make deploy-check` 强制入口；**structured waiver**（`waiver_items` 绑定 analysis/audit_run/doc_id/target_key/field + latest_version_id/hash；仅 server-confirmed blocked_modify；C8 仍核验非豁免文档；preflight 仅 latest decision 精确匹配；TOCTOU FOR UPDATE）；CHECK `chk_docg_waiver_items`；fixture `capa_with_cp_blocked_modify`。**第 24 轮**：residual completeness（同批次全部未覆盖 keypoint 须被 items 覆盖；不可豁免 FMEA/pending_update/incomplete 拒整单）；C8 version_snapshot 保留全部文档并绑定 latest_version_id/sha256，gate 重比版本+target_key 仍缺；preflight waived_keys 绑定版本，CP 漂移即复报；`20260715_waiver_items` 迁移先 UPDATE 失效遗留 reason-only waiver 再加 CHECK；`make deploy-release` 强制 migrate->check+preflight->再放行 app；+5 回归测试（partial/FMEA residual/version bump/stale waiver/legacy migration）。444 capa 绿。
- [x] **01.8 知识库沉淀收尾** — `knowledge_entries`（结构化 fields + document_no 50 + embedding_*）+ outbox `content_hash` + worker stale/dead_letter；`sink_capa_on_close` 挂 D8 close fail-closed（blocked/failed）+ 手动 resink；list/detail factory 403/404；stage-5 `KnowledgeEntrySource` + `KNOWLEDGE_SUNK`/`KNOWLEDGE_RETRIEVED`；FE CAPA knowledge card + outcome UX；E2E seed `8D-E2E-KNOW-001` + `capa-story-knowledge-sink.spec.ts`。spec: `docs/superpowers/specs/2026-07-16-us-e2e-01.8-knowledge-sink-design.md` v5；plan: `docs/superpowers/plans/2026-07-16-us-e2e-01.8-knowledge-sink.md`（worktree commits `5493d331`..本 task）
  - 与 `capa_lessons_learned` 写路径共存（未改 lessons）。
  - E2E：无 LLM → close 422 `outcome=blocked`；有 LLM → close + list/card + audit SUNK；embedding ready / recommend 命中依赖 embedding worker（可选，软断言）。

### P3 — 新建

- [x] **01.9 横向扩散预警新建** — 4 依据并集类似产品检查（同 product_type/共享 FMEA 模式/共享控制计划/同供应商+物料）+ 通知提示 + 状态追踪；D8 关闭 fail-closed 钩子；decide/rerun；FE Modal/Card；E2E seed+spec
- [x] **01.10 PPT 输出新建** — D8 关闭后一键生成 8D 报告 PPT（D1-D8 + 封面 + 联动附录）；前端 `generatePpt` API + 生成按钮（`canCreate('capa')` L2 门控，D8_CLOSURE/ARCHIVED 可见）+ 审核报告 Modal + admin ReviewSkillsPage 已落地（commit `c78d774d`）

### 配套（非子故事）

- [ ] **verify skill 同步** — 编排器 + 10 子 skill 已建。**契约修复第四轮**（针对第四轮 review 5 个 finding）：(1) 新增 `_seed_d4_audit` 到 `seed_e2e.py`，产出 `8D-E2E-D4-001`（D4_ROOT_CAUSE，01.3 pre-gate 专用）和 `8D-E2E-APPROVAL-001`（D8_APPROVAL_PENDING，01.3 post-gate 驳回专用），避免破坏 01.4 的 seed 状态；(2) 01.3 post-gate 审批/驳回拆到两个不同 CAPA；（3）01.3 D7 auto-fill 判定改为无 LLM→BLOCKED / 有 LLM 但缺失→FAIL；（4）编排器/01.3 更新种子引用。（第四轮）01.4 移除 rule 兜底项断言 + 修正 LLM 要求；编排器强制 reseed；_seed_d4_audit 审计清理；01.3 A 节闸口顺序；编排器图拆 01.3 pre/post。（第五轮）01.4 假 PASS 防护 + keyword/rule API 区分 + skip 审计名 + DOCGATE 审计清理 + provider 感知 LLM。（第六轮）审计 API 用法 + 01.4 解绑/skip-reason + LLM DB 源 + DOCGATE version 清理。（第七轮）trigger disable/enable + 01.7 空清单 FAIL + passed 路径前置 + 01.4 t0/skip 澄清。（第八轮）**发现 US-E2E-01.7 产品缺口**：实现 allowlist 只查询 ControlPlan+FMEA（`capa_doc_gate_service.py:265`），prompt 也只允许 CP/FMEA（`:422`），**SOP 无实现路径**——故事要求 ≥3 类（CP/FMEA/SOP）无法满足。skill 改为：走查若仅拿到 CP/FMEA 两类 → 记 FAIL（功能缺口：SOP 未覆盖），非 skill 问题；修复 SOP 接入后才能 PASS。reseed 时间漂移修复：`_seed_doc_gate_capa` else 分支新增 `capa.created_at = NOW()-1day`（原来仅 insert 时设，reseed 不重置 → 几天后 baseline NOW()-2d 漂移过 capa.created_at，`_get_baseline_version` 的 `version.created_at <= capa.created_at` 查询失败）。impact 字段名修正：断言改为 `baseline_version_id`/`baseline_version`（非 `version_before`，后者是 audit 结果字段）。（第九轮）review 发现 4 项并修复：(1) **seed 补同产品线 CP**——`_seed_doc_gate_capa` 新增 `CP-E2E-DOCGATE-001`（`E2E_PRODUCT_LINE` + baseline version，trigger disable/enable 包裹），使 01.7 impact 能产出 CP+FMEA 两类（此前只有 FMEA，唯一 CP 属 01.9 的 LATERAL 产品线不可见）；(2) **记录 FMEA 不可写字段产品 bug**——FMEA `allowed_fields` 含 `prevention_control`/`detection_control`，但 `GraphNodeSchema` 无此二字段，`PUT /api/fmea` 经 Pydantic 丢弃 → 版本 diff 无法覆盖，FMEA `passed` 仅当 LLM 恰好选 `name` 才可能，否则必 incomplete；CP 的 allowed_fields 均可写故 CP passed 稳定；skill C 节如实记录此限制；(3) **freshness 断言修正**——`analysis_input_hash`（C9）明确不含 latest version，分析后 bump 版本是 passed 必要步骤且不触发 freshness 阻断，E 节改为正确语义；(4) **FAIL 传播规则**——编排器 `跳过/传播策略` 与 01.7 skill 新增「FAIL/BLOCKED 后 01.3 衔接」节：01.7 因 SOP 缺口必然 FAIL 时不为给 01.3 留状态而强造 passed decision，01.3 审批路径标 BLOCKED（前置未通过）、驳回路径（不依赖 01.7）照常验收。验证：seed_e2e.py 语法 OK、verify-refs exit 0、doc-gate 123 测试全绿。（第十轮）review 再发现 3 项并修复：(1) **reseed 不重置 CP item**——existing 分支只在 item 缺失时插入，上轮走查改过 `control_method` 等字段不会被重置，但 baseline 又恢复 canonical → live CP ≠ baseline → 后续 diff 混入幻影旧变更。修复：else 分支补全 canonical 字段重置（step_no/process_name/characteristic_no/product_characteristic/process_characteristic/special_class/sample_*/control_method/reaction_plan/source_fmea_node_id/sort_order），保证 live item 与 baseline 逐字段一致；(2) **FMEA passed API 行为写错**——skill 原写「`PUT /api/fmea/{id}` 触发版本」，实际 `update_fmea` 只更新提交不建版本（`fmea_service.py:279`），版本须显式 `POST /api/fmea/{fmea_id}/versions`（`version.py:97`）。修正 C 节步骤：先 PUT 改 `name`，再 POST versions，漏掉则 latest 不变 → audit 仍 pending_update；(3) **seed-state 测试过期**——`E2E_KNOWN_DOCS` 已扩 PFMEA/CAPA 并新增 `control_plan` 键，测试仍精确断言旧单元素列表（`test_e2e_endpoints.py:38`），E2E_MODE 下必败。修复：改为 `from app.seed_e2e_constants import E2E_KNOWN_DOCS` + `assert data["known_docs"] == E2E_KNOWN_DOCS`，由常量驱动（端点本就声明镜像该常量）。验证：seed/test 语法 OK、verify-refs exit 0、git diff --check 通过、**doc-gate 123 passed / 2 skipped**。（第十一轮）review 再发现 3 项并修复：(1) **CP passed 路径不可执行**——seed 将 CP 设为 `approved`，但 `update_control_plan` 明确禁止更新 approved CP（返回 400，无 reopen 端点），故「改 item→建版本」走不通。修复：seed 改 `status="draft"`（allowlist/baseline 不筛 status，draft 仍是有效受控文档且可更新），skill C 节注明 CP 为 draft；(2) **CP reseed 未完全恢复 canonical**——item 漏重置 `equipment`（baseline 固定 None）、CP header 的 `phase`/`fmea_ref_id`/`part_no` 等未同步、额外 item 未清除 → 重复走查后 live CP 仍≠baseline。修复：抽出 `CP_CANON`/`ITEM_CANON` 字典，reseed 时 `setattr` 全量恢复 header+item 字段（含 equipment），删除 `item_id != DOCGATE_CP_ITEM_ID` 的多余 item；baseline `header_snapshot` 改为从 live cp 字段派生并补 `fmea_ref_id`+`phase`（对齐 `version_service.create_cp_version` 形状，避免 header diff 幻影变更）；(3) **seed-state 测试同源循环**——测试与端点共用 `E2E_KNOWN_DOCS`，常量漏项时双方同步通过，无法证明文档真已 seed。修复：新增 `test_seed_docs_actually_exist_in_db`，直查 `FMEADocument`/`ControlPlan`/`CAPAEightD` 表，硬编码关键 doc_no 断言真实存在（独立于常量），打破循环。验证：seed/test 语法 OK、verify-refs exit 0、git diff --check 通过、**doc-gate 123 passed / 3 skipped**（新增 DB 实查测试为第 3 个 skip，收集无误）。（第十二轮）review 再发现 4 项并修复：(1) **engineer 无权更新 CP**——`PUT /api/control-plans` 要求 `Module.PLANNING >= CREATE=2`，seed 角色 engineer=`field_qe` 的 planning=1（VIEW）→ 403；manager planning=4 可过。skill C 步改为切换 manager 改 CP、engineer 改 FMEA；(2) **PUT items 全量替换 + 必须保留 item_id**——省略 items 不改项；提交 items 缺/换 item_id 会删旧建新 → doc-gate `target_key` 匹配失败。skill 给完整示例 body（固定 `DOCGATE_E2E_CP_ITEM_ID`）；(3) **reseed 审批残留**——status 回 draft 后 `approved_by`/`approved_at` 仍可能非空；item `factory_id` 未钉回。修复：else 分支 `approved_by=approved_at=None`、`item.factory_id=factory_id`；(4) **seed DB 测试过浅**——只验 doc_no 存在，未验 draft/单 item/baseline 对齐。`test_seed_docs_actually_exist_in_db` 扩：`status==draft`、`approved_*=None`、恰好 1 item 且 id=CANON、item.factory_id==cp.factory_id、`control_method` 回 ITEM_CANON、baseline version 存在且 `items_snapshot` 钉住固定 item_id。验证：seed/test 语法 OK、verify-refs exit 0、git diff --check 通过。（第十三轮）review 再发现 3 项并修复：(1) **passed 路径不得硬编码只改 control_method**——audit 经 `_match_key_point` 严格匹配 action+target_key+field；skill C 改为：先读 impact 全部 key_points，再按每条落库（CP modify 用 manager+完整 items/原 item_id；FMEA 仍受 schema 限制）；漏改 → incomplete；(2) **POST .../versions 必须 JSON body**——`ManualVersionCreate` 必填 req，裸 POST 422；skill 明确发 `{}` 或 `{"change_summary":"01.7 doc-gate update"}`；(3) **reseed 幂等 + baseline/hash 真测**——新增 `tests/e2e/test_seed_e2e_docgate.py`：seed → 污染 status/approved_*/title/control_method/extra item/baseline snapshot → 再 seed → 断言 draft、approved_*=None、单 CANON item、header/items 全字段对齐、`sha256_hash == compute_pg_jsonb_hash`，且两次 hash 稳定。**不依赖 E2E_MODE 环境**（monkeypatch + 直接调 `_seed_doc_gate_capa`），`make check` 可 GREEN。验证：`test_seed_e2e_docgate` **1 passed**、verify-refs exit 0、compile OK。（第十四轮）review 再发现 4 项并修复：(1) **`target_kind=document` + `expected_action=add`**——baseline=NULL 文档（seed `PFMEA-E2E-001`）只需 `POST .../versions` 建首版，audit 对 document 直接 covered；skill C 表补此行；(2) **CP/FMEA add 精确匹配**——CP add：`source_fmea_node_id=parent_node_id` 且 product/process characteristic == business_key 且 field 非空；FMEA add：parent→new edge + type 匹配 + name==business_key + field 非空；delete 只比 id；skill 用表写清，避免 incomplete；(3) **FMEA 产品限制按 action 区分**——prevention/detection_control 主要卡 modify 与对应 field 的 add；delete 忽略 field 可过；不再写「选 prevention 就永远无法覆盖」；(4) **seed 测试全量 header 契约**——断言 part_no/part_name/contact_info/drawing_rev/org_factory/core_group/phase/fmea_ref_id；hash 用 CANON 派生 payload 与 stored 双比；污染步骤覆盖全部可选 header 字段。验证：docgate seed **1 passed**、verify-refs 0。（第十五轮）review 再发现 3 项并修复：(1) **FMEA PUT 整图替换**——`fmea_service` 写整个 `graph_data` 非 patch；skill 明确 modify/delete/add 均须 `GET` 全图 → 改 → PUT 带回全部 nodes/edges，只交目标节点会丢图；(2) **FMEA add 边必填 type**——`GraphEdgeSchema` 要求 `source`/`target`/`type`，缺 type → 422；skill 给完整边对象与建议 type（FailureMode→HAS_FAILURE_MODE、FailureEffect→EFFECT_OF、FailureCause→CAUSE_OF），方向 parent→new；(3) **seed 测试钉 product_line + factory CANON**——断言 `cp.product_line_code == E2E_PRODUCT_LINE["code"]`、`cp/item/ver.factory_id == FACT_DC100_ID`（非仅 item==cp 自洽）；header `product_line_code` 用常量；污染同时改 `product_line_code` 与 `factory_id` 到 SH。验证：docgate seed **1 passed**、verify-refs 0。（第十六轮）review 再发现 2 项并修复：(1) **FailureCause add 不得写反向 CAUSE_OF**——标准图 `CAUSE_OF` 是 Cause→FM（`seed.py`），matcher 却要求 parent→new；skill 不再建议 parent→new + CAUSE_OF，记为 **产品缺陷**（matcher/add-anchor），走查对该 key_point incomplete/PASS-NOTE，禁止假 PASS；(2) **baseline version factory_id reseed**——`_seed_doc_gate_capa` CP/FMEA version UPDATE 补 `factory_id = :fact`；测试污染阶段改 version.factory_id 到 SH 再断言 reseed 回 `FACT_DC100_ID`。验证：docgate seed **1 passed**、verify-refs 0。（第十七轮）review 再发现 1 项并修复：**add_anchor 非法组合不限 CAUSE_OF**——实现是每个已有 node × {FM,FE,FC} 笛卡尔积，matcher 不验 parent type / edge type；docgate seed baseline 仅 ProcessStep，全部 anchor 均非 canonical。skill 补 canonical 父子表 + 规则：凡 parent type 不匹配 / CAUSE_OF 方向冲突 / 其它非 canonical 组合 → incomplete/产品缺陷，**不得落库**（禁止为 gate 写语义错误边）。验证：verify-refs 0。（第十八轮）review 再发现 1 项并修复：**非法 add_anchor 不得 PASS-NOTE**——与「一律 incomplete」及编排器总体结论仅 PASS/FAIL/BLOCKED 对齐；走查规则改为 key_point incomplete → 无法 decision=passed → **passed 路径 FAIL（产品缺陷）**，删除「或 PASS-NOTE」软化；缺陷分类节同步。验证：verify-refs 0。（第十九轮）review 再发现 2 项并修复：(1) **01.7 FAIL→01.3 传播**——`verify-capa-8d-d4-d7-audit` C 节补表：权限/驳回在 `8D-E2E-APPROVAL-001` 上 01.7 FAIL 仍可跑；仅审批 (c) BLOCKED；禁止整段 post-gate 因 01.7 FAIL 跳过；01.7 skill 衔接节同步；(2) **PASS-NOTE 统一**——编排器子报告契约写明步骤四态 + 备注列、总体三态；全部子 skill 缺陷分类/步骤结果去掉 PASS-NOTE 作结果枚举（说明进备注；PPT 无 LLM 审查→BLOCKED）。验证：verify-refs 0。**状态：契约层 GREEN，仍 🟡——未做 RED/GREEN 行为测试；产品 bug 仍在。**
- [ ] **gap analysis 维护** — 实现推进中若发现新 gap，回写 `docs/superpowers/specs/2026-07-08-us-e2e-01-gap-analysis.md`

### 关键约束

- **交付顺序**：01.1→01.2→01.3→01.7→01.4→01.5→01.6→01.8→01.9→01.10（D 步业务流程；01.4/01.5/01.6 可并行）
- **状态机**：实现时须先把 `eightd_state.py` 细化为 D7_PREVENTION→D7_COMPLETED→D8_GATE_PENDING→D8_APPROVAL_PENDING→D8_CLOSURE（含驳回回退），01.3/01.7 依赖此细化
- **AI_REQUIRED**：01.1/01.2/01.3/01.7/01.8/01.9 为 true（无 LLM 凭证→BLOCKED）；01.4/01.5/01.6/01.10 为 false

---

## 参考资料

- 详细路线图：`docs/ROADMAP.md`
- AI-QMS 总体设计：`docs/superpowers/specs/2026-06-29-ai-driven-qms-overview-design.md`
- P0 Agent Base 设计：`docs/superpowers/specs/2026-06-29-ai-qms-p0-agent-base-design.md`
- P0 Agent Base 实施计划：`docs/superpowers/plans/2026-06-29-ai-qms-p0-agent-base-plan.md`（13 任务 / 4 验收）
- P1-B 质量趋势迁移：`docs/superpowers/specs/2026-06-30-ai-qms-p1b-quality-trend-migration-design.md` + `docs/superpowers/plans/2026-06-30-ai-qms-p1b-quality-trend-migration.md`（5 TDD 任务）
- P1-C FMEA 推荐迁移：`docs/superpowers/specs/2026-06-30-ai-qms-p1c-fmea-recommend-migration-design.md` + `docs/superpowers/plans/2026-06-30-ai-qms-p1c-fmea-recommend-migration.md`（6 TDD 任务，4 轮评审）
- P1-D 剩余 LLM 消费者迁移：`docs/superpowers/specs/2026-07-01-ai-qms-p1d-remaining-llm-migration-design.md` + `docs/superpowers/plans/2026-07-01-ai-qms-p1d-remaining-llm-migration.md`（5 TDD 任务，3 轮 spec + 3 轮 plan 评审）
- 权限矩阵：`docs/permissions.md`
- 各模块详细文档：`docs/modules/`
