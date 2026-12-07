"""Inspect deployment settings locally before connecting to any service."""

import argparse
import json
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from time import time
from urllib.parse import urlsplit

from .maintenance import read_only, stage_destination
from .oidc import https_url
from .pilot import Identity, enrollment_rows, merge_enrollments, parse_base_catalog
from .team_routing import route_alert, routing_labels, scope_label_keys

ENV_NAME = re.compile(r"[A-Z_][A-Z0-9_]*")


def finding(code, message, *, variables=(), severity="error"):
    result = {"code": code, "severity": severity, "message": message}
    names = sorted({name for name in variables if isinstance(name, str) and ENV_NAME.fullmatch(name)})
    if names:
        result["variables"] = names
    return result


def nonempty(environment, name):
    return bool(environment.get(name, "").strip())


def identity_findings(environment):
    checks = []
    issuer = environment.get("TRIAGE_OIDC_ISSUER", "").strip()
    if not https_url(issuer, issuer=True):
        checks.append(finding("oidc_issuer_invalid", "填写公司身份服务的 HTTPS 发行方。", variables=["TRIAGE_OIDC_ISSUER"]))
    elif urlsplit(issuer).hostname == "identity.example.com":
        checks.append(finding("oidc_example_origin", "把模板中的身份发行方换成试用团队的实际地址。",
                              variables=["TRIAGE_OIDC_ISSUER"], severity="warning"))
    if not nonempty(environment, "TRIAGE_OIDC_AUDIENCE"):
        checks.append(finding("oidc_audience_missing", "填写 OpsDesk 的 API Audience。", variables=["TRIAGE_OIDC_AUDIENCE"]))
    ca = environment.get("TRIAGE_OIDC_CA_FILE")
    if ca and not (Path(ca).is_file() and os.access(ca, os.R_OK)):
        checks.append(finding("oidc_ca_unreadable", "让部署账号可以读取企业 CA 文件。", variables=["TRIAGE_OIDC_CA_FILE"]))
    origin = environment.get("TRIAGE_PUBLIC_ORIGIN", "").strip()
    if origin:
        if not https_url(origin, issuer=True) or urlsplit(origin).path not in ("", "/"):
            checks.append(finding("public_origin_invalid", "填写浏览器访问的 HTTPS 源地址。", variables=["TRIAGE_PUBLIC_ORIGIN"]))
    else:
        checks.append(finding("public_origin_inferred", "通过网关部署时可明确设置网页的 HTTPS 源地址。",
                              variables=["TRIAGE_PUBLIC_ORIGIN"], severity="warning"))
    for key in ("TRIAGE_GATEWAY_LOGIN_PATH", "TRIAGE_GATEWAY_LOGOUT_PATH"):
        path = environment.get(key, "").strip()
        if path and (not path.startswith("/") or path.startswith("//") or "\\" in path or any(c.isspace() for c in path)):
            checks.append(finding("gateway_path_invalid", "登录或退出入口应使用同一站点的相对路径。", variables=[key]))
    if not nonempty(environment, "TRIAGE_METRICS_TOKEN"):
        checks.append(finding("metrics_token_missing", "需要采集 OpsDesk 运行指标时，配置独立的抓取令牌。",
                              variables=["TRIAGE_METRICS_TOKEN"], severity="warning"))
    return checks


def deployment_findings(environment):
    findings = identity_findings(environment)
    events = environment.get("TRIAGE_DB")
    enrollments = environment.get("TRIAGE_CATALOG_ENROLLMENTS")
    if events and enrollments and Path(events).resolve() == Path(enrollments).resolve():
        findings.append(finding("database_paths_overlap", "分别设置事件库和服务登记库。",
                                variables=["TRIAGE_DB", "TRIAGE_CATALOG_ENROLLMENTS"]))
    missing = [name for name in ("TRIAGE_MODEL", "TRIAGE_API_KEY") if not nonempty(environment, name)]
    if missing:
        findings.append(finding("model_settings_missing", "配置团队批准的模型及凭据后，模型可参与排查规划。当前按规则取证。",
                                variables=missing, severity="warning"))
    return findings


