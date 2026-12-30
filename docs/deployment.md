# 部署指南

本文档分为 Oracle ARM64 生产部署与本地开发。生产环境命令以仓库当前脚本为唯一准则；本地开发才可直接使用普通 Docker Compose。

升级前请检查[连接器配置](development/security-connectors.md)。MES REST 出口默认关闭，需在生产环境文件中单独配置 `MES_ALLOWED_ORIGINS`。同步两种部署方式对应的 Caddy 配置后，公网 HTTPS 响应将启用一年期 HSTS。请先确认域名证书可以持续续期，浏览器在有效期内会自动使用 HTTPS。策略仅覆盖当前主机。

---

## PostgreSQL 单存储模式

| `GRAPH_REPOSITORY` | 图读取 | 新增图同步事件 | Neo4j 与图同步进程 |
|---|---|---|---|
| `postgres` | PostgreSQL | 否 | 不启动 |
| `jsonb`（应用默认） | PostgreSQL | 是 | 保持投影，可用于恢复 |
| `neo4j`（生产样例） | Neo4j | 是 | 需要可用且已核对的投影 |

单存储只关闭图投影。生产环境仍需 Redis。所有模式保留权限、审计、版本、控制计划同步、嵌入事件和已有图同步队列。配置错误会阻止启动。普通预览沿用原拓扑。本文验证范围为单租户，不改变多租户离线维护检查。

### 启动与核验

开发环境将 `docker-compose.postgres.yml` 放在基础文件之后，使用支持 `!reset` 的 Compose。后续开发命令也要带上相同文件组合。

```bash
python3 scripts/init-dev-env.py  # fresh checkout only
docker compose -f docker-compose.yml -f docker-compose.postgres.yml up -d db
docker compose -f docker-compose.yml -f docker-compose.postgres.yml run --rm backend alembic upgrade head
docker compose -f docker-compose.yml -f docker-compose.postgres.yml up -d backend frontend
```

生产环境按下文完成版本、凭据、数据库身份、备份、迁移、预检和发布门禁。首次初始化或维护窗口内在权限为 0600 的 `.env.production` 中设置 `GRAPH_REPOSITORY=postgres`，可省略全部 `NEO4J_*` 变量。生产包装器会自动叠加单存储配置。使用受信发布控制器时，先按现有流程同步包含该配置的新控制器和校验清单。后文双存储示例的基础设施和应用服务列表分别替换为以下两组，两次启动之间仍须执行原有门禁。

```bash
./scripts/production-compose.sh config --quiet
./scripts/production-compose.sh config --services
./scripts/production-compose.sh up -d db redis
# 完成原有迁移和预检后再执行应用启动
./scripts/production-compose.sh up -d --wait backend web
./scripts/production-compose.sh ps
```

配置和实际运行服务应包含 db、redis、model-relay、clamav、backend、web，不启动 neo4j 和 graph-worker。验证健康检查、授权账号登录、FMEA 保存后立即检索和审批后推荐。核对审计、嵌入和控制计划事件，图同步队列应无新增。重建接口先检查租户和权限，符合条件的请求在单存储模式返回 409。重建、重试和同步进程的命令行入口也会拒绝执行。

### 已有环境切换与恢复

1. 双库转单库时先停写、备份，核对队列和旧投影。排空可处理的任务，记录未完成及失败任务。用原双库配置停止旧 backend、graph-worker 和 neo4j，再切换模式并重新创建 backend。叠加配置不会主动停止已有容器。保留原卷和密钥，不清空队列。
2. 恢复双库时先停写，恢复连接配置并切换到 `jsonb`，重新创建使用新配置的 backend，启动 Neo4j，保持图同步进程停止。核对连接目标属于本实例并已备份。**全量重建会清空目标图数据库**，仅在已确认的独占单租户图数据库上运行 `./scripts/production-compose.sh exec -T backend python -m app.cli.graph_rebuild`。
3. 核对重建结果 `failed=0` 且 `synced=total`，逐单比较标识、投影白名单内节点、边及顺序、风险和删除残留。单据总数相等仍可能读到旧数据。重建不清理旧任务。启动 graph-worker 后核对遗留任务、失败重试和一次新写入。核对完成前保持 PostgreSQL 读取。
4. 核对通过后才可选用 `neo4j` 并重新创建 backend。若重建或核对失败，保持 `jsonb` 读取并处理队列，或切回 `postgres` 停止投影。回滚到旧程序前先恢复其认识的配置和启动依赖。无需回写业务数据或回退数据库迁移。

## 1. Oracle ARM64 生产部署

### 1.1 固定目标与拓扑

| 项目 | 生产约束 |
|------|----------|
| 公网域名 | `qms.smartindustry.world` |
| 计算节点 | Oracle Cloud Ampere ARM64 单机 |
| 租户/测试模式 | `TENANT_MODE=single`、`E2E_MODE=false`，单租户且生产禁用 E2E 端点 |
| 管理面 | Tailscale SSH 与私网验收 |
| 公网入口 | Namecheap BasicDNS `qms` A → `150.230.197.45` → Caddy `80/443` |
| 数据服务 | PostgreSQL 15、Redis 7、Neo4j 5 |
| 应用服务 | backend、graph-worker、web/Caddy |
| AI | 生产栈不安装 Ollama，默认通过独立的 model-relay 调用聊天和向量模型，公开演示应用禁止录入上游密钥 |

