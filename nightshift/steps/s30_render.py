"""s30_render: GPT writes HTML scenes, render each frame to mp4 clips for s50_compose."""
import os
import json
import shutil
import subprocess
import tempfile


def _out_dir(ctx):
    d = os.path.join(ctx.get("out_dir") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tasks", "output"), "clips")
    os.makedirs(d, exist_ok=True)
    return d


def _scene_html(scene, idx):
    """Build a self-contained HTML page for one scene."""
    body = scene.get("html")
    if not body:
        title = scene.get("title", "Scene %d" % idx)
        body = (
            "<div class='scene'>"
            "<h1>%s</h1>"
            "<p>%s</p>"
            "</div>" % (title, scene.get("caption", ""))
        )
    dur = float(scene.get("duration", 4.0))
    return """<!doctype html>
<html><head><meta charset='utf-8'>
<style>
  html,body{margin:0;padding:0;width:100%%;height:100%%;overflow:hidden;background:#0b0f14;color:#e8f0f8;font-family:Georgia,serif;}
  .scene{width:100vw;height:100vh;display:flex;flex-direction:column;align-items:center;justify-content:center;text-align:center;}
  h1{font-size:5vw;margin:0 0 2vh 0;letter-spacing:0.04em;}
  p{font-size:2vw;opacity:0.75;margin:0;}
  @keyframes fadein{from{opacity:0;}to{opacity:1;}}
  .scene{animation:fadein 1.2s ease-out both;}
</style></head>
<body>%s</body></html>""" % (body,)


def _render_html_to_mp4(html_path, mp4_path, duration, fps=30, width=1080, height=1920):
    """Render an HTML page to an mp4 clip using headless chrome screenshots + ffmpeg."""
    chrome = shutil.which("chrome") or shutil.which("google-chrome") or shutil.which("chromium")
    ffmpeg = shutil.which("ffmpeg")
    if not chrome or not ffmpeg:
        raise RuntimeError("chrome or ffmpeg not found")

    frames_dir = tempfile.mkdtemp(prefix="ns_frames_")
    frame_count = max(1, int(round(duration * fps)))
    try:
        shot = os.path.join(frames_dir, "frame.png")
        cmd = [
            chrome,
            "--headless=new",
            "--disable-gpu",
            "--hide-scrollbars",
            "--window-size=%d,%d" % (width, height),
            "--screenshot=%s" % shot,
            "file://%s" % os.path.abspath(html_path),
        ]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if not os.path.exists(shot):
            raise RuntimeError("screenshot failed: no frame produced")

        ff = [
            ffmpeg,
            "-y",
            "-loop", "1",
            "-i", shot,
            "-t", "%.3f" % duration,
            "-vf", "fps=%d,format=yuv420p" % fps,
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", "20",
            mp4_path,
        ]
        subprocess.run(ff, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if not os.path.exists(mp4_path):
            raise RuntimeError("ffmpeg produced no clip")
    finally:
        shutil.rmtree(frames_dir, ignore_errors=True)


def run(ctx):
    ctx = ctx or {}
    scenes = ctx.get("script") or ctx.get("scenes") or []
    if not scenes:
        raise RuntimeError("s30_render: ctx['script'] is empty")

    out = _out_dir(ctx)
    clips = []
    for i, scene in enumerate(scenes):
        html_path = os.path.join(out, "scene_%02d.html" % i)
        mp4_path = os.path.join(out, "clip_%02d.mp4" % i)
        with open(html_path, "w", encoding="utf-8") as f:
            f.write(_scene_html(scene, i))
        try:
            _render_html_to_mp4(
                html_path,
                mp4_path,
                float(scene.get("duration", 4.0)),
                fps=int(ctx.get("fps", 30)),
                width=int(ctx.get("width", 1080)),
                height=int(ctx.get("height", 1920)),
            )
        except Exception as exc:
            ctx.setdefault("warnings", []).append(
                "s30_render: scene %d failed: %s" % (i, exc)
            )
            continue
        clips.append(mp4_path)

    ctx["clips"] = clips
    if not clips:
        raise RuntimeError("s30_render: no clips rendered")
    return ctx