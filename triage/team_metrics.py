"""Low-cardinality telemetry for measuring team workbench acceptance in production."""

import json
from collections import defaultdict
from contextlib import closing
from sqlite3 import OperationalError
from time import time

from prometheus_client import Counter, Histogram
from prometheus_client.core import GaugeMetricFamily

from .ops_sources import PROBE_TITLES
from .pilot_metrics import report_metric_source_issue
from .team_alerts import investigation_outdated, verification_outdated

ALERT_ACK = Histogram("opsdesk_alert_ack_seconds", "Time to authenticate, parse and persist a webhook delivery.",
                      ["provider"], buckets=(0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10), registry=None)
ALERT_OUTCOMES = Counter("opsdesk_alert_notifications", "Alert notification outcomes after a persisted delivery.",
                         ["provider", "outcome"], registry=None)
FIRST_EVIDENCE = Histogram("opsdesk_first_evidence_seconds", "Time from durable event intake to first usable metric.",
                           ["source"], buckets=(1, 3, 5, 10, 20, 30, 60, 120, 300), registry=None)
UI_EVIDENCE_WRITTEN = Counter("opsdesk_ui_evidence_written", "Team evidence records committed for the workbench timeline.",
                              registry=None)
UI_EVIDENCE_DISPLAY = Histogram("opsdesk_ui_evidence_display_seconds",
                                "Upper bound from evidence commit to the first foreground browser paint receipt.",
                                buckets=(0.25, 0.5, 1, 2, 2.5, 3, 4, 5, 10, 30, 60, 120, 600), registry=None)
PROBE_DURATION = Histogram("opsdesk_data_probe_seconds", "Duration and outcome of scoped data probes.",
                           ["datasource", "outcome"], buckets=(0.05, 0.25, 0.5, 1, 2, 5, 10, 20), registry=None)
FLOW_DURATION = Histogram("opsdesk_investigation_seconds", "Duration of a scoped workbench flow attempt.",
                          ["kind", "outcome"], buckets=(1, 3, 5, 10, 20, 30, 60, 120, 300), registry=None)
MODEL_DURATION = Histogram("opsdesk_model_call_seconds", "Duration and outcome of completed model call attempts.",
                           ["phase", "outcome"], buckets=(0.25, 0.5, 1, 2, 5, 10, 22, 30, 60), registry=None)
MODEL_TOKENS = Counter("opsdesk_model_tokens", "Tokens reported by the provider for an OpsDesk model call.",
                       ["direction"], registry=None)
MODEL_ESTIMATED_USD = Counter("opsdesk_model_estimated_usd", "Estimated USD using operator-configured token rates.",
                              ["currency"], registry=None)
MODEL_UNMEASURED = Counter("opsdesk_model_unmeasured_calls", "Completed model calls with missing token or cost information.",
                            ["field"], registry=None)
ACTIVE_STATES = ("queued", "verify_queued", "retry_queued", "running", "verifying", "retrying")
OPERATIONS_WINDOW = 15 * 60
TEAM_SCOPE_WORKERS = 2
RECOVERY_PRIORITY = {"recovered": 0, "insufficient": 1, "not_recovered": 2}
MODEL_SETUP_ISSUES = ("not_configured", "invalid_configuration")

# Register the bounded label sets before the first scrape, so a first failure
# or a one-off charge can appear in rate() after the service has been scraped.
for provider in ("grafana", "alertmanager"):
    ALERT_ACK.labels(provider)
    ALERT_OUTCOMES.labels(provider, "source_truncated")
for source in ("grafana", "alertmanager", "manual"):
    FIRST_EVIDENCE.labels(source)
for datasource in ("prometheus", "loki", "tempo", "grafana"):
    for outcome in ("ready", "empty", "denied", "timeout", "failed", "not_configured", "blocked"):
        PROBE_DURATION.labels(datasource, outcome)
for kind in ("调查", "复测", "单项重试", "接入检查", "试点样本导出"):
    for outcome in ("complete", "failed", "paused"):
        FLOW_DURATION.labels(kind, outcome)
for phase in ("query_selection", "action_priority"):
    for outcome in ("ok", "timeout", "rate_limited", "denied", "connection_error",
                    "api_error", "invalid_output", "internal_error"):
        MODEL_DURATION.labels(phase, outcome)
for direction in ("input", "output"):
    MODEL_TOKENS.labels(direction)
    MODEL_UNMEASURED.labels(direction + "_tokens")
MODEL_ESTIMATED_USD.labels("USD")
MODEL_UNMEASURED.labels("estimated_usd")


