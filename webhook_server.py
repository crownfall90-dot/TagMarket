"""Приём вебхуков Syntellicore: On Registration и On Deposit.

Мгновеннее, чем поллинг, и снимает нагрузку с лимита API (3 запроса/4 сек).
Дедуп общий с поллингом через ту же таблицу seen — что бы ни пришло первым,
второе не продублируется (см. row_id() в bot.py: tx_id/customer_no).

Запуск:  python webhook_server.py — это и есть служба сервера: в том же процессе
работают Mini App, приём агентов и Telegram-бот (bot.main), служба tagmarkets-webhook.
Слушает 0.0.0.0:$WEBHOOK_PORT (по умолчанию 8443) на путях:
  GET /hook/registration?token=...&customer_no={{customer_no}}&fname={{fname}}...
  GET /hook/deposit?token=...&customer_no={{customer_no}}&amount={{amount}}...

В портале: Partner Area → My API → Webhooks → Add Webhook, событие и URL
берутся из webhook_urls() ниже (bot.py при старте печатает их в лог).
"""

import asyncio
import html
import json
import logging
import math
import os
import re
import sqlite3
import secrets
from datetime import datetime, timezone

from aiohttp import web
from dotenv import load_dotenv

import accounts
import partner  # формат событий и дедуп общие с ботом, но без зависимости от MT5
import store
import coordination
from push import DB_KEY, TRADES_KEY
from account_lock import locked

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

