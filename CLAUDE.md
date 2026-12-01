# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working in this repository.

## Behavioral Guidelines

**Tradeoff:** bias toward caution and simplicity. For trivial fixes, use judgment and move fast.

### 1. Think Before Coding

Before implementing, state assumptions explicitly. If multiple interpretations exist, present them — don't pick silently. If a simpler approach exists, say so. If something is unclear, name what's confusing and ask.

### 2. Simplicity First

Minimum code that solves the problem. No features beyond what was asked, no abstractions for single-use code, no "flexibility" that wasn't requested, no error handling for impossible states. If 200 lines could be 50, rewrite. Test: "Would a senior engineer say this is overcomplicated?"

### 3. Surgical Changes

Touch only what must change. Don't improve adjacent code, comments, or formatting. Don't refactor things that aren't broken. Match existing style, even if you'd do it differently. Remove imports/variables/functions that your changes made unused, but leave pre-existing dead code alone unless asked. Every changed line must trace to the user's request.

### 4. Verify Before Claiming Success

Run the relevant command (build, lint, test, or start the app) before declaring work done. "It should work" is not verification. If you can't verify, say so explicitly rather than claiming completion.

### 5. Keep Docs in Sync With Code

After changing `backend/app/`, `frontend/src/`, `docker-compose.yml`, or any `Dockerfile`, check whether `docs/`, `CLAUDE.md`, `README.md`, or a module `README.md` needs an update — and update it in the same change. CI enforces this on PRs: when code under those paths changes without a matching docs change, the `docs-check` job fails. If documentation truly doesn't need an update, add the `docs-not-needed` label to the PR with a one-line justification in the PR description.

### 6. Session Workflow (clock-in / clock-out)

**Clock-in (start of session)**

1. Read `PROGRESS.md` for current status, blockers, and the "next steps" section
2. Read `docs/DECISIONS.md` for accepted key decisions (avoid overturning them, avoid re-proposing already-rejected options)
3. Run `make check` to confirm the repo is in a consistent state (backend tests + frontend `tsc --noEmit` + frontend build all green)
4. Resume work from `PROGRESS.md`'s "next steps" section

**Clock-out (end of session)**

1. Update `PROGRESS.md`: tick off finished items, append new findings, refresh "next steps"
2. Run `make check` again to confirm consistency
3. Commit all completed work (one-line subject + body when needed)

---

## Project Overview

OpenQMS is a full-stack quality management platform for manufacturing. Covers FMEA (AIAG-VDA 7-step PFMEA/DFMEA), 8D/CAPA, SPC, MSA, IQC, supplier quality, customer quality, APQP, PPAP, control plans, knowledge graph, and more. UI in German (de-DE, default) with an English switch (en-US); Chinese was removed from the UI.

**Stack:** Python 3.11+ + FastAPI 0.115 (async) | React 18 + TypeScript 5.6 + Vite 5.4 + Ant Design 5.29 | PostgreSQL 15 + SQLAlchemy 2.0 (async) | Redis 7 (configured, no logic yet)

## Commands

### Docker (recommended)

```bash
docker compose up                         # Start all services
docker compose exec backend alembic upgrade head  # Run DB migrations
docker compose exec backend python -m app.seed    # Seed demo data
```

### Backend

```bash
cd backend
pip install -r requirements.txt
alembic upgrade head && python -m app.seed  # Fresh DB setup
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
pytest tests/ -x --tb=short               # Run tests
```

### Frontend

```bash
cd frontend
npm install && npm run dev                # Vite on :5173, proxies /api → :8000
npm run build                             # tsc --noEmit + vite build
npm run lint                              # ESLint
```

### E2E (manual, not in CI)

```bash
make e2e            # up + migrate + seed_e2e + playwright test
make e2e-reset      # full down -v + up + seed (clean slate)
make e2e TEST_ARGS="--grep m1-core"   # single module
```
Requires `.env.e2e` (copy from `.env.e2e.example`) for LLM credentials. See `docs/e2e.md`.

