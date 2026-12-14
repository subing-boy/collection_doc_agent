# 目标

1. 新增文档目录与大纲速览原子工具 `read_document_toc`：
   - 解决用户或大模型进行宏观结构咨询、章节定位导航时无需遍历正文切片的低成本探查诉求；
   - 规范工具定义（JSON Schema）：在 `description` 中彻底剔除任何特定私有业务代号与敏感协议缩写，严格使用通用软件工程术语；
   - 强化边界约定：在 `description` 中明确标明【何时使用】（宏观框架咨询、章节定位导航）与【严禁使用】（严禁用于查询具体数值/实现细节、严禁未获 doc_id 时盲目调用、严禁凭大纲臆造结论）。
2. 工具结果大小严格限制与上下文窗口保护防线：
   - 在 `read_document_toc` 参数中支持 `limit` 数量约束（默认返回最多 50 个节点），避免超长文档目录一次性撑满上下文；当超出时返回 `truncated: true` 及分流筛选引导；
   - 在 `core/agent_core.py` 的 Agent Loop 工具执行层引入通用的 `MAX_TOOL_RESULT_CHARS` 上下文安全截断锁（默认限制单次工具结果输出不超过 4000 字符），超出时优雅截断并附加提示，从机制上杜绝撑爆 LLM 上下文窗口。
3. 在存储层与调度层实现轻量级坐标抓取与分发：
   - 在 `storage/metadata_db.py` 中新增 `get_document_toc(doc_id, keyword_filter, limit)`，以毫秒级性能从 `document_chunks` 表仅拉取 `page_or_slide` 与 `location_label` 结构流，不加载大正文与向量；
   - 在 `core/agent_core.py` 的 `AGENT_TOOLS` 中注册该工具，并在 `_execute_agent_tool` 中实现安全分发；
4. 测试保障：在 `tests/test_skeleton.py` 中补充针对大纲结构提取、关键词筛选、条目上限截断与上下文防爆截断锁的自动化自检测试，确保 100% 通过。

# 范围

## 目录结构

### 修改
- `storage/metadata_db.py`: 新增 `get_document_toc` 接口，支持按文档 ID、可选关键词及条数上限提取目录大纲流。
- `core/agent_core.py`: 在 `AGENT_TOOLS` 中注册 `read_document_toc` 工具 Schema，并在 `_execute_agent_tool` 中实现分发逻辑与通用工具输出长度安全截断防线。
- `tests/test_skeleton.py`: 新增大纲结构抽取、条目数量限制与通用工具上下文防爆截断测试用例。

### 明确不建
- 严禁在 `read_document_toc` 返回值中注入正文大段文本或向 `active_chunks` 注入污染切片，仅保留纯净坐标结构。
- 严禁在工具 description 中出现任何真实业务缩写或协议名称。

# 非目标

- 不改变现有 4 个 tools（`deep_keyword_grep`, `expand_adjacent_chunks`, `hybrid_search`, `list_knowledge_documents`）的既有核心功能。
- 不影响现有的基于 `tool_calls` 动态退出的 Agent Loop 核心调度状态机。

# 验收示例

- 调用 `agent.metadata_db.get_document_toc(doc_id=...)` 能够按序号递增返回章节层级列表 `[{"seq": 1, "title": "..."}, ...]`。
- 传入 `keyword_filter` 时能精准过滤匹配包含指定字样的章节大纲节点。
- 传入 `limit` 参数能有效限制返回的大纲节点数量，超出部分给出截断标识。
- 当工具返回的 JSON 文本超过安全上限时，触发通用的工具输出安全截断机制，保护大模型上下文窗口。
- 全套端到端自检测试套件 100% 通过，沙箱自动清理无残留。
