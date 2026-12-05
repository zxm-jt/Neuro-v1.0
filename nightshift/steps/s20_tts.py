"""s20_tts.py - No voiceover. This step only produces the shot-duration / beat list."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, asdict, field
from pathlib import Path
from typing import List


@dataclass
class Beat:
    index: int
    time: float
    accent: float
    is_bar_start: bool


@dataclass
class Shot:
    index: int
    start: float
    duration: float
    beats: int
    burst: bool
    pacing: str


@dataclass
class BeatPlan:
    bpm: float
    beat_duration: float
    total_beats: int
    shots: List[Shot] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "bpm": self.bpm,
            "beat_duration": self.beat_duration,
            "total_beats": self.total_beats,
            "shots": [asdict(s) for s in self.shots],
        }


PACING_BEATS = {
    "slow": 4,
    "steady": 2,
    "fast": 1,
    "burst": 1,
}


def _pacing_for(accent: float, section: str) -> str:
    """Pick a pacing tier from the local accent strength and the section label."""
    if section == "climax" or accent >= 0.85:
        return "burst"
    if accent >= 0.55:
        return "fast"
    if accent >= 0.25:
        return "steady"
    return "slow"


def build_shot_list(beats: List[Beat], bpm: float, section: str = "steady") -> BeatPlan:
    """Walk the beat list and cut it into shots at accent boundaries."""
    if not beats:
        raise ValueError("s20_tts: empty beat list, nothing to pace")

    beat_duration = 60.0 / bpm
    shots: List[Shot] = []
    i = 0
    shot_index = 0

    while i < len(beats):
        beat = beats[i]
        pacing = _pacing_for(beat.accent, section)
        span = PACING_BEATS[pacing]
        span = min(span, len(beats) - i)
        if beat.is_bar_start and span > PACING_BEATS["slow"]:
            span = PACING_BEATS["steady"]

        start = beat.time
        duration = span * beat_duration
        burst = pacing == "burst"

        shots.append(
            Shot(
                index=shot_index,
                start=round(start, 4),
                duration=round(duration, 4),
                beats=span,
                burst=burst,
                pacing=pacing,
            )
        )
        shot_index += 1
        i += span

    return BeatPlan(
        bpm=bpm,
        beat_duration=round(beat_duration, 4),
        total_beats=len(beats),
        shots=shots,
    )


def write_plan(plan: BeatPlan, out_path: Path) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as fh:
        json.dump(plan.to_dict(), fh, ensure_ascii=False, indent=2)
    return out_path


def run(ctx: dict) -> dict:
    """Orchestrator entry point."""
    raw_beats = ctx.get("beats") or []
    if not raw_beats:
        raise ValueError("s20_tts: ctx missing 'beats'")

    beats = [
        Beat(
            index=int(b["index"]),
            time=float(b["time"]),
            accent=float(b.get("accent", 0.0)),
            is_bar_start=bool(b.get("is_bar_start", False)),
        )
        for b in raw_beats
    ]

    bpm = float(ctx.get("bpm", 90.0))
    section = ctx.get("section", "steady")
    out_dir = Path(ctx.get("out_dir", "D:/nightshift/out"))

    plan = build_shot_list(beats, bpm, section)
    out_path = write_plan(plan, out_dir / "shot_plan.json")

    ctx["shot_plan"] = plan.to_dict()
    return {
        "step": "s20_tts",
        "voiceover": False,
        "shot_count": len(plan.shots),
        "burst_count": sum(1 for s in plan.shots if s.burst),
        "plan_file": str(out_path),
        "ctx": ctx,
    }