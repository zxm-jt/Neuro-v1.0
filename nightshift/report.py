"""report —— 夜间流水线日报（晨报/收工），供桌宠播报与人裁决。"""
import sys
import time
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parent


def write_run_report(task: dict, publish_result: dict | None = None,
                     extra: str = "") -> Path:
    reports = ROOT / "reports"
    reports.mkdir(exist_ok=True)
    day = time.strftime("%Y-%m-%d")
    path = reports / f"{day}.md"
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    tid = task.get("id", "?")
    state = task.get("state", "?")
    topic = task.get("topic", "?")
    steps = task.get("steps") or {}
    outputs = task.get("outputs") or {}

    lines = [
        f"\n## [{ts}] 任务 {tid}",
        f"- 状态：`{state}`",
        f"- 选题：{topic}",
        f"- 步骤：",
    ]
    for name, info in steps.items():
        lines.append(f"  - {name}: {info.get('status')} — {info.get('note', '')[:120]}")

    if outputs.get("marked"):
        lines.append(f"- AI 标识成片：`{outputs['marked']}`")
    if outputs.get("script"):
        n = len(outputs["script"].get("scenes") or [])
        lines.append(f"- 镜头数：{n}")
    if publish_result:
        lines.append(f"- 发布档位：**{publish_result.get('tier')}** ({'OK' if publish_result.get('ok') else 'FAIL'})")
        lines.append(f"  - {publish_result.get('reason', '')[:200]}")
        if publish_result.get("dir"):
            lines.append(f"  - 待发布包：`{publish_result['dir']}`")

    task_path = ROOT / "tasks" / f"{tid}.json"
    lines += [
        "",
        "### 重跑/接手",
        "```",
        f"cd /d <repo>",
        f"python -m nightshift.orchestrator run --task nightshift/tasks/{tid}.json",
        f"python -m nightshift.run_full_loop --task nightshift/tasks/{tid}.json",
        "```",
        "",
    ]
    if extra:
        lines += [extra, ""]

    with open(path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return path


def write_blocked_report(task: dict, step: str, note: str) -> Path:
    return write_run_report(task, extra=(
        f"### ⚠️ 卡点\n- 步骤 `{step}`\n- 原因：{note[:500]}\n"
        f"- 明早处理后重跑上述命令即续（断点续跑）"
    ))