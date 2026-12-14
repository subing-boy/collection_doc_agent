"""
==============================================================================
模块名称: core/agent_core.py
功能描述: 个人文档管家 Agent 核心调度中枢 (AgentCore)
          串联并统领以下完整工作流：
          1. 文档上传分类流: 文件类型分发 ➔ 逐页/逐节切片 ➔ 语义分类 ➔ 物理归档 ➔ 向量索引落库
          2. 知识溯源问答流: 问题向量化 ➔ Top-K 相似度检索 ➔ 构造严格出处 Prompt ➔ LLM 生成 ➔ 溯源校验
          3. 记忆与重试联动: 会话轮次跟踪与记忆降维插槽 + 未命中拦截重试插槽
          4. 逆向生成综合流: 聚合多文档知识资产 ➔ LLM 生成结构化大纲 ➔ 导出 Word/PPTX
可移植性: 采用高内聚、低耦合的依赖注入设计，所有子模块可自由替换。
==============================================================================
"""

import json
import re
import time
import hashlib
from pathlib import Path
from typing import List, Dict, Any, Optional, Union, Tuple

import config
from llm import get_llm_provider, get_embedding_provider
from llm.base_provider import BaseLLMProvider
from llm.embeddings import BaseEmbeddingProvider
from storage.metadata_db import MetadataDB
from storage.vector_store import BaseVectorStore, EmbeddedVectorStore
from parsers import get_parser_for_file
from core.classifier import DocumentClassifier
from core.memory_manager import MemoryManager
from core.query_optimizer import QueryOptimizer
from core.intent_router import IntentRouter
from core.trace_logger import HarnessTraceLogger, HarnessTraceContext
from generators.doc_generator import DocGenerator
from generators.ppt_generator import PPTGenerator


# ==============================================================================
# Agent 深度筛查与上下文拓展标准化 Tools (OpenAI / DeepSeek 标准 JSON Schema)
# ==============================================================================
AGENT_TOOLS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "deep_keyword_grep",
            "description": "当常规语义检索未命中特定专有名词、技术缩写或代码标识时，在全库切片中精准穿透检索该关键词。",
            "parameters": {
                "type": "object",
                "properties": {
                    "term": {
                        "type": "string",
                        "description": "要精准搜索的专有名词、英文缩写或核心术语，如 'vad', 'l2cap', 'mtu'"
                    },
                    "doc_id": {
                        "type": "string",
                        "description": "可选，限定搜索某一篇特定文档"
                    }
                },
                "required": ["term"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "expand_adjacent_chunks",
            "description": "基于已命中的切片坐标，拉取其相邻的前后文切片，以获取完整的跨章节或段落连续上下文。",
            "parameters": {
                "type": "object",
                "properties": {
                    "doc_id": {
                        "type": "string",
                        "description": "目标文档的唯一标识 doc_id"
                    },
                    "page_or_slide": {
                        "type": "string",
                        "description": "当前切片所在的页码或幻灯片编号"
                    },
                    "window": {
                        "type": "integer",
                        "description": "向前向后拉取的相邻切片跨度，默认为 1"
                    }
                },
                "required": ["doc_id", "page_or_slide"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "hybrid_search",
            "description": "根据改写后的搜索语句或补充的概念关键词，在向量库与关键词索引中发起多路混合检索以补充参考资料。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "优化改写后的检索提问短语"
                    },
                    "keywords": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "重点关注的实体概念词列表"
                    },
                    "top_k": {
                        "type": "integer",
                        "description": "召回切片数量，默认为 3"
                    }
                },
                "required": ["query"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "list_knowledge_documents",
            "description": "获取知识库中已归档的文档列表，支持按业务分类筛选。",
            "parameters": {
                "type": "object",
                "properties": {
                    "category": {
                        "type": "string",
                        "description": "可选的分类名称筛选，如 '技术架构与方案', '会议纪要与周报'"
                    }
                }
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "read_document_toc",
            "description": "读取指定文档的章节大纲目录与页码结构（Table of Contents），仅返回各页或章节的标题层级（location_label），不包含正文段落。\n\n【何时使用】:\n1. 宏观结构咨询：用户询问某篇文档的整体结构、章节编排、报告框架或包含哪些核心模块时（例如：“这份方案分为哪几个部分”、“查看文档大纲目录”）；\n2. 目标章节定位：已确定目标文档（doc_id），但篇幅较长，在深入检索具体段落前，先通过目录大纲快速定位目标主题所在的章节标题或页码范围。\n\n【严禁使用】:\n1. 严禁用于查询具体的技术参数、数值配置、接口定义、代码实现或事实结论，因为大纲仅含标题不含正文细节，查询具体细节必须使用 deep_keyword_grep 或 hybrid_search；\n2. 严禁在尚未获得有效 doc_id 时盲目调用；若未确定具体文档，应先使用 list_knowledge_documents 查看文档清单；\n3. 严禁仅依据大纲标题臆断或推导正文结论。",
            "parameters": {
                "type": "object",
                "properties": {
                    "doc_id": {
                        "type": "string",
                        "description": "目标文档的唯一标识 doc_id（必填）"
                    },
                    "keyword_filter": {
                        "type": "string",
                        "description": "可选。当章节较多时，用于过滤目录标题的关键词（例如 '架构', '概述'）"
                    },
                    "limit": {
                        "type": "integer",
                        "description": "可选。最多返回的大纲节点数量，默认 50，以保护上下文窗口"
                    }
                },
                "required": ["doc_id"]
            }
        }
    }
]


