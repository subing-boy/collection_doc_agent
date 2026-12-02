# 目标

将当前工程中的 RAG 核心子系统抽离构建为一个高内聚、零多余业务依赖的独立开源级 Python 引擎仓库（`subing-boy/rag`），并在当前文档管家项目中作为基础依赖进行无缝接入：
1. **构建独立的 RAG 引擎仓库（`/home/zhanghq27/funny/rag`）**：
   - 封装多格式结构化解析器（`parsers/`: DOCX, PPTX, Excel, MSG, Markdown, TXT）及 Word 转 Markdown 能力；
   - 封装存储持久化与嵌入式向量检索（`storage/`: SQLite 切片落盘、穿透筛查 `deep_grep`、章节连续扩展、内存向量索引与多概念交集加权 `Intersection Bonus`）；
   - 封装 128 维纯 Python 特征向量引擎（`llm/embeddings.py`）及大模型网关；
   - 设立统一的高层公共 API 门面类 `LightRagEngine`（支持 `parse_document`、`index_chunks`、`ask`、`compute_similarity`、`delete_document_chunks` 等）；
   - 提供标准的 `pyproject.toml`、`requirements.txt`、详尽专业的 `README.md`、`.gitignore`，以及全套独立的单元测试套件 `tests/test_rag.py`；
2. **在当前工程（`collection_doc_agent`）中无缝依赖与对接**：
   - 将应用编排层（`agent_core.py`、`main.py`）平滑对接至该 RAG 引擎，保持业务特性（快慢双车道、智能分类、16:9 PPT/Word 方案生成、10MB 自动轮转维测日志）完整无损；
   - 确保当前文档管家全套 17 项端到端自检测试全部 100% 通过；
3. **安全脱敏与合规红线**：
   - 严格遵守 `GEMINI.md`，两项目全量采用中立通用虚拟用例，杜绝任何私有业务代号泄露；
4. **Git 交付**：
   - 经用户审核确认后，将独立 RAG 项目提交并推送到 GitHub 远端仓库 `git@github.com:subing-boy/rag.git`。

# 范围

## 目录结构

### 新建/修改 (在 /home/zhanghq27/funny/rag)
- `pyproject.toml` & `setup.py`: 标准 Python 包元数据定义
- `requirements.txt`: 纯 Python 依赖清单
- `README.md`: 独立 RAG 引擎的架构设计、API 使用与快速开始文档
- `.gitignore`: 忽略 Python 缓存与临时文件
- `light_rag/`: 核心包源码（包含 `engine.py`, `parsers/`, `storage/`, `llm/`）
- `tests/test_rag.py`: 独立 RAG 引擎的全链路单元测试用例

### 修改 (在 /home/zhanghq27/funny/collection_doc_agent)
- `core/agent_core.py`: 依赖注入并对接 `LightRagEngine`
- `tests/test_skeleton.py`: 回归验证 17 项端到端自测用例

### 明确不建
- 不在底层 RAG 库中引入终端 CLI、PPT 生成器等上层业务代码，保持 RAG 库职责极度纯粹。

# 非目标

- 不改变现有管家系统的命令行调用方式、数据库落盘格式与问答出处效果。

# 验收示例

- 独立 RAG 仓库具备完整的 Python 包体系，其自身的单元测试用例在沙箱中 100% 跑通。
- 当前文档管家项目全套 17 项端到端测试 100% 通过，功能零破坏。
- 新的 RAG 仓库代码经审核确认后成功提交并推送到 GitHub `subing-boy/rag`。
