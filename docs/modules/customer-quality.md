# 客户质量管理模块 — 用户手册

> 最后更新: 2026-06-13 | 适用版本: OpenQMS v1.0

---

## 1. 功能概述

客户质量管理模块覆盖从客户投诉受理到供应商纠正措施 (SCAR) 的全流程闭环管理，包含以下四个子模块：

| 子模块 | 路由 | 功能范围 |
|--------|------|----------|
| 客诉管理 | `/customer-quality`, `/customer-quality/complaints/:id` | 客户投诉登记、调查、回复、关闭 |
| RMA 退货管理 | `/customer-quality`, `/customer-quality/rma/:id` | 退货接收、缺陷分析、责任判定、关闭 |
| 客户审核 | `/customer-audits`, `/customer-audits/:id` | 客户审核计划、发现项跟踪、客户确认 |
| SCAR 供应商纠正措施 | `/scars`, `/scars/:id` | 从客诉/RMA/IQC 不良发起 SCAR，跟踪供应商整改 |

这四个子模块通过数据关联实现端到端追溯：客诉可关联 RMA、FMEA、CAPA；RMA 可关联客诉、FMEA、CAPA；SCAR 可从客诉或 RMA 一键发起；客户审核发现项可关联 CAPA。

---

## 2. 适用角色与权限

客诉和 RMA 列表只显示账号可访问的工厂与产品线交集内的记录，列表总数和每页明细使用相同条件。未选工厂时，范围限于已授权的工厂。产线不限的账号仍受工厂授权约束。客户选择器按工厂范围显示客户。

权限模型采用 **ModuleKey × PermissionLevel × 角色** 三级结构。PermissionLevel 含义：0 = NONE（不可见）、1 = VIEW（只读）、2 = CREATE（可新建）、3 = EDIT（可编辑）、4 = APPROVE（可审批/关闭）、5 = ADMIN（完全控制）。

| ModuleKey | admin | manager | field_qe | planning_qe | supplier_qe | customer_qe | viewer |
|-----------|:-----:|:-------:|:--------:|:-----------:|:-----------:|:-----------:|:------:|
| customer_quality | 5 | 4 | 1 | 1 | 0 | 3 | 1 |
| customer_audit | 5 | 4 | 1 | 1 | 0 | 3 | 1 |
| scar | 5 | 4 | 1 | 1 | 3 | 1 | 1 |

**操作与最低权限对照：**

| 操作 | 所需 PermissionLevel |
|------|----------------------|
| 查看列表/详情 | VIEW (1) |
| 新建/编辑/状态流转 | CREATE (2) |
| 新建或编辑发运记录 | EDIT (3) |
| 删除发运记录 | APPROVE (4) |
| 关闭客诉/关闭 RMA | APPROVE (4) |
| SCAR 验证 (verify) / 关闭 (close) | APPROVE (4) |
| SCAR 开始 (start) / 回复 (respond) | CREATE (2) |

客户按工厂授权。未指定工厂时，列表只汇总获授权的工厂。查看发运记录还需具备对应产品线权限。新增发运前请选择客户所属工厂的有效产品线。编辑时保留原产品线，接口改线要求同时有原线、目标线的访问权，且两条线须属于该客户的工厂。

> 注意：`supplier_qe` 角色对 `customer_quality` 和 `customer_audit` 模块权限为 NONE (0)，即看不到这两个模块的菜单和数据；`customer_qe` 对 `scar` 仅有 VIEW 权限，无法直接操作 SCAR。

---

## 3. 客诉管理

### 3.1 客诉列表

**路由：** `/customer-quality`（Tab: 客诉）

列表页支持以下筛选条件：

- 产品线 (`product_line`)
- 客户 (`customer_id`)
- 状态 (`status`)
- 严重度 (`severity`)
- 是否逾期 (`overdue`)
- 负责人 (`assignee_id`)

列表返回字段：`complaint_no`、客户名称、产品线、严重度、类别、状态、逾期标记、创建时间。

### 3.2 新建客诉

**API：** `POST /api/customer-complaints`

必填字段：

| 字段 | 说明 | 取值 |
|------|------|------|
| `complaint_no` | 客诉编号（全局唯一） | 自定义编号，如 `CP-2026-001` |
| `product_line_code` | 产品线 | 系统已有产品线编码 |
| `customer_id` | 客户 | 关联 `customers` 表 |
| `category` | 缺陷类别 | `safety`（安全）、`function`（功能）、`appearance`（外观）、`delivery`（交付） |
| `severity` | 严重度 | `致命`、`严重`、`一般`、`轻微` |
| `defect_desc` | 缺陷描述 | 自由文本 |
| `received_date` | 接收日期 | 日期 |

选填字段：

