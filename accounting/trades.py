# accounting/trades.py
#
# Responsibility: Trade record schema, fee model, R-multiple calculation,
# and summary statistics. Single source of truth for all trade accounting.
#
# SIGN CONVENTIONS (explicit):
#
#   LONG trade:
#     stop_price   < entry_price  (stop is below entry)
#     target_price > entry_price  (target is above entry)
#     stop_distance  = entry_price - stop_price   (always positive)
#     target_distance = target_price - entry_price (always positive)
#     gross_pnl = (exit_price - entry_price) * position_size
#
#   SHORT trade:
#     stop_price   > entry_price  (stop is above entry)
#     target_price < entry_price  (target is below entry)
#     stop_distance  = stop_price  - entry_price  (always positive)
#     target_distance = entry_price - target_price (always positive)
#     gross_pnl = (entry_price - exit_price) * position_size
#
#   R-multiple (gross):
#     r_multiple_gross = gross_pnl / stop_distance
#     A full stop-out yields r=-1.0 for both directions.
#     A full target hit yields r≈+R_ratio for both directions.
#
#   R-multiple (net, CANONICAL):
#     r_multiple_net = net_pnl / stop_distance
#     where net_pnl = gross_pnl - total_fee
#     ALL summary metrics use r_multiple_net.

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

import numpy as np
import pandas as pd


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class TradeAccountingError(Exception):
    """Invalid inputs to trade accounting functions."""


# ---------------------------------------------------------------------------
# TradeRecord
# ---------------------------------------------------------------------------

@dataclass
class TradeRecord:
    """
    Canonical record for a single trade in the research harness.

    MUTABILITY:
        Not frozen. The engine creates a TradeRecord at entry time with
        entry fields populated. Exit fields (exit_bar_index onward) are
        filled in when the trade closes. Once closed, no field should be
        modified — the engine enforces this by convention, not by Python
        mechanics (frozen dataclasses cannot be partially initialized).

    FIELD CONVENTIONS:
        - All prices are absolute (not percentage or log).
        - stop_distance and target_distance are always positive (see module header).
        - r_multiple_net is the canonical performance metric.
        - Fields marked Optional[...] = None at construction are filled at exit.
        - strategy-specific fields (l2_*, s2_*) are None for the other strategy.
    """

    # --- Identity ---
    trade_id: int
    strategy: str        # e.g. 'L2_MVS', 'L2_NEXTBAR', 'S2_MVS_A', 'S2_MVS_B'
    mode: str            # L2 mode or S2 detector variant label
    direction: str       # 'LONG' or 'SHORT' — validated at construction

    # --- Entry fields (set at trade open) ---
    entry_bar_index: int
    entry_timestamp: datetime
    entry_price: float
    stop_price: float
    target_price: float
    stop_distance: float       # abs(entry - stop): always positive
    target_distance: float     # abs(target - entry): always positive
    planned_r_ratio: float     # target_distance / stop_distance
    regime: str                # regime label at entry bar

    # --- Exit fields (set at trade close) ---
    exit_bar_index: Optional[int] = None
    exit_timestamp: Optional[datetime] = None
    exit_price: Optional[float] = None
    exit_reason: Optional[str] = None  # 'STOP_HIT', 'TARGET_HIT', 'OPEN_AT_END'

    # --- PnL and R (set at trade close) ---
    gross_pnl: Optional[float] = None
    fee_entry: Optional[float] = None
    fee_exit: Optional[float] = None
    total_fee: Optional[float] = None
    net_pnl: Optional[float] = None
    r_multiple_gross: Optional[float] = None
    r_multiple_net: Optional[float] = None    # CANONICAL — used in all metrics
    fee_in_r: Optional[float] = None

    # --- L2-specific fields (None for S2 trades) ---
    ema_21_at_entry: Optional[float] = None
    atr_14_at_entry: Optional[float] = None
    daily_sma200_at_entry: Optional[float] = None
    macro_filter_passed: Optional[bool] = None
    ema_touch_confirmed: Optional[bool] = None
    ema_slope_at_entry: Optional[bool] = None

    # --- S2-specific fields (None for L2 trades) ---
    support_level_price: Optional[float] = None
    level_touch_count: Optional[int] = None
    level_age_bars: Optional[int] = None
    level_first_touch_bar: Optional[int] = None
    volume_ratio_at_entry: Optional[float] = None
    detector_variant: Optional[str] = None    # 'A' or 'B'

    def __post_init__(self) -> None:
        """Validate direction and sign conventions at construction time."""
        if self.direction not in ("LONG", "SHORT"):
            raise TradeAccountingError(
                f"'direction' must be 'LONG' or 'SHORT', got {self.direction!r}."
            )
        if self.stop_distance <= 0:
            raise TradeAccountingError(
                f"'stop_distance' must be positive, got {self.stop_distance}. "
                f"For LONG: entry-stop > 0. For SHORT: stop-entry > 0."
            )
        if self.target_distance <= 0:
            raise TradeAccountingError(
                f"'target_distance' must be positive, got {self.target_distance}. "
                f"For LONG: target-entry > 0. For SHORT: entry-target > 0."
            )

    @property
    def is_closed(self) -> bool:
        """True if the trade has been closed (exit fields are populated)."""
        return self.exit_bar_index is not None

    @property
    def duration_bars(self) -> Optional[int]:
        """Number of bars the trade was open. None if still open."""
        if self.exit_bar_index is None:
            return None
        return self.exit_bar_index - self.entry_bar_index


