# -*- coding: utf-8 -*-
"""curiosity.py —— 视觉好奇的"触发等级"评分（2026-11-30）

【为什么要这一层】
用户否决了"限频"方案：频率是硬性数字，会把好奇切成机械节拍。
但他也不是要她对屏幕每帧都开口 —— 那样她会变成解说员。

所以改成【事件驱动】：不看"多久一次"，只看"这件事值不值得抬头"。
分数只有 0~1 一个数，落到阈值以下就闭嘴，落到以上才允许开口。
阈值不限制次数，只限制"够不够格"。

【四个分项】
  change     画面变了多少（来自视觉链路的像素差比例 ratio）
  scale      变化有多大（观察文本里的规模词：报错/崩溃/切换/安装/整屏…）
  relevance  跟她关心的事有多重合（习惯里的话题、最近聊的、手上的任务）
  novelty    这条有没有说过（跟她最近说过的台词比相似度）

相关性可以直接把总分抬过线：她关心的事，画面只动了一点点也值得问。
重复的东西乘性打折：同一句话问第二遍不算好奇，算复读。

【设计约束】
· 纯函数，不写盘、不发请求；只在读兴趣集时有一次带 TTL 的缓存。
· 任何异常 → 返回 0 分（宁可不说话，也不要抛异常打断视觉链路）。
· 阈值、权重都从 config.vision.free.curiosity 读，代码里只留兜底值。
"""
from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config.json"

_FALLBACK = {
    "enabled": True,
    "min_level": 0.55,
    "allow_during_task_level": 0.80,
    "bypass_hourly": True,
    "min_interval_s": 2.5,
}

# 观察文本里的"规模/性质"词。分三档给权重，命中最高那档。
# 词表故意短而狠：宁可漏判（她不说话），不要滥判（她变解说员）。
_BIG = (
    "error", "exception", "traceback", "crash", "crashed", "failed", "failure",
    "denied", "permission", "warning", "conflict", "deleted", "removed",
    "installed", "installing", "downloading", "rendering", "compiling",
    "building", "uploading", "deploying", "fullscreen", "entire screen",
    "报错", "失败", "崩溃", "冲突", "无权限", "已删除", "安装", "下载",
    "编译", "构建", "渲染", "全屏", "整屏",
)
_MID = (
    "switched to", "now working on", "has just completed", "just finished",
    "opened", "launched", "closed", "new window", "many windows", "several windows",
    "terminal", "code editor", "browser", "dialog", "popup", "modal",
    "切换", "打开", "关闭", "弹窗", "对话框", "新窗口", "多个窗口",
)
_WORK = (
    "code", "coding", "function", "class ", "def ", "module", "refactor",
    "commit", "diff", "merge", "branch", "test", "debug", "log",
    "代码", "重构", "提交", "合并", "分支", "测试", "调试", "日志",
)

# 真正的"出事了"：这几类即便画面改动不大，也值得抬头问一句。
# 跟 _BIG 的区别：_BIG 里的"安装/下载/编译"是常规流程，不该每次都搭话；
# 这里的报错/崩溃/被拒是异常事件，本身就值得一句话。
_ALERT = (
    "error", "exception", "traceback", "crash", "crashed", "failed", "failure",
    "denied", "conflict", "not found", "timed out", "timeout",
    "报错", "失败", "崩溃", "冲突", "无权限", "拒绝", "超时", "找不到",
)
_ALERT_FLOOR = 0.60

_CJK = re.compile(r"[\u4e00-\u9fff]")
_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_\-]{2,}")
_QUOTED = re.compile(r"[\"“'‘]([^\"”'’]{2,40})[\"”'’]")

_interest_cache = {"at": 0.0, "tokens": set()}
_ILOCK = threading.Lock()
_INTEREST_TTL_S = 120.0

