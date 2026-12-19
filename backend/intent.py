# -*- coding: utf-8 -*-
"""
自主意图生成器（Intent）—— 以果蝇脑为低层基础的"我想要什么"。

【能力边界 · 必读】
本模块实现的是【功能性自主意图】，不是主观意识/qualia。它不声称"她有感受"，
只做一件可验证的事：把果蝇脑的低层唤醒/效价/趋避 + 6 连续驱力 + 环境观察
聚合成一个【持续存在的目标】，并让该目标反过来偏置行为选择——于是从外部
观察，行为是"有意图、有连续性、由内部状态驱动"的，而非 LLM 每次自由发挥。
这与项目既定边界一致：果蝇脑是低层唤醒/趋避系统，不产生意识。

【意图从哪来（低层→高层）】
果蝇脑 axes 四轴（生物学的"动机底色"）：
  · arousal 高 → exploratory（探索欲）；低 → 冻结，不形成新意图
  · valence  低 + withdraw 高 → avoidant（趋避/退缩）
  · tension  高 → restorative（想恢复秩序/安静）
  · satiety  高 → 压制探索/社交意图（"饱了"就不找刺激）
  · sleep_pressure 高 + rest 驱力高 → restful（想休息）
6 驱力（认知层动机）：好奇→exploratory、社交→social、无聊→exploratory、
  秩序→restorative、成就→mastery、休息→restful。
环境观察：显著新观察 → exploratory 意图强度上升。

【生命周期（制造"惦记着一件事"的连续性）】
形成 → 强度随时间缓慢衰减 → 被对应行为满足则下降 → 强度见底或超时则换新意图。
落盘 memory/intent.json，进程重启后仍在（跨会话连续性）。

【接线】
· arbiter.utility_scores：当前意图给一致的候选动作加"意图一致性"分；
· arbiter.on_percept / on_user_spoke / 行为提交：更新/满足意图；
· 全异常回落：current_intent() 永不抛，返回中性空意图。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from memory_system import state_path

_STATE = Path(state_path("intent.json", for_write=True))

_FALLBACK = {
    "enabled": True,
    "ttl_s": 1800.0,          # 意图最长存活 30 分钟
    "decay_tau_s": 900.0,     # 强度衰减时间常数
    "min_arousal": 0.28,      # 脑唤醒低于此值→冻结，不形成新意图（低唤醒→不探索）
    "replace_below": 0.15,    # 强度低于此值→允许换新意图
    "consistency_bonus": 0.10,# 意图一致性给效用动作的加分上限
    "veto_enabled": True,     # 退出型意图（休息/趋避）强度高时能否决主动开口
    "veto_above": 0.50,       # 意图强度高于此值才触发否决
}

# 意图类型 → 倾向的动作（speak/ack/wait 的偏置权重）
_INTENT_ACTION = {
    "exploratory": {"speak": 0.7, "ack": 0.2, "wait": -0.1},
    "social":      {"speak": 0.9, "ack": 0.4, "wait": -0.2},
    "mastery":     {"speak": 0.5, "ack": 0.2, "wait": 0.0},
    "restorative": {"speak": -0.2, "ack": 0.3, "wait": 0.8},
    "restful":     {"speak": -0.4, "ack": 0.0, "wait": 1.0},
    "avoidant":    {"speak": -0.5, "ack": 0.1, "wait": 0.9},
}
# 意图的中文描述（给日志/诊断，不喂给 TTS 当台词）
_INTENT_LABEL = {
    "exploratory": "想看看新东西", "social": "想找你说说话",
    "mastery": "想把事情做好", "restorative": "想理顺/安静一下",
    "restful": "想歇一会儿", "avoidant": "想躲开一下",
}


def _cfg() -> dict:
    out = dict(_FALLBACK)
    try:
        c = json.loads((Path(__file__).resolve().parent.parent / "config.json").read_text(encoding="utf-8"))
        m = c.get("mind") or {}
        u = ((m.get("ecology") or {}).get("intent") or m.get("intent") or {})
        for k in _FALLBACK:
            if isinstance(u.get(k), bool) if k == "enabled" else isinstance(u.get(k), (int, float)):
                out[k] = u[k]
    except Exception:
        pass
    return out


def _empty() -> dict:
    return {"current": None, "history": [], "updated_at": time.time()}


def _load() -> dict:
    try:
        if _STATE.exists():
            d = json.loads(_STATE.read_text(encoding="utf-8"))
            d.setdefault("current", None)
            d.setdefault("history", [])
            return d
    except Exception:
        pass
    return _empty()


def _save(d: dict):
    try:
        d["updated_at"] = time.time()
        _STATE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _STATE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(_STATE)
    except Exception:
        pass


def _c01(x) -> float:
    try:
        v = float(x)
        return min(1.0, max(0.0, v)) if v == v and abs(v) != float("inf") else 0.0
    except Exception:
        return 0.0


def _brain_axes() -> dict:
    """读果蝇脑四轴 + 动作。脑没起→返回中性空（不伪造意图基础）。"""
    try:
        import drive_client as _dc
        d = _dc.latest_drive_state()
        if not d.fresh:
            return {"fresh": False}
        ax = d.axes or {}
        return {"fresh": True,
                "arousal": _c01(ax.get("arousal", 0.5)),
                "valence": _c01(ax.get("valence", 0.5)),
                "tension": _c01(ax.get("tension", 0.5)),
                "satiety": _c01(ax.get("satiety", 0.5)),
                "speak": _c01(d.speak), "withdraw": _c01(d.withdraw),
                "sleep_pressure": _c01(d.sleep_pressure)}
    except Exception:
        return {"fresh": False}


def _compute_candidates(brain: dict, drives: dict, n_obs: int) -> list[tuple[str, float, str]]:
    """据低层信号算各意图类型的驱动力 → [(type, strength, why)]。"""
    b_arousal = brain.get("arousal", 0.5)
    b_valence = brain.get("valence", 0.5)
    b_tension = brain.get("tension", 0.5)
    b_satiety = brain.get("satiety", 0.5)
    b_withdraw = brain.get("withdraw", 0.0)
    b_sleep = brain.get("sleep_pressure", 0.0)
    novelty_drive = drives.get("curiosity", 0.0)
    social_drive = drives.get("social", 0.0)
    rest_drive = drives.get("rest", 0.0)
    order_drive = drives.get("order", 0.0)
    ach_drive = drives.get("achievement", 0.0)
    boredom = drives.get("boredom", 0.0)

    # 果蝇脑没起：用驱力作唯一基础（不伪造脑轴， arousal 视为中性）
    arousal_gate = 1.0 if not brain.get("fresh") else (b_arousal if b_arousal >= _cfg()["min_arousal"] else 0.0)

    cands = []
    # 探索欲：好奇/无聊/新观察 × 唤醒门控 × (1-饱足)
    expl = (0.5 * novelty_drive + 0.3 * boredom + 0.2 * min(1.0, n_obs / 3.0))
    expl *= arousal_gate * (1.0 - 0.5 * b_satiety)
    cands.append(("exploratory", _c01(expl), "curiosity+boredom+novelty×arousal"))
    # 社交：社交驱力 × (效价) × (1-饱足)；withdraw 高时压低
    soc = social_drive * (0.5 + 0.5 * b_valence) * (1.0 - 0.4 * b_satiety) * (1.0 - 0.6 * b_withdraw)
    cands.append(("social", _c01(soc), "social-drive×valence×(1-withdraw)"))
    # 成就：成就驱力（弱唤醒依赖）
    cands.append(("mastery", _c01(0.7 * ach_drive + 0.3 * arousal_gate), "achievement-drive"))
    # 秩序恢复：tension/order 驱力
    cands.append(("restorative", _c01(0.6 * b_tension + 0.4 * order_drive), "brain-tension+order-drive"))
    # 休息：睡眠压力 + rest 驱力。两者任一拉满都能压过其它意图。
    cands.append(("restful", _c01(0.55 * b_sleep + 0.60 * rest_drive), "sleep-pressure+rest-drive"))
    # 趋避：低效价 + 高 withdraw（低层防御反射）
    cands.append(("avoidant", _c01(0.6 * b_withdraw + 0.4 * (1.0 - b_valence)), "brain-withdraw+low-valence"))
    return cands


def form(*, n_obs: int = 0, force: bool = False) -> dict:
    """形成/更新当前意图。返回当前意图 dict（永不抛）。"""
    cfg = _cfg()
    if not cfg["enabled"] and not force:
        return current()
    try:
        import cognition as _cg
        drives = _cg.drives_snapshot()
    except Exception:
        drives = {}
    brain = _brain_axes()
    d = _load()
    now = time.time()
    cur = d.get("current")

    # 现有意图：算衰减后的强度
    if cur:
        age = max(0.0, now - float(cur.get("formed_at", now)))
        decay = 0.5 ** (age / max(1.0, cfg["decay_tau_s"]))
        cur["strength"] = round(float(cur.get("strength", 0.0)) * decay, 4)
        cur["age_s"] = round(age, 1)
        expired = age > cfg["ttl_s"] or cur["strength"] < cfg["replace_below"]
        if not expired:
            d["current"] = cur
            _save(d)
            return cur

    # 冻结：脑明确活着但唤醒过低 → 不形成新意图（低唤醒→不探索）
    if brain.get("fresh") and brain.get("arousal", 0.5) < cfg["min_arousal"]:
        frozen = {"type": "restful", "strength": 0.3, "why": "low-arousal-freeze",
                  "formed_at": now, "age_s": 0.0, "label": _INTENT_LABEL["restful"]}
        d["current"] = frozen
        _save(d)
        return frozen

    cands = _compute_candidates(brain, drives, n_obs)
    cands.sort(key=lambda x: -x[1])
    typ, strength, why = cands[0]
    # 全部驱动都很弱 → 保持中性"无特定意图"
    if strength < 0.12:
        neutral = {"type": "idle", "strength": 0.2, "why": "no-dominant-drive",
                   "formed_at": now, "age_s": 0.0, "label": "没有特别想做的"}
        d["current"] = neutral
        _save(d)
        return neutral
    intent = {"type": typ, "strength": round(strength, 4), "why": why,
              "formed_at": now, "age_s": 0.0, "label": _INTENT_LABEL.get(typ, typ),
              "brain": {k: round(v, 3) for k, v in brain.items() if isinstance(v, (int, float))}}
    # 记入历史（最近 30 条）
    hist = d.get("history") or []
    hist.append({"type": typ, "strength": intent["strength"], "at": now, "why": why})
    d["history"] = hist[-30:]
    d["current"] = intent
    _save(d)
    return intent


def current() -> dict:
    """读当前意图（含实时衰减，但不写盘）。异常回落中性空意图。"""
    cfg = _cfg()
    if not cfg["enabled"]:
        return {"type": "idle", "strength": 0.0, "label": "disabled", "why": "disabled"}
    try:
        d = _load()
        cur = d.get("current")
        if not cur:
            return {"type": "idle", "strength": 0.0, "label": "尚无意图", "why": "empty"}
        age = max(0.0, time.time() - float(cur.get("formed_at", time.time())))
        decay = 0.5 ** (age / max(1.0, cfg["decay_tau_s"]))
        out = dict(cur)
        out["strength"] = round(float(cur.get("strength", 0.0)) * decay, 4)
        out["age_s"] = round(age, 1)
        return out
    except Exception:
        return {"type": "idle", "strength": 0.0, "label": "unavailable", "why": "error"}


def consistency(action: str) -> float:
    """当前意图对某动作的偏置 ∈ [-0.5, 1]，供效用函数打分。"""
    try:
        cur = current()
        typ = cur.get("type", "idle")
        if typ not in _INTENT_ACTION:
            return 0.0
        bias = _INTENT_ACTION[typ].get(action, 0.0)
        return bias * float(cur.get("strength", 0.0))
    except Exception:
        return 0.0


def veto_proactive() -> tuple[bool, str]:
    """退出型意图的主动开口否决：强"想休息/想躲开"→ 这次不主动说话。

    这是"自主意图"最硬的体现：内部状态明确不想社交时，即便效用分过阈值，
    也不开口。只对主动链路（vision/idle）有意义；reply 是被叫，不走这里。
    返回 (是否否决, 原因)。异常/关闭 → (False, "")。
    """
    cfg = _cfg()
    if not cfg["enabled"] or not cfg["veto_enabled"]:
        return False, ""
    try:
        cur = current()
        if cur.get("type") in ("restful", "avoidant") and float(cur.get("strength", 0.0)) >= float(cfg["veto_above"]):
            return True, f"intent_veto:{cur['type']}={cur['strength']:.2f}"
    except Exception:
        pass
    return False, ""


def satisfy(action: str, *, amount: float = 0.5) -> bool:
    """行为执行后满足意图（强度下降），制造"惦记→做了→放下"的闭环。"""
    try:
        d = _load()
        cur = d.get("current")
        if not cur:
            return False
        typ = cur.get("type", "")
        # 哪些动作满足哪类意图
        satisfies_map = {"exploratory": "speak", "social": "speak", "mastery": "speak",
                         "restorative": "wait", "restful": "wait", "avoidant": "wait"}
        if satisfies_map.get(typ) == action:
            cur["strength"] = round(float(cur.get("strength", 0.0)) * (1.0 - _c01(amount)), 4)
            d["current"] = cur
            _save(d)
            return True
        return False
    except Exception:
        return False


def stats() -> dict:
    d = _load()
    c = current()
    return {"enabled": _cfg()["enabled"], "current": c,
            "history_len": len(d.get("history") or []),
            "recent": (d.get("history") or [])[-3:]}


def reset() -> bool:
    try:
        if _STATE.exists():
            _STATE.unlink()
        return True
    except Exception:
        return False


if __name__ == "__main__":  # 冒烟
    reset()
    # 脑没起：用驱力形成意图
    it = form(n_obs=2)
    print("驱力驱动意图:", it["type"], it["strength"], it["why"])
    print("一致性偏置(speak):", round(consistency("speak"), 3))
    satisfy("speak", amount=0.6)
    print("满足后:", round(current()["strength"], 3))
    print(stats())
    print("INTENT OK")
