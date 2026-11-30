"""四色面板插件基类：统一 400×300 4 色索引 PNG 输出 + 内容哈希去重.

NOTE4C（SSD2683 四色）必须走 PNG 通道，调色板顺序 = 设备颜色码：
黑 0 / 白 1 / 黄 2 / 红 3
"""

import asyncio
import hashlib
import logging
import os
import sys
from typing import Optional

from PIL import Image

from .base import PluginBase, PluginOutput

logger = logging.getLogger(__name__)


class FourColorPanel(PluginBase):
    """子类只需实现 render_panel() 返回精确四色 RGB 图像。"""

    PANEL_SIZE = (400, 300)
    AUTO_REGISTER = False  # 基类不参与注册，仅子类暴露为插件

    def render_panel(self) -> Image.Image:  # pragma: no cover - 由子类实现
        raise NotImplementedError

    async def run(self, **kwargs) -> Optional[PluginOutput]:
        output_dir = kwargs.get("output_dir")
        basename = kwargs.get("basename", self.BASENAME)
        return await asyncio.to_thread(self._run_sync, output_dir, basename)

    def _run_sync(self, output_dir: Optional[str], basename: str) -> PluginOutput:
        os.makedirs(output_dir, exist_ok=True)
        try:
            image = self.render_panel()
            ok = True
        except Exception as exc:  # noqa: BLE001
            logger.warning("%s: 渲染失败（%s），使用错误占位页", self.name, exc)
            image = self.render_error_page(str(exc))
            ok = False

        image = image.convert("RGB")
        if image.size != self.PANEL_SIZE:
            image = image.resize(self.PANEL_SIZE, Image.LANCZOS)

        digest = hashlib.sha256(image.tobytes()).hexdigest()[:16]
        hash_file = os.path.join(output_dir, f"{basename}.hash")
        old = None
        if os.path.exists(hash_file):
            with open(hash_file) as f:
                old = f.read().strip()
        if old == digest:
            logger.info("%s: 内容未变化 (hash=%s)，跳过写入", self.name, digest)
            safe = os.path.basename(basename)
            return PluginOutput(
                monochrome_path=os.path.abspath(os.path.join(output_dir, f"{safe}.bmp")),
                grayscale_path=os.path.abspath(os.path.join(output_dir, f"{safe}.png")),
            )

        result = self.save_assets(image, output_dir, basename)
        with open(hash_file, "w") as f:
            f.write(digest)
        logger.info("%s: 资产已更新 (hash=%s)%s", self.name, digest, "" if ok else " [占位页]")
        return result

    def save_assets(self, image: Image.Image, output_dir: str, basename: str,
                    dither_mode=None) -> PluginOutput:
        """写 4 色索引 PNG（固件正路）+ 24-bit BMP 兜底。"""
        os.makedirs(output_dir, exist_ok=True)
        safe_name = os.path.basename(basename) or self.BASENAME
        bmp_path = os.path.abspath(os.path.join(output_dir, f"{safe_name}.bmp"))
        png_path = os.path.abspath(os.path.join(output_dir, f"{safe_name}.png"))

        # 先做调色板量化（PIL 文字有抗锯齿灰边，必须映射到四色，否则灰边会被判成黑而吃掉笔画）
        renderer_dir = os.getenv("NOTE4C_RENDERER_DIR") or os.path.abspath(
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "..", "renderer"))
        if renderer_dir not in sys.path:
            sys.path.insert(0, renderer_dir)
        import note4c_render as R
        image = R.quantize_bwry(image)

        image.save(bmp_path, format="BMP")

        palette = []
        for rgb in ((0, 0, 0), (255, 255, 255), (255, 255, 0), (255, 0, 0)):
            palette.extend(rgb)
        lut = {(0, 0, 0): 0, (255, 255, 255): 1, (255, 255, 0): 2, (255, 0, 0): 3}

        p = Image.new("P", image.size, 1)
        p.putpalette(palette + [0] * (768 - len(palette)))
        px = image.load()
        pp = p.load()
        for y in range(image.height):
            for x in range(image.width):
                rgb = px[x, y][:3]
                pp[x, y] = lut.get(rgb, 0)
        p.save(png_path, format="PNG", optimize=True)
        return PluginOutput(monochrome_path=bmp_path, grayscale_path=png_path)

    def render_error_page(self, reason: str) -> Image.Image:
        from PIL import ImageDraw
        import note4c_render as R

        img = Image.new("RGB", self.PANEL_SIZE, (255, 255, 255))
        d = ImageDraw.Draw(img)
        d.rectangle([0, 0, 400, 26], fill=(255, 0, 0))
        d.text((10, 5), self.get_display_name(), font=R.font(15, bold=True), fill=(255, 255, 255))
        d.rectangle([20, 100, 380, 200], outline=(255, 0, 0), width=3)
        d.text((40, 120), "数据获取失败", font=R.font(24, bold=True), fill=(255, 0, 0))
        d.text((40, 160), reason[:28], font=R.font(12, bold=True), fill=(0, 0, 0))
        return img

    # 放电曲线：官方参考固件二次拟合（LazyYoun zectrix-s3-epaper-4.2.cc@51812e4, MIT）
    # percent = (-v² + 9016v - 19189000) / 10000，v 单位 mV
    _REF_CURVE_A, _REF_CURVE_B, _REF_CURVE_C = -1, 9016, -19189000
    # 充电（CC/CV 端电压）曲线：同一容量下充电电压比开路电压高 0.1~0.2V，
    # 直接用放电曲线会把充电中的电池算高一档（3.83V 就报 62%）
    _CHARGE_CURVE = [(4.22, 100), (4.18, 95), (4.15, 88), (4.10, 80), (4.05, 72),
                     (4.00, 65), (3.95, 55), (3.90, 45), (3.85, 33), (3.80, 24),
                     (3.70, 12), (3.60, 5)]

    @classmethod
    def battery_pct(cls, voltage: float, charging: bool = False) -> float:
        """按充/放电状态选曲线换算电量百分比。

        电压法本身在充电瞬态会跳变：拔电时测得的是负载电压（低），
        插电瞬间变成充电端电压（高），中间差 0.3V 以上，属于物理现象而非数据错误。
        """
        if not charging:
            # 放电：直接用官方二次曲线，不再自造锚点
            mv = voltage * 1000.0
            pct = (cls._REF_CURVE_A * mv * mv + cls._REF_CURVE_B * mv +
                   cls._REF_CURVE_C) / 10000.0
            return round(max(0.0, min(100.0, pct)), 1)

        points = cls._CHARGE_CURVE
        if voltage >= points[0][0]:
            return 100.0
        if voltage <= points[-1][0]:
            return 0.0
        for (v1, p1), (v2, p2) in zip(points, points[1:]):
            if v2 <= voltage <= v1:
                ratio = (voltage - v2) / (v1 - v2)
                return round(p2 + ratio * (p1 - p2), 1)
        return 0.0

    @staticmethod
    def device_status():
        """读取设备最近一次上报的电量/RSSI。"""
        try:
            from .. import models, utils
            rows = models.get_battery_history(limit=1)
            if not rows:
                return None
            latest = rows[0]
            # 取最近 3 次采样均值，压掉 ±20mV 的测量抖动
            recent = rows[:3]
            avg_v = sum(float(r.voltage) for r in recent) / len(recent)
            charging, usb = False, False
            try:
                from ..services import state as _state
                power = _state.get_power_state()
                charging, usb = power.get('charging', False), power.get('usb', False)
            except Exception:  # noqa: BLE001
                pass
            # 已充满：插着线、固件已停充（battery-charging=0）、且电压在高位。
            # TRMNL 固件不上报 GPIO1 "充满" 信号，用这三个条件联合判定。
            full = bool(usb and not charging and avg_v >= 4.05)
            return {
                "battery_pct": FourColorPanel.battery_pct(avg_v, charging),
                "charging": charging,
                "full": full,
                "rssi": int(latest.rssi),
                "voltage": latest.voltage,
            }
        except Exception:  # noqa: BLE001
            return None
