# data/align.py
#
# Responsibility: Point-in-time alignment of daily indicator values and regime
# labels to 4H bar timestamps, enforcing the strict D+1 availability rule.
#
# D+1 AVAILABILITY RULE:
#   A daily value computed from day D is available to a 4H bar if and only if
#   that bar's UTC timestamp is >= D+1 00:00:00 UTC.
#
#   A 4H bar at any time on day D (including 23:00 UTC) does NOT have access
#   to day D's daily value. It sees only day D-1's value.
#
# MECHANISM:
#   1. Normalize daily index to midnight UTC (any time on day D → D 00:00 UTC).
#   2. Add pd.Timedelta(days=1): D 00:00 UTC → D+1 00:00 UTC.
#   3. reindex(four_h_dt_index, method='ffill'): for each 4H timestamp T,
#      find the most recent shifted daily index value <= T and use that value.
#
#   Example:
#     Daily bar 2024-01-15 (any time) → shifted to 2024-01-16 00:00 UTC.
#     4H bar at 2024-01-15 23:00 UTC → sees value from 2024-01-14 daily bar.
#     4H bar at 2024-01-16 00:00 UTC → sees value from 2024-01-15 daily bar.

from __future__ import annotations

import pandas as pd


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class AlignmentError(Exception):
    """Base class for alignment-related errors."""


class DuplicateDailyDateError(AlignmentError):
    """
    Daily series index produces duplicate UTC calendar dates after midnight
    normalization. Indicates multiple daily bars within the same UTC day.
    """


class TimezoneAlignmentError(AlignmentError):
    """Timestamps are not timezone-aware UTC."""


class AlignmentInputError(AlignmentError):
    """Input to an alignment function is structurally invalid."""


# ---------------------------------------------------------------------------
# Internal validation and preparation helpers
# ---------------------------------------------------------------------------

def _validate_nonempty(obj: pd.Series | pd.DatetimeIndex, name: str) -> None:
    """
    Raise AlignmentInputError if obj has zero length.

    Args:
        obj:  The Series or DatetimeIndex to check.
        name: Descriptive name for error messages.

    Raises:
        AlignmentInputError: obj is empty.
    """
    if len(obj) == 0:
        raise AlignmentInputError(
            f"'{name}' is empty. Alignment requires at least one element."
        )


def _validate_utc_datetimeindex(index: pd.DatetimeIndex, name: str) -> None:
    """
    Verify that a DatetimeIndex is timezone-aware UTC.

    Args:
        index: The DatetimeIndex to validate.
        name:  Descriptive name for error messages.

    Raises:
        TimezoneAlignmentError: Index is not UTC-aware.
    """
    if index.tz is None:
        raise TimezoneAlignmentError(
            f"'{name}' has a timezone-naive DatetimeIndex. "
            "All timestamps must be UTC-aware."
        )
    tz_name = str(index.tz)
    if tz_name not in ("UTC", "utc", "Etc/UTC"):
        raise TimezoneAlignmentError(
            f"'{name}' timezone is '{tz_name}', expected UTC. "
            "Convert to UTC before alignment."
        )


def _validate_daily_series_input(series: pd.Series, name: str) -> None:
    """
    Validate a daily Series for use in alignment.

    Requires:
        - Non-empty
        - Index is a pd.DatetimeIndex
        - Index is UTC-aware

    Args:
        series: The daily Series to validate.
        name:   Descriptive name for error messages.

    Raises:
        AlignmentInputError:   Empty, or index is not a DatetimeIndex.
        TimezoneAlignmentError: Index is not UTC-aware.
    """
    _validate_nonempty(series, name)

    if not isinstance(series.index, pd.DatetimeIndex):
        raise AlignmentInputError(
            f"'{name}' must have a pd.DatetimeIndex. "
            f"Got index type '{type(series.index).__name__}'. "
            "Daily series must be indexed by UTC-aware datetime."
        )

    _validate_utc_datetimeindex(series.index, name)


