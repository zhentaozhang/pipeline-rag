"""文档结构信号抽取包，只做 re-export 以保持旧导入路径可用。

- signal_extractor.py：抽取器本体，把逐行文本判成标题 / 条目 / 正文等原子信号；
- heading.py：各标题家族的判定函数；
- base.py：逻辑行切分、上下文与行频统计等无状态工具。"""

from app.document.structure.extractors.signal_extractor import DocumentStructureSignalExtractor

__all__ = ["DocumentStructureSignalExtractor"]