# ---------------------------------------------------------------------------
# Fee calculation
# ---------------------------------------------------------------------------

def compute_fees(
    entry_price: float,
    exit_price: float,
    position_size: float,
    fee_rate_per_side: float,
) -> tuple[float, float, float]:
    """
    Compute per-side and total fees for a single trade.

    Formula:
        fee_entry = entry_price * position_size * fee_rate_per_side
        fee_exit  = exit_price  * position_size * fee_rate_per_side
        total_fee = fee_entry + fee_exit

    Fees are always positive (a cost). Applied symmetrically to both sides
    regardless of direction (LONG or SHORT).

    Args:
        entry_price:       Fill price at trade entry.
        exit_price:        Fill price at trade exit.
        position_size:     Normalized position size (1.0 in MVS).
        fee_rate_per_side: Fee rate per side as a fraction (e.g. 0.0005 = 0.05%).

    Returns:
        tuple(fee_entry, fee_exit, total_fee): all non-negative floats.
    """
    fee_entry = entry_price * position_size * fee_rate_per_side
    fee_exit  = exit_price  * position_size * fee_rate_per_side
    total_fee = fee_entry + fee_exit
    return fee_entry, fee_exit, total_fee


# ---------------------------------------------------------------------------
# PnL and R-multiple
# ---------------------------------------------------------------------------

def compute_gross_pnl(
    entry_price: float,
    exit_price: float,
    position_size: float,
    direction: str,
) -> float:
    """
    Compute gross PnL (before fees) for a closed trade.

    Sign conventions:
        LONG:  gross_pnl = (exit_price - entry_price) * position_size
        SHORT: gross_pnl = (entry_price - exit_price) * position_size

    Positive gross_pnl = profitable trade (before fees).
    Negative gross_pnl = losing trade (before fees).

    Args:
        entry_price:   Fill price at entry.
        exit_price:    Fill price at exit.
        position_size: Normalized position size.
        direction:     'LONG' or 'SHORT'.

    Returns:
        float: Gross PnL. May be negative.

    Raises:
        TradeAccountingError: direction is not 'LONG' or 'SHORT'.
    """
    if direction not in ("LONG", "SHORT"):
        raise TradeAccountingError(
            f"'direction' must be 'LONG' or 'SHORT', got {direction!r}."
        )
    if direction == "LONG":
        return (exit_price - entry_price) * position_size
    else:  # SHORT
        return (entry_price - exit_price) * position_size


