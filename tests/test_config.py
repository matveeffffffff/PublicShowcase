import os
import unittest
from decimal import Decimal
import sqlite3
import tempfile
from unittest.mock import patch

from app.config import (
    Plan,
    env_product_days,
    load_edge_check_ssh,
    load_l4_health_checks,
    load_router_plans,
)
from app.router_monitor import (
    collect_router_alert_candidates,
    collect_router_signal_snapshots,
    traffic_rate_is_router_candidate,
)


class ProductDaysConfigurationTest(unittest.TestCase):
    def test_parses_fixed_product_durations(self):
        with patch.dict(os.environ, {"TEST_PRODUCT_DAYS": "123:30, 456:90"}):
            self.assertEqual(env_product_days("TEST_PRODUCT_DAYS"), {123: 30, 456: 90})

    def test_rejects_malformed_and_duplicate_product_mappings(self):
        for value in ("123", "123:0", "123:366", "123:30,123:90", "abc:30"):
            with self.subTest(value=value), patch.dict(os.environ, {"TEST_PRODUCT_DAYS": value}):
                with self.assertRaises(RuntimeError):
                    env_product_days("TEST_PRODUCT_DAYS")


class L4HealthCheckConfigurationTest(unittest.TestCase):
    def test_parses_forwarded_endpoint_and_tls_server_name(self):
        value = (
            '[{"name":"L4 test endpoint","host":"203.0.113.10",'
            '"port":4443,"server_name":"node-fi.example.test"}]'
        )
        with patch.dict(os.environ, {"L4_HEALTH_CHECKS_JSON": value}):
            checks = load_l4_health_checks()

        self.assertEqual(len(checks), 1)
        self.assertEqual(checks[0].name, "L4 test endpoint")
        self.assertEqual(checks[0].host, "203.0.113.10")
        self.assertEqual(checks[0].port, 4443)
        self.assertEqual(checks[0].server_name, "node-fi.example.test")

    def test_rejects_invalid_forwarding_port(self):
        with patch.dict(
            os.environ,
            {"L4_HEALTH_CHECKS_JSON": '[{"name":"bad","host":"127.0.0.1","port":70000}]'},
        ):
            with self.assertRaises(RuntimeError):
                load_l4_health_checks()


class EdgeCheckSshConfigurationTest(unittest.TestCase):
    def test_loads_restricted_remote_check_settings(self):
        with patch.dict(
            os.environ,
            {
                "EDGE_CHECK_SSH_HOST": "203.0.113.10",
                "EDGE_CHECK_SSH_USER": "edge-check",
                "EDGE_CHECK_SSH_KEY_FILE": "/run/secrets/edge-check-key",
                "EDGE_CHECK_SSH_KNOWN_HOSTS_FILE": "/run/secrets/edge-check-known-hosts",
                "EDGE_CHECK_TIMEOUT_SECONDS": "480",
            },
        ):
            config = load_edge_check_ssh()

        self.assertTrue(config.enabled)
        self.assertEqual(config.host, "203.0.113.10")
        self.assertEqual(config.user, "edge-check")
        self.assertEqual(config.timeout_seconds, 480)

    def test_rejects_invalid_host_and_timeout(self):
        for name, value in (
            ("EDGE_CHECK_SSH_HOST", "-oProxyCommand=bad"),
            ("EDGE_CHECK_TIMEOUT_SECONDS", "30"),
        ):
            with self.subTest(name=name), patch.dict(os.environ, {name: value}):
                with self.assertRaises(RuntimeError):
                    load_edge_check_ssh()


