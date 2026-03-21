# strategies/s2_mvs.py
#
# Responsibility: S2 Support Breakdown Short signal generation.
#
# SIGNAL-ONLY CONTRACT:
#   This module generates entry signals and computes stop/target prices
#   for the S2 MVS strategy. It does NOT:
#     - run support level detection (that is the engine's responsibility)
#     - manage open trades or evaluate stop/target hits
#     - loop over bars
#     - import from engine, accounting, or diagnostics modules
#
# ACTIVE LEVELS CONTRACT:
#   active_levels received by evaluate_s2_signal() contains only levels
#   detected from bars strictly prior to bar i. The engine is responsible
#   for enforcing this boundary. This module trusts its input.
#
# LOOKAHEAD RULE (enforced throughout):
#   All inputs represent values available after bar i closes.
#   Entry is at bar i's close price.
#   No indicator value from bar i+1 or later is used here.
#
# SHORT TRADE SIGN CONVENTIONS:
#   stop_price   > entry_price  (stop is ABOVE entry)
#   target_price < entry_price  (target is BELOW entry)
#   stop_distance  = stop_price  - entry_price  (always positive)
#   target_distance = entry_price - target_price (always positive)

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from config.params import S2Params
from detectors.support import SupportLevel


# ---------------------------------------------------------------------------
# Rejection reason constants
# ---------------------------------------------------------------------------

REJECTION_WARMUP_INCOMPLETE: str        = "WARMUP_INCOMPLETE"
REJECTION_NO_ACTIVE_LEVELS: str         = "NO_ACTIVE_SUPPORT_LEVELS"
REJECTION_BREAKDOWN_NOT_CONFIRMED: str  = "BREAKDOWN_NOT_CONFIRMED"
REJECTION_VOLUME_FILTER_FAILED: str     = "VOLUME_FILTER_FAILED"
REJECTION_INVALID_TRADE_STRUCTURE: str  = "INVALID_SHORT_TRADE_STRUCTURE"
# Used when computed stop/target violate SHORT validity:
#   stop_price   must be > entry_price
#   target_price must be < entry_price

# Signal fire reason
SIGNAL_FIRED: str = "SIGNAL_FIRED"


# ---------------------------------------------------------------------------
# Input data structures
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class S2BarData:
    """
    Bar data required for S2 signal evaluation.

    Only fields actually used in signal logic are included:
      close_price: required for breakdown check and entry/target computation.
      volume:      required for volume filter.

    open_price, high_price, and low_price are intentionally excluded.
    S2 MVS uses close-only breakdown confirmation (not wick-based), and
    neither the stop nor the target is computed from intrabar high/low.
    If future enhanced spec rules require high/low (e.g. intrabar stop checks),
    this dataclass should be extended at that time.

    Entry is always at close_price.
    """
    bar_index: int
    timestamp: datetime
    close_price: float
    volume: float


@dataclass(frozen=True)
class S2Indicators:
    """
    Pre-computed indicator values at bar i for use in S2 signal evaluation.

    All numeric values are Python floats. float('nan') signals warmup
    or unavailability. math.isnan() is used to detect this.

    VOLUME SMA CONVENTION:
        volume_sma_20 at bar i = mean(volume[i-20 : i]).
        It does NOT include volume.iloc[i] (current bar).
        This guarantee is enforced by indicators/volume.py (shift-then-roll).
        This module trusts that invariant — it does not re-verify it.
    """
    atr_14: float
    volume_sma_20: float


# ---------------------------------------------------------------------------
# Output data structures
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class S2Signal:
    """
    A confirmed S2 entry signal. Constructed only when all conditions pass.

    SHORT trade sign conventions:
        stop_price   > entry_price   (stop is above entry for short)
        target_price < entry_price   (target is below entry for short)
        stop_distance  = stop_price  - entry_price  (always positive)
        target_distance = entry_price - target_price (always positive)
    """
    bar_index: int
    timestamp: datetime
    entry_price: float
    stop_price: float
    target_price: float
    stop_distance: float          # stop_price - entry_price, always positive
    target_distance: float        # entry_price - target_price, always positive
    planned_r_ratio: float        # target_distance / stop_distance
    regime: str
    signal_reason: str            # always SIGNAL_FIRED for a confirmed signal
    detector_variant: str         # 'A' or 'B' — from the level that triggered

    # Support level context
    support_level_price: float
    level_touch_count: int
    level_age_bars: int           # bar_index - level.first_touch_bar
    level_first_touch_bar: int
    level_last_touch_bar: int

    # Volume context (diagnostic)
    volume_at_entry: float
    volume_sma_20_at_entry: float
    volume_ratio_at_entry: float  # volume / volume_sma_20; float('nan') if sma == 0

    # ATR context
    atr_14_at_entry: float