def _extract_4h_datetime_and_original_index(
    four_h_timestamps: pd.Series | pd.DatetimeIndex,
    name: str,
) -> tuple[pd.DatetimeIndex, pd.Index]:
    """
    Extract a UTC-aware DatetimeIndex and the original index from
    four_h_timestamps.

    Accepts either:
      - pd.DatetimeIndex: used directly as dt_index; also used as original_index.
      - pd.Series (datetime dtype): datetime values become dt_index;
        Series.index (typically a 0-based RangeIndex) becomes original_index.

    The original_index is used to construct the final output Series so that
    it shares the same index as the input 4H DataFrame (0-based RangeIndex
    from ValidatedOHLCV), enabling direct column assignment.

    Args:
        four_h_timestamps: UTC-aware DatetimeIndex or datetime Series.
        name:              Descriptive name for error messages.

    Returns:
        dt_index:       UTC-aware DatetimeIndex of the 4H timestamps.
        original_index: The index to use for the aligned output Series.

    Raises:
        AlignmentInputError:   Input is empty, wrong type, or not datetime.
        TimezoneAlignmentError: Timestamps are not UTC-aware.
    """
    if isinstance(four_h_timestamps, pd.DatetimeIndex):
        _validate_nonempty(four_h_timestamps, name)
        dt_index: pd.DatetimeIndex = four_h_timestamps
        original_index: pd.Index = four_h_timestamps

    elif isinstance(four_h_timestamps, pd.Series):
        _validate_nonempty(four_h_timestamps, name)

        if not pd.api.types.is_datetime64_any_dtype(four_h_timestamps):
            raise AlignmentInputError(
                f"'{name}' is a pd.Series but does not contain datetime values. "
                f"Got dtype '{four_h_timestamps.dtype}'. "
                "Provide the 'timestamp' column from a ValidatedOHLCV DataFrame."
            )

        # Extract datetime values into a DatetimeIndex for the reindex operation.
        # Preserve the Series' own index (e.g. 0-based RangeIndex) for output.
        dt_index = pd.DatetimeIndex(four_h_timestamps.values)
        original_index = four_h_timestamps.index

    else:
        raise AlignmentInputError(
            f"'{name}' must be a pd.DatetimeIndex or a pd.Series of datetime values. "
            f"Got {type(four_h_timestamps).__name__}."
        )

    # Validate UTC timezone on the extracted DatetimeIndex.
    _validate_utc_datetimeindex(dt_index, name)

    return dt_index, original_index


def _apply_d_plus_1_shift(daily_series: pd.Series) -> pd.Series:
    """
    Normalize the daily series index to midnight UTC and shift by +1 day.

    Implements the D+1 availability rule:
      A daily bar with any timestamp on calendar day D becomes available
      at D+1 00:00:00 UTC.

    Steps:
      1. Normalize index to midnight UTC via DatetimeIndex.normalize().
         This maps any timestamp on day D to D 00:00:00 UTC.
      2. Check for duplicate calendar dates after normalization.
      3. Add pd.Timedelta(days=1) to each index entry.

    The original Series values are preserved unchanged. Only the index is
    modified.

    WHY normalize() AND NOT floor('D'):
      For a UTC-aware DatetimeIndex, normalize() and floor('D') produce
      identical results — both set each timestamp to 00:00:00 UTC on its
      calendar day. normalize() is used because it is more explicit about
      the intent (normalize to the day boundary), and it avoids any
      ambiguity about frequency-string interpretation across pandas versions.

    Args:
        daily_series: Already validated daily Series with UTC DatetimeIndex.

    Returns:
        pd.Series: Same values, index shifted to D+1 midnight UTC.
                   Series name is preserved.

    Raises:
        DuplicateDailyDateError: Normalization produces duplicate dates,
            meaning two or more daily bars fell on the same UTC calendar day.
    """
    normalized_index: pd.DatetimeIndex = daily_series.index.normalize()

    # Check for duplicate dates after normalization.
    # Two bars at different times on the same UTC day (e.g., 00:00 and 08:00)
    # would both normalize to the same midnight timestamp. This cannot be
    # resolved unambiguously — raise explicitly.
    if normalized_index.duplicated().any():
        duplicate_dates = normalized_index[
            normalized_index.duplicated(keep=False)
        ].unique()
        dup_strs = [str(d.date()) for d in duplicate_dates[:5]]
        raise DuplicateDailyDateError(
            f"Daily series index produces duplicate UTC calendar dates after "
            f"midnight normalization: {dup_strs}. "
            "This indicates multiple daily bars within the same UTC calendar day. "
            "Resolve at the data source before alignment."
        )

    # Shift to D+1: the value from day D becomes available at D+1 00:00 UTC.
    shifted_index: pd.DatetimeIndex = normalized_index + pd.Timedelta(days=1)

    return pd.Series(
        data=daily_series.values,
        index=shifted_index,
        name=daily_series.name,
    )


