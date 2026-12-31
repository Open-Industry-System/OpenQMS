# 外部连接器的凭据与出口边界

2026-12-28 安全修复适用于 MES REST、ERP REST 和管理端 AI 配置测试。

## PLM BOM 导入

前后端应同步升级。调用 `POST /api/plm/connections/{connection_id}/boms/{part_number}/import-to-fmea` 前，读取目标 FMEA 详情，向操作者展示文档、状态与版本。提交 `fmea_id`、确认时的非负整数 `lock_version` 和可选的 `overwrite`。缺少版本返回 422。覆盖已有图需要明确选择覆盖，成功后响应包含新版本。

连接和目标均需编辑权限，工厂及产品线须一致。仅草稿和退回修改状态可写。收到 409 时重新加载并由操作者确认，禁止自动用最新版本重试。即使图内容相同，重新导入也会重建自动关联并推进一次版本。

## ERP REST 出口配置

MES 与 ERP 分别使用 `MES_ALLOWED_ORIGINS` 和 `ERP_ALLOWED_ORIGINS`，两份策略独立生效。
同一主机用于两个系统时，须分别批准。两者均执行下述地址校验、DNS 解析及重试策略。

**升级前检查 ERP 和 MES。** REST 出口只接受 HTTPS，包括内网、匿名请求和自定义端口。保存配置时检查协议，每次连接测试、同步或回推在解析 DNS 和读取凭据前再次检查。白名单内的 HTTP 地址也会被拒绝。旧连接保留原配置，不会自动改写地址或降级重试。

1. 清点旧 HTTP 连接及对应的定时任务。先暂停相关任务，在目标系统启用 HTTPS 或接入受信 HTTPS 网关。确保证书链受后端信任且主机名匹配。网关到旧设备的链路也应使用受保护的专网隧道。
2. 将新的 HTTPS 地址、端口和网段写入对应的部署白名单，移除旧 HTTP 条目并重新加载后端配置。
3. 修改连接的 `base_url`。轮换曾经明文传输的凭据并重新录入，MES 切换目标时也要重新配置该连接所用的入站密钥。验证连接和小批量同步后，再恢复定时任务。

ERP APPROVE 权限只授权管理业务连接，不授权任意使用后端网络。后端执行
ERP 测试和定时同步前，使用部署配置 `ERP_ALLOWED_ORIGINS` 检查精确 HTTPS
origin 及其全部 DNS 解析地址。默认 `{}` 禁止所有 ERP REST 请求；mock 与入站
ERP 数据接口不受影响。后端可以正常启动，不会因未配置 REST 出口而中断其他模块。

生产部署在 `.env.production` 中添加一行**不加外层引号**的 JSON，例如：

```dotenv
MES_ALLOWED_ORIGINS={"https://mes.factory.example":["10.20.31.15/32"]}
ERP_ALLOWED_ORIGINS={"https://erp.factory.example:443":["10.20.30.15/32"],"https://erp-gateway.internal:8443":["192.168.40.0/24"]}
```

策略由运维维护，不能经连接器 API 修改。优先使用最小的 `/32`、`/128` 或专用
子网；同时允许公网、RFC1918 内网和 IPv6 ULA 的显式目标。origin 包含协议、
主机名和有效端口；省略默认端口等价，主机名不区分大小写。origin 条目不应包含
业务路径。CIDR 必须规范书写，不允许带主机位的网络地址。

`production-compose.sh` 只从固定 `.env.production` 接收这两项可选设置，忽略 shell
中的同名值；旧 env 文件缺少该项时注入 `{}`。新初始化文件和示例默认也是 `{}`。
`oracle-production-remote.py` 的受信 controller 同样接受该可选项，并从固定文件
导出实际策略；旧文件缺项或留空时导出 `{}`，不接收调用者的同名 ambient 环境值。
Preview 的 `preview.env` 继续只包含其原有五个独立值；受信 `compose.preview.yml`
为 backend/graph-worker 明确写死 `ERP_ALLOWED_ORIGINS: '{}'` 和 `MES_ALLOWED_ORIGINS: '{}'`，不继承生产目标。

