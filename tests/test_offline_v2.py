"""v0.2.0 纯离线重构专项单测（trigram 中文 FTS、float16 矩阵缓存、ONNX 降级、红线台账、reader 新边界）。"""

from __future__ import annotations

from pathlib import Path

import numpy as np

from tanzania_law_kb.config import Settings
from tanzania_law_kb.db import (
    get_connection,
    init_db,
    replace_statute_chunks,
    replace_statute_redlines,
    upsert_embedding,
    upsert_statute,
    upsert_translation,
)
from tanzania_law_kb.mcp_server import dispatch_tool_call
from tanzania_law_kb.reader import get_section, query_redlines
from tanzania_law_kb.search import (
    clear_vector_cache,
    embed_query,
    search_fts,
    search_vector,
)


def test_zh_trigram_fts_and_short_query(tmp_path: Path):
    db_path = tmp_path / "zh_fts.db"
    init_db(db_path)
    with get_connection(db_path) as conn:
        sid = upsert_statute(
            conn,
            {
                "slug": "akn/tz/act/2010/14",
                "title_en": "Mining Act, 2010",
                "title_zh": "矿业法",
                "chapter_no": "Chapter 123",
            },
        )
        cids = replace_statute_chunks(
            conn,
            sid,
            [
                {
                    "section_ref": "§87",
                    "source_type": "html_akn",
                    "text_en": "Royalty rate of six percentum for metallic minerals.",
                }
            ],
        )
        upsert_translation(
            conn,
            sid,
            cids[0],
            "第87条 金属矿产适用百分之六的特许权使用费率。",
            "gemini-3.8-flash-bilingual-qa",
            "h1",
        )
        conn.commit()

        # >=3 字中文 trigram 命中（非英文术语表词组）
        hits_long = search_fts(conn, "百分之六", limit=5)
        assert len(hits_long) >= 1
        assert hits_long[0]["match_mode"] == "fts5_zh_trigram"

        # 1~2 字短中文词精确补充命中
        hits_short = search_fts(conn, "矿产", limit=5)
        assert len(hits_short) >= 1


def test_float16_vector_model_filter_and_cache(tmp_path: Path):
    clear_vector_cache()
    db_path = tmp_path / "vec_fp16.db"
    init_db(db_path)
    with get_connection(db_path) as conn:
        sid = upsert_statute(
            conn,
            {
                "slug": "akn/tz/act/2004/20",
                "title_en": "Environmental Management Act",
                "title_zh": "环境管理法",
                "chapter_no": "Chapter 191",
            },
        )
        cids = replace_statute_chunks(
            conn,
            sid,
            [
                {"section_ref": "§81", "source_type": "html_akn", "text_en": "EIA certificate requirement."},
                {"section_ref": "§82", "source_type": "html_akn", "text_en": "Penalty for non-compliance."},
            ],
        )
        v_bge = np.asarray([1.0, 0.0, 0.0, 0.0], dtype=np.float16)
        v_other = np.asarray([0.0, 1.0, 0.0, 0.0], dtype=np.float16)
        upsert_embedding(conn, sid, cids[0], v_bge.tobytes(), 4, "BAAI/bge-m3", "hb1")
        upsert_embedding(conn, sid, cids[1], v_other.tobytes(), 4, "legacy-model", "ho1")
        conn.commit()

        q = np.asarray([0.9, 0.1, 0.0, 0.0], dtype=np.float32)
        hits = search_vector(conn, q, limit=5, model="BAAI/bge-m3")
        assert len(hits) == 1
        assert hits[0]["chunk_id"] == cids[0]
        assert hits[0]["match_mode"] == "vector:BAAI/bge-m3"

        # 第二次查询命中进程级矩阵缓存
        hits_cached = search_vector(conn, q, limit=5, model="BAAI/bge-m3")
        assert len(hits_cached) == 1
        assert hits_cached[0]["chunk_id"] == cids[0]


def test_local_onnx_graceful_fallback(tmp_path: Path):
    settings = Settings(
        project_root=tmp_path,
        db_path=tmp_path / "law.db",
        cache_dir=tmp_path / "cache",
        onnx_model_dir=tmp_path / "missing_models",
        skill_kb_path=tmp_path / "skill.md",
        gcp_project_id="",
        gcp_location="us-central1",
        credentials_path=None,
        docai_location="us",
        docai_processor_id="",
        gcs_batch_bucket="",
        gemini_batch_model="gemini-3.8-flash",
        gemini_embedding_model="BAAI/bge-m3",
    )
    vec, reason = embed_query("矿业权续期", settings)
    assert vec is None
    assert reason is not None


