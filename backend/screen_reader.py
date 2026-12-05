"""screen_reader.py —— 把「屏幕」变成文字（不是图片）。"""

import os
import re
import time

MAX_NODES = 500
MAX_CHARS = 1200
DEEP_DEPTH = 7
BUDGET_S = 1.2

OCR_MAX_SIDE = 1280
OCR_THREADS = 4
OCR_INTERVAL_S = 8.0
OCR_FRESH_S = 20.0
OCR_USE_BELOW = 120
OCR_MAX_CHARS = 900
_CFG_MT = 0.0
_CFG_FREE = {}

_OCR_LOCK = None
_OCR_ENGINE = None
_OCR_TRIED = False
_OCR_BUSY = False
_OCR_CACHE = {"hwnd": 0, "title": "", "text": "", "ts": 0.0, "boxes": [], "rect": None}


def _ocr_extract_boxes(res, scale=(1.0, 1.0)):
    """从 rapidocr 结果里抠出 (text, x0,y0,x1,y1)。"""
    sx, sy = float(scale[0] or 1.0), float(scale[1] or 1.0)
    out = []
    try:
        boxes = getattr(res, "boxes", None)
        txts = getattr(res, "txts", None) or []
        if boxes is not None and len(boxes) == len(txts):
            for t, b in zip(txts, boxes):
                t = str(getattr(t, "text", t) or "").strip()
                pts = getattr(b, "tolist", lambda: b)()
                xs = [float(p[0]) for p in pts]
                ys = [float(p[1]) for p in pts]
                if t and xs:
                    out.append({"text": t[:60],
                                "x0": min(xs) * sx, "y0": min(ys) * sy,
                                "x1": max(xs) * sx, "y1": max(ys) * sy})
            return out
        rows = getattr(res, "res", None) or []
        for row in rows:
            try:
                pts, t = row[0], row[1]
                t = str(t or "").strip()
                xs = [float(p[0]) for p in pts]
                ys = [float(p[1]) for p in pts]
                if t and xs:
                    out.append({"text": t[:60],
                                "x0": min(xs) * sx, "y0": min(ys) * sy,
                                "x1": max(xs) * sx, "y1": max(ys) * sy})
            except Exception:
                continue
        return out
    except Exception:
        return out


def _lock():
    global _OCR_LOCK
    if _OCR_LOCK is None:
        import threading
        _OCR_LOCK = threading.Lock()
    return _OCR_LOCK


def ocr_available():
    """装了 rapidocr 才算可用。不 import 引擎本体，避免几百毫秒的加载。"""
    try:
        import importlib.util
        return importlib.util.find_spec("rapidocr") is not None
    except Exception:
        return False


def _ocr_engine():
    """懒加载单例。失败一次就不再重试（否则每帧都要白等一次导入异常）。"""
    global _OCR_ENGINE, _OCR_TRIED
    if _OCR_ENGINE is not None or _OCR_TRIED:
        return _OCR_ENGINE
    _OCR_TRIED = True
    try:
        from rapidocr import RapidOCR
        _OCR_ENGINE = RapidOCR(params={
            "Global.log_level": "error",
            "Global.max_side_len": OCR_MAX_SIDE,
            "EngineConfig.onnxruntime.intra_op_num_threads": OCR_THREADS,
            "EngineConfig.onnxruntime.inter_op_num_threads": 1,
        })
    except Exception as e:
        print(f"[screen_reader] OCR 不可用: {e}", flush=True)
        _OCR_ENGINE = None
    return _OCR_ENGINE


def _grab_window(hwnd):
    """只截前台窗口那块区域。整屏截会把背后的窗口也算进去，白烧算力。"""
    from PIL import ImageGrab
    try:
        import win32gui
        l, t, r, b = win32gui.GetWindowRect(hwnd)
        if r - l < 40 or b - t < 40:
            return ImageGrab.grab(all_screens=True)
        return ImageGrab.grab(bbox=(l, t, r, b), all_screens=True)
    except Exception:
        try:
            return ImageGrab.grab(all_screens=True)
        except Exception:
            return None


