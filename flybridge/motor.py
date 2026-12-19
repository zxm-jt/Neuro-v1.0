"""motor.py — 运动读出层：脑状态 + 视觉误差 → 连续速度命令（不是坐标）。

【为什么不直接给坐标】
"系统读目标坐标 → SetCursorPos 瞬移"不是运动，是传送。
这里的命令是一阶速度意图（vx, vy ∈ [-1,1]）与"此刻动不动"的内在闸门 gain，
由 do_executor 按固定周期积分成小步位移（每 tick 只走几像素），
一路由视觉误差闭环修正 —— 跟果蝇靠 DNa02 转向追目标是一个结构：
    视觉目标 → 运动下行倾向 → 位移速度 → 新的视觉输入 → 误差变小 → 减速。

【特征】
  err_x / err_y : 目标方向 − 自身位置，乘目标置信度（视觉误差）
  conf          : 视觉目标置信度（复眼输入重心有多显著）
  vis / act / arousal / tension / escape : 脑的状态本身

【gain 的"内在驱动"】
gain 不是常数也不是计时器：它由脑状态（act 读出、唤醒、视觉显著、
紧张/逃跑）经过 sigmoid 决定。平静时她不动，被激起时才动 —— 动不动由状态决定，
算法只能把 gain 压低（安全闸），不能凭空把它抬高。

【学习】
三种因子规则（跟 heads.learn 同源）：结果比基线好 → 强化当时的速度方向，
差 → 弱化。权重落盘 state/motor.json；删掉文件 = 回到出厂反射先验。
"""
from __future__ import annotations

import json
import math
import time
from pathlib import Path

import numpy as np

from .paths import STATE

MOTOR_FILE = STATE / "motor.json"

FEATURES = ("err_x", "err_y", "conf", "vis", "act", "arousal", "tension", "escape", "punch",
            "forward", "backward", "steer", "kick",
            # 【2026-12-18】群体 readout（来自 brain_server._features 的 pop_*）
            "pop_cb_motor", "pop_vnc_motor", "pop_descending_neuron", "pop_visual_projection")
# 【2026-12-18】"click"（伸出口器 → 左键单击）：不是坐标也不是定时器，
# 由脑的 punch（口器/伸喙运动群放电）+ act 已经超出静息水平的程度决定；
# 效应器只在它 >= 阈值且自己静下来（速度意图低）时才真的按键。
# 【2026-12-18 扩展】再并联三个运动原语（都由脑内状态/运动群放电驱动）：
#   rclick : 右键（"另一侧口器"/踢腿 kick + 紧张 tension 偏高时才伸）
#   scroll : 有符号滚动（+ 上滚 / − 下滚）：前进群 forward 驱动向上看、后退群
#            backward 驱动向下看（像果蝇沿竖直轴移动视野）
# 三者与 click 共用同一套三因子学习规则（update），后果"甜/淡"直接改它们的倾向。
OUTS = ("vx", "vy", "gain", "click", "rclick", "scroll")

# 出厂反射先验（弱；只让最初几分钟有合理的"趋光/定向"倾向）
PRIOR = {
    "vx": {"err_x": 2.4},
    "vy": {"err_y": 1.8},
    # gain 先验：act 倾向为主，唤醒/视觉显著/紧张辅之；bias 让它平时偏低
    "gain": {"act": 1.7, "arousal": 0.9, "vis": 0.5, "tension": 0.35,
             "pop_cb_motor": 0.5, "pop_vnc_motor": 0.5, "pop_descending_neuron": 0.3,
             "pop_visual_projection": 0.2},
    "click": {"punch": 2.6, "act": 1.0, "conf": 0.5,
              "pop_cb_motor": 0.4, "pop_vnc_motor": 0.2, "pop_descending_neuron": 0.3},
    "rclick": {"kick": 2.2, "punch": 0.8, "tension": 1.0, "act": 0.7},
    "scroll": {"forward": 4.5, "backward": -4.5},
}
BIAS = {"vx": 0.0, "vy": 0.0, "gain": -1.25, "click": -1.9, "rclick": -1.55, "scroll": 0.0}
# 学习安全阀：权重向出厂先验缓慢回拉（防止单类结果把某个动作推成常开/常关）
WD = 0.002


