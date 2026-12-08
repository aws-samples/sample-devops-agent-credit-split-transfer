"""Property 13: CSV planned amounts add up to the Available_Balance.

**Validates: Requirements 8.7, 4.15**

For split plans, the planned_amount values of a credit's CSV rows (portion rows,
Remainder row, and the 0.00 dropped-account rows) sum exactly to the balance.
For a whole-credit transfer, the single plan row equals the balance.
"""
import csv
import io
from decimal import ROUND_HALF_UP, Decimal

from hypothesis import given, settings

from allocation import compute_allocation
from devops_agent_credit_split import (
    CSV_HEADER,
    ChildResult,
    CreditCsvInput,
    build_csv_rows,
    encode_csv,
)
from tests.strategies import allocation_inputs

AMOUNT = CSV_HEADER.index("planned_amount")
PERCENT = CSV_HEADER.index("percent_of_balance")
ACCOUNT = CSV_HEADER.index("account_id")


def _csv_for(inp, run_mode="DRY_RUN"):
    plan = compute_allocation(**inp.kwargs())
    children = ()
    if run_mode == "EXECUTE" and plan.kind == "split":
        children = tuple(ChildResult(f"child-{i}", True) for i in range(len(plan.portions)))
    item = CreditCsvInput(
        credit_id="credit-1",
        description="DevOps Agent credit",
        balance=inp.balance,
        plan=plan,
        usage=inp.usage,
        usage_delta=inp.usage_delta,
        run_mode=run_mode,
        children=children,
        transfer_status="transferred" if run_mode == "EXECUTE" else None,
    )
    rows = build_csv_rows([item])
    # Round trip through the real encoder to prove the strings survive CSV.
    parsed = list(csv.reader(io.StringIO(encode_csv(rows).decode("utf-8"), newline="")))
    assert parsed == rows
    return plan, rows[0], rows[1:]


def _check(inp, run_mode):
    plan, header, body = _csv_for(inp, run_mode)
    assert header == CSV_HEADER
    if plan.kind == "none":
        assert body == []
        return
    balance = inp.balance
    total = sum(Decimal(r[AMOUNT]) for r in body)
    assert total == balance
    for r in body:
        amount = Decimal(r[AMOUNT])
        expected_pct = (amount / balance * 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        assert Decimal(r[PERCENT]) == expected_pct
    if plan.kind == "transfer":
        plan_rows = [r for r in body if r[ACCOUNT] == plan.transfer_to]
        assert len(plan_rows) == 1
        assert Decimal(plan_rows[0][AMOUNT]) == balance
        assert len(body) == 1 + len(plan.skipped)
        assert all(Decimal(r[AMOUNT]) == 0 for r in body if r not in plan_rows)
    else:
        remainders = [p for p in plan.portions if p.is_remainder]
        assert len(remainders) <= 1
        assert len(body) == len(plan.portions) + len(plan.skipped)
        n_skipped = len(plan.skipped)
        if n_skipped:
            assert all(Decimal(r[AMOUNT]) == 0 for r in body[-n_skipped:])


@settings(max_examples=200, deadline=None)
@given(inp=allocation_inputs())
def test_csv_planned_amounts_sum_to_balance_dry_run(inp):
    _check(inp, "DRY_RUN")


@settings(max_examples=100, deadline=None)
@given(inp=allocation_inputs())
def test_csv_planned_amounts_sum_to_balance_execute(inp):
    _check(inp, "EXECUTE")
