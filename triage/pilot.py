"""Company service scopes, recovery rules, and user authorization."""

import json
import math
import os
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from time import time
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator

from .cloudwatch import CloudWatchScope
from .desk_setup import AlertMapping
from .desk_sources import ALERTS
from .ops_catalog import INSTANCE_METRICS, PROBES
from .oidc import IssuerKeys, https_url
from .ops_hypotheses import MIN_HISTOGRAM_SAMPLES, SAMPLE_PROBES
from .prometheus import duration_seconds
from .zabbix import ZabbixScope


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class DataBinding(Config):
    url_env: str | None = None
    token_env: str | None = None
    tenant_env: str | None = None
    labels: dict[str, str] = Field(default_factory=dict)
    tags: list[str] = Field(default_factory=list)
    zabbix: ZabbixScope | None = None
    cloudwatch: CloudWatchScope | None = None

    @property
    def native(self):
        return self.zabbix or self.cloudwatch

    def url(self, *, environ=None):
        if self.cloudwatch:
            return f"cloudwatch://{self.cloudwatch.region}/{self.cloudwatch.account_id}"
        env = os.environ if environ is None else environ
        address = env.get(self.url_env or "", "").rstrip("/")
        if address:
            parts = urlsplit(address)
            if parts.scheme not in ("http", "https") or not parts.hostname or any(
                    item is not None for item in (parts.username, parts.password)) or parts.query or parts.fragment:
                raise ValueError("目录数据源地址无效。")
        return address

    def headers(self, *, environ=None):
        env = os.environ if environ is None else environ
        token = env.get(self.token_env or "")
        tenant = env.get(self.tenant_env or "")
        if self.token_env and not token or self.tenant_env and not tenant:
            raise ValueError("数据源凭据或租户设置缺失，无法按已配置的范围查询。")
        return {**({"Authorization": f"Bearer {token}"} if token else {}),
                **({"X-Scope-OrgID": tenant} if tenant else {})}


class MetricTarget(Config):
    labels: dict[str, str] = Field(min_length=1, max_length=24)
    url_env: str | None = Field(default=None, pattern=r"^[A-Z_][A-Z0-9_]*$")
    token_env: str | None = Field(default=None, pattern=r"^[A-Z_][A-Z0-9_]*$")
    tenant_env: str | None = Field(default=None, pattern=r"^[A-Z_][A-Z0-9_]*$")

    @model_validator(mode="after")
    def verify(self):
        if not self.labels.get("job") or any(not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", key) or
                                            not value.strip() or len(value) > 200 for key, value in self.labels.items()):
            raise ValueError("分层指标目标须包含 job 和明确的标签和值。")
        if not self.url_env and (self.token_env or self.tenant_env):
            raise ValueError("单独指定分层指标凭据或租户时，请同时指定数据源地址变量。")
        return self


class Requirement(Config):
    probe: str
    min_value: float | None = None
    max_value: float | None = None
    sample_probe: str
    min_samples: int = Field(gt=0)
    per_instance: bool = False
    min_traffic_ratio: float | None = Field(default=None, gt=0, le=1, strict=True)

    @model_validator(mode="after")
    def verify(self):
        if self.probe not in PROBES or self.sample_probe not in PROBES:
            raise ValueError("验收项和样本量须使用已注册的探针")
        if self.per_instance:
            pair = INSTANCE_METRICS.get(self.probe)
            if not pair or pair[1].key != self.sample_probe + "_instance":
                raise ValueError("逐实例验收须使用 HTTP 502 与 HTTP 请求样本量，或抓取成功率与抓取样本量。")
            if self.probe == "http_502" and self.min_samples < 10:
                raise ValueError("HTTP 502 逐实例验收的单实例最低样本量须至少 10 个请求。")
        if self.min_traffic_ratio is not None and (self.sample_probe != "http_samples" or self.probe not in (
                "http_rps", "http_success", "http_5xx", "http_500", "http_502", "http_503", "http_504", "http_429")):
            raise ValueError("最低复测流量比例适用于使用 HTTP 请求样本量的流量或状态码指标。")
        if self.min_value is None and self.max_value is None and PROBES[self.probe].direction == "context":
            raise ValueError("验收指标需要比较方向或明确阈值")
        if self.min_value is not None and self.max_value is not None and self.min_value > self.max_value:
            raise ValueError("验收下限不能大于上限")
        return self


