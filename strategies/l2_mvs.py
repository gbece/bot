# strategies/l2_mvs.py
#
# Responsibility: L2 EMA Pullback Long signal generation for all MVS modes.
#
# SIGNAL-ONLY CONTRACT:
#   This module generates entry signals and computes stop/target prices.
#   It does NOT manage open trades, evaluate stop/target hits, update
#   trailing stops, produce equity curves, or loop over bars.
#   Those responsibilities belong to engine/backtest.py.
#
# LOOKAHEAD RULE (enforced throughout):
#   All inputs represent values available after bar i closes.
#   Entry is at bar i's close price.
#   No indicator value from bar i+1 or later is used here.
#
# SAME-BAR CONFIRMATION (MVS_FULL primary):
#   EMA touch (low <= EMA * (1 + tolerance)) and bullish close (close > open)
#   are evaluated on the SAME bar i. Entry is at bar i's close.
#
# NEXT-BAR CONFIRMATION (L2_VARIANT_NEXTBAR):
#   Implemented in evaluate_l2_signal_nextbar(). Requires explicit pending
#   state passed in by the engine. L2_VARIANT_NEXTBAR raises ValueError
#   if passed to evaluate_l2_signal().

from __future__ import annotations

import enum
import math
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

import pandas as pd

from config.params import L2Params, L2VariantNextBarParams

# Module-level sentinel for pd.NA detection.
# pandas.NA has unusual truthiness and identity behavior. Storing it as a
# named module-level constant makes the guard in L2Indicators.__post_init__
# explicit and avoids a local import inside a method.
_PANDAS_NA = pd.NA


# ---------------------------------------------------------------------------
# Rejection reason constants
# (used in L2EvaluationResult.rejection_reason and signal_log)
# ---------------------------------------------------------------------------

REJECTION_WARMUP_INCOMPLETE: str       = "WARMUP_INCOMPLETE"
REJECTION_MACRO_FILTER_FAILED: str     = "MACRO_FILTER_FAILED"
REJECTION_EMA_TOUCH_NOT_DETECTED: str  = "EMA_TOUCH_NOT_DETECTED"
REJECTION_CONFIRMATION_FAILED: str     = "CONFIRMATION_CANDLE_FAILED"
REJECTION_INVALID_STOP: str            = "INVALID_STOP_ABOVE_ENTRY"

# Signal fire reason (stored in L2Signal.signal_reason when signal fires)
SIGNAL_FIRED: str = "SIGNAL_FIRED"


# ---------------------------------------------------------------------------
# L2SignalMode enum
# ---------------------------------------------------------------------------

class L2SignalMode(str, enum.Enum):
    """
    All L2 signal evaluation modes.

    Baseline modes (RANDOM_ALL_BARS, RANDOM_MACRO_MATCHED) are defined here
    so that baselines/random_entry.py can import and use them without
    duplicating logic. All modes share the same evaluate_l2_signal()
    function except L2_VARIANT_NEXTBAR.

    ATTRIBUTION PURPOSE OF EACH MODE:
        RANDOM_ALL_BARS      — Null hypothesis: does the stop/target structure
                               alone produce edge without any entry signal?
        RANDOM_MACRO_MATCHED — Baseline: does restricting entries to bars
                               where the macro filter passes produce edge,
                               without any specific entry signal?
        MACRO_ONLY           — Attribution comparison: behaviorally identical
                               to RANDOM_MACRO_MATCHED in this file by design.
                               Both modes fire on every bar where the macro
                               filter passes, with an entry-price-anchored stop.
                               The distinction is semantic only:
                               RANDOM_MACRO_MATCHED is the "baseline" label;
                               MACRO_ONLY is the "attributed component" label.
                               The diagnostics/attribution.py report uses the
                               mode label to separate them in the attribution
                               table even though their trade-level outputs are
                               identical. If you see identical performance for
                               these two modes, that is the correct and expected
                               result — not a bug.
        TOUCH_ONLY           — Does the EMA touch signal have edge without
                               the macro context?
        MVS_NO_CONFIRM       — Does the confirmation candle add marginal value?
        MVS_FULL             — Full MVS: the primary strategy being tested.
        L2_VARIANT_NEXTBAR   — Structural alternative: confirmation on bar i+1.
    """
    RANDOM_ALL_BARS      = "RANDOM_ALL_BARS"
    RANDOM_MACRO_MATCHED = "RANDOM_MACRO_MATCHED"
    MACRO_ONLY           = "MACRO_ONLY"
    TOUCH_ONLY           = "TOUCH_ONLY"
    MVS_NO_CONFIRM       = "MVS_NO_CONFIRM"
    MVS_FULL             = "MVS_FULL"
    L2_VARIANT_NEXTBAR   = "L2_VARIANT_NEXTBAR"


