# 前期策划模块 — 用户手册

> 最后更新: 2026-11-03（结构化特性专项；其他模块未重新验收）| 适用版本: OpenQMS v1.0

---

## 1. 功能概述

前期策划模块覆盖 IATF 16949 产品质量先期策划（APQP）全流程，从风险识别（FMEA）到控制计划、PPAP 提交，再到特殊特性管理，形成完整的产品质量策划闭环：

| 子模块 | 路由 | ModuleKey | 功能范围 |
|--------|------|-----------|----------|
| FMEA | `/fmea`, `/fmea/:id`, `/fmea/pfmea-wizard/:id` | fmea | DFMEA/PFMEA 新建、编辑、审批、归档；PFMEA 七步法生成向导 |
| 控制计划 | `/control-plans`, `/control-plans/:id` | planning | 从 PFMEA 导入、编辑、审批、版本管理 |
| APQP | `/apqp`, `/apqp/:id` | planning | 5 阶段门径管理、交付物关联 |
| PPAP | `/ppap`, `/ppap/:id` | ppap | 18 要素提交、审批、驳回、重新提交 |
| 特殊特性 | `/special-characteristics`, `/special-characteristics/matrix`, `/special-characteristics/traceability`, `/special-characteristics/:id` | special_characteristic | CC/SC 识别、覆盖率矩阵、追溯性视图、FMEA→CP 联动 |

五个子模块通过数据关联实现端到端追溯：FMEA 失效模式识别出特殊特性（CC/SC），控制计划从 PFMEA 导入过程步骤和特性，APQP 项目关联 FMEA、控制计划、PPAP 作为交付物，特殊特性矩阵展示 FMEA→控制计划→MSA 的完整覆盖。

---

## 2. 适用角色与权限

权限模型采用 **ModuleKey × PermissionLevel × 角色** 三级结构。PermissionLevel 含义：0 = NONE（不可见）、1 = VIEW（只读）、2 = CREATE（可新建）、3 = EDIT（可编辑）、4 = APPROVE（可审批/关闭）、5 = ADMIN（完全控制）。

| ModuleKey | admin | manager | field_qe | planning_qe | supplier_qe | customer_qe | viewer |
|-----------|:-----:|:-------:|:--------:|:-----------:|:-----------:|:-----------:|:------:|
| fmea | 5 | 4 | 3 | 3 | 1 | 1 | 1 |
| planning | 5 | 4 | 1 | 3 | 1 | 0 | 1 |
| ppap | 5 | 4 | 0 | 3 | 3 | 0 | 1 |
| special_characteristic | 5 | 4 | 0 | 3 | 0 | 0 | 1 |

**关键操作与最低权限对照：**

| 操作 | 模块 | 所需 PermissionLevel |
|------|------|----------------------|
| 查看 FMEA/CP/APQP 列表与详情 | fmea / planning | VIEW (1) |
| 新建 FMEA | fmea | CREATE (2) |
| 编辑 FMEA 图谱 | fmea | EDIT (3) |
| 审批/归档 FMEA | fmea | APPROVE (4) |
| 新建/编辑控制计划 | planning | CREATE (2) / EDIT (3) |
| 审批控制计划 | planning | APPROVE (4) |
| 创建 APQP 项目、提交阶段门径 | planning | CREATE (2) |
| 审批/驳回 APQP 门径 | planning | APPROVE (4) |
| 取消 APQP 项目 | planning | ADMIN (5) |
| 查看 PPAP 提交 | ppap | VIEW (1) |
| 创建/编辑 PPAP 提交 | ppap | CREATE (2) / EDIT (3) |
| 审批/驳回 PPAP | ppap | APPROVE (4) |
| 下载对客 PPAP 资料包 | ppap | APPROVE (4) |
| 查看特殊特性 | special_characteristic | VIEW (1) |
| 创建/编辑特殊特性 | special_characteristic | EDIT (3) |
| 安全特性审批 | special_characteristic | APPROVE (4) |

---

## 3. FMEA

### 3.1 核心概念

OpenQMS 采用 AIAG-VDA FMEA 第一版（2019 版）方法论，支持 **DFMEA** 和 **PFMEA** 两种类型，使用图模型（Graph Model）存储失效分析数据。

#### 3.1.1 AIAG-VDA 七步法

| 步骤 | 名称 | 说明 |
|:----:|------|------|
| 1 | 范围定义 (Scope) | 定义分析范围、边界和职责 |
| 2 | 结构分析 (Structure Analysis) | 建立系统结构树 / 过程流程 |
| 3 | 功能分析 (Function Analysis) | 为每个结构元素定义功能 |
| 4 | 失效分析 (Failure Analysis) | 识别失效模式、失效影响和失效原因 |
| 5 | 风险分析 (Risk Analysis) | 评估严重度 S、频度 O、探测度 D |
| 6 | 优化 (Optimization) | 制定预防措施和探测措施 |
| 7 | 结果文档化 (Results Documentation) | 记录结论和改进措施 |

#### 3.1.2 图模型 (Graph Model)

FMEA 数据以 JSONB 图结构存储在 `graph_data` 字段中，格式为 `{ nodes: [...], edges: [...] }`。

**DFMEA 节点链：**
```
System → Subsystem → Component → Function → FailureMode → FailureEffect / FailureCause → Controls
```

**PFMEA 节点链：**
```
ProcessItem → ProcessStep → ProcessWorkElement → ProcessStepFunction / ProcessWorkElementFunction → FailureMode → FailureEffect / FailureCause → Controls
```

**边类型：**

