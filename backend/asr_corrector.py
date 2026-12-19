# -*- coding: utf-8 -*-
"""ASR 识别纠错层 —— 结构上是「识别之后、对话生成之前」插的一个函数

【用户原话（需求源头）】
> "在 Whisper 识别时加提示词，把 'The AI companion's name is Neuro' 之类放进去，提升正确率。
>  第二层，识别完如果还是出现 NARO，就把它和最近几轮对话一起丢给纠错模块，就能修正回来。
>  结构上是在 Whisper 后面、对话生成前插一个纠错函数。"

【★ 必须向用户交代的一句话：当前引擎【没有 initial_prompt 参数】】
默认识别引擎是 SenseVoice（sherpa-onnx，`backend/asr_sensevoice.py`），
它只有 `transcribe(audio, sr)` 一个入口，**不接受任何提示词/上下文参数**；
Whisper 模型早已按用户要求删除，`_asr_local_whisper()` 只是死路径。
所以"把 'The AI companion's name is Neuro' 塞进识别器的提示词"这条路
**在当前引擎上根本无法生效** —— 本模块把用户的"两层"诉求原样落到【识别之后】：

    第一层 = 确定性修正（零延迟、零配额、纯函数、可单测）
             把 NARO / Nero / Niro / Neroo 这类专名错听按【词边界】改回 Neuro；
             绝不用模糊替换，避免误伤 narrow / narrows 这类正常单词。
    第二层 = LLM 上下文纠错（只在【判据判定可疑】时才打）
             把当前文本 + 最近几轮对话一起发给 LLM，只要纠正后的那句话；
             带冷却 / 失败计数 / 超时，任何异常一律【回落原文】。

【为什么第二层必须严格限量】
历史上就是因为"每轮都打 LLM 纠错"→ 撞上游 concurrency:1 → 429 限流 →
主对话被退避拖到 30~103 秒。所以这里的第二层：
  · 触发判据是**纯函数**（近似专名 / 与历史专名高度相似但不相等），不是"每轮都打"；
  · 超时 2~3 秒（默认 2.5s），失败/超限/异常**一律回落**到第一层结果；
  · 冷却与失败计数复用后端现有的 `_asr_correction_cooldown()` /
    `_asr_correction_report()`（由 neuro_server 注入），不会另起一套配额账本。

【本模块的边界】
纯逻辑，不联网、不读配置、不 import neuro_server（避免循环依赖）；
LLM 调用由调用方注入（neuro_server 注入它自己的 LLM 通路）。
"""
from __future__ import annotations

import re
import threading
from difflib import SequenceMatcher

__all__ = [
    "correct_asr_text",
    "deterministic_fix",
    "detect_suspects",
    "needs_llm_correction",
    "history_proper_nouns",
    "run_with_deadline",
    "CANONICAL_NAMES",
    "MISHEARD_VARIANTS",
]


# ==========================================================
# 一、专名表
# ==========================================================
# 【本项目的专名】
#   Neuro —— 桌宠 AI 自己的名字（用户原话里点名的那个）
#   cmd   —— 用户在系统里的称呼（人设要求她这样叫他）
# 只有这两个是"必须被纠正"的专名；其它词一律不动。
CANONICAL_NAMES = ("Neuro", "cmd")

# 【确定性修正表：错听形态 → 正确写法】
# 全部来自用户实测的错听样本（NARO 是用户原话里点名的，Nero/Niro/Neroo 是同族变体）。
# 【为什么用【穷举表】而不是模糊匹配】
#   模糊匹配（相似度阈值）会把 narrow(0.55) / near(0.67) 这类正常单词卷进来，
#   而 narrow 是用户真的会说的词 —— 误伤一次，用户就觉得"她在乱改我的话"。
#   穷举表虽然要人肉维护，但 100% 精确、零误伤、可单测，这是纠错层该有的性质。
#   （注：相似度只用于【第二层的触发判据】，不用于【改写】。）
MISHEARD_VARIANTS = {
    "naro": "Neuro",
    "nero": "Neuro",
    "niro": "Neuro",
    "neroo": "Neuro",
    "nuro": "Neuro",
    "nauro": "Neuro",
    "neuru": "Neuro",
    "neuroo": "Neuro",
    "nioro": "Neuro",
}

