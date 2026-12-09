"""目录解析与同步模块：只读解析原技能知识库与 TanzLII 公开 501 部法规目录。"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any

import httpx
from bs4 import BeautifulSoup

from tanzania_law_kb.db import upsert_statute

TANZLII_BASE = "https://tanzlii.org"
TANZLII_LEGISLATION_URL = f"{TANZLII_BASE}/en/legislation/"

# 核心矿业/劳动/税务/环境 Pilot 试跑白名单（按 Chapter 或关键词匹配）
PILOT_CHAPTERS = {
    "Chapter 123": ("矿业法 (Mining Act)", 1),
    "Chapter 366": ("就业和劳动关系法 (ELRA)", 2),
    "Chapter 297": ("职业健康与安全法 (OSHA)", 3),
    "Chapter 436": ("非公民（就业监管）法", 4),
    "Chapter 332": ("所得税法 (Income Tax Act)", 5),
    "Chapter 148": ("增值税法 (VAT Act)", 6),
    "Chapter 191": ("环境管理法 (EMA)", 7),
    "Chapter 38": ("坦桑尼亚投资法", 8),
}

_CHAPTER_RE = re.compile(r"\b(?:Chapter|Cap\.?)\s+(\d+[A-Z]?)\b", re.I)
_ACT_RE = re.compile(r"\bAct\s+No\.?\s*(\d+)\s+of\s+(\d{4})\b", re.I)
_GN_RE = re.compile(r"\bGN\s+No\.?\s*(\d+)\s+of\s+(\d{4})\b", re.I)
_YEAR_RE = re.compile(r"\b(19\d{2}|20[0-3]\d)\b")


def normalize_chapter(text: str | None) -> str | None:
    if not text:
        return None
    m = _CHAPTER_RE.search(text)
    return f"Chapter {m.group(1)}" if m else None


def normalize_act(text: str | None) -> str | None:
    if not text:
        return None
    m = _ACT_RE.search(text)
    return f"Act No. {m.group(1)} of {m.group(2)}" if m else None


def normalize_gn(text: str | None) -> str | None:
    if not text:
        return None
    m = _GN_RE.search(text)
    return f"GN No. {m.group(1)} of {m.group(2)}" if m else None


def extract_year(text: str | None) -> int | None:
    if not text:
        return None
    matches = _YEAR_RE.findall(text)
    return int(matches[-1]) if matches else None


def slug_from_akn_href(href: str) -> str:
    """将 /en/akn/tz/act/2016/6/eng@2016-09-30 归一化为工作级 slug。"""
    clean = href.split("?", 1)[0].strip("/")
    # 去掉 language prefix 與 @date，保留法案主体路径以去重
    if "/eng@" in clean:
        clean = clean.split("/eng@", 1)[0]
    elif "/swa@" in clean:
        clean = clean.split("/swa@", 1)[0]
    if clean.startswith("en/"):
        clean = clean[3:]
    return clean


def _make_manual_slug(title_en: str, chapter_no: str | None, act_no: str | None, gn_no: str | None) -> str:
    base = chapter_no or act_no or gn_no or title_en
    safe = re.sub(r"[^a-z0-9]+", "-", base.lower()).strip("-")
    return f"skill/{safe[:80]}"


def parse_skill_kb_markdown(md_path: Path) -> list[dict[str, Any]]:
    """只读解析原技能 references/坦桑尼亚法规知识库.md，提取重点法规目录。"""
    if not md_path.is_file():
        raise FileNotFoundError(f"未找到原技能知识库文件: {md_path}")

    content = md_path.read_text(encoding="utf-8")
    lines = content.splitlines()

    items: list[dict[str, Any]] = []
    current_section = "未分类"
    current_item: dict[str, Any] | None = None

    section_re = re.compile(r"^##\s+([一二三四五六七八九十]+、.+)$")
    heading_re = re.compile(r"^###\s+\d+\.\d+\s+(.+)$")

    def flush_current() -> None:
        nonlocal current_item
        if current_item and current_item.get("title_en"):
            ch = current_item.get("chapter_no")
            if ch in PILOT_CHAPTERS:
                current_item["is_pilot"] = 1
                current_item["priority"] = PILOT_CHAPTERS[ch][1]
            if not current_item.get("slug"):
                current_item["slug"] = _make_manual_slug(
                    current_item["title_en"],
                    current_item.get("chapter_no"),
                    current_item.get("act_no"),
                    current_item.get("gn_no"),
                )
            items.append(current_item)
        current_item = None

    for raw in lines:
        line = raw.strip()
        sec_m = section_re.match(line)
        if sec_m:
            flush_current()
            current_section = sec_m.group(1).strip()
            continue

        head_m = heading_re.match(line)
        if head_m:
            flush_current()
            raw_title = head_m.group(1).strip()
            # 拆分「中文名 — English Name」或「中文名 (English Name)」
            title_zh = None
            title_en = raw_title
            if "—" in raw_title:
                left, _, right = raw_title.partition("—")
                title_zh = left.strip()
                title_en = right.strip()
            elif "(" in raw_title and ")" in raw_title and any("\u4e00" <= c <= "\u9fff" for c in raw_title):
                m = re.match(r"^(.+?)\s*\(([^)]+)\)\s*$", raw_title)
                if m:
                    title_zh = m.group(1).strip()
                    title_en = m.group(2).strip()

            current_item = {
                "title_en": title_en,
                "title_zh": title_zh,
                "category": current_section,
                "chapter_no": normalize_chapter(raw_title),
                "act_no": normalize_act(raw_title),
                "gn_no": normalize_gn(raw_title),
                "year": extract_year(raw_title),
                "source_origin": "skill_md",
                "is_pilot": 0,
                "priority": 50,
            }
            continue

        if current_item is not None:
            if line.startswith("- **编号**"):
                val = line.split(":", 1)[-1].strip()
                current_item["chapter_no"] = current_item.get("chapter_no") or normalize_chapter(val)
                current_item["act_no"] = current_item.get("act_no") or normalize_act(val)
                current_item["gn_no"] = current_item.get("gn_no") or normalize_gn(val)
                current_item["year"] = current_item.get("year") or extract_year(val)
            elif line.startswith("- **英文名称**"):
                current_item["title_en"] = line.split(":", 1)[-1].strip()
            elif line.startswith("- **斯瓦希里语**"):
                current_item["title_sw"] = line.split(":", 1)[-1].strip()
            elif line.startswith("- **最新修订**") or line.startswith("- **2025年修订**"):
                val = line.split(":", 1)[-1].strip()
                current_item["latest_amendment"] = val
                current_item["gn_no"] = current_item.get("gn_no") or normalize_gn(val)
            elif line.startswith("- **PDF原文**") or line.startswith("- **原始修订案PDF**"):
                url = line.split(":", 1)[-1].strip()
                if url.startswith("http"):
                    current_item["pdf_url"] = url
            elif line.startswith("- **TanzLII原文**"):
                url = line.split(":", 1)[-1].strip()
                if url.startswith("http"):
                    current_item["tanzlii_url"] = url

    flush_current()
    return items


def parse_tanzlii_listing_html(html: str) -> tuple[list[dict[str, Any]], int | None]:
    """解析 TanzLII 单页法规列表 HTML，返回 (法规列表, 下一页页码)。"""
    soup = BeautifulSoup(html, "html.parser")
    seen_slugs: set[str] = set()
    records: list[dict[str, Any]] = []

    for row in soup.select("table tr"):
        link = row.select_one('a[href*="/en/akn/tz/act/"]')
        if not link:
            continue
        href = (link.get("href") or "").strip()
        title_en = link.get_text(" ", strip=True)
        if not href or not title_en:
            continue

        slug = slug_from_akn_href(href)
        if slug in seen_slugs:
            continue
        seen_slugs.add(slug)

        row_text = row.get_text(" | ", strip=True)
        chapter_no = normalize_chapter(row_text)
        act_no = normalize_act(row_text)
        gn_no = normalize_gn(row_text)

        # 若 href 为 /en/akn/tz/act/gn/2017/507/... 也可提取 GN/Act 编号
        if not gn_no:
            m_gn = re.search(r"/act/gn/(\d{4})/(\d+)", slug)
            if m_gn:
                gn_no = f"GN No. {m_gn.group(2)} of {m_gn.group(1)}"
        if not act_no and not gn_no:
            m_act = re.search(r"/act/(\d{4})/(\d+)", slug)
            if m_act:
                act_no = f"Act No. {m_act.group(2)} of {m_act.group(1)}"

        year = extract_year(title_en) or extract_year(slug)
        full_url = href if href.startswith("http") else f"{TANZLII_BASE}{href}"
        is_pilot = 1 if chapter_no in PILOT_CHAPTERS else 0
        priority = PILOT_CHAPTERS[chapter_no][1] if chapter_no in PILOT_CHAPTERS else 100

        records.append(
            {
                "slug": slug,
                "title_en": title_en,
                "title_zh": PILOT_CHAPTERS[chapter_no][0] if chapter_no in PILOT_CHAPTERS else None,
                "category": "TanzLII 官方目录",
                "chapter_no": chapter_no,
                "act_no": act_no,
                "gn_no": gn_no,
                "year": year,
                "tanzlii_url": full_url,
                "source_origin": "tanzlii_catalog",
                "is_pilot": is_pilot,
                "priority": priority,
            }
        )

    # 检测分页链接中的下一页
    next_page: int | None = None
    next_link = soup.select_one('a[rel="next"], li.next a, a[aria-label="Next"]')
    if next_link and next_link.get("href"):
        m = re.search(r"page=(\d+)", next_link["href"])
        if m:
            next_page = int(m.group(1))
    else:
        page_nums = [
            int(m.group(1))
            for a in soup.select('a[href*="page="]')
            for m in [re.search(r"page=(\d+)", a.get("href", ""))]
            if m
        ]
        if page_nums:
            # 交由调用方按顺序翻页
            next_page = max(page_nums)

    return records, next_page


def fetch_tanzlii_catalog(
    max_pages: int = 12,
    timeout: float = 15.0,
    client: httpx.Client | None = None,
) -> list[dict[str, Any]]:
    """抓取 TanzLII 公开法规目录分页（免费只读 HTML，不触及受保护单页）。"""
    own_client = client is None
    if own_client:
        client = httpx.Client(
            timeout=timeout,
            headers={"User-Agent": "Mozilla/5.0 (compatible; TanzaniaLawKB/0.1)"},
            follow_redirects=True,
        )

    all_records: dict[str, dict[str, Any]] = {}
    try:
        for page in range(1, max_pages + 1):
            url = f"{TANZLII_LEGISLATION_URL}?page={page}" if page > 1 else TANZLII_LEGISLATION_URL
            resp = client.get(url)
            if resp.status_code != 200:
                break
            page_records, _ = parse_tanzlii_listing_html(resp.text)
            if not page_records:
                break
            new_count = 0
            for rec in page_records:
                if rec["slug"] not in all_records:
                    all_records[rec["slug"]] = rec
                    new_count += 1
            if new_count == 0:
                break
    finally:
        if own_client:
            client.close()

    return list(all_records.values())


def sync_catalog_to_db(
    conn: sqlite3.Connection,
    skill_kb_path: Path,
    source: str = "all",
    max_pages: int = 12,
    tanzlii_records: list[dict[str, Any]] | None = None,
) -> dict[str, int]:
    """将技能目录与 TanzLII 目录幂等合并写入 SQLite。"""
    counts = {"skill_parsed": 0, "tanzlii_parsed": 0, "upserted": 0}

    skill_items: list[dict[str, Any]] = []
    if source in ("all", "skill") and skill_kb_path.is_file():
        skill_items = parse_skill_kb_markdown(skill_kb_path)
        counts["skill_parsed"] = len(skill_items)

    remote_items: list[dict[str, Any]] = []
    if source in ("all", "tanzlii"):
        remote_items = (
            tanzlii_records
            if tanzlii_records is not None
            else fetch_tanzlii_catalog(max_pages=max_pages)
        )
        counts["tanzlii_parsed"] = len(remote_items)

    # 先按 Chapter 号建立 TanzLII 映射，避免同一部法既生成 skill/* 又生成 akn/* 两条重复记录
    chapter_to_remote: dict[str, dict[str, Any]] = {}
    for rec in remote_items:
        ch = rec.get("chapter_no")
        if ch and ch not in chapter_to_remote:
            chapter_to_remote[ch] = rec

    for rec in remote_items:
        upsert_statute(conn, rec)
        counts["upserted"] += 1

    for s_item in skill_items:
        ch = s_item.get("chapter_no")
        if ch and ch in chapter_to_remote:
            # 合并到对应 TanzLII 记录上，保留中文名、分类、PDF/TanzLII 链接与 pilot 标记
            merged = dict(s_item)
            merged["slug"] = chapter_to_remote[ch]["slug"]
            upsert_statute(conn, merged)
        else:
            upsert_statute(conn, s_item)
        counts["upserted"] += 1

    conn.commit()
    return counts
