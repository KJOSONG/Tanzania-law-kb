"""TanzLII 免费抓取与格式分流模块（HTML/AKN 与文本 PDF 直提，扫描 PDF 留给 Document AI）。"""

from __future__ import annotations

import io
import re
import sqlite3
from pathlib import Path
from typing import Any

import httpx
from bs4 import BeautifulSoup
from pypdf import PdfReader

from tanzania_law_kb.db import (
    is_stage_completed,
    replace_statute_chunks,
    set_checkpoint,
    sha256_bytes,
    sha256_text,
    utc_now_iso,
)

_SECTION_HDR_RE = re.compile(
    r"^(?:Section|Part|Article|Regulation|Rule|Schedule)\s+[0-9IVXLC]+[A-Z]?\b.*",
    re.I,
)
_TEXT_PDF_MIN_CHARS_PER_PAGE = 120

_OAG_COPYRIGHT_FULL = (
    "©2025 Government of Tanzania. All rights reserved. "
    "No part of this book may be reproduced or distributed without permission of OAG."
)
_OAG_COPYRIGHT_RE = re.compile(
    r"(?:^|\n)[ \t]*©\s*20\d{2}\s+Government\s+of\s+Tanzania\.\s+"
    r"All\s+rights\s+reserved\.\s+No\s+part\s+of\s+this\s+book\s+may\s+be\s+"
    r"reproduced\s+or\s+distributed\s+without\s+permission\s+of\s+OAG\.?[ \t]*(?=\n|$)",
    re.I,
)
_OAG_COPYRIGHT_INLINE_RE = re.compile(
    r"©\s*20\d{2}\s+Government\s+of\s+Tanzania\.\s+"
    r"All\s+rights\s+reserved\.\s+No\s+part\s+of\s+this\s+book\s+may\s+be\s+"
    r"reproduced\s+or\s+distributed\s+without\s+permission\s+of\s+OAG\.?",
    re.I,
)
_OAG_LEADING_FRAGMENT_RE = re.compile(
    r"^[ \t]*([^\n]*?without\s+permission\s+of\s+OAG\.?)[ \t]*(?:\n+|$)",
    re.I,
)


def strip_oag_copyright(text: str) -> str:
    """剥离坦桑尼亚 OAG R.E. 2023 页眉/页脚版权声明及其因分块重叠产生的残片。"""
    if not text:
        return ""
    cleaned = _OAG_COPYRIGHT_RE.sub("\n", text)
    cleaned = _OAG_COPYRIGHT_INLINE_RE.sub("", cleaned)

    # 若分块 overlap 从版权声明中间截断，仅剥离首行与完整声明尾部匹配的残片
    m = _OAG_LEADING_FRAGMENT_RE.match(cleaned)
    if m:
        frag = re.sub(r"\s+", " ", m.group(1).strip()).lower()
        canonical_tail = _OAG_COPYRIGHT_FULL.lower()
        if frag and canonical_tail.endswith(frag):
            cleaned = cleaned[m.end():]

    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def is_cloudflare_challenge(status_code: int, headers: dict[str, str], body: str) -> bool:
    """检测是否遇到 Cloudflare 人机/反爬质询页（遇到时仅记录状态，绝不绕过）。"""
    lower_headers = {k.lower(): v.lower() for k, v in headers.items()}
    if lower_headers.get("cf-mitigated") == "challenge":
        return True
    if status_code in (403, 503) and ("just a moment..." in body.lower() or "challenge-platform" in body.lower()):
        return True
    return False


def chunk_text(
    text: str,
    source_type: str,
    max_chars: int = 3500,
    overlap: int = 250,
) -> list[dict[str, Any]]:
    """按段落与条文标题将长文本切分为可控分块。"""
    cleaned = strip_oag_copyright(text)
    if not cleaned:
        return []

    paragraphs = [p.strip() for p in cleaned.split("\n\n") if p.strip()]
    chunks: list[dict[str, Any]] = []
    buf: list[str] = []
    buf_len = 0
    current_section = ""

    for para in paragraphs:
        first_line = para.splitlines()[0].strip()
        if _SECTION_HDR_RE.match(first_line):
            current_section = first_line[:80]

        if buf and buf_len + len(para) + 2 > max_chars:
            joined = "\n\n".join(buf)
            chunks.append(
                {
                    "section_ref": current_section,
                    "source_type": source_type,
                    "text_en": joined,
                }
            )
            # 保留末尾少许重叠以维持上下文连贯
            tail = joined[-overlap:] if overlap > 0 and len(joined) > overlap else ""
            buf = [tail, para] if tail else [para]
            buf_len = sum(len(x) for x in buf) + 2
        else:
            buf.append(para)
            buf_len += len(para) + 2

    if buf:
        chunks.append(
            {
                "section_ref": current_section,
                "source_type": source_type,
                "text_en": "\n\n".join(buf),
            }
        )
    return chunks


