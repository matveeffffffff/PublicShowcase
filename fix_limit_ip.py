import json
import os
import subprocess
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
HEADERS = [
    "-H", f"Authorization: Bearer {XUI_TOKEN}",
    "-H", "Content-Type: application/json",
]


def req(method, path, body=None):
    args = ["curl", "-sk", "-X", method, XUI_BASE + path] + HEADERS
    if body is not None:
        args += ["-d", json.dumps(body)]
    out = subprocess.check_output(args, timeout=30)
    return json.loads(out.decode())


def main():
    data = req("GET", "/panel/api/clients/list")
    objs = data.get("obj") or []
    targets = [o["email"] for o in objs if int(o.get("limitIp") or 0) > 0]
    print(f"Найдено клиентов с limitIp>0: {len(targets)}")

    ok_n = fail_n = 0
    for idx, email in enumerate(targets, 1):
        try:
            res = req("POST", f"/panel/api/clients/update/{email}",
                      {"email": email, "limitIp": 0, "limitHwid": HWID_LIMIT})
            ok = bool(res.get("success"))
        except Exception as e:
            ok = False
            res = str(e)
        if ok:
            ok_n += 1
        else:
            fail_n += 1
            print(f"FAIL {email}: {str(res)[:150]}")
        if idx % 20 == 0:
            print(f"... {idx}/{len(targets)}")

    print(f"\nИТОГО: успешно={ok_n}, ошибок={fail_n}")


main()
