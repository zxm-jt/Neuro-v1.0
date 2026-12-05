"""render_v2 —— default_v2 风格包渲染器（数据驱动 + 显式 spec + 确定性 QC）。"""
import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageDraw

from .style_pack.default_v2 import camera as cam_mod
from .style_pack.default_v2 import caption as cap_mod
from .style_pack.default_v2 import palette as P
from .style_pack.default_v2 import primitives as PR
from .style_pack.default_v2.scene_spec import SPECS, build_spec, pacing_profile
from . import motifs_v2

sys.stdout.reconfigure(encoding="utf-8")


def _ffmpeg():
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def _audio_dur(ffmpeg, path):
    r = subprocess.run([ffmpeg, "-i", str(path)], capture_output=True, text=True)
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", r.stderr)
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else 6.0


def _draw_frame(scene, spec, words, t, dur):
    """作用：渲染单帧 RGB 图。p = t/dur，所有视觉由 p 与 spec 决定。"""
    p = max(0.0, min(1.0, t / dur))
    img = Image.new("RGBA", (P.W, P.H), P.BG + (255,))
    draw = ImageDraw.Draw(img, "RGBA")

    cam = cam_mod.Camera()
    if spec and spec.get("camera"):
        z0, z1, target, pan = spec["camera"]
        cam_mod.camera_dolly(cam, p, z0, z1, target, pan)
    if spec and "camera_shake" in spec.get("primitives", []):
        cam_mod.camera_shake(cam, p, amp=2.5, freq=12)

    motif = spec["motif"] if spec else motifs_v2.guess_motif(scene.get("visual_hint", ""))
    fn = getattr(motifs_v2, f"draw_{motif}", None) or motifs_v2.draw_generic
    if spec:
        _, density, breath_start, _ = pacing_profile(spec.get("pacing"))
        spec = dict(spec)
        spec["_density"] = density
        spec["_breath"] = max(0.0, min(1.0, (p - breath_start) / max(0.01, 1 - breath_start)))
    fn(draw, cam, p, scene, spec)

    boxes, meta = cap_mod.layout_caption(words, draw)
    cap_mod.draw_caption(draw, boxes, t, meta)

    return img.convert("RGB"), {"p": round(p, 4), "caption_bbox": cap_mod.caption_bbox(boxes, meta),
                                "caption_overflow": meta["overflow"], "caption_lines": meta["lines"]}


def render_scene(ffmpeg, scene, item, out_path, spec=None, qc_dir=None):
    """作用：渲染单个镜头 mp4；可选落盘 3 张 QC 帧（头/中/尾）+ 元数据 JSON。"""
    dur = item["duration_s"]
    words = item["words"]
    n_frames = max(2, int(dur * P.FPS))
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    cmd = [ffmpeg, "-y", "-f", "rawvideo", "-pix_fmt", "rgb24",
           "-s", f"{P.W}x{P.H}", "-r", str(P.FPS), "-i", "pipe:0",
           "-an", "-c:v", "libx264", "-preset", "fast", "-crf", "20",
           "-pix_fmt", "yuv420p", str(out_path)]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

    qc_frames = {0, n_frames // 2, n_frames - 1} if qc_dir else set()
    qc_meta = []
    qc_dir = Path(qc_dir) if qc_dir else None
    if qc_dir:
        qc_dir.mkdir(parents=True, exist_ok=True)

    try:
        for f in range(n_frames):
            t = f / P.FPS
            img, meta = _draw_frame(scene, spec, words, t, dur)
            proc.stdin.write(img.tobytes())
            if f in qc_frames:
                tag = {0: "head", n_frames // 2: "mid", n_frames - 1: "tail"}[f]
                img.save(qc_dir / f"{scene['id']}_{tag}.png")
                qc_meta.append({"frame": f, "t_s": round(t, 3), **meta})
        proc.stdin.close()
        err = proc.stderr.read().decode("utf-8", "ignore")
        rc = proc.wait()
        if rc != 0:
            raise RuntimeError(f"ffmpeg 失败 rc={rc}: {err[-500:]}")
    except OSError as e:
        proc.kill()
        raise RuntimeError(f"ffmpeg 管道中断: {e}")

    if qc_dir:
        meta_path = qc_dir / f"{scene['id']}_meta.json"
        meta_path.write_text(json.dumps({
            "scene_id": scene["id"], "motif": spec["motif"] if spec else "fallback",
            "pacing": spec["pacing"] if spec else "dense",
            "duration_s": round(dur, 3), "frames": n_frames,
            "beats": spec["beats"] if spec else [], "samples": qc_meta,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
    return n_frames


def main(task_path, scene_filter=None, qc=False):
    task = json.loads(Path(task_path).read_text(encoding="utf-8"))
    scenes = task["outputs"]["script"]["scenes"]
    manifest_path = Path(task["outputs"]["tts"]["manifest"])
    if not manifest_path.is_absolute():
        manifest_path = Path(task_path).resolve().parent.parent.parent / manifest_path
    items = {m["scene_id"]: m for m in json.loads(manifest_path.read_text(encoding="utf-8"))}

    base = Path(task_path).resolve().parent
    frames_dir = base / "frames" / f"{task['id']}_v2"
    qc_dir = base / "qc" / "frames" / f"{task['id']}_v2" if qc else None
    ffmpeg = _ffmpeg()

    todo = [s for s in scenes if not scene_filter or s["id"] in scene_filter]
    for i, s in enumerate(todo):
        spec = build_spec(s, items[s["id"]])
        out = frames_dir / f"{s['id']}.mp4"
        n = render_scene(ffmpeg, s, items[s["id"]], out, spec, qc_dir)
        print(f"[{i+1}/{len(todo)}] {s['id']} motif={spec['motif'] if spec else 'fallback'} "
              f"{n}帧/{items[s['id']]['duration_s']:.2f}s → {out.name}", flush=True)
    print("RENDER_V2 DONE", flush=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("task")
    ap.add_argument("--scene", action="append", dest="scenes")
    ap.add_argument("--qc-frames", action="store_true")
    a = ap.parse_args()
    main(a.task, set(a.scenes) if a.scenes else None, a.qc_frames)