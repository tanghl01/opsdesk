"""Score the OpsDesk latency targets from a declared Prometheus scrape window."""

import argparse
import json
import math
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .maintenance import read_only, verify_snapshot
from .prometheus import DEFAULT_URL, LivePrometheus


@dataclass(frozen=True)
class Target:
    metric: str
    seconds: int
    scope_label: str = ""
    scope_values: tuple[str, ...] = ("",)

    @property
    def count(self):
        return self.metric + "_count"

    @property
    def bucket(self):
        return self.metric + "_bucket"


TARGETS = {
    "alert_ack": Target("opsdesk_alert_ack_seconds", 2, "provider", ("grafana", "alertmanager")),
    "first_evidence": Target("opsdesk_first_evidence_seconds", 30, "source", ("grafana", "alertmanager", "manual")),
    "ui_evidence_display": Target("opsdesk_ui_evidence_display_seconds", 3),
}
WRITTEN = "opsdesk_ui_evidence_written_total"
CHUNK_SECONDS = 6 * 3600


@dataclass
class Samples:
    first: float | None = None
    last: float | None = None
    value: float | None = None
    delta: int = 0
    problem: str | None = None

    def add(self, at, value, start, max_gap, health):
        valid = math.isfinite(value) and value >= 0 and value.is_integer()
        problem = None
        if not valid:
            problem = "invalid_sample"
        elif health and value != 1:
            problem = "scrape_failed"
        if at <= start:
            self.first = self.last = at
            self.value, self.problem = value, problem
            return
        self.problem = self.problem or problem
        if self.last is not None:
            if at - self.last > max_gap:
                self.problem = self.problem or "scrape_gap"
            if not health and valid and self.value is not None and math.isfinite(self.value):
                if value < self.value:
                    self.problem = self.problem or "counter_reset"
                else:
                    self.delta += int(value - self.value)
        if self.first is None:
            self.first = at
        self.last, self.value = at, value

    def status(self, start, end, max_gap):
        if self.problem:
            return self.problem
        if self.first is None:
            return "missing_series"
        if self.first > start or self.last <= start or end - self.last > max_gap:
            return "missing_window_boundary"
        return "ready"


def series_keys(instances):
    keys = {("up", instance, "") for instance in instances}
    keys.update((WRITTEN, instance, "") for instance in instances)
    for target in TARGETS.values():
        keys.update((metric, instance, scope) for metric in (target.count, target.bucket)
                    for instance in instances for scope in target.scope_values)
    return keys


def selector(metric, job, instances, bucket=None):
    names = "|".join(re.escape(instance) for instance in instances)
    labels = [f'job={json.dumps(job, ensure_ascii=False)}', f'instance=~{json.dumps(names, ensure_ascii=False)}']
    if bucket is not None:
        labels.append(f'le="{bucket}.0"')
    return metric + "{" + ",".join(labels) + "}"


def collect(prometheus, job, instances, start, end, scrape_seconds):
    max_gap = scrape_seconds * 1.5
    series = {key: Samples() for key in series_keys(instances)}
    quantities = [("up", "", None), (WRITTEN, "", None)]
    for target in TARGETS.values():
        quantities.extend([(target.count, target.scope_label, None), (target.bucket, target.scope_label, target.seconds)])
    left = start - math.ceil(max_gap)
    while left < end:
        right = min(end, left + CHUNK_SECONDS)
        for metric, scope_label, bucket in quantities:
            query = selector(metric, job, instances, bucket) + f"[{right - left}s]"
            rows = prometheus.get_series("query", query, {"time": right}, "matrix")
            seen = set()
            for row in rows:
                labels = row["metric"]
                key = (metric, labels.get("instance"), labels.get(scope_label, ""))
                if key not in series or labels.get("job") != job:
                    raise ValueError("Prometheus 返回了范围外的指标序列，无法核实成绩。")
                samples = series[key]
                if key in seen:
                    samples.problem = "ambiguous_series"
                    continue
                seen.add(key)
                for at, value in row.get("values", []):
                    samples.add(float(at), float(value), start, max_gap, metric == "up")
        left = right
    return series, {key: sample.status(start, end, max_gap) for key, sample in series.items()}


