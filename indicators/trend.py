# indicators/trend.py
#
# Responsibility: EMA, SMA, and EMA slope (boolean direction) computation.
#
# LOOKAHEAD CONVENTION (enforced throughout this module):
#   indicator.iloc[i] is computed from series.iloc[0 : i+1] inclusive.
#   It represents the value available after bar i closes.
#   An entry at bar i's close correctly uses indicator.iloc[i].
#   Using indicator.iloc[i+1] for a decision at bar i is lookahead.
#
#   This convention is preserved because:
#     - pandas rolling().mean() at position i uses values [i-period+1 : i+1]
#     - pandas ewm() at position i uses values [0 : i+1]
#     - Neither function is shifted in this module.
#   No .shift() is applied to any output of this module.

from __future__ import annotations

import pandas as pd


# ---------------------------------------------------------------------------
# Input validation helpers
# ---------------------------------------------------------------------------

def _validate_series(series: pd.Series, name: str) -> None:
    """
    Verify that a Series is non-empty and numeric.

    Only checks structural properties needed before computing an indicator.
    Does not assert that the series has enough elements for any specific
    period — that constraint is expressed by the NaN warmup convention.

    Args:
        series: The Series to validate.
        name:   A descriptive name used in error messages.

    Raises:
        TypeError:  series contains non-numeric data.
        ValueError: series is empty.
    """
    if len(series) == 0:
        raise ValueError(
            f"'{name}' is empty. "
            "Provide a non-empty Series before calling an indicator function."
        )
    if not pd.api.types.is_numeric_dtype(series):
        raise TypeError(
            f"'{name}' has dtype '{series.dtype}'. "
            "Indicator functions require a numeric Series."
        )


def _validate_period(period: int, name: str) -> None:
    """
    Verify that a period parameter is a plain Python int and >= 1.

    BOOL REJECTION:
        bool is a subclass of int in Python, so isinstance(True, int) is True.
        A boolean passed as a period is always a programming error, not a
        valid period-1 or period-0 request. bool inputs are rejected
        explicitly before the int check.

    NUMPY INTEGER TYPES:
        numpy integer types (np.int64, np.int32, etc.) are not accepted.
        All period values in this harness originate from config/params.py
        dataclasses, which define them as Python int literals. If a caller
        holds a numpy integer, they must convert it with int() at the call
        site. This avoids importing numpy into this module solely for a
        type check that the harness never requires.

    Args:
        period: The period value to validate.
        name:   A descriptive name used in error messages.

    Raises:
        TypeError:  period is a bool, not an int, or is any other non-int type.
        ValueError: period is a valid int but less than 1.
    """
    # Check bool before int: bool is a subclass of int, so the int check
    # alone would silently accept True (==1) and False (==0).
    if isinstance(period, bool):
        raise TypeError(
            f"'{name}' must be a plain Python int, got bool ({period!r}). "
            "A boolean passed as a period is a programming error."
        )
    if not isinstance(period, int):
        raise TypeError(
            f"'{name}' must be a plain Python int, "
            f"got {type(period).__name__} ({period!r}). "
            "If you have a numpy integer, convert it with int() at the call site."
        )
    if period < 1:
        raise ValueError(
            f"'{name}' must be >= 1, got {period}."
        )


# ---------------------------------------------------------------------------
# EMA
# ---------------------------------------------------------------------------

