# 决策日志 (Architecture Decision Records)

本文档记录 OpenQMS 关键设计决策、做出决策时的背景以及随之带来的影响。
仅记录会**长期约束**代码或团队的决策；可逆的实现细节、临时 hack 不进入此文件。

## 格式约定

每条决策使用轻量 ADR 格式：

- **编号**：`ADR-NNNN`，单调递增，落定后不再复用
- **日期**：决策落定日 (`YYYY-MM-DD`)
- **状态**：`Accepted` / `Superseded by ADR-XXXX` / `Deprecated`
- **背景**：当时的问题、约束、备选方案
- **决策**：选择了什么，**没**选什么
- **影响**：对代码、运维、团队的正负面后果

新决策追加在文件末尾。**已落定的决策不要原地改写**——若被推翻，新增一条 ADR 并把旧条目状态改为 `Superseded by ADR-XXXX`。

---

## ADR-0001 — 主键统一使用 Python 端生成的 UUID v4

- **日期**：2025-08-15
- **状态**：Accepted
- **背景**：多工厂、多租户场景下需要跨库去重、离线生成 ID、避免自增 ID 暴露业务量级。备选：PG `bigserial`、PG 端 `gen_random_uuid()`、Python 端 `uuid4()`。
- **决策**：所有业务表主键统一为 `UUID v4`，由 Python 端 (`uuid.uuid4()`) 生成；ORM 层定义 `default=uuid.uuid4`，DB 列类型为 `UUID(as_uuid=True)`。
- **影响**：
  - ✅ 跨工厂/租户 ID 不冲突，便于未来集团合并、外部系统对接
  - ✅ Service 层能在 `flush` 前拿到 ID，方便组装关联对象
  - ⚠️ 索引体积大于 `bigint`；分页/排序时不要按主键排序，统一用 `created_at DESC`
  - ⚠️ Alembic 迁移文件必须显式声明 `UUID(as_uuid=True)`，否则 PG 会回落到 `VARCHAR(36)`

## ADR-0002 — FMEA 用 JSONB 图模型，不做关系表拆分

- **日期**：2025-09-10
- **状态**：Accepted
- **背景**：AIAG-VDA 7 步法 PFMEA/DFMEA 节点关系是动态图（System→Subsystem→…→FailureMode→Effect/Cause→Controls），节点种类多且常新增。备选：完全关系化（≥ 12 张关联表）、文档型（MongoDB）、JSONB 图。
- **决策**：`fmea_documents.graph_data` JSONB 列存 `{nodes: [...], edges: [...]}`，节点/边类型用枚举字符串约束；前端 `fmeaTable.ts` 双向转换为 20+ 列的电子表格行。
- **影响**：
  - ✅ 节点类型增删不需要 schema 迁移；DFMEA/PFMEA 共用同一份代码
  - ✅ 整图一次性读写，无 N+1
  - ⚠️ 跨 FMEA 查询（"这个零件出现在哪些 FMEA 中？"）必须 `jsonb_array_elements()`，不能走索引——为此引入了 Neo4j + JSONB 双 Repository（见 ADR-0010）
  - ⚠️ 共享节点（控制措施、行动）的删除必须做引用计数：`fmeaTable.ts` 行删除时检查"是否还有其他行引用"，否则会误删
  - ⚠️ Dashboard RPN 聚合用原始 SQL + `jsonb_array_elements()`（见 ADR-0007）

## ADR-0003 — 多工厂数据隔离用 `factory_id` 行级过滤，不用 schema-per-tenant（同一部署内）

- **日期**：2025-10-02
- **状态**：Accepted（SaaS 多租户层另见 ADR-0012）
- **背景**：客户内部多工厂部署需要让"工厂 A 的工程师看不到工厂 B 的数据"，但同一份代码、同一个 DB。备选：每工厂独立 schema、每工厂独立 DB、行级 `factory_id`。
- **决策**：所有业务表带 `factory_id NOT NULL`；`core/factory_scope.py` 提供 `check_factory_access(entity, scope)`；`core/deps.py` 的 `RequestScope` 在每个请求注入"用户可见工厂集合"。Users 表 `factory_id` 允许 NULL，表示集团管理员。
- **影响**：
  - ✅ 部署/迁移简单，跨工厂报表/集团审计无需联邦查询
  - ✅ 行级权限与 RBAC 解耦：角色管"能做什么"，scope 管"能看哪些行"
  - ⚠️ **每个新模块的 Service 方法都必须显式调 `check_factory_access`**——漏掉就是越权漏洞，CI 没法静态检查
  - ⚠️ 跨工厂统计接口（Group Admin Dashboard）要单独标注豁免，否则会被 scope 过滤成空

