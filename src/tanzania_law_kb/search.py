"""100% 离线本地检索模块：支持 FTS5（含中文摘要）、numpy 矩阵向量检索、中英法律术语映射与精确查法条。"""

from __future__ import annotations

import os
import re
import sqlite3
from dataclasses import dataclass
from typing import Any

import numpy as np

from tanzania_law_kb.config import Settings
from tanzania_law_kb.cost_ledger import (
    DEFAULT_BUDGET_CAP_USD,
    PRICE_EMBEDDING_001_BATCH_PER_1M,
    BudgetExceededError,
    ensure_within_budget,
    record_cost,
)
from tanzania_law_kb.reader import format_citation

_CAP_RE = re.compile(r"\b(?:Chapter|Cap\.?)\s*(\d+[A-Z]?)\b", re.I)
_ACT_RE = re.compile(r"\bAct\s+No\.?\s*(\d+)\s+of\s+(\d{4})\b", re.I)
_GN_RE = re.compile(r"\bGN\.?\s*No\.?\s*(\d+)\s+of\s+(\d{4})\b", re.I)
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")

DEFAULT_SNIPPET_CHARS = 600

# 100% 离线中英法律术语映射表（覆盖矿业/劳动/税务/环评/土地/投资/移民/公司/安全）
_ZH_EN_LEGAL_MAP: dict[str, tuple[str, ...]] = {
    # 矿业
    "采矿权": ("mining licence", "special mining licence", "mineral right"),
    "探矿权": ("prospecting licence", "mineral right"),
    "矿业": ("mining", "mineral", "minerals"),
    "特许权使用费": ("royalty", "royalties"),
    "矿区": ("mining area", "mineral right", "surface rights"),
    "本地成分": ("local content", "indigenous"),
    "选矿": ("mineral processing", "beneficiation", "smelting"),
    "矿业委员会": ("Mining Commission",),
    "干股": ("free carried interest", "government participation"),
    # 环评与安全
    "环评": ("environmental impact assessment", "EIA", "NEMC"),
    "环境": ("environmental", "environment", "NEMC"),
    "炸药": ("explosives", "blasting"),
    "高压容器": ("pressure vessel", "compressed gas", "boiler"),
    "职业安全": ("occupational health", "safety", "OSHA"),
    "安全生产": ("occupational health", "safety", "workplace"),
    "森林": ("forest", "forest reserve", "forestry"),
    # 劳动与移民
    "劳动": ("employment", "labour", "employee", "employer"),
    "劳工": ("employment", "labour", "workplace"),
    "解雇": ("termination", "unfair termination", "dismissal"),
    "加班": ("overtime", "working hours"),
    "社保": ("social security", "NSSF"),
    "外籍员工": ("non-citizen", "work permit", "residence permit"),
    "工作许可": ("work permit", "non-citizen"),
    "居留许可": ("residence permit", "immigration"),
    "签证": ("visa", "immigration", "permit"),
    "移民": ("immigration", "permit"),
    # 税务与海关
    "所得税": ("income tax", "corporate tax", "withholding tax"),
    "预提税": ("withholding tax",),
    "增值税": ("value added tax", "VAT"),
    "关税": ("customs", "import duty", "excise"),
    "印花税": ("stamp duty",),
    "税务": ("tax", "revenue", "TRA"),
    "出口": ("export", "customs"),
    "进口": ("import", "customs"),
    # 土地与投资与公司
    "土地": ("land", "right of occupancy", "lease"),
    "村庄土地": ("village land",),
    "征地": ("land acquisition", "compensation"),
    "投资": ("investment", "TIC", "investor"),
    "独资": ("wholly owned", "foreign investor", "minimum capital"),
    "公司注册": ("incorporation", "company", "BRELA", "registrar"),
    "公司": ("company", "companies", "director", "shareholder"),
    "董事": ("director", "board"),
    "股权": ("share", "shares", "equity"),
    "仲裁": ("arbitration", "dispute"),
    "数据保护": ("personal data", "data protection"),
    "反洗钱": ("money laundering", "anti-money laundering"),
    "反腐败": ("corruption", "bribery"),
    "合同": ("contract", "agreement"),
}


