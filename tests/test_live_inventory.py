from contextlib import redirect_stderr
from io import StringIO
from unittest import TestCase
from unittest.mock import patch

from triage.__main__ import main, parser
from triage.prometheus import LivePrometheus


def results(expression):
    rows = [{"metric": {"job": "real-inference"}}, {"metric": {"job": "independent-lab"}}]
    if 'triage_environment!="lab"' in expression:
        return rows[:1]
    if 'job="independent-lab"' in expression:
        return rows[1:]
    return rows


class InventoryTests(TestCase):
    def test_default_live_workbench_filters_labs_and_honors_an_explicit_job(self):
        with patch.object(LivePrometheus, "query", side_effect=results):
            dashboard = LivePrometheus("http://example.test", "5m", None, include_lab=False)
            lab = LivePrometheus("http://example.test", "5m", None, job="independent-lab", include_lab=False)
            try:
                self.assertEqual(list(dashboard.jobs), ["real-inference"])
                self.assertEqual(list(lab.jobs), ["independent-lab"])
            finally:
                dashboard.close()
                lab.close()

    def test_empty_production_inventory_does_not_fall_back_to_a_lab(self):
        with patch.object(LivePrometheus, "query", return_value=[]):
            dashboard = LivePrometheus("http://example.test", "5m", None, include_lab=False, allow_empty=True)
            try:
                self.assertEqual(dashboard.inventory(), [])
            finally:
                dashboard.close()

    def test_default_entry_opens_the_workbench_and_ask_has_no_demo_flag(self):
        with patch("sys.argv", ["triage"]), patch("triage.__main__.converse") as converse:
            self.assertEqual(main(), 0)
            self.assertEqual(converse.call_args.args[0].command, "ask")
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            parser().parse_args(["ask", "--demo"])
