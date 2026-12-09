"""目录解析与合并入库单测。"""

from pathlib import Path

from tanzania_law_kb.catalog import (
    parse_skill_kb_markdown,
    parse_tanzlii_listing_html,
    sync_catalog_to_db,
)
from tanzania_law_kb.db import get_connection, init_db


def test_parse_tanzlii_listing_html():
    html = """
    <html><body><table>
      <tr>
        <td><a href="/en/akn/tz/act/2010/14/eng@2019-11-30">Mining Act, 2010</a></td>
        <td>Chapter 123</td>
      </tr>
      <tr>
        <td><a href="/en/akn/tz/act/gn/2025/563/eng@2025-09-12">Mining (Local Content) (Amendment) Regulations, 2025</a></td>
        <td>GN No. 563 of 2025</td>
      </tr>
    </table></body></html>
    """
    records, _ = parse_tanzlii_listing_html(html)
    assert len(records) == 2
    assert records[0]["chapter_no"] == "Chapter 123"
    assert records[0]["is_pilot"] == 1
    assert records[1]["gn_no"] == "GN No. 563 of 2025"


def test_sync_catalog_merges_skill_and_tanzlii_idempotently(tmp_path: Path):
    md_file = tmp_path / "kb.md"
    md_file.write_text(
        "## 一、核心矿业法规体系\n\n"
        "### 1.1 矿业法 (Mining Act, 2010)\n"
        "- **编号**: Act No. 14 of 2010 / Chapter 123\n"
        "- **PDF原文**: https://example.com/mining.pdf\n",
        encoding="utf-8",
    )
    skill_items = parse_skill_kb_markdown(md_file)
    assert len(skill_items) == 1
    assert skill_items[0]["chapter_no"] == "Chapter 123"

    db_path = tmp_path / "law.db"
    init_db(db_path)
    remote = [
        {
            "slug": "akn/tz/act/2010/14",
            "title_en": "Mining Act",
            "chapter_no": "Chapter 123",
            "tanzlii_url": "https://tanzlii.org/en/akn/tz/act/2010/14/eng@2019-11-30",
            "source_origin": "tanzlii_catalog",
            "is_pilot": 1,
            "priority": 1,
        }
    ]
    with get_connection(db_path) as conn:
        sync_catalog_to_db(conn, md_file, source="all", tanzlii_records=remote)
        sync_catalog_to_db(conn, md_file, source="all", tanzlii_records=remote)
        rows = conn.execute("SELECT * FROM statutes").fetchall()
        assert len(rows) == 1
        assert rows[0]["source_origin"] == "both"
        assert rows[0]["pdf_url"] == "https://example.com/mining.pdf"
