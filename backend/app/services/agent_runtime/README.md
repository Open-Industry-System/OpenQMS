# Agent runtime services

## Pi Agent Core

标准受管 D4/D5 和通用会话使用 [Pi Agent](../../../pi-agent/agent.mjs) 的 `Agent.prompt`、`streamFn`、顺序工具执行和终止事件。每次运行使用独立进程。平台用 [标准输入输出适配器](../agent/pi_agent.py) 传递已注册的工具名、一次性随机编号和等待状态。Pi 进程以空环境启动，Node 文件读取权限限于运行目录，无模型密钥、运行令牌、业务正文、数据库连接或工具实参。调用编号必须属于当轮并按签发顺序使用。工具结束、超时或取消后回收进程，不启用 Python 备用循环。

[CAPA 回调](pi_workflow.py) 在每个模型回合及工具调用（含等待员工回复时的每次查询）重新核对身份。授权失败立即终止。仅对数据库或 I/O 异常使用原签发编号重试一次，避免重复写入。外部 SDK 的逐回合协议仍独立可用，不能接管已启动的 Pi 会话。Linux 受管启动客户端只能提交 `operation=agent`，不能直接执行模型工具。平台负责保存来源凭证、模型历史、审批和审计。

本机后端使用 Node 22.19 以上版本。从仓库根目录执行 `npm ci --prefix backend/pi-agent --omit=dev --ignore-scripts`。容器构建锁定依赖并将 Node 和 Pi 安装到后端镜像，开发时挂载 /app 不会覆盖 /opt/openqms-pi。发布新构建须重新确认执行工件和 Linux 转发模块摘要，重新登记策略和不可变模型部署。旧策略不自动升级。

## 推理与领取并发限制

[创建任务](task_service.py)按租户和发起人串行复核最近一小时的 60 个新任务额度。相同请求键和内容的重试可复用原任务。关闭附件时仍执行该限制。

[页面助手](../agent/assistant.py)和[受管任务启动](r5_executor.py)共用[并发名额](../agent/assistant_capacity.py)。受管任务在领取运行之前申请。同一用户最多 1 个、同一租户最多 2 个、同一 PostgreSQL 数据库的所有工作进程合计最多 4 个。每个在途会话独占一条额外短期数据库连接，覆盖推理、工具执行与 Pi 退出。命中上限返回 429 和重试间隔，不调用模型。事务级咨询锁由独立连接持有。即使请求取消，也需等受控子进程和 Pi 回调退出后才归还名额。

[回合状态](model_workflow.py)在受控进程退出或回合超时时清理。每进程最多保留 4096 个运行标识（含活动回合和防重放记录）。已结束的标识保留一个运行令牌有效期，下一次登记时回收。容量耗尽时拒绝新登记，避免提前删除仍有效的防重放记录。

[运行领取](run_dispatch.py)先校验业务命名空间并读安装凭据快照，在后台线程核验后才按安装、任务、运行依次加锁。安装锁内重新检查启用状态、版本、凭据代次与散列。受管 R5 仍要求平台进程提供内部能力。[失败计数](claim_limits.py)使用独立事务和 `public.platform_login_attempts`，以租户及安装维度分别保留每分钟 30 和 5 次校验额度，未知安装共享租户内的一个计数。成功校验归还名额，失败计数不受业务失败回滚影响。超限返回 429，不保存明文身份或口令。

## 结果交付

[运行时权限检查](runtime_access.py)在消息领取、确认、历史读取、证据交付、只读检查点、事件与结果保存及结束任务前复核权限。先锁定安装、任务和运行，再按固定顺序锁定报告、员工、角色、角色权限、厂线成员关系及插件和任务授权。对于这些权限行，遇到写入冲突时拒绝交付。锁内重新鉴权，写入操作持锁至提交，历史读取持锁至构造响应。模型推理和纯进度查询不持有这些交付锁。

