# -*- coding: utf-8 -*-
"""
【2026-11-20 统一认知核心 —— "一个系统不知道另一个系统在干什么"的终结】

【用户原话】"这个太蠢了，我的想法是让所有的东西都统一起来，而不是一个系统
不知道另一个系统的运行，最重要的是，视觉系统跟 LLM 竟然是分开的。"

【旧架构的病】
Neuro 有三条平行说话链路，各自持有独立判断、各自调 LLM、互相只靠
散落的全局变量打补丁式让位（_asr_busy / _GATE_INFLIGHT / _FE_TTS_PLAYING /
_VISION_POST_SPEECH_QUIET_S / 预算表 ...）：
  ① 主对话（/v2/chat/completions → agent_bridge）
  ② 视觉插话（_vision_speech_worker）
  ③ 空闲搭话（_idle_worker）
每个 worker 都自己重复一遍"我该不该现在说话"的检查，检查项不全、
彼此不同步 → 精分、插话、抢话、忘了正在进行的任务。

【统一架构（对齐业界共识：Generative Agents / 小冰 / 肥鱼OS / Loomy）】
单一工作记忆（Single Source of Truth）+ 单一裁判（Eval）：

  ┌─ 感知/生产者（只写不决策）────────────────────────┐
  │  主对话入口 → commit_turn(user_said / neuro_said)  │
  │  视觉 worker → observe()                           │
  │  ASR → user_speaking() / user_silent()             │
  │  TTS 前端上报 → tts_state()                        │
  └──────────────────┬─────────────────────────────────┘
                     ▼
  ┌─ 工作记忆 WM（唯一真相源）────────────────────────┐
  │  turn_state: IDLE/LISTENING/THINKING/SPEAKING      │
  │  last_user_ts / last_neuro_ts / last_tts_end_ts    │
  │  pending_intent: 她答应过还没做的事（"欠的蛇"）    │
  │  每小时开口预算 / 冷却（唯一一份）                 │
  └──────────────────┬─────────────────────────────────┘
                     ▼
  ┌─ 单一裁判 can_speak_proactive() ──────────────────┐
  │  视觉插话、空闲搭话不再各查各的，全部只问裁判。    │
  │  裁判统一检查：turn_state / TTS 窗口 / ASR / 在飞  │
  │  LLM / 任务进行中 / 指令保护窗 / 冷却 / 预算 /    │
  │  重复闸门 —— 一处说全，永不遗漏。                 │
  └───────────────────────────────────────────────────┘

【指令保护窗（Instruction Guard）】
用户下达了明确指令（"写贪吃蛇""别说话赶紧做"）→ 进入保护窗：
  · 所有的主动说话（视觉好奇、空闲搭话）全部静默；
  · 她"又来问要不要做"的反复确认被掐断 —— 保护窗里主对话
    prompt 会注入"你已接下指令，直接执行，不要问要不要开始"。
保护窗在用户重新闲聊 / 超时后自然解除。

这个模块是纯状态模块：不调 LLM、不开线程、不做 IO（除了极轻的
cfg 读取透传），只被其它模块调用 —— 保证它是唯一真相源。
"""

import re
import time
import threading

# ==========================================================
# 工作记忆（进程内单例，锁保护）
# ==========================================================
_WM_LOCK = threading.RLock()

# turn_state 状态机
TS_IDLE = "idle"                # 无人交互
TS_LISTENING = "listening"      # 用户正在说话（ASR 中）
TS_THINKING = "thinking"        # LLM 请求在飞（主对话/次要轮）
TS_SPEAKING = "speaking"        # TTS 正在播放

