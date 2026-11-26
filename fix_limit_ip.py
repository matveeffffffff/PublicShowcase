import json
import subprocess

XUI_BASE = "https://xyzvpn.lol:35077/ZKxLAYBQM210efPJlc"
XUI_TOKEN = "AWPgsfKMC8k3th7eUhnUIqLftULcUYy05SCalqu5QDwYuHZX"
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
