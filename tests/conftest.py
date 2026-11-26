"""Tests run fully offline: deterministic fake LLM and an isolated data directory."""

import os
import tempfile

os.environ["LLM_PROVIDER"] = "fake"
os.environ["KB_DATA_DIR"] = tempfile.mkdtemp(prefix="kb-test-")

import pytest  # noqa: E402

from agent import runner  # noqa: E402
from kb.pipeline.run import run as run_pipeline  # noqa: E402
from sources import mutate  # noqa: E402


@pytest.fixture(autouse=True)
def fresh_world():
    """Every test starts from pristine sources and a freshly ingested KB."""
    mutate.reset()
    runner._graph = None
    run_pipeline()
    yield
