# OpenQMS 项目笔记

## 后端 Agent 统一使用 Pi Agent Core

2026-12-12 用户已确认。正式决定见 [ADR-0021](docs/DECISIONS.md#adr-0021--后端-agent-统一使用-pi-agent-core)，开发约束见 [AGENTS.md](AGENTS.md#后端-agent-执行框架)。

通用 Agent 会话与 8D 的 D4 根因分析、D5 措施建议共用 [Pi Agent Core](backend/pi-agent/agent.mjs)。后续模块需要多轮推理或调用工具时，复用这个入口，新增业务工具和权限检查即可。普通知识检索仍可独立运行。

- **Pi** 负责发起推理、按顺序调度工具、等待员工回复和结束本轮。Pi 不可用时停止执行，禁止回退到自写循环。
- **OpenQMS** 保管模型凭据、运行令牌、报告正文和工具实参。平台在每次交付或执行前核对当前身份与完整来源权限，负责受控模型调用、业务写入和审计。Pi 进程只接收工具名、临时调用编号和状态。
- **员工** 核对依据并确认 D4 候选或采纳 D5 建议。根因验证、正式措施更正和审批仍按各自流程办理。

本地已用真实 Pi 进程和合成模型验证。共享站和真实模型仍待验收。详见[安装与执行边界](backend/app/services/agent_runtime/README.md#pi-agent-core)及[验收方法](docs/e2e.md#模块门禁)。
