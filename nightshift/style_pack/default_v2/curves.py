"""default_v2 曲线工具库 —— 治「线条僵硬无曲线」。"""
import math


def bezier(ctrl, steps=24):
    """作用：通用贝塞尔采样，支持二次（3点）/三次（4点）/更高阶。"""
    n = len(ctrl) - 1
    if n < 1:
        return list(ctrl)
    comb = [1]
    for k in range(1, n + 1):
        comb.append(comb[-1] * (n - k + 1) // k)
    pts = []
    for i in range(steps + 1):
        t = i / steps
        x = y = 0.0
        for k in range(n + 1):
            c = comb[k] * ((1 - t) ** (n - k)) * (t ** k)
            x += c * ctrl[k][0]
            y += c * ctrl[k][1]
        pts.append((x, y))
    return pts


def quad(p0, p1, p2, steps=24):
    """作用：二次贝塞尔——一个控制点拉出弧线，用于桥面/小路/箭头轨迹。"""
    return bezier([p0, p1, p2], steps)


def cubic(p0, p1, p2, p3, steps=32):
    """作用：三次贝塞尔——两个控制点，用于 S 形路径/信息素流线。"""
    return bezier([p0, p1, p2, p3], steps)


def catmull_rom(pts, samples=8, closed=False):
    """作用：Catmull-Rom 样条，穿过所有给定点且光滑，用于不规则曲线（毛线团/涟漪）。"""
    if len(pts) < 2:
        return list(pts)
    p = list(pts)
    if closed:
        p = [p[-1]] + p + [p[0], p[1]]
    else:
        p = [p[0]] + p + [p[-1]]
    out = []
    for i in range(1, len(p) - 2):
        p0, p1, p2, p3 = p[i - 1], p[i], p[i + 1], p[i + 2]
        for j in range(samples):
            t = j / samples
            t2, t3 = t * t, t * t * t
            x = 0.5 * ((2 * p1[0]) + (-p0[0] + p2[0]) * t +
                       (2*p0[0] - 5*p1[0] + 4*p2[0] - p3[0]) * t2 +
                       (-p0[0] + 3*p1[0] - 3*p2[0] + p3[0]) * t3)
            y = 0.5 * ((2 * p1[1]) + (-p0[1] + p2[1]) * t +
                       (2*p0[1] - 5*p1[1] + 4*p2[1] - p3[1]) * t2 +
                       (-p0[1] + 3*p1[1] - 3*p2[1] + p3[1]) * t3)
            out.append((x, y))
    out.append(pts[-1])
    return out


def arc_points(cx, cy, rx, ry, a0=0, a1=2*math.pi, steps=32):
    """作用：椭圆弧采样（替代 draw.arc 的硬线条），可带透视压扁。"""
    return [(cx + rx * math.cos(a0 + (a1 - a0) * i / steps),
             cy + ry * math.sin(a0 + (a1 - a0) * i / steps))
            for i in range(steps + 1)]


def smooth_path(draw, pts, color, width=2, cam=None):
    """作用：把曲线点列画成抗视觉平滑的折线（世界坐标 → 屏幕）。"""
    sp = [cam.project(x, y) for x, y in pts] if cam else pts
    if len(sp) >= 2:
        draw.line(sp, fill=color, width=width)


def flowing_ants(draw, cam, path_pts, p, count=24, speed=1.0,
                 radius=2.0, color=None, trail=True):
    """作用：沿曲线路径流动的蚁群——小半径、带触角、有前后层次，替代大圆点串。"""
    color = color or (230, 230, 230, 255)
    n = len(path_pts)
    for i in range(count):
        q = (p * speed + i / count) % 1.0
        idx = min(n - 2, int(q * (n - 1)))
        frac = q * (n - 1) - idx
        x = path_pts[idx][0] * (1 - frac) + path_pts[idx + 1][0] * frac
        y = path_pts[idx][1] * (1 - frac) + path_pts[idx + 1][1] * frac
        px, py = cam.project(x, y)
        r = max(1, cam.scale(radius))
        draw.ellipse([px - r, py - r, px + r, py + r], fill=color[:3] + (int(color[3] * 0.9),))
        draw.ellipse([px + r*0.6 - r*0.7, py - r*0.7, px + r*0.6 + r*0.7, py + r*0.7],
                     fill=color)
        draw.ellipse([px + r*1.7 - r*0.8, py - r*0.8, px + r*1.7 + r*0.8, py + r*0.8],
                     fill=color[:3] + (int(color[3] * 0.85),))
        if r >= 2:
            for s in (-1, 1):
                draw.line([px - r, py, px - r*2, py + s*r*1.2], fill=color[:3] + (140,), width=1)
        if trail and i % 3 == 0:
            ax, ay = cam.project(x - 6, y + 3)
            draw.ellipse([ax - 1, ay - 1, ax + 1, ay + 1], fill=(255, 176, 114, 110))


def tapered_line(draw, pts, color, width=3, cam=None):
    """作用：渐细曲线（近粗远细），用于透视路径，避免整条线一样粗的僵硬感。"""
    sp = [cam.project(x, y) for x, y in pts] if cam else pts
    n = len(sp)
    for i in range(n - 1):
        w = max(1, int(width * (1 - i / n * 0.7)))
        draw.line([sp[i], sp[i + 1]], fill=color, width=w)