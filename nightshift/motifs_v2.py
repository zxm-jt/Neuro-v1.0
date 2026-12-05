"""motifs_v2 —— default_v2 母题绘制库（22 镜头显式母题的实现）。"""
import math
import re

from .style_pack.default_v2 import palette as P
from .style_pack.default_v2.primitives import (
    arrow_head, dashed_line, ease, fade_in, glow_dot, morph_number, morph_text,
)

def _tag(draw, cam, text, wx, wy, color=None, size="tag"):
    f = {"tag": P.F_TAG, "body": P.F_BODY, "sub": P.F_SUB, "title": P.F_TITLE}[size]
    draw.text(cam.project(wx, wy), text, font=f, fill=color or P.LINE)


def _ant(draw, cam, x, y, color=P.LINE, r=2.2, angle=0.0):
    """作用：画一只小蚂蚁（头/胸/腹三节 + 触角 + 三条腿），半径默认 2.2px。"""
    import math
    px, py = cam.project(x, y)
    r = max(1, cam.scale(r))
    ca, sa = math.cos(angle), math.sin(angle)
    def P(dx, dy):
        return (int(px + dx * ca - dy * sa), int(py + dx * sa + dy * ca))
    for dx, rr, a in ((-r*1.6, r*0.85, 0.85), (0, r*0.62, 1.0), (r*1.4, r*0.72, 0.9)):
        cx, cy = P(dx, 0)
        col = color[:3] + (int(color[3] * a),) if len(color) == 4 else color
        draw.ellipse([cx - rr, cy - rr, cx + rr, cy + rr], fill=col)
    if r >= 2:
        for s in (-1, 1):
            draw.line([P(r*1.4, 0), P(r*2.4, s*r*1.1)], fill=color[:3] + (150,), width=1)
        for s in (-1, 1):
            for k, dx in enumerate((-r*0.9, 0, r*0.9)):
                draw.line([P(dx, 0), P(dx - r*0.4, s*r*1.8)], fill=color[:3] + (110,), width=1)


def _bridge(draw, cam, x0, y0, x1, y1, color=P.DIM, width=4, sag=0.12):
    """作用：桥面曲线（二次贝塞尔自然下垂），端点吸附世界坐标，无断连。"""
    from .style_pack.default_v2.curves import quad, smooth_path
    dx, dy = x1 - x0, y1 - y0
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2 + max(12, abs(dx) * sag)
    pts = quad((x0, y0), (cx, cy), (x1, y1), steps=20)
    smooth_path(draw, pts, color, cam.scale(width), cam)


def _curve_path(draw, cam, pts, color=P.DIM, width=3):
    """作用：用 Catmull-Rom 把途经点连成光滑曲线（替代折线）。"""
    from .style_pack.default_v2.curves import catmull_rom, smooth_path
    smooth_path(draw, catmull_rom(pts, samples=6), color, cam.scale(width), cam)


def _beats_at(spec, p):
    """作用：返回当前 p 所处 beat 与其区间进度，供母题做分阶段动画。"""
    if not spec or not spec.get("beats"):
        return 0, p
    bs = spec["beats"]
    idx = 0
    for i, (at, _) in enumerate(bs):
        if p >= at:
            idx = i
    start = bs[idx][0]
    end = bs[idx + 1][0] if idx + 1 < len(bs) else 1.0
    return idx, max(0.0, min(1.0, (p - start) / max(0.001, end - start)))


