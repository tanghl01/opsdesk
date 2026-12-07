"""Prepare delegated monitoring enrollment and check the staged metric contract."""

import argparse
import json
import math
import os
import re
from pathlib import Path
from time import time

from pydantic import ValidationError

from .desk_coverage import metric_coverage
from .maintenance import stage_destination
from .pilot import AlertInvestigation, Catalog, EnrollmentProfile, parse_base_catalog
from .pilot_session import ScopedWindow, connected_metric_routes
from .prometheus import duration_seconds
from .team_enrollment import setup_check
from .team_routing import route_alert


DIMENSIONS = ("environment", "cluster", "namespace")
PROFILES = {
    "http": (
        {"probe": "http_5xx", "sample_probe": "http_samples", "max_value": 1},
        {"probe": "http_p95", "sample_probe": "http_latency_samples", "max_value": 500},
        {"probe": "http_rps", "sample_probe": "http_samples", "min_traffic_ratio": 0.8},
    ),
    "availability": (
        {"probe": "probe_ok", "sample_probe": "probe_samples", "min_value": 99},
        {"probe": "scrape", "sample_probe": "scrape_samples", "min_value": 99, "per_instance": True},
    ),
    "disk": ({"probe": "disk_free", "sample_probe": "disk_free_samples", "min_value": 15},),
}


def variable_name(value):
    if not re.fullmatch(r"[A-Z_][A-Z0-9_]*", value):
        raise argparse.ArgumentTypeError("请输入环境变量名称。")
    return value


def pairs(values, *, what):
    result = {}
    for pair in values:
        key, separator, value = pair.partition("=")
        if (not separator or not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", key)
                or key.startswith("__") or key in result or not value.strip() or len(value) > 200):
            raise ValueError(f"{what}须用不重复的 NAME=VALUE。")
        result[key] = value
    return result


def recovery_preset(preset, thresholds, minimum):
    rules = [dict(rule) for rule in PROFILES[preset]]
    if thresholds.keys() - {rule["probe"] for rule in rules}:
        raise ValueError("只能调整当前复测方案内的指标阈值。")
    for rule in rules:
        key = rule["probe"]
        if key in thresholds:
            try:
                value = float(thresholds[key])
            except ValueError as error:
                raise ValueError(f"{key} 的阈值须为数值。") from error
            is_percent = key not in ("http_rps", "http_p95")
            if not math.isfinite(value) or value < 0 or (is_percent and value > 100) or (key == "http_p95" and value == 0):
                raise ValueError(f"{key} 的阈值超出有效范围。")
            rule["max_value" if key in ("http_5xx", "http_p95") else "min_value"] = value
        rule["min_samples"] = (100 if preset == "http" else 3) if minimum is None else minimum
    return rules


