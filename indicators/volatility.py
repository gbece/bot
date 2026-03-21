# indicators/volatility.py
#
# Responsibility: ATR (Average True Range) computation.
#
# LOOKAHEAD CONVENTION (enforced throughout this module):
#   output.iloc[i] is computed from data[0 : i+1] inclusive.
#   It represents the value available after bar i closes.
#   An entry at bar i's close correctly uses output.iloc[i].
#   No .shift() is applied to any output of this module.
#
# ATR WARMUP NOTE:
#   ATR warmup is `period` bars (not `period-1` as for EMA/SMA).
#   Reason: True Range at index 0 is NaN (no prior close available).
#   The first valid TR is at index 1. The ewm smoother with
#   min_periods=period requires `period` non-NaN TR observations:
#   TR[1] through TR[period]. Therefore:
#     NaN at indices 0 through period-1.
#     First valid ATR at index period.

from __future__ import annotations

import pandas as pd


# ---------------------------------------------------------------------------
# Input validation helpers
# ---------------------------------------------------------------------------

def _validate_price_series(series: pd.Series, name: str) -> None:
    """
    Verify that a price Series is non-empty and numeric.

    Does not check length or index consistency against other Series —
    that is handled by _validate_equal_length_and_index().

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
        A boolean passed as a period is always a programming error. bool inputs
        are rejected explicitly before the int check.

    NUMPY INTEGER TYPES:
        Not accepted. All period values in this harness originate from
        config/params.py dataclasses, which define them as Python int literals.
        Callers holding a numpy integer must convert with int() at the call site.

    Args:
        period: The period value to validate.
        name:   A descriptive name used in error messages.

    Raises:
        TypeError:  period is a bool, or any other non-int type.
        ValueError: period is a valid int but less than 1.
    """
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


def _validate_equal_length_and_index(
    high: pd.Series,
    low: pd.Series,
    close: pd.Series,
) -> None:
    """
    Verify that high, low, and close have equal length and identical indices.

    Length equality alone is insufficient: pandas arithmetic aligns on index
    labels, so two same-length Series with different indices produce NaN-filled
    results rather than raising an error. Both checks are required.

    Args:
        high:  High price Series.
        low:   Low price Series.
        close: Close price Series.

    Raises:
        ValueError: Any pair has different length or non-identical index.
    """
    if len(high) != len(low) or len(high) != len(close):
        raise ValueError(
            f"'high', 'low', and 'close' must have equal length. "
            f"Got: high={len(high)}, low={len(low)}, close={len(close)}."
        )

    # high.index.equals() returns True only when all labels match in order.
    # Checking high vs low and high vs close transitively covers low vs close.
    if not high.index.equals(low.index):
        raise ValueError(
            "'high' and 'low' have different indices. "
            "All three Series must share the same index before computing ATR."
        )
    if not high.index.equals(close.index):
        raise ValueError(
            "'high' and 'close' have different indices. "
            "All three Series must share the same index before computing ATR."
        )


# ---------------------------------------------------------------------------
# True Range (internal)
# ---------------------------------------------------------------------------

def _compute_true_range(
    high: pd.Series,
    low: pd.Series,
    close: pd.Series,
) -> pd.Series:
    """
    Compute the True Range series using the standard three-term definition.

    Formula:
        TR[i] = max(
            high[i] - low[i],
            |high[i] - close[i-1]|,
            |low[i]  - close[i-1]|
        )
        TR[0] = NaN  (no prior close available)

    WHY skipna=False IN THE ROW MAX:
        At index 0, prior_close is NaN (result of close.shift(1)). Two of
        the three terms are therefore NaN. With the default skipna=True,
        pd.DataFrame.max(axis=1) would return high[0] - low[0], silently
        treating index 0 as having a valid TR. This is incorrect — without
        a prior close the True Range is undefined. skipna=False ensures that
        any NaN in a row propagates to the row maximum, correctly producing
        TR[0] = NaN.

        Data gaps within the series also produce NaN in prior_close at the
        first bar after the gap, yielding NaN TR at that position. This NaN
        propagates to the ATR output (see compute_atr), making the gap
        visible rather than silently absorbed.

    LOOKAHEAD GUARANTEE:
        prior_close = close.shift(1), so prior_close.iloc[i] = close.iloc[i-1].
        TR[i] uses only data available after bar i closes. No future data.

    Args:
        high:  High price Series. Must already be validated.
        low:   Low price Series. Must already be validated.
        close: Close price Series. Must already be validated.

    Returns:
        pd.Series: True Range values with the same index as inputs.
                   NaN at index 0. Valid values from index 1 onward,
                   unless a data gap produces an additional NaN.
    """
    # prior_close.iloc[i] = close.iloc[i-1]; NaN at position 0.
    # LOOKAHEAD NOTE: .shift(1) shifts values forward by one position —
    # no future data is accessed. This is a standard look-behind operation.
    prior_close: pd.Series = close.shift(1)

    term_hl: pd.Series = high - low                   # High - Low
    term_hc: pd.Series = (high - prior_close).abs()  # |High - Prior Close|
    term_lc: pd.Series = (low  - prior_close).abs()  # |Low  - Prior Close|

    # Stack into a DataFrame for unambiguous row-wise max.
    # skipna=False: NaN in any term propagates to the row maximum.
    # This affects index 0 (prior_close=NaN) and any gap-adjacent bar.
    tr_df = pd.concat(
        [term_hl, term_hc, term_lc],
        axis=1,
        keys=["hl", "hc", "lc"],
    )
    tr: pd.Series = tr_df.max(axis=1, skipna=False)
    tr.name = "true_range"
    return tr


