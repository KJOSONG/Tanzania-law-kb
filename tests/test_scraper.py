"""抓取与格式分流单测。"""

from pathlib import Path

from tanzania_law_kb.db import get_connection, init_db, is_stage_completed, upsert_statute
from tanzania_law_kb.scraper import (
    extract_text_from_akn_html,
    ingest_local_content,
    is_cloudflare_challenge,
)


def test_extract_text_from_akn_html():
    html = """
    <html><body>
      <nav>Menu</nav>
      <section class="akn-section">
        <h3>Section 17</h3>
        <p>Applications for prospecting licences shall be made to the Mining Commission.</p>
      </section>
      <section class="akn-section">
        <h3>Section 18</h3>
        <p>Local content obligations apply to all licence holders.</p>
      </section>
    </body></html>
    """
    full_text, chunks = extract_text_from_akn_html(html)
    assert "Mining Commission" in full_text
    assert "Menu" not in full_text
    assert len(chunks) == 2
    assert chunks[0]["section_ref"] == "Section 17"


def test_ingest_html_skips_ocr(tmp_path: Path):
    db_path = tmp_path / "law.db"
    init_db(db_path)
    html_bytes = b"<html><body><main><p>Section 1. Short title and commencement.</p></main></body></html>"

    with get_connection(db_path) as conn:
        sid = upsert_statute(conn, {"slug": "akn/tz/act/2010/14", "title_en": "Mining Act"})
        res = ingest_local_content(conn, sid, html_bytes, "html", tmp_path / "cache", "akn/tz/act/2010/14")
        assert res["status"] == "completed"
        assert res["content_format"] == "html_akn"
        cp_ocr = conn.execute(
            "SELECT status FROM pipeline_checkpoints WHERE statute_id = ? AND stage = 'ocr'", (sid,)
        ).fetchone()
        assert cp_ocr["status"] == "skipped"
        assert is_stage_completed(conn, sid, "fetch", res["raw_sha256"])


def test_cloudflare_challenge_detection():
    assert is_cloudflare_challenge(403, {"cf-mitigated": "challenge"}, "Just a moment...")
    assert not is_cloudflare_challenge(200, {"content-type": "text/html"}, "<html>OK</html>")
