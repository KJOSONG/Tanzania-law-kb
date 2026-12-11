"""SQLite + FTS5 数据库 Schema 与幂等断点续跑管理。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS statutes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT UNIQUE NOT NULL,
    title_en TEXT NOT NULL,
    title_zh TEXT,
    title_sw TEXT,
    category TEXT,
    chapter_no TEXT,
    act_no TEXT,
    gn_no TEXT,
    year INTEGER,
    tanzlii_url TEXT,
    pdf_url TEXT,
    source_origin TEXT NOT NULL DEFAULT 'tanzlii_catalog',
    is_pilot INTEGER NOT NULL DEFAULT 0,
    priority INTEGER NOT NULL DEFAULT 100,
    latest_amendment TEXT,
    content_format TEXT NOT NULL DEFAULT 'unknown',
    page_count INTEGER,
    raw_sha256 TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_statutes_chapter ON statutes(chapter_no);
CREATE INDEX IF NOT EXISTS idx_statutes_act ON statutes(act_no);
CREATE INDEX IF NOT EXISTS idx_statutes_gn ON statutes(gn_no);
CREATE INDEX IF NOT EXISTS idx_statutes_pilot ON statutes(is_pilot, priority);

CREATE TABLE IF NOT EXISTS statute_chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    statute_id INTEGER NOT NULL REFERENCES statutes(id) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL,
    section_ref TEXT,
    source_type TEXT NOT NULL,
    text_en TEXT NOT NULL,
    char_count INTEGER NOT NULL,
    chunk_sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(statute_id, chunk_index)
);

CREATE INDEX IF NOT EXISTS idx_chunks_statute ON statute_chunks(statute_id);

CREATE TABLE IF NOT EXISTS translations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chunk_id INTEGER NOT NULL REFERENCES statute_chunks(id) ON DELETE CASCADE,
    statute_id INTEGER NOT NULL REFERENCES statutes(id) ON DELETE CASCADE,
    text_zh TEXT NOT NULL,
    provider TEXT NOT NULL,
    input_sha256 TEXT NOT NULL,
    qa_status TEXT NOT NULL DEFAULT 'unverified',
    qa_notes TEXT,
    round1_text_zh TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(chunk_id, provider)
);

CREATE TABLE IF NOT EXISTS compliance_summaries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    statute_id INTEGER NOT NULL REFERENCES statutes(id) ON DELETE CASCADE,
    summary_zh TEXT NOT NULL,
    key_obligations_json TEXT,
    amendment_relations_json TEXT,
    model TEXT NOT NULL DEFAULT 'gemini-3.8',
    input_sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(statute_id, model)
);

CREATE TABLE IF NOT EXISTS statute_relations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_statute_id INTEGER NOT NULL REFERENCES statutes(id) ON DELETE CASCADE,
    relation_type TEXT NOT NULL,
    target_ref TEXT NOT NULL,
    target_statute_id INTEGER REFERENCES statutes(id) ON DELETE SET NULL,
    notes TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS embeddings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chunk_id INTEGER NOT NULL REFERENCES statute_chunks(id) ON DELETE CASCADE,
    statute_id INTEGER NOT NULL REFERENCES statutes(id) ON DELETE CASCADE,
    model TEXT NOT NULL DEFAULT 'gemini-embedding-001',
    dimensions INTEGER NOT NULL,
    vector_blob BLOB NOT NULL,
    input_sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(chunk_id, model)
);

CREATE TABLE IF NOT EXISTS pipeline_checkpoints (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    statute_id INTEGER NOT NULL REFERENCES statutes(id) ON DELETE CASCADE,
    stage TEXT NOT NULL,
    status TEXT NOT NULL,
    input_sha256 TEXT NOT NULL,
    output_ref TEXT,
    batch_job_id TEXT,
    error_message TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(statute_id, stage)
);

CREATE TABLE IF NOT EXISTS compliance_redlines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    statute_id INTEGER NOT NULL REFERENCES statutes(id) ON DELETE CASCADE,
    section_no TEXT NOT NULL,
    domain TEXT NOT NULL,
    metric_type TEXT NOT NULL,
    title_zh TEXT NOT NULL,
    value_text TEXT NOT NULL,
    numeric_value REAL,
    unit TEXT,
    currency TEXT,
    conditions_zh TEXT,
    source_quote_en TEXT,
    model TEXT NOT NULL DEFAULT 'gemini-3.8-flash',
    input_sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_redlines_statute ON compliance_redlines(statute_id);
CREATE INDEX IF NOT EXISTS idx_redlines_domain ON compliance_redlines(domain, metric_type);

CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    statute_id UNINDEXED,
    chunk_id UNINDEXED,
    title_en,
    title_zh,
    chapter_no,
    act_no,
    gn_no,
    section_ref,
    text_en,
    text_zh,
    tokenize='unicode61'
);

CREATE VIRTUAL TABLE IF NOT EXISTS chunks_zh_fts USING fts5(
    statute_id UNINDEXED,
    chunk_id UNINDEXED,
    title_zh,
    section_ref,
    text_zh,
    tokenize='trigram'
);

CREATE VIRTUAL TABLE IF NOT EXISTS summaries_fts USING fts5(
    statute_id UNINDEXED,
    title_en,
    title_zh,
    chapter_no,
    act_no,
    gn_no,
    summary_zh,
    key_obligations_text,
    tokenize='trigram'
);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def get_connection(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def _ensure_migrations(conn: sqlite3.Connection) -> None:
    """幂等升级旧库字段（不破坏既有数据）。"""
    cols = {
        row[1]
        for row in conn.execute("PRAGMA table_info(translations)").fetchall()
    }
    if "qa_status" not in cols:
        conn.execute(
            "ALTER TABLE translations ADD COLUMN qa_status TEXT NOT NULL DEFAULT 'unverified'"
        )
    if "qa_notes" not in cols:
        conn.execute("ALTER TABLE translations ADD COLUMN qa_notes TEXT")
    if "round1_text_zh" not in cols:
        conn.execute("ALTER TABLE translations ADD COLUMN round1_text_zh TEXT")
    zh_fts_exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunks_zh_fts'"
    ).fetchone()
    if zh_fts_exists:
        zh_cnt = conn.execute("SELECT COUNT(*) FROM chunks_zh_fts").fetchone()[0]
        tr_cnt = conn.execute(
            "SELECT COUNT(*) FROM translations WHERE COALESCE(text_zh, '') != ''"
        ).fetchone()[0]
        if zh_cnt == 0 and tr_cnt > 0:
            rebuild_chunks_zh_fts(conn)


def rebuild_chunks_zh_fts(conn: sqlite3.Connection) -> int:
    """从 translations 重建中文 trigram FTS5 索引（chunks_zh_fts）。"""
    conn.execute("DELETE FROM chunks_zh_fts")
    cur = conn.execute(
        """
        INSERT INTO chunks_zh_fts (statute_id, chunk_id, title_zh, section_ref, text_zh)
        SELECT t.statute_id, t.chunk_id, COALESCE(s.title_zh, ''),
               COALESCE(c.section_ref, ''), t.text_zh
        FROM translations t
        JOIN statute_chunks c ON c.id = t.chunk_id
        JOIN statutes s ON s.id = t.statute_id
        WHERE COALESCE(t.text_zh, '') != ''
        """
    )
    return int(cur.rowcount or 0)


def rebuild_chunks_fts(conn: sqlite3.Connection) -> int:
    """从 statute_chunks、statutes 与 translations 全量重建 chunks_fts 索引。"""
    conn.execute("DELETE FROM chunks_fts")
    cur = conn.execute(
        """
        INSERT INTO chunks_fts (
            statute_id, chunk_id, title_en, title_zh,
            chapter_no, act_no, gn_no, section_ref, text_en, text_zh
        )
        SELECT
            c.statute_id,
            c.id,
            COALESCE(s.title_en, ''),
            COALESCE(s.title_zh, ''),
            COALESCE(s.chapter_no, ''),
            COALESCE(s.act_no, ''),
            COALESCE(s.gn_no, ''),
            COALESCE(c.section_ref, ''),
            c.text_en,
            COALESCE((
                SELECT t.text_zh
                FROM translations t
                WHERE t.chunk_id = c.id
                ORDER BY t.created_at DESC, t.id DESC
                LIMIT 1
            ), '')
        FROM statute_chunks c
        JOIN statutes s ON s.id = c.statute_id
        """
    )
    return int(cur.rowcount or 0)


def replace_statute_redlines(
    conn: sqlite3.Connection,
    statute_id: int,
    items: list[dict[str, Any]],
    model: str,
    input_sha256: str,
) -> int:
    """幂等替换指定法规的结构化合规红线数字台账，返回写入条数。"""
    conn.execute("DELETE FROM compliance_redlines WHERE statute_id = ?", (statute_id,))
    now = utc_now_iso()
    written = 0
    for item in items:
        sec_no = str(item.get("section_no") or "").strip()
        title_zh = str(item.get("title_zh") or "").strip()
        value_text = str(item.get("value_text") or "").strip()
        if not sec_no or not title_zh or not value_text:
            continue
        num_val = item.get("numeric_value")
        try:
            num_val = float(num_val) if num_val is not None and str(num_val).strip() != "" else None
        except (TypeError, ValueError):
            num_val = None
        conn.execute(
            """
            INSERT INTO compliance_redlines (
                statute_id, section_no, domain, metric_type, title_zh, value_text,
                numeric_value, unit, currency, conditions_zh, source_quote_en,
                model, input_sha256, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                statute_id,
                sec_no,
                str(item.get("domain") or "general").strip(),
                str(item.get("metric_type") or "other").strip(),
                title_zh,
                value_text,
                num_val,
                (str(item["unit"]).strip() if item.get("unit") else None),
                (str(item["currency"]).strip() if item.get("currency") else None),
                (str(item["conditions_zh"]).strip() if item.get("conditions_zh") else None),
                (str(item["source_quote_en"]).strip() if item.get("source_quote_en") else None),
                model,
                input_sha256,
                now,
            ),
        )
        written += 1
    return written


