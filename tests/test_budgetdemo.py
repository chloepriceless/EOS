"""Throwaway test for a trial of the test budget check: nine variants without a reason."""

import pytest


@pytest.mark.parametrize("value", range(9))
def test_nine_variants(value: int) -> None:
    """A value is not negative."""
    assert value >= 0
