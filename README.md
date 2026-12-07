# OpsDesk · 运维故障调查工作台

OpsDesk 从团队已有监控接收告警，在同一事件中完成只读调查、人工处置记录和恢复复测。可用网页跟进告警，也可在终端发起调查。

[使用与部署指南](docs/USAGE.md) · [下载试用包](https://github.com/tanghl01/opsdesk/releases)

## 首次团队试用

用一套团队已有的监控组合接入 2–3 个真实服务。先接通第一个服务，再沿用同样的流程登记其余服务。

1. **管理员准备服务。** 部署版本并通过团队 HTTPS 网关开放网页，准备值班账号、服务范围、只读取证凭据和告警接收令牌。用 Grafana 或 Alertmanager 与 Prometheus，或用 Zabbix。准备完毕后，把工作台入口交给值班员。 [Linux 团队部署与回切](#linux-团队部署与回切) · [团队试点配置](#团队试点)
2. **值班员独立接入。** 在「监控接入 → 独立接入记录」点「开始接入计时」，登记或选择服务，再选择告警接收器。检查路由、指标和最低样本量，修改配置后可单独补查失败项。收到新到达的正式告警后，点「打开本轮正式告警」。系统记录本轮耗时，目标是 15 分钟内完成。 [接入预检](#试点服务接入预检)
3. **在同一个事件里处理。** 看 Agent 取证和判断，需要时暂停或接管。在「处置及复测」记录人工处置及完成时间，待窗口完整后点击「复测恢复」。核对基线、故障窗、处置后读数和样本量，全部必验项达标后点击「依据本轮复测关单」。 [团队事件工作台](#团队试点)
4. **保留验收材料。** 记录一次独立接入、三类实际事件的调查和复测，以及一到两周的值班反馈。报告分别核对工作流验收和团队是否接受报价或实际付费。 [首个真实团队的验收](#首个真实团队的验收) · [两周试用记录](#两周外部试用记录)

## OpsDesk 网页

运行 `OpsDesk.cmd`，打开 [OpsDesk](http://127.0.0.1:9419/opsdesk/)。Windows 发布包自带前端，首次启动按锁定清单安装 Python 依赖。源码首次构建网页时需要 Node.js。前端基于 Cloudscape，Noto Sans SC 随页面本地加载。向导的上游许可证见 `opsdesk-ui/CLOUDSCAPE-DEMO-LICENSE`。

在「监控接入」选择告警平台和查询来源，将告警标签绑定到指标里的 `job`。Prometheus、VictoriaMetrics、Mimir / Cortex、Thanos 和兼容网关均使用 Prometheus 查询接口。可填查询主机、只读账号或令牌，以及多租户网关的租户 ID。选用服务器默认配置时沿用 `TRIAGE_PROMETHEUS_URL` 与 `TRIAGE_PROMETHEUS_TOKEN`。Loki、Tempo 和 Grafana 发布标记可按服务追加。

Grafana、Alertmanager / vmalert、CloudWatch、Azure Monitor 和 Google Cloud Monitoring 可接收原始事件。Zabbix、夜莺、Datadog、Elastic 等在模板或转发器中发送统一 JSON。配置页提供接收地址和 Bearer 凭据；告警发送方需能访问该地址。测试消息附上绑定标签和 `opsdesk_test=true`，只检查投递和服务匹配。数据源测试独立报告访问状态。凭据加密保存在本机，密钥存放在数据库同目录的 `opsdesk-vault.key`。

接收认证也可使用 X-OpsDesk-Token 或 Basic（账号 opsdesk）。自定义字段映射使用 JSON Pointer，例如 /event/status。可以先用「预览解析」校验实际样本，再让平台真实投递；预览不会生成事件。远程接入可填写发送端能访问的网关或转发器基址。编辑接入会保留接收地址，修改范围后需要重新验证。

在「智能体」选择接入和窗口、输入问题后开始调查；接入也可启用正式告警自动调查。本机工作台支持暂停、接管和续跑，并在记录人工处置后复测。团队模式使用现有服务目录和访问令牌，支持调查、复测和实时监控。创建告警绑定与主机凭据配置目前仅在本机模式开放。

在终端调查大模型推理故障。智能体对齐推理指标、变更记录和排障手册，输出带引用的诊断结论。Grafana OSS 展示 Prometheus 采集的实时指标。终端也提供合成事件回放，可用于离线回归。

## 终端面板与 Prometheus 实时调查

```powershell
.\start.cmd ask
```

输入「为什么首字变慢？」。终端工作台左侧显示当前值与基线、调查对话和证据复核，右侧显示模型选的函数、参数和返回记录。选中一行指标再按 Enter，可切到「证据 / PromQL」查看两条实际查询；按 Ctrl+L 回到提问框，Ctrl+Q 退出。

默认读取本机 Prometheus 的实时查询接口。模型可以选择查询首字延迟、样本数、排队、Prefill 耗时和输入长度。第一轮工具调用后，它可以继续查缺少的指标。默认比较最近 5 分钟和前一个 5 分钟，基线与当前需要同一目标和相同长度；缺少采样时会提示。 [Prometheus HTTP API](https://prometheus.io/docs/prometheus/latest/querying/api/) · [vLLM 推理指标](https://docs.vllm.ai/en/latest/usage/metrics/)

继续问「哪个实例拖慢了？列出异常时间段和证据」。智能体会调用 `read_instance_ttft`，按 Prometheus 的 `instance` 标签比较各副本的 TTFT P95、估计样本数和请求占比。选出优先排查的实例后，`read_instance_window` 用 `query_range` 分段核对首字延迟、网关等待、引擎队列和 Prefill。终端的 **实例 / 时间** 页会列出当前和基线窗口、升高的时间段与同期指标，**证据 / PromQL** 页可以查看查询和步长。 [Prometheus 范围查询](https://prometheus.io/docs/prometheus/latest/querying/api/#range-queries)

问「哪个副本离线？采集和失败率怎么样？」时，`read_instance_health` 分别列出后端探测、Prometheus 抓取状态、TTFT 采样点和窗口失败率。后端掉线与指标缺失分别提示。服务端失败率统计后端连接失败、超时、上游服务错误和残缺的流式响应，以成功和这些失败之和为分母。实时调查会返回运行编号，可用 `start.cmd show <运行编号> --json` 查看当时的 PromQL 和采样结果。

问「哪些副本同期变慢，应该怎么处理？」可以查每台异常副本的时段与等待阶段。终端会核对模型报告的实例、起止时间和数值，发布通过校验的定位，并列出与证据匹配的处置建议。报告校验失败时用已采到的指标生成结论。模型接口不可用时继续执行只读的诊断工具，并标记降级。处置建议由值班人员复核后执行。

### 后端调查循环

首字延迟和实例异常调查先获取同窗基线与受影响范围，随后在 LangGraph 中反复提交「候选原因 → 下一项查证 → 更新判断」。可选查询来自已有的只读工具和当前范围。校验器核对引用的归属、支持与反证方向，并排除已经执行的查询。处置计划会参考更新后的假设，给出首个动作、继续查什么、停止或回退条件以及复测指标。终端的步骤记录会展示选查理由和证据变化。[LangGraph 工作流与智能体](https://docs.langchain.com/oss/python/langgraph/workflows-agents) · [SRE 排障方法](https://sre.google/sre-book/effective-troubleshooting/)

每轮查询完成后，将固定的服务、窗口、已执行查询和假设状态保存至本地 SQLite。意外退出时，从终端当时显示的调查编号继续。

```powershell
.\start.cmd ask --resume-run <调查编号>
```

### 用户发起处置分析与恢复复测

```powershell
.\start.cmd ask --window 5m
```

先输入「两台副本都变慢了，具体卡在哪，先处理什么，处理完怎么验证恢复？」模型在定位每台异常时间后，可继续查询请求到达量、网关等待、在途槽位、引擎积压和 Prefill，并为当前证据生成优先事项、后续动作和验收指标。已有实例只要能提供网关排队或引擎指标就可以继续分析，新增网关深度、在途数量和并发上限随网关新版本启动采集。

值班人员确认处置完成后，在同一终端输入 `/verify` 或「已处理，按刚才的方案验证恢复」。模型触发只读复测，按保存的计划对照基线、故障窗和新窗口，并保存独立复测编号。跨会话复测可运行 `start.cmd ask --verify-run <原调查编号>`。加 `--changed-at` 和带时区的处置完成时间，可保证整个验收窗口位于处理完成之后。

## 通用运维调查

`ask` 会按问题和已发现的监控来源分流。可显式选择 `--workflow ops` 或 `--workflow inference`。通用入口覆盖 HTTP 错误、超时和限流，站点可用性，DNS、TLS、网络丢包，CPU、内存、磁盘和 inode，Kubernetes 调度和容器，systemd，发布，PostgreSQL、MySQL、Redis、消息积压，以及 Prometheus 抓取异常。

```powershell
.\start.cmd ask --workflow ops --no-model --job nginx "接口 502 增多，检查是网关、应用还是依赖出问题"
.\start.cmd ask --workflow ops --remote "发布后订单接口延迟升高，查下游依赖和灰度变化"
.\start.cmd ask --resume-run <中断的调查编号>
.\start.cmd ask --verify-run <原调查编号> --changed-at 2026-12-05T14:51:55+08:00
```

通用调查先用本地 BM25 检索带来源的手册，发现可查的 job，再比较故障窗口和正常基线。默认最多四轮，每轮最多三个只读探针。接入模型后，用结构化工具调用从当前可选范围中决定下一步，处置优先级需要引用实际异常证据。模型不可用或输出不合规时，由工作流继续取证。工具失败和缺失指标会保留在调查记录里。终端显示查询理由和每轮证据，Grafana 通过现有采集端点读取流程阶段和复测结果。

每步将查询范围、已获证据和下一节点保存到原 SQLite 库，进程中断后可续跑。可用 `show <运行编号> --json` 查看手册引用、查询、两个窗口和待核实项。通用复测检查原调查中可量化的异常，复用原窗口长度和保存的基线。存在超限项时显示「仍异常」，缺可比数据时显示「证据不足」。已经达标的结果说明已观测异常的恢复情况。

| 数据源 | 接入与范围 |
|---|---|
| Prometheus | 使用 `--prometheus` 或 `TRIAGE_PROMETHEUS_URL`，可配 `TRIAGE_PROMETHEUS_TOKEN`。探针目录见 [ops_catalog.py](triage/ops_catalog.py)。不同 exporter 的指标名需映射到目录中的口径。 |
| Loki | 配置 `TRIAGE_LOKI_URL`，可配 `TRIAGE_LOKI_TOKEN` 和 `TRIAGE_LOKI_ORG_ID`。按同名 `job` 搜索错误日志样本。 |
| Tempo | 配置 `TRIAGE_TEMPO_URL`，可配 `TRIAGE_TEMPO_TOKEN` 和 `TRIAGE_TEMPO_ORG_ID`。按与 job 同名的 `service.name` 查错误追踪样本。 |
| Grafana 变更标记 | 配置 `TRIAGE_GRAFANA_URL`，可配 `TRIAGE_GRAFANA_TOKEN`。发布标记使用 `deploy` 和 `job:<名称>` 标签。 |

本地 [手册索引](triage/ops_runbooks.json) 汇总了 Google SRE、Prometheus Operator、Kubernetes、PostgreSQL、Redis 和 Kafka 等资料，供检索和提出核查方向。知识手册和历史人工确认记录提供背景，实际结论以当前工具证据为准。

## 终端工作台与同步监控

Windows 双击 `OpsDesk.cmd` 会打开 OpsDesk，`start.cmd` 无参数时也是同一个入口。在终端运行 `start.cmd ask` 可直接输入故障现象，或输入「怎么用」查看操作。可用 `--no-model` 按规则只读取证。

输入「查看来源」获取可用目标，再用「选服务 <名称>」锁定当前会话目标；`/use auto` 恢复自动发现。输入「查看证据」展开最近一次调查的查询，人工处理后输入「复测」。这些操作也可通过原生命令菜单使用。输入「查看监控」获取 Grafana 链接。

```powershell
.\OpsDesk.cmd
```

```powershell
# 启动本机 Prometheus 和 Grafana
.\observability\start.ps1
# 在另一个终端使用实时调查
.\start.cmd ask --workflow ops --no-model
```

`start.cmd ask` 也提供原来的 Textual 终端，适用于团队模式和需要切换模型的会话。

网页直接使用 [Grafana 原生仪表板](http://127.0.0.1:3300/d/triage-live)，旧的 `/monitor` 地址会跳转到 Grafana。仪表板只读取实时调查、恢复复测和在线指标。历史回看、演练及基准回放继续保存在原有记录中，日常面板不展示。终端和指标服务须使用同一个 `TRIAGE_DB`，默认是项目的 `.local/incidents.sqlite3`。团队部署可通过 `TRIAGE_DASHBOARD_URL` 指向已有权限管理的 Grafana。

团队服务的 Grafana 复测状态以事件当前记录为准。更正处置时间、重新发起复测或新增实例让旧窗口失效时，下次采集会显示「待核实」，旧读数仍可在事件历史里查看。同一服务有多个开放事件时，面板优先显示仍异常的事件，其次是待核实的事件；结论和读数来自同一个事件。

## 团队试点

服务端将 `TRIAGE_CATALOG` 指向根据 [试点目录样例](examples/pilot-services.json) 填写的 JSON。每个范围定义团队权限组、四类数据源的独立标签和版本化复测规则。数据源地址及凭据由环境变量注入。配置 `TRIAGE_OIDC_ISSUER`、`TRIAGE_OIDC_AUDIENCE`，必要时指定 `TRIAGE_OIDC_GROUPS_CLAIM`。当前接收 RS256 签名的公司 API 访问令牌，通过发行方发现配置取验签公钥。公司前置网关负责用户登录、签发令牌和 HTTPS 接入，服务本体仍监听本机。团队模式中的 Grafana 采集另用 `TRIAGE_METRICS_TOKEN`，以 Bearer 方式访问 `/metrics`。

在每个服务的 `groups` 中填写允许查看的身份组，用 `event_operators` 指定可发起调查、检查数据源、暂停、接管、续跑、记录处置、复测和关闭的身份组。操作人员须同时拥有该服务的查看权限。比如订单接口允许 `commerce-observers` 和 `commerce-oncall` 查看，只让 `commerce-oncall` 执行操作。人工确认告警归属还需接收器的 `review_groups` 授权。自动匹配的告警按接收器策略继续只读取证。旧目录省略 `event_operators` 时沿用原来的权限行为，部署试点时按服务显式设置该字段。路由配置从操作角色撤权后，任务会在后续取证授权检查时停止，已保存的调查证据保留。

发现文档的发行方须与配置一致，公钥只通过 HTTPS 获取。身份服务使用企业私有 CA 时，可将 `TRIAGE_OIDC_CA_FILE` 指向可信 CA 的 PEM 文件。发行方能区分访问令牌类型时，可配置 `TRIAGE_OIDC_TOKEN_TYPE`，例如 `at+jwt`。签名公钥缓存 5 分钟。身份服务暂不可用时，缓存内仍有效的公钥可继续验签；需要的新公钥暂时取不到时，接口返回 503，网页保留已读进度并重试。无效或过期的令牌仍返回 401。员工组变更以新签发令牌为准；服务目录调整对后续取证即时生效。 [OpenID Connect Discovery](https://openid.net/specs/openid-connect-discovery-1_0-errata2.html) · [JWT 访问令牌规范](https://www.rfc-editor.org/rfc/rfc9068.html)

团队工作台在 `/opsdesk/#events` 显示当前身份可访问的事件。在目录的 `alert_receivers` 中为每个平台配置独立接收器和令牌变量。投递路径为 `/api/team/receivers/<id>/webhook`，通过 `Authorization: Bearer <receiver-token>` 鉴权。Grafana、Alertmanager、vmalert 和云平台原始通知按各自格式解析。Zabbix、夜莺等可用统一 JSON 发送，已有载荷也可以通过接收器的 `mapping` 配置 JSON Pointer 字段映射。匹配使用每条告警的标签。仅唯一归属的告警会自动调查，其他告警由相应接收器的 `review_groups` 查看。收到恢复通知后仍保留现场状态，关闭依据是必验项的复测结果。

触发通知重发时，原事件的触发通知次数会增加。对 Grafana、Alertmanager 和 vmalert 的原生通知，如果接收器、服务归属与除 `instance` 外的标签均相同，且触发时间处于同一调查窗口内，符合条件的实例告警会归到一个开放事件。实例的恢复通知单独记录。复测窗未覆盖新并入的告警时，旧读数仍可查看，关单前需等待新的完整窗口并复测。

打开事件的「告警记录」可逐实例查看触发时间、最近收到通知的时间、最近恢复时间和触发通知次数。实例恢复后又触发时，页面同时显示它当前仍在触发和前次恢复时间。「操作记录」可核对哪台实例并入或收到恢复通知，交接摘要会列出仍在触发的实例。事件恢复仍以复测结果为准。

调查尚未开始时，工作台会按已并入的实例选择首轮故障窗，并沿用原窗口长度和基线偏移。新实例并入或已恢复的实例再次触发时，如果原调查或复测已经开始，工作台会保存已发起查询的读数，在保存点暂停并提示「调查最新告警窗口」。页面区分复发和新增实例，显示平台触发时间及工作台接收时间。选择新窗口时会把对应告警记入「操作记录」。旧读数可在「调查历史」查看，重新调查后再复测或关单。同一轮触发的重复投递沿用当前调查。

值班员可以在「监控接入 → 登记服务」选择管理员授权的监控目标，填写显示名称，点击「登记并检查接入」。新登记的服务会同时出现在服务目录和事件工作台。管理员配置平台地址、限目标的只读凭据、独立 Webhook 令牌、可登记的身份组、监控范围、告警标签及复测条件。若 `services` 为空，授权用户仍可登记首个服务。浏览器提交目标、显示名称和已核对的配置版本。Zabbix 和 CloudWatch 目标沿用原生查询配置，可从对应示例复制数据源配置到目标的 `binding`。 [授权登记配置示例](examples/delegated-pilot-services.json)

登记前可以在同一表单核对告警标签、调查窗、基线偏移和复测必验项。提交时发现目标配置已变更，先刷新后再核对。登记成功后页面会选中新服务及对应接收器，定位到「核对告警归属」。本轮计时已开始且尚未绑定服务时，点「登记并绑定本轮接入」即可沿用本轮起点。如果本轮已被绑定，切换须由值班员明确确认。

同一接收器启用下一个已授权的服务时，原服务的正式投递、测试回执、接入计时和待补取证会保留。同一次故障的新实例告警可以继续归并到原事件。修改接收器匹配规则或服务范围后，页面会按当前配置重新核对。

监控接入页分别显示最近匹配投递的时间和最新待处理告警。打开待处理告警时按平台触发时间选择当前仍在触发的事件。旧告警的重投会更新投递时间，待处理入口继续指向最近触发的告警。

团队接入页会保存最近一次取数检查和使用的时间窗。独立接入期间，当前账号的读数和窗口随本轮记录保存，同事检查同一服务后仍可继续补查。「补查未通过项」在原窗口补读失败和缺测项。指标读取失败或缺测时，可点「补查此项」，查询该指标和所需的样本量。若默认或某个分层指标目标未通过，点「补查此目标」，只重查该目标的可读性及其失败指标。Loki、Tempo 或 Grafana 取数失败时，可在对应结果旁点「补查此数据源」。单项补查保留其余结果。同一轮有更新时，请先查看最新结果。样本不足或修改了地址、租户、标签时，使用「用新窗口检查」。团队模式的「实时监控」显示当前账号可访问服务的队列积压、任务中断及最近 15 分钟的取数和模型故障。

接入页按实际解析出的指标目标核对已保存的读数。部署环境变量中的地址或租户变更后，未完成的接入需重新读取验收指标。本轮已确认的正式告警和开始计时继续有效。

有接收器审核权限的账号可在「实时监控 → 工作台运行状态 → 告警接收」查看最近一批已接收报文、最近拒绝原因和当前待归属积压，并打开最近一条待归属告警。最近一批报文的待归属数和当前积压分别显示。若尚无接收记录，可从同一页前往「监控接入」发起测试投递，核对发送端配置和认证结果。

现有 Prometheus 或兼容数据源可以用下面的命令准备首个登记目标。把示例里的值换成实际服务编号、`job` 和身份组。命令引用部署环境的变量名，令牌和值由管理员通过服务配置注入。

```bash
python -m triage.pilot_setup generate --out ./catalog.json \
  --scope orders/prod/cluster-a/commerce --name "订单接口" \
  --operator-group commerce-oncall --viewer-group commerce-observers \
  --metric-job orders-http --metric-label namespace=commerce \
  --prometheus-url-env ORDERS_PROM_URL --prometheus-token-env ORDERS_PROM_TOKEN \
  --webhook-token-env ORDERS_WEBHOOK_TOKEN --alert-provider alertmanager

python -m triage.pilot_setup check --catalog ./catalog.json --profile-id orders
```

检查会按目录固定的指标范围查询当前与基线窗口，显示每项待验指标的读数和样本状态。生成配置不会覆盖目标文件。用 `--base-catalog` 保留已有目录并生成可审查的新文件。告警侧默认按 `job`、`env`、`cluster`、`namespace` 匹配；已有标签名不同时可用 `--alert-label` 和 `--alert-scope-label`。同一个 `job` 对应多个服务时，使用 `--metric-label` 加上真实的区分标签。通过 `--preset availability` 或 `--preset disk` 可改用实例可用性或磁盘复测配置，`--threshold 指标=值` 和 `--minimum-samples` 可调阈值和样本量。启动团队工作台后，在网页完成正式投递验证。

登记状态和登记人保存在目录旁的 `<目录文件名>.enrollments.sqlite3`。目录为只读挂载时，使用 `TRIAGE_CATALOG_ENROLLMENTS` 指向可写且持久化的存储文件。升级和备份时保留该数据库。撤销目标或全部接入配置会停止相应范围的后续访问。服务目录中预先登记的服务继续可用。

选中服务后，核对属于它的接收器及标签。预览样例只用于检查归属；浏览器会分别显示监控平台实际送达的测试投递和正式告警。点击「检查数据」后，页面显示调查窗与基线窗是否可读，以及必验指标的样本量。正式告警与取数都已验证时，可以直接进入事件工作台。接收器审核组仍可在「接收器维护」检查拒绝记录、发送端截断和待归属报文。

重新打开「监控接入」时，未完成的独立接入记录会恢复默认服务和接收器。用「继续检查数据」「查看投递进度」回到未完成的步骤。正式告警到达后，点击「打开本轮正式告警」直接核对当前绑定下的新事件。若原接收器的权限或配置已变化，可以选择当前授权的目标重新绑定，沿用原开始时间。

独立接入记录显示本轮在当前绑定下最近一次有效检查的必验项通过数和总数。完成前如果重查失败，数据步骤会回到待补齐，已打开的正式告警和计时起点继续保留。修好后再检查，全部必验项可比时才完成本轮。配置变更后请先确认绑定，再开始取数检查。

若报文到达但归属失败，在「从监控平台投递告警 → 已送达，待确认归属」查看该接收器最近的待处理通知。当前规则仍与接收时一致，页面会列出所选服务规则里缺少或不符的标签。可以直接打开原事件核对归属。若报文在解析阶段被拒绝，同一区域显示最近一次拒绝及原因。修改发送端或规则后，可用新的定向测试核对修正结果。

Zabbix 主机可以直接登记为团队服务。复制 [Zabbix 磁盘告警服务目录示例](examples/zabbix-pilot-services.json)，换成实际主机 ID、磁盘可用百分比采集项 ID 和告警标签。配置 Zabbix API 地址、限此主机的只读 API 令牌和独立的 Webhook 令牌。历史类型 `0` 为浮点数，`3` 为无符号数。调查与复测从同一采集项读取历史，示例用窗口最小可用率和有效采样点数作为验收条件。

在 Zabbix 媒介中配置触发与恢复通知，按统一字段发送 `event_id`、`status`、`started_at` 和 `labels`。恢复通知沿用原问题的事件编号和开始时间，可另外传 `ended_at`。在工作台「监控接入」先预览归属，再发测试通知并检查服务取数。正式告警到达后，从事件详情展开「查询与时间」核对 Zabbix 主机、采集项、观察窗口和复测样本。 [Zabbix 历史查询接口](https://www.zabbix.com/documentation/current/en/manual/api/reference/history/get)

CloudWatch 可以作为团队服务的默认指标源。复制 [EC2 CPU 告警目录示例](examples/cloudwatch-pilot-services.json)，替换账户、区域和实例 ID。用服务进程的 AWS 角色或 AWS SDK 凭据链提供 `cloudwatch:GetMetricStatistics` 只读访问。使用特定配置文件时，在 `sources.cloudwatch.cloudwatch.profile` 填其名称。OpsDesk 在读指标前重新核对 AWS 账号。查询的命名空间、资源维度、统计方式和采样周期来自服务目录。 [CloudWatch 指标查询](https://docs.aws.amazon.com/AmazonCloudWatch/latest/APIReference/API_GetMetricStatistics.html) · [AWS STS 身份核对](https://docs.aws.amazon.com/STS/latest/APIReference/API_GetCallerIdentity.html)

CloudWatch 的指标和 `SampleCount` 读取同一批采样周期。调查和复测仅使用窗口内完整周期，并按 `ingestion_lag_seconds` 预留指标发布时间。周期或样本缺失时，事件显示恢复待核实。原生取数覆盖主机资源与可用性探针。服务的 HTTP 分位数可通过分层指标目标继续读取。 [CloudWatch 告警与 EventBridge](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/cloudwatch-and-eventbridge.html)

#### CloudWatch 接入试用

用随包交付的 [EventBridge CloudFormation 模板](examples/cloudwatch-eventbridge.yml) 转发一个已有告警。模板在同账号同区域内按告警的准确 ARN 匹配，将原始状态事件和环境一同发给 OpsDesk。EventBridge API Destination 直接附上接收令牌。失败投递自动重试，最终失败写入同区域的 SQS 队列。 [API Destination 配置](https://docs.aws.amazon.com/eventbridge/latest/userguide/eb-api-destinations.html) · [失败投递队列](https://docs.aws.amazon.com/eventbridge/latest/userguide/eb-rule-dlq.html)

1. 在服务目录按 [CloudWatch 示例](examples/cloudwatch-pilot-services.json) 配置账号、区域、环境、指标维度、告警名称和复测阈值。使用专用接收令牌。把相同令牌交给 Secrets Manager，字段 `authorization` 的内容为 `Bearer <接收令牌>`。OpsDesk 的环境变量只保存其中的令牌值。
2. 在「监控接入」复制该接收器的公开 HTTPS 地址。在告警所在 AWS 账号和区域部署模板，填写 `AlarmName`、`OpsDeskWebhookUrl`、`WebhookSecretName` 和 `Environment`。CloudFormation 需要获准创建模板中的 EventBridge、IAM 和队列资源。环境中若已有 OpsDesk AWS 角色，可选填 `MetricReaderRoleName` 为它装上同区域的读取策略，也可沿用已有的只读凭据。CloudWatch 的 `GetMetricStatistics` 由 IAM 按账号和区域授予，具体指标维度由 OpsDesk 服务目录约束。 [CloudWatch 权限范围](https://docs.aws.amazon.com/service-authorization/latest/reference/list_cloudwatch.html)
3. 先保留默认的 `DeliveryMode=Test`。从已获准的测试告警收到状态变化后，「监控接入」会显示测试投递。用「检查数据」验证该账号的指标与样本。若没有收到投递，可根据堆栈输出的 `FailedDeliveriesQueueUrl` 核对失败原因。
4. 将堆栈切换为 `DeliveryMode=Live` 后，等下一次正式 `ALARM`。进入匹配的事件，逐项核对调查证据、处置记录及完成时间，再按窗口发起复测。平台后续发来的恢复通知会更新原事件。关单以实际复测通过为准。按 [试点服务接入预检](#试点服务接入预检) 运行 `--require-provider aws --live-alert-only` 可留存本轮正式投递与取数记录。

完成只读 IAM 和接收凭据设置后，可先在部署主机用 OpsDesk 的运行身份检查团队目录，无需等待告警。用试用包解压目录中的虚拟环境，并把示例路径和服务 ID 换成实际值。

```sh
.venv/bin/python -m triage.pilot_setup check --catalog /etc/opsdesk/services.json --service orders-ec2/prod/east/commerce
```

检查结果中的 `receivers` 表示目录匹配和接收器凭据是否就绪，`metrics` 分别显示拒绝访问、缺样本、样本不足或可读，`windows` 给出本次基线与当前窗口。退出码 0 表示可以开始测试投递。EventBridge 投递、正式调查和恢复仍由步骤 3、4 留存独立记录。Zabbix 等预先登记到目录的服务也可使用相同命令。

轮换接收令牌时同步更新 OpsDesk，并将 `WebhookSecretVersionId` 指向新的 Secrets Manager 版本，让堆栈重新读取该凭据。 [Secrets Manager 版本引用](https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/dynamic-references-secretsmanager.html)

接入前在「监控接入」选择接收器，粘贴平台原生 Webhook JSON 并点击「预览告警归属」。页面显示可能重叠的规则数量，以及每条告警的归属和预计动作。预览不产生事件。所有自动归属都要有与服务编号一致的环境标签（默认 `env` 或 `environment`）。用 `scope_labels` 可指定平台的实际标签名，并把集群和命名空间设为必填；路由规则中的对应值必须与服务编号一致。缺失或冲突的范围进入待归属。

试点接入时，可通过监控平台实际发送带 `opsdesk_test=true` 的 Webhook，沿用正式告警的服务和环境标签。经接收器鉴权且唯一归属的测试投递会登记到对应服务，跳过事件创建。随后在「监控接入 → 服务取数 → 检查数据」查看当前路由的最近正式触发和测试记录，以及各数据源、必验指标和逐实例样本覆盖。接收器审核组可查看投递明细。测试投递和正式触发分别记录，路由条件变更后需重新取证。逐实例数据检查只判断读数与样本量是否齐全，实际是否恢复由事件的复测决定。

如需确认某一次测试为什么失败，在对应服务的「定向测试投递」点击「开始测试投递」。把临时地址用在监控平台的测试入口或独立测试联系人，沿用接收器的 Bearer 凭据、实际路由标签和测试标记。页面显示最近八条鉴权、报文和服务归属回执，修正后可以在有效期内重发。同样的结果在两秒内合并。临时地址最长有效 10 分钟，只接收测试通知。到期后，发起人仍可在半小时内查看当前测试的回执。如果最近一次定向测试晚于已匹配的投递且未通过，接入概览会显示该次失败原因。路由变更后，旧回执会标明来自上一次配置。核对标签并生成新的测试地址后继续。正式告警继续通过正式接收地址投递。

#### 试点服务接入预检

在同一个命令里重复指定 `--service`，可以核对本批服务。预检使用 `TRIAGE_ACCESS_TOKEN` 中的值班账号访问在线工作台。检查数据源需要服务的事件操作权限，核对投递需要相应接收器的审核权限。用 `--since` 只接受指定时间后登记的投递。较早的测试、已经变化的路由以及实际抓取失败都会在报告中显示。

```powershell
$pilotStart = Read-Host '最近一次接入或部署完成的时间，含时区'
python -m triage.pilot_preflight --server https://triage.example.com --service orders/prod/cluster-a/commerce --since $pilotStart --require-provider grafana --out .local\intake-preflight.json
```

预检从团队 HTTPS 入口的认证接口 `/api/team/health` 核对健康和版本，然后按服务列出告警归属、当前和基线监控、复测必验项和已配置的辅助来源。默认接受已经匹配的测试投递，`--live-alert-only` 可要求正式告警记录。可重复使用 `--require-provider` 要求本批服务分别提供 Grafana 和 Alertmanager 的投递证明。`--expect-release` 用于核对部署版本，企业签发的 HTTPS 证书可用 `--ca-file` 指定信任链。预检不发送告警、不创建事件，报告也省略数据源地址和详细查询标签。退出码 0 表示所选服务接入检查通过，1 表示有未验证或未达标的接入项。完整生产放行还要看两周值班和事故回放成绩单。

告警按接收器、指纹和开始时间区分。实例恢复后的迟到触发和重复恢复在接收记录中分别显示为重复投递，即使同组其他实例仍在触发，也不会刷新这次服务接入的最近正式投递时间。同一指纹的新开始时间生成独立事件。原始标签一致的恢复通知可以更新历史事件的告警状态，即使路由随后调整，历史事件仍留在原服务。告警恢复后，事件关单继续按服务复测规则执行。

如果 Grafana 或 Alertmanager 报文声明源端截断，OpsDesk 处理其中实际收到的告警，并在「监控接入」记录最近一次截断的时间和缺失条数。后续正常投递会保留这条记录。请在发送端核对遗漏告警，并调整分组或每批上限，使报文符合接入上限（100 条和 256 KB）。Grafana 的「工作台运行」可查看发送端报告的截断数量，重复投递可能重复统计。 [Grafana Webhook 报文](https://grafana.com/docs/grafana/latest/alerting/configure-notifications/manage-contact-points/integrations/webhook-notifier/) · [Alertmanager Webhook 配置](https://prometheus.io/docs/alerting/latest/configuration/#webhook_config)

在「团队事件工作台 → 待归属」可以分页查看当前接收器的所有待归属告警。修正规则后，重新打开原告警。已保存的标签能唯一匹配当前规则时，核对服务和环境，点击「按规则归属」或「按规则归属并开始调查」。如果新规则依赖先前未保存的标签，可让平台重发同一条仍在触发的正式通知。OpsDesk 核对原告警身份后，按当前规则重新采集标签，保留原事件编号，并在「操作记录」标出。若通知字段映射也已变更，可用新通知核对当前规则，或在原事件填写人工归属依据。

审核人须同时属于接收器审核组和服务授权组。目标限于接收器登记的范围，已有环境、集群和命名空间标签与目标冲突时不能确认。仍在触发的告警确认后排队取证，平台已恢复的告警保留原状态，值班员可按需调查。接入验收仍需发送正式告警，验证新规则能够直接匹配。

Grafana、Alertmanager 和 vmalert 的原生告警按规则确认归属后，如果同一服务有其他实例在归并时间窗内触发同一告警，且除实例名外的标签一致，后续实例会进入原事件的「关联实例」。各实例分别记录触发和恢复，值班员可以看到哪台仍异常。平台恢复通知与处置后复测分别记录。升级前收到的待归属告警如果缺少归并信息，需要等原告警按当前规则重投一次，才能归并后续实例。

值班员在「团队事件工作台 → 事件详情 → 交接」点击「认领事件」。换班时由当前跟进人点击「发起交接」，填写接班人需要继续核实或复测的事项。下一班在事件列表找到「待接班」事件，打开后点击「接受交接」，同页可沿用已有证据、处置记录与复测条件。接班完成前仍由发起人跟进，发起人也可收回交接。认领和接班使用该服务的事件操作权限，操作人和时间可在「操作记录」核对。正在进行的调查或复测会继续运行，需要暂停时使用事件的「暂停」或「人工接管」。

打开待接班事件时会直接显示「交接」。若发起后新增告警，或调查阶段、处置完成时间、复测结果有变化，交接页会提示接班人查看最新进度和复测。接受交接时，操作记录保留双方和当时的调查、复测状态。

原跟进人暂时无法发起交接时，有该服务事件操作权限的值班员可在「事件跟进」点击「直接接手」并填写原因。接手后沿用现有调查、处置和复测记录。原跟进人、新跟进人、时间及原因可在「操作记录」核对。已发起交接的事件沿用「接受交接」。

「操作记录」默认显示最近 50 条。点击「更早记录」可逐页查看之前的认领、交接、处置和复测。浏览旧记录时，本轮新增操作会留在最新一页。处置完成时间有更正时保留新旧时间，发起复测和关单时记录所用窗口。

多人跟进同一事件时，网页保存处置时间或发起复测前会核对当前调查、处置时间和复测记录。别人先保存了更新时，先核对最新记录，再点击「核对后保留草稿」继续提交。发起复测使用事件上已保存的处置完成时间。

需要追溯处置依据时，可在「证据与建议 → 处置计划」点某条建议下方的「关联此建议填写记录」，再填实际操作和完成时间。处置记录会保存原建议、证据编号和当时的复测项。之后重新调查或补查，仍可从该条记录打开当时的报告，交接摘要也会列出关联建议。发起复测时沿用当前调查的验收条件。

在「操作记录 → 数据源查询审计」可核对本轮只读查询的执行身份、服务范围、数据源及目标、查询窗口和读取结果。打开调查历史时，查询审计显示该轮保留的调用。历史记录如只保存了结束时间，页面会按原记录展示。审计列表只提供诊断元数据。

要在团队现有工单中交班，在同一页展开「工单摘要」，预览后点击「复制工单摘要」。摘要含原事件链接、时间窗、引用证据、待核实项和逐项复测结果。勾选后可附上现场记录与交接说明。旧复测失效时，摘要提示重新复测，原事件仍按当前账号的服务权限打开。

事件工作台默认打开「未关单」。可切到「我跟进的」「待接班」或「已关单」，再按已授权的服务筛选。列表按收到时间分页，打开事件查看详情后返回会保留筛选和所在页。收到新告警时，较旧的未关单事件仍能在相应列表中继续查找。

接入状态会显示最近一次通知的待归属原因，以及通过接收器鉴权后最近一次被拒绝的报文原因。常规投递的鉴权失败按平台计数。定向测试的鉴权失败只写入发起人可查看的短时观察记录。

在同一页选择授权服务，点击「检查数据」读取实际的 Prometheus 数据和已配置的日志、链路、变更记录。使用服务配置的凭据、标签和调查时间窗。结果包含窗口、最近可见样本、必验指标和最少样本量，供接入人员修正连接或标签。

网关、应用和推理引擎使用不同指标范围时，在服务目录文件里登记 `metric_targets`，把固定探针通过 `metric_probes` 指向对应目标。每个目标填写确切的 `job` 和用于区分服务的标签，例如共享网关上的订单路由。可沿用默认 Prometheus 连接，也可以为该目标配置独立的 `url_env`、`token_env`、`tenant_env`。对于分层目标，默认将服务编号中的环境和集群写入查询；若采集系统使用其他标签名，修改 `metric_scope_labels`，也可在其中绑定命名空间。标签值须与服务范围一致，目录会拒绝冲突。

指标和用于判断它的样本数绑定同一个目标，目录会从已配置的一方补齐另一方。服务目录展示各目标的标签和探针，接入页逐个检查取数，事件证据同时保留目标编号、有效标签和查询时段。分层目标的连接缺失时，该项保留为待核实。续跑、单项重试或复测发现指标地址、租户或标签范围已变化时，需按当前配置发起新的调查；只轮换同一数据源的访问令牌可继续原调查。

在「监控接入 → 数据可读性」检查默认目标、独立指标目标和已配置的辅助来源。顶部显示能在两个窗口取得读数且样本量充足的必验指标数量。默认 Prometheus 缺地址、令牌或租户时，按各目标的独立配置继续取证，默认目标负责的指标标为待核实。每条查询沿用它的绑定范围。若必验指标仍缺数据，事件复测不能确认恢复。目录中的 `env`、`environment`、`cluster`、`namespace` 如已填写，须与服务编号中的范围一致。

团队调查会固定 Loki、Tempo 和 Grafana 的地址、租户及查询范围。继续调查或重试辅助查询时，若这些连接指向不同范围，事件会显示具体来源。点击「按原窗口重新调查」可使用现有配置重新取证，旧证据保存在「调查历史」。只轮换同地址和租户的令牌可以继续。只读取指标的复测沿用原 Prometheus 范围，不受辅助来源迁移影响。升级前的事件如缺少辅助来源范围记录，需要按原故障窗口重新调查后再查询日志、追踪或变更记录。

Grafana 变更记录的 `tenant_env` 可填写保存数字组织 ID 的变量名，读取时发送 `X-Grafana-Org-Id`。填写变量名后若环境中缺少该变量或值无效，该来源显示配置待检查。 [Grafana HTTP API 认证](https://grafana.com/docs/grafana/latest/developer-resources/api-reference/http-api/authentication/)

调查中的辅助查询每个来源最多取 20 条样本。「证据与建议 → 查询与时间」展示样本可对齐的时间范围、日志错误分类、Tempo 最长错误链路耗时以及变更标记。解析仅保留受控分类和数字，原始日志、链路名称及 ID、标记正文和未识别的标签不会进入调查记录或模型请求。Agent 可根据这些同期线索选择同服务指标，例如看到 PostgreSQL 连接槽不足后核对连接数。故障方向的确认仍以同窗指标及样本量为准。 [Loki 查询接口](https://grafana.com/docs/loki/latest/reference/loki-http-api/) · [Tempo 查询接口](https://grafana.com/docs/tempo/latest/api_docs/) · [Grafana 标记接口](https://grafana.com/docs/grafana/latest/developer-resources/api-reference/http-api/api-legacy/annotations/)

用标注过的实际告警验证归属。数据集顶层为 `{"cases":[...]}`，每条填写 `id`、接收器 `receiver`、来源 `origin`（`recorded` 或 `fixture`）、仅含一条告警的原生 `envelope`、完整服务编号 `expected_scope`。需要人工归属的样本用 `expected_scope: null`。同一接收器中同一个告警实例只计一次。

```powershell
python -m triage.routing_eval --catalog C:\config\opsdesk-catalog.json --dataset C:\acceptance\labeled-alerts.json
```

报告要求至少 100 条已记录告警、可自动归属样本正确率至少 98%，且不能出现误归属。模拟样本不会计入实际样本量。退出码 0 代表通过，1 代表未达标，2 代表样本不足或输入无效。

`alert_investigation` 可按服务设置时间窗、基线偏移和是否调用批准的模型。队列写入和告警去重先于读取数据。事件保留取证进度、查询审计和人工处置记录。默认只读监控，不修改生产服务。

团队工作台在发起调查或保存处置时遇到连接中断，可在当前页面用相同内容再次提交。发起复测、补采或关单时未收到回执，可在事件页点击「重试原操作」。如果服务器已完成提交，会返回事件当前状态。首次提交若尚未受理，重试仍须通过原复测窗口、权限和关单条件的校验。

模型未配置或客户端配置无效时，Agent 会用规则继续读取监控，在「调查进度」及「证据与建议」标明模型配置状态。管理员核对模型地址、模型名和访问凭据后，值班员可以在原事件里打开「沿用证据补查」，复用已经保存的读数。

后台调查每 2 秒续约一次，任务租约在最后一次续约满 12 秒时到期。模型或数据源调用期间继续续约。进程异常退出后，队列恢复运行且有空闲处理槽位时，会沿用已保存的调查时间窗、证据和复测读数自动继续。工作台时间线和 Grafana 会将上一轮仍在运行的任务标记为中断。已请求暂停或人工接管的事件会等待值班人员继续。

正常停机或切换版本时，队列停止领取新任务，并归还本进程仍持有的租约。新进程可立即从 SQLite 已保存的步骤接续，正常停机不会计入异常恢复次数。尚未写入的查询结果由接手的任务重新读取，旧进程迟到的结果不能覆盖新进度。数据库暂时无法更新时，仍可由租约到期机制恢复。

团队事件与独立终端调查共享每进程四个后台处理槽。同一个服务范围的团队事件最多同时执行两项，后台优先领取当前执行任务较少的服务，再按等待顺序领取。运行页和 Grafana 显示正在等本服务空位的任务数。等待中的事件仍可暂停或接管。

团队事件详情首次打开时读取完整时间线，之后更新新增记录。重新调查或结束补查返回上一轮时，页面会重新核对本轮时间线。切到后台标签页后停止读取，返回前台时刷新当前事件。每次读取仍检查当前账号的服务权限。

在「调查进度」展开本轮的「查看查询依据」，可以核对待查方向、已引用的异常信号、局部反证和同期线索，以及当时的基线和故障窗读数。每轮取证后的复核记录会显示方向的状态变化和待补样本。补采后的新读数保存在相应的后续记录中。

在「证据与建议」点击处置计划、异常信号或反证里的指标，可以直接打开对应证据，核对读数、查询和实例明细。「处置及复测」的超限或待核实项也可点开，对照三个窗口的读数、样本量和通过条件。

发起复测后，可留在「处置及复测」。上方「当前步骤」显示正在读取的指标和尚在进行的验收，下面的「复测取证」逐项列出已保存的读数。暂停后继续复测会沿用同一窗口和已保存的读数。

事件详情区分原任务登录过期、操作权限失效、告警路由变更、服务目录或数据源范围变化，以及后台任务中断。登录过期或权限失效后，由当前有权限的值班员打开同一事件继续。服务配置变更后，通过「按原窗口重新调查」使用当前配置。告警路由或数据源出问题时，可从事件直接进入该服务的监控接入页。后台停止的原因保留在「操作记录」，后续续跑成功仍可核对。

一轮内的并行查询逐条验证、保存并显示结果。单条结果和调查进度一起提交，同批的另一条指标超时也能先查看已保存的证据。续跑跳过已经保存的查询，待本轮结果齐备后再更新假设并选择下一轮。

重新复测或更正处置完成时间时，上一轮复测仍可在「调查历史」查看，包括原时段、结论和证据。复测样本量达标且指标超出服务显式设置的阈值时，显示「仍异常」，即使原基线暂缺。指标回到阈值内后仍须满足基线和样本等全部条件，才能确认恢复。

「逐项复测」在基线、故障窗和复测窗三列下分别显示样本量。展开「查询与时间」可核对原调查和复测各自的样本量查询、目标、时段和数值。关闭事件时核对报告里的样本量和查询是否与保存的证据一致。旧报告也可从相应的原调查读出故障窗样本量，原调查缺测时显示待核实。

核对达标结果后，点击该结果旁的「依据本轮复测关单」。后端会核对页面提交的 `verification_id` 和事件当前报告。另一位值班员重新复测后，需要先查看新结果再关单。「操作记录」保留关单人、复测窗和达标项数，审计记录同时保留关联的调查及复测编号。直接调用团队事件操作接口时，`close` 也须提交刚查看的 `verification_id`。

如果未关单事件的指标地址、租户或标签发生变化，事件详情、列表和 Grafana 会把原复测标为待核实。旧读数可继续查看，确认新配置后按原窗口重新调查并复测。这个核对只读取配置。单独轮换同一来源的访问凭据可以沿用原记录。

调查读取 Prometheus 汇总指标遇到短暂超时、连接中断或 HTTP 502、503、504 时，基线与故障窗合计最多自动补查一次。补查前重新核对权限，沿用原 PromQL、数据源与时间窗。HTTP 429 只在服务端明确给出一秒以内的重试等待时间时补查。权限拒绝、查询参数错误和无序列的结果会按实际状态记录。时间线和证据详情显示自动补查的结果，失败时可由值班人员发起单项重试。

在「处置及复测」记录处置完成时间，等新的完整窗口形成后点「复测恢复」。页面逐项展示已保存的指标和样本量读数。需要介入时，点事件顶部的「暂停」或「人工接管」。已经开始的只读请求返回后，后续查询停止。点「继续复测」会沿用该轮时间窗和已保存的读数。若整轮结束后有指标未读到，可在该页点「补采本轮缺测指标」，用原窗口只补缺项，并在「调查历史」保留补采前的结果。要验证更晚的窗口，使用「用新窗口复测」。变更处置完成时间或调查窗口后需要重新复测。

也可以点「逐项复测」结果旁的「补采此项」，只查询该项未取得的复测指标和样本量。多个指标共用的样本量会同步更新，其余读数保留。其他必验项仍缺测时，整轮结果继续显示「待核实」。

复测结果中的「待补核对」分别列出原调查缺证、复测窗样本不足和缺少验收阈值。原基线不足时回到调查证据补查或调整基线。复测窗样本不足时，团队工作台显示样本实际数、门槛和下一完整窗口可读时间。到时点「用下一完整窗口复测」，后端会核对上一轮仍是当前记录，以及新旧窗口的时间范围是否重叠。复测中新增实例告警时，当前查询返回后保存读数，随后暂停本轮。使用「调查最新告警窗口」重新取证，待处置后的完整窗口可读后再复测。服务范围或验收规则变更后，使用「按原窗口重新调查」，旧复测仍可查看。

收到明确提到 HTTP 502 的告警时，首轮会查询 502 比例。调查证据中可点「重试此项」补采单个缺测项，沿用原目标和时间窗，只查询缺失的基线或故障窗。HTTP 502 和配置了逐实例验收的抓取成功率会分别记录服务级和实例级的读取状态。服务级读数已有证据时，仍可补采缺失的实例明细。页面保留上次重试的分窗结果，例如权限不足、查询超时或仍缺数据。

Loki、Tempo 或 Grafana 已配置地址与读取范围但缺少凭据时，调查会保存这项的查询条件。补齐凭据后，在原事件的「证据与建议」重试该项。地址、租户或标签改动后，请按当前配置重新调查。较早的调查若未保留原查询条件，也需要重新调查。

单项重试也可以「暂停」或「人工接管」。尚在排队的查询会停在原项，点「继续单项重试」可从同一项继续。正在读取的指标会在本次取证步骤完成后保存结果，并停在值班员指定的状态。中断后，事件页会显示待继续的指标或已经保存的调查与复测读数。

首轮取证按正式告警的标题选择信号。HTTP 500、502、503、504 和 5xx 告警先核对对应错误率，再查请求量和 P95。延迟告警先查 P95、延迟样本量和请求量。实例掉线会同时核对外部探测和抓取，采集断联优先检查抓取链路。磁盘、内存和 CPU 告警先核对相应主机资源读数。服务配置的恢复必验项仍保留在取证计划中。

企业网关部署时，网关负责会话和 HTTPS，并把该用户的已签发访问令牌转发为 `Authorization: Bearer ...`，后端仍独立校验 JWT。可设置同站内的 `TRIAGE_GATEWAY_LOGIN_PATH` 在页面显示登录入口，并在代理没有转发外部协议时配置 `TRIAGE_PUBLIC_ORIGIN`。浏览器调用 `/api/team/session` 确认登录状态。告警接入路径使用独立接收器令牌，网关路由应保留该路径上的认证头。

团队工作台在页面重新获得焦点及定期检查时核对会话。切换账号、角色或收回服务权限后，页面按最新授权重新加载，清除原会话显示的内容和未保存的表单。访问令牌到期后页面清除受保护内容。已保存的事件仍可由有权限的值班员打开并继续处理。

团队事件、监控接入、服务目录、运行状态和团队知识库会在请求中携带此前核对的会话标记。账号发生切换时，后端拒绝旧页面的请求，并通知浏览器刷新会话。使用自定义网关且配置了请求头过滤时，请保留请求头 `X-OpsDesk-Session` 和响应头 `X-OpsDesk-Session-Changed`。

试点团队可以使用发布包里的 [Caddy 网关](examples/gateway/Caddyfile) 和 [OAuth2 Proxy 配置](examples/gateway/oauth2-proxy.cfg)，接入已有的 OpenID Connect 身份服务。默认将 OpsDesk、OAuth2 Proxy 和令牌转发端口放在同一台主机的回环网络内，用户访问 Caddy 的 HTTPS 地址。

1. 在身份服务登记 Web 应用。回调填写 `https://<工作台域名>/oauth2/callback`。确认公司签发的 **API 访问令牌**使用 RS256，包含 OpsDesk 的受众和对应服务目录的用户组。按身份服务要求配置 API scope 或资源受众。
2. 为 OAuth2 Proxy 注入 `OAUTH2_PROXY_OIDC_ISSUER_URL`、`OAUTH2_PROXY_CLIENT_ID`、`OAUTH2_PROXY_CLIENT_SECRET`、`OAUTH2_PROXY_REDIRECT_URL`、`OAUTH2_PROXY_EMAIL_DOMAINS` 和 `OAUTH2_PROXY_COOKIE_SECRET`。令牌和会话密钥通过部署环境注入。启动 `oauth2-proxy --config examples/gateway/oauth2-proxy.cfg`。
3. OpsDesk 使用同一个发行方，设置 `TRIAGE_OIDC_ISSUER`、`TRIAGE_OIDC_AUDIENCE` 和 `TRIAGE_PUBLIC_ORIGIN=https://<工作台域名>`。将 `TRIAGE_GATEWAY_LOGIN_PATH` 设为 `/oauth2/start?rd=%2Fopsdesk%2F`，将 `TRIAGE_GATEWAY_LOGOUT_PATH` 设为 `/oauth2/sign_out?rd=%2Fopsdesk%2F`。退出工作台会清除本应用会话，公司账号的统一会话由身份服务管理。
4. 为 Caddy 设置 `OPSDESK_PUBLIC_ORIGIN=https://<工作台域名>`，然后运行 `caddy run --config examples/gateway/Caddyfile --adapter caddyfile`。初次打开网页，值班员点击「公司单点登录」，登录后可在「监控接入」看到已授权的目标。终端继续使用自己的 API 访问令牌，告警和指标采集分别使用独立令牌。

参考配置将转发令牌的端口限制在回环地址。API 访问令牌由 OAuth2 Proxy 传给 OpsDesk，前端使用安全会话 Cookie。部署时使用公司认可的域名和 TLS 证书，若本机已经有统一网关，可沿用上一段的网关接口。 [OAuth2 Proxy 配置参考](https://oauth2-proxy.github.io/oauth2-proxy/configuration/overview/) · [Caddy 反向代理配置](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)

`/metrics` 中的 `opsdesk_alert_ack_seconds` 和 `opsdesk_first_evidence_seconds` 分别观测有效通知的落库确认时间和事件收到后首条可用指标的耗时。`opsdesk_team_events` 与 `opsdesk_team_oldest_queued_seconds` 提供事件状态和积压信息。

### 工作台运行监控

从 Grafana 的 OpsDesk 实时监控打开「工作台运行」。面板显示告警落库和首证据的 P95（第 95 百分位）、各类流程的耗时、调查队列，以及按数据源分别统计的读取失败率和空结果比例。读取失败率包含下游拒绝、超时和读取错误。已成功访问但查不到序列的结果计入「空结果」。应用权限拦截和未配置的来源不进入该比率。

在 OpsDesk 网页打开「实时监控 → 工作台运行状态 → 按服务定位」。选择服务后可看排队时长、待恢复任务，以及最近 15 分钟的取数和模型调用异常。有对应事件时可直接打开最久等待、待恢复或最近中断的事件。服务和事件沿用当前账号的访问权限。

在该服务的「近 15 分钟数据源异常」里，可以看到每类错误最近涉及的指标、数据目标和分窗读数状态。有对应事件时，可直接打开查看「操作记录 → 数据源查询审计」，继续核对查询范围和失败原因。

「模型配置异常」统计最近 15 分钟开始的调查，区分未配置模型与客户端配置无效。有对应事件时可从服务行下方打开。Grafana 的「工作台运行」显示同一窗口的总体趋势。模型调用的耗时和用量继续按已发出的调用计算。

### 首个真实团队的验收

从 [首个团队验收清单](examples/first-team-trial.json) 开始，试用两到三个真实服务。清单为空时会报告待补材料。填入实际发布版本及监控组合，`stack` 可选 `grafana_prometheus`、`alertmanager_prometheus` 或 `zabbix`。

- 可在 `release_package` 附上实际部署的 ZIP 和发布方提供的 SHA-256，填写方式与下面的 `catalog` 相同。新版预检会在开始和完成时核对服务器的发布清单摘要。附包时，验收会验证 ZIP 内文件、版本和摘要，并用它核对该次预检。
- `trial` 沿用下节试用记录格式，使用 `external_reviewed`、带时区的试用窗口、经核对的正式告警编号和事件数据库快照。连续观察至少一周，记录一次团队自主跟进。
- `onboarding_record` 填「监控接入 → 独立接入记录」生成的编号。监控地址和只读凭据准备好后，由值班员点「开始接入计时」，再登记或选择服务，并绑定接收器。同一账号在本轮查到全部必验数据，并打开新到达的正式告警后，页面显示用时和编号。将该告警列入 `trial.reviewed_alerts`。验收从事件快照核对接入耗时、开告警记录和取数检查的通过项数。旧版试用记录可继续使用 `trial.onboarding_unassisted` 的人工记录时间。
- `catalog` 和 `preflight` 填 `{"file":"相对清单的路径","sha256":"文件 SHA-256"}`。目录使用试用时的版本。网页登记的服务另附配套的 `enrollment_snapshot`。预检通过团队 HTTPS 入口生成，启用 `--live-alert-only`，并覆盖清单里的所有服务。
- `incidents` 每条填 `event`、`verification`、`symptom`、`expected_recovery`、`reviewer` 和同格式的 `evidence`。故障类型用 `http_502`、`request_latency`、`instance_down`。预期结论根据独立复核填写 `recovered`、`not_recovered` 或 `insufficient`。工具从快照核对调查指标、处置完成时间、复测窗口、阈值和样本量，并重新计算所复核事件的复测结论。快照中能追溯到的已恢复及关单记录也会检查。
- `operations` 填 `reviewer`、带时区的 `reviewed_at`、`evidence` 和实际核对通过的项目。项目使用 `deployment`、`upgrade_rollback`、`backup_restore`、`access_isolation`、`action_audit`。把相应部署、回切、恢复和权限记录保存在复核材料里。
- `commercial` 沿用下节字段，首批试用额外接受 `accepted_paid_pilot_quote`。材料应能证明团队在实际使用后按明确报价接受付费试点。签署订单和到账凭据也可提交。文件由工具校验摘要，真实性和授权由负责人核对。

```bash
python -m triage.first_team_trial --manifest ./first-team-trial.json --out ./first-team-review.json
```

报告输出待补的检查项、每类故障的复测结果和材料摘要，省略凭据、处置正文和反馈原文。退出码 0 表示证据齐备可提交人工验收，1 表示仍缺必要证据，2 表示输入或摘要错误。

### 两周外部试用记录

值班人员在事件的「交接」点击「填写反馈」，记录本次对找证据、缩小排查范围或确认处置效果是否有帮助，也可以填写仍需人工处理的环节。有可比的原流程耗时记录时，再填原耗时。首条可用指标的时间由服务端记录。反馈关联调查和复测版本，同一值班人员修改反馈时，验收按该事件计一次。

试用期间，在「实时监控 → 值班试用概览」按近 7 天或 14 天及授权服务查看独立接入的完成数、15 分钟达标数，以及待补数据或待核对正式告警的轮次。首条有效证据从告警入库计时，面板列出最近 5 件已发起调查但仍缺首证的事件，可以直接打开查看进度。这里也汇总人工补查次数和建议采用情况，列出最近 5 件待补反馈的已关单事件。与历史用时的对照只统计同时有现场计时和人工填报历史值的事件。正式验收以复核过的事件快照和付费材料为准。

选择服务和时间范围后，点击「下载核对记录」可保存 JSON。文件包含接入汇总，以及每个正式告警的事件编号、首证耗时、人工补查、历史耗时样本数和建议采用反馈计数。事件编号可用于在工作台定位原事件。下载文件不含告警标题、反馈正文或填报人身份。

试用结束后，用 `triage.maintenance backup` 从各团队部署生成事件快照并保存 SHA-256。复核人按团队核对实际发生的告警，再填写本机验收清单。报告涵盖两个外部团队、每队两周、至少两种告警来源、累计五起实际跟进事件、三起经值班员确认有价值的事件、独立进行后续跟进，以及首次接入是否在一小时内完成。

清单的顶层包含 `trials` 和 `commercial` 两个数组。每条 `trials` 记录填写下列字段：

- `team`、`environment`、`start`、`end` 和 `scopes`。团队和复核人用内部编号，时间带时区。测试数据填写 `lab`，实际外部试用经复核后填写 `external_reviewed`。
- `snapshot`、`snapshot_sha256`、`reviewer` 和 `reviewed_alerts`。只列入核对为实际故障的事件 ID。测试投递和演练从真实试用统计中排除。
- `onboarding_unassisted` 可填写获准开始接入的时间 `started` 和首次独立接通的告警 `event`。有独立继续跟进的新告警时，再填写 `followup_unassisted`。

实际用过 OpsDesk 的团队签下有明确金额的订单或支付首款后，可在 `commercial` 记录 `team`、`kind`（`signed_paid_order` 或 `first_payment`）、`amount`、`currency`、`quote_reference`、`evidence_file`、`evidence_sha256`、`reviewer` 和 `recorded_at`。报价按实际协商金额填写，应附服务数、平台范围、周期、部署与支持范围以及双方认可的验收记录。

```powershell
python -m triage.trial_scorecard --manifest .\private-trial-manifest.json --out .\trial-scorecard.json
```

清单中的文件路径相对于清单本身。报告保留事件编号、用时、动作类型、复测结果和是否填过人工环节，省略反馈原文、身份、凭据及处置正文。付费文件只在本地核对完整性，订单或收款的真实性由负责人复核。退出码 0 表示材料齐备可提交人工签核，1 表示仍缺证据，2 表示输入不合法或文件不符。

同一面板的「证据写入到网页呈现 P95」用于验证 3 秒目标。值班人员在前台打开事件的「调查进度」时，新证据在浏览器呈现后回传确认。延迟用服务器时钟计算，包含回执传输时间，同一条证据只计一次。配合「网页呈现测量覆盖」看写入量和有效样本量。首次打开时已有的记录、历史页和后台标签页不会主动回传确认。试点验收时保持调查进度页在前台，记录观察窗口和样本量。

在服务的 `alert_investigation.max_model_calls` 可设定单次调查的模型调用上限，取值 0–5，默认 5。中断续跑沿用该调查已占用的次数。模型超时、限流、输出校验失败或触达上限时，终端和网页会记录原因，并使用当前证据继续按规则调查。事件的「调查进度」显示每次调用的结果和本轮用量汇总。

遇到超时、连接中断或网关暂时不可用，Agent 先按规则继续采集。后续有可进行的选查或处置排序时，可在同一调查内再尝试一次。收到限流通知时遵守接口返回的 `Retry-After`，调查期间没有合适窗口就直接完成规则调查。重试计入原调用上限，暂停续跑会保留重试状态。模型调用重新通过校验时，调查进度和处置计划会标明在哪一步恢复。

在「证据与建议 → 处置计划」可分别核对选查和处置排序的来源。模型异常时，页面显示发生在哪一轮或哪个阶段。选查记录继续说明为什么查这些指标，处置顺序沿用已核对的现场证据。单项补查更新证据后，按更新后的现场读数重新排列处置建议。

首轮先拿到告警对应的读数或服务必验指标。后续轮次按剩余取证容量安排当轮必验项，并允许模型用剩余位置提前选择可区分假设的查询。回放成绩单只将模型实际选择并完成的查询计入模型归因。

企业试点可在回放前，用同一套模型环境变量运行两步兼容性检查。命令只发送合成证据，验证调查使用的选查和处置工具，不读取生产监控或事故记录。结果区分连接、鉴权、限流和输出校验问题。网页本地模型配置中的「测试连接」也使用这两项检查。

```powershell
python -m triage.pilot_model_check --expect-model <批准的模型名> --out .\model-contract-report.json
```

如需费用估算，将批准模型的输入、输出每百万 Token 美元单价分别配置在 `TRIAGE_MODEL_INPUT_USD_PER_MTOK` 和 `TRIAGE_MODEL_OUTPUT_USD_PER_MTOK`。Grafana 使用模型供应方实际报告的 Token 数，单价或用量缺失时显示在缺测面板。费用估算按所配置的固定单价计算，适合观察用量趋势。调用的耗时、结果、Token 和估算费用随事件写入 SQLite，便于交班与追溯。

### 备份、恢复与回滚

备份可以在线执行。它使用 SQLite 的一致性快照，会包含备份时已提交的事件、调查断点、证据、复测、审计和团队手册。输出包含完整性校验、SHA-256 和各类记录数。请将快照写入已有的受限目录，由现有备份系统加密保存。服务目录、监控配置、模型和数据源凭据由各自的部署或密钥管理系统备份。

```powershell
$opsDeskDb = if ($env:TRIAGE_DB) { $env:TRIAGE_DB } else { ".local\incidents.sqlite3" }
$opsDeskSnapshot = "D:\OpsDeskBackups\incidents.sqlite3"
$opsDeskBackup = python -m triage.maintenance backup --db $opsDeskDb --out $opsDeskSnapshot | ConvertFrom-Json
python -m triage.maintenance verify --snapshot $opsDeskSnapshot --sha256 $opsDeskBackup.sha256
python -m triage.maintenance restore --snapshot $opsDeskSnapshot --sha256 $opsDeskBackup.sha256 --into "D:\OpsDeskRecovery\incidents.sqlite3"
```

未配置 `TRIAGE_DB` 时，用项目的 `.local\incidents.sqlite3` 作为备份来源。恢复写入新路径，校验通过后才生成目标文件。切换前将隔离实例的 `TRIAGE_DB` 指向副本，在禁用对生产告警和监控连接的验证环境里核对事件、证据、复测结果和权限。正式切换时保留当前文件，并记录快照时间和之后收到的通知，以便核对补录范围。

通过页面登记过服务的团队，要把服务目录配置、登记数据库和事件数据库一起纳入交接。切换前暂停新登记，并暂缓投递到待切换的实例，再生成两份快照。若还没有登记过服务，目录配置本身即可恢复静态服务。

```powershell
$enrollmentDb = if ($env:TRIAGE_CATALOG_ENROLLMENTS) { $env:TRIAGE_CATALOG_ENROLLMENTS } else { $env:TRIAGE_CATALOG + ".enrollments.sqlite3" }
$enrollmentSnapshot = "D:\OpsDeskBackups\service-enrollments.sqlite3"
$enrollmentBackup = python -m triage.maintenance backup --kind enrollments --db $enrollmentDb --out $enrollmentSnapshot | ConvertFrom-Json
python -m triage.maintenance restore --kind enrollments --snapshot $enrollmentSnapshot --sha256 $enrollmentBackup.sha256 --into "D:\OpsDeskRecovery\service-enrollments.sqlite3"
```

恢复实例通过 `TRIAGE_CATALOG_ENROLLMENTS` 指向恢复后的文件，目录配置和只读凭据沿用被批准的环境。登记快照包含登记人和服务名，应按事件库的权限保护。恢复并行的验证实例时，为两种数据库分别使用独立副本。

发布前保留上一版本的代码、依赖和配置。演练回滚时先为**当前数据库**制作快照，把上一版本指向恢复副本，核对至少一条已有事件及其证据和复测结果。旧版能读当前副本时，正式回切也应优先使用包含最新提交的数据。若版本间有不兼容的数据库变更，先完成兼容迁移和新增事件核对，再开放回切后的告警接收。

已构建的前端和服务端代码可以封存为发布包。可用 `--frontend` 指定已测试的独立构建目录。打包会核对入口引用的资源是否齐全，发布包保留文件校验清单、目标平台的锁定依赖，以及 Grafana 仪表板和本机采集配置。Windows 启动脚本按清单选择 Python 版本，再安装包内锁定的依赖。可通过 `OPSDESK_PYTHON` 指定该版本解释器的路径。服务启动后可访问 `/healthz` 查看实际运行版本及前端、数据库、服务目录是否可用。

把候选版本解压到新目录。如需与旧版本并行验证，在候选目录运行 `OpsDesk.cmd serve --port 9429`，并为候选版本指定独立的 `TRIAGE_DB`。此时访问 `http://127.0.0.1:9429/opsdesk/`。默认入口只会打开版本核对通过的现有本机服务。企业部署可将发布包里的 Grafana 仪表板导入已有环境，并按公司数据源和租户配置采集。

Linux x86-64 试用包使用 Python 3.12，可在 Ubuntu 24.04 上解压后执行 `sh ./start.sh setup`。系统须带可用的 `venv` 和 `ensurepip`，Ubuntu 对应软件包是 `python3.12-venv`。带 `wheels/` 的试用包用随包依赖完成安装。运行 `sh ./start.sh serve --port 9417` 启动回环服务，通过 `http://127.0.0.1:9417/healthz` 核对发布版本。终端和预检也能通过 `sh ./start.sh` 执行原有子命令。

要交给长期值班环境，可参考 [systemd 服务](examples/systemd/opsdesk.service) 和 [环境变量样例](examples/systemd/opsdesk.env.example)。管理员准备专用的 `opsdesk` 系统账号，将解压后的版本目录及其虚拟环境放到服务单元指定路径，使用权限受控的 `/etc/opsdesk/opsdesk.env` 注入数据源和网关凭据。事件库和登记库由单元放在 `/var/lib/opsdesk`，便于独立备份和切换版本。HTTPS 入口沿用团队网关或随包 Caddy 配置。安装新版本的依赖后再切换服务目录。 [systemd 状态目录与写入权限](https://freedesktop.org/software/systemd/man/latest/systemd.exec.html)

#### Linux 团队部署与回切

在单台 Linux 主机上运行团队服务时，可以用 `triage.deploy` 管理版本。管理员先准备 `opsdesk` 系统账号、团队目录和权限受控的环境文件，再安装随包的 `opsdesk.service` 并执行 `systemctl daemon-reload`。在可信的解压目录内运行下面的命令，使用发布方提供的 SHA-256。首次部署时，暂存命令会创建 `/opt/opsdesk/releases`，激活命令会建立 `/opt/opsdesk/current` 链接。

```bash
sudo python3 -m triage.deploy stage --package ./opsdesk-linux.zip --sha256 '<发布包 SHA-256>'
sudo python3 -m triage.deploy activate '<stage 返回的 slot>'
sudo python3 -m triage.deploy status
```

首次激活成功后，运行 `sudo systemctl enable opsdesk.service`，让工作台随主机启动。用 `sudo python3 -m triage.deploy status --require-ready` 核对所选槽位、实际运行版本、团队模式和持久化目录。`boot.enabled` 表示已设置持久开机启动，`readiness.status` 表示当前运行状态。切换未完成、版本不符或健康检查失败时，带 `--require-ready` 的命令会返回非零退出码。单独的 `status` 可用于查看详情。

升级、回切或备份进行中仍可运行 `status`。输出为 `deployment_in_progress` 时，`observed_readiness` 显示当前观测，待操作退出后再核对就绪状态。如果部署锁已释放且还有未完成的记录，`next_action` 会显示 `recover`。此时可按切换记录执行恢复，再检查运行版本。

新版通过本机 `/readyz` 核对后台队列。首次轮询未完成、队列停止或领取任务失败时，返回 `503`，并在「实时监控 → 工作台运行状态」提示原因。处理槽位已满时，后台轮询仍可就绪，积压情况从运行状态查看。旧版回切继续使用 `/healthz`，部署状态会注明实际用的是哪个检查。

暂存因安装中断而失败时，等后台安装退出，再用同一发布包和 SHA-256 重跑 `stage`。部署工具会重建可确认属于本包的未完成槽位。现役、回切及来源未确认的目录需要保留核对。

暂存发布包后，也可以先用相同的服务账号和环境文件检查配置。下例使用 `stage` 返回的槽位。输出会区别必验数据源缺项、其他接收器或辅助来源的问题，并检查填写的用户组是否拥有相应的目录权限。

```bash
release_dir='/opt/opsdesk/releases/<stage 返回的 slot>'
sudo systemd-run --wait --pipe --quiet --uid=opsdesk --working-directory="$release_dir" \
  --property=EnvironmentFile=/etc/opsdesk/opsdesk.env \
  --setenv=TRIAGE_DB=/var/lib/opsdesk/incidents.sqlite3 \
  --setenv=TRIAGE_CATALOG_ENROLLMENTS=/var/lib/opsdesk/enrollments.sqlite3 \
  "$release_dir/.venv/bin/python" -m triage.deploy_preflight \
  --catalog /etc/opsdesk/catalog.json --service '<完整服务 ID>' --group '<值班账号所属组>'
```

可重复指定 `--service` 和 `--group`。该命令读取当前配置，报告受影响的目标和环境变量名。退出码 0 表示可以进行在线预检，1 表示仍有本地配置缺项，2 表示输入文件无法读取或校验。实际令牌和用户组、告警投递、只读取证由上线后的在线预检核对。

升级采用同样的暂存和激活步骤。暂存准备独立的 Python 环境，当前服务继续运行。激活期间会短暂停止服务，在同一次停机窗口备份事件库和登记库。候选版本启动后台任务前会检查团队目录、数据库路径和身份配置。启动后的健康检查再核对版本、团队模式和运行目录。失败时尝试回切上一槽位，保留候选版本已经提交的数据。若切换命令被直接中断，用 `recover` 读取未完成的切换记录并恢复。两个版本须使用同一受管理存储协议。历史发布包可继续按手工部署与隔离回滚演练流程处理。

在团队维护窗口，可用以下检查核对升级前后的值班连续性。建议从隔离环境先核对同一套流程，再保存实际试用记录。

| 维护前记录 | 新版本就绪后核对 |
| --- | --- |
| 运行槽位和版本 | `sudo python3 -m triage.deploy status --require-ready` 核对候选版本和前一槽位。保留激活时返回的备份清单和校验值。 |
| 正在调查的事件编号和最后一条已保存证据 | 同一事件出现服务停止记录，并从保存点继续。由尚未支持主动归还租约的版本升级时，等旧租约到期后再检查。 |
| 正在复测的事件编号、窗口和已保存样本数 | 重启后仍使用原事件和原复测窗，先前已经保存的读数可继续查看。 |
| 已暂停或接管的事件和当前负责人 | 这些事件保持原来的人工控制状态和负责人，值班员可按需继续。 |

日常也可在维护窗口运行 `sudo python3 -m triage.deploy backup`。命令暂停工作台，在同一次停机窗口生成事件库和已有登记库的快照，然后恢复原来的运行状态。若工作台原本已停止，备份结束后保持停止。备份成功时记录的 `backup` 是下方 `--receipt` 使用的路径。命令中断后执行 `recover` 恢复服务。将备份目录及清单一并归档，团队目录和凭据继续使用各自的备份方式。

在归档主机或恢复前，运行 `python -m triage.deploy verify-backup --receipt '<备份目录>/backup.json'`。命令直接核对清单、各库的 SHA-256 和 SQLite 完整性，并列出事件、调查、审计及服务登记记录数量。报告区分备份时没有该库、旧清单未列出该库、应有文件缺失和校验失败。所有已列出的库通过时退出码为 0；清单有误、没有快照或任一文件未通过时返回 1。此检查无需管理员权限，也无需停止服务。

在部署主机上运行 `sudo python3 -m triage.deploy backups --limit 10`，按时间查看受管理的备份，找到交接或恢复所需的 `receipt`。清单会列出备份来源槽位、生成时间、快照是否存在及文件大小，并标明清单缺失或覆盖不明的记录。正在备份时，`operation_running` 表示维护操作仍在进行。清单中的 `files_present` 表示文件齐全，归档和恢复前用上面的 `verify-backup` 核对摘要与数据库完整性。

```bash
sudo python3 -m triage.deploy rollback
sudo python3 -m triage.deploy recover
sudo python3 -m triage.deploy restore-backup --receipt '<切换记录里的 backup 路径>' --into /var/lib/opsdesk-recovery-copy
```

回切仍使用当前持久化数据库。恢复备份则创建一套经过摘要校验的独立副本，供管理员在隔离环境核对。正式使用副本前，为服务账号授予相应权限，并核对目录配置、告警投递范围及备份之后新增的事件。应用就绪后，再通过团队 HTTPS 入口执行接入预检，核对身份认证、告警归属和复测指标。

```powershell
python -m triage.release pack --version 2026.12.06-rc1 --frontend D:\OpsDeskBuild\dist --out D:\OpsDeskReleases\opsdesk-rc1.zip
python -m triage.release verify --package D:\OpsDeskReleases\opsdesk-rc1.zip
python -m triage.release rehearse --previous D:\OpsDeskReleases\opsdesk-current.zip --candidate D:\OpsDeskReleases\opsdesk-rc1.zip --snapshot $opsDeskSnapshot --sha256 $opsDeskBackup.sha256 --catalog D:\OpsDeskRecovery\catalog.json --event <已完成调查及复测的团队事件编号>
```

在目标 Linux 平台的构建虚拟环境打包时，给 `triage.release pack` 加上 `--wheelhouse /path/to/linux-wheels`。打包会检查每项锁定依赖都有与该构建环境兼容的 wheel，并把它们一起写入校验清单。

如果被验收的事件属于通过网页登记的服务，给演练命令附加 `--enrollment-snapshot $enrollmentSnapshot --enrollment-sha256 $enrollmentBackup.sha256`。演练会在隔离目录还原登记记录，再核对候选版本和回滚后的事件访问权限及调查证据。

演练从只读快照恢复到临时副本，依次加载旧版、候选版和旧版。验证每版页面接口忠实返回已保存的调查和复测证据，并用数据库中原证据的校验值比较三次结果。验证会拒绝无权限的身份，并在候选版的副本新增一条事件，确认回滚后仍能读取。演练不启动告警队列和取证工作进程。两版依赖不同时，可分别用 `--previous-python` 和 `--candidate-python` 指定装好各自锁定依赖的 Python。运行正式环境前，仍须使用实际团队发布通道验收身份服务、监控连接及告警接收。

启用 `event_operators` 或 `min_traffic_ratio` 后，回滚目标需要支持相同的目录字段。请用拟上线的目录执行回滚演练，核对回切后的访问限制和复测条件。

团队调查每批证据先持久化，再发送到实时页面。工作进程异常中止后，可在租约过期时从已保存的步骤继续。已经写入的复测结果按原编号重新关联到事件并沿用原采样窗口。事件轨迹保存在团队数据库中，可用于后续交班和复盘。

已有调查报告时，在「事件详情 → 证据与建议」选择「沿用证据补查」，可以选填下一步优先核查的方向。补查保留原服务、基线、故障窗和已取得的读数，Agent 会从当前证据出发选择尚未执行的查询。对于先前缺测或失败的查询，使用该证据旁的「重试此项」。补查可暂停、接管或接续，结束补查可返回上一轮报告。补查产生新证据时会归档旧报告，处置和关单依据更新后的报告重新复测。

团队知识库按服务目录中的完整服务 ID 隔离。已获服务访问权的值班人员可检索，且须在该服务的 `knowledge_editors` 组中才可新增、批量导入、修改或停用手册。版本未变且启用的手册可被当前调查引用，停用后的历史引用保留。可由公司目录管理员在对应服务上配置 `knowledge_model_context`，授权将脱敏后的手册摘要交给已配置的模型用于查询规划。此项默认关闭。

检索会过滤问句中的通用客套和询问词，并优先匹配具体告警名和指标别名。检索结果只显示命中的手册。问句缺少故障线索时，调查仍可从基础监控开始。同一服务停用团队手册后，对应的公开手册可重新命中。检索验收分别报告正式记录和合成样本的成绩。

团队历史经验来自人工确认。事件使用有效策略复测达标并关闭后，服务的 `knowledge_editors` 可在「处置及复测 → 事件经验」记录故障现象、适用条件和实际处置，再点击「确认并启用」。经验关联原事件、调查报告、达标复测、确认人和时间。未关闭或缺少达标复测的事件不能确认。

同一服务范围的新调查会按症状匹配已确认经验，在「证据与建议 → 相似已确认事件」打开原事件。经验可指引下一步查哪些信号，报告引用的实测证据仍取自本次调查。撤回或服务目录版本变更后，旧经验停止参与匹配，保留历史记录。若希望让批准的模型看到脱敏后的症状、条件和处置摘要，可单独在服务上设置 `experience_model_context: true`。此项默认关闭。

用于验收检索的标注文件使用 `{"cases":[...]}` 格式。每条包含 `id`、`service_id`、`question` 和 `origin`，以及 `expected_ids`、`forbidden_ids` 或 `expect_only_public`。真实复盘查询标为 `recorded`，演练和测试数据标为 `fixture`。手册编号可从检索结果取得。

```powershell
python -m triage.knowledge_eval --dataset labels.json --catalog company-services.json --db incidents-backup.sqlite3
```

该命令只读 SQLite 和服务目录，输出前五命中率、跨范围误命中和样本数。达到 60 条真实正例、90% 命中率且无隔离违例时返回 0；标准未达返回 1，样本不足或输入无效返回 2。

```powershell
# 在已取得公司 API 访问令牌的终端设置 TRIAGE_ACCESS_TOKEN
.\start.cmd ask --server https://triage.example.com --service orders/prod/cluster-a/commerce --no-model
.\start.cmd ask --server https://triage.example.com --resume-run <未完成调查编号>
.\start.cmd ask --server https://triage.example.com --verify-run <调查编号> --changed-at <带时区的处置完成时间>
```

团队终端内可用 `/service <服务编号或别名>` 切换目标。服务端检查访问令牌、服务范围和每次工具执行权限。查询审计记录在服务端 SQLite 的 `tool_audit` 表。目录中的依赖关系供配置登记，跨服务调查通过切换到另一受权范围发起。

必验指标及样本量在调查时存为恢复条件。处置后运行 `/verify`，各必验项有足够样本且达标才判定恢复，缺数据时给出待核实项。真实事故回放独立运行，不会写入平时的值班监控列表。

团队目录中可用 `recovery_profile` 选择恢复策略。HTTP 接口填 `http`，必验 HTTP 错误率或成功率、P95 和请求速率。模型推理填 `inference`，必验首字延迟 P95 和引擎排队 P95；网关已采集 HTTP 指标时可继续加验。两类策略的 P95 使用对应直方图样本，至少 20 个，服务可配置更高门槛。通用服务和旧目录仍使用 `custom`。在「服务目录 → 恢复标准」可查看当前策略、阈值和样本来源。

实例可用性策略填 `availability`。将 `probe_ok` 与 `probe_samples` 配成外部探测验收项，将 `scrape` 与 `scrape_samples` 配成抓取验收项。外部探测和抓取使用不同目标时，通过 `metric_targets` 和 `metric_probes` 分别绑定；指标和自己的样本量沿用同一目标。可以追加副本或重启验收项。两类必验读数各自满足基线、阈值和最低样本要求，事件才可确认恢复。

为 Prometheus 生成的 `availability` 接入配置，默认在 `scrape` 验收项启用 `per_instance: true`。已有目录可在该项开启后重新调查。系统按 `instance` 比较三个窗口的抓取成功率和样本量。故障实例从复测结果消失时，显示「待核实」并保留该实例；有足够样本且抓取成功率仍超限时，显示「仍异常」。可以在「处置及复测」补采当前窗口的缺测项。Zabbix 和 CloudWatch 原生目标继续按各自绑定的主机和指标核对。

在 `http_502` 验收项中设 `per_instance: true`，同时使用 `http_samples`，即可对同一个 Prometheus 目标逐实例验收。每台实例使用自己的基线、故障窗和复测窗，最低样本量同样适用于单台实例。纳入三个窗口内有 HTTP 请求或 502 读数的实例。任一实例超限时为「仍异常」，实例消失、变更后新出现且缺少历史数据、样本不足或实例覆盖不全时为「待核实」。复测页和 Grafana 可查看各实例结果。配置调整后需用新策略重新调查，并保留原事件的历史证据。

使用 `http_samples` 的 HTTP 请求速率或状态码验收项，可设 `min_traffic_ratio` 要求复测达到正常基线的一定流量。试点样例的订单服务使用 `0.8`，基线 1,000 个请求时，复测至少需要 800 个，同时满足配置的绝对最低样本量。逐实例规则对每台机器分别计算。即使整个服务还有 1,000 个请求，基线有 400 个请求的实例若只收到 40 个，也显示「恢复待核实」。达到绝对最低样本量且错误率已超限时，仍保留明确的异常结果。网页、终端和 Grafana 都可查看复测流量及门槛。未设置该字段的策略沿用原有的样本量条件。

复测前会核对原调查是否保存了完整的必验条件。关闭事件时再次核对已保存的复测证据，检查是否覆盖处置后完整窗口，以及各必验项的基线、阈值和样本量。缺少任何必验项时，即使事件曾保存为「已恢复」，也须补齐复测才可关闭。

在事件的「证据与建议 → 处置计划」查看首要动作、所引用的现场读数、执行前核对项，以及效果不足时的下一步。模型只能选择与该服务和时段的证据相符的动作，工作台会单独列出同窗的缓存或发布线索。计划下方提前展示每个必验项的实际阈值、最低样本数和基线状态，使用的是复测时同一套条件。处理完成后，点「前往处置及复测」记录完成时间。

事件「证据与建议」中的「故障方向复核」把用户侧影响和待查原因分别呈现。首字变慢时，Agent 分别核对入口请求量、网关排队、引擎排队、Prefill 和出字间隔。出字间隔未恶化只缩小出字阶段的判断，入口负载仍由入口指标评价。HTTP 请求和这些推理阶段的 P95 需要同一服务、同一基线和故障时段的样本数。任一窗口少于 20 个样本时保持待核实。服务复测继续按目录配置的必验指标、阈值和最低样本数执行。

当模型选择下一步查询时，工作台检查目标、查询选项和引用证据，生成对应的取证说明。取证及复测返回值也核对服务、探针、时间窗和数值。未通过校验的模型建议会回退到规则；HTTP 错误率或首字延迟等影响指标只能说明现象，不能独立决定先处置哪一层。

```powershell
.\start.cmd eval-incident examples\h100-pilot-replay.json
```

该回放使用公开 H100 事故窗口，验证引擎排队 P95 超限和缺指标两种结果。回放可加 `--remote`，使用已配置的公司模型选择查询。

### 批量试点验收

服务目录可通过 `replay_exporters` 授权试点样本导出人员。已有处置记录和完整复测的事件，在「处置及复测 → 试点验收」可以采集回放样本。样本覆盖所选探针组及本服务的必验指标，沿用已调查的查询范围与三个窗口。采集会重新查询指标，分别保留缺测、拒绝和超时状态。已有复测结果和事件状态不受采集影响。

填写匿名样本编号、脱敏问题和人工核定的故障层及复测结果。导出只保留数值、相对时序、匿名范围、匿名实例和验收规则。原事件编号、人员、认证信息、实际标签值和处置备注留在内部事件。导出者和样本编号写入事件操作记录。下载的清单与回放文件放同一目录。验收命令的 `--dataset` 可指定一份清单，也可指定目录，一次读取其中所有样本清单。

```powershell
python -m triage.pilot_acceptance --dataset examples\pilot-acceptance.json --out .local\pilot-acceptance-report.json
```

清单中的每个案例用 `replay` 指向同目录下按上述格式保存的脱敏指标窗口，另填案例 `id`、原事故 `incident_id`、来源 `origin` 和预期故障层 `expected_layers`。企业历史事故填 `recorded`，公开实测实验填 `public_experiment`，合成对照填 `fixture`。团队导出会写入回放文件的 `source`，与清单事故编号对应。已脱敏的企业归档手工录入时，在回放文件中填写 `source: recorded:<匿名事故编号>`，由试点人员核对来源。企业历史事故计入 60 起门槛，同一次事故和重复窗口不会重复计数。故障层填分类编号，例如 `inference` 或 `prefill`；留空列表代表证据不足时应不指定首要层，省略字段代表该案只验其他项目。可加 `counterexample` 指定须在后续一轮纠正判断的 `layer` 和 `probe`。

成绩单逐案保留基线、故障、复测的证据和每轮假设变化，并计算真实事故定位准确率、反证更新率、错误引用和误报恢复。设置 `read_outcomes` 可标注每个窗口中的缺测、拒绝、超时或读取失败。用 `instances_502` 提供 502 实例读数，用 `scrape_instances` 提供三个窗口的逐实例抓取指标、样本量和读取状态。回放只读这些脱敏文件并使用临时数据库。加 `--remote` 才会调用批准的模型接口，企业样本须按内部规则脱敏并获准用于模型评测。

恢复验收的 30 起最小样本量来自企业事故的原始未恢复或证据不足结果。公开实验、演练原始结果和自动生成的缺测变体另列数量。任一来源出现误报已恢复，恢复验收判失败。

用 `--remote` 时，同一组窗口会分别跑模型模式和纯规则模式，每案记录模型是否选查成功、哪些查询实际取证、哪条证据进入最终判断，以及两个模式各自的结果。整体故障层准确率仍按所有可定位的企业事故计算。模型选查的验收同样使用全部有明确故障层标注的企业事故作为分母，只有故障层判断正确且其支持证据包含模型选查的实际读数，才计入模型达标分子，目标是 85%。企业事故的反证验收也单独统计，至少 90% 要能追溯到模型选查的反证查询，并在相应轮次修正判断或降低确定性。规则降级的正确结果计入整体成绩，仍可在纯规则对照中看到它的价值。公开数据和演练可以验证选查、取证与反证的记录链路，企业门槛使用录入并核对过来源的真实事故。

值班人员核对报告后，可以在该案的 `review` 登记报告的 `report_sha256`、审核人 `reviewer` 和能否据此行动 `actionable`。按同一案测出人工和 OpsDesk 的首条证据耗时、重复查询数后，填入 `paired` 的 `measurement_ref`、`manual_first_evidence_seconds`、`opsdesk_first_evidence_seconds`、`manual_repeat_queries`、`opsdesk_repeat_queries`。程序仅统计与当前报告匹配的审核记录，耗时对比使用这组实际测量，不采用回放执行耗时。

命令退出码 0 表示本批通过，1 表示至少一个验收项失败，2 表示样本不足或输入有误。随项目附带的两个样本用于验证验收链路，企业事故与人工对照需要由试点采集。

### 试点运行延迟

从实际采集 OpsDesk `/metrics` 的 Prometheus 读取两周试点窗口。下例的地址、`job`、`instance` 和采集周期需要对应实际部署。试点范围内有多个副本时，为每个副本重复指定 `--instance`，事件快照应来自这些副本共用的事件库。使用启用覆盖率记录后的完整窗口，窗口结束后生成快照并保存备份命令输出。成绩单只输出汇总和快照校验值，快照应按原事件库的权限保管。

```powershell
$pilotStart = Read-Host '实际试点开始时间，含时区，例如 2026-12-07T09:00:00+08:00'
$pilotEnd = Read-Host '实际试点结束时间，含时区，例如 2026-12-21T09:00:00+08:00'
python -m triage.maintenance backup --db .local\incidents.sqlite3 --out .local\pilot-events.sqlite3 | Set-Content -Encoding utf8 .local\pilot-events-backup.json
python -m triage.pilot_slo --prometheus http://127.0.0.1:9098 --job inference-triage --instance 127.0.0.1:9418 --scrape-seconds 5 --start $pilotStart --end $pilotEnd --event-backup .local\pilot-events-backup.json --out .local\pilot-latency.json
```

成绩单核对告警确认 2 秒、首条可用证据 30 秒、前台网页呈现 3 秒，每项目标要求至少 95% 的观测值在时限内。用原始抓取值计算累计直方图在对应边界的增量，计数归入观测到该增量的抓取时点，边界精度取决于采集周期。抓取失败、间隔超过采集周期 1.5 倍、缺序列和计数回退均会记录原因。

`latency.first_evidence` 测量成功取得首条可用指标的调查。`first_evidence_coverage` 对窗口内真正进入调查的事件逐笔核对，从告警入库或手动提交开始计时，包含后来才人工归属的告警。分别统计准时、迟到、截止时仍缺失以及窗口结束时尚未到期的调查。覆盖率使用已到期调查作分母，目标为至少 95% 在 30 秒内取得证据，包含权限、数据源、暂停等导致的缺失，是更广的运营验收口径。仍在等待归属或启动的事件由告警归属指标单独评价。超出已覆盖的记录窗口、历史事件缺少计时点或没有提供窗口后的快照时，覆盖率显示数据不足。备份报告的路径应指向相应快照，程序会核对 SHA-256。

`ui_evidence_coverage` 核对浏览器打开前台「调查进度」时提交的新证据。浏览器每 2 秒续报观看状态，切换标签或离开页面时结束观看，连接突然中断时登记最多保留 6 秒。同一条证据即使有多人查看也只计一次，以首条有效呈现确认为准。已到期样本至少 95% 需要在写入后 3 秒内收到确认。单列迟到、缺失和未到期的数量。回执耗时包括返回服务器的网络时间。该项需要用新版网页实际跟进试点事件采集，历史页面和未打开调查进度时的证据不进入这项覆盖率。

每项默认至少 20 个观测，可用 `--min-samples` 调整。退出码 0 表示三项延迟和两项覆盖率都达标，1 表示至少一项未达标，2 表示数据不足或输入有误。

报告中首条证据耗时覆盖成功取到首条证据的事件，网页呈现耗时覆盖前台收到的呈现回执。结合独立的未取证事件数及报告中的取证写入量复核覆盖情况，企业试点验收还需核对告警去重、真实事故判断和恢复判定。

### 汇总企业试点验收

在试点目录保存 `pilot-readiness.json`。以下结构中的日期、服务标识、模型名、Prometheus 标签和文件摘要填入同一轮试点的实际值。服务范围版本使用预检报告每个服务的 `scope_revision`。文件路径相对于清单目录，SHA-256 可用 `(Get-FileHash <文件>).Hash.ToLowerInvariant()` 取得。报告可随试点逐步补齐。

```json
{
  "name": "commerce-pilot",
  "environment": "company",
  "start": "2026-12-07T09:00:00+08:00",
  "end": "2026-12-21T09:00:00+08:00",
  "services": {
    "orders/prod/east/commerce": "<订单服务范围版本>",
    "payments/prod/east/commerce": "<支付服务范围版本>",
    "inventory/prod/east/commerce": "<库存服务范围版本>"
  },
  "model": "<公司批准的模型名>",
  "prometheus_job": "opsdesk",
  "prometheus_instances": ["opsdesk:9419"],
  "candidate": {"path": "opsdesk-candidate.zip", "sha256": "<候选包 SHA-256>"},
  "submitted_by": "<汇总负责人>",
  "reports": {
    "preflight": {"path": "preflight.json", "sha256": "<报告 SHA-256>"},
    "latency": {"path": "latency.json", "sha256": "<报告 SHA-256>"}
  },
  "reviews": {
    "permissions": {
      "by": "<复核人>",
      "outcome": "passed",
      "evidence": {"path": "permissions-review.json", "sha256": "<证据 SHA-256>"}
    }
  }
}
```

```powershell
python -m triage.pilot_readiness --manifest .\pilot-readiness.json --out .\readiness-report.json
```

在 `reports` 挂入 `preflight`、`routing`、`knowledge`、`replay`、`latency` 和 `rollback` 的原始 JSON 报告。预检启用 `--live-alert-only`，应覆盖同一候选版本和服务范围。运行延迟的取样窗口及 Prometheus 副本须与试点一致。回放须使用公司批准的模型，回滚报告须包含候选包摘要。缺少内置版本或时间字段的报告由汇总负责人核实归属后附入清单。

在 `reviews` 附上原生告警去重与鉴权（`alert_delivery`）、企业权限与审计（`permissions`）、人工接管步骤（`operator_controls`）、模型异常降级（`model_failures`）以及并发和备份恢复（`durability`）的人工复核证据。命令分别显示 `passed`、`failed`、`insufficient`、`missing`、`unverified` 或 `reviewed`。只有两周试点结束、3–5 个服务的各项报告通过、人工证据齐全且声明为企业环境时才返回 `ready_for_signoff`。该状态供负责人核对报告来源并决定上线。本地联调填写 `"environment": "lab"`。

复测用原调查的窗口长度和目标。系统会检查采样量、比较首字 P95 与模型选择的阶段指标，并保留各指标的实测值与容差。流量样本不足或指标缺失时，终端显示「恢复待核实」。

终端面板显示当前阶段、耗时、取证次数和逐步返回的指标。生成处置计划后也可点「复测恢复」。[Grafana 实时面板](http://127.0.0.1:3300/d/triage-live) 同步显示近期调查与复测阶段、网关等待和在途请求，以及最近一次复测的指标对照。网页按 Prometheus 的 5 秒采集周期更新。已经启动旧版观测服务时，执行 `.\observability\start.ps1 -ReloadTriageExporter` 载入流程指标。新增网关计数由新版网关提供。

优先排查顺序综合 P95 的升幅和流量占比。区间两端对应统计窗口的边界，实际异常可能从窗口中的任一时刻开始。只有一个抓取实例时会说明无法对比副本；样本不足的实例和分段会标注出来。

同一会话追问「继续查」或「哪个实例」会沿用上一轮的取证时点。需要查当前最新窗口时问「刷新数据」，也可以用 `--at 2026-12-05T14:51:55+08:00` 回看这个时点结束的历史窗口。

```powershell
.\start.cmd ask "为什么首字变慢" --window 5m
.\start.cmd ask --prometheus https://prometheus.example.com --job vllm
```

也可通过 `TRIAGE_PROMETHEUS_URL` 设置长期使用的地址，受保护的实例可用 `TRIAGE_PROMETHEUS_TOKEN` 提供 Bearer Token。终端只执行内置的只读查询。需要在脚本里接收逐行结果时，传入单条问题或加 `--plain`。用户自备的历史文件可通过 `--snapshot` 导入。启动工作台时默认过滤带 `triage_environment=lab` 的测试来源，专项验证可用 `--job` 明确选择服务。

默认模型是本机 **Qwen2.5-3B-Instruct（Q4_K_M）**。已有本机监控服务时会复用该模型，其他情况下会话临时启动 llama.cpp。文件路径可用 `TRIAGE_LLAMA_SERVER` 和 `TRIAGE_MODEL_FILE` 设置。使用 `ask --remote` 时，调查问题和工具返回的证据会交给你配置的模型接口。 [Qwen 模型资料](https://huggingface.co/Qwen/Qwen2.5-3B-Instruct-GGUF)

本机验证时，在一个终端运行 `.\start.cmd monitor`，让 Prometheus 抓取 `127.0.0.1:9422/metrics`。观测来自发给 `http://127.0.0.1:9422/v1/chat/completions` 的真实流式请求。Prometheus 配置模板已包含该抓取目标。对自己的推理服务，选其现有 Prometheus 地址和 job 即可。

## 用两个真实推理进程验证副本定位

将 [Qwen2.5-0.5B-Instruct Q4_K_M](https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct-GGUF/blob/main/qwen2.5-0.5b-instruct-q4_k_m.gguf) 放在 `.local/models/qwen2.5-0.5b-instruct-q4_k_m.gguf`，或用 `replicas --weights 路径` 指定文件。使用上文的 llama.cpp 运行时。在单独的终端启动两个推理进程，显存紧张时可试 `replicas --device none` 使用 CPU。

```powershell
.\start.cmd replicas
```

启动 Prometheus 和 Grafana 后，从另一个 PowerShell 运行下面的命令。先各发送一条预热请求，再让两台副本接收同样节奏的基础请求，只有目标副本接收额外并发。模拟客户端记录每条请求的开始时间、结束时间和首字延迟，Prometheus 单独抓取两个副本的实际推理指标。

```powershell
.\observability\start.ps1
.\start.cmd replica-load --target replica-b --output .local/replica-demo
$run = Get-Content .local/replica-demo/summary.json | ConvertFrom-Json
$at = ([DateTimeOffset]$run.at).ToString('o')
.\start.cmd ask --job qwen-live-replicas --window "$($run.window_seconds)s" --at $at '哪个实例拖慢了首字？请列出异常时段、排队和 Prefill 的证据。'
```

终端模型在两个等长窗口内比较副本，继续查有变化的实例并列出分段证据。`requests.jsonl` 可用于对照客户端观测，`summary.json` 记录实际进程号和窗口边界。两个推理进程共享本机硬件，因此也要检查另一台的延迟是否随之变化。网关记录接到请求到允许转发的等待时间。llama.cpp 提供实际引擎队列深度和有等待的探测次数，vLLM 可查询引擎等待时间。 [llama.cpp 指标](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md#metrics) · [vLLM 指标](https://docs.vllm.ai/en/latest/usage/metrics/)

## 一键回归实时故障

```powershell
.\start.cmd eval-live
```

默认用 CPU 启动两个真实 Qwen 推理进程，复用本机健康的诊断模型，或单独启动 Qwen2.5-3B。命令启动独立的回归网关和 Prometheus，使用与实时终端相同的诊断工具。原有副本、抓取文件和 Grafana 数据源继续正常工作。可用 `--weights`、`--device Vulkan0` 和 `--prometheus-bin` 指定运行环境。

终端依次验证单台排队、单台掉线、TTFT 指标缺失、两台同时变慢、Prometheus 抓取断联和模型调用失败。抓取断联使用回归环境里的真实连接失败，模型故障使用独立的本机 HTTP 503 服务。额外校验会对照真实证据，分别篡改实例、起止时间和数值，确认这些报告被拒绝。最后向两台各发一条推理请求，并核对副本及采集规则均已恢复，再关闭临时服务。任一场景、结论校验或恢复检查失败时返回退出码 `1`。

每次回归的 `.local/live-regression` 时间戳目录包含 `summary.json`，各场景保存请求日志、终端取证记录以及含 PromQL 的 `evidence.json`。恢复记录在 `recovery/evidence.json`。使用 `--output` 可以更换证据父目录。Grafana 继续展示实时数据。

## 从终端跑一条事故

```powershell
.\start.cmd cases
.\start.cmd run network
.\start.cmd run unknown
.\start.cmd eval
```

`network` 是「跨机柜 KV 交接抖动」。终端会依次打印工具轨迹和引用证据。Prefill 排队变化小，KV 传输和重传都上升，复核员再用 `E:cross_rack` 里的链路记录核验结论。`unknown` 缺少分阶段指标，流程返回补采建议。

复制输出底部的运行编号，复查或写入人工确认记录。

```powershell
$runId = '粘贴运行编号'
.\start.cmd show $runId
.\start.cmd approve $runId --note "已复核两机柜上联记录"
.\start.cmd memory --case network
```

重跑同一案例时，会显示上次人工确认的记录。需要给其他脚本使用时，给 `run` 或 `show` 加 `--json`。macOS、Linux 或已有 Python 虚拟环境时，可用 `python -m triage` 执行同样的子命令。

## Grafana OSS 面板

在 PowerShell 运行 `.\observability\start.ps1`，打开 [推理实例 · 实时监控](http://127.0.0.1:3300/d/triage-live)。任务和实例下拉框根据 Prometheus 的标签生成。选择观测时间和目标后，可以按实例查看首字延迟、网关排队、原生引擎队列、请求失败率、Prefill、后端健康和抓取状态。启动脚本读取项目 `.local/vendor` 里的 Windows 独立运行包，也可用 `-GrafanaHome` 和 `-PrometheusHome` 指向自己解压的目录。 [Grafana OSS 下载](https://grafana.com/grafana/download?edition=oss&platform=windows) · [Prometheus 下载](https://prometheus.io/download/)

Prometheus 每 5 秒抓取推理指标，并为终端和 Grafana 提供同一数据源。面板和数据源配置在 [observability](observability/)，本机面板以 Viewer 方式访问。 [Grafana 数据源和面板配置文档](https://grafana.com/docs/grafana/latest/administration/provisioning/)

## 技术栈和源码

| 岗位能力 | 项目实现 |
| --- | --- |
| Python 后端 | FastAPI 提供快照导入、诊断、记忆和评测接口，Pydantic 校验输入。 |
| LangChain 与 Function Calling | LangChain 的 StructuredTool 定义工具和参数。大模型通过 `bind_tools` 选择检查，本机执行白名单中的只读函数。 |
| 规划与角色协作 | LangGraph 串起规划员、取证员和复核员。复核缺证据时走条件分支补查。可从轨迹看到状态如何传递。 |
| RAG | 用 BM25 检索本地排障手册。把检索到的手册作为引用，并用其处置段落生成建议。 |
| 记忆 | SQLite 存运行结果和人工确认。查询只召回已确认的同一案例或同一份快照。 |
| 评测 | 回放正常、监控缺失及只剩指标缺发布日志的案例，检查根因是否正确和引用是否可追溯。 |

从 [triage/conversation.py](triage/conversation.py) 看自由提问的 LangGraph 循环，模型返回 Function Calling 后，后端校验工具名与参数，再通过 ToolMessage 送回实际结果。[triage/tools.py](triage/tools.py) 定义只读工具，[triage/review.py](triage/review.py) 校验案例证据。固定案例和评测继续使用 [triage/agent.py](triage/agent.py)。 [LangGraph Graph API](https://docs.langchain.com/oss/python/langgraph/graph-api) · [LangChain 模型和工具调用](https://docs.langchain.com/oss/python/langchain/models)

## 导入监控快照

复制 [监控快照模板](examples/snapshot.json)，填同一服务的正常窗口和异常窗口，再运行 `.\start.cmd run --snapshot .\examples\snapshot.json`。指标名使用下面的字段，当前值和基线值分别放在 `current` 和 `baseline`。百分比用 0–100。以 vLLM 为数据源时，先把秒换算成毫秒，比较同一个分位数。 [vLLM 推理指标](https://docs.vllm.ai/en/latest/design/metrics/)

| 字段 | 指标和单位 |
| --- | --- |
| `ttft` / `itl` | 首字延迟 / 出字间隔，毫秒 |
| `prefill_queue` / `prefill_gpu` / `input_tokens` | P 池排队毫秒 / GPU 利用率百分比 / 输入 token 数 |
| `prefix_hit` / `decode_kv` / `preemptions` | 前缀缓存命中率 / Decode KV 占用百分比 / 每分钟抢占次数 |
| `transfer` / `retransmits` | KV 传输毫秒 / 每分钟重传次数 |

`events` 里可填写独立查到的记录，字段包括 `p_busy`、`template_change`、`cross_rack` 和 `d_kv_pressure`。有指标却没有对应排障记录时，报告会列出待查线索。项目内的阈值用于样例回放，应用到自己的服务前要用业务基线重新校准。

## 运行与大模型模式

Windows 在 PowerShell 里调用 `.\start.cmd`。已有虚拟环境时也可以直接运行下面的命令。开发环境使用 Python 3.12。

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -X utf8 -m triage run network
```

使用支持工具调用的 OpenAI 兼容模型时，在运行终端的环境中设置 `TRIAGE_MODEL` 和 `TRIAGE_API_KEY`，自定义网关另设 `TRIAGE_BASE_URL`。运行 `.\start.cmd run network --mode model`。模型读取调查问题和当前指标，返回要执行的工具。模型调用失败会在轨迹中显示并由规则继续调查。

需要 API 或 Prometheus 指标端点时启动服务，再打开 [接口文档](http://127.0.0.1:9418/docs)。

```powershell
.\start.cmd serve
```

目前发布的是试用候选版本。生产部署、真实事故和团队值班流程请按[首个真实团队的验收](#首个真实团队的验收)核对。处置建议由值班员复核执行。
