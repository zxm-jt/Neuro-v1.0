# -*- coding: utf-8 -*-
"""
强化学习层（Adaptation）——「不是替代，是生态」生态图的
「开放环境持续适应」组件在桌宠侧的落地。

定位
----
reflection.py 只是"记录+给建议（不自动生效）"。本模块更进一步：把用户真实
反应（responded / ignored / dismissed）当成奖励信号，对效用权重做在线自适应，
让"打扰成本/社交价值/阈值"随这个用户的实际偏好缓慢漂移——同样的场景，
老被忽略就自动更保守，常有回应就适度更主动。这是生态图里"强化学习=适应"
的桌宠侧投影，不是训练大模型。

安全设计（关键）
----------------
· 只调"幅度"，不无限漂移：每个可调参数有 [min, max]，单次步长极小；
· 不改 config 文件本身（config 是用户真相源）：权重增量落 memory/adaptation.json，
  arbiter 读取时叠加；人可随时删这个文件回到出厂权重；
· 尊重 reflection 的"建议不自动生效"立场——本模块默认 enabled=false，
  要显式打开 mind.adaptation.enabled 才生效（避免悄悄改行为）；
· 全异常回落中性（增量 0）。
"""
from __future__ import annotations

import json
import math
import time
from pathlib import Path

from memory_system import state_path

_STATE = Path(state_path("adaptation.json", for_write=True))

_FALLBACK = {
    "enabled": False,            # 默认关：需显式开启才在线学习
    "lr": 0.015,                 # 单次学习率
    "min_samples": 8,            # 至少这么多反馈才开始调
    "decay_s": 604800.0,         # 增量半衰期（7天）：旧偏好慢慢淡忘
}

# 可调参数：(初值增量=0, 下限, 上限)  —— 增量叠加到 config 权重/阈值上
_BOUNDS = {
    "threshold": (-0.06, 0.06),        # 主动阈值：老被忽略→抬高
    "w_intrusion": (-0.08, 0.10),      # 打扰权重
    "w_social": (-0.10, 0.10),         # 社交价值权重
    "w_novelty": (-0.08, 0.08),        # 新异性权重
}

# 奖励信号 → 各参数的期望方向（+1 增、-1 减）
# responded=好时机(更主动)；ignored=烦(更保守)；dismissed=强烦
_SIGNAL = {
    "responded": {"threshold": -1, "w_intrusion": -1, "w_social": +1, "w_novelty": +0.3},
    "ignored":   {"threshold": +1, "w_intrusion": +1, "w_social": -1, "w_novelty": -0.3},
    "dismissed": {"threshold": +2, "w_intrusion": +2, "w_social": -2, "w_novelty": -0.6},
}


def _cfg() -> dict:
    out = dict(_FALLBACK)
    try:
        c = json.loads((Path(__file__).resolve().parent.parent / "config.json").read_text(encoding="utf-8"))
        m = c.get("mind") or {}
        a = ((m.get("ecology") or {}).get("adaptation") or m.get("adaptation") or {})
        for k in _FALLBACK:
            if isinstance(a.get(k), bool) if k == "enabled" else isinstance(a.get(k), (int, float)):
                out[k] = a[k]
    except Exception:
        pass
    return out


def _empty() -> dict:
    return {"deltas": {k: 0.0 for k in _BOUNDS}, "samples": 0,
            "by_outcome": {}, "updated_at": time.time()}


def _load() -> dict:
    try:
        if _STATE.exists():
            d = json.loads(_STATE.read_text(encoding="utf-8"))
            ds = d.get("deltas") or {}
            d["deltas"] = {k: float(ds.get(k, 0.0)) for k in _BOUNDS}
            d.setdefault("samples", 0)
            d.setdefault("by_outcome", {})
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


def _decay(d: dict, cfg: dict):
    """旧增量按半衰期淡忘，防止一次性事件永久偏置。"""
    try:
        dt = max(0.0, time.time() - float(d.get("updated_at", time.time())))
        factor = 0.5 ** (dt / max(1.0, cfg["decay_s"]))
        for k in d["deltas"]:
            d["deltas"][k] *= factor
    except Exception:
        pass


def observe(outcome: str, *, context: str = "") -> bool:
    """喂入一条用户反应。返回是否真的更新了权重。默认关闭则只累计样本。"""
    cfg = _cfg()
    sig = _SIGNAL.get(str(outcome))
    if not sig:
        return False
    try:
        d = _load()
        _decay(d, cfg)
        d["samples"] = int(d.get("samples", 0)) + 1
        bo = d.setdefault("by_outcome", {})
        bo[outcome] = int(bo.get(outcome, 0)) + 1
        if cfg["enabled"] and d["samples"] >= int(cfg["min_samples"]):
            lr = float(cfg["lr"])
            for k, direction in sig.items():
                if k not in d["deltas"]:
                    continue
                lo, hi = _BOUNDS[k]
                d["deltas"][k] = min(hi, max(lo, d["deltas"][k] + lr * float(direction)))
        _save(d)
        return bool(cfg["enabled"] and d["samples"] >= int(cfg["min_samples"]))
    except Exception:
        return False


def deltas() -> dict:
    """当前权重增量（供 arbiter 叠加）。关闭或未达样本数时返回全 0。"""
    cfg = _cfg()
    if not cfg["enabled"]:
        return {k: 0.0 for k in _BOUNDS}
    try:
        d = _load()
        if int(d.get("samples", 0)) < int(cfg["min_samples"]):
            return {k: 0.0 for k in _BOUNDS}
        return {k: round(v, 4) for k, v in d["deltas"].items()}
    except Exception:
        return {k: 0.0 for k in _BOUNDS}


def apply_to_weights(weights: dict, threshold: float) -> tuple[dict, float]:
    """把增量叠加到 arbiter 的权重与阈值上（纯函数，不改入参）。"""
    d = deltas()
    try:
        w = dict(weights)
        w["intrusion"] = min(1.0, max(0.0, w.get("intrusion", 0.34) + d["w_intrusion"]))
        w["social"] = min(1.0, max(0.0, w.get("social", 0.20) + d["w_social"]))
        w["novelty"] = min(1.0, max(0.0, w.get("novelty", 0.18) + d["w_novelty"]))
        thr = min(0.9, max(0.05, threshold + d["threshold"]))
        return w, thr
    except Exception:
        return dict(weights), threshold


def stats() -> dict:
    d = _load()
    return {"enabled": _cfg()["enabled"], "samples": d.get("samples", 0),
            "by_outcome": d.get("by_outcome", {}), "deltas": d.get("deltas", {})}


def reset() -> bool:
    try:
        if _STATE.exists():
            _STATE.unlink()
        return True
    except Exception:
        return False


if __name__ == "__main__":  # 冒烟
    reset()
    for o in ["ignored"] * 10:
        observe(o)
    print("默认关闭时:", stats())
    print("增量(应为0):", deltas())
    print("ADAPTATION OK")
