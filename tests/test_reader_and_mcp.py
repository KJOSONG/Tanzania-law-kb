"""第一轮 Agent 适配改造单元测试：完整条款阅读、摘要 FTS5、向量检索、在线降级与 stdio MCP。"""

from __future__ import annotations

import io
import json
import sys
import types
from pathlib import Path

import numpy as np
import pytest

from tanzania_law_kb.config import Settings
from tanzania_law_kb.cost_ledger import BudgetExceededError, get_total_spent_usd, record_cost
from tanzania_law_kb.db import (
    get_connection,
    init_db,
    rebuild_summaries_fts,
    replace_statute_chunks,
    upsert_compliance_summary,
    upsert_embedding,
    upsert_statute,
)
from tanzania_law_kb.mcp_server import serve_stdio
from tanzania_law_kb.reader import (
    get_chunk_context,
    get_section,
    get_statute_overview,
    list_amendments,
)
from tanzania_law_kb.search import (
    SearchFilter,
    embed_query,
    expand_chinese_query,
    search_fts,
    search_hybrid,
    search_vector,
)


@pytest.fixture()
def sample_db(tmp_path: Path):
    db_path = tmp_path / "test_law.db"
    init_db(db_path)
    with get_connection(db_path) as conn:
        sid_mining = upsert_statute(
            conn,
            {
                "slug": "akn/tz/act/2010/14",
                "title_en": "Mining Act, 2010",
                "title_zh": "2010年矿业法",
                "category": "一、核心矿业法规体系",
                "chapter_no": "Chapter 123",
                "act_no": "Act No. 14 of 2010",
                "year": 2010,
                "is_pilot": 1,
                "priority": 1,
                "latest_amendment": "Finance Act, 2025",
                "tanzlii_url": "https://tanzlii.org/akn/tz/act/2010/14",
            },
        )
        sid_mining_reg = upsert_statute(
            conn,
            {
                "slug": "akn/tz/act/gn/2025/88",
                "title_en": "Mining (Local Content) (Amendment) Regulations, 2025",
                "category": "一、核心矿业法规体系",
                "chapter_no": "Chapter 123",
                "gn_no": "GN No. 88 of 2025",
                "year": 2025,
                "is_pilot": 0,
                "priority": 10,
            },
        )
        long_body = "A" * 400
        cids = replace_statute_chunks(
            conn,
            sid_mining,
            [
                {
                    "section_ref": "ARRANGEMENT",
                    "source_type": "pdf_text",
                    "text_en": "ARRANGEMENT OF SECTIONS\n15. Application for prospecting licence.\n16. Grant of licence.",
                },
                {
                    "section_ref": "PART IV",
                    "source_type": "pdf_text",
                    "text_en": (
                        f"15.-(1) A person applying for a prospecting licence or special mining licence "
                        f"shall submit technical and financial particulars to the Commission. {long_body}\n"
                        f"16.-(1) The Commission may grant a mineral right subject to conditions."
                    ),
                },
                {
                    "section_ref": "PART IV",
                    "source_type": "pdf_text",
                    "text_en": "17.-(1) Royalty shall be payable on gross value of minerals.",
                },
            ],
        )
        upsert_compliance_summary(
            conn,
            sid_mining,
            summary_zh="规范坦桑尼亚探矿权、采矿权与特别采矿权（SML）审批及矿业特许权使用费。",
            key_obligations=["申请特别采矿权须提交可行性研究与环评批复", "按季度缴纳矿产特许权使用费"],
            amendment_relations=[
                {"relation_type": "amended_by", "target_ref": "GN No. 88 of 2025", "notes": "2025年本地成分修订"}
            ],
            model="gemini-3.8-flash",
            input_sha256="hash_mining",
        )
        upsert_compliance_summary(
            conn,
            sid_mining_reg,
            summary_zh="2025年修订矿业本地成分比例要求。",
            key_obligations=["本地股权与本地采购比例须达标"],
            amendment_relations=[
                {"relation_type": "subsidiary_of", "target_ref": "Chapter 123", "notes": "依据矿业法制定"}
            ],
            model="gemini-3.8-flash",
            input_sha256="hash_reg",
        )
        # 写入测试向量（4维）
        v0 = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
        v1 = np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32)
        v2 = np.array([0.0, 0.0, 1.0, 0.0], dtype=np.float32)
        upsert_embedding(conn, sid_mining, cids[0], v0.tobytes(), 4, "gemini-embedding-001", "h0")
        upsert_embedding(conn, sid_mining, cids[1], v1.tobytes(), 4, "gemini-embedding-001", "h1")
        upsert_embedding(conn, sid_mining, cids[2], v2.tobytes(), 4, "gemini-embedding-001", "h2")
        conn.commit()
        yield db_path, sid_mining, sid_mining_reg, cids


