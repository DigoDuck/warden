import os

from warden.config import get_settings


def pytest_configure(config):
    # evals/ has no pytest ini of its own (backend's is not found from here), so the marker
    # the backend suite registers in pyproject.toml has to be declared again.
    config.addinivalue_line(
        "markers", "sandbox: needs a working Docker daemon; runs real containers"
    )

    # Same pins as backend/tests/conftest.py, which `pytest evals/tests` never loads. The .env
    # file holds the owner's real provider and key; environment variables beat .env, and the
    # subprocess workers the evals start inherit os.environ, so this keeps the suite on the
    # free provider. The cap is high because the cap is not what these tests are about. The
    # per-task ceiling cannot end a fake-provider task (its usage is zero); it is pinned so
    # that the two lists stay the same.
    os.environ["WARDEN_PROVIDER"] = "fake"
    os.environ["ANTHROPIC_API_KEY"] = ""
    os.environ["OPENAI_API_KEY"] = ""
    os.environ["WARDEN_FALLBACK_PROVIDER"] = ""
    os.environ["WARDEN_CHEAP_MODEL"] = ""
    os.environ["WARDEN_DAILY_SPEND_CAP_USD"] = "1000000"
    os.environ["WARDEN_TASK_MAX_USD"] = "1.00"
    get_settings.cache_clear()
