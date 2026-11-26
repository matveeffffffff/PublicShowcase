from __future__ import annotations

import logging
import hmac
import time
import uuid
import base64
import hashlib
import json
from decimal import Decimal

import httpx

log = logging.getLogger(__name__)

class YooKassaError(RuntimeError):
    pass


class HeleketError(RuntimeError):
    pass


class DigisellerError(RuntimeError):
    pass


class DigisellerClient:
    """Verifies a Digiseller invoice using the seller's API credentials."""

    URL = "https://api.digiseller.com/api"

    def __init__(self, seller_id: int, api_key: str):
        if seller_id <= 0 or not api_key:
            raise DigisellerError("Digiseller verification is not configured")
        self.seller_id = seller_id
        self.api_key = api_key
        self.client = httpx.AsyncClient(
            base_url=self.URL,
            timeout=httpx.Timeout(10.0),
            headers={"Accept": "application/json"},
        )

    async def close(self):
        await self.client.aclose()

    async def get_paid_purchase(self, invoice_id: int) -> dict:
        if invoice_id <= 0:
            raise DigisellerError("Invalid invoice ID")

        timestamp = str(int(time.time()))
        signature = hashlib.sha256(
            f"{self.api_key}{timestamp}".encode("utf-8")
        ).hexdigest()
        try:
            login_response = await self.client.post(
                "/apilogin",
                json={
                    "seller_id": self.seller_id,
                    "timestamp": int(timestamp),
                    "sign": signature,
                },
            )
            login_response.raise_for_status()
            login = login_response.json()
            if not isinstance(login, dict):
                raise DigisellerError("Digiseller authentication failed")
            if (
                str(login.get("retval")) != "0"
                or int(login.get("seller_id") or 0) != self.seller_id
                or not login.get("token")
            ):
                raise DigisellerError("Digiseller authentication failed")

            purchase_response = await self.client.get(
                f"/purchase/info/{invoice_id}",
                params={"token": login["token"]},
            )
            purchase_response.raise_for_status()
            purchase = purchase_response.json()
        except DigisellerError:
            raise
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            raise DigisellerError("Digiseller verification request failed") from exc

        if not isinstance(purchase, dict):
            raise DigisellerError("Digiseller returned an invalid purchase response")
        content = purchase.get("content")
        try:
            invoice_state = int(content.get("invoice_state") or 0) if isinstance(content, dict) else 0
        except (TypeError, ValueError):
            invoice_state = 0
        if (
            str(purchase.get("retval")) != "0"
            or not isinstance(content, dict)
            or invoice_state != 3
        ):
            raise DigisellerError("Digiseller invoice is not paid")
        try:
            item_id = int(content["item_id"])
        except (KeyError, TypeError, ValueError) as exc:
            raise DigisellerError("Digiseller invoice has no valid product ID") from exc
        return {"invoice_id": invoice_id, "product_id": item_id}


class HeleketClient:
    def __init__(self, merchant_id: str, api_key: str, api_url: str):
        self.api_key = api_key
        self.client = httpx.AsyncClient(
            base_url=api_url,
            timeout=httpx.Timeout(20.0),
            headers={"Accept": "application/json", "Content-Type": "application/json", "merchant": merchant_id},
        )

    async def close(self):
        await self.client.aclose()

    async def _request(self, method: str, payload: dict) -> dict:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        signature = hashlib.md5(
            base64.b64encode(body.encode("utf-8")) + self.api_key.encode("utf-8")
        ).hexdigest()
        response = await self.client.post(
            method,
            content=body.encode("utf-8"),
            headers={"sign": signature},
        )
        if response.status_code >= 400:
            raise HeleketError(f"Heleket HTTP {response.status_code}")
        data = response.json()
        if data.get("state") != 0:
            raise HeleketError("Heleket returned an unsuccessful status")
        return data.get("result") or {}

    async def create_invoice(
        self,
        amount: Decimal,
        currency: str,
        description: str,
        payload: str,
        callback_url: str = "",
        lifetime: int = 3600,
    ) -> tuple[str, str]:
        invoice = await self._request(
            "/v1/payment",
            {
                "amount": f"{amount:.2f}",
                "currency": currency,
                "order_id": payload,
                "additional_data": description,
                "lifetime": lifetime,
                **({"url_callback": callback_url} if callback_url else {}),
            },
        )
        invoice_id = invoice.get("uuid")
        pay_url = invoice.get("url")
        if not invoice_id or not pay_url:
            raise HeleketError("Heleket response has no invoice uuid or payment URL")
        return str(invoice_id), pay_url

    async def get_invoice(self, invoice_id: str) -> dict:
        return await self._request("/v1/payment/info", {"uuid": invoice_id})

    async def test_payment_webhook(
        self,
        callback_url: str,
        currency: str,
        network: str,
        status: str,
        invoice_id: str | None = None,
        order_id: str | None = None,
    ) -> list:
        payload = {
            "url_callback": callback_url,
            "currency": currency,
            "network": network,
            "status": status,
        }
        if invoice_id:
            payload["uuid"] = invoice_id
        elif order_id:
            payload["order_id"] = order_id
        return await self._request("/v1/test-webhook/payment", payload)


