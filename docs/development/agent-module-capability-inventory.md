# Agent 模块能力盘点

本页记录 Agent 能力、受控部署范围及对应业务入口。运行时默认关闭。模块级授权依据见 [模块级权限设计](../superpowers/specs/2026-09-26-qms-agent-module-permissions-design.md)。

| 稳定能力 ID | 模块及类型 | 当前状态 | 业务入口 |
|---|---|---|---|
| `capa.d4.summary.masked.v1` | CAPA / 上下文 | 默认 `DENY`，受控 `local_metadata_v1` 允许直接读取 | `capa_agent_projection.py` 从独立租户快照生成字段白名单投影，记录来源凭据。 |
| `iqc.read_inspection`、`supplier.read_quality`、`fmea.read_failure_chain`、`cp.read_characteristics` | IQC、供应商、PFMEA、控制计划 / 上下文 | 默认 `DENY`，受控 `local_metadata_v1` 允许直接读取 | `evidence_readers.py` 校验具体对象、工厂、产线和本租户，登记调用及来源凭据。 |
| `erp.read_receipt`、`mes.read_production`、`plm.read_revision` | ERP、MES、PLM / 上下文 | 默认 `DENY`，受控 `local_metadata_v1` 允许直接读取 | 读取授权对象已有的业务记录。系统连接健康通过本租户的同步结果展示。 |
| `capa.d4.candidate.propose.v1`、`fmea.save_revision_draft`、`scar.save_draft` | CAPA、PFMEA、SCAR / 草稿 | 具备对象范围和业务编辑权限的员工确认 | 写入待验证记录或业务草稿。正式提交、审批、发布和结案沿用业务模块权限。 |

上述来源由模块所有者授权，Agent 服务在执行前检查当前角色、插件对象授权及固定任务授权。每项证据保留自己的查找结果与凭据，个别来源无法读取时其余有效证据可以保留。

`authorize()` 按服务端受控 profile 读取能力声明。无界工厂需要当前 GROUP ADMIN，无界产品线需要明确行级豁免。专用命令可声明员工确认本人普通草稿，正式业务审批仍由符合模块规则的员工执行。草稿申请保留发起时的审批模式，切换任务模式只影响后续申请。

任务发起单独检查 `agent_task` 权限。结果分享绑定具体接收人，访问时重查其当前权限。检查点可预览关联的业务草稿补偿项，由具备权限的人在业务模块处理。

`fmea.save_revision_draft` 的[控制措施修订](../../backend/app/services/agent_runtime/pfmea_control_drafts.py)只接受任务发起员工的请求。员工需要当前任务创建权、PFMEA 编辑权、结果各来源的查看权及对应对象授权。调用 `/api/agent/tasks/{task_id}/pfmea-control-drafts/` 下的 `choices`、`preview`、`save`，按结果、文件、批准快照、工序、失效原因和控制节点绑定一项变更。后续建议可以预填措施与原因，仍需重新预览和人工确认。版本快照和审计保留原批准版及回执关联。

修订依据只列出本次重新核对的 8D、IQC、供应商、所选 PFMEA 和控制计划回执。外部集成的历史回执没有保存可复查的精确查询条件，不作为本次修订依据。任务权限、控制计划查看范围和正式审批权限保持独立。

兼容的内部 `agent.read_task_service` 仍仅接受 `TENANT_MODE=single`。运行交付按租户事务绑定执行，并在读取历史时重查当前业务权限及全部来源授权。 [当前架构](../architecture.md#46-agent-模块权限内核与任务基础)