_WM = {
    # --- 说话权时序 ---
    "turn_state": TS_IDLE,
    "last_user_ts": 0.0,        # 用户最后一次开口/发文字
    "last_neuro_ts": 0.0,       # 她最后一次开口（任何链路，含视觉/空闲）
    "last_tts_end_ts": 0.0,     # TTS 最近一次播完
    "tts_playing": False,

    # --- 在飞标记（由各入口写入，裁判读取）---
    "llm_inflight": False,      # 上游单飞闸（_GATE_INFLIGHT 镜像）
    "asr_busy": False,

    # --- 【2026-11-21 人声实时信号】VAD 每帧推送的"用户此刻正在出声" ---
    # asr_busy 只在"整段语音送 ASR 解码"那短暂瞬间为 true，覆盖不了
    # 用户一句话中间的换气/思考停顿 —— 那正是"她提前截断/连插三四次"的根因。
    # 这里维护一个由 VAD 实时驱动的权威信号 + 最后出声时间戳，
    # 让插话裁判在整个"人正在说话"期间（含停顿）都闭嘴。
    "user_voice_active": False,  # 当前是否正在出声（VAD 实时）
    "last_voice_ts": 0.0,        # 最后一次检测到人声的时间戳",

    # --- 任务与指令 ---
    "task_active": False,       # agent_bridge.TASK.active 镜像
    "task_goal": "",
    # 【指令保护窗】用户下过明确指令后的静默+执行期
    "instruction_guard_until": 0.0,
    "instruction_text": "",

    # --- 裁决数据（唯一一份预算/冷却）---
    "proactive_count_hour": 0,   # 本小时已主动开口次数（视觉+空闲合计）
    "proactive_hour_bucket": 0,  # 当前小时桶（time.localtime().tm_hour）
    "last_proactive_ts": 0.0,    # 最近一次主动开口（任何链路）
    "last_proactive_text": "",   # 最近一次主动开口文本（重复闸门）

    # --- 视觉观察流水（供空闲搭话/主对话共用同一份）---
    "pending_observations": [],  # [{at, text}] 最近观察，裁剪由调用方做
}

# ==========================================================
# 生产者 API（各链路入口调用，只写不决策）
# ==========================================================

def user_speaking(busy: bool):
    """ASR 开始/结束识别。"""
    global _WM
    with _WM_LOCK:
        _WM["asr_busy"] = bool(busy)
        if busy:
            _WM["last_user_ts"] = time.time()
            _WM["turn_state"] = TS_LISTENING
        else:
            if _WM["turn_state"] == TS_LISTENING:
                _WM["turn_state"] = TS_IDLE


def user_voice_active(active: bool):
    """【2026-11-21】VAD 实时人声信号：用户此刻是否正在出声。

    与 user_speaking（ASR 解码期）不同，这个信号由 /v1/ws/vad 每帧驱动，
    覆盖用户说话的【全过程】，含换气/思考停顿 —— 用于插话裁判的宽窗口闸门，
    杜绝"一句话说一半，中间停顿就被她截断"。
    """
    global _WM
    with _WM_LOCK:
        _WM["user_voice_active"] = bool(active)
        if active:
            _WM["last_voice_ts"] = time.time()


def user_input(text: str = ""):
    """用户发来文字/说完一句话（含 chat completions 入口）。"""
    with _WM_LOCK:
        _WM["last_user_ts"] = time.time()
        if _WM["turn_state"] in (TS_IDLE, TS_LISTENING):
            _WM["turn_state"] = TS_THINKING


def neuro_spoke(text: str = "", proactive: bool = False):
    """她开口了（任何链路：主对话/视觉/空闲）。proactive=True 表示主动搭话。"""
    with _WM_LOCK:
        _WM["last_neuro_ts"] = time.time()
        if proactive:
            _WM["last_proactive_ts"] = time.time()
            if text:
                _WM["last_proactive_text"] = str(text)
            _bump_hour_bucket()
            _WM["proactive_count_hour"] += 1


def tts_state(playing: bool, last_end_ts: float = 0.0):
    """前端 TTS 状态上报（WebSocket tts_state 消息）。"""
    with _WM_LOCK:
        _WM["tts_playing"] = bool(playing)
        if playing:
            _WM["turn_state"] = TS_SPEAKING
        else:
            if last_end_ts > 0:
                _WM["last_tts_end_ts"] = float(last_end_ts)
            if _WM["turn_state"] == TS_SPEAKING:
                _WM["turn_state"] = TS_IDLE


