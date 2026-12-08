"""Unit tests for process_credit with in-memory fakes (no AWS).

Validates: Requirements 1.7, 1.8, 5.4, 8.3, 8.4, 9.3, 9.4, 9.7, 12.3
"""

from datetime import date
from decimal import Decimal

import devops_agent_credit_split as m
from devops_agent_credit_split import (
    Credit,
    CreditRecord,
    process_credit,
)

OWNER = "111111111111"
ACCT_A = "222222222222"
ACCT_B = "333333333333"
MONTH = "2026-11"
TODAY = date(2026, 11, 28)
USAGE = {ACCT_A: Decimal("800.00"), ACCT_B: Decimal("200.00")}


class FakeBilling:
    """Records every call. `fail` maps (operation, dry_run, nth real call) rules."""

    def __init__(self, fail=None):
        self.calls = []
        self.fail = fail or (lambda op, kwargs, n: None)
        self._counts = {}
        self._child_seq = 0

    def _call(self, op, kwargs):
        self.calls.append((op, kwargs))
        n = self._counts.get(op, 0) + 1
        self._counts[op] = n
        error = self.fail(op, kwargs, n)
        if error is not None:
            raise error

    def split_credit(self, **kwargs):
        self._call("split_credit", kwargs)
        if kwargs.get("dryRun"):
            return {"childCredits": [{} for _ in kwargs["portions"]]}
        children = []
        for _ in kwargs["portions"]:
            self._child_seq += 1
            children.append({"creditId": f"child-{kwargs['creditId']}-{self._child_seq}"})
        return {"parentCreditId": kwargs["creditId"], "childCredits": children}

    def transfer_credit(self, **kwargs):
        self._call("transfer_credit", kwargs)
        return {}

    def real(self, op=None):
        return [
            c for c in self.calls
            if not c[1].get("dryRun") and (op is None or c[0] == op)
        ]

    def real_count(self):
        return len(self.real())


class FakeStore:
    def __init__(self, fail_on=None):
        self.records = {}
        self.writes = []
        self.marked = []
        self.fail_on = fail_on or (lambda record: False)

    def put_state(self, record):
        if self.fail_on(record):
            raise RuntimeError("dynamodb unavailable")
        self.writes.append(record)
        self.records[record.credit_id] = record

    def mark_child_transferred(self, month, credit_id, child_credit_id, now):
        rec = self.records[credit_id]
        for child in rec.children:
            if child["creditId"] == child_credit_id:
                child["transferred"] = True
        self.marked.append(child_credit_id)

    def load(self):
        return list(self.records.values())


def make_credit(credit_id="credit-1", balance="1000.00"):
    return Credit(
        credit_id=credit_id,
        account_id=OWNER,
        description="DevOps Agent credit",
        credit_type="Promotion",
        available_balance=Decimal(balance),
        product_names=("AWSDevOpsAgent",),
        end_date=date(2027, 12, 31),
        status="ACTIVE",
        currency="USD",
    )


def run(billing, store, credit, usage=USAGE, mode="EXECUTE", records=(), run_id="run-1"):
    return process_credit(
        billing,
        store,
        credit,
        usage,
        run_id=run_id,
        run_mode=mode,
        month=MONTH,
        today=TODAY,
        usage_delta=Decimal("0"),
        max_accounts=99,
        records=records,
        now=1000,
    )


# --- DRY_RUN ---------------------------------------------------------------


def test_dry_run_makes_no_real_calls_and_writes_no_state():
    billing, store = FakeBilling(), FakeStore()
    result = run(billing, store, make_credit(), mode="DRY_RUN")
    assert result.status == m.RESULT_PLANNED
    assert result.plan.kind == "split"
    assert billing.real_count() == 0
    assert all(c[1]["dryRun"] is True for c in billing.calls)
    # a split dry run plus one transfer dry run per destination
    assert [c[0] for c in billing.calls] == ["split_credit", "transfer_credit", "transfer_credit"]
    assert store.writes == []
    assert store.records == {}


# --- failure of the Nth split ---------------------------------------------


def test_third_split_failure_reports_operation_and_keeps_earlier_completed():
    def fail(op, kwargs, n):
        if op == "split_credit" and not kwargs.get("dryRun") and kwargs["creditId"] == "credit-3":
            return RuntimeError("boom")
        return None

    billing, store = FakeBilling(fail), FakeStore()
    results = [run(billing, store, make_credit(f"credit-{i}")) for i in (1, 2, 3, 4)]

    assert [r.status for r in results[:2]] == [m.RESULT_TRANSFERRED, m.RESULT_TRANSFERRED]
    assert store.records["credit-1"].state == m.STATE_TRANSFERRED
    assert store.records["credit-2"].state == m.STATE_TRANSFERRED

    failed = results[2]
    assert failed.status == m.RESULT_FAILED
    assert failed.failed_step == "split"
    assert "boom" in failed.error
    assert store.records["credit-3"].state == m.STATE_FAILED
    assert store.records["credit-3"].failed_step == "split"
    # no transfer for the failed credit
    assert not [c for c in billing.real("transfer_credit") if c[1]["creditId"].startswith("credit-3")]

    # processing continues with the next credit
    assert results[3].status == m.RESULT_TRANSFERRED


# --- transfer failure then resume -----------------------------------------


