"""Hypothesis generators for the compute_allocation property tests (Requirement 12.2).

This module does not import allocation.py, so it stays independent of that module.
Use ``AllocationInput.kwargs()`` to call ``compute_allocation``:

    plan = compute_allocation(**inp.kwargs())
"""
from decimal import Decimal, ROUND_DOWN
from typing import NamedTuple

from hypothesis import strategies as st

PORTION_LIMIT = 99
MIN_PORTION = Decimal("100.00")

MAX_BALANCE_CENTS = 100_000_000          # 1,000,000.00
MAX_COST_CENTS = 10_000_000              # 100,000.00
MAX_ACCOUNTS_IN_USAGE = 150


class AllocationInput(NamedTuple):
    balance: Decimal
    owner_id: str
    usage: dict
    usage_delta: Decimal
    max_accounts: int

    def kwargs(self) -> dict:
        return {
            "balance": self.balance,
            "owner_id": self.owner_id,
            "usage": self.usage,
            "usage_delta": self.usage_delta,
            "portion_limit": PORTION_LIMIT,
            "max_accounts": self.max_accounts,
            "min_portion": MIN_PORTION,
        }


def _cents(cents: int) -> Decimal:
    return Decimal(cents).scaleb(-2)


def projected(cost: Decimal, delta: Decimal) -> Decimal:
    """Projected_Usage: cost * (100 + delta) / 100, rounded down to 2 decimals."""
    return (cost * (Decimal(100) + delta) / Decimal(100)).quantize(
        Decimal("0.01"), rounding=ROUND_DOWN
    )


account_ids = st.text(alphabet="0123456789", min_size=12, max_size=12)

# Whole cents plus an optional sub-cent residue: 0 to 6 decimals in total.
_residue_micros = st.one_of(st.just(0), st.integers(min_value=0, max_value=9999))


@st.composite
def balances(draw, min_cents: int = 1, max_cents: int = MAX_BALANCE_CENTS) -> Decimal:
    """Balance from 0.01 to 1,000,000.00 with 0 to 6 decimals."""
    cents = draw(st.integers(min_value=min_cents, max_value=max_cents))
    micros = draw(_residue_micros)
    if cents >= MAX_BALANCE_CENTS:
        micros = 0  # stay within 1,000,000.00
    return _cents(cents) + Decimal(micros).scaleb(-6)


costs = st.integers(min_value=0, max_value=MAX_COST_CENTS).map(_cents)

# 0 to 100, whole numbers or with up to 2 decimals.
deltas = st.one_of(
    st.integers(min_value=0, max_value=100).map(Decimal),
    st.integers(min_value=0, max_value=10_000).map(lambda n: _cents(n)),
)

max_accounts_values = st.integers(min_value=1, max_value=99)


@st.composite
def _usage(draw, owner: str, cost_strategy=costs, max_size: int = MAX_ACCOUNTS_IN_USAGE) -> dict:
    """0 to 150 accounts; the owner appears in the usage map some of the time."""
    ids = draw(st.lists(account_ids, max_size=max_size, unique=True))
    ids = [a for a in ids if a != owner]
    if draw(st.booleans()) and len(ids) < max_size:
        ids.insert(draw(st.integers(min_value=0, max_value=len(ids))), owner)
    return {a: draw(cost_strategy) for a in ids}


@st.composite
def allocation_inputs(draw) -> AllocationInput:
    """Any valid input for compute_allocation."""
    owner = draw(account_ids)
    return AllocationInput(
        balance=draw(balances()),
        owner_id=owner,
        usage=draw(_usage(owner)),
        usage_delta=draw(deltas),
        max_accounts=draw(max_accounts_values),
    )


@st.composite
def shortage_inputs(draw) -> AllocationInput:
    """Valid input where balance < sum of Projected_Usage of all ranked accounts.

    Ranked accounts are those with cost > 0 that are not the owner. The balance is
    a whole-cent amount plus an optional sub-cent residue, kept below that sum.
    """
    owner = draw(account_ids)
    delta = draw(deltas)
    # Costs of at least 1.00 so the projected sum is large enough to sit above 0.01.
    ranked_costs = st.integers(min_value=100, max_value=MAX_COST_CENTS).map(_cents)
    usage = draw(_usage(owner, cost_strategy=st.one_of(ranked_costs, st.just(Decimal("0.00")))))
    ranked = {a: c for a, c in usage.items() if a != owner and c > 0}
    if not ranked:
        a = draw(account_ids.filter(lambda x: x != owner))
        usage[a] = draw(ranked_costs)
        ranked[a] = usage[a]

    total_cents = int(sum(projected(c, delta) for c in ranked.values()) * 100)
    # total_cents >= 100 here, so a balance of at least 0.01 below the total exists.
    max_cents = min(total_cents - 1, MAX_BALANCE_CENTS)
    cents = draw(st.integers(min_value=1, max_value=max_cents))
    micros = draw(_residue_micros)
    if cents >= MAX_BALANCE_CENTS:
        micros = 0
    balance = _cents(cents) + Decimal(micros).scaleb(-6)
    # Keep the whole balance (with residue) strictly below the projected sum.
    if balance >= _cents(total_cents):
        balance = _cents(cents)
    return AllocationInput(
        balance=balance,
        owner_id=owner,
        usage=usage,
        usage_delta=delta,
        max_accounts=draw(max_accounts_values),
    )