# 【相似但不是错听的词 —— 第二层判据的白名单】
# 这些词和 "Neuro" 长得像但是正常英文/技术词，不能当成"疑似错听"去打 LLM。
SAFE_NEAR_NAMES = frozenset({
    "neural", "neuron", "neurons", "neuralnetwork", "nerve", "nerves",
    "nervous", "neurotic", "neurosis", "neuroses", "neurotransmitter",
    "neurotransmitters", "neurology", "neurological", "neurofeedback",
    "narrow", "narrows", "narrowed", "narrower", "narrowest", "narrowly",
    "narrowness", "narrowing", "near", "nearer", "nearest", "nearly",
    "new", "newer", "newest", "news", "newt", "neon", "nerd", "nerds",
    "euro", "zero", "hero", "heroes", "nude", "nuke", "nun", "nuns",
    "none", "nonsense", "north", "nose", "noses", "note", "notes",
    "noun", "nouns", "nurse", "nurses", "nursing", "numeric", "navy",
    "naval", "navel", "noise", "noose", "node", "nodes", "nooks",
})

# ==========================================================
# 二、阈值与常量（全部可测 —— 测试脚本直接引用这些值）
# ==========================================================
# 【第二层触发判据的相似度阈值】
# 0.72 的来历：实测 common words vs "neuro" 的相似度分布 —
#   nero/nuro/neoro/narros 这类真错听 ≥ 0.80；
#   near/nerd/zero/hero/neon 这类正常词 = 0.667；
#   narrow/narrows ≤ 0.55。
# 取 0.72 → 落在"真错听 ≥0.80"与"正常词 ≤0.667"之间的空档里。
FUZZY_MIN = 0.72

# 【与历史专名比对时的阈值】比上面的略严：历史专名是"上下文里出现过的名字"，
# 误判成本更高（会白打一次 LLM），所以要求 0.75。
HISTORY_FUZZY_MIN = 0.75

# 【参与比对的最短长度】短词的相似度噪声太大（"cmd"/"cmt"之类），一律不比。
MIN_FUZZY_LEN = 4

# 【第二层 LLM 调用的总超时（秒）】
# 2.5s 的来历：LLM 纠错是"锦上添花"，用户等的是主对话。
# 历史上 `_llm_correct` 用 12s 超时 + 重试一次 → 最坏 24s，
# 那正是"主对话要等 30 秒"的直接来源。这里 2~3s 封顶，超时即回落。
LLM_TIMEOUT_S = 2.5

# 【专名的长度下限】历史专名至少 4 个字母才算"名字"，
# 否则 "God"/"Yes"/"Cmd" 这种会变成噪声源。
MIN_HISTORY_NAME_LEN = 4

# 【历史里最多取多少个专名候选】控制比对规模（O(候选数 × 词数)）。
MAX_HISTORY_NAMES = 40

# 【从历史里抽专名时的排除词】
# 句首大写词（The/What/Yeah...）不是专名，必须排除，否则每轮都会误判。
_HISTORY_STOP_CAPS = frozenset("""
i a an the and but or nor so if then than that this these those there here
you your yours we our ours they them their he him his she her hers it its
what when where why who whom which how do does did done is are was were be
been being am can could would should will shall may might must have has had
yes no not ok okay alright right wrong sure yeah yep nope hmm um uh er oh ah
eh hey hi hello thanks thank sorry well also because while after before
until since for from with about into onto over under again once twice even
ever never always still yet already almost enough perhaps probably actually
basically honestly anyway indeed exactly really very quite rather maybe
let lets let\'s telling tell said say says going go goes go gone want wants
need needs think thinks thought make makes made take takes took give gives
gave use uses used find finds found keep keeps kept help helps work works
like likes love loves hate hates feel feels look looks see sees saw know
knows knew come comes came get gets got run runs walk walks sleep sleeps
good great nice cool awesome perfect worse worst better best first second
third next last same different new old big small long short easy hard fast
slow quiet loud late early today tomorrow yesterday morning evening night
time year day week month people world life home house room door window car
food water air fire earth sun moon star sky sea river tree flower money
love hate fear hope wish sorry thank please hello bye ok yes no now
""".split())

