# -*- coding: utf-8 -*-
"""ui_learn.py — 操作后果学习（"吃到苹果知道甜"）。

【为什么需要】
运动读出（flybridge/motor.py）只决定"这一刻想不想动、要不要点/右击/滚动"。
动作做完之后好不好，得由现实结果告诉她：
  · 点了右上角的 × → 窗口消失（光标周围像素剧烈变化）→ 甜（多巴胺）
  · 点/切换方框（最大化/还原）→ 窗口区域变化 → 甜
  · 右键 / 滚动 → 菜单弹出 / 内容滚动 → 甜
  · 点在空白处什么也没发生 → 淡（轻微惩罚，压低当时那个动作的倾向）
  · 鼠标停在按钮上，按钮颜色/边框高亮（局部画面自己在变）→ 甜
本模块就是"味觉"：动作执行前抓下光标周围一小块屏幕，延迟 ~0.4s 再抓
一次，比较差异 → 甜/淡 → POST 脑 /motor/taste → 运动读出头三因子更新。

【边界】
· 只读屏幕（mss 抓光标周围 140×140），不注入任何输入。
· 只有用户 1.5s 没碰键鼠（脑在控场）时，才把这些动作算成"她的动作"并给奖励。
· 只更新运动读出头（/motor/taste），不碰对话读出头和社交账本。
· 事件写 logs/ui_learn.jsonl，统计给 /v1/train/status（聊天房 STUDY 面板显示）。
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import numpy as np

_ROOT = Path(__file__).resolve().parent.parent
_CFG_PATH = _ROOT / "config.json"
_LOG_PATH = _ROOT / "logs" / "ui_learn.jsonl"

_DEFAULTS = {
    "enabled": True,
    "hz": 5.0,
    "patch_px": 140,            # 光标周围观察窗口（像素）
    "eval_delay_ms": 380,       # 动作后多久再抓一帧判断"屏幕变了没"
    "change_thresh": 0.012,     # 局部平均像素差超过它 = 动作产生了后果（甜）
    "hover_thresh": 0.007,      # 光标停住期间局部画面自己变化超过它 = 悬停高亮（甜）
    "hover_hold_ms": 260,       # 停住多久才开始评悬停
    "hover_watch_ms": 900,      # 停住后最多观察多久
    "hover_max_still_px": 5,    # 光标位移小于它算"停住"
    "sweet": 0.35,              # 动作产生了可见后果的基础奖励
    "bland": -0.12,             # 动作什么也没改变（淡 / 轻微惩罚）
    "hover_sweet": 0.22,        # 悬停高亮的奖励
    "max_reward": 0.45,
    "min_idle_ms": 1500,        # 用户空闲超过它才算脑在控场（与 motor.yield_ms 对齐）
}

_LOCK = threading.Lock()
_MSS = {"inst": None}
_HOVER = {"x": None, "y": None, "since": 0.0, "anchor": None, "anchor_at": 0.0,
          "done": True, "sweet_at": 0.0}

_STATE = {
    "thread": None, "stop": None, "cfg_mtime": 0.0, "cfg": {},
    "by_kind": {},      # kind -> {"n","sweet","bland","ema_diff"}
    "hover": {"sweet": 0, "bland": 0, "ema_diff": 0.0},
    "recent": [],
    "last": None,
    "pending": [],      # 动作后待结算项（含"动作前"局部画面）
    "err": "",
}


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
        got = raw.get("ui_learn") or {}
        if isinstance(got, dict):
            cfg.update({k: v for k, v in got.items() if k in _DEFAULTS})
    except Exception:
        pass
    with _LOCK:
        _STATE["cfg"] = cfg
        _STATE["cfg_mtime"] = mt
    return cfg


# ---------------- 屏幕局部采样 ----------------
def _grab_patch(x: int, y: int, size: int):
    """抓光标周围 size×size 的灰度池化小图（10px 一格，抗锯齿/闪烁噪声）。"""
    try:
        import mss
        inst = _MSS.get("inst")
        if inst is None:
            inst = mss.mss()
            _MSS["inst"] = inst
        r = int(size) // 2
        shot = inst.grab({"left": int(x) - r, "top": int(y) - r,
                          "width": int(size), "height": int(size)})
        a = np.frombuffer(shot.bgra, dtype=np.uint8).reshape(shot.height, shot.width, 4)
        g = (0.114 * a[..., 0].astype(np.float32) + 0.587 * a[..., 1].astype(np.float32)
             + 0.299 * a[..., 2].astype(np.float32))
        h, w = g.shape
        k = 10
        hh, ww = h // k, w // k
        if hh and ww:
            g = g[:hh * k, :ww * k].reshape(hh, k, ww, k).mean(axis=(1, 3))
        return g
    except Exception:
        try:
            if _MSS.get("inst") is not None:
                _MSS["inst"].close()
        except Exception:
            pass
        _MSS["inst"] = None
    # 兜底：PIL 抓同样一块（mss 缺失/出错时不至于完全瞎）
    try:
        from PIL import ImageGrab
        r = int(size) // 2
        img = ImageGrab.grab(bbox=(int(x) - r, int(y) - r, int(x) + r, int(y) + r),
                             all_screens=True).convert("L")
        g = np.asarray(img, dtype=np.float32)
        h, w = g.shape
        k = 10
        hh, ww = h // k, w // k
        if hh and ww:
            g = g[:hh * k, :ww * k].reshape(hh, k, ww, k).mean(axis=(1, 3))
        return g
    except Exception:
        return None


def _diff(a, b) -> float:
    """两张局部灰度图的归一化差异（0..1）。"""
    if a is None or b is None:
        return 0.0
    try:
        if a.shape != b.shape:
            h = min(a.shape[0], b.shape[0])
            w = min(a.shape[1], b.shape[1])
            a = a[:h, :w]
            b = b[:h, :w]
        if not a.size:
            return 0.0
        return float(np.mean(np.abs(a - b)) / 255.0)
    except Exception:
        return 0.0


# ---------------- 脑侧学习（只动运动读出头） ----------------
def _brain_base() -> str:
    base = "http://127.0.0.1:6007"
    try:
        import motor as _m
        base = _m._brain_base()
    except Exception:
        pass
    return base.rstrip("/")


def _taste(r: float, why: str) -> bool:
    try:
        import urllib.request
        data = json.dumps({"r": round(float(r), 4), "why": why}).encode("utf-8")
        req = urllib.request.Request(_brain_base() + "/motor/taste", data=data,
                                     headers={"Content-Type": "application/json"},
                                     method="POST")
        with urllib.request.urlopen(req, timeout=0.25) as resp:
            resp.read()
        return True
    except Exception:
        return False


# ---------------- 记账 ----------------
def _record(kind: str, r: float, d: float, x: int, y: int, note: str):
    sweet = float(r) > 0
    ev = {"t": round(time.time(), 3), "kind": kind, "r": round(float(r), 4),
          "diff": round(float(d), 5), "x": int(x), "y": int(y), "note": note}
    with _LOCK:
        if kind == "hover":
            hv = _STATE["hover"]
            key = "sweet" if sweet else "bland"
            hv[key] = int(hv.get(key, 0)) + 1
            hv["ema_diff"] = round(0.8 * float(hv.get("ema_diff", 0.0)) + 0.2 * float(d), 5)
        else:
            bk = _STATE["by_kind"].setdefault(
                kind, {"n": 0, "sweet": 0, "bland": 0, "ema_diff": 0.0})
            bk["n"] = int(bk.get("n", 0)) + 1
            key = "sweet" if sweet else "bland"
            bk[key] = int(bk.get(key, 0)) + 1
            bk["ema_diff"] = round(0.8 * float(bk.get("ema_diff", 0.0)) + 0.2 * float(d), 5)
        rec = _STATE["recent"]
        rec.append(ev)
        if len(rec) > 24:
            del rec[:-24]
        _STATE["last"] = ev
    _taste(r, "ui_" + note)
    try:
        _LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(_LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
    except Exception:
        pass


# ---------------- 动作前/后采样 ----------------
def begin(kind: str, x: int, y: int):
    """动作执行前调用：抓下'动作前'局部画面。返回 token（失败 None）。"""
    cfg = _cfg()
    if not cfg.get("enabled", True):
        return None
    try:
        before = _grab_patch(int(x), int(y), int(cfg.get("patch_px", 140)))
    except Exception:
        before = None
    if before is None:
        return None
    # 有新动作：悬停锚点失效（等光标再停稳重新观察）
    _HOVER["done"] = True
    # 【2026-12-18】动作前先认一下"这是什么"（UIA 元素：名字/角色/矩形）——
    # 后果模型按【物体外观】学，而不是按屏幕坐标栅格学（换位置也认得出）。
    obj = None
    try:
        import screen_reader as _sr
        el = _sr.element_at(int(x), int(y))
        if el:
            obj = {"text": str(el.get("text") or "")[:40], "role": str(el.get("role") or "")[:30]}
    except Exception:
        obj = None
    return {"kind": str(kind), "x": int(x), "y": int(y), "before": before, "obj": obj}


def commit(token, delay_ms: float | None = None):
    """动作确实执行了：排进待结算队列（延迟后再抓一帧比较）。"""
    if not token:
        return False
    cfg = _cfg()
    if not cfg.get("enabled", True):
        return False
    d = float(cfg.get("eval_delay_ms", 380) if delay_ms is None else delay_ms)
    it = dict(token)
    it["due"] = time.time() + max(0.05, d / 1000.0)
    with _LOCK:
        p = _STATE["pending"]
        p.append(it)
        if len(p) > 6:
            del p[:-6]
    return True


def cancel(token):
    return None


def _eval_action(cfg: dict, it: dict):
    cur = _grab_patch(int(it["x"]), int(it["y"]), int(cfg.get("patch_px", 140)))
    if cur is None or it.get("before") is None:
        return      # 抓不到屏就不下结论（不能把"看不见"当成"没反应"去惩罚）
    d = _diff(it.get("before"), cur)
    th = float(cfg.get("change_thresh", 0.012) or 0.012)
    kind = str(it.get("kind") or "click")
    # 【2026-12-18 讨论：success 用 UIA 结构变化为主】动作后这个元素若还在 UIA 树里 → 不算成功。
    # 像素差会把 Live2D 动画/缩放误判为"有效果"，正是追自己的奖励污染来源。
    _ob = it.get("obj") or {}
    success_uia = None
    if _ob.get("text"):
        try:
            import screen_reader as _sr
            _els = _sr.read_elements(max_hits=60).get("elements") or []
            _still = any(e.get("text") == _ob.get("text") and e.get("role") == _ob.get("role")
                         for e in _els)
            success_uia = not _still
        except Exception:
            success_uia = None
    # 双确认：判成功后等 200ms 再读一次 UIA；元素若又回来（闪烁/动画）→ 存疑，不学习这次
    if success_uia is True:
        try:
            import screen_reader as _sr2
            time.sleep(0.20)
            _els2 = _sr2.read_elements(max_hits=60).get("elements") or []
            if any(e.get("text") == _ob.get("text") and e.get("role") == _ob.get("role") for e in _els2):
                # 存疑样本：不学习这次；但统计占比，过高则暂停在线学习一段时间
                _ut = [t for t in globals().setdefault("_UNCERTAIN_TIMES", []) if time.time() - t < 120]
                _ut.append(time.time())
                globals()["_UNCERTAIN_TIMES"] = _ut
                if len(_ut) >= 8:
                    _STATE["pause_learn_until"] = time.time() + 120
                    print("[outcome] 存疑样本过多 → 暂停在线学习 120s", flush=True)
                return      # 不确定 → 跳过
        except Exception:
            pass
    _ok = success_uia if success_uia is not None else (d >= th)
    if _ok:
        r = min(float(cfg.get("max_reward", 0.45) or 0.45),
                float(cfg.get("sweet", 0.35) or 0.35) + d * 1.2)
        note = kind + ("_uia_gone" if success_uia is not None else "_changed")
    else:
        r = float(cfg.get("bland", -0.12) or -0.12)
        note = kind + ("_uia_still" if success_uia is not None else "_nochange")
    _record(kind, r, d, int(it["x"]), int(it["y"]), note)
    # 【2026-12-18】目标导向后果模型：把真实后果（屏幕是否变化）记进 P(成功|键,动作) 表
    try:
        import outcome_model as _om
        _obj = it.get("obj") or {}
        _key = (_om.obj_key(_obj.get('role', ''), _obj.get('text', ''), kind) if _obj.get("text")
                else _om.key_from_xy(int(it["x"]), int(it["y"]), kind))
        if time.time() < float(_STATE.get("pause_learn_until", 0) or 0):
            return          # 存疑率过高 → 暂停在线学习（防污染）
        _om.get_model().observe(_key, kind, _ok)
        _om.note_action(_key, kind)
        # 回放：20% 概率从缓冲抽 1 条旧经验小权重重学（新旧 1:1 防遗忘）
        try:
            import random as _rr
            if _rr.random() < 0.2:
                _om.get_model().replay_steps(1)
        except Exception:
            pass
    except Exception:
        pass


# ---------------- 悬停高亮 ----------------
def _step_hover(cfg: dict, pos: tuple, idle: float, now: float):
    x, y = int(pos[0]), int(pos[1])
    h = _HOVER
    still = float(cfg.get("hover_max_still_px", 5) or 5)
    if h["x"] is None or abs(x - h["x"]) > still or abs(y - h["y"]) > still:
        h.update({"x": x, "y": y, "since": now, "anchor": None, "anchor_at": 0.0, "done": False})
        return
    if h["done"]:
        return
    with _LOCK:
        busy = bool(_STATE["pending"])
    # 用户自己在动键鼠 / 有动作刚发生 → 不算悬停；重新等停稳
    if busy or idle < float(cfg.get("min_idle_ms", 1500) or 1500):
        h["since"] = now
        h["anchor"] = None
        h["done"] = True
        return
    if h["anchor"] is None:
        if now - h["since"] >= 0.05:
            h["anchor"] = _grab_patch(x, y, int(cfg.get("patch_px", 140)))
            h["anchor_at"] = now
        return
    if now - h["since"] < float(cfg.get("hover_hold_ms", 260) or 260) / 1000.0:
        return
    if now - h["anchor_at"] > float(cfg.get("hover_watch_ms", 900) or 900) / 1000.0:
        h["done"] = True
        return
    cur = _grab_patch(x, y, int(cfg.get("patch_px", 140)))
    d = _diff(h["anchor"], cur)
    if d >= float(cfg.get("hover_thresh", 0.007) or 0.007):
        h["done"] = True
        h["sweet_at"] = now
        _record("hover", float(cfg.get("hover_sweet", 0.22) or 0.22), d, x, y,
                "hover_highlight")


# ---------------- 主循环 ----------------
def _loop(stop: threading.Event):
    while not stop.is_set():
        cfg = _cfg()
        if not cfg.get("enabled", True):
            stop.wait(0.3)
            continue
        period = 1.0 / max(1.0, min(15.0, float(cfg.get("hz", 5.0) or 5.0)))
        t0 = time.time()
        try:
            import motor as _motor
            pos = _motor.cursor_pos()
            try:
                idle = _motor.user_idle_ms()
            except Exception:
                idle = 1e9
        except Exception:
            pos, idle = None, 1e9
        # 1) 结算到期动作
        due = []
        with _LOCK:
            p = _STATE["pending"]
            keep = []
            for it in p:
                (due if t0 >= float(it.get("due", 0.0)) else keep).append(it)
            _STATE["pending"] = keep
        for it in due:
            try:
                _eval_action(cfg, it)
            except Exception as e:
                with _LOCK:
                    _STATE["err"] = str(e)[:160]
        # 2) 悬停高亮
        if pos is not None:
            try:
                _step_hover(cfg, pos, idle, t0)
            except Exception as e:
                with _LOCK:
                    _STATE["err"] = str(e)[:160]
        stop.wait(max(0.02, period - (time.time() - t0)))


def start() -> bool:
    cfg = _cfg()
    if not cfg.get("enabled", True):
        return False
    with _LOCK:
        th = _STATE.get("thread")
        if th is not None and th.is_alive():
            return True
        stop = threading.Event()
        th = threading.Thread(target=_loop, args=(stop,), daemon=True, name="ui_learn")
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
    enabled = bool(_cfg().get("enabled", True))     # 先取配置（_cfg 自己会拿锁）
    with _LOCK:
        return {
            "enabled": enabled,
            "running": bool(_STATE["thread"] is not None and _STATE["thread"].is_alive()),
            "by_kind": {k: dict(v) for k, v in _STATE["by_kind"].items()},
            "hover": dict(_STATE["hover"]),
            "recent": list(_STATE["recent"][-6:]),
            "last": dict(_STATE["last"]) if _STATE["last"] else None,
            "pending": len(_STATE["pending"]),
            "err": _STATE["err"],
        }
