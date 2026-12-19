# -*- coding: utf-8 -*-
"""social_feedback.py —— 把"用户对她主动开口的反应"变成学习信号（2026-11-30）

【为什么需要】
adaptation.py 里的在线学习早就写好了，但 observe() 全库没人调用 ——
权重增量恒为 0，等于"她从你的反应里调整自己"这件事根本没发生。
这个模块就是那根线：她说了一句（主动搭话/视觉好奇），然后——

  · 你在 45 秒内接话了        → responded（这次时机对了，可以更主动）
  · 你打断她 / 说"别说了"     → dismissed（强负信号，收敛）
  · 你半天没理她              → ignored（时机不对，变保守）

判断需要"以后才知道"的信息，所以这里做的是**延迟结算**：
开口时先落一条 pending，等你下一次说话、或时间超过阈值，再回头判定。
pending 落盘，进程重启也不会丢。

【边界】
· 只处理"她主动开口"的那一类；正常回答你的话不计分（那不是打扰）。
· 一次只有一条 pending，新的开口会先把旧的结算掉。
· 纯 JSON 状态 + 纯函数式结算，异常一律当没发生。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from memory_system import state_path

ROOT = Path(__file__).resolve().parent.parent
STATE = Path(state_path("social_feedback.json", for_write=True))
CONFIG = ROOT / "config.json"

_DEFAULTS = {
    "respond_window_s": 45.0,   # 多久之内接话算"回应了她"
    "dismiss_window_s": 20.0,   # 多久之内的"别说了"算明确嫌弃
    "ignore_after_s": 180.0,    # 超过这么久没动静 → 判 ignored
}
_HISTORY_MAX = 200

# 明确让她闭嘴的说法（只在她刚开口的短窗口内生效，避免把日常对话误判）
_DISMISS = (
    "stop", "stop it", "quiet", "shut up", "be quiet", "not now", "later",
    "别说了", "闭嘴", "安静", "不要说话", "先别说", "待会再说", "等会儿再说",
)


def _cfg() -> dict:
    out = dict(_DEFAULTS)
    try:
        c = json.loads(CONFIG.read_text(encoding="utf-8"))
        f = ((c.get("mind") or {}).get("feedback") or {})
        for k in out:
            if isinstance(f.get(k), (int, float)):
                out[k] = float(f[k])
    except Exception:
        pass
    return out


def _load() -> dict:
    try:
        if STATE.exists():
            d = json.loads(STATE.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                d.setdefault("pending", None)
                d.setdefault("history", [])
                return d
    except Exception:
        pass
    return {"pending": None, "history": []}


def _save(d: dict):
    try:
        h = d.get("history") or []
        if len(h) > _HISTORY_MAX:
            d["history"] = h[-_HISTORY_MAX:]
        STATE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(STATE)
    except Exception:
        pass


def _record(d: dict, outcome: str, entry: dict, now: float):
    """记一条结算 + 喂给 adaptation（真正让权重漂起来的地方）。"""
    try:
        d["history"].append({
            "outcome": outcome,
            "kind": entry.get("kind") or "",
            "text": str(entry.get("text") or "")[:120],
            "dt_s": round(max(0.0, now - float(entry.get("at") or now)), 1),
            "at": now,
        })
    except Exception:
        pass
    try:
        import adaptation
        adaptation.observe(outcome, context=str(entry.get("text") or "")[:80])
    except Exception:
        pass


def note_spoken(kind: str, text: str, now: float | None = None) -> dict:
    """她主动开口了。返回 {ok, settled}（settled 是顺手结算掉的旧 pending）。"""
    now = time.time() if now is None else float(now)
    d = _load()
    settled = _settle_locked(d, now)
    d["pending"] = {"kind": str(kind or ""), "text": str(text or "")[:200], "at": now}
    _save(d)
    return {"ok": True, "settled": settled}


def _settle_locked(d: dict, now: float, outcome: str | None = None) -> str:
    p = d.get("pending")
    if not p:
        return ""
    dt = now - float(p.get("at") or now)
    if outcome is None:
        if dt < _cfg()["ignore_after_s"]:
            return ""          # 还没到能判"没理她"的时候，先挂着
        outcome = "ignored"
    d["pending"] = None
    _record(d, outcome, p, now)
    return outcome


def settle(now: float | None = None) -> str:
    """按时间结算（没等到反应 → ignored）。返回结算结果或空串。"""
    now = time.time() if now is None else float(now)
    d = _load()
    r = _settle_locked(d, now)
    if r:
        _save(d)
    return r


def _is_dismiss(text: str) -> bool:
    t = str(text or "").strip().lower()
    if not t:
        return False
    for k in _DISMISS:
        if k in t:
            return True
    return False


def note_user_text(text: str, now: float | None = None) -> str:
    """你说话了 → 结算她上一次主动开口的效果。返回 responded/dismissed/ignored/空。"""
    now = time.time() if now is None else float(now)
    d = _load()
    p = d.get("pending")
    if not p:
        return ""
    dt = now - float(p.get("at") or now)
    cfg = _cfg()
    if dt <= cfg["dismiss_window_s"] and _is_dismiss(text):
        out = "dismissed"
    elif dt <= cfg["respond_window_s"]:
        out = "responded"
    else:
        out = "ignored"
    d["pending"] = None
    _record(d, out, p, now)
    _save(d)
    return out


def note_interrupt(now: float | None = None) -> str:
    """她说着话被打断 —— 对"主动开口"来说是最强的负信号。"""
    now = time.time() if now is None else float(now)
    d = _load()
    p = d.get("pending")
    if not p:
        return ""
    d["pending"] = None
    _record(d, "dismissed", p, now)
    _save(d)
    return "dismissed"


def stats() -> dict:
    d = _load()
    h = d.get("history") or []
    cnt = {}
    for it in h[-100:]:
        o = str(it.get("outcome") or "")
        cnt[o] = cnt.get(o, 0) + 1
    return {"pending": d.get("pending"), "recent": cnt, "total": len(h),
            "last": h[-1] if h else None}
