from __future__ import annotations

import json
import re
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from os import getenv
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(override=True)


def env(name: str, default: str | None = None, required: bool = False) -> str:
    value = getenv(name, default)
    if required and (value is None or value == ""):
        raise RuntimeError(f"Environment variable {name} is required")
    return value or ""


def env_int(name: str, default: int = 0) -> int:
    return int(env(name, str(default)))


def env_bool(name: str, default: bool = False) -> bool:
    return env(name, str(default)).lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class L4HealthCheck:
    name: str
    host: str
    port: int
    server_name: str


@dataclass(frozen=True)
class EdgeCheckSsh:
    host: str
    user: str
    key_file: str
    known_hosts_file: str
    timeout_seconds: int

    @property
    def enabled(self) -> bool:
        return bool(self.host)


def load_l4_health_checks() -> list[L4HealthCheck]:
    raw = env("L4_HEALTH_CHECKS_JSON", "[]").strip()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError("L4_HEALTH_CHECKS_JSON must be a JSON array") from exc
    if not isinstance(data, list):
        raise RuntimeError("L4_HEALTH_CHECKS_JSON must be a JSON array")

    checks = []
    for index, item in enumerate(data):
        if not isinstance(item, dict):
            raise RuntimeError(f"L4_HEALTH_CHECKS_JSON entry {index + 1} must be an object")
        name = str(item.get("name") or "").strip()
        host = str(item.get("host") or "").strip()
        server_name = str(item.get("server_name") or host).strip()
        try:
            port = int(item["port"])
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError(f"L4_HEALTH_CHECKS_JSON entry {index + 1} has an invalid port") from exc
        if not name or not host or not server_name or not 1 <= port <= 65535:
            raise RuntimeError(f"L4_HEALTH_CHECKS_JSON entry {index + 1} is incomplete or out of range")
        checks.append(L4HealthCheck(name, host, port, server_name))
    return checks


def load_edge_check_ssh() -> EdgeCheckSsh:
    host = env("EDGE_CHECK_SSH_HOST", "").strip()
    user = env("EDGE_CHECK_SSH_USER", "edge-check").strip()
    key_file = env("EDGE_CHECK_SSH_KEY_FILE", "/run/secrets/edge-check-key").strip()
    known_hosts_file = env(
        "EDGE_CHECK_SSH_KNOWN_HOSTS_FILE",
        "/run/secrets/edge-check-known-hosts",
    ).strip()
    timeout_seconds = env_int("EDGE_CHECK_TIMEOUT_SECONDS", 900)

    if host and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", host):
        raise RuntimeError("EDGE_CHECK_SSH_HOST must be a hostname or IPv4 address")
    if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", user):
        raise RuntimeError("EDGE_CHECK_SSH_USER is invalid")
    if not Path(key_file).is_absolute() or not Path(known_hosts_file).is_absolute():
        raise RuntimeError("Edge-check SSH key and known_hosts paths must be absolute")
    if not 60 <= timeout_seconds <= 900:
        raise RuntimeError("EDGE_CHECK_TIMEOUT_SECONDS must be between 60 and 900")

    return EdgeCheckSsh(host, user, key_file, known_hosts_file, timeout_seconds)