def compute_r_multiple(
    gross_pnl: float,
    stop_distance: float,
) -> float:
    """
    Compute the GROSS R-multiple for a trade.

    Formula:
        r_gross = gross_pnl / stop_distance

    stop_distance is always positive (enforced by TradeRecord.__post_init__).
    A full stop-out produces r = -1.0 for both LONG and SHORT.
    A full target hit produces r ≈ +planned_r_ratio.
    A gap through the stop can produce r < -1.0 (not clipped).

    Args:
        gross_pnl:     Gross PnL in price-difference units.
        stop_distance: Absolute distance from entry to stop. Must be > 0.

    Returns:
        float: Gross R-multiple.

    Raises:
        TradeAccountingError: stop_distance is not positive.
    """
    if stop_distance <= 0:
        raise TradeAccountingError(
            f"'stop_distance' must be positive, got {stop_distance}."
        )
    return gross_pnl / stop_distance


def compute_fee_in_r(
    total_fee: float,
    stop_distance: float,
) -> float:
    """
    Express the total round-trip fee cost in R units.

    Formula:
        fee_in_r = total_fee / stop_distance

    Both total_fee and stop_distance are in absolute price units
    (with position_size=1.0), so the ratio is dimensionless R units.

    Equivalently:
        net_r = gross_r - fee_in_r
        net_pnl = gross_pnl - total_fee = (gross_r - fee_in_r) * stop_distance

    Args:
        total_fee:     Total round-trip fee (always non-negative).
        stop_distance: Absolute distance from entry to stop. Must be > 0.

    Returns:
        float: Fee cost expressed in R. Always non-negative.

    Raises:
        TradeAccountingError: stop_distance is not positive.
    """
    if stop_distance <= 0:
        raise TradeAccountingError(
            f"'stop_distance' must be positive, got {stop_distance}."
        )
    return total_fee / stop_distance


def close_trade(
    record: TradeRecord,
    exit_bar_index: int,
    exit_timestamp: datetime,
    exit_price: float,
    exit_reason: str,
    position_size: float,
    fee_rate_per_side: float,
) -> None:
    """
    Fill all exit-time fields on a TradeRecord in place.

    Called by the engine when a stop, target, or time exit fires.
    Computes gross PnL, fees, net PnL, and both R-multiples.

    This function mutates the TradeRecord directly. It must be called
    exactly once per trade. Calling it on an already-closed trade is
    a programming error.

    Args:
        record:             The open TradeRecord to close.
        exit_bar_index:     Bar index at which the exit occurs.
        exit_timestamp:     UTC timestamp of the exit bar close.
        exit_price:         Fill price at exit.
        exit_reason:        'STOP_HIT', 'TARGET_HIT', or 'OPEN_AT_END'.
        position_size:      Normalized position size (1.0 in MVS).
        fee_rate_per_side:  Fee rate per side as a fraction.

    Raises:
        TradeAccountingError: Trade is already closed.
    """
    if record.is_closed:
        raise TradeAccountingError(
            f"Trade {record.trade_id} is already closed. "
            "close_trade() must be called exactly once per trade."
        )

    # Exit identity
    record.exit_bar_index = exit_bar_index
    record.exit_timestamp = exit_timestamp
    record.exit_price     = exit_price
    record.exit_reason    = exit_reason

    # Gross PnL
    record.gross_pnl = compute_gross_pnl(
        entry_price=record.entry_price,
        exit_price=exit_price,
        position_size=position_size,
        direction=record.direction,
    )

    # Fees
    record.fee_entry, record.fee_exit, record.total_fee = compute_fees(
        entry_price=record.entry_price,
        exit_price=exit_price,
        position_size=position_size,
        fee_rate_per_side=fee_rate_per_side,
    )

    # Net PnL
    record.net_pnl = record.gross_pnl - record.total_fee

    # R-multiples
    record.r_multiple_gross = compute_r_multiple(
        gross_pnl=record.gross_pnl,
        stop_distance=record.stop_distance,
    )
    record.fee_in_r = compute_fee_in_r(
        total_fee=record.total_fee,
        stop_distance=record.stop_distance,
    )
    # Net R is the canonical metric: gross R minus fee cost in R.
    record.r_multiple_net = record.r_multiple_gross - record.fee_in_r


# ---------------------------------------------------------------------------
# Trade log construction
# ---------------------------------------------------------------------------

