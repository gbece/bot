# config/params.py
#
# Single source of truth for all research harness parameters.
#
# FREEZE CONVENTION:
#   FROZEN          — must not be changed after first backtest run.
#                     Changing this parameter invalidates all prior results.
#   SENSITIVITY-ELIGIBLE — may be tested at ±20% of the stated value in
#                     the parameter sensitivity report ONLY. Must not be
#                     changed to improve backtest performance.
#
# Any parameter not listed here does not exist in this harness.

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path


# ---------------------------------------------------------------------------
# L2 — EMA Pullback Long — MVS Parameters
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class L2Params:
    """
    Parameters for L2 MVS (same-bar confirmation, primary variant).

    All multipliers and thresholds are FROZEN before any backtest is run.
    The justification for each value is documented inline.
    """

    # --- Trend indicators ---

    ema_period: int = 21
    # FROZEN. The 21-period EMA is the core dynamic support level being
    # tested. Changing this redefines the hypothesis entirely.

    daily_sma_period: int = 200
    # FROZEN. Standard macro trend filter. 200-day SMA is a widely accepted
    # institutional reference. Changing this is not a sensitivity test —
    # it is a different hypothesis about what constitutes a bull market.

    ema_slope_lookback_bars: int = 3
    # FROZEN. Used to confirm the EMA is rising: EMA[i] > EMA[i-3].
    # 3 bars = 12 hours on 4H data. This is a minimal slope check.
    # Low individual impact but structurally necessary.

    # --- Entry conditions ---

    ema_touch_tolerance_pct: float = 0.003
    # FROZEN. A candle low within 0.3% of EMA21 qualifies as a touch.
    # (low <= ema21 * (1 + ema_touch_tolerance_pct))
    # Most critical entry parameter. Determines which bars generate signals.
    # Must not be adjusted after seeing results.

    # --- ATR ---

    atr_period: int = 14
    # FROZEN. Standard ATR period. Universal convention.

    # --- Stop and target ---

    stop_atr_multiplier: float = 1.5
    # FROZEN. Stop is placed 1.5× ATR below the EMA value at the touch bar.
    # NOTE: Stop anchored to EMA, not to entry price. See engine for details.
    # Most performance-sensitive parameter after ema_touch_tolerance_pct.

    target_atr_multiplier: float = 2.0
    # FROZEN. Target is 2.0× ATR above entry price.
    # Produces a planned R-ratio of approximately 2.0 / 1.5 = 1.33 minimum.
    # Actual R-ratio will be higher when entry is above the EMA (common).

    # --- Confirmation ---

    # PRIMARY MVS: same-bar confirmation.
    # The touch and the bullish close occur in the same 4H candle.
    # Implemented in strategies/l2_mvs.py as a single-bar evaluation.
    # The next-bar variant is a separate structural variant (L2VariantNextBarParams).
    confirmation_mode: str = "SAME_BAR"
    # FROZEN. Do not change. Use L2VariantNextBarParams for the alternative.

    # --- Warmup ---

    warmup_bars_4h: int = 1200
    # FROZEN. Derived from daily SMA(200) requirement: 200 daily bars ≈
    # 1200 4H bars. No signal may fire before this index.
    # This is a correctness constraint, not a performance parameter.

    # --- Concurrent positions ---

    max_concurrent_trades: int = 1
    # FROZEN. MVS allows at most 1 open trade at any time.


# ---------------------------------------------------------------------------
# L2 — Next-Bar Structural Variant
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class L2VariantNextBarParams:
    """
    Parameters for L2 next-bar confirmation variant.

    This is a SEPARATE structural variant of L2, not a sensitivity tweak.
    It tests the hypothesis that the confirmation should be evaluated on the
    bar following the EMA touch, not within the touch bar itself.

    All parameters below are identical to L2Params EXCEPT confirmation_mode.
    They are restated here explicitly to make the variant self-contained
    and independently auditable.
    """

    ema_period: int = 21
    daily_sma_period: int = 200
    ema_slope_lookback_bars: int = 3
    ema_touch_tolerance_pct: float = 0.003
    atr_period: int = 14
    stop_atr_multiplier: float = 1.5
    target_atr_multiplier: float = 2.0
    warmup_bars_4h: int = 1200
    max_concurrent_trades: int = 1

    confirmation_mode: str = "NEXT_BAR"
    # FROZEN. Next-bar variant: touch at bar i, confirm at bar i+1.
    # Pending touch expires after exactly 1 bar — no multi-bar waiting.
    # See strategies/l2_mvs.py for implementation.

    pending_touch_expiry_bars: int = 1
    # FROZEN. A pending touch from bar i is only valid at bar i+1.
    # At bar i+2 it is discarded. This is a structural definition,
    # not a tuning variable.