| 边类型 | 含义 |
|--------|------|
| `HAS_PROCESS_STEP` | 过程步骤归属 |
| `FUNCTION_MAPPED_TO` | 功能映射 |
| `HAS_FAILURE_MODE` | 失效模式关联 |
| `EFFECT_OF` | 失效影响 |
| `CAUSE_OF` | 失效原因 |
| `PREVENTED_BY` | 预防措施 |
| `DETECTED_BY` | 探测措施 |
| `OPTIMIZED_BY` | 优化措施 |

前端 `fmeaTable.ts` 负责将图数据与 20+ 列电子表格视图之间的双向转换。

#### 3.1.3 风险评估：RPN 与 AP

系统同时支持两种风险评估指标：

- **RPN（风险顺序数）**：`RPN = S × O × D`，值域 1–1000
- **AP（Action Priority）**：依据 AIAG-VDA 附录 C 的 S×O×D 矩阵，结果为 H（高）、M（中）、L（低）

AP 优先级由后端 `compute_ap()` 函数计算，逻辑严格遵循 AIAG-VDA 手册附录 C1.5。

#### 3.1.4 特殊特性标记

FMEA 节点通过 `classification` 字段标记特殊特性：

- **CC（Critical Characteristic）**：关键特性
- **SC（Special Characteristic）**：重要特性
- 当节点的严重度 (severity) ≥ 9 时，系统自动将该 CC 节点标记为安全相关（`is_safety_suggested = true`）

### 3.2 操作流程

#### 3.2.1 创建 FMEA

1. 进入 FMEA 列表页 `/fmea`，点击「新建」
2. 填写基本信息：
   - **标题**：必填
   - **FMEA 类型**：DFMEA 或 PFMEA
   - **产品线**：默认 `DC-DC-100`
   - **关联 DFMEA**（仅 PFMEA 可选）
3. 系统自动生成文档编号（`PFMEA-2026-XXX` 或 `DFMEA-2026-XXX`）
4. 初始状态为 `draft`

> 也可在创建后通过列表页「进入向导」入口使用七步法生成向导（见 3.2.4）完成建模。

#### 3.2.2 编辑 FMEA 图谱

1. 在 FMEA 列表点击文档编号进入编辑页 `/fmea/:id`
2. 编辑器呈现为 20+ 列的电子表格视图，每行对应一条失效模式链
3. 所有节点操作（增/删/改）保存时提交整个 `graph_data`
4. 系统自动计算 RPN 和 AP

#### 3.2.3 审批与状态流转

FMEA 状态机定义如下：

```
draft ──→ in_review ──→ approved ──→ archived
  │           │             │
  │           ↓             ↓
  │        rework ←────────┘
  │           │
  ↓           ↓
archived    in_review
```

| 当前状态 | 允许的目标状态 | 所需权限 |
|----------|---------------|----------|
| draft | in_review, archived | EDIT (3) |
| in_review | approved, rework | APPROVE (4) 可审批到 approved；EDIT (3) 可打回 rework |
| approved | rework, archived | APPROVE (4) |
| rework | in_review | EDIT (3) |

> **审批限制**：仅 `admin` 和 `manager` 角色可将 FMEA 推进到 `approved` 状态。

#### 3.2.4 七步法生成向导

PFMEA 与 DFMEA 均提供引导式生成向导，将 AIAG-VDA 七步法分解为可逐步完成的交互流程，降低手工建模成本。

**PFMEA 向导**（`/fmea/pfmea-wizard/:id`）：

| 步骤 | 名称 | 内容 |
|:----:|------|------|
| 0 | 范围定义 | 5T 工具/趋势标签 + 时间区间 + 范围边界 |
| 1 | 结构分析 | `PFMEAWizardSidebar` 过程项 / 工序 / 作业元素树；结构树拖拽排序（`@dnd-kit`） |
| 2 | 功能分析 | `FunctionTreeEditor` 三级功能树 + `FUNCTION_MAPPED_TO` 边 + CC/SC 标记 |
| 3 | 失效分析 | 在 ProcessStepFunction 上构建 FE-FM-FC 失效链，4M 语境（人/机/料/法） |
| 4 | 风险分析 | `RiskTable`：severity 取层级 max、CC/SC 只读聚合、O/D 门禁；Step 4 上下文前置 |
| 5 | 优化 | AP=H 的失效模式自动生成推荐措施；PC/DC 创建前置 |
| 6 | 结果文档化 | 确认完成门禁（`usePfmeaWizardValidation`：4M/OP 门禁、3 级严重度、CC/SC 感知） |

向导内置级联删除（`wizardCascadeDelete`），删除共享控制/措施节点时会校验是否被其他行引用。

**DFMEA 向导** 增强：时间区间改用 `DatePicker.RangePicker`；5T 工具/趋势由 AI 推荐（`pfmea_tool` / `pfmea_trend` 触发器 + 4M 规则内容）；Step 3 AI 推荐（`SmartSuggestionDropdown` 接后端触发器）；Step 5 风险分析承载 Step 4 上下文与 PC/DC 创建前置；PC/DC AI 推荐；`ToolStructureGuide` 工具结构引导卡。

> **权限**：向导写入受 `fmea` 模块 `EDIT (3)` 权限约束；列表页仅对 `draft` 状态文档开放「进入向导」入口。

#### 3.2.5 删除 FMEA

仅 `draft` 与 `rework` 状态的 FMEA 文档可删除：

- 列表页（`FMEAListPage`）对上述状态显示删除按钮；其他状态不开放入口
- 后端状态守卫：非 `draft` / `rework` 返回 400「只能删除草稿或返工状态的FMEA」
- 删除前执行 `_null_out_fmea_references`：将 `control_plan`、`capa_eightd` 等关联记录的 FMEA 外键置空，避免外键约束导致的 `IntegrityError` → 500
- 删除操作写入审计日志

