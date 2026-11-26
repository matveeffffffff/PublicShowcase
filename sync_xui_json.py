import sqlite3
import json
import shutil
import subprocess
import time
from datetime import datetime

DB = "/etc/x-ui/x-ui.db"
BACKUP = f"/etc/x-ui/x-ui.db.bak_sync_{datetime.now().strftime('%Y%m%d_%H%M')}"

# 1. Стоп x-ui
subprocess.run(["systemctl", "stop", "x-ui"])
time.sleep(2)
print("x-ui остановлен")

# 2. Бэкап
shutil.copy2(DB, BACKUP)
print(f"Backup: {BACKUP}")

# 3. Открыть БД
con = sqlite3.connect(DB)
cur = con.cursor()

# Прочитать всех клиентов
cur.execute("SELECT email, enable, expiry_time, total_gb, limit_ip, limit_hwid, tg_id, comment, sub_id FROM clients")
clients = {}
for row in cur.fetchall():
    email, enable, exp, total, lip, lhw, tg, comment, subid = row
    clients[email] = {
        "enable": bool(enable),
        "expiryTime": exp or 0,
        "totalGB": total or 0,
        "limitIp": lip or 0,
        "limitHwid": lhw or 0,
        "tgId": tg or 0,
        "comment": comment or "",
        "subId": subid or "",
    }
print(f"Клиентов в clients: {len(clients)}")

# Обновить JSON в inbound 20 и 22
for inbound_id in (20, 22):
    cur.execute("SELECT settings FROM inbounds WHERE id=?", (inbound_id,))
    row = cur.fetchone()
    if not row:
        print(f"inbound {inbound_id} не найден")
        continue
    settings = json.loads(row[0])
    js_clients = settings.get("clients") or []
    updated = 0
    for c in js_clients:
        email = c.get("email")
        src = clients.get(email)
        if not src:
            continue
        c["enable"] = src["enable"]
        c["expiryTime"] = src["expiryTime"]
        c["totalGB"] = src["totalGB"]
        c["limitIp"] = src["limitIp"]
        c["limitHwid"] = src["limitHwid"]
        if src["tgId"]:
            c["tgId"] = src["tgId"]
        if src["subId"]:
            c["subId"] = src["subId"]
        if src["comment"]:
            c["comment"] = src["comment"]
        updated += 1
    settings["clients"] = js_clients
    cur.execute("UPDATE inbounds SET settings=? WHERE id=?",
                (json.dumps(settings, ensure_ascii=False), inbound_id))
    print(f"inbound {inbound_id}: обновлено {updated} клиентов в JSON")

# Обновить client_traffics
cur.execute("""
UPDATE client_traffics
SET enable = (SELECT enable FROM clients WHERE clients.email = client_traffics.email),
    expiry_time = (SELECT expiry_time FROM clients WHERE clients.email = client_traffics.email),
    total = (SELECT total_gb FROM clients WHERE clients.email = client_traffics.email)
WHERE email IN (SELECT email FROM clients)
""")
print(f"client_traffics обновлено: {cur.rowcount}")

con.commit()
con.close()

# 4. Старт x-ui
subprocess.run(["systemctl", "start", "x-ui"])
time.sleep(5)
print("x-ui запущен")
