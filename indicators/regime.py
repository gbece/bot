# indicators/regime.py
#
# Responsibility: Daily regime classification for BTC as the macro reference asset.
#
# OUTPUT CONTRACT:
#   Returns a pd.Series with a UTC-aware DatetimeIndex (one entry per daily bar).
#   Suitable for direct consumption by data/align.py -> align_regime_labels().
#
# REGIME CLASSIFICATION ORDER (frozen, first-match-wins):
#   1. STRONG_BULL      — strong uptrend, positive momentum, normal volatility
#   2. WEAK_BULL        — above SMA200, momentum not deeply negative
#   3. HIGH_VOLATILITY  — vol_ratio spike, not already classified as bull
#   4. BEAR             — below SMA200, negative momentum
#   5. TRANSITION       — default: none of the above
#   UNDEFINED           — any required variable is NaN (warmup or data quality)
#
# HIGH_VOLATILITY DOES NOT OVERRIDE BULL REGIMES:
#   A bar satisfying STRONG_BULL or WEAK_BULL is labeled as such even if
#   vol_ratio >= high_vol_ratio_threshold. HIGH_VOLATILITY only applies when
#   NEITHER bull condition is satisfied. This is the frozen classification
#   order and must not be re-interpreted.

from __future__ import annotations

import numpy as np
import pandas as pd

from config.params import RegimeParams
from indicators.trend import compute_sma
from indicators.volatility import compute_atr


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

REGIME_UNDEFINED: str       = "UNDEFINED"
REGIME_STRONG_BULL: str     = "STRONG_BULL"
REGIME_WEAK_BULL: str       = "WEAK_BULL"
REGIME_HIGH_VOLATILITY: str = "HIGH_VOLATILITY"
REGIME_BEAR: str            = "BEAR"
REGIME_TRANSITION: str      = "TRANSITION"

# All valid regime label values. Used in tests for completeness checks.
ALL_REGIME_LABELS: frozenset[str] = frozenset({
    REGIME_UNDEFINED,
    REGIME_STRONG_BULL,
    REGIME_WEAK_BULL,
    REGIME_HIGH_VOLATILITY,
    REGIME_BEAR,
    REGIME_TRANSITION,
})

REQUIRED_COLUMNS: list[str] = ["timestamp", "high", "low", "close"]


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class RegimeInputError(Exception):
    """Structural or content validation failure for compute_regime_labels input."""


class RegimeTimezoneError(RegimeInputError):
    """'timestamp' column is not UTC-aware."""


# ---------------------------------------------------------------------------
# Internal validation
# ---------------------------------------------------------------------------

def _validate_btc_daily_df(df: pd.DataFrame) -> None:
    """
    Validate btc_daily_df for use in compute_regime_labels.

    Checks:
        - Non-empty
        - Required columns present: ['timestamp', 'high', 'low', 'close']
        - 'high', 'low', 'close' are numeric
        - 'timestamp' is UTC-aware datetime

    Args:
        df: The DataFrame to validate.

    Raises:
        RegimeInputError:    Empty; missing columns; non-numeric price columns.
        RegimeTimezoneError: 'timestamp' is not UTC-aware.
    """
    if len(df) == 0:
        raise RegimeInputError(
            "btc_daily_df is empty. "
            "Provide a non-empty daily OHLCV DataFrame."
        )

    missing = [c for c in REQUIRED_COLUMNS if c not in df.columns]
    if missing:
        raise RegimeInputError(
            f"btc_daily_df is missing required columns: {missing}. "
            f"Present columns: {list(df.columns)}."
        )

    for col in ("high", "low", "close"):
        if not pd.api.types.is_numeric_dtype(df[col]):
            raise RegimeInputError(
                f"Column '{col}' has dtype '{df[col].dtype}'. "
                "Price columns must be numeric."
            )

    ts_col = df["timestamp"]
    if not pd.api.types.is_datetime64_any_dtype(ts_col):
        raise RegimeInputError(
            f"'timestamp' column has dtype '{ts_col.dtype}', expected datetime. "
            "Parse timestamps as UTC-aware datetime before calling compute_regime_labels()."
        )
    if ts_col.dt.tz is None:
        raise RegimeTimezoneError(
            "'timestamp' column is timezone-naive. All timestamps must be UTC-aware."
        )
    tz_name = str(ts_col.dt.tz)
    if tz_name not in ("UTC", "utc", "Etc/UTC"):
        raise RegimeTimezoneError(
            f"'timestamp' timezone is '{tz_name}', expected UTC. "
            "Convert to UTC before calling compute_regime_labels()."
        )


