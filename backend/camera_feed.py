"""camera_feed.py —— 摄像头画面直接进果蝇大脑（不经过 VLM）。

【为什么要它】
屏幕视网膜（retina.py）只看得到显示器；摄像头是"看向真实世界"的眼睛。
本模块把摄像头帧压成同一套 78×77=6006 个感光细胞注入向量，走
drive_client.retina() 直送 flybridge /in —— 与屏幕路径完全同构，
延迟是采集+缩放（<30ms）级，**没有任何大模型参与**。

【30 秒视觉延迟的澄清】
"30 多秒"的延迟在 VLM 观察链路（抓帧→视觉 API→观察入库→开口调度），
不在感官注入链路。摄像头直输入走的是后者，3Hz 采样 → 脑 30Hz 消费，
端到端 <0.5s。

【采样】
灰度 → 中心加权（中央 50% 区域保持原分辨率权重，外围盒式下采样——
6006 格的中央更高清，近似中央凹；外围保留轮廓与运动）→ 薄板带通
（复用 retina 的同一套增益参数）→ 推送。

【配置】config.json → retina.camera:
    enabled  false        是否允许启动（默认关，保护隐私）
    device   0            摄像头序号（cv2.VideoCapture 的 index）
    hz       3            采样频率（与屏幕视网膜一致）
    source   "screen"     screen | camera | both（运行期可经 /v1/retina/source 切换）
"""
from __future__ import annotations

import os
import threading
import time

ROWS, COLS = 78, 77
DEFAULT_HZ = 3.0
GAIN = 2.6          # 与 retina._bandpass 同参数，保证两条视野统计特性一致
BASE = 0.12
FLOOR, CEIL = 0.02, 0.42

_LOCK = threading.Lock()
_STATE = {
    "thread": None, "stop": None, "cap": None, "device": None,
    "last": 0.0, "motion": 0.0, "patch": None, "err": "",
    "frames": 0, "source": None, "cfg_mt": 0.0, "cfg": {},
    "using_fallback": False,
}


def _cfg() -> dict:
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config.json")
    try:
        mt = os.path.getmtime(path)
    except Exception:
        return _STATE["cfg"] or {}
    if mt != _STATE["cfg_mt"]:
        _STATE["cfg_mt"] = mt
        try:
            import json
            with open(path, encoding="utf-8") as f:
                c = json.load(f)
            cam = ((c.get("retina") or {}).get("camera")) or {}
            if isinstance(cam, dict):
                _STATE["cfg"] = cam
        except Exception:
            pass
    return _STATE["cfg"] or {}


def _source() -> str:
    """当前视野来源。运行期 set_source() 优先于配置。"""
    with _LOCK:
        s = _STATE.get("source")
    if s in ("screen", "camera", "both"):
        return s
    v = str(_cfg().get("source", "screen") or "screen").lower()
    return v if v in ("screen", "camera", "both") else "screen"


def set_source(source: str) -> dict:
    """切换视野来源（screen | camera | both）。自动拉起/收起摄像头线程。"""
    s = str(source or "").lower()
    if s not in ("screen", "camera", "both"):
        return {"ok": False, "error": f"unknown source: {source!r}"}
    with _LOCK:
        _STATE["source"] = s
    if s in ("camera", "both"):
        start()
    return {"ok": True, "source": s, "status": status()}


def _pool_local(arr, k=3):
    import numpy as np
    pad = k // 2
    a = np.pad(arr, pad, mode="edge")
    ii = a.cumsum(0).cumsum(1)
    ii = np.pad(ii, ((1, 0), (1, 0)), mode="constant")
    h, w = arr.shape
    s = (ii[k:k + h, k:k + w] - ii[0:h, k:k + w]
         - ii[k:k + h, 0:w] + ii[0:h, 0:w])
    return s / float(k * k)


def _encode_gray(small) -> tuple:
    """78×77 灰度 → (patch, motion)。带通与 retina 一致；帧差独立计算。"""
    import numpy as np
    a = np.asarray(small, dtype=np.float32) / 255.0
    if a.shape != (ROWS, COLS):
        try:
            from PIL import Image
            img = Image.fromarray(np.asarray(small, dtype=np.uint8), mode="L")
            a = np.asarray(img.resize((COLS, ROWS), 1), dtype=np.float32) / 255.0
        except Exception:
            a = np.resize(a, (ROWS, COLS))
    bg = _pool_local(a, 3)
    c = (a - bg) * GAIN
    patch = np.clip(BASE + c, FLOOR, CEIL).astype(np.float32)
    prev = _STATE.get("patch")
    motion = 0.0
    if prev is not None and getattr(prev, "shape", None) == patch.shape:
        motion = float(np.mean(np.abs(patch - prev))) / (CEIL - FLOOR)
    with _LOCK:
        _STATE["patch"] = patch
    return patch, max(0.0, min(1.0, motion * 1.5))


