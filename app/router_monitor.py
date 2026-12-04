from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

ROUTER_TRAFFIC_ABSOLUTE_BYTES_PER_DAY = 25 * 1024 * 1024 * 1024


def traffic_rate_is_router_candidate(rate_bytes_per_second: float, p95_bytes_per_second: float) -> bool:
    return (
        rate_bytes_per_second > p95_bytes_per_second
        and rate_bytes_per_second >= ROUTER_TRAFFIC_ABSOLUTE_BYTES_PER_DAY / 86400
    )


def _json_ips(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return [raw]
    if isinstance(value, list):
        return [str(item) for item in value if item]
    if isinstance(value, dict):
        return [str(item) for item in value if item]
    return [str(value)]


def collect_router_alert_candidates(sqlite_path: str) -> list[dict[str, Any]]:
    path = Path(sqlite_path)
    if not path.is_file():
        return []

    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        clients = connection.execute(
            """
            SELECT c.email, c.sub_id, c.tg_id, c.limit_hwid, c.limit_ip, c.enable,
                   COALESCE(t.last_online, 0) AS last_online,
                   COALESCE(t.up, 0) AS up_bytes,
                   COALESCE(t.down, 0) AS down_bytes
            FROM clients c
            LEFT JOIN client_traffics t
              ON t.email = c.email
            WHERE c.sub_id IS NOT NULL
              AND c.sub_id != ''
              AND c.email NOT LIKE 'ready-%'
              AND c.email NOT LIKE 'router-%'
              AND c.enable = 1
            """
        ).fetchall()

        candidates: list[dict[str, Any]] = []
        for client in clients:
            sub_id = str(client["sub_id"])
            hwids = connection.execute(
                """
                SELECT hwid_hash, first_seen, last_seen, user_agent, device_os,
                       os_version, device_model
                FROM client_hwids
                WHERE sub_id = ?
                ORDER BY last_seen DESC
                """,
                (sub_id,),
            ).fetchall()

            hwid_limit = int(client["limit_hwid"] or 0)
            router_metadata = []
            router_words = (
                "openwrt", "keenetic", "padavan", "routeros",
                "mips", "mipsle", "armv7", "aarch64",
                "sing-box", "mihomo", "clash",
            )
            for row in hwids:
                haystack = " ".join(
                    str(row[key] or "")
                    for key in ("user_agent", "device_os", "os_version", "device_model")
                ).lower()
                if any(word in haystack for word in router_words):
                    router_metadata.append({
                        "device_os": row["device_os"],
                        "device_model": row["device_model"],
                        "user_agent": row["user_agent"],
                    })
            if router_metadata:
                candidates.append({
                    "email": str(client["email"]),
                    "sub_id": sub_id,
                    "tg_id": int(client["tg_id"] or 0) or None,
                    "reason": "router_signature",
                    "details": json.dumps({
                        "matched_hwid_metadata": router_metadata[:10],
                    }, ensure_ascii=False),
                })

            if hwid_limit > 0 and len(hwids) > hwid_limit:
                device_models = sorted({
                    str(row["device_model"]) for row in hwids
                    if row["device_model"]
                })
                device_os = sorted({
                    str(row["device_os"]) for row in hwids
                    if row["device_os"]
                })
                candidates.append({
                    "email": str(client["email"]),
                    "sub_id": sub_id,
                    "tg_id": int(client["tg_id"] or 0) or None,
                    "reason": "hwid_limit",
                    "details": json.dumps({
                        "hwid_count": len(hwids),
                        "hwid_limit": hwid_limit,
                        "device_os": device_os,
                        "device_models": device_models,
                    }, ensure_ascii=False),
                })

            ip_limit = int(client["limit_ip"] or 0)
            if ip_limit > 0:
                ip_rows = connection.execute(
                    "SELECT ips FROM inbound_client_ips WHERE client_email = ?",
                    (str(client["email"]),),
                ).fetchall()
                ips = sorted({
                    ip
                    for row in ip_rows
                    for ip in _json_ips(row["ips"])
                })
                if len(ips) > ip_limit:
                    candidates.append({
                        "email": str(client["email"]),
                        "sub_id": sub_id,
                        "tg_id": int(client["tg_id"] or 0) or None,
                        "reason": "ip_limit",
                        "details": json.dumps({
                            "ip_count": len(ips),
                            "ip_limit": ip_limit,
                        }, ensure_ascii=False),
                    })
        return candidates
    finally:
        connection.close()


def collect_router_signal_snapshots(sqlite_path: str) -> list[dict[str, Any]]:
    path = Path(sqlite_path)
    if not path.is_file():
        return []

    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        clients = connection.execute(
            """
            SELECT c.email, c.sub_id, c.tg_id, c.limit_hwid, c.limit_ip,
                   COALESCE(t.last_online, 0) AS last_online,
                   COALESCE(t.up, 0) AS up_bytes,
                   COALESCE(t.down, 0) AS down_bytes
            FROM clients c
            LEFT JOIN client_traffics t ON t.email = c.email
            WHERE c.sub_id IS NOT NULL
              AND c.sub_id != ''
              AND c.email NOT LIKE 'ready-%'
              AND c.email NOT LIKE 'router-%'
              AND c.enable = 1
            """
        ).fetchall()

        snapshots = []
        for client in clients:
            sub_id = str(client["sub_id"])
            hwid_count = connection.execute(
                "SELECT COUNT(*) FROM client_hwids WHERE sub_id = ?",
                (sub_id,),
            ).fetchone()[0]
            ip_rows = connection.execute(
                "SELECT ips FROM inbound_client_ips WHERE client_email = ?",
                (str(client["email"]),),
            ).fetchall()
            ip_count = len({
                ip
                for row in ip_rows
                for ip in _json_ips(row["ips"])
            })
            snapshots.append({
                "email": str(client["email"]),
                "sub_id": sub_id,
                "tg_id": int(client["tg_id"] or 0) or None,
                "hwid_count": int(hwid_count or 0),
                "hwid_limit": int(client["limit_hwid"] or 0),
                "ip_count": ip_count,
                "ip_limit": int(client["limit_ip"] or 0),
                "last_online": int(client["last_online"] or 0),
                "up_bytes": int(client["up_bytes"] or 0),
                "down_bytes": int(client["down_bytes"] or 0),
            })
        return snapshots
    finally:
        connection.close()
