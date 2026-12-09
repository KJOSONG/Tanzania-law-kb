"""完整条款阅读与法规导航模块：按条号直达、分块上下文、法规概览与修订链查询。"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

_CAP_RE = re.compile(r"\b(?:Chapter|Cap\.?)\s*(\d+[A-Z]?)\b", re.I)
_ACT_RE = re.compile(r"\bAct\s+No\.?\s*(\d+)\s+of\s+(\d{4})\b", re.I)
_GN_RE = re.compile(r"\bGN\.?\s*No\.?\s*(\d+)\s+of\s+(\d{4})\b", re.I)
_PART_RE = re.compile(r"(?m)^\s*(PART\s+(?:[IVXLCDM]+|\d+)\b[^\n]{0,80})")
_TOC_LINE_RE = re.compile(r"^\s*\d+[A-Z]?\.\s+[A-Z][^\n]{3,90}\.\s*$")


def format_citation(statute: dict[str, Any], section_no: str | None = None) -> str:
    """生成可直接引用的标准坦桑尼亚法条出处。"""
    parts: list[str] = []
    if statute.get("chapter_no"):
        parts.append(str(statute["chapter_no"]))
    if statute.get("act_no"):
        parts.append(str(statute["act_no"]))
    if statute.get("gn_no"):
        parts.append(str(statute["gn_no"]))
    ref_str = " / ".join(parts)
    base = f"{statute['title_en']} ({ref_str})" if ref_str else str(statute["title_en"])
    if statute.get("latest_amendment"):
        base += f", [{statute['latest_amendment']}]"
    if section_no:
        sec = str(section_no).strip()
        if not sec.startswith("§") and not sec.upper().startswith("PART"):
            sec = f"§{sec}"
        base += f", {sec}"
    return base


def _extract_core_keywords(title_en: str) -> str:
    """从法规英文标题提取核心主词用于匹配同主法配套条例/修订案。"""
    cleaned = re.sub(r"\b(The|Act|Regulations|Rules|Order|Amendment|No\.|\d{4})\b", " ", title_en, flags=re.I)
    words = [w for w in re.findall(r"[A-Za-z]{3,}", cleaned)]
    return " ".join(words[:3]).strip()


def resolve_statute(conn: sqlite3.Connection, statute_ref: str | int) -> dict[str, Any] | None:
    """按 id / slug / Chapter / Act No. / GN No. / 标题解析唯一法规。"""
    ref = str(statute_ref).strip()
    if not ref:
        return None

    base_select = """
        SELECT s.*,
               (SELECT COUNT(*) FROM statute_chunks c WHERE c.statute_id = s.id) AS chunk_count,
               (SELECT COUNT(*) FROM compliance_summaries cs WHERE cs.statute_id = s.id) AS has_summary
        FROM statutes s
    """

    if ref.isdigit():
        row = conn.execute(f"{base_select} WHERE s.id = ?", (int(ref),)).fetchone()
        if row is not None:
            return dict(row)

    # 1. 精确 slug 匹配
    row = conn.execute(f"{base_select} WHERE LOWER(s.slug) = LOWER(?)", (ref,)).fetchone()
    if row is not None:
        return dict(row)

    # 2. 编号精确匹配（优先有分块与试点优先级高的主法）
    cap_m = _CAP_RE.search(ref)
    if cap_m:
        cap_norm = f"Chapter {cap_m.group(1)}"
        row = conn.execute(
            f"{base_select} WHERE LOWER(s.chapter_no) = LOWER(?) "
            "ORDER BY chunk_count DESC, s.is_pilot DESC, s.priority ASC, s.id ASC LIMIT 1",
            (cap_norm,),
        ).fetchone()
        if row is not None:
            return dict(row)

    act_m = _ACT_RE.search(ref)
    if act_m:
        act_norm = f"Act No. {act_m.group(1)} of {act_m.group(2)}"
        row = conn.execute(
            f"{base_select} WHERE LOWER(s.act_no) = LOWER(?) "
            "ORDER BY chunk_count DESC, s.is_pilot DESC, s.priority ASC, s.id ASC LIMIT 1",
            (act_norm,),
        ).fetchone()
        if row is not None:
            return dict(row)

    gn_m = _GN_RE.search(ref)
    if gn_m:
        gn_norm = f"GN No. {gn_m.group(1)} of {gn_m.group(2)}"
        row = conn.execute(
            f"{base_select} WHERE LOWER(s.gn_no) = LOWER(?) "
            "ORDER BY chunk_count DESC, s.is_pilot DESC, s.priority ASC, s.id ASC LIMIT 1",
            (gn_norm,),
        ).fetchone()
        if row is not None:
            return dict(row)

    # 3. 标题精确/模糊匹配（优先有正文分块和试点主法）
    like_pat = f"%{ref}%"
    row = conn.execute(
        f"""
        {base_select}
        WHERE LOWER(s.title_en) = LOWER(?)
           OR s.title_en LIKE ?
           OR COALESCE(s.title_zh, '') LIKE ?
           OR s.slug LIKE ?
        ORDER BY
            CASE WHEN LOWER(s.title_en) = LOWER(?) THEN 0 ELSE 1 END,
            CASE WHEN chunk_count > 0 THEN 0 ELSE 1 END,
            s.is_pilot DESC,
            s.priority ASC,
            s.id ASC
        LIMIT 1
        """,
        (ref, like_pat, like_pat, like_pat, ref),
    ).fetchone()
    return dict(row) if row is not None else None


def _build_amendment_data(conn: sqlite3.Connection, statute: dict[str, Any]) -> dict[str, Any]:
    """收集某法规的双向修订关系、同主法关联 GN 条例与后续修订提醒。"""
    sid = int(statute["id"])
    forward = [
        dict(r)
        for r in conn.execute(
            """
            SELECT sr.id, sr.relation_type, sr.target_ref, sr.target_statute_id, sr.notes,
                   ts.title_en AS target_title_en, ts.chapter_no AS target_chapter_no,
                   ts.act_no AS target_act_no, ts.gn_no AS target_gn_no, ts.year AS target_year
            FROM statute_relations sr
            LEFT JOIN statutes ts ON ts.id = sr.target_statute_id
            WHERE sr.source_statute_id = ?
            ORDER BY sr.id ASC
            """,
            (sid,),
        ).fetchall()
    ]

    # 反向匹配：target_statute_id 命中或 target_ref 提及该法规的 Chapter/Act/GN/核心标题
    ref_patterns: list[str] = []
    for field in ("chapter_no", "act_no", "gn_no"):
        val = statute.get(field)
        if val:
            ref_patterns.append(val)
            # 兼容 Cap. 123 / Chapter 123 写法
            m = _CAP_RE.search(val)
            if m:
                ref_patterns.append(f"Cap. {m.group(1)}")
                ref_patterns.append(f"Cap {m.group(1)}")

    reverse_conds = ["sr.target_statute_id = ?"]
    reverse_params: list[Any] = [sid]
    for pat in ref_patterns:
        reverse_conds.append("sr.target_ref LIKE ?")
        reverse_params.append(f"%{pat}%")

    reverse = [
        dict(r)
        for r in conn.execute(
            f"""
            SELECT sr.id, sr.source_statute_id, sr.relation_type, sr.target_ref, sr.notes,
                   ss.slug AS source_slug, ss.title_en AS source_title_en,
                   ss.chapter_no AS source_chapter_no, ss.act_no AS source_act_no,
                   ss.gn_no AS source_gn_no, ss.year AS source_year
            FROM statute_relations sr
            JOIN statutes ss ON ss.id = sr.source_statute_id
            WHERE sr.source_statute_id != ? AND ({' OR '.join(reverse_conds)})
            ORDER BY COALESCE(ss.year, 0) DESC, sr.id ASC
            """,
            [sid, *reverse_params],
        ).fetchall()
    ]

    # 同主法关联 GN 条例 / 后续修订案扫描
    related_statutes: list[dict[str, Any]] = []
    core_kw = _extract_core_keywords(statute["title_en"])
    conds: list[str] = []
    params: list[Any] = [sid]
    if statute.get("chapter_no"):
        conds.append("LOWER(chapter_no) = LOWER(?)")
        params.append(statute["chapter_no"])
    if core_kw and len(core_kw) >= 4:
        conds.append("(title_en LIKE ? AND (gn_no IS NOT NULL OR title_en LIKE '%Amendment%' OR COALESCE(year, 0) >= 2024))")
        params.append(f"%{core_kw}%")

    if conds:
        related_statutes = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT id AS statute_id, slug, title_en, title_zh, chapter_no, act_no, gn_no,
                       year, latest_amendment, tanzlii_url
                FROM statutes
                WHERE id != ? AND ({' OR '.join(conds)})
                ORDER BY COALESCE(year, 0) DESC, is_pilot DESC, priority ASC
                LIMIT 25
                """,
                params,
            ).fetchall()
        ]

    # 判断是否存在 2025/2026 等后续修订或关联修订
    recent_items: list[str] = []
    if statute.get("latest_amendment"):
        recent_items.append(str(statute["latest_amendment"]))
    for r in reverse:
        yr = r.get("source_year") or 0
        if yr >= 2024 or "amend" in (r.get("relation_type") or "").lower():
            label = r.get("source_gn_no") or r.get("source_act_no") or r.get("source_title_en")
            recent_items.append(f"{label} ({r.get('relation_type')})")
    for rs in related_statutes:
        yr = rs.get("year") or 0
        if yr >= 2025 or "amendment" in (rs.get("title_en") or "").lower():
            label = rs.get("gn_no") or rs.get("act_no") or rs.get("title_en")
            if label and label not in recent_items:
                recent_items.append(str(label))

    alert = None
    if recent_items:
        alert = "存在关联修订或配套条例，引用前请核对：" + "；".join(recent_items[:5])

    return {
        "outgoing_relations": forward,
        "incoming_relations": reverse,
        "related_statutes": related_statutes,
        "amendment_alert": alert,
    }