> **权限**：删除受 `fmea` 模块 `EDIT (3)` 权限约束；已审批 / 归档文档不可删除，需先退回 `rework`。

### 3.3 版本管理

FMEA 支持版本快照：每次审批通过时自动创建版本记录（`fmea_versions` 表），包含：

- **主版本号 + 次版本号**（如 1.0、1.1）
- **完整图谱快照**（`snapshot` JSONB）
- **SHA-256 哈希**（`sha256_hash`），用于完整性校验
- **变更摘要和类型**（`change_summary`, `change_type`）

**版本快照只读查看器**：编辑器顶部版本历史中可切换查看任一历史版本，进入只读模式（`viewingVersion` 状态，`FMEAVersionSnapshot` 组件），完整还原该版本图谱而不影响当前可编辑态。控制计划编辑器提供对等的 `CPVersionSnapshot` 只读查看器。

### 3.4 FMEA 与控制计划的关联

- 控制计划创建时可选择关联 FMEA（`fmea_ref_id`）
- 从用户明确选择的真实已批准 PFMEA 版本快照派生，不读当前返工图。每项特性一行：同一步骤 2 产品＋3 过程得到 5 条明细，非笛卡尔积。
- 结构节点通过 `HAS_FUNCTION` 挂功能，`Function.characteristics[]` 存储特性。步骤所属功能为 product，工作要素所属功能为 process。
- `step_no/process_name` 来自真实步骤；`equipment` 来自工作要素；名称、规范、特殊分类各来自对应特性，不把测量活动当作对象。

---

## 4. 控制计划

### 4.1 概述

控制计划（Control Plan）是 APQP Phase 3 的核心交付物，定义产品/过程的控制方法、规格、抽样和反应计划。

### 4.2 数据模型

控制计划由表头（`ControlPlan`）和行项（`ControlPlanItem`）组成：

**表头字段：**

| 字段 | 说明 |
|------|------|
| document_no | 文档编号，格式 `CP-2026-XXX` |
| title | 标题 |
| fmea_ref_id | 关联的 FMEA 文档 |
| source_fmea_version_id | 关联的 FMEA 版本快照 |
| phase | 阶段：`prototype`（样件）、`pre_launch`（试生产）、`production`（量产，默认） |
| part_no / part_name | 零件号/名称 |
| drawing_rev | 图纸版本 |
| org_factory | 责任工厂/组织 |
| core_group | 核心小组 |
| contact_info | 联系方式 |
| customer_requirements | 客户要求（JSONB） |
| status | 状态：`draft` / `approved` |
| version | 版本号 |
| lock_version | 乐观锁版本 |

**行项字段：**

| 字段 | 说明 |
|------|------|
| step_no | 过程编号 |
| process_name | 过程名称 |
| equipment | 设备 |
| product_characteristic | 产品特性 |
| process_characteristic | 过程特性 |
| special_class | 特殊特性分类（CC/SC） |
| specification_tolerance | 规格/公差 |
| evaluation_method | 评价方法 |
| sample_size / sample_frequency | 样本量/频次 |
| control_method | 控制方法 |
| reaction_plan | 反应计划 |
| source_fmea_node_id | 来源 FMEA 节点 ID |
| item_source | 来源标记（`fmea` 或 `manual`） |
| sop_ref | 作业指导书编号 |
| spc_chart_id | 关联 SPC 控制图 |
| gauge_id | 关联量具 |

### 4.3 从 PFMEA 导入

1. 草稿 CP 点击「从 PFMEA 导入」，选择 PFMEA 和 `change_type=approve` 的 v1.0+ 历史快照，再选择快照工序（`step_ids`）。
2. 生成只读预览；预览／确认绑定 `source_fmea_version_id`、`expected_lock_version`、`preview_digest`，确认发送 `selected_candidate_keys`。candidate_key 区分同来源的不同控制行，不能改发裸行 UUID。
3. 每项特性生成独立 CP 行；完整 source_characteristic_ref 是服务端只读元数据（文档／工序／功能／工作要素／特性 UUID／mapping_version／accepted_source_version_id）。普通编辑白名单不回写它。
4. 新版本批准后 durable CP outbox 提示 pending；显式预览／接受。409 使旧预览失效，不自动重试；部分接受仍 pending，再次确认须显式新预览。行 UUID 与手工方法／抽样／反应字段保持；未变行不虚增逐行接受版本，全部覆盖才推进文档 source_fmea_version_id。
5. 活动 CAPA 有效材料、执行／SC 引用、冲突和旧混合行受保守保护，不能自动删除或清除待办；此功能不新增已批准 CP 返工路径。

> **限制**：仅 PFMEA 类型文档可导入到控制计划；已审批的控制计划不可导入。

### 4.4 审批

控制计划的审批流程：

1. 状态从 `draft` → `approved`
2. 审批时系统自动执行**量具验证**：检查所有关联量具是否激活且在有效校准期内
3. 审批通过后自动创建版本快照（`control_plan_versions` 表）
4. 版本快照包含：
   - 表头快照（`header_snapshot`）
   - 行项快照（`items_snapshot`）
   - SHA-256 哈希（`sha256_hash`）
   - 关联的 FMEA 版本 ID（`source_fmea_version_id`）

> **审批权限**：仅 `admin` 和 `manager` 角色可审批控制计划。

### 4.5 CP 验证引擎

系统内置控制计划验证引擎（`CPValidationEngine`），支持自动和手动触发验证：

