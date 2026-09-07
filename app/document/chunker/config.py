"""分块策略的配置模型与从全局设置构造的入口。"""

from dataclasses import dataclass, field


@dataclass
class ChunkConfig:
    chunk_size: int = 512
    chunk_overlap: int = 64
    min_chunk_size: int = 50
    max_chunk_size: int = 1024
    separators: list[str] = field(default_factory=lambda: ["\n\n", "\n", "。", ".", " ", ""])
    # P0-2 粒度校准：把结构解析产生的相邻小节点合并到目标 token 窗口。
    # 默认关（False）→ 每个节点一块，行为与历史完全一致。
    merge_small_sections: bool = False
    merge_target_tokens: int = 320
    merge_max_tokens: int = 512


# B1-4：「不切分」哨兵。子块策略既不是 LLM 也不是 RECURSIVE 时，习惯做法是把整个父块
# 当成一个子块，因此需要一个远大于任何父块的目标尺寸（原来这里是裸的 999999）。
NO_SPLIT_SIZE = 1_000_000

# 递归切分的最小片段，属于算法参数而非运营参数，故不暴露成配置项。
_RECURSIVE_MIN_CHUNK_SIZE = 100


def chunk_config_from_settings(mode: str) -> ChunkConfig:
    """按 settings.chunk 组装 ChunkConfig（所有组装都必须经过这里，配置才生效）。

    mode 取值：recursive / recursive_child / semantic / llm / structure / no_split；
    分别用哪些配置项见 docs/engineering-notes.md「app/document/chunker/config.py」。
    """
    from app.config import get_settings

    cfg = get_settings().chunk

    if mode == "recursive":
        return ChunkConfig(
            chunk_size=cfg.recursive_max_chars,
            chunk_overlap=cfg.recursive_overlap_chars,
            min_chunk_size=_RECURSIVE_MIN_CHUNK_SIZE,
        )
    if mode == "recursive_child":
        return ChunkConfig()
    if mode == "semantic":
        return ChunkConfig(
            max_chunk_size=cfg.semantic_max_chars,
            min_chunk_size=cfg.semantic_min_chars,
        )
    if mode == "llm":
        return ChunkConfig(max_chunk_size=cfg.llm_max_chars)
    if mode == "structure":
        return ChunkConfig(
            merge_small_sections=cfg.merge_small_sections_enabled,
            merge_target_tokens=cfg.merge_target_tokens,
            merge_max_tokens=cfg.merge_max_tokens,
        )
    if mode == "no_split":
        return ChunkConfig(chunk_size=NO_SPLIT_SIZE)
    raise ValueError(f"unknown chunk config mode: {mode}")


def llm_chunking_enabled() -> bool:
    """CHUNK_LLM_ENABLED 是 LLM 切分总开关：关掉时即使策略里配了 LLM 也走递归切分。"""
    from app.config import get_settings

    return bool(get_settings().chunk.llm_enabled)