# ---------------------------------------------------------------------------
# ATR (public)
# ---------------------------------------------------------------------------

def compute_atr(
    high: pd.Series,
    low: pd.Series,
    close: pd.Series,
    period: int,
) -> pd.Series:
    """
    Compute the Average True Range using Wilder-style exponential smoothing.

    TRUE RANGE:
        TR[i] = max(high[i]-low[i], |high[i]-close[i-1]|, |low[i]-close[i-1]|)
        TR[0] = NaN (no prior close — see _compute_true_range docstring).

    SMOOTHING — pandas ewm(alpha=1/period, adjust=False, min_periods=period):

        This applies the following recursive formula:
            alpha      = 1 / period
            ATR_int[k] = TR[k]                              (at first non-NaN TR)
            ATR_int[i] = alpha * TR[i] + (1-alpha) * ATR_int[i-1]

        min_periods=period causes NaN output until `period` non-NaN TR
        observations have accumulated.

        INITIALIZATION DIFFERENCE FROM TRADITIONAL WILDER:
            Traditional Wilder initialization sets the first ATR as the
            simple mean of the first `period` TR values, then begins the
            recursive formula. This implementation instead initializes
            the ewm recursion from the first non-NaN TR observation directly
            (ATR_int[first_valid] = TR[first_valid]) and runs the recursion
            from there. The first visible ATR output (at index `period`) is
            therefore NOT a simple average — it is the result of `period`
            recursive applications starting from TR[1].

            The two approaches converge over time as the influence of the
            initialization diminishes, but produce different values around
            the warmup boundary. Do not assume this output matches the ATR
            series of any specific charting platform without verification.

        NaN HANDLING — ignore_na=False (pandas default):
            This is the stricter setting appropriate for a research harness.
            With ignore_na=False, a NaN TR value (at index 0 or at a gap
            position) produces a NaN ATR output at that position, and the
            internal ewm state is not updated. The smoother resumes from
            its last valid state for subsequent non-NaN TR values.

            This makes data gaps visible as NaN ATR values rather than
            silently absorbing them. A gap should be observable contamination,
            not a hidden skip.

            With ignore_na=True (not used), NaN TR values would be skipped
            entirely and the output would have no gap at that position —
            acceptable only if gap-adjacent bars are proven clean, which
            cannot be guaranteed in general.

    WARMUP:
        TR[0] = NaN → first valid TR at index 1.
        min_periods=period counts non-NaN TR observations: TR[1]...TR[period].
        Therefore:
            NaN at indices 0 through period-1.
            First valid ATR at index period.

        This is one bar later than compute_ema/compute_sma of the same period.
        Callers must account for this when setting the harness warmup guard.

    LOOKAHEAD GUARANTEE:
        output.iloc[i] is computed from high[0:i+1], low[0:i+1], close[0:i+1].
        No future data. No .shift() applied to the output.

    Args:
        high:   High price Series. Non-empty, numeric, same index as low/close.
        low:    Low price Series.  Non-empty, numeric, same index as high/close.
        close:  Close price Series. Non-empty, numeric, same index as high/low.
        period: Smoothing period (e.g. 14 for ATR-14).
                Must be a plain Python int >= 1.

    Returns:
        pd.Series: ATR values with the same index as the input Series.
                   NaN at indices 0 through period-1.
                   First valid value at index period.
                   Name set to 'atr_{period}'.

    Raises:
        TypeError:  Any Series is non-numeric; period is bool or non-int.
        ValueError: Any Series is empty; lengths or indices differ; period < 1.
    """
    _validate_price_series(high,  "high")
    _validate_price_series(low,   "low")
    _validate_price_series(close, "close")
    _validate_equal_length_and_index(high, low, close)
    _validate_period(period, "period")

    tr: pd.Series = _compute_true_range(high, low, close)

    # ewm parameters:
    #   alpha=1/period: Wilder-style decay rate.
    #   adjust=False:   recursive formula (same rationale as in trend.py).
    #   min_periods=period: NaN output until `period` non-NaN TR values seen.
    #   ignore_na=False (default, not stated explicitly):
    #       NaN inputs produce NaN output and do not update the ewm state.
    #       Stricter and more transparent for a research harness.
    atr: pd.Series = tr.ewm(
        alpha=1.0 / period,
        adjust=False,
        min_periods=period,
    ).mean()

    atr.name = f"atr_{period}"
    return atr


