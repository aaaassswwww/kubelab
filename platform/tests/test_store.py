from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from kubernetes.client.exceptions import ApiException

from app.automation.store import StoreDeployer, store_components
from app.cluster.resources import ClusterError, ManagedResources


def stored_metadata(body):
    return SimpleNamespace(
        uid=f"uid-{body['name']}", name=body["name"], labels=body["labels"],
        annotations=body.get("annotations"), deletion_timestamp=None,
        owner_references=[SimpleNamespace(**owner) for owner in body.get("ownerReferences", [])],
    )


class StoreDeployerTests(unittest.TestCase):
    def setUp(self):
        self.resources = Mock(spec=ManagedResources)
        self.components = store_components()
        self.deployments = {}
        self.services = {}
        self.resources.ensure_deployment.side_effect = self.ensure_deployment
        self.resources.ensure_service.side_effect = self.ensure_service
        self.conflicting_service = None

    def ensure_deployment(self, body):
        metadata = stored_metadata(body["metadata"])
        if metadata.name in self.deployments:
            return self.deployments[metadata.name], False
        spec = SimpleNamespace(
            selector=SimpleNamespace(match_labels=body["spec"]["selector"]["matchLabels"], match_expressions=None),
            replicas=body["spec"]["replicas"],
        )
        deployment = SimpleNamespace(metadata=metadata, spec=spec, status=None)
        self.deployments[metadata.name] = deployment
        return deployment, True

    def ensure_service(self, body):
        metadata = stored_metadata(body["metadata"])
        if metadata.name in self.services:
            return self.services[metadata.name], False
        if metadata.name == self.conflicting_service:
            raise ClusterError("同名 Service 属于其他应用。", 409)
        ports = [SimpleNamespace(port=port["port"], target_port=port["targetPort"], protocol="TCP")
                 for port in body["spec"]["ports"]]
        spec = SimpleNamespace(type=body["spec"]["type"], selector=body["spec"]["selector"], ports=ports)
        service = SimpleNamespace(metadata=metadata, spec=spec)
        self.services[metadata.name] = service
        return service, True

    @patch("app.automation.store.HpaController")
    def test_retry_keeps_completed_resources_and_creates_only_the_missing_ones(self, hpa):
        self.conflicting_service = "store-product"
        deployer = StoreDeployer(self.resources)
        product, inventory, order = deployer.deploy(self.components)
        self.assertEqual(product.resources, [("Deployment", True)])
        self.assertIn("Service", product.error)
        self.assertIsNone(inventory.error)
        self.assertIsNone(order.error)
        product_spec = self.resources.ensure_deployment.call_args_list[0].args[0]["spec"]["template"]["spec"]
        inventory_spec = self.resources.ensure_deployment.call_args_list[1].args[0]["spec"]["template"]["spec"]
        self.assertEqual(product_spec["containers"][0]["env"], [{
            "name": "KUBELAB_POD_NAME", "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}},
        }])
        self.assertEqual(inventory_spec["containers"][0]["env"], [])
        for call in self.resources.ensure_deployment.call_args_list[:3]:
            template = call.args[0]["spec"]["template"]
            self.assertEqual(template["metadata"]["annotations"], {
                "prometheus.io/scrape": "true",
                "prometheus.io/port": "8000",
                "prometheus.io/path": "/metrics",
            })
        hpa.assert_not_called()
        originals = self.deployments.copy()

        self.conflicting_service = None
        hpa.return_value.configure.side_effect = [True, False]
        product, inventory, order = deployer.deploy(self.components)
        self.assertIsNone(product.error)
        self.assertEqual(product.resources, [("Deployment", False), ("Service", True), ("HPA", True)])
        self.assertEqual(inventory.resources, [("Deployment", False), ("Service", False)])
        self.assertEqual(order.resources, [("Deployment", False), ("Service", False)])
        self.assertEqual(self.deployments, originals)

        duplicate = deployer.deploy(self.components)
        self.assertTrue(all(not created for result in duplicate for _, created in result.resources))
        self.assertTrue(all(call.kwargs["keep_existing"] for call in hpa.return_value.configure.call_args_list))

    def test_namespace_error_is_reported_for_each_service(self):
        self.resources.ensure_namespace.side_effect = ApiException(status=403, reason="Forbidden")
        results = StoreDeployer(self.resources).deploy(self.components)
        self.assertEqual(len(results), 3)
        self.assertTrue(all("403" in result.error for result in results))
        self.resources.ensure_deployment.assert_not_called()

    def test_create_conflict_rereads_but_does_not_adopt_a_foreign_resource(self):
        resources = ManagedResources(None, "minikube")
        resources.core = Mock()
        resources.core.read_namespaced_service.side_effect = [
            ApiException(status=404),
            SimpleNamespace(metadata=SimpleNamespace(name="store-product", labels={
                "app.kubernetes.io/managed-by": "another-app",
            })),
        ]
        resources.core.create_namespaced_service.side_effect = ApiException(status=409)
        with self.assertRaisesRegex(ClusterError, "不归 KubeLab 管理"):
            resources.ensure_service({"kind": "Service", "metadata": {"name": "store-product", "labels": {}}})
        self.assertEqual(resources.core.read_namespaced_service.call_count, 2)