def draw_ant_at_fork(draw, cam, p, scene, spec):
    idx, bp = _beats_at(spec, p)
    a = fade_in(p, 0.0, 0.12)
    root = (250, 470)
    fork = (430, 330)
    _bridge(draw, cam, root[0], root[1], fork[0], fork[1], P.LINE, 4)
    _bridge(draw, cam, fork[0], fork[1], 620, 220, P.LINE, 4)
    _bridge(draw, cam, fork[0], fork[1], 620, 430, P.LINE, 4)
    _ant(draw, cam, 350, 400, P.LINE, 6)
    num_xy = (880, 190)
    if idx >= 1:
        f = P.font(int(min(120, 100 * cam.zoom)))
        draw.text(num_xy, "18", font=f, fill=P.AMBER[:3] + (int(160 * a),))
    if idx >= 2:
        blink = 1 if int(p * P.FPS) % 8 < 5 else 0
        f = P.font(int(min(120, 100 * cam.zoom)))
        draw.text(num_xy, "18", font=f, fill=P.AMBER if blink else P.DIM)


def draw_bridge_compare(draw, cam, p, scene, spec):
    idx, bp = _beats_at(spec, p)
    for x, label in ((140, "蚁巢"), (1140, "食物")):
        px, py = cam.project(x, 180)
        r = cam.scale(48)
        draw.ellipse([px - r, py - r, px + r, py + r], outline=P.LINE, width=3)
        _tag(draw, cam, label, x - 20, 240)
    _bridge(draw, cam, 160, 380, 720, 380, P.GREEN, 4, sag=0.06)
    _bridge(draw, cam, 160, 560, 1120, 560, P.AMBER, 4, sag=0.12)
    _tag(draw, cam, "短桥", 360, 330, P.GREEN)
    _tag(draw, cam, "长桥", 600, 510, P.AMBER)
    if scene["id"] == "sc18":
        n = min(18, int(ease(p) * 18))
        for i in range(n):
            x = 200 + i * 50
            glow_dot(draw, cam.project(x, 380), cam.scale(5), P.GREEN)
            glow_dot(draw, cam.project(x, 560), cam.scale(3), P.DIM)
        if idx >= 2:
            draw.line([cam.project(160, 380), cam.project(1120, 380)],
                      fill=P.GREEN[:3] + (120,), width=cam.scale(10))
    else:
        q = p
        x = 160 + 960 * q
        arrow_head(draw, cam.project(x, 380), (1, 0), P.GREEN, cam.scale(10))
        arrow_head(draw, cam.project(x, 560), (1, 0), P.AMBER, cam.scale(10))


def draw_single_ant_trail(draw, cam, p, scene, spec):
    idx, bp = _beats_at(spec, p)
    n = 44
    for i in range(n):
        q = max(0.0, p * 1.1 - i * 0.02)
        if q <= 0:
            continue
        fade = 1.0 - i / n
        x = 120 + 1000 * q
        y = 360 + 60 * math.sin(q * 5)
        glow_dot(draw, cam.project(x, y), cam.scale(3 + 4 * fade),
                 P.AMBER[:3] + (int(200 * fade),))
    hx = 120 + 1000 * min(1, p * 1.1)
    hy = 360 + 60 * math.sin(min(1, p * 1.1) * 5)
    _ant(draw, cam, hx, hy, P.LINE, 8)
    if idx >= 2:
        _tag(draw, cam, "留下", 180, 520, P.AMBER, "body")
        _tag(draw, cam, "跟随", 900, 520, P.BLUE, "body")


def draw_pheromone_concentration(draw, cam, p, scene, spec):
    idx, bp = _beats_at(spec, p)
    for row, (label, rate, color) in enumerate([
        ("短桥", 0.95, P.GREEN), ("长桥", 0.35, P.AMBER)]):
        y = 280 + row * 180
        _bridge(draw, cam, 160, y, 1120, y, P.DIM, 3)
        n = 18 if row == 0 else 7
        for i in range(n):
            q = (p * 2 + i * 0.17) % 1.0
            x = 180 + 920 * q
            glow_dot(draw, cam.project(x, y - 10), cam.scale(4), color[:3] + (220,))
        if row == 1:
            fade = max(0, 1 - max(0, p - 0.4) / 0.4)
            draw.rectangle([cam.project(180, y - 10)[0], cam.project(180, y - 10)[1] - 20,
                            cam.project(180, y - 10)[0] + int(920 * fade), cam.project(180, y - 10)[1] + 20],
                           fill=P.BG[:3] + (int(200 * (1 - fade)),))
        _tag(draw, cam, label, 170, y + 24, color, "body")
    for row, (rate, color) in enumerate([(0.9, P.GREEN), (0.3, P.AMBER)]):
        y = 560 + row * 40
        draw.rectangle([cam.project(400, y), cam.project(1100, y + 16)], outline=P.DIM, width=2)
        draw.rectangle([cam.project(400, y), cam.project(400 + 700 * min(1, p * 1.4 * rate), y + 16)],
                       fill=color)


