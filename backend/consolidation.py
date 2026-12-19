# -*- coding: utf-8 -*-
"""consolidation.py —— 离线巩固：习惯形成 + 明日意图（8 层架构 · 第 8 层，2026-11-21）

【用户要求】离线巩固：睡眠/空闲时压缩记忆、更新习惯、生成"明天想做的事"。
           让它有连续性。

【这个模块做什么】（在 session_end / 脑 trainer 巩固时机调用）
  ① 压缩记忆：复用 memory_system.forget / weekly_maintenance（已有，这里只编排）
  ② 更新习惯：
     · 从反思统计里提炼"什么时候主动被回应/被忽略" → 程序记忆一条
     · 从记忆片段的高频标签里提炼"用户常聊的话题" → 习惯一条
     · 未强化的旧习惯置信度缓慢衰减（memory_layers.decay_procedural）
  ③ 生成"明天想做的事"（tomorrow.json）：
     · 从习惯 + 未竟任务 + 高频话题里挑 1~3 件"明天可以提起的事"
     · 带来源与置信度，供下次 proactive_hint 用（有连续性，不是每轮从零开始）

【连续性】tomorrow.json 是她"睡前想好、明天记得"的意图。下次启动/空闲时
  peek_tomorrow() 能读出来 → 她会说"昨天你提到的那个…"，而不是失忆。

【安全】全部 try 包裹，任何异常当它不存在；不直接改 config；不删用户记忆原文。
"""
from __future__ import annotations

import datetime
import json
import threading
import time
from pathlib import Path

from memory_system import state_path

ROOT = Path(__file__).resolve().parent.parent
MEM_DIR = ROOT / "memory"
TOMORROW = Path(state_path("tomorrow.json", for_write=True))
CONSOLIDATE_LOG = Path(state_path("consolidation.jsonl", for_write=True))

_LOCK = threading.RLock()
_MIN_FRAGS_FOR_HABIT = 3


def _now() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _date() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d")


# ============ ① 压缩记忆 ============
def compress_memory() -> dict:
    """复用现有遗忘/周整理，返回压缩结果（不重复实现）。"""
    out = {"ok": False}
    try:
        import memory_system as ms
        kept, removed = ms.forget()
        wk = ms.maybe_weekly_maintenance()
        wk_removed = wk[1] if wk else 0
        out = {"ok": True, "kept": kept, "removed": removed + wk_removed}
    except Exception as e:
        out["error"] = str(e)
    return out


# ============ ② 更新习惯 ============
def _top_tags(n: int = 3) -> list[str]:
    try:
        import memory_system as ms
        from collections import Counter
        cnt = Counter()
        for f in ms.load_memories():
            for t in (f.get("tags") or []):
                s = str(t)
                # 只取主题标签；emotion: 是情绪不是话题，"中性"不该变成"常聊的话题"
                if s.startswith("theme:") and len(s) > len("theme:"):
                    cnt[s] += 1
        return [k for k, _ in cnt.most_common(n)]
    except Exception:
        return []


def form_habits() -> dict:
    """从反思统计 + 记忆高频标签里提炼习惯（程序记忆）。"""
    formed = []
    try:
        import memory_layers as ml
        import reflection as rf
        # (a) 打扰节律：从反思洞察里提炼时机习惯
        try:
            ins = json.loads(INSIGHTS.read_text(encoding="utf-8")) if INSIGHTS.exists() else {}
            for sg in ins.get("suggestions", []):
                if sg.get("target") == "mind.utility.quiet_hours_note" and sg.get("suggest"):
                    hrs = ",".join(str(h) for h in sg["suggest"])
                    rule = f"用户在这些时段更容易接受主动交流：{hrs}点"
                    if ml.add_procedural(rule, trigger="选择主动开口时机", action="优先这些时段",
                                         confidence=0.65, source="self"):
                        formed.append(rule)
        except Exception:
            pass
        # (b) 话题偏好：高频标签 → 习惯
        for tag in _top_tags(2):
            topic = tag.split(":", 1)[-1]
            if not topic or topic == "misc":
                continue
            rule = f"用户经常聊到：{topic}"
            if ml.add_procedural(rule, trigger=f"话题涉及{topic}", action="可自然提起",
                                 confidence=0.6, source="self"):
                formed.append(rule)
        # (c) 旧习惯衰减
        ml.decay_procedural(factor=0.99)
    except Exception:
        pass
    return {"formed": formed}


INSIGHTS = Path(state_path("reflection_insights.json", for_write=True))


# ============ ③ 明日意图 ============
def _unfinished_goals() -> list[str]:
    try:
        import cognition as cg
        s = cg.snapshot()
        out = []
        if s.get("task_goal"):
            out.append(s["task_goal"])
        if s.get("instruction_text"):
            out.append(s["instruction_text"])
        return out[:2]
    except Exception:
        return []


