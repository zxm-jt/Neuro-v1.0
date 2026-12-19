#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""backend/example_reuse.py —— 检测她是否在复读示例对话

【为什么需要】ChatGPT 的【HOW TO LEARN FROM EXAMPLES】明确写着：
  "They are not scripts to memorize or phrases to repeat mechanically."
  "Avoid repeating the same jokes, sentence structures, teasing patterns,
   and catchphrases across conversations."

提示词里已经写了禁止，但【提示词不是保证】—— 实测里当用户说的话与示例几乎
逐字相同时，模型会直接输出示例原句。所以再加一道【代码层的观测 + 兜底】。

【本模块提供】
  extract_example_replies()  —— 从 system_prompt 里抽出所有示例的回复文本
  check_reuse(text)          —— 检测当前回复与某条示例是否高度相似
  looks_reused(text)         —— 布尔版，供调用方使用

【为什么不自动重生成】回复是【流式】下发的 —— 生成时就已经在播了，
等我们拿到全文再重生成，用户已经听到复读的内容了。所以这里只做
【检测 + 记录】，真正的防线是提示词那条规则。检测的价值在于：
  · 能观测到"她今天复读了几次"
  · 后续可以在【生成前】用相似度做拦截（例如发现用户输入与某示例
    几乎逐字相同时，临时把那条示例从 prompt 里去掉）
