"""连续视觉理解管理器 —— 把"她看到的东西"接进 Neuro 的对话与记忆。

【它做什么】
从**应用打开的那一刻**起持续接收桌面帧（主进程抓帧 → HTTP POST /v1/vision_frame），
对每一帧做本地变化检测；只有当画面**确实发生了显著变化**时，才把那一帧送到
免费视觉理解 API（智谱 GLM-4V-Flash）换回一段客观描述。

【2026-11-07 两条出路】
    视觉观察到的事实 ─┬→ 作为【视觉观察】注入上下文 → 文本模型（llm.model）按
                       │   Neuro 人设组织成"好奇的台词" → TTS 播报 + Live2D 表情
                       │   （开口与否交给模型的好奇心：寻常内容也能让她想聊，
                       │    代码只保留"不插话/防 TTS 相撞"两个物理安全网）
                       └→ 持久记录（memory/vision_journal.jsonl）→ 攒够总结成
                           1~3 条第一人称稳定记忆 → 写入 memory_system.add_fragment
                           → 自动进入主对话检索与主动搭话的上下文
                           （用户原话："就算我不说话，它会直接识别我在电脑做的
                             操作，并且记录下来，进入上下文，进行一个总结概括，
                             这个也加入记忆机制。"）

【为什么不是"等用户问才截图"】
用户原话："它需要看什么东西的时候，仍然是需要提示词，然后截屏再看，
而不是从打开的那一瞬间就能完整地注视电脑屏幕。"
所以：视觉是**常开**的连续注视，不是按需截图的工具。

【为什么嘴不是视觉模型】
视觉模型只会客观描述："屏幕上有一个编辑器窗口，里面有 Python 代码。"
直接播出去就像机器人。用户要的是"她"在说话 —— 语气、性格、表情
都由 Neuro 的人设决定。所以视觉模型是"她的眼睛"，文本模型是"她的嘴"。

【成本与频率控制 —— 免费额度也不能乱烧】
免费 ≠ 无限制（有 QPS/日限额，且每次调用都要等 1~3 秒的网络往返）。
所以三层过滤，从便宜到贵依次拦：
  ① 变化检测：帧像素差比例 < change_threshold → 直接丢，不联网
     （用户大部分时间在看同一个窗口，重复送同一张图毫无意义，
      而且会产出"屏幕上有个编辑器"这种车轱辘话）
  ② 最小调用间隔：两次真正送到视觉 API 的帧之间至少隔 min_interval_s 秒
     （防止"视频在播"这种持续变化的画面把额度刷爆）
  ③ 观察去重：相似观察合并计数（Jaccard），只保留最近 N 条进上下文
     （否则几十轮之后上下文被几十条视觉描述撑爆）

【上下文控制】
观察以 system 角色的"视觉记录"形式注入，标注时间与来源；
格式与改造前完全一致，neuro_server / vision_persona 侧不需要改动。
"""

from __future__ import annotations

import asyncio
import re
import base64
import datetime
import io
import json
import os
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Optional

# 【2026-11-15 升级 A2】配置统一经 secret_store 读（叠加 secrets.json 的密钥）。
try:
    import secret_store
except Exception:
    secret_store = None

_CFG_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.json")


