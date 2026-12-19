# -*- coding: utf-8 -*-
"""arbiter.py —— 唯一裁决者（2026-11-20）

【为什么还要多这一层】
cognition.py 已经把"散落的状态"收成一份工作记忆，但它统一的是**记账**：
视觉/空闲问 can_speak_proactive，主对话**不问**；而且判定与发声之间隔着一次
1~3s 的 LLM 调用，中间不复查（TOCTOU）—— 你在这 1~3 秒开口，她照样插进来。

arbiter 把三件事合成一件：
  1. 所有话语来源（reply / vision / idle）都走同一个 decide()；
  2. 决策的输入包含**脑**（drive_client：speak 驱动 + 情绪轴 + 回忆强度），
     脑是信息收集层 + 部分决策层；
  3. 预留 → 提交：decide() 发一个 token，生成完 commit(token) 再复查一次，
     不通过就作废（或降级成"只动状态、不出声"）。

【用户拍板的方向】"她可以完全不说话，哪怕你叫她"。
所以 reply 也可能被判 silence；为了避免"看起来像坏了"，被判沉默时返回
action="ack"（前端让状态胶囊/呼吸环动一下），并且**不允许连续两次对她的直呼沉默**。
"""

from __future__ import annotations

import json
import math
import threading
import time
import uuid
from pathlib import Path

from memory_system import state_path

import cognition as _cg
import drive_client as _dc
import persona as _persona

LOCK = threading.RLock()

# 【2026-11-30】"她听见但没回"以前只活在内存里：进程一退就忘，
# 而且从没人清过 —— 旧句子会永远挂在下一轮 prompt 里。落盘之后：
#   · 重启后仍记得"你昨天说了一句她当时没接的话"（跨天连续性）；
#   · 她一旦开口（任何一轮真的说话）就把这些标记为已答，不再阴魂不散。
UNHEARD_FILE = Path(state_path("unheard.jsonl", for_write=True))
UNHEARD_MAX_AGE_S = 36 * 3600.0     # 超过一天半的旧话不再注入（记进记忆库即可）
UNHEARD_FILE_MAX = 200              # 文件行数上限，防无限增长

# ---- 阈值（滞回：进入需要更高，维持更低）----
TH = {
    # kind: (speak_at, ack_under)  —— 脑不新鲜时走 fallback 分支
    "reply":  (0.36, 0.22),   # 陈述句也要回应：静息驱动约 0.45，门槛(0.36+人格0.084=0.444)刚好让它过
    "vision": (0.68, 0.50),
    "idle":   (0.72, 0.55),
}
PROACTIVE_TH = 0.55          # 主动链路在脑不可用时的保守门槛（用 cognition 旧闸为主）
TOKEN_TTL_S = 12.0           # 从决定到真的发声，最多允许 12 秒
COLD_STREAK_LIMIT = 1        # 连续对直呼沉默最多 1 次，第 2 次强制 ack+回答

_LAST = {
    "reply_silent_streak": 0,
    "last_kind": "",
    "last_decision_ts": 0.0,
    "last_reason": "",
    "spoke_at": 0.0,          # 她最后一次真的开口（学习信号要用它算"说话有没有落地"）
    "spoke_proactive": False, # 【2026-12-18】那一次开口是不是她自己发起的（决定奖励是否可归因）
}
_TOKENS: dict[str, dict] = {}
_HOOK_REGISTERED = False


_ADDRESS_RE = None


def is_command(text: str) -> bool:
    """是不是一条"要做的事"（打开/写/改/运行…）。

    【为什么命令必须绕过说话闸】用户拍板"她可以完全不说话"，但**命令必须执行**：
    说话是表态，干活是功能。旧版把两者混在一个 speak 闸里 → 你让她开相机，
    她可能只做了个表情（ack），然后 30 秒没有任何动作。
    """
    t = (text or "").strip()
    if len(t) < 3:
        return False
    try:
        if _cg._NOT_INSTRUCTION_RE.search(t):
            return False
        if _cg._MENTION_NOT_COMMAND.search(t):
            return False
        return bool(_cg._VERB_AT_START.search(t) or _cg._IMPERATIVE_PREFIX.search(t))
    except Exception:
        return False


_PRAISE_RE = None
_INSULT_RE = None


def on_user_text(text: str):
    """把"你这句话的分量"送进脑 —— 这是脑的输入，不是表情规则。

    【为什么需要它】脑不懂语言，不知道"你好可爱"意味着一次正向社会接触；
    没有这个输入，她的效价永远不动，夸她也只会得到一张平脸。
    这里只做**粗分类**（正/负），表情仍然由 affect × 人格决定，
    所以不存在"夸 → 必定 blush"这种硬映射。
    """
    global _PRAISE_RE, _INSULT_RE
    t = (text or "")
    if not t:
        return
    if _PRAISE_RE is None:
        import re
        _PRAISE_RE = re.compile(
            r"(可爱|cute|好看|漂亮|喜欢你|爱你|love you|adorable|lovely|"
            r"太棒|真好|好厉害|amazing|so sweet|best)", re.I)
        _INSULT_RE = re.compile(r"(讨厌|笨蛋|stupid|idiot|闭嘴|shut up|hate you|烦死)", re.I)
    try:
        drv = _dc.get_drive_client()
        if _PRAISE_RE.search(t):
            drv.stimulate("praise", 0.75)
        elif _INSULT_RE.search(t):
            drv.stimulate("interrupt", 0.5)
    except Exception:
        pass


