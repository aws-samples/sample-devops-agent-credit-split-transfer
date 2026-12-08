"""Unit tests for the report, CSV, S3 storage and SNS summary (Requirements 8.6 to 8.9, 12.3).

S3 and SNS are fakes; no AWS call is made."""

import csv
import io
import json
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

import devops_agent_credit_split as m
from allocation import AllocationPlan, Portion

# AWS's documented example access key ID (not a real credential).
# Built at run time so secret scanners do not flag a key-shaped literal.
FAKE_ACCESS_KEY_ID = "AKIA" + "IOSFODNN7EXAMPLE"


class FakeS3:
    def __init__(self, fail_keys=(), fail_nth=None):
        self.objects = {}
        self.calls = []
        self.fail_keys = set(fail_keys)
        self.fail_nth = fail_nth or {}  # (key, nth call) -> raise

    def put_object(self, Bucket, Key, Body, ContentType):
        self.calls.append(Key)
        nth = self.calls.count(Key)
        if Key in self.fail_keys or (Key, nth) in self.fail_nth:
            raise RuntimeError("AccessDenied while writing " + Key)
        self.objects[(Bucket, Key)] = (Body, ContentType)


class FakeSns:
    def __init__(self):
        self.published = []

    def publish(self, TopicArn, Subject, Message):
        self.published.append({"TopicArn": TopicArn, "Subject": Subject, "Message": Message})
        return {"MessageId": "msg-1"}


def _plan():
    return AllocationPlan(
        kind="split",
        portions=(
            Portion("111111111111", Decimal("60.00")),
            Portion("222222222222", Decimal("40.00"), is_remainder=True),
        ),
        remainder_kept=Decimal("40.00"),
    )


def _results():
    ok = m.CreditResult(
        credit_id="c-ok",
        status=m.RESULT_TRANSFERRED,
        balance=Decimal("100.00"),
        run_mode=m.RUN_MODE_EXECUTE,
        plan=_plan(),
        split_performed=True,
        children=[
            m.ChildOutcome("n1", "111111111111", "60.00", transferred=True, transfer="done"),
            m.ChildOutcome("n2", "222222222222", "40.00", is_remainder=True, transfer="not needed"),
        ],
        transfers_succeeded=1,
    )
    return [ok]


def _report(credit_results=None, run_errors=(), warnings=()):
    return m.build_report(
        run_id="run-1",
        run_mode=m.RUN_MODE_EXECUTE,
        target_month="2025-06",
        window=(date(2025, 5, 1), date(2025, 6, 1)),
        cost_data_cutoff=datetime(2025, 6, 2, 3, 4, 5, tzinfo=timezone.utc),
        usage={"111111111111": Decimal("50")},
        usage_delta=Decimal("10"),
        credit_results=_results() if credit_results is None else credit_results,
        run_errors=run_errors,
        warnings=warnings,
    )


def _csv_rows():
    return m.build_csv_rows(
        [
            m.CreditCsvInput(
                credit_id="c-ok",
                description="d",
                balance=Decimal("100.00"),
                plan=_plan(),
                run_mode="EXECUTE",
                children=(m.ChildResult("n1", True), m.ChildResult("n2", False)),
            )
        ]
    )


# --- build_report -----------------------------------------------------------


def test_report_has_all_fields_and_both_notes():
    r = _report()
    for key in (
        "runId", "runMode", "targetMonth", "status", "usageWindow", "costDataCutoff", "usage",
        "credits", "transfers", "creditsCreated", "remainderKept", "skippedCredits",
        "warnings", "errors", "notes",
    ):
        assert key in r
    assert r["status"] == m.STATUS_SUCCESS
    assert r["usageWindow"] == {"start": "2025-05-01", "endExclusive": "2025-06-01"}
    assert r["costDataCutoff"] == "2025-06-02T03:04:05Z"
    assert r["creditsCreated"] == 2
    assert r["transfers"] == {"succeeded": 1, "pendingManualAction": 0}
    assert r["remainderKept"] == "40.00"
    assert r["usage"][0]["usageCost"] == "50.00"
    assert r["notes"] == list(m.REPORT_NOTES)
    assert len(r["notes"]) == 2
    assert "cancels the original credit" in r["notes"][0]
    assert "credit-level sharing preference" in r["notes"][1]
    json.dumps(r)  # JSON-safe