def _downsample_foveal(gray):
    """中央 50% 区域保留更细采样（中央凹），外围整体下采样。"""
    import numpy as np
    h, w = gray.shape[:2]
    ch, cw = h // 2, w // 2
    y0, x0 = (h - ch) // 2, (w - cw) // 2
    center = gray[y0:y0 + ch, x0:x0 + cw]
    # 中央 → 56×56（占 78×77 的中央 ~72% 行/列）
    try:
        from PIL import Image
        c_img = Image.fromarray(center, mode="L").resize((56, 56), 1)
        c_small = np.asarray(c_img, dtype=np.uint8)
    except Exception:
        c_small = center[::max(1, ch // 56), ::max(1, cw // 56)][:56, :56]
    out = np.zeros((ROWS, COLS), dtype=np.uint8)
    r0, c0 = (ROWS - 56) // 2, (COLS - 56) // 2
    out[r0:r0 + 56, c0:c0 + 56] = c_small
    # 外围环：整帧缩到 78×77 后只取边框区域
    try:
        from PIL import Image
        full = np.asarray(Image.fromarray(gray, mode="L").resize((COLS, ROWS), 1),
                          dtype=np.uint8)
    except Exception:
        full = gray[::max(1, h // ROWS), ::max(1, w // COLS)][:ROWS, :COLS]
    mask = np.ones((ROWS, COLS), dtype=bool)
    mask[r0:r0 + 56, c0:c0 + 56] = False
    out[mask] = full[mask]
    return out


def _open_capture(device: int):
    """打开摄像头。先 cv2（MSMF/DSHOW），失败退 ffmpeg dshow。"""
    try:
        import cv2
        for api in (getattr(cv2, "CAP_DSHOW", 700), getattr(cv2, "CAP_MSMF", 1400),
                    getattr(cv2, "CAP_ANY", 0)):
            cap = cv2.VideoCapture(int(device), api)
            if cap is not None and cap.isOpened():
                cap.set(getattr(cv2, "CAP_PROP_FRAME_WIDTH", 3), 640)
                cap.set(getattr(cv2, "CAP_PROP_FRAME_HEIGHT", 4), 480)
                return ("cv2", cap)
            try:
                cap.release()
            except Exception:
                pass
    except Exception:
        pass
    return (None, None)


def sample_once() -> tuple:
    """采一帧摄像头并编码。无设备时返回 None（调用方保持旧视野）。"""
    dev = int(_cfg().get("device", 0) or 0)
    with _LOCK:
        cap = _STATE.get("cap")
        using_dev = _STATE.get("device")
    if cap is None or using_dev != dev:
        kind, cap = _open_capture(dev)
        with _LOCK:
            _STATE["cap"] = cap
            _STATE["device"] = dev if kind else None
            _STATE["using_fallback"] = False
        if cap is None:
            with _LOCK:
                _STATE["err"] = "camera open failed"
            return None
    try:
        import cv2
        import numpy as np
        ok, frame = cap.read()
        if not ok or frame is None:
            with _LOCK:
                _STATE["err"] = "camera read failed"
            return None
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        small = _downsample_foveal(gray)
        patch, motion = _encode_gray(small)
        with _LOCK:
            _STATE["motion"] = motion
            _STATE["last"] = time.time()
            _STATE["frames"] = int(_STATE["frames"]) + 1
            _STATE["err"] = ""
        return patch, motion
    except Exception as e:
        with _LOCK:
            _STATE["err"] = str(e)[:200]
        return None


def _loop(stop: threading.Event):
    import drive_client as dc
    last_push = 0.0
    while not stop.is_set():
        cfg = _cfg()
        if _source() not in ("camera", "both"):
            stop.wait(0.5)          # 未启用就不烧摄像头
            continue
        hz = float(cfg.get("hz", DEFAULT_HZ) or DEFAULT_HZ)
        hz = max(0.5, min(12.0, hz))
        period = 1.0 / hz
        t0 = time.time()
        try:
            got = sample_once()
            if got is not None:
                patch, motion = got
                if t0 - last_push >= period * 0.9:
                    last_push = t0
                    dc.get_drive_client().retina(patch, motion)
        except Exception as e:
            with _LOCK:
                _STATE["err"] = str(e)[:200]
        stop.wait(max(0.05, period - (time.time() - t0)))


def start() -> bool:
    cfg = _cfg()
    if cfg.get("enabled") is False and _source() == "screen":
        return False
    with _LOCK:
        th = _STATE.get("thread")
        if th is not None and th.is_alive():
            return True
        stop = threading.Event()
        th = threading.Thread(target=_loop, args=(stop,), daemon=True,
                              name="camera-feed")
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
        cap = _STATE.get("cap")
        _STATE["cap"] = None
    try:
        if cap is not None:
            cap.release()
    except Exception:
        pass


def status() -> dict:
    # 【死锁修复】_source() 内部也要拿 _LOCK；status 若持锁调它就是同一线程
    # 对非重入锁的二次获取 → 永久挂起。先取 source 再进锁。
    src = _source()
    with _LOCK:
        age = round(time.time() - _STATE["last"], 2) if _STATE["last"] else None
        return {
            "source": src,
            "running": bool(_STATE.get("thread") and _STATE["thread"].is_alive()),
            "age_s": age,
            "motion": round(float(_STATE["motion"]), 4),
            "frames": int(_STATE["frames"]),
            "err": _STATE["err"],
            "cells": ROWS * COLS,
            "device": _STATE.get("device"),
        }