@dataclass(frozen=True)
class SearchFilter:
    """统一检索过滤条件。"""

    chapter_no: str | None = None
    category: str | None = None
    year: int | None = None
    doc_type: str = "all"  # all | principal | subsidiary
    pilot_only: bool = False
    full: bool = False


def has_chinese(text: str) -> bool:
    return bool(_CJK_RE.search(text))


def expand_chinese_query(query: str) -> list[str]:
    """基于离线法律词表将中文查询扩展为英文检索词。"""
    if not has_chinese(query):
        return []
    expanded: list[str] = []
    seen: set[str] = set()
    for zh_term, en_terms in _ZH_EN_LEGAL_MAP.items():
        if zh_term in query:
            for term in en_terms:
                low = term.lower()
                if low not in seen:
                    seen.add(low)
                    expanded.append(term)
    return expanded


def _build_statute_filter_sql(
    flt: SearchFilter | None,
    alias: str = "s",
) -> tuple[list[str], list[Any]]:
    """构造可复用的 SQL WHERE 过滤子句。"""
    if flt is None:
        return [], []
    clauses: list[str] = []
    params: list[Any] = []

    if flt.chapter_no:
        cap_m = _CAP_RE.search(flt.chapter_no)
        cap_val = f"Chapter {cap_m.group(1)}" if cap_m else flt.chapter_no.strip()
        clauses.append(
            f"(LOWER(COALESCE({alias}.chapter_no, '')) = LOWER(?) "
            f"OR LOWER({alias}.slug) = LOWER(?) "
            f"OR LOWER(COALESCE({alias}.act_no, '')) = LOWER(?) "
            f"OR LOWER(COALESCE({alias}.gn_no, '')) = LOWER(?))"
        )
        params.extend([cap_val, flt.chapter_no.strip(), flt.chapter_no.strip(), flt.chapter_no.strip()])

    if flt.category:
        clauses.append(f"COALESCE({alias}.category, '') LIKE ?")
        params.append(f"%{flt.category.strip()}%")

    if flt.year is not None:
        clauses.append(f"{alias}.year = ?")
        params.append(int(flt.year))

    if flt.doc_type == "principal":
        clauses.append(f"({alias}.gn_no IS NULL AND {alias}.slug NOT LIKE '%/gn/%')")
    elif flt.doc_type == "subsidiary":
        clauses.append(f"({alias}.gn_no IS NOT NULL OR {alias}.slug LIKE '%/gn/%')")

    if flt.pilot_only:
        clauses.append(f"{alias}.is_pilot = 1")

    return clauses, params


def _clip_text(text: str | None, full: bool, max_chars: int = DEFAULT_SNIPPET_CHARS) -> str:
    if not text:
        return ""
    if full or len(text) <= max_chars:
        return text
    return text[:max_chars].rstrip() + "..."


def _attach_citation_and_hint(conn: sqlite3.Connection, item: dict[str, Any]) -> dict[str, Any]:
    """补充标准出处与修订提示（利用已有字段，零额外开销）。"""
    item["citation"] = format_citation(item, item.get("section_ref") or None)
    if item.get("latest_amendment"):
        item["amendment_hint"] = f"已知修订记录: {item['latest_amendment']}"
    else:
        sid = item.get("statute_id")
        if sid is not None:
            rel_cnt = conn.execute(
                "SELECT COUNT(*) FROM statute_relations WHERE source_statute_id = ? OR target_statute_id = ?",
                (int(sid), int(sid)),
            ).fetchone()[0]
            if rel_cnt > 0:
                item["amendment_hint"] = f"存在 {rel_cnt} 条关联修订/附属关系（可用 amendments 命令查看）"
    return item