def test_report_without_window_and_with_run_error_is_failed():
    r = m.build_report(
        run_id="run-2", run_mode="DRY_RUN", target_month="2025-06", window=None,
        cost_data_cutoff=None, usage=None, usage_delta=Decimal("0"), credit_results=[],
        run_errors=[("get_credits", "boom")],
    )
    assert r["usageWindow"] is None
    assert r["status"] == m.STATUS_FAILED
    assert r["errors"] == [{"step": "get_credits", "error": "boom"}]


def test_report_lists_failed_and_pending_steps():
    failed = m.CreditResult(
        credit_id="c-bad", status=m.RESULT_FAILED, balance=Decimal("10.00"),
        run_mode="EXECUTE", failed_step="split", error="split failed", attempts=3,
    )
    r = _report(_results() + [failed])
    assert r["status"] == m.STATUS_PARTIAL_FAILURE
    assert any(e["step"] == "split" and e["creditId"] == "c-bad" and e["attempts"] == 3 for e in r["errors"])


# --- write_report / write_csv / store_run_outputs ---------------------------


def test_write_report_returns_location_and_json_body():
    s3 = FakeS3()
    r = _report()
    loc = m.write_report(s3, "bkt", r)
    assert loc == "s3://bkt/reports/2025-06/run-1.json"
    body, ctype = s3.objects[("bkt", "reports/2025-06/run-1.json")]
    assert ctype == "application/json"
    assert json.loads(body.decode("utf-8")) == r


def test_write_csv_rejects_bad_key():
    with pytest.raises(ValueError):
        m.write_csv(FakeS3(), "bkt", _csv_rows(), "other/x.csv")
    with pytest.raises(ValueError):
        m.write_csv(FakeS3(), "bkt", _csv_rows(), "reports/2025-06/run-1.json")


def test_csv_key_sits_next_to_json_key_and_parses_back():
    s3 = FakeS3()
    rows = _csv_rows()
    r = _report()
    report_loc, csv_loc = m.store_run_outputs(s3, "bkt", r, rows)
    assert report_loc == "s3://bkt/reports/2025-06/run-1.json"
    assert csv_loc == "s3://bkt/reports/2025-06/run-1.csv"
    assert s3.calls == ["reports/2025-06/run-1.json", "reports/2025-06/run-1.csv"]
    body, ctype = s3.objects[("bkt", "reports/2025-06/run-1.csv")]
    assert ctype.startswith("text/csv")
    parsed = list(csv.reader(io.StringIO(body.decode("utf-8"), newline="")))
    assert parsed == rows
    assert parsed[0] == m.CSV_HEADER
    assert len(parsed) == 3
    assert r["errors"] == []


def test_csv_write_failure_is_recorded_and_report_rewritten():
    s3 = FakeS3(fail_keys={"reports/2025-06/run-1.csv"})
    r = _report()
    report_loc, csv_loc = m.store_run_outputs(s3, "bkt", r, _csv_rows())
    assert report_loc is not None
    assert csv_loc is None
    assert r["status"] == m.STATUS_SUCCESS  # status unchanged
    assert [e["step"] for e in r["errors"]] == ["csv"]
    assert s3.calls.count("reports/2025-06/run-1.json") == 2  # rewritten once
    stored = json.loads(s3.objects[("bkt", "reports/2025-06/run-1.json")][0])
    assert stored["errors"][0]["step"] == "csv"


def test_csv_failure_with_failed_rewrite_keeps_first_json():
    s3 = FakeS3(fail_keys={"reports/2025-06/run-1.csv"}, fail_nth={("reports/2025-06/run-1.json", 2)})
    r = _report()
    report_loc, csv_loc = m.store_run_outputs(s3, "bkt", r, _csv_rows())
    assert report_loc is not None and csv_loc is None
    assert ("bkt", "reports/2025-06/run-1.json") in s3.objects


def test_json_write_failure_still_attempts_csv():
    s3 = FakeS3(fail_keys={"reports/2025-06/run-1.json"})
    r = _report()
    report_loc, csv_loc = m.store_run_outputs(s3, "bkt", r, _csv_rows())
    assert report_loc is None
    assert csv_loc == "s3://bkt/reports/2025-06/run-1.csv"
    assert [e["step"] for e in r["errors"]] == ["report"]


