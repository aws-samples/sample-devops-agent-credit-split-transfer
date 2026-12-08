"""Property 5: Surplus portions stay within the larger of Projected_Usage and 100.00.

For any valid input in the surplus case, every Linked_Account portion is at most
the larger of its Projected_Usage and 100.00, except for the amount recorded as
added by criteria 7 and 8 (fold-in) and the sub-cent residue added under
criterion 10 (less than 0.01). Every portion above its Projected_Usage appears
in the above-projected list.

The surplus case is identified from the plan itself: the whole-cent balance is
at least the sum of Projected_Usage of the accounts that received a portion.
(In the shortage case the balance is below that sum.)

**Validates: Requirements 4.5, 4.8, 4.10, 4.14, 4.19**
"""
from decimal import ROUND_DOWN, Decimal

from hypothesis import given, settings

from allocation import MIN_PORTION, compute_allocation
from tests.strategies import allocation_inputs, projected

CENT = Decimal("0.01")


def _check_surplus(inp) -> None:
    plan = compute_allocation(**inp.kwargs())
    if plan.kind != "split":
        return

    whole_cents = inp.balance.quantize(CENT, rounding=ROUND_DOWN)
    residue = inp.balance - whole_cents

    account_portions = [p for p in plan.portions if not p.is_remainder]
    proj = {
        p.account_id: projected(inp.usage[p.account_id], inp.usage_delta)
        for p in account_portions
    }
    if whole_cents < sum(proj.values(), Decimal("0")):
        return  # shortage case, covered by Property 4

    has_owner_portion = any(p.is_remainder for p in plan.portions)
    top_id = account_portions[0].account_id
    above = {a.account_id: a for a in plan.above_projected}

    for p in account_portions:
        fold_in = above[p.account_id].fold_in if p.account_id in above else Decimal("0")
        # The sub-cent residue goes to the top portion unless the owner portion takes it.
        extra_residue = residue if (p.account_id == top_id and not has_owner_portion) else Decimal("0")
        cap = max(proj[p.account_id], MIN_PORTION)
        assert p.amount - fold_in - extra_residue <= cap, (p, proj[p.account_id], fold_in, residue)

        if p.amount > proj[p.account_id]:
            assert p.account_id in above, p
            entry = above[p.account_id]
            assert entry.portion == p.amount
            assert entry.projected_usage == proj[p.account_id]
            assert entry.amount_above == p.amount - proj[p.account_id]


@settings(max_examples=300, deadline=None)
@given(allocation_inputs())
def test_surplus_portions_within_larger_of_projected_and_minimum(inp):
    _check_surplus(inp)