- **触发方式**：`manual`（手动）、`auto_on_save`（保存时自动）、`fmea_change`（FMEA 变更触发）
- **验证结果**：每条规则返回 error / warning / info 级别
- **验证记录**：存储在 `cp_validation_runs` 和 `cp_validation_findings` 表

验证运行状态：

| 状态 | 说明 |
|------|------|
| running | 验证进行中 |
| completed | 验证完成 |
| failed | 验证异常 |

---

## 5. APQP

### 5.1 概述

APQP（Advanced Product Quality Planning，产品质量先期策划）是 IATF 16949 标准要求的项目管理框架，用于确保新产品开发过程满足客户要求。

### 5.2 五阶段门径模型

| 阶段 | 名称 | 关键交付物 | 交付物检查 |
|:----:|------|-----------|-----------|
| 1 | 计划与确定项目 (Plan & Define) | 项目计划、目标设定 | 无强制检查 |
| 2 | 产品设计与开发 (Product Design & Development) | DFMEA | 需关联 DFMEA |
| 3 | 过程设计与开发 (Process Design & Development) | PFMEA、控制计划 | 需关联 PFMEA 和控制计划 |
| 4 | 产品与过程确认 (Product & Process Validation) | PPAP | 需关联 PPAP 提交 |
| 5 | 反馈评估与纠正措施 (Feedback & Corrective Action) | 项目总结 | 阶段 5 完成后项目标记为 completed |

> **交付物检查**：门径审批时，系统验证当前阶段是否已关联必要交付物。未满足条件时，审批将被拒绝。

### 5.3 数据模型

**APQPProject 主要字段：**

| 字段 | 说明 |
|------|------|
| project_code | 项目编号，格式 `APQP-2026-XXX` |
| project_name | 项目名称 |
| product_name | 产品名称 |
| product_line_code | 产品线编码 |
| customer_name | 客户名称 |
| target_sop_date | 目标 SOP 日期 |
| team_members | 团队成员（JSONB） |
| current_phase | 当前阶段（1-5） |
| phase_status | 阶段状态：`in_progress` / `pending_approval` / `completed` |
| project_status | 项目状态：`active` / `completed` / `cancelled` |
| dfmea_id / pfmea_id / control_plan_id / ppap_submission_id | 关联交付物 |

### 5.4 门径状态流转

```
in_progress ──submit_gate──→ pending_approval ──approve_gate──→ next phase (in_progress)
                                │
                                ├──reject_gate──→ in_progress
                                │
                                └──(phase 5 approve)──→ completed

任何阶段均可 cancel ──→ cancelled
```

| 动作 | 当前状态要求 | 目标状态 | 所需权限 |
|------|-------------|---------|----------|
| submit_gate | in_progress | pending_approval | CREATE (2) |
| approve_gate | pending_approval | 下一阶段 in_progress 或 completed | APPROVE (4) |
| reject_gate | pending_approval | in_progress | APPROVE (4) |
| cancel | 任意 | cancelled | ADMIN (5) |

### 5.5 门径历史

每个门径动作记录在 `gate_history` JSONB 字段中：

```json
{
  "phase": 2,
  "action": "approve",
  "user_id": "...",
  "user_name": "...",
  "comments": "DFMEA 已完成审批",
  "timestamp": "2026-06-13T08:30:00Z"
}
```

### 5.6 项目生命周期

```
创建项目 (active, phase 1) 
  → 完成阶段 1 → 提交门径 → 审批通过 → 进入阶段 2
    → 关联 DFMEA → 完成阶段 2 → 提交门径 → 审批通过 → 进入阶段 3
      → 关联 PFMEA + 控制计划 → 完成阶段 3 → 提交门径 → 审批通过 → 进入阶段 4
        → 关联 PPAP → 完成阶段 4 → 提交门径 → 审批通过 → 进入阶段 5
          → 完成阶段 5 → 提交门径 → 审批通过 → 项目 completed
```

---

## 6. PPAP

### 6.1 概述

PPAP（Production Part Approval Process，生产件批准程序）是汽车行业供应商向客户证明生产过程能力的标准流程。OpenQMS 实现 PPAP Level 1–5 提交管理，覆盖 AIAG 规定的 18 项提交要素。

### 6.2 PPAP 提交等级

| 等级 | 说明 | 适用场景 |
|:----:|------|---------|
| 1 | 仅提交保证书 (PSW) | 客户指定 |
| 2 | 提交保证书 + 样品 | 客户指定 |
| 3 | 提交保证书 + 样品 + 完整数据 | 新零件首次提交（默认） |
| 4 | 提交保证书 + 完整数据（不送样） | 设计变更 |
| 5 | 不提交，仅保留在制造现场 | 客户书面授权 |

### 6.3 18 项提交要素

| 序号 | 要素名称 | 英文名称 |
|:----:|---------|---------|
| 1 | 设计记录 | Design Records |
| 2 | 工程变更文件 | Authorized Engineering Change Documents |
| 3 | 客户工程批准 | Customer Engineering Approval |
| 4 | 设计 FMEA | Design FMEA |
| 5 | 过程流程图 | Process Flow Diagrams |
| 6 | 过程 FMEA | Process FMEA |
| 7 | 控制计划 | Control Plan |
| 8 | 测量系统分析 | Measurement System Analysis |
| 9 | 尺寸结果 | Dimensional Results |
| 10 | 材料/性能试验结果 | Material / Performance Test Results |
| 11 | 初始过程研究 | Initial Process Studies |
| 12 | 合格实验室文件 | Qualified Laboratory Documentation |
| 13 | 外观批准报告 | Appearance Approval Report |
| 14 | 样件 | Sample Production Parts |
| 15 | 检具 | Checking Aids |
| 16 | 客户特殊要求 | Customer-Specific Requirements |
| 17 | 零件提交保证书 | Part Submission Warrant — PSW |
| 18 | 散装材料要求检查表 | Bulk Material Requirements Checklist |

