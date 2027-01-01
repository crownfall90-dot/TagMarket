"""Финансовая математика, риск-метрики и робастная аналитика Platformer.

Чистый доменный модуль без зависимостей от SQLite, HTTP или Telegram (SRP/DIP).
Все вычисления работают через абстракцию ``MathEngine``: при наличии собранного
Rust-расширения ``platformer_core`` (PyO3) тяжёлые расчёты автоматически
ускоряются в нативном коде, а без него используется идентичная pure-Python
реализация.
"""
from __future__ import annotations

from datetime import date
import math
import random
from typing import Protocol, Sequence

TRADING_DAYS_PER_YEAR = 252
MIN_MC_DAYS = 5
MAX_MC_DAYS = 3660
MAX_MC_PATHS = 5000
MAX_MULTIPLIER = 1e12
MAD_CONSISTENCY = 0.6744897501960817  # квантиль нормального распределения Φ⁻¹(0.75)


class MathEngine(Protocol):
    """Контракт вычислительного ядра (DIP): Python fallback или Rust PyO3."""

    name: str

    def twr(self, period_returns: Sequence[float]) -> float | None: ...
    def geometric_daily_return(self, daily_returns: Sequence[float]) -> float | None: ...
    def xirr(self, days_offsets: Sequence[int], amounts: Sequence[float]) -> float | None: ...
    def monte_carlo_multipliers(
        self,
        daily_returns: Sequence[float],
        trading_days: int,
        paths: int,
        block_size: int,
        seed: int,
    ) -> dict | None: ...
    def detect_anomalies_mad(self, values: Sequence[float], threshold: float) -> list[int]: ...
    def ewma(self, values: Sequence[float], alpha: float) -> list[float]: ...
    def reconstruct_timeline(
        self,
        daily_deltas: Sequence[float],
        anchor_balance: float,
        anchor_offset: int,
        known_start: int,
        known_end: int,
    ) -> list[float | None]: ...


def _finite_returns(values: Sequence[float]) -> list[float]:
    return [float(r) for r in values if isinstance(r, (int, float)) and not isinstance(r, bool)
            and math.isfinite(r) and r > -1.0]


def _percentile(sorted_vals: Sequence[float], p: float) -> float:
    """Линейная интерполяция квантиля p ∈ [0, 1] по отсортированному массиву."""
    n = len(sorted_vals)
    if n == 1:
        return sorted_vals[0]
    pos = p * (n - 1)
    lo = int(math.floor(pos))
    hi = min(n - 1, lo + 1)
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def _safe_round(value: float | None, digits: int = 4) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    return round(value, digits)