def search_exact(
    conn: sqlite3.Connection,
    query: str,
    limit: int = 10,
    flt: SearchFilter | None = None,
) -> list[dict[str, Any]]:
    """按 Chapter / Act No. / GN No. 或标题精确检索法规。"""
    q = query.strip()
    if not q:
        return []

    cap_m = _CAP_RE.search(q)
    act_m = _ACT_RE.search(q)
    gn_m = _GN_RE.search(q)

    conditions: list[str] = []
    params: list[Any] = []

    if cap_m:
        conditions.append("LOWER(s.chapter_no) = LOWER(?)")
        params.append(f"Chapter {cap_m.group(1)}")
    if act_m:
        conditions.append("LOWER(s.act_no) = LOWER(?)")
        params.append(f"Act No. {act_m.group(1)} of {act_m.group(2)}")
    if gn_m:
        conditions.append("LOWER(s.gn_no) = LOWER(?)")
        params.append(f"GN No. {gn_m.group(1)} of {gn_m.group(2)}")

    if not conditions:
        like_pat = f"%{q}%"
        conditions.append(
            "(s.title_en LIKE ? OR COALESCE(s.title_zh, '') LIKE ? "
            "OR COALESCE(s.chapter_no, '') LIKE ? OR COALESCE(s.act_no, '') LIKE ? "
            "OR COALESCE(s.gn_no, '') LIKE ?)"
        )
        params.extend([like_pat, like_pat, like_pat, like_pat, like_pat])

    flt_clauses, flt_params = _build_statute_filter_sql(flt, alias="s")
    where_sql = f"({' OR '.join(conditions)})"
    if flt_clauses:
        where_sql += " AND " + " AND ".join(flt_clauses)
        params.extend(flt_params)

    sql = f"""
        SELECT s.id AS statute_id, s.slug, s.title_en, s.title_zh, s.category,
               s.chapter_no, s.act_no, s.gn_no, s.year, s.latest_amendment,
               s.tanzlii_url, s.pdf_url, cs.summary_zh
        FROM statutes s
        LEFT JOIN compliance_summaries cs ON cs.statute_id = s.id
        WHERE {where_sql}
        ORDER BY s.is_pilot DESC, s.priority ASC, s.id ASC
        LIMIT ?
    """
    params.append(limit)
    rows = conn.execute(sql, params).fetchall()
    full = flt.full if flt else False
    out = []
    for r in rows:
        d = dict(r, match_mode="exact", score=1.0)
        if d.get("summary_zh"):
            d["summary_zh"] = _clip_text(d["summary_zh"], full=full)
        out.append(_attach_citation_and_hint(conn, d))
    return out


def _sanitize_fts_query(query: str, extra_terms: list[str] | None = None) -> str:
    tokens = re.findall(r"[\w\u4e00-\u9fff]+", query)
    parts = [f'"{t}"' for t in tokens]
    if extra_terms:
        for term in extra_terms:
            clean = term.replace('"', "").strip()
            if clean:
                parts.append(f'"{clean}"')
    # 去重保序
    seen: set[str] = set()
    deduped = []
    for p in parts:
        if p not in seen:
            seen.add(p)
            deduped.append(p)
    return " OR ".join(deduped)