def default_motor() -> dict:
    def _row(d):
        return {f: float(d.get(f, 0.0)) for f in FEATURES}
    return {
        "version": 1,
        "features": list(FEATURES),
        "weights": {o: _row(PRIOR.get(o, {})) for o in OUTS},
        "bias": dict(BIAS),
        "meta": {"updates": 0, "baseline": 0.0, "mean_vx": 0.0, "mean_vy": 0.0,
                 "mean_gain": 0.3, "mean_click": 0.0, "mean_rclick": 0.0,
                 "mean_scroll": 0.0},
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def load() -> dict:
    p = MOTOR_FILE
    if not p.exists():
        m = default_motor()
        save(m)
        return m
    try:
        m = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default_motor()
    # migrate missing fields
    src = default_motor()
    m["features"] = list(FEATURES)
    w = m.setdefault("weights", {})
    for o in OUTS:
        row = w.setdefault(o, {})
        for f in FEATURES:
            row.setdefault(f, src["weights"][o].get(f, 0.0))
    b = m.setdefault("bias", {})
    for o in OUTS:
        b.setdefault(o, src["bias"].get(o, 0.0))
    m.setdefault("meta", src["meta"])
    return m


def save(m: dict) -> None:
    try:
        MOTOR_FILE.parent.mkdir(parents=True, exist_ok=True)
        m["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        MOTOR_FILE.write_text(json.dumps(m, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


def _x(feats: dict) -> np.ndarray:
    return np.asarray([float(feats.get(f, 0.0) or 0.0) for f in FEATURES], dtype=np.float32)


def forward(motor: dict, feats: dict) -> dict:
    """features → {vx, vy, gain}。纯函数（不读时钟、不写盘）。"""
    x = _x(feats)
    w = motor["weights"]
    b = motor["bias"]
    vx = math.tanh(float(np.dot(x, np.asarray([w["vx"].get(f, 0.0) for f in FEATURES], dtype=np.float32))) + float(b.get("vx", 0.0)))
    vy = math.tanh(float(np.dot(x, np.asarray([w["vy"].get(f, 0.0) for f in FEATURES], dtype=np.float32))) + float(b.get("vy", 0.0)))
    # gain 的 sigmoid 用 4x 放大，免得一直卡在 0.5 慢慢挪
    z = float(np.dot(x, np.asarray([w["gain"].get(f, 0.0) for f in FEATURES], dtype=np.float32))) + float(b.get("gain", 0.0))
    gain = 1.0 / (1.0 + math.exp(-4.0 * z))
    def _z(name):
        return float(np.dot(x, np.asarray([w[name].get(f, 0.0) for f in FEATURES],
                                          dtype=np.float32))) + float(b.get(name, 0.0))

    def _sig(name, k):
        try:
            return 1.0 / (1.0 + math.exp(-k * _z(name)))
        except OverflowError:
            return 0.0 if _z(name) < 0 else 1.0

    click = _sig("click", 2.5)
    rclick = _sig("rclick", 2.5)
    # scroll 有符号：>0 上滚 / <0 下滚；tanh(2z) 让 0.1 的 forward 放电也能过阈
    scroll = math.tanh(2.0 * _z("scroll"))
    return {"vx": round(vx, 4), "vy": round(vy, 4), "gain": round(gain, 4),
            "click": round(click, 4), "rclick": round(rclick, 4),
            "scroll": round(scroll, 4)}


def update(motor: dict, feats: dict, reward: float, lr: float = 0.04,
           *, why: str = "") -> dict:
    """三因子更新：结果(adv) × 当时的动作倾向 × 当时的状态特征 → 改权重。

    baseline 维护在 meta.baseline；只有 |adv| 显著才更新（无信息不学）。
    【2026-12-18 修】旧版这里是 `w -= lr * adv * (a - 均值) * x`（符号反了：
    好事反而压低当时动作的倾向）。正确策略梯度是 `w += lr * adv * (a - 均值) * x`。
    同一轮里给四个动作原语（click/rclick/scroll + 速度轴）都算一遍，
    所以"点中→甜"强化当时的高倾向、"点空→淡"削弱它。
    """
    if not math.isfinite(float(reward)):
        return motor
    m = motor.get("meta") or {}
    base = float(m.get("baseline", 0.0))
    tau = 12.0
    adv = float(reward) - base
    m["baseline"] = base + (float(reward) - base) / tau
    if abs(adv) < 0.02:
        motor["meta"] = m
        return motor
    x = _x(feats)
    xn = math.sqrt(float(np.dot(x, x))) or 1.0
    out = forward(motor, feats)
    w = motor["weights"]
    b = motor["bias"]
    for key, name in (("vx", "mean_vx"), ("vy", "mean_vy"), ("click", "mean_click"),
                      ("rclick", "mean_rclick"), ("scroll", "mean_scroll")):
        a = float(out[key])
        a_mean = float(m.get(name, 0.0))
        # 三因子资格迹：结果(adv) × 这个动作此刻有多活跃(a) —— 像果蝇
        # 伸喙吃到甜：伸得越强、结果越甜，那条"处境→动作"通路就越被加强；
        # 没做的动作（a≈0）不会被归因。结果差(adv<0)则削弱当时活跃的动作。
        g = adv * a
        row = w[key]
        prior = PRIOR.get(key, {})
        for i, f in enumerate(FEATURES):
            nv = float(row.get(f, 0.0)) + lr * g * x[i] / xn
            nv += WD * (float(prior.get(f, 0.0)) - nv)          # 拉回先验
            row[f] = float(np.clip(nv, -6.0, 6.0))
        # bias 也学（"没有输入时有多想动这个动作"），同样拉回先验
        bn = float(b.get(key, 0.0)) + lr * g * 1.0 + WD * 4.0 * (float(BIAS.get(key, 0.0)) - float(b.get(key, 0.0)))
        b[key] = float(np.clip(bn, -6.0, 6.0))
        m[name] = a_mean + (a - a_mean) / tau
    # 闸门：结果好 → 更容易被唤起（gain 先验方向只做记录）
    if adv > 0:
        m["mean_gain"] = float(m.get("mean_gain", 0.3)) + (out["gain"] - float(m.get("mean_gain", 0.3))) / tau
    m["updates"] = int(m.get("updates", 0)) + 1
    m["last_update"] = {"r": round(float(reward), 4), "adv": round(adv, 4),
                        "why": (why or "")[:32]}
    motor["meta"] = m
    return motor
