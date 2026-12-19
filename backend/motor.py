# -*- coding: utf-8 -*-
"""motor.py -- 果蝇脑驱动运动的效应器（连续速度 → 小步位移）。

【与旧路径的区别】
旧：程序读目标坐标 → 一次 SetCursorPos 瞬移过去。
新：脑每一步给出速度意图 (vx, vy ∈ [-1,1]) 与"动不动"的内在闸门 gain
    （见 flybridge/motor.py），这里按 25Hz 把它积分成每帧几像素的位移，
    并把新的光标位置作为本体感觉回传给脑 → 下一帧视觉误差重新算。
    没有任何一步是"目标坐标 → 直接设过去"。

【安全边界（只否决不点火）】
  · 用户 1.5s 内有任何键鼠输入 → 让位（不抢白色光标）
  · 脑状态过期（>1.5s 拿不到新快照）→ 不动
  · gain 低于阈值 → 不动（算法只能压低，不能凭空造出运动）
  · 每周期位移上限 max_step_px（不会瞬移）
  任何异常 → 本周期不动，绝不影响主对话链路。

【实现】Windows 直接走 user32（ctypes，零子进程、零 PowerShell），
  GetCursorPos / SetCursorPos / GetLastInputInfo / GetSystemMetrics。
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_CFG_PATH = _ROOT / "config.json"

_DEFAULTS = {
    "enabled": True,
    "hz": 25.0,
    "speed_px_s": 620.0,
    "yield_ms": 1500,
    "max_step_px": 36.0,
    "min_gain": 0.30,
    # 【2026-12-18 伸出口器 → 左键单击】由脑 click 读出驱动（见 flybridge/motor.py）
    "click": True,
    "click_threshold": 0.70,     # click 读数 >= 这个才按（脑自己"想吃/想点"）
    "click_cooldown_ms": 900,    # 两次点击最短间隔
    "click_max_speed": 0.20,     # 还在快速移动时不点（先停稳，像伸喙前先站定）
    # 【2026-12-18 扩展】右键（另一侧口器/踢腿）与上下滚动（前进/后退群）
    "rclick": True,
    "rclick_threshold": 0.70,
    "rclick_cooldown_ms": 1000,
    "rclick_max_speed": 0.20,
    "scroll": True,
    "scroll_threshold": 0.50,    # |scroll| >= 这个才滚（scroll>0 上滚，<0 下滚）
    "scroll_cooldown_ms": 800,
    "scroll_max_speed": 0.25,
    "scroll_notches": 2,         # 一次动作滚几格（每格 120 = Windows WHEEL_DELTA）
}

_LOCK = threading.Lock()
_STATE = {"thread": None, "stop": None, "cfg_mtime": 0.0, "cfg": {},
          "moved": 0, "clicked": 0, "rclicked": 0, "scrolled": 0,
          "last": {}, "err": "", "enabled_at": 0.0,
          # 【2026-12-19】用户接管开关：False = Neuro 立刻失去鼠标键盘控制能力
          # （MOUSE 按钮 / Win+Esc / Ctrl+Shift+M → 主进程 POST /v1/input_enabled）。
          # 与 config.motor.enabled 不同：后者是功能总开关，这个是用户实时接管。
          "user_enabled": True}


def set_user_enabled(v: bool) -> bool:
    """用户接管开关（线程安全）。False 时 _loop 下一帧（≤40ms）立刻停止一切
    移动/点击/滚动，不看脑状态、不碰光标。再次开启恢复。"""
    v = bool(v)
    with _LOCK:
        _STATE["user_enabled"] = v
    return v


def user_enabled() -> bool:
    with _LOCK:
        return bool(_STATE.get("user_enabled", True))


def _cfg() -> dict:
    try:
        mt = _CFG_PATH.stat().st_mtime
    except OSError:
        return dict(_DEFAULTS)
    with _LOCK:
        if _STATE["cfg"] and mt == _STATE["cfg_mtime"]:
            return _STATE["cfg"]
    cfg = dict(_DEFAULTS)
    try:
        raw = json.loads(_CFG_PATH.read_text(encoding="utf-8"))
        got = raw.get("motor") or {}
        if isinstance(got, dict):
            cfg.update({k: v for k, v in got.items() if not str(k).startswith("_")})
    except Exception:
        pass
    with _LOCK:
        _STATE["cfg"] = cfg
        _STATE["cfg_mtime"] = mt
    return cfg


# ---------------- Windows 输入原语（ctypes） ----------------
_WIN = {"ok": False, "u32": None}


def _win():
    if _WIN["ok"]:
        return _WIN["u32"]
    if os.name != "nt":
        return None
    try:
        import ctypes
        u32 = ctypes.windll.user32
        _WIN["u32"] = u32
        _WIN["ok"] = True
        return u32
    except Exception:
        return None


def screen_bounds() -> tuple:
    """虚拟桌面边界 (left, top, width, height)；失败给 0,0,1920,1080。"""
    u32 = _win()
    if u32 is None:
        return (0, 0, 1920, 1080)
    try:
        L = int(u32.GetSystemMetrics(76))
        T = int(u32.GetSystemMetrics(77))
        W = int(u32.GetSystemMetrics(78))
        H = int(u32.GetSystemMetrics(79))
        if W <= 0 or H <= 0:
            W, H, L, T = 1920, 1080, 0, 0
        return (L, T, W, H)
    except Exception:
        return (0, 0, 1920, 1080)


def cursor_pos() -> tuple | None:
    u32 = _win()
    if u32 is None:
        return None
    try:
        import ctypes
        from ctypes import wintypes
        pt = wintypes.POINT()
        if u32.GetCursorPos(ctypes.byref(pt)):
            return int(pt.x), int(pt.y)
    except Exception:
        pass
    return None


def set_cursor_pos(x: int, y: int) -> bool:
    u32 = _win()
    if u32 is None:
        return False
    try:
        return bool(u32.SetCursorPos(int(x), int(y)))
    except Exception:
        return False


def user_idle_ms() -> float:
    """距用户最后一次键鼠输入多少毫秒（GetLastInputInfo）。"""
    u32 = _win()
    if u32 is None:
        return 1e9
    try:
        import ctypes
        from ctypes import wintypes

        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

        lii = LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if not u32.GetLastInputInfo(ctypes.byref(lii)):
            return 1e9
        tick = int(u32.GetTickCount64() & 0xFFFFFFFF) if hasattr(u32, "GetTickCount64") else int(u32.GetTickCount())
        d = (tick - int(lii.dwTime)) & 0xFFFFFFFF
        return float(d)
    except Exception:
        return 1e9


def _brain_base() -> str:
    base = "http://127.0.0.1:6007"
    try:
        import drive_client as _dc
        base = str(getattr(_dc, "DEFAULT_URL", base) or base)
    except Exception:
        pass
    return base.rstrip("/")


def _fetch_state(timeout: float = 0.08) -> dict | None:
    """直接取脑快照（不走 drive_client 的 200ms 缓存 —— 运动要 25Hz 新鲜度）。
    超时很短：脑慢一点也不该让光标卡住等待。"""
    try:
        import urllib.request
        with urllib.request.urlopen(_brain_base() + "/out", timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def _post_proprio(x: float, y: float) -> None:
    """本体感觉回传给脑（0..1 归一化）。失败静默（脑仍能用上次位置）。"""
    try:
        import urllib.request
        data = json.dumps({"x": round(x, 5), "y": round(y, 5)}).encode("utf-8")
        req = urllib.request.Request(_brain_base() + "/proprio", data=data,
                                     headers={"Content-Type": "application/json"},
                                     method="POST")
        with urllib.request.urlopen(req, timeout=0.25):
            pass
    except Exception:
        pass


def do_click() -> bool:
    """左键单击（按下+抬起）。user32.mouse_event，零子进程。"""
    u32 = _win()
    if u32 is None:
        return False
    try:
        u32.mouse_event(0x0002, 0, 0, 0, 0)   # LEFTDOWN
        time.sleep(0.02)
        u32.mouse_event(0x0004, 0, 0, 0, 0)   # LEFTUP
        return True
    except Exception:
        return False


def do_rclick() -> bool:
    """右键单击（按下+抬起）。"""
    u32 = _win()
    if u32 is None:
        return False
    try:
        u32.mouse_event(0x0008, 0, 0, 0, 0)   # RIGHTDOWN
        time.sleep(0.02)
        u32.mouse_event(0x0010, 0, 0, 0, 0)   # RIGHTUP
        return True
    except Exception:
        return False


def do_scroll(notches: int) -> bool:
    """滚轮滚动。notches>0 向上滚，<0 向下滚（每格 120）。"""
    u32 = _win()
    if u32 is None:
        return False
    try:
        n = int(notches)
        if n == 0:
            return False
        delta = 120 if n > 0 else -120
        for _ in range(max(1, min(12, abs(n)))):
            u32.mouse_event(0x0800, 0, 0, delta, 0)   # MOUSEEVENTF_WHEEL
            time.sleep(0.03)
        return True
    except Exception:
        return False


def _ui_learn():
    """后果学习模块（可选；导入失败不影响运动本身）。"""
    try:
        import ui_learn as _m
        return _m
    except Exception:
        return None


def _loop(stop: threading.Event):
    last_proprio = 0.0
    last_click = 0.0
    last_rclick = 0.0
    last_scroll = 0.0
    while not stop.is_set():
        t0 = time.time()
        cfg = _cfg()
        # 【2026-12-19 应急】程序目录存在 .stop_motor 文件 → 立刻不移动（用户可随时手动刹车）
        try:
            if os.path.exists(str(_ROOT / ".stop_motor")):
                stop.wait(period)
                continue
        except Exception:
            pass
        try:
            period = 1.0 / max(2.0, min(60.0, float(cfg.get("hz", 25.0) or 25.0)))
        except Exception:
            period = 0.04
        # 【2026-12-19】用户关闭了鼠标（MOUSE: OFF / Win+Esc）→ 立刻停手：
        # 这一帧不取脑状态、不积分位移、不做点击/右键/滚动。开关恢复后自动续上。
        with _LOCK:
            _ue = bool(_STATE.get("user_enabled", True))
        if not _ue:
            stop.wait(period)
            continue
        try:
            if not cfg.get("enabled", True):
                stop.wait(period)
                continue
            raw = _fetch_state() or {}
            motor = raw.get("motor") or {}
            fresh = bool(motor)
            gain = float(motor.get("gain", 0.0) or 0.0)
            vx = float(motor.get("vx", 0.0) or 0.0)
            vy = float(motor.get("vy", 0.0) or 0.0)
            idle = user_idle_ms()
            cfg_idle = float(cfg.get("yield_ms", 1500) or 1500)
            moving = False
            pos = cursor_pos()
            if fresh and pos is not None and gain >= float(cfg.get("min_gain", 0.30) or 0.30) \
                    and idle >= cfg_idle and (abs(vx) + abs(vy)) > 0.02:
                L, T, W, H = screen_bounds()
                px, py = pos
                # 断网/错位保护：光标必须在虚拟桌面内
                if L <= px < L + W and T <= py < T + H:
                    dt = max(0.005, min(0.2, time.time() - t0 if t0 else period))
                    dt = period if dt <= 0 else dt
                    spd = float(cfg.get("speed_px_s", 620.0) or 620.0)
                    dx = vx * spd * dt
                    dy = vy * spd * dt
                    cap = float(cfg.get("max_step_px", 36.0) or 36.0)
                    if abs(dx) > cap:
                        dx = cap if dx > 0 else -cap
                    if abs(dy) > cap:
                        dy = cap if dy > 0 else -cap
                    nx = int(max(L, min(L + W - 1, px + dx)))
                    ny = int(max(T, min(T + H - 1, py + dy)))
                    if (nx, ny) != (px, py) and set_cursor_pos(nx, ny):
                        moving = True
                        with _LOCK:
                            _STATE["moved"] += 1
                        pos = (nx, ny)
            # ---- 伸出口器 → 左键单击 ----
            # 条件（全部来自脑/安全闸，算法不替她决定）：click 读数够高 +
            # 她想动（gain 过阈）+ 此刻速度意图低（站定了）+ 用户让位 +
            # 冷却已过。clicked 只是结果，供 status 与后续学习归因用。
            now = time.time()
            clicked = False
            rclicked = False
            scrolled = False
            acted = False
            spd_now = abs(vx) + abs(vy)
            gate_ok = (fresh and gain >= float(cfg.get("min_gain", 0.30) or 0.30)
                       and idle >= cfg_idle)
            try:
                ul = _ui_learn()
                tok = None
                # --- 左键（伸出口器）---
                csig = float(motor.get("click", 0.0) or 0.0)
                try:
                    import outcome_model as _om_c
                    if pos is not None and csig >= float(cfg.get("click_threshold", 0.70) or 0.70):
                        _key = None
                        try:
                            import screen_reader as _sr_c
                            _el = _sr_c.element_at(pos[0], pos[1])
                            if _el and _el.get("text"):
                                _key = _om_c.obj_key(_el.get('role',''), str(_el.get('text',''))[:40], "click")
                        except Exception:
                            _key = None
                        if _key is None:
                            _key = _om_c.key_from_xy(pos[0], pos[1], "click")
                        if not _om_c.allowed(_key, "click"):
                            csig = 0.0   # 学到的 Q<=0：这个物体点下去没好处 → 脑的 click 冲动被价值门拦下
                except Exception:
                    pass
                if (not acted and bool(cfg.get("click", True)) and gate_ok
                        and csig >= float(cfg.get("click_threshold", 0.70) or 0.70)
                        and spd_now <= float(cfg.get("click_max_speed", 0.20) or 0.20)
                        and (now - last_click) * 1000.0 >= float(cfg.get("click_cooldown_ms", 900) or 900)):
                    if pos is not None and ul is not None:
                        tok = ul.begin("click", pos[0], pos[1])
                    if do_click():
                        clicked = True
                        acted = True
                        last_click = now
                        if ul is not None:
                            ul.commit(tok)
                        with _LOCK:
                            _STATE["clicked"] += 1
                    elif ul is not None:
                        ul.cancel(tok)
                # --- 右键（另一侧口器 / kick）---
                rsig = float(motor.get("rclick", 0.0) or 0.0)
                try:
                    import outcome_model as _om_r
                    if pos is not None and not _om_r.allowed(_om_r.key_from_xy(pos[0], pos[1], "rclick"), "rclick"):
                        rsig = 0.0
                except Exception:
                    pass
                if (not acted and bool(cfg.get("rclick", True)) and gate_ok
                        and rsig >= float(cfg.get("rclick_threshold", 0.70) or 0.70)
                        and spd_now <= float(cfg.get("rclick_max_speed", 0.20) or 0.20)
                        and (now - last_rclick) * 1000.0 >= float(cfg.get("rclick_cooldown_ms", 1000) or 1000)):
                    if pos is not None and ul is not None:
                        tok = ul.begin("rclick", pos[0], pos[1])
                    if do_rclick():
                        rclicked = True
                        acted = True
                        last_rclick = now
                        if ul is not None:
                            ul.commit(tok)
                        with _LOCK:
                            _STATE["rclicked"] += 1
                    elif ul is not None:
                        ul.cancel(tok)
                # --- 上下滚动（前进/后退群）---
                ssig = float(motor.get("scroll", 0.0) or 0.0)
                try:
                    import outcome_model as _om_s
                    if pos is not None and not _om_s.allowed(_om_s.key_from_xy(pos[0], pos[1], "scroll"), "scroll"):
                        ssig = 0.0
                except Exception:
                    pass
                if (not acted and bool(cfg.get("scroll", True)) and gate_ok
                        and abs(ssig) >= float(cfg.get("scroll_threshold", 0.50) or 0.50)
                        and spd_now <= float(cfg.get("scroll_max_speed", 0.25) or 0.25)
                        and (now - last_scroll) * 1000.0 >= float(cfg.get("scroll_cooldown_ms", 800) or 800)):
                    notches = int(cfg.get("scroll_notches", 2) or 2)
                    if ssig < 0:
                        notches = -abs(notches)
                    if pos is not None and ul is not None:
                        tok = ul.begin("scroll", pos[0], pos[1])
                    if do_scroll(notches):
                        scrolled = True
                        acted = True
                        last_scroll = now
                        if ul is not None:
                            ul.commit(tok, delay_ms=max(460, float(cfg.get("click_cooldown_ms", 900) or 900) * 0.5))
                        with _LOCK:
                            _STATE["scrolled"] += 1
                    elif ul is not None:
                        ul.cancel(tok)
            except Exception as e:
                with _LOCK:
                    _STATE["err"] = str(e)[:120]
            # 回传本体感觉（光标归一化位置）：移动时每帧，静止时每 0.3s 一次
            if pos is not None and (moving or now - last_proprio >= 0.3):
                L, T, W, H = screen_bounds()
                _post_proprio((pos[0] - L) / max(1.0, float(W)),
                              (pos[1] - T) / max(1.0, float(H)))
                last_proprio = now
            with _LOCK:
                _STATE["last"] = {"t": round(now, 3), "gain": round(gain, 3),
                                  "vx": round(vx, 3), "vy": round(vy, 3),
                                  "moving": bool(moving), "clicked": bool(clicked),
                                  "rclicked": bool(rclicked), "scrolled": bool(scrolled),
                                  "click": round(float(motor.get("click", 0.0) or 0.0), 3),
                                  "rclick": round(float(motor.get("rclick", 0.0) or 0.0), 3),
                                  "scroll": round(float(motor.get("scroll", 0.0) or 0.0), 3),
                                  "idle_ms": int(min(99999, idle)),
                                  "pos": pos}
                _STATE["err"] = ""
        except Exception as e:
            with _LOCK:
                _STATE["err"] = str(e)[:200]
        stop.wait(max(0.005, period - (time.time() - t0)))


def start() -> bool:
    cfg = _cfg()
    if not cfg.get("enabled", True):
        return False
    with _LOCK:
        th = _STATE.get("thread")
        if th is not None and th.is_alive():
            return True
        stop = threading.Event()
        th = threading.Thread(target=_loop, args=(stop,), daemon=True, name="motor")
        _STATE["stop"] = stop
        _STATE["thread"] = th
        th.start()
    return True


def stop():
    st = _STATE.get("stop")
    if st is not None:
        st.set()
    with _LOCK:
        _STATE["thread"] = None
        _STATE["stop"] = None


def status() -> dict:
    enabled = bool(_cfg().get("enabled", True))     # 先取配置（_cfg 自己拿锁，别在锁内重入）
    with _LOCK:
        return {"enabled": enabled,
                "user_enabled": bool(_STATE.get("user_enabled", True)),
                "running": bool(_STATE["thread"] is not None and _STATE["thread"].is_alive()),
                "moved": int(_STATE["moved"]), "clicked": int(_STATE["clicked"]),
                "rclicked": int(_STATE["rclicked"]), "scrolled": int(_STATE["scrolled"]),
                "last": dict(_STATE["last"]),
                "err": _STATE["err"]}
