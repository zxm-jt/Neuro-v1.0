"""compose_v2 —— v2 成片合成（隔离输出，不碰首版成片）。"""
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")


def _ff():
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def compose(task_path):
    task = json.loads(Path(task_path).read_text(encoding="utf-8"))
    base = Path(task_path).resolve().parent
    frames = base / "frames" / f"{task['id']}_v2"
    tts_dir = base / "tts" / task["id"]
    out_dir = base / "output"
    out_dir.mkdir(exist_ok=True)
    out = out_dir / f"{task['id']}_v2.mp4"
    ffmpeg = _ff()

    clips = sorted(frames.glob("sc*.mp4"))
    auds = sorted(tts_dir.glob("sc*.mp3"))
    if len(clips) != 22 or len(auds) != 22:
        raise RuntimeError(f"镜头/配音数量异常: {len(clips)}/{len(auds)}，需要 22/22")

    tmp = out_dir / f"_{task['id']}_v2"
    tmp.mkdir(exist_ok=True)
    parts = []
    for clip, aud in zip(clips, auds):
        part = tmp / f"{clip.stem}_av.mp4"
        subprocess.run([ffmpeg, "-y", "-i", str(clip), "-i", str(aud),
                        "-map", "0:v", "-map", "1:a", "-c:v", "libx264",
                        "-preset", "fast", "-crf", "20", "-c:a", "aac",
                        "-b:a", "192k", "-shortest", str(part)],
                       check=True, capture_output=True)
        parts.append(part)

    lst = tmp / "list.txt"
    lst.write_text("".join(f"file '{p.resolve().as_posix()}'\n" for p in parts), encoding="utf-8")
    subprocess.run([ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", str(lst),
                    "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", str(out)],
                   check=True, capture_output=True)
    shutil.rmtree(tmp, ignore_errors=True)
    print(f"V2 COMPOSED: {out}")
    return out


if __name__ == "__main__":
    compose(sys.argv[1] if len(sys.argv) > 1 else "nightshift/tasks/2026-12-04.json")