def test_compliance_redlines_query_and_mcp(tmp_path: Path):
    db_path = tmp_path / "redlines.db"
    init_db(db_path)
    with get_connection(db_path) as conn:
        sid = upsert_statute(
            conn,
            {
                "slug": "akn/tz/act/2010/14",
                "title_en": "Mining Act, 2010",
                "title_zh": "矿业法",
                "chapter_no": "Chapter 123",
            },
        )
        written = replace_statute_redlines(
            conn,
            sid,
            [
                {
                    "section_no": "87.-(1)(b)",
                    "domain": "mining",
                    "metric_type": "royalty_rate",
                    "title_zh": "金属矿产特许权使用费率",
                    "value_text": "6%",
                    "numeric_value": 6.0,
                    "unit": "%",
                    "conditions_zh": "适用于金属矿产毛值",
                    "source_quote_en": "in the case of metallic minerals, six per centum",
                }
            ],
            model="gemini-3.8-flash",
            input_sha256="rhash",
        )
        conn.commit()
        assert written == 1

        res = query_redlines(conn, domain="mining")
        assert res["count"] == 1
        assert res["items"][0]["section_no"] == "87.-(1)(b)"

        settings = Settings.from_env(db_path=db_path)
        mcp_res = dispatch_tool_call(conn, settings, "get_compliance_redlines", {"domain": "mining"})
        assert mcp_res["count"] == 1


def test_reader_long_toc_and_alpha_section_boundary(tmp_path: Path):
    db_path = tmp_path / "reader_bounds.db"
    init_db(db_path)
    with get_connection(db_path) as conn:
        sid = upsert_statute(
            conn,
            {
                "slug": "akn/tz/act/2010/14",
                "title_en": "Mining Act, 2010",
                "chapter_no": "Chapter 123",
            },
        )
        chunks = [
            {"section_ref": "TOC1", "source_type": "html_akn", "text_en": "ARRANGEMENT OF SECTIONS\n1. Short title\n15A. Special licence"},
            {"section_ref": "TOC2", "source_type": "html_akn", "text_en": "15B. Another title\n16. Renewal\n17. Transfer"},
            {"section_ref": "TOC3", "source_type": "html_akn", "text_en": "18. Surrender\n19. Cancellation\n20. Offences\n21. Penalties"},
            {
                "section_ref": "§15A",
                "source_type": "html_akn",
                "text_en": "1.-(1) Short title.\n\n15A.-(1) Special mining licence duration.\n(2) Renewal conditions.\nPART IV\nGENERAL PROVISIONS\n16.-(1) Next section.",
            },
        ]
        replace_statute_chunks(conn, sid, chunks)
        conn.commit()

        sec = get_section(conn, "Chapter 123", "15A")
        assert sec["found"] is True
        assert sec["match_kind"] == "body"
        assert "15A.-(1)" in sec["text_en"]
        assert "16.-(1)" not in sec["text_en"]


def test_download_db_gzip_and_cli_help(tmp_path: Path, monkeypatch):
    import gzip
    import hashlib
    from contextlib import contextmanager
    import httpx
    from tanzania_law_kb.cli import build_parser, main

    help_text = build_parser().format_help()
    assert "tzlaw" in help_text

    src_db = tmp_path / "src.db"
    init_db(src_db)
    gz_bytes = gzip.compress(src_db.read_bytes())
    expected_sha = hashlib.sha256(gz_bytes).hexdigest()

    class _FakeResp:
        def raise_for_status(self) -> None:
            return None

        def iter_bytes(self, chunk_size: int = 1024):
            yield gz_bytes[: len(gz_bytes) // 2]
            yield gz_bytes[len(gz_bytes) // 2 :]

    @contextmanager
    def _fake_stream(*args, **kwargs):
        yield _FakeResp()

    monkeypatch.setattr(httpx, "stream", _fake_stream)

    target_db = tmp_path / "downloaded.db"
    rc = main(["--db", str(target_db), "download-db", "--url", "https://example.invalid/tanzania_law.db.gz", "--sha256", expected_sha])
    assert rc == 0
    assert target_db.is_file()
    with get_connection(target_db) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
