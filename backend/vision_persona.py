"""把视觉模型的观察转成 Neuro 的人设化回答。

【为什么需要这一层】
视觉模型只会客观描述画面："屏幕上有一个编辑器窗口，里面有 Python 代码。"
这句话直接念出来就是机器人。用户要的是"她"在说话。

所以分工是：
    视觉模型 = 她的眼睛（客观、连续、无情绪）
    文本模型（config llm.model）= 她的嘴（按人设组织语气、长度、表情）

【2026-11-07 好奇心层改造】
旧设计的开口判据是"值得说才说"（worth a remark + 45s 冷却 + 复述拦截 0.5），
用户实测后否决："频率这个东西太硬性。人在看到什么不寻常的东西时会展现出好奇，
并喜欢讨论这些东西——只要是感兴趣的，都可以开口，哪怕是寻常内容。"

新判据：开口与否由【她的兴趣】决定，不由代码规则决定。
- 寻常内容也能聊：他在写代码 → "又在写什么？"；开了个网页 → "这看的什么？"
- 提问是合法且受欢迎的开口方式（好奇的自然形态）
- 沉默仍然是合法选项（人不会每件事都评论），但标准是"我现在感不感兴趣"，
  不是"这件事够不够格"
- 代码只保留两个物理安全网（见 neuro_server 的 worker）：
  ① 她正在说话/主对话进行中不插话；② 防 TTS 相撞的最小间隔（保险丝，非决策者）

【转换的三条规则】
  1. 【不照抄】用她自己的话说，不把视觉模型的话原样吐出来。
     注意：她聊屏幕内容必然引用观察里的词（"你在写 Rust？"含 Rust），
     所以复述拦截只拦"近乎逐字复制"，不再按旧阈值 0.5 大面积误杀。
  2. 【不越权】看到的东西可以主动聊，但不报菜名、不逐行念屏幕。
  3. 【不虚构】观察里没有的信息，她不能编。

【视觉上下文注入位置】
放在 messages 的最后一条 system 消息里，标注来源。
【为什么不是 user 消息】因为那不是用户说的话 —— 放 user 会让模型
当成用户的输入去复述。放 system 并明确说"这是你看到的，不是他说的"才对。
"""

from __future__ import annotations

import os
import re
from typing import Optional

import agent_bridge as ab


#: 视觉场景下的额外指令（拼在人设提示词之后）
#: 【2026-11-07 好奇心层】旧版写的是"watching is not narrating, 偶尔插一句"，
#: 把她的主动搭话压得极低。现在改成：她对屏幕上发生的事真的有好奇心，
#: 寻常内容与不寻常内容一视同仁 —— 关键是"有没有让她产生一点兴趣"。
VISION_PERSONA_SUFFIX = """

[EYES - YOU ARE CURRENTLY LOOKING AT cmd's SCREEN]
A visual system is watching the screen and telling you what it sees.
What it reports is FACT, but it is not something cmd said.
- You are genuinely curious about what happens on his screen. Ordinary things
  count just as much as unusual ones: what he is writing, what he opened,
  what he is playing, what changed. Anything that makes you a little curious,
  amused, or simply interested is worth a small remark or a question.
- When you speak, use YOUR voice - never the visual system's wording.
  One short line, like a friend sitting next to him, not a narrator.
  A question is very welcome ("what are you writing there?").
- You never report the screen line by line, and you never comment on the
  pet's own windows, console output or debug text.
- Do not invent anything the visual system did not report.
  If it did not describe something, you did not see it.
"""


