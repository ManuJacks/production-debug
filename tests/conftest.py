"""Shared fixtures."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _fresh_rate_limiter():
    """Each test starts with an empty rate-limit window: the suite calls
    tools far faster than the server's per-minute limit allows."""
    try:
        import mcp.server as server
    except Exception:  # tests that never load the server
        yield
        return
    server.RATE_LIMITER = server.RateLimiter(server.DEFAULT_MAX_CALLS_PER_MINUTE)
    yield