class AgentCore:
    """
    个人文档管家核心大脑
    """

    def __init__(
        self,
        llm_provider: Optional[BaseLLMProvider] = None,
        embedding_provider: Optional[BaseEmbeddingProvider] = None,
        vector_store: Optional[BaseVectorStore] = None,
        metadata_db: Optional[MetadataDB] = None,
        storage_dir: Optional[Path] = None,
        output_dir: Optional[Path] = None,
        trace_logger: Optional[HarnessTraceLogger] = None
    ) -> None:
        """
        初始化 Agent 核心组件
        支持依赖注入，默认均加载全局配置的标准实现
        """
        # 1. 基础设施注入
        self.metadata_db = metadata_db or MetadataDB()
        self.llm = llm_provider or get_llm_provider()
        self.embedding = embedding_provider or get_embedding_provider()
        self.storage_dir = storage_dir or config.STORAGE_DIR
        self.output_dir = output_dir or config.OUTPUT_DIR
        self.trace_logger = trace_logger or HarnessTraceLogger()
        self.intent_router = IntentRouter(llm_provider=self.llm)
        
        # 2. 向量检索存储引擎
        self.vector_store = vector_store or EmbeddedVectorStore(
            metadata_db=self.metadata_db,
            embedding_provider=self.embedding
        )

        # 3. 业务功能模块
        self.classifier = DocumentClassifier(llm_provider=self.llm)
        self.doc_generator = DocGenerator(output_dir=self.output_dir)
        self.ppt_generator = PPTGenerator(output_dir=self.output_dir)
        
        # 4. 增强机制模块（首版骨架）
        self.memory_manager = MemoryManager()
        self.query_optimizer = QueryOptimizer()

    # ==========================================================================
    # 一、文档输入与分类存储链路 (Ingestion Pipeline)
    # ==========================================================================

    @staticmethod
    def calculate_file_sha256(file_path: Path) -> str:
        """计算文件的 SHA256 哈希值作为内容全局唯一指纹"""
        hasher = hashlib.sha256()
        with open(file_path, "rb") as f:
            while chunk := f.read(65536):
                hasher.update(chunk)
        return hasher.hexdigest()

    def ingest_document(self, file_path: Union[str, Path]) -> Dict[str, Any]:
        """
        上传并归档一份新的 Office 文档 (PPTX 或 DOCX)
        内置四象限状态决策引擎 (基于内容 SHA256 指纹 + 原始文件名)：
        - 象限 1 (同名同Hash): 完全重复提交，秒级跳过，避免无谓重算；
        - 象限 2 (同名异Hash): 版本迭代更新，级联清理该文件旧切片并就地刷新落库；
        - 象限 3 (异名同Hash): 识别为改名副本，绑定文件名别名，避免向量空间切片污染；
        - 象限 4 (异名异Hash): 全新文档标准入库。
        
        :param file_path: 本地文件路径
        :return: 归档结果报告（含 status, doc_id, category, message 等）
        """
        path = Path(file_path).resolve()
        if not path.is_file():
            raise FileNotFoundError(f"传入的路径并非有效文件: {path}")

        file_hash = self.calculate_file_sha256(path)
        filename = path.name

        # 查询数据库中是否已存在相同内容 Hash 或同名记录
        existing_by_hash = self.metadata_db.get_document_by_hash(file_hash)
        existing_by_name = self.metadata_db.get_document_by_filename(filename)

        # ----------------------------------------------------------------------
        # 象限 1: 同名且同内容 Hash (完全重复提交)
        # ----------------------------------------------------------------------
        if existing_by_name and existing_by_name.get("file_hash") == file_hash:
            return {
                "status": "skipped_duplicate",
                "doc_id": existing_by_name["doc_id"],
                "filename": filename,
                "category": existing_by_name["category"],
                "stored_path": existing_by_name["stored_path"],
                "summary": existing_by_name["summary"],
                "tags": existing_by_name["tags"],
                "chunks_count": 0,
                "message": f"文档【{filename}】在知识库中已存在且内容未改动，已跳过重复入库。"
            }

        # ----------------------------------------------------------------------
        # 象限 3: 改名副本 (内容 Hash 相同，但当前提交的文件名不同)
        # ----------------------------------------------------------------------
        if existing_by_hash and existing_by_hash["original_filename"] != filename:
            # 追加文件名别名映射标签，物理上不重复切片，保护向量空间纯净
            self.metadata_db.add_document_alias(existing_by_hash["doc_id"], filename)
            updated_doc = self.metadata_db.get_document_by_id(existing_by_hash["doc_id"])
            return {
                "status": "aliased_duplicate",
                "doc_id": existing_by_hash["doc_id"],
                "filename": filename,
                "original_filename": existing_by_hash["original_filename"],
                "category": existing_by_hash["category"],
                "stored_path": existing_by_hash["stored_path"],
                "summary": existing_by_hash["summary"],
                "tags": updated_doc["tags"] if updated_doc else existing_by_hash["tags"],
                "chunks_count": 0,
                "message": f"该文档内容与已有文档【{existing_by_hash['original_filename']}】完全一致，已自动建立文件名别名映射，无需重复入库！"
            }

        # ----------------------------------------------------------------------
        # 象限 2: 同名但内容 Hash 变动 (就地版本迭代更新)
        # 象限 4: 全新文件 (异名且异Hash) 或 双因子语义版本迭代更新
        # ----------------------------------------------------------------------
        is_version_update = bool(existing_by_name and existing_by_name.get("file_hash") != file_hash)
        matched_old_doc = existing_by_name if is_version_update else None

        # 1. 选择解析器并执行切片
        parser = get_parser_for_file(path)
        parsed_doc = parser.parse(path)

        # 2. 若未命中同名更新，启动【双因子语义版本决策引擎】(跨格式、跨版本尾缀自动归纳)
        if not is_version_update:
            semantic_match = self._find_semantic_version_match(filename, parsed_doc.full_text_preview)
            if semantic_match:
                is_version_update = True
                matched_old_doc = semantic_match

        target_doc_id = matched_old_doc["doc_id"] if is_version_update else parsed_doc.doc_id
        parsed_doc.doc_id = target_doc_id
        for chunk in parsed_doc.chunks:
            chunk.doc_id = target_doc_id

        # 若为就地版本更新：首先清除该文档在 SQLite 和内存向量索引中的全部旧切片
        if is_version_update:
            self.vector_store.delete_doc_chunks(target_doc_id)

        # 3. 智能分类与物理文件搬运归档 (Word 统一按 .md 落地，版本更新时 overwrite=True)
        archive_info = self.classifier.classify_and_archive(
            source_file=path,
            parsed_doc=parsed_doc,
            storage_base_dir=self.storage_dir,
            overwrite=is_version_update
        )

        # 若就地更新且旧存储文件路径发生变化（如从 .docx 升级为 .md），彻底清理旧物理文件
        if is_version_update and matched_old_doc:
            old_stored = Path(matched_old_doc.get("stored_path", ""))
            if old_stored.exists() and str(old_stored) != archive_info["stored_path"]:
                old_stored.unlink(missing_ok=True)

        # 4. 保存或更新文档主表元数据 (注入 file_hash 指纹)
        self.metadata_db.save_document(
            doc_id=target_doc_id,
            original_filename=parsed_doc.filename,
            category=archive_info["category"],
            stored_path=archive_info["stored_path"],
            summary=archive_info["summary"],
            tags=archive_info["tags"],
            page_count=parsed_doc.total_pages,
            file_hash=file_hash
        )

        # 5. 批量计算新切片向量并存入向量引擎
        chunks_data = [chunk.to_dict() for chunk in parsed_doc.chunks]
        self.vector_store.add_chunks(chunks_data)

        status_str = "updated_version" if is_version_update else "success"
        if is_version_update and matched_old_doc and matched_old_doc.get("original_filename") != filename:
            message_str = f"检测到文档【{filename}】为已有文档【{matched_old_doc['original_filename']}】的迭代升级版本，已自动就地升级切片至最新版本！"
        elif is_version_update:
            message_str = f"检测到文档【{filename}】存在内容更新，已自动刷新知识切片与向量索引至最新版本！"
        else:
            message_str = "文档已成功完成全新分类归档！"

        return {
            "status": status_str,
            "doc_id": target_doc_id,
            "filename": parsed_doc.filename,
            "category": archive_info["category"],
            "stored_path": archive_info["stored_path"],
            "summary": archive_info["summary"],
            "tags": archive_info["tags"],
            "chunks_count": len(parsed_doc.chunks),
            "message": message_str
        }

    @staticmethod
    def canonicalize_title(filename: str) -> str:
        """
        提取文件名的主干核心名称，去除后缀与末尾的版本号、日期、阶段标识
        支持全角/半角括号: (v1.0), （11.26）, (2.1.3, 11.26), _v1.0, -20261126 等
        """
        stem = Path(filename).stem
        # 1. 剥离末尾括号内的版本、日期、纯数字组合
        stem = re.sub(r'[\(（\[【][^\)）\]】]*?(?:\d+|v\d+|初版|终审|修订|draft|final)[^\)）\]】]*?[\)）\]】]\s*$', '', stem, flags=re.I)
        # 2. 剥离末尾的下划线/中划线版本号与日期 (如 _v1.0, -20261126, _11.26)
        stem = re.sub(r'[-_ ]+(?:v?\d+(?:\.\d+)*|\d{4}[-_.]?\d{2}[-_.]?\d{2}|\d{1,2}\.\d{1,2})$', '', stem, flags=re.I)
        # 3. 符号清洗与空白折叠
        clean = re.sub(r'[-_ ]+', ' ', stem).strip()
        return clean.lower()

    def _find_semantic_version_match(self, filename: str, preview_text: str) -> Optional[Dict[str, Any]]:
        """
        双因子语义版本匹配:
        因子 1: 标题主干归一化匹配 (忽略版本尾缀与后缀格式差异)
        因子 2: 文档级指纹向量余弦相似度比对 (>= 0.65 判定为同源迭代)
        """
        new_canonical = self.canonicalize_title(filename)
        if not new_canonical or len(new_canonical) < 2:
            return None

        all_docs = self.metadata_db.list_documents()
        if not all_docs:
            return None

        new_fingerprint = f"{new_canonical} {preview_text[:500]}"
        new_vec = self.embedding.embed_text(new_fingerprint)

        best_match = None
        highest_sim = 0.0

        for doc in all_docs:
            old_name = doc.get("original_filename", "")
            if old_name == filename:
                continue

            old_canonical = self.canonicalize_title(old_name)
            # 因子 1: 主干名相同，或主干存在强包含关系
            canonical_match = (new_canonical == old_canonical) or (
                len(new_canonical) > 4 and len(old_canonical) > 4 and 
                (new_canonical in old_canonical or old_canonical in new_canonical)
            )

            # 因子 2: 计算文档指纹相似度
            old_fingerprint = f"{old_canonical} {doc.get('summary', '')}"
            old_vec = self.embedding.embed_text(old_fingerprint)
            sim = BaseEmbeddingProvider.cosine_similarity(new_vec, old_vec)

            # 双因子判定门槛: 主干完全一致时相似度 >= 0.40，主干包含时相似度 >= 0.75
            threshold = 0.40 if (new_canonical == old_canonical) else 0.75

            if not canonical_match:
                continue

            if sim >= threshold and sim > highest_sim:
                highest_sim = sim
                best_match = doc

        return best_match

    # ==========================================================================
    # 二、带严格出处的知识溯源问答 (Sourced RAG Q&A)
    # ==========================================================================

    @staticmethod
    def clean_query_and_extract_keywords(raw_query: str) -> tuple[str, List[str]]:
        """
        提问预处理与停用词清洗（纯本地 0 Token 毫秒级）：
        1. 剥离无实际检索语义的元语言和口语废话（如 '知识库中寻找'、'相关的内容'、'帮我查一下' 等）；
        2. 提取出英文单词、复合专有名词短语以及核心词汇作为关键词；
        3. 返回 (清洗后的纯净Query, 提取出的关键词列表)。
        """
        STOP_PHRASES = [
            "在知识库中寻找", "知识库中寻找", "在知识库中查找", "知识库中查找", "在知识库中搜索", "知识库中搜索",
            "从知识库中查找", "从知识库中寻找", "知识库中", "从知识库中", "在知识库里", "知识库里",
            "帮我查一下", "帮我查找", "帮我找一下", "帮我搜一下", "帮我看看", "我想了解一下", "我想了解", "我想查询", "我想知道",
            "请问一下", "请问", "告诉我", "搜一下", "查一下", "找一下", "检索一下",
            "相关的内容", "相关的内容吗", "相关信息", "相关资料", "相关的", "有关内容", "有关信息",
            "都有什么", "有哪些", "是什么", "怎么样", "具体定义", "的具体逻辑", "具体逻辑"
        ]
        text = raw_query.strip()
        for p in sorted(STOP_PHRASES, key=len, reverse=True):
            text = text.replace(p, " ")

        text = re.sub(r"^[的和与中在关于找寻]+", "", text.strip()).strip()
        text = re.sub(r"[的和与中在关于找寻]+$", "", text).strip()
        text = re.sub(r"[\s,，。？！?!]+", " ", text).strip()

        keywords: List[str] = []
        # 提取英文和数字专有名词 (如 ai, chat, l2cap, coc, 0x21)
        eng_words = re.findall(r"[A-Za-z0-9_#.-]+", raw_query)
        for w in eng_words:
            if len(w) >= 2 and w.lower() not in ["in", "to", "of", "and", "or", "the", "is", "for"]:
                keywords.append(w.lower())

        # 提取连续英文短语 (如 ai chat, l2cap coc)
        eng_phrases = re.findall(r"[A-Za-z0-9_.-]+(?:\s+[A-Za-z0-9_.-]+)+", raw_query)
        for ep in eng_phrases:
            keywords.append(ep.lower())

        clean_q = text if text else raw_query
        # 去重并保持顺序
        dedup_keywords = list(dict.fromkeys(keywords))
        return clean_q, dedup_keywords

    def ask(
        self,
        query: str,
        session_id: str = "default_user",
        top_k: int = config.DEFAULT_RETRIEVAL_TOP_K,
        filter_doc_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        针对已有知识库进行带出处问答 (采用双路混合检索与提问预处理)
        
        :param query: 用户问题
        :param session_id: 会话标识（用于多轮记忆管理）
        :param top_k: 召回最相关切片数量
        :param filter_doc_id: 可选，限定检索具体某篇文档
        :return: 包含回答文本和精准出处列表的字典
        """
        clean_query = query.strip()
        if not clean_query:
            return {"answer": "请输入具体的问题内容。", "sources": []}

        start_time = time.time()

        # 1. 记录原始用户输入到记忆管理器中
        self.memory_manager.add_message(session_id, "user", clean_query)
        self.memory_manager.compress_history(session_id, llm_provider=self.llm)

        # 2. 提问提纯与初始双路混合检索 (语义向量 + 关键词加权)
        clean_text, keywords = self.clean_query_and_extract_keywords(clean_query)
        query_vector = self.embedding.embed_text(clean_text)
        initial_chunks = self.vector_store.search(
            query_vector=query_vector,
            top_k=top_k,
            filter_doc_id=filter_doc_id,
            keywords=keywords
        )

        # 3. 构建强制溯源系统指令 (System Prompt)
        system_instruction = (
            "你是一个高度专业、严谨求实的个人文档管家知识助手。\n"
            "请基于下方提供的【参考材料】回答用户的问题。\n\n"
            "【严格出处标注准则】:\n"
            "1. 凡是回答中引述的事实、技术参数、方案结论或数据，必须在对应陈述后明确注明出处。\n"
            "   出处格式统一为: [出处: 文件名, 坐标] ，例如: [出处: 架构设计.pptx, 第3页: 核心架构]。\n"
            "2. 如果参考材料中完全没有提及该问题，或者材料不足以推导结论，请明确告知：\n"
            "   '根据已有文档库，未找到相关信息。'，绝对禁止随意编造内容或捏造虚假出处！\n"
            "3. 保持回答条理清晰、层次分明。"
        )

    def _format_context_materials(self, chunks: List[Dict[str, Any]]) -> Tuple[str, List[Dict[str, Any]]]:
        """
        组装切片材料为大模型提示词文本，并构建溯源元数据列表
        """
        context_blocks = []
        sources_meta = []
        for i, c in enumerate(chunks, start=1):
            source_tag = f"【参考材料 {i}】 (来源: {c['source_filename']} | 坐标: {c['location_label']} | 匹配度: {c.get('score', 0):.2f})"
            context_blocks.append(f"{source_tag}\n{c['content']}")
            sources_meta.append({
                "source_filename": c["source_filename"],
                "location_label": c["location_label"],
                "score": c.get("score", 0),
                "preview": c["content"][:120] + "..."
            })
        context_text = "\n\n" + ("=" * 60 + "\n").join(context_blocks) if context_blocks else "（无相关资料）"
        return context_text, sources_meta

    def _execute_agent_tool(
        self,
        tool_name: str,
        arguments: Dict[str, Any],
        filter_doc_id: Optional[str] = None,
        called_signatures: Optional[set] = None
    ) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
        """
        调度并执行大模型下发的原子工具动作
        
        :param tool_name: 工具名称
        :param arguments: 工具入参字典
        :param filter_doc_id: 可选的当前限定文档 ID
        :param called_signatures: 用于幂等去重的已调用签名集合
        :return: (工具执行结果报告字典, 本次新召回的切片列表)
        """
        if called_signatures is None:
            called_signatures = set()

        new_chunks: List[Dict[str, Any]] = []

        if tool_name == "deep_keyword_grep":
            term = str(arguments.get("term", "")).strip()
            target_doc = arguments.get("doc_id") or filter_doc_id
            if not term:
                return {"status": "error", "message": "缺少必填参数 term"}, []

            sig = f"grep:{term}:{target_doc or ''}"
            if sig in called_signatures:
                return {"status": "skipped", "message": f"关键词 '{term}' 已在先前轮次穿透检索过，无需重复执行。"}, []
            called_signatures.add(sig)

            results = self.metadata_db.grep_chunks_by_term(term, doc_id=target_doc)
            new_chunks.extend(results)
            return {
                "status": "success",
                "term": term,
                "hit_count": len(results),
                "hits": [
                    {
                        "doc_id": r["doc_id"],
                        "source_filename": r["source_filename"],
                        "location_label": r["location_label"],
                        "preview": r["content"][:150]
                    }
                    for r in results[:5]
                ],
                "summary": f"全库穿透检索成功命中 {len(results)} 个包含 '{term}' 的切片"
            }, new_chunks

        elif tool_name == "expand_adjacent_chunks":
            doc_id = str(arguments.get("doc_id", "")).strip()
            page_or_slide = str(arguments.get("page_or_slide", "")).strip()
            window = int(arguments.get("window", 1))
            if not doc_id or not page_or_slide:
                return {"status": "error", "message": "缺少必填参数 doc_id 或 page_or_slide"}, []

            sig = f"adj:{doc_id}:{page_or_slide}:{window}"
            if sig in called_signatures:
                return {"status": "skipped", "message": f"坐标 [{doc_id} - {page_or_slide}] 的相邻切片已扩展过。"}, []
            called_signatures.add(sig)

            results = self.metadata_db.get_adjacent_chunks(doc_id=doc_id, page_or_slide=page_or_slide, window=window)
            new_chunks.extend(results)
            return {
                "status": "success",
                "doc_id": doc_id,
                "page_or_slide": page_or_slide,
                "expanded_count": len(results),
                "chunks": [
                    {
                        "doc_id": r["doc_id"],
                        "location_label": r["location_label"],
                        "preview": r["content"][:150]
                    }
                    for r in results
                ],
                "summary": f"邻近章节扩展成功抓取 {len(results)} 个相邻上下文切片"
            }, new_chunks

        elif tool_name == "hybrid_search":
            sub_query = str(arguments.get("query", "")).strip()
            sub_keywords = arguments.get("keywords") or []
            top_k = int(arguments.get("top_k", 3))
            if not sub_query:
                return {"status": "error", "message": "缺少必填参数 query"}, []

            q_vector = self.embedding.embed_text(sub_query)
            results = self.vector_store.search(
                query_vector=q_vector,
                top_k=top_k,
                filter_doc_id=filter_doc_id,
                keywords=sub_keywords
            )
            new_chunks.extend(results)
            return {
                "status": "success",
                "query": sub_query,
                "retrieved_count": len(results),
                "chunks": [
                    {
                        "doc_id": r["doc_id"],
                        "location_label": r["location_label"],
                        "preview": r["content"][:150]
                    }
                    for r in results
                ],
                "summary": f"补充双路混合检索成功召回 {len(results)} 个相关切片"
            }, new_chunks

        elif tool_name == "list_knowledge_documents":
            category = arguments.get("category")
            docs = self.metadata_db.list_documents(category=category)
            return {
                "status": "success",
                "total_documents": len(docs),
                "documents": [
                    {
                        "doc_id": d["doc_id"],
                        "filename": d["filename"],
                        "category": d["category"],
                        "tags": d.get("tags", "")
                    }
                    for d in docs[:10]
                ],
                "summary": f"成功获取到 {len(docs)} 篇归档文档元数据清单"
            }, []

        elif tool_name == "read_document_toc":
            doc_id = str(arguments.get("doc_id", "")).strip()
            kw_filter = arguments.get("keyword_filter")
            limit = int(arguments.get("limit", 50))
            if not doc_id:
                return {"status": "error", "message": "缺少必填参数 doc_id"}, []

            doc_meta = self.metadata_db.get_document_by_id(doc_id)
            if not doc_meta:
                return {"status": "error", "message": f"未找到 doc_id='{doc_id}' 的文档"}, []

            toc_res = self.metadata_db.get_document_toc(doc_id=doc_id, keyword_filter=kw_filter, limit=limit)
            summary_msg = f"成功获取文档《{doc_meta['original_filename']}》的章节大纲目录（共匹配 {toc_res['total_matched']} 个节点，返回 {toc_res['returned_count']} 个）"
            if toc_res["truncated"]:
                summary_msg += " [注意：节点超出上限已截断，可通过 keyword_filter 进一步缩小范围]"

            return {
                "status": "success",
                "doc_id": doc_id,
                "filename": doc_meta["original_filename"],
                "category": doc_meta["category"],
                "total_matched": toc_res["total_matched"],
                "returned_count": toc_res["returned_count"],
                "truncated": toc_res["truncated"],
                "toc": toc_res["toc"],
                "summary": summary_msg
            }, []

        else:
            return {"status": "error", "message": f"未知的工具名称: {tool_name}"}, []

    def ask(
        self,
        query: str,
        session_id: str = "default_user",
        top_k: int = config.DEFAULT_RETRIEVAL_TOP_K,
        filter_doc_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        针对已有知识库进行带出处问答 (采用双路混合检索与标准 Tool-Calling Agent Loop 架构)
        
        :param query: 用户问题
        :param session_id: 会话标识（用于多轮记忆管理）
        :param top_k: 召回最相关切片数量
        :param filter_doc_id: 可选，限定检索具体某篇文档
        :return: 包含回答文本和精准出处列表的字典
        """
        clean_query = query.strip()
        if not clean_query:
            return {"answer": "请输入具体的问题内容。", "sources": []}

        start_time = time.time()

        # 1. 记录原始用户输入到记忆管理器中
        self.memory_manager.add_message(session_id, "user", clean_query)
        self.memory_manager.compress_history(session_id, llm_provider=self.llm)

        # 2. 提问提纯与初始双路混合检索 (语义向量 + 关键词加权)
        clean_text, keywords = self.clean_query_and_extract_keywords(clean_query)
        query_vector = self.embedding.embed_text(clean_text)
        initial_chunks = self.vector_store.search(
            query_vector=query_vector,
            top_k=top_k,
            filter_doc_id=filter_doc_id,
            keywords=keywords
        )

        # 3. 构建强制溯源系统指令 (System Prompt)
        system_instruction = (
            "你是一个高度专业、严谨求实的个人文档管家知识助手。\n"
            "请基于下方提供的【参考材料】回答用户的问题。\n\n"
            "【严格出处标注准则】:\n"
            "1. 凡是回答中引述的事实、技术参数、方案结论或数据，必须在对应陈述后明确注明出处。\n"
            "   出处格式统一为: [出处: 文件名, 坐标] ，例如: [出处: 架构设计.pptx, 第3页: 核心架构]。\n"
            "2. 如果参考材料中完全没有提及该问题，或者材料不足以推导结论，请明确告知：\n"
            "   '根据已有文档库，未找到相关信息。'，绝对禁止随意编造内容或捏造虚假出处！\n"
            "3. 保持回答条理清晰、层次分明。"
        )

        # ======================================================================
        # 4. Agent Loop: 基于标准 Tool-Calling 协议的自愈闭环
        #    核心退出门槛：当且仅当大模型未发起 tool_calls 时，输出 Final Answer 退出！
        # ======================================================================
        MAX_AGENT_LOOPS = 6  # 防死循环安全防线 (上限 6 轮)
        active_chunks: List[Dict[str, Any]] = list(initial_chunks)
        called_tool_signatures = set()
        invoked_tools_meta: List[Dict[str, Any]] = [{
            "tool": "HybridSearch",
            "keywords": keywords,
            "top_k": top_k,
            "retrieved_count": len(initial_chunks)
        }]

        answer = ""
        current_turn_prompt = ""
        sources_meta: List[Dict[str, Any]] = []

        if self.llm and self.llm.is_available():
            # 大模型可用：由标准 Function / Tool-Calling 自主驱动多轮探查
            loop_messages: List[Dict[str, Any]] = [{"role": "system", "content": system_instruction}]
            history_msgs = self.memory_manager.get_messages(session_id)
            if len(history_msgs) > 1:
                loop_messages.extend(history_msgs[:-1])

            context_text, sources_meta = self._format_context_materials(active_chunks)
            current_turn_prompt = f"【参考材料】:\n{context_text}\n\n【用户提问】: {clean_query}"
            loop_messages.append({"role": "user", "content": current_turn_prompt})

            loop_turn = 0
            while loop_turn < MAX_AGENT_LOOPS:
                loop_turn += 1
                try:
                    response = self.llm.chat_complete_tools(
                        messages=loop_messages,
                        tools=AGENT_TOOLS,
                        temperature=0.3
                    )
                except Exception as e:
                    answer = f"【调用大模型发生异常】: {e}"
                    break

                tool_calls = response.get("tool_calls")

                # ==============================================================
                # 核心退出门槛判定：
                # 如果模型未返回 tool_calls，说明大模型认为当前证据充分，输出即为 Final Answer，立即退出！
                # ==============================================================
                if not tool_calls:
                    answer = response.get("content") or ""
                    break

                # 模型决定调用工具：追加 assistant 消息与 tool_calls
                assistant_msg = response.get("raw_message") or {
                    "role": "assistant",
                    "content": response.get("content") or "",
                    "tool_calls": tool_calls
                }
                loop_messages.append(assistant_msg)

                # 执行大模型分发的所有工具调用并回填 observation
                for tc in tool_calls:
                    func_info = tc.get("function", {})
                    fn_name = func_info.get("name", "")
                    raw_args = func_info.get("arguments", "{}")
                    try:
                        args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                    except Exception:
                        args = {}

                    tool_result, new_chunks = self._execute_agent_tool(
                        tool_name=fn_name,
                        arguments=args,
                        filter_doc_id=filter_doc_id,
                        called_signatures=called_tool_signatures
                    )

                    # 将工具新发现的切片沉淀入 active_chunks
                    existing_ids = {c.get("chunk_id") for c in active_chunks}
                    for nc in new_chunks:
                        if nc.get("chunk_id") not in existing_ids:
                            active_chunks.append(nc)
                            existing_ids.add(nc.get("chunk_id"))

                    invoked_tools_meta.append({
                        "tool": fn_name,
                        "arguments": args,
                        "summary": tool_result.get("summary", "")
                    })

                    # 防御性上下文窗口保护：限制单个工具返回的 JSON 字符量，防止爆 Token
                    raw_tool_content = json.dumps(tool_result, ensure_ascii=False)
                    MAX_TOOL_RESULT_CHARS = 4000
                    if len(raw_tool_content) > MAX_TOOL_RESULT_CHARS:
                        safe_tool_content = (
                            raw_tool_content[:MAX_TOOL_RESULT_CHARS]
                            + f"\n... [工具输出内容已超出 {MAX_TOOL_RESULT_CHARS} 字符安全上限并执行防御性截断，以保护模型上下文窗口。请使用更具体的查询参数缩小范围]"
                        )
                    else:
                        safe_tool_content = raw_tool_content

                    loop_messages.append({
                        "role": "tool",
                        "tool_call_id": tc.get("id", f"call_{fn_name}_{loop_turn}"),
                        "content": safe_tool_content
                    })
            else:
                # 触发 MAX_AGENT_LOOPS 安全锁上限，强制不带 tools 进行最终归纳收敛
                try:
                    answer = self.llm.chat_complete(loop_messages, temperature=0.3)
                except Exception as e:
                    answer = f"【调用大模型发生异常】: {e}"

        else:
            # 骨架演示模式 (未配置有效 DEEPSEEK_API_KEY)
            # 检查提问中核心专有名词是否有遗漏，本地触发一次自愈工具调用验证
            missing_terms = self.query_optimizer.check_missing_core_terms(keywords, active_chunks)
            if missing_terms:
                for term in missing_terms:
                    tool_res, new_chunks = self._execute_agent_tool(
                        tool_name="deep_keyword_grep",
                        arguments={"term": term, "doc_id": filter_doc_id},
                        filter_doc_id=filter_doc_id,
                        called_signatures=called_tool_signatures
                    )
                    existing_ids = {c.get("chunk_id") for c in active_chunks}
                    for nc in new_chunks:
                        if nc.get("chunk_id") not in existing_ids:
                            active_chunks.append(nc)
                            existing_ids.add(nc.get("chunk_id"))

                    if new_chunks:
                        invoked_tools_meta.append({
                            "tool": "deep_keyword_grep",
                            "arguments": {"term": term},
                            "summary": tool_res.get("summary", "")
                        })
                        top_hit = new_chunks[0]
                        adj_res, adj_chunks = self._execute_agent_tool(
                            tool_name="expand_adjacent_chunks",
                            arguments={"doc_id": top_hit["doc_id"], "page_or_slide": top_hit["page_or_slide"], "window": 1},
                            filter_doc_id=filter_doc_id,
                            called_signatures=called_tool_signatures
                        )
                        for ac in adj_chunks:
                            if ac.get("chunk_id") not in existing_ids:
                                active_chunks.append(ac)
                                existing_ids.add(ac.get("chunk_id"))
                        invoked_tools_meta.append({
                            "tool": "expand_adjacent_chunks",
                            "arguments": {"doc_id": top_hit["doc_id"], "page_or_slide": top_hit["page_or_slide"]},
                            "summary": adj_res.get("summary", "")
                        })
                        break

            answer = (
                f"【骨架演示模式 - 未配置 DEEPSEEK_API_KEY】\n"
                f"系统已成功在向量库与深度筛查工具中汇总了 {len(active_chunks)} 个高匹配切片！\n"
                f"配置有效 API Key 后，大模型将在此精准回答并注入出处引用。"
            )

        # 刷新并生成最终切片的出处引用列表
        _, sources_meta = self._format_context_materials(active_chunks)

        # 5. 记录助手回答并计算耗时
        self.memory_manager.add_message(session_id, "assistant", answer)
        elapsed_ms = (time.time() - start_time) * 1000.0

        # 6. 维测打点记录：结构化记录 Harness ⇄ LLM 交互轨迹 (仅当 AGENT_DEBUG 开启时生效)
        trace_ctx = HarnessTraceContext(
            query=clean_query,
            session_id=session_id,
            system_prompt=system_instruction,
            history_dialog=history_msgs[:-1] if (self.llm and self.llm.is_available() and len(history_msgs) > 1) else [],
            available_tools=[t["function"]["name"] for t in AGENT_TOOLS],
            invoked_tools=invoked_tools_meta,
            current_prompt=current_turn_prompt,
            llm_config={
                "provider": config.DEFAULT_LLM_PROVIDER,
                "model": config.DEEPSEEK_MODEL,
                "temperature": 0.3
            },
            ai_response=answer,
            execution_time_ms=elapsed_ms
        )
        self.trace_logger.record_trace(trace_ctx)

        return {
            "query": clean_query,
            "answer": answer,
            "sources": sources_meta,
            "chunks_count": len(active_chunks)
        }

    # ==========================================================================
    # 三、跨资料综合与逆向生成新文档/PPT (Synthesis & Generation)
    # ==========================================================================

    def generate_new_doc(
        self,
        topic: str,
        output_filename: Optional[str] = None,
        output_dir: Optional[Path] = None,
        top_k: int = 6
    ) -> Path:
        """
        根据知识库资料，综合提炼并生成一份排版精美的 Word 专题总结报告
        
        :param topic: 报告主题或用户指令 (如: "总结知识库中所有关于数据同步架构的内容")
        :param output_filename: 指定输出文件名 (可选)
        :param output_dir: 指定目标输出目录 (可选)
        :param top_k: 综合参考的切片数量
        :return: 生成的 docx 文件路径
        """
        start_time = time.time()

        # 1. 召回与主题相关的知识资产 (混合检索)
        clean_topic, keywords = self.clean_query_and_extract_keywords(topic)
        q_vec = self.embedding.embed_text(clean_topic)
        chunks = self.vector_store.search(q_vec, top_k=top_k, keywords=keywords)

        context_materials = "\n\n".join(
            [f"[{c['source_filename']} - {c['location_label']}]:\n{c['content']}" for c in chunks]
        )

        # 2. 动态加载用户可编辑的 Word/Doc 生成 Prompt 模板
        prompt = self._load_doc_prompt(topic=topic, context_materials=context_materials)
        system_instruction = "你是一个专业的工程方案与技术需求文档撰写专家，严格输出 JSON。"
        messages = [
            {"role": "system", "content": system_instruction},
            {"role": "user", "content": prompt}
        ]

        if self.llm and self.llm.is_available():
            try:
                res = self.llm.chat_complete(messages, temperature=0.4, json_mode=True)
                clean_json = self._clean_json_str(res)
                data = json.loads(clean_json)
                doc_title = data.get("doc_title") or data.get("title") or topic
                sections = data.get("sections", [])
            except Exception:
                doc_title = topic
                sections = self._build_default_doc_sections(topic, chunks)
        else:
            doc_title = topic
            sections = self._build_default_doc_sections(topic, chunks)

        # 3. 调用 DocGenerator 导出实体文件
        generated_path = self.doc_generator.generate_document(
            title=doc_title,
            sections=sections,
            output_filename=output_filename,
            output_dir=output_dir
        )

        # 4. 维测打点记录：记录实际调用的 Prompt 内容与输出结果
        elapsed_ms = (time.time() - start_time) * 1000.0
        trace_ctx = HarnessTraceContext(
            query=f"[生成Doc] {topic}",
            system_prompt=system_instruction,
            available_tools=["MakeDoc (专业结构化 Word 报表导出)", "HybridSearch (双路混合检索)"],
            invoked_tools=[{
                "tool": "MakeDoc",
                "topic": topic,
                "output_path": str(generated_path),
                "retrieved_chunks": [
                    {"source_filename": c.get("source_filename"), "location_label": c.get("location_label"), "score": c.get("score", 0.0)}
                    for c in chunks
                ]
            }],
            current_prompt=prompt,
            llm_config={"model": config.DEEPSEEK_MODEL, "temperature": 0.4, "provider": config.DEFAULT_LLM_PROVIDER},
            ai_response=f"成功根据自定义 Prompt 生成技术需求文档: {generated_path}",
            execution_time_ms=elapsed_ms
        )
        self.trace_logger.record_trace(trace_ctx)

        return generated_path

    @staticmethod
    def _load_doc_prompt(topic: str, context_materials: str) -> str:
        """
        动态热加载用户可编辑的 Word/Doc 生成 Prompt 模板文件
        若模板文件存在，则读取并替换 {topic} 与 {context_materials}；
        若不存在或发生异常，安全回退到内置标准提示词。
        """
        template_file = config.DOC_PROMPT_TEMPLATE_PATH
        if template_file.is_file():
            try:
                template_str = template_file.read_text(encoding="utf-8")
                return template_str.format(topic=topic, context_materials=context_materials)
            except Exception:
                pass

        return f"""请针对主题：“{topic}”，综合以下参考文档资料，撰写一份结构严谨、内容详实的高质量技术需求与方案文档。

【参考资料】:
{context_materials}

【输出格式要求】:
必须返回一个合法标准的 JSON 对象，格式定义如下:
{{
    "doc_title": "文档主标题",
    "sections": [
        {{
            "heading": "1. 概述与业务背景",
            "level": 1,
            "paragraphs": [
                "综合正文分析...",
                "关键细节与数据..."
            ],
            "bullet_points": [
                "要点一说明 (标注出处: 如 [出处: xxx.docx])"
            ]
        }}
    ]
}}
"""

    def generate_new_ppt(
        self,
        topic: str,
        output_filename: Optional[str] = None,
        output_dir: Optional[Path] = None,
        top_k: int = 6
    ) -> Path:
        """
        根据知识库资料与用户自定义编辑的 Prompt 模板，综合提炼并生成一份现代 16:9 商业宽屏演示文稿 (.pptx)
        
        :param topic: 演示主题
        :param output_filename: 指定输出文件名 (可选)
        :param output_dir: 指定目标输出目录 (可选，如 D:\\download)
        :param top_k: 综合参考的切片数量
        :return: 生成的 pptx 文件绝对路径
        """
        start_time = time.time()

        # 1. 召回与主题相关的切片 (混合检索)
        clean_topic, keywords = self.clean_query_and_extract_keywords(topic)
        q_vec = self.embedding.embed_text(clean_topic)
        chunks = self.vector_store.search(q_vec, top_k=top_k, keywords=keywords)

        context_materials = "\n\n".join(
            [f"[{c['source_filename']} - {c['location_label']}]:\n{c['content']}" for c in chunks]
        )

        # 2. 动态读取用户可编辑的 PPT 生成 Prompt 模板文件
        prompt = self._load_ppt_prompt(topic=topic, context_materials=context_materials)

        system_instruction = "你是一位资深演示文稿设计师与技术布道师，擅长将复杂文档转化为结构化卡片 PPT，严格输出 JSON。"
        messages = [
            {"role": "system", "content": system_instruction},
            {"role": "user", "content": prompt}
        ]

        if self.llm and self.llm.is_available():
            try:
                res = self.llm.chat_complete(messages, temperature=0.4, json_mode=True)
                clean_json = self._clean_json_str(res)
                data = json.loads(clean_json)
                deck_title = data.get("deck_title", topic)
                deck_sub = data.get("deck_subtitle", "知识库综合汇报")
                slides = data.get("slides", [])
            except Exception:
                deck_title = topic
                deck_sub = "知识库综合提炼"
                slides = self._build_default_ppt_slides(topic, chunks)
        else:
            deck_title = topic
            deck_sub = "知识库综合提炼 (骨架模式)"
            slides = self._build_default_ppt_slides(topic, chunks)

        # 3. 调用 PPTGenerator 导出实体文件至目标目录
        generated_path = self.ppt_generator.generate_presentation(
            deck_title=deck_title,
            deck_subtitle=deck_sub,
            slides_data=slides,
            output_filename=output_filename,
            output_dir=output_dir
        )

        # 4. 维测打点记录：记录实际调用的 Prompt 内容与输出结果
        elapsed_ms = (time.time() - start_time) * 1000.0
        trace_ctx = HarnessTraceContext(
            query=f"[生成PPT] {topic}",
            system_prompt=system_instruction,
            available_tools=["MakePPT (16:9 现代商业版式幻灯片导出)", "HybridSearch (双路混合检索)"],
            invoked_tools=[{
                "tool": "MakePPT",
                "topic": topic,
                "output_path": str(generated_path),
                "retrieved_chunks": [
                    {"source_filename": c.get("source_filename"), "location_label": c.get("location_label"), "score": c.get("score", 0.0)}
                    for c in chunks
                ]
            }],
            current_prompt=prompt,
            llm_config={"model": config.DEEPSEEK_MODEL, "temperature": 0.4, "provider": config.DEFAULT_LLM_PROVIDER},
            ai_response=f"成功根据自定义 Prompt 生成 16:9 商业 PPT 文件: {generated_path}",
            execution_time_ms=elapsed_ms
        )
        self.trace_logger.record_trace(trace_ctx)

        return generated_path

    @staticmethod
    def _load_ppt_prompt(topic: str, context_materials: str) -> str:
        """
        动态热加载用户可编辑的 PPT Prompt 模板文件
        若模板文件存在，则读取并替换 {topic} 与 {context_materials}；
        若不存在或发生异常，安全回退到内置标准提示词。
        """
        template_file = config.PPT_PROMPT_TEMPLATE_PATH
        if template_file.is_file():
            try:
                template_str = template_file.read_text(encoding="utf-8")
                return template_str.format(topic=topic, context_materials=context_materials)
            except Exception:
                pass

        return f"""请针对主题：“{topic}”，综合以下参考文档资料，规划并撰写一份现代 16:9 商业汇报演示文稿的内容。

【参考资料】:
{context_materials}

【输出格式要求】:
必须返回一个合法标准的 JSON 对象，格式定义如下:
{{
    "deck_title": "演示文稿大标题",
    "deck_subtitle": "一句话副标题或业务背景",
    "slides": [
        {{
            "type": "content_cards",
            "title": "页面核心主题",
            "takeaway": "核心结论一句话提炼",
            "cards": [
                {{
                    "card_title": "卡片要点1",
                    "points": ["事实与论据", "支撑数据与出处"]
                }}
            ]
        }},
        {{
            "type": "summary",
            "title": "总结与后续行动",
            "points": [
                "阶段性总结要点 1",
                "下一步落地计划 2"
            ]
        }}
    ]
}}
"""

    # ==========================================================================
    # 四、辅助工具与离线降级辅助方法
    # ==========================================================================

    def list_documents(self, category: Optional[str] = None) -> List[Dict[str, Any]]:
        """查看知识库中已存储归档的所有文档列表"""
        return self.metadata_db.list_documents(category=category)

    @staticmethod
    def _clean_json_str(raw_str: str) -> str:
        """剥离 Markdown 代码块标记，提取纯 JSON 字符串"""
        text = raw_str.strip()
        if text.startswith("```json"):
            text = text[7:]
        if text.startswith("```"):
            text = text[3:]
        if text.endswith("```"):
            text = text[:-3]
        return text.strip()

    @staticmethod
    def _build_default_doc_sections(topic: str, chunks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """离线模式下的默认 Word 章节结构构建"""
        sec1_bullets = [f"参考来源: {c['source_filename']} ({c['location_label']})" for c in chunks[:4]]
        return [
            {
                "heading": f"1. 关于『{topic}』的研究与资料归集",
                "level": 1,
                "paragraphs": [
                    f"针对『{topic}』，系统从知识库中检索并匹配到相关知识资产。",
                    "以下为归集到的核心文档片段摘要。"
                ],
                "bullet_points": sec1_bullets if sec1_bullets else ["暂无精准匹配材料"]
            },
            {
                "heading": "2. 关键切片详述",
                "level": 1,
                "paragraphs": [c["content"][:200] + "..." for c in chunks[:2]]
            }
        ]

    @staticmethod
    def _build_default_ppt_slides(topic: str, chunks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """离线模式下的默认 PPT 幻灯片卡片构建"""
        cards = []
        for i, c in enumerate(chunks[:2], start=1):
            cards.append({
                "card_title": f"资料 {i}: {c['source_filename'][:15]}",
                "points": [
                    f"定位: {c['location_label']}",
                    f"内容摘要: {c['content'][:60]}..."
                ]
            })

        return [
            {
                "type": "content_cards",
                "title": f"{topic} - 核心洞察",
                "takeaway": "核心结论: 基于已有知识资产提炼的关键信息",
                "cards": cards if cards else [{"card_title": "暂无资料", "points": ["知识库尚未建立充分关联"]}]
            },
            {
                "type": "summary",
                "title": "总结与后续行动",
                "points": [
                    "知识资产已完成标准化切片与向量化归档",
                    "可通过接入 DeepSeek API 获取更深层次的自动逻辑提炼"
                ]
            }
        ]
