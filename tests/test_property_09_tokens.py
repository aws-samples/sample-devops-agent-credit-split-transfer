"""Property 9: Client tokens are deterministic and distinct.

**Validates: Requirements 6.3, 7.3**

For any operation, run key and credit ID, client_token returns the same value on
every call, matches [a-zA-Z0-9-]+ and is 32 characters long. Different credit IDs
or operations give different tokens.
"""

import re

from hypothesis import given, settings, strategies as st

from devops_agent_credit_split import client_token

_TOKEN_RE = re.compile(r"[a-zA-Z0-9-]+")

_operations = st.sampled_from(["delete", "create", "transfer", "update"]) | st.text(
    alphabet=st.characters(min_codepoint=33, max_codepoint=126, blacklist_characters="|"),
    min_size=1,
    max_size=20,
)
_run_keys = st.text(
    alphabet=st.characters(min_codepoint=33, max_codepoint=126, blacklist_characters="|"),
    min_size=1,
    max_size=40,
)
_credit_ids = st.text(
    alphabet=st.characters(min_codepoint=33, max_codepoint=126, blacklist_characters="|"),
    min_size=1,
    max_size=40,
)


@settings(max_examples=200, deadline=None)
@given(op=_operations, run_key=_run_keys, credit_id=_credit_ids)
def test_token_is_deterministic_and_well_formed(op, run_key, credit_id):
    first = client_token(op, run_key, credit_id)
    second = client_token(op, run_key, credit_id)

    assert first == second
    assert len(first) == 32
    assert _TOKEN_RE.fullmatch(first)


@settings(max_examples=200, deadline=None)
@given(op=_operations, run_key=_run_keys, id_a=_credit_ids, id_b=_credit_ids)
def test_different_credit_ids_give_different_tokens(op, run_key, id_a, id_b):
    if id_a == id_b:
        return
    assert client_token(op, run_key, id_a) != client_token(op, run_key, id_b)


@settings(max_examples=200, deadline=None)
@given(op_a=_operations, op_b=_operations, run_key=_run_keys, credit_id=_credit_ids)
def test_different_operations_give_different_tokens(op_a, op_b, run_key, credit_id):
    if op_a == op_b:
        return
    assert client_token(op_a, run_key, credit_id) != client_token(op_b, run_key, credit_id)
