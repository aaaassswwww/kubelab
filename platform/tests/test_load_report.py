import json
from pathlib import Path
import runpy
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from kubernetes.client.exceptions import ApiException

from app.automation.load import JOB_LABELS, REPORT_PREFIX, ProductLoad, _parse_report


class LoadReportTests(unittest.TestCase):
    def setUp(self):
        self.core = Mock()
        self.job = SimpleNamespace(
            metadata=SimpleNamespace(
                uid="run-current", labels=JOB_LABELS, deletion_timestamp=None,
                owner_references=[SimpleNamespace(kind="Deployment", name="store-product", uid="product-current")],
            ),
            status=SimpleNamespace(conditions=[SimpleNamespace(type="Complete", status="True")], active=0),
        )
        self.resources = SimpleNamespace(namespace="kubelab", batch=Mock(), core=self.core)
        self.resources.batch.read_namespaced_job.return_value = self.job
        self.controller = ProductLoad(self.resources)
        self.summary = {
            "version": 1, "succeeded": 9, "failed": 2, "unattributed": 1,
            "pods": {"store-product-node-a": 3, "store-product-node-b": 5},
        }

    def pod(self, name, uid):
        return SimpleNamespace(
            metadata=SimpleNamespace(name=name, owner_references=[SimpleNamespace(kind="Job", uid=uid)]),
            status=SimpleNamespace(phase="Succeeded"),
        )

    def test_terminal_report_is_from_a_pod_owned_by_current_job(self):
        self.core.list_namespaced_pod.return_value.items = [
            self.pod("previous-load", "run-previous"), self.pod("current-load", "run-current"),
        ]
        self.core.read_namespaced_pod_log.return_value = REPORT_PREFIX + json.dumps(self.summary) + "\n"
        state = self.controller.status(include_report=True)
        self.assertEqual(state["phase"], "completed")
        self.assertEqual(state["deployment_uid"], "product-current")
        self.assertEqual(state["report"], {key: value for key, value in self.summary.items() if key != "version"})
        self.assertEqual(self.core.read_namespaced_pod_log.call_args.args, ("current-load", "kubelab"))
        self.assertEqual(self.core.list_namespaced_pod.call_args.kwargs["label_selector"],
                         "batch.kubernetes.io/controller-uid=run-current")

    def test_control_and_running_status_do_not_read_logs(self):
        self.assertNotIn("report", self.controller.status())
        self.job.status = SimpleNamespace(conditions=[], active=1)
        self.assertEqual(self.controller.status(include_report=True)["phase"], "running")
        self.core.list_namespaced_pod.assert_not_called()

    def test_unavailable_log_preserves_job_completion(self):
        self.core.list_namespaced_pod.return_value.items = [self.pod("current-load", "run-current")]
        self.core.read_namespaced_pod_log.side_effect = ApiException(status=403)
        state = self.controller.status(include_report=True)
        self.assertEqual(state["phase"], "completed")
        self.assertIsNone(state["report"])

    def test_invalid_totals_and_unsupported_formats_are_rejected(self):
        for changes in ({"succeeded": 10}, {"version": 2}, {"pods": {"store-product": True}}):
            with self.subTest(changes=changes):
                self.assertIsNone(_parse_report(REPORT_PREFIX + json.dumps({**self.summary, **changes})))
        self.assertIsNone(_parse_report("HTTP 200: 50, failed: 0"))

    def test_worker_preserves_success_when_old_image_has_no_pod_header(self):
        script = Path(__file__).resolve().parents[2] / "scripts" / "product-load.py"
        worker = runpy.run_path(str(script))["send_requests"]
        connection = Mock()
        connection.getresponse.side_effect = [
            Mock(status=200, getheader=Mock(return_value="product-pod-1")),
            Mock(status=200, getheader=Mock(return_value=None)),
            Mock(status=503),
        ]
        with patch.dict(worker.__globals__, HTTPConnection=Mock(return_value=connection)), \
                patch("time.monotonic", side_effect=[0, 1, 2, 6]), patch("time.sleep"):
            self.assertEqual(worker(5, "/api/products/p1"), (2, 1, {"product-pod-1": 1}))
