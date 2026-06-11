"""MinIO 对象存储客户端"""

import asyncio

import structlog
from minio import Minio

from app.config import get_settings
from app.config.access import cfg
from app.infra.circuit_breaker import CircuitBreakerConfig, CircuitBreakerRegistry

logger = structlog.get_logger(__name__)
settings = get_settings()

_client: Minio | None = None
_minio_breaker = CircuitBreakerRegistry.get_or_register(
    "minio",
    CircuitBreakerConfig(
        name="minio",
        failure_threshold=3,
        recovery_timeout=15.0,
        timeout=settings.circuit_breaker.default_timeout,
    ),
)


def init_minio() -> None:
    """在 lifespan 启动时调用，初始化 MinIO 客户端并确保 Bucket 存在"""
    global _client
    _client = Minio(
        endpoint=settings.minio.endpoint,
        access_key=settings.minio.access_key,
        secret_key=settings.minio.secret_key,
        secure=settings.minio.secure,
    )
    bucket = settings.minio.bucket
    if not _client.bucket_exists(bucket):
        _client.make_bucket(bucket)
        logger.info("minio bucket created", bucket=bucket)
    else:
        logger.info("minio bucket exists", bucket=bucket)


def close_minio() -> None:
    """lifespan 关闭时调用（MinIO SDK 无需显式关闭）"""
    global _client
    _client = None


def get_minio() -> Minio:
    if _client is None:
        raise RuntimeError("MinIO not initialized. Call init_minio() first.")
    return _client


async def bucket_exists(bucket_name: str) -> bool:
    client = get_minio()
    async with _minio_breaker:
        return await asyncio.to_thread(client.bucket_exists, bucket_name)
    return False


async def upload_bytes(
    object_name: str, data: bytes, content_type: str = "application/octet-stream"
) -> str:
    """上传字节数据到 MinIO"""
    import io

    client = get_minio()
    data_stream = io.BytesIO(data)
    length = len(data)

    def _do_upload():
        client.put_object(
            bucket_name=settings.minio.bucket,
            object_name=object_name,
            data=data_stream,
            length=length,
            content_type=content_type or "application/octet-stream",
        )

    async with _minio_breaker:
        await asyncio.to_thread(_do_upload)
    logger.info("bytes uploaded to minio", object_name=object_name)
    return object_name


async def upload_file(
    object_name: str, file_path: str, content_type: str = "application/octet-stream"
) -> str:
    """上传文件到 MinIO，返回 object_name"""
    client = get_minio()
    async with _minio_breaker:
        await asyncio.to_thread(
            client.fput_object,
            bucket_name=settings.minio.bucket,
            object_name=object_name,
            file_path=file_path,
            content_type=content_type,
        )
    logger.info("file uploaded to minio", object_name=object_name)
    return object_name


def parsed_text_object_name(doc_id: str) -> str:
    """解析文本的对象键：`{parsed_text_prefix}/{doc_id}/parsed.txt`。

    存在的理由：`MINIO_PARSED_TEXT_PREFIX` 一直声明但零读取——4 处拼接点
    各自写死 `f"{doc_id}/parsed.txt"`，且都**漏了前缀**，落到了 bucket 根目录
    下（与 `object_prefix`="rag/document" 的原始文件分居两处，运维按前缀
    清理存储时会漏掉解析文本）。这里统一收口，读写两侧必须都走本函数，
    否则老对象读不到、新对象写不进。
    """
    # strip() 先吃掉空白再 strip("/")：只 strip("/") 时 "   " 会残留成 "   "，
    # 拼出 "   /doc/parsed.txt" 这种既不是根目录也不是前缀的怪键
    # cfg()：settings 缺该字段时（老配置/测试替身）回落 Settings 声明值 rag/parsed-text
    prefix = (cfg(settings, "minio", "parsed_text_prefix") or "").strip().strip("/")
    base = f"{prefix}/" if prefix else ""
    return f"{base}{doc_id}/parsed.txt"


def legacy_parsed_text_object_name(doc_id: str) -> str:
    """历史对象键：`{doc_id}/parsed.txt`（落在 bucket 根，无前缀）。

    2026-11 之前的 4 处拼接点都写死了这个形式，线上 bucket 里已经有一批
    这样的对象。改前缀不能只改写侧，读侧必须保留回退，否则老文档画像、
    重新生成画像、批量重生成会全部报"对象不存在"。
    """
    return f"{doc_id}/parsed.txt"


async def download_parsed_text(doc_id: str) -> bytes:
    """读取解析文本：先按配置前缀取，未命中回退历史无前缀键。

    回退只在"对象不存在"（S3 NoSuchKey / FileNotFoundError）时触发；网络、
    鉴权、熔断等其他异常照常抛出——把"老对象"和"存储挂了"区分开，避免后者
    被静默当成空文本、进而把画像生成标成 skipped。
    """
    primary = parsed_text_object_name(doc_id)
    try:
        return await download_bytes(primary)
    except Exception as exc:
        legacy = legacy_parsed_text_object_name(doc_id)
        if legacy == primary or not _is_object_missing(exc):
            raise
        logger.info("parsed_text_prefix_miss", doc_id=doc_id, key=primary, fallback=legacy)
        return await download_bytes(legacy)


def _is_object_missing(exc: BaseException) -> bool:
    """判断异常是否表示"对象不存在"（可安全回退到另一种键形式）。"""
    if isinstance(exc, FileNotFoundError):
        return True
    # minio.error.S3Error 带 code 属性；NoSuchKey / NoSuchObject 才是真的不存在
    return getattr(exc, "code", None) in {"NoSuchKey", "NoSuchObject", "NoSuchBucket"}


async def download_bytes(object_name: str) -> bytes:
    """下载对象原始字节"""
    client = get_minio()

    def _do_download():
        response = client.get_object(settings.minio.bucket, object_name)
        data = response.read()
        response.close()
        return data

    try:
        async with _minio_breaker:
            # asyncio.to_thread 在本 typeshed 版本下推断为 Any，显式标注收敛返回类型
            data: bytes = await asyncio.to_thread(_do_download)
    except Exception as e:
        logger.error(
            "minio download_bytes failed", object_name=object_name, error=str(e), exc_info=True
        )
        raise
    return data


async def delete_object(object_name: str) -> None:
    """删除单个对象"""
    client = get_minio()
    async with _minio_breaker:
        await asyncio.to_thread(client.remove_object, settings.minio.bucket, object_name)
    logger.info("minio object deleted", object_name=object_name)


async def delete_objects(prefix: str) -> None:
    """批量删除前缀匹配的对象"""
    client = get_minio()
    from minio.deleteobjects import DeleteObject

    def _do_delete() -> None:
        objects_to_delete = client.list_objects(
            settings.minio.bucket, prefix=prefix, recursive=True
        )
        delete_obj_list = [DeleteObject(obj.object_name) for obj in objects_to_delete]

        if delete_obj_list:
            errors = client.remove_objects(settings.minio.bucket, delete_obj_list)
            for error in errors:
                logger.error("minio delete_objects error", error=error)
            logger.info("minio objects deleted", prefix=prefix, count=len(delete_obj_list))

    async with _minio_breaker:
        await asyncio.to_thread(_do_delete)
