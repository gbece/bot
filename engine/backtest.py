# engine/backtest.py
#
# Responsibility: Bar-by-bar backtest orchestration.
#
# The engine:
#   - iterates bar by bar over the prepared 4H dataset
#   - manages at most one open trade at a time
#   - calls the supplied strategy evaluation function on each eligible bar
#   - applies stop/target exit logic with strict phase ordering
#   - records every evaluated bar into a signal log
#   - records every trade (closed or open-at-end) into TradeRecord objects
#   - returns a BacktestResult
#
# The engine does NOT:
#   - compute indicators
#   - define strategy rules
#   - detect support levels (it calls a supplied detector_fn for S2)
#   - format diagnostics or reports
#
# PHASE ORDER (enforced structurally per bar):
#   Phase A: warmup / eligibility guard
#   Phase B: manage existing open trade (stop/target check)
#   Phase C: S2 only — refresh active levels from bars strictly before i
#   Phase D: evaluate new signal (only if no trade open after Phase B)
#   Phase E: append signal-log row for bar i

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Union

import pandas as pd

from accounting.trades import TradeRecord, close_trade
from config.params import (
    DetectorAParams,
    DetectorBParams,
    ResearchParams,
)
from detectors.support import SupportLevel
from strategies.l2_mvs import (
    L2BarData,
    L2EvaluationResult,
    L2Indicators,
    L2PendingTouchState,
    L2SignalMode,
    evaluate_l2_signal_nextbar,
)
from strategies.s2_mvs import S2BarData, S2EvaluationResult, S2Indicators


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

VALID_STRATEGY_TYPES: frozenset[str] = frozenset({"L2", "S2"})

# Required columns in price_df for all strategy types.
_PRICE_DF_REQUIRED: list[str] = ["timestamp", "open", "high", "low", "close", "volume"]

# Required indicator columns per strategy type.
_L2_INDICATOR_REQUIRED: list[str] = [
    "ema_21", "atr_14", "daily_sma200", "ema_slope_positive"
]
_S2_INDICATOR_REQUIRED: list[str] = ["atr_14", "volume_sma_20"]

# Placeholder used in signal log when Phase D was not reached.
_NOT_EVALUATED: str = "NOT_EVALUATED"

# Canonical column list for the signal log DataFrame.
# Used as the schema for the empty-DataFrame fallback and as documentation.
# Must match the keys produced by _make_log_row().
_SIGNAL_LOG_COLUMNS: list[str] = [
    "bar_index",
    "timestamp",
    "strategy_name",
    "mode",
    "regime",
    "trade_open_at_bar_start",
    "exit_this_bar",
    "exit_reason_this_bar",
    "signal_evaluated",
    "signal_fired",
    "rejection_reason",
    "filter_reached",
    "candidate_levels_checked",
    "pending_state_active",
    "detector_variant",
]


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class BacktestConfigError(ValueError):
    """Raised for invalid run_backtest configuration."""


# ---------------------------------------------------------------------------
# BacktestResult
# ---------------------------------------------------------------------------

@dataclass
class BacktestResult:
    """
    Output of a single backtest run.

    trades:       All trades (closed and open-at-end). Open trades have
                  exit fields = None. Never synthesized-closed by the engine.
    signal_log:   One row per evaluated bar (including warmup rejections).
    equity_curve: Cumulative net-R from closed trades only, indexed by
                  exit_timestamp. Empty Series if no closed trades.
    run_metadata: Run configuration summary for audit trail.
    """
    trades: list[TradeRecord]
    signal_log: pd.DataFrame
    equity_curve: pd.Series
    run_metadata: dict


# ---------------------------------------------------------------------------
# Input validation
# ---------------------------------------------------------------------------