# ---------------------------------------------------------------------------
# S2 — Support Breakdown Short — MVS Parameters
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class S2Params:
    """
    Parameters for S2 MVS (direct breakdown close entry, both detector variants).

    Entry mode is DIRECT ONLY. No retest entry. No dual-mode logic.
    This is a permanent design decision, not a simplification.
    """

    # --- ATR ---

    atr_period: int = 14
    # FROZEN. Same convention as L2.

    # --- Stop and target ---

    stop_atr_multiplier: float = 0.5
    # FROZEN. Stop for short is placed 0.5× ATR ABOVE the broken support level.
    # Anchor: the support level price, not entry price.
    # Deliberately tighter than L2 stop — breakdown entries tend to be
    # closer to invalidation than EMA pullback entries.

    target_atr_multiplier: float = 2.0
    # FROZEN. Target is 2.0× ATR BELOW entry price.

    # --- Breakdown confirmation ---

    breakdown_threshold_pct: float = 0.003
    # FROZEN. A 4H candle must close more than 0.3% below the support level
    # to qualify as a breakdown. Prevents wick-only penetrations from
    # generating signals.
    # (close < level_price * (1 - breakdown_threshold_pct))

    # --- Volume filter ---

    volume_multiplier: float = 1.5
    # FROZEN. Breakdown candle volume must exceed 1.5× the 20-period
    # volume SMA to confirm selling pressure.
    # Most important filter in S2. Must not be adjusted after any backtest run.

    volume_sma_period: int = 20
    # FROZEN. Period for volume moving average.
    # NOTE: The SMA at bar i uses bars [i-20 : i], NOT including bar i.
    # This convention is enforced in indicators/volume.py and tested in
    # tests/test_indicators.py (TEST-IND-04).

    # --- Concurrent positions ---

    max_concurrent_trades: int = 1
    # FROZEN.

    # --- Warmup ---

    warmup_bars_4h: int = 1200
    # FROZEN. Same derivation as L2.

    # --- Multiple level conflict resolution ---

    level_conflict_primary_key: str = "touch_count"
    # FROZEN. If multiple support levels trigger breakdown on the same bar,
    # enter at the level with the highest touch count.

    level_conflict_secondary_key: str = "most_recent"
    # FROZEN. If touch count is tied, use the most recently formed level.


# ---------------------------------------------------------------------------
# Detector A — Fixed-Tolerance Price Clustering
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class DetectorAParams:
    """
    Parameters for Support Detector Variant A.

    DANGER PARAMETERS (most sensitive to results):
      touch_tolerance_pct   — FROZEN. Changing this shifts the entire signal set.
      min_touch_count       — FROZEN. Structural definition of "support."

    SENSITIVITY-ELIGIBLE:
      lookback_window_bars  — May be tested at 40 and 80 (vs frozen 60).
    """

    touch_tolerance_pct: float = 0.005
    # FROZEN. Two lows within 0.5% of each other are considered "at the same
    # level." Most critical parameter in this detector. Changing from 0.5%
    # to 0.3% removes many levels; to 0.8% merges distinct levels.
    # Must not be changed after any backtest run.

    min_touch_count: int = 3
    # FROZEN. Structural definition: a support level requires at least 3
    # confirmed touches. This is the hypothesis. Changing to 2 is a
    # different hypothesis, not a sensitivity test.

    min_bars_between_touches: int = 3
    # FROZEN. Debounce: prevents adjacent candles from inflating touch count.
    # A touch at bar j and bar j+1 counts as 1 touch, not 2.

    min_bounce_atr_multiplier: float = 1.0
    # FROZEN. Each touch must be followed by at least 1.0× ATR of upward
    # price movement to confirm support actually held. This distinguishes
    # a meaningful support test from a prolonged grind through a level.

    lookback_window_bars: int = 60
    # SENSITIVITY-ELIGIBLE. May be compared at 40 and 80 bars.
    # Controls how far back the detector looks for touches.
    # Does not define the hypothesis — scopes its temporal context.

    level_price_method: str = "median_of_touch_lows"
    # FROZEN. The level price is the median of all qualifying touch lows
    # in the cluster. Using median rather than mean or minimum reduces
    # sensitivity to wick outliers.


