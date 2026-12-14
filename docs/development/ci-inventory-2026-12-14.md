# OpenQMS 分支与 CI 盘点 · 2026-12-14

以 [main 的 e2904f8f 版本](https://github.com/Open-Industry-System/OpenQMS/tree/e2904f8f5c93092c1fd0dbdb50a850e694ff88ad) 为基线。按各分支最新提交的 `.github/workflows/test.yml` 与 `scripts/module_gates.py` 内容归类。计入 origin 的 57 个分支和 8 个本地分支，排除已删除分支的跟踪缓存、临时 PR 引用和外部 fork。PR 实际运行的是合并候选。

最近 10 次成功运行的总耗时中位数为 88.9 分钟，每次最慢的任务都是后端 remainder 分片。主线一次全量运行选中 8,874 项，其中 2,344 项属于模块门禁，占 26.4%。这些门禁在该次运行中合计耗时约 7.3 分钟。精简后，预计耗时最长的是 Compose 浏览器门禁，历史中位数为 21.3 分钟。实际耗时待新工作流运行后核对。

[当前 CI 执行范围](../e2e.md#模块门禁) · [模块用例数](#main-模块门禁) · [耗时样本](#自动检查与耗时)

## 远端 57 个分支

共 15 版自动测试工作流。12 个远端分支有统一模块清单，其余 45 个仍可能有专项测试。门禁列依次为后端、前端、浏览器的模块数。

- 6 个分支的前端门禁只覆盖 DFMEA、PFMEA 和控制计划。
- 5 个分支与主线使用同版清单，增加 SCAR、CAPA/8D 及 PFMEA 草稿相关检查。
- `codex/r6-main-integration` 另有 Agent 聊天与侧栏、CAPA 结果面板、D4 验证与脱敏预览、CAPA 草稿 API 等用例。该分支还为后端和浏览器安装 Pi Agent 依赖。

| 工作流 Git 对象 | 分支数 | CI 内容及变化 | 门禁 | 分支 |
|---|---:|---|---|---|
| 3a8f0483e | 1 | 后端 pytest、手工与引擎检查、前端类型和构建 | 无统一清单 | ui/fmea-dark-theme |
| cc40bcee2 | 2 | 再加文档检查 | 无统一清单 | worktree-dashboard-drilldown、worktree-e2e-spec |
| 6e2673d88 | 7 | 再加 D8 预检 | 无统一清单 | chore/chinese-issue-templates-20261101、chore/release-stabilization-20260905、feature/agent-permission-kernel-pr、fix/fmea-fixes、worktree-agent-module-permission-kernel、worktree-pfmea-guidance-default-expanded、worktree-public-home |
| e7a0602ab | 2 | 受控后端、浏览器、前端、文档及 D8 | 无统一清单 | feature/agent-task-runtime-foundation、worktree-characteristic-correction |
| 4688068b7 | 1 | 再加 Python SDK 矩阵 | 无统一清单 | integration/r4b-main-20261114 |
| 3684c925e | 3 | 再加 Oracle 自动化回归 | 无统一清单 | codex/fix-oracle-runner-venv、codex/fix-preview-db-tunnel、integration/oracle-cicd-20261114 |
| 93432c56b | 3 | 单任务后端、SDK、前端、浏览器、文档、Oracle | 无统一清单 | codex/capa-doc-gate-pruning、codex/slow-fixture-optimization、fix/security-scan-20261116 |
| c04f4cad0 | 3 | 单任务后端、SDK、前端、浏览器、文档、Oracle | 无统一清单 | codex/backend-ci-baseline、codex/test-suite-pruning、codex/test-suite-pruning-main |
| 59ce685a5 | 2 | 单任务后端、SDK、前端、浏览器、文档、Oracle | 无统一清单 | codex/pr-preview-acceptance、codex/preview-status-reporting |
| 8c76ff09e | 1 | 另有自动 R5 macOS 验收 | 无统一清单 | feature/r5-d5-proposals |
| 2e48ab4d7 | 6 | 加入后端路由与结果汇总，单任务执行 | 无统一清单 | codex/oracle-shared-test、codex/r7-iqc-investigation-review、codex/readme-architecture-overview、codex/readme-ci-fast-path、codex/shared-test-comment-switch、codex/shared-test-fetch-auth |
| fec1167ab | 2 | 路由、双分片与结果汇总 | 无统一清单 | codex/backend-ci-three-step、codex/oracle-archive-metadata-hotfix |
| f23994428 | 12 | 受影响组或双分片、SDK、前端、浏览器、文档、Oracle | 无统一清单 | codex/acceptance-releases-shared-test、codex/agent-sidebar-chat、codex/d4-receiver-isolation、codex/d4-shared-role-login、codex/d4-watchdog-release、codex/mac-shared-test、codex/oracle-release-archive-modes、codex/r7-8d-pfmea-review-base、codex/shared-demo-controller-baseline、fix/mac-preview-health-client、fix/security-followup-20261124、fix/shared-test-acceptance-requirements |
| 6499a7051 | 5 | 增加 Vitest 和 Compose 模块门禁 | 20 / 5 / 20 | codex/a7s-qms、codex/architecture-integration-20261214、codex/r6-demo-browser-access、codex/r6-linux-lease-candidate、main |
| 6499a7051 | 6 | 增加 Vitest 和 Compose 模块门禁 | 20 / 3 / 20 | codex/module-acceptance-gates、codex/r6-linux-shared-controller、codex/r6-preview-enrollment-mount、codex/r6-web-acceptance-receipts、fix/oracle-gate-alerts、fix/preview-runner-failure-stage |
| 4687b9cad | 1 | 另装 Pi Agent 依赖，扩展 CAPA 和 Agent 门禁 | 20 / 6 / 20 | codex/r6-main-integration |

### 可能重复触发的分支

所有版本都监听目标为 `main` 的 PR。只有以下 6 个旧分支的工作流还监听所有分支推送。更新已开 PR 的分支时，推送和 PR 同步可能各触发一次。

- `feature/agent-task-runtime-foundation`、`worktree-characteristic-correction`
- `integration/r4b-main-20261114`
- `codex/fix-oracle-runner-venv`、`codex/fix-preview-db-tunnel`、`integration/oracle-cicd-20261114`

其余 51 个分支的推送规则只匹配 `main`。主线 PR 在打开、同步、重开、编辑和转为可审查时触发。取消同一引用上正在运行的旧任务，无法避免完成后再次触发。

## 本地 8 个分支

| 分支 | 本地提交 | 同名远端 | 工作流 Git 对象 | 门禁 |
|---|---|---|---|---|
| codex/a7s-qms | 130dd782 | 同步 | 6499a7051 | 20 / 5 / 20 |
| codex/agent-sidebar-chat | cb53eb6e | 9f1f79b4 | f23994428 | 无统一清单 |
| codex/architecture-integration-20261214 | 5146cd8f | 同步 | 6499a7051 | 20 / 5 / 20 |
| codex/r6-main-integration | f0854152 | af3f60a4 | 2e48ab4d7 | 无统一清单 |
| codex/r7-8d-pfmea-implementation | 50b91eca | 无 | 2e48ab4d7 | 无统一清单 |
| codex/r7-iqc-investigation | 50b91eca | 无 | 2e48ab4d7 | 无统一清单 |
| feature/agent-task-runtime-foundation | 99f75c6c | 同步 | e7a0602ab | 无统一清单 |
| main | e2904f8f | 同步 | 6499a7051 | 20 / 5 / 20 |

## main 模块门禁

按登记入口逐层收集。浏览器列按 Chromium 场景计数。19 个 Compose 模块共 175 项，另有 1 个 Agent pytest 入口，在完整模式下运行 8 项 Playwright 场景。耗时来自 [main 运行 48974556478](https://github.com/Open-Industry-System/OpenQMS/actions/runs/48974556478) 按测试文件记录的准备、执行与清理秒数，不含安装和建库。

| 模块 | 后端 pytest | 前端 Vitest | Chromium | 后端用时（秒） |
|---|---:|---:|---:|---:|
| dfmea | 60 | 5 | 4 | 3.1 |
| pfmea | 104 | 12 | 7 | 6.4 |
| control-plan | 85 | 4 | 7 | 6.1 |
| msa | 104 | 0 | 4 | 5.0 |
| spc | 145 | 0 | 8 | 12.7 |
| ppap | 124 | 0 | 6 | 11.4 |
| apqp | 124 | 0 | 6 | 11.5 |
| supplier | 150 | 0 | 6 | 10.5 |
| supplier-risk | 132 | 0 | 5 | 10.7 |
| iqc | 159 | 0 | 7 | 14.8 |
| scar | 160 | 2 | 12 | 15.2 |
| complaint-rma | 186 | 0 | 10 | 14.6 |
| customer-audit | 125 | 0 | 13 | 9.6 |
| capa-8d | 103 | 18 | 12 | 33.7 |
| internal-audit | 117 | 0 | 10 | 10.0 |
| quality-goal | 120 | 0 | 11 | 9.9 |
| management-review | 114 | 0 | 12 | 10.8 |
| quality-workbench | 65 | 0 | 15 | 8.0 |
| account-access | 108 | 0 | 20 | 16.3 |
| agent | 59 | 0 | 8 | 219.7 |
| 合计 | 2344 | 41 | 183 | 440.2 |

## 自动检查与耗时

基线的后端路由按可信 base 分类。main 及影响未知的 PR 跑双分片，部分 PR 跑基础和相关组，符合条件的文档和展示改动走快路径。全量后端另含 SDK 构建、schema、SPC、引擎导入和 D8 预检。前端运行类型检查、构建和已登记 Vitest。浏览器包括 Agent、只读恢复、CAPA 和 D4 专项，以及 19 个独立 Compose 模块。另有 Python 3.11、3.12、3.13 SDK、PR 文档和 Oracle 自动化测试。

主线这次选中 8,874 个后端测试，其中 2,344 个为模块门禁。另有 11 个浏览器 pytest 测试，其中 1 个为 Agent 完整门禁。Compose 的客诉退货 CQ-14 因 socket hang up 失败，整次运行失败。

下表取查询时最近 10 次成功的 Test OpenQMS，按 GitHub 记录的分钟数展示。每次均有两个后端分片。总耗时含等待，并行任务不可相加。

| 运行 | 分支 | 总耗时 | 后端 remainder | 后端 runtime | Compose | 浏览器保护 |
|---|---|---:|---:|---:|---:|---:|
| [49198058543](https://github.com/Open-Industry-System/OpenQMS/actions/runs/49198058543) | codex/r6-main-integration | 131.4 | 130.6 | 43.0 | 21.2 | 7.1 |
| [49184355819](https://github.com/Open-Industry-System/OpenQMS/actions/runs/49184355819) | codex/architecture-integration-20261214 | 91.2 | 90.7 | 44.2 | 23.0 | 7.3 |
| [49047567135](https://github.com/Open-Industry-System/OpenQMS/actions/runs/49047567135) | codex/r6-main-integration | 86.6 | 85.7 | 44.2 | 23.4 | 7.8 |
| [48886373926](https://github.com/Open-Industry-System/OpenQMS/actions/runs/48886373926) | codex/r6-linux-lease-candidate | 133.9 | 132.8 | 44.8 | 21.3 | 8.0 |
| [48884314792](https://github.com/Open-Industry-System/OpenQMS/actions/runs/48884314792) | main | 52.5 | 52.0 | 46.5 | 16.1 | 7.5 |
| [48804364913](https://github.com/Open-Industry-System/OpenQMS/actions/runs/48804364913) | codex/r6-web-acceptance-receipts | 54.9 | 54.0 | 39.9 | 16.8 | 9.2 |
| [48761152180](https://github.com/Open-Industry-System/OpenQMS/actions/runs/48761152180) | codex/r6-linux-lease-candidate | 137.8 | 129.5 | 42.0 | 24.0 | 7.4 |
| [48759749387](https://github.com/Open-Industry-System/OpenQMS/actions/runs/48759749387) | main | 65.2 | 64.8 | 58.3 | 17.0 | 7.4 |
| [48729388290](https://github.com/Open-Industry-System/OpenQMS/actions/runs/48729388290) | codex/r6-preview-enrollment-mount | 61.1 | 60.2 | 47.5 | 22.5 | 9.2 |
| [48516259000](https://github.com/Open-Industry-System/OpenQMS/actions/runs/48516259000) | codex/r6-linux-lease-candidate | 127.6 | 127.1 | 61.8 | 16.7 | 7.2 |
| 中位数 | | 88.9 | 88.2 | 44.5 | 21.3 | 7.5 |

同一批样本中，前端中位数 2.7 分钟，三个并行 SDK 任务分别约 23–26 秒，Oracle 自动化约 24 秒。主分支规则还要求 PR 测试计划和预览人工验收。手动 Live CAPA、扫描器、R5 原生验收、预览与部署控制工作流另行触发。