def draw_flow_convergence(draw, cam, p, scene, spec):
    idx, bp = _beats_at(spec, p)
    from .style_pack.default_v2.curves import quad, cubic, flowing_ants, smooth_path
    fork = (400, 360)
    entry = quad((100, 480), (250, 400), fork, 20)
    short = quad(fork, (780, 220), (1180, 250), 24)
    long_ = quad(fork, (780, 540), (1180, 500), 24)
    for pts in (entry, short, long_):
        smooth_path(draw, pts, P.DIM, cam.scale(2), cam)
    conv = ease(max(0, (p - 0.25) / 0.5))
    upper = cubic((120, 470), (320, 380), (600, 180 + 70*(1-conv)), (1160, 260), 32)
    lower = cubic((120, 470), (320, 440), (700, 560), (1160, 490), 32)
    col = P.GREEN[:3] + (int(150 + 100 * conv),)
    flowing_ants(draw, cam, upper, p, count=16, speed=1.2, radius=2.0, color=col, trail=True)
    flowing_ants(draw, cam, lower, p, count=max(3, int(16 * (1 - conv))),
                 speed=1.0, radius=2.0, color=P.AMBER[:3] + (180,), trail=False)
    if idx >= 2:
        _tag(draw, cam, "↻ 正反馈", 820, 120, P.AMBER, "body")


def draw_random_seed(draw, cam, p, scene, spec):
    idx, bp = _beats_at(spec, p)
    _bridge(draw, cam, 200, 360, 1080, 360, P.DIM, 3)
    _tag(draw, cam, "左", 380, 260, P.BLUE)
    _tag(draw, cam, "右", 900, 260, P.AMBER)
    tilt = 30 * math.sin(p * 4 * math.pi)
    draw.line([cam.project(640, 200), cam.project(640 + tilt, 200)], fill=P.LINE, width=3)
    for i in range(8):
        side = -1 if i % 2 == 0 else 1
        x = 640 + side * (60 + i * 30)
        y = 380 + side * tilt * 0.3
        _ant(draw, cam, x, y, P.LINE, 4)
    if idx >= 2:
        r = cam.scale(60)
        draw.ellipse([cam.project(640 - r, 480)[0], cam.project(640, 480 - r)[1],
                      cam.project(640 + r, 480)[0], cam.project(640, 480 + r)[1]],
                     outline=P.DIM, width=2)


def draw_evaporation(draw, cam, p, scene, spec):
    _bridge(draw, cam, 120, 360, 1160, 360, P.DIM, 3)
    for i in range(5):
        x = 200 + i * 200
        _ant(draw, cam, x, 330, P.LINE, 5)
        fade = max(0.0, math.sin(p * 3 * math.pi + i * 0.5))
        glow_dot(draw, cam.project(x + 40, 330), cam.scale(6), P.AMBER[:3] + (int(180 * fade),))
    _tag(draw, cam, "光点还没连成流，就散了", 420, 500, P.DIM, "body")