每项要素记录是否必填、审查状态、参考链接和备注。对客提交还逐项记录随包提交或留存备查、证据来源版本和上传附件。

### 6.4 PPAP 状态生命周期

```
draft ──submit──→ under_review ──approve──→ approved
                      │
                      └──reject──→ rejected ──resubmit──→ under_review
```

| 动作 | 当前状态 | 目标状态 | 所需权限 | 附加条件 |
|------|---------|---------|----------|---------|
| submit | draft | under_review | CREATE (2) | 自动设置 submission_date |
| approve | under_review | approved | APPROVE (4) | 所有必填要素必须已 approved |
| reject | under_review | rejected | APPROVE (4) | 必须填写驳回原因 |
| resubmit | rejected | under_review | CREATE (2) | revision 自增 +1 |

### 6.5 数据模型

**SupplierPPAPSubmission 主要字段：**

| 字段 | 说明 |
|------|------|
| ppap_no | PPAP 编号，格式 `PPAP-2026-XXX` |
| supplier_id | 供应商 ID |
| part_no / part_name | 零件号/名称 |
| submission_level | 提交等级（1-5） |
| submission_date | 提交日期 |
| status | 状态：draft / under_review / approved / rejected |
| revision | 修订版本号 |
| rejection_reason | 驳回原因 |
| customer_name | 客户名称 |
| product_line_code | 产品线编码 |

> **审批规则**：审批时系统自动检查所有 `required=True` 的要素是否全部 `approved`，未满足时拒绝审批。

### 6.6 下载对客资料包

新建对客提交时填写产品线、客户、图纸版本、试生产批次和客户要求版本。在要素里确认随包提交或留存备查，为随包提交的每项上传实际文件并填写来源版本。上传或替换附件后须重新确认该项。修订后，随包附件须对应新的提交版本。

通过内审后，具有 PPAP 审批权限且有对应厂线访问权限的人员可在详情页下载 ZIP。打开 `manifest.md` 可以核对零件、厂线、客户、试产批次、等级和逐项来源版本。ZIP 只含标记提交的材料及其实际附件，必须包含当前版本已评审的 PSW。历史单据缺少版本、分类或文件时，下载会提示对应缺口。每份附件上限 10 MiB，整个包的附件上限 50 MiB。

下载接口为 `GET /api/ppap/{id}/customer-package?revision=1`，其中 `revision` 使用页面当前版本。下载后，客户提交与客户决定继续按各自的凭证记录。

### 6.7 证据链接与容量

参考链接支持站内 `/controlled/`、`/evidence/`、`/pv42/` 下的文件。外部证据站点须在后端 `PPAP_EVIDENCE_ALLOWED_ORIGINS` 和前端构建变量 `VITE_PPAP_EVIDENCE_ALLOWED_ORIGINS` 中配置相同的 HTTPS 来源，以逗号分隔，不含路径和末尾斜杠。默认禁用外部链接。历史不安全链接会隐藏，原记录保留，须更正后重新评审。

| 计量范围 | 文件数 | 容量（MiB） |
| --- | ---: | ---: |
| 同一 PPAP 的全部版本 | 100 | 100 |
| 上传人 | 250 | 250 |
| 工厂 | 500 | 500 |
| 租户 | 1,000 | 1,000 |
| 全库预留总额 | 64,000 | 64,000 |

草稿和历史版本都计入容量。旧附件没有上传人记录时计入单据创建人名下。全库按固定份额分配给公共库和最早登记的 63 个租户，暂停的租户保留份额。增加租户前需核查旧数据、预留容量和数据库日志及备份空间。超出份额的新租户无法上传。替换附件仅计新文件占用量，每次成功写入均计入滚动一小时的限额，个人为 120 次和 500 MiB，租户为 2,000 MiB。超限会拒绝写入并记入服务日志，不自动删除质量记录。

### 6.8 附件安全检查

允许 UTF-8 纯文本（`.txt`、`text/plain`）、Markdown（`.md`、`text/markdown`）及采用传统交叉引用表的 PDF（`.pdf`、`application/pdf`）。文件名、媒体类型和内容必须匹配。请将带脚本、加密、内嵌文件或对象流的 PDF 重新导出为静态文件。每份证据不超过 10 MiB。

上传文件只在请求内存中暂存，格式检查和 ClamAV 扫描均通过后才写入数据库，同时记录 SHA-256 摘要。下载、材料评审、送审、批准、登记对客提交和导出时都重新扫描所用附件。旧文件没有原始摘要时，根据文件名核对格式并现场扫描。发现异常、文件被改动或扫描器不可用时，相应操作会被阻止。可在可编辑版本中替换异常附件，历史版本保留原记录。

后端须配置 `AGENT_TASK_ATTACHMENT_CLAMAV_HOST` 和 `AGENT_TASK_ATTACHMENT_CLAMAV_PORT`（默认 3310），单文件扫描超时由 `AGENT_TASK_ATTACHMENT_SCAN_TIMEOUT_SECONDS` 设置。请使用私有网络内具备最新病毒库的 ClamAV，并确保守护进程支持 INSTREAM 和 10 MiB 文件。此检查独立于 Agent 附件功能开关。

