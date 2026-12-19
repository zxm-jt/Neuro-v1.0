"""screen_reader.py —— 把「屏幕」变成文字（不是图片）。

【为什么不用 VLM 看图】
这台机器只有 Iris Xe 核显，CPU 跑 3B 视觉模型单帧要 10~30 秒，
做不了"陪看"。而"她在看我在干什么"这件事，本质只需要知道：
  前台是什么程序、什么窗口标题、里面有哪些文字（文件名/报错/代码/网页正文）。
这些用 Windows UI Automation 直接就能拿到，毫秒级、零成本、比 VLM 认小字更准。

【成本模型】
一帧抽 300~800 字文本 → 文本 token 便宜到可以忽略；
VLM 一帧是上千 image token，还要等十几秒。差别就在这里。

【能力边界·必须知道】
· UIA 只对"实现了无障碍"的程序有效：VS Code / Chrome / Edge / 记事本 /
  Office / 资源管理器 都很好；游戏、部分 Electron 应用、自绘界面拿不到。
· 拿不到时返回的 text 为空，调用方应视为"这一帧没有可用信息"，不要瞎猜。
· OCR 兜底是可选增强（需要 rapidocr_onnxruntime），默认不开。
"""

import os
import re
import time

MAX_NODES = 500          # 单次遍历节点上限，防某些应用树太大拖死
MAX_CHARS = 1200         # 抽到的文本上限，喂给 LLM 足够，也不烧 token
DEEP_DEPTH = 7           # 往下走几层
BUDGET_S = 1.2           # 单次抽取时间预算

# ============ OCR 兜底（可选依赖 rapidocr + onnxruntime）============
# 【为什么需要】UIA 只能读"实现了无障碍"的程序。游戏、自绘界面、
# 部分 Electron 应用（包括 WorkBuddy 自己）里 UIA 是空的，这时只能靠看图识字。
# 【为什么不放在主链路】实测 i5-12500H 上 1280 宽一帧 1.5~1.7 秒（4 线程），
# 放在 observe() 里同步跑会把整条视觉链路堵死。所以它跑在后台线程，
# 结果带时间戳缓存，下一次观察直接拿来用——延迟为零，她只是"慢半拍"。
OCR_MAX_SIDE = 1280      # 送进模型的图最长边（再大不会更准，只会更慢）
OCR_THREADS = 4          # onnxruntime 线程数（16 逻辑核，给 4 个够用且不抢资源）
OCR_INTERVAL_S = 8.0     # 后台最多这么久刷新一次
OCR_FRESH_S = 20.0       # 缓存文本的有效期：超过就当作"过期"，不再奉给大脑
OCR_USE_BELOW = 120      # 有效内容少于这么多字 → 才需要 OCR 补（菜单按钮不算）
OCR_MAX_CHARS = 900
_CFG_MT = 0.0
_CFG_FREE = {}

_OCR_LOCK = None
_OCR_ENGINE = None
_OCR_TRIED = False
_OCR_BUSY = False
_OCR_CACHE = {"hwnd": 0, "title": "", "text": "", "ts": 0.0, "boxes": [], "rect": None}


def _ocr_extract_boxes(res, scale=(1.0, 1.0)):
    """从 rapidocr 结果里抠出 (text, x0,y0,x1,y1)。

    版本差异大（.txts+.boxes / .res 三元组 / 对象带 .box），逐个试；
    抠不到就返回 []——位置锚点是增强，不是主链路，绝不能因为它崩。
    坐标乘 scale 还原到窗口像素（OCR 前可能缩放过）。
    """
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
    # 窗口相对 → 屏幕绝对（spatial_map 的坐标系）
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
        # 【空结果也要记时间】否则这一帧没读出字，下一帧又会立刻拉起线程，
        # 每 3 秒白烧 2 秒 CPU。空结果同样受 ocr_interval_s 限频。
        _OCR_CACHE.update({"hwnd": int(hwnd or 0), "title": title or "",
                           "text": text or "", "ts": time.time(),
                           "boxes": boxes or [], "rect": rect})
    except Exception as e:
        print(f"[screen_reader] OCR 失败: {e}", flush=True)
    finally:
        with _lock():
            _OCR_BUSY = False


def ocr_text(hwnd=None, title=""):
    """拿 OCR 文本（缓存的）。

    命中条件：同一窗口 + 缓存未过期。不命中时立刻返回 ""，
    同时在后台起一个线程去刷新，下一帧就有新内容。
    这样 observe() 永远不会被 OCR 拖住。
    """
    hwnd = int(hwnd or 0)
    c = _OCR_CACHE
    fresh = (c["text"] and c["hwnd"] == hwnd
             and (time.time() - c["ts"]) <= OCR_FRESH_S)
    if fresh:
        return c["text"]
    if ocr_available():
        # 过期或换窗口了 → 后台补一次（限频，避免狂刷）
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
        h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid.value)  # QUERY_LIMITED_INFORMATION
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
    """过滤掉不是"内容"的字符串（URL、路径、token、超长串）。

    Electron / 浏览器会把 document URL、accessibility 节点路径塞进 Name，
    这些喂给 LLM 只会制造噪声，还会白烧 token。
    """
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


