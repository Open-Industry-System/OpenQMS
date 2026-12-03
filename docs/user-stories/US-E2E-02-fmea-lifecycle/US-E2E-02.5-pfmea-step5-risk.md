# 子故事 US-E2E-02.5：PFMEA Step5 风险分析

**状态**: 定稿 v4（2026-12-01），明确三类失效影响的适用性与送审规则
**所属 epic**: US-E2E-02（README.md v3）
**关联 skill**: `verify-fmea-lifecycle-pfmea-step5-risk`
**前置**: 02.4（Step4 失效链已就绪）
**AIAG-VDA 引用**: `Reference/FMEA.md` §3.5（过程 FMEA 步骤五：风险分析）
**AI_REQUIRED**: true（PC/DC 措施推荐）

## 故事

**作为** 前期策划质量工程师，**我想** 在向导 Step5 评分：三段式严重度 S（本厂 severity_plant / 客户 severity_customer / 终端用户 severity_user，取适用评分中的最大值）+ 频度 O（FailureCause.occurrence）+ 探测度 D（DetectionControl.detection），系统自动查 AIAG-VDA AP 表得出 AP（H/M/L），并维护 CC/SC 特殊特性，
**以便** 量化每个失效链的风险等级，识别高优先级项，为优化（Step6）提供排序依据。

## 背景 / 前置条件

- Step4 失效链已落库（FE/FC/PC/DC 节点就绪）。

## 主流程

1. `planning_qe` 在 Step5 为每行评分：
   - FE 按本厂、发运至工厂和终端用户分别记录影响。适用且已知的影响按 1–10 的整数评分。
   - FC 频度 O：`occurrence`（1-10）
   - DC 探测度 D：`detection`（1-10）
2. 系统自动查 AIAG-VDA AP 表得出 AP（**查表结果，非 S×O×D 乘积**；`utils/fmea.ts calculateAP` 查 AP 表）。
3. CC/SC 写入函数节点 `classification`（PFMEA 专有列）。
4. PC/DC 措施可触发 AI 推荐（`prevention_control`/`detection_control` trigger）。
5. 保存草稿。
6. 推进到 Step6。

## 业务规则 / 验收标准

### 结构完整性
- 适用且已知的影响要记录评分和依据。确实无影响或不适用的类别记录判定及理由。
- 综合 S 取适用评分中的最大值。影响待核实可以保存草稿。送审时若仍有影响待核实，提示缺失的影响类别及补充依据的方向并拦截。 [PFMEA 门禁 PF-05](pfmea-human-gates.md)
- AP 为 S/O/D 组合的**查表结果**（1000 种组合查 AIAG-VDA AP 表，非乘积映射；`utils/fmea.ts` 的 `calculateAP`）。
- CC/SC 写入 `ProcessStepFunction`/`ProcessWorkElementFunction.classification`（PFMEA 专有，DFMEA 无）。

### AI 推荐知识库查询契约（AI_REQUIRED=true）
触发 `prevention_control`/`detection_control` 推荐时，后端必须查询 3 个 required_retrievers（graph/semantic_search/lessons_learned），通过 `source_executions[]` 可观测；`context_execution.current_product_structure` 组装产品结构；`generation_execution.llm` 生成（同 02.4）。

- **E2E 健康环境断言**：健康环境（有 embedding + LLM 凭证）中，3 required_retrievers 必须为 `success | empty`；`unavailable | error` → FAILED。
- **缺口处理**：现状仅接图(keyword)+context+LLM，**RAG/lessons 未接入** → 验收标 `FAILED`。

### 审计与落库
- Step5 保存写 AuditLog（`action="UPDATE"`，Outbox `fmea.updated`）。
- AI 采纳写 `ADOPT_RECOMMENDATION`。

## 验收契约（字段级）

| 项 | PFMEA 定义 |
|---|---|
| 落库实体 | `FailureEffect`（更新 severity_*）、`FailureCause`（更新 occurrence）、`DetectionControl`（更新 detection） |
| 关键字段 | FE 三类影响的判定、评分和依据，综合 S 为适用评分最大值，FC.occurrence，DC.detection，AP 查表结果 |
| 边类型 | 无新增（更新现有节点） |
| AI 触发器 | `prevention_control`、`detection_control` |
| AI 必查来源 | 3 required_retrievers（graph/semantic_search/lessons_learned）+ context_execution + generation_execution（缺任一→FAILED；#2/#3 当前未接入→FAILED） |
| 状态枚举 | FMEAState 不变（DRAFT） |
| 审计事件 | AuditLog `action="UPDATE"`（Outbox `fmea.updated`）、`action="ADOPT_RECOMMENDATION"` |
| E2E seed 前置 | 02.4 失效链 |
| 通过条件 | 三类影响各有明确判定，适用且已知的影响有有效评分及依据 + AP 查表正确 + CC/SC 写 classification + AI 查全 3 required_retrievers（source_executions 可观测）+ 采纳留痕 + 审计 |
| 失败条件（FAILED） | 适用且已知的影响缺有效评分或依据，待核实影响被放行送审，无影响或不适用缺理由，AP 查表结果错误；CC/SC 写错字段；AI 未查 #2/#3（或健康环境下为 unavailable/error）；未审计 |
| 阻塞条件（BLOCKED） | 无 LLM 凭证（AI_REQUIRED=true） |

## 不在本子故事范围

- Step6 优化（RecommendedAction，见 02.6）。
- AP 表的逐格校验（现有 `utils/fmea.ts`，本子故事只验计算触发）。

## 后续

- 高 AP 行驱动 Step6 优化行动。
