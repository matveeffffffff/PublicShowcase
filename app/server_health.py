from __future__ import annotations

import asyncio
import json
import socket
import ssl
import time
from typing import Any


HEARTBEAT_STALE_SECONDS = 10 * 60


def build_server_inventory(
    inbounds: list[dict[str, Any]],
    nodes: list[dict[str, Any]],
    inbound_ids: list[int],
) -> list[dict[str, Any]]:
    node_by_id = {
        int(node["id"]): node
        for node in nodes
        if node.get("id") is not None
    }
    inbound_by_id = {
        int(inbound["id"]): inbound
        for inbound in inbounds
        if inbound.get("id") is not None
    }
    servers: dict[str, dict[str, Any]] = {}

    for inbound_id in inbound_ids:
        inbound = inbound_by_id.get(inbound_id)
        if inbound is None:
            continue
        try:
            node_id = int(inbound.get("nodeId") or inbound.get("node_id") or 0) or None
        except (TypeError, ValueError):
            node_id = None
        node = node_by_id.get(node_id) if node_id is not None else None
        stream_settings = inbound.get("streamSettings") or inbound.get("stream_settings") or {}
        if isinstance(stream_settings, str):
            try:
                stream_settings = json.loads(stream_settings)
            except json.JSONDecodeError:
                stream_settings = {}
        if not isinstance(stream_settings, dict):
            stream_settings = {}

        external_proxies = stream_settings.get("externalProxy") or []
        if not isinstance(external_proxies, list):
            external_proxies = []
        proxy = external_proxies[0] if external_proxies and isinstance(external_proxies[0], dict) else {}
        host = str(
            proxy.get("dest")
            or inbound.get("shareAddr")
            or inbound.get("share_addr")
            or (node or {}).get("address")
            or ""
        ).strip()
        try:
            port = int(proxy.get("port") or (node or {}).get("port") or 443) if host else None
        except (TypeError, ValueError):
            port = None

        key = f"node:{node_id}" if node_id is not None else f"local:{host}:{port}"
        server = servers.setdefault(
            key,
            {
                "name": str(
                    (node or {}).get("name")
                    or proxy.get("remark")
                    or inbound.get("remark")
                    or f"Сервер {inbound_id}"
                ),
                "host": host,
                "port": port,
                "node_id": node_id,
                "node_enabled": bool((node or {}).get("enable", True)),
                "reported_status": (node or {}).get("status"),
                "last_heartbeat": (node or {}).get("lastHeartbeat") or (node or {}).get("last_heartbeat"),
                "latency_ms": (node or {}).get("latencyMs") or (node or {}).get("latency_ms"),
                "xray_state": (node or {}).get("xrayState") or (node or {}).get("xray_state"),
                "xray_version": (node or {}).get("xrayVersion") or (node or {}).get("xray_version"),
                "cpu_pct": (node or {}).get("cpuPct") or (node or {}).get("cpu_pct"),
                "mem_pct": (node or {}).get("memPct") or (node or {}).get("mem_pct"),
                "uptime_secs": (node or {}).get("uptimeSecs") or (node or {}).get("uptime_secs"),
                "last_error": (node or {}).get("lastError") or (node or {}).get("last_error")
                or (node or {}).get("xrayError") or (node or {}).get("xray_error"),
                "inbounds": [],
            },
        )
        server["inbounds"].append(
            {
                "id": inbound_id,
                "name": str(inbound.get("remark") or f"Inbound {inbound_id}"),
                "protocol": str(inbound.get("protocol") or ""),
                "enabled": bool(inbound.get("enable", True)),
            }
        )
        if not server["host"] and host:
            server["host"] = host
            server["port"] = port

    return list(servers.values())


async def probe_tls_endpoint(
    host: str,
    port: int,
    timeout: float = 5.0,
    server_name: str | None = None,
) -> dict[str, Any]:
    started = time.monotonic()
    writer: asyncio.StreamWriter | None = None
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(
                host,
                port,
                ssl=ssl.create_default_context(),
                server_hostname=server_name or host,
            ),
            timeout=timeout,
        )
        latency_ms = round((time.monotonic() - started) * 1000)
        return {"ok": True, "latency_ms": latency_ms, "error": None}
    except (OSError, ssl.SSLError, asyncio.TimeoutError, socket.gaierror) as exc:
        return {"ok": False, "latency_ms": None, "error": f"{type(exc).__name__}: {exc}"}
    finally:
        if writer is not None:
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
            except (OSError, asyncio.TimeoutError):
                pass


