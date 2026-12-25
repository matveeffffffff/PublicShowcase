from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

from sqlalchemy import DateTime, Numeric, String, BigInteger, Text, Integer, Boolean, inspect, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tg_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    username: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    first_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    xui_email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    sub_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    referral_code: Mapped[Optional[str]] = mapped_column(String(32), unique=True, nullable=True)
    referred_by: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    is_blocked: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    promo_code: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class Order(Base):
    __tablename__ = "orders"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    public_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    tg_id: Mapped[int] = mapped_column(BigInteger, index=True)
    plan_code: Mapped[str] = mapped_column(String(64))
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    days: Mapped[int] = mapped_column(Integer)
    traffic_gb: Mapped[int] = mapped_column(Integer, default=0)
    subscription_mode: Mapped[str] = mapped_column(String(16), default="new")
    subscription_email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    payment_id: Mapped[Optional[str]] = mapped_column(String(128), unique=True, nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="pending", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    paid_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    promo_code: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    discount_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=0)


class SupportMessage(Base):
    __tablename__ = "support_messages"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tg_id: Mapped[int] = mapped_column(BigInteger, index=True)
    admin_chat_id: Mapped[int] = mapped_column(BigInteger)
    admin_message_id: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class TrialClaim(Base):
    __tablename__ = "trial_claims"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tg_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    claimed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class PromoCode(Base):
    __tablename__ = "promo_codes"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    discount_percent: Mapped[int] = mapped_column(Integer, default=0)
    max_uses: Mapped[int] = mapped_column(Integer, default=0)
    uses: Mapped[int] = mapped_column(Integer, default=0)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

class Activation(Base):
    __tablename__ = "activations"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    order_id: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    days: Mapped[int] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(String(32), default="digiseller")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )
    used_by: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    used_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="available", nullable=False)

async def create_or_reactivate_promo(
    session: AsyncSession,
    code: str,
    discount_percent: int,
    max_uses: int,
) -> tuple[PromoCode, bool]:
    normalized_code = code.strip().upper()
    discount = max(0, min(int(discount_percent), 100))
    promo = (await session.execute(select(PromoCode).where(PromoCode.code == normalized_code))).scalar_one_or_none()
    if promo is None:
        promo = PromoCode(code=normalized_code, discount_percent=discount, max_uses=max_uses)
        session.add(promo)
        return promo, True
    if promo.enabled:
        raise ValueError("Такой промокод уже существует.")
    promo.discount_percent = discount
    promo.max_uses = max_uses
    promo.enabled = True
    return promo, False


class ReminderLog(Base):
    __tablename__ = "reminder_logs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tg_id: Mapped[int] = mapped_column(BigInteger, index=True)
    email: Mapped[str] = mapped_column(String(255))
    days_left: Mapped[int] = mapped_column(Integer)
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class RouterAlert(Base):
    __tablename__ = "router_alerts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tg_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True, index=True)
    email: Mapped[str] = mapped_column(String(255), index=True)
    sub_id: Mapped[str] = mapped_column(String(255), index=True)
    reason: Mapped[str] = mapped_column(String(64))
    details: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class RouterSignalSnapshot(Base):
    __tablename__ = "router_signal_snapshots"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    sub_id: Mapped[str] = mapped_column(String(255), index=True)
    email: Mapped[str] = mapped_column(String(255), index=True)
    tg_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True, index=True)
    hwid_count: Mapped[int] = mapped_column(Integer, default=0)
    hwid_limit: Mapped[int] = mapped_column(Integer, default=0)
    ip_count: Mapped[int] = mapped_column(Integer, default=0)
    ip_limit: Mapped[int] = mapped_column(Integer, default=0)
    last_online: Mapped[int] = mapped_column(BigInteger, default=0)
    up_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    down_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    sampled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


async def init_db(database_url: str):
    engine = create_async_engine(database_url, pool_pre_ping=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_add_legacy_columns)
    return engine, async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


