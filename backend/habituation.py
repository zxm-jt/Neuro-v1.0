# -*- coding: utf-8 -*-
"""habituation.py —— 刺激习惯化（8 层架构 · 第 5 层低层"习惯化"，2026-11-21）

【用户要求】果蝇脑正确用法：重复刺激→习惯化→降低反应。
           把输出映射成桌宠的微动作、注意力方向、唤醒度。

【这个模块做什么】
  果蝇脑连接组本身有短时可塑性，但桌宠侧的"语义刺激"（同一句话、同一类画面）
  的习惯化在这里做：同一个 stimulus_key 在短时间内反复出现 → 反应系数逐次下降，
  隔一段时间不再出现 → 缓慢恢复（去习惯化 / dishabituation）。

  · 刺激键：dprint 的视觉描述归一化的前 24 字 / 事件类型（praise/interrupt/...）
  · 反应系数 response(key) ∈ [0.15, 1.0]：
      每次刺激 → 该键系数 ×0.72（衰减），其它键轻微恢复
      随时间 → 所有键向 1.0 恢复（半衰期 default 90s）
  · 接入点：arbiter.utility_scores 的 novelty 项 × 当前视觉习惯化系数
            → 重复画面不再反复触发"好奇搭话"（有目标但不烦人）
"""
from __future__ import annotations

import re
import threading
import time
from math import exp

_LOCK = threading.RLock()
_H = {}                      # key -> {"v": 系数, "t": 最后刺激时间}
_HALF_LIFE_S = 90.0
_DECAY_ON_STIM = 0.72         # 每次刺激的衰减
_FLOOR = 0.15                 # 习惯化下限（永不归零——完全无反应像坏了）
_RECOVER_OTHER = 0.05         # 其它键每次被刺激时的小幅恢复
MAX_KEYS = 200


def _normalize(key: str) -> str:
    s = re.sub(r"\s+", " ", str(key or "")).strip().lower()
    return s[:24] or "empty"


def _now() -> float:
    return time.time()


def _recover(key: str, now: float) -> float:
    """读取某键的当前系数，并按距上次的时间做去习惯化恢复。须持锁。"""
    rec = _H.get(key)
    if not rec:
        return 1.0
    dt = now - rec["t"]
    v = rec["v"] + (1.0 - rec["v"]) * (1.0 - exp(-dt / _HALF_LIFE_S))
    rec["v"] = v
    rec["t"] = now
    return v


def response(key: str) -> float:
    """当前对某刺激的反应系数（0.15~1）。只查询、不施加刺激。"""
    with _LOCK:
        v = _recover(_normalize(key), _now())
        return max(_FLOOR, min(1.0, v))


def stimulate(key: str, *, strength: float = 1.0) -> float:
    """施加一次刺激，返回施加后的反应系数。重复→衰减。"""
    k = _normalize(key)
    now = _now()
    with _LOCK:
        v = _recover(k, now)
        # 衰减幅度随 strength 缩放（强刺激衰减慢一点，更"抓注意"）
        decay = 1.0 - (1.0 - _DECAY_ON_STIM) * max(0.0, min(1.0, strength))
        v = max(_FLOOR, v * decay)
        _H[k] = {"v": v, "t": now}
        # 其它键轻微恢复（新刺激打断旧习惯 → 去习惯化）
        for kk, rec in _H.items():
            if kk != k:
                rec["v"] = min(1.0, rec["v"] + _RECOVER_OTHER)
        # 容量控制：丢最旧的
        if len(_H) > MAX_KEYS:
            oldest = sorted(_H.items(), key=lambda x: x[1]["t"])[:len(_H) - MAX_KEYS]
            for kk, _ in oldest:
                _H.pop(kk, None)
        return v


def visual_factor(text: str) -> float:
    """给 arbiter 用的便捷函数：视觉描述 → 习惯化后的反应系数。"""
    return response("vision:" + (text or ""))


def status() -> dict:
    with _LOCK:
        now = _now()
        items = sorted(
            [{"key": k, "v": round(_recover(k, now), 3)} for k in _H],
            key=lambda x: x["v"])
        return {"keys": len(_H), "most_habituated": items[:5], "half_life_s": _HALF_LIFE_S}


def reset():
    with _LOCK:
        _H.clear()
