"""Published setup paths and bounded payload mapping for the monitoring wizard."""

import json
import re
from datetime import datetime, timezone

from pydantic import BaseModel, Field, field_validator

from .desk_sources import normalize, status, timestamp

# Each entry describes the provider-side action rather than reporting a connection.
GUIDES = {
    "grafana": ("联系点 → Webhook", "填 URL、认证方案和凭据，用 Custom 测试后再关联通知策略。", "https://grafana.com/docs/grafana/latest/alerting/configure-notifications/manage-contact-points/integrations/webhook-notifier/"),
    "alertmanager": ("receivers → webhook_configs", "填 url 和 http_config，设置 send_resolved: true，将 route 指向这个 receiver。", "https://prometheus.io/docs/alerting/latest/configuration/#webhook_config"),
    "vmalert": ("vmalert → Alertmanager", "vmalert 的 notifier 指向 Alertmanager，在 Alertmanager 配置接收器、认证和恢复通知。", "https://docs.victoriametrics.com/victoriametrics/vmalert/"),
    "nightingale": ("通知规则 → 通知媒介 → 回调", "保留已有回调体时可映射原始字段；也可由 HTTP 转发器发统一 JSON。", "https://n9e.io/docs/notifications/callback"),
    "zabbix": ("告警 → 媒介类型 → Webhook", "配置 URL 和认证参数，将媒介绑定到动作。脚本用事件 ID、状态、首次时间和服务标签组装 JSON。", "https://www.zabbix.com/documentation/current/en/manual/config/notifications/media/webhook"),
    "icinga": ("NotificationCommand → Notification", "在事件通知命令中配置 HTTP POST，把主机、服务、事件状态和触发时间映射到接入字段。", "https://icinga.com/docs/icinga-2/latest/doc/03-monitoring-basics/#notifications"),
    "checkmk": ("Setup → Events → Notifications", "创建通知规则并选择自定义通知脚本，由脚本传递主机、服务和问题编号。", "https://docs.checkmk.com/latest/en/notifications.html"),
    "nagios": ("contacts → notification commands", "从主机或服务通知命令发出事件，恢复时沿用原问题编号和首次触发时间。", "https://assets.nagios.com/downloads/nagioscore/docs/nagioscore/4/en/notifications.html"),
    "elastic": ("Stack Management → Connectors → Webhook", "选择 POST、URL 和认证，在规则动作输入 JSON；连接器和恢复动作分别保存。", "https://www.elastic.co/docs/reference/kibana/connectors-kibana/webhook-action-type"),
    "opensearch": ("Notifications → Channels → Custom webhook", "填写请求地址、Content-Type 和认证头，在告警动作里选择渠道并配请求体。", "https://docs.opensearch.org/latest/observing-your-data/notifications/index/"),
    "skywalking": ("alarm-settings.yml → HTTP Webhook", "原始批量消息可由转发器补充服务标签和状态。根据部署版本核对告警字段及恢复语义。", "https://skywalking.apache.org/docs/main/latest/en/setup/backend/backend-alarm/"),
    "sentry": ("Organization Settings → Integrations → Internal Integration", "配置事件或告警动作。使用保留签名的转发器验证 Sentry 投递，再附加接入凭据。", "https://docs.sentry.io/api/integration/update-an-existing-custom-integration/"),
    "datadog": ("Integrations → Webhooks", "填 URL、Custom Headers 和 Payload。在 Monitor 通知中引用此 Webhook，并配置恢复通知。", "https://docs.datadoghq.com/integrations/webhooks/"),
    "newrelic": ("Alerts → Workflows → Webhook destination", "在目的地配置认证，在工作流里选择触发与关闭事件，编辑 JSON 模板。", "https://docs.newrelic.com/docs/alerts/get-notified/notification-integrations/"),
    "dynatrace": ("Problem notifications → Custom integration", "配置 Webhook、请求头和问题载荷。通过转发器或字段映射提取问题 ID 与状态。", "https://docs.dynatrace.com/docs/analyze-explore-automate/alerting-and-notifications-classic/problem-notifications/webhook-integration"),
    "pagerduty": ("Integrations → Generic Webhooks (v3)", "选择生效和恢复事件；保留签名的转发器负责验签，再用接入凭据发送。", "https://support.pagerduty.com/main/docs/webhooks"),
    "aws": ("CloudWatch 告警 → EventBridge API Destination", "发布包附带 examples/cloudwatch-eventbridge.yml。先用 Test 模式核对归属和取数，再用 Live 模式接收正式告警。", "https://docs.aws.amazon.com/eventbridge/latest/userguide/eb-api-destinations.html"),
    "azure": ("Azure Monitor → Action Groups → Webhook", "启用 Common Alert Schema，在告警动作配置用于服务匹配的 Custom Properties，并经有认证的入口转发。", "https://learn.microsoft.com/en-us/azure/azure-monitor/alerts/action-groups"),
    "gcp": ("Cloud Monitoring → Alerting → Notification channels", "创建 Webhook 通知渠道，保留 incident 对象；使用可配置的 Basic 凭据或已有转发器。", "https://docs.cloud.google.com/monitoring/support/notification-options"),
    "aliyun": ("云监控 2.0 → 通知对象 / 通知策略", "在通知对象配置 Webhook，再将对象加入告警策略；按可用能力写请求体或由事件转发器映射。", "https://help.aliyun.com/zh/cms/cloudmonitor-2-0/notification-object"),
    "tencent": ("可观测平台 → 告警配置 → 告警回调", "绑定回调 URL；对不能附加认证头的回调，使用已有转发器进行签名校验和字段映射。", "https://cloud.tencent.com/document/product/248/50409"),
    "huawei": ("云监控 CES → 消息通知 SMN → HTTP(S) 订阅", "先由转发器完成订阅确认和验签，再解析通知消息并转成统一 JSON。", "https://support.huaweicloud.com/intl/zh-cn/usermanual-smn/smn_ug_0008.html"),
    "webhook": ("现有告警中心 → HTTP POST", "将消息送往接收地址，使用统一 JSON 或配置原始字段映射，并提供接入凭据。", ""),
    "manual": ("不接告警平台", "测试数据源后进入智能体。用配置的服务范围和账号查询指标。", ""),
}

