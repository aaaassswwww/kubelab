import unittest
from urllib.parse import urlsplit
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app.main import app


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


if __name__ == "__main__":
    unittest.main()
