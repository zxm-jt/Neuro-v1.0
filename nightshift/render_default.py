"""render_default —— default 风格包的渲染器（当前唯一实现，后续按风格库插槽扩展）。"""
import json
import re
import subprocess
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parent
W, H, FPS = 1280, 720, 30
FONT = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 34)
FONT_S = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 24)

C_LINE = (230, 230, 230)
C_DIM = (90, 90, 90)
C_AMBER = (255, 176, 114)
C_BLUE = (111, 168, 220)
C_GREEN = (90, 209, 200)
C_MINT = (90, 209, 200)


def _ffmpeg():
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def _audio_dur(ffmpeg, path):
    """从 ffmpeg -i 输出解析时长秒数。"""
    r = subprocess.run([ffmpeg, "-i", str(path)], capture_output=True, text=True)
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", r.stderr)
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else 6.0


def _wrap(draw, words, max_w=1180):
    """把词序列按宽度折行。words: [{w,t0,t1}] → [[{...}]]"""
    lines, cur, cur_w = [], [], 0
    for w in words:
        ww = draw.textlength(w["w"], font=FONT)
        if cur and cur_w + ww > max_w:
            lines.append(cur); cur, cur_w = [], 0
        cur.append(w); cur_w += ww + 12
    if cur:
        lines.append(cur)
    return lines


def draw_caption(img, draw, words, t):
    lines = _wrap(draw, words)
    line_h = 52
    y0 = H - 40 - line_h * len(lines)
    for li, line in enumerate(lines):
        total = sum(draw.textlength(w["w"], font=FONT) + 12 for w in line) - 12
        x = (W - total) / 2
        y = y0 + li * line_h
        for w in line:
            ww = draw.textlength(w["w"], font=FONT)
            if w["t1"] <= t:
                c = C_LINE
            elif w["t0"] <= t:
                c = C_AMBER
            else:
                c = C_DIM
            draw.text((x, y), w["w"], font=FONT, fill=c)
            x += ww + 12


def _ease(p):
    return p * p * (3 - 2 * p)


def visual_bridge(draw, rng, p, hint):
    """双桥分叉：蚁巢→食物，两座桥，蚂蚁往返，长桥信息素淡出。"""
    ny, fy = 180, 180
    draw.ellipse([90, ny-45, 170, ny+45], outline=C_LINE, width=3)
    draw.ellipse([W-170, fy-45, W-90, fy+45], outline=C_LINE, width=3)
    draw.text((100, ny+55), "蚁巢", font=FONT_S, fill=C_LINE)
    draw.text((W-160, fy+55), "食物", font=FONT_S, fill=C_LINE)
    y_long, y_short = 420, 560
    draw.line([130, y_long, W-130, y_long], fill=C_DIM, width=4)
    draw.line([130, y_short, W-130, y_short], fill=C_DIM, width=4)
    draw.text((W/2-60, y_long-36), "长桥", font=FONT_S, fill=C_DIM)
    draw.text((W/2-60, y_short-36), "短桥", font=FONT_S, fill=C_DIM)
    n = 14
    for i in range(n):
        q = (p * 2.2 + i * 0.13) % 1.0
        x = 150 + (W-300) * q
        y_short_i = y_short - 8 + rng.uniform(-4, 4)
        draw.ellipse([x-5, y_short_i-5, x+5, y_short_i+5], fill=C_LINE)
        if q < 1 - p:
            x2 = 150 + (W-300) * ((p * 1.4 + i * 0.17) % 1.0)
            y_long_i = y_long - 8 + rng.uniform(-4, 4)
            draw.ellipse([x2-5, y_long_i-5, x2+5, y_long_i+5], fill=C_AMBER)
    if p > 0.45:
        a = int(255 * min(1, (p-0.45)/0.3))
        draw.text((W/2-170, y_long+22), "信息素挥发 → 长桥失宠", font=FONT_S,
                  fill=(C_AMBER[0], C_AMBER[1], C_AMBER[2], a))