def recent_model_setup_issues(db, now, selected=None):
    return db.execute(
        "WITH issues AS (SELECT identity.scope,flow.id,flow.started,event.seq,"
        "json_extract(event.event,'$.model_fallback.outcome') AS reason "
        "FROM live_flow AS flow JOIN flow_identity AS identity ON identity.id=flow.id "
        "JOIN flow_event AS event ON event.flow_id=flow.id WHERE flow.kind='调查' AND flow.started BETWEEN ? AND ? "
        "AND (? IS NULL OR identity.scope IN (SELECT value FROM json_each(?))) "
        "AND json_extract(event.event,'$.model_fallback.phase')='setup'),"
        "ranked AS (SELECT scope,id,started,reason,COUNT(*) OVER (PARTITION BY scope,reason) AS count,"
        "ROW_NUMBER() OVER (PARTITION BY scope,reason ORDER BY started DESC,seq DESC) AS position "
        "FROM issues WHERE reason IN (?,?)) "
        "SELECT scope,reason,count,id,started FROM ranked WHERE position=1 ORDER BY started DESC,id",
        (now - OPERATIONS_WINDOW, now, selected, selected, *MODEL_SETUP_ISSUES)).fetchall()


def team_families(store):
    for metric in (ALERT_ACK, ALERT_OUTCOMES, FIRST_EVIDENCE, UI_EVIDENCE_WRITTEN, UI_EVIDENCE_DISPLAY,
                   PROBE_DURATION, FLOW_DURATION, MODEL_DURATION,
                   MODEL_TOKENS, MODEL_ESTIMATED_USD, MODEL_UNMEASURED):
        yield from metric.collect()
    counts = GaugeMetricFamily("opsdesk_team_events", "Persisted team events by state.", labels=["state"])
    oldest = GaugeMetricFamily("opsdesk_team_oldest_queued_seconds", "Age of the oldest pending investigation.")
    scope_wait = GaugeMetricFamily("opsdesk_team_waiting_for_scope_slot",
                                   "Queued team events whose service already has its maximum active workers.")
    evidence = GaugeMetricFamily("opsdesk_team_evidence_events", "Scoped events with or without a usable metric.",
                                 labels=["outcome"])
    model_pending = GaugeMetricFamily("opsdesk_model_unconfirmed_calls", "Model attempts without a recorded outcome.",
                                      labels=["state"])
    model_setup = GaugeMetricFamily("opsdesk_model_setup_issues", "Investigations started in the last 15 minutes with model setup issues.",
                                    labels=["reason"])
    with closing(store.connect()) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='team_event'").fetchone():
            now = time()
            states = dict.fromkeys(ACTIVE_STATES, 0)
            states.update(db.execute("SELECT state, COUNT(*) FROM team_event GROUP BY state"))
            for state, count in states.items():
                counts.add_metric([state], count)
            (created,) = db.execute("SELECT MIN(json_extract(data,'$.updated')) FROM team_event "
                                    "WHERE state IN ('queued','verify_queued','retry_queued')").fetchone()
            oldest.add_metric([], max(0, now - created) if created is not None else 0)
            waiting, = db.execute(
                "WITH saturated AS (SELECT scope FROM team_event WHERE lease_until>? GROUP BY scope HAVING COUNT(*)>=?) "
                "SELECT COUNT(*) FROM team_event AS queued JOIN saturated USING(scope) "
                "WHERE queued.state IN ('queued','verify_queued','retry_queued')", (now, TEAM_SCOPE_WORKERS),
            ).fetchone()
            scope_wait.add_metric([], waiting)
            for outcome, count in db.execute(
                "SELECT CASE WHEN json_extract(data,'$.first_evidence_at') IS NOT NULL THEN 'observed' "
                "WHEN state IN ('complete','failed','closed') THEN 'missing' ELSE 'pending' END, COUNT(*) "
                "FROM team_event WHERE scope IS NOT NULL GROUP BY 1"
            ):
                evidence.add_metric([outcome], count)
        pending = dict.fromkeys(("running", "stale"), 0)
        pending.update(db.execute("SELECT CASE WHEN at<? THEN 'stale' ELSE 'running' END, COUNT(*) "
                                  "FROM model_audit WHERE outcome='started' GROUP BY 1", (time() - 60,)))
        for state, count in pending.items():
            model_pending.add_metric([state], count)
        setup_totals = dict.fromkeys(MODEL_SETUP_ISSUES, 0)
        for _, reason, count, _, _ in recent_model_setup_issues(db, time()):
            setup_totals[reason] += count
        for reason, count in setup_totals.items():
            model_setup.add_metric([reason], count)
    yield counts
    yield oldest
    yield scope_wait
    yield evidence
    yield model_pending
    yield model_setup


