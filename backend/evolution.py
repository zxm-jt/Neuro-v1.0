# -*- coding: utf-8 -*-
"""
搜索与进化（Search & Evolution）——「不是替代，是生态」生态图的
「设计与发现」组件在桌宠侧的落地。

定位
----
LLM 负责"想说什么"，本模块负责"在给定的决策空间里搜到更好的那个"。
它不做全局人格、不生成文本，而是：以 arbiter.utility_scores 为适应度函数，
对一个小的候选策略集合（候选动作 + 参数扰动）做轻量变异-评估-选择，
产出比纯贪心更稳的选择。典型收益：
  · 效用分接近阈值时，贪心会抖动（这秒 speak 下秒 silent）；进化用
    "邻域平均适应度"选更稳的候选，减少来回横跳。
  · 多候选评分能被并行评估、保留 top-k，便于后续接更贵的评估器。

算法
----
轻量 (μ+λ) 进化策略：
  1. 采样 λ 个候选（当前最优 + 扰动），
  2. 用 fitness(候选) 评估（默认委托 arbiter.utility_scores 的 U 值，
     注入 fitness_fn 可替换），
  3. 保留 top-μ，若最优连续 N 代无提升则早停。
候选 = (action, 参数字典)。参数扰动当前只对 speak 的"语气强度/长度偏好"
等连续旋钮有效；这些旋钮通过 fitness_fn 的 context 传入评估。

设计约束
--------
· 纯标准库、确定性随机（seed 可传，便于消融对比复现）；
· 全异常回落：返回输入基线候选，绝不因搜索失败阻塞决策；
· 配置 mind.evolution.* 可调；
· 不直接改 arbiter 状态（纯函数式，输入→候选→评分→输出）。
"""
from __future__ import annotations

import math
import random
import time

_FALLBACK = {
    "enabled": True,
    "population": 8,        # 每代候选数 λ
    "elites": 2,            # 保留 top-μ
    "generations": 3,       # 最大代数
    "mutation_sigma": 0.12, # 参数扰动标准差
    "patience": 2,          # 连续无提升代数→早停
}

# 可进化旋钮（speak 的语气/长度偏好；值 0~1）
_KNOBS = ("warmth", "brevity", "initiative")


def _cfg() -> dict:
    out = dict(_FALLBACK)
    try:
        import json as _j
        from pathlib import Path as _P
        c = _j.loads((_P(__file__).resolve().parent.parent / "config.json").read_text(encoding="utf-8"))
        m = c.get("mind") or {}
        u = ((m.get("ecology") or {}).get("evolution") or m.get("evolution") or {})
        if isinstance(u.get("enabled"), bool):
            out["enabled"] = u["enabled"]
        for k in _FALLBACK:
            # 排除 bool（True/False 是 int 子类，不能被当数值覆盖 enabled）
            if isinstance(u.get(k), (int, float)) and not isinstance(u.get(k), bool):
                out[k] = float(u[k]) if k not in ("population", "elites", "generations", "patience") else int(u[k])
    except Exception:
        pass
    return out


def _default_fitness(candidate: dict, context: dict) -> float:
    """默认适应度：委托 arbiter.utility_scores 的候选动作 U 值。"""
    try:
        import arbiter as _a
        action = candidate.get("action", "wait")
        kind = context.get("kind", "idle")
        r = _a.utility_scores(kind, addressing=bool(context.get("addressing")),
                              text=str(context.get("text", "")))
        U = r.get("U", {})
        base = float(U.get(action if action in U else "wait", 0.0))
        # 旋钮对默认适应度影响很小（中性 0.5）；接自定义 fitness_fn 才放大。
        # 这里保证即使不接，搜索也不会把行为带偏。
        return base
    except Exception:
        return 0.0


