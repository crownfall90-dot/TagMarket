"""Чистая доменная логика и общие константы Platformer (без aiogram/HTTP).

Выделена из ``bot.py`` (SRP / TECH-02), чтобы веб-слой (``miniapp.py``),
вебхуки и фоновые задачи использовали единые правила без зависимости от
тяжёлого Telegram-монолита. ``bot.py`` реэкспортирует эти символы для полной
обратной совместимости.
"""
from datetime import date, datetime, time, timedelta, timezone
import os
from urllib.parse import urlsplit

import partner
import trades

TERMINAL_STALE = int(os.getenv("TERMINAL_STALE", 300))
DEFAULT_MULTIPLIER = float(os.getenv("AMPLIFY_MULTIPLIER", 24))


def utcnow() -> datetime:
    """UTC без зоны (совпадает с наивными датами в SQLite)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def day_bounds(d: date) -> tuple[datetime, datetime]:
    return datetime.combine(d, time.min), datetime.combine(d, time.max)


def period(name: str) -> tuple[str, datetime, datetime, str]:
    """(заголовок, с, по, подзаголовок) по часам брокера."""
    today = trades.clock().date()
    if name == "yesterday":
        d = today - timedelta(days=1)
        return "Вчера", *day_bounds(d), trades.with_weekday(d)
    if name == "week":
        a = today - timedelta(days=today.weekday())
        return "Эта неделя", datetime.combine(a, time.min), datetime.combine(today, time.max), \
               f"{a:%d.%m} — {today:%d.%m.%Y}"
    if name == "lastweek":
        a = today - timedelta(days=today.weekday() + 7)
        b = a + timedelta(days=6)
        return "Прошлая неделя", datetime.combine(a, time.min), datetime.combine(b, time.max), \
               f"{a:%d.%m} — {b:%d.%m.%Y}"
    if name == "month":
        a = today.replace(day=1)
        return "Этот месяц", datetime.combine(a, time.min), datetime.combine(today, time.max), \
               f"{a:%d.%m} — {today:%d.%m.%Y}"
    if name == "lastmonth":
        b = today.replace(day=1) - timedelta(days=1)
        a = b.replace(day=1)
        return "Прошлый месяц", datetime.combine(a, time.min), datetime.combine(b, time.max), \
               f"{a:%d.%m} — {b:%d.%m.%Y}"
    if name == "all":
        return "За всё время", datetime(2000, 1, 1), datetime.combine(today, time.max), \
               "вся история счёта"
    return "Сегодня", *day_bounds(today), trades.with_weekday(today)


def _registration_url(value: str, need_query: bool = False) -> bool:
    """Строгая проверка партнёрской ссылки IB Portal."""
    if not value or len(value) > 1024 or not value.isascii() or not value.isprintable():
        return False
    if any(c in value for c in ' "<>\\`{}|^'):
        return False
    parts = urlsplit(value)
    return (parts.scheme == "https" and parts.netloc == "exfusion.ibportal.io"
            and parts.path == "/auth/register" and (bool(parts.query) or not need_query))


def partner_registration_url() -> str:
    """Partner-provided IB Portal referral; never substitute a generic signup URL."""
    value = os.getenv("PARTNER_REGISTRATION_URL", "").strip()
    return value if _registration_url(value) else ""


def partner_link(db, uid) -> str:
    value = (partner.kv_get(db, f"partner_link:{uid}") or "").strip()
    return value if _registration_url(value) else ""


def valid_partner_link(value: str) -> bool:
    return _registration_url((value or "").strip(), need_query=True)


def onboarding_status(db, uid) -> dict:
    return {step: partner.kv_get(db, f"onboard:{uid}:{step}") == "1"
            for step in ("registered", "verified", "broker_account")}


def update_alerts_on(db) -> bool:
    """Слать ли основателю сервисные уведомления о машинах агента."""
    return partner.kv_get(db, "update_alerts") != "0"