class PythonMathEngine:
    """Эталонная pure-Python реализация финансового и статистического ядра."""

    name = "python"

    def twr(self, period_returns: Sequence[float]) -> float | None:
        clean = _finite_returns(period_returns)
        if not clean:
            return None
        log_sum = sum(math.log1p(r) for r in clean)
        if log_sum > 700:
            return None
        result = math.expm1(log_sum)
        return result if math.isfinite(result) else None

    def geometric_daily_return(self, daily_returns: Sequence[float]) -> float | None:
        clean = _finite_returns(daily_returns)
        if not clean:
            return None
        mean_log = sum(math.log1p(r) for r in clean) / len(clean)
        result = math.expm1(mean_log)
        return result if math.isfinite(result) else None

    def xirr(self, days_offsets: Sequence[int], amounts: Sequence[float]) -> float | None:
        if len(days_offsets) != len(amounts) or len(amounts) < 2:
            return None
        pairs = [(int(d), float(a)) for d, a in zip(days_offsets, amounts)
                 if isinstance(a, (int, float)) and not isinstance(a, bool) and math.isfinite(a)]
        if len(pairs) < 2:
            return None
        if not (any(a > 0 for _, a in pairs) and any(a < 0 for _, a in pairs)):
            return None
        base_day = min(d for d, _ in pairs)
        years = [((d - base_day) / 365.0, a) for d, a in pairs]

        def npv(rate: float) -> float:
            total = 0.0
            for t, cf in years:
                total += cf / ((1.0 + rate) ** t)
            return total

        def d_npv(rate: float) -> float:
            total = 0.0
            for t, cf in years:
                if t != 0.0:
                    total -= t * cf / ((1.0 + rate) ** (t + 1.0))
            return total

        # 1. Метод Ньютона—Рафсона из нескольких стартовых точек
        for guess in (0.1, 0.0, 0.5, -0.2, 1.0):
            r = guess
            for _ in range(80):
                if r <= -0.999999 or r > 1e6:
                    break
                try:
                    f = npv(r)
                    df = d_npv(r)
                except (OverflowError, ZeroDivisionError, ValueError):
                    break
                if not math.isfinite(f):
                    break
                if abs(f) < 1e-7:
                    return r if -0.9999 < r < 1e4 else None
                if not math.isfinite(df) or abs(df) < 1e-12:
                    break
                nxt = r - f / df
                if abs(nxt - r) < 1e-9:
                    return nxt if -0.9999 < nxt < 1e4 else None
                r = nxt

        # 2. Fallback: поиск смены знака и бисекция (гарантированная сходимость)
        grid = (-0.99, -0.9, -0.5, -0.2, 0.0, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 50.0, 200.0)
        prev_x, prev_f = None, None
        for x in grid:
            try:
                fx = npv(x)
            except (OverflowError, ZeroDivisionError, ValueError):
                continue
            if not math.isfinite(fx):
                continue
            if abs(fx) < 1e-7:
                return x
            if prev_f is not None and prev_f * fx < 0:
                lo, hi, f_lo = prev_x, x, prev_f
                for _ in range(100):
                    mid = 0.5 * (lo + hi)
                    f_mid = npv(mid)
                    if abs(f_mid) < 1e-7 or (hi - lo) < 1e-9:
                        return mid
                    if f_lo * f_mid <= 0:
                        hi = mid
                    else:
                        lo, f_lo = mid, f_mid
                return 0.5 * (lo + hi)
            prev_x, prev_f = x, fx
        return None

    def monte_carlo_multipliers(
        self,
        daily_returns: Sequence[float],
        trading_days: int,
        paths: int,
        block_size: int,
        seed: int,
    ) -> dict | None:
        clean = _finite_returns(daily_returns)
        if len(clean) < MIN_MC_DAYS or trading_days < 0 or trading_days > MAX_MC_DAYS:
            return None
        if trading_days == 0:
            return {"p10": 1.0, "p50": 1.0, "p90": 1.0, "mean": 1.0, "loss_probability": 0.0}

        n = len(clean)
        logs = [math.log1p(r) for r in clean]
        blk = max(1, min(block_size, n))
        num_paths = max(50, min(paths, MAX_MC_PATHS))
        rng = random.Random(seed)
        finals: list[float] = []
        losses = 0
        for _ in range(num_paths):
            acc = 0.0
            steps = 0
            while steps < trading_days:
                start = rng.randrange(n)
                take = min(blk, trading_days - steps)
                for offset in range(take):
                    acc += logs[(start + offset) % n]
                steps += take
            if acc > 27.631021115928547:  # ln(1e12)
                mult = MAX_MULTIPLIER
            elif acc < -700:
                mult = 0.0
            else:
                mult = math.exp(acc)
            if mult < 1.0:
                losses += 1
            finals.append(mult)
        finals.sort()
        return {
            "p10": _safe_round(_percentile(finals, 0.10), 6),
            "p50": _safe_round(_percentile(finals, 0.50), 6),
            "p90": _safe_round(_percentile(finals, 0.90), 6),
            "mean": _safe_round(sum(finals) / len(finals), 6),
            "loss_probability": _safe_round(losses / len(finals), 4),
        }

    def detect_anomalies_mad(self, values: Sequence[float], threshold: float) -> list[int]:
        clean = [(i, float(v)) for i, v in enumerate(values)
                 if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)]
        if len(clean) < 4 or threshold <= 0:
            return []
        nums = sorted(v for _, v in clean)
        med = _percentile(nums, 0.5)
        abs_devs = sorted(abs(v - med) for _, v in clean)
        mad = _percentile(abs_devs, 0.5)
        if mad <= 1e-12:
            return []
        out = []
        for idx, val in clean:
            mod_z = MAD_CONSISTENCY * abs(val - med) / mad
            if mod_z >= threshold:
                out.append(idx)
        return out

    def ewma(self, values: Sequence[float], alpha: float) -> list[float]:
        if not 0.0 < alpha <= 1.0:
            raise ValueError("alpha must be in (0, 1]")
        out: list[float] = []
        for raw in values:
            if not isinstance(raw, (int, float)) or isinstance(raw, bool) or not math.isfinite(raw):
                continue
            v = float(raw)
            out.append(v if not out else alpha * v + (1.0 - alpha) * out[-1])
        return out

    def reconstruct_timeline(
        self,
        daily_deltas: Sequence[float],
        anchor_balance: float,
        anchor_offset: int,
        known_start: int,
        known_end: int,
    ) -> list[float | None]:
        n = len(daily_deltas)
        if n == 0:
            return []
        if not math.isfinite(anchor_balance) or anchor_offset > n - 1:
            return [None] * n
        out: list[float | None] = [None] * n
        bal = float(anchor_balance)
        for idx in range(n - 1, -1, -1):
            if idx > anchor_offset:
                continue
            if known_start <= idx <= known_end and bal >= 0.0:
                out[idx] = round(bal, 2)
            delta = daily_deltas[idx]
            if math.isfinite(delta):
                bal -= delta
        return out


