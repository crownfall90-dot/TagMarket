"""История сделок из терминала MT5, сводки по периодам и их оформление.

Свою базу не ведём: MT5 хранит историю сам и подтягивает её с сервера брокера.
"""

import bisect
import calendar
import html
import logging
import os
import re
import subprocess
import time
from contextlib import contextmanager
from datetime import date, datetime, time as dtime, timedelta, timezone
from math import isclose

from dotenv import load_dotenv

import accounts

log = logging.getLogger("trades")

try:                        # на сервере библиотеки MT5 нет — она только под Windows
    if os.getenv("TRADES_SOURCE") == "store":
        raise ImportError("explicit database-only mode")
    import MetaTrader5 as mt5
    HAS_MT5 = True
except ImportError:         # тогда те же отчёты строим из базы, которую наполняет агент
    mt5 = None
    HAS_MT5 = False
    import store

load_dotenv()  # настройки читаются при импорте, поэтому .env грузим здесь же

if HAS_MT5:
    BALANCE_TYPES = {mt5.DEAL_TYPE_BALANCE, mt5.DEAL_TYPE_CREDIT,
                     mt5.DEAL_TYPE_CORRECTION, mt5.DEAL_TYPE_BONUS}
    CLOSING = {mt5.DEAL_ENTRY_OUT, mt5.DEAL_ENTRY_OUT_BY, mt5.DEAL_ENTRY_INOUT}

THIN = "┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈"

def _load_config() -> None:
    """(Пере)читает денежные настройки из окружения в модульные константы.

    Вызывается при импорте и повторно из agent.sync_env() после того, как
    load_dotenv(override=True) обновит os.environ с сервера — иначе смена
    BROKER_FEE/INVESTOR_SHARE/TZ_HOURS/REPORT_FROM на сервере расходилась бы
    молча: os.environ обновлялся, а уже связанные при импорте имена модуля —
    нет, вплоть до ручного перезапуска процесса.
    """
    global SHARE, BROKER_FEE, REPORT_FROM, TZ_HOURS
    # Счёт Amplify: торгуется баланс с плечом, но результат сделок целиком
    # твой — из него лишь вычитается плата платформы (PF Deduction) и
    # корректировки. Сверено с PnL в портале: 13.40 сделок − 3.91 платы =
    # 9.23. Доли прибыли нет.
    SHARE = float(os.getenv("INVESTOR_SHARE", 1) or 1)
    # Доля брокера с прибыли: 30% удерживается, остальное — чистая прибыль инвестора
    BROKER_FEE = float(os.getenv("BROKER_FEE", 0.30))
    # С какой даты показывать историю. Сделки до неё в базе остаются, но в
    # отчёты не попадают — так отсечку можно двигать, ничего не теряя
    REPORT_FROM = datetime.fromisoformat(os.getenv("REPORT_FROM", "2026-07-01"))
    # Пояс сервера брокера: его время стоит в метках сделок, по нему же
    # считаются дни и границы периодов. Совпадает с московским
    TZ_HOURS = float(os.getenv("TZ_HOURS", 3))


DUST = 0.5      # мельче этого — след округлений, а не остаток профита
_load_config()

# Брокер держит торговый баланс равным деньгам инвестора × множитель Amplify,
# поэтому свои деньги считаются из баланса — депозиты и выводы подхватываются сами.
# Сверено на SONIC: 6585.13 / 24 = 274.38 при 274.36 в портале.
_current: str = ""      # имя счёта, к терминалу которого сейчас подключены
_multiplier: float = 1
_base: float = None     # мои деньги на дату привязки (сверено с порталом)
_base_at: datetime = None


def _find_terminal() -> str:
    env_path = os.getenv("MT5_TERMINAL")
    if env_path and os.path.isfile(env_path):
        return env_path
    candidates = [
        r"C:\Program Files\MetaTrader 5\terminal64.exe",
        r"D:\MetaTrader5\terminal64.exe",
        r"C:\Program Files (x86)\MetaTrader 5\terminal64.exe",
        r"D:\MT5-TagMarkets\terminal64.exe",
    ]
    for c in candidates:
        if os.path.isfile(c):
            return c
    return env_path or r"D:\MetaTrader5\terminal64.exe"

TERMINAL = _find_terminal()
CHART_SYMBOL = os.getenv("CHART_SYMBOL", "XAUUSD.f")  # у Tag Markets тикеры с суффиксом .f
_history_seen: set[str] = set()     # у каких счетов история уже подгружалась


# CREATE_NO_WINDOW — не даёт мигнуть чёрной консолью самому запускаемому
# процессу (актуально не для терминала, а для его дочерних консольных утилит).
# IDLE_PRIORITY_CLASS — максимальное понижение: терминал получает процессор
# только когда он не нужен вообще никому другому, и не мешает ни большим,
# ни маленьким приоритетным задачам пользователя. Для фонового опроса раз
# в несколько секунд это не заметно на скорости получения данных.
_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
_IDLE_PRIORITY = 0x00000040 if os.name == "nt" else 0


