"""进程内事件总线：事件定义、发布与监听注册。"""

from app.eventbus.bus import EventBus, bus

__all__ = [
    "EventBus",
    "bus",
]
