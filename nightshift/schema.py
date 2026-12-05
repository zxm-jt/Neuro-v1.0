"""nightshift 任务单数据契约 —— 五层框架的『数据契约』层。"""
import json
import sys
from pathlib import Path

STATES = ["pending", "scripted", "voiced", "cards", "rendered",
          "composed", "marked", "published", "done"]
TERMINAL = ["published", "done"]
BLOCKED = "blocked"

REQUIRED = ["id", "date", "topic"]
OPTIONAL_DEFAULTS = {
    "audience": "对复杂系统/科普感兴趣的年轻人",
    "duration_target_s": 150,
    "style_pack": "default",
    "mv_mode": False,
    "state": "pending",
    "steps": {},
    "outputs": {},
}


def validate(task: dict):
    """返回 (ok, errors)。宽松校验：必填+状态枚举+类型抽查。"""
    errs = []
    for k in REQUIRED:
        if not task.get(k):
            errs.append(f"缺少必填字段: {k}")
    if task.get("state", "pending") not in STATES + [BLOCKED]:
        errs.append(f"state 非法: {task.get('state')}，应为 {STATES + [BLOCKED]}")
    d = task.get("duration_target_s", 150)
    if not isinstance(d, (int, float)) or not (30 <= d <= 1200):
        errs.append(f"duration_target_s 应在 30~1200 秒: {d}")
    if task.get("mv_mode") and not isinstance(task.get("mv_mode"), bool):
        errs.append("mv_mode 必须是 bool")
    return (len(errs) == 0, errs)


def load(path) -> dict:
    task = json.loads(Path(path).read_text(encoding="utf-8"))
    ok, errs = validate(task)
    if not ok:
        raise ValueError("任务单校验失败:\n  " + "\n  ".join(errs))
    for k, v in OPTIONAL_DEFAULTS.items():
        task.setdefault(k, v)
    return task


def save(task: dict, path):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(task, ensure_ascii=False, indent=2), encoding="utf-8")


def mark_step(task: dict, name: str, status: str, note: str = ""):
    import time
    task.setdefault("steps", {})[name] = {
        "status": status, "ts": time.strftime("%Y-%m-%d %H:%M:%S"), "note": note,
    }


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    for f in sys.argv[1:]:
        try:
            load(f)
            print(f"PASS  {f}")
        except Exception as e:
            print(f"FAIL  {f}\n  {e}")
            sys.exit(1)