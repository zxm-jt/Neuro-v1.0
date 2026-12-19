"""learn.py — 真正让"读出头"变好的学习规则（不是放大现有输出）。

【旧规则错在哪】
heads.update 原来是：

    err = (y - 0.0) * r          # y = 当前输出
    w += lr * err * x

这**不是**任何目标的梯度。它的效果是：只要 r>0，就把当前输出推得更极端
（本来想说 0.7 就更想说 0.9），r<0 就压回去。于是：
  · 学会的不是"这个时刻该不该开口"，而是"上次我开口了并且被夸 → 以后都更爱开口"；
  · 没有基线，一次夸奖能把权重推到很久；没有正则，权重会慢慢漂成一个
    跟处境无关的大常数（实测 updates=39 时 valence 的 intero_replied 已经从
    先验 0.9 漂到 0.978，而它跟"当时发生了什么"毫无关系）。

【现在的规则（三条，都能算清楚）】

1) speak = "此刻开口会不会被接受" 的概率 → **带权逻辑回归**
     标签 t = 1[r > 0]，样本权重 |r|
     Δw = lr · |r| · (t − σ(z)) · x
   为什么这样对：Brier 分 (σ(z) − t)² 对 z 的梯度就是 (σ(z) − t)，
   乘 |r| 是"有结果的经验更算数"。这条通路的"越好"是可测量的——
   她的开口倾向会越来越准地预测"这一刻该不该说"。

2) look / withdraw 没有直接标签 → **带基线的策略梯度（REINFORCE）**
     优势 A = r − baseline（baseline = 回报运行均值，只降方差不改方向）
     Δw = lr · A · (a − ā) · x      （ā = 该动作输出的运行均值）
   r 好于平时 → 强化此刻这个动作的倾向；差于平时 → 削弱。基线保证
   "一直做同一件事"不会被无条件奖励。

3) 4 条情绪轴 → **优势加权回归（RWR）**
     结果好：t = 当时的轴值（"这种处境就该有这种感觉" → 记住这个映射）
     结果差：t 向基线收缩（"刚才那种感觉没帮上忙" → 下次别那么极端）
   Δw = lr · |r| · (t − y) · x

【安全阀（三条，缺一不可）】
  · L2 拉回先验：每步 w += wd·(prior − w)。学得再猛也不会离开"生物先验"太远，
    删掉 heads/*.json 就能完全回到出厂。
  · 权重上限：|w| ≤ w_max，防止单次极端 reward 造出一个巨大的常数项。
  · 学习率衰减：lr / (1 + n/lr_half)，样本越多步子越小（收敛而不是乱跳）。

这里不 import heads（避免循环）：所有函数只对 head 这个 dict 做纯数值运算，
特征顺序由 head["features"] 给出。
"""
from __future__ import annotations

import math

import numpy as np

AXES = ("valence", "arousal", "tension", "satiety")
ACTIONS = ("speak", "look", "withdraw", "act")

DEFAULTS = {
    "lr": 0.05,          # 单步学习率（比旧的 0.02 大，因为现在有基线+正则兜着）
    "lr_half": 400.0,    # 每 400 个样本学习率减半
    "wd": 0.004,         # L2 拉回先验的强度（每步）
    "w_max": 4.0,        # 单权重上限
    "baseline_tau": 40.0,  # 回报基线的滑动窗口长度
    "label_eps": 0.02,   # |r| 小于这个视为"没有结果"，不产生标签
    # 【2026-12-12】优势死区：|r - baseline| 小于这个 = 与平时无异 → 不学。
    # 没有它，恒定奖励会让 adv 永远微正、标签永远是正类。
    "adv_eps": 0.01,
}


# ---------------------------------------------------------------- 基础件
def vec(head: dict, features: dict) -> np.ndarray:
    return np.asarray([float(features.get(f, 0.0) or 0.0) for f in head["features"]],
                      dtype=np.float32)


def _sig(z: float) -> float:
    if z >= 0:
        return 1.0 / (1.0 + math.exp(-z))
    e = math.exp(z)
    return e / (1.0 + e)


