//! High-performance financial math & statistical engine for TagMarket / Platformer.
//!
//! Pure Rust core with zero unsafe code and zero external runtime dependencies.
//! Compile as a native Python extension via `maturin develop --release --features python`,
//! or test standalone via `cargo test`.

const MAX_MC_DAYS: usize = 3660;
const MIN_MC_DAYS: usize = 5;
const MAX_MC_PATHS: usize = 5000;
const MAX_MULTIPLIER: f64 = 1e12;
const MAD_CONSISTENCY: f64 = 0.6744897501960817;

/// Deterministic Xoshiro256** PRNG seeded through SplitMix64 (fast, reproducible, zero deps).
struct Rng {
    s: [u64; 4],
}

impl Rng {
    fn from_seed(mut seed: u64) -> Self {
        let mut next_sm = || {
            seed = seed.wrapping_add(0x9e37_79b9_7f4a_7c15);
            let mut z = seed;
            z = (z ^ (z >> 30)).wrapping_mul(0xbf58_476d_1ce4_e5b9);
            z = (z ^ (z >> 27)).wrapping_mul(0x94d0_49bb_1331_11eb);
            z ^ (z >> 31)
        };
        Self {
            s: [next_sm(), next_sm(), next_sm(), next_sm()],
        }
    }

    #[inline]
    fn next_u64(&mut self) -> u64 {
        let result = self.s[1].wrapping_mul(5).rotate_left(7).wrapping_mul(9);
        let t = self.s[1] << 17;
        self.s[2] ^= self.s[0];
        self.s[3] ^= self.s[1];
        self.s[1] ^= self.s[2];
        self.s[0] ^= self.s[3];
        self.s[2] ^= t;
        self.s[3] = self.s[3].rotate_left(45);
        result
    }

    #[inline]
    fn gen_range(&mut self, upper: usize) -> usize {
        (self.next_u64() as usize) % upper
    }
}

fn clean_returns(returns: &[f64]) -> Vec<f64> {
    returns
        .iter()
        .copied()
        .filter(|r| r.is_finite() && *r > -1.0)
        .collect()
}

fn percentile(sorted: &[f64], p: f64) -> f64 {
    let n = sorted.len();
    if n == 1 {
        return sorted[0];
    }
    let pos = p * ((n - 1) as f64);
    let lo = pos.floor() as usize;
    let hi = (lo + 1).min(n - 1);
    let frac = pos - (lo as f64);
    sorted[lo] * (1.0 - frac) + sorted[hi] * frac
}

fn round_to(val: f64, digits: i32) -> f64 {
    let factor = 10_f64.powi(digits);
    (val * factor).round() / factor
}

/// Time-Weighted Return (chain-linked via log1p/expm1 for numerical stability).
pub fn twr(period_returns: &[f64]) -> Option<f64> {
    let clean = clean_returns(period_returns);
    if clean.is_empty() {
        return None;
    }
    let log_sum: f64 = clean.iter().map(|r| r.ln_1p()).sum();
    if log_sum > 700.0 {
        return None;
    }
    let res = log_sum.exp_m1();
    res.is_finite().then_some(res)
}

/// Volatility-adjusted geometric daily return: exp(mean(ln(1 + r_i))) - 1.
pub fn geometric_daily_return(daily_returns: &[f64]) -> Option<f64> {
    let clean = clean_returns(daily_returns);
    if clean.is_empty() {
        return None;
    }
    let mean_log: f64 = clean.iter().map(|r| r.ln_1p()).sum::<f64>() / (clean.len() as f64);
    let res = mean_log.exp_m1();
    res.is_finite().then_some(res)
}

