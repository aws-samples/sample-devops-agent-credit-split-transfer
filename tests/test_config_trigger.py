"""Unit tests for load_config and parse_trigger.

Validates: Requirements 1.5, 1.6, 11.2, 11.3
"""

from datetime import date
from decimal import Decimal

import pytest

from devops_agent_credit_split import (
    ConfigResult,
    load_config,
    parse_trigger,
)

TOPIC = "arn:aws:sns:us-east-1:123456789012:alerts"
TODAY = date(2025, 6, 15)


def env(**overrides):
    base = {"NOTIFICATION_TOPIC_ARN": TOPIC}
    base.update(overrides)
    return base


# --------------------------- load_config ---------------------------------


def test_defaults_applied_when_only_topic_set():
    result = load_config(env())
    assert isinstance(result, ConfigResult)
    assert result.errors == ()
    cfg = result.config
    assert cfg.credit_name_prefix == "DevOps Agent"
    assert cfg.credit_type == "Promotion"
    assert cfg.service_name == "AWSDevOpsAgent"
    assert cfg.run_mode == "DRY_RUN"
    assert cfg.usage_delta == Decimal("10")
    assert cfg.max_accounts == 99
    assert cfg.retry_limit == 3
    assert cfg.notification_topic_arn == TOPIC
    assert result.notification_topic_arn == TOPIC


def test_valid_overrides_are_used():
    result = load_config(
        env(
            CREDIT_NAME_PREFIX="X",
            CREDIT_TYPE="Y",
            SERVICE_NAME="Z",
            RUN_MODE="EXECUTE",
            USAGE_DELTA="12.5",
            MAX_ACCOUNTS="5",
            RETRY_LIMIT="0",
        )
    )
    cfg = result.config
    assert (cfg.credit_name_prefix, cfg.credit_type, cfg.service_name) == ("X", "Y", "Z")
    assert cfg.run_mode == "EXECUTE"
    assert cfg.usage_delta == Decimal("12.5")
    assert cfg.max_accounts == 5
    assert cfg.retry_limit == 0


@pytest.mark.parametrize("value", ["0", "100", "0.0", "55.55"])
def test_usage_delta_bounds_accepted(value):
    assert load_config(env(USAGE_DELTA=value)).config.usage_delta == Decimal(value)


@pytest.mark.parametrize("value", ["-0.01", "100.01", "abc", "", "NaN", "Infinity"])
def test_usage_delta_out_of_bounds_rejected(value):
    result = load_config(env(USAGE_DELTA=value))
    assert result.config is None
    assert result.errors == ("USAGE_DELTA",)


@pytest.mark.parametrize("value", ["1", "99"])
def test_max_accounts_bounds_accepted(value):
    assert load_config(env(MAX_ACCOUNTS=value)).config.max_accounts == int(value)


@pytest.mark.parametrize("value", ["0", "100", "-1", "1.5", "abc", ""])
def test_max_accounts_out_of_bounds_rejected(value):
    assert load_config(env(MAX_ACCOUNTS=value)).errors == ("MAX_ACCOUNTS",)


@pytest.mark.parametrize("value", ["0", "10"])
def test_retry_limit_bounds_accepted(value):
    assert load_config(env(RETRY_LIMIT=value)).config.retry_limit == int(value)


@pytest.mark.parametrize("value", ["11", "-1", "2.0", "x", ""])
def test_retry_limit_out_of_bounds_rejected(value):
    assert load_config(env(RETRY_LIMIT=value)).errors == ("RETRY_LIMIT",)


@pytest.mark.parametrize("value", ["dry_run", "RUN", "", "Execute"])
def test_invalid_run_mode_in_config(value):
    result = load_config(env(RUN_MODE=value))
    assert result.config is None
    assert result.errors == ("RUN_MODE",)


@pytest.mark.parametrize("name", ["CREDIT_NAME_PREFIX", "CREDIT_TYPE", "SERVICE_NAME"])
def test_blank_text_setting_rejected(name):
    assert load_config(env(**{name: "   "})).errors == (name,)


def test_missing_topic_reported_and_no_topic_returned():
    result = load_config({})
    assert result.config is None
    assert result.errors == ("NOTIFICATION_TOPIC_ARN",)
    assert result.notification_topic_arn is None


