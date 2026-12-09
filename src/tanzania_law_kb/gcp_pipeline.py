"""GCP 批处理流水线模块：Document AI OCR / Gemini 3.8 Batch。

安全与费用红线：
1. 绝不读取或打印凭据 JSON 明文，仅通过 GOOGLE_APPLICATION_CREDENTIALS 路径引用。
2. 禁止使用 Gemini 4 系列模型，仅使用 gemini-3.8。
3. 所有阶段严格校验 pipeline_checkpoints(statute_id, stage, input_sha256)，幂等防重复扣费。
4. 默认 dry_run=True 或需显式 execute=True 才会发起真实 GCP API 调用。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import numpy as np

from tanzania_law_kb.config import Settings
from tanzania_law_kb.cost_ledger import (
    PRICE_DOCAI_OCR_PER_PAGE,
    PRICE_EMBEDDING_001_BATCH_PER_1M,
    PRICE_GEMINI_38_BATCH_INPUT_PER_1M,
    PRICE_GEMINI_38_BATCH_OUTPUT_PER_1M,
    ensure_within_budget,
    record_cost,
)
from tanzania_law_kb.db import (
    is_stage_completed,
    replace_statute_chunks,
    set_checkpoint,
    sha256_text,
    upsert_compliance_summary,
    upsert_embedding,
)
from tanzania_law_kb.official_sources import classify_business_tier
from tanzania_law_kb.scraper import chunk_text


def select_target_statutes(
    conn: sqlite3.Connection,
    mode: str = "pilot",
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """按 pilot（5~10 部核心法规）或 all（全量 501 部）筛选待处理法规。"""
    if mode == "pilot":
        sql = "SELECT * FROM statutes WHERE is_pilot = 1 ORDER BY priority ASC, id ASC"
    elif mode == "all":
        sql = "SELECT * FROM statutes ORDER BY is_pilot DESC, priority ASC, id ASC"
    else:
        raise ValueError(f"不支持的运行模式: {mode}（仅支持 pilot / all）")

    if limit is not None and limit > 0:
        sql += f" LIMIT {int(limit)}"
    return [dict(r) for r in conn.execute(sql).fetchall()]


def build_gemini_summary_prompt(statute: dict[str, Any], full_text_en: str) -> str:
    """构造 Gemini 3.8 合规摘要与修订/GN 关系提取提示词。"""
    truncated = full_text_en[:32000]
    return (
        "你是坦桑尼亚矿业与商业合规法律分析专家。请阅读以下坦桑尼亚法规原文，"
        "严格以 JSON 格式输出：\n"
        '{"summary_zh": "中文核心合规摘要（含适用主体、核心义务、罚则与矿业相关性）", '
        '"key_obligations": ["义务1", "义务2"], '
        '"amendment_relations": [{"relation_type": "amends|amended_by|subsidiary_of|repeals", '
        '"target_ref": "Chapter/Act/GN 编号", "notes": "修订或附属关系说明"}]}\n\n'
        f"法规名称: {statute['title_en']}\n"
        f"编号: {statute.get('chapter_no') or ''} / {statute.get('act_no') or ''} / {statute.get('gn_no') or ''}\n"
        f"原文节选:\n{truncated}"
    )


def prepare_gemini_batch_jsonl(
    conn: sqlite3.Connection,
    settings: Settings,
    statutes: list[dict[str, Any]],
    output_jsonl: Path,
) -> dict[str, Any]:
    """为 Gemini 3.8 Batch API 生成离线 JSONL 请求文件（零费用本地准备）。"""
    if "gemini-4" in settings.gemini_batch_model.lower():
        raise ValueError("禁止使用 Gemini 4 系列模型")

    output_jsonl.parent.mkdir(parents=True, exist_ok=True)
    requests_written = 0
    skipped_completed = 0

    with output_jsonl.open("w", encoding="utf-8") as fh:
        for st in statutes:
            sid = int(st["id"])
            chunks = conn.execute(
                "SELECT text_en FROM statute_chunks WHERE statute_id = ? ORDER BY chunk_index ASC",
                (sid,),
            ).fetchall()
            if not chunks:
                continue
            # 业务相关性分层：非核心法规跳过中文摘要/翻译，仅保留英文原文 + FTS5/向量检索
            tier = classify_business_tier(
                st.get("title_en", ""),
                st.get("category"),
                st.get("chapter_no"),
                int(st.get("is_pilot", 0)),
            )
            if tier != "core":
                continue
            full_text = "\n\n".join(r["text_en"] for r in chunks)
            in_hash = sha256_text(f"{settings.gemini_batch_model}:{full_text}")
            if is_stage_completed(conn, sid, "summarize", in_hash):
                skipped_completed += 1
                continue

            prompt = build_gemini_summary_prompt(st, full_text)
            record = {
                "custom_id": f"statute-{sid}",
                "request": {
                    "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                    "generationConfig": {"responseMimeType": "application/json"},
                },
            }
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            requests_written += 1

    return {
        "stage": "summarize",
        "model": settings.gemini_batch_model,
        "jsonl_path": str(output_jsonl),
        "requests": requests_written,
        "skipped_completed": skipped_completed,
    }


def ingest_gemini_batch_results(
    conn: sqlite3.Connection,
    jsonl_path: Path,
    model: str = "gemini-3.8-flash",
    job_ref: str | None = None,
) -> dict[str, int]:
    """将 Gemini 3.8 Batch 输出 JSONL 结果幂等回写 SQLite，并记录精确 token 费用台账。"""
    imported = 0
    failed = 0
    total_in_tok = 0
    total_out_tok = 0
    with jsonl_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            row = json.loads(line)
            custom_id = str(row.get("custom_id", ""))
            if not custom_id.startswith("statute-"):
                continue
            sid = int(custom_id.split("-", 1)[1])

            try:
                resp_obj = row.get("response", {})
                usage = resp_obj.get("usageMetadata", {})
                total_in_tok += int(usage.get("promptTokenCount", 0))
                total_out_tok += int(usage.get("candidatesTokenCount", 0))

                text_payload = (
                    resp_obj.get("candidates", [{}])[0]
                    .get("content", {})
                    .get("parts", [{}])[0]
                    .get("text", "")
                )
                parsed = json.loads(text_payload)
                chunks = conn.execute(
                    "SELECT text_en FROM statute_chunks WHERE statute_id = ? ORDER BY chunk_index ASC",
                    (sid,),
                ).fetchall()
                full_text = "\n\n".join(r["text_en"] for r in chunks)
                in_hash = sha256_text(f"{model}:{full_text}")

                upsert_compliance_summary(
                    conn,
                    statute_id=sid,
                    summary_zh=parsed.get("summary_zh", ""),
                    key_obligations=parsed.get("key_obligations", []),
                    amendment_relations=parsed.get("amendment_relations", []),
                    model=model,
                    input_sha256=in_hash,
                )
                set_checkpoint(conn, sid, "summarize", "completed", in_hash, output_ref=str(jsonl_path))
                imported += 1
            except Exception as exc:
                set_checkpoint(conn, sid, "summarize", "failed", "parse_error", error_message=str(exc))
                failed += 1

    if total_in_tok > 0:
        record_cost(
            conn,
            stage="gemini_batch",
            model_or_service=model,
            units=total_in_tok,
            unit_type="input_tokens",
            unit_price_usd=PRICE_GEMINI_38_BATCH_INPUT_PER_1M,
            job_ref=job_ref or str(jsonl_path.name),
        )
    if total_out_tok > 0:
        record_cost(
            conn,
            stage="gemini_batch",
            model_or_service=model,
            units=total_out_tok,
            unit_type="output_tokens",
            unit_price_usd=PRICE_GEMINI_38_BATCH_OUTPUT_PER_1M,
            job_ref=job_ref or str(jsonl_path.name),
        )
    conn.commit()
    return {
        "imported": imported,
        "failed": failed,
        "input_tokens": total_in_tok,
        "output_tokens": total_out_tok,
    }


def prepare_embedding_batch_jsonl(
    conn: sqlite3.Connection,
    settings: Settings,
    statutes: list[dict[str, Any]],
    output_jsonl: Path,
) -> dict[str, Any]:
    """为 gemini-embedding-001 Batch API 生成离线 JSONL 请求文件。"""
    output_jsonl.parent.mkdir(parents=True, exist_ok=True)
    requests_written = 0
    skipped_completed = 0

    with output_jsonl.open("w", encoding="utf-8") as fh:
        for st in statutes:
            sid = int(st["id"])
            rows = conn.execute(
                "SELECT id, text_en, chunk_sha256 FROM statute_chunks WHERE statute_id = ? ORDER BY chunk_index ASC",
                (sid,),
            ).fetchall()
            if not rows:
                continue

            combined_hash = sha256_text(
                f"{settings.gemini_embedding_model}:" + ",".join(r["chunk_sha256"] for r in rows)
            )
            if is_stage_completed(conn, sid, "embed", combined_hash):
                skipped_completed += 1
                continue

            for r in rows:
                record = {
                    "custom_id": f"chunk-{sid}-{r['id']}",
                    "request": {
                        "model": f"models/{settings.gemini_embedding_model}",
                        "content": {"parts": [{"text": r["text_en"][:8000]}]},
                    },
                }
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                requests_written += 1

    return {
        "stage": "embed",
        "model": settings.gemini_embedding_model,
        "jsonl_path": str(output_jsonl),
        "requests": requests_written,
        "skipped_completed": skipped_completed,
    }


def ingest_embedding_batch_results(
    conn: sqlite3.Connection,
    jsonl_path: Path,
    model: str = "gemini-embedding-001",
) -> dict[str, int]:
    """将 gemini-embedding-001 Batch 输出向量导入 SQLite BLOB。"""
    imported = 0
    touched_statutes: set[int] = set()

    with jsonl_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            row = json.loads(line)
            cid_str = str(row.get("custom_id", ""))
            if not cid_str.startswith("chunk-"):
                continue
            _, sid_s, chunk_id_s = cid_str.split("-", 2)
            sid = int(sid_s)
            chunk_id = int(chunk_id_s)
            values = row.get("response", {}).get("embedding", {}).get("values", [])
            if not values:
                continue

            vec = np.asarray(values, dtype=np.float32)
            chunk_row = conn.execute("SELECT chunk_sha256 FROM statute_chunks WHERE id = ?", (chunk_id,)).fetchone()
            in_hash = chunk_row["chunk_sha256"] if chunk_row else ""
            upsert_embedding(
                conn,
                statute_id=sid,
                chunk_id=chunk_id,
                vector_blob=vec.tobytes(),
                dimensions=int(vec.shape[0]),
                model=model,
                input_sha256=in_hash,
            )
            touched_statutes.add(sid)
            imported += 1

    for sid in touched_statutes:
        rows = conn.execute(
            "SELECT chunk_sha256 FROM statute_chunks WHERE statute_id = ? ORDER BY chunk_index ASC",
            (sid,),
        ).fetchall()
        combined_hash = sha256_text(f"{model}:" + ",".join(r["chunk_sha256"] for r in rows))
        set_checkpoint(conn, sid, "embed", "completed", combined_hash, output_ref=str(jsonl_path))

    conn.commit()
    return {"imported": imported, "statutes_updated": len(touched_statutes)}


def run_pipeline(
    conn: sqlite3.Connection,
    settings: Settings,
    mode: str = "pilot",
    limit: int | None = None,
    execute: bool = False,
) -> dict[str, Any]:
    """流水线总控：默认只生成离线批处理清单（execute=False，零费用）；显式 execute=True 才触发 GCP 调用。"""
    statutes = select_target_statutes(conn, mode=mode, limit=limit)
    batch_dir = settings.project_root / "data" / "batches"

    ocr_pending = [
        st for st in statutes
        if st.get("content_format") == "scanned_pdf"
        and not is_stage_completed(conn, int(st["id"]), "ocr", st.get("raw_sha256") or "")
    ]
    translate_pending = [
        st for st in statutes
        if conn.execute("SELECT 1 FROM statute_chunks WHERE statute_id = ? LIMIT 1", (st["id"],)).fetchone()
        and not is_stage_completed(conn, int(st["id"]), "translate", st.get("raw_sha256") or "")
    ]

    summary_plan = prepare_gemini_batch_jsonl(
        conn, settings, statutes, batch_dir / f"{mode}_summarize_{settings.gemini_batch_model}.jsonl"
    )
    embed_plan = prepare_embedding_batch_jsonl(
        conn, settings, statutes, batch_dir / f"{mode}_embed_{settings.gemini_embedding_model}.jsonl"
    )

    plan = {
        "mode": mode,
        "execute": execute,
        "gcp_project_id": settings.gcp_project_id,
        "credentials_configured": settings.credentials_exists(),
        "target_statutes": len(statutes),
        "ocr_pending_scanned_pdfs": len(ocr_pending),
        "translate_pending_statutes": len(translate_pending),
        "summarize_batch": summary_plan,
        "embedding_batch": embed_plan,
    }

    if not execute:
        plan["notice"] = "当前为安全预演模式（execute=False），未发起任何计费 GCP API 调用。"
        return plan

    # 真实 GCP 执行入口（需已安装 .[gcp] 可选依赖并配置 DOCAI_PROCESSOR_ID / GCS_BATCH_BUCKET）
    if not settings.credentials_exists():
        raise RuntimeError(
            "未找到 GCP 工作凭据文件，请检查 GOOGLE_APPLICATION_CREDENTIALS 环境变量路径"
        )
    _execute_gcp_stages(conn, settings, ocr_pending, translate_pending, summary_plan, embed_plan)
    return plan


def _call_with_429_retry(fn: Any, *args: Any, max_retries: int = 5, **kwargs: Any) -> Any:
    """遇到 429 / ResourceExhausted 限流时指数退避重试。"""
    import time

    delay = 5.0
    for attempt in range(max_retries + 1):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            msg = str(exc).lower()
            is_429 = "429" in msg or "resource_exhausted" in msg or "quota" in msg
            if not is_429 or attempt >= max_retries:
                raise
            time.sleep(delay)
            delay = min(delay * 2.0, 60.0)


def _execute_gcp_stages(
    conn: sqlite3.Connection,
    settings: Settings,
    ocr_pending: list[dict[str, Any]],
    translate_pending: list[dict[str, Any]],
    summary_plan: dict[str, Any],
    embed_plan: dict[str, Any],
) -> None:
    """实际调用 GCP 服务（受 $30 硬熔断保护、严格串行提交与 429 退避重试）。"""
    try:
        from google.cloud import documentai_v1 as documentai
        from google import genai
    except ImportError as exc:
        raise RuntimeError(
            "缺少 GCP 运行依赖，请先在 .venv 中执行: uv pip install -e '.[gcp]'"
        ) from exc

    # 1. Document AI OCR（仅扫描 PDF，先过 $30 硬熔断）
    if ocr_pending:
        if not settings.docai_processor_id:
            raise RuntimeError("请先在 .env 中配置 DOCAI_PROCESSOR_ID")
        est_pages = sum(int(st.get("page_count") or 10) for st in ocr_pending)
        ensure_within_budget(conn, est_pages * PRICE_DOCAI_OCR_PER_PAGE)
        docai_client = documentai.DocumentProcessorServiceClient()
        processor_name = docai_client.processor_path(
            settings.gcp_project_id, settings.docai_location, settings.docai_processor_id
        )
        for st in ocr_pending:
            sid = int(st["id"])
            cp = conn.execute(
                "SELECT output_ref, input_sha256 FROM pipeline_checkpoints WHERE statute_id = ? AND stage = 'ocr'",
                (sid,),
            ).fetchone()
            if not cp or not cp["output_ref"]:
                continue
            pdf_path = Path(cp["output_ref"])
            if not pdf_path.is_file():
                continue
            pages = int(st.get("page_count") or 1)
            ensure_within_budget(conn, pages * PRICE_DOCAI_OCR_PER_PAGE)
            raw_doc = documentai.RawDocument(content=pdf_path.read_bytes(), mime_type="application/pdf")
            result = _call_with_429_retry(
                docai_client.process_document,
                request=documentai.ProcessRequest(name=processor_name, raw_document=raw_doc),
            )
            ocr_text = result.document.text or ""
            actual_pages = len(result.document.pages) or pages
            chunks = chunk_text(ocr_text, "ocr_pdf")
            replace_statute_chunks(conn, sid, chunks)
            set_checkpoint(conn, sid, "ocr", "completed", cp["input_sha256"], output_ref=f"ocr_chunks:{len(chunks)}")
            record_cost(
                conn,
                stage="docai_ocr",
                model_or_service="documentai",
                units=actual_pages,
                unit_type="pages",
                unit_price_usd=PRICE_DOCAI_OCR_PER_PAGE,
                statute_id=sid,
            )
            conn.commit()

    # 2. 中文翻译由 Gemini 3.8 Batch 一并产出
    _ = translate_pending

    # 3. Gemini 3.8 Batch（摘要/翻译/修订关系）& gemini-embedding-001 向量化
    if (summary_plan["requests"] > 0 or embed_plan["requests"] > 0) and not settings.gcs_batch_bucket:
        raise RuntimeError("请先在 .env 中配置 GCS_BATCH_BUCKET 以提交 Batch 作业")

    import time
    from google.cloud import storage

    storage_client = storage.Client(project=settings.gcp_project_id)
    bucket = storage_client.bucket(settings.gcs_batch_bucket)
    genai_batch_client = genai.Client(
        vertexai=True,
        project=settings.gcp_project_id,
        location="global",
    )
    genai_client = genai.Client(
        vertexai=True,
        project=settings.gcp_project_id,
        location=settings.gcp_location,
    )

    if summary_plan["requests"] > 0:
        local_in = Path(summary_plan["jsonl_path"])
        in_chars = local_in.stat().st_size
        est_in_tok = in_chars / 4.0
        est_out_tok = summary_plan["requests"] * 1200.0
        est_cost = (
            (est_in_tok / 1_000_000.0) * PRICE_GEMINI_38_BATCH_INPUT_PER_1M
            + (est_out_tok / 1_000_000.0) * PRICE_GEMINI_38_BATCH_OUTPUT_PER_1M
        )
        ensure_within_budget(conn, est_cost)

        ts = int(time.time())
        in_blob_name = f"batches/in/{ts}_{local_in.name}"
        out_prefix = f"batches/out/{ts}_summarize/"
        bucket.blob(in_blob_name).upload_from_filename(str(local_in))

        job = _call_with_429_retry(
            genai_batch_client.batches.create,
            model=settings.gemini_batch_model,
            src=f"gs://{settings.gcs_batch_bucket}/{in_blob_name}",
            config={"dest": f"gs://{settings.gcs_batch_bucket}/{out_prefix}"},
        )
        summary_plan["batch_job_name"] = job.name
        while True:
            cur = _call_with_429_retry(genai_batch_client.batches.get, name=job.name)
            state_name = cur.state.name if hasattr(cur.state, "name") else str(cur.state)
            if state_name in ("JOB_STATE_SUCCEEDED", "SUCCEEDED"):
                break
            if state_name in ("JOB_STATE_FAILED", "JOB_STATE_CANCELLED", "FAILED", "CANCELLED"):
                raise RuntimeError(f"Gemini Batch 作业失败: {state_name} ({cur.error})")
            time.sleep(10)

        out_dir = local_in.parent / f"out_{ts}_summarize"
        out_dir.mkdir(parents=True, exist_ok=True)
        for blob in storage_client.list_blobs(settings.gcs_batch_bucket, prefix=out_prefix):
            if blob.name.endswith(".jsonl"):
                local_out = out_dir / Path(blob.name).name
                blob.download_to_filename(str(local_out))
                ingest_gemini_batch_results(
                    conn, local_out, model=settings.gemini_batch_model, job_ref=job.name
                )

    if embed_plan["requests"] > 0:
        embed_in = Path(embed_plan["jsonl_path"])
        with embed_in.open("r", encoding="utf-8") as efh:
            pending_items = [json.loads(line) for line in efh if line.strip()]
        total_chars = sum(len(it["request"]["content"]["parts"][0]["text"]) for it in pending_items)
        est_tok = total_chars / 4.0
        ensure_within_budget(conn, (est_tok / 1_000_000.0) * PRICE_EMBEDDING_001_BATCH_PER_1M)

        out_jsonl = embed_in.with_name(f"out_{embed_in.name}")
        total_actual_tok = 0
        with out_jsonl.open("w", encoding="utf-8") as out_fh:
            for idx in range(0, len(pending_items), 50):
                batch_slice = pending_items[idx : idx + 50]
                texts = [item["request"]["content"]["parts"][0]["text"] for item in batch_slice]
                resp = _call_with_429_retry(
                    genai_client.models.embed_content,
                    model=settings.gemini_embedding_model,
                    contents=texts,
                )
                for item, emb in zip(batch_slice, resp.embeddings):
                    stats_meta = getattr(emb, "statistics", None)
                    if stats_meta and getattr(stats_meta, "token_count", None):
                        total_actual_tok += int(stats_meta.token_count)
                    else:
                        total_actual_tok += max(1, len(item["request"]["content"]["parts"][0]["text"]) // 4)
                    out_fh.write(
                        json.dumps(
                            {
                                "custom_id": item["custom_id"],
                                "response": {"embedding": {"values": list(emb.values)}},
                            }
                        )
                        + "\n"
                    )
        ingest_embedding_batch_results(conn, out_jsonl, model=settings.gemini_embedding_model)
        record_cost(
            conn,
            stage="embedding_batch",
            model_or_service=settings.gemini_embedding_model,
            units=total_actual_tok,
            unit_type="embedding_tokens",
            unit_price_usd=PRICE_EMBEDDING_001_BATCH_PER_1M,
            job_ref=out_jsonl.name,
        )
