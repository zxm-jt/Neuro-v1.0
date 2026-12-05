"""语义完整度判断：这句话说完了没有。

用途：ASR 切出一段文本后，先问本地快模型"这个想法完整了吗"，不完整就先
暂存，等下一段接上再一起送 LLM。默认只判"含糊地带"——明显的收句标点和明显
的续句尾巴由规则直接给结论，省掉一次模型往返。

降级原则：拿不准、模型没起、超时、解析失败 → 一律 return False（当作说完了）。
宁可早送，也不能把用户的话卡在暂存里。
"""

import json
import os
import re
import time
import urllib.request

_CFG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config.json")

_DEFAULTS = {
    "enabled": False,
    "timeout_ms": 1200,
    "max_hold_ms": 2500,
    "min_chars": 3,
    "prefer_heuristic": True,
    "model": "",
}

_SYS = (
    "You decide whether a speaker has finished their thought. "
    "Answer with ONE word only: MORE if the thought is clearly unfinished "
    "(dangling connector, preposition, article, or an incomplete clause), "
    "DONE if it is a complete thought.\n"
    "Examples:\n"
    "I was thinking about -> MORE\n"
    "I was thinking about the bug -> DONE\n"
    "because -> MORE\n"
    "and then -> MORE\n"
    "okay -> DONE\n"
    "can you open the -> MORE\n"
    "can you open the file -> DONE"
)

_CONT_PUNCT = ("，", ",", "、", "…", "...", "——", "—", "；", ";", "：", ":")
_CONT_TAIL_ZH = (
    "然后", "因为", "所以", "但是", "不过", "而且", "还有", "如果", "虽然",
    "那个", "就是", "这个", "要是", "或者", "跟", "和", "把", "被", "让",
    "的", "地", "得", "在", "从", "向", "对", "给", "比", "等",
)
_CONT_TAIL_EN = {
    "the", "a", "an", "and", "but", "or", "because", "so", "if", "when",
    "that", "which", "to", "of", "in", "on", "at", "for", "with", "about",
    "is", "are", "was", "were", "be", "been", "my", "your", "his", "her",
    "this", "these", "those", "then", "than", "as", "like",
}


def _cfg():
    try:
        with open(_CFG_PATH, "r", encoding="utf-8") as f:
            c = (json.load(f).get("asr") or {}).get("semantic_complete") or {}
    except Exception:
        c = {}
    out = dict(_DEFAULTS)
    out.update({k: v for k, v in c.items() if not str(k).startswith("_")})
    return out


def _heuristic(text):
    """True=没说完 / False=说完了 / None=不确定，交给模型。"""
    t = str(text or "").strip()
    if not t:
        return True
    # 必须先判"未收句"标点：省略号 "..." 末尾也是 '.'，先判句末会当成说完。
    for p in _CONT_PUNCT:
        if t.endswith(p):
            return True
    if t[-1] in ".!?。！？":
        return False
    for w in _CONT_TAIL_ZH:
        if t.endswith(w):
            return True
    m = re.search(r"([A-Za-z']+)\s*$", t)
    if m and m.group(1).lower() in _CONT_TAIL_EN:
        return True
    return None


def _ask_local(text, timeout_s, model):
    import brain_router as br

    if not br.alive():
        return None
    mdl = model or br._local().get("fast_model") or br._local().get("model")
    if not mdl or not br.has_model(mdl):
        return None

    payload = {
        "model": mdl,
        "messages": [
            {"role": "system", "content": _SYS},
            {"role": "user", "content": text},
        ],
        "stream": False,
        "max_tokens": 4,
        "temperature": 0,
    }
    req = urllib.request.Request(
        br.base_url() + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + str(br.key() or "ollama"),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None
    msg = ((data.get("choices") or [{}])[0].get("message") or {})
    return str(msg.get("content") or "").strip()


def _parse(reply):
    s = str(reply or "").upper()
    if not s:
        return None
    if re.search(r"\bMORE\b", s) or "未完成" in reply or "没说完" in reply:
        return True
    if re.search(r"\bDONE\b", s) or "完整" in reply or "说完" in reply:
        return False
    return None


def judge(text, cfg_override=None):
    """返回 {incomplete: bool, source: str, ms: int}。永不抛异常。"""
    t0 = time.time()
    c = dict(_cfg()) if cfg_override is None else dict(cfg_override)
    t = str(text or "").strip()

    if not t:
        return {"incomplete": True, "source": "empty", "ms": 0}
    # 极短片段（"好""嗯""ok"）不值得为她等满 max_hold，直接放行。
    if len(t) < int(c.get("min_chars") or 0):
        return {"incomplete": False, "source": "too_short_pass", "ms": 0}
    if not c.get("enabled"):
        h = _heuristic(t)
        return {"incomplete": bool(h) if h is not None else False,
                "source": "heuristic_off", "ms": 0}

    if c.get("prefer_heuristic"):
        h = _heuristic(t)
        if h is not None:
            return {"incomplete": bool(h), "source": "heuristic", "ms": 0}

    timeout_s = max(0.2, min(5.0, float(c.get("timeout_ms") or 1200) / 1000.0))
    try:
        reply = _ask_local(t, timeout_s, str(c.get("model") or ""))
        parsed = _parse(reply)
    except Exception:
        return {"incomplete": False, "source": "fallback",
                "ms": int((time.time() - t0) * 1000)}
    if parsed is None:
        return {"incomplete": False, "source": "fallback", "ms": int((time.time() - t0) * 1000)}
    return {"incomplete": bool(parsed), "source": "model",
            "ms": int((time.time() - t0) * 1000)}


def judge_incomplete(text):
    return judge(text)["incomplete"]