class AlertInvestigation(Config):
    window: str = "5m"
    baseline_offset: str | None = None
    model: bool = False
    max_model_calls: int = Field(default=5, ge=0, le=5)

    @model_validator(mode="after")
    def verify(self):
        window = duration_seconds(self.window)
        if self.baseline_offset and duration_seconds(self.baseline_offset) < window:
            raise ValueError("告警基线偏移必须覆盖完整调查窗口。")
        return self


class AlertRoute(Config):
    scope: str
    labels: dict[str, str] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def verify(self):
        if any(not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", key) or key == "opsdesk_test"
               or not value.strip() or len(value) > 200 for key, value in self.labels.items()):
            raise ValueError("告警路由须填写有效的标签和值。")
        return self


class AlertReceiver(Config):
    id: str = Field(pattern=r"^[a-zA-Z0-9_.-]{1,64}$")
    provider: str
    token_env: str = Field(pattern=r"^[A-Z_][A-Z0-9_]*$")
    routes: list[AlertRoute] = Field(min_length=1, max_length=200)
    review_groups: set[str] = Field(min_length=1)
    auto_investigate: bool = True
    scope_labels: dict[Literal["environment", "cluster", "namespace"], str] = Field(default_factory=dict)
    mapping: AlertMapping | None = None
    _approved_routes: tuple[AlertRoute, ...] = PrivateAttr(default=())

    @property
    def approved_routes(self):
        return self._approved_routes

    @model_validator(mode="after")
    def verify(self):
        if self.provider not in ALERTS or ALERTS[self.provider][2] == "none":
            raise ValueError("告警接收器须选择已支持的告警平台。")
        if len(set(self.scope_labels.values())) != len(self.scope_labels) or any(
                not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", key) or key == "opsdesk_test"
                for key in self.scope_labels.values()):
            raise ValueError("环境、集群和命名空间须使用不同且有效的告警标签。")
        return self

    def matching_scopes(self, labels):
        return {route.scope for route in self.routes if all(labels.get(name) == value for name, value in route.labels.items())}