async def probe_mtr_endpoint(
    host: str,
    port: int,
    cycles: int = 20,
    timeout: float = 35.0,
) -> dict[str, Any]:
    try:
        process = await asyncio.create_subprocess_exec(
            "mtr",
            "--json",
            "--no-dns",
            "--tcp",
            "--port",
            str(port),
            "--report-cycles",
            str(cycles),
            "--",
            host,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        process.kill()
        await process.communicate()
        return {"ok": False, "error": f"MTR timed out after {timeout:g}s"}

    if process.returncode != 0:
        detail = stderr.decode(errors="replace").strip()
        return {
            "ok": False,
            "error": detail[:180] or f"MTR exited with status {process.returncode}",
        }

    try:
        payload = json.loads(stdout)
        report = payload["report"]
        hubs = report["hubs"]
        last_hop = hubs[-1] if hubs else None
        if not isinstance(last_hop, dict):
            raise ValueError("MTR returned no hop data")
        return {
            "ok": True,
            "destination": str(report["mtr"].get("dst") or host),
            "sent": int(last_hop.get("Snt") or cycles),
            "loss_pct": float(last_hop.get("Loss%", 100)),
            "avg_ms": last_hop.get("Avg"),
            "worst_ms": last_hop.get("Wrst"),
            "hops": [
                {
                    "number": int(hop.get("count") or index),
                    "host": str(hop.get("host") or "???"),
                    "loss_pct": float(hop.get("Loss%", 100)),
                    "avg_ms": hop.get("Avg"),
                }
                for index, hop in enumerate(hubs, start=1)
                if isinstance(hop, dict)
            ],
        }
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        return {"ok": False, "error": f"Invalid MTR output: {exc}"}


async def run_edge_check_ssh(
    host: str,
    user: str,
    key_file: str,
    known_hosts_file: str,
    timeout: float = 900.0,
) -> dict[str, Any]:
    try:
        process = await asyncio.create_subprocess_exec(
            "ssh",
            "-T",
            "-i",
            key_file,
            "-o",
            "BatchMode=yes",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            f"UserKnownHostsFile={known_hosts_file}",
            "-o",
            "GlobalKnownHostsFile=/dev/null",
            "-o",
            "ConnectTimeout=10",
            "-o",
            "ConnectionAttempts=1",
            "-o",
            "ServerAliveInterval=15",
            "-o",
            "ServerAliveCountMax=2",
            f"{user}@{host}",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        process.kill()
        await process.communicate()
        return {"ok": False, "error": f"Диагностика SSH превысила тайм-аут {timeout:g} с"}
    except asyncio.CancelledError:
        process.kill()
        await process.communicate()
        raise

    if process.returncode != 0:
        detail = stderr.decode(errors="replace").strip()
        return {
            "ok": False,
            "error": detail[:500] or f"SSH завершился с кодом {process.returncode}",
        }

    return {"ok": True, "output": stdout.decode(errors="replace")}


def format_mtr_result(result: dict[str, Any]) -> str:
    if not result.get("ok"):
        return f"⚠️ MTR не выполнен: {result.get('error', 'неизвестная ошибка')}"

    sent = result["sent"]
    loss_pct = result["loss_pct"]
    avg_ms = result.get("avg_ms")
    worst_ms = result.get("worst_ms")
    loss_count = round(sent * loss_pct / 100)
    metrics = f"потери {loss_count}/{sent} ({loss_pct:g}%)"
    if avg_ms is not None and worst_ms is not None:
        metrics += f", среднее {float(avg_ms):.1f} мс, максимум {float(worst_ms):.1f} мс"

    hops = result["hops"]
    displayed_hops = hops if len(hops) <= 6 else [*hops[:3], None, *hops[-2:]]
    route_parts = []
    for hop in displayed_hops:
        if hop is None:
            route_parts.append("…")
            continue
        avg = f" {float(hop['avg_ms']):.1f} мс" if hop.get("avg_ms") is not None else ""
        route_parts.append(f"{hop['number']}: {hop['host']} ({hop['loss_pct']:g}%{avg})")

    icon = "🟢" if loss_pct == 0 else "⚠️"
    return (
        f"{icon} MTR TCP ×{sent}: финальный хоп — {metrics}\n"
        f"  Маршрут: {' → '.join(route_parts)}"
    )