def _ocr_once(hwnd):
    """OCR 一帧。返回 (text, boxes, rect)；boxes 已换算成屏幕像素。"""
    eng = _ocr_engine()
    if eng is None:
        return "", [], None
    rect = None
    try:
        import win32gui
        l, t, r, b = win32gui.GetWindowRect(hwnd)
        rect = (int(l), int(t), int(r), int(b))
    except Exception:
        rect = None
    img = _grab_window(hwnd)
    if img is None:
        return "", [], rect
    w, h = img.size
    sx = sy = 1.0
    if max(w, h) > OCR_MAX_SIDE:
        s = OCR_MAX_SIDE / float(max(w, h))
        img = img.resize((max(1, int(w * s)), max(1, int(h * s))))
        sx = w / float(img.size[0])
        sy = h / float(img.size[1])
    res = eng(img)
    txts = getattr(res, "txts", None) or []
    out, seen, total = [], set(), 0
    for s in txts:
        s = str(getattr(s, "text", s) or "").strip()
        if len(s) < 2 or s in seen or _junk(s):
            continue
        seen.add(s)
        out.append(s)
        total += len(s) + 1
        if total >= OCR_MAX_CHARS:
            break
    boxes = _ocr_extract_boxes(res, (sx, sy))
    if rect is not None and boxes:
        l0, t0 = rect[0], rect[1]
        for b in boxes:
            b["x0"] += l0
            b["x1"] += l0
            b["y0"] += t0
            b["y1"] += t0
    else:
        boxes = []
    return " | ".join(out)[:OCR_MAX_CHARS], boxes, rect


def _ocr_refresh(hwnd, title):
    """后台线程：跑一次 OCR 并写缓存。同一时刻只允许一个在跑。"""
    global _OCR_BUSY
    with _lock():
        if _OCR_BUSY:
            return
        _OCR_BUSY = True
    try:
        text, boxes, rect = _ocr_once(hwnd)
        _OCR_CACHE.update({"hwnd": int(hwnd or 0), "title": title or "",
                           "text": text or "", "ts": time.time(),
                           "boxes": boxes or [], "rect": rect})
    except Exception as e:
        print(f"[screen_reader] OCR 失败: {e}", flush=True)
    finally:
        with _lock():
            _OCR_BUSY = False


def ocr_text(hwnd=None, title=""):
    """拿 OCR 文本（缓存的）。"""
    hwnd = int(hwnd or 0)
    c = _OCR_CACHE
    fresh = (c["text"] and c["hwnd"] == hwnd
             and (time.time() - c["ts"]) <= OCR_FRESH_S)
    if fresh:
        return c["text"]
    if ocr_available():
        if (time.time() - c["ts"]) >= _ocr_interval_s() or c["hwnd"] != hwnd:
            try:
                import threading
                threading.Thread(target=_ocr_refresh, args=(hwnd, title),
                                 daemon=True, name="screen-ocr").start()
            except Exception:
                pass
    return ""


def _process_name(hwnd):
    """窗口 → 进程名（chrome.exe 这类），比标题稳定，用来判断"在干什么"。"""
    try:
        import ctypes
        from ctypes import wintypes
        pid = wintypes.DWORD()
        ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid.value)
        if not h:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(1024)
            if ctypes.windll.kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                return os.path.basename(buf.value)
        finally:
            ctypes.windll.kernel32.CloseHandle(h)
    except Exception:
        pass
    try:
        import win32gui
        import win32process
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        return f"pid{pid}"
    except Exception:
        return ""


def foreground_info():
    """前台窗口的基本信息（毫秒级，不依赖 UIA）。"""
    out = {"title": "", "process": "", "hwnd": 0}
    try:
        import win32gui
        hwnd = win32gui.GetForegroundWindow()
        out["hwnd"] = int(hwnd or 0)
        if hwnd:
            out["title"] = (win32gui.GetWindowText(hwnd) or "").strip()
            out["process"] = _process_name(hwnd)
    except Exception:
        pass
    return out


def _junk(s):
    """过滤掉不是"内容"的字符串（URL、路径、token、超长串）。"""
    if not s:
        return True
    if "://" in s or s.startswith("file:"):
        return True
    if len(s) > 160 and " " not in s[:160]:
        return True
    if s.count("%") > 3 or s.count("=") > 6:
        return True
    if s.strip() in ("Program Manager", "Desktop", "任务栏", "Taskbar"):
        return True
    return False


