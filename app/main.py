from __future__ import annotations

import asyncio
import re
import hashlib
import hmac
import html
import io
import json
import logging
import secrets
import site
import string
import uuid
import base64
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import httpx

site.addsitedir(str(Path(__file__).resolve().parent.parent / ".venv" / "Lib" / "site-packages"))

from aiogram import Bot, Dispatcher, F, Router
from aiogram import BaseMiddleware
from typing import Any, Awaitable, Callable
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeChat,
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
    ReplyKeyboardMarkup,
)
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import PlainTextResponse, JSONResponse
from starlette.formparsers import MultiPartException
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

from .config import Settings, load_settings, Plan
from .db import (
    init_db,
    User,
    Order,
    PromoCode,
    ReminderLog,
    SupportMessage,
    TrialClaim,
    RouterAlert,
    RouterSignalSnapshot,
    Activation,
    get_or_create_user,
    create_or_reactivate_promo,
    get_activation_by_order,
    get_activation_by_code,
    create_activation,
    claim_activation,
    complete_activation,
    fail_activation,
)
from .payments import (
    DigisellerClient,
    DigisellerError,
    HeleketClient,
    SmerchClient,
    YooKassaClient,
)
from .qr_generator import generate_qr_png
from .router_monitor import (
    collect_router_alert_candidates,
    collect_router_signal_snapshots,
    traffic_rate_is_router_candidate,
)
from .server_health import (
    HEARTBEAT_STALE_SECONDS,
    build_server_inventory,
    format_mtr_result,
    probe_mtr_endpoint,
    probe_tls_endpoint,
)
from .xui import XUIClient, XUIError, ms

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("vpn-bot")

settings: Settings = load_settings()

bot = Bot(settings.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
router = Router()
dp.include_router(router)
web = FastAPI(title=f"{settings.bot_name} bot")

xui = XUIClient(settings.xui_base_url, settings.xui_api_token, settings.xui_sub_uri)
yk = YooKassaClient(settings.yookassa_shop_id, settings.yookassa_secret_key)
heleket_merchant_id = (
    (settings.heleket_test_merchant_id or settings.heleket_merchant_id)
    if settings.heleket_use_test
    else settings.heleket_merchant_id
)
heleket_api_key = settings.heleket_test_api_key if settings.heleket_use_test else settings.heleket_api_key
heleket = (
    HeleketClient(heleket_merchant_id, heleket_api_key, settings.heleket_api_url)
    if (
        heleket_merchant_id
        and heleket_api_key
    )
    else None
)

smerch = (
    SmerchClient(settings.smerch_api_key, settings.smerch_api_url)
    if settings.smerch_api_key and settings.smerch_api_url
    else None
)

engine = None
Session = None
payment_lock = asyncio.Lock()
reminder_task = None

USER_COMMANDS = [
    BotCommand(command="start", description="Открыть главное меню"),
    BotCommand(command="referral", description="Получить реферальную ссылку"),
    BotCommand(command="promo", description="Применить промокод: /promo КОД"),
    BotCommand(command="promo_clear", description="Снять применённый промокод"),
    BotCommand(command="activate", description="Активировать код подписки"),
]

ADMIN_COMMANDS = [
    *USER_COMMANDS,
    BotCommand(command="admin", description="Открыть админ-панель"),
    BotCommand(command="stats", description="Показать статистику"),
    BotCommand(command="broadcast", description="Сделать рассылку"),
    BotCommand(command="block", description="Заблокировать пользователя"),
    BotCommand(command="unblock", description="Разблокировать пользователя"),
    BotCommand(command="promo_create", description="Создать промокод"),
    BotCommand(command="promo_generate", description="Сгенерировать промокод"),
    BotCommand(command="promo_delete", description="Отключить промокод"),
    BotCommand(command="refund", description="Запросить возврат заказа"),
    BotCommand(command="test_heleket_webhook", description="Проверить webhook Heleket"),
]


class SupportState(StatesGroup):
    waiting_message = State()


class AdminReplyState(StatesGroup):
    waiting_reply = State()


class ExistingSubscriptionState(StatesGroup):
    waiting_identifier = State()


class AdminBlockState(StatesGroup):
    waiting_tg_id = State()


MAIN_KB = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="💳 Оплатить подписку")],
        [KeyboardButton(text="Trial подписка🪐")],
        [KeyboardButton(text="👤 Моя подписка")],
        [KeyboardButton(text="💬 Поддержка")],
        [KeyboardButton(text="ℹ️ Информация")],
        [KeyboardButton(text="📢 Telegram-прокси")],
    ],
    resize_keyboard=True,
)


def subscription_actions_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🆕 Оплатить новую подписку", callback_data="purchase:new")],
            [InlineKeyboardButton(text="🔄 Продлить подписку", callback_data="purchase:renew")],
        ]
    )


def available_payment_methods() -> dict[str, str]:
    names = {}
    if settings.payment_sbp_enabled:
        names["sbp"] = "🇷🇺 СБП Юкасса"
    if settings.payment_stars_enabled:
        names["stars"] = "⭐ Telegram Stars"
    if settings.payment_crypto_enabled and heleket is not None:
        names["crypto"] = "₿ Криптовалюта (Heleket)"
    if settings.payment_smerch_enabled:
        names["smerch"] = "💠 СБП smerch.io"
    return names


def payment_methods_keyboard(mode: str = "new", email: str | None = None) -> InlineKeyboardMarkup:
    prefix = f"paymethod:{mode}:{email or ''}"
    rows = []
    for method, label in available_payment_methods().items():
        rows.append([InlineKeyboardButton(text=label, callback_data=f"{prefix}:{method}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def all_paid_plans() -> list[Plan]:
    return [*settings.plans, *settings.router_plans]


def plans_keyboard_for_method(method: str, mode: str = "new", email: str | None = None) -> InlineKeyboardMarkup:
    plans = all_paid_plans()
    if mode == "renew":
        is_router = bool(email and email.startswith("router-"))
        plans = [plan for plan in plans if plan.is_router == is_router]

    def label(plan: Plan) -> str:
        title = plan.title.removeprefix("Роутер · ") if plan.is_router else plan.title
        prefix = "🏠 Роутер" if plan.is_router else "📱 Устройства"
        if method == "stars":
            return f"{prefix} · {title} — {plan.stars_price} ⭐"
        return f"{prefix} · {title} — {plan.price:.2f} ₽"

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label(p), callback_data=f"buy:{mode}:{method}:{email or ''}:{p.code}")]
            for p in plans
        ]
    )


def test_plans_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Получить подписку", callback_data=f"testbuy:{p.code}")]
            for p in settings.test_plans
        ]
    )

def admin_main_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📊 Статистика", callback_data="adm2:stats")],
        [InlineKeyboardButton(text="🖥 Проверить серверы", callback_data="adm2:servers:check")],
        [InlineKeyboardButton(text="🚨 Подозрения на роутеры", callback_data="adm2:router:alerts")],
        [InlineKeyboardButton(text="🚫 Заблокировать пользователя", callback_data="adm2:block")],
        [InlineKeyboardButton(text="✅ Разблокировать пользователя", callback_data="adm2:unblock")],
        [InlineKeyboardButton(text="🔗 Ссылки для Plati", callback_data="adm2:gen_keys")],
        [InlineKeyboardButton(text="📋 Остатки пулов", callback_data="adm2:pools")],
        [InlineKeyboardButton(text="📣 Команды (рассылка/блокировка)", callback_data="admin:help")],
        [InlineKeyboardButton(text="✖ Закрыть", callback_data="adm2:close")],
    ])


def admin_days_kb(action: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="30д", callback_data=f"adm2:{action}:30"),
            InlineKeyboardButton(text="60д", callback_data=f"adm2:{action}:60"),
        ],
        [
            InlineKeyboardButton(text="90д", callback_data=f"adm2:{action}:90"),
            InlineKeyboardButton(text="180д", callback_data=f"adm2:{action}:180"),
        ],
        [InlineKeyboardButton(text="⬅ Назад", callback_data="adm2:gen_keys")],
    ])


def admin_ready_links_kb(page: int, pages: int, clients: list[dict]) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(
            text=f"🗑 Удалить {client['email']}",
            callback_data=f"adm2:ready:confirm:{client['email']}:{page}",
        )]
        for client in clients
    ]
    navigation = []
    if page > 0:
        navigation.append(InlineKeyboardButton(text="⬅", callback_data=f"adm2:ready:list:{page - 1}"))
    if page + 1 < pages:
        navigation.append(InlineKeyboardButton(text="➡", callback_data=f"adm2:ready:list:{page + 1}"))
    if navigation:
        rows.append(navigation)
    rows.extend([
        [InlineKeyboardButton(text="➕ Создать ссылки", callback_data="adm2:ready:create")],
        [InlineKeyboardButton(text="⬅ К ссылкам Plati", callback_data="adm2:gen_keys")],
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_ready_links_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Создать ссылки", callback_data="adm2:ready:create")],
        [InlineKeyboardButton(text="📋 Просмотреть ссылки", callback_data="adm2:ready:list:0")],
        [InlineKeyboardButton(text="🗑 Удалить ссылки по сроку", callback_data="adm2:ready:delete_menu")],
        [InlineKeyboardButton(text="⬅ Назад", callback_data="adm2:menu")],
    ])


READY_LINKS_PER_PAGE = 5
READY_LINKS_PER_BATCH = 20


def is_ready_link_email(email: str) -> bool:
    return bool(re.fullmatch(r"ready-(?:[1-9]\d{0,2})d-[0-9a-f]{12}", email))


async def ready_links_page(page: int) -> tuple[str, InlineKeyboardMarkup]:
    xui = XUIClient(settings.xui_base_url, settings.xui_api_token, settings.xui_sub_uri)
    try:
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        clients = [
            client for client in await xui.list_ready_clients()
            if client.get("enable", True)
            and (int(client.get("expiryTime") or 0) <= 0 or int(client.get("expiryTime") or 0) > now_ms)
        ]
        clients.sort(key=lambda client: str(client["email"]))
        pages = max(1, (len(clients) + READY_LINKS_PER_PAGE - 1) // READY_LINKS_PER_PAGE)
        page = min(max(page, 0), pages - 1)
        page_clients = clients[page * READY_LINKS_PER_PAGE:(page + 1) * READY_LINKS_PER_PAGE]
        lines = [f"🔗 <b>Ссылки Plati</b> · активных: <b>{len(clients)}</b>\n"]
        for index, client in enumerate(page_clients, start=page * READY_LINKS_PER_PAGE + 1):
            email = str(client["email"])
            duration = re.match(r"ready-(\d+)d-", email)
            days = f"{duration.group(1)}д" if duration else "срок неизвестен"
            sub_id = str(client.get("subId") or "")
            url = await xui.subscription_url(sub_id) if sub_id else None
            lines.append(f"{index}. <b>{html.escape(email)}</b> · {days}")
            lines.append(f"<code>{html.escape(url)}</code>" if url else "<i>Ссылка недоступна: нет subId/адреса подписки</i>")
        if not clients:
            lines.append("<i>Активных ссылок пока нет.</i>")
        return "\n".join(lines), admin_ready_links_kb(page, pages, page_clients)
    finally:
        await xui.close()


def existing_subscription_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(
                text="Уже есть активная подписка XYZvpn?",
                callback_data="existing_subscription",
            )]
        ]
    )


def payment_keyboard(url: str, public_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="💳 Оплатить по СБП Юкасса", url=url)],
            [InlineKeyboardButton(text="✅ Проверить оплату", callback_data=f"check:{public_id}")],
            [InlineKeyboardButton(text="❌ Отмена", callback_data=f"cancel:{public_id}")],
        ]
    )


def heleket_payment_keyboard(url: str, public_id: str, label: str = "₿ Криптовалюта (Heleket)") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label, url=url)],
            [InlineKeyboardButton(text="✅ Проверить оплату", callback_data=f"check:{public_id}")],
            [InlineKeyboardButton(text="❌ Отмена", callback_data=f"cancel:{public_id}")],
        ]
    )


def renew_subscriptions_keyboard(subscriptions: list[dict]) -> InlineKeyboardMarkup:
    buttons = []
    for subscription in subscriptions:
        client = subscription["client"]
        expiry = int(client.get("expiryTime") or 0)
        subscription_type = "🏠 Роутер" if subscription["email"].startswith("router-") else "📱 Устройства"
        if expiry < 0:
            expiry_text = f"после первого использования · {-expiry // 86_400_000}д"
        else:
            expiry_text = (
                datetime.fromtimestamp(expiry / 1000, tz=timezone.utc).strftime("%d.%m.%Y")
                if expiry else "без срока"
            )
            expiry_text = f"до {expiry_text}"
        buttons.append([InlineKeyboardButton(
            text=f"{subscription_type} · {subscription['email']} · {expiry_text}",
            callback_data=f"renewselect:{subscription['email']}",
        )])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def expiry_reminder_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔄 Продлить подписку", callback_data="purchase:renew")],
        ]
    )


ROUTING_RULE = (
    "happ://routing/add/eyJSb3V0ZU9yZGVyIjoiYmxvY2stcHJveHktZGlyZWN0IiwiVXNlQ2h1bmtGaWxlcyI6dHJ1ZSwiR2Vvc2l0ZVVybCI6Imh0dHBzOlwvXC9jZG4uanNkZWxpdnIubmV0XC9naFwvaHlkcmFwb25pcXVlXC9yb3Njb212cG4tZ2Vvc2l0ZUAyMDI2MDQxNTIyMzVcL3JlbGVhc2VcL2dlb3NpdGUuZGF0IiwiR2VvSXBVcmwiOiJodHRwczpcL1wvY2RuLmpzZGVsaXZyLm5ldFwvZ2hcL2h5ZHJhcG9uaXF1ZVwvcm9zY29tdnBuLWdlb2lwQDIwMjYwOTIzMDgzMFwvcmVsZWFzZVwvZ2VvaXAuZGF0IiwiUHJveHlJcCI6W10sIkJsb2NrSXAiOltdLCJOYW1lIjoiUm9zY29tVlBOIiwiRG9tYWluU3RyYXRlZ3kiOiJJUElmTm9uTWF0Y2giLCJSZW1vdGVETlNEb21haW4iOiJodHRwczpcL1wvOC44LjguOFwvZG5zLXF1ZXJ5IiwiUmVtb3RlRE5TSXAiOiI4LjguOC44IiwiRG9tZXN0aWNETlNUeXBlIjoiRG9IIiwiRG9tZXN0aWNETlNEb21haW4iOiJodHRwczpcL1wvNzcuODguOC44XC9kbnMtcXVlcnkiLCJSZW1vdGVETlNUeXBlIjoiRG9IIiwiUHJveHlTaXRlcyI6WyJnZW9zaXRlOmdvb2dsZS1wbGF5IiwiZ2Vvc2l0ZTpnaXRodWIiLCJnZW9zaXRlOnR3aXRjaC1hZHMiLCJnZW9zaXRlOnlvdXR1YmUiLCJnZW9zaXRlOnlvdXR1YmUiLCJnZW9zaXRlOnRlbGVncmFtIl0sIkZha2VEbnMiOmZhbHNlLCJEbnNIb3N0cyI6eyJsa2ZsMi5uYWxvZy5ydSI6IjIxMy4yNC42NC4xNzUiLCJsa25wZC5uYWxvZy5ydSI6IjIxMy4yNC42NC4xNzUiLCJsa25wZC5uYWxvZy5ydSI6IjIxMy4yNC42NC4xODEifSwiRGlyZWN0U2l0ZXMiOlsiZ2Vvc2l0ZTpwcml2YXRlIiwiZ2Vvc2l0ZTpjYXRlZ29yeS1ydSIsImdlb3NpdGU6d2hpdGVsaXN0IiwiZ2Vvc2l0ZTptaWNyb3NvZnQiLCJQcm94eVNpdGVzIjpbImdlb3NpdGU6d2luLXNweSIsImdlb3NpdGU6dG9ycmVudCIsImdlb3NpdGU6Y2F0ZWdvcnktYWRzIl0sIkRpcmVjdElwIjpbImdlb2lwOnByaXZhdGUiLCJnZW9pcDpk aXJlY3QiXSwiQmxvY2tTaXRlcyI6WyJnZW9zaXRlOndpbi1zcHkiLCJnZW9zaXRlOnRvcnJlbnQiLCJnZW9zaXRlOmNhdGVnb3J5LWFkcyJdLCJMYXN0VXBkYXRlZCI6MTc5MDE1MjMxMywiR2xvYmFsUHJveHkiOnRydWUsIkRvbWVzdGljRE5TSXAiOiI3Ny44OC44LjgifQ=="
)


