import json
import os
import urllib.request
import ssl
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


XUI_BASE = _load_env("XUI_BASE_URL").rstrip("/")
XUI_TOKEN = _load_env("XUI_API_TOKEN")
if not XUI_BASE or not XUI_TOKEN:
    raise SystemExit("Set XUI_BASE_URL and XUI_API_TOKEN in the environment or in .env")
HWID_LIMIT = 3

ctx = ssl.create_default_context()
ctx.check_hostname = False
ctx.verify_mode = ssl.CERT_NONE


def req(method, path, body=None):
    url = XUI_BASE + path
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method)
    r.add_header("Authorization", f"Bearer {XUI_TOKEN}")
    r.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(r, context=ctx, timeout=30) as resp:
        return json.loads(resp.read().decode())


def main():
    data = req("GET", "/panel/api/clients/list")
    objs = data.get("obj") or []
    targets = [o["email"] for o in objs if int(o.get("limitIp") or 0) > 0]
    print(f"Найдено клиентов с limitIp>0: {len(targets)}")
    if not targets:
        print("Нечего обновлять")
        return

    updated = failed = 0
    for i in range(0, len(targets), 50):
        batch = targets[i:i + 50]
        payload = {
            "emails": batch,
            "limitHwid": HWID_LIMIT,
            "limitIp": 0,
            "addDays": 0,
            "addBytes": 0,
            "flow": "",
        }
        try:
            res = req("POST", "/panel/api/clients/bulkAdjust", payload)
            ok = bool(res.get("success"))
        except Exception as e:
            ok = False
            res = str(e)
        print(f"batch {i // 50 + 1} ({len(batch)} шт): ok={ok} :: {str(res)[:120]}")
        if ok:
            updated += len(batch)
        else:
            failed += len(batch)

    print(f"\nИТОГО: обновлено={updated}, ошибок={failed}")


main()
