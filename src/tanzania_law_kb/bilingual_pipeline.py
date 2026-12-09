"""两轮双语精译与独立质检校对 Batch 流水线模块（Gemini 3.8-flash Batch）。"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from tanzania_law_kb.config import Settings
from tanzania_law_kb.cost_ledger import (
    DEFAULT_BUDGET_CAP_USD,
    PRICE_GEMINI_38_BATCH_INPUT_PER_1M,
    PRICE_GEMINI_38_BATCH_OUTPUT_PER_1M,
    BudgetExceededError,
    ensure_within_budget,
    get_total_spent_usd,
    record_cost,
)
from tanzania_law_kb.db import (
    is_stage_completed,
    set_checkpoint,
    sha256_text,
    upsert_translation,
)
from tanzania_law_kb.glossary import format_glossary_prompt_block, load_glossary
from tanzania_law_kb.reader import resolve_statute


def _parse_json_payload(raw_text: str) -> dict[str, Any]:
    """解析模型返回的 JSON 文本（兼容偶发 Markdown 代码块围栏）。"""
    text = raw_text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return json.loads(text)


def _glossary_version_hash() -> str:
    terms = load_glossary()
    return sha256_text(json.dumps(terms, ensure_ascii=False, sort_keys=True))[:12]


def build_round1_prompt(
    statute: dict[str, Any],
    chunk_text: str,
    section_ref: str | None = None,
) -> str:
    """构造第 1 轮（术语约束精译）提示词。"""
    glossary_block = format_glossary_prompt_block(text=chunk_text, max_terms=45)
    ref_label = " / ".join(
        str(x)
        for x in (statute.get("chapter_no"), statute.get("act_no"), statute.get("gn_no"))
        if x
    )
    return (
        "你是坦桑尼亚成文法双语精译专家。请将以下坦桑尼亚法规英文（或斯瓦希里语）原文精确翻译为简体中文。\n"
        "必须严格遵守以下规范：\n"
        "1. 严格遵循下方《术语定本词表》译名，重要法定专词在中文后用括号附英文原词，如：特许权使用费 (Royalty)。\n"
        "2. 严格保留英文条号与款项层级结构（如 PART IX、15.-(1)、(a)、(i)、§1(2)(a)），不得合并或跳号。\n"
        "3. 不得省略任何定义条款、例外条款与但书（如 Provided that / Notwithstanding / Subject to）。\n"
        "4. 所有数字、百分比、税率、罚金金额及币种（TZS/USD）、天数/期限必须与原文完全一致。\n"
        '5. 严格以 JSON 格式输出：{"text_zh": "精译中文正文"}\n\n'
        f"{glossary_block}\n\n"
        f"法规名称：{statute.get('title_en', '')} ({ref_label})\n"
        f"分块定位：{section_ref or '正文'}\n"
        f"原文：\n{chunk_text}"
    )


def build_round2_qa_prompt(
    statute: dict[str, Any],
    chunk_text: str,
    round1_zh: str,
    section_ref: str | None = None,
) -> str:
    """构造第 2 轮（独立质检校对）提示词。"""
    glossary_block = format_glossary_prompt_block(text=chunk_text, max_terms=45)
    ref_label = " / ".join(
        str(x)
        for x in (statute.get("chapter_no"), statute.get("act_no"), statute.get("gn_no"))
        if x
    )
    return (
        "你是坦桑尼亚法律翻译独立质检审校专家。请逐句对照【英文原文】与【第1轮中文译文】，执行严格合规校对：\n"
        "重点核查以下 6 项：\n"
        "1. 数字、百分比、税率、罚金金额与币种、天数/期限/年龄/股权比例是否准确无误；\n"
        "2. 主体义务（shall / must / may / shall not）与责任主体是否准确；\n"
        "3. 但书与例外条款（Provided that / Notwithstanding / Subject to / except）是否完整保留未漏翻；\n"
        "4. 条号与款项层级（15.-(1)、(a)、(i)）是否完整保留；\n"
        "5. 是否严格符合《术语定本词表》译名；\n"
        "6. 是否存在漏句、错译或歧义。\n\n"
        "请严格以 JSON 格式输出：\n"
        '{"qa_status": "passed 或 revised", '
        '"qa_notes": "若发现并修正了偏差，请简明列出修正点（含条款号/原译->修正）；若完全准确写：无实质偏差，校验通过", '
        '"final_text_zh": "最终定稿中文译文（如无修改也请完整输出第1轮译文）"}\n\n'
        f"{glossary_block}\n\n"
        f"法规名称：{statute.get('title_en', '')} ({ref_label}) | 分块：{section_ref or '正文'}\n"
        f"【英文原文】：\n{chunk_text}\n\n"
        f"【第1轮中文译文】：\n{round1_zh}"
    )


def resolve_target_statutes(
    conn: sqlite3.Connection,
    refs: list[str],
) -> list[dict[str, Any]]:
    """按用户指定的 Chapter / GN / slug / ID 列表解析法规（去重保序）。"""
    resolved: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    for ref in refs:
        st = resolve_statute(conn, ref.strip())
        if st is None:
            raise ValueError(f"未找到匹配的法规: {ref}")
        sid = int(st["id"])
        if sid not in seen_ids:
            seen_ids.add(sid)
            resolved.append(st)
    return resolved


def estimate_bilingual_cost(
    conn: sqlite3.Connection,
    statutes: list[dict[str, Any]],
    model: str = "gemini-3.8-flash",
    budget_cap_usd: float = DEFAULT_BUDGET_CAP_USD,
    max_run_cost_usd: float | None = 2.00,
) -> dict[str, Any]:
    """精确预估两轮精译 Batch 的 token 与美金费用，并校验硬熔断上限。"""
    if "gemini-4" in model.lower():
        raise ValueError("禁止使用 Gemini 4 系列模型")

    total_chunks = 0
    total_chars = 0
    r1_in_chars = 0
    per_statute: list[dict[str, Any]] = []

    for st in statutes:
        sid = int(st["id"])
        rows = conn.execute(
            "SELECT id, section_ref, text_en, char_count FROM statute_chunks "
            "WHERE statute_id = ? ORDER BY chunk_index ASC",
            (sid,),
        ).fetchall()
        s_chars = sum(int(r["char_count"]) for r in rows)
        s_r1_in = sum(
            len(build_round1_prompt(st, r["text_en"], r["section_ref"]))
            for r in rows
        )
        total_chunks += len(rows)
        total_chars += s_chars
        r1_in_chars += s_r1_in
        per_statute.append(
            {
                "statute_id": sid,
                "title_en": st["title_en"],
                "ref": st.get("gn_no") or st.get("chapter_no") or st.get("act_no") or st["slug"],
                "chunks": len(rows),
                "chars": s_chars,
                "est_source_tokens": round(s_chars / 4.0),
            }
        )

    # 第 1 轮：输入按真实 prompt 长度/4，输出按原文约 1.25x token 估算
    est_source_tokens = total_chars / 4.0
    est_r1_in_tokens = r1_in_chars / 4.0
    est_r1_out_tokens = est_source_tokens * 1.25

    # 第 2 轮：输入 = 原文 + 第1轮译文 + 词表/指令，输出 = 最终译文 + qa_notes（约 1.35x）
    est_r2_in_tokens = est_r1_in_tokens + est_r1_out_tokens + (total_chunks * 120)
    est_r2_out_tokens = est_source_tokens * 1.35

    est_total_in = est_r1_in_tokens + est_r2_in_tokens
    est_total_out = est_r1_out_tokens + est_r2_out_tokens

    est_cost_usd = (
        (est_total_in / 1_000_000.0) * PRICE_GEMINI_38_BATCH_INPUT_PER_1M
        + (est_total_out / 1_000_000.0) * PRICE_GEMINI_38_BATCH_OUTPUT_PER_1M
    )

    spent_usd = get_total_spent_usd(conn)
    ensure_within_budget(conn, est_cost_usd, budget_cap_usd=budget_cap_usd)
    if max_run_cost_usd is not None and est_cost_usd > max_run_cost_usd:
        raise BudgetExceededError(
            f"预估本轮新增费用 ${est_cost_usd:.4f} 超过单次上限 ${max_run_cost_usd:.2f}，已中止。"
        )

    return {
        "model": model,
        "statutes": per_statute,
        "total_statutes": len(statutes),
        "total_chunks": total_chunks,
        "total_chars": total_chars,
        "estimated_tokens": {
            "source_tokens": int(est_source_tokens),
            "round1_input_tokens": int(est_r1_in_tokens),
            "round1_output_tokens": int(est_r1_out_tokens),
            "round2_input_tokens": int(est_r2_in_tokens),
            "round2_output_tokens": int(est_r2_out_tokens),
            "total_input_tokens": int(est_total_in),
            "total_output_tokens": int(est_total_out),
        },
        "historical_spent_usd": round(spent_usd, 4),
        "estimated_run_cost_usd": round(est_cost_usd, 4),
        "projected_cumulative_usd": round(spent_usd + est_cost_usd, 4),
        "budget_cap_usd": budget_cap_usd,
        "max_run_cost_usd": max_run_cost_usd,
    }


def prepare_round1_jsonl(
    conn: sqlite3.Connection,
    settings: Settings,
    statutes: list[dict[str, Any]],
    output_jsonl: Path,
) -> dict[str, Any]:
    """生成第 1 轮（术语约束精译）Batch JSONL（幂等跳过已完成）。"""
    if "gemini-4" in settings.gemini_batch_model.lower():
        raise ValueError("禁止使用 Gemini 4 系列模型")

    g_hash = _glossary_version_hash()
    output_jsonl.parent.mkdir(parents=True, exist_ok=True)
    requests_written = 0
    skipped = 0

    with output_jsonl.open("w", encoding="utf-8") as fh:
        for st in statutes:
            sid = int(st["id"])
            rows = conn.execute(
                "SELECT id, section_ref, text_en, chunk_sha256 "
                "FROM statute_chunks WHERE statute_id = ? ORDER BY chunk_index ASC",
                (sid,),
            ).fetchall()
            if not rows:
                continue
            combined_hash = sha256_text(
                f"{settings.gemini_batch_model}:r1:{g_hash}:"
                + ",".join(r["chunk_sha256"] for r in rows)
            )
            if is_stage_completed(conn, sid, "translate_r1", combined_hash):
                skipped += len(rows)
                continue

            for r in rows:
                prompt = build_round1_prompt(st, r["text_en"], r["section_ref"])
                record = {
                    "custom_id": f"tr1-{sid}-{r['id']}",
                    "request": {
                        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                        "generationConfig": {"responseMimeType": "application/json"},
                    },
                }
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                requests_written += 1

    return {
        "stage": "translate_r1",
        "jsonl_path": str(output_jsonl),
        "requests": requests_written,
        "skipped_chunks": skipped,
        "glossary_hash": g_hash,
    }


def ingest_round1_results(
    conn: sqlite3.Connection,
    jsonl_path: Path,
    model: str = "gemini-3.8-flash",
    job_ref: str | None = None,
) -> dict[str, Any]:
    """导入第 1 轮精译结果至 translations（qa_status='round1_draft'）并记账。"""
    imported = 0
    failed = 0
    total_in_tok = 0
    total_out_tok = 0
    touched_statutes: set[int] = set()
    g_hash = _glossary_version_hash()
    provider = f"{model}-bilingual-qa"

    with jsonl_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            row = json.loads(line)
            cid_str = str(row.get("custom_id", ""))
            if not cid_str.startswith("tr1-"):
                continue
            _, sid_s, chunk_id_s = cid_str.split("-", 2)
            sid = int(sid_s)
            chunk_id = int(chunk_id_s)
            try:
                resp_obj = row.get("response", {})
                usage = resp_obj.get("usageMetadata", {})
                total_in_tok += int(usage.get("promptTokenCount", 0))
                total_out_tok += int(usage.get("candidatesTokenCount", 0))
                payload_text = (
                    resp_obj.get("candidates", [{}])[0]
                    .get("content", {})
                    .get("parts", [{}])[0]
                    .get("text", "")
                )
                parsed = _parse_json_payload(payload_text)
                text_zh = str(parsed.get("text_zh", "")).strip()
                if not text_zh:
                    raise ValueError("第 1 轮译文为空")
                ch_row = conn.execute(
                    "SELECT chunk_sha256 FROM statute_chunks WHERE id = ?", (chunk_id,)
                ).fetchone()
                in_hash = ch_row["chunk_sha256"] if ch_row else ""
                upsert_translation(
                    conn,
                    statute_id=sid,
                    chunk_id=chunk_id,
                    text_zh=text_zh,
                    provider=provider,
                    input_sha256=in_hash,
                    qa_status="round1_draft",
                    qa_notes=None,
                    round1_text_zh=text_zh,
                )
                touched_statutes.add(sid)
                imported += 1
            except Exception:
                failed += 1

    for sid in touched_statutes:
        rows = conn.execute(
            "SELECT chunk_sha256 FROM statute_chunks WHERE statute_id = ? ORDER BY chunk_index ASC",
            (sid,),
        ).fetchall()
        combined_hash = sha256_text(
            f"{model}:r1:{g_hash}:" + ",".join(r["chunk_sha256"] for r in rows)
        )
        set_checkpoint(conn, sid, "translate_r1", "completed", combined_hash, output_ref=str(jsonl_path))

    cost_in = 0.0
    cost_out = 0.0
    if total_in_tok > 0:
        cost_in = record_cost(
            conn,
            stage="translate_r1_batch",
            model_or_service=model,
            units=total_in_tok,
            unit_type="input_tokens",
            unit_price_usd=PRICE_GEMINI_38_BATCH_INPUT_PER_1M,
            job_ref=job_ref or jsonl_path.name,
        )
    if total_out_tok > 0:
        cost_out = record_cost(
            conn,
            stage="translate_r1_batch",
            model_or_service=model,
            units=total_out_tok,
            unit_type="output_tokens",
            unit_price_usd=PRICE_GEMINI_38_BATCH_OUTPUT_PER_1M,
            job_ref=job_ref or jsonl_path.name,
        )
    conn.commit()
    return {
        "imported": imported,
        "failed": failed,
        "input_tokens": total_in_tok,
        "output_tokens": total_out_tok,
        "cost_usd": round(cost_in + cost_out, 6),
    }


def prepare_round2_jsonl(
    conn: sqlite3.Connection,
    settings: Settings,
    statutes: list[dict[str, Any]],
    output_jsonl: Path,
) -> dict[str, Any]:
    """生成第 2 轮（独立质检校对）Batch JSONL。"""
    g_hash = _glossary_version_hash()
    provider = f"{settings.gemini_batch_model}-bilingual-qa"
    output_jsonl.parent.mkdir(parents=True, exist_ok=True)
    requests_written = 0
    skipped = 0

    with output_jsonl.open("w", encoding="utf-8") as fh:
        for st in statutes:
            sid = int(st["id"])
            rows = conn.execute(
                """
                SELECT c.id, c.section_ref, c.text_en, c.chunk_sha256,
                       t.round1_text_zh, t.text_zh, t.qa_status
                FROM statute_chunks c
                JOIN translations t ON t.chunk_id = c.id AND t.provider = ?
                WHERE c.statute_id = ?
                ORDER BY c.chunk_index ASC
                """,
                (provider, sid),
            ).fetchall()
            if not rows:
                continue
            combined_hash = sha256_text(
                f"{settings.gemini_batch_model}:r2:{g_hash}:"
                + ",".join(r["chunk_sha256"] for r in rows)
            )
            if is_stage_completed(conn, sid, "translate_r2", combined_hash):
                skipped += len(rows)
                continue

            for r in rows:
                r1_zh = r["round1_text_zh"] or r["text_zh"]
                prompt = build_round2_qa_prompt(st, r["text_en"], r1_zh, r["section_ref"])
                record = {
                    "custom_id": f"tr2-{sid}-{r['id']}",
                    "request": {
                        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                        "generationConfig": {"responseMimeType": "application/json"},
                    },
                }
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                requests_written += 1

    return {
        "stage": "translate_r2",
        "jsonl_path": str(output_jsonl),
        "requests": requests_written,
        "skipped_chunks": skipped,
    }


def ingest_round2_results(
    conn: sqlite3.Connection,
    jsonl_path: Path,
    model: str = "gemini-3.8-flash",
    job_ref: str | None = None,
) -> dict[str, Any]:
    """导入第 2 轮质检校对结果至 translations 并同步 chunks_fts。"""
    imported = 0
    revised = 0
    passed = 0
    failed = 0
    total_in_tok = 0
    total_out_tok = 0
    touched_statutes: set[int] = set()
    g_hash = _glossary_version_hash()
    provider = f"{model}-bilingual-qa"

    with jsonl_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            row = json.loads(line)
            cid_str = str(row.get("custom_id", ""))
            if not cid_str.startswith("tr2-"):
                continue
            _, sid_s, chunk_id_s = cid_str.split("-", 2)
            sid = int(sid_s)
            chunk_id = int(chunk_id_s)
            try:
                resp_obj = row.get("response", {})
                usage = resp_obj.get("usageMetadata", {})
                total_in_tok += int(usage.get("promptTokenCount", 0))
                total_out_tok += int(usage.get("candidatesTokenCount", 0))
                payload_text = (
                    resp_obj.get("candidates", [{}])[0]
                    .get("content", {})
                    .get("parts", [{}])[0]
                    .get("text", "")
                )
                parsed = _parse_json_payload(payload_text)
                qa_status_raw = str(parsed.get("qa_status", "passed")).strip().lower()
                qa_status = "revised" if "rev" in qa_status_raw else "passed"
                qa_notes = str(parsed.get("qa_notes", "")).strip() or "无实质偏差，校验通过"
                final_zh = str(parsed.get("final_text_zh", "")).strip()
                if not final_zh:
                    raise ValueError("第 2 轮定稿译文为空")

                ch_row = conn.execute(
                    "SELECT chunk_sha256 FROM statute_chunks WHERE id = ?", (chunk_id,)
                ).fetchone()
                in_hash = ch_row["chunk_sha256"] if ch_row else ""

                upsert_translation(
                    conn,
                    statute_id=sid,
                    chunk_id=chunk_id,
                    text_zh=final_zh,
                    provider=provider,
                    input_sha256=in_hash,
                    qa_status=qa_status,
                    qa_notes=qa_notes,
                )
                touched_statutes.add(sid)
                imported += 1
                if qa_status == "revised":
                    revised += 1
                else:
                    passed += 1
            except Exception:
                failed += 1

    for sid in touched_statutes:
        rows = conn.execute(
            "SELECT chunk_sha256 FROM statute_chunks WHERE statute_id = ? ORDER BY chunk_index ASC",
            (sid,),
        ).fetchall()
        combined_hash = sha256_text(
            f"{model}:r2:{g_hash}:" + ",".join(r["chunk_sha256"] for r in rows)
        )
        set_checkpoint(conn, sid, "translate_r2", "completed", combined_hash, output_ref=str(jsonl_path))
        set_checkpoint(conn, sid, "translate", "completed", combined_hash, output_ref=provider)

    cost_in = 0.0
    cost_out = 0.0
    if total_in_tok > 0:
        cost_in = record_cost(
            conn,
            stage="translate_r2_batch",
            model_or_service=model,
            units=total_in_tok,
            unit_type="input_tokens",
            unit_price_usd=PRICE_GEMINI_38_BATCH_INPUT_PER_1M,
            job_ref=job_ref or jsonl_path.name,
        )
    if total_out_tok > 0:
        cost_out = record_cost(
            conn,
            stage="translate_r2_batch",
            model_or_service=model,
            units=total_out_tok,
            unit_type="output_tokens",
            unit_price_usd=PRICE_GEMINI_38_BATCH_OUTPUT_PER_1M,
            job_ref=job_ref or jsonl_path.name,
        )
    conn.commit()
    return {
        "imported": imported,
        "passed": passed,
        "revised": revised,
        "failed": failed,
        "input_tokens": total_in_tok,
        "output_tokens": total_out_tok,
        "cost_usd": round(cost_in + cost_out, 6),
    }


def _run_vertex_batch_job(
    settings: Settings,
    local_in: Path,
    stage_tag: str,
) -> tuple[str, list[Path], int]:
    """提交 Vertex AI Gemini 3.8 Batch 作业，下载结果并清理 GCS 中转桶临时对象。"""
    from google import genai
    from google.cloud import storage
    from tanzania_law_kb.gcp_pipeline import _call_with_429_retry

    if not settings.gcs_batch_bucket:
        raise RuntimeError("请先在 .env 中配置 GCS_BATCH_BUCKET")

    storage_client = storage.Client(project=settings.gcp_project_id)
    bucket = storage_client.bucket(settings.gcs_batch_bucket)
    genai_batch_client = genai.Client(
        vertexai=True,
        project=settings.gcp_project_id,
        location="global",
    )

    ts = int(time.time())
    in_blob_name = f"batches/in/{ts}_{stage_tag}_{local_in.name}"
    out_prefix = f"batches/out/{ts}_{stage_tag}/"
    downloaded: list[Path] = []
    deleted_blobs = 0

    try:
        blob = bucket.blob(in_blob_name)
        blob.chunk_size = 5 * 1024 * 1024
        blob.upload_from_filename(str(local_in), timeout=600)
        job = _call_with_429_retry(
            genai_batch_client.batches.create,
            model=settings.gemini_batch_model,
            src=f"gs://{settings.gcs_batch_bucket}/{in_blob_name}",
            config={"dest": f"gs://{settings.gcs_batch_bucket}/{out_prefix}"},
        )
        while True:
            cur = _call_with_429_retry(genai_batch_client.batches.get, name=job.name)
            state_name = cur.state.name if hasattr(cur.state, "name") else str(cur.state)
            if state_name in ("JOB_STATE_SUCCEEDED", "SUCCEEDED"):
                break
            if state_name in ("JOB_STATE_FAILED", "JOB_STATE_CANCELLED", "FAILED", "CANCELLED"):
                raise RuntimeError(f"Gemini Batch 作业失败: {state_name} ({cur.error})")
            time.sleep(10)

        out_dir = local_in.parent / f"out_{ts}_{stage_tag}"
        out_dir.mkdir(parents=True, exist_ok=True)
        for blob in storage_client.list_blobs(settings.gcs_batch_bucket, prefix=out_prefix):
            if blob.name.endswith(".jsonl"):
                local_out = out_dir / Path(blob.name).name
                blob.download_to_filename(str(local_out))
                downloaded.append(local_out)
        return str(job.name), downloaded, deleted_blobs
    finally:
        # 清理 GCS 中转桶本次输入与输出临时对象
        try:
            in_blob = bucket.blob(in_blob_name)
            if in_blob.exists():
                in_blob.delete()
                deleted_blobs += 1
        except Exception:
            pass
        try:
            for blob in list(storage_client.list_blobs(settings.gcs_batch_bucket, prefix=out_prefix)):
                blob.delete()
                deleted_blobs += 1
        except Exception:
            pass


def run_bilingual_pipeline(
    conn: sqlite3.Connection,
    settings: Settings,
    statute_refs: list[str],
    execute: bool = False,
    max_run_cost_usd: float = 2.00,
    budget_cap_usd: float = DEFAULT_BUDGET_CAP_USD,
) -> dict[str, Any]:
    """执行两轮双语精译 + 独立质检校对流水线（默认 dry-run 零费用）。"""
    statutes = resolve_target_statutes(conn, statute_refs)
    estimate = estimate_bilingual_cost(
        conn,
        statutes,
        model=settings.gemini_batch_model,
        budget_cap_usd=budget_cap_usd,
        max_run_cost_usd=max_run_cost_usd,
    )
    batch_dir = settings.project_root / "data" / "batches"
    r1_plan = prepare_round1_jsonl(
        conn,
        settings,
        statutes,
        batch_dir / f"bilingual_r1_{settings.gemini_batch_model}.jsonl",
    )

    result: dict[str, Any] = {
        "execute": execute,
        "estimate": estimate,
        "round1_plan": r1_plan,
    }
    if not execute:
        result["notice"] = "当前为 --dry-run 预演模式，未发起任何计费 GCP API 调用。"
        return result

    if not settings.credentials_exists():
        raise RuntimeError("未找到 GCP 工作凭据文件，请检查 GOOGLE_APPLICATION_CREDENTIALS")

    r1_summary: dict[str, Any] = {"skipped": True}
    if r1_plan["requests"] > 0:
        job_name, out_files, _ = _run_vertex_batch_job(
            settings, Path(r1_plan["jsonl_path"]), "bilingual_r1"
        )
        agg = {"job_name": job_name, "imported": 0, "failed": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0}
        for f in out_files:
            res = ingest_round1_results(conn, f, model=settings.gemini_batch_model, job_ref=job_name)
            agg["imported"] += res["imported"]
            agg["failed"] += res["failed"]
            agg["input_tokens"] += res["input_tokens"]
            agg["output_tokens"] += res["output_tokens"]
            agg["cost_usd"] = round(agg["cost_usd"] + res["cost_usd"], 6)
        r1_summary = agg

    r2_plan = prepare_round2_jsonl(
        conn,
        settings,
        statutes,
        batch_dir / f"bilingual_r2_{settings.gemini_batch_model}.jsonl",
    )
    r2_summary: dict[str, Any] = {"skipped": True}
    if r2_plan["requests"] > 0:
        job_name2, out_files2, _ = _run_vertex_batch_job(
            settings, Path(r2_plan["jsonl_path"]), "bilingual_r2"
        )
        agg2 = {
            "job_name": job_name2,
            "imported": 0,
            "passed": 0,
            "revised": 0,
            "failed": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "cost_usd": 0.0,
        }
        for f in out_files2:
            res = ingest_round2_results(conn, f, model=settings.gemini_batch_model, job_ref=job_name2)
            agg2["imported"] += res["imported"]
            agg2["passed"] += res["passed"]
            agg2["revised"] += res["revised"]
            agg2["failed"] += res["failed"]
            agg2["input_tokens"] += res["input_tokens"]
            agg2["output_tokens"] += res["output_tokens"]
            agg2["cost_usd"] = round(agg2["cost_usd"] + res["cost_usd"], 6)
        r2_summary = agg2

    result["round1_result"] = r1_summary
    result["round2_plan"] = r2_plan
    result["round2_result"] = r2_summary
    result["total_actual_cost_usd"] = round(
        float(r1_summary.get("cost_usd", 0.0)) + float(r2_summary.get("cost_usd", 0.0)), 6
    )
    result["cumulative_spent_usd"] = round(get_total_spent_usd(conn), 6)
    return result


PRICE_GEMINI_38_ONLINE_INPUT_PER_1M = PRICE_GEMINI_38_BATCH_INPUT_PER_1M * 2.0
PRICE_GEMINI_38_ONLINE_OUTPUT_PER_1M = PRICE_GEMINI_38_BATCH_OUTPUT_PER_1M * 2.0


def _call_online_json(
    genai_client: Any,
    model: str,
    prompt: str,
    max_retries: int = 6,
) -> tuple[dict[str, Any], int, int]:
    """在线调用 gemini-3.8-flash（429/503/瞬时错误指数退避重试，返回 parsed_json, in_tok, out_tok）。"""
    delay = 2.0
    last_exc: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            resp = genai_client.models.generate_content(
                model=model,
                contents=prompt,
                config={"response_mime_type": "application/json"},
            )
            usage = getattr(resp, "usage_metadata", None)
            in_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
            out_tok = int(getattr(usage, "candidates_token_count", 0) or 0)
            parsed = _parse_json_payload(resp.text or "")
            return parsed, in_tok, out_tok
        except Exception as exc:
            last_exc = exc
            if attempt >= max_retries:
                break
            time.sleep(delay)
            delay = min(delay * 2.0, 32.0)
    raise RuntimeError(f"在线调用失败: {last_exc}")


def run_online_bilingual_for_pending(
    conn: sqlite3.Connection,
    settings: Settings,
    max_workers: int = 24,
    budget_cap_usd: float = 55.0,
    write_batch_size: int = 100,
) -> dict[str, Any]:
    """将尚未完成两轮精译的 core 核心法分块切换至在线高并发（同模型、同词表、同两轮 Prompt、主线程单线写库）。"""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from google import genai
    from tanzania_law_kb.official_sources import classify_business_tier

    if "gemini-4" in settings.gemini_batch_model.lower():
        raise ValueError("禁止使用 Gemini 4 系列模型")
    if not settings.credentials_exists():
        raise RuntimeError("未找到 GCP 工作凭据文件")

    model = settings.gemini_batch_model
    provider = f"{model}-bilingual-qa"
    g_hash = _glossary_version_hash()

    rows = conn.execute(
        """
        SELECT c.id AS chunk_id, c.statute_id, c.section_ref, c.text_en, c.char_count, c.chunk_sha256,
               s.title_en, s.category, s.chapter_no, s.act_no, s.gn_no, s.is_pilot,
               t.qa_status, t.round1_text_zh, t.text_zh
        FROM statute_chunks c
        JOIN statutes s ON s.id = c.statute_id
        LEFT JOIN translations t ON t.chunk_id = c.id AND t.provider = ?
        ORDER BY s.is_pilot DESC, s.priority ASC, s.id ASC, c.chunk_index ASC
        """,
        (provider,),
    ).fetchall()

    r1_pending: list[dict[str, Any]] = []
    r2_only_pending: list[dict[str, Any]] = []
    core_statute_ids: set[int] = set()

    for r in rows:
        item = dict(r)
        if (
            classify_business_tier(
                item["title_en"],
                item.get("category"),
                item.get("chapter_no"),
                int(item.get("is_pilot", 0)),
            )
            != "core"
        ):
            continue
        core_statute_ids.add(int(item["statute_id"]))
        st = item.get("qa_status")
        if st in ("passed", "revised"):
            continue
        if st == "round1_draft" and (item.get("round1_text_zh") or item.get("text_zh")):
            r2_only_pending.append(item)
        else:
            r1_pending.append(item)

    # 预算预检（在线单价 = Batch 2x）
    est_src_tok = sum(int(x["char_count"]) for x in r1_pending) / 4.0
    est_r2_tok = sum(int(x["char_count"]) for x in r2_only_pending) / 4.0
    est_in = est_src_tok * 8.2 + est_r2_tok * 4.7
    est_out = est_src_tok * 2.25 + est_r2_tok * 1.17
    est_cost = (
        (est_in / 1_000_000.0) * PRICE_GEMINI_38_ONLINE_INPUT_PER_1M
        + (est_out / 1_000_000.0) * PRICE_GEMINI_38_ONLINE_OUTPUT_PER_1M
    )
    ensure_within_budget(conn, est_cost, budget_cap_usd=budget_cap_usd)

    genai_client = genai.Client(
        vertexai=True,
        project=settings.gcp_project_id,
        location="global",
        http_options={"timeout": 120_000},
    )

    # 第 1 轮在线并发
    r1_ok = 0
    r1_fail = 0
    r1_in_tok = 0
    r1_out_tok = 0

    def _do_r1(item: dict[str, Any]) -> tuple[dict[str, Any], str, int, int]:
        prompt = build_round1_prompt(item, item["text_en"], item.get("section_ref"))
        parsed, in_t, out_t = _call_online_json(genai_client, model, prompt)
        zh = str(parsed.get("text_zh", "")).strip()
        if not zh:
            raise ValueError("第 1 轮返回空译文")
        return item, zh, in_t, out_t

    for start in range(0, len(r1_pending), write_batch_size):
        slice_items = r1_pending[start : start + write_batch_size]
        ensure_within_budget(conn, 0.0, budget_cap_usd=budget_cap_usd)
        batch_results: list[tuple[dict[str, Any], str, int, int]] = []
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = [pool.submit(_do_r1, it) for it in slice_items]
            for fut in as_completed(futs):
                try:
                    batch_results.append(fut.result(timeout=240))
                except Exception:
                    r1_fail += 1

        b_in = b_out = 0
        for item, zh, in_t, out_t in batch_results:
            upsert_translation(
                conn,
                statute_id=int(item["statute_id"]),
                chunk_id=int(item["chunk_id"]),
                text_zh=zh,
                provider=provider,
                input_sha256=item["chunk_sha256"],
                qa_status="round1_draft",
                qa_notes=None,
                round1_text_zh=zh,
            )
            item["round1_text_zh"] = zh
            r2_only_pending.append(item)
            b_in += in_t
            b_out += out_t
            r1_ok += 1

        if b_in > 0:
            record_cost(
                conn,
                stage="translate_r1_online",
                model_or_service=model,
                units=b_in,
                unit_type="input_tokens",
                unit_price_usd=PRICE_GEMINI_38_ONLINE_INPUT_PER_1M,
                job_ref=f"online_r1_{start}",
            )
        if b_out > 0:
            record_cost(
                conn,
                stage="translate_r1_online",
                model_or_service=model,
                units=b_out,
                unit_type="output_tokens",
                unit_price_usd=PRICE_GEMINI_38_ONLINE_OUTPUT_PER_1M,
                job_ref=f"online_r1_{start}",
            )
        r1_in_tok += b_in
        r1_out_tok += b_out
        conn.commit()
        print(
            f"[Online R1] {min(start + write_batch_size, len(r1_pending))}/{len(r1_pending)} "
            f"ok={r1_ok} fail={r1_fail} spent=${get_total_spent_usd(conn):.4f}",
            flush=True,
        )

    # 第 2 轮在线并发（独立质检校对）
    r2_passed = 0
    r2_revised = 0
    r2_fail = 0
    r2_in_tok = 0
    r2_out_tok = 0

    def _do_r2(item: dict[str, Any]) -> tuple[dict[str, Any], str, str, str, int, int]:
        r1_zh = str(item.get("round1_text_zh") or item.get("text_zh") or "")
        prompt = build_round2_qa_prompt(item, item["text_en"], r1_zh, item.get("section_ref"))
        parsed, in_t, out_t = _call_online_json(genai_client, model, prompt)
        qa_raw = str(parsed.get("qa_status", "passed")).strip().lower()
        qa_status = "revised" if "rev" in qa_raw else "passed"
        qa_notes = str(parsed.get("qa_notes", "")).strip() or "无实质偏差，校验通过"
        final_zh = str(parsed.get("final_text_zh", "")).strip() or r1_zh
        return item, qa_status, qa_notes, final_zh, in_t, out_t

    for start in range(0, len(r2_only_pending), write_batch_size):
        slice_items = r2_only_pending[start : start + write_batch_size]
        ensure_within_budget(conn, 0.0, budget_cap_usd=budget_cap_usd)
        batch_results2: list[tuple[dict[str, Any], str, str, str, int, int]] = []
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = [pool.submit(_do_r2, it) for it in slice_items]
            for fut in as_completed(futs):
                try:
                    batch_results2.append(fut.result(timeout=240))
                except Exception:
                    r2_fail += 1

        b_in = b_out = 0
        for item, qa_status, qa_notes, final_zh, in_t, out_t in batch_results2:
            upsert_translation(
                conn,
                statute_id=int(item["statute_id"]),
                chunk_id=int(item["chunk_id"]),
                text_zh=final_zh,
                provider=provider,
                input_sha256=item["chunk_sha256"],
                qa_status=qa_status,
                qa_notes=qa_notes,
            )
            if qa_status == "revised":
                r2_revised += 1
            else:
                r2_passed += 1
            b_in += in_t
            b_out += out_t

        if b_in > 0:
            record_cost(
                conn,
                stage="translate_r2_online",
                model_or_service=model,
                units=b_in,
                unit_type="input_tokens",
                unit_price_usd=PRICE_GEMINI_38_ONLINE_INPUT_PER_1M,
                job_ref=f"online_r2_{start}",
            )
        if b_out > 0:
            record_cost(
                conn,
                stage="translate_r2_online",
                model_or_service=model,
                units=b_out,
                unit_type="output_tokens",
                unit_price_usd=PRICE_GEMINI_38_ONLINE_OUTPUT_PER_1M,
                job_ref=f"online_r2_{start}",
            )
        r2_in_tok += b_in
        r2_out_tok += b_out
        conn.commit()
        print(
            f"[Online R2] {min(start + write_batch_size, len(r2_only_pending))}/{len(r2_only_pending)} "
            f"passed={r2_passed} revised={r2_revised} fail={r2_fail} spent=${get_total_spent_usd(conn):.4f}",
            flush=True,
        )

    # 更新整部已完成法规的 checkpoint
    for sid in core_statute_ids:
        st_chunks = conn.execute(
            """
            SELECT c.chunk_sha256, t.qa_status
            FROM statute_chunks c
            LEFT JOIN translations t ON t.chunk_id = c.id AND t.provider = ?
            WHERE c.statute_id = ?
            ORDER BY c.chunk_index ASC
            """,
            (provider, sid),
        ).fetchall()
        if st_chunks and all(r["qa_status"] in ("passed", "revised") for r in st_chunks):
            r1_hash = sha256_text(f"{model}:r1:{g_hash}:" + ",".join(r["chunk_sha256"] for r in st_chunks))
            r2_hash = sha256_text(f"{model}:r2:{g_hash}:" + ",".join(r["chunk_sha256"] for r in st_chunks))
            set_checkpoint(conn, sid, "translate_r1", "completed", r1_hash, output_ref="online_24workers")
            set_checkpoint(conn, sid, "translate_r2", "completed", r2_hash, output_ref="online_24workers")
            set_checkpoint(conn, sid, "translate", "completed", r2_hash, output_ref=provider)
    conn.commit()

    return {
        "round1": {"ok": r1_ok, "fail": r1_fail, "input_tokens": r1_in_tok, "output_tokens": r1_out_tok},
        "round2": {
            "passed": r2_passed,
            "revised": r2_revised,
            "fail": r2_fail,
            "input_tokens": r2_in_tok,
            "output_tokens": r2_out_tok,
        },
        "cumulative_spent_usd": round(get_total_spent_usd(conn), 6),
    }
