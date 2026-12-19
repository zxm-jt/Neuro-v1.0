# -*- coding: utf-8 -*-
"""initiative.py -- 脑冲动的消费端：把"她想说了/她想动了"兑现成真。

【与 flybridge/initiative.py 的分工】
· flybridge/initiative.py（脑侧）：冲动从脑状态里【涌现】——漏积分+神经
  噪声，穿阈发事件。时机不规则、随内在状态浓淡起伏，没有任何计时器。
· 本模块（执行侧）：拉取脑事件 → 兑现成一次说话 / 一次操作。只做三件事：
  ① 幂等去重（channel+id） ② 选操作（act 菜单） ③ 过安全闸后执行。
  安全闸（不打断说话、不抢任务、每小时预算…）只做【否决】，绝不做【触发】。

【为什么这叫"涌现"而不是"算法调度"】
旧版：_idle_worker 每 5s 查"距上次交互 > 20s?" → 到点就让她说话。
时机是计时器定的。新版：时机由脑内两个冲动通道的连续动力学产生
（du/dt = (F(脑状态)-u)/tau + sigma*dW），穿阈时刻不规则、不可脚本化、
被奖励过的"主动"以后更容易发生（learned acts 参与驱力合成）。
算法在这里【只能熄火，不能点火】。

【brain_unavailable 回退】
脑没起/旧版本快照没有 initiative 段 → drain() 返回 None（不是 []），
调用方据此走旧的计时器路径。回退是可用性兜底，不是常态。
"""
from __future__ import annotations

import random
import threading
import time

_LOCK = threading.Lock()
# 幂等游标：{(channel): 已消费的最大事件 id}
_SEEN: dict[str, int] = {}
# 说话回调：async fn(line, meta) —— 由 neuro_server 注册（推送 TTS/Live2D）
_SPEAK_HOOK = None
# 【2026-12-12 白鼠标自主】桌面指令回调：async fn(cmd:dict) —— 由 neuro_server
# 注册，把 mouse_move 等 desktop_cmd 经 WS 推给前端执行（复用 vision_speak 通道）。
_DESKTOP_HOOK = None
# act 操作的最近执行时间（操作自身也需要最小间隔，防止连环操作骚扰）
_LAST_OP: dict[str, float] = {}


def register_speak_hook(fn):
    """注册说话兑现器（async: fn(line:str, meta:dict) -> None）。"""
    global _SPEAK_HOOK
    _SPEAK_HOOK = fn


def register_desktop_hook(fn):
    """注册桌面指令兑现器（async: fn(cmd:dict) -> None）。"""
    global _DESKTOP_HOOK
    _DESKTOP_HOOK = fn


def _drv():
    try:
        import drive_client as _dc
        return _dc.latest_drive_state()
    except Exception:
        return None


def drain_new_events() -> list | None:
    """拉取尚未消费的脑冲动事件。

    返回:
      None  —— 脑不可用/旧版本（无 initiative 段）→ 调用方走计时器回退
      list  —— 新事件（可能为空）：[{"id","channel","urge","at"}, ...]
    """
    drv = _drv()
    if drv is None or not drv.available:
        return None
    init = drv.initiative
    if not init:
        return None                      # 旧脑/无此段 → 回退
    events = init.get("events") or []
    out = []
    with _LOCK:
        for ev in events:
            ch = str(ev.get("channel") or "")
            try:
                eid = int(ev.get("id") or 0)
            except Exception:
                continue
            if ch not in ("speak", "act"):
                continue
            if eid > _seen_max(ch):
                out.append(ev)
                _SEEN[ch] = max(_SEEN.get(ch, 0), eid)
    return out


def _seen_max(ch: str) -> int:
    return int(_SEEN.get(ch, 0) or 0)


def impulse_state() -> dict:
    """诊断用：此刻两个冲动通道的 urge 值/事件游标。"""
    drv = _drv()
    init = (drv.initiative if drv else {}) or {}
    with _LOCK:
        seen = dict(_SEEN)
    return {"available": bool(init), "seen": seen,
            "speak": init.get("speak"), "act": init.get("act")}


# ---------------- act 操作菜单 ----------------
# 权重随脑状态微调（arousal 高→更想练/动，novelty 高→更想看），
# 但菜单本身固定 —— 操作范围是工程决定，"何时/是否"是脑决定。
OPS = ("look", "practice", "stretch", "mouse")


def pick_op(axes: dict | None = None) -> str:
    """按脑状态加权挑一个操作。噪声在这里也是天然的（random）。"""
    axes = axes or {}
    aro = max(0.0, min(1.0, float(axes.get("arousal", 0.0) or 0.0)))
    w = {"look": 0.34 + 0.20 * aro,
         "practice": 0.30 + 0.28 * aro,
         "stretch": 0.22,
         # 【2026-12-12】唤醒越高越想动鼠标（"她自己挪过去看"）
         "mouse": 0.18 + 0.30 * aro}
    # 最小间隔：同一操作 90s 内不重复（允许轮换）
    now = time.time()
    for op in OPS:
        if now - _LAST_OP.get(op, 0.0) < 90.0:
            w[op] *= 0.15
    keys = list(w)
    vals = [max(1e-6, w[k]) for k in keys]
    return random.choices(keys, weights=vals, k=1)[0]


def note_op(op: str):
    with _LOCK:
        _LAST_OP[op] = time.time()


