import io
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from app.automation.access import PortForwarder
from app.cluster.resources import ACCESS_ANNOTATION, ClusterError


class PortForwarderTests(unittest.TestCase):
    def setUp(self):
        self.labels = {"app.kubernetes.io/name": "demo"}
        self.service = SimpleNamespace(
            metadata=SimpleNamespace(name="demo", uid="service-uid", resource_version="1",
                                     annotations=None, owner_references=None),
            spec=SimpleNamespace(selector=self.labels, ports=[SimpleNamespace(port=8000, protocol="TCP")]),
        )
        self.deployment = SimpleNamespace(
            metadata=SimpleNamespace(uid="deployment-uid"),
            spec=SimpleNamespace(
                selector=SimpleNamespace(match_labels=self.labels),
                template=SimpleNamespace(metadata=SimpleNamespace(labels=self.labels)),
            ),
            status=SimpleNamespace(ready_replicas=1),
        )
        self.resources = SimpleNamespace(
            deployment=Mock(return_value=self.deployment), service=Mock(return_value=self.service),
            context="minikube", namespace="kubelab",
        )
        self.forwarder = PortForwarder()
        self.addCleanup(self.forwarder.close)

    @patch("app.automation.access.subprocess.Popen")
    def test_internal_policy_prevents_forwarding_regardless_of_name(self, popen):
        self.service.metadata.annotations = {ACCESS_ANNOTATION: "internal"}
        with self.assertRaisesRegex(ClusterError, "只允许在集群内"):
            self.forwarder.open(self.resources, "demo")
        popen.assert_not_called()

    @patch("app.automation.access.subprocess.Popen")
    def test_open_waits_for_local_port_and_restarts_on_service_change(self, popen):
        first, second = Mock(), Mock()
        for process, port in ((first, 43210), (second, 43211)):
            process.stdout = io.StringIO(f"Forwarding from 127.0.0.1:{port} -> 8000\n")
            process.poll.return_value = None
        popen.side_effect = [first, second]

        self.assertEqual(self.forwarder.open(self.resources, "demo"), "http://127.0.0.1:43210/")
        self.assertEqual(self.forwarder.open(self.resources, "demo"), "http://127.0.0.1:43210/")
        self.assertEqual(popen.call_count, 1)
        self.assertIn("--address=127.0.0.1", popen.call_args.args[0])
        self.assertIn("service/demo", popen.call_args.args[0])
        self.service.metadata.resource_version = "2"
        self.assertEqual(self.forwarder.open(self.resources, "demo"), "http://127.0.0.1:43211/")
        first.terminate.assert_called_once()

    @patch("app.automation.access.subprocess.Popen")
    def test_open_restarts_forward_when_rollout_generation_changes(self, popen):
        first, second = Mock(), Mock()
        for process, port in ((first, 43210), (second, 43211)):
            process.stdout = io.StringIO(f"Forwarding from 127.0.0.1:{port} -> 8000\n")
            process.poll.return_value = None
        popen.side_effect = [first, second]

        self.deployment.metadata.generation = 1
        self.assertEqual(self.forwarder.open(self.resources, "demo"), "http://127.0.0.1:43210/")
        self.deployment.metadata.generation = 2
        self.assertEqual(self.forwarder.open(self.resources, "demo"), "http://127.0.0.1:43211/")
        first.terminate.assert_called_once()

    @patch("app.automation.access.subprocess.Popen")
    def test_kubectl_failure_produces_an_error_instead_of_an_address(self, popen):
        process = popen.return_value
        process.stdout = io.StringIO("error: unable to forward port because pod is not running\n")
        process.poll.return_value = 1
        with self.assertRaisesRegex(ClusterError, "pod is not running"):
            self.forwarder.open(self.resources, "demo")