[附件下载](../../api/agent_task_attachments.py)验证文件摘要后，在任务、报告、员工权限和附件记录锁内核对归属并提交下载审计。该审计记录获准打开文件，不证明接收完成。每段最多 256 KiB，在独立租户事务内重新核验权限、任务目标及文件状态，持锁至该段交给 ASGI，单段核验及发送合计最多 2 秒。撤权、冲突或超时会中断后续分段，客户端按 Content-Length 识别截断。已交给网络的字节无法撤回。

[共用适配器](../agent/pi_agent.py)只在 Pi 正常退出后交付最后一轮结果。无工具、无有效文本、无已保存建议或待确认操作的空结束必须失败。D4 的 `read_inputs` 将获准的 D2、D3 和 FMEA 投影绑定到模型所见的对应工具回复，执行器只收到 `prepared`。模型正文留在服务端。

员工轮询 `GET /api/agent/tasks/{id}/workflow` 时，[运行中检查](model_workflow.py)按当前员工、执行身份、模型绑定和来源快照复核。模型 HTTP 往返时已释放业务行锁。纯进度读取不参加写入准入，只能返回 `running` 和空的问题、检查点。查询中途出现的新问题留给下一次请求。问题仍需锁后复核。Pi 交付后，若任务仍为 `ready`，轮询对安装记录使用非阻塞共享锁，再复核员工权限和活动轮次，避免使用已经失效的运行令牌。轮询中的敏感问题交付限制单次数据库等锁 250 毫秒，冲突返回 503，稍后重试。已接受的消息历史按已提交水位读取，释放前重新核对身份和水位。终态按结果权限重读。禁止将进度检查用作内容交付或写入授权。见[在途请求门禁](../../../tests/quality_agent_gates/test_workflow_progress.py)。

[工作流](model_workflow.py)的 `status` 与 `delivery` 分开读取。等待时 `needs_input` 复用原来的问题和检查点。完成时[结算逻辑](task_delivery.py)按本任务、运行和报告核对 CAPA 候选或措施记录，存在时返回 `proposal`，详情仍从业务接口取。单纯 ACK 无法完成 R6。旧版 R5 只读客户端有实际依据回执时可返回无建议说明。失败返回 `failed`，已保存的记录仍可查。

受管任务的 `answer` 和 `no_result` 在结束事务内写入受限 AgentResult。完整性签名绑定租户与代次、执行人、任务、运行、报告、配置、租约和来源回执。重读要求任务所有者通过报告、来源及版本复核。无来源回执时仅给出平台固定提示。旧任务缺少交付记录时提示重新分析。完成审计只增记结果类型，说明不进入共享投影。详见[跨模块门禁](../../../tests/quality_agent_gates/test_pi_delivery.py)。

## 调查材料

[独立服务](investigation_drafts.py)只接收任务路径、结果 ID、预期模式和请求键。员工点击授权后在安装、任务、报告、账号及授权锁内复核所有来源。读取沿用受限结果交付，保存的材料只含脱敏来源摘要、支持与反对依据、待复核项及回执。仅接受可重建版本的 8D D4 元数据，可附加 IQC、供方、PFMEA、控制计划。ERP、MES、PLM 回执未保存原查询条件，混合结果整体不可申请。受管 D4/D5 模型交付继续执行各自契约。

[审核器](investigation_review.py)仅在部署启用 `AI_RELAY_ONLY`、配置受保护的 `LLM_BASE_URL` 且 OpenAI 兼容客户端模型与部署指定的 `LLM_MODEL` 一致时工作。复用模型并发名额、每轮额度、物理请求检查和出口限制。模型仅接收操作类型、权限已核对标记、业务阶段、影响、回执数与各类条目数。Pi 只收到控制句柄。审核期间释放业务锁，申请模式冻结。先分类，若标记复核、没有支持依据、有反对依据或待复核项，Pi 再请求深化复核。无效响应、超时、额度不足或缺少 Pi 时转人工。重试不会触发第二次推理，进程中断后仍在审核的申请可取消后重提。

