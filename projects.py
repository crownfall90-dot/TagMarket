"""User projects in the server SQLite database; independent of MT5 accounts."""
from decimal import Decimal
from datetime import date, datetime, timedelta, timezone
import calendar
import math
import uuid

CURRENCIES = {"USD", "RUB", "BYN"}
PERIODS = {"day", "week", "month"}
MAX_AMOUNT = 1_000_000_000_000
MAX_RATE = 1000
MAX_ACCOUNTS = 100
# Новое правило начисления (день начала и сегодняшний день идут в счёт) действует только для проектов, созданных
# с этой даты; более ранние считаются по прежнему правилу, чтобы их балансы не менялись
NEW_ACCRUAL_FROM = "2026-11-12"


def setup(db):
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS projects (
            id TEXT PRIMARY KEY,
            owner_id TEXT NOT NULL,
            name TEXT NOT NULL CHECK(length(name) BETWEEN 1 AND 96),
            currency TEXT NOT NULL CHECK(currency IN ('USD','RUB','BYN')),
            rate_percent REAL NOT NULL CHECK(rate_percent BETWEEN 0 AND 1000),
            period TEXT NOT NULL CHECK(period IN ('day','week','month')),
            multi INTEGER NOT NULL CHECK(multi IN (0,1)),
            business_days_only INTEGER NOT NULL DEFAULT 0 CHECK(business_days_only IN (0,1)),
            capitalization INTEGER NOT NULL DEFAULT 0 CHECK(capitalization IN (0,1)),
            capitalization_from TEXT
        );
        CREATE INDEX IF NOT EXISTS projects_owner ON projects(owner_id);
        CREATE TABLE IF NOT EXISTS project_accounts (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            name TEXT NOT NULL DEFAULT '' CHECK(length(name) <= 96),
            amount_cents INTEGER NOT NULL CHECK(amount_cents > 0 AND amount_cents <= 100000000000000),
            position INTEGER NOT NULL,
            rate_percent REAL CHECK(rate_percent IS NULL OR rate_percent BETWEEN 0 AND 1000),
            capitalization INTEGER CHECK(capitalization IS NULL OR capitalization IN (0,1)),
            capitalization_from TEXT,
            bonus_cents INTEGER,
            bonus_activated_at TEXT,
            bonus_expires_at TEXT,
            bonus_capitalization INTEGER NOT NULL DEFAULT 0 CHECK(bonus_capitalization IN (0,1)),
            fixed_income_cents INTEGER CHECK(fixed_income_cents IS NULL OR (fixed_income_cents > 0 AND fixed_income_cents <= 100000000000000))
        );
        CREATE INDEX IF NOT EXISTS project_accounts_project ON project_accounts(project_id, position);
    """)
    for table, fields in {
        "projects": {"business_days_only":"INTEGER NOT NULL DEFAULT 0 CHECK(business_days_only IN (0,1))", "capitalization":"INTEGER NOT NULL DEFAULT 0 CHECK(capitalization IN (0,1))", "capitalization_from":"TEXT", "income_fixed_cents":"INTEGER CHECK(income_fixed_cents IS NULL OR income_fixed_cents > 0)", "income_from":"TEXT", "paused_at":"TEXT", "hidden":"INTEGER NOT NULL DEFAULT 0 CHECK(hidden IN (0,1))"},
        "project_accounts": {"rate_percent":"REAL CHECK(rate_percent IS NULL OR rate_percent BETWEEN 0 AND 1000)", "capitalization":"INTEGER CHECK(capitalization IS NULL OR capitalization IN (0,1))", "capitalization_from":"TEXT", "bonus_cents":"INTEGER", "bonus_activated_at":"TEXT", "bonus_expires_at":"TEXT", "bonus_capitalization":"INTEGER NOT NULL DEFAULT 0 CHECK(bonus_capitalization IN (0,1))", "fixed_income_cents":"INTEGER CHECK(fixed_income_cents IS NULL OR (fixed_income_cents > 0 AND fixed_income_cents <= 100000000000000))", "income_from":"TEXT", "paused_at":"TEXT", "paused_days":"INTEGER NOT NULL DEFAULT 0", "hidden":"INTEGER NOT NULL DEFAULT 0 CHECK(hidden IN (0,1))"},
    }.items():
        existing = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
        for name, definition in fields.items():
            if name not in existing:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
    for table in ("project_accounts", "projects"):
        if "income_to" not in {r[1] for r in db.execute(f"PRAGMA table_info({table})")}:
            db.execute(f"ALTER TABLE {table} ADD COLUMN income_to TEXT")
    db.execute("UPDATE projects SET capitalization_from=? WHERE capitalization_from IS NULL", (today().isoformat(),))
    if "created_on" not in {r[1] for r in db.execute("PRAGMA table_info(projects)")}:
        db.execute("ALTER TABLE projects ADD COLUMN created_on TEXT")
        # дату создания раньше не хранили: по умолчанию она совпадала с датой капитализации. Проекты, у которых она с 12 ноября,
        # считаем новыми; остальные — прежними (отметка 2000-01-01), их расчёт не меняется
        db.execute("UPDATE projects SET created_on=CASE WHEN capitalization_from>=? THEN capitalization_from ELSE '2000-01-01' END", (NEW_ACCRUAL_FROM,))
    db.commit()


def today():
    return datetime.now(timezone(timedelta(hours=3))).date()


def start_date(value):
    if not isinstance(value, str):
        raise ValueError("Укажите дату начала капитализации")
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ValueError("Некорректная дата начала капитализации") from None
    if parsed.isoformat() != value or not date(2000, 1, 1) <= parsed <= today():
        raise ValueError("Дата начала: с 2000 года до сегодняшнего дня")
    return value


INCOME_AHEAD_DAYS = 3660


def income_end(value, begins=None):
    """Дата окончания начислений (срок контракта): пусто — бессрочно; не раньше даты начала."""
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError("Укажите дату окончания начислений")
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ValueError("Некорректная дата окончания начислений") from None
    if parsed.isoformat() != value or not date(2000, 1, 1) <= parsed <= today() + timedelta(days=INCOME_AHEAD_DAYS):
        raise ValueError("Дата окончания: с 2000 года и не дальше 10 лет вперёд")
    if begins and value <= begins:
        raise ValueError("Дата окончания должна быть позже даты начала начислений")
    return value


def income_date(value):
    """Дата, с которой доход начинает прибавляться к балансу: пусто — сразу, можно и в будущем."""
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError("Укажите дату начала начислений")
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ValueError("Некорректная дата начала начислений") from None
    if parsed.isoformat() != value or not date(2000, 1, 1) <= parsed <= today() + timedelta(days=INCOME_AHEAD_DAYS):
        raise ValueError("Дата начала начислений: с 2000 года и не дальше 10 лет вперёд")
    return value


def _days(start, end):
    return max(0, (date.fromisoformat(end) - date.fromisoformat(start)).days)


def paused_shift(account, project, as_of):
    """Сколько дней аккаунт простоял на паузе к дате as_of — на столько сдвигаются начисления.

    Закрытые паузы аккаунта и проекта уже сложены в paused_days (без двойного
    счёта пересечений, см. set_paused); идущая пауза — от более ранней из
    двух отметок до as_of.
    """
    opened = [d for d in (account.get("paused_at"), project.get("paused_at")) if d]
    running = _days(min(opened), as_of.isoformat()) if opened else 0
    return (account.get("paused_days") or 0) + running


def income_start(account, project):
    """Дата начала начислений аккаунта: своя или проекта; None — без ограничения."""
    return account.get("income_from") or project.get("income_from")


def earning(account, project, on):
    """Приносит ли аккаунт доход в этот день: не на паузе и начисления уже начались."""
    start = income_start(account, project)
    end = account.get("term_end")
    return (not account.get("paused_at") and not project.get("paused_at") and (not start or start <= on.isoformat())
            and (not end or on.isoformat() < end))


def periods_since(start, period, end, business_days_only=False):
    first = date.fromisoformat(start)
    days = max(0, (end-first).days)
    if period != "month":
        if period == "week":
            return days // 7
        if business_days_only:
            weeks, remainder = divmod(days, 7)
            elapsed = weeks * 5
            cursor = first + timedelta(days=weeks * 7)
            return elapsed + sum((cursor + timedelta(days=i)).weekday() < 5 for i in range(remainder))
        return days
    months = max(0, (end.year-first.year)*12 + end.month-first.month)
    anniversary = min(first.day, calendar.monthrange(end.year, end.month)[1])
    return max(0, months-(end.day < anniversary))


def period_days(period, on=None):
    """Календарных дней в периоде ставки: день — 1, неделя — 7, месяц — дней в текущем месяце.

    Те же единицы, что в fractional_periods: неделя = 7 календарных дней, месяц —
    фактическая длина календарного месяца."""
    if period == "day":
        return 1
    if period == "week":
        return 7
    on = on or today()
    return calendar.monthrange(on.year, on.month)[1]


def daily_rate_percent(rate_percent, period, on=None):
    """Средний процент в день: ставка за день остаётся как есть, недельная и месячная делятся на дни периода."""
    return float(Decimal(str(rate_percent)) / period_days(period, on))


def valid_expiration(value):
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError("Укажите срок действия бонуса")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("Некорректный срок действия бонуса") from None
    if parsed.tzinfo is None:
        raise ValueError("У срока бонуса должен быть часовой пояс")
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def optional_amount(value):
    if value is None or value == "":
        return None
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= MAX_AMOUNT:
        raise ValueError("Бонус должен быть конечной неотрицательной суммой")
    amount = Decimal(str(value))
    if amount * 100 != (amount * 100).to_integral_value():
        raise ValueError("Бонус должен содержать не более двух знаков после запятой")
    return int(amount * 100) or None


def optional_fixed(value):
    """Фиксированная доплата аккаунту за период проекта: пусто или 0 — без доплаты."""
    if value is None or value == "":
        return None
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= MAX_AMOUNT:
        raise ValueError("Фиксированная сумма аккаунта должна быть конечной неотрицательной суммой")
    amount = Decimal(str(value))
    if amount * 100 != (amount * 100).to_integral_value():
        raise ValueError("Фиксированная сумма аккаунта: не более двух знаков после запятой")
    return int(amount * 100) or None


def valid_activation(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Некорректное время активации бонуса")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("Некорректное время активации бонуса") from None
    if parsed.tzinfo is None:
        raise ValueError("У времени активации должен быть часовой пояс")
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def bonus_active(account, now=None):
    if not account.get("bonus_amount") or not account.get("bonus_expires_at"):
        return False
    now = now or datetime.now(timezone.utc)
    expiry = datetime.fromisoformat(account["bonus_expires_at"].replace("Z", "+00:00"))
    activated = account.get("bonus_activated_at")
    if activated:
        activated_at = datetime.fromisoformat(activated.replace("Z", "+00:00"))
        if activated_at > now:
            return False
    return expiry > now


def _growth(amount, rate, periods, compound):
    factor = (Decimal(1) + rate) ** Decimal(str(periods)) if compound else Decimal(1) + rate * Decimal(str(periods))
    return amount * factor


def _month_after(start):
    month = start.month % 12 + 1
    year = start.year + (start.month == 12)
    return date(year, month, min(start.day, calendar.monthrange(year, month)[1]))


def _bounded(value):
    return None if value > MAX_AMOUNT else float(value)


def _bonus_window(account, start, end):
    """Периоды, за которые бонус приносил доход: от активации (не раньше start) до срока (не позже end)."""
    activated = account.get("bonus_activated_at")
    begins = max(start, datetime.fromisoformat(activated.replace("Z", "+00:00")).date()) if activated else start
    expires = datetime.fromisoformat(account["bonus_expires_at"].replace("Z", "+00:00")).date()
    return begins, min(end, expires)


def _current_account(account, project, as_of, capitalization=None):
    """Ставка, капитализация, баланс аккаунта сейчас и действующий бонус.

    Доход прибавляется к балансу каждый день, начиная с даты начала (своей
    даты капитализации/начислений аккаунта или проекта): с капитализацией —
    сложным процентом, без неё — простым. Доплата аккаунту и доход на бонус
    тоже ложатся в баланс и остаются в нём, когда бонус закончится. Дни на
    паузе не начисляются.
    """
    rate = Decimal(str(account["rate_percent"] if account["rate_percent"] is not None else project["rate_percent"])) / 100
    enabled = capitalization if capitalization is not None else (
        account["capitalization"] if account["capitalization"] is not None else project["capitalization"])
    amount = Decimal(str(account["amount"]))
    business_only = project.get("business_days_only", False)
    end = account.get("term_end")
    effective = min(as_of, date.fromisoformat(end)) if end else as_of    # после окончания баланс заморожен
    accrued_to = effective - timedelta(days=paused_shift(account, project, effective))
    start_text = account.get("capitalization_from") or project.get("capitalization_from") or as_of.isoformat()
    begins = income_start(account, project)
    # «Начало поступлений» — первый день начисления, и сегодняшний день тоже идёт в счёт: вклад, открытый 10-го и
    # внесённый 13-го с началом 11-го, сразу получает доход за 11, 12 и 13 число. Дата капитализации по умолчанию —
    # день создания, и она не должна сдвигать начало вперёд, поэтому при заданном начале поступлений решает оно
    if begins and (project.get("created_on") or "") >= NEW_ACCRUAL_FROM:
        start, inclusive = date.fromisoformat(begins), True
    else:       # проекты, созданные до 12 ноября, считаются по прежнему правилу и не меняются
        start, inclusive = date.fromisoformat(max(start_text, begins) if begins else start_text), False
    until = accrued_to + timedelta(days=1) if inclusive else accrued_to
    periods = fractional_periods(start, until, project["period"], business_only) if until > start else 0
    personal = _growth(amount, rate, periods, enabled)
    personal += Decimal(str(account.get("fixed_income") or 0)) * Decimal(str(periods))
    bonus = Decimal(0)
    if account.get("bonus_amount") and account.get("bonus_expires_at"):
        principal = Decimal(str(account["bonus_amount"]))
        bonus_from, bonus_to = _bonus_window(account, start, accrued_to)
        span = fractional_periods(bonus_from, bonus_to, project["period"], business_only) if bonus_to > bonus_from else 0
        personal += _growth(principal, rate, span, account["bonus_capitalization"]) - principal
        if account["bonus_active"]:
            bonus = principal
    return rate, bool(enabled), personal, bonus


def _checkpoint(project, accounts, target, include_bonus, start):
    details = []
    personal_total = bonus_total = fixed_total = total = initial = Decimal(0)
    for account in accounts:
        rate, personal_cap, personal_now, bonus_now = account["_current"]
        business_only = project.get("business_days_only", False)
        begins = max(start, account["_from"])     # начисления ещё не начались — прирост с их даты
        stop = min(target, date.fromisoformat(account["term_end"])) if account.get("term_end") else target
        # начало поступлений ещё впереди: сам день начала тоже приносит доход
        until = stop + timedelta(days=1) if account.get("_future_start") else stop
        periods_to_target = fractional_periods(begins, until, project["period"], business_only) if until > begins else 0
        if personal_cap:
            personal = _growth(personal_now, rate, periods_to_target, True)
        else:       # простой процент — только на вложенную сумму
            personal = personal_now + Decimal(str(account["amount"])) * rate * Decimal(str(periods_to_target))
        fixed_extra = Decimal(str(account.get("fixed_income") or 0)) * Decimal(str(periods_to_target))  # доплата не капитализируется
        bonus = Decimal(0)
        bonus_expires = None
        active_at_checkpoint = False
        if include_bonus and account["bonus_active"]:
            expiry = datetime.fromisoformat(account["bonus_expires_at"].replace("Z", "+00:00"))
            bonus_expires = expiry.date()
            end_of_target = datetime.combine(target, datetime.max.time(), timezone.utc)
            active_at_checkpoint = expiry > end_of_target
            if target == start:
                active_at_checkpoint = expiry > datetime.now(timezone.utc)
            # доход на бонус до его срока остаётся в балансе и после окончания бонуса
            end = min(stop, bonus_expires)
            span = fractional_periods(begins, end, project["period"], business_only) if end > begins else 0
            bonus = _growth(bonus_now, rate, span, account["bonus_capitalization"]) - bonus_now
            if active_at_checkpoint:
                bonus += bonus_now
        working = personal + bonus + fixed_extra
        fixed_total += fixed_extra
        initial += personal_now + (bonus_now if include_bonus and account["bonus_active"] else 0)
        personal_total += personal
        bonus_total += bonus
        total += working
        details.append({
            "account_id": account["id"], "name": account["name"],
            "currency": project["currency"], "rate_percent": float(rate * 100),
            "current_personal": _bounded(personal_now),
            "current_bonus": _bounded(bonus_now) if include_bonus and account["bonus_active"] else 0,
            "current_working": _bounded(personal_now + (bonus_now if include_bonus and account["bonus_active"] else 0)),
            "personal": _bounded(personal), "bonus": _bounded(bonus), "fixed": _bounded(fixed_extra),
            "working": _bounded(working), "growth": _bounded(working - (personal_now + (bonus_now if include_bonus and account["bonus_active"] else 0))),
            "personal_capitalization": personal_cap,
            "bonus_capitalization": bool(account["bonus_capitalization"]),
            "bonus_active": bool(include_bonus and account["bonus_active"] and (bonus_expires is not None) and (target == start or active_at_checkpoint)),
            "bonus_expires_at": account["bonus_expires_at"],
            "calculation_limited": any(value is None for value in (_bounded(personal_now), _bounded(personal), _bounded(working))),
        })
    limited = total > MAX_AMOUNT or initial > MAX_AMOUNT or any(a["calculation_limited"] for a in details)
    return {
        "until": target.isoformat(), "currency": project["currency"],
        "personal": _bounded(personal_total), "bonus": _bounded(bonus_total), "fixed": _bounded(fixed_total),
        "total": None if limited else float(total),
        "growth": None if limited else float(total - initial),
        "calculation_limited": limited, "accounts": details,
    }


def forecast(db, owner, project_id, until, include_bonus=True):
    project = get(db, owner, project_id)
    try:
        target = date.fromisoformat(until)
    except (TypeError, ValueError):
        raise ValueError("Укажите корректную дату прогноза") from None
    start = today()
    if target < start or target > start + timedelta(days=3660):
        raise ValueError("Дата прогноза должна быть в пределах 10 лет")
    accounts = []
    for source in project["accounts"]:
        if source["paused"] or project["paused"] or source["hidden"]:
            continue        # на паузе или скрыт — ни баланса, ни дохода в прогнозе
        account = dict(source)
        account["_current"] = _current_account(account, project, start)
        begins = income_start(account, project)
        account["_from"] = max(start, date.fromisoformat(begins)) if begins else start
        account["_future_start"] = bool(begins) and begins > start.isoformat() and (project.get("created_on") or "") >= NEW_ACCRUAL_FROM
        accounts.append(account)
    dates = {
        "now": start,
        "day": start + timedelta(days=1),
        "week": start + timedelta(days=7),
        "month": _month_after(start),
        "selected": target,
    }
    checkpoints = {key: _checkpoint(project, accounts, when, include_bonus, start) for key, when in dates.items()}
    current = checkpoints["now"]
    selected = checkpoints["selected"]
    return {
        "project_id": project_id, "currency": project["currency"], "until": target.isoformat(),
        "includes_bonus": bool(include_bonus), "current": current, "paused": project["paused"],
        "checkpoints": checkpoints, "accounts": selected["accounts"],
        "total": selected["total"], "income": selected["growth"],
        "calculation_limited": selected["calculation_limited"],
    }


def fractional_periods(start, end, period, business_days_only=False):
    days = (end - start).days
    if period == "day":
        if business_days_only:
            weeks, remainder = divmod(max(0, days), 7)
            cursor = start + timedelta(days=weeks * 7)
            return weeks * 5 + sum((cursor + timedelta(days=i)).weekday() < 5 for i in range(remainder))
        return days
    if period == "week":
        return days / 7
    months = max(0, (end.year - start.year) * 12 + end.month - start.month)
    anniversary_day = min(start.day, calendar.monthrange(end.year, end.month)[1])
    completed = max(0, months - (end.day < anniversary_day))
    anchor_year = start.year + (start.month - 1 + completed) // 12
    anchor_month = (start.month - 1 + completed) % 12 + 1
    anchor_day = min(start.day, calendar.monthrange(anchor_year, anchor_month)[1])
    anchor = date(anchor_year, anchor_month, anchor_day)
    next_month = anchor_month % 12 + 1
    next_year = anchor_year + (anchor_month == 12)
    next_anchor = date(next_year, next_month, min(start.day, calendar.monthrange(next_year, next_month)[1]))
    return completed + (end - anchor).days / max(1, (next_anchor - anchor).days)


TAG_MIN_DAYS = 5
TAG_WINDOW_DAYS = 30


def weekdays_between(start, end):
    """Будние дни в (start, end]: сегодняшний день ещё не завершён и не считается."""
    days = max(0, (end - start).days)
    weeks, remainder = divmod(days, 7)
    first = start + timedelta(days=1 + weeks * 7)
    return weeks * 5 + sum((first + timedelta(days=i)).weekday() < 5 for i in range(remainder))


def tag_return_stats(days):
    """Средняя историческая доходность TagMarket по завершённым торговым дням.

    days — [{"day", "net", "base"}]: чистый результат дня и капитал на его начало
    (сумма по собственным счетам, в одной валюте). День без положительной базы
    не входит в выборку. Берутся последние TAG_WINDOW_DAYS таких дней; меньше
    TAG_MIN_DAYS — прогноз не строится. Нулевые дни не добавляются: в выборке
    только дни, когда счета реально торговали.
    """
    import analytics
    valid = sorted((d for d in days if d["base"] > 0 and math.isfinite(d["net"])), key=lambda d: d["day"])
    window = valid[-TAG_WINDOW_DAYS:]
    returns = [d["net"] / d["base"] for d in window]
    average = sum(returns) / len(returns) if returns else None
    geom = analytics.geometric_daily_return(returns)
    sufficient = len(returns) >= TAG_MIN_DAYS and average is not None and average > -1
    return {
        "sufficient": sufficient, "days_used": len(returns), "min_days": TAG_MIN_DAYS,
        "window_days": TAG_WINDOW_DAYS,
        "average_daily_return": average if sufficient else None,
        "geometric_daily_return": geom if sufficient else None,
        "average_daily_profit": sum(d["net"] for d in window) / len(window) if window else None,
        "from": window[0]["day"] if window else None, "to": window[-1]["day"] if window else None,
    }


def tag_forecast(days, start, target):
    """Множители капитала TagMarket + вероятностный коридор P10/P50/P90 и риск-метрики."""
    import analytics
    valid = sorted((d for d in days if d["base"] > 0 and math.isfinite(d["net"])), key=lambda d: d["day"])
    window = valid[-TAG_WINDOW_DAYS:]
    returns = [d["net"] / d["base"] for d in window]
    stats = tag_return_stats(days)
    dates = {"day": start + timedelta(days=1), "week": start + timedelta(days=7),
             "month": _month_after(start), "selected": target}
    counts = {key: weekdays_between(start, when) for key, when in dates.items()}
    multipliers = {}
    bands = {}
    for key, count in counts.items():
        if stats["sufficient"]:
            try:
                value = (1 + stats["average_daily_return"]) ** count
            except OverflowError:
                value = None
            bands[key] = analytics.monte_carlo_forecast(returns, count, paths=500, block_size=5, seed=42)
        else:
            value = None
            bands[key] = None
        multipliers[key] = value if value is not None and math.isfinite(value) else None
    risk = analytics.risk_metrics(returns) if stats["sufficient"] else None
    return {**stats, "until": target.isoformat(), "trading_days": counts, "multipliers": multipliers,
            "bands": bands, "risk": risk, "model": "compound_average_daily_return"}


def text(value, required=False):
    if not isinstance(value, str) or "\x00" in value or len(value.strip()) > 96 or (required and not value.strip()):
        raise ValueError("Укажите название длиной до 96 символов")
    return value.strip()


def numeric(value, maximum, *, amount=False):
    if type(value) not in (int, float) or not 0 <= value <= maximum or not math.isfinite(value):
        raise ValueError("Сумма или процент вне допустимого диапазона")
    decimal = Decimal(str(value))
    if amount:
        if decimal <= 0 or decimal * 100 != (decimal * 100).to_integral_value():
            raise ValueError("Сумма должна быть больше нуля и содержать не более двух знаков после запятой")
        return int(decimal * 100)
    if decimal != decimal.quantize(Decimal("0.0001")):
        raise ValueError("Процент: не более четырёх знаков после запятой")
    return float(decimal)


def get(db, owner, project_id):
    row = db.execute("SELECT id,name,currency,rate_percent,period,multi,business_days_only,capitalization,capitalization_from,income_fixed_cents,income_from,paused_at,hidden,income_to,created_on FROM projects WHERE id=? AND owner_id=?",
                     (project_id, str(owner))).fetchone()
    if row is None:
        raise LookupError("Проект не найден")
    result = dict(zip(("id", "name", "currency", "rate_percent", "period", "multi", "business_days_only", "capitalization", "capitalization_from", "income_fixed_cents", "income_from", "paused_at", "hidden", "income_to", "created_on"), row))
    fixed_cents = result.pop("income_fixed_cents")
    result["income_mode"] = "fixed" if fixed_cents else "percent"
    result["fixed_income"] = fixed_cents / 100 if fixed_cents else None
    result["multi"] = bool(result["multi"])
    result["business_days_only"] = bool(result["business_days_only"])
    result["capitalization"] = bool(result["capitalization"])
    result["paused"] = bool(result["paused_at"])
    result["hidden"] = bool(result["hidden"])
    on = today()
    result["calculation_date"] = on.isoformat()
    rows = db.execute("SELECT id,name,amount_cents,rate_percent,capitalization,capitalization_from,bonus_cents,bonus_activated_at,bonus_expires_at,bonus_capitalization,fixed_income_cents,income_from,paused_at,paused_days,hidden,income_to FROM project_accounts WHERE project_id=? ORDER BY position,id",
                      (project_id,)).fetchall()
    now = datetime.now(timezone.utc)
    result["accounts"] = [{"id": r[0], "project_id": project_id, "position": index + 1, "name": r[1], "amount": r[2] / 100, "rate_percent": r[3], "capitalization": bool(r[4]) if r[4] is not None else None, "capitalization_from":r[5], "bonus_amount": r[6] / 100 if r[6] is not None else None, "bonus_activated_at": r[7], "bonus_expires_at": r[8], "bonus_capitalization": bool(r[9]), "fixed_income": r[10] / 100 if r[10] else None, "bonus_active": bool(r[6] and r[8] and datetime.fromisoformat(r[8].replace('Z', '+00:00')) > now), "income_from": r[11], "paused": bool(r[12]), "paused_at": r[12], "paused_days": r[13] or 0, "hidden": bool(r[14]), "income_to": r[15]} for index, r in enumerate(rows)]
    for account in result["accounts"]:
        # срок: свой, а если не задан — как у проекта (income_to остаётся «сырым» своим значением для форм)
        account["term_end"] = account["income_to"] or result["income_to"]
        account["term_inherited"] = not account["income_to"] and bool(result["income_to"])
    # аккаунт на паузе или скрытый остаётся в списке, но в баланс и доход проекта не входит;
    # скрытый при этом работает как обычно — копит доход, просто не попадает в итоги
    cents = sum(r[2] for a, r in zip(result["accounts"], rows) if not a["paused"] and not a["hidden"])
    current_total = income = bonus_total = fixed_extra_total = paused_total = hidden_total = accrued_total = Decimal(0)
    expired_bonus_total = Decimal(0)
    all_earning = True
    for account, row in zip(result["accounts"], rows):
        amount = Decimal(row[2]) / 100
        rate, enabled, personal, bonus = _current_account(account, result, on)
        works = earning(account, result, on)
        all_earning = all_earning and works and not account["hidden"]
        begins = income_start(account, result)
        account["income_starts"] = begins if begins and begins > on.isoformat() else None
        account["earning"] = works
        end = account.get("term_end")
        account["contract_status"] = None
        if end:
            ended = on.isoformat() >= end
            account["contract_status"] = "completed" if ended else "active"
            account["days_left"] = 0 if ended else (date.fromisoformat(end) - on).days
            # баланс на дату окончания (после неё он заморожен) и доход за всё время
            final = _current_account(account, result, date.fromisoformat(end))[2]
            account["contract_final"] = _bounded(final)
            account["contract_income"] = _bounded(final - amount)
            # для наглядности — тот же срок при другом режиме капитализации (при фиксированной сумме неактуально)
            account["contract_capitalization"] = bool(enabled)
            if result["income_mode"] != "fixed":
                other = _current_account(account, result, date.fromisoformat(end), not enabled)[2]
                account["contract_final_alt"] = _bounded(other)
                account["contract_income_alt"] = _bounded(other - amount)
                account["contract_difference"] = _bounded(abs(final - other))
        account["current_amount"] = _bounded(personal)
        account["capitalization_active"] = enabled
        account["bonus_current_amount"] = _bounded(bonus) if account["bonus_active"] else 0
        working = personal + (bonus if account["bonus_active"] else 0)
        account["working_amount"] = _bounded(working)
        account["bonus_status"] = "active" if account["bonus_active"] else "expired" if account["bonus_amount"] else None
        account["bonus_rate_income"] = _bounded((bonus if account["bonus_active"] and works else 0) * rate)
        account["personal_amount"] = float(amount)
        account["personal_capitalization"] = enabled
        account["personal_income"] = _bounded((personal if enabled else amount) * rate if works else Decimal(0))
        fixed_extra = Decimal(row[10] or 0) / 100 if works else Decimal(0)
        # без капитализации процент идёт только на вложенную сумму, начисленное не работает
        base = working if enabled else amount + (bonus if account["bonus_active"] else 0)
        account_income = base * rate + fixed_extra if works else Decimal(0)
        account["accrued_income"] = _bounded(personal - amount)
        account["expected_income"] = _bounded(account_income)
        account["daily_rate_percent"] = daily_rate_percent(rate * 100, result["period"])
        account["daily_income"] = _bounded(account_income / period_days(result["period"]))
        if account["paused"]:
            paused_total += working
            continue
        if account["hidden"]:
            hidden_total += working
            continue
        current_total += personal
        accrued_total += personal - amount
        if account["bonus_active"]:
            bonus_total += bonus
        income += account_income - fixed_extra
        fixed_extra_total += fixed_extra
        if account["bonus_status"] == "expired":
            expired_bonus_total += Decimal(row[6] or 0) / 100
    result["calculation_limited"] = current_total > MAX_AMOUNT or current_total + bonus_total > MAX_AMOUNT or income > MAX_AMOUNT
    result["total"] = _bounded(cents and Decimal(cents) / 100 or Decimal(0))
    result["current_total"] = _bounded(current_total)
    if fixed_cents and all_earning and not result["calculation_limited"]:
        income = Decimal(fixed_cents) / 100  # доход задан суммой за период, а не процентом
    income += fixed_extra_total  # доплаты аккаунтам идут сверх процента и сверх общей суммы проекта
    result["fixed_extra_total"] = _bounded(fixed_extra_total)
    result["expected_income"] = _bounded(income)
    result["daily_rate_percent"] = daily_rate_percent(result["rate_percent"], result["period"])
    result["daily_income"] = _bounded(income / period_days(result["period"]))
    result["personal_total"] = result["current_total"]
    result["bonus_total"] = _bounded(bonus_total)
    result["expired_bonus_total"] = _bounded(expired_bonus_total)
    result["working_total"] = _bounded(current_total + bonus_total)
    result["paused_total"] = _bounded(paused_total)
    result["hidden_total"] = _bounded(hidden_total)
    result["accrued_income"] = _bounded(accrued_total)
    result["paused_accounts"] = sum(a["paused"] for a in result["accounts"])
    result["hidden_accounts"] = sum(a["hidden"] and not a["paused"] for a in result["accounts"])
    result["income_starts"] = result["income_from"] if result["income_from"] and result["income_from"] > on.isoformat() else None
    result["has_capitalization"] = result["current_total"] is not None and result["current_total"] != result["total"]
    return result


def list_for(db, owner):
    return [get(db, owner, r[0]) for r in db.execute("SELECT id FROM projects WHERE owner_id=? ORDER BY rowid", (str(owner),)).fetchall()]


def save(db, owner, data, project_id=None):
    with db:
        old = get(db, owner, project_id) if project_id else None
        merged = {**(old or {}), **data}
        name = text(merged.get("name"), True)
        currency, period, multi = merged.get("currency"), merged.get("period"), merged.get("multi", False)
        if not isinstance(currency, str) or currency not in CURRENCIES or not isinstance(period, str) or period not in PERIODS or type(multi) is not bool:
            raise ValueError("Проверьте валюту, период и режим аккаунтов")
        income_mode = merged.get("income_mode", "percent")
        if income_mode not in ("percent", "fixed"):
            raise ValueError("Доходность задаётся процентом или фиксированной суммой")
        fixed_cents = numeric(merged.get("fixed_income"), MAX_AMOUNT, amount=True) if income_mode == "fixed" else None
        rate = 0.0 if fixed_cents else numeric(merged.get("rate_percent"), MAX_RATE)
        capitalization = merged.get("capitalization", False)
        business_days_only = merged.get("business_days_only", False)
        if type(capitalization) is not bool or type(business_days_only) is not bool:
            raise ValueError("Некорректный режим капитализации")
        if fixed_cents:
            capitalization = False  # фиксированная сумма начисляется без капитализации
        capitalization_from = start_date(merged.get("capitalization_from", today().isoformat()))
        income_from = income_date(merged.get("income_from"))
        income_to = income_end(merged.get("income_to"), income_from)     # срок проекта: аккаунты без своего берут его
        if old and currency != old["currency"]:
            raise ValueError("Валюту проекта с вложениями менять нельзя. Создайте отдельный проект")
        rows = merged.get("accounts")
        if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_ACCOUNTS or (not multi and len(rows) != 1):
            raise ValueError("Нужен один аккаунт или до 100 аккаунтов в режиме «Несколько аккаунтов»")
        previous = {a["id"]: a for a in old["accounts"]} if old else {}
        existing = set(previous)
        prepared, ids = [], set()
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("Некорректный аккаунт проекта")
            account_id = row.get("id")
            if account_id is not None and (not isinstance(account_id, str) or account_id not in existing):
                raise LookupError("Аккаунт проекта не найден")
            account_id = account_id or uuid.uuid4().hex
            if account_id in ids:
                raise ValueError("Аккаунт указан дважды")
            ids.add(account_id)
            prepared.append((account_id, text(row.get("name", "")), numeric(row.get("amount"), MAX_AMOUNT, amount=True),
                             numeric(row["rate_percent"], MAX_RATE) if row.get("rate_percent") is not None else None,
                             row.get("capitalization"), start_date(row["capitalization_from"]) if row.get("capitalization_from") is not None else (None if old is None or row.get("id") else today().isoformat()),
                             optional_amount(row.get("bonus_amount")), valid_activation(row.get("bonus_activated_at")), valid_expiration(row.get("bonus_expires_at")), row.get("bonus_capitalization", False), optional_fixed(row.get("fixed_income")),
                             # пауза меняется только через set_paused, из формы её не берём
                             income_date(row.get("income_from")), previous.get(account_id, {}).get("paused_at"),
                             previous.get(account_id, {}).get("paused_days") or 0,
                             int(bool(previous.get(account_id, {}).get("hidden"))),
                             income_end(row.get("income_to"), income_date(row.get("income_from")) or income_from)))
            if row.get("capitalization") is not None and type(row["capitalization"]) is not bool:
                raise ValueError("Некорректный режим капитализации аккаунта")
            if type(row.get("bonus_capitalization", False)) is not bool:
                raise ValueError("Некорректный режим капитализации бонуса")
            if prepared[-1][6] is not None and not prepared[-1][8]:
                raise ValueError("Для бонуса укажите дату окончания")
            if prepared[-1][6] is None:
                prepared[-1] = (*prepared[-1][:6], None, None, None, False, *prepared[-1][10:])
            # срок аккаунта (свой или проекта) должен заканчиваться позже начала начислений (своего или проекта)
            effective_end = prepared[-1][-1] or income_to
            effective_start = prepared[-1][11] or income_from
            if effective_end and effective_start and effective_end <= effective_start:
                raise ValueError("Срок должен заканчиваться позже даты начала начислений")
        if sum(row[2] for row in prepared) > MAX_AMOUNT * 100:
            raise ValueError("Общая сумма проекта превышает допустимый предел")
        if fixed_cents:
            base = sum(row[2] + (row[6] or 0) for row in prepared)
            rate = fixed_cents / base * 100  # ставка, при которой доход за период равен заданной сумме
            if rate > MAX_RATE:
                raise ValueError("Фиксированная сумма слишком велика для вложений проекта")
            prepared = [(*row[:3], None, None, None, *row[6:]) for row in prepared]
        project_id = project_id or uuid.uuid4().hex
        if old:
            db.execute("UPDATE projects SET name=?,currency=?,rate_percent=?,period=?,multi=?,business_days_only=?,capitalization=?,capitalization_from=?,income_fixed_cents=?,income_from=?,income_to=? WHERE id=? AND owner_id=?",
                       (name, currency, rate, period, int(multi), int(business_days_only), int(capitalization), capitalization_from, fixed_cents, income_from, income_to, project_id, str(owner)))
            db.execute("DELETE FROM project_accounts WHERE project_id=?", (project_id,))
        else:
            db.execute("INSERT INTO projects (id,owner_id,name,currency,rate_percent,period,multi,business_days_only,capitalization,capitalization_from,income_fixed_cents,income_from,income_to,created_on) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (project_id, str(owner), name, currency, rate, period, int(multi), int(business_days_only), int(capitalization), capitalization_from, fixed_cents, income_from, income_to, today().isoformat()))
        db.executemany("INSERT INTO project_accounts (id,project_id,name,amount_cents,position,rate_percent,capitalization,capitalization_from,bonus_cents,bonus_activated_at,bonus_expires_at,bonus_capitalization,fixed_income_cents,income_from,paused_at,paused_days,hidden,income_to) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       [(aid, project_id, title, cents, i, rate, cap, start, bonus, activated or datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z") if bonus else None, expires, int(bonus_cap), fixed, begins, paused_at, paused_days, hidden, ends) for i, (aid, title, cents, rate, cap, start, bonus, activated, expires, bonus_cap, fixed, begins, paused_at, paused_days, hidden, ends) in enumerate(prepared)])
        return get(db, owner, project_id)


def delete(db, owner, project_id):
    with db:
        get(db, owner, project_id)
        db.execute("DELETE FROM projects WHERE id=? AND owner_id=?", (project_id, str(owner)))


def account_change(db, owner, project_id, data, account_id=None, *, remove=False):
    with db:
        project = get(db, owner, project_id)
        rows = project["accounts"]
        if account_id:
            index = next((i for i, a in enumerate(rows) if a["id"] == account_id), None)
            if index is None:
                raise LookupError("Аккаунт проекта не найден")
            if remove:
                if len(rows) == 1:
                    raise ValueError("Последний аккаунт удаляется вместе с проектом")
                rows.pop(index)
            else:
                rows[index] = {**rows[index], **{k: v for k, v in data.items() if k in {"name", "amount", "rate_percent", "capitalization", "capitalization_from", "bonus_amount", "bonus_activated_at", "bonus_expires_at", "bonus_capitalization", "fixed_income", "income_from", "income_to"}}}
        else:
            rows.append({"name": data.get("name", ""), "amount": data.get("amount"), "rate_percent": data.get("rate_percent"), "capitalization":data.get("capitalization"), "capitalization_from":data.get("capitalization_from", today().isoformat()), "bonus_amount":data.get("bonus_amount"), "bonus_activated_at":data.get("bonus_activated_at"), "bonus_expires_at":data.get("bonus_expires_at"), "bonus_capitalization":data.get("bonus_capitalization", False), "fixed_income":data.get("fixed_income"), "income_from":data.get("income_from"), "income_to":data.get("income_to")})
        # режима «несколько аккаунтов» больше нет в интерфейсе: второй аккаунт включает его сам
        return save(db, owner, {"accounts": rows, "multi": True} if not account_id else {"accounts": rows}, project_id)


def set_paused(db, owner, project_id, paused, account_id=None):
    """Ставит на паузу или возобновляет проект целиком либо один его аккаунт.

    Пока идёт пауза, начисления стоят. При снятии паузы её дни прибавляются
    к paused_days аккаунтов — только те, что ещё не покрыты другой паузой
    (проекта или самого аккаунта), чтобы пересечение не считалось дважды.
    """
    if type(paused) is not bool:
        raise ValueError("Укажите, ставить ли на паузу")
    with db:
        project = get(db, owner, project_id)
        on = today().isoformat()
        if account_id is not None:
            account = next((a for a in project["accounts"] if a["id"] == account_id), None)
            if account is None:
                raise LookupError("Аккаунт проекта не найден")
            if paused and not account["paused_at"]:
                db.execute("UPDATE project_accounts SET paused_at=? WHERE id=? AND project_id=?", (on, account_id, project_id))
            elif not paused and account["paused_at"]:
                until = min(on, project["paused_at"]) if project["paused_at"] else on
                db.execute("UPDATE project_accounts SET paused_at=NULL, paused_days=paused_days+? WHERE id=? AND project_id=?",
                           (_days(account["paused_at"], until), account_id, project_id))
        elif paused and not project["paused_at"]:
            db.execute("UPDATE projects SET paused_at=? WHERE id=? AND owner_id=?", (on, project_id, str(owner)))
        elif not paused and project["paused_at"]:
            for account in project["accounts"]:
                until = account["paused_at"] or on
                db.execute("UPDATE project_accounts SET paused_days=paused_days+? WHERE id=? AND project_id=?",
                           (_days(project["paused_at"], until), account["id"], project_id))
            db.execute("UPDATE projects SET paused_at=NULL WHERE id=? AND owner_id=?", (project_id, str(owner)))
        return get(db, owner, project_id)


PAUSE_MODES = ("active", "hidden", "frozen")


def set_mode(db, owner, project_id, mode, account_id=None):
    """Режим проекта или одного его аккаунта: работает, скрыт из баланса, заморожен.

    active — всё считается. hidden — «пауза без остановки дохода»: аккаунт
    работает как обычно и копит доход, но в итоги проекта и портфеля не входит.
    frozen — обычная пауза set_paused: доход стоит, в итоги не входит, дни
    простоя не начисляются. Режимы взаимоисключающие, поэтому при переходе
    заморозка сначала снимается (её дни ложатся в paused_days), а уже потом
    ставится флаг hidden.
    """
    if mode not in PAUSE_MODES:
        raise ValueError("Режим: работает, скрыт из баланса или заморожен")
    with db:
        get(db, owner, project_id)      # владелец и существование проверяются до любых записей
        set_paused(db, owner, project_id, mode == "frozen", account_id)
        hidden = int(mode == "hidden")
        if account_id is not None:
            db.execute("UPDATE project_accounts SET hidden=? WHERE id=? AND project_id=?", (hidden, account_id, project_id))
        else:
            db.execute("UPDATE projects SET hidden=? WHERE id=? AND owner_id=?", (hidden, project_id, str(owner)))
        return get(db, owner, project_id)


def reorder_account(db, owner, project_id, account_id, position):
    """Переносит аккаунт на позицию position (с 1), остальные сдвигаются."""
    if type(position) is not int:
        raise ValueError("Укажите номер позиции аккаунта")
    with db:
        rows = get(db, owner, project_id)["accounts"]
        index = next((i for i, account in enumerate(rows) if account["id"] == account_id), None)
        if index is None:
            raise LookupError("Аккаунт проекта не найден")
        if not 1 <= position <= len(rows):
            raise ValueError("Номер позиции вне списка аккаунтов")
        rows.insert(position - 1, rows.pop(index))
        db.executemany("UPDATE project_accounts SET position=? WHERE id=? AND project_id=?",
                       [(i, account["id"], project_id) for i, account in enumerate(rows)])
        return get(db, owner, project_id)


CONTRACT_STEPS = (30, 7, 1)     # за сколько дней до конца предупреждаем


def _money(value, currency):
    if value is None:
        return f"— {currency}"
    return f"{value:,.2f}".replace(",", " ") + f" {currency}"


def check_contract_terms(db):
    """Уведомления (пуш + бот) о сроке контракта аккаунта: за 30, 7 и 1 день и в день завершения.

    Каждое событие создаётся один раз (event_key). Если срок поставили уже внутри окна,
    уходит ближайший из пройденных порогов, а не все сразу."""
    import html
    import partner
    on = today()
    sent = []
    since = (on - timedelta(days=1)).isoformat()
    rows = db.execute("SELECT DISTINCT p.owner_id,p.id FROM projects p LEFT JOIN project_accounts a ON a.project_id=p.id "
                      "WHERE (a.income_to IS NOT NULL AND a.income_to>=?) OR (p.income_to IS NOT NULL AND p.income_to>=?)",
                      (since, since)).fetchall()
    for owner, project_id in rows:
        project = get(db, owner, project_id)
        for account in project["accounts"]:
            end = account.get("term_end")
            if not end or account["paused"] or account["hidden"]:
                continue
            name = account["name"] or project["name"]
            title_name = f"{project['name']} · {name}" if account["name"] else project["name"]
            currency = project["currency"]
            left = (date.fromisoformat(end) - on).days
            if left <= 0:
                step, title = 0, f"Контракт завершён: {title_name}"
                body = (f"Начисления остановлены. Итоговая сумма {_money(account['contract_final'], currency)}, "
                        f"доход за срок {_money(account['contract_income'], currency)}.")
            else:
                step = next((n for n in sorted(CONTRACT_STEPS) if left <= n), None)
                if step is None:
                    continue
                title = f"До конца контракта {left} дн.: {title_name}"
                body = (f"Окончание {date.fromisoformat(end).strftime('%d.%m.%Y')}. К этой дате будет "
                        f"{_money(account['contract_final'], currency)}, доход {_money(account['contract_income'], currency)}.")
            if account.get("contract_final_alt") is not None and account.get("contract_difference") is not None:
                mode = "без капитализации" if account["contract_capitalization"] else "с капитализацией"
                body += f" {mode.capitalize()} было бы {_money(account['contract_final_alt'], currency)} (разница {_money(account['contract_difference'], currency)})."
            key = f"contract:{account['id']}:{end}:{step}"
            if partner.record_notification(db, owner, key, "contract", title, body):
                tg_text = f"📅 <b>{html.escape(title)}</b>\n\n{html.escape(body)}"
                partner.enqueue_webhook_delivery(db, key, {"type": "text", "text": tg_text, "chat_id": str(owner)})
                sent.append(key)
    db.commit()
    return sent


ANNOUNCE_KEY = "announce:contract-term"


def announce_contract_term(db):
    """Один раз сообщает владельцам проектов (бот + пуш), что у аккаунта можно задать срок контракта."""
    import html
    import partner
    title = "Новое: срок контракта у аккаунта"
    body = ("В аккаунте проекта теперь можно указать дату окончания начислений. Приложение покажет, сколько "
            "дней осталось и какая сумма будет к концу, напомнит за 30, 7 и 1 день и в день завершения "
            "пришлёт итог. Откройте проект → аккаунт → «Окончание начислений».")
    sent = []
    for (owner,) in db.execute("SELECT DISTINCT owner_id FROM projects").fetchall():
        key = f"{ANNOUNCE_KEY}:{owner}"
        if partner.record_notification(db, owner, key, "announce", title, body):
            tg_text = f"🆕 <b>{html.escape(title)}</b>\n\n{html.escape(body)}"
            partner.enqueue_webhook_delivery(db, key, {"type": "text", "text": tg_text, "chat_id": str(owner)})
            sent.append(owner)
    db.commit()
    return sent
