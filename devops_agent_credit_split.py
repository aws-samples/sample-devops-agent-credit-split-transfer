"""Ops Agent credit split and transfer Lambda function.

This module starts with the small pure helpers (no AWS calls, no I/O).
The money logic lives in allocation.py.
"""

from __future__ import annotations

import calendar
import hashlib
import logging
from datetime import date, timedelta
from decimal import Decimal
from typing import Iterable

from allocation import format_percent

logger = logging.getLogger(__name__)

DESCRIPTION_LIMIT = 1024

STATUS_SUCCESS = "SUCCESS"
STATUS_PARTIAL_FAILURE = "PARTIAL_FAILURE"
STATUS_FAILED = "FAILED"


def portion_description(original: str, amount: Decimal, balance: Decimal) -> str:
    """Description of a split portion: the original text plus ' - split NN.NN%'.

    Only the original part is shortened so the result fits in 1,024 characters.
    The destination account ID is never included (Requirement 6.2).
    """
    suffix = f" - split {format_percent(amount, balance)}%"
    return original[: DESCRIPTION_LIMIT - len(suffix)] + suffix


def client_token(operation: str, run_key: str, credit_id: str) -> str:
    """Deterministic idempotency token: first 32 hex characters of SHA-256."""
    raw = f"{operation}|{run_key}|{credit_id}"
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def run_status(steps: Iterable[bool]) -> str:
    """Run status from step results (True = the step succeeded).

    SUCCESS when no step failed (including no steps), PARTIAL_FAILURE when at
    least one step failed and at least one succeeded, FAILED otherwise.
    """
    results = [bool(s) for s in steps]
    if all(results):
        return STATUS_SUCCESS
    if any(results):
        return STATUS_PARTIAL_FAILURE
    return STATUS_FAILED


def usage_window(target_month: str, today: date) -> tuple[date, date]:
    """Usage_Window as (start, end_exclusive) whole UTC days.

    For the current month: first day of the month to the day after today.
    For a past month: the whole month (end is the first day of the next month).
    """
    year_text, month_text = target_month.split("-")
    start = date(int(year_text), int(month_text), 1)
    if (start.year, start.month) == (today.year, today.month):
        return start, today + timedelta(days=1)
    last_day = calendar.monthrange(start.year, start.month)[1]
    return start, start + timedelta(days=last_day)


# ---------------------------------------------------------------------------
# Run_Report CSV (Requirement 8.7, 4.13)
# ---------------------------------------------------------------------------

import csv
import io
from dataclasses import dataclass, field

from allocation import AllocationPlan, format_amount, projected_usage as _projected_usage

CSV_HEADER = [
    "credit_id",
    "credit_description",
    "account_id",
    "usage_cost",
    "projected_usage",
    "planned_amount",
    "percent_of_balance",
    "new_credit_id",
    "status_or_reason",
]

STATUS_PLANNED = "planned"
STATUS_TRANSFERRED = "transferred"
STATUS_PENDING = "pending manual action"


@dataclass(frozen=True)
class ChildResult:
    """A child credit created by a real split.

    Children are listed in the same order as the plan's portions (the order of
    the split_credit response). `transferred` is True after a successful
    transfer_credit and False when the transfer is still pending. It is ignored
    for the Credit_Owner's Remainder child, which needs no transfer.
    """

    credit_id: str
    transferred: bool = False


@dataclass(frozen=True)
class CreditCsvInput:
    """Everything build_csv_rows needs for one original credit.

    credit_id, description, balance: the original credit (balance is the
        Available_Balance as a Decimal).
    plan: the AllocationPlan. Kind "none" produces no rows.
    usage: account ID -> Usage_Cost, used for the usage_cost and
        projected_usage columns of plan rows (missing accounts count as 0.00).
        Skipped accounts use the usage_cost stored in the plan.
    usage_delta: Usage_Delta percent, used to compute Projected_Usage.
    run_mode: "DRY_RUN" or "EXECUTE". In DRY_RUN new_credit_id is empty and
        every plan row has status "planned".
    failed_step: None when the credit did not fail, otherwise "plan",
        "dry_run", "split", or "transfer". Any failed step other than
        "transfer" gives every plan row the status "failed (<step>)". For
        "transfer", the per-child results decide each row.
    children: ChildResult list after a real split (empty otherwise).
    transfer_status: for a whole-credit transfer plan in EXECUTE,
        "transferred" or "pending manual action" (None means not yet done).
    """

    credit_id: str
    description: str
    balance: Decimal
    plan: AllocationPlan
    usage: dict = field(default_factory=dict)
    usage_delta: Decimal = Decimal("0")
    run_mode: str = "DRY_RUN"
    failed_step: str | None = None
    children: tuple = ()
    transfer_status: str | None = None


def build_csv_rows(credit_results: Iterable[CreditCsvInput]) -> list[list[str]]:
    """Build the CSV rows, header first (pure, no AWS).

    Per credit: one row per portion (or one row for a whole-credit transfer
    with planned_amount equal to the balance), then the Remainder row, then
    one row per skipped account with its drop reason.
    """
    rows: list[list[str]] = [list(CSV_HEADER)]
    zero = format_amount(Decimal("0"))
    for item in credit_results:
        plan = item.plan
        if plan.kind == "none":
            continue
        execute = item.run_mode == "EXECUTE"

        def failed_status() -> str | None:
            if item.failed_step and item.failed_step != "transfer":
                return f"failed ({item.failed_step})"
            return None

        def row(account, cost, proj, amount, new_id, status):
            return [
                item.credit_id,
                item.description,
                account,
                cost,
                proj,
                format_amount(amount),
                format_percent(amount, item.balance) if amount else "0.00",
                new_id,
                status,
            ]

        def usage_of(account):
            cost = Decimal(item.usage.get(account, Decimal("0")))
            return format_amount(cost), format_amount(_projected_usage(cost, item.usage_delta))

        if plan.kind == "transfer":
            cost, proj = usage_of(plan.transfer_to)
            status = failed_status()
            if status is None:
                status = (item.transfer_status or STATUS_PLANNED) if execute else STATUS_PLANNED
                if execute and item.failed_step == "transfer" and item.transfer_status is None:
                    status = STATUS_PENDING
            new_id = item.credit_id if execute and not failed_status() else ""
            rows.append(row(plan.transfer_to, cost, proj, item.balance, new_id, status))
        else:
            for index, portion in enumerate(plan.portions):
                child = item.children[index] if execute and index < len(item.children) else None
                if portion.is_remainder:
                    cost, proj = zero, zero
                else:
                    cost, proj = usage_of(portion.account_id)
                status = failed_status()
                if status is None:
                    if not execute or child is None or portion.is_remainder:
                        status = STATUS_PLANNED
                    else:
                        status = STATUS_TRANSFERRED if child.transferred else STATUS_PENDING
                new_id = child.credit_id if child is not None else ""
                rows.append(row(portion.account_id, cost, proj, portion.amount, new_id, status))

        for skipped in plan.skipped:
            cost = Decimal(skipped.usage_cost)
            rows.append(
                row(
                    skipped.account_id,
                    format_amount(cost),
                    format_amount(_projected_usage(cost, item.usage_delta)),
                    Decimal("0"),
                    "",
                    skipped.reason,
                )
            )
    return rows


def encode_csv(rows: list[list[str]]) -> bytes:
    """Encode rows as UTF-8 CSV (excel dialect, \\r\\n line endings, no BOM)."""
    buffer = io.StringIO(newline="")
    csv.writer(buffer, dialect="excel").writerows(rows)
    return buffer.getvalue().encode("utf-8")
# ---------------------------------------------------------------------------
# Config and trigger parsing (Requirements 1.2, 1.4 to 1.6, 11.2, 11.3)
# ---------------------------------------------------------------------------
import re
from decimal import InvalidOperation
from typing import Mapping, Optional

RUN_MODE_DRY_RUN = "DRY_RUN"
RUN_MODE_EXECUTE = "EXECUTE"
RUN_MODES = (RUN_MODE_DRY_RUN, RUN_MODE_EXECUTE)

_INT_PATTERN = re.compile(r"[0-9]+")
_MONTH_PATTERN = re.compile(r"([0-9]{4})-(0[1-9]|1[0-2])")
_SNS_ARN_PATTERN = re.compile(r"arn:aws[a-z-]*:sns:[a-z0-9-]+:[0-9]{12}:[A-Za-z0-9_-]{1,256}(\.fifo)?")


@dataclass(frozen=True)
class Config:
    """Validated settings (design.md, Data Models, Config)."""

    credit_name_prefix: str
    credit_type: str
    service_name: str
    run_mode: str
    usage_delta: Decimal
    max_accounts: int
    retry_limit: int
    notification_topic_arn: str


