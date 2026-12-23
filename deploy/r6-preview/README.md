# 共享测试站的 Linux R6 租约

共享站以本轮 PR 的 CI 测试合并提交构建应用。受信控制器来自默认分支，宿主安装的控制器文件清单须与工作流一致。共享站使用一个独占测试位。排队、确认、释放和发布见[共享测试队列](../../docs/shared-test-queue.md)。保留正在使用的租约时，先在独立数据库和网络演练；切换公共地址将结束旧测试位，旧库需要留存时应先按维护要求完成备份及恢复验证。

在验收计划中同时声明 `r6-chat-d4` 和 `r6-chat-d5` 后，受信队列要求部署具备 R6 能力。宿主依据该 PR 已审核的策略为每个通过 CI 的新版本签发独立授权。缺少授权或初始化失败会阻止发布，避免把只能手工填写的普通预览交给验收人。其他 PR 继续使用常规预览。

共享后端延续预览容器的 512 MiB 内存和 128 PID 上限。关闭附件时也保留[任务创建与推理限制](../../backend/app/services/agent_runtime/README.md#推理与领取并发限制)。收到 429 后按响应中的重试间隔等待，避免反复新建任务。

## 受信主机准备

在专用 Linux 测试机从已复审的控制器版本安装完整控制器及[中继服务](install-relay.sh)。确认内核支持 Landlock ABI 3 或更高版本，应用以 UID/GID 2002 运行，容器中有 libseccomp。运行真实内核的执行器测试。上游试用凭据由运维从既有测试密钥库置入 root 专属文件 `/etc/openqms/r6-preview/openai-trial.key`（0600），只由 systemd LoadCredential 配给独立的中继账号。宿主不得把上游凭据注入候选应用或通用 CI。

策略目录只挂载一次。控制器只在已批准租约的初始化进程中指定可写，允许创建 `enroll.lock` 并原子发布策略。迁移、预检及常驻后端均只读。不要用 `compose run --volume` 覆盖同一目标，Compose 可能沿用原来的只读标志。发布前核对 Docker 实际挂载，目录须来自当前租约且只读。更新受信清单时按[共享队列运维流程](../../docs/shared-test-queue.md)协调共享及生产宿主的控制器版本。

## 批准候选和新租约

Pi Agent 版本使用后端镜像自带的 Node 和 `/opt/openqms-pi`。验收时从实际候选镜像重新核对受管启动客户端和 Linux 转发模块摘要，重新登记策略及不可变模型部署。旧租约、旧工件摘要和以往的模型调用结果不能证明本版已运行 Pi。不要向 Pi 进程注入中继密钥或运行令牌。见[执行边界与本地检查](../../backend/app/services/agent_runtime/README.md#pi-agent-core)。

### 自动授权

共享测试宿主的运维人员先核对同仓开放 PR、受信验收计划、实际镜像内的执行器与 Linux 沙箱，再为该 PR 单独写入 `/etc/openqms/r6-preview/policies/<PR 编号>.json`。目录和文件分别由 root 持有，权限为 0700 与 0600。文件只允许以下五个字段，禁止附带密钥或由 PR 提供执行器摘要。

| 字段 | 审核依据 |
| --- | --- |
| `pr`、`plan` | PR 编号整数、共享验收计划的 64 位小写十六进制摘要 |
| `expires_at` | 本策略截止的 Unix 秒。每轮授权最长 72 小时，且不超过策略截止时间 |
| `upstream_address` | 在中继网络确认的 api.openai.com 地址，调用仍校验证书与域名 |
| `pins` | 已查验的 `artifact`、`interpreter` 路径和各自的 `_sha256`，以及 `launcher_sha256`、`linux_runner_sha256`。Linux 组合摘要沿用运行时算法 |

从已核验的单次批准转换时，只取同一 PR 的 `pr`、`plan`、`upstream_address` 和 `pins`，另设策略截止时间。原子写入后核对权限。移除策略会停止后续自动发放，已签发的租约仍按原截止时间运行。紧急撤销时还要按队列流程释放该租约。换 PR、改验收计划、变更执行器或受信沙箱测试时须重新复审。策略仅用于共享预览。

单次批准仍可使用 `/etc/openqms/r6-preview/candidates/<完整测试合并 SHA>.json`。在上述五项之外，还须包含完整的 `head`、`sha` 和上一租约 `previous_lease`，其截止时间距今不得超过 72 小时。两种批准并存时都须有效、执行器和地址相同，取更早的截止时间。

### 部署门禁

1. [受信工作流](../../scripts/oracle-shared-test.py)核对 CI 和计划，在部署前由[宿主队列](../../scripts/oracle-shared-test-remote.py)持锁写入本轮 PR、head、合并提交、计划和租约。工作流不得指定上游、执行器或权限。
2. [初始化](../../scripts/oracle-r6-preview.py)在数据库启动前读取停止状态镜像中的工件，核对四个摘要和 Pi 桥接代码。无网络、无应用凭据的容器须通过 Pi 握手和两项固定版本的 Linux 沙箱检查。随后初始化租户、演示身份、空白报告、来源授权和 D4/D5 两项部署。
3. 两组工具各做一次真实的合成 Responses 探测。检查当前运行镜像、只读挂载、中继就绪状态和租约套接字。对照数据库与执行策略核对租户、代次和两项安装 ID。只有 D4 具备发起条件时，不要求页面提前开放 D5。
4. 发布临时路由并保持 `deploying`。从公网验证报告和版本标头，[以演示工程师检查](../../scripts/check-r6-assistant.py)两项模型的版本与安装 ID、当前任务入口及右侧助手真实回答，然后退出。复查 GitHub 最新候选和宿主授权，全部通过后才转入 `testing` 并发布验收链接。
5. 失败时关闭本轮入口并清理本轮资源，按[部署失败后重试](../../docs/shared-test-queue.md#部署失败后重试)处理。常规轮询复核已有凭证，不重复发起模型探测。部署测试不会填写报告或代替人工签收。

队列接收新的 `deploying` 租约后，控制器在分配预览数据库前对照 PR、head、合并 SHA、计划和新租约身份。已清理的旧发布记录可以保留。重试同一租约时继续使用已持久化的授权。每个新租约使用独立的 `r6-<lease>` 业务租户。控制器从登录页使用的[同一份演示配置](../../scripts/oracle-preview-initialize.py)读取三种账号，在合成库内创建本轮身份和空白 D4 报告，保留默认产线并将合成工厂设为首选。重试不会重置已填写的报告。另一个 D4 专用门户的私有账号不加入该工厂。

## 浏览器授权

[PR 验收评论](../../scripts/pr-preview-acceptance.py)直接链接到本轮合成报告。任何访客都可以选择「质量工程师」`demo-engineer` 登录，在租约有效期内调用 AI 并修改这份报告。访客共享本轮操作进度和 120 次 Responses 请求总额。新版本首次探测消耗其中两次，请只使用合成数据。链接只包含报告 ID，不携带授权串、会话或模型密钥。

- [网页入口](Caddyfile)在相同来源显示已有登录页，登录完成后回到本轮报告。已登录用户直接进入报告。URL 的 `r6=1` 仅控制导航，不赋予权限。使用其他角色登录时，先退出再从评论进入。
- [身份检查](access.py)只连接内网，逐次请求后端 `/api/auth/me`，核对当前租户中有效的 `demo-engineer` 和 `field_qe`。代理固定租户、剥离 Cookie 和旧授权头，拒绝过期操作。应用继续核验业务权限、工厂、产线、模型、来源和报告状态。Viewer 和经理不能调用此处的报告 AI。
- 新租约不再生成浏览器授权链接。旧版发放保留其已固定的入口直至迁移或释放，不要在 PR 中公布旧凭据。发布前核对只读配置、报告 ID、身份服务健康、租户、版本和截止时间。生产和普通预览不加载此覆盖配置。
- [浏览器脚本](../../frontend/e2e/r6-shared-acceptance.mjs)仅在需要操作合成报告时使用。共享站输入文件仍为 0600，省略 `browser_grant` 和 `employee_password`。脚本核对 HTTPS 站点、版本和租约，打开报告并选择演示工程师登录。本机回环演练仍使用 `employee_password`。

应用的签名模型部署指向回环 18563，固定模型为 `gpt-6.1-terra`。无特权转发器仅可访问本轮 Unix socket。发布前控制器确认转发器与后台共用网络命名空间，且中继实际响应健康探测。凭据独立的宿主中继通过固定地址、TLS/SNI 向 OpenAI 发送 `POST /v1/responses`。函数工具限于 D4/D5 程序需要的集合，每次调用计入落盘的租约额度，过期后停止受理。正式材料和模型来源权限由当前报告的业务事务复核。

## 网页验收通知

默认由 [Oracle shared test](../../.github/workflows/oracle-shared-test.yml) 定时复核，也可[手动同步](../../docs/shared-test-queue.md#手动同步验收状态)。工作流使用 GitHub Actions 自带的令牌。共享测试机无需保存 GitHub 凭据，仍须安装模型中继并配置 R6 授权。旧宿主需从已合入的主线更新[共享队列程序](../../scripts/oracle-shared-test-remote.py)，[控制器自动同步](../../docs/shared-test-queue.md#自动同步控制器)不包含该程序。

如需在报告写入后尽快更新评论，可在共享预览 Linux 宿主启用[即时通知](openqms-r6-sync.service)。

1. 运维通过密钥管理渠道将独立、限本仓库的 GitHub 凭据置于 `/etc/openqms/r6-preview/github-dispatch.token`，root 所有，普通文件，0600。需能[触发工作流](https://docs.github.com/en/rest/actions/workflows#create-a-workflow-dispatch-event)和查询运行状态，使用细粒度 Actions 写权限。宿主须能验证并访问 `https://api.github.com`。不得复制开发者个人登录凭据或复用模型密钥。凭据只通过 systemd LoadCredential 提供给受信宿主进程，候选、浏览器和工作流均不接收。工作流沿用仓库机器人身份编辑评论。
2. 从已复审版本运行 `sudo bash deploy/r6-preview/install-relay.sh`。同步控制器或轮换凭据后重新运行安装脚本。用 `systemctl is-active openqms-r6-sync.service` 和 `journalctl -u openqms-r6-sync.service -n 30` 核对服务与运行编号。不要输出凭据。若反复失败，核对令牌有效期、Actions 权限、主线工作流和网络。
3. 用新的独立合成租约完成[网页验收](../../docs/shared-test-queue.md#r6-报告聊天签收)。检查没有手工触发时，原评论随操作更新，用户签收前测试位未释放。签收后检查控制器清理记录与最终人工验收检查。部署时检测进程存活不能代替本项实测。
4. 如需停用即时通知，执行 `sudo systemctl disable --now openqms-r6-sync.service`，再移除专用凭据。定时和手动同步继续生效。每轮只在宿主该租约目录保存 `sync.json`，内容为事件摘要、运行编号及重试状态。

## 员工验收和退场

在 PR 验收计划中声明成对的 `r6-chat-d4` 和 `r6-chat-d5`，检查点均为 `/capa`。发布后从该版本的员工页面用同一份报告完成 D4 候选确认、独立验证和 D5 采纳，刷新核对正式结果。共享队列自动读取本轮业务记录与模型审计，在 PR 评论更新操作进度并生成验收凭证。无需手工上传文件，最后仍由验收人提交本轮签收评论。测试站、CI 或通用模型探针单独通过时，员工聊天仍待验收。[网页操作和签收](../../docs/shared-test-queue.md#r6-报告聊天签收)

租约释放会停止专用中继，回收身份检查容器并清理中继口令及旧版浏览器凭据。每个新镜像独立核验。内核或执行模块变化时重新检查沙箱和批准范围。保留已验版本和旧签收的原始标识。
