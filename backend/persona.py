# -*- coding: utf-8 -*-
"""persona.py —— 人格（不是规则）

【用户纠正 2026-11-21】
"自然语言中的表情是通过情绪控制的，也就是通过她本身的人格控制。她的人格就是
内向、腼腆，所以才会有通过表情驱动，而非用语言这种模式，而不是硬性定义出的模式。"

所以这里只有两件事，都是**连续的偏好**，不是"if 被夸 then 害羞"这种规则：

1. `speak_offset()`  —— 人格让"开口的门槛"整体上移/下移。
   内向 0.85 的人不会因为一句话有趣就抢着说；她更可能只在脸上动一下。
2. `expression_for(axes)` —— 情绪由脑给（4 个连续轴），人格决定这些轴
   **落到哪张脸**：同样的正效价+低唤醒，腼腆的人更容易是 `smile`，而不是 `excited`。

表情键只是"嘴巴和脸能做出的样子"（输出字母表），不是情绪的定义；
情绪的定义在脑里（flybridge 的 affect 轴 + 生长式聚类），这里不做判断。
"""

from __future__ import annotations

import json
from pathlib import Path

_CFG_PATH = Path(__file__).resolve().parent.parent / "config.json"

# 默认人格：内向、腼腆（用户设定）。可在 config.json → mind.personality 覆盖。
DEFAULT = {
    "introversion": 0.85,   # 越高越不主动开口、越容易被"沉默"吸引
    "shyness": 0.80,        # 越高越偏向收敛的表情（smile/shy/look_down），避开张扬的
    "warmth": 0.55,         # 越高越容易把正效价表达成接近人的表情
}


def personality() -> dict:
    p = dict(DEFAULT)
    try:
        cfg = json.loads(_CFG_PATH.read_text(encoding="utf-8"))
        p.update({k: float(v) for k, v in (cfg.get("mind", {}).get("personality") or {}).items()
                  if isinstance(v, (int, float))})
    except Exception:
        pass
    for k in p:
        p[k] = max(0.0, min(1.0, float(p[k])))
    return p


def speak_offset() -> float:
    """人格对开口门槛的加价：内向/腼腆 → 门槛更高（更容易只做表情）。

    范围约 [0, +0.10]：内向 1.0 时 +0.08，加上 shy 再 +0.02。
    这是"偏好"，不是"永远不说"——脑的驱动足够高时仍然会开口。
    """
    p = personality()
    return 0.08 * p["introversion"] + 0.02 * p["shyness"]


# ---- 情绪轴 → 表情：连续、可解释、按人格收放 ----
def expression_for(axes: dict) -> str:
    """4 轴 → 一个表情键。没有任何事件/情境判断，只有"这张脸此刻更像什么"。"""
    p = personality()
    v = float(axes.get("valence", 0.0))
    a = float(axes.get("arousal", 0.0))
    t = float(axes.get("tension", 0.0))
    shy, intro = p["shyness"], p["introversion"]

    # 紧张/不安 > 别的一切：这张脸是"绷着"的
    if t > 0.45:
        if v < -0.15:
            return "worried" if a > 0.35 else "concerned"
        return "shy" if a > 0.45 else "look_down"

    # 正效价
    if v > 0.15:
        if a > 0.55:
            # 张扬 vs 收敛：同一条轴，人格决定落点
            loud = (1.0 - shy) * (0.5 + 0.5 * a)
            if loud > 0.55:
                return "excited" if v < 0.7 else "starry_eyes"
            return "blush" if shy > 0.6 else "happy"
        # 低唤醒的正效价：微笑，腼腆的人更浅
        if shy > 0.65:
            return "gentle_smile" if a < 0.2 else "smile"
        return "smile"

    # 负效价
    if v < -0.15:
        if a > 0.5:
            return "annoyed" if shy > 0.5 else "angry"
        return "sad" if intro > 0.6 else "look_down"

    # 接近中性：好奇只在唤醒略高时露一点
    if a > 0.55:
        return "curious"
    return "neutral"


def face_reply(axes: dict) -> dict:
    """她在"不说话"时给出的全部表情信息（前端直接用来驱动 Live2D）。"""
    expr = expression_for(axes)
    return {"expression": expr, "axes": {k: round(float(v), 3) for k, v in axes.items()},
            "persona": personality()}
