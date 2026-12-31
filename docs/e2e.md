# E2E Test Suite

业务验收使用已确认的模块门禁。模块专用种子在独立的 Docker Compose 项目中执行，逐模块重置测试环境。单元、迁移、并发、权限内核及独立场景继续通过技术回归入口运行。

## 隔离测试接口

生产镜像在构建时移除测试路由并写入生产标记。生产 Compose 固定 `OPENQMS_PROFILE=production`，
应用在初始化时拒绝测试模式和测试密钥。租户模式不决定部署用途。

只有隔离的 E2E 项目使用 `OPENQMS_PROFILE=e2e`、`E2E_MODE=1` 和每次运行独立的
`OPENQMS_E2E_TOKEN`（32 个随机字节的小写十六进制表示）。模块门禁和 `make e2e-up` 自动生成；
单独运行前端用例请用 `make e2e-run TEST_ARGS=...`。仅 Node 侧测试客户端向种子和清理接口发送
`X-OpenQMS-E2E`。不得将其写入前端包、日志或固定环境文件。清理仅允许既有 CAPA 用例前缀和
DF11、PF-GATE 用例生成的编号。完成测试后按项目原有流程回收隔离环境。

## 模块门禁

```bash
make list-module-gates
make check-module-gates
make check-module-gates MODULE=control-plan LAYER=backend
make e2e MODULE=account-access
python3 scripts/module_gates.py --collect
```

`make check-module-gates` 按已登记模块运行后端、适用的前端单测和 Chromium。选中的门禁失败时命令返回非零，其余模块继续执行。用 `MODULE` 选一个模块或直接调用脚本，重复传入 `--module` 选多个。

浏览器门禁从 [contrast.ts](../frontend/e2e/fixtures/contrast.ts) 导入 `test`。默认页面在点击、内容更新和颜色过渡结束后自动检查文字对比度，范围包括弹窗、抽屉和异步返回的数据。额外会话在首次导航前调用 `await watchContrast(await context.newPage())`。发现问题时，用例会报告元素标识、文字颜色、背景色与对比度。

这项检查针对明显的文字不可读问题。它按层合成纯色和半透明背景，浅底（相对亮度大于 0.35）要求至少 4.5:1，其他背景至少 3:1。8D-04 另行检查导入后的四类快照、导入按钮和选中菜单，均要求至少 4.5:1。可用 `make check-module-gates MODULE=capa-8d LAYER=browser` 复查。检查只覆盖走到的界面和可见 DOM 文本，不判断禁用控件、图片、渐变背景、SVG、画布、文字遮挡或裁切。新增交互仍需编写实际点击和结果断言。

同一套浏览器门禁还会运行[布局检查](../frontend/e2e/fixtures/layout.ts)。点击、调整窗口或内容更新后，等待布局稳定，检查页面横向溢出、当前弹窗或抽屉越界、可见操作控件和标题的文字溢出及中心点遮挡。弹窗打开时仅检查前景层。表格或表单内部滚动、主动省略的文字、下拉菜单覆盖及抽屉进出动画应与实际遮挡区分。检查使用 DOM 几何尺寸和点击命中结果，不覆盖任意像素重叠、图片或画布内部文字。

复查时运行 `make check-module-gates MODULE=quality-workbench LAYER=browser` 和 `make check-module-gates MODULE=iqc LAYER=browser`。WB-01 在 390 像素宽的窗口中打开并关闭导航，在 1024 像素宽的窗口中添加组件后取消。IQC-01 在 1280×720 窗口中打开长表单，检查滚动前后的底部操作并取消。新增交互仍需验证关键内容和按钮可用，避免只断言弹窗存在。

[账号权限 AUTH-06](../frontend/e2e/specs/m1-core/account-access-gates.spec.ts) 在编辑弹窗完全展开后打开工厂下拉菜单，确认菜单完整位于视口内。选择工厂并关闭菜单后，核对授权预览中的新增和保留范围。

按钮交互通过模块用例验证。运行 `python3 scripts/module_gates.py --module quality-workbench --module account-access --module msa --layer browser`，按需保留对应模块。用例等待请求、控件状态和业务结果，分别检查以下行为。

- [工作台](../frontend/e2e/specs/m1-core/quality-workbench-gates.spec.ts)延迟布局写入，双击「完成」或「恢复默认」只发一次 PUT。模拟写入失败后可重试，模拟组件刷新失败时能分辨布局已经保存。
- [账号与集成](../frontend/e2e/specs/m1-core/account-access-gates.spec.ts)先模拟加载和保存失败，再通过隔离后端保存审查标准，重载页面核对草稿内容。ERP 批次追溯使用模拟响应检查空输入、连续回车、失败重试及修改批次后清空旧结果，不连接外部 ERP。
- [MSA](../frontend/e2e/specs/m1-core/msa-gates.spec.ts)使用隔离库中的量具和研究，检查输入、搜索按钮、回车、请求失败与恢复，以及编辑和查看入口。运行 `make check-module-gates MODULE=msa LAYER=backend` 复核授权和分页。

业务写入门禁在隔离数据库中执行。用 `python3 scripts/module_gates.py --module quality-goal --module msa --module control-plan --layer browser` 复查操作，改用 `--layer backend` 核对权限、状态、审计与关联数据。

- [质量目标](../frontend/e2e/specs/m1-core/quality-goal-gates.spec.ts)核对目标编号、版本、取消、重复确认和失败重试。延迟请求后放行真实写入，只有驳回重试场景的首次失败使用模拟响应。另一会话撤回重提后，旧弹窗不能驳回替代版本。
- [MSA](../frontend/e2e/specs/m1-core/msa-gates.spec.ts)核对删除取消时没有请求、双击确认只删除一次，随后独立读取研究和量具。已完成的研究不提供删除按钮。删除受限时要显示可读原因并保留记录。
- [控制计划](../frontend/e2e/specs/m1-core/control-plan-gates.spec.ts)在控制行关联量具后尝试删除，重读计划确认关联仍在。清理测试数据先解除草稿关联，再删除测试量具。

