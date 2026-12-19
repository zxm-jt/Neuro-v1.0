# -*- coding: utf-8 -*-
"""reflection.py —— 主动行为的反思日志（8 层架构 · 第 6 层"主动循环"的反思，2026-11-21）

【用户要求】主动循环：空闲时观察→形成小目标→评估是否打扰→执行→记录→反思。
           关键是有目标但不烦人。

【这个模块做什么】
  ① 记录：每次主动决策（utility_decide）→ 一条决策记录：
     {t, kind, chosen, 各候选分数, 那一刻驱力, 被拒原因, token}
  ② 回填：用户随后的反应（回应 / 忽略 / 关闭 / 打断）→ 给那条决策打上 outcome
     · 回应（她说完 60s 内用户开口） → +reward，记"这个时机对"
     · 忽略（120s 无反应）           → -reward，记"这个时机烦人"
     · 打断/关闭                     → 强 -reward
  ③ 反思：每累积 N 条带 outcome 的记录 → 生成策略微调（改打扰预算/静默偏好），
     以"建议"形式落盘，不直接改 config（安全第一，人可审）。

【为什么独立、轻量、可回落】
  · 纯追加 JSONL，不阻塞主链路；任何异常 try 掉当它不存在；
  · 不 import arbiter（避免循环），由 arbiter 单向调用本模块；
  · 反思产出写 memory/reflection_insights.json，供下次 config 调整人工参考。

【验收指标对接】
  · 主动发起频率  → decision 记录的时间戳
  · 打扰率        → outcome=ignored/dismissed 的比例（reflect() 里算）
  · 主动相关性    → outcome=responded 的比例
"""
from __future__ import annotations

import datetime
import json
import os
import re
import threading
from pathlib import Path

from memory_system import state_path

ROOT = Path(__file__).resolve().parent.parent
MEM_DIR = ROOT / "memory"
LOG = Path(state_path("reflection.jsonl", for_write=True))
INSIGHTS = Path(state_path("reflection_insights.json", for_write=True))

_LOCK = threading.RLock()
_MIN_OUTCOMES_FOR_REFLECT = 12       # 至少这么多条带结果的记录才反思一次
# 【2026-11-22 修复】忽略窗口从 120s 缩到 60s：与 _RESPOND_WINDOW_S 对齐，
# 语义更一致——60s 内回应算 responded，超过 60s 就该算 ignored。否则"被忽略"
# 这个负信号要等 2 分钟才判，真实使用里几乎永远判不出来 → 训练集全是正样本，
# "什么时候不该开口"这一面永远学不到。
_IGNORE_WINDOW_S = 60.0              # 多久没反应算"忽略"
_RESPOND_WINDOW_S = 60.0             # 说完多久内用户开口算"回应"

_pending: list[dict] = []             # 已开口、等结果的决策（内存，进程内）

# 【2026-11-22 修复】后台守护线程每 10s 自动跑一次 tick()，把超时未回应的
# 决策及时判为 ignored。旧实现 tick() 只挂在 arbiter.on_user_spoke 上——只有
# 用户再次开口才会补算，且此时往往已先被 on_user_reaction 标成 responded，
# "ignored" 这个负反馈几乎永远轮不到 → 负样本长期为 0。
_TICK_THREAD_STARTED = False


def _start_tick_thread():
    global _TICK_THREAD_STARTED
    if _TICK_THREAD_STARTED:
        return
    _TICK_THREAD_STARTED = True

    def _loop():
        import time
        while True:
            time.sleep(10.0)
            try:
                tick()
            except Exception:
                pass

    try:
        t = threading.Thread(target=_loop, name="reflection-tick", daemon=True)
        t.start()
    except Exception:
        _TICK_THREAD_STARTED = False

# 结果回调：arbiter 注册一个函数，当某条决策被回填 outcome 时收到通知。
# 用它把"她说完了但被忽略"这条负信号喂回果蝇脑（记成经验），而不让
# reflection 反向 import arbiter（避免循环依赖）。
_outcome_hook = None


