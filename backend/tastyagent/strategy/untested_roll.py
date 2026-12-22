"""Is rolling the untested side of a tested position worth an order?

While one short leg is being tested, the other has decayed and is rolled toward the money to
collect more credit. Its replacement is picked among strikes closer to the money than the one
held, so there is nearly always a candidate: without a check the leg is walked one strike closer
on every cycle for as long as the other side stays tested. A roll is worthwhile only when it
brings the leg's delta meaningfully closer to the target, which holds for a decayed leg and not
for one that is already there.
"""

from __future__ import annotations

from math import isfinite

# Thresholds are set in hundredths of a delta; binary float noise must not decide the outcome.
_TOLERANCE = 1e-9


def delta_gain(
    held_delta: float | None, replacement_delta: float | None, target_delta: float
) -> float | None:
    """How much closer to ``target_delta`` the replacement strike is than the held one.

    Negative when the replacement is a worse match. None when either delta is unknown.
    """
    if not _usable(held_delta) or not _usable(replacement_delta):
        return None
    return abs(abs(held_delta) - target_delta) - abs(
        abs(replacement_delta) - target_delta
    )


def is_worthwhile(
    held_delta: float | None,
    replacement_delta: float | None,
    *,
    target_delta: float,
    min_gain: float,
) -> bool:
    """Whether the roll improves the match to ``target_delta`` by at least ``min_gain``.

    An unknown delta counts as not worthwhile: the roll cannot be shown to help.
    """
    gain = delta_gain(held_delta, replacement_delta, target_delta)
    return gain is not None and gain >= min_gain - _TOLERANCE


def _usable(delta: float | None) -> bool:
    return delta is not None and isfinite(delta)