def compute_ema(series: pd.Series, period: int) -> pd.Series:
    """
    Compute the Exponential Moving Average using the standard recursive formula.

    Formula:
        alpha  = 2 / (period + 1)
        EMA[0] = series[0]              (initialisation, masked as NaN — see below)
        EMA[i] = alpha * series[i] + (1 - alpha) * EMA[i-1]

    WHY adjust=False:
        pandas ewm(adjust=True) uses a weighted-sum correction that assigns
        different effective weights to historical observations than the
        recursive formula above. adjust=False uses the standard recursive
        definition implemented by all major trading platforms and charting
        tools. The L2 strategy's EMA(21) is specified in that context.

    WARMUP HANDLING:
        min_periods=period is passed to ewm(). Positions 0 through period-2
        are set to NaN by pandas. The first valid EMA value is at index
        period-1 (0-based). Callers must check for NaN before using any value.

    LOOKAHEAD GUARANTEE:
        The output is not shifted. output.iloc[i] is computed from
        series.iloc[0 : i+1]. It is the EMA value available after bar i
        closes and is safe to use in an entry decision at bar i's close.

    Args:
        series: Numeric price Series. Typically the 'close' column of a
                validated OHLCV DataFrame. Must be non-empty.
        period: EMA span (e.g. 21 for EMA-21). Must be a plain Python int >= 1.

    Returns:
        pd.Series: EMA values with the same index as series.
                   NaN for indices 0 through period-2.
                   First valid value at index period-1.
                   Name set to 'ema_{period}'.

    Raises:
        TypeError:  series is not numeric; period is bool or non-int.
        ValueError: series is empty; period < 1.
    """
    _validate_series(series, "series")
    _validate_period(period, "period")

    ema = series.ewm(
        span=period,
        adjust=False,        # Recursive formula — see docstring above.
        min_periods=period,  # NaN for the first period-1 positions.
    ).mean()

    ema.name = f"ema_{period}"
    return ema


# ---------------------------------------------------------------------------
# SMA
# ---------------------------------------------------------------------------

def compute_sma(series: pd.Series, period: int) -> pd.Series:
    """
    Compute the Simple Moving Average using a fixed rolling window.

    Formula:
        SMA[i] = mean(series[i-period+1 : i+1])
               = NaN if i < period - 1

    WARMUP HANDLING:
        min_periods=period is passed to rolling(). Positions 0 through
        period-2 are NaN. First valid value at index period-1.
        Matches compute_ema()'s warmup convention exactly.

    LOOKAHEAD GUARANTEE:
        The output is not shifted. output.iloc[i] uses only
        series.iloc[i-period+1 : i+1] — no future data.

    Args:
        series: Numeric price Series. Must be non-empty.
        period: Rolling window size (e.g. 200 for SMA-200).
                Must be a plain Python int >= 1.

    Returns:
        pd.Series: SMA values with the same index as series.
                   NaN for indices 0 through period-2.
                   First valid value at index period-1.
                   Name set to 'sma_{period}'.

    Raises:
        TypeError:  series is not numeric; period is bool or non-int.
        ValueError: series is empty; period < 1.
    """
    _validate_series(series, "series")
    _validate_period(period, "period")

    sma = series.rolling(
        window=period,
        min_periods=period,  # NaN for the first period-1 positions.
    ).mean()

    sma.name = f"sma_{period}"
    return sma


# ---------------------------------------------------------------------------
# EMA slope (boolean direction indicator)
# ---------------------------------------------------------------------------