def build_catalog(args):
    if not re.fullmatch(r"[a-zA-Z0-9_.-]+(/[a-zA-Z0-9_.-]+){3}", args.scope) or len(args.scope) > 200:
        raise ValueError("服务范围格式为 service/environment/cluster/namespace。")
    target, environment, cluster, namespace = args.scope.split("/")
    if not args.name.strip() or not args.metric_job.strip() or len(args.metric_job) > 200:
        raise ValueError("服务名称和指标 job 须填写有效内容。")
    scope_labels = {"environment": "env", "cluster": "cluster", "namespace": "namespace"}
    aliases = pairs(args.alert_scope_label, what="告警范围标签")
    if aliases.keys() - set(DIMENSIONS):
        raise ValueError("告警范围支持 environment、cluster 和 namespace。")
    scope_labels.update(aliases)
    expected = {scope_labels[key]: value for key, value in zip(DIMENSIONS, (environment, cluster, namespace))}
    labels = pairs(args.alert_label, what="告警匹配标签") or {"job": args.metric_job}
    if any(labels.get(key, value) != value for key, value in expected.items()):
        raise ValueError("告警匹配标签与团队服务范围冲突。")
    metric_labels = pairs(args.metric_label, what="指标筛选标签")
    if "job" in metric_labels:
        raise ValueError("请通过 --metric-job 指定指标的 job 标签。")
    metric_labels["job"] = args.metric_job
    operators = {group.strip() for group in args.operator_group}
    viewers = {group.strip() for group in args.viewer_group}
    if "" in operators | viewers:
        raise ValueError("权限组名称不能为空。")
    profile = EnrollmentProfile(
        id=args.profile_id or target, name=args.name.strip(), owner_team=args.owner_team or namespace,
        environment=environment, cluster=cluster, namespace=namespace, registration_groups=operators,
        groups=operators | viewers, event_operators=operators,
        provider=args.alert_provider, token_env=args.webhook_token_env, scope_labels=scope_labels,
        recovery_profile=args.preset if args.preset != "disk" else "custom",
        recovery=recovery_preset(args.preset, pairs(args.threshold, what="复测阈值"), args.minimum_samples),
        alert_investigation={"window": args.window, "baseline_offset": args.baseline_offset},
        targets={target: {"name": args.name.strip(), "source": "prometheus", "labels": {**labels, **expected},
                          "binding": {"url_env": args.prometheus_url_env, "token_env": args.prometheus_token_env,
                                      "tenant_env": args.prometheus_tenant_env, "labels": metric_labels}}},
    )
    receiver = profile.receiver({target: profile.scope(target, args.name.strip())})
    if route_alert(receiver, {**labels, **expected}) != ("matched", args.scope):
        raise ValueError("生成的告警标签与登记范围冲突。请检查环境、集群及命名空间的标签。")
    base = parse_base_catalog(args.base_catalog.read_text(encoding="utf-8-sig")) if args.base_catalog else Catalog(services=[])
    if any(scope.id == args.scope for scope in base.services):
        raise ValueError("该服务已登记在现有目录。请选择新服务或保持现有配置。")
    combined = Catalog(services=base.services, alert_receivers=base.alert_receivers,
                       enrollment_profiles=[*base.enrollment_profiles, profile])
    data = combined.model_dump_json(indent=2, exclude_none=True)
    parse_base_catalog(data)
    with stage_destination(args.out) as path:
        path.write_text(data + "\n", encoding="utf-8")
    return {"status": "generated", "catalog": str(args.out), "profile": profile.id, "scope": args.scope,
            "webhook_path": f"/api/team/receivers/{profile.receiver_id}/webhook"}


def inspect_scope(scope, setup_issue):
    policy = scope.alert_investigation or AlertInvestigation()
    anchor = time() - scope.metric_lag_seconds()
    window = duration_seconds(policy.window)
    offset = duration_seconds(policy.baseline_offset or policy.window)
    with connected_metric_routes(scope, policy.window, policy.baseline_offset, anchor, auxiliary_mode="none") as routes:
        reader = routes.readers["default"]
        clock = ScopedWindow(reader.address, window, offset, anchor, scope.id)
        coverage = metric_coverage(clock, reader.labels["job"], reader.labels, (), scope, metric_routes=routes)
    metrics = [{name: row[name] for name in ("probe", "title", "state", "samples", "min_samples")}
               for row in coverage if row["required"]]
    ready = bool(metrics) and not setup_issue and all(row["state"] == "ready" for row in metrics)
    return {"scope": scope.id, "status": "ready_for_test_delivery" if ready else "needs_configuration",
            "scope_revision": scope.revision(), "setup_issue": setup_issue,
            "windows": {"baseline": [anchor - offset - window, anchor - offset],
                        "current": [anchor - window, anchor]},
            "metrics": metrics}