@dataclass(frozen=True)
class ConfigResult:
    """Result of load_config.

    config: the Config when every setting is valid, otherwise None.
    errors: names (environment variables) of ALL missing or invalid settings,
        in a fixed order. Empty when config is set.
    notification_topic_arn: the notification target when that setting alone is
        valid (even if other settings are not), otherwise None. The caller
        uses it to send the failure notification of Requirement 11.3.
    """

    config: Optional[Config]
    errors: tuple = ()
    notification_topic_arn: Optional[str] = None


def _text_setting(env: Mapping[str, str], name: str, default: str, errors: list) -> str:
    """Non-empty text setting. Unset uses the default; set but blank is invalid."""
    if name not in env or env[name] is None:
        return default
    value = env[name]
    if not isinstance(value, str) or not value.strip():
        errors.append(name)
        return default
    return value


def _int_setting(env: Mapping[str, str], name: str, default: int, low: int, high: int, errors: list) -> int:
    if name not in env or env[name] is None:
        return default
    text = str(env[name]).strip()
    if not _INT_PATTERN.fullmatch(text) or not low <= int(text) <= high:
        errors.append(name)
        return default
    return int(text)


def load_config(env: Mapping[str, str]) -> ConfigResult:
    """Read and validate all settings from `env` (Requirement 11.2).

    Defaults apply to unset variables. Every invalid setting is reported, not
    only the first (Requirement 11.3). NOTIFICATION_TOPIC_ARN has no default,
    so an unset value is reported as missing.
    """
    errors: list[str] = []

    prefix = _text_setting(env, "CREDIT_NAME_PREFIX", "DevOps Agent", errors)
    credit_type = _text_setting(env, "CREDIT_TYPE", "Promotion", errors)
    service_name = _text_setting(env, "SERVICE_NAME", "AWSDevOpsAgent", errors)

    run_mode = RUN_MODE_DRY_RUN
    if env.get("RUN_MODE") is not None:
        candidate = env["RUN_MODE"]
        if isinstance(candidate, str) and candidate.strip() in RUN_MODES:
            run_mode = candidate.strip()
        else:
            errors.append("RUN_MODE")

    usage_delta = Decimal("10")
    if env.get("USAGE_DELTA") is not None:
        try:
            parsed = Decimal(str(env["USAGE_DELTA"]).strip())
            if not parsed.is_finite() or not Decimal("0") <= parsed <= Decimal("100"):
                raise InvalidOperation
            usage_delta = parsed
        except InvalidOperation:
            errors.append("USAGE_DELTA")

    max_accounts = _int_setting(env, "MAX_ACCOUNTS", 99, 1, 99, errors)
    retry_limit = _int_setting(env, "RETRY_LIMIT", 3, 0, 10, errors)

    topic = env.get("NOTIFICATION_TOPIC_ARN")
    topic_ok = isinstance(topic, str) and _SNS_ARN_PATTERN.fullmatch(topic.strip()) is not None
    if not topic_ok:
        errors.append("NOTIFICATION_TOPIC_ARN")
    valid_topic = topic.strip() if topic_ok else None

    if errors:
        return ConfigResult(config=None, errors=tuple(errors), notification_topic_arn=valid_topic)
    return ConfigResult(
        config=Config(
            credit_name_prefix=prefix,
            credit_type=credit_type,
            service_name=service_name,
            run_mode=run_mode,
            usage_delta=usage_delta,
            max_accounts=max_accounts,
            retry_limit=retry_limit,
            notification_topic_arn=valid_topic,
        ),
        errors=(),
        notification_topic_arn=valid_topic,
    )


@dataclass(frozen=True)
class Trigger:
    """A validated trigger. scheduled is True for the monthly Schedule event."""

    target_month: str
    run_mode: str
    scheduled: bool = False


def parse_trigger(event: Optional[Mapping], today: date, config_run_mode: Optional[str] = None) -> Trigger:
    """Validate the event and decide target month and Run_Mode.

    Scheduled event ({"trigger": "schedule"}): target month is the current
    month of `today` (UTC). Manual event: optional `targetMonth` (YYYY-MM, not
    in the future, default current month) and `runMode` (DRY_RUN or EXECUTE).
    A JSON null counts as not supplied.

    Run_Mode: the manual value if supplied, otherwise `config_run_mode`, and
    DRY_RUN unless the chosen value is EXECUTE (Requirement 1.6).

    Raises ValueError("invalid parameter: <name>") for a bad targetMonth or
    runMode (Requirement 1.5).
    """
    event = event or {}
    current_month = f"{today.year:04d}-{today.month:02d}"
    scheduled = event.get("trigger") == "schedule"

    if scheduled:
        target_month = current_month
    else:
        target_month = current_month
        supplied = event.get("targetMonth")
        if supplied is not None:
            match = _MONTH_PATTERN.fullmatch(supplied) if isinstance(supplied, str) else None
            if match is None or (int(match.group(1)), int(match.group(2))) > (today.year, today.month):
                raise ValueError("invalid parameter: targetMonth")
            target_month = supplied

    manual_mode = event.get("runMode")
    if manual_mode is not None and (not isinstance(manual_mode, str) or manual_mode not in RUN_MODES):
        raise ValueError("invalid parameter: runMode")

    chosen = manual_mode if manual_mode is not None else config_run_mode
    run_mode = RUN_MODE_EXECUTE if chosen == RUN_MODE_EXECUTE else RUN_MODE_DRY_RUN

    return Trigger(
        target_month=target_month,
        run_mode=run_mode,
        scheduled=scheduled,
    )


# ---------------------------------------------------------------------------
# AWS reads: clients, credits, usage (Requirements 2.1 to 2.4, 3.1 to 3.4, 8.1, 11.4)
# ---------------------------------------------------------------------------
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP

import boto3
from botocore.config import Config as BotoConfig

BILLING_REGION = "us-east-1"
CREDIT_LOOKBACK_DAYS = 365
EXCLUDED_RECORD_TYPES = ["Credit", "Refund"]


def _retry_config(config: Config) -> BotoConfig:
    """botocore standard retry mode: retries throttling, timeouts and transient
    errors with exponential backoff and the same request (and client token)."""
    return BotoConfig(retries={"mode": "standard", "max_attempts": config.retry_limit + 1})


def make_billing_client(config: Config):
    """Billing client pinned to us-east-1 (Requirement 11.4).

    The SDK resolves the endpoint for that Region, so AWS_ENDPOINT_URL and
    AWS_ENDPOINT_URL_BILLING overrides still apply.
    """
    return boto3.client("billing", region_name=BILLING_REGION, config=_retry_config(config))


def make_ce_client(config: Config):
    return boto3.client("ce", region_name=BILLING_REGION, config=_retry_config(config))


def make_client(service: str, config: Config):
    """Other clients (dynamodb, s3, sns) with the same retry settings."""
    return boto3.client(service, config=_retry_config(config))


def account_id_from_arn(function_arn: str) -> str:
    """Management_Account ID from the Lambda function ARN (no STS call)."""
    parts = function_arn.split(":")
    if len(parts) < 5 or not re.fullmatch(r"[0-9]{12}", parts[4]):
        raise ValueError("cannot read the account ID from the function ARN")
    return parts[4]


@dataclass(frozen=True)
class Credit:
    """Fields read from get_credits (design.md, Data Models, Credit).

    available_balance is `estimatedAmount`; end_date is the UTC date of `endDate`.
    """

    credit_id: str
    account_id: str
    description: str
    credit_type: str
    available_balance: Decimal
    product_names: tuple
    end_date: date
    status: str
    currency: str


def _to_utc_date(value) -> Optional[date]:
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc)
        return value.date()
    if isinstance(value, date):
        return value
    return None


def _parse_credit(raw: Mapping) -> Optional[Credit]:
    """Credit from one get_credits entry, or None when a needed field is unusable."""
    amount = raw.get("estimatedAmount") or {}
    try:
        balance = Decimal(str(amount.get("currencyAmount")))
    except (InvalidOperation, TypeError):
        return None
    end = _to_utc_date(raw.get("endDate"))
    if not balance.is_finite() or end is None:
        return None
    return Credit(
        credit_id=str(raw.get("creditId", "")),
        account_id=str(raw.get("accountId", "")),
        description=str(raw.get("description") or ""),
        credit_type=str(raw.get("creditType") or ""),
        available_balance=balance,
        product_names=tuple(raw.get("applicableProductNames") or ()),
        end_date=end,
        status=str(raw.get("creditStatus") or ""),
        currency=str(amount.get("currencyCode") or ""),
    )


def is_eligible_credit(credit: Credit, today: date, config: Config) -> bool:
    """Requirement 2.3: all conditions, text comparisons case-sensitive."""
    return (
        credit.description.startswith(config.credit_name_prefix)
        and credit.credit_type == config.credit_type
        and config.service_name in credit.product_names
        and credit.status == "ENABLED"
        and credit.available_balance > 0
        and credit.end_date >= today
        and credit.currency == "USD"
    )