def addressing(text: str) -> bool:
    """这句话是不是在（可能）叫她 —— 直呼名字 / 打招呼 / 问句。
    只是"加权"，不是"必答"：用户拍板"可以完全不说话，哪怕你叫她"。"""
    global _ADDRESS_RE
    t = (text or "").strip().lower()
    if not t:
        return False
    if "neuro" in t or "尼奥" in t:
        return True
    if t.endswith(("?", "？")):
        return True
    if _ADDRESS_RE is None:
        import re
        # 打招呼（"hi" 不能匹配到 this/hint 这种子串，所以要词边界）
        _ADDRESS_RE = re.compile(
            r"(?:\bhi\b|\bhey\b|\bhello\b|\bhiya\b|你好|您好|在吗|在不在|嗨|喂)", re.I)
    return bool(_ADDRESS_RE.search(t))


def _decide_reply(*, addressing: bool, text: str, urgency: float) -> tuple[str, float, str]:
    """reply 的专属逻辑：脑驱动 + 是否直呼 + 连续沉默保护。"""
    drv = _dc.latest_drive_state()
    if drv.fresh:
        speak_at, ack_under = TH["reply"]
        # 人格抬高开口门槛：内向/腼腆的人更可能只在脸上动一下，而不是说话。
        speak_at += _persona.speak_offset()
        # 直呼她 / 明确问句：把有效驱动抬高（社会接触本身就是刺激）
        eff = drv.speak + (0.30 if addressing else 0.0) + max(0.0, min(0.3, urgency))
        if _LAST["reply_silent_streak"] >= COLD_STREAK_LIMIT and addressing:
            # 连续沉默保护：你连着叫她，她必须给一句 —— 不装死。
            return "speak", eff, f"连续沉默保护→开口（streak={_LAST['reply_silent_streak']}）"
        if eff >= speak_at:
            return "speak", eff, f"brain_speak={eff:.2f}>={speak_at}"
        if eff >= ack_under:
            return "ack", eff, f"ack（{eff:.2f} 低于 {speak_at}）"
        return "silent", eff, f"brain_speak={eff:.2f}<{ack_under}"
    # 脑不可用：宁可不理人也不装死。直呼必答（旧行为），否则按 cognition 冷却。
    return "speak", 0.0, "brain_unavailable: 回落到旧行为"


_UNHEARD: list = []        # [{"text","at"}] 她听见但没回的话（进下一轮 prompt，避免"像失忆"）
UNHEARD_MAX = 6
_UNHEARD_LOADED = False


def _unheard_load_locked():
    """把落盘的"没说出口的话"读回内存（只做一次，之后靠增量写）。"""
    global _UNHEARD_LOADED
    if _UNHEARD_LOADED:
        return
    _UNHEARD_LOADED = True
    try:
        if not UNHEARD_FILE.exists():
            return
        rows = []
        now = time.time()
        for line in UNHEARD_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except Exception:
                continue
            if not d.get("text") or d.get("answered"):
                continue
            at = float(d.get("at") or 0.0)
            if now - at > UNHEARD_MAX_AGE_S:
                continue
            rows.append({"text": str(d["text"])[:200], "at": at})
        _UNHEARD[:] = rows[-UNHEARD_MAX:]
    except Exception:
        pass


def load_unheard() -> int:
    """启动时调用：把昨天那些"听见却没回"的话装回来。返回条数。"""
    with LOCK:
        _unheard_load_locked()
        return len(_UNHEARD)


def remember_unheard(text: str):
    """记下"她听见、但这次没回"的一句话（同时落盘，重启不丢）。"""
    t = (text or "").strip()
    if not t:
        return
    with LOCK:
        _unheard_load_locked()
        now = time.time()
        _UNHEARD.append({"text": t[:200], "at": now})
        while len(_UNHEARD) > UNHEARD_MAX:
            _UNHEARD.pop(0)
        try:
            UNHEARD_FILE.parent.mkdir(parents=True, exist_ok=True)
            with open(UNHEARD_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps({"text": t[:200], "at": now,
                                    "answered": 0}, ensure_ascii=False) + "\n")
        except Exception:
            pass


def heard_block() -> str:
    """给 LLM 的上下文：这些是她说不出声但确实听见的话。"""
    with LOCK:
        _unheard_load_locked()
        items = [x.get("text", "") for x in _UNHEARD]
    if not items:
        return ""
    lines = "\n".join(f"- {t}" for t in items)
    return ("[Heard, not answered] you heard these but stayed quiet:\n" + lines +
            "\n(The newest message is the one to respond to now.)")


def peek_unheard() -> list:
    with LOCK:
        _unheard_load_locked()
        return [dict(x) for x in _UNHEARD]


def clear_unheard():
    """她开口了 → 这些"听见没回"的话就算翻篇（落盘标记为已答，不再注入）。"""
    with LOCK:
        _unheard_load_locked()
        had = len(_UNHEARD)
        _UNHEARD.clear()
        if not had:
            return 0
        try:
            if not UNHEARD_FILE.exists():
                return had
            now = time.time()
            out = []
            for line in UNHEARD_FILE.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                if not d.get("answered"):
                    d["answered"] = now
                out.append(d)
            out = out[-UNHEARD_FILE_MAX:]
            tmp = UNHEARD_FILE.with_suffix(".jsonl.tmp")
            tmp.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in out) + "\n",
                           encoding="utf-8")
            tmp.replace(UNHEARD_FILE)
        except Exception:
            pass
        return had


def peek(kind: str, *, text: str = "", addressing: bool = False,
         command: bool = False) -> dict:
    """和 decide() 同样的判断，但**只读**：不发 token、不记账。

    用途：主对话现在把"要不要说"交给 LLM 自己决定，脑只提供一个倾向
    （写进 prompt 的 want_to_speak + 日志），所以这里只需要看，不需要裁。
    """
    kind = (kind or "").lower()
    if kind == "reply" and command:
        return _verdict("speak", "command", _dc.latest_drive_state().speak)
    drv = _dc.latest_drive_state()
    if kind == "reply":
        action, drive, reason = _decide_reply(addressing=addressing, text=text, urgency=0.0)
    elif drv.fresh:
        speak_at, _ = TH.get(kind, TH["idle"])
        drive = drv.speak
        action = "speak" if drive >= speak_at else "silent"
        reason = f"brain_speak={drive:.2f}"
    else:
        action, drive, reason = "speak", 0.0, "brain_unavailable"
    return _verdict(action, reason, drive)


