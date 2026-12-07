"""Monitoring protocols supported by the local OpsDesk workbench."""

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from ipaddress import ip_address
from threading import Lock
from urllib.parse import urlsplit

import httpx
from cryptography.fernet import Fernet, InvalidToken
from pydantic import BaseModel, Field, model_validator

from .prometheus import DEFAULT_URL, LivePrometheus

ALERTS = {
    "grafana": ("Grafana Alerting", "自建监控", "native", "联系人 → Webhook。认证选 Bearer，用 Custom Test 附上服务标签。"),
    "alertmanager": ("Prometheus Alertmanager", "自建监控", "native", "通知接收器 → webhook_configs，启用恢复通知。"),
    "vmalert": ("VictoriaMetrics / vmalert", "自建监控", "native", "由 vmalert 发往 Alertmanager，再用 Webhook 转发。"),
    "nightingale": ("夜莺 Nightingale", "自建监控", "template", "通知媒介 → HTTP 回调，按下面模板设置请求体。"),
    "zabbix": ("Zabbix", "主机监控", "template", "Webhook 媒介类型 → 告警动作，按下面模板发送事件和恢复。"),
    "icinga": ("Icinga", "主机监控", "template", "在现有通知命令或转发器中映射事件字段。"),
    "checkmk": ("Checkmk", "主机监控", "template", "通过自定义通知或告警转发器发送。"),
    "nagios": ("Nagios", "主机监控", "template", "通过自定义通知或告警转发器发送。"),
    "elastic": ("Elastic / Kibana", "日志与应用", "template", "Webhook Connector → Rule Action，使用自定义 JSON。"),
    "opensearch": ("OpenSearch", "日志与应用", "template", "Notifications → Custom Webhook，映射 Alerting 内容。"),
    "skywalking": ("Apache SkyWalking", "日志与应用", "template", "告警通知经转发器转换为统一事件。"),
    "sentry": ("Sentry", "日志与应用", "template", "事件 Webhook 经转发器转换为统一事件。"),
    "datadog": ("Datadog", "日志与应用", "template", "在 Webhooks Integration 中用自定义 Payload；无法添加认证头时用转发器。"),
    "newrelic": ("New Relic", "日志与应用", "template", "Workflow → Webhook destination，映射事件字段。"),
    "dynatrace": ("Dynatrace", "日志与应用", "template", "通知或工作流 Webhook 映射问题与恢复事件。"),
    "pagerduty": ("PagerDuty", "值班通知", "template", "使用 V3 Webhook 经转发器映射事件字段和认证。"),
    "aws": ("AWS CloudWatch", "云监控", "native", "使用 EventBridge 的 CloudWatch Alarm State Change，通过 API Destination 或现有转发器投递。"),
    "azure": ("Azure Monitor", "云监控", "native", "启用 Common Alert Schema，使用可附加 Bearer 的中转服务转发 Action Group 通知。"),
    "gcp": ("Google Cloud Monitoring", "云监控", "native", "保留 incident JSON，通过可附加 Bearer 的 Webhook 转发器投递。"),
    "aliyun": ("阿里云云监控", "云监控", "template", "告警通知对象或事件总线 → Webhook 转发器，映射云资源标签。"),
    "tencent": ("腾讯云可观测平台", "云监控", "template", "告警回调 → Webhook 转发器，映射告警和恢复。"),
    "huawei": ("华为云 CES", "云监控", "template", "通过 SMN 订阅和转发器映射监控事件。"),
    "webhook": ("通用 Webhook", "其他", "template", "按统一格式发送 JSON，适用于已有告警中心。"),
    "manual": ("仅手动发起", "其他", "none", "只配置取证来源，用户在智能体页主动发起调查。"),
}