def _unix_time(day: date) -> int:
    return calendar.timegm(day.timetuple())


def get_eligible_credits(billing, account_id: str, today: date, config: Config) -> list:
    """DevOps_Agent_Credits of the organization (Requirements 2.1 to 2.3).

    Calls get_credits with payerAccountFlag false, so the response contains only
    credits owned by the account running the request. startDate = today minus 365
    days (Unix time). endDate is left out because it must not be in the future.
    The botocore model has no pagination token for get_credits today, so the
    loop follows `nextToken` only if the installed model supports it.
    """
    params = {
        "accountId": account_id,
        "startDate": _unix_time(today - timedelta(days=CREDIT_LOOKBACK_DAYS)),
        "payerAccountFlag": False,
    }
    supports_token = "nextToken" in billing.meta.service_model.operation_model("GetCredits").input_shape.members
    credits: list[Credit] = []
    seen_ids: set[str] = set()
    while True:
        response = billing.get_credits(**params)
        for raw in response.get("credits", []):
            credit = _parse_credit(raw)
            if credit is None or credit.credit_id in seen_ids:
                continue
            seen_ids.add(credit.credit_id)
            if is_eligible_credit(credit, today, config):
                credits.append(credit)
        token = response.get("nextToken") if supports_token else None
        if not token:
            return credits
        params["nextToken"] = token


def _cents(value: str) -> Decimal:
    return Decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def get_usage(ce, window: tuple, config: Config) -> dict:
    """Usage_Cost per Linked_Account for the Usage_Window (Requirement 3).

    window is (start, end_exclusive) as dates. Returns account ID -> Decimal
    USD rounded half up to 2 decimals; accounts are summed over all pages and
    time buckets before rounding.
    """
    start, end = window
    params = {
        "TimePeriod": {"Start": start.isoformat(), "End": end.isoformat()},
        "Granularity": "MONTHLY",
        "Metrics": ["UnblendedCost"],
        "Filter": {
            "And": [
                {"Dimensions": {"Key": "SERVICE", "Values": [config.service_name]}},
                {
                    "Not": {
                        "Dimensions": {"Key": "RECORD_TYPE", "Values": list(EXCLUDED_RECORD_TYPES)}
                    }
                },
            ]
        },
        "GroupBy": [{"Type": "DIMENSION", "Key": "LINKED_ACCOUNT"}],
    }
    totals: dict[str, Decimal] = {}
    while True:
        response = ce.get_cost_and_usage(**params)
        for bucket in response.get("ResultsByTime", []):
            for group in bucket.get("Groups", []):
                metric = group["Metrics"]["UnblendedCost"]
                if metric.get("Unit", "USD") != "USD":
                    raise ValueError("Cost Explorer returned a currency other than USD")
                account = group["Keys"][0]
                totals[account] = totals.get(account, Decimal("0")) + Decimal(metric["Amount"])
        token = response.get("NextPageToken")
        if not token:
            break
        params["NextPageToken"] = token
    return {account: _cents(str(total)) for account, total in totals.items()}


# ---------------------------------------------------------------------------
# State store and run lock (Requirements 9.1 to 9.6)
# ---------------------------------------------------------------------------
import json

from botocore.exceptions import ClientError

LOCK_SK = "LOCK"
LOCK_TTL_SECONDS = 900
STATE_PLANNED = "planned"
STATE_SPLIT = "split"
STATE_TRANSFERRED = "transferred"
STATE_FAILED = "failed"
CREDIT_STATES = (STATE_PLANNED, STATE_SPLIT, STATE_TRANSFERRED, STATE_FAILED)


class RunInProgress(Exception):
    """Another run holds the unexpired lock for the same target month."""


@dataclass
class CreditRecord:
    """State record of one original credit for one target month.

    children: list of {"creditId", "accountId", "amount", "transferred"}.
    plan: JSON-serializable plan (stored as a JSON string) or None.
    """

    month: str
    credit_id: str
    state: str
    run_id: str
    plan: Optional[dict] = None
    real_call_started: bool = False
    children: list = field(default_factory=list)
    failed_step: Optional[str] = None
    last_error: Optional[str] = None
    updated_at: int = 0


def _pk(month: str) -> str:
    return f"MONTH#{month}"


def _credit_sk(credit_id: str) -> str:
    return f"CREDIT#{credit_id}"


def _is_conditional_failure(error: ClientError) -> bool:
    return error.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"


def _child_to_item(child: Mapping) -> dict:
    return {
        "M": {
            "creditId": {"S": str(child["creditId"])},
            "accountId": {"S": str(child["accountId"])},
            "amount": {"S": str(child.get("amount", ""))},
            "transferred": {"BOOL": bool(child.get("transferred", False))},
        }
    }


def _child_from_item(item: Mapping) -> dict:
    m = item["M"]
    return {
        "creditId": m["creditId"]["S"],
        "accountId": m["accountId"]["S"],
        "amount": m.get("amount", {}).get("S", ""),
        "transferred": bool(m.get("transferred", {}).get("BOOL", False)),
    }


def record_to_item(record: CreditRecord) -> dict:
    """DynamoDB low-level item for a CreditRecord."""
    item = {
        "pk": {"S": _pk(record.month)},
        "sk": {"S": _credit_sk(record.credit_id)},
        "state": {"S": record.state},
        "run_id": {"S": record.run_id},
        "real_call_started": {"BOOL": bool(record.real_call_started)},
        "children": {"L": [_child_to_item(c) for c in record.children]},
        "updated_at": {"N": str(int(record.updated_at))},
    }
    if record.plan is not None:
        item["plan"] = {"S": json.dumps(record.plan, sort_keys=True)}
    if record.failed_step is not None:
        item["failed_step"] = {"S": record.failed_step}
    if record.last_error is not None:
        item["last_error"] = {"S": record.last_error}
    return item


def record_from_item(item: Mapping) -> CreditRecord:
    """CreditRecord from a DynamoDB low-level item."""
    pk = item["pk"]["S"]
    sk = item["sk"]["S"]
    plan = item.get("plan", {}).get("S")
    return CreditRecord(
        month=pk[len("MONTH#"):],
        credit_id=sk[len("CREDIT#"):],
        state=item["state"]["S"],
        run_id=item["run_id"]["S"],
        plan=json.loads(plan) if plan else None,
        real_call_started=bool(item.get("real_call_started", {}).get("BOOL", False)),
        children=[_child_from_item(c) for c in item.get("children", {}).get("L", [])],
        failed_step=item.get("failed_step", {}).get("S"),
        last_error=item.get("last_error", {}).get("S"),
        updated_at=int(item.get("updated_at", {}).get("N", "0")),
    )


def find_child_credit_owner(records: Iterable[CreditRecord], credit_id: str) -> Optional[CreditRecord]:
    """The record whose children list `credit_id`, or None (Requirement 9.3)."""
    for record in records:
        if any(child.get("creditId") == credit_id for child in record.children):
            return record
    return None


def child_credit_ids(records: Iterable[CreditRecord]) -> set:
    """All child credit IDs listed by the records of a month (Requirement 9.3)."""
    return {child["creditId"] for record in records for child in record.children}