| 字段 | 说明 |
|------|------|
| `product_id` | 产品编号 |
| `batch_no` | 批次号 |
| `serial_number` | 序列号 |
| `impact_qty` | 影响数量，默认 0 |
| `occurred_date` | 发生日期 |
| `due_date` | 截止日期 |
| `fmea_ref_id` | 关联 FMEA 文档 |
| `capa_ref_id` | 关联 8D/CAPA |
| `assignee_id` | 负责人 |
| `preliminary_response` | 初步回复 |
| `root_cause` | 根本原因 |
| `corrective_action` | 纠正措施 |
| `attachments` | 附件列表 (JSONB) |
| `supplier_responsibility` | 是否判定供应商责任，默认 false |
| `supplier_id` | 责任供应商 |
| `scar_ref_id` | 关联 SCAR |

> `status` 默认为 `open`。创建时不能指定 `closed` 或 `cancelled`。

### 3.3 客诉状态流转

客诉遵循以下状态机：

```
open ──start_investigation──▶ investigating
investigating ──mark_responded──▶ responded
responded ──close──▶ closed
open / investigating ──cancel──▶ cancelled
responded ──start_investigation──▶ investigating
```

| 当前状态 | 操作 | 目标状态 | 最低权限 | API |
|----------|------|----------|----------|-----|
| open | start_investigation | investigating | CREATE | `POST /api/customer-complaints/{id}/start-investigation` |
| investigating | mark_responded | responded | APPROVE | `POST /api/customer-complaints/{id}/mark-responded` |
| responded | close | closed | APPROVE | `POST /api/customer-complaints/{id}/close` |
| open / investigating | cancel | cancelled | APPROVE | `POST /api/customer-complaints/{id}/cancel` |
| responded | start_investigation | investigating | CREATE | `POST /api/customer-complaints/{id}/start-investigation` |
| closed | reopen | investigating | APPROVE | `POST /api/customer-complaints/{id}/reopen` |

同一客户、工厂、客户地点和客户原始单号的转发补入原客诉。没有完整原始标识时保留独立单据，并列出待人工核对的重复候选。

质量审批人可从详情核对原报数量、确认的不合格序列号，并关联实际发运。初步回复和终稿分别保存版本和实际回执。关闭时核对当前终稿送达、已执行处置、纠正证据和客户约定的确认。关联退货时，每张 RMA 都须完成实际处置并结案。系统保留当次审批人、证据和时间。

质量审批人可登记实际发运通知结果，工作台按负责人和范围显示当前回复阶段及期限。取消时保留客户撤回原因和凭证，关联退货尚有待处置实物时会拦截。客户补报新序列号时可凭证重开，保留原结案。其他批次复发可建立关联原单的新客诉。

### 3.4 关联操作

| 操作 | API | 说明 |
|------|-----|------|
| 关联 CAPA | `POST /api/customer-complaints/{id}/link-capa?capa_ref_id=…` | 将已有 8D/CAPA 报告关联到客诉 |
| 从客诉创建 CAPA | `POST /api/customer-complaints/{id}/create-capa?document_no=…` | 客诉和 CAPA 均需 CREATE。创建并关联 8D，客诉转为 `investigating`，同单号重试复用原报告 |
| 关联 FMEA | `POST /api/customer-complaints/{id}/link-fmea?fmea_ref_id=…` | 保存同范围的正式 FMEA 批准版 |
| 从客诉创建 SCAR | `POST /api/customer-complaints/{id}/create-scar` | 供应商责任确认后发起草稿，同一问题的关联退货复用该整改单 |

### 3.5 客诉编辑限制

- 当客诉已关联 RMA 记录时，不可更改客户 (`customer_id`) 和产品线 (`product_line_code`)。
- 编辑 `status` 字段时，仅允许合法的状态转移路径；`closed` 和 `cancelled` 必须通过 transition 端点操作。
- 严重度 (`severity`) 和类别 (`category`) 的取值必须符合预定义枚举。

### 3.6 逾期判定

客诉的逾期状态由 `due_date` 和 `status` 决定：

- `due_date < 今天` 且状态不是 `closed` 或 `cancelled` → 逾期
- `due_date` 为空或状态为终态 → 不逾期

---

## 4. RMA 退货管理

### 4.1 RMA 列表

**路由：** `/customer-quality`（Tab: RMA）

筛选条件：产品线、客户、关联客诉、状态、责任方、负责人。

### 4.2 新建 RMA

**API：** `POST /api/rma-records`

必填字段：

| 字段 | 说明 | 取值 |
|------|------|------|
| `rma_no` | RMA 编号（全局唯一） | 自定义编号 |
| `product_line_code` | 产品线 | 系统已有产品线编码 |
| `customer_id` | 客户 | 关联 `customers` 表 |
| `return_qty` | 退货数量 | 正整数 |
| `defect_type` | 缺陷类型 | 自由文本 |