申请、决定与保存按任务和请求键去重，审计记录操作人、策略、审核路线、模型、来源摘要和状态，不记录证据正文。重开时逐笔校验。版本已变化的材料停止展示，请从当前结果重新申请。员工可另行共享该材料对应的完整分析结果，接收人按既有共享策略获取来源，不获得任务权限。

## Controlled attachments

`attachment_storage.py` is a private filesystem primitive for scan-gated task attachments. It accepts only validated, server-generated namespaces and attachment UUIDs; it never accepts or returns filenames, storage keys, or paths. The storage root and namespace directories are `0700`, staging files are `0600`, symlinks are rejected, and `promote`/`open_clean` revalidate the caller-provided SHA-256 and size.

`clamav_scan.py` is an internal ClamAV `zINSTREAM` wire client. It sends `zVERSIONCOMMANDS\0`, then `zINSTREAM\0` and big-endian chunk frames ending in a zero-length frame. It uses one bounded 60-second-or-less exchange, accepts only a strict single `OK`, `FOUND`, or `ERROR` result, and collapses connection, timeout, malformed, and daemon-error cases to `unavailable` without exposing daemon failure text.

`task_attachments.py` commits per-task and per-user inflight quotas before receiving client input. Bounded staging owns no scanner slot; the scanner slot is acquired only after the complete local staging descriptor can be rewound. A separate short metadata lock coordinates staging creation with recovery snapshots and orphan sweeps. Recovery preserves live reservations and expired reservations cannot resume into publication. Busy scanner admission removes staged bytes and releases quota rather than retaining an unbounded queue.

`attachment_budget.py` reserves capacity across tasks before staging. Tenant
tables account for owners and tenants, and public.agent_attachment_retained
accounts for all registered namespaces in the deployment. Keep a pending
charge until promotion settles the verified size. Only release quota after
physical deletion. The lifespan worker retries incomplete transitions and
expired attachments every five minutes in batches of 64 per namespace. It
does not sweep orphans from a partial list.

`attachment_recovery.py` is platform/maintenance-only reconciliation. It serializes
with the attachment pipeline, finishes only durable `promoting`, expired
`scanning`, and `purging` metadata states in the exact current live namespace,
and preserves unknown or historical namespaces. Whole-generation removal requires
a durable exact platform disposal record (`test_rebuild` or future
`tenant_destroyed`); it never relies on upload-owner authority and cannot publish
an orphan file. When attachments are already enabled, startup validates and runs
one bounded reconciliation pass. A live pipeline lock defers that pass; other
validation/recovery failures leave attachments closed for that process. The fixed
`python -m app.cli.agent_task_attachments reconcile` command exposes the same
aggregate-only maintenance pass without accepting paths, tenants, or wildcards.

These primitives are not routes and do not enable attachment upload, plugin/model delivery, or lifecycle behavior.


## R5 D5 命令（T4 历史切片）

`d5_commands.save_proposal` 从签名 run 重新解析目标，沿用安装→任务→运行锁，随后锁 CAPA、完整来源父行和当期 ACL。保存、并列备选及明确替代在同一事务内写建议、任务序号、命令账本和引用审计。`POST /api/agent/runtime/capa/d5/proposals` 已登记但 `model_d5_proposal_v1` 不在 profile 目录，默认拒绝；metadata、R4b 与员工凭据均不获得写能力。

来源闭环与重试合同见 [R5 D5 建议服务说明](../../../../docs/development/capa-d5-proposals.md)。上述是 T4 当时的边界；后续受控路径及当前 R6 见下文。T4 的真实数据库测试只替代最终 R5 准入条件，仍执行签名 run、既有 canonical 安装/任务来源授权及实时 ACL；没有调用模型。