def inspect_catalog(args):
    directory = parse_base_catalog(args.catalog.read_text(encoding="utf-8-sig"))
    if args.service:
        if args.target:
            raise ValueError("--target 只适用于 --profile-id。")
        scope = next((item for item in directory.services if item.id == args.service), None)
        if scope is None:
            raise ValueError("找不到指定的已配置服务，请填写完整服务 ID。")
        receivers = [{"id": receiver.id, "provider": receiver.provider, "automatic": receiver.auto_investigate,
                      "credential_configured": bool(os.getenv(receiver.token_env))}
                     for receiver in directory.alert_receivers
                     if any(route.scope == scope.id and route_alert(receiver, route.labels) == ("matched", scope.id)
                            for route in receiver.routes)]
        issue = None
        if not any(row["automatic"] for row in receivers):
            issue = "请配置能唯一匹配该服务并自动调查的告警接收器。"
        elif not any(row["automatic"] and row["credential_configured"] for row in receivers):
            issue = "请在部署环境配置告警接收器凭据。"
        targets = [{**inspect_scope(scope, issue), "receivers": receivers}]
    else:
        profile = next((item for item in directory.enrollment_profiles if item.id == args.profile_id), None)
        if not profile or (args.target and args.target not in profile.targets):
            raise ValueError("找不到指定的接入配置或目标。")
        selected = [args.target] if args.target else list(profile.targets)
        targets = [inspect_scope(profile.scope(key, profile.targets[key].name), setup_check(profile, profile.targets[key]))
                   for key in selected]
    ready = all(item["status"] == "ready_for_test_delivery" for item in targets)
    return {"status": "ready_for_test_delivery" if ready else "needs_configuration", "targets": targets}


def main():
    parser = argparse.ArgumentParser(description="生成团队监控目录并在发布前核对指标样本。")
    commands = parser.add_subparsers(dest="command", required=True)
    generate = commands.add_parser("generate", help="准备 Prometheus 兼容数据源的首接目录。")
    generate.add_argument("--out", type=Path, required=True)
    generate.add_argument("--base-catalog", type=Path)
    for field in ("scope", "name", "metric-job"):
        generate.add_argument("--" + field, required=True)
    generate.add_argument("--profile-id")
    generate.add_argument("--owner-team")
    generate.add_argument("--operator-group", action="append", required=True)
    for field in ("viewer-group", "metric-label", "alert-label", "alert-scope-label", "threshold"):
        generate.add_argument("--" + field, action="append", default=[])
    generate.add_argument("--prometheus-url-env", type=variable_name, required=True)
    generate.add_argument("--prometheus-token-env", type=variable_name)
    generate.add_argument("--prometheus-tenant-env", type=variable_name)
    generate.add_argument("--webhook-token-env", type=variable_name, required=True)
    generate.add_argument("--alert-provider", choices=("alertmanager", "grafana", "vmalert", "nightingale", "webhook"),
                          default="alertmanager")
    generate.add_argument("--preset", choices=tuple(PROFILES), default="http")
    generate.add_argument("--minimum-samples", type=int)
    generate.add_argument("--window", default="5m")
    generate.add_argument("--baseline-offset", default="15m")
    check = commands.add_parser("check", help="用当前部署环境的只读凭据核对已配置的目标。")
    check.add_argument("--catalog", type=Path, required=True)
    scopes = check.add_mutually_exclusive_group(required=True)
    scopes.add_argument("--profile-id", help="自主登记配置编号。")
    scopes.add_argument("--service", help="目录中已配置的完整服务 ID。")
    check.add_argument("--target", help="只检查指定自主登记目标。")
    args = parser.parse_args()
    try:
        result = build_catalog(args) if args.command == "generate" else inspect_catalog(args)
    except ValidationError as error:
        message = error.errors(include_input=False, include_url=False, include_context=False)[0]["msg"]
        parser.exit(2, message + "\n")
    except (OSError, ValueError) as error:
        parser.exit(2, str(error) + "\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if result["status"] == "needs_configuration" else 0


if __name__ == "__main__":
    raise SystemExit(main())
