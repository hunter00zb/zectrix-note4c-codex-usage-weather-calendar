"""便利贴面板（NOTE4C 四色，400×300）。

数据源：本机 JSON 存储（services/sticky_store.py），网页端 /web/sticky.html 编辑。
"""

import logging
import os
import sys

from PIL import Image

from .fourcolor_base import FourColorPanel

logger = logging.getLogger(__name__)

PROJECT_DIR = os.getenv("NOTE4C_RENDERER_DIR") or os.path.abspath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "..", "renderer"))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import note4c_render  # noqa: E402

from ..services import sticky_store  # noqa: E402


class StickyPanelPlugin(FourColorPanel):
    """便利贴面板：待办事项 + 紧急度配色。"""

    BASENAME = "sticky"
    OUTPUT_SUBDIR = "sticky"
    AUTO_REGISTER = True
    REGISTRY_ORDER = 40
    REFRESH_INTERVAL = 300
    DISPLAY_NAME = "便利贴"

    def render_panel(self) -> Image.Image:
        items = sticky_store.list_items()
        return note4c_render.draw_sticky(items, self.device_status())