def utcnow() -> datetime:
    """UTC без зоны. datetime.utcnow() объявлен устаревшим, а в базе лежат
    наивные значения — с ними и сравниваем, поэтому зону сразу отбрасываем.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)

log = logging.getLogger("webhook")

PORT = int(os.getenv("WEBHOOK_PORT", 8443))
HOST = os.getenv("WEBHOOK_HOST", "127.0.0.1")
TOKEN = os.getenv("WEBHOOK_TOKEN", "")
# столько секунд считаем повтор тем же событием: портал шлёт зачисление и
# перевод в стратегию порознь, а выглядят они одинаково
HOOK_REPEAT = int(os.getenv("HOOK_REPEAT", 300))
# хэш git-коммита от агента (или «unknown»): только буквы и цифры
COMMIT_RE = re.compile(r"[0-9A-Za-z]{1,64}")


def ensure_token() -> str:
    """Токен в URL — самодельная защита; в доках Syntellicore подписи нет."""
    global TOKEN
    if TOKEN:
        return TOKEN
    TOKEN = secrets.token_urlsafe(24)
    path = os.getenv("ENV_FILE", ".env")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write(f"\nWEBHOOK_TOKEN={TOKEN}\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    log.warning("WEBHOOK_TOKEN не был задан, сгенерировал и дописал в %s", path)
    return TOKEN


def portal_token() -> str:
    """Отдельный токен для портальных вебхуков (/hook/*), если задан; иначе WEBHOOK_TOKEN."""
    return os.getenv("PORTAL_WEBHOOK_TOKEN", "").strip() or TOKEN


def webhook_urls(host: str) -> dict[str, str]:
    t = os.getenv("PORTAL_WEBHOOK_TOKEN", "").strip() or ensure_token()
    base = f"https://{host}/tagmarkets/hook"
    return {
        "On Registration": (f"{base}/registration?token={t}&customer_no={{{{customer_no}}}}"
                            f"&fname={{{{fname}}}}&lname={{{{lname}}}}&email={{{{email}}}}"),
        "On Deposit": (f"{base}/deposit?token={t}&customer_no={{{{customer_no}}}}"
                      f"&amount={{{{amount}}}}&currency={{{{currency}}}}"
                      f"&is_ftd={{{{is_ftd}}}}&tx_id={{{{tx_id}}}}"),
    }


def _secret_matches(value, expected: str) -> bool:
    if not expected or not isinstance(value, str) or not value:
        return False
    try:
        supplied = value.encode("utf-8")
    except UnicodeError:        # одиночные суррогаты из JSON или заголовка
        return False
    return secrets.compare_digest(supplied, expected.encode("utf-8"))


def _parse_agent_tokens() -> dict[str, str]:
    """Карта host -> токен из AGENT_TOKENS ("lancaster:tok1,laptop:tok2")."""
    mapping: dict[str, str] = {}
    for item in os.getenv("AGENT_TOKENS", "").split(","):
        if ":" not in item:
            continue
        host, tok = item.split(":", 1)
        h, t = host.strip().lower(), tok.strip()
        if h and t:
            mapping[h] = t
    return mapping


def token_matches(value, *, host: str = "", allow_status: bool = False) -> bool:
    """Проверка токена для /agent/* и /status (обратно совместимо с WEBHOOK_TOKEN).

    - Если задан ``STATUS_TOKEN`` и ``allow_status=True`` — принимаем его.
    - Если задан ``AGENT_TOKENS`` и указан ``host`` — проверяем per-machine токен.
    - Общий ``WEBHOOK_TOKEN`` продолжает работать как fallback.
    """
    if allow_status:
        status_tok = os.getenv("STATUS_TOKEN", "").strip()
        if status_tok and _secret_matches(value, status_tok):
            return True
    if host:
        scoped = _parse_agent_tokens().get(host.strip().lower())
        if scoped and _secret_matches(value, scoped):
            return True
    return _secret_matches(value, TOKEN)


def portal_token_matches(value) -> bool:
    """Токен для /hook/*: PORTAL_WEBHOOK_TOKEN, если задан, иначе WEBHOOK_TOKEN."""
    return _secret_matches(value, portal_token())


async def handle(request: web.Request, kind: str, fmt) -> web.Response:
    # портал шлёт POST (симулятор это показал), но URL с параметрами в доках
    # выглядит как GET — принимаем оба и собираем параметры отовсюду
    row = dict(request.query)
    if request.method == "POST":
        if request.content_type == "application/json":
            try:
                body = await request.json()
                if isinstance(body, dict):
                    row.update(body)
            except Exception:
                pass
        else:
            try:
                row.update(await request.post())
            except Exception:
                pass

    if not portal_token_matches(row.get("token")):
        log.warning("вебхук %s: неверный токен от %s", kind, request.remote)
        raise web.HTTPForbidden(text="bad token")
    row.pop("token", None)
    db = request.app[DB_KEY]
    if kind in ("lead", "registration"):
        # запоминаем ФИО клиента по кабинету здесь, а не только в fmt_lead —
        # депозит того же клиента приходит без имени вовсе (вебхук On Deposit
        # шлёт только customer_no), и это единственный источник, откуда его
        # потом взять; безусловно и до дедупа: регистрация может прийти
        # раньше первого запуска бота и потеряться как first_run
        partner.remember_client_name(db, row)
    queued = []

    def queue_fresh(events, first_run):
        if first_run:
            return
        for event in events:
            if _just_sent(db, kind, event, commit=False):
                continue
            try:
                own = partner.own_income_notice(db, event) \
                    if kind == "deposit" and partner.whose(event)[1] else None
            except Exception:
                log.exception("не подготовил уведомление о приходе на свой кабинет")
                own = None
            payload = ({"type": "own", "own": own} if own else
                       {"type": "text", "text": fmt(event)})
            event_key = f"hook:{kind}:{partner.row_id(event)}"
            partner.enqueue_webhook_delivery(db, event_key, payload)
            queued.append((event, event_key, payload["type"]))

    fresh, first_run = partner.unseen(db, kind, [row], on_fresh=queue_fresh)
    if fresh and not first_run:
        recipient = os.getenv("FOUNDER_ID") or os.getenv("TELEGRAM_CHAT_ID", "")
        for event, event_key, delivery_type in queued:
            if delivery_type == "text" and recipient:
                is_reg = kind in ("lead", "registration")
                title = "Новая регистрация" if is_reg else "Пополнение у гостя"
                detail = partner.who(event) if is_reg else \
                    f"{partner.whose(event, db)[0]} · {partner.money(event)}"
                partner.record_notification(db, recipient, event_key, kind, title, detail)
            _remember_wallet_income(db, kind, event)
        if queued:
            fire(deliver_webhook_outbox(request.app))
    log.info("вебхук %s: %s", kind, row.get("customer_no", row.get("tx_id", "?")))
    return web.Response(text="ok")


def _remember_wallet_income(db, kind: str, row: dict) -> None:
    """Депозит на свой кабинет — это приход на баланс Tag Markets.

    Копим только приход: портал шлёт вебхук на пополнение кошелька, а на
    вывод с него — нет. Расход (возврат денег в стратегию) partner считает
    сам по истории MT5, см. wallet_balance().
    """
    if kind != "deposit":
        return
    _, mine = partner.whose(row)
    if not mine:        # депозит клиента, а не движение своих денег
        return
    cabinet = str(partner.pick(row, "customer_no", "customer", "client_no") or "").strip()
    parsed = partner.parsed_amount(row)
    if not parsed:
        log.warning("не разобрал сумму депозита для кошелька: %r", partner.money(row))
        return
    amount, currency = parsed
    partner.wallet_add(db, cabinet, amount)
    partner.site_move_add(db, cabinet, "deposit", amount, currency)


def _just_sent(db, kind: str, row: dict, *, commit=True) -> bool:
    """Не то же ли самое мы отправляли минуту назад.

    Портал шлёт одно событие дважды: сначала зачисление на баланс, следом
    перевод в стратегию — суммы и кабинет совпадают, и в чат падали два
    одинаковых сообщения. Дедупликация по id не спасает: id у них разные.
    """
    parsed = partner.parsed_amount(row)
    cur = parsed[1] if parsed else str(partner.pick(row, "currency", "curr") or "")
    tx = str(partner.pick(row, "tx_id", "transaction_id", "trans_id") or "").strip()
    key = ("hook:" + kind + ":" + str(partner.pick(row, "customer_no", "customer") or "")
           + ":" + str(partner.pick(row, "amount", "sum") or "")
           + (":" + cur if cur else ""))
    if tx:
        last_tx = partner.kv_get(db, key + ":last_tx")
        if last_tx and last_tx != tx:
            partner.kv_set(db, key + ":last_tx", tx, commit=commit)
            return False
        partner.kv_set(db, key + ":last_tx", tx, commit=commit)
    seen_at = partner.kv_get(db, key)
    now = utcnow()
    partner.kv_set(db, key, now.isoformat(), commit=commit)
    if not seen_at:
        return False
    try:
        return (now - datetime.fromisoformat(seen_at)).total_seconds() < HOOK_REPEAT
    except ValueError:
        return False


NOTIFY_RETRIES = 3       # событие уже помечено виденным (partner.unseen) — повтора
NOTIFY_BACKOFF = 5       # со стороны портала не будет, единственный шанс доставить


# та же кнопка, что под уведомлениями бота (bot.DASHBOARD_BTN): нажатие
# обрабатывает бот — токен у них один
DASHBOARD_MARKUP = json.dumps({"inline_keyboard": [[{"text": "📊 Дашборд",
                                                      "callback_data": "dash"}]]})
OUTBOX_LOCK = web.AppKey("webhook_outbox_lock", asyncio.Lock)
OUTBOX_TASK = web.AppKey("webhook_outbox_task", asyncio.Task)


def _proxy_candidates(app) -> list[str | None]:
    raw = app.get("proxies")
    if isinstance(raw, (list, tuple)) and raw:
        return [p for p in raw if p]
    single = app.get("proxy")
    return [single] if single else [None]


async def notify(app, text: str, markup: str = None, chat_id: str = None) -> int | None:
    """Шлёт уведомление в Telegram с повторами; возвращает id сообщения.

    Событие уже отмечено как увиденное в partner.unseen() до вызова notify()
    (иначе портал, ретраящий по таймауту, продублировал бы сообщение) — то
    есть это единственная попытка доставить его. Без ретраев минутный сбой
    прокси/Telegram терял депозит или вывод клиента насовсем, без следа даже
    в логах уровня ошибки.
    """
    target_chat = str(chat_id or os.getenv("TELEGRAM_CHAT_ID", "")).strip()
    if not target_chat:
        return None
    url = f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/sendMessage"
    data = {"chat_id": target_chat, "parse_mode": "HTML", "text": text}
    if markup:
        data["reply_markup"] = markup
    proxies = _proxy_candidates(app)
    for attempt in range(1, NOTIFY_RETRIES + 1):
        proxy = proxies[(attempt - 1) % len(proxies)]
        try:
            async with app["tg"].post(url, data=data, proxy=proxy) as resp:
                if resp.status < 300:
                    if proxy and app.get("proxy") != proxy:
                        app["proxy"] = proxy
                    try:
                        return int((await resp.json(content_type=None))["result"]["message_id"])
                    except Exception:
                        return 0        # доставлено, но id не разобрать — править не выйдет
                body = await resp.text()
                if resp.status == 400 and "can't parse entities" in body.lower() and "parse_mode" in data:
                    plain = re.sub(r"<[^>]+>", "", text)
                    data = {k: v for k, v in data.items() if k != "parse_mode"}
                    data["text"] = plain
                    continue
                raise RuntimeError(f"Telegram ответил {resp.status}: {body[:200]}")
        except Exception as e:
            if attempt == NOTIFY_RETRIES:
                log.error("не доставил уведомление в Telegram за %d попыток: %s (chat=%s)",
                          NOTIFY_RETRIES, e, target_chat)
                return None
            log.warning("не отправил в Telegram (попытка %d/%d, proxy=%s): %s",
                       attempt, NOTIFY_RETRIES, "yes" if proxy else "direct", e)
            await asyncio.sleep(NOTIFY_BACKOFF * attempt)


async def edit_notification(app, chat_id, message_id, text: str) -> bool:
    """Поправить уже отправленное уведомление — когда уточнились подробности."""
    url = f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/editMessageText"
    data = {"chat_id": chat_id, "message_id": message_id, "parse_mode": "HTML",
            "text": text, "reply_markup": DASHBOARD_MARKUP}
    for proxy in _proxy_candidates(app):
        try:
            async with app["tg"].post(url, data=data, proxy=proxy) as resp:
                if resp.status < 300:
                    if proxy and app.get("proxy") != proxy:
                        app["proxy"] = proxy
                    return True
                body = await resp.text()
                if "not modified" in body:
                    return True
                log.warning("не поправил уведомление %s: %s %s", message_id, resp.status, body[:200])
                return False
        except Exception as e:
            log.warning("не поправил уведомление %s (proxy=%s): %s",
                        message_id, "yes" if proxy else "direct", e)
    return False


async def announce_own(app, own: dict) -> bool:
    """Приход на баланс своего кабинета: одно сообщение на один перевод.

    Строка MT5 о том же переводе приходит к боту позже вебхука. Кто первый,
    тот и сообщает (см. partner.announce_once); если первым был вебхук, а
    строки MT5 ещё не было, бот потом поправит это сообщение до своего вида.
    """
    async def send(text):
        return await notify(app, text, DASHBOARD_MARKUP)

    async def edit(chat, msg, text):
        return await edit_notification(app, chat, msg, text)

    try:
        result = await partner.announce_once(app[DB_KEY], own["cabinet"], own["cents"], own["when"],
                                             "hook", own["exact"], own["text"], own["feed"],
                                             own["chat"], send, edit)
        return result != "failed"
    except Exception:
        log.exception("не сообщил о приходе на баланс кабинета %s", own["cabinet"])
        return False


async def deliver_webhook_outbox(app) -> None:
    lock = app.get(OUTBOX_LOCK)
    if lock is None:
        lock = asyncio.Lock()
    async with lock:
        while True:
            items = partner.pending_webhook_deliveries(app[DB_KEY], limit=1)
            if not items:
                return
            item = items[0]
            try:
                payload = json.loads(item["payload"])
                if payload["type"] == "own":
                    own = payload["own"]
                    own["when"] = datetime.fromisoformat(own["when"])
                    own["feed"] = tuple(own["feed"])
                    delivered = await announce_own(app, own)
                else:
                    delivered = await notify(app, payload["text"], chat_id=payload.get("chat_id")) is not None
            except Exception:
                log.exception("webhook outbox delivery failed")
                delivered = False
            partner.finish_webhook_delivery(app[DB_KEY], item["event_key"], delivered)


async def webhook_outbox_worker(app) -> None:
    while True:
        try:
            await deliver_webhook_outbox(app)
        except Exception:
            log.exception("webhook outbox worker failed")
        await asyncio.sleep(15)


async def start_webhook_outbox(app) -> None:
    app[OUTBOX_TASK] = asyncio.create_task(webhook_outbox_worker(app))


async def stop_webhook_outbox(app) -> None:
    task = app.get(OUTBOX_TASK)
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


def setup_webhook_outbox(app) -> None:
    app[OUTBOX_LOCK] = asyncio.Lock()
    app.on_startup.append(start_webhook_outbox)
    app.on_cleanup.append(stop_webhook_outbox)


_background: set[asyncio.Task] = set()   # держит задачи, пока notify() ретраит


def fire(coro) -> None:
    """asyncio.create_task, но без риска, что GC соберёт задачу на середине.

    Event loop хранит на задачу только слабую ссылку — она документированный
    источник потерянных fire-and-forget корутин. Пока notify() был мгновенным,
    окно было незаметным; с ретраями (до ~45 секунд на попытки и сон между
    ними) оно расширилось на два порядка, и уведомление могло пропасть без
    единой строки в логе — ровно то, что ретраи должны были вылечить.
    """
    task = asyncio.create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)


async def on_registration(request):
    return await handle(request, "lead", partner.fmt_lead)


async def on_deposit(request):
    db = request.app[DB_KEY]
    return await handle(request, "deposit", lambda row: partner.fmt_deposit(db, row))


async def health(request):
    return web.Response(text="ok")


async def status(request):
    """Состояние бота и синхронизации — читается по HTTPS (STATUS_TOKEN или
    WEBHOOK_TOKEN), даже когда SSH до сервера не отвечает."""
    check_token(request, allow_status=True)
    db = request.app[DB_KEY]
    ago = _stamp_age(partner.kv_get(db, "bot_heartbeat"))
    alive = ago is not None and ago < 120       # отметку бот ставит раз в 30 секунд

    trades_db = request.app[TRADES_KEY]
    row = trades_db.execute("SELECT COUNT(*), MAX(synced) FROM state").fetchone()
    # секунды считаем здесь же, часами сервера с обеих сторон разности —
    # агент сравнивал last_sync (время сервера) со своими часами напрямую,
    # и рассинхрон часов агент/сервер ложно показывал то устаревший, то
    # свежий синк. sync_seconds_ago нейтрален к любому перекосу часов агента.
    last_sync = row[1] if row else None
    sync_ago = _stamp_age(last_sync)
    return web.json_response({
        "bot": "работает" if alive else "остановлен",
        "bot_seconds_ago": round(ago) if ago is not None else None,
        "accounts": row[0] if row else 0,
        "last_sync": last_sync,
        "sync_seconds_ago": round(sync_ago) if sync_ago is not None else None,
    })


# ── синхронизация с агентом на Windows ────────────────────────────────────
# Терминал MT5 работает только под Windows, поэтому историю читает агент на
# домашней машине и присылает сюда. Бот на сервере берёт данные уже из базы.

def check_token(request, *, allow_status: bool = False) -> None:
    # любой из двух источников, раз совпал — этого достаточно (агент может
    # прислать оба или только один); ошибочный query не должен перекрывать
    # верный header — иначе неверная строка в одном месте отказывала бы
    # запросу, у которого верный токен лежит в другом.
    host = (request.headers.get("X-Agent-Host") or "").strip()
    if not (token_matches(request.query.get("token"), host=host, allow_status=allow_status)
            or token_matches(request.headers.get("X-Token"), host=host, allow_status=allow_status)):
        log.warning("агент: неверный токен от %s", request.remote)
        raise web.HTTPForbidden(text="bad token")


async def _agent_json(request) -> dict:
    """Тело агентского запроса: JSON-объект — или 400.

    Эти маршруты не под /api/, и middleware Mini App их ошибки не ловит:
    битый JSON или массив вместо объекта раньше давали 500 с трассировкой
    в логе на каждый такой запрос.
    """
    try:
        data = await request.json()
    except ValueError as exc:       # JSONDecodeError и битая кодировка тела
        raise web.HTTPBadRequest(text=f"bad payload: {exc}") from exc
    if not isinstance(data, dict):
        raise web.HTTPBadRequest(text="bad payload: object required")
    return data


def _agent_host(value, required: bool = True) -> str:
    """Имя машины из запроса агента. Оно становится частью ключей в KV
    (machine_seen:<host> и т.п.), поэтому только строка разумной длины."""
    if value is not None and (not isinstance(value, str) or len(value) > 128
                              or "\x00" in value):
        raise web.HTTPBadRequest(text="invalid agent identity")
    host = (value or "").strip()
    if required and not host:
        raise web.HTTPBadRequest(text="invalid agent identity")
    return host


def _stamp_age(stamp) -> float | None:
    """Сколько секунд прошло с отметки из KV (UTC без зоны); None — если
    отметки нет или она битая: одна испорченная запись не должна ронять
    весь эндпоинт 500-й."""
    try:
        return (utcnow() - datetime.fromisoformat(stamp)).total_seconds()
    except (TypeError, ValueError):
        return None


# Настройки, общие для всех агентских машин — раздаём тем же токеном, что и
# /agent/accounts. Не всё из .env: приватные ключи портала и токен Telegram
# агенту не нужны и не должны покидать сервер лишний раз. MT5_TERMINAL,
# AGENT_ROLE, STANDBY_TIMEOUT, AGENT_LOCK_PORT — машинно-специфичные,
# каждая машина держит их сама.
AGENT_ENV_KEYS = ("AGENT_SERVER", "AGENT_INTERVAL",
                  "HISTORY_FROM", "INVESTOR_SHARE", "BROKER_FEE",
                  "REPORT_FROM", "TZ_HOURS")


async def agent_env(request):
    """Общие настройки для агента — чтобы .env не приходилось править вручную
    на каждой машине при смене токена или доли инвестора."""
    check_token(request)
    return web.json_response({k: os.environ[k] for k in AGENT_ENV_KEYS if k in os.environ})


async def agent_accounts(request):
    """Список счетов, которые агенту надо опрашивать (с паролями)."""
    check_token(request)
    session = request.headers.get("X-Agent-Session")
    if coordination.is_disabled(request.app[DB_KEY], request.headers.get("X-Agent-Host")):
        return web.json_response([])        # машина выключена хозяином
    allowed = (coordination.permits(request.app[DB_KEY], request.headers.get("X-Agent-Host"), session)
               if session else coordination.may_poll_anonymously(request.app[DB_KEY]))
    if not allowed:
        return web.json_response([])
    db = request.app[TRADES_KEY]
    return web.json_response([
        {"name": a["name"], "login": a["login"], "password": a["password"],
         "server": a["server"], "multiplier": a.get("multiplier", 1),
         "since": store.last_ticket(db, a["login"]),
         "command": command["cmd"] if command else None,
         "command_id": command["command_id"] if command else None}
        # дедуп по логину+серверу БЕЗ владельца: агенту он не важен — это
        # один физический MT5-логин, даже если на него есть записи у разных
        # владельцев (свой счёт + расшаренная гостевая копия через share()).
        # by_owner=True тут не спас бы главный сценарий: гостевая копия
        # именно у ДРУГОГО owner'а всё равно осталась бы отдельной строкой
        # владелец решает, опрашивать ли счёт — его запись должна победить
        # дедуп раньше расшаренной гостевой копии того же логина, иначе
        # гость держит копию enabled и опрос продолжается вопреки паузе владельца
        for a in accounts.dedup(sorted((a for a in accounts.load()), key=lambda a: bool(a.get("shared_by"))), by_owner=False)
        for command in (store.get_command_record(db, a["login"]),)
        if a.get("enabled", True)
    ])


async def agent_role_change(request):
    """Агентская машина сообщила о смене роли (резерв включился/выключился).

    Уведомление в Telegram сюда не входит — machines_watchdog в bot.py уже
    следит за active_machine и шлёт более точный текст (с учётом роли обеих
    машин, а не только «резерв»/«не резерв»); дублировать его тут значило бы
    слать два сообщения об одном и том же событии. Этот эндпоинт только
    держит active_machine актуальным на случай, если standby включился без
    очередного agent_sync (тот тоже пишет active_machine, но не сразу).
    """
    check_token(request)
    data = await _agent_json(request)
    host = _agent_host(data.get("host"), required=False)
    session = data.get("session")
    if session is not None and (not isinstance(session, str) or not 1 <= len(session) <= 128 or "\x00" in session):
        return web.json_response({"ok": False, "error": "invalid agent identity"}, status=400)
    became = data.get("became")     # "active" | "standby"
    db = request.app[DB_KEY]
    if became == "active":
        if not host:
            return web.json_response({"ok": False, "error": "invalid agent identity"}, status=400)
        if coordination.is_disabled(db, host):
            return web.json_response({"ok": False, "error": "machine disabled by owner"}, status=409)
        if not coordination.authorize(db, host, session):
            return web.json_response({"ok": False, "error": "not polling owner"}, status=409)
        partner.kv_set(db, "active_machine", host)
    elif became != "standby":
        return web.json_response({"ok": False, "error": "bad became"}, status=400)
    log.info("смена роли: %s -> %s", host or "неизвестная машина", became)
    return web.json_response({"ok": True})


async def agent_update_notify(request):
    """Агентская машина только что подтянула новый код и перезапустилась.

    Уведомление идёт только основателю (notify() шлёт на TELEGRAM_CHAT_ID —
    личный чат оператора, не общий канал) и только если он не отключил его
    в настройках бота (update_alerts, по умолчанию включено). Настройка
    хранится в KV без привязки к владельцу счёта — она про машины, а не
    про чьи-то счета, и видна в боте только основателю.
    """
    check_token(request)
    data = await _agent_json(request)
    host = _agent_host(data.get("host"), required=False) or "неизвестная машина"
    commit = str(data.get("commit") or "")[:8]
    # агент шлёт сюда же и автоматический откат плохого обновления
    # (_report_rollback): commit — рабочий, на который вернулся, rollback_from —
    # тот, что не подтвердил себя. Раньше откат читался как «подтянул новый код»
    rolled_back = str(data.get("rollback_from") or "")[:8]
    db = request.app[DB_KEY]
    if partner.kv_get(db, "update_alerts") != "0":
        who = html.escape(host)
        if rolled_back:
            text = (f"⏪ <b>Агент откатил обновление</b>\n{partner.THIN}\n"
                    f"<b>{who}</b>: код {html.escape(rolled_back)} не подтвердил себя "
                    f"после перезапуска — вернулся на рабочий"
                    + (f" {html.escape(commit)}" if commit else "") + ".")
        else:
            text = (f"🔄 <b>Агент обновился</b>\n{partner.THIN}\n"
                    f"<b>{who}</b> подтянул новый код"
                    + (f" ({html.escape(commit)})" if commit else "") + " и перезапустился.")
        fire(notify(request.app, text))
    if rolled_back:
        log.warning("агент откатился: %s %s -> %s", host, rolled_back, commit or "?")
    else:
        log.info("агент обновился: %s -> %s", host, commit or "?")
    return web.json_response({"ok": True})


async def agent_update_report(request):
    """Резервная машина отчиталась: работает на таком-то коммите столько-то.

    Канареечный деплой: standby не трогает терминал, поэтому обновляется на
    новый код сразу и без риска. primary мог бы обновиться следом за ним, но
    ждёт, пока станет видно, что standby на новом коде уже какое-то время не
    падал (через тот же /agent/sync — если синк не прервался, значит код
    рабочий) — прежде чем самому рисковать активной сессией в терминале.
    """
    check_token(request)
    data = await _agent_json(request)
    host = _agent_host(data.get("host"), required=False)
    commit = data.get("commit")
    # коммит становится частью ключа canary:<host>:<commit> и шаблона LIKE в
    # agent_update_status — «%» или «_» в нём совпали бы с чужими записями
    if not host or not isinstance(commit, str) or not COMMIT_RE.fullmatch(commit):
        return web.json_response({"ok": False}, status=400)
    db = request.app[DB_KEY]
    blocked = str(data.get("blocked") or "").strip()[:120]
    if blocked:
        # причина, по которой машина не может обновиться (грязная рабочая копия,
        # незапушенный коммит) — панель сервиса показывает её вместо молчания
        partner.kv_set(db, f"machine_blocked:{host}", f"{utcnow().isoformat()}|{blocked}")
    # первая метка по этому (host, commit) остаётся первой — она и есть
    # «с какого момента standby живёт на этом коде», а не последний репорт
    key = f"canary:{host}:{commit}"
    if not partner.kv_get(db, key):
        partner.kv_set(db, key, utcnow().isoformat())
    partner.kv_set(db, "canary_latest_commit", commit)
    partner.kv_set(db, f"machine_commit:{host}", commit)
    partner.kv_set(db, f"canary_latest_seen:{host}", utcnow().isoformat())
    return web.json_response({"ok": True})


def canary_age(db, commit: str) -> float | None:
    """Сколько секунд какая-то машина подтверждённо прожила на этом коммите.

    Раньше это было «сколько прошло с первого отчёта», и канарейка, упавшая
    через минуту после обновления (или откатившаяся), через CANARY_DELAY всё
    равно разрешала основной машине обновиться на тот же код — «обкатку»
    засчитывало само время, а не работа. Теперь в зачёт идёт только отрезок
    от первого до последнего отчёта машины, и только пока она всё ещё на
    этом коммите. У живой канарейки последний отчёт — секунды назад, так что
    для неё число то же, что и раньше.
    """
    if not commit or not COMMIT_RE.fullmatch(commit):
        return None
    best = None
    firsts = partner.kv_prefix(db, "canary:")
    commits = partner.kv_prefix(db, "machine_commit:")
    seens = partner.kv_prefix(db, "canary_latest_seen:")
    suffix = f":{commit}"
    for key, raw_first in firsts.items():
        if not key.endswith(suffix):
            continue
        host = key[len("canary:"):-len(suffix)]
        if not host:
            continue
        if commits.get(f"machine_commit:{host}") != commit:
            continue        # машина ушла с этого кода: откатилась или обновилась дальше
        try:
            first = datetime.fromisoformat(raw_first or "")
        except ValueError:
            continue
        try:
            last = datetime.fromisoformat(seens.get(f"canary_latest_seen:{host}") or "")
        except ValueError:
            last = first
        lived = max(0.0, (max(last, first) - first).total_seconds())
        best = lived if best is None else max(best, lived)
    return best


def _standby_alive(db, now: datetime | None = None) -> bool:
    """Есть ли живая и НЕ выключенная резервная машина для обкатки канарейки."""
    moment = now or utcnow()
    seen = partner.kv_prefix(db, "machine_seen:")
    roles = partner.kv_prefix(db, "machine_role:")
    for key, raw_seen in seen.items():
        host = key.split(":", 1)[1]
        if coordination.is_disabled(db, host):
            continue
        role = coordination.effective_role(db, host, roles.get(f"machine_role:{host}") or "")
        if role != "standby":
            continue
        try:
            age = (moment - datetime.fromisoformat(raw_seen or "")).total_seconds()
        except ValueError:
            continue
        if age < 180:
            return True
    return False


async def agent_update_status(request):
    """Можно ли обновляться на этот коммит — и сколько кто-то на нём проработал."""
    check_token(request)
    db = request.app[DB_KEY]
    age = canary_age(db, request.query.get("commit", ""))
    return web.json_response({
        "canary_age_seconds": round(age) if age is not None else None,
        "standby_alive": _standby_alive(db),
    })


def _normalize_machine_role(host: str, role: str, db=None) -> str:
    """Определяет роль машины по политике кластера:
    Компьютер пользователя (lancaster) — ВСЕГДА основная машина (primary).
    Ноутбук (DESKTOP-K8QLLI2 или любой другой) — ВСЕГДА резервная машина (standby).
    Если хозяин назначил приоритетную машину в панели «Сервис» (db передан), его выбор важнее.
    """
    if db is not None:
        return coordination.effective_role(db, host, role)
    h = host.strip().lower()
    if h == "lancaster":
        return "primary"
    if "desktop" in h or h == "desktop-k8qlli2":
        return "standby"
    return role if role in ("primary", "standby") else "standby"


def _clean_legacy_tasks(raw) -> list[str] | None:
    if raw is None or not isinstance(raw, list):
        return None
    return [x.strip()[:64] for x in raw if isinstance(x, str) and x.strip()][:4]


async def agent_heartbeat(request):
    """Машина в резерве отмечается: жива, ждёт молча — она не шлёт agent_sync
    (терминал не опрашивает), и без этого сервер не знал бы её hostname."""
    check_token(request)
    data = await _agent_json(request)
    host = _agent_host(data.get("host"), required=False)
    if not host:
        return web.json_response({"ok": False}, status=400)
    db = request.app[DB_KEY]
    partner.kv_set(db, f"machine_seen:{host}", utcnow().isoformat())
    raw_role = str(data.get("role") or "").strip().lower()
    role = _normalize_machine_role(host, raw_role, db)
    partner.kv_set(db, f"machine_role:{host}", role)
    legacy = _clean_legacy_tasks(data.get("legacy_tasks"))
    if legacy is not None:
        partner.kv_set(db, f"machine_legacy_tasks:{host}", ",".join(legacy))
    return web.json_response({"ok": True, "disabled": coordination.is_disabled(db, host)})


async def agent_machines_status(request):
    """Кто из известных машин недавно был на связи — для /status и уведомлений."""
    check_token(request)
    db = request.app[DB_KEY]
    try:
        stale_after = int(request.query.get("stale_after", 60))
    except ValueError:
        raise web.HTTPBadRequest(text="stale_after: integer required") from None
    out = {}
    for key in partner.kv_keys(db, "machine_seen:%"):
        host = key.split(":", 1)[1]
        seen = partner.kv_get(db, key)
        age = _stamp_age(seen)
        if seen and age is None:
            # битая метка не должна валить весь эндпоинт для всех машин —
            # просто не знаем возраст этой конкретной записи
            log.warning("machines_status: не разобрал метку времени %s=%r", key, seen)
        out[host] = {"seconds_ago": round(age) if age is not None else None,
                    "alive": age is not None and age < stale_after}
    return web.json_response({"machines": out,
                             "active_machine": partner.kv_get(db, "active_machine")})


def _sync_number(value, name: str, *, nonnegative: bool = False) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name}: number required")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name}: number required") from exc
    if not math.isfinite(number) or abs(number) > 1e15 or (nonnegative and number < 0):
        raise ValueError(f"{name}: out of range")
    return number


def _sync_text(value, name: str, limit: int) -> str:
    if not isinstance(value, str) or len(value) > limit or "\x00" in value:
        raise ValueError(f"{name}: invalid text")
    return value


def _sync_flag(value, name: str) -> bool:
    if type(value) is bool:
        return value
    if type(value) is int and value in (0, 1):
        return bool(value)
    raise ValueError(f"{name}: boolean required")


def _sync_payload(data: dict) -> tuple[int, dict, list[dict], bool]:
    """Validate the whole packet before touching state, deals or commands."""
    if not isinstance(data, dict):
        raise ValueError("object required")
    login = data.get("login")
    if type(login) not in (int, str) or not str(login).isdigit() or not 0 < int(login) < 2**63:
        raise ValueError("login: positive integer required")
    login = int(login)
    state = {
        "balance": _sync_number(data.get("balance"), "balance"),
        "equity": _sync_number(data.get("equity"), "equity"),
        "currency": _sync_text(data.get("currency"), "currency", 16),
        "server": _sync_text(data.get("server"), "server", 128),
        "capital_hist": None if data.get("capital_hist") is None else
            _sync_number(data["capital_hist"], "capital_hist"),
    }
    if not state["currency"].strip() or not state["server"].strip():
        raise ValueError("currency/server: required")
    command_done = _sync_flag(data.get("command_done", False), "command_done")
    command_id = data.get("command_id")
    if command_id is not None and (not isinstance(command_id, str) or
                                   len(command_id) != 32 or
                                   any(ch not in "0123456789abcdef" for ch in command_id)):
        raise ValueError("command_id: invalid identifier")
    incoming = data.get("deals")
    if not isinstance(incoming, list) or len(incoming) > 50000:
        raise ValueError("deals: invalid list")
    deals = []
    tickets = set()
    for index, row in enumerate(incoming):
        label = f"deals[{index}]"
        if not isinstance(row, dict):
            raise ValueError(f"{label}: object required")
        ticket = row.get("ticket")
        if type(ticket) not in (int, str) or not str(ticket).isdigit() or not 0 < int(ticket) < 2**63:
            raise ValueError(f"{label}.ticket: positive integer required")
        ticket = int(ticket)
        if ticket in tickets:
            raise ValueError(f"{label}.ticket: duplicate in packet")
        tickets.add(ticket)
        raw_time = row.get("time")
        if not isinstance(raw_time, str):
            raise ValueError(f"{label}.time: ISO timestamp required")
        try:
            when = datetime.fromisoformat(raw_time)
        except ValueError as exc:
            raise ValueError(f"{label}.time: invalid timestamp") from exc
        if when.tzinfo is not None or not 2000 <= when.year <= 2100:
            raise ValueError(f"{label}.time: UTC naive timestamp required")
        deal = {"ticket": ticket, "time": when.isoformat()}
        for field, limit in (("symbol", 64), ("side", 8), ("comment", 1024)):
            deal[field] = _sync_text(row.get(field), f"{label}.{field}", limit)
        if deal["side"] not in ("", "BUY", "SELL"):
            raise ValueError(f"{label}.side: invalid value")
        for field in ("volume", "price", "profit", "swap", "commission", "net"):
            deal[field] = _sync_number(row.get(field), f"{label}.{field}",
                                       nonnegative=field in ("volume", "price"))
        for field in ("is_balance", "is_closing", "is_opening"):
            deal[field] = _sync_flag(row.get(field), f"{label}.{field}")
        # номер позиции MT5 — необязателен: старые агенты его не присылают
        position = row.get("position", 0) or 0
        if type(position) is not int or not 0 <= position < 2**63:
            raise ValueError(f"{label}.position: non-negative integer required")
        deal["position"] = position or None
        if sum(deal[field] for field in ("is_balance", "is_closing", "is_opening")) > 1:
            raise ValueError(f"{label}: contradictory flags")
        deals.append(deal)
    return login, state, deals, command_done, command_id


async def agent_sync(request):
    """Агент прислал состояние счёта и новые сделки."""
    check_token(request)
    try:
        data = await request.json()
        if not isinstance(data, dict):
            raise ValueError("object required")
    except (ValueError, TypeError, KeyError, OverflowError) as e:
        raise web.HTTPBadRequest(text=f"bad payload: {e}")
    db = request.app[TRADES_KEY]
    control_db = request.app[DB_KEY]
    raw_host, session = data.get("host"), data.get("session")
    host = _agent_host(raw_host, required=False)
    if session is not None and (not host or not isinstance(session, str) or "\x00" in session or not 1 <= len(session) <= 128):
        raise web.HTTPBadRequest(text="invalid agent identity")
    if host and coordination.is_disabled(control_db, host):
        raise web.HTTPConflict(text="machine disabled by owner")
    if session is not None:
        if not coordination.permits(control_db, host, session):
            raise web.HTTPConflict(text="polling lease lost")
    elif not coordination.may_poll_anonymously(control_db):
        raise web.HTTPConflict(text="polling lease lost")
    try:
        login, state, deals, command_done, command_id = _sync_payload(data)
    except (ValueError, TypeError, KeyError, OverflowError) as e:
        raise web.HTTPBadRequest(text=f"bad payload: {e}")
    if session is None and host and not coordination.authorize(control_db, host, None):
        raise web.HTTPConflict(text="polling lease lost")

    reported_server = state["server"].strip()
    # имя владельца из MT5 необязательно: непригодное (не строка, слишком
    # длинное) просто не трогает accounts.json, а не отвергает весь пакет —
    # из-за одной подписи не должен останавливаться поток сделок
    holder = data.get("holder")
    reported_holder = (holder.strip() if isinstance(holder, str) and len(holder) <= 128
                       and "\x00" not in holder else "")

    def update_accounts():
        import trades
        if not reported_server and not reported_holder:
            return
        # Keep the account file update inside the SQLite transaction's
        # success boundary: an account-file error rolls the sync back too.
        with locked(accounts.PATH):
            all_accounts = accounts._read()
            changed = False
            for acc in all_accounts:
                try:
                    acc_login = int(acc.get("login", -1))
                except (TypeError, ValueError):
                    continue
                if acc_login != login:
                    continue
                if state["balance"] == 0 and acc.get("base") is not None:
                    since = datetime.fromisoformat(acc["base_at"]) if acc.get("base_at") else datetime(2000, 1, 1)
                    # Агент присылает только новые тикеты: вывод мог быть сохранён до обновления сервера.
                    history = store.fetch(db, login, since, datetime.max)
                    if any(r["is_balance"] and r["net"] < 0 and trades.is_transfer(r)
                           and not trades.is_profit_side(r) for r in history):
                        acc["base"] = None
                        acc["base_at"] = None
                        changed = True
                if reported_server and acc.get("server") != reported_server:
                    acc["server"] = reported_server; changed = True
                if reported_holder and acc.get("holder") != reported_holder:
                    acc["holder"] = reported_holder; changed = True
            if changed:
                accounts.save(all_accounts)

    try:
        new = store.save_sync(db, login, state, deals, command_done, command_id,
                              before_commit=update_accounts)
    except store.ServerMismatchError as exc:
        log.error("rejecting sync for login %s: %s", login, exc)
        raise web.HTTPConflict(text="account server does not match stored state") from exc
    except sqlite3.DatabaseError as exc:
        log.warning("temporary database failure during sync for %s: %s", login, exc)
        raise web.HTTPServiceUnavailable(text="database temporarily busy")
    except (OSError, ValueError) as exc:
        log.warning("temporary account-file failure during sync for %s: %s", login, exc)
        raise web.HTTPServiceUnavailable(text="account data temporarily unavailable") from exc
    if new:
        log.info("счёт %s: %d новых сделок", login, new)
        # новые сделки — у владельцев счёта (и гостей с копией) TagMarket обновится сразу
        try:
            import live
            live.bump(request.app[DB_KEY], {str(a.get("owner")) for a in accounts.load()
                                          if int(a.get("login", -1)) == login}, "tagmarket")
        except Exception:
            log.exception("не отметил обновление TagMarket для живой синхронизации")

    if host:
        kvdb = request.app[DB_KEY]
        partner.kv_set(kvdb, "active_machine", host)
        partner.kv_set(kvdb, f"machine_seen:{host}", utcnow().isoformat())
        partner.kv_set(kvdb, f"machine_sync:{host}", utcnow().isoformat())
        raw_role = str(data.get("role") or "").strip().lower()
        role = _normalize_machine_role(host, raw_role, kvdb)
        partner.kv_set(kvdb, f"machine_role:{host}", role)
        coordination.renew(kvdb, host, session)
    return web.json_response({"ok": True, "new": new})


def _candle_row(raw) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("candle: object required")
    time_text = _sync_text(raw.get("time"), "candle.time", 40)
    try:
        parsed = datetime.fromisoformat(time_text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("candle.time: invalid ISO datetime") from exc
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    if not 2000 <= parsed.year <= 2100:
        raise ValueError("candle.time: out of range")
    return {"time": parsed.isoformat(),
            "open": _sync_number(raw.get("open"), "candle.open", nonnegative=True),
            "high": _sync_number(raw.get("high"), "candle.high", nonnegative=True),
            "low": _sync_number(raw.get("low"), "candle.low", nonnegative=True),
            "close": _sync_number(raw.get("close"), "candle.close", nonnegative=True)}


async def agent_candles(request):
    """Агент прислал общие свечи XAUUSD для графика цены."""
    check_token(request)
    try:
        data = await request.json()
        if not isinstance(data, dict):
            raise ValueError("object required")
        control_db = request.app[DB_KEY]
        # Старые агенты не передают идентификатор для свечей; если аренда уже
        # занята активной машиной, анонимную загрузку отсекаем.
        if "host" in data or "session" in data:
            host = _agent_host(data.get("host"))
            session = data.get("session")
            if not isinstance(session, str) or "\x00" in session or not 1 <= len(session) <= 128:
                raise ValueError("invalid agent identity")
            if coordination.is_disabled(control_db, host) or not coordination.permits(control_db, host, session):
                raise web.HTTPConflict(text="polling lease lost")
        elif not coordination.may_poll_anonymously(control_db):
            raise web.HTTPConflict(text="polling lease lost")
        rows = data.get("candles")
        if not isinstance(rows, list) or len(rows) > 10000:
            raise ValueError("candles: list required")
        candles = [_candle_row(r) for r in rows]
    except (ValueError, TypeError, KeyError, OverflowError) as e:
        raise web.HTTPBadRequest(text=f"bad payload: {e}")
    db = request.app[TRADES_KEY]
    try:
        with db:
            new = store.save_candles(db, candles, commit=False)
            store.trim_candles(db, commit=False)
    except sqlite3.DatabaseError as exc:
        log.warning("temporary database failure during candle sync: %s", exc)
        raise web.HTTPServiceUnavailable(text="database temporarily busy")
    return web.json_response({"ok": True, "new": new})


async def agent_claim(request):
    check_token(request)
    try:
        data = await request.json()
        raw_host, session, role = data["host"], data["session"], data["role"]
        if (not isinstance(raw_host, str) or "\x00" in raw_host or not 1 <= len(raw_host.strip()) <= 128
                or not isinstance(session, str) or "\x00" in session or not 16 <= len(session) <= 128
                or role not in ("primary", "standby")):
            raise ValueError("invalid agent identity")
        host = raw_host.strip()
    except (ValueError, TypeError, KeyError):
        raise web.HTTPBadRequest(text="invalid agent identity")
    legacy = _clean_legacy_tasks(data.get("legacy_tasks"))
    if legacy is not None:
        partner.kv_set(request.app[DB_KEY], f"machine_legacy_tasks:{host}", ",".join(legacy))
    if coordination.is_disabled(request.app[DB_KEY], host):
        # хозяин выключил машину: аренду она не получит, пока её не включат
        partner.kv_set(request.app[DB_KEY], f"machine_seen:{host}", utcnow().isoformat())
        return web.json_response({"granted": False, "owner": None, "ttl": coordination.TTL,
                                  "retry_after": 60, "disabled": True})
    role = _normalize_machine_role(host, role, request.app[DB_KEY])
    result = coordination.claim(request.app[DB_KEY], host, session, role)
    # машина, которая умеет просить аренду, — на актуальном коде; по отсутствию
    # этой отметки панель сервиса отличает резерв на старом коде, который
    # заменить основную не сможет
    partner.kv_set(request.app[DB_KEY], f"machine_claim:{host}", utcnow().isoformat())
    return web.json_response(result)


async def agent_release(request):
    check_token(request)
    try:
        data = await request.json()
        raw_host, session = data["host"], data["session"]
        if (not isinstance(raw_host, str) or "\x00" in raw_host or not 1 <= len(raw_host.strip()) <= 128
                or not isinstance(session, str) or "\x00" in session or not 1 <= len(session) <= 128):
            raise ValueError("invalid agent identity")
        host = raw_host.strip()
    except (ValueError, TypeError, KeyError):
        raise web.HTTPBadRequest(text="invalid agent identity")
    coordination.release(request.app[DB_KEY], host, session)
    return web.json_response({"ok": True})


async def main():
    ensure_token()
    import aiohttp
    # Telegram initData, webhook payloads and broadcasts are small; reject
    # unexpectedly large bodies before they reach JSON/form parsers.
    # Telegram media broadcasts are capped at 20 MiB by the API handler;
    # leave a small multipart overhead margin here.
    app = web.Application(client_max_size=22 * 1024 * 1024)
    setup_webhook_outbox(app)
    app[DB_KEY] = partner.open_db()
    # Telegram недоступен с сервера напрямую (Москва) — те же прокси, что у бота.
    # Храним весь список для fallback при сбое одного IP
    proxies = [p.strip() for p in os.getenv("TELEGRAM_PROXY", "").split(",") if p.strip()]
    app["proxies"] = proxies
    app["proxy"] = proxies[0] if proxies else None
    app["tg"] = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
    app[TRADES_KEY] = store.open_db()
    import miniapp
    miniapp.setup(app)
    app.router.add_route("*", "/hook/registration", on_registration)
    app.router.add_route("*", "/hook/deposit", on_deposit)
    app.router.add_get("/health", health)
    app.router.add_get("/status", status)
    app.router.add_get("/agent/accounts", agent_accounts)
    app.router.add_get("/agent/env", agent_env)
    app.router.add_post("/agent/sync", agent_sync)
    app.router.add_post("/agent/candles", agent_candles)
    app.router.add_post("/agent/claim", agent_claim)
    app.router.add_post("/agent/release", agent_release)
    app.router.add_post("/agent/role_change", agent_role_change)
    app.router.add_post("/agent/update_notify", agent_update_notify)
    app.router.add_post("/agent/update_report", agent_update_report)
    app.router.add_get("/agent/update_status", agent_update_status)
    app.router.add_post("/agent/heartbeat", agent_heartbeat)
    app.router.add_get("/agent/machines_status", agent_machines_status)

    runner = web.AppRunner(app)
    await runner.setup()
    # наружу нас отдаёт nginx, поэтому слушаем локально: так порт не торчит в интернет
    site = web.TCPSite(runner, HOST, PORT)
    await site.start()
    log.info("слушаю 0.0.0.0:%s — токен в URL, см. .env WEBHOOK_TOKEN", PORT)
    try:
        # Бот живёт в этом же процессе (с 23.09.2026): aiogram — это ~115 МБ,
        # и Mini App всё равно грузит его через bot.py, так что отдельная служба
        # держала вторую копию. Конец бота — SIGTERM (aiogram ловит его сам)
        # или падение — завершает процесс, systemd поднимает всё вместе
        import bot
        await bot.main()
    finally:
        await app["tg"].close()
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
