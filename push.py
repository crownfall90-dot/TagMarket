"""Мгновенные уведомления на телефон через Firebase Cloud Messaging (FCM).

Приложение для Android после входа присылает свой FCM-токен (POST /api/device/push),
он хранится у привязанного устройства. Фоновая задача сервера раз в несколько секунд
берёт новые события ленты (таблица notifications — тот же колокольчик) и отправляет
их на телефоны владельца. Сообщения «data»: уведомление рисует само приложение, и
одно событие не показывается дважды, даже если его же найдёт проверка раз в 15 минут.

Ключ сервера Firebase (JSON сервисного аккаунта) лежит в файле FCM_SERVICE_ACCOUNT
(.env, доступ только владельцу сервера). Нет ключа — модуль молчит, остаётся
проверка раз в 15 минут из приложения.

Ещё одна рассылка — «Мы обновились»: раз в минуту сервер читает latest.json релиза
приложения для Android; вышла новая версия — сразу шлёт её номер и «что нового» на
все телефоны. Приложение само решает, показывать ли: у кого она уже стоит или кто
сейчас в приложении — уведомления не будет.
"""
import asyncio
import base64
import json
import logging
import os
import threading
import time
from urllib.error import HTTPError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

from aiohttp import web

DB_KEY = web.AppKey("db", object)
TRADES_KEY = web.AppKey("trades", object)
PUSH_TASK_KEY = web.AppKey("push_task", asyncio.Task)
PUSH_RELEASE_TASK_KEY = web.AppKey("push_release_task", asyncio.Task)

log = logging.getLogger("push")
SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
EVERY = 3                    # секунд между проверками новых событий
SWEEP_EVERY = 300            # секунд между проверками напоминаний/сроков (не раз в 3 с!)
BATCH = 50
MAX_PUSH_RETRIES = 5
KEY_LAST = "push:last_id"
KEY_RELEASE = "push:release_code"
RELEASE_EVERY = 60           # секунд между проверками нового релиза
RELEASE_URL = os.getenv("ANDROID_UPDATE_URL", "").strip() or \
    "https://github.com/crownfall90-dot/TagMarket/releases/download/android-latest/latest.json"

_cache = {"token": None, "exp": 0.0, "account": None, "mtime": None}
_cache_lock = threading.Lock()
_last_sweep = 0.0
_event_retries: dict[int, int] = {}


