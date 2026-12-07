"""Read numeric Zabbix item history within one configured host and window."""

import json
from concurrent.futures import Future
from math import floor, isfinite
from statistics import fmean
from threading import Lock
from typing import ClassVar, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

from .native_metrics import NativeAccessDenied


class ZabbixItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    itemid: str = Field(pattern=r"^[1-9][0-9]{0,19}$")
    history: Literal[0, 3] = 0
    aggregate: Literal["min", "max", "mean", "count"] = "mean"
    scale: float = Field(default=1, gt=0)


class ZabbixScope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    provider: ClassVar[str] = "zabbix"
    query_label: ClassVar[str] = "Zabbix 历史查询"

    hostid: str = Field(pattern=r"^[1-9][0-9]{0,19}$")
    items: dict[str, ZabbixItem] = Field(min_length=1, max_length=24)

    def target(self):
        return {"provider": self.provider, "hostid": self.hostid}

    def query(self, key, window):
        item = self.items.get(key)
        config = item.model_dump() if item else {"probe": key, "configured": False}
        return "history.get " + json.dumps({"hostid": self.hostid, "window_seconds": window, **config}, sort_keys=True)


class ZabbixHistory:
    def __init__(self, address, headers):
        self.http = httpx.Client(timeout=6, trust_env=False, follow_redirects=False, headers=headers)
        self.address = address if address.endswith("/api_jsonrpc.php") else address + "/api_jsonrpc.php"
        self.windows = {}
        self.lock = Lock()

    def close(self):
        self.http.close()

    def history(self, scope, key, start, end):
        item = scope.items[key]
        window = (scope.hostid, item.itemid, item.history, start, end)
        with self.lock:
            pending = self.windows.get(window)
            if pending is None:
                self.windows[window] = result = Future()
        if pending is not None:
            stats = pending.result()
        else:
            try:
                stats = self.read_window(scope.hostid, item, start, end)
            except Exception as error:
                with self.lock:
                    del self.windows[window]
                result.set_exception(error)
                raise
            result.set_result(stats)
        if stats is None:
            return None
        if item.aggregate == "count":
            return stats["count"]
        value = stats[item.aggregate] * item.scale
        return value if isfinite(value) else None

    def read_window(self, hostid, item, start, end):
        maximum = 5_000
        payload = {
            "jsonrpc": "2.0", "id": 1, "method": "history.get", "params": {
                "hostids": [hostid], "itemids": [item.itemid], "history": item.history,
                "time_from": floor(start), "time_till": floor(end),
                "output": ["itemid", "clock", "ns", "value"], "limit": maximum + 1,
            },
        }
        body = bytearray()
        with self.http.stream("POST", self.address, json=payload) as response:
            response.raise_for_status()
            for chunk in response.iter_bytes(chunk_size=65_536):
                if len(body) + len(chunk) > 2_097_152:
                    raise ValueError("Zabbix 历史响应超出可读取大小。")
                body.extend(chunk)
        data = json.loads(body)
        if not isinstance(data, dict) or data.get("id") != 1:
            raise ValueError("Zabbix 返回了无效响应。")
        if "error" in data:
            error = data["error"]
            detail = " ".join(str(error.get(key, "")) for key in ("message", "data")).casefold() if isinstance(error, dict) else ""
            if any(term in detail for term in ("not authoriz", "permission", "no access")):
                raise NativeAccessDenied("Zabbix 拒绝读取历史数据。")
            raise ValueError("Zabbix 历史查询失败。")
        rows = data.get("result")
        if not isinstance(rows, list) or len(rows) > maximum:
            raise ValueError("Zabbix 历史窗口超出可验证范围。")
        values = {}
        for row in rows:
            stamp = int(row["clock"]), int(row.get("ns", 0))
            value = float(row["value"])
            if (str(row["itemid"]) != item.itemid or not floor(start) <= stamp[0] <= floor(end)
                    or not 0 <= stamp[1] < 1_000_000_000 or stamp in values or not isfinite(value)):
                raise ValueError("Zabbix 样本与授权项目或观察窗口不一致。")
            if (floor(start), round((start % 1) * 1_000_000_000)) < stamp <= (
                    floor(end), round((end % 1) * 1_000_000_000)):
                values[stamp] = value
        if not values:
            return None
        observations = values.values()
        try:
            mean = fmean(observations)
        except OverflowError as error:
            raise ValueError("Zabbix 历史数据超出数值范围。") from error
        return {"count": len(values), "min": min(observations), "max": max(observations), "mean": mean}