METRICS = {
    "prometheus": ("Prometheus", "默认使用本机已配置的数据源。"),
    "victoriametrics": ("VictoriaMetrics", "填写查询基址，集群版包含租户及 /prometheus 前缀。"),
    "mimir": ("Grafana Mimir / Cortex", "填写含 /prometheus 的查询基址，按需设置租户。"),
    "thanos": ("Thanos Query", "填写 Query 或 Query Frontend 的服务地址。"),
    "managed": ("托管 Prometheus", "使用提供 Prometheus 查询接口的网关；认证采用可配置的只读代理。"),
    "gateway": ("兼容查询网关 / Exporter", "云监控、Zabbix、Datadog 等可通过 Exporter 或查询网关提供指标。"),
}

CONNECTORS = {"loki": "Loki 日志", "tempo": "Tempo 链路", "grafana": "Grafana 发布标记"}
LABEL = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*")
VAULT_LOCK = Lock()


def source_url():
    return os.getenv("TRIAGE_PROMETHEUS_URL", DEFAULT_URL).rstrip("/")


def validate_url(value):
    try:
        url = urlsplit(value.strip())
        host = (url.hostname or "").casefold().rstrip(".")
        port = url.port
    except ValueError as error:
        raise ValueError("数据源地址格式有误。") from error
    if (not host or url.scheme not in ("http", "https") or url.username is not None or
            url.query or url.fragment or "\\" in value or any(ch.isspace() for ch in value)
            or port == 0 or host in {"metadata", "metadata.google.internal"}):
        raise ValueError("填写 HTTP(S) 查询基址，凭据单独填写。")
    try:
        address = ip_address(host)
    except ValueError:
        address = None
    if address and (address.is_link_local or address.is_unspecified or address.is_multicast):
        raise ValueError("数据源需使用可查询的主机地址。")
    return value.strip().rstrip("/")


class HostConfig(BaseModel):
    address: str = Field(max_length=500)
    auth: str = "none"
    username: str = Field(default="", max_length=200)
    secret: str = Field(default="", max_length=2048, repr=False)
    tenant: str = Field(default="", max_length=200)
    selector: str = Field(default="", max_length=400)

    @model_validator(mode="after")
    def valid(self):
        self.address = validate_url(self.address)
        if self.auth not in {"none", "bearer", "basic"}:
            raise ValueError("选择无凭据、Bearer 或 Basic。")
        if self.auth == "basic" and (not self.username.strip() or ":" in self.username):
            raise ValueError("Basic 认证需要账号名。")
        if any(ord(char) < 32 for char in self.secret + self.username + self.tenant):
            raise ValueError("账号、令牌和租户不能包含控制字符。")
        return self


def selector_for(kind, selector):
    if kind == "grafana":
        tags = [tag.strip() for tag in selector.split(",") if tag.strip()]
        if len(tags) < 2:
            raise ValueError("发布标记至少需要两个标签，例如 deploy,job:orders。")
        return {}, tags
    key, equals, value = selector.partition("=")
    if not equals or not value.strip() or not LABEL.fullmatch(key.strip()):
        raise ValueError("填写数据源的范围标签，格式为键=值。")
    key = key.strip()
    if kind == "loki" and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
        raise ValueError("Loki 标签名只能包含英文字母、数字和下划线。")
    if kind == "tempo" and key != "service.name":
        raise ValueError("Tempo 查询范围请填写 service.name=服务名。")
    return {key: value.strip()}, []


def cipher(directory):
    path = directory / "opsdesk-vault.key"
    with VAULT_LOCK:
        try:
            handle = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return Fernet(path.read_bytes())
        key = Fernet.generate_key()
        with os.fdopen(handle, "wb") as file:
            file.write(key)
    return Fernet(key)


def seal(profile, directory):
    info = profile.model_dump(exclude={"secret"})
    if profile.auth != "none":
        info["sealed"] = cipher(directory).encrypt(profile.secret.encode()).decode()
    return info


@dataclass
class QueryHost:
    address: str
    auth: str = "none"
    username: str = ""
    secret: str = field(default="", repr=False)
    tenant: str = ""
    labels: dict = field(default_factory=dict)
    tags: list = field(default_factory=list)

    def url(self):
        return self.address

    def headers(self):
        headers = {"X-Scope-OrgID": self.tenant} if self.tenant else {}
        if self.auth == "bearer":
            headers["Authorization"] = "Bearer " + self.secret
        elif self.auth == "basic":
            request = httpx.Request("GET", self.address)
            headers["Authorization"] = next(httpx.BasicAuth(self.username, self.secret).auth_flow(request)).headers["Authorization"]
        return headers


