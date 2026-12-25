import json
import unittest
from unittest.mock import AsyncMock, patch

from app.server_health import (
    build_server_inventory,
    format_mtr_result,
    probe_mtr_endpoint,
    probe_tls_endpoint,
    run_edge_check_ssh,
)
from app.xui import XUIClient


class ServerHealthInventoryTest(unittest.TestCase):
    def test_inventory_maps_local_and_remote_inbounds_to_public_tls_endpoints(self):
        inbounds = [
            {
                "id": 22,
                "remark": "Frankfurt inbound",
                "port": 8447,
                "protocol": "vless",
                "enable": True,
                "streamSettings": {
                    "network": "xhttp",
                    "security": "reality",
                    "externalProxy": [{"dest": "node-de.example.test", "port": 443, "remark": "Frankfurt"}],
                },
            },
            {
                "id": 23,
                "remark": "Helsinki inbound",
                "port": 8449,
                "protocol": "vless",
                "enable": True,
                "nodeId": 1,
                "streamSettings": {"network": "tcp", "security": "reality"},
            },
        ]
        nodes = [
            {
                "id": 1,
                "name": "Helsinki",
                "address": "v2.example.test",
                "port": 443,
                "enable": True,
                "status": "online",
                "lastHeartbeat": 1_000,
                "latencyMs": 40,
                "xrayState": "running",
            }
        ]

        servers = build_server_inventory(inbounds, nodes, [22, 23])

        self.assertEqual(len(servers), 2)
        frankfurt = next(server for server in servers if server["name"] == "Frankfurt")
        helsinki = next(server for server in servers if server["name"] == "Helsinki")
        self.assertEqual((frankfurt["host"], frankfurt["port"]), ("node-de.example.test", 443))
        self.assertIsNone(frankfurt["node_id"])
        self.assertEqual((helsinki["host"], helsinki["port"]), ("v2.example.test", 443))
        self.assertEqual(helsinki["node_id"], 1)
        self.assertEqual(helsinki["last_heartbeat"], 1_000)
        self.assertEqual(helsinki["xray_state"], "running")

    def test_missing_inbounds_are_not_reported_as_servers(self):
        self.assertEqual(build_server_inventory([], [], [22, 23]), [])

    def test_json_encoded_stream_settings_are_supported(self):
        servers = build_server_inventory(
            [
                {
                    "id": 22,
                    "remark": "Frankfurt",
                    "protocol": "vless",
                    "streamSettings": '{"network":"tcp","externalProxy":[{"dest":"node-de.example.test","port":443}]}',
                }
            ],
            [],
            [22],
        )

        self.assertEqual((servers[0]["host"], servers[0]["port"]), ("node-de.example.test", 443))


class XUIServerHealthApiTest(unittest.IsolatedAsyncioTestCase):
    async def test_list_nodes_uses_panel_node_endpoint(self):
        client = XUIClient("https://panel.example", "token")
        client._request = AsyncMock(return_value={"success": True, "obj": [{"id": 1}]})

        nodes = await client.list_nodes()

        self.assertEqual(nodes, [{"id": 1}])
        client._request.assert_awaited_once_with("GET", "/panel/api/nodes/list")
        await client.close()

    async def test_get_server_status_uses_panel_status_endpoint(self):
        client = XUIClient("https://panel.example", "token")
        client._request = AsyncMock(
            return_value={"success": True, "obj": {"xray": {"state": "running"}}}
        )

        status = await client.get_server_status()

        self.assertEqual(status["xray"]["state"], "running")
        client._request.assert_awaited_once_with("GET", "/panel/api/server/status")
        await client.close()


class L4TlsProbeTest(unittest.IsolatedAsyncioTestCase):
    async def test_probe_uses_tls_sni_for_forwarded_ip(self):
        class Writer:
            def close(self):
                pass

            async def wait_closed(self):
                pass

        writer = Writer()
        with patch(
            "app.server_health.asyncio.open_connection",
            new=AsyncMock(return_value=(object(), writer)),
        ) as open_connection:
            result = await probe_tls_endpoint(
                "203.0.113.10",
                4443,
                server_name="node-fi.example.test",
            )

        self.assertTrue(result["ok"])
        self.assertEqual(open_connection.await_args.kwargs["server_hostname"], "node-fi.example.test")


class MtrProbeTest(unittest.IsolatedAsyncioTestCase):
    async def test_probe_runs_tcp_mtr_and_uses_final_hop_statistics(self):
        class Process:
            returncode = 0

            async def communicate(self):
                return (
                    json.dumps(
                        {
                            "report": {
                                "mtr": {"dst": "203.0.113.10", "tests": 20},
                                "hubs": [
                                    {
                                        "count": 1,
                                        "host": "192.0.2.1",
                                        "Loss%": 80,
                                        "Snt": 20,
                                        "Avg": 1.0,
                                        "Wrst": 1.5,
                                    },
                                    {
                                        "count": 2,
                                        "host": "203.0.113.10",
                                        "Loss%": 0,
                                        "Snt": 20,
                                        "Avg": 42.9,
                                        "Wrst": 55.0,
                                    },
                                ],
                            }
                        }
                    ).encode(),
                    b"",
                )

        with patch(
            "app.server_health.asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=Process()),
        ) as create_process:
            result = await probe_mtr_endpoint("203.0.113.10", 443)

        self.assertTrue(result["ok"])
        self.assertEqual(result["loss_pct"], 0)
        self.assertEqual(result["avg_ms"], 42.9)
        self.assertEqual(
            create_process.await_args.args[:6],
            ("mtr", "--json", "--no-dns", "--tcp", "--port", "443"),
        )
        self.assertEqual(create_process.await_args.args[-1], "203.0.113.10")

        formatted = format_mtr_result(result)
        self.assertIn("потери 0/20 (0%)", formatted)
        self.assertIn("192.0.2.1 (80% 1.0 мс)", formatted)

    async def test_probe_reports_mtr_execution_failure(self):
        class Process:
            returncode = 1

            async def communicate(self):
                return b"", b"permission denied"

        with patch(
            "app.server_health.asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=Process()),
        ):
            result = await probe_mtr_endpoint("example.test", 443)

        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "permission denied")


class RemoteEdgeCheckTest(unittest.IsolatedAsyncioTestCase):
    async def test_uses_pinned_host_key_and_runs_without_remote_command(self):
        class Process:
            returncode = 0

            async def communicate(self):
                return b"=== report ===\n", b""

        with patch(
            "app.server_health.asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=Process()),
        ) as create_process:
            result = await run_edge_check_ssh(
                "203.0.113.10",
                "edge-check",
                "/run/secrets/edge-check-key",
                "/run/secrets/edge-check-known-hosts",
            )

        args = create_process.await_args.args
        self.assertEqual(args[0], "ssh")
        self.assertIn("StrictHostKeyChecking=yes", args)
        self.assertIn("UserKnownHostsFile=/run/secrets/edge-check-known-hosts", args)
        self.assertEqual(args[-1], "edge-check@203.0.113.10")
        self.assertNotIn("sudo", args)
        self.assertTrue(result["ok"])
        self.assertEqual(result["output"], "=== report ===\n")

    async def test_reports_ssh_failure(self):
        class Process:
            returncode = 255

            async def communicate(self):
                return b"", b"Host key verification failed"

        with patch(
            "app.server_health.asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=Process()),
        ):
            result = await run_edge_check_ssh(
                "203.0.113.10",
                "edge-check",
                "/key",
                "/known_hosts",
            )

        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "Host key verification failed")


if __name__ == "__main__":
    unittest.main()