选填字段：

| 字段 | 说明 |
|------|------|
| `complaint_id` | 关联客诉（如有关联） |
| `product_id` | 产品编号 |
| `batch_no` | 批次号 |
| `serial_number` | 序列号 |
| `product_revision`、`customer_site` | 实际产品版本及客户地点 |
| `responsibility` | 创建时可留空或待定，正式决定由质量审批人记录 |
| `analysis_result` | 既有分析摘要 |
| `corrective_action` | 纠正措施 |
| `fmea_ref_id` | 关联 FMEA |
| `capa_ref_id` | 关联 8D/CAPA |
| `scar_ref_id` | 关联 SCAR |
| `attachments` | 附件列表 (JSONB) |
| `assignee_id` | 负责人 |
| `tracking_number` | 物流追踪号 |

关联客诉时，系统核对客户、工厂、产品线以及双方已知的产品、批次和序列号。关联成功后客诉显示有退货记录。

### 4.3 RMA 状态流转

```
open ──start_analysis──▶ analysis
analysis ──mark_action_pending──▶ action_pending
action_pending ──close──▶ closed
open / analysis ──cancel──▶ cancelled
```

| 当前状态 | 操作 | 目标状态 | 最低权限 | API |
|----------|------|----------|----------|-----|
| open | start_analysis | analysis | CREATE | `POST /api/rma-records/{id}/start-analysis` |
| analysis | mark_action_pending | action_pending | CREATE | `POST /api/rma-records/{id}/mark-action-pending` |
| action_pending | close | closed | APPROVE | `POST /api/rma-records/{id}/close` |
| open / analysis | cancel | cancelled | APPROVE | `POST /api/rma-records/{id}/cancel` |

质量审批人核定授权范围与有效期。具备客户质量查看和 ERP 编辑权限的仓库人员登记真实实收、异常、隔离或外部库存回执，再按同一序列号登记实验室交接。实收记录保留原始物流、仓位、人员和时点，重复扫码不会重复计数。异常到货和未确认隔离的实物保持受控。

正式分析留下条件、方法、原始值和人员，区分已复现、未发现故障及数据不足。质量审批人的归责和更正留存原决定。仓库按已批准的序列号与数量登记实际处置。关闭时填写结案结论，系统以已登记的逐件证据核对数量。历史退货可按既有手工凭证流程结案。未实收的退货取消时保留客户撤回和物流凭证。

### 正式结案工作簿

已关闭的客诉和退货详情可下载 Excel，按厂线和记录范围校验。工作簿包含客户、产品、反馈、实际回复、退货授权、签收、分析、归责、逐件处置、适用整改和结案审批。现行单据使用已保存的正式证据。历史单据使用同范围的审计归档。文件所需证据缺失或关联跨出范围时，详情会说明无法生成的原因。当前版式支持独立单据和一张客诉关联一张 RMA。

0 公里 PPM 使用实际发运量和去重后的已确认来料不合格件。现场使用后发现的故障另行区分。缺实际发运时返回空值与原因。审批人可在确认影响产品或登记正式分析时记录实际发现环节。

### 4.4 责任判定

RMA 的 `responsibility` 字段用于记录退货责任归属：

| 值 | 中文含义 | 后续影响 |
|----|----------|----------|
| `supplier` | 供应商 | 可从该 RMA 直接创建 SCAR |
| `internal` | 内部 | 内部整改 |
| `transport` | 运输 | 物流索赔 |
| `customer_misuse` | 客户误用 | 拒赔/说明 |
| `unknown` | 待定 | 继续调查 |

### 4.5 关联操作

| 操作 | API | 说明 |
|------|-----|------|
| 关联客诉 | `POST /api/rma-records/{id}/link-complaint?complaint_id=…` | 校验客户和产品线一致性 |
| 关联 CAPA | `POST /api/rma-records/{id}/link-capa?capa_ref_id=…` | 关联 8D/CAPA |
| 关联 FMEA | `POST /api/rma-records/{id}/link-fmea?fmea_ref_id=…` | 关联 FMEA |
| 从 RMA 创建 SCAR | `POST /api/rma-records/{id}/create-scar` | 前提：`responsibility=supplier` 且尚未关联 SCAR |

### 4.6 客诉与 RMA 联动

- 关联客诉后，客诉的 `has_rma` 自动变为 `true`。
- 取消关联（改为其他客诉）时，旧客诉如无其他 RMA 关联，`has_rma` 自动回退为 `false`。
- 不可在有 RMA 关联时更改客诉的客户或产品线。

---

## 5. 客户审核