# ---------------------------------------------------------------------------
# Main function
# ---------------------------------------------------------------------------

def compute_regime_labels(
    btc_daily_df: pd.DataFrame,
    params: RegimeParams,
) -> pd.Series:
    """
    Compute a daily regime label Series for BTC using the frozen classification rules.

    REQUIRED VARIABLES (all computed internally):
        sma_200   = SMA(close, 200)                           — macro trend reference
        sma_50    = SMA(close, 50)                            — intermediate trend
        atr_14    = ATR(high, low, close, 14)                 — daily volatility
        atr_pct   = atr_14 / close                            — normalized volatility
                    NOTE: computed but NOT used in any classification rule.
                    Included for completeness per spec. Does not affect UNDEFINED mask.
        roc_20    = (close[i] - close[i-20]) / close[i-20]   — 20-day momentum
        vol_sma   = SMA(atr_14, 60)                           — ATR smoothing baseline
        vol_ratio = atr_14 / vol_sma                          — volatility relative to norm

    CLASSIFICATION RULES (exact frozen order, first-match-wins):

        STRONG_BULL:
            close > SMA_200 * strong_bull_sma_buffer (default 1.05)
            AND close > SMA_50
            AND roc_20 > strong_bull_roc_min (default 0.10)
            AND vol_ratio < strong_bull_vol_ratio_max (default 1.5)

        WEAK_BULL:
            close > SMA_200
            AND roc_20 > weak_bull_roc_min (default -0.05)

        HIGH_VOLATILITY:
            vol_ratio >= high_vol_ratio_threshold (default 2.0)
            [Only reached if neither STRONG_BULL nor WEAK_BULL fired]

        BEAR:
            close < SMA_200
            AND roc_20 < bear_roc_max (default -0.05)

        TRANSITION (default):
            No prior condition matched.

        UNDEFINED (override):
            Any of {sma_200, sma_50, roc_20, vol_ratio} is NaN.
            Applied after classification — overrides all other labels.

    NaN COMPARISONS:
        pandas boolean comparisons involving NaN return False. This means bars
        in the warmup period will fall through all conditions to the 'TRANSITION'
        default before being overridden to 'UNDEFINED' by the NaN mask. The
        result is equivalent to what an explicit pre-check would produce.

    VOL_RATIO SMA:
        compute_sma(atr_14, vol_ratio_lookback) uses the standard rolling mean
        (including the current bar). This is correct for a normalization baseline —
        the SMA smooths the ATR series to represent its typical magnitude, not to
        compare current-bar value to prior-bars-only (which would require a shifted
        window as in volume.py).

    WARMUP DEPTHS (0-based, first valid index):
        sma_200:   index 199   (compute_sma period=200, first valid at period-1)
        sma_50:    index 49
        atr_14:    index 14    (compute_atr period=14, first valid at period)
        roc_20:    index 20    (pct_change(20), first valid at position 20)
        vol_sma:   index 73    (compute_sma(atr_14, 60): atr first valid at 14,
                                rolling(60) needs 60 non-NaN values → 14+59=73)
        vol_ratio: index 73    (derived from vol_sma)

        Dominant warmup = max(199, 49, 14, 20, 73) = 199 (sma_200).
        UNDEFINED for indices 0 through at least 199 on any real dataset.

    OUTPUT INDEX:
        UTC-aware DatetimeIndex constructed from the 'timestamp' column.
        This makes the output directly consumable by data/align.py ->
        align_regime_labels(), which requires a DatetimeIndex on the input.

    Args:
        btc_daily_df: Daily BTC OHLCV DataFrame from ValidatedOHLCV.to_dataframe().
                      Required columns: ['timestamp', 'high', 'low', 'close'].
                      'timestamp' must be UTC-aware datetime.
        params:       RegimeParams instance from config/params.py.

    Returns:
        pd.Series: Regime label strings indexed by UTC-aware DatetimeIndex.
                   Length == len(btc_daily_df).
                   Name: 'regime'.
                   All values are members of ALL_REGIME_LABELS.

    Raises:
        RegimeInputError:    Missing columns, non-numeric prices, empty DataFrame.
        RegimeTimezoneError: 'timestamp' is not UTC-aware.
    """
    _validate_btc_daily_df(btc_daily_df)

    # Extract price Series. These inherit the DataFrame's index (0-based RangeIndex
    # from ValidatedOHLCV, or whatever index the caller provides). All indicator
    # computations share this same index, ensuring consistent positional alignment.
    close: pd.Series = btc_daily_df["close"]
    high:  pd.Series = btc_daily_df["high"]
    low:   pd.Series = btc_daily_df["low"]

    # ----------------------------------------------------------------
    # Step 1: Compute all regime variables
    # ----------------------------------------------------------------

    # Trend references
    sma_200: pd.Series = compute_sma(close, params.sma_slow_period)
    # sma_200.iloc[i]: NaN for i < 199, first valid at i = 199.

    sma_50: pd.Series = compute_sma(close, params.sma_fast_period)
    # sma_50.iloc[i]: NaN for i < 49, first valid at i = 49.

    # Daily ATR
    atr_14: pd.Series = compute_atr(high, low, close, params.atr_period)
    # atr_14.iloc[i]: NaN for i < 14, first valid at i = 14.

    # ATR as percentage of close — computed per spec but not used in any rule.
    # Included for completeness. NOT included in the UNDEFINED mask.
    _atr_pct: pd.Series = atr_14 / close.where(close != 0.0, other=float("nan"))
    _atr_pct.name = "atr_pct"

    # 20-day rate of change: (close[i] - close[i-20]) / close[i-20]
    # pct_change(periods=20) produces NaN at indices 0 through 19.
    # LOOKAHEAD NOTE: pct_change(20) uses close[i-20], not any future data.
    roc_20: pd.Series = close.pct_change(periods=params.roc_period)
    roc_20.name = f"roc_{params.roc_period}"
    # roc_20.iloc[i]: NaN for i < 20, first valid at i = 20.

    # Volatility ratio: ATR normalized against its own rolling mean.
    # compute_sma(atr_14, 60): standard rolling mean including current bar.
    # This is a normalization baseline, not a prior-bars-only filter.
    vol_sma: pd.Series = compute_sma(atr_14, params.vol_ratio_lookback)
    # vol_sma.iloc[i]: first valid at i = 73 (see warmup note in docstring).

    # Guard against zero denominator. Theoretically impossible on validated data
    # (ATR is strictly positive), but prevents silent inf propagation.
    safe_vol_sma: pd.Series = vol_sma.where(vol_sma != 0.0, other=float("nan"))
    vol_ratio: pd.Series = atr_14 / safe_vol_sma
    vol_ratio.name = "vol_ratio"

    # ----------------------------------------------------------------
    # Step 2: Build boolean condition masks
    #
    # pandas comparisons involving NaN return False.
    # Bars with NaN variables will not satisfy any condition and will
    # fall to the TRANSITION default, then be overridden by the UNDEFINED
    # mask in Step 4. The net result is correct.
    # ----------------------------------------------------------------

    # RULE 1 — STRONG_BULL (all four conditions must hold)
    strong_bull_mask: pd.Series = (
        (close > sma_200 * params.strong_bull_sma_buffer)
        & (close > sma_50)
        & (roc_20 > params.strong_bull_roc_min)
        & (vol_ratio < params.strong_bull_vol_ratio_max)
    )

    # RULE 2 — WEAK_BULL
    weak_bull_mask: pd.Series = (
        (close > sma_200)
        & (roc_20 > params.weak_bull_roc_min)
    )

    # RULE 3 — HIGH_VOLATILITY
    # Only reached when neither STRONG_BULL nor WEAK_BULL fired (first-match-wins).
    high_vol_mask: pd.Series = (
        vol_ratio >= params.high_vol_ratio_threshold
    )

    # RULE 4 — BEAR
    bear_mask: pd.Series = (
        (close < sma_200)
        & (roc_20 < params.bear_roc_max)
    )

    # ----------------------------------------------------------------
    # Step 3: Apply first-match-wins classification via np.select
    #
    # np.select evaluates conditions in order and returns the first
    # matching choice. This exactly implements the frozen rule order.
    # Bars not matching any condition receive the default: TRANSITION.
    # ----------------------------------------------------------------

    conditions = [
        strong_bull_mask,    # Rule 1: checked first
        weak_bull_mask,      # Rule 2
        high_vol_mask,       # Rule 3: only fires if rules 1 and 2 both failed
        bear_mask,           # Rule 4
    ]
    choices = [
        REGIME_STRONG_BULL,
        REGIME_WEAK_BULL,
        REGIME_HIGH_VOLATILITY,
        REGIME_BEAR,
    ]

    classified_values = np.select(
        conditions,
        choices,
        default=REGIME_TRANSITION,
    )

    # ----------------------------------------------------------------
    # Step 4: Override with UNDEFINED where any required variable is NaN
    #
    # Required variables = those appearing in ANY classification rule:
    #   sma_200, sma_50, roc_20, vol_ratio.
    # atr_pct is not in any rule → not included here.
    # ----------------------------------------------------------------

    undefined_mask: pd.Series = (
        sma_200.isna()
        | sma_50.isna()
        | roc_20.isna()
        | vol_ratio.isna()
    )

    # Build label Series on the original index (0-based RangeIndex).
    labels: pd.Series = pd.Series(
        data=classified_values,
        index=close.index,
        dtype=object,
    )
    labels[undefined_mask] = REGIME_UNDEFINED
    labels.name = "regime"

    # ----------------------------------------------------------------
    # Step 5: Reconstruct output with UTC DatetimeIndex from 'timestamp'
    #
    # The 'timestamp' column values become the Series index so that
    # data/align.py -> align_regime_labels() can consume this output
    # directly (it requires a DatetimeIndex on the daily labels Series).
    #
    # pd.DatetimeIndex(series) preserves UTC timezone from a UTC-aware Series.
    # ----------------------------------------------------------------

    ts_index: pd.DatetimeIndex = pd.DatetimeIndex(btc_daily_df["timestamp"])

    return pd.Series(
        data=labels.values,
        index=ts_index,
        name="regime",
    )