# 【句子/短语切分用的正则】
_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z'\-]*")
_CAP_TOKEN_RE = re.compile(r"[A-Z][A-Za-z0-9]{2,}(?:'[A-Za-z]+)?")


def _ratio(a: str, b: str) -> float:
    """两段字符串的相似度（difflib，0~1）。"""
    try:
        return SequenceMatcher(None, a, b).ratio()
    except Exception:
        return 0.0


def _norm_token(tok: str) -> str:
    """归一化词形：去掉尾部所有格 's / 撇号，便于和专名比较。

    【为什么】"Neuro's" 是正常写法（含所有格），如果直接和 "Neuro" 比
    相似度是 0.83 → 会被第二层误判成"疑似错听" → 白打一次 LLM。
    """
    t = (tok or "").strip().lower()
    if t.endswith("'s") or t.endswith("’s"):
        t = t[:-2]
    return t.strip("'")


def _iter_words(text: str):
    """切出英文单词（保留原样大小写与撇号）。"""
    return _TOKEN_RE.findall(text or "")


# ==========================================================
# 三、第一层：确定性修正（纯函数）
# ==========================================================
def deterministic_fix(text: str):
    """把已知的专名错听按【词边界】改回正确写法。

    返回 (修正后的文本, 命中列表[(原文, 修正), ...])。

    【词边界为什么这么写】
      (?<![A-Za-z])  前面不能紧跟字母（否则 "Xnaro" 之类会被误改）
      (?! [A-Za-z])  后面不能紧跟字母（否则 "narop" 之类会被误改）
    这样 "NARO," / "NARO's" / "NARO。" 都能改，而 "narrows" / "narrow" 一个字都不动。

    【为什么先做大小写归一再做错听替换】
    "neuro" → "Neuro"（专名该大写）先归一，
    之后表里的 "nero"/"naro" 等形态才不会被同一条规则重复处理。
    """
    if not text:
        return (text or "", [])
    out = text
    hits = []

    # ① 专名大小写归一：neuro → Neuro（词边界，"neuroscience" 不受影响）
    def _canon(m):
        hits.append((m.group(0), "Neuro"))
        return "Neuro"

    out = re.sub(r"(?<![A-Za-z])neuro(?![A-Za-z])", _canon, out, flags=re.IGNORECASE)

    # ② 错听表修正（词边界）
    for wrong, right in MISHEARD_VARIANTS.items():
        def _fix(m, _r=right):
            hits.append((m.group(0), _r))
            return _r

        out = re.sub(
            r"(?<![A-Za-z])" + re.escape(wrong) + r"(?![A-Za-z])",
            _fix, out, flags=re.IGNORECASE,
        )

    # ③ cmd 的写法归一（CMD/CMD → cmd），同样只做大小写，不碰别的
    def _cmd(m):
        hits.append((m.group(0), "cmd"))
        return "cmd"

    out = re.sub(r"(?<![A-Za-z])cmd(?![A-Za-z])", _cmd, out, flags=re.IGNORECASE)

    return (out, hits)