## ADR-0004 — Service 层手写 AuditLog，不用 SQLAlchemy event hook 自动审计

- **日期**：2025-10-18
- **状态**：Accepted
- **背景**：合规（IATF 16949 / ISO 9001）要求所有质量记录可追溯。备选：SQLAlchemy `event.listens_for(Session, "after_flush")` 自动审计、AOP 装饰器、Service 层手动写入。
- **决策**：所有 CRUD 在 Service 方法里**手工**创建 `AuditLog` 行，字段含 `actor_id / module / action / entity_id / before / after / reason`。
- **影响**：
  - ✅ 业务上下文显式（"为什么改"，自动 hook 拿不到）；可写入业务字段，比如 8D 阶段、FMEA 修订号
  - ✅ 测试可断言"调一次 update → 写一条 audit"，事件钩子很难测
  - ⚠️ **新 Service 方法漏写 AuditLog 是最常见 bug**——code review checklist 必查
  - ⚠️ `enqueue_embedding()` 必须在 `await db.commit()` **之前**调用，否则 outbox 行会丢（与 audit 同 transaction）

## ADR-0005 — JWT HS256 + 120 min 过期，不用 OAuth2 第三方/refresh token

- **日期**：2025-09-25
- **状态**：Superseded by ADR-0014
- **背景**：内部部署为主，没有第三方 IdP；用户接受 2 小时后重新登录。备选：JWT RS256（需要密钥分发）、Session + Redis、OAuth2 + refresh token。
- **决策**：HS256 单 secret，`SECRET_KEY` 环境变量；token `sub=user_id`，120 min `exp`；前端 `ProtectedRoute` 本地校验过期；过期则 axios 拦截器清 token → `/login`。无 refresh token。
- **影响**：
  - ✅ 实现简单，无后端 session 存储
  - ⚠️ 无主动登出/撤销机制——修改密码后旧 token 仍可用最长 2 小时
  - ⚠️ `SECRET_KEY` 必须在部署/测试两侧一致；测试用 `SECRET_KEY=test-secret-key`
  - ⚠️ 登录无速率限制（见 `PROGRESS.md` Known Gaps），后续需引入

## ADR-0006 — 权限矩阵 = 7 角色 × 25 模块 × 5 级，不做 ACL/策略引擎

- **日期**：2025-10-12
- **状态**：Accepted
- **背景**：质量管理领域职责清晰（admin / manager / quality_engineer / viewer + group_admin / supplier_manager / customer_manager），不需要任意主体-对象-动作的策略系统。备选：Casbin、OPA、内置 RBAC 矩阵。
- **决策**：`role_definitions` × `permissions` 表存矩阵；`core/permissions.py` 定义 `Module` / `PermissionLevel` 枚举；API 层用 `require_permission(Module.X, PermissionLevel.Y)` 装饰；前端 `usePermission` hook 镜像逻辑用于菜单过滤。状态机审批权限（FMEA 审批、8D D7/D8 closure）在 Service 层硬编码 role check，不进矩阵。
- **影响**：
  - ✅ 矩阵可视化、易审计；新角色只需在 seed 里追加
  - ✅ 前后端权限一致性靠同一个 `Module` 枚举常量（前端从 `types/index.ts` 镜像）
  - ⚠️ 业务级"只能审批同工厂"等横切规则不在矩阵里，散落在 Service——引入 `core/factory_scope.py` 收口（见 ADR-0003）
  - ⚠️ 完整矩阵见 `docs/permissions.md`，修改时**必须**同步更新该文档

## ADR-0007 — Dashboard 聚合用原始 SQL + JSONB 函数，不用 ORM