ROUTING_RULE = (
    "happ://routing/add/eyJSb3V0ZU9yZGVyIjoiYmxvY2stcHJveHktZGlyZWN0IiwiVXNlQ2h1bmtGaWxlcyI6dHJ1ZSwiR2Vvc2l0ZVVybCI6Imh0dHBzOlwvXC9jZG4uanNkZWxpdnIubmV0XC9naFwvaHlkcmFwb25pcXVlXC9yb3Njb212cG4tZ2Vvc2l0ZUAyMDI2MDQxNTIyMzVcL3JlbGVhc2VcL2dlb3NpdGUuZGF0IiwiR2VvcGlVcmwiOiJodHRwczpcL1wvY2RuLmpzZGVsaXZyLm5ldFwvZ2hcL2h5ZHJhcG9uaXF1ZVwvcm9zY29tdnBuLWdlb2lwQDIwMjYwOTIzMDgzMFwvcmVsZWFzZVwvZ2VvaXAuZGF0IiwiUHJveHlJcCI6W10sIkJsb2NrSXAiOltdLCJOYW1lIjoiUm9zY29tVlBOIiwiRG9tYWluU3RyYXRlZ3kiOiJJUElmTm9uTWF0Y2giLCJSZW1vdGVETlNEb21haW4iOiJodHRwczpcL1wvOC44LjguOFwvZG5zLXF1ZXJ5IiwiUmVtb3RlRE5TSXAiOiI4LjguOC44IiwiRG9tZXN0aWNETlNUeXBlIjoiRG9IIiwiRG9tZXN0aWNETlNEb21haW4iOiJodHRwczpcL1wvNzcuODguOC44XC9kbnMtcXVlcnkiLCJSZW1vdGVETlNUeXBlIjoiRG9IIiwiUHJveHlTaXRlcyI6WyJnZW9zaXRlOmdvb2dsZS1wbGF5IiwiZ2Vvc2l0ZTpnaXRodWIiLCJnZW9zaXRlOnR3aXRjaC1hZHMiLCJnZW9zaXRlOnlvdXR1YmUiLCJnZW9zaXRlOnRlbGVncmFtIl0sIkZha2VEbnMiOmZhbHNlLCJEbnNIb3N0cyI6eyJsa2ZsMi5uYWxvZy5ydSI6IjIxMy4yNC42NC4xNzUiLCJsa25wZC5uYWxvZy5ydSI6IjIxMy4yNC42NC4xODEifSwiRGlyZWN0U2l0ZXMiOlsiZ2Vvc2l0ZTpwcml2YXRlIiwiZ2Vvc2l0ZTpjYXRlZ29yeS1ydSIsImdlb3NpdGU6d2hpdGVsaXN0IiwiZ2Vvc2l0ZTptaWNyb3NvZnQiLCJnZW9zaXRlOmFwcGxlIiwiZ2Vvc2l0ZTplcGljZ2FtZXMiLCJnZW9zaXRlOnJpb3QiLCJnZW9zaXRlOmVzY2FwZWZyb210YXJrb3YiLCJnZW9zaXRlOnN0ZWFtIiwiZ2Vvc2l0ZTp0d2l0Y2giLCJnZW9zaXRlOnBpbnRlcmVzdCIsImdlb3NpdGU6ZmFjZWl0Il0sIkRpcmVjdElwIjpbImdlb2lwOnByaXZhdGUiLCJnZW9pcDpk aXJlY3QiXSwiQmxvY2tTaXRlcyI6WyJnZW9zaXRlOndpbi1zcHkiLCJnZW9zaXRlOnRvcnJlbnQiLCJnZW9zaXRlOmNhdGVnb3J5LWFkcyJdLCJMYXN0VXBkYXRlZCI6MTc5MDE1MjMxMywiR2xvYmFsUHJveHkiOnRydWUsIkRvbWVzdGljRE5TSXAiOiI3Ny44OC44LjgifQ=="
)




INCY_ROUTING_RULE = (
    "incy://routing/onadd/eyJOYW1lIjoiUm9zY29tVlBOIFdoaXRlbGlzdCIsIkdsb2JhbFByb3h5IjoidHJ1ZSIsIlVzZUNodW5rRmlsZXMiOiJ0cnVlIiwiUmVtb3RlRG5zIjoiOC44LjguOCIsIkRvbWVzdGljRG5zIjoiNzcuODguOC44IiwiUmVtb3RlRE5TVHlwZSI6IkRvSCIsIlJlbW90ZUROU0RvbWFpbiI6Imh0dHBzOi8vOC44LjguOC9kbnMtcXVlcnkiLCJSZW1vdGVETlNJUCI6IjguOC44LjgiLCJEb21lc3RpY0ROU1R5cGUiOiJEb0giLCJEb21lc3RpY0ROU0RvbWFpbiI6Imh0dHBzOi8vNzcuODguOC44L2Rucy1xdWVyeSIsIkRvbWVzdGljRE5TSVAiOiI3Ny44OC44LjgiLCJHZW9pcHVybCI6Imh0dHBzOi8vY2RuLmpzZGVsaXZyLm5ldC9naC9oeWRyYXBv bmlxdWUvcm9zY29tdnBuLWdlb2lwL3JlbGVhc2UvZ2VvaXAuZGF0IiwiR2Vvc2l0ZXVybCI6Imh0dHBzOi8vY2RuLmpzZGVsaXZyLm5ldC9naC9oeWRyYXBv bmlxdWUvcm9zY29tdnBuLWdlb3NpdGUvcmVsZWFzZS9nZW9zaXRlLmRhdCIsIkxhc3RVcGRhdGVkIjoiMTc5MDMyNjAxNiIsIkRuc0hvc3RzIjp7ImxrZmwyLm5hbG9nLnJ1IjoiMjEzLjI0LjY0LjE3NSIsImxrbnBkLm5hbG9nLnJ1IjoiMjEzLjI0LjY0LjE4MSJ9LCJSb3V0ZU9yZGVyIjoiYmxvY2stcHJveHktZGlyZWN0IiwiRGlyZWN0U2l0ZXMiOlsiZ2Vvc2l0ZTpwcml2YXRlIiwiZ2Vvc2l0ZTp3aGl0ZWxpc3QiXSwiRGlyZWN0SXAiOlsiZ2VvaXA6cHJpdmF0ZSIsImdlb2lwOndoaXRlbGlzdCJdLCJQcm94eVNpdGVzIjpbXSwiUHJveHlJcCI6W10sIkJsb2NrU2l0ZXMiOlsiZ2Vvc2l0ZTp3aW4tc3B5IiwiZ2Vvc2l0ZTp0b3JyZW50IiwiZ2Vvc2l0ZTpjYXRlZ29yeS1hZHMiXSwiQmxvY2tJcCI6W10sIkRvbWFpblN0cmF0ZWd5IjoiSVBJZk5vbk1hdGNoIiwiRmFrZUROUyI6ImZhbHNlIn0K"
)











ROUTING_RULE_DATA = {
    "RouteOrder": "block-proxy-direct",
    "UseChunkFiles": True,
    "GeositeUrl": "https://cdn.jsdelivr.net/gh/hydraponique/roscomvpn-geosite@202604152235/release/geosite.dat",
    "GeoipUrl": "https://cdn.jsdelivr.net/gh/hydraponique/roscomvpn-geoip@202609230830/release/geoip.dat",
    "ProxyIp": [],
    "BlockIp": [],
    "Name": "XYZvpn",
    "DomainStrategy": "IPIfNonMatch",
    "RemoteDNSDomain": "https://8.8.8.8/dns-query",
    "RemoteDNSIp": "8.8.8.8",
    "DomesticDNSType": "DoH",
    "DomesticDNSDomain": "https://77.88.8.8/dns-query",
    "RemoteDNSType": "DoH",
    "ProxySites": ["geosite:google-play", "geosite:github", "geosite:twitch-ads", "geosite:youtube", "geosite:telegram"],
    "FakeDns": False,
    "DnsHosts": {"lkfl2.nalog.ru": "213.24.64.175", "lknpd.nalog.ru": "213.24.64.181"},
    "DirectSites": [
        "geosite:private", "geosite:category-ru", "geosite:whitelist", "geosite:microsoft",
        "geosite:microsoft", "geosite:apple", "geosite:epicgames", "geosite:riot",
        "geosite:escapefromtarkov", "geosite:steam", "geosite:twitch", "geosite:pinterest", "geosite:faceit",
    ],
    "DirectIp": ["geoip:private", "geoip:direct"],
    "BlockSites": ["geosite:win-spy", "geosite:torrent", "geosite:category-ads"],
    "LastUpdated": 1790152313,
    "GlobalProxy": True,
    "DomesticDNSIp": "77.88.8.8",
}
ROUTING_RULE = "happ://routing/add/" + base64.b64encode(
    json.dumps(ROUTING_RULE_DATA, separators=(",", ":")).replace("/", r"\/").encode("utf-8")
).decode("ascii")

INCY_ROUTING_RULE_DATA = {
    "Name": "XYZvpn",
    "GlobalProxy": "true",
    "UseChunkFiles": "true",
    "RemoteDns": "8.8.8.8",
    "DomesticDns": "77.88.8.8",
    "RemoteDNSType": "DoH",
    "RemoteDNSDomain": "https://8.8.8.8/dns-query",
    "RemoteDNSIP": "8.8.8.8",
    "DomesticDNSType": "DoH",
    "DomesticDNSDomain": "https://77.88.8.8/dns-query",
    "DomesticDNSIP": "77.88.8.8",
    "Geoipurl": "https://cdn.jsdelivr.net/gh/hydraponique/roscomvpn-geoip/release/geoip.dat",
    "Geositeurl": "https://cdn.jsdelivr.net/gh/hydraponique/roscomvpn-geosite/release/geosite.dat",
    "LastUpdated": "1790326016",
    "DnsHosts": {"lkfl2.nalog.ru": "213.24.64.175", "lknpd.nalog.ru": "213.24.64.181"},
    "RouteOrder": "block-proxy-direct",
    "DirectSites": [
        "geosite:private", "geosite:category-ru", "geosite:whitelist", "geosite:microsoft",
        "geosite:apple", "geosite:epicgames", "geosite:riot", "geosite:escapefromtarkov",
        "geosite:steam", "geosite:twitch", "geosite:pinterest", "geosite:faceit",
    ],
    "DirectIp": ["geoip:private", "geoip:direct"],
    "ProxySites": ["geosite:google-play", "geosite:github", "geosite:twitch-ads", "geosite:youtube", "geosite:telegram"],
    "ProxyIp": [],
    "BlockSites": ["geosite:win-spy", "geosite:torrent", "geosite:category-ads"],
    "BlockIp": [],
    "DomainStrategy": "IPIfNonMatch",
    "FakeDNS": "false",
}
INCY_ROUTING_RULE = "incy://routing/onadd/" + base64.b64encode(
    (json.dumps(INCY_ROUTING_RULE_DATA, separators=(",", ":")) + "\n").encode("utf-8")
).decode("ascii")


async def list_subscriptions(tg_id: int) -> list[dict]:
    async with Session() as session:
        user = (await session.execute(select(User).where(User.tg_id == tg_id))).scalar_one_or_none()

    found: list[dict] = []
    try:
        data = await xui.get_client_by_tg_id(tg_id)
    except Exception:
        log.exception("xui.get_client_by_tg_id(%s) failed", tg_id)
        data = []

    candidates = data if isinstance(data, list) else []
    if isinstance(data, dict):
        candidates = data.get("obj") or data.get("clients") or data.get("data") or [data]
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        client = candidate.get("client") or candidate
        email = client.get("email")
        if email and not any(item["email"] == email for item in found):
            found.append({"email": email, "data": candidate, "client": client})

    if user and user.xui_email and not any(item["email"] == user.xui_email for item in found):
        data = await xui.get_client(user.xui_email)
        if data:
            client = data.get("client") or data
            found.append({"email": user.xui_email, "data": data, "client": client})
    return found


@router.callback_query(F.data.startswith("renewselect:"))
async def select_subscription_to_renew(callback: CallbackQuery):
    email = callback.data.split(":", 1)[1]
    subscriptions = await list_subscriptions(callback.from_user.id)
    if not any(item["email"] == email for item in subscriptions):
        await callback.answer("Подписка не найдена", show_alert=True)
        return
    await callback.message.edit_text(
        "Выберите способ оплаты продления:",
        reply_markup=payment_methods_keyboard("renew", email),
    )
    await callback.answer()


async def ensure_db():
    global engine, Session
    Path(".").mkdir(parents=True, exist_ok=True)
    engine, Session = await init_db(settings.db_url)


async def current_user(message: Message, session):
    return await get_or_create_user(session, message.from_user.id, message.from_user.username, message.from_user.first_name)


async def user_is_blocked(tg_id: int) -> bool:
    async with Session() as session:
        user = (await session.execute(select(User).where(User.tg_id == tg_id))).scalar_one_or_none()
    return bool(user and user.is_blocked)


async def ensure_referral_code(tg_id: int) -> str:
    async with Session() as session:
        user = await get_or_create_user(session, tg_id, None, None)
        if not user.referral_code:
            user.referral_code = f"u{tg_id}"
            await session.commit()
        return user.referral_code


async def expire_pending_orders() -> int:
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=settings.payment_pending_timeout_seconds)
    async with Session() as session:
        orders = list((await session.scalars(select(Order).where(
            Order.status.in_({"pending", "processing"}),
            Order.created_at < cutoff,
        ))).all())
        for order in orders:
            order.status = "expired"
        await session.commit()
    return len(orders)


START_TEXT = (
    "Привет, это XYZvpn! Самый удобный способ оставаться на связи🙄🤐\n\n"
    "Выбери подходящую опцию:\n\n"
    "<b>Оплатить новую подписку</b> — Youtube в HD-качестве, Instagram, Telegram, WhatsApp и не только. "
    "Честный Безлимит, но в меру, торренты запрещены. Будет наказываться чрезмерное использование. Подробнее с правилами можно ознакомиться в разделе <b>Информация</b> → <b>Правила сервиса</b>.\n\n"
    "<b>Продлить подписку</b> — позволяет продлить текущую подписку, в том случае если вам новая подписка не нужна, "
    "ограничение 3 устройства.\n\n"
    "Оплатить подписку безопасно можно картой любого банка, включая российские, криптовалютой или телеграм звездами.\n\n"
    "XYZvpn позволяет посещать российские сайты которые как правило требуют отключения VPN, без отключения VPN.\n\n"
    "Остались вопросы? Нажми кнопку «Информация» или «Поддержка»."
)


async def send_start_message(message: Message) -> None:
    try:
        bot_info = await bot.get_me()
        profile_photos = await bot.get_user_profile_photos(bot_info.id, limit=1)
        if profile_photos.total_count and profile_photos.photos:
            photo = profile_photos.photos[0][-1].file_id
            await message.answer_photo(photo=photo, caption=START_TEXT, reply_markup=existing_subscription_keyboard())
            await message.answer("Выберите действие в меню ниже.", reply_markup=MAIN_KB)
            return
    except Exception:
        log.exception("failed to send bot logo on start")
    await message.answer(START_TEXT, reply_markup=existing_subscription_keyboard())
    await message.answer("Выберите действие в меню ниже.", reply_markup=MAIN_KB)


@router.message(CommandStart())
async def start(message: Message, command: CommandObject = None):
    referral_applied = False
    start_payload = command.args if command else None
    if not start_payload and message.text:
        parts = message.text.split(maxsplit=1)
        start_payload = parts[1].strip() if len(parts) == 2 else None
    async with Session() as session:
        user = await current_user(message, session)
        if start_payload and start_payload.startswith("ref_") and not user.referred_by:
            code = start_payload[4:].strip()
            referrer = (await session.execute(select(User).where(User.referral_code == code))).scalar_one_or_none()
            if referrer and referrer.tg_id != message.from_user.id:
                user.referred_by = referrer.tg_id
                await session.commit()
                referral_applied = True

    # Авто-проверка оплаты при возврате из ЮKassa по deep link (t.me/bot?start=check_XXXX)
    if command and command.args and command.args.startswith("check_"):
        public_id = command.args.split("check_", 1)[1]
        async with Session() as session:
            order = (await session.execute(
                select(Order).where(Order.public_id == public_id, Order.tg_id == message.from_user.id)
            )).scalar_one_or_none()

        if order:
            try:
                ok = await process_payment(order)
            except Exception:
                log.exception("payment check from start link failed")
                ok = False

            if ok:
                await message.answer("✅ Оплата успешно подтверждена!")
                await send_subscription(message.from_user.id)
                return
            else:
                await message.answer("⏳ Платёж ещё обрабатывается. Если вы уже оплатили, нажмите «Проверить оплату» через несколько секунд.")

    await send_start_message(message)
    if referral_applied:
        await message.answer("✅ Реферальная ссылка применена. Добро пожаловать!")

@router.message(Command("activate"))
async def cmd_activate(message: Message):
    await message.answer(
        "🔑 <b>Активация подписки</b>\n\n"
        "Отправьте полученный код активации подписки.\n"
        "Формат: <code>XYZ-XXXXXXXX</code>"
    )
MENU_BUTTONS = {
    "🛒 Оплатить подписку",
    "Trial подписка 🎁",
    "👤 Моя подписка",
    "💬 Поддержка",
    "ℹ️ Информация",
    "📡 Telegram-прокси",
}


class MenuResetMiddleware(BaseMiddleware):
    """Если юзер жмёт команду или кнопку меню — сбросить FSM."""

    async def __call__(
        self,
        handler: Callable[[Any, dict], Awaitable[Any]],
        event: Any,
        data: dict,
    ) -> Any:
        from aiogram.types import Message
        from aiogram.fsm.context import FSMContext

        if isinstance(event, Message) and event.text:
            text = event.text.strip()
            if text.startswith("/") or text in MENU_BUTTONS:
                state: FSMContext | None = data.get("state")
                if state is not None:
                    current = await state.get_state()
                    if current is not None:
                        await state.clear()
        return await handler(event, data)


