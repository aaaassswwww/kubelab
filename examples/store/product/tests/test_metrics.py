import unittest

from fastapi.testclient import TestClient
from prometheus_client import REGISTRY

from app.main import app


def sample(name, labels):
    return REGISTRY.get_sample_value(name, labels) or 0.0


class ProductMetricsTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def test_metrics_endpoint_exposes_prometheus_format(self):
        response = self.client.get("/metrics")
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/plain", response.headers["content-type"])
        self.assertIn("kubelab_http_requests_total", response.text)
        self.assertIn("kubelab_http_request_duration_seconds", response.text)

    def test_product_view_and_http_route_labels_are_recorded(self):
        labels = {"product_id": "p1"}
        route_labels = {
            "service": "store-product", "method": "GET",
            "route": "/api/products/{product_id}", "status": "200",
        }
        views = sample("kubelab_product_views_total", labels)
        requests = sample("kubelab_http_requests_total", route_labels)

        response = self.client.get("/api/products/p1")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(sample("kubelab_product_views_total", labels), views + 1)
        self.assertEqual(sample("kubelab_http_requests_total", route_labels), requests + 1)

        metrics = self.client.get("/metrics").text
        self.assertIn('route="/api/products/{product_id}"', metrics)
        self.assertNotIn('route="/api/products/p1"', metrics)
        self.assertNotIn('route="/metrics"', metrics)

    def test_unknown_product_does_not_increment_view_counter(self):
        views = sample("kubelab_product_views_total", {"product_id": "missing"})
        route_labels = {
            "service": "store-product", "method": "GET",
            "route": "/api/products/{product_id}", "status": "404",
        }
        before = sample("kubelab_http_requests_total", route_labels)
        response = self.client.get("/api/products/missing")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(sample("kubelab_product_views_total", {"product_id": "missing"}), views)
        self.assertEqual(sample("kubelab_http_requests_total", route_labels), before + 1)

    def test_unmatched_route_is_bucketed(self):
        labels = {"service": "store-product", "method": "GET", "route": "unmatched", "status": "404"}
        before = sample("kubelab_http_requests_total", labels)
        self.assertEqual(self.client.get("/not-a-route").status_code, 404)
        self.assertEqual(sample("kubelab_http_requests_total", labels), before + 1)


if __name__ == "__main__":
    unittest.main()