def _require_https(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError("only https URLs allowed")
    return url


def setup(db):
    cols = {r[1] for r in db.execute("PRAGMA table_info(app_devices)")}
    if "push_token" not in cols:
        db.execute("ALTER TABLE app_devices ADD COLUMN push_token TEXT")
    db.commit()


def set_token(db, device_token, push_token) -> bool:
    """Запомнить FCM-токен устройства, с которого пришёл запрос."""
    import devices
    push_token = str(push_token or "").strip()
    if not push_token or len(push_token) > 4096 or not push_token.isprintable():
        raise ValueError("Некорректный токен уведомлений")
    with db:
        # один телефон — одна запись: токен, переехавший на другое устройство, снимаем со старого
        db.execute("UPDATE app_devices SET push_token=NULL WHERE push_token=?", (push_token,))
        n = db.execute("UPDATE app_devices SET push_token=? WHERE token_hash=?",
                       (push_token, devices._hash(device_token))).rowcount
    return bool(n)


def account():
    """Сервисный аккаунт Firebase из файла FCM_SERVICE_ACCOUNT или None."""
    path = os.getenv("FCM_SERVICE_ACCOUNT", "").strip()
    if not path or not os.path.isfile(path):
        return None
    mtime = os.path.getmtime(path)
    with _cache_lock:
        if _cache["account"] is None or _cache["mtime"] != mtime:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if data.get("type") != "service_account" or not data.get("private_key") or not data.get("project_id"):
                log.warning("FCM_SERVICE_ACCOUNT: это не ключ сервисного аккаунта Firebase")
                return None
            _cache.update(account=data, mtime=mtime, token=None, exp=0.0)
        return _cache["account"]


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _access_token(acc) -> str:
    """OAuth-токен Google для FCM: JWT, подписанный ключом сервисного аккаунта (RS256)."""
    with _cache_lock:
        if _cache["token"] and time.time() < _cache["exp"] - 60:
            return _cache["token"]
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    now = int(time.time())
    uri = _require_https(acc.get("token_uri") or "https://oauth2.googleapis.com/token")
    head = _b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    claims = _b64(json.dumps({"iss": acc["client_email"], "scope": SCOPE, "aud": uri,
                              "iat": now, "exp": now + 3600}).encode())
    key = serialization.load_pem_private_key(acc["private_key"].encode(), password=None)
    signature = key.sign(f"{head}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256())
    body = urlencode({"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                      "assertion": f"{head}.{claims}.{_b64(signature)}"}).encode()
    with urlopen(Request(uri, data=body, method="POST"), timeout=15) as r:
        data = json.loads(r.read(64 * 1024))
    with _cache_lock:
        _cache.update(token=data["access_token"], exp=time.time() + int(data.get("expires_in", 3600)))
        return _cache["token"]


def send(acc, push_token, event) -> str:
    """Отправить событие на один телефон: 'ok', 'gone' (токен больше не действует) или 'error'."""
    return send_data(acc, push_token, {"id": str(event["id"]), "kind": str(event.get("kind") or ""),
                                       "title": str(event["title"])[:160], "body": str(event.get("body") or "")[:1200]})


def send_data(acc, push_token, data) -> str:
    """Сообщение «data» на один телефон: 'ok', 'gone' (токен больше не действует) или 'error'."""
    message = {"message": {
        "token": push_token,
        "android": {"priority": "HIGH", "ttl": "86400s"},
        "data": data,
    }}
    url = _require_https(f"https://fcm.googleapis.com/v1/projects/{acc['project_id']}/messages:send")
    for attempt in range(2):
        req = Request(url, data=json.dumps(message).encode(), method="POST",
                      headers={"Authorization": f"Bearer {_access_token(acc)}",
                               "Content-Type": "application/json; charset=utf-8"})
        try:
            with urlopen(req, timeout=15):
                return "ok"
        except HTTPError as e:
            if e.code in (400, 404):
                text = e.read().decode("utf-8", "replace")
                if "UNREGISTERED" in text or ("INVALID_ARGUMENT" in text and "token" in text.lower()):
                    return "gone"
            if e.code == 401:
                with _cache_lock:
                    _cache.update(token=None, exp=0.0)
                if attempt == 0:
                    continue
            log.warning("FCM: ответ %s", e.code)
            return "error"
        except OSError as e:
            log.warning("FCM: нет связи (%s)", e)
            return "error"
    return "error"


def pending(db, last_id):
    """Новые события после last_id вместе с FCM-токенами телефонов их владельцев."""
    rows = db.execute("SELECT id,user_id,kind,title,body FROM notifications WHERE id>? ORDER BY id LIMIT ?",
                      (last_id, BATCH)).fetchall()
    out = []
    for nid, uid, kind, title, body in rows:
        tokens = [t for (t,) in db.execute(
            "SELECT push_token FROM app_devices WHERE owner_id=? AND push_token IS NOT NULL", (str(uid),))]
        out.append(({"id": nid, "kind": kind, "title": title, "body": body}, tokens))
    return out


def _run_scheduled_sweeps(db) -> None:
    """Запускает проверки сроков и напоминаний не чаще раза в SWEEP_EVERY секунд."""
    global _last_sweep
    now = time.monotonic()
    if _last_sweep and now - _last_sweep < SWEEP_EVERY:
        return
    _last_sweep = now
    try:
        import spend
        spend.check_upcoming_reminders(db)
    except Exception:
        log.exception("push: проверка напоминаний о тратах не удалась")
    try:
        import projects
        projects.check_contract_terms(db)
        projects.announce_contract_term(db)
    except Exception:
        log.exception("push: проверка сроков контрактов не удалась")
    try:
        import miniapp
        miniapp.check_account_terms(db)
    except Exception:
        log.exception("push: проверка сроков счетов TagMarket не удалась")


async def deliver(db) -> int:
    """Один проход: отправить новые события. Возвращает, сколько сообщений ушло.

    База — в потоке сервера (соединение SQLite общее), в отдельный поток уходит
    только сетевой запрос к Google."""
    import partner
    _run_scheduled_sweeps(db)
    acc = account()
    newest = db.execute("SELECT COALESCE(MAX(id),0) FROM notifications").fetchone()[0]
    raw = partner.kv_get(db, KEY_LAST)
    if acc is None or raw is None:
        # первый запуск (или ключа нет): не рассылаем накопленную историю
        partner.kv_set(db, KEY_LAST, str(newest))
        return 0
    last, sent = int(raw), 0
    for event, tokens in pending(db, last):
        had_transient_error = False
        for tok in tokens:
            result = await asyncio.to_thread(send, acc, tok, event)
            if result == "gone":
                with db:
                    db.execute("UPDATE app_devices SET push_token=NULL WHERE push_token=?", (tok,))
            elif result == "error":
                had_transient_error = True
            sent += result == "ok"
        if had_transient_error:
            eid = int(event["id"])
            tries = _event_retries.get(eid, 0) + 1
            if tries < MAX_PUSH_RETRIES:
                _event_retries[eid] = tries
                break
            _event_retries.pop(eid, None)
            log.warning("FCM: событие %d пропущено после %d неудачных попыток", eid, tries)
        else:
            _event_retries.pop(int(event["id"]), None)
        last = event["id"]
        partner.kv_set(db, KEY_LAST, str(last))
    return sent


def fetch_release():
    """latest.json релиза: {"code", "name", "notes"} или None."""
    try:
        base = _require_https(RELEASE_URL)
        sep = "&" if "?" in base else "?"
        with urlopen(Request(base + f"{sep}t={int(time.time()) // 60}",
                             headers={"User-Agent": "Platformer-server"}), timeout=15) as r:
            raw = r.read(64 * 1024 + 1)
        if len(raw) > 64 * 1024:
            return None
        data = json.loads(raw)
        if not isinstance(data, dict):
            return None
        raw_code = data.get("versionCode")
        if type(raw_code) is not int or raw_code <= 0:
            return None
        raw_notes = data.get("notes")
        notes = ([str(n).strip()[:160] for n in raw_notes if isinstance(n, str) and n.strip()][:3]
                 if isinstance(raw_notes, list) else [])
        return {"code": raw_code, "name": str(data.get("versionName") or "")[:32], "notes": notes}
    except (OSError, ValueError, KeyError, TypeError):
        return None


async def announce_release(db) -> int:
    """Вышла новая версия приложения — «Мы обновились» на все телефоны. Возвращает, сколько ушло.
    Первый запуск только запоминает текущую версию, чтобы не рассылать старый релиз."""
    import partner
    acc = account()
    release = await asyncio.to_thread(fetch_release)
    if release is None:
        return 0
    raw = partner.kv_get(db, KEY_RELEASE)
    if raw is None or acc is None or release["code"] <= int(raw):
        if raw is None or release["code"] > int(raw):
            partner.kv_set(db, KEY_RELEASE, str(release["code"]))
        return 0
    partner.kv_set(db, KEY_RELEASE, str(release["code"]))
    data = {"kind": "app_update", "code": str(release["code"]), "version": release["name"],
            "notes": "\n".join(release["notes"])}
    tokens = [t for (t,) in db.execute("SELECT DISTINCT push_token FROM app_devices WHERE push_token IS NOT NULL")]
    sent = 0
    for tok in tokens:
        result = await asyncio.to_thread(send_data, acc, tok, data)
        if result == "gone":
            with db:
                db.execute("UPDATE app_devices SET push_token=NULL WHERE push_token=?", (tok,))
        sent += result == "ok"
    log.info("push: «Мы обновились» %s — на %d телефонов", release["name"], sent)
    return sent


async def release_loop(app):
    """Проверка нового релиза приложения, пока работает сервер."""
    db = app[DB_KEY]
    while True:
        try:
            await announce_release(db)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("push: проверка релиза не удалась")
        await asyncio.sleep(RELEASE_EVERY)


async def loop(app):
    """Фоновая рассылка, пока работает сервер."""
    db = app[DB_KEY]
    while True:
        try:
            await deliver(db)
        except asyncio.CancelledError:
            raise
        except Exception:             # сбой одной рассылки не должен останавливать остальные
            log.exception("push: рассылка не удалась")
        await asyncio.sleep(EVERY)


async def start(app):
    app[PUSH_TASK_KEY] = asyncio.create_task(loop(app))
    app[PUSH_RELEASE_TASK_KEY] = asyncio.create_task(release_loop(app))


async def stop(app):
    for key in (PUSH_TASK_KEY, PUSH_RELEASE_TASK_KEY):
        task = app.get(key)
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