def team_recovery_for_monitor(store):
    from .pilot import load_catalog

    with closing(store.connect()) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='team_event'").fetchone():
            return set(), {}
        rows = db.execute(
            "WITH ranked AS (SELECT scope,id,state,created,ROW_NUMBER() OVER "
            "(PARTITION BY scope ORDER BY (state<>'closed') DESC,created DESC,id DESC) AS position "
            "FROM team_event WHERE scope IS NOT NULL), "
            "visible AS (SELECT * FROM ranked WHERE state<>'closed' OR position=1) "
            "SELECT visible.scope,event.data,runs.result FROM visible JOIN team_event AS event USING(id) LEFT JOIN runs "
            "ON runs.id=json_extract(event.data,'$.verification_id') ORDER BY visible.created DESC,visible.id DESC"
        ).fetchall()
    scopes = {scope for scope, _, _ in rows}
    if not rows:
        return scopes, {}
    try:
        catalog = load_catalog()
    except (OSError, ValueError, OperationalError):
        return scopes, {}
    current_scopes = {scope.id: scope for scope in catalog.services if scope.id in scopes} if catalog else {}
    revisions = {key: scope.revision() for key, scope in current_scopes.items()}
    results = {}
    for scope, data, raw_report in rows:
        revision = revisions.get(scope)
        if revision is None:
            continue
        item = json.loads(data)
        report = json.loads(raw_report) if raw_report else None
        stale = item["state"] != "closed" and (
            item.get("scope_revision") != revision or item.get("continuation")
            or investigation_outdated(item) or verification_outdated(item)
            or report_metric_source_issue(current_scopes[scope], report)
        )
        status = "insufficient"
        evidence = []
        if (not stale and report and item.get("result_id") and report.get("id") == item.get("verification_id")
                and report.get("pilot_scope") == scope and report.get("recovery_of") == item.get("result_id")
                and report.get("catalog_revision") == item.get("scope_revision")
                and report.get("recovery_status") in RECOVERY_PRIORITY
                and report["recovery_status"] == item.get("recovery_status") and report.get("evidence")):
            status = report["recovery_status"]
            evidence = report["evidence"]
        if scope not in results or RECOVERY_PRIORITY[status] > RECOVERY_PRIORITY[results[scope][0]]:
            results[scope] = (status, evidence)
    return scopes, results