- **日期**：2025-11-04
- **状态**：Accepted
- **背景**：Dashboard 要把 FMEA `graph_data` JSONB 里的所有 FailureMode 节点摊平统计 RPN，SQLAlchemy ORM 无法表达。备选：ORM relation hack、应用层 Python 聚合、原始 SQL `text()`。
- **决策**：`services/dashboard_service.py` 用 `db.execute(text(...))`，配合 `jsonb_array_elements(graph_data->'nodes')` 摊平后 `GROUP BY`、`AVG`、`COUNT`。SQL 字符串中所有用户输入走绑定参数 (`:name`)。
- **影响**：
  - ✅ 单查询完成，避免拉 1000 个 FMEA 文档到 Python
  - ⚠️ SQL 与 PG 绑定，跨 DB 不可移植——可接受
  - ⚠️ JSONB 路径变化（节点 schema 改字段名）会让 dashboard 静默返回 0；schema 演进时需同步检查这里

## ADR-0008 — 前端只用 Zustand 管 auth + product line + factory，业务数据用 `useState`

- **日期**：2025-09-30
- **状态**：Accepted
- **背景**：React 18 + Vite + Ant Design 已成型，需要决定状态管理方案。备选：Redux Toolkit、Zustand 全局、纯 `useState` + props。
- **决策**：Zustand 只承载跨页全局：`useAuthStore`、`useProductLineStore`、`useFactoryStore`。每个页面的列表/筛选/表单状态用本地 `useState`；分页数据按 `PaginatedResponse<T>` 泛型规范返回。
- **影响**：
  - ✅ 学习成本低，页面文件自包含
  - ✅ 无 selector 重渲染玄学
  - ⚠️ 跨页缓存（"刷新列表后跳详情再回来"）丢失——可接受
  - ⚠️ 未引入 React Query / SWR：所有 axios 调用手写 loading/error，重复样板较多

## ADR-0009 — FMEA 编辑器不引入第三方表格库，自建 Ant `Input`+`Select` 电子表格

- **日期**：2025-10-22
- **状态**：Accepted
- **背景**：20+ 列、单元格类型差异大（下拉、级联、长文本、数字）、行间数据相互联动（S/O/D → AP 自动查表）。备选：AG Grid、Handsontable、ant-table-edit、原生表格。
- **决策**：用 Ant Design `Input`、`Select`、`InputNumber` 组合手写表格；`utils/fmea.ts` 提供 AIAG-VDA Action Priority 查表；`utils/fmeaTable.ts` 处理 JSONB graph ↔ 行模型双向转换。
- **影响**：
  - ✅ 无授权费 / bundle 增量；与现有 Ant Design 样式天然一致
  - ✅ 完全可控（行 fanout 按 cause × effect、多 Effect、共享节点引用计数都自定义）
  - ⚠️ 性能上限：单文档 > 500 行会卡，目前未触发
  - ⚠️ 复制粘贴 / 多选 / 撤销 等 spreadsheet 习惯功能要自己实现

## ADR-0010 — 知识图谱用 Neo4j + JSONB 双 Repository，不是迁移到 Neo4j

- **日期**：2025-12-08
- **状态**：Accepted
- **背景**：跨 FMEA 检索（相似失效模式、变更影响 BFS）在 PG JSONB 上不可索引，但完全迁移 Neo4j 会丢掉事务和 Alembic 迁移。备选：纯 PG + 物化视图、纯 Neo4j、双源同步。
- **决策**：PG JSONB 是**真源** (source of truth)；FMEA 保存时异步同步到 Neo4j（`graph/` 模块）；查询时按场景路由——CRUD 走 JSONB Repository、相似/BFS 走 Neo4j Repository。Neo4j 数据丢失时可从 PG 重建。
- **影响**：
  - ✅ 事务/审计仍在 PG，Neo4j 故障不影响主流程
  - ✅ 推荐/影响分析可享受图遍历性能
  - ⚠️ 双写一致性：依赖 outbox + 重试，未做强校验脚本
  - ⚠️ 部署多一个服务（docker-compose 已含）

