"""style_loader —— 统一风格卡加载入口。"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ACTIVE_JSON = ROOT / "prompts" / "styles" / "active.json"


def _active_card_path() -> Path:
    data = json.loads(ACTIVE_JSON.read_text(encoding="utf-8"))
    card = data.get("card_path")
    if not card:
        name = data.get("active")
        if not name:
            raise RuntimeError("active.json 缺少 card_path / active 字段")
        card = f"{name}.md"
    p = Path(card)
    return p if p.is_absolute() else (ROOT / "prompts" / "styles" / p)


def load_style(max_chars: int | None = None) -> str:
    """读 active.json -> 按 card_path 加载风格卡全文，返回卡内容。"""
    path = _active_card_path()
    if not path.exists():
        raise FileNotFoundError(f"风格卡不存在: {path}")
    text = path.read_text(encoding="utf-8")
    if max_chars is not None:
        text = text[:max_chars]
    return text


def active_name() -> str:
    data = json.loads(ACTIVE_JSON.read_text(encoding="utf-8"))
    return data.get("active", "")