def set_outcome_hook(fn):
    """fn(outcome: str, text: str) -> None。arbiter 在启动时注册。"""
    global _outcome_hook
    _outcome_hook = fn


def _ensure_dir():
    try:
        MEM_DIR.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass


def log_decision(kind: str, chosen: str, scores: dict | None = None,
                 drives: dict | None = None, reason: str = "",
                 token: str = "", text: str = "") -> bool:
    """记录一次主动决策（speak/ack/silent 都可记，便于算"沉默率"）。"""
    try:
        import uuid
        rec = {
            "id": uuid.uuid4().hex[:12],
            "t": round(datetime.datetime.now().timestamp(), 3),
            "kind": str(kind), "chosen": str(chosen),
            "scores": {k: round(float(v), 4) for k, v in (scores or {}).items()},
            "drives": {k: round(float(v), 3) for k, v in (drives or {}).items()},
            "reason": str(reason)[:200],
            "outcome": None,           # 待回填
        }
        _ensure_dir()
        with _LOCK:
            with open(LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            # 只有真开口的才进待回填队列
            if chosen == "speak" and token:
                _pending.append({"id": rec["id"], "t": rec["t"], "token": token,
                                 "kind": kind, "text": str(text)[:120]})
                if len(_pending) > 50:
                    del _pending[:-50]
                # 有开口决策就确保超时检测线程在跑（幂等）
                _start_tick_thread()
        return True
    except Exception:
        return False


def on_user_reaction(*, kind: str = "responded", text: str = ""):
    """用户反应回填：把最近一条待回填决策标为 responded / ignored / dismissed。

    由 arbiter 的事件入口调用：
      · on_user_spoke（用户开口）→ responded
      · on_interrupt（打断）     → dismissed
      · idle 超时                → ignored（由 tick() 自动检测）
    """
    try:
        with _LOCK:
            if not _pending:
                return False
            item = _pending[-1]
            item["outcome"] = kind
            _append_outcome(item.get("id", ""), kind, text)
            _pending.clear()           # 一次反应只归因给最近一次主动开口
        if _outcome_hook is not None:
            try:
                _outcome_hook(kind, text)
            except Exception:
                pass
        return True
    except Exception:
        return False


def tick():
    """空闲时调用：把超时未回应的待回填决策标为 ignored。

    【2026-11-22】首次调用时顺带拉起后台守护线程，之后每 10s 自动跑一次，
    不再依赖调用方记得周期调用它。
    """
    _start_tick_thread()
    import time
    now = time.time()
    fired = []
    with _LOCK:
        keep = []
        for item in _pending:
            if now - item["t"] > _IGNORE_WINDOW_S:
                _append_outcome(item.get("id", ""), "ignored", "")
                fired.append(item)
            else:
                keep.append(item)
        _pending[:] = keep
    if fired and _outcome_hook is not None:
        try:
            _outcome_hook("ignored", "")
        except Exception:
            pass


def _append_outcome(decision_id: str, outcome: str, text: str = ""):
    """在 JSONL 里按 id 找到该决策，回填 outcome（重写文件，量小可接受）。"""
    try:
        if not LOG.exists():
            return
        lines = LOG.read_text(encoding="utf-8").splitlines()
        changed = False
        out = []
        for ln in lines:
            try:
                rec = json.loads(ln)
            except Exception:
                out.append(ln)
                continue
            if (not rec.get("outcome")) and rec.get("id") == decision_id:
                rec["outcome"] = outcome
                if text:
                    # 【2026-12-13】把全角括号包裹的"舞台指示"（（你刚睡醒做了个
                    # 奇怪的梦）这类场景提示词残留）剥掉再入库。历史教训：
                    # 旧版 scenes 提示词被 LLM 抄进回复 → 原样存成 reaction →
                    # 被当成她自己的"经历"反复注入 → 每次启动都宣称做了梦，
                    # 还自我强化出"黑暗房间/门/恐惧"的固定梦脚本。
                    _t = str(text)
                    _m = re.match(r"^\s*（[^（）]*）\s*", _t)
                    if _m:
                        _t = _t[_m.end():]
                    if _t:
                        rec["reaction"] = _t[:120]
                changed = True
                out.append(json.dumps(rec, ensure_ascii=False))
            else:
                out.append(ln)
        if changed:
            LOG.write_text("\n".join(out) + "\n", encoding="utf-8")
    except Exception:
        pass


def _load_records() -> list[dict]:
    try:
        if not LOG.exists():
            return []
        out = []
        for ln in LOG.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(ln))
            except Exception:
                pass
        return out
    except Exception:
        return []


