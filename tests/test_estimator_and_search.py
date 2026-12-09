"""--dry-run 成本预估器与 100% 离线检索单测。"""

from pathlib import Path

import numpy as np

from tanzania_law_kb.db import (
    get_connection,
    init_db,
    replace_statute_chunks,
    upsert_embedding,
    upsert_statute,
    upsert_translation,
)
from tanzania_law_kb.estimator import estimate_pipeline_cost
from tanzania_law_kb.search import search_exact, search_fts, search_hybrid, search_vector


def test_estimator_zero_cost(tmp_path: Path):
    db_path = tmp_path / "law.db"
    init_db(db_path)
    with get_connection(db_path) as conn:
        for i in range(5):
            upsert_statute(
                conn,
                {
                    "slug": f"akn/tz/act/2020/{i}",
                    "title_en": f"Test Act {i}",
                    "is_pilot": 1 if i < 2 else 0,
                },
            )
        conn.commit()
        est = estimate_pipeline_cost(conn, scope="principal", probe_sample=0)
        assert est["statute_count"] == 5
        assert est["cost_breakdown_usd"]["total_if_batch_llm_translates_usd"] > 0


def test_offline_exact_fts_vector_hybrid_search(tmp_path: Path):
    db_path = tmp_path / "law.db"
    init_db(db_path)
    with get_connection(db_path) as conn:
        sid = upsert_statute(
            conn,
            {
                "slug": "akn/tz/act/2010/14",
                "title_en": "Mining Act, 2010",
                "title_zh": "矿业法",
                "chapter_no": "Chapter 123",
                "act_no": "Act No. 14 of 2010",
                "is_pilot": 1,
                "priority": 1,
            },
        )
        cids = replace_statute_chunks(
            conn,
            sid,
            [
                {
                    "section_ref": "§17",
                    "source_type": "html_akn",
                    "text_en": "Tender process for mineral prospecting licences in Tanzania.",
                }
            ],
        )
        upsert_translation(conn, sid, cids[0], "坦桑尼亚矿产勘探许可证招标程序。", "gemini-3.8-flash-bilingual-qa", "h1")
        vec = np.asarray([1.0, 0.0, 0.0], dtype=np.float32)
        upsert_embedding(conn, sid, cids[0], vec.tobytes(), 3, "gemini-embedding-001", "h1")
        conn.commit()

        assert len(search_exact(conn, "Chapter 123")) == 1
        assert len(search_exact(conn, "Act No. 14 of 2010")) == 1
        assert len(search_fts(conn, "prospecting")) == 1
        assert len(search_fts(conn, "矿产勘探")) == 1
        assert search_vector(conn, np.asarray([0.9, 0.1, 0.0], dtype=np.float32), model="gemini-embedding-001")[0]["score"] > 0.9
        assert len(search_hybrid(conn, "Chapter 123 prospecting", query_vector=vec)) >= 1