# ---------------------------------------------------------------------------
# Detector B — Pivot Low Structural Detection
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class DetectorBParams:
    """
    Parameters for Support Detector Variant B.

    CRITICAL CONSTRAINT:
      The lookahead boundary is DERIVED, not chosen.
      A pivot low at bar j requires bars j+1 and j+2 for confirmation
      (pivot_window = 5 means 2 bars each side).
      Therefore at bar i, only pivots at j <= i - 3 are valid.
      This is a CORRECTNESS CONSTRAINT enforced in detectors/support.py
      and tested in tests/test_detectors.py (TEST-S2-01).

    DANGER PARAMETERS:
      pivot_window       — FROZEN. Changing redefines what a pivot is.
      proximity_pct      — FROZEN. Changing merges or splits levels.

    SENSITIVITY-ELIGIBLE:
      lookback_window_bars — same rationale as Detector A.
    """

    pivot_window: int = 5
    # FROZEN. A pivot low at bar j is the minimum of bars [j-2, j-1, j, j+1, j+2].
    # The window size is 5 (2 left, 1 center, 2 right).
    # Changing to 3 finds many more noisy pivots; to 7 finds only
    # long-term structural lows. Either change redefines the hypothesis.

    # DERIVED CONSTRAINT (do not change independently):
    # lookahead_guard = pivot_window // 2 = 2
    # Valid pivots at bar i: j <= i - (pivot_window // 2) - 1
    # = j <= i - 3
    # This is computed in detectors/support.py from pivot_window.
    # It is documented here for auditability.

    proximity_pct: float = 0.008
    # FROZEN. Two pivots within 0.8% of each other are "at the same level."
    # Slightly wider than Detector A's touch_tolerance_pct (0.5%) because
    # structural pivots may not cluster as tightly as raw lows.

    min_pivot_count: int = 3
    # FROZEN. Same rationale as Detector A's min_touch_count.

    min_bars_between_pivots: int = 5
    # FROZEN. Slightly larger debounce than Detector A because pivot
    # detection uses a window (not a single candle), so adjacent pivots
    # are structurally less likely.

    lookback_window_bars: int = 60
    # SENSITIVITY-ELIGIBLE. Same rationale as Detector A.

    level_price_method: str = "lowest_pivot_in_group"
    # FROZEN. The level price is the lowest pivot in the group.
    # Most conservative for short trades: the actual support is at the
    # lowest confirmed structural low, not the average.


# ---------------------------------------------------------------------------
# Backtest Execution Parameters
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class BacktestParams:
    """
    Harness-level execution parameters. Not strategy-specific.
    """

    fee_rate_per_side: float = 0.0005
    # FROZEN. 0.05% per side (Binance taker fee).
    # Applied at both entry and exit. Total round-trip cost ≈ 0.10%.
    # Conservative for research — actual fees may be lower with volume discounts.

    data_start_date: str = "2020-01-01"
    # FROZEN for primary research run.
    # Captures: 2020 COVID crash, 2021 bull, 2022 bear, 2023 recovery, 2024 bull.
    # Changing the data range invalidates comparisons between runs.

    data_end_date: str = "2024-12-31"
    # FROZEN for primary research run.

    symbol: str = "BTC/USDT"
    # FROZEN for primary research run (MVS only tests BTC/USDT).

    timeframe_primary: str = "4h"
    # FROZEN. L2 and S2 both operate on 4H bars.

    timeframe_daily: str = "1d"
    # FROZEN. Used for macro filter and regime classification.

    max_gap_candles_allowed: int = 2
    # FROZEN. More than 2 consecutive missing 4H candles triggers a
    # data quality error. A gap of 8H (2 candles) may be an exchange
    # outage; 3+ consecutive candles suggests a more serious data issue.

    same_bar_stop_target_conflict_resolution: str = "STOP_WINS"
    # FROZEN. If a bar's high >= target AND low <= stop simultaneously,
    # the exit is recorded as STOP_HIT. Conservative assumption.
    # A favorable same-bar assumption would be a form of lookahead.

    position_size_normalized: float = 1.0
    # FROZEN. Research harness trades 1 normalized unit for all trades.
    # PnL is computed in price-difference terms, then converted to R.
    # No dollar sizing, no leverage, no fractional Kelly in MVS.

    bar_duration_hours: int = 4
    # FROZEN. Used for trade duration calculation in trade logs.