### 5.1 审核列表

**路由：** `/customer-audits`

审核可以按客户、审核方式、状态、工厂、产品线和计划日期查询。在列表点击「待确认」查看仍有未确认必关项的审核。

### 5.2 新建审核

**API：** `POST /api/audit-plans`

必填字段：

| 字段 | 说明 | 取值 |
|------|------|------|
| `audit_scope` | 审核范围 | 自由文本 |
| `audit_criteria` | 审核准则 | 自由文本 |
| `planned_date` | 计划日期 | 日期 |
| `customer_id` | 接收工厂的客户档案 | UUID。历史接口仍可登记没有报告编号的自由文本客户名称 |
| `customer_type` | 客户类型 | `OEM`、`Tier 1`、`Tier 2`、`other` |

选填字段：

| 字段 | 说明 |
|------|------|
| `audit_mode` | 审核方式：`on_site`（现场）、`remote`（远程） |
| `lead_auditor` | 主审核员 |
| `team_members` | 审核组成员 (JSONB) |
| `checklist` | 审核检查表 (JSONB) |
| `product_line_code` | 产品线 |
| `customer_site`、`product_id`、`product_revision`、`process_code` | 客户地点和实际受审核范围 |
| `external_report_no`、`customer_auditors`、`source` | 客户报告编号、实际审核员和客户来函 |

系统在接收工厂使用当年的客户审核方案并生成 `CA-{年份}-{序号}`。重复登记同一客户和报告编号时保留原审核，补充不同来源。产品线和客户档案须属于接收工厂。

### 5.3 审核状态

客户审核使用 `AuditPlan` 模型，`audit_category` 固定为 `"customer"`，状态沿用审核模块状态机：

| 状态 | 说明 |
|------|------|
| `planned` | 已计划 |
| `in_progress` | 进行中 |
| `completed` | 已完成 |
| `cancelled` | 已取消并保留已发生的审核与发现项 |

质量负责人关闭审核前核对正式客户结论、实际审核范围和逐项关闭结果。必须整改的发现项须已完成验证和客户确认。仅要求评估的观察项可按记录的评估结论关闭。已结案范围的更正使用关联复审。

### 5.4 发现项管理

客户审核的发现项使用 `AuditFinding` 模型，额外包含客户确认字段：

| 字段 | 类型 | 说明 |
|------|------|------|
| `customer_confirmed` | boolean | 客户是否确认，默认 false |
| `customer_confirmation_date` | date | 客户确认日期 |
| `customer_confirmation_attachments` | JSONB | 客户确认附件 |

发现项状态流转：

```
open ──start_progress──▶ in_progress ──close──▶ closed
```

必关项关闭前应保留根因、整改措施、通过的有效验证和当前送达证据版本的客户确认。已关联的 8D 须处于 `D8_CLOSURE`，必要的控制计划修订须留存批准版本及现场使用凭据。

### 5.5 客户确认

**API：** `POST /api/audit-findings/{finding_id}/customer-confirm`

登记回复时填写客户、发现项、确认人、确认日期、送达的证据版本、客户决定及附件。只有当前有效版本的「确认整改完成」才更新确认状态。认可方案、要求补件、接受旧版和签收整场报告分别保存。新的送达版本需要重新确认。

正式报告、审核准则修订、整改验证、提交和补件历史分别存储。已结案记录可下载 Excel，旧记录中缺少的原始凭据留空。补件待办从当前客户回复生成并链接回审核。

### 5.6 审核统计

**API：** `GET /api/audit-plans/customer-stats`

返回统计信息：

| 字段 | 说明 |
|------|------|
| `total_customer_audits` | 审核总数 |
| `planned` | 计划中 |
| `in_progress` | 进行中 |
| `completed` | 已完成 |
| `open_findings` | 未关闭发现项数 |
| `major_nc_count` | 重大不符合项数 |
| `customer_confirmed_count` | 已获客户确认数 |
| `pending_confirmation_count` | 待客户确认数 |

---

## 6. SCAR 供应商纠正措施

### 6.1 SCAR 列表

**路由：** `/scars`

筛选条件：状态（支持多选逗号分隔）、供应商、来源类型 (`source_type`)。

### 6.2 新建 SCAR

**API：** `POST /api/scars`

必填字段：

| 字段 | 说明 | 取值 |
|------|------|------|
| `supplier_id` | 供应商 | 关联 `suppliers` 表 |
| `source_type` | 来源类型 | `iqc`、`complaint`、`rma`、`manual` |
| `description` | 问题描述 | 自由文本 |

选填字段：