@dataclass(frozen=True)
class S2EvaluationResult:
    """
    Result of evaluating one bar for an S2 signal.

    Returned for EVERY evaluated bar, whether or not a signal fires.
    The engine uses this for both trade entry decisions and signal_log population.

    signal:
        Not None if a short entry should be taken.

    rejection_reason:
        Not None if no entry. One of the REJECTION_* constants.
        When multiple active levels are evaluated, the rejection reason
        reflects the deepest filter reached by at least one candidate level:
          - VOLUME_FILTER_FAILED: at least one level passed breakdown,
            but no level passed the volume filter.
          - BREAKDOWN_NOT_CONFIRMED: no level reached the volume check at all.
        This is NOT a statement about every level — some levels may have
        been rejected earlier than others. The reason names the furthest
        point any single level reached before all were rejected.

    filter_reached:
        The deepest filter stage reached across all evaluated levels.
        Values:
          'WARMUP'          — warmup check failed (before level evaluation)
          'NO_LEVELS'       — no active support levels found
          'BREAKDOWN'       — no level produced a close-below-support breakdown
          'VOLUME'          — at least one breakdown confirmed but volume failed
          'STOP_VALIDATION' — stop/target computed but violated SHORT invariants
          'SIGNAL_FIRED'    — all checks passed, signal returned

    candidate_levels_checked:
        Number of active levels evaluated this bar. 0 if no levels were
        present. Allows diagnostics to distinguish "detector produced nothing"
        from "detector found levels but none broke down".
    """
    signal: Optional[S2Signal]
    rejection_reason: Optional[str]    # None iff signal is not None
    filter_reached: str
    candidate_levels_checked: int


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------

def _is_nan(value: float) -> bool:
    """Return True if value is NaN. Assumes value is a Python float."""
    return math.isnan(value)


def _passes_breakdown(
    close_price: float,
    level_price: float,
    breakdown_threshold_pct: float,
) -> bool:
    """
    Return True if close_price confirms a breakdown below level_price.

    Rule: close_price < level_price * (1 - breakdown_threshold_pct)

    A wick below support is insufficient — only a body close qualifies.
    The breakdown_threshold_pct provides a buffer to exclude candles that
    barely graze below the level within noise.
    """
    return close_price < level_price * (1.0 - breakdown_threshold_pct)


def _passes_volume(
    volume: float,
    volume_sma_20: float,
    volume_multiplier: float,
) -> bool:
    """
    Return True if current bar volume confirms the breakdown.

    Rule: volume >= volume_multiplier * volume_sma_20

    volume_sma_20 excludes the current bar (guaranteed by indicators/volume.py).
    This function trusts that invariant.
    """
    return volume >= volume_multiplier * volume_sma_20


def _select_best_level(candidates: list[SupportLevel]) -> SupportLevel:
    """
    Select the single best level from a non-empty list of fully-qualified
    candidates (those passing both breakdown and volume filters).

    Selection priority (deterministic):
        1. Highest touch_count (primary key).
        2. Highest last_touch_bar (secondary key — most recent level).

    Both criteria use standard integer comparison.
    If only one candidate is present, it is returned directly.
    """
    return max(candidates, key=lambda lvl: (lvl.touch_count, lvl.last_touch_bar))


# ---------------------------------------------------------------------------
# Main signal evaluation function
# ---------------------------------------------------------------------------

