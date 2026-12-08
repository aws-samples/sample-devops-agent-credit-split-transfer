"""Unit tests for the AWS reads: is_eligible_credit, get_eligible_credits, get_usage.

No real AWS: Cost Explorer uses botocore Stubber on a real client object with
dummy credentials; Billing uses a stubbed real client and a small fake.
"""

from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import boto3
import pytest
from botocore.stub import Stubber

import devops_agent_credit_split as m
from devops_agent_credit_split import Config, Credit

TODAY = date(2025, 6, 29)

# Dummy values for Stubber clients; no real AWS call is made.
DUMMY_ACCESS_KEY = "test-access-key"
DUMMY_CREDENTIAL = "test-credential"
OWNER = "111111111111"


def make_config(**overrides):
    values = dict(
        credit_name_prefix="DevOps Agent",
        credit_type="Promotion",
        service_name="AWSDevOpsAgent",
        run_mode="DRY_RUN",
        usage_delta=Decimal("10"),
        max_accounts=99,
        retry_limit=3,
        notification_topic_arn="arn:aws:sns:us-east-1:111111111111:topic",
    )
    values.update(overrides)
    return Config(**values)


def make_credit(**overrides):
    values = dict(
        credit_id="c-1",
        account_id=OWNER,
        description="DevOps Agent promotion",
        credit_type="Promotion",
        available_balance=Decimal("1000.00"),
        product_names=("AWSDevOpsAgent",),
        end_date=date(2026, 1, 1),
        status="ENABLED",
        currency="USD",
    )
    values.update(overrides)
    return Credit(**values)


def raw_credit(credit_id="c-1", **overrides):
    raw = {
        "creditId": credit_id,
        "accountId": OWNER,
        "creditType": "Promotion",
        "description": "DevOps Agent promotion",
        "applicableProductNames": ["AWSDevOpsAgent"],
        "endDate": datetime(2026, 1, 1, tzinfo=timezone.utc),
        "creditStatus": "ENABLED",
        "startDate": datetime(2025, 1, 1, tzinfo=timezone.utc),
        "initialAmount": {"currencyCode": "USD", "currencyAmount": "1000.00"},
        "remainingAmount": {"currencyCode": "USD", "currencyAmount": "1000.00"},
        "estimatedAmount": {"currencyCode": "USD", "currencyAmount": "1000.00"},
    }
    raw.update(overrides)
    return raw


class FakeBilling:
    """Fake Billing client; returns pages of get_credits (supports nextToken)."""

    def __init__(self, pages, supports_token=True):
        self.pages = list(pages)
        self.calls = []
        members = {"nextToken": object()} if supports_token else {}
        op = SimpleNamespace(input_shape=SimpleNamespace(members=members))
        self.meta = SimpleNamespace(
            service_model=SimpleNamespace(operation_model=lambda name: op)
        )

    def get_credits(self, **params):
        self.calls.append(dict(params))
        return self.pages[len(self.calls) - 1]


def real_client(service, **kwargs):
    return boto3.client(
        service,
        region_name="us-east-1",
        aws_access_key_id=DUMMY_ACCESS_KEY,
        aws_secret_access_key=DUMMY_CREDENTIAL,
        **kwargs,
    )


# ---------------------------------------------------------------------------
# is_eligible_credit (Requirement 2.3)
# ---------------------------------------------------------------------------


def test_eligible_credit_accepted():
    assert m.is_eligible_credit(make_credit(), TODAY, make_config())


@pytest.mark.parametrize(
    "override",
    [
        {"description": "Other promotion"},  # wrong description prefix
        {"description": "devops agent promotion"},  # prefix is case-sensitive
        {"credit_type": "Credit"},  # wrong credit type
        {"product_names": ("AmazonEC2",)},  # wrong service name
        {"product_names": ()},  # no service at all
        {"currency": "EUR"},  # wrong currency
    ],
)
def test_credit_rejected_for_each_mismatch(override):
    assert not m.is_eligible_credit(make_credit(**override), TODAY, make_config())


@pytest.mark.parametrize(
    "override",
    [
        {"status": "DISABLED"},
        {"available_balance": Decimal("0")},
        {"end_date": date(2025, 6, 28)},
    ],
)
def test_credit_rejected_for_status_balance_or_expiry(override):
    assert not m.is_eligible_credit(make_credit(**override), TODAY, make_config())


