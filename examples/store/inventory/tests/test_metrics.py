import unittest

from fastapi.testclient import TestClient
from prometheus_client import REGISTRY

from app.main import app


def sample(name, labels):
    return REGISTRY.get_sample_value(name, labels) or 0.0


class InventoryMetricsTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def test_inventory_queries_record_result_and_bounded_product_label(self):
        found = {"product_id": "p1", "result": "found"}
        not_found = {"product_id": "unknown", "result": "not_found"}
        before_found = sample("kubelab_inventory_queries_total", found)
        before_missing = sample("kubelab_inventory_queries_total", not_found)

        self.assertEqual(self.client.get("/api/inventory/p1").status_code, 200)
        self.assertEqual(self.client.get("/api/inventory/missing").status_code, 404)

        self.assertEqual(sample("kubelab_inventory_queries_total", found), before_found + 1)
        self.assertEqual(sample("kubelab_inventory_queries_total", not_found), before_missing + 1)

        metrics = self.client.get("/metrics").text
        self.assertIn('route="/api/inventory/{product_id}"', metrics)
        self.assertNotIn('product_id="missing"', metrics)


if __name__ == "__main__":
    unittest.main()