class RouterPlansConfigurationTest(unittest.TestCase):
    def setUp(self):
        self.device_plans = [
            Plan(
                code="1m",
                title="1 месяц",
                days=30,
                price=Decimal("100"),
                traffic_gb=50,
                hwid_limit=3,
                stars_price=60,
            ),
        ]

    def test_router_plans_inherit_higher_price_with_one_hwid_and_one_ip(self):
        with patch.dict(os.environ, {"ROUTER_PLANS_JSON": ""}, clear=False):
            plans = load_router_plans(self.device_plans)

        self.assertEqual(len(plans), 1)
        router_plan = plans[0]
        self.assertEqual(router_plan.code, "router-1m")
        self.assertEqual(router_plan.days, 30)
        self.assertEqual(router_plan.price, Decimal("150"))
        self.assertEqual(router_plan.stars_price, 90)
        self.assertEqual(router_plan.traffic_gb, 50)
        self.assertEqual(router_plan.hwid_limit, 1)
        self.assertEqual(router_plan.limit_ip, 1)
        self.assertEqual(router_plan.speed_limit_mbps, 0)
        self.assertTrue(router_plan.is_router)

    def test_router_plans_allow_independent_prices(self):
        router_json = '[{"code":"monthly","title":"Роутер · 1 месяц","days":30,"price":150,"stars_price":90}]'
        with patch.dict(os.environ, {"ROUTER_PLANS_JSON": router_json}, clear=False):
            plans = load_router_plans(self.device_plans)

        self.assertEqual(plans[0].code, "router-monthly")
        self.assertEqual(plans[0].price, Decimal("150"))
        self.assertEqual(plans[0].stars_price, 90)
        self.assertEqual(plans[0].hwid_limit, 1)
        self.assertEqual(plans[0].limit_ip, 1)
        self.assertEqual(plans[0].speed_limit_mbps, 0)
        self.assertTrue(plans[0].is_router)


class RouterMonitorTest(unittest.TestCase):
    def test_traffic_alert_requires_p95_and_absolute_25_gb_day(self):
        p95 = 25 * 1024 * 1024 * 1024 / 86400
        self.assertFalse(traffic_rate_is_router_candidate(p95 * 0.9, p95))
        self.assertFalse(traffic_rate_is_router_candidate(p95 * 1.1, p95 * 2))
        self.assertTrue(traffic_rate_is_router_candidate(p95 * 1.1, p95))

    def test_native_hwid_limit_creates_alert_without_blocking_router_profile(self):
        with tempfile.NamedTemporaryFile(suffix=".db") as database:
            connection = sqlite3.connect(database.name)
            connection.executescript(
                """
                CREATE TABLE clients (
                    email TEXT, sub_id TEXT, tg_id INTEGER,
                    limit_hwid INTEGER, limit_ip INTEGER, enable NUMERIC
                );
                CREATE TABLE client_hwids (
                    sub_id TEXT, hwid_hash TEXT, first_seen INTEGER,
                    last_seen INTEGER, user_agent TEXT, device_os TEXT,
                    os_version TEXT, device_model TEXT
                );
                CREATE TABLE inbound_client_ips (
                    client_email TEXT, ips TEXT
                );
                CREATE TABLE client_traffics (
                    email TEXT, last_online INTEGER, up INTEGER, down INTEGER
                );
                INSERT INTO clients VALUES ('device-123', 'sub-device', 123, 3, 0, 1);
                INSERT INTO clients VALUES ('router-123', 'sub-router', 123, 0, 0, 1);
                """
            )
            connection.executemany(
                "INSERT INTO client_hwids VALUES (?, ?, 1, 2, 'ua', 'Linux', '1', 'Router')",
                [
                    ("sub-device", "h1"),
                    ("sub-device", "h2"),
                    ("sub-device", "h3"),
                    ("sub-device", "h4"),
                ],
            )
            connection.commit()
            connection.close()

            alerts = collect_router_alert_candidates(database.name)
            snapshots = collect_router_signal_snapshots(database.name)

        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["email"], "device-123")
        self.assertEqual(alerts[0]["reason"], "hwid_limit")
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(snapshots[0]["hwid_count"], 4)


if __name__ == "__main__":
    unittest.main()