def draw_threshold_scale(draw, cam, p, scene, spec):
    idx, bp = _beats_at(spec, p)
    x0, x1 = 160, 1120
    draw.line([cam.project(x0, 360), cam.project(x1, 360)], fill=P.LINE, width=3)
    for n in range(0, 31, 2):
        x = x0 + (x1 - x0) * n / 30
        draw.line([cam.project(x, 360), cam.project(x, 390)], fill=P.DIM, width=2)
        if n % 10 == 0:
            _tag(draw, cam, str(n), x - 10, 410, P.DIM)
    cur = 1 + int(p * 29)
    cx = x0 + (x1 - x0) * (cur - 1) / 29
    _tag(draw, cam, "蚂蚁数量 n →", 160, 460, P.DIM, "tag")
    tx = x0 + (x1 - x0) * 17 / 29
    draw.line([cam.project(tx, 250), cam.project(tx, 450)], fill=P.RED, width=3)
    _tag(draw, cam, "18", tx - 12, 210, P.RED, "body")
    draw.ellipse([cam.project(cx - 12, 360 - 12)[0], cam.project(cx, 360 - 12)[1],
                  cam.project(cx + 12, 360 + 12)[0], cam.project(cx, 360 + 12)[1]],
                 fill=P.GREEN)
    if idx >= 2:
        _tag(draw, cam, "混乱", 260, 540, P.DIM, "body")
        _tag(draw, cam, "有序", 940, 540, P.GREEN, "body")


def draw_chaos_paths(draw, cam, p, scene, spec):
    _tag(draw, cam, "选路：左 / 右", 480, 140, P.DIM, "body")
    for i in range(12):
        pts = []
        for j in range(20):
            a = j * 0.5 + i + p * 2
            x = 640 + math.sin(a * 0.7) * (80 + j * 12)
            y = 380 + math.cos(a * 0.9) * (60 + j * 8)
            pts.append(cam.project(x, y))
        draw.line(pts, fill=P.DIM[:3] + (140,), width=2)
    label = "左" if int(p * 6) % 2 == 0 else "右"
    _tag(draw, cam, label, 600, 200, P.AMBER, "sub")


def draw_order_lock(draw, cam, p, scene, spec):
    conv = ease(p)
    for i in range(30):
        q = (p * 1.4 + i * 0.1) % 1.0
        spread = (1 - conv) * 200 * math.sin(i * 2.0)
        x = 120 + 1000 * q
        y = 360 + spread
        glow_dot(draw, cam.project(x, y), cam.scale(4), P.GREEN[:3] + (220,))
    _tag(draw, cam, "短桥", 800, 250, P.GREEN, "body")


def draw_network_emergence(draw, cam, p, scene, spec):
    idx, bp = _beats_at(spec, p)
    if idx == 0:
        _ant(draw, cam, 300, 360, P.LINE, 14)
        _tag(draw, cam, "脑内没有地图", 420, 300, P.DIM, "body")
    else:
        import random
        rnd = random.Random(42)
        pts = [(200 + rnd.random() * 880, 160 + rnd.random() * 380) for _ in range(24)]
        for i, a in enumerate(pts):
            for j, b in enumerate(pts):
                if j > i and math.hypot(a[0]-b[0], a[1]-b[1]) < 220:
                    draw.line([cam.project(*a), cam.project(*b)], fill=P.BLUE[:3] + (int(60 + 140 * p),), width=1)
        for a in pts:
            glow_dot(draw, cam.project(*a), cam.scale(4), P.GREEN[:3] + (int(80 + 175 * p),))
        if idx >= 2:
            _tag(draw, cam, "选择", 560, 140, P.AMBER, "sub")


