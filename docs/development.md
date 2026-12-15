# 开发指南

> 受控任务附件（R4b-2）默认关闭、实际扫描与本地验收操作见[任务私有附件操作指南](development/agent-task-attachments.md)；该指南不构成生产对象存储或外发批准。

本文档面向 OpenQMS 的开发者，介绍项目约定、开发流程和如何添加新模块。

---

## 1. 后端开发约定

### 1.1 代码结构

```
backend/app/
├── api/           # 路由处理器（薄层）
├── services/      # 业务逻辑层
├── models/        # SQLAlchemy ORM 模型
├── schemas/       # Pydantic v2 请求/响应 schema
├── core/          # 安全、依赖注入、权限、工厂范围
├── state_machines/ # 状态机（FMEAState, EightDState 等）
├── main.py        # FastAPI 入口
└── seed.py        # 种子数据脚本
```

### 1.2 请求处理模式

```
API 层 (api/*.py)
  ├── 解析请求参数
  ├── 调用 Service 层
  ├── 捕获 ValueError → HTTPException
  └── 返回响应

Service 层 (services/*.py)
  ├── 业务逻辑
  ├── 数据库操作
  ├── 手动写入 AuditLog
  └── 抛出 ValueError（API 层转换）
```

**关键约定**：
- API 层不包含业务逻辑。
- Service 层手动写 `AuditLog`，不使用自动审计。
- 列表端点统一返回 `{ items, total, page, page_size }`。
- 错误通过 `raise ValueError("错误信息")` 抛出，API 层统一转换。

### 1.3 权限检查

```python
# API 层：使用 require_permission 装饰器
from app.core.permissions import require_permission, Module, PermissionLevel

@router.get("/", dependencies=[Depends(require_permission(Module.FMEA, PermissionLevel.VIEW))])
async def list_fmea(...):
    ...
```

### 1.4 数据库迁移

平台链使用 `alembic.ini`；租户链使用 `alembic_tenant.ini`，只能由持有维护排他锁的 `MaintenanceContext.run_migration` 注入原连接执行。不要以 ORM `create_all`、手工 stamp 或复制最新 public 历史替代租户链。既有 `tv001_business_snapshot` 保持不可变，新增业务表需同时提供 public 增量和租户独立增量。

测试租户重建默认只预览：在 backend 运行 `python -m app.cli.rebuild_test_tenants --inventory /path/inventory.json --compose-project <project>`。清单必须为 `{"test_only":true,"targets":[{"tenant_id":"UUID","slug":"slug","schema_name":"tenant_slug","generation":1,"status":"active"}]}`，不得包含凭据。只有明确需要丢弃测试数据时，才在非 production 模式及 `_test` 数据库设置 `ALLOW_TEST_TENANT_REBUILD=1`，追加 `--execute --confirm discard-test-data`；密码由交互提示读取。程序观察已存在的 backend 和 graph-worker 容器均已退出，并要求没有其他数据库客户端；它不停止服务或终止连接。失败或维护标记后需刷新精确清单再重试，普通 `resume_tenant` 不绕过重建失败证据。自动验收仅使用 fixture 创建并清理的独立数据库，不运行用户环境重建。

迁移文件为**手写**，不使用自动生成：

```bash
# 创建新迁移文件
alembic revision -m "add_new_table"

# 应用迁移
alembic upgrade head

# 回退一个版本
alembic downgrade -1
```

### 1.5 Agent 任务基础接口

R1 的用户入口为 `/api/agent/tasks`（创建、分页列表、详情、追加消息），管理员入口为 `/api/admin/agent-plugins`（注册、列表/详情、启停、轮换、长期 grant）。接口受 `AGENT_TASK_RUNTIME_ENABLED` 控制，默认关闭时返回 404。R2 已实现插件领取运行、能力发现、有序消息领取/确认、D4 元数据查询/receipt、事件/结果写入和用户历史结果读取，独立进程两轮查询和最终完整检查均已通过；状态见[R2 计划](superpowers/plans/2026-09-30-agent-readonly-metadata-integration.md)。具体权限见[权限参考](permissions.md)，R1 验收记录见[R1 计划](superpowers/plans/2026-09-26-agent-task-plugin-runtime-foundation.md)。