def llm_inflight(inflight: bool):
    """上游 LLM 单飞闸状态镜像（agent_bridge 写入）。"""
    with _WM_LOCK:
        _WM["llm_inflight"] = bool(inflight)
        if inflight and _WM["turn_state"] in (TS_IDLE, TS_LISTENING):
            _WM["turn_state"] = TS_THINKING
        elif not inflight and _WM["turn_state"] == TS_THINKING:
            _WM["turn_state"] = TS_IDLE


def task_state(active: bool, goal: str = ""):
    """agent_bridge.TASK 状态镜像。"""
    was = False
    with _WM_LOCK:
        was = bool(_WM.get("task_active"))
        _WM["task_active"] = bool(active)
        _WM["task_goal"] = str(goal or "")
    # 驱力：任务开始 → 秩序/成就需求上升；任务完成 → 两者被满足而下降。
    # 放在锁外触发（drive_event 内部自己加锁），避免与 _WM_LOCK 嵌套。
    try:
        if active and not was:
            drive_event("task_start", 1.0)
        elif was and not active:
            drive_event("task_done", 1.0)
    except Exception:
        pass


def set_instruction_guard(text: str, ttl_s: float = 600.0):
    """【指令保护窗】用户下了明确指令 → 静默+执行。

    窗口内：一切主动说话被裁判掐断；主对话注入"直接执行别再问"。
    用户重新闲聊会顺带续窗（见 user_instruction_detected）。
    """
    with _WM_LOCK:
        _WM["instruction_guard_until"] = time.time() + max(60.0, float(ttl_s))
        _WM["instruction_text"] = str(text or "")[:200]


def instruction_guard_active() -> bool:
    with _WM_LOCK:
        return time.time() < _WM["instruction_guard_until"]


def observe(text: str):
    """视觉观察进入统一流水（生产者）。"""
    if not text:
        return
    with _WM_LOCK:
        _WM["pending_observations"].append({"at": time.time(), "text": str(text)})
        # 上限保护：最多留 20 条，老的丢弃
        if len(_WM["pending_observations"]) > 20:
            del _WM["pending_observations"][:-20]


def recent_observations(window_s: float = 60.0):
    """读出窗口内的观察（消费者）。"""
    with _WM_LOCK:
        now = time.time()
        return [o for o in _WM["pending_observations"]
                if now - o["at"] <= window_s]


# ==========================================================
# 裁决数据读取
# ==========================================================

def _bump_hour_bucket():
    """小时桶滚动（内部，须持锁调用）。"""
    cur = time.localtime().tm_hour
    if _WM["proactive_hour_bucket"] != cur:
        _WM["proactive_hour_bucket"] = cur
        _WM["proactive_count_hour"] = 0


def proactive_budget_used() -> int:
    with _WM_LOCK:
        _bump_hour_bucket()
        return _WM["proactive_count_hour"]


def last_proactive_info():
    """(ts, text) —— 重复闸门用。"""
    with _WM_LOCK:
        return _WM["last_proactive_ts"], _WM["last_proactive_text"]


def snapshot() -> dict:
    """只读快照（诊断/注入用），绝不返回内部引用。"""
    with _WM_LOCK:
        _bump_hour_bucket()
        return dict(_WM)


# ==========================================================
# 【单一裁判】所有主动说话链路唯一询问处
# ==========================================================

# 主动说话的默认最小间隔（两链路共用，替代视觉 12s 与空闲 90s 各自为政
# 的局面：裁判保证"任何两次主动开口至少隔这个数"，链路自己还可以更严）
PROACTIVE_MIN_GAP_S = 12.0
# 她刚说完话后的安静窗口（治"刚答完马上开新话题"的精分感）
POST_SPEAK_QUIET_S = 8.0
# 【2026-11-21】用户最后一次出声后的宽静默窗口。
# VAD 每帧刷新 last_voice_ts；只要距离最后一次检测到人声小于这个值，
# 裁判就认为"用户可能还在说（含换气/思考停顿）"，拒绝一切主动插话。
# 取 1.2s：远大于正常换气（约 0.3~0.6s），又不会在用户真的说完后拖太久。
VOICE_TAIL_GRACE_S = 1.2


