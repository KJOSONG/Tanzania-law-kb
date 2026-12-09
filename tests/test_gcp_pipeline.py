"""GCP 批处理流水线安全护栏与 JSONL 往返单测（零外部调用）。"""

import json
from pathlib import Path

import numpy as np
import pytest

from tanzania_law_kb.config import Settings
from tanzania_law_kb.db import get_connection, init_db, replace_statute_chunks, upsert_statute
from tanzania_law_kb.gcp_pipeline import (
    ingest_embedding_batch_results,
    ingest_gemini_batch_results,
    run_pipeline,
)


def test_reject_gemini_4_model(monkeypatch):
    monkeypatch.setenv("GEMINI_BATCH_MODEL", "gemini-4-pro")
    with pytest.raises(ValueError, match="Gemini 4"):
        Settings.from_env()


def test_pipeline_dry_run_and_batch_ingest(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("GEMINI_BATCH_MODEL", "gemini-3.8-flash")
    db_path = tmp_path / "law.db"
    init_db(db_path)
    settings = Settings.from_env(db_path=db_path, cache_dir=tmp_path / "cache")

    with get_connection(db_path) as conn:
        sid = upsert_statute(
            conn,
            {
                "slug": "akn/tz/act/2010/14",
                "title_en": "Mining Act, 2010",
                "chapter_no": "Chapter 123",
                "is_pilot": 1,
                "priority": 1,
            },
        )
        cids = replace_statute_chunks(
            conn,
            sid,
            [{"section_ref": "§17", "source_type": "html_akn", "text_en": "Mining Commission tenders."}],
        )
        conn.commit()

        plan = run_pipeline(conn, settings, mode="pilot", execute=False)
        assert plan["execute"] is False
        assert plan["summarize_batch"]["model"] == "gemini-3.8-flash"
        assert plan["summarize_batch"]["requests"] == 1
        assert plan["embedding_batch"]["model"] == "BAAI/bge-m3"
        assert plan["embedding_batch"]["requests"] == 1

        # 模拟 Gemini 3.8 Batch 输出回写
        sum_out = tmp_path / "sum_out.jsonl"
        sum_out.write_text(
            json.dumps(
                {
                    "custom_id": f"statute-{sid}",
                    "response": {
                        "candidates": [
                            {
                                "content": {
                                    "parts": [
                                        {
                                            "text": json.dumps(
                                                {
                                                    "summary_zh": "矿业法核心合规要求",
                                                    "key_obligations": ["申请勘探许可"],
                                                    "amendment_relations": [
                                                        {
                                                            "relation_type": "amended_by",
                                                            "target_ref": "GN No. 563 of 2025",
                                                            "notes": "本地成分修订",
                                                        }
                                                    ],
                                                }
                                            )
                                        }
                                    ]
                                }
                            }
                        ]
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        res_sum = ingest_gemini_batch_results(conn, sum_out)
        assert res_sum["imported"] == 1

        # 模拟 gemini-embedding-001 Batch 输出回写
        emb_out = tmp_path / "emb_out.jsonl"
        emb_out.write_text(
            json.dumps(
                {
                    "custom_id": f"chunk-{sid}-{cids[0]}",
                    "response": {"embedding": {"values": [0.1, 0.2, 0.3, 0.4]}},
                }
            )
            + "\n",
            encoding="utf-8",
        )
        res_emb = ingest_embedding_batch_results(conn, emb_out, model=settings.gemini_embedding_model)
        assert res_emb["imported"] == 1

        # 再次运行 pipeline 应因断点已完成而跳过请求（防重复扣费）
        plan2 = run_pipeline(conn, settings, mode="pilot", execute=False)
        assert plan2["summarize_batch"]["requests"] == 0
        assert plan2["summarize_batch"]["skipped_completed"] == 1
        assert plan2["embedding_batch"]["requests"] == 0
        assert plan2["embedding_batch"]["skipped_completed"] == 1

        row = conn.execute("SELECT vector_blob FROM embeddings WHERE chunk_id = ?", (cids[0],)).fetchone()
        vec = np.frombuffer(row["vector_blob"], dtype=np.float32)
        assert vec.shape == (4,)