def run_op(op: str, ctx: dict | None = None) -> dict:
    """执行一个操作（同步、异常安全）。返回 {ok, op, detail}。

    look     —— 让视觉链路立刻看一帧（她"抬眼看了看屏幕"）
    practice —— 自己开始一小段训练面板练习（点击模式，最多 3 轮后自停）
    stretch  —— 模型伸展动画（前端表现层，走 speak hook 的 meta 通道）
    """
    ctx = ctx or {}
    now = time.time()
    if now - _LAST_OP.get(op, 0.0) < 5.0:
        return {"ok": False, "op": op, "detail": "op_refractory"}
    note_op(op)
    try:
        if op == "look":
            mgr = ctx.get("vision_manager")
            if mgr is None:
                try:
                    import vision_manager as _vm
                    mgr = _vm.get_manager() if hasattr(_vm, "get_manager") else None
                except Exception:
                    mgr = None
            if mgr is not None and hasattr(mgr, "force_look"):
                res = mgr.force_look()
                return {"ok": True, "op": op, "detail": f"look:{res}"}
            # 没有 force_look 就以"看"的本体感知收尾（至少有内在事件）
            try:
                import drive_client as _dc
                _dc.get_drive_client().stimulate("vision", 0.35)
            except Exception:
                pass
            return {"ok": True, "op": op, "detail": "look:soft"}

        if op == "practice":
            try:
                import train_panel as _tp
                panel = _tp.get_panel()
                st = panel.status()
                if st.get("active"):
                    return {"ok": False, "op": op, "detail": "already_training"}
                # 【关键保护】面板 UI 不在线 = 决策没人执行 = 每轮超时挨罚。
                # 脑"想练"可以等：UI 开着（STUDY 浮层/独立窗）才真的开练。
                if hasattr(panel, "ui_alive") and not panel.ui_alive():
                    return {"ok": False, "op": op, "detail": "ui_offline"}
                panel.start("click")
                return {"ok": True, "op": op, "detail": "practice_started"}
            except Exception as e:
                return {"ok": False, "op": op, "detail": f"practice_err:{e}"}

        if op == "stretch":
            hook = _SPEAK_HOOK
            if hook is not None:
                try:
                    import asyncio
                    coro = hook("", {"source": "initiative", "op": "stretch",
                                     "expression": "happy"})
                    try:
                        loop = asyncio.get_running_loop()
                        loop.create_task(coro)
                    except RuntimeError:
                        asyncio.run(coro)
                except Exception:
                    pass
            return {"ok": True, "op": op, "detail": "stretch"}

        if op == "mouse":
            # 【2026-12-12 白鼠标自主】不经用户命令，靠脑的 act 冲动自己挪一次鼠标。
            # 落点：屏幕中心附近的小随机偏移（安全、不点任何东西，只是"她挪过去看"）。
            # 真正是否执行由前端 shouldYield 决定：用户 2s 内有输入就自动让位，
            # 所以她只会在用户离开时动。这里只发 mouse_move，绝不发 click。
            hook = _DESKTOP_HOOK
            if hook is None:
                return {"ok": False, "op": op, "detail": "no_desktop_hook"}
            try:
                import asyncio
                # 屏幕逻辑像素：从 config 读，读不到用 1920x1080 保守值
                sw, sh = 1920, 1080
                try:
                    import json as _j
                    from pathlib import Path as _P
                    cfg = _j.loads((_P(__file__).resolve().parent.parent
                                    / "config.json").read_text(encoding="utf-8"))
                    scr = cfg.get("screen") or cfg.get("display") or {}
                    sw = int(scr.get("width", sw)); sh = int(scr.get("height", sh))
                except Exception:
                    pass
                cx = int(sw * 0.5 + random.uniform(-0.12, 0.12) * sw)
                cy = int(sh * 0.5 + random.uniform(-0.10, 0.10) * sh)
                cmd = {"op": "mouse_move", "args": {"x": cx, "y": cy},
                       "id": f"initiative-mouse-{int(time.time()*1000)}",
                       "source": "initiative", "ts": time.time()}
                coro = hook(cmd)
                try:
                    loop = asyncio.get_running_loop()
                    loop.create_task(coro)
                except RuntimeError:
                    asyncio.run(coro)
                return {"ok": True, "op": op, "detail": f"mouse_move:{cx},{cy}"}
            except Exception as e:
                return {"ok": False, "op": op, "detail": f"mouse_err:{e}"}
    except Exception as e:
        return {"ok": False, "op": op, "detail": f"err:{e}"}
    return {"ok": False, "op": op, "detail": "unknown_op"}


def veto_only_check() -> tuple[bool, str]:
    """兑现说话前的【否决】检查 —— 只挡不推。

    复用 cognition.can_speak_proactive 的硬闸（人声/任务/在飞/预算），
    但 min_gap 用很小的值：冲动本身就是"她想说话"的时刻，
    再叠 20s 节拍等于算法又把时机抢回去。仅留 3s 物理下限防连发。
    """
    try:
        import cognition as _cg
        return _cg.can_speak_proactive(source="initiative", min_gap_s=3.0,
                                       allow_during_task=False,
                                       ignore_hourly=False)
    except Exception as e:
        return False, f"cognition_error:{e}"


async def deliver_speech(line: str, meta: dict | None = None) -> bool:
    """兑现一句主动说话。生成由调用方负责（含内容），这里只管闸+推送。"""
    if not line:
        return False
    ok, why = veto_only_check()
    if not ok:
        return False
    hook = _SPEAK_HOOK
    if hook is None:
        return False
    try:
        await hook(line, {"source": "initiative", **(meta or {})})
        return True
    except Exception:
        return False