R5 T6 adds a default-off Darwin controlled model pilot, immutable selected model
versions/task bindings, a managed-only claim path and platform-owned pinned model
HTTP egress. Historical task DTOs expose only the original model ID/name/version.
Failed or unknown model sends leave control audit attempts, not usable D5 basis.
See [R5 model egress](../../../../../docs/development/r5-model-egress.md) for approval,
credential references, exact network isolation and checkpoint compatibility.

## 模型凭据与接收方

宿主在私有执行策略的每个 pilot 内配置 `model_recipients`。每条记录将一个凭据引用绑定到类别、厂商、协议、模型、完整服务地址和 IP 集合。租户管理员只能登记当前租户及安装已获宿主批准的组合。旧策略未配置时拒绝模型登记和出站。D4、D5 都在审计提交后重新锁定原任务部署，复核批准后才解析凭据。变更私有策略后需重启所有后端进程，升级时还需重新核准启动器摘要并登记新部署版本。配置示例见 [R5 模型出站说明](../../../../../docs/development/r5-model-egress.md)。

## R6 当前受控路径

任务运行总开关与受控执行总开关默认关闭；`R6_GENERATION_ENABLED` 默认 true，仅在全部总准入满足后允许新生成，置 false 用于兼容停生成。启用须同时满足固定安装/能力、当前执行身份及全部来源、平台批准不可变模型部署、受管工件和受控 profile。`model_d4_candidate_v1` 从当前 D2/D3 与完整授权来源生成待验证候选；`model_d5_proposal_r6_v1` 仅从员工已确认且独立验证的正式根因及完整证明生成待采纳建议。旧任务按原身份处理，不自动转换为新 profile。`source_discovery.py` 以实际当前报告、来源、安装和部署推导入口，前端不提供授权事实。

Linux 受控试点仅接受 R6 D4 和 D5 profile 的 schema 3 策略。策略在原有工件、解释器和启动器摘要基础上固定 `linux_worker.py` 与父进程转发模块 `linux_executor.py` 的合并摘要。应用须以非 root 用户运行，宿主须为 x86_64 或 aarch64，提供 Landlock ABI 3 及以上和 `libseccomp.so.2`。策略加载时检查子进程能否实际建立两层限制。启动时再次检查摘要。沙箱进程不继承模型凭据或运行令牌，文件访问、创建进程和网络系统调用均受限。平台保留令牌，通过管道代发允许的 API 请求，地址固定为策略内的数字回环端口。D4 检查点端点只对 D4 profile 开放。

在符合条件的 Linux 容器中设置 `OPENQMS_LINUX_EXECUTOR_WITNESS=1`，从 backend 目录执行 `python -m pytest --noconftest tests/services/agent_runtime/test_linux_executor.py`，可用合成数据验证实际沙箱和平台回环转发。环境与租户批准依据仍见 R6 操作说明。

D4 候选保存不写 Root/V/P；普通员工确认另走 CAPA 服务，当前 EDIT、对象/完整来源和版本在锁后重验。D5 命令只保存建议，正式采纳和版本化更正均由员工发起。正文交付的每个物理出口重新核验来源、版本、部署与当前授权；禁止用旧 receipt、缓存草稿或元数据投影替代正文许可。受限正文不进入审计 payload，审计记录引用及控制事实。

当前 CAPA 服务职责见 `capa_d4_candidates.py`、`capa_d4_confirmation.py`、`capa_r6_delivery.py`、`capa_d5_corrections.py`、`capa_r6_local_closure.py` 和 `capa_entry_switch.py`（位于上级 services）。切换先持久关闭受理，再排空旧实例和事务、核清未知提交，最后记录 T。失败保持 draining；只关闭新生成仍保留安全人工、更正、历史/审核/PPT，不能恢复已退役旧入口或降级数据库。

