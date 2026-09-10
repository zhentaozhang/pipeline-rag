"""B4-4 契约测试：清理死枚举后，存活值的编码与展示映射必须保持不变。

清理结论（grep 属性/字符串/数值三种引用 + 前端 + 文档交叉验证）：
- 删除 DocumentTaskStageEnum.STRATEGY_CONFIRM(4) / CHUNK_POST_PROCESS(6)：全仓无产出点
  也无读取点（stage 落库只写 1/2/3/5/7/8），显式编号 ⇒ 删除不重排。
- 保留 DocumentTaskStatusEnum.CANCELED(5)：无产出点，但 app/api/manage_document.py
  会 DocumentTaskStatusEnum(t.task_status) 从 DB 值动态构造 ⇒ 删了历史行会 500。
- 保留 DocumentStrategyStatusEnum.EXPIRED(4)：无产出点，但被展示映射读取。
"""

from __future__ import annotations

from app.api import manage_document as doc_api
from app.common.enums import (
    DocumentIndexStatusEnum,
    DocumentStrategyStatusEnum,
    DocumentTaskStageEnum,
    DocumentTaskStatusEnum,
)

# DB 已落库的 stage 编号（历史数据契约）：删死值不得连带重排
LIVE_STAGE_CODES = {
    "FILE_UPLOAD": 1,
    "CONTENT_PARSE": 2,
    "STRATEGY_ROUTE": 3,
    "CHUNK_EXECUTE": 5,
    "VECTORIZE": 7,
    "STORE_COMPLETE": 8,
}


def test_live_stage_codes_unchanged() -> None:
    assert {member.name: int(member) for member in DocumentTaskStageEnum} == LIVE_STAGE_CODES


def test_dead_task_stages_removed() -> None:
    for name in ("STRATEGY_CONFIRM", "CHUNK_POST_PROCESS"):
        assert not hasattr(DocumentTaskStageEnum, name)


def test_canceled_task_status_still_constructible_from_db_value() -> None:
    """CANCELED(5) 虽无产出点，但 API 用 DB 值动态构造枚举 ⇒ 必须可构造"""
    assert DocumentTaskStatusEnum(5) is DocumentTaskStatusEnum.CANCELED


def test_strategy_status_display_map_covers_every_member() -> None:
    """EXPIRED(4) 未产出但被展示映射读取：成员与映射必须同步，防误删/漏映射"""
    for member in DocumentStrategyStatusEnum:
        assert member in doc_api._STRATEGY_STATUS_NAMES


def test_index_status_display_map_covers_every_member() -> None:
    for member in DocumentIndexStatusEnum:
        assert member in doc_api._INDEX_STATUS_NAMES