此前通用的账号、FMEA 和 CAPA 浏览器冒烟由对应模块门禁接管。账号导航和 PFMEA 建草稿、列表重开、推荐入口已纳入门禁。CAPA 真实阶段推进、AI 草稿和外部联动的独立验证沿用专项用例。

GitHub Actions 的业务测试以 [模块清单](../scripts/module_gates.py) 为准。对指向 `main` 的 PR 和 `main` 推送，`Test OpenQMS` 按以下方式执行。

| 任务 | 自动执行内容 |
|---|---|
| `backend-gates` | 核验、迁移独占测试库，一次运行全部登记模块的后端用例。按文件核对收集和执行记录，拒绝空模块、漏跑、跳过和失败。 |
| `frontend-checks` | 先运行 `tsc --noEmit`，通过后用 `npm run build:bundle` 执行 Vite 构建，再运行登记的 Vitest 用例。类型检查和构建各自保留日志与回执。 |
| `browser-protection` | 在独立测试库上运行完整 Agent Chromium 门禁，包含目标场景。 |
| `module-browser` | 将 19 个 Compose 模块分给 4 台独立运行器并行执行，各组内逐模块重置测试数据。 |
| `backend-tests` | 汇总后端与 Compose 结果，核对本次提交、模块列表、执行命令及计数，发布部署所需的 API 回执。 |

本地单独构建和 Docker 镜像构建继续用 `npm run build`，该命令包含类型检查。仅在已通过类型检查的同一份代码上使用 `build:bundle`。

内审报告的[前端回归](../frontend/src/pages/internalAudit/InternalAuditDetailPage.test.tsx)覆盖先载入发现项、后打开“审核报告”的顺序。用 `python3 scripts/module_gates.py --layer frontend --module internal-audit` 检查首次绘图和卸载清理。手工验收时，另在浏览器核对饼图与发现项计数、SPC 主图和副图的控制线。新增图表类型或组件时，在 [ECharts 入口](../frontend/src/config/echarts.ts) 按需注册。

Compose 按模块名排序后轮流分给各组，同一模块的种子、用例和清理始终在同一台运行器上执行。单组失败时，其余组继续执行，最终由 `backend-tests` 拦截失败。Agent 浏览器门禁独立运行。

本地可用 `python3 scripts/module_gates.py --compose-browser --shard 1/4 --list` 查看第 1 组，去掉 `--list` 可复跑该组。省略 `--shard` 时仍按原顺序执行所有 Compose 模块。同一宿主上的各组共用固定端口，请依次运行。

可信基线策略继续决定是否允许跳过。无需预览回执时，符合白名单的文档或展示改动可跳过后端，纯文档还可跳过 Compose。需要执行后端时，旧路由返回的技术分组仅作为分类信息。另保留分支保护及部署要求的 SDK 三版本、Oracle 自动化和 PR 文档检查。

自动业务测试不再包含清单以外的技术回归。按改动另跑 `make check-backend`（含迁移、权限、并发和进程测试）及 `make check-browser`（含只读恢复、CAPA 与 D4 专项）。D8 发布前预检仍可单独运行 `make doc-gate-preflight`。[调整前的分支、用例与耗时盘点](development/ci-inventory-2026-12-14.md)

R7 自动模式与 Agent、CAPA-8D、DFMEA、PFMEA 共同验收。[适用文件门禁](../backend/tests/capa_8d_gates/test_impact_mappings.py)检查直接关联、零件及图纸、策划项目、量产控制计划、批准范围、并发旧版本与撤权。宿主名单中的同线文件未经业务确认不得生成评估。业务确认后仍需宿主逐文件登记和精确授权。对 PPAP 撤权、批准版变化和解除关联分别检查自动评估范围。Chromium 从报告逐份确认，进入指定修订页后核对 D5、原控制及调整建议，确保未串入另一份文件的建议。单类用例验证正式采纳后自动评估、重复扫描、拒绝空理由、批准换版和旧决定留存。混合场景在 Chromium 中观察两份建议，分别待核实和决定更新，人工进入编辑器开启修订，最后撤回来源权限。刷新不发起任务。决策专项同时检查临时故障恢复、并发写入、换版后的显式确认和审计。

[混合评估专项](../backend/tests/services/agent_runtime/test_fmea_decisions.py)要求两个 Pi 进程都到达模型调用处，保持过程评估未返回，验证设计建议先发布且再次巡检不会重复执行。[并发名额测试](../backend/tests/quality_agent_gates/test_assistant_permission_contract.py)与[运行时测试](../backend/tests/services/agent_runtime/test_pfmea_impact_runtime.py)覆盖租户或全库只剩一个名额、执行人繁忙、取消时等待清理、同类型文件排队。真实模型复验按同一报告的两次上游请求的时间交集判断是否真正并行，单独记录首份和全部可读耗时。

原手动 PFMEA 试点继续单独回归。以独占 PostgreSQL 和本地合成模型走员工接口，验证真实 Pi 执行、多页批准快照、逐措施建议、撤权和 Pi 不可用时零模型调用。真实 Chromium 验证工程师发起、普通读者审阅以及证据撤权。建议生成前后的正式 8D 与 PFMEA 保持一致，默认关闭时侧栏不出现入口。按本节配置测试数据库与 Pi 后，可从 backend 运行 `python -m pytest -q tests/e2e/test_r7_pfmea_impact_process.py tests/e2e/test_r7_pfmea_impact_history_race.py tests/e2e/test_r7_pfmea_impact_browser.py tests/services/agent_runtime/test_fmea_decisions.py`。R7 合成试点凭据和数据只在测试环境中使用。

Compose 模块门禁可以在未配置 Agent 附件测试的情况下运行。附件测试由其专项入口生成并传入专用随机值。

涉及 Excel 的浏览器用例会在运行 Playwright 的主机上独立读取下载文件。CI 在运行门禁前，为主机 Python 安装 `backend/requirements.txt` 固定的 `openpyxl` 版本。