/// Money-Weighted Return (XIRR) via Newton-Raphson with bisection fallback.
pub fn xirr(days_offsets: &[i64], amounts: &[f64]) -> Option<f64> {
    if days_offsets.len() != amounts.len() || amounts.len() < 2 {
        return None;
    }
    let pairs: Vec<(i64, f64)> = days_offsets
        .iter()
        .copied()
        .zip(amounts.iter().copied())
        .filter(|(_, a)| a.is_finite())
        .collect();
    if pairs.len() < 2 {
        return None;
    }
    let has_pos = pairs.iter().any(|(_, a)| *a > 0.0);
    let has_neg = pairs.iter().any(|(_, a)| *a < 0.0);
    if !(has_pos && has_neg) {
        return None;
    }
    let base_day = pairs.iter().map(|(d, _)| *d).min()?;
    let years: Vec<(f64, f64)> = pairs
        .into_iter()
        .map(|(d, a)| (((d - base_day) as f64) / 365.0, a))
        .collect();

    let npv = |rate: f64| -> f64 {
        years
            .iter()
            .map(|(t, cf)| cf / (1.0 + rate).powf(*t))
            .sum()
    };
    let d_npv = |rate: f64| -> f64 {
        years
            .iter()
            .map(|(t, cf)| {
                if *t == 0.0 {
                    0.0
                } else {
                    -t * cf / (1.0 + rate).powf(t + 1.0)
                }
            })
            .sum()
    };

    for guess in [0.1, 0.0, 0.5, -0.2, 1.0] {
        let mut r = guess;
        for _ in 0..80 {
            if r <= -0.999_999 || r > 1e6 {
                break;
            }
            let f = npv(r);
            let df = d_npv(r);
            if !f.is_finite() {
                break;
            }
            if f.abs() < 1e-7 {
                return (r > -0.9999 && r < 1e4).then_some(r);
            }
            if !df.is_finite() || df.abs() < 1e-12 {
                break;
            }
            let nxt = r - f / df;
            if (nxt - r).abs() < 1e-9 {
                return (nxt > -0.9999 && nxt < 1e4).then_some(nxt);
            }
            r = nxt;
        }
    }

    let grid = [
        -0.99, -0.9, -0.5, -0.2, 0.0, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 50.0, 200.0,
    ];
    let mut prev: Option<(f64, f64)> = None;
    for x in grid {
        let fx = npv(x);
        if !fx.is_finite() {
            continue;
        }
        if fx.abs() < 1e-7 {
            return Some(x);
        }
        if let Some((px, pf)) = prev {
            if pf * fx < 0.0 {
                let (mut lo, mut hi, mut f_lo) = (px, x, pf);
                for _ in 0..100 {
                    let mid = 0.5 * (lo + hi);
                    let f_mid = npv(mid);
                    if f_mid.abs() < 1e-7 || (hi - lo) < 1e-9 {
                        return Some(mid);
                    }
                    if f_lo * f_mid <= 0.0 {
                        hi = mid;
                    } else {
                        lo = mid;
                        f_lo = f_mid;
                    }
                }
                return Some(0.5 * (lo + hi));
            }
        }
        prev = Some((x, fx));
    }
    None
}

#[derive(Debug, Clone, PartialEq)]
pub struct MonteCarloResult {
    pub p10: f64,
    pub p50: f64,
    pub p90: f64,
    pub mean: f64,
    pub loss_probability: f64,
}

/// Deterministic Block Bootstrap Monte Carlo capital multiplier forecast.
pub fn monte_carlo_multipliers(
    daily_returns: &[f64],
    trading_days: usize,
    paths: usize,
    block_size: usize,
    seed: u64,
) -> Option<MonteCarloResult> {
    let clean = clean_returns(daily_returns);
    if clean.len() < MIN_MC_DAYS || trading_days > MAX_MC_DAYS {
        return None;
    }
    if trading_days == 0 {
        return Some(MonteCarloResult {
            p10: 1.0,
            p50: 1.0,
            p90: 1.0,
            mean: 1.0,
            loss_probability: 0.0,
        });
    }
    let n = clean.len();
    let logs: Vec<f64> = clean.iter().map(|r| r.ln_1p()).collect();
    let blk = block_size.clamp(1, n);
    let num_paths = paths.clamp(50, MAX_MC_PATHS);
    let mut rng = Rng::from_seed(seed);
    let mut finals = Vec::with_capacity(num_paths);
    let mut losses = 0usize;

    for _ in 0..num_paths {
        let mut acc = 0.0_f64;
        let mut steps = 0usize;
        while steps < trading_days {
            let start = rng.gen_range(n);
            let take = blk.min(trading_days - steps);
            for offset in 0..take {
                acc += logs[(start + offset) % n];
            }
            steps += take;
        }
        let mult = if acc > 27.631_021_115_928_547 {
            MAX_MULTIPLIER
        } else if acc < -700.0 {
            0.0
        } else {
            acc.exp()
        };
        if mult < 1.0 {
            losses += 1;
        }
        finals.push(mult);
    }

    finals.sort_by(|a, b| a.total_cmp(b));
    let mean = finals.iter().sum::<f64>() / (finals.len() as f64);
    Some(MonteCarloResult {
        p10: round_to(percentile(&finals, 0.10), 6),
        p50: round_to(percentile(&finals, 0.50), 6),
        p90: round_to(percentile(&finals, 0.90), 6),
        mean: round_to(mean, 6),
        loss_probability: round_to((losses as f64) / (finals.len() as f64), 4),
    })
}

