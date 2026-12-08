"""Property 10: Run status follows step results.

**Validates: Requirements 8.5**

SUCCESS when no step failed (including the empty list), PARTIAL_FAILURE when
some failed and some succeeded, FAILED when all steps failed.
"""

from hypothesis import given, settings, strategies as st

from devops_agent_credit_split import run_status

steps = st.lists(st.booleans(), max_size=50)


@settings(max_examples=200)
@given(steps)
def test_run_status_follows_step_results(results):
    failed = results.count(False)
    if failed == 0:
        expected = "SUCCESS"
    elif failed == len(results):
        expected = "FAILED"
    else:
        expected = "PARTIAL_FAILURE"
    assert run_status(results) == expected
    # Iterables (not just lists) are accepted.
    assert run_status(iter(results)) == expected
