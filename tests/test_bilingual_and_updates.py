"""双语精译流水线、术语词表、Part 目录跳过与手动巡检命令单元测试（零网络、零计费）。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tanzania_law_kb.bilingual_pipeline import (
    build_round1_prompt,
    build_round2_qa_prompt,
    estimate_bilingual_cost,
    ingest_round1_results,
    ingest_round2_results,
    prepare_round1_jsonl,
    prepare_round2_jsonl,
    resolve_target_statutes,
)
from tanzania_law_kb.config import Settings
from tanzania_law_kb.cost_ledger import BudgetExceededError, get_total_spent_usd
from tanzania_law_kb.db import (
    get_connection,
    init_db,
    replace_statute_chunks,
    upsert_statute,
)
from tanzania_law_kb.glossary import format_glossary_prompt_block, load_glossary
from tanzania_law_kb.reader import get_chunk_context, get_section
from tanzania_law_kb.update_checker import compare_remote_items


def _seed_sample_db(db_path: Path) -> tuple[int, list[int]]:
    init_db(db_path)
    with get_connection(db_path) as conn:
        sid = upsert_statute(
            conn,
            {
                "slug": "akn/tz/act/2010/14",
                "title_en": "Mining Act, 2010",
                "title_zh": "矿业法 (Cap. 123)",
                "chapter_no": "Chapter 123",
                "act_no": "Act No. 14 of 2010",
                "year": 2010,
                "is_pilot": 1,
                "priority": 1,
            },
        )
        chunk_ids = replace_statute_chunks(
            conn,
            sid,
            [
                {
                    "section_ref": "PART IX",
                    "source_type": "html_akn",
                    "text_en": (
                        "ARRANGEMENT OF SECTIONS\n"
                        "PART I\nPreliminary Provisions.\n"
                        "PART IV\nMineral Rights.\n"
                        "PART IX\nRoyalties and Fees.\n"
                        "87. Royalty.\n"
                        "88. Inspection fee.\n"
                    ),
                },
                {
                    "section_ref": "PART IV",
                    "source_type": "html_akn",
                    "text_en": (
                        "PART IV\nMINERAL RIGHTS\n"
                        "15.-(1) Subject to the provisions of this Act, a Special Mining Licence "
                        "shall be valid for 25 years.\n"
                    ),
                },
                {
                    "section_ref": "PART IX",
                    "source_type": "html_akn",
                    "text_en": (
                        "PART IX\nROYALTIES AND FEES\n"
                        "87.-(1) Every holder of a Mineral Right shall pay a Royalty of 6 percent "
                        "on metallic minerals, provided that gemstones shall be charged 5 percent.\n"
                    ),
                },
            ],
        )
        conn.commit()
        return sid, chunk_ids


def test_glossary_loading_and_prompt_injection() -> None:
    terms = load_glossary()
    assert len(terms) >= 50
    block = format_glossary_prompt_block(
        "Every holder of a Special Mining Licence shall pay Royalty and submit Local Content."
    )
    assert "术语定本词表" in block
    assert "Special Mining Licence (SML)" in block
    assert "Royalty" in block
    assert "Local Content" in block


def test_part_toc_skip_and_bilingual_reader(tmp_path: Path) -> None:
    db_path = tmp_path / "test.db"
    sid, chunk_ids = _seed_sample_db(db_path)

    with get_connection(db_path) as conn:
        # Part IX 应跳过第 0 块目录，直达第 2 块正文
        sec = get_section(conn, "Chapter 123", "Part IX")
        assert sec["found"] is True
        assert sec["match_kind"] == "body"
        assert sec["chunk_ids"] == [chunk_ids[2]]
        assert "87.-(1)" in sec["text_en"]
        assert sec["has_translation"] is False
        assert sec["text_zh"] is None

        # 模拟写入第 1 轮与第 2 轮精译结果后，get_section / get_chunk_context 应返回双语对照
        r1_out = tmp_path / "r1_out.jsonl"
        r1_out.write_text(
            json.dumps(
                {
                    "custom_id": f"tr1-{sid}-{chunk_ids[2]}",
                    "response": {
                        "usageMetadata": {"promptTokenCount": 200, "candidatesTokenCount": 120},
                        "candidates": [
                            {
                                "content": {
                                    "parts": [
                                        {
                                            "text": json.dumps(
                                                {
                                                    "text_zh": "第九部分 特许权使用费与费用\n87.-(1) 矿业权持有人应按6%缴纳特许权使用费 (Royalty)。"
                                                },
                                                ensure_ascii=False,
                                            )
                                        }
                                    ]
                                }
                            }
                        ],
                    },
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        res1 = ingest_round1_results(conn, r1_out)
        assert res1["imported"] == 1

        r2_out = tmp_path / "r2_out.jsonl"
        r2_out.write_text(
            json.dumps(
                {
                    "custom_id": f"tr2-{sid}-{chunk_ids[2]}",
                    "response": {
                        "usageMetadata": {"promptTokenCount": 320, "candidatesTokenCount": 160},
                        "candidates": [
                            {
                                "content": {
                                    "parts": [
                                        {
                                            "text": json.dumps(
                                                {
                                                    "qa_status": "revised",
                                                    "qa_notes": "补充漏翻的宝石5%但书条款",
                                                    "final_text_zh": (
                                                        "第九部分 特许权使用费与费用\n"
                                                        "87.-(1) 每一矿业权 (Mineral Right) 持有人均应就金属矿产缴纳6%的特许权使用费 (Royalty)，"
                                                        "但宝石应按5%计征。"
                                                    ),
                                                },
                                                ensure_ascii=False,
                                            )
                                        }
                                    ]
                                }
                            }
                        ],
                    },
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        res2 = ingest_round2_results(conn, r2_out)
        assert res2["imported"] == 1
        assert res2["revised"] == 1
        assert get_total_spent_usd(conn) > 0

        sec_bi = get_section(conn, "Chapter 123", "Part IX")
        assert sec_bi["has_translation"] is True
        assert "但宝石应按5%计征" in sec_bi["text_zh"]
        assert sec_bi["translation_meta"]["qa_statuses"] == ["revised"]
        assert len(sec_bi["translation_meta"]["qa_notes"]) == 1

        ctx = get_chunk_context(conn, chunk_ids[2], window=0)
        assert ctx["has_translation"] is True
        assert ctx["chunks"][0]["qa_status"] == "revised"
        assert "但宝石应按5%计征" in ctx["combined_text_zh"]


def test_bilingual_batch_prepare_and_budget_guard(tmp_path: Path) -> None:
    db_path = tmp_path / "test.db"
    _seed_sample_db(db_path)
    settings = Settings.from_env(db_path=db_path)

    with get_connection(db_path) as conn:
        targets = resolve_target_statutes(conn, ["Chapter 123"])
        est = estimate_bilingual_cost(conn, targets, max_run_cost_usd=2.00)
        assert est["total_chunks"] == 3
        assert est["estimated_run_cost_usd"] < 0.05

        with pytest.raises(BudgetExceededError):
            estimate_bilingual_cost(conn, targets, max_run_cost_usd=0.0001)

        r1_jsonl = tmp_path / "r1.jsonl"
        plan1 = prepare_round1_jsonl(conn, settings, targets, r1_jsonl)
        assert plan1["requests"] == 3
        assert r1_jsonl.is_file()
        first_rec = json.loads(r1_jsonl.read_text(encoding="utf-8").splitlines()[0])
        assert "术语定本词表" in first_rec["request"]["contents"][0]["parts"][0]["text"]

        # Prompt 构造验证
        p1 = build_round1_prompt(targets[0], "Royalty 6%", "PART IX")
        p2 = build_round2_qa_prompt(targets[0], "Royalty 6%", "特许权使用费 6%", "PART IX")
        assert "Royalty" in p1
        assert "qa_status" in p2


def test_compare_remote_items_for_manual_update_check() -> None:
    local_idx = {
        "total_statutes": 2,
        "slugs": {"osg/cap-123"},
        "pdf_urls": {"https://example.com/cap123.pdf"},
        "acts": {"act no. 14 of 2010"},
        "gns": {"gn no. 563 of 2025"},
        "chapters_max_year": {"chapter 123": 2023},
        "titles_norm": {"mining act, 2010"},
    }
    remote = [
        {
            "slug": "osg/cap-123",
            "title_en": "Mining Act, 2010",
            "chapter_no": "Chapter 123",
            "year": 2023,
            "pdf_url": "https://example.com/cap123.pdf",
        },
        {
            "slug": "osg/cap-123-as2026",
            "title_en": "Mining Act (R.E. 2023 A.S. 2026)",
            "chapter_no": "Chapter 123",
            "year": 2026,
        },
        {
            "slug": "tra/finance-act-2026",
            "title_en": "Finance Act, 2026",
            "act_no": "Act No. 5 of 2026",
            "year": 2026,
        },
    ]
    new_items, updated_items = compare_remote_items(local_idx, remote)
    assert len(new_items) == 1
    assert new_items[0]["act_no"] == "Act No. 5 of 2026"
    assert len(updated_items) == 1
    assert updated_items[0]["year"] == 2026
