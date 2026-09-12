"""口令哈希的唯一入口（bcrypt），统一按 72 字节截断。

为什么包一层：bcrypt 5.0 对超长口令抛 ValueError，会让启动与登录 500；详见
docs/engineering-notes.md「app/common/password.py」。
"""

from __future__ import annotations

import bcrypt

# bcrypt 算法允许的最大输入字节数（不是字符数）。
BCRYPT_MAX_BYTES = 72

__all__ = ["BCRYPT_MAX_BYTES", "hash_password", "verify_password"]


def _encode(password: str) -> bytes:
    """把口令编码成 bcrypt 可接受的字节串，超长按 72 字节截断。

    截断发生在**字节**层面：一个中文字符占 3 字节，24 个汉字就到 72 字节了。
    切在多字节字符中间是安全的——bcrypt 只对字节做运算，不做解码。
    """
    return password.encode("utf-8")[:BCRYPT_MAX_BYTES]


def hash_password(password: str) -> str:
    """生成 bcrypt 哈希（str，可直接入库）。"""
    return bcrypt.hashpw(_encode(password), bcrypt.gensalt()).decode()


def verify_password(password: str, password_hash: str) -> bool:
    """校验口令。

    非法哈希格式、空哈希、超长口令一律返回 ``False`` 而不抛异常——
    调用方（登录端点）只需要"通过 / 不通过"这个二值结论，
    让格式错误以异常形式冒到 API 层只会变成 500。
    """
    if not password or not password_hash:
        return False
    try:
        return bcrypt.checkpw(_encode(password), password_hash.encode("utf-8"))
    except (ValueError, TypeError):
        return False