# ---------------------------------------------------------------------------
# Public alignment functions
# ---------------------------------------------------------------------------

def align_daily_to_4h(
    daily_series: pd.Series,
    four_h_timestamps: pd.Series | pd.DatetimeIndex,
) -> pd.Series:
    """
    Align a daily numeric indicator Series to 4H bar timestamps using the
    strict D+1 availability rule.

    D+1 RULE (exact definition):
        The daily value from day D is available to a 4H bar if and only if
        that bar's UTC timestamp is >= D+1 00:00:00 UTC.

        A 4H bar at 2024-01-15 23:00 UTC does NOT see the 2024-01-15 daily value.
        A 4H bar at 2024-01-16 00:00 UTC is the FIRST bar that sees it.

    ALIGNED OUTPUT VALUE:
        aligned.iloc[i] = the daily value from day D, where D is the most
        recent calendar day such that D+1 00:00 UTC <= four_h_timestamps[i].

        Equivalently: the daily value whose shifted index (D+1 midnight UTC)
        is the largest shifted index value <= four_h_timestamps[i].

        NaN is returned for any 4H bar that precedes the D+1 availability
        timestamp of the first daily bar (i.e., during the warmup period
        before the first daily bar's data becomes available).

    OUTPUT INDEX:
        Matches the original index of four_h_timestamps:
        - If four_h_timestamps is a pd.Series, the output has the same index
          (typically a 0-based RangeIndex). This allows direct column assignment
          to the 4H DataFrame from ValidatedOHLCV.
        - If four_h_timestamps is a pd.DatetimeIndex, the output uses it.

    Args:
        daily_series:      Numeric daily Series with a UTC-aware DatetimeIndex.
                           Typically a pre-computed daily indicator (e.g., SMA-200).
        four_h_timestamps: pd.Series (datetime dtype) or pd.DatetimeIndex.
                           UTC-aware. Typically ValidatedOHLCV.df['timestamp'].

    Returns:
        pd.Series: Aligned numeric values with the same length and index as
                   four_h_timestamps. NaN for bars before first available value.
                   Name preserved from daily_series.

    Raises:
        AlignmentInputError:     Invalid type or empty input.
        TimezoneAlignmentError:  Non-UTC timestamps.
        DuplicateDailyDateError: Duplicate calendar dates after normalization.
    """
    _validate_daily_series_input(daily_series, "daily_series")
    dt_index, original_index = _extract_4h_datetime_and_original_index(
        four_h_timestamps, "four_h_timestamps"
    )

    # Apply D+1 shift to create availability-anchored daily series.
    shifted: pd.Series = _apply_d_plus_1_shift(daily_series)

    # Reindex to 4H timestamps with forward fill.
    #
    # For each 4H timestamp T in dt_index, reindex finds the largest
    # shifted daily index value S such that S <= T, and uses that daily value.
    # If no S <= T exists (bars before the first daily value), the result is NaN.
    #
    # MONOTONICITY REQUIREMENT:
    #   Both shifted.index and dt_index must be monotonically increasing.
    #   shifted.index is monotonic because: the input daily_series was validated
    #   (monotonic after CHECK-6), normalization preserves order (all same-day
    #   duplication was already rejected), and adding a constant Timedelta
    #   preserves monotonicity.
    #   dt_index is monotonic because: it originates from a ValidatedOHLCV
    #   timestamp column (monotonic after CHECK-6).
    aligned_dt: pd.Series = shifted.reindex(dt_index, method="ffill")

    # Reconstruct with the original index to preserve 0-based RangeIndex
    # when the input was a pd.Series (the typical case from ValidatedOHLCV).
    return pd.Series(
        data=aligned_dt.values,
        index=original_index,
        name=daily_series.name,
    )


