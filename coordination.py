"""Server-clock, non-preemptive polling lease shared by all agent machines."""
import json
import time

KEY = "polling_lease"
TTL = 180
LEGACY = "legacy"       # «сессия» агента на коде до аренды: он её не присылает


def read(db):
    """Текущая аренда или None. Нечитаемое значение — как отсутствие аренды:
    иначе одна битая запись навсегда роняла claim/renew/permits (KeyError на
    ["host"] у JSON правильного синтаксиса, но не той формы)."""
    row = db.execute("SELECT value FROM kv WHERE key=?", (KEY,)).fetchone()
    if not row:
        return None
    try:
        lease = json.loads(row[0])
    except (TypeError, ValueError):
        return None
    if (not isinstance(lease, dict) or not isinstance(lease.get("host"), str)
            or not isinstance(lease.get("session"), str)
            or isinstance(lease.get("expires"), bool)
            or not isinstance(lease.get("expires"), (int, float))):
        return None
    return lease


def _begin_immediate(db):
    if db.in_transaction:
        db.commit()
    db.execute("BEGIN IMMEDIATE")


def claim(db, host, session, role, now=None):
    now = time.time() if now is None else now
    # BEGIN IMMEDIATE serializes claims even across multiple web workers.
    _begin_immediate(db)
    try:
        current = read(db)
        own = current and (current["host"], current["session"]) == (host, session)
        expired = current and current["expires"] <= now
        # Primary всегда перехватывает у не-primary держателя, даже если его
        # аренда ещё не истекла — так и просили: основная забирает себе
        # всегда, резерв работает только пока основная реально не отвечает.
        preempt = (role == "primary" and current and not own
                   and current.get("role") != "primary")
        # A process that stopped producing data gives another machine a full
        # lease window to take over instead of reacquiring on each retry.
        granted = (not current or (own and not expired) or preempt
                   or (expired and (not own or now >= current["expires"] + TTL)))
        # своя протухшая аренда ждёт ещё целое окно перехвата — без этого
        # retry_after в нём вырождался в 1 секунду при реальных ~180
        wait_until = current["expires"] + (TTL if expired and own else 0) if current else now
        if granted and (not own or expired):
            current = {"host": host, "session": session, "role": role,
                       "expires": now + TTL}
            db.execute("INSERT OR REPLACE INTO kv(key,value) VALUES (?,?)",
                       (KEY, json.dumps(current)))
            wait_until = current["expires"]
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"granted": bool(granted), "owner": current["host"],
            "ttl": TTL, "retry_after": max(1, int(wait_until - now))}


def release(db, host, session):
    """Освободить аренду досрочно при штатном выходе или перезапуске владельца."""
    _begin_immediate(db)
    try:
        current = read(db)
        if current and (current["host"], current["session"]) == (host, session):
            db.execute("DELETE FROM kv WHERE key=?", (KEY,))
        db.commit()
    except Exception:
        db.rollback()
        raise


def renew(db, host, session, now=None):
    """Only successful uploads extend ownership; heartbeat alone is not health."""
    now = time.time() if now is None else now
    _begin_immediate(db)
    try:
        current = read(db)
        if current and current["expires"] > now and (current["host"], current["session"]) == (host, session or LEGACY):
            current["expires"] = now + TTL
            db.execute("UPDATE kv SET value=? WHERE key=?", (json.dumps(current), KEY))
        db.commit()
    except Exception:
        db.rollback()
        raise


def permits(db, host, session, now=None):
    lease = read(db)
    now = time.time() if now is None else now
    # Before rollout starts, legacy clients continue working. Once elected,
    # the owner is fenced: stale/legacy uploads cannot overwrite its data.
    return not lease or (lease["expires"] > now and
                         (lease["host"], lease["session"]) == (host, session or LEGACY))


def may_poll_anonymously(db, now=None):
    """Может ли получить список счетов клиент без сессии (агент до аренды).

    Такой клиент не присылает ни хоста, ни сессии, поэтому «кто он» неизвестно;
    пока аренда у живого владельца — он отстранён, а когда её нет или она
    истекла (основная машина офлайн) — пускаем, дальше его закрепит authorize().
    """
    lease = read(db)
    now = time.time() if now is None else now
    # session==LEGACY тоже "без сессии" по факту — но у неё уже есть владелец
    # (host), а сюда попадают клиенты без единого опознавательного признака.
    # Читать счета целиком с паролями MT5 может только тот, у кого аренды нет
    # вовсе или она истекла — не "любой, кто узнал WEBHOOK_TOKEN".
    return not lease or lease["expires"] <= now