生产入口将 GET 和 HEAD 单独转发。当后端在途请求达到 80 个时，Caddy 暂停向该后端转发其他方法的请求，为读取和健康检查保留余量。后端另设[请求体读取时限及并发上限](architecture.md#http-请求体与批量采集)。生产发布前，管理员须按[受信控制器安装流程](oracle-production-setup.md)同步 `/etc/openqms/production-edge-Caddyfile`，与仓库的[入口配置](../deploy/production-edge-Caddyfile)逐字节一致。校验失败时，发布流程会在构建前停止。

Caddy 在固定生产网段中使用 `172.30.0.10`，backend 的 `--forwarded-allow-ips` 只信任这个地址。这是登录限流与来源 IP 判断的 trusted-proxy 边界。不要随意改变 `172.30.0.0/24`、Caddy 地址或信任列表；若确需调整，必须重新运行代理探针。

`/` 是路由保护约定的唯一显式公开例外；`/login` 是认证入口。`/dashboard` 与所有质量业务路由继续由 `ProtectedRoute`、RBAC、工厂和产品线范围保护。公开首页不等于公开业务数据。业务用户的 access JWT 最长有效 120 分钟。每次请求核对当前浏览器的服务端会话。退出登录撤销本次会话，重置密码或停用账号撤销该用户的全部会话，提交后旧令牌不能再访问业务接口。升级须同步更新所有 API 实例。旧版缺少 `sid` 的访问令牌会收到 401，有效的刷新令牌可换取新版令牌，否则需重新登录。

#### 公开首页的搜索收录

`qms.smartindustry.world` 的 `/robots.txt` 和 `/sitemap.xml` 由 Caddy 在 SPA 回退前直接提供。站点地图只列出公网首页。首页通过 HTTP `Link` 响应头声明规范 URL `https://qms.smartindustry.world/`，带 UTM 的首页也使用相同规范 URL。首页标题、摘要和分享元数据在[网页入口](../frontend/index.html)中维护。

登录和业务页面的 HTML 返回 `X-Robots-Tag: noindex`。私网和普通 PR 预览返回禁止抓取的 `robots.txt`，`/sitemap.xml` 返回 404，HTML 返回 `noindex`。

合并后按[受信控制器安装流程](oracle-production-setup.md)同步生产入口配置，再按正常发布流程更新 Web 容器。[普通预览](oracle-preview-setup.md)直接挂载本轮受信控制器快照中的 Caddy 配置。发布后确认两个搜索文件分别返回纯文本和 XML，带 UTM 的首页仍声明同一规范 URL，登录页返回 `noindex`，再在 Search Console 提交站点地图。

#### 浏览器会话与第三方脚本

[SPA 入口](../frontend/index.html) 只执行同源脚本。A7s 默认关闭，仅正式公开演示站可显式启用[跨域隔离统计](../deploy/metrics/README.md)。独立子域使用单独的 Caddy 和匿名访客标识。预览和私有部署不采集。升级时同步前端和代理配置，清理旧入口缓存。

浏览器通过 HTTPS 同源登录，需保留原始 Host、Origin 和自定义请求头。登录请求使用 `X-OpenQMS-Browser: login`，刷新和退出请求携带当前访问 JWT 的公开 `sid` 作为该请求头。服务端核验来源和签名会话，刷新凭据只放在会话专属、无 Domain、路径为 `/api/auth` 的 HttpOnly、SameSite=Strict Cookie 中，生产与 HTTPS 强制 Secure。HTTP 测试入口不支持生产会话续期。跨标签页访问 JWT 继续使用 Bearer 鉴权以及本地代次检查，禁止将 API 响应、请求头和 Cookie 写入日志。

本次升级需同时更新后端、前端及代理。前端启动时清除旧版可读的刷新令牌，原会话最迟在访问令牌到期时需重新登录。非浏览器 SDK 继续使用原 JSON 刷新协议，不携带浏览器专用头或 Origin。

##### 推广归因与验收

按分发位置复制完整链接。用 `utm_source` 标记来源，用 `utm_medium` 区分同一来源的不同入口。对外推广统一使用 `utm_campaign=openqms_demo`，正式站内部验收单独使用 `openqms_demo_qa`。每个标签值限 1 到 64 个小写字母、数字或下划线，避免加入联系人、公司、单据或口令。

| 用途 | 可复制链接 |
|------|-----------|
| GitHub About | `https://qms.smartindustry.world/?utm_source=github&utm_medium=about&utm_campaign=openqms_demo` |
| GitHub 中文 README | `https://qms.smartindustry.world/?utm_source=github&utm_medium=readme_cn&utm_campaign=openqms_demo` |
| GitHub 英文 README | `https://qms.smartindustry.world/?utm_source=github&utm_medium=readme_en&utm_campaign=openqms_demo` |
| 微信好友 | `https://qms.smartindustry.world/?utm_source=wechat&utm_medium=friend&utm_campaign=openqms_demo` |
| 微信群 | `https://qms.smartindustry.world/?utm_source=wechat&utm_medium=group&utm_campaign=openqms_demo` |
| 朋友圈 | `https://qms.smartindustry.world/?utm_source=wechat&utm_medium=moments&utm_campaign=openqms_demo` |
| 飞书 | `https://qms.smartindustry.world/?utm_source=feishu&utm_medium=share&utm_campaign=openqms_demo` |
| 官网首页复制分享 | `https://qms.smartindustry.world/?utm_source=openqms&utm_medium=share&utm_campaign=openqms_demo` |
| 团队转发 | `https://qms.smartindustry.world/?utm_source=openqms_team&utm_medium=share&utm_campaign=openqms_demo` |
| 合作伙伴 | `https://qms.smartindustry.world/?utm_source=partner&utm_medium=referral&utm_campaign=openqms_demo` |
| 社群 | `https://qms.smartindustry.world/?utm_source=community&utm_medium=social&utm_campaign=openqms_demo` |
| 内部验收 | `https://qms.smartindustry.world/?utm_source=internal_qa&utm_medium=internal&utm_campaign=openqms_demo_qa` |

公开演示开启后，首页的「分享体验链接」会复制当前站点的首页地址，仅附加固定的 `openqms / share / openqms_demo` 标签。剪贴板不可用时可以手动复制。该标签标识分享按钮，无法推断转发平台。要区分微信好友、微信群和朋友圈，请直接分发上表中对应的链接。

点击首页 Logo、进入登录页、未登录打开业务链接或会话失效返回登录页时，只从当前地址传递合法的三项 UTM。登录成功后进入不带参数的 `/dashboard`。应用不跨访问保存推广参数。

在隔离浏览器会话中使用内部验收链接，核对首页到登录页只保留符合规则的三项 UTM，登录后的 `/dashboard` 使用干净地址。默认关闭时不得加载统计页或上报访客数据。仅在正式站和统计子站都启用后，按[隔离验证与四模块报告](../deploy/metrics/README.md)复核。只有上表列出的完整参数组合会发送给统计页。

### 1.2 环境文件与生产包装器

根目录 `.env` / `.env.production` 供 Compose 读取。服务器首次部署使用 `init-production-env.sh` 原子生成权限为 `0600` 的 `.env.production`，不要把真实生成值、DSN、私钥内容复制到文档、工单或聊天中。

生成后，**所有生产 Compose 命令**都必须使用：

```text
./scripts/production-compose.sh <subcommand> ...
```

包装器固定项目名 `openqms`、仓库项目目录、`.env.production` 和 `docker-compose.prod.yml`，并清除 ambient 环境覆盖，防止当前 shell 的同名变量替换已验证的生产值。不得绕过包装器手工拼接 Compose 参数。

Mac 运维仓库先 checkout 不可变 release，并要求 tracked 工作区与暂存区均匹配 HEAD；无关 untracked 计划/参考文件不参与部署身份。首次部署不使用远端删除同步。部署字节只从 `git archive "$RELEASE_SHA"` 提取到权限 `0700` 的私有 stage，不再从可变 working tree 读取；path stream 同样来自 `git ls-tree` commit object。manifest 为每个 tracked 路径记录 SHA-256 与 Git 相关模式 `100644`/`100755`，并拒绝 symlink/不安全路径。Oracle 验证 manifest 本身、verifier、所有 tracked 文件 hash/mode 与完整 deployable path set；唯一排除项是持久运行时状态 `.env.production`、`backups/`、`.release-sha` 和 `.release-manifest`。额外/遗留 source、config 或 script 会 fail closed。内容验证成功后才把非敏感 `RELEASE_SHA` 写入 marker 并读回；stage 在正常完成、EXIT 或信号时清理：

```bash
set +x
set -euo pipefail
cd '<local-openqms-checkout>'
export LOCAL_RELEASE_REPO=$(pwd -P)
git checkout --detach '<immutable-release-sha>'
git diff --quiet
git diff --cached --quiet
export RELEASE_SHA=$(git rev-parse HEAD)
export ORACLE_SSH_TARGET=ubuntu@100.84.141.70
export ORACLE_SSH_KEY="$HOME/.ssh/<private-key-file>"
RELEASE_STAGE=""
cleanup_release_stage() {
  if [[ -n "$RELEASE_STAGE" ]]; then
    rm -rf -- "$RELEASE_STAGE"
    RELEASE_STAGE=""
  fi
}
handle_release_signal() {
  trap - HUP INT TERM QUIT
  cleanup_release_stage
  exit 1
}
trap cleanup_release_stage EXIT
trap handle_release_signal HUP INT TERM QUIT
RELEASE_STAGE=$(mktemp -d)
chmod 700 "$RELEASE_STAGE"
RELEASE_MANIFEST="$RELEASE_STAGE/.release-manifest"
umask 022
git archive --format=tar "$RELEASE_SHA" | tar -xf - -C "$RELEASE_STAGE"
git ls-tree -r -z --name-only "$RELEASE_SHA" | \
  python3 "$RELEASE_STAGE/scripts/check-release-tree.py" create --root "$RELEASE_STAGE" \
  > "$RELEASE_MANIFEST"
git ls-tree -r -z --name-only "$RELEASE_SHA" | \
  rsync --from0 --files-from=- -a \
    -e "ssh -i $ORACLE_SSH_KEY" \
    "$RELEASE_STAGE/" "$ORACLE_SSH_TARGET:/opt/openqms/"
scp -i "$ORACLE_SSH_KEY" \
  "$RELEASE_MANIFEST" \
  "$ORACLE_SSH_TARGET:/opt/openqms/.release-manifest"
export RELEASE_MANIFEST_SHA=$(python3 -c 'import hashlib, pathlib, sys; print(hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest())' "$RELEASE_MANIFEST")
export RELEASE_GUARD_SHA=$(python3 -c 'import hashlib, pathlib, sys; print(hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest())' "$RELEASE_STAGE/scripts/check-release-tree.py")
export REMOTE_RELEASE_VERIFY='test "$(sha256sum .release-manifest | cut -d " " -f1)" = "'"$RELEASE_MANIFEST_SHA"'" && test "$(sha256sum scripts/check-release-tree.py | cut -d " " -f1)" = "'"$RELEASE_GUARD_SHA"'" && python3 scripts/check-release-tree.py verify --root . --manifest .release-manifest >/dev/null'
ssh -i "$ORACLE_SSH_KEY" "$ORACLE_SSH_TARGET" \
  "cd /opt/openqms && $REMOTE_RELEASE_VERIFY"
printf '%s\n' "$RELEASE_SHA" | \
  ssh -i "$ORACLE_SSH_KEY" "$ORACLE_SSH_TARGET" \
    'cat > /opt/openqms/.release-sha'
REMOTE_RELEASE_SHA=$(ssh -i "$ORACLE_SSH_KEY" "$ORACLE_SSH_TARGET" 'cat /opt/openqms/.release-sha')
test "$REMOTE_RELEASE_SHA" = "$RELEASE_SHA"
command -v python3.11 >/dev/null
command -v node >/dev/null
command -v npm >/dev/null
test "$(python3.11 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')" = "3.11"
test "$(node -p 'process.versions.node.split(".")[0]')" = "20"
python3.11 -m venv "$RELEASE_STAGE/backend/.venv"
"$RELEASE_STAGE/backend/.venv/bin/python" -m pip install \
  --disable-pip-version-check --no-input \
  -r "$RELEASE_STAGE/backend/requirements.txt" \
  --index-url https://pypi.org/simple
"$RELEASE_STAGE/backend/.venv/bin/python" -m pip install --index-url https://pypi.org/simple pytest setuptools==79.0.1
(cd "$RELEASE_STAGE/frontend" && npm ci)
```

本地迁移代码、测试/preflight 与远端容器必须来自这个同一不可变 release。以下命令在 **Oracle 主机 `/opt/openqms` shell** 执行：

```bash
cd /opt/openqms
SITE_ADDRESS=qms.smartindustry.world \
  TAILSCALE_IP='<tailscale-ip>' \
  OUTPUT_PATH=.env.production \
  ./scripts/init-production-env.sh
./scripts/production-compose.sh config --quiet
./scripts/production-compose.sh up -d db redis neo4j
./scripts/production-compose.sh ps
```

`.env.production` 内部服务 DSN 使用 Compose 主机名，例如 PostgreSQL 为 `db:5432`。主机上的迁移、identity 和 preflight 通过 SSH 隧道访问同一实例时，应使用 `127.0.0.1:<tunnel-port>`；两者文本不同，但运行时数据库身份必须一致。

### 1.3 公开演示账号与独立 Vite

正式环境保持 `DEMO_ACCOUNT_MODE=disabled`（旧配置省略时也关闭），设置 `VITE_PUBLIC_DEMO_ENABLED=false`，清空三项前端凭据。首次 seed 为工程师、经理和只读账号分别生成不输出的随机密码并停用。升级时单租户后端自动停用仍使用公开口令的业务种子账号、撤销刷新会话并写入审计。新登录、刷新和旧访问令牌也会检查公开口令。从旧版升级时，等原访问令牌最长有效期过去后再重新启用这些账号，避免重置后旧令牌在过期前恢复可用。首次上线前在私密终端初始化特权账号密码，升级时轮换曾公开的密码。管理员执行 `./scripts/production-compose.sh run --rm --no-deps backend python -m app.cli.bootstrap_admin --username admin --replace-existing`，再到「用户管理」为必要的业务账号单独重设密码、核对角色和厂线后启用。禁止用管理员初始化命令激活业务账号，该命令会赋予管理员权限。

共享预览由主线控制器部署。旧模板省略演示账号模式时，只有标准单租户、非 E2E、使用专用的 `db/qms_preview` 连接且 Linux 只读挂载 `/run/openqms-preview-initialize.py` 的后端才沿用 `preview`。显式禁用优先。聊天和向量地址同时指向预览内网中继时，旧模板省略的 `AI_RELAY_ONLY` 按开启处理。正式部署不挂载预览初始化器。

升级前同步受信部署脚本与 Compose 模板。隔离预览由受信的 `compose.preview.yml` 指定 `preview` 模式，保留共享站的独立身份。仅在使用合成数据的演示实例中，在首次 seed 前配置以下只读模式。需要额外两个可写账号时，将后端模式改为 `public` 并配置下文的 JSON。前端开关不会开启后端登录，重复 seed 不会重设已有账号。

```env
DEMO_ACCOUNT_MODE=viewer
VITE_PUBLIC_DEMO_ENABLED=true
VITE_PUBLIC_DEMO_USERNAME=viewer
VITE_PUBLIC_DEMO_PASSWORD=Viewer@2026
VITE_PUBLIC_DEMO_ADDITIONAL_ACCOUNTS=
```

浏览器可见的 Viewer 值是只读演示凭据，不是 secret。`VITE_PUBLIC_DEMO_ADDITIONAL_ACCOUNTS` 是**可选且默认留空**的公开构建输入；本实例只允许 `engineer` 与 `manager` 两个额外账号。编辑服务器现有 mode `0600` 的 `.env.production` 时，若已有该键则替换已有空值；仅当旧文件缺少该键才追加以下完整单行 JSON，绝不生成重复键。`admin` 与 `groupadmin` 保持私密，不得写入该变量。不要重写数据库、JWT 或其他生成密钥，也不要把文件内容打印到终端/工单：

```env
VITE_PUBLIC_DEMO_ADDITIONAL_ACCOUNTS=[{"username":"engineer","password":"Engineer@2026"},{"username":"manager","password":"Manager@2026"}]
```

新版本包装器允许该键缺失或为空，故可先从不可变归档同步新源码并核验清单，再编辑 `.env.production`，在构建 web 镜像前执行 `./scripts/production-compose.sh config --quiet` 校验。缺失 JSON 时沿用 Viewer-only；非空 JSON 必须恰好包含 Engineer 与 Manager，否则前端 fail closed，不显示任何演示凭据。配置完整时，正常 `/login` 与 `/login?demo=viewer` 都展示 Viewer、Engineer、Manager；点击只填入，不自动登录。Engineer 的 `user_mgmt` 为 0，Manager 仅为 VIEW=1，均不能修改其他账号密码；两者仍可修改共享质量数据。没有自动重置，**不得录入真实数据或真实 API 密钥**。其他正式生产环境仍须轮换演示密码并保持该可选值为空。

根目录 `.env` / `.env.production` 只由 Compose 使用；独立 Vite 读取 `frontend/.env*`。本地独立运行或构建公开首页时，可写入 `frontend/.env.local`：

```bash
cat > frontend/.env.local <<'EOF'
VITE_PUBLIC_DEMO_ENABLED=true
VITE_PUBLIC_DEMO_USERNAME=viewer
VITE_PUBLIC_DEMO_PASSWORD=Viewer@2026
VITE_PUBLIC_DEMO_ADDITIONAL_ACCOUNTS=
EOF
npm --prefix frontend run dev
```

也可在构建前导出。关闭演示登录时，必须同时提供 `false` 和全部空凭据值，避免旧 shell 值进入 bundle：

```bash
VITE_PUBLIC_DEMO_ENABLED=false \
VITE_PUBLIC_DEMO_USERNAME= \
VITE_PUBLIC_DEMO_PASSWORD= \
VITE_PUBLIC_DEMO_ADDITIONAL_ACCOUNTS= \
  npm --prefix frontend run build
```

### 1.4 首次发布顺序

#### A. 准备与基础设施

1. 在 Mac 运维仓库按 1.2 锁定并同步同一 `RELEASE_SHA`，再在 Oracle `/opt/openqms` 初始化该 release。
2. 生成 `.env.production`，检查 `./scripts/production-compose.sh config --quiet`。
3. 仅启动 `db redis neo4j`，等待 `healthy`；此时不要提前启动 backend/web。
4. 在 Mac 运维机的专用终端建立 Oracle 目标隧道；本地端口固定为 `15432`，避免覆盖本机 PostgreSQL `5432`。

```bash
ssh -N \
  -i "$HOME/.ssh/<private-key-file>" \
  -L 15432:127.0.0.1:5432 \
  -o ExitOnForwardFailure=yes \
  -o ServerAliveInterval=30 \
  ubuntu@100.84.141.70
```

#### B. 目标库、测试库与运行时身份门禁

以下命令在**执行 1.2 同步并保留 `RELEASE_SHA`/`RELEASE_STAGE` 的 Mac 运维终端**执行。先 `cd "$RELEASE_STAGE"`，因此 migrate、check、preflight 与 target identity 的本地代码均来自不可变 archive。stage 要求 Python 3.11、Node 20 与 npm，并从 archive 自己的 `backend/requirements.txt` 创建全新 venv、从 `frontend/package-lock.json` clean `npm ci`；不复用原 checkout 的 `.venv`、`node_modules`、未跟踪或随后变化的源码。

`DATABASE_URL` 经本地 `15432` 隧道指向 Oracle `qms`。先清除并拒绝 hostile ambient `TEST_DATABASE_URL`，再为 Mac 上本任务独占 PostgreSQL 容器内已登记的 `qms_test` 数据库构造、导出实际 URL；这个 URL 与 `TEST_DB`/`PG*` 参数必须在首次 silent `make check-test-db` 和 nested `make check` 中完全相同。两个数据库在 distinct guard 前都必须存在且可达，绝不回落创建或迁移默认 `qms_test`。本地用户名/密码为非生产占位符；关闭 xtrace 且使用 silent make，任何本地或生产密码都不得打印。

Oracle manifest 验证和 wrapper build 成功后，直接用 `docker image inspect` 读取新构建的 `openqms-backend:prod` / `openqms-web:prod` 非敏感 sha256 ID；不能使用只列出已创建容器所用镜像的 Compose `images -q`。graph-worker 共用 backend tag。将 ID 设为 readonly/exported 并与当前 `RELEASE_SHA` 关联；后续远端 image guard 比较当前 tag ID，任何重建/替换都会在迁移前 fail closed。

```bash
cd "$RELEASE_STAGE"
test "$(git -C "$LOCAL_RELEASE_REPO" rev-parse HEAD)" = "$RELEASE_SHA"
ssh -i "$ORACLE_SSH_KEY" "$ORACLE_SSH_TARGET" "cd /opt/openqms && $REMOTE_RELEASE_VERIFY"
REMOTE_RELEASE_SHA=$(ssh -i "$ORACLE_SSH_KEY" "$ORACLE_SSH_TARGET" 'cat /opt/openqms/.release-sha')
test "$REMOTE_RELEASE_SHA" = "$RELEASE_SHA"

read -r BACKEND_IMAGE_ID WEB_IMAGE_ID <<< "$(
  ssh -i "$ORACLE_SSH_KEY" "$ORACLE_SSH_TARGET" \
    bash -s -- "$RELEASE_SHA" "$RELEASE_MANIFEST_SHA" "$RELEASE_GUARD_SHA" <<'REMOTE_BUILD'
set -euo pipefail
release_sha=$1
manifest_sha=$2
guard_sha=$3
cd /opt/openqms
test "$(sha256sum .release-manifest | cut -d " " -f1)" = "$manifest_sha"
test "$(sha256sum scripts/check-release-tree.py | cut -d " " -f1)" = "$guard_sha"
python3 scripts/check-release-tree.py verify --root . --manifest .release-manifest >/dev/null
test "$(cat .release-sha)" = "$release_sha"
./scripts/production-compose.sh build >/dev/null
revision_label='{{ index .Config.Labels "org.opencontainers.image.revision" }}'
backend_id=$(docker image inspect openqms-backend:prod --format '{{.Id}}')
web_id=$(docker image inspect openqms-web:prod --format '{{.Id}}')
backend_revision=$(docker image inspect openqms-backend:prod --format "$revision_label")
web_revision=$(docker image inspect openqms-web:prod --format "$revision_label")
[[ "$backend_id" =~ ^sha256:[0-9a-f]{64}$ ]]
[[ "$web_id" =~ ^sha256:[0-9a-f]{64}$ ]]
test "$backend_revision" = "$release_sha"
test "$web_revision" = "$release_sha"
printf '%s %s\n' "$backend_id" "$web_id"
REMOTE_BUILD
)"
[[ "$BACKEND_IMAGE_ID" =~ ^sha256:[0-9a-f]{64}$ ]]
[[ "$WEB_IMAGE_ID" =~ ^sha256:[0-9a-f]{64}$ ]]
readonly BACKEND_IMAGE_ID WEB_IMAGE_ID
export BACKEND_IMAGE_ID WEB_IMAGE_ID
export REMOTE_IMAGE_VERIFY='revision_label='\''{{ index .Config.Labels "org.opencontainers.image.revision" }}'\'' && test "$(docker image inspect openqms-backend:prod --format "{{.Id}}")" = "'"$BACKEND_IMAGE_ID"'" && test "$(docker image inspect openqms-web:prod --format "{{.Id}}")" = "'"$WEB_IMAGE_ID"'" && test "$(docker image inspect openqms-backend:prod --format "$revision_label")" = "'"$RELEASE_SHA"'" && test "$(docker image inspect openqms-web:prod --format "$revision_label")" = "'"$RELEASE_SHA"'"'

unset TEST_DATABASE_URL
test -z "${TEST_DATABASE_URL+x}"
export OPENQMS_TEST_RESOURCE_FILE='<owner-only-registration-file>'
export PG15_CONTAINER="$("$RELEASE_STAGE/backend/.venv/bin/python" -c 'import json,os; print(json.load(open(os.environ["OPENQMS_TEST_RESOURCE_FILE"]))["container_id"])')"
export LOCAL_TEST_PGUSER='<local-test-user>'
export LOCAL_TEST_PGPASSWORD='<local-test-password>'
export LOCAL_TEST_PGHOST=127.0.0.1
export LOCAL_TEST_PGPORT='<registered-loopback-port>'
export LOCAL_TEST_PASSWORD_ENCODED=$(LOCAL_TEST_PGPASSWORD="$LOCAL_TEST_PGPASSWORD" python3 -c 'import os, urllib.parse; print(urllib.parse.quote(os.environ["LOCAL_TEST_PGPASSWORD"], safe=""))')
export RELEASE_GATE_DB="qms_test"
export TEST_DATABASE_URL="postgresql+asyncpg://${LOCAL_TEST_PGUSER}:${LOCAL_TEST_PASSWORD_ENCODED}@${LOCAL_TEST_PGHOST}:${LOCAL_TEST_PGPORT}/${RELEASE_GATE_DB}"
PGUSER="$LOCAL_TEST_PGUSER" \
PGPASSWORD="$LOCAL_TEST_PGPASSWORD" \
PGHOST="$LOCAL_TEST_PGHOST" \
PGPORT="$LOCAL_TEST_PGPORT" \
TEST_DB="$RELEASE_GATE_DB" \
TEST_DATABASE_URL="$TEST_DATABASE_URL" \
  make --silent check-test-db TEST_DB="$RELEASE_GATE_DB"
export DATABASE_URL='postgresql+asyncpg://qms:<url-encoded-production-password>@127.0.0.1:15432/qms'
export ORACLE_APP_DIR=/opt/openqms
```

远程身份脚本通过 SSH 在 Oracle 主机执行 `./scripts/production-compose.sh exec -T db ...`，比较 PostgreSQL system identifier、database name 和 OID。这个 `TARGET_IDENTITY_CMD` 在任何迁移之前运行且不可跳过。


Release test database ownership: provision a dedicated pgvector/pgvector:pg15 Docker container with a random `openqms.owner` label and a loopback-only published port. Before executing this block, prepare a mode 0600 JSON registration with `container`, full `container_id`, `owner_nonce` matching that label, `image`, `host`, `port`, `test_database` set to `qms_test` matching RELEASE_GATE_DB, and `application_database` set to `postgres`. Set OPENQMS_TEST_RESOURCE_FILE to that file and LOCAL_TEST_PG* to that exact container. Do not register a business database or another task's container. `make check-test-db` verifies the registration before creating/migrating the test database; it must succeed before `make deploy-release` touches the target. Current full acceptance fixtures require `qms_test`; use that name only inside the dedicated container. Never use a shared qms_test instance. SDK build tooling is pinned in the stage venv and CHECK_CMD explicitly selects that interpreter.

#### C. 串行 release 与初始化

`deploy-release.sh` 的固定顺序是：distinct DB guard → target identity → migrate → tenant migrate（若配置）→ check → initialize → preflight → rollout。任一步失败即停止。

首次部署通过 `INITIALIZE_CMD` seed；release 脚本保证 initializer 在 preflight 前执行。`--no-print-credentials` 仅控制输出，账号策略由后端模式决定。后续发布若数据已初始化，可省略 `INITIALIZE_CMD`。`deploy-release.sh` 在 Mac 运维机求值命令字符串，因此 initializer 与 rollout 必须显式 SSH 到 Oracle、切换到 `/opt/openqms` 并调用远端包装器，不能调用 Mac 本地 Compose。

继续在 `RELEASE_STAGE` 中执行。`TARGET_IDENTITY_CMD` 会先在 Oracle 复验 manifest/tree/mode、marker 与 backend/web image ID，再运行数据库 identity，因而镜像或源码漂移会在 migrate 前阻断。initializer 与 rollout 同样先重复全部远端门禁，最后才调用包装器：

```bash
export CHECK_CMD='PGUSER="$LOCAL_TEST_PGUSER" PGPASSWORD="$LOCAL_TEST_PGPASSWORD" PGHOST="$LOCAL_TEST_PGHOST" PGPORT="$LOCAL_TEST_PGPORT" TEST_DB="$RELEASE_GATE_DB" TEST_DATABASE_URL="$TEST_DATABASE_URL" make --silent -C "$REPO_ROOT" check SDK_PYTHON_BIN="$PYTHON_BIN"'
export TARGET_IDENTITY_CMD='ssh -i "$ORACLE_SSH_KEY" "$ORACLE_SSH_TARGET" "cd /opt/openqms && $REMOTE_RELEASE_VERIFY && test \"\$(cat .release-sha)\" = \"$RELEASE_SHA\" && $REMOTE_IMAGE_VERIFY" && "$PYTHON_BIN" "$REPO_ROOT/scripts/check-oracle-target-database.py"'
export INITIALIZE_CMD='ssh -i "$ORACLE_SSH_KEY" "$ORACLE_SSH_TARGET" "cd /opt/openqms && $REMOTE_RELEASE_VERIFY && test \"\$(cat .release-sha)\" = \"$RELEASE_SHA\" && $REMOTE_IMAGE_VERIFY && ./scripts/production-compose.sh run --rm --no-deps backend python -m app.seed --no-print-credentials"'
export ROLLOUT_CMD='ssh -i "$ORACLE_SSH_KEY" "$ORACLE_SSH_TARGET" "cd /opt/openqms && $REMOTE_RELEASE_VERIFY && test \"\$(cat .release-sha)\" = \"$RELEASE_SHA\" && $REMOTE_IMAGE_VERIFY && ./scripts/production-compose.sh up -d --wait backend graph-worker web"'
test "$(git -C "$LOCAL_RELEASE_REPO" rev-parse HEAD)" = "$RELEASE_SHA"
ssh -i "$ORACLE_SSH_KEY" "$ORACLE_SSH_TARGET" "cd /opt/openqms && $REMOTE_RELEASE_VERIFY && test \"\$(cat .release-sha)\" = \"$RELEASE_SHA\" && $REMOTE_IMAGE_VERIFY"
TENANT_MODE=single make deploy-release
cleanup_release_stage
trap - EXIT HUP INT TERM QUIT
```

不要把 migrate、check、preflight 和 rollout 拆成可并行命令。`deploy-release.sh` 从 stage 中推导 `REPO_ROOT`，默认 migrate/preflight 因此读取 archive 代码；显式 `CHECK_CMD` 将同一 `TEST_DATABASE_URL`、`TEST_DB` 与 `PG*` 传给 nested make。`DATABASE_URL` 只用于目标迁移/preflight，check 阶段把 `DATABASE_URL` 与 `TEST_DATABASE_URL` 都绑定到该唯一隔离测试库；rollout 不接收这两个主机 DSN。

#### D. 私网验收、共享演示账号、代理探针与公网

1. 先经 Tailscale 地址验收 `/`、`/login`、管理员登录、业务权限和 health。
2. 以下第 2、3 步仅用于隔离演示站。公开登录页只展示 `viewer`、`engineer`、`manager`。`admin` 与同为管理员角色的 `groupadmin` 保持私密，防止访客进入用户管理并修改其他账号密码；不得将其凭据写入 `VITE_PUBLIC_DEMO_ADDITIONAL_ACCOUNTS`。Engineer 没有用户管理权限，Manager 只有查看权限，但两者仍能修改共享质量业务数据；没有自动重置，不得输入真实数据或真实 API 密钥。
3. 在 **Oracle 主机**用当前公开 Viewer 密码运行代理/限流探针，明确命中 Tailnet `http://100.84.141.70` site。脚本内部使用固定生产包装器，并验证独立客户端配额与伪造 `X-Forwarded-For` 场景。不要在证书签发前用公网域名的默认 HTTP 探针，否则 Caddy 的 308 HTTPS 重定向会让 401 断言失败。
4. Namecheap BasicDNS 的 `qms` A 记录指向 `150.230.197.45`；由 Caddy 直接申请和终止 HTTPS，不使用 Cloudflare 代理。
5. 验收公网 `https://qms.smartindustry.world/`、`/login`、API health 与权限；若对公网域名重跑代理探针，必须设置 `SITE_SCHEME=https`。
6. 公网 SSH 22 当前按所有者选择保留；以后如需关闭，先验证 HTTPS 与 Tailscale 私网 SSH，再单独授权变更 OCI 入站规则，主机 sshd 不关闭。

以下命令在 Oracle 主机 `/opt/openqms` shell 执行：

```bash
COMPOSE_FILE=/opt/openqms/docker-compose.prod.yml \
SITE_HOST=100.84.141.70 \
SITE_SCHEME=http \
LOGIN_PASSWORD=Viewer@2026 \
  ./scripts/check-proxy-rate-limit.sh
./scripts/production-compose.sh ps
./scripts/production-compose.sh logs --tail=200 backend web
./scripts/production-compose.sh restart backend
```

### 1.5 日常运维

以下命令在 Oracle 主机 `/opt/openqms` shell 执行：

```bash
./scripts/production-compose.sh ps
./scripts/production-compose.sh logs --tail=200 backend graph-worker web
./scripts/production-compose.sh logs -f backend
./scripts/production-compose.sh restart backend
./scripts/production-compose.sh exec -T backend python -m app.seed --help
```

所有 `exec` 示例同样经过包装器。`.env.production` 不应 `source` 进交互 shell。

### 1.6 PostgreSQL 备份

`backup-postgres.sh` 默认使用：

- `OPENQMS_DIR=/opt/openqms`
- `BACKUP_DIR=/opt/openqms/backups/postgres`
- `RETENTION_DAYS=7`

脚本经 `$OPENQMS_DIR/scripts/production-compose.sh exec -T db` 执行 `pg_dump -Fc`，写入同目录私有 partial；拒绝空文件，在容器内运行 `pg_restore --list` 后才原子发布。只有发布成功后才清理超过保留期的常规 `*.dump`；symlink、partial 与无关文件不删除。

在 **Oracle 主机 `/opt/openqms` shell** 安装每日 `03:17`、可补跑、带随机延迟的 timer：

```bash
sudo install -m 0644 deploy/openqms-backup.service /etc/systemd/system/openqms-backup.service
sudo install -m 0644 deploy/openqms-backup.timer /etc/systemd/system/openqms-backup.timer
sudo systemctl daemon-reload
sudo systemctl enable --now openqms-backup.timer
sudo systemctl list-timers openqms-backup.timer
```

手动运行并验证最新文件：

```bash
sudo -u ubuntu OPENQMS_DIR=/opt/openqms \
  BACKUP_DIR=/opt/openqms/backups/postgres \
  RETENTION_DAYS=7 \
  /opt/openqms/scripts/backup-postgres.sh
sudo systemctl status openqms-backup.service
sudo -u ubuntu find /opt/openqms/backups/postgres -maxdepth 1 -type f -name '*.dump' -ls
latest=$(find /opt/openqms/backups/postgres -maxdepth 1 -type f -name '*.dump' | sort | tail -1)
test -n "$latest"
./scripts/production-compose.sh exec -T db pg_restore --list < "$latest" >/dev/null
```

备份只覆盖 PostgreSQL，不覆盖 Neo4j、Caddy 数据卷、`.env.production` 或外部 AI 配置。把 dump 复制到受控异机存储并验证保留策略；不要在日志中输出 DSN 或密码。

### 1.7 恢复演练与回滚

恢复前停止写入并保存当前状态。`pg_restore` 必须先恢复到**新的空数据库**，完成 schema/数据/应用验收后再制定切换；不要直接覆盖正在运行的生产库。custom-format dump 不等同于全机快照，Neo4j 可从 PostgreSQL 真源重建，但应单独规划时间。

代码回滚先在 **Mac 仓库**切换到已验证 release，并按 Task 14 使用的同一受控 rsync 流程把源码同步到 `/opt/openqms`；随后在 **Oracle 主机**重建应用服务：

```bash
# Mac 仓库：切换版本并完成受控源码同步
git checkout '<previous-release-tag>'

# Oracle 主机 /opt/openqms：同步完成后重建并保持运行
./scripts/production-compose.sh config --quiet
./scripts/production-compose.sh up -d --build backend graph-worker web
./scripts/production-compose.sh ps
```

命名卷必须保留。数据库迁移未必可逆；若旧代码不兼容新 schema，应前滚修复或依据已验证备份与迁移 runbook 恢复，不能用删除卷代替恢复策略。

---

### 1.5 PR 预览与生产自动部署

配置见[自动部署指南](oracle-automation.md)、[受限控制器安装](oracle-production-setup.md)及[预览隔离](oracle-preview-setup.md)。交互式发布仍使用生产包装器；自动化由 root 安装的受限控制器执行同等环境、源码、镜像及数据库校验，并调用串行 `make deploy-release`。完整检查在没有部署凭据的 CI 中运行，发布阶段重新核对准确提交的成功收据。后端普通跳过仍如实记录为 skipped，浏览器门禁要求零跳过。

生产与预览开关初始关闭。启用前必须完成服务器控制器安装、两套角色受限 SSH 密钥、GitHub Environment 及实际生命周期验收。生产域名保持 `qms.smartindustry.world`，预览使用 `pr-<编号>.preview.openqms.smartindustry.world`。

## 2. 本地开发环境

以下命令仅用于开发，不适用于生产。

### 2.1 前提条件

| 依赖 | 版本 |
|------|------|
| Python | 3.11+ |
| Node.js | 18+ |
| PostgreSQL | 15+ |
| Redis（仅短期记忆专项需要） | 7+ |

### 2.2 Docker 开发栈

```bash
export DEMO_ACCOUNT_MODE=public  # isolated demo only
python3 scripts/init-dev-env.py  # fresh checkout only
docker compose up -d db neo4j
docker compose run --rm backend alembic upgrade head
docker compose up -d
docker compose exec backend python -m app.seed
docker compose ps
```

首次从仓库根目录运行初始化脚本，生成仅供本机 Compose 使用的四项随机凭据。脚本拒绝覆盖已有的 `.env`。请保管好该文件，勿提交或共享。所有发布端口绑定到 `127.0.0.1`。

已有环境先备份数据库和配置。请在空目录运行同一脚本，将生成的四个 `OPENQMS_DEV_*` 键安全合并到仓库根目录的 `.env`。已有 PostgreSQL 和 Neo4j 卷不会随环境变量更新密码，须先在数据库中轮换为对应新密码，或暂时填入现有密码后再轮换。使用十六进制随机值以便直接放入连接地址。若已有加密数据，先保留原签名密钥并按应用密钥轮换流程处理。宿主直接运行后端时同步更新连接地址、Redis 密码和应用密钥。

开发和 E2E 默认不启动 Redis。需要时运行 `docker compose up -d --wait redis`。停止开发栈可运行 `docker compose down`。若曾启用 Redis 或从旧版升级，用 `docker compose --profile redis down` 一并清理容器并保留命名卷。需要重置开发数据时，应先确认命名卷并采取显式、可审计的删除操作；不要把生产回滚方法用于开发重置，反之亦然。

### 2.3 本地后端

```bash
cd backend
pip install -r requirements.txt
export DEMO_ACCOUNT_MODE=public  # isolated demo only
alembic upgrade head
python -m app.seed
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

本地 DSN 使用 `localhost`，容器 DSN 使用服务名 `db`。测试必须设置独立 `TEST_DATABASE_URL`，推荐通过 `make check` 运行完整检查。

### 2.4 本地前端

```bash
cd frontend
npm install
npm run dev
npm run build
```

Vite 默认在 `http://localhost:5173`，将 `/api` 代理到 `localhost:8000`。公开演示构建值的文件边界见 1.3。

---

## 3. 数据库迁移约定

Alembic 迁移文件为手写。开发环境可运行：

```bash
cd backend
alembic current
alembic history
alembic upgrade head
```

生产环境不得绕过 1.4 的 identity 与 `make deploy-release` 串行门禁单独执行迁移。

---

## 4. 常见问题

### 4.1 数据库连接失败

- 容器内确认主机名为 `db`，主机隧道确认是 `127.0.0.1` 和正确端口。
- 生产状态使用 `./scripts/production-compose.sh ps db`，日志使用 `./scripts/production-compose.sh logs db`。
- 不要在错误报告中粘贴完整 DSN。

### 4.2 HTTPS 或代理来源异常

- 确认 Namecheap BasicDNS 的 `qms` A 记录解析到 Oracle 公网 IP，Caddy 证书有效。
- 确认 Caddy 仍为 `172.30.0.10`，backend 只信任该地址。
- 修改网络后重跑 `check-proxy-rate-limit.sh`。

### 4.3 AI 推荐不可用

生产和共享预览的 backend 默认经内部网络调用[受信中继](../deploy/model-relay.py)。部署时先同步包含中继的受信控制器。生产用 `/etc/openqms/model-relay/production/openai.key`，测试用 `/etc/openqms/model-relay/preview/openai.key`。从各环境密钥库分别供应，专用目录由 root 持有，权限 0700。文件须为 root 所有的独立普通文件，权限 0400 或 0600。只读目录仅挂到对应中继，可原子替换文件轮换密钥。

生产 `.env.production` 的八项 `LLM_*` 和 `EMBEDDING_*` 保留空值。两个部署入口拒绝非空直连设置。模板强制中继模式，旧数据库中的服务商、地址和密钥不再生效。升级前完成[旧凭据迁移与轮换](development/security-connectors.md#ai-凭据升级)，勿把上游密钥填入管理页面。应用只接收内网令牌。不要输出完整 Compose 配置、容器环境或请求头。

中继不发布宿主端口，只向固定的 OpenAI HTTPS 地址提交 `gpt-6.1-terra` 聊天和 `text-embedding-3-small` 向量请求。每个实例在滚动的一分钟内最多尝试 20 次上游调用，其中向量调用最多 14 次，后台索引调用最多 8 次。各级额度包含在上一级内，重启后重新计数。共享账号可在业务权限内消耗额度，应在供应商侧设置环境预算。R6 的版本审核、浏览器授权和额度独立生效。

FMEA 保存没有实际变更时跳过向量入队。后台合并同一文档的待处理事件，复用同一模型、范围和内容下的已有向量。每批最多提交 32 个文本片段，剩余片段延后 8 秒继续。完整版本发布前，未完成的新索引不会进入检索结果。大型文档的搜索结果可能延后出现。

排查时在中继容器内检查回环地址 `http://127.0.0.1:18564/healthz` 和 `/readyz`。前者检查进程，后者校验凭据文件。缺少文件或权限不符时模型请求返回 503，其他服务仍能启动。就绪后用合成输入核对结果，见[共享预览模型验收](shared-test-queue.md#pr-换版与模型验收)。

### 4.4 Timer 未执行

检查 `systemctl list-timers openqms-backup.timer` 和 `systemctl status openqms-backup.service`。手动脚本也失败时，先确认 `/opt/openqms/.env.production` 可读且生产包装器验证通过；不要改成直接 Compose 以绕过验证。
