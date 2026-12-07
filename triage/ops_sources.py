"""Bounded reads from operator-configured observability backends."""

import json
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from math import isfinite
from time import perf_counter, sleep, time
from urllib.parse import urlsplit

import httpx

from .auxiliary_evidence import SAMPLE_LIMIT, context_label, summarize
from .instances import number, show, span
from .ops_catalog import INSTANCE_METRICS, PROBES, expression, metric_query
from .native_metrics import NativeAccessDenied, NativeTimeout

OPTIONAL = {
    "logs": ("LOKI", "/loki/api/v1/query_range", "Loki 错误日志样本"),
    "traces": ("TEMPO", "/api/search", "Tempo 错误追踪样本"),
    "changes": ("GRAFANA", "/api/annotations", "Grafana 发布标记"),
}
PROBE_TITLES = {**{probe.key: probe.title for pair in INSTANCE_METRICS.values() for probe in pair},
                **{key: definition[2] for key, definition in OPTIONAL.items()},
                **{key: probe.title for key, probe in PROBES.items()}}
INSTANCE_RECOVERY_LIMIT = 100
EVIDENCE_WINDOWS = ("baseline", "current")
SOURCE_ERRORS = (httpx.HTTPError, ValueError, TypeError, KeyError, IndexError, OSError)
AUXILIARY_PAYLOAD_LIMIT = 1_048_576
MIN_RETRY_DELAY = 0.2
MAX_RETRY_DELAY = 1.0


def read_error(error):
    if isinstance(error, NativeAccessDenied):
        return "denied", str(error)
    if isinstance(error, NativeTimeout):
        return "timeout", str(error)
    cause = error.__cause__ or error
    if isinstance(cause, httpx.HTTPStatusError) and cause.response.status_code in (401, 403):
        return "denied", f"查询访问被拒绝（HTTP {cause.response.status_code}）"
    if isinstance(cause, httpx.TimeoutException):
        return "timeout", "数据源查询超时"
    if isinstance(cause, httpx.HTTPStatusError):
        return "failed", f"指标读取失败（HTTP {cause.response.status_code}）"
    return "failed", "指标读取失败"


def transient_delay(error):
    cause = error.__cause__ or error
    if isinstance(cause, (httpx.TimeoutException, httpx.ReadError, httpx.RemoteProtocolError)):
        return MIN_RETRY_DELAY
    if not isinstance(cause, httpx.HTTPStatusError) or cause.response.status_code not in (429, 502, 503, 504):
        return None
    if "Retry-After" not in cause.response.headers:
        return None if cause.response.status_code == 429 else MIN_RETRY_DELAY
    delay = retry_after_seconds(cause.response, time())
    return max(MIN_RETRY_DELAY, delay) if delay is not None and delay <= MAX_RETRY_DELAY else None


def retry_after_seconds(response, now):
    value = response.headers.get("Retry-After")
    if value is None:
        return None
    try:
        if value.isascii() and value.isdecimal():
            delay = float(value)
        else:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                return None
            delay = date.timestamp() - now
    except (OSError, OverflowError, TypeError, ValueError):
        return None
    return max(0, delay) if isfinite(delay) else None


def retryable(row):
    if row.get("kind") != "instance_ops_signal":
        return False
    if any(row.get(key) is not None for key in instance_retry_windows(row)):
        return True
    flags = row.get("read_status")
    if flags:
        return any(value in ("empty", "timeout", "failed", "denied", "not_configured") for value in flags.values())
    return row.get("current") is None or (row.get("probe") in PROBES and row.get("baseline") is None)


def instance_retry_windows(row, *, required=False):
    probe = row.get("probe")
    if probe not in INSTANCE_METRICS or (row.get("metric_target") or {}).get("provider"):
        return ()
    if (probe != "http_502" and not required
            and not any(field in row for field in ("instances", "instance_read_status", "instance_sample_status"))):
        return ()
    return tuple(key for key in EVIDENCE_WINDOWS
                 if not instance_read_complete(row, key) or
                 ("instance_sample_status" in row and not instance_read_complete(row, key, samples=True)))


