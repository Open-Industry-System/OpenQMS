# OpenQMS 开发约定

适用于在本仓库工作的开发者与编码 Agent。OpenQMS 是面向制造业的质量管理平台，后端使用 Python/FastAPI/SQLAlchemy，前端使用 React/TypeScript/Ant Design，业务数据使用 PostgreSQL。具体依赖版本以项目配置为准。

## 架构与维护入口

- 当前架构：[docs/architecture.md](docs/architecture.md)。
- 目标架构：[模块化业务与 AI 插件设计](docs/superpowers/specs/2026-09-22-modular-qms-agent-architecture-design.md)。区分已确认、建议与待定；目标设计不代表已实现，也不授权全仓重构。
- 开发与文档维护遵循 [架构与决策维护约定](docs/development/architecture-maintenance.md)；按本次任务读取相关模块与决策，避免加载全部历史。

## 工作原则

- 实现前明确关键假设；影响范围或设计存在实质歧义时先澄清，简单修正直接推进。
- 将用户的行动请求视为在所述范围内执行工作的授权，持续完成实现、必要验证和交接；不要停在确认能力、提出计划或询问是否继续。
- 沿用本次会话已确认的授权和偏好。需要用户决策时，先完成不依赖该决策的工作，准备具体、可审阅的结果；等待答复期间继续其他独立工作。
- 使用满足需求的最小方案，避免未请求的功能、一次性抽象和无依据的扩展点。
- 只修改任务所需内容，遵循现有风格；清理本次改动造成的无用代码，不顺手重构无关模块。
- 声称完成前运行与改动相称的验证，报告结果；无法验证时明确说明原因。
- 保留用户已有改动，不把其他任务的文件混入提交。

## 技能与执行方式

