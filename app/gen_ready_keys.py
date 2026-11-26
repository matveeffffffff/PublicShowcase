"""Генератор готовых subscription-ссылок для Plati.

Создаёт N клиентов в 3x-ui со стартом срока после первого использования
и печатает их subscription URL.
Каждая ссылка = отдельный клиент = готовый "регистрационный код".

Usage:
    python3 gen_ready_keys.py <days> <count>
"""
import asyncio
import secrets
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from app.config import load_settings
from app.xui import XUIClient


async def main(days: int, count: int):
    settings = load_settings()

    xui = XUIClient(
        settings.xui_base_url,
        settings.xui_api_token,
        settings.xui_sub_uri,
    )

    target_ids = await xui.active_target_inbound_ids(
        settings.target_inbound_ids,
        settings.target_protocols,
        settings.auto_attach_all_enabled,
    )

    if not target_ids:
        print("ERROR: не найдены target inbound ids", file=sys.stderr)
        await xui.close()
        sys.exit(1)
    urls = []

    for i in range(count):
        email = f"ready-{days}d-{secrets.token_hex(6)}"

        client = {
            "email": email,
            "totalGB": 0,
            "expiryTime": -(days * 24 * 60 * 60 * 1000),
            "tgId": 0,
            "limitHwid": 3,
            "limitIp": 0,
            "enable": True,
            "comment": f"ready {days}d",
        }

        try:
            await xui.create_client(client, target_ids)
            created = await xui.get_client(email)
            if not created:
                print(f"# failed fetch {email}", file=sys.stderr)
                continue
            data = created.get("client") or created
            sub_id = data.get("subId")
            if not sub_id:
                print(f"# no subId for {email}", file=sys.stderr)
                continue

            url = await xui.subscription_url(sub_id)
            if not url:
                # fallback: собрать вручную
                base = settings.xui_sub_uri.rstrip("/")
                url = f"{base}/{sub_id}"

            urls.append(url)
        except Exception as exc:
            print(f"# error {email}: {exc}", file=sys.stderr)

    await xui.close()

    for url in urls:
        print(url)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print("Usage: python3 gen_ready_keys.py <days> <count>", file=sys.stderr)
        sys.exit(1)
    asyncio.run(main(int(sys.argv[1]), int(sys.argv[2])))
