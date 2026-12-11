# 坦桑尼亚全量双语离线法律法规知识库 (`tanzania-law-kb`)

开源、纯离线、零 API Key 开箱即用的坦桑尼亚法律法规检索与合规分析知识库，提供 CLI 工具与标准 JSON-RPC 2.0 `stdio` MCP Server。

> **法律免责声明与数据来源**：本仓库及配套数据集所收录之坦桑尼亚官方法规原始文本版权归属坦桑尼亚联合共和国官方发布机构（OSG e-Library、OAGMIS、TRA、Mining Commission、NEMC、TISEZA、坦桑尼亚议会等）；来自 **TanzLII / Laws.Africa** 的整合法规文本与元数据依据 **CC BY 4.0**（[https://creativecommons.org/licenses/by/4.0/](https://creativecommons.org/licenses/by/4.0/)）授权署名。完整上游来源清单与署名声明见 [`SOURCES.md`](SOURCES.md) 与 [`NOTICE`](NOTICE)。项目内置的中文精译、合规摘要与检索结果仅供研究与合规参考，**不构成正式法律意见**；重要商业或法律决策前请务必核对坦桑尼亚最新官方政府公报（Government Gazette）或咨询执业律师。

---

## 一、全量离线库规模与核心特性

1. **全量官方主法与附属条例**：
   - **10,140** 条官方立法目录、**5,178** 部已提取正文法规（涵盖 **557** 部官方主法 + **4,621** 份官方附属 Government Notices 条例）、**40,794** 个结构化文本分块。
   - **557** 部主法（**16,018** 个分块）已完成术语约束简体中文精译（其中 150 部 T1 核心业务法已完成两轮独立质检校对，`passed` / `revised` 标记落盘），**557** 部主法（100% 译文覆盖主法）配备中文合规摘要，并已提取 **4,852** 条 T1 核心业务法结构化合规红线数字台账（覆盖 150 部 T1 核心法中含可量化门槛的 139 部法规，每条均附条号与原文溯源）。
2. **100% 纯离线双语混合检索（零网络、零 API Key、零费用）**：
   - **向量语义检索**：全库 **40,794** 个分块统一使用开源 **`BAAI/bge-m3`**（1,024 维 L2 归一化，float16 存储），查询侧通过本地量化 ONNX 编码器配合进程级单位矩阵缓存实现毫秒级检索；未安装 `local-embed` 或无模型文件时自动平滑降级为 FTS5 检索。
   - **中文 & 英文全文索引**：英文/斯瓦希里语 `chunks_fts`（`unicode61`）+ 中文正文 `chunks_zh_fts`（`trigram`）+ 中文摘要 `summaries_fts`（`trigram`）+ 中英法律术语映射与 1–2 字短中文词精确补充。
   - **精确编号直达**：支持 `Chapter XXX`、`Act No. X of YYYY`、`GN No. X of YYYY` 精确查法与条款直达。
3. **完整阅读与合规辅助**：
   - `section` 按条号直达完整条款（绝不 280 字截断，支持 `15A` 类带字母条号与 `PART` 边界），同步返回英文原文 + 中文精译 + 质检标记；
   - `context` 按 `chunk_id` 拉取前后文连续分块；`statute` 查看法规概览；`amendments` 核查双向修订链；`redlines` 查询结构化合规红线数字台账（支持按领域/指标/法规溯源查询）。
4. **代码与大体积数据集分离**：
   - Git 仓库仅包含轻量代码、术语表与单测；`tanzania_law.db`（约 920 MB，含全部原文、译文、摘要、4,852 条红线台账、FTS5 索引与 40,794 条 `BAAI/bge-m3` 向量）通过 GitHub Release（提供 `.db.gz` 压缩包与 `SHA256SUMS.txt`）独立分发。

---

## 二、零 API Key 开箱即用冷启动指南

### 第 1 步：克隆代码并安装离线检索环境

```sh
git clone https://github.com/KJOSONG/Tanzania-law-kb.git
cd Tanzania-law-kb
python3 -m venv .venv
source .venv/bin/activate

# 仅需 FTS5 + 精确编号检索（零额外推理依赖）：
pip install -e .

# 推荐：启用纯离线本地 ONNX BGE-M3 语义检索：
pip install -e ".[local-embed]"
```

### 第 2 步：拉取预构建离线数据库（并校验 SHA-256）

从项目的 [GitHub Releases](https://github.com/KJOSONG/Tanzania-law-kb/releases) 下载 `tanzania_law.db.gz`（支持内置命令一键流式下载、SHA-256 校验与自动解压）：

```sh
tzlaw download-db --url "https://github.com/KJOSONG/Tanzania-law-kb/releases/download/v1.0.0/tanzania_law.db.gz" --sha256 "6e5c927df63ab51552e7715c0ca17d16291188f1930dd4383ddbf7123d11c876"
tzlaw status
```

### 第 3 步：可选缓存本地量化 ONNX `BAAI/bge-m3` 模型（断网可用）

```sh
python -c "
from huggingface_hub import hf_hub_download
for fn in ('model_quantized.onnx', 'tokenizer.json'):
    hf_hub_download(repo_id='gpahal/bge-m3-onnx-int8', filename=fn, local_dir='models/bge-m3-onnx')
"
```

缓存完成后即可 100% 断网运行：

```sh
# 中英文语义 + FTS5 混合检索
tzlaw search "特别采矿权与特许权使用费率" --limit 5
tzlaw search "mining licence" --chapter "Chapter 123" --doc-type principal --full

# 完整条款直达、上下文与修订链
tzlaw section "Chapter 123" 87
tzlaw context 430 --window 2
tzlaw statute "Chapter 123"
tzlaw amendments "Chapter 323"
tzlaw redlines --domain mining

# 全量离线测试
pytest -q
```

---

## 三、stdio MCP Server 接入

在支持 MCP 的客户端配置中加入：

```json
{
  "mcpServers": {
    "tanzania-law-kb": {
      "command": "<repo-root>/.venv/bin/python",
      "args": ["-m", "tanzania_law_kb.mcp_server"]
    }
  }
}
```

提供只读工具：`search_law`、`get_section`、`get_chunk_context`、`get_statute_overview`、`list_amendments`、`get_compliance_redlines`、`kb_status`。

---

## 四、开源协议与数据署名

- **项目代码与原创译注**：采用 [Apache-2.0](LICENSE) 协议开源，署名与免责条款见 [`NOTICE`](NOTICE)。
- **TanzLII / Laws.Africa 整合法规与元数据**：依据 [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)（Creative Commons Attribution 4.0 International）授权署名，归属 [TanzLII](https://tanzlii.org/) 与 [Laws.Africa](https://laws.africa/)。
- **坦桑尼亚官方及国际机构数据来源**：原始英文/斯瓦希里语法规文本版权与使用条款归属对应官方发布机构，完整来源清单见 [`SOURCES.md`](SOURCES.md)。