class _RustMathEngineAdapter:
    """Адаптер над скомпилированным PyO3-модулем ``platformer_core``."""

    name = "rust"

    def __init__(self, native_mod):
        self._mod = native_mod

    def twr(self, period_returns: Sequence[float]) -> float | None:
        return self._mod.twr(_finite_returns(period_returns))

    def geometric_daily_return(self, daily_returns: Sequence[float]) -> float | None:
        return self._mod.geometric_daily_return(_finite_returns(daily_returns))

    def xirr(self, days_offsets: Sequence[int], amounts: Sequence[float]) -> float | None:
        return self._mod.xirr([int(d) for d in days_offsets], [float(a) for a in amounts])

    def monte_carlo_multipliers(
        self,
        daily_returns: Sequence[float],
        trading_days: int,
        paths: int,
        block_size: int,
        seed: int,
    ) -> dict | None:
        return self._mod.monte_carlo_multipliers(
            _finite_returns(daily_returns), int(trading_days), int(paths), int(block_size), int(seed)
        )

    def detect_anomalies_mad(self, values: Sequence[float], threshold: float) -> list[int]:
        return list(self._mod.detect_anomalies_mad([float(v) for v in values], float(threshold)))

    def ewma(self, values: Sequence[float], alpha: float) -> list[float]:
        return list(self._mod.ewma([float(v) for v in values], float(alpha)))

    def reconstruct_timeline(
        self,
        daily_deltas: Sequence[float],
        anchor_balance: float,
        anchor_offset: int,
        known_start: int,
        known_end: int,
    ) -> list[float | None]:
        fn = getattr(self._mod, "reconstruct_timeline", None)
        if fn is None:
            return _PYTHON_FALLBACK.reconstruct_timeline(
                daily_deltas, anchor_balance, anchor_offset, known_start, known_end
            )
        return list(
            fn(
                [float(d) for d in daily_deltas],
                float(anchor_balance),
                int(anchor_offset),
                int(known_start),
                int(known_end),
            )
        )


_PYTHON_FALLBACK = PythonMathEngine()


def _select_engine() -> MathEngine:
    try:
        import platformer_core  # type: ignore[import-not-found]
        return _RustMathEngineAdapter(platformer_core)
    except ImportError:
        return PythonMathEngine()


ENGINE: MathEngine = _select_engine()


def twr(period_returns: Sequence[float], *, engine: MathEngine | None = None) -> float | None:
    """Time-Weighted Return: цепная доходность стратегии, очищенная от вводов/выводов."""
    return (engine or ENGINE).twr(period_returns)