# 【跨语言桥】她的习惯/记忆是中文记的，而视觉模型输出的观察是英文。
# 不架这座桥，"我在做的事正好是她关心的"永远匹配不上（中文 token vs 英文 token）。
# 只放最常用的主题词，宁可漏，不要错配。
_BRIDGE = {
    "代码": "code", "编程": "code", "重构": "refactor", "提交": "commit",
    "电脑": "computer", "桌面": "desktop", "窗口": "window", "浏览器": "browser",
    "游戏": "game", "聊天": "chat", "对话": "chat", "视觉": "vision",
    "界面": "interface", "记忆": "memory", "模型": "model", "音乐": "music",
    "视频": "video", "文件": "file", "日志": "log", "测试": "test",
    "编译": "build", "报错": "error", "终端": "terminal", "文档": "document",
}


def cfg() -> dict:
    """读 config.vision.free.curiosity（缺项用兜底）。"""
    out = dict(_FALLBACK)
    try:
        c = json.loads(CONFIG.read_text(encoding="utf-8"))
        cur = (((c.get("vision") or {}).get("free") or {}).get("curiosity") or {})
        for k, v in out.items():
            if k in cur:
                out[k] = cur[k]
    except Exception:
        pass
    return out


def _tokens(text: str) -> set:
    """粗粒度 token：英文词 + 中文二元组 + 引号里的专名。"""
    t = str(text or "")
    out = set()
    try:
        for w in _WORD.findall(t.lower()):
            out.add(w)
        for q in _QUOTED.findall(t):
            q = q.strip().lower()
            if q:
                out.add(q)
        cjk = _CJK.findall(t)
        if len(cjk) >= 2:
            s = "".join(cjk)
            for i in range(len(s) - 1):
                out.add(s[i:i + 2])
    except Exception:
        pass
    return out


# ---- 停用词：这些词出现不代表"她在意这件事" ----
_STOP = {
    "he", "she", "it", "the", "and", "with", "that", "this", "his", "her",
    "was", "were", "has", "have", "now", "but", "for", "from", "some",
    "what", "which", "there", "then", "than", "they", "you", "your",
    "him", "its", "are", "just", "been", "being", "will", "would",
    "用户", "现在", "已经", "正在", "什么", "一个", "这个", "那个",
}


def _meaningful(tokens: set) -> set:
    """去掉虚词与过短英文词；中文二元组一律保留（它们本身就承载语义）。"""
    out = set()
    for t in tokens or ():
        if t in ("misc", "other", "none"):
            continue
        if _CJK.search(t):
            out.add(t)
        elif t not in _STOP and len(t) > 2:
            out.add(t)
    return out


def interests(force: bool = False) -> set:
    """她的兴趣词集合：习惯规则 + 高频主题 + 手上任务。带 120s 缓存。"""
    now = time.time()
    with _ILOCK:
        if not force and _interest_cache["tokens"] and (now - _interest_cache["at"]) < _INTEREST_TTL_S:
            return set(_interest_cache["tokens"])
    toks = set()
    # ① 程序记忆里的习惯（"用户经常聊到：X" / "用户在这些时段…"）
    try:
        import memory_layers as ml
        for p in ml.list_procedural() or []:
            r = str((p or {}).get("rule") or "")
            for sep in ("：", ":"):
                if sep in r:
                    r = r.split(sep, 1)[1]
                    break
            toks |= _meaningful(_tokens(r))
    except Exception:
        pass
    # ② 记忆里的高频主题标签
    try:
        import memory_system as ms
        for f in (ms.load_memories() or [])[-200:]:
            for tg in (f.get("tags") or []):
                s = str(tg)
                if s.startswith("theme:"):
                    toks |= _meaningful(_tokens(s.split(":", 1)[1]))
    except Exception:
        pass
    # ③ 手上正在做的事（她的任务目标）
    try:
        import cognition as cg
        s = cg.snapshot()
        for k in ("task_goal", "instruction_text"):
            if s.get(k):
                toks |= _meaningful(_tokens(s[k]))
    except Exception:
        pass
    toks = _meaningful(toks)
    # 中文主题 → 英文词，让英文观察也能命中"她关心的事"
    for zh, en in _BRIDGE.items():
        if zh in toks:
            toks.add(en)
    with _ILOCK:
        _interest_cache["tokens"] = toks
        _interest_cache["at"] = now
    return set(toks)


def forget_interests():
    """兴趣集过期（任务换了、学了新习惯）时手动清一下缓存。"""
    with _ILOCK:
        _interest_cache["at"] = 0.0
        _interest_cache["tokens"] = set()