每个后端进程在读取上传文件或证据内容前限制请求。每人、每租户、每进程同时最多处理 1、2、3 个需扫描的 PPAP 请求，滚动 60 秒内最多分别受理 100、240、480 次，受理后失败也计数。每人每分钟下载单份证据、导出资料包、上传、材料评审和需扫描的状态流转分别限 10、4、30、60、12 次。个人并发超限或请求过频返回 429，租户或进程并发已满、扫描繁忙返回 503。请按响应头 `Retry-After` 指示的秒数等待后重试。

每版最多检查 19 份证据。PPAP 和 Agent 各自最多有 2 项已进入扫描队列（含正在处理的任务），按文件先后顺序逐一处理，排队最多 1 秒。限额在进程重启后重置，增加进程或副本会叠加容量。扩容前请为每个进程分配独立扫描器，或统一调度共享扫描器。

---

## 7. 特殊特性

### 7.1 概述

特殊特性管理模块负责识别、分类和追溯 CC（Critical Characteristic，关键特性）和 SC（Special Characteristic，重要特性），确保从 FMEA 到控制计划到 MSA 的完整覆盖。

查看控制计划与特殊特性的同步状态，需同时有策划、特殊特性的查看权限。有关联 FMEA 时还需有 FMEA 查看权限，且两份文件须属于同一获授权工厂和产品线。安全特性提交通知的已读回执作为独立记录保存，保留原始审计内容。

手工创建和 PLM 确认特殊特性时，绑定来源需要 FMEA 查看权限。来源文档必须与特性属于同一工厂、同一产品线，文档类型须匹配，节点须唯一存在。手工创建无来源的特性可以留空文档和节点。

删除特殊特性只删除该条记录并留存审计。需要取消源分类时，由获授权的人员在 FMEA 编辑流程中操作。若保留源分类，以后从 FMEA 同步可能重新生成该特性。

从 FMEA 提取特性须同时具备特殊特性创建权限和 FMEA 查看权限。向控制计划同步还须具备策划编辑权限，仅有策划创建权限不能修改草稿。可同步的旧版草稿行发生实际变化时，控制计划的编辑版本递增一次，并记录修改人、行号和前后分类。受保护的安全特性和正式版本来源仍走原有复核或版本同步流程。

特殊特性列表、详情、矩阵和追溯按当前授权显示关联信息。FMEA、策划、SPC 和 MSA 的查看权限分别生效。无法读取上游 FMEA 或控制计划时，追溯中也不会展示通过这些单据关联的下游控制图。无 MSA 查看权限时隐藏量具和研究结果，缓存状态显示为待确认。

### 7.2 特殊特性类型

| 类型 | 缩写 | 说明 |
|------|:----:|------|
| 关键特性 | CC | 影响产品安全/法规符合性的特性 |
| 重要特性 | SC | 影响产品功能/质量但非安全相关的特性 |

### 7.3 特殊特性识别方式

1. **从 FMEA 同步**：新结构化来源只按 `characteristics[].classification` 的显式 CC/SC 提取，kind、规范和单位独立；未分类或 [] 不按功能分类／严重度自动升级。仅没有集合的 legacy 图继续兼容原节点 classification／severity 建议规则，该兼容不是新来源的通用识别政策。
2. **手动创建**：在特殊特性列表页直接创建

#### 7.3.1 FMEA 同步逻辑

系统 `sync_from_fmea` 对新结构化来源按 FMEA 文档＋特性 UUID 提取，kind、classification、specification 独立。显式数组（含 []）优先，未分类不按功能分类或严重度升级；缺失数组仍按兼容规则读取旧图，不批量迁移。改名保留身份，不按同名自动建立 DFMEA 父特性。

submitted／approved 安全 SC 的材料、身份、来源绑定及审批状态不被自动改写／删除；源变化只提示复核。新来源 CP 自动入口只读精确追溯并引导正式版本同步，不覆盖批准 CP 或人工内容。追溯按完整 source_ref＋RequestScope 派生全部匹配行，而非最后一个 cp_item_id；无实际 SPC／量具／同范围 MSA 研究结果就显示缺失，不以缓存 PASS 冒充证据。

手工创建先取得特性 ID 再写审计。上述自动同步保护仅覆盖同步过程，手工更新和删除的安全审批保护仍需单独核验。

### 7.4 安全特性审批流程

当 `is_safety_suggested = true` 或 `is_safety_related = true` 时，需经过安全审批：

```
pending ──submitted──→ submitted ──approved──→ approved ──(重新评估)──→ pending
                          │
                          └──rejected──→ rejected ──(重新提交)──→ submitted
```

| 状态 | 说明 | 可执行操作 |
|------|------|-----------|
| pending | 待提交 | 提交审批 (submit) |
| submitted | 已提交 | 审批通过 (approve) 或驳回 (reject) |
| approved | 已批准 | 变更后回到 pending 重新评估 |
| rejected | 已驳回 | 重新提交 (submit) |

> **安全特性审批权限**：仅 `admin` 和 `manager` 角色可审批安全特性。

安全特性附加字段：

| 字段 | 说明 |
|------|------|
| is_safety_related | 是否安全特性 |
| is_safety_suggested | 系统是否建议标记为安全特性（severity ≥ 9 的 CC） |
| safety_approval_status | 安全审批状态 |
| safety_regulation_ref | 法规依据 |
| safety_verification_method | 验证方法 |
| safety_approval_comment | 审批意见 |

### 7.5 覆盖率矩阵

覆盖率矩阵页面（`/special-characteristics/matrix`）展示特殊特性在 FMEA、控制计划、MSA 各环节的覆盖情况：

