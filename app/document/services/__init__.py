"""文档域服务：切块策略、结构节点落库、文档画像、流水线任务日志与原件存储。

这 6 个文件原在 app/manage/service/，但 document/tasks/* 与 document/connectors/* 是
它们的真实消费方（流水线内部要写日志、落结构节点、抽画像、读策略、存原件），
于是 document 反向 import manage —— 下层依赖上层，还经由 tasks 把 celery_app 卷进环。
按「服务跟着领域走」归到文档域：manage 只剩管理端编排（document_service / scope /
metrics / admin_auth / document_access）。
"""