def _validate_inputs(
    price_df: pd.DataFrame,
    indicators_df: pd.DataFrame,
    strategy_type: str,
    regime_series: pd.Series,
    mode: Optional[L2SignalMode],
    strategy_fn: object,
    detector_fn: Optional[object],
    detector_params: Optional[Union[DetectorAParams, DetectorBParams]],
) -> None:
    """
    Raise BacktestConfigError for any configuration problem before the loop.

    All checks are explicit. No silent defaults.

    STRATEGY_FN TYPE AND CALLABILITY POLICY:
        strategy_fn is annotated as `object` because its callability is not
        universally required. The actual requirement depends on dispatch path:

          - strategy_type == "S2":
              strategy_fn IS called in the bar loop → must be callable.
          - strategy_type == "L2" and mode != L2_VARIANT_NEXTBAR:
              strategy_fn IS called in the bar loop → must be callable.
          - strategy_type == "L2" and mode == L2_VARIANT_NEXTBAR:
              strategy_fn is NOT called. The engine calls
              evaluate_l2_signal_nextbar directly. strategy_fn is accepted
              as a parameter for interface consistency only, and callability
              is NOT required or validated.

        This validation policy mirrors the actual runtime dispatch exactly.
    """
    if strategy_type not in VALID_STRATEGY_TYPES:
        raise BacktestConfigError(
            f"Unsupported strategy_type: {strategy_type!r}. "
            f"Must be one of {sorted(VALID_STRATEGY_TYPES)}."
        )

    # Required price_df columns
    missing_price = [c for c in _PRICE_DF_REQUIRED if c not in price_df.columns]
    if missing_price:
        raise BacktestConfigError(
            f"price_df is missing required columns: {missing_price}."
        )

    # Required indicator columns per strategy type
    required_ind = (
        _L2_INDICATOR_REQUIRED if strategy_type == "L2" else _S2_INDICATOR_REQUIRED
    )
    missing_ind = [c for c in required_ind if c not in indicators_df.columns]
    if missing_ind:
        raise BacktestConfigError(
            f"indicators_df is missing required columns for {strategy_type}: "
            f"{missing_ind}."
        )

    # Length and index compatibility
    if len(price_df) != len(indicators_df):
        raise BacktestConfigError(
            f"price_df length ({len(price_df)}) != "
            f"indicators_df length ({len(indicators_df)})."
        )
    if not price_df.index.equals(indicators_df.index):
        raise BacktestConfigError(
            "price_df and indicators_df have different indices. "
            "Both must share the same 0-based RangeIndex from ValidatedOHLCV."
        )
    if len(regime_series) != len(price_df):
        raise BacktestConfigError(
            f"regime_series length ({len(regime_series)}) != "
            f"price_df length ({len(price_df)})."
        )
    if not regime_series.index.equals(price_df.index):
        raise BacktestConfigError(
            "regime_series and price_df have different indices."
        )

    if len(price_df) == 0:
        raise BacktestConfigError("price_df is empty. No bars to evaluate.")

    # L2-specific validation: mode must be present and correctly typed
    # before we can determine whether strategy_fn callability is required.
    if strategy_type == "L2":
        if mode is None:
            raise BacktestConfigError(
                "mode must be specified for strategy_type='L2'. "
                "Pass an L2SignalMode value."
            )
        if not isinstance(mode, L2SignalMode):
            raise BacktestConfigError(
                f"mode must be an instance of L2SignalMode, "
                f"got {type(mode).__name__} ({mode!r}). "
                "Do not pass a raw string or integer as mode."
            )

    # strategy_fn callability: validated only when strategy_fn is actually
    # called during the bar loop. For L2_VARIANT_NEXTBAR, strategy_fn is
    # never called, so callability is not required and not checked.
    _strategy_fn_is_used: bool = (
        strategy_type == "S2"
        or (strategy_type == "L2" and mode != L2SignalMode.L2_VARIANT_NEXTBAR)
    )
    if _strategy_fn_is_used and not callable(strategy_fn):
        raise BacktestConfigError(
            f"strategy_fn must be callable for strategy_type={strategy_type!r} "
            f"mode={mode!r}, got {type(strategy_fn).__name__}."
        )

    # S2-specific validation: detector_fn and detector_params
    if strategy_type == "S2":
        if detector_fn is None:
            raise BacktestConfigError(
                "detector_fn must be supplied for strategy_type='S2'. "
                "Pass detect_support_levels_variant_a or _variant_b."
            )
        if not callable(detector_fn):
            raise BacktestConfigError(
                f"detector_fn must be callable, got {type(detector_fn).__name__}."
            )
        if detector_params is None:
            raise BacktestConfigError(
                "detector_params must be supplied for strategy_type='S2'. "
                "Pass a DetectorAParams or DetectorBParams instance."
            )


# ---------------------------------------------------------------------------
# Indicator extraction helpers
# ---------------------------------------------------------------------------