def extract_text_from_akn_html(html: str) -> tuple[str, list[dict[str, Any]]]:
    """从 TanzLII Akoma Ntoso / PeachJam HTML 页面提取干净正文与条文分块。"""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "nav", "header", "footer", "aside"]):
        tag.decompose()

    # 优先定位 Akoma Ntoso 结构化容器
    akn_sections = soup.select("section.akn-section, div.akn-section")
    if akn_sections:
        chunks: list[dict[str, Any]] = []
        all_parts: list[str] = []
        for sec in akn_sections:
            heading_el = sec.select_one("h2, h3, h4, .akn-heading, .akn-num")
            sec_ref = heading_el.get_text(" ", strip=True)[:80] if heading_el else ""
            sec_text = strip_oag_copyright(sec.get_text("\n", strip=True))
            if not sec_text:
                continue
            all_parts.append(sec_text)
            if len(sec_text) <= 3500:
                chunks.append(
                    {
                        "section_ref": sec_ref,
                        "source_type": "html_akn",
                        "text_en": sec_text,
                    }
                )
            else:
                for sub in chunk_text(sec_text, "html_akn"):
                    sub["section_ref"] = sub["section_ref"] or sec_ref
                    chunks.append(sub)
        return "\n\n".join(all_parts), chunks

    container = (
        soup.select_one(".akn-akomaNtoso")
        or soup.select_one("#document-content")
        or soup.select_one("main")
        or soup.body
        or soup
    )
    text = strip_oag_copyright(container.get_text("\n\n", strip=True))
    return text, chunk_text(text, "html_akn")


def inspect_pdf_bytes(pdf_bytes: bytes) -> dict[str, Any]:
    """探测 PDF 是否包含可提取文本层，区分 text_pdf 与 scanned_pdf。"""
    reader = PdfReader(io.BytesIO(pdf_bytes))
    page_texts: list[str] = []
    for page in reader.pages:
        txt = strip_oag_copyright(page.extract_text() or "")
        page_texts.append(txt)

    page_count = len(reader.pages)
    full_text = "\n\n".join(t for t in page_texts if t)
    total_chars = len(full_text)
    avg_chars = total_chars / max(page_count, 1)

    content_format = (
        "text_pdf" if avg_chars >= _TEXT_PDF_MIN_CHARS_PER_PAGE else "scanned_pdf"
    )
    return {
        "content_format": content_format,
        "page_count": page_count,
        "total_chars": total_chars,
        "avg_chars_per_page": round(avg_chars, 1),
        "text": full_text,
    }


def _safe_cache_stem(slug: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "_", slug).strip("_")[:120]


