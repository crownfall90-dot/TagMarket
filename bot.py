"""Telegram-бот TagMarkets: уведомления о сделках MT5 и партнёрских событиях,
плюс отчёты по истории за любой период.
"""

import asyncio
import functools
import hashlib
import html
import json
import logging
import logging.handlers
import math
import os
import re
import secrets
import sys
from datetime import date, datetime, time, timedelta, timezone
from urllib.parse import quote, urlsplit

import aiohttp
import lean  # noqa: F401  — до aiogram: схемы типов строятся лениво (−100 МБ)
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (CallbackQuery, CopyTextButton, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message, WebAppInfo, MenuButtonWebApp, FSInputFile)
from dotenv import load_dotenv

import accounts
import ibportal
import partner
import trades
from partner import (fmt_deposit, fmt_lead,  # noqa: F401 — их зовёт webhook_server
                     kv_del, kv_del_exact, kv_get, kv_keys, kv_set, open_db, pick, row_id, unseen)

load_dotenv()
# в фоне (pythonw) консоли нет и вывод в поток падает, поэтому пишем в файл
ROOT = os.path.dirname(os.path.abspath(__file__))
LOGS = os.path.join(ROOT, "logs")
os.makedirs(LOGS, exist_ok=True)

_handlers = [logging.handlers.RotatingFileHandler(
    os.path.join(LOGS, "bot.log"),
    maxBytes=1_000_000, backupCount=2, encoding="utf-8")]
if sys.stdout is not None:
    _handlers.append(logging.StreamHandler())
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                    handlers=_handlers)

def utcnow() -> datetime:
    """UTC без зоны. datetime.utcnow() объявлен устаревшим, а в базе лежат
    наивные значения — с ними и сравниваем, поэтому зону сразу отбрасываем.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _registration_url(value: str, need_query: bool = False) -> bool:
    """Ссылка регистрации IB Portal — и ничего кроме неё.

    Кроме адреса проверяем сами символы: ссылка уходит гостям в Mini App
    (onboarding.registration_url) и в кнопку Telegram. Кавычки, угловые
    скобки, пробелы и управляющие символы в query раньше проходили, и от
    вставки разметки защищало только экранирование на стороне интерфейса.
    """
    if not value or len(value) > 1024 or not value.isascii() or not value.isprintable():
        return False
    if any(c in value for c in ' "<>\\`{}|^'):
        return False
    parts = urlsplit(value)
    return (parts.scheme == "https" and parts.netloc == "exfusion.ibportal.io"
            and parts.path == "/auth/register" and (bool(parts.query) or not need_query))


def partner_registration_url() -> str:
    """Owner-provided IB Portal referral; never substitute a broker's generic signup URL."""
    value = os.getenv("PARTNER_REGISTRATION_URL", "").strip()
    return value if _registration_url(value) else ""


def partner_link(db, uid) -> str:
    value = (kv_get(db, f"partner_link:{uid}") or "").strip()
    return value if _registration_url(value) else ""


def valid_partner_link(value: str) -> bool:
    return _registration_url((value or "").strip(), need_query=True)


def onboarding_status(db, uid) -> dict:
    return {step: kv_get(db, f"onboard:{uid}:{step}") == "1"
            for step in ("registered", "verified", "broker_account")}

log = logging.getLogger("tagbot")

POLL_SECONDS = int(os.getenv("POLL_SECONDS", 120))      # партнёрский API
MT5_POLL_SECONDS = int(os.getenv("MT5_POLL_SECONDS", 5))
# сколько неудачных кругов подряд терпим, прежде чем сказать о потере связи
MT5_ALERT_AFTER = int(os.getenv("MT5_ALERT_AFTER", 40))
# агент синхронизирует раз в 15 сек; молчит дольше 5 минут — терминал/ПК недоступен
TERMINAL_STALE = int(os.getenv("TERMINAL_STALE", 300))
# то же самое, но для отслеживания «сколько агентских машин живо» — короче,
# чем TERMINAL_STALE: это не тревога о простое торговли (тем занят failover
# внутри agent.py), а просто информационная сводка на смену состояния.
#
# С запасом поверх requests-таймаута в самом агенте (60с на HTTP-запрос,
# см. push()/fetch_accounts() в agent.py) — иначе одна медленная, но
# завершившаяся успехом попытка связи (короткая заминка в сети клиента)
# целиком съедает весь порог, и вотчдог видит «офлайн», хотя агент всё это
# время просто ждал ответа. Живой пример: read timeout=60 в логе агента,
# следующий круг прошёл нормально — а бот успел отправить и «все офлайн»,
# и «включена» в течение той же минуты
MACHINE_STALE = int(os.getenv("MACHINE_STALE", 150))
MACHINES_CHECK_SECONDS = int(os.getenv("MACHINES_CHECK_SECONDS", 30))
INVITE_STALE_DAYS = int(os.getenv("INVITE_STALE_DAYS", 2))
LOOKBACK_DAYS = int(os.getenv("LOOKBACK_DAYS", 3))
# сколько минут молчания Telegram терпим, прежде чем перезапуститься
TELEGRAM_DEAD_MIN = int(os.getenv("TELEGRAM_DEAD_MIN", 5))
DIGEST_HOUR = int(os.getenv("DIGEST_HOUR", 10))     # час ежедневной сводки
BACKUP_HOUR = int(os.getenv("BACKUP_HOUR", 4))      # час ежедневной резервной копии баз
# Основатель: его бот отключить не даст никому, включая его самого. Без явной
# настройки берём первый id из ALLOWED_USERS — он и заводил бота
FOUNDER = (os.getenv("FOUNDER_ID")
           or next(iter([x.strip() for x in os.getenv("ALLOWED_USERS", "").split(",")
                         if x.strip()]), ""))
DB = os.getenv("STATE_DB", os.path.join("data", "state.db"))
TG_LIMIT = 4000



# db для ротации истории (_prune_history) — тот же объект, что main() держит
# в локальной db и передаёт замыканиям хендлеров. send() определена на уровне
# модуля и замыканием не достаёт до него, а протаскивать db как параметр
# через все 32 вызова send() ради этого не стоило — модульная переменная,
# как _current в trades.py, дешевле и не меняет ни один вызывающий код
_bot_db = None

# Фоновые задачи держим здесь, пока они идут: цикл событий хранит на задачу
# лишь слабую ссылку, и без своей её может собрать сборщик мусора на середине
_tasks: set = set()


def _background(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


NOTIFY_HISTORY_LIMIT = int(os.getenv("NOTIFY_HISTORY_LIMIT", 30))
CLIPPED = "\n<i>…сообщение обрезано</i>"


def clip(text: str, limit: int = TG_LIMIT) -> str:
    """Обрезать сообщение под лимит Telegram, не разрывая разметку.

    Срез посреди тега, сущности (&amp;) или без закрывающего </blockquote>
    Telegram отвергает целиком («can't parse entities»), и отчёт приходил
    сырым текстом с тегами. Режем по концу строки и закрываем открытые теги.
    """
    if len(text) <= limit:
        return text
    room = limit - len(CLIPPED) - 64         # запас на закрывающие теги
    cut = text.rfind("\n", 0, room)
    body = text[:cut if cut > 0 else room]
    # не оставляем обрывок тега или сущности в конце
    if body.rfind("<") > body.rfind(">"):
        body = body[:body.rfind("<")]
    if body.rfind("&") > body.rfind(";"):
        body = body[:body.rfind("&")]
    opened = []
    for closing, tag in re.findall(r"<(/?)([a-z]+)[^>]*>", body):
        if not closing:
            opened.append(tag)
        elif tag in opened:
            while opened.pop() != tag:
                pass
    return body + "".join(f"</{tag}>" for tag in reversed(opened)) + CLIPPED


async def send(bot: Bot, chat_id, text: str, markup=None, track: bool = True):
    """Шлёт сообщение. track=False — не считать его частью ротации истории
    (дашборд остаётся всегда: это экран, к которому возвращаются, а не
    уведомление, которое становится неактуальным).

    Без своей клавиатуры сообщение уходит с кнопкой дашборда: из любого
    уведомления нужен один клик к общей картине, иначе человек ищет его
    руками где-то выше по чату.
    """
    markup = None if markup is NO_BUTTONS else (markup or DASHBOARD_BTN)
    text = clip(text)
    try:
        msg = await bot.send_message(chat_id, text, reply_markup=markup)
    except TelegramBadRequest as e:
        # чужой текст (ошибка библиотеки, имя счёта) мог принести ломаную разметку —
        # сообщение важнее оформления
        log.error("Telegram отверг разметку (%s), шлю как есть: %r", e, text[:200])
        msg = await bot.send_message(chat_id, html.escape(text), parse_mode=None, reply_markup=markup)
    if track and _bot_db is not None:
        await _prune_history(bot, chat_id, msg.message_id)
    return msg


async def _prune_history(bot: Bot, chat_id, message_id: int) -> None:
    """Держит в чате только последние NOTIFY_HISTORY_LIMIT уведомлений —
    старые молча удаляются, чтобы история не копилась годами."""
    key = f"msg_hist:{chat_id}"
    try:
        ids = json.loads(kv_get(_bot_db, key) or "[]")
    except (ValueError, TypeError):
        ids = []
    ids.append(message_id)
    overflow, ids = ids[:-NOTIFY_HISTORY_LIMIT], ids[-NOTIFY_HISTORY_LIMIT:]
    kv_set(_bot_db, key, json.dumps(ids))
    for old_id in overflow:
        try:
            await bot.delete_message(chat_id, old_id)
        except Exception:
            pass    # сообщение уже удалили руками или боту не хватает прав — не критично


# ── периоды и клавиатуры ──────────────────────────────────────────────────

PERIODS = [("yesterday", "Вчера"), ("week", "Эта неделя"),
           ("lastweek", "Прошлая неделя"), ("month", "Этот месяц"), ("all", "Всё время")]
# в новой навигации «Сегодня» — такой же period, как остальные
PERIODS_FULL = [("today", "Сегодня")] + PERIODS


def day_bounds(d: date) -> tuple[datetime, datetime]:
    return datetime.combine(d, time.min), datetime.combine(d, time.max)


def period(name: str) -> tuple[str, datetime, datetime, str]:
    """(заголовок, с, по, подзаголовок)"""
    today = trades.clock().date()
    if name == "yesterday":
        d = today - timedelta(days=1)
        return "Вчера", *day_bounds(d), trades.with_weekday(d)
    if name == "week":
        a = today - timedelta(days=today.weekday())      # понедельник текущей недели
        return "Эта неделя", datetime.combine(a, time.min), datetime.combine(today, time.max), \
               f"{a:%d.%m} — {today:%d.%m.%Y}"
    if name == "lastweek":
        a = today - timedelta(days=today.weekday() + 7)  # понедельник прошлой недели
        b = a + timedelta(days=6)                        # полный календарный интервал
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


ALL = "*"      # псевдо-счёт «все вместе»

# Уведомления приходят пачками, и полная клавиатура периодов в каждом только
# засоряет чат: из уведомления нужен один переход — к общей картине.
DASHBOARD_BTN = InlineKeyboardMarkup(inline_keyboard=[
    [InlineKeyboardButton(text="📊 Дашборд", callback_data="dash")]])


def trade_notification_buttons() -> InlineKeyboardMarkup:
    """Open the account view first, with the familiar dashboard underneath."""
    url = os.getenv("MINI_APP_URL", "").strip()
    if not url.startswith("https://"):
        return DASHBOARD_BTN
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✦ Мини-приложение", web_app=WebAppInfo(url=url))],
        [InlineKeyboardButton(text="📊 Дашборд", callback_data="dash")],
    ])

# send() без клавиатуры сам подставляет кнопку дашборда — это способ сказать
# «кнопок не надо» там, где она была бы мёртвой: человеку, которого только
# что отключили, дашборд уже не откроется
NO_BUTTONS = object()

MONTHS = trades.MONTHS      # словарь один на бот и отчёты