@router.message(F.text.regexp(r"^XYZ-[A-F0-9]{8}$"))
async def process_activation_code(message: Message):
    """Ловим код активации в любом тексте — без FSM."""
    code = (message.text or "").strip().upper()

    async with Session() as session:
        act = await get_activation_by_code(session, code)
        if act is None:
            await message.answer("❌ Код не найден. Проверьте написание.")
            return
        if act.used_by is not None and act.used_by != message.from_user.id:
            await message.answer("❌ Этот код уже активирован другим пользователем.")
            return
        if act.status == "activated" and act.used_by == message.from_user.id:
            await message.answer("❌ Этот код уже активирован вами.")
            return
        if act.status == "failed":
            await message.answer("⚠️ Активация кода требует проверки поддержки.")
            return
        days = act.days

    plan = next((p for p in settings.plans if p.days == days), None)
    if plan is None:
        await message.answer(
            f"❌ Не найден тариф на {days} дн. Напишите в поддержку."
        )
        return

    async with Session() as session:
        act = await claim_activation(session, code, message.from_user.id)
    if act is None:
        await message.answer("⚠️ Код уже используется или активируется. Если это ошибка, обратитесь в поддержку.")
        return

    await message.answer("⏳ Создаю подписку, подождите...")

    try:
        await activate_plan(message.from_user.id, plan, mode="new")
    except Exception as exc:
        async with Session() as session:
            await fail_activation(session, code, message.from_user.id)
        log.error("activation plan failed: %s", type(exc).__name__)
        await message.answer(
            "⚠️ Не удалось создать подписку. Код сохранён для проверки.\n"
            "Напишите в поддержку."
        )
        return

    async with Session() as session:
        completed = await complete_activation(session, code, message.from_user.id)
    if not completed:
        log.error("activation state could not be completed after plan creation")
        await message.answer("Подписка создана, но код требует проверки. Напишите в поддержку.")
        return

    await message.answer("✅ Подписка активирована! Отправляю данные подключения...")
    await send_subscription(message.from_user.id)

@router.callback_query(F.data == "existing_subscription")
async def existing_subscription_prompt(callback: CallbackQuery, state: FSMContext):
    await state.set_state(ExistingSubscriptionState.waiting_identifier)
    await callback.message.answer(
        "Если вы оформляли доступ <b>XYZvpn</b> ранее или через партнеров, "
        "пришлите в ответном сообщении ваш идентификатор подписки, указанный в клиенте Incy/Happ.\n\n"
        "Бот автоматически свяжет профиль с вашим Telegram-аккаунтом и подтянет статус."
    )
    await callback.answer()


@router.message(ExistingSubscriptionState.waiting_identifier)
async def link_existing_subscription(message: Message, state: FSMContext):
    identifier = (message.text or "").strip()
    if identifier == "👤 Моя подписка":
        await state.clear()
        await send_subscription(message.from_user.id)
        return
    if not identifier or len(identifier) > 255:
        await message.answer("Пришлите идентификатор подписки одним сообщением.")
        return

    try:
        data = await xui.find_client(identifier)
    except Exception:
        log.exception("existing subscription lookup failed identifier=%s", identifier)
        await message.answer("Не удалось проверить идентификатор. Попробуйте ещё раз позже.")
        await state.clear()
        return

    if not data:
        await message.answer(
            "Подписка с таким идентификатором не найдена в списке клиентов 3x-ui. "
            "Проверьте написание и отправьте идентификатор ещё раз."
        )
        return

    client = data.get("client") or data
    email = str(client.get("email") or identifier)
    sub_id = client.get("subId")
    client_payload = dict(client)
    if client_payload.get("id") is not None:
        client_payload["id"] = str(client_payload["id"])
    allowed_ips = client_payload.get("allowedIPs")
    if isinstance(allowed_ips, str):
        try:
            parsed_allowed_ips = json.loads(allowed_ips) if allowed_ips else []
        except json.JSONDecodeError:
            parsed_allowed_ips = [allowed_ips]
        client_payload["allowedIPs"] = parsed_allowed_ips if isinstance(parsed_allowed_ips, list) else []
    client_payload["tgId"] = message.from_user.id
    try:
        await xui.update_client(email, client_payload)
    except Exception:
        log.exception("existing subscription tgId binding failed email=%s tg_id=%s", email, message.from_user.id)
        await state.clear()
        await message.answer(
            "Подписка найдена, но 3x-ui не подтвердил привязку к Telegram. "
            "Попробуйте ещё раз позже."
        )
        return
    async with Session() as session:
        user = await get_or_create_user(session, message.from_user.id, message.from_user.username, message.from_user.first_name)
        user.xui_email = email
        user.sub_id = sub_id or user.sub_id
        await session.commit()
    await state.clear()

    enabled = bool(client.get("enable", True))
    expiry_ms = int(client.get("expiryTime") or 0)
    if expiry_ms < 0:
        expiry_text = f"{-expiry_ms // 86_400_000} дней после первого использования"
        status = "ожидает первого использования" if enabled else "отключена"
    else:
        expiry_text = (
            datetime.fromtimestamp(expiry_ms / 1000, tz=timezone.utc).strftime("%d.%m.%Y %H:%M UTC")
            if expiry_ms else "без срока"
        )
        status = "активна" if enabled and (not expiry_ms or expiry_ms > int(datetime.now(timezone.utc).timestamp() * 1000)) else "истекла или отключена"
    await message.answer(
        f"✅ Профиль связан с подпиской <code>{html.escape(email)}</code>.\n"
        f"Статус: <b>{status}</b>\nСрок действия: <b>{expiry_text}</b>"
    )
    await send_subscription(message.from_user.id)


@router.message(Command("referral"))
async def referral(message: Message):
    code = await ensure_referral_code(message.from_user.id)
    bot_info = await bot.get_me()
    async with Session() as session:
        count = await session.scalar(select(func.count(User.id)).where(User.referred_by == message.from_user.id))
    await message.answer(f"Ваша реферальная ссылка:\nhttps://t.me/{bot_info.username}?start=ref_{code}\n\nПриглашено: {count}")


@router.message(Command("promo"))
async def set_promo(message: Message, command: CommandObject):
    code = (command.args or "").strip().upper()
    if not code:
        await message.answer("Использование: /promo КОД")
        return
    async with Session() as session:
        promo = (await session.execute(select(PromoCode).where(PromoCode.code == code, PromoCode.enabled.is_(True)))).scalar_one_or_none()
        if not promo or (promo.max_uses and promo.uses >= promo.max_uses):
            await message.answer("Промокод недействителен или закончился.")
            return
        user = await get_or_create_user(session, message.from_user.id, message.from_user.username, message.from_user.first_name)
        user.promo_code = code
        await session.commit()
    await message.answer(f"Промокод {code} применён: скидка {promo.discount_percent}%.")


@router.message(Command("promo_clear"))
async def clear_promo(message: Message):
    async with Session() as session:
        user = await get_or_create_user(session, message.from_user.id, message.from_user.username, message.from_user.first_name)
        user.promo_code = None
        await session.commit()
    await message.answer("Промокод снят. Следующий заказ будет без скидки.")


@router.message(Command("stats"))
async def admin_stats(message: Message):
    if message.from_user.id not in settings.admin_ids:
        return
    async with Session() as session:
        users = await session.scalar(select(func.count(User.id)))
        paid = await session.scalar(select(func.count(Order.id)).where(Order.status == "paid"))
        pending = await session.scalar(select(func.count(Order.id)).where(Order.status == "pending"))
        revenue = await session.scalar(select(func.coalesce(func.sum(Order.amount), 0)).where(Order.status == "paid"))
    await message.answer(f"Пользователи: {users}\nОплачено заказов: {paid}\nОжидают оплаты: {pending}\nВыручка: {revenue} ₽")


@router.message(F.text.startswith("/admin"))
async def admin_menu_text_alias(message: Message):
    if message.from_user.id not in settings.admin_ids:
        return
    log.info("admin menu text alias tg=%s text=%r", message.from_user.id, message.text)
    await message.answer("🛠 <b>Админ-панель</b>", reply_markup=admin_main_kb())

@router.callback_query(F.data == "adm2:menu")
async def cb_adm2_menu(call: CallbackQuery):
    if call.from_user.id not in settings.admin_ids:
        await call.answer("Нет доступа", show_alert=True)
        return
    try:
        await call.message.edit_text("🛠 <b>Админ-панель</b>", reply_markup=admin_main_kb())
    except Exception:
        await call.message.answer("🛠 <b>Админ-панель</b>", reply_markup=admin_main_kb())
    await call.answer()


@router.callback_query(F.data == "adm2:close")
async def cb_adm2_close(call: CallbackQuery):
    if call.from_user.id not in settings.admin_ids:
        return
    try:
        await call.message.delete()
    except Exception:
        pass
    await call.answer()


@router.callback_query(F.data.in_({"adm2:block", "adm2:unblock"}))
async def cb_admin_block_prompt(call: CallbackQuery, state: FSMContext):
    if call.from_user.id not in settings.admin_ids:
        await call.answer("Нет доступа", show_alert=True)
        return
    action = "unblock" if call.data == "adm2:unblock" else "block"
    await state.set_state(AdminBlockState.waiting_tg_id)
    await state.update_data(action=action)
    await call.message.answer(
        "Введите TG ID пользователя для "
        + ("разблокировки:" if action == "unblock" else "блокировки:")
    )
    await call.answer()


@router.message(AdminBlockState.waiting_tg_id)
async def process_admin_block_input(message: Message, state: FSMContext):
    if message.from_user.id not in settings.admin_ids:
        await state.clear()
        return
    try:
        tg_id = int((message.text or "").strip())
    except ValueError:
        await message.answer("Использование: отправьте числовой TG ID.")
        return
    data = await state.get_data()
    action = data.get("action")
    async with Session() as session:
        user = await session.scalar(select(User).where(User.tg_id == tg_id))
        if user:
            user.is_blocked = action == "block"
            await session.commit()
    try:
        clients = await xui.get_client_by_tg_id(tg_id)
        for entry in clients:
            client = entry.get("client") or entry
            if not isinstance(client, dict) or not client.get("email"):
                continue
            client["enable"] = action == "unblock"
            await xui.update_client(str(client["email"]), client)
    except Exception:
        log.exception("failed to update XUI clients from admin menu tg=%s action=%s", tg_id, action)
    await state.clear()
    await message.answer(
        f"Пользователь <code>{tg_id}</code> "
        + ("разблокирован." if action == "unblock" else "заблокирован."),
        reply_markup=admin_main_kb(),
    )


@router.callback_query(F.data == "adm2:stats")
async def cb_adm2_stats(call: CallbackQuery):
    if call.from_user.id not in settings.admin_ids:
        return
    async with Session() as session:
        users_count = (await session.execute(
            select(func.count()).select_from(User)
        )).scalar() or 0
        total_codes = (await session.execute(
            select(func.count()).select_from(Activation)
        )).scalar() or 0
        used_codes = (await session.execute(
            select(func.count()).select_from(Activation).where(Activation.used_by.isnot(None))
        )).scalar() or 0

    text = (
        "📊 <b>Статистика</b>\n\n"
        f"👥 Пользователей: <b>{users_count}</b>\n"
        f"🔑 Всего кодов: <b>{total_codes}</b>\n"
        f"✅ Активировано: <b>{used_codes}</b>\n"
        f"🆓 Свободно: <b>{total_codes - used_codes}</b>"
    )
    await call.message.edit_text(
        text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⬅ Назад", callback_data="adm2:menu")]
        ]),
    )
    await call.answer()


def admin_server_health_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 Проверить ещё раз", callback_data="adm2:servers:check")],
        [InlineKeyboardButton(text="⬅ Назад", callback_data="adm2:menu")],
    ])


def format_health_age(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds} сек. назад"
    if seconds < 3600:
        return f"{seconds // 60} мин. назад"
    if seconds < 86400:
        return f"{seconds // 3600} ч. назад"
    return f"{seconds // 86400} дн. назад"


def format_health_percent(value: Any) -> str:
    try:
        return f"{float(value):.0f}%"
    except (TypeError, ValueError):
        return "н/д"


@router.callback_query(F.data == "adm2:servers:check")
async def cb_adm2_servers_check(call: CallbackQuery):
    if call.from_user.id not in settings.admin_ids:
        await call.answer("Нет доступа", show_alert=True)
        return

    await call.answer("Проверяю панель и серверы...")
    now = int(datetime.now(timezone.utc).timestamp())
    panel_inbounds = None
    panel_error = None
    try:
        panel_inbounds = await asyncio.wait_for(xui.list_inbounds(), timeout=12)
    except (XUIError, httpx.HTTPError, asyncio.TimeoutError) as exc:
        log.exception("3x-ui inbound health check failed")
        panel_error = str(exc)

    panel_nodes = None
    node_api_error = None
    try:
        panel_nodes = await asyncio.wait_for(xui.list_nodes(), timeout=12)
    except (XUIError, httpx.HTTPError, asyncio.TimeoutError) as exc:
        log.exception("3x-ui node health check failed")
        node_api_error = str(exc)

    local_status = None
    local_status_error = None
    try:
        local_status = await asyncio.wait_for(xui.get_server_status(), timeout=12)
    except (XUIError, httpx.HTTPError, asyncio.TimeoutError) as exc:
        log.exception("3x-ui local server status check failed")
        local_status_error = str(exc)

    servers = build_server_inventory(panel_inbounds or [], panel_nodes or [], settings.target_inbound_ids)
    server_tls_checks = asyncio.gather(*(
        probe_tls_endpoint(server["host"], server["port"])
        if server["host"] and server["port"]
        else asyncio.sleep(0, result={"ok": False, "latency_ms": None, "error": "адрес не задан"})
        for server in servers
    ))
    l4_tls_checks = asyncio.gather(*(
        probe_tls_endpoint(
            endpoint.host,
            endpoint.port,
            server_name=endpoint.server_name,
        )
        for endpoint in settings.l4_health_checks
    ))
    mtr_targets = [
        (server["host"], server["port"])
        for server in servers
    ] + [
        (endpoint.host, endpoint.port)
        for endpoint in settings.l4_health_checks
    ]
    mtr_checks_task = asyncio.gather(*(
        probe_mtr_endpoint(host, port)
        if host and port
        else asyncio.sleep(0, result={"ok": False, "error": "адрес не задан"})
        for host, port in mtr_targets
    ))
    checks, l4_checks, mtr_checks = await asyncio.gather(
        server_tls_checks,
        l4_tls_checks,
        mtr_checks_task,
    )
    server_mtr_checks = mtr_checks[:len(servers)]
    l4_mtr_checks = mtr_checks[len(servers):]

    inbound_status = {
        int(item["id"]): bool(item.get("enable", True))
        for item in (panel_inbounds or [])
        if item.get("id") is not None
    }
    missing_target_ids = [
        str(inbound_id)
        for inbound_id in settings.target_inbound_ids
        if inbound_id not in inbound_status
    ] if panel_inbounds is not None else []
    lines = [
        "🖥 <b>Проверка серверов</b>",
        f"Время проверки: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}",
    ]
    if panel_error:
        lines.append(f"\n🔴 <b>3x-ui API:</b> нет ответа — {html.escape(panel_error[:180])}")
    elif panel_inbounds is not None:
        configured_enabled = sum(
            inbound_status.get(inbound_id, False)
            for inbound_id in settings.target_inbound_ids
        )
        lines.append(
            f"\n🟢 <b>3x-ui API:</b> отвечает; включено целевых inbound: "
            f"{configured_enabled}/{len(settings.target_inbound_ids)}"
        )
    if node_api_error:
        lines.append(f"⚠️ <b>Статус узлов 3x-ui:</b> нет ответа — {html.escape(node_api_error[:180])}")
    if local_status_error:
        lines.append(f"🔴 <b>Основной сервер:</b> статус Xray не получен — {html.escape(local_status_error[:180])}")
    elif local_status is not None:
        xray_status = local_status.get("xray") or {}
        if not isinstance(xray_status, dict):
            xray_status = {}
        xray_state = str(xray_status.get("state") or "неизвестно")
        memory = local_status.get("mem") or {}
        memory_percent = None
        if isinstance(memory, dict) and memory.get("total"):
            try:
                memory_percent = int(memory["current"]) / int(memory["total"]) * 100
            except (TypeError, ValueError, ZeroDivisionError):
                memory_percent = None
        local_status_icon = "🟢" if xray_state.lower() == "running" else "🔴"
        lines.append(
            f"{local_status_icon} <b>Основной Xray:</b> {html.escape(xray_state)}"
            f" · версия {html.escape(str(xray_status.get('version') or 'н/д'))}"
            f" · CPU {format_health_percent(local_status.get('cpu'))}"
            f" · RAM {format_health_percent(memory_percent)}"
        )
    if panel_inbounds is not None:
        if missing_target_ids:
            lines.append(f"🔴 Целевые inbound отсутствуют в панели: {', '.join(missing_target_ids)}")
    if not servers:
        lines.append("\n⚠️ Активные серверы не найдены по TARGET_INBOUND_IDS.")

    has_warning = bool(
        panel_error
        or node_api_error
        or local_status_error
        or missing_target_ids
        or not servers
        or any(not check["ok"] for check in l4_checks)
        or any(
            not check["ok"] or check.get("loss_pct", 100) > 0
            for check in mtr_checks
        )
    )
    if local_status is not None:
        xray_status = local_status.get("xray") or {}
        if not isinstance(xray_status, dict) or str(xray_status.get("state") or "").lower() != "running":
            has_warning = True
    for server, check, mtr_check in zip(servers, checks, server_mtr_checks):
        inbounds = server["inbounds"]
        missing_ids = [
            str(inbound["id"])
            for inbound in inbounds
            if panel_inbounds is not None and inbound["id"] not in inbound_status
        ]
        disabled_ids = [
            str(inbound["id"])
            for inbound in inbounds
            if panel_inbounds is not None and not inbound_status.get(inbound["id"], False)
        ]
        endpoint_state = (
            f"🟢 TLS доступен, {check['latency_ms']} мс"
            if check["ok"]
            else f"🔴 TLS недоступен ({html.escape(str(check['error'])[:100])})"
        )
        lines.append(
            f"\n<b>{html.escape(server['name'])}</b> — "
            f"{html.escape(server['host'] or 'адрес неизвестен')}:{server['port'] or '—'}"
        )
        lines.append(f"  {endpoint_state}")
        lines.append("  " + html.escape(format_mtr_result(mtr_check)).replace("\n", "\n  "))
        lines.append(
            "  Inbound: "
            + ", ".join(
                f"{html.escape(inbound['name'])} ({inbound['protocol']}, ID {inbound['id']})"
                for inbound in inbounds
            )
        )
        if not server["node_enabled"]:
            lines.append("  🔴 Узел отключён в 3x-ui")
            has_warning = True
        if missing_ids:
            lines.append(f"  🔴 Inbound отсутствует в API: {', '.join(missing_ids)}")
            has_warning = True
        if disabled_ids:
            lines.append(f"  🔴 Inbound выключен: {', '.join(disabled_ids)}")
            has_warning = True
        if not check["ok"]:
            has_warning = True

        heartbeat = server.get("last_heartbeat")
        if server.get("node_id") is not None:
            if heartbeat is not None:
                try:
                    age = max(0, now - int(heartbeat))
                except (TypeError, ValueError):
                    age = HEARTBEAT_STALE_SECONDS + 1
                status = str(server.get("reported_status") or "неизвестно")
                xray_state = str(server.get("xray_state") or "неизвестно")
                reported = (
                    f"последний heartbeat {format_health_age(age)}"
                    f" (панель сообщает: {status}, Xray: {xray_state})"
                )
                if age > HEARTBEAT_STALE_SECONDS:
                    lines.append(f"  ⚠️ Данные узла устарели: {reported}")
                    has_warning = True
                else:
                    lines.append(f"  ℹ️ {reported}")
                    metrics = []
                    if server.get("cpu_pct") is not None:
                        metrics.append(f"CPU {format_health_percent(server['cpu_pct'])}")
                    if server.get("mem_pct") is not None:
                        metrics.append(f"RAM {format_health_percent(server['mem_pct'])}")
                    if server.get("latency_ms") is not None:
                        metrics.append(f"latency {server['latency_ms']} мс")
                    if metrics:
                        lines.append("  " + " · ".join(metrics))
                if status.lower() != "online" or xray_state.lower() != "running":
                    lines.append("  🔴 Узел/Xray сообщает о проблеме")
                    has_warning = True
            else:
                lines.append("  ⚠️ Узел не передавал heartbeat")
                has_warning = True
            if server.get("last_error"):
                lines.append(f"  Последняя ошибка узла: {html.escape(str(server['last_error'])[:160])}")

    for endpoint, check, mtr_check in zip(settings.l4_health_checks, l4_checks, l4_mtr_checks):
        state = (
            f"🟢 TLS/TCP доступен, {check['latency_ms']} мс"
            if check["ok"]
            else f"🔴 L4-маршрут недоступен ({html.escape(str(check['error'])[:100])})"
        )
        lines.append(
            f"\n<b>L4 вход: {html.escape(endpoint.name)}</b> — "
            f"{html.escape(endpoint.host)}:{endpoint.port} → SNI {html.escape(endpoint.server_name)}"
        )
        lines.append(f"  {state}")
        lines.append("  " + html.escape(format_mtr_result(mtr_check)).replace("\n", "\n  "))

    if servers:
        lines.append(
            "\n<i>TLS/MTR проверяют TCP-доступность и маршрут до входного адреса, "
            "но не измеряют UDP/медиапоток звонка. Потери промежуточного хопа могут быть "
            "ограничением ответов маршрутизатора; ориентируйтесь на финальный хоп.</i>"
        )
    lines.insert(1, "Итог: " + ("⚠️ есть предупреждения" if has_warning else "✅ критичных проблем не найдено"))
    await call.message.edit_text("\n".join(lines), reply_markup=admin_server_health_kb())


