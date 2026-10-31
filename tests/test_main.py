"""Tests for src.main logging setup."""

import logging

from src.main import configure_logging


def test_httpx_request_logs_suppressed_at_info():
    """httpx logs request URLs at INFO; Telegram URLs contain the bot token."""
    configure_logging("INFO")
    assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)
    assert logging.getLogger("httpx").isEnabledFor(logging.WARNING)


def test_httpx_suppressed_even_at_debug():
    configure_logging("DEBUG")
    assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)