| 字段 | 说明 |
|------|------|
| `source_id` | 来源 ID（IQC 检验 ID / 客诉 ID / RMA ID） |
| `product_line_code` | 产品线 |
| `requested_action` | 要求供应商采取的措施 |
| `due_date` | 草稿预计截止日期 |
| `manufacturing_site`、`part_revision` | 待审批人核对的制造地点与物料版本 |
| `evidence_refs` | 来料检验单 UUID。选中来料拒收单时，系统记录该单据关联 |

通过 SCAR 页面或 `POST /api/scars` 保存会生成 `SCAR-{YYMMDD}-{序号}` 编号并保留为 `draft`。已有开放单据和模块触发记录保留原有状态。供应商质量看板接口只统计已发单据，分别返回统计期内发出数、期末未关闭数和期末逾期数。

### 6.3 SCAR 状态流转

SCAR 采用 5 状态生命周期：

```
draft ──issue──▶ open
open ──start──▶ in_progress ──respond──▶ responded
responded ──verify──▶ verified ──close──▶ closed
responded ──reject──▶ open
verified ──reopen──▶ in_progress
```

| 动作 | 当前状态 | 目标状态 | 最低权限 | 必填字段 |
|------|----------|----------|----------|----------|
| issue | draft | open | APPROVE (4) | `recipient`、`owner_id`、`deadlines`、`channel=manual`、`delivery_reference`。可传 `handed_over_at`，省略时取当前登记时间 |
| start | open | in_progress | CREATE (2) | — |
| respond | in_progress | in_progress 或 responded | CREATE (2) | `supplier_response`。正式发单后指定收件阶段，重提时提供 `replaces_reply_version` |
| record_effectiveness_submission | responded | responded | CREATE (2) | `reply_version` 和效果证据原件的收件来源 |
| approve_verification_plan | responded | responded | APPROVE (4) | `reply_version`、`verification_plan`。修订同时提供 `expected_plan_version` 和 `reason` |
| verify | responded | verified 或 responded | APPROVE (4) | `reply_version`、`verification_plan_version`、`verification_batches` |
| reject | responded | open | APPROVE (4) | `reply_version`、`reason`、`resubmission_due_at`、`responsible_user_id` |
| close | verified | closed | APPROVE (4) | `resolution_summary` |
| reopen | verified | in_progress | APPROVE (4) | — |

**API：** `POST /api/scars/{id}/transition`

#### 发出和阶段期限

审批人核对正式来料拒收或供应商审核证据、问题、整改要求、制造地点、物料版本或过程范围、当前联系人和阶段负责人，再登记实际人工转交时间与凭证。按同一 `Idempotency-Key` 重试同一请求会返回原单和原版本。来自风险、来料和 8D 的同一已核对问题可复用草稿，详情保留各来源。

已发单据可登记渠道凭证，分别标出发送成功、发送失败、投递待确认、收到回执和人工转交。结果和凭证时间随已选版本保存。授权内容更正须说明原因，原版本和迟到回执继续可查。渠道结果由操作人根据外部凭证登记。

三个阶段分别跟踪遏制、整改方案和效果证据。截止时点计为按时，按附时区偏移的实际收件时间判定。保存收件原件引用后，实质证据可以继续复核。效果证据收件与现行整改回复版本关联，质量人员继续按已批准的计划复核真实 IQC 记录。

审批人可通过详情的「批准阶段延期」，或在 `PUT /api/scars/{id}` 提交 `deadline_change`，为尚未收件的阶段延后期限。原期限、新期限、理由和审批人均保留。仪表盘的「我的 SCAR 任务」显示本人负责的当前阶段、期限、逾期状态及原单入口。

详情页「提交回复」用于登记从邮件等渠道收到的供应商原始回复。人工登记同时填写 `supplier_responder`（实际回复人）、`manufacturing_site`、`received_at`（带时区的收件时间）、`channel`、`source_message_id` 和 `evidence_refs`。系统按当前登录账号记录登记人和登记时间，并按单据、渠道和来源编号拦截重复登记。`evidence_refs` 保存外部原件和附件引用。IQC 附件可提交包含 `source_inspection_id`、`lot_no` 和 `file` 的对象，系统校验供应商、接收工厂、产品线和原问题批次。

详情接口的 `reply_versions` 保留每次登记内容和同一版本上的退回意见。验证或退回时引用详情中的当前版本，过期请求会被拒绝。退回负责人须有办理该工厂和产品线 SCAR 的权限。历史文字保留为 `historical_text`，登记人、实际回复人和原件等缺失字段保留为空。兼容接口传入的纯文字新回复保存为 `recorded_text`。

#### 批次遏制

先登记遏制阶段的原始回复，再打开「批次遏制记录」补登处置。选择原来料拒收单，填写供应商库存、在途、接收工厂库存及已用料。留空表示数量待确认，填零表示该位置没有受影响物料。按处置位置记录停发、隔离、分选、退货、报废或返工的数量、执行时间、执行人和凭证编号，并附上对应的证明引用。