def note_spoke():
    """她真的开口了（用于学习信号的时间基准）。"""
    with LOCK:
        _LAST["spoke_at"] = time.time()


def _vision_gate_override(kind: str, level: float):
    """视觉好奇的"等级豁免"：够显著时穿过 task_active / 小时预算。

    decide() 和 commit() 必须用同一份豁免 —— 否则会出现"决定时说可以，
    生成完复查又被同一道闸拦掉"，表现为她明明想开口却永远开不了。
    """
    if kind != "vision":
        return False, False
    try:
        import curiosity as _cur
        _c = _cur.cfg()
        return (float(level or 0.0) >= float(_c.get("allow_during_task_level", 0.8)),
                bool(_c.get("bypass_hourly", True)))
    except Exception:
        return False, False


def decide(kind: str, *, text: str = "", addressing: bool = False,
           urgency: float = 0.0, source: str = "", command: bool = False,
           level: float = 0.0) -> dict:
    """唯一入口。返回 {action, reason, token, drive}。

    action: "speak" | "ack" | "silent"
      speak  → 调用方可以生成并说出
      ack    → 不出声，但前端让状态动一下（她被叫到了，选择不接话）
      silent → 什么都不做（连 ack 都不给）

    command=True：这是一条要执行的事（打开/写/改…）→ 一律 speak，
    因为"不说话"是她的自由，"不干活"不是。工具调用必须跑起来。
    """
    kind = (kind or "").lower()
    if kind not in ("reply", "vision", "idle"):
        raise ValueError(f"unknown kind: {kind}")

    now = time.time()
    udetail = {}   # 效用决策明细（主动链路填，供反思日志用）
    # ① 先过 cognition 的既有闸（任务/ASR/在飞 TTS/外部占用/预算/指令保护窗）
    if kind in ("vision", "idle"):
        # 【2026-11-30 触发等级】视觉好奇不再按次数限频，改为"分数过线即放行"。
        # 等级足够高时允许穿过 task_active（她正在给你干活，而你在做大改动 ——
        # 这正是用户希望她抬头的时候）；预算闸也只对 vision 放开。
        _allow_task, _ignore_hourly = _vision_gate_override(kind, level)
        _gap = None
        if kind == "vision":
            try:
                import curiosity as _cur
                _gap = float(_cur.cfg().get("min_interval_s", 2.5))
            except Exception:
                _gap = None
        try:
            ok, why = _cg.can_speak_proactive(source=kind,
                                             min_gap_s=_gap,
                                             allow_during_task=_allow_task,
                                             ignore_hourly=_ignore_hourly)
        except Exception as e:
            ok, why = False, f"cognition_error:{e}"
        if not ok:
            return _verdict("silent", why, 0.0)

    if kind == "reply" and command:
        # 命令通道：跳过说话门槛，直接把活交给 LLM/工具
        drv = _dc.latest_drive_state()
        _record("reply", "speak", "command", now)
        tok = uuid.uuid4().hex
        with LOCK:
            _TOKENS[tok] = {"kind": kind, "action": "speak", "at": now,
                            "expires": now + TOKEN_TTL_S, "reason": "command"}
        return _verdict("speak", "command", drv.speak, tok)

    # ② 决策
    drv = _dc.latest_drive_state()
    if kind == "reply":
        # 被动响应：保持脑开关 + 连续沉默保护（用户明确"叫她可以不说话"）。
        # 效用主要管主动链路，这里只把效用分记进 reason 供观测，不改行为。
        action, drive, reason = _decide_reply(addressing=addressing, text=text, urgency=urgency)
    else:
        # 【效用选择】主动链路（vision/idle）：7 项打分代替"脑 speak 单门槛"。
        # 先过效用阈值（含驱力/新异/社交/打扰/风险/延迟），再用脑做否决：
        #   · 她正在说话 → 永远不抢自己的话；
        #   · 脑 withdraw 明显偏高（趋避）→ 低层否决，体现果蝇脑的"退缩"信号。
        # 脑没起时效用里的 risk 项会自动抬高（uncertainty_floor），自然保守；
        # 若效用模块整体异常，utility_decide 内部已回落到脑开关。
        uact, uscore, ureason, udetail = utility_decide(
            kind, addressing=addressing, text=text, urgency=urgency, level=level)
        action, drive, reason = uact, uscore, ureason
        if action in ("speak", "ack") and drv.fresh:
            if drv.speaking:
                return _verdict("silent", ureason + "+brain:speaking", drive)
            if drv.withdraw > 0.72:
                return _verdict("silent", ureason + f"+brain:withdraw={drv.withdraw:.2f}", drive)
        # 【自主意图否决】强"想休息/想躲开"意图 → 即便效用过阈值也不主动开口。
        # 这是意图真正接管行为的最硬体现；reply（被叫）不走这里。消融开关可关。
        if action == "speak" and not _abl("intent"):
            try:
                import intent as _it
                _veto, _vwhy = _it.veto_proactive()
                if _veto:
                    udetail["intent_veto"] = _vwhy
                    return _verdict("silent", reason + "+" + _vwhy, drive)
            except Exception:
                pass

    tok = None
    if action in ("speak", "ack"):
        tok = uuid.uuid4().hex
        with LOCK:
            _TOKENS[tok] = {"kind": kind, "action": action, "at": now,
                            "expires": now + TOKEN_TTL_S, "reason": reason,
                            "level": float(level or 0.0)}
    _record(kind, action, reason, now)
    # 主动链路：反思记录 + 身体闭环回灌（都惰性 import + try，异常绝不影响裁决）
    if kind in ("vision", "idle"):
        try:
            import reflection as _rf
            _rf.log_decision(kind, action, scores={"chosen_utility": drive},
                             drives=(udetail.get("drives", {}) or {}),
                             reason=reason, token=tok or "", text=text)
        except Exception:
            pass
        # 【阶段5 身体闭环】真的要开口时，把"我要说话"这个动作回灌成本体感知，
        # 影响内部状态（社交需求被满足）→ 下次效用决策因此变化，形成闭环。
        if action == "speak":
            try:
                import body_loop as _bl
                _bl.act("speak", intensity=0.5, detail=text[:40])
            except Exception:
                pass
            # 【自主意图闭环】说了话 → 满足社交/探索意图（强度下降），
            # 制造"惦记→做了→放下"的主观连续性，下次决策因此改变。
            try:
                import intent as _it
                _it.satisfy("speak", amount=0.4)
            except Exception:
                pass
    return _verdict(action, reason, drive, tok)


