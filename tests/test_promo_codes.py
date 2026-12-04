import unittest

from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db import (
    Activation,
    Base,
    PromoCode,
    _add_legacy_columns,
    claim_activation,
    complete_activation,
    create_or_reactivate_promo,
    fail_activation,
)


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

    async def test_activation_code_can_be_claimed_only_once(self):
        async with self.session_factory() as session:
            session.add(Activation(code="XYZ-1234ABCD", order_id="digiseller:42", days=30))
            await session.commit()

        async with self.session_factory() as first_session:
            claimed = await claim_activation(first_session, "XYZ-1234ABCD", 1001)
        async with self.session_factory() as second_session:
            second_claim = await claim_activation(second_session, "XYZ-1234ABCD", 1002)

        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.used_by, 1001)
        self.assertEqual(claimed.status, "activating")
        self.assertIsNone(second_claim)

        async with self.session_factory() as session:
            self.assertTrue(await complete_activation(session, "XYZ-1234ABCD", 1001))
            self.assertFalse(await complete_activation(session, "XYZ-1234ABCD", 1001))

    async def test_failed_activation_claim_stays_reserved(self):
        async with self.session_factory() as session:
            session.add(Activation(code="XYZ-ABCD1234", order_id="digiseller:43", days=30))
            await session.commit()
            self.assertIsNotNone(await claim_activation(session, "XYZ-ABCD1234", 1001))
            await fail_activation(session, "XYZ-ABCD1234", 1001)
            self.assertIsNone(await claim_activation(session, "XYZ-ABCD1234", 1002))

    async def test_migration_marks_legacy_used_codes_as_activated(self):
        async with self.engine.begin() as conn:
            await conn.exec_driver_sql("ALTER TABLE activations DROP COLUMN status")
            await conn.exec_driver_sql(
                "INSERT INTO activations "
                "(code, order_id, days, source, created_at, used_by) "
                "VALUES ('XYZ-LEGACY01', 'legacy:1', 30, 'legacy', CURRENT_TIMESTAMP, 1001)"
            )
            await conn.run_sync(_add_legacy_columns)

        async with self.session_factory() as session:
            activation = (
                await session.execute(select(Activation).where(Activation.order_id == "legacy:1"))
            ).scalar_one()
            self.assertEqual(activation.status, "activated")


if __name__ == "__main__":
    unittest.main()