def list_amendments(conn: sqlite3.Connection, statute_ref: str | int) -> dict[str, Any]:
    """查询指定法规的修订链、被修订关系与同主法配套 GN 条例。"""
    statute = resolve_statute(conn, statute_ref)
    if statute is None:
        return {"found": False, "query": str(statute_ref), "error": "未找到匹配的法规"}

    data = _build_amendment_data(conn, statute)
    return {
        "found": True,
        "statute": {
            "statute_id": statute["id"],
            "slug": statute["slug"],
            "title_en": statute["title_en"],
            "title_zh": statute.get("title_zh"),
            "chapter_no": statute.get("chapter_no"),
            "act_no": statute.get("act_no"),
            "gn_no": statute.get("gn_no"),
            "year": statute.get("year"),
            "latest_amendment": statute.get("latest_amendment"),
            "citation": format_citation(statute),
        },
        **data,
    }


def get_statute_overview(conn: sqlite3.Connection, statute_ref: str | int) -> dict[str, Any]:
    """返回法规元数据、中文合规摘要、关键义务、章节/条号清单与关联修订。"""
    statute = resolve_statute(conn, statute_ref)
    if statute is None:
        return {"found": False, "query": str(statute_ref), "error": "未找到匹配的法规"}

    sid = int(statute["id"])
    summary_row = conn.execute(
        "SELECT summary_zh, key_obligations_json, model, created_at "
        "FROM compliance_summaries WHERE statute_id = ? ORDER BY id DESC LIMIT 1",
        (sid,),
    ).fetchone()

    summary_zh = None
    key_obligations: list[str] = []
    summary_model = None
    if summary_row is not None:
        summary_zh = summary_row["summary_zh"]
        summary_model = summary_row["model"]
        if summary_row["key_obligations_json"]:
            try:
                parsed = json.loads(summary_row["key_obligations_json"])
                if isinstance(parsed, list):
                    key_obligations = [str(x) for x in parsed]
            except json.JSONDecodeError:
                key_obligations = [str(summary_row["key_obligations_json"])]

    chunk_rows = conn.execute(
        "SELECT id, chunk_index, section_ref, text_en, char_count "
        "FROM statute_chunks WHERE statute_id = ? ORDER BY chunk_index ASC",
        (sid,),
    ).fetchall()
    emb_count = conn.execute(
        "SELECT COUNT(*) FROM embeddings WHERE statute_id = ?", (sid,)
    ).fetchone()[0]

    # 提取章节 (PART) 与主要条号清单
    parts: list[str] = []
    seen_parts: set[str] = set()
    sections: list[str] = []
    seen_secs: set[str] = set()
    sec_heading_re = re.compile(r"(?m)^\s*(\d+[A-Z]?)\.(?:-\(\d+\)|\s+[A-Z])")

    for r in chunk_rows:
        sref = (r["section_ref"] or "").strip()
        if sref and sref not in seen_parts:
            seen_parts.add(sref)
            parts.append(sref)
        for m in _PART_RE.finditer(r["text_en"]):
            p = re.sub(r"\s+", " ", m.group(1)).strip()
            if p not in seen_parts and len(parts) < 40:
                seen_parts.add(p)
                parts.append(p)
        for m in sec_heading_re.finditer(r["text_en"]):
            sec_num = m.group(1)
            if sec_num not in seen_secs and len(sections) < 120:
                seen_secs.add(sec_num)
                sections.append(sec_num)

    amendments = _build_amendment_data(conn, statute)

    return {
        "found": True,
        "statute": {
            "statute_id": sid,
            "slug": statute["slug"],
            "title_en": statute["title_en"],
            "title_zh": statute.get("title_zh"),
            "category": statute.get("category"),
            "chapter_no": statute.get("chapter_no"),
            "act_no": statute.get("act_no"),
            "gn_no": statute.get("gn_no"),
            "year": statute.get("year"),
            "latest_amendment": statute.get("latest_amendment"),
            "tanzlii_url": statute.get("tanzlii_url"),
            "pdf_url": statute.get("pdf_url"),
            "source_origin": statute.get("source_origin"),
            "is_pilot": bool(statute.get("is_pilot")),
            "citation": format_citation(statute),
        },
        "text_coverage": {
            "chunk_count": len(chunk_rows),
            "total_chars": sum(int(r["char_count"]) for r in chunk_rows),
            "embedding_count": int(emb_count),
        },
        "compliance_summary": {
            "available": summary_zh is not None,
            "model": summary_model,
            "summary_zh": summary_zh,
            "key_obligations": key_obligations,
        },
        "structure": {
            "parts": parts,
            "section_numbers": sections,
        },
        "amendments": amendments,
    }