def _verdict(action: str, reason: str, drive: float, token: str | None = None) -> dict:
    return {"action": action, "reason": reason, "token": token,
            "drive": round(float(drive), 3)}


def commit(token: str) -> tuple[bool, str]:
    """真正发声前的最后一道复查（消灭 TOCTOU）。

    返回 (允许?, 原因)。允许时会顺手把"她开口了"记进 cognition。
    """
    if not token:
        return True, "no_token"          # 兼容旧调用：没有 token 就当无条件
    now = time.time()
    with LOCK:
        info = _TOKENS.pop(token, None)
    if not info:
        return False, "token_unknown_or_used"
    if now > info["expires"]:
        return False, f"token_expired({now - info['at']:.1f}s)"
    # 复查：在这段生成时间里，用户是不是开始说话了 / 她在播 / 任务开始了
    try:
        snap = _cg.snapshot()
    except Exception:
        snap = {}
    if snap.get("asr_busy"):
        return False, "user_started_speaking"
    if snap.get("tts_playing") and info["kind"] != "reply":
        return False, "tts_started"
    drv = _dc.latest_drive_state()
    if info["kind"] != "reply" and drv.fresh and drv.speaking:
        return False, "brain:now_speaking"
    if info["kind"] in ("vision", "idle"):
        # 与 decide() 用同一份等级豁免与间隔，否则"决定时放行、复查时拦掉"。
        _at, _ih = _vision_gate_override(info["kind"], float(info.get("level") or 0.0))
        _gap2 = None
        if info["kind"] == "vision":
            try:
                import curiosity as _cur2
                _gap2 = float(_cur2.cfg().get("min_interval_s", 2.5))
            except Exception:
                _gap2 = None
        ok, why = _cg.can_speak_proactive(source=info["kind"], min_gap_s=_gap2,
                                          allow_during_task=_at, ignore_hourly=_ih)
        if not ok:
            return False, f"gate_now:{why}"
    try:
        _pro = info["kind"] in ("vision", "idle")
        _cg.neuro_spoke("", proactive=_pro)
        with LOCK:
            _LAST["spoke_at"] = now
            _LAST["spoke_proactive"] = bool(_pro)
    except Exception:
        pass
    return True, "ok"


def abort(token: str):
    if not token:
        return
    with LOCK:
        _TOKENS.pop(token, None)


def _record(kind: str, action: str, reason: str, now: float):
    with LOCK:
        _LAST["last_kind"] = kind
        _LAST["last_decision_ts"] = now
        _LAST["last_reason"] = reason
        if kind == "reply":
            if action == "speak":
                _LAST["reply_silent_streak"] = 0
            else:
                # 沉默和"只给反应"都算"没接话"，连续两次就该强制开口
                _LAST["reply_silent_streak"] += 1


# ==========================================================
# 给"她说话/被夸/被打断"用的事件入口（把事变成脑的感官）
# ==========================================================
def on_user_spoke(text: str = "", *, addressing: bool = False, amp: float = 0.55):
    """用户开口/发文字：触觉刺激 + 学习信号。

    【学习信号】"她刚说完话，你紧接着开口"≈ 她说到了点上（reward 正）；
    "她沉默，你主动找她"≈ 她该开口却没说（轻微正，鼓励下次）。
    这不需要理解语义，是交互统计 —— 也是唯一不会把 prompt 当训练标签的做法。
    """
    try:
        drv = _dc.get_drive_client()
        drv.stimulate("touch", amp + (0.15 if addressing else 0.0))
        with LOCK:
            _spoke = float(_LAST.get("spoke_at") or 0.0)
            _pro = bool(_LAST.get("spoke_proactive"))
            _LAST["spoke_proactive"] = False      # 一次开口只结算一次
        gap = time.time() - _spoke if _spoke > 0 else -1
        _expr = _current_expression()
        # 【2026-12-18 奖励归因修复】旧版只要"她说完 45s 内用户开口"就给恒定 +0.25，
        # 无论话是不是她主动起的头 —— 227/259 条经验同一数值、99.1% 正类，
        # 学习层没有对比可言（skill 永远 ≤0）。
        # 现在：只给【她自己发起】的搭话发奖励，且按回应快慢给连续值
        # （越快回 = 越接得住 → 0.15~0.40）；被动应答（用户先开口她接话）不是
        # 她的决策结果 → 不给标签。这样正负样本由真实结果决定。
        if 0 <= gap <= 45 and _pro:
            _r = round(0.15 + 0.25 * (1.0 - min(1.0, gap / 45.0)), 4)
            drv.reward(_r, why="proactive_reply", expr=_expr)
        elif 45 < gap <= 180 and addressing and _pro:
            drv.reward(0.10, why="user_sought_her", expr=_expr)
    except Exception:
        pass
    # 驱力：一次真实社会接触 → 社交需求被满足（独立于脑，互不拖累）
    try:
        _cg.drive_event("social_contact", 1.0 if addressing else 0.5)
    except Exception:
        pass
    # 反思：用户开口 = 最近一次主动搭话得到了回应（回填 outcome）
    try:
        import reflection as _rf
        _register_reflection_hook()
        _rf.tick()  # 先把超时的标成 ignored
        _rf.on_user_reaction(kind="responded", text=text)
    except Exception:
        pass