def proactive_hourly_cap() -> int:
    """每小时主动开口上限：唯一来源 config.json 的 mind.utility.hourly_proactive_cap。

    【2026-11-21 提高搭话概率】旧版这里硬编码 8，而 arbiter 的效用函数读的是
    配置里的 cap → 配置调大也没用，闸门仍卡在 8。现在只认配置一处；
    读不到退回 8，保持旧行为。
    """
    try:
        import json as _json
        from pathlib import Path as _Path
        _cfg = _json.loads((_Path(__file__).resolve().parent.parent
                            / "config.json").read_text(encoding="utf-8"))
        _v = ((_cfg.get("mind") or {}).get("utility") or {}).get("hourly_proactive_cap")
        if isinstance(_v, (int, float)) and _v >= 1:
            return int(_v)
    except Exception:
        pass
    return 8

# 指令动词正则 —— 用于从用户话语里识别"下了明确指令"（进入保护窗）
# 【2026-11-20 收紧】旧版只要句子里出现"写/做/改"，就静默 10 分钟；
# "我觉得写作很有意思""这个改动挺好看"都会误开窗 → 她十分钟不理你。
# 现在要求：动词出现在**句首**，或有明确的祈使前缀（帮我/给我/你去/请你…），
# 且整句不像闲聊/感慨；宁可不静默，也不误静默。
_IMPERATIVE_PREFIX = re.compile(
    r"^\s*(?:请|麻烦|帮我|帮忙|给我|替我|你去|你帮|能不能帮|可以帮|"
    r"please|can you|could you|would you|go ahead and)(?![A-Za-z])", re.I)
_VERB_AT_START = re.compile(
    r"^\s*(?:写|做|改|修|删|建|创建|打开|安装|运行|执行|输入|点击|搜索|"
    r"write|create|make|build|fix|modify|edit|delete|install|run|execute|"
    r"type|open|start)(?![A-Za-z])", re.I)
_MENTION_NOT_COMMAND = re.compile(
    r"(?:觉得|认为|感觉|好像|似乎|是不是|写得|写的不错|写作|写字|写法|写手|做菜|做人|"
    r"i think|i feel|seems like|looks like|what about|how about)", re.I)
# 排除：纯闲聊疑问（"你会写吗""要不要"这类不是指令）
_NOT_INSTRUCTION_RE = re.compile(
    r"(?:吗|呢|么|会不会|能不能|可不可以|要不要|怎么样|如何|\?\s*$|"
    r"what|how|why|do you|can you|could you|would you|should we)\b", re.I)


def maybe_start_instruction_guard(user_text: str):
    """主对话入口每轮调用：若用户话语像"明确指令"就自动开保护窗。

    保守策略：必须同时命中指令动词、不命中闲聊疑问、长度 >= 4 字。
    开窗对用户无感知 —— 只影响她"会不会主动插话/反复确认"。
    返回 True 表示本轮开了窗。
    """
    t = (user_text or "").strip()
    if len(t) < 4:
        return False
    if _NOT_INSTRUCTION_RE.search(t):
        return False
    if _MENTION_NOT_COMMAND.search(t):
        return False          # "我觉得写作…" 这类感慨，不是指令
    if not (_VERB_AT_START.search(t) or _IMPERATIVE_PREFIX.search(t)):
        return False
    set_instruction_guard(t, ttl_s=600.0)
    return True