class StateStore:
    """DynamoDB state and run lock. `client` is a low-level boto3 DynamoDB client
    (attribute-value types), so tests can use Stubber or a fake."""

    def __init__(self, client, table_name: str):
        self._client = client
        self._table = table_name

    def acquire_lock(self, month: str, run_id: str, now: int, ttl_seconds: int = LOCK_TTL_SECONDS) -> None:
        """Take the month lock if none exists or the existing one has expired.

        Raises RunInProgress when an unexpired lock is held."""
        try:
            self._client.put_item(
                TableName=self._table,
                Item={
                    "pk": {"S": _pk(month)},
                    "sk": {"S": LOCK_SK},
                    "run_id": {"S": run_id},
                    "expires_at": {"N": str(int(now) + int(ttl_seconds))},
                },
                ConditionExpression="attribute_not_exists(pk) OR expires_at < :now",
                ExpressionAttributeValues={":now": {"N": str(int(now))}},
            )
        except ClientError as error:
            if _is_conditional_failure(error):
                raise RunInProgress("a run is already in progress for " + month) from error
            raise

    def release_lock(self, month: str, run_id: str) -> None:
        """Delete the lock only when this run still owns it."""
        try:
            self._client.delete_item(
                TableName=self._table,
                Key={"pk": {"S": _pk(month)}, "sk": {"S": LOCK_SK}},
                ConditionExpression="run_id = :rid",
                ExpressionAttributeValues={":rid": {"S": run_id}},
            )
        except ClientError as error:
            if not _is_conditional_failure(error):
                raise
            # Lock already gone or owned by another run: nothing to release.

    def load_month(self, month: str) -> list:
        """All credit records of a month (one Query on pk, following pages)."""
        params = {
            "TableName": self._table,
            "KeyConditionExpression": "pk = :pk AND begins_with(sk, :prefix)",
            "ExpressionAttributeValues": {":pk": {"S": _pk(month)}, ":prefix": {"S": "CREDIT#"}},
            "ConsistentRead": True,
        }
        records = []
        while True:
            response = self._client.query(**params)
            for item in response.get("Items", []):
                records.append(record_from_item(item))
            last_key = response.get("LastEvaluatedKey")
            if not last_key:
                break
            params["ExclusiveStartKey"] = last_key
        return records

    def put_state(self, record: CreditRecord) -> None:
        """Write (replace) the record of a credit."""
        self._client.put_item(TableName=self._table, Item=record_to_item(record))

    def mark_child_transferred(self, month: str, credit_id: str, child_credit_id: str, now: int) -> None:
        """Set transferred = true on one child of the original credit's record."""
        key = {"pk": {"S": _pk(month)}, "sk": {"S": _credit_sk(credit_id)}}
        response = self._client.get_item(TableName=self._table, Key=key, ConsistentRead=True)
        item = response.get("Item")
        if not item:
            raise KeyError(f"no state record for credit {credit_id} in {month}")
        children = record_from_item(item).children
        for index, child in enumerate(children):
            if child["creditId"] == child_credit_id:
                break
        else:
            raise KeyError(f"credit {child_credit_id} is not a child of {credit_id}")
        self._client.update_item(
            TableName=self._table,
            Key=key,
            UpdateExpression=f"SET #c[{index}].#t = :true, #u = :now",
            ConditionExpression=f"#c[{index}].creditId = :cid",
            ExpressionAttributeNames={"#c": "children", "#t": "transferred", "#u": "updated_at"},
            ExpressionAttributeValues={
                ":true": {"BOOL": True},
                ":cid": {"S": child_credit_id},
                ":now": {"N": str(int(now))},
            },
        )


# ---------------------------------------------------------------------------
# Per-credit processing (Requirements 1.7, 1.8, 5, 6, 7, 8.3, 8.4, 9.1 to 9.4, 9.6, 9.7)
# ---------------------------------------------------------------------------
import time

from allocation import (
    AllocationPlan,
    InvalidBalanceError,
    MIN_PORTION,
    PORTION_LIMIT,
    Portion,
    SkippedAccount,
    compute_allocation,
)

# CreditResult.status values.
RESULT_PLANNED = "planned"  # DRY_RUN: plan validated by dry runs, nothing changed
RESULT_NO_CHANGE = "no_change"  # plan kind "none": nothing to do
RESULT_SKIPPED = "skipped"
RESULT_FAILED = "failed"
RESULT_TRANSFERRED = "transferred"  # everything done
RESULT_PENDING = "pending manual action"  # split done, at least one transfer failed

OUT_OF_SYNC_NOTE = "state store out of sync, manual reconciliation required"


@dataclass
class ChildOutcome:
    """One child credit (or the whole credit for a whole-credit transfer).

    is_remainder: the Credit_Owner's Remainder child, which needs no transfer.
    transfer: "done", "pending manual action", "not needed", or "not attempted".
    """

    credit_id: str
    account_id: str
    amount: str
    is_remainder: bool = False
    transferred: bool = False
    transfer: str = "not attempted"
    error: Optional[str] = None


@dataclass
class CreditResult:
    """Outcome of process_credit for one original credit.

    store_failed: a state write failed. The handler must make no further real
        call, stop processing credits, and exit non-zero (Requirement 9.6).
    out_of_sync: the failed write followed a successful real call
        (Requirement 9.7); out_of_sync_note, operation and child IDs name it.
    attempts: number of attempts of the failing call (split failures).
    """

    credit_id: str
    status: str
    balance: Decimal
    run_mode: str = RUN_MODE_DRY_RUN
    plan: Optional[AllocationPlan] = None
    state: Optional[str] = None
    parent_credit_id: Optional[str] = None
    children: list = field(default_factory=list)
    failed_step: Optional[str] = None
    failed_destination: Optional[str] = None
    error: Optional[str] = None
    attempts: Optional[int] = None
    reason: Optional[str] = None
    earlier_run_id: Optional[str] = None
    transfers_succeeded: int = 0
    transfers_pending: int = 0
    store_failed: bool = False
    store_error: Optional[str] = None
    out_of_sync: bool = False
    out_of_sync_operation: Optional[str] = None
    out_of_sync_note: Optional[str] = None
    split_performed: bool = False

    @property
    def step_results(self) -> list:
        """One bool per real step (split, each transfer), for run_status."""
        steps: list[bool] = []
        if self.status == RESULT_FAILED:
            steps.append(False)
        steps.extend([True] * self.transfers_succeeded)
        steps.extend([False] * self.transfers_pending)
        return steps

    def to_csv_input(self, description: str, usage: dict, usage_delta: Decimal) -> CreditCsvInput:
        """Input for build_csv_rows. Needs a plan (None only after a resume
        from a record without a stored plan)."""
        transfer_status = None
        if self.plan is not None and self.plan.kind == "transfer" and self.run_mode == RUN_MODE_EXECUTE:
            if self.status == RESULT_TRANSFERRED:
                transfer_status = STATUS_TRANSFERRED
            elif self.failed_step == "transfer":
                transfer_status = STATUS_PENDING
        return CreditCsvInput(
            credit_id=self.credit_id,
            description=description,
            balance=self.balance,
            plan=self.plan,
            usage=usage,
            usage_delta=usage_delta,
            run_mode=self.run_mode,
            failed_step=self.failed_step if self.status in (RESULT_FAILED, RESULT_PENDING) else None,
            children=tuple(ChildResult(c.credit_id, c.transferred) for c in self.children),
            transfer_status=transfer_status,
        )


def plan_to_dict(plan: AllocationPlan) -> dict:
    """JSON-safe form of a plan (Decimals as strings) for the state record."""
    return {
        "kind": plan.kind,
        "portions": [
            {"accountId": p.account_id, "amount": format_amount(p.amount), "isRemainder": p.is_remainder}
            for p in plan.portions
        ],
        "transferTo": plan.transfer_to,
        "reason": plan.reason,
        "skipped": [
            {"accountId": s.account_id, "usageCost": str(s.usage_cost), "reason": s.reason}
            for s in plan.skipped
        ],
        "remainderKept": format_amount(plan.remainder_kept),
        "coveredUsageShare": str(plan.covered_usage_share),
    }


def plan_from_dict(data: Mapping) -> AllocationPlan:
    """Inverse of plan_to_dict (above_projected is a report detail and is not stored)."""
    return AllocationPlan(
        kind=data["kind"],
        portions=tuple(
            Portion(p["accountId"], Decimal(p["amount"]), bool(p.get("isRemainder", False)))
            for p in data.get("portions", [])
        ),
        transfer_to=data.get("transferTo"),
        reason=data.get("reason"),
        skipped=tuple(
            SkippedAccount(s["accountId"], Decimal(s["usageCost"]), s["reason"])
            for s in data.get("skipped", [])
        ),
        remainder_kept=Decimal(data.get("remainderKept", "0.00")),
        covered_usage_share=Decimal(data.get("coveredUsageShare", "0")),
    )


def _error_text(error: BaseException) -> str:
    """Short error text without the raw exception object (no secrets or tracebacks)."""
    if isinstance(error, ClientError):
        info = error.response.get("Error", {})
        return f"{info.get('Code', 'Error')}: {info.get('Message', '')}".strip()
    return f"{type(error).__name__}: {error}"


def _attempts(error: BaseException) -> int:
    """Number of attempts made by botocore (retries + 1) for a failed call."""
    if isinstance(error, ClientError):
        return int(error.response.get("ResponseMetadata", {}).get("RetryAttempts", 0)) + 1
    return 1


def _is_token_replay(error: BaseException) -> bool:
    """A conflict that says the same client token was already processed.

    The botocore model documents that a retry with the same token and
    parameters simply succeeds (no error shape), so this is only a defensive
    check for a ConflictException that mentions the token or idempotency. A
    ValidationException (same token, different parameters) is a real error.
    """
    if not isinstance(error, ClientError):
        return False
    info = error.response.get("Error", {})
    text = str(info.get("Message", "")).lower()
    return info.get("Code") == "ConflictException" and ("token" in text or "idempoten" in text)