# 【为什么要判"界面噪声"】Electron 应用（WorkBuddy、Discord 这类）UIA 不是空的，
# 它会把菜单栏、窗口按钮老老实实报上来：「编辑(E) | 窗口(W) | 最小化 | 关闭」。
# 字数够多，但一个字都不是"他在干什么"。按字数判断就会漏掉整块正文，
# 所以这里按"有效内容字数"判断，界面噪声单列。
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
    """从前台（或指定）窗口的 UI Automation 树里抽文字。

    只取 Name（控件文本）与 Value（输入框内容），按出现顺序去重拼接。
    带时间预算：宁可少抽，也不能让主对话等它。
    """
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
    """按文字找 UIA 控件，返回屏幕坐标（逻辑像素）。

    【2026-12-05 用户拍板】放弃拟人化向量运动，改回「读坐标 → 直接 moveTo」。
    本函数就是「读坐标」：Name 含 query 的控件 → BoundingRectangle 中心。
    返回 [{"text","x","y","w","h","type"}, ...]，x/y 是可直接点的中心点。
    找不到返回 []。不调 VLM，毫秒级。
    """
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
    """【2026-12-05 图+文+位置统一】一次读出「文字在哪」——文字和图像坐标绑在一起。

    用户硬需求：读图像时顺带把文字也读了，不能只读纯文字导致和图像照应不上。
    统一 schema（给 vision/LLM/定位共用）：
      {
        "elements": [{"text","rect":[x0,y0,x1,y1],"source":"uia|ocr","role"}, ...],
        "image_size": [w, h],   # 逻辑屏幕
        "raw_text": "...",      # 纯拼接（兼容旧调用）
        "sources": ["uia","ocr"]
      }
    坐标是屏幕逻辑像素，可直接给 mouse_move 用。
    """
    import ctypes
    elements = []
    sources = []
    raw_parts = []
    seen = set()

    # —— L1 UIA：有无障碍的应用，带 BoundingRectangle ——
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

    # —— L2 OCR：自绘/游戏，文字+box（屏幕像素） ——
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
                    # b = (text, x0, y0, x1, y1)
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
    """一次完整观察：前台程序 + 标题 + 窗口内文字。

    text 为空表示"这一帧没读到东西"，调用方不要编。
    OCR 是否参与：默认看配置 vision.free.ocr_fallback，也可显式传 use_ocr。
    """
    info = foreground_info()
    info["text"] = uia_text(max_chars=max_chars) if info.get("hwnd") else ""
    info["ocr"] = False
    if use_ocr is None:
        use_ocr = _ocr_enabled()
    if use_ocr and info.get("hwnd"):
        if _meaningful_len(info.get("text")) < OCR_USE_BELOW:
            # UIA 几乎没东西 → 该程序八成是自绘/游戏/Electron，只能看图识字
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
    """OCR 文字的位置锚点：[{"text":..., "anchor":"格(12,30)"}, ...]。

    【延迟对齐的关键一环】框是屏幕像素，锚点换算成与视网膜 78×77 同一套
    格坐标（spatial_map）——于是"文字在图里的位置"和"感光细胞看到的位置"
    是同一个空间，文本大脑拿到 `“错误”@格(12,30)` 就能和画面对上。
    缓存过期（>OCR_FRESH_S）就返回 []：宁可没有锚点，不给旧位置。
    """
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
    """把观察结果拼成给文本大脑的一句话（它只认文字）。

    【2026-12-04 延迟对齐】带上观察年龄与 OCR 位置锚点：
    · 视觉 API 的观察比画面晚 5~40s，文本大脑必须知道"这是几秒前的画面"；
    · 文字带 @格(r,c) 锚点，和视网膜/训练面板共用一套空间坐标。
    """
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


def element_at(x: int, y: int, max_hits: int = 60):
    """2026-12-18：返回包含 (x,y) 的最小 UIA/OCR 元素（dict: text/role/rect），找不到返回 None。"""
    # 2 秒缓存：motor 25Hz 每轮都查 UIA 会把点击拖慢（用户实测反应超慢）
    import time as _t
    _ck = (int(x) // 8, int(y) // 8)
    _c = globals().get("_ELEM_CACHE", {}).get(_ck)
    if _c and _t.time() - _c[0] < 2.0:
        return _c[1]
    _cache = globals().setdefault("_ELEM_CACHE", {})
    try:
        d = read_elements(max_hits=max_hits)
        els = d.get("elements") or []
        best = None
        for e in els:
            r = e.get("rect") or [0, 0, 0, 0]
            if r[0] <= x <= r[2] and r[1] <= y <= r[3]:
                area = max(1, int(r[2]) - int(r[0])) * max(1, int(r[3]) - int(r[1]))
                if best is None or area < best[0]:
                    best = (area, e)
        res = best[1] if best else None
    except Exception:
        res = None
    _cache[_ck] = (_t.time(), res)
    if len(_cache) > 64:
        _cache.clear()
    return res
