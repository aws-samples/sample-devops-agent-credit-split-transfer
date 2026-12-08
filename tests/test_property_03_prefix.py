"""Property 3: Selected accounts are a prefix of the ranking.

**Validates: Requirements 4.1, 4.13, 4.17**

The Linked_Accounts in the plan (a split's non-Remainder portions, or the transfer
destination) are a prefix of the ranking (descending Usage_Cost, ties by ascending
account ID; owner and zero-cost accounts excluded). The owner is never selected, and
every ranked account is either in the plan or in the skipped list with exactly one of
the three allowed reasons.
"""

from hypothesis import given, settings

from allocation import compute_allocation
from tests.strategies import allocation_inputs

ALLOWED_REASONS = {
    "account cap",
    "insufficient balance for the minimum portion",
    "share below minimum portion",
}


def _ranking(inp):
    ranked = [(a, c) for a, c in inp.usage.items() if c > 0 and a != inp.owner_id]
    ranked.sort(key=lambda item: (-item[1], item[0]))
    return [a for a, _ in ranked]


def _selected(plan):
    if plan.kind == "split":
        return [p.account_id for p in plan.portions if not p.is_remainder]
    if plan.kind == "transfer":
        return [plan.transfer_to]
    return []


@settings(max_examples=300, deadline=None)
@given(inp=allocation_inputs())
def test_selected_accounts_are_prefix_of_ranking(inp):
    plan = compute_allocation(**inp.kwargs())
    ranking = _ranking(inp)
    selected = _selected(plan)

    # Prefix of the ranking, in ranking order.
    assert selected == ranking[: len(selected)]

    # The owner is never selected, and no account appears twice.
    assert inp.owner_id not in selected
    assert len(set(selected)) == len(selected)

    if not ranking:
        assert plan.kind == "none"
        assert selected == []
        assert plan.skipped == ()
        return

    assert plan.kind in ("split", "transfer")
    assert len(selected) >= 1

    # Every ranked account is in the plan or skipped exactly once, with an allowed reason.
    skipped_ids = [s.account_id for s in plan.skipped]
    assert len(set(skipped_ids)) == len(skipped_ids)
    assert set(selected).isdisjoint(skipped_ids)
    assert set(selected) | set(skipped_ids) == set(ranking)
    assert len(selected) + len(skipped_ids) == len(ranking)
    for s in plan.skipped:
        assert s.reason in ALLOWED_REASONS
        assert s.usage_cost == inp.usage[s.account_id]