def investigation_samples(db, start, end):
    return db.execute(
        "SELECT created, json_extract(data, '$.evidence_requested_at'), json_extract(data, '$.first_evidence_at') "
        "FROM team_event WHERE scope IS NOT NULL AND state <> 'pending' AND created < ? AND "
        "(json_extract(data, '$.evidence_requested_at') >= ? OR "
        "(json_extract(data, '$.evidence_requested_at') IS NULL AND (created >= ? OR id IN "
        "(SELECT event FROM team_event_audit WHERE at >= ? AND at < ? AND "
        "action IN ('alert_assigned','resume','rescope','reinvestigate')))))", (end, start, start, start, end))


def display_samples(db, start, end):
    return db.execute("SELECT written_at,written_at,received_at FROM team_render_expected "
                      "LEFT JOIN team_render_receipt USING(evidence_seq) WHERE written_at>=? AND written_at<?", (start, end))


def coverage_result(rows, end, limit, minimum_samples, unit, unavailable=None):
    counts = dict.fromkeys(("within_limit", "late", "missing", "awaiting_deadline", "untracked"), 0)
    for created, requested, observed in rows:
        if requested is None:
            counts["untracked"] += 1
        elif requested < end:
            deadline = created + limit
            if deadline > end:
                counts["awaiting_deadline"] += 1
            elif observed is None or observed > end:
                counts["missing"] += 1
            elif observed < requested:
                counts["untracked"] += 1
            elif observed <= deadline:
                counts["within_limit"] += 1
            else:
                counts["late"] += 1
    mature = sum(counts[key] for key in ("within_limit", "late", "missing"))
    reason = unavailable
    if not reason and counts["untracked"]:
        reason = "untracked_" + unit
    if not reason and mature < minimum_samples:
        reason = "too_few_" + unit
    status = "insufficient_data" if reason else "passed" if counts["within_limit"] * 100 >= mature * 95 else "failed"
    return {"status": status, "reason": reason, "deadline_seconds": limit, "counts": counts,
            "mature_" + unit: mature, "within_limit_fraction": counts["within_limit"] / mature if mature else None}


COVERAGES = {
    "first_evidence_coverage": ("first_evidence", "investigations", {"team_event", "team_event_audit"}, investigation_samples),
    "ui_evidence_coverage": ("ui_evidence_display", "evidence_items", {"team_render_expected", "team_render_receipt"}, display_samples),
}


def event_coverages(backup_report, start, end, minimum_samples):
    def unavailable(reason):
        return {name: coverage_result((), end, TARGETS[target].seconds, minimum_samples, unit, reason)
                for name, (target, unit, _, _) in COVERAGES.items()}

    if backup_report is None:
        return unavailable("event_backup_required")
    report = json.loads(backup_report.read_text(encoding="utf-8-sig"))
    digest = report.get("sha256", "")
    captured = report.get("capture_started_at")
    if report.get("status") != "backed_up" or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("请提供 maintenance backup 输出的 JSON，包含快照 SHA-256。")
    if type(captured) not in (int, float) or not math.isfinite(captured) or captured < end:
        return unavailable("backup_does_not_cover_window")
    snapshot = backup_report.parent / report["path"]
    verified = verify_snapshot(snapshot, digest)
    if "team_measurement_epoch" not in verified["rows"]:
        return unavailable("tracking_window_incomplete")
    combined = {}
    with closing(read_only(snapshot)) as db:
        for name, (target, unit, required, fetch_rows) in COVERAGES.items():
            tracking = db.execute("SELECT started FROM team_measurement_epoch WHERE name=?", (name,)).fetchone()
            ready = bool(tracking and tracking[0] <= start and required <= verified["rows"].keys())
            result = coverage_result(fetch_rows(db, start, end) if ready else (), end,
                                     TARGETS[target].seconds, minimum_samples, unit,
                                     None if ready else "tracking_window_incomplete")
            combined[name] = {**result, "backup_sha256": verified["sha256"],
                              "tracking_started_at": utc(tracking[0]) if tracking else None}
    return combined


