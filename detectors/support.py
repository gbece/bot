# detectors/support.py
#
# Responsibility: Support level detection (Variant A and Variant B) and
# detector overlap comparison.
#
# NO-LOOKAHEAD RULE (enforced throughout):
#   Both detectors receive bars_slice containing bars [start, ..., i-1].
#   Bar i (the current evaluation bar) is NEVER included in bars_slice.
#   All indices referenced in SupportLevel output are absolute integer bar
#   positions from the full ValidatedOHLCV DataFrame.
#
# VARIANT A: Fixed-Tolerance Price Clustering
#   Groups raw candle lows by price proximity. Applies debounce and bounce
#   confirmation. Level price = median of confirmed touch lows.
#
# VARIANT B: Pivot Low Structural Detection
#   Identifies confirmed pivot lows (local minima over a symmetric window).
#   Groups pivots by price proximity. Applies debounce.
#   Level price = lowest pivot in group.
#
# LOOKAHEAD BOUNDARY IN VARIANT B:
#   A pivot at bar j requires bars j-half_window through j+half_window.
#   With pivot_window=5, half_window=2.
#   In a slice ending at bar i-1: j+2 <= i-1, so j <= i-3.
#   Structurally enforced: loop range is range(half_window, n-half_window),
#   which excludes the last half_window positions in the slice.

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Optional

import numpy as np
import pandas as pd

from config.params import DetectorAParams, DetectorBParams
from indicators.volatility import compute_atr


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# ATR period used internally for bounce confirmation in Variant A.
# Consistent with the harness-wide ATR period (S2Params.atr_period = 14).
# Not exposed as a parameter to avoid adding a free variable to the detector.
_BOUNCE_ATR_PERIOD: int = 14

# Proximity threshold used in compute_detector_overlap() to define
# "same level" when comparing signals from two detectors.
# Specified in the research spec as "same bar, same level ± 0.5%".
# Not a tunable parameter — part of the overlap metric definition.
OVERLAP_LEVEL_PROXIMITY_PCT: float = 0.005


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class DetectorError(Exception):
    """Invalid input to a support detector function."""


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass
class SupportLevel:
    """
    A detected support level from either Variant A or Variant B.

    All bar index fields are absolute integer positions in the full
    ValidatedOHLCV DataFrame (0-based RangeIndex), not positions
    within the bars_slice passed to the detector.

    Fields:
        level_price:      Canonical price for this support level.
                          Variant A: median of confirmed touch lows.
                          Variant B: lowest pivot in the group.
        touch_count:      Number of confirmed touches (after debounce
                          and bounce confirmation where applicable).
        first_touch_bar:  Absolute bar index of the earliest touch.
        last_touch_bar:   Absolute bar index of the most recent touch.
        detector_variant: 'A' or 'B'.
        touch_bar_indices: Absolute bar indices of all confirmed touches,
                          in chronological order. Used for level_age_bars
                          computation in the engine.
    """
    level_price: float
    touch_count: int
    first_touch_bar: int
    last_touch_bar: int
    detector_variant: str           # 'A' or 'B'
    touch_bar_indices: list[int] = field(default_factory=list)


@dataclass(frozen=True)
class BreakdownSignal:
    """
    A single breakdown signal event, used for detector overlap comparison.

    A BreakdownSignal represents a bar on which a support level breakdown
    was detected by one of the detectors and would have triggered an S2 entry.

    Not produced by the detectors directly — created by the engine or
    diagnostics code after evaluating breakdowns against detected levels.

    Fields:
        bar_index:       Absolute bar index at which the breakdown fired.
        level_price:     Price of the support level that broke down.
        detector_variant: 'A' or 'B' (which detector identified the level).
    """
    bar_index: int
    level_price: float
    detector_variant: str


# ---------------------------------------------------------------------------
# Shared internal helpers
# ---------------------------------------------------------------------------