def router_alert_keyboard(alert: RouterAlert) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="⚠️ Предупредить", callback_data=f"adm2:router:warn:{alert.id}"),
        InlineKeyboardButton(text="🚫 Заблокировать", callback_data=f"adm2:router:block:{alert.id}"),
        InlineKeyboardButton(text="Игнорировать", callback_data=f"adm2:router:dismiss:{alert.id}"),
    ]])


@router.callback_query(F.data == "adm2:router:alerts")
async def cb_router_alerts(call: CallbackQuery):
    if call.from_user.id not in settings.admin_ids:
        await call.answer("Нет доступа", show_alert=True)
        return
    async with Session() as session:
        alerts = (await session.execute(
            select(RouterAlert)
            .where(RouterAlert.status == "pending")
            .order_by(RouterAlert.created_at.desc())
            .limit(20)
        )).scalars().all()
    if not alerts:
        await call.message.edit_text(
            "🚨 Подозрений на роутеры нет.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="⬅ Назад", callback_data="adm2:menu")]
            ]),
        )
        await call.answer()
        return

    await call.message.edit_text(
        f"🚨 <b>Подозрения на роутеры:</b> {len(alerts)}",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(
                text=f"Проверить: {alert.email}",
                callback_data=f"adm2:router:view:{alert.id}",
            )]
            for alert in alerts
        ] + [[InlineKeyboardButton(text="⬅ Назад", callback_data="adm2:menu")]]),
    )
    await call.answer()


@router.callback_query(F.data.startswith("adm2:router:view:"))
async def cb_router_alert_view(call: CallbackQuery):
    if call.from_user.id not in settings.admin_ids:
        await call.answer("Нет доступа", show_alert=True)
        return
    try:
        alert_id = int(call.data.rsplit(":", 1)[1])
    except (TypeError, ValueError):
        await call.answer("Некорректное подозрение", show_alert=True)
        return
    async with Session() as session:
        alert = await session.scalar(select(RouterAlert).where(RouterAlert.id == alert_id))
        if alert is None or alert.status != "pending":
            await call.answer("Подозрение уже обработано", show_alert=True)
            return
        text = (
            "🚨 <b>Подозрение на роутер</b>\n"
            f"Email: <code>{html.escape(alert.email)}</code>\n"
            f"TG ID: <code>{alert.tg_id or 'неизвестен'}</code>\n"
            f"Причина: <b>{html.escape(alert.reason)}</b>\n"
            f"Данные: <code>{html.escape(alert.details)}</code>\n\n"
            "Подозрение не блокирует пользователя автоматически."
        )
    await call.message.edit_text(text, reply_markup=router_alert_keyboard(alert))
    await call.answer()


@router.callback_query(F.data.startswith("adm2:router:warn:"))
async def cb_router_alert_warn(call: CallbackQuery):
    if call.from_user.id not in settings.admin_ids:
        await call.answer("Нет доступа", show_alert=True)
        return
    alert_id = int(call.data.rsplit(":", 1)[1])
    async with Session() as session:
        alert = await session.scalar(select(RouterAlert).where(RouterAlert.id == alert_id))
        if alert is None or alert.status != "pending":
            await call.answer("Кандидат уже обработан", show_alert=True)
            return
        if alert.tg_id:
            await bot.send_message(
                alert.tg_id,
                "⚠️ Обнаружено подозрение на использование подписки через роутер или несколько устройств. "
                "Для сетевого оборудования требуется отдельный router-тариф.",
            )
        alert.status = "warned"
        alert.reviewed_at = datetime.now(timezone.utc)
        await session.commit()
    await call.message.edit_text(
        "Предупреждение отправлено пользователю." if alert.tg_id else "TG ID пользователя не привязан.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⬅ Назад", callback_data="adm2:router:alerts")]
        ]),
    )
    await call.answer()


@router.callback_query(F.data.startswith("adm2:router:dismiss:"))
async def cb_router_alert_dismiss(call: CallbackQuery):
    if call.from_user.id not in settings.admin_ids:
        await call.answer("Нет доступа", show_alert=True)
        return
    alert_id = int(call.data.rsplit(":", 1)[1])
    async with Session() as session:
        alert = await session.scalar(select(RouterAlert).where(RouterAlert.id == alert_id))
        if alert and alert.status == "pending":
            alert.status = "dismissed"
            alert.reviewed_at = datetime.now(timezone.utc)
            await session.commit()
    await call.message.edit_text(
        "Подозрение отклонено.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⬅ Назад", callback_data="adm2:router:alerts")]
        ]),
    )
    await call.answer()


@router.callback_query(F.data.startswith("adm2:router:block:"))
async def cb_router_alert_block(call: CallbackQuery):
    if call.from_user.id not in settings.admin_ids:
        await call.answer("Нет доступа", show_alert=True)
        return
    alert_id = int(call.data.rsplit(":", 1)[1])
    async with Session() as session:
        alert = await session.scalar(select(RouterAlert).where(RouterAlert.id == alert_id))
        if alert is None or alert.status != "pending":
            await call.answer("Подозрение уже обработано", show_alert=True)
            return
        if alert.tg_id:
            user = await session.scalar(select(User).where(User.tg_id == alert.tg_id))
            if user:
                user.is_blocked = True
        alert.status = "confirmed"
        alert.reviewed_at = datetime.now(timezone.utc)
        await session.commit()
    try:
        details = await xui.get_client(alert.email)
        client = (details or {}).get("client") or details
        if isinstance(client, dict):
            client["enable"] = False
            await xui.update_client(alert.email, client)
    except Exception:
        log.exception("failed to disable XUI client after router alert block email=%s", alert.email)
    await call.message.edit_text(
        f"Подозрение подтверждено. Пользователь <code>{alert.tg_id or 'неизвестен'}</code> заблокирован.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⬅ Назад", callback_data="adm2:router:alerts")]
        ]),
    )
    await call.answer()


@router.callback_query(F.data == "adm2:pools")
async def cb_adm2_pools(call: CallbackQuery):
    if call.from_user.id not in settings.admin_ids:
        return
    async with Session() as session:
        rows = (await session.execute(
            select(
                Activation.source,
                Activation.days,
                func.count().label("total"),
                func.count().filter(Activation.used_by.is_(None)).label("free"),
            ).group_by(Activation.source, Activation.days).order_by(Activation.days)
        )).all()

    lines = ["📋 <b>Остатки пулов</b>\n"]
    if not rows:
        lines.append("<i>Пулов нет</i>")
    for source, days, total, free in rows:
        lines.append(f"<b>{source}</b> · {days}д — свободно: <b>{free}</b> / {total}")

    await call.message.edit_text(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⬅ Назад", callback_data="adm2:menu")]
        ]),
    )
    await call.answer()


@router.callback_query(F.data == "adm2:gen_keys")
async def cb_adm2_gen_keys(call: CallbackQuery):
    if call.from_user.id not in settings.admin_ids:
        return
    await call.message.edit_text(
        "🔗 <b>Ссылки Plati</b>\n\nВыберите действие:",
        reply_markup=admin_ready_links_menu_kb(),
    )
    await call.answer()


@router.callback_query(F.data == "adm2:ready:create")
async def cb_adm2_ready_create(call: CallbackQuery):
    if call.from_user.id not in settings.admin_ids:
        return
    await call.message.edit_text(
        "🔗 <b>Создание ссылок Plati</b>\n\nВыберите срок:",
        reply_markup=admin_days_kb("genk"),
    )
    await call.answer()


@router.callback_query(F.data == "adm2:ready:delete_menu")
async def cb_adm2_ready_delete_menu(call: CallbackQuery):
    if call.from_user.id not in settings.admin_ids:
        await call.answer("Нет доступа", show_alert=True)
        return
    await call.message.edit_text(
        "🗑 <b>Удаление ссылок Plati</b>\n\nВыберите срок — все ссылки этого срока будут удалены:",
        reply_markup=admin_days_kb("ready:delete_all"),
    )
    await call.answer()


@router.callback_query(F.data.startswith("adm2:ready:delete_all:"))
async def cb_adm2_ready_delete_all(call: CallbackQuery):
    if call.from_user.id not in settings.admin_ids:
        await call.answer("Нет доступа", show_alert=True)
        return
    try:
        days = int(call.data.rsplit(":", 1)[1])
    except (IndexError, ValueError):
        await call.answer("Некорректный срок", show_alert=True)
        return
    if days not in {30, 60, 90, 180}:
        await call.answer("Некорректный срок", show_alert=True)
        return

    prefix = f"ready-{days}d-"
    xui = XUIClient(settings.xui_base_url, settings.xui_api_token, settings.xui_sub_uri)
    try:
        emails = [
            str(client["email"])
            for client in await xui.list_ready_clients()
            if str(client.get("email") or "").startswith(prefix)
        ]
        if not emails:
            await call.message.edit_text(
                f"Ссылок на <b>{days}д</b> не найдено.",
                reply_markup=admin_ready_links_menu_kb(),
            )
            await call.answer()
            return
        deleted = await xui.delete_ready_clients(emails)
    except (XUIError, httpx.HTTPError) as exc:
        log.exception("failed to bulk delete Plati ready links for %sd", days)
        await call.answer("Не удалось удалить ссылки", show_alert=True)
        await call.message.answer(f"Ошибка 3x-ui: {html.escape(str(exc))}")
        return
    finally:
        await xui.close()

    await call.message.edit_text(
        f"✅ Удалено ссылок на <b>{days}д</b>: <b>{deleted}</b>.",
        reply_markup=admin_ready_links_menu_kb(),
    )
    await call.answer("Ссылки удалены")


@router.callback_query(F.data.startswith("adm2:genk:"))
async def cb_adm2_genk(call: CallbackQuery):
    if call.from_user.id not in settings.admin_ids:
        return
    try:
        days = int(call.data.split(":")[2])
    except (IndexError, ValueError):
        await call.answer("Некорректный срок", show_alert=True)
        return
    if days not in {30, 60, 90, 180}:
        await call.answer("Некорректный срок", show_alert=True)
        return

    await call.answer(f"Генерирую {READY_LINKS_PER_BATCH} ссылок на {days}д...")
    await call.message.answer("⏳ Генерирую ссылки через 3x-ui... 30–60 секунд.")

    xui = XUIClient(
        settings.xui_base_url,
        settings.xui_api_token,
        settings.xui_sub_uri,
    )

    try:
        target_ids = await xui.active_target_inbound_ids(
            settings.target_inbound_ids,
            settings.target_protocols,
            settings.auto_attach_all_enabled,
        )
        if not target_ids:
            await call.message.answer(
                "Не удалось создать ссылки: не найдены целевые входящие подключения 3x-ui."
            )
            return

        urls = []
        failures = 0
        for _ in range(READY_LINKS_PER_BATCH):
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
                    raise XUIError(f"3x-ui did not return the created client: {email}")
                data = created.get("client") or created
                sub_id = data.get("subId")
                if not sub_id:
                    await xui.delete_ready_client(email)
                    raise XUIError(f"3x-ui created a client without a subscription ID: {email}")
                url = await xui.subscription_url(str(sub_id))
                if not url:
                    await xui.delete_ready_client(email)
                    raise XUIError(f"3x-ui did not provide a subscription URL: {email}")
                urls.append(url)
            except (XUIError, httpx.HTTPError) as exc:
                failures += 1
                log.warning("ready link generation failed for %s: %s", email, exc)
    except (XUIError, httpx.HTTPError) as exc:
        log.exception("ready link generation failed")
        await call.message.answer(f"Не удалось получить ссылки из 3x-ui: {html.escape(str(exc))}")
        return
    finally:
        await xui.close()

    if urls:
        text = "\n".join(urls)
        buf = io.BytesIO(text.encode("utf-8"))
        await call.message.answer_document(
            BufferedInputFile(buf.read(), filename=f"ready_{days}d.txt"),
            caption=f"🔗 {len(urls)} ссылок на {days} дней\nСрок начинается после первого использования.\nЗагрузите в Plati → Содержимое",
        )
    result = f"Создано ссылок: {len(urls)} из {READY_LINKS_PER_BATCH}."
    if failures:
        result += f"\nНе удалось создать: {failures}."
    if not urls:
        result += "\nПроверьте настройки и доступность 3x-ui."
    await call.message.answer(
        result,
        reply_markup=admin_ready_links_menu_kb(),
    )


@router.callback_query(F.data.startswith("adm2:ready:list:"))
async def cb_adm2_ready_list(call: CallbackQuery):
    if call.from_user.id not in settings.admin_ids:
        await call.answer("Нет доступа", show_alert=True)
        return
    try:
        page = int(call.data.rsplit(":", 1)[1])
        text, keyboard = await ready_links_page(page)
    except (ValueError, XUIError, httpx.HTTPError) as exc:
        log.exception("failed to list Plati ready links")
        await call.answer("Не удалось получить список ссылок", show_alert=True)
        return
    await call.message.edit_text(text, reply_markup=keyboard)
    await call.answer()