原历史真实模型 C9 是保留失败与人工续接过程的组合证据，原 C10 是该旧构建的同数据双进程证据。Task11 的过期 ORM 入参修复及测试驱动更新后，旧证据不能替新候选签收；必须先通过最终源码确定性全量，再在新隔离环境、正常批准的新模型部署及新报告上完成真实 C9 与同份新数据 C10。2026-11-18（Asia/Shanghai）已完成本轮确定性门禁；独立 Terra 请求和原地址绑定 TLS 探测已连通；用户授权的额外验收地址分类接受签名 IPv4 198.18/15 映射，生产 TLS/SNI、DNS-pins 及完整来源/权限保护未变。本次 `be42580` 真实 C9 已取得原始单次 1/1 PASS，同份新数据 C10 已实际 21/21 PASS，589 个内部合同用例及 31 条语义覆盖绑定本次执行，审计 62→64→66 且新增模型调用 0；不用旧构建或受控结果转签。最终独立复审与本地交接尚待完成。全量本地检查与新增 R6 原生/浏览器另记 C11；没有正式目标与发布批准时不得生成可用的正式 release manifest。实际 CLI 与精确兼容身份见 [R6 操作说明](../../../../docs/development/r6-entry-switch-operations.md)，证据详见 [R6 台账](../../../../docs/development/r6-entry-switch.md)。

## R7 PFMEA 影响评估内部契约

CAPA 通过 `capa_impact_material.read_material` 解析当前正式修订、验证证明和已采纳措施，产出版本及继承来源的不可变绑定。FMEA 的 `fmea_impact_projection` 读取正式批准版本，返回有界工序候选或完整工序链的规范页。批准版本须有同次发布审计记录的工厂、产品线和快照哈希，缺少范围证据的历史快照不参与评估。

员工接口挂在 `/api/capa/{report_id}/pfmea-impact`。员工选择正式批准快照，创建绑定任务并启动。[Pi 适配器](pfmea_impact_pi.py)驱动读取材料、查询工序、确认规范页和提交逐措施评估。Pi 进程只接收工具名和一次性句柄。服务端保留运行租约，从正式材料和回执重建模型上下文，并在每个工具以及模型响应返回后重新核对当前授权。

释放前在当前权限及数据库锁内提交可能释放回执和预算。只有独立确认了全部规范页的同一范围才能产生覆盖回执。图链缺口和预算耗尽返回有界状态，供逐措施标出待核信息；这类回复无法确认成规范页。现有正式来源没有可逐措施验证的排除依据，平台据此限制「未发现影响」的提交。结果、全部实际来源关联和 run 终态同事务保存。报告侧栏的历史列表、正文和证据按审阅者的当前权限复核原始完整来源。任务、结果和证据使用专属入口；正式 CAPA 和 PFMEA 保持业务边界。

试点只在 `TENANT_MODE=dev` 且 `AGENT_TASK_RUNTIME_ENABLED` 和 `AGENT_R7_PFMEA_IMPACT_ENABLED` 都启用时受理。`AGENT_R7_PFMEA_IMPACT_POLICY_FILE` 指向宿主预置的私有文件，采用 `schema_version=3` 和 profile `model_pfmea_impact_v1`，绑定 `tenant_id`、`tenant_generation`、`installation_id`、`credential_epoch`、`plugin_version`、带时区的 `expires_at` 和非空的 `model_recipients`。每个接收项都要登记 `credential_ref`、`kind`、`provider`、`model`、`api_protocol`、`base_url` 和 `allowed_addresses`。部署登记和推理出口都核对完整接收项，沿用[受控模型出口](../../../../docs/development/r5-model-egress.md)的凭据解析和限量传输。安装使用 `openqms.controlled-pfmea-impact` 和登记的四项精确权限，模型部署以同一 profile 登记本地回环接收方。停用安装使未结束的租约失效，历史结果继续按当前读取权限提供。

### 自动评估与工程决策

