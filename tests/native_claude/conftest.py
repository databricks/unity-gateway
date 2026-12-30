"""Shared fixtures for the native Claude component tests."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config, items):
    """``UG_NATIVE_SHARD=1/2`` keeps every second test, starting at the first.

    Taking turns shares each group of similar slow tests between the CI jobs.
    """
    if spec := os.environ.get("UG_NATIVE_SHARD"):
        index, total = (int(part) for part in spec.split("/"))
        kept = items[index - 1 :: total]
        config.hook.pytest_deselected(items=[item for item in items if item not in kept])
        items[:] = kept


@pytest.fixture(scope="session")
def native_binary():
    binary = Path(os.environ.get("UCODE_TEST_CLAUDE_BINARY", ""))
    expected = os.environ.get("UCODE_TEST_CLAUDE_VERSION", "")
    assert binary.is_absolute() and binary.is_file() and expected, (
        "Set UCODE_TEST_CLAUDE_BINARY to an absolute executable and UCODE_TEST_CLAUDE_VERSION."
    )
    result = subprocess.run([str(binary), "--version"], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"{expected} (Claude Code)", result.stdout
    return str(binary)
