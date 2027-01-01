import logging

import pytest

from dokkan_agent.bootstrap.logging_config import configure_logging
from dokkan_agent.domain.agent.budget import BudgetExceeded, RunBudget, RunLimits


def test_configure_logging_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    logger = logging.getLogger('dokkan_agent')
    monkeypatch.setattr(logger, 'handlers', [])
    monkeypatch.setattr(logger, 'propagate', True)
    previous_level = logger.level
    try:
        configure_logging()
        configure_logging()
        count = len(logger.handlers)
        assert count == 1
        assert logger.level == logging.INFO
        assert logger.propagate is False
    finally:
        logger.setLevel(previous_level)


def test_disclosure_budget_reports_total_and_limit() -> None:
    limits = RunLimits(max_disclosure_characters=10)
    budget = RunBudget(limits)
    budget.consume_disclosure(7)
    expected = pytest.raises(BudgetExceeded, match="预计 12 / 上限 10")
    with expected:
        budget.consume_disclosure(5)