class Scope(Config):
    id: str = Field(pattern=r"^[a-zA-Z0-9_.-]+(/[a-zA-Z0-9_.-]+){3}$")
    name: str
    owner_team: str
    aliases: list[str] = Field(default_factory=list)
    groups: set[str] = Field(min_length=1)
    event_operators: set[str] | None = Field(default=None, min_length=1)
    sources: dict[Literal["prometheus", "zabbix", "cloudwatch", "loki", "tempo", "grafana"], DataBinding]
    dependencies: list[str] = Field(default_factory=list)
    recovery: list[Requirement] = Field(min_length=1)
    recovery_profile: Literal["custom", "http", "inference", "availability"] = "custom"
    alert_investigation: AlertInvestigation | None = None
    knowledge_editors: set[str] = Field(default_factory=set)
    knowledge_model_context: bool = False
    experience_model_context: bool = False
    replay_exporters: set[str] = Field(default_factory=set)
    metric_targets: dict[str, MetricTarget] = Field(default_factory=dict, max_length=12)
    metric_probes: dict[str, str] = Field(default_factory=dict)
    metric_scope_labels: dict[Literal["environment", "cluster", "namespace"], str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def verify(self):
        default = self.default_metrics()
        if not default.labels.get("job"):
            raise ValueError("服务的默认指标来源须设置 job 作为本工作台查询目标标签。")
        for name, binding in self.sources.items():
            for provider in ("zabbix", "cloudwatch"):
                if (getattr(binding, provider) is not None) != (name == provider):
                    raise ValueError("原生数据源须提供与来源一致的查询范围和指标映射。")
            if name == "cloudwatch":
                if binding.url_env or binding.token_env or binding.tenant_env:
                    raise ValueError("CloudWatch 使用 AWS 角色或进程配置文件提供的凭据。")
            elif not binding.url_env:
                raise ValueError("数据源须配置地址变量。")
        for name in ("prometheus", "zabbix", "cloudwatch", "loki"):
            if name in self.sources and (not self.sources[name].labels or any(
                    not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", label) for label in self.sources[name].labels)):
                raise ValueError("指标和日志数据源须配置合法的限定标签")
        if "tempo" in self.sources and (not self.sources["tempo"].labels.get("service.name") or
                                       set(self.sources["tempo"].labels) - {"service.name", "service.namespace"}):
            raise ValueError("Tempo 须配置 service.name，可额外限定 service.namespace")
        if "grafana" in self.sources and len(self.sources["grafana"].tags) < 2:
            raise ValueError("Grafana 发布标记须包含服务和环境范围")
        if len(self.required_probes()) > 9 or len({rule.probe for rule in self.recovery}) != len(self.recovery):
            raise ValueError("必验和样本探针合计最多九项，验收指标不可重复")
        self.verify_recovery_profile()
        if any(not re.fullmatch(r"[a-zA-Z0-9_.-]{1,48}", name) or name == "default" for name in self.metric_targets):
            raise ValueError("分层指标目标编号无效，default 保留给默认目标。")
        if any(key not in PROBES or target not in {"default", *self.metric_targets}
               for key, target in self.metric_probes.items()):
            raise ValueError("分层指标须绑定已注册的探针和目标。")
        bindings = self.metric_bindings()
        targets = self.resolved_metric_probes()
        if set(self.metric_targets) - set(targets.values()):
            raise ValueError("每个分层指标目标至少绑定一个探针。")
        if default.zabbix:
            native = default.zabbix.items
            if not default.token_env or default.tenant_env or set(native) - PROBES.keys():
                raise ValueError("Zabbix 须绑定只读令牌和已注册的探针。")
            for rule in self.recovery:
                source = bindings[targets.get(rule.probe, "default")]
                if not source.zabbix:
                    continue
                metric, sample = native.get(rule.probe), native.get(rule.sample_probe)
                if (not metric or not sample or metric.aggregate == "count" or sample.aggregate != "count"
                        or (metric.itemid, metric.history) != (sample.itemid, sample.history) or rule.per_instance):
                    raise ValueError("Zabbix 必验项与样本量须绑定同一采集项，样本量使用 count。")
        if default.cloudwatch:
            allowed = {"cpu", "cpu_samples", "memory", "memory_samples", "disk_free", "disk_free_samples",
                       "inode_free", "inode_free_samples", "probe_ok", "probe_samples", "scrape", "scrape_samples"}
            native = default.cloudwatch
            if set(native.items) - allowed:
                raise ValueError("CloudWatch 原生指标目前支持主机资源和可用性探针。")
            window = (self.alert_investigation or AlertInvestigation()).window
            if duration_seconds(window) < 2 * native.period:
                raise ValueError("CloudWatch 调查窗口至少需要两个指标周期。")
            for rule in self.recovery:
                if not bindings[targets.get(rule.probe, "default")].cloudwatch:
                    continue
                metric, samples = native.items.get(rule.probe), native.items.get(rule.sample_probe)
                if (not metric or not samples or metric.stat == "SampleCount" or samples.stat != "SampleCount"
                        or (metric.metric, metric.unit) != (samples.metric, samples.unit)
                        or samples.scale != 1 or rule.per_instance):
                    raise ValueError("CloudWatch 指标和 SampleCount 必须使用同一指标、单位和资源维度。")
        return self

    def default_metrics(self):
        names = self.sources.keys() & {"prometheus", "zabbix", "cloudwatch"}
        if len(names) != 1:
            raise ValueError("服务须设置一个默认指标来源，可选 Prometheus、Zabbix 或 CloudWatch。")
        return self.sources[next(iter(names))]

    def metric_lag_seconds(self):
        cloudwatch = self.default_metrics().cloudwatch
        return cloudwatch.ingestion_lag_seconds if cloudwatch else 0

    def verify_recovery_profile(self):
        if self.recovery_profile == "custom":
            return
        keys = {rule.probe for rule in self.recovery}
        if self.recovery_profile == "http" and (
                not {"http_p95", "http_rps"} <= keys or not {"http_5xx", "http_success"} & keys):
            raise ValueError("HTTP 恢复必验项须包含 HTTP 5xx 比例或请求成功率、HTTP 请求延迟 P95 和 HTTP 请求速率。")
        if self.recovery_profile == "inference" and not {"ttft", "engine_p95"} <= keys:
            raise ValueError("推理恢复必验项须包含首字延迟 P95 和引擎排队 P95。")
        if self.recovery_profile == "availability" and not {"probe_ok", "scrape"} <= keys:
            raise ValueError("实例可用性恢复须包含外部探测和监控抓取两项必验指标。")
        http_traffic = {"http_success", "http_5xx", "http_rps"}
        availability_samples = {"probe_ok": "probe_samples", "scrape": "scrape_samples"}
        for rule in self.recovery:
            histogram = SAMPLE_PROBES.get(rule.probe)
            expected_sample = histogram or ("http_samples" if rule.probe in http_traffic else None)
            if self.recovery_profile == "availability":
                expected_sample = availability_samples.get(rule.probe, expected_sample)
            if expected_sample and rule.sample_probe != expected_sample:
                raise ValueError(f"{PROBES[rule.probe].title} 须使用{PROBES[expected_sample].title}。")
            if histogram and rule.min_samples < MIN_HISTOGRAM_SAMPLES:
                raise ValueError(f"{PROBES[rule.probe].title} 的最低样本量须至少为 {MIN_HISTOGRAM_SAMPLES}。")

    def resolved_metric_probes(self):
        targets = dict(self.metric_probes)
        pairs = [*SAMPLE_PROBES.items(), *((rule.probe, rule.sample_probe) for rule in self.recovery)]
        while True:
            before = len(targets)
            for metric, samples in pairs:
                left, right = targets.get(metric), targets.get(samples)
                if left and right and left != right:
                    raise ValueError("指标和用于判断它的样本探针必须使用同一目标。")
                if left or right:
                    targets[metric] = targets[samples] = left or right
            if len(targets) == before:
                return targets

    def metric_bindings(self):
        default = self.default_metrics()
        bindings = {"default": default}
        for name, item in self.metric_targets.items():
            if default.native and not item.url_env:
                raise ValueError("原生指标服务的 Prometheus 分层目标须填写独立地址变量。")
            credentials = item if item.url_env else default
            bindings[name] = DataBinding(url_env=credentials.url_env, token_env=credentials.token_env,
                                         tenant_env=credentials.tenant_env, labels=item.labels)
        dimensions = dict(zip(("environment", "cluster", "namespace"), self.id.split("/")[1:]))
        scoped = bool(self.metric_targets or self.metric_scope_labels)
        mappings = {"environment": "environment", "cluster": "cluster", **self.metric_scope_labels}
        canonical = {"env": "environment", "environment": "environment", "cluster": "cluster", "namespace": "namespace"}
        if len(set(mappings.values())) != len(mappings) or any(
                not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", label) or label in ("job", "__name__")
                or canonical.get(label, dimension) != dimension for dimension, label in mappings.items()):
            raise ValueError("指标环境、集群和命名空间须使用不同的有效标签。")
        required = {label: dimensions[key] for key, label in mappings.items()} if scoped else {}
        checked = {"env": dimensions["environment"], "environment": dimensions["environment"],
                   "cluster": dimensions["cluster"], "namespace": dimensions["namespace"], **required}
        for name, binding in bindings.items():
            if any(binding.labels.get(label, value) != value for label, value in checked.items()):
                raise ValueError("指标目标的环境、集群或命名空间与服务编号冲突。")
            bindings[name] = binding.model_copy(update={"labels": {**binding.labels, **required}})
        return bindings

    def required_probes(self):
        return list(dict.fromkeys(key for rule in self.recovery for key in (rule.probe, rule.sample_probe)))

    def revision(self):
        data = self.model_dump(mode="json", exclude={"groups", "event_operators", "alert_investigation", "knowledge_editors",
                                                     "knowledge_model_context", "experience_model_context",
                                                     "replay_exporters"})
        for field in ("metric_targets", "metric_probes", "metric_scope_labels"):
            if not data[field]:
                del data[field]
        for binding in data["sources"].values():
            for field in ("zabbix", "cloudwatch"):
                if binding[field] is None:
                    del binding[field]
        if self.recovery_profile == "custom":
            del data["recovery_profile"]
        for rule in data["recovery"]:
            if not rule["per_instance"]:
                del rule["per_instance"]
            if rule["min_traffic_ratio"] is None:
                del rule["min_traffic_ratio"]
        return sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]

    def can_operate(self, identity):
        return identity.can_access(self) and (self.event_operators is None or bool(self.event_operators & identity.groups))

    def require_operator(self, identity):
        if not self.can_operate(identity):
            raise PermissionError("当前账号仅可查看此服务，执行调查或处置需要事件操作权限。")

    def can_edit_knowledge(self, identity):
        return identity.can_access(self) and bool(self.knowledge_editors & identity.groups)

    def can_export_replay(self, identity):
        return identity.can_access(self) and bool(self.replay_exporters & identity.groups)


class EnrollmentTarget(Config):
    name: str = Field(min_length=1, max_length=120)
    source: Literal["prometheus", "zabbix", "cloudwatch"]
    binding: DataBinding
    labels: dict[str, str]


class EnrollmentProfile(Config):
    id: str = Field(pattern=r"^[a-zA-Z0-9_.-]{1,48}$")
    name: str = Field(min_length=1, max_length=120)
    owner_team: str = Field(min_length=1, max_length=120)
    environment: str
    cluster: str
    namespace: str
    registration_groups: set[str] = Field(min_length=1)
    groups: set[str] = Field(min_length=1)
    event_operators: set[str] = Field(min_length=1)
    recovery: list[Requirement] = Field(min_length=1)
    recovery_profile: Literal["custom", "http", "inference", "availability"] = "custom"
    alert_investigation: AlertInvestigation = Field(default_factory=AlertInvestigation)
    metric_scope_labels: dict[Literal["environment", "cluster", "namespace"], str] = Field(default_factory=dict)
    provider: str
    token_env: str
    scope_labels: dict[Literal["environment", "cluster", "namespace"], str]
    mapping: AlertMapping | None = None
    targets: dict[str, EnrollmentTarget] = Field(min_length=1, max_length=100)

    def scope_id(self, target_id):
        return "/".join((target_id, self.environment, self.cluster, self.namespace))

    def scope(self, target_id, name):
        target = self.targets[target_id]
        return Scope(id=self.scope_id(target_id),
                     name=name, owner_team=self.owner_team, groups=self.groups, event_operators=self.event_operators,
                     sources={target.source: target.binding}, recovery=self.recovery, recovery_profile=self.recovery_profile,
                     alert_investigation=self.alert_investigation, metric_scope_labels=self.metric_scope_labels)

    @property
    def receiver_id(self):
        return "enroll-" + self.id

    def receiver(self, active):
        approved = {key: AlertRoute(scope=self.scope_id(key), labels=target.labels) for key, target in self.targets.items()}
        receiver = AlertReceiver(id=self.receiver_id, provider=self.provider, token_env=self.token_env,
                                 routes=[approved[key] for key in active], review_groups=self.registration_groups,
                                 scope_labels=self.scope_labels, mapping=self.mapping)
        receiver._approved_routes = tuple(approved.values())
        return receiver

    @model_validator(mode="after")
    def verify(self):
        from .team_routing import count_route_overlaps

        if any(not re.fullmatch(r"[a-zA-Z0-9_.-]{1,80}", key) for key in self.targets):
            raise ValueError("监控目标编号无效。")
        if not self.registration_groups <= (self.groups & self.event_operators):
            raise ValueError("接入登记组也须有服务查看和事件操作权限。")
        if not {"environment", "cluster", "namespace"} <= self.scope_labels.keys():
            raise ValueError("自主登记的告警必须限定环境、集群和命名空间。")
        active = {key: self.scope(key, target.name) for key, target in self.targets.items()}
        receiver = self.receiver(active)
        for route in receiver.routes:
            verify_route_scope(receiver, route, active[route.scope.split("/", 1)[0]])
        if count_route_overlaps(receiver):
            raise ValueError("同一登记配置的目标必须使用能唯一区分的告警标签。")
        return self


class Catalog(Config):
    services: list[Scope]
    alert_receivers: list[AlertReceiver] = Field(default_factory=list, max_length=100)
    enrollment_profiles: list[EnrollmentProfile] = Field(default_factory=list, max_length=24)

    @model_validator(mode="after")
    def verify(self):
        by_scope = {scope.id: scope for scope in self.services}
        ids = set(by_scope)
        if len(ids) != len(self.services) or any(set(scope.dependencies) - ids for scope in self.services):
            raise ValueError("服务编号须唯一，所有依赖须存在于目录")
        if len({receiver.id for receiver in self.alert_receivers}) != len(self.alert_receivers):
            raise ValueError("告警接入编号须唯一。")
        if len({profile.id for profile in self.enrollment_profiles}) != len(self.enrollment_profiles):
            raise ValueError("自主登记配置编号须唯一。")
        if any(route.scope not in ids for receiver in self.alert_receivers for route in receiver.routes):
            raise ValueError("告警路由目标必须存在于服务目录。")
        for receiver in self.alert_receivers:
            for route in receiver.routes:
                verify_route_scope(receiver, route, by_scope[route.scope])
        return self

    def resolve(self, name, identity):
        exact = [item for item in self.services if item.id == name and identity.can_access(item)]
        choices = exact or [item for item in self.services if identity.can_access(item)
                            and name.casefold() in {value.casefold() for value in [item.name, *item.aliases]}]
        if len(choices) == 1:
            return choices[0]
        if choices:
            raise ValueError("服务别名匹配多个环境，请指定范围：" + "、".join(item.id for item in choices))
        raise PermissionError("服务不存在或当前身份无权访问。")


def verify_route_scope(receiver, route, scope):
    cloudwatch = scope.default_metrics().cloudwatch
    if receiver.provider == "aws" and cloudwatch:
        required = {**cloudwatch.dimensions, "account": cloudwatch.account_id, "region": cloudwatch.region}
        if any(route.labels.get(key) != value for key, value in required.items()):
            raise ValueError("AWS 告警路由须绑定取证目标的账号、区域和资源维度。")
    scope_parts = dict(zip(("environment", "cluster", "namespace"), route.scope.split("/")[1:]))
    if any(route.labels.get(label) != scope_parts[dimension] for dimension, label in receiver.scope_labels.items()):
        raise ValueError("告警路由须明确填写与服务编号一致的范围标签。")


@lru_cache(maxsize=2)
def parse_base_catalog(data):
    catalog = Catalog.model_validate_json(data)
    authorized = [(key, profile.environment, profile.cluster, profile.namespace)
                  for profile in catalog.enrollment_profiles for key in profile.targets]
    if len(set(authorized)) != len(authorized):
        raise ValueError("不同自主登记配置不能授权同一个服务范围。")
    published = {receiver.id for receiver in catalog.alert_receivers}
    if published & {profile.receiver_id for profile in catalog.enrollment_profiles}:
        raise ValueError("告警接收器编号与自主登记配置冲突。")
    return catalog


def base_catalog():
    path = os.environ.get("TRIAGE_CATALOG")
    return parse_base_catalog(Path(path).read_text(encoding="utf-8-sig")) if path else None


def enrollment_database(catalog_path=None):
    configured = os.environ.get("TRIAGE_CATALOG_ENROLLMENTS") if catalog_path is None else None
    if configured:
        return Path(configured).absolute()
    path = Path(catalog_path or os.environ["TRIAGE_CATALOG"]).absolute()
    return path.with_suffix(path.suffix + ".enrollments.sqlite3")


def merge_enrollments(catalog, rows):
    services = list(catalog.services)
    receivers = list(catalog.alert_receivers)
    claimed = {scope.id for scope in services}
    for profile in catalog.enrollment_profiles:
        active = {}
        for (profile_id, target_id), name in rows.items():
            if profile_id != profile.id or target_id not in profile.targets:
                continue
            scope = profile.scope(target_id, name)
            if scope.id in claimed:
                continue
            claimed.add(scope.id)
            services.append(scope)
            active[target_id] = scope
        if active:
            receivers.append(profile.receiver(active))
    return Catalog(services=services, alert_receivers=receivers, enrollment_profiles=catalog.enrollment_profiles)


def enrollment_rows(db):
    return {(profile, target): name for profile, target, name in
            db.execute("SELECT profile,target,name FROM team_enrollment ORDER BY rowid")}


def load_catalog():
    catalog = base_catalog()
    if not catalog or not catalog.enrollment_profiles:
        return catalog
    target = enrollment_database()
    if not target.is_file():
        return catalog
    with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True)) as db:
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE name='team_enrollment' AND type='table'").fetchone()
        rows = enrollment_rows(db) if exists else {}
    return merge_enrollments(catalog, rows)


