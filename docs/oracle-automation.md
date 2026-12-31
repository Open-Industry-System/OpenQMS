# Oracle 自动发布与 PR 预览

本流程必须先将生产基线与 main 集成并验证，再安装保护分支中的控制脚本。工作流通过仓库变量 `ORACLE_AUTODEPLOY_ENABLED=true` 显式启用；配置完成前保持未设置。预览另需 `ORACLE_PREVIEW_ENABLED=true`，在 release guard 与初始化验收完成前禁止启用。此文档描述自动化代码与安装前提，不代表已完成 Oracle 部署、DNS/TLS 验证或 GitHub 凭据配置。

## GitHub 配置

创建 `oracle-production` 与 `oracle-preview` environments。两个 environment 配置 `ORACLE_SSH_KEY`（专用部署私钥）与 `ORACLE_KNOWN_HOSTS`（带外核实的主机公钥，禁止运行时盲目信任 ssh-keyscan）。配置 `ORACLE_SSH_TARGET` 为 `openqms-deploy@主机标识`，标识须与已核实的主机公钥匹配。不要复用个人管理密钥或授予部署账号 Docker socket 权限。

### 预览发布的 CI 证据

[发布门禁](../scripts/oracle-ci-gate.py)读取 GitHub 的运行和工作流 ID，按当前主线、PR head、实际 merge 三个提交读取完整 Git 树。接受回执前，三份工作流、门禁脚本、用例登记表、回执生成器和受保护的依赖配置须匹配文件模式与 Git 对象 ID。树不完整、关键文件缺失或被替换都会阻止使用这些回执。变更生产回执的代码时先单独评审合入主线，再更新业务分支并重跑 CI。后端内部边界自动验收共用这项核验。

普通预览仍会执行候选应用代码。PR 作者与 CI 原始触发者均有维护或管理权限时可沿用原发布路径。否则须由两人以外的维护者或管理员在 GitHub 上批准当前 head，再重新执行门禁。仅重跑 CI、批准旧提交或撤销评审均无效。评审历史达到 100 条时门禁拒绝基于不完整列表授权。发布授权与用户对预览产品的验收分开进行。

### 生产 SSH 通道

1. 在服务器上为生产部署单独运行仅监听回环地址的 sshd。只接受 `openqms-deploy` 的生产公钥，强制执行 `/usr/local/bin/openqms-deploy-ssh production`，只允许本地转发到 `127.0.0.1:5432`。禁用密码、终端、代理、X11、Unix socket 及远程转发。更换密钥时同步更新该入口的授权文件。
2. 为该监听地址创建独立的 Cloudflare Tunnel，未知域名返回 404。隧道凭据只保留在服务器上。在 `oracle-production` 环境设置 `ORACLE_PRODUCTION_SSH_TUNNEL` 为专用小写域名，不含协议、端口或路径。工作流校验固定版本的 cloudflared 后用它建立 SSH 连接。`ORACLE_SSH_TARGET` 仅用于选择账号和匹配主机公钥。隧道不可用时发布停止。
3. 首次切换前保留管理连接。以 main 的自动发布验证租约、传输、备份、构建、数据库转发和上线，核对生产入口日志及发布版本。确认可从 Tailscale 新建管理连接，再关闭公网 TCP 22，复查 HTTPS 和管理连接。发生故障时从管理通道修复隧道并重试当前发布，禁止跳过主机公钥校验。

共享预览沿用独立的 Mac 通道。仅旧版 Oracle 预览可选 `ORACLE_USE_TAILSCALE=true`，需要单独配置预览环境的 `TS_OAUTH_CLIENT_ID`、`TS_OAUTH_SECRET` 和访问规则。生产任务不加入个人 Tailscale 网络。

保护默认分支与工作流/控制脚本 CODEOWNERS，限制 environment 的分支及密钥读取。PR 代码不能提供发布脚本。自动预览仅接受同仓库、仍打开且作者当前具备 write/maintain/admin 权限的 PR；fork、只读作者与过期运行均拒绝。`pull_request_target` 清理仅使用关闭事件编号与受信默认分支的脚本，永不执行 PR checkout。

### 受信构建输入

生产及共享预览的部署运行器需要 Python 3.11 和 Docker Buildx。控制器从受信默认分支复制后端 Dockerfile 与 [requirements.lock](../backend/requirements.lock) 到独立构建目录。Buildx 使用空的主目录，只接收 PATH、HOME 和公开包索引地址。候选源码、GitHub 令牌、SSH 文件和部署配置不进入依赖构建。下载阶段仅允许锁定版本与 SHA-256 匹配的 wheel，安装阶段禁用网络，重新校验哈希并运行 pip check。部署运行器只将导出的库放入不含 pip 的临时虚拟环境，导入检查失败时停止发布。后端镜像从相同安装阶段复制运行时依赖。

