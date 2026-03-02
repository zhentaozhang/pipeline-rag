"""配置基类与公共加载约定。"""

from pathlib import Path

_ENV_FILE = str(Path(__file__).resolve().parent.parent.parent / ".env")
