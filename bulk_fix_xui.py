import json
import os
import re
import ssl
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path


def _load_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if value:
        return value
    env_file = Path(__file__).resolve().parent / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line.startswith(f"{name}="):
                return line.split("=", 1)[1].strip()
    return ""


XUI = _load_env("XUI_BASE_URL").rstrip("/")
TOKEN = _load_env("XUI_API_TOKEN")
if not XUI or not TOKEN:
    raise SystemExit("Set XUI_BASE_URL and XUI_API_TOKEN in the environment or in .env")
NOW = datetime.now(timezone.utc)
NOW_MS = int(NOW.timestamp() * 1000)

ctx = ssl.create_default_context()
ctx.check_hostname = False
ctx.verify_mode = ssl.CERT_NONE


def req(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(XUI + path, data=data, method=method)
    r.add_header("Authorization", f"Bearer {TOKEN}")
    r.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(r, context=ctx, timeout=30) as resp:
        return json.loads(resp.read().decode())


def parse_days(email):
    m = re.match(r"^ready-(\d+)d-", email)
    return int(m.group(1)) if m else None


def main():
    data = req("GET", "/panel/api/clients/list")
    objs = data.get("obj") or []
    print(f"Клиентов в панели: {len(objs)}")

    ok_n = fail_n = skip_n = 0
    for o in objs:
        email = o["email"]
        uuid = o.get("uuid") or o.get("id") or ""
        if not uuid:
            print(f"SKIP (no uuid): {email}")
            skip_n += 1
            continue

        # базовые значения
        enable = bool(o.get("enable"))
        expiry = int(o.get("expiryTime") or 0)
        limit_hwid = 3
        limit_ip = 0

        # сохраняем особые лимиты (customer hwid=5)
        cur_hwid = int(o.get("limitHwid") or 0)
        if cur_hwid == 5:
            limit_hwid = 5

        # ready-* без трафика → обновить expiry (не тикает до активации)
        days = parse_days(email)
        if days is not None:
            up = int(o.get("up") or 0)
            down = int(o.get("down") or 0)
            if up == 0 and down == 0:
                expiry = int((NOW + timedelta(days=days)).timestamp() * 1000)
            enable = True  # ready-* всегда enabled

        # tg-* с истёкшим сроком → disabled
        elif expiry and expiry < NOW_MS:
            enable = False

        payload = {
            "email": email,
            "id": uuid,
            "uuid": uuid,
            "subId": o.get("subId") or "",
            "auth": o.get("auth") or "",
            "comment": o.get("comment") or "",
            "enable": enable,
            "expiryTime": expiry,
            "flow": o.get("flow") or "",
            "group": o.get("group") or "",
            "limitHwid": limit_hwid,
            "limitIp": limit_ip,
            "password": o.get("password") or "",
            "reset": 0, "resetDay": 0, "resetMax": 0,
            "security": o.get("security") or "auto",
            "tgId": int(o.get("tgId") or 0),
            "totalGB": int(o.get("totalGB") or 0),
            "trafficReset": "never",
            "trafficResetDay": 1,
        }

        try:
            res = req("POST", f"/panel/api/clients/update/{email}", payload)
            if res.get("success"):
                ok_n += 1
                if ok_n % 20 == 0:
                    print(f"... обновлено {ok_n}")
            else:
                fail_n += 1
                print(f"FAIL {email}: {res}")
        except Exception as e:
            fail_n += 1
            print(f"ERR {email}: {e}")

    print(f"\nИТОГО: ok={ok_n}, fail={fail_n}, skip={skip_n}")


main()