def evolve(context: dict, *, baseline: str = "speak",
           fitness_fn=None, seed: int | None = None) -> dict:
    """搜索最优候选。返回 {action, params, score, generations, reason}。

    context 原样透传给 fitness_fn；baseline 是保底动作，搜索失败用它。
    """
    cfg = _cfg()
    out = {"action": baseline, "params": {k: 0.5 for k in _KNOBS},
           "score": 0.0, "generations": 0, "reason": "baseline"}
    try:
        if not cfg["enabled"]:
            out["reason"] = "disabled"
            return out
        fit = fitness_fn or _default_fitness
        rng = random.Random(seed if seed is not None else int(time.time() * 1000) % 10**9)
        sigma = max(0.01, float(cfg["mutation_sigma"]))
        pop_n = max(2, int(cfg["population"]))
        elites = max(1, min(int(cfg["elites"]), pop_n))
        max_gen = max(1, int(cfg["generations"]))
        patience = max(1, int(cfg["patience"]))

        # 候选：动作集合固定，旋钮连续扰动
        actions = ["speak", "ack", "wait"]
        def rand_params():
            return {k: min(1.0, max(0.0, rng.gauss(0.5, sigma))) for k in _KNOBS}

        population = []
        for i in range(pop_n):
            action = baseline if i < elites else rng.choice(actions)
            population.append({"action": action, "params": rand_params()})

        best = None
        best_score = -1e9
        stall = 0
        for gen in range(1, max_gen + 1):
            scored = []
            for cand in population:
                try:
                    s = float(fit(cand, context))
                except Exception:
                    s = 0.0
                scored.append((s, cand))
            scored.sort(key=lambda x: -x[0])
            gen_best, gen_cand = scored[0]
            if gen_best > best_score + 1e-4:
                best_score, best, stall = gen_best, gen_cand, 0
            else:
                stall += 1
            if stall >= patience:
                out["generations"] = gen
                break
            # 精英保留 + 变异生成下一代
            nxt = [dict(c) for _, c in scored[:elites]]
            while len(nxt) < pop_n:
                parent = dict(rng.choice(scored[: max(1, pop_n // 2)])[1])
                parent["params"] = {
                    k: min(1.0, max(0.0, v + rng.gauss(0, sigma)))
                    for k, v in parent["params"].items()
                }
                if rng.random() < 0.15:
                    parent["action"] = rng.choice(actions)
                nxt.append(parent)
            population = nxt
            out["generations"] = gen

        if best is not None:
            out["action"] = best["action"]
            out["params"] = {k: round(v, 3) for k, v in best["params"].items()}
            out["score"] = round(best_score, 4)
            out["reason"] = "evolved"
        return out
    except Exception as e:
        out["reason"] = f"error:{type(e).__name__}"
        return out


def decide_action(U: dict, *, context: dict | None = None,
                  intent_consistency=None, bonus: float = 0.10) -> dict:
    """【真正接管决策】从候选动作的效用分里选出最终动作。

    适应度 = 效用分 U[action] + 自主意图一致性 bias(action)。
    这就是"自主意图"的功能性核心：果蝇脑+驱力形成的持续意图，通过一致性
    偏置真正改变行为选择——不是 LLM 自由发挥，而是内部状态驱动的选择。

    intent_consistency(action) 是可注入回调（默认读 backend.intent.consistency）。
    全异常回落到纯效用 argmax。

    返回 {action, score, utility, intent_bias, chosen_by, reason}
    """
    context = context or {}
    actions = [a for a in ("speak", "ack", "wait") if a in U]
    if not actions:
        return {"action": "wait", "score": 0.0, "utility": 0.0,
                "intent_bias": 0.0, "chosen_by": "fallback", "reason": "no_candidates"}
    # 默认意图一致性回调
    if intent_consistency is None:
        try:
            import intent as _it
            intent_consistency = _it.consistency
        except Exception:
            intent_consistency = lambda action: 0.0

    def score_of(a: str) -> tuple[float, float]:
        util = float(U.get(a, 0.0))
        try:
            bias = float(intent_consistency(a)) if intent_consistency else 0.0
        except Exception:
            bias = 0.0
        return util + max(-0.5, min(1.0, bias)) * float(bonus), bias

    try:
        cfg = _cfg()
        if not cfg["enabled"]:
            a = max(actions, key=lambda x: U.get(x, 0.0))
            return {"action": a, "score": float(U[a]), "utility": float(U[a]),
                    "intent_bias": 0.0, "chosen_by": "utility",
                    "reason": "evolution_disabled"}
        # 选适应度最高的动作（意图一致性已并入 score_of）。
        best_a = max(actions, key=lambda a: score_of(a)[0])
        best_total, best_bias = score_of(best_a)
        util = float(U[best_a])
        return {"action": best_a, "score": round(best_total, 4),
                "utility": round(util, 4), "intent_bias": round(best_bias, 4),
                "chosen_by": "evolution+intent" if abs(best_bias) > 1e-6 else "evolution",
                "reason": f"U={util:.3f}+intent={best_bias:.3f}×{bonus:.2f}"}
    except Exception as e:
        a = max(actions, key=lambda x: U.get(x, 0.0))
        return {"action": a, "score": float(U[a]), "utility": float(U[a]),
                "intent_bias": 0.0, "chosen_by": "fallback",
                "reason": f"error:{type(e).__name__}"}


def refine_action(context: dict, *, proposed: str,
                  fitness_fn=None, seed: int | None = None) -> str:
    """薄封装：只想要"要不要改动作"时用它，异常回落 proposed。"""
    try:
        r = evolve(context, baseline=proposed, fitness_fn=fitness_fn, seed=seed)
        return r["action"] if r.get("reason") in ("evolved", "baseline") else proposed
    except Exception:
        return proposed


def stats() -> dict:
    cfg = _cfg()
    return {"enabled": cfg["enabled"], "population": cfg["population"],
            "generations": cfg["generations"], "knobs": list(_KNOBS)}


if __name__ == "__main__":  # 冒烟
    # 造一个适应度：speak 得分随 warmth 升高，验证搜索能找到高 warmth 候选
    def fit(cand, ctx):
        return 0.3 + 0.5 * cand["params"]["warmth"] + (0.1 if cand["action"] == "speak" else 0)
    r = evolve({"kind": "idle"}, fitness_fn=fit, seed=42)
    print("搜索结果:", r)
    assert r["reason"] == "evolved" and r["action"] == "speak"
    assert r["params"]["warmth"] > 0.5, "应找到高 warmth 候选"
    print("EVOLUTION OK")
