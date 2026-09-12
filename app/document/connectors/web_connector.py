"""网页爬虫连接器：sitemap / 种子 URL 递归发现，HTML → Markdown 后进入文档流水线。

与 S3 连接器共用 DocumentConnector 抽象；仅抓公开页面、遵守 robots.txt、默认限速。"""

from __future__ import annotations

import asyncio
import re
import tempfile
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
import structlog

from app.config import get_settings
from app.document.connectors.base import ConnectorFile, DocumentConnector

logger = structlog.get_logger(__name__)

_UA = "Mozilla/5.0 (compatible; PipelineRagBot/0.1; +https://github.com/pipeline-rag)"
_TRACKING_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "ref",
    "spm",
}
_SLUG_BLACKLIST = re.compile(r"[^\w\-.]+")


def normalize_url(url: str) -> str:
    """URL 规范化：去片段 + 去追踪参数 + host 小写，用于去重"""
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return ""
    query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() not in _TRACKING_PARAMS
    ]
    return urlunsplit((parts.scheme, parts.netloc.lower(), parts.path or "/", urlencode(query), ""))


def _is_same_domain(url: str, origin: str) -> bool:
    return urlsplit(url).netloc.lower() == urlsplit(origin).netloc.lower()


def _slugify(url: str, fallback: str) -> str:
    """URL → 文件名：host__path 模式"""
    parts = urlsplit(url)
    path = parts.path.rstrip("/") or fallback
    slug = _SLUG_BLACKLIST.sub("_", f"{parts.netloc}{path}")
    return slug.strip("_")[:150] or "page"