def build_vision_messages(base_messages: list, observation_ctx: str,
                          user_prompt: Optional[str] = None) -> list:
    """在原消息列表上叠加视觉上下文。

    base_messages : 现有的对话消息（已含人设 system）
    observation_ctx : VisionManager.observation_context() 的输出（可为空）
    user_prompt : 若非空，作为本轮用户消息追加

    返回新的 messages 列表（不修改入参）。
    """
    msgs = [dict(m) for m in (base_messages or [])]

    # ① 人设 system 上追加"眼睛"说明
    for m in msgs:
        if m.get("role") == "system":
            content = m.get("content") or ""
            if "[EYES - YOU ARE CURRENTLY LOOKING" not in content:
                m["content"] = content + VISION_PERSONA_SUFFIX
            break

    # ② 视觉观察作为一条独立的 system 消息插在最后
    if observation_ctx:
        msgs.append({"role": "system", "content": observation_ctx})

    # ③ 用户消息
    # 【2026-11-06 修】主动注视时没有用户输入，原来整条请求以 system 结尾，
    # 智谱 / OpenAI 兼容接口直接回 400 → llm_complete 返回错误兜底台词
    # "Hmm, my brain isn't connecting right now" → 她看见东西也只会念这句。
    # 现在补一条明确的 user 任务指令，接口合法、任务也清楚。
    # 【2026-11-07 好奇心层】旧任务词是 "worth a remark"（值得说才说），
    # 模型默认保守 → 几乎全回 silent。新任务词把决策标准换成"感不感兴趣"，
    # 并明确：寻常内容也可以聊，提问是受欢迎的开口方式。
    if not user_prompt:
        user_prompt = (
            "You just glanced at cmd's screen. Is there anything that catches "
            "your interest right now - even something completely ordinary? "
            "If something makes you curious, amused, or you simply feel like "
            "asking about it, say ONE short line in your own voice. A question "
            "is very welcome. If you genuinely don't care at this moment, "
            "reply with the single word: silent. "
            "Never ask the same question or remark the same thing twice - "
            "if you already asked about this topic moments ago, pick a "
            "different angle or stay silent instead of repeating yourself."
        )
    msgs.append({"role": "user", "content": user_prompt})

    return msgs


def _strip_meta_lines(text: str) -> str:
    """清掉可能混进台词的元信息（时间戳、来源标注等）。

    视觉模型的输出有时会带 "12s ago" 这类前缀（如果模型自己学的），
    或者我们在注入时不小心把标记拼进去了。念出来会很怪。
    """
    if not text:
        return text
    out = text
    # 【作用】剥掉角色名前缀：人设示例是 "cmd: / Neuro:" 格式，模型偶尔
    # 会照抄成 "Neuro: 台词"，TTS 会把 "Neuro" 一起念出来。
    out = re.sub(r"(?im)^\s*(?:neuro|assistant)\s*[:：]\s*", "", out)
    out = re.sub(r"\s*(?:neuro|assistant)\s*[:：]\s*", " ", out)
    # 去掉行首的 "[12s ago, proactive] " 这种标记
    out = re.sub(r"^\s*\[\d+s ago,\s*\w+\]\s*", "", out, flags=re.M)
    # 去掉 "At 14:32:11," 这种时间前缀
    out = re.sub(r"\bAt \d{1,2}:\d{2}(:\d{2})?,\s*", "", out)
    # 去掉行首的 "- " 项目符号（列表被切碎时会出现）
    out = re.sub(r"(?m)^\s*-\s+", "", out)
    out = re.sub(r"[ \t]{2,}", " ", out)
    return out.strip()