系统根据原来料实收数、各位置受影响数和登记的处置数核对缺项。接收工厂的分选、退货、报废和返工按原 IQC 单据、批次、处置类别、数量及凭证编号匹配成功回执。记录保留 IQC 回执编号、确认人和确认时间。分选合规数量是登记结果，IQC 回执确认该数量的分选执行。供应商库存、在途和已用料的处置凭证仍需现场核对。详情继续显示具体待核对项。

每次补登保留原收件时间、原始供应商回复和以前的记录。详情接口的 `containment` 是最近一条，`containment_history` 包含各条记录。初次收件也可在 `respond` 动作的 `stage: "containment"` 同时传入结构化 `containment`。后续用 `record_containment_supplement` 补登并带上已有记录的最新 `expected_containment_version`。含多个批次的正式单据，所有发出批次的证据均核对后才标记该阶段已核对。

#### 效果验证

对已关联原 IQC 拒收单的 SCAR，质量审批人先批准当前回复的验证计划，填写窗口、制造地点、料号版本、所需批次、每批最低实检数量、最多不合格数及是否要求首件记录。系统记录审批人和时间。修订须在原窗口开始前注明理由，旧版本可查。系统按 UTC 日期核对批准与窗口的先后，并用 IQC 检验日期核对批次是否在窗口内。

审批人在「复核批次证据」中选择后续来料检验单，并根据批次追溯记录核对制造地点与物料版本。界面将这两项标为人工核对。系统从同供应商、同工厂、同线、同料号的 IQC 正式判定提取批号、实检数和不合格数。要求首件时，每批选择同一检验单中的首件检验项，系统保留实测值、规格限及结果。IQC 模板可使用 `first_article`、`首件` 或 `首件检验` 类别标识该项目。

证据缺项或范围不符时返回具体原因。批准计划与完整批次证据达到准则后进入 `verified`。正式判定未达到准则时保存批次快照和失败说明，单据留在 `responded`，待退回补充并登记新回复。详情的 `verification_plan_history` 与 `effectiveness_history` 保留各结果引用的回复和计划版本。

#### 正式签核和整改报告

授权质量人员用「复核根因与实施证据」分别登记发生、流出原因及原记录引用，并为每个原因关联已完成的措施、负责人、实际完成日期、实施凭证和文件决定。需要修订的文件须登记批准版本和原批准凭证。根因、实施与文件凭证由复核人在核对原件后登记。系统保存复核人、时间、回复版本、相似范围与评估依据。

正式关闭前须核对发单范围内的遏制证据、实际阶段收件、已实施措施及本版回复通过的批准验证。签核人填写关闭结论和后续监视。签核引用发单、回复、遏制、整改复核和验证计划版本。签核前如果来料数据已更正，系统要求重新复核。签核后发现来料更正时，授权人员可填写原因重开原单，历史签核仍可查。

「下载整改报告」在正式发出后可用。进行中的工作簿列明尚缺的证据，正式关闭的工作簿包括签核、处置回执、根因措施、验证样本和来源单据。库存状态及放行仍以 IQC 实际操作和回执为准。关闭后发现关联来料已更正时，请先按当前签核版本重开，再下载待复核报告。下载需要 SCAR 查看权限及当前工厂和产品线访问范围，内部 8D 引用还需相应查看权限。

API 使用 `GET /api/scars/{id}/report?format=xlsx`。历史已关单缺少正式发出或签核时返回 409。经授权重开历史单可保留原已知关闭日期和结论，再重新收集证据。复发可在新建草稿时提交 `prior_scar_id` 和 `recurrence_at`，关联同厂线、同供应商的关闭原单及本次来料拒收。关联风险等待独立的授权复核。

### 6.4 从客诉/RMA 创建 SCAR

除了直接创建 SCAR，还可从客诉或 RMA 一键发起：

| 来源 | API | 前提条件 |
|------|-----|-----------|
| 客诉 | `POST /api/customer-complaints/{id}/create-scar` | `supplier_responsibility=true` 且 `scar_ref_id` 为空 |
| RMA | `POST /api/rma-records/{id}/create-scar` | `responsibility=supplier` 且 `scar_ref_id` 为空 |

从客诉发起时，系统自动将客诉的 `scar_ref_id` 回填为创建的 SCAR ID。从 RMA 发起时同理。

创建请求体 (SCARRelatedCreate)：

```json
{
  "supplier_id": "uuid",           // 必填（RMA 发起时无默认值，必须手动指定）
  "description": "...",            // 可选，默认取客诉的 defect_desc 或 RMA 的 defect_type + analysis_result
  "requested_action": "...",       // 可选
  "due_date": "2026-07-31"         // 可选
}
```