# Set of modes handled by evaluate_l2_signal() (not NEXTBAR).
_SINGLE_BAR_MODES: frozenset[L2SignalMode] = frozenset({
    L2SignalMode.RANDOM_ALL_BARS,
    L2SignalMode.RANDOM_MACRO_MATCHED,
    L2SignalMode.MACRO_ONLY,
    L2SignalMode.TOUCH_ONLY,
    L2SignalMode.MVS_NO_CONFIRM,
    L2SignalMode.MVS_FULL,
})

# Modes that use the EMA-anchored stop (not entry-price-anchored).
_EMA_ANCHORED_STOP_MODES: frozenset[L2SignalMode] = frozenset({
    L2SignalMode.TOUCH_ONLY,
    L2SignalMode.MVS_NO_CONFIRM,
    L2SignalMode.MVS_FULL,
})

# Modes that evaluate the macro filter (close > daily SMA200).
# RANDOM_MACRO_MATCHED and MACRO_ONLY are both in this set — they both
# run the macro filter and use entry-anchored stops, producing identical
# signals. Their different mode labels serve the attribution report only.
_MACRO_FILTER_MODES: frozenset[L2SignalMode] = frozenset({
    L2SignalMode.RANDOM_MACRO_MATCHED,
    L2SignalMode.MACRO_ONLY,
    L2SignalMode.MVS_NO_CONFIRM,
    L2SignalMode.MVS_FULL,
})

# Modes that evaluate the EMA touch condition.
_EMA_TOUCH_MODES: frozenset[L2SignalMode] = frozenset({
    L2SignalMode.TOUCH_ONLY,
    L2SignalMode.MVS_NO_CONFIRM,
    L2SignalMode.MVS_FULL,
})


# ---------------------------------------------------------------------------
# Input data structures
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class L2BarData:
    """
    OHLC data for a single bar, passed to signal evaluation.

    All values are the fully-formed bar i values, available after bar i closes.
    Entry is always at close_price.
    """
    bar_index: int
    timestamp: datetime
    open_price: float
    high_price: float    # Not used in MVS signal logic; included for completeness.
    low_price: float
    close_price: float


@dataclass(frozen=True)
class L2Indicators:
    """
    Pre-computed indicator values at bar i for use in L2 signal evaluation.

    All values are Python scalars (float or bool/None), not pandas Series.
    The engine extracts these from pre-computed indicator DataFrames using
    .iloc[i] or .loc[bar_index] before constructing this dataclass.

    CONVENTION:
        float('nan') is used for numeric indicators not yet available
        (warmup period). math.isnan() is used to detect this.

    SLOPE CONVENTION:
        ema_slope_positive comes from compute_ema_slope(), which returns
        pd.NA for warmup bars. The ENGINE must convert pd.NA to None
        before constructing L2Indicators. True/False are preserved as-is.
        Passing pd.NA directly raises ValueError (see __post_init__).

    NOTE ON USAGE:
        ema_slope_positive is NOT used in any current MVS mode. It is
        included for completeness and future ESS use.
        daily_sma200 is the aligned daily SMA(200) value from data/align.py,
        available after the prior calendar day's close.
    """
    ema_21: float
    atr_14: float
    daily_sma200: float
    ema_slope_positive: Optional[bool]  # None if pd.NA (warmup); not used in MVS

    def __post_init__(self) -> None:
        # Guard against pd.NA being stored instead of None.
        # pd.NA is a singleton with unusual truthiness and equality behavior —
        # comparisons like `if self.ema_slope_positive` raise TypeError.
        # _PANDAS_NA is the module-level pd.NA sentinel; no local import needed.
        if self.ema_slope_positive is _PANDAS_NA:
            raise ValueError(
                "L2Indicators.ema_slope_positive received pd.NA. "
                "The engine must convert pd.NA to None before constructing "
                "L2Indicators (e.g. None if pd.isna(val) else bool(val))."
            )


# ---------------------------------------------------------------------------
# Output data structures
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class L2Signal:
    """
    A confirmed L2 entry signal. Constructed only when all mode conditions pass.

    stop_distance and target_distance are always positive.
    stop_price < entry_price (LONG trade: stop is below entry).
    target_price > entry_price.
    """
    bar_index: int
    timestamp: datetime
    mode: L2SignalMode
    entry_price: float
    stop_price: float
    target_price: float
    stop_distance: float       # entry_price - stop_price, always positive
    target_distance: float     # target_price - entry_price, always positive
    planned_r_ratio: float     # target_distance / stop_distance
    regime: str
    signal_reason: str         # always SIGNAL_FIRED for a confirmed signal

    # Diagnostic context (None for modes that do not use these indicators)
    ema_21_at_entry: Optional[float]
    atr_14_at_entry: float
    daily_sma200_at_entry: Optional[float]

    # Filter outcomes (None for modes where the check does not run)
    macro_filter_passed: Optional[bool]
    ema_touch_confirmed: Optional[bool]
    confirmation_passed: Optional[bool]