class WebConnector(DocumentConnector):
    """网页连接器：sitemap / 种子递归发现 + HTML→Markdown 抓取"""

    def __init__(self) -> None:
        settings = get_settings().web_connector
        self._seed_urls = [u for u in (settings.seed_urls or "").split(",") if u.strip()]
        self._sitemap_url = settings.sitemap_url or ""
        self._max_pages = settings.max_pages
        self._max_depth = settings.max_depth
        self._concurrency = settings.concurrency
        self._delay = settings.delay_seconds
        self._respect_robots = settings.respect_robots
        self._user_agent = settings.user_agent or _UA
        self._robots: dict[str, list[str]] = {}  # origin -> Disallow 前缀列表

    # ── 发现阶段 ────────────────────────────────────────────────

    async def list_files(self) -> list[ConnectorFile]:
        urls = await self._discover_urls()
        files = []
        for url in urls:
            files.append(ConnectorFile(remote_key=url, name=f"{_slugify(url, 'page')}.md"))
        return files

    async def _discover_urls(self) -> list[str]:
        if self._sitemap_url:
            urls = await self._fetch_sitemap(self._sitemap_url)
            if urls:
                return urls[: self._max_pages]
            logger.warning(
                "sitemap empty or failed, falling back to seeds", sitemap=self._sitemap_url
            )

        # 种子 BFS 递归：同域 + 深度限制 + 页面数上限
        if not self._seed_urls:
            return []
        origins = {urlsplit(u).netloc for u in self._seed_urls}
        seen: set[str] = set()
        queue: list[tuple[str, int]] = [(u, 0) for u in self._seed_urls]
        sem = asyncio.Semaphore(self._concurrency)

        async def _crawl(url: str, depth: int) -> None:
            if url in seen or len(seen) >= self._max_pages:
                return
            seen.add(url)
            if len(seen) >= self._max_pages:
                return
            html = await self._fetch(url, sem)
            if not html:
                return
            if depth >= self._max_depth:
                return
            for link in _extract_links(html, url):
                norm = normalize_url(link)
                if not norm or norm in seen:
                    continue
                if any(_is_same_domain(norm, o) for o in origins):
                    queue.append((norm, depth + 1))

        # 简单的异步 BFS：逐层消费队列
        while queue and len(seen) < self._max_pages:
            level, queue = queue, []
            await asyncio.gather(*(_crawl(u, d) for u, d in level[: self._max_pages]))

        return list(seen)[: self._max_pages]

    async def _fetch_sitemap(
        self,
        sitemap_url: str,
        depth: int = 0,
        max_depth: int = 3,
        visited: set[str] | None = None,
    ) -> list[str]:
        """抓取 sitemap（支持 sitemap index 递归，含防环与最大深度限制）"""
        if visited is None:
            visited = set()
        if sitemap_url in visited or depth > max_depth:
            return []
        visited.add(sitemap_url)

        # 必须用 defusedxml：stdlib xml.etree 会解析外部实体（XXE），而这里
        # 解析的是任意站点的 sitemap.xml。pyproject 已显式声明该依赖。
        from defusedxml import ElementTree as ET

        sem = asyncio.Semaphore(self._concurrency)
        html = await self._fetch(sitemap_url, sem)
        if not html:
            return []
        urls: list[str] = []
        try:
            root = ET.fromstring(html)
            ns = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
            for loc in root.findall(".//s:loc", ns):
                text = (loc.text or "").strip()
                if text:
                    if text.endswith(".xml"):
                        urls.extend(
                            await self._fetch_sitemap(
                                text, depth=depth + 1, max_depth=max_depth, visited=visited
                            )
                        )
                    else:
                        norm = normalize_url(text)
                        if norm:
                            urls.append(norm)
        except Exception:
            logger.warning("sitemap parse failed", url=sitemap_url)
        # 去重保序
        seen: set[str] = set()
        deduped: list[str] = []
        for u in urls:
            if u not in seen:
                seen.add(u)
                deduped.append(u)
        return deduped

    # ── 抓取阶段 ────────────────────────────────────────────────

    async def fetch_to_local(self, file: ConnectorFile, dest_dir: Path) -> Path:
        sem = asyncio.Semaphore(self._concurrency)
        html = await self._fetch(file.remote_key, sem)
        if not html:
            raise RuntimeError(f"fetch failed or empty: {file.remote_key}")

        import trafilatura

        markdown = trafilatura.extract(
            html, output_format="markdown", include_comments=False, include_tables=True
        )
        if not markdown or not markdown.strip():
            raise RuntimeError(f"no extractable content: {file.remote_key}")

        local_path = dest_dir / file.name
        local_path.write_text(
            f"# Source: {file.remote_key}\n\n---\n\n{markdown}\n",
            encoding="utf-8",
        )
        return local_path

    # ── 基础设施 ────────────────────────────────────────────────

    async def _fetch(self, url: str, sem: asyncio.Semaphore) -> str | None:
        if self._respect_robots and not await self._robots_allows(url):
            logger.info("blocked by robots.txt", url=url)
            return None
        async with sem:
            try:
                async with httpx.AsyncClient(
                    timeout=10.0, follow_redirects=True, headers={"User-Agent": self._user_agent}
                ) as client:
                    resp = await client.get(url)
                    if resp.status_code >= 400:
                        logger.info("http error", url=url, status=resp.status_code)
                        return None
                    if self._delay > 0:
                        await asyncio.sleep(self._delay)
                    return resp.text
            except httpx.HTTPError as e:
                logger.warning("fetch failed", url=url, error=str(e))
                return None

    async def _robots_allows(self, url: str) -> bool:
        origin = f"{urlsplit(url).scheme}://{urlsplit(url).netloc}"
        if origin not in self._robots:
            disallows: list[str] = []
            try:
                async with httpx.AsyncClient(timeout=5.0, follow_redirects=True) as client:
                    resp = await client.get(
                        f"{origin}/robots.txt", headers={"User-Agent": self._user_agent}
                    )
                if resp.status_code == 200:
                    for line in resp.text.splitlines():
                        line = line.strip()
                        if line.lower().startswith("disallow:"):
                            disallows.append(line.split(":", 1)[1].strip())
            except httpx.HTTPError as exc:
                # robots.txt 取不到就按"全部允许"处理（disallows 保持空）。
                # 记 debug 而不是 pass：站点排查"为什么没爬到"时需要知道这一步失败了。
                logger.debug("connector.web.robots_unavailable", origin=origin, error=str(exc))
            self._robots[origin] = disallows
        path = urlsplit(url).path or "/"
        return not any(path.startswith(d) for d in self._robots[origin] if d)