# --- publish_summary --------------------------------------------------------


def test_summary_names_both_locations_and_failed_steps():
    failed = m.CreditResult(
        credit_id="c-bad", status=m.RESULT_FAILED, balance=Decimal("10.00"),
        run_mode="EXECUTE", failed_step="split", error="split failed",
    )
    r = _report(_results() + [failed])
    sns = FakeSns()
    msg_id = m.publish_summary(
        sns, "arn:aws:sns:us-east-1:123456789012:t", r,
        "s3://bkt/reports/2025-06/run-1.json", "s3://bkt/reports/2025-06/run-1.csv",
    )
    assert msg_id == "msg-1"
    assert len(sns.published) == 1
    sent = sns.published[0]
    assert sent["TopicArn"] == "arn:aws:sns:us-east-1:123456789012:t"
    assert len(sent["Subject"]) <= 100
    text = sent["Message"]
    assert "s3://bkt/reports/2025-06/run-1.json" in text
    assert "s3://bkt/reports/2025-06/run-1.csv" in text
    assert "PARTIAL_FAILURE" in text
    assert "Failed steps:" in text
    assert "split" in text and "c-bad" in text and "split failed" in text


def test_summary_success_has_no_failed_steps_section():
    r = _report()
    sns = FakeSns()
    m.publish_summary(sns, "arn", r, "s3://b/j.json", "s3://b/c.csv")
    text = sns.published[0]["Message"]
    assert "Failed steps" not in text
    assert "SUCCESS" in text


def test_summary_says_csv_missing_after_csv_write_failure():
    s3 = FakeS3(fail_keys={"reports/2025-06/run-1.csv"})
    r = _report()
    report_loc, csv_loc = m.store_run_outputs(s3, "bkt", r, _csv_rows())
    sns = FakeSns()
    m.publish_summary(sns, "arn", r, report_loc, csv_loc)
    text = sns.published[0]["Message"]
    assert report_loc in text
    assert "CSV file: MISSING" in text
    assert "CSV file is missing" in text
    assert "- csv:" in text  # the recorded error is listed


def test_summary_says_report_missing():
    r = _report()
    sns = FakeSns()
    m.publish_summary(sns, "arn", r, None, "s3://b/c.csv")
    assert "Run_Report: MISSING" in sns.published[0]["Message"]


# --- scrub_text (Requirement 12.3) -----------------------------------------


def test_scrub_removes_access_key_ids():
    out = m.scrub_text(f"failed with {FAKE_ACCESS_KEY_ID} in call")
    assert FAKE_ACCESS_KEY_ID not in out
    assert "[redacted]" in out


def test_scrub_removes_secret_value_pairs():
    out = m.scrub_text("password=hunter2 and token: abc123 SecretAccessKey = xyz")
    for leaked in ("hunter2", "abc123", "xyz"):
        assert leaked not in out


def test_scrub_removes_long_base64_and_truncates():
    secret = "A" * 20 + "b/c+" * 10
    assert secret not in m.scrub_text(f"value {secret} end")
    assert len(m.scrub_text("x " * 1000)) <= 500


def test_scrub_none_and_plain_text():
    assert m.scrub_text(None) == ""
    assert m.scrub_text("plain failure") == "plain failure"


def test_secrets_scrubbed_in_report_and_summary():
    failed = m.CreditResult(
        credit_id="c-bad", status=m.RESULT_FAILED, balance=Decimal("10.00"),
        run_mode="EXECUTE", failed_step="split",
        error=f"denied for {FAKE_ACCESS_KEY_ID} secret=topsecret",
    )
    r = _report([failed], run_errors=[("ce", "token: tok123")], warnings=["password=pw1"])
    dumped = json.dumps(r)
    for leaked in (FAKE_ACCESS_KEY_ID, "topsecret", "tok123", "pw1"):
        assert leaked not in dumped
    sns = FakeSns()
    m.publish_summary(sns, "arn", r, "s3://b/j.json", "s3://b/c.csv")
    text = sns.published[0]["Message"]
    for leaked in (FAKE_ACCESS_KEY_ID, "topsecret", "tok123"):
        assert leaked not in text
