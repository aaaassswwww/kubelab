from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from kubernetes.client.exceptions import ApiException

from app.cluster.operations import AppSpec, ClusterOperations
from app.cluster.resources import APP_NAME, MANAGED_BY, MANAGER, ClusterError, managed_labels


def missing(*args, **kwargs):
    raise ApiException(status=404, reason="Not Found")


def metadata(name, uid="uid-1", labels=None, owners=None):
    return SimpleNamespace(name=name, uid=uid, labels=labels or managed_labels(name),
                           owner_references=owners or [], deletion_timestamp=None)


class ClusterOperationsTests(unittest.TestCase):
    def setUp(self):
        self.resources = SimpleNamespace(
            namespace="kubelab", context="minikube", ensure_namespace=Mock(),
            apps=Mock(), core=Mock(), autoscaling=Mock(), deployment=Mock(),
        )
        self.operations = ClusterOperations(self.resources)

    def test_create_rejects_duplicate_before_writing_any_resource(self):
        self.resources.apps.read_namespaced_deployment.return_value = SimpleNamespace()
        with self.assertRaisesRegex(ClusterError, "已存在"):
            self.operations.create_app(AppSpec("demo", "example/demo:v1", 8080))
        self.resources.apps.create_namespaced_deployment.assert_not_called()
        self.resources.core.create_namespaced_service.assert_not_called()

    def test_create_uses_local_access_and_rolls_back_if_service_fails(self):
        self.resources.apps.read_namespaced_deployment.side_effect = missing
        self.resources.core.read_namespaced_service.side_effect = missing
        self.resources.autoscaling.read_namespaced_horizontal_pod_autoscaler.side_effect = missing
        self.resources.apps.create_namespaced_deployment.return_value = SimpleNamespace(
            metadata=metadata("demo", uid="new-deployment-uid"),
        )
        self.resources.core.create_namespaced_service.side_effect = ApiException(status=403, reason="Forbidden")

        with self.assertRaises(ApiException):
            self.operations.create_app(AppSpec("demo", "example/demo:v1", 8080, 2))

        body = self.resources.apps.create_namespaced_deployment.call_args.args[1]
        self.assertEqual(body["spec"]["replicas"], 2)
        self.assertEqual(body["spec"]["template"]["metadata"]["annotations"], {
            "prometheus.io/scrape": "true",
            "prometheus.io/port": "8080",
            "prometheus.io/path": "/metrics",
        })
        self.assertEqual(body["spec"]["template"]["spec"]["containers"][0]["resources"]["requests"]["cpu"], "100m")
        self.assertEqual(body["spec"]["template"]["spec"]["containers"][0]["readinessProbe"]["tcpSocket"],
                         {"port": "http"})
        service_body = self.resources.core.create_namespaced_service.call_args.args[1]
        self.assertEqual(service_body["metadata"]["annotations"]["kubelab.io/access"], "local")
        self.assertEqual(service_body["metadata"]["ownerReferences"][0]["uid"], "new-deployment-uid")
        rollback = self.resources.apps.delete_namespaced_deployment.call_args.kwargs["body"]
        self.assertEqual(rollback["preconditions"]["uid"], "new-deployment-uid")

    def test_create_returns_after_both_resources_are_accepted(self):
        self.resources.apps.read_namespaced_deployment.side_effect = missing
        self.resources.core.read_namespaced_service.side_effect = missing
        self.resources.autoscaling.read_namespaced_horizontal_pod_autoscaler.side_effect = missing
        self.resources.apps.create_namespaced_deployment.return_value = SimpleNamespace(
            metadata=metadata("demo", uid="created-uid"),
        )
        result = self.operations.create_app(AppSpec("demo", "example/demo:v1", 8080))
        self.assertEqual(result, {"name": "demo", "deployment": "created", "service": "created"})
        self.resources.core.create_namespaced_service.assert_called_once()
        self.resources.apps.delete_namespaced_deployment.assert_not_called()

    def test_delete_refuses_foreign_service_without_deleting_deployment(self):
        deployment = SimpleNamespace(metadata=metadata("demo"))
        self.resources.deployment.return_value = deployment
        self.resources.core.read_namespaced_service.return_value = SimpleNamespace(
            metadata=metadata("demo", labels={MANAGED_BY: "other", APP_NAME: "demo"}),
        )
        self.resources.autoscaling.read_namespaced_horizontal_pod_autoscaler.side_effect = missing

        with self.assertRaisesRegex(ClusterError, "不归 KubeLab 管理"):
            self.operations.delete_app("demo")
        self.resources.core.delete_namespaced_service.assert_not_called()
        self.resources.apps.delete_namespaced_deployment.assert_not_called()

    def test_partial_delete_keeps_deployment_for_retry(self):
        deployment = SimpleNamespace(metadata=metadata("demo"))
        self.resources.deployment.return_value = deployment
        self.resources.core.read_namespaced_service.return_value = SimpleNamespace(
            metadata=metadata("demo", owners=[SimpleNamespace(kind="Deployment", uid="uid-1")]),
        )
        self.resources.autoscaling.read_namespaced_horizontal_pod_autoscaler.side_effect = missing
        self.resources.core.delete_namespaced_service.side_effect = ApiException(status=403, reason="Forbidden")

        result = self.operations.delete_app("demo")
        self.assertFalse(result["success"])
        self.assertIn("Service", result["errors"][0])
        self.resources.apps.delete_namespaced_deployment.assert_not_called()

    def test_delete_rejects_same_label_without_owner_reference(self):
        self.resources.deployment.return_value = SimpleNamespace(metadata=metadata("demo"))
        self.resources.core.read_namespaced_service.return_value = SimpleNamespace(
            metadata=metadata("demo"),
        )
        with self.assertRaisesRegex(ClusterError, "缺少对应 Deployment"):
            self.operations.delete_app("demo")
        self.resources.core.delete_namespaced_service.assert_not_called()
        self.resources.apps.delete_namespaced_deployment.assert_not_called()

    def test_delete_removes_owned_children_before_deployment(self):
        owner = [SimpleNamespace(kind="Deployment", uid="uid-1")]
        self.resources.deployment.return_value = SimpleNamespace(metadata=metadata("demo"))
        self.resources.core.read_namespaced_service.return_value = SimpleNamespace(
            metadata=metadata("demo", owners=owner),
        )
        self.resources.autoscaling.read_namespaced_horizontal_pod_autoscaler.return_value = SimpleNamespace(
            metadata=metadata("demo", owners=owner),
            spec=SimpleNamespace(scale_target_ref=SimpleNamespace(kind="Deployment", name="demo")),
        )
        result = self.operations.delete_app("demo")
        self.assertTrue(result["success"])
        self.assertEqual(result["deleted"], ["HPA", "Service", "Deployment"])
        self.assertEqual(self.resources.apps.delete_namespaced_deployment.call_args.kwargs["body"]
                         ["preconditions"]["uid"], "uid-1")

    def test_batch_continues_after_one_app_fails(self):
        self.operations.delete_app = Mock(side_effect=[ClusterError("foreign", 409),
                                                      {"name": "good", "deleted": ["Deployment"],
                                                       "success": True, "errors": []}])
        results = self.operations.delete_apps(["foreign", "good", "good"])
        self.assertEqual([item["name"] for item in results], ["foreign", "good"])
        self.assertEqual([item["success"] for item in results], [False, True])

    def test_app_spec_rejects_invalid_names_and_ports(self):
        for spec in (("Bad_Name", "img", 80), ("demo", "img", 0), ("demo", "bad image", 80)):
            with self.subTest(spec=spec), self.assertRaises(ClusterError):
                AppSpec(*spec)


if __name__ == "__main__":
    unittest.main()
