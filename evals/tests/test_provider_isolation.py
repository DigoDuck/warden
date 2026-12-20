"""The eval suite must never start a paid provider, whatever the owner's .env says.

Running `pytest evals/tests` from the repository root never loads backend/tests/conftest.py, so
evals/tests/conftest.py pins the same variables. This pins the pins.
"""

import os

from warden.config import get_settings


def test_the_evals_suite_never_sees_a_real_provider() -> None:
    assert os.environ.get("WARDEN_PROVIDER") == "fake"
    assert os.environ.get("ANTHROPIC_API_KEY") == ""
    assert os.environ.get("WARDEN_DAILY_SPEND_CAP_USD") == "1000000"
    assert get_settings().warden_provider == "fake"