def instance_read_complete(row, window, *, samples=False):
    field, statuses = ("instance_samples", "instance_sample_status") if samples else ("instances", "instance_read_status")
    state = row.get(statuses, {}).get(window)
    return state == "ready" if state is not None else any(item.get(window) is not None for item in row.get(field, ()))


def configured_source(key):
    return bool(os.environ.get(f"TRIAGE_{OPTIONAL[key][0]}_URL"))


def inventory(live):
    found = set(live.jobs)
    if live.job:
        return [live.job]
    try:
        response = live.query('count by(job) (up{triage_environment!="lab"})')
        found.update(job for row in response if isinstance(job := row.get("metric", {}).get("job"), str)
                     and 0 < len(job) <= 120)
    except SOURCE_ERRORS:
        pass
    return sorted(found)


@dataclass(frozen=True)
class AuxiliaryRead:
    state: str
    detail: str
    query: str | None = None
    context: dict | None = None

    @property
    def samples(self):
        return self.context["returned_samples"] if self.context is not None else None


def optional_read(key, job, start, end, *, binding=None):
    backend, endpoint, _ = OPTIONAL[key]
    url = binding.url() if binding else os.environ.get(f"TRIAGE_{backend}_URL", "").rstrip("/")
    if not url:
        return AuxiliaryRead("not_configured", "数据源未配置")
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.query or parsed.fragment or parsed.username:
        return AuxiliaryRead("not_configured", "数据源地址无效")
    name = json.dumps(job, ensure_ascii=False)
    if key == "logs":
        labels = ",".join(f"{key}={json.dumps(value, ensure_ascii=False)}" for key, value in binding.labels.items()) if binding else f"job={name}"
        query = f'{{{labels}}} |~ "(?i)error|exception|timeout|fatal"'
        params = {"query": query, "start": str(int(start * 1e9)), "end": str(int(end * 1e9)), "limit": SAMPLE_LIMIT}
    elif key == "traces":
        labels = " && ".join(f"resource.{key} = {json.dumps(value, ensure_ascii=False)}" for key, value in binding.labels.items()) if binding else f"resource.service.name = {name}"
        query = f"{{ {labels} && status = error }}"
        params = {"q": query, "start": int(start), "end": int(end), "limit": SAMPLE_LIMIT}
    else:
        tags = binding.tags if binding else ["deploy", f"job:{job}"]
        query = " + ".join(tags)
        params = {"from": int(start * 1000), "to": int(end * 1000), "tags": tags, "limit": SAMPLE_LIMIT}
    if binding:
        try:
            headers = dict(binding.headers())
        except ValueError:
            return AuxiliaryRead("not_configured", "数据源未配置完整，请核对凭据与租户", query)
    else:
        token = os.environ.get(f"TRIAGE_{backend}_TOKEN")
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        tenant = os.environ.get(f"TRIAGE_{backend}_ORG_ID")
        if tenant:
            headers["X-Scope-OrgID"] = tenant
    if key == "changes" and (org := headers.pop("X-Scope-OrgID", None)):
        if not org.isascii() or not org.isdecimal() or not org.lstrip("0"):
            return AuxiliaryRead("not_configured", "Grafana 组织未配置为有效的数字 ID", query)
        headers["X-Grafana-Org-Id"] = org
    try:
        deadline = perf_counter() + 6
        with httpx.Client(timeout=5, follow_redirects=False, trust_env=False, headers=headers) as client:
            with client.stream("GET", url + endpoint, params=params) as response:
                response.raise_for_status()
                payload = bytearray()
                for chunk in response.iter_bytes():
                    if perf_counter() >= deadline:
                        return AuxiliaryRead("timeout", "数据源查询超时", query)
                    if len(payload) + len(chunk) > AUXILIARY_PAYLOAD_LIMIT:
                        return AuxiliaryRead("failed", "样本响应超过读取上限", query)
                    payload.extend(chunk)
            context = summarize(key, json.loads(payload), start, end)
        clues = context_label(context)
        detail = f"同期有限样本 · {context['timed_samples']}/{context['returned_samples']} 条可对齐时间"
        return AuxiliaryRead("ready", detail + (f" · {clues}" if clues else ""), query, context)
    except httpx.HTTPStatusError as error:
        code = error.response.status_code
        if code in (401, 403):
            return AuxiliaryRead("denied", f"查询访问被拒绝（HTTP {code}）", query)
        return AuxiliaryRead("failed", f"数据源查询失败（HTTP {code}）", query)
    except httpx.TimeoutException:
        return AuxiliaryRead("timeout", "数据源查询超时", query)
    except SOURCE_ERRORS:
        return AuxiliaryRead("failed", "读取失败，请核对权限、标签、保留窗口与服务状态", query)