def test_real_devops_agent_credit_is_eligible_with_default_config():
    """Regression: a real credit lists "AWSDevOpsAgent" as its product.
    The default ServiceName must match it, and the old guess "DevOpsAgent" must not."""
    env = {"NOTIFICATION_TOPIC_ARN": "arn:aws:sns:us-east-1:111111111111:topic"}
    config = m.load_config(env).config
    assert config.service_name == "AWSDevOpsAgent"
    credit = m._parse_credit(
        raw_credit(
            description="DevOps Agent Enterprise Support Credit",
            applicableProductNames=["AWSDevOpsAgent"],
            estimatedAmount={"currencyCode": "USD", "currencyAmount": "500.000000"},
        )
    )
    assert m.is_eligible_credit(credit, TODAY, config)
    assert not m.is_eligible_credit(credit, TODAY, make_config(service_name="DevOpsAgent"))


def test_credit_ending_today_is_eligible():
    assert m.is_eligible_credit(make_credit(end_date=TODAY), TODAY, make_config())


# ---------------------------------------------------------------------------
# Billing and Cost Explorer clients (Requirement 11.4)
# ---------------------------------------------------------------------------


def test_billing_and_ce_clients_use_us_east_1_from_any_region(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", DUMMY_ACCESS_KEY)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", DUMMY_CREDENTIAL)
    for name in ("AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_BILLING", "AWS_ENDPOINT_URL_COST_EXPLORER"):
        monkeypatch.delenv(name, raising=False)
    billing = m.make_billing_client(make_config())
    ce = m.make_ce_client(make_config())
    assert billing.meta.region_name == "us-east-1"
    assert billing.meta.endpoint_url == "https://billing.us-east-1.amazonaws.com"
    assert ce.meta.endpoint_url == "https://ce.us-east-1.amazonaws.com"


def test_billing_client_honors_endpoint_override(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", DUMMY_ACCESS_KEY)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", DUMMY_CREDENTIAL)
    monkeypatch.setenv("AWS_ENDPOINT_URL_BILLING", "https://127.0.0.1:9297")
    assert m.make_billing_client(make_config()).meta.endpoint_url == "https://127.0.0.1:9297"


# ---------------------------------------------------------------------------
# get_eligible_credits (Requirements 2.1 to 2.4)
# ---------------------------------------------------------------------------


def test_get_eligible_credits_with_stubbed_billing_client_filters_each_mismatch():
    client = real_client("billing")
    credits = [
        raw_credit("ok"),
        raw_credit("bad-prefix", description="Something else"),
        raw_credit("bad-type", creditType="Credit"),
        raw_credit("bad-service", applicableProductNames=["AmazonEC2"]),
        raw_credit(
            "bad-currency",
            estimatedAmount={"currencyCode": "EUR", "currencyAmount": "1000.00"},
        ),
    ]
    expected_params = {
        "accountId": OWNER,
        "startDate": m._unix_time(date(2024, 6, 29)),
        "payerAccountFlag": False,
    }
    with Stubber(client) as stubber:
        stubber.add_response("get_credits", {"credits": credits}, expected_params)
        result = m.get_eligible_credits(client, OWNER, TODAY, make_config())
        stubber.assert_no_pending_responses()
    assert [c.credit_id for c in result] == ["ok"]
    assert result[0].available_balance == Decimal("1000.00")


def test_get_eligible_credits_no_eligible_credit_returns_empty_list():
    billing = FakeBilling(
        [
            {
                "credits": [
                    raw_credit("a", description="Nope"),
                    raw_credit("b", creditType="Credit"),
                    raw_credit("c", applicableProductNames=["Other"]),
                    raw_credit(
                        "d",
                        estimatedAmount={"currencyCode": "EUR", "currencyAmount": "5"},
                    ),
                ]
            }
        ]
    )
    assert m.get_eligible_credits(billing, OWNER, TODAY, make_config()) == []


def test_get_eligible_credits_empty_response():
    assert m.get_eligible_credits(FakeBilling([{"credits": []}]), OWNER, TODAY, make_config()) == []


def test_get_eligible_credits_follows_next_token_over_two_pages():
    billing = FakeBilling(
        [
            {"credits": [raw_credit("one")], "nextToken": "t1"},
            {"credits": [raw_credit("two"), raw_credit("one")]},  # duplicate ignored
        ]
    )
    result = m.get_eligible_credits(billing, OWNER, TODAY, make_config())
    assert [c.credit_id for c in result] == ["one", "two"]
    assert "nextToken" not in billing.calls[0]
    assert billing.calls[1]["nextToken"] == "t1"
    assert all(call["payerAccountFlag"] is False for call in billing.calls)