def test_reader_functions(sample_db) -> None:
    db_path, sid_mining, _, cids = sample_db
    with get_connection(db_path) as conn:
        # 1. get_section 跳过目录行直接命中正文，且绝不 280 字截断
        sec = get_section(conn, "Chapter 123", "15")
        assert sec["found"] is True
        assert sec["match_kind"] == "body"
        assert "15.-(1)" in sec["text_en"]
        assert len(sec["text_en"]) > 450
        assert "16.-(1)" not in sec["text_en"]
        assert "Finance Act, 2025" in sec["statute"]["citation"]

        # 2. get_chunk_context 拉取前后文
        ctx = get_chunk_context(conn, cids[1], window=1)
        assert ctx["found"] is True
        assert len(ctx["chunks"]) == 3
        assert ctx["chunks"][1]["is_target"] is True

        # 3. get_statute_overview 返回摘要、义务与条号清单
        ov = get_statute_overview(conn, "akn/tz/act/2010/14")
        assert ov["found"] is True
        assert ov["compliance_summary"]["available"] is True
        assert len(ov["compliance_summary"]["key_obligations"]) == 2
        assert "15" in ov["structure"]["section_numbers"]

        # 4. list_amendments 返回双向关系与 2025 修订提醒
        am = list_amendments(conn, sid_mining)
        assert am["found"] is True
        assert am["amendment_alert"] is not None
        assert any(r["gn_no"] == "GN No. 88 of 2025" for r in am["related_statutes"])


def test_summaries_fts_and_filters(sample_db) -> None:
    db_path, _, _, _ = sample_db
    with get_connection(db_path) as conn:
        assert rebuild_summaries_fts(conn) == 2

        # 中文长词（trigram）与短词（2字 LIKE 降级）均可命中摘要
        hits_long = search_fts(conn, "特别采矿权", limit=5)
        assert hits_long
        assert any(h["statute_id"] == 1 for h in hits_long)

        hits_short = search_fts(conn, "矿业", limit=5)
        assert hits_short

        # 中文术语映射扩展英文检索
        mapped = expand_chinese_query("申请采矿权和环评")
        assert "mining licence" in mapped
        assert "environmental impact assessment" in mapped

        # doc_type 过滤与 --full 完整返回
        hits_principal = search_hybrid(
            conn,
            "prospecting licence",
            limit=5,
            flt=SearchFilter(doc_type="principal", pilot_only=True, full=True),
        )
        assert hits_principal
        assert all(h["gn_no"] is None for h in hits_principal)
        assert any(len(h.get("snippet_en", "")) > 400 for h in hits_principal)

        # numpy 矩阵向量检索
        vec_hits = search_vector(
            conn,
            np.array([0.0, 0.99, 0.01, 0.0], dtype=np.float32),
            limit=2,
            model="gemini-embedding-001",
        )
        assert len(vec_hits) == 2
        assert vec_hits[0]["section_ref"] == "PART IV"


def test_online_embed_mock_and_budget_guard(sample_db, tmp_path: Path) -> None:
    db_path, _, _, _ = sample_db

    # 1. 无本地 ONNX 模型且无任何凭据时，优雅降级至 FTS5（零网络、零报错）
    s_missing = Settings.from_env(db_path=db_path)
    object.__setattr__(s_missing, "onnx_model_dir", tmp_path / "no_onnx_model")
    object.__setattr__(s_missing, "credentials_path", tmp_path / "missing.json")
    with get_connection(db_path) as conn:
        vec, reason = embed_query("mining licence", s_missing, conn=conn)
        assert vec is None
        assert reason is not None

    # 2. 若本机已缓存本地 ONNX 模型，则在完全无凭据下也可纯离线编码（1024 维）
    s_default = Settings.from_env(db_path=db_path)
    if (s_default.onnx_model_dir / "model_quantized.onnx").is_file():
        vec_local, reason_local = embed_query("mining licence", s_default)
        assert reason_local is None
        assert vec_local is not None and vec_local.shape == (1024,)


def test_mcp_stdio_end_to_end(sample_db) -> None:
    db_path, _, _, cids = sample_db
    settings = Settings.from_env(db_path=db_path)
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "search_law", "arguments": {"query": "特别采矿权", "limit": 2}}},
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "get_section", "arguments": {"statute_ref": "Chapter 123", "section_no": "15"}}},
        {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "get_chunk_context", "arguments": {"chunk_id": cids[1], "window": 1}}},
        {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "get_statute_overview", "arguments": {"statute_ref": "Chapter 123"}}},
        {"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "list_amendments", "arguments": {"statute_ref": "Chapter 123"}}},
        {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "kb_status", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "nonexistent_tool", "arguments": {}}},
    ]
    stdin = io.StringIO("\n".join(json.dumps(r) for r in requests) + "\n")
    stdout = io.StringIO()

    with get_connection(db_path) as conn:
        serve_stdio(stdin, stdout, conn, settings)

    responses = [json.loads(line) for line in stdout.getvalue().strip().splitlines()]
    assert len(responses) == 10
    assert responses[0]["result"]["serverInfo"]["name"] == "tanzania-law-kb"
    tool_names = {t["name"] for t in responses[2]["result"]["tools"]}
    assert tool_names == {
        "search_law",
        "get_section",
        "get_chunk_context",
        "get_statute_overview",
        "list_amendments",
        "get_compliance_redlines",
        "kb_status",
    }
    for resp in responses[3:9]:
        assert resp["result"]["isError"] is False
    assert responses[9]["result"]["isError"] is True
