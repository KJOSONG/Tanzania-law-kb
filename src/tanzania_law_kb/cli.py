"""命令行统一入口：tzlaw。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from tanzania_law_kb.bilingual_pipeline import run_bilingual_pipeline
from tanzania_law_kb.catalog import sync_catalog_to_db
from tanzania_law_kb.config import Settings
from tanzania_law_kb.db import (
    get_connection,
    get_db_stats,
    init_db,
    rebuild_chunks_zh_fts,
    rebuild_summaries_fts,
    sha256_bytes,
)
from tanzania_law_kb.estimator import estimate_pipeline_cost
from tanzania_law_kb.gcp_pipeline import run_pipeline, select_target_statutes
from tanzania_law_kb.reader import (
    get_chunk_context,
    get_section,
    get_statute_overview,
    list_amendments,
    query_redlines,
)
from tanzania_law_kb.scraper import fetch_statute
from tanzania_law_kb.search import (
    SearchFilter,
    embed_query,
    search_exact,
    search_fts,
    search_hybrid,
    search_vector,
)
from tanzania_law_kb.update_checker import check_official_updates


def _print_json(data: object) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tzlaw",
        description="坦桑尼亚全量双语离线法规知识库 CLI（仅作法规检索参考，不构成正式法律意见）",
    )
    parser.add_argument("--db", type=Path, default=None, help="指定 SQLite 数据库路径")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init-db", help="初始化 SQLite 数据库与 FTS5 索引")
    sub.add_parser("rebuild-summaries-fts", help="重建中文合规摘要 FTS5 索引")
    sub.add_parser("rebuild-zh-fts", help="重建中文正文 trigram FTS5 索引")

    p_dl = sub.add_parser("download-db", help="下载并校验离线法规 SQLite 数据库发布包")
    p_dl.add_argument("--url", required=True, help="Release/Hugging Face 数据集直链")
    p_dl.add_argument("--sha256", default=None, help="预期 SHA-256 校验值")

    p_sync = sub.add_parser("sync-catalog", help="同步本地目录与 TanzLII 官方全量法规目录")
    p_sync.add_argument("--source", choices=["all", "skill", "tanzlii"], default="all")
    p_sync.add_argument("--max-pages", type=int, default=15)

    p_fetch = sub.add_parser("fetch", help="免费抓取 TanzLII/PDF 并分流文本与扫描件")
    p_fetch.add_argument("--mode", choices=["pilot", "all"], default="pilot")
    p_fetch.add_argument("--limit", type=int, default=10)

    p_pipe = sub.add_parser("pipeline", help="运行 GCP 批处理流水线（默认安全预演）")
    p_pipe.add_argument("--mode", choices=["pilot", "all"], default="pilot")
    p_pipe.add_argument("--limit", type=int, default=None)
    p_pipe.add_argument("--execute", action="store_true", help="显式确认发起计费 GCP API 调用")

    p_est = sub.add_parser("estimate", help="预估体量与 GCP 成本（--dry-run 零费用）")
    p_est.add_argument("--dry-run", action="store_true", default=True)
    p_est.add_argument("--scope", choices=["pilot", "principal", "all"], default="principal")
    p_est.add_argument("--probe-sample", type=int, default=0)

    p_search = sub.add_parser("search", help="100%% 离线/混合检索坦桑尼亚法规")
    p_search.add_argument("query", help="查询关键词或 Chapter/Act/GN 编号")
    p_search.add_argument(
        "--mode",
        choices=["hybrid", "fts", "exact", "semantic"],
        default="hybrid",
    )
    p_search.add_argument("--limit", type=int, default=10)
    p_search.add_argument("--chapter", default=None, help="按 Chapter/slug/Act/GN 编号过滤")
    p_search.add_argument("--category", default=None, help="按领域/分类过滤")
    p_search.add_argument("--year", type=int, default=None, help="按年份过滤")
    p_search.add_argument(
        "--doc-type",
        choices=["all", "principal", "subsidiary"],
        default="all",
        help="过滤主法(principal)或附属条例(subsidiary)",
    )
    p_search.add_argument("--pilot-only", action="store_true", help="仅检索核心试点法规")
    p_search.add_argument("--full", action="store_true", help="返回完整分块/摘要文本（不截断）")
    p_search.add_argument(
        "--no-semantic",
        action="store_true",
        help="禁用本地 ONNX BGE-M3 语义检索，仅使用 FTS5/精确检索",
    )
    p_search.add_argument(
        "--online-embed",
        "--semantic",
        dest="online_embed",
        action="store_true",
        help="兼容保留参数（默认已使用纯离线本地 ONNX BGE-M3 语义检索）",
    )

    p_sec = sub.add_parser("section", help="按法规编号/slug 与条号直达完整条款原文")
    p_sec.add_argument("statute_ref", help="法规 ID、slug、Chapter/Act/GN 编号或标题")
    p_sec.add_argument("section_no", help="条号（如 15、15(1)、Part IX）")

    p_ctx = sub.add_parser("context", help="按 chunk_id 拉取前后文相邻分块完整文本")
    p_ctx.add_argument("chunk_id", type=int, help="分块 ID")
    p_ctx.add_argument("--window", type=int, default=2, help="前后扩展分块数（默认 2）")

    p_st = sub.add_parser("statute", help="查看法规概览、中文合规摘要与条号清单")
    p_st.add_argument("statute_ref", help="法规 ID、slug、Chapter/Act/GN 编号或标题")

    p_am = sub.add_parser("amendments", help="查询法规修订链与同主法配套 GN 条例")
    p_am.add_argument("statute_ref", help="法规 ID、slug、Chapter/Act/GN 编号或标题")

    p_red = sub.add_parser("redlines", help="查询 T1 核心法结构化合规红线数字台账")
    p_red.add_argument("query", nargs="?", default=None, help="关键词（可选）")
    p_red.add_argument("--domain", default=None, help="领域过滤（mining/tax/labor/environment/...）")
    p_red.add_argument("--metric-type", default=None, help="指标类型过滤（tax_rate/penalty_fine/...）")
    p_red.add_argument("--statute", default=None, help="按法规编号或标题过滤")
    p_red.add_argument("--limit", type=int, default=30)

    p_bi = sub.add_parser("bilingual", help="两轮双语精译与独立质检校对 Batch（默认 --dry-run）")
    p_bi.add_argument(
        "--statutes",
        required=True,
        help="逗号分隔的目标法规编号/slug（如 'GN No. 563 of 2025,Chapter 436,Chapter 123'）",
    )
    p_bi.add_argument("--execute", action="store_true", help="显式确认提交 Vertex AI Batch 作业")
    p_bi.add_argument("--max-cost-usd", type=float, default=2.00, help="单次运行费用熔断上限（默认 $2.00）")

    p_chk = sub.add_parser("check-updates", help="纯手动只读巡检官方源（OSG/TRA/议会）增量与修订")
    p_chk.add_argument("--osg-pages", type=int, default=3, help="扫描 OSG 最新馆藏页数（每页 50 条）")
    p_chk.add_argument("--no-parliament", action="store_true", help="跳过议会官网列表")
    p_chk.add_argument("--format", choices=["json", "summary"], default="json", help="输出格式")

    sub.add_parser("status", help="查看本地知识库与断点统计")
    sub.add_parser("mcp", help="启动本地标准 stdio MCP Server")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = Settings.from_env(db_path=args.db)

    if args.command == "init-db":
        init_db(settings.db_path)
        _print_json({"status": "ok", "db_path": str(settings.db_path)})
        return 0

    if args.command == "mcp":
        from tanzania_law_kb.mcp_server import run_stdio_server

        return run_stdio_server(db_path=settings.db_path)

    if args.command == "download-db":
        import gzip
        import hashlib
        import shutil
        import httpx

        settings.db_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_dl = settings.db_path.with_suffix(".db.downloading")
        h = hashlib.sha256()
        is_gz = args.url.lower().split("?", 1)[0].endswith(".gz")
        with httpx.stream("GET", args.url, follow_redirects=True, timeout=120.0) as resp:
            resp.raise_for_status()
            with tmp_dl.open("wb") as fh:
                for chunk in resp.iter_bytes(chunk_size=1024 * 1024):
                    h.update(chunk)
                    fh.write(chunk)
        actual_sha = h.hexdigest()
        if args.sha256 and actual_sha.lower() != args.sha256.strip().lower():
            tmp_dl.unlink(missing_ok=True)
            raise RuntimeError(f"SHA-256 校验失败: expected={args.sha256}, actual={actual_sha}")

        with tmp_dl.open("rb") as magic_fh:
            magic = magic_fh.read(2)
        if is_gz or magic == b"\x1f\x8b":
            tmp_extract = settings.db_path.with_suffix(".db.extracting")
            try:
                with gzip.open(tmp_dl, "rb") as gz_in, tmp_extract.open("wb") as out_fh:
                    shutil.copyfileobj(gz_in, out_fh, length=1024 * 1024)
            finally:
                tmp_dl.unlink(missing_ok=True)
            tmp_extract.replace(settings.db_path)
        else:
            tmp_dl.replace(settings.db_path)

        with get_connection(settings.db_path) as chk_conn:
            integrity = chk_conn.execute("PRAGMA integrity_check").fetchone()[0]
        _print_json({"status": "ok", "db_path": str(settings.db_path), "sha256": actual_sha, "integrity_check": integrity})
        return 0

    if not settings.db_path.is_file():
        init_db(settings.db_path)

    with get_connection(settings.db_path) as conn:
        if args.command == "rebuild-summaries-fts":
            init_db(settings.db_path)
            cnt = rebuild_summaries_fts(conn)
            conn.commit()
            _print_json({"status": "ok", "synced_summaries": cnt})
        elif args.command == "rebuild-zh-fts":
            init_db(settings.db_path)
            cnt = rebuild_chunks_zh_fts(conn)
            conn.commit()
            _print_json({"status": "ok", "synced_zh_chunks": cnt})
        elif args.command == "sync-catalog":
            res = sync_catalog_to_db(
                conn,
                settings.skill_kb_path,
                source=args.source,
                max_pages=args.max_pages,
            )
            _print_json(res)
        elif args.command == "fetch":
            targets = select_target_statutes(conn, mode=args.mode, limit=args.limit)
            results = [fetch_statute(conn, st, settings.cache_dir) for st in targets]
            _print_json({"fetched": len(results), "results": results})
        elif args.command == "pipeline":
            res = run_pipeline(
                conn, settings, mode=args.mode, limit=args.limit, execute=args.execute
            )
            _print_json(res)
        elif args.command == "estimate":
            res = estimate_pipeline_cost(
                conn, scope=args.scope, probe_sample=args.probe_sample
            )
            _print_json(res)
        elif args.command == "search":
            flt = SearchFilter(
                chapter_no=args.chapter,
                category=args.category,
                year=args.year,
                doc_type=args.doc_type,
                pilot_only=args.pilot_only,
                full=args.full,
            )
            q_vec = None
            fallback_reason = None
            if not args.no_semantic and args.mode in ("hybrid", "semantic"):
                q_vec, fallback_reason = embed_query(args.query, settings, conn=conn)

            if args.mode == "exact":
                hits = search_exact(conn, args.query, limit=args.limit, flt=flt)
            elif args.mode == "fts":
                hits = search_fts(conn, args.query, limit=args.limit, flt=flt)
            elif args.mode == "semantic":
                if q_vec is not None:
                    hits = search_vector(conn, q_vec, limit=args.limit, flt=flt)
                else:
                    hits = search_hybrid(conn, args.query, limit=args.limit, flt=flt)
            else:
                hits = search_hybrid(
                    conn, args.query, limit=args.limit, query_vector=q_vec, flt=flt
                )

            payload: dict[str, object] = {
                "query": args.query,
                "mode": args.mode,
                "local_semantic_used": q_vec is not None,
                "count": len(hits),
                "hits": hits,
                "disclaimer": "检索结果仅供法规研究与合规参考，不构成正式法律意见。",
            }
            if fallback_reason:
                payload["fallback_reason"] = fallback_reason
            _print_json(payload)
        elif args.command == "section":
            _print_json(get_section(conn, args.statute_ref, args.section_no))
        elif args.command == "context":
            _print_json(get_chunk_context(conn, args.chunk_id, window=args.window))
        elif args.command == "statute":
            _print_json(get_statute_overview(conn, args.statute_ref))
        elif args.command == "amendments":
            _print_json(list_amendments(conn, args.statute_ref))
        elif args.command == "redlines":
            _print_json(
                query_redlines(
                    conn,
                    query=args.query,
                    domain=args.domain,
                    metric_type=args.metric_type,
                    statute_ref=args.statute,
                    limit=args.limit,
                )
            )
        elif args.command == "bilingual":
            refs = [r.strip() for r in args.statutes.split(",") if r.strip()]
            res = run_bilingual_pipeline(
                conn,
                settings,
                statute_refs=refs,
                execute=args.execute,
                max_run_cost_usd=args.max_cost_usd,
            )
            _print_json(res)
        elif args.command == "check-updates":
            res = check_official_updates(
                conn,
                osg_pages=args.osg_pages,
                include_parliament=not args.no_parliament,
            )
            if args.format == "summary":
                print(
                    f"[{res['checked_at']}] 本地法规: {res['local_statutes_count']} | "
                    f"远端扫描: {res['remote_scanned_count']} | "
                    f"新增: {res['new_count']} | 疑似修订: {res['updated_count']}"
                )
                for src, st in res["source_status"].items():
                    print(f"  - {src}: {'OK' if st.get('ok') else 'ERR'} (scanned={st.get('scanned')})")
                for item in res["new_items"][:10]:
                    print(f"  [新增] {item.get('title_en')} ({item.get('gn_no') or item.get('chapter_no') or item.get('act_no') or item.get('source_origin')})")
                for item in res["updated_items"][:10]:
                    print(f"  [修订] {item.get('title_en')} (本地最新年份: {item.get('local_latest_year')})")
            else:
                _print_json(res)
        elif args.command == "status":
            stats = get_db_stats(conn)
            stats["gcp_project_id"] = settings.gcp_project_id
            stats["credentials_configured"] = settings.credentials_exists()
            _print_json(stats)

    return 0


if __name__ == "__main__":
    sys.exit(main())
