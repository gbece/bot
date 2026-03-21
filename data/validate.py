# data/validate.py
#
# Responsibility: Data integrity validation for raw OHLCV DataFrames.
#
# This module is the single validation gate for all data entering the harness.
# If validate_ohlcv() returns without raising, all downstream code may treat
# the data as having passed CHECK-1 through CHECK-6 at the time of validation.
#
# DESIGN RULE: Never silently fix bad data. Raise, describe, halt.

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

import pandas as pd

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

REQUIRED_COLUMNS: Final[list[str]] = [
    "timestamp", "open", "high", "low", "close", "volume"
]

# Only timeframes used in this harness. Adding others requires an explicit
# decision, not a silent fallback.
TIMEFRAME_TO_TIMEDELTA: Final[dict[str, pd.Timedelta]] = {
    "4h": pd.Timedelta(hours=4),
    "1d": pd.Timedelta(days=1),
}


# ---------------------------------------------------------------------------
# Exception hierarchy
# ---------------------------------------------------------------------------

class OHLCVValidationError(Exception):
    """
    Base class for all OHLCV validation failures.

    Catch this to handle any validation failure generically, or catch
    a specific subclass to handle a particular check failure.
    """


class MissingColumnError(OHLCVValidationError):
    """Required column is absent from the DataFrame."""


class EmptyDataError(OHLCVValidationError):
    """DataFrame contains zero rows."""


class TimezoneError(OHLCVValidationError):
    """Timestamps are not timezone-aware UTC."""


class DuplicateTimestampError(OHLCVValidationError):
    """CHECK-1: Two or more rows share the same timestamp."""


class DataGapError(OHLCVValidationError):
    """CHECK-2: Consecutive timestamps are further apart than allowed."""


class OHLCIntegrityError(OHLCVValidationError):
    """CHECK-3: OHLC values violate price ordering constraints."""


class InvalidVolumeError(OHLCVValidationError):
    """CHECK-4: Volume is zero or negative."""


class PriceSpikeError(OHLCVValidationError):
    """CHECK-5: Close price changes by more than the allowed threshold vs prior bar."""


class TimestampMonotonicityError(OHLCVValidationError):
    """CHECK-6: Timestamps are not strictly increasing."""


class UnsupportedTimeframeError(OHLCVValidationError):
    """Timeframe string is not supported by this harness."""


# ---------------------------------------------------------------------------
# Validated wrapper
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ValidatedOHLCV:
    """
    Typed wrapper around a validated, 0-based-index OHLCV DataFrame.

    VALIDATION GUARANTEE (honest statement):
        CHECK-1 through CHECK-6 passed on the wrapped DataFrame AT THE TIME
        validate_ohlcv() was called. The guarantee is point-in-time, not
        ongoing. The wrapped DataFrame is a reset-index copy of the input,
        but Python cannot structurally prevent all mutation once this object
        is passed to downstream code.

    DOWNSTREAM CONTRACT:
        Do not mutate self.df directly. Call self.to_dataframe() to obtain
        a defensive copy for any code that needs to add columns, filter rows,
        or otherwise operate on the data.

    INDEX CONVENTION:
        self.df always has a 0-based RangeIndex. Row numbers in validation
        error messages and in all downstream iloc-based access are consistent
        with this index.
    """

    df: pd.DataFrame          # 0-based RangeIndex. See contract above.
    timeframe: str
    row_count: int
    first_timestamp: pd.Timestamp
    last_timestamp: pd.Timestamp
    symbol: str               # For traceability. Not validated here.

    def __post_init__(self) -> None:
        # Guard: confirm columns are present. Cannot fail if constructed
        # through validate_ohlcv() — which checks columns before constructing
        # this object — but the explicit check makes the invariant testable
        # and guards against any future accidental construction bypass.
        missing = [c for c in REQUIRED_COLUMNS if c not in self.df.columns]
        if missing:
            raise MissingColumnError(
                f"ValidatedOHLCV constructed with missing columns: {missing}. "
                "Use validate_ohlcv() to construct this object."
            )

    def to_dataframe(self) -> pd.DataFrame:
        """
        Return a defensive copy of the validated DataFrame.

        Downstream modules that need to add columns, filter rows, or
        otherwise operate on the data should call this method and work on
        the returned copy. Never modify self.df directly.

        Returns:
            pd.DataFrame: A full copy with the same 0-based RangeIndex.
        """
        return self.df.copy()