@dataclass(frozen=True)
class Identity:
    subject: str
    groups: frozenset[str]
    expires_at: float

    def can_access(self, scope):
        return time() < self.expires_at and bool(self.groups & scope.groups)


def check_access_token(token):
    import jwt

    issuer = os.environ.get("TRIAGE_OIDC_ISSUER", "").strip()
    audience = os.environ.get("TRIAGE_OIDC_AUDIENCE")
    if not https_url(issuer, issuer=True) or not audience or not token:
        raise PermissionError("需要公司单点登录签发的 API 访问令牌。")
    try:
        header = jwt.get_unverified_header(token)
        expected_type = os.getenv("TRIAGE_OIDC_TOKEN_TYPE", "").strip().casefold()
        token_type = header.get("typ")
        if header.get("alg") != "RS256" or (expected_type and
                (not isinstance(token_type, str) or token_type.casefold() != expected_type)):
            raise jwt.InvalidTokenError("访问令牌类型不符。")
        client = oidc_keys(issuer)
        signing_key = client.get_signing_key_from_jwt(token)
        claims = jwt.decode(token, signing_key.key, algorithms=["RS256"], issuer=issuer, audience=audience,
                            options={"require": ["exp", "sub", "iss", "aud", "iat"]})
        groups = claims.get(os.environ.get("TRIAGE_OIDC_GROUPS_CLAIM", "groups"), [])
        subject = claims["sub"]
        if not isinstance(subject, str) or not subject.strip() or any(
                type(claims[key]) not in (int, float) or not math.isfinite(claims[key]) for key in ("iat", "exp")):
            raise jwt.InvalidTokenError("访问令牌主体或时效无效。")
        if not isinstance(groups, list) or not all(isinstance(group, str) for group in groups):
            raise PermissionError("访问令牌缺少有效的用户组声明。")
        return Identity(subject, frozenset(groups), float(claims["exp"]))
    except (jwt.PyJWTError, ValueError, OverflowError, TypeError) as error:
        raise PermissionError("公司访问令牌校验失败。") from error


@lru_cache(maxsize=4)
def oidc_keys(issuer):
    return IssuerKeys(issuer)
