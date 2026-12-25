import asyncio
import json
import unittest
from urllib.parse import urlsplit

from app.xui import XUIClient, XUIError


class XUIConnectionEndToEndTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []
        self.server = await asyncio.start_server(self._handle_request, "127.0.0.1", 0)
        host, port = self.server.sockets[0].getsockname()[:2]
        self.client = XUIClient(f"http://{host}:{port}", "e2e-token")

    async def asyncTearDown(self):
        await self.client.close()
        self.server.close()
        await self.server.wait_closed()

    async def _handle_request(self, reader, writer):
        try:
            request_line = await reader.readline()
            if not request_line:
                return

            method, target, _ = request_line.decode().strip().split(" ", 2)
            headers = {}
            while line := await reader.readline():
                if line == b"\r\n":
                    break
                name, value = line.decode().split(":", 1)
                headers[name.lower()] = value.strip()

            body = await reader.readexactly(int(headers.get("content-length", "0")))
            path = urlsplit(target).path
            payload = json.loads(body) if body else None
            self.requests.append((method, path, headers, payload))

            if method == "GET" and path == "/malformed-response":
                status, response = 200, ["unexpected", "json", "array"]
            else:
                status, response = self._response(method, path, payload)
            encoded = json.dumps(response).encode()
            reason = "OK" if status == 200 else "Not Found"
            writer.write(
                f"HTTP/1.1 {status} {reason}\r\n"
                "Content-Type: application/json\r\n"
                f"Content-Length: {len(encoded)}\r\n"
                "Connection: close\r\n\r\n".encode()
                + encoded
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    @staticmethod
    def _response(method, path, payload):
        if method == "GET" and path == "/panel/api/inbounds/list":
            ready_client = {"email": "ready-30d-test", "subId": "ready-sub-id"}
            settings = json.dumps({"clients": [ready_client, {"email": "ordinary"}]})
            return 200, {"success": True, "obj": [{"id": 7, "settings": settings}]}
        if method == "GET" and path == "/panel/api/nodes/list":
            return 200, {"success": True, "obj": [{"id": 1, "name": "Helsinki"}]}
        if method == "GET" and path == "/panel/api/server/status":
            return 200, {"success": True, "obj": {"xray": {"state": "running"}}}
        if method == "GET" and path == "/panel/api/clients/get/alice%40example.test":
            return 200, {
                "success": True,
                "obj": {
                    "email": "alice@example.test",
                    "uuid": "client-uuid",
                    "enable": True,
                    "expiryTime": 123,
                    "subId": "subscription-id",
                    "tgId": 42,
                    "limitIp": 2,
                    "totalGB": 50,
                },
            }
        if method == "GET" and path == "/panel/api/clients/get/ready-30d-test":
            return 404, {"success": False, "msg": "record not found"}
        if method == "GET" and path == "/panel/api/clients/links/alice%40example.test":
            return 200, {"success": True, "obj": ["vless://client-link"]}
        if method == "POST" and path == "/panel/api/clients/update/alice%40example.test":
            return 200, {"success": True, "obj": payload}
        if method == "POST" and path == "/panel/api/setting/all":
            return 200, {"success": True, "obj": {"subURI": "https://sub.example.test/sub"}}
        return 404, {"success": False, "msg": "record not found"}

    async def test_panel_connection_from_requests_through_subscription_url(self):
        inbounds = await self.client.list_inbounds()
        nodes = await self.client.list_nodes()
        status = await self.client.get_server_status()
        ready_clients = await self.client.list_ready_clients()
        located_client = await self.client.find_client("ready-sub-id")
        links = await self.client.client_links("alice@example.test")
        await self.client.update_client("alice@example.test", {"enable": False})
        subscription_url = await self.client.subscription_url("subscription-id")

        self.assertEqual(inbounds[0]["id"], 7)
        self.assertEqual(nodes[0]["name"], "Helsinki")
        self.assertEqual(status["xray"]["state"], "running")
        self.assertEqual(ready_clients[0]["inboundIds"], [7])
        self.assertEqual(located_client["client"]["email"], "ready-30d-test")
        self.assertEqual(links, ["vless://client-link"])
        self.assertEqual(
            subscription_url,
            "https://sub.example.test/sub/subscription-id",
        )

        update = next(
            request for request in self.requests
            if request[0] == "POST" and request[1].endswith("/clients/update/alice%40example.test")
        )
        self.assertEqual(update[3]["enable"], False)
        self.assertEqual(update[3]["subId"], "subscription-id")
        self.assertTrue(all(request[2]["authorization"] == "Bearer e2e-token" for request in self.requests))
        self.assertEqual(
            [request[1] for request in self.requests if request[0] == "GET"][:3],
            [
                "/panel/api/inbounds/list",
                "/panel/api/nodes/list",
                "/panel/api/server/status",
            ],
        )

    async def test_non_object_api_json_fails_with_a_clear_client_error(self):
        with self.assertRaisesRegex(XUIError, "invalid JSON object"):
            await self.client._request("GET", "/malformed-response")


if __name__ == "__main__":
    unittest.main()