# ---------------------------------------------------------------------------
# Internal check functions
#
# All check functions below (except the pre-checks) receive a DataFrame that
# has already been reset to a 0-based RangeIndex by validate_ohlcv(). Row
# numbers in error messages therefore correspond to unambiguous integer
# positions.
# ---------------------------------------------------------------------------

def _check_required_columns(df: pd.DataFrame) -> None:
    """
    Pre-check: verify all required columns are present.

    Runs first — before the empty check and before the index reset — so that
    subsequent checks can safely reference columns by name without guarding
    against KeyError.
    """
    missing = [c for c in REQUIRED_COLUMNS if c not in df.columns]
    if missing:
        raise MissingColumnError(
            f"DataFrame is missing required columns: {missing}. "
            f"Present columns: {list(df.columns)}."
        )


def _check_not_empty(df: pd.DataFrame) -> None:
    """
    Pre-check: DataFrame must contain at least one row.

    Runs immediately after _check_required_columns and before all other
    checks. A zero-row DataFrame would cause silent no-op behaviour in
    gap detection, monotonicity checks, and summary stats, and would
    raise an unhelpful IndexError when constructing ValidatedOHLCV
    (iloc[0] on an empty Series). Catching it explicitly here produces
    a clear, actionable message.
    """
    if len(df) == 0:
        raise EmptyDataError(
            "DataFrame contains zero rows. "
            "Provide a non-empty OHLCV dataset before calling validate_ohlcv()."
        )


def _check_timezone_aware_utc(df: pd.DataFrame) -> None:
    """
    Pre-check: timestamps must be timezone-aware UTC.

    Timezone-naive timestamps are rejected. Silent UTC attachment is not
    permitted — the source timezone must be confirmed correct before
    validation. A non-UTC timezone is also rejected; all harness data
    must share a single reference timezone.
    """
    ts_col = df["timestamp"]

    if not pd.api.types.is_datetime64_any_dtype(ts_col):
        raise TimezoneError(
            f"'timestamp' column has dtype '{ts_col.dtype}', expected datetime. "
            "Parse timestamps as UTC-aware datetime before calling validate_ohlcv()."
        )

    if ts_col.dt.tz is None:
        raise TimezoneError(
            "'timestamp' column is timezone-naive. "
            "All timestamps must be UTC-aware. "
            "Do not silently attach UTC — verify that the data source timezone "
            "is actually UTC before marking it as such."
        )

    tz_name = str(ts_col.dt.tz)
    if tz_name not in ("UTC", "utc", "Etc/UTC"):
        raise TimezoneError(
            f"'timestamp' column timezone is '{tz_name}', expected UTC. "
            "Convert to UTC explicitly before calling validate_ohlcv()."
        )


def _check_no_duplicate_timestamps(df: pd.DataFrame) -> None:
    """
    CHECK-1: No two rows may share the same timestamp.

    df has a 0-based RangeIndex (guaranteed by validate_ohlcv). Row numbers
    in the error message are therefore unambiguous integer positions.
    """
    duplicated_mask = df["timestamp"].duplicated(keep=False)
    if not duplicated_mask.any():
        return

    # Group duplicate timestamps to their row positions.
    dup_df = df[duplicated_mask][["timestamp"]].copy()
    dup_map: dict = {}
    for row_pos, ts in zip(dup_df.index.tolist(), dup_df["timestamp"].tolist()):
        dup_map.setdefault(ts, []).append(row_pos)

    total_dup_timestamps = len(dup_map)
    detail_lines = []
    for ts, positions in list(dup_map.items())[:5]:
        detail_lines.append(
            f"  timestamp={ts} appears at row positions {positions}"
        )
    detail = "\n".join(detail_lines)

    raise DuplicateTimestampError(
        f"CHECK-1 FAILED: {total_dup_timestamps} timestamp value(s) appear "
        f"more than once.\n"
        f"First occurrences:\n{detail}\n"
        "Deduplicate the source data before validation."
    )