def _norm_ratio(ratio: float, base: float) -> float:
    """像素差 → 0~1。base 是"值得观察"的阈值（config.change_threshold）。

    base 处给 0，base+0.3 以上给满。用 0.65 次幂让中段变化更快得分 ——
    0.1 左右的小改动（打了几行字）不该等于 0，那太苛刻。
    """
    try:
        r = max(0.0, float(ratio or 0.0))
        b = max(1e-4, float(base or 0.025))
        x = (r - b) / max(0.05, 0.35 - b)
        return min(1.0, max(0.0, x) ** 0.65)
    except Exception:
        return 0.0


def _scale(text: str) -> float:
    t = str(text or "").lower()
    if any(k in t for k in _BIG):
        return 1.0
    if any(k in t for k in _WORK):
        return 0.65
    if any(k in t for k in _MID):
        return 0.55
    return 0.15


def _overlap(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    hit = len(a & b)
    if not hit:
        return 0.0
    # 以"观察里有多少词是她关心的"为主，避免长观察被稀释
    return min(1.0, hit / max(2.0, min(6.0, len(a) * 0.5)))


def _novelty(text: str, recent: list) -> float:
    """跟她最近说过的台词比，越像越不新鲜（1=全新）。"""
    if not recent:
        return 1.0
    cur = _tokens(text)
    if not cur:
        return 1.0
    best = 0.0
    for r in recent[:6]:
        rt = _tokens(r)
        if not rt:
            continue
        inter = len(cur & rt)
        union = len(cur | rt)
        if union:
            best = max(best, inter / union)
    return max(0.0, 1.0 - best)


def score(observation: str, *, ratio: float = 0.0, base_ratio: float = 0.025,
          recent: list | None = None, interest_set: set | None = None,
          task_active: bool = False) -> dict:
    """给一条视觉观察打"值不值得开口"的分。

    返回 {level, parts:{change,scale,relevance,novelty}, level_after, why, enabled}
    永不抛异常；任何失败都返回 level=0。
    """
    c = cfg()
    out = {"enabled": bool(c.get("enabled", True)), "level": 0.0,
           "parts": {"change": 0.0, "scale": 0.0, "relevance": 0.0, "novelty": 1.0},
           "why": ""}
    if not out["enabled"]:
        out["why"] = "curiosity_off"
        return out
    try:
        obs = str(observation or "")
        if not obs.strip():
            out["why"] = "empty"
            return out
        ch = _norm_ratio(ratio, base_ratio)
        sc = _scale(obs)
        rel_set = interest_set if interest_set is not None else interests()
        rel = _overlap(_meaningful(_tokens(obs)), rel_set or set())
        nv = _novelty(obs, recent or [])
        lvl = 0.38 * ch + 0.32 * sc + 0.30 * rel
        # 她关心的事：不需要大变化也够格
        if rel >= 0.5:
            lvl = max(lvl, 0.62 + 0.25 * rel)
        # 出事了（报错/崩溃/被拒）：画面动得不多也值得问一句
        t_low = obs.lower()
        if any(k in t_low for k in _ALERT):
            lvl = max(lvl, _ALERT_FLOOR)
        # 干活时的大变化：更值得看一眼（"你正在做大改动"）
        if task_active and (ch >= 0.5 or sc >= 0.9):
            lvl = min(1.0, lvl + 0.08)
        # 复读打折：说过的不算好奇
        lvl *= (0.5 + 0.5 * nv)
        out["parts"] = {"change": round(ch, 3), "scale": round(sc, 3),
                        "relevance": round(rel, 3), "novelty": round(nv, 3)}
        out["level"] = round(min(1.0, max(0.0, lvl)), 3)
        out["why"] = (f"c={ch:.2f} s={sc:.2f} r={rel:.2f} n={nv:.2f}"
                      + (" task" if task_active else ""))
        return out
    except Exception as e:
        out["why"] = f"err:{e}"
        return out


def should_speak(res: dict) -> bool:
    """分数过线了没。单独的判定函数，便于测试与日志。"""
    try:
        return float((res or {}).get("level") or 0.0) >= float(cfg().get("min_level", 0.55))
    except Exception:
        return False