def build_trade_log(trades: list[TradeRecord]) -> pd.DataFrame:
    """
    Convert a list of TradeRecord objects to a DataFrame.

    One row per trade. Column names match TradeRecord field names exactly.
    Open-at-end trades are included with NaN/None in their exit fields.

    Args:
        trades: List of TradeRecord instances (open or closed).

    Returns:
        pd.DataFrame: One row per trade, columns = TradeRecord field names.
                      Index is a 0-based RangeIndex.
                      Empty DataFrame (with correct columns) if trades=[].
    """
    if not trades:
        # Return empty DataFrame with correct columns for schema consistency.
        return pd.DataFrame(columns=_trade_record_columns())

    rows = []
    for t in trades:
        rows.append({
            "trade_id":              t.trade_id,
            "strategy":              t.strategy,
            "mode":                  t.mode,
            "direction":             t.direction,
            "entry_bar_index":       t.entry_bar_index,
            "entry_timestamp":       t.entry_timestamp,
            "entry_price":           t.entry_price,
            "stop_price":            t.stop_price,
            "target_price":          t.target_price,
            "stop_distance":         t.stop_distance,
            "target_distance":       t.target_distance,
            "planned_r_ratio":       t.planned_r_ratio,
            "regime":                t.regime,
            "exit_bar_index":        t.exit_bar_index,
            "exit_timestamp":        t.exit_timestamp,
            "exit_price":            t.exit_price,
            "exit_reason":           t.exit_reason,
            "gross_pnl":             t.gross_pnl,
            "fee_entry":             t.fee_entry,
            "fee_exit":              t.fee_exit,
            "total_fee":             t.total_fee,
            "net_pnl":               t.net_pnl,
            "r_multiple_gross":      t.r_multiple_gross,
            "r_multiple_net":        t.r_multiple_net,
            "fee_in_r":              t.fee_in_r,
            "ema_21_at_entry":       t.ema_21_at_entry,
            "atr_14_at_entry":       t.atr_14_at_entry,
            "daily_sma200_at_entry": t.daily_sma200_at_entry,
            "macro_filter_passed":   t.macro_filter_passed,
            "ema_touch_confirmed":   t.ema_touch_confirmed,
            "ema_slope_at_entry":    t.ema_slope_at_entry,
            "support_level_price":   t.support_level_price,
            "level_touch_count":     t.level_touch_count,
            "level_age_bars":        t.level_age_bars,
            "level_first_touch_bar": t.level_first_touch_bar,
            "volume_ratio_at_entry": t.volume_ratio_at_entry,
            "detector_variant":      t.detector_variant,
        })

    df = pd.DataFrame(rows)
    df.reset_index(drop=True, inplace=True)
    return df


def _trade_record_columns() -> list[str]:
    """Return the canonical list of TradeRecord column names for schema consistency."""
    return [
        "trade_id", "strategy", "mode", "direction",
        "entry_bar_index", "entry_timestamp", "entry_price",
        "stop_price", "target_price", "stop_distance", "target_distance",
        "planned_r_ratio", "regime",
        "exit_bar_index", "exit_timestamp", "exit_price", "exit_reason",
        "gross_pnl", "fee_entry", "fee_exit", "total_fee", "net_pnl",
        "r_multiple_gross", "r_multiple_net", "fee_in_r",
        "ema_21_at_entry", "atr_14_at_entry", "daily_sma200_at_entry",
        "macro_filter_passed", "ema_touch_confirmed", "ema_slope_at_entry",
        "support_level_price", "level_touch_count", "level_age_bars",
        "level_first_touch_bar", "volume_ratio_at_entry", "detector_variant",
    ]


# ---------------------------------------------------------------------------
# Longest losing streak
# ---------------------------------------------------------------------------

def compute_longest_losing_streak(net_r_values: list[float]) -> int:
    """
    Compute the longest consecutive sequence of losing trades.

    A losing trade is any trade with net R-multiple <= 0.0.
    Breakeven trades (r = 0.0) are counted as losses (conservative).

    Args:
        net_r_values: List of net R-multiples for closed trades, in order.

    Returns:
        int: Length of the longest consecutive losing streak.
             0 if net_r_values is empty or all trades are winners.
    """
    if not net_r_values:
        return 0

    longest: int = 0
    current: int = 0
    for r in net_r_values:
        if r <= 0.0:
            current += 1
            longest = max(longest, current)
        else:
            current = 0
    return longest