def _terminal_running(executable: str = "terminal64.exe") -> bool:
    """Проверить в памяти без запуска tasklist, работает ли уже терминал."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        class _ProcessEntry32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260),
            ]

        kernel32 = ctypes.windll.kernel32
        snap = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
        if snap in (0, -1, wintypes.HANDLE(-1).value):
            return False
        try:
            entry = _ProcessEntry32W()
            entry.dwSize = ctypes.sizeof(_ProcessEntry32W)
            target = os.path.basename(executable).lower()
            if kernel32.Process32FirstW(snap, ctypes.byref(entry)):
                while True:
                    if entry.szExeFile.lower() == target:
                        return True
                    if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                        break
        finally:
            kernel32.CloseHandle(snap)
    except Exception:
        pass
    return False


def _launch(terminal_path: str = TERMINAL) -> None:
    """Поднять терминал скрытым и с минимальным приоритетом, если он ещё не запущен.

    Терминалу нужен рабочий стол, поэтому службой его не сделать, но окно
    можно не показывать вовсе: работает молча, не мешает и не закрывается
    случайным кликом.
    """
    startup = None
    if os.name == "nt":
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = 0     # SW_HIDE — ни окна, ни кнопки в панели задач
    flags = _NO_WINDOW | _IDLE_PRIORITY
    proc = subprocess.Popen([terminal_path], cwd=os.path.dirname(terminal_path), startupinfo=startup,
                            creationflags=flags)
    _lower_priority(proc.pid)
    # MT5 может сам показать окно уже после старта: прячем его сразу и
    # повторяем на всём запуске вместо 20 секунд ожидания с окном на экране.
    started = time.monotonic()
    deadline = started + 20
    last_hidden: float | None = None
    while proc.poll() is None:
        hidden = hide_terminal(proc.pid)
        now = time.monotonic()
        if isinstance(hidden, int) and hidden > 0:
            last_hidden = now
        if last_hidden is not None and now - started >= 5.0 and now - last_hidden >= 3.0:
            break
        remaining = deadline - now
        if remaining <= 0:
            break
        time.sleep(min(0.1, remaining))
    hide_terminal(proc.pid)


def _lower_priority(pid: int) -> None:
    """Прижать терминал к минимуму по CPU-приоритету.

    На случай если сам терминал перевыставит себе приоритет после старта —
    флаг при запуске такое не гарантирует. PROCESS_MODE_BACKGROUND_BEGIN
    по WinAPI работает только для GetCurrentProcess(), не для чужого pid.
    """
    if os.name != "nt":
        return
    try:
        import ctypes
        PROCESS_SET_INFORMATION = 0x0200
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        h = ctypes.windll.kernel32.OpenProcess(
            PROCESS_SET_INFORMATION | PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if h:
            ctypes.windll.kernel32.SetPriorityClass(h, _IDLE_PRIORITY)
            ctypes.windll.kernel32.CloseHandle(h)
    except Exception:
        pass     # не критично — терминал и так стартовал с пониженным приоритетом


def _is_terminal_window(cls_val: str, image_name: str | None, target_exe: str = "terminal64.exe") -> bool:
    """Опознаёт окно MT5 без риска скрыть чужое окно со словом Terminal в классе."""
    if image_name:
        return os.path.basename(image_name.replace("\\", "/")).lower() == target_exe.lower()
    return "MetaQuotes" in cls_val or "MetaTrader" in cls_val


def hide_terminal(pid: int = None, executable: str = "terminal64.exe") -> int:
    """Спрятать окна терминала. Возвращает, сколько окон скрыто.

    Флага при запуске мало: MT5 показывает окно сам, уже после старта.
    """
    if os.name != "nt":
        return 0
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    hidden = 0
    pid_images: dict[int, str | None] = {}
    target_exe = os.path.basename(executable) or "terminal64.exe"
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

    def _image_for_pid(owner_pid: int) -> str | None:
        if owner_pid in pid_images:
            return pid_images[owner_pid]
        image: str | None = None
        h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, owner_pid)
        if h:
            buf = ctypes.create_unicode_buffer(512)
            size = wintypes.DWORD(512)
            if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                image = buf.value
            kernel32.CloseHandle(h)
        pid_images[owner_pid] = image
        return image

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(hwnd, _):
        nonlocal hidden
        if not user32.IsWindowVisible(hwnd):
            return True
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if pid is not None:
            if owner.value != pid:
                return True
            matches = True
        else:
            cls = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, cls, 256)
            image_name = _image_for_pid(owner.value) if owner.value else None
            matches = _is_terminal_window(cls.value, image_name, target_exe)
        if matches:
            user32.ShowWindow(hwnd, 0)      # SW_HIDE
            hidden += 1
        return True

    user32.EnumWindows(visit, 0)
    return hidden


class _Account:
    """Счёт так, как его видит бот на сервере — данные приносит агент."""

    def __init__(self, row: dict):
        self.login = row["login"]
        self.balance = row["balance"] or 0.0
        self.equity = row["equity"] or 0.0
        self.currency = row["currency"] or "USD"
        self.server = row["server"] or ""


_db = None          # соединение с базой сделок, если работаем без терминала
_login: int = 0
_active_account: dict | None = None


@contextmanager
def using(acc: dict):
    """Временно переключить контекст счёта и гарантированно восстановить прежний.

    Исключает тихое затирание ``_active_account`` / ``_login`` / ``_multiplier``
    при вложенных вызовах (поиск доноров, расчёт кабинета в partner.py и т.п.).
    """
    global _current, _multiplier, _login, _base, _base_at, _active_account
    saved = (_current, _multiplier, _login, _base, _base_at, _active_account)
    try:
        use(acc)
        yield
    finally:
        if HAS_MT5 and saved[5] is not None and saved[2] != _login:
            use(saved[5])
        else:
            _current, _multiplier, _login, _base, _base_at, _active_account = saved


def _store_db():
    global _db
    if _db is None:
        _db = store.open_db()
    return _db


def use(acc: dict) -> None:
    """Переключить терминал на этот счёт.

    Терминал один на всех: его IPC-порт (127.0.0.1:22346) жёстко зашит, поэтому
    второй запущенный терминал получает bind error и Python до него не достучится.
    Смена счёта логином занимает около секунды — этого достаточно.
    """
    global _current, _multiplier, _login, _base, _base_at, _active_account
    _active_account = acc
    _multiplier = float(acc.get("multiplier", 1) or 1)
    _login = int(acc["login"])
    _base = float(acc["base"]) if acc.get("base") is not None else None
    _base_at = datetime.fromisoformat(acc["base_at"]) if acc.get("base_at") else None
    if not HAS_MT5:     # на сервере терминала нет: всё уже лежит в базе
        _current = acc["name"]
        return

    # сверяем не имя, а реальный логин в терминале: терминал общий, и другой
    # процесс мог переключить его на свой счёт — тогда мы бы отдали чужие цифры
    info = mt5.account_info()
    if _current == acc["name"] and info and int(info.login) == int(acc["login"]):
        return
    mt5.shutdown()

    terminal_path = acc.get("terminal") or TERMINAL

    def start() -> bool:
        return mt5.initialize(path=terminal_path, login=int(acc["login"]),
                              password=acc["password"], server=acc["server"], timeout=60000)

    if not _terminal_running(terminal_path):
        _launch(terminal_path)
    ok = start()
    hide_terminal()
    if not ok and not _terminal_running(terminal_path):
        # терминал упал или не успел подняться — запускаем и пробуем снова
        _launch(terminal_path)
        ok = start()
        hide_terminal()
    if not ok:
        _current = ""
        raise RuntimeError(f"{acc['name']}: не удалось войти в счёт — {mt5.last_error()}")

    # смена счёта в терминале не мгновенна: пока она идёт, account_info отдаёт
    # прежний счёт — без этой проверки отчёт покажет чужие цифры
    for _ in range(20):
        hide_terminal()
        info = mt5.account_info()
        if info and info.login == int(acc["login"]):
            break
        time.sleep(0.5)
    else:
        _current = ""
        raise RuntimeError(f"{acc['name']}: терминал остался на другом счёте")
    hide_terminal()

    # после смены счёта история подтягивается с сервера не мгновенно, и первый
    # отчёт показал бы «сделок не было» — ждём только при первом входе в счёт
    if acc["name"] not in _history_seen:
        end, seen = clock() + timedelta(days=1), -1
        for _ in range(30):     # ждём, пока счётчик перестанет расти: догрузка идёт порциями,
            total = mt5.history_deals_total(datetime(2000, 1, 1), end)   # и половина истории
            if total and total == seen:                                  # выглядела бы как
                break                                                    # новые сделки
            seen = total
            time.sleep(0.5)
        _history_seen.add(acc["name"])
    _current = acc["name"]


def _capital_moves(since: datetime, until: datetime = None) -> float:
    """Движение капитала после даты, ÷ плечо. Прибыль (Profit) — не капитал.

    Историю берём целиком (all_history): отсечка REPORT_FROM касается отчётов,
    а не денег — исходный взнос часто старше её, и без него капитал уходил
    в минус.
    """
    total = 0.0
    for r in fetch(since, until or clock() + timedelta(days=1), all_history=True):
        if r["is_balance"] and is_transfer(r) and not is_profit_side(r):
            total += r["net"]
    return total / _multiplier if _multiplier else total


def rolled_base(acc: dict, boundary: datetime):
    """Опора капитала (base) с датой, сдвинутой на границу свёртки.

    capital() = base + движения после base_at, а свёртка удаляет сделки старше
    boundary: пополнения и выводы свёрнутых месяцев пропадали из капитала. Перед
    свёрткой переносим их в base, а base_at ставим на границу — повторный вызов
    ничего не меняет. None — сдвигать нечего.
    """
    if acc.get("base") is None:
        return None
    use(acc)
    since = _base_at or datetime(2000, 1, 1)
    if since >= boundary:
        return None
    moves = _capital_moves(since, boundary - timedelta(microseconds=1))
    return float(acc["base"]) + moves, boundary.isoformat()


def _mark(row: dict) -> tuple:
    return (row["time"], row.get("ticket", 0))


def _upto(rows: list[dict], upto: tuple, inclusive: bool) -> list[dict]:
    """Строки до отметки (время, тикет): включая её или без неё."""
    return [r for r in rows if (_mark(r) <= upto if inclusive else _mark(r) < upto)]


def _profit_on_account(upto: tuple = None, inclusive: bool = True) -> float:
    """Сколько нераспределённого профита лежит в балансе счёта (валовым).

    Прибыль от сделок ложится в баланс 1:1, без плеча, и остаётся там, пока
    её не выведут или не реинвестируют. Долю брокера считать не нужно: она
    уходит с того же баланса строкой PF Deduction, то есть в остатке её уже
    нет. Нужно это, чтобы отделить профит от капитала: делить на плечо весь
    баланс нельзя — капитал вышел бы завышенным на профит ÷ плечо.

    На сервере сделки старше текущего месяца ежедневно сворачиваются
    (store.rollup) и удаляются из deals — без затравки отсюда профит,
    заработанный в закрытых месяцах и всё ещё не выведенный, становился
    невидим сразу после первой же свёртки: капитал завышался на его
    величину ÷ плечо, а «Накоплено профита» показывало 0. На терминале
    (HAS_MT5) такой свёртки нет, история всегда полная — там она не нужна.
    """
    left = 0.0 if HAS_MT5 else _stored_profit_carry()
    try:
        rows = fetch(REPORT_FROM, clock() + timedelta(days=1))
    except Exception:
        return max(left, 0.0)
    if upto is not None:                        # «как было на момент операции»
        rows = _upto(rows, upto, inclusive)
    for r in rows:
        if r["is_closing"]:
            left += r["net"]                    # заработали — профит вырос
        elif r["is_balance"]:
            if is_perf_fee(r):
                left += r["net"]                # доля брокера ушла с баланса
            elif is_transfer(r) and is_profit_side(r):
                left += r["net"]                # вывели или реинвестировали
    return max(left, 0.0)


def _stored_profit_carry() -> float:
    """Профит из уже свёрнутых месяцев (их сделок в deals больше нет)."""
    if not _login:
        return 0.0
    row = store.get_state(_store_db(), _login)
    return float(row["profit_carry"] or 0.0) if row else 0.0


def capital() -> float:
    """Вложенный капитал (аналог Invested в портале).

    По умолчанию считаем из баланса: брокер держит торговый баланс равным деньгам
    инвестора × множитель Amplify, плюс нераспределённый профит (он лежит
    1:1). Отсюда капитал = (баланс − профит) ÷ плечо. Это самая свежая
    величина — она меняется вместе с каждым пополнением и выводом.

    Если пользователь вручную привязал Invested из портала, он становится
    опорой до сброса привязки. Дальнейшие пополнения и выводы добавляются к
    нему из истории после даты привязки.

    Нулевой баланс тоже является валидным состоянием; проверяем наличие
    данных счёта, а не истинность его баланса.
    """
    a = account()
    if a is not None and a.balance == 0:
        return 0.0
    if _base is not None:
        extra = _capital_moves(_base_at) if _base_at else 0.0
        return max(0.0, _base + extra)

    if a is not None and _multiplier:
        return max(0.0, (a.balance - _profit_on_account()) / _multiplier)

    # Капитал, сложенный из всей истории счёта: живые сделки плюс свёрнутые
    # месяцы. Прибыль в него не попадает.
    from_history = _stored_capital()
    if from_history:
        return from_history
    return _capital_moves(datetime(2000, 1, 1))


def _stored_capital() -> float:
    """Капитал по всей истории счёта.

    На сервере сделки старше текущего месяца свёрнуты в месячные итоги, и по
    одной таблице deals капитал недосчитывался: у счёта с депозитом в июне
    выходил ноль. Поэтому складываем живые сделки со свёрнутыми transfers —
    при свёртке они сохраняются как раз для этого.

    Агентский capital_hist остаётся запасным вариантом: он приходит с машины
    с терминалом, но может отстать (агент офлайн) или прийти неполным со
    старой версии агента, которая считала капитал с отсечки REPORT_FROM.

    Архивные m["transfers"] держат капитал и профит вместе (для отображения),
    делить их целиком на плечо нельзя — реинвест профита (Adjust/Upgrade)
    считался бы капиталом в 24 раза меньше настоящего. capital_transfers —
    та же сумма, но только движения капитала, добавлена рядом специально
    для этой реконструкции.
    """
    if HAS_MT5:                     # у терминала история под рукой, считаем сами
        return _capital_moves(datetime(2000, 1, 1))
    if not _login:
        return 0.0
    live = _capital_moves(datetime(2000, 1, 1))
    archived = sum(m.get("capital_transfers") or 0.0 for m in archive()) / (_multiplier or 1)
    from_deals = live + archived
    row = store.get_state(_store_db(), _login)
    from_agent = float(row["capital_hist"] or 0.0) if row else 0.0
    # Если история сделок и свёрнутых месяцев собрана — опираемся на неё,
    # так как max(from_deals, from_agent) скрывал бы реальный вывод средств.
    # from_agent (capital_hist) остаётся запасом, если локальной истории ещё нет.
    if from_deals > 0.0:
        return from_deals
    return from_agent if from_agent > 0.0 else from_deals


_moves_index = (None, -1, [], [0.0])      # (список строк, его длина, времена движений, суммы «после»)


def _moves_for(rows: list[dict]):
    """Индекс движений капитала по списку строк: времена по возрастанию и суммы от каждой позиции до конца.

    Строится один раз на список (пока он тот же и не менялся по длине): раньше каждая сделка заново
    суммировала все строки, и расчёт счёта с десятками тысяч сделок рос квадратично (30 000 сделок — секунды)."""
    global _moves_index
    cached = _moves_index
    if cached[0] is rows and cached[1] == len(rows):
        return cached
    moves = sorted(((r["time"], own_amount(r)) for r in rows
                    if r["is_balance"] and is_transfer(r) and not is_profit_side(r)), key=lambda m: m[0])
    suffix = [0.0] * (len(moves) + 1)
    for i in range(len(moves) - 1, -1, -1):
        suffix[i] = suffix[i + 1] + moves[i][1]
    _moves_index = (rows, len(rows), [t for t, _ in moves], suffix)      # присваивание целиком: безопасно и для потоков
    return _moves_index


def capital_moves_after(rows: list[dict], when: datetime) -> float:
    """Сколько капитала завели или вывели после этой даты (в реальных деньгах).

    Вывод прибыли капитал не меняет, поэтому такие строки не в счёт.
    """
    _, _, times, suffix = _moves_for(rows)
    return suffix[bisect.bisect_right(times, when)]


def capital_at(when: datetime, rows: list[dict], current: float = None) -> float:
    """Капитал на дату: сегодняшний минус всё, что пришло после неё.

    Без этого проценты врут при пополнениях: прибыль заработана на прежнем,
    меньшем капитале, а делилась бы на нынешний. Счёт, куда в середине месяца
    завели денег, показывал +1.84% вместо честных +6.6% — при том, что копирует
    ту же стратегию, что и соседние счета.

    current — уже посчитанный capital(): в циклах по сделкам он один и тот же,
    а пересчёт на каждую строку заново читал баланс и историю из базы (сотни
    запросов на один экран Mini App).
    """
    return (capital() if current is None else current) - capital_moves_after(rows, when)


TRADE_ROUNDING_LIMIT = 0.05   # полцента округления здесь составляет от 10% результата
MIN_RELIABLE_TRADE_CAPITAL = 1.0
COPIED_CLOSE_WINDOW = timedelta(seconds=2)


def reference_trade_percentages(acc: dict, deals: list[tuple[dict, float]], cur: str) -> dict[int, float]:
    """Процент того же закрытия на более крупном счёте, если свой неточен или недоступен."""
    if HAS_MT5 or acc is None:
        return {}
    small_deals = [(row, base) for row, base in deals
                   if row["is_closing"] and row.get("price")
                   and row.get("symbol") and row.get("side")
                   and (base < MIN_RELIABLE_TRADE_CAPITAL or abs(row["net"]) <= TRADE_ROUNDING_LIMIT)]
    if not small_deals:
        return {}

    db = _store_db()
    best = {}
    first = min(row["time"] for row, _ in small_deals)
    last = max(row["time"] for row, _ in small_deals)
    try:
        sources = [peer for peer in accounts.load() if not peer.get("shared_by")]
        for peer in accounts.dedup(sources, by_owner=False):
            login = int(peer["login"])
            if login == int(acc["login"]) or peer["server"] != acc["server"]:
                continue
            state = store.get_state(db, login)
            if not state or (state["currency"] or "USD") != cur:
                continue

            peer_rows = store.fetch(db, login, first - COPIED_CLOSE_WINDOW, last + COPIED_CLOSE_WINDOW)
            times = [r["time"] for r in peer_rows]
            history = None
            for row, base in small_deals:
                when = row["time"]
                symbol = row["symbol"].split(".")[0].upper()
                side = row["side"].upper()
                start = bisect.bisect_left(times, when - COPIED_CLOSE_WINDOW)
                end = bisect.bisect_right(times, when + COPIED_CLOSE_WINDOW)
                nearby = peer_rows[start:end]
                matches = [other for other in nearby
                           if other["is_closing"] and (other["symbol"] or "").split(".")[0].upper() == symbol
                           and (other["side"] or "").upper() == side and other["price"]
                           and isclose(row["price"], other["price"], rel_tol=0.0001)]
                if len(matches) != 1:
                    continue
                other, = matches
                if abs(other["net"] or 0) <= TRADE_ROUNDING_LIMIT:
                    continue
                if history is None:
                    use(peer)
                    current = capital()
                    history = fetch(datetime(2000, 1, 1), clock() + timedelta(days=1), all_history=True)
                peer_base = capital_at(other["time"], history, current)
                ticket = row["ticket"]
                if (peer_base >= MIN_RELIABLE_TRADE_CAPITAL
                        and peer_base > best.get(ticket, (base, None))[0]):
                    best[ticket] = (peer_base, net_of_fee(mine(other["net"])) / peer_base * 100)
    finally:
        use(acc)
    return {ticket: percent for ticket, (_, percent) in best.items()}


def _strategy_key(acc: dict) -> str:
    return str(acc.get("strategy") or acc.get("name") or "").strip().casefold()


def _donor_peers(acc: dict, cur: str) -> tuple[list[dict], list[dict]]:
    """Неразделённые счета того же сервера и валюты: (той же стратегии, остальные)."""
    same_strategy, other = [], []
    target_strat = _strategy_key(acc)
    sources = [peer for peer in accounts.load() if not peer.get("shared_by")]
    db = _store_db()
    for peer in accounts.dedup(sources, by_owner=False):
        login = int(peer["login"])
        if login == int(acc["login"]) or peer.get("server") != acc.get("server"):
            continue
        state = store.get_state(db, login)
        if not state or (state["currency"] or "USD") != cur:
            continue
        if target_strat and _strategy_key(peer) == target_strat:
            same_strategy.append(peer)
        else:
            other.append(peer)
    return same_strategy, other


def _pick_donor_month(acc: dict, peers: list[dict], month_key: str) -> float | None:
    db = _store_db()
    best_base = MIN_RELIABLE_TRADE_CAPITAL - 1e-9
    best_growth = None
    year, mon = map(int, month_key.split("-"))
    month_end = datetime(year, mon, calendar.monthrange(year, mon)[1], 23, 59, 59)
    try:
        for peer in peers:
            login = int(peer["login"])
            row = db.execute(
                "SELECT trades, gross, platform, growth FROM months WHERE login=? AND month=?",
                (login, month_key),
            ).fetchone()
            if not row or row[3] is None:
                continue
            with using(peer):
                current = capital()
                history = fetch(datetime(2000, 1, 1), clock() + timedelta(days=1), all_history=True)
                peer_base = capital_at(month_end, history, current)
            if peer_base >= MIN_RELIABLE_TRADE_CAPITAL and peer_base > best_base:
                best_base = peer_base
                best_growth = float(row[3])
    finally:
        use(acc)
    return best_growth


def reference_month_percentage(acc: dict, month_key: str, cur: str) -> float | None:
    """Процент свёрнутого месяца с самого крупного счёта той же стратегии (fallback: сервера)."""
    if HAS_MT5 or acc is None:
        return None
    same_strategy, other = _donor_peers(acc, cur)
    val = _pick_donor_month(acc, same_strategy, month_key)
    return val if val is not None else _pick_donor_month(acc, other, month_key)


def _pick_donor_day(acc: dict, peers: list[dict], day) -> float | None:
    db = _store_db()
    day_start = datetime(day.year, day.month, day.day)
    day_end = day_start + timedelta(days=1)
    best_base = MIN_RELIABLE_TRADE_CAPITAL - 1e-9
    best_pct = None
    for peer in peers:
        login = int(peer["login"])
        peer_day = [r for r in store.fetch(db, login, day_start, day_end) if r["is_closing"]]
        if not peer_day:
            continue
        with using(peer):
            current = capital()
            history = fetch(datetime(2000, 1, 1), clock() + timedelta(days=1), all_history=True)
            peer_base = capital_at(peer_day[0]["time"], history, current)
            if peer_base < MIN_RELIABLE_TRADE_CAPITAL or peer_base <= best_base:
                continue
            # без рекурсивного обращения к донорам
            gain = 0.0
            reliable = True
            for r in peer_day:
                b = capital_at(r["time"], history, current)
                if b < MIN_RELIABLE_TRADE_CAPITAL:
                    reliable = False
                    break
                gain += net_of_fee(mine(r["net"])) / b
            if reliable:
                best_base = peer_base
                best_pct = gain * 100
    return best_pct


def reference_day_percentage(acc: dict, day, cur: str) -> float | None:
    """Самый точный процент стратегии за день по самому крупному счёту с балансом >= $1."""
    if HAS_MT5 or acc is None:
        return None
    same_strategy, other = _donor_peers(acc, cur)
    val = _pick_donor_day(acc, same_strategy, day)
    return val if val is not None else _pick_donor_day(acc, other, day)


class TradeReturns:
    """Проценты сделок и периодов одного счёта, рассчитанные из общей выборки."""

    def __init__(self, rows, flows=None, current=None, acc=None, cur=None):
        self.flows = rows if flows is None else flows
        self.current = capital() if current is None else current
        bases = [(row, capital_at(row["time"], self.flows, self.current))
                 for row in rows if row["is_closing"]]
        active = acc if acc is not None else _active_account
        self.active = active
        self.cur = cur or currency()
        self._month_refs: dict[str, float | None] = {}
        self._day_refs: dict = {}
        self.references = reference_trade_percentages(active, bases, self.cur) if active else {}
        self.deals = {
            row.get("ticket"): self.references.get(
                row.get("ticket"), net_of_fee(mine(row["net"])) / base * 100
                if base >= MIN_RELIABLE_TRADE_CAPITAL else None)
            for row, base in bases
        }

    def month_ref(self, month_key: str) -> float | None:
        if month_key not in self._month_refs:
            self._month_refs[month_key] = (
                reference_month_percentage(self.active, month_key, self.cur) if self.active else None
            )
        return self._month_refs[month_key]

    def day_ref(self, day) -> float | None:
        if day not in self._day_refs:
            self._day_refs[day] = (
                reference_day_percentage(self.active, day, self.cur) if self.active else None
            )
        return self._day_refs[day]

    def period(self, rows, archived=()):
        resolved_archived = []
        for m in archived:
            needs_ref = (
                m.get("growth_unavailable")
                or ((m.get("trades") or m.get("gross") or m.get("platform"))
                    and m.get("growth") is None
                    and self.archive_base(m) < MIN_RELIABLE_TRADE_CAPITAL)
            )
            if needs_ref:
                donor_growth = self.month_ref(m["month"])
                if donor_growth is None:
                    return None
                resolved_archived.append({**m, "growth": donor_growth})
            else:
                resolved_archived.append(m)

        closed = [r for r in rows if r["is_closing"]]
        unresolved_days = {r["time"].date() for r in closed if self.deals.get(r.get("ticket")) is None}
        if not unresolved_days:
            return period_growth(rows, self.flows, resolved_archived, self.current,
                                 reference_pcts=self.references)

        # Для дней, где у счёта < $1 не нашлось точного совпадения по сделке,
        # берём самый точный дневной процент стратегии с крупного счёта.
        day_pcts = {}
        for day in unresolved_days:
            val = self.day_ref(day)
            if val is None:
                return None
            day_pcts[day] = val

        g = 1.0
        for m in resolved_archived:
            if m.get("growth") is not None:
                g *= 1 + m["growth"] / 100
                continue
            year, mon = map(int, m["month"].split("-"))
            base = capital_at(datetime(year, mon, calendar.monthrange(year, mon)[1], 23, 59, 59),
                              self.flows, self.current)
            if base > 0:
                g *= 1 + net_of_fee(mine((m.get("gross") or 0) + (m.get("platform") or 0))) / base

        by_month: dict = {}
        seen_days: set = set()
        for r in closed:
            day = r["time"].date()
            key = (day.year, day.month)
            if day in day_pcts:
                if day not in seen_days:
                    seen_days.add(day)
                    by_month[key] = by_month.get(key, 0.0) + day_pcts[day] / 100
                continue
            ticket = r.get("ticket")
            if ticket in self.references:
                gain = self.references[ticket] / 100
            else:
                base = capital_at(r["time"], self.flows, self.current)
                if base <= 0:
                    continue
                gain = net_of_fee(mine(r["net"])) / base
            by_month[key] = by_month.get(key, 0.0) + gain
        for part in by_month.values():
            g *= 1 + part
        return (g - 1) * 100

    def archive_base(self, month):
        year, mon = map(int, month["month"].split("-"))
        end = datetime(year, mon, calendar.monthrange(year, mon)[1], 23, 59, 59)
        return capital_at(end, self.flows, self.current)


def capital_around(row: dict) -> tuple[float, float]:
    """Капитал до и после этой операции.

    Брать текущий капитал и вычитать сумму нельзя: если операций в один момент
    несколько (вывод и следом реинвест), каждая посчитает «было» от одного и
    того же «сейчас», и соседние уведомления будут спорить друг с другом —
    «было 794.02» и «было 786.82» про один и тот же счёт.
    Поэтому отматываем назад все движения капитала, случившиеся позже этой
    строки, и получаем состояние ровно на её момент.
    """
    try:
        later = fetch(row["time"], clock() + timedelta(days=1))
    except Exception:       # истории под рукой нет — довольствуемся текущим
        later = []
    mark = (row["time"], row.get("ticket", 0))
    after = sum(own_amount(r) for r in later
                if r["is_balance"] and is_transfer(r) and not is_profit_side(r)
                and (r["time"], r.get("ticket", 0)) > mark)
    became = capital() - after
    own = own_amount(row)
    # сделка и вывод прибыли капитал не трогают — до и после он один и тот же
    if not row["is_balance"] or is_profit_side(row):
        return became, became
    return became - own, became


def strategy_around(row: dict) -> dict:
    """Деньги на стратегии до и после операции: капитал + накопленный профит.

    После сделки сумма растёт на её профит, после вывода профита на баланс
    Tag Markets — уменьшается, реинвест переносит профит в капитал, и сумма
    не меняется. Считается на момент самой операции, а не «на сейчас»:
    событие может догнать нас с опозданием (терминал был выключен), и
    сегодняшний остаток к нему не относится.
    """
    cap_was, cap_became = capital_around(row)
    mark = _mark(row)
    kept_became = retained(mark, True)
    kept_was = retained(mark, False)
    return {"was": cap_was + kept_was, "became": cap_became + kept_became,
            "cap_was": cap_was, "cap_became": cap_became,
            "kept_was": kept_was, "kept_became": kept_became}


def period_growth(rows: list[dict], flows: list[dict], archived=(), current: float = None,
                  *, reference_pcts: dict[int, float] = None) -> float:
    """Доходность периода, %: живые сделки — growth_pct, свёрнутые месяцы —
    процентом, сохранённым при свёртке; месяцы перемножаются, как в growth_all.

    Единая мера для карточек, «Динамики», «По месяцам» и итогов дня. Раньше
    отчёты делили сумму периода на один капитал (сегодняшний или на конец
    месяца), а карточка «Этот месяц» — каждую сделку на капитал её момента;
    при пополнении или выводе посреди месяца проценты расходились.
    """
    g = 1.0
    for m in archived:
        if m.get("growth") is not None:
            g *= 1 + m["growth"] / 100
            continue
        # старые свёртки процент не сохраняли (на сервере так у июня 2026):
        # берём прибыль месяца к капиталу на его конец — не 0% и не к сегодняшнему
        year, mon = map(int, m["month"].split("-"))
        base = capital_at(datetime(year, mon, calendar.monthrange(year, mon)[1], 23, 59, 59),
                          flows, current)
        if base > 0:
            g *= 1 + net_of_fee(mine((m.get("gross") or 0) + (m.get("platform") or 0))) / base
    return (g * (1 + growth_pct(rows, flows, current, reference_pcts=reference_pcts) / 100) - 1) * 100


def growth_pct(rows: list[dict], flows: list[dict] = None, current: float = None,
               *, reference_pcts: dict[int, float] = None) -> float:
    """Доходность за период: доходности сделок к капиталу на их момент, сложенные.

    Внутри месяца складываем, а не перемножаем (месяцы перемножаются, как в
    period_growth). Прибыль не остаётся на стратегии и не увеличивает базу — она копится отдельно, а торгует всё тот же вложенный
    капитал. Сложное перемножение давало 19.8% там, где у стратегии в отчёте
    18.20% (455.01 ÷ 2500 — ровно их цифра).

    Капитал берётся на момент каждой сделки, поэтому пополнение в середине
    месяца не занижает прежние сделки: счёт с довнесением показывал +2.1%
    вместо +7.1% при той же стратегии, что и соседние.
    """
    flows = rows if flows is None else flows
    closed = [r for r in rows if r["is_closing"]]
    if not closed:
        return 0.0
    if current is None:
        current = capital()     # один раз на весь период, а не на каждую сделку
    # внутри месяца доходности складываются, а месяцы перемножаются — так же,
    # как у свёрнутых месяцев в period_growth; иначе период, пересекающий
    # границу месяца, считался бы иначе, чем его же месяцы по отдельности
    by_month: dict = {}
    for r in closed:
        if reference_pcts and r.get("ticket") in reference_pcts:
            gain = reference_pcts[r["ticket"]] / 100
        else:
            base = capital_at(r["time"], flows, current)
            if base <= 0:
                continue
            gain = net_of_fee(mine(r["net"])) / base
        key = (r["time"].year, r["time"].month)
        by_month[key] = by_month.get(key, 0.0) + gain
    g = 1.0
    for part in by_month.values():
        g *= 1 + part
    return (g - 1) * 100


def _settled_at(rows: list[dict]):
    """Когда профит последний раз был рассчитан: удержание брокера (PF Deduction)
    или вывод/реинвест, после которого профита на счёте не осталось.

    Выведен весь профит — всё, что было до вывода, закрыто: с этих денег долю
    брокера больше не ждём. Иначе 30% с уже выведенного ещё раз вычитались из
    следующей сделки: после «вывел профит, осталось 1 999» сделка +15.42 давала
    «1 999.00 → 2 009.40». Частичный вывод расчёт не закрывает — с оставшегося
    профита доля брокера по-прежнему положена.
    """
    left, at = (0.0 if HAS_MT5 else _stored_profit_carry()), None
    for r in sorted(rows, key=_mark):
        if r["is_closing"]:
            left += r["net"]
        elif r["is_balance"] and is_perf_fee(r):
            left += r["net"]
            at = r["time"]
        elif r["is_balance"] and is_transfer(r) and is_profit_side(r):
            left += r["net"]
            if left < DUST:
                at = r["time"]
    return at


def retained(upto: tuple = None, inclusive: bool = True) -> float:
    """Накопленный профит чистыми — то, что реально лежит на стратегии.

    Это тот же остаток, что лежит в балансе (_profit_on_account), только
    чистыми: с части сделок брокер свою долю ещё не удержал — PF Deduction
    приходит раз в неделю. Без этой поправки после сделки на 36.31 валовых
    бот писал 49.21 накоплено, хотя на руки причиталось 25.42.
    """
    gross = _profit_on_account(upto, inclusive)
    if not gross:
        return 0.0
    try:
        rows = fetch(REPORT_FROM, clock() + timedelta(days=1))
    except Exception:       # истории под рукой нет — отдаём как есть
        return gross
    if upto is not None:
        rows = _upto(rows, upto, inclusive)
    last_fee = _settled_at(rows)
    pending = sum(r["net"] for r in rows
                  if r["is_closing"] and (last_fee is None or r["time"] > last_fee))
    left = mine(gross) - BROKER_FEE * max(pending, 0.0)
    # Выводы записываются с точностью до копейки, и после нескольких операций
    # остаётся пыль: вывели весь профит, а бот показывал +0.16. Считаем нулём —
    # это не деньги, а округление.
    return 0.0 if left < DUST else left


def invested() -> float:
    """Мои деньги на стратегии сейчас = капитал + накопленный профит.

    Баланс = капитал×плечо + прибыль (прибыль лежит 1:1), поэтому весь баланс
    на плечо делить нельзя. Сверено с порталом: 2500 + 39.40 = баланс 60039.40.
    """
    return capital() + retained()

# пополнения, выводы, апгрейды и сопутствующие им корректировки —
# это перемещение денег, а не результат торговли
TRANSFER_WORDS = ("deposit", "withdraw", "upgrade", "transfer", "credit", "adjust")


def mine(v: float) -> float:
    """Результат в деньгах инвестора."""
    return v * SHARE


def net_of_fee(v: float) -> float:
    """Чистый результат: то, что реально можно вывести или реинвестировать.

    Доля брокера 30% применяется и к прибыли, и к убытку — на счёт инвестора
    попадает 70% результата сделки.
    """
    return v * (1 - BROKER_FEE)


def is_transfer(row: dict) -> bool:
    return any(w in (row["comment"] or "").lower() for w in TRANSFER_WORDS)


def is_perf_fee(row: dict) -> bool:
    """Еженедельное удержание доли брокера («PF Deduction»).

    Это те же 30%, что уже сняты net_of_fee: сверено — удержание равно ровно
    30% от валовой прибыли закрытых сделок за прошедшую неделю. Считать его
    ещё и расходом значит вычесть комиссию дважды (месяц показывал +108.39
    вместо +164.56 — на две недели, +73.01 и +91.56, приходились два таких
    удержания).
    """
    return "pf deduction" in (row["comment"] or "").lower()


def is_profit_side(row: dict) -> bool:
    """Движение по прибыли, а не по капиталу — значит реальные деньги, 1:1.

    Реинвест приходит парой строк в один момент: «Adjust-6.92» (из прибыли
    списали 6.92) и «Upgrade-166.08» (в капитал добавили 166.08 ÷ 24 = 6.92).
    Adjust мы принимали за капитал и делили на плечо — выходило −0.29 вместо
    −6.92, и уведомления спорили друг с другом.
    """
    note = (row.get("comment") or "").lower()
    return "profit" in note or "adjust" in note


# Реинвест — пара строк Adjust (из профита) + Upgrade (в капитал). Брокер
# проводит их одним моментом, но метки иногда расходятся на секунду, и при
# сравнении на точное равенство одно событие показывалось двумя
REINVEST_PAIR_SECONDS = 5


def same_moment(a: datetime, b: datetime) -> bool:
    """Одна ли это операция по времени — для склейки половин реинвеста."""
    return abs((a - b).total_seconds()) <= REINVEST_PAIR_SECONDS


def own_amount(row: dict) -> float:
    """Сколько это в реальных деньгах инвестора.

    Сверено с Tag Wallet: капитал усиливается плечом (Deposit 92.79 в кошельке =
    2226.96 на счёте, ×24), а прибыль лежит в балансе 1:1 — поэтому вывод прибыли
    приходит уже в реальных деньгах и делить его на плечо нельзя.
    """
    net = row["net"]
    if is_profit_side(row):
        return net                      # прибыль — уже реальные деньги
    return net / _multiplier if _multiplier else net


def reinvest_half(row: dict) -> str:
    """Половина реинвеста: "adjust" (списано из профита) или "upgrade"
    (добавлено в капитал); "" — строка не из реинвеста."""
    if not row["is_balance"]:
        return ""
    note = (row["comment"] or "").lower()
    if "adjust" in note:
        return "adjust"
    if "upgrade" in note and not is_profit_side(row):
        return "upgrade"
    return ""


def wallet_transfer(row: dict) -> float:
    """Сколько денег строка перевела между стратегией и балансом Tag Markets,
    в любую сторону; 0 — это не такой перевод.

    Вывод профита или капитала на баланс и заведение денег с баланса на
    стратегию портал сообщает ещё и вебхуком «пополнение баланса кабинета» —
    одно событие, увиденное с двух сторон (см. partner.twin_claim). Реинвест
    из стратегии не выходит, удержание доли брокера — тоже.
    """
    if (not row["is_balance"] or not is_transfer(row) or is_perf_fee(row)
            or reinvest_half(row)):
        return 0.0
    return round(abs(own_amount(row)), 2)


def connect():
    """Подключение к уже запущенному терминалу."""
    if not HAS_MT5:
        return account()
    if not mt5.initialize():
        raise RuntimeError(f"терминал MT5 недоступен: {mt5.last_error()}")
    return mt5.account_info()


def currency() -> str:
    info = account()
    return info.currency if info else ""


def account():
    if not HAS_MT5:
        row = store.get_state(_store_db(), _login) if _login else None
        return _Account(row) if row else None
    return mt5.account_info()


def clock(ts: float = None) -> datetime:
    """Часы в том же масштабе, что и метки сделок.

    Терминал считает время по серверу брокера, и в метках сделок стоит именно
    оно. Поэтому «сейчас» = UTC + смещение сервера: без этого всё, что
    случилось за последние часы, не попадало в выборку «до сейчас», и
    доходность считалась от завышенного капитала (6.72% вместо 7.79%).

    А вот метку сделки сдвигать нельзя: MT5 отдаёт её отметкой уже в шкале
    сервера. Прибавив смещение второй раз, мы показывали 09:43 вместо 06:43.
    """
    if ts is not None:
        return datetime.fromtimestamp(ts, timezone.utc).replace(tzinfo=None)
    return (datetime.now(timezone.utc) + timedelta(hours=TZ_HOURS)).replace(tzinfo=None)


def local(when: datetime) -> datetime:
    """Время события для показа человеку.

    Часы и метки сделок уже идут по Москве, так что переводить нечего —
    функция осталась точкой правки, если сервер брокера сменит пояс.
    """
    return when


def _position_side(deal) -> str:
    """Направление позиции: BUY или SELL.

    Входная сделка идёт в ту же сторону, что и позиция — берём её тип как есть.
    Закрывающая противоположна направлению позиции, поэтому её тип переворачиваем.
    Раньше переворачивались обе, и вход на графике подписывался обратной стороной.
    """
    bought = deal.type == mt5.DEAL_TYPE_BUY
    if deal.entry == mt5.DEAL_ENTRY_IN:
        return "BUY" if bought else "SELL"
    return "SELL" if bought else "BUY"


def _convert(deal) -> dict:
    net = deal.profit + deal.swap + deal.commission + getattr(deal, "fee", 0.0)
    is_balance = deal.type in BALANCE_TYPES
    return {
        "ticket": deal.ticket,
        # по нему находим, когда позиция была открыта: у входа и выхода он общий
        "position": getattr(deal, "position_id", 0),
        "time": clock(deal.time),
        "symbol": deal.symbol,
        "side": "" if is_balance else _position_side(deal),
        "volume": deal.volume,
        "price": deal.price,
        "profit": deal.profit,
        "swap": deal.swap,
        "commission": deal.commission,
        "net": net,
        "is_balance": is_balance,
        "is_closing": (not is_balance) and deal.entry in CLOSING,
        "is_opening": (not is_balance) and deal.entry == mt5.DEAL_ENTRY_IN,
        "comment": deal.comment,
    }


def fetch(since: datetime, until: datetime, all_history: bool = False) -> list[dict]:
    """Сделки за период. Границы — по времени портала (UTC).

    all_history снимает отсечку REPORT_FROM: она задаёт, с какого месяца
    показывать отчёты, но к капиталу отношения не имеет — пополнения бывают
    и старше. Считая их с отсечки, мы теряли исходный взнос: у счёта с
    депозитом до июля капитал по истории выходил −0.68 вместо 2500.
    """
    if since < REPORT_FROM and not all_history:
        # отсечка одна на все отчёты: убрать месяц только из разбивки нельзя —
        # «за всё время» продолжало бы его считать, и суммы не сошлись бы
        since = REPORT_FROM
    if not HAS_MT5:
        return store.fetch(_store_db(), _login, since, until)
    # MT5 трактует границы как время сервера, поэтому берём с запасом и режем сами
    raw = mt5.history_deals_get(since - timedelta(days=2), until + timedelta(days=2))
    if raw is None:
        raise RuntimeError(f"история недоступна: {mt5.last_error()}")
    rows = [_convert(d) for d in raw]
    return sorted((r for r in rows if since <= r["time"] <= until), key=lambda r: r["time"])


_chart_symbol: str = ""     # разрешённое имя тикера: у брокера бывает с суффиксом


def chart_symbol() -> str:
    """Имя тикера золота в этом терминале, готовое к запросу котировок.

    У Tag Markets тикеры с суффиксом (`XAUUSD.f`), у других брокеров он свой
    или отсутствует — поэтому при промахе ищем по префиксу среди доступных
    символов, а не падаем. Результат кэшируется: перебор всего списка
    символов на каждом круге опроса ни к чему.
    """
    global _chart_symbol
    if _chart_symbol:
        return _chart_symbol
    if mt5.symbol_select(CHART_SYMBOL, True):
        _chart_symbol = CHART_SYMBOL
        return _chart_symbol
    base = CHART_SYMBOL.split(".")[0]
    for info in mt5.symbols_get(f"{base}*") or ():
        if mt5.symbol_select(info.name, True):
            log.warning("тикер %s не найден, беру %s", CHART_SYMBOL, info.name)
            _chart_symbol = info.name
            return _chart_symbol
    raise RuntimeError(f"символ {CHART_SYMBOL} недоступен: {mt5.last_error()}")


def candles(since: datetime, until: datetime) -> list[dict]:
    """Свечи M15 по CHART_SYMBOL за период — для графика цены на карточке стратегии.

    Только на агенте (там открыт терминал с котировками). Символ общий для
    всех счетов, поэтому снимается независимо от того, какой счёт сейчас
    активен через use() — как и требует общий терминал (см. use()).
    """
    if not HAS_MT5:
        return []
    symbol = chart_symbol()
    # Бары берём по номеру от последнего, а не copy_rates_range по датам: метки
    # баров MT5 — время сервера брокера, записанное как UTC, а наивный datetime
    # библиотека MT5 переводит по часовому поясу компьютера. Окно «последний час»
    # уезжало на три часа назад, фильтр ниже отбрасывал всё — терминал «вернул
    # пустой список» на каждом круге, и за сутки на сервер попала одна свеча.
    # Отбираем по шкале clock(), в которой лежат и сделки, — стрелки встают
    # на свои свечи. ponytail: count с запасом на выходные, потолок 6000 баров
    count = min(6000, int((until - since).total_seconds() // 900) + 200)
    raw = mt5.copy_rates_from_pos(symbol, mt5.TIMEFRAME_M15, 0, count)
    if raw is None:
        raise RuntimeError(f"свечи недоступны: {mt5.last_error()}")
    out = []
    for c in raw:
        at = datetime.fromtimestamp(int(c["time"]), timezone.utc).replace(tzinfo=None)
        if since <= at <= until:
            out.append({"time": at.isoformat(), "open": float(c["open"]), "high": float(c["high"]),
                        "low": float(c["low"]), "close": float(c["close"])})
    return out


def since_ticket(ticket: int) -> list[dict]:
    """Сделки, появившиеся после указанного тикета — для уведомлений.

    Окно раньше было 3 дня: если терминал стоял выключенным дольше (частый
    случай — см. late_note), сделки старше окна, но новее последнего
    отправленного тикета, молча терялись. Депозит на стратегию, сделанный в
    такой момент, никогда не долетал до сервера, и капитал не менялся, хотя
    баланс в MT5 уже вырос. Фильтр по ticket > ticket и так не даёт задвоить
    старые сделки, поэтому нижнюю границу можно не резать вовсе.
    """
    if not HAS_MT5:
        return store.after_ticket(_store_db(), _login, ticket)
    raw = mt5.history_deals_get(datetime(2000, 1, 1), clock() + timedelta(days=1))
    if not raw:
        return []
    return sorted((_convert(d) for d in raw if d.ticket > ticket), key=lambda r: r["ticket"])


def last_ticket() -> int:
    if not HAS_MT5:
        return store.last_ticket(_store_db(), _login)
    raw = mt5.history_deals_get(datetime(2000, 1, 1), clock() + timedelta(days=1))
    return max((d.ticket for d in raw), default=0)


def opened_at(position: int, closed: datetime) -> datetime | None:
    """Когда была открыта позиция: ищем её входную сделку по общему номеру."""
    if not position:
        return None
    for r in fetch(closed - timedelta(days=14), closed + timedelta(minutes=1)):
        if r.get("position") == position and r["is_opening"]:
            return r["time"]
    return None




def positions() -> list[dict]:
    """Открытые сейчас позиции."""
    if not HAS_MT5:
        return []       # открытые позиции агент пока не синхронизирует
    raw = mt5.positions_get()
    if not raw:
        return []
    return [{"symbol": p.symbol,
             "side": "BUY" if p.type == mt5.POSITION_TYPE_BUY else "SELL",
             "volume": p.volume, "price": p.price_open, "current": p.price_current,
             "net": p.profit + p.swap, "time": clock(p.time)}
            for p in raw]


# ── оформление ────────────────────────────────────────────────────────────

SIGNS = {"USD": "$", "EUR": "€", "GBP": "£", "RUB": "₽", "BYN": " Br"}


def sign(cur: str) -> str:
    """Значок валюты: «2500.00$» читается быстрее, чем «2500.00 USD»."""
    return SIGNS.get((cur or "").upper(), f" {cur}" if cur else "")


NBSP = " "     # узкий неразрывный пробел: не даёт числу переноситься
SPARK = "▁▂▃▄▅▆▇█"


def amount(v: float, cur: str = "", signed: bool = False, whole: bool = False) -> str:
    """Сумма с разделителями тысяч: «2 500.00 $» читается быстрее, чем «2500.00$».

    whole=True — без копеек («2 500 $»): для капитала («на стратегии»,
    «всего»), который и так сам по себе крупная округлая величина, а центы
    на нём — это просто шум курса/округления брокера, не то, что человек
    вообще намерен отслеживать до копейки (в отличие от профита и
    результата сделок, которые остаются с копейками везде).
    """
    if whole:
        s = f"{v:+,.0f}" if signed else f"{v:,.0f}"
    else:
        s = f"{v:+,.2f}" if signed else f"{v:,.2f}"
    s = s.replace(",", NBSP)
    return s + (NBSP + sign(cur).strip() if cur else "")


def spark(values: list[float]) -> str:
    """Мини-график одной строкой: форма периода видна раньше, чем прочитаны цифры."""
    if len(values) < 2:
        return ""
    lo, hi = min(values), max(values)
    if hi - lo < 1e-9:
        return SPARK[3] * len(values)
    step = (len(SPARK) - 1) / (hi - lo)
    return "".join(SPARK[round((v - lo) * step)] for v in values)


def money(v: float) -> str:
    return f"{v:+.2f}"


def pct(v: float, signed: bool = True) -> str:
    """Процент как в канале стратегии: до трёх знаков, лишние нули убраны.

    У них 0.951%, но 3.73% и 86.6% — то есть три знака после запятой с
    отброшенными нулями. Так наши цифры сравнимы с их отчётами один в один.
    """
    if v is None:
        return "—"
    s = f"{v:+.3f}" if signed else f"{v:.3f}"
    return s.rstrip("0").rstrip(".") + "%"


def plural(n: int, one: str, few: str, many: str) -> str:
    """Слово в нужной форме после числа: 1 сделка, 3 сделки, 11 и 25 сделок.

    Упрощённое «n < 5» давало «21 сделок» и «0 сделки».
    """
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return one
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        return few
    return many


def vol(v: float) -> str:
    """Объём: у копи-трейдинга лоты бывают микроскопические."""
    return f"{v:.2f}" if v >= 0.01 else f"{v:.4f}"


def short(symbol: str, width: int = 9) -> str:
    """Тикер для сообщения: обрезанный и экранированный — «S&P500» без
    экранирования Telegram отвергал как битую HTML-сущность."""
    return html.escape((symbol or "")[:width])


FIG = " "      # пробел шириной цифры


def col(value: str, width: int) -> str:
    """Дополнить число слева до общей ширины — для колонок внутри цитаты.

    В цитате шрифт обычный, а не моноширинный, но цифры почти во всех шрифтах
    одной ширины. Поэтому числа выравниваются, если добивать их «цифровым»
    пробелом U+2007, а переменный текст (день недели, символ) держать в конце
    строки, где его ширина уже ни на что не влияет.
    """
    return FIG * max(0, width - len(value)) + value


def widest(values) -> int:
    return max((len(v) for v in values), default=0)


def quote(lines: list[str], fold_over: int = 10) -> str:
    """Список строк цитатой; длинный — сворачиваемой.

    Цитата вместо <pre>: моноширинный шрифт Telegram на телефоне не содержит
    кириллицу и подставляет обычную, отчего колонки, набитые пробелами,
    разъезжаются. В цитате выравнивания нет вовсе — значения разделяем «·»,
    и строка читается одинаково на любом экране.
    """
    body = "\n".join(lines)
    tag = "blockquote expandable" if len(lines) > fold_over else "blockquote"
    return f"<{tag}>{body}</blockquote>"


def bar(value: float, scale: float, width: int = 8) -> str:
    """Полоса пропорционально максимуму периода."""
    if not scale:
        return ""
    n = max(1, round(abs(value) / scale * width))
    return ("█" if value >= 0 else "░") * min(n, width)


def summary(rows: list[dict]) -> dict:
    closed = [r for r in rows if r["is_closing"]]
    balance = [r for r in rows if r["is_balance"]]
    costs = [r for r in balance if not is_transfer(r) and not is_perf_fee(r)]
    transfers = [r for r in balance if is_transfer(r)]        # пополнения и выводы
    wins = [r for r in closed if r["net"] > 0]
    losses = [r for r in closed if r["net"] < 0]
    trading = sum(r["net"] for r in closed)
    platform = sum(r["net"] for r in costs)
    return {
        "count": len(closed),
        "net": trading,
        "platform": platform,
        "total": trading + platform,       # итог в кармане инвестора
        "transfers": sum(r["net"] for r in transfers),     # как лежит на счёте
        # в реальных деньгах: капитал усилен плечом, а прибыль лежит 1:1 —
        # складывать их напрямую нельзя, вышло бы -196.10 вместо -180.46
        "moves": sum(own_amount(r) for r in transfers),
        # пополнения и выводы порознь: одна итоговая цифра прячет, что денег и
        # заводили, и снимали — а это разные события
        "put_in": sum(own_amount(r) for r in transfers if r["net"] > 0),
        "took_out": sum(own_amount(r) for r in transfers if r["net"] < 0),
        "gross_profit": sum(r["net"] for r in wins),
        "gross_loss": sum(r["net"] for r in losses),
        "wins": len(wins),
        "losses": len(losses),
        "best": max((r["net"] for r in closed), default=0.0),
        "worst": min((r["net"] for r in closed), default=0.0),
        "volume": sum(r["volume"] for r in closed),
        "fees": sum(r["swap"] + r["commission"] for r in closed),
    }


def winrate_bar(wins: int, total: int, width: int = 10) -> str:
    if not total:
        return ""
    filled = round(wins / total * width)
    return "▰" * filled + "▱" * (width - filled)


def fmt_report(title: str, rows: list[dict], cur: str, subtitle: str = "",
               since: datetime = None, with_deals: bool = False,
               until: datetime = None, *, returns: TradeReturns = None) -> str:
    """Сводка за период: итог, статистика, разбивка по дням и символам."""
    s = summary(rows)
    head = f"<b>{title}</b>"
    if subtitle:
        head += f"  <i>{subtitle}</i>"

    if not s["count"] and not s["transfers"] and not s["platform"]:
        # за один выходной день пустой отчёт — не повод искать поломку;
        # для периода в несколько дней пометка не нужна, поэтому нужен until
        if since and until and is_weekend(since) and since.date() == until.date():
            return f"{head}\n{THIN}\n\n{WEEKEND}"
        return f"{head}\n{THIN}\n\nЗа этот период сделок не было."

    # отчёт за всё время должен включать и свёрнутые месяцы: их сделок в базе
    # уже нет, есть только суммы
    old = archived_before_now() if (since and since <= REPORT_FROM) else (0.0, 0, 0, 0)
    old_gross, old_count, old_wins, old_losses = old
    gross = mine(s["total"] + old_gross)
    net = net_of_fee(gross)     # чистыми — то, что можно вывести или реинвестировать
    mark = "▲" if net > 0 else ("▼" if net < 0 else "•")
    cap = capital()             # баланс стратегии (профит лежит отдельно)

    # Процент — доходность каждой сделки к капиталу на её момент, перемноженные.
    # Простое «профит ÷ капитал» врёт при пополнениях: прибыль заработана на
    # прежнем, меньшем капитале. По капиталу на начало дня тоже неточно —
    # деньги заводят и в середине дня: счёт показывал 7.599% там, где соседние
    # с той же стратегией давали 7.12%. По моменту сделки все сходятся.
    if returns is None:
        flows = fetch(since, clock() + timedelta(days=1)) if since else rows
        returns = TradeReturns(rows, flows, cap, cur=cur)
    by_day: dict = {}
    for r in rows:
        if r["is_closing"]:
            by_day.setdefault(r["time"].date(), []).append(r)

    weighed = any(r["is_closing"] for r in rows)
    if old_count:
        # период захватывает свёрнутые месяцы: их сделок в базе нет, и процент
        # по одним живым строкам показывал бы только текущий месяц — вдвое
        # меньше денег, что стоят рядом
        grew = growth_all()
    elif weighed:
        grew = returns.period(rows)
    else:
        grew = net / cap * 100 if cap >= MIN_RELIABLE_TRADE_CAPITAL else None
    roi = f"  <i>{pct(grew)}</i>" if grew is not None else ""

    # главная строка — крупно результат, под ней мини-график формы периода
    out = [head, THIN, f"{mark} <b>{amount(net, cur, signed=True)}</b>{roi}"]
    shape = spark([net_of_fee(mine(sum(r["net"] for r in by_day[d]))) for d in sorted(by_day)])
    if shape:
        out.append(f"<code>{shape}</code>  <i>по дням</i>")
    if gross != net:
        out.append(f"<i>заработано: {amount(gross, cur, signed=True)} · "
                   f"удержано: {amount(abs(gross - net), cur)} "
                   f"({BROKER_FEE * 100:.0f}%)</i>")
    if s["platform"]:
        out.append(f"<i>плата платформы: {amount(mine(s['platform']), cur, signed=True)}</i>")

    count = s["count"] + old_count
    if count:
        # свёртка месяца сохраняет плюсовые и минусовые сделки, поэтому доля
        # верна и для периодов, чьи сделки уже удалены из базы
        wins, losses = s["wins"] + old_wins, s["losses"] + old_losses
        rate = wins / count * 100
        word = plural(count, "сделка", "сделки", "сделок")
        out.append(f"📈 <b>{count}</b> {word}: {wins} в плюс, {losses} в минус "
                   f"<i>({rate:.0f}%)</i>")
    if s["put_in"] or s["took_out"]:
        moves = []
        if s["put_in"]:
            moves.append(f"завёл <b>{amount(s['put_in'], cur)}</b>")
        if s["took_out"]:
            moves.append(f"вывел <b>{amount(abs(s['took_out']), cur)}</b>")
        out.append("💵 " + " · ".join(moves))

    # по дням — только чистый профит и число сделок, без путающего баланса
    if len(by_day) > 1:
        days = sorted(by_day)[-31:]
        totals = {d: net_of_fee(mine(sum(r["net"] for r in by_day[d]))) for d in days}
        gains = {d: returns.period(by_day[d]) for d in days}
        vals = {d: money(totals[d]) for d in days}
        pcts = {d: pct(gains[d]) for d in days}
        wv, wp = widest(vals.values()), widest(pcts.values())
        lines = []
        week = None
        for d in days:
            if week is not None and d.isocalendar().week != week:
                lines.append("")        # пустая строка между неделями
            week = d.isocalendar().week
            share = f" · <i>{col(pcts[d], wp)}</i>" if gains[d] is not None else ""
            lines.append(f"{d:%d.%m} · <b>{col(vals[d], wv)}</b>{share} · "
                         f"{len(by_day[d])} сд · <i>{WEEKDAYS[d.weekday()]}</i>")
        out += ["", "📅 <b>По дням</b> <i>(МСК)</i>", quote(lines)]

        # Недели отдельным блоком: в месячном отчёте тридцать строк по дням
        # не складываются в голове, а по неделям картина видна сразу.
        weeks: dict = {}
        for d in days:
            key = d.isocalendar()[:2]       # год и номер недели
            w = weeks.setdefault(key, {"from": d, "to": d, "money": 0.0,
                                       "rows": [], "trades": 0})
            w["to"] = d
            w["money"] += totals[d]
            w["rows"].extend(by_day[d])
            w["trades"] += len(by_day[d])
        if len(weeks) > 1:
            wm = widest([money(w["money"]) for w in weeks.values()])
            week_pcts = [pct(returns.period(w["rows"])) for w in weeks.values()]
            wp2 = widest(week_pcts)
            wl = [f"{w['from']:%d.%m}–{w['to']:%d.%m} · <b>{col(money(w['money']), wm)}</b>"
                  f" · <i>{col(gain, wp2)}</i> · {w['trades']} сд"
                  for w, gain in zip(weeks.values(), week_pcts)]
            out += ["", "🗓 <b>По неделям</b>", quote(wl)]
    elif with_deals:
        shown = [r for r in rows if r["is_closing"]]
        vals = [net_of_fee(mine(r["net"])) for r in shown[-40:]]
        wv = widest([money(v) for v in vals])
        gains = [returns.deals.get(r.get("ticket")) for r in shown[-40:]]
        wp = widest([pct(gain) for gain in gains])
        lines = []
        for r, val, gain in zip(shown[-40:], vals, gains):
            share = f" · <i>{col(pct(gain), wp)}</i>" if gain is not None else ""
            lines.append(f"{r['time']:%H:%M} · <b>{col(money(val), wv)}</b>{share} · "
                         f"<i>{r['side']} {short(r['symbol'])}</i>")
        if lines:
            out += ["", "📊 <b>Сделки</b> <i>(МСК)</i>", quote(lines)]
        if len(shown) > 40:
            out.append(f"<i>последние 40 из {len(shown)}</i>")

    # история по месяцам — в отчёте за всё время: там её и ищут, а в отчёте
    # за неделю она только мешала бы
    if since is not None and since.year <= 2000:
        block = fmt_archive(cur)
        if block:
            out.append(block)

    # по инструментам — только если их несколько
    by_sym = {}
    for r in rows:
        if r["is_closing"]:
            agg = by_sym.setdefault(r["symbol"], [0.0, 0])
            agg[0] += r["net"]
            agg[1] += 1
    if len(by_sym) > 1:
        top = sorted(by_sym.items(), key=lambda kv: -abs(kv[1][0]))[:8]
        wv = widest([money(net_of_fee(mine(net))) for _, (net, _) in top])
        lines = [f"<b>{col(money(net_of_fee(mine(net))), wv)}</b> · {cnt} сд · "
                 f"<i>{short(sym, 10)}</i>" for sym, (net, cnt) in top]
        out += ["", "💱 <b>По инструментам</b>", quote(lines)]

    return "\n".join(out)


MONTHS = {1: "Январь", 2: "Февраль", 3: "Март", 4: "Апрель", 5: "Май", 6: "Июнь",
          7: "Июль", 8: "Август", 9: "Сентябрь", 10: "Октябрь", 11: "Ноябрь",
          12: "Декабрь"}

WEEKDAYS = ("понедельник", "вторник", "среда", "четверг", "пятница",
            "суббота", "воскресенье")
# рынок закрыт в выходные, поэтому пустой отчёт за субботу и воскресенье —
# это норма, а не пропавшие сделки
WEEKEND = "🌴 <i>выходной, сделок нема</i>"


def is_weekend(d) -> bool:
    return d.weekday() >= 5


def with_weekday(d) -> str:
    """Дата с днём недели: «15.08.2026, сб»."""
    return f"{d:%d.%m.%Y}, {WEEKDAYS[d.weekday()]}"


def workdays(year: int, month: int, until=None) -> int:
    """Будние дни месяца; для текущего — сколько их уже прошло.

    Биржевые праздники не учитываем: календаря выходных у брокера нет, а
    расхождение в день-два картину не меняет — это мера «сколько было
    возможностей торговать», а не точный табель.
    """
    import calendar
    last = calendar.monthrange(year, month)[1]
    if until and (until.year, until.month) == (year, month):
        last = min(last, until.day)
    return sum(1 for day in range(1, last + 1)
               if date(year, month, day).weekday() < 5)


def archive(since: datetime = None, until: datetime = None) -> list[dict]:
    """Итоги свёрнутых месяцев: детали удалены, суммы остались."""
    if HAS_MT5 or not _login:       # у терминала история своя, архив не нужен
        return []
    return store.months(_store_db(), _login,
                        since.isoformat() if since else None,
                        until.isoformat() if until else None)


def monthly(limit: int = 12) -> list[dict]:
    """Итоги по месяцам: свёрнутый архив плюс месяцы, ещё лежащие в сделках.

    Один архив показывать мало: пока месяц не свёрнут (а сворачивается он в
    начале следующего), история выглядела бы пустой. Поэтому недостающие
    месяцы считаем прямо по сделкам — теми же правилами, что и в rollup.
    """
    floor = REPORT_FROM.strftime("%Y-%m")
    out = {m["month"]: dict(m) for m in archive() if m["month"] >= floor}
    for r in fetch(datetime(2000, 1, 1), clock() + timedelta(days=1)):
        key = f"{r['time']:%Y-%m}"
        if key in out and not out[key].get("_live"):
            continue            # месяц уже свёрнут — детали не задваиваем
        m = out.setdefault(key, {"month": key, "trades": 0, "gross": 0.0,
                                 "platform": 0.0, "deposits": 0.0, "wins": 0,
                                 "losses": 0, "_live": True})
        if r["is_closing"]:
            net = r["net"] or 0.0
            m["trades"] += 1
            m["gross"] += net
            if net > 0:
                m["wins"] += 1
            elif net < 0:
                m["losses"] += 1
        elif r["is_balance"]:
            if is_transfer(r):
                if (r["net"] or 0.0) > 0:
                    m["deposits"] += r["net"]
            elif not is_perf_fee(r):    # доля брокера уже снята net_of_fee
                m["platform"] += r["net"] or 0.0
    return [out[k] for k in sorted(out)][-limit:]


def growth_all() -> float | None:
    """Доходность за всю показываемую историю, %.

    Месяцы перемножаются: у свёрнутых берём сохранённый при свёртке процент,
    живые считаем по сделкам. Складывать профит и делить на нынешний капитал
    нельзя — счёт, куда завели денег, показывал +2.6% вместо +25%.
    """
    # месяцы перемножаются: между ними прибыль выводится и реинвестируется,
    # так что новый месяц стартует с уже изменившегося капитала
    live = fetch(REPORT_FROM, clock() + timedelta(days=1))
    return TradeReturns(live).period(live, [m for m in monthly(limit=1000) if not m.get("_live")])


def archived_before_now() -> tuple[float, int, int, int]:
    """Валовый итог, число сделок, прибыльных и убыточных — по месяцам, свёрнутым в архив.

    Свёртка удаляет сами сделки, оставляя только месячные суммы. Поэтому итог
    «за всё время», посчитанный по одним сделкам, терял всю прошлую историю —
    архив нужно прибавлять отдельно.
    """
    gross = 0.0
    count = wins = losses = 0
    for m in monthly(limit=1000):
        if m.get("_live"):          # этот месяц ещё лежит сделками, он уже учтён
            continue
        gross += (m["gross"] or 0.0) + (m["platform"] or 0.0)
        count += m["trades"] or 0
        wins += m.get("wins") or 0
        losses += m.get("losses") or 0
    return gross, count, wins, losses


def fmt_archive(cur: str, since: datetime = None, until: datetime = None) -> str:
    """История по месяцам: чистый профит, процент и сколько сделок."""
    rows = monthly()
    if not rows:
        return ""

    # процент месяца — та же мера, что в Mini App (period_growth): к капиталу
    # на момент каждой сделки, у свёрнутого — сохранённый при свёртке. Делить на
    # сегодняшний capital() нельзя: после пополнений и выводов цифры расходятся
    cap = capital()
    now = clock().strftime("%Y-%m")
    all_rows = fetch(REPORT_FROM, clock() + timedelta(days=1))
    returns = TradeReturns(all_rows, current=cap, cur=cur)
    nets = [net_of_fee(mine((m["gross"] or 0) + (m["platform"] or 0))) for m in rows]
    pcts = []
    for m in rows:
        live = ([r for r in all_rows if f"{r['time']:%Y-%m}" == m["month"]]
                if m.get("_live") else [])
        pcts.append(returns.period(live, () if m.get("_live") else (m,)))
    wv = widest([f"{v:+.2f}" for v in nets])
    wp = widest([pct(v) for v in pcts])
    lines = []
    today = clock().date()
    for m, net, growth in zip(rows, nets, pcts):
        share = f" · <i>{col(pct(growth), wp)}</i>"
        name = MONTHS.get(int(m["month"][5:7]), m["month"])
        year = f" {m['month'][:4]}" if m["month"][:4] != now[:4] else ""
        mark = " <i>(идёт)</i>" if m["month"] == now else ""
        # будние дни — мера, с чем сравнивать число сделок: 15 сделок за 10 дней
        # и за 21 день это разная активность
        work = workdays(int(m["month"][:4]), int(m["month"][5:7]), today)
        lines.append(f"<b>{col(f'{net:+.2f}', wv)}</b>{share} · "
                      f"{m['trades'] or 0} сд за {work} дн · <i>{name}{year}</i>{mark}")

    return ("\n📦 <b>По месяцам</b>  <i>чистыми, % к балансу, сделок за будние дни</i>\n"
            + quote(lines))


def fmt_money_moves(cur: str, limit: int = 60) -> str:
    """История движения денег по счёту: пополнения, реинвесты и выводы.

    Сделки тут не нужны — они в отчётах. Здесь только перемещения: откуда
    пришли деньги и куда ушли, помесячно, чтобы картина складывалась сразу.
    """
    rows = [r for r in fetch(REPORT_FROM, clock() + timedelta(days=1))
            if r["is_balance"] and is_transfer(r)]
    if not rows:
        return f"💵 <b>Движение денег</b>\n{THIN}\n<i>Пополнений и выводов не было.</i>"

    by_month: dict = {}
    for r in rows[-limit:]:
        by_month.setdefault(f"{r['time']:%Y-%m}", []).append(r)

    out = ["💵 <b>Движение денег</b>", THIN]
    for key in sorted(by_month, reverse=True):
        moves = sorted(by_month[key], key=lambda r: r["time"], reverse=True)
        put_in = sum(own_amount(r) for r in moves if r["net"] > 0)
        took = sum(own_amount(r) for r in moves if r["net"] < 0)
        name = MONTHS.get(int(key[5:7]), key)

        lines = []
        for r in moves:
            own = own_amount(r)
            note = (r["comment"] or "").lower()
            # называем операцию так, как она есть на самом деле: откуда деньги
            # пришли и куда ушли — иначе «пополнение» и «реинвест» неразличимы
            if is_profit_side(r):
                icon, what = (("➡️", "вывод профита на баланс Tag Markets") if own < 0
                              else ("⬅️", "профит вернулся на стратегию"))
            elif own < 0:
                icon, what = "➡️", "вывод капитала на баланс Tag Markets"
            elif "upgrade" in note:
                icon, what = "🔄", "реинвест с профита в стратегию"
            else:
                icon, what = "⬅️", "депозит на стратегию"
            lines.append(f"{r['time']:%d.%m %H:%M} · {icon} <b>{amount(own, cur, signed=True)}</b>"
                         f"\n<i>{what}</i>")
        head = []
        if put_in:
            head.append(f"завёл {amount(put_in, cur)}")
        if took:
            head.append(f"вывел {amount(abs(took), cur)}")
        summary_line = f" <i>({' · '.join(head)})</i>" if head else ""
        out.append(f"\n<b>{name}</b>{summary_line}")
        out.append(quote(lines))
    return "\n".join(out)


def fmt_head(cur: str) -> str:
    """Шапка счёта: баланс стратегии и весь заработок с процентом — одной строкой."""
    cap = capital()
    # к сделкам в базе прибавляем свёрнутые месяцы, иначе история обрывается
    # на текущем месяце
    gross = summary(fetch(datetime(2000, 1, 1), clock()))["total"] + archived_before_now()[0]
    earned = net_of_fee(mine(gross))
    grew = growth_all()
    # процент к балансу стратегии — единая мера во всём боте (дни, месяцы,
    # сделки). От заведённых денег считать нельзя: пополнение усилено плечом,
    # и месяц с одним взносом давал сотни процентов
    roi = f" ({pct(grew)})" if grew is not None else ""
    return (f"💎 <b>{amount(cap, cur, whole=True)}</b>\n"
            f"◆ всего <b>{amount(earned, cur, signed=True)}</b>{roi}")


def fmt_deals(title: str, rows: list[dict], cur: str, limit: int = 50) -> str:
    """Подробный список сделок."""
    shown = [r for r in rows if r["is_closing"] or r["is_balance"]]
    if not shown:
        return f"<b>📋 {title}</b>\n{THIN}\n\nСделок не было."

    lines = []
    for r in shown[-limit:]:
        if r["is_balance"]:
            lines.append(f"{r['time']:%d.%m %H:%M} · 💵 баланс · "
                         f"<b>{money(mine(r['net']))}</b>")
        else:
            lines.append(f"{r['time']:%d.%m %H:%M} · {r['side']} {short(r['symbol'])} "
                         f"{vol(r['volume'])} · <b>{money(mine(r['net']))}</b>")

    total = net_of_fee(mine(sum(r["net"] for r in shown if r["is_closing"])))
    out = [f"<b>📋 {title}</b>", THIN, quote(lines)]
    if len(shown) > limit:
        out.append(f"<i>показаны последние {limit} из {len(shown)}</i>")
    out.append(f"<b>Итого: {money(total)}{sign(cur)}</b>")
    if SHARE != 1:
        out.append("<i>суммы — ваша доля результата</i>")
    return "\n".join(out)


def fmt_status(cur: str) -> str:
    """Текущее состояние счёта и открытых позиций."""
    a = account()
    if not a:
        return "⚠️ Счёт недоступен."
    pos = positions()
    floating = mine(sum(p["net"] for p in pos))

    cap = capital()
    # та же мера, что в шапке отчёта (fmt_head): со свёрнутыми месяцами и
    # процентом по капиталу на момент каждой сделки. Раньше здесь были одни
    # живые сделки текущего месяца и «профит ÷ капитал» — /status спорил
    # с отчётом «за всё время» по тому же счёту
    gross = summary(fetch(datetime(2000, 1, 1), clock()))["total"] + archived_before_now()[0]
    earned = net_of_fee(mine(gross))
    grew = growth_all()
    roi = f" ({pct(grew)})" if grew is not None else ""

    out = [f"💼 <b>Счёт {a.login}</b>", THIN,
           f"На стратегии <b>{cap:.2f}{sign(cur)}</b>",
           f"Заработано <b>{earned:+.2f}{sign(cur)}</b>{roi}"]

    if pos:     # открытые позиции — тоже в моих деньгах
        lines = [f"{p['side']} {short(p['symbol'])} · <b>{money(mine(p['net']))}</b>" for p in pos]
        out += ["", f"📌 <b>Открыто позиций: {len(pos)}</b>", quote(lines),
                f"Плавающий результат <b>{money(floating)}{sign(cur)}</b>"]
    else:
        out.append("📌 Открытых позиций нет")
    return "\n".join(out)


def ordinal_today(row: dict) -> tuple[int, int]:
    """(какая это по счёту сделка за день, сколько всего закрытых за день)."""
    day = row["time"].date()
    try:
        closed = [r for r in fetch(datetime.combine(day, dtime.min),
                                   datetime.combine(day, dtime.max)) if r["is_closing"]]
    except Exception:
        return 1, 1     # история недоступна — не мешаем уведомлению
    total = len(closed)
    nth = sum(1 for r in closed if r["ticket"] <= row["ticket"])
    return max(nth, 1), max(total, 1)


def _nth_word(n: int) -> str:
    words = {1: "Первая", 2: "Вторая", 3: "Третья", 4: "Четвёртая", 5: "Пятая",
             6: "Шестая", 7: "Седьмая", 8: "Восьмая", 9: "Девятая", 10: "Десятая"}
    return words.get(n, f"{n}-я")


def late_note(row: dict) -> str:
    """Пометка, если событие догнало нас с опозданием.

    Пока ноутбук выключен, сделки не отслеживаются, а после включения приходят
    пачкой. Время в уведомлении — самой операции, но без оговорки старое
    событие читается как только что случившееся.
    """
    behind = (clock() - row["time"]).total_seconds() / 60
    if behind < 30:
        return ""
    if behind < 600:
        return f"<i>пришло с опозданием на {behind / 60:.0f} ч</i>"
    return f"<i>событие от {row['time']:%d.%m}, пришло с опозданием</i>"


WEEKDAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")


def dow(moment) -> str:
    """День недели для уведомлений: «пн», «вт» …"""
    return WEEKDAYS[moment.weekday()]


EVENT_TITLES = {"trades": "Сделка", "deposits": "Пополнение", "withdrawals": "Вывод"}


def event_label(row: dict, pair: dict = None) -> str:
    """Короткое название события для ленты: что именно произошло, а не общий тип."""
    if not row["is_balance"]:
        return "Сделка в плюс" if net_of_fee(mine(row["net"])) >= 0 else "Сделка в минус"
    comment = (row.get("comment") or "").lower()
    if is_profit_side(row) and is_transfer(row):
        return "Реинвест профита" if "adjust" in comment else "Вывод профита"
    if is_transfer(row):
        if own_amount(row) < 0:
            return "Вывод капитала"
        return "Реинвест профита" if "upgrade" in comment else "Пополнение стратегии"
    return "Плата платформы"


def feed_body(body: str) -> str:
    """Текст для ленты Mini App: без даты (лента показывает время сама), без
    заголовка (он уже в названии события) и разделителя — суть в 2–5 строках."""
    plain = html.unescape(re.sub(r"<[^>]+>", "", body))
    lines = [line.strip() for line in plain.split("\n")]
    lines = [line for line in lines if line and not line.startswith("🕒") and line != THIN]
    return "\n".join(lines[1:6]) if len(lines) > 1 else "\n".join(lines)


def event_kind(row: dict) -> str:
    """Тип события для выключателей уведомлений: сделка, пополнение или вывод."""
    if not row["is_balance"]:
        return "trades"
    return "deposits" if row["net"] >= 0 else "withdrawals"


def fmt_account_event(acc: dict, row: dict, cur: str, day_net: float = None,
                      day_count: int = None, total_net: float = None,
                      pair: dict = None) -> tuple[str, str, str]:
    """Уведомление о событии счёта: (текст для Telegram, заголовок и текст для
    ленты Mini App). Пустой текст — писать не о чем.

    Шапка как в карточке счёта: сверху стратегия, ниже владелец и номер.
    Общая для бота и для вебхука: если о переводе первым узнал вебхук, а
    строка MT5 уже есть в базе, сообщение выглядит ровно так же, как из бота.
    """
    if row["is_closing"] and not row["is_balance"] and not row["is_opening"]:
        body, label = _trade_notification(row, cur, day_net, day_count, acc)
    else:
        body = fmt_notification(row, cur, day_net, day_count, total_net, pair=pair)
        label = event_label(row, pair) if body else ""
    if not body:
        return "", "", ""
    title = acc.get("strategy") or acc["name"]
    who = acc.get("holder") or acc.get("cabinet") or ""
    sub = " · ".join(x for x in (html.escape(who), f"<code>{acc['login']}</code>") if x)
    tag = f"🏷 <b>{html.escape(title)}</b>" + (f"\n<i>{sub}</i>" if sub else "")
    return (f"{tag}\n{THIN}\n{body}", f"{title} · {label}", feed_body(body))


def balance_line(around: dict, cur: str) -> str:
    """Баланс счёта до и после операции: капитал вместе с невыведенным результатом сделок."""
    if abs(around["became"] - around["was"]) < 0.01:
        return f"💰 Баланс счёта: <b>{amount(around['became'], cur)}</b>"
    return (f"💰 Баланс счёта: {amount(around['was'], cur)} → "
            f"<b>{amount(around['became'], cur)}</b>")


def fmt_notification(row: dict, cur: str, day_net: float = None, day_count: int = None,
                     total_net: float = None, pair: dict = None) -> str:
    """Уведомление о событии на счёте. Про открытие позиций не пишем.

    pair — парная строка реинвеста (Adjust + Upgrade приходят вместе, одним
    моментом): если она передана, обе половины складываются в одно
    сообщение вместо двух подряд «профит списан» / «капитал добавлен» про
    одни и те же деньги — раньше это выглядело как дублирующее уведомление.
    """
    when = f"{dow(row['time'])}, {row['time']:%d.%m.%Y  %H:%M:%S}"

    if row["is_balance"]:
        own = own_amount(row)           # реальные деньги: капитал ÷плечо, прибыль ×1
        is_profit = is_profit_side(row)
        # Adjust — это списание из профита в пару к Upgrade: те же деньги через
        # секунду вернутся капиталом. Называть это «выводом» неверно
        moved_in = "adjust" in (row["comment"] or "").lower()
        # комментарий пишет брокер: «<» или «&» в нём ломали разметку, и
        # Telegram отвергал всё уведомление
        note = f"<i>{html.escape(row['comment'])}</i>" if row["comment"] else ""

        if is_profit and is_transfer(row) and moved_in and pair is not None:
            # обе половины сразу: профит списан и в тот же момент добавлен
            # в капитал — раньше это были два отдельных, спорящих сообщения
            around = strategy_around(pair)
            # деньги никуда не уходят: профит стал капиталом — сумма без знака «минус»
            out = [f"🕒 <b>{when}</b>", "♻️ <b>Реинвест профита</b>", THIN,
                   f"<b>{amount(abs(own), cur)}</b>",
                   "🔁 Профит добавлен в капитал и дальше работает вместе с ним"]
            out.append(f"💰 Баланс счёта: <b>{amount(around['became'], cur)}</b> <i>(не изменился)</i>")
            return "\n".join(out)

        if is_profit and is_transfer(row):
            # профит лежит отдельно от капитала, поэтому капитал не меняется
            head = ("♻️ <b>Реинвест профита · шаг 1 из 2</b>" if moved_in
                    else "💸 <b>Вывод профита</b>")
            where = ("⬇️ Списано из профита — через мгновение уйдёт в капитал" if moved_in
                     else "➡️ Профит списан со стратегии на баланс Tag Markets — это уже ваши деньги, заработано полностью")
            out = [f"🕒 <b>{when}</b>", head, THIN,
                   f"<b>{money(own)}{sign(cur)}</b>", where]
            if note:
                out.append(note)
            out.append(balance_line(strategy_around(row), cur))
            return "\n".join(out)

        if is_transfer(row):
            # изменение капитала: пополнение/реинвест (+) или вывод капитала (−).
            # Upgrade без парного Adjust рядом (пара разъехалась между кругами
            # опроса — Adjust уже отправлен отдельно, или наоборот) — это тоже
            # реинвест, просто его вторая половина; отмечаем явно, а не как
            # обычное пополнение, иначе два сообщения выглядят как спорящие
            is_upgrade = "upgrade" in (row["comment"] or "").lower()
            out_of = own < 0
            head = ("📤 <b>Вывод капитала со стратегии</b>" if out_of
                    else "♻️ <b>Реинвест профита · шаг 2 из 2</b>" if is_upgrade
                    else "📥 <b>Пополнение стратегии</b>")
            where = ("➡️ Ушло на баланс Tag Markets — оттуда можно вывести на карту или вернуть в стратегию"
                     if out_of
                     else "⬅️ Добавлено в капитал (профит списан предыдущим сообщением)"
                     if is_upgrade else "⬅️ Заведено на стратегию — капитал вырос")
            out = [f"🕒 <b>{when}</b>", head, THIN, f"<b>{money(own)}{sign(cur)}</b>", where]
            if note:
                out.append(note)
            out.append(balance_line(strategy_around(row), cur))
            return "\n".join(out)

        # плата платформы — просто издержка
        out = [f"🕒 <b>{when}</b>", "🧾 <b>Плата платформы</b>", THIN,
               f"<b>{money(own)}{sign(cur)}</b>"]
        if note:
            out.append(note)
        return "\n".join(out)

    if row["is_opening"]:
        return ""       # про открытие не пишем: интересен результат, а он при закрытии

    body, _ = _trade_notification(row, cur, day_net, day_count)
    return body


def _trade_notification(row: dict, cur: str, day_net: float, day_count: int,
                        acc: dict = None) -> tuple[str, str]:
    gross = mine(row["net"])          # результат сделки до комиссии брокера
    profit = net_of_fee(gross)        # чистыми — профит именно этой сделки
    cap = capital()                   # баланс стратегии сейчас (профит лежит отдельно)
    # процент — к капиталу НА МОМЕНТ сделки, не к сегодняшнему: уведомления
    # доставляются не мгновенно (late_note — отдельный случай, но и обычная
    # пауза между сделкой и опросом бывает), и если между ними счёт успел
    # вырасти депозитом, процент к текущему капиталу занижен — тот же счёт,
    # что и соседние по стратегии, показывал бы другое число на ту же сделку
    try:
        flows = fetch(datetime(2000, 1, 1), clock() + timedelta(days=1))
        cap_then = capital_at(row["time"], flows, cap)
    except Exception as e:
        # история недоступна (терминал занят/переподключается) — не падаем,
        # но это откат ровно к той просадке процента, ради которой и
        # придумали capital_at, так что тихо мимо лога она проходить не должна
        log.warning("капитал на момент сделки не посчитан, беру текущий: %s", e)
        flows = []
        cap_then = cap
    around = strategy_around(row)
    deal_pct = profit / cap_then * 100 if cap_then >= MIN_RELIABLE_TRADE_CAPITAL else None
    day_gain = deal_pct
    if acc is not None:
        day_rows = [r for r in flows if r["is_closing"] and r["time"].date() == row["time"].date()
                    and r["ticket"] != row["ticket"]]
        day_rows.append(row)
        returns = TradeReturns(day_rows, flows, cap, acc, cur)
        deal_pct = returns.deals.get(row["ticket"])
        day_gain = returns.period(day_rows)
    elif day_net is not None and cap_then >= MIN_RELIABLE_TRADE_CAPITAL:
        day_gain = net_of_fee(mine(day_net)) / cap_then * 100
    plus = (deal_pct if deal_pct is not None else profit) >= 0
    label = "Сделка в плюс" if plus else "Сделка в минус"

    # коротко: когда, итог, результат, за день, что накоплено и сколько на стратегии
    out = [f"🕒 <b>{dow(row['time'])}, {row['time']:%d.%m.%Y  %H:%M:%S}</b>",
           f"{'✅' if plus else '❌'} <b>{label}</b> · "
           f"{short(row['symbol'], 12).split('.')[0]} {'покупка' if str(row['side']).upper() == 'BUY' else 'продажа'}",
           f"<b>{money(profit)}{sign(cur)}</b>"
           + (f"  <i>{pct(deal_pct)}</i>" if deal_pct is not None else "")]

    # профит за все сделки дня и его процент к капиталу — показываем всегда,
    # а не только когда сделок больше одной
    day_profit = net_of_fee(mine(day_net)) if day_net is not None else profit
    n = day_count if day_count is not None else 1
    day_pct = f" · <b>{pct(day_gain)}</b>" if day_gain is not None else ""
    out.append(f"💵 За день: <b>{money(day_profit)}{sign(cur)}</b>{day_pct} "
               f"<i>({n} {plural(n, 'сделка', 'сделки', 'сделок')})</i>")

    # результат сделки сразу в балансе счёта: отдельного «накопленного профита» нет
    if around["became"] or around["was"]:
        out.append(balance_line(around, cur))
    out.append(late_note(row))
    return "\n".join(out), label
