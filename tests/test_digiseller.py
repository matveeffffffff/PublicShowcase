import unittest

import httpx

from app.payments import DigisellerClient, DigisellerError


class DigisellerClientTest(unittest.IsolatedAsyncioTestCase):
    async def make_client(self, response_data):
        client = DigisellerClient(123, "test-api-key")
        await client.close()

        def responder(request):
            if request.url.path.endswith("/apilogin"):
                return httpx.Response(
                    200,
                    json={"retval": 0, "seller_id": 123, "token": "test-token"},
                )
            return httpx.Response(200, json=response_data)

        client.client = httpx.AsyncClient(
            base_url=client.URL,
            transport=httpx.MockTransport(responder),
            headers={"Accept": "application/json"},
        )
        return client

    async def test_returns_product_for_paid_invoice(self):
        client = await self.make_client(
            {"retval": 0, "content": {"invoice_state": 3, "item_id": 456}}
        )
        try:
            purchase = await client.get_paid_purchase(789)
        finally:
            await client.close()

        self.assertEqual(purchase, {"invoice_id": 789, "product_id": 456})

    async def test_rejects_unpaid_invoice(self):
        client = await self.make_client(
            {"retval": 0, "content": {"invoice_state": 1, "item_id": 456}}
        )
        try:
            with self.assertRaises(DigisellerError):
                await client.get_paid_purchase(789)
        finally:
            await client.close()


if __name__ == "__main__":
    unittest.main()
