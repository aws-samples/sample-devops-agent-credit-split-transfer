"""Unit tests for lambda_handler with fake clients (no real AWS).

Uses the CLIENT_FACTORY and _utcnow hooks of devops_agent_credit_split.

Validates: Requirements 1.3, 1.5, 2.4, 3.4, 8.2, 9.5, 11.3, 12.3
"""

import json
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

import devops_agent_credit_split as m

OWNER = "111111111111"
ACCT_A = "222222222222"
ACCT_B = "333333333333"
TOPIC = "arn:aws:sns:us-east-1:111111111111:topic"
BUCKET = "report-bucket"
MONTH = "2026-11"
NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
CONTEXT = SimpleNamespace(invoked_function_arn=f"arn:aws:lambda:us-east-1:{OWNER}:function:credit-split")

CONFIG_VARS = [
    "CREDIT_NAME_PREFIX", "CREDIT_TYPE", "SERVICE_NAME", "RUN_MODE", "USAGE_DELTA",
    "MAX_ACCOUNTS", "RETRY_LIMIT", "NOTIFICATION_TOPIC_ARN", "TABLE_NAME", "REPORT_BUCKET",
]


def raw_credit(credit_id="credit-1", balance="1000.00"):
    amount = {"currencyCode": "USD", "currencyAmount": balance}
    return {
        "creditId": credit_id,
        "accountId": OWNER,
        "creditType": "Promotion",
        "description": "DevOps Agent promotion",
        "applicableProductNames": ["AWSDevOpsAgent"],
        "endDate": datetime(2027, 12, 31, tzinfo=timezone.utc),
        "creditStatus": "ENABLED",
        "startDate": datetime(2026, 1, 1, tzinfo=timezone.utc),
        "initialAmount": amount,
        "remainingAmount": amount,
        "estimatedAmount": amount,
    }


class FakeBilling:
    def __init__(self, credits=None, get_credits_error=None, fail_split_for=()):
        self.credits = [raw_credit()] if credits is None else credits
        self.get_credits_error = get_credits_error
        self.fail_split_for = set(fail_split_for)
        self.calls = []
        op = SimpleNamespace(input_shape=SimpleNamespace(members={}))
        self.meta = SimpleNamespace(service_model=SimpleNamespace(operation_model=lambda name: op))
        self._seq = 0

    def get_credits(self, **params):
        self.calls.append(("get_credits", params))
        if self.get_credits_error is not None:
            raise self.get_credits_error
        return {"credits": self.credits}

    def split_credit(self, **kwargs):
        self.calls.append(("split_credit", kwargs))
        if not kwargs.get("dryRun") and kwargs["creditId"] in self.fail_split_for:
            raise RuntimeError("split unavailable")
        children = []
        for _ in kwargs["portions"]:
            self._seq += 1
            children.append({"creditId": f"child-{self._seq}"})
        return {"parentCreditId": kwargs["creditId"], "childCredits": children}

    def transfer_credit(self, **kwargs):
        self.calls.append(("transfer_credit", kwargs))
        return {}

    def writes(self):
        return [c for c in self.calls if c[0] in ("split_credit", "transfer_credit") and not c[1].get("dryRun")]

    def credit_calls(self):
        return [c for c in self.calls if c[0] in ("split_credit", "transfer_credit")]


class FakeCE:
    def __init__(self, amounts=None, error=None):
        self.amounts = {ACCT_A: "800.00", ACCT_B: "200.00"} if amounts is None else amounts
        self.error = error
        self.calls = []

    def get_cost_and_usage(self, **params):
        self.calls.append(params)
        if self.error is not None:
            raise self.error
        groups = [
            {"Keys": [account], "Metrics": {"UnblendedCost": {"Amount": amount, "Unit": "USD"}}}
            for account, amount in self.amounts.items()
        ]
        return {"ResultsByTime": [{"Groups": groups}]}