def _apply_debounce(
    sorted_bar_indices: list[int],
    min_bars_between: int,
) -> list[int]:
    """
    Remove bars from a sorted list that are within min_bars_between of the
    prior kept bar.

    Greedy: keeps the earliest bar in each debounce window.

    Args:
        sorted_bar_indices: Bar indices in ascending order.
        min_bars_between:   Minimum bars required between two kept touches.

    Returns:
        list[int]: Debounced subset, preserving chronological order.
    """
    if not sorted_bar_indices:
        return []
    kept: list[int] = [sorted_bar_indices[0]]
    for bar_idx in sorted_bar_indices[1:]:
        if bar_idx - kept[-1] >= min_bars_between:
            kept.append(bar_idx)
    return kept


def _median_of_floats(values: list[float]) -> float:
    """
    Compute the median of a non-empty list of floats.

    For an even-length list, returns the average of the two middle values.

    Args:
        values: Non-empty list of floats.

    Returns:
        float: Median value.
    """
    sorted_vals = sorted(values)
    n = len(sorted_vals)
    mid = n // 2
    if n % 2 == 1:
        return sorted_vals[mid]
    return (sorted_vals[mid - 1] + sorted_vals[mid]) / 2.0


def _cluster_by_price_proximity(
    price_bar_pairs: list[tuple[float, int]],
    tolerance_pct: float,
) -> list[list[tuple[float, int]]]:
    """
    Group (price, bar_index) pairs into clusters by price proximity.

    ALGORITHM:
        Sort pairs by price (ascending). Walk through sorted pairs.
        Anchor each new cluster on the first (lowest-price) element.
        Extend the cluster while each new price is within tolerance_pct
        of the anchor. Start a new cluster when tolerance is exceeded.

    GUARANTEE:
        All members of a cluster are within tolerance_pct of the cluster
        anchor (the lowest-priced member). Two elements in the same cluster
        may be up to 2 * tolerance_pct apart from each other, but all are
        within tolerance of the common anchor. This is more conservative
        (smaller clusters) than transitive union-find.

    Args:
        price_bar_pairs: List of (price, bar_index) tuples.
        tolerance_pct:   Fractional proximity threshold (e.g. 0.005 = 0.5%).

    Returns:
        list of clusters, each cluster is a list of (price, bar_index) tuples.
    """
    if not price_bar_pairs:
        return []

    sorted_pairs = sorted(price_bar_pairs, key=lambda x: x[0])

    clusters: list[list[tuple[float, int]]] = []
    current_cluster: list[tuple[float, int]] = [sorted_pairs[0]]
    anchor_price: float = sorted_pairs[0][0]

    for price, bar_idx in sorted_pairs[1:]:
        # anchor_price > 0 guaranteed because low prices are > 0 after validation
        if (price - anchor_price) / anchor_price <= tolerance_pct:
            current_cluster.append((price, bar_idx))
        else:
            clusters.append(current_cluster)
            current_cluster = [(price, bar_idx)]
            anchor_price = price

    clusters.append(current_cluster)
    return clusters


# ---------------------------------------------------------------------------
# Variant A: Fixed-Tolerance Price Clustering
# ---------------------------------------------------------------------------