### 6.5 关联 CAPA

**API：** `POST /api/scars/{id}/link-capa`

请求体：`{ "capa_ref_id": "uuid" }`

将 8D/CAPA 报告关联到 SCAR，用于跟踪供应商整改效果。

### 6.6 SCAR 关闭与风险预警联动

当 SCAR 状态变为 `closed` 时，系统自动将所有关联的未关闭供应商风险预警 (`SupplierRiskAlert`) 标记为已关闭。

---

## 7. 客户质量看板

**API：** `GET /api/customer-quality/dashboard`

看板提供以下维度的数据：

| 指标 | 说明 |
|------|------|
| 客诉总数 / 开放客诉数 / 逾期数 | 按时间窗口统计 |
| RMA 总数 / 退货总量 / 独立退货量 | 独立退货量 = 不关联客诉的 RMA 退货数 |
| 影响数量 (impact_qty) | 所有客诉的影响数量之和 |
| PPM | (影响数量 + 独立退货量) / 出货量 × 1,000,000 |
| 风险灯号 | red/yellow/green，基于逾期数、致命客诉、PPM 与目标值比较 |
| SPC Cpk/Ppk | 按产品线的制程能力指数 |
| 保修金额 | 时间窗口内保修总额 |
| 客户满意度 | 平均满意度评分 |
| 客户审核摘要 | 已完成审核数、发现项数、最近审核日期 |

**客户摘要 (Customer Summary)：**

每个客户提供：客诉数、开放客诉数、逾期数、致命客诉数、RMA 数、PPM、风险灯号。

**趋势图数据：** 按月汇总客诉数、RMA 数、退货量。

---

## 8. 常见问题

### Q1：为什么无法创建 SCAR？

**A：** 检查以下几点：
1. 确认你有 `scar` 模块的 CREATE 权限（supplier_qe 或更高角色）。
2. 从客诉发起 SCAR 时，客诉的 `supplier_responsibility` 必须为 `true`，且 `scar_ref_id` 必须为空。
3. 从 RMA 发起 SCAR 时，RMA 的 `responsibility` 必须为 `supplier`。
4. 供应商 ID 必须存在于系统中。

### Q2：客诉关闭按钮为什么灰显？

**A：** 关闭客诉需要 APPROVE 权限（PermissionLevel >= 4）。只有 admin 和 manager 角色可以关闭客诉。

### Q3：RMA 关联客诉时提示"不属于同一客户或产品线"？

**A：** RMA 的 `customer_id` 和 `product_line_code` 必须与关联客诉完全一致。请检查 RMA 和客诉的客户及产品线选择。

### Q4：客户审核发现项无法关闭？

**A：** 关闭客户审核发现项需要同时满足：
1. 已填写 `root_cause`（根本原因）和 `corrective_action`（纠正措施）。
2. 如关联了 CAPA，CAPA 状态必须为 `D8_CLOSURE`。
3. `customer_confirmed` 必须为 `true`。可通过 `POST /api/audit-findings/{finding_id}/customer-confirm` 单独完成客户确认。

### Q5：SCAR 编号冲突怎么办？

**A：** SCAR 编号使用日期+序号格式自动生成。如果极短时间内并发创建，可能出现编号冲突，系统会自动重试最多 3 次。如果持续失败，请稍后重试。

### Q6：如何从客诉直接创建 CAPA？

**A：** 使用 `POST /api/customer-complaints/{id}/create-capa?document_no=XXX`。系统会自动创建 8D 报告（状态为 `D1_TEAM`），并将客诉的 `capa_ref_id` 关联，同时将客诉状态推进为 `investigating`。

### Q7：customer_qe 角色能看到 SCAR 列表吗？

**A：** 可以。customer_qe 对 `scar` 模块有 VIEW 权限，可以查看 SCAR 列表和详情，但不能创建、流转或关闭 SCAR。如需操作 SCAR，请使用 supplier_qe 或更高级角色。

### Q8：逾期客诉如何计算？

**A：** 逾期 = `due_date` 早于今天 且 状态不是 `closed` 或 `cancelled`。如果 `due_date` 为空，则不判定为逾期。

### Q9：PPM 如何计算？

**A：** PPM = (客诉影响数量 + 独立 RMA 退货数量) / 出货量 × 1,000,000。出货量优先使用：
1. 显式传入的 `shipment_qty` 参数
2. `shipment_records` 表中时间窗口内的出货总量
3. 客户的 `annual_shipment_qty` 按时间窗口天数折算

如果三者均不可用，PPM 返回 `null`。

### Q10：风险灯号如何判定？