class FakeS3:
    def __init__(self):
        self.objects = {}

    def put_object(self, Bucket, Key, Body, ContentType=None, **_):
        self.objects[Key] = Body


class FakeSNS:
    def __init__(self):
        self.messages = []

    def publish(self, TopicArn, Subject, Message, **_):
        self.messages.append({"TopicArn": TopicArn, "Subject": Subject, "Message": Message})
        return {"MessageId": "msg-1"}


class FakeStore:
    """Replaces StateStore (the handler builds it from the dynamodb client)."""

    held = False
    put_error = None
    instances = []

    def __init__(self, client, table):
        self.table = table
        self.acquired = []
        self.released = []
        self.writes = []
        FakeStore.instances.append(self)

    def acquire_lock(self, month, run_id, now, ttl_seconds=900):
        if FakeStore.held:
            raise m.RunInProgress(month)
        self.acquired.append((month, run_id))

    def release_lock(self, month, run_id):
        self.released.append((month, run_id))

    def load_month(self, month):
        return []

    def put_state(self, record):
        if FakeStore.put_error is not None:
            raise FakeStore.put_error
        self.writes.append(record)

    def mark_child_transferred(self, month, credit_id, child_credit_id, now):
        pass


class Env:
    def __init__(self, billing, ce, s3, sns):
        self.billing, self.ce, self.s3, self.sns = billing, ce, s3, sns
        self.created = []

    def factory(self, service, config):
        self.created.append(service)
        return {"billing": self.billing, "ce": self.ce, "s3": self.s3, "sns": self.sns}.get(service)

    def report(self):
        keys = [k for k in self.s3.objects if k.endswith(".json")]
        assert len(keys) == 1
        return json.loads(self.s3.objects[keys[0]])

    def csv_keys(self):
        return [k for k in self.s3.objects if k.endswith(".csv")]


@pytest.fixture
def env(monkeypatch):
    for name in CONFIG_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NOTIFICATION_TOPIC_ARN", TOPIC)
    monkeypatch.setenv("TABLE_NAME", "state-table")
    monkeypatch.setenv("REPORT_BUCKET", BUCKET)
    monkeypatch.setenv("USAGE_DELTA", "0")
    FakeStore.held = False
    FakeStore.put_error = None
    FakeStore.instances = []
    monkeypatch.setattr(m, "StateStore", FakeStore)
    monkeypatch.setattr(m, "_utcnow", lambda: NOW)
    e = Env(FakeBilling(), FakeCE(), FakeS3(), FakeSNS())
    monkeypatch.setattr(m, "CLIENT_FACTORY", e.factory)
    return e


def manual(mode="EXECUTE", **extra):
    return {"targetMonth": MONTH, "runMode": mode, **extra}


# --- invalid manual parameters (Requirement 1.5) --------------------------


@pytest.mark.parametrize(
    "event, name",
    [
        ({"targetMonth": "2026-13"}, "targetMonth"),
        ({"targetMonth": "2026-1"}, "targetMonth"),
        ({"targetMonth": "2027-01"}, "targetMonth"),  # in the future
        ({"runMode": "RUN"}, "runMode"),
    ],
)
def test_invalid_manual_parameters_start_no_run(env, event, name):
    with pytest.raises(ValueError, match=f"invalid parameter: {name}"):
        m.lambda_handler(event, CONTEXT)
    assert env.created == []
    assert env.s3.objects == {}
    assert env.sns.messages == []
    assert FakeStore.instances == []


# --- scheduled event (Requirement 1.2) ---------------------------------
def test_scheduled_event_runs_for_current_month(env):
    result = m.lambda_handler({"trigger": "schedule"}, CONTEXT)
    assert result["status"] == "SUCCESS"
    assert result["targetMonth"] == MONTH
    assert result["runMode"] == "DRY_RUN"  # Config default
    assert len(env.sns.messages) == 1


# --- invalid Config (Requirement 11.3) ------------------------------------


