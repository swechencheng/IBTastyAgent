"""An untested-side roll must bring the short leg meaningfully closer to its target delta."""

import math

import pytest

from tastyagent.config import StrategyParams
from tastyagent.strategy.untested_roll import delta_gain, is_worthwhile

TARGET = 0.18
MIN_GAIN = 0.05


def test_gain_is_how_much_closer_to_target_the_replacement_is():
    assert delta_gain(0.08, 0.17, TARGET) == pytest.approx(0.09)


def test_gain_is_negative_when_the_replacement_is_a_worse_match():
    assert delta_gain(0.17, 0.22, TARGET) == pytest.approx(-0.03)


def test_gain_compares_puts_by_absolute_delta():
    assert delta_gain(-0.08, -0.17, TARGET) == pytest.approx(0.09)


@pytest.mark.parametrize(
    ("held", "replacement"),
    [(None, 0.17), (0.08, None), (math.nan, 0.17), (0.08, math.nan), (math.inf, 0.17)],
)
def test_gain_is_unknown_without_two_usable_deltas(held, replacement):
    assert delta_gain(held, replacement, TARGET) is None


def test_decayed_leg_moving_to_target_is_worth_rolling():
    assert is_worthwhile(0.08, 0.17, target_delta=TARGET, min_gain=MIN_GAIN)


def test_leg_already_at_target_is_not_worth_rolling():
    # Rolled to target last cycle: the next strike in is a worse match.
    assert not is_worthwhile(0.17, 0.22, target_delta=TARGET, min_gain=MIN_GAIN)


def test_small_improvement_is_not_worth_rolling():
    assert not is_worthwhile(0.14, 0.17, target_delta=TARGET, min_gain=MIN_GAIN)


def test_overshooting_target_by_more_than_the_shortfall_is_not_worth_rolling():
    # Coarse strikes: the only closer strike lands further from target than the held one.
    assert not is_worthwhile(0.12, 0.26, target_delta=TARGET, min_gain=MIN_GAIN)


def test_improvement_equal_to_the_minimum_is_worth_rolling():
    # 0.06 - 0.01 is 0.0499999... in binary floating point.
    assert is_worthwhile(0.10, 0.15, target_delta=0.16, min_gain=0.05)


def test_unknown_delta_is_not_worth_rolling():
    assert not is_worthwhile(None, 0.17, target_delta=TARGET, min_gain=MIN_GAIN)


def test_minimum_gain_defaults_to_three_delta_points():
    assert StrategyParams().untested_roll_min_delta_gain == 0.03


@pytest.mark.parametrize("invalid", [0.0, -0.01, math.nan, math.inf])
def test_minimum_gain_must_be_finite_and_positive(invalid):
    with pytest.raises(ValueError, match="untested_roll_min_delta_gain"):
        StrategyParams(untested_roll_min_delta_gain=invalid)


@pytest.mark.parametrize("unreachable", [0.18, 0.2, 5])
def test_minimum_gain_must_stay_below_the_target_delta(unreachable):
    # No roll can gain more than the target itself, so such a setting would switch the
    # defence off without saying so (5 is someone thinking in delta points).
    with pytest.raises(ValueError, match="untested_roll_min_delta_gain"):
        StrategyParams(
            target_short_delta=0.18, untested_roll_min_delta_gain=unreachable
        )
