"""Property 12: Repeated runs are idempotent.

**Validates: Requirements 9.8, 9.4**

For any set of credits and usage, and any pattern of injected failures between
steps, running the Automation repeatedly for the same month (same Run_Key per
credit) never issues a second real split for a credit, and the outcome
converges: every child credit is transferred exactly once and every credit with
work to do ends in state "transferred".

The fake Billing API behaves like the real one for client tokens: a call that
repeats a token already processed returns the stored response with no new
effect. A real split of a credit that was already split under a different
token, or a second effective transfer of the same credit, is recorded as a
violation.
"""

import copy
from datetime import date
from decimal import Decimal

from hypothesis import HealthCheck, given, settings, strategies as st

import devops_agent_credit_split as m
from devops_agent_credit_split import Credit, process_credit
from tests.strategies import balances, costs

OWNER = "111111111111"
MONTH = "2026-11"
TODAY = date(2026, 11, 28)
MAX_RUNS = 60

_FAULT_INDEX = st.integers(min_value=0, max_value=14)
_fault_set = st.frozensets(_FAULT_INDEX, max_size=4)


class Faults:
    """Failure schedule: for each injection point, the set of 0-based call
    indices (counted across all runs) that fail."""

    def __init__(self, split_before, split_after, transfer_before, transfer_after, put, mark):
        self.sets = {
            "split_before": split_before,
            "split_after": split_after,
            "transfer_before": transfer_before,
            "transfer_after": transfer_after,
            "put": put,
            "mark": mark,
        }
        self.counts = {k: 0 for k in self.sets}

    def hit(self, point: str) -> bool:
        index = self.counts[point]
        self.counts[point] = index + 1
        return index in self.sets[point]


class InMemoryBilling:
    def __init__(self, faults: Faults):
        self.faults = faults
        self.split_by_token = {}  # token -> response
        self.split_credits = {}  # credit id -> token of its effective split
        self.transfer_tokens = {}  # token -> None
        self.transferred_ids = {}  # credit id -> number of effective transfers
        self.violations = []
        self.real_split_calls = {}  # credit id -> calls with dryRun false

    def split_credit(self, **kw):
        credit_id = kw["creditId"]
        if kw.get("dryRun"):
            return {"childCredits": [{} for _ in kw["portions"]]}
        self.real_split_calls[credit_id] = self.real_split_calls.get(credit_id, 0) + 1
        token = kw["clientToken"]
        if self.faults.hit("split_before"):
            raise RuntimeError("split unavailable")
        if token in self.split_by_token:
            response = self.split_by_token[token]
        else:
            if credit_id in self.split_credits:
                self.violations.append(f"second real split of {credit_id}")
                raise RuntimeError("credit already split")
            self.split_credits[credit_id] = token
            response = {
                "parentCreditId": credit_id,
                "childCredits": [
                    {"creditId": f"{credit_id}-child-{i}"} for i, _ in enumerate(kw["portions"])
                ],
            }
            self.split_by_token[token] = response
        if self.faults.hit("split_after"):
            raise RuntimeError("response lost after split")
        return copy.deepcopy(response)

    def transfer_credit(self, **kw):
        if kw.get("dryRun"):
            return {}
        credit_id = kw["creditId"]
        token = kw["clientToken"]
        if self.faults.hit("transfer_before"):
            raise RuntimeError("transfer unavailable")
        if token not in self.transfer_tokens:
            self.transfer_tokens[token] = None
            self.transferred_ids[credit_id] = self.transferred_ids.get(credit_id, 0) + 1
        if self.faults.hit("transfer_after"):
            raise RuntimeError("response lost after transfer")
        return {}


class InMemoryStore:
    """Stores copies, like a real table: later changes to the objects the code
    holds do not alter what was written."""

    def __init__(self, faults: Faults):
        self.faults = faults
        self.records = {}

    def put_state(self, record):
        if self.faults.hit("put"):
            raise RuntimeError("dynamodb unavailable")
        self.records[record.credit_id] = copy.deepcopy(record)

    def mark_child_transferred(self, month, credit_id, child_credit_id, now):
        if self.faults.hit("mark"):
            raise RuntimeError("dynamodb unavailable")
        for child in self.records[credit_id].children:
            if child["creditId"] == child_credit_id:
                child["transferred"] = True

    def load_month(self, month):
        return [copy.deepcopy(r) for r in self.records.values()]


