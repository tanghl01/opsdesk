# OpsDesk 使用与部署指南

OpsDesk 把监控告警、调查证据、人工处置和恢复复测放在同一个事件中。Agent 从真实的数据源读取指标，提出可能原因，根据已有读数选择下一条查询，并给出处置建议与验收条件。生产处置由值班人员执行。

## 1. 选择使用方式

| 场景 | 入口 | 需要准备 |
| --- | --- | --- |
| Windows 本机使用 | 从 [Releases](https://github.com/tanghl01/opsdesk/releases) 下载 Windows x86-64 包，运行 `OpsDesk.cmd` | Python 3.12、浏览器和首次安装依赖的网络连接。源码构建另需 Node.js |
| Linux 本机使用或团队部署 | 从 [Releases](https://github.com/tanghl01/opsdesk/releases) 下载 Linux x86-64 包及校验文件 | Linux、Python 3.12 和 `venv`。多人部署另需 HTTPS 网关、身份服务和已有监控 |
| 在终端调查 | `start.cmd ask` 或 Linux 发布包的 `sh ./start.sh ask` | 本地监控地址，或团队工作台地址和已获授权的 API 访问令牌 |

首次进入时可以先查看页面和配置。开展实际调查时，请使用有数据的监控源、正确的服务标签，以及能覆盖当前与基线窗口的样本。

### Windows x86-64

1. 安装 Python 3.12，在 PowerShell 运行 `py -3.12 --version` 确认识别了该版本。
2. 下载 Windows ZIP 和同名 `.sha256`，在下载目录运行下方命令，将输出与校验文件第一列核对。
3. 解压 ZIP，进入解压目录运行 `.\OpsDesk.cmd`。首次启动联网安装已锁定的 Python 依赖。服务启动后，按终端提示打开 [本机工作台](http://127.0.0.1:9419/opsdesk/)。

```powershell
Get-FileHash -Algorithm SHA256 -LiteralPath '.\opsdesk-<版本>-windows-x86_64.zip'
```

如需指定 Python 解释器，可设置 `OPSDESK_PYTHON`。端口冲突时，运行 `.\OpsDesk.cmd serve --port 9429`，再访问 [9429 端口的工作台](http://127.0.0.1:9429/opsdesk/)。

#### Windows 从源码启动

准备 Python 3.12 和 Node.js。从 PowerShell 运行以下命令。首次启动会构建网页并安装 Python 依赖。

```powershell
git clone https://github.com/tanghl01/opsdesk.git
cd opsdesk
.\OpsDesk.cmd
```

打开终端提示的网页地址，并保留服务进程。

### Linux x86-64

将 ZIP 和同名 `.zip.sha256` 下载到同一个目录，在 Linux 上检查校验值，再解压到一个新目录。将下方的文件名替换成实际下载的名称。

```bash
sha256sum -c 'opsdesk-<版本>-linux-x86_64.zip.sha256'
```

进入解压目录后运行：

```bash
sh ./start.sh setup
sh ./start.sh serve --port 9417
```

用浏览器打开 [本机工作台](http://127.0.0.1:9417/opsdesk/)。发布包同时包含前端和 Linux 锁定依赖。长期团队部署见下面的步骤。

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

## 2. 管理员接入现有监控

先接通一个服务。确认告警规则本来就能触发，并在指标平台查得到这个服务的流量、延迟、错误率或实例可用性。

1. **登记服务与访问范围。** 从 [Grafana 与 Prometheus 示例](../examples/pilot-services.json) 或 [Zabbix 示例](../examples/zabbix-pilot-services.json) 复制目录。团队部署将目录放到 `/etc/opsdesk/catalog.json`。服务 ID 建议用 `服务/环境/集群/命名空间`。填写能唯一定位目标的指标标签、观察组、事件操作组和接收器审核组。常见组合的字段含义见 [团队部署与接入](../README.md#团队部署与接入)。
2. **配置只读取证。** 在服务环境文件或公司的密钥管理系统注入目录引用的地址、只读凭据和租户。例如，目录中的 `url_env` 填的是变量名，变量值才是查询地址。服务、网关或引擎在不同目标时，分别配置 `metric_targets`，将各指标和对应的样本量绑定到正确目标。可选接入 Loki 日志、Tempo 调用链和 Grafana 变更记录。
3. **设定复测门槛。** 在服务目录设置必验指标、可接受阈值和最低样本量。接口服务通常核对错误率、P95 延迟和请求量。模型服务可加首字延迟和引擎排队。实例掉线需要检查探测、抓取和样本量。标准使用团队本身的服务目标。
4. **配置告警路由。** 为接收器准备独立令牌。在「监控接入」选择服务及接收器，复制正式接收地址。将它配置到 Grafana Contact Point、Alertmanager Webhook 或相应平台的转发器，使用 `Authorization: Bearer <接收令牌>`。告警标签要与目录规则一致，环境和集群不能混用。
5. **配置团队登录与 HTTPS。** 使用现有公司网关，或参考 [Caddy](../examples/gateway/Caddyfile) 和 [OAuth2 Proxy](../examples/gateway/oauth2-proxy.cfg) 样例。配置好 OIDC 发行方、API 受众、回调及组声明。值班员通过公司账号登录后按服务取得操作范围。Web 登录、告警接收和监控读取各自使用独立的凭据。

### 长期运行、更新与备份

在 Linux 上准备专用 `opsdesk` 系统账号、受限的 `/etc/opsdesk/opsdesk.env` 和服务目录。用 [环境模板](../examples/systemd/opsdesk.env.example) 设置公开 HTTPS 入口和 OIDC，补齐目录引用的环境变量。将随包的 [systemd 服务单元](../examples/systemd/opsdesk.service) 安装到 `/etc/systemd/system/opsdesk.service`，执行 `sudo systemctl daemon-reload`。数据库由该单元保存在 `/var/lib/opsdesk`。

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
4. **按证据处置。** 在「证据与建议」核对优先动作、适用前提和验收指标。由值班员按团队流程执行变更。回到「处置及复测」，保存实际操作和带有明确时刻的处置完成时间。另一位同事接班时，可在「交接」发起交接并留下待办。
5. **复测恢复。** 等待处置后的完整窗口可读，点击「复测恢复」。对照基线、故障窗、复测窗和最低样本要求。超限或缺测项可以点开查证。可补采的项使用「补采此项」。有必验项仍超限就继续处理，样本不足则在下一完整窗口复测。
6. **关单或交班。** 全部必验项达标后，用「依据本轮复测关单」。还需接手时，在「交接」查看发起交接后发生的变化，进入同一个事件继续处理。可在「实时监控」按服务和时间下载值班记录。

## 4. 使用模型和终端

要让模型参与团队调查，由管理员选择支持结构化工具调用的 OpenAI 兼容模型。在工作台服务进程中设置 `TRIAGE_BASE_URL`、`TRIAGE_MODEL` 和 `TRIAGE_API_KEY`，并在目录的 `alert_investigation` 为该服务启用 `model: true`。模型接入后，值班员在原来的事件中使用同一套调查流程。

- 第一次提问给出服务、时间和症状，例如「过去 20 分钟请求 P95 升高，先区分入口量变大和后端变慢」。
- 证据不足时，用事件页的「沿用证据补查」输入具体问题，例如「对照发布前后，检查慢的是哪台实例，列出能排除入口排队的读数」。
- 查看调查进度中模型选择的查询和复核记录。模型缺少连接、限流或输出无效时，工作台会继续按规则取证并显示原因。

在团队终端中，由已获授权的用户在当前会话提供 `TRIAGE_ACCESS_TOKEN`。将命令里的工作台地址和服务 ID 替换成实际值。

**Windows PowerShell**
```powershell
.\start.cmd ask --server https://triage.example.com --service orders/prod/cluster-a/commerce
```

**Linux 发布包**
```bash
sh ./start.sh ask --server https://triage.example.com --service orders/prod/cluster-a/commerce
```

用 `/service <服务 ID 或别名>` 切换授权目标。处置完成后可以用 `/verify` 发起复测。单独看不到服务时，先请管理员核对令牌中的用户组及服务授权。更多终端命令见 [终端调查说明](../README.md#终端面板与-prometheus-实时调查)。

## 5. 发布物与自备配置

- 从仓库取得源代码、使用说明、样例目录、网关模板、systemd 配置和 Grafana 仪表板。
- 从 Releases 取得匹配平台的预构建 ZIP 和 SHA-256 文件。Windows 包内含前端和依赖清单，Linux 包还带离线 Python 依赖。
- 每个部署自行准备身份服务、监控地址、告警与数据源凭据、服务标签及阈值。模型连接可选。
- 现场数据库、运行日志、验收快照和真实接入凭据留在团队自己的受限存储。交接可用脱敏后的汇总或工单摘要。