def detect_support_levels_variant_a(
    bars_slice: pd.DataFrame,
    params: DetectorAParams,
) -> list[SupportLevel]:
    """
    Detect support levels using fixed-tolerance price clustering (Variant A).

    ALGORITHM:
        1. Collect all (low, bar_idx) pairs from bars_slice (skip NaN lows).
        2. Sort by low price. Cluster pairs whose lows are within
           touch_tolerance_pct of the cluster anchor (lowest member).
        3. For each cluster, sort touches chronologically and apply debounce
           (min_bars_between_touches).
        4. For each debounced touch at bar j, apply bounce confirmation:
           the highest close in bars [j+1, ..., j+min_bars_between_touches]
           must exceed touch_low + min_bounce_atr_multiplier * ATR(14)[j].
           If bars j+1..j+min_bars are outside bars_slice, discard the touch.
           If ATR at j is NaN, discard the touch.
        5. Discard clusters with fewer than min_touch_count confirmed touches.
        6. Level price = median of confirmed touch lows.

    NO-LOOKAHEAD:
        bars_slice contains bars [start, ..., i-1] only. Bar i is excluded.
        All bar indices in the returned SupportLevel objects are <= i-1.
        ATR is computed only on bars_slice data.

    Args:
        bars_slice: Sub-DataFrame from the full validated 4H OHLCV. Must
                    contain columns ['high', 'low', 'close']. Index is
                    absolute integer bar positions. Ends at bar i-1.
        params:     DetectorAParams from config/params.py.

    Returns:
        list[SupportLevel]: Detected levels (may be empty). Each level has
                            detector_variant='A'.
    """
    required = ['high', 'low', 'close']
    missing = [c for c in required if c not in bars_slice.columns]
    if missing:
        raise DetectorError(
            f"bars_slice is missing required columns: {missing}."
        )

    if len(bars_slice) < params.min_touch_count:
        return []

    # Compute ATR(14) on bars_slice for bounce confirmation.
    # atr_series.loc[j] = ATR at absolute bar j.
    # NaN for the first _BOUNCE_ATR_PERIOD bars of the slice (warmup).
    atr_series: pd.Series = compute_atr(
        bars_slice['high'],
        bars_slice['low'],
        bars_slice['close'],
        _BOUNCE_ATR_PERIOD,
    )

    last_bar_in_slice: int = int(bars_slice.index[-1])

    # Step 1: Collect valid (low, bar_idx) pairs.
    price_bar_pairs: list[tuple[float, int]] = []
    for bar_idx in bars_slice.index:
        low_val = float(bars_slice.loc[bar_idx, 'low'])
        if not np.isnan(low_val) and low_val > 0.0:
            price_bar_pairs.append((low_val, int(bar_idx)))

    if len(price_bar_pairs) < params.min_touch_count:
        return []

    # Step 2: Cluster by price proximity.
    raw_clusters = _cluster_by_price_proximity(
        price_bar_pairs, params.touch_tolerance_pct
    )

    result: list[SupportLevel] = []

    for cluster in raw_clusters:
        # cluster: list of (low, bar_idx)
        low_by_bar: dict[int, float] = {b: p for p, b in cluster}

        # Step 3: Sort by bar index and apply debounce.
        sorted_bars = sorted(low_by_bar.keys())
        debounced_bars = _apply_debounce(sorted_bars, params.min_bars_between_touches)

        # Step 4: Bounce confirmation for each debounced touch.
        confirmed_bars: list[int] = []

        for touch_bar in debounced_bars:
            bounce_end = touch_bar + params.min_bars_between_touches

            # Cannot verify bounce if the required post-touch bars are
            # outside the slice. Discard this touch.
            # LOOKAHEAD NOTE: bounce_end is always <= last_bar_in_slice because
            # we only access bars within bars_slice. If bounce_end > last_bar,
            # those bars don't exist yet (they are bar i or later) → discard.
            if bounce_end > last_bar_in_slice:
                continue

            # ATR at touch bar. NaN during warmup → discard.
            if touch_bar not in atr_series.index:
                continue
            atr_at_touch = float(atr_series.loc[touch_bar])
            if np.isnan(atr_at_touch):
                continue

            touch_low = low_by_bar[touch_bar]

            # Get highest close in bars (touch_bar, bounce_end] within slice.
            bounce_bar_indices = [
                b for b in bars_slice.index
                if touch_bar < b <= bounce_end
            ]
            if not bounce_bar_indices:
                continue

            highest_close = float(
                bars_slice.loc[bounce_bar_indices, 'close'].max(skipna=True)
            )
            if np.isnan(highest_close):
                continue

            required_close = touch_low + params.min_bounce_atr_multiplier * atr_at_touch
            if highest_close >= required_close:
                confirmed_bars.append(touch_bar)

        # Step 5: Minimum touch count check.
        if len(confirmed_bars) < params.min_touch_count:
            continue

        # Step 6: Level price = median of confirmed touch lows.
        confirmed_lows = [low_by_bar[b] for b in confirmed_bars]
        level_price = _median_of_floats(confirmed_lows)

        result.append(SupportLevel(
            level_price=level_price,
            touch_count=len(confirmed_bars),
            first_touch_bar=confirmed_bars[0],
            last_touch_bar=confirmed_bars[-1],
            detector_variant='A',
            touch_bar_indices=confirmed_bars,
        ))

    return result


