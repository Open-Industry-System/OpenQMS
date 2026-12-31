# Agent 任务私有附件操作指南

## 范围与默认状态

R4b-2 附件默认关闭：`AGENT_TASK_RUNTIME_ENABLED` 和
`AGENT_TASK_ATTACHMENTS_ENABLED` 必须同时为 true，且必须配置由服务身份拥有、
0700 的绝对私有 `AGENT_TASK_ATTACHMENT_STORAGE_ROOT` 和健康的 ClamAV host/port。
缺任一项即失败关闭；关闭在租户解析、认证、multipart 读取、数据库和扫描器连接前返回 404。

该实现仅限单节点私有卷。clean/staging/runtime 卷不与 ClamAV 或插件共享；scanner 没有宿主机端口。`AGENT_TASK_ATTACHMENT_STORAGE_ROOT` 不能位于任何由本应用实际 `StaticFiles` 挂载的目录之内，也不能包含静态挂载目录；部署运维必须保证该根目录没有被反向代理、静态站点或其他公开文件服务挂载。
生产对象存储、预签名 URL、S3/MinIO、多副本共享存储及生产启用均**尚未获批**。

## 限制和数据边界

- 每文件最大 20 MiB；同任务最多 5 个 `scanning`、`promoting` 或 `available` 附件；同一租户用户跨任务最多 5 个未过期 `scanning` 或 `promoting` 上传；保留期 168 小时。
- 启用附件时，每个租户内每位用户每小时最多新建 60 个任务，幂等重试不重复计数。跨任务文件数和字节同时受限。每用户 25 个、250 MiB，每租户 250 个、2 GiB，整个部署 2000 个、8 GiB。单库部署按一个租户计算。
- 在写入 staging 前按单文件上限预留，提升时按实际大小结算。`available` 和 `purging` 均占额度，过期或删除失败的文件要等物理删除成功才释放。另预留至少 128 MiB 磁盘空间，检查时扣除尚未结算的上传。容量不足时拒绝新上传。
- 升级前暂停上传、删除和后台清理并等在途任务结束。public 迁移 `20261223_attachment_budget` 在 `agent_attachment_retained` 中回填 public 和已登记租户的现存文件，只保留命名空间、附件 ID、字节和预留状态。核对总量后再启动新版本。降级同样要求停写。
- 使用独立、有硬配额的私有卷，避免占满系统盘。一次性 E2E 使用 512 MiB 的 tmpfs，卸载后数据消失，禁止用于持久存储。其他获批环境需在启用前核对卷上限、预留空间和监控。
- 只允许 `.pdf`、`.png`、`.jpg`、`.jpeg`、`.txt`、`.csv`、`.docx`、`.xlsx`；扩展名不是安全结论。
- 只有扫描完成且状态为 `available` 的文件可通过受权后端流下载。响应固定为 attachment、octet-stream、nosniff、no-store。
- 文件、路径、存储键、下载 URL、解析结果和字节绝不发送给插件、模型、worker、消息、结果、检查点或浏览器持久化。
- 前端不预览、不读内容、不用 FileReader；唯一例外是用户于 2026-10-18 明确批准的、认证下载时创建一次 Blob URL 以立即触发下载，随后移除 anchor 并 revoke，绝不持久化或复用。

## 扫描、故障和维护

受控 profile 使用 `clamav/clamav:1.4.3_base@sha256:be37f82c9cccf6c2559a44b8fb537e6f11e8547b37988650b169c4540c2f298c`。
`docker/clamav/clamd.conf` 固定 20 MiB 流/文件/扫描限制、加密和超限告警、单线程/队列。验收必须记录 daemon/definitions 版本，并以真实 `VERSIONCOMMANDS` 与 EICAR `FOUND` 证明，不得以 always-clean fake 代替。

上传先提交用户、任务、租户及整个部署的配额预留，再在私有 staging 中完整接收有大小和期限限制的字节。客户端传输时不持有扫描槽。对账通过短元数据锁与文件创建及提升互斥。扫描期间不持有提升锁，过期清理后的文件不能重新发布。