def can_speak_proactive(*, source: str = "", min_gap_s: float = None,
                        allow_during_task: bool = False,
                        ignore_hourly: bool = False) -> (bool, str):
    """【统一裁判】视觉插话 / 空闲搭话 开口前必须问这里。

    返回 (允许?, 拒绝原因)。拒绝原因用于日志定位 —— 治"为什么她又插话"
    这类问题，一眼看出是哪道闸拦的/没拦。

    检查顺序按"最便宜→最贵"排列，任何一道不过立刻返回。
    """
    now = time.time()
    with _WM_LOCK:
        snap = dict(_WM)

    # ⓪ 【2026-11-21 人声宽窗口】最高优先级的"你别插嘴"信号：
    # VAD 实时驱动，覆盖用户说话的整个过程（含换气/思考停顿）。
    # 这是治"他一句话没说完就插了三四次"的核心 —— asr_busy 只覆盖
    # "整段送解码"那一瞬，中间停顿就会漏，这里补上权威的人声信号。
    if snap.get("user_voice_active"):
        return False, "user_voice_active(vad)"
    if snap.get("last_voice_ts") and (now - snap["last_voice_ts"]) < VOICE_TAIL_GRACE_S:
        return False, f"voice_tail({now - snap['last_voice_ts']:.2f}s<{VOICE_TAIL_GRACE_S}s)"

    # ① 指令保护窗：用户下过指令 → 她的任务是执行，不是聊天
    if now < snap["instruction_guard_until"]:
        return False, f"instruction_guard({int(snap['instruction_guard_until'] - now)}s left)"

    # ② 有进行中任务（agent_bridge.TASK 镜像）→ 专心干活不打扰
    # 【2026-11-30】例外：够格的视觉好奇（触发等级过线）允许在她干活时开口。
    # 用户要的是"我做大改动时她会因为好奇搭话"，而大改动恰恰发生在干活的时候；
    # 一刀切屏蔽 task_active 等于把这条通路彻底掐死。
    if snap["task_active"] and not allow_during_task:
        return False, f"task_active({snap['task_goal'][:40]})"

    # ④ turn_state 硬闸：任何一个非 IDLE 状态都闭嘴
    st = snap["turn_state"]
    if st == TS_LISTENING:
        return False, "user_speaking(asr)"
    if st == TS_THINKING and snap["llm_inflight"]:
        return False, "llm_inflight"
    if st == TS_SPEAKING and snap["tts_playing"]:
        return False, "tts_playing"

    # ⑤ 兜底散检（状态镜像可能有延迟，原始时间戳再验一遍）
    if snap["asr_busy"]:
        return False, "asr_busy_fallback"
    if snap["llm_inflight"]:
        return False, "llm_inflight_fallback"
    if snap["tts_playing"]:
        return False, "tts_playing_fallback"
    if snap["last_tts_end_ts"] > 0:
        since_end = now - snap["last_tts_end_ts"]
        if 0 <= since_end < POST_SPEAK_QUIET_S:
            return False, f"post_speak_quiet({since_end:.1f}s<{POST_SPEAK_QUIET_S:.0f}s)"

    # ⑥ 跨链路主动开口间隔（视觉+空闲共用同一份冷却）
    # 【2026-11-30】显式传入 min_gap_s 时以调用方为准（只保证 ≥1s 的物理下限）：
    # 视觉好奇改成"按触发等级"之后，不该再被固定的 12s 节拍卡住。
    # 不传（空闲链路）仍用 PROACTIVE_MIN_GAP_S。
    gap = PROACTIVE_MIN_GAP_S if min_gap_s is None else max(1.0, float(min_gap_s))
    last_pa = snap["last_proactive_ts"]
    if last_pa > 0 and now - last_pa < gap:
        return False, f"proactive_gap({now - last_pa:.1f}s<{gap:.0f}s)"

    # ⑦ 每小时预算（唯一一份，两链路合计；上限见 config mind.utility.hourly_proactive_cap）
    # 【2026-11-30】视觉好奇由"触发等级"当限流器，不再吃每小时额度：
    # 够格的事件本来就少，真够格却被预算卡住，等于又变回按次数限频。
    if not ignore_hourly:
        _cap = proactive_hourly_cap()
        if proactive_budget_used() >= _cap:
            return False, f"hourly_budget_exhausted({_cap})"

    # 全过 → 允许。注意：预算扣减由 neuro_spoke(proactive=True) 做，
    # 裁决与扣减分离 —— 调用方拿到 True 后最终没说（生成失败等），
    # 不应白白扣预算。
    return True, ""


