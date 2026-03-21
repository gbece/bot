# indicators/volume.py
#
# Responsibility: Volume SMA and relative volume computation.
#
# CRITICAL LOOKAHEAD CONVENTION FOR VOLUME SMA:
#   volume_sma.iloc[i] = mean(volume[i-period : i])
#   This window covers the `period` bars BEFORE bar i. It does NOT include
#   volume.iloc[i]. Relative volume at bar i therefore compares the current
#   bar's volume to the average of prior bars only.
#
#   Implementation: volume.shift(1).rolling(period, min_periods=period).mean()
#   The shift moves the window boundary back by one position before rolling.
#   No shift is applied to the output.
#
# VOLUME SMA WARMUP NOTE:
#   volume.shift(1) introduces NaN at index 0.
#   First valid shifted value is at index 1 (= volume[0]).
#   Rolling with min_periods=period needs indices 1 through `period`.
#   Therefore:
#     NaN at indices 0 through period-1.
#     First valid volume_sma at index period.
#   This is one bar deeper than EMA/SMA warmup of the same period.

from __future__ import annotations

import pandas as pd


# ---------------------------------------------------------------------------
# Input validation helpers
# ---------------------------------------------------------------------------

def _validate_volume_series(series: pd.Series, name: str) -> None:
    """
    Verify that a volume Series is non-empty and numeric.

    Does not check index consistency against other Series — that is the
    responsibility of the cross-series check in compute_relative_volume.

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
            "Provide a non-empty Series before calling a volume indicator function."
        )
    if not pd.api.types.is_numeric_dtype(series):
        raise TypeError(
            f"'{name}' has dtype '{series.dtype}'. "
            "Volume indicator functions require a numeric Series."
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


def _validate_compatible_index(
    series_a: pd.Series,
    name_a: str,
    series_b: pd.Series,
    name_b: str,
) -> None:
    """
    Verify that two Series have equal length and identical indices.

    Length equality alone is insufficient: pandas arithmetic aligns on index
    labels, so two same-length Series with different indices produce NaN-filled
    results rather than raising an error. Both checks are required.

    Args:
        series_a: First Series.
        name_a:   Descriptive name for error messages.
        series_b: Second Series.
        name_b:   Descriptive name for error messages.

    Raises:
        ValueError: Different lengths or non-identical indices.
    """
    if len(series_a) != len(series_b):
        raise ValueError(
            f"'{name_a}' and '{name_b}' must have equal length. "
            f"Got: {name_a}={len(series_a)}, {name_b}={len(series_b)}."
        )
    if not series_a.index.equals(series_b.index):
        raise ValueError(
            f"'{name_a}' and '{name_b}' have different indices. "
            "Both Series must share the same index for element-wise operations."
        )


# ---------------------------------------------------------------------------
# Volume SMA
# ---------------------------------------------------------------------------

def compute_volume_sma(volume: pd.Series, period: int) -> pd.Series:
    """
    Compute the volume Simple Moving Average over the prior `period` bars.

    WINDOW DEFINITION — explicitly excludes the current bar:
        volume_sma.iloc[i] = mean(volume[i-period : i])

        The window covers exactly `period` bars prior to bar i.
        volume.iloc[i] is NOT included. This is the correct convention
        for a volume filter: the current bar's volume is compared against
        an average of prior bars, not an average that includes itself.

    IMPLEMENTATION:
        shifted = volume.shift(1)
        volume_sma = shifted.rolling(period, min_periods=period).mean()

        shifted.iloc[i] = volume.iloc[i-1]  (look-behind by one position)
        shifted.rolling(period).mean() at index i covers:
            shifted[i-period+1 : i+1] = volume[i-period : i]
        This correctly excludes volume[i].

        WHY SHIFT THE INPUT, NOT THE OUTPUT:
            Shifting the input before rolling adjusts the window boundary.
            Shifting the output after rolling displaces computed values to
            different indices, which violates the convention that
            output.iloc[i] represents the value available at bar i. Shifting
            the output is explicitly prohibited in this harness's convention.

    WARMUP:
        volume.shift(1) introduces NaN at index 0 (no prior bar).
        First valid shifted value is at index 1 (= volume[0]).
        min_periods=period requires `period` non-NaN values: indices 1..period.
        Therefore:
            NaN at indices 0 through period-1.
            First valid volume_sma at index period.
        This is one bar deeper than EMA/SMA of the same period.

    LOOKAHEAD GUARANTEE:
        volume_sma.iloc[i] uses only volume[i-period : i].
        volume.iloc[i] is not accessed. No future data.
        No shift applied to the output.

    Args:
        volume: Numeric volume Series. Non-empty.
                Typically the 'volume' column of a ValidatedOHLCV DataFrame.
        period: Rolling window size (e.g. 20 for 20-bar volume SMA).
                Must be a plain Python int >= 1.

    Returns:
        pd.Series: Volume SMA values with the same index as volume.
                   NaN at indices 0 through period-1.
                   First valid value at index period.
                   Name set to 'volume_sma_{period}'.

    Raises:
        TypeError:  volume is not numeric; period is bool or non-int.
        ValueError: volume is empty; period < 1.
    """
    _validate_volume_series(volume, "volume")
    _validate_period(period, "period")

    # Shift volume back by one position so the rolling window starts from
    # the bar prior to bar i.
    # shifted.iloc[i] = volume.iloc[i-1]; NaN at index 0.
    # LOOKAHEAD NOTE: shift(1) is a look-behind operation. No future data.
    shifted: pd.Series = volume.shift(1)

    # Roll over the shifted series. At index i, the window covers
    # shifted[i-period+1 : i+1] = volume[i-period : i].
    # min_periods=period: NaN until `period` non-NaN shifted values seen.
    volume_sma: pd.Series = shifted.rolling(
        window=period,
        min_periods=period,
    ).mean()

    volume_sma.name = f"volume_sma_{period}"
    return volume_sma


# ---------------------------------------------------------------------------
# Relative volume
# ---------------------------------------------------------------------------

def compute_relative_volume(
    volume: pd.Series,
    volume_sma: pd.Series,
) -> pd.Series:
    """
    Compute relative volume: the ratio of each bar's volume to its prior SMA.

    Formula:
        rel_vol.iloc[i] = volume.iloc[i] / volume_sma.iloc[i]

    INTERPRETATION:
        rel_vol.iloc[i] > 1.0: current bar volume exceeds the prior-period average.
        rel_vol.iloc[i] < 1.0: current bar volume is below the prior-period average.
        rel_vol.iloc[i] = 1.0: current bar volume equals the prior-period average.

    LOOKAHEAD PROPERTY:
        volume_sma.iloc[i] is the mean of prior bars only (see compute_volume_sma).
        Therefore rel_vol.iloc[i] compares the current bar's volume against
        the average of prior bars only. No current-bar volume is used in the
        denominator.

    NaN PROPAGATION:
        Where volume_sma is NaN (warmup period), rel_vol is NaN.
        Division by NaN produces NaN naturally in pandas.

    DIVISION BY ZERO GUARD:
        If volume_sma.iloc[i] == 0.0 for any valid position, the result is
        NaN rather than inf. Zero volume SMA is theoretically impossible after
        CHECK-4 validation (all volume is strictly positive), but the guard
        prevents silent inf propagation into signal evaluation if an edge case
        is ever encountered.

    Args:
        volume:     Numeric volume Series. Non-empty. Same index as volume_sma.
        volume_sma: Volume SMA Series, produced by compute_volume_sma().
                    Non-empty. Same index as volume.

    Returns:
        pd.Series: Relative volume values with the same index as volume.
                   NaN where volume_sma is NaN or zero.
                   Name set to 'relative_volume'.

    Raises:
        TypeError:  Either Series is non-numeric.
        ValueError: Either Series is empty; indices differ; lengths differ.
    """
    _validate_volume_series(volume,     "volume")
    _validate_volume_series(volume_sma, "volume_sma")
    _validate_compatible_index(volume, "volume", volume_sma, "volume_sma")

    # Replace zero denominators with NaN before division.
    # This prevents inf from appearing in the output.
    # Under normal validated data this mask is always False, but the guard
    # is explicit for auditability.
    safe_sma: pd.Series = volume_sma.where(volume_sma != 0.0, other=float("nan"))

    rel_vol: pd.Series = volume / safe_sma
    rel_vol.name = "relative_volume"
    return rel_vol


# ---------------------------------------------------------------------------
# Module-level convention record (for auditability)
# ---------------------------------------------------------------------------

VOLUME_CONVENTIONS: dict[str, str] = {
    "lookahead_rule": (
        "volume_sma.iloc[i] = mean(volume[i-period : i]). "
        "volume.iloc[i] is NOT included in the SMA window. "
        "No shift applied to any output."
    ),
    "implementation_mechanism": (
        "volume.shift(1).rolling(period, min_periods=period).mean(). "
        "The input is shifted before rolling — the output is not shifted."
    ),
    "warmup_rule": (
        "NaN at indices 0 through period-1. "
        "First valid volume_sma at index period. "
        "One bar deeper than EMA/SMA warmup of the same period."
    ),
    "relative_volume_definition": (
        "rel_vol.iloc[i] = volume.iloc[i] / volume_sma.iloc[i]. "
        "Compares current bar volume to average of PRIOR bars only. "
        "NaN where volume_sma is NaN or zero."
    ),
}
#```
#
#---
#
#**F. Key Design Decisions and Assumptions**
#
#**Shift-then-roll, not roll-then-shift.** Both produce the same window content at each index, but only shift-then-roll is consistent with the harness's convention that `output.iloc[i]` represents the value available at bar `i`. Rolling then shifting the output moves computed values off their natural index positions — a value computed from `volume[i-period : i]` would be stored at index `i+1` rather than `i`, breaking the convention for any caller that accesses by index label.
#
#**`compute_relative_volume` does not call `compute_volume_sma` internally.** The volume SMA is pre-computed and passed as an argument. This keeps both functions pure and independently testable: a test for relative volume can pass a synthetic SMA with known values without depending on volume SMA computation. It also prevents any accidental double-shift if the function were called with an already-shifted series.
#
#**No `min_periods` argument exposed on `compute_relative_volume`.** Relative volume has no independent period — its warmup is fully determined by the `volume_sma` input, which already carries NaN in the appropriate warmup positions. Exposing a redundant parameter would create the possibility of inconsistency between the two functions.
#
#**`volume_sma.where(volume_sma != 0.0, other=float("nan"))` uses a new Series, not in-place.** This avoids any mutation of the input `volume_sma` argument, which is a contract of pure functions in this harness. The `safe_sma` variable is local to the function call.
#
#**No check that `volume_sma` was actually produced by `compute_volume_sma`.** Enforcing this would require either duck typing on the Series name or a wrapper type, neither of which belongs in a minimal research harness. The docstring documents the expectation; the index compatibility check is the structural enforcement.
#
#---
#
#**G. Verification Checklist Before Proceeding to Step 6**
#```
#IMPORT
#□ python -c "from indicators.volume import compute_volume_sma,
#             compute_relative_volume" — no errors.
#□ grep for harness module imports in indicators/volume.py → zero matches.
#
#_validate_period — BOOL AND TYPE REJECTION
#□ compute_volume_sma(vol, True)  raises TypeError with "bool" in message.
#□ compute_volume_sma(vol, False) raises TypeError with "bool" in message.
#□ compute_volume_sma(vol, 20.0) raises TypeError with "float" in message.
#□ compute_volume_sma(vol, 0)    raises ValueError ("must be >= 1").
#□ compute_volume_sma(vol, 20)   passes validation.
#
#_validate_compatible_index
#□ volume and volume_sma same length but different indices → ValueError
#  mentioning index mismatch.
#□ volume length 10, volume_sma length 8 → ValueError mentioning lengths.
#□ Both same length and same 0-based index → no exception.
#
#compute_volume_sma — WINDOW EXCLUDES CURRENT BAR (critical test)
#□ volume = pd.Series([100.0, 200.0, 300.0, 400.0, 500.0, 600.0])
#  sma = compute_volume_sma(volume, period=3)
#
#  Verify each valid value manually:
#    sma.iloc[3] = mean(volume[0:3]) = mean(100, 200, 300) = 200.0
#    sma.iloc[4] = mean(volume[1:4]) = mean(200, 300, 400) = 300.0
#    sma.iloc[5] = mean(volume[2:5]) = mean(300, 400, 500) = 400.0
#
#  None of the SMA values include the volume at the same index:
#    sma.iloc[3] = 200.0, NOT mean(100,200,300,400)=250.0 ← would include vol[3]
#    sma.iloc[4] = 300.0, NOT mean(200,300,400,500)=350.0 ← would include vol[4]
#
#□ sma.iloc[3] == 200.0
#□ sma.iloc[4] == 300.0
#□ sma.iloc[5] == 400.0
#
#compute_volume_sma — WARMUP DEPTH (period=20)
#□ volume = pd.Series(range(1, 42), dtype=float)  (41 rows)
#  sma = compute_volume_sma(volume, period=20)
#  sma.iloc[0:20].isna().all() == True   (indices 0 through 19 are NaN)
#  pd.isna(sma.iloc[19]) == True         (index 19 = period-1, still NaN)
#  pd.isna(sma.iloc[20]) == False        (index 20 = period, first valid)
#
#□ Confirm warmup is `period` bars, not `period-1`:
#  A standard rolling(20).mean() without shift would have first valid at index 19.
#  With shift(1) before rolling, first valid is at index 20.
#  sma.iloc[19] is NaN  ← would be valid without the shift
#
#compute_volume_sma — CORRECTNESS CONTRAST WITH NAIVE ROLLING
#□ volume = pd.Series([10.0, 20.0, 30.0, 40.0], dtype=float)
#  naive = volume.rolling(2, min_periods=2).mean()
#  correct = compute_volume_sma(volume, period=2)
#
#  naive.iloc[2] = mean(volume[1:3]) = mean(20, 30) = 25.0  ← includes volume[2]=30
#  correct.iloc[2] = mean(volume[0:2]) = mean(10, 20) = 15.0 ← excludes volume[2]
#
#□ naive.iloc[2] == 25.0  (confirms what naive rolling computes — WRONG for our use)
#□ correct.iloc[2] == 15.0 (confirms our implementation is correct)
#
#compute_volume_sma — NAME
#□ compute_volume_sma(volume, 20).name == "volume_sma_20"
#□ compute_volume_sma(volume, 5).name  == "volume_sma_5"
#
#compute_volume_sma — SAME INDEX AS INPUT
#□ sma.index.equals(volume.index) == True
#
#compute_relative_volume — CORRECT RATIO
#□ volume    = pd.Series([NaN, NaN, NaN, 400.0, 600.0, 300.0])
#  volume_sma = pd.Series([NaN, NaN, NaN, 200.0, 300.0, 400.0])
#  rel_vol = compute_relative_volume(volume, volume_sma)
#
#  rel_vol.iloc[3] == 400.0 / 200.0 == 2.0
#  rel_vol.iloc[4] == 600.0 / 300.0 == 2.0
#  rel_vol.iloc[5] == 300.0 / 400.0 == 0.75
#  rel_vol.iloc[0:3].isna().all() == True
#
#compute_relative_volume — DIVISION BY ZERO GUARD
#□ volume    = pd.Series([100.0, 200.0])
#  volume_sma = pd.Series([0.0,   50.0])
#  rel_vol = compute_relative_volume(volume, volume_sma)
#  pd.isna(rel_vol.iloc[0]) == True    (0.0 denominator → NaN, not inf)
#  rel_vol.iloc[1] == 4.0              (normal division unaffected)
#
#compute_relative_volume — NaN SMA PROPAGATES TO NaN OUTPUT
#□ volume    = pd.Series([500.0, 500.0, 500.0])
#  volume_sma = pd.Series([NaN,   250.0, NaN])
#  rel_vol = compute_relative_volume(volume, volume_sma)
#  pd.isna(rel_vol.iloc[0]) == True
#  rel_vol.iloc[1] == 2.0
#  pd.isna(rel_vol.iloc[2]) == True
#
#compute_relative_volume — NAME
#□ compute_relative_volume(volume, volume_sma).name == "relative_volume"
#
#compute_relative_volume — DOES NOT MUTATE INPUT SMA
#□ volume_sma_before = volume_sma.copy()
#  _ = compute_relative_volume(volume, volume_sma)
#  volume_sma.equals(volume_sma_before) == True
#
#NO SIDE EFFECTS
#□ volume Series is unmodified after compute_volume_sma() returns.
#□ Both input Series are unmodified after compute_relative_volume() returns.
#
#SHIFT APPLIED TO INPUT NOT OUTPUT (structural confirmation)
#□ Inspect compute_volume_sma: the word "shift" appears exactly once,
#  applied to `volume` before `.rolling()`. The rolling output is not shifted.
#  grep -n "\.shift(" indicators/volume.py
#  → exactly 1 match, on the line `shifted: pd.Series = volume.shift(1)`