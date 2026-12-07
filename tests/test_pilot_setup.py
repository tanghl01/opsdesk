import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from triage.pilot import parse_base_catalog
from triage.pilot_setup import inspect_catalog


class PilotSetupTests(TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.catalog = self.folder / "catalog.json"
        self.environment = {name: value for name, value in os.environ.items() if not name.startswith("SETUP_TEST_")}
        self.environment["PYTHONIOENCODING"] = "utf-8"
        self.command = [
            "generate", "--out", self.catalog, "--scope", "orders/prod/east/commerce", "--name", "订单接口",
            "--metric-job", "orders-http", "--metric-label", "namespace=commerce", "--operator-group", "oncall",
            "--viewer-group", "observer", "--prometheus-url-env", "SETUP_TEST_PROM_URL", "--webhook-token-env", "SETUP_TEST_WEBHOOK",
        ]

    def cli(self, *args):
        return subprocess.run([sys.executable, "-m", "triage.pilot_setup", *map(str, args)], env=self.environment,
                              capture_output=True, encoding="utf-8", timeout=25)

    def test_generate_preserves_exact_scope_and_reports_missing_metrics(self):
        saved = self.cli(*self.command)
        self.assertEqual(saved.returncode, 0, saved.stderr)
        profile, = parse_base_catalog(self.catalog.read_text(encoding="utf-8")).enrollment_profiles
        self.assertEqual(profile.registration_groups, {"oncall"})
        self.assertEqual(profile.groups, {"oncall", "observer"})
        self.assertEqual(profile.targets["orders"].binding.labels, {"job": "orders-http", "namespace": "commerce"})
        before = self.catalog.read_bytes()
        self.assertEqual(self.cli(*self.command).returncode, 2)
        self.assertEqual(self.catalog.read_bytes(), before)
        result = self.cli("check", "--catalog", self.catalog, "--profile-id", "orders")
        self.assertEqual(result.returncode, 1, result.stderr)
        staged = json.loads(result.stdout)
        target, = staged["targets"]
        self.assertEqual(staged["status"], "needs_configuration")
        self.assertEqual({item["state"] for item in target["metrics"]}, {"not_configured"})
        self.assertNotIn("address", target)

    def test_conflicting_environment_is_rejected_before_creating_file(self):
        conflict = self.cli(*self.command, "--alert-label", "environment=dev")
        self.assertEqual(conflict.returncode, 2, conflict.stderr)
        self.assertIn("范围冲突", conflict.stderr)
        self.assertFalse(self.catalog.exists())

    def test_static_cloudwatch_check_reports_denied_metrics_and_missing_receiver_secret(self):
        example = Path(__file__).resolve().parents[1] / "examples" / "cloudwatch-pilot-services.json"
        self.environment = {name: value for name, value in self.environment.items()
                            if not name.upper().startswith(("AWS_", "OPS_CLOUDWATCH_"))}
        self.environment.update(AWS_EC2_METADATA_DISABLED="true", AWS_CONFIG_FILE=str(self.folder / "no-config"),
                                AWS_SHARED_CREDENTIALS_FILE=str(self.folder / "no-credentials"))
        result = self.cli("check", "--catalog", example, "--service", "orders-ec2/prod/east/commerce")
        self.assertEqual(result.returncode, 1, result.stderr)
        report = json.loads(result.stdout)
        target, = report["targets"]
        self.assertEqual(report["status"], "needs_configuration")
        self.assertEqual(target["receivers"], [{"id": "cloudwatch", "provider": "aws", "automatic": True,
                                               "credential_configured": False}])
        self.assertEqual(target["metrics"][0]["state"], "denied")
        self.assertIn("告警接收器凭据", target["setup_issue"])
        self.assertEqual(target["windows"]["current"][1] - target["windows"]["current"][0], 900)

    def test_static_cloudwatch_check_becomes_ready_for_test_delivery_with_samples(self):
        example = Path(__file__).resolve().parents[1] / "examples" / "cloudwatch-pilot-services.json"
        args = SimpleNamespace(catalog=example, service="orders-ec2/prod/east/commerce", target=None)
        with patch.dict(os.environ, {"OPS_CLOUDWATCH_WEBHOOK_TOKEN": "test-value"}):
            with patch("triage.pilot_session.CloudWatchHistory") as history:
                reader = history.return_value
                reader.history.side_effect = lambda scope, probe, start, end: 4 if probe == "cpu_samples" else 55
                report = inspect_catalog(args)
        target, = report["targets"]
        self.assertEqual(report["status"], "ready_for_test_delivery")
        self.assertEqual(target["metrics"][0]["samples"], [4, 4])
        self.assertEqual(reader.history.call_count, 4)
        reader.close.assert_called_once_with()
        self.assertNotIn("test-value", json.dumps(report))