def process_credit(
    billing,
    store,
    credit: Credit,
    usage: Mapping,
    *,
    run_id: str,
    run_mode: str,
    month: str,
    today: date,
    usage_delta: Decimal,
    max_accounts: int,
    records: Iterable = (),
    now: Optional[int] = None,
) -> CreditResult:
    """Process one DevOps_Agent_Credit (design.md, "Processing one credit").

    billing: Billing client (split_credit, transfer_credit). store: StateStore
    (put_state, mark_child_transferred). usage: account ID -> Usage_Cost.
    records: CreditRecords of the target month loaded at run start.
    DRY_RUN makes no real call and no state write. Never raises for AWS or
    state errors; they are reported in the CreditResult.
    """
    now = int(time.time()) if now is None else int(now)
    records = list(records)
    balance = credit.available_balance
    result = CreditResult(credit_id=credit.credit_id, status=RESULT_FAILED, balance=balance, run_mode=run_mode)
    execute = run_mode == RUN_MODE_EXECUTE
    run_key = f"{month}-{credit.credit_id}"

    # Requirement 9.3: skip child credits and completed credits.
    parent = find_child_credit_owner(records, credit.credit_id)
    if parent is not None:
        result.status = RESULT_SKIPPED
        result.reason = f"child credit created by an earlier split of {parent.credit_id}"
        result.earlier_run_id = parent.run_id
        logger.info("credit %s: skipped, %s (run %s)", credit.credit_id, result.reason, parent.run_id)
        return result
    record = next((r for r in records if r.credit_id == credit.credit_id), None)
    if record is not None and record.state == STATE_TRANSFERRED:
        result.status = RESULT_SKIPPED
        result.reason = "already processed for this month"
        result.earlier_run_id = record.run_id
        logger.info("credit %s: skipped, %s (run %s)", credit.credit_id, result.reason, record.run_id)
        return result

    # A real call may already have happened (Requirement 9.4): reuse the stored plan.
    resumed = record is not None and record.real_call_started
    split_done = resumed and record.state in (STATE_SPLIT, STATE_FAILED) and bool(record.children)
    if split_done and not execute:
        result.status = RESULT_SKIPPED
        result.reason = "split done earlier, transfers pending (run EXECUTE to resume)"
        result.earlier_run_id = record.run_id
        logger.info("credit %s: skipped, %s", credit.credit_id, result.reason)
        return result

    logger.info(
        "credit %s: balance %s, %s%s", credit.credit_id, format_amount(balance), run_mode,
        ", resuming with the stored plan" if resumed else "",
    )

    # Plan (Requirement 1.8: recomputed unless a real call was already started).
    try:
        if resumed:
            if not record.plan:
                raise ValueError("stored plan is missing; manual reconciliation required")
            plan = plan_from_dict(record.plan)
        else:
            plan = compute_allocation(
                balance, credit.account_id, dict(usage), usage_delta, PORTION_LIMIT, max_accounts, MIN_PORTION
            )
    except (InvalidBalanceError, KeyError, ValueError, InvalidOperation) as error:
        result.failed_step = "plan"
        result.error = _error_text(error)
        logger.error("credit %s: plan failed: %s", credit.credit_id, scrub_text(result.error))
        if execute:
            _put(store, result, _record(month, credit, STATE_FAILED, run_id, now, None, False, [], "plan", result.error))
        return result
    result.plan = plan

    if plan.kind == "none":
        result.status = RESULT_NO_CHANGE
        result.reason = plan.reason
        logger.info("credit %s: no change, %s", credit.credit_id, plan.reason)
        return result

    owner = credit.account_id
    if plan.kind == "split":
        destinations = list(dict.fromkeys(p.account_id for p in plan.portions if not p.is_remainder))
        portions_payload = [
            {"amount": format_amount(p.amount), "description": portion_description(credit.description, p.amount, balance)}
            for p in plan.portions
        ]
    else:
        destinations = [plan.transfer_to]
        portions_payload = []
    plan_json = plan_to_dict(plan)
    if plan.kind == "split":
        logger.info("credit %s: plan split into %d portions", credit.credit_id, len(plan.portions))
    else:
        logger.info("credit %s: plan whole transfer to %s", credit.credit_id, plan.transfer_to)

    if execute and not resumed:
        if not _put(store, result, _record(month, credit, STATE_PLANNED, run_id, now, plan_json, False, [], None, None)):
            return result

    # Dry runs (Requirement 5); not repeated once a real call has started, because
    # a split credit can no longer be dry-run.
    if not resumed:
        if plan.kind == "split":
            try:
                billing.split_credit(creditId=credit.credit_id, portions=portions_payload, dryRun=True)
            except Exception as error:  # noqa: BLE001 - reported, not raised
                return _fail_dry_run(store, result, credit, month, run_id, now, plan_json, execute, None, error)
        for destination in destinations:
            try:
                billing.transfer_credit(creditId=credit.credit_id, destinationAccountId=destination, dryRun=True)
            except Exception as error:  # noqa: BLE001
                return _fail_dry_run(store, result, credit, month, run_id, now, plan_json, execute, destination, error)

    if not resumed:
        logger.info("credit %s: dry runs passed", credit.credit_id)
    if not execute:
        result.status = RESULT_PLANNED
        return result

    # Real calls. Set real_call_started first so the plan is reused from now on.
    children: list = [dict(c) for c in record.children] if split_done else []
    if not resumed:
        if not _put(store, result, _record(month, credit, STATE_PLANNED, run_id, now, plan_json, True, [], None, None)):
            return result

    if plan.kind == "transfer":
        return _real_whole_transfer(billing, store, credit, result, month, run_id, run_key, now, plan_json, plan)

    if not split_done:
        token = client_token("split", run_key, credit.credit_id)
        logger.info("credit %s: split_credit into %d portions", credit.credit_id, len(portions_payload))
        try:
            response = billing.split_credit(
                creditId=credit.credit_id, portions=portions_payload, clientToken=token, dryRun=False
            )
        except Exception as error:  # noqa: BLE001
            result.failed_step = "split"
            result.error = _error_text(error)
            result.attempts = _attempts(error)
            logger.error(
                "credit %s: split failed after %d attempts: %s", credit.credit_id, result.attempts, scrub_text(result.error)
            )
            _put(store, result, _record(month, credit, STATE_FAILED, run_id, now, plan_json, True, [], "split", result.error))
            return result
        result.split_performed = True
        result.parent_credit_id = response.get("parentCreditId", credit.credit_id)
        child_ids = [c.get("creditId") for c in response.get("childCredits", [])]
        if len(child_ids) != len(plan.portions) or not all(child_ids):
            result.failed_step = "split"
            result.error = (
                f"split response had {len(child_ids)} child credits for {len(plan.portions)} portions; "
                "manual reconciliation required"
            )
            result.attempts = 1
            logger.error("credit %s: %s", credit.credit_id, result.error)
            result.children = [ChildOutcome(str(i), "", "") for i in child_ids if i]
            _put(store, result, _record(month, credit, STATE_FAILED, run_id, now, plan_json, True, [], "split", result.error))
            return result
        children = [
            {
                "creditId": child_id,
                "accountId": portion.account_id,
                "amount": format_amount(portion.amount),
                "transferred": False,
            }
            for child_id, portion in zip(child_ids, plan.portions)
        ]
        logger.info("credit %s: split done, child credits %s", credit.credit_id, ", ".join(child_ids))
        result.children = [
            ChildOutcome(c["creditId"], c["accountId"], c["amount"], c["accountId"] == owner) for c in children
        ]
        if not _put(store, result, _record(month, credit, STATE_SPLIT, run_id, now, plan_json, True, children, None, None),
                    after_call="split"):
            return result
    else:
        result.parent_credit_id = credit.credit_id

    return _real_transfers(billing, store, credit, result, month, run_id, run_key, now, plan_json, children)


def _record(month, credit, state, run_id, now, plan_json, started, children, failed_step, last_error) -> CreditRecord:
    return CreditRecord(
        month=month,
        credit_id=credit.credit_id,
        state=state,
        run_id=run_id,
        plan=plan_json,
        real_call_started=started,
        children=children,
        failed_step=failed_step,
        last_error=last_error,
        updated_at=now,
    )


def _put(store, result: CreditResult, record: CreditRecord, after_call: Optional[str] = None) -> bool:
    """Write a state record. On failure set store_failed (and the out-of-sync
    marking when a real call came before), and return False."""
    try:
        store.put_state(record)
        return True
    except Exception as error:  # noqa: BLE001
        _mark_store_failure(result, error, after_call)
        return False


def _mark_store_failure(result: CreditResult, error: BaseException, after_call: Optional[str]) -> None:
    logger.error(
        "credit %s: state store write failed%s: %s", result.credit_id,
        f" after {after_call}, manual reconciliation required" if after_call else "", scrub_text(_error_text(error)),
    )
    result.store_failed = True
    result.store_error = _error_text(error)
    result.status = RESULT_FAILED
    if after_call:
        result.out_of_sync = True
        result.out_of_sync_operation = after_call
        result.out_of_sync_note = OUT_OF_SYNC_NOTE
        result.failed_step = result.failed_step or after_call
    else:
        result.failed_step = result.failed_step or "state"
    result.error = result.error or result.store_error