/// Robust Median + MAD anomaly detection returning indices of outlier entries.
pub fn detect_anomalies_mad(values: &[f64], threshold: f64) -> Vec<usize> {
    if threshold <= 0.0 {
        return Vec::new();
    }
    let clean: Vec<(usize, f64)> = values
        .iter()
        .copied()
        .enumerate()
        .filter(|(_, v)| v.is_finite())
        .collect();
    if clean.len() < 4 {
        return Vec::new();
    }
    let mut nums: Vec<f64> = clean.iter().map(|(_, v)| *v).collect();
    nums.sort_by(|a, b| a.total_cmp(b));
    let med = percentile(&nums, 0.5);

    let mut abs_devs: Vec<f64> = clean.iter().map(|(_, v)| (v - med).abs()).collect();
    abs_devs.sort_by(|a, b| a.total_cmp(b));
    let mad = percentile(&abs_devs, 0.5);
    if mad <= 1e-12 {
        return Vec::new();
    }
    clean
        .into_iter()
        .filter_map(|(idx, val)| {
            let mod_z = MAD_CONSISTENCY * (val - med).abs() / mad;
            (mod_z >= threshold).then_some(idx)
        })
        .collect()
}

/// Reconstruct daily balances walking backward from `anchor_offset` (synced day).
///
/// Indices are days since `start` (`0..num_days`). Returns `Some(balance)` when
/// the day lies within `[known_start, known_end]` and balance >= 0, else `None`.
pub fn reconstruct_timeline(
    daily_deltas: &[f64],
    anchor_balance: f64,
    anchor_offset: i64,
    known_start: i64,
    known_end: i64,
) -> Vec<Option<f64>> {
    let n = daily_deltas.len();
    if n == 0 {
        return Vec::new();
    }
    if !anchor_balance.is_finite() {
        return vec![None; n];
    }
    let end_idx = (n as i64) - 1;
    let mut bal = anchor_balance;
    // Walk back from anchor_offset down to end_idx if synced day is after the window
    if anchor_offset > end_idx {
        // deltas beyond the window are already folded into anchor_balance by the caller
        return vec![None; n];
    }
    let mut out = vec![None; n];
    for idx in (0..n).rev() {
        let day_off = idx as i64;
        if day_off > anchor_offset {
            continue;
        }
        let known = day_off >= known_start && day_off <= known_end && bal >= 0.0;
        if known {
            out[idx] = Some((bal * 100.0).round() / 100.0);
        }
        let delta = daily_deltas[idx];
        if delta.is_finite() {
            bal -= delta;
        }
    }
    out
}

/// Exponentially Weighted Moving Average.
pub fn ewma(values: &[f64], alpha: f64) -> Vec<f64> {
    if !(0.0 < alpha && alpha <= 1.0) {
        return Vec::new();
    }
    let mut out = Vec::with_capacity(values.len());
    for &v in values {
        if !v.is_finite() {
            continue;
        }
        let next = match out.last() {
            None => v,
            Some(&prev) => alpha * v + (1.0 - alpha) * prev,
        };
        out.push(next);
    }
    out
}

#[cfg(feature = "python")]
mod py_bindings {
    use super::*;
    use pyo3::prelude::*;
    use pyo3::types::PyDict;

    #[pyfunction(name = "twr")]
    fn py_twr(period_returns: Vec<f64>) -> Option<f64> {
        twr(&period_returns)
    }

    #[pyfunction(name = "geometric_daily_return")]
    fn py_geometric_daily_return(daily_returns: Vec<f64>) -> Option<f64> {
        geometric_daily_return(&daily_returns)
    }

    #[pyfunction(name = "xirr")]
    fn py_xirr(days_offsets: Vec<i64>, amounts: Vec<f64>) -> Option<f64> {
        xirr(&days_offsets, &amounts)
    }

