"""对象存储操作：上传原件、删除对象、拼接访问地址。"""

import re
import time
from dataclasses import dataclass

import structlog

from app.config import get_settings
from app.infra.minio import (
    bucket_exists,
    delete_object,
    upload_bytes,
)

logger = structlog.get_logger(__name__)
settings = get_settings()


@dataclass
class StoredObjectInfo:
    bucket_name: str
    object_name: str
    object_url: str


async def upload_original_file(
    document_id: str,
    original_file_name: str,
    file_bytes: bytes,
    content_type: str = "application/octet-stream",
    tenant_id: str = "default",
) -> StoredObjectInfo:
    """上传原始文档，返回存储信息。

    非 default 租户的对象落在 ``{prefix}/{tenant_id}/...`` 下；default 保持
    历史路径不变，避免已有对象与测试路径失效。
    """
    object_prefix = getattr(settings.minio, "object_prefix", "documents")
    if tenant_id and tenant_id != "default":
        object_prefix = f"{object_prefix}/{tenant_id}"
    safe_filename = re.sub(r"[^\w\-.]", "_", original_file_name)
    object_name = f"{object_prefix}/{document_id}/{int(time.time() * 1000)}-{safe_filename}"
    await upload_bytes(object_name, file_bytes, content_type)
    object_url = _build_object_url(object_name)
    logger.info("original file uploaded", document_id=document_id, object_name=object_name)
    return StoredObjectInfo(
        bucket_name=settings.minio.bucket,
        object_name=object_name,
        object_url=object_url,
    )


async def delete_objects(object_name_list: list[str]) -> None:
    """按对象名列表逐个删除"""
    if not object_name_list:
        return
    valid_names = [n.strip() for n in object_name_list if n and n.strip()]
    if not valid_names:
        return
    if not await bucket_exists(settings.minio.bucket):
        return
    # delete_object 本身已是 async 且内部用 to_thread 包裹阻塞调用；
    # 早前写成 asyncio.to_thread(delete_object, ...) 会把协程对象丢进线程池，
    # 返回值被丢弃 → 删除静默不生效（mypy unused-coroutine 已捕获）。
    for object_name in valid_names:
        await delete_object(object_name)


def _build_object_url(object_name: str) -> str:
    endpoint = settings.minio.endpoint
    if endpoint.endswith("/"):
        endpoint = endpoint[:-1]
    return f"{endpoint}/{settings.minio.bucket}/{object_name}"
