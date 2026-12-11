"""SQLite 表结构与 SHA-256 幂等断点单测。"""

from pathlib import Path

from tanzania_law_kb.db import (
    get_connection,
    init_db,
    is_stage_completed,
    rebuild_chunks_fts,
    replace_statute_chunks,
    set_checkpoint,
    sha256_text,
    upsert_statute,
)


def test_checkpoint_idempotency(tmp_path: Path):
    db_path = tmp_path / "law.db"
    init_db(db_path)
    with get_connection(db_path) as conn:
        sid = upsert_statute(
            conn,
            {"slug": "akn/tz/act/2010/14", "title_en": "Mining Act", "chapter_no": "Chapter 123"},
        )
        h1 = sha256_text("v1")
        h2 = sha256_text("v2")
        assert not is_stage_completed(conn, sid, "summarize", h1)

        set_checkpoint(conn, sid, "summarize", "completed", h1)
        assert is_stage_completed(conn, sid, "summarize", h1)
        # 原文哈希变化后应重新触发，避免跳过更新
        assert not is_stage_completed(conn, sid, "summarize", h2)


def test_chunks_and_fts_sync(tmp_path: Path):
    db_path = tmp_path / "law.db"
    init_db(db_path)
    with get_connection(db_path) as conn:
        sid = upsert_statute(
            conn,
            {"slug": "akn/tz/act/2010/14", "title_en": "Mining Act", "chapter_no": "Chapter 123"},
        )
        ids = replace_statute_chunks(
            conn,
            sid,
            [{"section_ref": "§17", "source_type": "html_akn", "text_en": "Tender for mineral rights."}],
        )
        assert len(ids) == 1
        fts_cnt = conn.execute("SELECT COUNT(*) FROM chunks_fts WHERE chunks_fts MATCH 'mineral'").fetchone()[0]
        assert fts_cnt == 1

        conn.execute(
            "UPDATE statute_chunks SET text_en = 'Royalty rate for gold.' WHERE id = ?",
            (ids[0],),
        )
        rebuilt = rebuild_chunks_fts(conn)
        assert rebuilt == 1
        assert conn.execute("SELECT COUNT(*) FROM chunks_fts WHERE chunks_fts MATCH 'mineral'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM chunks_fts WHERE chunks_fts MATCH 'royalty'").fetchone()[0] == 1