### Seed accounts

| Username | Password | Role |
|----------|----------|------|
| admin | Private bootstrap CLI | admin |
| engineer | Engineer@2026 | quality_engineer |
| manager | Manager@2026 | manager |
| viewer | Viewer@2026 | viewer |

## Architecture

### Backend (`backend/app/`)

```
api/          → Route handlers (thin): parse, call service, return response
services/     → Business logic + manual AuditLog on every CRUD
models/       → SQLAlchemy 2.0 ORM (UUID PKs, DeclarativeBase, 50+ tables)
schemas/      → Pydantic v2 request/response schemas
core/         → security.py, deps.py (RequestScope + FastAPI Depends guards), factory_scope.py
state_machines/ → FMEAState / EightDState enums + transition tables
graph/        → FMEA graph repository + recommendation pipeline
```

- PKs are UUID v4 generated in Python. FMEA uses a **graph model** in JSONB (`graph_data`): `{nodes: [...], edges: [...]}`. Frontend flattens it to spreadsheet rows.
- CAPA 8D steps are individual text columns (`d1_team`–`d8_closure`), with `d1_team` also JSONB for team member structs.
- Dashboard service uses raw SQL (`text()`) with `jsonb_array_elements()` for RPN aggregation.
- Services raise `ValueError`; API layer converts to `HTTPException`.
- List endpoints return `{ items, total, page, page_size }` — unified as `PaginatedResponse<T>` on frontend.

### Auth & Permissions

7-role RBAC with permission matrix (25 modules × 5 levels). Multi-tenant with factory isolation.

| Role | Level | Capabilities |
|------|:-----:|-------------|
| admin | L5 | Everything (all modules, all factories) |
| manager | L3-L4 | CRUD all + approve FMEA / close CAPA (D7/D8) |
| quality_engineer | L2 | CRUD FMEA/CAPA, non-approval transitions |
| viewer | L1 | Read-only |
| + group_admin, supplier_manager, customer_manager | varies | Module-specific access |

- JWT: HS256, 120 min expiry, `sub`=user_id. Frontend validates expiry in `ProtectedRoute`.
- Backend: `RequestScope` dependency in `core/deps.py` resolves factory + product line scope per request. `check_factory_access()` from `core/factory_scope.py` enforces row-level security.
- `ProtectedRoute` on frontend validates token + optional `requiredModule` permission.
- Full reference: `docs/permissions.md`

### Frontend (`frontend/src/`)

```
pages/           → One file per route, local useState for all page data
components/      → layout/ (AppLayout: sidebar+header+Outlet), shared/ (KPICard)
store/           → Zustand — auth + product line + factory state
api/             → Axios instance + per-module functions
hooks/           → usePermission (useCallback-stabilized), useProductLineStore
utils/           → fmea.ts (AP lookup), fmeaTable.ts (graph↔rows)
types/           → All TS interfaces in single index.ts, PaginatedResponse<T> generic
```

- Routes: All protected via `<ProtectedRoute requiredModule="...">`. Menu items filtered by permissions.
- Vite proxies `/api` → backend (`localhost:8000` or `BACKEND_URL` in Docker)
- Axios interceptor injects Bearer token; 401 clears token → `/login`
- FMEA editor is a custom 20+ column spreadsheet on Ant `Input`+`Select` (no third-party grid)
- No form library beyond raw Ant Form.
- Theme: light design system; all colours/fonts/radii/spacing live in `frontend/src/theme/brand.ts` (CSS variables `--qf-*` + AntD theme in `theme/theme.ts`). No hex colours in components. See `docs/design-system.md`.

### Database

PostgreSQL 15 (asyncpg), 50+ tables across 7 modules. Multi-tenant with factory isolation (`factory_id` NOT NULL on all business tables). Alembic migrations are hand-written.