def align_regime_labels(
    daily_labels: pd.Series,
    four_h_timestamps: pd.Series | pd.DatetimeIndex,
    missing_label: str = "UNDEFINED",
) -> pd.Series:
    """
    Align daily regime label strings to 4H bar timestamps using the strict
    D+1 availability rule.

    Applies identical alignment logic to align_daily_to_4h. The two
    differences are:
      1. Input values are strings, not numerics.
      2. Positions with no available daily label are filled with
         `missing_label` (default: 'UNDEFINED') instead of NaN.

    MISSING LABEL CONVENTION:
        'UNDEFINED' is used instead of NaN to keep the output type-consistent
        (all values are strings) and to make the absence of a regime label
        explicit. Strategy and engine code must check for 'UNDEFINED' and
        skip signal evaluation on those bars.

    D+1 RULE:
        See align_daily_to_4h — the rule is identical.

    OUTPUT INDEX:
        See align_daily_to_4h — the behavior is identical.

    Args:
        daily_labels:      String-valued daily Series with a UTC-aware
                           DatetimeIndex. Values are regime label strings
                           (e.g., 'STRONG_BULL', 'BEAR', 'TRANSITION').
        four_h_timestamps: pd.Series (datetime dtype) or pd.DatetimeIndex.
                           UTC-aware.
        missing_label:     String used to fill positions with no available
                           daily label. Default: 'UNDEFINED'.

    Returns:
        pd.Series: Aligned label strings with the same length and index as
                   four_h_timestamps. `missing_label` for bars before the
                   first available daily label. Name preserved from daily_labels.

    Raises:
        AlignmentInputError:     Invalid type or empty input.
        TimezoneAlignmentError:  Non-UTC timestamps.
        DuplicateDailyDateError: Duplicate calendar dates after normalization.
        TypeError:               missing_label is not a string.
    """
    if not isinstance(missing_label, str):
        raise TypeError(
            f"'missing_label' must be a str, "
            f"got {type(missing_label).__name__} ({missing_label!r})."
        )

    _validate_daily_series_input(daily_labels, "daily_labels")
    dt_index, original_index = _extract_4h_datetime_and_original_index(
        four_h_timestamps, "four_h_timestamps"
    )

    # Apply D+1 shift.
    shifted: pd.Series = _apply_d_plus_1_shift(daily_labels)

    # Reindex to 4H timestamps with forward fill.
    # Same mechanism as align_daily_to_4h — see that function for rationale.
    # For string Series, ffill propagates the last non-NaN string forward.
    aligned_dt: pd.Series = shifted.reindex(dt_index, method="ffill")

    # Replace NaN positions (before first available daily label) with
    # missing_label. NaN arises here because ffill found no prior daily value
    # for those 4H bars (they precede the D+1 availability of the first bar).
    # fillna() on an object-dtype Series correctly replaces float NaN with
    # the string sentinel.
    aligned_filled: pd.Series = aligned_dt.fillna(missing_label)

    # Reconstruct with the original index.
    return pd.Series(
        data=aligned_filled.values,
        index=original_index,
        name=daily_labels.name,
    )
