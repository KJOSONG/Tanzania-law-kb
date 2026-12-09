"""费用台账熔断与业务分层分类器单测。"""

from pathlib import Path

import pytest

from tanzania_law_kb.cost_ledger import (
    BudgetExceededError,
    PRICE_DOCAI_OCR_PER_PAGE,
    PRICE_EMBEDDING_001_BATCH_PER_1M,
    ensure_within_budget,
    get_cost_summary,
    record_cost,
)
from tanzania_law_kb.db import get_connection, init_db
from tanzania_law_kb.official_sources import classify_business_tier


def test_cost_ledger_circuit_breaker(tmp_path: Path):
    db_path = tmp_path / "law.db"
    init_db(db_path)
    with get_connection(db_path) as conn:
        c1 = record_cost(conn, "docai_ocr", "documentai", 1000, "pages", PRICE_DOCAI_OCR_PER_PAGE)
        assert round(c1, 4) == 1.50
        c2 = record_cost(conn, "embedding_batch", "gemini-embedding-001", 2_000_000, "embedding_tokens", PRICE_EMBEDDING_001_BATCH_PER_1M)
        assert round(c2, 4) == 0.24

        summary = get_cost_summary(conn)
        assert round(summary["total_spent_usd"], 4) == 1.74
        assert ensure_within_budget(conn, 10.0) == pytest.approx(1.74)

        with pytest.raises(BudgetExceededError, match="硬熔断"):
            ensure_within_budget(conn, 29.0)


def test_classify_business_tier():
    assert classify_business_tier("Mining Act, 2010", chapter_no="Chapter 123") == "core"
    assert classify_business_tier("Income Tax Act", chapter_no="Chapter 332") == "core"
    assert classify_business_tier("Sugar Industry Act", chapter_no="Chapter 251") == "non_core"