def geometric_daily_return(daily_returns: Sequence[float], *, engine: MathEngine | None = None) -> float | None:
    """Среднегеометрическая дневная доходность (учитывает просадку волатильности по Йенсену)."""
    return (engine or ENGINE).geometric_daily_return(daily_returns)


def xirr(cashflows: Sequence[tuple[date, float]], *, engine: MathEngine | None = None) -> float | None:
    """Money-Weighted Return (XIRR) по датам и суммам денежных потоков."""
    if len(cashflows) < 2:
        return None
    base = min(d for d, _ in cashflows)
    offsets = [(d - base).days for d, _ in cashflows]
    amounts = [float(a) for _, a in cashflows]
    return (engine or ENGINE).xirr(offsets, amounts)


def risk_metrics(
    daily_returns: Sequence[float],
    trade_nets: Sequence[float] = (),
    *,
    engine: MathEngine | None = None,
) -> dict:
    """Набор риск- и торговых метрик для счёта или портфеля.

    - ``twr_pct``: цепная доходность (%)
    - ``geometric_daily_pct``: среднегеометрическая дневная доходность (%)
    - ``annualized_return_pct``: аннуализированная доходность (CAGR, 252 торговых дня)
    - ``sortino_ratio``: коэффициент Сортино (учитывает только downside-волатильность)
    - ``max_drawdown_pct`` и ``max_drawdown_days``: максимальная просадка и её длительность
    - ``calmar_ratio``: CAGR / |MDD|
    - ``ulcer_index``: корень из среднего квадрата глубины просадок (%)
    - ``fractional_kelly``: четверть-Келли (0.25 * f*), ограниченная [0, 1]
    - ``win_rate_pct``, ``profit_factor``, ``expectancy``, ``payoff_ratio``: статистика сделок
    """
    eng = engine or ENGINE
    clean_days = _finite_returns(daily_returns)
    clean_trades = [float(x) for x in trade_nets
                    if isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)]

    twr_val = eng.twr(clean_days)
    geom_val = eng.geometric_daily_return(clean_days)
    ann_ret = None
    if geom_val is not None:
        log_ann = TRADING_DAYS_PER_YEAR * math.log1p(geom_val)
        if -700 < log_ann < 20:
            ann_ret = math.expm1(log_ann)

    # Кривая капитала, MDD, длительность просадки и Ulcer Index
    max_dd = 0.0
    max_dd_days = 0
    ulcer = None
    sortino = None
    frac_kelly = None

    if clean_days:
        equity = 1.0
        peak = 1.0
        dd_sq_sum = 0.0
        cur_dd_days = 0
        for r in clean_days:
            equity *= (1.0 + r)
            if equity >= peak:
                peak = equity
                cur_dd_days = 0
            else:
                cur_dd_days += 1
                dd = (peak - equity) / peak
                if dd > max_dd:
                    max_dd = dd
                if cur_dd_days > max_dd_days:
                    max_dd_days = cur_dd_days
                dd_sq_sum += (dd * 100.0) ** 2
        ulcer = math.sqrt(dd_sq_sum / len(clean_days))

        mean_r = sum(clean_days) / len(clean_days)
        downside_sq = sum(min(0.0, r) ** 2 for r in clean_days) / len(clean_days)
        downside_dev = math.sqrt(downside_sq)
        if downside_dev > 1e-12:
            sortino = (mean_r / downside_dev) * math.sqrt(TRADING_DAYS_PER_YEAR)

        if len(clean_days) >= 2:
            variance = sum((r - mean_r) ** 2 for r in clean_days) / (len(clean_days) - 1)
            if variance > 1e-12 and mean_r > 0:
                full_kelly = mean_r / variance
                frac_kelly = max(0.0, min(1.0, 0.25 * full_kelly))
            else:
                frac_kelly = 0.0

    calmar = (ann_ret / max_dd) if (ann_ret is not None and max_dd > 1e-6) else None

    # Статистика по закрытым сделкам
    wins = [x for x in clean_trades if x > 0]
    losses = [abs(x) for x in clean_trades if x < 0]
    win_rate = (len(wins) / len(clean_trades)) if clean_trades else None
    gross_profit = sum(wins)
    gross_loss = sum(losses)
    profit_factor = (gross_profit / gross_loss) if gross_loss > 1e-12 else (None if not gross_profit else 999.0)
    expectancy = (sum(clean_trades) / len(clean_trades)) if clean_trades else None
    avg_win = (gross_profit / len(wins)) if wins else None
    avg_loss = (gross_loss / len(losses)) if losses else None
    payoff = (avg_win / avg_loss) if (avg_win is not None and avg_loss and avg_loss > 1e-12) else None

    return {
        "engine": eng.name,
        "days_count": len(clean_days),
        "trades_count": len(clean_trades),
        "twr_pct": _safe_round(twr_val * 100.0, 3) if twr_val is not None else None,
        "geometric_daily_pct": _safe_round(geom_val * 100.0, 4) if geom_val is not None else None,
        "annualized_return_pct": _safe_round(ann_ret * 100.0, 2) if ann_ret is not None else None,
        "sortino_ratio": _safe_round(sortino, 3),
        "max_drawdown_pct": _safe_round(max_dd * 100.0, 3) if clean_days else None,
        "max_drawdown_days": max_dd_days if clean_days else 0,
        "calmar_ratio": _safe_round(calmar, 3),
        "ulcer_index": _safe_round(ulcer, 3),
        "fractional_kelly": _safe_round(frac_kelly, 4),
        "win_rate_pct": _safe_round(win_rate * 100.0, 2) if win_rate is not None else None,
        "profit_factor": _safe_round(profit_factor, 3),
        "expectancy": _safe_round(expectancy, 4),
        "payoff_ratio": _safe_round(payoff, 3),
    }


