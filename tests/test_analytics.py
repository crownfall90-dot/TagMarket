"""Тесты математического модуля analytics.py и интеграции риск-метрик/прогнозов."""
from datetime import date, timedelta
import math
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import analytics
import projects


class AnalyticsMathTests(unittest.TestCase):
    def test_twr_chains_and_ignores_invalid_values(self):
        self.assertAlmostEqual(analytics.twr([0.10, -0.10]), -0.01, places=12)
        self.assertAlmostEqual(analytics.twr([0.05, float("nan"), -1.5, 0.05]), 0.1025, places=12)
        self.assertIsNone(analytics.twr([]))

    def test_geometric_return_reflects_jensens_inequality(self):
        g = analytics.geometric_daily_return([0.10, -0.10])
        self.assertLess(g, 0.0)
        self.assertAlmostEqual(g, math.sqrt(0.99) - 1.0, places=12)

    def test_xirr_matches_exact_annual_and_multi_cashflow_rates(self):
        r = analytics.xirr([(date(2026, 1, 1), -1000.0), (date(2027, 1, 1), 1200.0)])
        self.assertIsNotNone(r)
        self.assertAlmostEqual(r, 0.20, places=5)
        # однонаправленные потоки (без вывода или без вклада) — None
        self.assertIsNone(analytics.xirr([(date(2026, 1, 1), -100.0), (date(2026, 6, 1), -50.0)]))

    def test_risk_metrics_compute_sortino_mdd_ulcer_calmar_and_trade_stats(self):
        daily = [0.02, 0.01, -0.04, -0.02, 0.03, 0.02, 0.01, -0.01, 0.02, 0.015]
        trades = [100.0, 50.0, -40.0, 80.0, -20.0]
        m = analytics.risk_metrics(daily, trades)
        self.assertEqual(m["days_count"], 10)
        self.assertEqual(m["trades_count"], 5)
        self.assertIsNotNone(m["twr_pct"])
        self.assertIsNotNone(m["sortino_ratio"])
        self.assertGreater(m["max_drawdown_pct"], 5.0)
        self.assertGreaterEqual(m["max_drawdown_days"], 2)
        self.assertGreater(m["ulcer_index"], 0.0)
        self.assertIsNotNone(m["calmar_ratio"])
        self.assertAlmostEqual(m["win_rate_pct"], 60.0, places=2)
        self.assertAlmostEqual(m["profit_factor"], (100 + 50 + 80) / (40 + 20), places=3)
        self.assertAlmostEqual(m["expectancy"], (100 + 50 - 40 + 80 - 20) / 5, places=4)
        self.assertGreaterEqual(m["fractional_kelly"], 0.0)
        self.assertLessEqual(m["fractional_kelly"], 1.0)

    def test_monte_carlo_block_bootstrap_is_ordered_and_deterministic(self):
        daily = [0.005, -0.002, 0.004, 0.003, -0.006, 0.007, 0.002, -0.001]
        a = analytics.monte_carlo_forecast(daily, 60, paths=400, block_size=3, seed=42)
        b = analytics.monte_carlo_forecast(daily, 60, paths=400, block_size=3, seed=42)
        self.assertEqual(a, b)
        self.assertLessEqual(a["p10"], a["p50"])
        self.assertLessEqual(a["p50"], a["p90"])
        self.assertGreaterEqual(a["loss_probability"], 0.0)
        self.assertLessEqual(a["loss_probability"], 1.0)
        # недостаточно дней
        self.assertIsNone(analytics.monte_carlo_forecast([0.01, 0.02], 30))

    def test_mad_anomalies_and_ewma_and_goal_pace(self):
        self.assertEqual(analytics.detect_spend_anomalies([20, 22, 19, 21, 20.5, 250]), [5])
        self.assertEqual(analytics.ewma([100.0, 200.0], alpha=0.5), [100.0, 150.0])
        pace = analytics.goal_pace(saved=2000, target=5000, months_left=6, monthly_contributions=[450, 520, 600])
        self.assertEqual(pace["required_per_month"], 500.0)
        self.assertTrue(pace["on_track"])
        lagging = analytics.goal_pace(saved=2000, target=5000, months_left=6, monthly_contributions=[400, 500, 600])
        self.assertFalse(lagging["on_track"])

    def test_reconstruct_timeline_walks_backward_and_masks_unknown(self):
        out = analytics.reconstruct_timeline([0.0, 10.0, -5.0, 10.0], 115.0, 3, 1, 3)
        self.assertEqual(out, [None, 110.0, 105.0, 115.0])
        self.assertEqual(analytics.reconstruct_timeline([], 100.0, 0, 0, 0), [])
        self.assertEqual(analytics.reconstruct_timeline([1.0, 2.0], 100.0, -1, 0, 1), [None, None])

    def test_tag_forecast_includes_geometric_return_bands_and_risk(self):
        start = date(2026, 10, 1)
        days = [{"day": (start - timedelta(days=10 - i)).isoformat(),
                 "net": v, "base": 1000.0}
                for i, v in enumerate((5.0, -2.0, 4.0, 3.0, -1.0, 6.0, 2.0, 3.0))]
        result = projects.tag_forecast(days, start, start + timedelta(days=30))
        self.assertTrue(result["sufficient"])
        self.assertIsNotNone(result["geometric_daily_return"])
        self.assertLessEqual(result["geometric_daily_return"], result["average_daily_return"])
        self.assertIsNotNone(result["bands"]["month"])
        self.assertLessEqual(result["bands"]["month"]["p10"], result["bands"]["month"]["p50"])
        self.assertLessEqual(result["bands"]["month"]["p50"], result["bands"]["month"]["p90"])
        self.assertIsNotNone(result["risk"]["sortino_ratio"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
