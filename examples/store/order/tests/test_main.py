import asyncio
import unittest
from urllib.parse import urlsplit
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY

from app import main as order_main
from app.main import app


def sample(name, labels):
    return REGISTRY.get_sample_value(name, labels) or 0.0


class FakeResponse:
    status_code = 200
    content = b"{}"

    def json(self):
        return {}


class FakeClient:
    def __init__(self, response=None, error=None):
        self.response = response or FakeResponse()
        self.error = error

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url):
        if self.error:
            raise self.error
        return self.response


class OrderServiceTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def test_healthz(self):
        response = self.client.get("/healthz")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok", "service": "order"})

    def test_order_page_loads_products(self):
        with patch(
            "app.main._get_json",
            new=AsyncMock(return_value=(200, [{"id": "p1", "name": "演示商品", "price": 10}])),
        ):
            response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("演示商品", response.text)

    def test_successful_order_calls_product_and_inventory(self):
        responses = {
            "/api/products/p1": (200, {"id": "p1", "name": "演示商品", "price": 10}),
            "/api/inventory/p1": (200, {"available": 5}),
        }

        async def get_json(url):
            path = urlsplit(url).path
            return responses.get(path, (404, {}))

        with patch("app.main._get_json", side_effect=get_json):
            response = self.client.post("/api/orders", json={"product_id": "p1", "quantity": 2})

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["message"], "模拟下单成功")
        self.assertEqual(body["total"], 20)

    def test_insufficient_stock_is_rejected(self):
        async def get_json(url):
            if "/api/products/" in url:
                return 200, {"id": "p1", "name": "演示商品", "price": 10}
            if "/api/inventory/" in url:
                return 200, {"available": 1}
            return 404, {}

        with patch("app.main._get_json", side_effect=get_json):
            response = self.client.post("/api/orders", json={"product_id": "p1", "quantity": 2})

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"], "库存不足。")

    def test_metrics_endpoint_and_order_outcome_counters(self):
        metrics = self.client.get("/metrics")
        self.assertEqual(metrics.status_code, 200)
        self.assertIn("text/plain", metrics.headers["content-type"])
        self.assertIn("kubelab_http_requests_total", metrics.text)
        self.assertNotIn('route="/metrics"', metrics.text)

        success = sample("kubelab_order_requests_total", {"outcome": "success"})
        insufficient = sample("kubelab_order_requests_total", {"outcome": "insufficient_stock"})
        http_success = sample("kubelab_http_requests_total", {
            "service": "store-order", "method": "POST", "route": "/api/orders", "status": "200",
        })

        async def get_json(url):
            if "/api/products/" in url:
                return 200, {"id": "p1", "name": "演示商品", "price": 10}
            if "/api/inventory/" in url:
                return 200, {"available": 1}
            return 404, {}

        with patch("app.main._get_json", side_effect=get_json):
            self.assertEqual(self.client.post(
                "/api/orders", json={"product_id": "p1", "quantity": 1},
            ).status_code, 200)
            self.assertEqual(self.client.post(
                "/api/orders", json={"product_id": "p1", "quantity": 2},
            ).status_code, 409)

        self.assertEqual(sample("kubelab_order_requests_total", {"outcome": "success"}), success + 1)
        self.assertEqual(sample("kubelab_order_requests_total", {"outcome": "insufficient_stock"}),
                         insufficient + 1)
        self.assertEqual(sample("kubelab_http_requests_total", {
            "service": "store-order", "method": "POST", "route": "/api/orders", "status": "200",
        }), http_success + 1)

    def test_upstream_metrics_record_status_and_connection_errors(self):
        success = {"target": "product", "outcome": "200"}
        error = {"target": "inventory", "outcome": "error"}
        before_success = sample("kubelab_order_upstream_requests_total", success)
        before_error = sample("kubelab_order_upstream_requests_total", error)

        with patch("app.main.httpx.AsyncClient", return_value=FakeClient()):
            status, payload = asyncio.run(
                order_main._get_json(order_main.PRODUCT_SERVICE_URL + "/api/products"),
            )
        self.assertEqual((status, payload), (200, {}))
        self.assertEqual(sample("kubelab_order_upstream_requests_total", success), before_success + 1)

        with patch("app.main.httpx.AsyncClient",
                   return_value=FakeClient(error=httpx.ConnectError("unreachable"))):
            with self.assertRaises(RuntimeError):
                asyncio.run(order_main._get_json(order_main.INVENTORY_SERVICE_URL + "/api/inventory/p1"))
        self.assertEqual(sample("kubelab_order_upstream_requests_total", error), before_error + 1)


if __name__ == "__main__":
    unittest.main()
