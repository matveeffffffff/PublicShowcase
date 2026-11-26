import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
from app.config import load_settings
from app.db import init_db, User
from app.xui import XUIClient
from sqlalchemy import select

async def main():
    s = load_settings()
    engine, Session = await init_db(s.db_url)
    xui = XUIClient(s.xui_base_url, s.xui_api_token, s.xui_sub_uri)
    target_ids = await xui.active_target_inbound_ids(s.target_inbound_ids, s.target_protocols, s.auto_attach_all_enabled)
    expiry = int((datetime.now(timezone.utc) + timedelta(days=30)).timestamp() * 1000)
    
    async with Session() as session:
        users = (await session.execute(select(User).where(User.sub_id.isnot(None)))).scalars().all()
        print(f"Найдено {len(users)} пользователей")
        for u in users:
            if await xui.get_client(u.xui_email): 
                continue
            c = {"email": u.xui_email, "subId": u.sub_id, "totalGB": 0, "expiryTime": expiry, "tgId": u.tg_id, "limitIp": 3, "enable": True, "comment": f"Restored {u.tg_id}"}
            try:
                await xui.create_client(c, target_ids)
                print(f"OK: {u.xui_email}")
            except Exception as e:
                print(f"FAIL: {u.xui_email} - {e}")
    await xui.close()
    await engine.dispose()

if __name__ == "__main__":
    asyncio.run(main())
