"""JEV 判定微服务（独立部署，不在主应用的 import 路径里）。

这里存在 `__init__.py` 的唯一原因是让 `mypy jev_service` 能把它识别成一个包：
没有它时，`mypy jev_service` 会把同一文件同时当成顶层模块 `prompt_budget` 与
`jev_service.prompt_budget`，报 "Source file found twice under different module names"。
运行期不改变任何行为（容器里 `uvicorn server:app` 仍从 `/app` 直接导入）。
"""
