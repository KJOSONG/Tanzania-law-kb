# 坦桑尼亚全量双语离线法规知识库架构与数据构建说明

> 适用仓库：`tanzania-law-kb` · 开源协议：`Apache-2.0`（官方法规原始文本版权归属坦桑尼亚联合共和国官方发布机构）

## 一、核心架构原则

1. **100% 纯离线零费用检索与阅读**：
   - 本地 SQLite 单库（`data/tanzania_law.db`）集成：
     - `statutes` / `statute_chunks`：坦桑尼亚官方主法与附属条例（Government Notices）原文分块。
     - `chunks_fts`（`unicode61`）：英文/斯瓦希里语全文检索。
     - `chunks_zh_fts`（`trigram`）：中文精译正文毫秒级检索（配合 1–2 字短中文词精确补充）。
     - `summaries_fts`（`trigram`）：中文合规摘要与关键义务检索。
     - `embeddings`：全量分块统一采用开源 **`BAAI/bge-m3`**（1,024 维 L2 归一化，float16 存储）。
     - `compliance_redlines`：结构化法定合规红线数字台账（每条均带 `statute_id + section_no` 溯源）。
   - 查询侧使用本地量化 ONNX **`BAAI/bge-m3`** 编码器（`onnxruntime` + `tokenizers`）配合进程级归一化矩阵内存缓存，断网或无任何云端凭据时均可开箱即用；未安装 `local-embed` 可选依赖或无本地模型时自动平滑降级为 FTS5 + 中英法律术语映射。
2. **代码与大体积数据集分离发布**：
   - Git 仓库仅包含纯 Python 代码、术语词表与测试（约 300 KB）。
   - 预构建的 `tanzania_law.db`（附 `SHA-256` 校验值）通过 GitHub Release / Hugging Face 数据集分发，配合 `tzlaw download-db` 一键拉取校验。

---

## 二、数据构建与分层双语精译流程

1. **官方多源抓取与文本分流**：
   - 覆盖 TanzLII、OSG e-Library（总检察长办公室电子图书馆）、OAGMIS（司法部与总检察长信息系统）、TRA（税务局）、NEMC（环境管理委员会）与议会官网等官方源。
   - 分流优先级：AKN 结构化 HTML → 可直接提取文本层的 PDF（零费用） → 纯扫描/混合缺字 PDF（按需使用 Document AI OCR）。
2. **分层双语精译（术语表约束）**：
   - 内置坦桑尼亚成文法中-英-斯定本术语词表（`src/tanzania_law_kb/data/glossary_tz_law.json`），动态注入翻译与质检提示词。
   - **T1 核心业务层**：覆盖矿业、劳动与职业安全、税务与海关、环评、土地、投资、公司与移民等核心主法及高频 GN 条例，采用「第 1 轮术语约束精译 + 第 2 轮独立质检校对（`passed` / `revised`）」双轮流水线。
   - **T2 通用主法层**：采用第 1 轮术语约束精译（`round1_single`），实现主法层中文可读可搜，并支持按需增量升级为双轮质检。
3. **全库向量化（`BAAI/bge-m3`）**：
   - 将每个分块的法规标题、条号、中文精译与英文/斯瓦希里语原文融合编码为 1,024 维单位向量，以 float16 格式落盘至 `embeddings` 表，兼顾中英跨语种语义召回与本地内存/磁盘效率。
4. **幂等断点与成本风控**：
   - 所有批量构建阶段均基于 `pipeline_checkpoints(statute_id, stage, input_sha256)` 幂等断点续跑，并由 `api_cost_ledger` 与硬熔断上限保护。