def _normalize_section_query(section_no: str) -> tuple[str, str]:
    """提取规范化的条号（如 '15' / 'IX'）以及是否带 PART 前缀。"""
    raw = section_no.strip()
    part_m = re.match(r"^(?:part|pt\.?)\s+([IVXLCDM]+|\d+)$", raw, re.I)
    if part_m:
        return part_m.group(1).upper(), "part"
    cleaned = re.sub(r"^(?:section|sec\.?|reg\.?|regulation|article|art\.?|s\.|§)\s*", "", raw, flags=re.I)
    m = re.match(r"^(\d+[A-Z]?)", cleaned, re.I)
    if m:
        return m.group(1).upper(), "section"
    return cleaned.upper(), "text"


_BODY_SECTION_MARKER_RE = re.compile(r"(?m)^\s*\d+[A-Z]?\.\s*-\(\d+\)")


def _is_toc_chunk_for_part(text: str, idx: int, total_chunks: int) -> bool:
    """判断前部包含 PART 标题的分块是否为目录页（而非正文 PART 起点）。"""
    if idx >= max(3, total_chunks // 6):
        return False
    if _BODY_SECTION_MARKER_RE.search(text):
        return False
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return False
    part_lines = sum(1 for ln in lines if re.match(r"^PART\s+(?:[IVXLCDM]+|\d+)\b", ln, re.I))
    toc_lines = sum(1 for ln in lines if _TOC_LINE_RE.match(ln))
    has_toc_header = "ARRANGEMENT OF SECTIONS" in text.upper() or "TABLE OF CONTENTS" in text.upper()
    return has_toc_header or part_lines >= 3 or toc_lines >= 4


def _fetch_chunk_translations(
    conn: sqlite3.Connection,
    chunk_ids: list[int],
) -> dict[int, dict[str, Any]]:
    """批量读取分块的最新中文精译与质检元数据（向后兼容未迁移旧表）。"""
    if not chunk_ids:
        return {}
    cols = {r[1] for r in conn.execute("PRAGMA table_info(translations)").fetchall()}
    has_qa = "qa_status" in cols and "qa_notes" in cols
    placeholders = ",".join("?" for _ in chunk_ids)
    select_qa = "qa_status, qa_notes" if has_qa else "'unverified' AS qa_status, NULL AS qa_notes"
    rows = conn.execute(
        f"""
        SELECT chunk_id, text_zh, provider, {select_qa}, created_at, id
        FROM translations
        WHERE chunk_id IN ({placeholders})
        ORDER BY
            CASE WHEN { "qa_status IN ('revised', 'passed')" if has_qa else "0" } THEN 0 ELSE 1 END,
            created_at DESC,
            id DESC
        """,
        chunk_ids,
    ).fetchall()
    out: dict[int, dict[str, Any]] = {}
    for r in rows:
        cid = int(r["chunk_id"])
        if cid not in out:
            out[cid] = {
                "text_zh": r["text_zh"],
                "provider": r["provider"],
                "qa_status": r["qa_status"],
                "qa_notes": r["qa_notes"],
            }
    return out


def get_section(
    conn: sqlite3.Connection,
    statute_ref: str | int,
    section_no: str,
    max_chunks: int = 4,
) -> dict[str, Any]:
    """按法规编号/slug + 条号直达完整条款原文（绝不截断；如有中文精译一并返回双语对照）。"""
    statute = resolve_statute(conn, statute_ref)
    if statute is None:
        return {"found": False, "query": str(statute_ref), "section_no": section_no, "error": "未找到匹配的法规"}

    sid = int(statute["id"])
    chunks = [
        dict(r)
        for r in conn.execute(
            "SELECT id AS chunk_id, chunk_index, section_ref, text_en "
            "FROM statute_chunks WHERE statute_id = ? ORDER BY chunk_index ASC",
            (sid,),
        ).fetchall()
    ]
    if not chunks:
        return {
            "found": False,
            "statute_id": sid,
            "title_en": statute["title_en"],
            "section_no": section_no,
            "error": "该法规暂无本地原文分块",
        }

    norm_no, kind = _normalize_section_query(section_no)
    esc = re.escape(norm_no)

    if kind == "part":
        body_pat = re.compile(rf"(?im)^\s*PART\s+{esc}\b")
    else:
        # 优先匹配坦桑尼亚法规正文条号：如 "15.-(1)", "15.-(a)", "15. (1)", "15. Where..."
        body_pat = re.compile(rf"(?m)(?:^|\n)\s*{esc}\.(?:-\(\d+\)|\s*\(\d+\)|\s+(?=[A-Z]))")

    fallback_pat = re.compile(rf"(?im)(?:^|\n|\bSection\s+|\bRegulation\s+){esc}\b")

    body_hit: tuple[int, int] | None = None
    toc_hit: tuple[int, int] | None = None
    ref_hit: tuple[int, int] | None = None
    in_toc_region = False

    for idx, ch in enumerate(chunks):
        text = ch["text_en"]
        upper_text = text.upper()
        if "ARRANGEMENT OF SECTIONS" in upper_text or "ARRANGEMENT OF REGULATIONS" in upper_text:
            in_toc_region = True
        elif in_toc_region and re.search(r"(?m)^\s*1\.\s*-\s*\(\d+\)", text):
            # 遇到带条号正文格式 (1.-(1))，退出目录区
            in_toc_region = False

        if kind == "part" and (ch.get("section_ref") or "").strip().upper() == f"PART {norm_no}":
            if _is_toc_chunk_for_part(text, idx, len(chunks)):
                if toc_hit is None:
                    toc_hit = (idx, 0)
            else:
                body_hit = (idx, 0)
                break

        for m in body_pat.finditer(text):
            line_end = text.find("\n", m.start() + 1)
            line = text[m.start():line_end if line_end != -1 else len(text)].strip()
            if kind == "part":
                is_toc = _is_toc_chunk_for_part(text, idx, len(chunks))
            else:
                # 结合目录区连续检测与目录行特征，跳过长/短目录页，避免误命中目录
                toc_lines = sum(
                    1 for ln in text.splitlines()[:25] if _TOC_LINE_RE.match(ln.strip())
                )
                looks_like_toc_page = in_toc_region or idx < max(5, len(chunks) // 4) or toc_lines >= 4
                is_toc = looks_like_toc_page and _TOC_LINE_RE.match(line) and ".-(" not in line
            if is_toc:
                if toc_hit is None:
                    toc_hit = (idx, m.start())
            else:
                body_hit = (idx, m.start())
                break
        if body_hit is not None:
            break

        if ref_hit is None:
            fm = fallback_pat.search(text)
            if fm is not None:
                ref_hit = (idx, fm.start())

    chosen = body_hit or toc_hit or ref_hit
    if chosen is None:
        return {
            "found": False,
            "statute_id": sid,
            "title_en": statute["title_en"],
            "section_no": section_no,
            "error": f"未在《{statute['title_en']}》本地分块中找到第 {section_no} 条",
        }

    match_kind = "body" if body_hit is not None else ("toc" if toc_hit is not None else "reference")
    start_idx, start_pos = chosen
    end_idx = min(len(chunks), start_idx + max_chunks)
    slice_chunks = chunks[start_idx:end_idx]

    # 拼接相邻分块，并尽量从匹配条号起点截到下一主条号或 PART 标题起点
    combined = slice_chunks[0]["text_en"][start_pos:]
    for extra in slice_chunks[1:]:
        combined += "\n" + extra["text_en"]

    sec_m = re.match(r"^(\d+)([A-Za-z]*)$", norm_no)
    if kind == "section" and match_kind == "body" and sec_m:
        base_num = int(sec_m.group(1))
        suffix = sec_m.group(2).upper()
        next_candidates = [str(base_num + 1), str(base_num + 2)]
        if not suffix:
            next_candidates.append(f"{base_num}A")
        else:
            next_letter = chr(ord(suffix[-1]) + 1) if suffix[-1] < "Z" else "A"
            next_candidates.append(f"{base_num}{suffix[:-1]}{next_letter}")
        cand_alt = "|".join(re.escape(c) for c in next_candidates)
        next_pat = re.compile(
            rf"(?m)\n\s*(?:(?:{cand_alt})\.(?:-\(\d+\)|\s*\(\d+\)|\s+[A-Z])|PART\s+[IVXLC0-9]+\b)"
        )
        # 在起点 80 字符之后查找下一条或下一 PART 边界
        nm = next_pat.search(combined, pos=80)
        if nm is not None:
            combined = combined[: nm.start()].rstrip()

    amendments = _build_amendment_data(conn, statute)
    slice_chunk_ids = [int(c["chunk_id"]) for c in slice_chunks]
    tr_map = _fetch_chunk_translations(conn, slice_chunk_ids)
    zh_parts = [tr_map[cid]["text_zh"] for cid in slice_chunk_ids if cid in tr_map and tr_map[cid].get("text_zh")]
    qa_statuses = sorted({tr_map[cid]["qa_status"] for cid in slice_chunk_ids if cid in tr_map})
    providers = sorted({tr_map[cid]["provider"] for cid in slice_chunk_ids if cid in tr_map})
    qa_notes = [
        {"chunk_id": cid, "qa_status": tr_map[cid]["qa_status"], "qa_notes": tr_map[cid]["qa_notes"]}
        for cid in slice_chunk_ids
        if cid in tr_map and tr_map[cid].get("qa_notes")
    ]

    return {
        "found": True,
        "match_kind": match_kind,
        "section_no": section_no,
        "statute": {
            "statute_id": sid,
            "slug": statute["slug"],
            "title_en": statute["title_en"],
            "title_zh": statute.get("title_zh"),
            "chapter_no": statute.get("chapter_no"),
            "act_no": statute.get("act_no"),
            "gn_no": statute.get("gn_no"),
            "year": statute.get("year"),
            "latest_amendment": statute.get("latest_amendment"),
            "tanzlii_url": statute.get("tanzlii_url"),
            "pdf_url": statute.get("pdf_url"),
            "citation": format_citation(statute, section_no),
        },
        "chunk_ids": slice_chunk_ids,
        "chunk_indices": [c["chunk_index"] for c in slice_chunks],
        "text_en": combined.strip(),
        "has_translation": bool(zh_parts),
        "text_zh": "\n\n".join(zh_parts) if zh_parts else None,
        "translation_meta": {
            "translated_chunks": len(zh_parts),
            "total_chunks": len(slice_chunk_ids),
            "providers": providers,
            "qa_statuses": qa_statuses,
            "qa_notes": qa_notes,
        },
        "amendment_alert": amendments["amendment_alert"],
    }


def get_chunk_context(
    conn: sqlite3.Connection,
    chunk_id: int,
    window: int = 2,
) -> dict[str, Any]:
    """按 chunk_id 与窗口大小拉取相邻分块完整文本。"""
    target = conn.execute(
        "SELECT id AS chunk_id, statute_id, chunk_index, section_ref, text_en "
        "FROM statute_chunks WHERE id = ?",
        (int(chunk_id),),
    ).fetchone()
    if target is None:
        return {"found": False, "chunk_id": chunk_id, "error": f"未找到 chunk_id={chunk_id}"}

    sid = int(target["statute_id"])
    c_idx = int(target["chunk_index"])
    win = max(0, int(window))
    statute = resolve_statute(conn, sid)

    rows = conn.execute(
        """
        SELECT c.id AS chunk_id, c.chunk_index, c.section_ref, c.text_en
        FROM statute_chunks c
        WHERE c.statute_id = ? AND c.chunk_index BETWEEN ? AND ?
        ORDER BY c.chunk_index ASC
        """,
        (sid, max(0, c_idx - win), c_idx + win),
    ).fetchall()

    chunk_ids = [int(r["chunk_id"]) for r in rows]
    tr_map = _fetch_chunk_translations(conn, chunk_ids)

    chunks_out = []
    for r in rows:
        item = dict(r)
        cid = int(r["chunk_id"])
        tr = tr_map.get(cid)
        item["translation_zh"] = tr["text_zh"] if tr else None
        item["text_zh"] = tr["text_zh"] if tr else None
        item["translation_provider"] = tr["provider"] if tr else None
        item["qa_status"] = tr["qa_status"] if tr else None
        item["qa_notes"] = tr["qa_notes"] if tr else None
        item["is_target"] = cid == int(chunk_id)
        chunks_out.append(item)

    zh_parts = [c["text_zh"] for c in chunks_out if c.get("text_zh")]
    amendments = _build_amendment_data(conn, statute) if statute else {"amendment_alert": None}

    return {
        "found": True,
        "target_chunk_id": int(chunk_id),
        "target_chunk_index": c_idx,
        "window": win,
        "statute": {
            "statute_id": sid,
            "slug": statute["slug"] if statute else None,
            "title_en": statute["title_en"] if statute else None,
            "title_zh": statute.get("title_zh") if statute else None,
            "chapter_no": statute.get("chapter_no") if statute else None,
            "act_no": statute.get("act_no") if statute else None,
            "gn_no": statute.get("gn_no") if statute else None,
            "tanzlii_url": statute.get("tanzlii_url") if statute else None,
            "citation": format_citation(statute) if statute else None,
        },
        "chunks": chunks_out,
        "combined_text_en": "\n\n".join(c["text_en"] for c in chunks_out),
        "combined_text_zh": "\n\n".join(zh_parts) if zh_parts else None,
        "has_translation": bool(zh_parts),
        "amendment_alert": amendments["amendment_alert"],
    }


def query_redlines(
    conn: sqlite3.Connection,
    query: str | None = None,
    domain: str | None = None,
    metric_type: str | None = None,
    statute_ref: str | None = None,
    limit: int = 30,
) -> dict[str, Any]:
    """查询 T1 核心法结构化合规红线数字台账（每条均带 statute_id + section_no 溯源）。"""
    clauses: list[str] = []
    params: list[Any] = []

    if statute_ref:
        st = resolve_statute(conn, statute_ref)
        if st is None:
            return {"count": 0, "items": [], "error": f"未找到匹配的法规: {statute_ref}"}
        clauses.append("r.statute_id = ?")
        params.append(int(st["id"]))

    if domain:
        clauses.append("LOWER(r.domain) = LOWER(?)")
        params.append(domain.strip())
    if metric_type:
        clauses.append("LOWER(r.metric_type) = LOWER(?)")
        params.append(metric_type.strip())
    if query and query.strip():
        pat = f"%{query.strip()}%"
        clauses.append(
            "(r.title_zh LIKE ? OR r.value_text LIKE ? OR COALESCE(r.conditions_zh, '') LIKE ? "
            "OR COALESCE(r.source_quote_en, '') LIKE ? OR s.title_en LIKE ?)"
        )
        params.extend([pat, pat, pat, pat, pat])

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = f"""
        SELECT r.id, r.statute_id, r.section_no, r.domain, r.metric_type,
               r.title_zh, r.value_text, r.numeric_value, r.unit, r.currency,
               r.conditions_zh, r.source_quote_en, r.model,
               s.slug, s.title_en, s.title_zh, s.chapter_no, s.act_no, s.gn_no
        FROM compliance_redlines r
        JOIN statutes s ON s.id = r.statute_id
        {where_sql}
        ORDER BY r.domain ASC, r.statute_id ASC, r.id ASC
        LIMIT ?
    """
    rows = conn.execute(sql, [*params, max(1, min(200, int(limit)))]).fetchall()
    items = []
    for row in rows:
        d = dict(row)
        d["citation"] = format_citation(d, d.get("section_no"))
        items.append(d)
    return {"count": len(items), "items": items}