**2026-12-13 隔离验证补充**　[单存储模式](deployment.md#postgresql-单存储模式)以 `postgres` 显式关闭图投影。保留原 `jsonb` 模式，避免已有 PostgreSQL 读取环境升级后静默停止维护 Neo4j。FMEA 审计、版本、控制计划与嵌入事件不受影响。单库运行期间的改动不会进入图同步队列，恢复 Neo4j 读取前须停写重建并核对数据。尚未切换生产默认配置。

## ADR-0011 — Agent 框架不用 pydantic-ai，自研轻量 harness 直接调 openai/anthropic SDK

- **日期**：2026-06-15
- **状态**：Accepted
- **背景**：P0 AI Agent Base 需要工具调用 + HITL 审批 + 三层记忆 + guardrails。pydantic-ai 是首选，但其依赖 pydantic ≥ 2.10，而项目锁定 pydantic 2.9.2（FastAPI 0.115 + 大量已写 schema 不能升）。备选：升级 pydantic 全栈、用 LangChain、自研 harness。
- **决策**：在 `app/agent/` 自研 harness——三态网关 (5-tuple 白名单) + HITL 审批 + 3 层 memory + guardrails，工具调用直接走 openai/anthropic 官方 SDK。
- **影响**：
  - ✅ 不破坏 pydantic 2.9.2 锁定
  - ✅ 6 张 `agent_*` 表 + 82 单测，行为可控
  - ⚠️ 自己维护工具调用 loop；多工具并发、anthropic `tool_result` shaping 是 P2 follow-up
  - ⚠️ 详细 root cause 见 memory `ai-driven-qms-p0-agent-base.md`

## ADR-0012 — SaaS 多租户用 schema-per-tenant + JWT 域隔离，不在 row 上再加 `tenant_id`

- **日期**：2026-01-20
- **状态**：Accepted
- **背景**：SaaS 客户要求"我的数据物理隔离"，但同一份代码服务多客户。备选：所有表加 `tenant_id`（在 `factory_id` 之上再叠一层）、schema-per-tenant、DB-per-tenant。
- **决策**：每租户独立 PG schema（`tenant_xxx`）；JWT 域名 (`acme.openqms.com`) 路由到对应 schema；schema 内沿用 ADR-0003 的 `factory_id` 行级隔离。新租户通过模板 schema clone。
- **影响**：
  - ✅ 物理隔离合规友好；导出/迁移单租户只需 `pg_dump --schema`
  - ✅ 现有业务代码无需再加 `tenant_id`
  - ⚠️ Alembic 迁移需对每个 schema 跑一遍——封装在部署脚本
  - ⚠️ 跨租户集团报表不可行（设计上即如此）

## ADR-0013 — Alembic 迁移手写，不用 autogenerate

- **日期**：2025-08-20
- **状态**：Accepted
- **背景**：autogenerate 对 JSONB、enum、约束改名、复合索引识别不稳定，且生产数据迁移常需自定义 SQL（数据回填、分批 UPDATE）。备选：纯 autogenerate、autogenerate + 手工校对、纯手写。
- **决策**：所有迁移文件**手写** `op.create_table / op.add_column / op.execute(...)`；命名 `NNNN_<动词>_<对象>.py`，复杂数据迁移在 `upgrade()` 里用 `op.execute(text(...))`。
- **影响**：
  - ✅ 数据迁移和 schema 迁移在同一文件，回滚明确
  - ✅ JSONB 字段、check constraint 行为可控
  - ⚠️ 编号偶发冲突（多分支并行开发时）——`PROGRESS.md` Known Gaps 已标注，需规范
  - ⚠️ 新开发者上手成本略高，参考已有迁移文件模仿

## ADR-0014 — 每浏览器会话使用哈希存储、轮换且可撤销的 Refresh Token

- **日期**：2026-09-14
- **状态**：Accepted
- **背景**：ADR-0005 的单一 120 分钟 access JWT 无法在过期时无感续期，也无法隔离多个浏览器登录或检测 refresh credential 重放。系统仍不引入第三方 OAuth2/IdP，需要在保留 HS256 access JWT 的同时增加最小、可审计的服务端会话安全状态。
- **决策**：
  - 每次浏览器登录创建独立 refresh session；JWT 中的稳定 `sid` 标识会话，每次签发生成新的随机 `jti`。数据库仅保存完整 Refresh Token 的 `SHA-256` hash，不保存明文。
  - 刷新时对 `(sid, user_id)` 的**精确行锁**执行校验与轮换；旧 hash 在一次成功轮换后立即失效，旧 Token replay 重放一律拒绝。刷新期限按成功使用滚动，是 inactivity-based 不活跃期限，而不是固定登录总时长。
  - 不含 `sid` 的 legacy Refresh Token 只允许一次升级：在用户行锁内核对旧值、清除旧列并签发新的 session token，之后不能再次升级或重放。
  - 前端对同一时刻的 `401` 合并刷新，并只在新旧 access JWT 属于同一 identity 时重放原请求；跨标签页同步最新 generation，清空旧身份派生状态，再通过 `/auth/me` 安全恢复用户、权限与工厂/产品线范围。
  - 密码重置会撤销该用户全部 refresh sessions；已经签发的无状态 access JWT 仍可能继续有效至原 120 分钟过期。通过 token-version 或 denylist 立即撤销 access JWT 的方案延期，未在本决策中实现。
  - `user_refresh_sessions` 行是认证安全状态，不是质量/业务 CRUD 记录，因此轮换不写入业务 `AuditLog`。登录成功与失败继续写入 `LoginAuditLog`；管理员密码重置本身仍按用户变更写业务审计。
- **影响**：
  - ✅ 用户在持续使用期间可自动续期，同时不同浏览器会话互不覆盖
  - ✅ 数据库泄露时不直接暴露可用 refresh credential；精确行锁与 hash 轮换提供一次性使用/replay 防护
  - ✅ 跨标签页竞争不会把旧用户请求重放到新登录身份
  - ⚠️ 密码重置不是 access JWT 的即时撤销；最高仍有 120 分钟窗口，运维与管理员界面必须明确该边界
  - ⚠️ Refresh rotation 属于高频认证安全状态，故意不复制到合规业务 `AuditLog`；安全监控应使用认证日志与异常指标

## ADR-0015 — Oracle 实例作为公开可写演示环境，特权账号显式公开

- **日期**：2026-09-18
- **状态**：Superseded by ADR-0016
- **背景**：原上线方案只公开 Viewer，要求轮换 `admin`、`engineer`、`manager`、`groupadmin` 密码。实例所有者改为让访客体验真实权限，明确选择保留这四个共享演示账号及其完整写入/管理能力，并在登录页显示凭据。
- **决策**：
  - 域名在 Namecheap BasicDNS 配置 `qms` A 记录直指 Oracle 公网 IP，由 Caddy 终止 HTTPS；不迁移到 Cloudflare 代理。公网 SSH 22 暂按实例所有者选择保留，Tailscale 仍用于管理。
  - 默认构建仍只允许 Viewer 只读演示；额外四账号必须通过可选 `VITE_PUBLIC_DEMO_ADDITIONAL_ACCOUNTS` 的完整 JSON 显式启用，构建时嵌入浏览器 bundle，正常 `/login` 才展示五账号及共享可写警告。点击只填表、不自动登录；后端 RBAC 不降权。
  - 这些凭据是有意公开的演示值，不得复用员工密码。此实例不得录入真实数据或真实 LLM/Embedding/API 密钥；其他正式生产环境仍应轮换全部特权密码并禁用额外演示构建输入。
- **影响**：
  - ✅ 访客可体验 Viewer、工程师、经理及管理员功能；当前 Viewer 仍保持只读。
  - ⚠️ `admin` 与 `groupadmin` 拥有真实管理员权限，任意访客可修改账号密码、权限和共享数据；演示数据不具备完整性保证，也没有自动重置。静态页面展示的密码可能被访客更改后失效：恢复原公开值无需重新构建；若改为另一公开值，必须更新构建输入并重新发布。
  - ⚠️ PostgreSQL 备份目前仅同机；公开可写环境不适合承载任何客户、员工或合规数据。禁用演示构建时必须清空所有 `VITE_PUBLIC_DEMO_*` 凭据输入，不能只隐藏 UI。

## ADR-0016 — 公开演示仅保留无用户修改权限的三个账号

- **日期**：2026-09-19
- **状态**：Accepted（Supersedes ADR-0015）
- **背景**：ADR-0015 计划公开 `admin` 与 `groupadmin`，但两者都是 `admin` 角色，可通过 `user_mgmt` 修改其他账号密码与权限。实例所有者随后明确要求管理员账号不公开，以防访客改动其他账号。
- **决策**：公开登录页只展示 `Viewer`（账号 `viewer`）、`engineer` 和 `manager`；`admin`、`groupadmin` 保持私密，也不得写入 `VITE_PUBLIC_DEMO_ADDITIONAL_ACCOUNTS`。其中 `engineer` 的 `user_mgmt` 为 0，`manager` 仅为 VIEW=1，均不能修改用户或密码。可选 JSON 必须恰好包含 `engineer` 与 `manager`，否则前端 fail closed。
- **影响**：
  - ✅ 访客仍可体验只读、质量工程师和经理审批流程，且不能进入用户修改接口。
  - ✅ `admin` 当前默认密码返回 401 不再阻塞三账号页面发布，也无需为公开展示恢复。
  - ⚠️ `engineer` 与 `manager` 仍可修改大量共享质量数据；演示数据没有自动重置，仍不得录入真实数据或真实 API 密钥。
  - ⚠️ 这是账号展示约束，不替代后端 RBAC；每次发布仍需回归验证公开账号的 `user_mgmt` 权限和对 `/api/auth/users/{id}` 的 403 边界。

## ADR-0017 — R6 正式根因与措施保留完整来源及版本化更正

- **日期**：2026-11-15
- **状态**：Accepted（产品已确认；源码实现与确定性验证完成，隔离环境真实 C9 与同报告 C10 已通过）
- **背景**：新 Agent 流程接替 D4/D5 推荐时，受限内容不能经普通正文、旧模型出口或部署回退扩大可见范围；R5 尚无受限正式措施更正入口。
- **决策正文**：[R6 规格 §9 用户已确认的产品决定](superpowers/specs/2026-11-15-r6-d4-d5-entry-switch-design.md#9-用户已确认的产品决定)，四项决定及其员工入口、更正历史、审核与回退合同以该规格为准，不在索引重复维护。
- **替代方案**：不采用手工改写解除限制、单一主来源证明代表全部来源、仅人工联系即可替代正式更正交付、恢复旧推荐入口救急。
- **影响**：完整来源保护、受限 D5 正式更正、双版本兼容验收和旧写入排空均成为切换硬条件；保留安全手工维护，增加读取与版本兼容成本。执行拆分见 [R6 实施计划](superpowers/plans/2026-11-15-r6-d4-d5-entry-switch.md)。
- **重新评估条件**：另行批准降敏、扩展证明类型或改变终态纠错政策时新增决策，不覆盖历史结论。

---

## 何时写新 ADR

下列任一即写：

1. 选了一项会**长期约束**代码走向的技术或模式（库、协议、数据模型）
2. **拒绝**了一个看起来合理的方案（"为什么不用 X" 的预防性记录）
3. 因外部约束（合规、性能、依赖锁定）让代码偏离常规做法

下列**不**写：

- 单文件实现细节、bug 修复、变量改名
- 临时绕过（应该写 `# TODO` 或 `PROGRESS.md`）
- 单模块内部选择，对其他模块无影响

---

> 历史背景：本文件 2026-06-30 创建，前 13 条 ADR 是对项目已有决策的**回溯整理**，日期取自最相关的代码合入日。之后的决策按落定日实时记录。


## ADR-0018 — R6 来源交付绑定持久更新代际，旧缺失事实不回填

- **日期**：2026-11-16
- **状态**：Accepted（技术契约已复审；实现与运行验收分开记录）
- **背景**：FMEA 原节点 HMAC 在 A→B→A 后恢复，部分合法图写入未递增业务 lock_version；仅内存绑定或时间戳无法在重启后可靠拒绝旧交付。原 R5 证明和来源字段必须保持兼容。
- **决策**：决定正文见 [R6 规格 §3.2](superpowers/specs/2026-11-15-r6-d4-d5-entry-switch-design.md#32-d4-新契约)。追加持久来源捕获代际，数据库保证图/范围版本不倒退；R6 签名同时绑定节点指纹与代际。原 R5 完整覆盖证明及历史 receipt 不改写，缺代际的旧事实不推断为当前事实；有权历史读取与当前交付新鲜度分别处理。
- **影响**：需要配对追加迁移及所有正常 FMEA 写入的 ABA 回归；采用文档代际，非目标节点的编辑也可能使当前绑定失效。旧来源可追溯，但不足以支持新交付时回到手工 D5。部署回退继续使用识别此保护的兼容构建，不拆迁移。若将来设计来源重验证/降敏，另立决定，不以刷新版本清除来源限制。执行证据见 [R6 台账](development/r6-entry-switch.md)。

## ADR-0019 — 受限 CAPA 采用本地手工门禁并明确不执行传播

- **日期**：2026-11-16
- **状态**：Accepted（用户已确认；核心、正常页面及确定性验证通过，真实主链与同份兼容均已通过）
- **背景**：完整来源保护使既有强制模型分析、经验提取和结案传播安全拒绝，不能据此伪造门禁成功或扩大跨模块可见性。
- **决策正文**：[R6 规格 §12](superpowers/specs/2026-11-15-r6-d4-d5-entry-switch-design.md#12-受限报告本地结案方案用户已确认)。保留该节为决定正文；原 ADR-0017 四项决定不变。
- **替代方案**：不采用等待 R7 才允许所有受限报告结案，也不采用跳过文档审核、放宽延期/豁免、伪造自动处理成功或后台补发。
- **影响**：新增独立 Task 6B，本地人工预防、人工影响分析及审批前明确传播不执行成为完整主链和双版本验收前置。完整来源限制、正常审批与终态冻结继续适用；来源感知跨模块传播留 R7。实现及证据见 [R6 计划](superpowers/plans/2026-11-15-r6-d4-d5-entry-switch.md) 和 [台账](development/r6-entry-switch.md)。

## ADR-0020 — D4 验证记录单调保留已知来源限制

- **日期**：2026-11-16
- **状态**：Accepted（技术契约不变；源码及确定性验证已完成，真实主链与同份兼容均已通过；精确证据见[R6台账](development/r6-entry-switch.md)）
- **背景**：正常验证来源引用清空/替换会保留原正文，只按当前引用授权可在撤销原来源后泄漏正文；现有清空/替换业务合同需保留。
- **决策正文**：[R6 规格 §3.2](superpowers/specs/2026-11-15-r6-d4-d5-entry-switch-design.md#32-d4-新契约)的验证来源限制技术补齐，以及 [Task 5](superpowers/plans/2026-11-15-r6-d4-d5-entry-switch.md#task-5员工-d4-确认验证分离与来源详情旧采纳历史批-b)。verification 同行JSONB与DB约束记录实际已知ACL限制，读取/更新/审核/导出全集合保护；旧历史不回填为证明。
- **替代方案**：不采用仅在编辑当刻查旧引用、禁止原引用清空/替换，也不增加需要处理存活marker/FK删除合同的独立sidecar。
- **影响**：追加public/tenant 019迁移，兼容回退须识别新marker；完整审核源锁/版本与所有真实正文消费者同步适配。验证与正式Root来源、证明及员工确认仍是不同事实，R7来源感知传播不提前实现。

## ADR-0021 — 后端 Agent 统一使用 Pi Agent Core

- **日期**：2026-12-12
- **状态**：Accepted（用户确认技术选型，待共享站和真实模型验收）
- **背景**：受管 D4/D5 与通用 Agent 会话曾分别在 Python 中循环调用模型和工具。两条链路的授权、来源与写入要求仍须在 OpenQMS 内独立执行。
- **决策**：两条标准入口均使用 [Pi Agent Core](https://github.com/earendil-works/pi/tree/main/packages/agent) 驱动模型回合和工具执行。OpenQMS 用自定义模型适配器接入已授权的模型，保留受控出口、业务工具、消息和审计。普通知识检索继续单独提供。Pi 故障时停止该轮，不回退到自写循环。
- **影响**：后端增加 Node 运行依赖。每轮独立进程只接收不含正文的工具调用编号和状态。上线前按新工件重新登记受控部署，复核两种操作系统的运行边界和员工操作。见 [运行时说明](../backend/app/services/agent_runtime/README.md#pi-agent-core)。

## ADR-0022 — Agent 执行与结果交付

- 2026-12-17 已接受，延续 [ADR-0021](#adr-0021--后端-agent-统一使用-pi-agent-core) 的执行边界。
- Pi 正常结束时，模型可能只说明证据缺口。过去丢弃这段答复后，员工只能看到空列表，无法判断是否需要补充资料。
- [公共执行层](../backend/app/services/agent/delivery.py)区分回答、建议、等待补充、无结果和失败。平台凭同一运行的业务保存记录确认建议。受限说明由任务侧按当前授权交付，业务写入仍须员工确认。
- 按问题措辞强迫保存会在依据不足时产生误导。只保留进程内答复会在重启后丢失结果。采用[受限记录与来源复核](../backend/app/services/agent_runtime/task_delivery.py)会增加读取检查，来源失效后停止交付。
- 新模块若需多人共享说明或在同一任务交付多种独立产物，重新评估授权与结果结构，保留[结果门禁](../backend/tests/quality_agent_gates/test_pi_delivery.py)。