根工作区后端门禁使用已经迁移的独立库。先提供匹配的 `TEST_DATABASE_URL` 和 `OPENQMS_TEST_RESOURCE_FILE`，可用 `make check-test-db` 准备数据库。列出和收集用例无需数据库。Chromium 自动启动模块专用容器并加载对应种子，使用本地 E2E 端口 `5433`、`8001`、`5174`，运行后清除本次创建的容器和数据卷。

用 `make check-module-gates MODULE=complaint-rma LAYER=browser` 验证[客诉与退货结案](../frontend/e2e/specs/m1-core/complaint-rma-gates.spec.ts)。CQ-06 检查仅回复的客诉禁用关闭按钮。CQ-14 填写相同的实收和处置数量及结论，留空两项凭证编号，确认两个字段均提示无效且未提交关闭请求。两项负例均通过新连接回读原状态和空结案时间。接口直接提交缺失凭证的拒绝行为由[后端 CQ-14 门禁](../backend/tests/complaint_rma_gates/test_rma_contract.py)验证。

Agent 门禁默认从当前检出运行。Chromium 依赖经过归属核验的独立库，使用 `TEST_DATABASE_URL` 和 `OPENQMS_TEST_RESOURCE_FILE`。按需用 `AGENT_GATE_ROOT`、`AGENT_TEST_DATABASE_URL` 和 `AGENT_TEST_RESOURCE_FILE` 指定独立的运行时环境。 [Agent 门禁与验收结果](user-stories/US-E2E-08-quality-agent/quality-agent-human-gates.md)

R6 合流后的 Agent Chromium 门禁沿用统一入口，旧试点的撤权检查并入 AG-11、AG-20、AG-22 的联合用例。撤权时清除已展示内容和已选任务，并验证员工直连原请求会被拒绝。R6 的切换、候选确认和兼容读取仍由专用浏览器与服务测试覆盖。