# ---------------------------------------------------------------------------
# Module-level convention record (for auditability)
# ---------------------------------------------------------------------------

VOLATILITY_CONVENTIONS: dict[str, str] = {
    "lookahead_rule": (
        "output.iloc[i] is computed from data[0:i+1]. "
        "Available after bar i closes. No .shift() applied to any output."
    ),
    "true_range_definition": (
        "max(high-low, |high-prior_close|, |low-prior_close|) with skipna=False. "
        "TR[0] = NaN (no prior close at index 0). "
        "Gap-adjacent bars also produce NaN TR."
    ),
    "atr_smoothing_method": (
        "pandas ewm(alpha=1/period, adjust=False, min_periods=period). "
        "Recursive formula: ATR[i] = (1/period)*TR[i] + (1-1/period)*ATR[i-1]. "
        "Initialized from the first non-NaN TR observation, not from a simple average. "
        "ignore_na=False (default): NaN TR produces NaN ATR, ewm state not updated."
    ),
    "atr_warmup_rule": (
        "NaN at indices 0 through period-1. "
        "First valid ATR at index period (one bar later than EMA/SMA of same period). "
        "Reason: TR[0]=NaN, so `period` valid TRs begin at index 1."
    ),
    "initialization_note": (
        "This implementation does NOT use traditional Wilder initialization "
        "(simple mean of first `period` TR values). It uses pandas ewm "
        "initialization from the first non-NaN TR observation. Values converge "
        "over time but differ near the warmup boundary. Do not assume output "
        "matches any specific charting platform without independent verification."
    ),
}
#```
#
#---
#
#**C. Verification Checklist**
#```
#IMPORT
#□ python -c "from indicators.volatility import compute_atr" — no errors.
#□ grep for harness module imports in indicators/volatility.py → zero matches.
#□ The string "ignore_na=True" does not appear anywhere in the file.
#
#_validate_period — BOOL AND TYPE REJECTION
#□ compute_atr(h, l, c, True)  raises TypeError with "bool" in message.
#□ compute_atr(h, l, c, False) raises TypeError with "bool" in message.
#□ compute_atr(h, l, c, 14.0) raises TypeError with "float" in message.
#□ compute_atr(h, l, c, 0)    raises ValueError ("must be >= 1").
#□ compute_atr(h, l, c, 14)   passes validation.
#
#_validate_equal_length_and_index
#□ high=[1,2,3], low=[1,2], close=[1,2,3] → ValueError mentioning lengths.
#□ high and low same length but different index → ValueError mentioning indices.
#□ All three same length and same 0-based index → no exception.
#
#_compute_true_range — TR[0] IS NaN WITH skipna=False
#□ Any valid 5-row input:
#  tr = _compute_true_range(high, low, close)
#  pd.isna(tr.iloc[0]) == True
#  pd.isna(tr.iloc[1]) == False  (no gap at row 1)
#
#_compute_true_range — skipna=False VERSUS skipna=True CONTRAST
#□ Construct a 2-row input where high[0]=110, low[0]=105, close[0]=108.
#  With skipna=False: tr.iloc[0] is NaN (two terms are NaN due to no prior close).
#  Confirm: tr.iloc[0] is NaN, not 5.0 (which skipna=True would return).
#
#_compute_true_range — CORRECTNESS (pre-calculated)
#  high  = pd.Series([110.0, 115.0, 112.0])
#  low   = pd.Series([105.0, 108.0, 106.0])
#  close = pd.Series([108.0, 113.0, 109.0])
#
#  TR[0]: prior_close=NaN → two terms are NaN → skipna=False → NaN
#  TR[1]: prior_close=108.0
#    term_hl = 115 - 108 = 7
#    term_hc = |115 - 108| = 7
#    term_lc = |108 - 108| = 0
#    TR[1] = max(7, 7, 0) = 7.0
#  TR[2]: prior_close=113.0
#    term_hl = 112 - 106 = 6
#    term_hc = |112 - 113| = 1
#    term_lc = |106 - 113| = 7
#    TR[2] = max(6, 1, 7) = 7.0
#
#□ tr.iloc[0] is NaN
#□ tr.iloc[1] == 7.0
#□ tr.iloc[2] == 7.0
#
#compute_atr — WARMUP (period=14)
#□ Build a 30-row valid input (no gaps, monotone close).
#  atr = compute_atr(high, low, close, period=14)
#  atr.iloc[0:14].isna().all() == True   (indices 0 through 13 are NaN)
#  pd.isna(atr.iloc[13]) == True         (index 13 = period-1, still NaN)
#  pd.isna(atr.iloc[14]) == False        (index 14 = period, first valid)
#
#compute_atr — CORRECTNESS (period=2, pre-calculated)
#  Build inputs producing TR = [NaN, 7.0, 7.0, 5.0].
#  alpha = 1/2 = 0.5, min_periods=2, ignore_na=False.
#
#  pandas ewm recursion (adjust=False):
#    Index 0: TR=NaN  → output=NaN, ewm state not initialized.
#    Index 1: TR=7.0  → ewm state initializes to 7.0. Non-NaN count=1.
#                        1 < min_periods=2 → output=NaN.
#    Index 2: TR=7.0  → ewm = 0.5*7.0 + 0.5*7.0 = 7.0. Non-NaN count=2.
#                        2 >= min_periods=2 → output=7.0.
#    Index 3: TR=5.0  → ewm = 0.5*5.0 + 0.5*7.0 = 6.0. output=6.0.
#
#□ atr.iloc[0] is NaN
#□ atr.iloc[1] is NaN
#□ atr.iloc[2] == 7.0
#□ atr.iloc[3] == 6.0
#□ atr.name == "atr_2"
#
#compute_atr — NaN CONTAMINATION AT GAP POSITIONS (ignore_na=False behavior)
#□ Construct a 20-row input where a gap causes prior_close to be NaN
#  at index 10 (TR[10] = NaN).
#  atr = compute_atr(high, low, close, period=5)
#  pd.isna(atr.iloc[10]) == True    (NaN TR propagates to NaN ATR)
#  pd.isna(atr.iloc[11]) == False   (smoother recovers from last valid state)
#
#  This confirms ignore_na=False: gap is visible as NaN, not silently absorbed.
#
#compute_atr — INITIALIZATION IS NOT A SIMPLE MEAN
#□ For period=3, the first valid ATR at index 3 should NOT equal
#  mean(TR[1], TR[2], TR[3]). It is the result of 3 recursive applications
#  starting from TR[1]. Verify this numerically with a concrete input where
#  TR values are not all equal (non-equal TRs expose the difference).
#
#  Example: TR = [NaN, 10.0, 4.0, 7.0], period=3, alpha=1/3.
#    ewm state at index 1: 10.0 (initialization from first non-NaN)
#    ewm state at index 2: (1/3)*4.0 + (2/3)*10.0 = 1.333 + 6.667 = 8.0
#    ewm state at index 3: (1/3)*7.0 + (2/3)*8.0  = 2.333 + 5.333 = 7.667
#    First valid output (min_periods=3 met): ATR[3] ≈ 7.667
#
#  Simple mean of TR[1:4] = mean(10.0, 4.0, 7.0) = 7.0  ← different.
#
#□ atr.iloc[3] ≈ 7.667  (not 7.0 — confirms pandas ewm initialization,
#                          not traditional Wilder initialization)
#
#compute_atr — ATR IS NON-NEGATIVE
#□ atr.dropna().ge(0).all() == True
#
#compute_atr — LOOKAHEAD PROPERTY
#□ full    = compute_atr(high, low, close, 14)
#  partial = compute_atr(high.iloc[:20], low.iloc[:20], close.iloc[:20], 14)
#  abs(full.iloc[19] - partial.iloc[19]) < 1e-10
#  (Future bars must not change past ATR values.)
#
#compute_atr — SAME INDEX AS INPUT
#□ atr.index.equals(high.index) == True
#
#compute_atr — NAME
#□ compute_atr(h, l, c, 14).name == "atr_14"
#□ compute_atr(h, l, c, 7).name  == "atr_7"
#
#NO SIDE EFFECTS
#□ high, low, close Series are unmodified after compute_atr() returns.
#
#PLATFORM EQUIVALENCE CLAIM ABSENT
#□ The words "TradingView" and "MetaTrader" do not appear in the file.
#□ The phrase "all major charting platforms" does not appear in the file.