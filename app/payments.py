from __future__ import annotations

import uuid
import base64
import hashlib
import json
from decimal import Decimal

import httpx


class YooKassaError(RuntimeError):
    pass


class HeleketError(RuntimeError):
    pass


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
            raise HeleketError(response.text[:500])
        data = response.json()
        if data.get("state") != 0:
            raise HeleketError(str(data.get("message") or data.get("errors") or data)[:500])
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
            raise YooKassaError(r.text[:500])
        
        data = r.json()
        payment_id = data.get("id")
        confirmation_url = (data.get("confirmation") or {}).get("confirmation_url")
        
        if not payment_id or not confirmation_url:
            raise YooKassaError("YooKassa response has no payment id or confirmation URL")
            
        return payment_id, confirmation_url

    async def get_payment(self, payment_id: str) -> dict:
        r = await self.client.get(f"/payments/{payment_id}")
        if r.status_code >= 400:
            raise YooKassaError(r.text[:500])
        return r.json()