注册和轮换响应只提供一次安装 secret；查询 DTO 不返回 secret 或 hash。长期 grant 默认禁用，启用检查服务端能力目录，仅 DIRECT 上下文可生效；安装开关不改变 CAPA 默认 baseline 的 DENY 声明。管理员服务沿用调用方事务，API 显式提交；任务创建与消息追加由各自服务原子提交业务元数据及安全审计。消息成功响应表示已入队，R1 不向插件或模型交付正文。多租户测试必须使用真正绑定的 TenantSession，不能用公共 session 加 info 模拟隔离。

运行领取只接受安装 ID、安装 secret 与当前领取键，不接受用户、schema 或报告 ID。领取响应为任务/运行 ID、短期 token 与租约信息；后续调用用独立运行 token，每次重查当前权限和租约。示例链路使用一次性合成数据和服务端测试声明；部署可信策略默认空，插件 manifest 或请求头不能自行启用交付。

R3 用户 control 和插件 finish 接口已验收：请求不携带客户端授权或目标变更；在 INSTALL→TASK→RUN 锁内原子提交状态、凭据失效、活动指针和审计。完成/追加的两种真实提交顺序及末尾撤权已回归。检查点、严格有界 history 和最新安全检查点重开已验收；领取响应新增 accepted_message_seq/has_resume_checkpoint，活动窗口与安装目录已验收，最终受影响组72项通过且两阶段复核通过；统一侧栏已验收（78项聚焦测试及类型/构建通过）；控件读取最新观察的运行/epoch，网络重试保留原参数与键，目录拒绝立即撤回内容。独立样例已适配领取、历史输入、检查点与完成协议，真实 HTTP/进程及八个浏览器场景通过规格和质量复核；长串显示和取消时投递状态保留均已通过真实回归及独立复核；最终冻结后端2731 passed / 4 skipped / 3 xfailed / 2 xpassed、前端78项及类型/构建和专用E2E类型检查通过，一次性库已清理，见[R3 计划](superpowers/plans/2026-10-01-agent-sidebar-readonly-controls.md)。

### 1.6 独立 D4 元数据插件样例

本节保留 R2/R3 固定 worker 协议和夹具验收说明。正常配置下的 R4a 试用应使用安全凭据文件与固定 CLI，流程见[本地试用指南](development/agent-local-trial.md)，不能通过修改 DIRECT 或可信交付目录开放环境。

[独立插件](../backend/examples/readonly_8d_plugin.py)使用 Python 标准库，通过 HTTP 领取运行、确认按序消息、读取报告元数据，再以第一轮返回的报告 ID 查询验证记录。两份服务端 receipt 同时关联事件和 restricted 结果。样例读取规范 `D4_ROOT_CAUSE` 阶段，兼容旧验收数据的 `D4_ANALYSIS`。恢复时先按每页最多20条重读服务端已确认输入前缀，再领取新消息，不重复 ACK；消息正文不作为代码或业务命令执行；元数据统计不能确定根因或替代证据审查。

运行配置通过环境提供，样例不接受初始报告选择器或用户 token：

| 环境变量 | 用途 |
|---|---|
| `OPENQMS_API_BASE_URL` | 仅 loopback HTTP/HTTPS origin，不带路径、查询、片段或用户信息。 |
| `OPENQMS_INSTALLATION_ID` | 注册后的安装 UUID。 |
| `OPENQMS_INSTALLATION_SECRET` | 一次提供的安装 secret。 |
| `OPENQMS_CLAIM_KEY` | 当前租约领取的稳定键，默认 `readonly-8d-v1`。 |
| `OPENQMS_TENANT_SLUG` | 可选开发租户路由；不是权限或可信部署声明。 |
| `OPENQMS_READONLY_CHECKPOINT` | `off`（默认）或 `save`；保存当前服务端来源与已确认位置。 |
| `OPENQMS_READONLY_FINISH` | `off`（默认）或 `completed`；先排空输入，再请求完成，竞争追加时安全拒绝。 |

