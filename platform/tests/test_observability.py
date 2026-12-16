from contextlib import nullcontext
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import yaml
from fastapi.testclient import TestClient
from kubernetes.client.exceptions import ApiException

from app.main import app
from app.observability.status import MONITORING_NAMESPACE, ObservabilityController

ROOT = Path(__file__).resolve().parents[2]
OBSERVABILITY = ROOT / "observability"


def missing(*args, **kwargs):
    raise ApiException(status=404, reason="Not Found")


def deployment(replicas=1, ready=1, available=1):
    return SimpleNamespace(
        spec=SimpleNamespace(replicas=replicas),
        status=SimpleNamespace(ready_replicas=ready, available_replicas=available),
    )


class ObservabilityStatusTests(unittest.TestCase):
    def setUp(self):
        self.resources = SimpleNamespace(
            namespace="kubelab", context="minikube", core=Mock(), apps=Mock(),
        )
        self.controller = ObservabilityController(self.resources)

    def test_missing_namespace_reports_not_deployed_without_reads(self):
        self.resources.core.read_namespace.side_effect = missing
        status = self.controller.status()
        self.assertFalse(status["deployed"])
        self.assertFalse(status["ready"])
        self.assertEqual(status["namespace"], MONITORING_NAMESPACE)
        self.assertEqual(status["context"], "minikube")
        self.assertEqual(len(status["components"]), 2)
        self.assertTrue(all(not item["deployed"] for item in status["components"]))
        self.resources.apps.read_namespaced_deployment.assert_not_called()
        self.resources.core.read_namespaced_service.assert_not_called()

    def test_partial_deployment_is_not_ready(self):
        self.resources.core.read_namespace.return_value = SimpleNamespace()
        not_found = ApiException(status=404, reason="Not Found")
        self.resources.apps.read_namespaced_deployment.side_effect = [
            deployment(replicas=1, ready=1, available=1), not_found,
        ]
        self.resources.core.read_namespaced_service.side_effect = [
            SimpleNamespace(metadata=SimpleNamespace(name="prometheus")), not_found,
        ]
        status = self.controller.status()
        self.assertTrue(status["deployed"])
        self.assertFalse(status["ready"])
        prometheus, grafana = status["components"]
        self.assertEqual(
            (prometheus["deployed"], prometheus["desired_replicas"], prometheus["ready_replicas"],
             prometheus["available_replicas"], prometheus["service"]),
            (True, 1, 1, 1, "prometheus"),
        )
        self.assertEqual((grafana["deployed"], grafana["service"]), (False, None))

    def test_ready_requires_all_components_with_ready_replicas(self):
        self.resources.core.read_namespace.return_value = SimpleNamespace()
        self.resources.apps.read_namespaced_deployment.side_effect = [
            deployment(replicas=1, ready=1, available=1),
            deployment(replicas=1, ready=0, available=0),
        ]
        self.resources.core.read_namespaced_service.return_value = SimpleNamespace(
            metadata=SimpleNamespace(name="service"),
        )
        status = self.controller.status()
        self.assertTrue(status["deployed"])
        self.assertFalse(status["ready"])
        self.assertEqual(status["components"][1]["ready_replicas"], 0)

        self.resources.apps.read_namespaced_deployment.side_effect = [
            deployment(replicas=1, ready=1, available=1),
            deployment(replicas=1, ready=1, available=1),
        ]
        status = self.controller.status()
        self.assertTrue(status["ready"])
        self.assertTrue(all(item["service"] == "service" for item in status["components"]))

    def test_permission_error_is_propagated(self):
        self.resources.core.read_namespace.side_effect = ApiException(status=403)
        with self.assertRaises(ApiException):
            self.controller.status()

    def test_page_hides_startup_diagnostic_after_monitoring_recovers(self):
        self.resources.core.read_namespace.side_effect = missing
        with TestClient(app) as client, \
                patch("app.observability.routes.connect", return_value=nullcontext(self.resources)), \
                patch.dict("os.environ", KUBELAB_OBSERVABILITY_STARTUP_ERROR="<Grafana> 未就绪"):
            response = client.get("/observability")
            self.assertEqual(response.status_code, 200)
            self.assertIn("&lt;Grafana&gt; 未就绪", response.text)
            self.resources.core.read_namespace.side_effect = None
            self.resources.apps.read_namespaced_deployment.return_value = deployment()
            recovered = client.get("/observability")
            self.assertEqual(recovered.status_code, 200)
            self.assertIn("监控组件已部署并就绪", recovered.text)
            self.assertNotIn("本次启动未能完成监控部署", recovered.text)


class ObservabilityAssetTests(unittest.TestCase):
    def test_prometheus_scrape_config_discovers_annotated_pods(self):
        config = yaml.safe_load((OBSERVABILITY / "config" / "prometheus.yml").read_text())
        job = next(item for item in config["scrape_configs"] if item["job_name"] == "kubelab-apps")
        sd = job["kubernetes_sd_configs"][0]
        self.assertEqual(sd["role"], "pod")
        self.assertEqual(sd["namespaces"]["names"], ["kubelab"])
        relabel = job["relabel_configs"]
        sources = [item.get("source_labels", []) for item in relabel]
        self.assertIn(["__meta_kubernetes_pod_annotation_prometheus_io_scrape"], sources)
        self.assertIn(["__meta_kubernetes_pod_annotation_prometheus_io_path"], sources)
        self.assertIn(["__address__", "__meta_kubernetes_pod_annotation_prometheus_io_port"], sources)

    def test_grafana_datasource_matches_dashboard_panels(self):
        datasources = yaml.safe_load(
            (OBSERVABILITY / "config" / "grafana-datasources.yml").read_text(),
        )["datasources"]
        uid = datasources[0]["uid"]
        self.assertEqual(uid, "kubelab-prometheus")
        self.assertEqual(datasources[0]["url"], "http://prometheus:9090")

        dashboard = json.loads(
            (OBSERVABILITY / "dashboards" / "kubelab-overview.json").read_text(),
        )
        self.assertEqual(dashboard["uid"], "kubelab-store-overview")
        self.assertGreaterEqual(len(dashboard["panels"]), 12)
        for panel in dashboard["panels"]:
            self.assertEqual(panel["datasource"], {"type": "prometheus", "uid": uid})
            self.assertTrue(panel["targets"])
        expressions = " ".join(
            target["expr"] for panel in dashboard["panels"] for target in panel["targets"]
        )
        for metric in (
            "kubelab_http_requests_total", "kubelab_http_request_duration_seconds_bucket",
            "kubelab_http_requests_in_flight", "kubelab_order_requests_total",
            "kubelab_order_upstream_requests_total", "kubelab_product_views_total",
            "kubelab_inventory_queries_total", "up",
        ):
            self.assertIn(metric, expressions)

    def test_kustomization_files_exist_and_include_required_resources(self):
        kustomization = yaml.safe_load((OBSERVABILITY / "kustomization.yaml").read_text())
        self.assertEqual(kustomization["namespace"], "monitoring")
        for relative in kustomization["resources"]:
            self.assertTrue((OBSERVABILITY / relative).is_file(), relative)
        for generator in kustomization["configMapGenerator"]:
            for entry in generator["files"]:
                relative = entry.split("=", 1)[-1]
                self.assertTrue((OBSERVABILITY / relative).is_file(), relative)


if __name__ == "__main__":
    unittest.main()