def _check_timestamp_monotonicity(df: pd.DataFrame) -> None:
    """
    CHECK-6: Timestamps must be strictly increasing.

    Runs after CHECK-1. Since duplicates are already excluded by CHECK-1,
    any strictly negative diff here means a genuinely out-of-order row
    (a later row has an earlier timestamp than the row before it).

    A zero diff cannot occur here because CHECK-1 has already rejected any
    DataFrame containing duplicate timestamps.

    df has a 0-based RangeIndex, so df.index positions equal row numbers.
    """
    ts = df["timestamp"]   # 0-based index matches df positions.
    diffs = ts.diff()      # diffs[0] is NaT; diffs[i] = ts[i] - ts[i-1].

    # Check positions 1 through N-1. Position 0 has a NaT diff, not a violation.
    bad_positions = [
        pos for pos in range(1, len(diffs))
        if pd.notna(diffs.iloc[pos]) and diffs.iloc[pos] < pd.Timedelta(0)
    ]

    if bad_positions:
        first_pos = bad_positions[0]
        raise TimestampMonotonicityError(
            f"CHECK-6 FAILED: Timestamps are not strictly increasing. "
            f"Row {first_pos} has timestamp {ts.iloc[first_pos]} "
            f"which precedes row {first_pos - 1} timestamp "
            f"{ts.iloc[first_pos - 1]}. "
            f"Total out-of-order rows: {len(bad_positions)}. "
            "Sort the DataFrame by timestamp before validation."
        )


def _parse_expected_interval(timeframe: str) -> pd.Timedelta:
    """Convert a supported timeframe string to the expected candle interval."""
    if timeframe not in TIMEFRAME_TO_TIMEDELTA:
        raise UnsupportedTimeframeError(
            f"Timeframe '{timeframe}' is not supported by this harness. "
            f"Supported timeframes: {sorted(TIMEFRAME_TO_TIMEDELTA.keys())}."
        )
    return TIMEFRAME_TO_TIMEDELTA[timeframe]


def _check_no_large_gaps(
    df: pd.DataFrame,
    timeframe: str,
    max_gap_candles: int,
) -> None:
    """
    CHECK-2: No gap between consecutive timestamps may imply more than
    max_gap_candles missing candles.

    A timestamp difference strictly greater than
    (max_gap_candles + 1) × expected_interval triggers the error.

    Example — 4H data, max_gap_candles=2:
      Gap of 1 × 4H =  4H → 0 missing candles → acceptable
      Gap of 2 × 4H =  8H → 1 missing candle  → acceptable
      Gap of 3 × 4H = 12H → 2 missing candles → acceptable (boundary)
      Gap of 4 × 4H = 16H → 3 missing candles → ERROR

    df has a 0-based RangeIndex (guaranteed by validate_ohlcv).
    Row numbers in the error message are unambiguous integer positions.
    """
    expected_interval = _parse_expected_interval(timeframe)
    max_acceptable_gap: pd.Timedelta = (max_gap_candles + 1) * expected_interval

    ts = df["timestamp"]   # 0-based index matches df positions.
    diffs = ts.diff()      # diffs[0] is NaT; diffs[i] = ts[i] - ts[i-1].

    bad_positions = [
        pos for pos in range(1, len(diffs))
        if pd.notna(diffs.iloc[pos]) and diffs.iloc[pos] > max_acceptable_gap
    ]

    if bad_positions:
        first_pos = bad_positions[0]
        gap_size: pd.Timedelta = diffs.iloc[first_pos]
        missing_candle_count = int(gap_size / expected_interval) - 1
        raise DataGapError(
            f"CHECK-2 FAILED: Gap of {gap_size} detected between "
            f"row {first_pos - 1} (timestamp={ts.iloc[first_pos - 1]}) and "
            f"row {first_pos} (timestamp={ts.iloc[first_pos]}). "
            f"This implies {missing_candle_count} missing candle(s). "
            f"Maximum allowed: {max_gap_candles} missing candle(s) "
            f"(max acceptable gap = {max_acceptable_gap}). "
            f"Total gaps exceeding threshold: {len(bad_positions)}. "
            "Investigate the data source for exchange outages or download errors."
        )


