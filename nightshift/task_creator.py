"""task_creator —— 一键建任务单（闭环入口）。"""
import argparse
import json
import sys
import time
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))

from nightshift import config_bridge, schema as sch  # noqa: E402

TOPIC_SYSTEM = """你是B站科普动画选题策划。产出 1 个选题，要求：
1. 复杂系统/涌现/网络/临界现象/统计反直觉 任一方向
2. 有钩子：一句话让人想点进来（可含数字或反直觉断言）
3. 90~150 秒能讲清一个核心机制，不贪多
只输出 JSON：{"topic": "完整选题标题（含副标题/钩子）"}"""


def make_task(topic: str, task_id: str | None = None,
              duration: int = 120, audience: str = "对复杂系统/科普感兴趣的年轻人") -> Path:
    if not task_id:
        task_id = time.strftime("%Y-%m-%d") + "-ep" + time.strftime("%H%M")
    task = {
        "id": task_id,
        "date": time.strftime("%Y-%m-%d"),
        "topic": topic.strip(),
        "audience": audience,
        "duration_target_s": duration,
        "style_pack": "default_v2",
        "mv_mode": False,
        "state": "pending",
        "steps": {},
        "outputs": {},
        "created_by": "task_creator",
        "created_ts": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    ok, errs = sch.validate(task)
    if not ok:
        raise ValueError("任务单校验失败: " + "; ".join(errs))
    path = ROOT / "tasks" / f"{task_id}.json"
    sch.save(task, path)
    return path


def auto_topic() -> str:
    raw = config_bridge.chat(
        [{"role": "system", "content": TOPIC_SYSTEM},
         {"role": "user", "content": "给今天出一个选题。"}],
        max_tokens=200, json_mode=True)
    data = json.loads(raw)
    return data["topic"] if isinstance(data, dict) else str(data).strip()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--topic", default=None)
    ap.add_argument("--id", default=None)
    ap.add_argument("--duration", type=int, default=120)
    ap.add_argument("--auto", action="store_true", help="LLM 自动选题")
    args = ap.parse_args()

    topic = args.topic
    if args.auto or not topic:
        print("[topic] 调用 LLM 自动选题 ...")
        topic = auto_topic()
    path = make_task(topic, args.id, args.duration)
    print(f"任务已建：{path}")
    print(f"  id    = {json.loads(path.read_text(encoding='utf-8'))['id']}")
    print(f"  topic = {topic}")


if __name__ == "__main__":
    main()