| 条件 | 灯号 |
|------|------|
| 存在开放致命客诉 或 存在逾期客诉 | 🔴 red |
| PPM > 2×目标值 | 🔴 red |
| PPM > 目标值（且非 red） | 🟡 yellow |
| 有开放客诉（且非 red/yellow） | 🟡 yellow |
| 以上均不满足 | 🟢 green |

---

## 附录：API 端点汇总

### 客户管理

| 方法 | 端点 | 最低权限 |
|------|------|----------|
| GET | `/api/customers` | VIEW |
| POST | `/api/customers` | CREATE |
| GET | `/api/customers/{id}` | VIEW |
| PUT | `/api/customers/{id}` | CREATE |
| GET | `/api/customers/{id}/summary` | VIEW |

### 客诉管理

| 方法 | 端点 | 最低权限 |
|------|------|----------|
| GET | `/api/customer-complaints` | VIEW |
| POST | `/api/customer-complaints` | CREATE |
| GET | `/api/customer-complaints/{id}` | VIEW |
| PUT | `/api/customer-complaints/{id}` | CREATE |
| POST | `/api/customer-complaints/{id}/start-investigation` | CREATE |
| POST | `/api/customer-complaints/{id}/mark-responded` | CREATE |
| POST | `/api/customer-complaints/{id}/close` | APPROVE |
| POST | `/api/customer-complaints/{id}/cancel` | CREATE |
| POST | `/api/customer-complaints/{id}/link-capa` | CREATE + CAPA VIEW |
| POST | `/api/customer-complaints/{id}/create-capa` | 客户质量 CREATE + CAPA CREATE |
| POST | `/api/customer-complaints/{id}/link-fmea` | CREATE + FMEA VIEW |
| POST | `/api/customer-complaints/{id}/create-scar` | CREATE |

### RMA 管理

| 方法 | 端点 | 最低权限 |
|------|------|----------|
| GET | `/api/rma-records` | VIEW |
| POST | `/api/rma-records` | CREATE |
| GET | `/api/rma-records/{id}` | VIEW |
| PUT | `/api/rma-records/{id}` | CREATE |
| POST | `/api/rma-records/{id}/start-analysis` | CREATE |
| POST | `/api/rma-records/{id}/mark-action-pending` | CREATE |
| POST | `/api/rma-records/{id}/close` | APPROVE |
| POST | `/api/rma-records/{id}/cancel` | CREATE |
| POST | `/api/rma-records/{id}/link-complaint` | CREATE |
| POST | `/api/rma-records/{id}/link-capa` | CREATE + CAPA VIEW |
| POST | `/api/rma-records/{id}/link-fmea` | CREATE + FMEA VIEW |
| POST | `/api/rma-records/{id}/create-scar` | CREATE |

### SCAR 管理

| 方法 | 端点 | 最低权限 |
|------|------|----------|
| GET | `/api/scars` | VIEW |
| POST | `/api/scars` | CREATE |
| GET | `/api/scars/{id}` | VIEW |
| PUT | `/api/scars/{id}` | CREATE |
| POST | `/api/scars/{id}/transition` | 见动作权限表 |
| POST | `/api/scars/{id}/link-capa` | CREATE |

### 客户审核

| 方法 | 端点 | 最低权限 |
|------|------|----------|
| GET | `/api/audit-plans` | VIEW |
| POST | `/api/audit-plans` | CREATE |
| GET | `/api/audit-plans/{id}` | VIEW |
| PUT | `/api/audit-plans/{id}` | CREATE |
| POST | `/api/audit-plans/{id}/complete` | APPROVE |
| GET | `/api/audit-plans/{id}/export` | VIEW |
| GET / POST | `/api/audit-plans/{id}/reports` | VIEW / CREATE |
| GET / POST | `/api/audit-plans/{id}/revisions` | VIEW / APPROVE |
| GET | `/api/audit-plans/customer-stats` | VIEW |
| GET / POST | `/api/audit-findings/{finding_id}/effectiveness-verifications` | VIEW / APPROVE |
| GET / POST | `/api/audit-findings/{finding_id}/submissions` | VIEW / CREATE |
| POST | `/api/audit-findings/{finding_id}/customer-confirm` | CREATE |

### 看板与统计

| 方法 | 端点 | 最低权限 |
|------|------|----------|
| GET | `/api/customer-quality/dashboard` | VIEW |
| GET | `/api/customer-quality/customers/{id}/trend` | VIEW |
| GET | `/api/customer-complaints/by-supplier/{supplier_id}` | VIEW |

仅返回当前工厂范围内、与供应商同厂且产品线可见的客诉。供应商不可见或不存在时返回 404，没有可见产品线时返回空数组。 `page` 1–2147483647, `page_size` 1–100 (默认 20)。