#```
#
#---
#
#**F. Key Design Decisions and Assumptions**
#
#**`reindex(..., method='ffill')` over `merge_asof`.** `pd.merge_asof` is an alternative that also performs backward-fill alignment between two differently-indexed Series. However, it requires constructing temporary DataFrames and is less transparent in the context of this harness. `reindex` with `method='ffill'` is a single operation whose behavior is fully described by the pandas docs and whose contract is directly testable. The monotonicity requirement for both indices is guaranteed by the validation pipeline.
#
#**`_apply_d_plus_1_shift` is a shared internal function.** Both public functions use the same D+1 shift logic. Sharing it ensures that the alignment rule is implemented exactly once and that any future correction applies to both functions simultaneously. The alternative — inlining the shift in each public function — creates two code paths that could diverge.
#
#**`pd.Series(data=..., index=original_index)` reconstructs the output.** After `reindex` operates on the `DatetimeIndex`, the resulting Series has a `DatetimeIndex`. Reconstruction from `.values` with `original_index` (the 0-based `RangeIndex` from `ValidatedOHLCV`) is the clean way to return a Series that can be directly assigned as a column to the 4H DataFrame. This is the most important structural decision in the file.
#
#**`normalize()` not `floor('D')`.** Both produce identical results for UTC-aware timestamps. `normalize()` is more semantically precise for this use case and avoids any frequency-string dependency.
#
#**`missing_label` is validated as `str`.** Accepting `None` would silently produce NaN in the output, which is indistinguishable from the NaN produced by `ffill` before filling. The string validation ensures the sentinel is always a distinct, non-NaN value.
#
#---
#
#**G. Verification Checklist Before Proceeding to Step 7**
#```
#IMPORT
#□ python -c "from data.align import align_daily_to_4h, align_regime_labels"
#  — no errors.
#□ grep for harness module imports in data/align.py → zero matches.
#
#D+1 RULE — CORE CORRECTNESS
#□ Build a daily Series with index at 2024-01-15 00:00 UTC, value=100.0.
#  Build a 4H timestamps Series:
#    bar 0: 2024-01-14 20:00 UTC  → should get NaN  (before D+1)
#    bar 1: 2024-01-15 00:00 UTC  → should get NaN  (same day as daily bar)
#    bar 2: 2024-01-15 20:00 UTC  → should get NaN  (same day as daily bar)
#    bar 3: 2024-01-16 00:00 UTC  → should get 100.0 (first bar on D+1)
#    bar 4: 2024-01-16 20:00 UTC  → should get 100.0 (still D+1 day)
#  aligned = align_daily_to_4h(daily_series, four_h_timestamps)
#  pd.isna(aligned.iloc[0]) == True
#  pd.isna(aligned.iloc[1]) == True   ← same-day leakage test
#  pd.isna(aligned.iloc[2]) == True   ← last bar of day D still NaN
#  aligned.iloc[3] == 100.0           ← D+1 00:00 gets the value
#  aligned.iloc[4] == 100.0
#
#□ SAME-DAY LEAKAGE IS STRUCTURALLY IMPOSSIBLE:
#  aligned.iloc[1] must be NaN (not 100.0).
#  This is the most critical correctness test for this module.
#
#MULTIPLE DAILY BARS — CORRECT PROPAGATION
#□ Daily series:
#    2024-01-15 00:00 UTC → 100.0
#    2024-01-16 00:00 UTC → 200.0
#  4H bars spanning 2024-01-15 through 2024-01-17:
#    2024-01-16 00:00 UTC → 100.0  (Jan 15 value, available from Jan 16)
#    2024-01-16 16:00 UTC → 100.0  (still Jan 15 value)
#    2024-01-17 00:00 UTC → 200.0  (Jan 16 value, available from Jan 17)
#    2024-01-17 04:00 UTC → 200.0  (still Jan 16 value)
#
#OUTPUT INDEX PRESERVATION — RANGEINDEX CASE
#□ four_h_timestamps is a pd.Series with index RangeIndex(0, 10, 1)
#  and datetime values (UTC-aware).
#  result = align_daily_to_4h(daily_series, four_h_timestamps)
#  result.index.equals(four_h_timestamps.index) == True
#  (Output is NOT DatetimeIndex — it preserves the 0-based RangeIndex.)
#
#OUTPUT INDEX — DATETIMEINDEX CASE
#□ four_h_timestamps is a pd.DatetimeIndex.
#  result = align_daily_to_4h(daily_series, four_h_timestamps)
#  result.index.equals(four_h_timestamps) == True
#
#NON-MIDNIGHT DAILY TIMESTAMPS — NORMALIZATION
#□ Daily series with index at 2024-01-15 08:00 UTC (not midnight).
#  After internal normalization, treated as 2024-01-15 → available 2024-01-16.
#  4H bar at 2024-01-16 00:00 UTC → gets the value.
#  4H bar at 2024-01-15 23:00 UTC → gets NaN (or prior value).
#  Same result as if daily bar was at 2024-01-15 00:00 UTC.
#
#DUPLICATE DATE DETECTION
#□ Daily series with two bars:
#    2024-01-15 00:00 UTC → 100.0
#    2024-01-15 12:00 UTC → 110.0
#  align_daily_to_4h() raises DuplicateDailyDateError.
#  Error message identifies "2024-01-15" as the duplicate date.
#
#TIMEZONE VALIDATION
#□ Daily series with timezone-naive DatetimeIndex raises TimezoneAlignmentError.
#□ Daily series with Europe/London timezone raises TimezoneAlignmentError.
#□ four_h_timestamps Series with naive datetime values raises TimezoneAlignmentError.
#
#EMPTY INPUT
#□ Empty daily series raises AlignmentInputError ("empty").
#□ Empty four_h_timestamps raises AlignmentInputError ("empty").
#
#WRONG TYPE
#□ four_h_timestamps as a plain list raises AlignmentInputError.
#□ four_h_timestamps as a numeric pd.Series raises AlignmentInputError
#  (dtype check fails).
#□ daily_series with RangeIndex (not DatetimeIndex) raises AlignmentInputError.
#
#align_regime_labels — LABEL PROPAGATION
#□ Daily labels:
#    2024-01-15 00:00 UTC → 'BEAR'
#    2024-01-16 00:00 UTC → 'STRONG_BULL'
#  4H bars:
#    2024-01-15 20:00 UTC → 'UNDEFINED'  (before D+1 of Jan 15)
#    2024-01-16 00:00 UTC → 'BEAR'
#    2024-01-16 16:00 UTC → 'BEAR'
#    2024-01-17 00:00 UTC → 'STRONG_BULL'
#  result.iloc at 2024-01-15 20:00 == 'UNDEFINED' (not NaN)
#
#align_regime_labels — MISSING LABEL FILL
#□ 4H bars before the first available daily label get 'UNDEFINED', not NaN.
#  pd.isna(result.iloc[0]) == False
#  result.iloc[0] == 'UNDEFINED'
#
#align_regime_labels — CUSTOM MISSING LABEL
#□ align_regime_labels(daily_labels, four_h_ts, missing_label='NO_DATA')
#  returns 'NO_DATA' for bars before the first available label.
#
#align_regime_labels — missing_label TYPE CHECK
#□ align_regime_labels(daily_labels, four_h_ts, missing_label=None)
#  raises TypeError with "str" in message.
#□ align_regime_labels(daily_labels, four_h_ts, missing_label=42)
#  raises TypeError.
#
#NAME PRESERVATION
#□ daily_series.name = 'sma_200'
#  align_daily_to_4h(daily_series, four_h_ts).name == 'sma_200'
#□ daily_labels.name = 'regime'
#  align_regime_labels(daily_labels, four_h_ts).name == 'regime'
#
#OUTPUT LENGTH
#□ len(result) == len(four_h_timestamps) for all valid inputs.
#
#NO MUTATION OF INPUTS
#□ daily_series and four_h_timestamps are unmodified after each call.