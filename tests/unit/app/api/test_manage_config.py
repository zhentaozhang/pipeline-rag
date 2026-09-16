"""生效配置端点（B1-6）：只读导出 + 敏感字段脱敏。"""

from __future__ import annotations

import pytest

from app.api.manage_config import config_effective


@pytest.mark.asyncio
async def test_config_effective_returns_flat_redacted_config():
    resp = await config_effective(__="admin")
    assert resp["code"] == 0
    config = resp["data"]["config"]
    # 扁平化：rag 与 app 的叶子字段都在顶层键里
    assert config["rag.final_top_k"] == 16
    assert config["app.env"] in ("development", "production", "testing")
    # 敏感字段脱敏：llm.api_key 只保留末 4 位且不含完整前缀（若配置了明文 key）
    if config["llm.api_key"]:
        assert config["llm.api_key"].count("*") > 0
