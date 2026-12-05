"""s10_script - script + shot list generation (LLM structured output)."""
import json
import sys

sys.stdout.reconfigure(encoding="utf-8")
from nightshift import config_bridge  # noqa: E402

SYSTEM = """你是B站科普动画的讲稿作者。规则：
1. 讲稿按『段落』组织，每段一句旁白（15~45字），段落将被逐句配音并逐镜头渲染。
2. 第一段必须是钩子（疑问/反直觉/数字），最后一段必须是收束句（有回味）。
3. 涉及事实时只写确定结论，需要出处的写明来源领域（不编造具体年份页码）。
4. visual_hint 描述这个镜头画什么（给代码动画作者看）：主体、动作、镜头语言。
5. 只输出 JSON：{"scenes": [{"id": "sc01", "text": "...", "visual_hint": "...", "est_s": 8}]}
   est_s 是该镜头预估时长秒数，全片合计接近目标时长。"""

TEMPLATE = [
    {"id": "sc01", "text": "如果给你几千只蚂蚁，它们能选对路吗？", "visual_hint": "蚁群分叉路口俯瞰，两桥对比", "est_s": 8},
    {"id": "sc02", "text": "（模板兜底：请人工重写本段讲稿）", "visual_hint": "占位镜头", "est_s": 30},
    {"id": "sc03", "text": "（模板兜底：请人工重写本段收尾）", "visual_hint": "占位镜头", "est_s": 30},
]


def _validate_script(scenes, target_s):
    if not isinstance(scenes, list) or len(scenes) < 3:
        return "scenes 太少"
    for i, s in enumerate(scenes):
        for k in ("id", "text", "visual_hint", "est_s"):
            if k not in s:
                return f"scene {i} 缺字段 {k}"
        if not isinstance(s.get("text"), str) or not s["text"].strip():
            return f"scene {i} text 为空"
    total = sum(s.get("est_s", 0) for s in scenes)
    if not (target_s * 0.6 <= total <= target_s * 1.4):
        return f"总时长 {total}s 偏离目标 {target_s}s 超 40%"
    return None


def run(ctx: dict) -> dict:
    task = ctx.get("task") or {}
    target = int(task.get("duration_target_s", 120))
    topic = task.get("topic", "未命名选题")
    audience = task.get("audience", "泛科普观众")

    user = (f"主题：{topic}\n目标时长：约{target}秒\n"
            f"受众：{audience}\n请产出讲稿分镜。")
    messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]

    last_err = ""
    for attempt in range(3):
        try:
            raw = config_bridge.chat(messages, max_tokens=12000, json_mode=True)
            data = json.loads(raw)
            scenes = data["scenes"]
            err = _validate_script(scenes, target)
            if err is None:
                ctx["script"] = {"scenes": scenes, "template_fallback": False}
                return {"ok": True, "summary": f"{len(scenes)} 段讲稿（LLM 第{attempt + 1}次）"}
            last_err = err
            messages.append({"role": "assistant", "content": raw})
            messages.append({"role": "user", "content": f"不合格：{err}。请修正后只输出 JSON。"})
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"

    ctx["script"] = {"scenes": TEMPLATE, "template_fallback": True}
    return {"ok": True, "summary": f"模板兜底（原因：{last_err}）", "template_fallback": True}