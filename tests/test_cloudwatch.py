import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from botocore.session import Session
from botocore.stub import Stubber

from triage.cloudwatch import CloudWatchHistory, CloudWatchScope


class CloudWatchTests(unittest.TestCase):
    def test_sdk_query_uses_complete_periods_and_sample_weighted_average(self):
        scope = CloudWatchScope(region="us-east-1", account_id="123456789012", namespace="AWS/EC2",
            dimensions={"InstanceId": "i-00000000000000001"},
            items={"cpu": {"metric": "CPUUtilization", "unit": "Percent"},
                   "cpu_samples": {"metric": "CPUUtilization", "stat": "SampleCount", "unit": "Percent"}})
        session = Session()
        session.set_credentials("fixture", "fixture")
        sts = session.create_client("sts", region_name=scope.region)
        metrics = session.create_client("cloudwatch", region_name=scope.region)
        at = lambda seconds: datetime.fromtimestamp(seconds, timezone.utc)
        request = {"Namespace": "AWS/EC2", "MetricName": "CPUUtilization", "Period": 60, "Unit": "Percent",
                   "StartTime": at(360), "EndTime": at(480),
                   "Statistics": ["SampleCount", "Sum", "Minimum", "Maximum"],
                   "Dimensions": [{"Name": "InstanceId", "Value": "i-00000000000000001"}]}
        with Stubber(sts) as identity, Stubber(metrics) as data:
            identity.add_response("get_caller_identity", {"Account": scope.account_id}, {})
            data.add_response("get_metric_statistics", {"Datapoints": [
                {"Timestamp": at(420), "Minimum": 80, "Maximum": 80, "Sum": 240, "SampleCount": 3, "Unit": "Percent"},
                {"Timestamp": at(360), "Minimum": 20, "Maximum": 20, "Sum": 20, "SampleCount": 1, "Unit": "Percent"},
            ]}, request)
            with patch.object(session, "create_client", side_effect=lambda name, **_: {"sts": sts, "cloudwatch": metrics}[name]):
                with patch("triage.cloudwatch.Session", return_value=session):
                    reader = CloudWatchHistory(scope)
            self.addCleanup(reader.close)
            self.assertEqual(reader.history(scope, "cpu", 302, 519), 65)
            self.assertEqual(reader.history(scope, "cpu_samples", 302, 519), 4)
            identity.assert_no_pending_responses()
            data.assert_no_pending_responses()
