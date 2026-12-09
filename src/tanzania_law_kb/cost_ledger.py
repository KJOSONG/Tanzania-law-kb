"""实时 API 费用台账与 $30 美元硬熔断风控模块。"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

# 硬预算上限（美元）：累计实耗 + 本次预估超过此值立即熔断停跑
DEFAULT_BUDGET_CAP_USD = 30.00

# 单价表（美元）
PRICE_DOCAI_OCR_PER_PAGE = 0.0015
PRICE_GEMINI_38_BATCH_INPUT_PER_1M = 0.375
PRICE_GEMINI_38_BATCH_OUTPUT_PER_1M = 1.875
PRICE_EMBEDDING_001_BATCH_PER_1M = 0.12


class BudgetExceededError(RuntimeError):
    """当预估或累计 GCP 费用超过硬预算上限时抛出，阻止任何计费调用。"""


COST_LEDGER_SCHEMA = """
CREATE TABLE IF NOT EXISTS api_cost_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    stage TEXT NOT NULL,
    model_or_service TEXT NOT NULL,
    statute_id INTEGER,
    units REAL NOT NULL,
    unit_type TEXT NOT NULL,
    unit_price_usd REAL NOT NULL,
    cost_usd REAL NOT NULL,
    job_ref TEXT,
    created_at TEXT NOT NULL
);
"""


def ensure_cost_ledger_table(conn: sqlite3.Connection) -> None:
    conn.executescript(COST_LEDGER_SCHEMA)


def get_total_spent_usd(conn: sqlite3.Connection) -> float:
    ensure_cost_ledger_table(conn)
    row = conn.execute("SELECT COALESCE(SUM(cost_usd), 0.0) FROM api_cost_ledger").fetchone()
    return float(row[0] or 0.0)


def ensure_within_budget(
    conn: sqlite3.Connection,
    projected_cost_usd: float,
    budget_cap_usd: float = DEFAULT_BUDGET_CAP_USD,
) -> float:
    """检查当前累计实耗 + 本次预估是否低于 $30 硬熔断线，超限立即抛出异常。"""
    spent = get_total_spent_usd(conn)
    if spent + projected_cost_usd > budget_cap_usd:
        raise BudgetExceededError(
            f"触发 $30 硬熔断：历史实耗 ${spent:.4f} + 本次预估 ${projected_cost_usd:.4f} "
            f"> 上限 ${budget_cap_usd:.2f}，已中止云端调用。"
        )
    return spent


def record_cost(
    conn: sqlite3.Connection,
    stage: str,
    model_or_service: str,
    units: float,
    unit_type: str,
    unit_price_usd: float,
    statute_id: int | None = None,
    job_ref: str | None = None,
) -> float:
    """写入一条精确 API 费用流水并返回本次金额（美元）。"""
    ensure_cost_ledger_table(conn)
    if unit_type == "pages":
        cost = float(units) * float(unit_price_usd)
    else:
        cost = (float(units) / 1_000_000.0) * float(unit_price_usd)

    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    conn.execute(
        """
        INSERT INTO api_cost_ledger (
            stage, model_or_service, statute_id, units, unit_type,
            unit_price_usd, cost_usd, job_ref, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            stage,
            model_or_service,
            statute_id,
            float(units),
            unit_type,
            float(unit_price_usd),
            cost,
            job_ref,
            now,
        ),
    )
    conn.commit()
    return cost


def get_cost_summary(
    conn: sqlite3.Connection,
    budget_cap_usd: float = DEFAULT_BUDGET_CAP_USD,
) -> dict[str, Any]:
    """返回费用台账明细与剩余可用额度。"""
    ensure_cost_ledger_table(conn)
    total = get_total_spent_usd(conn)
    rows = conn.execute(
        """
        SELECT stage, model_or_service, unit_type,
               SUM(units) AS total_units,
               ROUND(SUM(cost_usd), 6) AS total_cost_usd,
               COUNT(*) AS records
        FROM api_cost_ledger
        GROUP BY stage, model_or_service, unit_type
        ORDER BY total_cost_usd DESC
        """
    ).fetchall()
    return {
        "total_spent_usd": round(total, 6),
        "budget_cap_usd": budget_cap_usd,
        "remaining_budget_usd": round(max(0.0, budget_cap_usd - total), 6),
        "breakdown": [dict(r) for r in rows],
    }
