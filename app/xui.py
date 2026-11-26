from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

import httpx


class XUIError(RuntimeError):
    pass


class XUIClient:
    def __init__(self, base_url: str, token: str, sub_uri: str = ""):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.sub_uri = sub_uri.rstrip("/")
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(20.0),
            follow_redirects=True,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )

    async def close(self):
        await self.client.aclose()

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict:
        r = await self.client.request(method, f"{self.base_url}{path}", **kwargs)
        try:
            data = r.json()
        except ValueError:
            redirects = " -> ".join(str(item.status_code) for item in r.history)
            redirect_info = f", redirects={redirects}" if redirects else ""
            raise XUIError(
                f"3x-ui returned HTTP {r.status_code} at {r.url}{redirect_info}: {r.text[:500]}"
            )
        if r.status_code >= 400 or not data.get("success", False):
            raise XUIError(data.get("msg") or f"3x-ui returned HTTP {r.status_code}")
        return data

    async def list_inbounds(self) -> list[dict]:
        data = await self._request("GET", "/panel/api/inbounds/list")
        return data.get("obj") or []

    async def active_target_inbound_ids(self, explicit_ids: list[int], protocols: set[str], auto_attach_all_enabled: bool) -> list[int]:
        if explicit_ids:
            return explicit_ids
        if not auto_attach_all_enabled:
            return []
        result: list[int] = []
        for inbound in await self.list_inbounds():
            if not inbound.get("enable", True):
                continue
            protocol = str(inbound.get("protocol", "")).lower()
            if protocol and protocol in protocols:
                result.append(int(inbound["id"]))
        return result

    async def get_client(self, email: str) -> dict | None:
        try:
            data = await self._request("GET", f"/panel/api/clients/get/{quote(email, safe='')}")
        except XUIError as e:
            if "not found" in str(e).lower() or "不存在" in str(e).lower() or "record not found" in str(e).lower():
                return None
            raise
        return data.get("obj")

    async def get_client_by_tg_id(self, tg_id: int) -> list[dict]:
        try:
            data = await self._request("GET", f"/panel/api/clients/get/tgId/{tg_id}")
        except XUIError as e:
            if "not found" in str(e).lower() or "不存在" in str(e).lower() or "client" in str(e).lower():
                return []
            raise
        return data.get("obj") or []

    async def find_client(self, identifier: str) -> dict | None:
        client = await self.get_client(identifier)
        if client:
            return client

        identifier = identifier.strip()
        for inbound in await self.list_inbounds():
            settings = inbound.get("settings") or {}
            if isinstance(settings, str):
                try:
                    settings = json.loads(settings)
                except json.JSONDecodeError:
                    continue
            clients = settings.get("clients") if isinstance(settings, dict) else None
            for candidate in clients or []:
                if not isinstance(candidate, dict):
                    continue
                if identifier in {str(candidate.get("email") or ""), str(candidate.get("subId") or "")}:
                    return {"client": candidate, "inboundIds": [inbound.get("id")]}
        return None

    async def create_client(self, client: dict, inbound_ids: list[int]) -> dict:
        data = await self._request(
            "POST",
            "/panel/api/clients/add",
            json={"client": client, "inboundIds": inbound_ids},
        )
        return data.get("obj")

    async def update_client(self, email: str, client: dict) -> dict:
        """Обновляет клиента, подтягивая текущее состояние.

        Передаёт в API полный объект (иначе GORM обнуляет незаданные поля:
        enable, expiryTime, subId, tgId, limitHwid и т.д.).
        """
        current = await self.get_client(email)
        if not current:
            raise XUIError(f"client not found: {email}")

        uuid_val = current.get("uuid") or current.get("id") or ""

        merged = {
            "email": current.get("email") or email,
            "id": uuid_val,
            "uuid": uuid_val,
            "subId": current.get("subId") or "",
            "auth": current.get("auth") or "",
            "comment": current.get("comment") or "",
            "enable": bool(current.get("enable", True)),
            "expiryTime": int(current.get("expiryTime") or 0),
            "flow": current.get("flow") or "",
            "group": current.get("group") or "",
            "limitHwid": int(current.get("limitHwid") or 0),
            "limitIp": int(current.get("limitIp") or 0),
            "password": current.get("password") or "",
            "reset": int(current.get("reset") or 0),
            "resetDay": int(current.get("resetDay") or 0),
            "resetMax": int(current.get("resetMax") or 0),
            "security": current.get("security") or "auto",
            "tgId": int(current.get("tgId") or 0),
            "totalGB": int(current.get("totalGB") or 0),
            "trafficReset": current.get("trafficReset") or "never",
            "trafficResetDay": int(current.get("trafficResetDay") or 1),
        }

        # Поля, которые разрешено менять вызывающему коду
        mutable = (
            "enable", "expiryTime", "limitHwid", "limitIp", "totalGB",
            "comment", "tgId", "subId", "flow", "group",
            "reset", "resetDay", "resetMax", "trafficReset", "trafficResetDay",
        )
        for k in mutable:
            if k in client and client[k] is not None:
                merged[k] = client[k]

        data = await self._request(
            "POST",
            f"/panel/api/clients/update/{quote(email, safe='')}",
            json=merged,
        )
        return data.get("obj")

    async def attach_client(self, email: str, inbound_ids: list[int]) -> dict:
        data = await self._request(
            "POST",
            f"/panel/api/clients/{quote(email, safe='')}/attach",
            json={"inboundIds": inbound_ids},
        )
        return data.get("obj")

    async def client_links(self, email: str) -> list[str]:
        data = await self._request("GET", f"/panel/api/clients/links/{quote(email, safe='')}")
        obj = data.get("obj") or []
        if isinstance(obj, list):
            return [str(x) for x in obj]
        if isinstance(obj, dict):
            values = obj.get("links") or obj.get("urls") or []
            return [str(x) for x in values]
        return []

    async def settings(self) -> dict:
        data = await self._request("POST", "/panel/api/setting/all")
        return data.get("obj") or {}

    @staticmethod
    def _https_url(url: str) -> str:
        parts = urlsplit(url)
        if parts.scheme.lower() == "http":
            return urlunsplit(("https", parts.netloc, parts.path, parts.query, parts.fragment))
        return url

    async def subscription_url(self, sub_id: str) -> str | None:
        if not sub_id:
            return None
        if self.sub_uri:
            return self._https_url(f"{self.sub_uri}/{sub_id}")
        settings = await self.settings()
        sub_uri = str(settings.get("subURI") or settings.get("subUri") or "").rstrip("/")
        if sub_uri:
            return self._https_url(f"{sub_uri}/{sub_id}")
        sub_domain = str(settings.get("subDomain") or settings.get("webDomain") or "").strip()
        sub_port = int(settings.get("subPort") or 2096)
        sub_path = str(settings.get("subPath") or "/sub/")
        if not sub_path.startswith("/"):
            sub_path = "/" + sub_path
        if not sub_path.endswith("/"):
            sub_path += "/"
        scheme = "https"
        if not sub_domain:
            return None
        host = sub_domain if ((scheme == "https" and sub_port == 443) or (scheme == "http" and sub_port == 80)) else f"{sub_domain}:{sub_port}"
        return f"{scheme}://{host}{sub_path}{sub_id}"


def ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)
