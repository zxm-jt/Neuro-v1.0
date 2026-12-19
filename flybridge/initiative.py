# -*- coding: utf-8 -*-
"""initiative.py -- 从脑状态里"长出来"的主动性（涌现式冲动发生器）。

【要解决什么】
旧版主动性 = 算法调度：`_idle_worker` 每 5s 轮询"距上次交互 > 20s?"，
到点就让她说话 —— 时机是计时器定的，不是她定的。这就是"算法强行让她主动"。

【本模块的做法】
主动性 = 两个"冲动"(urge) 的连续动力学：
    du/dt = (F(脑状态) - u) / tau + sigma * dW        （漏积分 + 奥恩斯坦噪声）
· F(脑状态)：此刻脑的连续状态（自发放电、新奇、唤醒、回忆、learned
  speak/act 读出）合成的"驱力"——她越被激起/越好奇/越想起来什么，
  冲动涨得越快。dW 是神经噪声。
· u 穿过阈值（滞回：上穿 0.62 发一次，回落到 0.40 以下才允许下一次）
  → 发出一条 initiative 事件（想说话 / 想动手）。

事件时刻因此由【连续状态 × 噪声】产生：不规则、不可脚本化、随她的
内在状态浓淡起伏 —— 看起来是"她自己想说话了"，而不是"计时器到点了"。
learned acts（多巴胺塑形的读出）参与 F，所以她被奖励过的"主动"
以后会更容易发生 —— 主动性本身可学习。

【边界 · 重要】
本模块只产生【冲动】，不产生【内容】也不执行【动作】。
消费端（backend/initiative.py + neuro_server 的 worker）把冲动兑现成
一次说话/一次操作，途中所有安全闸（不打断、不自言自语盖过自己、
任务忙碌否决）只做【否决】，绝不做【触发】。否决可以压住一次冲动，
但没有任何算法能凭空造出一次冲动——这是"大脑主控"的硬边界。

纯 Python 无 numpy：可单测，不碰连接组。
"""
from __future__ import annotations

import math
import random
import time
from typing import Optional

# 通道定义：speak=想说话，act=想动手（看/练/整理）
CHANNELS = ("speak", "act")

# 默认动力学参数（config 的 initiative 段可覆盖）
DEFAULTS = {
    "speak": {
        "tau_s": 90.0,        # 漏积分时间常数：冲动的"记忆"长度
        "sigma": 0.055,       # 噪声强度：越大时机越不规则（涌现感的来源）
        "th_on": 0.62,        # 上穿阈值：发出一次冲动
        "th_off": 0.40,       # 滞回下限：回落到此以下才允许下一次
        "floor": 0.12,        # 驱力为零时的底噪基线（她永远不会完全"无欲"，
                              #   但很低 —— 长时间静默后偶发的一次自言自语）
    },
    "act": {
        "tau_s": 140.0,
        "sigma": 0.045,
        "th_on": 0.58,
        "th_off": 0.36,
        "floor": 0.08,
    },
}


class UrgeDynamics:
    """单通道漏积分冲动发生器。线程不安全（只在脑线程/单测里用）。"""

    def __init__(self, name: str, params: dict | None = None,
                 rng: random.Random | None = None):
        self.name = name
        p = dict(DEFAULTS.get(name, DEFAULTS["speak"]))
        if params:
            p.update({k: float(v) for k, v in params.items() if v is not None})
        self.tau_s = max(5.0, p["tau_s"])
        self.sigma = max(0.0, p["sigma"])
        self.th_on = p["th_on"]
        self.th_off = min(p["th_off"], self.th_on - 0.02)
        self.floor = max(0.0, p["floor"])
        self.u = self.floor            # 当前冲动值
        self._armed = True             # 滞回闸：False = 刚发过，待回落
        self._last_fire = 0.0
        self._seq = 0
        self._rng = rng or random.Random()

    # ---- 动力学 ----
    def step(self, dt: float, drive: float) -> Optional[dict]:
        """推进一个时间步。drive ∈ [0,1] 是此刻的驱力（脑状态合成）。
        穿阈返回事件 dict，否则 None。"""
        dt = max(1e-3, min(5.0, float(dt)))
        d = max(0.0, min(1.0, float(drive)))
        target = self.floor + (1.0 - self.floor) * d
        # 漏积分
        self.u += (target - self.u) * (dt / self.tau_s)
        # 奥恩斯坦-乌伦贝克式噪声（离散近似）
        if self.sigma > 0.0:
            self.u += self.sigma * self._rng.gauss(0.0, 1.0) * math.sqrt(dt)
        self.u = max(0.0, min(1.5, self.u))

        if not self._armed:
            if self.u <= self.th_off:
                self._armed = True
            return None
        if self.u >= self.th_on:
            # 【积分-放电-重置】穿阈后冲动回落到 th_off 之下——
            # "说了就痛快了"。不重置的话恒定驱力下 u 会一直停在阈上，
            # 永远不会再发第二次（2026-12-04 测试抓到的真 bug）。
            # 重置 + 噪声 = 间隔不规则但可持续，这正是涌现感的来源。
            self._armed = False
            self.u = max(0.0, min(self.u, self.th_off * 0.6))
            self._seq += 1
            self._last_fire = time.time()
            return {"id": self._seq, "channel": self.name,
                    "urge": round(self.u, 3), "drive": round(d, 3),
                    "at": round(self._last_fire, 3)}
        return None

    def force_reset(self, value: float | None = None):
        """测试/诊断用：重置冲动值与滞回闸。"""
        self.u = self.floor if value is None else max(0.0, float(value))
        self._armed = True

    def state(self) -> dict:
        return {"urge": round(self.u, 3), "armed": self._armed,
                "drive_floor": self.floor, "seq": self._seq}


