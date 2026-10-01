"""ORM 声明式基类。

Base 单独成模块，是因为它是 9 个模型模块共同的元数据根：放在 session.py 里会让
「模型 → 会话/连接池」形成模块级环（models → session → schema → models）。
这里只放声明式基类，不碰配置、连接与建表逻辑。
"""

from __future__ import annotations

from sqlalchemy.orm import DeclarativeBase

__all__ = ["Base"]


class Base(DeclarativeBase):
    """所有 ORM 模型的基类"""