@router.callback_query(F.data.startswith("adm2:ready:confirm:"))
async def cb_adm2_ready_confirm(call: CallbackQuery):
    if call.from_user.id not in settings.admin_ids:
        await call.answer("Нет доступа", show_alert=True)
        return
    try:
        _, _, _, email, page_raw = call.data.split(":", 4)
        page = max(0, int(page_raw))
    except ValueError:
        await call.answer("Некорректная ссылка", show_alert=True)
        return
    if not is_ready_link_email(email):
        await call.answer("Некорректная ссылка", show_alert=True)
        return
    await call.message.edit_text(
        f"Удалить ссылку <code>{html.escape(email)}</code>?\n"
        "Клиент будет удалён из 3x-ui, ссылка перестанет работать.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(
                text="✅ Удалить",
                callback_data=f"adm2:ready:delete:{email}:{page}",
            )],
            [InlineKeyboardButton(
                text="⬅ Отмена",
                callback_data=f"adm2:ready:list:{page}",
            )],
        ]),
    )
    await call.answer()


@router.callback_query(F.data.startswith("adm2:ready:delete:"))
async def cb_adm2_ready_delete(call: CallbackQuery):
    if call.from_user.id not in settings.admin_ids:
        await call.answer("Нет доступа", show_alert=True)
        return
    try:
        _, _, _, email, page_raw = call.data.split(":", 4)
        page = max(0, int(page_raw))
    except ValueError:
        await call.answer("Некорректная ссылка", show_alert=True)
        return
    if not is_ready_link_email(email):
        await call.answer("Некорректная ссылка", show_alert=True)
        return

    xui = XUIClient(settings.xui_base_url, settings.xui_api_token, settings.xui_sub_uri)
    try:
        await xui.delete_ready_client(email)
    except (XUIError, httpx.HTTPError) as exc:
        log.exception("failed to delete Plati ready link %s", email)
        await call.answer("Не удалось удалить ссылку", show_alert=True)
        await call.message.answer(f"Ошибка 3x-ui: {html.escape(str(exc))}")
        return
    finally:
        await xui.close()

    try:
        text, keyboard = await ready_links_page(page)
    except (XUIError, httpx.HTTPError) as exc:
        log.exception("failed to refresh Plati ready links after deletion")
        await call.answer("Ссылка удалена, но список обновить не удалось", show_alert=True)
        await call.message.answer(f"Ошибка 3x-ui: {html.escape(str(exc))}")
        return
    await call.message.edit_text(text, reply_markup=keyboard)
    await call.answer("Ссылка удалена")


@router.callback_query(F.data == "admin:help")
async def admin_help_button(callback: CallbackQuery):
    if callback.from_user.id not in settings.admin_ids:
        await callback.answer()
        return
    await callback.message.answer(
        "/broadcast ТЕКСТ\n/block TG_ID\n/unblock TG_ID\n"
        "/promo_create КОД ПРОЦЕНТ [ЛИМИТ]\n/promo_generate ПРОЦЕНТ [ЛИМИТ]\n/promo_delete КОД\n"
        "/promo КОД\n/promo_clear\n/refund ORDER_ID"
    )
    await callback.answer()


@router.message(Command("block"))
async def admin_block(message: Message, command: CommandObject):
    if message.from_user.id not in settings.admin_ids:
        return
    try:
        tg_id = int((command.args or "").strip())
    except ValueError:
        await message.answer("Использование: /block TG_ID")
        return
    async with Session() as session:
        user = (await session.execute(select(User).where(User.tg_id == tg_id))).scalar_one_or_none()
        if user:
            user.is_blocked = True
            await session.commit()
    try:
        clients = await xui.get_client_by_tg_id(tg_id)
        for entry in clients:
            client = entry.get("client") or entry
            if not isinstance(client, dict):
                continue
            client["enable"] = False
            await xui.update_client(str(client["email"]), client)
    except Exception:
        log.exception("failed to disable XUI clients in /block tg=%s", tg_id)
    await message.answer(f"Пользователь {tg_id} заблокирован.")


@router.message(Command("unblock"))
async def admin_unblock(message: Message, command: CommandObject):
    if message.from_user.id not in settings.admin_ids:
        return
    try:
        tg_id = int((command.args or "").strip())
    except ValueError:
        await message.answer("Использование: /unblock TG_ID")
        return
    async with Session() as session:
        user = (await session.execute(select(User).where(User.tg_id == tg_id))).scalar_one_or_none()
        if user:
            user.is_blocked = False
            await session.commit()
    try:
        clients = await xui.get_client_by_tg_id(tg_id)
        for entry in clients:
            client = entry.get("client") or entry
            if not isinstance(client, dict):
                continue
            client["enable"] = True
            await xui.update_client(str(client["email"]), client)
    except Exception:
        log.exception("failed to enable XUI clients in /unblock tg=%s", tg_id)
    await message.answer(f"Пользователь {tg_id} разблокирован.")


@router.message(Command("broadcast"))
async def admin_broadcast(message: Message, command: CommandObject):
    if message.from_user.id not in settings.admin_ids:
        return
    text = (command.args or "").strip()
    if not text:
        await message.answer("Использование: /broadcast текст")
        return
    async with Session() as session:
        ids = list((await session.scalars(select(User.tg_id).where(User.is_blocked.is_(False)))).all())
    sent = 0
    for tg_id in ids:
        try:
            await bot.send_message(tg_id, text)
            sent += 1
        except Exception:
            log.exception("broadcast failed tg=%s", tg_id)
    await message.answer(f"Рассылка завершена: {sent}/{len(ids)}")


@router.message(Command("promo_create"))
async def admin_promo_create(message: Message, command: CommandObject):
    if message.from_user.id not in settings.admin_ids:
        return
    parts = (command.args or "").split()
    if len(parts) not in {2, 3}:
        await message.answer("Использование: /promo_create КОД ПРОЦЕНТ [ЛИМИТ]")
        return
    try:
        code, discount = parts[0].upper(), int(parts[1])
        max_uses = int(parts[2]) if len(parts) == 3 else 0
    except ValueError:
        await message.answer("Процент и лимит должны быть числами.")
        return
    async with Session() as session:
        try:
            promo, created = await create_or_reactivate_promo(session, code, discount, max_uses)
            await session.commit()
        except ValueError as exc:
            await session.rollback()
            await message.answer(str(exc))
            return
    if created:
        await message.answer(f"Промокод {code} создан.")
    else:
        await message.answer(f"Промокод {code} был отключён и снова активирован.")


@router.message(Command("promo_generate"))
async def admin_promo_generate(message: Message, command: CommandObject):
    if message.from_user.id not in settings.admin_ids:
        return
    parts = (command.args or "").split()
    if len(parts) not in {1, 2}:
        await message.answer("Использование: /promo_generate ПРОЦЕНТ [ЛИМИТ]")
        return
    try:
        discount = int(parts[0])
        max_uses = int(parts[1]) if len(parts) == 2 else 0
    except ValueError:
        await message.answer("Процент и лимит должны быть числами.")
        return
    if not 1 <= discount <= 100 or max_uses < 0:
        await message.answer("Процент должен быть от 1 до 100, лимит не может быть отрицательным.")
        return

    alphabet = string.ascii_uppercase + string.digits
    async with Session() as session:
        for _ in range(10):
            code = "XYZ-" + "".join(secrets.choice(alphabet) for _ in range(8))
            exists = await session.scalar(select(PromoCode.id).where(PromoCode.code == code))
            if not exists:
                session.add(PromoCode(code=code, discount_percent=discount, max_uses=max_uses))
                await session.commit()
                limit_text = str(max_uses) if max_uses else "без ограничений"
                await message.answer(
                    f"Промокод создан: <code>{code}</code>\n"
                    f"Скидка: {discount}%\nЛимит: {limit_text}"
                )
                return
    await message.answer("Не удалось сгенерировать уникальный промокод. Попробуйте ещё раз.")


@router.message(Command("promo_delete"))
async def admin_promo_delete(message: Message, command: CommandObject):
    if message.from_user.id not in settings.admin_ids:
        return
    code = (command.args or "").strip().upper()
    if not code:
        await message.answer("Использование: /promo_delete КОД")
        return
    async with Session() as session:
        promo = (await session.execute(select(PromoCode).where(PromoCode.code == code))).scalar_one_or_none()
        if not promo:
            await message.answer("Промокод не найден.")
            return
        promo.enabled = False
        await session.commit()
    await message.answer(f"Промокод {code} отключён. История заказов сохранена.")


@router.message(Command("refund"))
async def admin_refund(message: Message, command: CommandObject):
    if message.from_user.id not in settings.admin_ids:
        return
    public_id = (command.args or "").strip()
    if not public_id:
        await message.answer("Использование: /refund ORDER_ID")
        return
    async with Session() as session:
        order = (await session.execute(select(Order).where(Order.public_id == public_id))).scalar_one_or_none()
        if not order:
            await message.answer("Заказ не найден.")
            return
        if order.status != "paid":
            await message.answer("Возврат возможен только для оплаченного заказа.")
            return
        order.status = "refund_requested"
        await session.commit()
    await bot.send_message(order.tg_id, "Запрос на возврат принят и передан администратору.")
    await message.answer(
        f"Заказ {public_id} помечен как refund_requested. Фактический возврат выполните в кабинете провайдера "
        "и после подтверждения измените статус заказа вручную."
    )


@router.message(Command("test_heleket_webhook"))
async def test_heleket_webhook(message: Message, command: CommandObject):
    if message.from_user.id not in settings.admin_ids:
        return
    if heleket is None:
        await message.answer("Heleket не настроен: заполните HELEKET_MERCHANT_ID и HELEKET_API_KEY.")
        return
    status = (command.args or "paid").strip().lower()
    allowed_statuses = {
        "process", "check", "paid", "paid_over", "fail", "wrong_amount", "cancel",
        "system_fail", "refund_process", "refund_fail", "refund_paid", "locked",
    }
    if status not in allowed_statuses:
        await message.answer("Недопустимый статус. Пример: /test_heleket_webhook paid")
        return
    if not settings.heleket_webhook_url:
        await message.answer("Укажите HELEKET_WEBHOOK_URL в .env перед тестом.")
        return
    try:
        await heleket.test_payment_webhook(
            settings.heleket_webhook_url,
            settings.heleket_test_currency,
            settings.heleket_test_network,
            status,
        )
    except Exception as error:
        log.exception("Heleket webhook test failed")
        await message.answer(f"Тест webhook не запущен: {type(error).__name__}")
        return
    await message.answer(
        "✅ Тестовый webhook отправлен. Проверьте логи приложения и ответ маршрута "
        f"/payments/heleket (статус: {status})."
    )


@router.message(F.text == "💳 Оплатить подписку")
async def buy(message: Message):
    if await user_is_blocked(message.from_user.id):
        await message.answer("Доступ к оплате ограничен.")
        return
    subscriptions = await list_subscriptions(message.from_user.id)
    if subscriptions:
        await message.answer("Выберите действие:", reply_markup=subscription_actions_keyboard())
    else:
        await message.answer("Выберите способ оплаты:", reply_markup=payment_methods_keyboard())


@router.callback_query(F.data == "purchase:new")
async def purchase_new(callback: CallbackQuery):
    await callback.message.edit_text("Выберите способ оплаты новой подписки:", reply_markup=payment_methods_keyboard("new"))
    await callback.answer()


@router.callback_query(F.data == "purchase:renew")
async def purchase_renew(callback: CallbackQuery):
    subscriptions = await list_subscriptions(callback.from_user.id)
    if not subscriptions:
        await callback.answer("Действующих подписок нет", show_alert=True)
        return
    await callback.message.edit_text("Выберите подписку для продления:", reply_markup=renew_subscriptions_keyboard(subscriptions))
    await callback.answer()


@router.callback_query(F.data.startswith("paymethod:"))
async def choose_payment_method(callback: CallbackQuery):
    parts = callback.data.split(":")
    if len(parts) == 2:
        mode, email, method = "new", None, parts[1]
    else:
        mode, email, method = parts[1], parts[2] or None, parts[3]
    if mode not in {"new", "renew"} or (mode == "renew" and not email):
        await callback.answer("Не удалось определить подписку", show_alert=True)
        return
    names = {
        "sbp": "СБП Юкасса",
        "stars": "Telegram Stars",
        "crypto": "криптовалютой",
        "smerch": "СБП smerch.io",
    }
    if method not in names or method == "crypto" and not settings.payment_crypto_enabled or method == "sbp" and not settings.payment_sbp_enabled or method == "stars" and not settings.payment_stars_enabled or method == "smerch" and not settings.payment_smerch_enabled:
        await callback.answer("Способ оплаты временно отключён", show_alert=True)
        return
    await callback.message.edit_text(
        f"Оплата через {names[method]}. Выберите срок подписки:",
        reply_markup=plans_keyboard_for_method(method, mode, email),
    )
    await callback.answer()


@router.message(F.text == "Trial подписка🪐")
async def test_subscription(message: Message):
    if not settings.test_plans:
        await message.answer("Тестовые подписки временно недоступны.", reply_markup=MAIN_KB)
        return
    await message.answer("Выберите тестовый тариф:", reply_markup=test_plans_keyboard())


async def claim_trial(tg_id: int) -> bool:
    async with Session() as session:
        session.add(TrialClaim(tg_id=tg_id))
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            return False
    return True


async def trial_is_available(tg_id: int) -> bool:
    async with Session() as session:
        claim = (await session.execute(select(TrialClaim).where(TrialClaim.tg_id == tg_id))).scalar_one_or_none()
    if claim is None:
        return True

    if await list_subscriptions(tg_id):
        return False

    await release_trial(tg_id)
    return True


async def release_trial(tg_id: int) -> None:
    async with Session() as session:
        await session.execute(delete(TrialClaim).where(TrialClaim.tg_id == tg_id))
        await session.commit()


@router.callback_query(F.data.startswith("testbuy:"))
async def activate_test_subscription(callback: CallbackQuery):
    if await user_is_blocked(callback.from_user.id):
        await callback.answer("Доступ ограничен", show_alert=True)
        return
    code = callback.data.split(":", 1)[1]
    plan = next((p for p in settings.test_plans if p.code == code), None)
    if not plan:
        await callback.answer("Тестовый тариф не найден", show_alert=True)
        return

    await callback.answer("Активирую...")
    try:
        trial_available = await trial_is_available(callback.from_user.id)
    except Exception:
        log.exception("trial availability check failed for tg=%s", callback.from_user.id)
        await callback.message.answer("❌ Не удалось проверить доступность trial. Попробуйте ещё раз позже.")
        return
    if not trial_available or not await claim_trial(callback.from_user.id):
        await callback.message.answer("Тестовая подписка уже была выдана этому аккаунту.")
        return
    try:
        await activate_plan(callback.from_user.id, plan, mode="new")
    except Exception as e:
        await release_trial(callback.from_user.id)
        log.exception("test subscription activation failed")
        try:
            await callback.message.answer(
                "❌ Не удалось выдать тестовую подписку.\n"
                f"<code>{html.escape(type(e).__name__)}: {html.escape(str(e))}</code>"
            )
        except Exception:
            log.exception("failed to send test subscription error")
        return

    traffic_text = f"{plan.traffic_gb} ГБ" if plan.traffic_gb > 0 else "без ограничений"
    try:
        await callback.message.edit_text(
            f"✅ Тестовая подписка «{plan.title}» активирована.\n"
            f"Лимит трафика: {traffic_text}\nСкорость: без ограничений."
        )
    except Exception:
        log.exception("edit_text failed")
    await send_subscription(callback.from_user.id)


