import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from threading import Event, Thread
from time import time
from unittest.mock import Mock, patch

import httpx
from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
from openai import APITimeoutError, RateLimitError

from triage.auxiliary_evidence import summarize
from triage.first_team_trial import recorded_coverage_matches
from triage.memory import IncidentStore
from triage.knowledge_eval import Dataset, ReadOnlyDatabase, evaluate_knowledge
from triage.maintenance import backup_database, restore_database, verify_snapshot
from triage.metrics import prometheus_payload
from triage.ops_sources import AuxiliaryRead
from triage.pilot import Catalog, Identity, load_catalog
from triage.pilot_acceptance import model_queries
from triage.pilot_metrics import open_metric_routes, resolve_bound_sources
from triage.pilot_replay import IncidentReplay, replay_case
from triage.prometheus import LivePrometheus
from triage.routing_eval import Dataset as RoutingDataset, evaluate_routing
from triage.retrieval import RUNBOOKS
from triage.team_desk import LostLease, TeamDesk, create_team_router, iso
from triage.team_experience import recall_experience
from triage.team_knowledge import TeamKnowledge
from triage.team_routing import delivery_revision
from triage.zabbix import ZabbixHistory


class WorkerStopped(BaseException):
    pass


class EvidencePlanner:
    def __init__(self, failure=None, *, malformed=False):
        self.failure = failure
        self.malformed = malformed
        self.calls = 0

    def bind_tools(self, tools, *, tool_choice):
        self.tool = tools[0].name
        return self

    def invoke(self, messages):
        self.calls += 1
        if self.failure:
            raise self.failure
        if self.malformed:
            return AIMessage(content="", usage_metadata={"input_tokens": 6, "output_tokens": 3, "total_tokens": 9})
        data = json.loads(messages[-1].content)
        args = {"probes": [next(iter(data["available"]))], "reason": "优先核对未覆盖的监控信号"} if "available" in data else {}
        return AIMessage(content="", tool_calls=[{"name": self.tool, "args": args, "id": "planner-call"}],
                         usage_metadata={"input_tokens": 120, "output_tokens": 30, "total_tokens": 150})


class TeamDeskTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.prod_id = "orders/prod/east/commerce"
        self.dev_id = "orders/dev/east/commerce"
        scope = {"name": "Orders", "owner_team": "commerce", "groups": ["prod-oncall"],
                 "knowledge_editors": ["prod-kb"],
                 "sources": {"prometheus": {"url_env": "TEST_PROM", "token_env": "TEST_PROM_KEY", "tenant_env": "TEST_TENANT",
                                             "labels": {"job": "real-orders", "environment": "prod", "cluster": "east"}}},
                 "alert_investigation": {"window": "1m", "baseline_offset": "5m"},
                 "recovery": [{"probe": "scrape", "sample_probe": "scrape_samples", "min_value": 99, "min_samples": 3}]}
        self.raw_catalog = {
            "services": [
                {"id": self.prod_id, **scope},
                {"id": self.dev_id, **scope, "groups": ["dev-oncall"],
                 "sources": {"prometheus": {"url_env": "TEST_PROM", "labels": {"job": "dev-orders", "environment": "dev"}}}},
            ],
            "alert_receivers": [
                {"id": "grafana", "provider": "grafana", "token_env": "TEST_HOOK_KEY", "review_groups": ["intake"],
                 "routes": [{"scope": self.prod_id, "labels": {"alert_service": "orders", "env": "prod"}},
                            {"scope": self.dev_id, "labels": {"alert_service": "orders", "env": "dev"}}]},
            ],
        }
        self.catalog_path = folder / "catalog.json"
        self.save_catalog(self.raw_catalog)
        self.env = self.enterContext(patch.dict(os.environ, {"TRIAGE_CATALOG": str(self.catalog_path),
                                    "TEST_PROM": "https://prometheus.invalid", "TEST_PROM_KEY": "prom-key",
                                    "TEST_TENANT": "prod-tenant", "TEST_HOOK_KEY": "webhook-key"}))
        self.store = IncidentStore(folder / "ops.sqlite3")
        self.desk = TeamDesk(self.store)
        app = FastAPI()

        def access(authorization: str = Header(default="")):
            subjects = {"Bearer prod": ("oncall@example", {"prod-oncall"}),
                        "Bearer dev": ("dev@example", {"dev-oncall"}),
                        "Bearer intake": ("review@example", {"intake"}),
                        "Bearer prod-intake": ("lead@example", {"prod-oncall", "intake"}),
                        "Bearer observer": ("observer@example", {"prod-observer", "intake"}),
                        "Bearer editor": ("editor@example", {"prod-oncall", "prod-kb"})}
            if authorization not in subjects:
                raise HTTPException(401)
            subject, groups = subjects[authorization]
            return load_catalog(), Identity(subject, frozenset(groups), time() + 120)

        app.include_router(create_team_router(self.store, access))
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.started = time() - 600

    def save_catalog(self, value):
        self.catalog_path.write_text(json.dumps(value), encoding="utf-8")

    def coverage_result(self, checked_at, ready, *, anchor=None):
        scope = next(service for service in load_catalog().services if service.id == self.prod_id)
        _, metric_routes = resolve_bound_sources(scope.metric_bindings())
        end = checked_at if anchor is None else anchor
        return {"current": [end - 60, end], "checked_at": checked_at, "metric_routes": metric_routes,
                "recovery_coverage": {"ready": ready, "total": 1}}

    def configure_auxiliary_sources(self):
        sources = self.raw_catalog["services"][0]["sources"]
        fields = {"loki": {"labels": {"app": "orders", "environment": "prod"}},
                  "tempo": {"labels": {"service.name": "orders", "service.namespace": "commerce"}},
                  "grafana": {"tags": ["service:orders", "env:prod"]}}
        for name, scope in fields.items():
            prefix = "TEST_AUX_" + name.upper()
            sources[name] = {"url_env": prefix + "_URL", "token_env": prefix + "_KEY",
                             "tenant_env": prefix + "_TENANT", **scope}
            self.env[prefix + "_URL"] = f"https://{name}.invalid"
            self.env[prefix + "_KEY"] = name + "-read-key"
            self.env[prefix + "_TENANT"] = "42" if name == "grafana" else name + "-prod-tenant"
        self.save_catalog(self.raw_catalog)

    def post_alert(self, labels, fingerprint="event", status="firing", token="webhook-key"):
        return self.client.post("/api/team/receivers/grafana/webhook", headers={"Authorization": f"Bearer {token}"},
                                json={"status": status, "alerts": [{"labels": {"alertname": "failed probe", **labels},
                                      "fingerprint": fingerprint, "startsAt": iso(self.started)}]})

    def events(self, user="prod"):
        return self.get("/events", user).json()

    def get(self, url, user="prod"):
        return self.client.get("/api/team" + url, headers={"Authorization": "Bearer " + user})

    def action(self, identifier, action, user="prod", **payload):
        if action == "close" and "verification_id" not in payload:
            opened = self.get(f"/events/{identifier}", user)
            if opened.is_success:
                payload["verification_id"] = opened.json().get("verification_id")
        return self.client.post(f"/api/team/events/{identifier}/actions", headers={"Authorization": "Bearer " + user},
                                json={"action": action, **payload})

    def assign(self, identifier, service, user="prod-intake", reason="已从监控源核对环境和路由。"):
        return self.client.post(f"/api/team/events/{identifier}/assign",
                                headers={"Authorization": "Bearer " + user},
                                json={"service": service, "reason": reason})

    def knowledge(self, path="", user="editor", **payload):
        return self.client.post("/api/team/settings/knowledge" + path,
                                headers={"Authorization": "Bearer " + user}, json=payload)

    def experience(self, event_id, user="editor", **payload):
        return self.client.post(f"/api/team/events/{event_id}/experience",
                                headers={"Authorization": "Bearer " + user}, json=payload)

    def run_next(self, respond=None):
        requests = []

        def answer(request):
            requests.append(request)
            if respond:
                response = respond(request)
                if response is not None:
                    return response
            query = request.url.params["query"]
            value = "20" if "count_over_time" in query else "100"
            return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector",
                                      "result": [{"metric": {}, "value": [1, value]}]}})

        def create(*args, **kwargs):
            live = LivePrometheus(*args, **kwargs)
            live.http.close()
            live.http = httpx.Client(transport=httpx.MockTransport(answer))
            return live

        with patch("triage.pilot_session.LivePrometheus", side_effect=create):
            self.desk.execute(*self.desk.claim())
        return requests

    def test_non_prometheus_alerts_use_team_routing_and_event_lifecycle(self):
        receiver = self.raw_catalog["alert_receivers"][0]
        for name, details in {
                "zabbix": {},
                "nightingale": {"mapping": {"events": "/events", "name": "/title", "status": "/state",
                                            "opened": "/opened", "closed": "/closed", "identity": "/id",
                                            "labels": {"alert_service": "/service", "env": "/env"},
                                            "firing_values": "triggered", "resolved_values": "ended"}},
                "aws": {},
        }.items():
            self.raw_catalog["alert_receivers"].append({**receiver, "id": name, "provider": name, **details})
        self.save_catalog(self.raw_catalog)
        start, end = iso(self.started), iso(self.started + 60)
        labels = {"alert_service": "orders", "env": "prod"}
        cases = {
            "zabbix": (
                {"labels": labels, "event_id": "42", "status": "problem", "started_at": start},
                {"labels": labels, "event_id": "42", "status": "ok", "started_at": start, "ended_at": end}),
            "nightingale": (
                {"events": [{"id": "43", "title": "请求变慢", "service": "orders", "env": "prod", "state": "triggered", "opened": start}]},
                {"events": [{"id": "43", "title": "请求变慢", "service": "orders", "env": "prod", "state": "ended", "opened": start, "closed": end}]}),
        }
        detail = {"alarmName": "Orders alarm",
                  "configuration": {"metrics": [{"metricStat": {"metric": {"dimensions": labels}}}]}}
        alarm = {"timestamp": start, "value": "ALARM"}
        cases["aws"] = (
            {"region": "us-east-1", "detail": {**detail, "state": alarm}},
            {"region": "us-east-1", "detail": {**detail, "state": {"timestamp": end, "value": "OK"},
                                              "previousState": alarm}},
        )
        for name, (firing, resolved) in cases.items():
            with self.subTest(provider=name):
                path = f"/api/team/receivers/{name}"
                preview = self.client.post(path + "/preview", json={"envelope": json.dumps(firing)},
                                           headers={"Authorization": "Bearer prod-intake"})
                self.assertEqual(preview.status_code, 200, preview.text)
                self.assertEqual(preview.json()["alerts"][0]["service"]["id"], self.prod_id)
                self.assertFalse(any(row["source"] == name for row in self.events()))
                auth = {"Authorization": "Bearer webhook-key"}
                self.assertEqual(self.client.post(path + "/webhook", json=firing).status_code, 401)
                for payload, outcome in ((firing, "matched"), (firing, "duplicate"), (resolved, "resolved")):
                    reply = self.client.post(path + "/webhook", json=payload, headers=auth)
                    self.assertEqual(reply.status_code, 200, reply.text)
                    self.assertEqual(reply.json()[outcome], 1, reply.text)
                event, = [row for row in self.events() if row["source"] == name]
                self.assertEqual(event["alert_status"], "resolved")
                self.assertEqual(event["state"], "queued")
        self.assertFalse(self.events("dev"))
        by_id = {row["id"]: row for row in self.get("/receivers", "prod-intake").json()}
        self.assertEqual(by_id["zabbix"]["format"], "template")
        self.assertEqual(by_id["nightingale"]["format"], "mapping")
        self.assertEqual(by_id["aws"]["format"], "native")

    def test_zabbix_disk_alert_reads_only_bound_history_and_blocks_incomplete_recovery(self):
        scope = self.raw_catalog["services"][0]
        scope["sources"] = {"zabbix": {
            "url_env": "TEST_ZABBIX_URL", "token_env": "TEST_ZABBIX_TOKEN",
            "labels": {"job": "orders-host", "environment": "prod"},
            "zabbix": {"hostid": "10101", "items": {
                "disk_free": {"itemid": "55001", "aggregate": "min"},
                "disk_free_samples": {"itemid": "55001", "aggregate": "count"},
            }},
        }}
        scope["recovery"] = [{"probe": "disk_free", "sample_probe": "disk_free_samples", "min_value": 15, "min_samples": 3}]
        self.raw_catalog["alert_receivers"][0].update(id="zabbix", provider="zabbix")
        self.save_catalog(self.raw_catalog)
        self.env.update(TEST_ZABBIX_URL="https://zabbix.invalid", TEST_ZABBIX_TOKEN="readonly-zabbix")
        payload = {"event_id": "zbx-1234", "status": "firing", "started_at": iso(self.started),
                   "labels": {"alert_service": "orders", "env": "prod", "alertname": "磁盘空间告急", "hostid": "999"}}
        hook = self.client.post("/api/team/receivers/zabbix/webhook", json=payload,
                                headers={"Authorization": "Bearer webhook-key"})
        self.assertEqual(hook.json()["matched"], 1, hook.text)
        path = "/events/" + self.events()[0]["id"]
        identifier = path.rsplit("/", 1)[1]
        sample_phase = "baseline_and_fault"
        queries = []

        def read(request):
            body = json.loads(request.content)
            self.assertEqual(request.url.path, "/api_jsonrpc.php")
            self.assertEqual(request.headers["Authorization"], "Bearer readonly-zabbix")
            self.assertEqual(body["method"], "history.get")
            self.assertEqual(body["params"]["hostids"], ["10101"])
            self.assertEqual(body["params"]["itemids"], ["55001"])
            start, end = (body["params"][key] for key in ("time_from", "time_till"))
            self.assertEqual(end - start, 60)
            queries.append((start, end))
            before = end < self.started - 100
            value = 42 if before or sample_phase == "recovered" else 4
            rows = [{"clock": str(start + i), "ns": "0", "value": str(value), "itemid": "55001"}
                    for i in range(1, 2 if sample_phase == "low_samples" else 5)]
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": rows})

        def open_source(address, headers):
            reader = ZabbixHistory(address, headers)
            reader.http.close()
            reader.http = httpx.Client(headers=headers, transport=httpx.MockTransport(read))
            return reader

        with patch("triage.pilot_session.ZabbixHistory", side_effect=open_source):
            self.desk.execute(*self.desk.claim())
            detail = self.get(path).json()
            self.assertEqual(detail["state"], "complete", detail)
            evidence = {row["probe"]: row for row in detail["investigation"]["evidence"]}
            self.assertEqual((evidence["disk_free"]["baseline"], evidence["disk_free"]["current"]), (42, 4))
            self.assertEqual(evidence["disk_free"]["metric_target"]["provider"], "zabbix")
            self.assertEqual(evidence["disk_free_samples"]["current"], 4)
            coverage = self.client.post("/api/team/coverage",
                json={"service": self.prod_id, "at": iso(self.started + 60)}, headers={"Authorization": "Bearer prod"})
            self.assertEqual(coverage.status_code, 200, coverage.text)
            self.assertEqual(coverage.json()["recovery_coverage"], {"ready": 1, "total": 1})
            self.assertEqual(coverage.json()["signal"]["state"], "ready")
            self.assertEqual(self.action(identifier, "note", note="清理归档", changed_at=iso(time()-120)).status_code, 200)
            for sample_phase, expected in (("low_samples", "insufficient"), ("still_low", "not_recovered"),
                                           ("recovered", "recovered")):
                reply = self.action(identifier, "verify")
                self.assertEqual(reply.status_code, 200, reply.text)
                self.desk.execute(*self.desk.claim())
                detail = self.get(path).json()
                self.assertEqual(detail["recovery_status"], expected, detail)
                if expected != "recovered":
                    self.assertEqual(self.action(identifier, "close").status_code, 409)
            self.assertEqual(self.action(identifier, "close").json()["state"], "closed")
        self.assertEqual(len(queries), 7)
        self.assertEqual(self.get(path, "dev").status_code, 404)
        with closing(self.store.connect()) as db:
            self.assertEqual(db.execute("SELECT DISTINCT datasource FROM tool_audit").fetchall(), [("zabbix",)])

    def test_cloudwatch_cpu_routes_signed_read_scope_and_blocks_incomplete_recovery(self):
        scope = self.raw_catalog["services"][0]
        account, region, instance = "123456789012", "us-east-1", "i-00000000000000001"
        scope["sources"] = {"cloudwatch": {
            "labels": {"job": "orders-ec2", "environment": "prod"},
            "cloudwatch": {"region": region, "account_id": account, "namespace": "AWS/EC2",
                           "dimensions": {"InstanceId": instance}, "items": {
                               "cpu": {"metric": "CPUUtilization", "stat": "Maximum", "unit": "Percent"},
                               "cpu_samples": {"metric": "CPUUtilization", "stat": "SampleCount", "unit": "Percent"},
                           }},
        }}
        scope["alert_investigation"] = {"window": "5m", "baseline_offset": "10m"}
        scope["recovery"] = [{"probe": "cpu", "sample_probe": "cpu_samples", "max_value": 75, "min_samples": 4}]
        labels = {"account": account, "region": region, "InstanceId": instance, "env": "prod", "alertname": "OrdersCPUHigh"}
        self.raw_catalog["alert_receivers"][0].update(
            id="cloudwatch", provider="aws", routes=[{"scope": self.prod_id, "labels": labels}])
        self.save_catalog(self.raw_catalog)
        self.started -= 300
        alarm = {
            "source": "aws.cloudwatch", "detail-type": "CloudWatch Alarm State Change",
            "region": region, "account": account, "resources": [f"arn:aws:cloudwatch:{region}:{account}:alarm:OrdersCPUHigh"],
            "detail": {"alarmName": "OrdersCPUHigh",
                       "state": {"value": "ALARM", "timestamp": iso(self.started)},
                       "configuration": {"metrics": [{"metricStat": {"metric": {"dimensions": {"InstanceId": instance}}}}]}},
        }
        envelope = {"opsdesk_aws_event": alarm, "opsdesk_aws_environment": "prod", "opsdesk_aws_test": "true"}
        target = "/api/team/receivers/cloudwatch"
        auth = {"Authorization": "Bearer webhook-key"}
        receipt = self.client.post(target + "/webhook", json=envelope, headers=auth)
        self.assertEqual(receipt.json()["test_matched"], 1, receipt.text)
        self.assertEqual(self.events(), [])
        self.assertEqual(self.client.post(target + "/webhook", json=envelope).status_code, 401)
        wrong_arn = {**alarm, "resources": [f"arn:aws:cloudwatch:{region}:999999999999:alarm:OrdersCPUHigh"]}
        invalid = self.client.post(target + "/webhook", json={**envelope, "opsdesk_aws_event": wrong_arn}, headers=auth)
        self.assertEqual(invalid.status_code, 422)
        intake = self.get(f"/intake-readiness?service={self.prod_id}", "prod-intake").json()
        receiver, = intake["delivery"]["receivers"]
        self.assertIsNotNone(receiver["last_test_at"])
        self.assertIsNone(receiver["last_live_at"])
        sample, = receiver["routes"]
        preview = self.client.post(target + "/preview", json={"envelope": sample["preview_sample"]},
                                   headers={"Authorization": "Bearer prod-intake"})
        self.assertEqual(preview.json()["alerts"][0]["test_route"], "matched", preview.text)
        live = {**envelope, "opsdesk_aws_test": "false"}
        response = self.client.post(target + "/webhook", json=live, headers=auth)
        self.assertEqual(response.json()["matched"], 1, response.text)
        legacy = {**alarm, "detail": {**alarm["detail"], "alarmTags": {"env": "prod"}}}
        self.assertEqual(self.client.post(target + "/webhook", json=legacy, headers=auth).json()["duplicate"], 1)
        path = "/events/" + self.events()[0]["id"]
        identifier = path.rsplit("/", 1)[1]
        phase = "investigation"
        calls = []

        def metric(**query):
            self.assertEqual(query["Namespace"], "AWS/EC2")
            self.assertEqual(query["MetricName"], "CPUUtilization")
            self.assertEqual(query["Dimensions"], [{"Name": "InstanceId", "Value": instance}])
            self.assertEqual(set(query["Statistics"]), {"Maximum", "Minimum", "Sum", "SampleCount"})
            start, end = (int(query[key].timestamp()) for key in ("StartTime", "EndTime"))
            self.assertEqual((start % 60, end % 60, query["Period"]), (0, 0, 60))
            self.assertLessEqual(end - start, 300)
            calls.append((start, end))
            before = end < self.started
            value = 25 if before or phase == "recovered" else 94
            points = [{"Timestamp": datetime.fromtimestamp(stamp, timezone.utc), "Maximum": value,
                       "Minimum": value, "SampleCount": 2, "Sum": value * 2, "Unit": "Percent"}
                      for stamp in range(start, end, 60)]
            return {"Datapoints": points[1:] if phase == "missing" else points[::-1]}

        session = Mock()
        sts = Mock()
        sts.get_caller_identity.return_value = {"Account": account}
        metrics = Mock()
        metrics.get_metric_statistics.side_effect = metric
        session.create_client.side_effect = lambda service, **kwargs: {"sts": sts, "cloudwatch": metrics}[service]

        with patch("triage.cloudwatch.Session", return_value=session):
            self.desk.execute(*self.desk.claim())
            detail = self.get(path).json()
            self.assertEqual(detail["state"], "complete", detail)
            readings = {row["probe"]: row for row in detail["investigation"]["evidence"]}
            baseline, incident = readings["cpu"]["baseline"], readings["cpu"]["current"]
            self.assertEqual((baseline, incident), (25, 94))
            self.assertEqual(readings["cpu"]["metric_target"]["account_id"], account)
            self.assertEqual(len(calls), 2)
            self.assertEqual(self.action(identifier, "note", note="降低峰值压力", changed_at=iso(time()-360)).status_code, 200)
            waiting = self.action(identifier, "verify")
            self.assertEqual(waiting.status_code, 409)
            self.assertIn("指标发布", waiting.json()["detail"])
            self.assertEqual(self.action(identifier, "note", note="核对处置完成时间", changed_at=iso(time()-600)).status_code, 200)
            for phase, expected in (("missing", "insufficient"), ("still_high", "not_recovered"), ("recovered", "recovered")):
                reply = self.action(identifier, "verify")
                self.assertEqual(reply.status_code, 200, reply.text)
                self.desk.execute(*self.desk.claim())
                detail = self.get(path).json()
                self.assertEqual(detail["recovery_status"], expected, detail)
                if expected != "recovered":
                    self.assertEqual(self.action(identifier, "close").status_code, 409)
            self.assertEqual(self.action(identifier, "close").json()["state"], "closed")
            resolved = {**alarm, "detail": {**alarm["detail"], "previousState": alarm["detail"]["state"],
                                            "state": {"value": "OK", "timestamp": iso(self.started + 120)}}}
            delivered = self.client.post(target + "/webhook", json={**live, "opsdesk_aws_event": resolved}, headers=auth)
            self.assertEqual(delivered.json()["resolved"], 1, delivered.text)
            self.assertEqual(self.get(path).json()["alert_status"], "resolved")
            self.assertEqual(len(calls), 5)
            sts.get_caller_identity.return_value = {"Account": "555555555555"}
            coverage = self.client.post("/api/team/coverage", json={"service": self.prod_id},
                                        headers={"Authorization": "Bearer prod"})
            self.assertEqual(coverage.status_code, 200, coverage.text)
            self.assertEqual(coverage.json()["signal"]["state"], "denied")
            self.assertEqual(len(calls), 5, "Credential/account drift must block the metric API.")
        with closing(self.store.connect()) as db:
            self.assertEqual(db.execute("SELECT DISTINCT datasource FROM tool_audit").fetchall(), [("cloudwatch",)])

    def test_operations_links_authorized_event_backlog_and_groups_failures_by_service(self):
        for fingerprint in ("waiting", "expired", "interrupted"):
            self.post_alert({"alert_service": "orders", "env": "prod"}, fingerprint=fingerprint)
        self.post_alert({"alert_service": "orders", "env": "dev"}, fingerprint="dev")
        events = self.events()
        event_ids = [event["id"] for event in events]
        with self.store.write(immediate=True) as db:
            db.execute("UPDATE team_event SET state='running',data=json_set(data,'$.state','running'),lease_until=? WHERE id=?",
                       (time() - 1, event_ids[1]))
            db.execute("UPDATE team_event SET state='failed',data=json_set(data,'$.state','failed') WHERE id=?", (event_ids[2],))
            db.execute("UPDATE team_event SET data=json_set(data,'$.flow_ids',json(?)) WHERE id=?",
                       (json.dumps(["flow-probe"]), event_ids[2]))
        self.store.audit_tool("worker", "flow-probe", self.prod_id, "scrape", "prometheus", "timeout", None, None)
        self.store.audit_tool("worker", "flow-probe", self.prod_id, "http_p95", "prometheus", "timeout",
                              self.started - 60, self.started, target_id="gateway",
                              baseline_outcome="ready", current_outcome="timeout")
        self.store.audit_tool("worker", "flow-dev", self.dev_id, "scrape", "prometheus", "denied", None, None)
        self.store.start_flow("flow-model", "orders", "调查", time(), scope=self.prod_id)
        self.store.start_model_call("attempt", "inquiry", "flow-model", "query_selection", 1)
        self.store.finish_model_call("attempt", "timeout", 1, None, None, None)

        report = self.get("/operations").json()
        self.assertEqual((report["queued"], report["active"], report["workers_expired"], report["failed_events"]), (1, 1, 1, 1))
        prod, = report["services"]
        self.assertEqual(prod["id"], self.prod_id)
        self.assertEqual(prod["attention"]["queued"]["id"], event_ids[0])
        self.assertEqual(prod["attention"]["expired"]["id"], event_ids[1])
        self.assertEqual(prod["attention"]["failed"]["id"], event_ids[2])
        self.assertEqual(report["source_failures"], [{"provider": "prometheus", "reason": "timeout", "count": 2}])
        failure, = prod["source_failures"]
        self.assertEqual(failure["count"], 2)
        latest = failure["latest"]
        self.assertEqual((latest["probe"], latest["target_id"]), ("http_p95", "gateway"))
        self.assertEqual((latest["baseline_end"], latest["current_end"]), (self.started - 60, self.started))
        self.assertEqual((latest["baseline_outcome"], latest["current_outcome"]), ("ready", "timeout"))
        self.assertEqual(latest["event_id"], event_ids[2])
        self.assertEqual(prod["model_failures"], [{"reason": "timeout", "count": 1}])
        self.assertNotIn(self.dev_id, json.dumps(report))
        other, = self.get("/operations", "dev").json()["services"]
        self.assertEqual(other["id"], self.dev_id)
        self.assertEqual(other["source_failures"][0]["reason"], "denied")
        self.assertIsNone(other["source_failures"][0]["latest"]["event_id"])

    def test_operations_links_only_reviewable_unassigned_alerts(self):
        self.post_alert({"alert_service": "orders", "env": "prod"}, fingerprint="matched")
        for fingerprint in ("pending-old", "pending-new"):
            self.post_alert({"alert_service": "unmapped", "env": "prod"}, fingerprint=fingerprint)
        latest = self.get("/events/unassigned", "prod-intake").json()["items"][0]["id"]
        self.assertEqual(self.client.post("/api/team/receivers/grafana/webhook",
                                        headers={"Authorization": "Bearer webhook-key"},
                                        content="secret-not-stored").status_code, 422)
        report = self.get("/operations", "intake")
        self.assertEqual(report.headers["cache-control"], "private, no-store")
        self.assertEqual(report.json()["scopes"], 0)
        receiver, = report.json()["receivers"]
        self.assertEqual(receiver["id"], "grafana")
        self.assertTrue(receiver["credential_configured"])
        self.assertEqual(receiver["rejection"]["reason"], "invalid_json")
        self.assertEqual(receiver["receipt"]["pending"], 1)
        self.assertEqual((receiver["pending_count"], receiver["latest_pending_event"]), (2, latest))
        self.assertNotIn("secret-not-stored", report.text)
        self.assertEqual(self.get("/operations", "prod").json()["receivers"], [])
        self.assertEqual(self.get(f"/events/{latest}", "prod").status_code, 404)

        self.assertEqual(self.assign(latest, self.prod_id).status_code, 200)
        remaining, = self.get("/operations", "intake").json()["receivers"]
        self.assertEqual(remaining["pending_count"], 1)
        self.assertNotEqual(remaining["latest_pending_event"], latest)

    def test_queue_prioritizes_idle_services_and_limits_concurrent_claims_for_one_scope(self):
        for index in range(4):
            sent = self.post_alert({"alert_service": "orders", "env": "prod"}, fingerprint=f"prod-{index}").json()
            self.assertEqual(sent["matched"], 1)
        first, lease = self.desk.claim()
        self.assertEqual(first["scope"], self.prod_id)
        self.post_alert({"alert_service": "orders", "env": "dev"}, fingerprint="dev")
        second, _ = self.desk.claim()
        self.assertEqual(second["scope"], self.dev_id)

        # Check that independent dispatchers cannot claim beyond the same service limit.
        with ThreadPoolExecutor(max_workers=3) as dispatchers:
            jobs = list(dispatchers.map(lambda _: self.desk.claim(), range(3)))
        third, = [job for job in jobs if job is not None]
        self.assertEqual(third[0]["scope"], self.prod_id)
        self.assertIsNone(self.desk.claim())

        report = self.get("/operations").json()
        self.assertEqual((report["active"], report["queued"], report["waiting_for_scope_slot"]), (2, 2, 2))
        self.assertEqual(report["services"][0]["waiting_for_scope_slot"], 2)
        self.assertEqual(self.get("/operations", "dev").json()["waiting_for_scope_slot"], 0)
        self.assertIn(b"opsdesk_team_waiting_for_scope_slot 2.0", prometheus_payload(self.store))

        self.desk.progress(first["id"], lease, {"state": "complete"}, finish=True)
        fourth, _ = self.desk.claim()
        self.assertEqual(fourth["scope"], self.prod_id)
        self.assertNotEqual(fourth["id"], first["id"])
        self.assertEqual(self.get("/operations").json()["waiting_for_scope_slot"], 1)

    def test_trial_activity_counts_scoped_alerts_and_current_feedback_only_once_per_event(self):
        created = time() - 300
        first, missing, other, manual = (f"{index:032x}" for index in range(1, 5))
        with self.store.write(immediate=True) as db:
            for identifier, scope, alert in ((first, self.prod_id, True), (missing, self.prod_id, True),
                                             (other, self.dev_id, True), (manual, self.prod_id, False)):
                event = {"id": identifier, "scope": scope, "created": created, "state": "closed",
                         "source": "grafana" if alert else "manual", "receiver": "grafana" if alert else None,
                         "title": "Recorded alert", "result_id": "investigation", "verification_id": "current"}
                if identifier == first:
                    event["first_evidence_at"] = created + 10
                if identifier == missing:
                    event["evidence_requested_at"] = created
                    event["task_issue"] = {"reason": "source_unavailable"}
                TeamDesk.insert(db, event, f"alert-{identifier}" if alert else None)
            for actor, proof, baseline, checks, usage in (("operator-a", "current", 30, 0, "used"),
                                                          ("operator-b", "current", 50, 2, "unused"),
                                                          ("operator-c", "previous", 100, 10, "unused")):
                db.execute("INSERT INTO team_trial_feedback(event,actor,outcome,manual_steps,baseline_seconds,updated_at,result_id,"
                           "verification_id,manual_checks,recommendation_use) VALUES (?,?,?,?,?,?,?,?,?,?)",
                           (first, actor, "faster", "private note", baseline, created + 60, "investigation", proof, checks, usage))
        path = "/trial/activity?days=7"
        activity = self.get(path).json()
        self.assertEqual((activity["events"], activity["closed"], activity["with_feedback"]), (2, 2, 1))
        self.assertEqual((activity["first_evidence_count"], activity["first_evidence_median_seconds"]), (1, 10))
        self.assertEqual((activity["investigation_requested"], activity["without_first_evidence"]), (2, 1))
        self.assertEqual([(row["id"], row["issue"]) for row in activity["awaiting_evidence"]], [(missing, "source_unavailable")])
        self.assertEqual((activity["comparison_count"], activity["median_difference_seconds"]), (1, 30))
        self.assertEqual((activity["manual_checks_count"], activity["manual_checks_median"]), (1, 1))
        self.assertEqual((activity["adopted"], activity["adoption_reported"]), (1, 1))
        self.assertEqual(activity["closed_without_feedback"], 1)
        self.assertEqual([row["id"] for row in activity["awaiting_feedback"]], [missing])
        self.assertEqual(self.get(path + "&service=" + self.dev_id).status_code, 404)
        self.assertEqual(self.get(path, "intake").json()["events"], 0)
        self.assertEqual(self.get(path, "dev").json()["events"], 1)
        self.assertNotIn("private", json.dumps(activity))
        self.assertNotIn("operator-", json.dumps(activity))

        exported = self.get(path + "&export=true").json()
        self.assertEqual(exported["scopes"], [self.prod_id])
        self.assertEqual(exported["median_difference_seconds"], activity["median_difference_seconds"])
        by_id = {record["event"]: record for record in exported["records"]}
        self.assertEqual(set(by_id), {first, missing})
        self.assertEqual(by_id[first]["first_evidence_seconds"], 10)
        self.assertEqual(by_id[first]["historical_seconds_median"], 40)
        self.assertEqual(by_id[first]["feedback_count"], 2)
        self.assertEqual(by_id[first]["recommendation_votes"], {"used": 1, "partly_used": 0, "unused": 1})
        self.assertTrue(by_id[first]["recommendation_adopted"])
        self.assertIsNone(by_id[missing]["first_evidence_seconds"])
        self.assertIsNone(by_id[missing]["recommendation_adopted"])
        self.assertTrue(by_id[missing]["investigation_requested"])
        for private_value in ("Recorded alert", "private note", "operator-"):
            self.assertNotIn(private_value, json.dumps(exported))
        self.assertEqual(self.get(path + "&export=true", "intake").json()["records"], [])
        self.assertEqual(self.get(path + "&export=true&service=" + self.dev_id).status_code, 404)

    def test_trial_activity_breaks_down_onboarding_for_authorized_services(self):
        start = time() - 1800
        with self.store.write(immediate=True) as db:
            rows = [
                ("fast", self.prod_id, start, start + 60, start + 180, start + 180, None),
                ("slow", self.prod_id, start, start + 1200, start + 600, start + 1200, None),
                ("needs-alert", self.prod_id, start, start + 20, None, None, None),
                ("needs-data", self.prod_id, start, None, start + 20, None, None),
                ("needs-both", self.prod_id, start, None, None, None, None),
                ("restarted", self.prod_id, start, None, None, None, start + 900),
                ("before-window", self.prod_id, start - 15 * 86400, None, None, None, None),
                ("unbound", None, start, None, None, None, None),
                ("other-scope", self.dev_id, start, None, None, None, None),
            ]
            db.executemany("INSERT INTO team_onboarding (id,scope,started_at,coverage_at,viewed_at,finished_at,superseded_at,operator) "
                           "VALUES (?,?,?,?,?,?,?,'private-operator')", rows)
        path = "/trial/activity?days=7"
        activity = self.get(path).json()
        self.assertEqual(activity["events"], 0)
        self.assertEqual(activity["onboarding"], {"bound": 6, "completed": 2, "within_target": 1, "median_seconds": 690,
                                                 "target_seconds": 900, "restarted": 1, "waiting_for_both": 1,
                                                 "waiting_for_data": 1, "waiting_for_alert": 1})
        self.assertEqual(self.get(path, "dev").json()["onboarding"]["bound"], 1)
        self.assertEqual(self.get(path, "intake").json()["onboarding"]["bound"], 0)
        self.assertNotIn("private-operator", json.dumps(activity))

    def test_service_intake_readiness_separates_preview_test_and_live_delivery(self):
        path = f"/intake-readiness?service={self.prod_id}"
        self.assertEqual(self.get(path, "intake").status_code, 404)
        self.assertEqual(self.get(path, "dev").status_code, 404)
        restricted = self.get(path, "prod").json()["delivery"]
        self.assertEqual(restricted, {"state": "restricted", "receivers": []})
        payload = self.get(path, "prod-intake").json()
        receiver, = payload["delivery"]["receivers"]
        route, = receiver["routes"]
        self.assertEqual(payload["metric_provider"], "prometheus")
        self.assertEqual(route["labels"], {"alert_service": "orders", "env": "prod"})
        self.assertEqual(route["state"], "matched")
        self.assertTrue(receiver["credential_configured"])
        self.assertNotIn("webhook-key", json.dumps(payload))
        self.assertNotIn("TEST_HOOK_KEY", json.dumps(payload))
        origin = "/api/team/receivers/grafana"
        view = self.client.post(origin + "/preview",
            json={"envelope": route["preview_sample"]}, headers={"Authorization": "Bearer prod-intake"})
        self.assertEqual(view.json()["alerts"][0]["test_route"], "matched", view.text)
        self.assertIsNone(self.get(path, "prod-intake").json()["delivery"]["receivers"][0]["last_test_at"])
        self.assertEqual(self.post_alert({**route["labels"], "opsdesk_test": "true"}).json()["test_matched"], 1)
        test_receipt = self.get(path, "prod-intake").json()["delivery"]["receivers"][0]
        self.assertIsNotNone(test_receipt["last_test_at"])
        self.assertIsNone(test_receipt["last_live_at"])
        self.assertEqual(self.events(), [])
        self.assertEqual(self.post_alert(route["labels"], fingerprint="intake-live").json()["matched"], 1)
        live = self.get(path, "prod-intake").json()["delivery"]["receivers"][0]
        self.assertIsNotNone(live["last_live_at"])
        self.raw_catalog["alert_receivers"][0]["routes"][0]["labels"]["alert_service"] = "orders-v2"
        self.save_catalog(self.raw_catalog)
        revised = self.get(path, "prod-intake").json()["delivery"]["receivers"][0]
        self.assertNotEqual(live["revision"], revised["revision"])
        self.assertIsNone(revised["last_live_at"])
        self.assertIsNone(revised["last_test_at"])

    def test_intake_review_distinguishes_formal_route_failures_and_rejected_payloads(self):
        path = f"/intake-readiness?service={self.prod_id}"
        labels = {"alert_service": "orders"}
        self.assertEqual(self.post_alert(labels, fingerprint="missing-env").json()["pending"], 1)
        missing, = self.events("intake")
        self.assertEqual(self.post_alert({**labels, "env": "prod", "environment": "private-label"},
                                         fingerprint="conflicting-env").json()["pending"], 1)
        rejected = self.client.post("/api/team/receivers/grafana/webhook",
                                    headers={"Authorization": "Bearer webhook-key"}, content="invalid body")
        self.assertEqual(rejected.status_code, 422)
        self.assertEqual(self.get(path, "prod").json()["delivery"]["receivers"], [])
        self.assertEqual(self.get(path, "intake").status_code, 404)
        view = self.get(path, "prod-intake").json()
        receiver, = view["delivery"]["receivers"]
        review = receiver["delivery_review"]
        self.assertIsNone(receiver["last_live_at"])
        self.assertEqual(review["rejection"]["reason"], "invalid_json")
        by_status = {item["original_status"]: item for item in review["pending"]}
        self.assertEqual(by_status["scope_missing"]["id"], missing["id"])
        self.assertTrue(by_status["scope_missing"]["can_assign_here"])
        self.assertIn({"label": "env", "state": "missing"}, by_status["scope_missing"]["label_issues"])
        self.assertEqual(by_status["scope_conflict"]["label_issues"], [{"label": "environment", "state": "different"}])
        self.assertFalse(by_status["scope_conflict"]["can_assign_here"])
        self.assertNotIn("private-label", json.dumps(review))
        self.assertNotIn("invalid body", json.dumps(review))

        self.assertEqual(self.assign(missing["id"], self.prod_id).status_code, 200)
        pending = self.get(path, "prod-intake").json()["delivery"]["receivers"][0]["delivery_review"]["pending"]
        self.assertEqual([row["original_status"] for row in pending], ["scope_conflict"])
        self.raw_catalog["alert_receivers"][0]["routes"][0]["labels"]["route_name"] = "orders-v2"
        self.save_catalog(self.raw_catalog)
        older, = self.get(path, "prod-intake").json()["delivery"]["receivers"][0]["delivery_review"]["pending"]
        self.assertIsNone(older["current_status"])
        self.assertEqual(older["label_issues"], [])
        detail = self.get(f"/events/{older['id']}", "prod-intake").json()
        self.assertEqual(detail["assignment_review"]["routing_status"], "saved_labels_incomplete")
        self.assertIsNone(detail["assignment_review"]["rule_match"])

    def test_intake_attempts_survive_address_expiry_and_remain_private_to_the_operator(self):
        self.raw_catalog["alert_receivers"][0]["review_groups"].append("prod-kb")
        self.save_catalog(self.raw_catalog)
        readiness = f"/intake-readiness?service={self.prod_id}"
        request = {"service": self.prod_id, "receiver": "grafana"}
        headers = {"Authorization": "Bearer prod-intake"}
        started = self.client.post("/api/team/intake-watch", headers=headers, json=request).json()
        endpoint = "/api/team/receivers/grafana/webhook?intake_watch=" + started["id"]

        def send(token, service):
            body = {"status": "firing", "alerts": [{"startsAt": iso(self.started),
                    "labels": {"alertname": "input check", "opsdesk_test": "true", "alert_service": service, "env": "prod"}}]}
            return self.client.post(endpoint, headers={"Authorization": "Bearer " + token}, json=body)

        self.assertEqual(send("incorrect", "orders").status_code, 401)
        self.assertEqual(send("webhook-key", "unknown").status_code, 422)
        self.assertEqual(send("webhook-key", "orders").status_code, 200)
        receiver, = self.get(readiness, "prod-intake").json()["delivery"]["receivers"]
        observed = receiver["intake_watch"]
        self.assertEqual([attempt["status"] for attempt in observed["attempts"]],
                         ["matched", "unmatched", "auth_rejected"])
        self.assertEqual(observed["attempts"][0]["matched"], 1)
        self.assertIsNone(receiver["last_live_at"])
        self.assertEqual(self.events(), [])
        second_operator, = self.get(readiness, "editor").json()["delivery"]["receivers"]
        self.assertNotIn("intake_watch", second_operator)

        with self.store.write(immediate=True) as db:
            db.execute("UPDATE team_intake_watch SET expires=? WHERE id=?", (time() - 1, started["id"]))
        self.assertEqual(send("webhook-key", "orders").status_code, 404)
        expired = self.get(readiness, "prod-intake").json()["delivery"]["receivers"][0]["intake_watch"]
        self.assertFalse(expired["active"])
        self.assertEqual(expired["attempts"], observed["attempts"])
        new = self.client.post("/api/team/intake-watch", headers=headers, json=request).json()
        self.assertNotEqual(started["id"], new["id"])
        self.assertEqual(new["attempts"], [])
        endpoint = "/api/team/receivers/grafana/webhook?intake_watch=" + new["id"]
        self.assertEqual(send("webhook-key", "orders").status_code, 200)
        self.raw_catalog["alert_receivers"][0]["routes"][0]["labels"]["route_name"] = "orders-v2"
        self.save_catalog(self.raw_catalog)
        self.assertEqual(send("webhook-key", "orders").status_code, 404)
        after_change, = self.get(readiness, "prod-intake").json()["delivery"]["receivers"]
        invalidated = after_change["intake_watch"]
        self.assertFalse(invalidated["active"])
        self.assertEqual(invalidated["invalidated_reason"], "routing_changed")
        self.assertNotIn("id", invalidated)
        self.assertEqual([row["status"] for row in invalidated["attempts"]], ["matched"])
        self.assertIsNone(after_change["last_test_at"])
        editor, = self.get(readiness, "editor").json()["delivery"]["receivers"]
        self.assertNotIn("intake_watch", editor)
        restarted = self.client.post("/api/team/intake-watch", headers=headers, json=request).json()
        self.assertNotEqual(restarted["id"], new["id"])
        self.assertEqual(restarted["attempts"], [])

    def test_onboarding_records_current_data_and_the_same_operators_formal_view(self):
        headers = {"Authorization": "Bearer prod-intake"}
        path = "/api/team/onboarding-record"
        labels = {"alert_service": "orders", "env": "prod"}
        self.post_alert(labels, fingerprint="from-before-onboarding")
        old, = self.events()
        started = self.client.post(path, headers=headers, json={"action": "start"}).json()
        self.assertNotIn("scope", started)
        bound = self.client.post(path, headers=headers, json={"action": "bind", "attempt": started["id"],
                                 "service": self.prod_id, "receiver": "grafana"}).json()
        self.assertEqual(bound["id"], started["id"])
        self.assertTrue(bound["binding_current"])
        self.assertIsNone(bound["next_formal_alert"])
        self.assertEqual(self.post_alert({**labels, "opsdesk_test": "true"}).status_code, 200)
        self.assertEqual(self.post_alert(labels, fingerprint="from-before-onboarding").json()["duplicate"], 1)
        self.assertEqual([item["id"] for item in self.events()], [old["id"]])
        self.assertIsNone(self.get("/onboarding-record", "prod-intake").json()["next_formal_alert"])

        def ready_coverage(*_):
            return self.coverage_result(time(), 1)

        with patch("triage.team_desk.team_coverage", side_effect=ready_coverage):
            checked = self.client.post("/api/team/coverage", headers=headers,
                                       json={"service": self.prod_id, "onboarding": True})
        self.assertEqual(checked.status_code, 200, checked.text)
        self.assertNotIn("_onboarding_record", checked.json())
        self.assertIsNone(self.get("/onboarding-record", "prod-intake").json()["finished_at"])

        self.post_alert(labels, fingerprint="onboarding-live")
        new = next(event for event in self.events() if event["id"] != old["id"])
        identifier = new["id"]
        ready = self.get("/onboarding-record", "prod-intake").json()
        self.assertEqual(ready["next_formal_alert"], {"id": identifier, "received_at": new["created"]})
        self.assertIsNone(ready["event"])
        progress = f"/api/team/events/{identifier}/progress-watch"
        self.client.post(progress, headers={"Authorization": "Bearer prod"}, json={"watch_id": "1" * 32, "visible": True})
        self.assertIsNone(self.get("/onboarding-record", "prod-intake").json()["event"])
        self.assertIsNone(self.get("/onboarding-record", "prod").json())
        self.client.post(progress, headers=headers, json={"watch_id": "2" * 32, "visible": True})
        record = self.get("/onboarding-record", "prod-intake").json()
        self.assertEqual(record["event"], identifier)
        self.assertIsNone(record["next_formal_alert"])
        self.assertEqual(record["finished_at"], max(record["coverage_at"], record["viewed_at"]))
        self.assertIn("onboarding_view:" + record["id"], [entry["action"] for entry in self.get(f"/events/{identifier}").json()["audit"]])

    def test_onboarding_requires_the_latest_check_to_pass_before_or_after_formal_view(self):
        headers = {"Authorization": "Bearer prod-intake"}
        path = "/api/team/onboarding-record"
        started = self.client.post(path, headers=headers, json={"action": "start"}).json()
        bound = self.client.post(path, headers=headers, json={"action": "bind", "attempt": started["id"],
                                 "service": self.prod_id, "receiver": "grafana"})
        self.assertEqual(bound.status_code, 200, bound.text)

        def check_data(ready):
            result = self.coverage_result(time(), ready)
            with patch("triage.team_desk.team_coverage", return_value=result):
                response = self.client.post("/api/team/coverage", headers=headers,
                                            json={"service": self.prod_id, "onboarding": True})
            self.assertEqual(response.status_code, 200, response.text)
            return self.get("/onboarding-record", "prod-intake").json()

        passed = check_data(1)
        self.assertEqual(passed["coverage_at"], passed["coverage_check"]["checked_at"])
        failed = check_data(0)
        self.assertIsNone(failed["coverage_at"])
        self.assertEqual((failed["coverage_check"]["ready"], failed["coverage_check"]["total"]), (0, 1))
        with closing(self.store.connect()) as db:
            self.assertFalse(recorded_coverage_matches(db, started["id"], started["started_at"], passed["coverage_at"], 1))

        labels = {"alert_service": "orders", "env": "prod"}
        self.assertEqual(self.post_alert(labels, fingerprint="onboarding-new").json()["matched"], 1)
        event, = self.events()
        progress = f"/api/team/events/{event['id']}/progress-watch"
        seen = self.client.post(progress, headers=headers, json={"watch_id": "7" * 32, "visible": True})
        self.assertEqual(seen.status_code, 200, seen.text)
        waiting = self.get("/onboarding-record", "prod-intake").json()
        self.assertEqual(waiting["event"], event["id"])
        self.assertIsNotNone(waiting["viewed_at"])
        self.assertIsNone(waiting["finished_at"])

        complete = check_data(1)
        self.assertEqual(complete["started_at"], started["started_at"])
        self.assertEqual(complete["event"], event["id"])
        self.assertEqual(complete["finished_at"], complete["coverage_check"]["checked_at"])
        with closing(self.store.connect()) as db:
            self.assertTrue(recorded_coverage_matches(db, started["id"], started["started_at"], complete["coverage_at"], 1))
        self.assertEqual(check_data(0), complete)

    def test_onboarding_requires_new_readings_after_a_metric_endpoint_changes(self):
        headers = {"Authorization": "Bearer prod-intake"}
        path = "/api/team/onboarding-record"
        started = self.client.post(path, headers=headers, json={"action": "start"}).json()
        bound = self.client.post(path, headers=headers, json={"action": "bind", "attempt": started["id"],
                                 "service": self.prod_id, "receiver": "grafana"})
        self.assertEqual(bound.status_code, 200, bound.text)
        args = {"service": self.prod_id, "onboarding": True}
        coverage_path = f"/intake-readiness?service={self.prod_id}"

        with patch("triage.team_desk.team_coverage", return_value=self.coverage_result(time(), 1)):
            response = self.client.post("/api/team/coverage", headers=headers, json=args)
        self.assertEqual(response.status_code, 200, response.text)
        saved = response.json()
        self.assertEqual(self.get(coverage_path, "prod-intake").json()["coverage"]["checked_at"], saved["checked_at"])

        self.env["TEST_PROM"] = "https://replacement-prometheus.invalid"
        readiness = self.get(coverage_path, "prod-intake").json()
        self.assertIsNone(readiness["coverage"])
        self.assertEqual(readiness["coverage_source_issue"], "source_changed")
        self.assertNotEqual(readiness["coverage_source_revision"], saved["coverage_source_revision"])
        with patch("triage.team_desk.team_coverage") as collect:
            denied = self.client.post("/api/team/coverage", headers=headers,
                                      json={**args, "retry_failed": True, "retry_checked_at": saved["checked_at"]})
            self.assertEqual(denied.status_code, 409)
            collect.assert_not_called()

        self.post_alert({"alert_service": "orders", "env": "prod"}, fingerprint="after-metric-change")
        event, = self.events()
        seen = self.client.post(f"/api/team/events/{event['id']}/progress-watch", headers=headers,
                                json={"watch_id": "8" * 32, "visible": True})
        self.assertEqual(seen.status_code, 200, seen.text)
        waiting = self.get("/onboarding-record", "prod-intake").json()
        self.assertEqual(waiting["event"], event["id"])
        self.assertIsNone(waiting["coverage_at"])
        self.assertIsNone(waiting["finished_at"])

        with patch("triage.team_desk.team_coverage", return_value=self.coverage_result(time(), 1)):
            response = self.client.post("/api/team/coverage", headers=headers, json=args)
        self.assertEqual(response.status_code, 200, response.text)
        complete = self.get("/onboarding-record", "prod-intake").json()
        self.assertEqual(complete["id"], started["id"])
        self.assertEqual(complete["started_at"], started["started_at"])
        self.assertIsNotNone(complete["finished_at"])
        self.assertIsNone(complete["coverage_source_issue"])

    def test_onboarding_can_retry_its_original_window_after_a_colleague_checks_the_service(self):
        headers = {"Authorization": "Bearer prod-intake"}
        path = "/api/team/onboarding-record"
        started = self.client.post(path, headers=headers, json={"action": "start"}).json()
        bound = self.client.post(path, headers=headers, json={"action": "bind", "attempt": started["id"],
                                 "service": self.prod_id, "receiver": "grafana"})
        self.assertEqual(bound.status_code, 200, bound.text)
        coverage_path = f"/intake-readiness?service={self.prod_id}"
        self.assertIsNone(self.get(coverage_path, "prod-intake").json()["coverage"])

        observed_retries = []

        def read(_, identity, scope, window, offset, anchor, *, previous=None, retry_probe=None,
                 retry_source=None, retry_target=None):
            if previous:
                observed_retries.append((previous["checked_at"], anchor, retry_probe))
            return self.coverage_result(time(), int(previous is not None), anchor=anchor)

        def check(user, **options):
            response = self.client.post("/api/team/coverage", headers={"Authorization": "Bearer " + user},
                                        json={"service": self.prod_id, "onboarding": True, **options})
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        with patch("triage.team_desk.team_coverage", side_effect=read):
            personal = check("prod-intake")
            shared = check("prod")
            self.assertEqual(personal["coverage_attempt"], started["id"])
            self.assertIsNone(shared["coverage_attempt"])
            personal_view = self.get(coverage_path, "prod-intake").json()
            self.assertEqual(personal_view["coverage"]["checked_at"], personal["checked_at"])
            self.assertNotIn("_onboarding_record", personal_view["coverage"])
            retried = check("prod-intake", retry_failed=True, retry_probe="scrape", retry_checked_at=personal["checked_at"])

        self.assertEqual(observed_retries, [(personal["checked_at"], personal["current"][1], "scrape")])
        self.assertEqual(retried["current"], personal["current"])
        self.assertEqual(self.get("/onboarding-record", "prod-intake").json()["coverage_at"], retried["checked_at"])
        self.assertEqual(self.get(coverage_path, "prod").json()["coverage"]["checked_at"], shared["checked_at"])

    def test_check_started_before_rebinding_does_not_count_for_a_new_receiver(self):
        original = self.raw_catalog["alert_receivers"][0]
        self.raw_catalog["alert_receivers"].append({**original, "id": "replacement"})
        self.save_catalog(self.raw_catalog)
        headers = {"Authorization": "Bearer prod-intake"}
        path = "/api/team/onboarding-record"
        started = self.client.post(path, headers=headers, json={"action": "start"}).json()
        selection = {"action": "bind", "attempt": started["id"], "service": self.prod_id, "receiver": "grafana"}
        self.assertEqual(self.client.post(path, headers=headers, json=selection).status_code, 200)

        def concurrent_switch(*_):
            rebound = self.client.post(path, headers=headers, json={**selection, "receiver": "replacement"})
            self.assertEqual(rebound.status_code, 200, rebound.text)
            return self.coverage_result(time(), 1)

        with patch("triage.team_desk.team_coverage", side_effect=concurrent_switch):
            checked = self.client.post("/api/team/coverage", headers=headers,
                                       json={"service": self.prod_id, "onboarding": True})
        self.assertEqual(checked.status_code, 200, checked.text)
        record = self.get("/onboarding-record", "prod-intake").json()
        self.assertEqual(record["receiver"], "replacement")
        self.assertEqual(record["started_at"], started["started_at"])
        self.assertIsNone(record["coverage_at"])
        self.assertIsNone(record["coverage_check"])

    def test_onboarding_preserves_start_time_when_the_original_receiver_is_no_longer_visible(self):
        headers = {"Authorization": "Bearer prod-intake"}
        path = "/api/team/onboarding-record"
        started = self.client.post(path, headers=headers, json={"action": "start"}).json()
        selection = {"action": "bind", "attempt": started["id"], "service": self.prod_id, "receiver": "grafana"}
        self.assertEqual(self.client.post(path, headers=headers, json=selection).status_code, 200)
        receiver = self.raw_catalog["alert_receivers"][0]
        self.raw_catalog["alert_receivers"].append({**receiver, "id": "replacement"})
        receiver["review_groups"] = ["other-reviewers"]
        self.save_catalog(self.raw_catalog)

        unavailable = self.get("/onboarding-record", "prod-intake").json()
        self.assertTrue(unavailable["binding_unavailable"])
        self.assertEqual(unavailable["id"], started["id"])
        self.assertNotIn("scope", unavailable)
        self.assertNotIn("receiver", unavailable)
        self.assertNotIn("next_formal_alert", unavailable)
        rebound = self.client.post(path, headers=headers, json={**selection, "receiver": "replacement"}).json()
        self.assertEqual(rebound["receiver"], "replacement")
        self.assertEqual(rebound["started_at"], started["started_at"])
        self.assertEqual(rebound["id"], started["id"])

    def test_authenticated_grafana_to_scoped_evidence_to_recovery(self):
        labels = {"alert_service": "orders", "env": "prod", "job": "untrusted-input"}
        self.assertEqual(self.post_alert(labels, token="incorrect").status_code, 401)
        self.assertEqual(self.post_alert(labels).json()["matched"], 1)
        identifier = self.events()[0]["id"]
        for _ in range(10):
            self.assertEqual(self.post_alert(labels).json()["duplicate"], 1)
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(self.get(f"/events/{identifier}", "dev").status_code, 404)
        self.assertEqual(self.action(identifier, "resume", user="dev").status_code, 404)
        self.assertEqual(self.get(f"/events/{identifier}", "intake").status_code, 404)
        requests = self.run_next()
        self.assertTrue(requests)
        for request in requests:
            query = request.url.params["query"]
            self.assertIn('job="real-orders"', query)
            self.assertIn('environment="prod"', query)
            self.assertNotIn("untrusted-input", query)
            self.assertEqual(request.headers["Authorization"], "Bearer prom-key")
            self.assertEqual(request.headers["X-Scope-OrgID"], "prod-tenant")
        detail = self.get(f"/events/{identifier}").json()
        self.assertEqual(detail["state"], "complete")
        self.assertEqual(detail["service"]["id"], self.prod_id)
        self.assertAlmostEqual(detail["anchor"], self.started + 60, delta=1e-6)
        self.assertTrue(detail["investigation"]["evidence"])
        plan_check, = detail["investigation"]["operator_plan"]["recovery_checks"]
        self.assertEqual((plan_check["probe"], plan_check["lower"], plan_check["baseline_state"]), ("scrape", 99, "ready"))
        self.assertGreaterEqual(detail["first_evidence_at"], detail["created"])
        self.assertIn(b'opsdesk_first_evidence_seconds_count{source="grafana"}', prometheus_payload(self.store))
        self.post_alert(labels, status="resolved")
        self.assertEqual(self.get(f"/events/{identifier}").json()["alert_status"], "resolved")
        self.assertEqual(self.action(identifier, "close").status_code, 409)
        note = self.action(identifier, "note", note="retry api_key=never-store-this", changed_at=iso(time() - 120))
        self.assertEqual(note.status_code, 200)
        self.assertNotIn("never-store-this", note.text)
        self.assertEqual(self.action(identifier, "verify").status_code, 200)
        self.assertTrue(self.run_next())
        detail = self.get(f"/events/{identifier}").json()
        self.assertEqual(detail["recovery_status"], "recovered")
        actual_check, = detail["verification"]["evidence"]
        self.assertEqual((actual_check["lower"], actual_check["upper"], actual_check["minimum_samples"]),
                         (plan_check["lower"], plan_check["upper"], plan_check["minimum_samples"]))
        self.assertEqual(self.action(identifier, "close").json()["state"], "closed")
        with closing(self.store.connect()) as db:
            audited = db.execute("SELECT DISTINCT scope FROM tool_audit").fetchall()
        self.assertEqual(audited, [(self.prod_id,)])

    def test_monitor_replaces_a_stale_recovery_with_pending_and_shows_only_current_readings(self):
        labels = {"alert_service": "orders", "env": "prod"}
        self.post_alert(labels, fingerprint="old")
        event, = self.events()
        identifier = event["id"]
        self.run_next()
        self.assertEqual(self.action(identifier, "note", note="已处置", changed_at=iso(time() - 120)).status_code, 200)
        self.assertEqual(self.action(identifier, "verify").status_code, 200)
        self.run_next()

        def samples(status):
            output = prometheus_payload(self.store).decode("utf-8")
            self.assertIn(f'triage_live_recovery_verdict{{backend_instance="job 汇总",target_job="{self.prod_id}",'
                          f'verdict="{status}"}} 1.0', output)
            return [line for line in output.splitlines() if line.startswith("triage_live_recovery_value{")
                    and f'target_job="{self.prod_id}"' in line]

        self.assertTrue(samples("恢复"))
        corrected = self.action(identifier, "note", note="更正处置时间", changed_at=iso(time() - 100))
        self.assertEqual(corrected.status_code, 200, corrected.text)
        self.assertEqual(samples("待核实"), [])
        self.assertEqual(self.action(identifier, "verify").status_code, 200)
        self.assertEqual(samples("待核实"), [])
        self.run_next()
        self.assertTrue(samples("恢复"))
        self.assertEqual(self.post_alert(labels, fingerprint="new").json()["matched"], 1)
        self.assertEqual(samples("待核实"), [])

    def test_manual_investigation_retry_returns_the_existing_event(self):
        payload = {"service": self.prod_id, "question": "首字延迟为什么升高", "submission_id": "1" * 32}
        headers = {"Authorization": "Bearer prod"}
        first = self.client.post("/api/team/events", headers=headers, json=payload)
        self.assertEqual(first.status_code, 200, first.text)
        identifier = first.json()["id"]

        replay = self.client.post("/api/team/events", headers=headers, json=payload)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json()["id"], identifier)
        conflict = self.client.post("/api/team/events", headers=headers, json={**payload, "question": "实例掉线了吗"})
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual([event["id"] for event in self.events()], [identifier])
        audit = self.get(f"/events/{identifier}").json()["audit"]
        self.assertEqual([row["action"] for row in audit].count("manual_created"), 1)

    def test_disposition_retry_does_not_append_again_with_an_old_recovery_revision(self):
        self.post_alert({"alert_service": "orders", "env": "prod"})
        event, = self.events()
        identifier = event["id"]
        path = f"/events/{identifier}"
        self.run_next()
        revision = self.get(path).json()["recovery_revision"]
        payload = {"note": "已经完成处置", "changed_at": iso(time() - 180),
                   "recovery_revision": revision, "submission_id": "2" * 32}

        first = self.action(identifier, "note", **payload)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertNotEqual(first.json()["recovery_revision"], revision)
        replay = self.action(identifier, "note", **payload)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json()["recovery_revision"], first.json()["recovery_revision"])
        conflict = self.action(identifier, "note", **{**payload, "note": "另外修改了配置"})
        self.assertEqual(conflict.status_code, 409)
        fresh = self.get(path).json()
        self.assertEqual([row["text"] for row in fresh["notes"]], ["已经完成处置"])
        self.assertEqual([row["action"] for row in fresh["audit"]].count("note"), 1)

    def test_disposition_and_verification_reject_stale_workbench_views(self):
        self.post_alert({"alert_service": "orders", "env": "prod"})
        event, = self.events()
        identifier = event["id"]
        path = f"/events/{identifier}"
        self.run_next()
        original = self.get(path).json()["recovery_revision"]
        first_time = time() - 180
        second_time = first_time + 20
        saved = self.action(identifier, "note", note="记录初次处置", changed_at=iso(first_time), recovery_revision=original)
        self.assertEqual(saved.status_code, 200, saved.text)
        first_revision = saved.json()["recovery_revision"]

        stale_note = self.action(identifier, "note", user="prod-intake", note="另一人的旧草稿",
                                 changed_at=iso(second_time), recovery_revision=original)
        self.assertEqual(stale_note.status_code, 409)
        current = self.get(path).json()
        self.assertAlmostEqual(current["changed_at"], first_time, delta=1e-6)
        self.assertEqual([note["text"] for note in current["notes"]], ["记录初次处置"])
        observed = self.action(identifier, "note", user="prod-intake", note="现场指标已开始回落")
        self.assertEqual(observed.status_code, 200, observed.text)
        self.assertEqual(observed.json()["recovery_revision"], first_revision)

        updated = self.action(identifier, "note", user="prod-intake", note="核对并更正完成时间",
                              changed_at=iso(second_time), recovery_revision=first_revision)
        self.assertEqual(updated.status_code, 200, updated.text)
        stale_verify = self.action(identifier, "verify", recovery_revision=first_revision)
        self.assertEqual(stale_verify.status_code, 409)
        self.assertIsNone(self.desk.claim())
        fresh_revision = updated.json()["recovery_revision"]
        queued = self.action(identifier, "verify", recovery_revision=fresh_revision)
        self.assertEqual(queued.status_code, 200, queued.text)
        latest = self.get(path).json()
        self.assertEqual(latest["state"], "verify_queued")
        audit = next(entry["details"] for entry in reversed(latest["audit"]) if entry["action"] == "verify")
        self.assertAlmostEqual(audit["changed_at"], second_time, delta=1e-6)

    def test_close_rejects_a_report_replaced_by_another_operator_and_records_current_evidence(self):
        self.post_alert({"alert_service": "orders", "env": "prod"})
        event, = self.events()
        identifier = event["id"]
        path = f"/events/{identifier}"
        self.run_next()
        self.assertEqual(self.action(identifier, "note", note="已处理实例", changed_at=iso(time() - 120)).status_code, 200)
        self.assertEqual(self.action(identifier, "verify").status_code, 200)
        self.run_next()
        old = self.get(path).json()
        self.assertEqual(old["recovery_status"], "recovered")

        self.assertEqual(self.action(identifier, "verify", user="prod-intake").status_code, 200)
        self.run_next()
        fresh = self.get(path, "prod-intake").json()
        self.assertEqual(fresh["recovery_status"], "recovered")
        self.assertNotEqual(old["verification_id"], fresh["verification_id"])
        queued = next(row for row in reversed(fresh["audit"]) if row["action"] == "verify")
        self.assertEqual(queued["details"]["verification_id"], fresh["verification_id"])
        self.assertEqual(queued["details"]["end"], fresh["verification"]["anchor"])
        disposition = next(row for row in fresh["audit"] if row["action"] == "note")
        self.assertEqual(disposition["details"]["changed_at"], fresh["changed_at"])
        for identifier_seen in (None, old["verification_id"]):
            reply = self.action(identifier, "close", verification_id=identifier_seen)
            self.assertEqual(reply.status_code, 409)
            self.assertIn("查看当前结果", reply.json()["detail"])
        still_open = self.get(path).json()
        self.assertEqual(still_open["state"], "complete")
        self.assertFalse(any(row["action"] == "close" for row in still_open["audit"]))

        closed = self.action(identifier, "close", verification_id=fresh["verification_id"])
        self.assertEqual(closed.json()["state"], "closed", closed.text)
        entry, = (row for row in self.get(path).json()["audit"] if row["action"] == "close")
        report = fresh["verification"]
        self.assertEqual(entry["actor"], "oncall@example")
        self.assertEqual(entry["details"], {"verification_id": fresh["verification_id"], "result_id": fresh["result_id"],
                                            "changed_at": fresh["changed_at"], "end": report["anchor"],
                                            "start": report["anchor"] - report["window_seconds"],
                                            "passed_checks": len(report["evidence"])})
        self.env["TEST_TENANT"] = "replacement-tenant"
        historical = self.get(path).json()
        self.assertEqual((historical["state"], historical["recovery_status"]), ("closed", "recovered"))
        self.assertIsNone(historical["metric_source_issue"])

    def test_disposition_notes_keep_the_original_investigation_plan_and_reject_foreign_reports(self):
        self.post_alert({"alert_service": "orders", "env": "prod", "alertname": "实例掉线"})
        event, = self.events()
        identifier = event["id"]
        path = f"/events/{identifier}"

        def scrape_failure(request):
            if (request.url.params["query"].startswith("100 * avg(avg_over_time(up")
                    and float(request.url.params["time"]) > self.started):
                return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector",
                    "result": [{"metric": {}, "value": [1, "50"]}]}})
            return None

        self.run_next(scrape_failure)
        current = self.get(path).json()
        result_id = current["result_id"]
        plan = current["investigation"]["operator_plan"]
        step = plan["primary"]
        reference = {"result_id": result_id, "section": "primary"}
        self.assertEqual(self.action(identifier, "note", note="核对实例后恢复采集", plan_reference=reference).status_code, 200)
        initial, = self.get(path).json()["notes"]
        saved = initial["plan_reference"]
        self.assertEqual(saved["title"], step["title"])
        self.assertEqual(saved["evidence"], step["evidence"])
        self.assertEqual([check["probe"] for check in saved["recovery_checks"]], [check["probe"] for check in plan["recovery_checks"]])

        foreign = "f" * 32
        self.store.save_run(foreign, "ops:" + self.prod_id, {**self.store.get_run(result_id), "id": foreign})
        denied = self.action(identifier, "note", note="误选另一个事件的报告", plan_reference={**reference, "result_id": foreign})
        self.assertEqual(denied.status_code, 409)

        self.assertEqual(self.action(identifier, "reinvestigate").status_code, 200)
        self.assertEqual(self.action(identifier, "note", note="补记上一次的处置", plan_reference=reference).status_code, 200)
        after = self.get(path).json()
        archived, = after["history"]
        self.assertEqual(archived["result_id"], result_id)
        self.assertEqual([note["plan_reference"] for note in after["notes"]], [saved, saved])
        self.assertIsNone(after["verification_id"])
        audits = [row for row in after["audit"] if row["action"] == "note"]
        self.assertEqual([row["details"]["plan_reference"]["result_id"] for row in audits], [result_id, result_id])

    def test_audit_pages_do_not_skip_earlier_entries_when_new_actions_arrive(self):
        self.post_alert({"alert_service": "orders", "env": "prod"}, fingerprint="audit-prod")
        self.post_alert({"alert_service": "orders", "env": "dev"}, fingerprint="audit-dev")
        event, = self.events()
        unrelated, = self.events("dev")
        path = f"/events/{event['id']}"
        with self.store.write() as db:
            for revision in range(105):
                self.desk.audit(db, event["id"], "oncall@example", "verify", details={"revision": revision})
        current = self.get(path).json()
        newest = self.get(path + "/audit").json()
        self.assertEqual(newest["items"], list(reversed(current["audit"])))
        self.assertEqual(newest["before"], current["audit_before"])
        with self.store.write() as db:
            self.desk.audit(db, event["id"], "oncall@example", "note")
        seen = list(newest["items"])
        pointer = newest["before"]
        while pointer is not None:
            page = self.get(path + f"/audit?before={pointer}").json()
            seen.extend(page["items"])
            pointer = page["before"]
        self.assertEqual([row["details"]["revision"] for row in seen[:-1]], list(range(104, -1, -1)))
        self.assertEqual(seen[-1]["action"], "alert_firing")
        self.assertEqual(len({row["seq"] for row in seen}), len(seen))
        outside = self.get(f"/events/{unrelated['id']}/audit", "dev").json()["items"][0]["seq"]
        self.assertEqual(self.get(path + f"/audit?before={outside}").status_code, 404)
        self.assertEqual(self.get(path + "/audit", "dev").status_code, 404)

    def test_layered_target_is_preserved_for_queries_retries_recovery_and_tenant_drift(self):
        scope = self.raw_catalog["services"][0]
        scope["metric_targets"] = {
            "gateway": {"labels": {"job": "shared-gateway", "route": "orders"}, "url_env": "TEST_GATEWAY_URL",
                        "token_env": "TEST_GATEWAY_KEY", "tenant_env": "TEST_GATEWAY_TENANT"},
        }
        scope["metric_probes"] = {"http_502": "gateway"}
        scope["recovery"].append({"probe": "http_502", "sample_probe": "http_samples", "max_value": 1, "min_samples": 5})
        self.save_catalog(self.raw_catalog)
        self.env.update(TEST_GATEWAY_URL="https://gateway-prom.invalid", TEST_GATEWAY_KEY="gateway-key",
                        TEST_GATEWAY_TENANT="tenant.gateway")
        self.post_alert({"alert_service": "orders", "env": "prod", "alertname": "订单网关 502", "job": "ignore-alert-job"})
        identifier = self.events()[0]["id"]
        path = f"/events/{identifier}"

        def indicator(request, *, missing=False):
            query = request.url.params["query"]
            if request.url.host != "gateway-prom.invalid":
                return None
            if missing and "502" in query and float(request.url.params["time"]) > self.started:
                return httpx.Response(503)
            value = "0.2" if "502" in query else "100"
            return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector",
                                  "result": [{"value": [1, value], "metric": {"instance": "gate-1"}}]}})

        checked = self.run_next(lambda request: indicator(request, missing=True))
        gateway = [request for request in checked if request.url.host == "gateway-prom.invalid"]
        application = [request for request in checked if request.url.host == "prometheus.invalid"]
        self.assertTrue(gateway and application)
        for request in checked:
            query = request.url.params["query"]
            self.assertIn('environment="prod"', query)
            self.assertIn('cluster="east"', query)
            self.assertNotIn("ignore-alert-job", query)
        for request in gateway:
            self.assertIn('job="shared-gateway"', request.url.params["query"])
            self.assertIn('route="orders"', request.url.params["query"])
            self.assertEqual(request.headers["Authorization"], "Bearer gateway-key")
            self.assertEqual(request.headers["X-Scope-OrgID"], "tenant.gateway")
        self.assertTrue(all('job="real-orders"' in request.url.params["query"] for request in application))
        rows = {row["probe"]: row for row in self.get(path).json()["investigation"]["evidence"]}
        self.assertEqual(rows["http_502"]["metric_target"]["id"], "gateway")
        self.assertIsNone(rows["http_502"]["current"])
        self.assertEqual(rows["http_samples"]["metric_target"]["id"], "gateway")
        self.assertEqual(rows["scrape"]["metric_target"]["id"], "default")
        audit_path = path + "/probe-audit"
        self.store.audit_tool("other-investigation", "not-this-event", self.prod_id, "http_502", "prometheus", "timeout", None, None)
        audit = self.get(audit_path).json()["items"]
        gateway_reads = [entry for entry in audit if entry["probe"] == "http_502"]
        self.assertTrue(gateway_reads)
        self.assertTrue(all(entry["target_id"] == "gateway" and entry["window_seconds"] == 60 for entry in gateway_reads))
        self.assertTrue(any(entry["actor"] == "receiver:grafana" and entry["baseline_outcome"] == "ready"
                            and entry["current_outcome"] == "failed" for entry in gateway_reads))
        self.assertNotIn("other-investigation", json.dumps(audit))
        self.assertNotIn("tenant.gateway", json.dumps(audit))
        self.assertEqual(self.get(audit_path, "dev").status_code, 404)
        self.assertEqual(self.action(identifier, "retry_probe", evidence_id=rows["http_502"]["id"]).status_code, 200)
        retried = self.run_next(indicator)
        self.assertTrue(retried)
        self.assertTrue(all(request.url.host == "gateway-prom.invalid" for request in retried))
        self.assertEqual(["by(instance)" in request.url.params["query"] for request in retried], [False, True])
        self.assertTrue(all(abs(float(request.url.params["time"]) - rows["http_502"]["end"]) < 0.001 for request in retried))
        after_retry = self.get(path).json()
        retry_log = self.get(audit_path).json()["items"]
        instance_read = next(entry for entry in retry_log if entry["probe"] == "http_502_instance")
        self.assertEqual((instance_read["target_id"], instance_read["actor"]), ("gateway", "oncall@example"))
        self.assertIsNone(instance_read["baseline_end"])
        self.assertEqual(instance_read["current_end"], rows["http_502"]["end"])
        attempt, = after_retry["history"]
        earlier = self.get(audit_path + "?attempt=" + attempt["attempt_id"]).json()["items"]
        self.assertTrue(earlier)
        self.assertTrue(all(entry["actor"] == "receiver:grafana" for entry in earlier))
        self.assertEqual(self.action(identifier, "note", note="已处理", changed_at=iso(time() - 120)).status_code, 200)
        self.assertEqual(self.action(identifier, "verify").status_code, 200)
        verified = self.run_next(indicator)
        self.assertEqual({request.url.host for request in verified}, {"gateway-prom.invalid", "prometheus.invalid"})
        detail = self.get(path).json()
        self.assertEqual(detail["recovery_status"], "recovered")
        row = next(item for item in detail["verification"]["evidence"] if item["probe"] == "http_502")
        self.assertEqual(row["metric_target"]["id"], "gateway")
        self.assertNotIn("gateway-key", json.dumps(detail))
        self.env["TEST_GATEWAY_KEY"] = "rotated-gateway-key"
        self.assertEqual(self.get(path).json()["recovery_status"], "recovered")
        self.env["TEST_GATEWAY_TENANT"] = "another-tenant"
        with patch("triage.pilot_session.LivePrometheus") as client:
            changed = self.get(path).json()
            self.assertTrue(changed["verification_configuration_changed"])
            self.assertIn("租户", changed["metric_source_issue"])
            self.assertEqual(changed["recovery_status"], "insufficient")
            self.assertEqual(changed["verification"]["evidence"], detail["verification"]["evidence"])
            listed, = self.get("/events/queue").json()["items"]
            self.assertEqual(listed["recovery_status"], "insufficient")
            rejected = self.action(identifier, "close", verification_id=detail["verification_id"])
            self.assertEqual(rejected.status_code, 409, rejected.text)
            self.assertIn("租户", rejected.json()["detail"])
            self.assertEqual(self.action(identifier, "verify").status_code, 409)
            exported = prometheus_payload(self.store).decode("utf-8")
            self.assertIn(f'target_job="{self.prod_id}",verdict="待核实"', exported)
            self.assertNotIn(f'target_job="{self.prod_id}",verdict="恢复"', exported)
            client.assert_not_called()

        self.env["TEST_GATEWAY_TENANT"] = "tenant.gateway"
        self.assertEqual(self.action(identifier, "verify").status_code, 200)
        self.env["TEST_GATEWAY_TENANT"] = "another-tenant"
        with patch("triage.pilot_session.LivePrometheus") as client:
            self.desk.execute(*self.desk.claim())
            client.assert_not_called()
        denied = self.get(path).json()
        self.assertEqual(denied["state"], "failed")
        self.assertIn("租户", denied["message"])

    def test_recovery_profiles_require_user_signals_and_matching_histogram_samples(self):
        scope = self.raw_catalog["services"][0]
        scope["recovery_profile"] = "http"
        with self.assertRaisesRegex(ValueError, "HTTP 恢复必验项"):
            Catalog.model_validate(self.raw_catalog)
        scope["recovery"] = [
            {"probe": "http_5xx", "sample_probe": "http_samples", "min_samples": 20, "max_value": 1},
            {"probe": "http_p95", "sample_probe": "http_samples", "min_samples": 20, "max_value": 250},
            {"probe": "http_rps", "sample_probe": "http_samples", "min_samples": 20},
        ]
        with self.assertRaisesRegex(ValueError, "HTTP 延迟样本量"):
            Catalog.model_validate(self.raw_catalog)
        scope["recovery"][1]["sample_probe"] = "http_latency_samples"
        self.assertEqual(Catalog.model_validate(self.raw_catalog).services[0].recovery_profile, "http")

        scope["recovery_profile"] = "inference"
        scope["recovery"] = [{"probe": "ttft", "sample_probe": "ttft_samples", "min_samples": 30}]
        with self.assertRaisesRegex(ValueError, "引擎排队 P95"):
            Catalog.model_validate(self.raw_catalog)
        scope["recovery"].append({"probe": "engine_p95", "sample_probe": "engine_samples", "min_samples": 5})
        with self.assertRaisesRegex(ValueError, "至少为 20"):
            Catalog.model_validate(self.raw_catalog)
        scope["recovery"][-1]["min_samples"] = 20
        self.assertEqual(Catalog.model_validate(self.raw_catalog).services[0].recovery_profile, "inference")

    def test_http_502_instance_recovery_blocks_aggregate_pass_and_checks_closure(self):
        scope = self.raw_catalog["services"][0]
        scope["recovery"] = [{"probe": "http_502", "sample_probe": "http_samples", "min_samples": 10,
                              "max_value": 1, "per_instance": True, "min_traffic_ratio": .8}]
        self.save_catalog(self.raw_catalog)
        self.post_alert({"alert_service": "orders", "env": "prod", "alertname": "订单接口 502"})
        identifier = self.events()[0]["id"]
        url = f"/events/{identifier}"

        def readings(request, after="healthy"):
            query = request.url.params["query"]
            at = float(request.url.params["time"])
            if "by(instance)" not in query:
                values = [(None, .5 if '"502"' in query else 300)]
            elif '"502"' not in query:
                count = {"low": 9, "shifted": 20, "shifted_unhealthy": 20, "boundary": 80}.get(after, 100)
                count = count if at > self.started + 60 else 100
                values = [("api-a", 300 - count), ("api-b", count)]
            elif at <= self.started:
                values = [("api-a", .2), ("api-b", .3)]
            elif at <= self.started + 60.001:
                values = [("api-a", .2), ("api-b", 20)]
            else:
                values = [("api-a", .2)]
                if after != "missing":
                    values.append(("api-b", 11 if after in ("unhealthy", "shifted_unhealthy") else .4))
            result = [{"metric": {"instance": name} if name else {}, "value": [at, str(value)]}
                      for name, value in values]
            return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector", "result": result}})

        self.run_next(readings)
        self.assertEqual(self.action(identifier, "note", note="已记录处置", changed_at=iso(time() - 120)).status_code, 200)
        for mode, expected in (("unhealthy", "not_recovered"), ("missing", "insufficient"), ("low", "insufficient"),
                               ("shifted", "insufficient"), ("shifted_unhealthy", "not_recovered"), ("boundary", "recovered")):
            with self.subTest(mode=mode):
                self.assertEqual(self.action(identifier, "verify").status_code, 200)
                self.run_next(lambda request: readings(request, mode))
                result = self.get(url).json()
                self.assertEqual(result["recovery_status"], expected)
                evidence, = result["verification"]["evidence"]
                self.assertIs(evidence["aggregate_passed"], True)
                instance = next(item for item in evidence["instance_recovery"]["items"] if item["instance"] == "api-b")
                self.assertEqual(instance["incident"], 20)
                self.assertEqual(instance["minimum_comparable_samples"], 80)
                self.assertEqual(instance["passed"], {"recovered": True, "not_recovered": False, "insufficient": None}[expected])
                if mode == "shifted":
                    self.assertEqual(instance["samples"], 20)
                    self.assertIn("复测流量不足", instance["quality"])
                    measurements = prometheus_payload(self.store).decode("utf-8")
                    sample_metric = f'triage_live_recovery_value{{backend_instance="api-b",metric="HTTP 502 比例 · 请求样本",target_job="{self.prod_id}",window="验收下限"}} 80.0'
                    self.assertIn(sample_metric, measurements)
                if expected != "recovered":
                    self.assertEqual(self.action(identifier, "close").status_code, 409)
        verification = self.store.get_run(result["verification_id"])
        good = json.dumps(verification, ensure_ascii=False)
        verification["evidence"][0]["instance_samples"] = []
        with self.store.write() as db:
            db.execute("UPDATE runs SET result=? WHERE id=?", (json.dumps(verification), result["verification_id"]))
        self.assertEqual(self.action(identifier, "close").status_code, 409)
        with self.store.write() as db:
            db.execute("UPDATE runs SET result=? WHERE id=?", (good, result["verification_id"]))
        self.assertEqual(self.action(identifier, "close").status_code, 200)

    def test_instance_down_recovery_keeps_missing_instance_and_requires_its_samples(self):
        scope = self.raw_catalog["services"][0]
        scope["recovery_profile"] = "availability"
        scope["recovery"] = [
            {"probe": "probe_ok", "sample_probe": "probe_samples", "min_samples": 3, "min_value": 99},
            {"probe": "scrape", "sample_probe": "scrape_samples", "min_samples": 3,
             "min_value": 99, "per_instance": True},
        ]
        self.save_catalog(self.raw_catalog)
        self.post_alert({"alert_service": "orders", "env": "prod", "alertname": "订单实例掉线", "instance": "api-b"})
        event, = self.events()
        path = f"/events/{event['id']}"

        def readings(request, mode="healthy"):
            query = request.url.params["query"]
            at = float(request.url.params["time"])
            during_fault = self.started < at <= self.started + 60.001
            after = at > self.started + 60.001
            sample_query = "count_over_time" in query
            if "by(instance)" in query:
                values = [("api-a", 20 if sample_query else 100)]
                if not after or mode != "missing":
                    value = 20 if sample_query else 0 if during_fault or after and mode == "down" else 100
                    values.append(("api-b", value))
            else:
                value = 20 if sample_query else 50 if during_fault and "avg_over_time(up" in query else 100
                values = [(None, value)]
            return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector", "result": [
                {"metric": {"instance": instance} if instance else {}, "value": [at, str(value)]} for instance, value in values
            ]}})

        self.run_next(readings)
        self.assertEqual(self.action(event["id"], "note", note="已恢复采集目标", changed_at=iso(time() - 120)).status_code, 200)
        for mode, expected in (("down", "not_recovered"), ("missing", "insufficient")):
            self.assertEqual(self.action(event["id"], "verify").status_code, 200)
            self.run_next(lambda request: readings(request, mode))
            report = self.get(path).json()
            self.assertEqual(report["recovery_status"], expected)
            row = next(check for check in report["verification"]["evidence"] if check["probe"] == "scrape")
            self.assertIs(row["aggregate_passed"], True)
            failed = next(instance for instance in row["instance_recovery"]["items"] if instance["instance"] == "api-b")
            self.assertEqual(failed["incident"], 0)
            self.assertIs(failed["passed"], False if mode == "down" else None)
            self.assertEqual(self.action(event["id"], "close").status_code, 409)

        self.assertEqual(report["verification_retry_probes"], ["scrape"])
        queued = self.action(event["id"], "retry_verification", verification_probe="scrape",
                             verification_id=report["verification_id"])
        self.assertEqual(queued.status_code, 200, queued.text)
        requests = self.run_next(readings)
        self.assertTrue(requests)
        self.assertTrue(all("up{" in request.url.params["query"] for request in requests))
        self.assertEqual(self.get(path).json()["recovery_status"], "recovered")
        self.assertEqual(self.action(event["id"], "close").status_code, 200)

    def test_team_alert_first_queries_follow_the_notification_symptom(self):
        scenarios = (
            ("HighHTTP503Rate", ("http_503", "http_rps", "http_p95")),
            ("HTTP 504 上升", ("http_504", "http_rps", "http_p95")),
            ("订单接口 P95 延迟升高", ("http_p95", "http_latency_samples", "http_rps")),
            ("订单实例掉线", ("probe_ok", "scrape", "deploy_gap")),
            ("TargetDown", ("scrape", "probe_ok", "scrape_samples")),
            ("NodeFilesystemSpaceFillingUp", ("disk_free", "disk_free_samples", "inode_free")),
        )
        for title, expected in scenarios:
            with self.subTest(title=title):
                reply = self.post_alert({"alert_service": "orders", "env": "prod", "alertname": title}, fingerprint=title)
                self.assertEqual(reply.json()["matched"], 1)
                self.run_next()
                summary = next(item for item in self.events() if item["title"] == title)
                event = self.get(f"/events/{summary['id']}").json()
                self.assertEqual(event["state"], "complete", event["message"])
                run = self.store.get_run(event["result_id"])
                by_id = {row["id"]: row["probe"] for row in run["evidence"]}
                selection = next(row for row in run["trace"] if row["operation"] == "select_ops_probes")
                self.assertEqual(selection["selected_by"], "alert_symptom")
                self.assertEqual(tuple(by_id[key] for key in selection["query_ids"]), expected)
                self.assertIn("scrape_samples", by_id.values())

    def test_availability_recovery_requires_independent_probes_and_sample_counts(self):
        scope = self.raw_catalog["services"][0]
        scope["recovery_profile"] = "availability"
        with self.assertRaisesRegex(ValueError, "外部探测"):
            Catalog.model_validate(self.raw_catalog)
        scope["recovery"].append({"probe": "probe_ok", "sample_probe": "probe_samples",
                                  "min_samples": 3, "min_value": 99})
        self.save_catalog(self.raw_catalog)
        reply = self.post_alert({"alert_service": "orders", "env": "prod", "alertname": "订单实例掉线"})
        self.assertEqual(reply.json()["matched"], 1)
        identifier = self.events()[0]["id"]
        path = f"/events/{identifier}"
        observed = "scrape_fault"

        def respond(request):
            query = request.url.params["query"]
            baseline = float(request.url.params["time"]) < self.started
            external = "probe_success" in query
            collector = "up{" in query
            if external and observed == "external_missing":
                result = []
            else:
                if "count_over_time" in query:
                    number = 1 if external and observed == "external_low_samples" else 20
                elif external:
                    number = 0 if observed == "external_unhealthy" else 100
                elif collector:
                    number = 0 if observed == "scrape_fault" and not baseline else 100
                else:
                    number = 100
                result = [{"value": [1, str(number)], "metric": {}}]
            return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector", "result": result}})

        self.run_next(respond)
        event = self.get(path).json()
        hypotheses = {item["domain"]: item for item in event["investigation"]["hypotheses"]}
        self.assertEqual(hypotheses["monitoring"]["status"], "supported")
        self.assertEqual(hypotheses["availability"]["status"], "narrowed")
        self.assertEqual(event["investigation"]["operator_plan"]["primary"]["id"], "verify_scrape_path")
        self.assertEqual(self.action(identifier, "note", note="恢复监控采集", changed_at=iso(time() - 120)).status_code, 200)
        for observed, expected in (("external_missing", "insufficient"), ("external_low_samples", "insufficient"),
                                   ("external_unhealthy", "not_recovered"), ("healthy", "recovered")):
            with self.subTest(readout=observed):
                self.assertEqual(self.action(identifier, "verify").status_code, 200)
                self.run_next(respond)
                event = self.get(path).json()
                self.assertEqual(event["recovery_status"], expected)
                rows = {row["probe"]: row for row in event["verification"]["evidence"]}
                self.assertIs(rows["scrape"]["passed"], True)
                if expected != "recovered":
                    self.assertIsNot(rows["probe_ok"]["passed"], True)
                    self.assertEqual(self.action(identifier, "close").status_code, 409)
        self.assertEqual(self.action(identifier, "close").json()["state"], "closed")

    def test_http_event_requires_errors_tail_and_traffic_before_closing(self):
        scope = self.raw_catalog["services"][0]
        scope["recovery_profile"] = "http"
        scope["recovery"] = [
            {"probe": "http_5xx", "sample_probe": "http_samples", "min_samples": 20, "max_value": 1},
            {"probe": "http_p95", "sample_probe": "http_latency_samples", "min_samples": 20, "max_value": 250},
            {"probe": "http_rps", "sample_probe": "http_samples", "min_samples": 20, "min_value": 7, "min_traffic_ratio": .8},
        ]
        self.save_catalog(self.raw_catalog)
        self.post_alert({"alert_service": "orders", "env": "prod", "alertname": "Orders HTTP 502"})
        identifier = self.events()[0]["id"]
        path = f"/events/{identifier}"
        after = None

        def respond(request):
            query = request.url.params["query"]
            baseline = float(request.url.params["time"]) < self.started
            tail, latency_samples, traffic, requests = after or ((120, 100, 10, 100) if baseline else (680, 115, 10, 135))
            if "histogram_quantile" in query and "http_request_duration_seconds_bucket" in query:
                value = tail
            elif "http_request_duration_seconds_count" in query:
                value = latency_samples
            elif "rate(http_requests_total" in query:
                value = traffic
            elif 'status=~"5.."' in query or 'status=~"502"' in query:
                value = 0.3 if after or baseline else 9
            else:
                value = requests
            return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector",
                                      "result": [{"value": [1, str(value)], "metric": {}}]}})

        self.run_next(respond)
        event = self.get(path).json()
        self.assertEqual(event["state"], "complete")
        original = self.store.get_run(event["result_id"])
        self.assertEqual(self.action(identifier, "note", note="已处理网关", changed_at=iso(time() - 120)).status_code, 200)
        with closing(self.store.connect()) as db, db:
            partial = {**original, "ops_recovery": original["ops_recovery"][:-1]}
            db.execute("UPDATE runs SET result=? WHERE id=?", (json.dumps(partial), event["result_id"]))
        incomplete = self.action(identifier, "verify")
        self.assertEqual(incomplete.status_code, 409)
        self.assertIn("完整恢复条件", incomplete.json()["detail"])
        self.assertIsNone(self.desk.claim())
        with closing(self.store.connect()) as db, db:
            db.execute("UPDATE runs SET result=? WHERE id=?", (json.dumps(original), event["result_id"]))

        for after, expected, blocked_probe in (
                ((160, 2, 10, 100), "insufficient", "http_p95"),
                ((350, 100, 10, 100), "not_recovered", "http_p95"),
                ((160, 100, 2, 100), "not_recovered", "http_rps"),
                ((160, 100, 8, 50), "insufficient", "http_rps"),
                ((160, 100, 8, 80), "recovered", None)):
            with self.subTest(after=after):
                self.assertEqual(self.action(identifier, "verify").status_code, 200)
                self.run_next(respond)
                event = self.get(path).json()
                self.assertEqual(event["recovery_status"], expected)
                rows = {row["probe"]: row for row in event["verification"]["evidence"]}
                self.assertEqual(rows["http_p95"]["samples"], after[1])
                self.assertEqual(rows["http_p95"]["incident_samples"], 115)
                self.assertEqual(rows["http_rps"]["incident_samples"], 135)
                prior_sample = rows["http_p95"]["prior_sample_evidence"]
                self.assertEqual((prior_sample["baseline"], prior_sample["current"]), (100, 115))
                self.assertEqual(prior_sample["end"], original["anchor"])
                self.assertEqual(prior_sample["probe"], "http_latency_samples")
                self.assertEqual(rows["http_p95"]["upper"], 250)
                self.assertEqual(rows["http_rps"]["samples"], after[3])
                self.assertEqual(rows["http_rps"]["minimum_comparable_samples"], 80)
                if blocked_probe:
                    self.assertIsNot(rows[blocked_probe]["passed"], True)
                    self.assertEqual(self.action(identifier, "close").status_code, 409)

        report_id = event["verification_id"]
        verification = self.store.get_run(report_id)
        with closing(self.store.connect()) as db, db:
            partial = {**verification, "evidence": verification["evidence"][:-1]}
            db.execute("UPDATE runs SET result=? WHERE id=?", (json.dumps(partial), report_id))
        missing_evidence = self.action(identifier, "close")
        self.assertEqual(missing_evidence.status_code, 409)
        self.assertIn("缺少一项或多项必验指标", missing_evidence.json()["detail"])
        saved = json.dumps(verification)
        next(row for row in verification["evidence"] if row["probe"] == "http_rps")["minimum_comparable_samples"] = 20
        with closing(self.store.connect()) as db, db:
            db.execute("UPDATE runs SET result=? WHERE id=?", (json.dumps(verification), report_id))
        self.assertIn("复测流量门槛", self.action(identifier, "close").json()["detail"])
        for field in ("query", "declared_count", "sample_query", "sample_window", "historical_count", "historical_window"):
            with self.subTest(field=field):
                modified = json.loads(saved)
                measure = next(row for row in modified["evidence"] if row["probe"] == "http_rps")
                sample = measure["sample_evidence"]
                if field == "query":
                    measure["query"] = 'sum(rate(http_requests_total{job="other"}[60s]))'
                elif field == "declared_count":
                    measure["samples"] = sample["current"] = 200
                elif field == "sample_query":
                    sample["query"] = 'sum(increase(http_requests_total{job="other"}[60s]))'
                elif field == "historical_count":
                    measure["incident_samples"] += 10
                elif field == "historical_window":
                    measure["prior_sample_evidence"]["end"] -= 60
                else:
                    sample["end"] -= 60
                with self.store.write() as db:
                    db.execute("UPDATE runs SET result=? WHERE id=?", (json.dumps(modified), report_id))
                rejected = self.action(identifier, "close")
                self.assertEqual(rejected.status_code, 409)
                self.assertIn("PromQL" if field == "query" else "样本量", rejected.json()["detail"])
        legacy = json.loads(saved)
        for row in legacy["evidence"]:
            row.pop("sample_evidence")
            row.pop("prior_sample_evidence")
            row.pop("incident_samples")
        with closing(self.store.connect()) as db, db:
            db.execute("UPDATE runs SET result=? WHERE id=?", (json.dumps(legacy), report_id))
        view = self.get(path).json()
        legacy_p95 = next(row for row in view["verification"]["evidence"] if row["probe"] == "http_p95")
        self.assertEqual(legacy_p95["incident_samples"], 115)
        self.assertEqual(self.action(identifier, "close").json()["state"], "closed")

    def test_reverification_preserves_history_and_reports_absolute_limit_with_missing_baseline(self):
        scope = self.raw_catalog["services"][0]
        scope["recovery"] = [{"probe": "http_502", "sample_probe": "http_samples", "min_samples": 20, "max_value": 1}]
        self.save_catalog(self.raw_catalog)
        self.post_alert({"alert_service": "orders", "env": "prod", "alertname": "Orders HTTP 502"})
        identifier = self.events()[0]["id"]
        url = f"/events/{identifier}"
        current = 4
        samples = 100

        def readings(request):
            query = request.url.params["query"]
            at = float(request.url.params["time"])
            ratio = 'status=~"502"' in query
            result = [] if ratio and at < self.started else [{"metric": {}, "value": [at, str(current if ratio else samples)]}]
            return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector", "result": result}})

        self.run_next(readings)
        original = self.get(url).json()["result_id"]
        changed = time() - 3
        self.assertEqual(self.action(identifier, "note", note="已处理", changed_at=iso(changed)).status_code, 200)
        self.assertEqual(self.action(identifier, "verify").status_code, 409)
        self.assertAlmostEqual(self.get(url).json()["verify_available_at"], changed + 60, delta=0.000001)
        self.assertIsNone(self.desk.claim())
        self.assertEqual(self.action(identifier, "note", note="补上实际处置时间", changed_at=iso(time() - 200)).status_code, 200)

        results = []
        for current, samples, expected in ((4, 100, "not_recovered"), (4, 5, "insufficient"), (.3, 100, "insufficient")):
            self.assertEqual(self.action(identifier, "verify").status_code, 200)
            self.run_next(readings)
            result = self.get(url).json()
            self.assertEqual(result["result_id"], original)
            self.assertEqual(result["recovery_status"], expected)
            row, = result["verification"]["evidence"]
            self.assertIsNone(row["baseline"])
            self.assertEqual(row["current"], current)
            if expected == "not_recovered":
                self.assertIn("服务约定阈值", row["quality"])
            self.assertEqual(self.action(identifier, "close").status_code, 409)
            results.append(result)

        self.assertEqual(self.action(identifier, "note", note="复核处置时间", changed_at=iso(time() - 180)).status_code, 200)
        event = self.get(url).json()
        self.assertIsNone(event["recovery_status"])
        history = event["history"]
        self.assertEqual([entry["reason"] for entry in history], ["verification", "verification", "disposition_time"])
        for entry, expected in zip(history, results):
            archived = self.get(url + "/history/" + entry["attempt_id"]).json()
            self.assertEqual(archived["verification"], expected["verification"])
            self.assertEqual(entry["recovery_status"], expected["recovery_status"])
            self.assertEqual(entry["verification_anchor"], expected["verification"]["anchor"])

    def test_catalog_rejects_conflicting_environment_and_cross_target_sample_pairs(self):
        scope = self.raw_catalog["services"][0]
        scope["metric_targets"] = {"engine": {"labels": {"job": "orders-engine", "environment": "dev"}}}
        scope["metric_probes"] = {"engine_p95": "engine"}
        with self.assertRaisesRegex(ValueError, "环境"):
            Catalog.model_validate(self.raw_catalog)
        scope["metric_targets"]["engine"]["labels"]["environment"] = "prod"
        scope["metric_probes"]["engine_samples"] = "default"
        with self.assertRaisesRegex(ValueError, "样本"):
            Catalog.model_validate(self.raw_catalog)
        del scope["metric_probes"]["engine_samples"]
        configured = Catalog.model_validate(self.raw_catalog).services[0]
        self.assertEqual(configured.resolved_metric_probes()["engine_samples"], "engine")

    def test_catalog_rejects_cross_environment_default_labels_without_layered_targets(self):
        labels = self.raw_catalog["services"][0]["sources"]["prometheus"]["labels"]
        labels["env"] = "dev"
        with self.assertRaisesRegex(ValueError, "环境"):
            Catalog.model_validate(self.raw_catalog)

    def test_coverage_reads_each_auxiliary_source_with_the_original_connection_snapshot(self):
        self.configure_auxiliary_sources()
        http_client = httpx.Client
        connectors = []
        original = {"loki.invalid", "tempo.invalid", "grafana.invalid"}

        def respond(request):
            if request.url.host == "prometheus.invalid":
                for name in ("LOKI", "TEMPO", "GRAFANA"):
                    for key in ("URL", "KEY", "TENANT"):
                        self.env[f"TEST_AUX_{name}_{key}"] = "https://replacement.invalid" if key == "URL" else "replacement"
                return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector",
                                          "result": [{"value": [1, "100"], "metric": {}}]}})
            connectors.append(request)
            self.assertIn(request.url.host, original)
            name = request.url.host.split(".")[0]
            self.assertEqual(request.headers["Authorization"], "Bearer " + name + "-read-key")
            if name != "grafana":
                self.assertEqual(request.headers["X-Scope-OrgID"], name + "-prod-tenant")
            if name == "loki":
                self.assertEqual(request.url.path, "/loki/api/v1/query_range")
                self.assertIn('app="orders",environment="prod"', request.url.params["query"])
                return httpx.Response(200, json={"data": {"result": [{"values": [["1", "fixture secret text"]]}]}})
            if name == "tempo":
                self.assertEqual(request.url.path, "/api/search")
                self.assertIn('resource.service.namespace = "commerce"', request.url.params["q"])
                return httpx.Response(200, json={"traces": [{}]})
            self.assertEqual(request.url.path, "/api/annotations")
            self.assertEqual(request.url.params.get_list("tags"), ["service:orders", "env:prod"])
            self.assertEqual(request.headers["X-Grafana-Org-Id"], "42")
            self.assertNotIn("X-Scope-OrgID", request.headers)
            return httpx.Response(200, json=[{}])

        with patch("triage.ops_sources.httpx.Client",
                   side_effect=lambda **options: http_client(transport=httpx.MockTransport(respond), **options)):
            response = self.client.post("/api/team/coverage", headers={"Authorization": "Bearer prod"},
                                        json={"service": self.prod_id})
            initial_hosts = {request.url.host for request in connectors}
            self.configure_auxiliary_sources()
            self.env["TEST_AUX_GRAFANA_TENANT"] = "invalid"
            connectors.clear()
            invalid = self.client.post("/api/team/coverage", headers={"Authorization": "Bearer prod"},
                                       json={"service": self.prod_id})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(initial_hosts, original)
        self.assertEqual({row["source"]: row["samples"] for row in response.json()["sources"]},
                         {"loki": 1, "tempo": 1, "grafana": 1})
        self.assertNotIn("fixture secret text", response.text)
        self.assertNotIn("read-key", response.text)
        self.assertEqual(invalid.status_code, 200, invalid.text)
        self.assertEqual({request.url.host for request in connectors}, {"loki.invalid", "tempo.invalid"})
        self.assertEqual(next(row["state"] for row in invalid.json()["sources"] if row["source"] == "grafana"),
                         "not_configured")

    def test_intake_can_retry_one_auxiliary_source_and_keep_the_same_onboarding_record(self):
        self.configure_auxiliary_sources()
        client = httpx.Client
        requests = []
        headers = {"Authorization": "Bearer prod-intake"}
        path = "/api/team/onboarding-record"
        started = self.client.post(path, headers=headers, json={"action": "start"}).json()
        bound = self.client.post(path, headers=headers, json={"action": "bind", "attempt": started["id"],
                                 "service": self.prod_id, "receiver": "grafana"})
        self.assertEqual(bound.status_code, 200, bound.text)

        def respond(request):
            requests.append(request)
            host = request.url.host
            if host == "prometheus.invalid":
                return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector",
                                      "result": [{"value": [1, "100"], "metric": {}}]}})
            if host == "loki.invalid":
                if request.headers["Authorization"] != "Bearer updated-read-key":
                    return httpx.Response(403)
                return httpx.Response(200, json={"data": {"result": []}})
            if host == "tempo.invalid":
                return httpx.Response(503)
            self.assertEqual(host, "grafana.invalid")
            return httpx.Response(200, json=[])

        def check(**options):
            return self.client.post("/api/team/coverage", headers=headers,
                                    json={"service": self.prod_id, "onboarding": True, **options})

        with patch("triage.ops_sources.httpx.Client",
                   side_effect=lambda **options: client(transport=httpx.MockTransport(respond), **options)):
            initial = check()
            self.assertEqual(initial.status_code, 200, initial.text)
            first = initial.json()
            recorded_sources = {row["source"]: row for row in first["sources"]}
            self.assertEqual(recorded_sources["loki"]["state"], "denied")
            self.assertEqual(recorded_sources["tempo"]["state"], "unavailable")
            original = next(request for request in requests if request.url.host == "loki.invalid")
            requests.clear()
            self.env["TEST_AUX_LOKI_KEY"] = "updated-read-key"
            retry = {"retry_failed": True, "retry_checked_at": first["checked_at"], "retry_source": "loki"}
            self.assertEqual(check(**retry, retry_probe="scrape").status_code, 422)
            with patch("triage.pilot_session.LivePrometheus",
                       side_effect=AssertionError("Auxiliary-only retry opened an unrelated metric client.")):
                response = check(**retry)
            self.assertEqual(response.status_code, 200, response.text)
            repeated, = requests
            self.assertEqual(repeated.url, original.url)
            result = response.json()
            revised = {row["source"]: row for row in result["sources"]}
            self.assertEqual(revised["loki"]["state"], "ready")
            self.assertEqual(revised["tempo"], recorded_sources["tempo"])
            self.assertEqual(revised["grafana"], recorded_sources["grafana"])
            self.assertEqual(result["metrics"], first["metrics"])
            self.assertEqual(result["coverage_attempt"], started["id"])
            requests.clear()
            self.assertEqual(check(**retry).status_code, 409)
            self.assertFalse(requests)
        saved = self.get(f"/intake-readiness?service={self.prod_id}", "prod-intake").json()
        self.assertEqual(saved["coverage"]["sources"], result["sources"])

    def test_auxiliary_clues_guide_model_queries_without_exporting_raw_source_data(self):
        self.configure_auxiliary_sources()
        self.raw_catalog["services"][0]["alert_investigation"]["model"] = True
        self.save_catalog(self.raw_catalog)
        self.post_alert({"alert_service": "orders", "env": "prod"})
        identifier = self.events()[0]["id"]
        fixture_secret = "fixture-private-password-and-raw-source-identifier"
        model_prompts, sent = [], []
        http_client = httpx.Client

        class ContextPlanner:
            def bind_tools(self, tools, *, tool_choice):
                self.tool = tools[0].name
                return self

            def invoke(self, messages):
                prompt = messages[-1].content
                model_prompts.append(prompt)
                data = json.loads(prompt)
                available = {pair[1]: identifier for identifier, pair in data["available"].items()}
                known = [row for row in data["observed"] if row.get("diagnostic_context")]
                if "logs" in available:
                    args = {"probes": [available[key] for key in ("logs", "traces", "changes")],
                            "reason": "查询同一故障窗内的错误和变更线索"}
                elif "pg_connections" in available:
                    log_id = next(row["id"] for row in known if row["probe"] == "logs")
                    test.assertEqual(data["context_guided_queries"][available["pg_connections"]], [log_id])
                    args = {"probes": [available["pg_connections"]], "focus": ["postgres"], "evidence": [log_id],
                            "reason": "核对连接数指标和日志时间是否一致"}
                else:
                    args = {"probes": [next(iter(available.values()))], "reason": "继续读取同范围指标"}
                return AIMessage(content="", tool_calls=[{"id": "context-plan", "name": self.tool, "args": args}])

        test = self

        def respond(request):
            sent.append(request)
            params = request.url.params
            if request.url.host == "loki.invalid":
                start, end = int(params["start"]), int(params["end"])
                values = [[str(start + 1_000_000_000), "ERROR remaining connection slots " + fixture_secret],
                          [str(end + 10_000_000_000), "Out of memory PASSWORD=" + fixture_secret]]
                return httpx.Response(200, json={"status": "success", "data": {"resultType": "streams",
                                      "result": [{"stream": {"key": fixture_secret}, "values": values}]}})
            if request.url.host == "tempo.invalid":
                start = int(params["start"]) + 1
                traces = [{"startTimeUnixNano": str(start * 1_000_000_000), "durationMs": 442,
                           "traceID": fixture_secret, "rootTraceName": fixture_secret}]
                return httpx.Response(200, json={"traces": traces})
            if request.url.host == "grafana.invalid":
                time_ms = int(params["from"]) + 1000
                return httpx.Response(200, json=[{"time": time_ms, "tags": ["release", fixture_secret],
                                                   "text": fixture_secret}])
            return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector",
                                      "result": [{"value": [1, "100"], "metric": {}}]}})

        with (patch("triage.pilot_session.configured_model", return_value=ContextPlanner()),
              patch("triage.ops_sources.httpx.Client",
                    side_effect=lambda **options: http_client(transport=httpx.MockTransport(respond), **options))):
            self.desk.execute(*self.desk.claim())
        response = self.get(f"/events/{identifier}")
        detail = response.json()
        self.assertEqual(detail["state"], "complete", detail.get("message"))
        self.assertTrue(model_prompts)
        self.assertNotIn(fixture_secret, response.text)
        self.assertNotIn(fixture_secret, "".join(model_prompts))
        rows = {row["probe"]: row for row in detail["investigation"]["evidence"]}
        self.assertTrue(any("pg_stat_database_numbackends" in request.url.params.get("query", "") for request in sent))
        self.assertEqual(rows["logs"]["diagnostic_context"]["timed_samples"], 1)
        self.assertEqual([item["kind"] for item in rows["logs"]["diagnostic_context"]["categories"]], ["postgres"])
        self.assertEqual(rows["traces"]["diagnostic_context"]["slowest_trace"]["duration_ms"], 442)
        self.assertEqual(rows["changes"]["diagnostic_context"]["categories"][0]["kind"], "release")
        postgres = next(row for row in detail["investigation"]["hypotheses"] if row["domain"] == "postgres")
        self.assertEqual(postgres["context"], [rows["logs"]["id"]])
        self.assertFalse(postgres["support"])
        self.assertTrue(any("核对同期线索 [" + rows["logs"]["id"] in row["detail"] for row in detail["events"]))

    def test_auxiliary_sample_cap_and_timestamps_keep_outside_metadata_out_of_clues(self):
        logs = [[str(second * 10**9), "no such host"] for second in range(110, 130)]
        logs.extend([[str(150 * 10**9), "disk full"], [str(155 * 10**9), "out of memory"]])
        context = summarize("logs", {"data": {"result": [{"values": logs}]}}, 100, 160)
        self.assertTrue(context["at_limit"])
        self.assertEqual((context["returned_samples"], context["timed_samples"], context["last_at"]), (20, 20, 129))
        self.assertEqual([(row["kind"], row["count"]) for row in context["categories"]], [("dns", 20)])
        traces = [{"startTimeUnixNano": 10**400, "durationMs": 987},
                  {"startTimeUnixNano": 151 * 10**9, "durationMs": 123}]
        context = summarize("traces", {"traces": traces}, 100, 160)
        self.assertEqual(context["timed_samples"], 1)
        self.assertEqual(context["slowest_trace"], {"duration_ms": 123, "at": 151})
        self.assertEqual(summarize("traces", {"metrics": {}}, 100, 160)["returned_samples"], 0)

    def test_missing_log_credential_can_be_fixed_and_retried_in_original_window(self):
        self.configure_auxiliary_sources()
        sources = self.raw_catalog["services"][0]["sources"]
        del sources["tempo"], sources["grafana"]
        self.save_catalog(self.raw_catalog)
        self.env["TEST_AUX_LOKI_KEY"] = ""
        self.post_alert({"alert_service": "orders", "env": "prod"})
        event, = self.events()
        identifier = event["id"]
        path = f"/events/{identifier}"
        self.run_next()
        before = self.get(path).json()
        logs = next(row for row in before["investigation"]["evidence"] if row["probe"] == "logs")
        scrape = next(row for row in before["investigation"]["evidence"] if row["probe"] == "scrape")
        self.assertEqual(logs["read_status"]["current"], "not_configured")
        self.assertTrue(logs["query"])
        self.assertIn(logs["id"], before["retryable_evidence"])
        self.assertNotIn(scrape["id"], before["retryable_evidence"])
        self.assertEqual(self.action(identifier, "retry_probe", evidence_id=scrape["id"]).status_code, 422)
        self.env["TEST_AUX_LOKI_KEY"] = "restored-log-key"
        self.assertEqual(self.action(identifier, "retry_probe", evidence_id=logs["id"]).status_code, 200)
        sent = []
        http_client = httpx.Client

        def respond(request):
            sent.append(request)
            start = int(request.url.params["start"])
            return httpx.Response(200, json={"status": "success", "data": {"resultType": "streams",
                "result": [{"stream": {}, "values": [[str(start + 1_000_000_000), "ERROR connection refused"]]}]}})

        with patch("triage.ops_sources.httpx.Client", side_effect=lambda **options:
                   http_client(transport=httpx.MockTransport(respond), **options)):
            self.desk.execute(*self.desk.claim())

        request, = sent
        self.assertEqual(request.url.host, "loki.invalid")
        self.assertEqual(request.url.params["query"], logs["query"])
        self.assertEqual(int(request.url.params["start"]), int(logs["start"] * 1e9))
        self.assertEqual(int(request.url.params["end"]), int(logs["end"] * 1e9))
        self.assertEqual(request.headers["Authorization"], "Bearer restored-log-key")
        self.assertEqual(request.headers["X-Scope-OrgID"], "loki-prod-tenant")
        after = self.get(path).json()
        updated = next(row for row in after["investigation"]["evidence"] if row["id"] == logs["id"])
        self.assertEqual(updated["current"], 1)
        self.assertNotIn(logs["id"], after["retryable_evidence"])
        self.assertNotIn("restored-log-key", json.dumps(after))

    def test_auxiliary_scope_change_stops_resume_and_allows_fresh_investigation_at_same_window(self):
        self.configure_auxiliary_sources()
        self.post_alert({"alert_service": "orders", "env": "prod"})
        identifier = self.events()[0]["id"]
        path = f"/events/{identifier}"
        progress = self.desk.progress
        paused = False

        def pause_after_read(event_id, lease, changes=None, **options):
            nonlocal paused
            current = progress(event_id, lease, changes, **options)
            if options.get("usable_evidence") and not paused:
                paused = True
                self.assertEqual(self.action(identifier, "pause").status_code, 200)
            return current

        with (patch.object(self.desk, "progress", side_effect=pause_after_read),
              patch("triage.ops_sources.optional_read", return_value=AuxiliaryRead("ready", "", "scope filter", None))):
            self.run_next()
        initial = self.get(path).json()
        self.assertEqual(initial["state"], "paused")
        self.assertTrue(initial["draft_evidence"])
        with closing(self.store.connect()) as db:
            checkpoint, = db.execute("SELECT id FROM inquiry_checkpoint").fetchone()
        saved = self.store.get_inquiry(checkpoint)["context"]["metric_routes"]
        self.assertEqual(set(saved), {"default", "source:loki", "source:tempo", "source:grafana"})

        for key, replacement, source in (("TEST_AUX_LOKI_TENANT", "dev-tenant", "Loki"),
                                         ("TEST_AUX_TEMPO_URL", "https://moved.invalid", "Tempo"),
                                         ("TEST_AUX_GRAFANA_URL", "https://moved.invalid", "Grafana")):
            with patch.dict(os.environ, {key: replacement}):
                self.assertEqual(self.action(identifier, "resume").status_code, 200)
                with patch("triage.pilot_session.LivePrometheus") as prometheus, patch("triage.ops_sources.optional_read") as auxiliary:
                    self.desk.execute(*self.desk.claim())
                    prometheus.assert_not_called()
                    auxiliary.assert_not_called()
                failed = self.get(path).json()
                self.assertEqual(failed["state"], "failed")
                self.assertIn(source, failed["message"])
                self.assertEqual(failed["draft_evidence"], initial["draft_evidence"])

        scope = load_catalog().services[0]
        self.env["TEST_AUX_LOKI_KEY"] = "rotated"
        renewed = open_metric_routes(scope, lambda *_: object(), expected_url="https://prometheus.invalid",
                                     expected_snapshot=saved, auxiliary_mode="recorded")
        self.assertEqual(renewed.snapshot, saved)
        self.assertEqual(renewed.auxiliary["loki"].headers()["Authorization"], "Bearer rotated")
        old = {"default": saved["default"]}
        metric_only = open_metric_routes(scope, lambda *_: object(), expected_url="https://prometheus.invalid",
                                         expected_snapshot=old, auxiliary_mode="none")
        self.assertEqual(metric_only.snapshot, old)
        self.assertEqual(metric_only.auxiliary, {})
        with self.assertRaisesRegex(ValueError, "缺少辅助数据源"):
            open_metric_routes(scope, lambda *_: self.fail("Must verify sources before opening clients"),
                               expected_url="https://prometheus.invalid", expected_snapshot=old,
                               auxiliary_mode="recorded")

        self.env["TEST_AUX_TEMPO_URL"] = "https://moved.invalid"
        self.assertEqual(self.action(identifier, "reinvestigate", "dev").status_code, 404)
        self.assertEqual(self.action(identifier, "reinvestigate").status_code, 200)
        current = self.get(path).json()
        self.assertEqual(current["anchor"], initial["anchor"])
        self.assertEqual(current["window"], initial["window"])
        historical, = current["history"]
        self.assertEqual(historical["reason"], "reinvestigate")
        previous = self.get(path + "/history/" + historical["attempt_id"]).json()
        self.assertEqual(previous["draft_evidence"], initial["draft_evidence"])
        with patch("triage.ops_sources.optional_read", return_value=AuxiliaryRead("ready", "", "scope filter", None)):
            self.run_next()
        finished = self.get(path).json()
        self.assertEqual(finished["state"], "complete")
        self.assertEqual(finished["investigation"]["anchor"], initial["anchor"])
        latest = self.store.get_run(finished["result_id"])["metric_routes"]
        self.assertNotEqual(latest["source:tempo"], saved["source:tempo"])
        self.env["TEST_AUX_GRAFANA_TENANT"] = "moved"
        self.assertEqual(self.action(identifier, "note", note="完成处置", changed_at=iso(time() - 120)).status_code, 200)
        self.assertEqual(self.action(identifier, "verify").status_code, 200)
        with patch("triage.ops_sources.optional_read") as auxiliary:
            self.assertTrue(self.run_next())
            auxiliary.assert_not_called()
        verified = self.get(path).json()
        self.assertEqual(verified["recovery_status"], "recovered")
        self.assertEqual(self.store.get_run(verified["verification_id"])["metric_routes"], latest)

    def test_missing_default_credentials_keeps_independent_layer_in_coverage_and_recovery(self):
        scope = self.raw_catalog["services"][0]
        scope["metric_targets"] = {"engine": {"labels": {"job": "orders-engine"}, "url_env": "TEST_ENGINE_PROM",
                                               "token_env": "TEST_ENGINE_KEY"}}
        scope["metric_probes"] = {"engine_p95": "engine"}
        scope["recovery"].append({"probe": "engine_p95", "sample_probe": "engine_samples", "max_value": 110, "min_samples": 3})
        self.save_catalog(self.raw_catalog)
        del self.env["TEST_PROM_KEY"]
        self.env["TEST_ENGINE_PROM"] = "https://engine-prometheus.invalid"
        self.env["TEST_ENGINE_KEY"] = "engine-read-only"
        sent = []

        def respond(request):
            sent.append(request)
            self.assertEqual(request.url.host, "engine-prometheus.invalid")
            self.assertEqual(request.headers["Authorization"], "Bearer engine-read-only")
            self.assertNotIn("X-Scope-OrgID", request.headers)
            self.assertIn('job="orders-engine"', request.url.params["query"])
            self.assertIn('environment="prod"', request.url.params["query"])
            return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector",
                                      "result": [{"value": [1, "100"], "metric": {}}]}})

        def client(*args, **kwargs):
            live = LivePrometheus(*args, **kwargs)
            live.http.close()
            live.http = httpx.Client(transport=httpx.MockTransport(respond))
            return live

        with patch("triage.pilot_session.LivePrometheus", side_effect=client):
            response = self.client.post("/api/team/coverage", headers={"Authorization": "Bearer prod"},
                                        json={"service": self.prod_id})
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["signal"]["state"], "not_configured")
        self.assertEqual(result["metric_targets"][0]["signal"]["state"], "ready")
        self.assertEqual({row["probe"]: row["state"] for row in result["metrics"]},
                         {"scrape": "not_configured", "engine_p95": "ready"})
        self.assertEqual(result["recovery_coverage"], {"ready": 1, "total": 2})
        self.assertTrue(sent)
        self.assertEqual(self.events(), [])

        self.post_alert({"alert_service": "orders", "env": "prod"})
        identifier = self.events()[0]["id"]
        requests = self.run_next(respond)
        self.assertTrue(requests)
        detail = self.get(f"/events/{identifier}").json()
        self.assertEqual(detail["state"], "complete")
        by_probe = {row["probe"]: row for row in detail["investigation"]["evidence"]}
        self.assertEqual(by_probe["engine_p95"]["current"], 100)
        self.assertEqual(by_probe["scrape"]["read_status"]["current"], "not_configured")
        self.assertEqual(self.action(identifier, "note", note="处理完成", changed_at=iso(time() - 120)).status_code, 200)
        self.assertEqual(self.action(identifier, "verify").status_code, 200)
        self.run_next(respond)
        verified = self.get(f"/events/{identifier}").json()
        self.assertEqual(verified["recovery_status"], "insufficient")
        self.assertEqual({row["probe"]: row["passed"] for row in verified["verification"]["evidence"]},
                         {"engine_p95": True, "scrape": None})
        self.assertEqual(self.action(identifier, "close").status_code, 409)

    def test_coverage_keeps_default_readable_and_does_not_query_an_unconfigured_layer(self):
        scope = self.raw_catalog["services"][0]
        scope["metric_targets"] = {
            "engine": {"labels": {"job": "orders-engine"}, "url_env": "TEST_UNCONFIGURED_ENGINE"},
        }
        scope["metric_probes"] = {"engine_p95": "engine"}
        self.save_catalog(self.raw_catalog)
        requests = []

        def values(request):
            requests.append(request)
            return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector",
                                  "result": [{"value": [1, "100"], "metric": {}}]}})

        def client(*args, **kwargs):
            live = LivePrometheus(*args, **kwargs)
            live.http.close()
            live.http = httpx.Client(transport=httpx.MockTransport(values))
            return live

        with patch.dict(os.environ):
            os.environ.pop("TEST_UNCONFIGURED_ENGINE", None)
            with patch("triage.pilot_session.LivePrometheus", side_effect=client):
                response = self.client.post("/api/team/coverage", headers={"Authorization": "Bearer prod"},
                                            json={"service": self.prod_id})
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["signal"]["state"], "ready")
        self.assertEqual(result["metric_targets"][0]["signal"]["state"], "not_configured")
        engine = next(item for item in result["metrics"] if item["probe"] == "engine_p95")
        self.assertEqual(engine["state"], "not_configured")
        self.assertEqual(engine["metric_target"]["id"], "engine")
        self.assertTrue(requests)
        self.assertTrue(all(request.url.host == "prometheus.invalid" and
                            'job="real-orders"' in request.url.params["query"] for request in requests))

    def test_replay_capture_has_distinct_permission_and_deidentifies_independent_windows(self):
        scope = self.raw_catalog["services"][0]
        scope["replay_exporters"] = ["prod-kb"]
        scope["recovery"].append({"probe": "http_502", "sample_probe": "http_samples", "max_value": 1, "min_samples": 5})
        self.save_catalog(self.raw_catalog)
        self.post_alert({"alert_service": "orders", "env": "prod", "alertname": "internal-order-host"})
        identifier = self.events()[0]["id"]
        event_path = f"/events/{identifier}"
        self.run_next()
        self.assertEqual(self.action(identifier, "note", note="用户姓名 internal-name",
                                     changed_at=iso(self.started + 40)).status_code, 200)
        self.assertEqual(self.action(identifier, "verify").status_code, 200)
        self.run_next()
        before = self.get(event_path, "editor").json()
        self.assertEqual(before["recovery_status"], "not_recovered")
        self.assertTrue(before["can_export_replay"])
        self.assertFalse(self.get(event_path).json()["can_export_replay"])
        url = "/api/team" + event_path + "/replay-export"
        payload = {"case_id": "pilot-017", "question": "接口返回 502，api_key=do-not-export",
                   "expected": "not_recovered", "expected_failed": ["http_502"], "expected_layers": []}
        self.assertEqual(self.client.post(url, headers={"Authorization": "Bearer prod"}, json=payload).status_code, 403)
        self.assertEqual(self.client.post(url, headers={"Authorization": "Bearer dev"}, json=payload).status_code, 404)
        requests = []

        def sample(request):
            requests.append(request)
            query = request.url.params["query"]
            value = "4" if "502" in query else "100"
            return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector",
                                  "result": [{"value": [1, value], "metric": {"instance": "internal-node-name"}}]}})

        def client(*args, **kwargs):
            live = LivePrometheus(*args, **kwargs)
            live.http.close()
            live.http = httpx.Client(transport=httpx.MockTransport(sample))
            return live

        with patch("triage.pilot_session.LivePrometheus", side_effect=client):
            result = self.client.post(url, headers={"Authorization": "Bearer editor"}, json=payload)
        self.assertEqual(result.status_code, 200, result.text)
        bundle = result.json()
        self.assertEqual(bundle["manifest"]["cases"][0]["origin"], "recorded")
        self.assertEqual(bundle["filename"], bundle["manifest"]["cases"][0]["replay"])
        self.assertIn("[已脱敏]", bundle["replay"]["question"])
        self.assertIn("dns_errors", bundle["replay"]["observations"])
        self.assertEqual(bundle["replay"]["instances_502"], {"instance-1": [4, 4, 4]})
        self.assertTrue(any("coredns_dns_responses_total" in request.url.params["query"] for request in requests))
        self.assertEqual({request.url.host for request in requests}, {"prometheus.invalid"})
        self.assertTrue(all(request.headers["X-Scope-OrgID"] == "prod-tenant" for request in requests))
        for private in ("internal-order-host", "real-orders", "internal-name", "internal-node-name",
                        "prod-tenant", "prom-key", "do-not-export", identifier, "editor@example"):
            self.assertNotIn(private, result.text)
        for field in ("baseline_end", "incident_end", "changed_at", "recovery_end"):
            self.assertTrue(bundle["replay"][field].startswith(("1999-", "2000-")))
        replay = replay_case(IncidentReplay.model_validate(bundle["replay"]))
        self.assertTrue(replay["passed"], replay["checks"])
        after = self.get(event_path, "editor").json()
        self.assertEqual((after["result_id"], after["verification_id"]), (before["result_id"], before["verification_id"]))
        self.assertTrue(any(row["action"] == "replay_exported:pilot-017" and row["actor"] == "editor@example"
                            for row in after["audit"]))

        original_catalog = load_catalog()
        scope["replay_exporters"] = []
        revoked_catalog = Catalog.model_validate(self.raw_catalog)
        revoked = Event()

        def revoke_after_first_read(request):
            revoked.set()
            return sample(request)

        def revoking_client(*args, **kwargs):
            live = client(*args, **kwargs)
            live.http.close()
            live.http = httpx.Client(transport=httpx.MockTransport(revoke_after_first_read))
            return live

        with patch("triage.pilot_session.LivePrometheus", side_effect=revoking_client), patch(
                "triage.pilot_session.load_catalog", side_effect=lambda: revoked_catalog if revoked.is_set() else original_catalog):
            refused = self.client.post(url, headers={"Authorization": "Bearer editor"},
                                       json={**payload, "case_id": "revoked-018"})
        self.assertTrue(revoked.is_set())
        self.assertEqual(refused.status_code, 403)
        self.assertNotIn("observations", refused.text)
        self.assertFalse(any(row["action"] == "replay_exported:revoked-018"
                             for row in self.get(event_path, "editor").json()["audit"]))

    def test_ambiguous_alert_is_visible_only_to_intake_reviewers_and_not_dispatched(self):
        receiver = self.raw_catalog["alert_receivers"][0]
        receiver["routes"].append({"scope": self.dev_id, "labels": {"alert_service": "orders", "env": "prod"}})
        self.save_catalog(self.raw_catalog)
        self.assertEqual(self.post_alert({"alert_service": "orders", "env": "prod"}).json()["pending"], 1)
        self.assertIsNone(self.desk.claim())
        self.assertEqual(self.events(), [])
        self.assertEqual(self.events("intake")[0]["binding_status"], "ambiguous")

    def test_intake_reviewer_must_have_service_access_and_assignment_keeps_one_event(self):
        labels = {"alert_service": "new-orders-route", "env": "prod", "cluster": "east"}
        self.assertEqual(self.post_alert(labels).json()["reasons"], {"unmatched": 1})
        identifier = self.events("intake")[0]["id"]
        path = f"/events/{identifier}"
        self.assertNotIn("evidence_requested_at", self.events("intake")[0])
        lead = self.get(path, "prod-intake").json()["assignment_review"]
        self.assertEqual([scope["id"] for scope in lead["targets"]], [self.prod_id])
        self.assertEqual(lead["scope_labels"], {"cluster": "east", "env": "prod"})
        self.assertEqual(self.get(path, "intake").json()["assignment_review"]["targets"], [])
        self.assertEqual(self.assign(identifier, self.prod_id, "intake").status_code, 403)
        self.assertEqual(self.assign(identifier, self.prod_id, "prod").status_code, 404)
        self.assertEqual(self.assign(identifier, self.dev_id).status_code, 403)
        self.assertEqual(self.assign(identifier, self.prod_id, reason="  ").status_code, 422)
        assigned = self.assign(identifier, self.prod_id, reason="已核对路由 api_key=never-store")
        self.assertEqual(assigned.status_code, 200, assigned.text)
        self.assertEqual(assigned.json()["state"], "queued")
        self.assertEqual(assigned.json()["binding_status"], "assigned")
        requested = assigned.json()["evidence_requested_at"]
        self.assertGreaterEqual(requested, assigned.json()["created"])
        self.assertNotIn("never-store", assigned.text)
        self.assertEqual(self.assign(identifier, self.prod_id).status_code, 409)
        self.assertEqual(self.post_alert(labels).json()["duplicate"], 1)
        self.assertEqual(len(self.events()), 1)
        reads = self.run_next()
        self.assertTrue(reads)
        self.assertTrue(all('job="real-orders"' in request.url.params["query"] for request in reads))

    def test_pending_alert_can_be_assigned_by_a_new_rule_without_counting_as_fresh_intake(self):
        labels = {"alert_service": "renamed-orders", "env": "prod"}
        self.assertEqual(self.post_alert(labels).json()["reasons"], {"unmatched": 1})
        pending, = self.events("intake")
        path = f"/events/{pending['id']}"
        before = self.get(path, "prod-intake").json()
        self.assertIsNone(before["assignment_review"]["rule_match"])
        self.assertNotIn("label_match_keys", before)
        self.assertNotIn("label_parser_revision", before)

        receiver = self.raw_catalog["alert_receivers"][0]
        receiver["routes"][0]["labels"]["alert_service"] = "renamed-orders"
        self.save_catalog(self.raw_catalog)
        detail = self.get(path, "prod-intake").json()
        match = detail["assignment_review"]["rule_match"]
        self.assertEqual(match["service"]["id"], self.prod_id)
        self.assertIsNone(self.get(path, "intake").json()["assignment_review"]["rule_match"])
        readiness = f"/intake-readiness?service={self.prod_id}"
        intake = self.get(readiness, "prod-intake").json()["delivery"]["receivers"][0]
        self.assertEqual(intake["delivery_review"]["pending"][0]["current_status"], "matched")

        def confirm(revision, user="prod-intake"):
            return self.client.post("/api/team" + path + "/assign", headers={"Authorization": "Bearer " + user},
                                    json={"service": self.prod_id, "route_revision": revision})

        self.assertEqual(confirm(match["revision"], "intake").status_code, 403)
        receiver["routes"][0]["labels"]["alert_service"] = "changed-again"
        self.save_catalog(self.raw_catalog)
        self.assertEqual(confirm(match["revision"]).status_code, 409)
        receiver["routes"][0]["labels"]["alert_service"] = "renamed-orders"
        self.save_catalog(self.raw_catalog)
        assigned = confirm(match["revision"])
        self.assertEqual(assigned.status_code, 200, assigned.text)
        self.assertEqual(assigned.json()["id"], pending["id"])
        self.assertEqual(assigned.json()["state"], "queued")
        self.assertEqual(self.post_alert(labels).json()["duplicate"], 1)
        self.assertEqual([row["id"] for row in self.events()], [pending["id"]])
        intake = self.get(readiness, "prod-intake").json()["delivery"]["receivers"][0]
        self.assertIsNone(intake["last_live_at"])
        action, = [row for row in self.get(path).json()["audit"] if row["action"] == "alert_rule_assigned"]
        self.assertEqual(action["details"]["service"], self.prod_id)

    def test_pending_alert_replay_recaptures_new_route_labels_for_native_and_mapped_receivers(self):
        receiver = self.raw_catalog["alert_receivers"][0]
        route = receiver["routes"][0]
        submit = "/api/team/receivers/grafana/webhook"
        auth = {"Authorization": "Bearer webhook-key"}
        reviewer = {"Authorization": "Bearer prod-intake"}

        for mapped in (False, True):
            with self.subTest(mapped=mapped):
                receiver["mapping"] = {} if mapped else None
                route["labels"] = {"alert_service": "orders", "env": "prod"}
                self.save_catalog(self.raw_catalog)
                identifier = "same-fingerprint-" + str(mapped)
                labels = {"alertname": "checkout-502", "alert_service": "new-orders", "env": "prod", "route_name": "east"}

                def send(labels, status="firing"):
                    if mapped:
                        return self.client.post(submit, headers=auth, json={"event_id": identifier, "started_at": iso(self.started),
                                             "status": status, "labels": labels})
                    return self.post_alert(labels, fingerprint=identifier, status=status)

                self.assertEqual(send(labels).json()["pending"], 1)
                pending, = self.get("/events/unassigned", "prod-intake").json()["items"]
                path = f"/events/{pending['id']}"
                route["labels"] = {"alert_service": "new-orders", "env": "prod", "route_name": "east"}
                self.save_catalog(self.raw_catalog)
                before = self.get(path, "prod-intake").json()["assignment_review"]
                self.assertEqual(before["routing_status"], "saved_labels_incomplete")
                self.assertEqual(send({**labels, "env": "dev"}).json()["reasons"], {"identity_conflict": 1})
                self.assertEqual(self.get(path, "prod-intake").json()["assignment_review"], before)
                self.assertEqual(send(labels).json()["duplicate"], 1)
                self.assertEqual(send(labels).json()["duplicate"], 1)

                current = self.get(path, "prod-intake").json()
                self.assertEqual((current["id"], current["created"], current["state"]),
                                 (pending["id"], pending["created"], "pending"))
                self.assertEqual(current["alert_firing_count"], 3)
                self.assertEqual(sum(row["action"] == "alert_routing_labels_refreshed" for row in current["audit"]), 1)
                matched = current["assignment_review"]["rule_match"]
                self.assertEqual(matched["service"]["id"], self.prod_id)
                self.assertEqual(self.client.post("/api/team" + path + "/assign", headers=reviewer,
                    json={"service": self.prod_id, "route_revision": matched["revision"]}).status_code, 200)
                self.assertEqual(send(labels, status="resolved").json()["resolved"], 1)
                self.assertEqual(self.get(path).json()["alert_status"], "resolved")
                readiness = self.get(f"/intake-readiness?service={self.prod_id}", "prod-intake").json()
                self.assertIsNone(readiness["delivery"]["receivers"][0]["last_live_at"])

    def test_new_instance_joins_a_pending_alert_after_rule_assignment_without_requiring_a_replay(self):
        labels = {"alert_service": "renamed-orders", "env": "prod", "instance": "api-a", "severity": "warning"}
        self.assertEqual(self.post_alert(labels).json()["pending"], 1)
        pending, = self.events("intake")
        self.assertNotIn("pending_group_signature", pending)
        path = f"/events/{pending['id']}"
        self.raw_catalog["alert_receivers"][0]["routes"][0]["labels"]["alert_service"] = "renamed-orders"
        self.save_catalog(self.raw_catalog)
        match = self.get(path, "prod-intake").json()["assignment_review"]["rule_match"]
        assigned = self.client.post("/api/team" + path + "/assign", headers={"Authorization": "Bearer prod-intake"},
                                    json={"service": self.prod_id, "route_revision": match["revision"]})
        self.assertEqual(assigned.status_code, 200, assigned.text)

        second = {**labels, "instance": "api-b"}
        self.assertEqual(self.post_alert(second, fingerprint="second").json()["grouped"], 1)
        self.assertEqual(self.post_alert(labels).json()["duplicate"], 1)
        self.assertEqual([row["id"] for row in self.events()], [pending["id"]])
        self.assertEqual(self.post_alert(labels, status="resolved").json()["resolved"], 1)
        detail = self.get(path).json()
        instances = {row["name"]: row["active"] for row in detail["alert_instance_activity"]}
        self.assertEqual(instances, {"api-a": False, "api-b": True})
        self.assertEqual(detail["alert_status"], "firing")
        self.assertEqual(self.post_alert(second, fingerprint="second", status="resolved").json()["resolved"], 1)
        self.assertEqual(self.get(path).json()["alert_status"], "resolved")
        self.assertEqual(self.get(path).json()["state"], "complete")
        self.assertEqual(self.get(path, "dev").status_code, 404)
        self.assertNotIn(identifier, [event["id"] for event in self.get("/events/unassigned", "intake").json()["items"]])
        conflict = self.post_alert({**labels, "env": "dev"}, status="resolved")
        self.assertEqual(conflict.json()["reasons"], {"resolution_conflict": 1})
        self.assertEqual(self.get(path).json()["alert_status"], "firing")
        self.assertEqual(self.post_alert(labels, status="resolved").json()["resolved"], 1)
        detail = self.get(path).json()
        self.assertEqual(detail["alert_status"], "resolved")
        self.assertEqual(detail["assignment"]["by"], "lead@example")
        self.assertEqual(detail["evidence_requested_at"], requested)
        self.assertGreaterEqual(detail["first_evidence_at"], requested)
        self.assertIn("alert_assigned", [item["action"] for item in detail["audit"]])

    def test_assignment_never_overrides_conflicting_labels_and_resolved_alert_does_not_dispatch(self):
        bad = {"alert_service": "orders", "env": "prod", "environment": "dev"}
        self.post_alert(bad, fingerprint="conflict")
        conflicting_id = self.events("prod-intake")[0]["id"]
        self.assertEqual(self.get(f"/events/{conflicting_id}", "prod-intake").json()["assignment_review"]["targets"], [])
        self.assertEqual(self.assign(conflicting_id, self.prod_id).status_code, 403)
        self.post_alert({"alert_service": "orders"}, fingerprint="missing", status="resolved")
        identifier = self.events("prod-intake")[0]["id"]
        detail = self.get(f"/events/{identifier}", "prod-intake").json()
        self.assertEqual(detail["binding_status"], "scope_missing")
        self.assertEqual(detail["assignment_review"]["scope_labels"], {})
        assigned = self.assign(identifier, self.prod_id)
        self.assertEqual(assigned.status_code, 200, assigned.text)
        self.assertEqual(assigned.json()["state"], "pending")
        self.assertIsNone(self.desk.claim())
        self.assertEqual(self.action(identifier, "resume").status_code, 200)
        self.assertTrue(self.run_next())

    def test_queued_manual_assignment_is_rechecked_before_the_first_monitoring_read(self):
        self.post_alert({"alert_service": "new-route", "env": "prod"})
        identifier = self.events("prod-intake")[0]["id"]
        self.assertEqual(self.assign(identifier, self.prod_id).status_code, 200)
        self.raw_catalog["alert_receivers"][0]["routes"][0]["labels"]["alert_service"] = "renamed"
        self.save_catalog(self.raw_catalog)
        with patch("triage.pilot_session.LivePrometheus") as client:
            self.desk.execute(*self.desk.claim())
            client.assert_not_called()
        detail = self.get(f"/events/{identifier}").json()
        self.assertEqual(detail["state"], "failed")
        self.assertIn("配置已变化", detail["message"])

    def test_unassigned_pages_do_not_hide_older_rows_or_change_when_cursor_row_is_assigned(self):
        for index in range(6):
            self.post_alert({"alert_service": "new-route", "env": "prod"}, fingerprint=f"pending-{index}")
        first = self.get("/events/unassigned?limit=2", "prod-intake").json()
        self.assertEqual(first["total"], 6)
        seen = [row["id"] for row in first["items"]]
        self.assertEqual(first["next"], seen[-1])
        self.assertEqual(self.assign(first["next"], self.prod_id).status_code, 200)
        cursor = first["next"]
        while cursor:
            page = self.get(f"/events/unassigned?limit=2&before={cursor}", "prod-intake").json()
            self.assertEqual(page["total"], 5)
            seen.extend(row["id"] for row in page["items"])
            cursor = page["next"]
        self.assertEqual(len(set(seen)), 6)
        self.assertEqual(self.get("/events/unassigned", "dev").json(), {"items": [], "total": 0, "next": None})
        self.assertEqual(self.get(f"/events/unassigned?before={seen[0]}", "dev").status_code, 404)

    def test_receiver_rejection_uses_safe_reason_without_replacing_last_receipt(self):
        self.post_alert({"alert_service": "orders", "env": "prod"})
        path = "/api/team/receivers/grafana/webhook"
        before = self.get("/receivers", "intake").json()[0]
        self.assertIsNone(before["rejection"])
        self.assertEqual(self.client.post(path, headers={"Authorization": "Bearer wrong"}, json={}).status_code, 401)
        self.assertIsNone(self.get("/receivers", "intake").json()[0]["rejection"])
        self.assertEqual(self.client.post(path, headers={"Authorization": "Bearer webhook-key"},
                                          content="secret-not-stored").status_code, 422)
        reviewed = self.get("/receivers", "intake").json()[0]
        self.assertEqual(reviewed["receipt"], before["receipt"])
        self.assertEqual(reviewed["rejection"]["reason"], "invalid_json")
        self.assertNotIn("secret-not-stored", json.dumps(reviewed))
        self.assertEqual(self.get("/receivers", "prod").json(), [])

    def test_new_instance_marks_prior_investigation_and_can_open_latest_window(self):
        labels = {"alert_service": "orders", "env": "prod"}
        self.assertEqual(self.post_alert({**labels, "instance": "api-a"}, "instance-a").status_code, 200)
        event, = self.events()
        path = f"/events/{event['id']}"
        self.run_next()
        original = self.get(path).json()
        self.assertFalse(original["investigation_outdated"])
        self.assertTrue(original["investigation"]["evidence"])
        self.assertEqual(self.action(event["id"], "note", note="已处置原实例", changed_at=iso(time() - 120)).status_code, 200)
        self.assertEqual(self.action(event["id"], "verify").status_code, 200)
        self.run_next()
        self.assertEqual(self.get(path).json()["recovery_status"], "recovered")

        joined = self.post_alert({**labels, "instance": "api-b"}, "instance-b").json()
        self.assertEqual(joined["grouped"], 1)
        self.assertEqual(len(self.events()), 1)
        expanded = self.get(path).json()
        self.assertTrue(expanded["investigation_outdated"])
        samples = prometheus_payload(self.store).decode("utf-8")
        self.assertIn(f'triage_live_recovery_verdict{{backend_instance="job 汇总",target_job="{self.prod_id}",'
                      'verdict="待核实"} 1.0', samples)
        self.assertFalse(any(line.startswith("triage_live_recovery_value{") and f'target_job="{self.prod_id}"' in line
                             for line in samples.splitlines()))
        self.assertEqual(expanded["alert_latest_joined_instance"], "api-b")
        self.assertEqual(expanded["investigation"], original["investigation"])
        self.assertEqual(expanded["recovery_status"], "insufficient")
        for action in ("verify", "retry_verification", "close"):
            blocked = self.action(event["id"], action)
            self.assertEqual(blocked.status_code, 409)
            self.assertIn("调查最新告警窗口", blocked.json()["detail"])

        moved = self.action(event["id"], "latest_alert_window")
        self.assertEqual(moved.status_code, 200, moved.text)
        self.assertEqual(moved.json()["anchor"], original["anchor"])
        archive_path = path + "/history/" + moved.json()["history"][-1]["attempt_id"]
        self.assertEqual(self.get(archive_path).json()["investigation"], original["investigation"])
        self.run_next()
        latest = self.get(path).json()
        self.assertFalse(latest["investigation_outdated"])
        self.assertNotEqual(latest["result_id"], original["result_id"])
        self.assertIsNone(latest["verification"])

        duplicate = self.post_alert({**labels, "instance": "api-b"}, "instance-b").json()
        self.assertEqual(duplicate["duplicate"], 1)
        self.assertFalse(self.get(path).json()["investigation_outdated"])

    def test_queued_first_investigation_covers_an_instance_that_triggered_earlier(self):
        labels = {"alert_service": "orders", "env": "prod"}
        first_received = self.started
        self.post_alert({**labels, "instance": "api-a"}, "instance-a")
        event, = self.events()
        path = f"/events/{event['id']}"
        original = self.get(path).json()
        self.started -= 45
        self.assertLess(self.started, original["anchor"] - 60)
        joined = self.post_alert({**labels, "instance": "api-b"}, "instance-b").json()
        self.assertEqual(joined["grouped"], 1)

        self.assertTrue(self.run_next())
        detail = self.get(path).json()
        investigation = detail["investigation"]
        self.assertEqual(detail["state"], "complete")
        self.assertFalse(detail["investigation_outdated"])
        self.assertLessEqual(investigation["anchor"] - investigation["window_seconds"], self.started + 0.001)
        self.assertGreaterEqual(investigation["anchor"], first_received)
        self.assertEqual(detail["history"], [])

    def test_new_instance_pauses_running_investigation_and_preserves_completed_batch(self):
        labels = {"alert_service": "orders", "env": "prod"}
        self.post_alert({**labels, "instance": "api-a"}, "instance-a")
        event, = self.events()
        path = f"/events/{event['id']}"
        joined = False

        def join_during_read(request):
            nonlocal joined
            if not joined and "count_over_time(up" in request.url.params["query"]:
                joined = True
                receipt = self.post_alert({**labels, "instance": "api-b"}, "instance-b").json()
                self.assertEqual(receipt["grouped"], 1)

        self.run_next(join_during_read)
        self.assertTrue(joined)
        paused = self.get(path).json()
        self.assertEqual(paused["state"], "paused")
        self.assertEqual(paused["task_issue"]["reason"], "alert_window_changed")
        self.assertTrue(paused["resume_requires_latest_window"])
        self.assertTrue(paused["draft_evidence"])
        self.assertEqual({row["round"] for row in paused["events"] if row["operation"] == "read_ops_signal"}, {1})
        self.assertEqual(self.action(event["id"], "resume").status_code, 409)
        renewed = self.action(event["id"], "latest_alert_window")
        self.assertEqual(renewed.status_code, 200, renewed.text)
        archived = renewed.json()["history"][-1]["attempt_id"]
        self.assertEqual(self.get(path + "/history/" + archived).json()["draft_evidence"], paused["draft_evidence"])
        self.run_next()
        detail = self.get(path).json()
        self.assertEqual(detail["state"], "complete")
        self.assertFalse(detail["investigation_outdated"])

    def test_new_instance_stops_verification_at_next_query_and_archives_partial_readings(self):
        labels = {"alert_service": "orders", "env": "prod"}
        self.post_alert({**labels, "instance": "api-a"}, "instance-a")
        event, = self.events()
        path = f"/events/{event['id']}"
        self.run_next()
        self.assertEqual(self.action(event["id"], "note", note="已处置", changed_at=iso(time() - 120)).status_code, 200)
        self.assertEqual(self.action(event["id"], "verify").status_code, 200)

        def join_during_read(_request):
            receipt = self.post_alert({**labels, "instance": "api-b"}, "instance-b").json()
            self.assertEqual(receipt["grouped"], 1)

        self.assertEqual(len(self.run_next(join_during_read)), 1)
        paused = self.get(path).json()
        self.assertEqual((paused["state"], paused["resume_work"]), ("paused", "verify"))
        self.assertTrue(paused["verification_window_outdated"])
        self.assertEqual(len(paused["verification_progress"]["samples"]), 1)
        self.assertEqual(self.action(event["id"], "resume").status_code, 409)
        moved = self.action(event["id"], "latest_alert_window")
        self.assertEqual(moved.status_code, 200, moved.text)
        snapshot = moved.json()["history"][-1]
        self.assertEqual(snapshot["verification_sample_count"], 1)
        archived = self.get(path + "/history/" + snapshot["attempt_id"]).json()
        self.assertEqual(archived["verification_progress"], paused["verification_progress"])
        self.assertIsNone(self.get(path).json()["verification_progress"])

    def test_alert_arriving_at_verification_commit_keeps_readings_without_publishing_recovery(self):
        labels = {"alert_service": "orders", "env": "prod"}
        self.post_alert({**labels, "instance": "api-a"}, "instance-a")
        event, = self.events()
        path = f"/events/{event['id']}"
        self.run_next()
        self.assertEqual(self.action(event["id"], "note", note="已处置", changed_at=iso(time() - 120)).status_code, 200)
        self.assertEqual(self.action(event["id"], "verify").status_code, 200)
        original_save = self.store.save_run

        def join_before_save(run_id, case_id, result, *, guard=None):
            self.assertEqual(result["recovery_status"], "recovered")
            self.assertEqual(self.post_alert({**labels, "instance": "api-b"}, "instance-b").json()["grouped"], 1)
            return original_save(run_id, case_id, result, guard=guard)

        with patch.object(self.store, "save_run", side_effect=join_before_save) as attempted:
            self.run_next()
        attempted.assert_called_once()
        self.assertIsNone(self.store.get_run(attempted.call_args.args[0]))
        stopped = self.get(path).json()
        self.assertEqual(stopped["state"], "paused")
        self.assertEqual(stopped["task_issue"]["reason"], "alert_window_changed")
        self.assertIsNone(stopped.get("verification"))
        self.assertEqual(len(stopped["verification_progress"]["samples"]), stopped["verification_progress"]["total"])

    def test_alertmanager_group_preserves_per_alert_resolution_and_uses_same_review_queue(self):
        receiver = dict(self.raw_catalog["alert_receivers"][0], id="am", provider="alertmanager")
        self.raw_catalog["alert_receivers"].append(receiver)
        self.save_catalog(self.raw_catalog)
        received = self.started + 150
        response = self.client.post("/api/team/receivers/am/webhook", headers={"Authorization": "Bearer webhook-key"},
                                    json={"status": "firing", "alerts": [
                                        {"status": "resolved", "fingerprint": "one", "startsAt": iso(self.started),
                                         "endsAt": iso(received), "labels": {"alertname": "earlier", "env": "prod"}},
                                        {"status": "firing", "fingerprint": "two", "startsAt": iso(self.started),
                                         "labels": {"alertname": "current", "alert_service": "orders", "env": "prod"}},
                                    ]})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((response.json()["matched"], response.json()["pending"]), (1, 1))
        item, = self.get("/events/unassigned", "prod-intake").json()["items"]
        self.assertEqual(item["receiver"], "am")
        self.assertEqual(item["alert_status"], "resolved")
        self.assertAlmostEqual(item["alert_resolved_at"], received, delta=1e-6)
        assigned = self.assign(item["id"], self.prod_id).json()
        self.assertEqual(assigned["state"], "pending")
        self.assertEqual(self.desk.claim()[0]["title"], "current")

    def test_instance_activity_tracks_platform_resolution_and_a_later_occurrence(self):
        path = "/api/team/receivers/grafana/webhook"
        headers = {"Authorization": "Bearer webhook-key"}

        def send(instance, fingerprint, *, start=0, end=None):
            phase = "resolved" if end is not None else "firing"
            alert = {"status": phase, "fingerprint": fingerprint, "startsAt": iso(self.started + start),
                     "labels": {"alertname": "Order upstream", "alert_service": "orders", "env": "prod", "instance": instance}}
            if end is not None:
                alert["endsAt"] = iso(self.started + end)
            response = self.client.post(path, headers=headers, json={"status": phase, "alerts": [alert]})
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        self.assertEqual(send("api-a", "a-first")["matched"], 1)
        self.assertEqual(send("api-b", "b-first", start=40)["grouped"], 1)
        incident, = self.events()
        detail_path = f"/events/{incident['id']}"

        def last_live():
            readiness = self.get(f"/intake-readiness?service={self.prod_id}", "prod-intake").json()
            return readiness["delivery"]["receivers"][0]["last_live_at"]

        original_delivery = last_live()
        send("api-a", "a-first", end=20)
        with patch("triage.team_desk.time", return_value=original_delivery + 1):
            repeated = send("api-a", "a-first", end=20)
            late = send("api-a", "a-first")
        self.assertEqual((repeated["duplicate"], repeated["resolved"]), (1, 0))
        self.assertEqual(repeated["reasons"], {"duplicate_resolved": 1})
        self.assertEqual(late["duplicate"], 1)
        self.assertEqual(late["reasons"], {"firing_after_resolution": 1})
        self.assertEqual(last_live(), original_delivery)
        partial = self.get(detail_path).json()
        instances = {row["name"]: row for row in partial["alert_instance_activity"]}
        self.assertEqual(list(instances), ["api-b", "api-a"])
        self.assertTrue(instances["api-b"]["active"])
        self.assertFalse(instances["api-a"]["active"])
        self.assertEqual(instances["api-a"]["firing_count"], 2)
        self.assertAlmostEqual(instances["api-a"]["last_resolved_at"], self.started + 20, delta=1e-6)
        self.assertEqual(sum(row["action"] == "alert_member_resolved" for row in partial["audit"]), 1)

        with patch("triage.team_desk.time", return_value=original_delivery + 2):
            self.assertEqual(send("api-b", "b-first", start=40)["duplicate"], 1)
        self.assertEqual(last_live(), original_delivery + 2)

        self.run_next()
        original = self.get(detail_path).json()
        self.assertEqual(original["state"], "complete")
        self.assertFalse(original["investigation_outdated"])
        self.assertEqual(send("api-a", "a-second", start=25)["grouped"], 1)
        current = self.get(detail_path).json()
        relapsed = next(row for row in current["alert_instance_activity"] if row["name"] == "api-a")
        self.assertTrue(relapsed["active"])
        self.assertAlmostEqual(relapsed["last_started_at"], self.started + 25, delta=1e-6)
        self.assertAlmostEqual(relapsed["last_resolved_at"], self.started + 20, delta=1e-6)
        self.assertTrue(current["investigation_outdated"])
        self.assertEqual(current["alert_latest_joined_instance"], "api-b")
        change = current["alert_window_change"]
        self.assertEqual((change["kind"], change["instance"]), ("instance_retriggered", "api-a"))
        self.assertAlmostEqual(change["started_at"], self.started + 25, delta=1e-6)
        denied = self.action(incident["id"], "verify")
        self.assertEqual(denied.status_code, 409)
        self.assertIn("最新告警窗口", denied.json()["detail"])
        queued = self.action(incident["id"], "latest_alert_window")
        self.assertEqual(queued.status_code, 200, queued.text)
        refreshed = self.get(detail_path).json()
        audit = next(entry["details"] for entry in reversed(refreshed["audit"]) if entry["action"] == "latest_alert_window")
        self.assertEqual(audit["alert"], change)
        self.assertEqual(refreshed["history"][-1]["result_id"], original["result_id"])
        self.assertNotIn("alert_window_change", self.get(detail_path + "/history/" + refreshed["history"][-1]["attempt_id"]).json())
        self.run_next()
        send("api-b", "b-first", start=40, end=45)
        send("api-a", "a-second", start=25, end=50)

        final = self.get(detail_path).json()
        self.assertEqual(final["alert_status"], "resolved")
        self.assertIsNone(final.get("recovery_status"))
        self.assertTrue(all(not row["active"] for row in final["alert_instance_activity"]))
        last = final["audit"][-1]
        self.assertEqual((last["action"], last["details"]["instance"]), ("alert_resolved", "api-a"))
        self.assertAlmostEqual(last["details"]["resolved_at"], self.started + 50, delta=1e-6)
        self.assertEqual(self.get(detail_path, "dev").status_code, 404)

    def test_new_instance_can_join_an_event_saved_with_the_previous_group_key(self):
        labels = {"alertname": "failed probe", "alert_service": "orders", "env": "prod", "severity": "warning"}
        self.post_alert({**labels, "instance": "api-a"}, "legacy")
        incident, = self.events()
        catalog = load_catalog()
        receiver = catalog.alert_receivers[0]
        scope = catalog.services[0]
        legacy_identity = [receiver.id, delivery_revision(receiver), scope.id, scope.revision(), labels]
        legacy_key = sha256(json.dumps(legacy_identity, sort_keys=True).encode()).hexdigest()
        with self.store.write() as db:
            db.execute("UPDATE team_alert_member SET group_key=? WHERE event=?", (legacy_key, incident["id"]))
        similar = self.post_alert({**labels, "instance": "api-b", "severity": "critical"}, "different").json()
        self.assertEqual(similar["grouped"], 0)
        joined = self.post_alert({**labels, "instance": "api-b"}, "same").json()
        self.assertEqual(joined["grouped"], 1)
        detail = self.get(f"/events/{incident['id']}").json()
        self.assertEqual({row["name"] for row in detail["alert_instance_activity"]}, {"api-a", "api-b"})

    def test_resolved_first_or_late_replay_keeps_stable_occurrences(self):
        labels = {"alert_service": "orders", "env": "prod"}
        old_start = self.started
        self.assertEqual(self.post_alert(labels, status="resolved").json()["matched"], 1)
        earlier, = self.events()
        self.assertEqual((earlier["state"], earlier["alert_status"]), ("pending", "resolved"))
        with self.store.write() as db:
            db.execute("UPDATE team_event SET data=json_remove(data,'$.label_signature') WHERE id=?", (earlier["id"],))
        self.assertEqual(self.post_alert(labels).json()["duplicate"], 1)
        self.assertIsNone(self.desk.claim())
        self.started += 120
        self.assertEqual(self.post_alert(labels).json()["matched"], 1)
        later = next(item for item in self.events() if item["id"] != earlier["id"])
        self.started = old_start
        self.assertEqual(self.post_alert(labels, status="resolved").json()["resolved"], 1)
        self.assertEqual(self.get(f"/events/{later['id']}").json()["alert_status"], "firing")
        self.assertEqual(self.desk.claim()[0]["id"], later["id"])

    def test_latest_active_alert_uses_trigger_time_even_when_an_older_alert_is_replayed(self):
        labels = {"alert_service": "orders", "env": "prod"}
        earlier_start = self.started
        later_start = earlier_start + 120
        self.started = later_start
        self.assertEqual(self.post_alert(labels, fingerprint="recurring").json()["matched"], 1)
        newer, = self.events()

        self.started = earlier_start
        self.assertEqual(self.post_alert(labels, fingerprint="recurring").json()["matched"], 1)
        older = next(event for event in self.events() if event["id"] != newer["id"])
        self.assertEqual(self.post_alert(labels, fingerprint="recurring").json()["duplicate"], 1)

        def delivery():
            return self.get(f"/intake-readiness?service={self.prod_id}", "prod-intake").json()["delivery"]["receivers"][0]

        current = delivery()
        self.assertEqual(current["latest_event"], older["id"])
        self.assertEqual(current["latest_active_event"]["id"], newer["id"])
        self.assertAlmostEqual(current["latest_active_event"]["started_at"], later_start, delta=1e-6)

        self.started = later_start
        self.assertEqual(self.post_alert(labels, fingerprint="recurring", status="resolved").json()["resolved"], 1)
        self.assertEqual(delivery()["latest_active_event"]["id"], older["id"])
        self.started = earlier_start
        self.assertEqual(self.post_alert(labels, fingerprint="recurring", status="resolved").json()["resolved"], 1)
        self.assertEqual(self.post_alert(labels, fingerprint="recurring").json()["duplicate"], 1)
        self.assertIsNone(delivery()["latest_active_event"])
        self.assertEqual(len(self.events()), 2)

    def test_latest_active_alert_tracks_the_newest_still_firing_instance_in_a_group(self):
        labels = {"alert_service": "orders", "env": "prod"}
        first_trigger = self.started
        self.post_alert({**labels, "instance": "api-a"}, fingerprint="a")
        event, = self.events()
        self.started += 20
        joined = self.post_alert({**labels, "instance": "api-b"}, fingerprint="b").json()
        self.assertEqual(joined["grouped"], 1)
        path = f"/intake-readiness?service={self.prod_id}"
        current = self.get(path, "prod-intake").json()["delivery"]["receivers"][0]["latest_active_event"]
        self.assertEqual(current["id"], event["id"])
        self.assertAlmostEqual(current["started_at"], self.started, delta=1e-6)

        self.post_alert({**labels, "instance": "api-b"}, fingerprint="b", status="resolved")
        current = self.get(path, "prod-intake").json()["delivery"]["receivers"][0]["latest_active_event"]
        self.assertEqual(current["id"], event["id"])
        self.assertAlmostEqual(current["started_at"], first_trigger, delta=1e-6)

    def test_fingerprint_collision_and_catalog_change_preserve_original_scope(self):
        labels = {"alert_service": "orders", "env": "prod", "instance": "api-1"}
        self.assertEqual(self.post_alert(labels).json()["matched"], 1)
        event, = self.events()
        self.assertNotIn("label_signature", event)
        self.assertEqual(self.post_alert({**labels, "instance": "api-2"}).json()["reasons"], {"identity_conflict": 1})
        self.assertEqual(self.post_alert({**labels, "env": "dev"}, status="resolved").json()["reasons"],
                         {"resolution_conflict": 1})
        self.raw_catalog["alert_receivers"][0]["routes"][0]["labels"]["alert_service"] = "renamed"
        self.save_catalog(self.raw_catalog)
        self.assertEqual(self.post_alert(labels, status="resolved").json()["resolved"], 1)
        final, = self.events()
        self.assertEqual((final["id"], final["scope"], final["alert_status"]), (event["id"], self.prod_id, "resolved"))
        self.assertEqual(self.events("dev"), [])

    def test_source_truncation_survives_later_successful_receipts(self):
        self.raw_catalog["alert_receivers"].append(dict(self.raw_catalog["alert_receivers"][0],
                                                       id="am", provider="alertmanager"))
        self.save_catalog(self.raw_catalog)
        for identifier, provider in (("grafana", "grafana"), ("am", "alertmanager")):
            root = f"/api/team/receivers/{identifier}"
            data = {"status": "firing", "truncatedAlerts": 4, "alerts": [{"fingerprint": "truck",
                    "startsAt": iso(self.started), "labels": {"alert_service": "orders", "env": "prod"}}]}
            preview = self.client.post(root + "/preview", headers={"Authorization": "Bearer prod-intake"},
                                       json={"envelope": json.dumps(data)})
            self.assertEqual(preview.json()["truncated"], 4)
            headers = {"Authorization": "Bearer webhook-key"}
            response = self.client.post(root + "/webhook", headers=headers, json=data)
            self.assertEqual((response.json()["matched"], response.json()["truncated"]), (1, 4))
            last = response.json()["last_truncation"]
            self.assertEqual(last["omitted"], 4)
            invalid = self.client.post(root + "/webhook", headers=headers, json={**data, "truncatedAlerts": True})
            self.assertEqual(invalid.status_code, 422)
            clean = self.client.post(root + "/webhook", headers=headers, json={**data, "truncatedAlerts": 0}).json()
            self.assertEqual((clean["duplicate"], clean["last_truncation"]), (1, last))
            persisted = next(row for row in self.get("/receivers", "intake").json() if row["id"] == identifier)["receipt"]
            self.assertEqual(persisted["last_truncation"], last)
            line = f'opsdesk_alert_notifications_total{{outcome="source_truncated",provider="{provider}"}} '
            self.assertIn(line, prometheus_payload(self.store).decode())
        self.assertEqual(len(self.events()), 2)

    def test_preview_and_live_intake_share_scope_rules_without_exposing_other_services(self):
        path = "/api/team/receivers/grafana/preview"
        labels = {"alert_service": "orders", "env": "prod"}
        originals = [labels, {**labels, "environment": "dev"}, {"alert_service": "orders"},
                     {**labels, "opsdesk_test": "true"}, {**labels, "cluster": "west"}, {**labels, "env": "staging"}]
        envelope = {"status": "firing", "alerts": [{"labels": label, "startsAt": iso(self.started)}
                                                     for label in originals]}
        payload = {"envelope": json.dumps(envelope)}
        response = self.client.post(path, headers={"Authorization": "Bearer prod"}, json=payload)
        self.assertEqual(response.status_code, 404)
        response = self.client.post(path, headers={"Authorization": "Bearer intake"}, json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        rows = response.json()["alerts"]
        self.assertEqual([row["status"] for row in rows],
                         ["matched", "scope_conflict", "scope_missing", "test", "scope_conflict", "scope_conflict"])
        self.assertTrue(rows[0]["would_queue"])
        self.assertIsNone(rows[0]["service"])
        preview = self.client.post(path, headers={"Authorization": "Bearer prod-intake"}, json=payload)
        self.assertEqual(preview.json()["alerts"][0]["service"]["id"], self.prod_id)
        self.assertEqual(self.events("intake"), [])
        self.assertIsNone(self.get("/receivers", "intake").json()[0]["receipt"])
        self.assertEqual(self.post_alert(labels).json()["matched"], 1)
        self.assertEqual(self.post_alert({**labels, "environment": "dev"}, status="resolved").json()["invalid"], 1)
        self.assertEqual(self.events()[0]["alert_status"], "firing")
        self.assertEqual(self.post_alert(originals[1], fingerprint="conflicting").json()["pending"], 1)
        self.assertEqual(self.events("intake")[0]["binding_status"], rows[1]["status"])

    def test_configured_cluster_required_and_recorded_routing_rate(self):
        receiver = self.raw_catalog["alert_receivers"][0]
        receiver["scope_labels"] = {"environment": "env", "cluster": "k8s_cluster"}
        for route in receiver["routes"]:
            route["labels"]["k8s_cluster"] = "east"
        self.save_catalog(self.raw_catalog)
        labels = {"alert_service": "orders", "env": "prod"}
        self.assertEqual(self.post_alert(labels).json()["pending"], 1)
        self.assertEqual(self.events("intake")[0]["binding_status"], "scope_missing")
        cases = [{"id": str(index), "origin": "fixture", "receiver": "grafana", "expected_scope": self.prod_id,
                  "envelope": {"status": "firing", "alerts": [
                      {"fingerprint": str(index), "startsAt": iso(self.started), "labels": {**labels, "k8s_cluster": "east"}}
                  ]}} for index in range(100)]
        catalog = load_catalog()
        report = evaluate_routing(RoutingDataset(cases=cases), catalog)
        self.assertEqual(report["status"], "insufficient_samples")
        for case in cases:
            case["origin"] = "recorded"
        report = evaluate_routing(RoutingDataset(cases=cases), catalog)
        self.assertEqual(report["status"], "passed")
        cases[0]["expected_scope"] = self.dev_id
        report = evaluate_routing(RoutingDataset(cases=cases), catalog)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["cross_environment_misroutes"], ["0"])

    def test_team_coverage_uses_service_credentials_and_distinguishes_probe_states(self):
        url = "/api/team/coverage"
        headers = {"Authorization": "Bearer prod"}
        target = {"service": self.prod_id}
        with patch("triage.pilot_session.LivePrometheus") as live:
            self.assertEqual(self.client.post(url, headers={"Authorization": "Bearer dev"}, json=target).status_code, 404)
            self.assertEqual(self.client.post(url, headers=headers, json={**target, "labels": {"job": "other"}}).status_code, 422)
            live.assert_not_called()

        for status in ("low_samples", "missing", "denied"):
            with self.subTest(status=status):
                requests = []

                def respond(request):
                    requests.append(request)
                    query = request.url.params["query"]
                    if status == "denied":
                        return httpx.Response(403)
                    rows = [] if status == "missing" and "avg_over_time" in query else [
                        {"value": [1, "2" if "count_over_time" in query else "100"]}
                    ]
                    return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector", "result": rows}})

                def create(*args, **kwargs):
                    live = LivePrometheus(*args, **kwargs)
                    live.http.close()
                    live.http = httpx.Client(transport=httpx.MockTransport(respond))
                    return live

                with patch("triage.pilot_session.LivePrometheus", side_effect=create):
                    response = self.client.post(url, headers=headers, json=target)
                self.assertEqual(response.status_code, 200, response.text)
                result = response.json()
                if status == "denied":
                    self.assertEqual(result["signal"]["state"], status)
                    self.assertEqual(result["metrics"], [])
                else:
                    self.assertEqual(result["metrics"][0]["state"], status)
                self.assertTrue(requests)
                for request in requests:
                    self.assertEqual(request.headers["Authorization"], "Bearer prom-key")
                    self.assertEqual(request.headers["X-Scope-OrgID"], "prod-tenant")
                    self.assertIn('job="real-orders"', request.url.params["query"])
                    self.assertIn('environment="prod"', request.url.params["query"])
        self.assertEqual(self.events(), [])
        with closing(self.store.connect()) as db:
            self.assertEqual(db.execute("SELECT DISTINCT scope FROM tool_audit").fetchall(), [(self.prod_id,)])

    def test_intake_retry_uses_only_the_selected_failed_metric_and_saved_windows(self):
        scope = self.raw_catalog["services"][0]
        scope["recovery"] += [{"probe": key, "sample_probe": "http_samples", "max_value": 1, "min_samples": 5}
                              for key in ("http_502", "http_503")]
        self.save_catalog(self.raw_catalog)
        requests = []
        fixed = False

        def respond(request):
            requests.append(request)
            query = request.url.params["query"]
            if not fixed and '"502"' in query:
                return httpx.Response(403)
            if "http_requests_total" in query:
                value = "2" if not fixed and '"503"' not in query else "50"
            else:
                value = "20" if "count_over_time(up" in query and not query.startswith("count(") else "1"
            return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector",
                                  "result": [{"metric": {}, "value": [1, value]}]}})

        def create(*args, **kwargs):
            reader = LivePrometheus(*args, **kwargs)
            reader.http.close()
            reader.http = httpx.Client(transport=httpx.MockTransport(respond))
            return reader

        def check(user="prod", **options):
            return self.client.post("/api/team/coverage", headers={"Authorization": "Bearer " + user},
                                    json={"service": self.prod_id, "onboarding": True, **options})

        with patch("triage.pilot_session.LivePrometheus", side_effect=create):
            checked = check()
            self.assertEqual(checked.status_code, 200, checked.text)
            first = checked.json()
            original = {row["probe"]: row for row in first["metrics"]}
            self.assertEqual(original["http_502"]["state"], "denied")
            self.assertEqual(original["http_503"]["state"], "low_samples")
            retry = {"retry_failed": True, "retry_checked_at": first["checked_at"]}
            requests.clear()
            self.assertEqual(check(**retry, retry_probe="http_503").status_code, 422)
            self.assertEqual(check("dev", **retry, retry_probe="http_502").status_code, 404)
            self.assertFalse(requests)

            fixed = True
            response = check(**retry, retry_probe="http_502")
            self.assertEqual(response.status_code, 200, response.text)
            fresh = response.json()
            revised = {row["probe"]: row for row in fresh["metrics"]}
            self.assertEqual(revised["http_502"]["state"], "ready")
            self.assertEqual(revised["http_503"], original["http_503"])
            self.assertEqual(revised["scrape"], original["scrape"])
            self.assertEqual(fresh["signal"], first["signal"])
            self.assertEqual(fresh["baseline"], first["baseline"])
            self.assertEqual(fresh["current"], first["current"])
            self.assertEqual({request.url.params["time"] for request in requests},
                             {f"{first[key][1]:.3f}" for key in ("baseline", "current")})
            self.assertTrue(all("http_requests_total" in request.url.params["query"]
                                and '"503"' not in request.url.params["query"] for request in requests))
            self.assertTrue(all(request.headers["X-Scope-OrgID"] == "prod-tenant" for request in requests))
            requests.clear()
            self.assertEqual(check(**retry, retry_probe="http_502").status_code, 409)
            self.assertFalse(requests)
            saved = self.get(f"/intake-readiness?service={self.prod_id}").json()["coverage"]
            self.assertEqual(saved["metrics"], fresh["metrics"])

            fixed = False
            batch_start = check().json()
            low_samples = next(row for row in batch_start["metrics"] if row["probe"] == "http_503")
            requests.clear()
            fixed = True
            batch = check(retry_failed=True, retry_checked_at=batch_start["checked_at"])
            self.assertEqual(batch.status_code, 200, batch.text)
            self.assertTrue(requests)
            self.assertFalse(any('"503"' in request.url.params["query"] for request in requests))
            self.assertEqual(next(row for row in batch.json()["metrics"] if row["probe"] == "http_503"), low_samples)

    def test_intake_retries_the_selected_metric_target_and_audits_its_health_under_its_own_id(self):
        service = self.raw_catalog["services"][0]
        service["metric_targets"] = {
            "engine": {"labels": {"job": "orders-engine"}, "url_env": "TEST_ENGINE_PROM"},
        }
        service["metric_probes"] = {"engine_p95": "engine"}
        self.env["TEST_ENGINE_PROM"] = "https://engine.invalid"
        self.save_catalog(self.raw_catalog)
        reads = []
        engine_allowed = False

        def read(request):
            reads.append(request)
            if request.url.host == "engine.invalid" and not engine_allowed:
                return httpx.Response(403)
            query = request.url.params["query"]
            value = "1" if query.startswith(("count(", "sum(last_over_time(")) else "100"
            return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector",
                                  "result": [{"metric": {}, "value": [1, value]}]}})

        def client(*args, **kwargs):
            reader = LivePrometheus(*args, **kwargs)
            reader.http.close()
            reader.http = httpx.Client(transport=httpx.MockTransport(read))
            return reader

        def check(user="prod", **options):
            return self.client.post("/api/team/coverage", headers={"Authorization": "Bearer " + user},
                                    json={"service": self.prod_id, "onboarding": True, **options})

        with patch("triage.pilot_session.LivePrometheus", side_effect=client):
            response = check()
            self.assertEqual(response.status_code, 200, response.text)
            first = response.json()
            self.assertEqual(first["signal"]["state"], "ready")
            self.assertEqual(first["metric_targets"][0]["signal"]["state"], "denied")
            retry = {"retry_failed": True, "retry_checked_at": first["checked_at"]}
            reads.clear()
            self.assertEqual(check(**retry, retry_target="default").status_code, 422)
            self.assertEqual(check(**retry, retry_target="unknown").status_code, 422)
            self.assertEqual(check(**retry, retry_target="engine", retry_probe="engine_p95").status_code, 422)
            self.assertEqual(check("dev", **retry, retry_target="engine").status_code, 404)
            self.assertFalse(reads)
            engine_allowed = True
            response = check(**retry, retry_target="engine")
            self.assertEqual(response.status_code, 200, response.text)
            revised = response.json()

        self.assertTrue(reads)
        self.assertTrue(all(request.url.host == "engine.invalid" and 'job="orders-engine"' in request.url.params["query"]
                            for request in reads))
        self.assertEqual(revised["signal"], first["signal"])
        self.assertEqual(revised["current"], first["current"])
        self.assertEqual(revised["baseline"], first["baseline"])
        self.assertEqual(revised["metric_targets"][0]["signal"]["state"], "ready")
        self.assertEqual(next(row for row in revised["metrics"] if row["probe"] == "engine_p95")["state"], "ready")
        self.assertEqual([row for row in revised["metrics"] if row["metric_target"]["id"] == "default"],
                         [row for row in first["metrics"] if row["metric_target"]["id"] == "default"])
        with closing(self.store.connect()) as db:
            target_health = db.execute("SELECT outcome,target_id FROM tool_audit WHERE probe='up' AND target_id='engine' ORDER BY seq").fetchall()
        self.assertEqual(target_health, [("denied", "engine"), ("ready", "engine")])

    def test_coverage_distinguishes_existing_scrape_series_from_healthy_targets(self):
        for healthy, expected in ((0, "down"), (1, "degraded"), (2, "ready")):
            def respond(request):
                query = request.url.params["query"]
                value = healthy if query.startswith("sum(last_over_time(up") else 2 if query.startswith("count(") else 120
                return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector",
                                      "result": [{"metric": {}, "value": [1, str(value)]}]}})

            def create(*args, **kwargs):
                reader = LivePrometheus(*args, **kwargs)
                reader.http.close()
                reader.http = httpx.Client(transport=httpx.MockTransport(respond))
                return reader

            with self.subTest(healthy=healthy), patch("triage.pilot_session.LivePrometheus", side_effect=create):
                response = self.client.post("/api/team/coverage", headers={"Authorization": "Bearer prod"},
                                            json={"service": self.prod_id}).raise_for_status().json()
                self.assertEqual(response["scope"], self.prod_id)
                self.assertEqual(response["scope_revision"], load_catalog().services[0].revision())
                self.assertEqual(response["signal"]["state"], expected)
                self.assertEqual(response["signal"]["healthy_series"], healthy)
                self.assertEqual(response["signal"]["series"], 2)
                self.assertEqual(response["recovery_coverage"], {"ready": 1, "total": 1})

    def test_coverage_distinguishes_test_delivery_and_instance_readiness(self):
        scope = self.raw_catalog["services"][0]
        scope["recovery"] = [{"probe": "http_502", "sample_probe": "http_samples", "min_samples": 20,
                              "max_value": 1, "per_instance": True}]
        self.save_catalog(self.raw_catalog)
        instance_sample = 10

        def respond(request):
            query = request.url.params["query"]
            if "by(instance)" in query:
                amount = '0.1' if '"502"' in query else str(instance_sample)
                rows = [{"metric": {"instance": "api-a"}, "value": [1, amount]}]
            else:
                rows = [{"value": [1, "120"]}]
            return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector", "result": rows}})

        def create(*args, **kwargs):
            live = LivePrometheus(*args, **kwargs)
            live.http.close()
            live.http = httpx.Client(transport=httpx.MockTransport(respond))
            return live

        def check(user="prod-intake", target=None):
            with patch("triage.pilot_session.LivePrometheus", side_effect=create):
                result = self.client.post("/api/team/coverage", headers={"Authorization": "Bearer " + user},
                                          json={"service": target or self.prod_id})
            self.assertEqual(result.status_code, 200, result.text)
            return result.json()

        labels = {"alert_service": "orders", "env": "prod"}
        denied = self.post_alert({**labels, "opsdesk_test": "true"}, token="wrong")
        self.assertEqual(denied.status_code, 401)
        without = check()["alert_delivery"]["receivers"][0]
        self.assertIsNone(without["last_test_at"])
        rejected = self.post_alert({**labels, "environment": "dev", "opsdesk_test": "true"})
        self.assertEqual(rejected.json()["test_matched"], 0)
        self.assertEqual(self.post_alert({**labels, "opsdesk_test": "true"}).json()["test_matched"], 1)
        self.assertEqual(self.events(), [])
        result = check()
        proof, = result["alert_delivery"]["receivers"]
        self.assertIsNotNone(proof["last_test_at"])
        self.assertIsNone(proof["last_live_at"])
        self.assertEqual(result["recovery_coverage"], {"ready": 0, "total": 1})
        item, = result["metrics"]
        self.assertEqual((item["aggregate_state"], item["state"]), ("ready", "low_samples"))
        self.assertEqual(item["instance_coverage"]["instances"][0]["samples"], [10, 10])
        self.assertEqual(check("prod")["alert_delivery"], {"state": "restricted", "receivers": []})

        self.assertEqual(self.post_alert(labels).json()["matched"], 1)
        instance_sample = 40
        result = check()
        self.assertEqual(result["recovery_coverage"], {"ready": 1, "total": 1})
        self.assertIsNotNone(result["alert_delivery"]["receivers"][0]["last_live_at"])
        self.raw_catalog["alert_receivers"][0]["routes"][0]["labels"]["alert_service"] = "new-orders"
        self.save_catalog(self.raw_catalog)
        stale = check()["alert_delivery"]["receivers"][0]
        self.assertIsNone(stale["last_test_at"])
        self.assertIsNone(stale["last_live_at"])

    def test_expired_lease_recovers_and_missing_tenant_never_falls_back(self):
        self.post_alert({"alert_service": "orders", "env": "prod"})
        event, first = self.desk.claim()
        with closing(self.store.connect()) as db, db:
            db.execute("UPDATE team_event SET lease_until=? WHERE id=?", (time() - 1, event["id"]))
        next_event, second = self.desk.claim()
        self.assertEqual(next_event["id"], event["id"])
        self.assertNotEqual(first, second)
        del self.env["TEST_TENANT"]
        with patch("triage.pilot_session.LivePrometheus") as client:
            self.desk.execute(next_event, second)
            client.assert_not_called()
        result = self.get(f"/events/{event['id']}").json()
        self.assertEqual(result["state"], "failed")
        self.assertIn("租户", result["message"])

    def test_lease_heartbeat_keeps_slow_worker_and_stops_when_it_exits(self):
        self.post_alert({"alert_service": "orders", "env": "prod"})
        item, lease = self.desk.claim()
        stop_work, renewed = Event(), Event()
        self.addCleanup(stop_work.set)
        renew = self.desk.renew_lease
        start = time()

        def note_renewal(*args):
            result = renew(*args)
            if result:
                renewed.set()
            return result

        with (patch("triage.team_desk.LEASE_HEARTBEAT_SECONDS", 0.01),
              patch("triage.team_desk.LEASE_SECONDS", 2),
              patch("triage.team_desk.time", return_value=start + 1),
              patch.object(self.desk, "renew_lease", side_effect=note_renewal),
              patch.object(self.desk, "execute", side_effect=lambda *_: stop_work.wait(5))):
            with self.store.write(immediate=True) as db:
                db.execute("UPDATE team_event SET lease_until=? WHERE id=?", (start + 2, item["id"]))
            thread = Thread(target=self.desk.execute_leased, args=(item, lease), daemon=True)
            thread.start()
            self.assertTrue(renewed.wait(5))
            self.assertIsNone(self.desk.claim())
            stop_work.set()
            thread.join(5)
            self.assertFalse(thread.is_alive())
        with patch("triage.team_desk.time", return_value=start + 3):
            self.assertFalse(renew(item["id"], lease))
            recovered, replacement = self.desk.claim()
            self.assertEqual(recovered["id"], item["id"])
            self.assertNotEqual(replacement, lease)
            self.assertFalse(renew(item["id"], lease))

    def test_scheduler_shutdown_returns_its_lease_without_waiting_for_an_in_flight_read(self):
        self.post_alert({"alert_service": "orders", "env": "dev"}, fingerprint="other-scheduler")
        foreign, foreign_lease = self.desk.claim()
        self.post_alert({"alert_service": "orders", "env": "prod"}, fingerprint="local-scheduler")
        pending, = self.events()
        stop, reading, release, exited = Event(), Event(), Event(), Event()
        assigned = []

        def slow_read(item, lease):
            assigned.append((item["id"], lease))
            self.store.start_flow("slow-flow", item["scope"], "调查", time(), scope=item["scope"])
            self.desk.progress(item["id"], lease, {"checkpoint": "saved-step", "flow_ids": ["slow-flow"]})
            reading.set()
            release.wait(10)
            exited.set()

        with patch.object(self.desk, "execute_leased", side_effect=slow_read):
            dispatcher = Thread(target=self.desk.worker, args=(stop, lambda status: None), daemon=True)
            dispatcher.start()
            try:
                self.assertTrue(reading.wait(5))
                stop.set()
                dispatcher.join(5)
                self.assertFalse(dispatcher.is_alive())
                self.assertFalse(exited.is_set())
                identifier, old_lease = assigned[0]
                self.assertEqual(identifier, pending["id"])
                with self.assertRaises(LostLease):
                    self.desk.progress(identifier, old_lease, {"state": "complete"}, finish=True)
                self.assertTrue(self.desk.renew_lease(foreign["id"], foreign_lease))
                resumed, replacement = self.desk.claim()
                self.assertEqual(resumed["id"], identifier)
                self.assertEqual(resumed["checkpoint"], "saved-step")
                self.assertEqual(resumed["lease_recoveries"], 0)
                self.assertNotEqual(replacement, old_lease)
                with closing(self.store.connect()) as db:
                    flow, = db.execute("SELECT state FROM live_flow WHERE id='slow-flow'").fetchone()
                    action, = db.execute("SELECT action FROM team_event_audit WHERE event=? ORDER BY seq DESC LIMIT 1",
                                         (identifier,)).fetchone()
                self.assertEqual(flow, "中断")
                self.assertEqual(action, "worker_shutdown")
            finally:
                stop.set()
                release.set()
                dispatcher.join(5)
            self.assertTrue(exited.wait(5))

    def test_service_shutdown_keeps_operator_takeover_and_saved_verification_window(self):
        self.post_alert({"alert_service": "orders", "env": "prod"})
        event, = self.events()
        identifier = event["id"]
        self.run_next()
        self.assertEqual(self.action(identifier, "note", note="已完成处置", changed_at=iso(time() - 120)).status_code, 200)
        self.assertEqual(self.action(identifier, "verify").status_code, 200)
        working, lease = self.desk.claim()
        samples = {"V:scrape": {"id": "V:scrape", "probe": "scrape", "title": "抓取成功率", "current": 100}}
        self.desk.progress(identifier, lease, {"verification_samples": samples})
        self.assertEqual(self.action(identifier, "takeover").json()["state"], "pausing")
        self.desk.return_worker_jobs(((lease, identifier),))
        self.assertIsNone(self.desk.claim())
        self.assertEqual(self.get(f"/events/{identifier}").json()["state"], "human")
        self.assertEqual(self.action(identifier, "resume").status_code, 200)
        resumed, new_lease = self.desk.claim()
        self.assertEqual(resumed["verification_run"], working["verification_run"])
        self.assertEqual(resumed["verification_anchor"], working["verification_anchor"])
        self.assertEqual(resumed["verification_samples"], samples)
        self.assertNotEqual(new_lease, lease)

    def test_restart_reuses_committed_evidence_and_rejects_old_lease(self):
        self.post_alert({"alert_service": "orders", "env": "prod"})
        identifier = self.events()[0]["id"]
        path = f"/events/{identifier}"
        progress = self.desk.progress

        def stop_on_visible_evidence(event_id, lease, changes=None, **options):
            if options.get("usable_evidence"):
                current = self.get(path).json()
                self.assertEqual(current["evidence_requested_at"], current["created"])
                self.assertGreaterEqual(current["first_evidence_at"], current["created"])
                with closing(self.store.connect()) as db:
                    checkpoint, = db.execute("SELECT id FROM inquiry_checkpoint").fetchone()
                self.assertTrue(self.store.get_inquiry(checkpoint)["state"]["evidence"])
                raise WorkerStopped()
            return progress(event_id, lease, changes, **options)

        with patch.object(self.desk, "progress", side_effect=stop_on_visible_evidence):
            with self.assertRaises(WorkerStopped):
                self.run_next()
        before_restart = self.get(path).json()
        retained = {row["id"]: row for row in before_restart["draft_evidence"]}
        self.assertTrue(retained)
        with closing(self.store.connect()) as db, db:
            lease, = db.execute("SELECT lease FROM team_event WHERE id=?", (identifier,)).fetchone()
            db.execute("UPDATE team_event SET lease_until=? WHERE id=?", (time() - 1, identifier))
        self.assertEqual(self.action(identifier, "note", note="保留异常发生时的记录。").status_code, 200)
        with self.assertRaises(LostLease):
            self.desk.progress(identifier, lease, {"state": "complete"}, finish=True)
        self.desk = TeamDesk(IncidentStore(self.store.path))
        performed = {request.url.params["query"] for request in self.run_next()}
        detail = self.get(path).json()
        self.assertEqual(detail["state"], "complete")
        self.assertEqual(detail["first_evidence_at"], before_restart["first_evidence_at"])
        reported = {row["id"]: row for row in detail["investigation"]["evidence"]}
        self.assertEqual(retained, {key: reported[key] for key in retained})
        self.assertFalse(performed & {row["query"] for row in retained.values()})
        self.assertIn("lease_expired", [item["action"] for item in detail["audit"]])
        self.assertEqual(len(detail["flow_ids"]), 2)
        with closing(self.store.connect()) as db, db:
            db.execute("UPDATE live_flow SET updated=?", (time() - 8 * 86400,))
        self.store.start_flow("new-local", "local", "调查", time())
        self.assertEqual(self.get(path).json()["events"], detail["events"])

    def test_first_result_is_visible_while_another_probe_is_pending(self):
        self.post_alert({"alert_service": "orders", "env": "prod"})
        identifier = self.events()[0]["id"]
        path = f"/events/{identifier}"
        waiting, release, visible = Event(), Event(), Event()
        original_progress = self.desk.progress

        def progress(event_id, lease, changes=None, **options):
            outcome = original_progress(event_id, lease, changes, **options)
            if options.get("usable_evidence"):
                visible.set()
            return outcome

        def slow(request):
            if "avg(avg_over_time(up" in request.url.params["query"]:
                waiting.set()
                if not release.wait(8):
                    raise AssertionError("test did not release the slow query")

        with patch.object(self.desk, "progress", side_effect=progress), ThreadPoolExecutor(1) as workers:
            job = workers.submit(self.run_next, slow)
            try:
                self.assertTrue(waiting.wait(5))
                self.assertTrue(visible.wait(5))
                event = self.get(path).json()
                self.assertEqual(event["state"], "running")
                self.assertGreater(event["first_evidence_at"], event["created"])
                row, = event["draft_evidence"]
                self.assertEqual(row["probe"], "scrape_samples")
                entry, = [entry for entry in event["events"] if entry["operation"] == "read_ops_signal"]
                self.assertEqual(entry["records"], [row])
                with closing(self.store.connect()) as db:
                    checkpoint, = db.execute("SELECT id FROM inquiry_checkpoint").fetchone()
                pending = self.store.get_inquiry(checkpoint)["state"]["selection"]
                self.assertNotIn(row["id"], {item["id"] for item in pending})
            finally:
                release.set()
            job.result(timeout=10)

        completed = self.get(path).json()
        self.assertEqual(completed["state"], "complete")
        published = [record["records"][0]["id"] for record in completed["events"] if record["operation"] == "read_ops_signal"]
        self.assertEqual(len(published), len(set(published)))

    def test_transient_prometheus_failures_retry_exact_query_with_bounded_wait(self):
        cases = [
            ("gateway", 503, {}, "ready", 2),
            ("timeout", None, {}, "ready", 2),
            ("throttled", 429, {"Retry-After": "1"}, "ready", 2),
            ("long_backoff", 429, {"Retry-After": "60"}, "failed", 1),
            ("permission", 403, {}, "denied", 1),
            ("bad_query", 422, {}, "failed", 1),
            ("persistent", 503, {}, "failed", 2),
        ]
        for name, status, headers, final_status, expected_calls in cases:
            with self.subTest(name=name), patch("triage.ops_sources.sleep") as wait:
                self.post_alert({"alert_service": "orders", "env": "prod"}, fingerprint=name)
                identifier = self.events()[0]["id"]
                targeted = []

                def fail_metric(request):
                    query = request.url.params["query"]
                    # Match the fault-window aggregate only, leaving the baseline and other probes healthy.
                    if "avg(avg_over_time(up" not in query or float(request.url.params["time"]) <= self.started:
                        return None
                    targeted.append((str(request.url), request.headers["X-Scope-OrgID"]))
                    if len(targeted) == 1 or name == "persistent":
                        if status is None:
                            raise httpx.ReadTimeout("test source timeout", request=request)
                        return httpx.Response(status, headers=headers)
                    return None

                self.run_next(fail_metric)
                report = self.get(f"/events/{identifier}").json()
                self.assertEqual(report["state"], "complete")
                row = next(row for row in report["investigation"]["evidence"] if row["probe"] == "scrape")
                self.assertEqual(row["read_status"]["current"], final_status)
                self.assertEqual(len(targeted), expected_calls)
                self.assertEqual(len(set(targeted)), 1)
                if expected_calls == 2:
                    self.assertEqual(row["read_retries"][0]["window"], "current")
                    self.assertEqual(row["read_retries"][0]["final_status"], final_status)
                    expected_wait = 1 if name == "throttled" else 0.2
                    wait.assert_called_once_with(expected_wait)
                    self.assertTrue(any("自动重试" in event["detail"] for event in report["events"]))
                else:
                    wait.assert_not_called()
                    self.assertNotIn("read_retries", row)

    def test_evidence_checkpoint_and_timeline_rollback_together_on_write_failure(self):
        self.post_alert({"alert_service": "orders", "env": "prod"})
        identifier = self.events()[0]["id"]
        original_write = self.store.write_flow_event

        def fail_after_write(db, flow, event, **options):
            result = original_write(db, flow, event, **options)
            if event["operation"] == "read_ops_signal":
                raise RuntimeError("test evidence transaction failure")
            return result

        with patch.object(self.store, "write_flow_event", side_effect=fail_after_write):
            with self.assertLogs("triage.team_desk", level="ERROR"):
                self.run_next()
        failed = self.get(f"/events/{identifier}").json()
        self.assertEqual(failed["state"], "failed")
        self.assertEqual(failed["draft_evidence"], [])
        self.assertNotIn("first_evidence_at", failed)
        self.assertFalse(any(event["operation"] == "read_ops_signal" for event in failed["events"]))

    def test_expired_worker_cannot_publish_late_evidence_or_restore_running_status(self):
        self.post_alert({"alert_service": "orders", "env": "prod"})
        identifier = self.events()[0]["id"]
        expired = False

        def expire_during_query(_):
            nonlocal expired
            if not expired:
                with self.store.write(immediate=True) as db:
                    db.execute("UPDATE team_event SET lease_until=? WHERE id=?", (time() - 1, identifier))
                expired = True

        self.assertTrue(self.run_next(expire_during_query))
        before = self.get(f"/events/{identifier}").json()
        flow_id, = before["flow_ids"]
        self.assertFalse(any(row["operation"] == "read_ops_signal" for row in before["events"]))
        self.assertTrue(self.run_next())
        result = self.get(f"/events/{identifier}").json()
        self.assertEqual(result["state"], "complete")
        self.assertEqual(len(result["flow_ids"]), 2)
        abandoned = [row for row in result["events"] if row["flow_id"] == flow_id]
        self.assertEqual(abandoned[-1]["operation"], "worker_interrupted")
        self.assertFalse(any(row["operation"] == "read_ops_signal" for row in abandoned))
        monitored = {row["id"]: row["state"] for row in self.store.monitor_flows({self.prod_id})}
        self.assertEqual(monitored[flow_id], "中断")
        self.assertEqual(monitored[result["flow_ids"][-1]], "完成")

    def test_restart_after_verification_write_uses_original_result_without_requery(self):
        self.post_alert({"alert_service": "orders", "env": "prod"})
        identifier = self.events()[0]["id"]
        self.run_next()
        self.assertEqual(self.action(identifier, "note", note="处理完成", changed_at=iso(time() - 120)).status_code, 200)
        self.assertEqual(self.action(identifier, "verify").status_code, 200)
        progress = self.desk.progress

        def stop_before_verification_link(event_id, lease, changes=None, **options):
            if changes and changes.get("verification_id") and options.get("finish"):
                raise WorkerStopped()
            return progress(event_id, lease, changes, **options)

        with patch.object(self.desk, "progress", side_effect=stop_before_verification_link):
            with self.assertRaises(WorkerStopped):
                self.run_next()
        with closing(self.store.connect()) as db, db:
            reference, = db.execute("SELECT json_extract(data, '$.verification_run') FROM team_event").fetchone()
            db.execute("UPDATE team_event SET lease_until=?", (time() - 1,))
        verification = self.store.get_run(reference)
        self.assertTrue(verification["evidence"])
        self.desk = TeamDesk(IncidentStore(self.store.path))
        self.assertEqual(self.run_next(), [])
        detail = self.get(f"/events/{identifier}").json()
        self.assertEqual(detail["verification_id"], reference)
        self.assertEqual(detail["verification"]["anchor"], verification["anchor"])
        self.assertEqual(detail["verification"]["evidence"], verification["evidence"])

    def test_display_receipts_are_scoped_committed_and_idempotent(self):
        labels = {"alert_service": "orders", "env": "prod"}
        self.post_alert(labels, fingerprint="display-first")
        identifier = self.events()[0]["id"]
        self.run_next()
        detail = self.get(f"/events/{identifier}").json()
        measured = [row for row in detail["events"] if "written_at" in row]
        self.assertTrue(measured)
        self.assertTrue(all(row["operation"] == "read_ops_signal" and row["records"] for row in measured))
        chosen = measured[0]["seq"]
        unmeasured = next(row["seq"] for row in detail["events"] if "written_at" not in row)

        self.post_alert(labels, fingerprint="display-second")
        other = next(row["id"] for row in self.events() if row["id"] != identifier)
        self.run_next()
        foreign = next(row["seq"] for row in self.get(f"/events/{other}").json()["events"] if "written_at" in row)

        def receipt(sequences, user="prod"):
            return self.client.post(f"/api/team/events/{identifier}/rendered", json={"sequences": sequences},
                                    headers={"Authorization": "Bearer " + user})

        self.assertEqual(receipt([chosen], "dev").status_code, 404)
        self.assertEqual(receipt([str(chosen)]).status_code, 422)
        self.assertEqual(receipt([unmeasured, foreign]).json(), {"recorded": 0})
        with patch("triage.team_desk.time", return_value=measured[0]["written_at"] + 2):
            self.assertEqual(receipt([chosen, chosen, foreign]).json(), {"recorded": 1})
        self.assertEqual(receipt([chosen]).json(), {"recorded": 0})
        with closing(self.store.connect()) as db:
            self.assertEqual(db.execute("SELECT evidence_seq,delay_seconds FROM team_render_receipt").fetchall(), [(chosen, 2.0)])
        metrics = prometheus_payload(self.store)
        self.assertIn(b'opsdesk_ui_evidence_display_seconds_bucket{le="3.0"}', metrics)
        self.assertIn(b'opsdesk_ui_evidence_written_total', metrics)

    def test_foreground_watch_scopes_expected_evidence_and_ignores_reordered_heartbeats(self):
        labels = {"alert_service": "orders", "env": "prod"}
        self.post_alert(labels, fingerprint="unwatched")
        old = self.events()[0]["id"]
        self.run_next()
        historical = next(row["seq"] for row in self.get(f"/events/{old}").json()["events"] if row.get("written_at"))

        def watch(event, key, visible=True, user="prod"):
            return self.client.post(f"/api/team/events/{event}/progress-watch", headers={"Authorization": "Bearer " + user},
                                    json={"watch_id": key, "visible": visible})

        def receipt(event, key, *sequences):
            return self.client.post(f"/api/team/events/{event}/rendered", headers={"Authorization": "Bearer prod"},
                                    json={"watch_id": key, "sequences": list(sequences)}).json()

        first, second = "a" * 32, "b" * 32
        self.assertEqual(watch(old, first).status_code, 200)
        self.assertEqual(receipt(old, first, historical), {"recorded": 0})
        self.post_alert(labels, fingerprint="foreground")
        foreground = next(row["id"] for row in self.events() if row["id"] != old)
        self.assertEqual(watch(foreground, first, user="dev").status_code, 404)
        self.assertEqual(watch(foreground, first).status_code, 200)
        self.assertEqual(watch(foreground, second).status_code, 200)
        self.run_next()
        expected = {row["seq"] for row in self.get(f"/events/{foreground}").json()["events"] if row.get("written_at")}
        selected = min(expected)
        self.assertEqual(receipt(foreground, first, selected), {"recorded": 1})
        self.assertEqual(receipt(foreground, second, selected), {"recorded": 0})

        self.post_alert(labels, fingerprint="closed")
        closed = next(row["id"] for row in self.events() if row["id"] not in {old, foreground})
        self.assertEqual(watch(closed, first, visible=False).status_code, 200)
        self.assertEqual(watch(closed, first).status_code, 200)
        self.assertEqual(watch(closed, second).status_code, 200)
        with self.store.write() as db:
            db.execute("UPDATE team_progress_watch SET expires_at=? WHERE event=? AND watch_id=?", (time() - 1, closed, second))
        self.run_next()
        with self.store.write() as db:
            self.assertEqual({seq for seq, in db.execute("SELECT evidence_seq FROM team_render_expected")}, expected)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM team_render_receipt").fetchone(), (1,))

    def test_team_timeline_includes_records_after_the_first_hundred(self):
        self.post_alert({"alert_service": "orders", "env": "prod"})
        identifier = self.events()[0]["id"]
        self.run_next()
        path = f"/events/{identifier}"
        first = self.get(path).json()
        for index in range(110):
            self.store.append_flow_event(first["flow_ids"][0], {"detail": f"progress-{index}"})
        extended = self.get(path).json()["events"]
        self.assertEqual(extended[:len(first["events"])], first["events"])
        self.assertEqual(len(extended) - len(first["events"]), 110)
        self.assertEqual(extended[-1]["detail"], "progress-109")

        after = extended[99]["seq"]
        appended = self.get(f"{path}?after={after}").json()
        self.assertFalse(appended["timeline_reset"])
        self.assertEqual(appended["events"], extended[100:])
        latest = extended[-1]["seq"]
        waiting = self.get(f"{path}?after={latest}").json()
        self.assertFalse(waiting["timeline_reset"])
        self.assertEqual(waiting["events"], [])
        self.assertEqual(self.get(f"{path}?after={latest}", "dev").status_code, 404)

        self.assertEqual(self.action(identifier, "reinvestigate").status_code, 200)
        replaced = self.get(f"{path}?after={latest}").json()
        self.assertTrue(replaced["timeline_reset"])
        self.assertEqual(replaced["events"], [])
        self.run_next()
        self.assertTrue(self.get(f"{path}?after={latest}").json()["events"])

    def test_takeover_stops_verification_after_one_read_and_resume_keeps_window(self):
        self.post_alert({"alert_service": "orders", "env": "prod"})
        identifier = self.events()[0]["id"]
        path = f"/events/{identifier}"
        self.run_next()
        self.assertEqual(self.action(identifier, "note", note="处理完成", changed_at=iso(time() - 120)).status_code, 200)
        self.assertEqual(self.action(identifier, "verify").status_code, 200)
        before = self.get(path).json()
        self.assertEqual(before["verification_progress"]["samples"], [])
        self.assertEqual(self.action(identifier, "pause").json()["state"], "paused")
        self.assertIsNone(self.desk.claim())
        self.assertEqual(self.action(identifier, "resume").json()["state"], "verify_queued")

        def takeover_during_read(request):
            live = self.get(path).json()
            started = live["events"][-1]
            self.assertEqual(live["state"], "verifying")
            self.assertEqual(started["operation"], "read_ops_recovery_probe")
            self.assertEqual(started["verification_anchor"], live["verification_progress"]["anchor"])
            self.assertTrue(started["query_titles"])
            self.assertEqual(self.action(identifier, "takeover").json()["state"], "pausing")

        first, = self.run_next(takeover_during_read)
        after = self.get(path).json()
        self.assertEqual(after["state"], "human")
        progress = after["verification_progress"]
        sample, = progress["samples"]
        started = next(row for row in after["events"] if row["operation"] == "read_ops_recovery_probe")
        self.assertEqual(started["query_ids"], [sample["id"]])
        self.assertEqual(sample["query"], first.url.params["query"])
        self.assertEqual(progress["anchor"], before["verification_progress"]["anchor"])
        self.assertIsNone(after["verification"])
        self.assertEqual(self.action(identifier, "close").status_code, 409)
        self.assertEqual(self.action(identifier, "verify").status_code, 409)
        self.assertEqual(self.action(identifier, "resume", "dev").status_code, 404)

        self.desk = TeamDesk(IncidentStore(self.store.path))
        self.assertEqual(self.action(identifier, "resume").status_code, 200)
        remaining = self.run_next()
        self.assertEqual(len(remaining), progress["total"] - 1)
        self.assertNotIn(sample["query"], [request.url.params["query"] for request in remaining])
        self.assertEqual({request.url.params["time"] for request in remaining}, {first.url.params["time"]})
        done = self.get(path).json()
        self.assertEqual(done["state"], "complete")
        self.assertIsNone(done["verification_progress"])
        self.assertEqual(done["verification"]["anchor"], progress["anchor"])
        self.assertTrue(done["verification"]["evidence"])
        checking, = [row for row in done["events"] if row["operation"] == "validate_ops_recovery"]
        self.assertEqual(checking["verification_anchor"], progress["anchor"])

    def test_verification_worker_restart_reuses_committed_readings(self):
        self.post_alert({"alert_service": "orders", "env": "prod"})
        identifier = self.events()[0]["id"]
        path = f"/events/{identifier}"
        self.run_next()
        self.assertEqual(self.action(identifier, "note", note="处理完成", changed_at=iso(time() - 120)).status_code, 200)
        self.assertEqual(self.action(identifier, "verify").status_code, 200)
        progress = self.desk.progress

        def stop_after_sample(event_id, lease, changes=None, **options):
            current = progress(event_id, lease, changes, **options)
            if changes and changes.get("verification_samples"):
                raise WorkerStopped()
            return current

        with patch.object(self.desk, "progress", side_effect=stop_after_sample):
            with self.assertRaises(WorkerStopped):
                self.run_next()
        saved = self.get(path).json()["verification_progress"]
        sample, = saved["samples"]
        with closing(self.store.connect()) as db, db:
            db.execute("UPDATE team_event SET lease_until=? WHERE id=?", (time() - 1, identifier))
        self.desk = TeamDesk(IncidentStore(self.store.path))
        remaining = self.run_next()
        self.assertEqual(len(remaining), saved["total"] - 1)
        self.assertNotIn(sample["query"], [request.url.params["query"] for request in remaining])
        restored = self.get(path).json()
        self.assertEqual(restored["state"], "complete")
        self.assertEqual(restored["verification"]["anchor"], saved["anchor"])
        self.assertIn("lease_expired", [entry["action"] for entry in restored["audit"]])

    def test_recovery_submissions_replay_after_jobs_finish_or_the_event_closes(self):
        self.post_alert({"alert_service": "orders", "env": "prod"})
        event, = self.events()
        identifier = event["id"]
        path = f"/events/{identifier}"
        self.run_next()
        recorded = self.action(identifier, "note", note="已处置", changed_at=iso(time() - 120))
        self.assertEqual(recorded.status_code, 200, recorded.text)

        verify = {"submission_id": "3" * 32, "recovery_revision": recorded.json()["recovery_revision"]}
        queued = self.action(identifier, "verify", **verify)
        self.assertEqual(queued.status_code, 200, queued.text)
        self.run_next(lambda request: httpx.Response(503)
                      if "count_over_time" not in request.url.params["query"] else None)
        missing = self.get(path).json()
        replay = self.action(identifier, "verify", **verify)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json()["verification_id"], missing["verification_id"])
        conflict = self.action(identifier, "verify", **{**verify, "recovery_revision": missing["recovery_revision"]})
        self.assertEqual(conflict.status_code, 409)
        self.assertIsNone(self.desk.claim())

        supplement = {"submission_id": "4" * 32, "verification_id": missing["verification_id"]}
        queued = self.action(identifier, "retry_verification", **supplement)
        self.assertEqual(queued.status_code, 200, queued.text)
        self.run_next()
        restored = self.get(path).json()
        self.assertEqual(restored["recovery_status"], "recovered")
        replay = self.action(identifier, "retry_verification", **supplement)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json()["verification_id"], restored["verification_id"])
        self.assertIsNone(self.desk.claim())

        close = {"submission_id": "5" * 32, "verification_id": restored["verification_id"]}
        closed = self.action(identifier, "close", **close)
        self.assertEqual(closed.status_code, 200, closed.text)
        replay = self.action(identifier, "close", **close)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json()["state"], "closed")
        audit = [row["action"] for row in self.get(path).json()["audit"]]
        for action in ("verify", "retry_verification", "close"):
            self.assertEqual(audit.count(action), 1)

    def test_verification_retry_reads_only_missing_data_in_the_original_window(self):
        self.post_alert({"alert_service": "orders", "env": "prod"})
        identifier = self.events()[0]["id"]
        path = f"/events/{identifier}"
        self.run_next()
        self.assertEqual(self.action(identifier, "note", note="已处置", changed_at=iso(time() - 120)).status_code, 200)
        self.assertEqual(self.action(identifier, "verify").status_code, 200)
        original_reads = self.run_next(lambda request: httpx.Response(503)
                                       if "count_over_time" not in request.url.params["query"] else None)
        first_report = self.get(path).json()
        self.assertEqual(first_report["recovery_status"], "insufficient")
        self.assertTrue(first_report["can_retry_verification"])
        self.assertEqual(self.action(identifier, "retry_verification").status_code, 200)
        self.assertEqual(self.action(identifier, "close").status_code, 409)
        retry, = self.run_next()
        self.assertEqual(retry.url, original_reads[0].url)

        new_report = self.get(path).json()
        self.assertNotEqual(new_report["verification_id"], first_report["verification_id"])
        self.assertEqual(new_report["verification"]["anchor"], first_report["verification"]["anchor"])
        self.assertEqual(new_report["recovery_status"], "recovered")
        self.assertFalse(new_report["can_retry_verification"])
        archived, = new_report["history"]
        self.assertEqual(archived["reason"], "verification_retry")
        previous = self.get(path + "/history/" + archived["attempt_id"]).json()
        self.assertEqual(previous["verification"], first_report["verification"])
        self.raw_catalog["services"][0]["recovery"][0]["min_value"] = 100
        self.save_catalog(self.raw_catalog)
        denied = self.action(identifier, "close")
        self.assertEqual(denied.status_code, 409)
        self.assertIn("策略已变更", denied.json()["detail"])

    def test_waiting_for_next_full_verification_rejects_overlap_and_stale_results(self):
        self.post_alert({"alert_service": "orders", "env": "prod"}, fingerprint="short-verification")
        identifier = self.events()[0]["id"]
        path = f"/events/{identifier}"
        self.run_next()
        self.assertEqual(self.action(identifier, "note", note="已处置", changed_at=iso(time() - 200)).status_code, 200)
        self.assertEqual(self.action(identifier, "verify").status_code, 200)

        def few_samples(request):
            if "count_over_time" in request.url.params["query"]:
                return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector",
                                      "result": [{"metric": {}, "value": [1, "1"]}]}})

        self.run_next(few_samples)
        first = self.get(path).json()
        self.assertEqual(first["recovery_status"], "insufficient")
        self.assertFalse(first["can_retry_verification"])
        previous = first["verification"]
        available = first["verification_followup"]["fresh_window_at"]
        self.assertAlmostEqual(available, previous["anchor"] + previous["window_seconds"])
        with patch("triage.team_desk.time", return_value=available - 1):
            early = self.action(identifier, "verify", verification_id=first["verification_id"])
        self.assertEqual(early.status_code, 409)
        self.assertIn("下一完整窗口", early.json()["detail"])
        self.assertEqual(self.get(path).json()["verification_id"], first["verification_id"])

        with patch("triage.team_desk.time", return_value=available + 1):
            self.assertEqual(self.action(identifier, "verify", verification_id="f" * 32).status_code, 409)
            queued = self.action(identifier, "verify", verification_id=first["verification_id"])
        self.assertEqual(queued.status_code, 200, queued.text)
        event = self.get(path).json()
        self.assertEqual(event["state"], "verify_queued")
        audit = next(entry["details"] for entry in reversed(event["audit"]) if entry["action"] == "verify")
        self.assertEqual(audit["previous_verification_id"], first["verification_id"])
        self.assertGreaterEqual(audit["start"], previous["anchor"])
        self.assertEqual(event["history"][-1]["verification_anchor"], previous["anchor"])

    def test_single_recovery_retry_preserves_other_missing_results_until_they_are_rechecked(self):
        scope = self.raw_catalog["services"][0]
        scope["recovery_profile"] = "availability"
        scope["recovery"].append({"probe": "probe_ok", "sample_probe": "probe_samples", "min_samples": 3, "min_value": 99})
        self.save_catalog(self.raw_catalog)
        self.post_alert({"alert_service": "orders", "env": "prod", "alertname": "实例掉线"})
        identifier = self.events()[0]["id"]
        path = f"/events/{identifier}"
        self.run_next()
        self.assertEqual(self.action(identifier, "note", note="已处置", changed_at=iso(time() - 120)).status_code, 200)
        self.assertEqual(self.action(identifier, "verify").status_code, 200)

        def missing(request):
            query = request.url.params["query"]
            if "avg_over_time(up" in query or ("probe_success" in query and "count_over_time" in query):
                return httpx.Response(503)

        first_reads = self.run_next(missing)
        first = self.get(path).json()
        self.assertEqual(set(first["verification_retry_probes"]), {"scrape", "probe_ok"})
        self.assertEqual(self.action(identifier, "retry_verification", verification_probe="probe_ok").status_code, 409)
        self.assertEqual(self.action(identifier, "retry_verification", verification_probe="http_5xx",
                                     verification_id=first["verification_id"]).status_code, 409)
        ready = self.action(identifier, "retry_verification", verification_probe="probe_ok",
                            verification_id=first["verification_id"])
        self.assertEqual(ready.status_code, 200, ready.text)
        read, = self.run_next()
        original = next(request for request in first_reads if "probe_success" in request.url.params["query"]
                        and "count_over_time" in request.url.params["query"])
        self.assertEqual(read.url, original.url)

        partial = self.get(path).json()
        self.assertEqual(partial["verification_retry_probes"], ["scrape"])
        self.assertEqual(partial["recovery_status"], "insufficient")
        self.assertEqual(partial["verification"]["anchor"], first["verification"]["anchor"])
        rows = {row["probe"]: row for row in partial["verification"]["evidence"]}
        self.assertTrue(rows["probe_ok"]["passed"])
        self.assertIsNone(rows["scrape"]["current"])
        self.assertEqual(self.action(identifier, "retry_verification", verification_probe="scrape",
                                     verification_id=first["verification_id"]).status_code, 409)
        self.assertEqual(self.action(identifier, "retry_verification", verification_probe="scrape",
                                     verification_id=partial["verification_id"]).status_code, 200)
        read, = self.run_next()
        self.assertIn("avg_over_time(up", read.url.params["query"])
        completed = self.get(path).json()
        self.assertEqual(completed["recovery_status"], "recovered")
        self.assertEqual(completed["verification_retry_probes"], [])
        self.assertEqual(len(completed["history"]), 2)

    def test_online_backup_restores_ten_concurrent_acks_and_saved_investigation(self):
        labels = {"alert_service": "orders", "env": "prod"}
        with closing(self.store.connect()) as writer:
            self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
            with ThreadPoolExecutor(max_workers=10) as pool:
                receipts = list(pool.map(lambda number: self.post_alert(labels, fingerprint=str(number)), range(10)))
            self.assertTrue(all(reply.status_code == 200 and reply.json()["matched"] == 1 for reply in receipts))
            self.assertEqual(len(self.events()), 10)
            self.run_next()
            expected = next(item for item in self.events() if item["state"] == "complete")
            detail = self.get(f"/events/{expected['id']}").json()
            snapshot = self.store.path.with_name("snapshot.sqlite3")
            restored_path = self.store.path.with_name("restored.sqlite3")
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE team_event SET state='uncommitted'")
            backup = backup_database(self.store.path, snapshot)
            writer.rollback()
        self.assertEqual(verify_snapshot(snapshot)["rows"], backup["rows"])
        self.assertEqual(backup["rows"]["team_event"], 10)
        self.assertEqual(backup["rows"]["team_event_audit"], 10)
        with self.assertRaises(ValueError):
            restore_database(snapshot, restored_path, expected_sha256="0" * 64)
        self.assertFalse(restored_path.exists())
        restore_database(snapshot, restored_path, expected_sha256=backup["sha256"])
        with self.assertRaises(FileExistsError):
            restore_database(snapshot, restored_path)
        restored = TeamDesk(IncidentStore(restored_path))
        identity = Identity("oncall@example", frozenset({"prod-oncall"}), time() + 120)
        catalog = load_catalog()
        self.assertEqual(len(restored.rows(catalog, identity)), 10)
        self.assertEqual(restored.detail(expected["id"], catalog, identity), detail)
        receiver = catalog.alert_receivers[0]
        sent_labels = {"alertname": "failed probe", **labels}
        again = {"status": "firing", "alerts": [{"startsAt": iso(self.started), "labels": sent_labels, "fingerprint": str(i)}
                                              for i in range(10)]}
        self.assertEqual(restored.receive(catalog, receiver, again)["duplicate"], 10)
        self.assertEqual(len(restored.rows(catalog, identity)), 10)

    def test_team_session_and_origin_guard(self):
        self.assertEqual(self.client.get("/api/team/session").status_code, 401)
        self.assertTrue(self.get("/session").json()["authenticated"])
        payload = {"service": self.prod_id, "question": "check scrape coverage"}
        foreign = {"Authorization": "Bearer prod", "Origin": "https://unrelated.invalid"}
        self.assertEqual(self.client.post("/api/team/events", headers=foreign, json=payload).status_code, 403)
        same = {"Authorization": "Bearer prod", "Origin": "http://testserver"}
        self.assertEqual(self.client.post("/api/team/events", headers=same, json=payload).status_code, 200)
        self.assertEqual(len(self.events()), 1)

    def test_team_event_requests_cannot_follow_a_switch_to_another_authorized_account(self):
        old_key = self.get("/session", "prod").json()["access_key"]
        new_key = self.get("/session", "prod-intake").json()["access_key"]
        headers = {"Authorization": "Bearer prod-intake", "X-OpsDesk-Session": old_key}
        path = "/api/team/events"
        payload = {"service": self.prod_id, "question": "check scrape coverage"}
        stale = self.client.post(path, headers=headers, json=payload)
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.headers["X-OpsDesk-Session-Changed"], "1")
        self.assertEqual(self.events(), [])
        self.assertEqual(self.client.get(path, headers=headers).status_code, 409)

        fresh = self.client.post(path, headers={**headers, "X-OpsDesk-Session": new_key}, json=payload)
        self.assertEqual(fresh.status_code, 200, fresh.text)
        event = self.get(f"/events/{fresh.json()['id']}", "prod-intake").json()
        self.assertEqual(event["audit"][0]["actor"], "lead@example")

    def test_old_team_workspace_session_cannot_save_setup_or_edit_knowledge(self):
        old_key = self.get("/session", "prod").json()["access_key"]
        new_key = self.get("/session", "editor").json()["access_key"]
        stale = {"Authorization": "Bearer editor", "X-OpsDesk-Session": old_key}
        fresh = {**stale, "X-OpsDesk-Session": new_key}
        onboarding = "/api/team/onboarding-record"
        knowledge = "/api/team/settings/knowledge/import"
        document = {"name": "Check order metrics", "body": "Check the order service scrape and request counters.",
                    "tags": "order", "service_id": self.prod_id, "domain": "monitoring"}
        self.assertEqual(self.client.post(onboarding, headers=stale, json={"action": "start"}).status_code, 409)
        self.assertIsNone(self.get("/onboarding-record", "editor").json())
        self.assertEqual(self.client.post(knowledge, headers=stale, json={"documents": [document]}).status_code, 409)
        self.assertEqual(self.get("/settings", "editor").json()["knowledge"], [])

        self.assertEqual(self.client.post(onboarding, headers=fresh, json={"action": "start"}).status_code, 200)
        imported = self.client.post(knowledge, headers=fresh, json={"documents": [document]})
        self.assertEqual(imported.status_code, 200, imported.text)
        self.assertEqual(len(imported.json()["created"]), 1)

    def test_team_session_detects_account_and_service_grant_changes(self):
        response = self.get("/session", "prod-intake")
        self.assertEqual(response.headers["cache-control"], "private, no-store")
        initial = response.json()
        self.assertEqual(initial["access_key"], self.get("/session", "prod-intake").json()["access_key"])
        self.assertEqual(set(initial["grants"]), {
            f"read:{self.prod_id}", f"operate:{self.prod_id}", "review:grafana",
            f"review_scope:grafana:{self.prod_id}",
        })
        switched = self.get("/session", "dev").json()
        self.assertNotEqual(switched["access_key"], initial["access_key"])
        self.assertEqual(set(switched["grants"]), {f"read:{self.dev_id}", f"operate:{self.dev_id}"})

        self.raw_catalog["services"][0]["event_operators"] = ["another-team"]
        self.raw_catalog["alert_receivers"][0]["routes"].pop(0)
        self.save_catalog(self.raw_catalog)
        downgraded = self.get("/session", "prod-intake").json()
        self.assertEqual(downgraded["access_key"], initial["access_key"])
        self.assertEqual(set(downgraded["grants"]), {f"read:{self.prod_id}", "review:grafana"})

    def test_catalog_route_revocation_prevents_queued_data_access(self):
        self.post_alert({"alert_service": "orders", "env": "prod"})
        event, lease = self.desk.claim()
        self.raw_catalog["alert_receivers"][0]["routes"].pop(0)
        self.save_catalog(self.raw_catalog)
        with patch("triage.pilot_session.LivePrometheus") as client:
            self.desk.execute(event, lease)
            client.assert_not_called()
        response = self.get(f"/events/{event['id']}").json()
        self.assertEqual(response["state"], "failed")
        self.assertIn("配置已变化", response["message"])
        self.assertEqual(response["task_issue"]["reason"], "alert_route_changed")

    def test_service_observer_can_follow_evidence_but_cannot_operate_or_assign(self):
        self.raw_catalog["services"][0].update(groups=["prod-oncall", "prod-observer"], event_operators=["prod-oncall"])
        self.save_catalog(self.raw_catalog)
        self.post_alert({"alert_service": "orders", "env": "prod"})
        identifier = self.events()[0]["id"]
        path = f"/events/{identifier}"
        self.assertFalse(self.get(path, "observer").json()["can_operate"])
        self.assertTrue(self.get(path).json()["can_operate"])
        for action in ("pause", "takeover", "resume", "verify", "retry_probe", "retry_verification", "reinvestigate", "rescope", "close", "note"):
            with self.subTest(action=action):
                denied = self.action(identifier, action, user="observer", note="not submitted")
                self.assertEqual(denied.status_code, 403)
                self.assertIn("事件操作权限", denied.json()["detail"])
        client = self.client
        headers = {"Authorization": "Bearer observer"}
        blocked = (("events", {"service": self.prod_id, "question": "check service"}), ("coverage", {"service": self.prod_id}))
        with patch("triage.team_desk.team_coverage") as collect:
            for endpoint, payload in blocked:
                self.assertEqual(client.post("/api/team/" + endpoint, headers=headers, json=payload).status_code, 403)
            collect.assert_not_called()
        watch_id = "0" * 32
        visible = client.post(f"/api/team{path}/progress-watch", headers=headers, json={"watch_id": watch_id, "visible": True})
        self.assertEqual(visible.status_code, 200)
        self.assertTrue(self.run_next())
        report = self.get(path, "observer").json()
        self.assertEqual(report["state"], "complete")
        self.assertTrue(report["investigation"]["evidence"])
        self.assertEqual(report["notes"], [])
        self.assertEqual([entry["action"] for entry in report["audit"]], ["alert_firing"])
        painted = [item["seq"] for item in report["events"] if item.get("written_at")]
        receipt = client.post(f"/api/team{path}/rendered", headers=headers, json={"watch_id": watch_id, "sequences": painted})
        self.assertEqual(receipt.json(), {"recorded": len(painted)})
        pending = {"alert_service": "new-orders-route", "env": "prod", "cluster": "east"}
        self.post_alert(pending, fingerprint="unassigned")
        unbound, = self.get("/events/unassigned", "observer").json()["items"]
        self.assertEqual(self.get(f"/events/{unbound['id']}", "observer").json()["assignment_review"]["targets"], [])
        self.assertEqual(self.assign(unbound["id"], self.prod_id, user="observer").status_code, 403)
        self.assertTrue(self.assign(unbound["id"], self.prod_id).json()["can_operate"])

    def test_operator_can_take_over_assignment_without_replacing_the_running_worker(self):
        self.raw_catalog["services"][0].update(groups=["prod-oncall", "prod-observer"], event_operators=["prod-oncall"])
        self.save_catalog(self.raw_catalog)
        self.post_alert({"alert_service": "orders", "env": "prod"})
        event, = self.events()
        identifier = event["id"]
        path = f"/events/{identifier}"
        claimed = self.action(identifier, "claim_incident", shift_revision=0).json()["shift_assignment"]
        running, lease = self.desk.claim()
        revision = claimed["revision"]
        reason = "继续复测，原值班员已下线。 api_key=fake-credential-value"
        self.assertEqual(self.action(identifier, "take_incident", "observer", shift_revision=revision, note=reason).status_code, 403)
        self.assertEqual(self.action(identifier, "take_incident", "prod-intake", shift_revision=revision, note=" ").status_code, 422)
        self.assertEqual(self.action(identifier, "take_incident", "prod-intake", shift_revision=0, note=reason).status_code, 409)

        moved = self.action(identifier, "take_incident", "prod-intake", shift_revision=revision, note=reason)
        self.assertEqual(moved.status_code, 200, moved.text)
        self.assertEqual(moved.json()["state"], "running")
        shift = moved.json()["shift_assignment"]
        self.assertEqual(shift["owner"], "lead@example")
        self.assertEqual(shift["takeover"]["previous_owner"], "oncall@example")
        self.assertNotIn("fake-credential-value", moved.text)
        with closing(self.store.connect()) as db:
            current_lease, raw = db.execute("SELECT lease,data FROM team_event WHERE id=?", (identifier,)).fetchone()
        self.assertEqual(current_lease, lease)
        self.assertEqual(json.loads(raw).get("actor"), running.get("actor"))

        offer = self.action(identifier, "offer_handoff", "prod-intake", shift_revision=shift["revision"],
                            note="继续核对失败率").json()["shift_assignment"]
        self.assertEqual(self.action(identifier, "take_incident", shift_revision=offer["revision"], note=reason).status_code, 409)
        accepted = self.action(identifier, "accept_handoff", shift_revision=offer["revision"]).json()["shift_assignment"]
        self.assertEqual(accepted["owner"], "oncall@example")
        audited = next(row for row in self.get(path).json()["audit"] if row["action"] == "take_incident")
        self.assertEqual(audited["details"], shift["takeover"])
        self.assertEqual(audited["actor"], "lead@example")

    def test_handoff_reports_changes_since_offer_and_records_both_owners(self):
        self.post_alert({"alert_service": "orders", "env": "prod"})
        event, = self.events()
        identifier = event["id"]
        path = f"/events/{identifier}"
        claimed = self.action(identifier, "claim_incident", shift_revision=0).json()["shift_assignment"]
        sent = self.action(identifier, "offer_handoff", shift_revision=claimed["revision"], note="请接着核对恢复")
        self.assertEqual(sent.status_code, 200, sent.text)
        offer = sent.json()["shift_assignment"]
        self.assertEqual(offer["offered_state"], "queued")
        self.assertEqual(offer["changes_since_offer"], [])

        self.run_next()
        saved = self.action(identifier, "note", note="已完成处置", changed_at=iso(time() - 120))
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(self.action(identifier, "verify").status_code, 200)
        self.run_next()

        arrived = self.get(path, "prod-intake").json()
        change_types = {"state", "investigation", "disposition", "verification"}
        self.assertEqual(set(arrived["shift_assignment"]["changes_since_offer"]), change_types)
        accepted = self.action(identifier, "accept_handoff", "prod-intake", shift_revision=offer["revision"])
        self.assertEqual(accepted.status_code, 200, accepted.text)
        self.assertEqual(accepted.json()["shift_assignment"]["owner"], "lead@example")
        audit = next(row["details"] for row in self.get(path).json()["audit"] if row["action"] == "accept_handoff")
        self.assertEqual((audit["previous_owner"], audit["owner"]), ("oncall@example", "lead@example"))
        self.assertEqual(audit["offered_context"]["state"], "queued")
        self.assertEqual(audit["context"]["verification_id"], arrived["verification_id"])
        self.assertEqual(set(audit["changes_since_offer"]), change_types)

    def test_human_work_queued_before_operator_role_change_stops_before_monitoring(self):
        prod = self.raw_catalog["services"][0]
        prod.update(groups=["prod-oncall", "next-operator"], event_operators=["prod-oncall"])
        self.save_catalog(self.raw_catalog)
        response = self.client.post("/api/team/events", headers={"Authorization": "Bearer prod"},
                                    json={"service": self.prod_id, "question": "check latency"})
        self.assertEqual(response.status_code, 200)
        revision = load_catalog().services[0].revision()
        event, lease = self.desk.claim()
        prod["event_operators"] = ["next-operator"]
        self.save_catalog(self.raw_catalog)
        self.assertEqual(load_catalog().services[0].revision(), revision)
        with patch("triage.pilot_session.LivePrometheus") as live:
            self.desk.execute(event, lease)
            live.assert_not_called()
        detail = self.get(f"/events/{event['id']}").json()
        self.assertEqual(detail["state"], "failed")
        self.assertFalse(detail["can_operate"])
        self.assertIn("事件操作权限已失效", detail["message"])
        self.assertEqual(detail["task_issue"]["reason"], "operator_denied")

    def test_expired_task_session_can_be_resumed_by_an_authorized_operator(self):
        started = self.client.post("/api/team/events", headers={"Authorization": "Bearer prod"},
                                   json={"service": self.prod_id, "question": "check latency"})
        self.assertEqual(started.status_code, 200)
        identifier = started.json()["id"]
        with self.store.write(immediate=True) as db:
            db.execute("UPDATE team_event SET data=json_set(data,'$.actor.expires_at',?) WHERE id=?",
                       (time() - 1, identifier))

        with patch("triage.pilot_session.LivePrometheus") as client:
            self.desk.execute(*self.desk.claim())
            client.assert_not_called()
        stopped = self.get(f"/events/{identifier}").json()
        self.assertEqual(stopped["state"], "failed")
        self.assertEqual(stopped["task_issue"]["reason"], "session_expired")
        self.assertIn("worker_stopped:session_expired", [entry["action"] for entry in stopped["audit"]])

        self.assertEqual(self.action(identifier, "resume").status_code, 200)
        self.run_next()
        finished = self.get(f"/events/{identifier}").json()
        self.assertEqual(finished["state"], "complete")
        self.assertIsNone(finished["task_issue"])
        self.assertIn("worker_stopped:session_expired", [entry["action"] for entry in finished["audit"]])

    def test_retry_reads_only_original_probe_and_updates_recovery_contract(self):
        self.post_alert({"alert_service": "orders", "env": "prod"})
        identifier = self.events()[0]["id"]
        path = f"/events/{identifier}"

        def fail_current(request):
            if "avg(avg_over_time(up" in request.url.params["query"] and float(request.url.params["time"]) > self.started:
                return httpx.Response(503)
            return None

        self.run_next(fail_current)
        old = self.get(path).json()
        original = next(row for row in old["investigation"]["evidence"] if row["probe"] == "scrape")
        self.assertIsNone(original["current"])
        self.assertEqual(original["read_status"]["current"], "failed")
        self.assertEqual(original["baseline"], 100)
        self.assertEqual(self.action(identifier, "retry_probe", "dev", evidence_id=original["id"]).status_code, 404)
        self.assertEqual(self.action(identifier, "retry_probe", evidence_id="O:9999").status_code, 422)
        self.assertEqual(self.action(identifier, "retry_probe", evidence_id=original["id"]).status_code, 200)
        self.assertEqual(self.action(identifier, "retry_probe", evidence_id=original["id"]).status_code, 409)

        def recovered_sample(request):
            number = "91" if float(request.url.params["time"]) > self.started else "13"
            return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector",
                                  "result": [{"metric": {}, "value": [1, number]}]}})

        requests = self.run_next(recovered_sample)
        observed, = requests
        self.assertEqual(observed.url.params["query"], original["query"])
        self.assertAlmostEqual(float(observed.url.params["time"]), original["end"], delta=0.001)
        new = self.get(path).json()
        self.assertEqual(new["state"], "complete")
        self.assertNotEqual(old["result_id"], new["result_id"])
        merged = next(row for row in new["investigation"]["evidence"] if row["id"] == original["id"])
        self.assertEqual((merged["baseline"], merged["current"]), (100, 91))
        self.assertIn(original["id"], new["investigation"]["citations"])
        contract = self.store.get_run(new["result_id"])["ops_recovery"][0]
        self.assertEqual((contract["baseline"], contract["incident"]), (100, 91))
        archived = self.get(path + "/history/" + new["history"][0]["attempt_id"]).json()
        self.assertEqual(archived["investigation"]["evidence"], old["investigation"]["evidence"])

    def test_http_502_can_retry_only_missing_instance_window_and_keeps_attempt_status(self):
        self.post_alert({"alert_service": "orders", "env": "prod", "alertname": "订单接口 502"})
        identifier = self.events()[0]["id"]
        path = f"/events/{identifier}"

        def vector(*rows):
            return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector", "result": [
                {"metric": {"instance": instance}, "value": [1, value]} for instance, value in rows]}})

        def fail_breakdown(request):
            query = request.url.params["query"]
            if "502" not in query:
                return None
            if "by(instance)" not in query:
                return vector(("ignored", "7"))
            if float(request.url.params["time"]) > self.started:
                return httpx.Response(503)
            return vector(("a", "1"), ("b", "2"))

        def report():
            detail = self.get(path).json()
            row = next(item for item in detail["investigation"]["evidence"] if item["probe"] == "http_502")
            return detail, row

        self.run_next(fail_breakdown)
        before, original = report()
        self.assertEqual(before["investigation"]["evidence"][0]["probe"], "http_502")
        self.assertEqual(original["read_status"], {"baseline": "ready", "current": "ready"})
        self.assertEqual(original["instance_read_status"], {"baseline": "ready", "current": "failed"})
        self.assertEqual(self.action(identifier, "retry_probe", evidence_id=original["id"]).status_code, 200)
        rejected, = self.run_next(lambda _: httpx.Response(403))
        self.assertEqual(rejected.url.params["query"], original["instance_query"])
        denied, unchanged = report()
        self.assertEqual(unchanged, original)
        self.assertEqual(denied["result_id"], before["result_id"])
        self.assertEqual(denied["last_retry"]["instance_status"]["current"], "denied")

        self.assertEqual(self.action(identifier, "retry_probe", evidence_id=original["id"]).status_code, 200)
        retried, = self.run_next(lambda _: vector(("a", "6"), ("b", "14")))
        self.assertEqual(retried.url, rejected.url)
        self.assertAlmostEqual(float(retried.url.params["time"]), original["end"], delta=0.001)
        after, updated = report()
        self.assertEqual((updated["baseline"], updated["current"]), (7, 7))
        self.assertEqual(updated["instance_read_status"], {"baseline": "ready", "current": "ready"})
        self.assertEqual(updated["instances"], [{"instance": "b", "baseline": 2, "current": 14},
                                                {"instance": "a", "baseline": 1, "current": 6}])
        self.assertEqual(after["last_retry"]["status"], {"baseline": "not_read", "current": "not_read"})
        self.assertEqual(self.action(identifier, "retry_probe", evidence_id=original["id"]).status_code, 422)

    def test_scrape_instance_readings_are_offered_for_retry_when_aggregate_is_saved(self):
        self.raw_catalog["services"][0]["recovery"][0]["per_instance"] = True
        self.save_catalog(self.raw_catalog)
        self.post_alert({"alert_service": "orders", "env": "prod", "alertname": "实例掉线"})
        event, = self.events()
        identifier = event["id"]
        path = f"/events/{identifier}"

        def instance_read(request, *, denied):
            query = request.url.params["query"]
            if "by(instance)" not in query:
                return None
            if denied and "avg_over_time" in query and float(request.url.params["time"]) > self.started:
                return httpx.Response(403)
            value = "20" if "count_over_time" in query else "100"
            return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector",
                "result": [{"metric": {"instance": "api-a"}, "value": [1, value]}]}})

        self.run_next(lambda request: instance_read(request, denied=True))
        before = self.get(path).json()
        original = next(row for row in before["investigation"]["evidence"] if row["probe"] == "scrape")
        self.assertEqual(original["read_status"], {"baseline": "ready", "current": "ready"})
        self.assertEqual(original["instance_read_status"], {"baseline": "ready", "current": "denied"})
        self.assertIn(original["id"], before["retryable_evidence"])
        self.assertEqual(self.action(identifier, "retry_probe", evidence_id=original["id"]).status_code, 200)
        requests = self.run_next(lambda request: instance_read(request, denied=False))
        self.assertEqual({request.url.params["time"] for request in requests}, {f"{original['end']:.3f}"})
        self.assertTrue(all("by(instance)" in request.url.params["query"] for request in requests))
        after = self.get(path).json()
        updated = next(row for row in after["investigation"]["evidence"] if row["id"] == original["id"])
        self.assertEqual(updated["read_status"], original["read_status"])
        self.assertEqual(updated["instance_read_status"], {"baseline": "ready", "current": "ready"})
        self.assertNotIn(original["id"], after["retryable_evidence"])

    def test_rescope_keeps_previous_report_in_history_and_invalidates_active_verification(self):
        self.post_alert({"alert_service": "orders", "env": "prod"})
        identifier = self.events()[0]["id"]
        path = f"/events/{identifier}"
        self.run_next()
        self.action(identifier, "note", note="record change", changed_at=iso(time() - 180))
        self.assertEqual(self.action(identifier, "verify").status_code, 200)
        self.run_next()
        old = self.get(path).json()
        self.assertEqual(old["recovery_status"], "recovered")
        change = {"at": iso(self.started + 240), "window": "2m", "baseline_offset": "8m"}
        self.assertEqual(self.action(identifier, "rescope", "dev", **change).status_code, 404)
        self.assertEqual(self.action(identifier, "rescope", **{**change, "baseline_offset": "1m"}).status_code, 422)
        self.assertEqual(self.action(identifier, "rescope", **change).status_code, 200)
        pending = self.get(path).json()
        self.assertIsNone(pending["verification"])
        self.assertIsNone(pending["investigation"])
        self.assertEqual(self.action(identifier, "close").status_code, 409)
        history = path + "/history/" + pending["history"][0]["attempt_id"]
        self.assertEqual(self.get(history, "dev").status_code, 404)
        original = self.get(history).json()
        self.assertTrue(original["archived"])
        self.assertEqual(original["verification"], old["verification"])
        reads = self.run_next()
        self.assertTrue(any("[120s]" in request.url.params["query"] for request in reads))
        latest = self.get(path).json()
        self.assertEqual(latest["investigation"]["window_seconds"], 120)
        self.assertEqual(latest["investigation"]["baseline_offset_seconds"], 480)
        self.assertEqual(latest["notes"], old["notes"])

    def test_paused_event_retries_failed_probe_and_resumes_saved_evidence(self):
        self.post_alert({"alert_service": "orders", "env": "prod"})
        identifier = self.events()[0]["id"]
        path = f"/events/{identifier}"
        original_progress = self.desk.progress
        was_paused = False

        def pause_after_first_read(event_id, lease, changes=None, **options):
            nonlocal was_paused
            outcome = original_progress(event_id, lease, changes, **options)
            if options.get("usable_evidence") and not was_paused:
                was_paused = True
                self.assertEqual(self.action(identifier, "pause").status_code, 200)
            return outcome

        def fail_current(request):
            if "avg(avg_over_time(up" in request.url.params["query"] and float(request.url.params["time"]) > self.started:
                return httpx.Response(503)
            return None

        with patch.object(self.desk, "progress", side_effect=pause_after_first_read):
            self.run_next(fail_current)
        paused = self.get(path).json()
        self.assertEqual(paused["state"], "paused")
        failed = next(row for row in paused["draft_evidence"] if row["probe"] == "scrape")
        self.assertIsNone(failed["current"])
        self.assertEqual(self.action(identifier, "retry_probe", evidence_id=failed["id"]).status_code, 200)
        self.assertEqual(len(self.run_next()), 1)
        after = self.get(path).json()
        self.assertEqual(after["state"], "paused")
        self.assertIsNone(after["investigation"])
        self.assertEqual(next(row for row in after["draft_evidence"] if row["id"] == failed["id"])["current"], 100)
        self.assertEqual(self.action(identifier, "resume").status_code, 200)
        retained = {row["query"] for row in paused["draft_evidence"]}
        self.assertFalse(retained & {request.url.params["query"] for request in self.run_next()})
        done = self.get(path).json()
        self.assertEqual(done["state"], "complete")
        self.assertEqual(next(row for row in done["investigation"]["evidence"] if row["id"] == failed["id"])["current"], 100)

    def test_queued_probe_can_pause_and_running_probe_finishes_into_handoff(self):
        self.post_alert({"alert_service": "orders", "env": "prod"})
        identifier = self.events()[0]["id"]
        path = f"/events/{identifier}"

        def fail_current(request):
            if "avg(avg_over_time(up" in request.url.params["query"] and float(request.url.params["time"]) > self.started:
                return httpx.Response(503)
            return None

        self.run_next(fail_current)
        report = self.get(path).json()
        original = next(row for row in report["investigation"]["evidence"] if row["probe"] == "scrape")
        self.assertIsNone(original["current"])
        self.assertEqual(self.action(identifier, "retry_probe", evidence_id=original["id"]).status_code, 200)
        paused = self.action(identifier, "pause").json()
        self.assertEqual((paused["state"], paused["resume_work"], paused["pending_retry_id"]),
                         ("paused", "retry", original["id"]))
        self.assertIsNone(self.desk.claim())
        self.assertEqual(self.action(identifier, "resume").json()["state"], "retry_queued")

        def take_over(_):
            self.assertEqual(self.action(identifier, "takeover").json()["state"], "pausing")

        request, = self.run_next(take_over)
        self.assertEqual(request.url.params["query"], original["query"])
        after = self.get(path).json()
        self.assertEqual(after["state"], "human")
        self.assertIsNone(after["pending_retry_id"])
        self.assertIsNone(after["resume_work"])
        self.assertEqual(after["last_retry"]["outcome"], "updated")
        updated = next(row for row in after["investigation"]["evidence"] if row["id"] == original["id"])
        self.assertEqual(updated["current"], 100)
        self.assertIsNone(self.desk.claim())

    def test_retry_refuses_changed_prometheus_endpoint_without_query(self):
        self.post_alert({"alert_service": "orders", "env": "prod"})
        identifier = self.events()[0]["id"]
        path = f"/events/{identifier}"
        self.run_next(lambda _: httpx.Response(503))
        before = self.get(path).json()
        failed = before["investigation"]["evidence"][0]
        self.assertEqual(self.action(identifier, "retry_probe", evidence_id=failed["id"]).status_code, 200)
        self.env["TEST_PROM"] = "https://new-prometheus.invalid"
        self.assertEqual(self.run_next(), [])
        after = self.get(path).json()
        self.assertEqual(after["result_id"], before["result_id"])
        self.assertEqual(after["last_retry"]["outcome"], "failed")
        self.assertIn("数据源地址", after["message"])

    def test_knowledge_permissions_batch_deduplication_and_revision(self):
        body = {"name": "Order Private Zeta", "body": "Order Private Zeta：核对抓取。api_key=private-test",
                "tags": "OrderPrivateZeta", "service_id": self.prod_id, "domain": "monitoring"}
        self.assertEqual(self.knowledge(user="prod", **body).status_code, 403)
        self.assertEqual(self.knowledge(**{**body, "service_id": self.dev_id}).status_code, 404)
        self.assertEqual(self.knowledge(**{**body, "url": "https://manual.invalid/?access_token=private"}).status_code, 422)
        self.assertEqual(self.knowledge("/import", documents=[body, {**body, "service_id": self.dev_id}]).status_code, 404)
        self.assertEqual(self.get("/settings", "prod").json()["knowledge"], [])
        batch = self.knowledge("/import", documents=[body, {**body, "name": "Renamed"}]).json()
        doc, = batch["created"]
        self.assertEqual(batch["skipped"], ["Renamed"])
        self.assertEqual(doc["environment"], "prod")
        self.assertNotIn("private-test", doc["body"])
        self.assertEqual(self.get("/settings", "dev").json()["knowledge"], [])
        self.assertEqual(self.get("/settings", "prod").json()["knowledge"][0]["id"], doc["id"])
        result = self.knowledge("/search", user="prod", service_id=self.prod_id, question="OrderPrivateZeta").json()
        self.assertTrue(result["matches"][0]["id"].startswith("KB:team:"))
        self.assertEqual(self.knowledge("/search", user="dev", service_id=self.prod_id, question="OrderPrivateZeta").status_code, 404)
        wrong_scope = self.knowledge("/search", user="dev", service_id=self.dev_id, question="OrderPrivateZeta")
        self.assertFalse(any(item.get("private") for item in wrong_scope.json()["matches"]))
        fields = {key: value for key, value in doc.items() if key != "id"}
        self.assertEqual(self.knowledge("/" + doc["id"], **{**fields, "enabled": False}).status_code, 200)
        self.assertEqual(self.knowledge("/" + doc["id"], **fields).status_code, 409)
        current = self.knowledge("/search", user="prod", service_id=self.prod_id, question="OrderPrivateZeta").json()
        self.assertFalse(any(item.get("private") for item in current["matches"]))
        with closing(self.store.connect()) as db:
            writes = db.execute("SELECT actor,action,revision FROM team_runbook_audit ORDER BY seq").fetchall()
        self.assertEqual(writes, [("editor@example", "imported", 1), ("editor@example", "edited", 2)])

    def test_knowledge_search_filters_filler_and_restores_public_reference_on_disable(self):
        search = {"service_id": self.prod_id, "question": "还有一个问题是缓存查询抖动和 SLOWLOG 增长"}
        public = next(doc for doc in RUNBOOKS if doc["id"] == "RB-REDIS-LATENCY")
        self.assertIn(public["id"], [row["id"] for row in self.knowledge("/search", **search).json()["matches"]])
        for phrase in ("请帮我看下这个问题是什么", "麻烦排查一下这个现象", "what could be causing this"):
            self.assertEqual(self.knowledge("/search", **{**search, "question": phrase}).json()["matches"], [])
        private = {"name": "Production Redis handbook", "body": "SLOWLOG and ProdScopedRedis check",
                   "tags": "SLOWLOG ProdScopedRedis", "domain": "redis", "service_id": self.prod_id, "url": public["url"]}
        doc = self.knowledge(**private).json()
        scoped = self.knowledge("/search", **search).json()["matches"]
        self.assertTrue(any(row.get("private") for row in scoped))
        self.assertNotIn(public["id"], [row["id"] for row in scoped])
        other = self.knowledge("/search", user="dev", **{**search, "service_id": self.dev_id}).json()["matches"]
        self.assertIn(public["id"], [row["id"] for row in other])
        self.assertFalse(any(row.get("private") for row in other))
        update = {**private, "revision": doc["revision"], "enabled": False}
        self.assertEqual(self.knowledge("/" + doc["id"], **update).status_code, 200)
        restored = self.knowledge("/search", **search).json()["matches"]
        self.assertIn(public["id"], [row["id"] for row in restored])
        self.assertFalse(any(row.get("private") for row in restored))

    def test_knowledge_cited_for_its_service_and_excluded_from_model_by_default(self):
        self.raw_catalog["services"][0]["alert_investigation"]["model"] = True
        self.save_catalog(self.raw_catalog)
        body = {"name": "OrdersKeywordZeta", "body": "OrdersKeywordZeta 采集断连时检查上游网关。",
                "tags": "OrdersKeywordZeta", "service_id": self.prod_id, "domain": "monitoring"}
        self.assertEqual(self.knowledge(**body).status_code, 200)
        self.post_alert({"alert_service": "orders", "env": "prod", "alertname": "OrdersKeywordZeta"})
        planner = lambda model, question, books, candidates, state, limit, **kwargs: (candidates[:limit], "核对已授权的监控信号")
        with patch("triage.pilot_session.configured_model", return_value=object()), patch(
                "triage.ops_workflow.select_probes", side_effect=planner) as selected, patch(
                "triage.ops_workflow.prioritize", side_effect=ValueError("Use deterministic ranking")):
            self.run_next()
        self.assertTrue(selected.called)
        for call in selected.call_args_list:
            self.assertFalse(any(book.get("private") for book in call.args[2]))
        result = self.get("/events/" + self.events()[0]["id"]).json()["investigation"]
        self.assertEqual(result["runbooks"][0]["title"], body["name"])

    def test_invalid_model_client_configuration_still_collects_evidence(self):
        self.raw_catalog["services"][0]["alert_investigation"]["model"] = True
        self.save_catalog(self.raw_catalog)
        self.post_alert({"alert_service": "orders", "env": "prod"}, fingerprint="invalid-model-client")
        identifier = self.events()[0]["id"]
        client_error = httpx.InvalidURL("private-token-from-model-configuration")
        with patch("triage.pilot_session.configured_model", side_effect=client_error):
            reads = self.run_next()

        response = self.get(f"/events/{identifier}")
        self.assertEqual(response.status_code, 200, response.text)
        event = response.json()
        self.assertEqual(event["state"], "complete")
        self.assertTrue(reads)
        self.assertTrue(event["investigation"]["evidence"])
        self.assertTrue(event["can_continue_evidence"])
        self.assertEqual(event["model_calls"], [])
        execution = event["investigation"]["model_execution"]
        self.assertEqual(execution["query_selection"], "rules")
        self.assertEqual(execution["fallbacks"], [{"phase": "setup", "outcome": "invalid_configuration"}])
        self.assertEqual(self.store.get_run(event["result_id"])["planner"], "local_fallback")
        self.assertTrue(any(row.get("model_fallback") == execution["fallbacks"][0] for row in event["events"]))
        self.assertNotIn("private-token-from-model-configuration", response.text)

        now = time()
        for flow_id, scope, started in (("dev-model-missing", self.dev_id, now),
                                        ("old-model-missing", self.prod_id, now - 1000)):
            self.store.start_flow(flow_id, "orders", "调查", started, scope=scope)
            self.store.append_flow_event(flow_id, {"model_fallback": {"phase": "setup", "outcome": "not_configured"}})
        operations = self.get("/operations").json()
        expected = {"reason": "invalid_configuration", "count": 1}
        self.assertEqual(operations["model_setup_issues"], [expected])
        self.assertEqual(operations["model_failures"], [])
        prod, = operations["services"]
        issue, = prod["model_setup_issues"]
        self.assertEqual(issue["event_id"], identifier)
        self.assertEqual(issue["reason"], expected["reason"])
        self.assertNotIn(self.dev_id, json.dumps(operations))
        dev, = self.get("/operations", "dev").json()["services"]
        self.assertEqual(dev["id"], self.dev_id)
        self.assertNotIn("event_id", dev["model_setup_issues"][0])
        payload = prometheus_payload(self.store)
        self.assertIn(b'opsdesk_model_setup_issues{reason="invalid_configuration"} 1.0', payload)
        self.assertIn(b'opsdesk_model_setup_issues{reason="not_configured"} 1.0', payload)

    def test_model_timeout_rate_limit_and_bad_output_use_rules_and_record_distinct_outcomes(self):
        self.raw_catalog["services"][0]["alert_investigation"]["model"] = True
        self.save_catalog(self.raw_catalog)
        request = httpx.Request("POST", "https://model.invalid")
        failures = {
            "timeout": APITimeoutError(request),
            "rate_limited": RateLimitError("secret-not-for-output",
                                          response=httpx.Response(429, headers={"Retry-After": "120"}, request=request),
                                          body=None),
            "invalid_output": None,
        }
        for kind, failure in failures.items():
            with self.subTest(kind=kind):
                model = EvidencePlanner(failure, malformed=kind == "invalid_output")
                self.post_alert({"alert_service": "orders", "env": "prod"}, fingerprint=kind)
                with patch("triage.pilot_session.configured_model", return_value=model):
                    self.run_next()
                identifier = self.events()[0]["id"]
                detail = self.get(f"/events/{identifier}").json()
                self.assertEqual(detail["state"], "complete")
                self.assertTrue(detail["investigation"]["evidence"])
                self.assertTrue(any(entry["operation"] == "model_unavailable" for entry in detail["events"]))
                execution = detail["investigation"]["model_execution"]
                self.assertEqual(execution["query_selection"], "rules")
                attempts = 2 if kind == "timeout" else 1
                self.assertEqual([(row["phase"], row["outcome"]) for row in execution["fallbacks"]],
                                 [("query_selection", kind)] * attempts)
                fallback = execution["fallbacks"][0]
                rule_choice = next(entry for entry in detail["events"] if entry["operation"] == "select_ops_probes"
                                   and entry["round"] == fallback["round"])
                self.assertTrue(rule_choice["query_titles"])
                self.assertNotIn(" · 超时", rule_choice["detail"])
                self.assertEqual([item["outcome"] for item in detail["model_calls"]], [kind] * attempts)
                self.assertEqual(execution["recoveries"], [])
                self.assertEqual(detail["model_calls"][0]["input_tokens"], 6 if kind == "invalid_output" else None)
                self.assertNotIn("secret-not-for-output", json.dumps(detail))

    def test_model_after_timeout_resumes_selection_using_new_rule_evidence_after_pause(self):
        self.raw_catalog["services"][0]["alert_investigation"]["model"] = True
        self.save_catalog(self.raw_catalog)
        self.post_alert({"alert_service": "orders", "env": "prod"}, fingerprint="transient-model")
        event, = self.events()
        path = f"/events/{event['id']}"
        prompts = []
        request = httpx.Request("POST", "https://model.invalid")

        class IntermittentPlanner(EvidencePlanner):
            def invoke(self, messages):
                data = json.loads(messages[-1].content)
                if "available" in data:
                    prompts.append(data)
                    if len(prompts) == 1:
                        raise APITimeoutError(request)
                return super().invoke(messages)

        progress = self.desk.progress
        paused = False

        def pause_after_timeout(event_id, lease, changes=None, **options):
            nonlocal paused
            result = progress(event_id, lease, changes, **options)
            if not paused and len(prompts) == 1:
                paused = True
                self.assertEqual(self.action(event_id, "pause").status_code, 200)
            return result

        with patch("triage.pilot_session.configured_model", return_value=IntermittentPlanner()):
            with patch.object(self.desk, "progress", side_effect=pause_after_timeout):
                self.run_next()
            self.assertEqual(self.get(path).json()["state"], "paused")
            self.assertEqual(self.action(event["id"], "resume").status_code, 200)
            self.run_next()
        detail = self.get(path).json()
        self.assertEqual(detail["state"], "complete")
        first, recovered = prompts[:2]
        ids_before = {row["id"] for row in first["observed"]}
        ids_after = {row["id"] for row in recovered["observed"]}
        self.assertTrue(ids_before < ids_after)
        self.assertFalse(ids_after & recovered["available"].keys())
        execution = detail["investigation"]["model_execution"]
        self.assertEqual(execution["query_selection"], "model")
        self.assertEqual(execution["recoveries"][0]["phase"], "query_selection")
        self.assertEqual([item["outcome"] for item in detail["model_calls"][:2]], ["timeout", "ok"])
        self.assertEqual(sum(row["operation"] == "model_retry" for row in detail["events"]), 1)

    def test_model_budget_and_token_pricing_survive_pause_and_resume(self):
        policy = self.raw_catalog["services"][0]["alert_investigation"]
        policy.update(model=True, max_model_calls=1)
        self.save_catalog(self.raw_catalog)
        self.post_alert({"alert_service": "orders", "env": "prod"})
        identifier = self.events()[0]["id"]
        path = f"/events/{identifier}"
        progress = self.desk.progress
        paused = False
        planner = EvidencePlanner()

        def pause_after_model_call(event_id, lease, changes=None, **options):
            nonlocal paused
            result = progress(event_id, lease, changes, **options)
            if not paused and planner.calls:
                paused = True
                self.assertEqual(self.action(identifier, "pause").status_code, 200)
            return result

        with patch("triage.pilot_session.configured_model", return_value=planner), patch.dict(os.environ, {
                "TRIAGE_MODEL_INPUT_USD_PER_MTOK": "2", "TRIAGE_MODEL_OUTPUT_USD_PER_MTOK": "4"}):
            with patch.object(self.desk, "progress", side_effect=pause_after_model_call):
                self.run_next()
            self.assertEqual(self.get(path).json()["state"], "paused")
            self.assertEqual(self.action(identifier, "resume").status_code, 200)
            self.run_next()
        result = self.get(path).json()
        self.assertEqual(result["state"], "complete")
        self.assertEqual(planner.calls, 1)
        call, = result["model_calls"]
        self.assertEqual((call["outcome"], call["input_tokens"], call["output_tokens"]), ("ok", 120, 30))
        self.assertAlmostEqual(call["estimated_usd"], 0.00036)
        self.assertTrue(any("上限" in entry["detail"] for entry in result["events"]))
        metrics = prometheus_payload(self.store).decode("utf-8")
        for name in ("opsdesk_model_tokens_total", "opsdesk_model_estimated_usd_total", "opsdesk_model_call_seconds_count",
                     "opsdesk_data_probe_seconds_count", "opsdesk_investigation_seconds_count"):
            self.assertIn(name, metrics)

    def test_model_investigates_early_with_a_full_recovery_profile(self):
        scope = self.raw_catalog["services"][0]
        scope["alert_investigation"]["model"] = True
        required = (("ttft", "ttft_samples"), ("engine_p95", "engine_samples"), ("gateway_p95", "gateway_samples"),
                    ("prefill_p95", "prefill_samples"))
        scope["recovery_profile"] = "inference"
        scope["recovery"] = [{"probe": probe, "sample_probe": samples, "min_samples": 20} for probe, samples in required]
        self.save_catalog(self.raw_catalog)
        self.post_alert({"alert_service": "orders", "env": "prod", "alertname": "首字延迟异常"})
        identifier = self.events()[0]["id"]
        requests = []

        class EarlyPlanner(EvidencePlanner):
            def invoke(self, messages):
                data = json.loads(messages[-1].content)
                requests.append(data)
                choices = {probe: key for key, (_, probe) in data["available"].items()}
                probes = ("arrival_rps", "cache_reuse") if len(requests) == 1 else ("engine_ready",)
                return AIMessage(content="", tool_calls=[{"name": self.tool, "id": "adaptive",
                    "args": {"probes": [choices[probe] for probe in probes],
                             "reason": "核对入口负载和缓存复用"}}])

        with patch("triage.pilot_session.configured_model", return_value=EarlyPlanner()):
            self.run_next()
        event = self.get(f"/events/{identifier}").json()
        self.assertEqual(event["state"], "complete")
        first, second = requests
        self.assertIn("engine_p95", {row["probe"] for row in first["observed"]})
        self.assertIn("cache_reuse", {row["probe"] for row in second["observed"]})
        adaptive = [row for row in event["events"] if row["operation"] == "select_ops_probes" and row["selected_by"] == "model"]
        self.assertEqual([(row["round"], len(row["query_ids"]), len(row["model_query_ids"])) for row in adaptive],
                         [(2, 2, 2), (3, 3, 1)])
        by_id = {row["id"]: row["probe"] for row in event["investigation"]["evidence"]}
        self.assertTrue({key for pair in required for key in pair} <= set(by_id.values()))
        with closing(self.store.connect()) as db:
            result_id, = db.execute("SELECT json_extract(data,'$.result_id') FROM team_event WHERE id=?", (identifier,)).fetchone()
        _, applied = model_queries(self.store.get_run(result_id))
        self.assertEqual({by_id[identifier] for _, identifier in applied}, {"arrival_rps", "cache_reuse", "engine_ready"})

    def test_live_planner_checks_prefill_context_after_separate_traffic_and_decode_findings(self):
        self.raw_catalog["services"][0]["alert_investigation"]["model"] = True
        self.save_catalog(self.raw_catalog)
        self.post_alert({"alert_service": "orders", "env": "prod", "alertname": "推理首字延迟异常"})
        identifier = self.events()[0]["id"]
        plans = [
            (("arrival_rps", "prefill_p95", "prefill_samples"), ["traffic", "prefill"]),
            (("itl_p95", "itl_samples", "ttft"), ["decode", "first_token"]),
            (("cache_reuse", "engine_p95", "engine_samples"), ["prefill", "inference"]),
        ]
        prefills = []
        requests_seen = []

        class ComparingPlanner(EvidencePlanner):
            def invoke(self, messages):
                data = json.loads(messages[-1].content)
                if "available" in data:
                    probes, focus = plans[len(requests_seen)]
                    candidates = {parts[1]: key for key, parts in data["available"].items()}
                    references = list(prefills)
                    if len(requests_seen) == 1:
                        references = []
                    prefills[:] = [key for key, item in data["available"].items() if item[1] == "prefill_p95"] or prefills
                    requests_seen.append(data)
                    reply = {"probes": [candidates[probe] for probe in probes], "reason": "unsupported_model_claim",
                             "focus": focus, "evidence": references}
                else:
                    reply = {"primary": "prefill", "support": prefills, "follow_up": "inference", "action": "check_cache_routing"}
                return AIMessage(content="", tool_calls=[{"name": self.tool, "args": reply, "id": "model"}])

        def samples(request):
            query = request.url.params["query"]
            current = float(request.url.params["time"]) > self.started
            if "_count" in query:
                measured = 80
            elif "triage_inference_arrivals_total" in query:
                measured = 70 if current else 20
            elif "request_prefill_time_seconds_bucket" in query:
                measured = 400 if current else 60
            elif "inter_token_latency_seconds_bucket" in query:
                measured = 18
            elif "prefix_cache_hits_total" in query:
                measured = 40 if current else 90
            else:
                return None
            return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector",
                                      "result": [{"metric": {}, "value": [1, str(measured)]}]}})

        with patch("triage.pilot_session.configured_model", return_value=ComparingPlanner()):
            self.run_next(samples)
        detail = self.get(f"/events/{identifier}").json()
        self.assertEqual(detail["state"], "complete")
        results = {item["domain"]: item for item in detail["investigation"]["hypotheses"]}
        self.assertEqual(results["prefill"]["support"], prefills)
        self.assertTrue(results["prefill"]["context"])
        self.assertEqual(results["traffic"]["status"], "supported")
        self.assertEqual(results["decode"]["status"], "narrowed")
        plan = detail["investigation"]["operator_plan"]
        self.assertEqual(plan["primary"]["id"], "check_cache_routing")
        self.assertEqual(plan["primary"]["evidence"], prefills)
        self.assertEqual(plan["primary"]["context"], results["prefill"]["context"])
        self.assertEqual(plan["follow_up"]["domain"], "inference")
        self.assertTrue(any(entry["operation"] == "ops_priorities_validated" for entry in detail["events"]))
        self.assertNotIn("unsupported_model_claim", json.dumps(detail))

        class PriorityTimeoutPlanner(ComparingPlanner):
            def invoke(self, messages):
                if "available" not in json.loads(messages[-1].content):
                    raise APITimeoutError(httpx.Request("POST", "https://model.invalid"))
                return super().invoke(messages)

        requests_seen.clear()
        prefills.clear()
        self.post_alert({"alert_service": "orders", "env": "prod", "alertname": "推理首字延迟异常"}, fingerprint="priority-timeout")
        with patch("triage.pilot_session.configured_model", return_value=PriorityTimeoutPlanner()):
            self.run_next(samples)
        failed = next(event for event in self.events() if event["id"] != identifier)
        detail = self.get(f"/events/{failed['id']}").json()
        execution = detail["investigation"]["model_execution"]
        self.assertEqual(execution, {"query_selection": "model", "action_priority": "rules",
                                     "fallbacks": [{"phase": "action_priority", "outcome": "timeout"}], "recoveries": []})
        self.assertTrue(detail["investigation"]["operator_plan"]["primary"]["evidence"])

    def test_experience_requires_confirmed_recovery_and_is_scoped_revocable_and_private(self):
        title = "订单接口 502 和 queuebacklog"
        labels = {"alert_service": "orders", "env": "prod", "alertname": title}
        data = {"operation": "confirm", "summary": title, "conditions": "queuebacklog 伴随订单接口 502",
                "note": "调整上游连接，password=secret-for-redaction 后完成复测"}
        self.post_alert(labels)
        identifier = self.events()[0]["id"]
        self.run_next()
        prior = self.get(f"/events/{identifier}").json()["result_id"]
        self.store.approve(prior, "旧版批准记录缺少团队事件确认")
        self.assertEqual(self.experience(identifier, **data).status_code, 409)
        self.assertEqual(self.action(identifier, "note", note="已处理连接", changed_at=iso(time() - 120)).status_code, 200)
        self.assertEqual(self.action(identifier, "verify").status_code, 200)
        self.run_next()
        self.assertEqual(self.experience(identifier, **data).status_code, 409)
        self.assertEqual(self.action(identifier, "close").status_code, 200)
        self.assertEqual(self.experience(identifier, "prod", **data).status_code, 403)
        self.assertEqual(self.experience(identifier, "dev", **data).status_code, 404)
        catalog = load_catalog()
        prod, dev = catalog.services
        self.assertEqual(recall_experience(self.store, prod, title), [])

        response = self.experience(identifier, **data)
        self.assertEqual(response.status_code, 200, response.text)
        approved, = response.json()["experience_history"]
        self.assertEqual(approved["confirmed_by"], "editor@example")
        self.assertIn("[已脱敏]", approved["note"])
        self.assertNotIn("secret-for-redaction", approved["note"])
        self.assertEqual(approved["result_id"], prior)
        self.assertTrue(approved["verification_id"])
        self.assertEqual(self.experience(identifier, **data).status_code, 409)
        self.assertEqual(recall_experience(self.store, dev, title), [])
        self.assertEqual(recall_experience(self.store, prod, "HTTP 服务告警 网络丢包"), [])

        sent = []

        class RecordingPlanner(EvidencePlanner):
            def invoke(self, messages):
                sent.append(json.loads(messages[-1].content))
                return super().invoke(messages)

        scope_config = self.raw_catalog["services"][0]
        scope_config["alert_investigation"]["model"] = True
        for enabled in (False, True):
            scope_config["experience_model_context"] = enabled
            self.save_catalog(self.raw_catalog)
            sent.clear()
            self.post_alert(labels, fingerprint=f"new-{enabled}")
            investigation_id = self.events()[0]["id"]
            with patch("triage.pilot_session.configured_model", return_value=RecordingPlanner()):
                self.run_next()
            target = self.get(f"/events/{investigation_id}").json()
            self.assertTrue(sent)
            self.assertEqual(any(bool(message.get("past_experience")) for message in sent), enabled)
            self.assertNotIn("editor@example", json.dumps(sent))
            self.assertNotIn("secret-for-redaction", json.dumps(sent))
            used, = target["related_experience"]
            self.assertEqual(used["event_id"], identifier)
            self.assertTrue(used["active"])
            self.assertNotIn(used["id"], target["investigation"]["citations"])

        sent.clear()
        self.post_alert(labels, fingerprint="pause-before-reading")
        paused_id = self.events()[0]["id"]
        progress = self.desk.progress
        paused = False

        def pause_after_model_choice(event_id, lease, changes=None, **options):
            nonlocal paused
            result = progress(event_id, lease, changes, **options)
            if sent and not paused:
                paused = True
                self.assertEqual(self.action(paused_id, "pause").status_code, 200)
            return result

        with patch("triage.pilot_session.configured_model", return_value=RecordingPlanner()), patch.object(
                self.desk, "progress", side_effect=pause_after_model_choice):
            self.run_next()
        paused_url = f"/events/{paused_id}"
        paused_event = self.get(paused_url).json()
        self.assertEqual(paused_event["state"], "paused")
        self.assertTrue(paused_event["related_experience"][0]["active"])
        self.assertTrue(sent[0]["past_experience"])

        request = {"operation": "withdraw", "experience_id": approved["id"], "reason": "连接池条件已调整"}
        self.assertEqual(self.experience(identifier, "prod", **request).status_code, 403)
        response = self.experience(identifier, **request)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["experience_history"][0]["status"], "withdrawn")
        self.assertEqual(response.json()["experience_history"][0]["withdrawn_by"], "editor@example")
        target = self.get(f"/events/{investigation_id}").json()
        self.assertFalse(target["related_experience"][0]["active"])
        self.assertEqual(recall_experience(self.store, prod, title), [])
        self.assertEqual(self.action(paused_id, "resume").status_code, 200)
        sent.clear()
        with patch("triage.pilot_session.configured_model", return_value=RecordingPlanner()):
            self.run_next()
        self.assertTrue(sent)
        self.assertFalse(any("past_experience" in message for message in sent))
        resumed = self.get(paused_url).json()
        self.assertEqual(resumed["state"], "complete")
        self.assertEqual(resumed["related_experience"], [])
        preserved = {record["id"]: record for record in resumed["investigation"]["evidence"]}
        self.assertTrue(all(preserved[record["id"]] == record for record in paused_event["draft_evidence"]))
        audit = self.get(f"/events/{identifier}").json()["audit"]
        self.assertEqual([entry["action"] for entry in audit][-2:], ["experience_confirmed", "experience_withdrawn"])
        replacement = self.experience(identifier, **data)
        self.assertEqual(replacement.status_code, 200, replacement.text)
        new, old = replacement.json()["experience_history"]
        self.assertNotEqual(new["id"], old["id"])
        scope_config["recovery"][0]["min_samples"] = 4
        self.save_catalog(self.raw_catalog)
        self.assertEqual(recall_experience(self.store, load_catalog().services[0], title), [])
        self.assertEqual(self.get(f"/events/{identifier}").json()["experience_history"][0]["status"], "outdated")

    def test_disabling_team_book_while_paused_stops_its_use_on_resume(self):
        body = {"name": "ZetaInQueue", "body": "ZetaInQueue 问题需要核对采集。", "tags": "ZetaInQueue",
                "service_id": self.prod_id, "domain": "monitoring", "action": "Check historic team flag."}
        doc = self.knowledge(**body).json()
        self.post_alert({"alert_service": "orders", "env": "prod", "alertname": "ZetaInQueue"})
        identifier = self.events()[0]["id"]
        path = f"/events/{identifier}"
        original_progress = self.desk.progress
        paused = False

        def pause_after_read(event_id, lease, changes=None, **options):
            nonlocal paused
            outcome = original_progress(event_id, lease, changes, **options)
            if options.get("usable_evidence") and not paused:
                paused = True
                self.assertEqual(self.action(identifier, "pause").status_code, 200)
            return outcome

        with patch.object(self.desk, "progress", side_effect=pause_after_read):
            self.run_next()
        initial = self.get(path).json()
        self.assertEqual(initial["state"], "paused")
        self.assertTrue(any(event["operation"] == "search_ops_runbooks" and "ZetaInQueue" in event["detail"]
                            for event in initial["events"]))
        update = {key: value for key, value in doc.items() if key != "id"}
        self.assertEqual(self.knowledge("/" + doc["id"], **{**update, "enabled": False}).status_code, 200)
        self.assertEqual(self.action(identifier, "resume").status_code, 200)
        self.run_next()
        finished = self.get(path).json()["investigation"]
        self.assertFalse(any(book.get("private") for book in finished["runbooks"]))
        self.assertFalse(any("historic team flag" in item for item in finished["recommendations"]))

    def test_readonly_knowledge_evaluation_does_not_count_fixtures_toward_acceptance(self):
        book = self.knowledge(name="TestUniqueZeta", tags="TestUniqueZeta", body="TestUniqueZeta 检查监控。",
                              service_id=self.prod_id, domain="monitoring").json()
        reference = "KB:team:" + book["id"]
        dataset = Dataset.model_validate({"cases": [
            {"id": "positive", "origin": "fixture", "service_id": self.prod_id, "question": "TestUniqueZeta",
             "expected_ids": [reference]},
            {"id": "wrong-service", "origin": "fixture", "service_id": self.dev_id, "question": "TestUniqueZeta",
             "forbidden_ids": [reference], "expect_only_public": True},
        ]})
        knowledge = TeamKnowledge(ReadOnlyDatabase(self.store.path), prepare=False)
        report = evaluate_knowledge(dataset, load_catalog(), knowledge)
        self.assertTrue(report["cases"][0]["hit_at_5"])
        self.assertTrue(report["isolation_passed"])
        self.assertEqual(report["recorded_positive_cases"], 0)
        self.assertEqual(report["status"], "insufficient_samples")