@dataclass(frozen=True)
class L2EvaluationResult:
    """
    Result of evaluating one bar for a signal.

    Returned for EVERY evaluated bar, whether or not a signal fires.
    The engine uses this for both trade entry decisions and signal_log population.

    signal:           Not None if entry should be taken.
    rejection_reason: Not None if no entry. One of the REJECTION_* constants,
                      or 'AWAITING_NEXTBAR_CONFIRMATION' for NEXTBAR touch bars.
    filter_reached:   The last filter that was evaluated before the result was
                      determined. For attribution analysis.
                      Values:
                        'WARMUP'          — warmup check failed
                        'MACRO'           — macro filter failed
                        'TOUCH'           — EMA touch not detected (or touch
                                            detected and pending in NEXTBAR mode)
                        'CONFIRM'         — confirmation candle failed
                        'STOP_VALIDATION' — stop computed but >= entry price
                        'SIGNAL_FIRED'    — all checks passed, signal returned
    """
    signal: Optional[L2Signal]
    rejection_reason: Optional[str]    # None iff signal is not None
    filter_reached: str


# ---------------------------------------------------------------------------
# NEXT_BAR pending state
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class L2PendingTouchState:
    """
    State held by the engine between bar i (touch) and bar i+1 (confirmation)
    for the L2_VARIANT_NEXTBAR structural variant.

    The engine stores this after evaluate_l2_signal_nextbar() detects a touch
    at bar i and passes it back to evaluate_l2_signal_nextbar() at bar i+1.

    EXPIRY RULE:
        Valid only if the next call's bar_index == touch_bar_index + 1.
        If bar_index > touch_bar_index + 1, the state is expired and discarded.
        The function itself checks and enforces this; the engine must also
        clear stale state as documented below.

    ENGINE CONTRACT:
        After evaluate_l2_signal_nextbar() returns (result, new_state):
        - If new_state is not None: store it for the next bar.
        - If new_state is None: clear any stored pending state.
        - At bar i+1, pass the stored state (or None) as pending_state.
        - Never pass pending state that is more than 1 bar old.
    """
    touch_bar_index: int
    ema_21_at_touch: float
    atr_14_at_touch: float
    # The macro filter was confirmed at touch bar (stored for completeness).
    macro_filter_passed: bool


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------

def _is_nan(value: float) -> bool:
    """Return True if value is NaN. Assumes value is a Python float."""
    return math.isnan(value)


def _compute_ema_anchored_stop(
    ema_21: float,
    atr_14: float,
    ema_touch_tolerance_pct: float,
    stop_atr_multiplier: float,
) -> float:
    """
    Compute stop price anchored to the EMA touch level.

    Formula:
        stop = ema_21 * (1 - ema_touch_tolerance_pct) - stop_atr_multiplier * atr_14

    The stop is placed below the lower bound of the EMA touch zone,
    then extended further by stop_atr_multiplier × ATR.

    This protects against the EMA touch being a false support: a genuine
    breakdown would take price through both the tolerance buffer and the
    ATR-based cushion.
    """
    return ema_21 * (1.0 - ema_touch_tolerance_pct) - stop_atr_multiplier * atr_14


def _compute_entry_anchored_stop(
    entry_price: float,
    atr_14: float,
    stop_atr_multiplier: float,
) -> float:
    """
    Compute stop price anchored to the entry (close) price.

    Used for RANDOM_ALL_BARS, RANDOM_MACRO_MATCHED, and MACRO_ONLY modes
    where there is no EMA reference level.

    Formula:
        stop = entry_price - stop_atr_multiplier * atr_14
    """
    return entry_price - stop_atr_multiplier * atr_14


def _compute_target(
    entry_price: float,
    atr_14: float,
    target_atr_multiplier: float,
) -> float:
    """
    Compute take-profit target price.

    Target is always anchored to entry price (close of signal bar).
    Formula:
        target = entry_price + target_atr_multiplier * atr_14
    """
    return entry_price + target_atr_multiplier * atr_14


def _build_signal(
    bar: L2BarData,
    indicators: L2Indicators,
    regime: str,
    mode: L2SignalMode,
    stop_price: float,
    target_price: float,
    macro_filter_passed: Optional[bool],
    ema_touch_confirmed: Optional[bool],
    confirmation_passed: Optional[bool],
) -> L2EvaluationResult:
    """
    Construct and return a successful L2EvaluationResult with a signal.

    Validates that stop_price < entry_price (required for a valid LONG trade).
    Returns a rejection with filter_reached='STOP_VALIDATION' if this
    invariant is violated (can occur if ATR is very large relative to the
    EMA buffer).

    Note on filter_reached labeling:
        'STOP_VALIDATION' is used when the stop check is the failing step.
        'SIGNAL_FIRED' is only used when a complete, valid signal is returned.
        These two states must never be conflated in the signal log.
    """
    entry_price = bar.close_price

    if stop_price >= entry_price:
        # The computed stop is at or above the entry price, making this an
        # invalid LONG trade (would require a negative or zero stop distance).
        # This is a post-computation validity failure, not a strategy filter
        # failure — logged as STOP_VALIDATION, not as any of the strategy
        # condition rejections.
        return L2EvaluationResult(
            signal=None,
            rejection_reason=REJECTION_INVALID_STOP,
            filter_reached="STOP_VALIDATION",
        )

    stop_distance   = entry_price - stop_price
    target_distance = target_price - entry_price
    planned_r_ratio = target_distance / stop_distance

    signal = L2Signal(
        bar_index=bar.bar_index,
        timestamp=bar.timestamp,
        mode=mode,
        entry_price=entry_price,
        stop_price=stop_price,
        target_price=target_price,
        stop_distance=stop_distance,
        target_distance=target_distance,
        planned_r_ratio=planned_r_ratio,
        regime=regime,
        signal_reason=SIGNAL_FIRED,
        ema_21_at_entry=(
            indicators.ema_21
            if not _is_nan(indicators.ema_21) else None
        ),
        atr_14_at_entry=indicators.atr_14,
        daily_sma200_at_entry=(
            indicators.daily_sma200
            if not _is_nan(indicators.daily_sma200) else None
        ),
        macro_filter_passed=macro_filter_passed,
        ema_touch_confirmed=ema_touch_confirmed,
        confirmation_passed=confirmation_passed,
    )

    return L2EvaluationResult(
        signal=signal,
        rejection_reason=None,
        filter_reached="SIGNAL_FIRED",
    )