def draw_phase_curve(draw, cam, p, scene, spec):
    draw.line([cam.project(160, 540), cam.project(1120, 540)], fill=P.LINE, width=2)
    draw.line([cam.project(160, 540), cam.project(160, 160)], fill=P.LINE, width=2)
    pts = []
    for i in range(80):
        x = 160 + 960 * i / 79
        y = 540 - 280 / (1 + math.exp(-(x - 640) / 40))
        pts.append((x, y))
    from .style_pack.default_v2.curves import catmull_rom, smooth_path
    smooth_path(draw, catmull_rom(pts, samples=2)[:max(4, int(len(pts) * p * 2))],
                P.GREEN, cam.scale(4), cam)
    draw.line([cam.project(640, 160), cam.project(640, 540)], fill=P.RED, width=2)
    _tag(draw, cam, "n=18", 660, 490, P.RED, "tag")
    _tag(draw, cam, "参数 →", 900, 560, P.DIM, "tag")
    _tag(draw, cam, "有序度 ↑", 180, 170, P.DIM, "tag")
    _tag(draw, cam, "相变", 700, 200, P.AMBER, "sub")


def draw_critical_sensitivity(draw, cam, p, scene, spec):
    draw.line([cam.project(160, 360), cam.project(1120, 360)], fill=P.DIM, width=3)
    draw.line([cam.project(640, 200), cam.project(640, 520)], fill=P.RED, width=2)
    sway = math.sin(p * 5 * math.pi) * 120 * (1 - p)
    for i in range(14):
        x = 300 + i * 45
        y = 360 + sway * (0.5 + i / 28)
        glow_dot(draw, cam.project(x, y), cam.scale(5), P.GREEN[:3] + (220,))
    _tag(draw, cam, "多一只 / 少一只", 420, 180, P.AMBER, "body")


def draw_highway_efficiency(draw, cam, p, scene, spec):
    _bridge(draw, cam, 160, 320, 1120, 320, P.GREEN, 6)
    _bridge(draw, cam, 160, 500, 1120, 500, P.DIM, 3)
    for i in range(18):
        q = (p * 1.6 + i * 0.12) % 1.0
        glow_dot(draw, cam.project(180 + 900 * q, 320), cam.scale(5), P.GREEN)
    _tag(draw, cam, "运输效率", 160, 130, P.LINE, "body")
    draw.rectangle([cam.project(160, 180), cam.project(760, 205)], outline=P.DIM, width=2)
    draw.rectangle([cam.project(160, 180), cam.project(160 + 600 * min(1, p * 1.2), 205)], fill=P.GREEN)


def draw_suboptimal_lock(draw, cam, p, scene, spec):
    _bridge(draw, cam, 160, 320, 1120, 320, P.DIM, 3)
    _bridge(draw, cam, 160, 500, 1120, 500, P.AMBER, 6)
    for i in range(14):
        q = (p * 1.2 + i * 0.1) % 1.0
        glow_dot(draw, cam.project(180 + 900 * q, 500), cam.scale(4), P.AMBER)
    _tag(draw, cam, "？", 900, 240, P.AMBER, "title")


def draw_balance_scales(draw, cam, p, scene, spec):
    idx, bp = _beats_at(spec, p)
    from .style_pack.default_v2.curves import quad, arc_points, smooth_path
    base_y = 560
    smooth_path(draw, [cam.project(q) for q in [(520, base_y), (640, 400), (760, base_y)]],
                P.DIM, cam.scale(2), cam)
    draw.line([cam.project(640, 400), cam.project(640, 280)], fill=P.LINE, width=cam.scale(3))
    tilt = 8 * math.sin(p * 2 * math.pi)
    beam = quad((280, 300 + tilt), (640, 320), (1000, 300 - tilt), 20)
    smooth_path(draw, beam, P.LINE, cam.scale(3), cam)
    for x, sign in ((360, 1), (920, -1)):
        y = 300 + tilt * sign
        smooth_path(draw, [cam.project(q) for q in [(x, y), (x, y + 60), (x, y + 110)]],
                    P.DIM, cam.scale(1), cam)
        pan = arc_points(x, y + 115, 70, 16, 0, math.pi, 16)
        smooth_path(draw, pan, P.LINE, cam.scale(2), cam)
    labels = ["规模", "反馈", "环境结构"]
    for i, lb in enumerate(labels):
        if p < 0.3 + i * 0.2:
            continue
        x, y = 360, 300 + tilt + 105 - i * 26
        w = cam.scale(26)
        draw.rectangle([cam.project(x - 26, y - 24)[0], cam.project(x, y - 24)[1],
                        cam.project(x + 26, y)[0], cam.project(x, y)[1]], fill=P.AMBER)
        _tag(draw, cam, lb, x - 50, y + 20, P.LINE, "tag")
    if idx >= 3:
        glow_dot(draw, cam.project(640, 220), cam.scale(16), P.GREEN[:3] + (140,))