def _cfg_dict() -> dict:
    """整份配置（含 secrets 叠加）；失败返回 {}。"""
    if secret_store is not None:
        try:
            return secret_store.load_config(_CFG_PATH)
        except Exception:
            pass
    try:
        with open(_CFG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

# 【依赖说明】PIL / numpy 用来做本地变化检测。
# 它们缺失时视觉降级为"不做变化检测"（每帧都送），而不是整个后端起不来 ——
# 视觉是可选能力，不能拖垮语音主链路。
try:
    from PIL import Image
    _HAS_PIL = True
except Exception:  # pragma: no cover - 环境缺依赖时的降级路径
    Image = None
    _HAS_PIL = False

try:
    import numpy as np
    _HAS_NUMPY = True
except Exception:  # pragma: no cover
    np = None
    _HAS_NUMPY = False


# ── 配置 ────────────────────────────────────────────────────────────────
# 【为什么每次读文件而不是缓存到模块级】
# 改造前把配置在 import 时读进模块常量，导致"改 config.json 必须重启后端"。
# 视觉参数（帧率/阈值/间隔）用户会在运行中调，所以走轻量函数按需读取。
def _cfg_free(key: str, default: Any = None) -> Any:
    """读取 config.json 的 vision.free 段（免费视觉理解配置）。

    【2026-11-15 升级 A2】经 secret_store 读，视觉 key 可外置到 secrets.json。
    """
    try:
        free = (_cfg_dict().get("vision") or {}).get("free") or {}
        return free.get(key, default)
    except Exception:
        return default


def _cfg_fallback() -> dict:
    """备选视觉通道配置（主通道不可用时才用）。

    【为什么留这个接口位而不实现得更复杂】
    用户批准的方案是"GLM-4V-Flash 为主，SiliconFlow Qwen3-VL 为备选"。
    备选是付费但极便宜的兜底，只有主通道连续失败时才有意义。
    这里只在主通道报错时尝试一次，不做自动切换/权重等复杂策略 ——
    免费的已经是主力，兜底只需要"别彻底瞎掉"。
    """
    fb = _cfg_free("fallback", None)
    return fb if isinstance(fb, dict) else {}


#: 视觉观察最多保留几条进上下文
MAX_OBSERVATIONS = int(_cfg_free("max_observations", 5) or 5)
def _vision_engine() -> str:
    """视觉引擎选哪个：

    · "vlm"        —— 截图发给视觉模型（GLM-4V / 本地 VLM），默认行为
    · "screen_text"—— 不发图，用 UI Automation 把屏幕抽成文字，交文本大脑（DeepSeek）

    【为什么有第二种】这台机器只有核显，本地 VLM 单帧 10~30 秒，做不了陪看；
    而"他在干什么"这件事，窗口标题 + 控件文本就够了（毫秒级、零成本），
    而且读代码、读报错比 VLM 看图更准（VLM 常认错小字）。
    这也是 screenpipe 那类项目的做法：存储与理解的都是文字，不是像素。
    """
    return str(_cfg_free("engine", "vlm") or "vlm").strip().lower()


def _speak_min_interval_s() -> float:
    """两次主动开口之间的最小间隔（秒）——【TTS 防撞保险丝，不是开口决策者】。

    【2026-11-07 好奇心层】旧默认 45s：间隔本身就是"她要不要开口"的决策者，
    用户否决（"频率这个东西太硬性"）。现在开口与否交给模型的好奇心
    （vision_persona），这里只拦一种物理冲突：两句台词背靠背送 TTS 会叠音。
    默认 45 → 12。每次按需读 config.json，改了不用重启后端。
    """
    try:
        return float(_cfg_free("speak_min_interval_s", 12) or 12)
    except Exception:
        return 12.0


def _speak_max_age_s() -> float:
    """观察在台词队列里多久之后过期（秒）。

    【2026-11-07】20 → 60：主对话一轮可能很长（历史上见过 100s+），
    她在你说话期间"看到"的东西，等你说完仍值得聊（人也会说
    "刚才你开那个东西是什么"）。过期阈值跟着放宽。"""
    try:
        return float(_cfg_free("speak_max_age_s", 20) or 20)
    except Exception:
        return 20.0


def _dprint(*args, **kwargs):
    """诊断日志：转发到 neuro_server.dprint（统一落 logs/backend_diag.log）。

    【2026-11-15 修】这里原来直接调了一个本模块【从未定义】的 `dprint`——
    每次视觉蒸馏走到"会话关键词"那行就抛 NameError，被外层 except 吞掉后
    报 `distill_write_error`（真机日志里每 5 次观察就刷一条）。
    不能模块级 import neuro_server（会循环导入），所以在调用时惰性取。
    """
    try:
        import neuro_server as _ns
        _ns.dprint(*args, **kwargs)
    except Exception:
        pass


def _cfg_distill(key: str, default):
    """读取视觉记忆蒸馏配置（config.json → vision.free.distill 段）。"""
    try:
        d = ((_cfg_dict().get("vision") or {}).get("free") or {}).get("distill") or {}
        return d.get(key, default)
    except Exception:
        return default


def _journal_path() -> str:
    """视觉观察流水账（持久记录："就算我不说话，它也记录下来"）。

    2026-12-19：归位到 memory/state/vision_journal.jsonl，不再和长期记忆混放。
    """
    try:
        import memory_system as _ms
        return _ms.state_path("vision_journal.jsonl", for_write=True)
    except Exception:
        here = os.path.dirname(os.path.abspath(__file__))
        return os.path.join(here, "..", "memory", "state", "vision_journal.jsonl")


#: 蒸馏提示词：把一段客观观察凝成"她自己的私人笔记"（英文第一人称，
#: 与 memories.json 现有条目语言一致；theme 标签沿用中文约定）。
#: 【2026-11-07 重要性闸门】用户需求："零碎的画面不记也没关系；但连贯的工程
#: 或重要信息要记"。所以先让模型分类，只有重要/连贯才落记忆；
#: 顺带产出关键词（# keywords: ...），供当前对话检索调用。
_DISTILL_SYSTEM_PROMPT = (
    "You are Neuro, a desktop pet, writing private notes about cmd based on "
    "what your eyes saw on his screen. Below are objective captions of his "
    "screen activity (oldest first). Decide what is worth remembering, then "
    "condense it. Rules:\n"
    "1. First person, English, each memory on its own line starting with '- '. "
    "NEVER start with 'He'/'She'/'They' - always 'I ...' or 'cmd ...'. "
    "ONE short sentence, at most 20 words; never a long description.\n"
    "2. IMPORTANT (always remember, importance 6): a coherent ongoing project "
    "or task - coding a feature, writing a paper, designing an engine, a "
    "multi-step workflow he keeps returning to, milestones reached.\n"
    "3. ORDINARY (remember only briefly, importance 3): a single window, one "
    "short action, watching a video, reading one page - forgettable unless it "
    "recurs.\n"
    "4. TRIVIAL / noise: switching windows, a momentary glance, console "
    "output, the pet's own overlay. Output nothing for these - they are "
    "forgotten.\n"
    "5. Do NOT invent anything the captions do not mention.\n"
    "6. After the '- ' lines, output ONE more line: '# keywords: w1, w2, w3' "
    "with 3-6 short keywords capturing what he is working on (for later "
    "recall). If you output nothing (all trivial), skip this line too.\n"
    "7. Output ONLY the '- ' lines and the '# keywords:' line, nothing else."
)


# 兼容旧代码里可能引用的模块级常量（诊断面板等）
SPEAK_MIN_INTERVAL_S = _speak_min_interval_s()
SPEAK_MAX_AGE_S = _speak_max_age_s()
#: 两条观察的相似度超过这个值就认为是"重复描述"（合并计数）
OBS_DUP_SIM = float(_cfg_free("observation_dup_similarity", 0.82) or 0.82)
#: 连续多少秒内的观察算"同一件事"
OBS_DUP_WINDOW_S = float(_cfg_free("observation_dup_window_s", 90) or 90)

#: 送给视觉模型的指令 —— 要求【客观、简短、英文】。
# 为什么是英文：项目的对话语言是英文（config.language.reply=en），
# 观察文本要交给 DeepSeek 转人设台词，直接给英文能省一次翻译且避免
# "模型把中文观察原样念出来"的串味问题。
# 为什么强调 "only what you can actually see"：视觉模型面对模糊截图
# 很容易脑补（"用户正在写代码"——其实只是打开了编辑器）。宁可少说。
#: 【2026-12-04 双光标视觉自判】让她用眼睛认出自己的鼠标，而不是读坐标数字。
#: 粉色箭头 = Neuro 自己的光标；白色箭头 = cmd 的光标。两者可同时移动。
#: 常规描述里不提它们（太吵），但被问到"你的鼠标在哪"时必须找粉色箭头。
_CURSOR_VISION_RULE = (
    " There may be TWO mouse pointers in the picture: a small bright-pink arrow "
    "is YOUR OWN cursor (Neuro's), and the ordinary white arrow is cmd's cursor. "
    "They are separate pointers and can move at the same time. Never mention them "
    "in ordinary captions, but when asked where YOUR cursor is, look for the pink "
    "arrow and say what it is pointing at or touching."
)

#: 【被问到时用】cmd 明确要求读屏幕 → 客观、可读文字、报错都要能答出来。
#: 这套保留"转录文字"的能力，不能因为主动注视太吵就把它砍掉。
_VISION_SYSTEM_PROMPT = (
    "You are the eyes of a desktop pet. You are given a screenshot of the user's screen. "
    "Describe ONLY what is objectively visible, in 1-2 short English sentences. "
    "Mention the active application/window, and the concrete content (file names, page titles, "
    "text that is actually legible, dialogs, errors, whether a video is playing). "
    "Do NOT guess the user's intent, do NOT give advice, do NOT use markdown, "
    "do NOT say 'the screenshot shows'. If the screen is a plain desktop or you cannot "
    "make out anything meaningful, reply exactly: nothing notable."
) + _CURSOR_VISION_RULE

#: 【主动注视时用】她自己一直在看，没有提问。这时她的"眼睛"关注的应是
#: cmd 正在做的事，而不是屏幕上滚过的任何字符 —— 否则她会把自己的启动
#: 日志、GPU 报错当成"你正在看的内容"念出来（用户反馈的两句就是这么来的）。
_VISION_PROACTIVE_PROMPT = (
    "You are the eyes of a desktop pet, quietly watching cmd's screen while he works. "
    "Describe what he is DOING, in 1-2 short English sentences: the application in "
    "front of him and the activity in it (reading a page, watching a video, writing "
    "code, playing a game, chatting with someone). Name a title or filename only when "
    "it is the subject of that activity. "
    "Go one level deeper than 'editing a file': say what the activity actually is - "
    "scrolling through a document, typing a new paragraph, reading a section, "
    "switching between windows, dragging a selection, filling a form. "
    "If the same document stays open, describe the CHANGE or the current action "
    "rather than repeating that the document is open. "
    "Your subject is his activity, not the characters printed in utility windows. "
    "Console output, log lines, error dumps, driver warnings, launch scripts, and "
    "the pet's own overlay are background, never his activity - they belong to the "
    "pet's own process. If a console, terminal, log or launcher window fills or "
    "dominates the screen, that is an idle screen: reply exactly: nothing notable. "
    "There is a window titled 'Neuro Chat Room' (or starting with 'Neuro Chat'): "
    "that is YOUR OWN room - your own chat room with cmd, it belongs to the pet's "
    "own process. When he is using it, that is the two of you talking, not his "
    "work; treat it as background of your own, never report its content back "
    "as his activity. Do NOT recite or echo anything written inside it. "
    "Do NOT guess his intent, do NOT give advice, do NOT use markdown, do NOT say "
    "'the screenshot shows'. If the screen is a plain desktop, idle, or you cannot "
    "make out anything meaningful, reply exactly: nothing notable."
) + _CURSOR_VISION_RULE

#: 被问到时用的指令（与主动观察区分：要直接回答问题）
_VISION_ASK_SUFFIX = (
    "\n\nNow answer this specific question about the screenshot, in English, "
    "in one short sentence, based only on what you can actually see:\n"
)


def _similar(a: str, b: str) -> float:
    """两段文本的相似度（词集合 Jaccard）。用于判断"是不是同一件事"。"""
    ta = set((a or "").lower().split())
    tb = set((b or "").lower().split())
    if not ta or not tb:
        return 0.0
    inter = len(ta & tb)
    union = len(ta | tb)
    return inter / union if union else 0.0


def _frame_diff_ratio(prev_sig, cur_sig) -> float:
    """两帧缩略图的"变化比例"，0~1。越大表示画面变得越多。

    【为什么用灰度缩略图而不是原始字节哈希】
    哈希只能判断"字节完全相同"，而 JPEG 是有损编码 —— 同一静态画面
    每次编码出来的字节都可能不同，哈希会判成"变了" → 白烧一次 API。
    所以先缩到 32x32 灰度再比对平均绝对差，既抗编码噪声又便宜
    （一帧 2~5ms，比一次网络请求便宜三个数量级）。
    """
    if prev_sig is None or cur_sig is None:
        return 1.0
    if not (_HAS_NUMPY and _HAS_PIL):
        return 1.0
    if prev_sig.shape != cur_sig.shape:
        return 1.0
    return float(np.abs(cur_sig.astype(np.int16) - prev_sig.astype(np.int16)).mean() / 255.0)


def _frame_signature(jpeg_bytes: bytes):
    """把一帧 JPEG 压成 32x32 灰度数组（变化检测用的"指纹"）。"""
    if not (_HAS_PIL and _HAS_NUMPY) or not jpeg_bytes:
        return None
    try:
        img = Image.open(io.BytesIO(jpeg_bytes)).convert("L").resize((32, 32))
        return np.asarray(img, dtype=np.uint8)
    except Exception:
        return None


def _downscale_jpeg(jpeg_bytes: bytes, max_side: int = 0) -> bytes:
    """上传前把截图压到 max_side 以内，减小上传字节与模型推理耗时。

    只用于发送给视觉 API 的画面；变化检测仍用原始帧的 32x32 灰度指纹，
    不受这里影响。PIL 不可用时原样返回（宁可慢，不截断）。
    max_side <= 0 时取配置 downscale_max_side（默认 1024，原来 768——
    用户报"看不清钟表数字"，768px 下小字直接糊掉）。
    提问式观察（ask/verify）可传更大值走高清路径。
    """
    if not (_HAS_PIL and jpeg_bytes):
        return jpeg_bytes
    if max_side <= 0:
        try:
            _cfg_max = int(_cfg_free("downscale_max_side", 1024) or 1024)
            max_side = max(256, min(2048, _cfg_max))
        except Exception:
            max_side = 1024
    else:
        max_side = max(256, min(2048, max_side))
    try:
        img = Image.open(io.BytesIO(jpeg_bytes))
        w, h = img.size
        longest = max(w, h)
        if longest <= max_side:
            return jpeg_bytes
        ratio = max_side / float(longest)
        nw, nh = max(1, int(round(w * ratio))), max(1, int(round(h * ratio)))
        img = img.resize((nw, nh), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85)
        return buf.getvalue()
    except Exception:
        return jpeg_bytes


def _jpeg_to_data_url(jpeg_bytes: bytes, max_side: int = 0) -> str:
    """JPEG 字节 → OpenAI 兼容的 base64 data URL（上传前先降分辨率）。
    max_side <= 0 用配置默认值；提问式观察传 2048 走高清。"""
    jpeg_bytes = _downscale_jpeg(jpeg_bytes, max_side=max_side)
    b64 = base64.b64encode(jpeg_bytes).decode("ascii")
    return "data:image/jpeg;base64," + b64


class Observation:
    """一条视觉观察。"""

    __slots__ = ("text", "at", "source", "count")

    def __init__(self, text: str, at: float, source: str = "proactive", count: int = 1):
        self.text = text
        self.at = at
        self.source = source      # proactive=她自己看到变化的 / asked=被问出来的
        self.count = count        # 同一件事被重复描述的次数

    def to_dict(self) -> dict:
        return {"text": self.text, "at": self.at, "source": self.source,
                "count": self.count}


class VisionManager:
    """连续视觉理解 + 视觉观察的上下文管理（免费 HTTP 视觉 API）。"""

    def __init__(self, on_speech: Optional[Callable[[str, dict], None]] = None,
                 on_status: Optional[Callable[[dict], None]] = None):
        """
        on_speech(text, meta): 需要让 Neuro 开口时调用。
            text = 视觉模型观察到的事实（英文）
            meta = {"source": "proactive"/"asked", "at": 时间戳}
        on_status(evt): 状态变化（收到帧/跳过/调用成功失败/错误），用于前端与诊断。
        """
        self.on_speech = on_speech
        self.on_status = on_status

        self._running = False
        self._inflight = False          # 是否正有一次视觉 API 调用在飞
        self._pending_frame: Optional[bytes] = None  # inflight 期间收到的最新变化帧（观察完立即补看）
        self._tasks: set = set()        # 在飞的调用任务（便于关停时取消）

        # 视觉观察历史
        self.observations: list = []

        # 帧统计
        self._frame_index = 0
        self._frame_seq = 0             # 真正【送去理解】的帧数（neuro_server 会读它）
        self._frames_skipped = 0        # 被变化检测/间隔过滤掉的帧数
        self._last_frame_at = 0.0
        self._last_call_at = 0.0        # 上一次真正调视觉 API 的时间
        self._last_sig = None           # 上一次【送出去的】帧的指纹（变化检测基准）
        # 【2026-11-30】最近一次"值得观察"的像素差比例。
        # 好奇心的"触发等级"要用它判断"改动有多大"—— 以前这个值算完就扔了。
        self._last_ratio = 0.0
        # 【2026-11-07】_last_spoke_at 已删除：开口时机交给模型的好奇心，
        # "距上次开口"的记账移到 neuro_server 的 worker（广播时刻记账）。
        self._last_error = ""
        self._calls_ok = 0
        self._calls_fail = 0
        self._latest_jpeg: Optional[bytes] = None   # 最近一帧（ask() 用）

        # ── 视觉记忆（用户原话："就算我不说话，它会直接识别我在电脑做的操作，
        #    并且记录下来，进入上下文，进行一个总结概括，这个也加入记忆机制。"）
        self._journal_pending: list = []    # 自上次蒸馏以来的 (ts, text)，内存增量
        self._last_distill_at = 0.0         # 上次蒸馏时间
        self._distill_inflight = False      # 蒸馏任务去重

        # 【2026-11-07 会话内关键词记忆】当前对话内提炼的关键词。
        # 只在内存里，退出时清空、不落盘 —— 用户需求："退出时这段记忆
        # 未必保留，但当前对话中会被提炼成关键词可调用"。
        self._keywords: list = []

        self._t0 = time.time()
        self.enabled = bool(_cfg_free("enabled", False))
        self.autopush = bool(_cfg_free("auto_push_frames", True))
        self.fps = float(_cfg_free("fps", 1.0) or 1.0)
        self.max_observations = int(_cfg_free("max_observations", MAX_OBSERVATIONS) or MAX_OBSERVATIONS)

    # ── 状态 ────────────────────────────────────────────────────────────

    @property
    def api_key(self) -> str:
        """当前生效的视觉 API key（config 优先，环境变量兜底）。

        【为什么不写死】配置里保持空字符串，由用户自己填。
        环境变量兜底是为了让"临时换 key 排查"不用改配置文件。
        """
        return (str(_cfg_free("api_key", "") or "").strip()
                or os.environ.get("ZHIPUAI_API_KEY", "")
                or os.environ.get("NEURO_VISION_FREE_KEY", ""))

    @property
    def active(self) -> bool:
        """视觉链路是否可用（已启用 + 有 key）。

        【为什么不再要求 session 对象】
        改造前是长连接会话（WebSocket），必须"连上了"才算 active。
        现在是无连接状态的 HTTP 调用，"能不能用"= 配置齐全，与是否正在
        调用无关 —— 常开注视的语义正是"随时可以看"。
        """
        # 文字引擎不需要视觉 API key（图都不发），只要大脑配好就行
        return bool(self._running and self.enabled
                    and (self.api_key or _vision_engine() == "screen_text"))

    def status(self) -> dict:
        return {
            "enabled": self.enabled,
            "running": self._running,
            "connected": self.active,        # 兼容旧字段名：语义变为"链路可用"
            "autopush": self.autopush,
            "fps": self.fps,
            "frames": self._frame_seq,
            "frames_seen": self._frame_index,
            "frames_skipped": self._frames_skipped,
            "calls_ok": self._calls_ok,
            "calls_fail": self._calls_fail,
            "observations": len(self.observations),
            "has_key": bool(self.api_key),
            "min_interval_s": float(_cfg_free("min_interval_s", 6) or 6),
            "change_threshold": float(_cfg_free("change_threshold", 0.06) or 0.06),
            "last_error": self._last_error,
            "model": _cfg_free("model", "glm-4.6v-flash"),
        }

    def _emit_status(self, **kw):
        if self.on_status:
            try:
                self.on_status(kw)
            except Exception:
                pass

    # ── 启停 ────────────────────────────────────────────────────────────

    async def start(self) -> bool:
        """"启动"连续注视。失败返回 False（不抛异常 —— 视觉是可选能力）。

        【为什么这里几乎什么都不做】
        旧实现的 start() 是"建立长连接会话"，要握手、要超时、
        要处理断线重连 —— 那是一整套会话生命周期。
        新实现是 HTTP 调用：没有会话可建。start() 只做配置体检，
        真正的"看"发生在帧到来时（push_frame）。
        保留这个方法是为了让 neuro_server 的 /v1/vision/start 端点
        与 lifespan 收尾逻辑不用改。
        """
        self.enabled = bool(_cfg_free("enabled", False))
        if not self.enabled:
            self._emit_status(state="disabled")
            return False
        if not self.api_key and _vision_engine() != "screen_text":
            self._emit_status(
                state="no_key",
                message="未配置免费视觉 API Key（config.json → vision.free.api_key，"
                        "或环境变量 ZHIPUAI_API_KEY）",
            )
            return False
        self._running = True
        self.enabled = True
        self.autopush = bool(_cfg_free("auto_push_frames", True))
        self.fps = float(_cfg_free("fps", 1.0) or 1.0)
        self.max_observations = int(_cfg_free("max_observations", MAX_OBSERVATIONS) or MAX_OBSERVATIONS)
        self._emit_status(state="connected",
                          model=_cfg_free("model", "glm-4.6v-flash"))
        return True

    async def stop(self):
        """停止注视并取消在飞的调用。"""
        self._running = False
        for t in list(self._tasks):
            try:
                t.cancel()
            except Exception:
                pass
        self._tasks.clear()
        self._inflight = False
        self._emit_status(state="stopped")

    # ── 帧入口（连续注视的核心）─────────────────────────────────────────

    async def push_frame(self, jpeg_bytes: bytes) -> bool:
        """推一帧。返回是否【真正送去了视觉理解】。

        【这一帧要走的三道闸】（顺序即成本，从便宜到贵）
          ① 链路可用？没有 key / 未启动 → 收下但不看
          ② 变化检测：和上一帧比，像素差比例 < change_threshold → 跳过
             注意比对基准是【上一次送出去的帧】，不是上一帧 ——
             否则缓慢变化的画面（视频）会被判定为"每帧只变一点点"而永远不触发。
          ③ 最小调用间隔：距上次真正调用不足 min_interval_s → 跳过
             （即使画面真的在变，也不该每秒烧一次额度）
        """
        if not self.active:
            return False
        if not jpeg_bytes:
            return False

        self._frame_index += 1
        self._last_frame_at = time.time()
        self._latest_jpeg = jpeg_bytes       # 给 ask() 用（"现在屏幕上是什么"）

        # 【2026-11-08 定时蒸馏保险】蒸馏只在 _observe（有新观察）时触发，
        # 用户安静期（画面静止、无新观察）pending 会一直攒着不蒸馏 ——
        # "前 5 分钟做过什么"因此进不了记忆库。这里蹭帧心跳：距上次蒸馏
        # 超过 distill.interval_s 且有积压 → 主动触发一次（_distill_inflight
        # 去重、失败保留 pending，都是既有语义）。
        try:
            if self._journal_pending and not self._distill_inflight:
                _iv = float(_cfg_distill("interval_s", 300) or 300)
                if time.time() - self._last_distill_at >= _iv:
                    self._emit_status(state="distill_timer",
                                      wait=round(time.time() - self._last_distill_at, 0))
                    self._maybe_distill()
        except Exception:
            pass

        if not self.autopush:
            return False

        # ── ② 变化检测 ──
        sig = _frame_signature(jpeg_bytes)
        threshold = float(_cfg_free("change_threshold", 0.06) or 0.06)
        ratio = _frame_diff_ratio(self._last_sig, sig)
        if self._last_sig is not None and ratio < threshold:
            self._frames_skipped += 1
            return False

        # ── ③ 最小调用间隔 ──
        min_interval = float(_cfg_free("min_interval_s", 6) or 6)
        now = time.time()
        if self._last_call_at and (now - self._last_call_at) < min_interval:
            self._frames_skipped += 1
            self._emit_status(state="throttled",
                              wait=round(min_interval - (now - self._last_call_at), 2))
            return False

        # 还有一次调用在飞 → 这一帧不丢弃，缓存为"待补看"的最新帧。
        # 【2026-11-15 延迟修复】旧版这里直接 return False 丢弃，导致慢请求期间
        # （视觉 API 慢/主通道失败等 fallback，单次可耗 15~30s）画面全盲：
        # _inflight 一直 True，前端持续推的新帧全被扔，等这次观察终于完成时
        # 基准已经落后半分钟，用户感知就是"视觉延迟近一分钟"。
        # 现在改成：记下最新一帧，等当前观察一结束就立刻用最新画面补看一次，
        # 这样慢请求期间的画面变化不会被丢掉，下一轮很快跟上。
        if self._inflight:
            self._frames_skipped += 1
            self._pending_frame = jpeg_bytes
            return False

        # 通过全部闸门 → 记住这帧作为下一次比对的基准，然后异步调用
        self._last_sig = sig
        self._last_call_at = now
        self._frame_seq += 1
        self._last_ratio = float(ratio or 0.0)
        self._emit_status(state="observing", ratio=round(ratio, 4),
                          frames=self._frame_seq)
        self._spawn(self._observe(jpeg_bytes, ratio=float(ratio or 0.0)))
        return True

    async def _observe(self, jpeg_bytes: bytes, _catchup=False, ratio: float = 0.0):
        """对一帧做一次视觉理解，并把结果作为 proactive 观察上报。"""
        self._inflight = True
        try:
            # 【2026-11-15 元认知修复 · 延迟】旧版 to_thread 无 wait_for，
            # 主通道 8s 超时后再串行试 fallback 又 8s → 单次观察最坏 16s
            # 占着 _inflight，期间前端帧全丢。给整次观察一个总预算。
            _vis_timeout = float(_cfg_free("api_timeout_s", 8) or 8)
            text = await asyncio.wait_for(
                asyncio.to_thread(self._call_vision_api, jpeg_bytes, None),
                timeout=_vis_timeout + 2.0)
            if not text:
                return
            text = text.strip()
            # 模型明确说"没什么值得说的"→ 不入队、不触发台词。
            # 这是控制噪音的关键：没有这一条，"盯着不动的窗口"会反复产出
            # "屏幕上是一个编辑器"这种废话，用户会觉得她很吵。
            if _is_nothing_notable(text):
                self._emit_status(state="nothing_notable")
                return
            # 【2026-11-07 好奇心层】"看见"和"开口"的分工：
            #   · 观察始终进上下文（她一直知道屏幕上有什么，用户问起答得出来）
            #   · 每条新观察都触发一次【好奇检查】—— 开口与否由嘴模型决定
            #     （感兴趣就说，包括寻常内容；不感兴趣回 silent）。
            #     旧版在这里用 45s 冷却拦截，等于"她没有机会感到好奇"，
            #     用户否决（"频率这个东西太硬性"）。
            #   · 同时持久记录（流水账）+ 检查是否该蒸馏进记忆。
            #     冷却的防撞职责（TTS 叠音）移到 worker 侧。
            is_new = self._add_observation(text, source="proactive")
            if is_new:
                self._record_activity(text)
                if self.on_speech:
                    try:
                        # 【2026-11-30】把"这一帧变动有多大"一起交出去：
                        # 好奇心的触发等级靠它判断"他是不是正在做大改动"。
                        self.on_speech(text, {
                            "source": "proactive",
                            "at": time.time(),
                            "ratio": float(ratio or self._last_ratio or 0.0),
                            "change_threshold": float(_cfg_free("change_threshold", 0.06) or 0.06),
                        })
                    except Exception as e:
                        self._emit_status(state="error", message=str(e))
                self._maybe_distill()
        except Exception as e:
            self._last_error = str(e)
            self._emit_status(state="observe_error", message=str(e))
        finally:
            self._inflight = False
            # 【2026-11-15 延迟修复】观察结束时若有积压的最新帧，补看一次，
            # 把慢请求期间错过的最新画面追回来（见 push_frame 的 _pending_frame）。
            # 【2026-11-15 元认知修复】旧版直接 _spawn(self._observe(pending))，
            # 绕过 push_frame 的变化检测 + min_interval_s 节流 → 只要画面持续
            # 变化且 API 偏慢，就形成 A→补B→补C… 无限补看链（每跳都真实调
            # 视觉 API），QPS/额度被打爆、延迟不降反升。现在：
            #   ① 最多补一次（_catchup 不再往下补）
            #   ② 必须过了 min_interval_s 才补（尊重节流）
            #   ③ stop() 之后不补（避免关停瞬间留孤儿任务）
            pending = self._pending_frame
            self._pending_frame = None
            if pending and not _catchup and self._running:
                _gap = float(_cfg_free("min_interval_s", 1.0) or 1.0)
                if (time.time() - (self._last_call_at or 0.0)) >= _gap:
                    self._spawn(self._observe(pending, _catchup=True,
                                              ratio=float(self._last_ratio or 0.0)))

    async def ask(self, question: str, timeout: float = 25.0) -> str:
        """针对最近一帧提问，返回视觉模型的回答文本。

        【为什么还能被"提示词"触发】
        用户的诉求是"不要只在被问时才看"，不是"不能问"。
        常开注视负责"她自己看得见"，ask() 负责"用户明确要求她细看某个东西"
        （例如"屏幕右下角那个数字是多少"—— 这种精度要求超出常规观察）。
        【超时策略】宁可超时返回空串，也不要卡死调用方。
        这里用 asyncio.wait_for 包住线程化调用，超时后线程仍会跑完但结果被丢弃。
        """
        if not self.active:
            return ""
        frame = self._latest_jpeg
        if not frame:
            return ""
        q = (question or "").strip() or "What is on the screen?"
        try:
            # 【2026-12-05 提问式观察走高清】用户明确要求细看（"几点几分几秒"），
            # 默认 768px/1024px 下小字糊掉。传 2048 = 不缩放（原图直发），
            # 让 VLM 看到最清晰的画面 + OCR 文字融合双保险。
            text = await asyncio.wait_for(
                asyncio.to_thread(self._call_vision_api, frame, q, max_side=2048),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            self._emit_status(state="ask_timeout")
            return ""
        except Exception as e:
            self._emit_status(state="ask_error", message=str(e))
            return ""
        text = (text or "").strip()
        if text and not _is_nothing_notable(text):
            self._add_observation(text, source="asked")
            return text
        return ""

    async def verify_cursor(self, x: int, y: int, timeout: float = 25.0) -> dict:
        """鼠标操作前/后的【视觉校验】：确认坐标 (x,y) 处的画面内容。

        【为什么需要它 —— 用户原话："我希望他操作鼠标的时候，视觉能力
        鼠标到底在不在他要操作的那个位置上"】
        PowerShell 的 GetCursorPos 闭环只校验"光标【物理上】落在哪"，管不了
        "目标坐标处【画面上】到底是不是模型以为的那个按钮/输入框"。
        GLM-4V-Flash 能读屏幕文字，正好补上这一层：
        移动/点击前问一句，视觉模型回答 (x,y) 处是什么（按钮/输入框/空白/文字），
        如果明显不是目标（空白桌面 / 无关区域），前端可以不执行或提示纠正。

        【坐标系】截图与屏幕逻辑像素同源（vision-pump 已统一），
        (x,y) 直接按屏幕坐标问即可，视觉模型看的是整张截图。
        """
        if not self.active:
            return {"ok": False, "reason": "vision_inactive"}
        frame = self._latest_jpeg
        if not frame:
            return {"ok": False, "reason": "no_frame"}
        q = (
            f"In this screenshot, what is located at or near the pixel coordinate "
            f"({int(x)},{int(y)})? Name the concrete UI element or text there "
            f"(button label, input box, window title, icon, blank desktop...). "
            f"If it is blank/empty desktop or nothing meaningful, reply exactly: blank."
        )
        try:
            text = await asyncio.wait_for(
                asyncio.to_thread(self._call_vision_api, frame, q, max_side=2048),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            return {"ok": False, "reason": "timeout"}
        except Exception as e:
            return {"ok": False, "reason": "error", "detail": str(e)}
        text = (text or "").strip()
        if not text:
            return {"ok": False, "reason": "empty"}
        return {"ok": True, "text": text}

    async def locate_cursor(self, timeout: float = 8.0) -> dict:
        """【视觉自判】让眼睛自己找出"我的粉色鼠标在哪儿"。

        用户明确要求：不要把坐标数字喂给语言模型，要像人一样【看见】鼠标。
        所以这里发一帧屏幕给视觉模型，问它粉色箭头在哪、指着什么；
        返回语义描述（给 LLM 用）和可选的结构化坐标（只给执行层校准用）。
        看不清就明确 unknown，绝不编。
        """
        if not self.active:
            return {"ok": False, "reason": "vision_inactive"}
        frame = self._latest_jpeg
        if not frame:
            return {"ok": False, "reason": "no_frame"}
        q = (
            "Look at the screenshot. There is ONE shared mouse pointer (a small arrow). "
            "Where is the mouse pointer right now? "
            "First say in a few words what it is pointing at or touching. Then, if you can "
            "estimate it, add on a new line exactly: X=<0..1000> Y=<0..1000> using "
            "0-1000 normalized coordinates (left/top = 0, right/bottom = 1000). "
            "If you cannot see any mouse pointer, reply exactly: unknown."
        )
        try:
            text = await asyncio.wait_for(
                asyncio.to_thread(self._call_vision_api, frame, q, max_side=2048),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            return {"ok": False, "reason": "timeout"}
        except Exception as e:
            return {"ok": False, "reason": "error", "detail": str(e)}
        text = (text or "").strip()
        if not text or "unknown" in text.lower():
            return {"ok": False, "reason": "not_visible", "text": text}
        desc = text
        xy = None
        m = re.search(r"X\s*[=:]\s*(\d{1,4})\s*[,; ]\s*Y\s*[=:]\s*(\d{1,4})", text, re.I)
        if not m:
            m = re.search(r"\b(\d{1,4})\s*[, ]\s*(\d{1,4})\b", text)
        if m:
            try:
                nx, ny = int(m.group(1)), int(m.group(2))
                if 0 <= nx <= 1000 and 0 <= ny <= 1000:
                    xy = (nx, ny)
                    desc = re.sub(r"X\s*[=:].*$", "", text, flags=re.I | re.S).strip() or desc
            except ValueError:
                xy = None
        return {"ok": True, "text": desc, "normalized": xy}

    async def verify_ime(self, timeout: float = 25.0) -> dict:
        """【2026-11-07 输入法视觉校准】确认当前系统输入法是中文还是英文。

        【用户原话："他不懂得中英文切换，就是只需要按 shift 就可以切换了，
        需要通过视觉来校准，目前是中文还是英文。"】
        用于 type_text 的 im:'shift_en'：打英文前先让视觉模型看整屏，
        判断输入法状态栏（任务栏右下角语言栏 / 候选窗 / 输入法指示器）
        当前是中文（拼音/五笔/zh）还是英文（EN/ENG/A）。
        视觉看不清时返回 {"ok": False, "reason": "ambiguous"}，由调用方
        决定"保守起见按一次 Shift"。
        """
        if not self.active:
            return {"ok": False, "reason": "vision_inactive"}
        frame = self._latest_jpeg
        if not frame:
            return {"ok": False, "reason": "no_frame"}
        q = (
            "Look at the whole screenshot. What is the CURRENT INPUT METHOD "
            "(IME) state of this Windows system? Look at the language bar / "
            "taskbar tray indicator (usually bottom-right), any IME popup, or "
            "the status icon. Reply with ONE of exactly: 'chinese' / 'english' / "
            "'unknown'. Base it ONLY on what is actually visible - a '中' or "
            "'拼' or Chinese candidate window means chinese; 'EN' or 'ENG' or "
            "'A' means english. If you cannot tell, reply: unknown."
        )
        try:
            text = await asyncio.wait_for(
                asyncio.to_thread(self._call_vision_api, frame, q, max_side=2048),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            return {"ok": False, "reason": "timeout"}
        except Exception as e:
            return {"ok": False, "reason": "error", "detail": str(e)}
        text = (text or "").strip().lower()
        if not text:
            return {"ok": False, "reason": "empty"}
        if "chinese" in text or "中文" in text or "拼音" in text or "中" == text:
            return {"ok": True, "ime": "chinese", "text": text}
        if "english" in text or "英文" in text or text.startswith("en"):
            return {"ok": True, "ime": "english", "text": text}
        return {"ok": False, "reason": "ambiguous", "text": text}

    # ── 免费视觉 API 调用 ───────────────────────────────────────────────

    def _call_vision_api(self, jpeg_bytes: bytes, question: Optional[str],
                         max_side: int = 0) -> str:
        """同步调用免费视觉理解 API（在工作线程里跑，不阻塞事件循环）。

        【鉴权与协议】OpenAI 兼容：POST {api_url} body={"model","messages",...}
        Authorization: Bearer <key>；图片走 image_url + base64 data URL。
        GLM-4V-Flash 与备选 Qwen3-VL 都吃这套协议，所以换供应商只改配置。

        【失败降级链】主通道报错 → 试一次 fallback（若配置了）→ 都失败返回 ""。
        返回 "" 而不是抛异常，是因为调用方（观察/提问）都按"没看到"处理，
        视觉失败绝不能让对话报错。
        """
        primary = {
            "api_url": (_cfg_free("api_url", "") or "").strip(),
            "api_key": self.api_key,
            "model": (_cfg_free("model", "glm-4.6v-flash") or "glm-4.6v-flash").strip(),
        }
        # 【2026-11-29】文字引擎：不发图，抽屏幕文本交给大脑
        if _vision_engine() == "screen_text":
            return self._observe_by_text(question)

        text, err = self._post_vision(primary, jpeg_bytes, question, max_side=max_side)
        if text:
            self._calls_ok += 1
            self._last_error = ""
            return text

        fb = _cfg_fallback()
        fb_url = str(fb.get("api_url") or "").strip()
        fb_key = str(fb.get("api_key") or "").strip() or os.environ.get("SILICONFLOW_API_KEY", "")
        if fb_url and fb_key:
            fb_cfg = {"api_url": fb_url, "api_key": fb_key,
                      "model": str(fb.get("model") or "Qwen/Qwen3-VL-8B-Instruct")}
            text, err2 = self._post_vision(fb_cfg, jpeg_bytes, question, max_side=max_side)
            if text:
                self._calls_ok += 1
                self._emit_status(state="fallback_ok")
                self._last_error = ""
                return text
            err = f"{err} | fallback: {err2}"

        # 【2026-11-29 双通道】图这条路彻底失败（无 key / 超时 / 限流 / 免费额度用尽）
        # → 退到文字通道。她没有"看不见"这种状态，只有"看得粗一点"。
        if _vision_engine() == "hybrid":
            txt = self._observe_by_text(question)
            if txt:
                self._calls_ok += 1
                self._last_error = ""
                _dprint(f"[vision] 视觉失败，文字通道顶上: {txt[:50]}", flush=True)
                return txt

        self._calls_fail += 1
        self._last_error = err or "unknown"
        self._emit_status(state="vision_error", message=self._last_error)
        return ""

    def _observe_by_text(self, question: Optional[str]) -> str:
        """文字引擎：抽屏幕文本 → 让文本大脑说一句"他在干什么"。

        【为什么不发图】见 _vision_engine 的注释。
        返回 "" 表示这一帧没读到可用信息（不认识的应用 / 空桌面），
        调用方按"没看到"处理，不要编造。
        """
        try:
            import screen_reader
        except Exception as e:
            _dprint(f"[vision] screen_reader 不可用: {e}", flush=True)
            return ""
        try:
            obs = screen_reader.observe()
        except Exception as e:
            _dprint(f"[vision] 屏幕抽取失败: {e}", flush=True)
            return ""
        payload_text = screen_reader.to_sentence_prompt(obs)
        if not payload_text:
            return ""

        # 大脑用 llm 段（DeepSeek 或已切成本地模型），密钥走 secret_store 统一解析
        try:
            import secret_store
            cfg = secret_store.load_config()
        except Exception:
            cfg = {}
        llm = (cfg.get("llm") or {})
        url = str(llm.get("upstream_url") or "").rstrip("/")
        key = str(llm.get("api_key") or "").strip() or os.environ.get("NEURO_LLM_KEY", "")
        model = str(llm.get("model") or "").strip()
        if not url or not key or not model:
            _dprint("[vision/text] 大脑未配置（llm.upstream_url/api_key/model），跳过", flush=True)
            return ""

        if not question:
            sys_p = _VISION_PROACTIVE_PROMPT
        else:
            sys_p = _VISION_SYSTEM_PROMPT + " " + _VISION_ASK_SUFFIX + str(question)
        sys_p += ("\n\nNOTE: you get NO picture this time. What follows is text extracted from "
                  "his screen by accessibility APIs: the foreground program, the window title, "
                  "and the visible text inside it. Judge the activity from that. Empty or odd "
                  "strings are UI chrome (menus, buttons, tab labels) - ignore them.")

        body = {
            "model": model,
            "messages": [
                {"role": "system", "content": sys_p},
                {"role": "user", "content": payload_text},
            ],
            "stream": False,
            "max_tokens": int(_cfg_free("max_tokens", 256) or 256),
            "temperature": 0.2,
            # 【必须显式关思考】deepseek-flash 默认开 thinking，
            # 160 的预算会被推理烧光 → content 空串（实测就是这样，返回了空）。
            # 视觉旁白只要一句话，不需要它思考。
            "thinking": {"type": "disabled"},
        }
        req = urllib.request.Request(
            url + "/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {key}"},
            method="POST",
        )
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=float(_cfg_free("api_timeout_s", 8) or 8)) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            self._calls_fail += 1
            self._last_error = f"{type(e).__name__}: {e}"
            _dprint(f"[vision/text] 大脑调用失败: {e}", flush=True)
            return ""
        msg = ((data.get("choices") or [{}])[0].get("message") or {})
        content = (msg.get("content") or "").strip()
        if content:
            self._calls_ok += 1
            self._last_error = ""
            _dprint(f"[vision/text] {obs.get('process')} → {content[:60]} ({time.time()-t0:.2f}s)",
                    flush=True)
        return content

    def _post_vision(self, cfg: dict, jpeg_bytes: bytes, question: Optional[str],
                     max_side: int = 0):
        """真正发一次 HTTP 请求。返回 (text, error)。
        max_side <= 0 用配置默认分辨率；提问式观察传 2048 走高清。"""
        url = cfg.get("api_url") or ""
        key = cfg.get("api_key") or ""
        model = cfg.get("model") or ""
        if not url or not key:
            return "", "missing api_url/api_key"

        # 主动注视（question 为空）用"看他在做什么"那套；被问到时用能读文字
        # 的那套 + 具体问题。两条链路互不干扰。
        user_text = (
            _VISION_PROACTIVE_PROMPT if not question else
            _VISION_SYSTEM_PROMPT + " " + _VISION_ASK_SUFFIX + question)

        # ==========================================================
        # 【2026-11-29 双帧意图模式】
        # 单帧图只能描述"画面里有什么"，要判断"他要干什么"必须有前后对比：
        # 上一帧 + 当前帧一起发，模型才能说出"他刚点了保存，正在等编译"。
        # 实测（GLM-4V-Flash，768px）：单帧 1.54s / 588 token，
        # 双帧 1.74s / 1088 token —— 多 0.2 秒换"意图"，值。
        # 只在主动注视时用（被提问时要的是"看清"，不是"对比"）。
        # ==========================================================
        _dual_on = bool(_cfg_free("dual_frame", True)) and not question
        _prev = getattr(self, "_prev_frame", None)
        _prev_ts = float(getattr(self, "_prev_frame_ts", 0.0) or 0.0)
        _dual_max_age = float(_cfg_free("dual_frame_max_age_s", 30) or 30)
        _use_dual = bool(_dual_on and _prev and (time.time() - _prev_ts) <= _dual_max_age)
        if _use_dual:
            # 双帧时把问题从"描述画面"改成"判断意图"
            user_text = (
                "Two frames of the same screen: Frame 1 is earlier, Frame 2 is now. "
                "In 1-2 short English sentences: what did he just DO, and what is he "
                "about to do next? Read his intent, do not describe the layout.\n\n" + user_text
            )
        if _use_dual:
            content = [
                {"type": "text", "text": "Frame 1 (earlier):"},
                {"type": "image_url", "image_url": {"url": _jpeg_to_data_url(_prev, max_side=max_side)}},
                {"type": "text", "text": "Frame 2 (now):"},
                {"type": "image_url", "image_url": {"url": _jpeg_to_data_url(jpeg_bytes, max_side=max_side)}},
                {"type": "text", "text": user_text},
            ]
        else:
            content = [
                {"type": "image_url",
                 "image_url": {"url": _jpeg_to_data_url(jpeg_bytes, max_side=max_side)}},
                {"type": "text", "text": user_text},
            ]
        # 【2026-11-29 双通道融合】图 + 屏幕文字上下文一起看。
        # 图让模型"真看到画面"，UIA 文本补上它看不清的东西（窗口标题、文件名、
        # 报错行、输入框里正在打的字）—— VLM 认小字经常错，文字是精确的。
        # 两路信息在同一次调用里融合，不增加请求次数，只多约 200 token。
        # 【2026-12-05 修"看不清钟表数字"】提问式观察也要附带 OCR 文字——
        # 用户问"几点几分几秒"，VLM 看图认小字经常错，而 UIA/OCR 抽出来的
        # 文字是精确的。旧代码只在主动注视（not question）时融合，提问反而
        # 没有文字上下文，正是"回答看不清"的直接原因。
        _ctx = ""
        if _cfg_free("attach_screen_text", True):
            try:
                import screen_reader
                _obs = screen_reader.observe(max_chars=300)
                _ctx = screen_reader.to_sentence_prompt(_obs)[:400]
            except Exception:
                _ctx = ""
        if _ctx:
            content.append({"type": "text", "text": "Screen text context (exact, from accessibility APIs):\n" + _ctx})

        body = {
            "model": model,
            "messages": [
                {
                    "role": "user",
                    "content": content,
                }
            ],
            "stream": False,
            "max_tokens": int(_cfg_free("max_tokens", 256) or 256),
            "temperature": 0.2,
        }
        req = urllib.request.Request(
            url.rstrip("/") + "/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {key}",
            },
            method="POST",
        )
        try:
            # 【2026-11-15 延迟修复】超时从硬编码 45s 降为可配置、默认 8s。
            # 旧版 45s：视觉 API 慢/卡顿时，单次调用就能耗 45s，主通道失败再
            # 试 fallback 又 45s → 最坏 90s ≈ 用户报的"视觉延迟将近一分钟"。
            # 视觉是"此刻画面"，8s 拿不到就该跳过等下一帧，宁可少看一帧也不
            # 让整条链路被一次慢请求卡死近一分钟。
            # （配 _pending_frame 补看机制：慢请求期间错过的帧不会被丢，下一轮立刻追上。）
            _vis_timeout = float(_cfg_free("api_timeout_s", 8) or 8)
            with urllib.request.urlopen(req, timeout=_vis_timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "ignore")[:300]
            except Exception:
                pass
            return "", f"HTTP {e.code}: {detail}"
        except Exception as e:
            return "", f"{type(e).__name__}: {e}"

        msg = ((data.get("choices") or [{}])[0].get("message") or {})
        content = (msg.get("content") or "").strip()
        if not content:
            # 有些模型返回 content 为分段数组
            if isinstance(msg.get("content"), list):
                content = " ".join(
                    str(seg.get("text") or "") for seg in msg["content"]
                    if isinstance(seg, dict)
                ).strip()
        if not content:
            return "", "empty content"
        # 记住这一帧，下一轮拿它当"Frame 1"做对比（只在主动注视时有意义）
        try:
            self._prev_frame = jpeg_bytes
            self._prev_frame_ts = time.time()
        except Exception:
            pass
        return content, ""

    # ── 观察记录 ────────────────────────────────────────────────────────

    def recent_observations(self, window_s: float = 60.0, limit: int = 4) -> list:
        """最近 window_s 秒内的观察文本（老的在前，最多 limit 条）。

        【2026-11-07 好奇心层】worker 会在做"好奇检查"时调用它：
        她看到的不是孤立一帧，而是"刚才这一小会儿屏幕上发生了什么"，
        自己挑最感兴趣的话题。人在开口前也是这样回想的。
        """
        now = time.time()
        recent = [ob for ob in self.observations if (now - ob.at) <= window_s]
        return [ob.text for ob in recent[-limit:]]

    def _add_observation(self, text: str, source: str = "proactive") -> bool:
        """把一条观察写进上下文，返回它是不是"新的一件事"。

        返回 False 表示只是同一件事又出现了一次（合并计数），
        调用方据此决定要不要为它开口。
        """
        text = (text or "").strip()
        if not text:
            return False
        now = time.time()
        # 去重：短时间内高度相似的 → 合并计数，不重复占上下文
        if self.observations:
            last = self.observations[-1]
            if (now - last.at) <= OBS_DUP_WINDOW_S and \
                    _similar(text, last.text) >= OBS_DUP_SIM:
                last.count += 1
                last.at = now
                return False
        self.observations.append(Observation(text, now, source))
        # 【2026-11-21】新观察立刻进脑（注意力），不再"等你说话时才塞 prompt"。
        # 脑拿到的是一句描述 + 显著性；它不需要图像，只需要"注意到变了"。
        try:
            import arbiter as _arb
            _arb.on_percept(text, 1.0 if source == "proactive" else 0.6)
            try:
                import global_workspace as _gw
                _gw.observe("vision", text or "")
            except Exception:
                pass
        except Exception:
            pass
        # 只保留最近 N 条
        while len(self.observations) > self.max_observations:
            self.observations.pop(0)
        return True

    def observation_context(self) -> str:
        """把视觉观察整理成可注入 LLM 的上下文。

        【为什么放在 system 而不是 user】
        这些不是用户说的话，是"她眼睛看到的"。放 user 会让模型
        以为用户说了这些话，容易复述。放 system 并明确标注来源才对。

        【格式冻结】这段文案被 vision_persona 的正则和 /v1/vision/observations
        消费者依赖，改造时保持逐字不变，只把内部实现从原付费方案换成免费 API。

        【2026-11-08 时间窗口】旧版只按条数保留（max_observations=5→12），
        操作频繁时 12 条只覆盖 2~3 分钟，用户"前 5 分钟做了什么"根本不在
        上下文里。现在加时间维度：最近 observation_context_window_s（默认
        300s=5 分钟）内的观察都算"她此刻还记得的"，条数只做上限兜底。
        """
        if not self.observations:
            return ""
        now = time.time()
        window_s = float(_cfg_free("observation_context_window_s", 300) or 300)
        obs = [ob for ob in self.observations if (now - ob.at) <= window_s]
        # 【2026-11-15 幻觉修复】旧版在观察全过期时兜底取最近 3 条，意图是
        # "别让她瞎了"，实际却造成幻觉：画面静止超过 300s 后，她会基于很久
        # 以前看到的画面（"你开着 X 软件"）声称此刻也看到，而你其实早就关了。
        # 视觉是"此刻的"，过期画面不是视觉、是记忆（该由记忆系统管，不该伪装
        # 成"你现在看到的"）。
        # 【2026-11-15 元认知修复 · 长对话遗忘】但"全过期直接返回空"是断崖：
        # 长对话里画面静止一会儿，用户问"刚才屏幕上是什么"她完全失明，
        # 视觉上下文整段蒸发。折中：返回【最近一条 + 明确的过期标记】，
        # 既不制造"现在还开着 X"的幻觉，也不让上下文归零。
        if not obs:
            _last = self.observations[-1]
            _ago = max(0, int(now - _last.at))
            return ("\n[Your last screen observation was " + str(_ago)
                    + "s ago and is NO LONGER current. Do NOT claim you still see it "
                    "or that any app is still open. If cmd asks what was on screen "
                    "earlier, refer to it only as something you saw earlier.]\n"
                    "- [" + str(_ago) + "s ago, STALE] " + _last.text)
        lines = []
        for ob in obs:
            ago = max(0, int(now - ob.at))
            tag = "proactive" if ob.source == "proactive" else "asked"
            extra = f" (repeated {ob.count}x)" if ob.count > 1 else ""
            lines.append(f"- [{ago}s ago, {tag}] {ob.text}{extra}")
        kws = self.keywords()
        kws_line = ("\n" + kws) if kws else ""
        return ("\n[What you can see on cmd's screen right now — "
                "reported by your own eyes, NOT said by cmd. "
                "Use it only if it is relevant to what he asks. "
                "Never recite it verbatim.]\n" + "\n".join(lines) + kws_line)

    def clear_observations(self):
        self.observations = []

    def keywords(self) -> str:
        """当前对话内提炼的关键词（内存，退出即清）。

        【为什么独立于 observation_context】
        观察是"此刻看到什么"，关键词是"这段对话他一直在忙什么"——
        后者是跨帧的连贯主题，正是用户要的"理解自己看到的内容并总结"。
        """
        if not self._keywords:
            return ""
        return "This session's screen themes: " + ", ".join(self._keywords) + "."

    # ── 视觉记忆：记录 → 总结 → 写入记忆系统 ──────────────────────────

    def _record_activity(self, text: str):
        """把一条新观察持久记录下来。

        【为什么即使她没开口也要记】用户原话："就算我不说话，它会直接识别
        我在电脑做的操作，并且记录下来。"开口是稀有的，但"看过"是连续的；
        记忆来自"看过"而不是"说过"。
        journal = 完整流水账（jsonl，追加写）；_journal_pending = 自上次
        蒸馏以来的增量（内存），供总结用。
        """
        try:
            rec = {"at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                   "text": text}
            p = _journal_path()
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            self._journal_pending.append((time.time(), text))
        except Exception as e:
            self._emit_status(state="journal_error", message=str(e))

    def _maybe_distill(self):
        """攒够条数或到间隔 → 把积压观察总结成稳定记忆写入记忆系统。

        触发条件（任一满足）：新增观察 ≥ every_n 条；距上次蒸馏 ≥ interval_s
        且有积压。蒸馏任务在后台跑（self._spawn），失败不阻塞观察主链路，
        pending 保留到下轮重试。
        """
        pending = self._journal_pending
        if not pending or self._distill_inflight:
            return
        n = int(_cfg_distill("every_n", 10) or 10)
        interval = float(_cfg_distill("interval_s", 1800) or 1800)
        due = len(pending) >= n or (time.time() - self._last_distill_at) >= interval
        if not due:
            return
        self._distill_inflight = True
        self._spawn(self._distill_activity(list(pending)))

    async def _distill_activity(self, items: list):
        """总结概括：把积压的观察凝成 1~3 条第一人称稳定记忆 → memory_system。

        【为什么走 add_fragment】它自带去重、embedding 回填、条数剪枝，
        写进去之后主对话检索（inject_memory）与主动搭话
        （recall_for_proactive）天然可见 —— "进入上下文"自动成立。
        【失败策略】LLM 失败/写入失败 → pending 保留，下次再蒸馏；
        蒸馏是锦上添花，绝不能拖垮观察主链路。
        """
        try:
            import agent_bridge as ab
            # 她正忙于主对话时不动上游（单飞闸外调用会撞并发限制）
            if getattr(ab, "_GATE_INFLIGHT", False):
                return
            cfg = ab.load_cfg()
            lines = "\n".join(f"- {t}" for _, t in items)
            msgs = [
                {"role": "system", "content": _DISTILL_SYSTEM_PROMPT},
                {"role": "user", "content": "Screen activity captions:\n" + lines},
            ]
            # 【2026-11-30 修】llm_complete 签名是 (cfg, messages, retries=4,
            # max_tokens_override=None)。旧代码把 300 放第 4 位 → 落到 retries，
            # 上游抖动时会重试 300 次且 token 预算用默认 900。显式关键字传参。
            out = await asyncio.to_thread(
                ab.llm_complete, cfg, msgs, max_tokens_override=300)
            out = (out or "").strip()
            added = 0
            if out:
                try:
                    import memory_system as ms
                    kws: list = []
                    for raw in out.splitlines():
                        line = raw.strip()
                        # 关键词行：# keywords: w1, w2, w3 → 存会话内存
                        if line.startswith("# keywords"):
                            kws = [k.strip().lstrip("- ").strip()
                                   for k in line.split(":", 1)[1].split(",")
                                   if k.strip()]
                            continue
                        t = line.lstrip("- ").strip()
                        if len(t) < 12 or not t.startswith(("I ", "cmd", "He ")):
                            continue
                        # 【2026-11-08 修 —— 视觉记忆污染记忆库】
                        # 旧版允许 "He ..." 开头的第三人称句子进库，会把记忆库
                        # 塞满"他在 VS Code 写代码"这种第三人称流水账（实测库里
                        # 混进 199 字的整段描述）—— 与"第一人称短片段"的规格冲突。
                        # 现在：① 只收第一人称（I / cmd 开头）；② 超过片段上限
                        # （MAX_FRAGMENT_CHARS=120）的截断，保证库内全是短片段。
                        if t.startswith("He "):
                            continue
                        try:
                            import memory_system as _ms0
                            _cap = getattr(_ms0, "MAX_FRAGMENT_CHARS", 120)
                        except Exception:
                            _cap = 120
                        try:
                            import memory_system as _ms1
                            t = _ms1.trim_fragment(t, _cap)
                        except Exception:
                            t = t[:_cap].strip()
                        # 【重要性分级】蒸馏提示词让它自己标：
                        #   重要（连贯工程/里程碑）→ importance 6，长期保留
                        #   普通（一次性动作）→ importance 3 + vision:ephemeral，
                        #    退出时（session_end）清掉 —— "零碎画面不记也没关系"
                        important = ("IMPORTANT" in line
                                     or line.startswith("[imp]")
                                     or "building" in t.lower()
                                     or "working on" in t.lower()
                                     or "project" in t.lower())
                        importance = 6 if important else 3
                        tags = (["theme:日常", "emotion:中性"]
                                if important else
                                ["theme:日常", "emotion:中性", "vision:ephemeral"])
                        if ms.add_fragment(t, tags=tags, importance=importance):
                            added += 1
                        if added >= 3:
                            break
                    # 关键词进会话内存（当前对话可调用，退出清空）
                    if kws:
                        for k in kws[:6]:
                            if k and k not in self._keywords:
                                self._keywords.append(k)
                        _dprint(f"[vision] 会话关键词: {self._keywords}", flush=True)
                except Exception as e:
                    self._emit_status(state="distill_write_error", message=str(e))
            self._last_distill_at = time.time()
            self._journal_pending = []
            self._emit_status(state="distilled", memories=added, from_obs=len(items))
        except Exception as e:
            self._last_distill_at = time.time()
            self._emit_status(state="distill_error", message=str(e))
        finally:
            self._distill_inflight = False

    # ── 内部 ────────────────────────────────────────────────────────────

    def mark_start(self):
        """会话建立时调用 —— 帧的时间戳从这一刻算起。

        同时清空比对基准：新会话的第一帧必须被当成"变化"送出去，
        否则如果上一会话结束时的画面和现在相同，她会在新会话开始后
        一段时间里完全不出声（基准残留导致的静默）。
        【2026-11-07】会话关键词也在这里清空 —— 它们只在当前对话有效，
        退出即忘（"退出时未必保留，但当前对话可调用"）。
        """
        self._t0 = time.time()
        self._last_sig = None
        self._last_call_at = 0.0
        self._keywords = []

    def _spawn(self, coro):
        """在事件循环里起一个受管的后台任务（关停时能被一并取消）。"""
        try:
            task = asyncio.ensure_future(coro)
        except Exception:
            return
        self._tasks.add(task)
        task.add_done_callback(lambda t: self._tasks.discard(t))


def _is_nothing_notable(text: str) -> bool:
    """判断视觉模型的回答是不是"没什么值得说的"。

    【为什么需要这个判定】
    如果直接把"nothing notable"当成观察上报，她会把这句话也人设化念出来
    （"嗯……没什么特别的"）。偶尔一次还行，但静止画面每次调用都会返回它 →
    变成周期性废话。所以在这一层就把它挡掉，连观察都不记。
    """
    t = (text or "").strip().lower().strip(".。!")
    if not t:
        return True
    return t in ("nothing notable", "nothing", "no notable", "nothing to note",
                 "没有值得注意的", "无", "nothing noteworthy")