配置后从仓库根目录执行 `python backend/examples/readonly_8d_plugin.py`。样例忽略代理环境并拒绝所有 HTTP 重定向，仅输出成功记录 UUID 和完成状态；失败输出固定信息，不输出密钥、token、消息或错误响应正文。事件、结果与检查点键在后续 epoch 加入轮次，首轮键保持兼容；同一活动 epoch 再次启动命令不等于恢复任意内部流水线状态。历史输入最多1000页，完成模式的新输入最多1000批；默认只领取一批。正式目录仍为 DENY，默认开关关闭；[原进程测试](../backend/tests/e2e/test_readonly_agent_process.py)和[恢复/浏览器测试](../backend/tests/e2e/test_agent_readonly_resume_process.py)只在完整的一次性租户内配置服务端合成声明，最终证据见[R3 计划](superpowers/plans/2026-10-01-agent-sidebar-readonly-controls.md)。

浏览器验收由后端 pytest 夹具启动自己的后端、Vite 和插件子进程，使用分配的本地端口与[专用 Playwright 配置](../frontend/playwright.agent.config.ts)，不调用共享 E2E 初始化、重置或容器生命周期。须预先安装前端依赖、Playwright 与 Chromium；以 `OPENQMS_AGENT_BROWSER_EXECUTABLE` 指定已安装浏览器路径，缺失时明确失败，不自动安装或跳过。使用本节前述一次性库 runner，从 `backend/` 传入 `./tests/e2e/test_agent_readonly_resume_process.py ./tests/e2e/test_readonly_agent_process.py -q -rs`；另在 frontend 执行 `node_modules/.bin/tsc -p tsconfig.e2e.json`。验收未配置模型凭据：既有 D4 推荐接口的“LLM 凭据未配置”422提示保留，验证记录接口要求200；不将该提示认定为只读 Agent 失败。

### 1.7 正常配置的元数据本地试用

R4a 已实现严格启动策略、服务端精确 profile、正常管理员 grant/用户目录/固定目标创建、绑定 JWT/期限、回环早期入口检查、永久 epoch 撤销和固定 stdlib 启动器。只在 dev、可信本地主机、回环单 worker 和无代理信任前提下试用；默认开关及 baseline DENY 不变，无迁移、正文/附件、模型或业务写能力。`python -m app.cli.agent_local_trial` 提供 `check-policy`、`run`、`revoke`，不直接访问数据库或持有维护权限；安装密钥和管理员 JWT 从独立安全文件读取，不放 argv/日志。正确注册、精确声明、自有重启、有限 grant、到期/轮换与暂时 disable/永久 revoke 语义见[操作指南](development/agent-local-trial.md)。

正常配置的进程与浏览器夹具使用实际 API、固定 CLI、自有迁移库、分配端口和 Chromium。浏览器生命周期用例已并入 Agent 产品门禁。常规回归执行当前支持的用例，显式设置 `OPENQMS_AGENT_PRODUCT_FULL=1` 时执行完整产品门禁。旧八个专项场景继续由 `readonly-sidebar.spec.ts` 运行。 [进程专项](../backend/tests/e2e/test_agent_local_trial_process.py) · [浏览器门禁](../backend/tests/e2e/test_quality_agent_product_browser.py) · [R4a 台账](superpowers/plans/2026-10-02-agent-metadata-local-trial.md)

### 1.8 员工内部 D4 受限正文候选

`CAPA_D4_TEXT_PREVIEW_ENABLED`默认false，只控制普通员工 availability/preview/version三个端点；关闭在租户/body/DB前404，不改变R4a运行开关、目录或固定worker。`capa_current_access`共享当前namespace/身份/对象规则，旧运行时钩子保持；纯redactor不读数据库/网络，正文快照预算先于加载，明确FMEA源当前权限和版本独立复核，成功只写不含词语/文本的审计。短期候选固定restricted，不得到降敏、原文例外、插件/模型/发布许可。

员工从D4页显式生成，只读弹窗以纯文本展示并按2秒/最长30秒撤回机制检查。成功接口只读取三个批准字段；不把验证结论/方法/人员/附件纳入正文快照。新路由专属校验映射避免默认422回显输入；Axios对固定preview路径不注入factory参数、不401刷新重发私密词。操作限制见[指南](development/capa-d4-text-preview.md)，具体证据见[实施台账](superpowers/plans/2026-10-06-capa-d4-text-redaction-foundation.md)。新浏览器夹具选择`d4-text-preview.spec.ts`，同样使用自有完整迁移库、分配端口和已安装Chromium，既有两个Agent脚本仍显式选择。