def _add_legacy_columns(conn) -> None:
    columns = {column["name"] for column in inspect(conn).get_columns("orders")}
    if "subscription_mode" not in columns:
        conn.exec_driver_sql("ALTER TABLE orders ADD COLUMN subscription_mode VARCHAR(16) NOT NULL DEFAULT 'new'")
    if "subscription_email" not in columns:
        conn.exec_driver_sql("ALTER TABLE orders ADD COLUMN subscription_email VARCHAR(255)")
    if "promo_code" not in columns:
        conn.exec_driver_sql("ALTER TABLE orders ADD COLUMN promo_code VARCHAR(64)")
    if "discount_amount" not in columns:
        conn.exec_driver_sql("ALTER TABLE orders ADD COLUMN discount_amount NUMERIC(12, 2) DEFAULT 0")

    user_columns = {column["name"] for column in inspect(conn).get_columns("users")}
    for name, definition in {
        "referral_code": "VARCHAR(32)",
        "referred_by": "BIGINT",
        "is_blocked": "BOOLEAN NOT NULL DEFAULT FALSE",
        "promo_code": "VARCHAR(64)",
    }.items():
        if name not in user_columns:
            conn.exec_driver_sql(f"ALTER TABLE users ADD COLUMN {name} {definition}")

    activation_columns = {column["name"] for column in inspect(conn).get_columns("activations")}
    if "status" not in activation_columns:
        conn.exec_driver_sql(
            "ALTER TABLE activations ADD COLUMN status VARCHAR(16) NOT NULL DEFAULT 'available'"
        )
        conn.exec_driver_sql(
            "UPDATE activations SET status = 'activated' WHERE used_by IS NOT NULL"
        )


async def get_or_create_user(session: AsyncSession, tg_id: int, username: str | None, first_name: str | None) -> User:
    user = (await session.execute(select(User).where(User.tg_id == tg_id))).scalar_one_or_none()
    if user is None:
        user = User(tg_id=tg_id, username=username, first_name=first_name)
        session.add(user)
    else:
        if username is not None:
            user.username = username
        if first_name is not None:
            user.first_name = first_name
    await session.commit()
    await session.refresh(user)
    return user



async def get_activation_by_order(session: AsyncSession, order_id: str) -> Activation | None:
    return (
        await session.execute(select(Activation).where(Activation.order_id == order_id))
    ).scalar_one_or_none()


async def get_activation_by_code(session: AsyncSession, code: str) -> Activation | None:
    return (
        await session.execute(select(Activation).where(Activation.code == code))
    ).scalar_one_or_none()


async def create_activation(
    session: AsyncSession, code: str, order_id: str, days: int, source: str = "digiseller"
) -> Activation:
    act = Activation(code=code, order_id=order_id, days=days, source=source, status="available")
    session.add(act)
    await session.commit()
    await session.refresh(act)
    return act


async def claim_activation(session: AsyncSession, code: str, tg_id: int) -> Activation | None:
    result = await session.execute(
        update(Activation)
        .where(
            Activation.code == code,
            Activation.status == "available",
            Activation.used_by.is_(None),
        )
        .values(
            used_by=tg_id,
            used_at=datetime.now(timezone.utc),
            status="activating",
        )
        .returning(Activation)
    )
    activation = result.scalar_one_or_none()
    await session.commit()
    return activation


async def complete_activation(session: AsyncSession, code: str, tg_id: int) -> bool:
    result = await session.execute(
        update(Activation)
        .where(
            Activation.code == code,
            Activation.used_by == tg_id,
            Activation.status == "activating",
        )
        .values(status="activated")
    )
    await session.commit()
    return result.rowcount == 1


async def fail_activation(session: AsyncSession, code: str, tg_id: int) -> None:
    await session.execute(
        update(Activation)
        .where(
            Activation.code == code,
            Activation.used_by == tg_id,
            Activation.status == "activating",
        )
        .values(status="failed")
    )
    await session.commit()