def make_credit(index: int, balance: Decimal) -> Credit:
    return Credit(
        credit_id=f"credit-{index}",
        account_id=OWNER,
        description="DevOps Agent credit",
        credit_type="Promotion",
        available_balance=balance,
        product_names=("AWSDevOpsAgent",),
        end_date=date(2027, 12, 31),
        status="ACTIVE",
        currency="USD",
    )


def run_once(billing, store, credits, usage, mode):
    """One invocation, as in lambda_handler: load the month's records once,
    process each credit, stop after a state store failure."""
    records = store.load_month(MONTH)
    results = []
    for credit in credits:
        result = process_credit(
            billing,
            store,
            credit,
            usage,
            run_id=f"run-{len(results)}",
            run_mode=mode,
            month=MONTH,
            today=TODAY,
            usage_delta=Decimal("0"),
            max_accounts=99,
            records=records,
            now=1000,
        )
        results.append(result)
        if result.store_failed:
            break
    return results


_usage_maps = st.dictionaries(
    st.text(alphabet="0123456789", min_size=12, max_size=12).filter(lambda a: a != OWNER),
    costs,
    max_size=8,
)


@st.composite
def scenarios(draw):
    return {
        "balances": draw(st.lists(balances(), min_size=1, max_size=3)),
        "usage": draw(_usage_maps),
        "faults": [draw(_fault_set) for _ in range(6)],
        "modes": draw(st.lists(st.sampled_from(["EXECUTE", "EXECUTE", "EXECUTE", "DRY_RUN"]), max_size=6)),
    }


# Feature: devops-agent-credit-split-transfer, Property 12: Repeated runs are idempotent
@settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(scenarios())
def test_repeated_runs_are_idempotent_and_converge(scenario):
    faults = Faults(*scenario["faults"])
    billing = InMemoryBilling(faults)
    store = InMemoryStore(faults)
    credits = [make_credit(i, b) for i, b in enumerate(scenario["balances"])]
    usage = scenario["usage"]

    # Runs with failures (and some dry runs), then EXECUTE runs until converged.
    for mode in scenario["modes"]:
        run_once(billing, store, credits, usage, mode)
        assert not billing.violations, billing.violations

    converged = False
    for _ in range(MAX_RUNS):
        results = run_once(billing, store, credits, usage, "EXECUTE")
        assert not billing.violations, billing.violations
        if all(
            r.status in (m.RESULT_TRANSFERRED, m.RESULT_NO_CHANGE, m.RESULT_SKIPPED) for r in results
        ) and len(results) == len(credits):
            converged = True
            break
    assert converged, "runs did not converge"

    # Quiet runs after convergence change nothing.
    splits_before = dict(billing.split_by_token)
    transfers_before = dict(billing.transferred_ids)
    calls_before = dict(billing.real_split_calls)
    again = run_once(billing, store, credits, usage, "EXECUTE")
    assert not billing.violations
    assert billing.real_split_calls == calls_before
    assert billing.split_by_token == splits_before
    assert billing.transferred_ids == transfers_before
    assert all(r.status in (m.RESULT_SKIPPED, m.RESULT_NO_CHANGE) for r in again)

    # At most one effective split per credit; every child transferred exactly once.
    assert len(billing.split_credits) == len(set(billing.split_credits))
    for credit in credits:
        record = store.records.get(credit.credit_id)
        if record is None:
            # plan kind "none": nothing was done to this credit
            assert credit.credit_id not in billing.split_credits
            assert billing.transferred_ids.get(credit.credit_id, 0) == 0
            continue
        assert record.state == m.STATE_TRANSFERRED
        if record.children:
            assert credit.credit_id in billing.split_credits
            for child in record.children:
                expected = 0 if child["accountId"] == OWNER else 1
                assert billing.transferred_ids.get(child["creditId"], 0) == expected
                assert child["transferred"] == (expected == 1)
        else:
            # whole-credit transfer (or nothing split)
            assert credit.credit_id not in billing.split_credits
            assert billing.transferred_ids.get(credit.credit_id, 0) == 1
    assert all(count == 1 for count in billing.transferred_ids.values())
