# 架构概览

> 2026-12-23 更新。正式初始化默认禁用演示账号，升级注意事项见[部署说明](deployment.md#13-公开演示账号与独立-vite)。[SPC 外部采集](modules/spc-msa.md)沿用登录身份、SPC 编辑权限和工厂、产品线范围。[FMEA 图](../backend/app/graph/README.md)在保存、导入和投影时受资源限制。

### 公开演示站统计边界

[主站](../frontend/src/utils/a7s.ts)只在正式公开演示构建显式开启时嵌入独立的 [metrics 静态站](../deploy/metrics/README.md)。A7s 脚本固定版本，仅在统计来源运行。主站保留同源脚本策略及原有认证、CORS 和存储边界。通信双方核验来源和窗口，仅传递预定义的页面代号、事件、推广来源和首页汇总值。主站不接受统计页发出的业务命令。统计失败不阻塞登录和导航。历史访客标识不迁移。

### 数据访问与服务容量

[跨系统追溯](modules/erp-mes-plm.md#跨系统追溯)通过独立只读服务组合租户内的 ERP、IQC、MES 和 PLM 记录，按厂线、物料与投料批次关联，按开工时间查图纸生效区间。历史措施使用当前可传播知识条目和原 8D 审批回执。服务不发起外部请求，交付前可按接收人的当前权限重新生成并比对结果。

ERP/MES 入站使用服务端签发的 256 位随机密钥，首次签发和轮换使用同一受控接口，数据库只存带版本的摘要。认证失败通过独立事务计入租户、来源和连接窗口。ERP 同步锁定复核连接版本并保存历史产线，MES 事件保留内部目标快照并在发送前及回执落库时核对。模型推理采用[分段授权](development/r5-model-egress.md)，外部 I/O 期间释放数据库锁。

供应商绩效、SPC 和 IQC 报告从查询开始占用共享名额，处理期限 30 秒，源数据预算 16 MiB。供应商最多 366 天、10,000 行，SPC 最多 5,000 批、50,000 个读数、5,000 条告警、128 份快照和 8 MiB 输出。IQC 检验单最多 256 项，单项 2,048 条、全单 4,096 条量测，工作簿在受限子进程中生成。超限时拒绝请求，避免截断质量证据。

图谱统计、检索和推荐先取用户工厂与产品线权限的交集，Neo4j 再按 PostgreSQL 中的当前文档和产品线核对投影。变更影响记录同时核对记录范围和当前父单。控制计划校验和协作请求在加载内容或创建任务前检查父单权限。

页面助手通过独立 PostgreSQL 事务持有并发名额，单用户、租户和数据库分别最多 1、2、4 个。插件凭据失败计数独立于业务回滚，口令核验使用有并发限制的后台线程。ERP 和 MES 的 [REST 出口策略](development/security-connectors.md)分别维护，默认拒绝。

员工访问令牌携带对应浏览器会话的 `sid`。鉴权在当前租户内同时核验账号与会话，退出登录撤销当前会话，重置密码、停用账号撤销该用户的全部会话。正常刷新保留会话标识。旧版无会话标识的访问令牌需刷新或重新登录。

ERP 和 MES 共用单次连接测试配额，连接、分页、重试与等待共享总时限。ERP 接入的客户映射和发运写回必须与连接工厂、产品线一致。审核方案的常规编辑不允许设置状态。正式环境与共享预览由中继控制模型访问，独立部署的凭据升级见[迁移说明](development/security-connectors.md#ai-凭据升级)。

特殊特性创建及 PLM 确认要校验来源 FMEA 的查看权限、工厂、产品线和节点。删除特殊特性仅删除本模块记录并审计。源图分类由 FMEA 编辑流程维护，再次从原图同步可能恢复该特性。

跨模块读取、推荐和关联按[来源模块权限](permissions.md#跨模块读写)过滤，写入前复核目标工厂、产品线与当前授权。客诉创建 8D 复用 CAPA 创建服务，报告、审计、客诉状态和嵌入同步任务在同一事务中提交。

MES 推送和定时拉取共用数据库采样额度。每个连接每分钟最多 120 次请求和 4096 个测量批次，每连接限 1 个写入事务，全库最多 4 个。审计以已验证的连接 ID 记录操作来源，历史 MES 误归属记录保留原值，在日志中显示为 `MES:legacy`。SPC 入库按采样时间与批次 ID 排序，按判异规则的前后窗口读取数据，批量核对已有报警。未冻结的试算控制限取最近 256 个有效批次，已冻结的控制限继续使用原快照。此限制不删除历史样本。

### 共享预览和文件处理

预览构建与启动前要校验受信的[宿主网络隔离策略](oracle-preview-setup.md)、专用构建网络、入口桥及宿主访问限制。部署主机需先安装匹配版本的规则，检查失败时停止预览。

共享预览的控制器从运行中的入口 Caddy 读取专用网络地址，Web 层只信任这个地址，覆盖客户端提交的来源和内部标头。后端核对按预览实例派生的专用令牌。Uvicorn 不信任外部转发头。更新入口地址时须重新创建预览 Web 服务。入口前如另有转发服务，应先验证其是否保留独立的客户端地址。

正式和预览员工登录在 PostgreSQL 的现有计数表使用各自独立的键。每 5 分钟最多允许每来源 10 次、每租户内账号 20 次、每环境共 1000 次失败或在途请求。验证前原子预留，成功或验证线程繁忙退还本次额度。平台管理员登录单独计数。

平台管理员登录先申请本进程的密码验证名额，再按部署全局、来源地址、规范化邮箱的顺序原子预留数据库额度。每 300 秒全局最多 1000 次，每个来源和每个邮箱各 10 次。成功、口令错误和账号不存在均计入已受理次数。任一维度超限则回滚本次预留，返回 429，且不会留下新来源或邮箱记录。清理在独立事务中每批处理最多 100 条已过期记录，跳过已锁定的行。

Excel 和 PPAP 使用单文件流式接收，预留名额后先查模块与对象权限。单进程同时处理 4 份，每名用户 1 份，读取有 10 秒起始余量，按每秒 96 KiB 计算累计时限，最长 120 秒。Caddy 请求体时限为 130 秒，正式与预览后端每进程并发上限为 128。增加工作进程时按进程数核算内存和总名额。

供应商、来料物料和 SPC 样本的 XLSX 导入与供应商目录、绩效导出共享处理名额。每个 API 进程最多 3 份，每租户最多 2 份，每名员工最多 1 份，不排队。满载返回 429，子进程超时或异常退出返回 503。两者均提示 5 秒后重试。

XLSX 导入在解压前检查归一化后的部件名称，拒绝大小写或路径冲突。XML 和关系文件的结构预算覆盖大小写变体及非标准路径，且在工作簿加载后复查工作表数量。

加载工作簿前，流式解析器按实际记录累计整本 XLSX 的开销。XML 元素最多 100 万个，正文和属性值合计最多 8,388,608 个字符，嵌套最多 128 层。共享字符串最多 10 万条，富文本片段 5 万个，样式记录 4096 条，定义名称 1024 个，关系和内容类型合计 4096 条。任何一项超限都会拒绝文件。合法的大型文件也可能超限，可精简样式或拆分导入。

数据库查询及写入保留在原请求中。一次性子进程负责 ZIP 与 XML 预检、工作簿解析、列宽计算和只写模式导出。子进程只接收文件字节或已按权限筛选的单元格数据，不继承应用凭据。通信限时 30 秒，Linux 下另限 20 秒 CPU 时间、512 MiB 地址空间和 96 MiB 单个临时文件。取消或超时后先终止子进程并清理临时目录，再释放名额。每个导出工作表最多 10,000 行数据，导出数据传输上限 32 MiB，超过限制返回 422。

正式与预览 Compose 只让后端与本实例 ClamAV 共享内部扫描网络。独立的更新网络用于下载病毒库，扫描容器不挂载业务数据，不发布端口。每套环境为扫描器预留最多 3 GiB 内存。首次启动、升级和恢复后须检查病毒库更新时间及扫描器健康状况，使用允许格式的合成文件核验上传、下载和导出。扫描不可用时禁止相关文件操作。开发环境可用 `docker compose up -d clamav` 启动扫描器。详见[证据配额和可接受格式](modules/planning.md#68-附件安全检查)。

PPAP 在读取证据内容前限制每用户、租户和进程同时处理的请求数，分别为 1、2、3。每个进程中的 PPAP 和 Agent 共用一个 ClamAV 扫描名额，各自最多有两个在扫或等待的文件。受控模型[直连响应](development/r5-model-egress.md)在 SDK 解析前限制为 512 KiB，单进程限 4 次并发。扩容时须重新核算扫描器与后端总容量。

[任务内调查材料](../backend/app/services/agent_runtime/README.md#调查材料)在 `agent_investigation_drafts` 绑定结果、来源版本、申请模式和审核路线。只有保存成功才落材料正文。public 版本 `20261231_investigation_draft`、租户版本 `tv030_investigation_draft` 各自在 D3 历史索引之后新增同构表，无历史回填。升级完两端再开放新页面，回退删除表会丢失申请和材料，须先备份。

联合版本汇合调查材料与 FMEA 适用确认两条迁移。已有 `20261231_impact_mappings` 或 `20261231_investigation_draft` 的公共库仅补齐另一支。租户同样识别 `tv032_impact_mappings` 和 `tv030_investigation_draft`，先按对应旧版本核对结构，再执行缺少的迁移。汇合本身不改写数据。

升级先备份并验证恢复，按部署流程更新受信脚本、Caddy 和 Compose，在维护窗口暂停附件、采样和 D3 导入写入并等待后台任务退出，完成 public 迁移至 `20261231_qms_prototype_merge` 和各租户迁移至 `tv033_qms_prototype_merge`。按 [MES 厂线复核](development/mes-factory-review.md) 处理已隔离的连接与历史记录。为 D3 历史索引等索引构建预留时间和磁盘空间。上线前复核历史 D3 导入数量与存储占用。旧导入保留审计，不自动标记产品线，仍在 D3 的报告需按当前范围重新导入。已离开 D3 的历史资料如需补证，由质量人员复核，禁止直接补写范围标记。升级前核对同一特性、批次、规则和序列的重复报警，旧空序列按主图处理。发现重复时迁移停止，需保留审批、处置及关联记录并由质量人员核实，脚本不会自动删除历史。复核全局 AQL 默认值和 `ERP_SUPPLIER_SCOPE_REVIEW` 审计项。历史异常映射保留并排除出统计，纠正后再验证复合外键。现有超额附件及超过固定预留份额的租户需要人工核对容量。受控模型启用前重新核准宿主启动器摘要和接收方清单。

### HTTP 请求体与批量采集

普通请求从进入后端起有 5 秒读取完整请求体。分块到达不会延长时限，超时返回 408。通过权限检查的 Excel 导入、PPAP 证据和任务附件保留最长 120 秒的上传窗口。每个后端进程同时读取最多 32 个请求体，同一来源地址最多 6 个。达到上限立即返回 429。请求体读完、连接中断或请求取消时释放名额。该时限不限制业务处理和流式响应时长。

Caddy 在所有 API 路径设置绝对上限。后端 [ASGI 中间件](../backend/app/core/import_body_limit.py)先检查声明长度，再累加实际到达的分块，超限返回 413。以下为后端完整请求体上限，文件还须通过各模块的类型和大小校验。

| 请求 | 总上限 |
|---|---|
| 常规 API | 2 MiB |
| 平台管理员登录 | 4 KiB |
| ERP、MES | 1 MiB |
| FMEA 文档更新 | 3 MiB，紧凑图数据最多 2 MiB |
| Excel 导入、PPAP 证据 | 10 MiB 加 64 KiB 表单开销 |
| 受控任务附件 | 20 MiB 加 64 KiB 表单开销，模块可进一步收紧 |

ERP 每批最多 500 条，MES 每次最多 4096 个量测值。连接器输入最多 12 层、32768 个值，每段文本最多 8192 字符，单个配置或原始数据对象最多 64 KiB。超限时拆批发送。正式后端容器限制为 2 GiB 内存、256 个进程或线程和 256 MiB 临时文件系统。部署时同步受信的 Caddy 配置和 Compose 模板。

> 2026-11-16 安全边界：管理员通过私密终端初始化，公开特权口令在普通认证与刷新时拒绝；refresh 前驱重放撤销家族，退出调用服务端撤销。平台登录限流状态仅保存在 `public.platform_login_attempts`；FMEA/控制计划/特殊特性/历史版本及 ERP/PLM 使用当前模块、工厂和产品线范围。外部连接器凭据绑定目标，ERP REST 使用运维批准的源/CIDR；导入在 multipart 之前限量，导出按文本处理公式前缀。逐项行为、升级要求与验证见[安全修复记录](development/2026-11-16-security-scan-fixes.md)。

> R4b-2 受控任务附件采用单节点私有卷、先有界私有暂存、再以本地流交付 ClamAV 与无直链下载；拓扑和未批准的生产边界见[操作指南](development/agent-task-attachments.md)。

本文档描述 OpenQMS 的系统架构、权限模型、数据流和开发约定。

> 架构演进目标见 [模块化质量业务与 AI 插件设计](superpowers/specs/2026-09-22-modular-qms-agent-architecture-design.md)，其中明确区分已确认决策、工程建议和待定事项。该设计尚未整体实现，不代表本文所述功能已完成迁移。开发与文档维护方式见 [架构与决策维护约定](development/architecture-maintenance.md)。

R6 当前实现事实核对日期为 2026-11-18（Asia/Shanghai）；实际验收证据与尚未放行的条件见 [R6 操作说明](development/r6-entry-switch-operations.md)。

---

## 1. 技术栈

| 层 | 技术 | 说明 |
|----|------|------|
| 后端 | Python 3.11 / FastAPI 0.115 | async 框架，自动生成 OpenAPI 文档 |
| ORM | SQLAlchemy 2.0 (async) | UUID v4 主键，异步 session |
| 数据库 | PostgreSQL 15 | JSONB 图模型存储，GIN 索引 |
| 缓存 | Redis 7 | 开发与 E2E 按需启动，生产和预览保留 Redis |
| 知识图谱 | PostgreSQL JSONB，可选 Neo4j 5 Community 投影 | [单存储与双存储切换](deployment.md#postgresql-单存储模式)，FMEA 事实始终保存在 PostgreSQL |
| AI | OpenAI / Ollama | 生产和共享预览默认经[内网中继](deployment.md#43-ai-推荐不可用)调用聊天与向量模型。R6 使用[租约专用中继](../deploy/r6-preview/README.md)。本地支持 Ollama |
| 前端 | React 18 / TypeScript 5.6 | 单页应用 |
| 构建 | Vite 5.4 | 开发服务器 + 代理 |
| UI 框架 | Ant Design 5.21 | 中文本地化 |
| 状态管理 | Zustand | 仅 auth 状态 |
| 迁移 | Alembic | 手写迁移文件 |
| 容器 | Docker Compose | 6 服务编排 |

---

## 2. 目录结构

```
OpenQMS/
├── backend/
│   ├── app/
│   │   ├── api/            # 路由处理器（薄层）：解析请求、调用 service、返回响应
│   │   ├── services/       # 业务逻辑层：所有 CRUD + AuditLog 手动写入
│   │   ├── models/         # SQLAlchemy 2.0 ORM 模型（UUID PK, DeclarativeBase）
│   │   ├── schemas/         # Pydantic v2 请求/响应 schema
│   │   ├── core/
│   │   │   ├── security.py  # bcrypt 密码哈希 + JWT/HS256 签发/验证
│   │   │   ├── deps.py      # FastAPI 依赖注入（get_current_user 等）
│   │   │   ├── permissions.py # Module/PermissionLevel 枚举 + require_permission 装饰器
│   │   │   └── factory_scope.py # 工厂/产品线范围过滤
│   │   ├── main.py          # FastAPI app 入口，路由注册，中间件
│   │   └── seed.py          # 演示数据种子脚本
│   ├── alembic/             # 数据库迁移
│   └── tests/               # pytest 后端测试（含 factory_id fixtures + 多模块回归）
├── frontend/
│   ├── src/
│   │   ├── api/             # Axios 实例 + 按模块划分的 API 函数
│   │   ├── components/      # 布局组件（AppLayout）+ 共享组件（KPICard）
│   │   ├── hooks/
│   │   │   └── usePermission.ts # 权限钩子（ModuleKey × PermissionLevel）
│   │   ├── pages/           # 按模块组织的页面组件
│   │   ├── store/
│   │   │   └── authStore.ts  # Zustand auth 状态（token, user, permissions）
│   │   ├── types/
│   │   │   └── index.ts     # 全局 TypeScript 接口
│   │   ├── utils/
│   │   │   ├── fmea.ts      # AIAG-VDA AP 查找表
│   │   │   └── fmeaTable.ts  # graph↔spreadsheet 双向转换
│   │   └── App.tsx          # 路由定义 + ProtectedRoute 守卫
│   └── Dockerfile
├── docker-compose.yml
├── .env.example
└── docs/
    ├── deployment.md
    ├── architecture.md         # 本文档
    ├── permissions.md
    ├── user-guide.md
    ├── admin-guide.md
    ├── development.md
    └── modules/
        └── *.md                 # 按功能域的模块手册
```

---

## 3. 请求处理流程

```
浏览器 → Vite Dev Server (:5173)
          ↓ /api/* 代理
        Nginx / Vite Proxy
          ↓
FastAPI (:8000)
  ├── CORS 中间件
  ├── JWT 认证 (get_current_user)
  ├── 权限检查 (require_permission)
  ├── API 路由 (api/*.py)
  │     ↓
  ├── Service 层 (services/*.py)
  │     ├── 业务逻辑
  │     ├── AuditLog 写入
  │     └── ValueError → HTTPException
  └── SQLAlchemy AsyncSession
        ↓
      PostgreSQL
```

**关键约定**：
- API 层只做请求解析和响应格式化，不包含业务逻辑。
- Service 层承担所有业务逻辑，手动写 `AuditLog`。
- Service 层抛出 `ValueError`，API 层转换为 `HTTPException`。
- 列表端点统一返回 `{ items, total, page, page_size }`。

---

## 4. 权限模型

### 4.1 模型结构

OpenQMS 使用**角色 + 模块权限等级 + 工厂/产品线范围**三级权限模型：

```
用户 → 角色 (role_key)
      → 角色权限 (role_permissions: module × permission_level)
      → 工厂范围 (user_factories)
      → 产品线范围 (user_product_lines)
```

### 4.2 PermissionLevel

| 等级 | 常量 | 说明 |
|:----:|------|------|
| 0 | NONE | 无权限，不可访问 |
| 1 | VIEW | 只读 |
| 2 | CREATE | 可创建 |
| 3 | EDIT | 可编辑 |
| 4 | APPROVE | 可审批 |
| 5 | ADMIN | 完全控制 |

### 4.3 前端权限钩子

```typescript
// frontend/src/hooks/usePermission.ts
const { canView, canCreate, canEdit, canApprove, canAdmin, isAdmin, roleKey } = usePermission();

// 按模块检查
canView("fmea")      // PermissionLevel >= 1
canCreate("fmea")    // PermissionLevel >= 2
canEdit("fmea")      // PermissionLevel >= 3
canApprove("fmea")   // PermissionLevel >= 4
canAdmin("fmea")     // PermissionLevel >= 5
```

### 4.4 后端权限装饰器

```python
# backend/app/core/permissions.py
@router.post("/", dependencies=[Depends(require_permission(Module.FMEA, PermissionLevel.CREATE))])
async def create_fmea(...):
    ...
```

### 4.5 完整权限矩阵

详见 [权限参考](permissions.md)。

### 4.6 Agent 模块权限内核与任务基础

旧会话网关的[演示工具](../backend/tests/services/agent/demo.py)仅供测试。测试模块显式导入后，装饰器才会向当前进程的 `TOOL_REGISTRY` 注册这四项工具。后端镜像排除测试目录和各层 Python 字节码缓存。正式工具的授权、审批和审计仍由各自的业务入口执行。

本节前半保留 R1–R4/SDK 的实现切片及当时验收，默认 baseline 与历史通过数不能解释为当前 R6 准入或新一轮全量结果；R6 当前路径与边界见本节末。

`backend/app/services/agent/permissions/` 已有纯策略内核：模块能力声明、执行身份与插件/任务授权交集、操作审批等级与员工审批资格、投递外发判断及派生内容来源限制。8D D4 的默认 `baseline` 目录中的上下文与候选命令均为 `DENY`；`authorize()` 重新读取不可原位修改的服务端目录，拒绝未知能力及与目录声明不一致的定义；盘点见[Agent 模块能力清单](development/agent-module-capability-inventory.md)，目标行为见[模块权限设计](superpowers/specs/2026-09-26-qms-agent-module-permissions-design.md)。

能力声明由 CAPA 模块的 `capa_agent_capabilities.py` 持有；受控 profile 仅派生 summary 的审批下限，不复制或扩大写权限。无界工厂需要当前 GROUP ADMIN；无界产品线必须带明确行级豁免，模块权限不能替代范围。员工审批同时排除执行者与申请人自批。派生内容保留全部来源的版本、能力与实际投影，任一来源当前撤权整包拒绝，不得降敏投递。

权限内核已用于新任务服务的只读授权派生；现有 Agent gateway、模型调用和审批 API 仍按原路径执行。租户内已有禁用默认值的插件安装与长期授权表；持久任务、运行、只读任务授权与受限消息已有独立模型和显式 public/tenant 迁移。安装注册/轮换服务仅持久化密钥 hash，返回一次性 secret；管理员身份与权限在每次写入时重读，事务由调用方提交。

独立运行 JWT 有专门的 issuer/audience/type 与租户 generation、安装/租约 epoch，且有效期不超过当前租约；缺租约或已到期记录不能作为运行身份。多租户验证要求真正的逐事务绑定会话，每次操作重查登记、运行、任务、安装、执行用户及当前角色、工厂/产品线和两层 grant。普通用户凭据与运行凭据不互相授权。

目标绑定任务服务已接入当前角色、工厂和产品线权限，创建、列表、详情与重试均重新授权；只读 grant 固定报告，默认 DENY 生成阻塞任务，不产生运行。发起者消息追加已按任务锁分配序号、处理幂等并在锁后重新授权，正文为 restricted。用户任务/消息与管理员插件/长期 grant API 已接入，`AGENT_TASK_RUNTIME_ENABLED` 默认关闭，关闭时在租户解析前返回 404。管理员配置不改变规范能力下限。现有角色权限和旧 Agent 工具仍按原路径执行。

启用本地元数据试用或 D4 本地文本试用时，租户中间件按 ASGI 路由路径检查整个 `/api/agent/runtime`、`/api/agent/tasks` 和 `/api/admin/agent-plugins` 路径段。仅接受无转发头的真实回环连接。证据详情、来源和 D5 检查点也受运行时总开关约束，关闭时直接返回 404。运行 JWT 的租户回退仍按方法和路径精确匹配。

R2 的领取运行与能力发现接口已实现并通过两阶段复核。安装密钥仅用于在已路由租户中领取固定安装的运行；领取和后续变更共用安装→任务→运行锁顺序，锁等待后重新核对关系和权限。领取幂等键约束当前租约，过期重领递增 epoch；能力发现只返回服务端规范条目。消息领取/连续确认也已通过两阶段复核：当前运行及租约绑定稳定批次，数据库行证明实际领取与接受，部分确认和重试不重复接受；读后再次完整授权，安全审计与状态原子提交。可信部署交付策略默认空，原始消息仅在显式许可的受控插件策略下交付。只读投影也已验收：独立连接先设置 REPEATABLE READ READ ONLY，再绑定租户；显式元数据字段与验证记录共用完整 digest。读取期间允许撤权提交，交付前完整刷新权限、核对当次获授权的目标产品线，再原子保存 receipt 和安全审计。事件和结果已验收：有界 DTO、当前运行的复数 receipt 校验、串行幂等与安全审计原子提交。自由结果固定 restricted，来源标签继承 internal。普通用户历史读取独立检查任务和全部来源的当前业务权限，不依赖插件仍启用或运行仍活跃。独立 stdlib 进程已通过实际 HTTP 两轮依赖查询、消息确认和双 receipt 事件/结果验收（22 项测试）；最终完整后端及前端类型/构建门禁通过，证据见[R2 计划](superpowers/plans/2026-09-30-agent-readonly-metadata-integration.md)。

R3 的控制幂等、只读检查点/receipt 关联、任务活动序号及运行恢复引用模型和两条 v4 增量迁移已验收；历史任务记录确定性回填，运行创建不被误标为领取。活动记录服务已验收：初始输入/运行创建及有效领取、消息追加、ACK、事件和结果与其活动指针原子提交，幂等重试不重复；消息实际批次领取会持久化 claimed 状态。用户暂停/继续/取消和插件 completed/failed 完成接口已验收，控制原子更新状态、epoch、租约、活动指针和审计；成功完成在 TASK 锁内核对没有未确认输入及接受前缀一致，控制/完成写入前重验当前权限。只读检查点保存、已确认输入分页重读、用户当前来源授权的历史浏览及最新安全检查点重开已验收；重开原子停止旧运行并建立继承接受水位的新运行，重新领取后读取当前元数据，旧 receipt 不用于新运行输出。当前来源活动窗口与安装目录已验收：窗口绑定本轮 W，逐对象及末尾重新核对全部实际来源，任一来源失效整页拒绝；安装目录重验实际目标、固定版本安装和授权。统一侧栏已验收：AppLayout 持有固定目标的任务选择，CAPA 仅通过显式动作创建；用户 API 的两页轮询按本轮边界整体替换，关闭、隐藏、身份变化或拒绝时撤回内容，重试保持原幂等键及参数；状态与证据见[R3 计划](superpowers/plans/2026-10-01-agent-sidebar-readonly-controls.md)。 R3 领取响应提供接受水位与恢复检查点标识；独立 stdlib 样例先重读已确认前缀，再读取当前元数据，以新 epoch 的幂等键生成输出。真实进程与八个浏览器场景通过两阶段复核，取消保留未确认消息的 queued/claimed 投递区分及原批次证明。整片代码复核通过，R3 最终冻结后端2731 passed / 4 skipped / 3 xfailed / 2 xpassed，前端78项及类型/构建通过。默认关闭与可信交付边界保持不变。

R4a 的元数据本地受控试用在 lifespan 一次加载安全文件为冻结策略，`get_db` 只传递真实 app-state 引用，缺失引用默认空策略。规范目录 profile 不可变，只有当前 dev 租户代际、安装凭据代次、执行人和报告坐标精确匹配才选择 `local_metadata_v1`。报告摘要和[可选的只读能力](development/agent-module-capability-inventory.md)仍须满足当前身份、业务范围、manifest、安装与任务两层对象授权。

[来料异常取证](../backend/app/services/agent_runtime/iqc_evidence.py)将员工核对的版本摘要随创建审计保存，任务授权固定到选中对象。固定执行器提交两条报告回执时，服务端在同一租约中复核关联与版本，按清单调用只读投影。原结果和独立取证结果随活动指针一起提交。只有原结果返回执行器，员工通过标准任务活动读取最新结果。核对清单不产生模型调用或业务审批。

试用 JWT 绑定声明 SHA-256，租约与令牌到期均不超过策略有效期，锁后与最终交付重新授权。永久撤销在安装锁中原子关闭、换随机不返回密钥 hash、递增 epoch 及审计；旧密钥/JWT/声明不能通过再 enabled 恢复，历史仍按当前业务/来源授权读取。显式 local_metadata 的入口在早期关闭 404 后、租户/body/数据库前检查真实回环 peer，拒绝 forwarded headers。固定 CLI 只运行审计过的 stdlib worker 字节，私有凭据文件、最小环境、输出/时间上限和自有子进程回收，不提供模型调用、正文/附件、业务写入或 OS/生产隔离。正常配置下进程与 Chromium 聚焦验收已通过；整片冻结门禁证据见[R4a 台账](superpowers/plans/2026-10-02-agent-metadata-local-trial.md)，运维流程见[本地试用指南](development/agent-local-trial.md)。默认关闭，R4b/生产门禁独立。

R4b-1 新增员工内部 D4 正文脱敏候选底座：`capa_current_access` 收口既有当前 namespace/角色/对象范围，运行时旧入口保留；纯规则与显式字面词只处理三个D4正文位置，输出固定restricted/未批准降敏/外发关闭。预览服务先验证预算再在捕获租户的独立RR/READ ONLY快照读取显式字段，明确FMEA引用重验当前源权限/坐标/节点，仅返回有权来源元数据，不加载图/标题/附件。源版本用域分离HMAC；最终重查当前权限和源版本后只提交安全审计，不写原文/状态/outbox。三个普通用户接口受独立默认关闭开关和内容安全输入/错误边界保护，运行凭据不适用。只读组件不缓存正文或词语，2秒可见校验、30秒本地最长生命周期，失权/不确定/关闭隐藏时撤回私密内容及词语；旧响应按身份/目标/请求轮次隔离。实际员工API/Chromium已贯通；完整冻结证据见[R4b-1台账](superpowers/plans/2026-10-06-capa-d4-text-redaction-foundation.md)，操作与规则限制见[员工预览指南](development/capa-d4-text-preview.md)。不扩展R4a插件目录或任何正文/模型外发，附件/SDK/部署与正式降敏门禁仍独立。

兼容的内部 `agent_read_tasks`/`agent.read_task_service` 仍限单租户：为当前用户可见的单个 CAPA 创建 24 小时任务，检查时重验当前权限和固定对象范围，支持撤销与审计；没有新增 HTTP、插件或模型入口。其对象级 Grant 不改变 baseline DENY。共享 `capa_agent_projection.build_masked_d4_projection(capa_id, *, binding=None, engine=None)` 仅接受服务端绑定/引擎：单租户显式 public，多租户要求 business binding 并核验当前登记/generation；先设置独立 REPEATABLE READ READ ONLY，再读取固定元数据和同工厂 D4 验证子记录，计算完整稳定摘要，不加载正文/附件/ORM 全量状态。运行路径在最终交付前继续复核当前权限与全部来源。

R4b D4 根因本地受控交付在默认关闭的独立 dev、真实回环 profile 下，以员工显式完整性声明、受控修订和 FMEA 来源验证为基础；插件与任务各自保存精确来源范围，并固定同一父 grant。固定只读接收器经过消息门禁读取单字段 RR/READ ONLY 有界脱敏候选，最终重验并提交独立 restricted receipt，未授模型或生产外发。用户显式的受限 restart 只保存控制坐标，从固定入口重新执行、重读当前事实并生成新 receipt；不恢复 Agent 记忆、不借旧 receipt 或扩大原授权。checkpoint/restart 与停止控制有提交前权限围栏，来源先核可见性；并发权限维护可能使旧 metadata 停止控制短暂返回 503。恢复对历史证明、修订和验证元数据逐行加锁，随历史线性增长，尚无大历史性能证据。范围、证据及资源保留状态见[本地交付指南](development/capa-d4-local-text-delivery.md)，恢复合同见[受限恢复规格](superpowers/specs/2026-11-13-agent-d4-restricted-restart-design.md)。

独立元数据 Python SDK 已实现冻结 DTO/严格 codec/stdlib 同步 transport 与十操作 client，Python ≥3.11、零运行时依赖，不导入后端或访问数据库。服务端仍逐次授权，SDK 不缓存权限、解析 run token、自动重试/续租或执行消息；单调 deadline 覆盖整次操作，finish 可能已发送而缺完整确认时仅报告 unknown 并本地阻止重发。独立 unit/自有回环/实际 wheel 隔离安装以及 normal-policy 真实 HTTP fixture 已分阶段验收；Make/自动 CI 接线已双复核，冻结提交的完整本地组合门禁已通过；远端 CI 未执行，自有测试资源已在精确所有权及零其他client/测试进程核验后清理。SDK 不改变固定 worker/hash/profile/catalog 或生产准入，不开放正文附件外发、模型调用或 R5 业务写；见[SDK 交接与限制](development/agent-metadata-python-sdk.md)和[SDK README](../sdk/python/README.md)。

### R6：CAPA 候选、正式材料与入口切换（当前实现，默认关闭）

[共享站 R6 验收](shared-test-queue.md#r6-报告聊天签收)按租约隔离合成报告，复用演示账号及其业务角色。受信入口单独授权浏览器使用真实模型和写入数据。自动凭证关联员工 ID、当前权限、任务和审计，保留最后的人工签收。[控制器与入口](../deploy/r6-preview/README.md#浏览器授权)只适用于获批的新测试租约。

登录后的应用主布局通过 [PageAssistantProvider](../frontend/src/components/agent/PageAssistant.tsx) 提供常驻的「AI 助手」。[对话窗口](../frontend/src/components/agent/AssistantChat.tsx)按[当前权限](permissions.md#ai-助手)提供两种问答方式。打开窗口或切换页面不会触发推理或创建任务。

[工作台调查列表](../backend/app/services/workbench_agent_tasks.py)在当前有效厂线范围内，按任务 ID 连接本人发起并执行的调查与目标 8D。查询沿用任务历史和报告来源授权，任务服务关闭时不投影调查。进行中调查参与个人排序，已完成、失败和取消的调查归入历史。共享视图只返回按接收人和来源复核过的结果入口。团队视图不扩大任务可见范围。工作台关联链接指向当前单据，实际读取凭据与当时的投影摘要由任务活动接口单独复核。

[登录和当前用户响应](../backend/app/api/auth.py)提供 `agent_task_runtime_enabled`，仅用于避免探测已关闭的任务服务。[任务上下文](../frontend/src/components/agent/AgentTaskContext.tsx)收到 `false` 时取消未完成的检查、清除所选任务并关闭任务抽屉，普通对话及知识问答仍按各自权限开放。收到 `true` 或旧版本未提供字段时，仍须通过 `GET /api/agent/tasks/availability` 才能显示任务入口。开关不授予任何权限，关闭时直接访问任务路由仍返回 404。

- 「AI 对话」要求 `agent_task CREATE` 和当前工厂访问权。页面向 `POST /api/agent/assistant` 发送本次问题和可用的菜单路径或报告 ID。已有编辑或正在分析时，页面可用 `analysis_unavailable` 进一步收窄工具范围。[服务端](../backend/app/services/agent/assistant.py)核验报告访问权，向通用模型提供页面类型、员工问题和[当前可用工具](../backend/app/services/agent/assistant_tools.py)，不自动附加页面正文、报告 ID 或历史对话。Pi 驱动模型直接回答或选择一个或多个不同工具并按顺序执行。检索答案和引用直接返回员工。其余工具只返回操作名称，前端仅展示当前页面仍允许的操作。
- 「知识问答」仅将输入的问题提交至 `/api/search/ask`。两条路径中的知识检索均需 `knowledge_graph VIEW` 和已配置的向量检索服务，外发和返回前复核 CAPA 来源以及其他引用的模块、工厂和产品线权限。Pi 不可用时 AI 对话停止，不自动切换模式。

手动创建调查从「Agent 任务」中的「以本报告创建任务」进入。切换报告会清除创建表单，已经选中的任务仍绑定原报告。8D 详情按阶段提供分析快捷操作。员工主动发起后，[R6ReportAssistant](../frontend/src/components/capa/R6ReportAssistant.tsx) 经任务 API 发起分析。[受管 Python 客户端](../backend/examples/d5_proposal_agent.py) 领取消息后一次启动 [Pi Agent Core](../backend/pi-agent/agent.mjs)。Pi 负责发起各轮推理、顺序执行工具、等待补充及结束。平台通过 [CAPA 适配器](../backend/app/services/agent_runtime/pi_workflow.py) 在每次交付前复核执行身份、部署与来源。模型消息、工具实参及调用回执留在 Python 服务。通用 Agent 会话也使用同一 Pi 入口，保留工具网关、审批和脱敏。详见 [ADR-0021](DECISIONS.md#adr-0021--后端-agent-统一使用-pi-agent-core)。

受管任务的[工作流进度](../backend/app/services/agent_runtime/model_workflow.py)在模型推理期间通过普通读取复核员工、任务、运行和完整来源，只返回执行状态。模型调用、员工问题和正式结果仍各自按交付权限校验。助手显示本次等待时间，查询超时继续轮询原任务，恢复后自动展示获准结果。撤权时清除结果并停止轮询。见[跨模块进度门禁](user-stories/US-E2E-08-quality-agent/quality-agent-human-gates.md#ag-26-长推理进度与撤权)。

[Pi 适配器](../backend/app/services/agent/pi_agent.py)要求每个推理回合返回工具调用或[明确结果](../backend/app/services/agent/delivery.py)。任务状态描述执行进度，工作流的 `delivery` 单独描述交付。等待员工输入时继续用原检查点，结束时由[平台](../backend/app/services/agent_runtime/task_delivery.py)在任务锁内核对业务记录。右侧助手和任务侧栏只对已保存的建议展示业务操作。受限说明通过工作流按当前授权重读，不能用历史完成状态绕过来源检查。见 [ADR-0022](DECISIONS.md#adr-0022--agent-执行与结果交付)。

右侧在运行中展示已观察到的分析步骤，完成后默认折叠过程。D4 分列支持依据、反对依据和待补充信息，D5 按条展示措施，员工可逐项查看依据。员工可在对话底部请求重新分析。前端 [r6Feedback](../frontend/src/components/capa/r6Feedback.ts) 在本地识别并预览修改方向。新任务沿用同一报告、安装、模型和 D4 来源选择，使用新的幂等键。首条消息为原始启动标记加 `:revise:` 和一至四个互异的方向代码。[消息策略](../backend/app/services/agent_runtime/message_delivery_policy.py)限定对应 R6 流程、首条位置和指令集，模型只收到服务端确定的修改要求。每次重新获取获准资料，D5 重新绑定当前证明并要求员工确认。既有建议不会自动被替换、撤回或采纳。输入原文和上一轮建议均不作为新来源。

R6 将 D4 Agent 候选持久化、员工正式确认、现场验证和来源证明签发分开。候选不是正式根因，确认不自动生成验证记录或证明。`capa_d4_candidates`、`capa_d4_confirmation` 和 `capa_r6_delivery` 在当前身份、完整来源和材料版本锁下工作；模型每次物理交付前重新确认完整实际来源，证明不足时保留人工 D5 路径。限制随正式 D4 及后续手工改写传播，不能通过清空、替换、旧草稿或未知来源解除。

D4 仍可编辑且已有根因时，[助手工具目录](../backend/app/services/agent/assistant_tools.py)只查询正式根因是否存在，改为提供 `alternative_d4`。员工明确发起后，沿用 [D4 受控工作流](../backend/app/services/agent_runtime/d4_candidate_workflow.py)和固定的 `revise:alternative` 指令。每轮独立授权和保存。模型按鱼骨图 6M 筛查方向，用 5Why 核对原因与现象之间的证据，缺证时停止，列出验证办法。该要求通过模型指令传达，不能据此推定已完成现场验证或排除全部其他原因。

[D4 现场验证](../frontend/src/components/capa/D4VerificationCard.tsx)默认引用已保存的正式根因，员工可以另选其他验证对象。候选确认、现场验证和证明签发各自留痕。页面允许只存验证对象的草稿，补录时更新原记录。提交通过或不通过都要求方法与结果。D2 有工序时，页面还要求通过前提供匹配工序的凭据及根因类型。详见[8D-07](user-stories/US-E2E-01-capa-8d-closed-loop/capa-8d-human-gates.md#建单遏制与调查)。[验证服务](../backend/app/services/capa_verification_service.py)保留原接口规则，通过时校验方法、结果或证据至少一项，有工序时另验对应凭据。仅凭历史通过状态不能推断方法和结果齐全。

[D5 措施区](../frontend/src/components/capa/D5CorrectiveActions.tsx)将每项正文与执行信息放在一起。「新增措施」由报告编辑权和当前编辑状态决定，不依赖 AI 或已有措施数量。手工新增时正文归结构化措施，既有 `d5_correction` 留作历史正文。已采纳措施沿用独立来源权限和更正历史。[执行登记](../backend/app/services/capa_gate_evidence.py)锁后核验条目版本、来源、根因和重复关联，只保存措施引用与执行信息，避免复制正文后更正不同步或绕过来源权限。更正保留关联，执行信息读取复核权限。Excel 在没有历史摘要时从手工项生成摘要，仍拒绝受限材料。PPT 按完整授权读取当前文本。见[验收场景](user-stories/US-E2E-01-capa-8d-closed-loop/capa-8d-human-gates.md)。

`capa_d5_corrections` 保留原始采纳事实及不可变更正历史，当前措施解析最新正式文本。员工更正绑定条目与整份材料版本；相同版本并发只有一份生效。旧批准材料保持 v1 身份，含正式措施的新材料使用 v2；正文读取、审核、历史、PPT、派生和模型出口各自核验当前完整来源，内部版本 HMAC 不授权读取。CAPA 本地来源保留原对象身份及创建时间，不把 CAPA 当作 FMEA、来源证明或候选目录。

受限材料通过 `capa_r6_local_closure` 完成 CAPA 本地人工预防与真实人工文档影响分析。延期阻塞，豁免沿用既有权限与精确范围；无影响必须有明确分析及员工理由。关闭前明确记录经验提取、知识沉淀、横向传播、供应商风险四通道 `NOT_EXECUTED`，不写下游正文、队列或假完成。跨模块正文传播不在 R6 准入范围。

`capa_entry_switch` 以租户追加账本持久记录 legacy → draining → switched。独立短事务先关闭旧推荐写准入，再排空旧业务事务并核清提交/回滚与审计，最后确定 T；超时、租约到期或操作者进程退出保持 draining。接续须同一受信操作文书，过期需显式安全续期，不能重置账本。switched 后服务端退役旧 D4/D5 推荐、草稿及采纳，普通手工写要求当前 epoch 和材料版本；8D 详情在所有阶段均移除旧 D4/D5 DAG 推荐和 AI 草稿入口。停止新生成与切换状态分别控制，兼容回退不恢复旧入口、不降级数据库，须保留来源保护与正式更正读写。

运行仍需默认关闭的任务/受控执行总开关、已批准固定安装、不可变模型部署、受控 profile、受管工件与实时授权同时满足。`R6_GENERATION_ENABLED` 自身默认 true，只有总准入全部满足才生效；置 false 仅停止新生成。代码与本地演练不代表生产启用。public 当前 R6 增量为 `20261116_r6_local_capa_sources`，tenant 为 `tv024_r6_local_capa_sources`，已发布增量不可重写；本分支未合入当前 main 的安全迁移，未来合并需追加 public merge revision 并重新做组合回归。切换与回退步骤见 [R6 操作说明](development/r6-entry-switch-operations.md)；C6–C11 证据见 [R6 台账](development/r6-entry-switch.md)及[实施计划](superpowers/plans/2026-11-15-r6-d4-d5-entry-switch.md)。

### R7：8D 到 FMEA 影响评估

试点以正式 D4/D5 材料和同工厂、同产品线的批准快照为依据。[适用文件服务](../backend/app/services/fmea_impact_mapping.py)核对报告直接关联、零件与图纸、策划项目、生产件批准及量产控制计划，按当前权限展示候选。业务确认与解除逐笔追加到 `fmea_impact_mappings`，每次执行均复核。启用自动模式后，应用后台核对已登记报告的正式材料、根因归属、业务确认和候选 DFMEA、PFMEA 的版本，按文件复用 R7 任务和租约。同一报告可将一份 DFMEA 和一份 PFMEA 配对并行，整批占用一个执行人名额，每份文件各占一个租户和全库名额。只有一个可用名额时顺序执行。各文件使用独立的租户会话。Pi 驱动执行，平台复核跨模块来源、读取预算、快照及终态。报告页面轮询只读取获准结果。工程决策独立追加到 `fmea_impact_decisions`，实际修订和审批沿用 FMEA 流程。原手动 PFMEA 试点适用于未登记自动模式的报告。 [运行契约](../backend/app/services/agent_runtime/README.md#自动评估与工程决策) · [产品流程](superpowers/specs/2026-12-28-8d-fmea-impact.md)

### 4.7 租户事务与独立迁移

多租户业务会话在每次事务开始时重新获取共享事务锁，校验 `public.tenants` 的 active 状态、schema 与 generation，然后设置仅含租户 schema 和 `pg_catalog` 的 `SET LOCAL search_path`。跨 commit 的请求和后台任务沿用捕获的 generation；维护或重建后，旧绑定拒绝继续执行。单租户模式显式使用 public；多租户模式不回退 public。

租户维护通过固定物理连接持有会话级排他锁；同一连接建立 attempt、递增 generation、执行独立 Alembic 链和原子 seed。维护事务验证 PID、attempt、generation 与锁所有权，不再申请业务共享锁。public 平台迁移与租户迁移分别记账，租户基线 `tv001_business_snapshot` 为冻结 DDL；激活前检查对象级 schema parity、seed 和隔离。

普通恢复只处理同一租户的已知完整阶段，拒绝未知或部分 schema，不删除数据。R6 前的独立迁移历史节点为 `tv010_refresh_sessions`，在 `tv009_r4b_main_merge` 汇合 `tv007_characteristic_refs` 与 `tv008_d4_recovery` 后增加按浏览器隔离的 refresh 会话表。特性分支在 tv006 的 `agent_read_tasks` 后仅增加 CP 行 JSONB 来源引用和特殊特性 UUID 来源字段；public 的 `20261108_merge_characteristics` 无 DDL 地合并 `20261101_char_refs` 与 `20261103_merge_agent_foundations`，保留两条已发布历史。tv001–tv005 和冻结 snapshot 不改写；tv006保留main已发布字节，与R4b仅说明首行不同（非DDL差异），两来源hash与语义等价另测。public 的无DDL `20261114_r4b_main_merge` 汇合 main 特性与 R4b 恢复两head；无DDL `20261114_production_merge` 再合并已部署的 `20260913_user_refresh_sessions` 分支，保留全部已发布节点。完整旧租户（含两侧旧head与 tv009）在同一维护连接、排他锁及 generation 下前向升级；旧版本 parity 仅从 public 参考扣除该版本之后已审定的累计增量（含两个特性来源列和 refresh 会话表），不隐藏租户侧额外或部分对象。tenant降级还要求每条父路径到达同一目标并在执行后核单版本；合并head仅可降共同祖先tv006及更早，拒绝拆分merge留下多head。当前 head 必须匹配最新 public 的全部业务对象，缺少或改坏来源列同样拒绝。导出测试仍绑定冻结 manifest 中的 public head，而非将新字段反写历史 snapshot。离线测试重建另有显式入口：要求精确无凭据清单、测试库、环境开关、观察到 backend/graph-worker 已停止及数据库无其他客户端；在排他锁内再次校验，并拒绝跨 schema 依赖。失败保留证据，普通恢复不能绕过未完成的重建。规格与实施记录见[独立租户迁移](superpowers/specs/2026-09-27-independent-tenant-migration-design.md)。

### 4.8 主线旧单报告只读基础与集成边界

`backend/app/services/capa_agent_capabilities.py` 持有 CAPA 规范只读声明；默认两能力仍为 `DENY`，summary 必须有明确目标。平台目录仅对服务端受限本地 profile 覆盖 summary 的审批下限，不接受调用方声明降权。无界工厂范围需要 `GROUP ADMIN`，无界产品线需要现场解析的显式行级豁免；豁免不代替工厂、业务模块或两层 grant。审批按能力 owner 模块权限及专门审批授权判定，同时排除执行者与请求发起人自批，`DENY` 不可批准。

主线保留 `AgentReadTask` / `agent_read_tasks` 及 `read_task_service`，它们是独立旧单报告基础，不是 `AgentTask` / `AgentRun` 的替代或迁移版。旧服务仅支持 `TENANT_MODE=single`，创建 24 小时授权、逐次重查范围、撤销及审计，不新增 HTTP/插件/模型入口，也不开放 baseline 能力。公共投影函数沿用运行时的独立 RR/READ ONLY 连接；多租户读取必须有服务器捕获的有效业务绑定，缺绑定不回退 public。

来源标签同时保留 owner、对象、能力、实际投影和版本；历史输出在当前业务 ACL 校验通过后，才生成四键来源授权集合，并在序列化前后再次复核。保存旧 receipt 或 digest 正确不能替代当前来源授权。原两条 public Agent 迁移链由 `20261102_agent_mainline_merge` 显式合并，独立 tenant `tv006_agent_read_tasks` 补齐旧表，不修改冻结基线。详情见[本轮实施计划](superpowers/plans/2026-11-02-agent-main-semantic-integration.md)。

---

## 5. 数据模型概览

### 5.1 核心表

| 表 | 说明 | 主键 |
|----|------|------|
| `users` | 用户 | UUID |
| `role_definitions` | 角色定义（7 个预设角色） | UUID |
| `role_permissions` | 角色×模块×权限等级 | UUID |
| `user_factories` | 用户-工厂范围 | UUID |
| `user_product_lines` | 用户-产品线范围 | UUID |
| `factories` | 工厂 | UUID |
| `product_lines` | 产品线 | UUID |
| `product_types` | 产品类型主数据（跨工厂共享，被 product_lines 引用） | String (code) |
| `fmea_documents` | FMEA 文档（JSONB graph_data） | UUID |
| `capa_eightd` | 8D/CAPA 报告 | UUID |
| `audit_logs` | 审计日志 | UUID |

### 5.2 FMEA 图模型

FMEA 使用 JSONB 列 `graph_data` 存储图结构：

```
{
  "nodes": [
    {"id": "ps_1", "type": "ProcessStep", "name": "...", "severity": 0, "occurrence": 0, "detection": 0},
    {"id": "fm_1", "type": "FailureMode", "name": "...", "severity": 0, "occurrence": 0, "detection": 0},
    ...
  ],
  "edges": [
    {"source": "ps_1", "target": "fm_1", "type": "HAS_FAILURE_MODE"},
    ...
  ]
}
```

前端 `fmeaTable.ts` 负责图结构与表格行的双向转换。

### 5.3 CAPA 8D 状态机

`capa_eightd` 的状态流转由 `backend/app/state_machines/eightd_state.py` 定义，严格顺序推进：

```
D1_TEAM → D2_DESCRIPTION → D3_INTERIM → D4_ROOT_CAUSE → D5_CORRECTION
  → D6_VERIFICATION → D7_PREVENTION → D7_COMPLETED → D8_GATE_PENDING
  → D8_APPROVAL_PENDING → D8_CLOSURE → ARCHIVED
                     ↑                                   │
                     └───── 驳回（reject） ──────────────┘
```

**边权限**：
- `D8_APPROVAL_PENDING → D8_CLOSURE`、 `D8_APPROVAL_PENDING → D7_PREVENTION`（驳回）、`D8_CLOSURE → ARCHIVED` 需 `APPROVE` 权限；
- 其余推进边（`D1_TEAM → … → D8_APPROVAL_PENDING`）需 `EDIT` 权限。

[D4 现场根因验证卡片](../frontend/src/components/capa/D4VerificationCard.tsx)首次读取和操作后刷新显示加载状态。后台每两秒静默轮询，等待期间保留空列表或已有记录。最新请求失败时清空记录并关闭编辑表单。收到 401、403、404 或 409 时还会清除原因选项并使相关请求失效，旧响应不能恢复已撤回的证据。

[CAPA 详情页](../frontend/src/pages/capa/CAPADetailPage.tsx)仅在 `GET /api/capa/capabilities` 明确返回 `d4_text_preview_enabled: true` 时请求该报告的 `d4-text-preview/availability`，通过权限检查后才显示[正文脱敏预览](development/capa-d4-text-preview.md)。开关关闭、字段缺失或能力查询失败时跳过检查。服务端关闭预览时，直接访问预览接口仍返回 404。此开关独立于 AI 草稿和现场验证轮询。

**关键门控**：
- 从 D4 推进到 D5 要求当前正式根因最新验证通过，其他根因不能仍有待调查的最新结论。
- 从 D5 推进到 D6 按[现有推进规则](../backend/app/services/capa_service.py)检查每项已确认根因的执行记录。仅当报告没有来源记录、D2 结构化事实或执行记录且已有有效的正式采纳措施时，沿用简化路径。
- `D7_PREVENTION → D7_COMPLETED`：所有 D7 node-action 已处理（confirmed / skipped / auto_filled）；
- `D7_COMPLETED → D8_GATE_PENDING → D8_APPROVAL_PENDING`：由 01.7 文档更新门禁衔接；
- `D8_APPROVAL_PENDING → D8_CLOSURE`：需审批权限并写审计；驳回回退时记录 `reject_reason`。

---

## 6. 模块间数据流

```
FMEA ──→ 特殊特性 (SC/CC) ──→ 控制计划 (CP)
  │                                  │
  │                                  ↓
  └──→ 8D/CAPA ←── SCAR ←── IQC 来料检验
        │    ↑         ↑
        │    │         │
        └→ SPC 控制图   供应商管理
             │              │
             └──→ MSA ←────┘

客诉/RMA → SCAR → 供应商
  │                   │
  └→ FMEA ←───────────┘

管理评审 ← 质量目标 ← KPI 数据
  ↑
  ├── CAPA 状态汇总
  ├── SPC 过程能力
  └── 客诉/供应商指标

ERP/MES/PLM ──→ 看板数据同步
知识图谱 ← FMEA/CP 关联数据
集团管理 ← 多工厂聚合
```

FMEA 草稿保存与正式送审各自独立。DFMEA 和 PFMEA 首次送审、退回重提都在数据库锁内读取本次分析，检查结构与功能链、失效影响和起因、风险分值、处置及适用的验证依据。通过后才进入待评审并写入版本快照和审计。具备编辑权的工程师可登记原因开启修订，既有批准快照仍可查询。控制计划同步只采用同工厂同产品线的已批准 PFMEA 快照。

[PFMEA 控制措施修订](../backend/app/services/agent_runtime/pfmea_control_drafts.py)由任务发起员工办理。任务、具体对象授权和来源回执复核后，服务读取同厂同线的批准快照，按原因和控制节点生成限时预览。确认时重新计算差异，在一笔事务内调用原状态机开启返工、更新图、保存次版本快照并登记任务审计。正式批准仍通过原有控制计划事件通知下游。控制计划按逐行接受版本比较关联工序的控制措施，仅供复核，不把措施文字写入现场执行字段。

控制计划行保存量具与 SPC 控制图关联，校验和批准复用同一套量测证据匹配。发布快照保留量具、控制图、所用 GR&R 研究和计算结果标识。GR&R 正式确认需要 MSA 批准权限和有效校准记录，完成后冻结研究输入、读数及结果。 [量具与 MSA 使用说明](modules/spc-msa.md)

五类 MSA 研究由[同一删除服务](../backend/app/services/msa_study_service.py)在行锁内复核范围和状态，仅允许删除草稿或进行中的研究。[量具删除](../backend/app/services/gauge_service.py)在删除前检查校准记录、计数型研究和控制计划行，防止数据库级联删除或将关联置空。其他受限外键继续由数据库保护。

控制计划修订沿用文档标识，并从最后的批准快照恢复稿件。修订、退回、送审和批准各自保存版本与审计，批准前现场下载和下游查询继续使用上次批准快照。 [控制计划修订门禁](user-stories/US-E2E-02-fmea-lifecycle/control-plan-human-gates.md)

---

## 7. API 文档

FastAPI 自动生成交互式 API 文档：

| 文档类型 | URL | 说明 |
|----------|-----|------|
| Swagger UI | `http://localhost:8000/docs` | 交互式 API 测试界面 |
| ReDoc | `http://localhost:8000/redoc` | 可读性更好的 API 参考 |

所有 API 端点路径以 `/api/` 开头，认证方式为 Bearer Token（JWT）。

---

## 8. 8D PPT 输出与审查 Skill 管理

### 8.1 8D 报告 PPT 生成

D8 关闭后，用户可一键生成 8D 报告 PPT（python-pptx），包含封面 + D1-D8 各页 + 联动附录（根因验证证据附件）。

**数据流**：

```
用户点击「生成 PPT」→ POST /api/capa/{id}/ppt-export
  ├── capa_ppt_service.generate_content()  → 从 capa_eightd 各 D 步字段组装 PptContent
  ├── capa_ppt_review_service.review_and_correct() → 规则校验 + 3 轮 LLM 审查闭环
  │     ├── 规则校验：_validate_ppt_content() 返回 issues，触发 regenerate-from-DB
  │     ├── 第 1 轮：LLM 审查内容质量 → 返回 issues + suggestions
  │     ├── 第 2 轮：regenerate_from_db() → 从数据库重新生成 PptContent（非 LLM 改写）
  │     └── 第 3 轮：LLM 最终审查 → 返回 review_status (skipped/passed/needs_review)
  ├── capa_ppt_service.render_pptx()     → 生成 .pptx 字节流
  └── 写入 capa_ppt_export 表 + AuditLog
```

**关键表**：

| 表 | 说明 |
|----|------|
| `capa_ppt_export` | PPT 导出记录（export_id、capa_id、factory_id、tenant_schema、generated_at、generated_by、version `YYYYMMDDTHHMMSSZ`、file_url 恒为 `None`、review_status、review_rounds、review_report JSONB、created_at） |
| `agent_review_skill` | 审查 skill 配置（skill_id、tenant_schema 租户隔离、`name` 固定为 `capa_ppt_review`、content Text、version、is_active、updated_by、updated_at、created_at；唯一性由 `COALESCE(tenant_schema, '')` 表达式索引保证） |

**权限**：
- 生成按钮：`canCreate('capa')`（L2，quality_engineer 及以上）
- 可见状态：仅 D8_CLOSURE / ARCHIVED 状态可见
- 管理页：`require_admin`（admin 角色专属）

### 8.2 审查 Skill 管理

审查 skill 是 LLM 审查的提示词模板，由管理员通过 `/api/admin/review-skills` 端点管理：

- **默认 skill**：迁移 seed 写入 `agent_review_skill` 表（name=`capa_ppt_review`），含 D1-D8 各页审查标准
- **租户隔离**：按 `tenant_schema` 支持租户级自定义 skill 内容；`name` 固定为 `capa_ppt_review`，未找到租户配置时回退到公共默认
- **操作**：管理员可读取/更新 skill（`GET /api/admin/review-skills`、`GET /api/admin/review-skills/{name}`、`PUT /api/admin/review-skills/{name}`，无 DELETE 端点）
- **去重**：按 `name` + `tenant_schema` 去重，租户自定义优先于公共默认

### 8.3 3 轮 LLM 审查闭环

`capa_ppt_review_service` 实现「审查 → 校正 → 再审查」的 3 轮闭环（v3：校正现含 LLM 改写）：

1. **审查**：调用 LLM 审查 PptContent 质量，返回 issues + suggestions
2. **校正**（分两类）：
   - 规则 issues（结构/数据缺口）→ `_correct_by_issues()` 重新查数据（`generate_content`）；残留短路 `needs_review`
   - LLM 内容建议 → `_correct_by_suggestions()` 调 LLM 改写各页 section 的 value（**仅呈现层，不编造数据、不动 linked/verification 落库事实**；结构不符回退原内容）
3. **最终审查**：LLM 确认校正后的内容，返回 `review_status`（`skipped`/`passed`/`needs_review`）

- **v4 事实真实性保护**：结构校验只能保证页/section/label 不变，无法保证 LLM 未篡改事实值。故**首轮即通过（无校正，内容 DB-faithful）→ `passed`；任何经 LLM 校正采用的内容 → 强制 `needs_review`** + 报告标注「需人工复核确认未编造数据」（守 §70「内容来自落库数据」/§101「不编造数据」）。校正回退原内容（结构不符/破坏规则/LLM 异常）不计为「校正过」，首轮通过仍可 `passed`。
- 内置规则校验残留 issues（结构/数据缺口，校正无法补全）→ `review_status="needs_review"` + 报告暴露 issues，短路不耗 LLM 轮次；LLM 未配置且无规则 issues → `review_status="skipped"`
- 校正 LLM 异常 → 不上抛 500：审查已产出报告，仅自动校正失败 → 回退原内容，最终 needs_review + 报告（保留用户可见信息）
- 审查 LLM 运行时异常（超时/鉴权/响应格式，非「未配置」）属故事 §92 FAILED 条件，不降级为 `needs_review`：异常上抛，API 层转 500 且不落 export 记录
- 审查结果写入 `capa_ppt_export.review_status` + `review_rounds` + `review_report`

---

## 9. 已知限制

| 限制 | 说明 |
|------|------|
| 测试覆盖持续完善 | 后端已迁移至 pytest（含 factory_id fixtures、多模块回归与 API 守卫测试），前端使用 vitest 覆盖关键工具与页面；部分历史模块仍需补齐 fixture |
| 浏览器会话撤销 | 访问令牌与刷新凭据共用会话 ID。每次业务鉴权核对当前租户、用户和数据库中的有效会话。退出或重放刷新凭据只撤销对应浏览器会话，密码重置或停用账号撤销全部会话。提交前已通过鉴权的请求可能继续完成。前端按身份代次协调刷新；CAPA 私有读取拒绝后不重放旧操作。 |
| 无登录限速 | 登录接口无速率限制 |
| 前端权限守卫不全 | `/knowledge-graph`、`/change-impact`、MES 路由无 `requiredModule` 守卫 |

---

## 10. 分层验收与发布边界

测试基础设施通过独立 SDK、backend、确定性 browser、frontend、显式 scanner/live 层执行；`make check`
组合 SDK、backend 与前端检查，不隐式调用真实模型或扫描器。SDK 分 unit（Python socket audit）、自有 loopback 和实际 wheel 隔离安装三层，独立解释器与零运行时依赖，不要求数据库或 backend requirements；Python audit 不等于 OS 沙箱。backend 层先离线构建当前 SDK wheel，再经专用资源变量显式传给 normal-policy HTTP fixture，不复用旧构建回执。每层根据实际选择、JUnit/hook计数、
退出码和过滤日志生成收据；显式gate的零选中、skip/xfail/xpass或缺失收据不得算成功。
backend保留未配置依赖的实际skip，不把它们记为passed。

公共迁移、pytest与受控fixture使用同一已核验PostgreSQL目标。核验涵盖容器完整ID、owner标签、
镜像、绑定地址/端口及数据库身份；localhost规范为IPv4，IPv6显式使用::1，libpq额外路由参数拒绝，
核验与实际两种驱动使用同一数字地址。known Python测试入口在应用导入前禁隐式dotenv；pure模式
不做collection探库并拒绝项目支持的网络/数据库入口，不冒称任意进程的OS沙箱。

普通/browser子进程无模型凭据或E2E_MODE回填；浏览器环境采用固定白名单并严格保留已验证的
显式Chromium路径。scanner固定镜像、随机自有Compose项目，先导出实际证据再teardown并核余量。
远端手动workflow仍要求main、冻结提交与显式管理员配置；本地门禁通过不代表远端已执行、生产已启用，
也不授权main更新或部署。当前接入与新鲜结果见[CI集成交接](development/agent-ci-integration-gates.md)。
现有SDK、正文/附件外发及业务写入的未实现部分仍按独立设计与阶段门禁推进。


### 模块门禁的租户迁移

公共迁移从安全主线的合并修订继续，租户迁移 `tv015_module_gate_evidence` 在自己的连接、事务、锁和版本表内复用同一批业务结构变更。迁移前比较已发布的旧结构，迁移后完整比较当前公共与租户业务结构。历史版本比较仅在公共侧还原明确记录的结构差异；发现额外对象、缺失对象或部分升级时停止。

### Oracle 发布控制器与 PR 预览

自动部署由默认分支上的受信任工作流读取 Test OpenQMS 的实际检查结果，验证受检提交、当前主线或 PR 合并引用、作者权限和收据计数。普通测试阶段没有部署凭据；部署阶段不在 runner 上执行 PR 的安装脚本、Makefile、迁移或应用导入。生产与预览使用独立 GitHub Environment 和绑定角色的 SSH 密钥；服务器接收器只允许固定操作并持有发布及操作锁。

部署运行器在隔离的 BuildKit 阶段下载已锁定哈希的 Python wheel 并离线安装，只取回运行库。生产构建校验受信的 Dockerfile 和依赖锁，外部镜像按摘要拉取。见[受信构建输入](oracle-automation.md#受信构建输入)。

自动化控制器与交互式生产包装器分开保存，执行同等环境和身份校验，通过 `make deploy-release` 串行控制目标身份、迁移、准确 CI 结果确认、初始化、预检和发布。应用操作在受资源限制的容器内执行。预览使用独立数据库、密钥、卷和私有网络，普通预览的 Web 容器只读挂载[本轮受信快照的 Caddy 配置](oracle-preview-setup.md)，R6 浏览器租约使用独立覆盖配置。发布前检查实际挂载路径和只读属性。生产 Caddy 的管理入口为容器内 Unix socket，预览路由经校验后重载。生产迁移前备份，应用发布失败按已锁定镜像恢复，不自动回退数据库。

实现与配置见 [自动部署指南](oracle-automation.md) 和 [服务器控制器](oracle-production-setup.md)。实现存在不代表服务器已安装或开关已启用；执行证据与剩余条件记录在 PROGRESS.md。