def _search_summaries(
    conn: sqlite3.Connection,
    query: str,
    limit: int,
    flt: SearchFilter | None = None,
) -> list[dict[str, Any]]:
    """检索 compliance_summaries（优先 trigram FTS5，短中文词自动降级 LIKE）。"""
    q = query.strip()
    if not q:
        return []

    flt_clauses, flt_params = _build_statute_filter_sql(flt, alias="s")
    full = flt.full if flt else False
    results: list[dict[str, Any]] = []
    seen_statutes: set[int] = set()

    # 提取长度 >= 3 的中文或英文片段用于 trigram FTS5
    trigram_tokens = [t for t in re.findall(r"[\w\u4e00-\u9fff]+", q) if len(t) >= 3]
    if trigram_tokens:
        fts_q = " OR ".join(f'"{t}"' for t in trigram_tokens)
        where_parts = ["summaries_fts MATCH ?", *flt_clauses]
        sql = f"""
            SELECT sf.statute_id, s.slug, s.title_en, s.title_zh, s.category,
                   s.chapter_no, s.act_no, s.gn_no, s.year, s.latest_amendment,
                   s.tanzlii_url, sf.summary_zh, sf.key_obligations_text,
                   bm25(summaries_fts) AS bm25_score
            FROM summaries_fts sf
            JOIN statutes s ON s.id = sf.statute_id
            WHERE {' AND '.join(where_parts)}
            ORDER BY bm25_score ASC
            LIMIT ?
        """
        try:
            rows = conn.execute(sql, [fts_q, *flt_params, limit]).fetchall()
            for r in rows:
                sid = int(r["statute_id"])
                seen_statutes.add(sid)
                d = dict(r)
                d["chunk_id"] = None
                d["section_ref"] = ""
                d["snippet_en"] = ""
                d["snippet_zh"] = _clip_text(
                    f"{d.pop('summary_zh', '')}\n{d.pop('key_obligations_text', '')}".strip(),
                    full=full,
                )
                d["match_mode"] = "summary_fts"
                d["score"] = round(-float(d.pop("bm25_score")) + 2.0, 4)
                results.append(_attach_citation_and_hint(conn, d))
        except sqlite3.OperationalError:
            pass

    # 对 1~2 字中文词（如 "矿业"、"环评"、"税务"）或 trigram 未命中时，在 34 条摘要上执行精确 LIKE
    zh_tokens = _CJK_RE.findall(q)
    short_tokens = [t for t in zh_tokens if len(t) < 3] or (zh_tokens if not results else [])
    if short_tokens:
        like_conds: list[str] = []
        like_params: list[Any] = []
        for tok in short_tokens:
            pat = f"%{tok}%"
            like_conds.append(
                "(cs.summary_zh LIKE ? OR COALESCE(cs.key_obligations_json, '') LIKE ? "
                "OR COALESCE(s.title_zh, '') LIKE ?)"
            )
            like_params.extend([pat, pat, pat])

        where_parts = [f"({' OR '.join(like_conds)})", *flt_clauses]
        sql = f"""
            SELECT cs.statute_id, s.slug, s.title_en, s.title_zh, s.category,
                   s.chapter_no, s.act_no, s.gn_no, s.year, s.latest_amendment,
                   s.tanzlii_url, cs.summary_zh, cs.key_obligations_json
            FROM compliance_summaries cs
            JOIN statutes s ON s.id = cs.statute_id
            WHERE {' AND '.join(where_parts)}
            ORDER BY s.is_pilot DESC, s.priority ASC
            LIMIT ?
        """
        for r in conn.execute(sql, [*like_params, *flt_params, limit]).fetchall():
            sid = int(r["statute_id"])
            if sid in seen_statutes:
                continue
            seen_statutes.add(sid)
            d = dict(r)
            d["chunk_id"] = None
            d["section_ref"] = ""
            d["snippet_en"] = ""
            d["snippet_zh"] = _clip_text(
                f"{d.pop('summary_zh', '')}\n{d.pop('key_obligations_json', '') or ''}".strip(),
                full=full,
            )
            d["match_mode"] = "summary_zh_like"
            d["score"] = 1.8
            results.append(_attach_citation_and_hint(conn, d))

    return results[:limit]