# ---------------------------------------------------------------------------
# Baseline Parameters
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class BaselineParams:
    """
    Parameters for RANDOM_ALL_BARS and RANDOM_MACRO_MATCHED baselines.

    Both baselines are deterministic (no sampling randomness) — they enter
    at every eligible bar. "Random" refers to the absence of signal
    selection logic, not to stochastic entry.
    """

    # Both baselines use L2 stop/target structure for direct comparability.
    stop_atr_multiplier: float = 1.5
    # Must match L2Params.stop_atr_multiplier exactly.
    # FROZEN. Changing this makes the baseline incomparable to L2 MVS.

    target_atr_multiplier: float = 2.0
    # Must match L2Params.target_atr_multiplier exactly.
    # FROZEN.

    stop_anchor: str = "ENTRY_PRICE"
    # For baselines, the stop is anchored to entry price (close of bar),
    # not to EMA. This is because there is no EMA signal in baselines.
    # FROZEN. Documents the difference from L2's EMA-anchored stop.

    max_concurrent_trades: int = 1
    # FROZEN. Same constraint as L2 MVS for direct comparability.


# ---------------------------------------------------------------------------
# Regime Classification Parameters
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RegimeParams:
    """
    Parameters for the regime classifier (indicators/regime.py).

    These thresholds define regime boundaries. They are FROZEN before any
    backtest run. Post-hoc adjustment of regime boundaries to improve
    regime-conditional performance reporting is a form of overfitting.
    """

    sma_fast_period: int = 50
    # FROZEN. Used in regime classifier to distinguish STRONG_BULL
    # (price above SMA50) from other bull conditions.

    sma_slow_period: int = 200
    # FROZEN. Primary macro reference.

    atr_period: int = 14
    # FROZEN.

    roc_period: int = 20
    # FROZEN. 20-day return (Rate of Change) as momentum indicator.

    vol_ratio_lookback: int = 60
    # FROZEN. ATR normalized against its 60-day average to produce
    # a volatility ratio. VOL_ratio = ATR_14_daily / SMA(ATR_14_daily, 60).

    # Regime threshold values — all FROZEN:

    strong_bull_sma_buffer: float = 1.05
    # Price must be > SMA200 × 1.05 to qualify for STRONG_BULL.
    # The 5% buffer prevents mis-classifying choppy price action
    # immediately above the SMA as a strong bull trend.

    strong_bull_roc_min: float = 0.10
    # 20-day return must be > 10% for STRONG_BULL classification.

    strong_bull_vol_ratio_max: float = 1.5
    # Volatility must be < 1.5× its 60-day average for STRONG_BULL.
    # Parabolic moves with extreme volatility are not "strong bull" —
    # they are HIGH_VOLATILITY (classified separately).

    weak_bull_roc_min: float = -0.05
    # Price above SMA200 but ROC > -5% = WEAK_BULL.
    # Captures consolidation phases within an overall uptrend.

    high_vol_ratio_threshold: float = 2.0
    # VOL_ratio >= 2.0 = HIGH_VOLATILITY, regardless of trend direction.
    # Classified before BEAR to separate regime-agnostic volatility spikes
    # from sustained bear conditions.

    bear_roc_max: float = -0.05
    # Price below SMA200 AND ROC < -5% = BEAR.


# ---------------------------------------------------------------------------
# Master parameter container and serialization
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ResearchParams:
    """
    Container for all parameter sets used in a single research run.
    This is what gets serialized to params.json before any backtest.
    """

    l2: L2Params = field(default_factory=L2Params)
    l2_nextbar_variant: L2VariantNextBarParams = field(
        default_factory=L2VariantNextBarParams
    )
    s2: S2Params = field(default_factory=S2Params)
    detector_a: DetectorAParams = field(default_factory=DetectorAParams)
    detector_b: DetectorBParams = field(default_factory=DetectorBParams)
    backtest: BacktestParams = field(default_factory=BacktestParams)
    baselines: BaselineParams = field(default_factory=BaselineParams)
    regime: RegimeParams = field(default_factory=RegimeParams)

    # Run metadata — set at instantiation time.
    run_id: str = field(
        default_factory=lambda: datetime.now(tz=timezone.utc).strftime(
            "%Y%m%d_%H%M%S"
        )
    )
    harness_version: str = "MVS_v1"


