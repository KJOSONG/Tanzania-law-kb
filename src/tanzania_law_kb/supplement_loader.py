"""核心法规补库与纠偏流水线（Cap. 38 英文定本替换、Cap. 239 标题纠偏、33 条核心 GN 条例入库）。"""

from __future__ import annotations

import io
import json
import sqlite3
from pathlib import Path
from typing import Any

import httpx
from pypdf import PdfReader, PdfWriter

from tanzania_law_kb.bilingual_pipeline import _run_vertex_batch_job
from tanzania_law_kb.config import Settings
from tanzania_law_kb.cost_ledger import (
    PRICE_DOCAI_OCR_PER_PAGE,
    PRICE_EMBEDDING_001_BATCH_PER_1M,
    ensure_within_budget,
    record_cost,
)
from tanzania_law_kb.db import (
    is_stage_completed,
    rebuild_summaries_fts,
    replace_statute_chunks,
    set_checkpoint,
    sha256_bytes,
    sha256_text,
    upsert_embedding,
    upsert_statute,
)
from tanzania_law_kb.gcp_pipeline import (
    _call_with_429_retry,
    ingest_gemini_batch_results,
    prepare_gemini_batch_jsonl,
)
from tanzania_law_kb.official_sources import SUPPLEMENT_ALL_GNS, SUPPLEMENT_CORE_GNS
from tanzania_law_kb.scraper import chunk_text, inspect_pdf_bytes

CAP38_EN_PDF_URL = (
    "https://www.tiseza.go.tz/uploads/documents/"
    "en-1775024006-THE%20INVESTMENT%20AND%20SPECIAL%20ECONOMIC%20ZONES%20ACT%202025.pdf"
)


def _download_pdf_with_fallback(
    client: httpx.Client,
    url: str,
    fallback_url: str | None,
    dest: Path,
) -> bytes:
    """下载 PDF 到本地缓存（已存在且为有效 %PDF 则直接复用）。"""
    if dest.is_file():
        data = dest.read_bytes()
        if data.startswith(b"%PDF"):
            return data

    dest.parent.mkdir(parents=True, exist_ok=True)
    urls = [url] + ([fallback_url] if fallback_url else [])
    last_err: Exception | None = None
    for target in urls:
        try:
            resp = client.get(target, timeout=60.0)
            resp.raise_for_status()
            if not resp.content.startswith(b"%PDF"):
                raise ValueError(f"非 PDF 响应: {target}")
            dest.write_bytes(resp.content)
            return resp.content
        except Exception as exc:
            if "CERTIFICATE_VERIFY_FAILED" in str(exc):
                try:
                    with httpx.Client(
                        timeout=90.0,
                        verify=False,
                        headers={"User-Agent": "Mozilla/5.0 (compatible; TanzaniaLawKB-Supplement/1.0)"},
                        follow_redirects=True,
                    ) as insecure_client:
                        resp = insecure_client.get(target)
                        resp.raise_for_status()
                        if not resp.content.startswith(b"%PDF"):
                            raise ValueError(f"非 PDF 响应: {target}")
                        dest.write_bytes(resp.content)
                        return resp.content
                except Exception as exc2:
                    last_err = exc2
                    continue
            last_err = exc
    raise RuntimeError(f"下载失败 ({url}): {last_err}")


def _ocr_pdf_bytes_with_docai(
    conn: sqlite3.Connection,
    settings: Settings,
    pdf_bytes: bytes,
    statute_id: int,
    title: str,
) -> tuple[str, int]:
    """对纯扫描版 PDF 按最多 15 页切分调用 Document AI OCR，严格受 $30 硬熔断保护。"""
    from google.cloud import documentai_v1 as documentai

    if not settings.docai_processor_id:
        raise RuntimeError("请先在 .env 中配置 DOCAI_PROCESSOR_ID")

    reader = PdfReader(io.BytesIO(pdf_bytes))
    total_pages = len(reader.pages)
    ensure_within_budget(conn, total_pages * PRICE_DOCAI_OCR_PER_PAGE)

    client = documentai.DocumentProcessorServiceClient()
    processor_name = client.processor_path(
        settings.gcp_project_id, settings.docai_location, settings.docai_processor_id
    )

    texts: list[str] = []
    actual_pages_total = 0
    batch_pages = 15
    for start in range(0, total_pages, batch_pages):
        end = min(total_pages, start + batch_pages)
        writer = PdfWriter()
        for p_idx in range(start, end):
            writer.add_page(reader.pages[p_idx])
        buf = io.BytesIO()
        writer.write(buf)
        slice_bytes = buf.getvalue()

        slice_pages = end - start
        ensure_within_budget(conn, slice_pages * PRICE_DOCAI_OCR_PER_PAGE)
        raw_doc = documentai.RawDocument(content=slice_bytes, mime_type="application/pdf")
        result = _call_with_429_retry(
            client.process_document,
            request=documentai.ProcessRequest(name=processor_name, raw_document=raw_doc),
        )
        texts.append(result.document.text or "")
        actual_pages_total += len(result.document.pages) or slice_pages

    record_cost(
        conn,
        stage="docai_ocr",
        model_or_service="documentai",
        units=actual_pages_total,
        unit_type="pages",
        unit_price_usd=PRICE_DOCAI_OCR_PER_PAGE,
        statute_id=statute_id,
        job_ref=title[:60],
    )
    return "\n\n".join(texts).strip(), actual_pages_total