def search_fts(
    conn: sqlite3.Connection,
    query: str,
    limit: int = 10,
    flt: SearchFilter | None = None,
) -> list[dict[str, Any]]:
    """使用 SQLite FTS5 进行 100% 离线全文检索（含英文分块 + 中文合规摘要 + 术语映射扩展）。"""
    q = query.strip()
    if not q:
        return []

    expanded_en = expand_chinese_query(q)
    fts_q = _sanitize_fts_query(q, extra_terms=expanded_en)
    full = flt.full if flt else False
    flt_clauses, flt_params = _build_statute_filter_sql(flt, alias="s")

    results: list[dict[str, Any]] = []
    if fts_q:
        where_parts = ["chunks_fts MATCH ?", *flt_clauses]
        sql = f"""
            SELECT f.statute_id, f.chunk_id, s.slug, s.title_en, s.title_zh, s.category,
                   s.chapter_no, s.act_no, s.gn_no, s.year, s.latest_amendment,
                   s.tanzlii_url, f.section_ref,
                   f.text_en AS raw_text_en,
                   f.text_zh AS raw_text_zh,
                   bm25(chunks_fts) AS bm25_score
            FROM chunks_fts f
            JOIN statutes s ON s.id = f.statute_id
            WHERE {' AND '.join(where_parts)}
            ORDER BY bm25_score ASC
            LIMIT ?
        """
        for r in conn.execute(sql, [fts_q, *flt_params, limit]).fetchall():
            d = dict(r)
            d["snippet_en"] = _clip_text(d.pop("raw_text_en", ""), full=full)
            d["snippet_zh"] = _clip_text(d.pop("raw_text_zh", ""), full=full)
            d["match_mode"] = "fts5_zh_mapped" if expanded_en else "fts5"
            d["score"] = round(-float(d.pop("bm25_score")), 4)
            results.append(_attach_citation_and_hint(conn, d))

    # 中文正文 trigram FTS5 检索（>= 3 字词组）与短中文词（1~2 字）精准补充
    if has_chinese(q):
        zh_seen_cids: set[int] = {
            int(r["chunk_id"]) for r in results if r.get("chunk_id") is not None
        }
        zh_trigram_tokens = [t for t in _CJK_RE.findall(q) if len(t) >= 3]
        if zh_trigram_tokens:
            zh_fts_q = " OR ".join(f'"{t}"' for t in zh_trigram_tokens)
            where_parts = ["chunks_zh_fts MATCH ?", *flt_clauses]
            zh_sql = f"""
                SELECT zf.statute_id, zf.chunk_id, s.slug, s.title_en, s.title_zh, s.category,
                       s.chapter_no, s.act_no, s.gn_no, s.year, s.latest_amendment,
                       s.tanzlii_url, zf.section_ref,
                       c.text_en AS raw_text_en,
                       zf.text_zh AS raw_text_zh,
                       bm25(chunks_zh_fts) AS bm25_score
                FROM chunks_zh_fts zf
                JOIN statutes s ON s.id = zf.statute_id
                JOIN statute_chunks c ON c.id = zf.chunk_id
                WHERE {' AND '.join(where_parts)}
                ORDER BY bm25_score ASC
                LIMIT ?
            """
            try:
                for r in conn.execute(zh_sql, [zh_fts_q, *flt_params, limit]).fetchall():
                    cid = int(r["chunk_id"])
                    if cid in zh_seen_cids:
                        continue
                    zh_seen_cids.add(cid)
                    d = dict(r)
                    d["snippet_en"] = _clip_text(d.pop("raw_text_en", ""), full=full)
                    d["snippet_zh"] = _clip_text(d.pop("raw_text_zh", ""), full=full)
                    d["match_mode"] = "fts5_zh_trigram"
                    d["score"] = round(-float(d.pop("bm25_score")) + 1.5, 4)
                    results.append(_attach_citation_and_hint(conn, d))
            except sqlite3.OperationalError:
                pass
        else:
            short_zh = [t for t in _CJK_RE.findall(q) if 1 <= len(t) <= 2]
            if short_zh:
                like_conds = []
                like_params: list[Any] = []
                for tok in short_zh:
                    pat = f"%{tok}%"
                    like_conds.append(
                        "(COALESCE(t.text_zh, '') LIKE ? OR COALESCE(s.title_zh, '') LIKE ?)"
                    )
                    like_params.extend([pat, pat])
                where_parts = [f"({' OR '.join(like_conds)})", *flt_clauses]
                short_sql = f"""
                    SELECT c.statute_id, c.id AS chunk_id, s.slug, s.title_en, s.title_zh, s.category,
                           s.chapter_no, s.act_no, s.gn_no, s.year, s.latest_amendment,
                           s.tanzlii_url, c.section_ref,
                           c.text_en AS raw_text_en,
                           COALESCE(t.text_zh, '') AS raw_text_zh
                    FROM statute_chunks c
                    JOIN statutes s ON s.id = c.statute_id
                    LEFT JOIN translations t ON t.chunk_id = c.id
                    WHERE {' AND '.join(where_parts)}
                    ORDER BY s.is_pilot DESC, s.priority ASC, c.id ASC
                    LIMIT ?
                """
                for r in conn.execute(short_sql, [*like_params, *flt_params, limit]).fetchall():
                    cid = int(r["chunk_id"])
                    if cid in zh_seen_cids:
                        continue
                    zh_seen_cids.add(cid)
                    d = dict(r)
                    d["snippet_en"] = _clip_text(d.pop("raw_text_en", ""), full=full)
                    d["snippet_zh"] = _clip_text(d.pop("raw_text_zh", ""), full=full)
                    d["match_mode"] = "zh_short_like"
                    d["score"] = 1.6
                    results.append(_attach_citation_and_hint(conn, d))

    # 融合中文摘要检索结果
    summary_hits = _search_summaries(conn, q, limit=limit, flt=flt)
    if summary_hits or results:
        combined = summary_hits + results
        combined.sort(key=lambda x: x["score"], reverse=True)
        results = combined[:limit]

    # 若仍为空且含中文，兜底 LIKE 检索 translations 与 title_zh
    if not results and has_chinese(q):
        like_pat = f"%{q}%"
        where_parts = ["(COALESCE(t.text_zh, '') LIKE ? OR COALESCE(s.title_zh, '') LIKE ?)", *flt_clauses]
        fallback_sql = f"""
            SELECT c.statute_id, c.id AS chunk_id, s.slug, s.title_en, s.title_zh, s.category,
                   s.chapter_no, s.act_no, s.gn_no, s.year, s.latest_amendment,
                   s.tanzlii_url, c.section_ref,
                   c.text_en AS raw_text_en,
                   COALESCE(t.text_zh, '') AS raw_text_zh
            FROM statute_chunks c
            JOIN statutes s ON s.id = c.statute_id
            LEFT JOIN translations t ON t.chunk_id = c.id
            WHERE {' AND '.join(where_parts)}
            LIMIT ?
        """
        for r in conn.execute(fallback_sql, [like_pat, like_pat, *flt_params, limit]).fetchall():
            d = dict(r)
            d["snippet_en"] = _clip_text(d.pop("raw_text_en", ""), full=full)
            d["snippet_zh"] = _clip_text(d.pop("raw_text_zh", ""), full=full)
            d["match_mode"] = "fts5_cjk_fallback"
            d["score"] = 0.5
            results.append(_attach_citation_and_hint(conn, d))

    return results[:limit]


