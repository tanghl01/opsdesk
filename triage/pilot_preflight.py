"""Check the live intake and monitoring configuration of named pilot services."""

import argparse
import json
import os
import re
import ssl
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path
from time import time
from urllib.parse import urlsplit

import httpx

from .desk_sources import ALERTS

SCOPE = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+){3}")
RELEASE_DIGEST = re.compile(r"[a-f0-9]{64}")


def request_object(client, method, path, **kwargs):
    try:
        response = client.request(method, path, **kwargs)
        if not response.is_success:
            return {}, f"http_{response.status_code}"
        data = response.json()
    except httpx.TimeoutException:
        return {}, "timeout"
    except httpx.RequestError:
        return {}, "connection_error"
    except ValueError:
        return {}, "invalid_response"
    return (data, None) if isinstance(data, dict) else ({}, "invalid_response")


def pilot_server(value):
    url = urlsplit(value)
    local = url.hostname in ("localhost", "127.0.0.1", "::1")
    if (not url.hostname or url.username is not None or url.password is not None or url.fragment or url.query
            or url.scheme != "https" and not (url.scheme == "http" and local)):
        raise ValueError("团队试点请使用 HTTPS 服务地址。本机回归可以使用回环 HTTP 地址。")
    return value.rstrip("/")


def fresh_timestamp(value, end, since):
    return (type(value) in (int, float) and isfinite(value) and 0 < value <= end
            and (since is None or value >= since))


def alert_check(coverage, since, live_only):
    delivery = coverage["alert_delivery"]
    rows = []
    for receiver in delivery["receivers"]:
        live, test = receiver["last_live_at"], receiver["last_test_at"]
        checked_at = coverage["checked_at"]
        proof = "live" if fresh_timestamp(live, checked_at, since) else "test" if fresh_timestamp(test, checked_at, since) else None
        usable = (receiver["auto_investigate"] and receiver["credential_configured"] and
                  (proof == "live" if live_only else proof is not None))
        rows.append({"id": receiver["id"], "provider": receiver["provider"], "proof": proof,
                     "last_live_at": live, "last_test_at": test,
                     "automatic": receiver["auto_investigate"], "credential_configured": receiver["credential_configured"],
                     "usable": usable})
    if delivery["state"] != "visible":
        reason = delivery["state"]
    elif not any(row["automatic"] and row["credential_configured"] for row in rows):
        reason = "no_configured_automatic_receiver"
    elif not any(row["usable"] for row in rows):
        reason = "no_recent_live_delivery" if live_only else "no_recent_matched_delivery"
    else:
        reason = None
    return {"status": "ready" if reason is None else "not_ready", "reason": reason, "receivers": rows}


def service_result(service, coverage, since, live_only):
    if not service.get("scope_revision") or coverage.get("scope") != service["id"]:
        return {"id": service["id"], "status": "not_ready", "reason": "scope_not_verified"}
    if coverage.get("scope_revision") != service["scope_revision"]:
        return {"id": service["id"], "status": "not_ready", "reason": "scope_configuration_changed"}
    alerts = alert_check(coverage, since, live_only)
    checked = {row["probe"]: row for row in coverage["metrics"] if row["required"]}
    metrics = []
    for rule in service["recovery"]:
        probe = rule["probe"]
        row = checked.get(probe, {})
        state = row.get("state", "not_read")
        metrics.append({"probe": probe, "state": state, "target": (row.get("metric_target") or {}).get("id", "default"),
                        "ready_instances": (row.get("instance_coverage") or {}).get("ready"),
                        "total_instances": (row.get("instance_coverage") or {}).get("total")})
    scrapes = [{"id": "default", "signal": coverage["signal"]}, *coverage["metric_targets"]]
    targets = [{"id": row["id"], "state": row["signal"]["state"], "last_sample": row["signal"].get("last_sample"),
                "healthy": row["signal"].get("healthy_series"), "total": row["signal"].get("series")} for row in scrapes]
    # A company may use a compatible metrics gateway with no matching up series. Actual scoped recovery reads still prove access.
    scrape_failures = [row["id"] for row in targets if row["state"] not in ("ready", "empty")]
    auxiliaries = {row["source"]: row["state"] for row in coverage["sources"]}
    aux_state = {name: auxiliaries.get(name, "not_read") for name in service["sources"]
                 if name in ("loki", "tempo", "grafana")}
    ready = (alerts["status"] == "ready" and bool(metrics) and all(row["state"] == "ready" for row in metrics)
             and not scrape_failures and all(state in ("ready", "empty") for state in aux_state.values()))
    return {"id": service["id"], "status": "ready" if ready else "not_ready", "scope_revision": coverage["scope_revision"],
            "metric_provider": coverage.get("metric_provider"),
            "checked_at": coverage["checked_at"], "windows": {"current": coverage["current"], "baseline": coverage["baseline"]},
            "alert_delivery": alerts, "metric_targets": targets, "scrape_failures": scrape_failures,
            "recovery_checks": metrics, "auxiliary_sources": aux_state}


def team_health(client):
    health, error = request_object(client, "GET", "/api/team/health")
    if error == "http_404":
        health, error = request_object(client, "GET", "/healthz")
    return health, error