def fix_cap38_and_cap239(
    conn: sqlite3.Connection,
    settings: Settings,
) -> dict[str, Any]:
    """1) 用官方英文定本更新 Cap. 38 (id=1531)；2) 修正 Cap. 239 (id=580) 标题误标。"""
    cache_dir = settings.cache_dir / "supplement_pdfs"
    with httpx.Client(
        timeout=60.0,
        headers={"User-Agent": "Mozilla/5.0 (compatible; TanzaniaLawKB-Supplement/1.0)"},
        follow_redirects=True,
    ) as client:
        pdf_bytes = _download_pdf_with_fallback(
            client, CAP38_EN_PDF_URL, None, cache_dir / "cap38_investment_sez_2025_en.pdf"
        )

    info = inspect_pdf_bytes(pdf_bytes)
    text_en = info["text"]
    if len(text_en.strip()) < 1000:
        raise RuntimeError("Cap. 38 英文定本提取文本过短，请检查 PDF 文本层")

    raw_hash = sha256_bytes(pdf_bytes)
    chunks = chunk_text(text_en, "text_pdf")

    conn.execute(
        """
        UPDATE statutes SET
            title_en = ?,
            title_zh = ?,
            title_sw = COALESCE(title_sw, ?),
            pdf_url = ?,
            content_format = ?,
            page_count = ?,
            raw_sha256 = ?,
            is_pilot = 1,
            priority = 8,
            updated_at = datetime('now')
        WHERE id = 1531
        """,
        (
            "Tanzania Investment and Special Economic Zones Act, 2025",
            "投资与经济特区法 (Cap.38 R.E.2023)",
            "Sheria ya Uwekezaji na Maeneo Maalumu ya Kiuchumi, 2025",
            CAP38_EN_PDF_URL,
            info["content_format"],
            info["page_count"],
            raw_hash,
        ),
    )
    chunk_ids = replace_statute_chunks(conn, 1531, chunks)
    # 重置摘要/向量断点以便后续重算英文定本摘要与向量
    conn.execute(
        "DELETE FROM pipeline_checkpoints WHERE statute_id = 1531 AND stage IN ('summarize', 'embed')"
    )
    conn.execute("DELETE FROM embeddings WHERE statute_id = 1531")
    set_checkpoint(conn, 1531, "fetch", "completed", raw_hash, output_ref=f"chunks:{len(chunk_ids)}")

    # 修正 Cap. 239 (id=580) 标题误标
    conn.execute(
        """
        UPDATE statutes SET
            title_en = ?,
            title_zh = ?,
            title_sw = ?,
            year = 2025,
            latest_amendment = ?,
            updated_at = datetime('now')
        WHERE id = 580
        """,
        (
            "Tanzania Broadcasting Corporation Act (R.E. 2023 A.S. 2025)",
            "坦桑尼亚广播公司法 (Cap.239 R.E.2023 A.S.2025 斯语定本)",
            "Sheria ya Shirika la Utangazaji Tanzania, Sura ya 239",
            "R.E. 2023 A.S. 2025 (Act No. 3 of 2025)",
        ),
    )
    conn.execute(
        "UPDATE chunks_fts SET title_en = ?, title_zh = ? WHERE statute_id = 580",
        (
            "Tanzania Broadcasting Corporation Act (R.E. 2023 A.S. 2025)",
            "坦桑尼亚广播公司法 (Cap.239 R.E.2023 A.S.2025 斯语定本)",
        ),
    )
    conn.commit()
    return {
        "cap38": {
            "statute_id": 1531,
            "pages": info["page_count"],
            "format": info["content_format"],
            "chunks": len(chunk_ids),
            "chars": len(text_en),
        },
        "cap239_fixed": {"statute_id": 580, "new_title_en": "Tanzania Broadcasting Corporation Act (R.E. 2023 A.S. 2025)"},
    }