def collect(live, requests, baseline_end, current_end, *, window=None, read_baseline=True, read_current=True,
            scope=None, authorize=None, audit=None, source_bindings=None, metric_labels=None, metric_routes=None,
            read_instances=False, instance_windows=None, on_result=None, retry_transient=False):
    window = window or live.window
    selectors = scope.default_metrics().labels if scope else metric_labels
    instance_policy = {rule.probe for rule in scope.recovery if rule.per_instance} if scope else set()

    def check_scope(job, key, started):
        if scope and (job != scope.id or not authorize()):
            if audit:
                audit(key, "blocked", None, None, perf_counter() - started)
            raise PermissionError("目标服务权限已失效。")

    def observe(key, started, baseline_status, current_status):
        if audit:
            statuses = tuple("failed" if flag == "incomplete" else flag for flag in (baseline_status, current_status))
            outcome = next((flag for flag in ("denied", "timeout", "failed", "not_configured", "empty")
                            if flag in statuses), "ready")
            audit(key, outcome, baseline_end if baseline_status != "not_read" else None,
                  current_end if current_status != "not_read" else None, perf_counter() - started,
                  baseline_outcome=baseline_status if baseline_status != "not_read" else None,
                  current_outcome=current_status if current_status != "not_read" else None)

    def break_down(job, client, selectors, windows, probe, required):
        started = perf_counter()
        key = probe.key
        query = expression(probe, job, window, labels=selectors)
        limit = INSTANCE_RECOVERY_LIMIT if required else 12

        def values(end):
            check_scope(job, key, started)
            try:
                rows = client.get_series("query", query, {"time": f"{end:.3f}"}, "vector")
                series = {row["metric"]["instance"]: value for row in rows
                          if row["metric"].get("instance") and (value := number(row["value"][1])) is not None}
                if required and len(rows) != len(series):
                    return series, "incomplete"
                return series, "ready" if series else "empty"
            except SOURCE_ERRORS as error:
                return {}, read_error(error)[0]

        base, baseline_status = values(baseline_end) if "baseline" in windows else ({}, "not_read")
        current, current_status = values(current_end) if "current" in windows else ({}, "not_read")
        ranking = sorted(base.keys() | current.keys(), key=lambda key: (-(current.get(key) or 0), key))
        if required and len(ranking) > limit:
            baseline_status = "incomplete" if "baseline" in windows else baseline_status
            current_status = "incomplete" if "current" in windows else current_status
        observe(key, started, baseline_status, current_status)
        return query, {"baseline": baseline_status, "current": current_status}, [
            {"instance": key, "baseline": base.get(key), "current": current.get(key)} for key in ranking[:limit]]

    def read(item):
        started = perf_counter()
        job, key = item["job"], item["probe"]
        check_scope(job, key, started)
        probe = PROBES.get(key)
        target = metric_routes.for_probe(key) if probe and metric_routes else None
        context = None
        client = target.client if target else live
        labels = target.labels if target else selectors
        native = target.native if target else None
        retries = []
        if probe:
            query = metric_query(key, job, window, labels=labels, native=native)

            def at(end, period):
                if client is None:
                    return None, target.error_state if target else "not_configured", target.error if target else ""
                if native and key not in native.items:
                    return None, "not_configured", "该探针未绑定原生指标"
                timing = {"time": f"{end:.3f}"}

                def measure():
                    if native:
                        value = client.history(native, key, end - window, end)
                    else:
                        values = client.get_series("query", query, timing, "vector")
                        value = number(values[0]["value"][1]) if values else None
                    return value, "empty" if value is None else "ready", None

                try:
                    return measure()
                except SOURCE_ERRORS as error:
                    state, detail = read_error(error)
                    delay = transient_delay(error) if retry_transient and not retries else None
                    if delay is None:
                        return None, state, detail
                observe(key, started, state if period == "baseline" else "not_read", state if period == "current" else "not_read")
                sleep(delay)
                check_scope(job, key, started)
                try:
                    result = measure()
                except SOURCE_ERRORS as error:
                    result = (None, *read_error(error))
                retries.append({"window": period, "first_status": state, "first_detail": detail,
                                "final_status": result[1]})
                return result

            baseline, baseline_status, baseline_error = at(baseline_end, "baseline") if read_baseline else (None, "not_read", None)
            if read_baseline and read_current:
                check_scope(job, key, started)
            current, current_status, error = at(current_end, "current") if read_current else (None, "not_read", None)
            title, unit = probe.title, probe.unit
            details = "、".join(dict.fromkeys(filter(None, (baseline_error, error))))
        else:
            connector = {"logs": "loki", "traces": "tempo", "changes": "grafana"}[key]
            configured = metric_routes.auxiliary if metric_routes else scope.sources if scope else source_bindings or {}
            binding = configured.get(connector)
            if scope and binding is None:
                reading = AuxiliaryRead("not_configured", "服务没有配置此数据源")
            else:
                try:
                    reading = optional_read(key, job, current_end - window, current_end, binding=binding)
                except ValueError:
                    reading = AuxiliaryRead("not_configured", "数据源未配置完整，请核对地址、凭据与租户")
            title, unit = OPTIONAL[key][2], "条"
            baseline, baseline_status = None, "not_read"
            current, current_status, query, details = reading.samples, reading.state, reading.query, reading.detail
            context = reading.context
        detail = f"{span(current_end-window, current_end)} · 基线 {show(baseline)} → 当前 {show(current)} {unit}"
        if native and native.provider == "cloudwatch":
            start, end = native.window(current_end - window, current_end)
            if start < end:
                detail += " · CloudWatch 完整周期 " + span(start, end)
            else:
                detail += " · 当前窗口内无完整 CloudWatch 周期"
        if target and target.name != "default":
            detail += f" · {target.name} / {target.labels['job']}"
        if details:
            detail += f" · {details}"
        if retries:
            retry, = retries
            label = "基线" if retry["window"] == "baseline" else "故障窗"
            outcome = {"ready": "取得数据", "empty": "仍缺数据", "denied": "权限被拒绝"}.get(retry["final_status"], "仍失败")
            detail += f" · {label}首次{retry['first_detail']}，自动重试后{outcome}"
        result = {"id": item["id"], "source": job, "probe": key, "kind": "instance_ops_signal", "title": title, "unit": unit,
                "baseline": baseline, "current": current, "detail": detail, "query": query, "baseline_query": query,
                "read_status": {"baseline": baseline_status, "current": current_status},
                "queries": {(native.query_label if native else "PromQL") if probe else "检索条件": query} if query else {},
                "start": current_end - window, "end": current_end, "baseline_start": baseline_end - window,
                "baseline_end": baseline_end}
        if target:
            result["metric_target"] = target.public()
        if retries:
            result["read_retries"] = retries
        if context is not None:
            result["diagnostic_context"] = context
        if read_baseline or read_current or not probe:
            observe(key, started, baseline_status, current_status)
        if (key == "http_502" or key in instance_policy) and client is not None and not native:
            required = key in instance_policy
            metric, sample = INSTANCE_METRICS[key]
            windows = instance_windows
            if windows is None and required:
                windows = tuple(name for name, enabled in (("baseline", read_baseline), ("current", read_current)) if enabled)
            elif windows is None and (read_baseline or read_instances):
                windows = tuple(name for name in EVIDENCE_WINDOWS if result[name] is not None)
            if windows:
                query, statuses, instances = break_down(job, client, labels, windows, metric, required)
                result.update(instance_query=query, instance_read_status=statuses, instances=instances)
                if required:
                    query, statuses, counts = break_down(job, client, labels, windows, sample, required)
                    result.update(instance_sample_query=query, instance_sample_status=statuses, instance_samples=counts)
        return result

    with ThreadPoolExecutor(max_workers=4) as pool:
        if on_result is None:
            return list(pool.map(read, requests))
        futures = {pool.submit(read, item): item for item in requests}
        for future in as_completed(futures):
            on_result(futures[future], future.result())
        return [future.result() for future in futures]