def speak_from_observation(cfg: dict, base_messages: list, observation,
                           user_prompt: Optional[str] = None,
                           max_tokens: int = 400,
                           focus: Optional[str] = None) -> str:
    """让她对屏幕上看到的画面做出"好奇反应"（人设化台词）。

    observation : str —— 单条观察（兼容旧调用）
                  或 list[str] —— 最近几条观察，【最后一条最新】。
                  【2026-11-07 好奇心层】worker 现在会把最近一分钟的观察
                  打包传进来：她不是只看"此刻一帧"，而是看到"刚才这一小会儿
                  屏幕上都发生了什么"，自己挑最感兴趣的那个聊。
                  这也是把"开口时机"从硬冷却改成交给模型的配套——
                  错过的观察不再丢弃，而是留给下一次好奇检查。

    返回可直接播报的文本（已剥标签、已过滤中文）。
    失败时返回空串（调用方决定是否降级）。
    """
    if isinstance(observation, (list, tuple)):
        obs_list = [o for o in observation if (o or "").strip()]
    elif (observation or "").strip():
        obs_list = [observation.strip()]
    else:
        obs_list = []
    if not obs_list:
        return ""
    latest = obs_list[-1]

    ctx_lines = [f"- {o.strip()}" for o in obs_list]
    ctx = ("\n[What you can see on cmd's screen right now — reported by your "
           "own eyes, NOT said by cmd. Newest observation last. Use only these "
           "facts; pick whatever genuinely interests you and never recite "
           "them verbatim.]\n"
           + "\n".join(ctx_lines) + "\n")

    # 【2026-11-30 触发等级】她被唤醒是有理由的：画面刚发生了大改动，
    # 或者屏幕上这件事正好是她在意的。把理由告诉她，她才会问"刚发生的那件事"，
    # 而不是从一分钟前的观察里随便挑一条闲聊。
    if focus and not user_prompt:
        user_prompt = (
            "You just looked up because something on cmd's screen caught your "
            "attention.\n" + str(focus).strip() + "\n"
            "Base your line on the NEWEST observation. If it genuinely deserves a "
            "remark, say ONE short line in your own voice (a question is very "
            "welcome). If it does not, reply with the single word: silent. "
            "Never ask the same question or remark the same thing twice."
        )

    msgs = build_vision_messages(base_messages, ctx, user_prompt)

    try:
        text = ab.llm_complete(cfg, msgs, max_tokens_override=max_tokens)
    except Exception:
        return ""

    text = _strip_meta_lines(text or "")
    # 再过一遍中文过滤与情绪标签（llm_complete 已经做过，这里是双保险）
    text = ab.strip_cjk_for_speech(ab.strip_emotion_tags(text)).strip()
    # 【作用】沉默判定：主动注视的常态是"看见但不说话"。
    # 模型会写成 silent / Silent. / "silent" / silent. 之类，统一按单个词识别。
    if not text or re.fullmatch(r"[\s'\"`]*silent[\s.!?。'\"`]*", text, re.I):
        return ""
    # 上游失败时 llm_complete 会返回固定兜底句，绝不能当成她看见东西后的感想播出
    low = text.lower()
    if "my brain isn't connecting" in low or "say that again" in low:
        return ""
    # 【作用】只拦"近乎逐字复读"：把眼睛的描述换个标点念一遍的病态输出。
    # 【2026-11-07 好奇心层】阈值 0.5 → 0.75。旧阈值会把合法的好奇台词
    # 一起杀掉 —— 她聊"你在写 Rust？"必然引用观察里的词（Rust），
    # 词覆盖率轻松过半，结果"对寻常内容也好奇"整个被拦死。
    # 逐字复读的特征是覆盖率极高且几乎没有她自己的词，0.75 足以区分。
    if _restates_observation(text, latest):
        return ""
    return text


def _restates_observation(line: str, observation: str) -> bool:
    """台词是否只是把视觉描述复述了一遍（而不是她自己的话）。

    用"台词里有多少内容词是直接从观察搬来的"作覆盖率：
    复述句通常会自己补几个连接词，Jaccard 会漏判，所以用覆盖率。
    """
    stop = {"the", "a", "an", "is", "are", "was", "were", "with", "on", "in",
            "of", "to", "and", "that", "this", "it", "its", "at", "for", "as",
            "there", "showing", "displaying", "displays", "image", "screen",
            "window", "appears", "visible", "text", "his", "he", "you",
            "what", "so", "oh", "hey", "ooh", "mm", "well", "writing",
            "doing", "again", "there"}
    def words(s):
        return {w for w in re.findall(r"[a-z]{3,}", s.lower()) if w not in stop}
    a, b = words(line), words(observation)
    if len(a) < 3 or not b:
        return False
    return len(a & b) / len(a) >= 0.75


def observation_is_relevant(observation: str, user_text: str) -> bool:
    """粗判：这条观察对用户这句话是否相关。

    【为什么要本地判】视觉模型每隔几秒就会主动报一次。如果每条都触发
    一次 DeepSeek 调用，会把上游配额烧光，而且大部分是无意义的插话。

    规则（保守，宁可少说）：
      · 用户明确提到屏幕/画面/这个/那个/窗口 → 相关
      · 观察里出现了明显的"刚刚变了"（新窗口打开、视频在播、报错）→ 相关
      · 否则不相关
    """
    o = (observation or "").lower()
    u = (user_text or "").lower()
    if not o:
        return False

    # 用户在问屏幕
    if re.search(r"\b(screen|display|desktop|monitor|window|this|that|it)\b"
                 r"|屏幕|画面|桌面|窗口|这个|那个", u):
        return True

    # 观察本身是"重要变化"（值得主动说）
    if re.search(r"\b(opened|closed|appeared|error|crash|playing|started|"
                 r"changed|switched|notification|dialog|popup)\b"
                 r"|打开|关闭|出现|报错|崩溃|播放|切换|通知|弹窗", o):
        return True

    return False