def _row(head: dict, group: str, name: str) -> np.ndarray:
    return np.asarray([float(head[group][name].get(f, 0.0)) for f in head["features"]],
                      dtype=np.float32)


def _put_row(head: dict, group: str, name: str, w: np.ndarray, w_max: float):
    np.clip(w, -w_max, w_max, out=w)
    d = head[group][name]
    for i, f in enumerate(head["features"]):
        d[f] = float(w[i])


def logits(head: dict, features: dict) -> tuple[np.ndarray, np.ndarray]:
    """未过激活的 z（axes 走 tanh，actions 走 sigmoid）。"""
    x = vec(head, features)
    za = np.asarray([float(np.dot(x, _row(head, "axes", n))) + float(head["bias"].get(n, 0.0))
                     for n in AXES], dtype=np.float32)
    zc = np.asarray([float(np.dot(x, _row(head, "actions", n))) + float(head["bias"].get(n, 0.0))
                     for n in ACTIONS], dtype=np.float32)
    return za, zc


def meta(head: dict) -> dict:
    m = head.get("meta")
    if not isinstance(m, dict):
        m = {}
        head["meta"] = m
    for k, v in DEFAULTS.items():
        m.setdefault(k, v)
    m.setdefault("baseline", 0.0)          # 回报运行均值
    m.setdefault("act_mean", {a: 0.5 for a in ACTIONS})
    m.setdefault("ax_mean", {a: 0.0 for a in AXES})
    m.setdefault("samples", 0)
    m.setdefault("good", 0)
    m.setdefault("bad", 0)
    return m


def lr_now(head: dict) -> float:
    m = meta(head)
    return float(m["lr"]) / (1.0 + float(m["samples"]) / max(1.0, float(m["lr_half"])))


