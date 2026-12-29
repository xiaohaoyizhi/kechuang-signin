# -*- coding: utf-8 -*-
"""屏幕截图工具：优先 mss，后备 PIL.ImageGrab"""
import io
import base64

try:
    import mss
    _HAS_MSS = True
except Exception:
    _HAS_MSS = False

from PIL import Image


def _resize_if_needed(img, max_width):
    w, h = img.size
    if w > max_width:
        ratio = max_width / w
        # 双线性比 LANCZOS 快数倍，画质差异在监控流中可忽略
        img = img.resize((max_width, int(h * ratio)), Image.BILINEAR)
    return img


def grab_screen_base64(max_width, quality):
    """抓取主屏幕并返回 JPEG base64 字符串"""
    if _HAS_MSS:
        with mss.mss() as sct:
            monitor = sct.monitors[1]  # 1 = 主屏
            shot = sct.grab(monitor)
            img = Image.frombytes("RGB", shot.size, shot.rgb)
    else:
        from PIL import ImageGrab
        img = ImageGrab.grab()
    img = _resize_if_needed(img, max_width)
    if img.mode != "RGB":
        img = img.convert("RGB")
    buf = io.BytesIO()
    # optimize=True 会做 Huffman 表优化，明显增加 CPU，监控流不需要
    img.save(buf, format="JPEG", quality=quality)
    return base64.b64encode(buf.getvalue()).decode("ascii")
