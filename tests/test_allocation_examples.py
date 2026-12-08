"""Example-based unit tests for compute_allocation.

Requirements 4.2, 4.3, 4.8, 4.10, 4.11, 4.12, 12.3.
"""

from decimal import Decimal

import pytest

from allocation import (
    MIN_PORTION,
    PORTION_LIMIT,
    InvalidBalanceError,
    compute_allocation,
)

OWNER = "000000000000"


def D(value: str) -> Decimal:
    return Decimal(value)


def plan_for(balance, usage, delta="0", max_accounts=99):
    return compute_allocation(
        balance=D(balance),
        owner_id=OWNER,
        usage={k: D(v) for k, v in usage.items()},
        usage_delta=D(delta),
        portion_limit=PORTION_LIMIT,
        max_accounts=max_accounts,
        min_portion=MIN_PORTION,
    )


def amounts(plan):
    return [(p.account_id, p.amount, p.is_remainder) for p in plan.portions]


def test_worked_example():
    plan = plan_for(
        "1000.00",
        {"111111111111": "2000.00", "222222222222": "500.00", "333333333333": "20.00"},
    )
    assert plan.kind == "split"
    assert amounts(plan) == [
        ("111111111111", D("800.00"), False),
        ("222222222222", D("200.00"), False),
    ]
    assert plan.remainder_kept == D("0.00")
    assert [(s.account_id, s.reason) for s in plan.skipped] == [
        ("333333333333", "share below minimum portion")
    ]
    assert sum(p.amount for p in plan.portions) == D("1000.00")


def test_credit_below_200_transfers_whole_credit_to_top_account():
    plan = plan_for("199.99", {"111111111111": "50.00", "222222222222": "900.00"})
    assert plan.kind == "transfer"
    assert plan.transfer_to == "222222222222"
    assert plan.portions == ()
    assert plan.reason == "balance below twice the minimum portion"


def test_two_portion_split_with_remainder():
    plan = plan_for("1000.00", {"111111111111": "300.00"})
    assert plan.kind == "split"
    assert amounts(plan) == [
        ("111111111111", D("300.00"), False),
        (OWNER, D("700.00"), True),
    ]
    assert plan.remainder_kept == D("700.00")


def test_99_accounts_with_remainder_at_least_100_is_folded_in():
    usage = {f"{i:012d}": "100.00" for i in range(1, 100)}
    assert len(usage) == 99
    plan = plan_for("10050.00", usage)
    assert plan.kind == "split"
    assert len(plan.portions) == 99
    assert not any(p.is_remainder for p in plan.portions)
    assert plan.remainder_kept == D("0.00")
    assert sum(p.amount for p in plan.portions) == D("10050.00")
    # Remainder 150.00 goes to the top-ranked account (fallback), the rest keep 100.00.
    top = plan.portions[0]
    assert top.account_id == "000000000001"
    assert top.amount == D("250.00")
    assert all(p.amount == D("100.00") for p in plan.portions[1:])
    assert len(plan.above_projected) == 1
    assert plan.above_projected[0].account_id == top.account_id
    assert plan.above_projected[0].fold_in == D("150.00")


def test_no_ranked_account():
    for usage in ({}, {OWNER: "500.00"}, {"111111111111": "0.00"}):
        plan = plan_for("1000.00", usage)
        assert plan.kind == "none"
        assert plan.reason == "no ranked account"
        assert plan.portions == ()


def test_residue_goes_to_remainder_portion():
    plan = plan_for("1000.123456", {"111111111111": "300.00"})
    assert plan.kind == "split"
    assert amounts(plan) == [
        ("111111111111", D("300.00"), False),
        (OWNER, D("700.123456"), True),
    ]
    assert sum(p.amount for p in plan.portions) == D("1000.123456")


def test_residue_goes_to_top_ranked_portion_when_no_remainder():
    plan = plan_for("1000.123456", {"111111111111": "800.00", "222222222222": "200.12"})
    assert plan.kind == "split"
    assert amounts(plan) == [
        ("111111111111", D("800.003456"), False),
        ("222222222222", D("200.12"), False),
    ]
    assert sum(p.amount for p in plan.portions) == D("1000.123456")


def test_seven_decimal_balance_raises_invalid_balance_error():
    with pytest.raises(InvalidBalanceError):
        plan_for("1000.1234567", {"111111111111": "300.00"})
    assert issubclass(InvalidBalanceError, ValueError)