def evaluate_s2_signal(
    bar: S2BarData,
    indicators: S2Indicators,
    regime: str,
    active_levels: list[SupportLevel],
    params: S2Params,
) -> S2EvaluationResult:
    """
    Evaluate a single bar for an S2 breakdown short entry signal.

    RETURNS A RESULT FOR EVERY BAR — whether a signal fires or not.
    The engine uses rejection_reason and filter_reached for signal_log
    population even when result.signal is None.

    EVALUATION SEQUENCE:
        1. Explicit None guard on active_levels.
        2. Warmup check: ATR and volume_sma_20 must both be non-NaN.
        3. Active levels check: active_levels must be non-empty.
        4. For each active level, evaluate independently:
               a. Breakdown: close < level * (1 - breakdown_threshold_pct)
               b. Volume:    volume >= volume_multiplier * volume_sma_20
           Collect levels passing breakdown only (for rejection attribution).
           Collect levels passing both (candidates for signal).
        5. Rejection logic (if no level fully qualifies):
               - If at least one level passed breakdown but none passed volume:
                 rejection_reason = VOLUME_FILTER_FAILED
                 filter_reached   = 'VOLUME'
               - If no level passed breakdown:
                 rejection_reason = BREAKDOWN_NOT_CONFIRMED
                 filter_reached   = 'BREAKDOWN'
           The rejection reason reflects the deepest filter reached by at
           least one candidate level — not a statement about all levels.
        6. Select best fully-qualified level (highest touch_count;
           highest last_touch_bar on tie).
        7. Compute stop and target.
           SHORT VALIDITY:
               stop_price   must be > entry_price
               target_price must be < entry_price
           If either condition fails, return REJECTION_INVALID_TRADE_STRUCTURE
           with filter_reached = 'STOP_VALIDATION'.
        8. Return confirmed S2Signal.

    STOP AND TARGET:
        stop   = level_price + stop_atr_multiplier * atr_14
                 Stop is placed ABOVE the broken level (now resistance).
        target = entry_price - target_atr_multiplier * atr_14
                 Target is BELOW entry price.

    Args:
        bar:           Bar data for bar i. close_price and volume are used.
        indicators:    Pre-computed indicator values at bar i.
        regime:        Regime label at bar i (for logging; not used in conditions).
        active_levels: Support levels from bars [start..i-1] only.
                       Must be a list (not None). Engine enforces the
                       no-lookahead boundary; this module trusts its input.
        params:        S2Params from config/params.py.

    Returns:
        S2EvaluationResult: Always non-None. Check result.signal for trade entry.

    Raises:
        ValueError: active_levels is None (programming error).
    """

    # -------------------------------------------------------------------
    # GUARD: active_levels must not be None
    # The engine contract requires a list. Passing None is a programming
    # error and must fail explicitly rather than raise AttributeError later.
    # -------------------------------------------------------------------

    if active_levels is None:
        raise ValueError(
            "active_levels must be a list[SupportLevel], got None. "
            "The engine must pass an empty list when no levels are available, "
            "not None."
        )

    # -------------------------------------------------------------------
    # STEP 1: WARMUP CHECK
    # ATR is required for stop computation.
    # volume_sma_20 is required for the volume filter.
    # Both must be non-NaN before any further evaluation.
    # -------------------------------------------------------------------

    if _is_nan(indicators.atr_14):
        return S2EvaluationResult(
            signal=None,
            rejection_reason=REJECTION_WARMUP_INCOMPLETE,
            filter_reached="WARMUP",
            candidate_levels_checked=0,
        )

    if _is_nan(indicators.volume_sma_20):
        return S2EvaluationResult(
            signal=None,
            rejection_reason=REJECTION_WARMUP_INCOMPLETE,
            filter_reached="WARMUP",
            candidate_levels_checked=0,
        )

    # -------------------------------------------------------------------
    # STEP 2: ACTIVE LEVELS CHECK
    # An empty list means the detector found nothing relevant for this bar.
    # This is distinct from "levels exist but none broke down."
    # -------------------------------------------------------------------

    if not active_levels:
        return S2EvaluationResult(
            signal=None,
            rejection_reason=REJECTION_NO_ACTIVE_LEVELS,
            filter_reached="NO_LEVELS",
            candidate_levels_checked=0,
        )

    n_levels: int = len(active_levels)

    # -------------------------------------------------------------------
    # STEP 3: EVALUATE BREAKDOWN AND VOLUME FOR EACH ACTIVE LEVEL
    # -------------------------------------------------------------------

    # Levels passing the breakdown filter (used for rejection attribution).
    breakdown_passed_levels: list[SupportLevel] = []
    # Levels passing both breakdown AND volume (candidates for signal).
    fully_qualified_levels: list[SupportLevel] = []

    for level in active_levels:
        breakdown_ok = _passes_breakdown(
            close_price=bar.close_price,
            level_price=level.level_price,
            breakdown_threshold_pct=params.breakdown_threshold_pct,
        )
        if not breakdown_ok:
            continue

        breakdown_passed_levels.append(level)

        volume_ok = _passes_volume(
            volume=bar.volume,
            volume_sma_20=indicators.volume_sma_20,
            volume_multiplier=params.volume_multiplier,
        )
        if volume_ok:
            fully_qualified_levels.append(level)

    # -------------------------------------------------------------------
    # STEP 4: REJECTION WHEN NO LEVEL FULLY QUALIFIES
    #
    # The rejection reason reflects the deepest filter reached by at
    # least one candidate level:
    #   VOLUME_FILTER_FAILED:      at least one level passed breakdown,
    #                              but no level passed volume.
    #   BREAKDOWN_NOT_CONFIRMED:   no level reached the volume check.
    # -------------------------------------------------------------------

    if not fully_qualified_levels:
        if breakdown_passed_levels:
            # At least one level broke down but no level met the volume
            # requirement. Volume was the binding constraint.
            return S2EvaluationResult(
                signal=None,
                rejection_reason=REJECTION_VOLUME_FILTER_FAILED,
                filter_reached="VOLUME",
                candidate_levels_checked=n_levels,
            )
        else:
            # No level produced a confirmed close-below-support breakdown.
            return S2EvaluationResult(
                signal=None,
                rejection_reason=REJECTION_BREAKDOWN_NOT_CONFIRMED,
                filter_reached="BREAKDOWN",
                candidate_levels_checked=n_levels,
            )

    # -------------------------------------------------------------------
    # STEP 5: SELECT BEST LEVEL
    # Primary: highest touch_count. Secondary: highest last_touch_bar.
    # -------------------------------------------------------------------

    selected_level: SupportLevel = _select_best_level(fully_qualified_levels)

    # -------------------------------------------------------------------
    # STEP 6: COMPUTE STOP AND TARGET
    #
    # SHORT TRADE ANCHORING:
    #   stop   = level_price + stop_atr_multiplier * atr_14
    #            Stop is placed ABOVE the broken support level (now resistance).
    #
    #   target = entry_price - target_atr_multiplier * atr_14
    #            Target is BELOW entry — price must decline for the short
    #            to profit.
    # -------------------------------------------------------------------

    entry_price: float  = bar.close_price
    stop_price: float   = (
        selected_level.level_price + params.stop_atr_multiplier * indicators.atr_14
    )
    target_price: float = entry_price - params.target_atr_multiplier * indicators.atr_14

    # -------------------------------------------------------------------
    # STEP 7: VALIDATE SHORT TRADE INVARIANTS
    #
    #   stop_price   must be > entry_price  (stop above entry for short)
    #   target_price must be < entry_price  (target below entry for short)
    # -------------------------------------------------------------------

    if stop_price <= entry_price or target_price >= entry_price:
        return S2EvaluationResult(
            signal=None,
            rejection_reason=REJECTION_INVALID_TRADE_STRUCTURE,
            filter_reached="STOP_VALIDATION",
            candidate_levels_checked=n_levels,
        )

    stop_distance:   float = stop_price   - entry_price    # always positive
    target_distance: float = entry_price  - target_price   # always positive
    planned_r_ratio: float = target_distance / stop_distance

    # -------------------------------------------------------------------
    # STEP 8: COMPUTE VOLUME RATIO FOR DIAGNOSTIC STORAGE
    # volume_sma_20 is guaranteed non-NaN (checked in step 1).
    # Guard against zero for defensive correctness.
    # -------------------------------------------------------------------

    if indicators.volume_sma_20 > 0.0:
        volume_ratio_at_entry = bar.volume / indicators.volume_sma_20
    else:
        volume_ratio_at_entry = float("nan")

    # -------------------------------------------------------------------
    # STEP 9: BUILD SIGNAL
    # -------------------------------------------------------------------

    signal = S2Signal(
        bar_index=bar.bar_index,
        timestamp=bar.timestamp,
        entry_price=entry_price,
        stop_price=stop_price,
        target_price=target_price,
        stop_distance=stop_distance,
        target_distance=target_distance,
        planned_r_ratio=planned_r_ratio,
        regime=regime,
        signal_reason=SIGNAL_FIRED,
        detector_variant=selected_level.detector_variant,
        support_level_price=selected_level.level_price,
        level_touch_count=selected_level.touch_count,
        level_age_bars=bar.bar_index - selected_level.first_touch_bar,
        level_first_touch_bar=selected_level.first_touch_bar,
        level_last_touch_bar=selected_level.last_touch_bar,
        volume_at_entry=bar.volume,
        volume_sma_20_at_entry=indicators.volume_sma_20,
        volume_ratio_at_entry=volume_ratio_at_entry,
        atr_14_at_entry=indicators.atr_14,
    )

    return S2EvaluationResult(
        signal=signal,
        rejection_reason=None,
        filter_reached="SIGNAL_FIRED",
        candidate_levels_checked=n_levels,
    )