LABEL = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*")
PROM_LABEL = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def metric_filters(job, additional=()):
    labels = label_filters("job=" + job, additional)
    if any(not PROM_LABEL.fullmatch(key) or key == "__name__" for key in labels):
        raise ValueError("指标标签名须使用 Prometheus 的标签格式，且不能更改指标名称。")
    return labels


def label_filters(primary, extra=()):
    labels = {}
    for entry in [primary, *extra]:
        key, separator, value = entry.partition("=")
        if not separator or not LABEL.fullmatch(key.strip()) or not value.strip():
            raise ValueError("匹配条件须为 标签=值 形式。")
        key, value = key.strip(), value.strip()
        if key == "opsdesk_test":
            raise ValueError("opsdesk_test 是测试标记，不能作为服务范围。")
        if key in labels and labels[key] != value:
            raise ValueError("同一个标签不能匹配两个不同值。")
        labels[key] = value
    return labels


class AlertMapping(BaseModel):
    events: str = Field(default="", max_length=200)
    name: str = Field(default="/labels/alertname", max_length=200)
    status: str = Field(default="/status", max_length=200)
    opened: str = Field(default="/started_at", max_length=200)
    closed: str = Field(default="", max_length=200)
    identity: str = Field(default="/event_id", max_length=200)
    test: str = Field(default="/labels/opsdesk_test", max_length=200)
    labels: dict[str, str] = Field(default_factory=dict, max_length=10)
    firing_values: str = Field(default="", max_length=200)
    resolved_values: str = Field(default="", max_length=200)

    @field_validator("events", "name", "status", "opened", "closed", "identity", "test")
    @classmethod
    def pointer_field(cls, value):
        return checked_pointer(value)

    @field_validator("labels")
    @classmethod
    def matching_paths(cls, value):
        if any(not LABEL.fullmatch(key) or not path for key, path in value.items()):
            raise ValueError("匹配标签和字段路径都需要填写。")
        return {key: checked_pointer(path) for key, path in value.items()}


def checked_pointer(path):
    if not isinstance(path, str) or len(path) > 200 or (path and not path.startswith("/")) or re.search(r"~(?![01])", path):
        raise ValueError("字段路径须使用 JSON Pointer，例如 /event/id。")
    return path