_CHROME_RE = re.compile(r"^[\u4e00-\u9fffA-Za-z0-9 ]{1,8}[（(][A-Za-z]?[)）]?$")
_CHROME_WORDS = {
    "最小化", "最大化", "还原", "关闭", "搜索", "筛选", "设置", "更多", "返回",
    "前进", "刷新", "主页", "标签页栏", "地址栏", "工具栏", "菜单栏", "状态栏",
    "扩展", "下载", "书签", "历史记录", "新建标签页", "调整导航宽度",
    "收起侧边栏", "展开侧边栏", "工作区", "侧边栏", "导航栏",
}


def _is_chrome(s):
    """这条字符串是不是纯界面零件（菜单项 / 按钮 / 栏位名）。"""
    t = s.strip()
    if t in _CHROME_WORDS or _CHROME_RE.match(t):
        return True
    return False


def _meaningful_len(text):
    """有效内容字数：去掉菜单/按钮/栏位名之后还剩多少字。"""
    if not text:
        return 0
    total = 0
    for chunk in str(text).split(" | "):
        if not chunk or _is_chrome(chunk):
            continue
        total += len(chunk)
    return total


def uia_text(max_chars=MAX_CHARS, budget_s=BUDGET_S, hwnd=None):
    """从前台（或指定）窗口的 UI Automation 树里抽文字。"""
    try:
        import uiautomation as auto
    except Exception:
        return ""
    try:
        auto.SetGlobalSearchTimeout(0.6)
    except Exception:
        pass
    t0 = time.time()
    chunks, seen = [], set()
    total = 0

    def walk(ctrl, depth):
        nonlocal total
        if depth > DEEP_DEPTH or total >= MAX_NODES or time.time() - t0 > budget_s:
            return
        if total >= max_chars:
            return
        try:
            name = (ctrl.Name or "").strip()
        except Exception:
            name = ""
        if name and len(name) > 1 and name not in seen and not _junk(name) \
                and not _is_chrome(name):
            seen.add(name)
            chunks.append(name)
            total += len(name) + 1
        try:
            v = ctrl.GetValuePattern().Value
        except Exception:
            v = None
        if v and isinstance(v, str):
            v = v.strip()
            if len(v) > 1 and v not in seen and not _junk(v) and not _is_chrome(v):
                seen.add(v)
                chunks.append(v)
                total += len(v) + 1
        try:
            children = ctrl.GetChildren()
        except Exception:
            children = []
        for c in children:
            if total >= max_chars or time.time() - t0 > budget_s:
                return
            walk(c, depth + 1)

    try:
        root = auto.ControlFromHandle(hwnd) if hwnd else auto.GetForegroundControl()
        if root:
            walk(root, 0)
    except Exception:
        pass
    text = " | ".join(chunks)
    return text[:max_chars]