DEFAULT_VECTOR_MODEL = "BAAI/bge-m3"

# 进程级向量矩阵缓存：(db_path, model, dim) -> (row_count, max_id, chunk_ids_arr, unit_matrix)
_VECTOR_MATRIX_CACHE: dict[
    tuple[str, str, int],
    tuple[int, int, np.ndarray, np.ndarray],
] = {}

# 进程级本地 ONNX 模型缓存：model_dir -> (ort_session, tokenizer)
_ONNX_SESSION_CACHE: dict[str, tuple[Any, Any]] = {}


def clear_vector_cache() -> None:
    """清空进程级向量矩阵缓存（测试或重新灌库后使用）。"""
    _VECTOR_MATRIX_CACHE.clear()


def _decode_vector_blob(blob: bytes, dim: int) -> np.ndarray | None:
    """兼容解码 float16（2*dim bytes）与 float32（4*dim bytes）向量。"""
    if len(blob) == dim * 2:
        return np.frombuffer(blob, dtype=np.float16).astype(np.float32)
    if len(blob) == dim * 4:
        return np.frombuffer(blob, dtype=np.float32)
    return None


def _get_cached_unit_matrix(
    conn: sqlite3.Connection,
    model: str,
    dim: int,
) -> tuple[np.ndarray, np.ndarray] | None:
    """按 (db_path, model, dim) 缓存全量归一化矩阵，毫秒级检索。"""
    db_list = conn.execute("PRAGMA database_list").fetchall()
    db_file = str(db_list[0][2]) if db_list else ":memory:"
    cache_key = (db_file, model, dim)

    stat_row = conn.execute(
        "SELECT COUNT(*) AS cnt, COALESCE(MAX(id), 0) AS max_id FROM embeddings WHERE model = ? AND dimensions = ?",
        (model, dim),
    ).fetchone()
    cnt = int(stat_row["cnt"] or 0)
    max_id = int(stat_row["max_id"] or 0)
    if cnt == 0:
        return None

    cached = _VECTOR_MATRIX_CACHE.get(cache_key)
    if cached is not None and cached[0] == cnt and cached[1] == max_id and db_file != ":memory:":
        return cached[2], cached[3]

    rows = conn.execute(
        "SELECT chunk_id, vector_blob FROM embeddings WHERE model = ? AND dimensions = ? ORDER BY id ASC",
        (model, dim),
    ).fetchall()
    cids: list[int] = []
    vecs: list[np.ndarray] = []
    for r in rows:
        vec = _decode_vector_blob(r["vector_blob"], dim)
        if vec is not None:
            norm = float(np.linalg.norm(vec))
            if norm > 0.0:
                cids.append(int(r["chunk_id"]))
                vecs.append(vec / norm)
    if not vecs:
        return None

    cids_arr = np.asarray(cids, dtype=np.int64)
    unit_mat = np.vstack(vecs).astype(np.float32, copy=False)
    if db_file != ":memory:":
        _VECTOR_MATRIX_CACHE[cache_key] = (cnt, max_id, cids_arr, unit_mat)
    return cids_arr, unit_mat


