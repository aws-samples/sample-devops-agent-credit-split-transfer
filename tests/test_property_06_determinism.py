"""Property 6: Allocation is deterministic.

**Validates: Requirements 4.20**

Calling compute_allocation twice with the same inputs gives identical plans,
including the order of the portions.
"""

from hypothesis import given, settings

from allocation import compute_allocation
from tests.strategies import allocation_inputs, shortage_inputs


def _check_deterministic(inp):
    # Pass independent copies so the second call cannot share state with the first.
    first = compute_allocation(**{**inp.kwargs(), "usage": dict(inp.usage)})
    second = compute_allocation(**{**inp.kwargs(), "usage": dict(inp.usage)})

    assert first == second
    assert [(p.account_id, p.amount, p.is_remainder) for p in first.portions] == [
        (p.account_id, p.amount, p.is_remainder) for p in second.portions
    ]


@settings(max_examples=200, deadline=None)
@given(inp=allocation_inputs())
def test_allocation_is_deterministic(inp):
    _check_deterministic(inp)


@settings(max_examples=200, deadline=None)
@given(inp=shortage_inputs())
def test_allocation_is_deterministic_in_shortage(inp):
    _check_deterministic(inp)