# ==========================================================
# 统一自我状态注入 —— "她知道自己此刻的状态"
# ==========================================================

def self_state_text() -> str:
    """生成注入 system prompt 的自我状态段（主对话每轮调用）。

    【为什么】她反复问"要不要开始写"的根因之一是：每轮请求独立，
    她不知道自己上一轮说过什么、欠着什么。这里把统一工作记忆投影成
    一小段第一人称状态，让她每轮都"知道自己"：
      · 用户最近交互是多久前（她有"刚才在聊天"的连续感）
      · 是否在任务中（欠了什么）
      · 是否有未兑现指令（保护窗 → "别再问要不要，直接做"）
      · 外部代理是否在干活（"我看见 cmd 在跟另一个助手忙"）
    """
    now = time.time()
    with _WM_LOCK:
        snap = dict(_WM)

    lines = []
    since_user = now - snap["last_user_ts"] if snap["last_user_ts"] > 0 else None
    if since_user is not None and since_user < 600:
        lines.append(f"[Self] Last interaction with cmd: {int(since_user)}s ago.")

    if snap["task_active"] and snap["task_goal"]:
        lines.append(f"[Self] Ongoing task: {snap['task_goal']} — stay on it.")

    if now < snap["instruction_guard_until"]:
        instr = snap["instruction_text"]
        lines.append(
            "[Self] cmd gave you a direct instruction recently (\"" + instr + "\"). "
            "Do NOT ask whether to start, do NOT confirm again — he already said yes. "
            "Execute it now, or report progress in ONE short line if something blocks you.")
    elif snap["instruction_text"]:
        # 窗口已过但有残留 → 说明曾经欠过；温和提醒可以提一句进度
        pass

    return "\n".join(lines)


def diag_line() -> str:
    """诊断一行（backend.log 用）。"""
    s = snapshot()
    return (f"[cognition] state={s['turn_state']} asr={s['asr_busy']} "
            f"llm={s['llm_inflight']} tts={s['tts_playing']} "
            f"task={s['task_active']} guard={s['instruction_guard_until'] > time.time()} "
            f"budget={s['proactive_count_hour']}/8 "
            f"lastPA={s['last_proactive_ts']:.0f}")


# ==========================================================
# 6 连续驱力（Internal Drives）—— 动机层的唯一真相源
# ==========================================================
# 【2026-11-21 用户要求】内部状态用连续变量，不用"情绪标签"。
#   · 情绪/表情仍由果蝇脑 4 轴 + 人格决定（见 arbiter.emotion / persona）；
#     两者刻意分开：那 4 轴是"此刻感受"，这 6 驱力是"此刻想要什么"。
#   · curiosity(好奇)    新异↑，探索满足后↓
#     social(社交)       久无互动↑，对话满足后↓
#     rest(休息)         清醒久↑，静默/睡眠后↓
#     order(秩序)        任务堆积↑，完成后↓
#     achievement(成就)  有目标↑，达成后↓
#     boredom(无聊)      无新意↑，新异刺激↓
# 模型：指数趋近设定点(homeostat) + 事件瞬时冲击 + 行为满足衰减。
# 全程 0~1；懒惰积分（读/写时按 wall-clock 推进），不开后台线程。

import json as _json_dv
from pathlib import Path as _Path_dv
from math import exp as _exp_dv

DRIVE_NAMES = ("curiosity", "social", "rest", "order", "achievement", "boredom")

_DV_FALLBACK = {
    "enabled": True,
    "base": {"curiosity": 0.35, "social": 0.30, "rest": 0.20,
             "order": 0.15, "achievement": 0.30, "boredom": 0.20},
    "tau_s": 1800.0,
}


