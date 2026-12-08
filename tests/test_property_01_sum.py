"""Property 1: Split portions add up exactly.

**Validates: Requirements 4.10, 4.15**

For any valid input whose plan is a split, the portion amounts add up to the
Available_Balance exactly. The sub-cent residue goes to the Remainder portion if
there is one, otherwise to the top-ranked portion; no other portion has more than
2 decimals, and every portion has at most 6.
"""

from decimal import ROUND_DOWN, Decimal

from hypothesis import given, settings

from allocation import compute_allocation
from tests.strategies import allocation_inputs, shortage_inputs


def _places(amount: Decimal) -> int:
    return max(0, -amount.as_tuple().exponent)


def _check_split(inp, plan):
    if plan.kind != "split":
        return
    balance = inp.balance
    portions = plan.portions

    assert sum(p.amount for p in portions) == balance

    residue = balance - balance.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    remainder_portions = [p for p in portions if p.is_remainder]
    assert len(remainder_portions) <= 1
    receiver = remainder_portions[0] if remainder_portions else portions[0]

    for p in portions:
        assert p.amount > 0
        assert _places(p.amount) <= 6
        if p is not receiver or residue == 0:
            assert _places(p.amount) <= 2
    if residue > 0:
        assert receiver.amount - receiver.amount.quantize(
            Decimal("0.01"), rounding=ROUND_DOWN
        ) == residue


@settings(max_examples=200, deadline=None)
@given(inp=allocation_inputs())
def test_split_portions_sum_to_balance(inp):
    _check_split(inp, compute_allocation(**inp.kwargs()))


@settings(max_examples=200, deadline=None)
@given(inp=shortage_inputs())
def test_split_portions_sum_to_balance_in_shortage(inp):
    _check_split(inp, compute_allocation(**inp.kwargs()))