class YooKassaClient:
    URL = "https://api.yookassa.ru/v3"

    def __init__(self, shop_id: str, secret_key: str):
        self.client = httpx.AsyncClient(
            base_url=self.URL,
            timeout=httpx.Timeout(20.0),
            auth=(shop_id, secret_key),
            headers={"Accept": "application/json", "Content-Type": "application/json"},
        )

    async def close(self):
        await self.client.aclose()


    async def create_sbp_payment(
            
        self,
        amount: Decimal,
        description: str,
        return_url: str,
        metadata: dict[str, str],
    ) -> tuple[str, str]:
        order_key = str(uuid.uuid4())
        payload = {
            "amount": {"value": f"{amount:.2f}", "currency": "RUB"},
            "confirmation": {"type": "redirect", "return_url": return_url},
            "capture": True,
            "description": description,
            "metadata": metadata,
        }
        r = await self.client.post("/payments", json=payload, headers={"Idempotence-Key": order_key})
        if r.status_code >= 400:
            raise YooKassaError(f"YooKassa HTTP {r.status_code}")
        
        data = r.json()
        payment_id = data.get("id")
        confirmation_url = (data.get("confirmation") or {}).get("confirmation_url")
        
        if not payment_id or not confirmation_url:
            raise YooKassaError("YooKassa response has no payment id or confirmation URL")
            
        return payment_id, confirmation_url

    async def get_payment(self, payment_id: str) -> dict:
        r = await self.client.get(f"/payments/{payment_id}")
        if r.status_code >= 400:
            raise YooKassaError(f"YooKassa HTTP {r.status_code}")
        return r.json()



class SmerchError(RuntimeError):
    pass


class SmerchClient:
    """Клиент Smerch.io (Merchant Integration API v1, HMAC v2)."""

    def __init__(self, api_key: str, api_url: str):
        self.api_key = api_key
        self.client = httpx.AsyncClient(
            base_url=api_url.rstrip("/"),
            timeout=httpx.Timeout(20.0),
            headers={"Accept": "application/json", "Content-Type": "application/json"},
        )

    async def close(self):
        await self.client.aclose()

    @staticmethod
    def _canonical(method: str, path: str, query: str, request_id: str, timestamp: str, body: bytes) -> str:
        body_hash = hashlib.sha256(body).hexdigest()
        return "\n".join([method.upper(), path, query, request_id, timestamp, body_hash])

    def _sign(self, canonical: str) -> str:
        return hmac.new(
            self.api_key.encode("utf-8"),
            canonical.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    async def _request(self, method: str, path: str, payload: dict | None = None, query: str = "") -> dict:
        body = b""
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

        timestamp = str(int(time.time()))
        request_id = str(uuid.uuid4())
        canonical = self._canonical(method, "/api/v1" + path, query, request_id, timestamp, body)
        signature = self._sign(canonical)

        headers = {
            "X-Api-Key": self.api_key,
            "X-Timestamp": timestamp,
            "X-Smerch-Request-Id": request_id,
            "X-Signature-Version": "v2",
            "X-Signature": signature,
        }

        url = path + (f"?{query}" if query else "")
        response = await self.client.request(
            method, url, content=body if body else None, headers=headers,
        )
        if response.status_code >= 400:
            raise SmerchError(f"Smerch HTTP {response.status_code}")
        return response.json()

    async def create_payment(
        self,
        amount: Decimal,
        currency: str,
        payment_method: str,
        external_id: str,
        description: str,
        user_id: str | None = None,
        user_name: str | None = None,
    ) -> tuple[str, str]:
        amount_minor = int((amount * Decimal(100)).quantize(Decimal("1")))
        metadata: dict[str, str] = {}
        if user_id:
            metadata["userId"] = user_id
        if user_name:
            metadata["userName"] = user_name

        payload: dict = {
            "amount": amount_minor,
            "currency": currency.upper(),
            "payment_method": payment_method,
            "external_id": external_id,
            "description": description[:255],
        }
        if metadata:
            payload["metadata"] = metadata

        data = await self._request("POST", "/integration/transactions", payload)
        tx = data.get("transaction") if isinstance(data.get("transaction"), dict) else data
        tx_uuid = tx.get("uuid") or data.get("uuid")
        payment_url = (
            data.get("payment_url")
            or tx.get("payment_url")
            or (data.get("data") or {}).get("payment_url")
        )
        response_status = str(tx.get("status") or data.get("status") or "").lower()
        if response_status not in {"created", "pending", "processing", "paid", "failed", "cancelled"}:
            response_status = "unknown"
        log.info("Smerch payment response received: status=%s", response_status)
        if not tx_uuid or not payment_url:
            raise SmerchError("Smerch response is missing a transaction ID or payment URL")
        return str(tx_uuid), str(payment_url)

    async def get_transaction(self, tx_uuid: str) -> dict:
        return await self._request("GET", f"/integration/transactions/{tx_uuid}")

    async def set_webhook(self, url: str, enabled: bool = True) -> dict:
        return await self._request("PUT", "/integration/webhook", {"url": url, "enabled": enabled})

    async def get_webhook(self) -> dict:
        return await self._request("GET", "/integration/webhook")