更新依赖时，在无部署凭据的环境中用 Python 3.11 从 [requirements.txt](../backend/requirements.txt) 排除 pytest 和 pytest-asyncio，再用 `uv pip compile --only-binary :all: --generate-hashes` 解析完整依赖。分别在 Linux AMD64 和 ARM64 上用 `pip download --require-hashes --only-binary=:all: --no-deps` 下载，核对 PyPI 发布文件与 SHA-256。将两个平台实际使用的 wheel 哈希按精确版本合并到锁文件。复核版本差异、重新构建并运行迁移与应用导入检查，禁止回退到源码安装。

外部基础镜像和数据服务使用 `tag@sha256:摘要`。升级时从官方仓库读取 OCI 索引，核对原始字节的 SHA-256 和所需平台清单，同步更新 Dockerfile、生产及预览 Compose 和部署测试库引用。生产构建前会与受信控制器逐字节比对两个 Dockerfile 和 Python 锁文件。应用服务只使用本机构建的镜像，保留发布版本、实际镜像 ID 及回滚校验。摘要验证保证内容与审核版本一致，上游发布者身份仍需在升级时核对。

生产自动发布与预览共用隔离构建器 `openqms-preview-builder`。生产控制器在每次构建前核对本地 Docker 上下文、单个 Buildx 节点、独占构建网桥、实时 nftables 规则以及 2 GiB 内存、2 个 CPU、512 个进程的上限。检查失败立即停止。Compose 只解析生产配置，控制器仅向前端传递发布版本与启用演示时的公开参数。