def ingest_supplement_gns(
    conn: sqlite3.Connection,
    settings: Settings,
    allow_ocr: bool = True,
    items: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """批量拉取并入库核心业务领域 GN 实施条例（文本直提优先，纯扫描件按需 OCR）。"""
    target_items = items if items is not None else SUPPLEMENT_ALL_GNS
    cache_dir = settings.cache_dir / "supplement_pdfs"
    results: list[dict[str, Any]] = []
    t1_statute_ids: list[int] = []
    all_statute_ids: list[int] = []

    with httpx.Client(
        timeout=60.0,
        headers={"User-Agent": "Mozilla/5.0 (compatible; TanzaniaLawKB-Supplement/1.0)"},
        follow_redirects=True,
    ) as client:
        for idx, item in enumerate(target_items, start=1):
            slug = item["slug"]
            pdf_path = cache_dir / f"{slug.replace('/', '_')}.pdf"
            pdf_bytes = _download_pdf_with_fallback(
                client, item["pdf_url"], item.get("fallback_pdf_url"), pdf_path
            )
            raw_hash = sha256_bytes(pdf_bytes)
            info = inspect_pdf_bytes(pdf_bytes)

            is_t1 = item.get("tier") == "T1"
            sid = upsert_statute(
                conn,
                {
                    "slug": slug,
                    "title_en": item["title_en"],
                    "title_zh": item.get("title_zh"),
                    "category": item.get("category"),
                    "chapter_no": item.get("chapter_no"),
                    "gn_no": item.get("gn_no"),
                    "year": item.get("year"),
                    "pdf_url": item["pdf_url"],
                    "source_origin": "official_supplement",
                    "is_pilot": 1 if is_t1 else 0,
                    "priority": 15 + idx if is_t1 else 50 + idx,
                    "content_format": info["content_format"],
                    "page_count": info["page_count"],
                    "raw_sha256": raw_hash,
                },
            )
            all_statute_ids.append(sid)
            if is_t1:
                t1_statute_ids.append(sid)

            # 如已基于相同 raw_hash 完成分块，幂等跳过
            existing_chunks = conn.execute(
                "SELECT COUNT(*) FROM statute_chunks WHERE statute_id = ?", (sid,)
            ).fetchone()[0]
            if existing_chunks > 0 and is_stage_completed(conn, sid, "fetch", raw_hash):
                results.append({"statute_id": sid, "slug": slug, "status": "skipped_existing", "chunks": existing_chunks})
                continue

            text_content = ""
            method = info["content_format"]
            if info["content_format"] == "text_pdf":
                text_content = info["text"]
            elif allow_ocr:
                text_content, ocr_pages = _ocr_pdf_bytes_with_docai(
                    conn, settings, pdf_bytes, sid, item["title_en"]
                )
                method = f"ocr_pdf({ocr_pages}p)"
            else:
                results.append({"statute_id": sid, "slug": slug, "status": "needs_ocr", "pages": info["page_count"]})
                continue

            if not text_content.strip():
                results.append({"statute_id": sid, "slug": slug, "status": "empty_text"})
                continue

            chunks = chunk_text(text_content, "text_pdf" if info["content_format"] == "text_pdf" else "ocr_pdf")
            chunk_ids = replace_statute_chunks(conn, sid, chunks)
            conn.execute(
                "UPDATE statutes SET content_format = ?, page_count = ?, raw_sha256 = ? WHERE id = ?",
                (info["content_format"], info["page_count"], raw_hash, sid),
            )
            set_checkpoint(conn, sid, "fetch", "completed", raw_hash, output_ref=f"chunks:{len(chunk_ids)}")
            conn.commit()
            results.append(
                {
                    "statute_id": sid,
                    "slug": slug,
                    "tier": item.get("tier"),
                    "method": method,
                    "pages": info["page_count"],
                    "chunks": len(chunk_ids),
                    "chars": len(text_content),
                }
            )

    return {
        "processed": len(results),
        "all_statute_ids": all_statute_ids,
        "t1_statute_ids": t1_statute_ids,
        "details": results,
    }


def embed_and_summarize_supplement(
    conn: sqlite3.Connection,
    settings: Settings,
    statute_ids_for_embed: list[int],
    statute_ids_for_summary: list[int],
) -> dict[str, Any]:
    """为新增/更新的法规生成 gemini-embedding-001 向量，并为 T1 核心条例 + Cap.38 生成中文合规摘要。"""
    import numpy as np
    from google import genai

    genai_client = genai.Client(
        vertexai=True,
        project=settings.gcp_project_id,
        location=settings.gcp_location,
    )

    # 1. Embeddings
    placeholders = ",".join("?" for _ in statute_ids_for_embed)
    pending_chunks = conn.execute(
        f"""
        SELECT c.id AS chunk_id, c.statute_id, c.text_en, c.chunk_sha256
        FROM statute_chunks c
        LEFT JOIN embeddings e ON e.chunk_id = c.id AND e.model = ?
        WHERE c.statute_id IN ({placeholders}) AND e.id IS NULL
        ORDER BY c.statute_id ASC, c.chunk_index ASC
        """,
        [settings.gemini_embedding_model, *statute_ids_for_embed],
    ).fetchall()

    est_emb_tok = sum(len(r["text_en"][:8000]) for r in pending_chunks) / 4.0
    ensure_within_budget(conn, (est_emb_tok / 1_000_000.0) * PRICE_EMBEDDING_001_BATCH_PER_1M)

    emb_count = 0
    total_emb_tok = 0
    for idx in range(0, len(pending_chunks), 50):
        batch = pending_chunks[idx : idx + 50]
        texts = [r["text_en"][:8000] for r in batch]
        resp = _call_with_429_retry(
            genai_client.models.embed_content,
            model=settings.gemini_embedding_model,
            contents=texts,
        )
        for row, emb in zip(batch, resp.embeddings):
            stats_meta = getattr(emb, "statistics", None)
            if stats_meta and getattr(stats_meta, "token_count", None):
                total_emb_tok += int(stats_meta.token_count)
            else:
                total_emb_tok += max(1, len(row["text_en"][:8000]) // 4)
            vec = np.asarray(list(emb.values), dtype=np.float32)
            upsert_embedding(
                conn,
                statute_id=int(row["statute_id"]),
                chunk_id=int(row["chunk_id"]),
                vector_blob=vec.tobytes(),
                dimensions=int(vec.shape[0]),
                model=settings.gemini_embedding_model,
                input_sha256=row["chunk_sha256"],
            )
            emb_count += 1
        conn.commit()

    emb_cost = 0.0
    if total_emb_tok > 0:
        emb_cost = record_cost(
            conn,
            stage="embedding_batch",
            model_or_service=settings.gemini_embedding_model,
            units=total_emb_tok,
            unit_type="embedding_tokens",
            unit_price_usd=PRICE_EMBEDDING_001_BATCH_PER_1M,
            job_ref="supplement_embed",
        )

    # 2. Gemini 3.8-flash Batch 摘要（T1 核心条例 + Cap. 38）
    sum_placeholders = ",".join("?" for _ in statute_ids_for_summary)
    sum_statutes = [
        dict(r)
        for r in conn.execute(
            f"SELECT * FROM statutes WHERE id IN ({sum_placeholders})",
            statute_ids_for_summary,
        ).fetchall()
    ]
    batch_in = settings.project_root / "data" / "batches" / "supplement_summarize.jsonl"
    sum_plan = prepare_gemini_batch_jsonl(conn, settings, sum_statutes, batch_in)

    sum_result: dict[str, Any] = {"requests": sum_plan["requests"], "imported": 0}
    if sum_plan["requests"] > 0:
        job_name, out_files, _ = _run_vertex_batch_job(settings, batch_in, "supplement_sum")
        for f in out_files:
            res = ingest_gemini_batch_results(
                conn, f, model=settings.gemini_batch_model, job_ref=job_name
            )
            sum_result["imported"] += res["imported"]
            sum_result["input_tokens"] = sum_result.get("input_tokens", 0) + res["input_tokens"]
            sum_result["output_tokens"] = sum_result.get("output_tokens", 0) + res["output_tokens"]
        sum_result["job_name"] = job_name

    synced_fts = rebuild_summaries_fts(conn)
    conn.commit()

    return {
        "embeddings_added": emb_count,
        "embedding_tokens": total_emb_tok,
        "embedding_cost_usd": round(emb_cost, 6),
        "summaries": sum_result,
        "summaries_fts_synced": synced_fts,
    }
