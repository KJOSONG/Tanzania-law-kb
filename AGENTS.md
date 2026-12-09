# AGENTS.md — 坦桑尼亚全量双语离线法规知识库

> 纯离线双语法规检索、stdio MCP 服务与可选批量处理流水线。使用说明见 [README.md](README.md)。

## 一、安全与合规红线

1. **凭据安全红线**：严禁读取、打印、复制或提交任何服务账号凭据文件（`*.json` / `.env`）到仓库、日志或对话中；如需运行云端增量批处理，仅通过环境变量 `GOOGLE_APPLICATION_CREDENTIALS` 引用路径。
2. **费用与批处理红线**：常规检索与 MCP 服务 **100% 离线零费用**。任何会触发计费的云端批处理（Document AI OCR、Gemini Batch）必须先过 `--dry-run` 预估并受 `api_cost_ledger` 硬熔断保护。
3. **模型约束**：离线语义检索使用本地 ONNX `BAAI/bge-m3`（1,024 维）；可选云端批处理仅使用 `gemini-3.8-flash`，不使用 Gemini 4 系列。
4. **环境隔离**：统一使用项目 `.venv`，严禁全局 `pip install`。

## 二、核心命令

```sh
source .venv/bin/activate
tzlaw init-db
tzlaw search "Mining Act" --mode hybrid
tzlaw section "Chapter 123" 15
tzlaw context 430 --window 2
tzlaw statute "Chapter 123"
tzlaw amendments "Chapter 323"
tzlaw redlines --domain mining
tzlaw mcp
pytest -q
```

## 三、架构约定

- `data/tanzania_law.db`：SQLite + FTS5（`chunks_fts` + `chunks_zh_fts` `trigram` + `summaries_fts`）+ `compliance_redlines` 单库落盘，所有流水线阶段均以 `statute_id + stage + input_sha256` 幂等断点续跑。
- 抓取分流优先级：TanzLII 干净 HTML / AKN 结构化文本 → 可直接提取文本层的 PDF → 扫描版 PDF（仅此类进入 Document AI OCR）。
- 纯离线检索：支持本地 ONNX `BAAI/bge-m3` 查询编码与进程级矩阵余弦缓存（无模型时平滑降级 FTS5）、中文正文 `trigram` FTS5、中英法律术语映射、`Chapter / Act No. / GN No.` 精确查法条、完整条款直达及 stdio MCP 服务。