def _extract_l2_indicators(indicators_df: pd.DataFrame, i: int) -> L2Indicators:
    """
    Extract L2Indicators scalars from indicators_df row i.

    ema_slope_positive is object dtype (True / False / pd.NA from
    compute_ema_slope). pd.NA is converted to None before constructing
    L2Indicators, as required by L2Indicators.__post_init__.
    """
    row = indicators_df.iloc[i]

    slope_raw = row["ema_slope_positive"]
    # pd.isna handles pd.NA, float NaN, and None uniformly.
    if pd.isna(slope_raw):
        ema_slope_bool: Optional[bool] = None
    else:
        ema_slope_bool = bool(slope_raw)

    return L2Indicators(
        ema_21=float(row["ema_21"]),
        atr_14=float(row["atr_14"]),
        daily_sma200=float(row["daily_sma200"]),
        ema_slope_positive=ema_slope_bool,
    )


def _extract_s2_indicators(indicators_df: pd.DataFrame, i: int) -> S2Indicators:
    """
    Extract S2Indicators scalars from indicators_df row i.
    """
    row = indicators_df.iloc[i]
    return S2Indicators(
        atr_14=float(row["atr_14"]),
        volume_sma_20=float(row["volume_sma_20"]),
    )


# ---------------------------------------------------------------------------
# Exit evaluation
# ---------------------------------------------------------------------------

def _evaluate_exit(
    open_trade: TradeRecord,
    bar_row: pd.Series,
) -> Optional[tuple[str, float]]:
    """
    Check if the open trade should be exited on this bar.

    Returns (exit_reason, exit_price) or None if no exit.

    SAME-BAR CONFLICT RULE:
        If both stop and target are hit on the same bar, STOP wins.
        This is the conservative assumption — a favorable same-bar
        resolution would be a form of lookahead into intrabar order flow.

    LONG exits:
        stop hit:   low_price <= stop_price
        target hit: high_price >= target_price

    SHORT exits:
        stop hit:   high_price >= stop_price
        target hit: low_price <= target_price
    """
    low_price: float  = float(bar_row["low"])
    high_price: float = float(bar_row["high"])

    if open_trade.direction == "LONG":
        stop_hit: bool   = low_price  <= open_trade.stop_price
        target_hit: bool = high_price >= open_trade.target_price
    else:  # SHORT
        stop_hit   = high_price >= open_trade.stop_price
        target_hit = low_price  <= open_trade.target_price

    # Stop wins on same-bar conflict.
    if stop_hit:
        return ("STOP_HIT", open_trade.stop_price)
    if target_hit:
        return ("TARGET_HIT", open_trade.target_price)
    return None


# ---------------------------------------------------------------------------
# Trade creation helpers
# ---------------------------------------------------------------------------

def _create_l2_trade(
    trade_id: int,
    strategy_name: str,
    sig,  # L2Signal
) -> TradeRecord:
    """
    Create a TradeRecord from a confirmed L2Signal.

    All entry-time fields are populated. Exit fields remain None until
    close_trade() is called by the engine at exit time.
    """
    return TradeRecord(
        trade_id=trade_id,
        strategy=strategy_name,
        mode=sig.mode.value,
        direction="LONG",
        entry_bar_index=sig.bar_index,
        entry_timestamp=sig.timestamp,
        entry_price=sig.entry_price,
        stop_price=sig.stop_price,
        target_price=sig.target_price,
        stop_distance=sig.stop_distance,
        target_distance=sig.target_distance,
        planned_r_ratio=sig.planned_r_ratio,
        regime=sig.regime,
        # L2-specific fields
        ema_21_at_entry=sig.ema_21_at_entry,
        atr_14_at_entry=sig.atr_14_at_entry,
        daily_sma200_at_entry=sig.daily_sma200_at_entry,
        macro_filter_passed=sig.macro_filter_passed,
        ema_touch_confirmed=sig.ema_touch_confirmed,
        ema_slope_at_entry=None,     # Not used in MVS; ESS extension point.
        # S2-specific fields — None for L2 trades
        support_level_price=None,
        level_touch_count=None,
        level_age_bars=None,
        level_first_touch_bar=None,
        volume_ratio_at_entry=None,
        detector_variant=None,
    )


