"""Property 7: Small credits go whole to the top account.

For any balance below 200.00 and any ranking with at least one account, the plan
is a transfer of the whole credit to the highest-ranked account, with no portions.
The highest-ranked account has the largest Usage_Cost; ties go to the lowest
account ID. The owner and accounts with no cost are not ranked.

**Validates: Requirements 4.3, 4.11**
"""
from decimal import Decimal

from hypothesis import assume, given, settings
from hypothesis import strategies as st

from allocation import compute_allocation
from tests.strategies import (
    AllocationInput,
    _usage,
    account_ids,
    balances,
    deltas,
    max_accounts_values,
)

# Whole-cent part from 0.01 to 199.99, plus an optional sub-cent residue.
small_balances = balances(min_cents=1, max_cents=19_999)


@st.composite
def small_credit_inputs(draw) -> AllocationInput:
    owner = draw(account_ids)
    usage = draw(_usage(owner))
    return AllocationInput(
        balance=draw(small_balances),
        owner_id=owner,
        usage=usage,
        usage_delta=draw(deltas),
        max_accounts=draw(max_accounts_values),
    )


def _top_account(inp: AllocationInput):
    ranked = [(a, c) for a, c in inp.usage.items() if c > 0 and a != inp.owner_id]
    if not ranked:
        return None
    ranked.sort(key=lambda item: (-item[1], item[0]))
    return ranked[0][0]


@settings(max_examples=300, deadline=None)
@given(small_credit_inputs())
def test_small_credit_transfers_whole_to_top_account(inp):
    assert inp.balance < Decimal("200.00")
    top = _top_account(inp)
    assume(top is not None)

    plan = compute_allocation(**inp.kwargs())

    assert plan.kind == "transfer", plan
    assert plan.transfer_to == top
    assert plan.portions == ()