---

## 2. 前端开发约定

### 2.1 代码结构

```
frontend/src/
├── api/           # Axios 实例 + 按模块的 API 函数
├── components/    # 布局组件（AppLayout）+ 共享组件
├── hooks/
│   └── usePermission.ts  # 权限钩子
├── pages/         # 按模块组织的页面组件
├── store/
│   └── authStore.ts      # Zustand auth 状态
├── types/
│   └── index.ts           # 全局 TypeScript 接口
├── utils/
│   ├── fmea.ts             # AIAG-VDA AP 查找表
│   └── fmeaTable.ts        # graph↔spreadsheet 转换
└── App.tsx        # 路由定义 + ProtectedRoute
```

### 2.2 路由注册

新模块需在 `App.tsx` 中添加路由，并使用 `ProtectedRoute` 设置模块守卫：

```tsx
<Route path="/my-module" element={<ProtectedRoute requiredModule="my_module"><MyModulePage /></ProtectedRoute>} />
```

### 2.3 权限钩子

在页面组件中使用 `usePermission` 控制按钮和表单的可见性：

```tsx
const { canView, canCreate, canEdit, canApprove } = usePermission();

// 隐藏创建按钮
{canCreate("fmea") && <Button onClick={handleCreate}>新建 FMEA</Button>}

// 禁用输入框
<Input disabled={!canEdit("fmea")} />
```

### 2.4 API 客户端

每个模块在 `api/` 目录下创建独立文件：

```typescript
// api/myModule.ts
import client from './client';

export const listMyModule = (params: any) => client.get('/api/my-module', { params });
export const getMyModule = (id: string) => client.get(`/api/my-module/${id}`);
export const createMyModule = (data: any) => client.post('/api/my-module', data);
```

### 2.5 构建与检查

```bash
cd frontend
npm run build    # TypeScript 类型检查 + Vite 构建
npm run lint     # ESLint 检查
npm run dev      # 开发服务器（:5173，代理 /api → :8000）
```

---

## 3. 添加新模块

### 3.1 后端步骤

1. **创建模型**：在 `models/` 下创建 `my_module.py`，继承 `Base`。
2. **注册模型**：在 `models/__init__.py` 中导入并添加到 `__all__`。
3. **创建 schema**：在 `schemas/` 下创建 `my_module.py`，定义请求/响应 schema。
4. **创建 service**：在 `services/` 下创建 `my_module_service.py`，实现 CRUD + AuditLog。
5. **创建 API**：在 `api/` 下创建 `my_module.py`，定义路由。
6. **注册路由**：在 `main.py` 中 include_router。
7. **添加权限模块**：在 `core/permissions.py` 的 `Module` 枚举中添加 `MY_MODULE = "my_module"`。
8. **创建迁移**：`alembic revision -m "add_my_module_tables"`，编写表创建 SQL。
9. **添加权限数据**：在迁移中为每个角色分配 `my_module` 的权限等级。
10. **前端同步**：在 `usePermission.ts` 的 `ModuleKey` 类型中添加 `"my_module"`。

### 3.2 前端步骤

1. **添加类型**：在 `types/index.ts` 中定义接口。
2. **添加 API**：在 `api/` 下创建模块 API 文件。
3. **创建页面**：在 `pages/` 下创建 `myModule/MyModulePage.tsx`。
4. **注册路由**：在 `App.tsx` 中添加路由 + `ProtectedRoute`。
5. **添加菜单**：在 `components/layout/` 中添加侧边栏菜单项。

---

## 4. 测试

### 4.1 日常检查

后端使用 pytest，前端使用 TypeScript/Vite 与 Vitest。常规一致性检查从仓库根目录运行：

```bash
make check-sdk SDK_PYTHON_BIN=/absolute/path/to/developer-venv/bin/python # 独立 SDK 三层
make check-backend SDK_PYTHON_BIN=/absolute/path/to/developer-venv/bin/python # 已核验 PostgreSQL + 当前 SDK wheel
make check-frontend-tsc  # 类型检查
make check-frontend-build # 生产构建
make check SDK_PYTHON_BIN=/absolute/path/to/developer-venv/bin/python # SDK + backend + tsc + build
```