def compute_ema_slope(ema_series: pd.Series, lookback_bars: int) -> pd.Series:
    """
    Compute a boolean direction indicator: True if EMA[i] > EMA[i - lookback_bars].

    WHAT THIS FUNCTION COMPUTES:
        This is a boolean direction indicator, not a numeric gradient or rate
        of change. It answers: "Is the EMA strictly higher now than it was
        lookback_bars ago?" The name 'slope' matches the strategy spec
        language ("EMA slope positive") and refers to direction, not magnitude.

    PURPOSE IN L2 STRATEGY:
        Used to confirm that the 21-period EMA is rising at the time of an
        EMA touch signal. With lookback_bars=3 on 4H data, this checks that
        EMA[i] > EMA[i-3] (the EMA has risen over the prior 12 hours).

    RETURN VALUES:
        True  — EMA is strictly higher than it was lookback_bars bars ago.
        False — EMA is flat or lower than it was lookback_bars bars ago.
        pd.NA — Either EMA[i] or EMA[i - lookback_bars] is NaN. The direction
                cannot be determined. Callers MUST check pd.isna() before use.

    WHY pd.NA AND NOT False FOR NON-COMPUTABLE POSITIONS:
        pandas comparison (ema > shifted) returns False — not NaN — when
        either operand is NaN. If this raw result were returned, a caller
        checking `if not slope_value` could not distinguish "EMA is flat or
        falling" (genuine False, a valid signal rejection) from "EMA is in
        its warmup period" (pd.NA, a data availability issue that should
        never influence a signal decision). Returning pd.NA makes the
        distinction structurally explicit and forces callers to handle it.

    LOOKAHEAD GUARANTEE:
        output.iloc[i] = (ema_series.iloc[i] > ema_series.iloc[i - lookback_bars])
        Only values at index i and earlier are used. No future data accessed.

    RETURN DTYPE:
        object (mixed True / False / pd.NA). Use pd.isna() to test for
        non-computable positions before casting to bool.

    Args:
        ema_series:    Numeric Series, typically the output of compute_ema().
                       Must be non-empty.
        lookback_bars: Number of bars to look back for direction comparison.
                       Must be a plain Python int >= 1.
                       With lookback_bars=3 on 4H data, the window is 12 hours.

    Returns:
        pd.Series: object dtype. Values are True, False, or pd.NA.
                   pd.NA for indices 0 through lookback_bars-1 and any
                   position where ema_series itself is NaN.
                   Name set to 'ema_slope_gt_{lookback_bars}bars'.

    Raises:
        TypeError:  ema_series is not numeric; lookback_bars is bool or non-int.
        ValueError: ema_series is empty; lookback_bars < 1.
    """
    _validate_series(ema_series, "ema_series")
    _validate_period(lookback_bars, "lookback_bars")

    # shifted.iloc[i] = ema_series.iloc[i - lookback_bars]
    # shifted.iloc[0] through shifted.iloc[lookback_bars-1] are NaN.
    shifted = ema_series.shift(lookback_bars)

    # Raw boolean comparison. pandas returns False (not NaN) where either
    # operand is NaN — this is incorrect for our contract (see docstring).
    is_rising_raw = ema_series > shifted

    # Positions where the direction cannot be meaningfully determined:
    # either the current EMA or the lookback EMA is NaN.
    not_computable: pd.Series = ema_series.isna() | shifted.isna()

    # Build object-dtype Series to hold True, False, and pd.NA simultaneously.
    # .astype(object) creates a new Series — not a view of is_rising_raw.
    result: pd.Series = is_rising_raw.astype(object)

    # Overwrite non-computable positions with pd.NA.
    result.loc[not_computable] = pd.NA

    result.name = f"ema_slope_gt_{lookback_bars}bars"
    return result


# ---------------------------------------------------------------------------
# Module-level convention record (for auditability)
# ---------------------------------------------------------------------------