def _create_s2_trade(
    trade_id: int,
    strategy_name: str,
    sig,  # S2Signal
) -> TradeRecord:
    """
    Create a TradeRecord from a confirmed S2Signal.

    All entry-time fields are populated. Exit fields remain None until
    close_trade() is called by the engine at exit time.

    atr_14_at_entry is populated from sig.atr_14_at_entry — it was
    computed at signal time and must not be discarded here.
    """
    return TradeRecord(
        trade_id=trade_id,
        strategy=strategy_name,
        mode=sig.detector_variant,    # 'A' or 'B' serves as the mode label for S2.
        direction="SHORT",
        entry_bar_index=sig.bar_index,
        entry_timestamp=sig.timestamp,
        entry_price=sig.entry_price,
        stop_price=sig.stop_price,
        target_price=sig.target_price,
        stop_distance=sig.stop_distance,
        target_distance=sig.target_distance,
        planned_r_ratio=sig.planned_r_ratio,
        regime=sig.regime,
        # S2-specific fields
        atr_14_at_entry=sig.atr_14_at_entry,        # Preserved — not None.
        support_level_price=sig.support_level_price,
        level_touch_count=sig.level_touch_count,
        level_age_bars=sig.level_age_bars,
        level_first_touch_bar=sig.level_first_touch_bar,
        volume_ratio_at_entry=sig.volume_ratio_at_entry,
        detector_variant=sig.detector_variant,
        # L2-specific fields — None for S2 trades
        ema_21_at_entry=None,
        daily_sma200_at_entry=None,
        macro_filter_passed=None,
        ema_touch_confirmed=None,
        ema_slope_at_entry=None,
    )


# ---------------------------------------------------------------------------
# Signal log row builder
# ---------------------------------------------------------------------------

def _make_log_row(
    bar_index: int,
    timestamp: object,
    strategy_name: str,
    mode_label: Optional[str],
    regime: str,
    trade_open_at_bar_start: bool,
    exit_this_bar: bool,
    exit_reason_this_bar: Optional[str],
    signal_evaluated: bool,
    signal_fired: bool,
    rejection_reason: Optional[str],
    filter_reached: str,
    candidate_levels_checked: Optional[int],
    pending_state_active: Optional[bool],
    detector_variant: Optional[str],
) -> dict:
    """
    Build a single signal-log row dict for one bar.

    Called in Phase E for every bar including warmup bars. Warmup bars
    have signal_evaluated=False and rejection_reason='WARMUP_INCOMPLETE'.

    The returned dict keys match _SIGNAL_LOG_COLUMNS exactly.
    """
    return {
        "bar_index":                bar_index,
        "timestamp":                timestamp,
        "strategy_name":            strategy_name,
        "mode":                     mode_label,
        "regime":                   regime,
        "trade_open_at_bar_start":  trade_open_at_bar_start,
        "exit_this_bar":            exit_this_bar,
        "exit_reason_this_bar":     exit_reason_this_bar,
        "signal_evaluated":         signal_evaluated,
        "signal_fired":             signal_fired,
        "rejection_reason":         rejection_reason,
        "filter_reached":           filter_reached,
        "candidate_levels_checked": candidate_levels_checked,
        "pending_state_active":     pending_state_active,
        "detector_variant":         detector_variant,
    }


# ---------------------------------------------------------------------------
# Equity curve builder
# ---------------------------------------------------------------------------

def _build_equity_curve(trades: list[TradeRecord]) -> pd.Series:
    """
    Build a cumulative net-R equity curve from closed trades only.

    Indexed by exit_timestamp. Cumulative sum of r_multiple_net.
    Open-at-end trades (exit_timestamp is None) are excluded.
    Returns an empty Series if no closed trades exist.

    Not compounded. Not dollar-sized. Pure R-based.
    """
    closed_pairs = [
        (t.exit_timestamp, t.r_multiple_net)
        for t in trades
        if t.exit_timestamp is not None and t.r_multiple_net is not None
    ]
    if not closed_pairs:
        return pd.Series(dtype=float, name="cumulative_net_r")

    timestamps, r_values = zip(*closed_pairs)
    eq = pd.Series(list(r_values), index=list(timestamps), name="cumulative_net_r")
    return eq.cumsum()


# ---------------------------------------------------------------------------
# Main backtest function
# ---------------------------------------------------------------------------