[R6 共享租约](shared-test-queue.md#r6-报告聊天签收)的账号和浏览器授权另有三组检查。根目录运行 `python3 -m pytest -q tests/test_r6_linux_preview.py tests/test_oracle_shared_test_remote.py tests/test_pr_preview_acceptance.py`，在已登记隔离库的 backend 目录运行 `python -m pytest -q tests/test_r6_preview_accounts.py`。安装 Playwright Chromium、OpenSSL 并在本机备好 `caddy:2-alpine` 后，根目录运行 `node frontend/e2e/r6-preview-access.mjs`。此项用临时 HTTPS 入口和回显服务检查公开登录、未授权拒绝、过期、退出及重新授权，不调用真实模型。网页操作与最终人工签收仍需在本轮真实租约验证。

本地 Agent 后端使用 Node 22.19 或以上版本。先在仓库根目录执行 `npm ci --prefix backend/pi-agent --omit=dev --ignore-scripts`。在已登记的隔离测试环境从 backend 执行 `python -m pytest -q tests/services/agent/test_pi_agent.py tests/services/agent/test_harness_loop.py`，检查真实 Pi 进程的多工具顺序、等待、撤权和回执重试。移除 Pi 的反例使用临时空目录，必须在零模型调用时失败。受管 D4/D5 的浏览器场景使用真实 Pi 与合成模型，不能代替真实模型验收。

在上述隔离环境从根目录执行 `python scripts/module_gates.py --module agent --module capa-8d --layer backend`，并分别运行 `--layer frontend` 和 `--layer browser`。[AG-25](user-stories/US-E2E-08-quality-agent/quality-agent-human-gates.md#ag-25-从执行到员工可核对的结果) 用真实 Pi 与合成回复测试公共交付。真实模型另在独占环境用同一份合成 8D 完成 D4 候选、工程师确认、独立验证和来源证明，D5 等待补充后继续。逐项核对工作流、业务记录、重启后读回、无权账号拒绝和模型审计。禁止以推理次数或任务结束替代员工可见结果。

[AG-26](user-stories/US-E2E-08-quality-agent/quality-agent-human-gates.md#ag-26-长推理进度与撤权) 在模型持锁时并发读取进度，并在首次可撤权时验证拒绝交付。前端用虚拟时钟覆盖 60 秒等待、超时、断网、恢复和自动展示。真实模型验收应同时轮询原任务，记录请求耗时，区分等待员工补充和实际连接故障。

登录后从任一主布局页面点击顶部工具栏的「AI 助手」，应打开同一个右侧对话窗口。助手入口不得遮挡表格操作或工作台的重试按钮。打开或切换页面不得自行请求模型。运行 `make check-module-gates MODULE=agent LAYER=frontend` 检查助手和任务侧栏。按[助手权限表](permissions.md#ai-助手)复核以下场景。

- 仅有 `agent_task CREATE` 时可询问一般方法，不能检索内部案例。仅有 `knowledge_graph VIEW` 时可直接使用知识问答。两项都有时可切换模式，两项都没有时常规问答输入框禁用。撤权后不得交付受限回答或操作。
- 在有可用安装的 8D 报告同时要求查看历史和准备调查。核对 Pi 可组合操作，点击「前往 Agent 任务设置」与「Agent 任务」中的「以本报告创建任务」进入同一表单。提交前不得创建任务。切换报告后创建表单清空，已选任务仍绑定原报告。

进入 8D 时应显示当前单号和相应阶段的操作，离开后不再显示这份报告的信息。D4 和 D5 保留快捷入口，旧 DAG 推荐和旧 AI 草稿入口在 `legacy` 下也不应出现。点「AI 分析根因」或「AI 生成措施」后，在右侧查看进度、回答 Agent 的确认问题，并核对当前任务的结果。完成后分析过程应默认收起，点「查看分析过程」可回看。D4 分组核对支持依据、反对依据和待补充信息，全文替换时改动最终根因后必须重新核对差异。D5 展开单条依据不应自动选中措施。验收时应确认点击「是，填入 D4」或「是，填入 D5」前报告没有写入，写入后仍停留在当前步骤。D4 须独立录入验证，D5 可从报告核对实际采纳的措施。员工最终审核后在报告上点击「下一步」。原生合成浏览器的 `question-d4` 场景覆盖新发起入口、Agent 提问以及当前任务结果卡，服务测试继续覆盖写入权限和版本校验。

在已登记的隔离环境从根目录运行 `python3 scripts/module_gates.py --module agent --module capa-8d`。只复验 D4 浏览器交互可运行 `make check-module-gates MODULE=capa-8d LAYER=browser`。[8D-07](../frontend/e2e/specs/m1-core/capa-8d-gates.spec.ts) 使用两份 [PV-42 合成报告](../backend/tests/capa_8d_gates/seed_browser.py)。

- 工程师分别打开空记录与已有验证记录的 D4 报告，展开右侧助手。核对单号和阶段。等待至少两次验证列表 GET 成功，期间检查内容节点保留、卡片高度稳定、没有加载动画。禁用轮询也会失败。打开助手不应请求旧推荐或写业务数据。
- 任务运行时关闭时，页面不得请求 `/api/agent/tasks/availability`。关闭[正文脱敏候选预览](development/capa-d4-text-preview.md)时，能力接口应明确返回关闭，页面不请求报告级预览，全程检查控制台及 HTTP 错误。前端门禁另测旧服务缺少开关、启用后按报告授权、撤权清空和迟到响应不能恢复证据。后端门禁检查预览开关与模型配置相互独立。直接访问关闭的接口仍应返回 404，专项用例见 [预览 API](../backend/tests/api/test_d4_text_preview.py)。

R6 还应复核以下交互。运行 `python3 scripts/module_gates.py --layer frontend --module capa-8d`，并在已登记的隔离库中从 backend 运行 `python -m pytest -q tests/services/agent_runtime/test_r6_revision_feedback.py`。后者使用合成模型接收请求，验证处理流程、权限和保存结果。真实模型的措辞质量及共享站签收需另验。

1. 在抽屉底部输入“请精简，补充验证方法”，核对界面识别的方向，再点「重新生成」。也可按 Enter 发送，Shift+Enter 换行。只发送显示的修改方向，未识别或互相矛盾的要求不能提交。新增事实先在报告或 FMEA 维护。新一轮使用新任务，丢失创建响应后用原请求重试。D5 必须再次确认按现有资料继续。
2. 在同一个聊天窗口展开「查看报告历史建议」，核对各轮根因候选、措施建议、状态和来源。刷新报告后仍可从常驻入口查看，无需再次调用模型。撤销权限后旧内容应清除。
3. D4 确认后在「根因分析」核对正文，新增验证默认引用该正文。D5 空白报告应直接显示「新增措施」，不调用 AI 也能新建、取消和保存首条。之后在「永久纠正措施」统一查看采纳项和手工项。采纳后点「补充执行信息」，只传措施引用、版本及执行信息。点「新增措施」才手写新正文。两者均提交到 `corrective-actions`。更正后仍可在同一条查看执行信息。另用有历史正文的报告验证版本化 PUT 不含受限措施。见 [8D-07 与 8D-08](user-stories/US-E2E-01-capa-8d-closed-loop/capa-8d-human-gates.md)。
4. 填入 D4 后保持当前阶段，在「修改建议」输入「还有没有别的根因」，点击「重新生成」。核对新任务只发送固定方向和获准资料，已有根因及其确认记录不变，新假设待确认。重新打开已保存报告，在「AI 对话」提出相同问题，模型可建议「分析其他可能根因」。点击前没有新任务。未保存编辑、撤权或切换阶段不得沿用旧入口。
5. 核对单条假设、依据数量和折叠的分析过程。展开依据核对鱼骨图方向、5Why 的证据缺口及可证伪的检查，缺资料时不得编造。查看历史时当前结果不重复显示，D5 历史按需展开。确认成功后的首次刷新不应误报冲突，之后外部修改仍须重新核对。
6. 在 D4 先提交「通过」，再给这条验证补关联 FMEA 原因。进入 D5 后点击「AI 生成措施」，应在助手中核对来源。首次确认前不创建任务。确认后验证记录不变，只新增一份证明，重新读取批准配置并启动一次生成。重复点击、切换页面、撤权、材料或来源变化时不得沿用旧确认。放弃确认仍能手工维护。无批准模型时不请求验证详情。在已登记的原生隔离环境中从 backend 执行 `python -m pytest -q tests/services/agent_runtime/test_r6_d4_delivery.py -k d5_source_confirmation` 验证拒绝路径、合成模型交付与建议保存。

其他已有 AI 草稿入口的模块可复用 `frontend/src/test-support/assistantHandoffGate.ts` 验证人工交接。用例提供真实页面或组件的操作，并从受测边界读取记录快照。通用断言检查预览期间未写入、决定只产生对应的写入或取消效果，以及阶段推进须经独立操作。

- CAPA D3／D6 使用现有草稿预览。验证确认后只写当前字段，点击「下一步」才推进。D6 草稿确认不生成正式效果验证记录。
- PFMEA 验证批准或取消标题修订申请，原批准版本不变。SCAR 验证确认保存草稿，以及撤权被拒后仍无草稿。正式送审、审批和发单由各自的服务用例验证。
- `python3 scripts/module_gates.py --layer frontend --module capa-8d --module pfmea --module scar` 可执行这些前端门禁。前端用例用合成 API 响应验证交互，尚无聊天入口的模块继续使用现有草稿界面。

### FMEA 保存和创建失败

运行 `python3 scripts/module_gates.py --layer frontend --module dfmea --module pfmea`。共用列表与编辑器的回归用例归入 PFMEA。用合成响应检查以下行为。

- 创建返回 422 校验数组时，显示第一条有效提示，保留表单，不跳转。
- 保存返回表示状态或范围变更的普通 409 文本时，保留编辑内容并显示提示，不进入版本覆盖流程。
- 409 包含有效的最新版本号时，仍可查看差异，确认覆盖时提交该版本号。缺失或无效版本不能按版本 0 处理。

### 登录后窄屏

账号访问、质量工作台和 PFMEA 的浏览器门禁覆盖手机布局。320–390px 核对导航抽屉、产品线、AI 助手按钮和账号切换入口，以及标题和主操作的可达性。列表宽表、工作台编辑画布和 FMEA 编辑器在各自区域横向滚动，整个页面应保持视口宽度。PFMEA 窄屏向导通过步骤选择器回看已到达步骤，并保留继续流程所需的显式操作。

### 离线阅读人工门禁

在仓库根目录执行 `make human-gates-html`，用 Pandoc 从同名 Markdown 生成通用门禁页（已验证 Pandoc 3.13）。输出在 `docs/user-stories/US-E2E-*/` 原目录，按需生成，普通开发和自动门禁无需安装 Pandoc。

编辑 Markdown 后重新生成。生成页以首行标题命名浏览器标签，不额外标注确认状态。命令会更新带生成标记的本地页面，遇到同名无标记文件会停止，请先核对并备份个人改动。交付时保留相对路径及相关资料，接收方可直接打开 HTML。

[DFMEA 交互案例](user-stories/US-E2E-02-fmea-lifecycle/dfmea-human-gates.html) 和[管理评审历史对照](user-stories/US-E2E-05-quality-governance/management-review-human-gates.html) 单独保留，不会被覆盖。当前门禁要求和验收记录请查同名 Markdown。IQC 和内审的旧版失败明细可查 Git 历史中的 `eefb7874b`。

## Redis 专项

`make e2e-up` 默认只启动 PostgreSQL、后端和前端。E2E 项目不向宿主机发布 Redis 端口。`make e2e-down` 也会清理同一测试项目中旧版或手动启动的 Redis。

要从宿主机验证 Agent 短期记忆，先配置独立的后端测试库和测试环境，再从仓库根目录启动开发项目的 Redis。请确保本机 6379 端口可用。

```bash
docker compose up -d --wait redis
(cd backend && REDIS_URL=redis://127.0.0.1:6379/0 python -m tests.ci.pytest_bootstrap -q -rs --pyargs tests.services.agent.test_memory)
docker compose stop redis
```

确认 `test_short_term_roundtrip` 通过。Redis 不可达时该项会跳过，不能计为通过。

## 专项 E2E

通过 `TEST_ARGS` 显式运行现有专项回归。例如 CAPA 的分阶段、AI 草稿、外部联动，以及语言切换。

```bash
make e2e TEST_ARGS="capa-story-doc-gate.spec.ts"
make e2e TEST_ARGS="i18n.spec.ts"
make e2e-up
make e2e-seed
make e2e-run TEST_ARGS="capa-ai-draft.spec.ts"
make e2e-down
```

`e2e-up`、`e2e-seed`、`e2e-run` 和 `e2e-down` 管理专项 E2E 环境。`e2e-down` 清除该环境的 E2E 数据卷。

## Credentials

The seeded Compose suite has no committed credential template. Supply an authorized local profile only when an explicitly live test requires it; missing provider configuration means that AI-only specs skip with a warning while the non-AI suite remains runnable. Do not put a provider key in shell history, receipts, uploaded artifacts, or a copied source tree.

## Conventions

- Seed known docs use `-E2E-` infix (`PFMEA-E2E-001`); write-flow created docs use `E2E-` prefix at start (`E2E-M1-CAPA-001`). Cleanup never deletes seed.
- Account names/factories come from `/api/e2e/seed-state` — never hardcode in specs.
- Selectors use `data-e2e="..."` attributes; prefer `getByRole`. AI assertions check structure/behavior, never exact text.
- `workers:1`, `fullyParallel:false` (serial — cleanup prefixes must not race).
- E2E endpoints are gated: `E2E_MODE=1` AND `TENANT_MODE != "production"` or they don't load.

## Add a spec

1. Add input fixtures under `frontend/e2e/fixtures/input/` if needed.
2. Write `frontend/e2e/specs/<module>/<name>.spec.ts`; `loginAs(page, role)`; use `data-e2e` testids; `afterAll` → `cleanupByPrefix("E2E-<module>")`.
3. Add `data-e2e` attributes to the production component if missing (testability only).
4. Run `make e2e TEST_ARGS="--grep <name>"` to verify in isolation.

## CI 分层验收（Task 7）

此分层 CI 与上面的手工 Compose E2E 独立。它使用经过归属核验的单一
PostgreSQL 测试目标，普通层不设置 `E2E_MODE`，并显式清空 provider 与 embedding
凭据。不要借用 `make e2e-*` 的 reset/seed，或把其历史收据作为 CI 的通过证据。

### 本地受控入口

后端回归统一使用下方的 Make 入口。旧脚本 `backend/run_tests.py` 已移除。安装依赖时使用 `backend/requirements.txt`，测试期间不自动安装包。

只检查 FMEA 节点结构和 SPC 计算时，可从仓库根目录运行以下命令。它无需数据库，也不覆盖后端集成测试。

```bash
(cd backend && OPENQMS_CI_PURE=1 python -m tests.ci.pytest_bootstrap -q app/test_schema.py app/test_spc_engine.py)
```

[后端 CI](../.github/workflows/test.yml) 还会单独检查 8 个引擎的导入。应用路由在加载后端公共测试夹具时导入。

在新鲜 source export 中先提供 `OPENQMS_TEST_RESOURCE_FILE` 和唯一的
`TEST_DATABASE_URL`，再按层运行以下 Make 入口：

```bash
make check             # check-backend + check-frontend；不包含 browser/live/scanner
make check-backend     # 核验、建库/迁移同一测试目标，再运行 deterministic pytest
make check-backend BACKEND_GROUPS=basic  # 快速检查登录审计、租户隔离和 CAPA 等，仍需独立测试库
make check-browser     # 同一已核验目标上的 deterministic Chromium 保护层
make check-live        # 仅显式授权的 live provider 层
make agent-attachment-e2e  # 独立实际 ClamAV 过程＋host browser gate
```

`make check-test-db` 是 check/check-backend/check-browser/check-live 的前置步骤：它先核验 container 归属，再仅创建
`*_test` 数据库并执行迁移。`make check-browser` 只解析项目已安装的 Chromium；
不会下载浏览器。前端依赖必须在 export 内由 lockfile 执行 `npm ci` 安装，不能复制
`node_modules` 或以 `npm install` 替代。`agent-attachment-e2e` 是独立 scanner gate，
不属于 `make check`。

本地 resource registration 是禁止 group/world 写入的 secret-free JSON（允许 0644；建议 0600），至少含
`container`、完整 `container_id`、`owner_nonce`、`image`、`host`、`port`、
`test_database`、`application_database` 与可选 `volume`。容器必须带
`openqms.owner=<owner_nonce>` 标签，端口必须精确匹配 loopback URL；注册文件不含
URL、密码或 provider 配置。若本地同时设置 `PG15_CONTAINER` 供快照工具使用，
它必须等于登记的容器名称或完整 ID，且不得混入 CI run/job metadata。迁移 fixture
只在实际创建自己的临时库后登记 `OPENQMS_MIGRATION_TEST_DATABASE_URL`；快照工具
仅允许该登记的 `*_test` URL 或基础测试库，且实例端点、用户和凭据必须一致。
CI service 改用 `PG15_CONTAINER` 与
`openqms.ci.run` / `openqms.ci.attempt` / `openqms.ci.job` 三个标签，不能伪造
GitHub metadata 走本地路径。

### 环境、收据与状态

普通 api/browser/scanner 子进程只接收白名单的系统/运行变量；`LLM_*`、
`OPENAI_*`、`ANTHROPIC_*` 和 `EMBEDDING_*` 凭据清空；SDK 的
`OPENAI_BASE_URL` / `ANTHROPIC_BASE_URL` 从子进程环境移除，而非设为空字符串，
避免 SDK 把空值当成实际端点。应用 `LLM_BASE_URL` 等字段仍显式清空；
`LLM_TIMEOUT` 不以空字符串注入。live 仅接受显式 `--test-profile` 或 live job 的 Environment 配置，且 profile
只进入 live 子进程；不能隐式读取 `.env` 或继承代理/ambient provider 值。
可选 `LLM_TIMEOUT` 未设置或为空时为 30 秒；显式提供时必须是 1–120 的整数。
显式 `OPENQMS_AGENT_BROWSER_EXECUTABLE` 在 controller 解析为绝对、已验证的可执行路径，
仅该已允许的键传入 browser/live/scanner pytest 子进程，不因缓存缺失改用其他浏览器。

runner 将 raw JUnit 与 hook 文件保存在私有临时目录，只发布过滤后的 log 与 JSON
receipt。receipt 记录 selected/passed/failed/errors/skipped/xfail/xpass/deselected/
warnings、命令、退出码和耗时。browser/live/scanner 显式 gate 不接受 skip、xfail
或 xpass；普通 backend 层如实记录既有环境依赖 skip，不将被跳过用例称为通过。
所有层均要求非零实际选中数、完整 receipt 且退出码为零。
GitHub 每个执行层显式设置专用 `OPENQMS_TEST_ARTIFACTS` 目录，`always()` 上传实际
`*-receipt.json` 和过滤后的 `*.log`，包括失败结果；frontend 类型/构建分别保留实际命令、
日志与退出码（不是 pytest 计数）。runner 在控制台显示目录、计数与退出码，失败时显示
过滤后的诊断。不要上传 raw XML/hooks、profile/env、resource registration 或整个临时根目录。
本地可设置一个新的专用绝对目录；未设置时由 runner 分配并打印目录，不复用既有收据。

scanner 在 owned Compose teardown 前从已停止的 process 容器导出实际收据/日志至
`<artifacts>/process/`，host browser 写入 `<artifacts>/browser/`；导出只复制受控普通文件，
以 host 用户重新创建可读文件，不继承容器 root 的 0600 所有权。process receipt 仅提取
测试的安全 observations：daemon/definitions 的 VERSIONCOMMANDS、EICAR FOUND、解析阶段、
恶意/加密/展开限制拒绝与 clean 下载；不复制原始 XML。`cleanup.json` 记录 export/down/
资源检查退出码及实际剩余容器/卷/网络数，失败也保留。清理只限本次随机 project，保留
controller 已登记的 PG container、volume 与其他项目资源。

### GitHub 边界

自动 workflow 在 `main` push 与指向 `main` 的 PR 运行，fork PR 无密钥。真实 live
和 scanner 仅为 `workflow_dispatch`，只允许 main：preflight 先冻结 main SHA，
后续 job checkout 该 SHA。summary 验证实际 receipt 的 SHA、完整计数、命令、
退出码和非空 log；scanner 还必须有两个 stage、实际 observations 与成功 cleanup；
单独写出的 PASSED wrapper 不能代替实际结果。workflow_dispatch 文件必须先正式进入
默认分支 main，才能执行远端手动事件。仅 live job 使用固定 `ci-acceptance` Environment
及其审批、测试模型配置；scanner job 不读取模型凭据，也不依赖该 Environment。管理员只需配置 main/Environment 的审批人与允许的测试配置，不在
文档或 workflow 中代为配置 secrets、Environment 或分支保护。未获 push/dispatch
授权、未触发的远端自动或手动 gate 分别记录 `BLOCKED` / `NOT_REQUESTED`，绝不能用
本地或静态收据替代。

## Owned CAPA outcome-review acceptance (Task 7)

This gate is separate from the seeded Compose suite above. Do **not** use its
reset/seed commands or six synthetic passed-gate reports as positive evidence.
Use an explicitly registered owned target and a dependency-complete Python
interpreter. Database preparation is a separate verified Make step; do not reset
shared data, enable plugins, install a local browser, or copy production config.

From the repository root with `OPENQMS_TEST_RESOURCE_FILE` and the matching
`TEST_DATABASE_URL` set:

```bash
python backend/tests/e2e/capa_outcome_runner.py api
python backend/tests/e2e/capa_outcome_runner.py acceptance --test-profile "$TEST_PROVIDER_PROFILE"
```

`api` runs the outcome API/concurrency and runner tests plus the unmarked,
provider-free HTTP source-denial protection. `acceptance` orchestrates separate
api/browser/live pytest processes: only live gets the validated provider config.
The browser-only diagnostic covers CAPA protection; `make check-browser` selects
all deterministic browser protections. Missing configuration/provider/browser or
an unexecuted required gate is failure, never a skip/pass.

There is no implicit private `run-owned.py`, historical resource registry or
`.env.e2e` discovery. Live config comes only from explicit `--test-profile PATH`
or the explicit live job Environment mapping. The allowed provider fields are
`LLM_PROVIDER`, `LLM_API_KEY`, `LLM_MODEL`, `LLM_BASE_URL`, `LLM_TIMEOUT`; profile
loading performs no shell evaluation or dotenv interpolation. Ordinary children
cannot inherit provider credentials, vendor SDK endpoint overrides or proxies.
Node/Vite/Chromium receive only the separate runtime allowlist and disposable
fixture logins, never provider/database credentials. Invalid live configuration
fails in preflight rather than silently exercising a fallback.

`owned_outcome_server` provisions two nonce-owned business tenants with real
migrations and TenantSession, normal auth/permissions/get_db/commit, allocated
loopback sockets, and narrow production review-error handlers. Identical report
UUIDs in separate schemas contain distinguishable material. Legacy terminal
protection records are explicitly synthetic, contain no fabricated approval or
gate, and cannot count as a successful lifecycle. An unbound legacy source
correctly returns conflict rather than reconstructing an approval version.

The live report starts at D1 through the real business POST. D3 import/provider,
root-cause verification, implemented D5/D6 material, current D7 dispositions and
real D8 document services precede pending. Empty-source and new-controlled-document
paths are distinct. The latter publishes actual FMEA/CP versions and requires the
provider's actual affected documents and real audit to pass; no invented decision
or skipped source is substituted. Knowledge/lateral services run unmodified on
browser approval. A legitimate empty lateral result is not evidence of a lateral
LLM call. Pending/stale-round assertions remain unverified when the provider blocks.

Chromium logs in normally and captures the actual outgoing displayed revision/
round on approval. Same-document identity switching calls the production login
action with real credentials while a nonce-controlled window holds actual server
response bytes; no forged store authority, synthetic DTO or browser sleep.
Post-close direct HTTP rejection compares material/audit/embedding/outbox snapshots.
Supplement is visibly unreviewed; archive-only supplement keeps existing 400,
while reviewed-core or mixed PUT remains 409. Transaction proofs use actual
PostgreSQL blocking witnesses, including rejection source-row waits.

Timestamped redacted logs/exit JSON and secret-free teardown journals use
`OPENQMS_TEST_ARTIFACTS`, a unique `RUNNER_TEMP` child, or a private temporary
directory, never a fixed historical `.superpowers` path. Fixtures clean only
their recorded tenants, sockets and child processes. Registered PostgreSQL
resources are not stopped by these fixtures; the scanner gate separately cleans
only its own random Compose project. Normal backend hashing explicitly
uses `public.digest`, matching the existing tenant trigger without adding public
to strict search_path. CP creation returns the existing eager-loaded service view
so async serialization does not lazy-load `items` after commit.

### Characteristic integration dedicated endpoint

The opt-in characteristic bootstrap/config keep the original explicitly owned
`127.0.0.1:55432/qms_test` contract. The PR29 integration additionally authorizes
only `127.0.0.1:55433/qms_test`, with identical explicit `DATABASE_URL` and
`TEST_DATABASE_URL` and a genuine `OPENQMS_TEST_RESOURCE_FILE` verified against
Docker's immutable container ID, image, ownership label and port binding via
`tests.ci.owned_resources.verify_owned_instance`. A URL or handwritten registration
alone is insufficient. The Playwright config and read-only outbox check invoke
the same Python guard. This is not permission to launch arbitrary endpoints,
reset retained evidence, or skip normal approvals/version guards. Use a fresh
tag/manifest and identity-verified task-owned worker/backend/UI; shared global
setup/seed/reset remain disabled. Retain both integration and prior containers
and volumes unless their owner explicitly authorizes cleanup.


PR29 separates retained browser evidence on registered55433 from a separately
approved, genuinely registered full-suite-only55434 (`qms_test` in each instance,
independent volumes). Never run the actor bootstrap/browser against55434 or run
whole destructive fixture suites over retained55433 approvals. The browser's
Agent runtime remains OFF: only an actual same-origin exact GET
`/api/agent/tasks/availability`404, attributed to its response URL and accompanied
by an absent Agent-task entry, is an expected capability probe. Raw console,
page-error and HTTP failure records remain intact; CP collaboration404 and all
other unexpected404/500 still fail. Existing intentional PFMEA409 handling is
unchanged. The diagnostic helper lives only in `frontend/e2e/helpers/` and is
shared with focused unit tests, not shipped as application behavior.


### R5 D5 必选验收

2026-11-15 Responses增量：固定目录新增配对协议迁移/兼容性8节点及原生Responses链路10节点，
当前为portable migration37、native API68、native browser2，共107必选节点。普通CI仍使用
确定性模型；真实OpenAI专用凭据只注入经批准的独立CLOUD试用后端，不能进入CI、Vite或插件环境。

R5 过程/模型/迁移节点列在 `backend/tests/ci/r5_required.py`，portable api 必须执行迁移，r5-api 必须执行原生过程/模型；
`test_r5_d5_ui.py` 与 `test_r5_d5_browser.py` 在 r5-browser 层执行各自真实 Chromium spec。
runner 按 JUnit classname/name 核对固定节点集合、重复、失败及跳过，不能用收集成功或
普通层其他通过项替代。选择整个 tests 或相应文件时合同生效；单独节点调试应直接用
pytest_bootstrap，不以部分调试收据作为整层通过。修改参数化节点时同步更新固定目录和
`test_layer_selection.py` 的实际收集/分层校验。

普通 API/browser child 使用现有环境白名单，清空 provider/embedding 配置，丢弃 R5 平台
凭据和私有 pilot 路径；R5 fixture 仅创建合成回环模型和专用短期沙箱批准，不读取真实
部署配置。受控沙箱实际执行依赖 Darwin 的 sandbox-exec；不支持的主机继续拒绝，不能
以 skip 代替 R5 通过。当前 Ubuntu CI 不构成 Darwin 试点执行证据；完整 R5 门禁须在
已登记专用 PostgreSQL、已安装 Chromium 和 Darwin 执行器的授权主机运行。

新层复跑仍用同一验证资源、串行数据库验收。原始 HTTP/浏览器日志、临时证书、数据库
连接和策略文件保留在私有目录；交付记录只含命令、节点、计数、版本和安全控制引用。
真实 LOCAL/CLOUD 模型试用均待登记端点和专用凭据，不因确定性回环通过而勾选。


`ci_r5_native` 明确分离原生测试。portable api/browser 都排除此标记；专门
`r5-api`/`r5-browser` 用固定目录逐项要求真实执行。Darwin 上 `make check` 自动加
`check-r5-api`，`make check-browser` 自动加 `check-r5-browser`，也可用
`make check-r5-native` 串行运行两层。unsupported host 的显式 native 入口直接失败，
不访问数据库或做环境跳过；其行为有离线测试。

R5 macOS试点使用独立手动工作流 `.github/workflows/r5-native.yml`（`R5 macOS pilot acceptance`），
只接受main上的 `workflow_dispatch`；普通PR及main push的 `Test OpenQMS` 不再派发此job。
普通Linux后端、浏览器、迁移、权限及SDK检查继续运行，既有8项PR必需检查保持不变。
这项调整针对部署目标为Linux的常规CI，不改变R5受控执行器仍限Darwin/dev、默认关闭的边界。

工作流进入main后，需要验收macOS试点时手动运行：

```bash
gh workflow run r5-native.yml --ref main --repo Open-Industry-System/OpenQMS
```

所有外部 Action 必须固定到经过审核的完整提交 SHA。升级时核对来源和差异，并运行
`tests/test_workflow_integrity.py`。live-capa 在安装依赖和准备测试库后使用独立的
`verified-live` 目录重新检出冻结提交，检查提交和工作树（含被忽略文件）后复用锁定的前端依赖。
首次重新启用前在供应方轮换验收模型密钥，将新值仅写入受保护的 ci-acceptance 环境，
确认旧密钥已吊销。不要向 PR 工作流提供该密钥。

Ubuntu preflight校验事件、main ref和SHA格式，冻结本次dispatch的main提交；通过后才可分配
`[self-hosted, macOS, openqms-r5-sandbox]`，另需专属标签 `r5-<run_id>-<run_attempt>`，checkout精确冻结SHA。feature分支dispatch会失败，
不会将其代码送入native runner。手动工作流保留 `r5-native` job名、45分钟超时、原生API＋Chromium
完整固定目录、job绑定独占PG15及失败／缺失／skip拒绝语义；没有匹配runner会等待，缺少bundle会失败。
手动试点验收是独立结果，普通Linux CI成功不代表macOS原生验收成功，也不代表Linux沙箱已实现。

runner/hook 配置与远端原生执行仍为 **PENDING / NOT RUN**：需要维护者配置此专用 runner，
预装项目依赖、setuptools79.0.1、Node、Chromium、sandbox-exec、Docker 与缓存 PG15；
可信供应器必须从干净镜像创建一次性虚拟机，以非 root 用户注册单次 runner（`--ephemeral`），
仅接收本仓库受保护 main 的原生验收任务。启动前由供应器在虚拟机内写入 root 所有、权限 0444 的
`/private/var/db/openqms-r5-ephemeral`，单行内容为
`owner/repo:run_id:run_attempt:r5-native:runner_name:full_sha`，各段取自当前任务。
禁止复用工作区、虚拟机及注册，取消、超时或失败后也必须销毁实例。供应器维护创建与销毁记录。
工作流在 checkout 前核验此声明和空工作区，供应器负责证明镜像和生命周期。
每个 job 的 hook 必须新建独占 PG15 实例，并在 `$RUNNER_TEMP/openqms-r5-native-job.json`
写 owner-only（0600）JSON：`GITHUB_RUN_ID`、`GITHUB_RUN_ATTEMPT`、`GITHUB_JOB`、
`created_unix`、`owner_nonce`、`OPENQMS_TEST_RESOURCE_FILE`、`TEST_DATABASE_URL`。
登记文件仍按现有 owned_resources 合同核容器完整 ID、owner 标签、镜像、回环端口与
专用测试库。bundle 必须匹配实际 job，15分钟内创建，owner 与登记一致；不接受共享或
历史资源回退。入口不读取 dotenv/真实 provider，不搜索资源、不创建或删除资源；
每轮 hook 按自身生命周期保留或精确处置所登记资源。未配置 runner 不等于已通过。
仅上传现有过滤日志和控制收据，bundle/登记/凭据/原始截图不上传。


本轮专属库允许按已登记 owner 使用随机 `*_test` 名称；embedding/独立事务测试 helper
保留原显式 `qms_test` 配置，并只对其他名称走现有容器归属及实际数据库身份双重核验。
这不改变 characteristic 浏览器 bootstrap 的专用端点限制。`mig_db_url` 在创建自己的
`qms_migtest_<32hex>_test` 后暂设 DATABASE_URL 时，helper 仅对与已登记父库同
连接身份、无 query、相同 driver 且精确匹配 recorded URL 的情况，用验证副本恢复父库
配置；不重写实际环境、不允许任意 sibling DB，不删除任何连接/名称或 libpq 保护。
