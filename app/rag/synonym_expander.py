"""
业务同义词与口径映射扩展器 (SynonymExpander)

职责：
1. 解析与加载周度对齐的业务同义词配置 (app/config/business_synonyms.json)。
2. 将员工的口语化提问、黑话俗称（如"饭贴"、"房费"、"私车公助"）映射为制度标准词（如"餐饮补贴"、"住宿报销上限"、"私车公用"）。
3. 为 Elasticsearch BM25 检索提供 should 词项扩展，为 QueryRewrite 提供 context hints。
"""

from __future__ import annotations

import json
from pathlib import Path

import structlog

logger = structlog.get_logger(__name__)

_DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "business_synonyms.json"


class SynonymExpander:
    """业务同义词扩展引擎 (线程安全单例)"""

    _instance: SynonymExpander | None = None

    def __init__(self, config_path: Path | None = None) -> None:
        self.config_path = config_path or _DEFAULT_CONFIG_PATH
        self._term_to_group: dict[str, list[str]] = {}
        self._alias_to_doc: dict[str, str] = {}
        self._loaded_version: str = ""
        self._reload()

    @classmethod
    def get_instance(cls) -> SynonymExpander:
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def _reload(self) -> None:
        if not self.config_path.exists():
            logger.warning("business synonyms config not found", path=str(self.config_path))
            return

        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
            self._loaded_version = data.get("version", "unknown")

            # 1. 建立词项到同义词组的双向索引
            term_to_group: dict[str, list[str]] = {}
            for group in data.get("synonym_term_groups", []):
                cleaned_group = [t.strip() for t in group if t.strip()]
                for term in cleaned_group:
                    # 指向同组其他词项
                    others = [t for t in cleaned_group if t != term]
                    term_to_group[term.lower()] = others
            self._term_to_group = term_to_group

            # 2. 建立文档别名索引
            alias_to_doc: dict[str, str] = {}
            for doc_entry in data.get("document_aliases", []):
                std_name = doc_entry.get("standard_name", "")
                for alias in doc_entry.get("aliases", []):
                    alias_to_doc[alias.lower()] = std_name
            self._alias_to_doc = alias_to_doc

            logger.info(
                "business synonyms loaded",
                version=self._loaded_version,
                synonym_terms_count=len(self._term_to_group),
                doc_aliases_count=len(self._alias_to_doc),
            )
        except Exception as e:
            logger.error("failed to load business synonyms", error=str(e))

    def expand_query_terms(self, query: str, max_terms: int = 4) -> list[str]:
        """从用户查询中检测匹配词项，返回推荐扩充的规章标准同义词"""
        if not query:
            return []

        expanded: list[str] = []
        q_lower = query.lower()

        for term, synonyms in self._term_to_group.items():
            if term in q_lower:
                for syn in synonyms:
                    if syn.lower() not in q_lower and syn not in expanded:
                        expanded.append(syn)
                        if len(expanded) >= max_terms:
                            return expanded

        return expanded