@router.callback_query(F.data.startswith("buy:"))
async def buy_plan(callback: CallbackQuery):
    if await user_is_blocked(callback.from_user.id):
        await callback.answer("Доступ ограничен", show_alert=True)
        return
    parts = callback.data.split(":")
    if len(parts) >= 5:
        mode, method, subscription_email, code = parts[1], parts[2], parts[3] or None, parts[4]
    else:
        mode, method, subscription_email, code = "new", parts[1] if len(parts) == 3 else "sbp", None, parts[2] if len(parts) == 3 else parts[1]
    if mode not in {"new", "renew"} or (mode == "renew" and not subscription_email):
        await callback.answer("Не удалось определить подписку", show_alert=True)
        return
    plan = next((p for p in all_paid_plans() if p.code == code), None)
    if not plan:
        await callback.answer("Тариф не найден", show_alert=True)
        return
    if mode == "renew":
        subscriptions = await list_subscriptions(callback.from_user.id)
        subscription = next(
            (item for item in subscriptions if item["email"] == subscription_email),
            None,
        )
        if subscription is None:
            await callback.answer("Подписка не найдена", show_alert=True)
            return
        is_router_subscription = subscription["email"].startswith("router-")
        if plan.is_router != is_router_subscription:
            await callback.answer("Выберите тариф того же типа, что и подписка", show_alert=True)
            return

    await expire_pending_orders()
    async with Session() as session:
        pending = await session.scalar(select(func.count(Order.id)).where(
            Order.tg_id == callback.from_user.id,
            Order.status.in_({"pending", "processing"}),
        ))
        user = await get_or_create_user(session, callback.from_user.id, callback.from_user.username, callback.from_user.first_name)
        promo = None
        if user.promo_code:
            promo = (await session.execute(select(PromoCode).where(
                PromoCode.code == user.promo_code,
                PromoCode.enabled.is_(True),
            ))).scalar_one_or_none()
    if pending:
        minutes = settings.payment_pending_timeout_seconds // 60
        await callback.answer(
            f"У вас уже есть незавершённый платёж. Он автоматически сгорит через {minutes} мин., "
            "после чего можно будет создать новый.",
            show_alert=True,
        )
        return
    discount_percent = promo.discount_percent if promo and (not promo.max_uses or promo.uses < promo.max_uses) else 0
    amount = (plan.price * Decimal(100 - discount_percent) / Decimal(100)).quantize(Decimal("0.01"))

    if method == "smerch" and smerch is None:
        await callback.answer("Smerch не настроен: укажите SMERCH_API_KEY в .env.", show_alert=True)
        return
    if method == "crypto" and heleket is None:
        await callback.answer("Heleket не настроен: укажите HELEKET_MERCHANT_ID и HELEKET_API_KEY в .env.", show_alert=True)
        return

    if method == "stars":
        if plan.stars_price <= 0:
            await callback.answer("Цена в Stars для этого тарифа не настроена", show_alert=True)
            return
        public_id = uuid.uuid4().hex[:20]
        async with Session() as session:
            session.add(Order(
                public_id=public_id,
                tg_id=callback.from_user.id,
                plan_code=plan.code,
                amount=amount,
                days=plan.days,
                traffic_gb=plan.traffic_gb,
                subscription_mode=mode,
                subscription_email=subscription_email,
            ))
            await session.commit()
        await callback.message.answer_invoice(
            title=f"VPN — {plan.title}",
            description=f"VPN-подписка на {plan.title}",
            payload=public_id,
            currency="XTR",
            prices=[LabeledPrice(label=plan.title, amount=plan.stars_price)],
        )
        await callback.answer()
        return

    public_id = uuid.uuid4().hex[:20]
    async with Session() as session:
        order = Order(
            public_id=public_id,
            tg_id=callback.from_user.id,
            plan_code=plan.code,
            amount=amount,
            days=plan.days,
            traffic_gb=plan.traffic_gb,
            subscription_mode=mode,
            subscription_email=subscription_email,
            promo_code=promo.code if discount_percent else None,
            discount_amount=plan.price - amount,
        )
        session.add(order)
        await session.commit()

    if method == "crypto":
        try:
            invoice_id, payment_url = await heleket.create_invoice(
                amount,
                settings.heleket_currency,
                f"{settings.bot_name}: {plan.title}",
                public_id,
                settings.heleket_webhook_url,
                settings.payment_pending_timeout_seconds,
            )
        except Exception:
            log.exception("create Heleket invoice failed")
            async with Session() as session:
                order = (await session.execute(select(Order).where(Order.public_id == public_id))).scalar_one()
                order.status = "error"
                await session.commit()
            await callback.answer("Не удалось создать криптоплатёж", show_alert=True)
            return

        async with Session() as session:
            order = (await session.execute(select(Order).where(Order.public_id == public_id))).scalar_one()
            order.payment_id = f"heleket:{invoice_id}"
            await session.commit()

        await callback.message.edit_text(
            f"<b>{plan.title}</b>\nСумма: <b>{amount:.2f} ₽</b>\n\n"
            "Оплатите счёт через Heleket, затем нажмите «Проверить оплату».",
            reply_markup=heleket_payment_keyboard(payment_url, public_id),
        )
        await callback.answer()
        return

    if method == "smerch":
        try:
            tx_uuid, payment_url = await smerch.create_payment(
                amount,
                settings.smerch_currency,
                settings.smerch_payment_method,
                public_id,
                f"{settings.bot_name}: {plan.title}",
                user_id=f"tg{callback.from_user.id}",
                user_name=callback.from_user.full_name or "",
            )
        except Exception:
            log.exception("create Smerch payment failed")
            async with Session() as session:
                order = (await session.execute(select(Order).where(Order.public_id == public_id))).scalar_one()
                order.status = "error"
                await session.commit()
            await callback.answer("Не удалось создать платёж СБП", show_alert=True)
            return

        async with Session() as session:
            order = (await session.execute(select(Order).where(Order.public_id == public_id))).scalar_one()
            order.payment_id = f"smerch:{tx_uuid}"
            await session.commit()

        await callback.message.edit_text(
            f"<b>{plan.title}</b>\nСумма: <b>{amount:.2f} ₽</b>\n\n"
            "Оплатите через СБП, затем нажмите «Проверить оплату».",
            reply_markup=heleket_payment_keyboard(payment_url, public_id, "💠 Оплатить через СБП (Smerch)"),
        )
        await callback.answer()
        return

    bot_info = await bot.get_me()
    return_url = f"https://t.me/{bot_info.username}?start=check_{public_id}"

    try:
        payment_id, payment_url = await yk.create_sbp_payment(
            amount,
            f"{settings.bot_name}: {plan.title}",
            return_url,
            {"order_id": public_id, "tg_id": str(callback.from_user.id), "plan": plan.code},
        )
    except Exception as e:
        log.exception("create payment failed")
        async with Session() as session:
            order = (await session.execute(select(Order).where(Order.public_id == public_id))).scalar_one()
            order.status = "error"
            await session.commit()
        await callback.answer("Не удалось создать платёж", show_alert=True)
        return

    async with Session() as session:
        order = (await session.execute(select(Order).where(Order.public_id == public_id))).scalar_one()
        order.payment_id = payment_id
        await session.commit()

    await callback.message.edit_text(
        f"<b>{plan.title}</b>\nСумма: <b>{amount:.2f} ₽</b>\n\nНажмите «Оплатить по СБП». После оплаты нажмите «Проверить оплату».",
        reply_markup=payment_keyboard(payment_url, public_id),
    )
    await callback.answer()


@router.pre_checkout_query()
async def process_pre_checkout(query: PreCheckoutQuery):
    async with Session() as session:
        order = (await session.execute(
            select(Order).where(Order.public_id == query.invoice_payload, Order.tg_id == query.from_user.id)
        )).scalar_one_or_none()
    if not order or order.status != "pending":
        await query.answer(ok=False, error_message="Заказ не найден или уже обработан")
        return
    await query.answer(ok=True)


@router.message(F.successful_payment)
async def process_stars_payment(message: Message):
    payment = message.successful_payment
    async with Session() as session:
        order = (await session.execute(
            select(Order).where(Order.public_id == payment.invoice_payload, Order.tg_id == message.from_user.id)
        )).scalar_one_or_none()
    if not order:
        log.error("Stars payment received for unknown order: %s", payment.invoice_payload)
        await message.answer("Платёж получен, но заказ не найден. Обратитесь в поддержку.")
        return
    try:
        await activate_order(order)
    except Exception:
        log.exception("Stars payment activation failed for order=%s", order.public_id)
        await message.answer("Платёж получен, но активация не завершилась. Обратитесь в поддержку.")
        return
    await message.answer("✅ Оплата Stars подтверждена. Подписка активирована!")
    await send_subscription(message.from_user.id)


async def activate_plan(tg_id: int, plan: Plan, mode: str = "new", subscription_email: str | None = None) -> User:
    if mode == "renew" and subscription_email:
        is_router_subscription = subscription_email.startswith("router-")
        if plan.is_router != is_router_subscription:
            raise ValueError("Тариф и продлеваемая подписка должны быть одного типа")

    async with Session() as session:
        user = (await session.execute(select(User).where(User.tg_id == tg_id))).scalar_one_or_none()
        if user is None:
            user = User(tg_id=tg_id)
            session.add(user)
            await session.flush()

        now = datetime.now(timezone.utc)
        existing = None
        existing_client = None
        xui_email = subscription_email if mode == "renew" else None

        if mode == "renew" and xui_email:
            try:
                data = await xui.get_client(xui_email)
                if data:
                    existing = data
                    existing_client = data.get("client") or data if isinstance(data, dict) else None
            except Exception:
                log.exception("xui.get_client(%s) failed", xui_email)

        target_ids = await xui.active_target_inbound_ids(
            settings.target_inbound_ids, settings.target_protocols, settings.auto_attach_all_enabled
        )
        log.info("activate_plan tg=%s target_ids=%s existing=%s", tg_id, target_ids, bool(existing_client))

        if mode == "renew" and not existing_client:
            raise ValueError("Подписка для продления не найдена")

        if existing_client and xui_email:
            client = dict(existing_client)
            if client.get("id") is not None:
                client["id"] = str(client["id"])
            allowed_ips = client.get("allowedIPs")
            if isinstance(allowed_ips, str):
                try:
                    parsed_allowed_ips = json.loads(allowed_ips) if allowed_ips else []
                except json.JSONDecodeError:
                    parsed_allowed_ips = [allowed_ips]
                client["allowedIPs"] = parsed_allowed_ips if isinstance(parsed_allowed_ips, list) else []
            current_expiry = int(client.get("expiryTime") or 0)
            if current_expiry > 0:
                base = datetime.fromtimestamp(current_expiry / 1000, tz=timezone.utc)
                new_expiry = base + timedelta(days=plan.days) if base > now else now + timedelta(days=plan.days)
            else:
                new_expiry = now + timedelta(days=plan.days)
            client["expiryTime"] = int(new_expiry.timestamp() * 1000)
            client["totalGB"] = plan.traffic_gb * 1024**3 if plan.traffic_gb > 0 else 0
            client["limitHwid"] = plan.hwid_limit
            client["limitIp"] = plan.limit_ip
            if plan.is_router:
                client["comment"] = f"Router {user.tg_id}"
            client["enable"] = True
            client.setdefault("tgId", user.tg_id)
            await xui.update_client(xui_email, client)

            existing_ids: set[int] = set()
            if isinstance(existing, dict):
                for key in ("inboundIds", "inbound_ids", "inbounds"):
                    ids = existing.get(key)
                    if isinstance(ids, list):
                        for value in ids:
                            try:
                                existing_ids.add(int(value))
                            except (TypeError, ValueError):
                                pass
                    elif isinstance(ids, dict):
                        for value in ids.keys():
                            try:
                                existing_ids.add(int(value))
                            except (TypeError, ValueError):
                                pass
            missing = [x for x in target_ids if x not in existing_ids]
            if missing:
                await xui.attach_client(xui_email, missing)
            user.xui_email = xui_email
            user.sub_id = client.get("subId") or user.sub_id
        else:
            email_prefix = "router-" if plan.is_router else ""
            email = f"{email_prefix}{user.tg_id}-{uuid.uuid4().hex[:10]}"
            client = {
                "email": email,
                "totalGB": plan.traffic_gb * 1024**3 if plan.traffic_gb > 0 else 0,
                "expiryTime": int((now + timedelta(days=plan.days)).timestamp() * 1000),
                "tgId": user.tg_id,
                "limitHwid": plan.hwid_limit,
                "limitIp": plan.limit_ip,
                "enable": True,
                "comment": (
                    f"Router {user.tg_id}"
                    if plan.is_router
                    else f"Telegram {user.tg_id}"
                ),
            }
            log.info("create_client payload=%s target_ids=%s", client, target_ids)
            await xui.create_client(client, target_ids)
            user.xui_email = email
            created = await xui.get_client(email)
            if created:
                created_client = created.get("client") or created
                user.sub_id = created_client.get("subId") or user.sub_id

        await session.commit()

        if not user.sub_id and user.xui_email:
            data = await xui.get_client(user.xui_email)
            if data:
                client = data.get("client") or data
                user.sub_id = client.get("subId")
                await session.commit()

        log.info("activate_plan done tg=%s email=%s sub_id=%s", tg_id, user.xui_email, user.sub_id)
        return user


async def activate_order(order: Order) -> tuple[User, str]:
    async with payment_lock:
        async with Session() as session:
            current = (await session.execute(select(Order).where(Order.id == order.id))).scalar_one()
            user = (await session.execute(select(User).where(User.tg_id == current.tg_id))).scalar_one()
            if current.status in {"paid", "refund_requested"}:
                return user, "already"
            if current.status == "processing":
                return user, "processing"
            current.status = "processing"
            await session.commit()
            plan = next(p for p in all_paid_plans() if p.code == current.plan_code)
        try:
            user = await activate_plan(
                current.tg_id,
                plan,
                mode=current.subscription_mode or "new",
                subscription_email=current.subscription_email,
            )
        except Exception:
            async with Session() as session:
                current = (await session.execute(select(Order).where(Order.id == order.id))).scalar_one()
                current.status = "pending"
                await session.commit()
            raise
        async with Session() as session:
            current = (await session.execute(select(Order).where(Order.id == order.id))).scalar_one()
            current.status = "paid"
            current.paid_at = datetime.now(timezone.utc)
            if current.promo_code:
                promo = (await session.execute(select(PromoCode).where(PromoCode.code == current.promo_code))).scalar_one_or_none()
                if promo:
                    promo.uses += 1
            referrer_id = user.referred_by
            await session.commit()
        if referrer_id:
            try:
                await bot.send_message(referrer_id, "🎉 Ваш приглашённый пользователь оформил подписку.")
            except Exception:
                log.exception("referral notification failed tg=%s", referrer_id)
        return user, "activated"


async def process_payment(order: Order) -> bool:
    if not order.payment_id:
        return False

    if order.payment_id.startswith("heleket:"):
        if heleket is None:
            return False
        invoice_id = order.payment_id.split(":", 1)[1]
        invoice = await heleket.get_invoice(invoice_id)
        log.info(
            "Heleket payment status order=%s invoice=%s status=%s",
            order.public_id,
            invoice_id,
            invoice.get("payment_status") or invoice.get("status"),
        )
        if (invoice.get("payment_status") or invoice.get("status")) not in {"paid", "paid_over"}:
            return False
        await activate_order(order)
        return True

    if order.payment_id.startswith("smerch:"):
        if smerch is None:
            return False
        tx_uuid = order.payment_id.split(":", 1)[1]
        try:
            tx_data = await smerch.get_transaction(tx_uuid)
        except Exception:
            log.exception("Smerch get_transaction failed")
            return False
        tx = tx_data.get("transaction") if isinstance(tx_data.get("transaction"), dict) else tx_data
        status = tx.get("status")
        log.info(
            "Smerch payment status order=%s tx=%s status=%s",
            order.public_id,
            tx_uuid,
            status,
        )
        if status != "paid":
            return False
        await activate_order(order)
        return True

    payment = None
    for attempt in range(3):
        payment = await yk.get_payment(order.payment_id)
        log.info(
            "payment status order=%s payment=%s attempt=%s status=%s paid=%s",
            order.public_id,
            order.payment_id,
            attempt + 1,
            payment.get("status"),
            payment.get("paid"),
        )
        if payment.get("status") == "succeeded" and payment.get("paid") is True:
            break
        if payment.get("status") in {"canceled", "cancelled"}:
            return False
        if attempt < 2:
            await asyncio.sleep(1.5)
    if not payment or payment.get("status") != "succeeded" or payment.get("paid") is not True:
        return False
    await activate_order(order)
    return True


@router.callback_query(F.data.startswith("check:"))
async def check_payment(callback: CallbackQuery):
    public_id = callback.data.split(":", 1)[1]
    async with Session() as session:
        order = (await session.execute(select(Order).where(Order.public_id == public_id, Order.tg_id == callback.from_user.id))).scalar_one_or_none()
    if not order:
        await callback.answer("Заказ не найден", show_alert=True)
        return
    try:
        ok = await process_payment(order)
    except Exception as error:
        log.exception("payment check failed")
        await callback.answer(f"Не удалось проверить или активировать платёж: {type(error).__name__}", show_alert=True)
        return
    if not ok:
        await callback.answer("Платёж пока не подтверждён", show_alert=True)
        return
    await callback.message.edit_text("✅ Оплата подтверждена. Доступ активирован.")
    await send_subscription(callback.from_user.id)
    await callback.answer()


@router.callback_query(F.data.startswith("cancel:"))
async def cancel_payment(callback: CallbackQuery):
    public_id = callback.data.split(":", 1)[1]
    async with Session() as session:
        order = (await session.execute(select(Order).where(Order.public_id == public_id, Order.tg_id == callback.from_user.id))).scalar_one_or_none()
        if order and order.status == "pending":
            order.status = "cancelled"
            await session.commit()
    await callback.message.edit_text("Заказ отменён.")
    await callback.answer()


async def send_subscription(tg_id: int):
    subscriptions = await list_subscriptions(tg_id)
    if not subscriptions:
        await bot.send_message(tg_id, "Активной подписки пока нет. Нажмите «💳 Оплатить подписку».", reply_markup=MAIN_KB)
        return
    blocks = []
    qr_buttons = []
    palette = ["⚡", "💎", "🎯", "✨", "🚀", "🔥", "🌟", "⚙️"]
    for index, subscription in enumerate(subscriptions, start=1):
        client = subscription["client"]
        sub_id = client.get("subId")
        url = await xui.subscription_url(str(sub_id)) if sub_id else None
        subscription_type = "🏠 Роутер" if subscription["email"].startswith("router-") else "📱 Устройства"
        expiry = int(client.get("expiryTime") or 0)
        expiry_text = (
            f"{-expiry // 86_400_000} дней после первого использования"
            if expiry < 0
            else datetime.fromtimestamp(expiry / 1000, tz=timezone.utc).strftime("%d.%m.%Y %H:%M UTC")
            if expiry
            else "без срока"
        )
        block = (
            f"<b>✨ Подписка {index} · {subscription_type}</b>\n"
            f"⏳ Срок: <b>{expiry_text}</b>"
        )
        if url:
            block += f"\n🔗 <code>{url}</code>\n📲 <i>Импорт через QR или буфер обмена</i>"
            accent = palette[(index - 1) % len(palette)]
            qr_buttons.append([InlineKeyboardButton(
                text=f"{accent} Показать QR подписки {index}",
                callback_data=f"subscription_qr:{index}",
            )])
        blocks.append(block)
    text = "<b>💎 Ваши активные подписки</b>\n\n" + "\n\n".join(blocks)
    text += (
        "\n\n🔥 <b>Быстрый импорт</b>\n"
        "Нажмите на нужный QR подписки ниже, чтобы открыть его и моментально импортировать подписку в Happ или INCY."
    )
    qr_buttons.append([InlineKeyboardButton(text="🧭 Маршрутизация", callback_data="info:routing")])
    keyboard = InlineKeyboardMarkup(inline_keyboard=qr_buttons)
    await bot.send_message(tg_id, text, reply_markup=keyboard)


