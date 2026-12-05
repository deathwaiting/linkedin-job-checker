"""Tests for the async blocking-call boundary."""

import asyncio

import pytest

from linkedin_job_checker.async_boundary import run_blocking


def test_run_blocking_returns_and_runs_off_loop():
    result = asyncio.run(run_blocking(lambda: 42))
    assert result == 42


def test_run_blocking_propagates_exceptions_from_fn():
    def boom() -> int:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(run_blocking(boom))