def authorize(db, host, session, now=None):
    """Право писать данные. Клиент с сессией — по аренде, как раньше.

    Клиент без сессии — резерв на коде до аренды: до этого сервер отстранял его
    навсегда, и когда основная машина уходила офлайн, заменить её было некому
    (аренда истекала, /agent/claim он не знает, любая его загрузка получала
    409). Теперь он захватывает аренду обычным образом: только если её нет
    или она истекла, и тогда держит её на общих основаниях — вернувшаяся
    основная его не вытесняет.
    """
    if session:
        return permits(db, host, session, now)
    return claim(db, host, LEGACY, "legacy", now)["granted"]


# ── выбор хозяина ─────────────────────────────────────────────────────────
# Хозяин из панели «Сервис» может назначить приоритетную машину и выключить
# любую другую целиком. Выбор лежит в kv и важнее политики по имени машины.
PRIMARY_KEY = "primary_machine"


def _kv_get(db, key):
    row = db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def _kv_set(db, key, value):
    db.execute("INSERT OR REPLACE INTO kv(key,value) VALUES (?,?)", (key, value))


def primary_override(db):
    """Машина, которую хозяин назначил приоритетной; None — работает политика по имени."""
    return (_kv_get(db, PRIMARY_KEY) or "").strip() or None


def effective_role(db, host, requested=None):
    """Роль машины: выбор хозяина, иначе политика по имени, иначе то, что она просит."""
    h = (host or "").strip().lower()
    chosen = primary_override(db)
    if chosen:
        return "primary" if h == chosen.lower() else "standby"
    if h == "lancaster":
        return "primary"
    if "desktop" in h:
        return "standby"
    return requested if requested in ("primary", "standby") else "standby"


def is_disabled(db, host):
    raw = (host or "").strip()
    if not raw:
        return False
    low = raw.lower()
    if _kv_get(db, f"machine_disabled:{raw}") == "1":
        return True
    if low != raw and _kv_get(db, f"machine_disabled:{low}") == "1":
        return True
    rows = db.execute("SELECT key, value FROM kv WHERE key LIKE 'machine_disabled:%'").fetchall()
    return any(k.split(":", 1)[1].strip().lower() == low and v == "1" for k, v in rows)


def set_primary(db, host):
    """Назначает приоритетную машину. Включает её, если она была выключена, и
    разжалует действующего держателя аренды в резерв — иначе новая основная не
    смогла бы перехватить: primary перехватывает только у не-primary."""
    host = (host or "").strip()
    if not host:
        raise ValueError("Укажите машину")
    _begin_immediate(db)
    try:
        _kv_set(db, PRIMARY_KEY, host)
        low = host.lower()
        for (key,) in db.execute("SELECT key FROM kv WHERE key LIKE 'machine_disabled:%'").fetchall():
            if key.split(":", 1)[1].strip().lower() == low:
                _kv_set(db, key, "0")
        _kv_set(db, f"machine_disabled:{host}", "0")
        lease = read(db)
        if lease:
            lease["role"] = "primary" if lease["host"].lower() == low else "standby"
            _kv_set(db, KEY, json.dumps(lease))
        db.commit()
    except Exception:
        db.rollback()
        raise


def set_disabled(db, host, disabled):
    """Выключает машину целиком (она не опрашивает терминал и не шлёт данные) или включает.

    Приоритетную выключить нельзя: сначала назначьте основной другую. У
    выключаемой машины забираем аренду, чтобы резерв подхватил сразу."""
    host = (host or "").strip()
    if not host:
        raise ValueError("Укажите машину")
    if disabled and effective_role(db, host) == "primary":
        raise ValueError("Приоритетную машину выключить нельзя — сначала назначьте основной другую")
    _begin_immediate(db)
    try:
        low = host.lower()
        val = "1" if disabled else "0"
        for (key,) in db.execute("SELECT key FROM kv WHERE key LIKE 'machine_disabled:%'").fetchall():
            if key.split(":", 1)[1].strip().lower() == low:
                _kv_set(db, key, val)
        _kv_set(db, f"machine_disabled:{host}", val)
        lease = read(db)
        if disabled and lease and lease["host"].lower() == low:
            db.execute("DELETE FROM kv WHERE key=?", (KEY,))
        db.commit()
    except Exception:
        db.rollback()
        raise