- 完整上传后，所有 API 进程通过同一 PostgreSQL 队列轮候。部署内同时最多 3 个租户参与，其中 1 个扫描、2 个等待，等待上限 62 秒。实际等待还受 120 秒请求期限和暂存期限约束，须预留完整扫描时限和 5 秒的元数据处理时间。每个租户无论用户、任务或代次只占一个位置。已有其他租户等待时，刚扫描结束的租户须重新排到队尾。
- 同一租户每 5 分钟最多使用 120 个扫描秒。按 10 秒分桶，计入最早的部分桶。扫描前预扣单次扫描期限，正常返回后按实际耗时向上取整结算，至少计 1 秒。进程失联或请求取消保留预扣。额度计入现有公共限流表，无需新增表。升级前暂停上传并等旧进程结束，避免混用两种锁。
- 暂存前容量不足仍返回 `503 ATTACHMENT_CAPACITY_BUSY`。完整接收后遇到队列或扫描额度暂不可用时，返回 `202`、`Retry-After: 60` 和原附件的 `scanning` 状态。暂存仍占用完整预留额度，不可下载。用户稍后在原任务点击「重试扫描」，系统向 `POST /api/agent/tasks/{task_id}/attachments/{attachment_id}` 发送无文件请求，重新核对上传人、租户代次、任务授权、原文件大小与摘要，再扫描。重试消耗上传尝试额度，不能延长首次暂存后的 15 分钟期限。到期后由对账清理，文件需重新上传。

EICAR、加密或超限启发式命中为 `422 ATTACHMENT_MALWARE_REJECTED`；scanner 超时、不可达或协议错误为 `503 ATTACHMENT_SCANNER_UNAVAILABLE`。两者删除 staging、保留最小失败记录以追踪，且没有可下载对象。权限/任务/坐标变化拒绝或撤回访问；列表、下载、删除和提升均重新核验当前事实。下载在 clean 文件完整性校验后，再次读取当前身份、权限和目标绑定，并刷新附件状态、期限及存储/内容标识；并发撤权、目标重绑、过期或元数据变化时不交付描述符。最终检查、审计提交失败或请求取消时关闭已打开文件，审计提交异常还回滚未完成事务，避免后续误记成功下载。

服务启动时执行完整对账。运行期间每 5 分钟处理到期和未完成的记录，每个命名空间每轮最多 64 条，锁繁忙时 30 秒后重试。周期处理不会用部分记录判断孤立文件。

对账仅清理已有记录所属的 live namespace 中可证明安全的遗留 staging/状态转换；普通 maintenance、failed/suspended/deactivated 或 generation 改变必须保留未过期字节。`expires_at <= now` 的记录在列表中立即不可见，即使清理尚未运行；对账以 `available -> purging` 的已提交状态后删除 clean 字节，再提交 `purged` 和系统审计。历史 generation 中有持久化记录的已过期对象可按该记录清理，未知历史 namespace 则只保留并告警。整代删除只能有平台 `tenant_attachment_storage_disposals` 的精确、已提交 `test_rebuild`（或未来 `tenant_destroyed`）授权；每个 disposal 是 append-only 记录。过期和用户删除均经 `purging -> purged` 两阶段，不能硬删除记录。

## 实际验收和资源处置

运行 `make agent-attachment-e2e`。它创建随机 Compose project、专用数据库、storage/runtime/definitions named volumes；ClamAV 仅在 Compose 网络中。浏览器 bridge 仅发布 `127.0.0.1:8008` backend HTTP，主机 Playwright 使用已安装 Chromium；绝不发布 scanner。目标先跑真实 API/ClamAV 过程测试，再跑真实登录、default-off、clean 保存下载字节、EICAR、scanner unavailable、撤权和关闭清理的浏览器测试。无论成功或失败，trap 只删除该随机 project 的容器和 volumes；不触碰共享开发、生产或 parent-owned 容器/目录。

验收结束应记录命令、exit code、镜像 digest、scanner/definitions 版本和清理结果。任何生产存储、重扫策略、tenant destruction 或多节点设计须独立评审。
