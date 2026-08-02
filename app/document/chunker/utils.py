"""分块辅助：token 计数、按 token 截断、生成块 ID。"""


def count_tokens(text: str) -> int:
    try:
        import tiktoken

        enc = tiktoken.get_encoding("cl100k_base")
        return len(enc.encode(text))
    except (ImportError, Exception):
        return len(text)


def truncate_text_to_tokens(text: str, max_tokens: int) -> str:
    """截断文本以确保不超过 max_tokens（字符与 Token 双重安全防护）"""
    if not text or max_tokens <= 0:
        return text
    try:
        import tiktoken

        enc = tiktoken.get_encoding("cl100k_base")
        tokens = enc.encode(text)
        if len(tokens) <= max_tokens:
            return text
        return enc.decode(tokens[:max_tokens])
    except (ImportError, Exception):
        char_limit = max_tokens * 2
        return text[:char_limit] if len(text) > char_limit else text


def make_chunk_id(doc_id: str, content: str, seq: int = 0, role: str = "child") -> str:
    """生成确定性 chunk id（同文档同内容稳定复现）。

    算法与稳定性约束见 docs/engineering-notes.md「app/document/chunker/utils.py」。
    """
    from app.config import get_settings

    if not getattr(get_settings().chunk, "stable_chunk_id_enabled", False):
        from app.infra.id_generator import next_id_str

        return next_id_str()

    import hashlib

    digest = hashlib.sha1(f"{doc_id}:{role}:{seq}:{content}".encode()).hexdigest()
    return "c" + digest[:24]
