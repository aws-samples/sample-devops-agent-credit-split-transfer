"""Property 11: Projected_Usage is the rounded-down growth.

**Validates: Requirements 3.5**

projected_usage(cost, delta) equals floor to 2 decimals of cost * (1 + delta/100).
"""

from decimal import Decimal
from fractions import Fraction
import math

from hypothesis import given, settings, strategies as st

from allocation import projected_usage

# Local strategies (independent of tests/strategies.py).
costs = st.integers(min_value=0, max_value=10**13).map(lambda c: Decimal(c) / 100)
deltas = st.one_of(
    st.integers(min_value=0, max_value=10000).map(lambda d: Decimal(d) / 100),
    st.sampled_from([Decimal("0"), Decimal("10"), Decimal("100")]),
)


def _expected(cost: Decimal, delta: Decimal) -> Decimal:
    exact = Fraction(cost) * (1 + Fraction(delta) / 100)
    cents = math.floor(exact * 100)
    return Decimal(cents) / 100


@settings(max_examples=200)
@given(cost=costs, delta=deltas)
def test_projected_usage_is_floor_of_growth(cost, delta):
    result = projected_usage(cost, delta)
    assert result == _expected(cost, delta)
    assert result.as_tuple().exponent == -2


@settings(max_examples=200)
@given(cost=costs, delta=deltas)
def test_projected_usage_not_below_cost_and_within_one_cent(cost, delta):
    result = projected_usage(cost, delta)
    exact = Fraction(cost) * (1 + Fraction(delta) / 100)
    assert result >= cost
    assert Fraction(result) <= exact < Fraction(result) + Fraction(1, 100)


def test_projected_usage_examples():
    assert projected_usage(Decimal("100.00"), Decimal("10")) == Decimal("110.00")
    assert projected_usage(Decimal("0.00"), Decimal("10")) == Decimal("0.00")
    assert projected_usage(Decimal("123.45"), Decimal("0")) == Decimal("123.45")
    # 33.33 * 1.1 = 36.663 -> rounds down, not to nearest
    assert projected_usage(Decimal("33.33"), Decimal("10")) == Decimal("36.66")
    assert projected_usage(Decimal("19.99"), Decimal("100")) == Decimal("39.98")