# ---------------------------------------------------------------- 更新
def update(head: dict, features: dict, reward: float, *, why: str = "",
           snap_prior: bool = True) -> dict:
    """一步在线学习。返回 head 本身（与旧 heads.update 契约一致，调用方会
    `head = update(head, ...)`），状态信息写进 head["meta"]["last_update"]。"""
    m = meta(head)
    r = float(reward)
    if not math.isfinite(r):
        m["last_update"] = {"skipped": "nan"}
        return head
    r = max(-1.0, min(1.0, r))
    x = vec(head, features)
    if not np.any(x):
        m["last_update"] = {"skipped": "no_features"}
        return head

    if snap_prior and "prior" not in m:
        m["prior"] = {g: {n: dict(head[g][n]) for n in head[g]} for g in ("axes", "actions")}
        m["prior"]["bias"] = dict(head.get("bias", {}))
    # 【2026-12-12】老存档的 prior.bias 可能缺键（实测缺 act），
    # 缺键的那条通道就永远不受正则约束。这里补齐。
    if "prior" in m:
        _prb = m["prior"].setdefault("bias", {})
        for _n in list(AXES) + list(ACTIONS):
            _prb.setdefault(_n, float(head.get("bias", {}).get(_n, 0.0)))

    lr = lr_now(head)
    wd = float(m["wd"])
    w_max = float(m["w_max"])
    za, zc = logits(head, features)
    axes = np.tanh(za)
    acts = 1.0 / (1.0 + np.exp(-zc))

    has_label = abs(r) >= float(m["label_eps"])
    # 回报基线：指数滑动平均（长窗口，不跟着单次事件跳）
    tau = max(2.0, float(m["baseline_tau"]))
    if has_label:
        m["baseline"] = float(m["baseline"] + (r - float(m["baseline"])) / tau)
    adv = r - float(m["baseline"])
    # 【2026-12-12 死区】adv 落在死区内 = "这次结果和平时没差别" → 不产生标签。
    # 没有这一步，恒定奖励下 baseline 只会无限逼近 r 而不等于 r，
    # 于是 adv 永远是极小的正数 → 标签永远是正类（实测 600 次全正）。
    # 没信息就不学，这是在线学习的第一原则。
    adv_eps = float(m.get("adv_eps", 0.01))
    has_signal = has_label and abs(adv) >= adv_eps

    touched = {n: False for n in ACTIONS}
    touched["axes"] = False
    xnorm = float(np.dot(x, x)) or 1.0

    # ---- 1) speak：带权逻辑回归（这是"越用越准"的主通路）----
    if has_signal:
        # 【2026-12-12 修 · 标签失衡】旧版 t = 1[r > 0]。
        # 实测 8,296 次更新里 正类 8,233 / 负类 63（99.2% 正）——
        # 奖励回路几乎从不给负反馈（"用户 45 秒内回了话"→ r=0.25 恒定为正），
        # 于是逻辑回归把 bias.speak 从先验 -0.2 一路推到 1.75（σ≈0.85），
        # 而开口门槛只有 0.36/0.68。结果：drv.speak 不再是"状态→想不想说"的
        # 读出，而是一个【接近常数】的 0.85 —— "主动性由大脑掌握"在这个前提下
        # 是假的，任何加权倾斜都只会让她不停说话。
        #
        # 改成【相对基线的标签】：只有比平时更好才算正类。
        # adv 由上方长窗口 EMA 维护，正负因此天然平衡，
        # 学到的是"这一刻比平常更适合开口"，而不是"开口总是对的"。
        t = 1.0 if adv > 0 else 0.0
        err = (float(acts[0]) - t) * abs(r)          # Brier 的梯度
        w = _row(head, "actions", "speak") - lr * err * x / math.sqrt(xnorm)
        _put_row(head, "actions", "speak", w, w_max)
        head["bias"]["speak"] = float(np.clip(
            float(head["bias"].get("speak", 0.0)) - lr * err, -3.0, 3.0))
        touched["speak"] = True
        m["good" if r > 0 else "bad"] = int(m.get("good" if r > 0 else "bad", 0)) + 1

    # ---- 2) look / withdraw：带基线的策略梯度 ----
    for i, name in enumerate(ACTIONS[1:], start=1):
        ā = float(m["act_mean"].get(name, 0.5))
        a = float(acts[i])
        if abs(adv) < 1e-6:
            pass
        else:
            g = adv * (a - ā)
            # 【2026-12-18 修】策略梯度是上升：结果好(adv>0)且此刻比平时更偏(a>ā)
            # → 加大这组权重。旧版写成 `- lr*g*x`，把被奖励的倾向反而压回去。
            w = _row(head, "actions", name) + lr * g * x / math.sqrt(xnorm)
            _put_row(head, "actions", name, w, w_max)
            touched[name] = True
        m["act_mean"][name] = float(ā + (a - ā) / tau)

    # ---- 3) 4 条轴：优势加权回归 ----
    if has_signal:
        for i, name in enumerate(AXES):
            y = float(axes[i])
            b = float(m["ax_mean"].get(name, 0.0))
            if adv > 0:
                t = y                                   # 记住"这种处境该这么感觉"
            else:
                t = b + 0.5 * (y - b)                   # 收缩一半：刚才那感觉没帮上忙
            err = (y - t) * abs(r)
            w = _row(head, "axes", name) - lr * err * x / math.sqrt(xnorm)
            _put_row(head, "axes", name, w, w_max)
            touched["axes"] = True
            m["ax_mean"][name] = float(b + (y - b) / tau)

    # ---- 安全阀：L2 拉回先验 ----
    prior = m.get("prior")
    if prior and wd > 0:
        for g, grp in (("axes", AXES), ("actions", ACTIONS)):
            for n in grp:
                p = prior.get(g, {}).get(n) or {}
                if not p:
                    continue
                w = _row(head, g, n)
                pw = np.asarray([float(p.get(f, 0.0)) for f in head["features"]],
                                dtype=np.float32)
                _put_row(head, g, n, w + wd * (pw - w), w_max)

        # 【2026-12-12 修 · bias 也要回拉】
        # 旧版安全阀只遍历 weights 行，bias 完全不受正则约束 ——
        # 于是 bias.speak 从先验 -0.2 单调漂到 1.75 再也没回来过。
        # bias 是"没有输入时的倾向"，它漂走等于这个人的基线性情变了，
        # 而且变化不来自任何输入，纯粹是梯度累积的产物。
        # 这里给它和权重同样的回拉，速率取 wd 的 8 倍（bias 只有 8 个数，
        # 允许它比单个权重动得快一点，但仍然被先验拴住）。
        pb = prior.get("bias") or {}
        for n in list(AXES) + list(ACTIONS):
            if n in pb:
                cur = float(head["bias"].get(n, 0.0))
                head["bias"][n] = float(np.clip(
                    cur + wd * 8.0 * (float(pb[n]) - cur), -3.0, 3.0))

    m["samples"] = int(m.get("samples", 0)) + 1
    head["updates"] = int(head.get("updates", 0)) + 1
    m["last_update"] = {"r": round(r, 4), "adv": round(float(adv), 4), "lr": round(lr, 5),
                        "baseline": round(float(m["baseline"]), 4),
                        "touched": [k for k, v in touched.items() if v], "why": why[:32]}
    return head