def generate_qr_code_bytes(url: str, bg_template_path: str = "qr_template.png") -> bytes:
    return generate_qr_png(url)

    import qrcode
    from PIL import Image, ImageDraw, ImageFont

    canvas_size = 1024
    qr_left = qr_top = 188
    qr_size = 648
    center = (512, 512)
    circle_radius = 106
    # Keep the output as one clean QR code. The SVG contributes styling values,
    # not a raster background; the optional argument remains for API compatibility.
    del bg_template_path
    template = Image.new("RGBA", (canvas_size, canvas_size), (255, 255, 255, 255))
    qr = qrcode.QRCode(version=None, box_size=1, border=0, error_correction=qrcode.constants.ERROR_CORRECT_H)
    qr.add_data(url)
    qr.make(fit=True)
    modules = qr.get_matrix()
    module_count = len(modules)
    cell = qr_size / module_count
    draw = ImageDraw.Draw(template, "RGBA")

    def gradient_color(canvas_x: float) -> tuple[int, int, int, int]:
        ratio = max(0.0, min(1.0, (canvas_x - qr_left) / qr_size))
        if ratio <= 0.5:
            start, end, local = (0, 51, 255), (122, 0, 255), ratio * 2
        else:
            start, end, local = (122, 0, 255), (139, 0, 139), (ratio - 0.5) * 2
        return tuple(round(start[i] + (end[i] - start[i]) * local) for i in range(3)) + (255,)

    def overlaps_center(left: float, top: float, right: float, bottom: float) -> bool:
        closest_x = max(left, min(center[0], right))
        closest_y = max(top, min(center[1], bottom))
        return (closest_x - center[0]) ** 2 + (closest_y - center[1]) ** 2 < circle_radius ** 2

    def rounded_box(left: float, top: float, right: float, bottom: float, radius: float, fill):
        draw.rounded_rectangle((round(left), round(top), round(right), round(bottom)), radius=round(radius), fill=fill)

    finder_matrix_origins = ((0, 0), (module_count - 7, 0), (0, module_count - 7))
    finder_cells = {(x, y) for origin_x, origin_y in finder_matrix_origins for y in range(origin_y, origin_y + 7) for x in range(origin_x, origin_x + 7)}
    for y, row in enumerate(modules):
        for x, enabled in enumerate(row):
            if not enabled or (x, y) in finder_cells:
                continue
            left = qr_left + x * cell + 0.5
            top = qr_top + y * cell + 0.5
            right = qr_left + (x + 1) * cell - 0.5
            bottom = qr_top + (y + 1) * cell - 0.5
            if not overlaps_center(left, top, right, bottom):
                rounded_box(left, top, right, bottom, 3, gradient_color((left + right) / 2))

    finder_canvas_origins = ((qr_left, qr_top), (qr_left + qr_size - 126, qr_top), (qr_left, qr_top + qr_size - 126))
    for left, top in finder_canvas_origins:
        color = gradient_color(left + 63)
        rounded_box(left, top, left + 126, top + 126, 16, color)
        rounded_box(left + 18, top + 18, left + 108, top + 108, 12, (255, 255, 255, 255))
        rounded_box(left + 36, top + 36, left + 90, top + 90, 8, color)

    logo = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
    logo_draw = ImageDraw.Draw(logo, "RGBA")
    logo_draw.ellipse(
        (center[0] - circle_radius, center[1] - circle_radius,
         center[0] + circle_radius, center[1] + circle_radius),
        fill=(17, 22, 37, 255),
    )

    def font(path: str, size: int):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            return ImageFont.load_default()

    bold = "C:/Windows/Fonts/arialbd.ttf"
    italic = "C:/Windows/Fonts/ariali.ttf"
    xyz_font = font(bold, 52)
    vpn_font = font(italic, 25)
    line_font = font(bold, 16)
    small_font = font(italic, 13)

    def gradient_text(text: str, position: tuple[int, int], text_font, colors: tuple[tuple[int, int, int], tuple[int, int, int]], anchor: str = "la"):
        mask = Image.new("L", (canvas_size, canvas_size), 0)
        mask_draw = ImageDraw.Draw(mask)
        mask_draw.text(position, text, font=text_font, anchor=anchor, fill=255)
        gradient = Image.new("RGBA", (canvas_size, canvas_size))
        gradient_pixels = gradient.load()
        for x in range(canvas_size):
            ratio = x / max(1, canvas_size - 1)
            color = tuple(round(colors[0][i] + (colors[1][i] - colors[0][i]) * ratio) for i in range(3)) + (255,)
            for y in range(canvas_size):
                gradient_pixels[x, y] = color
        logo.alpha_composite(Image.composite(gradient, Image.new("RGBA", gradient.size), mask))

    logo_draw.text((488, 466), "XYZ", font=xyz_font, anchor="mm", fill=(255, 255, 255, 255))
    gradient_text("VPN", (555, 443), vpn_font, ((147, 51, 234), (255, 128, 32)), anchor="mm")

    label = "VLESS / XRAY"
    label_width = logo_draw.textlength(label, font=line_font)
    label_x = center[0] - label_width / 2
    logo_draw.text((label_x, 520), "VLESS", font=line_font, fill=(147, 51, 234, 255))
    label_x += logo_draw.textlength("VLESS", font=line_font)
    logo_draw.text((label_x, 520), " / ", font=line_font, fill=(255, 255, 255, 255))
    label_x += logo_draw.textlength(" / ", font=line_font)
    logo_draw.text((label_x, 520), "XRAY", font=line_font, fill=(255, 176, 48, 255))
    gradient_text("AmneziaWG 3.1", (center[0], 557), small_font, ((147, 51, 234), (70, 150, 255)), anchor="mm")
    template.alpha_composite(logo)

    buffer = io.BytesIO()
    template.save(buffer, format="PNG")
    return buffer.getvalue()


def build_subscription_qr_image(url: str, *, premium: bool = True) -> bytes:
    del premium
    return generate_qr_png(url)


@router.callback_query(F.data.startswith("subscription_qr:"))
async def show_subscription_qr(callback: CallbackQuery):
    try:
        index = int(callback.data.split(":", 1)[1])
    except (TypeError, ValueError):
        await callback.answer("Подписка не найдена", show_alert=True)
        return

    subscriptions = await list_subscriptions(callback.from_user.id)
    if index < 1 or index > len(subscriptions):
        await callback.answer("Подписка не найдена", show_alert=True)
        return

    subscription = subscriptions[index - 1]
    client = subscription["client"]
    sub_id = client.get("subId")
    url = await xui.subscription_url(str(sub_id)) if sub_id else None
    if not url:
        await callback.answer("Для этой подписки QR-код недоступен", show_alert=True)
        return

    try:
        qr_bytes = build_subscription_qr_image(url, premium=True)
        await callback.message.answer_photo(
            BufferedInputFile(qr_bytes, filename=f"subscription-{index}-qr.png"),
            caption=f"<b>QR-код подписки {index}</b>",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="❌ Закрыть", callback_data=f"close_qr:{index}")]]
            ),
        )
        await callback.answer()
    except Exception:
        log.exception("subscription QR generation failed")
        await callback.answer("Не удалось подготовить QR-код", show_alert=True)


@router.callback_query(F.data.startswith("close_qr:"))
async def close_subscription_qr(callback: CallbackQuery):
    try:
        await callback.message.delete()
    except Exception:
        log.exception("failed to delete QR message")
    await callback.answer()


@router.message(F.text == "👤 Моя подписка")
async def my_subscription(message: Message):
    await send_subscription(message.from_user.id)


@router.message(F.text == "ℹ️ Информация")
async def info(message: Message):
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🧭 Маршрутизация", callback_data="info:routing")],
            [InlineKeyboardButton(text="📡 Для роутеров", callback_data="info:routers")],
            [InlineKeyboardButton(text="📄 Правила сервиса", url="https://telegra.ph/Pravila-servisa-XYZvpn-09-22")],
            [InlineKeyboardButton(text="🔒 Политика конфиденциальности", url="https://telegra.ph/Politika-konfidencialnosti-09-22-94")],
            [InlineKeyboardButton(text="📑 Оферта", url="https://telegra.ph/Oferta-09-22-6")],
        ]
    )
    await message.answer(settings.info_text.replace(r"\n", "\n"), reply_markup=keyboard)


@router.callback_query(F.data == "info:routing")
async def routing_info(callback: CallbackQuery):
    await callback.message.answer(
        "<b>Включение маршрутизации на устройствах </b>\n\n"
        "Выберите приложение, для которого нужна инструкция:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📱 Happ", callback_data="info:routing_rule")],
            [InlineKeyboardButton(text="📱 Incy", callback_data="info:routing_incy")],
            [InlineKeyboardButton(text="↩️ Назад к информации", callback_data="info:back")],
        ]),
    )
    await callback.answer()


@router.callback_query(F.data == "info:routers")
async def router_info(callback: CallbackQuery):
    await callback.message.answer(
        "<b>📡 Подключение на роутере через Forkop</b>\n\n"
        "<b>Требования:</b> OpenWrt 24.10 или новее, от 128 МБ ОЗУ и свободное место для установки.\n\n"
        "<b>1. Установите Forkop</b>\n"
        "Подключитесь к роутеру по SSH и выполните:\n"
        "<code>sh &lt;(wget -O - https://raw.githubusercontent.com/ushan0v/forkop/main/install.sh)</code>\n\n"
        "<b>2. Откройте Forkop</b>\n"
        "В LuCI перейдите: <b>Службы → Forkop</b>.\n\n"
        "<b>3. Добавьте подписку</b>\n"
        "На вкладке <b>Секции</b> нажмите <b>Добавить</b>. В поле <b>Подписка</b> вставьте ссылку подписки из Telegram-бота.\n"
        "В поле <b>URI подключения</b> можно вставить одну VLESS-ссылку, если подписка не используется.\n\n"
        "<b>4. Выберите маршрутизацию</b>\n"
        "На вкладке <b>Условия</b> выберите нужные списки или укажите свои домены и IP-адреса.\n\n"
        "<b>5. Запустите и проверьте</b>\n"
        "Нажмите <b>Сохранить и применить</b>. В разделе <b>Статус</b> запустите диагностику и проверьте секции в Дашборде.\n\n"
        "<b>ℹ️ Важное ограничение:</b> тариф для роутера рассчитан на 1 подключённое устройство — сам роутер. "
        "В отдельный router-тариф не нужно копировать обычную подписку с 3 устройствами.\n\n"
        '<a href="https://ushan0v.github.io/forkop/">Документация Forkop</a> · '
        '<a href="https://t.me/forkop_chat">Чат Forkop</a>',
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="↩️ Назад к информации", callback_data="info:back")],
        ]),
    )
    await callback.answer()


@router.callback_query(F.data == "info:routing_rule")
async def routing_rule(callback: CallbackQuery):
    await callback.message.answer(
        "<b>Как включить маршрутизацию в Happ чтобы русские сайты открывались напрямую минуя VPN:</b>\n\n"
        "1. <b>Нажмите на ссылку ниже</b>, чтобы скопировать её целиком:\n\n"
        f"<code>{html.escape(ROUTING_RULE)}</code>\n\n"
        "2. <b>Откройте приложение Happ</b> на вашем устройстве.\n\n"
        "3. Перейдите в раздел <b>«Маршрутизация»</b> (Routing) "
        "или нажмите на иконку добавления правил/ссылок, если приложение сразу распознает буфер обмена.\n\n"
        "4. Нажмите кнопку <b>«Добавить»</b> (или значок «+») и <b>вставьте скопированную ссылку</b> в поле для URL.\n\n"
        "5. Сохраните правило и активируйте его.\n\n"
        "━━━━━━━━━━━━━━\n\n"
        "⚠️ <b>Важное примечание:</b> Я не добавляю это правило напрямую в саму подписку. "
        "Приложение Happ часто капризничает, поэтому в обычной подписке (не JSON) этого правила не будет — "
        "иначе возможны внезапные отключения соединения. Сейчас ведется активная работа над полноценной JSON-подпиской, "
        "где всё будет работать стабильно «из коробки».\n\n"
        "Вам требуется <b>помощь с настройкой других разделов</b> в Happ или есть вопросы по <b>правилам маршрутизации</b> конкретных сайтов?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="↩️ Назад к маршрутизации", callback_data="info:routing")],
        ]),
    )
    await callback.answer()


@router.callback_query(F.data == "info:routing_incy")
async def routing_incy(callback: CallbackQuery):
    await callback.message.answer(
        "<b>Как включить маршрутизацию в Incy чтобы русские сайты открывались напрямую минуя VPN:</b>\n\n"
        "1. <b>Нажмите на ссылку ниже</b>, чтобы скопировать её целиком:\n\n"
        f"<code>{html.escape(INCY_ROUTING_RULE)}</code>\n\n"
        "2. Откройте приложение <b>Incy</b> на вашем устройстве.\n\n"
        "3. Перейдите в раздел маршрутизации и добавьте скопированную ссылку.\n\n"
        "4. Сохраните правило и активируйте его.\n\n"
        "━━━━━━━━━━━━━━\n\n"
        "⚠️ <b>Важное примечание:</b> Я не добавляю это правило напрямую в саму подписку. "
        "Приложение Happ часто капризничает, поэтому в обычной подписке (не JSON) этого правила не будет — "
        "иначе возможны внезапные отключения соединения. Сейчас ведется активная работа над полноценной JSON-подпиской, "
        "где всё будет работать стабильно «из коробки».\n\n"
        "Вам требуется <b>помощь с настройкой других разделов</b> в Happ или есть вопросы по <b>правилам маршрутизации</b> конкретных сайтов?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="↩️ Назад к приложениям", callback_data="info:routing")],
        ]),
    )
    await callback.answer()


@router.callback_query(F.data == "info:back")
async def info_back(callback: CallbackQuery):
    await callback.message.answer(
        settings.info_text.replace(r"\n", "\n"),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🧭 Маршрутизация", callback_data="info:routing")],
            [InlineKeyboardButton(text="📡 Для роутеров", callback_data="info:routers")],
            [InlineKeyboardButton(text="📄 Правила сервиса", url="https://telegra.ph/Pravila-servisa-XYZvpn-09-22")],
            [InlineKeyboardButton(text="🔒 Политика конфиденциальности", url="https://telegra.ph/Politika-konfidencialnosti-09-22-94")],
            [InlineKeyboardButton(text="📑 Оферта", url="https://telegra.ph/Oferta-09-22-6")],
        ]),
    )
    await callback.answer()


@router.message(F.text == "📢 Telegram-прокси")
async def tg_proxy(message: Message):
    text = "Здесь можно разместить ссылку на ваш Telegram-прокси/инструкцию."
    if settings.telegram_proxy_url:
        text += f"\n\n🔗 {html.escape(settings.telegram_proxy_url)}"
    await message.answer(text, reply_markup=MAIN_KB)


@router.message(F.text == "💬 Поддержка")
async def support(message: Message):
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="💬 Написать в Direct",
                    url=settings.support_direct_url
                )
            ]
        ]
    )
    await message.answer(
        "Нажмите кнопку ниже, чтобы открыть диалог с поддержкой:",
        reply_markup=keyboard
    )


@router.message(SupportState.waiting_message)
async def support_message(message: Message, state: FSMContext):
    if not settings.support_chat_id:
        await message.answer("Поддержка ещё не настроена администратором.")
        await state.clear()
        return
    header = (
        f"<b>Новое обращение</b>\n"
        f"TG ID: <code>{message.from_user.id}</code>\n"
        f"Username: @{message.from_user.username or '—'}\n"
        f"Имя: {message.from_user.full_name}"
    )
    admin_msg = await bot.send_message(settings.support_chat_id, header)
    copied = await bot.copy_message(settings.support_chat_id, message.chat.id, message.message_id)
    async with Session() as session:
        session.add(SupportMessage(tg_id=message.from_user.id, admin_chat_id=settings.support_chat_id, admin_message_id=copied.message_id))
        await session.commit()
    await message.answer("✅ Сообщение отправлено в поддержку. Ответ придёт сюда.", reply_markup=MAIN_KB)
    await state.clear()


@router.message(F.reply_to_message)
async def admin_reply(message: Message):
    if message.from_user.id not in settings.admin_ids:
        return
    replied_id = message.reply_to_message.message_id
    async with Session() as session:
        rec = (await session.execute(select(SupportMessage).where(SupportMessage.admin_message_id == replied_id).order_by(SupportMessage.id.desc()))).scalar_one_or_none()
    if not rec:
        return
    answer = html.escape(message.text or "Получено сообщение.")
    await bot.send_message(rec.tg_id, f"<b>Ответ поддержки:</b>\n\n{answer}")