# ---------------------------------------------------------------------------
# Main signal evaluation function
# ---------------------------------------------------------------------------

def evaluate_l2_signal(
    bar: L2BarData,
    indicators: L2Indicators,
    regime: str,
    mode: L2SignalMode,
    params: L2Params,
) -> L2EvaluationResult:
    """
    Evaluate a single bar for an L2 entry signal under the specified mode.

    RETURNS A RESULT FOR EVERY BAR — whether a signal fires or not.
    The engine uses the result's rejection_reason for the signal log even
    when result.signal is None.

    MODES HANDLED:
        RANDOM_ALL_BARS, RANDOM_MACRO_MATCHED, MACRO_ONLY,
        TOUCH_ONLY, MVS_NO_CONFIRM, MVS_FULL.

    L2_VARIANT_NEXTBAR is NOT handled here.
    Use evaluate_l2_signal_nextbar() for that mode.

    NOTE ON RANDOM_MACRO_MATCHED vs MACRO_ONLY:
        These two modes are behaviorally identical in this function. Both:
          - Apply the macro filter (close > daily SMA200).
          - Use an entry-price-anchored stop on every passing bar.
        Their outputs (signals, stop/target prices) are identical for any
        given bar. They carry different mode labels so that
        diagnostics/attribution.py can display them as separate rows in
        the attribution table, allowing the reader to trace the chain:
          RANDOM_ALL_BARS → RANDOM_MACRO_MATCHED/MACRO_ONLY → TOUCH_ONLY → …
        Identical performance between them is the expected and correct result.

    CONDITION EVALUATION ORDER (first failure determines rejection):
        1. Warmup check (ATR always; SMA200 if mode uses it; EMA if mode uses it)
        2. Macro filter (if mode uses it)
        3. EMA touch (if mode uses it)
        4. Confirmation candle (MVS_FULL only)
        5. Stop validity check

    STOP ANCHOR:
        RANDOM_ALL_BARS, RANDOM_MACRO_MATCHED, MACRO_ONLY:
            stop = close - stop_atr_multiplier * atr_14  (entry-price-anchored)
        TOUCH_ONLY, MVS_NO_CONFIRM, MVS_FULL:
            stop = ema_21 * (1 - touch_tolerance) - stop_atr_multiplier * atr_14
            (EMA-anchored)

    filter_reached values in the returned L2EvaluationResult:
        'WARMUP'          — warmup check failed
        'MACRO'           — macro filter failed
        'TOUCH'           — EMA touch not detected
        'CONFIRM'         — confirmation candle failed
        'STOP_VALIDATION' — stop computed but >= entry price (invalid trade)
        'SIGNAL_FIRED'    — all checks passed, signal returned

    Args:
        bar:        OHLC data for bar i.
        indicators: Pre-computed indicator values at bar i.
        regime:     Regime label at bar i (for logging, not used in conditions).
        mode:       Which evaluation mode to apply.
        params:     L2Params from config/params.py.

    Returns:
        L2EvaluationResult: Always non-None. Check result.signal for trade entry.

    Raises:
        ValueError: mode is L2_VARIANT_NEXTBAR (use evaluate_l2_signal_nextbar).
        ValueError: mode is not a recognized L2SignalMode value.
    """
    if mode == L2SignalMode.L2_VARIANT_NEXTBAR:
        raise ValueError(
            "L2_VARIANT_NEXTBAR cannot be evaluated with evaluate_l2_signal(). "
            "Use evaluate_l2_signal_nextbar() for this mode."
        )

    if mode not in _SINGLE_BAR_MODES:
        raise ValueError(
            f"Unrecognized L2SignalMode: {mode!r}. "
            f"Valid single-bar modes: {[m.value for m in _SINGLE_BAR_MODES]}."
        )

    # -------------------------------------------------------------------
    # WARMUP CHECK
    # ATR is required for ALL modes (stop/target computation).
    # SMA200 is required for modes that use the macro filter.
    # EMA is required for modes that use the touch condition.
    # -------------------------------------------------------------------

    if _is_nan(indicators.atr_14):
        return L2EvaluationResult(
            signal=None,
            rejection_reason=REJECTION_WARMUP_INCOMPLETE,
            filter_reached="WARMUP",
        )

    if mode in _MACRO_FILTER_MODES and _is_nan(indicators.daily_sma200):
        return L2EvaluationResult(
            signal=None,
            rejection_reason=REJECTION_WARMUP_INCOMPLETE,
            filter_reached="WARMUP",
        )

    if mode in _EMA_TOUCH_MODES and _is_nan(indicators.ema_21):
        return L2EvaluationResult(
            signal=None,
            rejection_reason=REJECTION_WARMUP_INCOMPLETE,
            filter_reached="WARMUP",
        )

    # -------------------------------------------------------------------
    # MACRO FILTER (MVS-L2-1)
    # Price must be above the daily SMA(200).
    # Applies to: RANDOM_MACRO_MATCHED, MACRO_ONLY, MVS_NO_CONFIRM, MVS_FULL.
    # RANDOM_MACRO_MATCHED and MACRO_ONLY produce identical results here —
    # see function docstring for rationale.
    # -------------------------------------------------------------------

    macro_filter_passed: Optional[bool] = None

    if mode in _MACRO_FILTER_MODES:
        macro_filter_passed = bar.close_price > indicators.daily_sma200
        if not macro_filter_passed:
            return L2EvaluationResult(
                signal=None,
                rejection_reason=REJECTION_MACRO_FILTER_FAILED,
                filter_reached="MACRO",
            )

    # For RANDOM_ALL_BARS: macro_filter_passed remains None — the check
    # did not run. This is intentional and distinguishable in the signal log.

    # -------------------------------------------------------------------
    # EMA TOUCH DETECTION (MVS-L2-2)
    # Candle low must be within ema_touch_tolerance_pct of the EMA21 value.
    # Condition: low <= ema_21 * (1 + ema_touch_tolerance_pct)
    # Applies to: TOUCH_ONLY, MVS_NO_CONFIRM, MVS_FULL.
    # -------------------------------------------------------------------

    ema_touch_confirmed: Optional[bool] = None

    if mode in _EMA_TOUCH_MODES:
        ema_upper_bound = indicators.ema_21 * (1.0 + params.ema_touch_tolerance_pct)
        ema_touch_confirmed = bar.low_price <= ema_upper_bound
        if not ema_touch_confirmed:
            return L2EvaluationResult(
                signal=None,
                rejection_reason=REJECTION_EMA_TOUCH_NOT_DETECTED,
                filter_reached="TOUCH",
            )

    # -------------------------------------------------------------------
    # CONFIRMATION CANDLE (MVS-L2-3) — MVS_FULL only (SAME-BAR)
    # The same bar that touches the EMA must close bullish (close > open).
    # This is the PRIMARY same-bar confirmation defined in the MVS spec.
    # -------------------------------------------------------------------

    confirmation_passed: Optional[bool] = None

    if mode == L2SignalMode.MVS_FULL:
        confirmation_passed = bar.close_price > bar.open_price
        if not confirmation_passed:
            return L2EvaluationResult(
                signal=None,
                rejection_reason=REJECTION_CONFIRMATION_FAILED,
                filter_reached="CONFIRM",
            )

    # -------------------------------------------------------------------
    # COMPUTE STOP AND TARGET
    # -------------------------------------------------------------------

    if mode in _EMA_ANCHORED_STOP_MODES:
        stop_price = _compute_ema_anchored_stop(
            ema_21=indicators.ema_21,
            atr_14=indicators.atr_14,
            ema_touch_tolerance_pct=params.ema_touch_tolerance_pct,
            stop_atr_multiplier=params.stop_atr_multiplier,
        )
    else:
        # RANDOM_ALL_BARS, RANDOM_MACRO_MATCHED, MACRO_ONLY
        stop_price = _compute_entry_anchored_stop(
            entry_price=bar.close_price,
            atr_14=indicators.atr_14,
            stop_atr_multiplier=params.stop_atr_multiplier,
        )

    target_price = _compute_target(
        entry_price=bar.close_price,
        atr_14=indicators.atr_14,
        target_atr_multiplier=params.target_atr_multiplier,
    )

    # -------------------------------------------------------------------
    # BUILD AND RETURN SIGNAL
    # (stop validity check is inside _build_signal)
    # -------------------------------------------------------------------

    return _build_signal(
        bar=bar,
        indicators=indicators,
        regime=regime,
        mode=mode,
        stop_price=stop_price,
        target_price=target_price,
        macro_filter_passed=macro_filter_passed,
        ema_touch_confirmed=ema_touch_confirmed,
        confirmation_passed=confirmation_passed,
    )