# ==========================================================
# 四、第二层触发判据（纯函数，可单测）
# ==========================================================
def history_proper_nouns(history) -> list:
    """从最近几轮对话里抽出"专名候选"。

    history 兼容两种形态：
      · [{"role": "user", "content": "..."}, ...]   （neuro_server 的 _conv_history）
      · ["...", "..."]                                （纯字符串列表）

    【抽取规则】
      1) 只取"首字母大写 + 长度 ≥4"的词（中文专名、缩写不在此列）；
      2) 排除句首大写词（The/What/Yeah...）—— 它们不是专名；
      3) 去掉重复与已经等于规范名的词。
    """
    if not history:
        return []
    chunks = []
    for item in history:
        if isinstance(item, dict):
            chunks.append(str(item.get("content") or ""))
        else:
            chunks.append(str(item or ""))
    text = "\n".join(chunks)
    if not text:
        return []

    found = []
    seen = set()
    for m in _CAP_TOKEN_RE.finditer(text):
        tok = m.group(0)
        low = tok.lower()
        if low in _HISTORY_STOP_CAPS:
            continue
        if len(tok) < MIN_HISTORY_NAME_LEN:
            continue
        if low in {n.lower() for n in CANONICAL_NAMES}:
            continue
        if low in seen:
            continue
        seen.add(low)
        found.append(tok)
        if len(found) >= MAX_HISTORY_NAMES:
            break
    return found


def detect_suspects(text: str, history=None) -> list:
    """判定"这段文本里有没有疑似被听错的专名"。

    返回 [(词, 理由), ...]；空列表 = 不需要打 LLM。

    判据（两条，都是可测的纯函数规则）：
      ① 近似专名：某个词与规范专名（Neuro）高度相似但【不相等】，
         且不在安全白名单里（narrow/near/nerve 之类不算）；
      ② 历史专名不一致：某个词与最近对话里出现过的专名高度相似但【不相等】
         （例如历史里是 "SenseVoice"，这次听成 "SenseVoice" 之外的样子）。

    【为什么"高度相似但不相等"就够了】
    真正需要 LLM 出手的就是这种"差一点点"的情况：差得远的（拼错的英文单词）
    LLM 也猜不回来；一模一样的（已经是 Neuro）根本不用问。
    """
    out = []
    if not text:
        return out
    words = _iter_words(text)
    if not words:
        return out

    # ① 近似规范专名
    for tok in words:
        low = _norm_token(tok)
        if len(low) < MIN_FUZZY_LEN or low in SAFE_NEAR_NAMES:
            continue
        for name in CANONICAL_NAMES:
            if len(name) < MIN_FUZZY_LEN:
                continue
            nl = name.lower()
            if low == nl:
                continue
            r = _ratio(low, nl)
            if r >= FUZZY_MIN:
                out.append((tok, f"近似专名 {name}（相似度 {r:.2f}）"))
                break

    if not out:
        # ② 历史专名高度相似但不相等
        for cand in history_proper_nouns(history):
            cl = cand.lower()
            for tok in words:
                low = _norm_token(tok)
                if len(low) < MIN_FUZZY_LEN or low == cl:
                    continue
                r = _ratio(low, cl)
                if r >= HISTORY_FUZZY_MIN:
                    out.append((tok, f"与历史专名 {cand} 高度相似但不相等（相似度 {r:.2f}）"))
                    break
    return out


def needs_llm_correction(text: str, history=None) -> bool:
    """第二层是否需要触发（等价于 detect_suspects 非空）。"""
    return bool(detect_suspects(text, history))


# ==========================================================
# 五、带硬超时的调用包装
# ==========================================================
def run_with_deadline(fn, args=(), timeout: float = LLM_TIMEOUT_S):
    """在独立线程里跑 fn，超过 timeout 就放弃。

    返回 (返回值, 错误描述)。错误描述为 None 表示成功。
    【为什么不用信号量/异步】后端这条链路是同步代码（跑在线程池里），
    而 LLM 走的是 urllib 的 socket 超时 —— socket 超时只管"单次读写"，
    管不住"排队 + 多次读写"的总时长。这里用线程 join(timeout) 给出硬上限：
    到了点就返回，识别链路绝不因为纠错被拖住。
    """
    box = {"value": None, "error": None}

    def _worker():
        try:
            box["value"] = fn(*args)
        except Exception as e:      # noqa: BLE001 —— 任何异常都必须被吞掉并回落
            box["error"] = e

    th = threading.Thread(target=_worker, name="asr-corrector-llm", daemon=True)
    th.start()
    th.join(timeout)
    if th.is_alive():
        return (None, f"超时（>{timeout:.1f}s）")
    if box["error"] is not None:
        return (None, f"异常：{box['error']}")
    return (box["value"], None)


