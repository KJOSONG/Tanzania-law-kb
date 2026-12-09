"""轻量本地标准 stdio MCP Server，为 Agent 提供坦桑尼亚法规只读检索与完整阅读工具。"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Callable, TextIO

from tanzania_law_kb import __version__
from tanzania_law_kb.config import Settings
from tanzania_law_kb.cost_ledger import get_cost_summary
from tanzania_law_kb.db import get_connection, get_db_stats, init_db
from tanzania_law_kb.reader import (
    get_chunk_context,
    get_section,
    get_statute_overview,
    list_amendments,
    query_redlines,
)
from tanzania_law_kb.search import (
    SearchFilter,
    embed_query,
    search_exact,
    search_fts,
    search_hybrid,
    search_vector,
)

MCP_PROTOCOL_VERSION = "2024-11-05"

TOOLS_SPEC: list[dict[str, Any]] = [
    {
        "name": "search_law",
        "description": "检索坦桑尼亚法律法规（支持中英文混合查询、Chapter/Act/GN 精确编号、过滤条件及完整片段）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "查询关键词或 Chapter/Act/GN 编号"},
                "mode": {
                    "type": "string",
                    "enum": ["hybrid", "fts", "exact", "semantic"],
                    "default": "hybrid",
                    "description": "检索模式，默认 hybrid",
                },
                "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 50},
                "chapter_no": {"type": "string", "description": "按 Chapter/slug/Act/GN 过滤"},
                "category": {"type": "string", "description": "按领域/分类过滤"},
                "year": {"type": "integer", "description": "按颁布年份过滤"},
                "doc_type": {
                    "type": "string",
                    "enum": ["all", "principal", "subsidiary"],
                    "default": "all",
                },
                "pilot_only": {"type": "boolean", "default": False},
                "full": {"type": "boolean", "default": False, "description": "是否返回完整文本不截断"},
                "use_local_semantic": {
                    "type": "boolean",
                    "default": True,
                    "description": "是否启用本地离线 ONNX BGE-M3 语义检索（默认开启；无本地模型时自动平滑降级为 FTS5）",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_section",
        "description": "按法规编号/slug 与条号直达完整条款原文（不截断；有中文精译时同时返回英文法定原文+中文精准对照+质检标记），附带出处与修订提示。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "statute_ref": {"type": "string", "description": "法规 ID、slug、Chapter/Act/GN 编号或英文标题"},
                "section_no": {"type": "string", "description": "条号（如 15、15(1)、Part IX）"},
                "max_chunks": {"type": "integer", "default": 4, "minimum": 1, "maximum": 12},
            },
            "required": ["statute_ref", "section_no"],
        },
    },
    {
        "name": "get_chunk_context",
        "description": "按 chunk_id 与窗口大小拉取相邻分块的完整连续文本（含中文精译与质检状态）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "chunk_id": {"type": "integer", "description": "目标分块 ID"},
                "window": {"type": "integer", "default": 2, "minimum": 0, "maximum": 10},
            },
            "required": ["chunk_id"],
        },
    },
    {
        "name": "get_statute_overview",
        "description": "获取法规元数据、中文合规摘要、关键义务、章节/条号清单与关联修订。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "statute_ref": {"type": "string", "description": "法规 ID、slug、Chapter/Act/GN 编号或英文标题"},
            },
            "required": ["statute_ref"],
        },
    },
    {
        "name": "list_amendments",
        "description": "查询指定法规的双向修订链、被修订记录及同主法配套 GN 附属条例。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "statute_ref": {"type": "string", "description": "法规 ID、slug、Chapter/Act/GN 编号或英文标题"},
            },
            "required": ["statute_ref"],
        },
    },
    {
        "name": "get_compliance_redlines",
        "description": "查询 T1 核心法规的结构化合规红线数字台账（含法定税率/费率、办理时限、罚金刑期、股权/本地成分比例，每条均带 statute_id + section_no 溯源）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "关键词（可选）"},
                "domain": {"type": "string", "description": "领域过滤（mining/tax/labor/environment/immigration/investment/land/corporate）"},
                "metric_type": {"type": "string", "description": "指标类型（tax_rate/royalty_rate/fee/deadline_days/penalty_fine/equity_ratio/local_content）"},
                "statute_ref": {"type": "string", "description": "法规 ID、slug 或 Chapter/GN 编号"},
                "limit": {"type": "integer", "default": 30, "minimum": 1, "maximum": 200},
            },
        },
    },
    {
        "name": "kb_status",
        "description": "查询坦桑尼亚法规离线知识库入库统计与费用台账摘要。",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
]


def _tool_search_law(conn: sqlite3.Connection, settings: Settings, args: dict[str, Any]) -> dict[str, Any]:
    query = str(args.get("query", "")).strip()
    if not query:
        raise ValueError("query 不能为空")
    mode = str(args.get("mode", "hybrid"))
    limit = max(1, min(50, int(args.get("limit", 10))))
    flt = SearchFilter(
        chapter_no=args.get("chapter_no"),
        category=args.get("category"),
        year=int(args["year"]) if args.get("year") is not None else None,
        doc_type=str(args.get("doc_type", "all")),
        pilot_only=bool(args.get("pilot_only", False)),
        full=bool(args.get("full", False)),
    )
    use_local_semantic = bool(args.get("use_local_semantic", True))
    q_vec = None
    fallback_reason = None
    if use_local_semantic and mode in ("hybrid", "semantic"):
        q_vec, fallback_reason = embed_query(query, settings, conn=conn)

    if mode == "exact":
        hits = search_exact(conn, query, limit=limit, flt=flt)
    elif mode == "fts":
        hits = search_fts(conn, query, limit=limit, flt=flt)
    elif mode == "semantic":
        hits = (
            search_vector(conn, q_vec, limit=limit, flt=flt)
            if q_vec is not None
            else search_hybrid(conn, query, limit=limit, flt=flt)
        )
    else:
        hits = search_hybrid(conn, query, limit=limit, query_vector=q_vec, flt=flt)

    result: dict[str, Any] = {
        "query": query,
        "mode": mode,
        "local_semantic_used": q_vec is not None,
        "count": len(hits),
        "hits": hits,
    }
    if fallback_reason:
        result["fallback_reason"] = fallback_reason
    return result


def dispatch_tool_call(
    conn: sqlite3.Connection,
    settings: Settings,
    name: str,
    arguments: dict[str, Any] | None,
) -> dict[str, Any]:
    """执行 MCP tools/call 并返回结构化字典。"""
    args = arguments or {}
    handlers: dict[str, Callable[[], dict[str, Any]]] = {
        "search_law": lambda: _tool_search_law(conn, settings, args),
        "get_section": lambda: get_section(
            conn,
            args["statute_ref"],
            str(args["section_no"]),
            max_chunks=max(1, min(12, int(args.get("max_chunks", 4)))),
        ),
        "get_chunk_context": lambda: get_chunk_context(
            conn,
            int(args["chunk_id"]),
            window=max(0, min(10, int(args.get("window", 2)))),
        ),
        "get_statute_overview": lambda: get_statute_overview(conn, args["statute_ref"]),
        "list_amendments": lambda: list_amendments(conn, args["statute_ref"]),
        "get_compliance_redlines": lambda: query_redlines(
            conn,
            query=args.get("query"),
            domain=args.get("domain"),
            metric_type=args.get("metric_type"),
            statute_ref=args.get("statute_ref"),
            limit=int(args.get("limit", 30)),
        ),
        "kb_status": lambda: {
            **get_db_stats(conn),
            "cost_ledger": get_cost_summary(conn),
            "credentials_configured": settings.credentials_exists(),
        },
    }
    if name not in handlers:
        raise ValueError(f"未知工具: {name}")
    return handlers[name]()


def handle_jsonrpc_message(
    msg: dict[str, Any],
    conn: sqlite3.Connection,
    settings: Settings,
) -> dict[str, Any] | None:
    """处理单条 JSON-RPC 2.0 消息；通知消息返回 None。"""
    req_id = msg.get("id")
    method = msg.get("method", "")
    params = msg.get("params") or {}

    if method == "notifications/initialized" or (req_id is None and method.startswith("notifications/")):
        return None

    def _ok(result: Any) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def _err(code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    if method == "initialize":
        return _ok(
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "tanzania-law-kb", "version": __version__},
            }
        )
    if method == "ping":
        return _ok({})
    if method == "tools/list":
        return _ok({"tools": TOOLS_SPEC})
    if method == "tools/call":
        tool_name = params.get("name", "")
        tool_args = params.get("arguments") or {}
        try:
            data = dispatch_tool_call(conn, settings, tool_name, tool_args)
            return _ok(
                {
                    "content": [
                        {"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}
                    ],
                    "isError": False,
                }
            )
        except Exception as exc:
            return _ok(
                {
                    "content": [{"type": "text", "text": f"工具执行失败: {exc}"}],
                    "isError": True,
                }
            )

    if req_id is None:
        return None
    return _err(-32601, f"不支持的方法: {method}")


def serve_stdio(
    stdin: TextIO,
    stdout: TextIO,
    conn: sqlite3.Connection,
    settings: Settings,
) -> None:
    """按行读取 JSON-RPC 2.0 请求并写入响应到 stdout。"""
    for raw_line in stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"JSON 解析错误: {exc}"},
            }
            stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            stdout.flush()
            continue

        resp = handle_jsonrpc_message(msg, conn, settings)
        if resp is not None:
            stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            stdout.flush()


def run_stdio_server(db_path: Path | None = None) -> int:
    """启动本地 stdio MCP Server 入口。"""
    settings = Settings.from_env(db_path=db_path)
    if not settings.db_path.is_file():
        init_db(settings.db_path)
    with get_connection(settings.db_path) as conn:
        serve_stdio(sys.stdin, sys.stdout, conn, settings)
    return 0


def main() -> int:
    return run_stdio_server()


if __name__ == "__main__":
    sys.exit(main())