# ---------------------------------------------------------------------------
# NEXT_BAR structural variant
# ---------------------------------------------------------------------------

def evaluate_l2_signal_nextbar(
    bar: L2BarData,
    indicators: L2Indicators,
    regime: str,
    params: L2VariantNextBarParams,
    pending_state: Optional[L2PendingTouchState],
) -> tuple[L2EvaluationResult, Optional[L2PendingTouchState]]:
    """
    Evaluate a single bar for the L2_VARIANT_NEXTBAR structural variant.

    NEXT-BAR CONFIRMATION LOGIC:
        At bar i: evaluate macro filter + EMA touch only.
                  If both pass → set pending_state for bar i+1.
                  No entry at bar i.

        At bar i+1: if pending_state.touch_bar_index == i (bar i+1 = touch + 1):
                    evaluate confirmation candle (close > open).
                    If passes → entry at bar i+1's close.
                    If fails  → no entry, clear pending state.

    PENDING STATE EXPIRY:
        If pending_state.touch_bar_index != bar.bar_index - 1, the pending
        state is expired (a bar was skipped or data gap occurred). It is
        discarded and bar i is evaluated as a fresh touch-detection bar only.

    STOP ANCHOR:
        Uses EMA at the TOUCH BAR (pending_state.ema_21_at_touch), not the
        EMA at the confirmation bar. This is because the touch defines the
        support level, not the confirmation candle.

    STATE MACHINE:
        pending_state is None → look for a new touch at current bar.
        pending_state is not None AND bar_index == touch+1 → try to confirm.
        pending_state is not None AND bar_index != touch+1 → expire state,
            then look for a new touch at current bar.

    filter_reached values:
        'WARMUP'          — warmup check failed
        'MACRO'           — macro filter failed
        'TOUCH'           — touch not detected OR touch detected, awaiting confirm
        'CONFIRM'         — confirmation candle failed
        'STOP_VALIDATION' — stop computed but >= entry price (invalid trade)
        'SIGNAL_FIRED'    — all checks passed, signal returned

    Returns:
        tuple[L2EvaluationResult, Optional[L2PendingTouchState]]:
            result:    The evaluation result for this bar.
            new_state: Pending touch state to carry to bar i+1, or None.
                       Engine must store this and pass it to the next call.
    """
    mode = L2SignalMode.L2_VARIANT_NEXTBAR

    # -------------------------------------------------------------------
    # STEP 1: Handle expired or existing pending state
    # -------------------------------------------------------------------

    active_pending: Optional[L2PendingTouchState] = None

    if pending_state is not None:
        is_valid_next_bar = (bar.bar_index == pending_state.touch_bar_index + 1)
        if is_valid_next_bar:
            active_pending = pending_state
        # If not valid (expired), discard — active_pending stays None.
        # Fall through to fresh touch detection below.

    # -------------------------------------------------------------------
    # STEP 2: If there is an active pending touch, try to confirm it
    # -------------------------------------------------------------------

    if active_pending is not None:
        # Warmup check at confirmation bar.
        if _is_nan(indicators.atr_14):
            return (
                L2EvaluationResult(
                    signal=None,
                    rejection_reason=REJECTION_WARMUP_INCOMPLETE,
                    filter_reached="WARMUP",
                ),
                None,  # Clear pending state — cannot confirm without ATR.
            )

        # Confirmation: close > open at bar i (the bar after the touch).
        confirmation_passed = bar.close_price > bar.open_price
        if not confirmation_passed:
            return (
                L2EvaluationResult(
                    signal=None,
                    rejection_reason=REJECTION_CONFIRMATION_FAILED,
                    filter_reached="CONFIRM",
                ),
                None,  # Confirmation failed — clear pending state.
            )

        # Confirmation passed. Compute stop anchored to EMA at the TOUCH bar.
        stop_price = _compute_ema_anchored_stop(
            ema_21=active_pending.ema_21_at_touch,
            atr_14=active_pending.atr_14_at_touch,
            ema_touch_tolerance_pct=params.ema_touch_tolerance_pct,
            stop_atr_multiplier=params.stop_atr_multiplier,
        )
        target_price = _compute_target(
            entry_price=bar.close_price,
            atr_14=active_pending.atr_14_at_touch,  # ATR from touch bar
            target_atr_multiplier=params.target_atr_multiplier,
        )

        entry_price = bar.close_price
        if stop_price >= entry_price:
            return (
                L2EvaluationResult(
                    signal=None,
                    rejection_reason=REJECTION_INVALID_STOP,
                    filter_reached="STOP_VALIDATION",
                ),
                None,
            )

        stop_distance   = entry_price - stop_price
        target_distance = target_price - entry_price

        signal = L2Signal(
            bar_index=bar.bar_index,
            timestamp=bar.timestamp,
            mode=mode,
            entry_price=entry_price,
            stop_price=stop_price,
            target_price=target_price,
            stop_distance=stop_distance,
            target_distance=target_distance,
            planned_r_ratio=target_distance / stop_distance,
            regime=regime,
            signal_reason=SIGNAL_FIRED,
            ema_21_at_entry=active_pending.ema_21_at_touch,
            atr_14_at_entry=active_pending.atr_14_at_touch,
            daily_sma200_at_entry=(
                indicators.daily_sma200
                if not _is_nan(indicators.daily_sma200) else None
            ),
            macro_filter_passed=active_pending.macro_filter_passed,
            ema_touch_confirmed=True,   # Confirmed at the touch bar (i-1).
            confirmation_passed=True,   # Confirmed at this bar (i).
        )

        return (
            L2EvaluationResult(
                signal=signal,
                rejection_reason=None,
                filter_reached="SIGNAL_FIRED",
            ),
            None,  # Clear pending state — trade entered.
        )

    # -------------------------------------------------------------------
    # STEP 3: No active pending state — look for a new EMA touch at bar i
    # -------------------------------------------------------------------
    # Either no pending state existed, or it was expired above.
    # Evaluate macro filter and EMA touch. If both pass, create a new
    # pending state for bar i+1. No entry fires at bar i.
    # -------------------------------------------------------------------

    # WARMUP CHECK
    if _is_nan(indicators.atr_14):
        return (
            L2EvaluationResult(
                signal=None,
                rejection_reason=REJECTION_WARMUP_INCOMPLETE,
                filter_reached="WARMUP",
            ),
            None,
        )
    if _is_nan(indicators.daily_sma200):
        return (
            L2EvaluationResult(
                signal=None,
                rejection_reason=REJECTION_WARMUP_INCOMPLETE,
                filter_reached="WARMUP",
            ),
            None,
        )
    if _is_nan(indicators.ema_21):
        return (
            L2EvaluationResult(
                signal=None,
                rejection_reason=REJECTION_WARMUP_INCOMPLETE,
                filter_reached="WARMUP",
            ),
            None,
        )

    # MACRO FILTER
    macro_ok = bar.close_price > indicators.daily_sma200
    if not macro_ok:
        return (
            L2EvaluationResult(
                signal=None,
                rejection_reason=REJECTION_MACRO_FILTER_FAILED,
                filter_reached="MACRO",
            ),
            None,
        )

    # EMA TOUCH
    ema_upper_bound = indicators.ema_21 * (1.0 + params.ema_touch_tolerance_pct)
    touch_detected  = bar.low_price <= ema_upper_bound
    if not touch_detected:
        return (
            L2EvaluationResult(
                signal=None,
                rejection_reason=REJECTION_EMA_TOUCH_NOT_DETECTED,
                filter_reached="TOUCH",
            ),
            None,
        )

    # Both macro filter and EMA touch passed. Create pending state for bar i+1.
    new_pending = L2PendingTouchState(
        touch_bar_index=bar.bar_index,
        ema_21_at_touch=indicators.ema_21,
        atr_14_at_touch=indicators.atr_14,
        macro_filter_passed=True,
    )

    # No entry at bar i — return pending signal with descriptive rejection reason.
    return (
        L2EvaluationResult(
            signal=None,
            rejection_reason="AWAITING_NEXTBAR_CONFIRMATION",
            filter_reached="TOUCH",
        ),
        new_pending,
    )