def menu(active: str = "today", who: str = None, owner=None) -> InlineKeyboardMarkup:
    """Клавиатура отчёта: счета текущего кабинета, периоды, действия."""
    def label(key, text, cur):
        return f"◉ {text}" if key == cur else f"○ {text}"

    rows = []
    accs = accounts.load(owner)
    groups = accounts.cabinets(owner)

    # счета показываем в пределах кабинета выбранного счёта — иначе они
    # перемешиваются и непонятно, из какого кабинета какой
    current = next((a for a in accs if a["name"] == who), accs[0] if accs else None)
    same_cabinet = accs
    if current and len(groups) > 1:
        key = current.get("cabinet") or accounts.NO_CABINET
        same_cabinet = [a for a in accs if (a.get("cabinet") or accounts.NO_CABINET) == key]

    if len(same_cabinet) > 1:
        who = who or same_cabinet[0]["name"]
        chips = [InlineKeyboardButton(text=label(a["name"], a["name"], who),
                                      callback_data=f"rep:{active}:{a['name']}")
                 for a in same_cabinet]
        rows += [chips[i:i + 2] for i in range(0, len(chips), 2)]
        rows.append([InlineKeyboardButton(text=label(ALL, "Все счета кабинета", who),
                                          callback_data=f"rep:{active}:{ALL}")])

    suffix = f":{who}" if who else ""
    buttons = [InlineKeyboardButton(text=label(k, t, active), callback_data=f"rep:{k}{suffix}")
               for k, t in PERIODS]
    rows += [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    if active != "today":
        rows.append([InlineKeyboardButton(text="↩︎ Сегодня", callback_data=f"rep:today{suffix}")])

    if current:
        wb = wallet_reset_button(current)
        if wb:
            rows.append([wb])
    rows.append([InlineKeyboardButton(text="↩︎ Назад", callback_data="dash"),
                 InlineKeyboardButton(text="⚙︎ Настройки", callback_data="cfg")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def month_growth(login: int, rows: list[dict]) -> float:
    """Доходность месяца перед его свёрткой — сделки после неё удаляются.

    Считаем на месте: восстановить процент по одним суммам уже нельзя, а без
    него история за прошлые месяцы врёт при пополнениях.
    """
    acc = next((a for a in accounts.load() if int(a["login"]) == int(login)), None)
    if not acc:
        return None
    trades.use(acc)
    # из базы время приходит строкой, а расчёт сравнивает даты — приводим тип
    rows = [{**r, "time": datetime.fromisoformat(r["time"])
             if isinstance(r["time"], str) else r["time"]} for r in rows]
    # движения капитала берём из базы целиком: сворачиваемый месяц ещё не удалён
    # и уже входит сюда — складывать его со своими же строками нельзя, переводы
    # посчитались бы дважды и капитал восстановился бы неверно
    flows = trades.fetch(datetime(2000, 1, 1), trades.clock() + timedelta(days=1))
    return trades.TradeReturns(rows, flows).period(rows)


def account_totals(acc: dict) -> dict | None:
    """Сейчас на счёте / заработано / ROI. None, если данных по счёту нет."""
    if not connect(acc):
        return None
    my = trades.capital()       # реальные деньги, не торговый баланс ×плечо
    rows = trades.fetch(datetime(2000, 1, 1), trades.clock())
    # плюс свёрнутые месяцы: их сделки из базы удалены, остались только суммы
    earned = trades.net_of_fee(trades.mine(
        trades.summary(rows)["total"] + trades.archived_before_now()[0]))

    # текущий месяц отдельно — это то, что интереснее всего смотреть каждый день
    month_start = trades.clock().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    month_rows = [r for r in rows if r["time"] >= month_start]
    m = trades.summary(month_rows)
    month_net = trades.net_of_fee(trades.mine(m["total"]))
    today_start = trades.clock().replace(hour=0, minute=0, second=0, microsecond=0)
    today_rows = [r for r in month_rows if r["time"] >= today_start]
    today_net = trades.net_of_fee(trades.mine(trades.summary(today_rows)["total"]))

    # проценты — той же мерой, что в отчётах: доходность каждой сделки к капиталу
    # на её момент. Простое «профит ÷ капитал» занижало счёт с пополнением до
    # +2.1% там, где соседние счета с той же стратегией дают +7.1%
    by_day: dict = {}
    all_by_day: dict = {}
    for day_row in rows:
        if day_row["is_closing"]:
            all_by_day.setdefault(day_row["time"].date(), 0.0)
            all_by_day[day_row["time"].date()] += day_row["net"]
    for row in month_rows:
        if row["is_closing"]:
            by_day.setdefault(row["time"].date(), 0.0)
            by_day[row["time"].date()] += row["net"]
    # Keep the account's latest actual trading day so Mini App can select one
    # shared portfolio date (today, otherwise the most recent day with trades).
    last_trade_day = max(all_by_day, default=None)

    returns = trades.TradeReturns(rows, current=my, acc=acc)
    kept = trades.retained()
    # отдельного профита больше нет: результат сделок сразу в балансе, вывод его уменьшает
    return {"now": my + kept, "capital": my, "pnl": earned, "kept": kept,
            "days": [trades.net_of_fee(trades.mine(by_day[d])) for d in sorted(by_day)],
            "month_pct": returns.period(month_rows), "today_pct": returns.period(today_rows),
            "roi": returns.period(rows, (m for m in trades.monthly(1000) if not m.get("_live"))),
            "month_net": month_net, "today_net": today_net, "month_trades": m["count"],
            "last_trade_day": last_trade_day.isoformat() if last_trade_day else None,
            "last_trade_net": (trades.net_of_fee(trades.mine(all_by_day[last_trade_day]))
                               if last_trade_day else None),
            "cur": trades.currency()}


def term_state(acc: dict, today: date = None, stats: bool = True) -> dict | None:
    """Срок действия счёта TagMarket: статус и, когда срок вышел, итоги «было / стало / доход».

    active    — срок идёт;
    ended     — срок вышел, стоит «продолжить»: вклад остаётся, доход идёт дальше;
    annulled  — срок вышел без «продолжить»: контракт аннулирован, счёт уходит в архив.
    Последний день срока входит в срок. Без term_end срока нет (None).
    """
    end = acc.get("term_end")
    if not end:
        return None
    try:
        end_day = date.fromisoformat(end)
    except ValueError:
        return None
    today = today or trades.clock().date()
    keep = bool(acc.get("term_continue"))
    ended = today > end_day
    out = {"start": acc.get("term_start"), "end": end, "continue": keep,
           "status": ("ended" if keep else "annulled") if ended else "active",
           "days_left": max(0, (end_day - today).days), "stats": None}
    if ended and stats:
        out["stats"] = term_stats(acc, end_day)
    return out


def term_stats(acc: dict, end_day: date) -> dict | None:
    """Итоги срока: капитал на начало, доход за срок (чистыми), капитал на конец и итог.

    Начало — term_start, а без него первая сделка счёта. Доход — результат закрытых сделок
    за срок после доли брокера; пополнения и выводы в доход не входят."""
    if not connect(acc):
        return None
    rows = trades.fetch(datetime(2000, 1, 1), trades.clock())
    current = trades.capital()
    first = min((r["time"] for r in rows), default=None)
    try:
        start_day = date.fromisoformat(acc["term_start"]) if acc.get("term_start") else (first.date() if first else end_day)
    except ValueError:
        start_day = first.date() if first else end_day
    start_dt, end_dt = datetime.combine(start_day, time.min), datetime.combine(end_day, time.max)
    was = trades.capital_at(start_dt, rows, current)
    capital_end = trades.capital_at(end_dt, rows, current)
    in_term = [r for r in rows if start_dt <= r["time"] <= end_dt]
    income = trades.net_of_fee(trades.mine(trades.summary(in_term)["total"]))
    return {"start": start_day.isoformat(), "end": end_day.isoformat(), "days": (end_day - start_day).days,
            "was": was, "income": income, "capital_end": capital_end, "total": capital_end + income,
            "pct": trades.TradeReturns(in_term, rows, current, acc).period(in_term),
            "cur": trades.currency()}


def dashboard(owner) -> tuple[str, InlineKeyboardMarkup]:
    """Стартовый экран: по каждому кабинету — вложено, PnL и ROI."""
    groups = accounts.cabinets(owner)
    mini_url = os.getenv("MINI_APP_URL", "").strip()
    app_rows = ([[InlineKeyboardButton(text="✦ Открыть мини-приложение",
                                       web_app=WebAppInfo(url=mini_url))]]
                if mini_url.startswith("https://") else [])
    if not groups:
        rows = app_rows + [[InlineKeyboardButton(text="＋ Добавить счёт", callback_data="add")]]
        return NO_ACCOUNTS, InlineKeyboardMarkup(inline_keyboard=rows)

    blocks, rows = [], app_rows
    grand_now = grand_pnl = grand_month = 0.0
    grand_weighted = grand_weighted_roi = 0.0
    grand_missing = set()
    cur = "USD"
    for cab, info in sorted(groups.items()):
        now = pnl = month = 0.0
        month_trades = dead = 0
        weighted = weighted_roi = 0.0   # проценты кабинета — средние по счетам
        days: list = []
        missing = set()
        for acc in info["accounts"]:
            t = account_totals(acc)
            if not t:
                dead += 1
                continue
            now += t["now"]
            pnl += t["pnl"]
            month += t["month_net"]
            month_trades += t["month_trades"]
            for key in ("month_pct", "roi"):
                if t[key] is None and t["now"]:
                    missing.add(key)
            weighted += (t["month_pct"] or 0) * t["now"]
            weighted_roi += (t["roi"] or 0) * t["now"]
            # дни складываем поштучно: у счетов кабинета сделки в одни и те же дни
            for i, v in enumerate(t["days"]):
                if i < len(days):
                    days[i] += v
                else:
                    days.append(v)
            cur = t["cur"] or cur
        grand_now += now
        grand_pnl += pnl
        grand_month += month
        grand_weighted += weighted
        grand_weighted_roi += weighted_roi
        grand_missing.update(missing)
        roi = weighted_roi / now if now and "roi" not in missing else None
        # складывать профит и делить на общий капитал нельзя: у счетов разный
        # размер, и крупный счёт заглушал бы процент мелкого. Берём средний по
        # счетам процент, взвешенный их капиталом
        month_pct = weighted / now if now and "month_pct" not in missing else None

        who = info["holder"] or (cab if cab != accounts.NO_CABINET else "Без кабинета")
        n = len(info["accounts"])
        note = f"\n<i>{dead} из {n} без связи с терминалом</i>" if dead else ""
        # не <pre>: моноширинный шрифт телефона кириллицу не держит и числа в
        # таблице разъезжаются. Цитата group'ирует блок полосой слева, оставаясь
        # обычным текстом — ровно на любом экране
        # мини-график месяца: форма видна раньше, чем прочитаны цифры
        shape = trades.spark(days)
        line = f"<code>{shape}</code>  " if shape else ""
        mark = "▲" if month >= 0 else "▼"
        blocks.append(
            f"👤 <b>{html.escape(who)}</b>\n"
            # баланс: капитал вместе с результатом сделок, которые ещё не вывели
            f"<blockquote>💎 <b>{trades.amount(now, cur, whole=True)}</b> <i>баланс</i>\n"
            f"{mark} {MONTHS[trades.clock().month].lower()} <b>{trades.amount(month, cur, signed=True)}</b>"
            f" · <i>{trades.pct(month_pct)}</i>\n"
            f"◆ всего <b>{trades.amount(pnl, cur, signed=True)}</b> · <i>{trades.pct(roi)}</i>\n"
            f"{line}<i>{n} {trades.plural(n, 'счёт', 'счёта', 'счетов')} · "
            f"{month_trades} {trades.plural(month_trades, 'сделка', 'сделки', 'сделок')}"
            f"</i></blockquote>{note}")
        rows.append([InlineKeyboardButton(text=f"👤 {who[:28]}",
                                          callback_data=f"cab:{cab}:today")])

    now_month = MONTHS[trades.clock().month]
    head = f"📊 <b>Мой кабинет</b> · <i>{now_month} {trades.clock():%Y}</i>"
    if len(groups) > 1:
        total_roi = grand_weighted_roi / grand_now if grand_now and "roi" not in grand_missing else None
        month_pct = grand_weighted / grand_now if grand_now and "month_pct" not in grand_missing else None
        mark = "▲" if grand_month >= 0 else "▼"
        head += (f"\n<blockquote>💎 <b>{trades.amount(grand_now, cur, whole=True)}</b> <i>баланс</i>\n"
                 f"{mark} {now_month.lower()} <b>{trades.amount(grand_month, cur, signed=True)}</b>"
                 f" · <i>{trades.pct(month_pct)}</i>\n"
                 f"◆ всего <b>{trades.amount(grand_pnl, cur, signed=True)}</b>"
                 f" · <i>{trades.pct(total_roi)}</i></blockquote>")

    rows.append([InlineKeyboardButton(text="＋ Счёт", callback_data="add"),
                 InlineKeyboardButton(text="⚙︎ Настройки", callback_data="cfg")])
    text = f"{head}\n{trades.THIN}\n" + "\n\n".join(blocks) + "\n\n<i>Выбери аккаунт ниже.</i>"
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def period_row(prefix: str, active: str) -> list[list[InlineKeyboardButton]]:
    """Ряды кнопок периодов для кабинета или счёта."""
    buttons = [InlineKeyboardButton(text=("◉ " if k == active else "") + t,
                                    callback_data=f"{prefix}:{k}") for k, t in PERIODS_FULL]
    return [buttons[i:i + 2] for i in range(0, len(buttons), 2)]


def cabinet_view(owner, cabinet: str, period_name: str) -> tuple[str, InlineKeyboardMarkup]:
    """Кабинет: сводка по всем его счетам + переход к конкретному."""
    accs = accounts.in_cabinet(owner, cabinet)
    if not accs:
        return dashboard(owner)

    # заголовок владельца печатает build_all — второй раз его не повторяем
    text = build_all(period_name, owner, cabinet)

    rows = [[InlineKeyboardButton(text=f"▸ {short_name(a, cabinet)}",
                                  callback_data=f"acc:{a['login']}:{period_name}")]
            for a in accs]
    rows += period_row(f"cab:{cabinet}", period_name)
    rows.append([InlineKeyboardButton(text="↩︎ Назад", callback_data="dash"),
                 InlineKeyboardButton(text="⚙︎ Настройки", callback_data="cfg")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def account_view(owner, login: int, period_name: str) -> tuple[str, InlineKeyboardMarkup]:
    """Конкретный счёт за выбранный период."""
    acc = next((a for a in accounts.load(owner) if int(a["login"]) == int(login)), None)
    if not acc:
        return dashboard(owner)

    if not connect(acc):
        text = no_mt5(acc)
    else:
        title, since, until, subtitle = period(period_name)
        cur = trades.currency()
        text = (account_head(acc, cur) + "\n\n" +
                trades.fmt_report(title, trades.fetch(since, until), cur, subtitle, since,
                                  with_deals=True, until=until))

    rows = period_row(f"acc:{login}", period_name)
    back = accounts.NO_CABINET if not acc.get("cabinet") else acc["cabinet"]
    rows.append([InlineKeyboardButton(text="↩︎ Назад",
                                      callback_data=f"cab:{back}:{period_name}"),
                 InlineKeyboardButton(text="⚙︎ Настройки", callback_data="cfg")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


# ── настройки ─────────────────────────────────────────────────────────────

def bell(acc: dict) -> str:
    return "🔕" if accounts.silent(acc) else "🔔"


def group_bell(accs: list[dict]) -> str:
    """Колокольчик аккаунта: 🔔 говорят все, 🔕 молчат все, 🔔̶ часть молчит."""
    quiet = sum(accounts.silent(a) for a in accs)
    if not quiet:
        return "🔔"
    return "🔕" if quiet == len(accs) else "🔔🔕"


def update_alerts_on(db) -> bool:
    """Слать ли основателю сообщения о статусе агентских машин: обновление
    кода, включение/выключение/переключение опроса терминала. Одна
    настройка на всё — раньше это были две разные ручки (одна для
    machines_watchdog, всегда включённая без возможности выключить, и
    отдельная update_alerts только для факта обновления кода); слились в
    одну, потому что это об одном и том же — «что происходит с агентом» —
    и только основателю. Остальным пользователям бота это не показывается
    и не касается: они не управляют агентскими машинами.
    """
    return kv_get(db, "update_alerts") != "0"


def settings_menu(owner, db=None) -> tuple[str, InlineKeyboardMarkup]:
    accs = accounts.load(owner)
    if not accs:
        return NO_ACCOUNTS, menu("today", owner=owner)
    # показываем аккаунты, а не счета: у одного человека их несколько, и списком
    # вперемешку экран разрастается. Счета — внутри аккаунта
    rows = []
    for cab, info in sorted(accounts.cabinets(owner).items()):
        rows.append([InlineKeyboardButton(
            text=f"{group_bell(info['accounts'])}  {accounts.label(cab, owner)[:26]}",
            callback_data=f"cfg:cab:{cab}")])

    rows.append([InlineKeyboardButton(text="＋ Счёт", callback_data="add"),
                 InlineKeyboardButton(text="👥 Гости", callback_data="cfg:guests")])
    rows.append([InlineKeyboardButton(text="🔗 Пригласить", callback_data="cfg:inv"),
                 InlineKeyboardButton(text="📋 Мои ссылки", callback_data="cfg:invites")])
    rows.append([InlineKeyboardButton(text="🌐 Моя партнёрская ссылка", callback_data="cfg:partner")])
    if is_founder(owner) and db is not None:
        upd_on = update_alerts_on(db)
        rows.append([InlineKeyboardButton(
            text=("🔄 Статус агента: сообщать" if upd_on else "🔄 Статус агента: молчать"),
            callback_data="cfg:update_alerts")])
        rows.append([InlineKeyboardButton(text="📢 Сообщение пользователям",
                                          callback_data="cfg:bcast")])
    rows.append([InlineKeyboardButton(text="↩︎ Назад", callback_data="dash")])
    text = ("⚙︎ <b>Настройки</b>\n" + trades.THIN +
            "\nВыбери аккаунт — внутри его счета.\n"
            "<i>🔔 уведомления идут · 🔕 выключены · 🔔🔕 часть счетов молчит</i>")
    if not is_founder(owner):
        text += "\n\n<i>/stop — отключить бота и стереть свои данные.</i>"
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def cabinet_settings(owner, cabinet: str, db=None) -> tuple[str, InlineKeyboardMarkup]:
    """Счета одного аккаунта: видно, какой молчит, и можно зайти в каждый."""
    accs = accounts.in_cabinet(owner, cabinet)
    if not accs:
        return settings_menu(owner, db)
    rows = [[InlineKeyboardButton(text=f"{bell(a)}  {short_name(a, cabinet)}",
                                  callback_data=f"cfg:acc:{a['name']}")] for a in accs]
    rows.append([InlineKeyboardButton(text="↩︎ Назад", callback_data="cfg")])
    quiet = sum(accounts.silent(a) for a in accs)
    note = (f"Молчат <b>{quiet}</b> из {len(accs)}." if quiet
            else "Уведомления идут по всем счетам.")
    return (f"⚙︎ <b>{html.escape(accounts.label(cabinet, owner))}</b>\n{trades.THIN}\n"
            f"{note}\nВыбери счёт — уведомления, переименование, удаление.",
            InlineKeyboardMarkup(inline_keyboard=rows))


def is_founder(uid) -> bool:
    return bool(FOUNDER) and str(uid) == str(FOUNDER)




def wipe_user(db, uid) -> dict:
    """Стереть все следы пользователя. Возвращает, что удалено.

    Порядок важен: сначала закрываем вход (флаг «ушёл» и отзыв своих ссылок),
    и только потом чистим данные — иначе между удалением и запретом человек
    успел бы зайти снова и остаться с половиной стёртых настроек.
    """
    kv_set(db, f"left:{uid}", "1")          # перекрывает даже список в .env
    kv_del_exact(db, f"guest:{uid}")
    try:                                    # приложение для Android и ключи синхронизации больше не впустят
        import devices
        devices.setup(db)
        devices.revoke(db, uid)
        with db:
            db.execute("DELETE FROM app_pairing WHERE owner_id=?", (str(uid),))
    except Exception:
        log.exception("не отозвал устройства пользователя")
    try:
        import activity
        activity.setup(db)
        activity.revoke_token(db, uid)
    except Exception:
        log.exception("не отозвал ключ синхронизации пользователя")

    killed = 0
    for token, inv in invite_list(db, uid):
        inv["revoked"] = True               # его ссылки больше никого не впустят
        invite_save(db, token, inv)
        killed += 1

    removed = accounts.purge(uid)
    for pattern in (f"mt5_last_ticket:{uid}:%", f"mt5_fails:{uid}:%"):
        kv_del(db, pattern)
    # точные ключи — без LIKE: «_» в нём означает любой символ
    for key in (f"term_down:{uid}", f"restart_asked:{uid}",
                f"guest_name:{uid}", f"guest_by:{uid}", f"guest_since:{uid}"):
        kv_del_exact(db, key)
    log.info("пользователь %s отключился: счетов %d, ссылок отозвано %d",
             uid, removed, killed)
    return {"accounts": removed, "invites": killed}


def revoke_guest(db, inviter, guest) -> int:
    """Sever this invitation without deleting accounts the guest added personally."""
    if str(kv_get(db, f"guest_by:{guest}")) != str(inviter):
        raise ValueError("пользователь не приглашён вами")
    # inferred-копия блокирует отзыв, только пока у неё есть с чем спутать
    # происхождение — тот же логин ещё жив у самого пригласившего. Если
    # владелец уже удалил счёт, копия — осиротевший мусор без риска отдать
    # чужие данные, и ждать ручной сверки для неё незачем.
    # Демо не в счёт: это общий публичный счёт, его копия есть у каждого
    # гостя и приватных данных в ней нет — спорить о происхождении нечего,
    # а иначе гость с одной лишь демо-копией не отзывался вообще никогда.
    mine_logins = {int(a["login"]) for a in accounts.load(inviter)}
    if any(a.get("shared_by") == str(inviter) and a.get("shared_origin") == "inferred"
           and int(a["login"]) in mine_logins
           for a in accounts.load(guest)):
        raise ValueError("старые копии счетов требуют проверки владельцем сервиса")
    removed = accounts.unshare(inviter, guest)
    kv_del_exact(db, f"guest_by:{guest}")
    kv_del_exact(db, f"guest_since:{guest}")
    log.info("приглашение %s -> %s отозвано: общих счетов %d", inviter, guest, removed)
    return removed


def invite_menu(owner, picked: list[str]) -> tuple[str, InlineKeyboardMarkup]:
    """Выбор счетов, которые получит перешедший по ссылке."""
    rows = [[InlineKeyboardButton(
        text=f"{'☑️' if int(a['login']) in picked else '⬜'} {a['name']}",
        callback_data=f"cfg:invpick:{a['login']}")] for a in accounts.load(owner)
            if not a.get("shared_by")]
    rows.append([InlineKeyboardButton(text="🔗 Создать ссылку", callback_data="cfg:invmake")])
    rows.append([InlineKeyboardButton(text="◀️ Отмена", callback_data="cfg")])
    text = ("<b>🔗 Приглашение по ссылке</b>\n" + trades.THIN +
            "\nОдноразовая ссылка на одного человека: кто перейдёт первым, "
            "тот и получит доступ.\n"
            "Отметь счета, которые он увидит, — или создай ссылку без них, "
            "тогда человек просто заведёт свои.\n\n"
            "<i>Счета копируются: у тебя они остаются.</i>")
    text += (f"\n\nВыбрано:\n<b>{html.escape(describe(picked, owner))}</b>" if picked
             else "\n\n<i>Пока без счетов — только доступ к боту.</i>")
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def invite_new(db, owner, logins: list, max_uses: int = 1) -> str:
    """Создать приглашение. По умолчанию одноразовое — на одного человека.

    Ссылка сгорает сразу после входа: перешли её дальше или подсмотри в чате —
    второй раз она уже никого не впустит.
    """
    token = secrets.token_urlsafe(9)
    kv_set(db, f"invite:{token}", json.dumps({
        "owner": owner, "logins": [int(x) for x in logins],
        "uses": 0, "max_uses": max_uses,
        "revoked": False, "created": trades.clock().isoformat()}))
    return token


PERSONAL_USES = 10 ** 9


def invite_personal(db, owner, renew: bool = False) -> str:
    """Постоянная ссылка-приглашение владельца — одна на человека.

    Она не сгорает после входа и не привязана к счетам: гость сначала попадает
    в бота, а счета ему открывают отдельно из карточки гостя. renew=True
    выпускает новую и гасит прежнюю — если старая попала не в те руки.
    """
    key = f"invite_personal:{owner}"
    token = kv_get(db, key)
    old = invite_get(db, token) if token else None
    if old and not renew:
        return token
    if old:
        old["revoked"] = True
        invite_save(db, token, old)
    token = secrets.token_urlsafe(9)
    kv_set(db, f"invite:{token}", json.dumps({
        "owner": owner, "logins": [], "uses": 0, "max_uses": PERSONAL_USES,
        "personal": True, "revoked": False, "created": trades.clock().isoformat()}))
    kv_set(db, key, token)
    return token


def invite_get(db, token: str, active_only: bool = True) -> dict | None:
    """Приглашение по токену. Отозванное считается несуществующим."""
    if not token or "/" in token or len(token) > 64:    # мусор в кv не ищем
        return None
    raw = kv_get(db, f"invite:{token}")
    try:
        inv = json.loads(raw) if raw else None
    except ValueError:
        log.warning("битое приглашение в базе: %s", token)
        return None
    if inv and active_only and inv.get("revoked"):
        return None
    return inv


def invite_save(db, token: str, inv: dict) -> None:
    kv_set(db, f"invite:{token}", json.dumps(inv))


def invite_check(db, uid, token: str, allowed: set) -> tuple[str, dict | None]:
    """Что делать с переходом по ссылке — решение отдельно от отправки сообщений.

    Возвращает ('bad'|'own'|'known'|'burned'|'ok', запись). Вынесено из
    обработчика, чтобы это можно было проверять тестом: именно здесь решается,
    кого пускать и когда ссылка сгорает.
    """
    inv = invite_get(db, token, active_only=False)
    if not inv:
        return "bad", None
    if str(uid) == str(inv["owner"]):
        return "own", inv
    # ушедший регистрируется заново, поэтому «уже зарегистрирован» — только
    # про действующего пользователя
    if kv_get(db, f"left:{uid}") != "1" and (
            str(uid) in allowed or kv_get(db, f"guest:{uid}") == "1"):
        return "known", inv
    if inv.get("revoked"):
        return "burned", inv
    return "ok", inv


def invite_list(db, owner) -> list[tuple[str, dict]]:
    """Действующие ссылки владельца, новые сверху."""
    out = []
    for key in kv_keys(db, "invite:%"):
        token = key.split(":", 1)[1]
        inv = invite_get(db, token)
        if inv and str(inv["owner"]) == str(owner):
            out.append((token, inv))
    return sorted(out, key=lambda kv: kv[1].get("created", ""), reverse=True)


def invite_link(username: str, token: str) -> str:
    return f"https://t.me/{username}?start={token}"


def onboarding_message(db, uid) -> str:
    """Приветствие Platformer: что внутри, без обязательных шагов и регистраций."""
    return ("<b>Добро пожаловать в Platformer</b>\n" + trades.THIN +
            "\nЛичное пространство для вас и друзей:\n\n"
            "💰 <b>Финансы</b> — проекты, вклады и счета TagMarket\n"
            "🏃 <b>Активности</b> — шаги, вес, сон и тренировки\n"
            "🎁 <b>Вишлисты</b> — желания, заметки и календарь\n\n"
            "<i>Ничего подключать заранее не нужно — откройте приложение и добавляйте, "
            "что вам удобно.</i>")


def onboarding_buttons(mini_url: str, db=None, uid=None) -> InlineKeyboardMarkup:
    rows = []
    if mini_url.startswith("https://"):
        rows.append([InlineKeyboardButton(text="✦ Открыть Platformer", web_app=WebAppInfo(url=mini_url))])
    rows.append([InlineKeyboardButton(text="Мои счета TagMarket", callback_data="dash")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def by_login(owner, login) -> dict:
    return next((a for a in accounts.load(owner) if int(a["login"]) == int(login)), {})


def invite_logins(inv: dict, owner=None) -> list[int]:
    """Какие счета отдаёт приглашение.

    Храним логины: имя счёта можно переименовать, и выданная раньше ссылка
    указывала бы в пустоту — четыре таких ссылки аудит и нашёл. Старые ссылки
    с именами понимаем на лету, чтобы не ломать уже разосланные.
    """
    if inv.get("logins") is not None:
        return [int(x) for x in inv["logins"]]
    out = []
    for name in inv.get("accounts") or []:
        acc = accounts.by_name(name, owner if owner is not None else inv["owner"])
        if acc:
            out.append(int(acc["login"]))
    return out


def describe(logins: list, owner) -> str:
    """Что отдаёт ссылка: владелец один раз, его стратегии через запятую.

    Счета названы по владельцу, поэтому простой их список повторял бы одно имя
    столько раз, сколько у человека счетов.
    """
    groups: dict[str, list[str]] = {}
    for login in logins:
        acc = by_login(owner, login)
        holder = acc.get("holder") or str(login)
        groups.setdefault(holder, []).append(acc.get("strategy") or str(login))
    return "\n".join(f"{h}: {', '.join(s)}" for h, s in groups.items())


def link_buttons(link: str, inline_ok: bool = False) -> list[InlineKeyboardButton]:
    """Копировать и переслать. Обе — родные средства Telegram, без ботовской возни.

    Переслать — через https://t.me/share/url: открывает список чатов и уже
    готовое сообщение со ссылкой, без участия самого бота. switch_inline_query
    для этого не подходит: он подставляет в поле ввода «@имя_бота ссылка» —
    ответ на такой запрос отдаёт inline_query, а бот его не обрабатывает,
    поэтому в чат буквально улетал текст «@tagmarketgold_bot https://...».
    """
    share = f"https://t.me/share/url?url={quote(link, safe='')}"
    return [InlineKeyboardButton(text="📋 Копировать", copy_text=CopyTextButton(text=link)),
           InlineKeyboardButton(text="↗️ Переслать", url=share)]


# ── Сообщения об обновлениях: после выпуска бот и пуш сами рассказывают, что добавилось, изменилось и убрано ──
RELEASES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web", "releases.json")
KEY_RELEASE_SENT = "release_announced"
RELEASE_GROUPS = (("added", "➕", "Добавлено"), ("changed", "🔧", "Изменено"), ("removed", "➖", "Убрано"))
MONTHS_RU = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря")


def release_entries() -> list[dict]:
    """Записи журнала обновлений (web/releases.json), от старых к новым."""
    try:
        with open(RELEASES_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    entries = [e for e in data if isinstance(e, dict) and e.get("v") and e.get("title")] if isinstance(data, list) else []
    return sorted(entries, key=lambda e: str(e["v"]))


def release_text(entry: dict) -> str:
    """Сообщение в бота: заголовок, дата и три группы в цитатах. Кратко: по пунктам, без лишних слов."""
    build = str(entry["v"]).rsplit("-", 1)[-1]
    try:
        d = date.fromisoformat(str(entry.get("date")))
        when = f"{d.day} {MONTHS_RU[d.month - 1]} {d.year}"
    except ValueError:
        when = ""
    lines = [f"🆕 <b>Обновление Platformer</b> · сборка {html.escape(build)}"]
    if when:
        lines.append(f"<i>{when}</i>")
    lines += ["", f"<b>{html.escape(str(entry['title']))}</b>"]
    for key, icon, label in RELEASE_GROUPS:
        items = [str(i) for i in (entry.get(key) or []) if i]
        if items:
            lines += ["", f"{icon} <b>{label}</b>", "<blockquote>" + "\n".join("• " + html.escape(i) for i in items) + "</blockquote>"]
    return "\n".join(lines)


def release_push(entry: dict) -> tuple[str, str]:
    """Заголовок и короткий текст для пуша в приложение."""
    parts = []
    for key, _, label in RELEASE_GROUPS:
        items = [str(i) for i in (entry.get(key) or []) if i]
        if items:
            parts.append(f"{label}: {items[0]}" + (f" (+{len(items) - 1})" if len(items) > 1 else ""))
    return f"Обновление: {entry['title']}", " · ".join(parts)[:300]


def release_recipients(db) -> set[str]:
    """Кому рассказываем об обновлении: пользователи бота, владельцы счетов и телефоны с приложением."""
    uids = {str(uid) for uid, _ in all_guests(db)}
    uids |= {str(a["owner"]) for a in accounts.load()}
    try:
        uids |= {str(r[0]) for r in db.execute("SELECT DISTINCT owner_id FROM app_devices")}
    except Exception:
        pass
    return {u for u in uids if u.lstrip("-").isdigit()}


async def announce_release(bot: Bot, db) -> int:
    """Новая запись журнала → сообщение в бота и пуш в приложение. Каждая запись уходит один раз.

    Первый запуск рассказывает только о самой свежей записи, а не всю историю; если же накопилось
    несколько записей (сервер был недоступен), каждая идёт отдельным обновлением (не больше трёх)."""
    entries = release_entries()
    if not entries:
        return 0
    last = kv_get(db, KEY_RELEASE_SENT)
    fresh = [e for e in entries if last is None or str(e["v"]) > last]
    if last is None:
        fresh = fresh[-1:]
    if not fresh:
        return 0
    kv_set(db, KEY_RELEASE_SENT, str(entries[-1]["v"]))     # помечаем сразу: повторной рассылки не будет, даже если часть отправок не прошла
    sent = 0
    for entry in fresh[-3:]:
        title, body = release_push(entry)
        text = release_text(entry)
        for uid in sorted(release_recipients(db)):
            try:
                partner.record_notification(db, uid, f"release:{entry['v']}", "update", title, body)   # колокольчик + пуш на телефон
            except Exception:
                log.exception("не записал уведомление об обновлении для %s", uid)
            try:
                await send(bot, int(uid), text)
                sent += 1
            except Exception as e:
                log.warning("об обновлении не доставил %s: %s", uid, e)
            await asyncio.sleep(0.05)
    log.info("обновление %s: сообщений в бота — %d", entries[-1]["v"], sent)
    return sent


def all_guests(db) -> list[tuple[str, str]]:
    """Все, кто зашёл по чьей-либо ссылке и не отключил бота: [(uid, имя)].

    В отличие от guests_of() не привязано к конкретному владельцу — это
    список для рассылки основателя, которому можно писать любому активному
    пользователю бота, а не только своим приглашённым.
    """
    out = []
    for key in kv_keys(db, "guest:%"):
        uid = key.split(":", 1)[1]
        if kv_get(db, key) != "1" or kv_get(db, f"left:{uid}") == "1":
            continue
        out.append((uid, kv_get(db, f"guest_name:{uid}") or uid))
    return out


def bcast_menu(db) -> tuple[str, InlineKeyboardMarkup]:
    targets = all_guests(db)
    rows = []
    if targets:
        rows.append([InlineKeyboardButton(text=f"📢 Всем ({len(targets)})",
                                          callback_data="cfg:bcast:all")])
    rows += [[InlineKeyboardButton(text=f"👤 {who[:24]}", callback_data=f"cfg:bcast:to:{uid}")]
             for uid, who in targets]
    rows.append([InlineKeyboardButton(text="↩︎ Назад", callback_data="cfg")])
    text = ("📢 <b>Сообщение пользователям</b>\n" + trades.THIN +
            "\nВыбери «Всем» или конкретного человека, потом пришли текст "
            "одним сообщением — перешлю его от твоего имени.")
    if not targets:
        text += "\n\n<i>Пока по ссылкам никто не заходил — писать некому.</i>"
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def guests_of(db, owner) -> list[tuple[str, str]]:
    """Кого владелец пустил по своим ссылкам: [(uid, имя)], активных сейчас."""
    out = []
    for key in kv_keys(db, "guest:%"):
        uid = key.split(":", 1)[1]
        if kv_get(db, key) != "1" or str(kv_get(db, f"guest_by:{uid}")) != str(owner):
            continue
        out.append((uid, kv_get(db, f"guest_name:{uid}") or uid))
    return out


def guests_view(db, owner) -> tuple[str, InlineKeyboardMarkup]:
    """Кого пустил владелец ссылок: когда зашли и кнопка убрать доступ.

    Заработок за периоды сюда намеренно не выносим — посчитать его требует
    переключить MT5-терминал на каждый счёт каждого гостя по очереди, и при
    нескольких гостях список открывался бы секундами вместо мгновенно.
    Подробности — в карточке конкретного гостя, там переключение и так уже
    происходит ради списка его счетов.
    """
    rows, lines = [], []
    for uid, who in guests_of(db, owner):
        since = when_joined(db, uid)
        mine = len(accounts.load(uid))
        lines.append(f"<b>{html.escape(who)}</b> · счетов {mine}"
                     + (f"\n<i>зашёл {since}</i>" if since else ""))
        rows.append([InlineKeyboardButton(text=f"👤 {who[:24]}",
                                          callback_data=f"cfg:guest:{uid}")])
    rows.append([InlineKeyboardButton(text="↩︎ Назад", callback_data="cfg")])
    body = trades.quote(lines) if lines else "<i>По твоим ссылкам пока никто не заходил.</i>"
    return (f"👥 <b>Гости</b>\n{trades.THIN}\n{body}\n\n"
            f"<i>Убрать — закрыть доступ и стереть копии счетов у человека. "
            f"Вернуться он сможет только по новому приглашению.</i>",
            InlineKeyboardMarkup(inline_keyboard=rows))


def when_joined(db, uid) -> str:
    """Когда гость зашёл — с датой и временем: «17.08.2026 в 21:04»."""
    raw = kv_get(db, f"guest_since:{uid}") or ""
    try:
        d = trades.local(datetime.fromisoformat(raw))    # в базе UTC, показываем местное
    except ValueError:
        return raw[:10]
    return f"{d:%d.%m.%Y} в {d:%H:%M}"


def _guest_money_lines(db, uid, indent: str = "", seen: set = None,
                       exclude_logins: frozenset = frozenset()) -> list[str]:
    """Свои счета этого гостя (было при входе → капитал+накопленный профит
    сейчас, как на дашборде) и рекурсивно — то же самое для его собственных
    гостей, если он тоже кого-то пригласил. seen защищает от цикла, если
    данные когда-нибудь испортятся.
    """
    seen = seen if seen is not None else set()
    if uid in seen:
        return []
    seen.add(uid)

    since_raw = kv_get(db, f"guest_since:{uid}") or ""
    try:
        since_dt = datetime.fromisoformat(since_raw)
    except ValueError:
        since_dt = None

    lines = []
    for a in accounts.load(uid):
        if int(a["login"]) in exclude_logins:
            continue
        label = html.escape(a.get("strategy") or a["name"])
        if connect(a):
            total = trades.capital() + trades.retained()
            now_s = trades.amount(total, trades.currency())
            if since_dt is not None:
                rows = trades.fetch(datetime(2000, 1, 1), trades.clock() + timedelta(days=1),
                                     all_history=True)
                was = trades.capital_at(since_dt, rows)
                was_s = trades.amount(was, trades.currency())
                lines.append(f"{indent}• {label} — {was_s} → <b>{now_s}</b>")
            else:
                lines.append(f"{indent}• {label} — <b>{now_s}</b>")
        else:
            lines.append(f"{indent}• {label} — <i>нет данных</i>")
    for sub_uid, sub_name in guests_of(db, uid):
        sub_lines = _guest_money_lines(db, sub_uid, indent + "    ", seen)
        if sub_lines:
            lines.append(f"{indent}👤 <i>{html.escape(sub_name)}</i>")
            lines.extend(sub_lines)
    return lines


def _guest_period_summary(db, uid, exclude_logins: frozenset = frozenset()) -> str:
    """Компактная строка: заработок гостя за сегодня/неделю/месяц/всё время —
    сумма и процент к капиталу на момент каждой сделки (та же мера, что в
    отчётах). «Всё время» считается с момента входа гостя в бот, а не с
    начала истории счёта — до этого он ещё не был гостем.

    Только собственные счета гостя (без рекурсии в его под-гостей — там уже
    может быть много счетов у разных людей, и сложение всех процентов в один
    было бы бессмысленно: у каждого свой капитал и своя база).
    """
    accs = accounts.load(uid)
    if not accs:
        return ""

    since_raw = kv_get(db, f"guest_since:{uid}") or ""
    try:
        since_dt = datetime.fromisoformat(since_raw)
    except ValueError:
        since_dt = datetime(2000, 1, 1)

    now = trades.clock()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = today_start - timedelta(days=now.weekday())
    month_start = today_start.replace(day=1)
    periods = [("Сегодня", today_start), ("Неделя", week_start),
               ("Месяц", month_start), ("Всё время", since_dt)]

    sums = {label: 0.0 for label, _ in periods}
    pcts = {label: 0.0 for label, _ in periods}
    any_data = False
    cur = ""
    weight = 0.0
    missing = set()
    for a in accs:
        # только деньги самого гостя: демо и выданные ему копии чужих счетов
        # (в том числе счета пригласившего) в его заработок не входят
        if a.get("shared_by") or int(a["login"]) in exclude_logins:
            continue
        if not connect(a):
            continue
        any_data = True
        cur = trades.currency()
        base = max(trades.capital(), 0.0)
        all_rows = trades.fetch(datetime(2000, 1, 1), now + timedelta(days=1), all_history=True)
        returns = trades.TradeReturns(all_rows, current=base, acc=a)
        for label, start in periods:
            period_rows = [r for r in all_rows if r["time"] >= start]
            net = trades.net_of_fee(trades.mine(trades.summary(period_rows)["total"]))
            sums[label] += net
            # проценты разных счетов не складываем: средний, взвешенный по капиталу
            gain = returns.period(period_rows)
            if gain is None:
                missing.add(label)
            else:
                pcts[label] += gain * (base or 1.0)
        weight += base or 1.0
    if weight:
        pcts = {label: value / weight if label not in missing else None for label, value in pcts.items()}

    if not any_data:
        return ""

    icons = {"Сегодня": "☀️", "Неделя": "📅", "Месяц": "🗓", "Всё время": "⭐"}
    lines = []
    for label, _ in periods:
        mark = "▲" if sums[label] >= 0 else "▼"
        lines.append(f"{icons[label]} {label} {mark} "
                    f"<b>{trades.amount(sums[label], cur, signed=True)}</b> "
                    f"<i>{trades.pct(pcts[label])}</i>")
    return "\n".join(lines)


def guest_view(db, owner, uid, expand_take: bool = False) -> tuple[str, InlineKeyboardMarkup]:
    """Карточка гостя: какие мои счета у него и что с ними можно сделать.

    Кнопки «забрать» по умолчанию свёрнуты в одну — их может быть много
    (несколько холдеров, несколько стратегий у каждого), и раньше карточка
    была ими завалена. expand_take разворачивает их поштучно.
    """
    who = kv_get(db, f"guest_name:{uid}") or str(uid)
    since = when_joined(db, uid)

    # Забираем только явно выданные копии; совпавший номер личного счёта
    # не даёт пригласившему право на его удаление.
    mine = {int(a["login"]): a for a in accounts.load(owner)}
    his = [a for a in accounts.load(uid)
           if a.get("shared_by") == str(owner) and int(a["login"]) in mine]

    # группируем по владельцу: забрать можно как одну стратегию, так и весь
    # аккаунт человека целиком — по одному счёту это было бы муторно
    by_holder: dict = {}
    for a in his:
        src = mine[int(a["login"])]
        by_holder.setdefault(src.get("holder") or src["name"], []).append(src)

    rows, mine_lines = [], []
    for holder, accs in by_holder.items():
        names = ", ".join(s.get("strategy") or s["name"] for s in accs)
        mine_lines.append(f"👤 <b>{html.escape(holder)}</b>\n<i>{html.escape(names)}</i>")

    if expand_take:
        for holder, accs in by_holder.items():
            # по два в ряд — компактнее, чем одна широкая кнопка на всю ширину.
            # Имя целиком, если влезает рядом со второй кнопкой в строке;
            # если нет — только первое слово, а не обрубок посреди имени
            take_btns = []
            for src in accs:
                label = src.get("strategy") or src["name"]
                full = f"{label} · {holder}"
                text = full if len(full) <= 20 else f"{label} · {holder.split()[0]}"
                take_btns.append(InlineKeyboardButton(
                    text=f"↩︎ {text}", callback_data=f"cfg:take:{uid}:{src['login']}"))
            for i in range(0, len(take_btns), 2):
                rows.append(take_btns[i:i + 2])
            if len(accs) > 1:    # весь аккаунт разом — когда стратегий несколько
                whole = holder if len(holder) <= 24 else holder.split()[0]
                rows.append([InlineKeyboardButton(
                    text=f"↩︎↩︎ Весь {whole} ({len(accs)})",
                    callback_data=f"cfg:takeall:{uid}:{accs[0]['cabinet'] or accounts.NO_CABINET}")])
        if by_holder:
            rows.append([InlineKeyboardButton(text="▲ Свернуть", callback_data=f"cfg:guest:{uid}")])
    elif by_holder:
        rows.append([InlineKeyboardButton(text="🗑 Забрать счета",
                                          callback_data=f"cfg:guesttake:{uid}")])

    # его собственные счета — капитал + накопленный профит, и рекурсивно то же
    # самое у его гостей (если он тоже кого-то пригласил). Кнопок нет: это
    # чужие деньги, забрать их нельзя, только смотреть картину целиком
    money_lines = _guest_money_lines(db, uid, exclude_logins=frozenset(mine))
    period = _guest_period_summary(db, uid, exclude_logins=frozenset(mine)) if money_lines else ""

    out = [f"👤 <b>{html.escape(str(who))}</b>", trades.THIN]
    if since:
        out.append(f"🕒 <i>зашёл {since}</i>")

    out.append("\n<b>💼 Твои счета у него</b>")
    out.append(trades.quote(mine_lines) if mine_lines
               else "<i>Твоих счетов у него нет.</i>")

    if money_lines:
        out.append("\n<b>💎 Счета гостя</b>")
        out.append(trades.quote(money_lines))
    if period:
        out.append("\n<b>📊 Заработок</b>")
        out.append(trades.quote(period.split("\n")))

    since_token = hashlib.sha256((kv_get(db, f"guest_since:{uid}") or "").encode()).hexdigest()[:10]
    rows.append([InlineKeyboardButton(text="🚪 Убрать доступ", callback_data=f"cfg:guestkill:{uid}:{since_token}"),
                InlineKeyboardButton(text="↩︎ Назад", callback_data="cfg:guests")])
    out.append("\n<i>«Забрать» удалит счёт у него, у тебя он останется. "
               "«Убрать доступ» закроет вход и сотрёт все копии.</i>")
    return ("\n".join(out), InlineKeyboardMarkup(inline_keyboard=rows))


def invites_view(db, owner, username: str = "", inline_ok: bool = False
                 ) -> tuple[str, InlineKeyboardMarkup]:
    """Список своих ссылок: что отдаёт, копирование, пересылка, отзыв."""
    items = invite_list(db, owner)
    rows, lines = [], []
    for token, inv in items:
        picked = invite_logins(inv, owner)
        what = describe(picked, owner) if picked else "без счетов"
        link = invite_link(username, token)
        lines.append(f"<code>{link}</code>\n<i>{html.escape(what)}</i>")
        rows.append(link_buttons(link, inline_ok) +
                    [InlineKeyboardButton(text="🚫", callback_data=f"cfg:invkill:{token}")])
    rows.append([InlineKeyboardButton(text="🔗 Новая ссылка", callback_data="cfg:inv")])
    rows.append([InlineKeyboardButton(text="↩︎ Назад", callback_data="cfg")])
    body = "\n\n".join(lines) if lines else "<i>Неиспользованных ссылок нет.</i>"
    return (f"🔗 <b>Мои ссылки</b>\n{trades.THIN}\n{body}\n\n"
            f"<i>Каждая ждёт своего человека и сгорает после его входа. "
            f"🚫 закрывает вход заранее; кто уже зашёл — доступ сохраняет.</i>",
            InlineKeyboardMarkup(inline_keyboard=rows))


# Короткие коды переключателей в callback_data. Имя счёта занимает до 48
# байт, и с полным «withdrawals» кнопка «Выводы» выходила на 67 байт при
# лимите Telegram 64 — клавиатура отвергалась целиком, экран настроек счёта
# с длинным кириллическим именем не открывался. Старые кнопки в истории
# чата с полными названиями по-прежнему понимаются (TOGGLE_KINDS.get).
TOGGLE_CODES = {"enabled": "on", "all": "all", "trades": "tr",
                "deposits": "dep", "withdrawals": "wd"}
TOGGLE_KINDS = {code: kind for kind, code in TOGGLE_CODES.items()}


def account_menu(name: str, owner) -> tuple[str, InlineKeyboardMarkup]:
    acc = accounts.by_name(name, owner)
    if not acc:
        return "Счёт не найден.", settings_menu(owner)[1]

    notify = acc.get("notify") or {}
    live = acc.get("enabled", True)         # опрашивается ли счёт вообще
    talks = live and notify.get("all", True)

    # выключатели вложены друг в друга: без опроса MT5 не работает ничего, без
    # общего выключателя не работают отдельные типы. Показываем только то, что
    # сейчас действует — иначе половина кнопок ни на что не влияет
    rows = [[InlineKeyboardButton(text=("🔄 Опрос MT5: вкл" if live else "⏸ Опрос MT5: выкл"),
                                  callback_data=f"cfg:tg:{name}:{TOGGLE_CODES['enabled']}")]]
    if live:
        rows[0].append(InlineKeyboardButton(
            text=("🔔 Уведомления" if notify.get("all", True) else "🔕 Уведомления"),
            callback_data=f"cfg:tg:{name}:{TOGGLE_CODES['all']}"))
    if talks:       # типы событий — одним рядом, а не тремя
        rows.append([InlineKeyboardButton(
            text=f"{'✅' if notify.get(k, True) else '❌'} {title}",
            callback_data=f"cfg:tg:{name}:{TOGGLE_CODES[k]}") for k, title in accounts.NOTIFY_KINDS.items()])

    base_txt = (f"💰 Invested {acc['base']:.0f}" if acc.get("base") is not None
                else "💰 Указать Invested")
    rows.append([InlineKeyboardButton(text="💵 Движение денег",
                                      callback_data=f"cfg:moves:{name}")])
    rows.append([InlineKeyboardButton(text=base_txt, callback_data=f"cfg:base:{name}"),
                 InlineKeyboardButton(text="✏️ Имя", callback_data=f"cfg:ren:{name}"),
                 InlineKeyboardButton(text="🗑", callback_data=f"cfg:del:{name}")])
    # назад — в свой аккаунт, а не в общий список: оттуда сюда и пришли
    back = acc.get("cabinet") or accounts.NO_CABINET
    rows.append([InlineKeyboardButton(text="↩︎ Назад", callback_data=f"cfg:cab:{back}")])

    if not live:
        tail = "<i>Опрос выключен: бот не читает счёт и ничего по нему не шлёт.</i>"
    elif not talks:
        tail = "<i>Данные обновляются, отчёты работают — только сообщения не приходят.</i>"
    else:
        tail = "Что присылать:"

    # Invested — та самая опора, без которой профит неотличим от капитала.
    # Объясняем это прямо в карточке, а не оставляем догадываться
    if acc.get("base") is None:
        tail += ("\n\n<i>💰 Invested — сколько своих денег вложено в стратегию. "
                 "Без него бот не может отделить прибыль от вложенного: в балансе "
                 "они лежат вместе. Возьми цифру из портала и впиши — тогда "
                 "профит будет виден отдельно.</i>")
    else:
        tail += (f"\n\n<i>💰 Invested {acc['base']:.2f} — от него считается "
                 f"накопленный профит. Если в портале цифра другая, поправь.</i>")
    cab = f" · {acc['cabinet']}" if acc.get("cabinet") else ""
    strat = f" · {html.escape(acc['strategy'])}" if acc.get("strategy") else ""
    text = (f"⚙︎ <b>{html.escape(name)}</b>\n{trades.THIN}\n"
            f"<blockquote>{acc['login']} · ×{acc['multiplier']:g}{cab}{strat}\n"
            f"{html.escape(acc['server'])}</blockquote>\n{tail}")
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


NO_ACCOUNTS = ("👋 <b>Platformer · TagMarket</b>\n" + trades.THIN +
               "\nЗдесь появятся сделки и заработок по счетам MT5, если они у вас есть: "
               "сколько принесла каждая сделка, сколько вышло за день, неделю и месяц.\n\n"
               "Есть счёт в Tag Markets — добавьте его кнопкой ＋ Счёт. Нет — ничего страшного, "
               "остальные разделы Platformer работают и без него.\n\n"
               "<i>Хватит investor-пароля: бот только читает, торговать не может. "
               "Чужие счета тебе не видны, твои — никому другому.</i>")


def pick_account(who: str = None, owner=None) -> dict | None:
    accs = accounts.load(owner)
    if not accs:
        return None
    return next((a for a in accs if a["name"] == who), accs[0])


def connect(acc: dict) -> bool:
    try:
        trades.use(acc)
        return True
    except Exception as e:
        log.warning("%s", e)
        return False


def carry_before_rollup(db, keep: str) -> None:
    """Перенести капитал и расход кошелька свёрнутых месяцев вперёд.

    Свёртка удаляет сделки старше keep, а капитал с опорой (base) и баланс
    кошелька считаются из сделок после даты — без переноса они теряли
    пополнения и выводы этих месяцев. Вызывать ДО store.rollup.
    """
    boundary = datetime.strptime(keep, "%Y-%m-%d")
    for acc in accounts.load():
        moved = trades.rolled_base(acc, boundary)
        if moved:
            accounts.update(acc["name"], acc["owner"], base=moved[0], base_at=moved[1])
    partner.wallet_rollup(db, boundary)


def no_mt5(acc: dict) -> str:
    # terminal есть только у счетов, заведённых через бот на машине с MT5:
    # на сервере и у счетов из Mini App его нет, и acc['terminal'] падал KeyError
    terminal = acc.get("terminal") or trades.TERMINAL
    return (f"⚠️ <b>{html.escape(str(acc.get('name') or acc['login']))}: терминал не отвечает</b>\n"
            f"{trades.THIN}\n"
            f"Проверь, что MetaTrader 5 по пути <code>{html.escape(terminal)}</code> запущен "
            f"и счёт {acc['login']} доступен.")


def build_report(name: str, who: str = None, owner=None) -> str:
    """Шапка со счётом + сводка за период + все сделки этого периода."""
    accs = accounts.load(owner)
    if not accs:
        return NO_ACCOUNTS
    if who == ALL and len(accs) > 1:
        # «все» — это все счета текущего кабинета; если кабинет один, то просто все
        groups = accounts.cabinets(owner)
        only = next(iter(groups)) if len(groups) == 1 else None
        return build_all(name, owner, only)

    acc = pick_account(who, owner)
    if not connect(acc):
        return no_mt5(acc)
    title, since, until, subtitle = period(name)
    cur = trades.currency()
    report = trades.fmt_report(title, trades.fetch(since, until), cur, subtitle, since, until=until,
                               with_deals=True)
    return f"{account_head(acc, cur)}\n\n{report}"


def account_head(acc: dict, cur: str) -> str:
    """Шапка счёта: стратегия крупно, владелец и номер — подписью."""
    title = acc.get("strategy") or acc["name"]
    who = acc.get("holder") or acc.get("cabinet") or ""
    sub = " · ".join(x for x in (html.escape(who), f"<code>{acc['login']}</code>") if x)
    out = f"🏷 <b>{html.escape(title)}</b>\n<i>{sub}</i>\n{trades.fmt_head(cur)}"
    wallet = _wallet_line(acc, cur)
    return f"{out}\n{wallet}" if wallet else out


def wallet_reset_button(acc: dict) -> InlineKeyboardButton | None:
    """Кнопка «отметить вывод с кошелька» — только если на нём реально
    накоплен ненулевой баланс, иначе сбрасывать нечего и кнопка бы
    просто мусорила интерфейс без пользы."""
    cabinet = str(acc.get("cabinet") or "").strip()
    if not cabinet:
        return None
    try:
        amount, since = partner.wallet_balance(open_db(), cabinet)
    except Exception:
        return None
    if not since or amount < 0.01:
        return None
    return InlineKeyboardButton(text="👛 Отметить вывод с кошелька",
                                callback_data=f"wallet_reset:{cabinet}")


def _wallet_line(acc: dict, cur: str) -> str:
    """Отдельная строка с балансом кабинета Tag Markets, если по нему уже
    приходили вебхуки о пополнении. Явно подписываем «накоплено с даты»,
    а не «баланс» — портал не сообщает о выводах с кошелька, и число может
    быть больше, чем на самом деле, если деньги вывели не через стратегию."""
    cabinet = str(acc.get("cabinet") or "").strip()
    if not cabinet:
        return ""
    try:
        db = open_db()      # partner.open_db() — та же база, что у вебхуков (таблица kv)
        amount, since = partner.wallet_balance(db, cabinet)
        if not since:
            return ""
        when = datetime.fromisoformat(since).strftime("%d.%m.%Y")
        return f"👛 На балансе Tag Markets <b>{trades.amount(amount, cur)}</b> <i>(накоплено с {when})</i>"
    except Exception:
        log.exception("не посчитал баланс кабинета")
        return ""


def short_name(acc: dict, cabinet: str = None) -> str:
    """Как назвать счёт внутри кабинета.

    Счета названы по владельцу, а он уже стоит в заголовке кабинета — повторять
    его в каждой строке незачем. Различает счета стратегия, её и показываем.
    """
    if not cabinet:
        return acc["name"]
    holder = acc.get("holder") or ""
    if acc.get("strategy"):
        return acc["strategy"]
    if holder and acc["name"].startswith(holder):
        return acc["name"][len(holder):].lstrip(" ·") or str(acc["login"])
    return acc["name"]


def build_all(name: str, owner=None, cabinet: str = None) -> str:
    """Сводка по счетам: одного кабинета, если он задан, иначе по всем."""
    title, since, until, subtitle = period(name)
    lines, totals, cur = [], {}, ""
    scope = accounts.dedup(accounts.in_cabinet(owner, cabinet) if cabinet
                          else accounts.load(owner))
    for acc in scope:
        label = short_name(acc, cabinet)
        if not connect(acc):
            lines.append(f"<b>{html.escape(label)}</b> · <i>нет связи</i>")
            continue
        cur = trades.currency()
        total = totals.setdefault(cur, {"my": 0.0, "period": 0.0, "ever": 0.0, "kept": 0.0})
        my = trades.capital()       # реальные деньги, не торговый баланс ×плечо
        kept = trades.retained()    # профит чистыми, который ещё не вывели
        per = trades.net_of_fee(trades.mine(trades.summary(trades.fetch(since, until))["total"]))
        # плюс свёрнутые месяцы: их сделки удалены, остались только суммы —
        # без них «за всё время» обрывалось на текущем месяце
        ever = trades.net_of_fee(trades.mine(
            trades.summary(trades.fetch(datetime(2000, 1, 1), trades.clock()))["total"]
            + trades.archived_before_now()[0]))
        if since <= trades.REPORT_FROM:     # период захватывает архив
            per = ever
        total["my"] += my
        total["kept"] += kept
        total["period"] += per
        total["ever"] += ever
        mark = "▲" if per > 0 else ("▼" if per < 0 else "•")
        lines.append(f"{mark} <b>{html.escape(label)}</b> · {trades.amount(my + kept, cur, whole=True)}\n"
                     f"<i>период {trades.amount(per, cur, signed=True)} · "
                     f"всего {trades.amount(ever, cur, signed=True)}</i>")

    # помесячная история — в отчёте за всё время: в карточке счёта она есть,
    # а в сводке кабинета обрывалась, хотя данные те же
    months = ""
    if name == "all":
        by_month: dict = {}
        for acc in scope:
            if not connect(acc):
                continue
            cur = trades.currency()
            for m in trades.monthly(limit=1000):
                key = (m["month"], cur)
                got = by_month.setdefault(key, {"net": 0.0, "trades": 0})
                got["net"] += trades.net_of_fee(trades.mine(
                    (m["gross"] or 0.0) + (m["platform"] or 0.0)))
                got["trades"] += m["trades"] or 0
        if len(by_month) > 1:
            now_key = trades.clock().strftime("%Y-%m")
            rows_m = []
            mixed_currency = len({currency for _, currency in by_month}) > 1
            for key, currency in sorted(by_month):
                got = by_month[(key, currency)]
                # своё имя переменной: title занят заголовком периода, и
                # перезапись превращала «За всё время» в «Август»
                month_name = trades.MONTHS.get(int(key[5:7]), key)
                mark = " <i>(идёт)</i>" if key == now_key else ""
                currency_label = f" · {html.escape(currency)}" if mixed_currency else ""
                rows_m.append(f"<b>{trades.amount(got['net'], currency, signed=True)}</b> · "
                              f"{got['trades']} сд · <i>{month_name}{currency_label}</i>{mark}")
            months = "\n\n📦 <b>По месяцам</b>\n" + trades.quote(rows_m)

    where = accounts.label(cabinet, owner) if cabinet else "Все счета"
    # капитал и накопленный профит порознь: профит лежит на стратегии, пока его
    # не вывели, и одной суммой непонятно, сколько из этого заработано.
    # Профит — величина «на сейчас», а не результат периода отчёта, поэтому
    # показываем его независимо от выбранного periода (как на дашборде) —
    # иначе за неделю/месяц «на стратегии» тихо показывал только капитал
    currency_keys = sorted(totals) or [cur]
    if len(currency_keys) == 1:
        amounts = totals.get(currency_keys[0], {"my": 0.0, "period": 0.0, "ever": 0.0, "kept": 0.0})
        head = (f"👤 <b>{html.escape(where)}</b>\n"
                f"💎 <b>{trades.amount(amounts['my'] + amounts['kept'], cur, whole=True)}</b> баланс\n"
                f"◆ <i>всего заработано {trades.amount(amounts['ever'], cur, signed=True)}</i>")
        totals_period = [(cur, amounts["period"])]
    else:
        blocks, totals_period = [], []
        for currency in currency_keys:
            amounts = totals[currency]
            blocks.append(f"💎 <b>{trades.amount(amounts['my'] + amounts['kept'], currency, whole=True)}</b> "
                          f"баланс · <i>{html.escape(currency)}</i>\n"
                          f"◆ <i>всего заработано {trades.amount(amounts['ever'], currency, signed=True)}</i>")
            totals_period.append((currency, amounts["period"]))
        head = f"👤 <b>{html.escape(where)}</b>\n" + "\n".join(blocks)
    table = trades.quote(lines)
    # пустая суббота — не поломка: рынок закрыт, и «+0.00» без пояснения пугает
    if (len(totals_period) == 1 and not totals_period[0][1] and since.date() == until.date()
            and trades.is_weekend(since)):
        total = trades.WEEKEND
    else:
        total = "\n".join(
            f"{'▲' if amount >= 0 else '▼'} <b>{trades.amount(amount, currency, signed=True)}</b>"
            for currency, amount in totals_period)
    return (f"{head}\n\n<b>{title}</b>  <i>{subtitle}</i>\n{trades.THIN}\n"
            f"{total}\n\n{table}{months}")


def parse_date(s: str) -> date:
    for f in ("%d.%m.%Y", "%d.%m.%y", "%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(s, f).date()
        except ValueError:
            pass
    raise ValueError(s)


# ── партнёрский кабинет ───────────────────────────────────────────────────

PORTAL_REPEAT = int(os.getenv("PORTAL_REPEAT", 900))


def _repeat_of_recent(db, row: dict) -> bool:
    """Не присылали ли это же событие только что под другим номером.

    Кабинет иногда заводит одно событие дважды: зачисление на баланс и перевод
    в стратегию приходят порознь, с разными id, но одинаковым текстом. Дедуп
    по id их не ловит, и в чат падали два одинаковых «Пополнение +5.25».
    """
    key = "portal_seen:" + hashlib.sha1(
        f"{row.get('eventType')}|{row.get('title')}|{row.get('body')}".encode()
    ).hexdigest()[:16]
    seen_at = kv_get(db, key)
    now = utcnow()
    kv_set(db, key, now.isoformat())

    # метки живут только ради окна повтора; без уборки их накопились бы
    # десятки тысяч — чистим протухшие за компанию с записью новой
    stale = (now - timedelta(seconds=PORTAL_REPEAT * 4)).isoformat()
    db.execute("DELETE FROM kv WHERE key LIKE 'portal_seen:%' AND value < ?", (stale,))
    db.commit()

    if not seen_at:
        return False
    try:
        return (now - datetime.fromisoformat(seen_at)).total_seconds() < PORTAL_REPEAT
    except ValueError:
        return False


async def poll_portal(session, bot: Bot, db, chat_id: str) -> int:
    """Лента событий кабинета IB Portal → Telegram.

    Прежний Syntellicore отключён вместе со старым порталом, и опрашивать лиды
    с депозитами больше негде. Новый кабинет отдаёт готовые события сам, так
    что своя логика не нужна — только пересылка и защита от повторов.
    """
    rows = await ibportal.notifications(session, limit=30)
    fresh, first_run = unseen(db, "portal", rows)
    if first_run:
        log.info("кабинет: запомнил %d событий, слать буду с новых", len(fresh))
        return 0

    sent, income, trades_n = 0, 0.0, 0
    undelivered, i = [], 0
    try:
        for i, row in enumerate(fresh):
            if row.get("eventType") == partner.PORTAL_INCOME:
                # доход с сети капает по копейке — копим на сводку, а не спамим
                income += partner.portal_amount(row)
                trades_n += 1
                continue
            if _repeat_of_recent(db, row):
                continue
            partner.record_notification(db, FOUNDER or chat_id, "portal:" + partner.row_id(row),
                                        "portal", str(row.get("title") or "Событие кабинета"),
                                        str(row.get("body") or ""))
            await send(bot, chat_id, partner.fmt_portal(row), DASHBOARD_BTN)
            sent += 1
            await asyncio.sleep(0.05)
    except Exception:
        # Telegram недоступен: всё, начиная с упавшего, снимаем с отметки
        # «видели» — иначе событие потеряно навсегда, ретраев здесь нет.
        # Хвост цикла не обработан вовсе, поэтому доход из него тоже не
        # зачтён и должен вернуться; посчитанное до падения уже в income
        undelivered = fresh[i:]
        log.exception("кабинет: не доставил событие, верну его следующим кругом")

    if income:
        day = str(trades.clock().date())
        kv_set(db, f"net_income:{day}",
               f"{float(kv_get(db, f'net_income:{day}', 0) or 0) + income:.6f}")
        kv_set(db, f"net_trades:{day}",
               str(int(kv_get(db, f"net_trades:{day}", 0) or 0) + trades_n))
        log.info("доход с сети: +%.4f за %d сделок сети", income, trades_n)
    if undelivered:
        partner.forget_seen(db, "portal", undelivered)
    return sent


# ── опрос MT5 ─────────────────────────────────────────────────────────────

async def _send_id(bot: Bot, chat_id, text: str, markup=None) -> int | None:
    """send(), но вместо исключения — None: для partner.announce_once."""
    try:
        return (await send(bot, chat_id, text, markup)).message_id
    except Exception as e:
        log.warning("не доставил уведомление %s: %s", chat_id, e)
        return None


async def _edit_notice(bot: Bot, chat_id, message_id: int, text: str, markup=None) -> bool:
    """Поправить отправленное уведомление: уточнились подробности события."""
    try:
        await bot.edit_message_text(clip(text), chat_id=int(chat_id), message_id=int(message_id),
                                    reply_markup=markup or DASHBOARD_BTN)
        return True
    except TelegramBadRequest as e:
        if "not modified" in str(e):
            return True
        log.warning("не поправил уведомление %s/%s: %s", chat_id, message_id, e)
    except Exception as e:
        log.warning("не поправил уведомление %s/%s: %s", chat_id, message_id, e)
    return False


HALVES_KEEP = 10        # сколько последних одиноких половин реинвеста помнить


def remember_reinvest_half(db, owner, acc: dict, row: dict, message_id: int,
                           feed_key: str) -> None:
    """Половину реинвеста показали без пары — запомнить, где это сообщение.

    Пара придёт следующим кругом (агент прислал половины разными пачками),
    и тогда это сообщение правится до общего вида вместо второго.
    """
    key = f"reinvest_half:{owner}:{acc['login']}"
    try:
        items = json.loads(kv_get(db, key) or "[]")
    except (TypeError, ValueError):
        items = []
    items.append({"ticket": row["ticket"], "half": trades.reinvest_half(row),
                  "t": row["time"].isoformat(), "msg": message_id, "feed": feed_key})
    kv_set(db, key, json.dumps(items[-HALVES_KEEP:]))


async def merge_reinvest_half(bot: Bot, db, acc: dict, row: dict, cur: str) -> bool:
    """Вторая половина реинвеста, первая уже показана отдельно: поправить то
    сообщение до общего «профит → капитал» и не слать второе. False — пары
    среди показанных нет (или сообщение не поправить), шлём как обычно.
    """
    owner = acc["owner"]
    key = f"reinvest_half:{owner}:{acc['login']}"
    try:
        items = json.loads(kv_get(db, key) or "[]")
    except (TypeError, ValueError):
        return False
    half = trades.reinvest_half(row)
    for item in items:
        try:
            moment = datetime.fromisoformat(item["t"])
        except (KeyError, TypeError, ValueError):
            continue
        if item.get("half") in (None, half) or not trades.same_moment(moment, row["time"]):
            continue
        near = timedelta(seconds=trades.REINVEST_PAIR_SECONDS)
        first = next((r for r in trades.fetch(moment - near, moment + near)
                      if r["ticket"] == item["ticket"]), None)
        if first is None:
            return False
        adjust, upgrade = (first, row) if half == "upgrade" else (row, first)
        text, title, body = trades.fmt_account_event(acc, adjust, cur, pair=upgrade)
        if not text or not await _edit_notice(bot, owner, item["msg"], text):
            return False
        partner.update_notification(db, owner, item["feed"], title, body,
                                    trades.event_kind(adjust))
        kv_set(db, key, json.dumps([i for i in items if i is not item]))
        return True
    return False


async def poll_mt5(bot: Bot, db) -> int:
    """Обходит счета всех пользователей: каждому уходят только его сделки."""
    sent = 0
    for acc in accounts.dedup(accounts.load()):
        owner = acc["owner"]
        if not acc.get("enabled", True):
            continue

        # молчащий бот выглядит как «сделок нет» — предупреждаем, если терминал
        # не отвечает долго, но пишем об этом один раз, а не каждый круг
        # ключи по логину, а не по имени: имя счёта можно переименовать, и тогда
        # бот забыл бы, до какой сделки дошёл, и начал отсчёт заново
        fail_key = f"mt5_fails:{owner}:{acc['login']}"
        if not connect(acc):
            fails = int(kv_get(db, fail_key, 0)) + 1
            kv_set(db, fail_key, fails)
            if fails == MT5_ALERT_AFTER:
                try:
                    await send(bot, owner, no_mt5(acc))
                except Exception as e:
                    log.warning("не доставил предупреждение %s: %s", owner, e)
            continue
        if int(kv_get(db, fail_key, 0)) >= MT5_ALERT_AFTER:
            try:
                await send(bot, owner, f"✅ <b>{html.escape(acc['name'])}</b>: "
                                       f"связь с терминалом восстановлена.")
            except Exception:
                pass
        kv_set(db, fail_key, 0)

        key = f"mt5_last_ticket:{owner}:{acc['login']}"
        last = int(kv_get(db, key, 0))
        if not last:  # первый запуск — историю не пересылаем
            kv_set(db, key, trades.last_ticket())
            log.info("%s/%s: запомнил историю, уведомления пойдут с новых сделок",
                     owner, acc["name"])
            continue

        cur = trades.currency()
        rows = trades.since_ticket(last)
        # переводы между стратегией и балансом Tag Markets у своих счетов
        # видит и вебхук портала — о них сообщает тот, кто узнал первым
        operator = str(os.getenv("TELEGRAM_CHAT_ID", "")).strip()
        cabinet = str(acc.get("cabinet") or "").strip() \
            if operator and str(owner) == operator else ""
        skip_ticket = None      # вторая половина реинвеста, уже показанная с первой
        for i, row in enumerate(rows):
            # контекст trades общий на процесс и переключается любым корутином
            # во время await: возвращаем свой счёт перед расчётами строки
            trades.use(acc)
            if row["ticket"] == skip_ticket:
                kv_set(db, key, row["ticket"])
                continue

            # реинвест приходит парой строк одним моментом: Adjust списывает
            # из профита, Upgrade тут же кладёт то же самое в капитал. Раньше
            # это были два отдельных, спорящих друг с другом уведомления.
            # Ищем пару в окне соседних строк, а не строго следующую: тикеты
            # не гарантируют порядок при равном времени (Upgrade бывает и
            # раньше Adjust), и между ними может затесаться третья сделка.
            # Время сравниваем окном (trades.same_moment): половины бывают
            # разнесены на секунду, и тогда приходили два сообщения
            half = trades.reinvest_half(row)
            pair = None
            if half:
                for nxt in rows[i + 1:i + 4]:
                    other = trades.reinvest_half(nxt)
                    if (other and other != half
                            and trades.same_moment(nxt["time"], row["time"])):
                        pair = nxt
                        skip_ticket = nxt["ticket"]
                        break
            # текст реинвеста строится от Adjust, Upgrade — его пара
            main, pair = (pair, row) if pair is not None and half == "upgrade" else (row, pair)

            # курсор двигаем всегда: выключенный тип уведомлений не должен
            # копиться и вывалиться пачкой, когда его снова включат
            kind = trades.event_kind(main)
            if not accounts.notifies(acc, kind):
                kv_set(db, key, row["ticket"])
                continue

            if row["is_opening"]:   # про вход не пишем — интересен результат
                kv_set(db, key, row["ticket"])
                continue

            # еженедельное удержание доли брокера (PF Deduction) — не событие:
            # 30% уже вычтены из каждой сделки, общая сумма видна в движениях
            if row["is_balance"] and trades.is_perf_fee(row):
                kv_set(db, key, row["ticket"])
                continue

            # половины реинвеста разъехались между кругами опроса (агент
            # прислал их разными пачками): первую уже показали отдельно —
            # доводим то сообщение до общего вида, второго не шлём
            if half and pair is None and await merge_reinvest_half(bot, db, acc, row, cur):
                kv_set(db, key, row["ticket"])
                continue

            trades.use(acc)         # выше был await — контекст мог уйти на чужой счёт
            day_net = day_count = total_net = None
            if row["is_closing"]:
                # день берём у самой сделки, а не текущий: уведомления приходят
                # пачкой после включения терминала, и для вчерашней сделки
                # выборка за сегодня пуста — в уведомлении стояло «+0.00 (0 сделок)»
                today = trades.summary(trades.fetch(*day_bounds(row["time"].date())))
                day_net, day_count = today["total"], today["count"]
                total_net = trades.mine(trades.summary(
                    trades.fetch(datetime(2000, 1, 1), trades.clock()))["total"])

            # Шапка как в карточке счёта: сверху стратегия, ниже владелец и
            # номер (см. trades.fmt_account_event)
            text, title, body = trades.fmt_account_event(acc, main, cur, day_net, day_count,
                                                         total_net, pair=pair)
            if not text:            # форматтер решил, что писать не о чем
                kv_set(db, key, row["ticket"])
                continue
            feed_key = f"trade:{acc['login']}:{row['ticket']}"
            markup = trade_notification_buttons() if kind == "trades" else DASHBOARD_BTN

            cents = round(trades.wallet_transfer(main) * 100) if cabinet else 0
            if cents:
                status = await partner.announce_once(
                    db, cabinet, cents, main["time"], "mt5", True, text,
                    (kind, feed_key, title, body), str(owner),
                    functools.partial(_send_id, bot, owner, markup=markup),
                    functools.partial(_edit_notice, bot),
                    ref=f"{acc['login']}:{main['ticket']}")
                kv_set(db, key, row["ticket"])
                if status == "failed":
                    continue
                if status == "sent":
                    sent += 1
                    await asyncio.sleep(0.05)
                continue

            partner.record_notification(db, owner, feed_key, kind, title, body)
            telegram_delivered = False
            try:
                msg = await send(bot, owner, text, markup)
                telegram_delivered = True
            except Exception as e:
                log.warning("не доставил уведомление %s: %s", owner, e)
            # Курсор сделок двигаем обязательно: даже если Telegram временно недоступен,
            # событие уже записано в notifications для приложения и Firebase,
            # и опрос не должен намертво зависать на одной сделке.
            kv_set(db, key, row["ticket"])
            if half and telegram_delivered:
                remember_reinvest_half(db, owner, acc, row, msg.message_id, feed_key)
            if telegram_delivered:
                sent += 1
                await asyncio.sleep(0.05)
    return sent


# ── добавление счёта прямо из чата ────────────────────────────────────────

DEFAULT_SERVER = os.getenv("DEFAULT_SERVER", "TMFinancials-Server")
DEFAULT_MULTIPLIER = float(os.getenv("AMPLIFY_MULTIPLIER", 24))
NAME_LIMIT = 48         # название стратегии — как в Mini App (bounded_text(..., 48))


class SetBase(StatesGroup):
    amount = State()


class AddAcc(StatesGroup):
    cabinet = State()
    holder = State()
    name = State()
    login = State()
    password = State()


class Rename(StatesGroup):
    name = State()


class Invite(StatesGroup):
    pick = State()


class PartnerLink(StatesGroup):
    value = State()


class Broadcast(StatesGroup):
    text = State()


CANCEL = InlineKeyboardMarkup(inline_keyboard=[
    [InlineKeyboardButton(text="Отмена", callback_data="cancel")]])

async def finish_add(bot: Bot, chat_id, owner, data: dict) -> str:
    """Сохраняет счёт и проверяет, что в него удаётся войти."""
    from account_lock import locked
    import store as account_store
    acc = {"owner": owner, "cabinet": data.get("cabinet", ""), "holder": data.get("holder", ""),
           "name": data["name"], "login": int(data["login"]),
           "password": data["password"], "server": data["server"],
           "terminal": trades.TERMINAL, "multiplier": DEFAULT_MULTIPLIER}
    try:
        with locked(accounts.PATH):
            existing = [a for a in accounts.load() if int(a["login"]) == acc["login"]]
            if any(str(a["owner"]) != str(owner) for a in existing):
                return "Этот счёт уже подключён. Попроси владельца прислать приглашение для доступа."
            if not trades.HAS_MT5 and not existing:
                connection = account_store.open_db()
                try:
                    if account_store.get_state(connection, acc["login"]):
                        return "Для повторного подключения этого счёта обратись к владельцу бота."
                finally:
                    connection.close()
            accounts.add(acc)
    except ValueError as e:
        return f"❌ {html.escape(str(e))}"

    await bot.send_message(chat_id, "🔑 Проверяю вход в счёт…")
    ok = connect(acc)   # не в потоке: connect меняет общий контекст trades
    if not ok:
        accounts.remove(acc["name"], owner)
        return ("❌ Войти не удалось — счёт удалён из настроек.\n"
                "Проверь номер счёта, пароль и имя сервера и попробуй снова.")
    # имя счёта ввёл человек, сервер и валюту прислал терминал — в HTML-ответе
    # всё это экранируем, иначе «<» или «&» роняли сообщение целиком
    name = html.escape(acc["name"])

    a = trades.account()
    if not acc["holder"] and getattr(a, "name", ""):
        # если бот работает напрямую с MT5 (без сервера-посредника), имя
        # владельца можно взять из профиля счёта — там, где сервер работает
        # через store.py, у _Account такого поля нет, и holder уже спрошен
        # текстом на шаге AddAcc.holder
        accounts.update(acc["name"], owner, holder=a.name)

    if not a:
        # ни одна агентская машина сейчас не отвечает (обе выключены, или
        # опрос ещё не дошёл до этого счёта — цикл раз в 15 секунд) — счёт
        # уже сохранён, но падать на a.login/a.currency было бы AttributeError,
        # и пользователь решил бы, что счёт вообще не добавился
        _background(_await_first_sync(bot, chat_id, owner, acc))
        return (f"✅ <b>Счёт {name} добавлен</b>\n{trades.THIN}\n"
                f"Номер <b>{acc['login']}</b>\n"
                f"<i>{html.escape(acc['server'])}</i>\n\n"
                f"⏳ <i>Данные ожидаются через некоторое время — ни одна машина "
                f"с терминалом сейчас не на связи. Мы вас уведомим.</i>")

    my = trades.capital()       # реальные деньги, не торговый баланс ×плечо
    return (f"✅ <b>Счёт {name} добавлен</b>\n{trades.THIN}\n"
            f"Номер <b>{a.login}</b>\n"
            f"Мои деньги <b>{my:.2f} {html.escape(a.currency)}</b>\n"
            f"<i>{html.escape(a.server)}</i>\n\nУведомления по нему пойдут с ближайшей сделки.")


AWAIT_FIRST_SYNC_TIMEOUT = int(os.getenv("AWAIT_FIRST_SYNC_TIMEOUT", 300))


async def _await_first_sync(bot: Bot, chat_id, owner, acc: dict) -> None:
    """Ждёт, пока агент впервые пришлёт состояние нового счёта, и сообщает.

    Опрос идёт раз в 15 секунд на стороне агента — здесь просто поглядываем
    на store.get_state() тем же интервалом, не дёргая терминал напрямую.

    Задача живёт до AWAIT_FIRST_SYNC_TIMEOUT и не привязана к жизни счёта —
    если его успеют удалить (или отдать другому владельцу тем же login через
    share()) до того, как агент впервые отзовётся, замыкание всё ещё держит
    старые owner/acc. На каждом круге проверяем счёт заново по имени и
    владельцу — если его больше нет, тихо прекращаем: слать «на связи» или
    «нет связи» про несуществующий счёт (или про чужие данные, пришедшие для
    того же login под новым владельцем) было бы неверным адресатом.
    """
    deadline = trades.clock() + timedelta(seconds=AWAIT_FIRST_SYNC_TIMEOUT)
    while trades.clock() < deadline:
        await asyncio.sleep(15)
        if not accounts.by_name(acc["name"], owner):
            return      # счёт удалили, пока ждали — уведомлять больше некого
        try:
            trades.use(acc)
            a = trades.account()
        except Exception:
            a = None
        if a:
            my = trades.capital()
            try:
                await send(bot, owner,
                          f"📡 <b>Счёт {html.escape(acc['name'])} на связи</b>\n{trades.THIN}\n"
                          f"Номер <b>{a.login}</b>\n"
                          f"Мои деньги <b>{my:.2f} {html.escape(a.currency)}</b>\n"
                          f"<i>{html.escape(a.server)}</i>\n\n"
                          f"Уведомления по нему пойдут с ближайшей сделки.")
            except Exception as e:
                log.warning("не доставил уведомление о первом синке %s: %s", owner, e)
            return
    if not accounts.by_name(acc["name"], owner):
        return          # удалили ровно на последнем круге — тайм-аут не про что слать
    try:
        await send(bot, owner,
                  f"⚠️ <b>{html.escape(acc['name'])}: всё ещё нет связи</b>\n{trades.THIN}\n"
                  f"Ни одна машина с терминалом не ответила за "
                  f"{AWAIT_FIRST_SYNC_TIMEOUT // 60} мин. Счёт остался в настройках — "
                  f"данные подтянутся сами, когда терминал будет доступен.")
    except Exception as e:
        log.warning("не доставил предупреждение о тайм-ауте %s: %s", owner, e)


# ── запуск ────────────────────────────────────────────────────────────────

WELCOME = (
    "<b>👋 Бот TagMarkets</b>\n" + trades.THIN + "\n"
    "Присылаю каждую сделку по счёту MT5 и события партнёрского кабинета, "
    "и показываю отчёты за любой период.\n\n"
    "<b>Отчёты — кнопками ниже</b>, либо командами:\n"
    "/today · /yesterday · /week · /month · /all\n\n"
    "<b>Другое:</b>\n"
    "/status — мои вложения и открытые позиции\n"
    "/day 05.08.2026 — за конкретный день\n"
    "/since 22.07.2026 — с даты по сегодня\n"
    "/period 01.08.2026 11.08.2026 — свой диапазон\n"
    "/check — проверить партнёрский API сейчас\n\n"
    "<i>Главная цифра в отчёте — заработок только за счёт сделок, "
    "с учётом свопов, комиссий и платы платформы. Пополнения в неё не входят — "
    "они показаны отдельно в блоке «Баланс счёта».</i>"
)


def hide(proxy: str) -> str:
    """Прокси без логина и пароля — такое не стыдно писать в лог."""
    return proxy.split("@")[-1] if proxy else "напрямую"


async def works(token: str, proxy: str) -> bool:
    """Отвечает ли Telegram через этот прокси."""
    probe = Bot(token, session=AiohttpSession(proxy=proxy) if proxy else None)
    try:
        await probe.me()
        return True
    except Exception as e:
        log.warning("прокси %s не годится: %s", hide(proxy), e)
        return False
    finally:
        await probe.session.close()


async def pick_proxy(token: str, setting: str) -> str | None:
    """Первый прокси из списка, через который Telegram отвечает.

    Прокси отваливаются молча — служба остаётся «активной», а бот при этом
    глухой. Поэтому проверяем связь до запуска и берём рабочий.
    """
    options = [p.strip() for p in setting.split(",") if p.strip()] or [""]
    for proxy in options:
        if await works(token, proxy):
            log.info("Telegram через %s", hide(proxy))
            return proxy or None
    log.error("ни один прокси не отвечает (%d шт.) — работаю вслепую, "
              "перезапущусь, когда появится связь", len(options))
    return options[0] or None


async def main():
    token, chat_id = os.environ["TELEGRAM_BOT_TOKEN"], os.getenv("TELEGRAM_CHAT_ID", "")

    # Telegram недоступен из некоторых сетей (например, с серверов в России) —
    # тогда весь его трафик пускаем через прокси: TELEGRAM_PROXY в .env,
    # вида socks5://user:pass@host:port. Можно перечислить несколько через
    # запятую: прокси умирают молча, и один запасной спасает бота от простоя
    proxy = await pick_proxy(token, os.getenv("TELEGRAM_PROXY", ""))
    session = AiohttpSession(proxy=proxy) if proxy else None
    bot = Bot(token, session=session,
              default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    mini_url = os.getenv("MINI_APP_URL", "").strip()
    if mini_url.startswith("https://"):
        try:
            await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(
                text="Open TagMarket", web_app=WebAppInfo(url=mini_url)))
        except Exception:
            log.exception("не обновил кнопку Mini App; продолжаю работу бота")
    db = open_db()
    global _bot_db
    _bot_db = db

    # доступ открыт всем: у каждого свои счета, чужих он не видит.
    # ALLOWED_USERS в .env оставляет бота личным, если однажды понадобится.
    allowed = {x.strip() for x in os.getenv("ALLOWED_USERS", "").split(",") if x.strip()}

    # общего демо-счёта больше нет: копии, заведённые раньше, убираем у всех
    if removed := accounts.purge_demo():
        log.info("общий демо-счёт убран у пользователей: %d записей", removed)

    def invite_token(event) -> str:
        """Токен из ссылки t.me/бот?start=ТОКЕН, если это она."""
        msg = getattr(event, "message", None)
        text = getattr(msg, "text", "") or ""
        parts = text.split(maxsplit=1)
        return parts[1].strip() if len(parts) == 2 and parts[0] in ("/start", "/help") else ""

    @dp.update.outer_middleware()
    async def only_allowed(handler, event, data):
        user = data.get("event_from_user")
        uid = str(getattr(user, "id", ""))
        token = invite_token(event)
        # ушедший заходит только по новому приглашению — флаг «left» сильнее
        # списка в .env, иначе команда отключения не работала бы для своих
        if kv_get(db, f"left:{uid}") == "1" and not (token and invite_get(db, token)):
            return
        # гость по ссылке проходит наравне со списком в .env: сам переход по
        # приглашению и есть выдача доступа, иначе первое же /start отбилось бы
        ok = (not allowed or uid in allowed or kv_get(db, f"guest:{uid}") == "1"
              or (token and invite_get(db, token)))
        if not ok:
            log.warning("отклонён запрос: id=%s (%s)",
                        getattr(user, "id", "?"), getattr(user, "username", ""))
            # на явную попытку входа — ответить, а не молчать; на всё
            # остальное (случайные сообщения от посторонних) — тишина,
            # чтобы не превращать бота в отвечающего кому попало
            msg = getattr(event, "message", None)
            text = (getattr(msg, "text", "") or "").split(maxsplit=1)[0].lower()
            if msg is not None and text in ("/start", "/help"):
                try:
                    await bot.send_message(
                        msg.chat.id,
                        "🔒 <b>Доступ закрыт</b>\n" + trades.THIN +
                        "\nЭтот бот работает только по приглашениям.\n"
                        "Попроси у администратора ссылку-приглашение и перейди по ней.",
                        parse_mode="HTML")
                except Exception as e:
                    log.warning("не ответил на отклонённый /start: %s", e)
            return
        return await handler(event, data)

    async def swap(cb: CallbackQuery, text: str, markup):
        """Меняем сообщение на месте, чтобы чат не засорялся.

        Молча глотаем только «message is not modified» — тот же экран, это
        нормально. Раньше глотались любые отказы: битая разметка, слишком
        старое сообщение — и кнопка просто «ничего не делала», без следа в
        логе. Теперь такой экран приходит новым сообщением.
        """
        try:
            await cb.message.edit_text(clip(text), reply_markup=markup)
        except TelegramBadRequest as e:
            if "not modified" in str(e).lower():
                return
            log.warning("не обновил сообщение на месте (%s) — присылаю новым", e)
            try:
                await send(bot, cb.message.chat.id, text, markup or NO_BUTTONS, track=False)
            except Exception as again:
                log.error("не отправил экран и новым сообщением: %s", again)

    @dp.message(Command("start", "help"))
    async def start(msg: Message, command: CommandObject = None):
        token = (command.args or "").strip() if command else ""
        if token == "login":                    # кнопка «Запросить код» в приложении для Android
            await send_app_code(msg)
            return
        invited = False
        if token:
            invited = await accept_invite(msg, token)
        if invited:
            return
        personal = any(not a.get("shared_by")
                       for a in accounts.load(msg.from_user.id))
        if not personal and kv_get(db, f"guest:{msg.from_user.id}") == "1":
            await send(bot, msg.chat.id, onboarding_message(db, msg.from_user.id),
                       onboarding_buttons(mini_url, db, msg.from_user.id), track=False)
            return
        text, kb = dashboard(msg.from_user.id)
        await send(bot, msg.chat.id, text, kb, track=False)

    async def accept_invite(msg: Message, token: str) -> bool:
        """Принять приглашение: открыть доступ и скопировать счета из ссылки."""
        uid = msg.from_user.id
        verdict, inv = invite_check(db, uid, token, allowed)
        if verdict == "own":
            return False                          # это своя же ссылка — просто открыть бота
        if verdict == "bad":
            await send(bot, msg.chat.id, "🔗 Ссылка недействительна.")
            return
        if verdict == "known":
            # ссылку не тратим: она ждёт незарегистрированного человека
            mine = len(accounts.load(uid))
            await send(bot, msg.chat.id,
                       "👌 <b>Ты уже зарегистрирован</b>\n" + trades.THIN +
                       "\nПовторная регистрация не нужна: доступ у тебя есть, "
                       + (f"счета на месте (их {mine}). " if mine else "") +
                       "Ничего нового по этой ссылке не добавлено.")
            return
        if verdict == "burned":
            await send(bot, msg.chat.id,
                       "🔗 <b>Ссылка уже использована</b>\n" + trades.THIN +
                       "\nПриглашение одноразовое и рассчитано на одного человека. "
                       "Попроси новое.")
            return

        who = msg.from_user.username or msg.from_user.full_name or str(uid)
        kv_set(db, f"guest:{uid}", "1")
        kv_del_exact(db, f"left:{uid}")     # вернулся по приглашению — доступ открыт
        # запоминаем, кто и от кого — иначе в «Гостях» будут одни номера
        kv_set(db, f"guest_name:{uid}", who)
        kv_set(db, f"guest_by:{uid}", inv["owner"])
        kv_set(db, f"guest_since:{uid}", trades.clock().isoformat())
        inv["uses"] = inv.get("uses", 0) + 1
        if inv["uses"] >= inv.get("max_uses", 1):
            inv["revoked"] = True           # одноразовая: сгорает сразу после входа
        invite_save(db, token, inv)

        wanted = invite_logins(inv)
        added = accounts.share(wanted, inv["owner"], uid) if wanted else []

        what = ("Вам открыты счета: <b>" + html.escape(", ".join(added)) + "</b>\n\n" if added else "")
        await send(bot, msg.chat.id,
                   f"✅ <b>Приглашение принято</b>\n{trades.THIN}\n{what}"
                   + onboarding_message(db, uid), onboarding_buttons(mini_url, db, uid), track=False)

        # одноразовая ссылка сгорела — сразу выпускаем следующую с теми же
        # счетами. Личная остаётся прежней и продолжает работать
        if inv.get("personal"):
            tail = "Твоя ссылка остаётся прежней."
        else:
            nxt = invite_new(db, inv["owner"], wanted)
            link = f"https://t.me/{(await bot.me()).username}?start={nxt}"
            tail = f"Ссылка использована. Новая готова:\n<code>{link}</code>"

        try:    # хозяин ссылки должен знать, кто ею воспользовался
            await send(bot, inv["owner"],
                       f"🔗 <b>По твоей ссылке зашёл</b> {html.escape(str(who))}\n"
                       + (f"Получил счета:\n{html.escape(describe(added, uid))}" if added
                          else "Без счетов — только доступ к боту.")
                       + f"\n{trades.THIN}\n{tail}")
        except Exception as e:
            log.warning("не уведомил владельца ссылки: %s", e)
        return True

    @dp.callback_query(F.data.startswith("restart:"))
    async def restart_terminal(cb: CallbackQuery):
        login = int(cb.data.split(":", 1)[1])
        acc = next((a for a in accounts.load(cb.from_user.id)
                    if int(a["login"]) == login), None)
        if not acc or acc.get("shared_by"):
            await cb.answer("Счёт не найден", show_alert=True)
            return False
        await cb.answer("Отправляю команду…")
        # проверяем, выходил ли агент на связь недавно — иначе команду принять некому
        import store as _store
        st = _store.get_state(_store.open_db(), login)
        fresh = st and st.get("synced") and \
            (utcnow() - datetime.fromisoformat(st["synced"])).total_seconds() < TERMINAL_STALE
        _store.set_command(_store.open_db(), login, "restart_terminal")
        # флаг по владельцу: вотчдог следит за кабинетом целиком, а не за счётом
        kv_set(db, f"restart_asked:{acc['owner']}", "1")
        if fresh:
            msg = ("🔄 Команда отправлена. Агент на связи — терминал перезапустится "
                   "в течение ~20 секунд, после чего придёт «Связь восстановлена».")
        else:
            msg = ("🔄 Команда поставлена в очередь.\n\n<b>Но агент сейчас не на связи</b> — "
                   "значит выключен ПК или остановлен сам агент, и принять команду некому.\n"
                   "• Если ПК <b>выключен</b> — включи его, всё поднимется само.\n"
                   "• Если ПК <b>включён</b> — агент перезапустится сторожем в течение "
                   "2–3 минут, либо запусти его в пульте <code>TagMarkets.bat</code>.")
        await cb.message.answer(msg)

    @dp.callback_query(F.data == "dash")
    async def dash_cb(cb: CallbackQuery, state: FSMContext):
        await cb.answer()
        await state.clear()
        text, kb = dashboard(cb.from_user.id)
        await swap(cb, text, kb)

    @dp.callback_query(F.data.startswith("cab:") & ~F.data.regexp(r"^cab:[^:]+$"))
    async def cabinet_cb(cb: CallbackQuery):
        await cb.answer()
        _, cabinet, per = cb.data.split(":", 2)
        text, kb = cabinet_view(cb.from_user.id, cabinet, per)
        await swap(cb, text, kb)

    @dp.callback_query(F.data.startswith("acc:"))
    async def account_cb(cb: CallbackQuery):
        await cb.answer()
        _, login, per = cb.data.split(":", 2)
        text, kb = account_view(cb.from_user.id, int(login), per)
        await swap(cb, text, kb)

    @dp.message(Command("today", "yesterday", "week", "lastweek", "month", "all"))
    async def report_cmd(msg: Message, command: CommandObject):
        me = msg.from_user.id
        who = (command.args or "").strip() or None
        await send(bot, msg.chat.id, build_report(command.command, who, me),
                   menu(command.command, who, me))

    @dp.callback_query(F.data.startswith("rep:"))
    async def report_button(cb: CallbackQuery):
        await cb.answer()
        me = cb.from_user.id
        parts = cb.data.split(":")
        name = parts[1]
        who = parts[2] if len(parts) > 2 else None
        await swap(cb, build_report(name, who, me), menu(name, who, me))

    def ranged(title: str, a: datetime, b: datetime, subtitle: str,
               who: str = None, owner=None) -> str:
        """Отчёт за произвольный отрезок для выбранного счёта."""
        acc = pick_account(who, owner)
        if not acc:
            return NO_ACCOUNTS
        if not connect(acc):
            return no_mt5(acc)
        report = trades.fmt_report(title, trades.fetch(a, b), trades.currency(), subtitle, a, until=b,
                                   with_deals=True)
        return f"🏷 <b>{html.escape(acc['name'])}</b>\n{trades.fmt_head(trades.currency())}\n\n{report}"

    @dp.callback_query(F.data == "cfg")
    async def cfg_root(cb: CallbackQuery, state: FSMContext):
        await cb.answer()
        await state.clear()
        text, kb = settings_menu(cb.from_user.id, db)
        await swap(cb, text, kb)

    @dp.callback_query(F.data.startswith("cfg:cab:"))
    async def cfg_cabinet(cb: CallbackQuery):
        await cb.answer()
        await swap(cb, *cabinet_settings(cb.from_user.id, cb.data.split(":", 2)[2], db))

    @dp.callback_query(F.data.startswith("cfg:acc:"))
    async def cfg_account(cb: CallbackQuery):
        await cb.answer()
        text, kb = account_menu(cb.data.split(":", 2)[2], cb.from_user.id)
        await swap(cb, text, kb)

    @dp.callback_query(F.data.startswith("cfg:tg:"))
    async def cfg_toggle(cb: CallbackQuery):
        # тип — после последнего двоеточия: в самом имени счёта оно тоже бывает
        head, code = cb.data.rsplit(":", 1)
        name = head.split(":", 2)[2]
        kind = TOGGLE_KINDS.get(code, code)
        if kind not in TOGGLE_CODES:
            await cb.answer("Неизвестная настройка", show_alert=True)
            return
        try:
            value = accounts.toggle(name, cb.from_user.id, kind)
        except ValueError as e:
            await cb.answer(str(e), show_alert=True)
            return
        await cb.answer("включено" if value else "выключено")
        text, kb = account_menu(name, cb.from_user.id)
        await swap(cb, text, kb)

    @dp.callback_query(F.data.startswith("cfg:del:"))
    async def cfg_delete_ask(cb: CallbackQuery):
        await cb.answer()
        name = cb.data.split(":", 2)[2]
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🗑 Да, удалить", callback_data=f"cfg:delyes:{name}")],
            [InlineKeyboardButton(text="◀️ Отмена", callback_data=f"cfg:acc:{name}")]])
        await swap(cb, f"Удалить счёт <b>{html.escape(name)}</b>?\n\n"
                       f"<i>Сам торговый счёт у брокера не пострадает — "
                       f"бот просто перестанет его показывать.</i>", kb)

    @dp.callback_query(F.data.startswith("cfg:delyes:"))
    async def cfg_delete(cb: CallbackQuery):
        name = cb.data.split(":", 2)[2]
        ok = accounts.remove(name, cb.from_user.id)
        await cb.answer("удалён" if ok else "не найден")
        text, kb = settings_menu(cb.from_user.id, db)
        await swap(cb, text, kb)

    @dp.callback_query(F.data.startswith("cfg:moves:"))
    async def cfg_money_moves(cb: CallbackQuery):
        name = cb.data.split(":", 2)[2]
        acc = accounts.by_name(name, cb.from_user.id)
        if not acc:
            await cb.answer("Счёт не найден", show_alert=True)
            return
        await cb.answer()
        if not connect(acc):
            await swap(cb, no_mt5(acc), account_menu(name, cb.from_user.id)[1])
            return
        text = trades.fmt_money_moves(trades.currency())
        await swap(cb, f"🏷 <b>{html.escape(name)}</b>\n{text}",
                   InlineKeyboardMarkup(inline_keyboard=[[
                       InlineKeyboardButton(text="↩︎ Назад",
                                            callback_data=f"cfg:acc:{name}")]]))

    @dp.callback_query(F.data.startswith("cfg:base:"))
    async def cfg_base_ask(cb: CallbackQuery, state: FSMContext):
        await cb.answer()
        name = cb.data.split(":", 2)[2]
        await state.set_state(SetBase.amount)
        await state.update_data(name=name)
        await cb.message.answer(
            f"💰 <b>{html.escape(name)}</b>\n{trades.THIN}\n"
            f"Впиши <b>Invested</b> с карточки стратегии в портале — "
            f"это твой чистый вложенный капитал. Например <code>2500</code>\n\n"
            f"<i>С ним бот посчитает деньги точно: капитал плюс удержанная прибыль "
            f"(её на плечо не делит). Без него — приблизительно.</i>", reply_markup=CANCEL)

    @dp.message(SetBase.amount)
    async def cfg_base_set(msg: Message, state: FSMContext):
        name = (await state.get_data()).get("name")
        await state.clear()
        try:
            amount = float((msg.text or "").strip().replace(",", ".").replace("$", "").strip())
        except ValueError:
            await msg.answer("Нужно число, например <code>2470</code>. Попробуй ещё раз.")
            return

        me = msg.from_user.id
        acc = accounts.by_name(name, me)
        if not acc or acc.get("shared_by"):
            await msg.answer("Капитал этого счёта недоступен для изменения.")
            return False
        if not math.isfinite(amount) or not 0 <= amount <= 1e12:
            await msg.answer("Нужна конечная неотрицательная сумма.")
            return False
        accounts.update(name, me, base=amount, base_at=trades.clock().isoformat())
        text, kb = account_menu(name, me)
        await send(bot, msg.chat.id,
                   f"✅ Записал: <b>{amount:.2f}</b> на {trades.clock():%d.%m %H:%M}.\n"
                   f"Дальше буду прибавлять к этой сумме результат сделок.", kb)

    @dp.callback_query(F.data.startswith("cfg:ren:"))
    async def cfg_rename_ask(cb: CallbackQuery, state: FSMContext):
        await cb.answer()
        name = cb.data.split(":", 2)[2]
        acc = accounts.by_name(name, cb.from_user.id) or {}
        await state.set_state(Rename.name)
        await state.update_data(old=name)
        now = acc.get("strategy") or name
        await cb.message.answer(
            f"Новое название стратегии <b>{html.escape(now)}</b>?\n"
            f"<i>Владелец счёта останется прежним.</i>", reply_markup=CANCEL)

    @dp.message(Rename.name)
    async def cfg_rename(msg: Message, state: FSMContext):
        old = (await state.get_data()).get("old")
        await state.clear()
        wanted = (msg.text or "").strip()
        if len(wanted) > NAME_LIMIT:
            await msg.answer(f"❌ Название длиннее {NAME_LIMIT} символов — сократи его.")
            return
        try:
            new_name = accounts.rename(old, msg.from_user.id, wanted)
        except ValueError as e:
            await msg.answer(f"❌ {html.escape(str(e))}")
            return
        text, kb = settings_menu(msg.from_user.id, db)
        await send(bot, msg.chat.id,
                   f"✅ Стратегия теперь <b>{html.escape(wanted)}</b>\n"
                   f"<i>Счёт: {html.escape(new_name)}</i>")
        await send(bot, msg.chat.id, text, kb)

    @dp.message(Command("stop", "leave"))
    async def stop_ask(msg: Message):
        uid = msg.from_user.id
        if is_founder(uid):
            await send(bot, msg.chat.id,
                       "🛡 <b>Основателю нельзя отключить бота</b>\n" + trades.THIN +
                       "\nЭто твой бот: на нём держатся счета, приглашения и "
                       "уведомления остальных. Отключение недоступно даже с "
                       "подтверждением.")
            return
        accs = accounts.load(uid)
        links = len(invite_list(db, uid))
        what = [f"счетов: <b>{len(accs)}</b>"] if accs else []
        if links:
            what.append(f"ссылок будет отозвано: <b>{links}</b>")
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🗑 Да, отключить и стереть",
                                 callback_data="quit:yes"),
            InlineKeyboardButton(text="Отмена", callback_data="quit:no")]])
        await send(bot, msg.chat.id,
                   "⚠️ <b>Отключить бота на этом аккаунте?</b>\n" + trades.THIN +
                   ("\n" + " · ".join(what) + "\n" if what else "\n") +
                   "\nБудут стёрты все твои счета, настройки уведомлений и "
                   "история отслеживания. Уведомления перестанут приходить.\n\n"
                   "<i>Вернуться можно будет только по новому приглашению.</i>", kb)

    @dp.callback_query(F.data.startswith("quit:"))
    async def stop_confirm(cb: CallbackQuery):
        if cb.data == "quit:no":
            await cb.answer("Отменено")
            await swap(cb, "Отключение отменено — всё осталось как было.", None)
            return
        uid = cb.from_user.id
        if is_founder(uid):     # защита и здесь: кнопка могла остаться в старом чате
            await cb.answer("Основателю нельзя отключить бота", show_alert=True)
            return
        await cb.answer()
        gone = wipe_user(db, uid)
        await swap(cb, "👋 <b>Бот отключён</b>\n" + trades.THIN +
                       f"\nУдалено счетов: <b>{gone['accounts']}</b>. "
                       f"Данные стёрты, уведомления больше не придут.\n\n"
                       f"<i>Чтобы вернуться, попроси новое приглашение.</i>", None)
        if FOUNDER:     # основателю полезно знать, что кто-то ушёл
            who = cb.from_user.username or cb.from_user.full_name or uid
            try:
                await send(bot, int(FOUNDER),
                           f"👋 <b>{html.escape(str(who))}</b> отключил бота у себя "
                           f"(счетов удалено {gone['accounts']}).")
            except Exception as e:
                log.warning("не уведомил основателя об уходе: %s", e)

    @dp.callback_query(F.data == "cfg:update_alerts")
    async def cfg_update_alerts(cb: CallbackQuery):
        if not is_founder(cb.from_user.id):
            await cb.answer()
            return
        now_on = not update_alerts_on(db)
        kv_set(db, "update_alerts", "1" if now_on else "0")
        await cb.answer("Буду сообщать об обновлениях" if now_on else "Про обновления молчу")
        await swap(cb, *settings_menu(cb.from_user.id, db))

    @dp.callback_query(F.data == "cfg:bcast")
    async def cfg_bcast(cb: CallbackQuery):
        if not is_founder(cb.from_user.id):
            await cb.answer()
            return
        await cb.answer()
        await swap(cb, *bcast_menu(db))

    @dp.callback_query(F.data == "cfg:bcast:all")
    async def cfg_bcast_all(cb: CallbackQuery, state: FSMContext):
        if not is_founder(cb.from_user.id):
            await cb.answer()
            return
        await cb.answer()
        await state.set_state(Broadcast.text)
        await state.update_data(target="all")
        await cb.message.answer(
            "✏️ Пришли текст сообщения — уйдёт всем пользователям бота одним "
            "сообщением от твоего имени.", reply_markup=CANCEL)

    @dp.callback_query(F.data.startswith("cfg:bcast:to:"))
    async def cfg_bcast_to(cb: CallbackQuery, state: FSMContext):
        if not is_founder(cb.from_user.id):
            await cb.answer()
            return
        uid = cb.data.split(":", 3)[3]
        who = kv_get(db, f"guest_name:{uid}") or uid
        await cb.answer()
        await state.set_state(Broadcast.text)
        await state.update_data(target=uid)
        await cb.message.answer(
            f"✏️ Пришли текст сообщения для <b>{html.escape(str(who))}</b> — "
            f"перешлю от твоего имени.", reply_markup=CANCEL)

    @dp.message(Broadcast.text)
    async def cfg_bcast_send(msg: Message, state: FSMContext):
        if not is_founder(msg.from_user.id):
            await state.clear()
            return
        target = (await state.get_data()).get("target")
        await state.clear()
        body = (msg.text or "").strip()
        if not body:
            await msg.answer("Пустое сообщение — не отправляю.")
            return
        # рассылке и личному — разные шапки: «всем» человек читает как новость
        # сервиса, личное — как обращение к себе, и путать их не стоит
        head = "📣 <b>Объявление</b>" if target == "all" else "✉️ <b>Сообщение лично тебе</b>"
        out = f"{head}\n{trades.THIN}\n{html.escape(body)}"
        uids = [t for t, _ in all_guests(db)] if target == "all" else [target]
        ok = fail = 0
        for uid in uids:
            try:
                await send(bot, int(uid), out)
                ok += 1
            except Exception as e:
                fail += 1
                log.warning("рассылка: не доставил %s: %s", uid, e)
            await asyncio.sleep(0.05)
        report = f"✅ Отправлено: <b>{ok}</b>"
        if fail:
            report += f", не доставлено: <b>{fail}</b>"
        await send(bot, msg.chat.id, report)
        await send(bot, msg.chat.id, *settings_menu(msg.from_user.id, db))

    @dp.callback_query(F.data.startswith("wallet_reset:"))
    async def wallet_reset_confirm(cb: CallbackQuery):
        cabinet = cb.data.split(":", 1)[1]
        # тот же кабинет мог быть у нескольких счетов (гостевые копии) —
        # проверяем, что этот кабинет вообще принадлежит нажавшему, а не
        # просто угадан подменой callback_data
        owns = any(str(a.get("cabinet") or "") == cabinet
                  for a in accounts.load(cb.from_user.id))
        if not owns:
            await cb.answer("Это не твой кабинет", show_alert=True)
            return
        partner.wallet_reset(db, cabinet)
        await cb.answer("Баланс кошелька обнулён — копим заново с этого момента")
        text, kb = dashboard(cb.from_user.id)
        await swap(cb, text, kb)

    @dp.callback_query(F.data == "cfg:guests")
    async def cfg_guests(cb: CallbackQuery):
        await cb.answer()
        await swap(cb, *guests_view(db, cb.from_user.id))

    @dp.callback_query(F.data.startswith("cfg:guest:"))
    async def cfg_guest_card(cb: CallbackQuery):
        uid = cb.data.split(":", 2)[2]
        if str(kv_get(db, f"guest_by:{uid}")) != str(cb.from_user.id):
            await cb.answer("Это не твой гость", show_alert=True)
            return
        await cb.answer()
        await swap(cb, *guest_view(db, cb.from_user.id, uid))

    @dp.callback_query(F.data.startswith("cfg:guesttake:"))
    async def cfg_guest_take_expand(cb: CallbackQuery):
        uid = cb.data.split(":", 2)[2]
        if str(kv_get(db, f"guest_by:{uid}")) != str(cb.from_user.id):
            await cb.answer("Это не твой гость", show_alert=True)
            return
        await cb.answer()
        await swap(cb, *guest_view(db, cb.from_user.id, uid, expand_take=True))

    @dp.callback_query(F.data.startswith("cfg:take:"))
    async def cfg_take_back(cb: CallbackQuery):
        _, _, uid, login = cb.data.split(":", 3)
        if str(kv_get(db, f"guest_by:{uid}")) != str(cb.from_user.id):
            await cb.answer("Это не твой гость", show_alert=True)
            return
        # проверяем, что счёт действительно наш — чужой забрать нельзя
        if not any(int(a["login"]) == int(login) for a in accounts.load(cb.from_user.id)):
            await cb.answer("Этот счёт не твой", show_alert=True)
            return
        gone = accounts.remove_login(login, uid, shared_by=cb.from_user.id)
        await cb.answer(f"Забрал: {gone}" if gone else "У него уже нет этого счёта")
        if gone:
            log.info("владелец %s забрал счёт %s у гостя %s", cb.from_user.id, login, uid)
            try:    # человек не должен гадать, куда делся счёт
                await send(bot, int(uid),
                           f"↩︎ <b>Счёт больше не доступен</b>\n{trades.THIN}\n"
                           f"{html.escape(gone)}\n"
                           f"<i>Владелец забрал его обратно.</i>")
            except Exception as e:
                log.warning("не уведомил гостя %s: %s", uid, e)
        await swap(cb, *guest_view(db, cb.from_user.id, uid, expand_take=True))

    @dp.callback_query(F.data.startswith("cfg:takeall:"))
    async def cfg_take_cabinet(cb: CallbackQuery):
        _, _, uid, cabinet = cb.data.split(":", 3)
        if str(kv_get(db, f"guest_by:{uid}")) != str(cb.from_user.id):
            await cb.answer("Это не твой гость", show_alert=True)
            return
        # забираем все счета этого владельца — только те, что мои
        logins = [int(a["login"]) for a in accounts.in_cabinet(cb.from_user.id, cabinet)]
        gone = [name for login in logins
                if (name := accounts.remove_login(login, uid, shared_by=cb.from_user.id))]
        await cb.answer(f"Забрано счетов: {len(gone)}" if gone else "Забирать нечего")
        if gone:
            log.info("владелец %s забрал аккаунт %s (%d счетов) у гостя %s",
                     cb.from_user.id, cabinet, len(gone), uid)
            try:
                await send(bot, int(uid),
                           f"↩︎ <b>Счета больше не доступны</b>\n{trades.THIN}\n"
                           f"{html.escape(', '.join(gone))}\n"
                           f"<i>Владелец забрал их обратно.</i>")
            except Exception as e:
                log.warning("не уведомил гостя %s: %s", uid, e)
        await swap(cb, *guest_view(db, cb.from_user.id, uid, expand_take=True))

    @dp.callback_query(F.data.startswith("cfg:guestkill:"))
    async def cfg_guest_kill(cb: CallbackQuery):
        parts = cb.data.split(":", 3)
        uid = parts[2]
        btn_gen = parts[3] if len(parts) > 3 else ""
        if str(kv_get(db, f"guest_by:{uid}")) != str(cb.from_user.id):
            await cb.answer("Это не твой гость", show_alert=True)   # чужих не трогаем
            return
        cur_gen = hashlib.sha256((kv_get(db, f"guest_since:{uid}") or "").encode()).hexdigest()[:10]
        if btn_gen and btn_gen != cur_gen:
            await cb.answer("Кнопка устарела — откройте карточку гостя заново", show_alert=True)
            return
        who = kv_get(db, f"guest_name:{uid}") or uid
        try:
            removed = revoke_guest(db, cb.from_user.id, uid)
        except ValueError as error:
            await cb.answer(str(error), show_alert=True)
            return
        await cb.answer(f"{who}: доступ закрыт")
        try:    # человек должен понимать, почему бот замолчал
            await send(bot, int(uid),
                       "🚪 <b>Доступ к счетам отозван</b>\n" + trades.THIN +
                       "\nПригласивший закрыл доступ к своим счетам. "
                       "Ваши собственные счета и настройки сохранены.", NO_BUTTONS)
        except Exception as e:
            log.warning("не уведомил гостя %s об отзыве: %s", uid, e)
        log.info("гость %s убран владельцем %s (общих счетов %d)", uid, cb.from_user.id,
                 removed)
        await swap(cb, *guests_view(db, cb.from_user.id))

    @dp.callback_query(F.data == "cfg:invites")
    async def cfg_invites(cb: CallbackQuery):
        await cb.answer()
        me = await bot.me()
        await swap(cb, *invites_view(db, cb.from_user.id, me.username,
                                     me.supports_inline_queries))

    @dp.callback_query(F.data.startswith("cfg:invkill:"))
    async def cfg_invite_kill(cb: CallbackQuery):
        token = cb.data.split(":", 2)[2]
        inv = invite_get(db, token)
        if not inv or str(inv["owner"]) != str(cb.from_user.id):
            await cb.answer("Ссылка не найдена", show_alert=True)
            return
        inv["revoked"] = True
        invite_save(db, token, inv)
        await cb.answer("Ссылка отозвана")
        me = await bot.me()
        await swap(cb, *invites_view(db, cb.from_user.id, me.username,
                                     me.supports_inline_queries))

    @dp.callback_query(F.data == "cfg:inv")
    async def cfg_invite_ask(cb: CallbackQuery, state: FSMContext):
        await cb.answer()
        if not partner_link(db, cb.from_user.id):
            await state.set_state(PartnerLink.value)
            await state.update_data(resume_invite=True)
            await cb.message.answer(
                "Сначала сохрани свою партнёрскую ссылку. Открой "
                "<a href=\"https://exfusion.ibportal.io\">IB Portal</a>, найди блок "
                "<b>Partner</b> внизу справа, скопируй ссылку и отправь её сюда. "
                "После сохранения продолжим приглашение.", reply_markup=CANCEL)
            return
        await state.set_state(Invite.pick)
        await state.update_data(picked=[])
        await swap(cb, *invite_menu(cb.from_user.id, []))

    @dp.callback_query(F.data == "cfg:partner")
    async def cfg_partner_ask(cb: CallbackQuery, state: FSMContext):
        await cb.answer()
        saved = partner_link(db, cb.from_user.id)
        await state.clear()
        await state.set_state(PartnerLink.value)
        await cb.message.answer(
            "🌐 <b>Твоя партнёрская ссылка</b>\n" + trades.THIN +
            "\nОткрой <a href=\"https://exfusion.ibportal.io\">IB Portal</a>, "
            "внизу справа открой блок <b>Partner</b>, скопируй свою ссылку и отправь её сюда.\n\n" +
            (f"Сейчас сохранена:\n<code>{html.escape(saved)}</code>\n\n" if saved else "") +
            "Она сохранится за тобой и будет использоваться для будущих приглашений.",
            reply_markup=CANCEL)

    @dp.message(PartnerLink.value)
    async def cfg_partner_save(msg: Message, state: FSMContext):
        value = (msg.text or "").strip()
        if not valid_partner_link(value):
            await msg.answer("Нужна персональная ссылка из блока Partner на exfusion.ibportal.io. Проверь ссылку и отправь её ещё раз.", reply_markup=CANCEL)
            return
        resume = (await state.get_data()).get("resume_invite", False)
        kv_set(db, f"partner_link:{msg.from_user.id}", value)
        await state.clear()
        if resume:
            await state.set_state(Invite.pick)
            await state.update_data(picked=[])
            text, keyboard = invite_menu(msg.from_user.id, [])
            await msg.answer("✅ Ссылка сохранена. Теперь выбери счета для приглашения.\n\n" + text, reply_markup=keyboard)
        else:
            await msg.answer("✅ Партнёрская ссылка сохранена. Она останется в твоём профиле для будущих приглашений.", reply_markup=menu("today", owner=msg.from_user.id))

    @dp.callback_query(F.data.startswith("cfg:invpick:"), Invite.pick)
    async def cfg_invite_pick(cb: CallbackQuery, state: FSMContext):
        login = int(cb.data.split(":", 2)[2])
        source = by_login(cb.from_user.id, login)
        if not source or source.get("shared_by"):
            await cb.answer("Этот счёт нельзя передать по приглашению", show_alert=True)
            return
        await cb.answer()
        picked = (await state.get_data()).get("picked", [])
        picked = [p for p in picked if p != login] if login in picked else picked + [login]
        await state.update_data(picked=picked)
        await swap(cb, *invite_menu(cb.from_user.id, picked))

    @dp.callback_query(F.data == "cfg:invmake", Invite.pick)
    async def cfg_invite_make(cb: CallbackQuery, state: FSMContext):
        await cb.answer()
        if not partner_link(db, cb.from_user.id):
            await state.set_state(PartnerLink.value)
            await state.update_data(resume_invite=True)
            await cb.message.answer("Сначала отправь свою ссылку из блока Partner в IB Portal.", reply_markup=CANCEL)
            return
        picked = (await state.get_data()).get("picked", [])
        if any(not (source := by_login(cb.from_user.id, login)) or
               source.get("shared_by") for login in picked):
            await state.clear()
            await cb.message.answer("Список счетов изменился. Начни приглашение заново.")
            return
        await state.clear()
        token = invite_new(db, cb.from_user.id, picked)
        me = await bot.me()
        link = invite_link(me.username, token)
        what = (f"Со счетами:\n<b>{html.escape(describe(picked, cb.from_user.id))}</b>" if picked
                else "Без счетов — только доступ к боту.")
        kb = InlineKeyboardMarkup(inline_keyboard=[
            link_buttons(link, me.supports_inline_queries),
            [InlineKeyboardButton(text="📋 Мои ссылки", callback_data="cfg:invites"),
             InlineKeyboardButton(text="↩︎ Назад", callback_data="cfg")]])
        await swap(cb, f"🔗 <b>Ссылка готова</b>\n{trades.THIN}\n{what}\n\n"
                       f"<code>{link}</code>\n\n"
                       f"<i>Одноразовая — на одного человека. Как только по ней зайдут, "
                       f"я сообщу и сразу пришлю новую.</i>", kb)

    @dp.callback_query(F.data == "add")
    async def add_start(cb: CallbackQuery, state: FSMContext):
        await cb.answer()
        await state.set_state(AddAcc.cabinet)
        known = [c for c in accounts.cabinets(cb.from_user.id) if c != accounts.NO_CABINET]
        # здесь номер оставляем: спрашиваем именно Customer Number, и по нему
        # человек сверяется с порталом
        rows = [[InlineKeyboardButton(text=f"🗂 {accounts.label(c, cb.from_user.id)} · {c}",
                                      callback_data=f"cab:{c}")] for c in known]
        rows.append([InlineKeyboardButton(text="Отмена", callback_data="cancel")])
        hint = ("\n\nИли выбери кабинет, который уже добавлен." if known else "")
        await cb.message.answer(
            "＋ <b>Новый счёт</b>\n" + trades.THIN +
            "\nИз какого кабинета этот счёт? Пришли <b>Customer Number</b> — "
            "он в портале внизу слева, например <code>CU228816</code>." + hint,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))

    async def _after_cabinet(answer, state: FSMContext, owner, cab: str):
        # holder берём из уже известного кабинета — сначала среди своих
        # счетов, потом глобально: кабинет это реальный клиент портала, и
        # его счета мог первым завести другой человек (гость, второй Telegram
        # ID). Не глядя дальше своих счетов, бот заново спрашивал имя,
        # которое уже есть в системе под тем же номером кабинета.
        known = accounts.cabinets(owner).get(cab, {})
        holder = known.get("holder") or accounts.holder_of(cab)
        await state.update_data(cabinet=cab, holder=holder)
        if holder:
            await state.set_state(AddAcc.name)
            await answer("Как называть счёт в боте? Например <code>SONIC #1</code>",
                        reply_markup=CANCEL)
        else:
            await state.set_state(AddAcc.holder)
            await answer("Имя и фамилия владельца кабинета? Например <code>Ivan Petrov</code>",
                        reply_markup=CANCEL)

    @dp.callback_query(F.data.startswith("cab:"), AddAcc.cabinet)
    async def add_cabinet_known(cb: CallbackQuery, state: FSMContext):
        await cb.answer()
        cab = cb.data.split(":", 1)[1]
        await _after_cabinet(cb.message.answer, state, cb.from_user.id, cab)

    @dp.message(AddAcc.cabinet)
    async def add_cabinet(msg: Message, state: FSMContext):
        # номер уходит в callback_data кнопок и сверяется с порталом — только
        # латиница и цифры; кириллическая «С» в «CU…» тут и отсекается
        try:
            cab = accounts.normalize_cabinet(msg.text or "")
        except ValueError:
            await msg.answer("Номер кабинета — латинские буквы и цифры, как в портале, "
                             "например <code>CU228816</code>. Попробуй ещё раз.", reply_markup=CANCEL)
            return
        await _after_cabinet(msg.answer, state, msg.from_user.id, cab)

    @dp.message(AddAcc.holder)
    async def add_holder(msg: Message, state: FSMContext):
        holder = (msg.text or "").strip()
        if not holder or len(holder) > 96:
            await msg.answer("Нужны имя и фамилия текстом, до 96 символов. Попробуй ещё раз.")
            return
        await state.update_data(holder=holder)
        await state.set_state(AddAcc.name)
        await msg.answer("Как называть счёт в боте? Например <code>SONIC #1</code>",
                         reply_markup=CANCEL)


    @dp.callback_query(F.data == "cancel")
    async def add_cancel(cb: CallbackQuery, state: FSMContext):
        await cb.answer("Отменено")
        await state.clear()
        text, kb = dashboard(cb.from_user.id)
        await cb.message.answer(text, reply_markup=kb)

    @dp.message(AddAcc.name)
    async def add_name(msg: Message, state: FSMContext):
        name = (msg.text or "").strip()
        if not name or len(name) > NAME_LIMIT:
            await msg.answer(f"Нужно название текстом, до {NAME_LIMIT} символов. Попробуй ещё раз.")
            return
        cabinet = (await state.get_data()).get("cabinet", "")
        if accounts.strategy_taken(msg.from_user.id, cabinet, name):
            await msg.answer("В этом кабинете счёт с таким названием уже есть. Выбери другое имя.")
            return
        await state.update_data(name=name)
        await state.set_state(AddAcc.login)
        await msg.answer("Номер счёта MT5? Например <code>50712049</code>", reply_markup=CANCEL)

    @dp.message(AddAcc.login)
    async def add_login(msg: Message, state: FSMContext):
        login = (msg.text or "").strip()
        # isdigit() пропускает и «١٢٣», и «²»; номер MT5 — до 18 обычных цифр
        if not (login.isascii() and login.isdigit() and 0 < int(login) < 2**63):
            await msg.answer("Номер счёта — это только цифры. Попробуй ещё раз.")
            return
        await state.update_data(login=login)
        await state.set_state(AddAcc.password)
        await msg.answer("Пароль от счёта.\n\n<i>Хватит investor-пароля — бот только читает. "
                         "Сообщение с паролем я удалю сразу после сохранения.</i>",
                         reply_markup=CANCEL)

    @dp.message(AddAcc.password)
    async def add_password(msg: Message, state: FSMContext):
        # сервер у нас один — не переспрашиваем, сразу подключаем к нему
        password = (msg.text or "").strip()
        if not password or len(password) > 128:
            await msg.answer("Пришли пароль текстом одним сообщением.", reply_markup=CANCEL)
            return
        data = {**(await state.get_data()), "password": password,
                "server": DEFAULT_SERVER}
        await state.clear()
        try:    # пароль убираем из истории чата
            await bot.delete_message(msg.chat.id, msg.message_id)
        except Exception:
            pass
        text = await finish_add(bot, msg.chat.id, msg.from_user.id, data)
        await send(bot, msg.chat.id, text, menu("today", owner=msg.from_user.id))

    @dp.message(Command("app"))
    async def app_cmd(msg: Message):
        await send_app_code(msg)

    async def send_app_code(msg: Message):
        """Вход в приложение для Android: одноразовый код на 10 минут.

        Приходит по кнопке «Запросить код» в приложении (t.me/бот?start=login)
        или по /app. Кнопка под кодом копирует его одним касанием — приложение
        само подставит скопированный код."""
        import devices
        devices.setup(db)
        me = msg.from_user.id
        if kv_get(db, f"user_name:{me}") is None and msg.from_user.first_name:
            kv_set(db, f"user_name:{me}", msg.from_user.first_name[:64])
        code = devices.new_code(db, me)
        linked = devices.devices(db, me)
        tail = (f"\n\nПривязано устройств: <b>{len(linked)}</b>. Отвязать все: /app_logout" if linked else "")
        copy = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="📋 Скопировать код", copy_text=CopyTextButton(text=code))]])
        await send(bot, msg.chat.id,
                   "📱 <b>Вход в приложение Platformer</b>\n" + trades.THIN +
                   f"\nКод: <code>{code}</code>\n"
                   "Скопируйте его и вернитесь в приложение — код подставится сам. Он одноразовый, "
                   "действует 10 минут; никому его не пересылайте." + tail, copy)

    @dp.message(Command("app_logout"))
    async def app_logout_cmd(msg: Message):
        import devices
        devices.setup(db)
        n = devices.revoke(db, msg.from_user.id)
        await send(bot, msg.chat.id, f"📱 Отвязано устройств: <b>{n}</b>. Чтобы войти снова — /app")

    @dp.message(Command("accounts"))
    async def accounts_cmd(msg: Message):
        me = msg.from_user.id
        accs = accounts.load(me)
        if not accs:
            await msg.answer(NO_ACCOUNTS, reply_markup=menu("today", owner=me))
            return
        lines = [f"🏷 <b>{html.escape(a['name'])}</b> — счёт {a['login']}, "
                 f"{html.escape(a['server'])}, ×{float(a['multiplier']):g}"
                 for a in accs]
        await send(bot, msg.chat.id, "<b>Твои счета</b>\n" + trades.THIN + "\n" +
                   "\n".join(lines) + "\n\n<i>удалить: /removeaccount ИМЯ</i>",
                   menu("today", owner=me))

    @dp.message(Command("removeaccount"))
    async def remove_cmd(msg: Message, command: CommandObject):
        name = (command.args or "").strip()
        if accounts.remove(name, msg.from_user.id):
            await msg.answer(f"Счёт {html.escape(name)} удалён.")
        else:
            await msg.answer("Не нашёл такой счёт среди твоих. Список: /accounts")

    @dp.message(Command("status"))
    async def status_cmd(msg: Message):
        me = msg.from_user.id
        accs = accounts.load(me)
        if not accs:
            await msg.answer(NO_ACCOUNTS, reply_markup=menu("today", owner=me))
            return
        blocks = [f"🏷 <b>{html.escape(a['name'])}</b>\n" +
                  (trades.fmt_status(trades.currency()) if connect(a) else no_mt5(a))
                  for a in accs]
        await send(bot, msg.chat.id, "\n\n".join(blocks), menu("today", owner=me))

    @dp.message(Command("day"))
    async def day_cmd(msg: Message, command: CommandObject):
        parts = (command.args or "").split()
        try:
            d = parse_date(parts[0])
        except (ValueError, IndexError):
            await msg.answer("Формат: <code>/day 05.08.2026</code> "
                             "(можно добавить имя счёта: <code>/day 05.08.2026 SONIC</code>)")
            return
        a, b = day_bounds(d)
        await send(bot, msg.chat.id,
                   ranged(f"{d:%d.%m.%Y}", a, b, "", parts[1] if len(parts) > 1 else None,
                          msg.from_user.id))

    @dp.message(Command("since"))
    async def since_cmd(msg: Message, command: CommandObject):
        parts = (command.args or "").split()
        try:
            d = parse_date(parts[0])
        except (ValueError, IndexError):
            await msg.answer("Формат: <code>/since 22.07.2026</code> — заработок с этой даты по сегодня")
            return
        await send(bot, msg.chat.id,
                   ranged("С выбранной даты", datetime.combine(d, time.min), trades.clock(),
                          f"{d:%d.%m.%Y} — сегодня", parts[1] if len(parts) > 1 else None,
                          msg.from_user.id))

    @dp.message(Command("period"))
    async def period_cmd(msg: Message, command: CommandObject):
        parts = (command.args or "").split()
        try:
            a, b = parse_date(parts[0]), parse_date(parts[1])
        except (ValueError, IndexError):
            await msg.answer("Формат: <code>/period 01.08.2026 11.08.2026</code>")
            return
        if a > b:
            a, b = b, a
        await send(bot, msg.chat.id,
                   ranged("Свой период", datetime.combine(a, time.min),
                          datetime.combine(b, time.max), f"{a:%d.%m.%Y} — {b:%d.%m.%Y}",
                          parts[2] if len(parts) > 2 else None, msg.from_user.id))

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
        @dp.message(Command("check"))
        async def check(msg: Message):
            if not await poll_portal(session, bot, db, str(msg.chat.id)):
                await msg.answer("Новых событий кабинета нет.")

        async def monthly_rollup():
            """Раз в сутки сворачиваем прошлые месяцы: детали за них не нужны,
            а итоги остаются навсегда."""
            while True:
                try:
                    if not trades.HAS_MT5:      # чистим только серверную базу
                        import store
                        # храним сделки текущего и прошлого месяца: фильтр
                        # «Прошлый месяц» на странице счёта показывает сами
                        # сделки, а не только итог. Сворачиваем то, что старше
                        first = trades.clock().replace(day=1)
                        keep = (first - timedelta(days=1)).strftime("%Y-%m-01")
                        carry_before_rollup(db, keep)
                        removed = store.rollup(store.open_db(), keep, trades.is_transfer,
                                               trades.is_perf_fee, month_growth,
                                               trades.is_profit_side,
                                               trades.REPORT_FROM.isoformat())
                        if removed:
                            log.info("свернул прошлые месяцы, убрано сделок: %d", removed)
                except Exception:
                    log.exception("свёртка месяцев")
                await asyncio.sleep(24 * 3600)

        async def stale_invites_cleanup():
            """Раз в сутки убирает приглашения старше 2 дней, по которым
            никто не прошёл — не важно, привязаны к ним счета или нет.

            Одноразовые ссылки, которыми не воспользовались, только копятся
            в базе и путают владельца в списке «Гости»/«Приглашения» —
            использованные (uses > 0) не трогаем, они и так гаснут сами.
            """
            while True:
                try:
                    deadline = trades.clock() - timedelta(days=INVITE_STALE_DAYS)
                    removed = 0
                    for key in kv_keys(db, "invite:%"):
                        raw = kv_get(db, key)
                        try:
                            inv = json.loads(raw) if raw else None
                        except ValueError:
                            continue
                        if not inv or inv.get("uses", 0) > 0 or inv.get("personal"):
                            continue
                        created = inv.get("created")
                        if created and datetime.fromisoformat(created) < deadline:
                            # kv_del — это LIKE, а токен приглашения (из
                            # secrets.token_urlsafe) может случайно содержать
                            # «_», что для LIKE — спецсимвол «любой символ»:
                            # удалило бы заодно и чужие совпавшие ключи
                            kv_del_exact(db, key)
                            removed += 1
                    if removed:
                        log.info("убрано неиспользованных приглашений старше %d дн: %d",
                                 INVITE_STALE_DAYS, removed)
                except Exception:
                    log.exception("уборка старых приглашений")
                await asyncio.sleep(24 * 3600)

        async def heartbeat():
            """Отметка «бот жив» в общей базе: по ней пульт управления видит
            состояние даже когда SSH до сервера не отвечает."""
            while True:
                try:
                    # именно UTC, а не trades.clock() (он сдвинут на TZ_HOURS для
                    # отображения): /status сравнивает отметку с datetime.utcnow(),
                    # и сдвинутое время давало отрицательные bot_seconds_ago —
                    # проверка живости решала бы, что бот жив, даже будь он мёртв
                    kv_set(db, "bot_heartbeat",
                           datetime.now(timezone.utc).replace(tzinfo=None).isoformat())
                except Exception:
                    log.exception("не записал отметку живости")
                await asyncio.sleep(30)

        async def loop(fn, seconds, name):
            """Опрос с отступлением: пока источник молчит, паузу удваиваем.

            Партнёрский портал может исчезнуть насовсем (сейчас его адрес
            отдаёт 404 на всё). Ходить туда каждые две минуты — это 64 пустых
            запроса в час и лог, в котором не видно настоящих ошибок.
            """
            pause, fails = seconds, 0
            while True:
                try:
                    if chat_id:
                        await fn()
                    if fails:
                        log.info("%s: источник ответил, возвращаюсь к обычному опросу", name)
                    pause, fails = seconds, 0
                except Exception as e:
                    fails += 1
                    pause = min(pause * 2, 3600)    # но не реже раза в час
                    log.warning("%s: молчит (%d подряд), следующая попытка через %d мин — %s",
                                name, fails, pause // 60, e)
                await asyncio.sleep(pause)

        async def mt5_loop():
            while True:
                try:
                    await poll_mt5(bot, db)
                except Exception:
                    log.exception("сбой опроса MT5")
                # каждый счёт в круге — это перелогин терминала, поэтому чем больше
                # счетов у пользователей, тем реже имеет смысл опрашивать
                many = len(accounts.load()) > 1
                await asyncio.sleep(max(MT5_POLL_SECONDS, 15) if many else MT5_POLL_SECONDS)

        async def telegram_watchdog():
            """Следит, что Telegram вообще отвечает.

            Библиотека при мёртвом прокси ретраит бесконечно и наружу не падает:
            служба «активна», а бот глухой — так он и простоял, пока прокси
            отказывал. Выходим с ошибкой, systemd поднимет заново, и на старте
            выберется живой прокси из списка.
            """
            fails = 0
            while True:
                await asyncio.sleep(60)
                try:
                    await asyncio.wait_for(bot.me(), timeout=15)
                    if fails:
                        log.info("связь с Telegram восстановилась")
                    fails = 0
                except Exception as e:
                    fails += 1
                    log.error("Telegram недоступен (%d мин): %s", fails, e)
                    if fails >= TELEGRAM_DEAD_MIN:
                        log.error("перезапускаюсь ради выбора рабочего прокси")
                        os._exit(1)     # именно так: обычный выход задачу не убьёт

        def _machine_label(host: str, role: str | None) -> str:
            """Человеку — «основная машина (ноутбук)», а не голый hostname."""
            if role == "primary":
                return f"основная машина ({host})"
            if role == "standby":
                return f"резервная машина ({host})"
            return host

        async def machines_watchdog():
            """Какая машина реально опрашивает терминал — уведомляем при смене.

            Обе (или единственная) машины держат свой ключ machine_seen:<host>
            свежим: активная — через agent/sync (каждый круг синка, вместе с
            active_machine и своей ролью), резервная — через agent/heartbeat
            (тоже с ролью). Отслеживаем именно то, что важно человеку:
              • primary ожила одна (обычный рабочий старт) — сообщить один раз
              • primary и standby живы одновременно — штатно, молчим
              • та машина, что реально опрашивала терминал, пропала, и опрос
                перехватила другая — «переключение: A → B», в обе стороны
              • обе пропали — тревога, терминал никто не опрашивает
            Молчим на первом круге после старта бота: это не смена состояния,
            а просто первое наблюдение.
            """
            last_active = "unset"      # "unset" — ещё не видели ни одного круга
            last_alive: set[str] = set()
            while True:
                await asyncio.sleep(MACHINES_CHECK_SECONDS)
                try:
                    now_ = utcnow()
                    hosts = {}
                    for key in kv_keys(db, "machine_seen:%"):
                        host = key.split(":", 1)[1]
                        seen = kv_get(db, key)
                        if not seen:
                            continue
                        try:
                            age = (now_ - datetime.fromisoformat(seen)).total_seconds()
                        except ValueError:
                            # битая метка (например, от старой версии кода) не
                            # должна навсегда останавливать весь вотчдог — этот
                            # хост просто не посчитаем живым в этом круге
                            log.warning("machines_watchdog: не разобрал метку времени %s=%r", key, seen)
                            continue
                        hosts[host] = age < MACHINE_STALE
                    alive = {h for h, ok in hosts.items() if ok}

                    active_raw = kv_get(db, "active_machine")
                    # active_machine пишется agent_sync и переживает саму машину:
                    # если хост из этого поля сейчас не в alive, опрос реально
                    # прервался, даже если запись ещё не протухла
                    active = active_raw if active_raw in alive else None

                    if last_active == "unset":
                        # первый круг — не тревога, просто запоминаем стартовую картину
                        last_active, last_alive = active, alive
                        continue

                    # трекинг last_active/last_alive идёт независимо от настройки —
                    # выключенные уведомления не должны ломать саму картину
                    # состояния, только отправку сообщений о ней
                    notify_ok = update_alerts_on(db)

                    if not alive:
                        if last_alive and notify_ok:      # сообщаем один раз, не на каждом круге
                            text = (f"🔴 <b>Все агентские машины офлайн</b>\n{trades.THIN}\n"
                                   f"Терминал никто не опрашивает — не обновляются сделки и баланс TagMarket. "
                                   f"Остальное в Platformer работает как обычно.")
                            await send(bot, chat_id, text)
                    elif active != last_active:
                        # роль конкретного хоста читаем из KV напрямую, а не из
                        # словаря по alive — last_active мог только что пропасть
                        # из живых и всё равно должен подписаться правильно
                        if active and last_active and notify_ok:
                            # опрос реально перешёл с одной машины на другую
                            frm = _machine_label(last_active, kv_get(db, f"machine_role:{last_active}"))
                            to = _machine_label(active, kv_get(db, f"machine_role:{active}"))
                            text = (f"🔀 <b>Переключение машин</b>\n{trades.THIN}\n"
                                   f"Опрос терминала перешёл: <b>{frm}</b> → <b>{to}</b>.")
                            await send(bot, chat_id, text)
                        elif active and not last_alive and notify_ok:
                            # раньше не было ни одной машины на связи — теперь
                            # опрос пошёл, это отдельно от «переключения»
                            label = _machine_label(active, kv_get(db, f"machine_role:{active}"))
                            text = (f"🟢 <b>{label.capitalize()} включена</b>\n{trades.THIN}\n"
                                   f"Опрос терминала возобновлён.")
                            await send(bot, chat_id, text)
                    # primary и standby одновременно живы, opros не менялся —
                    # штатная картина, молчим; так же молчим, если появилась/
                    # пропала только резервная машина, пока опрос не менялся

                    last_active, last_alive = active, alive
                except Exception:
                    log.exception("сбой наблюдения за агентскими машинами")

        async def daily_digest():
            """Раз в сутки — сводка о состоянии агентских машин, основателю.

            Только основателю и только при включённой ручке update_alerts:
            это то же «что происходит с агентом», что и heartbeat, а клиент
            агентскими машинами не управляет — ежедневное «счетов 2 из 2»
            ему ничего не даёт и выключить его он не может.
            """
            import store as _st
            while True:
                await asyncio.sleep(3600)
                now = trades.clock()
                if now.hour != DIGEST_HOUR or kv_get(db, "digest_day") == str(now.date()):
                    continue
                if not update_alerts_on(db):
                    continue
                kv_set(db, "digest_day", str(now.date()))
                try:
                    sdb = _st.open_db()
                    # знаменатель — все счета, а не только успевшие
                    # синхронизироваться: иначе полное молчание агента
                    # выглядит как зелёное «0 из 0»
                    all_accs = accounts.load()
                    fresh = 0
                    for acc in all_accs:
                        st = _st.get_state(sdb, acc["login"])
                        if st and st.get("synced"):
                            gap = (utcnow()
                                   - datetime.fromisoformat(st["synced"])).total_seconds()
                            fresh += gap < TERMINAL_STALE
                    total = len(all_accs)
                    link = "🟢" if fresh == total else ("🟡" if fresh else "🔴")
                    weekend = " · выходной, сделок не ждём" if trades.is_weekend(now) else ""
                    # доход с сети за вчера — он копится поштучно и мелко,
                    # одной строкой в сводке читается куда лучше
                    was = str((now - timedelta(days=1)).date())
                    earned = float(kv_get(db, f"net_income:{was}", 0) or 0)
                    n_net = int(kv_get(db, f"net_trades:{was}", 0) or 0)
                    income = (f"\n💸 Доход с сети за вчера: "
                              f"<b>{trades.amount(earned, 'USD', signed=True)}</b>"
                              f" <i>({n_net} сделок сети)</i>" if earned else "")
                    await send(bot, chat_id,
                               f"{link} <b>Бот на связи</b>\n{trades.THIN}\n"
                               f"Счетов отслеживается: <b>{fresh} из {total}</b>"
                               f"{weekend}{income}\n"
                               f"<i>{now:%d.%m.%Y}, "
                               f"{trades.WEEKDAYS[now.weekday()]}</i>")
                except Exception:
                    log.exception("не собрал ежедневную сводку")

        async def daily_backup():
            """Раз в сутки — снимок баз в data/backups (7 последних дней) и
            свежий state.db основателю в Telegram: копия, живущая не только
            на том же сервере, что и сама база."""
            import backup
            import store as _st
            while True:
                await asyncio.sleep(1800)
                now = trades.clock()
                if now.hour != BACKUP_HOUR or kv_get(db, "backup_day") == str(now.date()):
                    continue
                kv_set(db, "backup_day", str(now.date()))
                try:
                    state = await asyncio.to_thread(backup.snapshot, DB, None, now.date())
                    await asyncio.to_thread(backup.snapshot, _st.DB, None, now.date())
                    to = FOUNDER or chat_id
                    if state and to and state.stat().st_size <= backup.SEND_LIMIT:
                        await bot.send_document(
                            int(to), FSInputFile(state),
                            caption=f"🗄 <b>Резервная копия</b> · {now:%d.%m.%Y}\n<i>Счета, траты, зарплата, "
                                    f"планы и заметки. Храните в Telegram — пригодится, если с сервером что-то случится.</i>")
                except Exception:
                    log.exception("не сделал резервную копию")

        _background(daily_backup())
        _background(daily_digest())
        _background(heartbeat())
        _background(monthly_rollup())
        _background(stale_invites_cleanup())
        _background(telegram_watchdog())
        _background(machines_watchdog())
        _background(mt5_loop())

        async def release_announcer():
            await asyncio.sleep(25)         # дать боту подняться после выкладки
            while True:
                try:
                    await announce_release(bot, db)
                except Exception:
                    log.exception("не разослал сообщение об обновлении")
                await asyncio.sleep(600)

        _background(release_announcer())
        # кабинет IB Portal временно не опрашиваем — токен просрочен, а новый
        # брать пока не нужно: без этого только пропадает лента уведомлений
        # о лидах/депозитах партнёрской сети, счета и баланс кошелька не
        # затронуты — это отдельный механизм (вебхуки депозитов)
        await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())

