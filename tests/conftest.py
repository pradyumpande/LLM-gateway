import os

# Tests must not export spans to a local Jaeger. Set before app.main is imported
# (it installs tracing at import time). An explicit env var still wins.
os.environ.setdefault("OTEL_ENABLED", "false")

import pytest

from app.guardrails.pii import build_analyzer


@pytest.fixture(scope="session")
def analyzer():
    return build_analyzer()
