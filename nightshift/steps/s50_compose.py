"""s50_compose.py - Final assembly. One classical music bed, no narration, no captions."""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import List


@dataclass
class ComposeConfig:
    width: int = 1920
    height: int = 1080
    fps: int = 30
    music_gain_db: float = -3.0
    fade_in: float = 1.0
    fade_out: float = 2.0
    video_codec: str = "libx264"
    audio_codec: str = "aac"
    crf: int = 18


@dataclass
class ShotClip:
    path: str
    duration: float


def _ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None


def _run_ffmpeg(args: List[str]) -> None:
    cmd = ["ffmpeg", "-y", *args]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError("ffmpeg failed:\n" + proc.stderr[-2000:])


def _write_concat_list(clips: List[ShotClip], list_path: Path) -> Path:
    """Build an ffmpeg concat demuxer list from the ordered shot clips."""
    list_path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for clip in clips:
        safe = Path(clip.path).as_posix().replace("'", "\\'")
        lines.append("file '" + safe + "'")
        lines.append("duration " + format(clip.duration, ".4f"))
    with list_path.open("w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    return list_path


def _total_duration(clips: List[ShotClip]) -> float:
    total = 0.0
    for clip in clips:
        total += clip.duration
    return total


def compose(clips: List[ShotClip], music_path: str, out_path: Path, cfg: ComposeConfig) -> Path:
    """Concatenate shots and mix a single music bed underneath."""
    if not clips:
        raise ValueError("s50_compose: no clips to compose")
    if not Path(music_path).exists():
        raise FileNotFoundError("s50_compose: music not found: " + music_path)

    work = out_path.parent
    work.mkdir(parents=True, exist_ok=True)

    concat_list = _write_concat_list(clips, work / "concat.txt")
    silent_video = work / "_video_only.mp4"
    total = _total_duration(clips)

    _run_ffmpeg([
        "-f", "concat",
        "-safe", "0",
        "-i", str(concat_list),
        "-an",
        "-vf", "scale=" + str(cfg.width) + ":" + str(cfg.height) + ":force_original_aspect_ratio=decrease,pad=" + str(cfg.width) + ":" + str(cfg.height) + ":(ow-iw)/2:(oh-ih)/2,fps=" + str(cfg.fps),
        "-c:v", cfg.video_codec,
        "-crf", str(cfg.crf),
        "-pix_fmt", "yuv420p",
        str(silent_video),
    ])

    fade_out_start = max(0.0, total - cfg.fade_out)
    audio_filter = (
        "volume=" + format(cfg.music_gain_db, ".2f") + "dB,"
        "afade=t=in:st=0:d=" + format(cfg.fade_in, ".2f") + ","
        "afade=t=out:st=" + format(fade_out_start, ".2f") + ":d=" + format(cfg.fade_out, ".2f")
    )

    _run_ffmpeg([
        "-i", str(silent_video),
        "-stream_loop", "-1",
        "-i", music_path,
        "-map", "0:v:0",
        "-map", "1:a:0",
        "-c:v", "copy",
        "-c:a", cfg.audio_codec,
        "-b:a", "192k",
        "-af", audio_filter,
        "-t", format(total, ".3f"),
        "-shortest",
        "-movflags", "+faststart",
        str(out_path),
    ])

    return out_path


def run(ctx: dict) -> dict:
    """Orchestrator entry point."""
    if not _ffmpeg_available():
        raise RuntimeError("s50_compose: ffmpeg not on PATH")

    raw_clips = ctx.get("clips") or []
    if not raw_clips:
        raise ValueError("s50_compose: ctx missing 'clips'")

    clips = [ShotClip(path=c["path"], duration=float(c["duration"])) for c in raw_clips]
    music_path = ctx.get("music")
    if not music_path:
        raise ValueError("s50_compose: ctx missing 'music'")

    out_dir = Path(ctx.get("out_dir", "D:/nightshift/out"))
    out_path = out_dir / "nightshift_final.mp4"

    overrides = ctx.get("compose") or {}
    cfg = ComposeConfig(**overrides)

    result_path = compose(clips, music_path, out_path, cfg)

    return {
        "step": "s50_compose",
        "voiceover": False,
        "captions": False,
        "music_bed": str(music_path),
        "duration": round(_total_duration(clips), 3),
        "output": str(result_path),
        "ctx": ctx,
    }