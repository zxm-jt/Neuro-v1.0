"""s25_cards.py - Shot cards. Each card carries its burst point and pacing tier."""

from __future__ import annotations

import json
from dataclasses import dataclass, asdict, field
from pathlib import Path
from typing import List, Optional


PACING_TIERS = ("slow", "steady", "fast", "burst")


@dataclass
class Card:
    index: int
    start: float
    duration: float
    pacing: str
    burst: bool
    burst_offset: Optional[float]
    transition: str
    source: str
    note: str = ""


@dataclass
class CardDeck:
    total_duration: float
    cards: List[Card] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "total_duration": self.total_duration,
            "card_count": len(self.cards),
            "cards": [asdict(c) for c in self.cards],
        }


def _transition_for(pacing: str, burst: bool) -> str:
    """Bursts snap with a hard cut or a flash; slow holds dissolve gently."""
    if burst:
        return "flash"
    if pacing == "fast":
        return "cut"
    if pacing == "slow":
        return "dissolve"
    return "cut"


def _burst_offset(shot: dict) -> Optional[float]:
    """Where inside the shot the accent lands, if the shot is a burst."""
    if not shot.get("burst"):
        return None
    accent_at = shot.get("accent_at")
    if accent_at is None:
        return 0.0
    offset = float(accent_at) - float(shot["start"])
    if offset < 0.0:
        return 0.0
    if offset > float(shot["duration"]):
        return float(shot["duration"])
    return round(offset, 4)


def build_deck(shot_plan: dict, sources: List[str]) -> CardDeck:
    """Turn the shot plan from s20 into a deck of cards."""
    shots = shot_plan.get("shots") or []
    if not shots:
        raise ValueError("s25_cards: shot plan has no shots")

    cards: List[Card] = []
    total = 0.0

    for i, shot in enumerate(shots):
        pacing = shot.get("pacing", "steady")
        if pacing not in PACING_TIERS:
            pacing = "steady"
        burst = bool(shot.get("burst", False))

        if sources:
            source = sources[i % len(sources)]
        else:
            source = ""

        card = Card(
            index=i,
            start=round(float(shot["start"]), 4),
            duration=round(float(shot["duration"]), 4),
            pacing=pacing,
            burst=burst,
            burst_offset=_burst_offset(shot),
            transition=_transition_for(pacing, burst),
            source=source,
            note="burst point" if burst else "",
        )
        cards.append(card)
        total += card.duration

    return CardDeck(total_duration=round(total, 4), cards=cards)


def write_deck(deck: CardDeck, out_path: Path) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as fh:
        json.dump(deck.to_dict(), fh, ensure_ascii=False, indent=2)
    return out_path


def run(ctx: dict) -> dict:
    """Orchestrator entry point."""
    shot_plan = ctx.get("shot_plan")
    if not shot_plan:
        raise ValueError("s25_cards: ctx missing 'shot_plan'")

    sources = ctx.get("sources") or []
    out_dir = Path(ctx.get("out_dir", "D:/nightshift/out"))

    deck = build_deck(shot_plan, sources)
    out_path = write_deck(deck, out_dir / "cards.json")

    tier_counts = {tier: 0 for tier in PACING_TIERS}
    for card in deck.cards:
        tier_counts[card.pacing] += 1

    ctx["cards"] = deck.to_dict()
    return {
        "step": "s25_cards",
        "card_count": len(deck.cards),
        "burst_count": sum(1 for c in deck.cards if c.burst),
        "tiers": tier_counts,
        "deck_file": str(out_path),
        "ctx": ctx,
    }