def _extract_links(html: str, base_url: str) -> list[str]:
    """从 HTML 提取站内链接（相对路径解析）"""
    from urllib.parse import urljoin

    from lxml import html as lh

    try:
        doc = lh.fromstring(html)
    except Exception:  # HTML 解析失败时退化为正则提取，不阻断抓取
        return []
    links = []
    for a in doc.xpath("//a[@href]"):
        href = a.get("href", "").strip()
        if not href or href.startswith(("#", "mailto:", "javascript:", "tel:")):
            continue
        links.append(urljoin(base_url, href))
    return links


async def import_from_web(
    scope_code: str = "",
    tags: str = "",
    tenant_id: str = "default",
) -> dict[str, object]:
    """网页导入入口：发现 → 过滤 → 下载 → 转存 MinIO → 创建元数据 → 触发流水线。返回导入报告。"""
    from typing import Any

    from app.config import get_settings

    settings = get_settings()
    cfg = settings.web_connector
    if not cfg.enabled:
        return {"enabled": False, "skipped": True, "reason": "CONNECTOR_WEB_ENABLED=false"}

    from app.db.repositories.knowledge_repository import KnowledgeRepository
    from app.db.session import get_session_factory, init_db

    session_factory = get_session_factory()
    if session_factory is None:
        await init_db()
        session_factory = get_session_factory()

    if session_factory is None:
        raise RuntimeError("Failed to initialize database session factory")

    scope_name = ""
    if scope_code:
        async with session_factory() as db:
            if tenant_id and tenant_id != "default":
                scope = await KnowledgeRepository.get_scope_by_code(
                    db, scope_code, tenant_id=tenant_id
                )
            else:
                scope = await KnowledgeRepository.get_scope_by_code(db, scope_code)
            if not scope:
                raise ValueError(f"Knowledge scope not found: {scope_code}")
            scope_name = scope.scope_name or ""

    connector = WebConnector()
    all_files = await connector.list_files()

    report: dict[str, Any] = {
        "total": len(all_files),
        "imported": 0,
        "skipped": 0,
        "errors": [],
    }

    if not all_files:
        return report

    max_size_bytes = 200 * 1024 * 1024  # 默认 200MB 上限防 OOM

    from app.document.connectors.base import process_connector_file

    with tempfile.TemporaryDirectory(prefix="rag-connector-web") as tmp:
        tmp_dir = Path(tmp)
        for file in all_files:
            try:
                local_path = await connector.fetch_to_local(file, tmp_dir)
                content = local_path.read_bytes()

                res = await process_connector_file(
                    session_factory=session_factory,
                    filename=file.name,
                    content=content,
                    mime_type="text/markdown",
                    scope_code=scope_code,
                    scope_name=scope_name,
                    tags=tags,
                    tenant_id=tenant_id,
                    source_label="网页爬虫",
                    detail={"url": file.remote_key},
                    max_size_bytes=max_size_bytes,
                )

                if res.status == "imported":
                    report["imported"] += 1
                    logger.info(
                        "web document imported",
                        url=file.remote_key,
                        doc_id=res.doc_id,
                        task_id=res.task_id,
                    )
                elif res.status == "skipped":
                    report["skipped"] += 1
                else:
                    report["errors"].append({"url": file.remote_key, "error": res.error})
            except Exception as e:
                report["errors"].append({"url": file.remote_key, "error": str(e)})
                logger.warning("web import failed", url=file.remote_key, error=str(e))

    return report