#```
#
#---
#
#**C. Verification Checklist**
#```
#IMPORT
#□ python -c "from strategies.s2_mvs import (evaluate_s2_signal, S2Signal,
#             S2EvaluationResult, S2BarData, S2Indicators,
#             REJECTION_INVALID_TRADE_STRUCTURE)" — no errors.
#□ Old constant REJECTION_INVALID_STOP does not exist anywhere in the file:
#  grep "REJECTION_INVALID_STOP" strategies/s2_mvs.py → zero matches.
#□ Old value "INVALID_STOP_BELOW_ENTRY" does not exist in the file:
#  grep "INVALID_STOP_BELOW_ENTRY" strategies/s2_mvs.py → zero matches.
#□ Only these harness module imports:
#    from config.params import S2Params
#    from detectors.support import SupportLevel
#  grep for other harness module imports → zero matches.
#
#RENAMED CONSTANT
#□ REJECTION_INVALID_TRADE_STRUCTURE == "INVALID_SHORT_TRADE_STRUCTURE"
#□ Both the constant name and value reflect both invalid cases.
#□ All usages inside the file use REJECTION_INVALID_TRADE_STRUCTURE
#  (no hardcoded string "INVALID_STOP_BELOW_ENTRY" anywhere).
#
#None GUARD ON active_levels
#□ evaluate_s2_signal(bar, indicators, regime, active_levels=None, params)
#  raises ValueError with "None" in the message.
#□ evaluate_s2_signal(bar, indicators, regime, active_levels=[], params)
#  does NOT raise — proceeds to REJECTION_NO_ACTIVE_LEVELS.
#
#S2Indicators — relative_volume REMOVED
#□ S2Indicators has exactly two fields: atr_14 and volume_sma_20.
#□ Constructing S2Indicators(atr_14=2.0, volume_sma_20=1000.0) succeeds.
#□ S2Indicators does NOT accept a relative_volume argument:
#  S2Indicators(atr_14=2.0, volume_sma_20=1000.0, relative_volume=1.5)
#  raises TypeError.
#□ grep "relative_volume" strategies/s2_mvs.py:
#  The only occurrence is in S2Signal.volume_ratio_at_entry computation
#  (which is computed internally, not from a relative_volume field).
#  Actually: grep should return zero results for "relative_volume" since
#  the field is gone and the local variable is named volume_ratio_at_entry.
#  → zero matches for "relative_volume".
#
#S2BarData — MINIMAL SHAPE
#□ S2BarData has exactly four fields: bar_index, timestamp, close_price, volume.
#□ Constructing S2BarData(bar_index=100, timestamp=<dt>,
#                          close_price=100.0, volume=5000.0) succeeds.
#□ S2BarData does NOT accept open_price, high_price, or low_price:
#  S2BarData(..., open_price=99.0) raises TypeError.
#□ S2BarData docstring explains why open/high/low are excluded (not accident).
#
#MISLEADING STOP EXPLANATION ABSENT
#□ The phrase "entry already very extended below level" does not appear
#  in the file.
#□ The phrase "stop nearly unreachable" does not appear in the file.
#□ Step 7 docstring states only the two exact validity rules.
#
#TIE-LOGGING CLAIM ABSENT
#□ The phrase "logged" does not appear in the _select_best_level docstring.
#□ _select_best_level docstring does not claim any behavior beyond selection.
#
#REJECTION SEMANTICS — DOCSTRING PRECISION
#□ S2EvaluationResult docstring includes the phrase "deepest filter reached
#  by at least one candidate level".
#□ evaluate_s2_signal docstring Step 5 says "at least one level passed
#  breakdown" for VOLUME_FILTER_FAILED.
#□ Neither docstring claims the rejection reason describes ALL levels.
#
#BEHAVIORAL CORRECTNESS (unchanged from prior checklist)
#□ active_levels=[], valid indicators: REJECTION_NO_ACTIVE_LEVELS.
#□ close=99.6, level=100.0, threshold=0.003: breakdown passes (99.6 < 99.7).
#□ close=99.7, level=100.0: 99.7 < 99.7 is False → breakdown fails.
#□ low=98 but close=100.5: breakdown fails (close-only rule).
#□ All levels fail breakdown → REJECTION_BREAKDOWN_NOT_CONFIRMED,
#  filter_reached='BREAKDOWN'.
#□ One level passes breakdown, volume fails → REJECTION_VOLUME_FILTER_FAILED,
#  filter_reached='VOLUME'.
#□ stop_price <= entry_price → REJECTION_INVALID_TRADE_STRUCTURE,
#  filter_reached='STOP_VALIDATION'.
#□ target_price >= entry_price → REJECTION_INVALID_TRADE_STRUCTURE,
#  filter_reached='STOP_VALIDATION'.
#□ Both stop and target violations in same call → same rejection
#  (first condition `stop_price <= entry_price or target_price >= entry_price`).
#
#STOP/TARGET COMPUTATION
#□ level=100.0, atr=2.0, stop_atr_mult=0.5:
#  stop = 100.0 + 0.5*2.0 = 101.0 (ABOVE entry for short).
#□ entry=99.5, atr=2.0, target_atr_mult=2.0:
#  target = 99.5 - 2.0*2.0 = 95.5 (BELOW entry for short).
#□ stop_distance   = 101.0 - 99.5 = 1.5 (positive).
#□ target_distance = 99.5  - 95.5 = 4.0 (positive).
#□ planned_r_ratio = 4.0 / 1.5 ≈ 2.667.
#
#VOLUME RATIO COMPUTED INTERNALLY
#□ volume=3000, volume_sma_20=2000:
#  result.signal.volume_ratio_at_entry == 1.5.
#□ volume_sma_20=0.0 (degenerate):
#  result.signal.volume_ratio_at_entry == float('nan').
#
#SIGNAL_FIRED ONLY ON SUCCESS
#□ No path sets filter_reached='SIGNAL_FIRED' when signal is None.
#  grep 'SIGNAL_FIRED' strategies/s2_mvs.py:
#  Occurrences only in: constant definition, signal_reason assignment,
#  filter_reached of final return. None co-located with signal=None.
#
#LEVEL SELECTION
#□ Two candidates: (touch_count=5, last_touch_bar=50) vs (touch_count=3, last=80):
#  Selected has touch_count=5.
#□ Two candidates: (touch_count=4, last=40) vs (touch_count=4, last=60):
#  Selected has last_touch_bar=60.
#□ Single candidate: returned directly.
#
#PURE FUNCTION
#□ Calling evaluate_s2_signal twice with identical inputs → identical output.
#□ active_levels list is not modified by evaluate_s2_signal().
#□ No module-level mutable state in the file.