def evaluate(prometheus, job, instances, start, end, scrape_seconds, minimum_samples, *, event_backup=None):
    series, status = collect(prometheus, job, instances, start, end, scrape_seconds)
    gaps = [{"series": metric, "instance": instance, "group": scope, "reason": reason}
            for (metric, instance, scope), reason in sorted(status.items()) if reason != "ready"]
    collection_ready = all(status["up", instance, ""] == "ready" for instance in instances)
    results = {}
    for key, target in TARGETS.items():
        pairs = [((target.count, instance, scope), (target.bucket, instance, scope))
                 for instance in instances for scope in target.scope_values]
        complete = all(status[count] == status[bucket] == "ready" for count, bucket in pairs)
        consistent = all(series[bucket].delta <= series[count].delta for count, bucket in pairs)
        total = sum(series[count].delta for count, _ in pairs) if complete else None
        within = sum(series[bucket].delta for _, bucket in pairs) if complete else None
        reason = None
        if not collection_ready:
            reason = "scrape_unavailable"
        elif not complete:
            reason = "metric_unavailable"
        elif not consistent:
            reason = "inconsistent_bucket"
        elif total < minimum_samples:
            reason = "too_few_observations"
        result = "insufficient_data" if reason else "passed" if within * 100 >= total * 95 else "failed"
        results[key] = {"status": result, "reason": reason, "p95_limit_seconds": target.seconds,
                        "at_or_below_limit": within, "observations": total,
                        "within_limit_fraction": within / total if total and consistent else None}
    display_keys = [(WRITTEN, instance, "") for instance in instances]
    written = (sum(series[key].delta for key in display_keys)
               if collection_ready and all(status[key] == "ready" for key in display_keys) else None)
    coverage = event_coverages(event_backup, start, end, minimum_samples)
    outcomes = {result["status"] for result in (*results.values(), *coverage.values())}
    overall = "failed" if "failed" in outcomes else "insufficient_data" if "insufficient_data" in outcomes else "passed"
    return {"status": overall, "job": job, "instances": list(instances),
            "window": {"start": utc(start), "end": utc(end), "scrape_interval_seconds": scrape_seconds},
            "minimum_observations_per_target": minimum_samples, "latency": results,
            **coverage, "ui_evidence_written": written, "collection_issues": gaps,
            "population": {"alert_ack": "valid persisted deliveries",
                           "first_evidence": "observed arrivals only; includes any recorded usable metric",
                           "first_evidence_coverage": "all admitted investigations including infrastructure and permission failures",
                           "ui_evidence_display": "first foreground render receipts",
                           "ui_evidence_coverage": "evidence committed while a permitted foreground progress view was registered"}}


def utc(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def parse_time(value):
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None or dt.microsecond:
        raise ValueError("起止时间需包含时区并精确到整秒。")
    return int(dt.timestamp())


def main():
    parser = argparse.ArgumentParser(description="核对 OpsDesk 的延迟指标、首条证据和网页呈现覆盖率。")
    parser.add_argument("--prometheus", default=DEFAULT_URL)
    parser.add_argument("--job", required=True)
    parser.add_argument("--instance", action="append", required=True, help="可重复指定，须覆盖本次验收范围。")
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--scrape-seconds", type=int, required=True, help="目标实际配置的采集周期。")
    parser.add_argument("--min-samples", type=int, default=20)
    parser.add_argument("--event-backup", type=Path, help="验收窗口结束后执行 maintenance backup 生成的 JSON 输出。")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    try:
        start, end = parse_time(args.start), parse_time(args.end)
        if not 1 <= args.scrape_seconds <= 3600 or args.min_samples < 1:
            raise ValueError("采集周期需在 1 至 3600 秒之间，最低样本数需大于零。")
        if not 2 * args.scrape_seconds <= end - start <= 31 * 86400 or end > datetime.now(timezone.utc).timestamp():
            raise ValueError("请选择已结束的窗口，长度至少两个采集周期，最长 31 天。")
        if not args.job.strip() or any(not instance.strip() for instance in args.instance):
            raise ValueError("请填写实际采集 job 和 instance 标签。")
        prometheus = LivePrometheus(args.prometheus, "1m", None, discover=False, allow_empty=True)
        try:
            report = evaluate(prometheus, args.job, tuple(dict.fromkeys(args.instance)), start, end,
                              args.scrape_seconds, args.min_samples, event_backup=args.event_backup)
        finally:
            prometheus.close()
        output = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        if args.out:
            with args.out.open("x", encoding="utf-8") as file:
                file.write(output)
        print(output, end="")
    except (KeyError, OSError, TypeError, ValueError, sqlite3.Error) as error:
        parser.error(str(error))
    return {"passed": 0, "failed": 1, "insufficient_data": 2}[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
