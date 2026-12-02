# E2E Test Suite

业务验收使用已确认的模块门禁。模块专用种子在独立的 Docker Compose 项目中执行，逐模块重置测试环境。单元、迁移、并发、权限内核及独立场景继续通过技术回归入口运行。

## 模块门禁

```bash
make list-module-gates
make check-module-gates
make check-module-gates MODULE=control-plan LAYER=backend
make e2e MODULE=account-access
python3 scripts/module_gates.py --collect
```

`make check-module-gates` 按已登记模块运行后端、适用的前端单测和 Chromium。选中的门禁失败时命令返回非零，其余模块继续执行。用 `MODULE` 选一个模块或直接调用脚本，重复传入 `--module` 选多个。

此前通用的账号、FMEA 和 CAPA 浏览器冒烟由对应模块门禁接管。账号导航和 PFMEA 建草稿、列表重开、推荐入口已纳入门禁。CAPA 真实阶段推进、AI 草稿和外部联动的独立验证沿用专项用例。

根工作区后端门禁使用已经迁移的独立库 `TEST_DATABASE_URL`，可用 `make check-test-db` 准备。Chromium 自动启动模块专用容器并加载对应种子，使用本地 E2E 端口 `5433`、`8001`、`5174`，运行后清除本次创建的容器和数据卷。

Agent 门禁从专用运行时工作树执行。设定 `AGENT_TEST_DATABASE_URL` 和 Chromium 所需的 `AGENT_TEST_RESOURCE_FILE`，分别指向已登记且已迁移的运行时测试库及其资源描述文件。可通过 `AGENT_GATE_ROOT` 指定该工作树路径。 [Agent 门禁与验收结果](user-stories/US-E2E-08-quality-agent/quality-agent-human-gates.md)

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

Copy `.env.e2e.example` → `.env.e2e` (gitignored) and fill `LLM_PROVIDER`/`LLM_API_KEY`/`LLM_MODEL`/`LLM_BASE_URL`. Missing → AI specs skip with a warning; the rest stays green.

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