def init_db(db_path: Path) -> None:
    """初始化数据库所有表与 FTS5 索引。"""
    with get_connection(db_path) as conn:
        conn.executescript(SCHEMA_SQL)
        _ensure_migrations(conn)
        conn.commit()


def upsert_statute(conn: sqlite3.Connection, item: dict[str, Any]) -> int:
    """幂等写入或更新法规元数据，返回 statute_id。"""
    now = utc_now_iso()
    slug = item["slug"]
    existing = conn.execute(
        "SELECT id, source_origin, is_pilot, priority, title_zh, category, "
        "chapter_no, act_no, gn_no, year, tanzlii_url, pdf_url, latest_amendment "
        "FROM statutes WHERE slug = ?",
        (slug,),
    ).fetchone()

    if existing is None:
        cur = conn.execute(
            """
            INSERT INTO statutes (
                slug, title_en, title_zh, title_sw, category,
                chapter_no, act_no, gn_no, year, tanzlii_url, pdf_url,
                source_origin, is_pilot, priority, latest_amendment,
                content_format, page_count, raw_sha256, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                slug,
                item["title_en"],
                item.get("title_zh"),
                item.get("title_sw"),
                item.get("category"),
                item.get("chapter_no"),
                item.get("act_no"),
                item.get("gn_no"),
                item.get("year"),
                item.get("tanzlii_url"),
                item.get("pdf_url"),
                item.get("source_origin", "tanzlii_catalog"),
                int(item.get("is_pilot", 0)),
                int(item.get("priority", 100)),
                item.get("latest_amendment"),
                item.get("content_format", "unknown"),
                item.get("page_count"),
                item.get("raw_sha256"),
                now,
                now,
            ),
        )
        return int(cur.lastrowid)

    # 合并已有字段与新字段（保留已有非空注释）
    origin = existing["source_origin"]
    new_origin = item.get("source_origin", "tanzlii_catalog")
    merged_origin = "both" if origin != new_origin and origin != "both" else origin

    conn.execute(
        """
        UPDATE statutes SET
            title_en = COALESCE(?, title_en),
            title_zh = COALESCE(title_zh, ?),
            title_sw = COALESCE(title_sw, ?),
            category = COALESCE(category, ?),
            chapter_no = COALESCE(chapter_no, ?),
            act_no = COALESCE(act_no, ?),
            gn_no = COALESCE(gn_no, ?),
            year = COALESCE(year, ?),
            tanzlii_url = COALESCE(?, tanzlii_url),
            pdf_url = COALESCE(?, pdf_url),
            source_origin = ?,
            is_pilot = MAX(is_pilot, ?),
            priority = MIN(priority, ?),
            latest_amendment = COALESCE(latest_amendment, ?),
            updated_at = ?
        WHERE id = ?
        """,
        (
            item["title_en"],
            item.get("title_zh"),
            item.get("title_sw"),
            item.get("category"),
            item.get("chapter_no"),
            item.get("act_no"),
            item.get("gn_no"),
            item.get("year"),
            item.get("tanzlii_url"),
            item.get("pdf_url"),
            merged_origin,
            int(item.get("is_pilot", 0)),
            int(item.get("priority", 100)),
            item.get("latest_amendment"),
            now,
            existing["id"],
        ),
    )
    return int(existing["id"])


def is_stage_completed(
    conn: sqlite3.Connection,
    statute_id: int,
    stage: str,
    input_sha256: str,
) -> bool:
    """检查某法规的某阶段是否已完成且输入 SHA-256 未变（防重复扣费）。"""
    row = conn.execute(
        "SELECT status, input_sha256 FROM pipeline_checkpoints "
        "WHERE statute_id = ? AND stage = ?",
        (statute_id, stage),
    ).fetchone()
    if row is None:
        return False
    return row["status"] == "completed" and row["input_sha256"] == input_sha256


def set_checkpoint(
    conn: sqlite3.Connection,
    statute_id: int,
    stage: str,
    status: str,
    input_sha256: str,
    output_ref: str | None = None,
    batch_job_id: str | None = None,
    error_message: str | None = None,
) -> None:
    """写入或更新断点状态。"""
    conn.execute(
        """
        INSERT INTO pipeline_checkpoints (
            statute_id, stage, status, input_sha256, output_ref,
            batch_job_id, error_message, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(statute_id, stage) DO UPDATE SET
            status = excluded.status,
            input_sha256 = excluded.input_sha256,
            output_ref = COALESCE(excluded.output_ref, pipeline_checkpoints.output_ref),
            batch_job_id = COALESCE(excluded.batch_job_id, pipeline_checkpoints.batch_job_id),
            error_message = excluded.error_message,
            updated_at = excluded.updated_at
        """,
        (
            statute_id,
            stage,
            status,
            input_sha256,
            output_ref,
            batch_job_id,
            error_message,
            utc_now_iso(),
        ),
    )


def replace_statute_chunks(
    conn: sqlite3.Connection,
    statute_id: int,
    chunks: list[dict[str, Any]],
) -> list[int]:
    """替换某法规的分块并同步 FTS5 索引。"""
    conn.execute("DELETE FROM chunks_fts WHERE statute_id = ?", (statute_id,))
    conn.execute("DELETE FROM chunks_zh_fts WHERE statute_id = ?", (statute_id,))
    conn.execute("DELETE FROM statute_chunks WHERE statute_id = ?", (statute_id,))

    statute = conn.execute(
        "SELECT title_en, title_zh, chapter_no, act_no, gn_no FROM statutes WHERE id = ?",
        (statute_id,),
    ).fetchone()
    now = utc_now_iso()
    chunk_ids: list[int] = []
    for idx, ch in enumerate(chunks):
        text_en = ch["text_en"]
        c_hash = sha256_text(text_en)
        cur = conn.execute(
            """
            INSERT INTO statute_chunks (
                statute_id, chunk_index, section_ref, source_type,
                text_en, char_count, chunk_sha256, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                statute_id,
                idx,
                ch.get("section_ref", ""),
                ch["source_type"],
                text_en,
                len(text_en),
                c_hash,
                now,
            ),
        )
        chunk_id = int(cur.lastrowid)
        chunk_ids.append(chunk_id)
        if statute is not None:
            conn.execute(
                """
                INSERT INTO chunks_fts (
                    statute_id, chunk_id, title_en, title_zh,
                    chapter_no, act_no, gn_no, section_ref, text_en, text_zh
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    statute_id,
                    chunk_id,
                    statute["title_en"] or "",
                    statute["title_zh"] or "",
                    statute["chapter_no"] or "",
                    statute["act_no"] or "",
                    statute["gn_no"] or "",
                    ch.get("section_ref", "") or "",
                    text_en,
                    "",
                ),
            )
    return chunk_ids


def upsert_translation(
    conn: sqlite3.Connection,
    statute_id: int,
    chunk_id: int,
    text_zh: str,
    provider: str,
    input_sha256: str,
    qa_status: str = "unverified",
    qa_notes: str | None = None,
    round1_text_zh: str | None = None,
) -> None:
    """写入中文翻译（含质检状态与说明）并同步更新 FTS5 中的 text_zh。"""
    conn.execute(
        """
        INSERT INTO translations (
            chunk_id, statute_id, text_zh, provider, input_sha256,
            qa_status, qa_notes, round1_text_zh, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(chunk_id, provider) DO UPDATE SET
            text_zh = excluded.text_zh,
            input_sha256 = excluded.input_sha256,
            qa_status = excluded.qa_status,
            qa_notes = excluded.qa_notes,
            round1_text_zh = COALESCE(excluded.round1_text_zh, translations.round1_text_zh),
            created_at = excluded.created_at
        """,
        (
            chunk_id,
            statute_id,
            text_zh,
            provider,
            input_sha256,
            qa_status,
            qa_notes,
            round1_text_zh,
            utc_now_iso(),
        ),
    )
    conn.execute(
        "UPDATE chunks_fts SET text_zh = ? WHERE chunk_id = ?",
        (text_zh, chunk_id),
    )
    row = conn.execute(
        """
        SELECT COALESCE(s.title_zh, '') AS title_zh,
               COALESCE(c.section_ref, '') AS section_ref
        FROM statute_chunks c
        JOIN statutes s ON s.id = c.statute_id
        WHERE c.id = ?
        """,
        (chunk_id,),
    ).fetchone()
    conn.execute("DELETE FROM chunks_zh_fts WHERE chunk_id = ?", (chunk_id,))
    if text_zh:
        conn.execute(
            """
            INSERT INTO chunks_zh_fts (statute_id, chunk_id, title_zh, section_ref, text_zh)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                statute_id,
                chunk_id,
                row["title_zh"] if row else "",
                row["section_ref"] if row else "",
                text_zh,
            ),
        )


def upsert_compliance_summary(
    conn: sqlite3.Connection,
    statute_id: int,
    summary_zh: str,
    key_obligations: list[str],
    amendment_relations: list[dict[str, Any]],
    model: str,
    input_sha256: str,
) -> None:
    """写入 Gemini 3.8 合规摘要与修订关系。"""
    conn.execute(
        """
        INSERT INTO compliance_summaries (
            statute_id, summary_zh, key_obligations_json,
            amendment_relations_json, model, input_sha256, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(statute_id, model) DO UPDATE SET
            summary_zh = excluded.summary_zh,
            key_obligations_json = excluded.key_obligations_json,
            amendment_relations_json = excluded.amendment_relations_json,
            input_sha256 = excluded.input_sha256,
            created_at = excluded.created_at
        """,
        (
            statute_id,
            summary_zh,
            json.dumps(key_obligations, ensure_ascii=False),
            json.dumps(amendment_relations, ensure_ascii=False),
            model,
            input_sha256,
            utc_now_iso(),
        ),
    )
    conn.execute("DELETE FROM statute_relations WHERE source_statute_id = ?", (statute_id,))
    now = utc_now_iso()
    for rel in amendment_relations:
        conn.execute(
            """
            INSERT INTO statute_relations (
                source_statute_id, relation_type, target_ref, notes, created_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (
                statute_id,
                rel.get("relation_type", "related"),
                rel.get("target_ref", ""),
                rel.get("notes", ""),
                now,
            ),
        )
    sync_summary_fts(conn, statute_id)


def sync_summary_fts(conn: sqlite3.Connection, statute_id: int) -> None:
    """将指定法规的中文合规摘要与关键义务同步写入 summaries_fts 索引。"""
    conn.execute("DELETE FROM summaries_fts WHERE statute_id = ?", (statute_id,))
    row = conn.execute(
        """
        SELECT s.id AS statute_id, s.title_en, s.title_zh,
               s.chapter_no, s.act_no, s.gn_no,
               cs.summary_zh, cs.key_obligations_json
        FROM compliance_summaries cs
        JOIN statutes s ON s.id = cs.statute_id
        WHERE cs.statute_id = ?
        ORDER BY cs.id DESC
        LIMIT 1
        """,
        (statute_id,),
    ).fetchone()
    if row is None:
        return
    obligations_text = ""
    if row["key_obligations_json"]:
        try:
            items = json.loads(row["key_obligations_json"])
            if isinstance(items, list):
                obligations_text = "\n".join(str(x) for x in items)
        except json.JSONDecodeError:
            obligations_text = str(row["key_obligations_json"])

    conn.execute(
        """
        INSERT INTO summaries_fts (
            statute_id, title_en, title_zh, chapter_no, act_no, gn_no,
            summary_zh, key_obligations_text
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            row["statute_id"],
            row["title_en"] or "",
            row["title_zh"] or "",
            row["chapter_no"] or "",
            row["act_no"] or "",
            row["gn_no"] or "",
            row["summary_zh"] or "",
            obligations_text,
        ),
    )


def rebuild_summaries_fts(conn: sqlite3.Connection) -> int:
    """全量重建 summaries_fts 索引，返回同步的摘要法规数。"""
    conn.execute("DELETE FROM summaries_fts")
    rows = conn.execute("SELECT DISTINCT statute_id FROM compliance_summaries").fetchall()
    for r in rows:
        sync_summary_fts(conn, int(r["statute_id"]))
    return len(rows)


def upsert_embedding(
    conn: sqlite3.Connection,
    statute_id: int,
    chunk_id: int,
    vector_blob: bytes,
    dimensions: int,
    model: str,
    input_sha256: str,
) -> None:
    """写入向量索引 BLOB。"""
    conn.execute(
        """
        INSERT INTO embeddings (
            chunk_id, statute_id, model, dimensions, vector_blob, input_sha256, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(chunk_id, model) DO UPDATE SET
            vector_blob = excluded.vector_blob,
            dimensions = excluded.dimensions,
            input_sha256 = excluded.input_sha256,
            created_at = excluded.created_at
        """,
        (chunk_id, statute_id, model, dimensions, vector_blob, input_sha256, utc_now_iso()),
    )


def get_db_stats(conn: sqlite3.Connection) -> dict[str, Any]:
    """返回数据库当前统计概览。"""
    total = conn.execute("SELECT COUNT(*) FROM statutes").fetchone()[0]
    pilot = conn.execute("SELECT COUNT(*) FROM statutes WHERE is_pilot = 1").fetchone()[0]
    with_url = conn.execute(
        "SELECT COUNT(*) FROM statutes WHERE tanzlii_url IS NOT NULL OR pdf_url IS NOT NULL"
    ).fetchone()[0]
    chunks = conn.execute("SELECT COUNT(*) FROM statute_chunks").fetchone()[0]
    translations = conn.execute("SELECT COUNT(*) FROM translations").fetchone()[0]
    summaries = conn.execute("SELECT COUNT(*) FROM compliance_summaries").fetchone()[0]
    embeddings = conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0]

    by_category = [
        dict(row)
        for row in conn.execute(
            "SELECT COALESCE(category, '未分类') AS category, COUNT(*) AS cnt "
            "FROM statutes GROUP BY COALESCE(category, '未分类') ORDER BY cnt DESC"
        ).fetchall()
    ]
    by_origin = [
        dict(row)
        for row in conn.execute(
            "SELECT source_origin, COUNT(*) AS cnt FROM statutes GROUP BY source_origin"
        ).fetchall()
    ]
    return {
        "total_statutes": total,
        "pilot_statutes": pilot,
        "with_url": with_url,
        "chunks": chunks,
        "translations": translations,
        "summaries": summaries,
        "embeddings": embeddings,
        "by_category": by_category,
        "by_origin": by_origin,
    }
