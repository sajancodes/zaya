import pytest

from core.execution_policy import TRUST_LOCAL_OWNER, with_trust


@pytest.fixture(autouse=True)
def isolated_test_owner_scope():
    # Each test has a fresh scope, even when another test changes or clears trust.
    with with_trust(TRUST_LOCAL_OWNER):
        yield