def check_preflight(client, services, *, since=None, live_only=False, expected_release=None, required_providers=()):
    report = {"kind": "live_intake_preflight", "status": "not_ready", "started_at": time(), "services": [],
              "since": since, "live_alert_only": live_only}
    health, error = team_health(client)
    ready = health.get("status") == "ready" and health.get("mode") == "team"
    report["release"] = health.get("release")
    release_digest = health.get("release_manifest_sha256")
    if isinstance(release_digest, str) and RELEASE_DIGEST.fullmatch(release_digest):
        report["release_manifest_sha256"] = release_digest
    if error or not ready or (expected_release and report["release"] != expected_release):
        return {**report, "reason": error or ("release_mismatch" if ready else "team_mode_not_ready")}
    session, error = request_object(client, "GET", "/api/team/session")
    if error or session.get("authenticated") is not True:
        return {**report, "reason": error or "authentication_required"}
    directory, error = request_object(client, "GET", "/api/pilot/catalog")
    entries = directory.get("services")
    if (error or not isinstance(entries, list) or any(not isinstance(row, dict) or not isinstance(row.get("id"), str)
                                                     for row in entries)):
        return {**report, "reason": error or "catalog_unavailable"}
    catalog = {row["id"]: row for row in entries}
    if len(catalog) != len(entries):
        return {**report, "reason": "catalog_has_duplicate_services"}
    for identifier in services:
        service = catalog.get(identifier)
        if service is None:
            result = {"id": identifier, "status": "not_ready", "reason": "not_in_authorized_catalog"}
        elif service.get("can_operate") is not True:
            result = {"id": identifier, "status": "not_ready", "reason": "event_operator_required"}
        else:
            data, error = request_object(client, "POST", "/api/team/coverage", json={"service": identifier})
            try:
                result = ({"id": identifier, "status": "not_ready", "reason": error} if error else
                          service_result(service, data, since, live_only))
            except (KeyError, ValueError, TypeError):
                result = {"id": identifier, "status": "not_ready", "reason": "invalid_coverage_response"}
        report["services"].append(result)
    providers = {receiver["provider"] for row in report["services"] for receiver in row.get("alert_delivery", {}).get("receivers", ())
                 if receiver["usable"]}
    report.update(verified_alert_providers=sorted(providers), missing_alert_providers=sorted(set(required_providers) - providers))
    if report["services"] and all(row["status"] == "ready" for row in report["services"]) and not report["missing_alert_providers"]:
        if "release_manifest_sha256" in report:
            final, error = team_health(client)
            if error or final.get("status") != "ready" or final.get("mode") != "team":
                return {**report, "reason": "final_release_check_unavailable"}
            if (final.get("release"), final.get("release_manifest_sha256")) != (report["release"], release_digest):
                return {**report, "reason": "release_changed_during_preflight"}
        report["status"] = "ready"
    return report


def main():
    parser = argparse.ArgumentParser(description="用值班账号核对在线试点服务的告警与监控接入。")
    parser.add_argument("--server", required=True)
    parser.add_argument("--service", action="append", required=True, help="完整服务 ID，可重复指定。")
    parser.add_argument("--since", help="匹配投递的最早时间，使用带时区的 ISO 8601 时间。")
    parser.add_argument("--live-alert-only", action="store_true", help="要求实际触发的告警匹配记录。")
    parser.add_argument("--require-provider", action="append",
                        choices=tuple(name for name, (_, _, mode, _) in ALERTS.items() if mode != "none"), default=[],
                        help="要求指定平台在本批服务内至少有一条通过的投递证明。可重复指定。")
    parser.add_argument("--expect-release")
    parser.add_argument("--ca-file", type=Path, help="HTTPS 网关使用的企业 CA PEM 文件。")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    try:
        address = pilot_server(args.server)
        token = os.environ.get("TRIAGE_ACCESS_TOKEN", "").strip()
        if not token or any(not SCOPE.fullmatch(item) for item in args.service):
            raise ValueError("请设置 TRIAGE_ACCESS_TOKEN，并填写完整服务 ID。")
        start = datetime.fromisoformat(args.since) if args.since else None
        if start and (start.tzinfo is None or start > datetime.now(timezone.utc)):
            raise ValueError("投递起始时间须包含时区，且不能晚于当前。")
        verify = ssl.create_default_context(cafile=args.ca_file) if args.ca_file else True
        with httpx.Client(base_url=address, headers={"Authorization": f"Bearer {token}"}, timeout=120, verify=verify,
                          follow_redirects=False, trust_env=False) as client:
            report = check_preflight(client, list(dict.fromkeys(args.service)), since=start.timestamp() if start else None,
                                     live_only=args.live_alert_only, expected_release=args.expect_release,
                                     required_providers=args.require_provider)
        output = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        if args.out:
            with args.out.open("x", encoding="utf-8") as file:
                file.write(output)
        print(output, end="")
    except (OSError, ValueError) as error:
        parser.error(str(error))
    return 0 if report["status"] == "ready" else 1


if __name__ == "__main__":
    raise SystemExit(main())