def _check_ohlc_integrity(df: pd.DataFrame) -> None:
    """
    CHECK-3: OHLC values must satisfy price ordering constraints.

    For every row:
      high >= open
      high >= close
      high >= low
      low  <= open
      low  <= close

    All five constraints are checked independently so the error message
    identifies exactly which constraint(s) failed and on which rows.

    df has a 0-based RangeIndex. row_pos values in the error message
    are unambiguous integer positions.
    """
    constraints: list[tuple[str, pd.Series]] = [
        ("high >= open",  df["high"] >= df["open"]),
        ("high >= close", df["high"] >= df["close"]),
        ("high >= low",   df["high"] >= df["low"]),
        ("low <= open",   df["low"]  <= df["open"]),
        ("low <= close",  df["low"]  <= df["close"]),
    ]

    violation_lines: list[str] = []
    for constraint_name, mask in constraints:
        bad_rows = df[~mask]
        for row_pos, row in bad_rows.head(3).iterrows():
            # row_pos is an integer (0-based RangeIndex guaranteed by validate_ohlcv).
            violation_lines.append(
                f"  CHECK-3 | constraint '{constraint_name}' | "
                f"row {row_pos} | timestamp={row['timestamp']} | "
                f"open={row['open']}, high={row['high']}, "
                f"low={row['low']}, close={row['close']}"
            )

    if violation_lines:
        detail = "\n".join(violation_lines)
        raise OHLCIntegrityError(
            f"CHECK-3 FAILED: OHLC integrity violations detected.\n"
            f"{detail}\n"
            "These rows contain corrupted price data. Resolve at the source "
            "before proceeding."
        )


def _check_no_invalid_volume(df: pd.DataFrame) -> None:
    """
    CHECK-4: Volume must be strictly positive for every candle.

    Zero or negative volume is raised as an error, not silently removed.
    On a liquid exchange, a zero-volume candle indicates a fill error,
    a synthetic candle, or data corruption. Automatic removal hides data
    quality problems — the caller must inspect and resolve them.

    df has a 0-based RangeIndex. row_pos values are unambiguous integer
    positions from the original (reset) DataFrame index.
    """
    bad_mask = df["volume"] <= 0
    if not bad_mask.any():
        return

    # Iterate directly over the filtered rows using the original DataFrame
    # index. Since df has a 0-based RangeIndex (guaranteed by validate_ohlcv),
    # row_pos is the unambiguous integer position in the dataset.
    bad_rows = df[bad_mask][["timestamp", "volume"]]
    detail_lines: list[str] = []
    for row_pos, row in bad_rows.head(10).iterrows():
        detail_lines.append(
            f"  CHECK-4 | row {row_pos} | "
            f"timestamp={row['timestamp']} | volume={row['volume']}"
        )

    total_bad = int(bad_mask.sum())
    detail = "\n".join(detail_lines)
    raise InvalidVolumeError(
        f"CHECK-4 FAILED: {total_bad} row(s) have zero or negative volume.\n"
        f"First occurrences (up to 10):\n{detail}\n"
        "Do not automatically remove these rows. Inspect the source data to "
        "determine whether these are synthetic candles, backfill artifacts, "
        "or exchange data errors before proceeding."
    )


def _check_no_price_spikes(
    df: pd.DataFrame,
    spike_threshold_pct: float,
) -> None:
    """
    CHECK-5: No close price may deviate by more than spike_threshold_pct
    from the prior close.

    Close-to-close change is used because close is the canonical price for
    all indicator calculations in this harness. On 4H BTC data, a move
    exceeding the threshold is not a real market event — it is almost
    certainly a data artifact (wrong decimal, stale price, feed error).

    Applied from row 1 onward. Row 0 has no prior row and is not checked.
    pct_change() produces NaN at position 0; .fillna(False) ensures position
    0 is never flagged regardless of its close value.

    df has a 0-based RangeIndex. Row numbers are unambiguous positions.
    """
    closes = df["close"]
    pct_changes = closes.pct_change()
    bad_mask: pd.Series = pct_changes.abs().gt(spike_threshold_pct).fillna(False)

    if not bad_mask.any():
        return

    first_pos = int(bad_mask[bad_mask].index[0])
    prior_close = closes.iloc[first_pos - 1]
    current_close = closes.iloc[first_pos]
    actual_pct = pct_changes.iloc[first_pos] * 100
    total_bad = int(bad_mask.sum())

    raise PriceSpikeError(
        f"CHECK-5 FAILED: Close price spike detected at "
        f"row {first_pos} (timestamp={df['timestamp'].iloc[first_pos]}): "
        f"prior close={prior_close:.6f}, "
        f"current close={current_close:.6f}, "
        f"change={actual_pct:+.2f}% "
        f"(threshold: ±{spike_threshold_pct * 100:.1f}%). "
        f"Total rows exceeding threshold: {total_bad}. "
        "A single-candle move of this magnitude on BTC 4H/daily data "
        "is almost certainly a data error. Investigate the source."
    )