def search_vector(
    conn: sqlite3.Connection,
    query_vector: np.ndarray,
    limit: int = 10,
    flt: SearchFilter | None = None,
    model: str = DEFAULT_VECTOR_MODEL,
) -> list[dict[str, Any]]:
    """使用 numpy 批量矩阵余弦计算进行 100% 离线毫秒级向量检索（支持缓存与 float16/32）。"""
    q_arr = np.asarray(query_vector, dtype=np.float32).ravel()
    q_norm = float(np.linalg.norm(q_arr))
    if q_norm == 0.0:
        return []
    q_unit = q_arr / q_norm
    dim = int(q_unit.shape[0])

    mat_data = _get_cached_unit_matrix(conn, model=model, dim=dim)
    if mat_data is None:
        return []
    cids_arr, unit_mat = mat_data

    flt_clauses, flt_params = _build_statute_filter_sql(flt, alias="s")
    if flt_clauses:
        allowed_rows = conn.execute(
            f"""
            SELECT c.id AS chunk_id
            FROM statute_chunks c
            JOIN statutes s ON s.id = c.statute_id
            WHERE {' AND '.join(flt_clauses)}
            """,
            flt_params,
        ).fetchall()
        allowed_set = {int(r["chunk_id"]) for r in allowed_rows}
        if not allowed_set:
            return []
        mask = np.isin(cids_arr, list(allowed_set))
        if not np.any(mask):
            return []
        sub_cids = cids_arr[mask]
        sims = unit_mat[mask] @ q_unit
    else:
        sub_cids = cids_arr
        sims = unit_mat @ q_unit

    top_k = min(limit, int(sub_cids.shape[0]))
    if top_k <= 0:
        return []
    top_indices = np.argsort(sims)[::-1][:top_k]
    top_cids = [int(sub_cids[int(i)]) for i in top_indices]
    score_map = {int(sub_cids[int(i)]): round(float(sims[int(i)]), 4) for i in top_indices}

    placeholders = ",".join("?" for _ in top_cids)
    meta_rows = conn.execute(
        f"""
        SELECT c.id AS chunk_id, c.statute_id, c.section_ref, c.text_en,
               COALESCE(t.text_zh, '') AS text_zh,
               s.slug, s.title_en, s.title_zh, s.category,
               s.chapter_no, s.act_no, s.gn_no, s.year, s.latest_amendment, s.tanzlii_url
        FROM statute_chunks c
        JOIN statutes s ON s.id = c.statute_id
        LEFT JOIN translations t ON t.chunk_id = c.id
        WHERE c.id IN ({placeholders})
        """,
        top_cids,
    ).fetchall()
    meta_by_cid = {int(r["chunk_id"]): r for r in meta_rows}

    full = flt.full if flt else False
    scored: list[dict[str, Any]] = []
    for cid in top_cids:
        r = meta_by_cid.get(cid)
        if r is None:
            continue
        item = {
            "statute_id": r["statute_id"],
            "chunk_id": cid,
            "slug": r["slug"],
            "title_en": r["title_en"],
            "title_zh": r["title_zh"],
            "category": r["category"],
            "chapter_no": r["chapter_no"],
            "act_no": r["act_no"],
            "gn_no": r["gn_no"],
            "year": r["year"],
            "latest_amendment": r["latest_amendment"],
            "tanzlii_url": r["tanzlii_url"],
            "section_ref": r["section_ref"],
            "snippet_en": _clip_text(r["text_en"], full=full),
            "snippet_zh": _clip_text(r["text_zh"], full=full),
            "match_mode": f"vector:{model}",
            "score": score_map[cid],
        }
        scored.append(_attach_citation_and_hint(conn, item))
    return scored