def binding_findings(binding, environment):
    variables = {"data_address_missing": binding.url_env, "reader_token_missing": binding.token_env,
                 "reader_tenant_missing": binding.tenant_env}
    messages = {"data_address_missing": "填写数据源地址。", "reader_token_missing": "配置数据源的只读凭据。",
                "reader_tenant_missing": "配置数据源的只读租户。"}
    checks = [finding(code, messages[code], variables=[name]) for code, name in variables.items()
              if name and not nonempty(environment, name)]
    if binding.cloudwatch:
        checks.append(finding("aws_role_needs_live_check", "在线预检时核对 AWS 角色、账户和只读权限。",
                              severity="runtime"))
    elif binding.url_env and nonempty(environment, binding.url_env):
        try:
            binding.url(environ=environment)
        except ValueError:
            checks.append(finding("data_address_invalid", "数据源地址应为有效的 HTTP 或 HTTPS 查询地址。",
                                  variables=[binding.url_env]))
    return checks


def receiver_findings(receiver, scope, environment, identity):
    checks = []
    if not nonempty(environment, receiver.token_env):
        checks.append(finding("receiver_token_missing", "配置该告警接收器的 Bearer 令牌。",
                              variables=[receiver.token_env]))
    if not receiver.auto_investigate:
        checks.append(finding("auto_investigation_disabled", "此接收器需要值班员手动启动调查。", severity="warning"))
    for route in receiver.routes:
        if route.scope != scope.id:
            continue
        labels = dict(route.labels)
        env_keys = scope_label_keys(receiver, "environment")
        if not any(key in labels for key in env_keys):
            labels[receiver.scope_labels.get("environment", "environment")] = scope.id.split("/")[1]
        state, target = route_alert(receiver, routing_labels(receiver, labels))
        if state != "matched" or target != scope.id:
            checks.append(finding("route_" + (state if state != "matched" else "other_service"),
                                  "核对环境、集群、命名空间与用于区分服务的路由标签。"))
            break
    if identity and not identity.groups & receiver.review_groups:
        checks.append(finding("receiver_review_role_missing", "所填用户组无法核对该接收器的投递。"))
    return checks


def scope_report(scope, receivers, environment, identity, registration):
    checks = []
    if scope.event_operators is None:
        checks.append(finding("viewers_can_operate", "当前查看组也可以执行调查和复测。可配置独立的事件操作组。",
                              severity="warning"))
    if identity and not scope.can_operate(identity):
        checks.append(finding("scope_operator_role_missing", "所填用户组需同时满足服务查看和事件操作权限。"))
    if not receivers:
        checks.append(finding("receiver_route_missing", "为该服务绑定告警接收器和范围标签。"))
    targets = {**scope.metric_bindings(), **{"aux:" + key: value for key, value in scope.sources.items()
                                         if key in ("loki", "tempo", "grafana")}}
    assigned = scope.resolved_metric_probes()
    required = {assigned.get(probe, "default") for probe in scope.required_probes()}
    sources = []
    for key, binding in sorted(targets.items()):
        findings = binding_findings(binding, environment)
        if key not in required:
            for item in findings:
                if item["severity"] == "error":
                    item["severity"] = "warning"
        provider = binding.native.provider if binding.native else key[4:] if key.startswith("aux:") else "prometheus"
        sources.append({"target": key, "provider": provider, "required_for_recovery": key in required, "findings": findings})
    routes = [{"receiver": receiver.id, "provider": receiver.provider,
               "findings": receiver_findings(receiver, scope, environment, identity)} for receiver in receivers]
    for row in routes:
        row["config_available"] = all(item["severity"] != "error" for item in row["findings"])
    if any(row["config_available"] for row in routes):
        for row in routes:
            for item in row["findings"]:
                if item["severity"] == "error":
                    item["severity"] = "warning"
    return {"service": scope.id, "registration": registration, "findings": checks, "metric_sources": sources,
            "alert_receivers": routes, "required_metrics": [rule.probe for rule in scope.recovery]}


