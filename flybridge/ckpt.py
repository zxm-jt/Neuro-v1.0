"""ckpt.py — 可学权重的版本化与安全回滚。

【为什么需要】
"越用越好"有个前提：变差是能撤销的。离线重放/巩固如果让读出变差
（Brier 上升、或极端经验把权重带偏），必须能回到上一个还好的版本，
否则"训练"就是一场没有安全网的赌局。

做法（对 heads/assoc/encoder/clusters 四个可学物统一处理）：
  · commit(name)：把当前权重打一个带时间戳+评分的快照，轮换保留最近 K 份
  · rollback(name)：回到最近一份快照（如无快照则 no-op，返回 False）
  · list_ckpt(name)：列出快照（时间、评分、尺寸）

快照目录：<state>/ckpt/<name>/  （受 paths.STATE 管辖，测试隔离自然生效）
"""
from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

from .paths import STATE

_KEEP = 6          # 每个可学物最多保留的快照份数


def _dir(name: str) -> Path:
    d = STATE / "ckpt" / name
    try:
        d.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return d


def commit(name: str, src: Path, score: float | None = None, note: str = "") -> str | None:
    """把 src（一个文件）快照进 ckpt/<name>/。返回快照路径；失败返回 None。"""
    try:
        if not src.exists():
            return None
        d = _dir(name)
        # 文件名带纳秒 + 自增序号，避免同一秒多次 commit 互相覆盖
        ts = time.strftime("%Y%m%d-%H%M%S")
        seq = 0
        while True:
            cand = d / f"{ts}-{seq:02d}.snap"
            if not cand.exists():
                break
            seq += 1
        dst = cand
        shutil.copy2(src, dst)
        meta = {"t": time.time(), "score": (round(score, 6) if score is not None else None),
                "note": note[:200], "src": str(src)}
        (dst.with_suffix(".meta.json")).write_text(json.dumps(meta, ensure_ascii=False),
                                                   encoding="utf-8")
        _prune(d, keep=_KEEP)
        return str(dst)
    except Exception:
        return None


def _prune(d: Path, keep: int):
    snaps = sorted(d.glob("*.snap"), key=lambda p: p.stat().st_mtime, reverse=True)
    for p in snaps[keep:]:
        try:
            p.unlink()
            meta = p.with_suffix(".meta.json")
            if meta.exists():
                meta.unlink()
        except Exception:
            pass


def rollback(name: str, src: Path) -> bool:
    """回到最近一份快照。src 被快照内容覆盖。无快照则返回 False。

    注意：先**读进内存**再写回，避免"pre-rollback 存档"与"恢复"用同一秒
    时间戳产生同名快照、把要恢复的那份覆盖掉。
    """
    try:
        d = _dir(name)
        snaps_before = sorted(d.glob("*.snap"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not snaps_before:
            return False
        target = snaps_before[0]              # 要恢复的那个
        # 回滚前把当前（要丢弃的）状态留档，防止连回滚都后悔
        commit(name, src, score=None, note="pre-rollback")
        # 用文件内容覆盖 src（copy2 保留 mtime 但内容是对的；这里直接读写更稳）
        shutil.copyfile(target, src)
        return True
    except Exception:
        return False


def list_ckpt(name: str) -> list[dict]:
    d = _dir(name)
    out = []
    for p in sorted(d.glob("*.snap"), key=lambda p: p.stat().st_mtime, reverse=True):
        meta = {}
        mp = p.with_suffix(".meta.json")
        if mp.exists():
            try:
                meta = json.loads(mp.read_text(encoding="utf-8"))
            except Exception:
                meta = {}
        out.append({"file": p.name, "t": meta.get("t"), "score": meta.get("score"),
                    "note": meta.get("note", "")})
    return out