def visual_trail(draw, rng, p, hint):
    """信息素跟随：蚂蚁爬行留下渐隐光点。"""
    trail_n = 40
    for i in range(trail_n):
        q = max(0.0, p * 1.15 - i * 0.02)
        if q <= 0:
            continue
        fade = 1.0 - i / trail_n
        x = 120 + (W-240) * q + 40 * np.sin(q * 6)
        y = H/2 - 60 + 60 * np.sin(q * 4)
        r = 3 + 6 * fade
        c = tuple(int(v * fade) for v in C_AMBER)
        draw.ellipse([x-r, y-r, x+r, y+r], fill=c)
    hx = 120 + (W-240) * p * 1.15 + 40 * np.sin(p * 6)
    hy = H/2 - 60 + 60 * np.sin(p * 4)
    draw.ellipse([hx-9, hy-9, hx+9, hy+9], fill=C_LINE)
    draw.line([hx+9, hy, hx+26, hy], fill=C_LINE, width=2)
    draw.line([hx+9, hy, hx+20, hy-9], fill=C_LINE, width=2)
    if p > 0.5:
        draw.text((W/2-140, H-170), "留下 → 闻到 → 跟随", font=FONT_S, fill=C_BLUE)


def visual_bars(draw, rng, p, hint):
    """浓度对比：短桥/长桥两根浓度条。"""
    bw, bh = 320, 44
    for idx, (label, rate, color) in enumerate([("短桥", 0.9, C_GREEN), ("长桥", 0.35, C_DIM)]):
        x, y = W/2 - bw - 40, 250 + idx * 150
        draw.rectangle([x, y, x+bw, y+bh], outline=C_DIM, width=3)
        fill_w = bw * min(1, p * rate * 1.6)
        draw.rectangle([x, y, x+fill_w, y+bh], fill=color)
        draw.text((x, y+bh+12), label, font=FONT_S, fill=C_LINE)
    if p > 0.6:
        draw.text((W/2-120, 140), "单位时间的气味浓度", font=FONT_S, fill=C_LINE)


def visual_threshold(draw, rng, p, hint):
    """临界点：大数字累计，过线闪烁。n 从 hint 里抓数字（默认18）。"""
    m = re.search(r"(\d+)", hint)
    n_target = int(m.group(1)) if m else 18
    shown = int(min(n_target, p * 1.6 * n_target))
    crossed = shown >= n_target
    c = C_AMBER if crossed and int(p * FPS) % 8 < 4 else C_LINE
    draw.text((W/2-70, 180), f"{shown}", font=ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 120), fill=c)
    draw.text((W/2-220, 330), f"临界数量 ≈ {n_target} 只", font=FONT_S, fill=C_LINE)
    for i in range(min(shown, 24)):
        x = 200 + i * 36 + (i % 5) * 6
        y = 450 + (i // 5) * 40
        draw.ellipse([x-8, y-8, x+8, y+8], fill=C_LINE)
    if crossed:
        draw.text((W/2-160, 580), "过了门槛，秩序突然出现", font=FONT_S, fill=C_AMBER)


def visual_sliders(draw, rng, p, hint):
    """设计面板：三个滑块，规模越过阈值输出由噪声变信号。"""
    labels = ["个体规则", "反馈强度", "群体规模"]
    ys = 200
    for i, lb in enumerate(labels):
        y = ys + i * 110
        draw.line([260, y, 900, y], fill=C_DIM, width=4)
        val = min(1.0, p * 1.3 - i * 0.12)
        val = max(0.05, val)
        kx = 260 + 640 * val
        draw.ellipse([kx-12, y-12, kx+12, y+12], fill=C_LINE)
        draw.text((130, y-14), lb, font=FONT_S, fill=C_LINE)
    crossed = p > 0.55
    xs = np.linspace(0, 1, 300)
    sig = np.sin(xs * 40) if crossed else rng.uniform(-1, 1, 300)
    ysig = 560 + (sig * 40 if crossed else sig * 50)
    pts = [(1000 - 300 + xi, float(yv)) for xi, (xi_, yv) in enumerate(zip(xs, ysig))]
    draw.line(pts, fill=C_GREEN if crossed else C_DIM, width=3)
    draw.text((700, 600), "稳定信号" if crossed else "噪声", font=FONT_S,
              fill=C_GREEN if crossed else C_DIM)


def visual_parade(draw, rng, p, hint):
    """结尾：蚁群行军，镜头缓缓升起。"""
    ground = 520
    draw.line([0, ground, W, ground], fill=C_LINE, width=3)
    for i in range(26):
        q = (p * 0.8 + i * 0.05) % 1.0
        x = -60 + (W + 120) * q
        y = ground - 10 - (i % 3) * 6
        draw.ellipse([x-6, y-6, x+6, y+6], fill=C_LINE)
        draw.line([x+6, y, x+14, y-6], fill=C_LINE, width=2)
    for bx in range(120, W, 240):
        draw.arc([bx, ground-60, bx+140, ground+40], 180, 360, fill=C_DIM, width=4)
    rise = int(40 * _ease(p))
    draw.text((W/2-130, 200 - rise), "临界点", font=ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 72), fill=C_AMBER)


