"""run_full_loop —— 一键闭环：建任务 → 流水线 → 标识 → 发布 → 日报。"""
import argparse
import sys
import time
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))

from nightshift import orchestrator, schema as sch, task_creator  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--task", default=None, help="已有任务单路径（断点续跑）")
    ap.add_argument("--topic", default=None)
    ap.add_argument("--auto", action="store_true")
    ap.add_argument("--duration", type=int, default=120)
    ap.add_argument("--id", default=None)
    args = ap.parse_args()

    if args.task:
        task_path = Path(args.task)
    else:
        topic = args.topic
        if args.auto or not topic:
            print("=== 自动选题 ===")
            topic = task_creator.auto_topic()
        print(f"=== 建任务：{topic[:60]} ===")
        task_path = task_creator.make_task(topic, args.id, args.duration)

    print(f"=== 流水线启动 {task_path.name} @ {time.strftime('%H:%M:%S')} ===")
    orchestrator.run(task_path)

    task = sch.load(task_path)
    print("\n=== 收工摘要 ===")
    print(f"  state : {task['state']}")
    print(f"  id    : {task['id']}")
    pub = (task.get("outputs") or {}).get("publish") or {}
    if pub:
        print(f"  发布  : tier={pub.get('tier')} ok={pub.get('ok')}")
        if pub.get("dir"):
            print(f"  包    : {pub['dir']}")
    marked = (task.get("outputs") or {}).get("marked")
    if marked:
        print(f"  成片  : {marked}")
    if task["state"] == sch.BLOCKED:
        print("  ⚠ 有卡点，见 nightshift/reports/ 与 logs/")
        sys.exit(1)
    if task["state"] not in getattr(sch, "TERMINAL", ["done"]):
        print(f"  ⚠ 未到终态（{task['state']}），可重跑续")
        sys.exit(2)
    print("  ✓ 闭环完成（中间零人工）")


if __name__ == "__main__":
    main()