def monte_carlo_forecast(
    daily_returns: Sequence[float],
    trading_days: int,
    *,
    paths: int = 1000,
    block_size: int = 5,
    seed: int = 42,
    engine: MathEngine | None = None,
) -> dict | None:
    """Вероятностный прогноз капитала методом Block Bootstrap (P10 / P50 / P90)."""
    return (engine or ENGINE).monte_carlo_multipliers(daily_returns, trading_days, paths, block_size, seed)


def detect_spend_anomalies(
    amounts: Sequence[float],
    *,
    threshold: float = 3.5,
    engine: MathEngine | None = None,
) -> list[int]:
    """Индексы аномально высоких/низких трат по робастному критерию медианы и MAD."""
    return (engine or ENGINE).detect_anomalies_mad(amounts, threshold)


def ewma(
    series: Sequence[float],
    alpha: float = 0.3,
    *,
    engine: MathEngine | None = None,
) -> list[float]:
    """Экспоненциально взвешенное сглаживание временного ряда."""
    return (engine or ENGINE).ewma(series, alpha)


def reconstruct_timeline(
    daily_deltas: Sequence[float],
    anchor_balance: float,
    anchor_offset: int,
    known_start: int,
    known_end: int,
    *,
    engine: MathEngine | None = None,
) -> list[float | None]:
    """Восстановление дневных балансов назад от даты синхронизации (Rust/Python)."""
    return (engine or ENGINE).reconstruct_timeline(
        daily_deltas, anchor_balance, anchor_offset, known_start, known_end
    )


def goal_pace(
    saved: float,
    target: float,
    months_left: int,
    monthly_contributions: Sequence[float],
    *,
    alpha: float = 0.35,
    engine: MathEngine | None = None,
) -> dict:
    """Оценка темпа накоплений на цель: требуемый vs сглаженный (EWMA) темп."""
    remaining = max(0.0, float(target) - float(saved))
    months = max(1, int(months_left))
    required = remaining / months
    smoothed = ewma(monthly_contributions, alpha=alpha, engine=engine)
    current_pace = smoothed[-1] if smoothed else 0.0
    projected = float(saved) + current_pace * months
    ratio = (projected / float(target)) if target > 0 else 1.0
    return {
        "required_per_month": _safe_round(required, 2),
        "ewma_per_month": _safe_round(current_pace, 2),
        "projected_at_deadline": _safe_round(projected, 2),
        "coverage_ratio": _safe_round(min(ratio, 10.0), 4),
        "on_track": remaining <= 0 or current_pace >= required,
    }
