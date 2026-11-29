"""screen_reader.py —— 把「屏幕」变成文字（不是图片）。"""

import os
import re
import time

MAX_NODES = 500          # 单次遍历节点上限，防某些应用树太大拖死
MAX_CHARS = 1200         # 抽到的文本上限，喂给 LLM 足够，也不烧 token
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
_OCR_CACHE = {"hwnd": 0, "title": "", "text": "", "ts": 0.0}


def _lock():
    global _OCR_LOCK
    if _OCR_LOCK is None:
        import threading
        _OCR_LOCK = threading.Lock()
    return _OCR_LOCK


def ocr_available():

    try:
        import importlib.util
        return importlib.util.find_spec("rapidocr") is not None
    except Exception:
        return False


def _ocr_engine():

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
    eng = _ocr_engine()
    if eng is None:
        return ""
    img = _grab_window(hwnd)
    if img is None:
        return ""
    w, h = img.size
    if max(w, h) > OCR_MAX_SIDE:
        s = OCR_MAX_SIDE / float(max(w, h))
        img = img.resize((max(1, int(w * s)), max(1, int(h * s))))
    res = eng(img)
    txts = getattr(res, "txts", None) or []
    out, seen, total = [], set(), 0
    for s in txts:
        s = (s or "").strip()
        if len(s) < 2 or s in seen or _junk(s):
            continue
        seen.add(s)
        out.append(s)
        total += len(s) + 1
        if total >= OCR_MAX_CHARS:
            break
    return " | ".join(out)[:OCR_MAX_CHARS]


def _ocr_refresh(hwnd, title):

    global _OCR_BUSY
    with _lock():
        if _OCR_BUSY:
            return
        _OCR_BUSY = True
    try:
        text = _ocr_once(hwnd)
        _OCR_CACHE.update({"hwnd": int(hwnd or 0), "title": title or "",
                           "text": text or "", "ts": time.time()})
    except Exception as e:
        print(f"[screen_reader] OCR 失败: {e}", flush=True)
    finally:
        with _lock():
            _OCR_BUSY = False


def ocr_text(hwnd=None, title=""):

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

    t = s.strip()
    if t in _CHROME_WORDS or _CHROME_RE.match(t):
        return True
    return False


def _meaningful_len(text):

    if not text:
        return 0
    total = 0
    for chunk in str(text).split(" | "):
        if not chunk or _is_chrome(chunk):
            continue
        total += len(chunk)
    return total


def uia_text(max_chars=MAX_CHARS, budget_s=BUDGET_S, hwnd=None):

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


def observe(max_chars=MAX_CHARS, use_ocr=None):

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


def to_sentence_prompt(obs):

    app = obs.get("process") or "未知程序"
    title = obs.get("title") or ""
    text = (obs.get("text") or "").strip()
    if not title and not text:
        return ""
    parts = [f"前台程序: {app}", f"窗口标题: {title}"]
    if text:
        parts.append(f"窗口内可见文字: {text}")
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