def on_interrupt():
    try:
        drv = _dc.get_drive_client()
        drv.stimulate("interrupt", 0.8)
        # 被打断 = 时机不对（不是内容错）→ 负信号，让 speak 驱动慢慢学会压低
        drv.reward(-0.5, why="interrupted", expr=_current_expression())
    except Exception:
        pass
    # 驱力：被打断 → 秩序感/社交挫折累积（低层趋避的动机侧投影）
    try:
        _cg.drive_event("interrupt", 1.0)
    except Exception:
        pass
    # 反思：打断 = 最近一次主动搭话时机不对（强负反馈）
    try:
        import reflection as _rf
        _rf.on_user_reaction(kind="dismissed")
    except Exception:
        pass


def on_speech(text: str, salience: float = 0.6):
    """你说的/她回的话 → 同一个脑（参与编码与记忆钥匙，不抢注意力）。"""
    try:
        _dc.get_drive_client().speech(text, salience)
    except Exception:
        pass


def _on_outcome(outcome: str, text: str = ""):
    """reflection 回填结果时调用：把"她说完了但被忽略"这个负信号喂回脑，
    记成一条经验（她下次会慢慢学会"这种时刻别开口/换种方式"）。
    responded/dismissed 已经在 on_user_spoke/on_interrupt 里喂过了，这里只补
    "ignored"这个空档，避免重复奖励。"""
    if outcome != "ignored":
        return
    try:
        _dc.get_drive_client().reward(-0.2, why="she_spoke_but_ignored",
                                      expr=_current_expression())
    except Exception:
        pass


def _register_reflection_hook():
    """把"被忽略"负信号接到 reflection 的结果回调上（幂等）。

    【2026-11-22 修复】旧实现只在 on_user_spoke（用户开口）里调用本函数，
    导致"她主动搭话 → 用户一直不开口（被忽略）"这条负反馈链在 hook 注册前
    是断的——tick 判了 ignored，但 _outcome_hook 还是 None，负 reward 永远
    喂不回脑，负样本长期为 0。现在改为模块 import 时即注册（见文件末尾），
    on_user_spoke 里的调用保留作为幂等兜底。
    """
    global _HOOK_REGISTERED
    if _HOOK_REGISTERED:
        return
    try:
        import reflection as _rf
        _rf.set_outcome_hook(_on_outcome)
        _HOOK_REGISTERED = True
    except Exception:
        pass


def on_percept(text: str, salience: float = 0.6):
    """视觉观察 → 脑的注意力（不是"看图"，是"注意到屏幕变了"）。"""
    try:
        _dc.get_drive_client().percept(text, salience)
    except Exception:
        pass
    # 驱力：显著的新观察 → 好奇上升、无聊下降（重复观察由脑的习惯化层处理）
    try:
        _cg.drive_event("novelty", _c01(salience))
    except Exception:
        pass
    # 习惯化：同类观察重复出现 → 反应系数衰减（新奇感随之下降）
    try:
        import habituation as _hab
        _hab.stimulate("vision:" + (text or ""), strength=_c01(salience))
    except Exception:
        pass
    # 【生态·胶囊场】把显著观察写进语义场（纯语义表征，不改人格/措辞）
    try:
        import capsule_field as _cf
        if not _abl("capsule-field") and salience >= 0.4:
            _cf.learn(text or "", confidence=min(1.0, _c01(salience)), source="percept")
    except Exception:
        pass
    # 【自主意图】显著观察提升探索意图；定期重算当前意图（果蝇脑+驱力→目标）。
    # 重算是"懒惰"的：强度未衰减到阈值就沿用旧意图，制造"惦记着一件事"的连续性。
    try:
        import intent as _it
        if salience >= 0.5:
            _it.form(n_obs=1)
    except Exception:
        pass


def on_praise():
    """一个"正效价事件"（用户纠正：这不是"夸奖识别"，也没有表情标签要教）。
    它只是把一次正向内在事件送进脑，让 affect 自己变化；表情永远由
    `emotion()`（脑的轴 × 人格）决定，不由事件贴标签。"""
    try:
        _dc.get_drive_client().stimulate("praise", 0.7)
    except Exception:
        pass
    # 驱力：正向社会评价 → 成就感上升、社交需求下降
    try:
        _cg.drive_event("praise", 1.0)
    except Exception:
        pass


def on_visual_change(amp: float = 0.5):
    try:
        _dc.get_drive_client().stimulate("vision", amp)
    except Exception:
        pass


def _current_expression() -> str | None:
    """她此刻的表情键（供 reward 归因时"教会情绪簇一个词"）。任何异常返回 None。"""
    try:
        return emotion().get("expression")
    except Exception:
        return None


def emotion() -> dict:
    """当前这张脸：情绪来自脑（4 轴），表情由人格决定（内向腼腆 → 收敛的脸）。

    脑没起时给中性。**不再用"学到的词"驱动表情**——词是我上一版的硬定义，
    与用户的要求相反：表情应该由情绪 + 人格决定，不是由某个事件贴标签。
    【2026-11-21】轴值全部过 _finite：桥返回 inf/nan 时 JSONResponse 会 500。
    """
    drv = _dc.latest_drive_state()
    if not drv.fresh:
        return {"expression": "neutral", "label": None,
                "axes": {"valence": 0.0, "arousal": 0.0, "tension": 0.0, "satiety": 0.0},
                "source": "fallback"}
    axes = {k: (v if math.isfinite(v) else 0.0)
            for k, v in (drv.axes or {}).items() if isinstance(v, (int, float))}
    face = _persona.face_reply(axes)
    return {"expression": face["expression"], "label": None,
            "axes": axes, "source": "brain+persona",
            "brain_label": (drv.emotion or {}).get("label")}