def generate_tomorrow() -> dict:
    """生成明天想做的事（1~3 件），落盘 tomorrow.json。"""
    items = []
    # 未竟任务（最高优先级）
    for g in _unfinished_goals():
        items.append({"text": f"接着做：{g}", "source": "unfinished", "confidence": 0.85})
    # 高频话题（可自然提起）
    for tag in _top_tags(2):
        topic = tag.split(":", 1)[-1]
        if topic and topic != "misc":
            items.append({"text": f"可以聊聊上次那个{topic}", "source": "topic",
                          "confidence": 0.6})
    # 习惯里最高的置信度条目
    try:
        import memory_layers as ml
        procs = sorted(ml.list_procedural(), key=lambda x: x.get("confidence", 0), reverse=True)
        for p in procs[:1]:
            items.append({"text": p.get("rule", ""), "source": "habit",
                          "confidence": p.get("confidence", 0.6)})
    except Exception:
        pass
    # 去重、限量
    seen, uniq = set(), []
    for it in items:
        if it["text"] and it["text"] not in seen:
            seen.add(it["text"])
            uniq.append(it)
    uniq = uniq[:3]

    payload = {
        "date": _date(), "created_at": _now(),
        "items": uniq,
        "note": "睡前想好的、明天可以自然提起的小事。不是待办清单，是想惦记的事。",
    }
    try:
        MEM_DIR.mkdir(parents=True, exist_ok=True)
        TOMORROW.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        ok = True
    except Exception:
        ok = False
    return {"ok": ok, "items": uniq, "date": payload["date"]}


def peek_tomorrow() -> list[dict]:
    """供 proactive_hint 读：返回今天的明日意图（隔天自动忽略旧的）。"""
    try:
        d = json.loads(TOMORROW.read_text(encoding="utf-8"))
        if d.get("date") != _date():
            return []   # 昨天的意图不过期注入，但文件保留供追溯
        return [dict(x) for x in d.get("items", [])]
    except Exception:
        return []


def tomorrow_hint() -> str:
    """给 LLM 的一小段提示（她自己口吻），没有则空。"""
    items = peek_tomorrow()
    if not items:
        return ""
    top = max(items, key=lambda x: x.get("confidence", 0))
    txt = top.get("text", "")
    return f"[Subtle thought to carry] {txt}" if txt else ""


def claim_tomorrow(min_gap_s: float = 6 * 3600.0) -> str:
    """【2026-11-30 接上钩子】取一条"昨天想好的事"，并记账。

    以前 tomorrow.json 生成完就没人读 —— 跨天连续性等于没有。现在由主对话
    在合适的时候来"取一次"：
      · 同一条在 min_gap_s 内只取一次（不会每轮都把昨天的事念一遍）；
      · 日期不是今天 → 空（昨天的意图只作追溯，不硬塞）；
      · 取走后写回 mentioned_at，重启也不会忘。
    返回可直接拼进 system 的一小段；没有则空串。
    """
    with _LOCK:
        try:
            d = json.loads(TOMORROW.read_text(encoding="utf-8"))
        except Exception:
            return ""
        if d.get("date") != _date():
            return ""
        now = time.time()
        # 冷却下限 60s：哪怕调用方传 0，也不允许同一轮里把同一条反复取出来
        # （否则一句"昨天那个"会在连续几轮里刷屏）。
        _gap = max(60.0, float(min_gap_s or 0.0))
        best = None
        for it in (d.get("items") or []):
            try:
                last = float(it.get("mentioned_at") or 0.0)
            except Exception:
                last = 0.0
            if now - last < _gap:
                continue
            if best is None or float(it.get("confidence") or 0) > float(best.get("confidence") or 0):
                best = it
        if not best:
            return ""
        best["mentioned_at"] = now
        best["mentions"] = int(best.get("mentions") or 0) + 1
        try:
            TOMORROW.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
        txt = str(best.get("text") or "").strip()
        if not txt:
            return ""
        return ("[A thought you were carrying from yesterday]\n"
                f"- {txt}\n"
                "(You may bring it up if it fits what he is doing right now. "
                "If it does not fit, just keep it to yourself.)")


# ============ 编排入口 ============
def consolidate_all() -> dict:
    """完整离线巩固一轮：压缩 + 习惯 + 明日意图 + 记账。"""
    with _LOCK:
        result = {
            "at": _now(),
            "compress": compress_memory(),
            "habits": form_habits(),
            "tomorrow": generate_tomorrow(),
        }
        result["ok"] = bool(result["compress"].get("ok") and result["tomorrow"].get("ok"))
        try:
            MEM_DIR.mkdir(parents=True, exist_ok=True)
            with open(CONSOLIDATE_LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps(result, ensure_ascii=False) + "\n")
        except Exception:
            pass
        return result


def status() -> dict:
    try:
        d = json.loads(TOMORROW.read_text(encoding="utf-8"))
        return {"tomorrow_date": d.get("date"), "tomorrow_count": len(d.get("items", [])),
                "hint": tomorrow_hint()}
    except Exception:
        return {"tomorrow_date": None, "tomorrow_count": 0, "hint": ""}