# ---------------------------------------------------------------------------
# Summary statistics
# ---------------------------------------------------------------------------

def compute_summary_stats(
    trade_log_df: pd.DataFrame,
    bar_duration_hours: int = 4,
) -> dict:
    """
    Compute summary performance statistics from a trade log DataFrame.

    BASIS: All metrics use r_multiple_net (NET of fees). No gross metrics
    appear in any aggregate statistic. r_multiple_gross is stored in the
    trade log for diagnostic inspection only.

    OPEN TRADES: Excluded from all quantitative metrics. Their count is
    reported separately under 'open_at_end_count'.

    PROFIT FACTOR EDGE CASES:
        No losing trades:  profit_factor = float('inf'), flagged.
        No winning trades: profit_factor = 0.0.
        No closed trades:  all metrics return NaN or 0.

    SHARPE RATIO (R-based, annualized):
        Uses closed-trade timestamps to estimate calendar years in backtest.
        sharpe_r = (mean_net_r * trades_per_year) / (std_net_r * sqrt(trades_per_year))
                 = mean_net_r / std_net_r * sqrt(trades_per_year)
        NaN if fewer than 2 closed trades or std_net_r == 0.

    AVERAGE TRADE DURATION:
        mean(exit_bar_index - entry_bar_index) * bar_duration_hours
        Only over closed trades with valid bar indices.

    Args:
        trade_log_df:       Output of build_trade_log(). May be empty.
        bar_duration_hours: Hours per bar (default: 4 for 4H timeframe).

    Returns:
        dict: All metrics listed below. Values are float, int, or str.
              NaN used where computation is not possible.

    Keys in returned dict:
        total_trades           — all trades including open-at-end
        closed_trades          — trades with exit_bar_index not None
        open_at_end_count      — trades still open at backtest end
        win_count              — closed trades with net_r > 0
        loss_count             — closed trades with net_r <= 0
        win_rate               — win_count / closed_trades (float, 0..1)
        avg_win_r              — mean net R of winning trades
        avg_loss_r             — mean abs net R of losing trades (positive value)
        profit_factor          — sum(winning R) / abs(sum(losing R))
        profit_factor_flag     — 'NORMAL', 'NO_LOSSES_INF', 'NO_WINS_ZERO',
                                  'INSUFFICIENT_TRADES'
        expectancy             — mean net R per trade (closed trades only)
        total_net_r            — sum of all net R (closed trades)
        max_drawdown_r         — max peak-to-trough drawdown in cumulative R
        sharpe_r               — annualized R-based Sharpe ratio
        avg_r_multiple         — same as expectancy (alias for clarity)
        longest_losing_streak  — longest consecutive sequence of net_r <= 0
        avg_trade_duration_hrs — mean trade duration in hours (closed only)
        years_in_backtest      — estimated from entry/exit timestamps
    """
    result: dict = {
        "total_trades":           0,
        "closed_trades":          0,
        "open_at_end_count":      0,
        "win_count":              0,
        "loss_count":             0,
        "win_rate":               float("nan"),
        "avg_win_r":              float("nan"),
        "avg_loss_r":             float("nan"),
        "profit_factor":          float("nan"),
        "profit_factor_flag":     "INSUFFICIENT_TRADES",
        "expectancy":             float("nan"),
        "total_net_r":            float("nan"),
        "max_drawdown_r":         float("nan"),
        "sharpe_r":               float("nan"),
        "avg_r_multiple":         float("nan"),
        "longest_losing_streak":  0,
        "avg_trade_duration_hrs": float("nan"),
        "years_in_backtest":      float("nan"),
    }

    if trade_log_df.empty:
        return result

    result["total_trades"] = len(trade_log_df)

    # Split into closed and open trades.
    # A trade is closed if exit_bar_index is not None/NaN.
    closed_mask = trade_log_df["exit_bar_index"].notna()
    closed = trade_log_df[closed_mask].copy()
    open_count = int((~closed_mask).sum())
    result["open_at_end_count"] = open_count
    result["closed_trades"] = len(closed)

    if len(closed) == 0:
        return result

    # Extract net R series (canonical basis for all metrics).
    net_r: pd.Series = closed["r_multiple_net"].astype(float)

    # Win/loss split
    win_mask  = net_r > 0.0
    loss_mask = net_r <= 0.0

    win_count  = int(win_mask.sum())
    loss_count = int(loss_mask.sum())
    result["win_count"]  = win_count
    result["loss_count"] = loss_count

    # Win rate
    result["win_rate"] = win_count / len(closed)

    # Average win and loss R
    if win_count > 0:
        result["avg_win_r"] = float(net_r[win_mask].mean())
    if loss_count > 0:
        result["avg_loss_r"] = float(net_r[loss_mask].abs().mean())

    # Profit factor
    sum_wins   = float(net_r[win_mask].sum())  if win_count  > 0 else 0.0
    sum_losses = float(net_r[loss_mask].sum()) if loss_count > 0 else 0.0

    if loss_count == 0 and win_count > 0:
        # No losing trades at all — theoretically possible but suspect.
        # Report as inf with explicit flag for diagnostic review.
        result["profit_factor"]      = float("inf")
        result["profit_factor_flag"] = "NO_LOSSES_INF"
    elif win_count == 0:
        result["profit_factor"]      = 0.0
        result["profit_factor_flag"] = "NO_WINS_ZERO"
    else:
        # Normal case: both wins and losses exist.
        # abs(sum_losses) avoids sign confusion (sum_losses is negative).
        result["profit_factor"]      = sum_wins / abs(sum_losses)
        result["profit_factor_flag"] = "NORMAL"

    # Expectancy and total R
    result["expectancy"]    = float(net_r.mean())
    result["avg_r_multiple"] = result["expectancy"]  # alias
    result["total_net_r"]   = float(net_r.sum())

    # Max drawdown in cumulative R units
    cumulative_r = net_r.cumsum()
    rolling_peak = cumulative_r.cummax()
    drawdown     = cumulative_r - rolling_peak  # always <= 0
    result["max_drawdown_r"] = float(drawdown.min())  # most negative value

    # Sharpe ratio (R-based, annualized)
    # Requires: >= 2 trades and non-zero std.
    if len(closed) >= 2:
        mean_r   = float(net_r.mean())
        std_r    = float(net_r.std(ddof=1))

        # Estimate calendar years from entry/exit timestamps.
        years_in_backtest = _estimate_years_in_backtest(closed)
        result["years_in_backtest"] = years_in_backtest

        if (
            std_r > 0.0
            and not math.isnan(years_in_backtest)
            and years_in_backtest > 0.0
        ):
            trades_per_year  = len(closed) / years_in_backtest
            # Annualized Sharpe: (mean_r * tpy) / (std_r * sqrt(tpy))
            #                  = mean_r / std_r * sqrt(trades_per_year)
            result["sharpe_r"] = mean_r / std_r * math.sqrt(trades_per_year)

    # Longest losing streak
    result["longest_losing_streak"] = compute_longest_losing_streak(
        net_r.tolist()
    )

    # Average trade duration in hours
    duration_bars = (
        closed["exit_bar_index"].astype(float)
        - closed["entry_bar_index"].astype(float)
    )
    valid_durations = duration_bars.dropna()
    if len(valid_durations) > 0:
        result["avg_trade_duration_hrs"] = float(
            valid_durations.mean() * bar_duration_hours
        )

    return result


