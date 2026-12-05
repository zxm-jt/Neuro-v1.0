"""qc_check —— 确定性 QC（三层质检的第一层，100% 可靠，不靠 AI 看图）。"""
import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")


def _ff():
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def _dur(ffmpeg, path):
    r = subprocess.run([ffmpeg, "-i", str(path)], capture_output=True, text=True)
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", r.stderr)
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else None


def check(task_path, v2=True):
    task = json.loads(Path(task_path).read_text(encoding="utf-8"))
    base = Path(task_path).resolve().parent
    suffix = f"{task['id']}_v2" if v2 else task["id"]
    frames = base / "frames" / suffix
    qc_frames = base / "qc" / "frames" / suffix
    items = {m["scene_id"]: m for m in json.loads(
        (base / "tts" / task["id"] / "manifest.json").read_text(encoding="utf-8"))}
    scenes = [s["id"] for s in task["outputs"]["script"]["scenes"]]
    ffmpeg = _ff()

    results = []
    for sid in scenes:
        row = {"scene_id": sid, "checks": {}}
        mp4 = frames / f"{sid}.mp4"
        row["checks"]["mp4_exists"] = mp4.exists()
        if mp4.exists():
            d = _dur(ffmpeg, mp4)
            expect = items[sid]["duration_s"]
            row["checks"]["duration_s"] = round(d, 3) if d else None
            row["checks"]["duration_ok"] = bool(d and abs(d - expect) <= 0.3)

        meta = qc_frames / f"{sid}_meta.json"
        row["checks"]["meta_exists"] = meta.exists()
        if meta.exists():
            m = json.loads(meta.read_text(encoding="utf-8"))
            samples = m.get("samples", [])
            row["checks"]["caption_overflow"] = any(s.get("caption_overflow") for s in samples)
            row["checks"]["caption_lines_max"] = max((s.get("caption_lines", 0) for s in samples), default=0)
            ok = True
            for s in samples:
                b = s.get("caption_bbox")
                if b and (b[0] < 0 or b[1] < 0 or b[2] > 1280 or b[3] > 710):
                    ok = False
            row["checks"]["caption_bbox_ok"] = ok
            row["checks"]["motif"] = m.get("motif")
            row["checks"]["pacing"] = m.get("pacing")

        row["pass"] = all(v for k, v in row["checks"].items()
                          if isinstance(v, bool) and k not in ("caption_overflow",))
        if row["checks"].get("caption_overflow"):
            row["pass"] = False
        results.append(row)

    summary = {
        "task_id": task["id"], "variant": "v2" if v2 else "v1",
        "scene_count": len(scenes),
        "passed": sum(1 for r in results if r["pass"]),
        "failed": sum(1 for r in results if not r["pass"]),
        "results": results,
    }
    out_dir = base.parent / "qc"
    out_dir.mkdir(exist_ok=True)
    out = out_dir / f"{task['id']}_v2_deterministic_qc.json" if v2 else out_dir / f"{task['id']}_deterministic_qc.json"
    out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"确定性 QC: {summary['passed']}/{summary['scene_count']} 通过 | 报告: {out}")
    for r in results:
        if not r["pass"]:
            print(f"  FAIL {r['scene_id']}: {r['checks']}")
    return summary


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("task")
    ap.add_argument("--v1", action="store_true", dest="v1")
    a = ap.parse_args()
    s = check(a.task, v2=not a.v1)
    sys.exit(0 if s["failed"] == 0 else 1)