def freeze_params_to_json(params: ResearchParams, output_path: Path) -> None:
    """
    Serialize all parameters to a JSON file before any backtest executes.

    This function MUST be called before any backtest run. The output file
    is the audit trail that ties results to parameter choices. If this
    function fails, the run must not proceed.

    Args:
        params: The ResearchParams instance for this run.
        output_path: Path to write the JSON file. Parent directory must exist.

    Raises:
        OSError: If the file cannot be written.
        ValueError: If output_path already exists (prevents accidental overwrite).
    """
    if output_path.exists():
        raise ValueError(
            f"Parameter file already exists at {output_path}. "
            "Each run must write to a unique path. "
            "Check that run_id is unique."
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)

    # Convert nested frozen dataclasses to a plain dict for JSON serialization.
    # asdict() recurses into nested dataclasses automatically.
    params_dict = asdict(params)

    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(params_dict, f, indent=2, default=str)

    # Verify the file was written and is non-empty.
    if not output_path.exists() or output_path.stat().st_size == 0:
        raise OSError(
            f"Parameter file was not written correctly to {output_path}."
        )


def load_params_from_json(json_path: Path) -> dict:
    """
    Load a previously frozen parameter set from disk.

    Returns a plain dict (not a ResearchParams instance) because the
    purpose is audit/inspection, not re-execution with the loaded params.
    For re-execution, instantiate ResearchParams directly.

    Args:
        json_path: Path to the params.json file.

    Returns:
        dict representation of the parameter set.

    Raises:
        FileNotFoundError: If the path does not exist.
    """
    if not json_path.exists():
        raise FileNotFoundError(f"No parameter file found at {json_path}.")

    with open(json_path, "r", encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------------------
# Module-level default instance
# ---------------------------------------------------------------------------

# A default ResearchParams instance for use in tests and entry points.
# In production runs, always instantiate ResearchParams() explicitly
# to ensure a fresh run_id is generated.
DEFAULT_PARAMS = ResearchParams()
#```
#
#---
#
#**F. Key Design Decisions and Assumptions**
#
#**`frozen=True` on all dataclasses.** This prevents any module from accidentally mutating parameters during a run. If code attempts `params.l2.ema_period = 10`, Python raises `FrozenInstanceError` immediately. This enforces parameter immutability structurally, not by convention.
#
#**All parameters in one file.** The alternative — spreading parameters across individual strategy files — creates the risk of hidden defaults. If `l2_mvs.py` defines `EMA_PERIOD = 21` locally, a future developer might change it there without updating the audit trail. Having one file means there is one place to check.
#
#**`freeze_params_to_json` raises on existing file.** This prevents a second run from silently overwriting the first run's parameter record. Each run must have a unique `run_id` (generated from the current timestamp). If two runs collide (started in the same second), the second will fail explicitly.
#
#**`ResearchParams` uses `field(default_factory=...)`.** Because frozen dataclasses cannot use mutable defaults, and because sub-dataclasses are technically mutable objects at the class level, `field(default_factory=...)` is required to create fresh instances per `ResearchParams` instantiation.
#
#**`DEFAULT_PARAMS` at module level.** This is for test convenience only. Tests can import `DEFAULT_PARAMS` and access `DEFAULT_PARAMS.l2.ema_period` without constructing a full instance. It must not be used in backtest runs — each run instantiates its own `ResearchParams()` to get a fresh `run_id`.
#
#**Baseline stop anchor documented explicitly.** The baselines anchor their stop to entry price, not to EMA, because there is no EMA signal in baseline mode. This difference is documented in `BaselineParams` to prevent a silent discrepancy between baseline and MVS stop logic.
#
#---
#
#**G. Verification Checklist Before Proceeding to Step 2**
#```
#□ File imports cleanly: `python -c "from config.params import DEFAULT_PARAMS; print(DEFAULT_PARAMS.run_id)"`
#□ All dataclasses are frozen: attempt `DEFAULT_PARAMS.l2.ema_period = 99` → FrozenInstanceError raised
#□ freeze_params_to_json writes a valid JSON file to a temp path
#□ freeze_params_to_json raises ValueError if called twice to the same path
#□ load_params_from_json recovers the same values that were written
#□ DEFAULT_PARAMS.l2.confirmation_mode == "SAME_BAR"
#□ DEFAULT_PARAMS.l2_nextbar_variant.confirmation_mode == "NEXT_BAR"
#□ DEFAULT_PARAMS.baselines.stop_atr_multiplier == DEFAULT_PARAMS.l2.stop_atr_multiplier
#□ DEFAULT_PARAMS.baselines.target_atr_multiplier == DEFAULT_PARAMS.l2.target_atr_multiplier
#□ No imports from any other harness module (only stdlib: json, dataclasses, datetime, pathlib)