def _dv_cfg() -> dict:
    """读 config.json → mind.drives；带安全默认，异常即回落。"""
    out = dict(_DV_FALLBACK)
    out["base"] = dict(_DV_FALLBACK["base"])
    try:
        cfg = _json_dv.loads(
            (_Path_dv(__file__).resolve().parent.parent / "config.json").read_text(encoding="utf-8"))
        d = ((cfg.get("mind") or {}).get("drives") or {})
        if isinstance(d.get("enabled"), bool):
            out["enabled"] = d["enabled"]
        for k, v in (d.get("base") or {}).items():
            if k in out["base"] and isinstance(v, (int, float)):
                out["base"][k] = min(1.0, max(0.0, float(v)))
        if isinstance(d.get("tau_s"), (int, float)) and d["tau_s"] > 1:
            out["tau_s"] = float(d["tau_s"])
    except Exception:
        pass
    return out


with _WM_LOCK:
    _WM.setdefault("drives", {n: float(_DV_FALLBACK["base"][n]) for n in DRIVE_NAMES})
    _WM.setdefault("drives_t", time.time())


def _dv_advance(now: float):
    """懒惰积分：把 6 驱力从上次时间推进到 now。须持 _WM_LOCK。"""
    last = float(_WM.get("drives_t") or now)
    dt = now - last
    if dt <= 0:
        _WM["drives_t"] = now
        return
    dt = min(dt, 86400.0)          # 单次最多推进 1 天（离线久置不炸）
    cfg = _dv_cfg()
    k = 1.0 - _exp_dv(-dt / cfg["tau_s"])
    for n in DRIVE_NAMES:
        cur = float(_WM["drives"].get(n, cfg["base"][n]))
        tgt = cfg["base"][n]
        _WM["drives"][n] = min(1.0, max(0.0, cur + (tgt - cur) * k))
    _WM["drives_t"] = now


def drives_snapshot() -> dict:
    """6 驱力只读快照（含推进后的当前值）。"""
    with _WM_LOCK:
        _dv_advance(time.time())
        return {n: round(float(_WM["drives"][n]), 4) for n in DRIVE_NAMES}


def drive_set(name: str, value: float):
    """直接设定某驱力（调试/离线巩固用）。"""
    if name not in DRIVE_NAMES:
        return
    with _WM_LOCK:
        _dv_advance(time.time())
        _WM["drives"][name] = min(1.0, max(0.0, float(value)))


def drive_impulse(name: str, delta: float):
    """对单一驱力施加冲击（delta 可正可负）。"""
    if name not in DRIVE_NAMES or not delta:
        return
    with _WM_LOCK:
        _dv_advance(time.time())
        _WM["drives"][name] = min(1.0, max(0.0, float(_WM["drives"][name]) + float(delta)))


# 语义事件 → 6 驱力的冲击表（正=需求上升，负=需求被满足）
# 数值刻意保守：一次事件只推动 0.1~0.35，避免"一句话就把人格改写"。
_EVENT_IMPULSE = {
    "novelty":       {"curiosity": +0.18, "boredom": -0.22},
    "repeat":        {"boredom": +0.12, "curiosity": -0.06},
    "social_contact":{"social": -0.30, "achievement": +0.04},
    "praise":        {"achievement": +0.18, "social": -0.12},
    "interrupt":     {"order": +0.12, "social": +0.08},
    "ignored":       {"social": +0.15, "boredom": +0.10},
    "task_start":    {"order": +0.18, "achievement": +0.12, "boredom": -0.10},
    "task_done":     {"order": -0.35, "achievement": -0.32},
    "explore":       {"curiosity": -0.20, "boredom": -0.15},
    "rest":          {"rest": -0.42, "boredom": -0.08},
}


def drive_event(event: str, scale: float = 1.0):
    """一个语义事件同时冲击多个驱力（全异常回落，绝不抛给调用方）。"""
    try:
        imp = _EVENT_IMPULSE.get(event)
        if not imp:
            return
        s = min(2.0, max(0.0, float(scale)))
        with _WM_LOCK:
            now = time.time()
            _dv_advance(now)
            for n, d in imp.items():
                if n in DRIVE_NAMES:
                    _WM["drives"][n] = min(1.0, max(0.0, _WM["drives"][n] + d * s))
    except Exception:
        pass


def drive_line() -> str:
    d = drives_snapshot()
    return "[drives] " + " ".join(f"{n[:3]}={d[n]:.2f}" for n in DRIVE_NAMES)
