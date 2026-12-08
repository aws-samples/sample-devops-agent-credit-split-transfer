"""Property 8: Portion description format.

For any original description (including lengths above 1,024 characters), any
amount, and any balance, the description is at most 1,024 characters, ends with
' - split NN.NN%', and contains no destination account ID. When the original
fits, it is kept as the prefix.

**Validates: Requirements 6.2**
"""
import re
from decimal import ROUND_HALF_UP, Decimal

from hypothesis import assume, given, settings
from hypothesis import strategies as st

from devops_agent_credit_split import portion_description

MAX_LEN = 1024
SUFFIX_RE = re.compile(r" - split \d+\.\d{2}%$")

# Original text: includes lengths above 1,024 and arbitrary unicode.
originals = st.one_of(
    st.text(max_size=200),
    st.text(min_size=1000, max_size=1100),
    st.text(alphabet="ab ", min_size=1010, max_size=1030),
)

balances = st.decimals(
    min_value=Decimal("0.01"),
    max_value=Decimal("1000000"),
    places=6,
    allow_nan=False,
    allow_infinity=False,
)
account_ids = st.from_regex(r"\d{12}", fullmatch=True)


@st.composite
def amount_and_balance(draw):
    balance = draw(balances)
    fraction = draw(st.integers(min_value=1, max_value=1_000_000))
    amount = (balance * fraction / Decimal(1_000_000)).quantize(Decimal("0.000001"))
    assume(amount > 0)
    return amount, balance


def _expected_suffix(amount: Decimal, balance: Decimal) -> str:
    pct = (amount / balance * 100).quantize(Decimal("0.01"), ROUND_HALF_UP)
    return f" - split {pct}%"


@settings(max_examples=300, deadline=None)
@given(originals, amount_and_balance(), account_ids)
def test_description_format(original, ab, account_id):
    amount, balance = ab
    assume(account_id not in original)

    result = portion_description(original, amount, balance)
    suffix = _expected_suffix(amount, balance)

    assert len(result) <= MAX_LEN
    assert SUFFIX_RE.search(result), result
    assert result.endswith(suffix)
    assert account_id not in result

    if len(original) + len(suffix) <= MAX_LEN:
        assert result == original + suffix
    else:
        assert len(result) == MAX_LEN
        assert result[: MAX_LEN - len(suffix)] == original[: MAX_LEN - len(suffix)]


def test_known_values():
    assert portion_description("Credit", Decimal("42.50"), Decimal("100.00")) == "Credit - split 42.50%"
    assert portion_description("", Decimal("100"), Decimal("100")) == " - split 100.00%"
    long = "x" * 2000
    out = portion_description(long, Decimal("1"), Decimal("3"))
    assert len(out) == MAX_LEN and out.endswith(" - split 33.33%")