def test_transfer_failure_then_resume_issues_no_split():
    state = {"fail_transfer": True}

    def fail(op, kwargs, n):
        if op == "transfer_credit" and not kwargs.get("dryRun") and state["fail_transfer"]:
            if kwargs["destinationAccountId"] == ACCT_B:
                return RuntimeError("transfer down")
        return None

    billing, store = FakeBilling(fail), FakeStore()
    first = run(billing, store, make_credit())
    assert first.status == m.RESULT_PENDING
    assert first.failed_step == "transfer"
    assert first.failed_destination == ACCT_B
    assert first.transfers_succeeded == 1 and first.transfers_pending == 1
    record = store.records["credit-1"]
    assert record.state == m.STATE_FAILED and record.real_call_started
    assert len(billing.real("split_credit")) == 1

    state["fail_transfer"] = False
    before = len(billing.calls)
    second = run(billing, store, make_credit(), records=store.load(), run_id="run-2")
    new_calls = billing.calls[before:]
    assert second.status == m.RESULT_TRANSFERRED
    assert not [c for c in new_calls if c[0] == "split_credit"]
    assert [c[1]["destinationAccountId"] for c in new_calls] == [ACCT_B]
    assert len(billing.real("split_credit")) == 1
    assert store.records["credit-1"].state == m.STATE_TRANSFERRED


# --- re-run skips original and child credits ------------------------------


def test_rerun_skips_original_and_child_credits_with_no_splits():
    billing, store = FakeBilling(), FakeStore()
    first = run(billing, store, make_credit())
    assert first.status == m.RESULT_TRANSFERRED
    children = [c.credit_id for c in first.children]
    assert len(children) == 2
    records = store.load()
    calls_before = len(billing.calls)

    skipped = [run(billing, store, make_credit(), records=records, run_id="run-2")]
    for child_id in children:
        skipped.append(run(billing, store, make_credit(child_id, "500.00"), records=records, run_id="run-2"))

    assert all(r.status == m.RESULT_SKIPPED for r in skipped)
    assert all(r.earlier_run_id == "run-1" for r in skipped)
    assert len(billing.calls) == calls_before  # no split, no transfer, not even a dry run
    assert len(billing.real("split_credit")) == 1


# --- EXECUTE after DRY_RUN with changed data ------------------------------


def test_execute_after_dry_run_uses_new_plan():
    billing, store = FakeBilling(), FakeStore()
    dry = run(billing, store, make_credit(), mode="DRY_RUN")
    assert [p.amount for p in dry.plan.portions] == [Decimal("800.00"), Decimal("200.00")]
    assert store.writes == []  # a dry run leaves nothing to reuse

    changed = {ACCT_A: Decimal("500.00"), ACCT_B: Decimal("500.00")}
    execute = run(billing, store, make_credit(), usage=changed, mode="EXECUTE")
    assert execute.status == m.RESULT_TRANSFERRED
    assert [p.amount for p in execute.plan.portions] == [Decimal("500.00"), Decimal("500.00")]
    real_split = billing.real("split_credit")[0][1]
    assert [p["amount"] for p in real_split["portions"]] == ["500.00", "500.00"]


# --- state write failure after a successful split -------------------------


def test_state_write_failure_after_split_is_out_of_sync_and_stops_real_calls():
    billing = FakeBilling()
    store = FakeStore(fail_on=lambda rec: rec.state == m.STATE_SPLIT)
    result = run(billing, store, make_credit())

    assert result.store_failed
    assert result.out_of_sync
    assert result.out_of_sync_operation == "split"
    assert result.out_of_sync_note and "out of sync" in result.out_of_sync_note
    assert result.status == m.RESULT_FAILED
    assert len(billing.real("split_credit")) == 1
    assert billing.real("transfer_credit") == []
    assert [c.credit_id for c in result.children]  # child IDs reported for reconciliation


# --- dry-run error ---------------------------------------------------------


def test_dry_run_error_leaves_credit_unchanged_and_continues():
    def fail(op, kwargs, n):
        if op == "split_credit" and kwargs.get("dryRun") and kwargs["creditId"] == "credit-1":
            return RuntimeError("dry run rejected")
        return None

    billing, store = FakeBilling(fail), FakeStore()
    bad = run(billing, store, make_credit("credit-1"))
    good = run(billing, store, make_credit("credit-2"))

    assert bad.status == m.RESULT_FAILED
    assert bad.failed_step == "dry_run"
    assert "dry run rejected" in bad.error
    assert not [c for c in billing.real() if c[1]["creditId"] == "credit-1"]
    assert store.records["credit-1"].state == m.STATE_FAILED
    assert store.records["credit-1"].failed_step == "dry_run"
    assert not store.records["credit-1"].real_call_started
    assert good.status == m.RESULT_TRANSFERRED


def test_dry_run_error_in_dry_run_mode_writes_no_state():
    def fail(op, kwargs, n):
        if op == "transfer_credit" and kwargs.get("dryRun") and kwargs["destinationAccountId"] == ACCT_B:
            return RuntimeError("no transfer")
        return None

    billing, store = FakeBilling(fail), FakeStore()
    result = run(billing, store, make_credit(), mode="DRY_RUN")
    assert result.status == m.RESULT_FAILED
    assert result.failed_step == "dry_run"
    assert result.failed_destination == ACCT_B
    assert billing.real_count() == 0
    assert store.writes == []