    #[pyfunction(name = "monte_carlo_multipliers")]
    fn py_monte_carlo_multipliers<'py>(
        py: Python<'py>,
        daily_returns: Vec<f64>,
        trading_days: usize,
        paths: usize,
        block_size: usize,
        seed: u64,
    ) -> PyResult<Option<Bound<'py, PyDict>>> {
        let Some(res) = monte_carlo_multipliers(&daily_returns, trading_days, paths, block_size, seed) else {
            return Ok(None);
        };
        let dict = PyDict::new(py);
        dict.set_item("p10", res.p10)?;
        dict.set_item("p50", res.p50)?;
        dict.set_item("p90", res.p90)?;
        dict.set_item("mean", res.mean)?;
        dict.set_item("loss_probability", res.loss_probability)?;
        Ok(Some(dict))
    }

    #[pyfunction(name = "detect_anomalies_mad")]
    fn py_detect_anomalies_mad(values: Vec<f64>, threshold: f64) -> Vec<usize> {
        detect_anomalies_mad(&values, threshold)
    }

    #[pyfunction(name = "ewma")]
    fn py_ewma(values: Vec<f64>, alpha: f64) -> Vec<f64> {
        ewma(&values, alpha)
    }

    #[pyfunction(name = "reconstruct_timeline")]
    fn py_reconstruct_timeline(
        daily_deltas: Vec<f64>,
        anchor_balance: f64,
        anchor_offset: i64,
        known_start: i64,
        known_end: i64,
    ) -> Vec<Option<f64>> {
        reconstruct_timeline(&daily_deltas, anchor_balance, anchor_offset, known_start, known_end)
    }

    #[pymodule]
    fn platformer_core(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(py_twr, m)?)?;
        m.add_function(wrap_pyfunction!(py_geometric_daily_return, m)?)?;
        m.add_function(wrap_pyfunction!(py_xirr, m)?)?;
        m.add_function(wrap_pyfunction!(py_monte_carlo_multipliers, m)?)?;
        m.add_function(wrap_pyfunction!(py_detect_anomalies_mad, m)?)?;
        m.add_function(wrap_pyfunction!(py_ewma, m)?)?;
        m.add_function(wrap_pyfunction!(py_reconstruct_timeline, m)?)?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn twr_chains_period_returns() {
        let r = twr(&[0.10, -0.10]).unwrap();
        assert!((r - (-0.01)).abs() < 1e-12);
    }

    #[test]
    fn geometric_return_reflects_jensens_inequality() {
        let g = geometric_daily_return(&[0.10, -0.10]).unwrap();
        assert!(g < 0.0);
        assert!((g - ((0.99_f64).sqrt() - 1.0)).abs() < 1e-12);
    }

    #[test]
    fn xirr_matches_exact_annual_rate() {
        let r = xirr(&[0, 365], &[-1000.0, 1200.0]).unwrap();
        assert!((r - 0.20).abs() < 1e-6, "got {r}");
    }

    #[test]
    fn monte_carlo_is_ordered_and_deterministic() {
        let series = [0.005, -0.002, 0.004, 0.003, -0.006, 0.007, 0.002, -0.001];
        let a = monte_carlo_multipliers(&series, 60, 500, 3, 42).unwrap();
        let b = monte_carlo_multipliers(&series, 60, 500, 3, 42).unwrap();
        assert_eq!(a, b);
        assert!(a.p10 <= a.p50 && a.p50 <= a.p90);
        assert!((0.0..=1.0).contains(&a.loss_probability));
    }

    #[test]
    fn mad_detects_extreme_spend_outlier() {
        let values = [20.0, 22.0, 19.0, 21.0, 20.5, 250.0];
        assert_eq!(detect_anomalies_mad(&values, 3.5), vec![5]);
    }

    #[test]
    fn ewma_smooths_series() {
        let out = ewma(&[100.0, 200.0], 0.5);
        assert_eq!(out, vec![100.0, 150.0]);
    }

    #[test]
    fn reconstruct_timeline_walks_backward_and_masks_unknown() {
        // days 0..4, anchor at day 3 with balance 115.0; deltas: [0, 10, -5, 10]
        // day 3: 115.0 -> subtract 10 => day 2: 105.0 -> subtract (-5) => day 1: 110.0 -> subtract 10 => day 0: 100.0
        let out = reconstruct_timeline(&[0.0, 10.0, -5.0, 10.0], 115.0, 3, 1, 3);
        assert_eq!(out, vec![None, Some(110.0), Some(105.0), Some(115.0)]);
    }
}