# ---------------------------------------------------------------------------
# Variant B: Pivot Low Structural Detection
# ---------------------------------------------------------------------------

def detect_support_levels_variant_b(
    bars_slice: pd.DataFrame,
    params: DetectorBParams,
) -> list[SupportLevel]:
    """
    Detect support levels using pivot low structural detection (Variant B).

    ALGORITHM:
        1. Identify pivot lows: bar j is a pivot low if its low equals the
           minimum of the window [j-half_window, ..., j+half_window].
           half_window = pivot_window // 2 = 2 (for pivot_window=5).
        2. LOOKAHEAD ENFORCEMENT: Only bars at position p where
           p + half_window <= len(slice) - 1 are valid pivot centers.
           Equivalently: absolute bar j <= (last bar in slice) - half_window.
           This ensures bars j+1 and j+2 (right-side confirmation bars) are
           within the slice and do not access bar i or later.
        3. Group pivot lows by price proximity (proximity_pct).
        4. Apply debounce (min_bars_between_pivots) within each group.
        5. Discard groups with fewer than min_pivot_count pivots.
        6. Level price = lowest pivot price in the group.

    PIVOT TIE HANDLING:
        If low[j] ties with another bar in the window for the minimum,
        bar j is still counted as a pivot (low[j] == window minimum).
        Ties produce multiple closely-spaced pivots that proximity grouping
        and debounce handle appropriately.

    NO-LOOKAHEAD (STRUCTURALLY ENFORCED):
        Loop range is range(half_window, n - half_window) where n = len(slice).
        This ensures the rightmost pivot center uses position n-half_window-1,
        whose right-side confirmation bar is at position n-1 (last bar in slice).
        Bar at position n would be bar i — never accessed.

    Args:
        bars_slice: Sub-DataFrame from the full validated 4H OHLCV. Must
                    contain column ['low']. Index is absolute integer bar
                    positions. Ends at bar i-1.
        params:     DetectorBParams from config/params.py.

    Returns:
        list[SupportLevel]: Detected levels (may be empty). Each level has
                            detector_variant='B'.
    """
    if 'low' not in bars_slice.columns:
        raise DetectorError("bars_slice is missing required column: 'low'.")

    n = len(bars_slice)
    half_window: int = params.pivot_window // 2  # = 2 for pivot_window=5

    # Need at least pivot_window bars to find any pivot.
    if n < params.pivot_window:
        return []

    slice_index_list: list[int] = [int(b) for b in bars_slice.index.tolist()]

    # Step 1 + 2: Find pivot lows with lookahead boundary enforcement.
    #
    # LOOKAHEAD BOUNDARY DERIVATION:
    #   Loop: range(half_window, n - half_window)
    #   Last valid position p = n - half_window - 1
    #   Absolute bar at p = slice_index_list[n - half_window - 1]
    #   Right-side bars: p+1, p+2 → positions n-half_window, n-1
    #   Absolute bar at n-1 = slice_index_list[n-1] = last bar in slice = i-1
    #   Therefore j+half_window <= i-1, i.e., j <= i-3. ✓ No lookahead.
    pivot_lows: list[tuple[int, float]] = []  # (absolute_bar_idx, low_price)

    for pos in range(half_window, n - half_window):
        center_bar_idx: int = slice_index_list[pos]
        center_low: float = float(bars_slice.loc[center_bar_idx, 'low'])

        if np.isnan(center_low):
            continue

        # Collect window lows. Any NaN in the window invalidates the pivot.
        window_lows: list[float] = []
        window_valid: bool = True
        for offset in range(-half_window, half_window + 1):
            window_bar_idx = slice_index_list[pos + offset]
            low_val = float(bars_slice.loc[window_bar_idx, 'low'])
            if np.isnan(low_val):
                window_valid = False
                break
            window_lows.append(low_val)

        if not window_valid:
            continue

        # Pivot condition: center bar's low is the window minimum (ties allowed).
        if center_low == min(window_lows):
            pivot_lows.append((center_bar_idx, center_low))

    if len(pivot_lows) < params.min_pivot_count:
        return []

    # Step 3: Group pivot lows by price proximity.
    # Reformat for shared clustering helper: (price, bar_idx).
    price_bar_pairs: list[tuple[float, int]] = [
        (low, bar_idx) for bar_idx, low in pivot_lows
    ]
    raw_clusters = _cluster_by_price_proximity(
        price_bar_pairs, params.proximity_pct
    )

    result: list[SupportLevel] = []

    for cluster in raw_clusters:
        # cluster: list of (low, bar_idx)
        bar_to_low: dict[int, float] = {b: p for p, b in cluster}

        # Step 4: Debounce.
        sorted_bars = sorted(bar_to_low.keys())
        debounced_bars = _apply_debounce(sorted_bars, params.min_bars_between_pivots)

        # Step 5: Minimum pivot count check.
        if len(debounced_bars) < params.min_pivot_count:
            continue

        # Step 6: Level price = lowest pivot in group.
        debounced_lows = [bar_to_low[b] for b in debounced_bars]
        level_price = min(debounced_lows)

        result.append(SupportLevel(
            level_price=level_price,
            touch_count=len(debounced_bars),
            first_touch_bar=debounced_bars[0],
            last_touch_bar=debounced_bars[-1],
            detector_variant='B',
            touch_bar_indices=debounced_bars,
        ))

    return result


