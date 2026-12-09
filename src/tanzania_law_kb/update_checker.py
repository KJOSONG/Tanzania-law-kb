"""纯手动触发的官方源增量巡检模块（只读比对 OSG / TRA / 议会官方源与本地知识库）。"""

from __future__ import annotations

import re
import sqlite3
from typing import Any

import httpx
from bs4 import BeautifulSoup

from tanzania_law_kb.catalog import extract_year, normalize_act, normalize_chapter, normalize_gn
from tanzania_law_kb.db import utc_now_iso
from tanzania_law_kb.official_sources import fetch_osg_catalog_page, fetch_tra_tax_pdfs

PARLIAMENT_ACTS_URL = "https://www.parliament.go.tz/acts-list"


def fetch_parliament_acts(client: httpx.Client, limit: int = 40) -> list[dict[str, Any]]:
    """只读拉取坦桑尼亚议会官网最新法案/已通过法律列表。"""
    resp = client.get(PARLIAMENT_ACTS_URL)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for a in soup.select("a[href]"):
        href = (a.get("href") or "").strip()
        title = a.get_text(" ", strip=True)
        if not title or len(title) < 8:
            continue
        low = title.lower()
        if not any(kw in low for kw in ("act", "bill", "amendment", "finance", "mining", "tax")):
            continue
        url = href if href.startswith("http") else f"https://www.parliament.go.tz{href}"
        if url in seen:
            continue
        seen.add(url)
        items.append(
            {
                "slug": f"parliament/{re.sub(r'[^a-z0-9]+', '-', low).strip('-')[:60]}",
                "title_en": title,
                "chapter_no": normalize_chapter(title),
                "act_no": normalize_act(title),
                "gn_no": normalize_gn(title),
                "year": extract_year(title),
                "pdf_url": url if url.lower().endswith(".pdf") else None,
                "source_origin": "parliament_acts",
            }
        )
        if len(items) >= limit:
            break
    return items


def _load_local_index(conn: sqlite3.Connection) -> dict[str, Any]:
    """加载本地知识库已有法规的只读索引。"""
    rows = conn.execute(
        "SELECT id, slug, title_en, chapter_no, act_no, gn_no, year, pdf_url "
        "FROM statutes"
    ).fetchall()
    slugs: set[str] = set()
    pdf_urls: set[str] = set()
    acts: set[str] = set()
    gns: set[str] = set()
    chapters_max_year: dict[str, int] = {}
    titles_norm: set[str] = set()

    for r in rows:
        if r["slug"]:
            slugs.add(str(r["slug"]).lower())
        if r["pdf_url"]:
            pdf_urls.add(str(r["pdf_url"]).strip())
        if r["act_no"]:
            acts.add(str(r["act_no"]).lower())
        if r["gn_no"]:
            gns.add(str(r["gn_no"]).lower())
        if r["chapter_no"]:
            ch = str(r["chapter_no"]).lower()
            yr = int(r["year"] or 0)
            if yr >= chapters_max_year.get(ch, 0):
                chapters_max_year[ch] = yr
        if r["title_en"]:
            titles_norm.add(re.sub(r"\s+", " ", str(r["title_en"]).strip().lower()))

    return {
        "total_statutes": len(rows),
        "slugs": slugs,
        "pdf_urls": pdf_urls,
        "acts": acts,
        "gns": gns,
        "chapters_max_year": chapters_max_year,
        "titles_norm": titles_norm,
    }


def compare_remote_items(
    local_idx: dict[str, Any],
    remote_items: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """将远端抓到的法规条目与本地索引比对，返回 (新增条目, 疑似修订/新版条目)。"""
    new_items: list[dict[str, Any]] = []
    updated_items: list[dict[str, Any]] = []

    for it in remote_items:
        slug = str(it.get("slug") or "").lower()
        pdf_url = str(it.get("pdf_url") or "").strip()
        act_no = str(it.get("act_no") or "").lower()
        gn_no = str(it.get("gn_no") or "").lower()
        ch_no = str(it.get("chapter_no") or "").lower()
        year = int(it.get("year") or 0)
        title_norm = re.sub(r"\s+", " ", str(it.get("title_en") or "").strip().lower())

        if (
            (slug and slug in local_idx["slugs"])
            or (pdf_url and pdf_url in local_idx["pdf_urls"])
            or (gn_no and gn_no in local_idx["gns"])
            or (act_no and act_no in local_idx["acts"])
            or (title_norm and title_norm in local_idx["titles_norm"])
        ):
            continue

        if ch_no and ch_no in local_idx["chapters_max_year"]:
            local_yr = local_idx["chapters_max_year"][ch_no]
            if year > local_yr or "amend" in title_norm or "a.s." in title_norm or "r.e." in title_norm:
                updated_items.append({**it, "local_latest_year": local_yr})
                continue

        new_items.append(it)

    return new_items, updated_items


def check_official_updates(
    conn: sqlite3.Connection,
    osg_pages: int = 3,
    include_parliament: bool = True,
    timeout: float = 12.0,
) -> dict[str, Any]:
    """纯手动执行官方源增量巡检（只读比对，不写库、不创建定时任务）。"""
    local_idx = _load_local_index(conn)
    remote_items: list[dict[str, Any]] = []
    source_status: dict[str, Any] = {}

    with httpx.Client(
        timeout=timeout,
        headers={"User-Agent": "Mozilla/5.0 (compatible; TanzaniaLawKB-ManualCheck/1.0)"},
        follow_redirects=True,
    ) as client:
        # 1. OSG DSpace 9.1
        osg_count = 0
        try:
            for p in range(max(1, osg_pages)):
                page_items, total_el = fetch_osg_catalog_page(
                    client, page=p, size=50, resolve_bitstreams=False
                )
                remote_items.extend(page_items)
                osg_count += len(page_items)
                if not page_items or (p + 1) * 50 >= total_el:
                    break
            source_status["osg"] = {"ok": True, "scanned": osg_count}
        except Exception as exc:
            source_status["osg"] = {"ok": False, "error": str(exc), "scanned": osg_count}

        # 2. TRA 税务局
        try:
            tra_items = fetch_tra_tax_pdfs(client)
            remote_items.extend(tra_items)
            source_status["tra"] = {"ok": True, "scanned": len(tra_items)}
        except Exception as exc:
            source_status["tra"] = {"ok": False, "error": str(exc), "scanned": 0}

        # 3. 坦桑尼亚议会
        if include_parliament:
            try:
                parl_items = fetch_parliament_acts(client)
                remote_items.extend(parl_items)
                source_status["parliament"] = {"ok": True, "scanned": len(parl_items)}
            except Exception as exc:
                source_status["parliament"] = {"ok": False, "error": str(exc), "scanned": 0}

    new_items, updated_items = compare_remote_items(local_idx, remote_items)
    return {
        "checked_at": utc_now_iso(),
        "mode": "manual_read_only",
        "local_statutes_count": local_idx["total_statutes"],
        "remote_scanned_count": len(remote_items),
        "source_status": source_status,
        "new_count": len(new_items),
        "updated_count": len(updated_items),
        "new_items": new_items[:50],
        "updated_items": updated_items[:50],
    }
