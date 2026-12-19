"""heads.py -- learned read-outs and their online update.

A "head" is a linear map  features -> outputs  whose weights live in a JSON
file under flybridge/heads/. Nothing here decides behaviour with if/else: the
only thing the code does is (a) multiply, (b) add, (c) nudge weights when a
reward arrives. Swapping the JSON = swapping the personality of the substrate.

Outputs
    axes    : valence, arousal, tension, satiety      (continuous, -1..1)
    actions : speak, look, withdraw                   (continuous,  0..1)

Update rule (P0): w += lr * r * feature  (a plain three-factor delta rule).
That is deliberately primitive -- replacing it with ridge/RL later does not
change the interface.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import numpy as np

from .paths import STATE  # noqa: E402  （受 NEURO_STATE_DIR 管辖，测试可隔离）

HEADS = STATE / "heads"

AXES = ("valence", "arousal", "tension", "satiety")
ACTIONS = ("speak", "look", "withdraw", "act")
FEATURES = ("spont", "escape", "forward", "steer", "hr_affect", "hr_emotion",
            "intero_replied", "novelty", "vis", "orn", "kc", "mbon", "drive",
            "recall_val", "recall_aro", "recall_conf",
            # 【2026-12-18】补上真实运动神经元群的读出特征（此前 escape/forward/steer
            # 读的是不存在的组名 → 恒 0；且 backward/punch/kick 从未进过特征）
            "backward", "punch", "kick")

# Weak priors only: they must not *decide* anything, just give the head a
# non-zero starting point so the first minutes are not white noise.
PRIOR = {
    "axes": {
        "valence": {"forward": 0.35, "escape": -0.45, "intero_replied": 0.9, "novelty": 0.25,
                    "recall_val": 0.55},
        "arousal": {"spont": 0.25, "escape": 0.6, "steer": 0.2, "novelty": 0.45,
                    "recall_aro": 0.35,
                    "vis": 0.35, "kc": 1.2, "drive": 0.8},
        "tension": {"escape": 0.5, "spont": 0.15, "mbon": 0.4, "vis": 0.2, "kc": 0.6,
                    "drive": 0.3},
        "satiety": {"forward": 0.3, "intero_replied": 0.5, "orn": 0.4},
    },
    "actions": {
        "speak": {"hr_affect": 0.5, "hr_emotion": 0.35, "spont": 0.2, "novelty": 0.45,
                  "recall_conf": 0.30},
        "look": {"hr_affect": 0.3, "spont": 0.35, "escape": 0.2, "vis": 0.3},
        "withdraw": {"escape": 0.7, "tension": 0.2, "mbon": 0.2},
        # 【2026-12-04 训练闭环】"动手"（点击/敲键）的倾向。弱先验：
        # 新奇、视觉驱动、内驱力高时更想动；默认克制（bias -0.15）。
        "act": {"novelty": 0.3, "vis": 0.35, "drive": 0.5, "recall_conf": 0.1},
    },
    "bias": {"valence": 0.0, "arousal": 0.0, "tension": 0.0, "satiety": 0.0,
             "speak": -0.2, "look": 0.0, "withdraw": 0.0, "act": -0.15},
}


def _zeros(names, feats):
    return {n: {f: 0.0 for f in feats} for n in names}


def default_head() -> dict:
    axes = _zeros(AXES, FEATURES)
    acts = _zeros(ACTIONS, FEATURES)
    for n, d in PRIOR["axes"].items():
        axes[n].update(d)
    for n, d in PRIOR["actions"].items():
        acts[n].update(d)
    return {"head_version": 1, "features": list(FEATURES), "axes": axes,
            "actions": acts, "bias": dict(PRIOR["bias"]),
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"), "updates": 0}


def load(name: str = "default") -> dict:
    p = HEADS / f"{name}.json"
    if not p.exists():
        h = default_head()
        save(h, name)
        return h
    h = json.loads(p.read_text(encoding="utf-8"))
    # migrate: older heads may not know the newest features/outputs
    changed = False
    for group, names in (("axes", AXES), ("actions", ACTIONS)):
        g = h.setdefault(group, {})
        for n in names:
            if n not in g:
                g[n] = {f: float(PRIOR.get(group, {}).get(n, {}).get(f, 0.0))
                        for f in FEATURES}
                changed = True
            for f in FEATURES:
                if f not in g[n]:
                    g[n][f] = 0.0
                    changed = True
    b = h.setdefault("bias", {})
    for n in list(AXES) + list(ACTIONS):
        if n not in b:
            b[n] = float(PRIOR["bias"].get(n, 0.0))
            changed = True
    if h.get("features") != list(FEATURES):
        h["features"] = list(FEATURES)
        changed = True
    if changed:
        save(h, name)
    return h


def save(head: dict, name: str = "default") -> None:
    HEADS.mkdir(parents=True, exist_ok=True)
    head["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    (HEADS / f"{name}.json").write_text(json.dumps(head, ensure_ascii=False, indent=1), encoding="utf-8")


def _vec(features: dict, feats) -> np.ndarray:
    return np.asarray([float(features.get(f, 0.0)) for f in feats], dtype=np.float32)


def forward(head: dict, features: dict) -> tuple[dict, dict]:
    """features -> (axes, actions). Pure function of the JSON + input."""
    feats = head["features"]
    x = _vec(features, feats)
    axes = {n: float(np.dot(x, _vec(head["axes"][n], feats)) + head["bias"].get(n, 0.0)) for n in AXES}
    acts = {n: float(np.dot(x, _vec(head["actions"][n], feats)) + head["bias"].get(n, 0.0)) for n in ACTIONS}
    axes = {k: float(np.tanh(v)) for k, v in axes.items()}          # -1..1
    acts = {k: float(1.0 / (1.0 + np.exp(-v))) for k, v in acts.items()}  # 0..1
    return axes, acts


def update(head: dict, features: dict, reward: float, lr: float = 0.02, *, why: str = "") -> dict:
    """在线学习一步。lr 参数保留仅为向后兼容，实际学习率由 learn.meta 管理。

    【2026-11-21】旧的 `w += lr*r*x*(y-0.5)` 只是放大现有输出、不朝结果学习，
    会漂成与处境无关的大常数。真正的学习规则见 learn.update（带权逻辑回归 +
    带基线策略梯度 + RWR + L2 拉回先验 + 梯度裁剪）。这里委托给它。
    """
    from . import learn as _learn
    return _learn.update(head, features, reward, why=why)


def value(head: dict, features: dict) -> float:
    """此刻"值不值得互动"的预期（0..1）。

    这不是 learn.update 学出来的额外权重，而是复用 speak 这个"开口会不会被
    接受"的概率当作价值代理——同一件事：她越觉得"这时开口会被接受"，
    就越说明此刻是好的互动窗口。单独拉出来命名，是为了语义清晰、也给
    将来换成独立的价值函数留接口。
    """
    _, acts = forward(head, features)
    return float(acts.get("speak", 0.0))
