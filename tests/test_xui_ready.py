import unittest
from unittest.mock import AsyncMock

from app.xui import XUIClient


class ReadyClientDeletionTest(unittest.IsolatedAsyncioTestCase):
    async def test_delete_ready_client_uses_modern_client_endpoint(self):
        client = XUIClient("https://panel.example", "token")
        client.list_ready_clients = AsyncMock(
            side_effect=[
                [{"email": "ready-30d-aabbccddeeff"}],
                [],
            ]
        )
        client._request = AsyncMock(return_value={"success": True})

        deleted = await client.delete_ready_clients(["ready-30d-aabbccddeeff"])

        self.assertEqual(deleted, 1)
        client._request.assert_awaited_once_with(
            "POST",
            "/panel/api/clients/del/ready-30d-aabbccddeeff",
        )
        await client.close()

    async def test_ready_client_uses_native_delayed_start(self):
        email = "ready-30d-aabbccddeeff"
        client = XUIClient("https://panel.example", "token")
        client.get_client = AsyncMock(
            side_effect=[
                {
                    "client": {
                        "email": email,
                        "id": 123,
                        "uuid": "f39d3eda-1bc4-4f11-902a-5d426e97da77",
                        "expiryTime": 1_800_000_000_000,
                        "allowedIPs": "",
                    }
                },
                {"client": {"email": email, "expiryTime": -30 * 86_400_000}},
            ]
        )
        client._request = AsyncMock(return_value={"success": True})

        await client.set_ready_client_delayed_start(email, 30)

        method, path = client._request.await_args.args
        payload = client._request.await_args.kwargs["json"]
        self.assertEqual(method, "POST")
        self.assertEqual(path, f"/panel/api/clients/update/{email}")
        self.assertEqual(payload["expiryTime"], -30 * 86_400_000)
        self.assertEqual(payload["id"], "f39d3eda-1bc4-4f11-902a-5d426e97da77")
        self.assertEqual(payload["allowedIPs"], [])
        await client.close()