以下约定参考 [GPT-6 Agent 最佳实践](https://developers.openai.com/api/docs/guides/latest-model?model=gpt-6-astra#prompting-best-practices)，应用于本仓库的开发协作。

- 在遵守当前会话更高优先级指令的前提下，用户的明确指令、已确认授权和本文件优先于 skill 指南；按实际相关性选择技能，技能流程不额外扩大任务范围或新增审批门槛。
- 设计、计划与审查按复杂度和影响面展开。简单修正不强制比较多个方案、另写设计文档或逐节批准；已有明确方案时直接推进已授权的实施。
- 根据隔离需要选择当前工作区或 worktree，沿用已知偏好；技能中的示例命令不构成安装依赖、提交、合并、推送或部署的授权。
- 如果技能确实导致请求确认、暂停、未完成工作或偏离用户意图，指出并链接实际读取的 `SKILL.md`，引用相关原文并说明如何适用，区分明确要求与自己的解释。

## 沟通与协作

- 默认使用清晰、简洁的中文，先说明结果，再给必要依据、验证和限制。用熟悉的词和具体动词，避免套话、无关对比和过度格式化；列表用于确实并列或有顺序的信息。
- 持续工作时同步有意义的发现、决定和剩余问题。用户在工作中补充要求时，将其纳入当前任务；只有明确取消或不兼容的新目标才替换原任务。
- 独立任务在能节省时间或提高质量时使用子 Agent 并行处理；明确职责和文件归属，有依赖或共享写入的步骤按顺序执行。主 Agent 负责整合并核对结果，消息使用可读的文字和间距。
- 结构查询遵循 CodeGraph 约定，不重复委派已有索引能够直接回答的探索；按需审查有实质内容的改动，避免机械地对每个小步骤重复审查。

## 开工与交接

- 开始实现前查看 [PROGRESS.md](PROGRESS.md) 和 [关键决策](docs/DECISIONS.md)，识别相关进度、阻塞及已接受或否定的方案；本次用户任务优先，不自动执行历史“下一步”。
- 代码改动先确认相关检查的基线，完成后执行对应检查；完整一致性检查使用 `make check`。纯文档修改检查内容、链接与差异即可。
- 业务代码改动必须实跑受影响模块的门禁测试，以已确认的门禁场景作为验收依据。涉及跨模块流程时，同时运行发起模块和受影响模块的相关门禁。按改动范围选择后端、前端和浏览器层，交付时报告实际结果和既有失败。 [模块门禁运行说明](docs/e2e.md#模块门禁)
- 业务规则变化时，同步更新对应的门禁文档和可执行用例。既有单元、迁移和专项回归继续验证各自覆盖的技术行为。
- 测试应验证有意义的行为及失败分支；低影响、可逆且测试只会复述实现的改动无需新增测试，不把 TDD 作为所有任务的固定门槛。
- 共享测试站的业务验收复用登录页的 `viewer`、`demo-engineer` 和 `demo-manager`，禁止按模块、步骤或 PR 另建验收账号。新场景扩展合成数据，受控操作沿用浏览器授权和角色权限。改动测试位初始化或账号配置时运行 [账号复用门禁](backend/tests/account_access_gates/test_shared_demo_accounts.py)。
- 相关检查通过且改动未再变化后，继续完成交付；仅在新改动、失败或未解决疑虑出现时扩大或重复验证。区分已有基线失败与本次回归，无法验证的部分明确记录。
- 成对声明 R6 报告聊天的 PR 必须通过[共享测试部署门禁](deploy/r6-preview/README.md#部署门禁)。授权只来自受信宿主。核验当前版本、Linux 执行器、D4/D5 模型与来源、工程师公网对话后才能发布验收入口。自动探测保留空白报告和最后的人工签收。
- 任务改变项目进度时，同步更新 `PROGRESS.md` 的相关条目与下一步；交接给出验证证据和剩余限制。
- 按本次授权提交相关改动，避免无条件提交整个工作区。

## 常用命令

在仓库根目录运行，命令细节以 [Makefile](Makefile) 为准：

| 目的 | 命令 |
|---|---|
| 启动开发服务 | `docker compose up` |
| 后端测试 | `make check-backend` |
| 模块门禁验收 | `make check-module-gates MODULE=<模块>` |
| 查看门禁模块和测试层 | `make list-module-gates` |
| Agent 完整产品门禁 | `make check-module-gates MODULE=agent` |
| CAPA / 8D 模块门禁 | `make check-module-gates MODULE=capa-8d` |
| 前端类型检查 | `make check-frontend-tsc` |
| 前端构建 | `make check-frontend-build` |
| 后端测试＋前端类型检查与构建 | `make check` |
| 前端开发服务 | `cd frontend && npm run dev` |
| E2E 验证 | `make e2e` |

后端检查需要 PostgreSQL，使用独立测试数据库；不要指向业务或生产数据库。E2E 不包含在 `make check` 中，配置见 [E2E 指南](docs/e2e.md)。数据库迁移、演示数据初始化和删除数据卷的重置命令只在明确需要的环境中执行。

## 业务与代码边界

- `backend/app/api/` 保持薄层：解析请求、调用业务服务、转换响应与异常。
- `backend/app/services/` 承担业务规则、状态流转和业务审计；页面与 AI 工具共用业务能力。
- `models/` 定义 ORM，`schemas/` 定义请求与响应，`state_machines/` 维护业务状态转换。
- 服务层沿用既有异常约定（如 `ValueError`），由 API 映射为适当响应；列表沿用 `{ items, total, page, page_size }`。
- 前端 API 调用、页面、共享组件、状态和业务类型各归其位；遵循现有中文 UI 和单据编号约定。
- 不通过通用更新或直接数据库写入绕过状态机、审批与证据要求。目标目录结构按设计逐步落实，不因读到文档就全仓搬迁。

## 后端 Agent 执行框架

- 新增或修改后端 Agent 工作流时，统一复用 [Pi Agent Core 入口](backend/pi-agent/agent.mjs)，由 Pi 驱动推理回合、工具执行和等待续接。禁止另写执行循环或在 Pi 不可用时回退到自研框架。
- OpenQMS 负责模型出口、凭据、身份与完整来源校验、业务写入和审计。不得向 Pi 进程传递密钥、运行令牌或业务正文。D4/D5 建议仍须员工确认后才能写入正式报告。
- 常驻助手由后端按[当前权限与页面状态](docs/permissions.md#ai-助手)限定工具，Pi 可直接回答或组合调用获准工具。知识检索单独授权，报告操作由员工发起。涉及助手和 8D 的跨模块改动同时验证 `agent` 与 `capa-8d`，区分合成模型回归和真实模型验收。
- 维护 8D 页面时保留 [8D-07 浏览器门禁](frontend/e2e/specs/m1-core/capa-8d-gates.spec.ts)。验证区正常轮询不闪烁，撤权后清除证据。不要靠停掉轮询、忽略控制台错误或开放已关闭的任务和预览接口通过检查。
- 新模块复用[统一结果交付](backend/app/services/agent/delivery.py)。Pi 停止、消息签收或模型自述都不能证明已保存。工具回执须对应业务记录，未保存时明确返回说明、待补充、无结果或失败，并覆盖[跨模块门禁](docs/user-stories/US-E2E-08-quality-agent/quality-agent-human-gates.md)。
- 受管任务的纯进度查询须复核当前权限，不得等待推理持有的写锁。敏感问题和结果单独鉴权。长推理、撤权和自动展示按 [AG-26](docs/user-stories/US-E2E-08-quality-agent/quality-agent-human-gates.md#ag-26-长推理进度与撤权) 验收。
- 修改执行链时，用真实 Pi 进程验证正常执行、撤权停止和 Pi 不可用时零模型调用。参见[项目笔记](NOTE.md)和 [ADR-0021](docs/DECISIONS.md#adr-0021--后端-agent-统一使用-pi-agent-core)。

## 权限、审计与数据同步

- 生产和测试环境默认允许已授权任务通过受保护的模型服务调用 AI，使用对应环境已有额度，无需逐次询问。保留业务权限、数据范围、沙箱、版本核验、租约和额度限制。上游密钥只由受信中继读取，不写入应用配置、仓库、前端、日志、评论或交付内容。

- 后端使用 `RequestScope` 解析请求作用域，并沿用 `core/factory_scope.py` 的访问检查；确保租户、工厂和产品线边界。
- 前端 `ProtectedRoute`、菜单过滤和 `usePermission` 负责呈现，后端独立校验权限；矩阵见 [权限参考](docs/permissions.md)。
- 业务写操作在服务层记录 `AuditLog`，保留操作者和业务对象的可追溯关系。
- 嵌入同步通过 `enqueue_embedding()` 入队，必须在对应 `await db.commit()` 之前调用，使业务写入与 outbox 保持事务一致。

## FMEA 修改注意事项

- FMEA 使用 JSONB `graph_data` 保存节点与边；图读取和投影职责见 [graph/README.md](backend/app/graph/README.md)。
- 修改图结构需同步考虑 `frontend/src/utils/fmeaTable.ts` 的图与表格双向转换，以及 DFMEA/PFMEA 的不同结构链。
- 删除表格行时，仅删除没有被其他行引用的共享控制或措施节点。
- 一个失效模式可以有多个后果，表格按原因与后果组合展开；修改时保持关联语义。
- AP 计算遵循已有 AIAG-VDA 查表规则，前端入口为 `frontend/src/utils/fmea.ts`；保持前后端计算口径一致。

## 文档与验收同步

- 修改 `backend/app/`、`frontend/src/`、Compose 或 Dockerfile 后，检查相关架构、模块 README 和使用文档是否需要同步。
- 当前 CI 的 `docs-check` 认可 `docs/**`、`AGENTS.md`、根或模块 `README.md`；更新文档应与代码改动相关。确实不需更新文档时，按 PR 流程使用 `docs-not-needed` 标签并在描述中解释。
- `verify-*` skill 是 `docs/user-stories/` 对应用户故事的派生走查剧本；运行前核对故事版本和日期。
- 用户故事变更后，同步检查对应 `.claude/skills/verify-*/SKILL.md`（或实际安装位置）的步骤与版本声明；版本不符时先同步再走查，不能把旧剧本结果当作新版本验收。