# ---------------------------------------------------------------------------
# Public validation function
# ---------------------------------------------------------------------------

def validate_ohlcv(
    df: pd.DataFrame,
    timeframe: str,
    symbol: str,
    max_gap_candles: int = 2,
    price_spike_threshold_pct: float = 0.50,
) -> ValidatedOHLCV:
    """
    Run all integrity checks on a raw OHLCV DataFrame.

    EXECUTION ORDER:
        The pre-checks (_check_required_columns, _check_not_empty,
        _check_timezone_aware_utc) run on the original DataFrame before the
        index is reset. They inspect structural properties that are unaffected
        by index resetting.

        The index is then reset to a 0-based RangeIndex. All content checks
        (CHECK-1 through CHECK-6) run on this reset copy so that row numbers
        in error messages are unambiguous integer positions.

    INDEX RESET:
        The input DataFrame's index is reset to a 0-based RangeIndex before
        the content checks run. The returned ValidatedOHLCV.df uses this
        0-based index. The caller's original DataFrame is not modified
        (reset_index returns a new DataFrame).

        Rationale: Input DataFrames may have any index (non-contiguous,
        string-based, etc.). Resetting once here ensures all error messages
        report consistent integer row positions and that downstream iloc-based
        access is unambiguous.

    Check execution order:
        Pre-1: Required columns present         (_check_required_columns)
        Pre-2: Non-empty data                   (_check_not_empty)
        Pre-3: Timestamps are UTC-aware         (_check_timezone_aware_utc)
        [index reset to 0-based RangeIndex]
        CHECK-1: No duplicate timestamps
        CHECK-6: Timestamps strictly monotonic  (before CHECK-2)
        CHECK-2: No gaps larger than max_gap_candles
        CHECK-3: OHLC ordering constraints
        CHECK-4: No zero or negative volume
        CHECK-5: No close price spikes

    Args:
        df: Raw OHLCV DataFrame with columns:
            ['timestamp', 'open', 'high', 'low', 'close', 'volume'].
            'timestamp' must be UTC-aware datetime.
        timeframe: Candle timeframe string. Supported: '4h', '1d'.
        symbol: Trading pair identifier (e.g. 'BTC/USDT'). Stored for
            traceability in downstream reports. Not validated here.
        max_gap_candles: Maximum consecutive missing candles before
            DataGapError is raised. Default: 2.
        price_spike_threshold_pct: Maximum close-to-close change as a
            fraction (0.50 = 50%). Default: 0.50.

    Returns:
        ValidatedOHLCV: Frozen wrapper around the validated, 0-based-indexed
        DataFrame. Call .to_dataframe() to get a working copy.

    Raises:
        MissingColumnError, EmptyDataError, TimezoneError,
        DuplicateTimestampError, TimestampMonotonicityError,
        DataGapError, OHLCIntegrityError, InvalidVolumeError,
        PriceSpikeError, UnsupportedTimeframeError.
    """
    # --- Pre-checks (run on original df, before index reset) ---
    # These inspect structural properties unaffected by index resetting.
    _check_required_columns(df)
    _check_not_empty(df)
    _check_timezone_aware_utc(df)

    # Reset index to 0-based integers. All content checks receive this copy.
    # The caller's original DataFrame is not modified.
    df_reset = df.reset_index(drop=True)

    # --- Content checks (run on df_reset with 0-based RangeIndex) ---
    # CHECK-1 before CHECK-6: a duplicate timestamp would produce a misleading
    # monotonicity error message if CHECK-6 ran first.
    _check_no_duplicate_timestamps(df_reset)                     # CHECK-1
    _check_timestamp_monotonicity(df_reset)                      # CHECK-6
    _check_no_large_gaps(df_reset, timeframe, max_gap_candles)   # CHECK-2
    _check_ohlc_integrity(df_reset)                              # CHECK-3
    _check_no_invalid_volume(df_reset)                           # CHECK-4
    _check_no_price_spikes(df_reset, price_spike_threshold_pct)  # CHECK-5

    ts_col = df_reset["timestamp"]
    return ValidatedOHLCV(
        df=df_reset,
        timeframe=timeframe,
        row_count=len(df_reset),
        first_timestamp=ts_col.iloc[0],
        last_timestamp=ts_col.iloc[-1],
        symbol=symbol,
    )