def run_backtest(
    price_df: pd.DataFrame,
    indicators_df: pd.DataFrame,
    strategy_type: str,
    strategy_fn: object,
    params: ResearchParams,
    strategy_name: str,
    regime_series: pd.Series,
    run_id: str,
    mode: Optional[L2SignalMode] = None,
    detector_fn: Optional[object] = None,
    detector_params: Optional[Union[DetectorAParams, DetectorBParams]] = None,
) -> BacktestResult:
    """
    Run a bar-by-bar backtest on the supplied price and indicator data.

    PHASE ORDER (enforced structurally, not just described):
        For each bar i:
        Phase A: warmup / eligibility guard — skip bar if i < warmup_cutoff.
        Phase B: manage existing open trade — check stop/target.
                 If exit fires: close trade, append to trades, clear open_trade.
        Phase C: S2 only — recompute active support levels from bars [0..i-1].
        Phase D: evaluate new signal — only if open_trade is None after Phase B.
                 If signal fires: create TradeRecord, set as open_trade.
        Phase E: append signal-log row — always, for every bar.

    STOP/TARGET CONFLICT (same-bar):
        If both stop and target are hit on the same bar, STOP wins.

    CONCURRENT TRADES:
        At most one open trade at any time. Phase D is skipped if a trade
        remains open after Phase B.

    OPEN TRADE AT END:
        If a trade is still open when the dataset is exhausted, it is added
        to the trades list with exit fields = None. No synthetic close.

    STRATEGY DISPATCH:
        strategy_type='L2', mode != L2_VARIANT_NEXTBAR → strategy_fn called.
        strategy_type='L2', mode == L2_VARIANT_NEXTBAR → evaluate_l2_signal_nextbar
            called directly (different signature and return type).
            strategy_fn is accepted but never invoked for this mode.
        strategy_type='S2' → strategy_fn called.
        Branching is explicit. No duck typing.

    WARMUP SOURCE:
        L2 non-NEXTBAR:     params.l2.warmup_bars_4h
        L2_VARIANT_NEXTBAR: params.l2_nextbar_variant.warmup_bars_4h
        S2:                 params.s2.warmup_bars_4h

    Args:
        price_df:        Validated 4H OHLCV DataFrame with 0-based RangeIndex.
                         Required columns: timestamp, open, high, low, close, volume.
        indicators_df:   Pre-computed indicators, same 0-based RangeIndex.
                         L2 required: ema_21, atr_14, daily_sma200, ema_slope_positive.
                         S2 required: atr_14, volume_sma_20.
        strategy_type:   'L2' or 'S2'.
        strategy_fn:     Annotated as `object` because callability is not
                         universally required. Callability contract by path:
                           - S2: must be callable (validated).
                           - L2 non-NEXTBAR: must be callable (validated).
                           - L2 NEXTBAR: never called; callability not required
                             and not validated. Any value accepted.
        params:          Full ResearchParams instance. Source of all frozen params.
        strategy_name:   Label stored in TradeRecord and run_metadata.
                         E.g. 'L2_MVS', 'S2_MVS_A'.
        regime_series:   Regime labels aligned to price_df index (same length,
                         same index). Values are strings from indicators/regime.py.
        run_id:          Unique run identifier for audit trail.
        mode:            Required for strategy_type='L2'. Must be an L2SignalMode.
                         None for strategy_type='S2'.
        detector_fn:     Required and must be callable for strategy_type='S2'.
                         Accepts (bars_slice, detector_params) → list[SupportLevel].
                         None for strategy_type='L2'.
        detector_params: Required for strategy_type='S2'. DetectorAParams or
                         DetectorBParams instance.

    Returns:
        BacktestResult: trades, signal_log, equity_curve, run_metadata.

    Raises:
        BacktestConfigError: Any configuration validation failure.
    """
    # ----------------------------------------------------------------
    # Input validation — fail fast before touching any data
    # ----------------------------------------------------------------
    _validate_inputs(
        price_df=price_df,
        indicators_df=indicators_df,
        strategy_type=strategy_type,
        regime_series=regime_series,
        mode=mode,
        strategy_fn=strategy_fn,
        detector_fn=detector_fn,
        detector_params=detector_params,
    )

    # ----------------------------------------------------------------
    # Frequently-used params
    # ----------------------------------------------------------------
    backtest_params      = params.backtest
    fee_rate: float      = backtest_params.fee_rate_per_side
    position_size: float = backtest_params.position_size_normalized

    # Detect NEXTBAR mode once; used in warmup determination and loop dispatch.
    is_l2_nextbar: bool = (
        strategy_type == "L2" and mode == L2SignalMode.L2_VARIANT_NEXTBAR
    )

    # Warmup cutoff: first bar index at which signals may fire.
    # Source depends on strategy type and L2 mode variant.
    if strategy_type == "L2":
        if is_l2_nextbar:
            warmup_cutoff: int = params.l2_nextbar_variant.warmup_bars_4h
        else:
            warmup_cutoff = params.l2.warmup_bars_4h
    else:  # S2
        warmup_cutoff = params.s2.warmup_bars_4h

    # Mode label for signal log rows.
    # L2: the mode enum value string. S2: None (strategy_name carries variant).
    mode_label: Optional[str] = mode.value if mode is not None else None

    # Detector lookback window (S2 only).
    detector_lookback: int = (
        detector_params.lookback_window_bars if detector_params is not None else 0
    )

    # ----------------------------------------------------------------
    # Loop state
    # ----------------------------------------------------------------
    n_bars: int = len(price_df)
    trades: list[TradeRecord] = []
    open_trade: Optional[TradeRecord] = None
    trade_counter: int = 0
    signal_log_rows: list[dict] = []

    # L2_VARIANT_NEXTBAR pending state — owned by the engine.
    # Passed into evaluate_l2_signal_nextbar() and replaced with the
    # returned new_state on every call.
    pending_state: Optional[L2PendingTouchState] = None

    # ----------------------------------------------------------------
    # Bar-by-bar loop
    # ----------------------------------------------------------------
    for i in range(n_bars):

        # Extract current bar scalars once for this iteration.
        bar_row   = price_df.iloc[i]
        timestamp = bar_row["timestamp"]
        regime: str = str(regime_series.iloc[i])

        # ============================================================
        # PHASE A: Warmup / eligibility guard
        # ============================================================
        if i < warmup_cutoff:
            signal_log_rows.append(_make_log_row(
                bar_index=i,
                timestamp=timestamp,
                strategy_name=strategy_name,
                mode_label=mode_label,
                regime=regime,
                trade_open_at_bar_start=False,
                exit_this_bar=False,
                exit_reason_this_bar=None,
                signal_evaluated=False,
                signal_fired=False,
                rejection_reason="WARMUP_INCOMPLETE",
                filter_reached="WARMUP",
                candidate_levels_checked=None,
                pending_state_active=None,
                detector_variant=None,
            ))
            continue

        # Capture open-trade state BEFORE Phase B (for signal log).
        trade_open_at_bar_start: bool = open_trade is not None

        # ============================================================
        # PHASE B: Manage existing open trade
        # ============================================================
        exit_reason_this_bar: Optional[str] = None

        if open_trade is not None:
            exit_result = _evaluate_exit(open_trade, bar_row)
            if exit_result is not None:
                exit_reason, exit_price = exit_result
                close_trade(
                    record=open_trade,
                    exit_bar_index=i,
                    exit_timestamp=timestamp,
                    exit_price=exit_price,
                    exit_reason=exit_reason,
                    position_size=position_size,
                    fee_rate_per_side=fee_rate,
                )
                trades.append(open_trade)
                open_trade = None
                exit_reason_this_bar = exit_reason

        # ============================================================
        # PHASE C: S2 — refresh active support levels from bars [0..i-1]
        #
        # LOOKAHEAD BOUNDARY:
        #   price_df.iloc[start:i] uses iloc with an EXCLUSIVE end at i.
        #   This produces bars at positions [start, ..., i-1].
        #   Bar i (the current evaluation bar) is structurally excluded.
        # ============================================================
        active_levels: list[SupportLevel] = []

        if strategy_type == "S2":
            slice_start = max(0, i - detector_lookback)
            bars_slice = price_df.iloc[slice_start:i]   # bar i excluded by iloc
            if len(bars_slice) > 0:
                active_levels = detector_fn(bars_slice, detector_params)
            # If bars_slice is empty, active_levels remains [].
            # evaluate_s2_signal handles the empty list case explicitly.

        # ============================================================
        # PHASE D: Evaluate new signal
        # Only runs if no trade is open after Phase B.
        # ============================================================
        signal_evaluated: bool          = False
        signal_fired: bool              = False
        rejection_reason: Optional[str] = None
        filter_reached: str             = _NOT_EVALUATED
        candidate_levels_checked: Optional[int] = None
        pending_state_active: Optional[bool]     = None
        detector_variant_label: Optional[str]    = None

        if open_trade is None:
            signal_evaluated = True

            # --------------------------------------------------------
            # L2 strategy dispatch
            # --------------------------------------------------------
            if strategy_type == "L2":
                l2_indicators = _extract_l2_indicators(indicators_df, i)
                l2_bar = L2BarData(
                    bar_index=i,
                    timestamp=timestamp,
                    open_price=float(bar_row["open"]),
                    high_price=float(bar_row["high"]),
                    low_price=float(bar_row["low"]),
                    close_price=float(bar_row["close"]),
                )

                if is_l2_nextbar:
                    # Record whether pending state is active BEFORE the call.
                    pending_state_active = pending_state is not None

                    # evaluate_l2_signal_nextbar has a different signature
                    # and return type. Called directly — not via strategy_fn.
                    eval_result: L2EvaluationResult
                    new_pending: Optional[L2PendingTouchState]
                    eval_result, new_pending = evaluate_l2_signal_nextbar(
                        bar=l2_bar,
                        indicators=l2_indicators,
                        regime=regime,
                        params=params.l2_nextbar_variant,
                        pending_state=pending_state,
                    )
                    # Engine owns pending state. Store the returned state.
                    # None means: no pending touch (clear any prior state).
                    pending_state = new_pending

                else:
                    # Non-NEXTBAR modes: call strategy_fn directly.
                    # strategy_fn is guaranteed callable here (validated above).
                    pending_state_active = None    # Not applicable for same-bar modes.
                    eval_result = strategy_fn(
                        bar=l2_bar,
                        indicators=l2_indicators,
                        regime=regime,
                        mode=mode,
                        params=params.l2,
                    )

                rejection_reason = eval_result.rejection_reason
                filter_reached   = eval_result.filter_reached

                if eval_result.signal is not None:
                    signal_fired = True
                    trade_counter += 1
                    open_trade = _create_l2_trade(
                        trade_id=trade_counter,
                        strategy_name=strategy_name,
                        sig=eval_result.signal,
                    )

            # --------------------------------------------------------
            # S2 strategy dispatch
            # --------------------------------------------------------
            elif strategy_type == "S2":
                s2_indicators = _extract_s2_indicators(indicators_df, i)
                s2_bar = S2BarData(
                    bar_index=i,
                    timestamp=timestamp,
                    close_price=float(bar_row["close"]),
                    volume=float(bar_row["volume"]),
                )

                # strategy_fn is guaranteed callable here (validated above).
                s2_result: S2EvaluationResult = strategy_fn(
                    bar=s2_bar,
                    indicators=s2_indicators,
                    regime=regime,
                    active_levels=active_levels,
                    params=params.s2,
                )

                rejection_reason         = s2_result.rejection_reason
                filter_reached           = s2_result.filter_reached
                candidate_levels_checked = s2_result.candidate_levels_checked

                if s2_result.signal is not None:
                    signal_fired = True
                    detector_variant_label = s2_result.signal.detector_variant
                    trade_counter += 1
                    open_trade = _create_s2_trade(
                        trade_id=trade_counter,
                        strategy_name=strategy_name,
                        sig=s2_result.signal,
                    )

        # ============================================================
        # PHASE E: Append signal-log row for bar i
        # Runs for every bar, including those where a trade was open and
        # Phase D was skipped. Rejections are as mandatory as signals.
        # ============================================================
        signal_log_rows.append(_make_log_row(
            bar_index=i,
            timestamp=timestamp,
            strategy_name=strategy_name,
            mode_label=mode_label,
            regime=regime,
            trade_open_at_bar_start=trade_open_at_bar_start,
            exit_this_bar=exit_reason_this_bar is not None,
            exit_reason_this_bar=exit_reason_this_bar,
            signal_evaluated=signal_evaluated,
            signal_fired=signal_fired,
            rejection_reason=rejection_reason,
            filter_reached=filter_reached,
            candidate_levels_checked=candidate_levels_checked,
            pending_state_active=pending_state_active,
            detector_variant=detector_variant_label,
        ))

    # ----------------------------------------------------------------
    # End of loop
    # ----------------------------------------------------------------

    # If a trade is still open at dataset end, add it to the trade list
    # with exit fields = None. The engine does NOT synthesize a close.
    if open_trade is not None:
        trades.append(open_trade)

    # Build signal log DataFrame.
    # signal_log_rows is guaranteed non-empty: price_df is validated
    # non-empty above, so the bar loop executes at least once and
    # Phase E always appends a row. The empty-schema fallback exists
    # only for defensive schema stability, not as a runtime path.
    if signal_log_rows:
        signal_log_df = pd.DataFrame(signal_log_rows)
    else:
        # Unreachable under valid inputs (price_df non-empty is validated).
        # Provides a schema-stable empty DataFrame if ever reached.
        signal_log_df = pd.DataFrame(columns=_SIGNAL_LOG_COLUMNS)

    equity_curve = _build_equity_curve(trades)

    run_metadata: dict = {
        "run_id":            run_id,
        "strategy_name":     strategy_name,
        "strategy_type":     strategy_type,
        "mode":              mode.value if mode is not None else None,
        "is_l2_nextbar":     is_l2_nextbar,
        "n_bars_total":      n_bars,
        "warmup_cutoff":     warmup_cutoff,
        # max(0, ...) prevents a negative value when the dataset is shorter
        # than the warmup period (should not occur on validated data, but
        # handled defensively).
        "n_bars_evaluated":  max(0, n_bars - warmup_cutoff),
        "total_trades":      len(trades),
        "closed_trades":     sum(1 for t in trades if t.is_closed),
        "open_at_end":       1 if (trades and not trades[-1].is_closed) else 0,
        "data_start":        str(price_df["timestamp"].iloc[0]),
        "data_end":          str(price_df["timestamp"].iloc[-1]),
        "fee_rate":          fee_rate,
        "position_size":     position_size,
    }

    return BacktestResult(
        trades=trades,
        signal_log=signal_log_df,
        equity_curve=equity_curve,
        run_metadata=run_metadata,
    )
