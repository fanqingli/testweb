"""MiroSim 本地 Web 观察与操作界面模块（零外部依赖，仅用 Python 标准库）。"""

from mirosim.web.loader import discover_targets, load_personas_index, load_target_detail
from mirosim.web.server import create_server, serve

__all__ = [
    "discover_targets",
    "load_personas_index",
    "load_target_detail",
    "create_server",
    "serve",
]
