"""
管理 API — /manage/config/effective (生效配置导出)

运维排查"改了 .env 到底生不生效"的只读端点：返回扁平化的生效配置，
敏感字段（密钥/口令/令牌）只保留末 4 位。受 /manage/** 认证中间件 + get_current_user 审计保护。
"""

from __future__ import annotations

from typing import Any

import structlog
from fastapi import APIRouter, Depends

from app.api.admin_auth import get_current_user
from app.api.schemas.response import ApiEnvelope, ApiResponse
from app.config import get_settings
from app.config.effective import flatten_settings

logger = structlog.get_logger(__name__)

router: APIRouter = APIRouter()


@router.get(
    "/config/effective",
    summary="生效配置",
    description="返回扁平化的生效配置（敏感字段脱敏，只保留末 4 位），用于核对 .env 是否生效。",
    response_model=ApiEnvelope[Any],
)
async def config_effective(__: str = Depends(get_current_user)) -> dict:
    settings = get_settings()
    flat = flatten_settings(settings)
    logger.info("effective config exported", field_count=len(flat))
    return ApiResponse.ok(data={"config": flat})
