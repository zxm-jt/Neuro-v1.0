"""check_all_frames.py —— 全片动态体检（走已渲染 MP4，不起浏览器）。"""
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.stdout.reconfigure(encoding="utf-8")


def ffmpeg_exe():
    py = os.environ.get("NEURO_PY") or "python"
    out = subprocess.run([py, "-c", "import imageio_ffmpeg;print(imageio_ffmpeg.get_ffmpeg_exe())"],
                         capture_output=True, text=True).stdout.strip()
    return out


def grab(ff, video, t):
    """作用：抽取指定时间的单帧灰度数据（rawvideo）。"""
    r = subprocess.run([ff, "-y", "-ss", f"{t:.3f}", "-i", str(video), "-frames:v", "1",
                        "-f", "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True)
    return r.stdout


def main(task_path=None):
    task_path = task_path or ROOT / "nightshift/tasks/2026-12-04.json"
    task = json.loads(Path(task_path).read_text(encoding="utf-8"))
    man = {m["scene_id"]: m for m in json.loads(
        (ROOT / f"nightshift/tasks/tts/{task['id']}/manifest.json").read_text(encoding="utf-8"))}
    ff = ffmpeg_exe()
    results = []
    for s in task["outputs"]["script"]["scenes"]:
        sid = s["id"]
        mp4 = ROOT / f"nightshift/tasks/output/batch_gpt/{sid}.mp4"
        if not mp4.exists():
            results.append({"id": sid, "verdict": "MISSING"})
            continue
        dur = man[sid]["duration_s"]
        t1, t2 = dur * 0.2, dur * 0.85
        pacing = "dense"
        card = ROOT / f"nightshift/prompts/scenes/{sid}.card.md"
        if card.exists():
            m = re.search(r"pacing[=：]\s*(\w+)", card.read_text(encoding="utf-8"))
            if m:
                pacing = m.group(1)

        a = grab(ff, mp4, t1)
        b = grab(ff, mp4, t2)
        if not a or not b or len(a) != len(b):
            results.append({"id": sid, "verdict": "ERR"})
            print(f"  {sid} ERR 抽帧失败")
            continue
        rows = min(630, len(a) // 1280)
        changed = total = 0
        for y in range(rows):
            base = y * 1280
            rowa = a[base:base + 1280]
            rowb = b[base:base + 1280]
            for x in range(1280):
                d = abs(rowa[x] - rowb[x])
                if d > 12:
                    changed += 1
                total += 1
        pct = changed / total * 100
        if pacing == "breath":
            verdict = "DYNAMIC" if pct >= 1.2 else "STATIC"
        else:
            verdict = "DYNAMIC" if pct > 2 else ("WEAK" if pct >= 1 else "STATIC")
        results.append({"id": sid, "verdict": verdict, "pct": round(pct, 2), "pacing": pacing})
        print(f"  {sid} {verdict} {pct:.2f}% [{pacing}]")

    dyn = sum(1 for r in results if r["verdict"] == "DYNAMIC")
    weak = sum(1 for r in results if r["verdict"] == "WEAK")
    stat = sum(1 for r in results if r["verdict"] == "STATIC")
    err = sum(1 for r in results if r["verdict"] not in ("DYNAMIC", "WEAK", "STATIC"))
    print(f"\n动态合格 {dyn}/{len(results)} | 微弱 {weak} | 静止 {stat} | 异常 {err}")
    out = ROOT / "nightshift/qc/2026-12-05-动态体检.json"
    out.write_text(json.dumps({"checked": len(results), "dynamic": dyn, "weak": weak,
                               "static": stat, "err": err, "results": results},
                              ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"报告: {out}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else None)