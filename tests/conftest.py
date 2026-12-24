"""The suite writes only under pytest's tmp_path: anything new in the checkout's root fails the run."""
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CACHES = {"__pycache__", ".pytest_cache"}


@pytest.fixture(scope="session", autouse=True)
def _checkout_root_untouched():
    before = {p.name for p in ROOT.iterdir()}
    yield
    new = {p.name for p in ROOT.iterdir()} - before - CACHES
    assert not new, f"the test run left {sorted(new)} in {ROOT}"