# ---------------------------------------------------------------------------
# Detector overlap comparison
# ---------------------------------------------------------------------------

def compute_detector_overlap(
    signals_a: list[BreakdownSignal],
    signals_b: list[BreakdownSignal],
) -> dict:
    """
    Compute overlap metrics between two sets of breakdown signals.

    PURPOSE:
        Measures how consistently Variant A and Variant B produce the same
        breakdown signals on the same bars. A high overlap rate indicates
        the strategy result is not strongly dependent on which detector
        is used. A low overlap rate flags detector-dependent results.

    "SAME SIGNAL" DEFINITION:
        Two signals (one from A, one from B) are the same if:
          1. bar_index is identical, AND
          2. |level_a - level_b| / level_a <= OVERLAP_LEVEL_PROXIMITY_PCT (0.5%)

        Matching is one-to-one (each A signal matches at most one B signal
        and vice versa). Greedy: for each A signal in order of bar_index,
        then level_price, find the first unmatched B signal on the same bar
        within 0.5% level proximity.

    INTERPRETATION FLAGS (matching research spec thresholds):
        overlap_rate >= 0.70 → DETECTOR_STABLE
        overlap_rate in [0.50, 0.70) → MODERATELY_DETECTOR_DEPENDENT
        overlap_rate < 0.50 → DETECTOR_DEPENDENT (flag for review)

        profit_factor_diff > 0.30 (computed separately from backtests):
        → DETECTOR_DEPENDENT_RESULT (do not proceed)

    Args:
        signals_a: BreakdownSignal list from Variant A detector run.
        signals_b: BreakdownSignal list from Variant B detector run.

    Returns:
        dict with keys:
            n_a:            Total signals from Variant A.
            n_b:            Total signals from Variant B.
            n_shared:       Signals matched between A and B.
            n_unique_a:     Signals only in A (n_a - n_shared).
            n_unique_b:     Signals only in B (n_b - n_shared).
            overlap_rate:   n_shared / max(n_a, n_b). NaN if both empty.
            overlap_flag:   'DETECTOR_STABLE', 'MODERATELY_DETECTOR_DEPENDENT',
                            or 'DETECTOR_DEPENDENT'.
            max_n:          max(n_a, n_b).
    """
    n_a = len(signals_a)
    n_b = len(signals_b)

    if n_a == 0 and n_b == 0:
        return {
            "n_a": 0, "n_b": 0, "n_shared": 0,
            "n_unique_a": 0, "n_unique_b": 0,
            "overlap_rate": float("nan"),
            "overlap_flag": "DETECTOR_STABLE",
            "max_n": 0,
        }

    # Sort both lists: bar_index ascending, then level_price ascending.
    sorted_a = sorted(signals_a, key=lambda s: (s.bar_index, s.level_price))
    sorted_b = sorted(signals_b, key=lambda s: (s.bar_index, s.level_price))

    # Group B signals by bar_index for O(1) lookup per bar.
    # Value: list of (index_in_sorted_b, level_price), tracking which are matched.
    b_by_bar: dict[int, list[tuple[int, float]]] = defaultdict(list)
    for idx_b, sig_b in enumerate(sorted_b):
        b_by_bar[sig_b.bar_index].append((idx_b, sig_b.level_price))

    matched_b_indices: set[int] = set()
    n_shared: int = 0

    for sig_a in sorted_a:
        if sig_a.bar_index not in b_by_bar:
            continue

        # Check level price proximity against each unmatched B signal on same bar.
        candidates = b_by_bar[sig_a.bar_index]
        for idx_b, level_b in candidates:
            if idx_b in matched_b_indices:
                continue
            # Proximity check using sig_a's level as denominator.
            # Guard against zero level price (should not occur on validated data).
            if sig_a.level_price <= 0.0:
                continue
            proximity = abs(sig_a.level_price - level_b) / sig_a.level_price
            if proximity <= OVERLAP_LEVEL_PROXIMITY_PCT:
                matched_b_indices.add(idx_b)
                n_shared += 1
                break  # Each A signal matches at most one B signal.

    n_unique_a = n_a - n_shared
    n_unique_b = n_b - n_shared
    max_n = max(n_a, n_b)
    overlap_rate = n_shared / max_n if max_n > 0 else float("nan")

    if overlap_rate >= 0.70:
        flag = "DETECTOR_STABLE"
    elif overlap_rate >= 0.50:
        flag = "MODERATELY_DETECTOR_DEPENDENT"
    else:
        flag = "DETECTOR_DEPENDENT"

    return {
        "n_a": n_a,
        "n_b": n_b,
        "n_shared": n_shared,
        "n_unique_a": n_unique_a,
        "n_unique_b": n_unique_b,
        "overlap_rate": overlap_rate,
        "overlap_flag": flag,
        "max_n": max_n,
    }


