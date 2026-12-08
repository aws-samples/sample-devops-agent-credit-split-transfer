"""Property 2: Portion size and count limits.

For any valid input whose plan is a split, every portion is at least 100.00
and there are at most 99 portions.

**Validates: Requirements 4.16**
"""
from decimal import Decimal

from hypothesis import given, settings

from allocation import MIN_PORTION, PORTION_LIMIT, compute_allocation
from tests.strategies import allocation_inputs, shortage_inputs


def _check_limits(inp) -> None:
    plan = compute_allocation(**inp.kwargs())
    if plan.kind != "split":
        return
    assert len(plan.portions) <= PORTION_LIMIT
    assert len(plan.portions) <= inp.max_accounts + 1  # accounts plus the owner Remainder
    for portion in plan.portions:
        assert portion.amount >= MIN_PORTION, portion


@settings(max_examples=200, deadline=None)
@given(allocation_inputs())
def test_portions_within_limits(inp):
    _check_limits(inp)


@settings(max_examples=200, deadline=None)
@given(shortage_inputs())
def test_portions_within_limits_shortage(inp):
    _check_limits(inp)
