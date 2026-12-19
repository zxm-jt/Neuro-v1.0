# -*- coding: utf-8 -*-
"""body_loop.py —— 多模态身体闭环（8 层架构 · 第 5 层闭环，2026-11-21）

【用户要求】阶段5：多模态身体闭环：动作影响感知，感知影响内部状态。

【闭环模型】
    内部状态(驱力/唤醒) ──触发──> 动作(action)
         ▲                            │
         │                            ▼
         └──── 感知回灌 <──── 本体感知(proprioception)

  · 动作 = 桌宠做的：look(看向)、speak(说话)、expression(表情)、motion(小动作)、
            headpat_response(被摸头后的回应)、rest(休息)
  · 每个动作产生"本体感知"事件：她知道自己刚做了什么（不是外部观察，是本体感觉）
  · 感知回灌走 arbiter 现有入口 → 影响驱力（社交/好奇/休息/成就）与果蝇脑唤醒
  · 于是：无聊高 → 触发 look 探索 → 回灌"我看了新东西" → 好奇满足、无聊下降
          —— 形成闭环，而不是一次性的刺激-反应。

【为什么存在】现有链路只有"外部事件→内部状态"（单向）。动作是"内部→外部"，
  但没有回灌 → 她不知道自己刚做了什么，行为之间没有连续性。这个模块补上回路。

【安全】每个动作回灌都 try 包裹、可开关（config.mind.body_loop.enabled），
  异常当它不存在，绝不影响动作本身的执行。
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_LOCK = threading.RLock()

# 动作 → (驱力事件, 脑刺激种类, 刺激强度, 本体感知文本)
_ACTION_MAP = {
    "look":        ("novelty",      "vision",  0.45, "我转头看向了新东西"),
    "speak":       ("social_contact", "touch", 0.35, "我刚对她说了话"),
    "expression":  ("praise",       "touch",   0.20, "我露出了一个表情"),
    "motion":      ("novelty",      "touch",   0.15, "我动了一下"),
    "headpat":     ("social_contact", "touch", 0.60, "我被摸了头，开心"),
    "rest":        ("rest",         "none",    0.0,  "我在安静地休息"),
    "withdraw":    ("interrupt",    "none",    0.0,  "我缩回去了"),
}

_stats = {"acts": 0, "by_action": {}, "last_ts": 0.0}


def _enabled() -> bool:
    try:
        cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
        bl = ((cfg.get("mind") or {}).get("body_loop") or {})
        return bool(bl.get("enabled", True))
    except Exception:
        return True


def act(action: str, *, intensity: float = 1.0, detail: str = "") -> dict:
    """执行一个动作的"本体感知回灌"。返回回灌结果（供日志/自检）。

    action 必须是 _ACTION_MAP 的键；未知动作忽略（安全）。
    """
    action = (action or "").strip().lower()
    if action not in _ACTION_MAP:
        return {"ok": False, "reason": "unknown_action", "action": action}
    if not _enabled():
        return {"ok": False, "reason": "disabled", "action": action}

    drive_evt, brain_kind, amp, self_text = _ACTION_MAP[action]
    amp = max(0.0, min(1.0, float(amp) * max(0.0, min(1.0, intensity))))
    results = {"action": action, "self_text": self_text, "ok": True}

    # ① 本体感知 → 内部状态（驱力）
    try:
        import cognition as cg
        cg.drive_event(drive_evt, intensity)
        results["drive_event"] = drive_evt
    except Exception as e:
        results["drive_error"] = type(e).__name__

    # ② 本体感知 → 果蝇脑（唤醒/触觉）
    # 【注意】自己的动作不能走 on_user_spoke —— 那是"用户开口"语义，
    # 会误触发"用户回应了主动搭话"的反思回填。这里直接走 drive_client 刺激。
    try:
        import drive_client as dc
        if brain_kind == "vision":
            dc.get_drive_client().stimulate("vision", amp)
        elif brain_kind == "touch":
            dc.get_drive_client().stimulate("touch", amp)
        results["brain_stim"] = brain_kind
    except Exception as e:
        results["brain_error"] = type(e).__name__

    # ③ 本体感知文本进统一流水（供工作记忆/LLM 上下文）
    try:
        import cognition as cg
        cg.observe(f"[self] {self_text}" + (f" ({detail})" if detail else ""))
    except Exception:
        pass

    with _LOCK:
        _stats["acts"] += 1
        _stats["by_action"][action] = _stats["by_action"].get(action, 0) + 1
        _stats["last_ts"] = time.time()
    return results


def reflex(boredom: float | None = None, rest: float | None = None) -> str | None:
    """内部状态 → 动作的反射（闭环的"内部→外部"半环）。

    无聊高 → look（探索）；休息需求高 → rest；什么都不满足 → None。
    只返回建议动作，不直接执行（由调用方决定是否 act），避免自动乱动。
    """
    try:
        import cognition as cg
        d = cg.drives_snapshot()
        b = d.get("boredom", 0) if boredom is None else boredom
        r = d.get("rest", 0) if rest is None else rest
        if r > 0.75:
            return "rest"
        if b > 0.6:
            return "look"
    except Exception:
        pass
    return None


def close_loop() -> dict | None:
    """完整闭环一步：读内部状态 → 反射出动作 → 执行动作 → 感知回灌 → 状态变化。

    返回 {"action", "before", "after"} 便于自检验证"动作真的改变了内部状态"。
    """
    try:
        import cognition as cg
        before = cg.drives_snapshot()
        a = reflex()
        if not a:
            return None
        act(a)
        after = cg.drives_snapshot()
        return {"action": a, "before": before, "after": after}
    except Exception:
        return None


def status() -> dict:
    with _LOCK:
        return dict(_stats)