# ---------------------------------------------------------------------------
# Module-level convention record (for auditability)
# ---------------------------------------------------------------------------

DETECTOR_CONVENTIONS: dict[str, str] = {
    "no_lookahead_rule": (
        "bars_slice passed to both detectors contains bars [start, ..., i-1] only. "
        "Bar i is never accessible. All SupportLevel bar indices are <= i-1."
    ),
    "variant_b_lookahead_boundary": (
        "Valid pivot centers: positions range(half_window, n-half_window) in slice. "
        "Last valid center: position n-3 in slice. "
        "Right-side confirmation bars: positions n-2 and n-1 (absolute bar i-1). "
        "No bar at absolute index i or later is accessed."
    ),
    "variant_a_clustering": (
        "Greedy price-sorted sweep. Anchor = lowest-priced member of cluster. "
        "All members within touch_tolerance_pct of anchor. "
        "Conservative: smaller clusters than transitive union-find."
    ),
    "bounce_atr_period": (
        f"_BOUNCE_ATR_PERIOD = {_BOUNCE_ATR_PERIOD}. Not a tunable parameter. "
        "Consistent with harness-wide ATR(14)."
    ),
    "level_price_variant_a": "Median of confirmed touch lows in the cluster.",
    "level_price_variant_b": "Lowest pivot price in the group (most conservative for shorts).",
    "overlap_same_signal_definition": (
        "Same bar_index AND |level_a - level_b| / level_a <= 0.005. "
        "One-to-one greedy matching ordered by bar_index then level_price."
    ),
}
#```
#
#---
#
#**F. Key Design Decisions and Assumptions**
#
#**Greedy price-sorted sweep over union-find.** The greedy sweep is simpler, fully deterministic in its clustering behavior, and easier to audit: all members of a cluster are guaranteed to be within `touch_tolerance_pct` of the lowest-priced anchor. Union-find can silently create clusters spanning more than `touch_tolerance_pct` through transitive connections. The greedy approach produces smaller, more conservative clusters, which means fewer false levels.
#
#**Bounce confirmation discards touches near the end of the slice.** A touch at bar j where j + `min_bars_between_touches` > `last_bar_in_slice` is discarded. This is correct behavior: we cannot verify that price bounced if the post-touch bars are in the future (bar i or later). This means very recent touches in the 60-bar window are systematically excluded from Variant A levels — which is conservative and appropriate.
#
#**Both detectors receive a slice, not the full DataFrame.** The engine controls the exact slice passed to the detector, enforcing the `[i-lookback, i-1]` boundary. The detector never knows what `i` is — it only sees the slice it receives. This structural separation prevents any accidental lookahead at the detector level.
#
#**`BreakdownSignal` is frozen.** Overlap comparison only needs identity, not mutability. A frozen dataclass is also hashable, enabling set-based deduplication if needed in future diagnostic code.
#
#**ATR imported from `indicators.volatility`.** The only external harness import. The alternative — reimplementing ATR inline — would create a divergent copy that could behave differently from the canonical version, making debugging harder. One implementation, used everywhere.
#
#---
#
#**G. Verification Checklist Before Proceeding to Step 10**
#```
#IMPORT
#□ python -c "from detectors.support import (detect_support_levels_variant_a,
#             detect_support_levels_variant_b, compute_detector_overlap,
#             SupportLevel, BreakdownSignal)" — no errors.
#□ Only these harness module imports exist:
#    from config.params import DetectorAParams, DetectorBParams
#    from indicators.volatility import compute_atr
#  grep for other harness imports → zero matches.
#
#VARIANT B — LOOKAHEAD BOUNDARY (CRITICAL TEST: TEST-S2-01)
#□ Build a 10-bar slice (absolute indices [0..9]).
#  With pivot_window=5, half_window=2:
#  Valid pivot center positions: range(2, 8) = [2,3,4,5,6,7]
#  Last valid center position: 7 → absolute bar 7.
#  Right-side confirmation: bars 8 and 9 (i-1=9) ✓.
#  Bar 10 (= bar i) is NEVER accessed.
#□ Verify programmatically: no bar with index >= len(bars_slice) is accessed
#  when iterating pivot centers.
#□ A pivot at position 8 (from a 10-bar slice) is NOT returned.
#  slice_index_list[8] would have right side needing slice_index_list[10]
#  which doesn't exist. range(2, 10-2)=range(2,8) excludes position 8. ✓
#
#VARIANT A — DEBOUNCE
#□ Cluster with touch bars [100, 101, 103, 110]:
#  min_bars_between_touches=3:
#  kept=[100] → 101: 101-100=1 < 3, skip → 103: 103-100=3 >= 3, keep
#  → 110: 110-103=7 >= 3, keep → kept=[100,103,110] (3 touches)
#
#VARIANT A — BOUNCE CONFIRMATION DISCARDS NEAR-END TOUCH
#□ Touch at bar 58 in a 60-bar slice (bars 0..59):
#  bounce_end = 58 + 3 = 61 > 59 (last bar) → discarded.
#□ Touch at bar 56 in a 60-bar slice:
#  bounce_end = 56 + 3 = 59 = last bar → NOT discarded (bounce window available).
#
#VARIANT A — ATR NaN TOUCH DISCARDED
#□ Touch at bar 2 in a 15-bar slice with ATR period 14:
#  ATR at bar 2 is NaN (warmup) → touch discarded.
#
#VARIANT A — BOUNCE CONFIRMATION LOGIC
#□ touch_low = 100.0, atr = 2.0, min_bounce_atr_multiplier = 1.0:
#  required_close = 100.0 + 1.0 * 2.0 = 102.0.
#  Highest close in bounce window = 102.5 >= 102.0 → confirmed.
#  Highest close in bounce window = 101.9 < 102.0 → discarded.
#
#VARIANT A — LEVEL PRICE IS MEDIAN OF TOUCH LOWS
#□ Confirmed touch lows = [99.5, 100.0, 100.2]:
#  median = 100.0.
#  result.level_price == 100.0
#
#VARIANT B — PIVOT DETECTION CORRECTNESS
#□ lows = [102, 104, 98, 104, 103] (bars 0..4):
#  Window for bar 2: [102, 104, 98, 104, 103]. min=98 at bar 2. ✓ pivot at bar 2.
#□ Flat lows = [100, 100, 100, 100, 100]:
#  All bars tie for minimum. Bars 2 (only valid center in range(2,3)) is a pivot.
#
#VARIANT B — LEVEL PRICE IS LOWEST PIVOT IN GROUP
#□ Pivots in a group: [100.0, 99.5, 100.2]:
#  level_price = 99.5 (minimum).
#
#VARIANT B — MINIMUM SLICE SIZE
#□ bars_slice with fewer than pivot_window (5) bars → returns [].
#
#VARIANT A — MINIMUM SLICE SIZE
#□ bars_slice with fewer than min_touch_count (3) bars → returns [].
#
#DETECTOR INDEPENDENCE
#□ detect_support_levels_variant_a and detect_support_levels_variant_b
#  do not share any mutable state. Calling one does not affect the other.
#
#PURE FUNCTION
#□ Call detect_support_levels_variant_a twice with identical input → identical output.
#□ Call detect_support_levels_variant_b twice with identical input → identical output.
#□ Input bars_slice is not mutated by either detector.
#
#compute_detector_overlap — BASIC CORRECTNESS
#□ signals_a = [BreakdownSignal(bar_index=100, level_price=40000.0, detector_variant='A')]
#  signals_b = [BreakdownSignal(bar_index=100, level_price=40150.0, detector_variant='B')]
#  proximity = |40000 - 40150| / 40000 = 0.00375 <= 0.005 → match.
#  n_shared=1, n_unique_a=0, n_unique_b=0, overlap_rate=1.0.
#
#□ signals_a = [BreakdownSignal(100, 40000.0, 'A')]
#  signals_b = [BreakdownSignal(100, 40300.0, 'B')]
#  proximity = 300/40000 = 0.0075 > 0.005 → no match.
#  n_shared=0, overlap_rate=0.0, flag='DETECTOR_DEPENDENT'.
#
#□ Different bar_index: signals on bar 100 (A) and bar 101 (B) → n_shared=0.
#
#compute_detector_overlap — ONE-TO-ONE MATCHING
#□ signals_a = [BreakdownSignal(100, 40000.0, 'A'), BreakdownSignal(100, 40000.0, 'A')]
#  signals_b = [BreakdownSignal(100, 40000.0, 'B')]
#  Only one B signal exists → n_shared=1 (not 2).
#
#compute_detector_overlap — BOTH EMPTY
#□ compute_detector_overlap([], []) →
#  n_shared=0, overlap_rate=NaN, flag='DETECTOR_STABLE'.
#
#compute_detector_overlap — OVERLAP FLAG THRESHOLDS
#□ overlap_rate=0.75 → flag='DETECTOR_STABLE'
#□ overlap_rate=0.60 → flag='MODERATELY_DETECTOR_DEPENDENT'
#□ overlap_rate=0.40 → flag='DETECTOR_DEPENDENT'
#
#SupportLevel DATACLASS
#□ touch_bar_indices defaults to empty list (not shared mutable default).
#  a = SupportLevel(100.0, 3, 10, 50, 'A')
#  b = SupportLevel(100.0, 3, 10, 50, 'A')
#  a.touch_bar_indices.append(99)
#  b.touch_bar_indices == []  (not affected by mutation of a)
#
#OVERLAP_LEVEL_PROXIMITY_PCT
#□ OVERLAP_LEVEL_PROXIMITY_PCT == 0.005 (module-level constant, not a parameter).