@web.get("/health")
async def health():
    return {"ok": True}


@web.get("/routing/happ.txt")
async def happ_routing_source():
    return PlainTextResponse(ROUTING_RULE)


@web.post("/payments/yookassa")
async def yookassa_webhook(request: Request):
    payload = await request.json()
    payment_id = ((payload.get("object") or {}).get("id"))
    if payment_id:
        async with Session() as session:
            order = (await session.execute(select(Order).where(Order.payment_id == payment_id))).scalar_one_or_none()
        if order:
            try:
                if await process_payment(order):
                    await send_subscription(order.tg_id)
            except Exception:
                log.exception("webhook payment processing failed")
    return {"ok": True}


@web.post("/payments/heleket")
async def heleket_webhook(request: Request):
    body = await request.body()
    if heleket is None:
        return {"ok": False}

    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return {"ok": False}
    signature = payload.pop("sign", "")
    signed_body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("/", "\\/")
    expected = hashlib.md5(
        base64.b64encode(signed_body.encode("utf-8")) + heleket_api_key.encode("utf-8")
    ).hexdigest()
    if not signature or not hmac.compare_digest(signature, expected):
        return {"ok": False}

    invoice_id = payload.get("uuid")
    if invoice_id and payload.get("status") in {"paid", "paid_over"}:
        async with Session() as session:
            order = (
                await session.execute(
                    select(Order).where(Order.payment_id == f"heleket:{invoice_id}")
                )
            ).scalar_one_or_none()
        if order:
            try:
                if await process_payment(order):
                    await send_subscription(order.tg_id)
            except Exception:
                log.exception("Heleket webhook payment processing failed")
    return {"ok": True}



@web.post("/payments/smerch")
async def smerch_webhook(request: Request):
    raw_body = await request.body()
    if smerch is None or not settings.smerch_webhook_secret:
        return {"ok": False}

    version = request.headers.get("X-Webhook-Version", "")
    webhook_id = request.headers.get("X-Webhook-Id", "")
    timestamp = request.headers.get("X-Webhook-Timestamp", "")
    provided_sig = request.headers.get("X-Webhook-Signature", "").lower()

    body_hash = hashlib.sha256(raw_body).hexdigest()
    canonical = "\n".join([version, webhook_id, timestamp, body_hash])
    expected = hmac.new(
        settings.smerch_webhook_secret.encode("utf-8"),
        canonical.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    if not provided_sig or not hmac.compare_digest(provided_sig, expected):
        log.warning("Smerch webhook signature mismatch")
        return {"ok": False}

    try:
        payload = json.loads(raw_body)
    except json.JSONDecodeError:
        return {"ok": False}

    if payload.get("event") != "transaction.status_updated":
        return {"ok": True}

    tx = payload.get("transaction") or {}
    if tx.get("status") != "paid":
        return {"ok": True}

    tx_uuid = tx.get("uuid")
    if not tx_uuid:
        return {"ok": True}

    async with Session() as session:
        order = (await session.execute(
            select(Order).where(Order.payment_id == f"smerch:{tx_uuid}")
        )).scalar_one_or_none()
    if order:
        try:
            if await process_payment(order):
                await send_subscription(order.tg_id)
        except Exception:
            log.exception("Smerch webhook payment processing failed")
    return {"ok": True}



async def _delivery_payload(request: Request) -> dict | None:
    data: dict = {}
    if request.method == "POST":
        content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type == "application/json":
            try:
                body = await request.json()
            except ValueError:
                return None
            if not isinstance(body, dict):
                return None
            data.update(body)
        elif content_type in {"application/x-www-form-urlencoded", "multipart/form-data"}:
            try:
                form = await request.form()
            except (HTTPException, MultiPartException, ValueError, AssertionError) as exc:
                log.warning("delivery form parse failed: %s", type(exc).__name__)
                return None
            data.update(dict(form))
    for key, value in request.query_params.items():
        if key.lower() == "api_key":
            continue
        data.setdefault(key, value)
    return data


def _delivery_key_matches(request: Request, data: dict, expected: str) -> bool:
    supplied = request.headers.get("X-API-Key", "")
    authorization = request.headers.get("Authorization", "")
    if not supplied and authorization.lower().startswith("bearer "):
        supplied = authorization[7:].strip()
    if not supplied:
        supplied = str(data.get("api_key") or "")
    return bool(expected and supplied) and hmac.compare_digest(
        supplied.encode("utf-8"), expected.encode("utf-8")
    )


async def _deliver_digiseller_activation(request: Request) -> JSONResponse:
    if not settings.digiseller_enabled:
        return JSONResponse({"id": "", "inv": 0, "error": "disabled"}, status_code=503)
    api_key = settings.digiseller_api_key
    if not api_key or settings.digiseller_seller_id <= 0:
        return JSONResponse({"id": "", "inv": 0, "error": "provider not configured"}, status_code=503)
    if not settings.digiseller_product_days:
        return JSONResponse({"id": "", "inv": 0, "error": "products not configured"}, status_code=503)

    data = await _delivery_payload(request)
    if data is None:
        return JSONResponse({"id": "", "inv": 0, "error": "invalid request body"}, status_code=400)
    if not _delivery_key_matches(request, data, api_key):
        log.warning("Digiseller delivery authorization failed")
        return JSONResponse({"id": "", "inv": 0, "error": "unauthorized"}, status_code=401)

    product_raw = data.get("id") or data.get("product_id")
    invoice_raw = data.get("inv") or data.get("invoice_id")
    if isinstance(product_raw, bool) or isinstance(invoice_raw, bool):
        return JSONResponse({"id": "", "inv": 0, "error": "invalid product or invoice ID"}, status_code=400)
    try:
        product_id = int(str(product_raw).strip())
        invoice_id = int(str(invoice_raw).strip())
    except (TypeError, ValueError):
        return JSONResponse({"id": "", "inv": 0, "error": "invalid product or invoice ID"}, status_code=400)
    if product_id <= 0 or invoice_id <= 0:
        return JSONResponse({"id": str(product_id), "inv": invoice_id, "error": "invalid product or invoice ID"}, status_code=400)

    days = settings.digiseller_product_days.get(product_id)
    if days is None:
        log.warning("Digiseller delivery rejected unknown product_id=%s", product_id)
        return JSONResponse({"id": str(product_id), "inv": invoice_id, "error": "unknown product"}, status_code=400)

    verifier = DigisellerClient(settings.digiseller_seller_id, api_key)
    try:
        purchase = await verifier.get_paid_purchase(invoice_id)
    except DigisellerError:
        log.warning("Digiseller purchase verification failed (invoice=%s)", invoice_id)
        return JSONResponse({"id": str(product_id), "inv": invoice_id, "error": "purchase verification failed"}, status_code=403)
    finally:
        await verifier.close()
    if purchase["product_id"] != product_id:
        log.warning("Digiseller invoice product mismatch (invoice=%s)", invoice_id)
        return JSONResponse({"id": str(product_id), "inv": invoice_id, "error": "product mismatch"}, status_code=400)

    order_id = f"digiseller:{invoice_id}"
    code = None
    try:
        async with Session() as session:
            existing = await get_activation_by_order(session, order_id)
            if existing is None:
                legacy = await get_activation_by_order(session, f"dg:{invoice_id}")
                if legacy is not None and legacy.source == "digiseller" and legacy.days == days:
                    existing = legacy

            if existing is not None:
                if existing.days != days or existing.source != "digiseller":
                    return JSONResponse({
                        "id": str(product_id), "inv": invoice_id, "error": "order configuration mismatch"
                    }, status_code=409)
                code = existing.code
            else:
                for _ in range(10):
                    candidate = "XYZ-" + secrets.token_hex(4).upper()
                    if await get_activation_by_code(session, candidate) is None:
                        code = candidate
                        break
                if code is None:
                    return JSONResponse({"id": str(product_id), "inv": invoice_id, "error": "code generation failed"}, status_code=503)
                await create_activation(session, code, order_id, days, source="digiseller")
    except IntegrityError:
        log.warning("Digiseller activation order insert conflicted (invoice=%s)", invoice_id)
        async with Session() as session:
            existing = await get_activation_by_order(session, order_id)
            if existing is None or existing.days != days or existing.source != "digiseller":
                return JSONResponse({"id": str(product_id), "inv": invoice_id, "error": "order processing conflict"}, status_code=409)
            code = existing.code

    log.info("Digiseller delivery processed (invoice=%s, days=%s)", invoice_id, days)
    goods_text = (
        f"Ваш код активации XYZ VPN: {code}. "
        "Как активировать: откройте Telegram-бота (ссылка в чеке), "
        f"отправьте /activate и введите код {code}. "
        f"Срок: {days} дней. Устройств: до 3."
    )
    return JSONResponse({"id": str(product_id), "inv": invoice_id, "goods": goods_text, "error": ""})


@web.api_route("/digiseller/deliver", methods=["GET", "POST"])
async def digiseller_deliver(request: Request):
    """Deliver Digiseller activation codes only for verified paid invoices."""
    return await _deliver_digiseller_activation(request)

@web.get("/payment/return")
async def payment_return(order: str):
    return {"ok": True, "message": "Оплата завершена. Вернитесь в Telegram и нажмите «Проверить оплату».", "order": order}


async def send_expiry_reminders() -> None:
    async with Session() as session:
        users = list((await session.scalars(select(User).where(User.is_blocked.is_(False)))).all())
    now = datetime.now(timezone.utc)
    for user in users:
        try:
            subscriptions = await list_subscriptions(user.tg_id)
            for subscription in subscriptions:
                expiry_ms = int(subscription["client"].get("expiryTime") or 0)
                if expiry_ms <= 0:
                    continue
                days_left = (datetime.fromtimestamp(expiry_ms / 1000, tz=timezone.utc) - now).days
                if expiry_ms <= int(now.timestamp() * 1000):
                    reminder_days_left = 0
                elif days_left in {1, 2}:
                    reminder_days_left = days_left
                else:
                    continue
                async with Session() as session:
                    exists = await session.scalar(select(ReminderLog.id).where(
                        ReminderLog.tg_id == user.tg_id,
                        ReminderLog.email == subscription["email"],
                        ReminderLog.days_left == reminder_days_left,
                    ))
                    if exists:
                        continue
                    session.add(ReminderLog(
                        tg_id=user.tg_id,
                        email=subscription["email"],
                        days_left=reminder_days_left,
                    ))
                    await session.commit()
                if reminder_days_left == 0:
                    reminder_text = (
                        f"⚠️ Подписка <b>{html.escape(subscription['email'])}</b> закончилась. "
                        "Пополните подписку, чтобы снова пользоваться VPN."
                    )
                else:
                    reminder_text = (
                        f"⏰ Подписка <b>{html.escape(subscription['email'])}</b> закончится примерно через "
                        f"{reminder_days_left} дн. Продлите её заранее."
                    )
                await bot.send_message(
                    user.tg_id,
                    reminder_text,
                    reply_markup=expiry_reminder_keyboard(),
                )
        except Exception:
            log.exception("expiry reminder failed tg=%s", user.tg_id)


async def reminder_loop() -> None:
    while True:
        await send_expiry_reminders()
        await asyncio.sleep(3600)


async def scan_router_alerts() -> None:
    now = datetime.now(timezone.utc)
    async with Session() as session:
        for sample in collect_router_signal_snapshots(settings.xui_sqlite_path):
            session.add(RouterSignalSnapshot(
                sub_id=sample["sub_id"],
                email=sample["email"],
                tg_id=sample["tg_id"],
                hwid_count=sample["hwid_count"],
                hwid_limit=sample["hwid_limit"],
                ip_count=sample["ip_count"],
                ip_limit=sample["ip_limit"],
                last_online=sample["last_online"],
                up_bytes=sample["up_bytes"],
                down_bytes=sample["down_bytes"],
                sampled_at=now,
            ))
        await session.execute(
            delete(RouterSignalSnapshot).where(
                RouterSignalSnapshot.sampled_at < now - timedelta(days=31)
            )
        )
        await session.commit()

    candidates = collect_router_alert_candidates(settings.xui_sqlite_path)

    async with Session() as session:
        cutoff = now - timedelta(hours=24)
        rows = (await session.execute(
            select(RouterSignalSnapshot)
            .where(RouterSignalSnapshot.sampled_at >= cutoff)
            .order_by(RouterSignalSnapshot.sub_id, RouterSignalSnapshot.sampled_at)
        )).scalars().all()
        grouped: dict[str, list[RouterSignalSnapshot]] = {}
        for row in rows:
            grouped.setdefault(row.sub_id, []).append(row)

        rates: list[tuple[RouterSignalSnapshot, float]] = []
        for sub_id, samples in grouped.items():
            if len(samples) < 2:
                continue
            first, last = samples[0], samples[-1]
            elapsed = max(1.0, (last.sampled_at - first.sampled_at).total_seconds())
            delta = max(0, last.up_bytes - first.up_bytes) + max(0, last.down_bytes - first.down_bytes)
            rate = delta / elapsed
            if last.hwid_count <= 1 and last.ip_count <= 1:
                rates.append((last, rate))

        if len(rates) >= 4:
            ordered = sorted(rate for _, rate in rates)
            percentile_index = min(len(ordered) - 1, int(len(ordered) * 0.95))
            p95 = ordered[percentile_index]
            for last, rate in rates:
                if traffic_rate_is_router_candidate(rate, p95):
                    candidates.append({
                        "email": last.email,
                        "sub_id": last.sub_id,
                        "tg_id": last.tg_id,
                        "reason": "traffic_1_ip_24h",
                        "details": json.dumps({
                            "single_ip": last.ip_count <= 1,
                            "hwid_count": last.hwid_count,
                            "avg_rate_mbps": round(rate * 8 / 1024 / 1024, 2),
                            "p95_mbps": round(p95 * 8 / 1024 / 1024, 2),
                            "window_hours": round((last.sampled_at - grouped[last.sub_id][0].sampled_at).total_seconds() / 3600, 2),
                        }, ensure_ascii=False),
                    })

    seen_candidates: set[tuple[str, str]] = set()
    for candidate in candidates:
        key = (candidate["sub_id"], candidate["reason"])
        if key in seen_candidates:
            continue
        seen_candidates.add(key)
        async with Session() as session:
            existing = await session.scalar(
                select(RouterAlert).where(
                    RouterAlert.sub_id == candidate["sub_id"],
                    RouterAlert.reason == candidate["reason"],
                    RouterAlert.status.in_(("pending", "confirmed", "warned", "dismissed")),
                )
            )
            if existing:
                continue
            alert = RouterAlert(
                tg_id=candidate["tg_id"],
                email=candidate["email"],
                sub_id=candidate["sub_id"],
                reason=candidate["reason"],
                details=candidate["details"],
                status="pending",
            )
            session.add(alert)
            await session.flush()
            alert_id = alert.id
            await session.commit()

        text = (
            "🚨 <b>Подозрение на роутер</b>\n"
            f"Email: <code>{html.escape(candidate['email'])}</code>\n"
            f"TG ID: <code>{candidate['tg_id'] or 'неизвестен'}</code>\n"
            f"Причина: <b>{html.escape(candidate['reason'])}</b>\n"
            f"Данные: <code>{html.escape(candidate['details'])}</code>\n"
            "Автоблокировка не выполнялась."
        )
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="⚠️ Предупредить", callback_data=f"adm2:router:warn:{alert_id}")
        ], [
            InlineKeyboardButton(text="🚫 Заблокировать", callback_data=f"adm2:router:block:{alert_id}")
        ], [
            InlineKeyboardButton(text="Игнорировать", callback_data=f"adm2:router:dismiss:{alert_id}")
        ]])
        for admin_id in settings.admin_ids:
            try:
                await bot.send_message(admin_id, text, reply_markup=keyboard)
            except Exception:
                log.exception("failed to send router alert to admin tg=%s", admin_id)


async def router_alert_loop() -> None:
    while True:
        try:
            await scan_router_alerts()
        except Exception:
            log.exception("router alert scan failed")
        await asyncio.sleep(settings.router_alert_interval_seconds)


async def on_startup():
    await ensure_db()
    await bot.set_my_commands(USER_COMMANDS, scope=BotCommandScopeAllPrivateChats())
    for admin_id in settings.admin_ids:
        await bot.set_my_commands(ADMIN_COMMANDS, scope=BotCommandScopeChat(chat_id=admin_id))


async def main():
    dp.message.middleware(MenuResetMiddleware())
    await on_startup()
    import uvicorn

    server = uvicorn.Server(
        uvicorn.Config(web, host=settings.http_host, port=settings.http_port, log_level="info")
    )
    polling_task = asyncio.create_task(dp.start_polling(bot))
    http_task = asyncio.create_task(server.serve())
    global reminder_task
    global router_alert_task
    reminder_task = asyncio.create_task(reminder_loop())
    router_alert_task = asyncio.create_task(router_alert_loop())
    tasks = {polling_task, http_task, reminder_task, router_alert_task}
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        reminder_task.cancel()
        router_alert_task.cancel()
        await xui.close()
        await yk.close()
        if heleket is not None:
            await heleket.close()
        if smerch is not None:
            await smerch.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