def scoped_operations(store, scopes):
    selected = json.dumps(sorted(scopes))
    now = time()
    since = now - OPERATIONS_WINDOW
    waiting_states = "('queued','verify_queued','retry_queued')"
    active_states = "('running','verifying','retrying','pausing')"

    def service_summary():
        return {"queued": 0, "oldest_queued_seconds": None, "active": 0, "workers_expired": 0,
                "failed_events": 0, "waiting_for_scope_slot": 0, "source_failures": [], "model_failures": [],
                "model_setup_issues": [], "attention": {}}

    services = defaultdict(service_summary)
    source_totals, setup_totals = defaultdict(int), defaultdict(int)
    with closing(store.connect()) as db, db:
        db.execute("BEGIN")
        counts = db.execute(
            f"SELECT scope,SUM(state IN {waiting_states}),"
            f"MIN(CASE WHEN state IN {waiting_states} THEN COALESCE(json_extract(data,'$.updated'),created) END),"
            f"SUM(state IN {active_states}),COUNT(CASE WHEN state IN {active_states} AND lease_until<=? THEN 1 END),"
            f"SUM(state='failed'),CASE WHEN COUNT(CASE WHEN lease_until>? THEN 1 END)>=? THEN SUM(state IN {waiting_states}) ELSE 0 END "
            "FROM team_event WHERE scope IN (SELECT value FROM json_each(?)) "
            f"AND (state IN {waiting_states} OR state IN {active_states} OR state='failed') GROUP BY scope",
            (now, now, TEAM_SCOPE_WORKERS, selected))
        for scope, waiting, oldest, active, expired, failed, scope_wait in counts:
            services[scope].update(queued=waiting, oldest_queued_seconds=max(0, round(now - oldest)) if oldest is not None else None,
                                   active=active, workers_expired=expired, failed_events=failed, waiting_for_scope_slot=scope_wait)
        examples = db.execute(
            "WITH attention AS ("
            "SELECT scope,id,state,json_extract(data,'$.title') AS title,COALESCE(json_extract(data,'$.updated'),created) AS updated,"
            f"CASE WHEN state IN {waiting_states} THEN 'queued' WHEN state='failed' THEN 'failed' ELSE 'expired' END AS kind "
            "FROM team_event WHERE scope IN (SELECT value FROM json_each(?)) "
            f"AND (state IN {waiting_states} OR state='failed' OR (state IN {active_states} AND lease_until<=?))), "
            "ranked AS (SELECT *,ROW_NUMBER() OVER (PARTITION BY scope,kind "
            "ORDER BY CASE WHEN kind='failed' THEN -updated ELSE updated END,id) AS rn FROM attention) "
            "SELECT scope,id,state,title,updated,kind FROM ranked WHERE rn=1", (selected, now))
        for scope, event_id, state, title, updated, kind in examples:
            services[scope]["attention"][kind] = {"id": event_id, "state": state, "title": title, "updated_at": updated}
        def linked_event(scope, flow_id):
            row = db.execute(
                "SELECT item.id FROM team_event AS item WHERE item.scope=? "
                "AND EXISTS (SELECT 1 FROM json_each(item.data,'$.flow_ids') WHERE value=?) "
                "ORDER BY item.created DESC LIMIT 1", (scope, flow_id)).fetchone()
            return row[0] if row else None

        sources = db.execute(
            "WITH failures AS (SELECT scope,datasource,outcome,flow_id,at,probe,target_id,baseline_end,current_end,"
            "baseline_outcome,current_outcome,COUNT(*) OVER fault AS total,"
            "ROW_NUMBER() OVER (fault ORDER BY at DESC,seq DESC) AS position "
            "FROM tool_audit WHERE at BETWEEN ? AND ? "
            "AND scope IN (SELECT value FROM json_each(?)) AND outcome IN ('failed','timeout','denied','not_configured','blocked') "
            "WINDOW fault AS (PARTITION BY scope,datasource,outcome)) "
            "SELECT scope,datasource,outcome,total,flow_id,at,probe,target_id,baseline_end,current_end,baseline_outcome,current_outcome "
            "FROM failures WHERE position=1 ORDER BY total DESC,datasource,outcome", (since, now, selected)).fetchall()
        for scope, provider, reason, count, flow_id, at, probe, target, baseline, current, base_result, current_result in sources:
            latest = {"at": at, "probe": probe, "title": PROBE_TITLES.get(probe, probe), "target_id": target,
                      "baseline_end": baseline, "current_end": current, "baseline_outcome": base_result,
                      "current_outcome": current_result, "event_id": linked_event(scope, flow_id)}
            services[scope]["source_failures"].append({"provider": provider, "reason": reason, "count": count, "latest": latest})
            source_totals[provider, reason] += count
        models = db.execute(
            "SELECT flow.scope,model.outcome,COUNT(*) FROM flow_identity AS flow JOIN model_audit AS model ON model.flow_id=flow.id "
            "WHERE flow.scope IN (SELECT value FROM json_each(?)) AND model.at>=? AND model.outcome NOT IN ('ok','started') "
            "GROUP BY flow.scope,model.outcome ORDER BY COUNT(*) DESC,model.outcome", (selected, since)).fetchall()
        for scope, reason, count, flow_id, started in recent_model_setup_issues(db, now, selected):
            issue = {"reason": reason, "count": count, "latest_started_at": started}
            linked = linked_event(scope, flow_id)
            if linked:
                issue["event_id"] = linked
            setup_totals[reason] += count
            services[scope]["model_setup_issues"].append(issue)
    model_totals = defaultdict(int)
    for scope, reason, count in models:
        services[scope]["model_failures"].append({"reason": reason, "count": count})
        model_totals[reason] += count
    totals = {key: sum(service[key] for service in services.values())
              for key in ("queued", "active", "workers_expired", "failed_events", "waiting_for_scope_slot")}
    oldest = max((service["oldest_queued_seconds"] for service in services.values()
                  if service["oldest_queued_seconds"] is not None), default=None)
    return {"at": now, "since": since, "scopes": len(scopes), **totals, "oldest_queued_seconds": oldest,
            "source_failures": [{"provider": key[0], "reason": key[1], "count": count}
                                for key, count in sorted(source_totals.items(), key=lambda entry: (-entry[1], entry[0]))],
            "model_failures": [{"reason": reason, "count": count}
                               for reason, count in sorted(model_totals.items(), key=lambda entry: (-entry[1], entry[0]))],
            "model_setup_issues": [{"reason": reason, "count": count}
                                   for reason, count in sorted(setup_totals.items(), key=lambda entry: (-entry[1], entry[0]))],
            "services": [{"id": scope, **data} for scope, data in sorted(services.items())]}
