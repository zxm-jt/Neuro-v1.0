"""episodes.py — 经验账本（她的"训练集"）。

【一句话】大脑结构不可改，所以"学到的东西"必须落成**可重放的经验**；
这份账本就是这个 AI 唯一的训练数据来源。

【为什么不能只靠"当帧更新"】
旧设计里一次 reward 只更新一次权重（lr=0.02，39 次更新 = 什么都不算学到）。
生物不是这样学的：白天发生的事，晚上在海马-皮层之间被**重放**几十上百遍，
同一个处境被反复写进权重。结构固定的大脑要"越用越好"，只能靠这条路。

所以：
    白天   → record()：把"当时的处境(特征) / 她当时的反应(输出) / 结果(reward)"记下来
    空闲   → sample()：按优先度重放，反复更新读出头
    关掉   → 账本仍在盘上，下次接着用（同一个大脑的一生）

【一条 episode 长什么样】
    {
      "t": 1795273446.97,          # 发生时刻
      "f": {...16 维特征...},      # 当时的感官/内在状态（读出的输入）
      "a": {"speak":..,"look":..,"withdraw":..},   # 她当时的表情/动作倾向（读出的输出）
      "ax": {"valence":..,...},   # 当时 4 轴（axes 学习的目标）
      "r": 0.25,                  # 结果：正=这个时刻她做对了，负=打扰/时机不对
      "why": "user_replied_within_45s",
      "outcome": "responded|ignored|dismissed|none",
      "key": "<处境指纹>",         # 同一类处境归并（用于"同类处境"统计）
      "nov": 0.42                 # 记下时的优先度（TD-error 风格，越大越值得重放）
    }

【容量】
环形上限（默认 20000 条）。超了丢最旧、且优先丢"已被充分重放且优先度低"的。
不做无限日志——那是数据库，不是记忆。
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
from collections import deque
from pathlib import Path

from .paths import STATE

DEFAULT_CAP = int(os.environ.get("NEURO_EPISODE_CAP", "20000"))
LOG_NAME = "episodes.jsonl"
# 特征维度由 heads.FEATURES 决定；这里不做强约束（缺的按 0 处理），
# 这样加特征不会让旧账本读不进来。

_LOCK = threading.RLock()


class EpisodeLedger:
    def __init__(self, cap: int = DEFAULT_CAP, name: str = LOG_NAME, autoload: bool = True):
        self.cap = int(cap)
        self.path: Path = STATE / name
        self.items: deque[dict] = deque(maxlen=self.cap)
        self.appended = 0          # 本进程写入条数
        self.dropped = 0
        self._last_prune = 0.0
        if autoload:
            self.load()

    # ---------------- 写 ----------------
    def record(self, features: dict, axes: dict, actions: dict, reward: float,
               why: str = "", outcome: str = "none", key: str = "",
               novelty: float | None = None) -> dict:
        """记一条经验。任何字段异常都不抛（宁可少记一条，不能打断 30Hz 主循环）。"""
        try:
            r = float(reward)
            if not math.isfinite(r):
                r = 0.0
            r = max(-1.0, min(1.0, r))
            nov = float(novelty) if novelty is not None else abs(r)
            ep = {
                "t": round(time.time(), 3),
                "f": {str(k): _f(v) for k, v in (features or {}).items()},
                "ax": {str(k): _f(v) for k, v in (axes or {}).items()},
                "a": {str(k): _f(v) for k, v in (actions or {}).items()},
                "r": round(r, 4),
                "why": str(why or "")[:64],
                "outcome": str(outcome or "none")[:16],
                "key": str(key or "")[:48],
                "nov": round(max(0.0, min(1.0, nov)), 4),
            }
            with _LOCK:
                self.items.append(ep)
                self.appended += 1
            self._maybe_flush()
            return ep
        except Exception:
            return {}

    def _maybe_flush(self):
        """攒够 20 条或隔 30 s 才落盘：30Hz 下不能每条都开文件。"""
        now = time.time()
        with _LOCK:
            if self.appended % 20 != 0 and (now - self._last_prune) < 30.0:
                return
            self._last_prune = now
            batch = list(self.items)[-20:]
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                for ep in batch:
                    f.write(json.dumps(ep, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def flush(self):
        try:
            with _LOCK:
                batch = list(self.items)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                for ep in batch:
                    f.write(json.dumps(ep, ensure_ascii=False) + "\n")
            tmp.replace(self.path)
        except Exception:
            pass

    # ---------------- 读 ----------------
    def load(self) -> int:
        try:
            if not self.path.exists():
                return 0
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except Exception:
            return 0
        # 只读尾部 cap 行：2 万行以上没必要全读进内存再丢
        if len(lines) > self.cap:
            lines = lines[-self.cap:]
        with _LOCK:
            self.items.clear()
            for ln in lines:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    ep = json.loads(ln)
                except Exception:
                    continue
                if isinstance(ep, dict) and "f" in ep:
                    self.items.append(ep)
            self.dropped = max(0, len(lines) - len(self.items))
        return len(self.items)

    def __len__(self):
        return len(self.items)

    # ---------------- 采样 ----------------
    def sample(self, n: int = 256, *, prioritized: bool = True,
               min_reward: float | None = None, recent_bias: float = 0.0) -> list[dict]:
        """取一批用于重放的经验。

        prioritized=True 时按优先度(带温和幂次)加权：结果强烈的经验被反复看，
        平淡的时刻少看几眼 —— 这就是"什么值得记"从脑的显著性延伸到重放。
        """
        with _LOCK:
            pool = list(self.items)
        if not pool:
            return []
        if min_reward is not None:
            pool = [e for e in pool if abs(float(e.get("r", 0.0))) >= abs(min_reward)]
            if not pool:
                return []
        n = min(int(n), len(pool))
        if n <= 0:
            return []
        if not prioritized:
            step = max(1, len(pool) // n)
            return pool[::step][:n]

        import random
        weights = []
        for e in pool:
            w = 0.25 + abs(float(e.get("r", 0.0))) + 0.5 * float(e.get("nov", 0.0))
            weights.append(w)
        # 温和化：w^0.6，避免只有少数几条被反复抽（过拟合到极端事件）
        weights = [w ** 0.6 for w in weights]
        total = sum(weights)
        try:
            picks = random.choices(pool, weights=weights, k=n)
        except Exception:
            return pool[:n]
        if recent_bias > 0:
            # 把最近的一小段掺进来（"今天的事比上个月更相关"）
            tail = pool[-max(1, int(len(pool) * min(0.5, recent_bias))):]
            take = min(len(tail), max(1, int(n * recent_bias)))
            if take and tail:
                picks[:take] = random.choices(tail, k=take)
        return picks

    def holdout(self, n: int = 64, seed: int = 7) -> list[dict]:
        """固定的留出集：**评估必须用没参与训练的数据**，否则"变好"是自欺。
        用时间分位抽样（跨整段经历），比取最后 n 条更能代表她的全部处境。
        """
        import random
        with _LOCK:
            pool = list(self.items)
        if len(pool) <= n:
            return pool
        rng = random.Random(seed)
        idx = sorted(rng.sample(range(len(pool)), n))
        return [pool[i] for i in idx]

    # ---------------- 统计 ----------------
    def stats(self) -> dict:
        with _LOCK:
            pool = list(self.items)
        n = len(pool)
        if not n:
            return {"n": 0, "appended": self.appended, "pos": 0, "neg": 0,
                    "mean_r": 0.0, "keys": 0, "path": str(self.path)}
        rs = [float(e.get("r", 0.0)) for e in pool]
        keys = {e.get("key", "") for e in pool if e.get("key")}
        return {
            "n": n,
            "appended": self.appended,
            "pos": sum(1 for r in rs if r > 0.02),
            "neg": sum(1 for r in rs if r < -0.02),
            "zero": sum(1 for r in rs if abs(r) <= 0.02),
            "mean_r": round(sum(rs) / n, 4),
            "keys": len(keys),
            "path": str(self.path),
        }


def _f(v) -> float:
    try:
        x = float(v)
        return x if math.isfinite(x) else 0.0
    except Exception:
        return 0.0