def visual_particles(draw, rng, p, hint):
    """兜底：漂移粒子网。"""
    pts = rng.uniform([80, 80], [W-80, H-180], (40, 2))
    drift = rng.normal(0, 8, (40, 2))
    pts = pts + drift * p
    for i, (x, y) in enumerate(pts):
        draw.ellipse([x-3, y-3, x+3, y+3], fill=C_LINE)
        for j in range(i+1, min(i+4, len(pts))):
            d = np.hypot(*(pts[i] - pts[j]))
            if d < 140:
                draw.line([x, y, *pts[j]], fill=(60, 60, 60), width=1)


VISUALS = [
    (r"分叉|双桥|两座桥|短桥|长桥", visual_bridge),
    (r"信息素|光点|跟随|气味", visual_trail),
    (r"浓度|密度|对比|量条", visual_bars),
    (r"临界|阈值|数字|只", visual_threshold),
    (r"滑块|面板|规模滑|设计", visual_sliders),
    (r"队伍|升起|草地|黄昏|行军", visual_parade),
]


def pick_visual(hint):
    for pat, fn in VISUALS:
        if re.search(pat, hint):
            return fn
    return visual_particles


def render_scene(ffmpeg, scene, manifest_item, out_path):
    dur = manifest_item["duration_s"]
    n_frames = max(2, int(dur * FPS))
    words = manifest_item["words"]
    fn = pick_visual(scene["visual_hint"])
    rng = np.random.RandomState(abs(hash(scene["id"])) % 99991)
    cmd = [ffmpeg, "-y", "-f", "rawvideo", "-pix_fmt", "rgb24",
           "-s", f"{W}x{H}", "-r", str(FPS), "-i", "pipe:0",
           "-an", "-c:v", "libx264", "-preset", "fast", "-crf", "21",
           "-pix_fmt", "yuv420p", str(out_path)]
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    frame_bytes = None
    for f in range(n_frames):
        t = f / FPS
        img = Image.new("RGB", (W, H), (10, 10, 12))
        draw = ImageDraw.Draw(img, "RGBA")
        fn(draw, rng, t / dur, scene["visual_hint"])
        if words:
            draw_caption(img, draw, words, t)
        data = img.tobytes()
        if frame_bytes is None:
            frame_bytes = data
        try:
            proc.stdin.write(data)
        except OSError as e:
            raise RuntimeError(f"ffmpeg 管道中断（多半是输出路径/参数问题）: {e}")
    proc.stdin.close()
    proc.wait()
    return n_frames


def main(task_path):
    task = json.loads(Path(task_path).read_text(encoding="utf-8"))
    scenes = task["outputs"]["script"]["scenes"]
    manifest = {m["scene_id"]: m for m in json.loads(
        (Path(task_path).parent / "tts" / task["id"] / "manifest.json").read_text(encoding="utf-8"))}
    frames = Path(task_path).parent / "frames" / task["id"]
    frames.mkdir(parents=True, exist_ok=True)
    ffmpeg = _ffmpeg()
    for i, s in enumerate(scenes):
        out = frames / f"{s['id']}.mp4"
        n = render_scene(ffmpeg, s, manifest[s["id"]], out)
        print(f"[{i+1}/{len(scenes)}] {s['id']} {n}帧 → {out.name}", flush=True)
    print("ALL RENDERED")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else str(ROOT / "tasks" / "2026-12-04.json"))