def host_for(profile, directory, kind=None):
    if profile is None:
        token = os.getenv("TRIAGE_PROMETHEUS_TOKEN", "")
        return QueryHost(source_url(), "bearer" if token else "none", secret=token)
    try:
        secret = cipher(directory).decrypt(profile["sealed"].encode()).decode() if profile.get("sealed") else ""
    except (InvalidToken, OSError, ValueError) as error:
        raise ValueError("无法读取此主机的凭据，请重新配置。") from error
    labels, tags = selector_for(kind, profile.get("selector", "")) if kind else ({}, [])
    return QueryHost(profile["address"], profile["auth"], profile["username"], secret, profile["tenant"], labels, tags)


def live_for(host, window, offset, job, *, anchor=None):
    live = LivePrometheus(host.url(), window, offset, job, anchor=anchor,
                          use_environment=False, discover=False, allow_empty=True)
    live.http.headers.update(host.headers())
    return live


def as_dict(value):
    return value if isinstance(value, dict) else {}


def status(value):
    clean = str(value or "").lower()
    if clean in {"firing", "fired", "open", "alert", "alarm", "triggered", "problem"}:
        return "firing"
    if clean in {"resolved", "closed", "ok", "normal", "recovered"}:
        return "resolved"
    return None


def timestamp(value):
    try:
        if isinstance(value, str) and re.fullmatch(r"\d{1,13}", value):
            value = int(value)
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value / 1000 if value >= 10**12 else value, tz=timezone.utc).timestamp()
        result = datetime.fromisoformat(str(value))
        return result.timestamp() if result.tzinfo else None
    except (ValueError, TypeError, OSError, OverflowError):
        return None


def normalize_cloudwatch(payload, *, environment=None, test=False):
    detail = as_dict(payload.get("detail"))
    state, previous = map(as_dict, (detail.get("state"), detail.get("previousState")))
    phase = status(state.get("value"))
    if phase == "resolved" and status(previous.get("value")) != "firing":
        return []
    origin = previous.get("timestamp") if phase == "resolved" else state.get("timestamp")
    labels = as_dict(detail.get("alarmTags")).copy()
    # Test mode is a property of the authenticated forwarding rule.
    if environment is not None:
        labels.pop("opsdesk_test", None)
    metrics = as_dict(detail.get("configuration")).get("metrics")
    for metric in metrics if isinstance(metrics, list) else []:
        dimensions = as_dict(as_dict(as_dict(metric).get("metricStat")).get("metric")).get("dimensions")
        for key, value in as_dict(dimensions).items():
            labels[key] = value if labels.get(key, value) == value else None
    labels.update(alertname=detail.get("alarmName"), region=payload.get("region"), account=payload.get("account"))
    resources = payload.get("resources")
    alarm_arn = (resources[0] if isinstance(resources, list) and len(resources) == 1 and
                 isinstance(resources[0], str) and resources[0].startswith("arn:") else None)
    if environment is not None:
        region, account, name = (labels[key] for key in ("region", "account", "alertname"))
        suffix = f":cloudwatch:{region}:{account}:alarm:{name}"
        if (not all(isinstance(item, str) and item for item in (region, account, name))
                or not re.fullmatch(r"[0-9]{12}", account)
                or not re.fullmatch(r"[a-z]{2}(?:-[a-z0-9]+)+-[0-9]+", region)
                or not alarm_arn or not re.fullmatch(r"arn:aws(?:-[a-z0-9-]+)?" + re.escape(suffix), alarm_arn)
                or any(labels.get(key, environment) != environment for key in ("env", "environment"))):
            return []
        labels["env"] = environment
        if test:
            labels["opsdesk_test"] = "true"
        else:
            labels.pop("opsdesk_test", None)
    return [{"labels": labels, "status": phase, "start": timestamp(origin),
             "end": timestamp(state.get("timestamp")), "fingerprint": alarm_arn or labels["alertname"]}]