# ==========================================================
# 六、主入口
# ==========================================================
def correct_asr_text(raw: str, history=None, llm_corrector=None,
                     timeout: float = LLM_TIMEOUT_S) -> dict:
    """识别纠错层主入口。

    参数
      raw          : 识别引擎的原始输出（字符串）
      history      : 最近几轮对话（neuro_server 的 _conv_history 形态或字符串列表）
      llm_corrector: 可选的第二层实现 —— 可调用对象 llm_corrector(text, history) -> str|None。
                     返回 None 表示"没能纠正"（调用方回落）。
                     不传 = 只跑第一层（确定性修正）。
      timeout      : 第二层的硬超时（秒）

    返回
      {"text": 最终文本, "changed": 是否与 raw 不同, "reason": 说明,
       "suspects": 触发判据的命中列表}

    【铁律】任何异常都不能让这一层失败 —— 最差情况返回原文。
    """
    raw_text = "" if raw is None else str(raw)
    if not raw_text.strip():
        return {"text": raw_text, "changed": False, "reason": "空文本，跳过", "suspects": []}

    # —— 第一层：确定性修正（永远先跑，零延迟零配额）——
    try:
        fixed, hits = deterministic_fix(raw_text)
    except Exception as e:       # noqa: BLE001
        fixed, hits = raw_text, []

    base_reason = "无需修正"
    if hits:
        base_reason = "确定性修正 " + "、".join(f"{a}→{b}" for a, b in hits)

    # —— 第二层触发判据 ——
    try:
        suspects = detect_suspects(fixed, history)
    except Exception:            # noqa: BLE001
        suspects = []

    if not suspects:
        return {
            "text": fixed,
            "changed": fixed != raw_text,
            "reason": base_reason,
            "suspects": [],
        }

    suspect_reason = "；".join(f"{w}({why})" for w, why in suspects)

    if llm_corrector is None:
        return {
            "text": fixed,
            "changed": fixed != raw_text,
            "reason": f"{base_reason}；疑似专名错听但未启用 LLM 层：{suspect_reason}",
            "suspects": suspects,
        }

    # —— 第二层：LLM 上下文纠错（带硬超时，失败一律回落）——
    try:
        value, err = run_with_deadline(llm_corrector, (fixed, history), timeout=timeout)
    except Exception as e:       # noqa: BLE001
        value, err = None, f"异常：{e}"

    if err:
        return {
            "text": fixed,
            "changed": fixed != raw_text,
            "reason": f"{base_reason}；LLM 纠错{err}，回落第一层结果；疑似：{suspect_reason}",
            "suspects": suspects,
        }
    if not value or not str(value).strip():
        return {
            "text": fixed,
            "changed": fixed != raw_text,
            "reason": f"{base_reason}；LLM 未给出可用结果，回落第一层结果；疑似：{suspect_reason}",
            "suspects": suspects,
        }

    fixed2 = str(value).strip()
    if fixed2 == fixed:
        return {
            "text": fixed,
            "changed": fixed != raw_text,
            "reason": f"{base_reason}；LLM 未改动（疑似：{suspect_reason}）",
            "suspects": suspects,
        }
    return {
        "text": fixed2,
        "changed": fixed2 != raw_text,
        "reason": f"{base_reason}；LLM 已纠正；疑似：{suspect_reason}",
        "suspects": suspects,
    }
