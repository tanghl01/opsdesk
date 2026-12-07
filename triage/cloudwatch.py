"""Read fixed AWS metrics and verify the AWS account before fetching data."""

import json
from concurrent.futures import Future
from contextlib import closing
from datetime import datetime, timezone
from math import ceil, floor, isfinite
from threading import Lock
from typing import ClassVar, Literal

from botocore.config import Config
from botocore.exceptions import (BotoCoreError, ClientError, ConnectTimeoutError, NoCredentialsError,
                                 PartialCredentialsError, ProfileNotFound, ReadTimeoutError)
from botocore.session import Session
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .native_metrics import NativeAccessDenied, NativeTimeout

STATISTICS = ["SampleCount", "Sum", "Minimum", "Maximum"]
DENIED = {"AccessDenied", "AccessDeniedException", "UnrecognizedClientException", "InvalidClientTokenId",
          "ExpiredToken", "ExpiredTokenException", "UnauthorizedOperation"}


class CloudWatchItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    metric: str = Field(min_length=1, max_length=255)
    stat: Literal["Average", "Minimum", "Maximum", "Sum", "SampleCount"] = "Average"
    scale: float = Field(default=1, gt=0)
    unit: str | None = Field(default=None, min_length=1, max_length=32)


class CloudWatchScope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    provider: ClassVar[str] = "cloudwatch"
    query_label: ClassVar[str] = "CloudWatch 指标查询"

    region: str = Field(pattern=r"^[a-z]{2}(?:-[a-z0-9]+)+-[0-9]+$")
    account_id: str = Field(pattern=r"^[0-9]{12}$")
    profile: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.-]{1,64}$")
    namespace: str = Field(min_length=1, max_length=255)
    dimensions: dict[str, str] = Field(min_length=1, max_length=10)
    period: int = Field(default=60, ge=60, le=3600, multiple_of=60)
    ingestion_lag_seconds: int = Field(default=120, ge=0, le=3600)
    items: dict[str, CloudWatchItem] = Field(min_length=1, max_length=24)

    @field_validator("dimensions")
    @classmethod
    def verify_dimensions(cls, value):
        if any(not key.strip() or len(key) > 255 or not item.strip() or len(item) > 1024
               for key, item in value.items()):
            raise ValueError("CloudWatch 须为资源配置明确的维度和维度值。")
        return value

    def target(self):
        return {"provider": self.provider, "region": self.region, "account_id": self.account_id,
                "namespace": self.namespace, "dimensions": self.dimensions}

    def query(self, key, window):
        item = self.items.get(key)
        config = item.model_dump(exclude_none=True) if item else {"probe": key, "configured": False}
        return "GetMetricStatistics " + json.dumps({**self.target(), "period_seconds": self.period,
                                                     "window_seconds": window, **config}, sort_keys=True)

    def window(self, start, end):
        return ceil(start / self.period) * self.period, floor(end / self.period) * self.period


def aws_read(request, **params):
    try:
        return request(**params)
    except (NoCredentialsError, PartialCredentialsError, ProfileNotFound) as error:
        raise NativeAccessDenied("AWS 只读凭据不可用。") from error
    except (ReadTimeoutError, ConnectTimeoutError) as error:
        raise NativeTimeout("AWS 指标读取超时。") from error
    except ClientError as error:
        code = error.response.get("Error", {}).get("Code")
        if code in DENIED:
            raise NativeAccessDenied("AWS 拒绝读取指标。") from error
        raise ValueError("CloudWatch 指标接口读取失败。") from error
    except BotoCoreError as error:
        raise ValueError("无法连接 AWS 指标接口。") from error


class CloudWatchHistory:
    def __init__(self, scope):
        try:
            session = Session(profile=scope.profile)
            session.set_config_variable("sts_regional_endpoints", "regional")
            settings = Config(connect_timeout=3, read_timeout=5, retries={"total_max_attempts": 1},
                              ignore_configured_endpoint_urls=True)
            with closing(session.create_client("sts", region_name=scope.region, config=settings)) as sts:
                caller = aws_read(sts.get_caller_identity)
            if caller.get("Account") != scope.account_id:
                raise NativeAccessDenied("AWS 凭据所属账号与服务目录不一致。")
            self.client = session.create_client("cloudwatch", region_name=scope.region, config=settings)
        except (NoCredentialsError, PartialCredentialsError, ProfileNotFound) as error:
            raise NativeAccessDenied("AWS 只读凭据不可用。") from error
        except BotoCoreError as error:
            raise ValueError("无法初始化 AWS 指标来源。") from error
        self.lock = Lock()
        self.windows = {}

    def close(self):
        self.client.close()

    def history(self, scope, key, start, end):
        item = scope.items[key]
        start, end = scope.window(start, end)
        if start >= end:
            return None
        # The value and its SampleCount reuse the same service response.
        window = (item.metric, item.unit, start, end)
        with self.lock:
            pending = self.windows.get(window)
            if pending is None:
                self.windows[window] = result = Future()
        if pending is not None:
            values = pending.result()
        else:
            try:
                values = self.read_window(scope, item, start, end)
            except Exception as error:
                with self.lock:
                    del self.windows[window]
                result.set_exception(error)
                raise
            result.set_result(values)
        if values is None:
            return None
        value = values[item.stat] * item.scale
        return value if isfinite(value) else None

    def read_window(self, scope, item, start, end):
        response = aws_read(self.client.get_metric_statistics, Namespace=scope.namespace, MetricName=item.metric,
                            Dimensions=[{"Name": name, "Value": value} for name, value in sorted(scope.dimensions.items())],
                            StartTime=datetime.fromtimestamp(start, timezone.utc),
                            EndTime=datetime.fromtimestamp(end, timezone.utc), Period=scope.period, Statistics=STATISTICS,
                            **({"Unit": item.unit} if item.unit else {}))
        points = response["Datapoints"]
        expected = set(range(start, end, scope.period))
        observed = set()
        for point in points:
            timestamp = point["Timestamp"].timestamp()
            if timestamp not in expected or timestamp in observed or any(not isfinite(point[key]) for key in STATISTICS):
                raise ValueError("CloudWatch 样本与请求窗口不一致。")
            if point["SampleCount"] <= 0:
                return None
            observed.add(timestamp)
        units = {point["Unit"] for point in points}
        if observed != expected or len(units) != 1 or (item.unit and units != {item.unit}):
            return None
        samples = sum(point["SampleCount"] for point in points)
        total = sum(point["Sum"] for point in points)
        if not isfinite(samples) or not isfinite(total):
            raise ValueError("CloudWatch 样本超出数值范围。")
        return {"SampleCount": samples, "Sum": total, "Minimum": min(point["Minimum"] for point in points),
                "Maximum": max(point["Maximum"] for point in points), "Average": total / samples}