def _fail_dry_run(store, result, credit, month, run_id, now, plan_json, execute, destination, error) -> CreditResult:
    result.status = RESULT_FAILED
    result.failed_step = "dry_run"
    result.failed_destination = destination
    result.error = _error_text(error)
    logger.error(
        "credit %s: %s dry run failed%s: %s", credit.credit_id, "transfer" if destination else "split",
        f" for {destination}" if destination else "", scrub_text(result.error),
    )
    if execute:
        _put(store, result, _record(month, credit, STATE_FAILED, run_id, now, plan_json, False, [], "dry_run", result.error))
        result.status = RESULT_FAILED
    return result


def _real_whole_transfer(billing, store, credit, result, month, run_id, run_key, now, plan_json, plan) -> CreditResult:
    destination = plan.transfer_to
    child = ChildOutcome(credit.credit_id, destination, format_amount(credit.available_balance))
    result.children = [child]
    logger.info("credit %s: transfer_credit to %s", credit.credit_id, destination)
    try:
        billing.transfer_credit(
            creditId=credit.credit_id,
            destinationAccountId=destination,
            clientToken=client_token("transfer", run_key, credit.credit_id),
            dryRun=False,
        )
    except Exception as error:  # noqa: BLE001
        if not _is_token_replay(error):
            child.transfer = STATUS_PENDING
            child.error = _error_text(error)
            logger.error(
                "credit %s: transfer to %s failed, pending manual action: %s", credit.credit_id, destination,
                scrub_text(child.error),
            )
            result.status = RESULT_PENDING
            result.failed_step = "transfer"
            result.failed_destination = destination
            result.error = child.error
            result.transfers_pending = 1
            _put(store, result, _record(month, credit, STATE_FAILED, run_id, now, plan_json, True, [], "transfer", child.error))
            if not result.store_failed:
                result.status = RESULT_PENDING
            return result
    child.transferred = True
    child.transfer = "done"
    logger.info("credit %s: transferred to %s", credit.credit_id, destination)
    result.transfers_succeeded = 1
    result.status = RESULT_TRANSFERRED
    result.state = STATE_TRANSFERRED
    _put(store, result, _record(month, credit, STATE_TRANSFERRED, run_id, now, plan_json, True, [], None, None),
         after_call="transfer")
    return result


def _real_transfers(billing, store, credit, result, month, run_id, run_key, now, plan_json, children) -> CreditResult:
    """Transfer every child that is not the owner's Remainder and not yet transferred."""
    owner = credit.account_id
    outcomes = []
    for child in children:
        is_remainder = child["accountId"] == owner
        outcomes.append(
            ChildOutcome(
                child["creditId"],
                child["accountId"],
                child["amount"],
                is_remainder,
                bool(child.get("transferred")),
                "not needed" if is_remainder else ("done" if child.get("transferred") else "not attempted"),
            )
        )
    result.children = outcomes
    for outcome in outcomes:
        if outcome.is_remainder or outcome.transferred:
            continue
        logger.info("credit %s: transfer_credit %s to %s", credit.credit_id, outcome.credit_id, outcome.account_id)
        try:
            billing.transfer_credit(
                creditId=outcome.credit_id,
                destinationAccountId=outcome.account_id,
                clientToken=client_token("transfer", run_key, outcome.credit_id),
                dryRun=False,
            )
        except Exception as error:  # noqa: BLE001
            if not _is_token_replay(error):
                outcome.transfer = STATUS_PENDING
                outcome.error = _error_text(error)
                logger.error(
                    "credit %s: transfer of %s to %s failed, pending manual action: %s", credit.credit_id,
                    outcome.credit_id, outcome.account_id, scrub_text(outcome.error),
                )
                result.transfers_pending += 1
                continue
        outcome.transferred = True
        outcome.transfer = "done"
        logger.info("credit %s: transferred %s to %s", credit.credit_id, outcome.credit_id, outcome.account_id)
        result.transfers_succeeded += 1
        try:
            store.mark_child_transferred(month, credit.credit_id, outcome.credit_id, now)
        except Exception as error:  # noqa: BLE001
            _mark_store_failure(result, error, "transfer")
            result.out_of_sync_note = f"{OUT_OF_SYNC_NOTE} (transfer of {outcome.credit_id} to {outcome.account_id})"
            return result

    pending = [o for o in outcomes if not o.is_remainder and not o.transferred]
    for index, child in enumerate(children):
        child["transferred"] = outcomes[index].transferred
    if pending:
        first = pending[0]
        result.status = RESULT_PENDING
        result.failed_step = "transfer"
        result.failed_destination = first.account_id
        result.error = first.error
        result.state = STATE_FAILED
        final = _record(month, credit, STATE_FAILED, run_id, now, plan_json, True, children, "transfer", first.error)
    else:
        result.status = RESULT_TRANSFERRED
        result.state = STATE_TRANSFERRED
        final = _record(month, credit, STATE_TRANSFERRED, run_id, now, plan_json, True, children, None, None)
    _put(store, result, final, after_call="transfer")
    return result


# ---------------------------------------------------------------------------
# Run_Report, CSV upload and summary notification (Requirements 8.5 to 8.9, 10.4)
# ---------------------------------------------------------------------------

REPORT_NOTES = (
    "A split cancels the original credit and issues new credit IDs, so budgets or alerts "
    "that refer to the original credit ID must be updated.",
    "A transfer removes the credit-level sharing preference of the transferred credit.",
)

_SAFE_PART = re.compile(r"[A-Za-z0-9-]+")
_REDACTED = "[redacted]"
_MAX_TEXT = 500
_MAX_LISTED_FAILURES = 50
_SECRET_PATTERNS = (
    re.compile(r"\b(?:AKIA|ASIA|AIDA|AROA)[A-Z0-9]{16}\b"),
    re.compile(
        r"(?i)\b(secret[\w-]*|access[_ -]?key[\w-]*|session[_ -]?token|security[_ -]?token"
        r"|token|password|authorization|credentials?)\b(\s*[=:]\s*)\S+"
    ),
    re.compile(r"\b[A-Za-z0-9/+=]{40,}\b"),
)


def scrub_text(value) -> str:
    """Text safe for logs, reports and messages (Requirement 10.4).

    Removes access key IDs, `secret/token/password/...: value` pairs and long
    base64-like strings, and shortens the text. Never receives or returns an
    exception object."""
    text = "" if value is None else str(value)
    text = _SECRET_PATTERNS[0].sub(_REDACTED, text)
    text = _SECRET_PATTERNS[1].sub(lambda m: f"{m.group(1)}{m.group(2)}{_REDACTED}", text)
    text = _SECRET_PATTERNS[2].sub(_REDACTED, text)
    return text if len(text) <= _MAX_TEXT else text[: _MAX_TEXT - 3] + "..."


def report_key(target_month: str, run_id: str, extension: str = "json") -> str:
    """S3 key `reports/<target month>/<run_id>.<extension>` (JSON and CSV share the prefix)."""
    if not _MONTH_PATTERN.fullmatch(target_month or ""):
        raise ValueError("invalid target month for the report key")
    if not _SAFE_PART.fullmatch(run_id or ""):
        raise ValueError("invalid run ID for the report key")
    if extension not in ("json", "csv"):
        raise ValueError("invalid report extension")
    return f"reports/{target_month}/{run_id}.{extension}"


def _plan_report(plan: Optional[AllocationPlan]) -> Optional[dict]:
    if plan is None:
        return None
    data = plan_to_dict(plan)
    data["skipped"] = [
        {"accountId": s.account_id, "usageCost": format_amount(s.usage_cost), "reason": s.reason}
        for s in plan.skipped
    ]
    data["aboveProjected"] = [
        {
            "accountId": a.account_id,
            "flag": "above projected usage",
            "portion": format_amount(a.portion),
            "projectedUsage": format_amount(a.projected_usage),
            "amountAbove": format_amount(a.amount_above),
            "foldIn": format_amount(a.fold_in),
        }
        for a in plan.above_projected
    ]
    return data


def _child_report(child: ChildOutcome) -> dict:
    data = {
        "creditId": child.credit_id,
        "accountId": child.account_id,
        "amount": child.amount,
        "transfer": child.transfer,
    }
    if child.error:
        data["error"] = scrub_text(child.error)
    return data