# ---------------------------------------------------------------------------
# Module-level convention record (for auditability)
# ---------------------------------------------------------------------------

REGIME_CONVENTIONS: dict[str, str] = {
    "classification_order": (
        "First-match-wins: STRONG_BULL → WEAK_BULL → HIGH_VOLATILITY → BEAR → TRANSITION. "
        "UNDEFINED overrides all if any required variable is NaN."
    ),
    "high_volatility_scope": (
        "HIGH_VOLATILITY does NOT override STRONG_BULL or WEAK_BULL. "
        "It only applies when neither bull condition is satisfied."
    ),
    "undefined_variables": (
        "UNDEFINED triggered by NaN in any of: sma_200, sma_50, roc_20, vol_ratio. "
        "atr_pct is computed but not used in any rule and does not trigger UNDEFINED."
    ),
    "vol_ratio_sma_type": (
        "Standard rolling SMA (includes current bar). "
        "Not the prior-bars-only shifted window used in volume.py. "
        "Rationale: normalization baseline, not a signal filter."
    ),
    "output_index": (
        "UTC-aware DatetimeIndex from the 'timestamp' column. "
        "Not the DataFrame's RangeIndex. "
        "Required for compatibility with data/align.py."
    ),
    "dominant_warmup": (
        "Approximately index 199 (sma_200). "
        "All earlier bars are labeled UNDEFINED."
    ),
}
#```
#
#---
#
#**F. Key Design Decisions and Assumptions**
#
#**`np.select` for first-match-wins.** The alternative is a chain of `pd.Series.where` calls in reverse order. `np.select` expresses the intent more directly — the conditions list and choices list read in the exact order of the frozen rules. The one dependency it adds is `numpy`, which is already a transitive dependency of pandas and is used throughout the harness.
#
#**NaN comparisons produce `False`, not exceptions or `NaN`.** This is pandas behavior. It means warmup-period bars fail all conditions silently and fall to `TRANSITION` before the `UNDEFINED` override. The final result is indistinguishable from an explicit NaN pre-check, but the mechanism depends on this pandas behavior. It is documented explicitly.
#
#**`vol_sma` uses standard `compute_sma` (includes current bar).** This is the correct type of SMA for a normalization baseline. The spec describes `VOL_ratio = Current ATR_14_D / SMA(ATR_14_D, 60)` as a ratio of current ATR to a smoothed ATR baseline, not as a comparison to prior-only values. Using the volume.py approach (shifted window) would artificially inflate VOL_ratio at any point where ATR[i] is above the prior average — which is exactly what we want to detect, but the denominator would be off by one bar, making the threshold slightly inconsistent.
#
#**`_atr_pct` is prefixed with underscore.** It is computed per spec but not used in any rule. The underscore signals it is an internal intermediate that exists for completeness only.
#
#**Output index is `DatetimeIndex`, not `RangeIndex`.** This is the only correct choice for a Series that will be passed to `data/align.py`. `align_regime_labels` validates that its input has a `DatetimeIndex`. Returning a `RangeIndex`-indexed Series would require the caller to convert it, which is a hidden contract that would be easy to miss.
#
#---
#
#**G. Verification Checklist Before Proceeding to Step 8**
#```
#IMPORT
#□ python -c "from indicators.regime import compute_regime_labels,
#             REGIME_STRONG_BULL, REGIME_UNDEFINED, ALL_REGIME_LABELS"
#  — no errors.
#□ Only these three external imports exist in the file:
#    from config.params import RegimeParams
#    from indicators.trend import compute_sma
#    from indicators.volatility import compute_atr
#  grep for other harness imports → zero matches.
#
#VALIDATION
#□ Empty DataFrame raises RegimeInputError with "empty" in message.
#□ DataFrame missing 'close' column raises RegimeInputError listing 'close'.
#□ DataFrame with 'close' as string dtype raises RegimeInputError
#  mentioning 'close' and "numeric".
#□ DataFrame with timezone-naive 'timestamp' raises RegimeTimezoneError.
#□ DataFrame with Europe/London 'timestamp' raises RegimeTimezoneError.
#□ Valid DataFrame with UTC timestamps and required columns passes
#  validation without raising.
#
#OUTPUT INDEX TYPE
#□ result.index is a pd.DatetimeIndex (not RangeIndex).
#□ result.index.tz is not None and str(result.index.tz) in ("UTC","utc","Etc/UTC").
#□ len(result) == len(btc_daily_df).
#□ result.name == "regime".
#
#OUTPUT VALUES
#□ result.isin(ALL_REGIME_LABELS).all() == True
#  (no label value outside the defined set).
#
#UNDEFINED WARMUP
#□ A DataFrame with 250 daily rows (sufficient for sma_200 at index 199):
#  result.iloc[0:200].eq(REGIME_UNDEFINED).all() == True
#  (first 200 bars are UNDEFINED due to sma_200 warmup).
#  pd.isna(result.iloc[199]) == False  (value is 'UNDEFINED', not NaN).
#
#FIRST-MATCH-WINS — STRONG_BULL TAKES PRIORITY OVER HIGH_VOLATILITY
#□ Construct a bar where:
#    close > sma_200 * 1.05, close > sma_50, roc_20 > 0.10,
#    vol_ratio = 3.0  (>= 2.0 → would be HIGH_VOLATILITY if not first-match)
#  Expected label: STRONG_BULL (not HIGH_VOLATILITY).
#
#FIRST-MATCH-WINS — WEAK_BULL TAKES PRIORITY OVER HIGH_VOLATILITY
#□ Construct a bar where:
#    close > sma_200, roc_20 > -0.05 (WEAK_BULL conditions met),
#    vol_ratio = 2.5  (would be HIGH_VOLATILITY)
#  Expected label: WEAK_BULL (not HIGH_VOLATILITY).
#
#FIRST-MATCH-WINS — HIGH_VOLATILITY APPLIES WHEN BULL CONDITIONS FAIL
#□ Construct a bar where:
#    close < sma_200 (STRONG_BULL and WEAK_BULL both fail),
#    roc_20 = 0.0    (BEAR fails: roc_20 not < -0.05),
#    vol_ratio = 2.5 (>= threshold)
#  Expected label: HIGH_VOLATILITY.
#
#BEAR CLASSIFICATION
#□ Bar where close < sma_200 AND roc_20 < -0.05 AND vol_ratio < 2.0:
#  Expected label: BEAR.
#
#TRANSITION (DEFAULT)
#□ Bar where close < sma_200 AND roc_20 = -0.02 (not < -0.05) AND vol_ratio < 2.0:
#  (BEAR fails roc condition, HIGH_VOLATILITY fails vol condition)
#  Expected label: TRANSITION.
#
#UNDEFINED OVERRIDE
#□ A bar where sma_200 is NaN but all other indicators would produce WEAK_BULL:
#  Expected label: UNDEFINED (NaN override supersedes classification).
#□ A bar where vol_ratio is NaN but sma_200/sma_50/roc_20 are valid:
#  Expected label: UNDEFINED (vol_ratio.isna() triggers override).
#
#RESULT IS STRING, NOT NaN
#□ result.isna().any() == False
#  (All values are strings — NaN warmup bars get 'UNDEFINED', not float NaN).
#
#COMPLETE PIPELINE TEST
#□ Build a synthetic 300-row daily DataFrame with valid OHLCV data
#  spanning clear bull and bear periods.
#  Run compute_regime_labels(df, DEFAULT_PARAMS.regime).
#  Verify:
#    - First ~200 bars are all 'UNDEFINED'
#    - At least one of each non-UNDEFINED label appears
#    - Output index matches df['timestamp'] values
#    - Output is passable directly to align_regime_labels() without error
#
#REGIME_CONVENTIONS ACCESSIBLE
#□ from indicators.regime import REGIME_CONVENTIONS
#  REGIME_CONVENTIONS["classification_order"] is a non-empty string.