[后台巡检](../fmea_impact_worker.py)按报告准备已获授权的任务。一个报告内按类型和登记顺序将待评估文件逐对分组，一组最多一份 DFMEA 和一份 PFMEA。同类型文件和不同报告不并行。每组持有一个执行人名额，其他助手请求、手动任务和其他巡检进程无法同时占用该执行人。两份并发文件分别申请租户和全库名额，合计仍受 2 和 4 的限制。额外名额由另一条数据库连接申请，避免同一事务重复取得同一把咨询锁。

- 没有基础名额时留待下一轮。有一个名额时两份依次执行。有两个名额时分别启动原有 Pi 流程，先结束的一份归还额外名额，最后一份退出才释放执行人名额。取消巡检会等待子任务退出。
- 每份文件单独绑定租户代次、数据库会话、租约、模型预算、批准版、来源及结果。材料或权限变化时按文件重新核对。已经运行的任务只读安装与模型部署，使用 PostgreSQL 行级共享锁阻止并发修改。任务、运行写入及领取仍在独占锁内。等待模型时不持有业务行锁。
- 每份完成后立即独立发布，另一份仍可继续或失败。不会为凑齐一对而复评已经完成的文件。人工决定、版本失效和重试规则不变。

自动评估从本文件适用的已验证根因、正式采纳的措施和获准的批准版中寻找检索词。完整名称优先，零件或工序有歧义时由模型选择检索方式。Pi 仍分别调度目录查询和规范页读取。仅在第一页只有一个候选且没有后续页时预读该范围的首个规范页。查到候选不能证明覆盖，模型只能依据已确认的页面提出调整。

查询和读页经过原有授权、预算与独立确认。检索词只在本次运行内与查询回执对应，包括查空的词。首次查询按首尾去空白、忽略大小写去重，续页仍按原词及签名游标核对。相同范围的相同页不重复释放。重复后提示模型一次，连续重复时结束并返回无结果。重新评估从空记录开始。原手动试点保留显式查询和读页流程。

在原有 R7 私有策略中增加可选的 `automation` 对象。以下标识须替换为试点中已获授权的实际 UUID。先按上述契约登记安装、逐对象授权与模型部署，再配置执行人、部署和适用范围并重启试点应用。缺少配置时仍走旧版手动试点。不要把凭据放入此对象。

```json
{
  "automation": {
    "actor_id": "<authorized-employee>",
    "deployment_id": "<approved-deployment>",
    "reports": [
      {"report_id": "<report>", "fmea_ids": ["<design-document>", "<process-document>"]}
    ]
  }
}
```

#90 后续增加员工逐文件确认。先仅登记报告（`fmea_ids: []` 也可），在 8D 卡片核对候选依据。通过 `POST /mappings` 提交单个 `fmeaId`、`versionId`、当前候选的 `token` 以及 `confirm` 布尔值。服务端重读有权查看的报告、产品关系及批准版本，追加确认或解除记录与业务审计。旧 token 不可复用。原有自动名单须补做业务确认。宿主随后登记具体文件及逐对象授权，员工确认不改变私有名单和授权。未列入名单、依据已变化或已解除的对象不能自动运行。任务创建和每次模型及工具调用的现有来源检查同时复核关联，关联变更后旧请求键失效。业务关联说明、生产件和项目记录不加入模型输入。

每个报告最多登记 32 份候选，每个试点最多 100 份报告。ID 只限制范围，不能授予读取权。所有授权仍由原安装、员工和源模块核验。后台按轮检查已提交材料，每轮结束后等待 5 秒。原有任务唯一键和认领租约防重。部署或正式依据更新后重新检查。读取 `GET /overview` 和写入 `POST /decisions` 均使用原报告前缀，写入需提交当前结果、决定序号与理由，新版落实还须提供核对版本。无依据的否定结论只在当前 Pi 提交工具内自动补交一次。原始依据不合法仍然拒绝发布。

[产品流程和验收边界](../../../../docs/superpowers/specs/2026-12-28-8d-fmea-impact.md)
