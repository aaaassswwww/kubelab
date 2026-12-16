from contextlib import nullcontext
from types import SimpleNamespace as Data
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from kubernetes.client.exceptions import ApiException

from app.automation.acceptance import snapshot
from app.automation.store import PRODUCT_NAME, STORE_PART, store_components
from app.cluster.resources import PART_OF
from app.main import app


def endpoint(address, uid=None, ready=True, terminating=False):
    return Data(
        addresses=[address], target_ref=Data(uid=uid) if uid else None,
        conditions=Data(ready=ready, terminating=terminating),
    )


def endpoint_slice(service_uid, endpoints, port_name="http", port=8000):
    owners = [Data(kind="Service", uid=service_uid)] if service_uid else []
    return Data(
        metadata=Data(owner_references=owners),
        ports=[Data(name=port_name, port=port, protocol="TCP")], endpoints=endpoints,
    )


class StoreAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.resources = Data(
            namespace="kubelab", context="demo", discovery=Mock(), deployment=Mock(), service=Mock(),
        )
        self.deployments = {}
        self.services = {}
        for component in store_components():
            name = component.name
            self.deployments[name] = Data(
                metadata=Data(name=name, uid=f"{name}/deployment", labels={PART_OF: STORE_PART}),
                status=Data(ready_replicas=2),
            )
            self.services[name] = Data(
                metadata=Data(name=name, uid=f"{name}/service", labels={PART_OF: STORE_PART}),
                spec=Data(ports=[Data(name="http", port=80, protocol="TCP")]),
            )
        self.resources.deployment.side_effect = self.deployments.__getitem__
        self.resources.service.side_effect = self.services.__getitem__
        self.list_slices = self.resources.discovery.list_namespaced_endpoint_slice
        self.list_slices.return_value = Data(items=[])
        patcher = patch("app.automation.acceptance.HpaController")
        self.hpa = patcher.start().return_value
        self.addCleanup(patcher.stop)
        self.hpa.status.return_value = Data(
            config=Data(target_cpu=50), enabled=True, state="运行中",
            cpu_utilization=0, cpu_average_millicores=0, desired_replicas=2,
        )

    def test_counts_ready_backends_once_and_excludes_stale_or_unusable_slices(self):
        uid = self.services[PRODUCT_NAME].metadata.uid
        self.list_slices.side_effect = [
            Data(items=[
                endpoint_slice(uid, [
                    endpoint("10.0.0.1", "pod-a"),
                    endpoint("10.0.0.2", "pod-b", ready=None),
                    endpoint("10.0.0.3", "pending", ready=False),
                    endpoint("10.0.0.4", "terminating", terminating=True),
                ]),
                endpoint_slice(uid, [endpoint("fd00::1", "pod-a")]),
                endpoint_slice(uid, [endpoint("10.0.0.8", "mismatch")], port_name="metrics"),
                endpoint_slice(uid, [endpoint("10.0.0.9", "missing-port")], port=None),
                endpoint_slice("previous-service", [endpoint("10.0.0.10", "old")]),
                endpoint_slice(None, [endpoint("10.0.0.11"), endpoint("10.0.0.11")]),
            ]),
            Data(items=[]),
            Data(items=[]),
        ]
        data = snapshot(self.resources)
        product = data["services"][0]
        self.assertEqual(product["ready_endpoints"], 3)
        self.assertEqual(product["deployment_ready"], 2)
        self.assertEqual(product["dns"], "store-product.kubelab.svc")
        self.assertEqual(product["port"], 80)
        self.assertEqual(data["hpa"]["deployment_uid"], "store-product/deployment")
        self.assertEqual(data["hpa"]["cpu"], 0)
        self.assertEqual(self.list_slices.call_args_list[0].kwargs["label_selector"],
                         "kubernetes.io/service-name=store-product")

    def test_keeps_missing_forbidden_and_zero_distinct(self):
        def service(name):
            if name == "store-inventory":
                raise ApiException(status=404)
            return self.services[name]

        self.resources.service.side_effect = service
        self.list_slices.side_effect = [ApiException(status=403, reason="Forbidden"), Data(items=[])]
        with patch("app.automation.routes.connect", return_value=nullcontext(self.resources)):
            with TestClient(app) as client:
                page = client.get("/automation/store/acceptance")
                response = client.get("/automation/store/acceptance/snapshot")
        self.assertEqual(page.status_code, 200)
        self.assertIn("导出 Markdown", page.text)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        data = response.json()
        product, inventory, order = data["services"]
        self.assertIsNone(product["ready_endpoints"])
        self.assertIn("403", product["service_error"])
        self.assertEqual(product["dns"], "store-product.kubelab.svc")
        self.assertIsNone(inventory["ready_endpoints"])
        self.assertEqual(inventory["service_error"], "Service 未部署")
        self.assertEqual(order["ready_endpoints"], 0)
        self.assertIsNone(order["service_error"])
        self.assertEqual(data["hpa"]["target_cpu"], 50)
