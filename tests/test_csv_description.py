"""Unit tests for portion_description, the Run_Report CSV and format_amount.

Requirements 6.2, 8.7, 12.3.
"""
import csv
import io
from decimal import Decimal

from allocation import AllocationPlan, Portion, SkippedAccount, format_amount
from devops_agent_credit_split import (
    CSV_HEADER,
    ChildResult,
    CreditCsvInput,
    build_csv_rows,
    encode_csv,
    portion_description,
)

OWNER = "000000000000"
A = "111111111111"
B = "222222222222"


def D(value):
    return Decimal(value)


# --- portion_description (6.2) -------------------------------------------


def test_description_two_decimal_percent_no_account_id():
    text = portion_description("Promo credit", D("333.33"), D("1000.00"))
    assert text == "Promo credit - split 33.33%"
    assert A not in text


def test_description_percent_always_two_decimals():
    assert portion_description("x", D("250"), D("1000")) == "x - split 25.00%"


def test_description_long_original_shortened_to_1024():
    text = portion_description("a" * 5000, D("100"), D("300"))
    suffix = " - split 33.33%"
    assert len(text) == 1024
    assert text.endswith(suffix)
    assert text == "a" * (1024 - len(suffix)) + suffix


def test_description_short_original_not_padded():
    text = portion_description("a" * 10, D("1"), D("4"))
    assert text == "a" * 10 + " - split 25.00%"


# --- format_amount (12.3) ------------------------------------------------


def test_format_amount_examples():
    assert format_amount(D("800.003456")) == "800.003456"
    assert format_amount(D("200.12")) == "200.12"
    assert format_amount(D("800.00")) == "800.00"


# --- CSV (8.7) -----------------------------------------------------------


def make_split_plan():
    return AllocationPlan(
        kind="split",
        portions=(
            Portion(A, D("600.00")),
            Portion(OWNER, D("400.00"), is_remainder=True),
        ),
        skipped=(SkippedAccount(B, D("5.50"), "usage below minimum"),),
    )


def make_item(**kw):
    base = dict(
        credit_id="credit-1",
        description="Original",
        balance=D("1000.00"),
        plan=make_split_plan(),
        usage={A: D("100.00")},
        usage_delta=D("10"),
        run_mode="DRY_RUN",
    )
    base.update(kw)
    return CreditCsvInput(**base)


def test_csv_header_has_nine_columns():
    assert len(CSV_HEADER) == 9
    rows = build_csv_rows([make_item()])
    assert rows[0] == CSV_HEADER
    assert all(len(r) == 9 for r in rows)


def test_csv_dry_run_rows():
    rows = build_csv_rows([make_item()])
    assert len(rows) == 4  # header, portion, remainder, skipped
    portion, remainder, skipped = rows[1:]
    assert portion[:3] == ["credit-1", "Original", A]
    assert portion[3] == "100.00"
    assert portion[4] == "110.00"
    assert portion[5] == "600.00"
    assert portion[6] == "60.00"
    assert portion[7] == ""  # new_credit_id empty in DRY_RUN
    assert portion[8] == "planned"
    # Remainder row for the owner
    assert remainder[2] == OWNER
    assert remainder[3:6] == ["0.00", "0.00", "400.00"]
    assert remainder[6] == "40.00"
    assert remainder[7] == ""
    assert remainder[8] == "planned"
    # Dropped account row with its reason
    assert skipped[2] == B
    assert skipped[3] == "5.50"
    assert skipped[5] == "0.00"
    assert skipped[6] == "0.00"
    assert skipped[7] == ""
    assert skipped[8] == "usage below minimum"


def test_csv_execute_fills_new_credit_ids():
    item = make_item(
        run_mode="EXECUTE",
        children=(ChildResult("new-1", True), ChildResult("new-2")),
    )
    portion, remainder, _ = build_csv_rows([item])[1:]
    assert portion[7] == "new-1"
    assert portion[8] == "transferred"
    assert remainder[7] == "new-2"
    assert remainder[8] == "planned"


def test_csv_none_plan_produces_no_rows():
    item = make_item(plan=AllocationPlan(kind="none", reason="no usage"))
    assert build_csv_rows([item]) == [CSV_HEADER]


def test_csv_round_trip_comma_quote_non_ascii():
    description = 'Crédit, "spécial" – 日本語 ✓'
    rows = build_csv_rows([make_item(description=description)])
    data = encode_csv(rows)
    assert not data.startswith(b"\xef\xbb\xbf")
    parsed = list(csv.reader(io.StringIO(data.decode("utf-8"), newline="")))
    assert parsed == rows
    assert parsed[1][1] == description