"""
import re
import time

# 示例里 Neuro 的回复（前缀 + 内容）
_EXAMPLE_REPLY_RE = re.compile(r"^\s*Neuro:\s*(.+?)\s*$", re.M)
_SCENARIO_RE = re.compile(r"^SCENARIO\s+\d+:", re.M)
# 【2026-11-01 新增】新提示词的示例块标题： "### 3. Getting caught blushing"
_EXAMPLE_HEAD_RE = re.compile(r"^###\s+\d+\.\s*(.+?)\s*$", re.M)
# 【2026-11-01 新增】示例里的情绪标签（[shy] / [embarrassed] ...）
# 复读检测【只关心她说出口的台词】，标签不算台词 —— 必须先剥掉。
_EMO_TAG_RE = re.compile(r"[\[【]\s*[A-Za-z0-9_\u4e00-\u9fff \-]{1,40}?\s*[\]】]")

# 相似度阈值：超过就算"疑似复读"
# 【为什么是 0.72】中文/英文短句的正常复述（"Ok."、"Right."）相似度会很高，
# 所以只用"较长"的示例做比对，且阈值不设太低。
# 0.72 意味着大约一半的词都重合 —— 正常创作不会这样。
REUSE_THRESHOLD = 0.72

# 只有长度超过这个值的示例才参与比对（避免 "Ok." 这种撞车）
#
# 【2026-11-01 调整 25 → 12】
# 旧提示词的示例都是长句（40+ 字符），25 这个门槛刚好把短句挡在外面。
# 新提示词的示例【刻意很短】—— 有一半只有一两个词（"I know."、"Okay."）。
# 门槛还是 25 的话，25 条示例里只有 8 条能进比对库 → 复读检测几乎失效。
# 降到 12：能收进绝大多数示例，同时仍然挡掉 "Ok." / "Right." 这类通用短语。
#
# 【为什么短句更该被检测】复读最常发生在短句上 —— 长句模型记不住原样，
# 短句（"I know."）它会照抄。所以短句反而更需要进比对库。
_MIN_EXAMPLE_LEN = 12

_CACHE = {"text": "", "items": [], "at": 0.0}


def _strip_tags(text):
    """剥掉情绪标签（复读检测只关心说出口的台词）。"""
    if not text:
        return text
    out = _EMO_TAG_RE.sub('', text)
    # 标签删掉后留下的悬空标点也要清（"...Thank you." 这种要看得出是话）
    out = re.sub(r'\s+([,;:.!?])', r'\1', out)
    out = re.sub(r'[ \t]{2,}', ' ', out)
    return out.strip()


def _example_section(system_prompt):
    """截出示例段（从 EXAMPLE DIALOGUES 到 HOW TO LEARN FROM EXAMPLES）。"""
    if not system_prompt:
        return ""
    idx = system_prompt.find("EXAMPLE DIALOGUES")
    if idx < 0:
        idx = system_prompt.find("EXAMPLE CONVERSATIONS")
    if idx < 0:
        return ""
    seg = system_prompt[idx:]
    cut = seg.find("HOW TO LEARN FROM EXAMPLES")
    if cut > 0:
        seg = seg[:cut]
    return seg


def extract_example_replies(system_prompt):
    """从 system_prompt 里抽出示例中 Neuro 的所有回复。

    【2026-11-01 改动】新格式的示例块是这样：
        ### 3. Getting caught blushing

        cmd: Wait, are you blushing?

        Neuro: I'm not.

        Neuro: [embarrassed]
    注意两点：
      1) 块标题是 "### N. 标题"，不再是 "SCENARIO N:"；
      2) 一条回复可能是【两行】—— 上面是台词，下面是表情标签。
    所以这里必须【按块】解析，把同一块里的多行 Neuro 行合并成一条回复，
    并剥掉情绪标签（标签不是台词，复读检测只看她说了什么话）。
    """
    seg = _example_section(system_prompt)
    if not seg:
        return []
    items = []
    lines = seg.split("\n")
    i = 0
    while i < len(lines):
        st = lines[i].strip()
        if st.startswith("Neuro:"):
            buf = [st[len("Neuro:"):].strip()]
            i += 1
            # 继续吃后续行，直到遇到下一个块标题 / cmd: / 空行
            while i < len(lines):
                nxt = lines[i].strip()
                if (not nxt) or nxt.startswith("---") or nxt.startswith("cmd:"):
                    break
                if nxt.startswith("###"):
                    break          # 下一个示例块
                if nxt.startswith("Neuro:"):
                    # 又一行 Neuro —— 同一块里的第二部分（如表情标签）
                    buf.append(nxt[len("Neuro:"):].strip())
                    i += 1
                    continue
                buf.append(nxt)
                i += 1
            t = re.sub(r"\s+", " ", " ".join(buf)).strip()
            t = _strip_tags(t)          # ← 剥标签：复读检测只关心台词
            if len(t) >= _MIN_EXAMPLE_LEN:
                items.append(t)
            continue
        i += 1
    return items


def _norm(text):
    return re.sub(r"[^a-z0-9\s']", "", str(text or "").lower()).strip()


def _similarity(a, b):
    """相似度：取【最长公共子序列比例】与【词集合 Jaccard】的较大值。

    【为什么不用纯 Jaccard】词集合会被长句稀释 ——
    "…That's actually really sweet, cmd. Don't make me get all sentimental
    about it." vs "…That's actually really sweet, cmd." 的 Jaccard 只有 0.38，
    明明是复读却被判为"不复读"。而 difflib 的 SequenceMatcher 能识别
    "a 是 b 的前缀"这种关系 → 更接近人的直觉。
    """
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return 0.0
    sa, sb = set(na.split()), set(nb.split())
    jaccard = 0.0
    if sa and sb:
        inter = len(sa & sb)
        union = len(sa | sb)
        jaccard = inter / float(union) if union else 0.0
    seq = 0.0
    try:
        import difflib
        # 用词序列比（比字符序列更稳，也快）
        seq = difflib.SequenceMatcher(None, na.split(), nb.split()).ratio()
    except Exception:
        pass
    return max(jaccard, seq)


def check_reuse(text, examples=None):
    """检测 text 是否在复读某条示例。

    返回 (是否疑似复读, 最相似度, 命中的示例文本 or None)
    """
    t = str(text or "").strip()
    if len(t) < _MIN_EXAMPLE_LEN:
        return False, 0.0, None
    if examples is None:
        examples = _get_examples()
    best = 0.0
    best_item = None
    for ex in examples:
        sim = _similarity(t, ex)
        if sim > best:
            best = sim
            best_item = ex
    return (best >= REUSE_THRESHOLD), best, best_item


def looks_reused(text, examples=None):
    """布尔版。"""
    return check_reuse(text, examples)[0]


def _get_examples():
    """带缓存地取示例列表（system_prompt 变了就重新抽）。"""
    try:
        import neuro_server as ns
        sp = getattr(ns, "_SYSTEM_PROMPT_CACHE", None)
        if sp is None:
            cfg = getattr(ns, "_cfg_llm", None)
            sp = ""
            if callable(cfg):
                try:
                    sp = cfg("system_prompt", "") or ""
                except Exception:
                    sp = ""
        now = time.time()
        if _CACHE["text"] != sp or now - _CACHE["at"] > 30.0:
            _CACHE["text"] = sp
            _CACHE["items"] = extract_example_replies(sp)
            _CACHE["at"] = now
        return _CACHE["items"]
    except Exception:
        return []


def set_system_prompt_cache(sp):
    """由调用方（neuro_server）主动设置当前 system_prompt（避免循环 import）。"""
    _CACHE["text"] = sp or ""
    _CACHE["items"] = extract_example_replies(sp or "")
    _CACHE["at"] = time.time()
    return len(_CACHE["items"])


# ============================================================
# 软拦截：用户输入撞上某条示例时，把那条示例临时从 prompt 里去掉
# ============================================================
# 【为什么要】提示词写了"不要逐字复用"，实测【长句有效、短句无效】
# （"I'm actually a genius" → 改写成新的了；"bad joke" → 仍然复读）。
# 原因是短句+示例原句的组合太"显眼"，模型直接匹配过去了。
#
# 【怎么做】请求前检查"用户这次说的话"与"示例里的 cmd 台词"是否高度相似
# → 如果是，就把那一条示例从 system prompt 里【临时挖掉】→ 模型看不到它，
#   只能自己写。这是【生成前】的拦截，比生成后检测有效得多。
#
# 【成本】只在"用户输入几乎逐字等于示例台词"时才触发（真实使用中极罕见），
# 而且只是改一份内存里的字符串（不落盘、不影响 config.json）。

_EXAMPLE_CMD_RE = re.compile(r"^cmd://s*(.+?)//s*$", re.M)


def extract_example_pairs(system_prompt):
    """抽出示例的 (cmd 台词, Neuro 回复) 成对列表。

    【2026-11-01 改动】新格式里一条回复可能是两行：
        Neuro: I'm not.
        Neuro: [embarrassed]
    表情标签不是台词，软拦截时不该拿它做比对 → 同样要剥掉。
    """
    seg = _example_section(system_prompt)
    if not seg:
        return []
    pairs = []
    lines = seg.split("\n")
    i = 0
    while i < len(lines):
        st = lines[i].strip()
        if st.startswith("cmd:"):
            buf = [st[len("cmd:"):].strip()]
            i += 1
            while i < len(lines):
                nxt = lines[i].strip()
                if (not nxt) or nxt.startswith("---") or nxt.startswith("Neuro:"):
                    break
                if nxt.startswith("###"):
                    break
                buf.append(nxt)
                i += 1
            cmd_text = re.sub(r"\s+", " ", " ".join(buf)).strip()
            # 找紧随其后的 Neuro 回复
            reply = ""
            j = i
            while j < len(lines):
                nxt = lines[j].strip()
                if nxt.startswith("Neuro:"):
                    rbuf = [nxt[len("Neuro:"):].strip()]
                    j += 1
                    while j < len(lines):
                        n2 = lines[j].strip()
                        if (not n2) or n2.startswith("---") or n2.startswith("cmd:"):
                            break
                        if n2.startswith("###"):
                            break
                        rbuf.append(n2)
                        j += 1
                    reply = re.sub(r"\s+", " ", " ".join(rbuf)).strip()
                    reply = _strip_tags(reply)      # ← 剥掉表情标签
                    i = j
                    break
                if nxt.startswith("---") or nxt.startswith("###"):
                    break
                j += 1
            if cmd_text:
                pairs.append((cmd_text, reply))
            continue
        i += 1
    return pairs


def find_colliding_example(user_text, system_prompt, threshold=0.80):
    """用户输入是否几乎逐字等于某条示例的台词。

    返回 (是否撞上, 那条示例的 cmd 文本 or None)
    """
    u = _norm(user_text)
    if len(u) < 12:
        return False, None
    for cmd_text, _reply in extract_example_pairs(system_prompt):
        c = _norm(cmd_text)
        if not c:
            continue
        if u == c:
            return True, cmd_text
        try:
            import difflib
            if difflib.SequenceMatcher(None, u, c).ratio() >= threshold:
                return True, cmd_text
        except Exception:
            pass
    return False, None


def strip_example_from_prompt(system_prompt, cmd_text):
    """把指定 cmd 台词所属的那一整个示例块从 prompt 里挖掉。

    返回 (新 prompt, 是否成功挖掉)

    【2026-11-01 改动】块边界不再靠 "SCENARIO" 行定位 ——
    新提示词的示例块标题是 "### 3. Getting caught blushing"。
    两种标记都要认，否则软拦截会【挖错块】（把别的示例删掉，
    或者一块都没删掉 → 模型照样能看到那条示例 → 复读照旧）。
    """
    if not system_prompt or not cmd_text:
        return system_prompt, False
    idx = system_prompt.find("EXAMPLE DIALOGUES")
    if idx < 0:
        idx = system_prompt.find("EXAMPLE CONVERSATIONS")
    if idx < 0:
        return system_prompt, False
    head = system_prompt[:idx]
    seg = system_prompt[idx:]
    pos = seg.find(cmd_text)
    if pos < 0:
        return system_prompt, False

    def _prev_block_head(upto):
        """往前找最近的块首标记（### 标题 或 SCENARIO 行）。"""
        h3 = seg.rfind("\n### ", 0, upto)
        sc = seg.rfind("\nSCENARIO ", 0, upto)
        if h3 < 0 and sc < 0:
            return -1
        return max(h3, sc)

    def _next_block_head(frm):
        """往后找最近的块首标记。"""
        h3 = seg.find("\n### ", frm)
        sc = seg.find("\nSCENARIO ", frm)
        if h3 < 0 and sc < 0:
            return -1
        return min(x for x in (h3, sc) if x >= 0)

    # 块首：往前最近的块标记
    block_start = _prev_block_head(pos)
    if block_start < 0:
        block_start = 0
    else:
        block_start += 1        # 跳过那个换行符，保留 "### ..." 本身
    # 块尾：往后最近的块标记
    nxt = _next_block_head(pos)
    block_end = len(seg) if nxt < 0 else nxt
    new_seg = seg[:block_start] + seg[block_end:]
    return head + new_seg, True