INDICATOR_CONVENTIONS: dict[str, str] = {
    "lookahead_rule": (
        "indicator.iloc[i] is computed from series.iloc[0:i+1]. "
        "Available after bar i closes. No .shift() applied to any output."
    ),
    "warmup_rule": (
        "First valid value at index period-1 (0-based). "
        "Indices 0 through period-2 are NaN."
    ),
    "ema_method": "ewm(span=period, adjust=False, min_periods=period).mean()",
    "sma_method": "rolling(window=period, min_periods=period).mean()",
    "slope_return_type": (
        "object dtype: True (rising), False (flat or falling), pd.NA (not computable). "
        "Callers must check pd.isna() before using slope values."
    ),
}
#```
#
#---
#
#**C. Verification Checklist**
#```
#IMPORT
#□ python -c "from indicators.trend import compute_ema, compute_sma,
#             compute_ema_slope, INDICATOR_CONVENTIONS" — no errors.
#□ grep for harness module imports in indicators/trend.py → zero matches.
#
#_validate_period — BOOL REJECTION
#□ _validate_period(True, "period") raises TypeError with "bool" in message.
#□ _validate_period(False, "period") raises TypeError with "bool" in message.
#□ _validate_period(1, "period") passes without raising.
#□ _validate_period(21, "period") passes without raising.
#
#_validate_period — TYPE REJECTION
#□ _validate_period(21.0, "period") raises TypeError with "float" in message.
#□ _validate_period("21", "period") raises TypeError with "str" in message.
#□ _validate_period(None, "period") raises TypeError.
#
#_validate_period — VALUE REJECTION
#□ _validate_period(0, "period") raises ValueError ("must be >= 1").
#□ _validate_period(-5, "period") raises ValueError.
#
#compute_ema — WARMUP
#□ result = compute_ema(pd.Series(range(30), dtype=float), period=21)
#  result.iloc[0:20].isna().all() == True   (indices 0–19 are NaN)
#  pd.isna(result.iloc[20]) == False        (first valid value at index 20)
#
#compute_ema — CORRECTNESS (manual pre-calculation, period=3, alpha=0.5)
#  series = pd.Series([100.0, 102.0, 101.0, 103.0, 105.0])
#  Internal EMA (before min_periods masking):
#    EMA[0] = 100.0
#    EMA[1] = 0.5 * 102.0 + 0.5 * 100.0 = 101.0
#    EMA[2] = 0.5 * 101.0 + 0.5 * 101.0 = 101.0  ← first valid (index 2)
#    EMA[3] = 0.5 * 103.0 + 0.5 * 101.0 = 102.0
#    EMA[4] = 0.5 * 105.0 + 0.5 * 102.0 = 103.5
#□ result.iloc[0] is NaN
#□ result.iloc[1] is NaN
#□ result.iloc[2] == 101.0
#□ result.iloc[3] == 102.0
#□ result.iloc[4] == 103.5
#□ result.name == "ema_3"
#
#compute_ema — LOOKAHEAD PROPERTY
#□ series = pd.Series(range(20), dtype=float)
#  full = compute_ema(series, 5)
#  partial = compute_ema(series.iloc[:10], 5)
#  full.iloc[9] == partial.iloc[9]
#  (Future bars do not change past EMA values — no lookahead in the formula.)
#
#compute_sma — WARMUP AND CORRECTNESS
#□ result = compute_sma(pd.Series(range(205), dtype=float), period=200)
#  result.iloc[0:199].isna().all() == True
#  pd.isna(result.iloc[199]) == False
#  result.iloc[199] == sum(range(0, 200)) / 200 == 99.5
#□ result.name == "sma_200"
#
#compute_ema_slope — PRE-CALCULATED EXPECTED VALUES
#  ema = pd.Series([float("nan"), float("nan"), 100.0, 101.0, 102.0, 101.5])
#  slope = compute_ema_slope(ema, lookback_bars=2)
#
#  Index | ema[i] | shifted[i]=ema[i-2] | not_computable | expected
#  ──────┼────────┼─────────────────────┼────────────────┼─────────
#    0   | NaN    | NaN                 | True           | pd.NA
#    1   | NaN    | NaN                 | True           | pd.NA
#    2   | 100.0  | ema[0]=NaN          | True           | pd.NA
#    3   | 101.0  | ema[1]=NaN          | True           | pd.NA
#    4   | 102.0  | ema[2]=100.0        | False          | True  (102.0 > 100.0)
#    5   | 101.5  | ema[3]=101.0        | False          | True  (101.5 > 101.0)
#
#□ pd.isna(slope.iloc[0]) == True
#□ pd.isna(slope.iloc[1]) == True
#□ pd.isna(slope.iloc[2]) == True
#□ pd.isna(slope.iloc[3]) == True
#□ slope.iloc[4] == True
#□ slope.iloc[5] == True
#
#compute_ema_slope — FLAT EMA RETURNS FALSE (not pd.NA)
#  ema_flat = pd.Series([float("nan"), float("nan"), 100.0, 100.0, 100.0])
#  slope_flat = compute_ema_slope(ema_flat, lookback_bars=2)
#  shifted[4] = ema_flat[2] = 100.0
#□ slope_flat.iloc[4] == False    (100.0 > 100.0 is False — flat, not rising)
#□ pd.isna(slope_flat.iloc[4]) == False
#
#compute_ema_slope — pd.NA IS NOT False
#□ slope = compute_ema_slope(
#    pd.Series([float("nan"), float("nan"), 100.0, 101.0]), lookback_bars=2)
#  assert slope.iloc[2] is pd.NA     (not False, not float NaN)
#
#compute_ema_slope — DTYPE
#□ slope.dtype == object
#□ type(slope.iloc[4]) == bool     (valid positions are Python booleans)
#□ slope.iloc[2] is pd.NA          (invalid positions are pd.NA)
#
#NO SIDE EFFECTS
#□ Original Series passed to compute_ema, compute_sma, compute_ema_slope
#  is unmodified after each call (verify .values or .equals before/after).