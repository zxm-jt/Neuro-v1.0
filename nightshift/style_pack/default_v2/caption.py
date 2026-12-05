"""default_v2 确定性字幕排版（治「字幕溢出/裁切/标点错位」）。"""
from .palette import CAPTION_BOTTOM, DIM, F_CAP, H, LINE, SAFE_L, SAFE_R, W

AMBER = (255, 176, 114)
PUNCT = set("，。！？；：、,.!?;:）」』”’)]}")
MAX_LINES = 3
LINE_H = F_CAP.size + 12
GAP = 6


def _is_punct(s):
    return bool(s) and all(ch in PUNCT for ch in s)


def layout_caption(words, draw, w=W, h=H):
    """作用：词序列 → 行布局 boxes。每 box={w,t0,t1,x,y,tw,line}。"""
    merged = []
    for it in words:
        if _is_punct(it["w"]) and merged:
            last = merged[-1]
            last["w"] += it["w"]
            last["t1"] = max(last["t1"], it["t1"])
        else:
            merged.append({"w": it["w"], "t0": it["t0"], "t1": it["t1"]})
    if not merged:
        return [], {"lines": 0, "overflow": False, "max_right": 0}

    font = F_CAP
    avail = w - SAFE_L - SAFE_R
    size = font.size
    while size > 20:
        font = __import__("PIL.ImageFont", fromlist=["truetype"]).truetype(
            "C:/Windows/Fonts/msyh.ttc", size)
        widest = max(draw.textlength(it["w"], font=font) for it in merged)
        if widest <= avail:
            break
        size -= 2

    lines, cur, cur_w = [], [], 0.0
    for it in merged:
        tw = draw.textlength(it["w"], font=font)
        if cur and cur_w + tw + GAP > avail:
            lines.append(cur)
            cur, cur_w = [], 0.0
        cur.append(it)
        cur_w += tw + GAP
    if cur:
        lines.append(cur)

    for _ in range(3):
        if len(lines) <= MAX_LINES:
            break
        size -= 3
        font = __import__("PIL.ImageFont", fromlist=["truetype"]).truetype(
            "C:/Windows/Fonts/msyh.ttc", size)
        lines, cur, cur_w = [], [], 0.0
        for it in merged:
            tw = draw.textlength(it["w"], font=font)
            if cur and cur_w + tw + GAP > avail:
                lines.append(cur)
                cur, cur_w = [], 0.0
            cur.append(it)
            cur_w += tw + GAP
        if cur:
            lines.append(cur)

    boxes, max_right = [], 0
    n = len(lines)
    y0 = h - CAPTION_BOTTOM - (LINE_H * n)
    for li, line in enumerate(lines):
        total = sum(draw.textlength(it["w"], font=font) + GAP for it in line) - GAP
        x = (w - total) / 2
        y = y0 + li * LINE_H
        for it in line:
            tw = draw.textlength(it["w"], font=font)
            boxes.append({"w": it["w"], "t0": it["t0"], "t1": it["t1"],
                          "x": x, "y": y, "tw": tw, "line": li, "size": size})
            x += tw + GAP
            max_right = max(max_right, x)

    meta = {"lines": n, "font": font, "overflow": max_right > w - SAFE_R or y0 < 0,
            "max_right": round(max_right, 1), "top": round(y0, 1)}
    return boxes, meta


def draw_caption(draw, boxes, t, meta=None):
    """作用：按字级时间上屏——已说=白，正在说=琥珀，未说=暗灰。"""
    if not boxes:
        return
    font = meta["font"] if meta else F_CAP
    for b in boxes:
        if b["t1"] <= t:
            c = LINE
        elif b["t0"] <= t:
            c = AMBER
        else:
            c = DIM
        draw.text((b["x"], b["y"]), b["w"], font=font, fill=c)


def caption_bbox(boxes, meta):
    """作用：返回字幕区包围盒 (l,t,r,b) px，供 QC 确定性校验。"""
    if not boxes:
        return None
    l = min(b["x"] for b in boxes)
    r = max(b["x"] + b["tw"] for b in boxes)
    t = min(b["y"] for b in boxes)
    bot = max(b["y"] + (meta["font"].size if meta else F_CAP.size) for b in boxes)
    return (round(l, 1), round(t, 1), round(r, 1), round(bot, 1))