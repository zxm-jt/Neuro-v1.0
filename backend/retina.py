"""retina.py —— 给果蝇的复眼喂「图像」，不是喂一个亮度数字。"""
from __future__ import annotations

import os
import threading
import time

ROWS, COLS = 78, 77
N_CELLS = ROWS * COLS
DEFAULT_HZ = 3.0
GAIN = 2.6
BASE = 0.12
FLOOR, CEIL = 0.02, 0.42

_LOCK = threading.Lock()
_STATE = {"thread": None, "stop": None, "last": 0.0, "motion": 0.0,
          "patch": None, "err": "", "frames": 0, "cfg_mt": 0.0, "cfg": {}}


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
            v = c.get("retina") or {}
            if isinstance(v, dict):
                _STATE["cfg"] = v
        except Exception:
            pass
    return _STATE["cfg"] or {}


_MSS = {"inst": None}


def _shot():

    try:
        import mss
        import numpy as np
        inst = _MSS.get("inst")
        if inst is None:
            inst = mss.mss()
            _MSS["inst"] = inst
        mon = inst.monitors[0]
        shot = inst.grab(mon)
        buf = np.frombuffer(shot.bgra, dtype=np.uint8)
        return buf.reshape(shot.height, shot.width, 4)
    except Exception:
        try:
            if _MSS.get("inst") is not None:
                _MSS["inst"].close()
        except Exception:
            pass
        _MSS["inst"] = None
        return None


def _grab_gray():

    from PIL import ImageGrab
    return ImageGrab.grab(all_screens=True).convert("L")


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


def _sample_from_bgra(buf):

    import numpy as np
    h, w = buf.shape[0], buf.shape[1]
    sy = max(1, h // ROWS)
    sx = max(1, w // COLS)
    small = buf[::sy, ::sx, 1][:ROWS, :COLS].astype(np.float32) / 255.0
    if small.shape != (ROWS, COLS):
        pad_r = ROWS - small.shape[0]
        pad_c = COLS - small.shape[1]
        small = np.pad(small, ((0, max(0, pad_r)), (0, max(0, pad_c))), mode="edge")
    return _bandpass(small)


def _sample_from_gray(img):

    import numpy as np
    small = img.resize((COLS, ROWS), 1)
    a = np.asarray(small, dtype=np.float32) / 255.0
    return _bandpass(a)


def _bandpass(a):

    import numpy as np
    bg = _pool_local(a, 3)
    c = (a - bg) * GAIN
    patch = np.clip(BASE + c, FLOOR, CEIL).astype(np.float32)
    prev = _STATE.get("patch")
    motion = 0.0
    if prev is not None and getattr(prev, "shape", None) == patch.shape:
        motion = float(np.mean(np.abs(patch - prev))) / (CEIL - FLOOR)
    _STATE["patch"] = patch
    return patch, max(0.0, min(1.0, motion * 1.5))


def _sample_once():

    buf = _shot()
    if buf is not None:
        return _sample_from_bgra(buf)
    return _sample_from_gray(_grab_gray())


def _loop(stop: threading.Event):
    import drive_client as dc

    last_push = 0.0
    while not stop.is_set():
        cfg = _cfg()
        hz = float(cfg.get("hz", DEFAULT_HZ) or DEFAULT_HZ)
        hz = max(0.5, min(12.0, hz))
        period = 1.0 / hz
        t0 = time.time()
        try:
            patch, motion = _sample_once()
            with _LOCK:
                _STATE["motion"] = motion
                _STATE["last"] = time.time()
                _STATE["frames"] = int(_STATE["frames"]) + 1
                _STATE["err"] = ""
            if t0 - last_push >= period * 0.9:
                last_push = t0
                client = dc.get_drive_client()
                client.retina(patch, motion)
        except Exception as e:
            with _LOCK:
                _STATE["err"] = str(e)[:200]
        stop.wait(max(0.05, period - (time.time() - t0)))


def start():

    cfg = _cfg()
    if cfg.get("enabled") is False:
        return False
    with _LOCK:
        th = _STATE.get("thread")
        if th is not None and th.is_alive():
            return True
        stop = threading.Event()
        th = threading.Thread(target=_loop, args=(stop,), daemon=True,
                              name="retina")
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


def latest() -> dict:
    with _LOCK:
        return {"age_s": round(time.time() - _STATE["last"], 2) if _STATE["last"] else None,
                "motion": round(float(_STATE["motion"]), 4),
                "frames": int(_STATE["frames"]), "err": _STATE["err"],
                "cells": N_CELLS}


def patch_if_fresh(max_age=1.5):

    with _LOCK:
        p = _STATE.get("patch")
        ts = _STATE.get("last") or 0.0
    if p is None or (time.time() - ts) > max_age:
        return None
    import numpy as np
    return np.asarray(p, dtype=np.float32).reshape(-1)
