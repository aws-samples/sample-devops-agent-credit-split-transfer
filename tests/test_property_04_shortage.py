"""Property 4: Shortage portions stay within Projected_Usage.

**Validates: Requirements 4.6, 4.7, 4.10, 4.18**

For any valid input in the shortage case, every Linked_Account portion is at most
its Projected_Usage, except for cents added by the criterion 7 fallback and the
sub-cent residue added under criterion 10 (less than 0.01).

The shortage case is decided on the accounts that remain selected in the plan: the
plan is in the shortage case when the whole-cent balance is below the sum of their
Projected_Usage (the surplus case always has balance >= that sum).
"""

from decimal import Decimal, ROUND_DOWN

from hypothesis import given, settings

from allocation import compute_allocation
from tests.strategies import projected, shortage_inputs

_CENT = Decimal("0.01")


def _floor_cents(amount: Decimal) -> Decimal:
    return amount.quantize(_CENT, rounding=ROUND_DOWN)


@settings(max_examples=3000, deadline=None)
@given(inp=shortage_inputs())
def test_shortage_portions_within_projected_usage(inp):
    plan = compute_allocation(**inp.kwargs())
    if plan.kind != "split":
        return  # whole-credit transfers and "none" have no portions to bound

    linked = [p for p in plan.portions if not p.is_remainder]
    whole_balance = _floor_cents(inp.balance)
    residue = inp.balance - whole_balance
    proj = {p.account_id: projected(inp.usage[p.account_id], inp.usage_delta) for p in linked}

    if whole_balance >= sum(proj.values()):
        return  # surplus case (cap, funding or criterion 6(c)); covered by Property 5

    # Shortage case: no Remainder portion is kept by the owner (criterion 6).
    assert not any(p.is_remainder for p in plan.portions)

    for i, portion in enumerate(linked):
        # The sub-cent residue (< 0.01) goes to the top-ranked portion only (criterion 10).
        residue_part = residue if i == 0 else Decimal(0)
        assert residue_part < _CENT
        assert portion.amount - residue_part <= proj[portion.account_id], (
            portion,
            proj[portion.account_id],
        )

    # Portions add up to the balance exactly.
    assert sum(p.amount for p in plan.portions) == inp.balance