def inspect_configuration(base, enrollment, environment, selected=(), groups=()):
    catalog = base
    if enrollment is not None:
        with closing(read_only(enrollment)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='team_enrollment'").fetchone():
                catalog = merge_enrollments(catalog, enrollment_rows(db))
    eligible = {item.id: (item, "registered", [receiver for receiver in catalog.alert_receivers
                                              if any(route.scope == item.id for route in receiver.routes)])
                for item in catalog.services}
    for profile in base.enrollment_profiles:
        targets = {key: profile.scope(key, target.name) for key, target in profile.targets.items()}
        receiver = profile.receiver(targets)
        for scope in targets.values():
            eligible.setdefault(scope.id, (scope, "available_to_register", [receiver]))
    selected = set(selected) or set(eligible)
    checks = deployment_findings(environment)
    identity = Identity("local-config-preview", frozenset(groups), time() + 60) if groups else None
    for identifier in sorted(selected - eligible.keys()):
        checks.append({**finding("service_not_in_catalog", "服务不在目录或授权登记目标中。"), "service": identifier})
    if not selected:
        checks.append(finding("no_service_configured", "先配置一个服务或授权登记目标。"))
    results = [scope_report(scope, routes, environment, identity, registration)
               for identifier, (scope, registration, routes) in sorted(eligible.items()) if identifier in selected]
    findings = checks + [item for row in results for item in row["findings"]]
    findings += [item for row in results for source in row["metric_sources"] for item in source["findings"]]
    findings += [item for row in results for receiver in row["alert_receivers"] for item in receiver["findings"]]
    return {"kind": "local_deployment_preflight",
            "status": "needs_configuration" if any(item["severity"] == "error" for item in findings) else "ready_for_live_preflight",
            "findings": checks, "services": results, "group_mapping_checked": bool(groups),
            "live_checks": ["oidc_token_and_groups", "webhook_delivery_and_routing", "read_only_metric_and_recovery_queries"]}


def main():
    parser = argparse.ArgumentParser(description="检查 OpsDesk 部署配置，只读取本地目录和环境变量。")
    parser.add_argument("--catalog", type=Path)
    parser.add_argument("--enrollments", type=Path)
    parser.add_argument("--service", action="append", default=[], help="完整服务 ID，可重复指定。")
    parser.add_argument("--group", action="append", default=[], help="值班账号实际所属的组，可重复指定。")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    catalog_path = args.catalog or (Path(os.environ["TRIAGE_CATALOG"]) if os.getenv("TRIAGE_CATALOG") else None)
    if not catalog_path:
        parser.error("请提供 --catalog 或设置 TRIAGE_CATALOG。")
    try:
        catalog = parse_base_catalog(catalog_path.read_text(encoding="utf-8-sig"))
        enrollment = args.enrollments
        if enrollment is None:
            configured = os.getenv("TRIAGE_CATALOG_ENROLLMENTS")
            inferred = Path(configured) if configured else catalog_path.with_suffix(catalog_path.suffix + ".enrollments.sqlite3")
            enrollment = inferred if inferred.is_file() else None
        report = inspect_configuration(catalog, enrollment, os.environ, args.service, args.group)
    except (OSError, ValueError, sqlite3.Error):
        parser.exit(2, "无法读取或校验目录及登记库，请检查文件、格式和访问权限。\n")
    result = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        try:
            with stage_destination(args.out) as staged:
                staged.write_text(result + "\n", encoding="utf-8")
        except OSError:
            parser.exit(2, "无法保存检查报告，请选择可写的新文件路径。\n")
    print(result)
    parser.exit(int(report["status"] == "needs_configuration"))


if __name__ == "__main__":
    main()