- **行**：每条特殊特性
- **列**：FMEA 节点、控制计划行项、MSA 研究
- **标记**：已覆盖 ✓ / 未覆盖 ✗

覆盖率检查逻辑：
- 特性是否关联了 FMEA 节点（`source_fmea_id` + `source_node_id`）
- 特性是否关联了控制计划行项（`cp_item_id`）
- 特性是否关联了 MSA 研究（`msa_study_id`）及其状态

### 7.6 追溯性视图

追溯性页面（`/special-characteristics/traceability`）提供从 FMEA → 特殊特性 → 控制计划 → MSA 的端到端追溯链：

```
DFMEA 失效模式节点
  └→ 特殊特性 (SC/CC)
      └→ 控制计划行项 (ControlPlanItem)
          └→ MSA 研究 (GRG/Linearity/Stability)
```

追溯性视图支持：
- 按产品线筛选
- 按特性类型（CC/SC）筛选
- 仅查看安全相关特性
- 仅查看待审批的安全特性

### 7.7 特殊特性编码规则

系统自动生成编码，格式：`SC-{年份}-{序号}`，例如 `SC-2026-001`。

### 7.8 FMEA→控制计划联动

特殊特性在 FMEA 和控制计划之间的联动通过以下机制实现：

1. **FMEA 标记**：新来源为 `characteristics[].classification`，旧 Function.classification 仅兼容
2. **同步到特殊特性**：通过「从 FMEA 同步」功能自动创建/更新 `SpecialCharacteristic` 记录
3. **控制计划导入**：通过「从 PFMEA 导入」功能，控制计划行项的 `special_class` 字段自动携带 对应特性项的分类标记
4. **手动关联**：可在特殊特性详情页手动关联控制计划行项（`cp_item_id`）

---

## 8. 常见问题

### 8.1 FMEA

**Q: FMEA 审批后被退回修改，版本号会变吗？**

A: 审批通过时自动创建版本快照（如 1.0）。退回到 rework 状态后再提交审批，审批通过时会创建新的批准主版本快照（如 2.0）。版本历史可在详情页查看。

**Q: 已审批的 FMEA 可以编辑吗？**

A: 已审批（approved）的 FMEA 不能直接编辑，需要先将状态退回到 rework，编辑完成后再走审批流程。

**Q: DFMEA 和 PFMEA 可以关联吗？**

A: PFMEA 创建时可以选择关联的 DFMEA 文档。新来源不会按同名自动建立特殊特性父子关系，已有显式父关系保留。

**Q: AP 值如何计算？**

A: 系统严格按照 AIAG-VDA FMEA 手册附录 C1.5 的 S×O×D 矩阵计算 Action Priority。S=9-10 时优先级更高，S=1-3 时即使 O 和 D 较高，AP 也不超过 M。具体对照表见 FMEA 编辑器中的 AP 查询功能。

### 8.2 控制计划

**Q: 控制计划只有 draft 和 approved 两个状态吗？**

A: 是的。控制计划当前仅支持 `draft` 和 `approved` 两个状态。审批通过后不可再编辑，如需修改需要创建新版本。

**Q: 从 PFMEA 导入后能手动修改行项吗？**

A: 可以。导入生成的行项标记 `item_source = "fmea"`，但仍然可以手动修改。也可手动添加新行项（`item_source = "manual"`）。

**Q: 审批控制计划时量具验证失败怎么办？**

A: 审批前系统自动检查所有关联量具的状态。如果量具未激活或不在有效校准期内，审批将被拒绝。需要先更新量具校准信息或移除无效量具关联。

**Q: 控制计划版本和 FMEA 版本如何关联？**

A: 文档 source_fmea_version_id 表示全覆盖同步跟踪；逐行 source_characteristic_ref.accepted_source_version_id 表示该行实际接受的批准快照，部分同步时不能用文档字段替代各行基线。

### 8.3 APQP

**Q: 门径审批时提示"需要关联 DFMEA"怎么办？**

A: 阶段 2 的门径审批要求 `dfmea_id` 不为空。请在项目编辑页面关联一个状态为 approved 的 DFMEA 文档后再提交审批。

**Q: 可以跳过某个阶段吗？**

A: 不可以。APQP 门径模型要求严格按顺序推进：1 → 2 → 3 → 4 → 5。只有当前阶段审批通过后才能进入下一阶段。

**Q: 已取消的 APQP 项目可以恢复吗？**

A: 目前不支持恢复。取消操作（cancel）是最终状态，仅管理员可执行。建议在取消前确认。

**Q: APQP 项目编号格式是什么？**

A: 系统自动生成，格式为 `APQP-2026-XXX`，其中年份取当前年份，序号自增。

### 8.4 PPAP

**Q: PPAP 审批时提示"存在未批准的必填元素"怎么办？**

A: PPAP 审批要求所有 `required=True` 的要素状态为 `approved`。请逐项审查并审批各要素后再提交 PPAP 整体审批。

**Q: 被驳回的 PPAP 可以重新提交吗？**

A: 可以。驳回状态（rejected）的 PPAP 执行 resubmit 操作后回到 under_review 状态，同时 revision（修订版本号）自动 +1。

**Q: 提交等级如何选择？**

A: 提交等级由客户要求决定。Level 3 是最常见的默认等级（新零件首次提交），Level 1 适用于客户仅要求 PSW 的场景，Level 5 适用于客户书面授权不提交的场景。

**Q: PPAP 编号格式是什么？**

A: 系统自动生成，格式为 `PPAP-2026-XXX`。

### 8.5 特殊特性

**Q: severity ≥ 9 的节点标记为安全特性后可以取消吗？**