def embed_query_local_onnx(
    query: str,
    model_dir: Path,
) -> tuple[np.ndarray | None, str | None]:
    """使用本地 ONNX BGE-M3 模型进行 100% 离线零费用查询向量编码。"""
    q = query.strip()
    if not q:
        return None, "空查询"

    try:
        import onnxruntime as ort
        from tokenizers import Tokenizer
    except ImportError:
        return None, "未安装 local-embed 可选依赖（onnxruntime/tokenizers），已自动降级为 FTS5 检索"

    onnx_file = None
    for cand in ("model_quantized.onnx", "model.onnx"):
        p = model_dir / cand
        if p.is_file():
            onnx_file = p
            break
    tok_file = model_dir / "tokenizer.json"
    if onnx_file is None or not tok_file.is_file():
        return None, f"未在 {model_dir} 找到本地 ONNX 模型文件，已自动降级为 FTS5 检索"

    key = str(onnx_file)
    pair = _ONNX_SESSION_CACHE.get(key)
    if pair is None:
        sess = ort.InferenceSession(str(onnx_file), providers=["CPUExecutionProvider"])
        tok = Tokenizer.from_file(str(tok_file))
        tok.enable_truncation(max_length=512)
        pair = (sess, tok)
        _ONNX_SESSION_CACHE[key] = pair
    sess, tok = pair

    enc = tok.encode(q)
    input_ids = np.asarray([enc.ids], dtype=np.int64)
    attention_mask = np.asarray([enc.attention_mask], dtype=np.int64)
    ort_inputs: dict[str, Any] = {"input_ids": input_ids, "attention_mask": attention_mask}
    input_names = {inp.name for inp in sess.get_inputs()}
    if "token_type_ids" in input_names:
        ort_inputs["token_type_ids"] = np.zeros_like(input_ids, dtype=np.int64)

    outputs = sess.run(None, ort_inputs)
    # BGE-M3 CLS pooling: outputs[0] shape (1, seq_len, 1024) or (1, 1024)
    arr = np.asarray(outputs[0], dtype=np.float32)
    vec = arr[0, 0] if arr.ndim == 3 else arr[0]
    norm = float(np.linalg.norm(vec))
    if norm > 0.0:
        vec = vec / norm
    return vec.astype(np.float32), None


def embed_query(
    query: str,
    settings: Settings,
    conn: sqlite3.Connection | None = None,
    budget_cap_usd: float = DEFAULT_BUDGET_CAP_USD,
) -> tuple[np.ndarray | None, str | None]:
    """默认 100% 离线本地 ONNX BGE-M3 查询编码（零网络、零 API Key、零费用）。"""
    del conn, budget_cap_usd
    return embed_query_local_onnx(query, settings.onnx_model_dir)


def search_hybrid(
    conn: sqlite3.Connection,
    query: str,
    limit: int = 10,
    query_vector: np.ndarray | None = None,
    flt: SearchFilter | None = None,
) -> list[dict[str, Any]]:
    """融合精确编号匹配 + FTS5 全文（含摘要与中文映射）+ 向量余弦相似度（RRF 排序）。"""
    exact_hits = search_exact(conn, query, limit=limit, flt=flt)
    fts_hits = search_fts(conn, query, limit=limit, flt=flt)
    vec_hits = (
        search_vector(conn, query_vector, limit=limit, flt=flt)
        if query_vector is not None
        else []
    )

    rrf_scores: dict[tuple[int, int | None], float] = {}
    payloads: dict[tuple[int, int | None], dict[str, Any]] = {}
    k = 60.0

    for rank, item in enumerate(exact_hits, start=1):
        key = (int(item["statute_id"]), None)
        rrf_scores[key] = rrf_scores.get(key, 0.0) + 1.5 / (k + rank)
        payloads.setdefault(key, item)

    for rank, item in enumerate(fts_hits, start=1):
        cid = int(item["chunk_id"]) if item.get("chunk_id") is not None else -1
        key = (int(item["statute_id"]), cid if cid >= 0 else None)
        rrf_scores[key] = rrf_scores.get(key, 0.0) + 1.0 / (k + rank)
        payloads.setdefault(key, item)

    for rank, item in enumerate(vec_hits, start=1):
        key = (int(item["statute_id"]), int(item["chunk_id"]))
        rrf_scores[key] = rrf_scores.get(key, 0.0) + 1.2 / (k + rank)
        payloads.setdefault(key, item)

    merged = []
    for key, score in sorted(rrf_scores.items(), key=lambda x: x[1], reverse=True)[:limit]:
        entry = dict(payloads[key])
        entry["score"] = round(score, 5)
        merged.append(entry)
    return merged