def _estimate_years_in_backtest(closed_df: pd.DataFrame) -> float:
    """
    Estimate the number of calendar years covered by the closed trades.

    Uses the range from the earliest entry_timestamp to the latest
    exit_timestamp in the closed trade log.

    Returns float('nan') if timestamps are unavailable or non-datetime.
    """
    try:
        entry_times = pd.to_datetime(closed_df["entry_timestamp"], utc=True)
        exit_times  = pd.to_datetime(closed_df["exit_timestamp"],  utc=True)

        earliest = entry_times.min()
        latest   = exit_times.max()

        if pd.isna(earliest) or pd.isna(latest):
            return float("nan")

        delta_days = (latest - earliest).total_seconds() / 86_400.0
        return delta_days / 365.25

    except Exception:
        return float("nan")
#```

#---

#**F. Key Design Decisions and Assumptions**
#
#**`TradeRecord` is not frozen.** The engine fills exit fields progressively: a trade is created at entry with entry fields set, and exit fields are `None`. A frozen dataclass would require all fields at construction time, forcing the engine to create a new `TradeRecord` at exit — losing the reference the engine holds. The mutable design matches the real access pattern and is explicitly documented.
#
#**`close_trade` is a standalone function, not a method.** If it were a `TradeRecord` method, `accounting/trades.py` would need to import `BacktestParams` directly to access fee rates, creating a config dependency. Instead, fee parameters are passed explicitly at each call site (the engine). This keeps `accounting/trades.py` self-contained.
#
#**`profit_factor_flag` is a string field in the summary dict.** A bare `float('inf')` for profit factor is easy to misinterpret (excellent result vs data problem). The explicit flag string `'NO_LOSSES_INF'` forces diagnostic code to acknowledge the edge case rather than treat it as a superior result.
#
#**Max drawdown is in R units, not percentage.** The harness uses normalized position size = 1.0 and does not simulate compounded equity. R-based drawdown is the consistent unit across all strategies and all assets without requiring dollar-sizing assumptions.
#
#**`_estimate_years_in_backtest` is defensive.** It wraps the timestamp computation in a broad `except Exception` because timestamp column types may be inconsistent (strings, timezone-naive datetimes) in synthetic test data. For real data from `ValidatedOHLCV`, this function will always succeed.
#
#---
#
#**G. Verification Checklist Before Proceeding to Step 9**
#```
#IMPORT
#□ python -c "from accounting.trades import TradeRecord, build_trade_log,
#             compute_summary_stats, close_trade" — no errors.
#□ grep for strategy/engine/detector/diagnostic imports → zero matches.
#
#TradeRecord CONSTRUCTION
#□ Valid LONG trade constructs without error.
#  TradeRecord(trade_id=1, strategy='L2_MVS', mode='MVS_FULL',
#              direction='LONG', entry_bar_index=100,
#              entry_timestamp=<datetime>, entry_price=100.0,
#              stop_price=97.0, target_price=106.0,
#              stop_distance=3.0, target_distance=6.0,
#              planned_r_ratio=2.0, regime='STRONG_BULL')
#□ direction='INVALID' raises TradeAccountingError with "LONG or SHORT".
#□ stop_distance=0.0 raises TradeAccountingError with "positive".
#□ stop_distance=-1.0 raises TradeAccountingError with "positive".
#□ target_distance=0.0 raises TradeAccountingError with "positive".
#□ is_closed == False on a freshly constructed TradeRecord.
#□ duration_bars is None before close_trade is called.
#
#SIGN CONVENTIONS — LONG
#□ entry=100, exit=106 (target hit):
#  gross_pnl = (106-100)*1.0 = 6.0
#  r_gross = 6.0 / 3.0 = +2.0
#□ entry=100, exit=97 (stop hit):
#  gross_pnl = (97-100)*1.0 = -3.0
#  r_gross = -3.0 / 3.0 = -1.0
#
#SIGN CONVENTIONS — SHORT
#□ Build SHORT trade: entry=100, stop=103, target=94.
#  stop_distance=3.0, target_distance=6.0.
#□ exit=94 (target hit):
#  gross_pnl = (100-94)*1.0 = +6.0
#  r_gross = 6.0 / 3.0 = +2.0
#□ exit=103 (stop hit):
#  gross_pnl = (100-103)*1.0 = -3.0
#  r_gross = -3.0 / 3.0 = -1.0
#
#FEES
#□ entry=100.0, exit=106.0, size=1.0, fee_rate=0.0005:
#  fee_entry = 100.0 * 1.0 * 0.0005 = 0.05
#  fee_exit  = 106.0 * 1.0 * 0.0005 = 0.053
#  total_fee = 0.103
#□ fee_in_r = 0.103 / 3.0 ≈ 0.03433
#
#NET R
#□ gross_pnl=6.0, total_fee=0.103, stop_distance=3.0:
#  net_pnl = 6.0 - 0.103 = 5.897
#  r_net = 5.897 / 3.0 ≈ 1.9657
#  r_net == r_gross - fee_in_r ≈ 2.0 - 0.03433 ≈ 1.9657 ✓
#
#close_trade — FILLS ALL EXIT FIELDS
#□ Call close_trade on an open LONG trade.
#  After call: is_closed == True, all exit fields are non-None.
#  r_multiple_net ≈ r_multiple_gross - fee_in_r (verify numerically).
#□ Calling close_trade twice on the same trade raises TradeAccountingError.
#
#duration_bars
#□ entry_bar_index=100, exit_bar_index=115:
#  duration_bars == 15.
#
#build_trade_log — EMPTY INPUT
#□ build_trade_log([]) returns a DataFrame with 0 rows and
#  correct columns (from _trade_record_columns()).
#
#build_trade_log — POPULATED
#□ Three TradeRecord objects (mixed open/closed) → DataFrame with 3 rows.
#  Column count == len(_trade_record_columns()).
#  Open trade row has None/NaN in exit fields.
#  Closed trade rows have float values in r_multiple_net.
#
#compute_summary_stats — EMPTY LOG
#□ compute_summary_stats(pd.DataFrame(columns=_trade_record_columns()))
#  returns dict with total_trades=0, all numeric metrics NaN or 0.
#
#compute_summary_stats — BASIC CORRECTNESS
#□ 4 trades: net_r = [+2.0, -1.0, +1.5, -1.0]
#  win_count=2, loss_count=2, win_rate=0.5
#  avg_win_r = mean(2.0, 1.5) = 1.75
#  avg_loss_r = mean(1.0, 1.0) = 1.0  (abs of losses)
#  profit_factor = (2.0+1.5) / (1.0+1.0) = 3.5/2.0 = 1.75
#  expectancy = mean(2.0,-1.0,1.5,-1.0) = 1.5/4 = 0.375
#  total_net_r = 1.5
#  profit_factor_flag == 'NORMAL'
#
#compute_summary_stats — PROFIT FACTOR EDGE CASES
#□ All wins: profit_factor == float('inf'),
#  profit_factor_flag == 'NO_LOSSES_INF'.
#□ All losses: profit_factor == 0.0,
#  profit_factor_flag == 'NO_WINS_ZERO'.
#□ math.isinf(result['profit_factor']) is True for all-win case.
#
#compute_summary_stats — MAX DRAWDOWN
#□ net_r = [+2.0, +1.0, -3.0, -2.0, +4.0]
#  cumulative = [2.0, 3.0, 0.0, -2.0, 2.0]
#  rolling_peak = [2.0, 3.0, 3.0,  3.0, 3.0]
#  drawdown =     [0.0, 0.0,-3.0, -5.0,-1.0]
#  max_drawdown_r = -5.0
#□ result['max_drawdown_r'] == -5.0
#
#compute_longest_losing_streak
#□ [+1, -1, -1, +1, -1, -1, -1, +1] → streak = 3
#□ [+1, +1, +1] → streak = 0
#□ [-1, -1, -1] → streak = 3
#□ [] → streak = 0
#□ [0.0, +1, -1] → streak = 1 (0.0 counts as loss)
#□ [-1.0, 0.0, -0.5] → streak = 3 (all <= 0)
#
#OPEN-AT-END EXCLUSION
#□ Trade log with 3 closed + 1 open trade:
#  closed_trades == 3, open_at_end_count == 1
#  total_trades == 4
#  All metrics computed from the 3 closed trades only.
#
#avg_trade_duration_hrs
#□ closed trades with bar indices (entry=100, exit=112) and (entry=200, exit=208):
#  durations = [12, 8], mean = 10 bars
#  avg_trade_duration_hrs = 10 * 4 = 40 hours (with bar_duration_hours=4)