Oracle 宿主[升级接收器](../oracle-production-setup.md#controller-updates)后，发布时自动同步主线受信清单内的 Python loader 和 Compose。运维仍须单独维护实际生效的 edge Caddy 配置及环境文件，并核对请求体限制。

后端负责 ERP 定时同步；graph-worker 不执行 ERP 出口请求。直接运行 Python 后端
时可在其受控环境或 `.env` 中设置；开发 Compose 将 `.env`/受控 shell 中的该 JSON
传给 backend，缺项或空值默认 `{}`，graph-worker 不接收该设置。

每次逻辑请求先解析 DNS：全部结果必须落入该 origin 的 CIDR，否则拒绝。即使
配置了宽泛 CIDR，也拒绝 loopback、link-local（包括云元数据地址）、unspecified、
multicast 及映射到这些 IPv4 地址的 IPv6。验证后 HTTPX 连接的是选定的数字 IP，
同一次请求的重试保持该 IP；Host 和 TLS SNI 保留批准的主机名，证书验证仍开启。
客户端禁用环境代理与重定向，因此重试、二次 DNS 解析、代理环境和 Location
不能把请求带到另一个目标。下一次逻辑请求重新检查 DNS。部署仍应限制服务账号
可访问的网络；allowlist 代表对目标及其 DNS/CIDR 管理权限的信任。

ERP base URL 不允许 userinfo、query、fragment 或混淆的 IP/authority。
静态 endpoint 只能是以 `/` 开头的相对路径，禁止 `//`、query、fragment、反斜杠、
百分号编码及 `.`/`..` 路径段；业务分页/游标由 connector 的 params 构造。方法只允许
GET 和 POST。账号、密码、token 等必须放入 `auth_config` 的专用字段。

历史配置中不安全的 URL/path 不会回显给 VIEW 用户，也不能执行。响应只序列化
经过类型验证的白名单字段，业务 field_mapping 仅保留实际 ERP 列名的映射；
未知扩展、auth_config、retention 等非白名单内容不回显。升级前应盘点遗留含
URL 凭据的连接，在批准 origin 下重新录入凭据并移除 URL 中的凭据；不要将旧
URL 复制到日志或工单中。修复不会自动解密或迁移真实外部凭据。

## MES 的目标绑定

升级前先配置实际使用的 MES REST 目标。未配置时，测试连接、拉取和回写都会在读取凭据及发起请求前被拒绝。Mock 和入站采集不受出站策略影响。只支持 GET、POST。正式发布后应使用已批准的测试目标验证连接。

MES 更新比较规范化 origin、connector 类型和 auth 类型。跨越这些边界时，
丢弃保留的 auth_config，只接受本次显式重输的明文凭据，不复用客户端提交的
`*_encrypted`、`*_hash` 或掩码值。相同 origin 的普通更新继续保留凭据。

新存储的 REST 出站凭据使用 Fernet 将 origin/auth 上下文与明文一起认证。
连接器在发送前校验绑定；将密文复制到另一目标或改变 auth 类型会被拒绝。
Bearer、API key、Basic 的用户名和密码均受此约束。重定向保持禁用。

升级前旧 MES REST 出站密文没有目标绑定，**升级后会拒绝使用**；由有权限的
操作者在确认原目标后重新录入凭据。系统不会自动为旧密文追认一个可能已被修改
的目标。入站 API key hash 不需要因升级而重新生成；目标边界变更会清除保留的
整个 auth_config，包含旧入站 hash。

## AI 凭据升级

生产和共享预览模板固定 `AI_RELAY_ONLY=true`。中继的服务商、地址和凭据只从后端部署环境读取。旧数据库值不能改变这些字段，管理页不可直连测试或另存上游 Key。部署前从受信渠道向中继供应新凭据，验证中继健康并停用旧凭据。需要清理原有两项数据库凭据时，在隔离的单租户维护环境核实目标，停止写入并使用新版后端运行 `python -m app.cli.migrate_ai_credentials clear`。该命令只允许在中继模式清除这两项，执行后不能从应用恢复旧值。

自行管理模型提供商的单租户实例可使用环境变量或加密存储。选择后者时：

1. 从密钥管理系统向后端及维护进程独立供应 `AI_CONFIG_ENCRYPTION_KEY`，格式为 Fernet 密钥（32 个随机字节经 URL 安全 Base64 编码）。与签名密钥分离，禁止写入数据库、镜像、源代码和备份目录。所有使用这些凭据的实例必须取得相同的密钥。
2. 在隔离环境验证备份恢复。停掉旧版本写入进程，使用新版后端连接正确的单租户数据库，运行 `python -m app.cli.migrate_ai_credentials encrypt`。命令在一个事务内转换旧值、核验已有密文并写脱敏审计，可重复运行。不会打印密钥。空值继续采用环境配置。
3. 启动服务并核验模型与向量功能。明文、错误密钥或字段错配会拒绝加载，须完成迁移或重新输入。更换加密密钥前先安排所有受影响的凭据重新录入。请勿直接回滚到读取明文的旧代码。
4. 轮换以前保存过的上游凭据。旧备份、日志归档和恢复副本可能仍含明文，按保留要求隔离、加密或到期销毁。恢复旧备份后必须重新执行上述检查，完成迁移后才恢复服务。

## AI 配置与测试

### 自管模型的出站地址

单租户直连默认仅允许 `https://api.openai.com` 和 `https://api.anthropic.com`。其他兼容网关须由部署人员在所有后端及相关工作进程上设置 `AI_ALLOWED_ORIGINS` 并重启。该 JSON 数组替换默认列表，空数组禁止直连。每项只含 HTTPS 协议、主机和可选端口，不支持通配符。示例配置如下。

```dotenv
AI_ALLOWED_ORIGINS='["https://api.openai.com","https://api.anthropic.com","https://models.example.com:8443"]'
```

管理页的 Base URL 可带固定路径，例如 `https://models.example.com:8443/v1`。保存前校验地址，实际测试和运行时每次连接都重新校验目标及所有 DNS 答案，拒绝非公网地址、混合解析和重定向。连接使用已核验的 IP，保留原主机名用于 Host 和 TLS 验证。管理页不返回底层连接异常。

升级前清点已保存的模型与向量地址，尤其是旧版 HTTP 和内网 Ollama。使用获准的公网 HTTPS 网关，或按部署约定配置 `AI_RELAY_ONLY=true` 和受信中继。中继模式只允许部署配置中的固定目标，不开放管理页直连测试。中继与自管模式均不允许回环、链路本地和多播地址。

### 凭据与测试

非持久化 AI 测试只使用本次显式输入的 API key；空值或 `********` 不会从数据库
或环境补出隐藏密钥。LLM 与 embedding 均适用，embedding 的 LLM key fallback
也只能来自本次显式输入。测试结果会提示重新输入，不会保存测试值。

保存 AI 配置时，同时校验有效 provider/origin 和密钥来源（主模型或向量字段、
数据库或环境）。变更有效 provider/origin 必须重输对应密钥；地址不变但改用另一个
隐藏凭据时，也只允许复用该凭据已经服务的同源目标。例如，清空向量独立 Key 后
启用跨源的主模型 Key，或启用此前未生效的环境 Key，都需要明确重输。

有效目标包含 SDK 的 `OPENAI_BASE_URL` / `ANTHROPIC_BASE_URL` 默认地址；实际使用的 SDK 空字符串
环境地址会被拒绝。E2E 隐式 Hash 不消费 Key，因此不会建立可供后续复用的旧绑定。

已生效的同源主模型 Key 可继续供向量服务复用，原目标的掩码保存继续保留独立
密钥；不使用 API key 的本地 provider 可正常配置。API 返回可理解的 400，验证在
任何配置写入、审计或 provider 重建前完成。

## 供应商风险 Webhook 升级

在受保护的服务端环境中配置独立的 `RISK_ENCRYPTION_KEY`（Fernet 密钥），所有发送实例使用同一值。
缺失或无效时无法保存配置，也不能发送已加密的通知。密钥单独备份，不入库、不进前端或日志。
生产控制器和生产 Compose 必须同步更新后才能识别新增可选变量。

升级前暂停旧渠道，按现有权限盘点各租户。对曾经出现在地址或备份中的认证信息逐一吊销并换新。
旧记录仅返回遮罩和 `requires_reconfiguration=true`，发送时拒绝读取旧地址。管理员通过渠道更新 API
完整重填配置，或在界面新建后删除旧渠道。仅切换启用状态不会升级明文行。完成后复核所有租户的旧行和备份，
并用合成通知验证送达。此次代码更新不会自动改写历史库或吊销外部凭据。

新渠道的 `config.url` 只接受 HTTPS，禁止 URL 用户名、密码和片段。可选 `secret` 用于签名。
需要 HTTP 认证时通过 API 另传 `bearer_token` 或 `basic_username` 与 `basic_password`，
不可同时配置两种认证。整份配置与渠道 ID 一同加密，替换地址时需重新提供凭据。API 不返回明文或密文。

## Webhook 和普通模型的响应限制

供应商风险 Webhook 与普通模型（含向量）在每个进程中各有 4 个并发请求名额，满额立即失败。
HTTP 客户端禁用环境代理和自动跳转，要求服务端返回未压缩内容。流式读取检查声明长度和实际字节数，
超限、压缩或长度不符时直接关闭连接。上线前需确认接收端支持 `Accept-Encoding: identity`。

| 用途 | 响应上限 | 时限 |
|---|---|---|
| Webhook | 64 KiB，正文不交给调用方 | 每次 5 秒，含解析与重试共 10 秒 |
| 普通模型和 Ollama 向量 | 512 KiB | 每次 30 秒 |
| OpenAI 兼容向量 | 每批 2 MiB，最多 32 条输入 | 每批 30 秒 |

普通模型客户端关闭 SDK 自动重试。向量数量、输入顺序、维度及有限数值不符合要求时整次调用失败。
受控部署的专用模型出口继续执行原有的审批与资源限制。

## 验证入口

`backend/tests/test_bounded_http.py` 使用合成响应流验证传输上限、超时、连接释放和向量形状。


纯隔离回归 `backend/tests/test_ai_credential_binding.py` 验证保存时的凭据来源与目标绑定；
`backend/tests/test_connector_security.py` 使用合成密钥、内存 Fernet、
替代 DNS 答案和 HTTPX MockTransport，验证原目标发送、目标重绑拒绝、legacy
响应脱敏、Host/TLS SNI、重试固定 IP 与重定向拒绝，不访问真实 provider。
生产 env 回归位于 `test_production_compose_wrapper.py` 和 `test_init_production_env.py`。
数据库回归还包括 `test_ai_config_service.py`、`test_erp.py`、`test_mes_concurrency.py`；
只在独立、登记的测试 PostgreSQL 上运行。
