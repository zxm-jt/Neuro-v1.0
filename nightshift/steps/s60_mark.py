"""s60_mark: write the AI-generated marker onto the finished video."""
import os
import shutil
import subprocess


LABEL_TEXT = "AI生成"


def _marked_path(final_path):
    root, ext = os.path.splitext(final_path)
    if not ext:
        ext = ".mp4"
    return root + "_marked" + ext


def _probe_has_ffmpeg():
    return shutil.which("ffmpeg") is not None


def _burn_label(src, dst, text=LABEL_TEXT):
    """Overlay a persistent label in the bottom-right corner with ffmpeg drawtext."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found")

    drawtext = (
        "drawtext=text='%s':"
        "fontcolor=white@0.85:fontsize=h*0.028:"
        "box=1:boxcolor=black@0.35:boxborderw=12:"
        "x=w-tw-40:y=h-th-40"
    ) % text

    cmd = [
        ffmpeg,
        "-y",
        "-i", src,
        "-vf", drawtext,
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "20",
        "-c:a", "copy",
        dst,
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if not os.path.exists(dst):
        raise RuntimeError("s60_mark: ffmpeg produced no output")


def run(ctx):
    ctx = ctx or {}
    final = ctx.get("final")
    if not final or not os.path.exists(final):
        raise RuntimeError("s60_mark: ctx['final'] missing or not on disk")

    dst = _marked_path(final)

    if _probe_has_ffmpeg():
        try:
            _burn_label(final, dst)
            ctx["final"] = dst
            ctx["marked"] = True
            return ctx
        except Exception as exc:
            ctx.setdefault("warnings", []).append("s60_mark: label burn failed: %s" % exc)

    shutil.copyfile(final, dst)
    ctx["final"] = dst
    ctx["marked"] = False
    ctx.setdefault("warnings", []).append(
        "s60_mark: copied without burning label (ffmpeg unavailable or failed)"
    )
    return ctx