# ---------------------------------------------------------------------------
# Convenience summary (for entry points and logging only)
# ---------------------------------------------------------------------------

def describe_validated(validated: ValidatedOHLCV) -> str:
    """
    Return a human-readable summary of a ValidatedOHLCV for logging.

    Does not perform additional validation. Used by run_l2.py and
    run_s2.py to confirm what data has been loaded before a backtest run.
    """
    return (
        f"ValidatedOHLCV | symbol={validated.symbol} | "
        f"timeframe={validated.timeframe} | "
        f"rows={validated.row_count:,} | "
        f"first={validated.first_timestamp.isoformat()} | "
        f"last={validated.last_timestamp.isoformat()}"
    )
#```
#
#---
#
#**C. Verification Checklist**
#```
#EMPTY DATA GUARD
#□ validate_ohlcv() on a zero-row DataFrame with correct columns raises
#  EmptyDataError with "zero rows" in the message.
#□ EmptyDataError fires before TimezoneError — a zero-row DataFrame with
#  naive timestamps raises EmptyDataError, not TimezoneError.
#□ A single-row DataFrame with valid data passes the empty check.
#
#EXECUTION ORDER
#□ MissingColumnError fires before EmptyDataError:
#  a zero-row DataFrame with missing columns raises MissingColumnError.
#□ EmptyDataError fires before TimezoneError (order confirmed above).
#□ TimezoneError fires before DuplicateTimestampError.
#□ DuplicateTimestampError fires before TimestampMonotonicityError.
#
#MONOTONICITY DOCSTRING CORRECTNESS
#□ The phrase "strictly negative" appears in _check_timestamp_monotonicity
#  and "non-positive" does not.
#□ The check condition `diffs.iloc[pos] < pd.Timedelta(0)` is consistent
#  with the "strictly negative" wording.
#
#validate_ohlcv DOCSTRING CONSISTENCY
#□ The execution order section lists Pre-1, Pre-2, Pre-3 before the index
#  reset note, and CHECK-1 through CHECK-6 after it.
#□ No comment claims CHECK-1 runs before the index reset.
#□ The INDEX RESET section says "before the content checks run" (not
#  "before any check runs").
#
#INDEX RESET BEHAVIOUR
#□ Input DataFrame with index [0, 5, 10, 15] returns ValidatedOHLCV.df
#  with index [0, 1, 2, 3].
#□ Input with 0-based index is unchanged after reset.
#□ Caller's original DataFrame index is unmodified after validate_ohlcv().
#
#CHECK-4 ROW REPORTING (key fix from prior revision)
#□ A 1000-row DataFrame with volume=0 at row index 847 (in the original):
#  - After reset, that row is at position 847 (if input was already 0-based).
#  - Error message shows "row 847", not "row 0".
#□ A DataFrame with non-contiguous original index where the bad volume row
#  was originally at index 500 but is the 3rd row of the DataFrame: after
#  reset it is at position 2, and error message shows "row 2".
#
#CHECK-5 NaN HANDLING
#□ Row 0's close value, no matter how extreme, never triggers PriceSpikeError
#  (no prior row to compare against).
#
#to_dataframe() DEFENSIVE COPY
#□ a = validated.to_dataframe(); b = validated.to_dataframe()
#  assert a is not b        — two calls return distinct objects
#  assert a is not validated.df  — neither is the wrapped object
#  Mutating a does not affect validated.df.
#
#NO HARNESS MODULE IMPORTS
#□ grep for "from config\|from indicators\|from strategies\|from engine\|
#           from accounting\|from detectors\|from baselines\|from diagnostics"
#  in data/validate.py → zero matches.