def test_invalid_config_writes_failure_report_and_notifies(env, monkeypatch):
    monkeypatch.setenv("USAGE_DELTA", "abc")
    monkeypatch.setenv("MAX_ACCOUNTS", "500")
    result = m.lambda_handler(manual(), CONTEXT)

    assert result["status"] == "FAILED"
    report = env.report()
    assert report["status"] == "FAILED"
    config_errors = [e for e in report["errors"] if e["step"] == "config"]
    assert len(config_errors) == 1
    assert "USAGE_DELTA" in config_errors[0]["error"] and "MAX_ACCOUNTS" in config_errors[0]["error"]
    assert len(env.sns.messages) == 1
    assert "FAILED" in env.sns.messages[0]["Message"]
    assert env.sns.messages[0]["TopicArn"] == TOPIC
    # no AWS read or credit change, no lock
    assert env.billing.calls == []
    assert env.ce.calls == []
    assert FakeStore.instances == []


# --- lock held (Requirement 9.5) -------------------------------------------


def test_lock_held_raises_run_in_progress_and_changes_nothing(env):
    FakeStore.held = True
    with pytest.raises(m.RunInProgress):
        m.lambda_handler(manual("EXECUTE"), CONTEXT)
    assert env.billing.calls == []
    assert env.ce.calls == []
    assert env.s3.objects == {}
    assert FakeStore.instances[0].writes == []
    assert FakeStore.instances[0].released == []  # does not release a lock it never held


def test_execute_takes_and_releases_lock_but_dry_run_does_not(env):
    m.lambda_handler(manual("EXECUTE"), CONTEXT)
    store = FakeStore.instances[-1]
    assert len(store.acquired) == 1 and store.released == store.acquired

    m.lambda_handler(manual("DRY_RUN"), CONTEXT)
    dry_store = FakeStore.instances[-1]
    assert dry_store.acquired == [] and dry_store.released == []


def test_dry_run_proceeds_even_when_lock_is_held(env):
    FakeStore.held = True
    result = m.lambda_handler(manual("DRY_RUN"), CONTEXT)
    assert result["status"] == "SUCCESS"


# --- read failures leave credits unchanged (Requirements 2.4, 3.4, 8.2) ---


def test_get_credits_failure_is_failed_with_no_credit_change(env):
    env.billing.get_credits_error = RuntimeError("billing unavailable")
    result = m.lambda_handler(manual("EXECUTE"), CONTEXT)

    assert result["status"] == "FAILED"
    assert env.billing.credit_calls() == []
    assert env.ce.calls == []
    report = env.report()
    assert report["status"] == "FAILED"
    assert [e["step"] for e in report["errors"]] == ["get_credits"]
    assert "billing unavailable" in report["errors"][0]["error"]
    assert len(env.csv_keys()) == 1
    assert len(env.sns.messages) == 1
    assert "get_credits" in env.sns.messages[0]["Message"]
    # lock released
    store = FakeStore.instances[-1]
    assert store.released == store.acquired and len(store.acquired) == 1
    assert store.writes == []


def test_cost_explorer_failure_is_failed_with_no_credit_change(env):
    env.ce.error = RuntimeError("ce unavailable")
    result = m.lambda_handler(manual("EXECUTE"), CONTEXT)

    assert result["status"] == "FAILED"
    assert env.billing.credit_calls() == []
    report = env.report()
    assert report["status"] == "FAILED"
    assert [e["step"] for e in report["errors"]] == ["cost_explorer"]
    assert report["credits"] == []
    assert len(env.sns.messages) == 1
    assert "cost_explorer" in env.sns.messages[0]["Message"]
    assert FakeStore.instances[-1].writes == []
    assert FakeStore.instances[-1].released


# --- nothing to do ---------------------------------------------------------