# ---------------------------------------------------------------------------
# Module-level convention record (for auditability)
# ---------------------------------------------------------------------------

L2_STRATEGY_CONVENTIONS: dict[str, str] = {
    "confirmation_mode_primary": (
        "SAME_BAR (MVS_FULL): EMA touch and bullish close evaluated on bar i. "
        "Entry at bar i close."
    ),
    "confirmation_mode_variant": (
        "NEXT_BAR (L2_VARIANT_NEXTBAR): EMA touch at bar i, confirmation at bar i+1. "
        "Entry at bar i+1 close. Pending state managed by engine."
    ),
    "random_macro_matched_vs_macro_only": (
        "RANDOM_MACRO_MATCHED and MACRO_ONLY are behaviorally identical: both apply "
        "the macro filter and entry-price-anchored stop on every passing bar. "
        "They carry different mode labels for attribution reporting only. "
        "Identical performance between them is the correct and expected result."
    ),
    "stop_anchor_ema_modes": (
        "TOUCH_ONLY, MVS_NO_CONFIRM, MVS_FULL: "
        "stop = ema_21 * (1 - touch_tolerance) - stop_atr_mult * atr_14."
    ),
    "stop_anchor_random_modes": (
        "RANDOM_ALL_BARS, RANDOM_MACRO_MATCHED, MACRO_ONLY: "
        "stop = close - stop_atr_mult * atr_14."
    ),
    "target_formula": (
        "target = close + target_atr_mult * atr_14 for all modes."
    ),
    "filter_reached_values": (
        "WARMUP, MACRO, TOUCH, CONFIRM, STOP_VALIDATION, SIGNAL_FIRED. "
        "STOP_VALIDATION is distinct from SIGNAL_FIRED: it means all strategy "
        "conditions passed but the computed stop was invalid (>= entry price)."
    ),
    "ema_slope_in_mvs": (
        "ema_slope_positive is NOT checked in any MVS mode. "
        "It is ESS-L2-8 and is reserved for future enhanced spec use."
    ),
    "lookahead_rule": (
        "All inputs are values available after bar i closes. "
        "Entry is at bar i close. No bar i+1 data used in any single-bar mode."
    ),
}
#```
#
#---
#
#**C. Verification Checklist**
#```
#IMPORT CLEANLINESS
#□ "import pandas as pd" appears exactly once, at module level.
#□ No "import pandas" or "from pandas" inside any function or method.
#□ _PANDAS_NA = pd.NA is defined at module level, after the import.
#□ grep for "import pandas" inside any def or class body → zero matches.
#
#pd.NA GUARD — USES MODULE-LEVEL SENTINEL
#□ Constructing L2Indicators(ema_slope_positive=pd.NA) raises ValueError
#  with "pd.NA" in the message.
#□ Constructing L2Indicators(ema_slope_positive=None) passes without error.
#□ Constructing L2Indicators(ema_slope_positive=True) passes without error.
#□ The guard uses `is _PANDAS_NA` (identity check), not == comparison.
#
#RANDOM_MACRO_MATCHED vs MACRO_ONLY IDENTITY DOCUMENTED
#□ L2SignalMode docstring contains explicit statement that RANDOM_MACRO_MATCHED
#  and MACRO_ONLY are "behaviorally identical in this file by design".
#□ evaluate_l2_signal docstring contains the "NOTE ON RANDOM_MACRO_MATCHED vs
#  MACRO_ONLY" section explaining the rationale.
#□ _MACRO_FILTER_MODES contains both L2SignalMode.RANDOM_MACRO_MATCHED and
#  L2SignalMode.MACRO_ONLY.
#□ L2_STRATEGY_CONVENTIONS["random_macro_matched_vs_macro_only"] is a
#  non-empty string.
#
#BEHAVIORAL IDENTITY (runtime confirmation)
#□ Given identical bar and indicator inputs where macro filter passes:
#  result_rmm = evaluate_l2_signal(bar, indicators, regime,
#                                  L2SignalMode.RANDOM_MACRO_MATCHED, params)
#  result_mo  = evaluate_l2_signal(bar, indicators, regime,
#                                  L2SignalMode.MACRO_ONLY, params)
#  Both produce the same signal (or both reject with the same reason).
#  result_rmm.signal.entry_price == result_mo.signal.entry_price (when both fire).
#  result_rmm.signal.stop_price  == result_mo.signal.stop_price.
#
#FILTER_REACHED LABELING — STOP_VALIDATION
#□ Construct a scenario where stop >= entry after computation.
#  Example: entry=100, atr=70, entry-anchored stop = 100 - 1.5*70 = -5 → ok.
#  Better: use EMA-anchored stop with large ATR:
#    ema=100, atr=80, stop=100*(1-0.003)-1.5*80 = 99.7-120 = -20.3 → ok (below entry).
#  To trigger the guard: stop must be >= entry. This requires ATR=0 or negative,
#  or a degenerate setup. Construct directly via _build_signal() with
#  stop_price=105 and entry=100.
#  result = _build_signal(bar, indicators, regime, L2SignalMode.MVS_FULL,
#                         stop_price=105.0, target_price=106.0, ...)
#  result.signal is None
#  result.rejection_reason == REJECTION_INVALID_STOP
#  result.filter_reached == "STOP_VALIDATION"   ← NOT "SIGNAL_FIRED"
#
#FILTER_REACHED LABELING — SIGNAL_FIRED ONLY ON SUCCESS
#□ A successful signal always has filter_reached == "SIGNAL_FIRED".
#□ No rejection path produces filter_reached == "SIGNAL_FIRED".
#□ Scan all return statements in evaluate_l2_signal and _build_signal:
#  grep -n '"SIGNAL_FIRED"' strategies/l2_mvs.py
#  All occurrences are either: (a) in SIGNAL_FIRED constant definition,
#  (b) in signal_reason=SIGNAL_FIRED on a valid signal, or
#  (c) in filter_reached="SIGNAL_FIRED" when signal is not None.
#  Zero occurrences where filter_reached="SIGNAL_FIRED" and signal is None.
#
#NEXTBAR — STOP_VALIDATION LABEL CONSISTENT
#□ In evaluate_l2_signal_nextbar, when stop_price >= entry_price after
#  confirmation passes: filter_reached == "STOP_VALIDATION" (not "SIGNAL_FIRED").
#
#L2EvaluationResult DOCSTRING
#□ L2EvaluationResult docstring lists 'STOP_VALIDATION' as a valid
#  filter_reached value with correct description.
#□ 'SIGNAL_FIRED' and 'STOP_VALIDATION' are listed as distinct values
#  with mutually exclusive conditions.
#
#ALL PRIOR BEHAVIOR UNCHANGED
#□ All verification items from the original STEP 10 checklist still pass
#  (RANDOM_ALL_BARS, TOUCH_ONLY, MVS_FULL, NEXTBAR confirmation chain, etc.).