前端 Dockerfile、构建上下文过滤文件、包清单与锁文件均须匹配受信控制器。依赖必须来自 npm 官方仓库且锁定 SHA-512。下载时禁用安装脚本，复制源码后在无网络环境编译。更新依赖后运行 [生产构建回归](../tests/test_oracle_production_orchestrator.py) 及 [前端构建检查](../backend/tests/test_production_web_contract.py)。启用前按[预览网络升级步骤](oracle-preview-setup.md#preview-network-upgrade)确认网桥和规则已由管理员安装。

### 生产扫描器

固定的 ClamAV 镜像为 `linux/amd64`。ARM64 宿主需要先验证 x86-64 兼容执行支持，使用 QEMU 时核对对应 binfmt 规则启用了 `F` 标志。生产健康检查向 `127.0.0.1:3310` 发送 PING 并校验 PONG，避免 `localhost` 优先解析到 IPv6。容器重建后按[附件扫描文档](development/agent-task-attachments.md)从后端核对引擎、病毒库、正常文件和 EICAR 测试结果。

## 发布身份与并发

`oracle-ci-gate.py` 从 GitHub API 获取成功的 `Test OpenQMS` 工作流、当前 attempt 的必要 job、实际 safe receipts。PR 发布 SHA 是当前 merge ref，要求 merge commit 的双亲严格等于当前 base/head，且全部 api/browser/frontend receipts 与该 SHA 一致。不能用 workflow_run.head_sha 代替测试过的 merge SHA。main 必须仍指向成功测试的 push SHA。

GitHub 会保留同一次工作流历次重跑的同名归档。门禁按当前任务清单中的实际执行时间核对后端、前端和浏览器回执。每个任务必须恰有一份在执行期间创建、未过期且工作流 ID 和分支提交均匹配的归档。单独重跑时，未重跑的任务沿用原执行时间。仅忽略同时早于本轮开始和对应任务开始的旧归档。清单不完整、时间缺失、同轮重复或有效回执不合格都会阻止发布，不能用旧的成功回执补缺。

初次授权发现受信 PR 的 base 已落后于默认分支时，运行摘要会记录 `superseded` 并跳过部署。部署前复查仍会拒绝期间失效的候选提交。回执的 SHA、状态或退出码不合格时，门禁按对应字段报告失败。

[发布门禁](../scripts/oracle-ci-gate.py)读取 GitHub 元数据或下载回执时，遇到 HTTP 408、500、502、503、504、超时、连接中断、临时 DNS 故障或响应读取中断，最多重试两次，默认分别等待 2 秒和 4 秒。若响应带有 `Retry-After`，至少等待指定秒数。只接受 0 至 60 秒的整数值，超出范围或格式无效时直接失败。HTTP 429 仅在带有效 `Retry-After` 时重试。

重试只重新发起当前 GET 请求，保留每次请求的 30 秒超时。重试提示写入标准错误，标准输出仍供工作流读取 JSON。权限不足、回执不符、提交过期或重试耗尽都会阻止发布。此机制不会重复执行迁移或上线操作。

控制器在 stage 前与 rollout/publish 前重复授权，等待队列后也重新检查。GitHub concurrency 禁止取消迁移中的发布；主机 flock 进一步约束所有生产与预览操作。GitHub concurrency 队列只保留有限 pending 运行，因此此设计发布最新有效提交，不保证逐个发布所有中间提交。

运行器在配置校验、CI 复核、源码验证、归档打包、受信 Python 环境、独立测试库或主机锁握手阶段失败时，只记录预设的阶段名。独立测试库清理也失败时，清理错误标记为次要失败，保留原始阶段。子进程输出和异常正文可能包含凭据，不会写入这些诊断。

生产保留 [生产部署串行门禁](deployment.md)：不可变 archive、tracked path/hash/mode manifest、image revision/ID、目标运行时数据库身份、独立 GitHub runner 测试库、目标 SSH tunnel，以及 `make deploy-release` 的迁移→检查→preflight→rollout 顺序。测试库必须按照资源注册/标签协议创建，不能复用业务数据库。自动化 `CHECK_CMD` 是受信的实时 CI attestation：必须验证当前成功运行的三个 SDK matrix job，以及 api/browser/frontend 完整 receipts 与精确 SHA。候选分支的 pip/npm/hooks/Makefile/tests 不在持有 SSH 凭据的 runner 上执行；迁移、初始化、preflight 在受限目标应用容器内运行，仅拥有对应数据库凭据，不挂载部署密钥、Docker socket 或控制器源码。人工 `make deploy-release` 的默认 CHECK_CMD 仍是全量 make check。

## 主机与 DNS 前提

安装细节见 [生产受限入口](oracle-production-setup.md) 与 [预览隔离与路由](oracle-preview-setup.md)。生产域名按用户确认继续使用 `qms.smartindustry.world`，不得自动切换；预览域名单独配置。

安装与审查 trusted controller 及固定接收入口后才配置专用密钥。限制 SSH 的端口转发范围到目标数据库 loopback 端口；禁止 agent/X11 转发、PTY 与任意远程命令。安装步骤不得通过 PR 分支执行，首次安装使用已有运维通道人工核实。

为 `*.preview.openqms.smartindustry.world` 添加 A 记录到 Oracle 公网 IP；当前已核实地址为 `150.230.197.45`，安装前再次核实。80/443 入站需可达。每个 `pr-N.preview.openqms.smartindustry.world` 由 HTTP-01 获取单独证书，不使用 wildcard TLS 或 DNS API 凭据。用户已确认 DNS 配置；独立 dns.google 查询 `pr-123.preview.openqms.smartindustry.world` 返回该 IP。HTTP-01 与实际证书尚待运行时验证，不能报告证书已就绪。

预览最多两套：每套独立 PostgreSQL/Redis/Neo4j/worker 与 secrets、数据卷及内部网络，容器限制 CPU、内存、PIDs 和日志。external edge network 只连接 web，不能把预览接入生产内部网络。生产代理信任继续固定 `172.30.0.10`；生产 Caddy 使用本地 Unix admin socket 与只读 route directory mount，不监听公网 admin TCP。预览路由由受信 numeric-PR helper 生成，原子替换、validate 后 reload。关闭清理先移除路由，再仅删除身份标签完全匹配的资源。

## 启用验收

本地自动化测试仅证明 fail-closed 逻辑，不替代真实环境验收。首次启用前应完成：专用受限 SSH 凭据与 host pin；GitHub environments；DNS 与 HTTP-01；空白预览迁移/health；过期 PR 拒绝；关闭后路由与 owned 资源清理；生产备份、target/test/runtime identity，以及首次受控生产发布。完成后设置 enable 变量。不要为通过测试而跳过身份检查。

## 预览发布实现与验收

生产与预览共用 `deploy-oracle-release.sh` 的 registered-test-database + target tunnel/runtime identity + `make deploy-release` 串行门禁。预览初始化位于 checks 之后、preflight 之前：只对空用户库执行 seed，随后对所有非 viewer 用户轮换密码、禁用登录并清除 refresh 字段，撤销其全部 UserRefreshSession；包含 engineer、manager、admin、groupadmin 与 system。随机高权限凭据不打印也不保留；公开只读登录为 viewer / Viewer@2026。安装前完成隔离数据库初始化与实际 TLS 生命周期验收；保持 `ORACLE_PREVIEW_ENABLED` 关闭直至验收通过。

本地自动化测试通过，详见[历史进度](../PROGRESS-archive-2026-12-13.md)第 793–824 行。另在 1 CPU/1 GiB/PIDs 128、只读源码、移除 capabilities 的独立容器中对专用 qms_preview 完成全量迁移、首次初始化、所有非 viewer 默认密码失效及 refresh session 撤销、viewer 登录校验、重复初始化，CAPA doc-gate preflight CLEAN（0 breaks）。该本地测试不证明 Oracle SSH、实际 TLS 或生产 rollout 已完成。

API receipts 沿用标准后端检查的普通可选依赖 skip 语义。例如已成功 CI 的 selected=4977、passed=4973、skipped=4 保持原始计数，不能把 4 个 skip 当作通过。验证要求非负整数、passed>0、全部 outcome 计数之和等于 selected，且 failed/errors/xfailed/xpassed 为零；显式 browser gate 继续额外要求 skipped=0。