def env_product_days(name: str) -> dict[int, int]:
    result: dict[int, int] = {}
    for entry in env(name, "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        product_id_raw, separator, days_raw = entry.partition(":")
        if not separator or not product_id_raw.isdecimal() or not days_raw.isdecimal():
            raise RuntimeError(f"Environment variable {name} must use product_id:days pairs")
        product_id = int(product_id_raw)
        days = int(days_raw)
        if product_id <= 0 or not 1 <= days <= 365:
            raise RuntimeError(f"Environment variable {name} contains an out-of-range value")
        if product_id in result:
            raise RuntimeError(f"Environment variable {name} contains a duplicate product ID")
        result[product_id] = days
    return result


@dataclass(frozen=True)
class Plan:
    code: str
    title: str
    days: int
    price: Decimal
    traffic_gb: int = 0
    hwid_limit: int = 0
    limit_ip: int = 0
    speed_limit_mbps: int = 0
    stars_price: int = 0
    subscription_type: str = "device"

    @property
    def is_router(self) -> bool:
        return self.subscription_type == "router"


def load_plans() -> list[Plan]:
    raw = env("PLANS_JSON", required=True)
    data = json.loads(raw)
    return [
        Plan(
            code=str(item["code"]),
            title=str(item["title"]),
            days=int(item["days"]),
            price=Decimal(str(item["price"])),
            traffic_gb=int(item.get("traffic_gb", 0)),
            hwid_limit=int(item.get("hwid_limit", 0)),
            limit_ip=int(item.get("limit_ip", 0)),
            stars_price=int(item.get("stars_price", 0)),
        )
        for item in data
    ]


def load_router_plans(device_plans: list[Plan]) -> list[Plan]:
    raw = env("ROUTER_PLANS_JSON", "").strip()
    if not raw:
        return [
            Plan(
                code=f"router-{plan.code}",
                title=f"Роутер · {plan.title}",
                days=plan.days,
                price=(plan.price * Decimal("1.50")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
                traffic_gb=plan.traffic_gb,
                hwid_limit=1,
                limit_ip=1,
                speed_limit_mbps=0,
                stars_price=int((Decimal(plan.stars_price) * Decimal("1.50")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)) if plan.stars_price else 0,
                subscription_type="router",
            )
            for plan in device_plans
        ]

    data = json.loads(raw)
    if not isinstance(data, list):
        raise RuntimeError("ROUTER_PLANS_JSON must be a JSON array")
    plans = []
    for item in data:
        code = str(item["code"])
        if not code.startswith("router-"):
            code = f"router-{code}"
        plans.append(
            Plan(
                code=code,
                title=str(item["title"]),
                days=int(item["days"]),
                price=Decimal(str(item["price"])),
                traffic_gb=int(item.get("traffic_gb", 0)),
                hwid_limit=1,
                limit_ip=1,
                stars_price=int(item.get("stars_price", 0)),
                subscription_type="router",
            )
        )
    return plans


def load_test_plans() -> list[Plan]:
    raw = env("TEST_PLANS_JSON", "[]")
    data = json.loads(raw)
    return [
        Plan(
            code=str(item["code"]),
            title=str(item["title"]),
            days=int(item["days"]),
            price=Decimal("0"),
            traffic_gb=int(item.get("traffic_gb", 10)),
            hwid_limit=int(item.get("hwid_limit", 0)),
        )
        for item in data
    ]


@dataclass(frozen=True)
class Settings:
    bot_token: str
    bot_name: str
    support_chat_id: int  # Оставили, чтобы не ломать старый код поддержки при необходимости
    support_direct_url: str  # Поле для ссылки на Direct
    admin_ids: set[int]
    db_url: str
    public_base_url: str
    yookassa_shop_id: str
    yookassa_secret_key: str
    heleket_merchant_id: str
    heleket_api_key: str
    heleket_test_merchant_id: str
    heleket_test_api_key: str
    heleket_use_test: bool
    heleket_api_url: str
    heleket_webhook_url: str
    heleket_currency: str
    heleket_test_currency: str
    heleket_test_network: str
    payment_pending_timeout_seconds: int
    payment_sbp_enabled: bool
    payment_stars_enabled: bool
    payment_crypto_enabled: bool
    payment_smerch_enabled: bool
    smerch_api_url: str
    smerch_api_key: str
    smerch_webhook_secret: str
    smerch_webhook_url: str
    smerch_payment_method: str
    smerch_currency: str
    digiseller_api_key: str
    digiseller_seller_id: int
    digiseller_enabled: bool
    digiseller_product_days: dict[int, int]
    xui_base_url: str
    xui_api_token: str
    xui_web_base_path: str
    xui_sub_uri: str
    xui_sqlite_path: str
    router_alert_interval_seconds: int
    target_inbound_ids: list[int]
    target_protocols: set[str]
    auto_attach_all_enabled: bool
    l4_health_checks: list[L4HealthCheck]
    edge_check_ssh: EdgeCheckSsh
    plans: list[Plan]
    router_plans: list[Plan]
    test_plans: list[Plan]
    support_welcome: str
    info_text: str
    telegram_proxy_url: str
    http_host: str
    http_port: int


def load_settings() -> Settings:
    ids_raw = env("ADMIN_IDS", "")
    admin_ids = {int(x.strip()) for x in ids_raw.split(",") if x.strip()}
    inbound_raw = env("TARGET_INBOUND_IDS", "")
    target_ids = [int(x.strip()) for x in inbound_raw.split(",") if x.strip()]
    protocols = {
        x.strip().lower()
        for x in env("TARGET_PROTOCOLS", "vless,vmess,trojan,shadowsocks,hysteria,hysteria2,tuic,amneziawg,wireguard").split(",")
        if x.strip()
    }
    plans = load_plans()
    router_plans = load_router_plans(plans)
    plan_codes = [plan.code for plan in [*plans, *router_plans]]
    if len(plan_codes) != len(set(plan_codes)):
        raise RuntimeError("Plan codes must be unique across device and router plans")
    return Settings(
        bot_token=env("BOT_TOKEN", required=True),
        bot_name=env("BOT_NAME", "VPN"),
        support_chat_id=env_int("SUPPORT_CHAT_ID", 0),
        support_direct_url=env("SUPPORT_DIRECT_URL", "https://t.me/XYZvpn?direct"),  # Чтение URL Direct
        admin_ids=admin_ids,
        db_url=env("DATABASE_URL", "sqlite+aiosqlite:///.data.db"),
        public_base_url=env("PUBLIC_BASE_URL", "http://localhost:8080"),
        yookassa_shop_id=env("YOOKASSA_SHOP_ID", required=True),
        yookassa_secret_key=env("YOOKASSA_SECRET_KEY", required=True),
        heleket_merchant_id=env("HELEKET_MERCHANT_ID", ""),
        heleket_api_key=env("HELEKET_API_KEY", ""),
        heleket_test_merchant_id=env("HELEKET_TEST_MERCHANT_ID", ""),
        heleket_test_api_key=env("HELEKET_TEST_API_KEY", ""),
        heleket_use_test=env_bool("HELEKET_USE_TEST", False),
        heleket_api_url=env("HELEKET_API_URL", "https://api.heleket.com").rstrip("/"),
        heleket_webhook_url=env("HELEKET_WEBHOOK_URL", ""),
        heleket_currency=env("HELEKET_CURRENCY", "USD").upper(),
        heleket_test_currency=env("HELEKET_TEST_CURRENCY", "USDT").upper(),
        heleket_test_network=env("HELEKET_TEST_NETWORK", "tron").lower(),
        payment_pending_timeout_seconds=max(300, env_int("PAYMENT_PENDING_TIMEOUT_SECONDS", 3600)),
        payment_sbp_enabled=env_bool("PAYMENT_SBP_ENABLED", True),
        payment_stars_enabled=env_bool("PAYMENT_STARS_ENABLED", True),
        payment_crypto_enabled=env_bool("PAYMENT_HELEKET_ENABLED", True),
        payment_smerch_enabled=env_bool("PAYMENT_SMERCH_ENABLED", True),
        smerch_api_url=env("SMERCH_API_URL", "https://api.smerch.io/api/v1").rstrip("/"),
        smerch_api_key=env("SMERCH_API_KEY", ""),
        smerch_webhook_secret=env("SMERCH_WEBHOOK_SECRET", ""),
        smerch_webhook_url=env("SMERCH_WEBHOOK_URL", ""),
        smerch_payment_method=env("SMERCH_PAYMENT_METHOD", "sbp"),
        smerch_currency=env("SMERCH_CURRENCY", "RUB").upper(),
        digiseller_api_key=env("DIGISELLER_API_KEY", ""),
        digiseller_seller_id=env_int("DIGISELLER_SELLER_ID", 0),
        digiseller_enabled=env_bool("DIGISELLER_ENABLED", True),
        digiseller_product_days=env_product_days("DIGISELLER_PRODUCT_DAYS"),
        xui_base_url=env("XUI_BASE_URL", required=True).rstrip("/"),
        xui_api_token=env("XUI_API_TOKEN", required=True),
        xui_web_base_path=env("XUI_WEB_BASE_PATH", "/"),
        xui_sub_uri=env("XUI_SUB_URI", "").rstrip("/"),
        xui_sqlite_path=env("XUI_SQLITE_PATH", "/data/x-ui.db"),
        router_alert_interval_seconds=max(300, env_int("ROUTER_ALERT_INTERVAL_SECONDS", 900)),
        target_inbound_ids=target_ids,
        target_protocols=protocols,
        auto_attach_all_enabled=env_bool("AUTO_ATTACH_ALL_ENABLED", True),
        l4_health_checks=load_l4_health_checks(),
        edge_check_ssh=load_edge_check_ssh(),
        plans=plans,
        router_plans=router_plans,
        test_plans=load_test_plans(),
        support_welcome=env("SUPPORT_WELCOME", "Опишите вопрос одним сообщением."),
        info_text=env(
            "INFO_TEXT",
            "Оплата доступна через <b>СБП (Систему быстрых платежей)</b> — ключ прилетает в бот автоматически через пару секунд после подтверждения транзакции.\n\n"
            "> <b>Архитектурный резерв</b>: если жесткие блокировки или особенности провайдера погасят VLESS-трафик, инфраструктура <b>XYZvpn</b> бесшовно переведет вас на <b>AmneziaWG 3.1</b> (Jc/Jmin/Jmax обфускация), сохраняя гигабитные скорости на загрузку/отдачу и минимальный пинг до игровых и рабочих серверов.",
        ),
        telegram_proxy_url=env("TELEGRAM_PROXY_URL", ""),
        http_host=env("HTTP_HOST", "0.0.0.0"),
        http_port=env_int("HTTP_PORT", 8080),
    )
