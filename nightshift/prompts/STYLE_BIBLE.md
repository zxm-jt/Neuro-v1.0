# STYLE_BIBLE — Style Card Loader (entry point)

This file no longer hard-codes a single style. It is now an ENTRY POINTER.
The real style lives in a card under `nightshift/prompts/styles/`.

## How it works
1. Read `nightshift/prompts/styles/active.json`.
2. Take the `card_path` it names and load that Markdown card.
3. Splice the card's contents into the shot prompt so every camera prompt carries
   the palette / light / motion / rhythm / negative list of the active style.

## Currently active
- Card name: `minimal_emotive` (see active.json)
- Path: `nightshift/prompts/styles/minimal_emotive.md`

## Available cards
- `styles/minimal_emotive.md` — Minimal Emotive (default, restraint + one release)
- `styles/burst_v2.md` — Burst v2 (legacy high-energy, kept for reuse)

## Usage in code (s25_cards.py)
The card loader reads active.json, resolves card_path, and reads the card file.
Its full text is concatenated into the style block of each shot prompt. To switch
styles, edit active.json only — no code change needed.

## Evolution
Small changes are logged in `styles/EVOLUTION.md`. New cards may be created or
old cards blended, but the style should stay nearly consistent and evolve slowly.