# ---------------------------------------------------------------- 评估
def evaluate(head: dict, eps: list[dict], *, label_eps: float = 0.02) -> dict:
    """用一批经验评估读出头"准不准"。

    主指标 Brier：把 speak 当作 P(开口被接受)，与真实结果比。
        brier = mean( (speak − 1[r>0])² )        越低越好
    对照 skill：拿"永远猜基础发生率"当基准，看学到的比她瞎猜强多少。
        skill = 1 − brier / brier_base            >0 = 比瞎猜强
    另一项 axis_mse：4 轴对她自己"当时怎么感觉"的重建误差（记忆保真度）。
    """
    lab = [e for e in eps if abs(float(e.get("r", 0.0))) >= label_eps]
    n = len(lab)
    if n == 0:
        return {"n": 0, "brier": None, "skill": None, "axis_mse": None,
                "base_rate": None, "mean_speak": None}
    labels = np.asarray([1.0 if float(e["r"]) > 0 else 0.0 for e in lab], dtype=np.float32)
    p = np.zeros(n, dtype=np.float32)
    ax_err = 0.0
    for i, e in enumerate(lab):
        za, zc = logits(head, e.get("f") or {})
        p[i] = 1.0 / (1.0 + np.exp(-float(zc[0])))
        want = np.asarray([float((e.get("ax") or {}).get(k, 0.0)) for k in AXES], dtype=np.float32)
        ax_err += float(np.mean((np.tanh(za) - want) ** 2))
    brier = float(np.mean((p - labels) ** 2))
    base = float(np.mean(labels))
    brier_base = float(np.mean((base - labels) ** 2))
    # 【2026-11-22 修复】全正/全负样本时 base_rate=0 或 1 → brier_base=0。
    # 旧写法 `or 1e-9` 会让 skill = 1 - brier/1e-9 爆成天文负数（实测 -5400 万），
    # 且这个假 skill 会污染 trainer 的"变好才落盘"判定。正确语义：
    # 没有对照（瞎猜的基准本身就是确定性的、方差为 0）时，skill 无定义 → 报 None。
    # 此时"越用越准"应由 Brier 绝对值的下降来体现，而不是一个失真的 skill。
    skill = (1.0 - brier / brier_base) if brier_base > 1e-9 else None
    return {
        "n": n,
        "brier": round(brier, 5),
        "brier_base": round(brier_base, 5),
        "skill": (round(skill, 4) if skill is not None else None),
        "axis_mse": round(ax_err / n, 5),
        "base_rate": round(base, 4),
        "mean_speak": round(float(np.mean(p)), 4),
    }


def fit(head: dict, eps: list[dict], *, epochs: int = 1, shuffle_seed: int | None = 0,
        max_steps: int = 4000) -> dict:
    """在一批经验上做离线拟合（重放）。原地修改 head。"""
    if not eps:
        return {"steps": 0}
    import random
    rng = random.Random(shuffle_seed)
    pool = list(eps)
    steps = 0
    for _ in range(max(1, int(epochs))):
        if shuffle_seed is not None:
            rng.shuffle(pool)
        for e in pool:
            if steps >= max_steps:
                break
            update(head, e.get("f") or {}, float(e.get("r", 0.0)), why="replay")
            steps += 1
        if steps >= max_steps:
            break
    return {"steps": steps}
