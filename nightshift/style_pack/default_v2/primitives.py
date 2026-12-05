"""default_v2 四类视觉原语：fade / morph_text / camera_dolly / parallax_layers。"""
import math

from PIL import Image

from .camera import camera_dolly
from .palette import BG, DIM, F_SUB, F_TAG, LINE, W, H, font


def ease(p):
    """作用：smoothstep 缓动，p∈[0,1]。"""
    p = max(0.0, min(1.0, p))
    return p * p * (3 - 2 * p)


def fade_in(p, start=0.0, dur=0.18):
    """作用：淡入系数 0→1。start 起始进度，dur 持续进度（均∈[0,1]）。"""
    return ease((p - start) / dur)


def fade_out(p, start=0.82, dur=0.18):
    """作用：淡出系数 1→0。"""
    return 1.0 - ease((p - start) / dur)


def window_alpha(p, fin=0.15, fout=0.85):
    """作用：镜头级淡入淡出包络，避免硬切。"""
    return max(0.0, min(fade_in(p, 0.0, fin), 1.0 - fade_out(p, fout, 1.0 - fout)))


def apply_alpha(base, layer, alpha):
    """作用：把 RGBA 图层以 alpha 系数叠加到基图，返回新图。"""
    if alpha <= 0:
        return base
    a = layer.getchannel("A").point(lambda v: int(v * alpha))
    lay = layer.copy()
    lay.putalpha(a)
    return Image.alpha_composite(base.convert("RGBA"), lay)


def _blend(c0, c1, t):
    return tuple(int(a + (b - a) * t) for a, b in zip(c0, c1))


def morph_text(draw, xy, old, new, p, f_old=None, f_new=None,
               c_old=DIM, c_new=LINE, split=0.5, dur=0.25):
    """作用：文字形变——旧词淡出、新词淡入并轻微上移，用于「抽象→具象」转场。"""
    f_old, f_new = f_old or F_SUB, f_new or F_SUB
    if p < split:
        a = 1.0 - ease((p - (split - dur)) / dur) if p > split - dur else 1.0
        col = _blend(BG, c_old, max(0.0, a))
        draw.text(xy, old, font=f_old, fill=col[:3])
    else:
        a = ease((p - split) / dur)
        x, y = xy
        draw.text((x, y - int(10 * (1 - a))), new, font=f_new,
                  fill=_blend(BG, c_new, max(0.0, a))[:3])


def morph_number(draw, xy, value, p, target, f=None, color=LINE, label=""):
    """作用：数字滚动（1→target），带计数感；p∈[0,1]。"""
    f = f or F_SUB
    n = max(0, min(target, int(ease(p) * target)))
    txt = f"{n}{label}"
    draw.text(xy, txt, font=f, fill=color)


def parallax_layers(cam, p, layers, speeds=(0.15, 0.45, 1.0)):
    """作用：多层视差。layers=[draw_fn(layer_img, cam_layer, p), ...] 由远到近。"""
    import copy
    base = Image.new("RGBA", (cam.w, cam.h), BG + (255,))
    for depth, (fn, spd) in enumerate(zip(layers, speeds)):
        sub = copy.copy(cam)
        sub.pan_x = cam.pan_x * spd
        sub.pan_y = cam.pan_y * spd
        sub.zoom = 1.0 + (cam.zoom - 1.0) * spd
        lay = Image.new("RGBA", (cam.w, cam.h), (0, 0, 0, 0))
        fn(lay, sub, p)
        base = Image.alpha_composite(base, lay)
    return base


def glow_dot(draw, xy, r, color, rings=2):
    """作用：信息素光点——小核心 + 紧凑光晕。"""
    x, y = xy
    for i in range(rings, 0, -1):
        a = int(45 * (1 - i / (rings + 1)))
        rr = r + i * 2
        draw.ellipse([x - rr, y - rr, x + rr, y + rr], fill=color[:3] + (a,))
    draw.ellipse([x - r, y - r, x + r, y + r], fill=color)


def dashed_line(draw, pts, color, width=2, dash=12, gap=8):
    """作用：虚线段（用于辅助线/路径对比），端点闭合。"""
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        dx, dy = x1 - x0, y1 - y0
        length = math.hypot(dx, dy)
        if length == 0:
            continue
        ux, uy = dx / length, dy / length
        d = 0.0
        while d < length:
            e = min(length, d + dash)
            draw.line([x0 + ux * d, y0 + uy * d, x0 + ux * e, y0 + uy * e],
                      fill=color, width=width)
            d += dash + gap


def arrow_head(draw, tip, direction, color, size=10):
    """作用：在路径端点画箭头，尺寸随相机缩放传入。"""
    import math
    x, y = tip
    ang = math.atan2(direction[1], direction[0])
    for off in (2.6, -2.6):
        draw.line([x, y,
                   x - size * math.cos(ang + off), y - size * math.sin(ang + off)],
                  fill=color, width=2)


def caption_anchor(w=W, h=H):
    """作用：返回字幕区左上锚点与最大宽度，供确定性排版复用。"""
    from .palette import SAFE_L, SAFE_R, CAPTION_BOTTOM, F_CAP
    return SAFE_L, h - CAPTION_BOTTOM - F_CAP.size, w - SAFE_L - SAFE_R