def status() -> dict:
    drv = _dc.latest_drive_state()
    with LOCK:
        return {"drive": drv.summary(), "last": dict(_LAST),
                "tokens": len(_TOKENS), "thresholds": TH}


# ==========================================================
# 7 项效用选择（Utility-based Action Selection）—— 2026-11-21
# ==========================================================
# 【用户原话】"用'效用选择'代替'让 LLM 自由发挥'"。
# 每个候选行为打分：
#   效用 = 驱力满足 + 目标相关 + 新异性 + 社交价值
#          - 打扰成本 - 风险 - 延迟成本
# 只有超过阈值才主动行动 —— 有"自主选择"的观感，但不会乱说话。
#
# 【与脑/人格的关系】
#   · 6 驱力来自 cognition（continuous，非情绪标签）；
#   · 果蝇脑 4 轴只做低层唤醒/趋避/习惯化，通过"新异性/风险"两项间接进效用，
#     不直接决定说话（脑 speak 驱动仍在 decide() 里做最后一道一致性确认）；
#   · 人格（内向/腼腆）已在 _decide_reply 里抬门槛，这里不改它。
#
# 三个候选：speak（开口）/ ack（只动状态不出声）/ wait（继续等）。
# 全部纯计算、不改状态、异常回落；明细进日志以便验收"打扰率/相关性"。

import json as _json_ut
from pathlib import Path as _Path_ut
import time as _time_ut

_UTIL_FALLBACK = {
    "enabled": True,
    "threshold": 0.58,
    "hysteresis": 0.06,
    "weights": {
        "drive": 0.24, "goal": 0.16, "novelty": 0.18, "social": 0.20,
        "intrusion": 0.34, "risk": 0.30, "delay": 0.14,
    },
    "quiet_hours": [[1, 7]],
    "hourly_proactive_cap": 8,
    "min_proactive_gap_s": 20.0,
    "uncertainty_floor": 0.35,
    # 【2026-11-21】脑 speak 驱动的"能不能开口"下限（旧值 0.35 硬编码在函数里）
    "arousal_gate": 0.18,
}


def _abl(component: str) -> bool:
    """消融开关：mind.ablation.<component> = true 表示"关掉这个组件"。
    默认全开（返回 False=未消融）。供消融对比测试用，异常回落为未消融。
    """
    try:
        cfg = _json_ut.loads(
            (_Path_ut(__file__).resolve().parent.parent / "config.json").read_text(encoding="utf-8"))
        return bool(((cfg.get("mind") or {}).get("ablation") or {}).get(component, False))
    except Exception:
        return False


def _util_cfg() -> dict:
    """读 config.json → mind.utility；带安全默认，异常即回落。"""
    out = dict(_UTIL_FALLBACK)
    out["weights"] = dict(_UTIL_FALLBACK["weights"])
    try:
        cfg = _json_ut.loads(
            (_Path_ut(__file__).resolve().parent.parent / "config.json").read_text(encoding="utf-8"))
        u = ((cfg.get("mind") or {}).get("utility") or {})
        if isinstance(u.get("enabled"), bool):
            out["enabled"] = u["enabled"]
        for k in ("threshold", "hysteresis", "hourly_proactive_cap",
                  "min_proactive_gap_s", "uncertainty_floor", "arousal_gate"):
            if isinstance(u.get(k), (int, float)):
                out[k] = float(u[k])
        for k, v in (u.get("weights") or {}).items():
            if k in out["weights"] and isinstance(v, (int, float)):
                out["weights"][k] = float(v)
        if isinstance(u.get("quiet_hours"), list):
            out["quiet_hours"] = u["quiet_hours"]
    except Exception:
        pass
    # 【生态·强化学习】在线自适应增量叠加到权重/阈值（默认 enabled=false→增量全0=零回归；
    # 消融开关也拦一道）。apply_to_weights 是纯函数，异常回落原值。
    try:
        if not _abl("adaptation"):
            import adaptation as _ad
            out["weights"], out["threshold"] = _ad.apply_to_weights(
                out["weights"], out["threshold"])
    except Exception:
        pass
    return out


def _c01(x) -> float:
    try:
        v = float(x)
        return min(1.0, max(0.0, v)) if math.isfinite(v) else 0.0
    except Exception:
        return 0.0


def _in_quiet_hours(now: float, windows) -> bool:
    try:
        hh = _time_ut.localtime(now).tm_hour
        for w in windows or []:
            if not isinstance(w, (list, tuple)) or len(w) < 2:
                continue
            a, b = int(w[0]), int(w[1])
            if a <= b:
                if a <= hh < b:
                    return True
            else:  # 跨午夜，如 [[23, 7]]
                if hh >= a or hh < b:
                    return True
    except Exception:
        pass
    return False


