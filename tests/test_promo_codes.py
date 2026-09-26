import unittest

from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db import Base, PromoCode, create_or_reactivate_promo


class PromoCodeReactivationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.session_factory = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_reactivates_disabled_promo_instead_of_creating_duplicate(self):
        async with self.session_factory() as session:
            promo = PromoCode(code="VIP10", discount_percent=10, max_uses=1, enabled=False, uses=1)
            session.add(promo)
            await session.commit()

            promo, created = await create_or_reactivate_promo(session, "VIP10", 25, 3)

            self.assertFalse(created)
            self.assertEqual(promo.code, "VIP10")
            self.assertTrue(promo.enabled)
            self.assertEqual(promo.discount_percent, 25)
            self.assertEqual(promo.max_uses, 3)
            self.assertEqual(promo.uses, 1)
            self.assertEqual(
                await session.scalar(select(func.count(PromoCode.id)).where(PromoCode.code == "VIP10")),
                1,
            )


if __name__ == "__main__":
    unittest.main()