@pytest.mark.parametrize("arn", ["not-an-arn", "arn:aws:sqs:us-east-1:123456789012:q", "arn:aws:sns:us-east-1:123:t"])
def test_invalid_topic_arn_rejected(arn):
    result = load_config({"NOTIFICATION_TOPIC_ARN": arn})
    assert result.errors == ("NOTIFICATION_TOPIC_ARN",)
    assert result.notification_topic_arn is None


def test_all_invalid_names_reported_together_in_fixed_order():
    result = load_config(
        {
            "CREDIT_NAME_PREFIX": " ",
            "CREDIT_TYPE": "",
            "SERVICE_NAME": " ",
            "RUN_MODE": "bad",
            "USAGE_DELTA": "101",
            "MAX_ACCOUNTS": "100",
            "RETRY_LIMIT": "11",
            # topic missing
        }
    )
    assert result.config is None
    assert result.errors == (
        "CREDIT_NAME_PREFIX",
        "CREDIT_TYPE",
        "SERVICE_NAME",
        "RUN_MODE",
        "USAGE_DELTA",
        "MAX_ACCOUNTS",
        "RETRY_LIMIT",
        "NOTIFICATION_TOPIC_ARN",
    )


def test_valid_topic_still_returned_when_other_settings_invalid():
    result = load_config(env(RUN_MODE="bad", MAX_ACCOUNTS="0"))
    assert result.config is None
    assert result.errors == ("RUN_MODE", "MAX_ACCOUNTS")
    assert result.notification_topic_arn == TOPIC


# --------------------------- parse_trigger -------------------------------


@pytest.mark.parametrize(
    "month", ["2025-6", "2025-13", "2025-00", "25-06", "2025/06", "June", "", "2025-06-01", " 2025-06", 202506]
)
def test_invalid_month_format(month):
    with pytest.raises(ValueError, match="invalid parameter: targetMonth"):
        parse_trigger({"targetMonth": month}, TODAY)


@pytest.mark.parametrize("month", ["2025-07", "2026-01", "9999-12"])
def test_future_month_rejected(month):
    with pytest.raises(ValueError, match="invalid parameter: targetMonth"):
        parse_trigger({"targetMonth": month}, TODAY)


@pytest.mark.parametrize("month", ["2025-06", "2025-05", "2020-01"])
def test_current_and_past_months_accepted(month):
    assert parse_trigger({"targetMonth": month}, TODAY).target_month == month


def test_default_target_month_is_current_month():
    assert parse_trigger({}, TODAY).target_month == "2025-06"
    assert parse_trigger(None, TODAY).target_month == "2025-06"
    assert parse_trigger({"targetMonth": None}, TODAY).target_month == "2025-06"


@pytest.mark.parametrize("mode", ["dry_run", "RUN", "", "Execute", 1, True])
def test_invalid_run_mode_in_event(mode):
    with pytest.raises(ValueError, match="invalid parameter: runMode"):
        parse_trigger({"runMode": mode}, TODAY)


def test_run_mode_defaults_to_dry_run():
    assert parse_trigger({}, TODAY).run_mode == "DRY_RUN"
    assert parse_trigger({}, TODAY, None).run_mode == "DRY_RUN"
    assert parse_trigger({"runMode": None}, TODAY).run_mode == "DRY_RUN"


def test_config_run_mode_used_when_no_manual_value():
    assert parse_trigger({}, TODAY, "EXECUTE").run_mode == "EXECUTE"
    assert parse_trigger({}, TODAY, "DRY_RUN").run_mode == "DRY_RUN"


@pytest.mark.parametrize(
    "manual,config,expected",
    [
        ("DRY_RUN", "EXECUTE", "DRY_RUN"),
        ("EXECUTE", "DRY_RUN", "EXECUTE"),
        ("EXECUTE", None, "EXECUTE"),
        ("DRY_RUN", None, "DRY_RUN"),
    ],
)
def test_manual_run_mode_overrides_config(manual, config, expected):
    assert parse_trigger({"runMode": manual}, TODAY, config).run_mode == expected


def test_scheduled_event_uses_current_month_and_ignores_target_month():
    t = parse_trigger({"trigger": "schedule", "targetMonth": "2024-01"}, TODAY, "EXECUTE")
    assert t.scheduled is True
    assert t.target_month == "2025-06"
    assert t.run_mode == "EXECUTE"