def draw_human_network(draw, cam, p, scene, spec):
    import random
    rnd = random.Random(7)
    n = int(8 + 40 * p)
    pts = [(160 + rnd.random() * 960, 140 + rnd.random() * 380) for _ in range(n)]
    for i, a in enumerate(pts):
        for j, b in enumerate(pts):
            if j > i and math.hypot(a[0]-b[0], a[1]-b[1]) < 180:
                draw.line([cam.project(*a), cam.project(*b)], fill=P.BLUE[:3] + (int(40 + 160 * p),), width=1)
    for a in pts:
        glow_dot(draw, cam.project(*a), cam.scale(3), P.GREEN[:3] + (int(60 + 190 * p),))
    if p > 0.7:
        glow_dot(draw, cam.project(640, 330), cam.scale(50 * (p - 0.7) / 0.3), P.GREEN[:3] + (100,))


def draw_rule_loop(draw, cam, p, scene, spec):
    from .style_pack.default_v2.curves import arc_points, smooth_path
    cx, cy, r = 640, 330, 180
    for k, (lb, col, a0) in enumerate([("留下", P.AMBER, -math.pi/2),
                                        ("跟随", P.BLUE, math.pi/2)]):
        arc = arc_points(cx, cy, r, r, a0, a0 + math.pi * 0.85, 24)
        smooth_path(draw, arc, col, cam.scale(3), cam)
        tip = arc[-1]
        prev = arc[-3]
        arrow_head(draw, cam.project(*tip),
                   (tip[0] - prev[0], tip[1] - prev[1]), col, cam.scale(12))
        glow_dot(draw, cam.project(arc[len(arc)//2][0], arc[len(arc)//2][1]),
                 cam.scale(4), col)
        lx, ly = arc[len(arc)//2]
        _tag(draw, cam, lb, lx - 30, ly - 40, col, "body")
    _tag(draw, cam, f"× {max(1, int(p * 30))}", 560, 560, P.AMBER, "sub")


def draw_decentralized_ripple(draw, cam, p, scene, spec):
    _bridge(draw, cam, 160, 400, 1120, 400, P.DIM, 3)
    for k in range(3):
        rr = 60 + ((p * 3 + k * 0.33) % 1) * 320
        draw.ellipse([cam.project(640 - rr, 400 - rr * 0.4)[0], cam.project(640, 400 - rr * 0.4)[1],
                      cam.project(640 + rr, 400 + rr * 0.4)[0], cam.project(640, 400 + rr * 0.4)[1]],
                     outline=P.GREEN[:3] + (int(180 * (1 - rr / 380)),), width=2)
    for i in range(12):
        glow_dot(draw, cam.project(300 + i * 55, 400), cam.scale(4), P.LINE)


def draw_design_panel(draw, cam, p, scene, spec):
    idx, bp = _beats_at(spec, p)
    labels = ["个体规则", "反馈强度", "群体规模"]
    for i, lb in enumerate(labels):
        y = 200 + i * 110
        draw.line([cam.project(280, y), cam.project(1000, y)], fill=P.DIM, width=3)
        if i == 2:
            val = min(1.0, max(0.05, p * 1.3 - 0.3))
        else:
            val = 0.6
        kx = 280 + 720 * val
        draw.ellipse([cam.project(kx - 12, y - 12)[0], cam.project(kx, y - 12)[1],
                      cam.project(kx + 12, y + 12)[0], cam.project(kx, y + 12)[1]], fill=P.LINE)
        _tag(draw, cam, lb, 100, y - 16, P.LINE, "body")
        _tag(draw, cam, f"{int(val * 100)}%", 1020, y - 16, P.DIM)
    crossed = p > 0.55
    import random
    rnd = random.Random(3)
    pts = [(160 + i * 4, 560 + (math.sin(i * 0.3) * 30 if crossed else rnd.uniform(-50, 50)))
           for i in range(240)]
    draw.line([cam.project(*q) for q in pts], fill=P.GREEN if crossed else P.DIM, width=2)
    _tag(draw, cam, "稳定信号" if crossed else "噪声", 980, 480,
         P.GREEN if crossed else P.DIM, "tag")


def draw_ant_parade(draw, cam, p, scene, spec):
    """作用：sc22 专画行军——队伍延伸向远方、镜头升起、临界点字样、跨过小桥定格。"""
    idx, bp = _beats_at(spec, p)
    from .style_pack.default_v2.curves import quad, flowing_ants, smooth_path
    ground = 500 + int(70 * ease(p))
    for y in range(ground - 250, ground):
        q = (y - (ground - 250)) / 250.0
        a = int(70 * q * q)
        c = (int(10 + 245 * q), int(10 + 150 * q), int(12 + 90 * q))
        for xs in range(0, P.W, 8):
            edge = min(xs, P.W - xs) / 120.0
            aa = int(a * min(1.0, edge))
            if aa <= 0:
                continue
            lx, ly = cam.project(xs, y)
            rx, ry = cam.project(xs + 8, y)
            draw.rectangle([lx, ly, rx, ry + 1], fill=c + (aa,))
    draw.line([cam.project(0, ground), cam.project(P.W, ground)], fill=P.DIM, width=2)
    march_path = cubic((80, ground - 12), (420, ground - 40),
                       (620, ground - 150), (820, ground - 230), 40)
    smooth_path(draw, march_path, P.DIM[:3] + (60,), cam.scale(1), cam)
    flowing_ants(draw, cam, march_path, p, count=100, speed=0.7,
                 radius=2.0, color=P.LINE[:3] + (230,), trail=False)
    bx0, bx1, by = 420, 760, ground - 8
    arc = quad((bx0, by), (590, ground - 76), (bx1, by), 24)
    smooth_path(draw, arc, P.AMBER, cam.scale(3), cam)
    flowing_ants(draw, cam, arc, p + 0.2, count=5, speed=0.9,
                 radius=1.8, color=P.LINE[:3] + (235,), trail=False)
    if idx >= 2:
        a = int(255 * min(1, bp * 2))
        draw.text(cam.project(880, 180), "临界点", font=P.F_SUB,
                  fill=P.AMBER[:3] + (a,))


def draw_generic(draw, cam, p, scene, spec):
    import random
    rnd = random.Random(abs(hash(scene["id"])) % 99991)
    pts = []
    for i in range(26):
        x = 160 + rnd.random() * 960
        y = 140 + rnd.random() * 380
        pts.append((x, y))
    for a in pts:
        glow_dot(draw, cam.project(*a), cam.scale(4), P.LINE)


_FALLBACK_PATTERNS = [
    (r"行军|队伍|草地|黄昏", "ant_parade"),
    (r"临界|阈值|数字", "threshold_scale"),
    (r"分叉|双桥|两座桥|短桥|长桥", "bridge_compare"),
    (r"信息素|光点|跟随|挥发", "single_ant_trail"),
]


def guess_motif(hint):
    """作用：表外镜头兜底（显式 spec 优先，这里只在没写 spec 时才用）。"""
    for pat, name in _FALLBACK_PATTERNS:
        if re.search(pat, hint):
            return name
    return "generic"