def test_no_eligible_credit_reports_success_without_changes(env):
    env.billing.credits = [raw_credit(balance="0")]  # zero balance is not eligible
    result = m.lambda_handler(manual("EXECUTE"), CONTEXT)

    assert result["status"] == "SUCCESS"
    assert env.billing.credit_calls() == []
    report = env.report()
    assert report["credits"] == [] and report["errors"] == []
    assert report["creditsCreated"] == 0
    assert len(env.csv_keys()) == 1
    assert len(env.sns.messages) == 1


def test_no_credits_returned_reports_success(env):
    env.billing.credits = []
    result = m.lambda_handler(manual("EXECUTE"), CONTEXT)
    assert result["status"] == "SUCCESS"
    assert env.report()["credits"] == []
    assert env.billing.credit_calls() == []


def test_no_usage_changes_no_credit(env):
    env.ce.amounts = {}
    result = m.lambda_handler(manual("EXECUTE"), CONTEXT)

    assert result["status"] == "SUCCESS"
    assert env.billing.writes() == []
    report = env.report()
    assert report["usage"] == []
    assert report["creditsCreated"] == 0
    assert all(c["plan"]["kind"] != "split" for c in report["credits"])
    assert len(env.sns.messages) == 1


# --- run status values (Requirement 8.5) -----------------------------------


def test_status_success_after_execute(env):
    result = m.lambda_handler(manual("EXECUTE"), CONTEXT)
    assert result["status"] == "SUCCESS"
    assert result["reportLocation"].startswith(f"s3://{BUCKET}/reports/{MONTH}/")
    assert result["csvLocation"] == result["reportLocation"][: -len(".json")] + ".csv"
    report = env.report()
    assert report["status"] == "SUCCESS"
    assert report["creditsCreated"] == 2
    assert report["transfers"] == {"succeeded": 2, "pendingManualAction": 0}
    assert len(env.billing.writes()) == 3  # one split, two transfers
    assert len(env.sns.messages) == 1


def test_status_success_in_dry_run_changes_nothing(env):
    result = m.lambda_handler(manual("DRY_RUN"), CONTEXT)
    assert result["status"] == "SUCCESS"
    assert env.billing.writes() == []
    assert FakeStore.instances[-1].writes == []
    assert env.report()["runMode"] == "DRY_RUN"


def test_status_partial_failure_when_one_of_two_credits_fails(env):
    env.billing.credits = [raw_credit("credit-1"), raw_credit("credit-2")]
    env.billing.fail_split_for = {"credit-2"}
    result = m.lambda_handler(manual("EXECUTE"), CONTEXT)

    assert result["status"] == "PARTIAL_FAILURE"
    report = env.report()
    assert report["status"] == "PARTIAL_FAILURE"
    assert any(e["step"] == "split" and e.get("creditId") == "credit-2" for e in report["errors"])
    message = env.sns.messages[0]["Message"]
    assert "PARTIAL_FAILURE" in message and "credit-2" in message


def test_status_failed_when_every_step_fails(env):
    env.billing.fail_split_for = {"credit-1"}
    result = m.lambda_handler(manual("EXECUTE"), CONTEXT)

    assert result["status"] == "FAILED"
    assert env.report()["status"] == "FAILED"
    assert "FAILED" in env.sns.messages[0]["Message"]
    assert FakeStore.instances[-1].released  # the lock is released on failure


# --- state store failure raises (Requirement 9.6) --------------------------


def test_state_store_failure_raises_after_report_and_notification(env):
    FakeStore.put_error = RuntimeError("dynamodb unavailable")
    with pytest.raises(m.StateStoreError):
        m.lambda_handler(manual("EXECUTE"), CONTEXT)

    assert env.billing.writes() == []  # no real call after the state failure
    assert len(env.report()["errors"]) >= 1
    assert len(env.csv_keys()) == 1
    assert len(env.sns.messages) == 1
    store = FakeStore.instances[-1]
    assert store.released == store.acquired  # lock released in finally
