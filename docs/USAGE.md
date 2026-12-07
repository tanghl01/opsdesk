# OpsDesk

OpsDesk 把监控告警、调查证据、人工处置和恢复复测放在同一个事件中。Agent 从真实的数据源读取指标，提出可能原因，根据已有读数选择下一条查询，并给出处置建议与验收条件。生产处置由值班人员执行。

- [安装和打开工作台](#1-选择使用方式)
- [在本机添加第一个监控目标](#本机接入先查一个已有-prometheus-目标)
- [团队管理员配置监控、登录和服务权限](#2-管理员接入现有监控)
- [处理一条 HTTP 502 告警](#3-值班员从告警处理到关单)
- [接入模型和使用终端](#4-使用模型和终端)
- [导入排障手册和复用调查经验](#5-知识库和事件经验)
- [日常维护与常见问题](#6-日常维护与常见问题)

## 1. 选择使用方式

| 场景 | 入口 | 需要准备 |
| --- | --- | --- |
| Windows 本机使用 | 从 [Releases](https://github.com/tanghl01/opsdesk/releases) 下载 Windows x86-64 包，运行 `OpsDesk.cmd` | Python 3.12、浏览器和首次安装依赖的网络连接。源码构建另需 Node.js |
| Linux 本机使用或团队部署 | 从 [Releases](https://github.com/tanghl01/opsdesk/releases) 下载 Linux x86-64 包及校验文件 | Linux、Python 3.12 和 `venv`。多人部署另需 HTTPS 网关、身份服务和已有监控 |
| 在终端调查 | `start.cmd ask` 或 Linux 发布包的 `sh ./start.sh ask` | 本地监控地址，或团队工作台地址和已获授权的 API 访问令牌 |

本机使用时，浏览器、OpsDesk 和数据文件都在你自己的电脑上。团队使用时，由管理员部署一个共享工作台，值班员用浏览器登录团队 HTTPS 地址，各自按服务权限打开事件。Windows 和 Linux 都能作为团队客户端。

**第一次打开该做什么**

| 你现在的情况 | 接下来从哪里开始 | 怎么确认走通 |
| --- | --- | --- |
| 同事已经部署好 OpsDesk | 打开团队网址并登录。从「事件工作台」选事件，或从「智能体」手动发起调查 | 能看到授权服务，并在一个事件里打开查询过程与证据 |
| 自己安装，已经有 Prometheus | 启动工作台，依次完成「监控接入」的四步向导 | 「只读查询」有结果，「复测指标」显示可比项数 |
| 自己安装，还没有任何监控来源 | 先打开网页了解入口，再准备能查询到实际数据的监控服务 | 浏览器打开代表工作台已启动。新增事件和现场证据需要真实的告警或查询来源 |

### Windows x86-64

1. 安装 Python 3.12，在 PowerShell 运行 `py -3.12 --version` 确认识别了该版本。
2. 把 Windows ZIP 和同名 `.sha256` 放到同一目录，在该目录运行以下命令。把变量中的文件名换成你下载的实际文件名。
3. 首次启动会联网安装锁定的 Python 依赖。看到启动提示后，打开 [本机工作台](http://127.0.0.1:9419/opsdesk/)，保留运行服务的 PowerShell 窗口。

```powershell
$opsdeskZip = 'opsdesk-2026.12.07-rc22-windows-x86_64.zip'
$expected = ((Get-Content -LiteralPath "$opsdeskZip.sha256" -Raw).Trim() -split '\s+')[0]
if ((Get-FileHash -Algorithm SHA256 -LiteralPath $opsdeskZip).Hash -ine $expected) {
    throw '安装包校验值不符，请重新下载。'
}
Expand-Archive -LiteralPath $opsdeskZip -DestinationPath '.\opsdesk'
Set-Location '.\opsdesk'
.\OpsDesk.cmd
```

需要指定已安装的解释器时，在启动前设置 `$env:OPSDESK_PYTHON = 'C:\Path\To\Python312\python.exe'`。端口冲突时，运行 `.\OpsDesk.cmd serve --port 9429`，再访问 [9429 端口的工作台](http://127.0.0.1:9429/opsdesk/)。用 `Invoke-RestMethod http://127.0.0.1:9419/healthz` 可查看该端口运行的版本及基本状态。

#### Windows 从源码启动

准备 Python 3.12 和 Node.js。从 PowerShell 运行以下命令。首次启动会构建网页并安装 Python 依赖。

```powershell
git clone https://github.com/tanghl01/opsdesk.git
cd opsdesk
.\OpsDesk.cmd
```

打开终端提示的网页地址，并保留服务进程。

### Linux x86-64

1. 准备 Python 3.12、`venv` 和 `unzip`。在 Ubuntu 24.04 上，`venv` 由 `python3.12-venv` 软件包提供。
2. 把 Linux ZIP 和同名 `.sha256` 放到同一目录。把下方的文件名替换成实际下载的名称。
3. 校验成功后解压。安装好包内离线依赖，再启动服务。打开 [本机工作台](http://127.0.0.1:9417/opsdesk/)。

```bash
opsdesk_zip='opsdesk-2026.12.07-rc22-linux-x86_64.zip'
sha256sum -c "$opsdesk_zip.sha256" &&
  unzip "$opsdesk_zip" -d ./opsdesk &&
  cd ./opsdesk &&
  sh ./start.sh setup &&
  sh ./start.sh serve --port 9417
```

如果默认的 `python3` 指向其他版本，在执行 `setup` 前运行 `export OPSDESK_PYTHON=python3.12`。服务启动后，可在另一终端运行 `curl -fsS http://127.0.0.1:9417/healthz` 核对版本。若只在服务器上启动本机模式，可用 SSH 本地端口转发，再从自己电脑打开同一个本机地址。需要多人访问时，使用后文的团队 HTTPS 部署。

#### Linux 从源码启动

准备 Python 3.12、`venv` 和 Node.js。以下命令构建网页、安装运行依赖并启动服务。

```bash
git clone https://github.com/tanghl01/opsdesk.git
cd opsdesk
npm --prefix opsdesk-ui ci
npm --prefix opsdesk-ui run build
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m triage serve --port 9417
```

### 本机接入：先查一个已有 Prometheus 目标

以下操作在 Windows 和 Linux 上相同。先在现有 Prometheus 的 Targets 或 Grafana 的查询结果中找到服务的 `job`。假设你的订单接口使用 `job="orders-http"`，你可以先在原监控中检查 `up{job="orders-http"}` 是否返回目标，以及故障时段是否有该服务的业务指标。实际填写时使用原监控返回的标签。

| 向导步骤 | 在页面怎么填 | 下一步前核对什么 |
| --- | --- | --- |
| **1. 监控来源** | 左侧点 **监控接入**。「告警平台」选 **仅手动发起**，「指标来源」选 Prometheus。接入名称可填「订单接口」，点击 **下一步** | 手动调查只需要读监控。以后需要接收告警时，再为相应平台配置接收地址 |
| **2. 主机、账号与权限** | 默认 Prometheus 已指向你的监控时，保留 **使用服务器默认 Prometheus**。否则关闭该开关，填查询基址、只读凭据及按需填写的租户。输入实际的 **Prometheus job**。共用 job 时，在「附加指标范围」逐行填 `environment=prod` 等实际标签 | 地址填查询基址，例如 `https://prometheus.example.com`，路径由工作台追加。点击 **下一步** 保存这条接入 |
| **3. 绑定服务或主机** | 「服务归属」选已有服务，或选 **登记新的服务或主机**。新建时填写名称、环境和负责人，在 **恢复验收标准** 中选择必验指标、填写阈值和最低样本量 | 例如有 HTTP 502 数据时可加入「HTTP 502 比例」。最大值填 `1` 代表 1%。阈值和最低样本量以服务自身标准为准。点击 **下一步** 完成绑定 |
| **4. 核对与接通** | 在「数据源访问」点 **测试只读查询**。然后在「数据可读性」点 **检查数据**，查看各必验指标的故障窗、基线和样本量。两项通过后点 **完成接入** | 「只读查询」确认目标可读。「复测指标」须显示全部必验项可比；若只有部分可比，先查缺项、标签及样本量 |

如果已有 `up` 时序但缺少 HTTP 指标，可先用该目标调查实例可用性，并按已采集指标设置恢复标准。内置 HTTP 查询使用带 `status`、`code` 或 `status_code` 标签的 `http_requests_total` 计算 502 比例，用 `http_request_duration_seconds_bucket` 计算 P95。若现有监控的指标名不同，先核对采集或指标映射。样本不足时，再检查两个时间窗内是否有足够请求。

**开始第一条调查。** 打开 **智能体**，在「服务目录」选择刚绑定的服务。核对取数接入后，输入「订单接口的 502 从什么时候升高？与正常基线比较，列出异常实例和支持证据」，点击 **开始调查**。故障时间留空时查询当前窗口，回看历史时填写故障时间。打开生成的事件，确认「调查进度」已有查询记录，「证据与建议」里可以点开读数。后续人工处置和复测见 [第 3 节](#3-值班员从告警处理到关单)。

需要自动接收告警时，可在「监控接入」改用实际平台，按页面给出的接收地址和匹配标签配置转发。若发送端在另一台机器上，接收地址必须从发送端可达。工作台内的 `127.0.0.1` 只对应运行 OpsDesk 的机器。

## 2. 管理员接入现有监控

先接通一个服务。确认告警规则本来就能触发，并在指标平台查得到这个服务的流量、延迟、错误率或实例可用性。

1. **登记服务与访问范围。** 从 [Grafana 与 Prometheus 示例](../examples/pilot-services.json) 或 [Zabbix 示例](../examples/zabbix-pilot-services.json) 复制目录。团队部署将目录放到 `/etc/opsdesk/catalog.json`。服务 ID 建议用 `服务/环境/集群/命名空间`。填写能唯一定位目标的指标标签、观察组、事件操作组和接收器审核组。常见组合的字段含义见 [团队部署与接入](../README.md#团队部署与接入)。
2. **配置只读取证。** 在服务环境文件或公司的密钥管理系统注入目录引用的地址、只读凭据和租户。例如，目录中的 `url_env` 填的是变量名，变量值才是查询地址。服务、网关或引擎在不同目标时，分别配置 `metric_targets`，将各指标和对应的样本量绑定到正确目标。可选接入 Loki 日志、Tempo 调用链和 Grafana 变更记录。
3. **设定复测门槛。** 在服务目录设置必验指标、可接受阈值和最低样本量。接口服务通常核对错误率、P95 延迟和请求量。模型服务可加首字延迟和引擎排队。实例掉线需要检查探测、抓取和样本量。标准使用团队本身的服务目标。
4. **部署工作台并配置团队登录。** 按[长期运行、更新与备份](#长期运行更新与备份)启动服务。使用现有公司 HTTPS 网关，或按下面的示例使用 Caddy 和 OAuth2 Proxy。值班员登录后按服务取得操作范围。Web 登录、告警接收和监控读取各自使用独立的凭据。
5. **配置告警路由。** 为接收器准备独立令牌。登录后在「监控接入」选择服务及接收器，复制正式接收地址。将它配置到 Grafana Contact Point、Alertmanager Webhook 或相应平台的转发器，使用 `Authorization: Bearer <接收令牌>`。告警里的服务、环境和集群标签须匹配目录规则。

### 用 Grafana 和 Prometheus 接入订单接口

先从现有监控里找到以下值。表中的内容是填写示例，实际接入时用你自己的地址、标签和身份组。

| 要找的值 | 去哪里找 | 示例 |
| --- | --- | --- |
| Prometheus 查询基址 | Grafana 的 Prometheus 数据源设置，或监控管理员提供的查询地址 | `https://prometheus.example.com` |
| 指标范围 | Prometheus Targets 或 Grafana 查询返回的标签 | `job=orders-http`、`environment=prod`、`cluster=cluster-a`、`namespace=commerce` |
| 告警归属标签 | Grafana 规则的标签，或 Webhook 预览里的 `alerts[].labels` | `service=orders-api`、`environment=prod`、`cluster=cluster-a` |
| 公司账号的组 | 公司身份服务颁发的 API 访问令牌中的组声明 | 查看组 `commerce-observers`，操作组 `commerce-oncall`，接收器审核组 `sre-intake` |
| 复测指标及门槛 | 服务的运行标准、正常窗口和 Prometheus 指标 | HTTP 成功率、502 比例、P95 延迟、请求速率及对应样本数 |

**配置服务目录。** 下面是一个单服务目录。告警里的 `service=orders-api` 用于路由，指标里的 `job=orders-http` 用于取数，两者分别填写。新增其他服务时，为每个服务设置自己的路由、指标标签和权限。

```json
{
  "alert_receivers": [{
    "id": "grafana-orders",
    "provider": "grafana",
    "token_env": "ORDERS_WEBHOOK_TOKEN",
    "review_groups": ["sre-intake"],
    "scope_labels": {"environment": "environment", "cluster": "cluster"},
    "routes": [{
      "scope": "orders/prod/cluster-a/commerce",
      "labels": {"service": "orders-api", "environment": "prod", "cluster": "cluster-a"}
    }]
  }],
  "services": [{
    "id": "orders/prod/cluster-a/commerce",
    "name": "订单接口",
    "owner_team": "commerce",
    "groups": ["commerce-observers", "commerce-oncall"],
    "event_operators": ["commerce-oncall"],
    "knowledge_editors": ["commerce-kb-editors"],
    "alert_investigation": {"window": "5m", "baseline_offset": "15m", "model": false},
    "sources": {
      "prometheus": {
        "url_env": "ORDERS_PROM_URL",
        "token_env": "ORDERS_PROM_TOKEN",
        "labels": {"job": "orders-http", "environment": "prod", "cluster": "cluster-a", "namespace": "commerce"}
      }
    },
    "recovery_profile": "http",
    "recovery": [
      {"probe": "http_success", "sample_probe": "http_samples", "min_value": 99.5, "min_samples": 100},
      {"probe": "http_502", "sample_probe": "http_samples", "max_value": 1, "min_samples": 100, "per_instance": true},
      {"probe": "http_p95", "sample_probe": "http_latency_samples", "max_value": 500, "min_samples": 100},
      {"probe": "http_rps", "sample_probe": "http_samples", "min_traffic_ratio": 0.8, "min_samples": 100}
    ]
  }]
}
```

`http_502` 的示例阈值是 1%，`http_p95` 的示例阈值是 500 ms，`min_traffic_ratio: 0.8` 表示复测流量至少达到正常基线的 80%。这些是配置示例，请按实际服务调整。若网关和应用使用不同的 Prometheus 目标，可以参照[分层指标目录](../examples/pilot-services.json)把各探针及其样本量绑定到相应目标。

**配置服务进程环境。** 在 Linux 团队部署的 `/etc/opsdesk/opsdesk.env` 填写以下变量。身份服务的发行方和受众须与实际签发的 API 访问令牌一致。需要租户时，在数据源目录增加 `tenant_env`，同时在服务环境注入对应变量。

```dotenv
TRIAGE_PUBLIC_ORIGIN=https://opsdesk.example.com
TRIAGE_OIDC_ISSUER=https://identity.example.com
TRIAGE_OIDC_AUDIENCE=api://opsdesk
TRIAGE_GATEWAY_LOGIN_PATH=/oauth2/start?rd=%2Fopsdesk%2F
TRIAGE_GATEWAY_LOGOUT_PATH=/oauth2/sign_out?rd=%2Fopsdesk%2F
ORDERS_PROM_URL=https://prometheus.example.com
ORDERS_PROM_TOKEN=<Prometheus只读令牌>
ORDERS_WEBHOOK_TOKEN=<OpsDesk告警接收令牌>
```

**接通公司登录。** 在身份服务登记 `https://opsdesk.example.com/oauth2/callback`。将 OAuth2 Proxy 的 `OAUTH2_PROXY_REDIRECT_URL` 设为同一地址。再注入 `OAUTH2_PROXY_OIDC_ISSUER_URL`、`OAUTH2_PROXY_CLIENT_ID`、`OAUTH2_PROXY_CLIENT_SECRET`、`OAUTH2_PROXY_EMAIL_DOMAINS` 和 `OAUTH2_PROXY_COOKIE_SECRET`。为 Caddy 设置 `OPSDESK_PUBLIC_ORIGIN`，取值与 OpsDesk 的 `TRIAGE_PUBLIC_ORIGIN` 相同。

从带有模板的仓库根目录或解压目录启动两个网关进程，各自使用已注入配置的环境。

```bash
oauth2-proxy --config examples/gateway/oauth2-proxy.cfg
caddy run --config examples/gateway/Caddyfile --adapter caddyfile
```

先在服务器通过 `curl -fsS http://127.0.0.1:9417/readyz` 确认团队后端就绪，再用浏览器打开 `https://opsdesk.example.com/opsdesk/`，点 **公司单点登录**。能看见服务由 `groups` 决定，能操作事件由 `event_operators` 决定，能审核接收投递由接收器的 `review_groups` 决定。使用已有公司网关时，按相同的接口转发用户访问令牌，保留独立的告警 Webhook 路由。配置细节见 [团队部署与接入](../README.md#团队部署与接入)。

**配置 Grafana 投递。** 在 Grafana 的 Contact points 新建或编辑一个 Webhook。URL 从 OpsDesk「监控接入 → 从监控平台投递告警」复制，本例为 `https://opsdesk.example.com/api/team/receivers/grafana-orders/webhook`。将接收令牌填到相应的 Bearer 认证配置中，再通过通知策略将订单接口的告警送到该联系点。保持接收恢复通知的设置，恢复报文按原告警身份更新事件。

**从网页核对。** 登录 OpsDesk，打开「监控接入」，选择「订单接口」和 `grafana-orders`。已有告警报文可粘贴到 **预览告警归属**，确认匹配的完整服务 ID。再到 **检查数据与复测条件 → 检查数据**，依次核对只读访问、标签范围、基线和当前窗口的最低样本量。完成后，从 **打开最新待处理告警** 进入事件。接入人如果还要查看接收器详情，需要同时属于该接收器的审核组。

### 长期运行、更新与备份

在 Linux 上准备专用 `opsdesk` 系统账号、受限的 `/etc/opsdesk/opsdesk.env` 和服务目录。用 [环境模板](../examples/systemd/opsdesk.env.example) 设置公开 HTTPS 入口和 OIDC，补齐目录引用的环境变量。将随包的 [systemd 服务单元](../examples/systemd/opsdesk.service) 安装到 `/etc/systemd/system/opsdesk.service`，执行 `sudo systemctl daemon-reload`。数据库由该单元保存在 `/var/lib/opsdesk`。

首次配置可以从解压目录执行以下命令。先检查系统是否已有 `opsdesk` 用户，已有时沿用。目录文件对服务账号开放读取，环境文件由 systemd 注入。已有部署可用 `sudoedit` 修改原有目录和环境文件。

```bash
id -u opsdesk >/dev/null 2>&1 || sudo useradd --system --user-group --no-create-home opsdesk
sudo install -d -m 0750 -o root -g opsdesk /etc/opsdesk
sudo install -m 0640 -o root -g opsdesk examples/pilot-services.json /etc/opsdesk/catalog.json
sudo install -m 0600 examples/systemd/opsdesk.env.example /etc/opsdesk/opsdesk.env
sudoedit /etc/opsdesk/catalog.json /etc/opsdesk/opsdesk.env
sudo install -m 0644 examples/systemd/opsdesk.service /etc/systemd/system/opsdesk.service
sudo systemctl daemon-reload
```

在可信的新版解压目录执行以下命令，填入实际的 ZIP 路径、发布校验值和 `stage` 返回的槽位。

```bash
sudo python3 -m triage.deploy stage --package '/path/to/opsdesk-release.zip' --sha256 '<SHA-256>'
sudo python3 -m triage.deploy activate '<槽位>'
sudo python3 -m triage.deploy status --require-ready
sudo systemctl enable opsdesk.service
```

升级按同样的暂存、激活流程。维护窗口可运行 `sudo python3 -m triage.deploy backup`，用 `backups --limit 10` 找到备份清单，以 `verify-backup --receipt '<备份目录>/backup.json'` 校验完整性。回切和恢复步骤见 [备份、恢复与回滚](../README.md#备份恢复与回滚)。

## 3. 值班员从告警处理到关单

1. **接入服务。** 打开「监控接入」并选服务，核对接收器和告警归属。已有告警报文可在归属预览粘贴。有实际投递时在页面核对归属和匹配时间，在「检查数据与复测条件」点「检查数据」。读取失败时看对应目标的状态。修复权限后可补查单项，地址、租户、标签变更或样本不足时使用新窗口。
2. **打开事件。** 从「团队事件工作台」或「监控接入 → 打开最新待处理告警」打开对应事件。如需手动发起，在「智能体」选择服务并填写异常现象，知道开始时间时也一并填写。示例输入可以是「订单接口 502 什么时候开始升高？请按实例核对网关和上游，把支持和反证列出来。」
3. **看 Agent 取证。** 在「调查进度」核对正在查什么、为何选它、读到了哪些数和下一轮判断。遇到调查需要人工判断，可点击「暂停」或「人工接管」。在「证据与建议」点击引用的指标，直接查看基线、故障窗、查询、实例以及样本。
4. **按证据处置。** 在「证据与建议」核对优先动作、适用前提和验收指标。由值班员按团队流程执行变更。到「处置及复测」填「现场补充或处置动作」和「处置完成时间（用于复测）」，点 **保存记录**。时间控件置灰时，等当前取证结束，或点 **暂停** 并等它到达保存点。
5. **复测恢复。** 保留完整的调查结果，等处置后的完整窗口可读，点击 **复测恢复**。对照基线、故障窗、复测窗和最低样本要求。超限或缺测时按下方的状态表处理。
6. **关单或交班。** 全部必验项达标后，用「依据本轮复测关单」。还需接手时，在「交接」查看发起交接后发生的变化，进入同一个事件继续处理。可在「实时监控」按服务和时间下载值班记录。

### HTTP 502 现场示例

假设 Grafana 在 14:15 收到订单接口 502 比例升高的信号。以下时间用于说明窗口怎么读。实际操作时以事件记录和当前指标为准。

| 你看到什么 | 你点哪里或填什么 | OpsDesk 会做什么 |
| --- | --- | --- |
| 工作台出现「订单接口 502」，事件可能显示排队、调查中或待人工启动 | 打开事件，核对服务 ID、环境、告警开始时间和关联实例。若待人工启动，点击 **开始调查** | 按接收器规则绑定服务。已启用自动调查时，将事件排入后台队列 |
| 「调查进度」出现查询、读数和下一步理由 | 展开 **查看查询依据**。例如先核对 502 比例和请求量，再看延迟与实例分布 | 读取已配置目标的故障窗和正常基线。上游日志、链路或发布记录已接入时，可以作为补充线索 |
| 「证据与建议」给出优先核查方向 | 点开引用指标，核对查询标签、时间窗、基线读数、异常读数及受影响实例 | 将已核对的异常、反证和缺测分别记录。证据只够定位到网关或上游时，保留更深根因待核实 |
| 例如已有证据支持检查某个上游实例，但尚不能确认具体原因 | 点击 **沿用证据补查**，填写「先比较异常实例和同时段其他实例的失败率。核对是否与最近发布重合」；如需人工操作时接手，可先点 **暂停** | 补查沿用原事件和已保存证据。暂停后保留断点，继续时按当前权限恢复 |
| 团队在 14:24 完成人工处置 | 到 **处置及复测** 写下实际动作，例如「撤回 14:12 发布」，填写实际完成时间 14:24，点击 **保存记录** | 记录操作和完成时间，按当前服务配置计算处置后可用的完整复测窗 |
| 页面提示可复测 | 点击 **复测恢复**。查看 502、P95、流量和样本量，按实例核对仍异常的读数 | 使用原基线和故障窗做对照。若窗口长度为 5 分钟，14:24 后至少要等到 14:29，采集延迟或新告警可能继续推迟可用时间 |
| 显示复测达标、仍异常或待核实 | 达标时点击 **依据本轮复测关单**。有超限就打开对应项，决定下一步处理。部分读数缺失时用 **补采此项**；样本不足时等下一完整窗口 | 保存复测报告和关单依据。监控平台的恢复通知会更新告警状态，事件恢复结论取自实际复测 |

查看时间窗时，`window=5m` 表示每个采样区间长 5 分钟，`baseline_offset=15m` 表示基线的结束时间比故障窗结束早 15 分钟。例如故障窗为 14:15–14:20，基线就是 14:00–14:05。复测窗从处置完成后的可采样区间读取。

**复测没完成时从哪里继续**

| 现场状态 | 接下来怎么操作 |
| --- | --- |
| 首次复测按钮置灰 | 保存正在编辑的处置完成时间。确认调查已产出报告，等到页面给出的可复测时间，再点 **复测恢复** |
| 复测已暂停或中断，页面显示有保存点 | 点 **继续复测**，沿用已保存的复测读数 |
| 部分查询超时或临时无读数，页面允许补采 | 在复测报告打开对应指标，点 **补采此项**，或在「处置及复测」点 **补采本轮缺测指标**。读数仍归入本轮窗口 |
| 样本不足，或完成新一轮处置 | 等完整窗口可读。根据页面提示点 **用下一完整窗口复测** 或 **用新窗口复测**。仍超限的必验项需要继续处置 |
| 新告警改变了调查范围 | 从事件顶部点 **调查最新告警窗口**，查完再按页面时间发起复测。既有调查和复测记录可从「调查历史」打开 |

需要换班时，在「交接」填写还需查证的事项，接班人从待接班事件查看交接后的告警、处置和复测变化。

## 4. 使用模型和终端

**本机网页。** 打开「模型连接」，新增连接并填 **API 基址**、**模型标识** 和鉴权方式。API 基址可用供应方提供的 OpenAI 兼容入口，例如 `https://api.example.com/v1`。模型标识使用供应方接受的完整名称。保存后点 **测试连接**，再到「调查策略」选 **使用指定模型** 并选择刚保存的连接。发起调查时，在「智能体」选用这套策略。

**团队网页。** 由管理员选择支持结构化工具调用的 OpenAI 兼容模型。在工作台服务进程注入下面三个变量，在目录的 `alert_investigation` 将对应服务的 `model` 设为 `true`。更新服务配置后，值班员仍在原来的团队页面查看模型选择和取证进度。

```dotenv
TRIAGE_BASE_URL=https://api.example.com/v1
TRIAGE_MODEL=<兼容接口接受的模型名>
TRIAGE_API_KEY=<模型连接密钥>
```

- 第一次提问给出服务、时间和症状，例如「过去 20 分钟请求 P95 升高，先区分入口量变大和后端变慢」。
- 证据不足时，用事件页的「沿用证据补查」输入具体问题，例如「对照发布前后，检查慢的是哪台实例，列出能排除入口排队的读数」。
- 查看调查进度中模型选择的查询和复核记录。模型缺少连接、限流或输出无效时，工作台会继续按规则取证并显示原因。

### 终端直接调查

本机模式可以在已经配置的监控上发起即时调查。先将示例地址和 `job` 换成自己可访问的监控目标。Prometheus 需要 Bearer 鉴权时在当前环境注入 `TRIAGE_PROMETHEUS_TOKEN`。

**Windows PowerShell**

```powershell
.\start.cmd ask --prometheus https://prometheus.example.com --job orders-http --workflow ops --no-model "订单接口 502 增多，先核对入口流量和实例。"
```

**Linux 发布包**

```bash
sh ./start.sh ask --prometheus https://prometheus.example.com --job orders-http \
  --workflow ops --no-model '订单接口 502 增多，先核对入口流量和实例。'
```

上述命令使用规则取证。要在本机终端启用远程模型，先设置模型环境变量，再将 `--no-model` 改为 `--remote`。查看历史时可用 `--at` 指定带时区的结束时间，`--window` 和 `--baseline-offset` 分别控制窗口长度与基线偏移。

### 终端访问团队服务

在团队终端中，由已获授权的用户在当前会话提供 `TRIAGE_ACCESS_TOKEN`。将命令里的工作台地址和服务 ID 替换成实际值。

**Windows PowerShell**

```powershell
$token = Read-Host '输入团队 API 访问令牌' -AsSecureString
$env:TRIAGE_ACCESS_TOKEN = [System.Net.NetworkCredential]::new('', $token).Password
.\start.cmd ask --server https://triage.example.com --service orders/prod/cluster-a/commerce
```

**Linux 发布包**

```bash
read -r -s -p '输入团队 API 访问令牌: ' TRIAGE_ACCESS_TOKEN
printf '\n'
export TRIAGE_ACCESS_TOKEN
sh ./start.sh ask --server https://triage.example.com --service orders/prod/cluster-a/commerce
```

用 `/service <服务 ID 或别名>` 切换授权目标，新调查开始后留存终端显示的运行编号。中断后可在启动命令加 `--resume-run <运行编号>`，重新打开已保存的调查。处置完成后，在当前会话用 `/verify` 发起复测。跨会话可加 `--verify-run <原调查编号>` 和 `--changed-at '2026-12-07T14:24:00+08:00'`。将时间换成实际处置完成时间。由告警创建的网页事件，继续在事件工作台进行复测和关单。看不到服务时，先请管理员核对令牌中的用户组及服务授权。更多终端命令见 [终端调查说明](../README.md#终端面板与-prometheus-实时调查)。

## 5. 知识库和事件经验

**添加公司排障手册。** 在本机打开「知识库」，在团队工作台则打开「团队知识库」。

1. 点击 **批量导入**，多选 UTF-8 编码的 Markdown 文件，点 **解析预览**。每批最多 40 篇，每篇正文最多 8,000 字符。
2. 在 **批次默认范围** 选择「排障领域」和「限定服务」。团队模式的环境由所选服务确定，只列出当前账号能维护的服务。本机可以填写「限定环境」，留空表示所有环境。
3. 在「待导入手册」勾选要导入的文件。个别手册需要不同范围或关键词时，点 **查看并配置** 单独调整。勾选 **导入后参与调查检索** 后，Agent 才会检索该手册。
4. 点击 **导入所选手册**。回到知识库，按告警名或指标名检索，确认返回的是对应服务的手册。

建议每篇手册写清告警现象、适用服务和环境、要核对的读数、处理步骤和恢复条件。例如，为订单接口的 502 手册加入「上游连接错误」「HTTP 502」「网关队列」等业务内常用词。手册来自内部系统时，按团队权限配置服务范围。团队管理员可针对服务决定是否允许将脱敏后的摘要提供给已配置的模型。

**保存确认过的经验。** 事件完成复测和关单后，有知识库维护权限的人可在「处置及复测 → 事件经验」记录实际故障现象、适用前提、处置和复测依据，点击 **确认并启用**。相同服务后续出现相似现象时，可在「证据与建议」打开相关历史事件。新的恢复结论仍由本次实际取数和复测决定。

## 6. 日常维护与常见问题

在「实时监控」查看排队任务、近期数据源异常和模型状态。团队已有 Grafana 时，可以导入 [工作台运行仪表板](../observability/dashboards/opsdesk-operations.json)，并用实际 Prometheus 数据源采集部署的 `/metrics`。团队部署的抓取端使用专用的 `TRIAGE_METRICS_TOKEN` 访问指标端点。

| 现象 | 从哪里开始处理 |
| --- | --- |
| 浏览器打不开本机页面 | 保留启动终端，核对提示里的端口和 `/opsdesk/` 路径。调用对应的 `/healthz`，区分端口无服务、其他程序占用和 OpsDesk 配置未就绪 |
| 登录后没有可选服务 | 核对访问令牌的受众和组。查看、操作和告警接收器审核分别由 `groups`、`event_operators`、`review_groups` 控制 |
| 监控平台显示已发送，事件里查不到 | 在「监控接入」核对接收地址及最近投递。若告警在「待归属」，对照原报文里的服务、环境和集群标签后再确认归属 |
| 只读查询显示权限不足 | 核对后台运行账号、查询令牌和租户。修复后可在原窗口补查受影响的指标或目标 |
| 连通成功，但必验项没有数据 | 核对实际指标名、`job`、实例标签以及基线和故障窗是否有样本。数据源地址、租户或范围变化后，使用新窗口重新核对 |
| 复测按钮暂不可用 | 先保存处置完成时间。等处置后完整窗口及监控发布延迟结束，根据页面显示的时间再次操作 |
| 模型可连接，但调查按规则运行 | 核对本机调查策略是否绑定该模型，或团队服务是否启用 `alert_investigation.model`。从调查进度查看超时、限流或输出校验原因 |
| 换机器或升级后找不到原事件 | 核对 `TRIAGE_DB` 与团队登记数据库路径。本机默认事件库为项目目录下的 `.local/incidents.sqlite3`，团队模式用前文指定的持久化目录。迁移时一并核对原服务目录和数据 |

更新前保存备份，维护期间按「备份、恢复与回滚」的流程操作。原接入由本机工作台保管凭据时，迁移本机环境所需的受限文件还包括与数据库关联的密钥材料。值班人员可以继续从原事件复核已经保存的读数和处置记录。

## 7. 发布物与自备配置

- 从仓库取得源代码、使用说明、样例目录、网关模板、systemd 配置和 Grafana 仪表板。
- 从 Releases 取得匹配平台的预构建 ZIP 和 SHA-256 文件。Windows 包内含前端和依赖清单，Linux 包还带离线 Python 依赖。
- 每个部署自行准备身份服务、监控地址、告警与数据源凭据、服务标签及阈值。模型连接可选。
- 现场数据库、运行日志、验收快照和真实接入凭据留在团队自己的受限存储。交接可用脱敏后的汇总或工单摘要。