def stats() -> dict:
    """验收指标快照：主动频率、打扰率、相关性。"""
    recs = _load_records()
    spoken = [r for r in recs if r.get("chosen") == "speak"]
    with_out = [r for r in recs if r.get("outcome")]
    n = len(with_out) or 1
    responded = sum(1 for r in with_out if r.get("outcome") == "responded")
    ignored = sum(1 for r in with_out if r.get("outcome") == "ignored")
    dismissed = sum(1 for r in with_out if r.get("outcome") == "dismissed")
    # 近 1 小时主动次数
    import time
    cutoff = time.time() - 3600
    last_hour = sum(1 for r in spoken if float(r.get("t", 0)) >= cutoff)
    return {
        "total_decisions": len(recs),
        "proactive_spoken": len(spoken),
        "proactive_last_hour": last_hour,
        "intrusion_rate": round((ignored + dismissed) / n, 3),
        "relevance_rate": round(responded / n, 3),
        "outcomes": {"responded": responded, "ignored": ignored, "dismissed": dismissed},
    }


def reflect() -> dict:
    """反思：产出策略微调建议（不直接改 config，供人审）。"""
    recs = _load_records()
    with_out = [r for r in recs if r.get("outcome")]
    if len(with_out) < _MIN_OUTCOMES_FOR_REFLECT:
        return {"ok": False, "reason": "not_enough_outcomes",
                "have": len(with_out), "need": _MIN_OUTCOMES_FOR_REFLECT}

    s = stats()
    suggestions = []
    # 打扰率高 → 建议抬高阈值 / 收紧预算
    if s["intrusion_rate"] > 0.4:
        suggestions.append({"target": "mind.utility.threshold",
                            "suggest": 0.32,
                            "why": f"打扰率 {s['intrusion_rate']:.0%} 偏高，抬高主动门槛"})
        suggestions.append({"target": "mind.utility.hourly_proactive_cap",
                            "suggest": 6, "why": "打扰率高，收紧每小时预算"})
    # 相关性高但主动少 → 建议放宽阈值
    elif s["relevance_rate"] > 0.7 and s["proactive_last_hour"] < 2:
        suggestions.append({"target": "mind.utility.threshold",
                            "suggest": 0.24,
                            "why": f"回应率 {s['relevance_rate']:.0%} 高但主动少，可略放宽"})
    # 什么时候的时机最好（按小时统计回应率）→ 静默时段建议
    by_hour: dict[int, list[int]] = {}
    for r in with_out:
        try:
            hh = datetime.datetime.fromtimestamp(float(r["t"])).hour
            by_hour.setdefault(hh, []).append(1 if r["outcome"] == "responded" else 0)
        except Exception:
            pass
    good_hours = [hh for hh, vals in by_hour.items()
                  if len(vals) >= 3 and sum(vals) / len(vals) >= 0.7]
    if good_hours:
        suggestions.append({"target": "mind.utility.quiet_hours_note",
                            "suggest": sorted(good_hours),
                            "why": "这些时段回应率高，可考虑作为优先主动窗口"})

    insight = {
        "at": _now_str(), "stats": s,
        "suggestions": suggestions,
        "note": "建议仅供参考，不自动生效；改 config 后重启应用。",
    }
    try:
        _ensure_dir()
        INSIGHTS.write_text(json.dumps(insight, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass
    return {"ok": True, "insight": insight}


def _now_str():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def diag_line() -> str:
    s = stats()
    return (f"[reflection] spoken={s['proactive_spoken']}/h={s['proactive_last_hour']} "
            f"intrusion={s['intrusion_rate']:.2f} relevance={s['relevance_rate']:.2f}")