def uia_locate(query, max_hits=5, hwnd=None):
    """按文字找 UIA 控件，返回屏幕坐标（逻辑像素）。"""
    try:
        import uiautomation as auto
    except Exception:
        return []
    try:
        auto.SetGlobalSearchTimeout(0.5)
    except Exception:
        pass
    q = (query or "").strip().lower()
    if not q:
        return []
    hits = []
    t0 = time.time()

    def consider(ctrl, depth):
        if len(hits) >= max_hits or time.time() - t0 > 0.8:
            return
        try:
            name = (ctrl.Name or "").strip()
        except Exception:
            name = ""
        if name and q in name.lower() and not _junk(name):
            try:
                r = ctrl.BoundingRectangle
                w, h = int(r.right - r.left), int(r.bottom - r.top)
                if w > 0 and h > 0 and w < 4000 and h < 4000:
                    hits.append({
                        "text": name[:60],
                        "x": int(r.left + w // 2),
                        "y": int(r.top + h // 2),
                        "w": w, "h": h,
                        "type": str(getattr(ctrl, "ControlTypeName", "") or ""),
                    })
            except Exception:
                pass
        if depth >= DEEP_DEPTH:
            return
        try:
            children = ctrl.GetChildren()
        except Exception:
            children = []
        for c in children:
            if len(hits) >= max_hits or time.time() - t0 > 0.8:
                return
            consider(c, depth + 1)

    try:
        root = auto.ControlFromHandle(hwnd) if hwnd else auto.GetForegroundControl()
        if root:
            consider(root, 0)
    except Exception:
        pass
    return hits


def uia_locate_text(query, max_hits=5, hwnd=None):
    """uia_locate 的自然语言包装（给 LLM 的工具用）。"""
    hits = uia_locate(query, max_hits=max_hits, hwnd=hwnd)
    if not hits:
        return f"没找到文字含「{query}」的控件。"
    lines = [f"“{h['text']}”中心坐标 ({h['x']},{h['y']}) 尺寸 {h['w']}x{h['h']}"
             for h in hits]
    return "找到 " + str(len(hits)) + " 个：" + "；".join(lines)


def read_elements(max_hits=40, hwnd=None, use_ocr=None) -> dict:
    """一次读出「文字在哪」——文字和图像坐标绑在一起。"""
    import ctypes
    elements = []
    sources = []
    raw_parts = []
    seen = set()

    try:
        import uiautomation as auto
        try:
            auto.SetGlobalSearchTimeout(0.6)
        except Exception:
            pass
        root = auto.ControlFromHandle(hwnd) if hwnd else auto.GetForegroundControl()
        t0 = time.time()
        collected = 0

        def walk(ctrl, depth):
            nonlocal collected
            if collected >= max_hits or time.time() - t0 > 0.9:
                return
            try:
                name = (ctrl.Name or "").strip()
            except Exception:
                name = ""
            if name and not _junk(name) and _meaningful_len(name) >= 1:
                try:
                    r = ctrl.BoundingRectangle
                    if r and r.right > r.left and r.bottom > r.top:
                        key = (name[:40], int(r.left), int(r.top))
                        if key not in seen:
                            seen.add(key)
                            elements.append({
                                "text": name[:80],
                                "rect": [int(r.left), int(r.top), int(r.right), int(r.bottom)],
                                "source": "uia",
                                "role": str(getattr(ctrl, "ControlTypeName", "") or ""),
                            })
                            raw_parts.append(name[:80])
                            collected += 1
                except Exception:
                    pass
            if depth >= 5:
                return
            try:
                children = ctrl.GetChildren()
            except Exception:
                children = []
            for c in children:
                if collected >= max_hits or time.time() - t0 > 0.9:
                    return
                walk(c, depth + 1)

        if root:
            walk(root, 0)
            if elements:
                sources.append("uia")
    except Exception:
        pass

    if use_ocr is None:
        use_ocr = _ocr_enabled()
    if use_ocr and (not elements or len(elements) < 5):
        try:
            target_hwnd = hwnd
            if not target_hwnd:
                info = foreground_info()
                target_hwnd = info.get("hwnd")
            if target_hwnd:
                _ocr_refresh(target_hwnd, "")
                c = _OCR_CACHE
                for b in (c.get("boxes") or []):
                    if len(b) < 5:
                        continue
                    t, x0, y0, x1, y1 = b[0], int(b[1]), int(b[2]), int(b[3]), int(b[4])
                    t = (t or "").strip()
                    if not t:
                        continue
                    key = (t[:40], x0, y0)
                    if key in seen:
                        continue
                    seen.add(key)
                    elements.append({
                        "text": t[:80],
                        "rect": [x0, y0, x1, y1],
                        "source": "ocr",
                        "role": "text",
                    })
                    raw_parts.append(t[:80])
                if any(e["source"] == "ocr" for e in elements):
                    sources.append("ocr")
        except Exception:
            pass

    try:
        user32 = ctypes.windll.user32
        sw, sh = int(user32.GetSystemMetrics(0)), int(user32.GetSystemMetrics(1))
    except Exception:
        sw, sh = 1920, 1080

    return {
        "elements": elements[:max_hits],
        "image_size": [sw, sh],
        "raw_text": " | ".join(raw_parts)[:4000],
        "sources": sources,
    }


def observe(max_chars=MAX_CHARS, use_ocr=None):
    """一次完整观察：前台程序 + 标题 + 窗口内文字。"""
    info = foreground_info()
    info["text"] = uia_text(max_chars=max_chars) if info.get("hwnd") else ""
    info["ocr"] = False
    if use_ocr is None:
        use_ocr = _ocr_enabled()
    if use_ocr and info.get("hwnd"):
        if _meaningful_len(info.get("text")) < OCR_USE_BELOW:
            got = ocr_text(info["hwnd"], info.get("title") or "")
            if got:
                merged, seen = [], set()
                for chunk in (info.get("text") or "").split(" | ") + got.split(" | "):
                    c = chunk.strip()
                    if c and c not in seen:
                        seen.add(c)
                        merged.append(c)
                info["text"] = " | ".join(merged)[:max_chars]
                info["ocr"] = True
    info["ts"] = time.time()
    return info


def _cfg_free():
    """读 config.json 的 vision.free 段（带 mtime 缓存，改配置不用重启）。"""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config.json")
    global _CFG_MT, _CFG_FREE
    try:
        mt = os.path.getmtime(path)
    except Exception:
        return _CFG_FREE
    if mt != _CFG_MT:
        _CFG_MT = mt
        try:
            import json
            with open(path, encoding="utf-8") as f:
                cfg = json.load(f)
            v = ((cfg.get("vision") or {}).get("free") or {})
            if isinstance(v, dict):
                _CFG_FREE = v
        except Exception:
            pass
    return _CFG_FREE


def _ocr_enabled():
    return bool(_cfg_free().get("ocr_fallback", True))


def _ocr_interval_s():
    try:
        return float(_cfg_free().get("ocr_interval_s", OCR_INTERVAL_S) or OCR_INTERVAL_S)
    except Exception:
        return OCR_INTERVAL_S


def ocr_anchors(max_items: int = 6):
    """OCR 文字的位置锚点：[{"text":..., "anchor":"格(12,30)"}, ...]。"""
    c = _OCR_CACHE
    if not c.get("boxes") or (time.time() - float(c.get("ts") or 0)) > OCR_FRESH_S:
        return []
    try:
        import spatial_map
    except Exception:
        return []
    out = []
    for b in c["boxes"][:max_items]:
        try:
            anchor = spatial_map.describe_box(b["x0"], b["y0"], b["x1"], b["y1"])
            out.append({"text": b["text"], "anchor": anchor})
        except Exception:
            continue
    return out


def to_sentence_prompt(obs):
    """把观察结果拼成给文本大脑的一句话（它只认文字）。"""
    app = obs.get("process") or "未知程序"
    title = obs.get("title") or ""
    text = (obs.get("text") or "").strip()
    if not title and not text:
        return ""
    parts = [f"前台程序: {app}", f"窗口标题: {title}"]
    ts = obs.get("ts")
    if ts:
        age = max(0.0, time.time() - float(ts))
        if age >= 3.0:
            parts.append(f"[观察于 {age:.0f}s 前，画面可能已变化]")
    if text:
        parts.append(f"窗口内可见文字: {text}")
    try:
        anchors = ocr_anchors(6)
        if anchors:
            loc = "；".join(f"“{a['text']}”@{a['anchor']}" for a in anchors)
            parts.append(f"文字位置（视网膜格坐标）: {loc}")
    except Exception:
        pass
    return "\n".join(parts)


if __name__ == "__main__":
    print("=== 前台窗口 ===")
    fi = foreground_info()
    print(f"程序: {fi['process']}  标题: {fi['title']}")
    t0 = time.time()
    txt = uia_text()
    print(f"=== 抽取耗时 {time.time() - t0:.2f}s，{len(txt)} 字 ===")
    print(txt[:800] if txt else "（没抽到文字：该程序可能不支持无障碍）")

    print("\n=== 当前打开的所有窗口（供参考）===")
    try:
        import win32gui
        rows = []
        def _cb(hwnd, _):
            if win32gui.IsWindowVisible(hwnd):
                t = (win32gui.GetWindowText(hwnd) or "").strip()
                if t and len(t) > 1:
                    rows.append((_process_name(hwnd), t))
            return True
        win32gui.EnumWindows(_cb, None)
        for p, t in rows[:12]:
            print(f"  {p:<22} {t[:60]}")
    except Exception as e:
        print("  枚举失败:", e)