#```
#
#---
#
#**C. Verification Checklist**
#```
#TYPING IMPORT — FINAL STATE
#□ The typing import line reads exactly:
#    from typing import Optional, Union
#  grep "^from typing import" engine/backtest.py
#  → exactly one match: "from typing import Optional, Union"
#
#□ "Callable" does not appear anywhere in the file:
#  grep "Callable" engine/backtest.py → zero matches.
#  This confirms Callable was removed from the import and is not used
#  in any annotation, type alias, or comment in the file body.
#
#□ Optional is still used: strategy_fn signatures, detector_fn, mode,
#  rejection_reason, pending_state, and several other annotations.
#
#□ Union is still used: detector_params type hint in both
#  _validate_inputs and run_backtest.
#
#STRATEGY_FN ANNOTATION — FINAL STATE
#□ _validate_inputs() parameter: strategy_fn: object
#□ run_backtest() parameter:     strategy_fn: object
#□ Neither signature contains "Callable":
#  grep "strategy_fn: Callable" engine/backtest.py → zero matches.
#
#DETECTOR_FN ANNOTATION — FINAL STATE
#□ _validate_inputs() parameter: detector_fn: Optional[object]
#□ run_backtest() parameter:     detector_fn: Optional[object] = None
#□ Neither contains "Callable":
#  grep "detector_fn: Optional\[Callable\]" engine/backtest.py → zero matches.
#
#ALL PRIOR BEHAVIOR UNCHANGED
#□ Runtime logic is identical to the previous revision.
#□ Phase order A→B→C→D→E structurally enforced.
#□ strategy_fn callability validated for S2 and L2 non-NEXTBAR.
#□ strategy_fn callability NOT validated for L2_VARIANT_NEXTBAR.
#□ detector_fn validated as callable for S2.
#□ S2 ATR preserved in _create_s2_trade.
#□ n_bars_evaluated = max(0, n_bars - warmup_cutoff).
#□ Warmup source correct per strategy type and mode.
#□ STOP wins same-bar conflict.
#□ All N bars produce exactly N signal-log rows.
#□ _SIGNAL_LOG_COLUMNS module-level constant used for fallback schema.
#□ "co_varnames" absent from file.
#□ "if False" absent from file.