def utility_scores(kind: str, *, addressing: bool = False, text: str = "",
                   urgency: float = 0.0, level: float = 0.0) -> dict:
    """算三候选的 7 项效用分。纯计算、不改状态。

    返回 {"U": {speak,ack,wait}, "terms": {...}, "action_hint": str}
    —— 明细用于日志与自检（验收指标：主动相关性、打扰率）。
    """
    cfg = _util_cfg()
    w = cfg["weights"]
    now = _time_ut.time()
    drives = _cg.drives_snapshot()
    drv = _dc.latest_drive_state()
    snap = _cg.snapshot()

    # ① 驱力满足：speak 满足社交/好奇/成就；wait 满足休息；ack 居中
    # 【消融】关掉 drives → 用中性常数，验证"没有驱力层"时主动行为是否退化成随机
    if _abl("drives"):
        d_speak, d_wait, d_ack = 0.30, 0.30, 0.30
    else:
        d_speak = (0.45 * drives.get("social", 0) + 0.35 * drives.get("curiosity", 0)
                   + 0.20 * drives.get("achievement", 0))
        d_wait = (0.70 * drives.get("rest", 0) + 0.30 * (1 - drives.get("boredom", 0)))
        d_ack = 0.5 * d_speak + 0.5 * d_wait

    # ② 目标相关：有进行中任务/指令保护窗 → speak 推进目标
    goal_press = 0.20
    if snap.get("task_active") or snap.get("instruction_guard_until", 0) > now:
        goal_press = 1.0
    elif snap.get("task_goal"):
        goal_press = 0.5

    # ③ 新异性/唤醒：语义新异（观察/无聊/回忆弱）× 果蝇脑的低层唤醒门控。
    # 【果蝇脑的正确用法】用户要求脑做"新奇→唤醒↑→探索"的低层系统，
    # 不是全局人格。所以脑 speak（唤醒）在这里做乘性门控：
    #   · 脑不新鲜 → 唤醒取中性 0.5（risk 项同时抬高，自然保守）；
    #   · 脑唤醒低（≈0.3）→ 即使语义新鲜也不驱动探索（低唤醒→不探索）；
    #   · 脑唤醒高 → 新异刺激真正转化为探索冲动。
    recall = _c01(drv.recall_strength) if drv.fresh else 0.5
    obs = snap.get("pending_observations") or []
    # 本体感知（body_loop 的 [self] 回灌）不算"外部新画面"，不触发视觉好奇，
    # 否则"我说了话"会被当成"看到新东西"→ 自我强化式乱搭话。
    obs = [o for o in obs if not str(o.get("text", "")).startswith("[self]")]
    n_obs = len(obs)
    semantic_novel = _c01(0.40 * (1 - recall) + 0.30 * min(1.0, n_obs / 3.0)
                          + 0.30 * drives.get("boredom", 0))
    arousal = _c01(drv.speak) if drv.fresh else 0.5
    novelty = _c01(semantic_novel * (0.40 + 0.60 * arousal))
    # 【习惯化】同一类视觉刺激反复出现 → 新奇感衰减（果蝇脑习惯化的桌宠侧投影）。
    # 只查不施加（施加在 on_percept 事件入口做），重复画面不再反复触发好奇搭话。
    try:
        import habituation as _hab
        if obs and not _abl("habituation"):
            last_text = str(obs[-1].get("text") or "")
            novelty = _c01(novelty * _hab.visual_factor(last_text))
    except Exception:
        pass
    # 【生态·胶囊/神经场】语义熟悉度几何调节：换个说法聊同一件事也算"熟"，
    # 压低新异性（与 habituation 的时间重复互补：一个看语义、一个看时间）。
    # 异常/消融时字段不变。不主动 learn（学习在 on_percept 事件里做，纯计算函数不该有副作用）。
    try:
        import capsule_field as _cf
        if not _abl("capsule-field"):
            novelty = _c01(_cf.field_factor(novelty, text or ""))
    except Exception:
        pass

    # ④ 社交价值：直呼 + 久未互动 + urgency
    since_user = (now - snap["last_user_ts"]) if snap.get("last_user_ts", 0) > 0 else 1800.0
    social_val = _c01((0.70 if addressing else 0.25)
                      + 0.30 * min(1.0, since_user / 1800.0)
                      + min(0.3, max(0.0, float(urgency))))

    # ⑤ 打扰成本（减项）：非空闲 turn / TTS / ASR / 任务 / 保护窗 / 静默时段 / 预算
    # 【2026-11-30】"触发等级"足够高的视觉好奇视作高显著事件：它带来的信息价值
    # 足以抵消"正在干活"和"凌晨静音"的打扰成本。否则用户要求的"我做大改动时
    # 她会好奇搭话"会被这两项永久压死（它们各加 0.30/0.50，乘权重后远超阈值）。
    _hi = float(level or 0.0) >= 0.80
    intrusion = 0.0
    if kind != "reply" and snap.get("turn_state") != "idle":
        intrusion += 0.30
    if snap.get("tts_playing"):
        intrusion += 0.25
    if snap.get("asr_busy"):
        intrusion += 0.20
    if snap.get("task_active") and not _hi:
        intrusion += 0.30
    if snap.get("instruction_guard_until", 0) > now:
        intrusion += 0.30
    if _in_quiet_hours(now, cfg.get("quiet_hours")):
        intrusion += 0.15 if _hi else 0.50
    try:
        budget = _cg.proactive_budget_used()
        cap = max(1, int(cfg["hourly_proactive_cap"]))
        intrusion += 0.30 * (budget / cap)
    except Exception:
        pass
    if kind == "reply":
        intrusion *= 0.45        # 用户主动开口，打扰定义不同：不该被自己的 turn_state 压死
    intrusion = _c01(intrusion)

    # ⑥ 风险（减项）：脑不新鲜=高不确定；隐私红线由工具层拦截，这里只记不确定
    uncertainty = cfg.get("uncertainty_floor", 0.35) if not drv.fresh else 0.0
    risk = _c01(uncertainty)

    # ⑦ 延迟成本：距上次主动开口越久，wait 越不可取（等价给 speak 加分）
    last_pa = snap["last_proactive_ts"]
    since_pa = (now - last_pa) if last_pa > 0 else 3600.0
    delay = _c01(min(1.0, since_pa / 1800.0))

    # ⑧ 显著度：事件本身有多值得说（视觉触发等级 0~1）
    #   这是"不按次数、只按等级"的落点：够显著就加分，靠分数赢过打扰成本。
    salience = _c01(0.35 * float(level or 0.0))

    U = {
        "speak": (w["drive"] * d_speak + w["goal"] * goal_press + w["novelty"] * novelty
                  + w["social"] * social_val - w["intrusion"] * intrusion
                  - w["risk"] * risk + w["delay"] * delay + salience),
        "ack":   (w["drive"] * d_ack + 0.30 * w["social"] * social_val
                  - 0.40 * w["intrusion"] * intrusion - 0.50 * w["risk"] * risk
                  + 0.30 * w["delay"] * delay),
        "wait":  (w["drive"] * d_wait - w["delay"] * delay
                  - 0.20 * w["intrusion"] * intrusion),
    }
    U = {k: round(float(v), 4) for k, v in U.items()}
    return {
        "U": U,
        "terms": {"drive": round(d_speak, 3), "goal": round(goal_press, 3),
                  "novelty": round(novelty, 3), "social": round(social_val, 3),
                  "intrusion": round(intrusion, 3), "risk": round(risk, 3),
                  "delay": round(delay, 3), "salience": round(salience, 3),
                  "drives": drives, "quiet": _in_quiet_hours(now, cfg.get("quiet_hours"))},
    }