A: 安全特性（`is_safety_related = true`）不能通过 FMEA 同步自动取消。如果 FMEA 中节点严重度降级（从 ≥9 降至 <9），系统会记录审计日志警告，但不会自动移除安全标记，需人工评估。

**Q: 特殊特性的覆盖率矩阵中"未覆盖"意味着什么？**

A: 表示该特殊特性尚未关联到控制计划行项或 MSA 研究。IATF 16949 要求所有特殊特性必须有对应的控制方法和验证手段，覆盖率矩阵帮助识别缺失环节。

**Q: 从 FMEA 同步会覆盖手动创建的特殊特性吗？**

A: 不会。同步功能只更新从同一 FMEA 节点来源的已有记录，不会覆盖手动创建的记录。如果 FMEA 中某节点被移除，普通特性会被自动删除，但安全相关特性会被保留并记录警告。

**Q: PFMEA 同步的特殊特性为什么会自动关联 DFMEA 特性？**

A: 新结构化来源不按同名自动建立 parent_sc_id；同名不是设计继承证据。已有显式父关系保持，需业务确认真实设计来源。

---

> **文档路径**：`/docs/modules/planning.md`
## 结构化特性兼容与验收（2026-11-03）

Function.characteristics 缺失/null 保留旧自由文本参考提示，不自动转换；显式 [] 是确认无特性，不回退旧字段。每项含稳定 UUID、kind、name、specification、unit、可选 classification、reference、related_product_characteristic_ids。PFMEA 工作要素过程只能关联同工序产品；DFMEA System/Subsystem/Component 真实所属的共享 Process*Function 一律 product。kind 与 CC/SC 独立，不自动赋特殊分类。名称空白反馈必填、持久名称非空；改名不换 ID。

标准 CP 栏目、分组及结构边枚举不变。未新增 CP Excel/PDF/打印格式；手册／CSR 转换缺口见 [验收基线](../development/characteristic-correction-acceptance.md)。R005 规范缺失及 R006 legacy 双对象只作 warning，不新增审批门禁。本次专项不等于全 AI／PPAP／CSR／scanner／live Neo4j 认证。

### Task11 r1 单位与晚到通知补充

CP 的现有“产品/过程/规格/公差”列呈现对象 specification＋unit，明确单位恰好一次；已经带单位的文字不重复加，None/空白不能被单位补成准则，不自动转换量值。unit-only 变更与明确清空也进入批准快照的同源 import/sync/stale 投影。新自动 SC 使用同一小格式化函数，受审安全材料只提示复核，不自动改写；手工入口遗留缺陷不在此修复。

CP worker 不再把已完整处理的同一或更新批准基线重新标 pending。它按 scope→CP parent 顺序互斥，等待后 fresh-row 重读，核对来源/工厂/hash、实际逐行基线与完整覆盖；仅文档指针不够证明完成。部分／未知／真正更新仍保守 needs-update，worker 只通知不改业务字段；此前的直接两阶段／待实现说法是历史，不是当前事实。


### 最终评审纠偏（2026-11-07）

- 首次从批准快照仅导入部分特性时，在同一事务持久化 `sync_pending=true`；即使批准事件早于新 CP 且已交付，刷新仍可进入正式同步预览。未导入特性不写逐行 accepted baseline，完整覆盖后才清除 pending。
- 正式同步中的可应用、无保护/冲突删除候选默认不勾选，但允许用户明确选择后确认；受保护或不适用候选仍禁用。关闭或更换预览上下文会清除本地 busy，旧请求完成不更新新 drawer；旧写入可能已提交，必须重新预览，不表示回滚。
- 删除功能/结构子树时，先提示仍存过程特性受影响的关联，再确认清理仅指向被删产品特性 UUID 的引用；共享失效/控制节点继续按存活行保护。产品 SC、过程 CC 均合法，相关结构化集合聚合遵循 CC 优先于 SC，不按 kind 丢弃分类；缺失/null 与显式 [] 的兼容权威性不变。
- DC-DC 草稿示例 CP 的 `source_fmea_node_id` 与 ref.step_id 同为结构工序 `ps_1`，function_id 分别保留 `psf_1` / `wef_1`，accepted source 仍为 null，不伪造审批。SC 自动来源复核使用与抽取相同的规范＋单位投影（规范空时回退 reference），不扩大手工安全特性 API 范围。
- 常规 pytest 临时 schema fixtures 使用显式 `TEST_DATABASE_URL` 的隔离 `qms_test`，不套用浏览器实例授权规则；专用浏览器仍严格要求双 URL 同一 `127.0.0.1:55432/qms_test`。常规 Playwright discovery 排除 opt-in characteristic spec；专用配置与授权不变。


### 历史来源选择与尚未处理的新批准（2026-11-08）

允许从历史真实批准快照导入/同步；所选版本及逐行实际accepted_source_version_id均如实保留。完成所选历史版本不等于完成当前来源义务：首次导入、正式同步和零候选ACK，在现有scope＋CP/FMEA parent锁内同时检查同源/同工厂最高真实批准版本（批准major、hash/归属、完整accepted coverage；有歧义保守pending）。存在尚未完整接受的新批准时，sync_pending保持true，即使该批准通知早已交付；用户明确预览/完成当前批准目标后可清除，不永久pending、不禁止历史选择、不使用mutable graph冒充批准。

本次剩余验收脚本修正仅静态/pure/mock/syntax验证：部分导入只选候选表并显式关闭剩余提示；无失效行的工作要素功能通过实际向导编辑；未完成draft先走合法向导完成再进主编辑器删除。既有运行时写入/worker拒绝仍有效，本轮不启动或补跑浏览器门禁。
