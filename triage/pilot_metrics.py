"""Resolve authorized data sources into an immutable investigation snapshot."""

import json
import os
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Literal

from .cloudwatch import CloudWatchHistory, CloudWatchScope
from .native_metrics import NativeAccessDenied, NativeTimeout
from .prometheus import LivePrometheus
from .zabbix import ZabbixHistory, ZabbixScope

SOURCE_PREFIX = "source:"
SOURCE_NAMES = {"source:loki": "Loki 日志", "source:tempo": "Tempo 追踪", "source:grafana": "Grafana 变更记录"}


class RecordedSourcesChanged(ValueError):
    """The saved query scope cannot be used with the current data sources."""


@dataclass(frozen=True)
class MetricReader:
    name: str
    labels: dict[str, str]
    client: LivePrometheus | ZabbixHistory | CloudWatchHistory | None
    error: str = ""
    uses_default_source: bool = False
    address: str = ""
    native: ZabbixScope | CloudWatchScope | None = None
    error_state: str = "not_configured"

    def public(self):
        return {"id": self.name, "labels": self.labels, "uses_default_source": self.uses_default_source,
                **(self.native.target() if self.native else {})}


@dataclass(frozen=True)
class BoundSource:
    address: str
    request_headers: dict[str, str] | None = field(repr=False)
    labels: dict[str, str]
    tags: tuple[str, ...]

    def url(self):
        return self.address

    def headers(self):
        if self.request_headers is None:
            raise ValueError("数据源凭据或租户设置缺失，无法按已配置的范围查询。")
        return self.request_headers


@dataclass(frozen=True)
class MetricRoutes:
    readers: dict[str, MetricReader]
    probes: dict[str, str]
    snapshot: dict[str, str]
    auxiliary: dict[str, BoundSource]

    def for_probe(self, key):
        return self.readers[self.probes.get(key, "default")]


def resolve_bound_sources(bindings):
    env_names = {key for binding in bindings.values() for key in (binding.url_env, binding.tenant_env, binding.token_env) if key}
    env = {key: os.environ.get(key, "") for key in env_names}
    identities, sources = {}, {}
    # Validate every endpoint before opening any client, so a changed scope cannot send a fresh query.
    for name, binding in bindings.items():
        try:
            address = binding.url(environ=env)
        except ValueError:
            address = ""
        try:
            headers = binding.headers(environ=env)
        except ValueError:
            headers = None
        tenant = env.get(binding.tenant_env or "", "")
        identity = [address, tenant, binding.labels]
        if name.startswith(SOURCE_PREFIX):
            identity.append(binding.tags)
        elif binding.native:
            identity.append(binding.native.model_dump())
        identities[name] = sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        sources[name] = BoundSource(address, headers, dict(binding.labels), tuple(binding.tags))
    return sources, identities


def metric_fingerprints(snapshot):
    return {name: digest for name, digest in (snapshot or {}).items() if not name.startswith(SOURCE_PREFIX)}


def validate_recorded_metrics(address, metrics, expected_url, expected_snapshot):
    if expected_url is not None and address != expected_url:
        raise RecordedSourcesChanged("原调查的数据源地址已变化，请按当前配置重新调查。")
    if expected_snapshot is not None and metric_fingerprints(expected_snapshot) != metrics:
        raise RecordedSourcesChanged("指标目标的地址、租户或标签已变化，请按当前目录重新调查。")


def require_report_metric_sources(scope, report):
    """Validate stored source identity locally without reconnecting to monitoring."""
    if report:
        sources, metrics = resolve_bound_sources(scope.metric_bindings())
        validate_recorded_metrics(sources["default"].address, metrics, report.get("prometheus_url"), report.get("metric_routes"))


def report_metric_source_issue(scope, report):
    try:
        require_report_metric_sources(scope, report)
    except RecordedSourcesChanged as error:
        return str(error)
    return None


def open_metric_routes(scope, open_client, *, open_native=None, expected_url=None, expected_snapshot=None,
                       auxiliary_mode: Literal["current", "recorded", "none"] = "current", connect_metrics=True):
    bindings = scope.metric_bindings()
    auxiliary_bindings = {name: binding for name, binding in scope.sources.items()
                          if name in ("loki", "tempo", "grafana") and auxiliary_mode != "none"}
    sources, identities = resolve_bound_sources({**bindings, **{SOURCE_PREFIX + name: binding for name, binding in auxiliary_bindings.items()}})
    readers, connections = {}, {}

    metrics = metric_fingerprints(identities)
    auxiliary = {name: fingerprint for name, fingerprint in identities.items() if name.startswith(SOURCE_PREFIX)}
    stored_auxiliary = {name: digest for name, digest in (expected_snapshot or {}).items() if name.startswith(SOURCE_PREFIX)}
    validate_recorded_metrics(sources["default"].address, metrics, expected_url, expected_snapshot)
    if auxiliary_mode == "recorded" and stored_auxiliary and stored_auxiliary != auxiliary:
        changed = sorted(SOURCE_NAMES.get(name, "辅助数据源") for name in stored_auxiliary.keys() | auxiliary.keys()
                         if stored_auxiliary.get(name) != auxiliary.get(name))
        raise RecordedSourcesChanged("、".join(changed) + "的数据源范围已变化，请按当前目录重新调查。")
    if auxiliary_mode == "recorded" and auxiliary and not stored_auxiliary:
        raise RecordedSourcesChanged("原调查缺少辅助数据源的范围记录，请重新调查后再读取日志、追踪或变更记录。")

    for name in metrics:
        source = sources[name]
        address = source.address
        configured = bindings[name].native
        if not connect_metrics:
            readers[name] = MetricReader(name, source.labels, None, uses_default_source=name == "default",
                                         address=address, native=configured)
            continue
        try:
            if not address:
                raise ValueError("指标来源地址未配置或无效。")
            headers = source.headers()
            connection = (configured.provider if configured else "prometheus", address, tuple(sorted(headers.items())))
            if connection not in connections:
                if configured:
                    if open_native is None:
                        raise ValueError("原生指标客户端不可用。")
                    connections[connection] = open_native(configured, address, headers)
                else:
                    connections[connection] = open_client(address, headers)
            client = connections[connection]
            reader = MetricReader(name, source.labels, client,
                                  uses_default_source=name == "default" or client is readers["default"].client,
                                  address=address, native=configured)
        except ValueError as error:
            state = ("denied" if isinstance(error, NativeAccessDenied) else
                     "timeout" if isinstance(error, NativeTimeout) else "not_configured")
            reader = MetricReader(name, source.labels, None, str(error), uses_default_source=name == "default",
                                  address=address, native=configured, error_state=state)
        readers[name] = reader
    # Metric-only operations carry forward auxiliary provenance without reconnecting to those sources.
    snapshot = {**metrics, **stored_auxiliary} if auxiliary_mode == "none" else identities
    return MetricRoutes(readers, scope.resolved_metric_probes(), snapshot,
                        {name: sources[SOURCE_PREFIX + name] for name in auxiliary_bindings})