def normalize(provider, payload):
    """Extract an authenticated event envelope. Native formats and the template share this shape."""
    if provider == "aws" and "opsdesk_aws_event" in payload:
        event = as_dict(payload["opsdesk_aws_event"])
        environment = payload.get("opsdesk_aws_environment")
        test = payload.get("opsdesk_aws_test")
        if (event.get("source") != "aws.cloudwatch" or event.get("detail-type") != "CloudWatch Alarm State Change"
                or not isinstance(environment, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", environment)
                or test not in ("true", "false")):
            return []
        return normalize_cloudwatch(event, environment=environment, test=test == "true")
    if isinstance(payload.get("alerts"), list) and provider in ("grafana", "alertmanager", "vmalert", "webhook"):
        return [
            {"labels": as_dict(item.get("labels")), "status": status(item.get("status") or payload.get("status")),
             "start": timestamp(item.get("startsAt")), "end": timestamp(item.get("endsAt")),
             "fingerprint": item.get("fingerprint")}
            for item in map(as_dict, payload["alerts"][:100])
        ]
    labels = as_dict(payload.get("labels"))
    if labels and ("started_at" in payload or labels.get("opsdesk_test") == "true"):
        return [{"labels": labels, "status": status(payload.get("status")), "start": timestamp(payload.get("started_at")),
                 "end": timestamp(payload.get("ended_at")), "fingerprint": payload.get("event_id")}]
    if provider == "aws":
        return normalize_cloudwatch(payload)
    if provider == "azure":
        data = as_dict(payload.get("data"))
        essentials = as_dict(data.get("essentials"))
        labels = {**as_dict(data.get("customProperties")), "alertname": essentials.get("alertRule")}
        return [{"labels": labels, "status": status(essentials.get("monitorCondition")),
                 "start": timestamp(essentials.get("firedDateTime")), "end": timestamp(essentials.get("resolvedDateTime")),
                 "fingerprint": essentials.get("alertId")}]
    if provider == "gcp":
        incident = as_dict(payload.get("incident"))
        labels = {**as_dict(as_dict(incident.get("resource")).get("labels")),
                  **as_dict(incident.get("policy_user_labels")), "alertname": incident.get("policy_name")}
        return [{"labels": labels, "status": status(incident.get("state")), "start": timestamp(incident.get("started_at")),
                 "end": timestamp(incident.get("ended_at")), "fingerprint": incident.get("incident_id")}]
    return []


def alert_topic(title):
    for pattern, topic in (
        (r"首字|ttft|prefill|vllm|推理", "首字延迟、引擎队列和 Prefill"),
        (r"redis|kafka|rabbit|数据库|postgres|mysql", "数据库或缓存与队列的依赖健康和积压"),
        (r"disk|cpu|memory|主机|内存|磁盘", "主机的 CPU、内存和磁盘"),
        (r"dns|tls|证书|网络", "DNS、TLS 或网络连通性"),
    ):
        if re.search(pattern, title, re.I):
            return topic
    return "HTTP 错误、请求延迟和服务可用性"


def catalog():
    return {"alerts": [{"id": key, "name": name, "group": group, "format": mode, "help": help_text}
                       for key, (name, group, mode, help_text) in ALERTS.items()],
            "metrics": [{"id": key, "name": name, "help": help_text} for key, (name, help_text) in METRICS.items()]}


def generic_example(label, *, test, filters=None):
    key, _, value = label.partition("=")
    labels = {"alertname": "连接测试" if test else "告警名称", **(filters or {key: value})}
    if test:
        labels["opsdesk_test"] = "true"
    return json.dumps({"event_id": "告警事件 ID", "status": "firing",
                       "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds") if test else "告警首次触发时间（ISO 8601，含时区）",
                       "labels": labels}, ensure_ascii=False, indent=2)