class InitiativeCore:
    """双通道（speak/act）冲动发生器 + 驱力合成。brain_server 每步喂一次。"""

    def __init__(self, cfg: dict | None = None, seed: int | None = None):
        cfg = cfg or {}
        rng = random.Random(seed)
        self.dyn = {
            "speak": UrgeDynamics("speak", cfg.get("speak"), rng),
            "act": UrgeDynamics("act", cfg.get("act"), rng),
        }
        self._events: list[dict] = []     # 最近事件（环形，供 snapshot 拉取）
        self._max_keep = 24

    # ---- 驱力合成：脑的连续状态 → 冲动涨速 ----
    @staticmethod
    def speak_drive(feats: dict, axes: dict, acts: dict) -> float:
        """想说话的驱力。全部来自脑自己的量，没有任何"该说话了"的外部输入。

        spont   自发放电率 —— 脑在"转"，就有话想说
        novelty 1-习惯化 —— 新东西让她想开口
        arousal 唤醒轴 —— 被激起时更想说话
        recall  回忆强度 —— 想起什么的时候想说
        speak   多巴胺塑形的读出 —— 她被奖励过的"主动开口"倾向
        intero  company_satiety 的补 —— 久没人理，想说话（孤独项）
        """
        f = feats or {}
        ax = axes or {}
        a = acts or {}
        x = (0.22 * min(1.0, float(f.get("spont", 0.0)) * 6.0)
             + 0.20 * max(0.0, float(f.get("novelty", 0.0)))
             + 0.16 * max(0.0, float(ax.get("arousal", 0.0)))
             + 0.14 * min(1.0, float(f.get("recall_conf", 0.0)) * 1.5)
             + 0.18 * max(0.0, float(a.get("speak", 0.0)))
             + 0.10 * (1.0 - max(0.0, min(1.0, float(f.get("intero_replied", 0.5))))))
        return max(0.0, min(1.0, x))

    @staticmethod
    def act_drive(feats: dict, axes: dict, acts: dict) -> float:
        """想动手的驱力：新奇/视觉驱动/内驱力 + learned act 读出。"""
        f = feats or {}
        ax = axes or {}
        a = acts or {}
        x = (0.26 * max(0.0, float(f.get("novelty", 0.0)))
             + 0.22 * min(1.0, float(f.get("vis", 0.0)) * 2.0)
             + 0.18 * min(1.0, float(f.get("drive", 0.0)) * 0.7)
             + 0.22 * max(0.0, float(a.get("act", 0.0)))
             + 0.12 * max(0.0, float(ax.get("arousal", 0.0))))
        return max(0.0, min(1.0, x))

    def step(self, dt: float, feats: dict, axes: dict, acts: dict) -> list[dict]:
        """推进双通道。返回本步发出的事件列表（0..2 条）。"""
        out = []
        for ch in CHANNELS:
            drv = (self.speak_drive if ch == "speak" else self.act_drive)(feats, axes, acts)
            ev = self.dyn[ch].step(dt, drv)
            if ev:
                out.append(ev)
        if out:
            self._events.extend(out)
            if len(self._events) > self._max_keep:
                self._events = self._events[-self._max_keep:]
        return out

    def drain(self, after_id: dict | None = None) -> list[dict]:
        """消费端拉取新事件。after_id: {channel: 已消费的最大 id}。"""
        after_id = after_id or {}
        out = []
        for ch in CHANNELS:
            seen = int(after_id.get(ch, 0) or 0)
            for ev in self._events:
                if ev["channel"] == ch and ev["id"] > seen:
                    out.append(ev)
        return out

    def snapshot(self) -> dict:
        return {
            "speak": self.dyn["speak"].state(),
            "act": self.dyn["act"].state(),
            "events": list(self._events[-6:]),
        }
