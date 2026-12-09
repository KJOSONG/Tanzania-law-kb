"""--dry-run 成本与体量预估器（只读探测 + 零 GCP 费用估算）。"""

from __future__ import annotations

import sqlite3
from typing import Any

import httpx

from tanzania_law_kb.scraper import inspect_pdf_bytes, is_cloudflare_challenge

# 保守公开单价（美元）用于离线预估
PRICE_DOCAI_OCR_PER_1K_PAGES = 1.50
PRICE_GEMINI_38_BATCH_INPUT_PER_1M_TOK = 0.375
PRICE_GEMINI_38_BATCH_OUTPUT_PER_1M_TOK = 1.875

AVG_PAGES_PER_PRINCIPAL_ACT = 28
AVG_PAGES_PER_GN = 6
AVG_CHARS_PER_PAGE = 2200
CHARS_PER_TOKEN = 4.0


def probe_sample_urls(
    conn: sqlite3.Connection,
    sample_size: int = 5,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """对极少数公开 PDF/TanzLII 链接做只读 HTTP 探测，估算文本 vs 扫描比例。"""
    if sample_size <= 0:
        return {"probed": 0, "html_or_text_pdf": 0, "scanned_pdf": 0, "blocked_or_error": 0, "details": []}

    rows = conn.execute(
        """
        SELECT id, title_en, chapter_no, pdf_url, tanzlii_url
        FROM statutes
        WHERE pdf_url IS NOT NULL OR tanzlii_url IS NOT NULL
        ORDER BY (pdf_url IS NOT NULL) DESC, is_pilot DESC, priority ASC
        LIMIT ?
        """,
        (sample_size,),
    ).fetchall()

    stats = {
        "probed": 0,
        "html_or_text_pdf": 0,
        "scanned_pdf": 0,
        "blocked_or_error": 0,
        "details": [],
    }

    with httpx.Client(
        timeout=timeout,
        headers={"User-Agent": "Mozilla/5.0 (compatible; TanzaniaLawKB-DryRun/0.1)"},
        follow_redirects=True,
    ) as client:
        for r in rows:
            url = r["pdf_url"] or r["tanzlii_url"]
            stats["probed"] += 1
            try:
                resp = client.get(url)
                if is_cloudflare_challenge(resp.status_code, dict(resp.headers), resp.text):
                    stats["blocked_or_error"] += 1
                    stats["details"].append(
                        {"title_en": r["title_en"], "url": url, "result": "cloudflare_challenge"}
                    )
                    continue
                if resp.status_code != 200:
                    stats["blocked_or_error"] += 1
                    stats["details"].append(
                        {"title_en": r["title_en"], "url": url, "result": f"http_{resp.status_code}"}
                    )
                    continue

                ctype = resp.headers.get("content-type", "").lower()
                if "application/pdf" in ctype or url.lower().endswith(".pdf"):
                    info = inspect_pdf_bytes(resp.content)
                    if info["content_format"] == "text_pdf":
                        stats["html_or_text_pdf"] += 1
                    else:
                        stats["scanned_pdf"] += 1
                    stats["details"].append(
                        {
                            "title_en": r["title_en"],
                            "url": url,
                            "result": info["content_format"],
                            "pages": info["page_count"],
                        }
                    )
                else:
                    stats["html_or_text_pdf"] += 1
                    stats["details"].append(
                        {"title_en": r["title_en"], "url": url, "result": "html_akn"}
                    )
            except Exception as exc:
                stats["blocked_or_error"] += 1
                stats["details"].append(
                    {"title_en": r["title_en"], "url": url, "result": f"error:{type(exc).__name__}"}
                )

    return stats


def estimate_pipeline_cost(
    conn: sqlite3.Connection,
    scope: str = "principal",
    scanned_pdf_ratio: float | None = None,
    probe_sample: int = 0,
) -> dict[str, Any]:
    """估算指定范围（pilot / principal / all）的体量与 GCP 美金消耗（零费用只读）。"""
    probe_result = probe_sample_urls(conn, sample_size=probe_sample) if probe_sample > 0 else None

    if scope == "pilot":
        where_clause = "WHERE is_pilot = 1"
        avg_pages = AVG_PAGES_PER_PRINCIPAL_ACT
    elif scope == "principal":
        where_clause = "WHERE slug NOT LIKE '%/act/gn/%'"
        avg_pages = AVG_PAGES_PER_PRINCIPAL_ACT
    elif scope == "all":
        where_clause = ""
        avg_pages = 10
    else:
        raise ValueError(f"不支持的估算范围: {scope}")

    total_count = conn.execute(f"SELECT COUNT(*) FROM statutes {where_clause}").fetchone()[0]
    known_text = conn.execute(
        f"SELECT COUNT(*) FROM statutes {where_clause} "
        + ("AND " if where_clause else "WHERE ")
        + "content_format IN ('html_akn', 'text_pdf')"
    ).fetchone()[0]
    known_scanned = conn.execute(
        f"SELECT COUNT(*) FROM statutes {where_clause} "
        + ("AND " if where_clause else "WHERE ")
        + "content_format = 'scanned_pdf'"
    ).fetchone()[0]

    # 确定扫描 PDF 比例：优先使用已探测样本比例，否则保守默认 30%（TanzLII 多数现代法案有 AKN HTML/文本层）
    if scanned_pdf_ratio is None:
        if probe_result and (probe_result["html_or_text_pdf"] + probe_result["scanned_pdf"]) > 0:
            valid = probe_result["html_or_text_pdf"] + probe_result["scanned_pdf"]
            scanned_pdf_ratio = probe_result["scanned_pdf"] / valid
        elif (known_text + known_scanned) > 0:
            scanned_pdf_ratio = known_scanned / (known_text + known_scanned)
        else:
            scanned_pdf_ratio = 0.30

    est_total_pages = total_count * avg_pages
    est_scanned_pages = int(round(est_total_pages * scanned_pdf_ratio))
    est_total_chars = est_total_pages * AVG_CHARS_PER_PAGE
    est_input_tokens = est_total_chars / CHARS_PER_TOKEN
    est_output_tokens = total_count * 1200  # 每部法规结构化合规摘要 + 修订关系约 1200 tokens

    cost_ocr = (est_scanned_pages / 1000.0) * PRICE_DOCAI_OCR_PER_1K_PAGES
    cost_gemini_batch = (
        (est_input_tokens / 1_000_000.0) * PRICE_GEMINI_38_BATCH_INPUT_PER_1M_TOK
        + (est_output_tokens / 1_000_000.0) * PRICE_GEMINI_38_BATCH_OUTPUT_PER_1M_TOK
    )
    total_gemini_only_translate = cost_ocr + (cost_gemini_batch * 2.0)

    return {
        "scope": scope,
        "statute_count": total_count,
        "assumed_scanned_pdf_ratio": round(scanned_pdf_ratio, 3),
        "estimated_total_pages": est_total_pages,
        "estimated_scanned_pages_for_ocr": est_scanned_pages,
        "estimated_total_chars": est_total_chars,
        "estimated_input_tokens": int(est_input_tokens),
        "cost_breakdown_usd": {
            "document_ai_ocr_usd": round(cost_ocr, 2),
            "gemini_3_8_batch_summary_usd": round(cost_gemini_batch, 2),
            "total_if_batch_llm_translates_usd": round(total_gemini_only_translate, 2),
        },
        "probe_sample": probe_result,
    }