def _result_errors(result: CreditResult) -> list:
    """Failed steps of one credit as report error entries."""
    errors: list[dict] = []
    if result.status == RESULT_FAILED:
        entry = {
            "step": result.failed_step or "credit",
            "creditId": result.credit_id,
            "error": scrub_text(result.error),
        }
        if result.failed_destination:
            entry["destinationAccountId"] = result.failed_destination
        if result.attempts is not None:
            entry["attempts"] = result.attempts
        if result.out_of_sync:
            entry["note"] = scrub_text(result.out_of_sync_note)
            entry["operation"] = result.out_of_sync_operation
            entry["childCreditIds"] = [c.credit_id for c in result.children]
        errors.append(entry)
    for child in result.children:
        if child.transfer == STATUS_PENDING:
            errors.append(
                {
                    "step": "transfer",
                    "creditId": result.credit_id,
                    "childCreditId": child.credit_id,
                    "destinationAccountId": child.account_id,
                    "error": scrub_text(child.error),
                    "outcome": STATUS_PENDING,
                }
            )
    return errors


def _iso_utc(value) -> Optional[str]:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return None if value is None else str(value)


def build_report(
    *,
    run_id: str,
    run_mode: str,
    target_month: str,
    window: Optional[tuple],
    cost_data_cutoff,
    usage: Optional[Mapping],
    usage_delta: Decimal,
    credit_results: Iterable,
    run_errors: Iterable = (),
    warnings: Iterable = (),
) -> dict:
    """Run_Report as a JSON-safe dict with every field of Requirement 8.6.

    window: (start, end_exclusive) dates, or None when the run stopped before
        the Usage_Window was known. cost_data_cutoff: datetime (or ISO text).
    run_errors: (step_name, error_text) pairs for run-level failures such as
        get_credits, Cost Explorer, config or the state store. Each counts as
        one failed step for the status.
    All amounts are format_amount strings. Error texts are scrubbed (10.4).
    """
    results = list(credit_results)
    usage = dict(usage or {})
    delta = Decimal(usage_delta)
    errors: list[dict] = [
        {"step": str(step), "error": scrub_text(error)} for step, error in run_errors
    ]
    steps = [False] * len(errors)
    credits: list[dict] = []
    skipped: list[dict] = []
    remainder = Decimal("0")
    succeeded = pending = created = 0

    for result in results:
        steps.extend(result.step_results)
        errors.extend(_result_errors(result))
        succeeded += result.transfers_succeeded
        pending += result.transfers_pending
        if result.status in (RESULT_SKIPPED, RESULT_NO_CHANGE):
            skipped.append(
                {
                    "creditId": result.credit_id,
                    "reason": scrub_text(result.reason),
                    "earlierRunId": result.earlier_run_id,
                }
            )
        if result.status == RESULT_SKIPPED:
            continue
        if result.split_performed:
            created += len(result.children)
        if result.plan is not None and result.status in (RESULT_PLANNED, RESULT_TRANSFERRED, RESULT_PENDING):
            remainder += result.plan.remainder_kept
        credits.append(
            {
                "creditId": result.credit_id,
                "balance": format_amount(result.balance),
                "plan": _plan_report(result.plan),
                "result": {
                    "status": result.status,
                    "state": result.state or result.status,
                    "parentCreditId": result.parent_credit_id,
                    "children": [_child_report(c) for c in result.children],
                },
                "error": scrub_text(result.error) if result.status == RESULT_FAILED else None,
            }
        )

    report = {
        "runId": run_id,
        "runMode": run_mode,
        "targetMonth": target_month,
        "status": run_status(steps),
        "usageWindow": (
            {"start": window[0].isoformat(), "endExclusive": window[1].isoformat()} if window else None
        ),
        "costDataCutoff": _iso_utc(cost_data_cutoff),
        "usage": [
            {
                "accountId": account,
                "usageCost": format_amount(Decimal(cost)),
                "usageDelta": format(delta.normalize(), "f"),
                "projectedUsage": format_amount(_projected_usage(Decimal(cost), delta)),
            }
            for account, cost in sorted(usage.items())
        ],
        "credits": credits,
        "transfers": {"succeeded": succeeded, "pendingManualAction": pending},
        "creditsCreated": created,
        "remainderKept": format_amount(remainder),
        "skippedCredits": skipped,
        "warnings": [scrub_text(w) for w in warnings],
        "errors": errors,
        "notes": list(REPORT_NOTES),
    }
    return report


def _put_object(s3, bucket: str, key: str, body: bytes, content_type: str) -> str:
    """Write one object (bucket default encryption applies) and return its s3:// location."""
    s3.put_object(Bucket=bucket, Key=key, Body=body, ContentType=content_type)
    return f"s3://{bucket}/{key}"


def write_report(s3, bucket: str, report: Mapping) -> str:
    """Write the Run_Report JSON to reports/<month>/<run_id>.json; return its s3:// location."""
    key = report_key(report["targetMonth"], report["runId"], "json")
    body = json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return _put_object(s3, bucket, key, body, "application/json")


def write_csv(s3, bucket: str, rows: list, key: str) -> str:
    """Encode `rows` (or take ready bytes) as CSV and write them to `key`.

    `key` must be the report key with the .csv extension, see report_key().
    Returns the s3:// location."""
    if not key.startswith("reports/") or not key.endswith(".csv"):
        raise ValueError("the CSV key must be reports/<month>/<run_id>.csv")
    body = bytes(rows) if isinstance(rows, (bytes, bytearray)) else encode_csv(rows)
    return _put_object(s3, bucket, key, body, "text/csv; charset=utf-8")


def store_run_outputs(s3, bucket: str, report: dict, csv_rows: list) -> tuple:
    """Write the JSON report, then the CSV (Requirements 8.6, 8.7).

    Returns (report_location, csv_location). Each is None when its write failed.
    A failed CSV write is added to report["errors"] (the status is unchanged)
    and the JSON report is rewritten once under the same key so it records the
    error; a failed rewrite leaves the first JSON in place. A failed JSON write
    is also recorded in report["errors"] and the CSV is still attempted.
    """
    report_location = csv_location = None
    try:
        report_location = write_report(s3, bucket, report)
    except Exception as error:  # noqa: BLE001 - recorded, not raised
        report["errors"].append({"step": "report", "error": scrub_text(_error_text(error))})
    try:
        csv_location = write_csv(s3, bucket, csv_rows, report_key(report["targetMonth"], report["runId"], "csv"))
    except Exception as error:  # noqa: BLE001
        report["errors"].append({"step": "csv", "error": scrub_text(_error_text(error))})
        if report_location is not None:
            try:
                write_report(s3, bucket, report)
            except Exception as error:  # noqa: BLE001 - the notification still reports the error
                logger.error("could not record the CSV error in the JSON report: %s", scrub_text(_error_text(error)))
    return report_location, csv_location


def _failure_line(entry: Mapping) -> str:
    parts = [f"- {entry.get('step', 'unknown')}"]
    for label, field_name in (
        ("credit", "creditId"),
        ("child credit", "childCreditId"),
        ("destination", "destinationAccountId"),
    ):
        if entry.get(field_name):
            parts.append(f"{label} {entry[field_name]}")
    line = ", ".join(parts) + f": {scrub_text(entry.get('error'))}"
    if entry.get("note"):
        line += f" ({scrub_text(entry['note'])}; operation {entry.get('operation')}; child credits " \
                f"{', '.join(entry.get('childCreditIds') or []) or 'none'})"
    return line


def summary_message(report: Mapping, report_location: Optional[str], csv_location: Optional[str]) -> tuple:
    """(subject, message text) of the run summary (Requirement 8.9)."""
    status = report["status"]
    errors = list(report.get("errors", []))
    lines = [
        f"Run status: {status}",
        f"Run mode: {report['runMode']}",
        f"Target month: {report['targetMonth']}",
        f"Credits created: {report.get('creditsCreated', 0)}",
        f"Credits skipped: {len(report.get('skippedCredits', []))}",
        f"Warnings: {len(report.get('warnings', []))}",
        f"Errors: {len(errors)}",
        f"Run_Report: {report_location or 'MISSING (the report could not be written)'}",
        f"CSV file: {csv_location or 'MISSING (the CSV file could not be written)'}",
    ]
    if csv_location is None:
        lines.append("The CSV file is missing; see the errors of the Run_Report.")
    if status != STATUS_SUCCESS and errors:
        lines.append("Failed steps:")
        lines.extend(_failure_line(e) for e in errors[:_MAX_LISTED_FAILURES])
        if len(errors) > _MAX_LISTED_FAILURES:
            lines.append(f"- and {len(errors) - _MAX_LISTED_FAILURES} more (see the Run_Report)")
    elif csv_location is None or report_location is None:
        lines.append("Failed steps:")
        lines.extend(_failure_line(e) for e in errors if e.get("step") in ("csv", "report"))
    subject = f"Ops Agent credit split {status} {report['targetMonth']} ({report['runMode']})"
    return subject[:100], "\n".join(lines)