**Key tables:** `users`, `role_definitions`, `user_roles`, `permissions`, `factories`, `product_lines`, `fmea_documents`, `capa_eightd`, `suppliers`, `spc_charts`, `iqc_materials`, `control_plans`, `audit_programs`, `audit_findings`, `customer_complaints`, `rma_records`, `scar_records`, plus 30+ more.

## Key Conventions

- German/English UI (`frontend/src/locales/{de-DE,en-US}`); code comments are English
- UI strings without a translation key use `tr(de, en)` / `useTr()` from `frontend/src/i18n/tr.ts`
- Backend source messages, comments and LLM prompts are English; `backend/app/i18n` translates JSON responses to German for `Accept-Language: de` (catalog `backend/app/i18n/messages.json`, English -> German) and appends an output-language directive to LLM prompts. Add new user-facing backend messages to the catalog. No Chinese characters in `backend/`.
- Document numbering: `PFMEA-2026-001`, `DFMEA-2026-001`, `8D-2026-001`
- Product line: `DC-DC-100` (seed data default)
- Stored enum values are neutral English codes (migration `20261125_neutral_codes`): severity `fatal`/`serious`/`general`/`minor`, audit result `conform`/`nonconform`/`not_applicable`, quality goal period `monthly`/`quarterly`/`yearly`, D5 category `preventive`/`corrective`/`detection` — displayed via translations
- Every CRUD operation manually creates an `AuditLog` in its service method
- FMEA graph nodes carry AIAG-VDA 7-step properties
- `frontend/src/utils/fmea.ts` has the AIAG-VDA Action Priority lookup table (H/M/L from S×O×D)
- `factory_id` is NOT NULL on all business tables. Users may have NULL `factory_id` (group admins).
- `RequestScope` in `core/deps.py` resolves factory + product line scope per request. Use `check_factory_access(entity_id, scope)` for row-level security.
- Use `enqueue_embedding()` BEFORE `await db.commit()` to prevent outbox row loss.

## Working with the FMEA Graph

The JSONB graph is the most complex part of the system:

- **DFMEA chain:** System → Subsystem → Component → Function → FailureMode → FailureEffect/Cause → Controls
- **PFMEA chain:** ProcessItem → ProcessStep → WorkElement → Function → FailureMode → FailureEffect/Cause → Controls
- **Edge types:** `HAS_PROCESS_STEP`, `FUNCTION_MAPPED_TO`, `HAS_FAILURE_MODE`, `EFFECT_OF`, `CAUSE_OF`, `PREVENTED_BY`, `DETECTED_BY`, `OPTIMIZED_BY`
- `fmeaTable.ts` handles graph↔spreadsheet bidirectional conversion
- Reference examples: `SAMPLE_PFMEA_GRAPH` / `SAMPLE_DFMEA_GRAPH` in `seed.py`
- **Row deletion**: Only deletes shared control/action nodes if no other row references them
- **Multi-Effect**: Each FailureMode can have multiple Effects; rows fan out per (cause × effect) pair

## Known Gaps

- Test suite expanding (backend pytest with factory_id fixtures + frontend vitest); some legacy modules still need fixture backfill
- No rate limiting on login
- Redis configured but no caching logic implemented
- Frontend bundle is 5.5MB — needs code splitting
- Some Alembic migration numbers overlap; needs normalization

## User Story ↔ Skill 同步规则

每个 `verify-*` skill 是某条用户故事的**派生走查剧本**（单向派生）：

- 源头：`docs/user-stories/US-<id>-<name>.md`（含「状态: 定稿 vX（日期）」）
- 派生：`.claude/skills/verify-<name>/SKILL.md`（顶部声明依据的故事版本）

**规则**：当用户故事的版本号或日期变更，对应 skill 剧本必须重新核对并同步，
更新顶部版本声明后才能用于走查。agent 每次跑 `verify-*` skill 前先比对
skill 内记的故事版本与用户故事顶部实际版本——不一致则停下、提示用户先同步。