def at(event, path):
    if not path:
        return None
    for part in path.split("/")[1:]:
        key = part.replace("~1", "/").replace("~0", "~")
        if isinstance(event, dict):
            event = event.get(key)
        elif isinstance(event, list) and key.isdigit() and len(key) <= 5 and int(key) < len(event):
            event = event[int(key)]
        else:
            return None
    return event


def pointer_for(label):
    return "/labels/" + label.replace("~", "~0").replace("/", "~1")


def mapped(payload, mapping, labels):
    events = at(payload, mapping.events) if mapping.events else payload
    events = events if isinstance(events, list) else [events] if isinstance(events, dict) else []
    firing = {value.strip().casefold() for value in mapping.firing_values.split(",") if value.strip()}
    resolved = {value.strip().casefold() for value in mapping.resolved_values.split(",") if value.strip()}
    rows = []
    for event in events[:100]:
        state = str(at(event, mapping.status)).casefold()
        phase = "firing" if state in firing else "resolved" if state in resolved else status(state)
        reported = {key: at(event, mapping.labels.get(key, pointer_for(key))) for key in labels}
        reported["alertname"] = at(event, mapping.name)
        if at(event, mapping.test) in ("true", True):
            reported["opsdesk_test"] = "true"
        rows.append({"labels": reported, "status": phase, "start": timestamp(at(event, mapping.opened)),
                     "end": timestamp(at(event, mapping.closed)), "fingerprint": at(event, mapping.identity)})
    return rows


def inspect_events(payload, provider, method, mapping, filters):
    rows = mapped(payload, mapping, filters) if method == "mapping" else normalize(
        "webhook" if method == "template" else provider, payload)
    matches = [
        row for row in rows if all(str(row["labels"].get(key, "")) == value for key, value in filters.items())
    ]
    valid = [
        row for row in matches if row["labels"].get("opsdesk_test") == "true"
        or (row["start"] is not None and row["status"] in ("firing", "resolved"))
    ]
    state = "format" if not rows else "scope" if not matches else "fields" if not valid else "accepted"
    return rows, matches, valid, state


def cloudwatch_sample(scope, environment, labels):
    alarm = labels.get("alertname", "OpsDeskPreview")
    partition = "aws-cn" if scope.region.startswith("cn-") else "aws-us-gov" if scope.region.startswith("us-gov-") else "aws"
    arn = f"arn:{partition}:cloudwatch:{scope.region}:{scope.account_id}:alarm:{alarm}"
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    metric = next(iter(scope.items.values()))
    event = {"source": "aws.cloudwatch", "detail-type": "CloudWatch Alarm State Change",
             "region": scope.region, "account": scope.account_id, "resources": [arn],
             "detail": {"alarmName": alarm, "state": {"timestamp": stamp, "value": "ALARM"},
                        "configuration": {"metrics": [{"metricStat": {"metric": {
                            "namespace": scope.namespace, "name": metric.metric, "dimensions": scope.dimensions}}}]}}}
    return json.dumps({"opsdesk_aws_event": event, "opsdesk_aws_environment": environment, "opsdesk_aws_test": "true"},
                      ensure_ascii=False, indent=2)


def sample(provider, filters, method):
    labels = {"alertname": "接口异常", **filters}
    now = datetime.now(timezone.utc)
    iso = now.isoformat(timespec="seconds")
    example = {"event_id": "sample-01", "status": "firing", "started_at": iso, "labels": labels}
    if method == "native":
        if provider in ("grafana", "alertmanager", "vmalert"):
            example = {"alerts": [{"fingerprint": "sample-01", "status": "firing", "startsAt": iso, "labels": labels}]}
        elif provider == "aws":
            example = {"region": labels.get("region", "us-east-1"), "detail": {"alarmName": labels["alertname"],
                       "state": {"timestamp": iso, "value": "ALARM"},
                       "configuration": {"metrics": [{"metricStat": {"metric": {"dimensions": filters}}}]}}}
        elif provider == "azure":
            example = {"data": {"essentials": {"alertId": "sample-01", "alertRule": labels["alertname"],
                       "monitorCondition": "Fired", "firedDateTime": iso}, "customProperties": filters}}
        elif provider == "gcp":
            example = {"incident": {"incident_id": "sample-01", "policy_name": labels["alertname"], "state": "open",
                                    "started_at": int(now.timestamp()), "policy_user_labels": filters}}
    return json.dumps(example, ensure_ascii=False, indent=2)