def ingest_local_content(
    conn: sqlite3.Connection,
    statute_id: int,
    raw_bytes: bytes,
    kind: str,
    cache_dir: Path,
    slug: str,
) -> dict[str, Any]:
    """将已获取的 HTML 或 PDF 字节流分流入库并更新断点。"""
    raw_hash = sha256_bytes(raw_bytes)
    if is_stage_completed(conn, statute_id, "fetch", raw_hash):
        return {"status": "skipped_cached", "raw_sha256": raw_hash}

    now = utc_now_iso()
    if kind == "html":
        html_str = raw_bytes.decode("utf-8", errors="replace")
        full_text, chunks = extract_text_from_akn_html(html_str)
        if not chunks:
            set_checkpoint(conn, statute_id, "fetch", "failed", raw_hash, error_message="HTML 未提取到有效正文")
            conn.commit()
            return {"status": "empty_html", "raw_sha256": raw_hash}

        chunk_ids = replace_statute_chunks(conn, statute_id, chunks)
        conn.execute(
            "UPDATE statutes SET content_format = 'html_akn', raw_sha256 = ?, updated_at = ? WHERE id = ?",
            (raw_hash, now, statute_id),
        )
        set_checkpoint(conn, statute_id, "fetch", "completed", raw_hash, output_ref=f"chunks:{len(chunk_ids)}")
        # 干净 HTML 无需 OCR，直接标记 skipped 防误扣费
        set_checkpoint(conn, statute_id, "ocr", "skipped", raw_hash, output_ref="html_akn_no_ocr_needed")
        conn.commit()
        return {
            "status": "completed",
            "content_format": "html_akn",
            "chunks": len(chunk_ids),
            "chars": len(full_text),
            "raw_sha256": raw_hash,
        }

    # PDF 分流
    pdf_info = inspect_pdf_bytes(raw_bytes)
    fmt = pdf_info["content_format"]
    pages = pdf_info["page_count"]

    pdf_cache_dir = cache_dir / "pdfs"
    pdf_cache_dir.mkdir(parents=True, exist_ok=True)
    pdf_file = pdf_cache_dir / f"{_safe_cache_stem(slug)}.pdf"
    pdf_file.write_bytes(raw_bytes)

    conn.execute(
        "UPDATE statutes SET content_format = ?, page_count = ?, raw_sha256 = ?, updated_at = ? WHERE id = ?",
        (fmt, pages, raw_hash, now, statute_id),
    )

    if fmt == "text_pdf":
        chunks = chunk_text(pdf_info["text"], "text_pdf")
        chunk_ids = replace_statute_chunks(conn, statute_id, chunks)
        set_checkpoint(conn, statute_id, "fetch", "completed", raw_hash, output_ref=str(pdf_file))
        set_checkpoint(conn, statute_id, "ocr", "skipped", raw_hash, output_ref="text_pdf_no_ocr_needed")
        conn.commit()
        return {
            "status": "completed",
            "content_format": "text_pdf",
            "page_count": pages,
            "chunks": len(chunk_ids),
            "raw_sha256": raw_hash,
        }

    # scanned_pdf：留给 Document AI OCR
    set_checkpoint(conn, statute_id, "fetch", "completed", raw_hash, output_ref=str(pdf_file))
    set_checkpoint(conn, statute_id, "ocr", "pending", raw_hash, output_ref=str(pdf_file))
    conn.commit()
    return {
        "status": "needs_ocr",
        "content_format": "scanned_pdf",
        "page_count": pages,
        "pdf_path": str(pdf_file),
        "raw_sha256": raw_hash,
    }


def fetch_statute(
    conn: sqlite3.Connection,
    statute: dict[str, Any],
    cache_dir: Path,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """抓取单部法规并分流；优先命中本地缓存，遇到反爬质询则优雅挂起。"""
    statute_id = int(statute["id"])
    slug = statute["slug"]
    stem = _safe_cache_stem(slug)

    # 1. 若本地已有人工/浏览器下载好的 HTML 或 PDF，优先直接离线入库
    for ext, kind in ((".html", "html"), (".pdf", "pdf")):
        local_file = cache_dir / "manual" / f"{stem}{ext}"
        if local_file.is_file():
            return ingest_local_content(conn, statute_id, local_file.read_bytes(), kind, cache_dir, slug)

    # 2. 尝试抓取 PDF 直链或 TanzLII 页面
    urls_to_try: list[tuple[str, str]] = []
    if statute.get("tanzlii_url"):
        urls_to_try.append((statute["tanzlii_url"], "html"))
    if statute.get("pdf_url"):
        urls_to_try.append((statute["pdf_url"], "pdf"))

    if not urls_to_try:
        return {"status": "no_url", "statute_id": statute_id}

    own_client = client is None
    if own_client:
        client = httpx.Client(
            timeout=20.0,
            headers={"User-Agent": "Mozilla/5.0 (compatible; TanzaniaLawKB/0.1)"},
            follow_redirects=True,
        )

    try:
        last_error = ""
        for url, default_kind in urls_to_try:
            try:
                resp = client.get(url)
            except httpx.HTTPError as exc:
                last_error = f"{type(exc).__name__} on {url}"
                continue
            ctype = resp.headers.get("content-type", "").lower()
            if is_cloudflare_challenge(resp.status_code, dict(resp.headers), resp.text):
                last_error = f"HTTP {resp.status_code} Cloudflare challenge on {url}"
                continue
            if resp.status_code != 200:
                last_error = f"HTTP {resp.status_code} on {url}"
                continue

            kind = "pdf" if ("application/pdf" in ctype or url.lower().endswith(".pdf")) else default_kind
            return ingest_local_content(conn, statute_id, resp.content, kind, cache_dir, slug)

        set_checkpoint(
            conn,
            statute_id,
            "fetch",
            "blocked",
            sha256_text(slug),
            error_message=last_error or "fetch_failed",
        )
        conn.commit()
        return {"status": "blocked", "error": last_error, "statute_id": statute_id}
    finally:
        if own_client:
            client.close()
