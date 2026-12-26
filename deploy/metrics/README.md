# OpenQMS 公开演示站的隔离统计

默认关闭。应用与统计页分别部署，使用独立来源、独立静态目录和独立开关。预览、私有部署、开发环境及嵌套的演示站均不启用。生产页面本身不执行 A7s 脚本。

## 数据边界

- 主站 `https://qms.smartindustry.world` 只嵌入 `https://metrics.smartindustry.world/`。iframe 允许脚本和使用自己的来源，禁止顶层导航、弹窗和表单。两个域名必须保持跨源，禁止把子站挂到主站路径。不要给 QMS 会话设置父域 Cookie，也不要把统计域加入业务 API 的 CORS 白名单。
- [主站](../../frontend/src/utils/a7s.ts)和[统计页](site/bridge.js)校验发送方的精确来源和窗口。主站只处理就绪信号，排队最多 32 条，等待 10 秒后放弃。统计页只接受固定事件、页面代号、[推广表](../../docs/deployment.md#推广归因与验收)中的 12 种组合、九个已知 HTTPS 引荐域名和首页汇总值。未知来源可能显示为 Direct。新增渠道须同步两端白名单和测试。
- 不转发完整 URL、引荐路径、页面标题、输入内容、身份、厂线、单据、Cookie 或令牌。A7s 从统计域接收请求，能看到网络地址、浏览器信息、窗口宽度和独立的随机访客标识。新旧来源的标识不关联，切换初期回访率会变化。
- 主站尊重 GPC、DNT 和主站本地存储 `a7s_ignore=true`。在启用前完成隐私告知与适用的同意流程。本方案不提供同意弹窗。私有站无需任何统计配置。

## 上线和关闭

1. 在独立静态主机为 `metrics.smartindustry.world` 配置 DNS 和 HTTPS。仅将本目录的 `site/` 只读挂载到 Caddy 的 `/srv`，使用本目录的 [Caddyfile](Caddyfile)。不挂载仓库根目录、报告工具、应用配置或业务网络，不代理任何 API。主站和子站分别使用各自的 Caddy 实例。
2. 在仓库根目录执行 `python3 deploy/metrics/verify.py` 检查已审核的 [MIT 脚本快照](site/a7s-privacy.LICENSE.txt) 及浏览器 SRI。升级时复核上报字段、过滤器和本地存储，更新快照、来源、校验值及测试。切勿动态下载最新版替换审核文件。
3. 统计主机设置 `OPENQMS_METRICS_ENABLED=true` 并重启 Caddy。以下请求应依次返回 200、404、404，第一项须带限定主站嵌入和 A7s 出口的 CSP。浏览器缺少 `Sec-Fetch-Dest: iframe` 时不采集。
   ```sh
   curl -I -H 'Sec-Fetch-Dest: iframe' https://metrics.smartindustry.world/
   curl -I https://metrics.smartindustry.world/
   curl -I https://metrics.smartindustry.world/api/health
   ```
4. 核对 A7s 现有站点 `smartindustry.world` 的公开站点标识与 [index.html](site/index.html) 相符。主站和统计站都不配置 A7s 私钥、代理令牌或共享授权。按[受信控制器流程](../../docs/oracle-production-setup.md)同步部署配置，尤其是主机的 `/etc/openqms/production-edge-Caddyfile` 须与[仓库文件](../production-edge-Caddyfile)一致。旧控制器可能拒绝新增环境键。
5. 主站正式环境文件设置 `VITE_A7S_ENABLED=true`，保留有效公开演示配置，按正式发布流程重建 web 并更新入口缓存。变量只在构建时生效。保留现有登录漏斗的路径匹配，核对报表不再局限于旧主机名。
6. 获准做公网验证后，用独立浏览器打开[内部验收链接](https://qms.smartindustry.world/?utm_source=internal_qa&utm_medium=internal&utm_campaign=openqms_demo_qa)。核对登录失败没有成功事件，重试成功后走到仪表盘、依次打开四个模块。观察开发者工具中来自统计子域的请求，确认无私有字段并用真人口径复核实际入库。预览站不得请求子域或 A7s。

**紧急关闭**　在统计主机取消 `OPENQMS_METRICS_ENABLED` 并重启 Caddy，新的 iframe 请求应返回 404。已加载的静态页面仍可直接上报，需关闭或刷新。长期关闭再将主站开关设为 `false` 并重建 web。

## 登录与四模块报告

保留 `/` → `/login` → `login_succeeded` → `/dashboard`。保留 `demo_clicked`、`system_entry_clicked`（仅 nav/hero 位置）、`fmea_created`、`capa_created`。有权限且页面挂载后才计入模块。同一模块内部切换页面不重复计入，不记录业务详情路径。

| 模块 | 汇总路径 | 全部进入事件 | 仪表盘后首次进入事件 |
|---|---|---|---|
| 前期质量策划 | /modules/planning | entered_planning | dashboard_to_planning |
| 现场质量管理 | /modules/shopfloor | entered_shopfloor | dashboard_to_shopfloor |
| 客户质量 | /modules/customer | entered_customer | dashboard_to_customer |
| 供应商质量 | /modules/supplier | entered_supplier | dashboard_to_supplier |

在同站 Reports 选择真人、相同日期和 `hostname = metrics.smartindustry.world`。按事件查看以上两组的去重访客。分母取 `/dashboard` 去重访客。每次进入仪表盘开始新的 30 分钟窗口，同一窗口每个模块最多一次。回首页、登录、刷新或另开标签页会中断窗口。直接进入模块只计入全部进入。四组访客可能重叠，不能相加。跨日窗口按各事件日期归属，分子和分母在区间边界可能错位。访客代表浏览器，无法等同于员工账号。

在可信本机用密钥管理器注入只读环境变量 `A7S_SHARE_TOKEN`，运行下列命令生成 Markdown 表格。示例日期应换为上线后有完整事件数据的区间，最多 31 天。不要把授权写入命令、仓库、网页或部署配置。

```sh
python3 deploy/metrics/report.py 2026-12-26 2026-12-31
```

**口径变化**　只汇报首页、登录页、仪表盘及四个模块的汇总浏览。首页首次可见到第一次隐藏或切换的时长按整秒向下取整，最多 1800 秒，最大可见深度取 25% 档位。关闭页面时末次消息可能丢失。其余页面不记录输入、滚动或停留明细。不要把 iframe 的交互质量、全站时长和跳出率直接与旧脚本比较。上线后用相同来源和设备的完整周期重新建立基线，核对首页到登录的流失、登录成功率及模块转化。不要模拟可信输入。

## 离线验收

从仓库根目录运行。使用临时构建和合成登录响应，Playwright 拦截所有页面请求，禁止真实上报。

```sh
python3 deploy/metrics/verify.py
out=$(mktemp -d)
cd frontend
VITE_A7S_ENABLED=true VITE_PUBLIC_DEMO_ENABLED=true VITE_PUBLIC_DEMO_USERNAME=viewer VITE_PUBLIC_DEMO_PASSWORD=fixture-only npx --no-install vite build --outDir "$out"
node e2e/isolated-analytics.mjs "$out"
```

[浏览器回归](../../frontend/e2e/isolated-analytics.mjs)同时在 Test OpenQMS 的第一个模块浏览器分片执行，覆盖启用、脚本被阻止和预览域名。站点设置及真人统计入库须另行验证。
