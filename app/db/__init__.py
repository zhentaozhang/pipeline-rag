"""数据库访问层。

ORM 模型统一从 `app.db.models` 的具体子模块导入（例如
`from app.db.models.document import Document`），本包不再做聚合 re-export：
聚合会让"模型归属哪个子模块"不可见，也容易诱导 API 层绕过 repository 直接拿 ORM。
"""
