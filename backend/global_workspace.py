# -*- coding: utf-8 -*-
"""global_workspace.py — 连接组驱动的预测全局工作台（C-PGW）最小实现。

纯标准库，无副作用：任何调用方失败都不应影响主服务（调用需 try/except）。

概念：
  observe(source, text)  → 产生候选内容（带预测误差 ε）
  update_brain(arousal, valence, novelty, speak) → 脑给全局增益
  ignite()               → 容量为 1 的竞争：S·gain > θ 才点燃
  prompt_block()         → 生成注入主对话 system 的 [Workspace] 文本
  compress()             → 情节 → 要点（用被调方提供的摘要器）
"""
from __future__ import annotations

import json
import math
import os
import time
import zlib
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

DIM = 96
# 权重（可在 config.workspace 覆盖）
W = {"eps": 0.50, "arousal": 0.25, "novelty": 0.15, "recall": 0.10}
THETA = 0.30
REFRACTORY_S = 6.0
MAX_CANDIDATES = 24


def _embed(text: str, dim: int = DIM) -> List[float]:
    """确定性哈希词袋嵌入（不依赖模型，耗时微秒级）。"""
    v = [0.0] * dim
    for tok in (text or "").lower().replace("\n", " ").split():
        h = zlib.crc32(tok.encode("utf-8", "ignore"))
        v[h % dim] += 1.0 if (h >> 16) % 2 == 0 else -1.0
        v[(h >> 8) % dim] += 0.5
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def _cos(a: List[float], b: List[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


class Predictor:
    """在线预测器：EMA 预测下一个观测的嵌入；ε = 1 - cos。"""

    def __init__(self, alpha: float = 0.25):
        self.alpha = alpha
        self.pred: Optional[List[float]] = None
        self.n = 0

    def surprise(self, vec: List[float]) -> float:
        if self.pred is None:
            return 0.5          # 无历史：中等惊奇
        return max(0.0, min(1.0, 1.0 - _cos(vec, self.pred)))

    def update(self, vec: List[float]) -> None:
        if self.pred is None:
            self.pred = list(vec)
        else:
            a = self.alpha
            self.pred = [a * v + (1 - a) * p for p, v in zip(self.pred, vec)]
        self.n += 1


class GlobalWorkspace:
    def __init__(self, state_path: Optional[str] = None, weights: Optional[Dict[str, float]] = None,
                 theta: float = THETA):
        self.pred = Predictor()
        self.w = dict(W)
        if weights:
            self.w.update(weights)
        self.theta = theta
        self.state_path = Path(state_path) if state_path else None
        self.trace_path = (self.state_path.parent / "workspace_trace.jsonl") if self.state_path else None
        self.brain: Dict[str, float] = {"arousal": 0.3, "valence": 0.0, "novelty": 0.0, "speak": 0.0}
        self.candidates: List[Dict[str, Any]] = []
        self.broadcast: Optional[Dict[str, Any]] = None
        self.last_ignite_at = 0.0
        self.last_spoken_at = 0.0
        self.last_spoken_by = ''
        self.permit_until = 0.0        # 脑发出的发言许可（speak 上穿阈值 → 2s、一次性）
        self._prev_speak = 0.0
        self.gists: List[str] = []      # 压缩后的要点（长期保留）
        self.consolidated_at = 0.0
        self.history: List[Dict[str, Any]] = []   # 点燃过的事件（情节）

    # ---------- 脑 ----------
    def update_brain(self, **axes: float) -> None:
        for k in ("arousal", "valence", "novelty", "speak"):
            if k in axes and axes[k] is not None:
                try:
                    self.brain[k] = float(axes[k])
                except Exception:
                    pass
        # 【2026-12-19 修】发言许可：原来要求 speak "上穿"阈值，但 update_brain 只在聊天时
        # 调用（长时间没说话就永远没有上穿）→ 聊天主动性消失。现在：
        #   speak ≥ 阈值时（持续高位也算）若当前没有有效许可、距上次发放 ≥15s → 发一张 2s 许可。
        #   另把 update_brain 接到 drive_client 200ms 轮询（不再只在聊天时更新）。
        try:
            now = time.time()
            cur = float(self.brain.get("speak", 0.0) or 0.0)
            if cur >= SPEAK_PERMIT_THRESH and now >= getattr(self, "permit_until", 0.0):
                self.permit_until = now + SPEAK_PERMIT_TTL_S
                self._last_permit_grant = now
            self._prev_speak = cur
        except Exception:
            pass

    def gain(self) -> float:
        """脑增益：唤醒度越高，全局增益越大（0.5 ~ 1.5）。"""
        return 0.5 + max(0.0, min(1.0, self.brain.get("arousal", 0.3)))

    def source_weight(self, source: str) -> float:
        """逐来源脑调制：不同脑状态下不同来源的相对显著性不同（不只是全局增益）。"""
        a = self.brain.get("arousal", 0.3)
        v = self.brain.get("valence", 0.0)
        if source == "vision":
            return max(0.3, 1.0 + 3.0 * (a - 0.3))
        if source == "tool_result":
            return max(0.3, 1.0 - 1.2 * v)
        if source == "speech":
            return max(0.3, 1.0 + 1.0 * v)
        return 1.0


    # ---------- 感知 ----------
    def observe(self, source: str, text: str, recall_conf: float = 0.0,
                now: Optional[float] = None) -> Dict[str, Any]:
        now = time.time() if now is None else now
        vec = _embed(text)
        eps = self.pred.surprise(vec)
        self.pred.update(vec)
        sal = (self.w["eps"] * eps + self.w["arousal"] * self.brain.get("arousal", 0.3)
               + self.w["novelty"] * self.brain.get("novelty", 0.0) + self.w["recall"] * recall_conf)
        c = {"source": source, "text": (text or "")[:600], "ts": now, "eps": round(eps, 3),
             "salience": round(sal, 3), "vec": vec}
        self.candidates.append(c)
        if len(self.candidates) > MAX_CANDIDATES:
            self.candidates = self.candidates[-MAX_CANDIDATES:]
        return c

    # ---------- 竞争 / 广播 ----------
    def _trace(self, rows: List[Dict[str, Any]]) -> None:
        """追加式决策日志（JSONL）：每个候选一行，包括未点燃/被拒的。"""
        if not self.trace_path:
            return
        try:
            self.trace_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                if self.trace_path.exists() and self.trace_path.stat().st_size > 8 * 1024 * 1024:
                    self.trace_path.replace(str(self.trace_path) + ".1")
            except Exception:
                pass
            with open(self.trace_path, "a", encoding="utf-8") as f:
                for r in rows:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _decision_rows(self, now: float, reason: str, best=None, best_score: float = 0.0):
        g = self.gain()
        rows = []
        for c in self.candidates:
            sc = c["salience"] * g * (1.0 + 0.3 * c["eps"]) * self.source_weight(c.get("source"))
            rows.append({
                "t": round(now, 3), "source": c.get("source"), "text": (c.get("text") or "")[:160],
                "eps": c.get("eps"), "salience": c.get("salience"),
                "arousal": self.brain.get("arousal"), "valence": self.brain.get("valence"), "novelty": self.brain.get("novelty"),
                "speak": self.brain.get("speak"), "score": round(sc, 4), "theta": self.theta,
                "refractory": bool(now - self.last_ignite_at < REFRACTORY_S),
                "ignited": bool(best is not None and c is best),
                "reason": ("ignited" if (best is not None and c is best) else reason),
            })
        return rows

    def ignite(self, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """容量为 1 的竞争。返回被广播的内容（或在不应期/未过阈时 None）。"""
        now = time.time() if now is None else now
        if not self.candidates:
            return None
        if now - self.last_ignite_at < REFRACTORY_S and self.brain.get("speak", 0) < 0.9:
            self._trace(self._decision_rows(now, "refractory"))
            return None
        g = self.gain()
        best = max(self.candidates, key=lambda c: c["salience"] * (1.0 + 0.3 * c["eps"]) * self.source_weight(c.get("source")))
        score = best["salience"] * g * (1.0 + 0.3 * best["eps"]) * self.source_weight(best.get("source"))
        if score < self.theta:
            self._trace(self._decision_rows(now, "below_threshold"))
            return None
        self._trace(self._decision_rows(now, "lost_competition", best=best, best_score=score))
        self.broadcast = best
        self.last_ignite_at = now
        self.history.append({"ts": now, "source": best["source"], "text": best["text"],
                             "eps": best["eps"], "score": round(score, 3)})
        if len(self.history) > 400:
            self.history = self.history[-300:]
        self.candidates.remove(best)
        return best

    # ---------- 提示投影 ----------
    def prompt_block(self) -> str:
        b = self.broadcast
        parts = ["[Workspace] 全局焦点（脑增益 %.2f，唤醒 %.2f，效价 %+.2f）：" %
                 (self.gain(), self.brain.get("arousal", 0), self.brain.get("valence", 0))]
        if b:
            src = {"vision": "看到了", "speech": "听到", "tool_result": "刚做完",
                   "interoception": "内在", "memory_recall": "想起了"}.get(b["source"], b["source"])
            parts.append("  %s：%s（惊奇 %.2f）" % (src, b["text"][:300], b["eps"]))
        else:
            parts.append("  （此刻没有点燃任何内容）")
        # 最近 3 条情节，给上下文连续性
        recent = self.history[-3:-1] if b else self.history[-3:]
        if getattr(self, "gists", None):
            parts.append("  记得：")
            for g in self.gists[-3:]:
                parts.append("   - " + str(g)[:160])
        if recent:
            parts.append("  刚才：")
            for h in recent:
                parts.append("   - [%s] %s" % (h["source"], h["text"][:120]))
        return "\n".join(parts)

    # ---------- P3 记忆压缩 ----------
    def consolidate(self, summarize=None, min_events: int = 5, max_gists: int = 12) -> List[str]:
        """把还没压过的点燃事件（情节）压成要点，存入 gists。返回新生成的要点。"""
        try:
            new = [h for h in self.history if h.get("ts", 0) > self.consolidated_at]
            if len(new) < min_events:
                return []
            gists = compress_episodes(new[-40:], summarize=summarize)
            for g in gists:
                g = (g or "").strip()
                if g and g not in self.gists:
                    self.gists.append(g)
            self.gists = self.gists[-max_gists:]
            self.consolidated_at = max(h.get("ts", 0) for h in new)
            return gists
        except Exception:
            return []

    # ---------- 持久化 ----------
    def save(self) -> None:
        if not self.state_path:
            return
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            d = {"brain": self.brain, "broadcast": {k: v for k, v in (self.broadcast or {}).items() if k != "vec"},
                 "history": [{k: v for k, v in h.items()} for h in self.history[-120:]],
                 "last_ignite_at": self.last_ignite_at,
                 "last_spoken_at": self.last_spoken_at, "last_spoken_by": self.last_spoken_by,
                 "gists": self.gists[-20:], "consolidated_at": self.consolidated_at}
            tmp = str(self.state_path) + ".tmp"
            Path(tmp).write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.state_path)
        except Exception:
            pass

    def load(self) -> None:
        if not self.state_path or not self.state_path.exists():
            return
        try:
            d = json.loads(self.state_path.read_text(encoding="utf-8"))
            self.brain.update(d.get("brain") or {})
            self.history = d.get("history") or []
            self.broadcast = d.get("broadcast")
            self.last_ignite_at = float(d.get("last_ignite_at") or 0)
            self.last_spoken_at = float(d.get("last_spoken_at") or 0)
            self.last_spoken_by = str(d.get("last_spoken_by") or "")
            self.gists = list(d.get("gists") or [])
            self.consolidated_at = float(d.get("consolidated_at") or 0)
        except Exception:
            pass


# ---------- 记忆压缩（情节 → 要点） ----------
def compress_episodes(episodes: List[Dict[str, Any]], summarize: Optional[Callable[[str], str]] = None,
                      max_out: int = 3) -> List[str]:
    """把多条情节压成最多 max_out 条要点。

    summarize 为空时用确定性抽取式（取显著性最高的几条原文）。
    """
    if not episodes:
        return []
    if summarize:
        try:
            text = "\n".join(e.get("text", "") for e in episodes)[-4000:]
            out = summarize(text)
            if out:
                return [str(out).strip()[:200]]
        except Exception:
            pass
    ranked = sorted(episodes, key=lambda e: e.get("salience", e.get("score", 0)), reverse=True)
    return [(e.get("text") or "").strip()[:160] for e in ranked[:max_out] if (e.get("text") or "").strip()]


if __name__ == "__main__":   # 快速自检
    gw = GlobalWorkspace()
    gw.update_brain(arousal=0.6, valence=0.2, novelty=0.3)
    gw.observe("speech", "cmd: hello there, are you awake?")
    gw.observe("vision", "screen changed: a new terminal window opened with an error")
    b = gw.ignite()
    print("ignite:", b and (b["source"], b["text"][:40], b["eps"]))
    print(gw.prompt_block())


# ---------- 进程内单例 + 安全便捷函数 ----------
_WS = None


def get_ws() -> "GlobalWorkspace":
    global _WS
    if _WS is None:
        _WS = GlobalWorkspace(state_path=str(
            Path(__file__).resolve().parent.parent / "flybridge" / "state" / "workspace.json"))
        _WS.load()
    return _WS


def observe(source: str, text: str, **kw) -> Optional[Dict[str, Any]]:
    try:
        return get_ws().observe(source, text or "", **kw)
    except Exception:
        return None


def update_brain(arousal=None, valence=None, novelty=None, speak=None) -> None:
    try:
        kw = {}
        for k, v in (("arousal", arousal), ("valence", valence), ("novelty", novelty), ("speak", speak)):
            if v is not None:
                kw[k] = v
        get_ws().update_brain(**kw)
    except Exception:
        pass


def block() -> str:
    """每次组装 prompt 时调用：尝试点燃一次，返回 [Workspace] 文本。"""
    try:
        ws = get_ws()
        ws.ignite()
        # gists 只留在全局工作台（workspace.json + [Workspace] 提示块）里；
        # 【2026-12-19 修】旧版还把每条 gist 写进长期记忆库（tags=workspace_gist,
        # importance=7）。gist 只是原始台词的抽取式截断，结果 48 条容量被
        # 原始碎句占满，真正由 session_end 总结出的印象一写入就被 forget()
        # 按分数淘汰 → 表现就是"退出不保存记忆"。长期记忆只走 session_end。
        ws.consolidate()
        ws.save()
        _txt = ws.prompt_block()
        try:
            import audio_presence as _ap
            _txt += "\n  [Sound] " + _ap.summary()
        except Exception:
            pass
        return _txt
    except Exception:
        return ""


SPEECH_COOLDOWN_S = 10.0
SPEAK_PERMIT_THRESH = 0.70
SPEAK_PERMIT_TTL_S = 2.0


def note_spoken(source: str, text: str = "", ws=None) -> None:
    """任何来源真的开口了：记时间，开启全局冷却（任意来源 10s 内不得再说）。"""
    try:
        ws = ws or get_ws()
        ws.last_spoken_at = time.time()
        ws.last_spoken_by = source
        ws.save()
    except Exception:
        pass


def allow_spontaneous(source: str, text: str, ws=None) -> bool:
    """自发开口（视觉好奇/空闲/冲动）的统一闸门。

    ① 任意来源开口后 SPEECH_COOLDOWN_S 秒内，全部拒绝（统一冷却，避免几路同时说）
    ② 候选进入工作台竞争，必须点燃且胜出者就是这一句
    ③ 通过则记 note_spoken
    """
    try:
        ws = ws or get_ws()
        now = time.time()
        if now - ws.last_spoken_at < SPEECH_COOLDOWN_S:
            return False
        if now >= getattr(ws, "permit_until", 0.0):
            return False          # 没有脑的发言许可 → 禁止自发开口
        ws.permit_until = 0.0     # 一次许可只够说一次
        c = ws.observe(source, text or "")
        b = ws.ignite(now=now)
        if not b or b.get("text") != c.get("text"):
            return False
        note_spoken(source, text, ws=ws)
        return True
    except Exception:
        return False