def utility_decide(kind: str, *, addressing: bool = False, text: str = "",
                   urgency: float = 0.0, level: float = 0.0) -> tuple[str, float, str, dict]:
    """选最高分候选并过阈值。返回 (action, score, reason, detail)。

    action: speak / ack / silent。全异常回落到"脑开关"旧逻辑。
    """
    cfg = _util_cfg()
    if not cfg["enabled"]:
        act, drv, reason = _decide_reply(addressing=addressing, text=text,
                                         urgency=urgency) if kind == "reply" else (
            "speak", _dc.latest_drive_state().speak, "utility_disabled")
        return act, drv, f"utility_disabled:{reason}", {}

    try:
        r = utility_scores(kind, addressing=addressing, text=text, urgency=urgency,
                           level=level)
        U = r["U"]
        thr = float(cfg["threshold"])
        drv = _dc.latest_drive_state()
        if drv.speaking:
            thr -= float(cfg["hysteresis"])   # 滞回：她正说话时用更低阈值维持

        # 【生态·evolution 真正接管决策】适应度 = 效用分 + 自主意图一致性偏置。
        # 果蝇脑+驱力形成的持续意图现在真正改变行为选择（不是 review-only 建议）。
        # 消融 evolution → 回落纯效用 argmax；任何异常也回落 argmax。
        try:
            import evolution as _ev
            _bonus = 0.10
            try:
                import intent as _it
                _bonus = float(_it._cfg()["consistency_bonus"])
            except Exception:
                pass
            if _abl("evolution"):
                best = max(U, key=U.get)
                score = float(U[best])
                chosen_by, ibias = "utility", 0.0
            else:
                _d = _ev.decide_action(U, context={"kind": kind, "addressing": addressing},
                                       bonus=_bonus)
                best = _d["action"]
                score = float(_d["score"])
                chosen_by, ibias = _d["chosen_by"], _d["intent_bias"]
        except Exception:
            best = max(U, key=U.get)
            score = float(U[best])
            chosen_by, ibias = "fallback", 0.0

        # 【果蝇脑低层唤醒门控】主动行为（vision/idle）必须过脑唤醒底线：
        # 脑明确活着且唤醒过低（<arousal_gate）→ 低层"不想动"，压成沉默。
        # 这正是"新奇→唤醒↑→探索"的反面：低唤醒→不探索。
        # 脑没起（fresh=False）时跳过此闸（由 risk 项保守处理，回落到认知硬闸）。
        # 【2026-11-21 提高搭话概率】门槛 0.35 → 0.18（可配 mind.utility.arousal_gate）。
        # 旧门槛意味着脑的 speak 驱动稍低一点（0.2~0.34）就一句话都不许说，
        # 用户体感就是"她几乎不主动开口"。0.18 仍能挡住真正的"没兴致"状态。
        arousal_gate = float(cfg.get("arousal_gate", 0.18))
        arousal_blocked = (
            kind in ("vision", "idle") and drv.fresh and drv.speak < arousal_gate
            and not _abl("brain-gate")
        )
        reason = (f"utility:{chosen_by}:{best}={score:.3f}"
                  f"{'>=' if score >= thr else '<'}thr={thr:.2f}")
        if abs(ibias) > 1e-6:
            reason += f"+intent={ibias:.2f}"
        if arousal_blocked:
            reason += f"+arousal_gate({drv.speak:.2f}<{arousal_gate})"

        detail = dict(r["terms"])
        detail["threshold"] = round(thr, 3)
        detail["action"] = best
        detail["chosen_by"] = chosen_by
        detail["intent_bias"] = round(ibias, 4)
        try:
            import intent as _it
            _ic = _it.current()
            detail["intent"] = {"type": _ic.get("type"), "strength": _ic.get("strength")}
        except Exception:
            pass
        if score < thr or arousal_blocked:
            action = "ack" if addressing else "silent"
            return action, round(score, 3), reason + "→" + action, detail
        action = best if best in ("speak", "ack") else "silent"
        return action, round(score, 3), reason, detail
    except Exception as e:
        return "silent", 0.0, f"utility_error:{type(e).__name__}", {}


# 【2026-11-22 修复】模块加载时即注册 reflection 结果回调，确保"被忽略"这个
# 负反馈链路从一开始就通——不再依赖 on_user_spoke 先触发注册（那会导致
# "她主动搭话但用户不回应"的场景里负 reward 喂不回脑、负样本永远为 0）。
_register_reflection_hook()