def publish_summary(
    sns, topic_arn: str, report: Mapping, report_location: Optional[str], csv_location: Optional[str]
) -> str:
    """Publish the one summary notification and return the SNS message ID.

    Names both s3:// locations (or says which one is missing) and, when the
    status is not SUCCESS, each failed step with its error."""
    subject, message = summary_message(report, report_location, csv_location)
    response = sns.publish(TopicArn=topic_arn, Subject=subject, Message=message)
    return response.get("MessageId", "")


# ---------------------------------------------------------------------------
# Lambda handler (Requirements 1.1 to 1.3, 1.5, 2.4, 3.4, 8.2, 8.5, 9.5, 9.6, 11.3)
# ---------------------------------------------------------------------------
import os
import uuid
from typing import Any, Callable

# Test hook: set to a callable (service_name, config) -> client to replace every
# AWS client ("billing", "ce", "dynamodb", "s3", "sns").
CLIENT_FACTORY: Optional[Callable[[str, Config], Any]] = None

# Test hook: returns the current UTC datetime.
_utcnow: Callable[[], datetime] = lambda: datetime.now(timezone.utc)

_FALLBACK_CONFIG = Config("DevOps Agent", "Promotion", "AWSDevOpsAgent", RUN_MODE_DRY_RUN, Decimal("10"), 99, 3, "")


class StateStoreError(RuntimeError):
    """A state store write failed; raised after the report so the invocation exits non-zero."""


def _client(service: str, config: Config):
    if CLIENT_FACTORY is not None:
        return CLIENT_FACTORY(service, config)
    if service == "billing":
        return make_billing_client(config)
    if service == "ce":
        return make_ce_client(config)
    return make_client(service, config)


def _finish(
    *, s3, sns, bucket: Optional[str], topic_arn: Optional[str], report: dict, csv_rows: list
) -> tuple:
    """Write the JSON report and CSV, then publish the one notification."""
    report_location = csv_location = None
    if bucket:
        report_location, csv_location = store_run_outputs(s3, bucket, report, csv_rows)
    else:
        report["errors"].append({"step": "report", "error": "REPORT_BUCKET is not set"})
    if topic_arn:
        try:
            publish_summary(sns, topic_arn, report, report_location, csv_location)
        except Exception as error:  # noqa: BLE001 - logged, the run result stays
            logger.error("notification failed: %s", scrub_text(_error_text(error)))
    return report_location, csv_location


def lambda_handler(event, context):
    """Run one monthly credit split and transfer (design.md, "Run flow").

    Raises ValueError("invalid parameter: <name>") for a bad manual trigger
    (no run), RunInProgress when another run holds the lock, and
    StateStoreError after a state store write failure (after the report and
    notification). Otherwise returns a small summary dict.
    """
    now_dt = _utcnow()
    today = now_dt.date()

    # 1. Trigger. Invalid manual parameters raise before anything else happens.
    trigger = parse_trigger(event, today, os.environ.get("RUN_MODE"))

    run_id = str(uuid.uuid4())
    month = trigger.target_month
    logger.info(
        "run %s: start, %s trigger, month %s, mode %s", run_id, "scheduled" if trigger.scheduled else "manual",
        month, trigger.run_mode,
    )
    bucket = os.environ.get("REPORT_BUCKET") or None
    table = os.environ.get("TABLE_NAME") or None

    # 2. Config. Invalid: report + failure notification, then stop.
    loaded = load_config(os.environ)
    missing = [name for name, value in (("TABLE_NAME", table), ("REPORT_BUCKET", bucket)) if not value]
    if loaded.config is None or missing:
        names = list(loaded.errors) + missing
        base = loaded.config or _FALLBACK_CONFIG
        logger.error("invalid configuration: %s", ", ".join(names))
        report = build_report(
            run_id=run_id,
            run_mode=trigger.run_mode,
            target_month=month,
            window=None,
            cost_data_cutoff=None,
            usage=None,
            usage_delta=base.usage_delta,
            credit_results=[],
            run_errors=[("config", "invalid or missing settings: " + ", ".join(names))],
        )
        try:
            s3 = _client("s3", base) if bucket else None
            sns = _client("sns", base) if loaded.notification_topic_arn else None
        except Exception as error:  # noqa: BLE001
            logger.error("cannot create clients: %s", scrub_text(_error_text(error)))
            s3 = sns = None
        if s3 is None:
            bucket = None
        report_location, csv_location = _finish(
            s3=s3,
            sns=sns,
            bucket=bucket,
            topic_arn=loaded.notification_topic_arn if sns is not None else None,
            report=report,
            csv_rows=[list(CSV_HEADER)],
        )
        return {
            "status": report["status"],
            "runId": run_id,
            "reportLocation": report_location,
            "csvLocation": csv_location,
        }

    config = loaded.config
    run_mode = trigger.run_mode
    execute = run_mode == RUN_MODE_EXECUTE
    window = usage_window(month, today)

    billing = _client("billing", config)
    ce = _client("ce", config)
    store = StateStore(_client("dynamodb", config), table)
    s3 = _client("s3", config)
    sns = _client("sns", config)

    # 3. Lock (EXECUTE only). A held lock raises RunInProgress and nothing else happens.
    locked = False
    if execute:
        try:
            store.acquire_lock(month, run_id, int(time.time()))
        except RunInProgress:
            logger.error("run %s: another run holds the lock for %s, stopping", run_id, month)
            raise
        locked = True
        logger.info("run %s: lock acquired for %s", run_id, month)

    try:
        run_errors: list = []
        results: list = []
        credits: list = []
        usage: dict = {}
        cutoff = None
        store_failure: Optional[str] = None

        # 4. Credits and usage. A failure ends the processing with status FAILED, no credit changes.
        try:
            management_account = account_id_from_arn(context.invoked_function_arn)
            credits = get_eligible_credits(billing, management_account, today, config)
            logger.info("run %s: %d eligible credits", run_id, len(credits))
        except Exception as error:  # noqa: BLE001
            logger.error("run %s: get_credits failed: %s", run_id, scrub_text(_error_text(error)))
            run_errors.append(("get_credits", _error_text(error)))
        if not run_errors:
            try:
                usage = get_usage(ce, window, config)
                cutoff = _utcnow()
                logger.info(
                    "run %s: usage for %d accounts, window %s to %s (exclusive)", run_id, len(usage), window[0], window[1]
                )
            except Exception as error:  # noqa: BLE001
                logger.error("run %s: Cost Explorer failed: %s", run_id, scrub_text(_error_text(error)))
                run_errors.append(("cost_explorer", _error_text(error)))

        # 5. State of the month, then each credit.
        records: list = []
        if not run_errors:
            try:
                records = store.load_month(month)
                logger.info("run %s: %d state records for %s", run_id, len(records), month)
            except Exception as error:  # noqa: BLE001
                logger.error("run %s: state store read failed: %s", run_id, scrub_text(_error_text(error)))
                run_errors.append(("state_store", _error_text(error)))
        if not run_errors:
            for credit in credits:
                result = process_credit(
                    billing,
                    store,
                    credit,
                    usage,
                    run_id=run_id,
                    run_mode=run_mode,
                    month=month,
                    today=today,
                    usage_delta=config.usage_delta,
                    max_accounts=config.max_accounts,
                    records=records,
                )
                results.append(result)
                logger.info("credit %s: result %s", credit.credit_id, result.status)
                if result.store_failed:
                    logger.error("run %s: stopping after a state store failure", run_id)
                    store_failure = result.store_error or "state store write failed"
                    break  # no further real call after a state store failure

        # 6. Always one report, one CSV and one notification.
        report = build_report(
            run_id=run_id,
            run_mode=run_mode,
            target_month=month,
            window=window,
            cost_data_cutoff=cutoff,
            usage=usage,
            usage_delta=config.usage_delta,
            credit_results=results,
            run_errors=run_errors,
        )
        descriptions = {c.credit_id: c.description for c in credits}
        csv_rows = build_csv_rows(
            r.to_csv_input(descriptions.get(r.credit_id, ""), usage, config.usage_delta)
            for r in results
            if r.plan is not None and r.status != RESULT_SKIPPED
        )
        report_location, csv_location = _finish(
            s3=s3,
            sns=sns,
            bucket=bucket,
            topic_arn=config.notification_topic_arn,
            report=report,
            csv_rows=csv_rows,
        )
        logger.info(
            "run %s: end, status %s, report %s, csv %s", run_id, report["status"], report_location, csv_location
        )
        if store_failure is not None:
            raise StateStoreError(scrub_text(store_failure))
        return {
            "status": report["status"],
            "runId": run_id,
            "runMode": run_mode,
            "targetMonth": month,
            "reportLocation": report_location,
            "csvLocation": csv_location,
        }
    finally:
        if locked:
            try:
                store.release_lock(month, run_id)
                logger.info("run %s: lock released", run_id)
            except Exception as error:  # noqa: BLE001 - the lock expires on its own
                logger.error("could not release the run lock: %s", scrub_text(_error_text(error)))