指向 `main` 的 PR 和 `main` 推送使用[模块门禁](e2e.md#模块门禁)。本地 `make check-backend` 继续执行完整后端技术回归，`make check-browser` 可单独运行浏览器专项。

SDK 的 `SDK_PYTHON_BIN` 默认 `python3`，与 backend 的 `PYTHON_BIN` 独立；须由调用者提供 Python ≥3.11、pytest、pip 与实际 setuptools==79.0.1，检查入口不会安装或放宽构建版本。`check-sdk-unit`、`check-sdk-loopback`、`check-sdk-wheel` 可独立执行，无数据库/backend requirements 依赖；`check-sdk` 聚合三层。backend 检查先离线构建当前源码 wheel，验证构建 JSON 返回的实际路径和 SHA256，再用专用 `OPENQMS_SDK_WHEEL` 传给真实 HTTP fixture；缺 wheel 不 skip。构建/安装与测试证据写入本次私有子目录，可通过 `SDK_ARTIFACT_ROOT` 指定父目录。详见[SDK 使用与安全边界](../sdk/python/README.md)。

`make check` 不隐式运行 Chromium、真实 provider 或 ClamAV。后端层只允许 `not ci_browser and not ci_r5_native
and not live_provider and not real_scanner`；graph worker/projection 的既有两项排除仍由
Make 参数显式传递。可通过 `python scripts/check-ci-pure.py ./tests/ci/ ./tests/e2e/test_capa_outcome_runner.py -q -rA` 运行 CI 基础设施纯测试。pure 模式要求
collection 不探测数据库，误用 DB fixture 明确失败而非转成 skip；导入前禁隐式 dotenv，
并对 Python 网络及项目已知数据库入口设置拒绝保护，已知 pytest 子进程沿同一 bootstrap。
这不是任意 shell、Node、原生代码或不可信程序的通用 OS 网络沙箱，不得据此执行未知外部程序。

前端依赖使用 `npm ci`，变更锁文件后须在 CI 的 Node 20/npm 10 环境复验；不能以已有 `node_modules` 的构建通过代替干净安装。发布诊断 `doc-gate-preflight` 和迁移 `deploy-migrate` 保留调用方 `SECRET_KEY`，未提供时不生成空值覆盖 `.env`；仅在调用方未提供非空密钥时接受显式 `PYTEST_SECRET_KEY` 作为旧接口兼容，不在这些入口新增生产默认密钥。

### 4.2 分层验收资源与边界

`make check-browser` 使用 `ci_browser and not live_provider and not real_scanner`，
要求已安装项目 Chromium；`make check-live` 只选择 `live_provider`，必须显式授权，
普通任务不能把 `E2E_MODE=false` 当作关闭开关。分层入口（含独立 scanner）及本地 registration 格式见
[E2E 指南](e2e.md#ci-分层验收task-7)。调用方在 Make 之前设置禁止 group/world 写入的 secret-free
`OPENQMS_TEST_RESOURCE_FILE` 和同一 loopback `TEST_DATABASE_URL`；本地若同时提供
`PG15_CONTAINER`，必须匹配登记的容器名称或完整 ID，不能借用 CI metadata。SDK
`OPENAI_BASE_URL` / `ANTHROPIC_BASE_URL` 必须移除而非置空，应用 provider 配置仍
显式禁用。不得由旧注册、
`run-owned.py`、固定 `/Users/` 路径或环境文件推断资源。

本地资源核验在 Docker inspect 或 DB I/O 前拒绝额外的 `PGHOSTADDR`、`PGSERVICE`、
`PGSERVICEFILE`、`PGSYSCONFDIR` 和 `PGOPTIONS`，实际 libpq 连接还固定数字回环地址。
`localhost` 使用 IPv4 回环；仅 IPv6 的实例应显式使用 `::1`。普通测试迁移前置与测试 recipe
共用测试专用 `SECRET_KEY` fallback，并保留调用者显式值；`doc-gate-preflight` 和
`deploy-migrate` 则必须显式提供实际 `SECRET_KEY`，不继承测试 fallback 或旧 `PYTEST_SECRET_KEY`。
本说明不授权执行部署命令。

本地 source export 只复制当前 tracked present source 与明确列出的 CI 实现文件，
不复制 `.git`、`.env*`、`.superpowers`、`.codegraph`、cache、`node_modules` 或旧 owned
registry；用 SHA-256 manifest 冻结后在 export 内 `npm ci`。普通/provider 凭据保持空，
`PYTHON_BIN` 可指向操作者提供的解释器但不写入源码。收到安装脚本/浏览器缺失阻止时，
记录为 BLOCKED 并继续可以运行的 backend/静态检查，不能绕过为升级依赖或浏览器下载。

runner 仅发布已脱敏的 receipt/log；原始 JUnit/hooks 与配置文件保持私有。各 job 通过专用
`OPENQMS_TEST_ARTIFACTS`、`always()` 保留成功和失败的实际收据，而非状态包装；scanner
在 teardown 前导出过程证据并另记清理观察，summary 校验冻结 SHA 与实际计数。可选
`LLM_TIMEOUT` 缺省/空值为 30 秒，显式配置仍严格限制 1–120。receipt 必须记录
命令、退出码、selected/passed/failed/errors/skipped/xfail/xpass/deselected/warnings 和
清理范围。确认虚构 sentinel 不在 Node allowlist 或待上传产物后才能发布。不要停止、
删除或 prune controller 保留的 container/volume；只清理本次创建的 runner artifact。

### 4.3 GitHub 自动与手动层

普通后端在两个独立 PostgreSQL job 中按完整测试模块分组，汇总检查仍为 `backend-tests`；本地省略 `BACKEND_SHARD` 时继续运行完整集合。可信 base 分类器允许既有文档与严格受限的公共首页展示改动跳过完整后端，前端类型、构建和浏览器检查继续运行。分组、失败门禁、计时口径与本次验收见[后端 CI 优化记录](development/backend-ci-optimization.md)。

Chromium jobs（自动 browser-protection、手动 live-capa/scanner）固定 `ubuntu-24.04`，避免 `ubuntu-latest` 升级到当前 Playwright 不支持的系统。SDK 默认端点的无网络测试使用各 SDK 的公开默认 HTTP client 及其匹配 transport，不能把旧 `httpx` 对象注入已切换 `httpx2` 的 SDK；仍须严格校验官方 URL、移除 ambient override 并禁止真实请求。

验收子进程实时输出逐用例 start/finish 诊断，只含源测试标识和序号，不包含参数 ID/正文。父进程验证精确 JSON 结构与连续配对序列，重新构造并脱敏后才镜像到控制台，拒绝前缀碰撞、捕获输出回放和嵌套进度；这不是身份认证或成功收据。单用例120秒未完成时 pytest 保存线程堆栈，**不**因此跳过、提前通过或延长执行上限。超时取消必须核对最后 start/finish、堆栈和实际计数，不得将缺失最终收据当成通过。

自动 job 使用无密钥 main push 与 main PR（功能分支 push 不再重复触发；未开 PR 的功能分支也不运行 Test OpenQMS），`contents: read`、checkout
`persist-credentials: false`。`workflow_dispatch` 的 live/scanner 只在 `main`，固定
选项和 main-only 预检：先检查 event/ref/gate 并冻结 main SHA，才由下游 job
使用该 SHA。workflow_dispatch 文件必须先正式进入默认分支 main；仅 live job 使用 `ci-acceptance` Environment 与模型配置，scanner 不读取
模型密钥且不依赖该 Environment。Environment 审批者、允许的 main 与测试配置由管理员在 GitHub 配置；
代码不读取本地 credential、不创建 Secrets/Environment/branch protection。未实际 push
或 dispatch 的 GITHUB_AUTO/GITHUB_MANUAL 不是 PASS，分别保留 BLOCKED 或
NOT_REQUESTED。

---

## 5. 提交规范

```
<type>(<scope>): <subject>

<body>
```

类型：`feat` / `fix` / `docs` / `refactor` / `test` / `chore`

示例：
```
feat(fmea): add DFMEA generation rules engine
fix(capa): fix D7/D8 transition permission check
docs(permissions): update permission matrix for new modules
```