def test_get_eligible_credits_ignores_token_when_model_has_none():
    billing = FakeBilling([{"credits": [raw_credit("one")], "nextToken": "t"}], supports_token=False)
    result = m.get_eligible_credits(billing, OWNER, TODAY, make_config())
    assert [c.credit_id for c in result] == ["one"]
    assert len(billing.calls) == 1


# ---------------------------------------------------------------------------
# get_usage (Requirements 3.1 to 3.4)
# ---------------------------------------------------------------------------

WINDOW = (date(2025, 6, 1), date(2025, 6, 29))


def ce_group(account, amount, unit="USD"):
    return {"Keys": [account], "Metrics": {"UnblendedCost": {"Amount": amount, "Unit": unit}}}


def ce_result(groups):
    return {
        "TimePeriod": {"Start": "2025-06-01", "End": "2025-06-29"},
        "Total": {},
        "Groups": groups,
        "Estimated": False,
    }


def expected_ce_params(config, token=None):
    params = {
        "TimePeriod": {"Start": "2025-06-01", "End": "2025-06-29"},
        "Granularity": "MONTHLY",
        "Metrics": ["UnblendedCost"],
        "Filter": {
            "And": [
                {"Dimensions": {"Key": "SERVICE", "Values": [config.service_name]}},
                {"Not": {"Dimensions": {"Key": "RECORD_TYPE", "Values": ["Credit", "Refund"]}}},
            ]
        },
        "GroupBy": [{"Type": "DIMENSION", "Key": "LINKED_ACCOUNT"}],
    }
    if token:
        params["NextPageToken"] = token
    return params


def test_get_usage_follows_two_pages_and_sums_per_account():
    config = make_config()
    ce = real_client("ce")
    with Stubber(ce) as stubber:
        stubber.add_response(
            "get_cost_and_usage",
            {
                "ResultsByTime": [ce_result([ce_group("222222222222", "10.004"), ce_group("333333333333", "5.005")])],
                "NextPageToken": "page2",
            },
            expected_ce_params(config),
        )
        stubber.add_response(
            "get_cost_and_usage",
            {"ResultsByTime": [ce_result([ce_group("222222222222", "0.002"), ce_group("444444444444", "7.00")])]},
            expected_ce_params(config, "page2"),
        )
        usage = m.get_usage(ce, WINDOW, config)
        stubber.assert_no_pending_responses()
    # 10.004 + 0.002 = 10.006 -> 10.01; 5.005 rounds half up to 5.01
    assert usage == {
        "222222222222": Decimal("10.01"),
        "333333333333": Decimal("5.01"),
        "444444444444": Decimal("7.00"),
    }


def test_get_usage_uses_configured_service_name():
    config = make_config(service_name="OtherService")
    ce = real_client("ce")
    with Stubber(ce) as stubber:
        stubber.add_response(
            "get_cost_and_usage", {"ResultsByTime": [ce_result([])]}, expected_ce_params(config)
        )
        assert m.get_usage(ce, WINDOW, config) == {}
        stubber.assert_no_pending_responses()


def test_get_usage_zero_usage_is_kept_as_zero():
    config = make_config()
    ce = real_client("ce")
    with Stubber(ce) as stubber:
        stubber.add_response(
            "get_cost_and_usage",
            {"ResultsByTime": [ce_result([ce_group("222222222222", "0.0")])]},
            expected_ce_params(config),
        )
        usage = m.get_usage(ce, WINDOW, config)
    assert usage == {"222222222222": Decimal("0.00")}
    assert sum(usage.values()) == 0


def test_get_usage_no_groups_returns_empty_dict():
    config = make_config()
    ce = real_client("ce")
    with Stubber(ce) as stubber:
        stubber.add_response(
            "get_cost_and_usage", {"ResultsByTime": []}, expected_ce_params(config)
        )
        assert m.get_usage(ce, WINDOW, config) == {}


def test_get_usage_rejects_non_usd():
    config = make_config()
    ce = real_client("ce")
    with Stubber(ce) as stubber:
        stubber.add_response(
            "get_cost_and_usage",
            {"ResultsByTime": [ce_result([ce_group("222222222222", "3.00", unit="EUR")])]},
            expected_ce_params(config),
        )
        with pytest.raises(ValueError):
            m.get_usage(ce, WINDOW, config)
